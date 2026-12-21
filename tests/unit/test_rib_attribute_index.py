"""A route whose attributes changed is sent again, however little its text shows of the change.

The outgoing RIB skips a route it already sent with the same AttributeCollection.index(), and
sends the routes sharing one in the same UPDATE. The index is made of the text of each
attribute, so two values with one text were taken for the same: the change was never sent, or
two routes left with the attributes of only one of them.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.bgp.message.direction import Direction
from exabgp.bgp.message.open.asn import ASN
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.attribute.community.extended.communities import (
    ExtendedCommunities,
    ExtendedCommunitiesIPv6,
)
from tests.api_daemon import FIRST, Daemon

ROUTE = 'peer * announce route 10.0.0.0/24 next-hop 1.2.3.4'
OTHER_ROUTE = 'peer * announce route 10.0.1.0/24 next-hop 1.2.3.4'

# the attributes on the wire of an EBGP session with four-octet AS: 65000 is our own AS
OUR_AS_PATH = bytes.fromhex('400206 0201 0000fde8')
EMPTY_AS_PATH = bytes.fromhex('400200')


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.send('session ping')
    yield created
    created.close()


def sent(daemon: Daemon) -> list[bytes]:
    """The UPDATE messages now due to the first neighbor, as Protocol.new_update makes them."""
    neighbor = daemon.neighbor(FIRST)
    negotiated = Negotiated.make_negotiated(neighbor, Direction.OUT)
    negotiated.local_as, negotiated.peer_as, negotiated.asn4 = ASN(65000), ASN(65001), True
    negotiated.families = neighbor.families()
    updates = neighbor.rib.outgoing.updates(True, negotiated=negotiated)
    return [message for update in updates for message in update.messages(negotiated)]


# ==================================================================== an empty as-path


def test_a_route_changed_to_an_empty_as_path_is_sent(daemon: Daemon) -> None:
    daemon.send(ROUTE)
    (before,) = sent(daemon)
    assert OUR_AS_PATH in before

    daemon.send(f'{ROUTE} as-path [ ]')
    (after,) = sent(daemon)
    assert EMPTY_AS_PATH in after


def test_an_empty_as_path_does_not_share_the_update_of_a_route_without_one(daemon: Daemon) -> None:
    daemon.send(ROUTE)
    daemon.send(f'{OTHER_ROUTE} as-path [ ]')
    messages = sent(daemon)
    assert [OUR_AS_PATH in message for message in messages] == [True, False]
    assert [EMPTY_AS_PATH in message for message in messages] == [False, True]


def test_the_same_empty_as_path_is_not_sent_again(daemon: Daemon) -> None:
    daemon.send(f'{ROUTE} as-path [ ]')
    assert len(sent(daemon)) == 1
    daemon.send(f'{ROUTE} as-path [ ]')
    assert sent(daemon) == []


def test_an_empty_as_path_is_still_not_shown(daemon: Daemon) -> None:
    daemon.send(f'{ROUTE} as-path [ ]')
    (route,) = daemon.neighbor(FIRST).rib.outgoing.cached_routes(None)
    assert 'as-path' not in str(route)


# ========================================= extended communities whose text is a summary

TRANSITIVE_TARGET = '0002000100000001'
NON_TRANSITIVE_TARGET = '4002000100000001'
RATE_ZERO = '8006000000000000'
RATE_HALF = '800600003f000000'
RATE_ZERO_OF_AS_1 = '8006000100000000'


@pytest.mark.parametrize(
    'before, after',
    [(TRANSITIVE_TARGET, NON_TRANSITIVE_TARGET), (RATE_ZERO, RATE_HALF), (RATE_ZERO, RATE_ZERO_OF_AS_1)],
)
def test_a_changed_extended_community_is_sent(daemon: Daemon, before: str, after: str) -> None:
    for community in (before, after):
        daemon.send(f'{ROUTE} extended-community [ 0x{community} ]')
        (message,) = sent(daemon)
        assert bytes.fromhex(community) in message


def index(attribute: ExtendedCommunities | ExtendedCommunitiesIPv6) -> bytes:
    collection = AttributeCollection()
    collection.add(attribute)
    return collection.index()


def test_the_order_of_extended_communities_is_not_a_change() -> None:
    first, second = bytes.fromhex(TRANSITIVE_TARGET), bytes.fromhex(RATE_ZERO)
    assert index(ExtendedCommunities(first + second)) == index(ExtendedCommunities(second + first))
    assert index(ExtendedCommunities(first + second)) != index(ExtendedCommunities(first))


def test_ipv6_extended_communities_of_different_octets_are_different() -> None:
    # an IPv6 Route Target (RFC 5701 2), transitive or not
    value = bytes.fromhex('20010db8000000000000000000000001') + bytes(2)
    one, two = ExtendedCommunitiesIPv6(b'\x00\x02' + value), ExtendedCommunitiesIPv6(b'\x40\x02' + value)
    assert index(one) != index(two)
