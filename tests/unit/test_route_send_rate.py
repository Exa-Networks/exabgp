"""Routes ready to be sent do not wait for the peer to say something.

The session loop read before each batch of 25 messages, waiting 0.1s for a peer which had
nothing to say: 250 messages a second at best, over an hour for a million of them.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.message import Message
from exabgp.rib import RIB
from tests import negotiation
from tests.session_pair import Pair, announce, drain, eventually, make_peer

# at 250 a second these took eight seconds
ROUTES = 2000
SENT_SECONDS = 4.0

UPDATE = Message.CODE.UPDATE.value


@pytest.fixture(autouse=True)
def own_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


def test_a_table_is_sent_as_fast_as_the_peer_reads() -> None:
    async def scenario() -> None:
        one, two = make_peer(1), make_peer(2)
        async with Pair(one, two) as pair:
            theirs = await pair.hang()
            announce(one, ROUTES)
            reading = asyncio.create_task(drain(theirs, SENT_SECONDS))
            await eventually(lambda: one.stats['send-update'] >= ROUTES, SENT_SECONDS)
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)

    asyncio.run(scenario())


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


def test_a_rate_limit_still_paces_the_routes() -> None:
    """One message each 0.1s, as before: only a neighbor without a limit is hurried."""

    def limited(configured: Any) -> None:
        configured.rate_limit = 10

    async def scenario() -> list[tuple[int, bytes]]:
        one, two = make_peer(1, configure=limited), make_peer(2)
        async with Pair(one, two) as pair:
            theirs = await pair.hang()
            await drain(theirs, 0.2)
            announce(one, 100)
            return negotiation.messages(await drain(theirs, 1.0))

    updates = [kind for kind, _ in asyncio.run(scenario()) if kind == UPDATE]
    assert 1 <= len(updates) <= 12
