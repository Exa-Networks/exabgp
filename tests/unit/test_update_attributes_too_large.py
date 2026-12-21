"""Attributes which can not be sent cost their own route, not the session.

Attributes leaving no room for a route in a message are logged as `attributes_too_large` and
the route is not sent. An attribute longer than its two-octet length field raised struct.error
out of the peer loop instead: the session was reset, again each time it came back.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.bgp.message.direction import Direction
from exabgp.bgp.message.open.asn import ASN
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update import UpdateCollection
from exabgp.bgp.message.update.attribute import GenericAttribute
from exabgp.bgp.message.update.attribute.attribute import AttributeTooLong
from exabgp.bgp.message.update.attribute.community import Communities
from exabgp.bgp.message.update.collection import RoutedNLRI
from exabgp.logger import log
from tests.api_daemon import FIRST, Daemon

ROUTE = 'peer * announce route 10.0.0.0/24 next-hop 1.2.3.4'
VPN_ROUTE = 'peer * announce ipv4 mpls-vpn 10.0.0.0/24 rd 1:1 label 100 next-hop 1.2.3.4'
OTHER_ROUTE = 'peer * announce route 10.0.1.0/24 next-hop 1.2.3.4'
OTHER_PREFIX = bytes.fromhex('180a0001')

# the most the length field of an attribute can say, and one more
LONGEST = 0xFFFF
TOO_LONG = LONGEST + 1
# more than a message, which is 4096 octets, and less than the length field allows
LARGE = 5000


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.send('session ping')
    yield created
    created.close()


@pytest.fixture
def critical(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    logged: list[str] = []
    monkeypatch.setattr(log, 'critical', lambda message, *_: logged.append(message()))
    return logged


def octets(size: int) -> str:
    return f'attribute [ 0x63 0xc0 0x{"ab" * size} ]'


def session(daemon: Daemon) -> Negotiated:
    neighbor = daemon.neighbor(FIRST)
    negotiated = Negotiated.make_negotiated(neighbor, Direction.OUT)
    negotiated.local_as, negotiated.peer_as, negotiated.asn4 = ASN(65000), ASN(65001), True
    negotiated.families = neighbor.families()
    return negotiated


def sent(daemon: Daemon) -> list[bytes]:
    """The UPDATE messages now due to the first neighbor, as Protocol.new_update makes them."""
    negotiated = session(daemon)
    updates = daemon.neighbor(FIRST).rib.outgoing.updates(True, negotiated=negotiated)
    return [message for update in updates for message in update.messages(negotiated)]


@pytest.mark.parametrize('route', [ROUTE, VPN_ROUTE])
@pytest.mark.parametrize('size', [LARGE, LONGEST, TOO_LONG])
def test_a_route_whose_attributes_do_not_fit_is_logged_and_the_others_sent(
    daemon: Daemon, critical: list[str], route: str, size: int
) -> None:
    daemon.send(f'{route} {octets(size)}')
    daemon.send(OTHER_ROUTE)
    (message,) = sent(daemon)
    assert message.endswith(OTHER_PREFIX)
    assert critical == ['update.pack.error reason=attributes_too_large']


def test_a_withdrawal_carries_no_attribute_so_it_is_sent(daemon: Daemon, critical: list[str]) -> None:
    daemon.send(f'{ROUTE} {octets(TOO_LONG)}')
    (route,) = daemon.neighbor(FIRST).rib.outgoing.cached_routes(None)
    withdrawal = UpdateCollection([], [route.nlri], route.attributes)
    assert len(list(withdrawal.messages(session(daemon)))) == 1
    assert critical == []


def test_a_withdrawal_beside_an_announcement_which_does_not_fit_is_sent(daemon: Daemon, critical: list[str]) -> None:
    daemon.send(f'{ROUTE} {octets(TOO_LONG)}')
    (route,) = daemon.neighbor(FIRST).rib.outgoing.cached_routes(None)
    both = UpdateCollection([RoutedNLRI(route.nlri, route.nexthop)], [route.nlri], route.attributes)
    (message,) = both.messages(session(daemon))
    # the withdrawn prefix, and no path attribute
    assert message[19:] == bytes.fromhex('0004 180a0000 0000')
    assert critical == ['update.pack.error reason=attributes_too_large']


def test_an_attribute_says_it_is_too_long() -> None:
    longest = GenericAttribute.make_generic(0x63, 0xC0, bytes(LONGEST))
    assert len(longest.pack_attribute()) == LONGEST + 4
    with pytest.raises(AttributeTooLong):
        GenericAttribute.make_generic(0x63, 0xC0, bytes(TOO_LONG)).pack_attribute()
    # a parsed attribute is packed by Attribute._attribute
    with pytest.raises(AttributeTooLong):
        Communities(bytes(TOO_LONG)).pack_attribute(Negotiated.UNSET)


def test_attributes_with_no_route_which_can_not_be_packed_are_logged(daemon: Daemon, critical: list[str]) -> None:
    daemon.send(f'peer * announce attributes next-hop 1.2.3.4 {octets(TOO_LONG)}')
    assert sent(daemon) == []
    assert critical == ['update.pack.error reason=attributes_too_large']


# with one of LONGEST the attributes are together too long for the field giving their length as well
@pytest.mark.parametrize('size', [LARGE, LONGEST])
def test_attributes_with_no_route_wider_than_a_message_are_logged(
    daemon: Daemon, critical: list[str], size: int
) -> None:
    """The peer would answer a message over the negotiated size with Bad Message Length, and close."""
    daemon.send(f'peer * announce attributes next-hop 1.2.3.4 {octets(size)}')
    assert sent(daemon) == []
    assert critical == ['update.pack.error reason=attributes_too_large']


def test_attributes_with_no_route_may_fill_a_message(daemon: Daemon, critical: list[str]) -> None:
    command = 'peer * announce attributes next-hop 1.2.3.4 '
    daemon.send(command + octets(LARGE // 2))
    (message,) = sent(daemon)
    room = session(daemon).msg_size - len(message)

    daemon.send(command + octets(LARGE // 2 + room))
    (message,) = sent(daemon)
    assert len(message) == session(daemon).msg_size
    assert critical == []

    daemon.send(command + octets(LARGE // 2 + room + 1))
    assert sent(daemon) == []
    assert critical == ['update.pack.error reason=attributes_too_large']
