"""What an API 4 command which names no neighbor does.

`teardown <code>` closed every session, where 5.0 closed none. `clear adj-rib` cleared the
adj-rib-out of every neighbor in 5.0: it does again for who asked for that API, by its
number or by that of ExaBGP 5.x, and stays an error for anyone else.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.configuration.configuration import Configuration
from exabgp.environment import getenv, parsing
from exabgp.reactor.api.command.neighbor import teardown
from exabgp.reactor.api.command.rib import clear_adj_rib
from exabgp.reactor.api.dispatch.common import UnknownCommand
from exabgp.reactor.api.dispatch.version import API_AUTO, API_V4, API_V6, command_api_version, dispatch_for
from tests.negotiation import established

CONFIGURED = ''.join(
    f'neighbor {peer} {{ router-id 1.1.1.1; local-address 10.0.0.254; local-as 65000; peer-as 65001; }}\n'
    for peer in ('10.0.0.1', '10.0.0.2')
)


@pytest.fixture(autouse=True)
def asked() -> Iterator[None]:
    before = getenv().api.version
    yield
    getenv().api.version = before


def dispatched(command: str, version: int) -> tuple[object, int, str]:
    configuration = Configuration([CONFIGURED], text=True)
    assert configuration.reload(), configuration.error
    handler, peers, rest = dispatch_for(version, command, established(configuration), '')
    return handler, len(peers), rest


@pytest.mark.parametrize('version', [API_AUTO, API_V4])
def test_a_teardown_which_names_no_neighbor_closes_no_session(version: int) -> None:
    assert dispatched('teardown 6', version) == (teardown, 0, '6')
    assert dispatched('neighbor 10.0.0.1 teardown 6', version) == (teardown, 1, '6')
    assert command_api_version('teardown 6') == API_V4


@pytest.mark.parametrize('number', ['4', '5'])
def test_a_bare_clear_is_of_every_neighbor_for_who_asked_for_api_4(number: str) -> None:
    getenv().api.version = parsing.api_version(number)
    assert dispatched('clear adj-rib', API_V4) == (clear_adj_rib, 2, 'out')


@pytest.mark.parametrize('version', [API_AUTO, API_V4, API_V6])
def test_a_bare_clear_is_refused_when_nobody_asked(version: int) -> None:
    getenv().api.version = API_V6 if version == API_V6 else API_AUTO
    with pytest.raises(UnknownCommand):
        dispatched('clear adj-rib', version)
