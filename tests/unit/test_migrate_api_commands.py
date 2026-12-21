"""An API 4 command does the same thing once `exabgp migrate api -f 4 -t main` rewrote it for API 6.

About half of the API 4 commands were passed on as they were, and a command for several
neighbors was cut after the first: the daemon refused them all.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from exabgp.application.migrate import migrate_api_command
from exabgp.configuration.configuration import Configuration
from exabgp.reactor.api.command.rib import _named_address, clear_adj_rib, flush_adj_rib_out
from exabgp.reactor.api.dispatch.v4 import V4_SIMPLE_TRANSLATIONS
from exabgp.reactor.api.dispatch.version import API_V4, API_V6, dispatch_for
from exabgp.reactor.api.tokeniser import formated

CONFIGURED = ''.join(
    f'neighbor {peer} {{ router-id 1.1.1.1; local-address 10.0.0.254; local-as 65000; peer-as {peer_as}; }}\n'
    for peer, peer_as in (('10.0.0.1', 65001), ('10.0.0.2', 65002), ('10.0.0.3', 65003))
)
ROUTE = 'route 1.0.0.0/24 next-hop self as-path [ 1, 2 ]'


def understood(command: str, version: int) -> tuple[str, list[str]]:
    """What the daemon runs for a command of this API version, and for which peers."""
    configuration = Configuration([CONFIGURED], text=True)
    assert configuration.reload(), configuration.error
    reactor = MagicMock()
    reactor.configuration = configuration
    reactor.peers.return_value = list(configuration.neighbors)
    reactor.established_peers.return_value = set(configuration.neighbors)
    handler, peers, rest = dispatch_for(version, formated(command), reactor, 'service')
    # API 6 has one handler for what it announces, where API 4 has one a kind
    name = handler.__name__.removeprefix('v6_').removesuffix('_route')
    named = sorted(peer.split()[1] for peer in peers)
    if handler in (flush_adj_rib_out, clear_adj_rib):
        # API 6 has the neighbor of these after the direction, and the handler looks for it there
        direction, address = 'in' if 'in' in rest.split() else 'out', _named_address(rest.split())
        return f'{name} {direction}', [peer for peer in named if address in ('', peer)]
    return name, named


@pytest.mark.parametrize(
    'command',
    [
        *sorted(V4_SIMPLE_TRANSLATIONS),
        'api version',
        'api version 6',
        'show adj-rib in',
        'show adj-rib out extensive',
        'show neighbor 10.0.0.1',
        'show neighbor summary',
        'flush adj-rib out',
        'clear adj-rib in',
        'clear adj-rib out',
        'delete neighbor 10.0.0.1',
        'create neighbor 10.0.0.9 local-address 10.0.0.254 local-as 1 peer-as 2 router-id 1.1.1.1',
        f'announce {ROUTE}',
        f'withdraw {ROUTE}',
        f'neighbor 10.0.0.1 announce {ROUTE}',
        f'neighbor 10.0.0.1 peer-as 65001 announce {ROUTE}',
        'neighbor 10.0.0.1 teardown 6',
        f'neighbor 10.0.0.1, neighbor 10.0.0.3 announce {ROUTE}',
        f'neighbor 10.0.0.1 , neighbor 10.0.0.2,neighbor 10.0.0.3 withdraw {ROUTE}',
        f'neighbor 10.0.0.1 peer-as 65001, neighbor 10.0.0.3 local-as 65000 peer-as 65003 announce {ROUTE}',
        'neighbor 10.0.0.1, neighbor 10.0.0.3 teardown 6',
        'neighbor 10.0.0.1 flush adj-rib out',
        'neighbor * flush adj-rib out',
        'neighbor 10.0.0.1 clear adj-rib in',
        'neighbor 10.0.0.1 clear adj-rib out',
        'neighbor 10.0.0.1 clear adj-rib',
        'neighbor * clear adj-rib in',
        'neighbor 10.0.0.1 delete',
        'neighbor 10.0.0.1 peer-as 65001 delete',
    ],
)
def test_a_migrated_command_does_the_same(command: str) -> None:
    migrated, changes = migrate_api_command(command, '4', 'main')
    assert changes
    assert understood(migrated, API_V6) == understood(command, API_V4), migrated


def test_the_neighbors_of_a_command_become_one_selector() -> None:
    migrated, _ = migrate_api_command(
        f'neighbor 10.0.0.1 peer-as 65001, neighbor 10.0.0.3 announce {ROUTE}', '4', 'main'
    )
    assert migrated == f'peer [ 10.0.0.1 peer-as 65001, 10.0.0.3 ] announce {ROUTE}'


def test_every_neighbor_a_delete_names_is_kept() -> None:
    migrated, _ = migrate_api_command('neighbor 10.0.0.1 peer-as 65001, neighbor 10.0.0.3 delete', '4', 'main')
    assert migrated == 'peer delete [ 10.0.0.1 peer-as 65001, 10.0.0.3 ]'
    assert understood(migrated, API_V6) == ('peer_delete', ['10.0.0.1', '10.0.0.3'])


@pytest.mark.parametrize(
    'command',
    [
        'neighbor 10.0.0.1 peer-as 65001 flush adj-rib out',
        'neighbor 10.0.0.1 peer-as 65001 clear adj-rib in',
        'neighbor 10.0.0.1, neighbor 10.0.0.3 flush adj-rib out',
        'neighbor 10.0.0.1, neighbor 10.0.0.3 clear adj-rib',
    ],
)
def test_a_command_with_no_equal_in_api_6_is_left_alone(command: str) -> None:
    # `rib flush` and `rib clear` take one address: rewritten, it would reach other neighbors
    assert migrate_api_command(command, '4', 'main') == (command, [])


@pytest.mark.parametrize('command', ['peer * announce eor', 'daemon shutdown', '# a comment', 'nonsense'])
def test_anything_else_is_left_alone(command: str) -> None:
    assert migrate_api_command(command, '4', 'main') == (command, [])
