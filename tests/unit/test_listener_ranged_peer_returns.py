"""A peer of a range which connects again is sent the routes the range has now.

Its first connection left a RIB under its name, and the next one took those tables back, its
own copy of the range's dropped: after a reload the peer was still sent the older routes.
What it sent us is kept: a Graceful Restart has its routes wait for it (RFC 4724 4.2).
"""

from __future__ import annotations

from typing import Any

import pytest

from exabgp.bgp.message.update.collection import UpdateCollection
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.family import AFI, SAFI, FamilyTuple
from exabgp.reactor import listener as listener_module
from exabgp.reactor.listener import Listener
from exabgp.reactor.loop import Reactor
from exabgp.reactor.network.incoming import Incoming
from exabgp.reactor.peer import Peer
from exabgp.rib import RIB
from tests.wire_reader import tcp_socketpair

IPV4: FamilyTuple = (AFI.ipv4, SAFI.unicast)
ADDRESS = '127.0.0.9'

RANGED = """
neighbor 127.0.0.0/24 {
    router-id 1.1.1.1;
    local-address 127.0.0.1;
    local-as 65000;
    peer-as 65001;
    passive;
    %s
    static { %s }
}
"""
NO_ADJ_RIB_OUT = 'adj-rib-out false; capability { route-refresh disable; }'
BEFORE = 'route 10.0.0.0/24 next-hop 192.0.2.1;'
AFTER = 'route 10.0.1.0/24 next-hop 192.0.2.1;'


class Session:
    """A reactor with the ranged neighbor, whose peer comes and goes. The connection is not used."""

    def __init__(self, options: str) -> None:
        self.options = options
        self.configuration = Configuration([RANGED % (options, BEFORE)], text=True)
        assert self.configuration.reload(), str(self.configuration.error)
        self.reactor = Reactor(None)
        ((self.template, neighbor),) = self.configuration.neighbors.items()
        self.reactor.register_peer(self.template, Peer(neighbor, self.reactor))
        self.listener = Listener(self.reactor)

    def connect(self) -> Peer:
        """The peer connects, and its session starts."""
        accepted, connecting = tcp_socketpair()
        connecting.close()
        connection = Incoming(AFI.ipv4, '127.0.0.1', ADDRESS, accepted)
        self.listener._dispatch(connection)
        connection.close()
        (name,) = [key for key in self.reactor.peers() if key != self.template]
        peer = self.reactor._peers[name]
        assert peer.neighbor.ephemeral
        peer._restore_outgoing_rib()
        return peer

    def disconnect(self) -> None:
        """The session ends: Reactor._run_async_peers drops the ephemeral peer."""
        for key in self.reactor.peers():
            if key != self.template:
                del self.reactor._peers[key]

    def reload(self, static: str) -> None:
        self.configuration._configurations = [RANGED % (self.options, static)]
        assert self.configuration.reload(), str(self.configuration.error)
        neighbor = self.configuration.neighbors[self.template]
        self.reactor._peers[self.template].reconfigure(neighbor)


@pytest.fixture(autouse=True)
def without_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})
    monkeypatch.setattr(listener_module, 'admit_by_ttl', lambda connection, neighbor: True)
    monkeypatch.setattr(listener_module, 'set_accepted_ttl', lambda connection, neighbor: None)
    monkeypatch.setattr(Peer, 'handle_connection', lambda self, connection: None)


def sent(peer: Peer) -> list[str]:
    announced: list[str] = []
    for update in peer.neighbor.rib.outgoing.updates(False):
        assert isinstance(update, UpdateCollection)
        announced.extend(str(routed.nlri) for routed in update.announces)
    return sorted(announced)


both_switches = pytest.mark.parametrize('options', ['', NO_ADJ_RIB_OUT], ids=['adj-rib-out', 'no adj-rib-out'])


@both_switches
def test_after_a_reload_the_peer_gets_the_new_routes(options: str) -> None:
    session = Session(options)
    assert sent(session.connect()) == ['10.0.0.0/24']
    session.disconnect()
    session.reload(AFTER)
    assert sent(session.connect()) == ['10.0.1.0/24']


@both_switches
def test_with_no_reload_the_peer_gets_the_same_routes(options: str) -> None:
    session = Session(options)
    for _ in range(3):
        assert sent(session.connect()) == ['10.0.0.0/24']
        session.disconnect()


def test_a_route_announced_while_the_peer_was_away_reaches_it() -> None:
    session = Session('')
    sent(session.connect())
    session.disconnect()
    assert session.configuration.partial('static', AFTER.rstrip(';'), 'announce')
    for route in session.configuration.pop_routes():
        assert session.configuration.announce_route([session.template], route, 'helper')
    assert sent(session.connect()) == ['10.0.0.0/24', '10.0.1.0/24']


def test_a_connection_beside_the_session_goes_to_its_peer() -> None:
    session = Session('')
    peer = session.connect()
    rib = peer.neighbor.rib
    assert session.connect() is peer
    assert peer.neighbor.rib is rib


def test_the_routes_a_restarting_peer_sent_wait_for_it() -> None:
    session = Session('')
    peer = session.connect()
    incoming: Any = peer.neighbor.rib.incoming
    incoming.record_end_of_rib(IPV4)
    session.disconnect()
    again = session.connect().neighbor.rib
    assert again.incoming is incoming, 'the Restart Time of the first session ends what this table holds'
    assert again.outgoing.membership is incoming
    assert RIB._cache[again.name] is again


def test_the_range_keeps_its_own_tables() -> None:
    session = Session('')
    template = session.configuration.neighbors[session.template].rib
    for _ in range(2):
        rib = session.connect().neighbor.rib
        assert rib.outgoing is not template.outgoing
        assert rib.incoming is not template.incoming
        session.disconnect()
    assert RIB._cache[template.name].outgoing is template.outgoing
