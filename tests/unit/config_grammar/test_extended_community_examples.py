"""Every example of the `extended-community` type is accepted by the API.

`copy-to-nexthop-ietf 2001:db8::1` was one, and a route given it alone was always refused: an
IPv6 address makes a community of twenty octets, and the ones of this attribute are eight long.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.configuration.grammar.types.bgp import ExtendedCommunitiesType
from tests.api_daemon import FIRST, Daemon


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.send('session ping')
    yield created
    created.close()


@pytest.mark.parametrize('value', ExtendedCommunitiesType().examples())
def test_every_example_is_announced(daemon: Daemon, value: str) -> None:
    lines = daemon.send(f'peer * announce route 10.0.0.0/24 next-hop 1.2.3.4 extended-community {value}')
    assert lines == ['done']
    assert daemon.announced(FIRST) == ['10.0.0.0/24']
