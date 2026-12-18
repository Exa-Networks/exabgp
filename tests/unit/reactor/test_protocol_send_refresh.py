"""Regression tests for Protocol.send() dispatching outbound message types via Message.unpack()."""

from __future__ import annotations

import socket

import pytest

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message import Message, Update
from exabgp.bgp.message.open import HoldTime, Open, RouterID, Version
from exabgp.bgp.message.open.asn import ASN
from exabgp.bgp.message.open.capability import Capabilities, Capability
from exabgp.bgp.message.open.capability.mp import MultiProtocol
from exabgp.bgp.message.open.capability.refresh import EnhancedRouteRefresh
from exabgp.bgp.message.open.capability.refresh import RouteRefresh as RouteRefreshCap
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.message.update.attribute import NextHop
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.collection import UpdateCollection
from exabgp.bgp.message.update.nlri.cidr import CIDR
from exabgp.bgp.message.update.nlri.inet import INET
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IP
from exabgp.reactor.api.processes import Processes
from exabgp.reactor.loop import Reactor
from exabgp.reactor.network.incoming import Incoming
from exabgp.reactor.peer import Peer
from exabgp.reactor.protocol import Protocol
from exabgp.rib import RIB
from exabgp.rib.route import Route

CONFIG_TMPL = """
process monitor {{
    run /usr/bin/true;
    encoder json;
}}

neighbor 127.0.0.1 {{
    router-id 10.0.0.1;
    local-address 127.0.0.1;
    local-as 65000;
    peer-as 65001;
    capability {{
        route-refresh enable;
    }}
    family {{
        ipv4 unicast;
    }}
    api {{
        processes [ monitor ];
        {api_block}
    }}
}}
"""


def _tcp_socketpair() -> tuple[socket.socket, socket.socket]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(srv.getsockname())
    accepted, _ = srv.accept()
    srv.close()
    return accepted, client


def _make_open(asn: int, router_id: str) -> Open:
    caps = Capabilities()
    mp = MultiProtocol()
    mp.append((AFI.ipv4, SAFI.unicast))
    caps[Capability.CODE.MULTIPROTOCOL] = mp
    caps[Capability.CODE.ROUTE_REFRESH] = RouteRefreshCap()
    caps[Capability.CODE.ENHANCED_ROUTE_REFRESH] = EnhancedRouteRefresh()
    return Open.make_open(Version(4), ASN(asn), HoldTime(90), RouterID(router_id), caps)


def _setup_protocol(api_block: str) -> tuple[Protocol, socket.socket, list[tuple[str, Message, bytes]]]:
    RIB._cache = {}
    cfg = Configuration([CONFIG_TMPL.format(api_block=api_block)], text=True)
    assert cfg.reload(), f'Config failed: {cfg.error}'

    reactor = Reactor(cfg)
    reactor.processes = Processes()
    key, neighbor = next(iter(cfg.neighbors.items()))
    peer = Peer(neighbor, reactor)
    reactor.register_peer(key, peer)

    sock_ours, sock_theirs = _tcp_socketpair()
    sock_theirs.setblocking(False)
    conn = Incoming(AFI.ipv4, '127.0.0.1', '127.0.0.1', sock_ours)
    proto = Protocol(peer).accept(conn)
    peer.proto = proto
    peer.fsm.change(FSM.ESTABLISHED)
    proto.negotiated.sent(_make_open(65000, '10.0.0.1'))
    proto.negotiated.received(_make_open(65001, '10.0.0.2'))

    emitted: list[tuple[str, Message, bytes]] = []
    proto._to_api = lambda direction, message, raw: emitted.append((direction, message, raw))  # type: ignore[method-assign]
    return proto, sock_theirs, emitted


@pytest.mark.asyncio
async def test_protocol_send_dispatches_outbound_borr_and_eorr_as_route_refresh() -> None:
    proto, sock_theirs, emitted = _setup_protocol('send { refresh; parsed; }')
    try:
        borr = RouteRefresh.make_route_refresh(AFI.ipv4, SAFI.unicast, RouteRefresh.BEGIN)
        eorr = RouteRefresh.make_route_refresh(AFI.ipv4, SAFI.unicast, RouteRefresh.END)

        await proto.send(borr.pack_message(proto.negotiated))
        await proto.send(eorr.pack_message(proto.negotiated))

        assert proto.peer.stats['send-refresh'] == 2
        assert len(emitted) == 2
        assert emitted[0][0] == 'send'
        assert isinstance(emitted[0][1], RouteRefresh)
        assert emitted[0][1].reserved == RouteRefresh.BEGIN
        assert isinstance(emitted[1][1], RouteRefresh)
        assert emitted[1][1].reserved == RouteRefresh.END
    finally:
        sock_theirs.close()
        if proto.connection:
            proto.connection.close()


@pytest.mark.asyncio
async def test_protocol_send_dispatches_outbound_update_as_update() -> None:
    proto, sock_theirs, emitted = _setup_protocol('send { update; parsed; }')
    try:
        nlri = INET.from_cidr(CIDR.create_cidr(IP.pton('192.0.2.0'), 24), AFI.ipv4, SAFI.unicast)
        attrs = AttributeCollection()
        attrs.add(NextHop.from_string('127.0.0.1'))
        route = Route(nlri, attrs, nexthop=IP.from_string('127.0.0.1'))
        raw = next(UpdateCollection([route], [], attrs).messages(proto.negotiated, include_withdraw=False))

        await proto.send(raw)

        assert proto.peer.stats['send-update'] == 1
        assert len(emitted) == 1
        assert emitted[0][0] == 'send'
        assert isinstance(emitted[0][1], Update)
    finally:
        sock_theirs.close()
        if proto.connection:
            proto.connection.close()
