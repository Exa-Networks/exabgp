"""API process management for external program communication.

This module manages subprocess communication for ExaBGP's external API.
External programs can receive BGP events (updates, state changes) and
send commands back to control routing behavior.

Key classes:
    Processes: Main class managing API subprocess lifecycle
    ProcessError: Base exception for process-related errors

Communication model:
    - ExaBGP spawns subprocesses defined in configuration
    - Events are encoded (JSON/text) and written to subprocess stdin
    - Commands are read from subprocess stdout and executed
    - Supports both sync (generator) and async (asyncio) modes

Created by Thomas Mangin on 2011-05-02.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import asyncio
import codecs
import collections
import errno
import fcntl
import json
import os
import select
import struct
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Generator
from itertools import islice
from threading import Thread
from typing import IO, TYPE_CHECKING, Any, ClassVar, cast

from exabgp.util.intvalue import json_number

if TYPE_CHECKING:
    from exabgp.bgp.fsm import FSM
    from exabgp.bgp.message import Open, Update
    from exabgp.bgp.message.notification import Notification
    from exabgp.bgp.message.operational import Operational
    from exabgp.bgp.message.refresh import RouteRefresh
    from exabgp.bgp.neighbor import Neighbor
    from exabgp.reactor.peer import Peer

from exabgp.bgp.message import Message
from exabgp.bgp.message.message import MessageCode
from exabgp.bgp.message.open.capability import Negotiated
from exabgp.configuration.cli_process import API_PREFIX
from exabgp.environment import getenv
from exabgp.logger import lazymsg, log
from exabgp.reactor.api.dispatch.version import API_AUTO, API_V4, API_V6, command_api_version
from exabgp.reactor.api.response import Response, ResponseEncoder
from exabgp.reactor.api.response.answer import Answer
from exabgp.reactor.api.tokeniser import formated
from exabgp.reactor.network.error import error
from exabgp.util.errstr import errstr
from exabgp.version import json as json_version
from exabgp.version import json_v4 as json_v4_version
from exabgp.version import text_v4 as text_v4_version

# TypeVar for silenced decorator - preserves function signature


# pylint: disable=no-self-argument,not-callable,unused-argument,invalid-name


# what ExaBGP writes to a helper to answer one of its commands (one line each, see Answer)
_ANSWER_LINES = frozenset(
    f'{answer}\n'.encode('ascii')
    for answer in (Answer.text_done, Answer.text_error, Answer.json_done, Answer.json_error)
)


def _is_answer(data: bytes) -> bool:
    """True for a queued line which only answers a command (`done`, `error`, and why it failed)."""
    return data in _ANSWER_LINES or data.startswith((b'error: ', b'{"error": '))


# NetBSD sys/sys/filio.h: FIONWRITE is _IOR('f', 121, int), which Python's termios does not export
NETBSD_FIONWRITE = 0x40046679


def _ioctl_int(fd: int, request: int) -> int:
    return int(struct.unpack('i', fcntl.ioctl(fd, request, b'\0\0\0\0'))[0])


def _unread_bytes(fd: int) -> int:
    """How much of a pipe its reader has not read yet, -1 when the system does not say.

    Read from each kernel's sys_pipe.c. Linux answers FIONREAD on the writing end, as both
    ends share one buffer. The BSDs keep a buffer per end and a write fills the peer's, so
    FIONREAD and the stat size of the writing end are 0. NetBSD answers FIONWRITE with the
    peer's count. macOS gives the stat size of what is in the pipe. FreeBSD answers FIONREAD
    with 0 on a descriptor not opened for reading and has no FIONWRITE for a pipe, so it does
    not say, nor does any system not listed: a 0 which may be wrong is worse than nothing.
    """
    try:
        # one chain, so mypy skips the arms of the other platforms
        if sys.platform.startswith('linux'):
            return _ioctl_int(fd, termios.FIONREAD)
        elif sys.platform.startswith('netbsd'):
            return _ioctl_int(fd, NETBSD_FIONWRITE)
        elif sys.platform == 'darwin':
            return os.fstat(fd).st_size
        else:
            return -1
    except (OSError, ValueError):
        # only a number for a log line: a descriptor already closed must not stop the reactor
        return -1


class ProcessError(Exception):
    """Base exception for process-related errors."""


class ProcessStartError(ProcessError):
    """Failed to start subprocess."""


class ProcessCommunicationError(ProcessError):
    """Failed to communicate with subprocess."""


class ProcessWriteError(ProcessCommunicationError):
    """Failed to write to process stdin (broken pipe)."""


class ProcessReadError(ProcessCommunicationError):
    """Failed to read from process stdout."""


class ProcessRespawnError(ProcessError):
    """Process respawned too many times."""


# do not do anything if silenced. At module level: a compiled class body can not use a name
# it defined itself, so the decorator can not be a staticmethod of Processes
def silenced[F: Callable[..., None]](function: F) -> F:
    def closure(self: Processes, *args: Any, **kwargs: Any) -> None:
        if self.silence:
            return None
        return function(self, *args, **kwargs)

    return cast(F, closure)


# the function printing each message, filled by register_process as the class is built. At
# module level, as silenced: a compiled class body can not use a name it defined itself
_DISPATCH: dict[MessageCode, Any] = {}


def register_process(
    message_id: MessageCode, storage: dict[MessageCode, Any] = _DISPATCH
) -> Callable[[Callable[..., None]], Callable[..., None]]:
    def closure(function: Callable[..., None]) -> Callable[..., None]:
        def wrap(*args: Any) -> None:
            function(*args)

        storage[message_id] = wrap
        return wrap

    return closure


def _nobody_to_wake() -> None:
    """What Processes.wake is until a reactor asks to be woken: nobody is waiting."""


class Processes:
    """Manages external API subprocess lifecycle and communication.

    Handles spawning, monitoring, and communicating with external programs
    that interact with ExaBGP via stdin/stdout. Supports both sync (generator)
    and async (asyncio) operation modes.

    Key responsibilities:
        - Spawn and terminate API subprocesses
        - Encode BGP events and write to subprocess stdin
        - Read commands from subprocess stdout
        - Handle respawning on process failure
        - Support backpressure for slow consumers
    """

    # how many time can a process can respawn in the time interval
    respawn_timemask: ClassVar[int] = 0xFFFFFF - 0b111111

    # Write queue backpressure thresholds
    WRITE_QUEUE_HIGH_WATER: ClassVar[int] = 1000  # Pause writes when queue exceeds this
    # A single API command must fit on one line: without a cap a helper process which
    # never sends a newline would grow _buffer until the daemon runs out of memory.
    MAX_COMMAND_SIZE: ClassVar[int] = 1024 * 1024
    # The commands the reactor applies in one pass. Everything queued goes in the same
    # pass, so what a helper wrote together reaches the RIB before a peer reads it; the
    # cap only stops a helper flooding the pipe from starving the peers of the loop.
    MAX_COMMANDS_PER_PASS: ClassVar[int] = 1000
    # The commands read and not yet applied. Past it the helpers are not read until the
    # reactor has caught up, and the pipe pushes back on them: without it a helper writing
    # faster than the reactor applies grew the queue until the daemon ran out of memory.
    # One read can still add the lines of up to its 16384 octets past the cap.
    MAX_QUEUED_COMMANDS: ClassVar[int] = 10 * MAX_COMMANDS_PER_PASS
    # What one read of a helper takes at most
    READ_OCTETS: ClassVar[int] = 16384
    # The further reads of a helper which exited, to take what it left in its pipe. This is
    # 1 MiB, more than any pipe we make holds (Linux gives 16 pages, of 64 KiB at the largest):
    # what is read past it was written by a child of the helper, which may never stop.
    MAX_READS_AFTER_EXIT: ClassVar[int] = 64
    WRITE_QUEUE_LOW_WATER: ClassVar[int] = 100  # Resume writes when queue drops below this
    # A helper whose pipe stays full this long, with only answers waiting behind it, is not
    # reading its answers. A helper which reads, even one which writes many commands
    # before reading their answers, empties the pipe well within this time.
    UNREAD_ANSWERS_SECONDS: ClassVar[float] = 10.0
    # What stopping waits, for all the helpers together, to have them told. A helper which
    # reads takes it at once; one which does not must not be what holds a stop back.
    SHUTDOWN_WRITE_SECONDS: ClassVar[float] = 0.5
    # The lines written to one helper before the time spent is looked at again
    SHUTDOWN_WRITE_LINES: ClassVar[int] = 100
    # '0b111111111111111111000000' (around a minute, 63 seconds)

    _dispatch: ClassVar[dict[MessageCode, Any]] = _DISPATCH

    # queued in place of a command when a helper exits, so its routes are withdrawn after
    # the commands it sent before dying: lines are split on newlines, none can be this
    EXITED: ClassVar[str] = '\nexited'

    def __init__(self) -> None:
        self.clean()
        self.silence: bool = False
        self._buffer: dict[str, str] = {}
        # a helper writes UTF-8 (a teardown carries an RFC 9003 Shutdown Communication), and
        # a read can end inside a character: each helper's decoder keeps that part for the next
        self._decoder: dict[str, codecs.IncrementalDecoder] = {}
        self._configuration: dict[str, dict[str, Any]] = {}
        self._restart: dict[str, bool] = {}
        # the section each running helper was started with: a plain reload replaces the one in
        # _configuration and leaves the helper as it is
        self._started: dict[str, dict[str, Any]] = {}

        self.respawn_number: int = 5 if getenv().api.respawn else 0
        self.terminate_on_error: bool = getenv().api.terminate
        self._default_ack: bool = getenv().api.ack

        # Async mode support
        self._async_mode: bool = False
        self._loop: asyncio.AbstractEventLoop | None = None
        # Write queue for async mode (process_name -> deque of strings to write)
        self._write_queue: dict[str, collections.deque[bytes]] = {}
        self._command_queue: collections.deque[tuple[str, str]] = collections.deque()
        # how many of the queued commands of each helper were left by one which is gone: they
        # are ahead of any its successor, which has the same name, writes
        self._left_behind: dict[str, int] = {}
        # the helpers whose name still has commands of one which is gone under way, and which
        # exit that was: what those answer is not for the helper now running
        self._unanswered: dict[str, int] = {}
        self._exits: int = 0
        # whose command received_async has handed out, and whether that helper is gone
        self._applying: str = ''
        self._applying_left_behind: bool = False
        # how the reactor runs a coroutine after those of the commands applied so far
        self.defer: Callable[[str, str, Any], None] | None = None
        # called when a helper wrote, went away or has a line to be sent: the reactor sets
        # it to end its idle wait
        self.wake: Callable[[], None] = _nobody_to_wake
        # the helpers no longer read while the queue is full, read again once it has drained
        self._paused: set[str] = set()

    def number(self) -> int:
        return len(self._process)

    def clean(self) -> None:
        self.fds: list[int] = []
        self._process: dict[str, subprocess.Popen[bytes]] = {}
        self._encoder: dict[str, ResponseEncoder] = {}
        self._ackjson: dict[str, bool] = {}
        self._ack: dict[str, bool] = {}
        # API version per helper, API_AUTO until its commands tell (dispatch/version.py)
        self._api_version: dict[str, int] = {}
        # when each helper's pipe was last found full, cleared by any write which goes through
        self._pipe_full_since: dict[str, float] = {}
        # the helpers whose queue begins with the end of an answer, its start being in the pipe
        self._cut_answer: set[str] = set()
        self._sync: dict[str, bool] = {}  # Per-service sync mode (default: False)
        self._broken: list[str] = []
        # helpers which exited and will not be started again
        self._ended: list[str] = []
        self._respawning: dict[str, dict[int, int]] = {}

    def lost(self) -> list[str]:
        """The helpers which are gone for good: never started, or ended and not respawned."""
        return sorted(set(self._broken) | set(self._ended))

    def _mark_broken(self, process: str) -> None:
        """Record a helper which could not be started or written to, until it is started again.

        Once however often it fails: one alive with its stdin closed fails every write.
        """
        if process not in self._broken:
            self._broken.append(process)

    def _on_exit(self, process: str) -> tuple[str, str]:
        """What to do with the routes of a helper which exited, and why.

        `on-exit` in its process block decides. Unset, a helper using API 4 keeps them, as
        4.x and 5.x did, and any other has them withdrawn (issue #304).
        """
        configured = self._configuration.get(process, {}).get('on-exit')
        if configured is not None:
            return configured, 'on-exit'
        version = self.api_version(process) or self._queued_api_version(process)
        if version == API_V4:
            return 'keep', 'API 4'
        return 'withdraw', 'API 6' if version == API_V6 else 'API undecided'

    def _queued_api_version(self, process: str) -> int:
        """The API version the commands a helper left in the queue are written for.

        One which announces and exits at once is gone before the reactor has read its first
        command, and whether its routes stayed was a matter of which came first.
        """
        version = API_AUTO
        for name, command in reversed(self._command_queue):
            if name != process:
                continue
            if command == self.EXITED:  # the rest are of the helper it replaced
                break
            version = command_api_version(command) or version
        return version

    def _queue_exit(self, process: str) -> None:
        """Tell the reactor a helper has exited, unless its routes are to be kept.

        The internal CLI helper never owns routes: its name changes on every start and a
        route typed at the CLI is meant to stay.
        """
        if process.startswith(API_PREFIX):
            return
        action, why = self._on_exit(process)
        log.info(lazymsg('process.exited process={p} routes={a} by={w}', p=process, a=action, w=why), 'processes')
        if action != 'withdraw':
            return
        self._command_queue.append((process, self.EXITED))

    def _handle_problem(self, process: str) -> None:
        if process not in self._process:
            return
        # a helper lost is for the reactor to act on: its routes, and api.terminate
        self.wake()
        self._queue_exit(process)
        # api.terminate asks for the daemon to stop when a helper dies, so a helper which
        # would have been respawned is not: the reactor sees it in lost() and shuts down
        if self.respawn_number and self._restart[process] and not self.terminate_on_error:
            log.debug(lazymsg('process.ended.restarting process={p}', p=process), 'processes')
            self._terminate(process)
            # This is the only path which may count against the respawn limit. It is also
            # the only place ProcessError is raised from, having already logged the limit as
            # critical, so there is nothing left to say and nothing left to start. It is
            # caught because this runs as an asyncio callback, where an escaping exception
            # takes down more than the one process it is about.
            try:
                self._record_respawn(process)
            except ProcessError:
                self._ended.append(process)
                return
            self._start(process)
        else:
            log.debug(lazymsg('process.ended process={p}', p=process), 'processes')
            self._terminate(process)
            self._ended.append(process)

    def _remove_reader(self, fd: int, process_name: str, reason: str) -> None:
        """Take an API process' stdout back off the event loop.

        Being asked to remove a reader which is already gone is normal here: the exit
        path, the error path and _terminate all reach for it and any of them can get
        there first. asyncio refusing for some other reason is not normal, so name the
        descriptor rather than letting the error go by unmentioned.
        """
        if not (self._async_mode and self._loop):
            return
        try:
            self._loop.remove_reader(fd)
            log.debug(
                lazymsg('async.reader.removed process={p} fd={fd} reason={r}', p=process_name, fd=fd, r=reason),
                'processes',
            )
        except (ValueError, OSError) as exc:
            log.debug(
                lazymsg(
                    'async.reader.remove.failed process={p} fd={fd} error={e}',
                    p=process_name,
                    fd=fd,
                    e=errstr(exc),
                ),
                'processes',
            )

    def _drop_reader(self, process_name: str, reason: str) -> None:
        """Remove the reader for a process we only have the name of.

        The callers are recovery paths, so the process may already have been taken out
        of _process or have had its stdout closed. Both are expected and neither is
        worth more than a line; anything else is reported by _remove_reader.
        """
        process = self._process.get(process_name)
        if process is None or process.stdout is None:
            return
        try:
            fd = process.stdout.fileno()
        except ValueError as exc:
            log.debug(lazymsg('async.reader.no.fd process={p} error={e}', p=process_name, e=errstr(exc)), 'processes')
            return
        self._remove_reader(fd, process_name, reason)

    def _terminate(self, process_name: str) -> Thread:
        log.debug(lazymsg('process.terminating process={p}', p=process_name), 'processes')
        process = self._process[process_name]

        # Remove async reader if in async mode
        self._drop_reader(process_name, 'terminating')

        del self._process[process_name]
        # nothing will ever complete the partial line
        self._buffer.pop(process_name, None)
        self._decoder.pop(process_name, None)
        self._started.pop(process_name, None)
        self._pipe_full_since.pop(process_name, None)
        self._cut_answer.discard(process_name)
        self._write_queue.pop(process_name, None)
        self._leave_behind(process_name)
        self._update_fds()
        thread = Thread(target=self._terminate_run, args=(process, process_name))
        thread.start()
        return thread

    def _leave_behind(self, process_name: str) -> None:
        """Count what a helper which is gone has queued: its group ends with the last of it.

        A group it began may be ended by a command still queued, and one still queued may begin
        a group. received_async drops the group once they are all applied.
        """
        queued = sum(1 for name, _ in self._command_queue if name == process_name)
        self._left_behind[process_name] = queued
        self._exits += 1
        self._unanswered[process_name] = self._exits
        if not queued:
            self._end_left_behind(process_name)

    def _end_left_behind(self, process_name: str) -> None:
        """Drop the group of a helper which is gone, once the last command it left is applied.

        Many commands answer from a coroutine the reactor runs later, in the order they were
        applied: another one after them says when the last of these answers has been given.
        """
        from exabgp.reactor.api.command.group import clear_group

        del self._left_behind[process_name]
        clear_group(process_name)
        # stopping, the reactor has dropped what was scheduled, and runs nothing more
        if self.defer is None or self.silence:
            self._unanswered.pop(process_name, None)
            return
        # not under the name of the helper: its `session reset` would drop it
        uid = f'{process_name} exited'
        self.defer(uid, 'end of exited helper', self._answer_again(process_name, self._unanswered[process_name]))

    async def _answer_again(self, process_name: str, which: int) -> None:
        """Nothing of the helper gone in that exit is under way: its successor is answered."""
        # another exit since then is another helper whose commands are to be waited for
        if self._unanswered.get(process_name) == which:
            del self._unanswered[process_name]

    def _is_for_the_dead(self, service: str) -> bool:
        """Whether what is being applied for this helper is a command of the one it replaced."""
        if self._applying == service:
            return self._applying_left_behind
        return service in self._unanswered

    def _terminate_run(self, process: subprocess.Popen[bytes], process_name: str) -> None:
        try:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                log.debug(lazymsg('process.kill.forced process={p}', p=process_name), 'processes')
                process.kill()
                process.wait(timeout=1)
        except (OSError, KeyError, subprocess.TimeoutExpired) as exc:
            # almost always the child is already dead, which is the outcome we wanted,
            # but a TimeoutExpired here means kill() did not take either and the process
            # is still around after the terminate, so say which one and why
            log.debug(
                lazymsg('process.terminate.failed process={p} error={e}', p=process_name, e=errstr(exc)), 'processes'
            )

    def _queued_descriptors(self) -> dict[int, str]:
        """The stdin of each helper with a line still to be written, and the name of the helper."""
        waiting: dict[int, str] = {}
        for name, queue in self._write_queue.items():
            if not queue or name not in self._process:
                continue
            try:
                waiting[self._get_stdin(name).fileno()] = name
            except ValueError as exc:
                # closed: there is nobody to tell
                log.debug(lazymsg('process.shutdown.unsent process={p} error={e}', p=name, e=errstr(exc)), 'processes')
        return waiting

    def _write_before_stopping(self) -> None:
        """Write what is queued for the helpers, the shutdown message last, for a short while.

        On the event loop write() only queues, and the reactor which flushes the queue does
        not run again once it is stopping: the helpers were stopped untold. Every pipe is
        waited on together, so a helper which does not read costs the others nothing.
        """
        if not self._async_mode:
            return
        deadline = time.monotonic() + self.SHUTDOWN_WRITE_SECONDS
        # bounded by the deadline: a turn waits no longer than what is left of it
        while (left := deadline - time.monotonic()) > 0:
            waiting = self._queued_descriptors()
            if not waiting:
                return
            poller = select.poll()
            for fd in waiting:
                poller.register(fd, select.POLLOUT)
            # a pipe whose reader is gone is reported too: writing to it drops its queue
            for fd, _ in poller.poll(left * 1000):
                name = waiting[fd]
                self._drain_queue(name, self._write_queue[name], fd, self.SHUTDOWN_WRITE_LINES)
        for name in self._queued_descriptors().values():
            log.debug(lazymsg('process.shutdown.unsent process={p} error=not reading', p=name), 'processes')

    def terminate(self) -> None:
        # the shutdown message is for whichever helper is running
        self._unanswered.clear()
        for process in list(self._process):
            if not self.silence:
                # the pipe to a process which has already gone is not writable, and we are
                # shutting down, so the only use for the failure is knowing the process
                # never saw the shutdown message
                try:
                    self.write(process, self._encoder[process].shutdown())
                except ProcessError as exc:
                    log.debug(
                        lazymsg('process.shutdown.unsent process={p} error={e}', p=process, e=errstr(exc)),
                        'processes',
                    )
        self._write_before_stopping()
        self.silence = True
        # waiting a little to make sure IO is flushed to the pipes
        # we are using unbuffered IO but still ..
        time.sleep(0.1)
        for process in list(self._process):
            try:
                t = self._terminate(process)
                t.join()
            except OSError:
                # we most likely received a SIGTERM signal and our child is already dead
                log.debug(lazymsg('child process {p} was already dead', p=process), 'processes')
        self.clean()

    async def terminate_async(self) -> None:
        """Async version of terminate() - sends shutdown signal and waits for processes

        Critical: Must flush write queue after sending shutdown signal to ensure
        API processes receive it before termination.
        """
        for process in list(self._process):
            if not self.silence:
                # the pipe to a process which has already gone is not writable, and we are
                # shutting down, so the only use for the failure is knowing the process
                # never saw the shutdown message
                try:
                    self.write(process, self._encoder[process].shutdown())
                except ProcessError as exc:
                    log.debug(
                        lazymsg('process.shutdown.unsent process={p} error={e}', p=process, e=errstr(exc)),
                        'processes',
                    )
        # Flush all queued shutdown messages
        await self.flush_write_queue()
        self.silence = True
        # waiting a little to make sure IO is flushed to the pipes
        await asyncio.sleep(0.1)
        for process in list(self._process):
            try:
                t = self._terminate(process)
                t.join()
            except OSError:
                # we most likely received a SIGTERM signal and our child is already dead
                log.debug(lazymsg('child process {p} was already dead', p=process), 'processes')
        self.clean()

    def _select_encoder(self, process: str, configuration: dict[str, Any]) -> None:
        """Record the API version of a helper being started, and the encoder it is spoken to with.

        With exabgp.api.version set, every operator helper is held to that version; left to
        auto, a helper is undecided until its first command says which API it was written
        for (detect_api_version). ExaBGP's own helpers are always v6. An undecided helper is
        written to as its `encoder` asks, v4 text or v6 JSON, until its version is known.
        """
        self._api_version[process] = self._initial_api_version(process)
        self._pipe_full_since.pop(process, None)
        use_json = configuration.get('encoder', 'text') == 'json'
        if self._api_version[process] == API_V4:
            self._adopt_v4(process, use_json)
        elif self._api_version[process] == API_V6:
            self._adopt_v6(process, use_json)
        elif use_json:
            self._encoder[process] = Response.JSON(json_version)
        else:
            self._encoder[process] = Response.V4.Text(text_v4_version)

    def _initial_api_version(self, process: str) -> int:
        """The API version a helper has before it writes anything."""
        if process.startswith(API_PREFIX):
            return API_V6
        forced: int = getenv().api.version
        return forced

    def _adopt_v4(self, process: str, use_json: bool) -> None:
        """Speak to a helper as ExaBGP 5.x did: v4 JSON, or v4 text."""
        log.warning(
            lazymsg('api.version.v4 process={p} the helper uses the deprecated v4 API', p=process),
            'processes',
        )
        if use_json:
            self._encoder[process] = Response.V4.JSON(json_v4_version)
        else:
            self._encoder[process] = Response.V4.Text(text_v4_version)

    def _adopt_v6(self, process: str, use_json: bool) -> None:
        """Speak to a helper in v6 JSON, the only format of API 6."""
        if not use_json:
            log.warning(
                lazymsg('api.version.v6 process={p} API v6 is JSON only, encoder text is ignored', p=process),
                'processes',
            )
        self._encoder[process] = Response.JSON(json_version)

    def api_version(self, process: str) -> int:
        """The API version of a helper: 4, 6, or API_AUTO while undecided."""
        return self._api_version.get(process, API_AUTO)

    def dispatch_version(self, process: str) -> int:
        """The API version a helper's commands are dispatched as, which its answers may not share.

        ExaBGP's own CLI helper relays what an operator types at `exabgp cli` or `exabgp run`,
        and an operator coming from 5.x types `show neighbor` or `reset`. Held to v6 like its
        answers, it refused every one of them. Its commands go to the dispatcher of an undecided
        helper, which takes both forms; it still answers in v6 JSON.
        """
        if process.startswith(API_PREFIX):
            return API_AUTO
        return self.api_version(process)

    def detect_api_version(self, process: str, command: str) -> int:
        """Settle a helper's API version from a command it wrote, once, and return it.

        The first command whose form belongs to one version holds the helper to it for as
        long as it runs. Undecided commands leave it undecided.
        """
        current = self.api_version(process)
        if current != API_AUTO:
            return current
        found = command_api_version(command)
        if found == API_AUTO:
            return API_AUTO
        self._api_version[process] = found
        log.debug(lazymsg('api.version.detected process={p} version={v}', p=process, v=found), 'processes')
        use_json = self._configuration.get(process, {}).get('encoder', 'text') == 'json'
        if found == API_V4:
            self._adopt_v4(process, use_json)
        else:
            self._adopt_v6(process, use_json)
        return found

    def _child_environment(self, process: str, configuration: dict[str, Any]) -> dict[str, str]:
        """Build the environment one helper is handed, starting from our own.

        Separate because of what it changes: the CLI pipe is an authenticated
        path into the daemon, and only the helper ExaBGP spawns for its own CLI may see
        where it is. An operator's helper is told the API version it is held to, and
        inherits everything else.
        """
        # Prepare environment variables for child process
        child_env = os.environ.copy()
        if not process.startswith(API_PREFIX):
            child_env.pop('exabgp_cli_pipe', None)
            # as it is now, whether the environment, the env file, --api-version or a command
            # set it: healthcheck writes the commands of the version it is held to
            child_env.pop('exabgp.api.version', None)
            child_env['exabgp_api_version'] = str(getenv().api.version)
        if 'env' in configuration:
            child_env.update(configuration['env'])
        return child_env

    def _record_respawn(self, process: str) -> None:
        """Count this respawn against the limit, and give up on a helper which keeps dying.

        Only a start replacing a helper which died belongs here. Counting an ordinary start
        made a configuration reload look like a respawn, and because respawn_number is zero
        when respawning is switched off, the second start of a helper inside one window then
        raised ProcessError out of start() and took the daemon down.

        Counting happens per time bucket rather than in total, so a helper restarted once
        a day forever is fine and one restarted six times in a minute is not. Raises
        ProcessError once the helper has used up its budget; the caller has already
        terminated it and must not start it again.
        """
        around_now = int(time.time()) & self.respawn_timemask
        if process in self._respawning:
            if around_now in self._respawning[process]:
                self._respawning[process][around_now] += 1
                # we are respawning too fast
                if self._respawning[process][around_now] > self.respawn_number:
                    log.critical(
                        lazymsg(
                            'process.respawn.exceeded process={p} limit={limit}',
                            p=process,
                            limit=self.respawn_number,
                        ),
                        'processes',
                    )
                    raise ProcessError
            else:
                # reset long time since last respawn
                self._respawning[process] = {around_now: 1}
        else:
            # record respawing
            self._respawning[process] = {around_now: 1}

    def _spawn(self, process: str, run: Any, child_env: dict[str, str]) -> None:
        """Fork the helper and wire its two pipes into the reactor.

        Both descriptors are made non-blocking before anything else may touch them: a
        blocking read or write on a helper's pipe stops the event loop, and the event
        loop is what would otherwise drain it.
        """
        self._process[process] = subprocess.Popen(
            run,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=child_env,
            # its own process group, so a signal sent to ours does not reach it. Set in C
            # by the child: preexec_fn would run Python between fork and exec, which can
            # deadlock on a lock another thread held, and forces fork over vfork
            process_group=0,
        )
        self._update_fds()
        # Make stdout non-blocking for reading
        fcntl.fcntl(self._get_stdout(process).fileno(), fcntl.F_SETFL, os.O_NONBLOCK)
        # Make stdin non-blocking for writing (prevents blocking asyncio event loop)
        fcntl.fcntl(self._get_stdin(process).fileno(), fcntl.F_SETFL, os.O_NONBLOCK)

        # Register async reader if in async mode
        if self._async_mode and self._loop:
            fd = self._get_stdout(process).fileno()
            self._loop.add_reader(fd, self._async_reader_callback, process)
            log.debug(lazymsg('async.reader.registered process={p} fd={fd}', p=process, fd=fd), 'processes')

    def _start(self, process: str) -> None:
        if not self._restart.get(process, True):
            return

        try:
            if process in self._process:
                log.debug(lazymsg('process.start.skipped process={p} reason=already_running', p=process), 'processes')
                return

            if process not in self._configuration:
                log.debug(lazymsg('process.start.skipped process={p} reason=no_configuration', p=process), 'processes')
                return
            # Prevent some weird termcap data to be created at the start of the PIPE
            # \x1b[?1034h (no-eol) (esc)
            os.environ['TERM'] = 'dumb'

            configuration = self._configuration[process]

            run = configuration.get('run', '')
            if run:
                self._select_encoder(process, configuration)

                # TODO: Future enhancement - add 'ack-format' config option for JSON ACKs
                # Would allow: ack-format json; to send {"status": "ok"} instead of "done"
                self._ackjson[process] = False
                # Initialize per-process ACK state (process config overrides global default)
                self._ack[process] = configuration.get('ack', self._default_ack)
                # what the helper before it asked for with `session sync` went with it
                self._sync.pop(process, None)

                self._spawn(process, run, self._child_environment(process, configuration))
                self._started[process] = dict(configuration)
                # it runs, whatever became of the one before it: a reload may start again a helper
                # which had ended, and a peer which starts is stopped while a helper is broken
                if process in self._ended:
                    self._ended.remove(process)
                if process in self._broken:
                    self._broken.remove(process)

                log.debug(lazymsg('process.forked process={p}', p=process), 'processes')

                self._restart[process] = self._configuration[process]['respawn']

        except (subprocess.CalledProcessError, OSError, ValueError) as exc:
            self._mark_broken(process)
            log.debug(lazymsg('could not start process {p}', p=process), 'processes')
            log.debug(lazymsg('reason: {e}', e=exc), 'processes')

    def start(self, configuration: dict[str, dict[str, Any]], restart: bool = False) -> None:
        # Terminate processes that are no longer in configuration. A helper a reload stops
        # has exited as far as its routes go: _queue_exit reads the on-exit and API version
        # it ran with, so it must run before self._configuration is replaced below
        for process in list(self._process):
            if process not in configuration:
                self._queue_exit(process)
                self._terminate(process)
        # `respawn false` is about the exit of a helper of this configuration: one put back by a
        # later reload is a new one, to be started
        self._restart = {process: again for process, again in self._restart.items() if process in configuration}

        # Identify which processes need restart (against what each was started with)
        processes_to_restart = set()
        if restart:
            for process, settings in configuration.items():
                if process in self._process:
                    if self._started.get(process, self._configuration.get(process, {})) != settings:
                        log.debug(lazymsg('process.config.changed process={p} action=restart', p=process), 'processes')
                        self._queue_exit(process)
                        processes_to_restart.add(process)
                    else:
                        log.debug(lazymsg('process.config.unchanged process={p} action=keep', p=process), 'processes')

        # Update configuration (needed by _start()), only once every exit above is queued
        self._configuration = configuration

        # Start/restart processes
        for process in configuration:
            if process in list(self._process):
                if process in processes_to_restart:
                    self._terminate(process)
                    # we stopped it, it did not end: `respawn false` does not keep it stopped
                    self._restart.pop(process, None)
                    self._start(process)
                continue
            self._start(process)

    def broken(self, neighbor: Neighbor) -> bool:
        if self._broken:
            for process in self._configuration:
                if process in self._broken:
                    return True
        return False

    def _get_stdout(self, process: str) -> IO[bytes]:
        """Get stdout for a process, asserting it exists.

        Safe to call because all processes are created with stdout=PIPE in _start().
        """
        stdout = self._process[process].stdout
        assert stdout is not None, f'Process {process} has no stdout (should be impossible)'
        return stdout

    def _get_stdin(self, process: str) -> IO[bytes]:
        """Get stdin for a process, asserting it exists.

        Safe to call because all processes are created with stdin=PIPE in _start().
        """
        stdin = self._process[process].stdin
        assert stdin is not None, f'Process {process} has no stdin (should be impossible)'
        return stdin

    def _update_fds(self) -> None:
        self.fds = [self._get_stdout(process).fileno() for process in self._process]

    def _stdout_ready(self, process: str, stdout: IO[bytes]) -> bool:
        """Ask the kernel whether this helper's pipe has anything to say.

        The file descriptor is polled, never the BufferedReader over it, for the reason
        tests/unit/test_process_read_stranding.py exists. An error or an invalid
        descriptor carries no data, so it is reported as a problem rather than read from.
        """
        poller = select.poll()
        poller.register(
            stdout,
            select.POLLIN | select.POLLPRI | select.POLLHUP | select.POLLNVAL | select.POLLERR,
        )

        ready = False
        for _, event in poller.poll(0):
            if event & select.POLLIN or event & select.POLLPRI:
                ready = True
            elif event & select.POLLHUP or event & select.POLLERR or event & select.POLLNVAL:
                self._handle_problem(process)
        return ready

    def _command_too_long(self, process: str, raw: str) -> bool:
        """Give up on a helper which fills the buffer without ever ending a command.

        The cap is on a run of bytes with no newline in it, so a legitimately large
        command still goes through while a helper which never sends one cannot grow
        _buffer until the daemon runs out of memory.
        """
        if '\n' in raw or len(raw) <= self.MAX_COMMAND_SIZE:
            return False
        log.error(
            lazymsg(
                'api.command.oversized process={pr} size={size}',
                pr=process,
                size=len(raw),
            ),
            'processes',
        )
        self._buffer.pop(process, None)
        self._handle_problem(process)
        return True

    def _decoded(self, process: str, data: bytes) -> str:
        """The text of what `process` wrote, a character cut by the read held for the next one.

        An octet which is not UTF-8 reads as U+FFFD. Decoding as ASCII raised on any octet
        above 127, and the helper was stopped with every command of that read.
        """
        decoder = self._decoder.get(process)
        if decoder is None:
            decoder = codecs.getincrementaldecoder('utf-8')('replace')
            self._decoder[process] = decoder
        return decoder.decode(data)

    def _complete_lines(self, process: str, raw: str) -> Generator[str, None, None]:
        """Yield each whole line a helper has sent, and keep the partial tail for later.

        The tail is the point of doing this here: a command can arrive in two reads, and
        what is left over is what the next read gets prepended to.
        """
        while '\n' in raw:
            line, raw = raw.split('\n', 1)
            yield line.rstrip()
        self._buffer[process] = raw

    def _handle_read_error(self, process: str, exc: OSError) -> None:
        """Decide whether a failed read means the helper has gone or was merely interrupted."""
        if not exc.errno or exc.errno in error.fatal:
            # if the program exits we can get an IOError with errno code zero !
            self._handle_problem(process)
        elif exc.errno in error.block:
            # we often see errno.EINTR: call interrupted and
            # we most likely have data, we will try to read them a the next loop iteration
            pass
        else:
            log.debug(
                lazymsg('process.error.unexpected errno={errstr}', errstr=errstr(exc)),
                'processes',
            )

    def received(self) -> Generator[tuple[str, str], None, None]:
        consumed_data = False

        for process in list(self._process):
            try:
                proc = self._process[process]
                poll = proc.poll()

                stdout = self._get_stdout(process)
                if not self._stdout_ready(process, stdout):
                    continue

                try:
                    # Calling next() on Linux and OSX works perfectly well
                    # but not on OpenBSD where it always raise StopIteration
                    # and only read() works (not even readline)
                    # os.read() on the raw fd is deliberate: stdout is a
                    # BufferedReader which can consume more from the pipe than it
                    # returns, and the leftover bytes sit in a user-space buffer
                    # that the poll() above (which watches the kernel fd) can not
                    # see, stranding commands at the tail of a batch.
                    raw_data = os.read(stdout.fileno(), 16384)
                    buf = self._decoded(process, raw_data)
                    if not raw_data and poll is not None:
                        # if proc.poll() is None then
                        # process is fine, we received an empty line because
                        # we're reading a non-blocking pipe and
                        # the process maybe has nothing to send yet
                        self._handle_problem(process)
                        continue

                    raw = self._buffer.get(process, '') + buf
                    if self._command_too_long(process, raw):
                        continue

                    for line in self._complete_lines(process, raw):
                        consumed_data = True
                        if line.startswith('debug '):
                            log.warning(
                                lazymsg('api.debug.received process={pr} info={info}', pr=process, info=line[6:]), 'api'
                            )
                        else:
                            log.debug(
                                lazymsg('api.command.received process={pr} command={ln}', pr=process, ln=line),
                                'processes',
                            )
                            yield (process, formated(line))

                except OSError as exc:
                    self._handle_read_error(process, exc)
                    continue
                except StopIteration:
                    if not consumed_data:
                        self._handle_problem(process)
                    continue

                # proc.poll returns None if the process is still fine
                # -[signal], like -15, if the process was terminated
                if poll is not None:
                    self._handle_problem(process)
                    return

            except KeyError:
                # the process was removed from _process while we were reading it, which
                # _handle_problem does; there is nothing left to poll and nothing to fix
                log.debug(lazymsg('process.vanished process={p}', p=process), 'processes')
            except (subprocess.CalledProcessError, OSError, ValueError):
                self._handle_problem(process)

    def setup_async_readers(self, loop: asyncio.AbstractEventLoop) -> None:
        """Setup async readers for API process stdout using loop.add_reader()

        This integrates API process communication with the asyncio event loop.
        Instead of using select.poll() (which doesn't work with asyncio), we
        register callbacks that are invoked when data is available.

        Args:
            loop: The asyncio event loop to register readers with
        """
        self._async_mode = True
        self._loop = loop

        # Register reader for each existing process
        for process_name in self._process:
            proc = self._process[process_name]
            if proc.stdout:
                fd = proc.stdout.fileno()
                # Register callback to be called when stdout has data available
                loop.add_reader(fd, self._async_reader_callback, process_name)
                log.debug(lazymsg('async.reader.registered process={p} fd={fd}', p=process_name, fd=fd), 'processes')

    def _async_reader_callback(self, process_name: str) -> None:
        """Callback invoked by event loop when API process stdout has data

        This is called automatically by asyncio when data is available.
        It reads the data, buffers incomplete lines, and queues complete
        commands for processing, until the queue is full (MAX_QUEUED_COMMANDS).
        """
        if process_name not in self._process:
            # _handle_problem removed the process between the event loop deciding there
            # was data and this callback running. The reader went with it in _terminate,
            # so there is nothing left to undo here.
            return

        try:
            exited = self._process[process_name].poll() is not None

            # Read available data (non-blocking) - use os.read() directly on FD
            # to avoid blocking even with O_NONBLOCK set on the descriptor
            # Note: We read in larger chunks for efficiency, and received_async() hands
            # every complete command to the same reactor pass
            fd = self._get_stdout(process_name).fileno()
            raw_data = os.read(fd, self.READ_OCTETS)

            if exited and not raw_data:
                # Process exited - EOF received
                # CRITICAL: Remove reader BEFORE calling _handle_problem to avoid race
                self._remove_reader(fd, process_name, 'exited')
                self._handle_problem(process_name)
                return

            if not self._queue_read(process_name, raw_data):
                self._handle_problem(process_name)
                return

            # Check if process exited
            if exited and self._drain_exited(process_name, fd):
                # CRITICAL: Remove reader BEFORE calling _handle_problem to avoid race
                self._remove_reader(fd, process_name, 'exited')
                self._handle_problem(process_name)
            elif len(self._command_queue) >= self.MAX_QUEUED_COMMANDS:
                self._remove_reader(fd, process_name, 'queue full')
                self._paused.add(process_name)

        except OSError as exc:
            # take the reader off first: a descriptor which raises on every read would
            # otherwise have the event loop call us back forever
            self._drop_reader(process_name, 'oserror')

            if not exc.errno or exc.errno in error.fatal:
                self._handle_problem(process_name)
            elif exc.errno not in error.block:
                log.debug(lazymsg('process.error.unexpected errno={errstr}', errstr=errstr(exc)), 'processes')
        except (KeyError, AttributeError) as exc:
            # as above: stop the event loop calling us back into the same exception
            self._drop_reader(process_name, 'exception')

            log.debug(lazymsg('async.reader.exception process={p} error={e}', p=process_name, e=exc), 'processes')
            self._handle_problem(process_name)

    def _queue_read(self, process_name: str, raw_data: bytes) -> bool:
        """Queue the lines one read completes, and keep the rest: False for a line past the size limit."""
        raw = self._buffer.get(process_name, '') + self._decoded(process_name, raw_data)
        if '\n' not in raw and len(raw) > self.MAX_COMMAND_SIZE:
            log.error(
                lazymsg('api.command.oversized process={pn} size={size}', pn=process_name, size=len(raw)),
                'processes',
            )
            self._buffer.pop(process_name, None)
            return False
        self._buffer[process_name] = self._queue_lines(process_name, raw)
        return True

    def _drain_exited(self, process_name: str, fd: int) -> bool:
        """Read what a helper left in its pipe when it exited: False when the queue filled first.

        One read does not empty a pipe, and letting go of it then lost every command after
        the first 16384 octets of a helper which writes its routes and ends. With the queue
        full the caller pauses the helper as it does a running one, and its exit is acted on
        once the rest has been read.
        """
        for _ in range(self.MAX_READS_AFTER_EXIT):
            if len(self._command_queue) >= self.MAX_QUEUED_COMMANDS:
                return False
            try:
                raw_data = os.read(fd, self.READ_OCTETS)
            except BlockingIOError:
                # empty, and not at its end: a child of the helper still holds it open
                return True
            if not raw_data or not self._queue_read(process_name, raw_data):
                return True
        return True

    def _queue_lines(self, process_name: str, raw: str) -> str:
        """Queue each complete line of `raw` as a command: what is left of the last line.

        Every available command is queued here, received_async() hands them to the
        reactor together so a peer never sees half of what was written at once.
        """
        # bounded: each turn takes a line, and a newline, off raw
        while '\n' in raw:
            line, raw = raw.split('\n', 1)
            line = line.rstrip()

            if line.startswith('debug '):
                log.warning(
                    lazymsg('api.debug.received process={pn} info={info}', pn=process_name, info=line[6:]), 'api'
                )
                continue
            log.debug(lazymsg('api.command.received process={pn} command={ln}', pn=process_name, ln=line), 'processes')
            self._command_queue.append((process_name, formated(line)))
        self.wake()
        return raw

    def waiting(self) -> bool:
        """Whether a command is queued for the reactor, or a write for a helper whose pipe has room.

        A helper whose last write hit EAGAIN is in _pipe_full_since: spinning on it cannot
        make it read faster, so the loop waits its idle interval before trying again.
        """
        if self._command_queue:
            return True
        return any(queue and name not in self._pipe_full_since for name, queue in self._write_queue.items())

    def received_async(self) -> Generator[tuple[str, str], None, None]:
        """Async-compatible version of received() that yields buffered commands

        In async mode, commands are read by callbacks registered with the event
        loop and buffered in _command_queue. Every command queued so far is handed
        to the same reactor pass, up to MAX_COMMANDS_PER_PASS.

        One command per pass let a peer flush between two lines a helper wrote
        together: "announce A" then "withdraw B" in one write could reach the peer
        as A before B was withdrawn, depending on a timer.

        Yields:
            Tuple of (process_name, command) for each buffered command
        """
        self._resume_readers()
        for _ in range(min(len(self._command_queue), self.MAX_COMMANDS_PER_PASS)):
            # the reactor runs each command before asking for the next, and one may
            # take the queue with it (a helper stopped, a reload)
            if not self._command_queue:
                return
            service, command = self._command_queue.popleft()
            left = self._left_behind.get(service, 0)
            # before it is applied: were applying it to stop the helper, what that one leaves
            # behind is counted then
            if left:
                self._left_behind[service] = left - 1
            self._applying = service
            self._applying_left_behind = left > 0
            try:
                yield service, command
            finally:
                self._applying = ''
            if self._left_behind.get(service) == 0:
                self._end_left_behind(service)

    def _resume_readers(self) -> None:
        """Read again the helpers paused on a full queue, once it has room for a pass more."""
        if not self._paused or len(self._command_queue) > self.MAX_QUEUED_COMMANDS - self.MAX_COMMANDS_PER_PASS:
            return
        paused, self._paused = self._paused, set()
        if not (self._async_mode and self._loop):
            return
        for process_name in paused:
            process = self._process.get(process_name)
            # gone meanwhile, or started again with a reader of its own
            if process is None or process.stdout is None or process.stdout.closed:
                continue
            self._loop.add_reader(process.stdout.fileno(), self._async_reader_callback, process_name)

    def _log_response(self, process: str, string: str) -> None:
        """Log one line on its way to a helper, at the level which suits what it is.

        A bare ACK is noise once the API is known to work, while a content response is
        the thing an operator turned logging up to see, so the two do not share a level.
        """
        # Log API command response
        # Use warning level (like 'debug' commands from processes) to make it visible
        # when debug logging is enabled, especially for JSON/content responses
        from exabgp.reactor.api.response.answer import Answer

        # Check if this is a simple acknowledgment (done/error/shutdown in text or JSON)
        is_simple_ack = string in (
            Answer.text_done,
            Answer.text_error,
            Answer.text_shutdown,
            Answer.json_done,
            Answer.json_error,
            Answer.json_shutdown,
        )

        if is_simple_ack:
            # Simple ACK - use debug level
            log.debug(lazymsg('api.response.ack process={p} response={r}', p=process, r=string), 'processes')
        else:
            # Content response (JSON, text data, etc.) - use warning level to match
            # the visibility of 'debug' commands from external processes
            log.warning(lazymsg('api.response.content process={p} response={r}', p=process, r=string), 'api')

    def _wait_until_writable(self, process: str, stdin_fd: int, poll_timeout_ms: int, elapsed_ms: int) -> int:
        """Wait one poll interval for a full pipe to take more data, and report the time spent.

        The deadline stays with the caller: this waits exactly once, so the write loop
        keeps the single place which decides a helper has had long enough.
        """
        poller = select.poll()
        poller.register(stdin_fd, select.POLLOUT)
        ready = poller.poll(poll_timeout_ms)
        elapsed_ms += poll_timeout_ms

        if not ready:
            log.debug(
                lazymsg('process.write.waiting process={p} elapsed={e}ms', p=process, e=elapsed_ms),
                'processes',
            )
        return elapsed_ms

    def _write_blocking(self, process: str, data: bytes) -> bool:
        """Push every byte of one line into a helper's stdin, waiting while the pipe is full.

        Sync mode only. In async mode the same bytes are queued for flush_write_queue(),
        because blocking here would stop the event loop which drains the helper's stdout.
        """
        # Sync mode - non-blocking write with poll() for writability
        # Uses os.write() directly to handle partial writes correctly.
        # When buffer is full (EAGAIN), polls for writability with timeout.
        stdin_fd = self._get_stdin(process).fileno()
        total_written = 0
        total_len = len(data)

        # Maximum time to wait for writes (prevents indefinite blocking)
        max_wait_ms = 5000  # 5 seconds total
        poll_timeout_ms = 100  # 100ms per poll attempt
        elapsed_ms = 0

        while total_written < total_len:
            try:
                written = os.write(stdin_fd, data[total_written:])
                if written > 0:
                    total_written += written
                    log.debug(
                        lazymsg(
                            'process.write.progress process={p} written={w} total={t}',
                            p=process,
                            w=total_written,
                            t=total_len,
                        ),
                        'processes',
                    )
            except OSError as exc:
                if exc.errno == errno.EPIPE:
                    self._mark_broken(process)
                    log.debug(lazymsg('process.write.failed process={p} reason=broken_pipe', p=process), 'processes')
                    raise ProcessError from None
                elif exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    # Buffer full - wait for writability with timeout
                    if elapsed_ms >= max_wait_ms:
                        log.warning(
                            lazymsg(
                                'process.write.timeout process={p} written={w} total={t}',
                                p=process,
                                w=total_written,
                                t=total_len,
                            ),
                            'processes',
                        )
                        # Return False to indicate incomplete write
                        # The reactor can retry later or handle the failure
                        return False

                    elapsed_ms = self._wait_until_writable(process, stdin_fd, poll_timeout_ms, elapsed_ms)
                    continue
                elif exc.errno == errno.EINTR:
                    # Interrupted by signal, retry immediately
                    continue
                else:
                    # Unexpected error
                    self._mark_broken(process)
                    log.debug(
                        lazymsg('process.write.error process={p} error={e}', p=process, e=errstr(exc)),
                        'processes',
                    )
                    raise ProcessError from None

        return True

    def write(self, process: str, string: str | None, peer_or_neighbor: Neighbor | Peer | None = None) -> bool:
        if string is None:
            return True

        if process not in self._process:
            return False

        # an event names the neighbor it is about, an answer does not
        if peer_or_neighbor is None and self._is_for_the_dead(process):
            log.debug(
                lazymsg('api.answer.dropped process={p} reason=asked by one which exited', p=process), 'processes'
            )
            return False

        self._log_response(process, string)

        data = f'{string}\n'.encode()

        # In async mode, queue the write instead of blocking
        if self._async_mode:
            if process not in self._write_queue:
                self._write_queue[process] = collections.deque()
            self._write_queue[process].append(data)
            log.debug(lazymsg('async.write.queued process={p} bytes={b}', p=process, b=len(data)), 'processes')
            # the reactor is what flushes the queue, and a peer task may be what filled it
            self.wake()
            return True

        return self._write_blocking(process, data)

    async def write_async(self, process: str, string: str | None, neighbor: Neighbor | None = None) -> bool:
        """Async version of write() - non-blocking write to API process stdin

        Uses os.write() on non-blocking fd to write without blocking the event loop.
        This prevents deadlock in async mode where blocking write would prevent
        reading from API process stdout.

        Note: Currently unused - async writes go through write() + flush_write_queue().
        Kept for potential future direct async write needs.
        """
        if string is None:
            return True

        if process not in self._process:
            return False

        # Log API command response
        # Use warning level (like 'debug' commands from processes) to make it visible
        # when debug logging is enabled, especially for JSON/content responses
        from exabgp.reactor.api.response.answer import Answer

        # Check if this is a simple acknowledgment (done/error/shutdown in text or JSON)
        is_simple_ack = string in (
            Answer.text_done,
            Answer.text_error,
            Answer.text_shutdown,
            Answer.json_done,
            Answer.json_error,
            Answer.json_shutdown,
        )

        if is_simple_ack:
            # Simple ACK - use debug level
            log.debug(lazymsg('api.response.ack process={p} response={r}', p=process, r=string), 'processes')
        else:
            # Content response (JSON, text data, etc.) - use warning level to match
            # the visibility of 'debug' commands from external processes
            log.warning(lazymsg('api.response.content process={p} response={r}', p=process, r=string), 'api')

        data = f'{string}\n'.encode()

        # Get stdin file descriptor (non-blocking, set in _start())
        stdin_fd = self._get_stdin(process).fileno()

        try:
            # Use os.write for non-blocking write (same as flush_write_queue)
            written = os.write(stdin_fd, data)
            if written < len(data):
                # Partial write - queue remainder for later flush
                if process not in self._write_queue:
                    self._write_queue[process] = collections.deque()
                self._write_queue[process].append(data[written:])
        except OSError as exc:
            self._mark_broken(process)
            if exc.errno == errno.EAGAIN or exc.errno == errno.EWOULDBLOCK:
                # Buffer full - queue for later
                if process not in self._write_queue:
                    self._write_queue[process] = collections.deque()
                self._write_queue[process].append(data)
            elif exc.errno == errno.EPIPE:
                log.debug(lazymsg('process.write.failed reason=broken_pipe'), 'processes')
                raise ProcessError from None
            else:
                log.debug(
                    lazymsg('process.write.error error={e}', e=errstr(exc)),
                    'processes',
                )
                raise ProcessError from None

        return True

    def get_queue_size(self, process: str) -> int:
        """Get the current write queue size for a process.

        Args:
            process: Process name

        Returns:
            Number of items in write queue, or 0 if no queue exists
        """
        if process not in self._write_queue:
            return 0
        return len(self._write_queue[process])

    def get_queue_stats(self) -> dict[str, dict[str, int]]:
        """Get write queue statistics for all processes.

        Returns:
            Dict mapping process name to {'items': count, 'bytes': total_bytes}
        """
        stats = {}
        for process_name, queue in self._write_queue.items():
            total_bytes = sum(len(data) for data in queue)
            stats[process_name] = {
                'items': len(queue),
                'bytes': total_bytes,
            }
        return stats

    async def write_with_backpressure(self, process: str, string: str) -> bool:
        """Write to process with backpressure support (async mode only).

        Waits if write queue exceeds HIGH_WATER mark, resumes when it drops below LOW_WATER.
        Automatically flushes queue while waiting.

        Args:
            process: Process name
            string: String to write

        Returns:
            True if write succeeded, False if process doesn't exist

        Raises:
            ProcessError: If write fails or times out
        """
        if not self._async_mode:
            # Fall back to sync write in sync mode
            return self.write(process, string)

        if process not in self._process:
            return False

        # Apply backpressure if queue is too large
        queue_size = self.get_queue_size(process)
        if queue_size > self.WRITE_QUEUE_HIGH_WATER:
            log.warning(
                lazymsg(
                    'async.write.backpressure process={p} queue_size={qs} threshold={hw}',
                    p=process,
                    qs=queue_size,
                    hw=self.WRITE_QUEUE_HIGH_WATER,
                ),
                'processes',
            )

            # Wait for queue to drain below low water mark
            max_wait_iterations = 100  # 10 seconds at 100ms per iteration
            iterations = 0
            while self.get_queue_size(process) > self.WRITE_QUEUE_LOW_WATER:
                await asyncio.sleep(0.1)
                await self.flush_write_queue()
                iterations += 1
                if iterations >= max_wait_iterations:
                    log.error(
                        lazymsg('async.write.backpressure.timeout process={p}', p=process),
                        'processes',
                    )
                    raise ProcessError(f'Write queue backpressure timeout for process {process}')

            log.debug(
                lazymsg('async.write.backpressure.released process={p} iterations={i}', p=process, i=iterations),
                'processes',
            )

        # Queue the write (regular write() handles queueing in async mode)
        return self.write(process, string)

    def _defer_or_drop_queue(
        self, process_name: str, queue: collections.deque[bytes], data: bytes, exc: OSError
    ) -> None:
        """Decide what a failed queued write means for the line and for the queue.

        A full pipe is temporary, so the line goes back at the front for the next flush.
        Anything else says the helper is gone: it is marked broken and its queue is
        dropped, because per client state which outlives its client is a slow leak.
        """
        if exc.errno == errno.EAGAIN or exc.errno == errno.EWOULDBLOCK:
            # Buffer full, put data back and try next iteration
            queue.appendleft(data)
            log.debug(lazymsg('async.write.deferred process={p} reason=buffer_full', p=process_name), 'processes')
            self._stop_unread_answers(process_name, queue)
            return
        if exc.errno == errno.EPIPE:
            # Broken pipe - process died
            self._mark_broken(process_name)
            log.debug(lazymsg('async.write.failed process={p} reason=broken_pipe', p=process_name), 'processes')
            self._pipe_full_since.pop(process_name, None)
            self._cut_answer.discard(process_name)
            del self._write_queue[process_name]
            return
        # Other error
        self._mark_broken(process_name)
        log.debug(
            lazymsg('async.queue.flush.error process={pn} error={e}', pn=process_name, e=errstr(exc)),
            'processes',
        )
        self._pipe_full_since.pop(process_name, None)
        self._cut_answer.discard(process_name)
        del self._write_queue[process_name]

    def _stop_unread_answers(self, process_name: str, queue: collections.deque[bytes]) -> None:
        """Stop answering a helper which does not read its answers.

        ExaBGP 5.x stopped altogether once such a helper's pipe was full; queueing the
        answers instead grows ExaBGP's memory for as long as the helper runs. When the pipe
        has stayed full for UNREAD_ANSWERS_SECONDS and everything waiting is an answer, the
        helper gets no more answers (as after `session ack silence`) and the queued ones are
        dropped. Anything else in the queue was asked for by the helper, and is kept, as is the
        end of an answer the pipe took the start of: the next line would be read as part of it.
        """
        now = time.monotonic()
        since = self._pipe_full_since.setdefault(process_name, now)
        if now - since < self.UNREAD_ANSWERS_SECONDS:
            return
        kept = 1 if process_name in self._cut_answer else 0
        assert len(queue) >= kept, 'the end of a cut answer is the first of its queue'
        if len(queue) == kept or not all(_is_answer(data) for data in islice(queue, kept, None)):
            return
        log.warning(
            lazymsg(
                'api.answers.unread process={p} unread={u} dropped={d} the helper does not read its answers, '
                'it will not be sent any more',
                p=process_name,
                u=_unread_bytes(self._get_stdin(process_name).fileno()),
                d=len(queue) - kept,
            ),
            'processes',
        )
        while len(queue) > kept:
            queue.pop()
        self._ack[process_name] = False
        self._pipe_full_since.pop(process_name, None)

    def _drain_queue(self, process_name: str, queue: collections.deque[bytes], stdin_fd: int, budget: int) -> None:
        """Write at most `budget` queued lines to one helper.

        Every line popped counts against the budget, whether it reached the descriptor or
        went back on the queue: the budget bounds how long the reactor spends in here, it
        does not count successes.
        """
        taken = 0
        while queue and taken < budget:
            data = queue.popleft()
            taken += 1

            try:
                if not data:
                    continue
                # Use os.write for non-blocking write
                log.debug(
                    lazymsg(
                        'async.write.attempt process={p} fd={fd} bytes={b}',
                        p=process_name,
                        fd=stdin_fd,
                        b=len(data),
                    ),
                    'processes',
                )
                written = os.write(stdin_fd, data)
                log.debug(lazymsg('async.write.result process={p} written={w}', p=process_name, w=written), 'processes')
                if written > 0:
                    self._pipe_full_since.pop(process_name, None)
                if written < len(data):
                    # Partial write - put remaining data back
                    if _is_answer(data):
                        self._cut_answer.add(process_name)
                    queue.appendleft(data[written:])
                    log.debug(
                        lazymsg(
                            'async.write.partial process={p} written={w} total={t}',
                            p=process_name,
                            w=written,
                            t=len(data),
                        ),
                        'processes',
                    )
                    break
                self._cut_answer.discard(process_name)
                log.debug(lazymsg('async.write.flushed process={p} bytes={b}', p=process_name, b=written), 'processes')
            except OSError as exc:
                self._defer_or_drop_queue(process_name, queue, data, exc)
                break

    async def flush_write_queue(self) -> None:
        """Flush all queued writes to API processes (async mode only)

        Called by main loop to drain the write queue without blocking.
        Writes up to BATCH_SIZE lines to each helper then yields control, to keep the reactor
        responsive. The bound is for each: shared, the first helper with that many lines
        waiting at every flush took it all, and the others were never answered.
        """
        if not self._async_mode:
            return

        # Max items to write to one helper before yielding - keeps reactor responsive
        BATCH_SIZE = 10

        # Debug: Log queue status
        if self._write_queue:
            for p, q in self._write_queue.items():
                if q:
                    log.debug(lazymsg('async.queue.flushing process={pn} items={cnt}', pn=p, cnt=len(q)), 'processes')

        for process_name in list(self._write_queue.keys()):
            if process_name not in self._process:
                # Process terminated, clear its queue
                del self._write_queue[process_name]
                continue

            queue = self._write_queue[process_name]
            if not queue:
                continue

            # Get stdin FD
            try:
                stdin_fd = self._get_stdin(process_name).fileno()
            except (AttributeError, ValueError):
                # Stdin closed or invalid
                log.debug(
                    lazymsg('async.queue.flush.failed process={p} reason=stdin_closed', p=process_name), 'processes'
                )
                del self._write_queue[process_name]
                continue

            self._drain_queue(process_name, queue, stdin_fd, BATCH_SIZE)

        # Always yield control after processing
        await asyncio.sleep(0)

    def _answer_sync(self, service: str, string: str, force: bool = False) -> None:
        # Check per-process ACK state
        process_ack = self._ack[service]
        if force or process_ack:
            # NOTE: Do not convert to f-string! F-strings with backslash escapes in
            # expressions (like \n in .replace()) require Python 3.12+.
            # This project supports Python 3.8+, so we must use % formatting.
            log.debug(
                lazymsg('api.answer service={s} response={r}', s=service, r=string.replace('\n', '\\n')), 'processes'
            )
            self.write(service, string)

    async def _answer(self, service: str, string: str, force: bool = False) -> None:
        """Async version of _answer() - non-blocking response to API process

        Queues the write and flushes immediately to ensure response delivered
        before callback returns (prevents race condition).
        """
        process_ack = self._ack[service]
        if force or process_ack:
            log.debug(
                lazymsg('api.answer.async service={s} response={r}', s=service, r=string.replace('\n', '\\n')),
                'processes',
            )
            self.write(service, string)  # Queue write
            await self.flush_write_queue()  # Flush immediately

    def answer_done_sync(self, service: str, force: bool = False) -> None:
        """Send ACK/done response to API process

        In async mode, this returns a coroutine that must be awaited.
        In sync mode, this blocks until write completes.
        """
        # In async mode, caller must use answer_done() instead
        # This sync version will block and cause deadlock in async mode
        if self._async_mode:
            # This should not be called in async mode - caller should use answer_done()
            # But for compatibility during migration, we can detect this
            log.warning(
                lazymsg('api.answer.mode.mismatch service={s} mode=async expected=answer_done', s=service),
                'processes',
            )

        if self._ackjson[service]:
            self._answer_sync(service, Answer.json_done, force=force)
        else:
            self._answer_sync(service, Answer.text_done, force=force)

    async def answer_done(self, service: str, force: bool = False) -> None:
        """Async version of answer_done() - non-blocking ACK to API process

        Queues the write and flushes immediately to ensure ACK delivered
        before callback returns (prevents race condition).
        """
        log.debug(lazymsg('api.answer.done.async service={s}', s=service), 'processes')
        if self._ackjson[service]:
            self._answer_sync(service, Answer.json_done, force=force)
        else:
            self._answer_sync(service, Answer.text_done, force=force)
        # Flush immediately to ensure ACK delivered before callback returns
        log.debug(lazymsg('api.flush.async.start service={s}', s=service), 'processes')
        await self.flush_write_queue()
        log.debug(lazymsg('api.flush.async.complete service={s}', s=service), 'processes')

    def _error_detail(self, service: str, message: str) -> str:
        """Why a command failed, as the helper reads it: JSON for API 6, which is JSON only.

        Most commands wrote `error: <why>` to every helper, while group and api version wrote
        `{"error": "<why>"}`, so an API 6 helper had to read both. API 4 keeps the text 5.x wrote.
        """
        if self._ackjson[service] or self.api_version(service) == API_V6:
            return json.dumps({'error': message}, default=json_number)
        return f'error: {message}'

    def answer_error_sync(self, service: str, message: str = '') -> None:
        """Send error response, optionally with descriptive message"""
        if message:
            # Send error details before the error marker
            self._answer_sync(service, self._error_detail(service, message))

        # Send standard error markers
        if self._ackjson[service]:
            self._answer_sync(service, Answer.json_error)
            # Send error marker after JSON error for consistency with text API
            self._answer_sync(service, Answer.text_error, force=True)
        else:
            self._answer_sync(service, Answer.text_error)

    async def answer_error(self, service: str, message: str = '') -> None:
        """Async version of answer_error() - non-blocking error response to API process"""
        if message:
            # Send error details before the error marker
            await self._answer(service, self._error_detail(service, message))

        # Send standard error markers
        if self._ackjson[service]:
            await self._answer(service, Answer.json_error)
            # Send error marker after JSON error for consistency with text API
            await self._answer(service, Answer.text_error, force=True)
        else:
            await self._answer(service, Answer.text_error)

    async def answer(self, service: str, data: object) -> None:
        """Send JSON-serializable data to an API process, as the answer to its command.

        This is what the command answers, not its acknowledgement, so it is written whether
        ack is enabled or not: `session ack disable` drops done and error, and nothing else.

        Args:
            service: The service/process name to send to
            data: JSON-serializable data (dict, list, etc.) to send as response
        """
        import json

        self.write(service, json.dumps(data, default=json_number))
        await self.flush_write_queue()

    def set_ack(self, service: str, enabled: bool) -> None:
        """Set ACK state for a specific service/process"""
        if self._is_for_the_dead(service):
            return
        self._ack[service] = enabled
        log.debug(lazymsg('api.ack.set service={s} enabled={e}', s=service, e=enabled), 'processes')

    def get_ack(self, service: str) -> bool:
        """Get ACK state for a specific service/process"""
        return self._ack[service]

    def set_sync(self, service: str, enabled: bool) -> None:
        """Set sync mode for a specific service/process.

        When sync mode is enabled, API commands wait for routes to be
        flushed to wire before sending ACK response.
        """
        if self._is_for_the_dead(service):
            return
        self._sync[service] = enabled
        log.debug(lazymsg('api.sync.set service={s} enabled={e}', s=service, e=enabled), 'processes')

    def get_sync(self, service: str) -> bool:
        """Get sync mode for a specific service/process (default: False)"""
        return self._sync.get(service, False)

    def _notify(self, neighbor: Neighbor, event: str) -> Generator[str, None, None]:
        if not neighbor.api:
            return
        yield from neighbor.api.get(event, [])

    # invalid-name
    @silenced
    def up(self, neighbor: Neighbor) -> None:
        for process in self._notify(neighbor, 'neighbor-changes'):
            self.write(process, self._encoder[process].up(neighbor), neighbor)

    @silenced
    def connected(self, neighbor: Neighbor) -> None:
        for process in self._notify(neighbor, 'neighbor-changes'):
            self.write(process, self._encoder[process].connected(neighbor), neighbor)

    @silenced
    def down(self, neighbor: Neighbor, reason: str) -> None:
        for process in self._notify(neighbor, 'neighbor-changes'):
            self.write(process, self._encoder[process].down(neighbor, reason), neighbor)

    @silenced
    def negotiated(self, neighbor: Neighbor, negotiated: Negotiated) -> None:
        for process in self._notify(neighbor, 'negotiated'):
            self.write(process, self._encoder[process].negotiated(neighbor, negotiated), neighbor)

    @silenced
    def fsm(self, neighbor: Neighbor, fsm: FSM) -> None:
        for process in self._notify(neighbor, 'fsm'):
            self.write(process, self._encoder[process].fsm(neighbor, fsm), neighbor)

    @silenced
    def signal(self, neighbor: Neighbor, signal: int) -> None:
        for process in self._notify(neighbor, 'signal'):
            self.write(process, self._encoder[process].signal(neighbor, signal), neighbor)

    @silenced
    def packets(
        self,
        neighbor: Neighbor,
        direction: str,
        category: MessageCode,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> None:
        for process in self._notify(neighbor, f'{direction}-packets'):
            self.write(
                process,
                self._encoder[process].packets(neighbor, direction, category, header, body, negotiated),
                neighbor,
            )

    @silenced
    def notification(
        self,
        neighbor: Neighbor,
        direction: str,
        message: Notification,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> None:
        for process in self._notify(neighbor, 'neighbor-changes'):
            self.write(
                process,
                self._encoder[process].notification(neighbor, direction, message, header, body, negotiated),
                neighbor,
            )

    @silenced
    def message(
        self,
        message_id: MessageCode,
        peer: Peer,
        direction: str,
        message: Message,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> None:
        self._dispatch[message_id](self, peer, direction, message, negotiated, header, body)

    # notifications are handled in the loop as they use different arguments

    @register_process(Message.CODE.OPEN)
    def _open(
        self, peer: Peer, direction: str, message: Open, negotiated: Negotiated, header: bytes, body: bytes
    ) -> None:
        for process in self._notify(peer.neighbor, f'{direction}-{Message.CODE.OPEN.SHORT}'):
            self.write(
                process, self._encoder[process].open(peer.neighbor, direction, message, header, body, negotiated), peer
            )

    @register_process(Message.CODE.UPDATE)
    def _update(
        self, peer: Peer, direction: str, update: Update, negotiated: Negotiated, header: bytes, body: bytes
    ) -> None:
        # Encoders take the decoded UpdateCollection; an EOR's is marked as an End-of-RIB
        update_collection = update.data
        for process in self._notify(peer.neighbor, f'{direction}-{Message.CODE.UPDATE.SHORT}'):
            self.write(
                process,
                self._encoder[process].update(peer.neighbor, direction, update_collection, header, body, negotiated),
                peer,
            )

    @register_process(Message.CODE.NOTIFICATION)
    def _notification(
        self, peer: Peer, direction: str, message: Notification, negotiated: Negotiated, header: bytes, body: bytes
    ) -> None:
        for process in self._notify(peer.neighbor, f'{direction}-{Message.CODE.NOTIFICATION.SHORT}'):
            self.write(
                process,
                self._encoder[process].notification(peer.neighbor, direction, message, header, body, negotiated),
                peer,
            )

    # unused-argument, must keep the API
    @register_process(Message.CODE.KEEPALIVE)
    def _keepalive(
        self, peer: Peer, direction: str, keepalive: Any, negotiated: Negotiated, header: bytes, body: bytes
    ) -> None:
        for process in self._notify(peer.neighbor, f'{direction}-{Message.CODE.KEEPALIVE.SHORT}'):
            self.write(
                process, self._encoder[process].keepalive(peer.neighbor, direction, header, body, negotiated), peer
            )

    @register_process(Message.CODE.ROUTE_REFRESH)
    def _refresh(
        self, peer: Peer, direction: str, refresh: RouteRefresh, negotiated: Negotiated, header: bytes, body: bytes
    ) -> None:
        for process in self._notify(peer.neighbor, f'{direction}-{Message.CODE.ROUTE_REFRESH.SHORT}'):
            self.write(
                process,
                self._encoder[process].refresh(peer.neighbor, direction, refresh, header, body, negotiated),
                peer,
            )

    @register_process(Message.CODE.OPERATIONAL)
    def _operational(
        self,
        peer: Peer,
        direction: str,
        operational: Operational,
        negotiated: Negotiated,
        header: bytes,
        body: bytes,
    ) -> None:
        for process in self._notify(peer.neighbor, f'{direction}-{Message.CODE.OPERATIONAL.SHORT}'):
            self.write(
                process,
                self._encoder[process].operational(
                    peer.neighbor,
                    direction,
                    operational.CATEGORY,
                    operational,
                    header,
                    body,
                    negotiated,
                ),
                peer,
            )
