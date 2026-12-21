"""A watchdog announces the newest version of a route it was given, never one it replaced.

A watchdog keeps the routes it announced and those it holds withdrawn apart. A route given
again stayed on the other side in its older version, and the next `announce watchdog` or
`withdraw watchdog` brought that one back.
"""

from __future__ import annotations

import pytest

from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.neighbor import Neighbor
from exabgp.configuration.configuration import Configuration
from exabgp.rib import RIB

HELPER = 'helper'
DOG = 'dog'
PREFIX = '10.0.0.0/24'
ROUTE = f'route {PREFIX} next-hop 192.0.2.1 watchdog {DOG}'

NEIGHBOR = """
neighbor 127.0.0.2 {
    router-id 127.0.0.1;
    local-address 127.0.0.1;
    local-as 65000;
    peer-as 65000;
    family { ipv4 unicast; }
    static { %s }
}
"""


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


class Session:
    """A neighbor, and what its peer holds once the updates of each step are sent."""

    def __init__(self, static: str = '') -> None:
        self.configuration = Configuration([NEIGHBOR % static], text=True)
        assert self.configuration.reload(), str(self.configuration.error)
        self.rib = self.neighbor().rib.outgoing
        self.peer: dict[str, str] = {}
        self.send()

    def neighbor(self) -> Neighbor:
        (neighbor,) = self.configuration.neighbors.values()
        return neighbor

    def send(self) -> dict[str, str]:
        for update in self.rib.updates(False):
            assert not isinstance(update, RouteRefresh)
            for nlri in update.withdraws:
                self.peer.pop(str(nlri), None)
            for routed in update.announces:
                self.peer[str(routed.nlri)] = str(update.attributes).strip()
        return self.peer

    def command(self, route: str) -> dict[str, str]:
        assert self.configuration.partial('static', route, 'announce')
        for parsed in self.configuration.pop_routes():
            assert self.configuration.announce_route(list(self.configuration.neighbors), parsed, HELPER)
        return self.send()

    def reload(self, static: str) -> dict[str, str]:
        self.configuration._configurations = [NEIGHBOR % static]
        assert self.configuration.reload(), str(self.configuration.error)
        neighbor = self.neighbor()
        assert neighbor.previous is not None
        self.rib.replace_reload(neighbor.previous.routes, neighbor.routes)
        return self.send()

    def announce(self) -> dict[str, str]:
        self.rib.announce_watchdog(DOG)
        return self.send()

    def withdraw(self) -> dict[str, str]:
        self.rib.withdraw_watchdog(DOG)
        return self.send()


def test_a_command_giving_a_withdrawn_route_again() -> None:
    session = Session()
    session.command(f'{ROUTE} med 1')
    assert session.withdraw() == {}
    assert session.command(f'{ROUTE} med 2') == {PREFIX: 'med 2'}
    assert session.announce() == {PREFIX: 'med 2'}


def test_a_reload_giving_a_withdrawn_route_again() -> None:
    session = Session(f'{ROUTE} med 1;')
    assert session.withdraw() == {}
    # 5.x announces it again, the statement having no `withdraw`
    assert session.reload(f'{ROUTE} med 2;') == {PREFIX: 'med 2'}
    assert session.announce() == {PREFIX: 'med 2'}


def test_a_reload_giving_an_announced_route_to_hold() -> None:
    session = Session(f'{ROUTE} med 1 withdraw;')
    assert session.announce() == {PREFIX: 'med 1'}
    session.reload(f'{ROUTE} med 2 withdraw;')
    assert session.withdraw() == {}
    assert session.announce() == {PREFIX: 'med 2'}


def test_a_reload_which_changes_nothing_leaves_an_announced_route_alone() -> None:
    """`withdraw` is how the route starts: the watchdog has announced it since, as in 5.x."""
    static = f'{ROUTE} med 1 withdraw;'
    session = Session(static)
    assert session.announce() == {PREFIX: 'med 1'}
    for _ in range(2):
        assert session.reload(static) == {PREFIX: 'med 1'}
    assert session.withdraw() == {}
    assert session.reload(static) == {}
    assert session.announce() == {PREFIX: 'med 1'}
