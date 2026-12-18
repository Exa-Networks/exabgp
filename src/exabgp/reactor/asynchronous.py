"""reactor/async.py

Created by Thomas Mangin on 2017-07-01.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Callable
from typing import Any, ClassVar

from exabgp.logger import lazyexc, lazymsg, log
from exabgp.util.isolated import isolated


class ASYNC:
    # the generator steps taken per turn. A ClassVar: mypyc makes an annotated class attribute
    # an instance slot, and the class then answers with the slot's descriptor, not the number
    LIMIT: ClassVar[int] = 50

    def __init__(self) -> None:
        self._async: deque[tuple[str, Any]] = deque()
        self._error_handler: Callable[[str], None] | None = None
        # True while the coroutines of API commands run. They yield to the loop, and a
        # peer reading its RIB then would send half of what a helper wrote together,
        # so the peers wait for this to fall (peer.py, _holding_for_commands)
        self.applying_commands: bool = False
        # the deadlines of the peers waiting on their socket: brought forward once commands
        # are applied, so a peer looks at its RIB then rather than when its read times out
        self.readers: set[asyncio.Timeout] = set()

    def _commands_applied(self) -> None:
        """Release the peers held while commands ran, and wake those waiting on their socket."""
        self.applying_commands = False
        if not self.readers:
            return
        now = asyncio.get_running_loop().time()
        for deadline in self.readers:
            if not deadline.expired():
                deadline.reschedule(now)

    def set_error_handler(self, handler: Callable[[str], None]) -> None:
        """Set a callback to notify services when their async callback fails.

        The handler receives the service uid and should send an error response
        so the client doesn't hang waiting for done/error.
        """
        self._error_handler = handler

    def _notify_error(self, uid: str) -> None:
        """Notify the service that its callback failed."""
        if not self._error_handler:
            return

        # This handler exists so a failed callback still sends done/error and the client
        # does not hang. If the notification itself fails the client hangs anyway and there
        # is nothing further to try, so the only thing left is to say which service it was.
        # Not raised because this runs inside the asyncio loop, where an exception takes
        # more than this client.
        def unnotified(exc: Exception) -> None:
            log.error(
                lazymsg('async.error.notification.failed uid={uid} error={error}', uid=uid, error=str(exc)),
                'reactor',
            )

        with isolated(unnotified):
            self._error_handler(uid)

    def _failed(self, uid: str) -> Callable[[Exception], None]:
        """What is done with the failure of a callback: logged, and its service told."""

        def report(exc: Exception) -> None:
            log.error(lazyexc('async.callback.error uid={uid} error={exc}', exc, uid=uid), 'reactor')
            self._notify_error(uid)

        return report

    def ready(self) -> bool:
        return not self._async

    def _is_coroutine(self, callback: Any) -> bool:
        """A mypyc coroutine is awaitable but inspect.iscoroutine returns False.

        Advancing it with next() resumes it before the Future it yielded is ready.
        """
        return inspect.isawaitable(callback) or inspect.iscoroutinefunction(callback)

    def schedule(self, uid: str, command: str, callback: Any) -> None:
        """Schedule a callback (generator or coroutine) for execution

        Args:
            uid: Unique identifier
            command: Command string
            callback: Generator or coroutine to execute
        """
        log.debug(lazymsg('async.schedule uid={uid} command={cmd}', uid=uid, cmd=command), 'reactor')
        self._async.append((uid, callback))

    def clear(self, deluid: str | None = None) -> None:
        """Drop the callbacks of one service, or of all of them, unrun.

        A dropped coroutine or generator is closed: left to the garbage collector, a
        coroutine never awaited is reported as a RuntimeWarning on the daemon's stderr.
        """
        running: deque[tuple[str, Any]] = deque()
        for uid, callback in self._async:
            if deluid is None or uid == deluid:
                if inspect.isgenerator(callback) or (inspect.isawaitable(callback) and hasattr(callback, 'close')):
                    callback.close()
                continue
            running.append((uid, callback))
        self._async = running

    def run(self) -> bool:
        """Execute scheduled callbacks (synchronous wrapper for backward compatibility)

        This method provides backward compatibility by calling the async version.
        For generators-only workload, this works synchronously.
        If coroutines are present, they will be executed in a new event loop.
        """
        # If no tasks, return immediately
        if not self._async:
            return False

        # Check if we have any coroutines in the queue
        has_coroutines: bool = any(self._is_coroutine(callback) for _, callback in self._async)

        if has_coroutines:
            # If we have coroutines, we need to run in async context
            try:
                # Try to get existing loop
                loop: asyncio.AbstractEventLoop = asyncio.get_event_loop()
                if loop.is_running():
                    # If loop is already running, we can't use run_until_complete
                    # This shouldn't happen in normal operation
                    log.warning(lazymsg('async.loop.running reason=cannot_run_coroutines'), 'reactor')
                    return False
                return loop.run_until_complete(self._run_async())
            except RuntimeError:
                # No event loop exists, create a new one
                return asyncio.run(self._run_async())
        else:
            # Only generators, run synchronously
            return asyncio.run(self._run_async())

    async def _run_async(self) -> bool:
        """Execute scheduled callbacks (supports both generators and coroutines)

        For generators: processes up to LIMIT iterations, then re-queues if not exhausted
        For coroutines: executes ALL pending coroutines until queue is empty
        """
        if not self._async:
            return False

        # Check if we have a mix of generators and coroutines
        _first_uid, first_callback = self._async[0]

        if self._is_coroutine(first_callback):
            # Process ALL coroutines in the queue atomically
            # This ensures commands sent together (like "announce\nclear\n") are
            # executed atomically before peers read the RIB
            self.applying_commands = True
            try:
                await self._run_coroutines()
            finally:
                self._commands_applied()
            return False  # All coroutines processed
        else:
            await self._run_generators()
            return bool(self._async)

    async def _run_generators(self) -> None:
        """Advance the generators at the head of the queue, LIMIT steps in all.

        A coroutine met on the way is run whole, with applying_commands set as the
        coroutine branch sets it. Whatever was taken from the queue and not finished goes
        back at its head: the callback popped on the last step was dropped unless it was
        a generator, so a coroutine there was never run.
        """
        uid, callback = self._async.popleft()

        for _ in range(self.LIMIT):
            if await self._step(uid, callback):
                continue
            # finished, or failed: on to the next callback
            if not self._async:
                return
            uid, callback = self._async.popleft()

        self._async.appendleft((uid, callback))

    async def _step(self, uid: str, callback: Any) -> bool:
        """Advance one callback once: whether it has more to do."""
        with isolated(self._failed(uid)):
            try:
                if self._is_coroutine(callback):
                    await self._run_command(callback)
                    return False
                # Old style: resume generator (may yield multiple times)
                next(callback)
                return True
            except StopIteration:
                return False
        return False

    async def _run_command(self, callback: Any) -> None:
        """Run a coroutine queued among generators as the coroutine branch would."""
        self.applying_commands = True
        try:
            if inspect.isawaitable(callback):
                await callback
            else:
                await callback()
        finally:
            self._commands_applied()

    async def _run_coroutines(self) -> None:
        """Run every queued coroutine, including those the ones running schedule."""
        while self._async:
            uid, callback = self._async.popleft()
            if not self._is_coroutine(callback):
                # Mixed queue - shouldn't happen, but handle gracefully
                # Put it back and switch to generator processing
                self._async.appendleft((uid, callback))
                break
            # one callback which fails does not stop the next; the guard holds no break or
            # continue, which mypyc can not compile inside the try/finally a `with` is
            with isolated(self._failed(uid)):
                await (callback if inspect.isawaitable(callback) else callback())
