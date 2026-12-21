"""The paths of one flow route were each counted as a prefix of their own.

Flow.index() holds the Path Identifier since ADD-PATH was added to the flow families, and
Flow.prefix_index() was left as index().  prefix_index() is what groups the paths of one
prefix, for the prefix-limit of the routes received and the paths-limit of those sent, so a
second path of a flow the peer already announced ended the session with a Cease, and a peer
which asked for one path of each prefix was sent them all.
"""

from __future__ import annotations

import pytest

from exabgp.bgp.message import Action
from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.nlri import NLRI
from exabgp.bgp.neighbor import Neighbor
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IP
from exabgp.rib import prefix_limit
from exabgp.rib.incoming import IncomingRIB
from exabgp.rib.outgoing import OutgoingRIB
from exabgp.rib.route import Route

FLOW = (AFI.ipv4, SAFI.flow_ip)
FLOW_VPN = (AFI.ipv4, SAFI.flow_vpn)
RD = bytes([0, 0, 0xFD, 0xE8, 0, 0, 0, 1])
TO_10_0_0 = bytes([1, 24, 10, 0, 0])
TO_10_0_1 = bytes([1, 24, 10, 0, 1])


def received(path: int, rules: bytes = TO_10_0_0, family: tuple[AFI, SAFI] = FLOW) -> NLRI:
    wire = path.to_bytes(4, 'big') + bytes([len(rules)]) + rules
    nlri, rest = NLRI.unpack_nlri(*family, wire, Action.ANNOUNCE, True, Negotiated.UNSET)
    assert not rest and nlri is not NLRI.INVALID
    return nlri


@pytest.mark.parametrize('family,rd', [(FLOW, b''), (FLOW_VPN, RD)], ids=['flow', 'flow-vpn'])
def test_two_paths_are_two_routes_and_one_prefix(family: tuple[AFI, SAFI], rd: bytes) -> None:
    one, two = received(1, rd + TO_10_0_0, family), received(2, rd + TO_10_0_0, family)

    assert one.index() != two.index()
    assert one.prefix_index() == two.prefix_index()


def test_two_flows_with_one_identifier_are_two_prefixes() -> None:
    assert received(1).prefix_index() != received(1, TO_10_0_1).prefix_index()


def limited_to_one() -> Neighbor:
    neighbor = Neighbor()
    neighbor.prefix_limit = {FLOW: 1}
    neighbor.rib.incoming = IncomingRIB(cache=True, families={FLOW})
    return neighbor


def test_a_second_path_of_one_flow_is_within_a_prefix_limit_of_one() -> None:
    neighbor = limited_to_one()

    prefix_limit.admit(neighbor, received(1))
    prefix_limit.admit(neighbor, received(2))


def test_a_second_flow_is_over_a_prefix_limit_of_one() -> None:
    neighbor = limited_to_one()

    prefix_limit.admit(neighbor, received(1))
    with pytest.raises(Notify):
        prefix_limit.admit(neighbor, received(1, TO_10_0_1))


def test_a_peer_taking_one_path_of_each_prefix_is_sent_one() -> None:
    rib = OutgoingRIB(cache=True, families={FLOW})
    for path in (1, 2):
        rib.add_to_rib(Route(received(path), AttributeCollection(), nexthop=IP.NoNextHop))

    sent = [routed for update in rib.updates(False, {FLOW: 1}) for routed in update.announces]

    assert len(sent) == 1
