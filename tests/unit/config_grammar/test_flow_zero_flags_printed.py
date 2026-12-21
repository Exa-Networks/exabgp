"""`exabgp decode --command` on a flow rule whose tcp-flags or fragment operand is zero.

The text of such a rule has no word after the keyword. When it came last the printer looked for one
past the end and raised an IndexError, so an UPDATE a peer may send could not be shown.
"""

from __future__ import annotations

import pytest

from exabgp.bgp.neighbor import Neighbor
from exabgp.configuration.check import _negotiated
from exabgp.configuration.command import decode_to_api_command
from exabgp.configuration.grammar.read import read_command
from exabgp.configuration.setup import create_minimal_configuration

ATTRIBUTES = '40010100' + '400200' + '40050400000064'  # ORIGIN, AS_PATH, LOCAL_PREF


@pytest.fixture
def neighbor() -> Neighbor:
    (created,) = create_minimal_configuration(families='all').neighbors.values()
    return created


def _payload(rules: str) -> str:
    """An UPDATE with one IPv4 flow NLRI in MP_REACH_NLRI."""
    reach = '0001' + '85' + '00' + '00' + f'{len(rules) // 2:02x}' + rules
    attributes = ATTRIBUTES + '800e' + f'{len(reach) // 2:02x}' + reach
    return '0000' + f'{len(attributes) // 2:04x}' + attributes


@pytest.mark.parametrize(
    ('rules', 'printed'),
    [
        ('098000', 'tcp-flags 0'),
        ('0c8000', 'fragment 0'),
        ('0a81640c8000', 'packet-length =100 fragment 0'),
        # the zero is not the last one: its keyword took the next keyword for its value
        ('0980000c8001', None),
        ('0980000b810a', None),
    ],
)
def test_the_command_reads_back_to_the_same_rules(neighbor: Neighbor, rules: str, printed: str | None) -> None:
    (command,) = decode_to_api_command(_payload(rules), neighbor)
    if printed is not None:
        assert command == f'announce ipv4 flow {printed}'
    (route,), _ = read_command('ipv4', command.removeprefix('announce ipv4 '), True)
    _, negotiated = _negotiated(neighbor)
    assert bytes(route.nlri.pack_nlri(negotiated)).hex() == f'{len(rules) // 2:02x}{rules}'


@pytest.mark.parametrize(
    ('rules', 'printed'),
    [
        ('098002', 'tcp-flags syn'),
        ('0c8001', 'fragment dont-fragment'),
        ('0a01648165', 'packet-length "[" =100 =101 "]"'),
    ],
)
def test_other_rules_print_as_they_did(neighbor: Neighbor, rules: str, printed: str) -> None:
    assert decode_to_api_command(_payload(rules), neighbor) == [f'announce ipv4 flow {printed}']
