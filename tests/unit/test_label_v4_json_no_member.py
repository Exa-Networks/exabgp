"""The API 4 JSON of a labelled route with no label and no path-information was not JSON.

It was written `{ "nlri": "10.0.0.0/16",  }`.  A peer makes one with a Length too short to
hold a label, which is kept as a route without one.  5.0 wrote it as any other prefix: an
object with the one member, or the bare prefix with exabgp.api.compact.
"""

from __future__ import annotations

import json

import pytest

from exabgp.bgp.message import Action
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.collection import UpdateCollection
from exabgp.bgp.message.update.nlri import NLRI
from exabgp.bgp.neighbor import Neighbor
from exabgp.protocol.family import AFI, SAFI
from exabgp.reactor.api.response.v4.json import V4JSON

LABEL_100 = bytes([0x00, 0x06, 0x41])
PATH_ONE = bytes([0, 0, 0, 1])
RD = bytes([0, 0, 0xFD, 0xE8, 0, 0, 0, 1])


def received(wire: bytes, safi: SAFI = SAFI.nlri_mpls, addpath: bool = False) -> NLRI:
    nlri, rest = NLRI.unpack_nlri(AFI.ipv4, safi, wire, Action.ANNOUNCE, addpath, Negotiated.UNSET)
    assert not rest and nlri is not NLRI.INVALID
    return nlri


@pytest.mark.parametrize('wire,prefix', [(bytes([16, 10, 0]), '10.0.0.0/16'), (bytes([0]), '0.0.0.0/0')])
def test_a_route_with_no_member_is_written_as_5_0_did(wire: bytes, prefix: str) -> None:
    assert received(wire).v4_json() == f'{{ "nlri": "{prefix}" }}'
    assert received(wire).v4_json(compact=True) == f'"{prefix}"'


def test_the_line_a_helper_is_sent_reads_as_json() -> None:
    update = UpdateCollection([], [received(bytes([16, 10, 0]))], AttributeCollection())

    line = V4JSON('4.0.1').update(Neighbor(), 'receive', update, b'', b'', Negotiated.UNSET)

    assert '10.0.0.0/16' in line
    json.loads(line)


@pytest.mark.parametrize('compact', [False, True])
def test_a_route_with_members_is_written_as_before(compact: bool) -> None:
    labelled = bytes([48]) + LABEL_100 + bytes([10, 0, 0])
    vpn = bytes([112]) + LABEL_100 + RD + bytes([10, 0, 0])

    assert received(labelled).v4_json(compact) == '{ "nlri": "10.0.0.0/24", "label": [ [100] ] }'
    assert received(PATH_ONE + labelled, addpath=True).v4_json(compact) == (
        '{ "nlri": "10.0.0.0/24", "path-information": "0.0.0.1", "label": [ [100] ] }'
    )
    assert (
        received(vpn, SAFI.mpls_vpn).v4_json(compact)
        == '{ "nlri": "10.0.0.0/24", "label": [ [100] ], "rd": "65000:1" }'
    )
