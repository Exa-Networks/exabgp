"""Whatever happens to an outgoing RIB, the peer holds what the operator asked for.

Random sequences of announcements, withdrawals, route refreshes, reloads, lost sessions and
helpers which exit, some of them while a batch is being sent. The peer of tests/rib_model.py
decodes the updates, and each check compares what it holds with a plain dictionary of the
routes asked for.
"""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import Any

import pytest

from exabgp.bgp.message.open.capability.role import RoleValue
from exabgp.bgp.message.update.attribute.otc import OTC
from exabgp.rib.outgoing import OutgoingRIB
from exabgp.rib.route import Route
from tests.rib_model import IPV4, IPV6, Key, Link, ModelPeer, Operation, make_route, play, value_of

SEQUENCES = 200

KINDS = (
    ['announce'] * 9
    + ['withdraw'] * 3
    + ['withdraw_nlri']
    + ['resend'] * 2
    + ['step'] * 6
    + ['check'] * 2
    + ['dead', 'reload', 'reload', 'reload_down', 'drop', 'withdraw_all']
)

# are there several paths to a prefix, may a route carry an OTC, our role, is ADD-PATH
# negotiated, and the limit of paths sent for a prefix
MODES: dict[str, tuple[bool, bool, RoleValue | None, bool, int]] = {
    'plain': (False, False, None, True, 0),
    'not negotiated': (True, False, None, True, 0),
    'addpath': (True, False, RoleValue.NO_ROLE, True, 0),
    'limit 1': (True, False, RoleValue.NO_ROLE, True, 1),
    'limit 2': (True, False, RoleValue.NO_ROLE, True, 2),
    'no addpath': (True, False, RoleValue.NO_ROLE, False, 0),
    'customer': (True, True, RoleValue.CUSTOMER, True, 0),
    'customer, limit 1': (True, True, RoleValue.CUSTOMER, True, 1),
    'customer, no addpath': (True, True, RoleValue.CUSTOMER, False, 0),
}


def negotiated(role: RoleValue, addpath: bool) -> Any:
    """What the RIB reads of a session."""
    return SimpleNamespace(
        role=role,
        peer_role=RoleValue.NO_ROLE,
        local_as=1,
        peer_as=2,
        peer_address='peer',
        filters_by_route_target=False,
        addpath=SimpleNamespace(send=lambda afi, safi: addpath),
        neighbor=SimpleNamespace(session=SimpleNamespace(peer_address='peer')),
    )


def draw_route(rng: random.Random) -> tuple[int, int, int, int, bool]:
    """prefix, med, next hop, path identifier, and whether it carries an OTC"""
    return rng.choice([0, 0, 0, 1, 2]), rng.randrange(3), rng.randrange(2), rng.randint(1, 3), rng.random() < 0.5


def draw(rng: random.Random) -> list[Operation]:
    operations: list[Operation] = []
    for _ in range(rng.randint(4, 40)):
        kind = rng.choice(KINDS)
        if kind == 'announce':
            operations.append((kind, draw_route(rng), rng.choice(['', 'first', 'second']), rng.random() < 0.2))
        elif kind in ('withdraw', 'withdraw_nlri'):
            operations.append((kind, draw_route(rng)))
        elif kind == 'resend':
            operations.append((kind, rng.random() < 0.5, rng.choice([None, IPV4, IPV6])))
        elif kind == 'step':
            operations.append((kind, rng.randint(1, 4)))
        elif kind == 'dead':
            operations.append((kind, rng.choice(['first', 'second'])))
        elif kind.startswith('reload'):
            routes = [draw_route(rng) for _ in range(rng.randrange(5))]
            operations.append((kind, [(*route[:4], False) for route in routes]))
        else:
            operations.append((kind,))
    return operations


