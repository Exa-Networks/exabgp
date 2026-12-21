"""A watchdog holds every route given to it, for every neighbor.

One attribute collection is shared by the neighbors a command goes to and by the prefixes of
one statement. `watchdog <name>` and `withdraw` were taken out of it by the first one the RIB
read: the others were announced although they start withdrawn, and no watchdog withdrew them.

The two words stay in the collection now, and stay out of all it is turned into.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.attribute import Attribute
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.attribute.internal import Watchdog, Withdrawn
from exabgp.bgp.message.update.attribute.med import MED
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.family import AFI, SAFI
from exabgp.rib import RIB
from exabgp.rib.cache import Cache
from exabgp.rib.route import Route
from tests.api_daemon import CONFIGURATION, FIRST, SECOND, Daemon


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[Daemon]:
    monkeypatch.setattr(RIB, '_cache', {})
    running = Daemon()
    yield running
    running.close()


def configured(monkeypatch: pytest.MonkeyPatch, statement: str) -> Configuration:
    """The two neighbors of the tests, both with this static statement."""
    monkeypatch.setattr(RIB, '_cache', {})
    text = CONFIGURATION.replace('    api {', f'    static {{ {statement} }}\n    api {{')
    configuration = Configuration([text], text=True)
    assert configuration.reload(), str(configuration.error)
    return configuration


def cached(configuration: Configuration) -> list[list[str]]:
    return [
        sorted(str(route.nlri) for route in neighbor.rib.outgoing.cached_routes())
        for neighbor in configuration.neighbors.values()
    ]


# --------------------------------------------------------------- every neighbor, every prefix


def test_a_route_starting_withdrawn_is_announced_to_no_peer(daemon: Daemon) -> None:
    assert daemon.send('peer * announce route 10.0.0.0/24 next-hop 1.2.3.4 watchdog dog withdraw') == ['done']
    assert (daemon.announced(FIRST), daemon.announced(SECOND)) == ([], [])

    daemon.send('peer * announce watchdog dog')
    assert (len(daemon.announced(FIRST)), len(daemon.announced(SECOND))) == (1, 1)


def test_the_watchdog_withdraws_the_route_from_every_peer(daemon: Daemon) -> None:
    daemon.send('peer * announce route 10.0.0.0/24 next-hop 1.2.3.4 watchdog dog')
    assert (len(daemon.announced(FIRST)), len(daemon.announced(SECOND))) == (1, 1)

    daemon.send('peer * withdraw watchdog dog')
    assert (daemon.announced(FIRST), daemon.announced(SECOND)) == ([], [])


@pytest.mark.parametrize(
    'route',
    [
        'attributes next-hop 1.2.3.4 watchdog dog nlri 10.0.0.0/24 10.0.1.0/24',
        'route 10.0.0.0/23 next-hop 1.2.3.4 watchdog dog split /24',
    ],
    ids=['attributes', 'split'],
)
def test_every_prefix_of_a_command_is_the_watchdogs(daemon: Daemon, route: str) -> None:
    daemon.send(f'peer {FIRST} announce {route}')
    assert len(daemon.announced(FIRST)) == 2

    daemon.send('peer * withdraw watchdog dog')
    assert daemon.announced(FIRST) == []


@pytest.mark.parametrize(
    'statement',
    [
        'attributes next-hop 1.2.3.4 watchdog dog withdraw nlri 10.0.0.0/24 10.0.1.0/24;',
        'route 10.0.0.0/23 next-hop 1.2.3.4 watchdog dog withdraw split /24;',
    ],
    ids=['attributes', 'split'],
)
def test_every_prefix_of_a_configured_statement_is_the_watchdogs(
    monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    configuration = configured(monkeypatch, statement)
    assert cached(configuration) == [[], []]

    for neighbor in configuration.neighbors.values():
        neighbor.rib.outgoing.announce_watchdog('dog')
    assert cached(configuration) == [['10.0.0.0/24', '10.0.1.0/24']] * 2


def test_a_route_announced_before_the_session_takes_the_reload_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """`withdraw` says how the route starts: read again by the session, it undid the watchdog."""
    configuration = configured(monkeypatch, 'route 10.0.0.0/24 next-hop 1.2.3.4 watchdog dog withdraw;')
    neighbor = next(iter(configuration.neighbors.values()))
    rib = neighbor.rib.outgoing
    rib.announce_watchdog('dog')
    rib.reset()  # the session ended, and what was queued with it

    rib.replace_reload([], neighbor.routes)
    assert [str(route.nlri) for route in rib.queued_routes()] == ['10.0.0.0/24']
    assert not rib._watchdog['dog'].get('-')


# ------------------------------------------------------------------- the words stay internal


def attributes(words: bool) -> AttributeCollection:
    collection = AttributeCollection()
    collection.add(MED.from_int(7))
    if words:
        collection.add(Watchdog('dog'))
        collection.add(Withdrawn())
    return collection


def test_reading_the_words_leaves_them() -> None:
    collection = attributes(words=True)
    for _ in range(2):
        assert collection.watchdog().name == 'dog'
        assert collection.withdraw()
    assert Attribute.CODE.INTERNAL_WATCHDOG in collection
    assert not attributes(words=False).watchdog()
    assert not attributes(words=False).withdraw()


def test_the_words_are_in_nothing_the_collection_is_turned_into() -> None:
    given, plain = attributes(words=True), attributes(words=False)
    assert str(given) == str(plain) == ' med 7'
    assert given.json() == plain.json() == '"med": 7'
    assert given.json(include_nexthop=True, generic=True) == plain.json(include_nexthop=True, generic=True)
    assert given.index() == plain.index()
    assert hash(given) == hash(plain)
    assert bytes(given.pack_attribute(Negotiated.UNSET)) == bytes(plain.pack_attribute(Negotiated.UNSET))


def test_the_rib_takes_a_route_with_the_words_for_the_same_route(monkeypatch: pytest.MonkeyPatch) -> None:
    configuration = configured(monkeypatch, 'route 10.0.0.0/24 next-hop 1.2.3.4;')
    (route,) = next(iter(configuration.neighbors.values())).routes
    cache = Cache(True, {(AFI.ipv4, SAFI.unicast)})
    cache.update_cache(Route(route.nlri, attributes(words=False), route.nexthop))
    given = Route(route.nlri, attributes(words=True), route.nexthop)
    assert cache.in_cache(given)
    assert given.extensive() == Route(route.nlri, attributes(words=False), route.nexthop).extensive()
