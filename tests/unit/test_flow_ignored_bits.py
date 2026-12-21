"""One flow received with other values in the bits a receiver ignores was a second route.

RFC 8955 4.2.1.1 and 4.2.1.2 reserve bits of the operator which MUST be ignored on decoding, and
the AND of the first one is treated as unset. RFC 4271 4.3 calls the bits past the length of a
prefix irrelevant, and RFC 8956 3.1 the padding of an IPv6 pattern. The rules left them out and
index() did not: two routes with one text, and a withdrawal which differed in such a bit left
the flow in the adj-rib-in.

Only the key changed. What was received is kept and sent as it was, and a flow of the
configuration keeps the key of what it sends.
"""

from __future__ import annotations

from copy import copy, deepcopy

import pytest

from exabgp.bgp.message import Action
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.nlri.flow import Flow, Flow4Destination, FlowIPProtocol, NumericOperator
from exabgp.bgp.message.update.nlri.nlri import NLRI
from exabgp.protocol import Protocol
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IP
from exabgp.rib.incoming import IncomingRIB
from exabgp.rib.route import Route

RD = '0000fde800000001'

SAME = [
    pytest.param(AFI.ipv4, SAFI.flow_ip, '01170a0000', '01170a0001', id='ipv4-host-bit'),
    pytest.param(AFI.ipv4, SAFI.flow_ip, '02090a00', '02090a7f', id='ipv4-source-host-bits'),
    pytest.param(AFI.ipv4, SAFI.flow_vpn, RD + '01170a0000', RD + '01170a0001', id='flow-vpn-host-bit'),
    pytest.param(AFI.ipv6, SAFI.flow_ip, '011400200100', '01140020010f', id='ipv6-padding'),
    pytest.param(AFI.ipv4, SAFI.flow_ip, '038106', '038906', id='numeric-reserved-bit'),
    pytest.param(AFI.ipv4, SAFI.flow_ip, '038106', '03c106', id='first-operator-and'),
    pytest.param(AFI.ipv4, SAFI.flow_ip, '098102', '098d02', id='binary-reserved-bits'),
    pytest.param(AFI.ipv4, SAFI.flow_ip, '0c8102', '0c81f2', id='fragment-reserved-bits'),
    pytest.param(AFI.ipv4, SAFI.flow_ip, '01170a0000038106', '01170a0001038906', id='two-components'),
]


def received(rules: str, afi: AFI = AFI.ipv4, safi: SAFI = SAFI.flow_ip) -> Flow:
    wire = bytes.fromhex(rules)
    nlri, rest = Flow.unpack_nlri(afi, safi, bytes([len(wire)]) + wire, Action.ANNOUNCE, False, Negotiated.UNSET)
    assert not rest and nlri is not NLRI.INVALID
    return nlri


@pytest.mark.parametrize('afi,safi,clean,dirty', SAME)
def test_one_filter_is_one_route(afi: AFI, safi: SAFI, clean: str, dirty: str) -> None:
    one, other = received(clean, afi, safi), received(dirty, afi, safi)

    assert str(one) == str(other), 'the two are not one filter, so this tests nothing'
    assert one.index() == other.index()
    assert one.prefix_index() == other.prefix_index()
    assert one == other
    assert hash(one) == hash(other)


@pytest.mark.parametrize('afi,safi,clean,dirty', SAME)
def test_what_was_received_is_sent_unchanged(afi: AFI, safi: SAFI, clean: str, dirty: str) -> None:
    for rules in (clean, dirty):
        flow = received(rules, afi, safi)
        flow.index(), flow.prefix_index(), hash(flow)
        for each in (flow, copy(flow), deepcopy(flow)):
            assert bytes(each.pack_nlri(Negotiated.UNSET)) == bytes([len(rules) // 2]) + bytes.fromhex(rules)
            assert each.index() == flow.index()


def test_a_flow_without_such_a_bit_keeps_its_key() -> None:
    flow = received('038106')

    assert flow.index().endswith(bytes.fromhex('03038106'))


def test_the_withdrawal_removes_the_flow_from_the_adj_rib_in() -> None:
    rib = IncomingRIB(cache=True, families={(AFI.ipv4, SAFI.flow_ip)})
    rib.update_cache(Route(received('01170a0001'), AttributeCollection(), nexthop=IP.NoNextHop))

    rib.update_cache_withdraw(received('01170a0000'))

    assert list(rib.cached_routes()) == []


@pytest.mark.parametrize(
    'one,other',
    [
        ('01170a0000', '01180a0000'),  # another length
        ('038106', '038206'),  # another operator
        ('038106', '038111'),  # another value
        ('030306c50a', '030306850a'),  # the AND of an operator which is not the first
        ('058150', '05910050'),  # another width, which RFC 8955 5.1 orders apart
    ],
    ids=['length', 'operator', 'value', 'second-operator-and', 'width'],
)
def test_two_filters_stay_two_routes(one: str, other: str) -> None:
    assert received(one).index() != received(other).index()


def configured(address: str) -> Flow:
    flow = Flow.make_flow()
    assert flow.add(Flow4Destination.make_prefix4(IP.pton(address), 23))
    return flow


def test_a_configured_flow_is_keyed_on_what_it_sends() -> None:
    """Its host bits are sent, so two flows which differ in them are two flows for the peer."""
    zero, one = configured('10.0.0.0'), configured('10.0.1.0')

    for _ in range(2):  # before it is packed, and once it is
        assert bytes(one.pack_nlri(Negotiated.UNSET)) == bytes.fromhex('0501170a0001')
        assert one.index() != zero.index()


def test_a_received_flow_given_another_rule_is_keyed_on_the_whole() -> None:
    flow = received('01170a0001')
    before = flow.index()
    assert flow.add(FlowIPProtocol(NumericOperator.EQ, Protocol(6)))

    assert flow.index() != before
    assert bytes(flow.pack_nlri(Negotiated.UNSET)) == bytes.fromhex('0801170a0001038106')
    assert flow.index().endswith(bytes.fromhex('0801170a0001038106'))
