"""A reload which is refused leaves the running sessions as they were, RIB included.

A neighbour is given by name the tables RIB._cache kept for it, so making the neighbours of
the new configuration changes the tables of the running ones. It was done before the api
blocks were checked: a reload refused for them had already queued its routes to the peers,
dropped the families it no longer had, and emptied the adj-rib-out it turned off.
"""

from __future__ import annotations

from typing import Any

import pytest

from exabgp.bgp.neighbor import Neighbor
from exabgp.configuration.configuration import Configuration
from exabgp.configuration.grammar import install as grammar_install
from exabgp.rib import RIB

PROCESS = 'process p { run /bin/cat; } '
RUNNING_API = 'api { processes [ p ]; } '
UNDEFINED = 'api { processes [ undefined ]; } '
UNMATCHED = 'api { processes-match [ ^x ]; } '
BOTH = 'api { processes [ p ]; processes-match [ ^p ]; } '
IPV4 = 'ipv4 unicast; '
IPV6 = 'ipv6 unicast; '
ROUTE = 'route 10.0.0.0/24 next-hop 1.1.1.1; '
OTHER = 'route 10.0.1.0/24 next-hop 1.1.1.1; '
ROUTE_V6 = 'route 2001:db8::/32 next-hop 2001:db8::1; '
NO_ADJ_RIB = 'adj-rib-in false; adj-rib-out false; capability { route-refresh disable; } '
MULTI_SESSION = 'capability { multi-session enable; } '


@pytest.fixture(autouse=True)
def isolated_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


def _neighbor(last: int, options: str = '', families: str = IPV4, routes: str = ROUTE) -> str:
    return (
        f'neighbor 127.0.0.{last} {{ router-id 10.0.0.1; local-address 127.0.0.1; local-as 1; peer-as 2; '
        f'{options}family {{ {families}}} static {{ {routes}}} }} '
    )


def _running(neighbors: str) -> Configuration:
    """A configuration which was loaded, and whose routes were all sent."""
    configuration = Configuration([PROCESS + neighbors], text=True)
    assert configuration.reload(), str(configuration.error)
    for neighbor in configuration.neighbors.values():
        list(neighbor.rib.outgoing.updates(False))
        assert not neighbor.rib.outgoing.pending()
    return configuration


def _reload(configuration: Configuration, text: str) -> bool:
    configuration._configurations = [text]
    return configuration.reload()


def _tables(neighbor: Neighbor) -> dict[str, Any]:
    incoming, outgoing = neighbor.rib.incoming, neighbor.rib.outgoing
    return {
        'cached': sorted(str(route) for route in outgoing.cached_routes()),
        'queued': sorted(str(route) for route in outgoing.queued_routes()),
        'pending': outgoing.pending(),
        'families': (sorted(incoming.families), sorted(outgoing.families)),
        'cache': (incoming.cache, outgoing.cache),
        'enabled': (incoming.enabled, outgoing.enabled),
        'watchdog': {
            name: {sign: sorted(str(route) for route in routes.values()) for sign, routes in held.items()}
            for name, held in outgoing._watchdog.items()
        },
    }


def _state(configuration: Configuration) -> dict[str, Any]:
    """Everything of the running configuration a reload replaces."""
    return {
        'neighbors': {name: id(neighbor) for name, neighbor in configuration.neighbors.items()},
        'previous': [neighbor.previous for neighbor in configuration.neighbors.values()],
        'tables': {name: _tables(neighbor) for name, neighbor in configuration.neighbors.items()},
        # a neighbour which is not enabled has a placeholder name, and tables nobody is given
        'ribs': {name: id(rib) for name, rib in RIB._cache.items() if rib.enabled},
        'processes': {name: dict(process) for name, process in configuration.processes.items()},
        'text': configuration.serialise(),
    }


