"""A route target constraint which decoded and was stored raised Notify when it was rendered.

RFC 4684 4 makes the NLRI a prefix of up to 96 bits, and RTC keeps the octets as received.  The
route target is read as an extended community only when it is shown, by its type, and a
traffic-rate holding a NaN is refused with a Notify.  That one came out of the API encoder, after
the UPDATE was accepted: the peer loop took it for a NOTIFICATION to send and the session ended.
"""

from __future__ import annotations

import json
import random

import pytest

from exabgp.bgp.message import Action
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.attribute.community.extended import ExtendedCommunity
from exabgp.bgp.message.update.collection import RoutedNLRI, UpdateCollection
from exabgp.bgp.message.update.nlri.rtc import RTC
from exabgp.bgp.neighbor import Neighbor
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IP
from exabgp.reactor.api.response.json import JSON

ORIGIN = bytes.fromhex('0000FDE8')  # AS 65000
NAN = bytes.fromhex('7FC00000')
INFINITY = bytes.fromhex('7F800000')
MINUS_INFINITY = bytes.fromhex('FF800000')


def received(target: bytes) -> RTC:
    wire = bytes([96]) + ORIGIN + target
    nlri, rest = RTC.unpack_nlri(AFI.ipv4, SAFI.rtc, wire, Action.ANNOUNCE, False, Negotiated.UNSET)
    assert not rest
    return nlri


@pytest.mark.parametrize('rate', [NAN, INFINITY, MINUS_INFINITY], ids=['nan', 'infinity', 'minus-infinity'])
@pytest.mark.parametrize('subtype', [0x06, 0x0C], ids=['rate-bytes', 'rate-packets'])
def test_a_target_which_does_not_decode_is_shown_as_its_octets(subtype: int, rate: bytes) -> None:
    target = bytes([0x80, subtype, 0, 0]) + rate
    nlri = received(target)
    octets = '0x' + target.hex().upper()

    assert str(nlri) == f'rtc 65000:{octets}'
    # and not null, which is how the default route target and a partial one are told
    assert json.loads(nlri.json()) == {'origin': 65000, 'route-target': octets}


def test_the_update_reaches_the_helper() -> None:
    nlri = received(bytes([0x80, 0x06, 0, 0]) + NAN)
    update = UpdateCollection([RoutedNLRI(nlri, IP.from_string('192.0.2.1'))], [], AttributeCollection())

    line = JSON('6.0.0').update(Neighbor(), 'receive', update, b'', b'', Negotiated.UNSET)

    assert '0x800600007FC00000' in line
    json.loads(line)


@pytest.mark.parametrize(
    'target,shown',
    [
        ('0002FDE900000064', 'target:65001:100'),
        ('8006000000000000', 'rate-limit:0'),
        ('80060000461C4000', 'rate-limit:10000'),
        ('F0F1000000000001', '0xF0F1000000000001'),
    ],
    ids=['route-target', 'rate-zero', 'rate', 'unknown-type'],
)
def test_a_target_which_decodes_is_shown_as_before(target: str, shown: str) -> None:
    nlri = received(bytes.fromhex(target))

    assert str(nlri) == f'rtc 65000:{shown}'
    assert nlri.json() == f'{{ "origin": 65000, "route-target": "{shown}" }}'


def test_no_registered_type_makes_the_rendering_raise() -> None:
    source = random.Random(4684)
    values = [bytes(6), bytes([0xFF] * 6), bytes(2) + NAN, bytes(2) + INFINITY, bytes(2) + MINUS_INFINITY]
    values += [source.randbytes(6) for _ in range(50)]
    assert ExtendedCommunity.registered_extended, 'the types are registered, or this tests nothing'

    for kind, subtype in ExtendedCommunity.registered_extended:
        for flags in (0x00, 0x40):
            for value in values:
                nlri = received(bytes([kind | flags, subtype]) + value)
                assert str(nlri)
                json.loads(nlri.json())
