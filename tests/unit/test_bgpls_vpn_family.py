"""A route of bgp-ls/bgp-ls-vpn (AFI 16388, SAFI 72) is filed under the family it came in.

It was filed under bgp-ls/bgp-ls (SAFI 71), while everything the adj-rib-in does per family
is asked with the negotiated one: the prefix limit, the End-of-RIB, the purge of an enhanced
route refresh and the stale routes of a graceful restart all looked at an empty family.

What the API prints is another matter: the member of an UPDATE is named `bgp-ls bgp-ls` for
both SAFI, as 5.x names it, and a helper reads it by that name. It is pinned here.
"""

from __future__ import annotations

from collections.abc import Iterable
from copy import copy, deepcopy
from struct import pack
from typing import Any

import pytest

from exabgp.bgp.message import Update
from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.update.attribute import AttributeCollection
from exabgp.bgp.message.update.collection import RoutedNLRI, UpdateCollection
from exabgp.protocol.family import AFI, SAFI, FamilyTuple
from exabgp.protocol.ip import IPv4
from exabgp.reactor.api.response import Response
from exabgp.reactor.peer.handlers.update import UpdateHandler
from exabgp.rib.incoming import IncomingRIB
from tests import negotiation

PLAIN: FamilyTuple = (AFI.bgpls, SAFI.bgp_ls)
VPN: FamilyTuple = (AFI.bgpls, SAFI.bgp_ls_vpn)

RD = bytes([0, 1, 10, 0, 0, 1, 0, 7])
UNKNOWN_CODE = 60000


def tlv(kind: int, value: bytes) -> bytes:
    return pack('!HH', kind, len(value)) + value


def node(asn: int, rd: bytes = RD) -> bytes:
    descriptors = tlv(256, tlv(512, pack('!L', asn)))
    return tlv(1, rd + bytes([1]) + bytes(8) + descriptors)


def reach(safi: SAFI, *nlris: bytes) -> bytes:
    """MP_REACH_NLRI: the next hop of SAFI 72 is a zero RD and an address (RFC 9552 5.5)."""
    nexthop = (bytes(8) if safi == SAFI.bgp_ls_vpn else b'') + bytes([10, 0, 0, 1])
    value = pack('!HBB', int(AFI.bgpls), int(safi), len(nexthop)) + nexthop + b'\0' + b''.join(nlris)
    return b'\x90\x0e' + pack('!H', len(value)) + value


def unreach(safi: SAFI, *nlris: bytes) -> bytes:
    value = pack('!HB', int(AFI.bgpls), int(safi)) + b''.join(nlris)
    return b'\x90\x0f' + pack('!H', len(value)) + value


def body(*mp: bytes) -> bytes:
    attributes = b'\x40\x01\x01\x00' + b'\x40\x02\x00' + b'\x40\x05\x04\x00\x00\x00\x64' + b''.join(mp)
    return b'\0\0' + pack('!H', len(attributes)) + attributes


def session(families: Iterable[FamilyTuple] = (VPN,)) -> Any:
    context, _ = negotiation.context()
    context.negotiated.families = list(families)
    context.neighbor.prefix_limit = {}
    context.neighbor.rib.incoming = IncomingRIB(True, set(families))
    return context


def receive(context: Any, *mp: bytes) -> None:
    message = Update.unpack_message(body(*mp), context.negotiated)
    list(UpdateHandler().handle(context, message))


def parsed(*mp: bytes) -> UpdateCollection:
    context = session((PLAIN, VPN))
    message = Update.unpack_message(body(*mp), context.negotiated)
    collection: UpdateCollection = message.data
    return collection


def test_a_decoded_route_has_the_safi_it_arrived_on() -> None:
    for wire in (node(1), tlv(UNKNOWN_CODE, RD)):
        (routed,) = parsed(reach(SAFI.bgp_ls_vpn, wire)).announces
        for nlri in (routed.nlri, copy(routed.nlri), deepcopy(routed.nlri)):
            assert nlri.family().afi_safi() == VPN
            assert bytes(nlri.pack_nlri(session().negotiated)) == wire
    (routed,) = parsed(reach(SAFI.bgp_ls, node(1, b''))).announces
    assert routed.nlri.family().afi_safi() == PLAIN


