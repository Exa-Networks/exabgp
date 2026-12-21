"""What --neighbor makes the checker write is a command the daemon accepts, for one neighbor or several.

With several, each was given its own `peer`: "peer 10.0.0.1, peer 10.0.0.3 announce route",
which the dispatcher refuses. Nothing was announced, and the daemon's `error` was read as
any other answer.
"""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from exabgp.configuration.configuration import Configuration
from exabgp.reactor.api.dispatch.version import API_AUTO, dispatch_for
from exabgp.reactor.api.tokeniser import formated

CONFIGURED = ''.join(
    f'neighbor {peer} {{ router-id 1.1.1.1; local-address 10.0.0.254; local-as 65000; peer-as 65001; }}\n'
    for peer in ('10.0.0.1', '10.0.0.2', '10.0.0.3')
)


def first_command(*arguments: str) -> str:
    """The first line the checker writes for a healthy service."""
    checker = [sys.executable, '-m', 'exabgp', 'healthcheck', '--no-syslog', '--no-ack', '--no-ip-setup']
    checker += ['--rise', '1', '--interval', '0', '--ip', '10.9.0.1/32', *arguments]
    ended = subprocess.run(checker, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
    assert ended.returncode == 0, ended.stderr.decode()
    return ended.stdout.decode().splitlines()[0]


def announced_to(line: str) -> list[str]:
    """The peers the daemon announces the route of this line to."""
    configuration = Configuration([CONFIGURED], text=True)
    assert configuration.reload(), configuration.error
    reactor = MagicMock()
    reactor.configuration = configuration
    reactor.peers.return_value = list(configuration.neighbors)
    _, peers, remaining = dispatch_for(API_AUTO, formated(line), reactor, 'healthcheck')
    assert remaining.startswith('route 10.9.0.1/32 next-hop self'), remaining
    return sorted(peer.split()[1] for peer in peers)


@pytest.mark.parametrize('wanted', [('10.0.0.1',), ('10.0.0.1', '10.0.0.3')])
def test_the_route_goes_to_the_neighbors_asked_for(wanted: tuple[str, ...]) -> None:
    arguments = [word for peer in wanted for word in ('--neighbor', peer)]
    assert announced_to(first_command(*arguments)) == list(wanted)


def test_one_neighbor_is_written_as_before() -> None:
    assert first_command('--neighbor', '10.0.0.1') == ('peer 10.0.0.1 announce route 10.9.0.1/32 next-hop self med 100')
