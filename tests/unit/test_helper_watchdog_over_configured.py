"""A helper's route does not cost a watchdog the configured route it replaced.

A watchdog had one place per prefix, shared by the configuration and the helpers. A helper
giving the prefix of a configured route took its place, and the death of the helper left the
place empty: a configured route which was to wait for its watchdog was announced, or one the
watchdog could no longer announce or withdraw.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.configuration.configuration import Configuration
from exabgp.rib import RIB

HELPER = 'helper'
DOG = 'dog'
PREFIX = '10.0.0.0/24'
PLAIN = f'route {PREFIX} next-hop 192.0.2.1 med 7'
GIVEN = f'{PLAIN} watchdog {DOG}'
CONFIGURED = f'route {PREFIX} next-hop 192.0.2.1 med 1 watchdog {DOG}'
OURS = {PREFIX: 'med 1'}
THEIRS = {PREFIX: 'med 7'}

NEIGHBOR = """
neighbor 127.0.0.2 {
    router-id 127.0.0.1;
    local-address 127.0.0.1;
    local-as 65000;
    peer-as 65000;
    family { ipv4 unicast; }
    static { %s; }
}
"""


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


class Session:
    """A neighbor with one configured route. Each step returns what the peer then holds."""

    def __init__(self, static: str) -> None:
        self.static = static
        self.configuration = Configuration([NEIGHBOR % static], text=True)
        assert self.configuration.reload(), str(self.configuration.error)
        (self.neighbor,) = self.configuration.neighbors.values()
        self.rib = self.neighbor.rib.outgoing
        self.peer: dict[str, str] = {}
        self.updates = 0
        self.send()

    def send(self) -> dict[str, str]:
        for update in self.rib.updates(False):
            assert not isinstance(update, RouteRefresh)
            self.updates += 1
            for nlri in update.withdraws:
                self.peer.pop(str(nlri), None)
            for routed in update.announces:
                self.peer[str(routed.nlri)] = str(update.attributes).strip()
        return dict(self.peer)

    def give(self, route: str, helper: str = HELPER) -> dict[str, str]:
        assert self.configuration.partial('static', route, 'announce')
        for parsed in self.configuration.pop_routes():
            assert self.configuration.announce_route(list(self.configuration.neighbors), parsed, helper)
        return self.send()

    def dies(self, helper: str = HELPER) -> dict[str, str]:
        """What Reactor._withdraw_helper_routes does for a helper which exited."""
        self.rib.withdraw_owner(helper, self.neighbor.routes)
        return self.send()

    def reload(self) -> dict[str, str]:
        assert self.configuration.reload(), str(self.configuration.error)
        (self.neighbor,) = self.configuration.neighbors.values()
        assert self.neighbor.previous is not None
        self.rib.replace_reload(self.neighbor.previous.routes, self.neighbor.routes)
        return self.send()

    def announce(self) -> dict[str, str]:
        self.rib.announce_watchdog(DOG)
        return self.send()

    def withdraw(self) -> dict[str, str]:
        self.rib.withdraw_watchdog(DOG)
        return self.send()


@pytest.mark.parametrize('given', [PLAIN, GIVEN, f'{GIVEN} withdraw'], ids=['plain', 'watchdog', 'withdraw'])
def test_a_configured_route_waiting_for_its_watchdog_still_waits(given: str) -> None:
    session = Session(f'{CONFIGURED} withdraw')
    assert session.peer == {}
    assert session.give(given) == ({} if given.endswith('withdraw') else THEIRS)
    assert session.dies() == {}
    assert session.announce() == OURS
    assert session.withdraw() == {}


@pytest.mark.parametrize('given', [PLAIN, GIVEN, f'{GIVEN} withdraw'], ids=['plain', 'watchdog', 'withdraw'])
def test_an_announced_configured_route_is_still_its_watchdogs(given: str) -> None:
    session = Session(CONFIGURED)
    session.give(given)
    assert session.dies() == OURS
    assert session.withdraw() == {}
    assert session.announce() == OURS


@pytest.mark.parametrize(
    ('command', 'left'),
    [(Session.announce, OURS), (Session.withdraw, {})],
    ids=['announce', 'withdraw'],
)
@pytest.mark.parametrize('starts', ['', ' withdraw'], ids=['announced', 'withdrawn'])
def test_a_watchdog_command_is_for_the_configured_route_too(
    command: Callable[[Session], dict[str, str]], left: dict[str, str], starts: str
) -> None:
    """The route the helper is in front of follows the watchdog, which the peer sees once it is gone."""
    session = Session(f'{CONFIGURED}{starts}')
    session.give(GIVEN)
    assert command(session) == ({} if command is Session.withdraw else THEIRS)
    assert session.dies() == left


def test_only_the_route_in_front_is_sent() -> None:
    session = Session(f'{CONFIGURED} withdraw')
    session.give(f'{GIVEN} withdraw')
    before = session.updates
    assert session.announce() == THEIRS
    assert session.updates == before + 1


def test_a_reload_gives_the_watchdog_its_configured_route_last() -> None:
    """As in 5.x: the route of the helper is left alone, until the watchdog is announced."""
    session = Session(f'{CONFIGURED} withdraw')
    session.give(GIVEN)
    assert session.reload() == THEIRS
    assert session.announce() == OURS
    assert session.dies() == OURS


def test_a_configured_route_waits_after_a_reload_and_the_exit_of_the_helper() -> None:
    session = Session(f'{CONFIGURED} withdraw')
    session.give(GIVEN)
    assert session.reload() == THEIRS
    assert session.dies() == {}
    assert session.announce() == OURS


def test_the_last_helper_to_give_a_route_has_it() -> None:
    session = Session(f'{CONFIGURED} withdraw')
    session.give(GIVEN)
    assert session.give(GIVEN.replace('med 7', 'med 8'), 'other') == {PREFIX: 'med 8'}
    assert session.dies() == {PREFIX: 'med 8'}
    assert session.withdraw() == {}
    assert session.announce() == {PREFIX: 'med 8'}
    assert session.dies('other') == OURS


def test_a_route_held_by_another_helper_is_the_newer_one() -> None:
    newer = GIVEN.replace('med 7', 'med 8')
    session = Session(f'{CONFIGURED} withdraw')
    session.give(GIVEN)
    assert session.give(f'{newer} withdraw', 'other') == THEIRS, 'the peer keeps the route it has'
    assert session.withdraw() == {}
    before = session.updates
    assert session.announce() == {PREFIX: 'med 8'}
    assert session.updates == before + 1, 'the older route is not sent first'
    assert session.dies() == {PREFIX: 'med 8'}
    assert session.dies('other') == OURS


def test_a_configured_route_announced_before_a_reload_is_given_back() -> None:
    """The reload records it as it starts, withdrawn, but its watchdog has announced it."""
    session = Session(f'{CONFIGURED} withdraw')
    assert session.announce() == OURS
    assert session.reload() == OURS
    assert session.give(PLAIN) == THEIRS
    assert session.dies() == OURS


def test_every_route_a_helper_holds_is_known_as_its_own() -> None:
    session = Session(CONFIGURED)
    (route,) = session.neighbor.routes
    session.give(f'{GIVEN} withdraw')
    assert session.rib.owned_indexes(HELPER) == {route.index()}
    assert session.rib.withdraw_owner(HELPER, session.neighbor.routes) == 1
    assert session.rib.owned_indexes(HELPER) == set()
