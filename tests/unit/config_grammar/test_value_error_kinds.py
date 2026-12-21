"""A value which can not be used is refused with a ConfigError on its line, whatever went wrong.

Some values let an OSError, a KeyError, an AttributeError or a struct.error out of the parser. The
configuration error then had no position, and in an API group, which skips the commands it can not
parse, the error ended the whole group: the routes after it were never announced.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.configuration.grammar.error import ConfigError
from exabgp.configuration.grammar.read import read_command, read_text
from tests.api_daemon import FIRST, Daemon

ROUTE = 'route 10.1.0.0/24 next-hop 1.2.3.4'
VPLS = 'vpls endpoint 5 base 10702 offset 1 size 8 rd 1:1 next-hop 10.0.0.1'
SRV6 = 'bgp-prefix-sid-srv6 ( l3-service 2001:db8::1'
# the largest number a 32 bit float holds, and the first one which rounds past it
FLOAT_MAX = 340282346638528859811704183484516925440
FLOAT_OVERFLOW = 340282356779733661637539395458142568448
DOUBLE_STEP = 2**75  # between two 64 bit floats of that size

BAD = [
    pytest.param('static', f'{ROUTE} originator-id 1.2.3.999', id='originator-id'),
    pytest.param('l2vpn', VPLS.replace('10.0.0.1', '10.0.0.999'), id='vpls next-hop'),
    pytest.param('static', f'{ROUTE} extended-community redirect-to-nexthop:1:2', id='redirect-to-nexthop'),
    pytest.param('static', f'{ROUTE} attribute [ 0xfffd 0xc0 0x00 ]', id='attribute read as a split'),
    pytest.param('static', f'{ROUTE} {SRV6} 65536 )', id='srv6 behavior'),
    pytest.param('static', f'{ROUTE} {SRV6} 0x48 [ 256, 24, 16, 0, 16, 64 ] )', id='srv6 structure'),
    pytest.param('flow', f'route source 10.0.0.0/24 rate-limit {FLOAT_OVERFLOW} packets', id='packet rate'),
    pytest.param('flow', f'route source 10.0.0.0/24 rate-limit {"9" * 400} packets', id='packet rate past a float'),
]


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.send('session ping')
    yield created
    created.close()


@pytest.mark.parametrize(('section', 'line'), BAD)
def test_a_command_is_refused_with_a_position(section: str, line: str) -> None:
    with pytest.raises(ConfigError) as error:
        read_command(section, line, True)
    assert error.value.where.startswith('line 1:')


def test_a_configuration_names_the_line() -> None:
    neighbor = 'neighbor 127.0.0.1 {\n static {\n  route 10.1.0.0/24 next-hop 1.2.3.4 originator-id 1.2.3.999;\n }\n}'
    with pytest.raises(ConfigError, match="'1.2.3.999' is not a valid originator-id") as error:
        read_text(neighbor)
    assert error.value.where.startswith('line 3:')


@pytest.mark.parametrize(('section', 'line'), BAD)
def test_the_rest_of_a_group_is_applied(daemon: Daemon, section: str, line: str) -> None:
    command = f'flow {line}' if section == 'flow' else line
    lines = daemon.send(f'peer * group announce {command} ; announce route 10.2.0.0/24 next-hop 1.2.3.4')
    assert daemon.announced(FIRST) == ['10.2.0.0/24'], lines
    assert 'could not parse' in lines[0]


@pytest.mark.parametrize(
    ('section', 'line'),
    [
        ('static', f'{ROUTE} {SRV6} 0xffff [ 255, 255, 255, 255, 255, 255 ] )'),
        ('flow', f'route source 10.0.0.0/24 rate-limit {FLOAT_MAX} packets'),
        ('flow', f'route source 10.0.0.0/24 rate-limit {FLOAT_OVERFLOW - DOUBLE_STEP} packets'),
        # vpls routes are not split: the attribute is left out of the UPDATE, as before
        ('l2vpn', f'{VPLS} attribute [ 0xfffd 0xc0 0x00 ]'),
    ],
)
def test_the_largest_values_are_still_read(section: str, line: str) -> None:
    routes, _ = read_command(section, line, True)
    assert len(routes) == 1
