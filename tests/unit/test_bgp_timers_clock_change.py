"""The keepalive and hold timers measure elapsed time, whatever is done to the clock.

They compared readings of time.time(), which an NTP step or an operator can move. Set back
an hour, no KEEPALIVE went out for an hour and the peer ended the session. Set forward,
the hold timer expired one second after a KEEPALIVE.
"""

from __future__ import annotations

import time

import pytest

from exabgp.bgp.message import KeepAlive, Notify
from exabgp.bgp.message.open.holdtime import HoldTime
from exabgp.bgp.timer import ReceiveTimer, SendTimer

HOLD_TIME_SECONDS = 180
KEEPALIVE_SECONDS = 60
HOUR = 3600


class Clocks:
    """The two clocks of the time module: only the one the host is told the time by can jump."""

    def __init__(self) -> None:
        self.wall = 1700000000.0
        self.elapsed = 5000.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.elapsed += seconds

    def set_wall(self, change: float) -> None:
        self.wall += change


@pytest.fixture
def clocks(monkeypatch: pytest.MonkeyPatch) -> Clocks:
    held = Clocks()
    monkeypatch.setattr(time, 'time', lambda: held.wall)
    monkeypatch.setattr(time, 'monotonic', lambda: held.elapsed)
    return held


def session() -> str:
    return 'clock-change'


@pytest.mark.parametrize('change', [-HOUR, 0, HOUR])
def test_a_keepalive_is_due_after_its_interval_and_not_before(clocks: Clocks, change: int) -> None:
    timer = SendTimer(session, HoldTime(HOLD_TIME_SECONDS), jitter=lambda: 1.0)
    clocks.set_wall(change)

    clocks.advance(KEEPALIVE_SECONDS - 1)
    assert not timer.need_ka()
    clocks.advance(1)
    assert timer.need_ka()


@pytest.mark.parametrize('change', [-HOUR, 0, HOUR])
def test_a_restarted_keepalive_timer_runs_its_whole_interval(clocks: Clocks, change: int) -> None:
    timer = SendTimer(session, HoldTime(HOLD_TIME_SECONDS), jitter=lambda: 1.0)
    clocks.advance(KEEPALIVE_SECONDS - 1)
    timer.restart()
    clocks.set_wall(change)

    clocks.advance(KEEPALIVE_SECONDS - 1)
    assert not timer.need_ka()
    clocks.advance(1)
    assert timer.need_ka()


@pytest.mark.parametrize('change', [-HOUR, 0, HOUR])
def test_the_hold_timer_expires_after_the_hold_time_and_not_before(clocks: Clocks, change: int) -> None:
    timer = ReceiveTimer(session, HoldTime(HOLD_TIME_SECONDS), 4, 0)
    timer.check_ka(KeepAlive.make_keepalive())
    clocks.set_wall(change)

    clocks.advance(HOLD_TIME_SECONDS)
    timer.check_ka()
    clocks.advance(1)
    with pytest.raises(Notify) as expired:
        timer.check_ka()
    assert (expired.value.code, expired.value.subcode) == (4, 0)
