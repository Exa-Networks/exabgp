"""An UPDATE which changes a unicast route and a flow specification together (RFC 8955 6).

The flows are judged again when the unicast routes change, before the UPDATE is applied: the
adj-rib-in still held the older version of a flow the same UPDATE withdrew or announced again.
Not feasible any more, that version was held back as if the peer still wanted it, and a later
unicast route installed it: a filter the peer had withdrawn, or had replaced by another.
"""

from __future__ import annotations

from struct import pack

from exabgp.bgp.message.update.attribute import Attribute
from exabgp.reactor.peer.context import PeerContext
from tests.unit.rfc.test_rfc8955_flowspec import (
    DESTINATION,
    IPV4_FLOW,
    OPTIONAL,
    PEER_AS,
    UNICAST_PREFIX,
    WELL_KNOWN,
    as_path,
    flow_announce,
    flow_withdraw,
    held,
    ibgp_session,
    mp_reach,
    nlri,
    path_attribute,
    peer_context,
    receive,
    unicast_announce,
    unicast_withdraw,
)

FIRST = bytes([192, 0, 2, 11])
SECOND = bytes([192, 0, 2, 22])

ORIGIN = path_attribute(WELL_KNOWN, Attribute.CODE.ORIGIN, bytes([0]))
NEXT_HOP = path_attribute(WELL_KNOWN, Attribute.CODE.NEXT_HOP, bytes([192, 0, 2, 254]))
UNREACH_FLOW = path_attribute(OPTIONAL, Attribute.CODE.MP_UNREACH_NLRI, pack('!HB', 1, 133) + nlri(DESTINATION))


def withdraw_both() -> bytes:
    """One UPDATE withdrawing the unicast route and the flow specification it made feasible."""
    return pack('!H', len(UNICAST_PREFIX)) + UNICAST_PREFIX + pack('!H', len(UNREACH_FLOW)) + UNREACH_FLOW


def announce(originator: bytes, flow: bool) -> bytes:
    """One UPDATE announcing the unicast route, and the flow specification with it when asked."""
    attributes = ORIGIN + as_path(PEER_AS) + NEXT_HOP
    attributes += path_attribute(OPTIONAL, Attribute.CODE.ORIGINATOR_ID, originator)
    if flow:
        reach = mp_reach(1, 133, b'', nlri(DESTINATION))
        attributes += path_attribute(OPTIONAL, Attribute.CODE.MP_REACH_NLRI, reach)
    return pack('!H', 0) + pack('!H', len(attributes)) + attributes + UNICAST_PREFIX


def feasible_flow() -> PeerContext:
    context = peer_context()
    receive(context, unicast_announce(), flow_announce(DESTINATION))
    assert len(held(context, IPV4_FLOW)) == 1, 'the flow is feasible and held'
    return context


def originators(context: PeerContext) -> list[str]:
    routes = context.neighbor.rib.incoming.cached_routes([IPV4_FLOW])
    return [str(route.attributes[Attribute.CODE.ORIGINATOR_ID]) for route in routes]


def test_a_flow_withdrawn_before_its_unicast_route_stays_withdrawn() -> None:
    context = feasible_flow()
    receive(context, flow_withdraw(DESTINATION), unicast_withdraw())
    assert receive(context, unicast_announce()) == []
    assert held(context, IPV4_FLOW) == []


def test_a_flow_withdrawn_with_its_unicast_route_stays_withdrawn() -> None:
    context = feasible_flow()
    # the UPDATE says the flow is withdrawn, so the API is not told a second time
    assert receive(context, withdraw_both()) == []
    assert held(context, IPV4_FLOW) == []

    assert receive(context, unicast_announce()) == [], 'no flow is given to the API with the unicast route'
    assert held(context, IPV4_FLOW) == []


def test_a_flow_announced_again_with_its_unicast_route_is_not_withdrawn() -> None:
    context = peer_context()
    session = ibgp_session()
    receive(context, announce(FIRST, flow=True), negotiated=session)
    assert originators(context) == ['192.0.2.11']

    # after the UPDATE which announces the flow, the API was told of its withdrawal
    assert receive(context, announce(SECOND, flow=True), negotiated=session) == []
    assert originators(context) == ['192.0.2.22']


def test_the_older_version_of_a_flow_does_not_replace_the_newer() -> None:
    context = peer_context()
    session = ibgp_session()
    receive(context, announce(FIRST, flow=True), announce(SECOND, flow=True), negotiated=session)

    # the unicast route from the first originator again: only the older version matches it
    receive(context, announce(FIRST, flow=False), negotiated=session)
    assert originators(context) == [], 'the newer version is not feasible, and the older one was replaced'

    receive(context, announce(SECOND, flow=False), negotiated=session)
    assert originators(context) == ['192.0.2.22']


def test_the_flow_withdrawn_is_no_longer_counted() -> None:
    context = feasible_flow()
    context.neighbor.prefix_limit = {IPV4_FLOW: 1}
    other = bytes([0x01, 0x20, 0xC0, 0x00, 0x02, 0x07])
    receive(context, withdraw_both(), unicast_announce())
    # the one flow the peer holds with us, which is its limit: a second would end the session
    receive(context, flow_announce(other))
    assert len(held(context, IPV4_FLOW)) == 1