class Operator:
    """Applies each operation to the RIB, and to `desired`, what the peer is to hold after it."""

    def __init__(self, mode: str, grouped: bool) -> None:
        self.paths, self.otc, role, self.addpath, self.limit = MODES[mode]
        self.negotiated = None if role is None else negotiated(role, self.addpath)
        limits = {IPV4: self.limit, IPV6: self.limit} if self.limit else None
        self.rib = OutgoingRIB(cache=True, families={IPV4, IPV6})
        self.link = Link(self.rib, ModelPeer(self.addpath), grouped, limits, self.negotiated)
        self.desired: dict[bytes, Route] = {}
        self.owner: dict[bytes, str] = {}
        self.configured: list[Route] = []

    def route(self, drawn: tuple[int, int, int, int, bool]) -> Route:
        prefix, med, nexthop, path, otc = drawn
        route = make_route(prefix, med, nexthop, path if self.paths else None)
        if self.otc and otc:
            route.attributes.add(OTC.make_otc(65009))
        return route

    def forget(self, index: bytes) -> None:
        self.desired.pop(index, None)
        self.owner.pop(index, None)

    def announce(self, drawn: Any, owner: str, force: bool) -> None:
        route = self.route(drawn)
        self.rib.add_to_rib(route, force, owner=owner)
        self.desired[route.index()] = route
        self.owner[route.index()] = owner

    def withdraw(self, drawn: Any) -> None:
        route = self.route(drawn)
        self.rib.del_from_rib(route)
        self.forget(route.index())

    def withdraw_nlri(self, drawn: Any) -> None:
        route = self.route(drawn)
        self.rib.del_nlri_from_rib(route.nlri)
        self.forget(route.index())

    def withdraw_all(self) -> None:
        self.rib.withdraw()
        self.desired.clear()
        self.owner.clear()

    def resend(self, enhanced: bool, family: Any) -> None:
        self.rib.resend(enhanced, family)

    def step(self, count: int) -> None:
        self.link.step(count)

    def dead(self, helper: str) -> None:
        self.rib.withdraw_owner(helper, list(self.configured))
        configured = {route.index(): route for route in self.configured}
        for index in [index for index, owner in self.owner.items() if owner == helper]:
            self.forget(index)
            if index in configured:
                self.desired[index] = configured[index]
                self.owner[index] = ''

    def reload(self, drawn: list[Any], down: bool = False) -> None:
        routes = {route.index(): route for route in map(self.route, drawn)}
        previous, self.configured = self.configured, list(routes.values())
        for route in self.configured:
            self.rib.add_to_rib_watchdog(route)  # grammar/install.py
        self.rib.replace_reload(previous, self.configured)
        if down:
            self.drop()
        for route in previous:
            if route.index() not in routes:
                self.forget(route.index())
        for index, route in routes.items():
            self.desired[index] = route
            self.owner[index] = ''

    def reload_down(self, drawn: list[Any]) -> None:
        """A reload staged while the session was up, applied when it ends (Peer._prepare_next_session)."""
        self.reload(drawn, down=True)

    def drop(self) -> None:
        self.rib.session_reset()
        self.link.cut(ModelPeer(self.addpath))
        self.rib.replace_restart([], self.configured)

    def check(self) -> None:
        self.link.drain()
        allowed = [
            route
            for route in self.desired.values()
            if self.negotiated is None or route.attributes.otc_allowed(self.negotiated, route.nlri.family().afi_safi())
        ]
        table = self.link.peer.table
        if self.addpath and not self.limit:
            wanted = {(route.nlri.family().afi_safi(), route.nlri.index()): value_of(route) for route in allowed}
            assert table == wanted, 'the peer does not hold the routes asked for'
            return
        self.check_selected(allowed, table)

    def check_selected(self, allowed: list[Route], table: dict[Key, Any]) -> None:
        """Not every path is sent: as many as can be, each of them one asked for."""
        prefixes: dict[Key, list[Route]] = {}
        for route in allowed:
            prefixes.setdefault((route.nlri.family().afi_safi(), route.nlri.prefix_index()), []).append(route)
        held = 0
        for key, routes in prefixes.items():
            if self.addpath:
                sent = [route for route in routes if (key[0], route.nlri.index()) in table]
                assert all(table[(key[0], route.nlri.index())] == value_of(route) for route in sent), 'an older path'
                assert len(sent) == min(self.limit, len(routes)), 'the limit is not used, or is passed'
                held += len(sent)
            else:
                assert key in table, 'a prefix is missing'
                assert table[key] in [value_of(route) for route in routes], 'a route nobody asks for'
                held += 1
        assert held == len(table), 'the peer holds a route which was withdrawn'


@pytest.mark.parametrize('grouped', [True, False], ids=['grouped', 'not grouped'])
@pytest.mark.parametrize('mode', MODES)
def test_the_peer_holds_what_was_asked(mode: str, grouped: bool) -> None:
    def run(operations: list[Operation]) -> None:
        operator = Operator(mode, grouped)
        for kind, *arguments in operations:
            getattr(operator, kind)(*arguments)
        operator.check()
        cached = {route.index(): value_of(route) for route in operator.rib.cached_routes()}
        assert cached == {index: value_of(route) for index, route in operator.desired.items()}, 'the adj-rib-out'

    play(SEQUENCES, draw, run)
