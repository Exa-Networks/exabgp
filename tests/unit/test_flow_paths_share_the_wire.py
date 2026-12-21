"""Withdrawing one path of a flow route took the others off a peer without ADD-PATH.

RFC 7911 3: without ADD-PATH send for the family there is no Path Identifier on the wire, so
all the paths of a flow are one route to that peer.  The outgoing RIB knows it from
NLRI.carries_path_info(), which Flow left answering False: both paths were announced, one over
the other, and the withdrawal of either removed the flow while the RIB still held a path.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.nlri import NLRI
from exabgp.bgp.message.update.nlri.cidr import CIDR
from exabgp.bgp.message.update.nlri.flow import Flow, Flow4Destination, Flow4Source
from exabgp.bgp.message.update.nlri.inet import INET
from exabgp.bgp.message.update.nlri.qualifier import PathInfo
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IP
from exabgp.rib.outgoing import OutgoingRIB
from exabgp.rib.route import Route

FLOW = (AFI.ipv4, SAFI.flow_ip)
UNICAST = (AFI.ipv4, SAFI.unicast)


def flow(path: PathInfo) -> Flow:
    nlri = Flow.make_flow(*FLOW)
    nlri.add(Flow4Destination.make_prefix4(IP.pton('10.0.0.0'), 24))
    nlri.addpath = path
    return nlri


def unicast(path: PathInfo) -> INET:
    return INET.from_cidr(CIDR.create_cidr(IP.pton('10.0.0.0'), 24), *UNICAST, path)


class Peer:
    """What the other side holds after each flush, keyed by the NLRI it was sent."""

    def __init__(self, family: tuple[AFI, SAFI], add_path: bool) -> None:
        # a fresh instance: Negotiated.UNSET is shared by the whole interpreter
        self.negotiated = Negotiated._create_unset()
        if add_path:
            self.negotiated.addpath._send[family] = True
        self.rib = OutgoingRIB(cache=True, families={family})
        self.held: set[bytes] = set()

    def flush(self) -> int:
        for update in self.rib.updates(False, {}, self.negotiated):
            for nlri in update.withdraws:
                self.held.discard(bytes(nlri.pack_nlri(self.negotiated)))
            for routed in update.announces:
                self.held.add(bytes(routed.nlri.pack_nlri(self.negotiated)))
        return len(self.held)


@pytest.mark.parametrize('make,family', [(unicast, UNICAST), (flow, FLOW)], ids=['unicast', 'flow'])
@pytest.mark.parametrize('withdrawn', [1, 2])
@pytest.mark.parametrize('add_path,announced', [(False, 1), (True, 2)], ids=['one-path', 'add-path'])
def test_the_peer_keeps_the_path_left(
    make: Callable[[PathInfo], NLRI], family: tuple[AFI, SAFI], withdrawn: int, add_path: bool, announced: int
) -> None:
    def route(path: int) -> Route:
        return Route(make(PathInfo.make_from_integer(path)), AttributeCollection(), nexthop=IP.NoNextHop)

    peer = Peer(family, add_path)
    peer.rib.add_to_rib(route(1))
    peer.rib.add_to_rib(route(2))
    assert peer.flush() == announced

    peer.rib.del_from_rib(route(withdrawn))
    assert peer.flush() == 1, 'the path still in the RIB is the one the peer holds'

    peer.rib.del_from_rib(route(3 - withdrawn))
    assert peer.flush() == 0


def test_only_a_flow_with_an_identifier_carries_one() -> None:
    assert flow(PathInfo.make_from_integer(1)).carries_path_info()
    assert flow(PathInfo.NOPATH).carries_path_info()
    assert not flow(PathInfo.DISABLED).carries_path_info()


def test_an_identifier_is_replaced_on_a_copy() -> None:
    original = flow(PathInfo.make_from_integer(1))
    replaced = original.with_path_info(PathInfo.make_from_integer(7))

    assert replaced.index() == flow(PathInfo.make_from_integer(7)).index()
    assert original.index() == flow(PathInfo.make_from_integer(1)).index()

    replaced.add(Flow4Source.make_prefix4(IP.pton('10.1.0.0'), 24))
    assert original.index() == flow(PathInfo.make_from_integer(1)).index(), 'the copy shares no rule'
