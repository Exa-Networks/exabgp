"""Whatever a watchdog, a helper and a reload do to a route, the peer holds the one it should.

Random sequences of reloads, watchdog commands, routes a helper gives the same prefixes, and
the exit of the helper. `Expected` says for one prefix which route the peer holds, in the words
of the documentation, and each check compares it with what the updates left the peer with.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from exabgp.bgp.message.update.attribute.internal import Watchdog, Withdrawn
from exabgp.rib.outgoing import OutgoingRIB
from exabgp.rib.route import Route
from tests.rib_model import IPV4, IPV6, Link, ModelPeer, Operation, make_route, play, value_of

SEQUENCES = 1000
HELPER = 'helper'

# each prefix keeps its watchdog, the first has none; the last is configured with `withdraw`
WATCHDOGS = ['', 'first', 'second']
WITHDRAWN = 2

CONFIGURATION = ['reload'] * 3 + ['up'] * 3 + ['down'] * 3 + ['step'] * 3 + ['resend', 'drop', 'check', 'check']
KINDS = {'configuration': CONFIGURATION, 'helper': CONFIGURATION + ['give'] * 4 + ['plain', 'dead', 'dead']}


def watched(prefix: int, med: int, withdraw: bool) -> Route:
    route = make_route(prefix, med)
    if WATCHDOGS[prefix]:
        route.attributes.add(Watchdog(WATCHDOGS[prefix]))
        if withdraw:
            route.attributes.add(Withdrawn())
    return route


class Sides:
    """The routes one announcer gave a watchdog: the one announced, and a newer one it holds."""

    def __init__(self) -> None:
        self.up: Route | None = None
        self.held: Route | None = None

    def __bool__(self) -> bool:
        return self.up is not None or self.held is not None

    def give(self, route: Route, withdraw: bool) -> None:
        if withdraw:
            self.held = route
        else:
            self.up, self.held = route, None

    def announce(self) -> Route | None:
        """The route the watchdog has to announce, None when it was."""
        route = self.held
        if route is not None:
            self.up, self.held = route, None
        return route

    def withdraw(self) -> bool:
        """Hold what was announced, unless a newer one is held. False when nothing was."""
        if self.up is None:
            return False
        self.up, self.held = None, self.held or self.up
        return True


class Expected:
    """What the peer should hold for one prefix."""

    def __init__(self) -> None:
        self.nothing()

    def nothing(self) -> None:
        self.shown: Route | None = None
        self.from_helper = False
        self.configured: Route | None = None
        self.ours = Sides()
        self.theirs = Sides()
        self.ours_last = False  # a reload gave ours to hold after a helper gave theirs

    def show(self, route: Route | None, from_helper: bool = False) -> None:
        self.shown, self.from_helper = route, from_helper and route is not None

    def reload(self, route: Route | None, watchdog: bool, withdraw: bool) -> None:
        if route is None:
            if self.configured is not None:
                self.nothing()  # what a helper gave the watchdog for it goes too
            return
        self.configured = route
        if watchdog:
            self.ours.give(route, withdraw)
            self.theirs.held = None
        self.ours_last = watchdog and withdraw
        if self.ours_last:
            return
        self.theirs = Sides()
        self.show(route)

    def give(self, route: Route, watchdog: bool, withdraw: bool) -> None:
        if watchdog:
            self.theirs.give(route, withdraw)
            self.ours_last = False
        if not (watchdog and withdraw):
            self.show(route, from_helper=True)

    def announce(self) -> None:
        if self.ours_last:
            self.theirs = Sides()
        in_front = bool(self.theirs)
        ours, theirs = self.ours.announce(), self.theirs.announce()
        if theirs is not None:
            self.show(theirs, from_helper=True)
        elif ours is not None and not in_front:
            self.show(ours)

    def withdraw(self) -> None:
        ours, theirs = self.ours.withdraw(), self.theirs.withdraw()
        if ours or theirs:
            self.show(None)

    def dead(self) -> None:
        self.theirs = Sides()
        if self.from_helper:
            waits = self.ours.held is not None and self.ours.up is None
            self.show(None if waits else self.configured)


def draw(rng: random.Random, kinds: list[str], changes: bool) -> list[Operation]:
    operations: list[Operation] = []
    for _ in range(rng.randint(3, 25)):
        kind = rng.choice(kinds)
        if kind == 'reload':
            present = [prefix for prefix in range(3) if rng.random() < 0.7]
            operations.append((kind, {prefix: rng.randrange(3) if changes else prefix for prefix in present}))
        elif kind in ('up', 'down'):
            operations.append((kind, rng.choice(WATCHDOGS[1:])))
        elif kind == 'give':
            operations.append((kind, rng.randrange(3), rng.randint(5, 7), rng.random() < 0.5))
        elif kind == 'plain':
            operations.append((kind, rng.randrange(3), rng.randint(5, 7)))
        else:
            operations.append((kind,))
    return operations


class Operator:
    def __init__(self, cache: bool) -> None:
        self.rib = OutgoingRIB(cache=cache, families={IPV4, IPV6})
        self.link = Link(self.rib, ModelPeer(), True)
        self.configured: dict[int, Route] = {}
        self.expected = [Expected() for _ in WATCHDOGS]

    def reload(self, given: dict[int, int]) -> None:
        routes = {prefix: watched(prefix, med, prefix == WITHDRAWN) for prefix, med in given.items()}
        for route in routes.values():
            self.rib.add_to_rib_watchdog(route)  # grammar/install.py
        self.rib.replace_reload(list(self.configured.values()), list(routes.values()))
        self.configured = routes
        for prefix, expected in enumerate(self.expected):
            expected.reload(routes.get(prefix), bool(WATCHDOGS[prefix]), prefix == WITHDRAWN)

    def up(self, name: str) -> None:
        self.rib.announce_watchdog(name)
        self.expected[WATCHDOGS.index(name)].announce()

    def down(self, name: str) -> None:
        self.rib.withdraw_watchdog(name)
        self.expected[WATCHDOGS.index(name)].withdraw()

    def give(self, prefix: int, med: int, withdraw: bool) -> None:
        self.rib.add_to_rib_watchdog(watched(prefix, med, withdraw), owner=HELPER)
        self.expected[prefix].give(make_route(prefix, med), bool(WATCHDOGS[prefix]), withdraw)

    def plain(self, prefix: int, med: int) -> None:
        self.rib.add_to_rib_watchdog(make_route(prefix, med), owner=HELPER)
        self.expected[prefix].give(make_route(prefix, med), False, False)

    def dead(self) -> None:
        self.rib.withdraw_owner(HELPER, list(self.configured.values()))
        for expected in self.expected:
            expected.dead()

    def step(self) -> None:
        self.link.step(2)

    def resend(self) -> None:
        self.rib.resend(True)

    def drop(self) -> None:
        # with no adj-rib-out a new session is sent nothing of the last one
        if self.rib.cache:
            self.rib.session_reset()
            self.link.cut(ModelPeer())
            self.rib.replace_restart([], list(self.configured.values()))

    def check(self) -> None:
        self.link.drain()
        shown = [expected.shown for expected in self.expected]
        wanted: dict[Any, Any] = {
            (route.nlri.family().afi_safi(), route.nlri.index()): value_of(route) for route in shown if route
        }
        assert self.link.peer.table == wanted, 'the peer does not hold what the watchdogs last did'


@pytest.mark.parametrize('cache', [True, False], ids=['adj-rib-out', 'no adj-rib-out'])
@pytest.mark.parametrize('changes', [False, True], ids=['same routes', 'changed routes'])
@pytest.mark.parametrize('announcers', KINDS)
def test_the_peer_holds_what_the_watchdogs_left(announcers: str, changes: bool, cache: bool) -> None:
    def run(operations: list[Operation]) -> None:
        operator = Operator(cache)
        for kind, *arguments in operations:
            getattr(operator, kind)(*arguments)
        operator.check()

    play(SEQUENCES, lambda rng: draw(rng, KINDS[announcers], changes), run)
