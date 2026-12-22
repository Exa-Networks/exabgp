"""pipe.py

Created by Thomas Mangin on <unset>.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import select
import signal
import stat
import sys
import time
import traceback

from exabgp.reactor.network.error import error
from exabgp.util.backlog import Backlog
from exabgp.util.isolated import isolated

kb = 1024
mb = kb * 1024

# a single API command must fit in one line, and the backlog is what we could not forward yet
MAX_COMMAND_SIZE = mb


def command_too_large(pending: bytes, limit: int = MAX_COMMAND_SIZE) -> bool:
    """Whether what has been read can never be dispatched and must stop growing.

    A command is dispatched on its newline, so bytes with no newline in them are a command
    still arriving. If they pass the limit, no newline is coming: either the sender is
    broken or it is trying to make us hold its data forever.

    This is a function so that a test can hand it bytes. The checks it replaced were tested
    by reading this file as text and asserting the constant's name appeared in it, which is
    a test that passes whether or not the comparison is still there: neutering all three
    comparisons left the whole suite green.
    """
    return b'\n' not in pending and len(pending) > limit


MAX_BACKLOG_SIZE = 100 * mb

# how much is read at once: a command is short, and an answer can be all the routes there are
COMMAND_READ_SIZE = kb
ANSWER_READ_SIZE = 64 * kb


def named_pipe(root: str, pipename: str = 'exabgp') -> list[str]:
    locations = [
        '/run/exabgp/',
        f'/run/{os.getuid()}/',
        '/run/',
        '/var/run/exabgp/',
        f'/var/run/{os.getuid()}/',
        '/var/run/',
        root + '/run/exabgp/',
        root + f'/run/{os.getuid()}/',
        root + '/run/',
        root + '/var/run/exabgp/',
        root + f'/var/run/{os.getuid()}/',
        root + '/var/run/',
    ]
    for location in locations:
        cli_in = location + pipename + '.in'
        cli_out = location + pipename + '.out'

        try:
            if not stat.S_ISFIFO(os.stat(cli_in).st_mode):
                continue
            if not stat.S_ISFIFO(os.stat(cli_out).st_mode):
                continue
        except OSError:
            continue
        os.environ['exabgp_cli_pipe'] = location
        return [location]
    return locations


def env(app: str, section: str, name: str, default: str) -> str:
    r = os.environ.get(f'{app}.{section}.{name}', None)
    if r is None:
        r = os.environ.get(f'{app}_{section}_{name}', None)
    if r is None:
        return default
    return r


def check_fifo(name: str) -> bool:
    """Whether name is a named pipe this process can use, saying why on stderr when it is not.

    stderr and not stdout, and that is not only convention. One of the callers is Control,
    where stdout IS the pipe to the daemon: `loop()` writes 'session ack enable' and every
    command down `sys.stdout.fileno()`. So each of these reports used to be written to the
    daemon and read as a line of command input, rather than by the operator as an error.
    `run.py`'s own reset path already used stderr here; these three were the outliers.

    Two of the three also never flushed, so on the paths which return rather than exit the
    line could sit in the buffer behind whatever came next.
    """
    try:
        if not stat.S_ISFIFO(os.stat(name).st_mode):
            sys.stderr.write(f'error: a file exist which is not a named pipe ({os.path.abspath(name)})\n')
            sys.stderr.flush()
            return False

        if not os.access(name, os.R_OK):
            sys.stderr.write(
                f'error: a named pipe exists and we can not read/write to it ({os.path.abspath(name)})\n',
            )
            sys.stderr.flush()
            return False
        return True
    except OSError:
        sys.stderr.write(f'error: could not access the named pipe {os.path.abspath(name)}\n')
        sys.stderr.flush()
        return False


class Control:
    terminating = False

    def __init__(self, location: str) -> None:
        self.send = location + env('exabgp', 'api', 'pipename', 'exabgp') + '.out'
        self.recv = location + env('exabgp', 'api', 'pipename', 'exabgp') + '.in'
        self.r_pipe: int | None = None

    def init(self) -> bool:
        # obviously this is vulnerable to race conditions ... if an attacker can create fifo in the folder

        if not check_fifo(self.recv):
            self.terminate()
            sys.exit(1)

        if not check_fifo(self.send):
            self.terminate()
            sys.exit(1)

        signal.signal(signal.SIGINT, self.terminate)
        signal.signal(signal.SIGTERM, self.terminate)
        return True

    def cleanup(self) -> None:
        def _close(pipe: int | None) -> None:
            if pipe:
                # We are tearing the process down, so a descriptor which refuses to close is
                # already as closed as we need it to be.
                with contextlib.suppress(OSError, TypeError):
                    os.close(pipe)

        _close(self.r_pipe)

    def terminate(self, ignore: object = None, me: object = None) -> None:
        # if the named pipe is open, and remove_fifo called
        # do not ignore a second signal
        if self.terminating:
            sys.exit(1)
        self.terminating = True

        self.cleanup()

    def read_on(self, reading: list[int | None]) -> list[int]:
        sleep_time = 1000

        poller = select.poll()
        for io in reading:
            if io is not None:
                poller.register(io, select.POLLIN | select.POLLPRI | select.POLLHUP | select.POLLNVAL | select.POLLERR)

        # compiled, a signal taken since the last call is only recorded, and nothing here would
        # run its handler: this does, and changes no mask
        signal.pthread_sigmask(signal.SIG_BLOCK, ())

        ready: list[int] = []
        for io, event in poller.poll(sleep_time):
            if event & select.POLLIN or event & select.POLLPRI:
                ready.append(io)
            elif event & select.POLLHUP or event & select.POLLERR or event & select.POLLNVAL:
                sys.exit(1)
        return ready

    def no_buffer(self, fd: int) -> None:
        mfl = fcntl.fcntl(fd, fcntl.F_GETFL)
        mfl |= os.O_SYNC
        fcntl.fcntl(fd, fcntl.F_SETFL, mfl)

    def open_recv(self) -> None:
        """Open the pipe commands come from, or leave: without it there is nothing to forward.

        terminate() does not exit the first time it is called, so it is not enough here.
        """
        try:
            self.r_pipe = os.open(self.recv, os.O_RDWR | os.O_NONBLOCK | os.O_EXCL)
        except OSError as exc:
            sys.stderr.write(f'could not open the named pipe {self.recv} ({exc})\n')
            sys.stderr.flush()
            self.terminate()
            sys.exit(1)

    def loop(self) -> None:
        self.open_recv()

        standard_in = sys.stdin.fileno()
        standard_out = sys.stdout.fileno()

        # Enable ACK for this CLI control process to ensure command responses are always received
        try:
            os.write(standard_out, b'session ack enable\n')
            # Read and discard the 'done' response to prevent it from interfering with user commands
            # Wait up to 1 second for the response
            poller = select.poll()
            poller.register(standard_in, select.POLLIN)
            if poller.poll(1000):
                # Read until we get a newline (the 'done' response)
                response = b''
                while b'\n' not in response:
                    chunk = os.read(standard_in, 1024)
                    if not chunk:
                        break
                    response += chunk
        except OSError as exc:
            # Without the acknowledgement the reactor stops sending 'done', and the CLI on the
            # other end of the pipe waits out its timeout on every command it sends.
            sys.stderr.write(f'cannot enable API acknowledgements: {exc}\n')
            sys.stderr.flush()

        from collections.abc import Callable
        from typing import Any, TypeVar, cast

        _F = TypeVar('_F', bound=Callable[..., Any])

        def monitor(function: _F) -> _F:
            def wrapper(*args: Any) -> Any:
                r = function(*args)
                return r

            return cast(_F, wrapper)

        @monitor
        def std_reader(number: int) -> bytes:
            try:
                data = os.read(standard_in, number)
                if not data:
                    # the daemon is gone: its end would be read, for nothing, for ever
                    self.cleanup()
                    sys.exit(1)
                return data
            except OSError as exc:
                if exc.errno in error.block:
                    return b''
                sys.exit(1)

        @monitor
        def std_writer(line: bytes) -> int:
            try:
                return os.write(standard_out, line)
            except OSError as exc:
                if exc.errno in error.block:
                    return 0
                sys.exit(1)

        @monitor
        def fifo_reader(number: int) -> bytes:
            if self.r_pipe is None:
                return b''
            try:
                return os.read(self.r_pipe, number)
            except OSError as exc:
                if exc.errno in error.block:
                    return b''
                sys.exit(1)

        @monitor
        def fifo_writer(line: bytes) -> int:
            pipe, nb = None, 0
            try:
                pipe = os.open(self.send, os.O_WRONLY | os.O_NONBLOCK | os.O_EXCL)
                self.no_buffer(pipe)
            except OSError:
                time.sleep(0.05)
                return 0
            if pipe is not None:
                try:
                    nb = os.write(pipe, line)
                except OSError as exc:
                    # The pipe had a reader when we opened it and lost it before the write.
                    # Returning 0 makes the caller retry the same line, so silence here is a
                    # command which never arrives and a loop which never says why.
                    sys.stderr.write(f'cannot write {len(line)} bytes to {self.send}: {exc}\n')
                    sys.stderr.flush()
                # The bytes are written or lost by now, and the descriptor goes either way.
                with contextlib.suppress(OSError):
                    os.close(pipe)
            return nb

        read = {
            standard_in: std_reader,
            self.r_pipe: fifo_reader,
        }

        write = {
            standard_in: fifo_writer,
            self.r_pipe: std_writer,
        }

        backlog: dict[int | None, Backlog] = {
            standard_in: Backlog(),
            self.r_pipe: Backlog(),
        }

        store = {
            standard_in: b'',
            self.r_pipe: b'',
        }

        def check_memory(source: int | None) -> None:
            # assuming a route takes 80 chars, 100 Mb is over 1Millions routes
            # something is really wrong if it was not consummed
            if backlog[source].nbytes + len(store[source]) > MAX_BACKLOG_SIZE:
                sys.stderr.write('using too much memory - exiting\n')
                sys.exit(1)

        def grow(source: int | None, chunk: bytes) -> None:
            """store only grows here, so the cap is only checked here.

            It used to be checked in the first branch of consume() alone, and the drain at
            the bottom of the loop appended to store without it: a newline followed by a
            megabyte of newline-free data walked straight past the limit.

            It is a cap on a command. What the daemon answers on stdin is one line however
            many peers or routes it is about, and only has to fit in the backlog's memory.
            """
            store[source] += chunk
            if source == standard_in:
                check_memory(source)
                return
            if command_too_large(store[source]):
                sys.stderr.write(f'received a command larger than {MAX_COMMAND_SIZE:d} bytes - exiting\n')
                sys.exit(1)

        def consume(source: int | None) -> None:
            size = ANSWER_READ_SIZE if source == standard_in else COMMAND_READ_SIZE
            if not backlog[source] and b'\n' not in store[source]:
                grow(source, read[source](size))
            else:
                backlog[source].append(read[source](size))
                check_memory(source)

        reading = [standard_in, self.r_pipe]

        while True:
            ready = self.read_on(reading)

            # command from user
            if self.r_pipe in ready:
                consume(self.r_pipe)
            if standard_in in ready:
                consume(standard_in)

            for source in reading:
                while b'\n' in store[source]:
                    line, _ = store[source].split(b'\n', 1)
                    # sys.stderr.write(str(line).replace('\n','\\n') + '\n')
                    # sys.stderr.flush()
                    sent = write[source](line + b'\n')
                    # sys.stderr.write('sent %d\n' % sent)
                    # sys.stderr.flush()
                    if sent:
                        store[source] = store[source][sent:]
                        continue
                    break
                if backlog[source]:
                    grow(source, backlog[source].popleft())

    def run(self) -> None:
        if not self.init():
            sys.exit(1)
        with isolated(self._crashed):
            try:
                self.loop()
            except KeyboardInterrupt:
                self.cleanup()
                sys.exit(0)

    def _crashed(self, exc: Exception) -> None:
        """The loop failed: what and where on stderr, the pipes and sockets cleaned, exit 1."""
        sys.stderr.write(f'{exc}\n\n')
        sys.stderr.write(''.join(traceback.format_exception(exc)))
        sys.stderr.flush()
        self.cleanup()
        sys.exit(1)


def main(location: str = '') -> None:
    if not location:
        location = os.environ.get('exabgp_cli_pipe', '')
    if not location:
        argv_str = ' '.join(sys.argv)
        sys.stderr.write(f'usage {sys.executable} {argv_str}\n')
        sys.stderr.write("run with 'env exabgp_cli_pipe=<location>' if you are trying to mess with ExaBGP's internals")
        sys.stderr.flush()
        sys.exit(1)
    Control(location).run()


if __name__ == '__main__':
    main()
