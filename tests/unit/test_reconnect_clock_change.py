"""Connecting again waits for elapsed time, whatever is done to the clock.

The delay before the next connection, and the time one connection may take, compared readings
of time.time(), which an NTP step or an operator can move. Set back an hour, a peer waiting a
few seconds to connect again waited an hour more.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.protocol.family import AFI
from exabgp.reactor.delay import Delay
from exabgp.reactor.network.outgoing import Outgoing

HOUR = 3600

# a port of the loopback nothing listens on: each attempt fails at once and is made again
REFUSED_PORT = 1
CONNECT_SECONDS = 0.5


@pytest.mark.parametrize('change', [-HOUR, 0, HOUR])
def test_the_delay_before_connecting_again_ignores_the_clock(monkeypatch: pytest.MonkeyPatch, change: int) -> None:
    wall, elapsed = [1700000000.0], [5000.0]
    monkeypatch.setattr(time, 'time', lambda: wall[0])
    monkeypatch.setattr(time, 'monotonic', lambda: elapsed[0])
    delay = Delay(jitter=lambda: 1.0)
    delay.increase()  # the first attempt waits for nothing
    delay.increase()  # the second waits one second
    wall[0] += change

    assert delay.backoff()
    wall[0] += 1.1
    elapsed[0] += 1.1
    assert not delay.backoff()


@pytest.mark.parametrize('change', [-HOUR, 0, HOUR])
def test_a_connection_is_given_its_time_whatever_the_clock_does(monkeypatch: pytest.MonkeyPatch, change: int) -> None:
    clock = time.time
    moved = [0]
    monkeypatch.setattr(time, 'time', lambda: clock() + moved[0])

    async def scenario() -> float:
        connection = Outgoing(AFI.ipv4, '127.0.0.1', '127.0.0.1', REFUSED_PORT)
        loop = asyncio.get_running_loop()
        loop.call_later(CONNECT_SECONDS / 4, moved.__setitem__, 0, change)
        began = loop.time()
        assert not await connection.establish_async(timeout=CONNECT_SECONDS, max_attempts=30)
        return loop.time() - began

    taken = asyncio.run(scenario())
    assert CONNECT_SECONDS <= taken < CONNECT_SECONDS * 3
