"""The extended communities a group shares are added to those of each route, and to no other.

`group attributes <shared> ; announce <route> ; ...` gives every route the shared attributes.
Extended communities are the one attribute merged rather than kept once, and the merge changed
the shared attribute itself: a route's own Route Targets were given to every other route of the
group, so a VPN route was imported where it should not be. The merge also asserted that neither
side was written as `attribute [ 0x10 ... ]`, which an operator may do, and the group failed.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.bgp.message.update.attribute import Attribute
from tests.api_daemon import FIRST, Daemon

SHARED = 'extended-community [ target:1:1 ]'
SHARED_OCTETS = 'attribute [ 0x10 0xc0 0x0002000100000001 ]'


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.send('session ping')
    yield created
    created.close()


def announced(daemon: Daemon) -> dict[str, str]:
    """The extended communities of each route in the outgoing RIB, by prefix."""
    routes = daemon.neighbor(FIRST).rib.outgoing.cached_routes(None)
    return {str(route.nlri): str(route.attributes[Attribute.CODE.EXTENDED_COMMUNITY]) for route in routes}


@pytest.mark.parametrize('shared', [SHARED, SHARED_OCTETS])
def test_a_route_of_a_group_does_not_get_the_communities_of_another(daemon: Daemon, shared: str) -> None:
    lines = daemon.send(
        f'peer * group attributes next-hop 1.2.3.4 {shared} ; '
        'announce route 10.0.0.0/24 extended-community [ target:2:2 ] ; '
        'announce route 10.0.2.0/24 extended-community [ target:3:3 ]'
    )
    assert lines[-1] == 'done', lines
    assert announced(daemon) == {
        '10.0.0.0/24': '[ target:1:1 target:2:2 ]',
        '10.0.2.0/24': '[ target:1:1 target:3:3 ]',
    }


def test_a_route_of_a_group_with_none_of_its_own_has_the_shared_ones(daemon: Daemon) -> None:
    daemon.send(
        f'peer * group attributes next-hop 1.2.3.4 {SHARED} ; '
        'announce route 10.0.0.0/24 extended-community [ target:2:2 ] ; '
        'announce route 10.0.1.0/24'
    )
    assert announced(daemon)['10.0.1.0/24'] == 'target:1:1'


def test_a_route_may_give_its_communities_as_octets(daemon: Daemon) -> None:
    lines = daemon.send(
        f'peer * group attributes next-hop 1.2.3.4 {SHARED} ; '
        'announce route 10.0.0.0/24 attribute [ 0x10 0xc0 0x0002000200000002 ]'
    )
    assert lines[-1] == 'done', lines
    assert announced(daemon) == {'10.0.0.0/24': '[ target:1:1 target:2:2 ]'}


def test_octets_which_are_not_communities_can_not_be_merged(daemon: Daemon) -> None:
    """Seven octets hold no community: the helper is told, neither attribute is dropped in silence."""
    lines = daemon.send(
        f'peer * group attributes next-hop 1.2.3.4 {SHARED} ; '
        'announce route 10.0.0.0/24 attribute [ 0x10 0xc0 0x00020001000000 ]'
    )
    assert lines[-1] == 'error', lines
    assert 'is not extended communities' in lines[0]
    assert announced(daemon) == {}
