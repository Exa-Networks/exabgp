"""reactor/interrupt.py

Created by Thomas Mangin on 2017-07-01.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import signal
from collections import deque
from types import FrameType
from typing import ClassVar

from exabgp.logger import lazymsg, log

# The lines kept for report(), two for each signal. The reactor empties them at every pass, so
# only a flood of signals during one gets there, and it loses the oldest lines, no signal.
MAX_UNREPORTED_LINES = 64


class Signal:
    NONE: ClassVar[int] = 0
    SHUTDOWN: ClassVar[int] = -1
    RESTART: ClassVar[int] = -2
    RELOAD: ClassVar[int] = -4
    FULL_RELOAD: ClassVar[int] = -8

    _names: ClassVar[dict[int, str]] = {
        **{
            k: v
            for v, k in sorted(signal.__dict__.items(), reverse=True)
            if v.startswith('SIG') and not v.startswith('SIG_')
        },
        NONE: 'none',
        SHUTDOWN: 'shutdown',
        RESTART: 'restart',
        RELOAD: 'reload',
        FULL_RELOAD: 'full reload',
        # some padding to make black format this as we like :-)
    }

    @classmethod
    def name(cls, received: int) -> str:
        return cls._names.get(received, 'unknown')

    def __init__(self) -> None:
        self.received: int = self.NONE
        self.number: int = 0
        self._ready: bool = False
        self._pending: list[tuple[int, int]] = []
        self._unreported: deque[str] = deque(maxlen=MAX_UNREPORTED_LINES)
        self.rearm()

    def mark_ready(self) -> None:
        """Mark the signal handler as ready to process signals.

        If signals were received before ready, the first one will be processed now.
        Remaining signals will be processed after each rearm() call.
        """
        deferred = len(self._pending)
        if self._pending:
            self.received, self.number = self._pending.pop(0)
        # only once the first is taken: a signal landing in between was written over by it
        self._ready = True
        # one which landed on an empty queue, just before ready, has no rearm() to take it
        if self.received == Signal.NONE and self._pending:
            self.received, self.number = self._pending.pop(0)
        self.report()
        if deferred:
            log.critical(lazymsg('signal.processing_deferred count={c}', c=deferred), 'reactor')

    def rearm(self) -> None:
        self.received = Signal.NONE
        self.number = 0

        # Process next queued signal if any
        if self._pending:
            self.received, self.number = self._pending.pop(0)

        signal.signal(signal.SIGTERM, self.sigterm)
        signal.signal(signal.SIGHUP, self.sighup)
        signal.signal(signal.SIGALRM, self.sigalrm)
        signal.signal(signal.SIGUSR1, self.sigusr1)
        signal.signal(signal.SIGUSR2, self.sigusr2)

    def request(self, action: int) -> bool:
        """An API command asks for `action`: whether it was taken.

        A shutdown already asked for is not replaced: `daemon reload` after `daemon shutdown`
        turned the shutdown into a reload, and the daemon carried on.
        """
        if self.received == Signal.SHUTDOWN and action != Signal.SHUTDOWN:
            return False
        self.received = action
        return True

    def report(self) -> None:
        """Log what the handlers received since the last call. Never called from a handler.

        Bounded by what is there on entry: a signal landing meanwhile is for the next call.
        """
        for _ in range(len(self._unreported)):
            log.critical(lazymsg('{message}', message=self._unreported.popleft()), 'reactor')

    def _defer_or_schedule(self, action: int, signum: int, action_name: str) -> None:
        """What every handler does: defer if not ready, schedule if ready, and log nothing.

        A handler runs between two bytecodes of what it interrupts, which may be the write
        of a log line. The stream under it cannot be entered twice, so a handler which
        logged raised there, and the signal was lost. report() logs it, out of the handler.
        """
        self._unreported.append(f'signal.received signal={signal.Signals(signum).name}')
        if not self._ready:
            # Deduplicate by action type
            if any(a == action for a, _ in self._pending):
                self._unreported.append(f'signal.deferred reason=not_ready action={action_name} status=duplicate')
                return
            self._pending.append((action, signum))
            self._unreported.append(f'signal.deferred reason=not_ready action={action_name} status=queued')
            return
        if self.received:
            self._unreported.append('signal.ignored reason=handling_previous')
            return
        self.received = action
        self.number = signum
        self._unreported.append(f'signal.scheduling action={action_name}')

    def sigterm(self, signum: int, frame: FrameType | None) -> None:
        self._defer_or_schedule(self.SHUTDOWN, signum, 'shutdown')

    def sighup(self, signum: int, frame: FrameType | None) -> None:
        self._defer_or_schedule(self.SHUTDOWN, signum, 'shutdown')

    def sigalrm(self, signum: int, frame: FrameType | None) -> None:
        self._defer_or_schedule(self.RESTART, signum, 'restart')

    def sigusr1(self, signum: int, frame: FrameType | None) -> None:
        self._defer_or_schedule(self.RELOAD, signum, 'reload_config')

    def sigusr2(self, signum: int, frame: FrameType | None) -> None:
        self._defer_or_schedule(self.FULL_RELOAD, signum, 'full_reload')
