"""A peer could make the API writer raise with one long IS-IS Area Identifier.

TLV 1027 is published as a decimal string.  CPython refuses to print an integer past a
number of digits (4300 unless configured otherwise), so an area of about 1786 octets, which
fits in an ordinary UPDATE, decoded and then raised ValueError from json() and str().  The
render happens outside the decode boundary, so the session was reset with no NOTIFICATION.

The API carries decimal, so everything which prints today has to print the same.
"""

from __future__ import annotations

import json
import struct
import sys
from collections.abc import Iterator

import pytest

from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update import Update
from exabgp.bgp.message.update.attribute import Attribute
from exabgp.bgp.message.update.attribute.bgpls.linkstate import LinkState
from exabgp.configuration.setup import create_minimal_configuration
from exabgp.reactor.api.response import Response
from exabgp.version import json as json_version

ISIS_AREA = 1027
DEFAULT_DIGITS = 4300
LARGEST_PRINTED = 10**DEFAULT_DIGITS - 1
MAX_MESSAGE_SIZE = 4096
HEADER_SIZE = 19

LONG_AREA = b'\x49' * 1800
LONG_AREA_HEX = '0x' + '49' * 1800


@pytest.fixture(autouse=True)
def digit_limit() -> Iterator[None]:
    """The limit is process wide, and an environment variable may have moved it."""
    configured = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(DEFAULT_DIGITS)
    yield
    sys.set_int_max_str_digits(configured)


def octets(value: int) -> bytes:
    return value.to_bytes((value.bit_length() + 7) // 8, 'big')


def link_state(area: bytes) -> Attribute:
    return LinkState.unpack_attribute(struct.pack('!HH', ISIS_AREA, len(area)) + area, Negotiated.UNSET)


def published(area: bytes) -> str:
    (value,) = json.loads(link_state(area).json())['area-ids']
    return str(value)


@pytest.mark.parametrize(
    'area, expected',
    [
        (b'\x00', '0'),
        (b'\x49\x00\x01', '4784129'),
        (b'\x00\x49', '73'),
        (bytes(3000) + b'\x49', '73'),
        (octets(LARGEST_PRINTED), '9' * DEFAULT_DIGITS),
    ],
    ids=['zero', 'usual', 'leading-zero', 'many-leading-zeros', 'largest-printed'],
)
def test_an_area_which_prints_as_decimal_still_does(area: bytes, expected: str) -> None:
    assert published(area) == expected


@pytest.mark.parametrize('area', [octets(LARGEST_PRINTED + 1), LONG_AREA], ids=['one-digit-more', 'long'])
def test_an_area_too_long_for_decimal_is_published_in_hex(area: bytes) -> None:
    assert published(area) == '0x' + area.hex().upper()
    assert area.hex().upper() in str(link_state(area))


@pytest.mark.parametrize(
    'limit, expected', [(640, '0x' + '49' * 300), (0, str(int('49' * 300, 16)))], ids=['low', 'none']
)
def test_the_limit_the_interpreter_was_given_decides(limit: int, expected: str) -> None:
    """An operator may raise or lower the limit: what then prints as decimal is not ours to change."""
    sys.set_int_max_str_digits(limit)
    assert published(b'\x49' * 300) == expected


def test_no_limit_prints_the_long_area_as_decimal() -> None:
    sys.set_int_max_str_digits(0)
    assert published(LONG_AREA) == str(int(LONG_AREA.hex(), 16))


def test_the_api_line_of_an_ordinary_update_is_written() -> None:
    """The way in: an IPv4 unicast UPDATE of ordinary size, on a session without BGP-LS."""
    configuration = create_minimal_configuration(families='all', add_path=False)
    configuration.reload()
    neighbor = next(iter(configuration.neighbors.values()))

    tlv = struct.pack('!HH', ISIS_AREA, len(LONG_AREA)) + LONG_AREA
    attributes = bytes([0x40, 1, 1, 0, 0x40, 2, 0, 0x40, 3, 4, 192, 0, 2, 1])
    attributes += struct.pack('!BBH', 0x90, int(Attribute.CODE.BGP_LS), len(tlv)) + tlv
    body = struct.pack('!HH', 0, len(attributes)) + attributes + bytes([24, 10, 0, 0])
    assert len(body) + HEADER_SIZE <= MAX_MESSAGE_SIZE

    collection = Update.unpack_message(body, Negotiated.UNSET).parse(Negotiated.UNSET)
    line = Response.JSON(json_version).update(neighbor, 'receive', collection, b'', b'', Negotiated.UNSET)
    attribute = json.loads(line)['neighbor']['message']['update']['attribute']
    assert attribute['bgp-ls'] == {'area-ids': [LONG_AREA_HEX]}
