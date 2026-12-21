"""An AS number our OPEN can not carry is answered with a Cease, not a silent close.

Capabilities.new() raises ValueError for AS_TRANS, and for a four-octet AS with asn4
disabled. 5.0 turned it into a NOTIFICATION (6, 0) carrying the reason. Protocol.new_open()
let it through instead, so the connection was closed as for any unexpected error, and the
peer was never told why.
"""

from __future__ import annotations

import asyncio

import pytest

from exabgp.bgp.message import Message
from exabgp.bgp.message.open.asn import AS_TRANS
from exabgp.bgp.message.open.capability import ASN4
from exabgp.bgp.neighbor import Neighbor
from exabgp.reactor.protocol import Protocol
from exabgp.rib import RIB
from exabgp.util.enumeration import TriState
from tests import negotiation

CEASE_UNSPECIFIC = bytes([6, 0])
FOUR_OCTET_AS = 4200000001
PEER_AS = 65002

# Each session ends on what the peer end sent before it started: only a failure waits this long
SESSION_SECONDS = 5.0


@pytest.fixture(autouse=True)
def isolated_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


def configured(local_as: int, peer_as: int, asn4: bool) -> Neighbor:
    neighbor = negotiation.neighbor(local_as=local_as, peer_as=peer_as)
    neighbor.capability.asn4 = TriState.from_bool(asn4)
    return neighbor


async def answers(neighbor: Neighbor, received: bytes = b'') -> list[tuple[int, bytes]]:
    """Run one session of a peer which sends `received`, and return what it was sent."""
    peer, _ = negotiation.peer(neighbor)
    protocol = Protocol(peer)
    theirs = negotiation.connect(protocol)
    try:
        # as Peer.handle_connection() does with an accepted connection: no _connect()
        peer.proto = protocol
        theirs.sendall(received)
        await asyncio.wait_for(peer._run(), SESSION_SECONDS)
        return negotiation.messages(negotiation.received(theirs))
    finally:
        theirs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'local_as,asn4,reason',
    [
        (int(AS_TRANS), True, b'AS_TRANS is a wire placeholder'),
        (int(AS_TRANS), False, b'AS_TRANS is a wire placeholder'),
        (FOUR_OCTET_AS, False, b'four-octet local ASN requires ASN4'),
    ],
)
async def test_a_configured_as_the_open_can_not_carry_is_a_cease(local_as: int, asn4: bool, reason: bytes) -> None:
    ((kind, body),) = await answers(configured(local_as, PEER_AS, asn4))

    assert kind == Message.CODE.NOTIFICATION
    assert body[:2] == CEASE_UNSPECIFIC
    assert reason in body[2:]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'capabilities,asn4,reason',
    [
        ([], True, b'AS_TRANS is a wire placeholder'),
        ([ASN4(FOUR_OCTET_AS)], False, b'four-octet local ASN requires ASN4'),
    ],
)
async def test_an_as_we_can_not_mirror_is_a_cease(capabilities: list[ASN4], asn4: bool, reason: bytes) -> None:
    """local-as auto: our AS is the one the peer's OPEN gives."""
    theirs = negotiation.open_message(capabilities, asn=int(AS_TRANS), router_id='127.0.0.2')
    packed = theirs.pack_message(negotiation.negotiated())

    ((kind, body),) = await answers(configured(0, 0, asn4), packed)

    assert kind == Message.CODE.NOTIFICATION
    assert body[:2] == CEASE_UNSPECIFIC
    assert reason in body[2:]


@pytest.mark.asyncio
async def test_an_as_the_open_can_carry_is_still_sent() -> None:
    """The control: a four-octet AS with asn4 enabled opens the session."""
    protocol, _ = negotiation.protocol(configured(FOUR_OCTET_AS, PEER_AS, True))
    theirs = negotiation.connect(protocol)
    try:
        sent = await protocol.new_open()
        ((kind, _body),) = negotiation.messages(negotiation.received(theirs))
    finally:
        negotiation.disconnect(protocol, theirs)

    assert kind == Message.CODE.OPEN
    assert sent.capabilities.four_octet_asn() == FOUR_OCTET_AS
