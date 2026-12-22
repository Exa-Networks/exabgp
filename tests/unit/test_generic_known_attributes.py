"""An attribute ExaBGP knows can be written as octets, `attribute [ 0x<code> 0x<flag> 0x<value> ]`.

It is then kept as a GenericAttribute and sent as written. The code reading the attribute of a
code took it for the class of that code, and raised AttributeError: when the route was sent,
which reset the session, at every session since the route was still to be sent, or when the
configuration was loaded.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.bgp.message.direction import Direction
from exabgp.bgp.message.open.asn import ASN
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.attribute.community.extended.rt import RouteTargetASN2Number
from exabgp.bgp.message.update.nlri.rtc import RTC
from exabgp.bgp.neighbor import Neighbor
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.ip import IP
from exabgp.rib.route import Route
from tests.api_daemon import FIRST, Daemon


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.send('session ping')
    yield created
    created.close()


def sent(neighbor: Neighbor) -> list[bytes]:
    """The UPDATE messages now due to the neighbor, as Protocol.new_update makes them."""
    negotiated = Negotiated.make_negotiated(neighbor, Direction.OUT)
    negotiated.local_as, negotiated.peer_as, negotiated.asn4 = ASN(65000), ASN(65001), True
    negotiated.families = neighbor.families()
    updates = neighbor.rib.outgoing.updates(neighbor.group_updates, negotiated=negotiated)
    return [message for update in updates for message in update.messages(negotiated)]


def configured(statements: str, options: str = '') -> Neighbor:
    configuration = Configuration(
        [
            f"""neighbor 192.0.2.1 {{
                router-id 192.0.2.2;
                local-address 192.0.2.2;
                local-as 65000;
                peer-as 65001;
                {options}
                family {{ ipv4 unicast; ipv4 flow; ipv4 mpls-vpn; ipv4 rtc; ipv4 mcast-vpn; }}
                {statements}
            }}"""
        ],
        text=True,
    )
    assert configuration.reload(), str(configuration.error)
    (neighbor,) = configuration.neighbors.values()
    return neighbor


# =============================================================================== NEXT_HOP

NEXT_HOP = 'attribute [ 0x03 0x40 0x01020304 ]'
NEXT_HOP_OCTETS = bytes.fromhex('400304 01020304')


def test_a_flow_route_with_a_next_hop_of_octets_is_sent(daemon: Daemon) -> None:
    assert daemon.send(f'peer * announce ipv4 flow destination 10.0.0.0/24 {NEXT_HOP}') == ['done']
    (message,) = sent(daemon.neighbor(FIRST))
    assert NEXT_HOP_OCTETS in message


def test_a_route_with_a_next_hop_and_one_of_octets_is_sent() -> None:
    join = 'shared-join rp 10.99.199.1 group 239.251.255.228 rd 65000:99999 source-as 65000'
    neighbor = configured(f'announce {{ ipv4 {{ mcast-vpn {join} {NEXT_HOP} next-hop 10.10.6.3; }} }}')
    (message,) = sent(neighbor)
    assert NEXT_HOP_OCTETS in message
    assert bytes.fromhex('0a0a0603') in message, 'the next-hop of MP_REACH_NLRI is the one given as such'


def test_a_vpn_route_with_only_a_next_hop_of_octets_is_refused(daemon: Daemon) -> None:
    """MP_REACH_NLRI needs a next-hop, which octets kept as written do not give it."""
    lines = daemon.send(f'peer * announce ipv4 mpls-vpn 10.0.0.0/24 rd 1:1 label 100 {NEXT_HOP}')
    assert lines[-1] == 'error', lines
    assert 'requires nexthop' in lines[0]
    assert daemon.announced(FIRST) == []


# ================================================================================ AS_PATH

AS_PATH = 'attribute [ 0x02 0x40 0x02010000fde8 ]'
AS_PATH_OCTETS = bytes.fromhex('400206 02010000fde8')


def test_a_configured_route_with_an_as_path_of_octets_is_sent() -> None:
    neighbor = configured(f'static {{ route 10.0.0.0/24 next-hop 192.0.2.2 {AS_PATH}; }}')
    (message,) = sent(neighbor)
    assert message.count(AS_PATH_OCTETS) == 1


def test_an_api_route_with_an_as_path_of_octets_is_sent(daemon: Daemon) -> None:
    assert daemon.send(f'peer * announce route 10.0.0.0/24 next-hop 1.2.3.4 {AS_PATH}') == ['done']
    (message,) = sent(daemon.neighbor(FIRST))
    assert message.count(AS_PATH_OCTETS) == 1


# ===================================================================== EXTENDED_COMMUNITY


def vpn_neighbor(octets: str) -> Neighbor:
    """A neighbor filtering by Route Target, with one VPN route whose communities are octets."""
    route = f'route 10.0.0.0/24 rd 1:1 label 100 next-hop 192.0.2.2 attribute [ 0x10 0xc0 0x{octets} ];'
    return configured(f'static {{ {route} }}', options='route-target-filter true;')


def member_of(neighbor: Neighbor, target: int) -> None:
    """Hold the RT membership NLRI by which the peer asks for Route Target 65000:<target>."""
    nlri = RTC.make_rtc(ASN(65001), RouteTargetASN2Number.make_route_target(65000, target))
    neighbor.rib.incoming.update_cache(Route(nlri, AttributeCollection(), IP.from_string('192.0.2.1')))


# a rate-limit, then the Route Target 65000:1
TARGET_OCTETS = '8006000000000000' + '0002fde800000001'


@pytest.mark.parametrize('target, messages', [(1, 1), (2, 0)])
def test_the_route_target_filter_reads_communities_of_octets(target: int, messages: int) -> None:
    neighbor = vpn_neighbor(TARGET_OCTETS)
    member_of(neighbor, target)
    assert len(sent(neighbor)) == messages


def test_octets_which_are_not_communities_hold_no_route_target() -> None:
    neighbor = vpn_neighbor(TARGET_OCTETS[:-2])
    member_of(neighbor, 1)
    assert sent(neighbor) == []


@pytest.mark.parametrize(
    'community, next_hop',
    # redirect to the next-hop (draft-simpson-idr-flowspec-redirect-ip), then a rate-limit
    [('0800000000000000', '04 01020304'), ('8006000000000000', '00')],
)
def test_a_flow_route_reads_its_redirection_in_communities_of_octets(
    daemon: Daemon, community: str, next_hop: str
) -> None:
    """The next-hop of a flow route is sent with the one community which gives it a meaning."""
    octets = f'attribute [ 0x10 0xc0 0x{community} ]'
    command = f'peer * announce ipv4 flow destination 10.0.0.0/24 {octets} redirect-simpson 1.2.3.4'
    assert daemon.send(command) == ['done']
    (message,) = sent(daemon.neighbor(FIRST))
    # MP_REACH_NLRI: AFI 1, SAFI 133, the next-hop and its length, a reserved octet, the NLRI
    assert bytes.fromhex(f'0001 85 {next_hop} 00 05 0118 0a0000') in message
    assert bytes.fromhex(community) in message
