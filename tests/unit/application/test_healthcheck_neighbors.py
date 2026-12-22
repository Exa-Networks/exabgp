"""What --neighbor makes the checker write is a command the daemon accepts, for one neighbor or several.

With several, each was given its own `peer`: "peer 10.0.0.1, peer 10.0.0.3 announce route",
which the dispatcher refuses. Nothing was announced, and the daemon's `error` was read as
any other answer.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from exabgp.configuration.configuration import Configuration
from exabgp.reactor.api.dispatch.version import API_AUTO, API_V4, dispatch_for
from exabgp.reactor.api.tokeniser import formated
from tests.negotiation import established

CONFIGURED = ''.join(
    f'neighbor {peer} {{ router-id 1.1.1.1; local-address 10.0.0.254; local-as 65000; peer-as 65001; }}\n'
    for peer in ('10.0.0.1', '10.0.0.2', '10.0.0.3')
)


def first_command(*arguments: str, version: str = '') -> str:
    """The first line the checker writes for a healthy service."""
    checker = [sys.executable, '-m', 'exabgp', 'healthcheck', '--no-syslog', '--no-ack', '--no-ip-setup']
    checker += ['--rise', '1', '--interval', '0', '--ip', '10.9.0.1/32', *arguments]
    # what the daemon gives a helper, see Processes._child_environment
    environment = dict(os.environ, exabgp_api_version=version)
    ended = subprocess.run(
        checker, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False, env=environment
    )
    assert ended.returncode == 0, ended.stderr.decode()
    return ended.stdout.decode().splitlines()[0]


def announced_to(line: str, version: int = API_AUTO) -> list[str]:
    """The peers the daemon announces the route of this line to."""
    configuration = Configuration([CONFIGURED], text=True)
    assert configuration.reload(), configuration.error
    reactor = established(configuration)
    _, peers, remaining = dispatch_for(version, formated(line), reactor, '')  # '': any peer
    # the API 4 dispatcher leaves the action in what it hands over
    assert remaining.removeprefix('announce ').startswith('route 10.9.0.1/32 next-hop self'), remaining
    return sorted(peer.split()[1] for peer in peers)


@pytest.mark.parametrize('wanted', [('10.0.0.1',), ('10.0.0.1', '10.0.0.3')])
def test_the_route_goes_to_the_neighbors_asked_for(wanted: tuple[str, ...]) -> None:
    arguments = [word for peer in wanted for word in ('--neighbor', peer)]
    assert announced_to(first_command(*arguments)) == list(wanted)


def test_one_neighbor_is_written_as_before() -> None:
    assert first_command('--neighbor', '10.0.0.1') == ('peer 10.0.0.1 announce route 10.9.0.1/32 next-hop self med 100')


@pytest.mark.parametrize('wanted', [(), ('10.0.0.1',), ('10.0.0.1', '10.0.0.3')])
def test_a_daemon_held_to_api_4_accepts_it_too(wanted: tuple[str, ...]) -> None:
    """Every command was refused: the checker only wrote those of API 6."""
    arguments = [word for peer in wanted for word in ('--neighbor', peer)]
    everyone = ['10.0.0.1', '10.0.0.2', '10.0.0.3']
    assert announced_to(first_command(*arguments, version='4'), API_V4) == list(wanted or everyone)