def test_the_prefix_limit_of_the_family_is_enforced() -> None:
    context = session()
    context.neighbor.prefix_limit = {VPN: 1}
    with pytest.raises(Notify) as raised:
        receive(context, reach(SAFI.bgp_ls_vpn, node(1), node(2), node(3)))
    assert (raised.value.code, raised.value.subcode) == (6, 1)


def test_the_adj_rib_in_of_the_family_holds_the_route_until_withdrawn() -> None:
    context = session()
    receive(context, reach(SAFI.bgp_ls_vpn, node(1), node(2)))
    assert len(list(context.neighbor.rib.incoming.cached_routes([VPN]))) == 2
    receive(context, unreach(SAFI.bgp_ls_vpn, node(1)))
    assert len(list(context.neighbor.rib.incoming.cached_routes([VPN]))) == 1


def test_an_enhanced_refresh_purges_what_was_not_sent_again() -> None:
    context = session()
    receive(context, reach(SAFI.bgp_ls_vpn, node(1)))
    context.neighbor.rib.incoming.mark_stale(VPN)
    assert len(context.neighbor.rib.incoming.purge_stale(VPN)) == 1


def test_a_graceful_restart_ends_the_stale_routes() -> None:
    context = session()
    receive(context, reach(SAFI.bgp_ls_vpn, node(1)))
    context.neighbor.rib.incoming.retain_for_restart([VPN])
    assert len(context.neighbor.rib.incoming.end_restart(VPN)) == 1


def _mixed_update() -> UpdateCollection:
    """Routes of both SAFI announced and withdrawn at once, which share one member."""
    announced = [
        RoutedNLRI(routed.nlri, IPv4.from_string('10.0.0.1'))
        for safi, wire in ((SAFI.bgp_ls, node(1, b'')), (SAFI.bgp_ls_vpn, node(2)))
        for routed in parsed(reach(safi, wire)).announces
    ]
    withdrawn = [
        nlri
        for safi, wire in ((SAFI.bgp_ls, node(3, b'')), (SAFI.bgp_ls_vpn, node(4)))
        for nlri in parsed(unreach(safi, wire)).withdraws
    ]
    assert (len(announced), len(withdrawn)) == (2, 2)
    return UpdateCollection(announced, withdrawn, AttributeCollection())


def _node_json(asn: int, rest: str = '') -> str:
    return (
        '{ "ls-nlri-type": "bgpls-node", "l3-routing-topology": 0, "protocol-id": 1, '
        f'"node-descriptors": [ {{ "autonomous-system": {asn} }} ]{rest} }}'
    )


@pytest.mark.parametrize(
    'encoder,nexthop',
    [(Response.JSON('6.0.0'), ''), (Response.V4.JSON('4.0.1'), ', "nexthop": "10.0.0.1"')],
    ids=['v6', 'v4'],
)
def test_the_json_names_bgp_ls_for_both_safi(encoder: Any, nexthop: str) -> None:
    rd = ', "rd": "10.0.0.1:7"'
    announced = f'{_node_json(1, nexthop)}, {_node_json(2, rd + nexthop)}'
    withdrawn = f'{_node_json(3)}, {_node_json(4, rd)}'
    expected = (
        '"message": { "update": { '
        f'"announce": {{ "bgp-ls bgp-ls": {{ "10.0.0.1": [ {announced} ] }} }}, '
        f'"withdraw": {{ "bgp-ls bgp-ls": [ {withdrawn} ] }} }} }}'
    )
    context = session()
    encoded = encoder.update(negotiation.neighbor(), 'receive', _mixed_update(), b'', b'', context.negotiated)
    assert expected in encoded, encoded


@pytest.mark.parametrize('encoder', [Response.Text('6.0.0'), Response.V4.Text('4.0.1')], ids=['v6', 'v4'])
def test_the_text_names_bgp_ls_for_both_safi(encoder: Any) -> None:
    prefix = 'neighbor 127.0.0.2 receive update'
    lines = [f'{prefix} start']
    lines += [f'{prefix} announced afi bgp-ls safi bgp-ls next-hop 10.0.0.1'] * 2
    lines += [f'{prefix} withdrawn afi bgp-ls safi bgp-ls'] * 2
    lines += [f'{prefix} end', '']
    context = session()
    encoded = encoder.update(negotiation.neighbor(), 'receive', _mixed_update(), b'', b'', context.negotiated)
    assert encoded == '\n'.join(lines)
