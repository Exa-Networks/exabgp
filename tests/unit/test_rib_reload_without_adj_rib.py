"""A reload which changes nothing leaves a session without adj-rib-in or adj-rib-out alone.

Each reload emptied the tables of a neighbor whose switch is off, the session staying up. The
cache was empty already, but the queued routes, the owner of each route, the prefix-limit
count and the End-of-RIB received went with it.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.message.update.collection import UpdateCollection
from exabgp.bgp.neighbor import Neighbor
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.family import AFI, SAFI, FamilyTuple
from exabgp.rib import RIB, prefix_limit
from exabgp.rib.outgoing import OutgoingRIB
from exabgp.rib.route import Route

IPV4: FamilyTuple = (AFI.ipv4, SAFI.unicast)
HELPER = 'helper'

NEIGHBOR = """
neighbor 127.0.0.2 {
    router-id 127.0.0.1;
    local-address 127.0.0.1;
    local-as 65000;
    peer-as 65000;
    adj-rib-in %s;
    adj-rib-out %s;
    capability { route-refresh disable; }
    family { ipv4 unicast prefix-limit 3; }
    static { %s }
}
"""


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


def configured(adj_rib: bool = False, static: str = '') -> str:
    switch = 'true' if adj_rib else 'false'
    return NEIGHBOR % (switch, switch, static)


def loaded(text: str) -> Configuration:
    configuration = Configuration([text], text=True)
    assert configuration.reload(), str(configuration.error)
    return configuration


def reloaded(configuration: Configuration, text: str) -> None:
    """Reload with this text, and give the RIB the change of static routes as the peer does."""
    configuration._configurations = [text]
    assert configuration.reload(), str(configuration.error)
    neighbor = neighbor_of(configuration)
    assert neighbor.previous is not None
    neighbor.rib.outgoing.replace_reload(neighbor.previous.routes, neighbor.routes)


def neighbor_of(configuration: Configuration) -> Neighbor:
    (neighbor,) = configuration.neighbors.values()
    return neighbor


def announce(configuration: Configuration, count: int) -> None:
    for number in range(count):
        for route in parsed(configuration, number):
            assert configuration.announce_route(list(configuration.neighbors), route, HELPER)


def parsed(configuration: Configuration, number: int) -> list[Route]:
    assert configuration.partial('static', f'route 10.0.{number}.0/24 next-hop 192.0.2.1', 'announce')
    return configuration.pop_routes()


def sent(updates: Iterator[UpdateCollection | RouteRefresh]) -> tuple[list[str], list[str]]:
    """The prefixes announced, then those withdrawn, in the order they are sent."""
    announced: list[str] = []
    withdrawn: list[str] = []
    for update in updates:
        assert isinstance(update, UpdateCollection)
        announced.extend(str(routed.nlri) for routed in update.announces)
        withdrawn.extend(str(nlri) for nlri in update.withdraws)
    return announced, withdrawn


def flushed(rib: OutgoingRIB) -> tuple[list[str], list[str]]:
    return sent(rib.updates(False))


def test_the_batch_being_sent_is_sent_whole() -> None:
    configuration = loaded(configured())
    rib = neighbor_of(configuration).rib.outgoing
    announce(configuration, 5)
    batch = rib.updates(False)
    first = next(batch)
    assert isinstance(first, UpdateCollection)

    reloaded(configuration, configured())
    assert neighbor_of(configuration).rib.outgoing is rib
    announced = [str(routed.nlri) for routed in first.announces] + sent(batch)[0] + flushed(rib)[0]
    assert sorted(announced) == [f'10.0.{number}.0/24' for number in range(5)]


def test_the_routes_of_a_helper_still_go_with_it() -> None:
    configuration = loaded(configured())
    rib = neighbor_of(configuration).rib.outgoing
    announce(configuration, 1)
    assert flushed(rib) == (['10.0.0.0/24'], [])
    reloaded(configuration, configured())
    flushed(rib)
    assert rib.withdraw_owner(HELPER, []) == 1
    assert flushed(rib) == ([], ['10.0.0.0/24'])


def test_the_prefixes_of_the_peer_are_still_counted() -> None:
    configuration = loaded(configured())
    routes = [parsed(configuration, number)[0].nlri for number in range(4)]
    for nlri in routes[:3]:
        prefix_limit.admit(neighbor_of(configuration), nlri)
    reloaded(configuration, configured())
    with pytest.raises(Notify):
        prefix_limit.admit(neighbor_of(configuration), routes[3])


def test_the_end_of_rib_of_the_peer_is_remembered() -> None:
    configuration = loaded(configured())
    neighbor_of(configuration).rib.incoming.record_end_of_rib(IPV4)
    reloaded(configuration, configured())
    assert neighbor_of(configuration).rib.incoming.has_end_of_rib(IPV4)


def test_a_configured_route_is_sent_as_before() -> None:
    """Without an adj-rib-out a reload sends the configured routes again, once, as 5.x does."""
    static = 'route 10.1.0.0/24 next-hop 192.0.2.1; route 10.1.1.0/24 next-hop 192.0.2.1;'
    configuration = loaded(configured(static=static))
    rib = neighbor_of(configuration).rib.outgoing
    assert flushed(rib) == (['10.1.0.0/24', '10.1.1.0/24'], [])
    reloaded(configuration, configured(static=static))
    assert flushed(rib) == (['10.1.0.0/24', '10.1.1.0/24'], [])
    reloaded(configuration, configured(static='route 10.1.0.0/24 next-hop 192.0.2.1;'))
    assert flushed(rib) == (['10.1.0.0/24'], ['10.1.1.0/24'])


def test_a_configured_route_changed_before_it_was_sent() -> None:
    """The peer is left with the new version, as it is with an adj-rib-out."""
    configuration = loaded(configured(static='route 10.1.0.0/24 next-hop 192.0.2.1 med 1;'))
    rib = neighbor_of(configuration).rib.outgoing
    reloaded(configuration, configured(static='route 10.1.0.0/24 next-hop 192.0.2.1 med 2;'))
    updates = [update for update in rib.updates(False) if isinstance(update, UpdateCollection)]
    assert [str(update.attributes) for update in updates if update.announces][-1] == ' med 2'


@pytest.mark.parametrize('before', [True, False], ids=['turned off', 'turned on'])
def test_a_reload_which_changes_the_switches(before: bool) -> None:
    """Turned off, the tables are emptied. Turned on, what is queued is kept."""
    configuration = loaded(configured(adj_rib=before))
    neighbor = neighbor_of(configuration)
    neighbor.rib.incoming.record_end_of_rib(IPV4)
    announce(configuration, 1)
    reloaded(configuration, configured(adj_rib=not before))
    rib = neighbor_of(configuration).rib
    assert (rib.incoming.cache, rib.outgoing.cache) == (not before, not before)
    assert rib.incoming.has_end_of_rib(IPV4) is not before
    assert flushed(rib.outgoing) == ([] if before else ['10.0.0.0/24'], [])
