"""Experimental IPv4 packet-content support through the native FlowSpec paths."""

from copy import copy, deepcopy
from unittest.mock import Mock

import pytest

from exabgp.bgp.message.action import Action
from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute import Attribute
from exabgp.bgp.message.update.nlri.flow import Flow, FlowPacketContent
from exabgp.bgp.message.update.nlri.nlri import NLRI
from exabgp.configuration.grammar.error import ConfigError
from exabgp.configuration.grammar.read import read_command, read_text
from exabgp.configuration.grammar.tree.flow import announce_flow_words
from exabgp.protocol.family import AFI, SAFI
from exabgp.reactor.api import API

MATCH = 'packet-content ipv4 udp-payload 0 0x0058 0xffff'
COMMAND = f'flow destination 192.0.2.1/32 protocol udp destination-port =9000 {MATCH} discard'
WIRE = bytes.fromhex('16 01 20 c0000201 03 8111 05 912328 0e 12000002 0058 ffff')


def test_native_configuration_and_api_use_the_same_nlri() -> None:
    config = (
        'neighbor 127.0.0.2 { router-id 192.0.2.1; local-address 127.0.0.1; local-as 1; peer-as 2;'
        ' family { ipv4 flow; } flow { route content { match {'
        f' destination 192.0.2.1/32; protocol udp; destination-port =9000; {MATCH};'
        ' } then { discard; } } } }'
    )
    configured = read_text(config).neighbors[0].routes[0]
    (announced,), _ = read_command('ipv4', COMMAND, True)
    assert configured.nlri.pack_nlri(Negotiated.UNSET) == WIRE
    assert announced.nlri.pack_nlri(Negotiated.UNSET) == WIRE

    decoded, remaining = Flow.unpack_nlri(AFI.ipv4, SAFI.flow_ip, WIRE, Action.ANNOUNCE, False, Negotiated.UNSET)
    assert remaining == b''
    assert str(decoded) == str(announced.nlri)
    rendered = ' '.join(announce_flow_words(announced))
    (withdrawn,), _ = read_command('ipv4', f'flow {rendered}', False)
    assert withdrawn.nlri.index() == announced.nlri.index()
    api = API(Mock())
    (api_announced,) = api.api_flow(f'announce flow route {rendered}')
    (api_withdrawn,) = api.api_flow(f'withdraw flow route {rendered}')
    assert api_announced.nlri.pack_nlri(Negotiated.UNSET) == WIRE
    assert api_withdrawn.nlri.index() == api_announced.nlri.index()


def test_maximum_length_component_uses_extended_nlri_length() -> None:
    component = FlowPacketContent(2, 10, bytes(range(255)), b'\xff' * 255)
    nlri = Flow.make_flow(AFI.ipv4, SAFI.flow_ip)
    assert nlri.add(component)
    wire = nlri.pack_nlri(Negotiated.UNSET)
    assert wire[:7] == bytes.fromhex('f203 0e 12000aff')
    decoded, remaining = Flow.unpack_nlri(
        AFI.ipv4, SAFI.flow_ip, bytes(wire) + b'next', Action.ANNOUNCE, False, Negotiated.UNSET
    )
    assert remaining == b'next'
    assert str(decoded) == str(nlri)


@pytest.mark.parametrize(
    'component',
    [
        '0e120000020058ff',  # truncated mask
        '0e220000020058ffff',  # wrong PType
        '0e12000000',  # zero length
        '0e1200000200580000',  # empty mask
        '0e140000020058ffff',  # undefined OType
        '0e',  # missing header
        '0e12',
        '0e1200',
        '0e120000',
        '0e120000020058ffff00',  # trailing byte
        '0e120000020058ffff0e120000020058ffff',  # duplicate
    ],
)
def test_bad_wire_component_invalidates_the_entire_nlri(component: str) -> None:
    payload = bytes.fromhex('038111' + component)
    decoded, remaining = Flow.unpack_nlri(
        AFI.ipv4, SAFI.flow_ip, bytes([len(payload)]) + payload, Action.ANNOUNCE, False, Negotiated.UNSET
    )
    assert decoded is NLRI.INVALID
    assert remaining == b''


