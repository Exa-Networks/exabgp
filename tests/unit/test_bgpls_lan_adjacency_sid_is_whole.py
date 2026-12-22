"""The JSON of a LAN Adjacency SID says who the neighbor is, its weight and its SIDs, as in 5.x.

Inside the BGP-LS attribute only the flags were left: the merge of repeated TLVs groups what
`content` gives, which was that of any TLV of flags, and the key was `sr-adj-lan`.
"""

from __future__ import annotations

import json
from struct import pack

from exabgp.bgp.message.update.attribute.bgpls.link.lanadjacencysid import LanAdjacencySid
from exabgp.bgp.message.update.attribute.bgpls.linkstate import LinkState

FLAGS = {'F': 0, 'B': 0, 'V': 1, 'L': 1, 'S': 0, 'P': 0}


def tlv(system_id: str, sid: int) -> bytes:
    packed = bytes(LanAdjacencySid.make_adjacencysidlan(FLAGS, 10, system_id, sid)._packed)
    return pack('!HH', LanAdjacencySid.TLV, len(packed)) + packed


def test_each_neighbor_of_the_lan_is_given_whole() -> None:
    attribute = LinkState(tlv('010203040506', 1000) + tlv('010203040507', 2000))
    one = {'flags': FLAGS | {'RSV': 0}, 'weight': 10, 'system-id': '010203040506', 'sids': [1000], 'undecoded': []}
    two = one | {'system-id': '010203040507', 'sids': [2000]}
    assert json.loads(attribute.json()) == {'sr-adj-lan-sids': [one, two]}
