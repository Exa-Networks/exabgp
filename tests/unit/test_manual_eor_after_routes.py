"""An End-of-RIB asked for by a command goes out after the routes announced before it.

RFC 4724 2: the marker says the initial routing update is complete. A helper which announces
its table and then sends `announce eor` had the marker sent after the first batch of routes,
with the rest behind it: a peer restarting then deletes the stale routes it is about to be sent.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.message import Message
from exabgp.protocol.family import AFI, SAFI, Family
from exabgp.rib import RIB
from tests import negotiation
from tests.session_pair import Pair, announce, drain, make_peer

# an UPDATE with no withdrawn route, no attribute and no route (RFC 4724 2)
END_OF_RIB = (Message.CODE.UPDATE.value, b'\x00\x00\x00\x00')

# several batches of the session loop, which sends 25 messages at a time
ROUTES = 100


@pytest.mark.parametrize('routes', [ROUTES, 0])
def test_the_end_of_rib_follows_the_routes(monkeypatch: pytest.MonkeyPatch, routes: int) -> None:
    monkeypatch.setattr(RIB, '_cache', {})

    def manual(configured: Any) -> None:
        configured.manual_eor = True

    async def scenario() -> list[tuple[int, bytes]]:
        one, two = make_peer(1, configure=manual), make_peer(2)
        async with Pair(one, two) as pair:
            theirs = await pair.hang()
            await drain(theirs, 0.1)
            # what `announce route`, many times, then `announce eor` leave for the session
            announce(one, routes)
            one.neighbor.eor.append(Family(AFI.ipv4, SAFI.unicast))
            return negotiation.messages(await drain(theirs, 1.5))

    updates = [each for each in asyncio.run(scenario()) if each[0] == Message.CODE.UPDATE.value]
    assert len(updates) == routes + 1
    assert updates.index(END_OF_RIB) == routes, 'routes sent before the End-of-RIB'