@pytest.mark.parametrize(
    'section, match',
    [
        ('ipv4', f'{MATCH} {MATCH}'),
        ('ipv6', MATCH),
        ('ipv4', 'packet-content ipv4 udp-payload 0 0x0058 0xff'),
        ('ipv4', 'packet-content ipv4 udp-payload 0 0x0058 0x0000'),
    ],
)
def test_invalid_configuration_is_rejected(section: str, match: str) -> None:
    with pytest.raises(ConfigError):
        read_command(section, f'flow {match} discard', True)


@pytest.mark.parametrize('match', ['', MATCH])
def test_redirect_to_ip_encodes_an_explicit_next_hop(match: str) -> None:
    api = API(Mock())
    for keyword in ('redirect', 'redirect-to-nexthop-ietf'):
        command = f'flow route destination 192.0.2.7/32 {match} {keyword} 198.51.100.2'
        (route,) = api.api_flow(f'announce {command}')
        community = route.attributes[Attribute.CODE.EXTENDED_COMMUNITY].communities[0]
        assert community.pack() == bytes.fromhex('01 0c c6 33 64 02 00 00')
        (withdrawn,) = api.api_flow(f'withdraw {command}')
        assert withdrawn.nlri.index() == route.nlri.index()


@pytest.mark.parametrize('component', ['12', '1400000101ff', '12000000', '120000010100'])
def test_bad_component_raises_notify(component: str) -> None:
    with pytest.raises(Notify) as exc:
        FlowPacketContent.make(bytes.fromhex(component))
    assert (exc.value.notification.code, exc.value.notification.subcode) == (3, 10)


@pytest.mark.parametrize('offset', ['0o10', '0b10', '1_0', '+10', '-1', '٣', '0x1_0', '0x', '65536'])
def test_invalid_offset_is_rejected(offset: str) -> None:
    with pytest.raises(ConfigError):
        read_command('ipv4', f'flow packet-content ipv4 udp-payload {offset} 0x58 0xff discard', True)


@pytest.mark.parametrize('octets', ['"0x58  58"', '"0x 58 "', '0x5', '0x', '0x5g'])
@pytest.mark.parametrize('mask', [False, True])
def test_invalid_hex_octets_are_rejected(octets: str, mask: bool) -> None:
    content, mask_value = ('0x58', octets) if mask else (octets, '0xff')
    with pytest.raises(ConfigError):
        read_command('ipv4', f'flow packet-content ipv4 udp-payload 0 {content} {mask_value} discard', True)


def test_unknown_offset_type_lists_allowed_values() -> None:
    with pytest.raises(ConfigError) as exc:
        read_command('ipv4', 'flow packet-content ipv4 unknown 0 0x58 0xff discard', True)
    assert 'not a valid packet-content offset type' in str(exc.value)
    for offset_type in FlowPacketContent.OFFSET_TYPES:
        assert offset_type in str(exc.value)


@pytest.mark.parametrize('offset', ['10', '010', '0xa', '0XA'])
def test_decimal_and_hexadecimal_offsets(offset: str) -> None:
    (route,), _ = read_command('ipv4', f'flow packet-content ipv4 udp-payload {offset} 0x58 0xff discard', True)
    assert route.nlri.pack_nlri(Negotiated.UNSET) == bytes.fromhex('07 0e 12000a01 58 ff')


def test_copy_packet_content_and_deepcopy_flow() -> None:
    component = FlowPacketContent(2, 10, b'\x58', b'\xff')
    for clone in (copy(component), deepcopy(component)):
        assert clone is not component
        assert clone.pack() == component.pack()
    flow = Flow.make_flow(AFI.ipv4, SAFI.flow_ip)
    assert flow.add(component)
    cloned = deepcopy(flow)
    assert cloned is not flow
    assert cloned.rules[FlowPacketContent.ID][0] is not component
    assert cloned.pack_nlri(Negotiated.UNSET) == flow.pack_nlri(Negotiated.UNSET)


