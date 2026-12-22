"""ratelimit.py

Created by Thomas Mangin on 2026-12-22.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import time

LIMIT_PERIOD_SECONDS = 1.0


class RateLimit:
    """The turns a session has taken this second, for the `rate-limit` of its neighbor.

    A turn reads one message at most and sends one at most, so it is as many messages a
    second each way, as in 5.x.
    """

    def __init__(self) -> None:
        self._since: float = float('-inf')
        self._taken: int = 0

    def wait(self, rate: int) -> float:
        """Take a turn and return 0.0, or how long until there is one to take. A rate of 0 has no limit."""
        assert rate >= 0, 'the configuration has no negative rate-limit'
        if rate == 0:
            return 0.0
        now = time.monotonic()
        if now - self._since >= LIMIT_PERIOD_SECONDS:
            self._since, self._taken = now, 0
        if self._taken < rate:
            self._taken += 1
            return 0.0
        return self._since + LIMIT_PERIOD_SECONDS - now
