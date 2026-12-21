"""Random route commands on two neighbors: the routes held by index follow what each is announced.

`routes add` keeps a route under its index for as long as a neighbor it was announced to has
it. There are many ways for a neighbor to lose a route, and each has to release the index: a
withdraw, a group, a clear, a reload, the exit of the helper. The seeds are fixed.
"""

from __future__ import annotations

import random

import pytest

from tests.api_daemon import FIRST, HELPER, SECOND, Daemon, answer

STEPS = 120
RELOAD = 'reload'
EXIT = 'exit'


def command(draw: random.Random, indexes: dict[int, str]) -> str:
    """One command, about one of four prefixes."""
    number = draw.randrange(4)
    prefix = f'route 10.0.{number}.0/24'
    route = f'{prefix} next-hop 1.2.3.{draw.randrange(1, 4)} med {draw.randrange(3)}'
    peer = f'peer {draw.choice(("*", FIRST, SECOND))}'
    choices = [f'{peer} routes add {route}'] * 3
    choices += [f'{peer} announce {route}', f'{peer} withdraw {prefix}', f'{peer} routes remove {prefix}']
    choices += [f'{peer} group withdraw {prefix} ; announce {route}', f'rib clear out {FIRST}', RELOAD, EXIT]
    if number in indexes:
        choices.append(f'{peer} routes remove index {indexes[number]}')
    return draw.choice(choices)


def run(daemon: Daemon, line: str, indexes: dict[int, str]) -> None:
    if line == RELOAD:
        assert daemon.configuration.reload()
        return
    if line == EXIT:
        daemon.reactor._withdraw_helper_routes(HELPER)
        # runs what is scheduled
        daemon.send('session ping')
        return
    lines = daemon.send(line)
    if ' routes add ' in line:
        (added,) = answer(lines)
        indexes[int(added['route'].split('.')[2])] = added['index']


@pytest.mark.parametrize('seed', range(12))
def test_the_routes_held_by_index_are_announced(seed: int) -> None:
    daemon = Daemon()
    draw = random.Random(seed)
    indexes: dict[int, str] = {}
    history: list[str] = []
    try:
        for _ in range(STEPS):
            history.append(command(draw, indexes))
            run(daemon, history[-1], indexes)
            store = daemon.configuration
            assert set(store._routes) == set(store._route_peers), history[-6:]
            for index, holders in store._route_peers.items():
                assert store._routes[index]._refcount == len(holders), history[-6:]
                for name in holders:
                    announced = {route.index() for route in store.neighbors[name].rib.outgoing.cached_routes(None)}
                    assert index in announced, (history[-6:], name)
    finally:
        daemon.close()