# each changes the RIB of the running neighbour when it is made
CHANGES = [
    pytest.param(_neighbor(2, '{api}', IPV4 + IPV6, ROUTE + OTHER), id='a new route'),
    pytest.param(_neighbor(2, '{api}', IPV4, ROUTE), id='a family dropped'),
    pytest.param(_neighbor(2, NO_ADJ_RIB + '{api}', IPV4 + IPV6, ROUTE), id='no adj-rib'),
    pytest.param(
        _neighbor(2, '{api}', IPV4 + IPV6, ROUTE + 'route 10.0.2.0/24 next-hop 1.1.1.1 watchdog w; '),
        id='a watchdog',
    ),
    pytest.param(_neighbor(2, '', IPV4, OTHER) + _neighbor(3, '{api}'), id='refused for another neighbor'),
    pytest.param(_neighbor(3, MULTI_SESSION + '{api}', IPV4 + IPV6), id='a new multi-session neighbor'),
]


@pytest.mark.parametrize('api', [UNDEFINED, UNMATCHED, BOTH])
@pytest.mark.parametrize('changed', CHANGES)
def test_a_reload_refused_for_its_api_changes_nothing(changed: str, api: str) -> None:
    configuration = _running(_neighbor(2, RUNNING_API, IPV4 + IPV6, ROUTE + ROUTE_V6))
    before = _state(configuration)
    assert not _reload(configuration, PROCESS + changed.replace('{api}', api))
    assert _state(configuration) == before


@pytest.mark.parametrize(
    'refused',
    [
        pytest.param(_neighbor(2, '', IPV4, OTHER) + 'neighbor 127.0.0.3 { ', id='a section left open'),
        pytest.param(_neighbor(2, '', IPV4, OTHER) + _neighbor(3, 'unknown 1; '), id='an unknown keyword'),
        pytest.param(_neighbor(2, '', IPV4, OTHER) + _neighbor(2, '', IPV4), id='a duplicate neighbor'),
        pytest.param(_neighbor(2, '', IPV4, OTHER) + _neighbor(3, '', IPV4, ROUTE_V6), id='a route of no family'),
    ],
)
def test_a_reload_refused_while_read_changes_nothing(refused: str) -> None:
    configuration = _running(_neighbor(2, RUNNING_API, IPV4 + IPV6, ROUTE + ROUTE_V6))
    before = _state(configuration)
    assert not _reload(configuration, PROCESS + refused)
    assert _state(configuration) == before


def test_a_failure_making_a_neighbor_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The neighbours made before the one which fails must not have taken their tables."""
    configuration = _running(_neighbor(2, RUNNING_API, IPV4 + IPV6, ROUTE + ROUTE_V6))
    before = _state(configuration)

    def fails(neighbor: Neighbor, family: object) -> Neighbor:
        raise ValueError('can not be split')

    monkeypatch.setattr(grammar_install, 'session_of', fails)
    refused = _neighbor(2, '', IPV4, OTHER) + _neighbor(3, MULTI_SESSION, IPV4 + IPV6)
    assert not _reload(configuration, PROCESS + refused)
    assert 'can not be split' in str(configuration.error)
    assert _state(configuration) == before


def test_a_route_of_a_refused_new_neighbor_is_not_announced_once_corrected() -> None:
    first = _neighbor(2)
    configuration = _running(first)
    assert not _reload(configuration, PROCESS + first + _neighbor(3, UNDEFINED, IPV4, ROUTE + OTHER))
    assert _reload(configuration, PROCESS + first + _neighbor(3, '', IPV4, ROUTE))
    added = next(each for name, each in configuration.neighbors.items() if '127.0.0.3' in name)
    assert [str(route.nlri) for route in added.rib.outgoing.queued_routes()] == ['10.0.0.0/24']


def test_a_reload_which_is_accepted_still_changes_the_tables() -> None:
    """What the tests above compare does move when nothing is refused."""
    configuration = _running(_neighbor(2, RUNNING_API, IPV4 + IPV6, ROUTE + ROUTE_V6))
    (running,) = configuration.neighbors.values()
    assert _reload(configuration, PROCESS + _neighbor(2, RUNNING_API, IPV4, ROUTE + OTHER))
    (reloaded,) = configuration.neighbors.values()
    assert reloaded.rib.outgoing is running.rib.outgoing
    assert [str(route.nlri) for route in reloaded.rib.outgoing.queued_routes()] == ['10.0.1.0/24']
    assert sorted(str(route.nlri) for route in reloaded.rib.outgoing.cached_routes()) == ['10.0.0.0/24', '10.0.1.0/24']
