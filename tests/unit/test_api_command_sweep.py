"""Every API command, given arguments which are missing, garbage, unbalanced or too long.

Whatever a helper writes, nothing is raised into the reactor, which would take every session
with it, and the helper reads one `done` or `error`, last: without it a helper which waits for
its answer waits for ever, and with two it takes the second for the answer to its next command.

Which of the two it reads is not looked at here. The commands are taken from the dispatchers,
so one added there is swept too.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

from exabgp.bgp.message.open.capability.refresh import REFRESH
from exabgp.environment import getenv
from exabgp.protocol.family import AFI, SAFI
from exabgp.reactor.api.command import announce, group
from exabgp.reactor.api.dispatch.common import SELECTOR_KEY
from exabgp.reactor.api.dispatch.v4 import ANNOUNCE_SUBCOMMANDS, V4_SIMPLE_TRANSLATIONS, WITHDRAW_SUBCOMMANDS
from exabgp.reactor.api.dispatch.v6 import _get_v6_tree
from exabgp.rib import RIB
from tests.api_daemon import FIRST, SECOND, Daemon

ROUTES = [f'announce {kind}' for kind in sorted(ANNOUNCE_SUBCOMMANDS)]
ROUTES += [f'withdraw {kind}' for kind in sorted(WITHDRAW_SUBCOMMANDS)]

# they raise on purpose, or turn off the answers which are counted
NOT_SWEPT = frozenset(
    {'system crash', 'crash', 'session ack disable', 'session ack silence', 'disable-ack', 'silence-ack', '#'}
)

ROUTE = 'route 10.0.0.0/24 next-hop 1.2.3.4'
ARGUMENTS = [
    # nothing, nonsense, unbalanced
    *(
        '',
        'garbage',
        'garbage garbage',
        '{',
        '}',
        '{ {',
        '[',
        ']',
        '[ ]',
        '( (',
        '"',
        "'",
        '"abc',
        ';',
        '; ;',
        ',',
        '\\',
    ),
    *('#', 'é☃', '²', '-1', '0', '99999999999999999999'),
    # the start of a route, or a wrong one
    *(
        '10.0.0.0/24',
        '10.0.0.0/33',
        '10.0.0.0/24 next-hop',
        '10.0.0.0/24 next-hop 1.2.3.4',
        '2001:db8::/32 next-hop self',
    ),
    *('route', 'route 10.0.0.0/24', f'{ROUTE} med', f'{ROUTE} as-path [', f'{ROUTE} as-path [ x ]', f'{ROUTE} label'),
    *(f'{ROUTE} rd 1:1', f'{ROUTE} split /7', f'{ROUTE} attribute [ 0x99 0xc0 0x0 ]', 'route { match {'),
    *('route { match { source 10.0.0.0/24; } }', 'unicast', 'unicast 10.0.0.0/24', 'unicast garbage next-hop 1.2.3.4'),
    *('nlri', 'nlri 10.0.0.0/24', 'next-hop 1.2.3.4 nlri', 'next-hop 1.2.3.4 nlri garbage'),
    # families and operational messages
    *('ipv4', 'ipv4 unicast', 'ipv4 garbage', 'l2vpn vpls', 'asm', 'asm afi ipv4 safi unicast advisory'),
    *('asm afi ipv4 safi unicast advisory "x"', 'rpcq afi ipv4 safi unicast sequence x'),
    'rpcp afi ipv4 safi unicast sequence 1 counter -1',
    # the words of other commands
    *('index', 'index zz', 'index 0', 'index 00', 'sync', 'async', 'json', 'text json', 'sync sync sync'),
    *('in', 'out', 'in out', 'neighbor', 'neighbor 1.1.1.1', 'extensive', 'summary extensive'),
    *(FIRST, f'{FIRST} local-as', f'{FIRST} local-address'),
    # long, and still small enough for a pipe to hold an answer which repeats it
    *('x' * 9000, '10.0.0.0/24 ' * 700, '[' * 3000, '{ ' * 3000, '1 ' * 500),
]


def leaves(tree: dict[str, Any], prefix: str = '') -> Iterator[str]:
    """The commands of the API 6 dispatch tree, `*` standing for a selector."""
    for word, node in tree.items():
        word = '*' if word == SELECTOR_KEY else word
        if isinstance(node, dict):
            yield from leaves(node, f'{prefix}{word} ')
        else:
            yield f'{prefix}{word}'


def api_6() -> list[str]:
    commands = list(leaves(_get_v6_tree()))
    commands += [f'peer * {route}' for route in ROUTES]
    commands += [f'peer * routes {action}' for action in ('list', 'add', 'remove', 'remove index')]
    commands += [f'rib {action}' for action in ('show in', 'show out', 'flush out', 'clear in', 'clear out')]
    commands += [f'peer * group {route}' for route in ROUTES] + ['group announce', 'group attributes']
    return [command for command in dict.fromkeys(commands) if command not in NOT_SWEPT]


def api_4() -> list[str]:
    commands = [*V4_SIMPLE_TRANSLATIONS, 'api version', 'show neighbor', 'create neighbor', 'delete neighbor']
    commands += ['show adj-rib in', 'show adj-rib out', 'flush adj-rib out', 'clear adj-rib in', 'clear adj-rib out']
    commands += ['group start', 'group end', 'group announce route', 'teardown', *ROUTES]
    selectors = (f'neighbor {FIRST}', f'neighbor {FIRST} , neighbor {SECOND}', 'neighbor * peer-as 65001', 'neighbor [')
    actions = [*ROUTES, 'teardown', 'disable', 'enable', 'delete', 'flush adj-rib out', 'clear adj-rib']
    commands += [f'{selector} {action}' for selector in selectors for action in actions]
    return [command for command in commands if command not in NOT_SWEPT]


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[int], Daemon]]:
    """Start a daemon, with both sessions up, whose helper is written for API 4 or API 6."""
    started: list[Daemon] = []

    def new(version: int) -> Daemon:
        RIB._cache.clear()
        daemon = Daemon(encoder='json' if version == 6 else 'text')
        started.append(daemon)
        daemon.send('session ping' if version == 6 else 'ping text')
        daemon.establish()
        daemon.negotiate(FIRST, REFRESH.NORMAL, [(AFI.ipv4, SAFI.unicast)], operational=True)
        return daemon

    # no peer runs, so none would flush what a `sync` command waits for
    monkeypatch.setattr(announce, 'register_flush_callbacks', lambda *_: [])
    monkeypatch.setattr(group, 'register_flush_callbacks', lambda *_: [])
    # `api version` writes to the environment
    monkeypatch.setattr(getenv().api, 'version', getenv().api.version)
    yield new
    for daemon in started:
        daemon.close()


@pytest.mark.parametrize(
    ('version', 'command'), [(6, command) for command in api_6()] + [(4, command) for command in api_4()]
)
def test_a_command_is_answered_once_whatever_its_arguments(
    start: Callable[[int], Daemon], version: int, command: str
) -> None:
    daemon = start(version)
    for argument in ARGUMENTS:
        line = f'{command} {argument}'.strip()
        # raises when the handler did, or what it scheduled
        answered = daemon.send(line)
        ends = [answer for answer in answered if answer in ('done', 'error')]
        assert len(ends) == 1 and answered[-1] == ends[0], (line[:100], [answer[:100] for answer in answered[-4:]])
        if not daemon.reactor._peers:
            # the command deleted them all: the next argument is for a daemon which has some
            daemon = start(version)
