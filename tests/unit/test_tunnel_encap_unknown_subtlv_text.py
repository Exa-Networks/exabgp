"""The text of a sub-TLV exabgp does not know was the address of the Python object.

GenericSubTLV had no __str__, so a v4 text helper read `<...GenericSubTLV object at 0x10a4>`,
which says nothing of what the peer sent and changes on every decode.  The index of a set of
attributes is built from the same text, so two attributes which compare equal had different
indexes and different hashes.
"""

from __future__ import annotations

import struct

import pytest

from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update import Update
from exabgp.bgp.message.update.attribute import Attribute
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.configuration.setup import create_minimal_configuration
from exabgp.reactor.api.response import Response
from exabgp.version import text_v4

SR_POLICY_TUNNEL = 15
OPTIONAL_TRANSITIVE_EXTENDED = 0xD0

# one octet of length below type 128, two from there on (RFC 9012 14.6)
UNKNOWN_LOW = bytes([60, 2, 0xAB, 0xCD])
UNKNOWN_HIGH = bytes([200, 0, 2, 0xAB, 0xCD])
# a preference is six octets: of any other size it is kept as unrecognised (RFC 9012 13)
MALFORMED_PREFERENCE = bytes([12, 1, 0xFF])

SUBTLVS = [
    (UNKNOWN_LOW, 'unknown-subtlv-60:0xABCD'),
    (UNKNOWN_HIGH, 'unknown-subtlv-200:0xABCD'),
    (MALFORMED_PREFERENCE, 'unknown-subtlv-12:0xFF'),
]
SUBTLV_IDS = ['one-octet-length', 'two-octet-length', 'malformed']


def tunnel_encapsulation(subtlv: bytes) -> bytes:
    value = struct.pack('!HH', SR_POLICY_TUNNEL, len(subtlv)) + subtlv
    header = struct.pack('!BBH', OPTIONAL_TRANSITIVE_EXTENDED, int(Attribute.CODE.TUNNEL_ENCAP), len(value))
    return header + value


def received(subtlv: bytes) -> AttributeCollection:
    return AttributeCollection().parse(tunnel_encapsulation(subtlv), Negotiated.UNSET)


@pytest.mark.parametrize('subtlv, expected', SUBTLVS, ids=SUBTLV_IDS)
def test_the_text_is_the_type_and_the_value(subtlv: bytes, expected: str) -> None:
    assert str(received(subtlv)) == f' tunnel-encap tunnel-encap [sr-policy {{{expected}}}]'


@pytest.mark.parametrize('subtlv, _expected', SUBTLVS, ids=SUBTLV_IDS)
def test_equal_attributes_have_one_index_and_one_hash(subtlv: bytes, _expected: str) -> None:
    # both are kept, or the second object could be given the address of the first
    first, second = received(subtlv), received(subtlv)
    assert first == second
    assert first.index() == second.index()
    assert hash(first) == hash(second)


def test_the_line_a_text_helper_reads() -> None:
    configuration = create_minimal_configuration(families='all', add_path=False)
    configuration.reload()
    neighbor = next(iter(configuration.neighbors.values()))

    attributes = bytes([0x40, 1, 1, 0, 0x40, 2, 0, 0x40, 3, 4, 192, 0, 2, 1]) + tunnel_encapsulation(UNKNOWN_LOW)
    body = struct.pack('!HH', 0, len(attributes)) + attributes + bytes([24, 10, 0, 0])
    collection = Update.unpack_message(body, Negotiated.UNSET).parse(Negotiated.UNSET)

    text = Response.V4.Text(text_v4).update(neighbor, 'receive', collection, b'', b'', Negotiated.UNSET)
    (announced,) = [line for line in text.splitlines() if ' announced ' in line]
    assert 'unknown-subtlv-60:0xABCD' in announced
    assert ' object at ' not in announced
