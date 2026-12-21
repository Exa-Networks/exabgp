"""With exabgp.bgp.passive, a peer waiting for its connection leaves the event loop asleep.

It asked again at each pass of the loop whether the connection had come, so a daemon with
nothing to do took a whole core. The per neighbor `passive true` waits in run() and never did.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.fsm import FSM
from exabgp.environment import getenv
from exabgp.reactor.protocol import Protocol
from exabgp.rib import RIB
from tests import negotiation
from tests.session_pair import eventually

OBSERVED_SECONDS = 0.5

# a wait of 0.1s is some ten passes in that time. A loop which never sleeps makes thousands
PASSES_MAX = 100


@pytest.fixture(autouse=True)
def passive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})
    monkeypatch.setattr(getenv().bgp, 'passive', True)


async def passes_of_the_loop(seconds: float) -> int:
    """How many times the event loop goes round."""
    loop: Any = asyncio.get_running_loop()
    count, once = 0, loop._run_once

    def counted() -> None:
        nonlocal count
        count += 1
        once()

    loop._run_once = counted
    try:
        await asyncio.sleep(seconds)
    finally:
        del loop._run_once
    return count


def test_waiting_for_a_connection_does_not_spin() -> None:
    async def scenario() -> int:
        peer, _ = negotiation.peer(negotiation.neighbor(local_as=65001, peer_as=65002))
        task = asyncio.create_task(peer.run())
        await eventually(lambda: peer.fsm == FSM.ACTIVE, 5)
        passes = await passes_of_the_loop(OBSERVED_SECONDS)
        assert peer.fsm == FSM.ACTIVE, 'the peer no longer waits: nothing was measured'
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return passes

    assert asyncio.run(scenario()) < PASSES_MAX


def test_the_connection_waited_for_is_served() -> None:
    async def scenario() -> list[int]:
        peer, _ = negotiation.peer(negotiation.neighbor(local_as=65001, peer_as=65002))
        task = asyncio.create_task(peer.run())
        await eventually(lambda: peer.fsm == FSM.ACTIVE, 5)
        proto = Protocol(peer)
        theirs = negotiation.connect(proto)
        peer.proto = proto
        await eventually(lambda: peer.fsm == FSM.OPENSENT, 1)
        kinds = [kind for kind, _ in negotiation.messages(negotiation.received(theirs))]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        negotiation.disconnect(proto, theirs)
        return kinds

    assert asyncio.run(scenario()) == [1], 'our OPEN'