@pytest.mark.parametrize(
    'protocol, offset_type, possible',
    [
        ('tcp', 'udp-payload', False),
        ('udp', 'tcp-payload', False),
        ('udp', 'udp-payload', True),
        ('tcp', 'tcp-payload', True),
        ('6', 'udp-payload', False),
        ('17', 'udp-payload', True),
        ('[ tcp udp ]', 'udp-payload', True),
        ('[ udp tcp ]', 'udp-payload', True),
        ('[ tcp icmp ]', 'udp-payload', False),
        ('!=tcp', 'udp-payload', True),
        ('!=udp', 'udp-payload', False),
        ('<17', 'udp-payload', False),
        ('<=17', 'udp-payload', True),
        ('>17', 'udp-payload', False),
        ('>=17', 'udp-payload', True),
        ('>6&<18', 'udp-payload', True),
        ('>6&<17', 'udp-payload', False),
        ('[ tcp >6&<18 ]', 'udp-payload', True),
        ('[ udp >17&<20 ]', 'udp-payload', True),
        ('[ udp&!=udp tcp ]', 'udp-payload', False),
        ('true0', 'udp-payload', True),
        ('false0', 'udp-payload', False),
        ('tcp', 'ip-header', True),
        ('udp', 'ip-payload', True),
        ('', 'udp-payload', True),
        ('', 'tcp-payload', True),
    ],
)
def test_transport_payload_protocol_compatibility(protocol: str, offset_type: str, possible: bool) -> None:
    match = f'protocol {protocol} ' if protocol else ''
    command = f'flow {match}packet-content ipv4 {offset_type} 0 0x58 0xff discard'
    announced, _ = read_command('ipv4', command, True)
    assert bool(announced) is possible

    # A route announced by an older implementation must remain withdrawable.
    (withdrawn,), _ = read_command('ipv4', command, False)
    assert bool(withdrawn.nlri.unmatchable()) is not possible
    wire = withdrawn.nlri.pack_nlri(Negotiated.UNSET)
    decoded, remaining = Flow.unpack_nlri(AFI.ipv4, SAFI.flow_ip, wire, Action.ANNOUNCE, False, Negotiated.UNSET)
    assert isinstance(decoded, Flow)
    assert remaining == b''
    assert bool(decoded.unmatchable()) is not possible


def test_incompatible_packet_content_is_not_announced_but_can_be_withdrawn() -> None:
    api = API(Mock())
    command = f'flow route protocol tcp {MATCH} discard'
    assert api.api_flow(f'announce {command}') == []
    (withdrawn,) = api.api_flow(f'withdraw {command}')
    assert withdrawn.nlri.unmatchable()


def test_incompatible_packet_content_does_not_prevent_configuration_loading() -> None:
    config = (
        'neighbor 127.0.0.2 { router-id 192.0.2.1; local-address 127.0.0.1; local-as 1; peer-as 2;'
        ' family { ipv4 flow; } flow {'
        f' route incompatible {{ match {{ protocol tcp; {MATCH}; }} then {{ discard; }} }}'
        f' route compatible {{ match {{ protocol udp; {MATCH}; }} then {{ discard; }} }}'
        ' } }'
    )
    (route,) = read_text(config).neighbors[0].routes
    assert 'protocol =udp' in str(route.nlri)


@pytest.mark.parametrize('protocol, possible', [('tcp', False), ('[ tcp udp ]', True)])
def test_transport_payload_protocol_compatibility_in_flow_vpn(protocol: str, possible: bool) -> None:
    command = f'flow-vpn rd 65001:1 protocol {protocol} {MATCH} discard'
    announced, _ = read_command('ipv4', command, True)
    assert bool(announced) is possible
    (withdrawn,), _ = read_command('ipv4', command, False)
    assert withdrawn.nlri.safi == SAFI.flow_vpn
    assert bool(withdrawn.nlri.unmatchable()) is not possible
