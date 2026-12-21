"""What a reload does to the routes of a watchdog, and what it leaves alone.

A configured route may name a watchdog, and start withdrawn. A reload reads it again: it changes
what the peer holds when the configuration changed, and not because the watchdog did meanwhile.
"""

from __future__ import annotations

import pytest

from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.configuration.configuration import Configuration
from exabgp.rib import RIB

PREFIX = '10.0.0.0/24'
PLAIN = f'route {PREFIX} next-hop 192.0.2.1'
DOG = f'{PLAIN} watchdog dog'
HELD = f'{DOG} withdraw'
CAT = f'{PLAIN} watchdog cat'
OTHER = 'route 10.0.9.0/24 next-hop 192.0.2.1'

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
    """A neighbor with one configured route. Each step returns the prefixes the peer then holds."""

    def __init__(self, static: str) -> None:
        self.peer: set[str] = set()
        self.configuration = Configuration([NEIGHBOR % static], text=True)
        self._read()
        self.send()

    def _read(self) -> None:
        assert self.configuration.reload(), str(self.configuration.error)
        (self.neighbor,) = self.configuration.neighbors.values()
        self.rib = self.neighbor.rib.outgoing

    def send(self) -> set[str]:
        for update in self.rib.updates(False):
            assert not isinstance(update, RouteRefresh)
            self.peer.difference_update(str(nlri) for nlri in update.withdraws)
            self.peer.update(str(routed.nlri) for routed in update.announces)
        return set(self.peer)

    def reload(self, static: str) -> set[str]:
        self.configuration._configurations = [NEIGHBOR % static]
        self._read()
        assert self.neighbor.previous is not None
        self.rib.replace_reload(self.neighbor.previous.routes, self.neighbor.routes)
        return self.send()

    def give(self, route: str) -> set[str]:
        assert self.configuration.partial('static', route, 'announce')
        for parsed in self.configuration.pop_routes():
            assert self.configuration.announce_route(list(self.configuration.neighbors), parsed, 'helper')
        return self.send()

    def dies(self) -> set[str]:
        self.rib.withdraw_owner('helper', self.neighbor.routes)
        return self.send()

    def announce(self, watchdog: str = 'dog') -> set[str]:
        self.rib.announce_watchdog(watchdog)
        return self.send()

    def withdraw(self, watchdog: str = 'dog') -> set[str]:
        self.rib.withdraw_watchdog(watchdog)
        return self.send()


@pytest.mark.parametrize('static', [HELD, DOG])
def test_an_unchanged_reload_leaves_what_the_watchdog_did(static: str) -> None:
    session = Session(static)
    assert session.announce() == {PREFIX}
    assert session.reload(static) == {PREFIX}
    assert session.withdraw() == set()
    assert session.announce() == {PREFIX}


@pytest.mark.parametrize('before', [PLAIN, DOG, CAT])
def test_a_route_now_to_start_withdrawn_is_withdrawn(before: str) -> None:
    session = Session(before)
    assert session.peer == {PREFIX}
    assert session.reload(HELD) == set()
    assert session.announce('cat') == set()
    assert session.announce() == {PREFIX}


@pytest.mark.parametrize('after', [PLAIN, DOG, CAT])
def test_a_route_no_longer_to_start_withdrawn_is_announced(after: str) -> None:
    session = Session(HELD)
    assert session.peer == set()
    assert session.reload(after) == {PREFIX}


@pytest.mark.parametrize('after', [PLAIN, CAT])
def test_the_watchdog_a_route_no_longer_names_has_no_say_in_it(after: str) -> None:
    session = Session(DOG)
    assert session.reload(after) == {PREFIX}
    assert session.withdraw() == {PREFIX}


@pytest.mark.parametrize('given', [PLAIN, CAT, DOG])
def test_a_helper_does_not_take_a_configured_route_off_its_watchdog(given: str) -> None:
    session = Session(HELD)
    assert session.give(given) == {PREFIX}
    assert session.dies() == set()
    assert session.announce() == {PREFIX}


def test_a_helper_which_holds_a_configured_prefix_withdrawn_takes_nothing_either() -> None:
    session = Session(HELD)
    assert session.give(f'{CAT} withdraw') == set()
    assert session.dies() == set()
    assert session.announce() == {PREFIX}


def test_a_reload_does_not_withdraw_the_route_of_a_helper() -> None:
    session = Session(PLAIN)
    assert session.give(f'{PLAIN} med 7') == {PREFIX}
    assert session.reload(HELD) == {PREFIX}
    assert session.dies() == set()
    assert session.announce() == {PREFIX}


def test_an_unchanged_reload_leaves_what_a_helper_gave_a_watchdog() -> None:
    session = Session(PLAIN)
    assert session.give(f'{DOG} med 7 withdraw') == {PREFIX}
    assert session.reload(PLAIN) == {PREFIX}
    assert session.rib.owned_indexes('helper')


@pytest.mark.parametrize('after', [HELD, OTHER], ids=['withdrawn', 'removed'])
def test_without_adj_rib_out_what_the_watchdog_announced_is_withdrawn(after: str) -> None:
    """Nothing says then what was sent: `withdraw` in the configuration does not say it was not."""
    before = CAT if after == HELD else HELD
    session = Session(f'{before}; }} adj-rib-out false; static {{ {OTHER}')
    session.announce()
    assert PREFIX in session.reload(before + f'; }} adj-rib-out false; static {{ {OTHER}')
    left = session.reload(f'{after}; }} adj-rib-out false; static {{ {OTHER}')
    assert PREFIX not in left
