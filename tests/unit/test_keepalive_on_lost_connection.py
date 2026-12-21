"""A connection found lost by a KEEPALIVE is a lost connection, as when an UPDATE finds it.

RFC 4724 4.2: the routes of a Graceful Restart peer are kept as stale when its TCP session is
lost. The failure to write a KEEPALIVE was turned into a Hold Timer Expired, which ends a
session without Graceful Restart: the routes were withdrawn, the API was told of a
NOTIFICATION sent on a connection already gone, and only which message came next decided it.
"""

from __future__ import annotations

import asyncio
import os
import socket
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.neighbor.capability import GracefulRestartConfig
from exabgp.rib import RIB
from tests import negotiation
from tests.session_pair import Pair, announce, eventually, make_peer


def graceful(configured: Any) -> None:
    configured.capability.graceful_restart = GracefulRestartConfig.with_time(120)


@pytest.mark.parametrize('found_by', ['update', 'keepalive'])
def test_the_routes_of_a_restarting_peer_are_kept(monkeypatch: pytest.MonkeyPatch, found_by: str) -> None:
    monkeypatch.setattr(RIB, '_cache', {})

    async def scenario() -> tuple[int, list[str]]:
        one, two = make_peer(1, configure=graceful), make_peer(2, configure=graceful)
        negotiation.api_asks(one.neighbor, 'send-notification', 'send-parsed')
        told = one.reactor.processes._encoder[negotiation.PROCESS]
        announce(two, 1)
        async with Pair(one, two) as pair:
            await eventually(lambda: one.stats['receive-prefixes'] == 1, 5)
            # no longer writable, and nothing arrives which would let a read find it first
            await pair.hang()
            pair.sockets[0].shutdown(socket.SHUT_WR)
            if found_by == 'update':
                announce(one, 1, base=11)
            else:
                one.proto.keepalive_timer.last_sent -= 1000
            await asyncio.wait_for(asyncio.wait([pair.tasks[0]]), 5)
            kept = len(one.neighbor.rib.incoming.restarting_families())
            one._cancel_restart_timer()
        return kept, told.names()

    kept, told = asyncio.run(scenario())
    assert kept == 1, 'the family of the peer was not kept for its restart'
    assert 'notification' not in told, 'told of a NOTIFICATION which could not be sent'
