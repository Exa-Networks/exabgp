"""Routes ready to be sent do not wait for the peer to say something.

The session loop read before each batch of 25 messages, waiting 0.1s for a peer which had
nothing to say: 250 messages a second at best, over an hour for a million of them.
"""

from __future__ import annotations

import asyncio
import os
import selectors
import time
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.message import Message
from exabgp.reactor.ratelimit import RateLimit
from exabgp.rib import RIB
from tests import negotiation
from tests.session_pair import Pair, announce, drain, eventually, make_peer

# at 250 a second these took eight seconds, all of it spent waiting
ROUTES = 2000
WAITED_SECONDS = 1.0
# when to give up on a session which does not do what is waited for: not a measure of its speed
SENT_SECONDS = 60.0

UPDATE = Message.CODE.UPDATE.value


@pytest.fixture(autouse=True)
def own_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


class IdleSelector(selectors.DefaultSelector):
    """Adds up how long the event loop asked to wait with nothing to do.

    What it asked for, not what went by: a machine too busy to run the test takes longer
    over it, and waits no more.
    """

    def __init__(self) -> None:
        super().__init__()
        self.waited = 0.0

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = super().select(timeout)
        if not ready and timeout is not None and timeout > 0:
            self.waited += timeout
        return ready


def test_a_table_is_sent_without_waiting_for_a_quiet_peer() -> None:
    selector = IdleSelector()

    async def scenario() -> float:
        one, two = make_peer(1), make_peer(2)
        async with Pair(one, two) as pair:
            theirs = await pair.hang()
            before = selector.waited
            announce(one, ROUTES)
            reading = asyncio.create_task(drain(theirs, SENT_SECONDS))
            await eventually(lambda: one.stats['send-update'] >= ROUTES, SENT_SECONDS)
            waited = selector.waited - before
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)
            return waited

    with asyncio.Runner(loop_factory=lambda: asyncio.SelectorEventLoop(selector)) as runner:
        assert runner.run(scenario()) < WAITED_SECONDS


def test_the_peer_is_still_read_between_two_batches() -> None:
    """Both send a table at once: neither puts off reading until its own has gone."""

    async def scenario() -> tuple[int, int]:
        one, two = make_peer(1), make_peer(2)
        announce(one, ROUTES, 10)
        announce(two, ROUTES // 4, 11)
        async with Pair(one, two):
            await eventually(lambda: one.stats['receive-prefixes'] > 0, SENT_SECONDS)
            return one.stats['send-update'], one.stats['receive-prefixes']

    sent, _ = asyncio.run(scenario())
    assert sent < ROUTES, 'nothing was read before the whole table had gone'


RATE = 40


def limited(configured: Any) -> None:
    configured.rate_limit = RATE


def test_a_rate_limit_is_the_messages_sent_a_second() -> None:
    """It was one each 0.1s whatever the limit. Two seconds of the limit may meet in the one measured."""

    async def scenario() -> list[tuple[int, bytes]]:
        one, two = make_peer(1, configure=limited), make_peer(2)
        async with Pair(one, two) as pair:
            theirs = await pair.hang()
            await drain(theirs, 0.2)
            announce(one, 10 * RATE)
            return negotiation.messages(await drain(theirs, 1.0))

    updates = [kind for kind, _ in asyncio.run(scenario()) if kind == UPDATE]
    assert RATE / 2 <= len(updates) <= 2 * RATE


def test_a_rate_limit_is_the_messages_read_a_second() -> None:
    """Nothing limited what a peer sent us, where 5.x left it unread."""

    async def scenario() -> int:
        one, two = make_peer(1, configure=limited), make_peer(2)
        async with Pair(one, two):
            before = one.stats['receive-update']
            announce(two, 10 * RATE)
            await asyncio.sleep(1.0)
            return one.stats['receive-update'] - before

    assert RATE / 2 <= asyncio.run(scenario()) <= 2 * RATE


def test_a_second_has_as_many_turns_as_the_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(time, 'monotonic', lambda: now[0])
    rate = RateLimit()
    assert [rate.wait(2) for _ in range(2)] == [0.0, 0.0]
    now[0] += 0.75
    assert rate.wait(2) == 0.25, 'the third is for the next second'
    assert rate.wait(0) == 0.0, 'no limit'
    now[0] += 0.25
    assert [rate.wait(2) for _ in range(3)] == [0.0, 0.0, 1.0]


def test_a_route_queued_while_the_peer_was_not_reading_does_not_wait() -> None:
    """The reactor ends the wait of a peer reading its socket, and nothing did for this one.

    A helper of 5.0 which announces, and withdraws 0.1s later, had its announce never sent.
    """

    async def scenario() -> tuple[float, float, float]:
        one, two = make_peer(1), make_peer(2)
        async with Pair(one, two):
            await eventually(lambda: not one.neighbor.rib.outgoing.pending(), SENT_SECONDS)
            idle = one._read_wait(None)
            announce(one, 1)
            queued = one._read_wait(None)
            one.reactor.asynchronous.applying_commands = True
            held = one._read_wait(None)
            one.reactor.asynchronous.applying_commands = False
            return idle, queued, held

    idle, queued, held = asyncio.run(scenario())
    assert idle > 0, 'nothing to send'
    assert queued == 0
    assert held == idle, 'the commands applied together are sent together'
