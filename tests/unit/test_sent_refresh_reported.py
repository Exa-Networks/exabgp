"""What a helper is told about a ROUTE-REFRESH we sent is that ROUTE-REFRESH.

The BoRR and EoRR of an enhanced refresh (RFC 7313) come out of the RIB with the routes they
surround, and so go out through `Protocol.send()`. It decoded all it wrote as an UPDATE to tell
the helpers: with `send { refresh; }` the BoRR was written, its four octets failed to decode with
Notify(3, 1), and the session closed before the EoRR.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from exabgp.bgp.message import Message
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.protocol.family import AFI, SAFI
from tests import negotiation

FAMILY = (AFI.ipv4, SAFI.unicast)


def _protocol() -> tuple[Any, negotiation.Told]:
    configured = negotiation.neighbor()
    negotiation.api_asks(configured, 'send-refresh', 'send-parsed')
    proto, told = negotiation.protocol(configured)
    proto.negotiated = negotiation.negotiated(session=proto.neighbor)
    return proto, told


@pytest.mark.parametrize('subtype', [RouteRefresh.REQUEST, RouteRefresh.BEGIN, RouteRefresh.END])
def test_a_refresh_we_sent_is_reported_as_a_refresh(subtype: int) -> None:
    proto, told = _protocol()
    refresh = RouteRefresh.make_route_refresh(*FAMILY, subtype)
    theirs = negotiation.connect(proto)
    try:
        asyncio.run(proto.send(refresh.pack_message(proto.negotiated)))
        wire = negotiation.messages(negotiation.received(theirs))
    finally:
        negotiation.disconnect(proto, theirs)

    assert wire == [(Message.CODE.ROUTE_REFRESH, refresh.pack_body(proto.negotiated))]
    assert told.names() == ['refresh']
    _, direction, reported, *_ = told.called('refresh')[0]
    assert direction == 'send'
    assert reported == refresh


def test_the_rib_sends_and_reports_both_markers_of_an_enhanced_refresh() -> None:
    proto, told = _protocol()
    proto.neighbor.rib.enable('sent-refresh-reported', False, True, {FAMILY})
    proto.neighbor.rib.outgoing.resend(True)
    theirs = negotiation.connect(proto)
    try:
        number = asyncio.run(proto.new_update(True))
        wire = negotiation.messages(negotiation.received(theirs))
    finally:
        negotiation.disconnect(proto, theirs)

    markers = [RouteRefresh.make_route_refresh(*FAMILY, end) for end in (RouteRefresh.BEGIN, RouteRefresh.END)]
    assert number == len(markers)
    assert wire == [(Message.CODE.ROUTE_REFRESH, marker.pack_body(proto.negotiated)) for marker in markers]
    assert [reported for _, _, reported, *_ in told.called('refresh')] == markers
