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
