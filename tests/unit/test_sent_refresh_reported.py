"""What a helper is told about a ROUTE-REFRESH we sent is that ROUTE-REFRESH.

The BoRR and EoRR of an enhanced refresh (RFC 7313) come out of the RIB with the routes they
surround, and so go out through `Protocol.send()`. It decoded all it sent as an UPDATE to tell
the helpers: with `send { refresh; }` the four octets of the BoRR failed to decode with
Notify(3, 1), before they were written, and the session closed.

The session is a Protocol over a real RIB and a real Processes, which writes the JSON the
helper would read. Only the socket and the helper's pipe are stood in for.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import Mock

import pytest

from exabgp.bgp.message import Message
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.neighbor import Neighbor
from exabgp.logger.option import option
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IPv4
from exabgp.reactor.api.processes import Processes
from exabgp.reactor.api.response import Response
from exabgp.reactor.protocol import Protocol
from exabgp.rib import RIB
from exabgp.version import json as json_version

HELPER = 'helper'
FAMILY = (AFI.ipv4, SAFI.unicast)
EVENTS = ('negotiated', 'neighbor-changes', 'send-packets', 'send-consolidate')


def _session(monkeypatch: pytest.MonkeyPatch, event: str) -> tuple[Any, list[bytes], list[dict]]:
    """A Protocol whose helper asked for `event`, what it wrote to the peer, and to the helper."""
    monkeypatch.setattr(option, 'logger', Mock())
    monkeypatch.setattr(option, 'formater', Mock(return_value=''))

    neighbor = Neighbor()
    neighbor['peer-address'] = IPv4.create('127.0.0.2')
    neighbor['local-address'] = IPv4.create('127.0.0.1')
    neighbor['router-id'] = IPv4.create('127.0.0.1')
    neighbor['local-as'] = neighbor['peer-as'] = 65000
    neighbor.api = {name: [] for name in EVENTS}
    neighbor.api.update({event: [HELPER], 'send-parsed': [HELPER]})
    neighbor.rib = RIB('sent-refresh-reported', False, True, {FAMILY})

    told: list[dict] = []
    processes = Processes()
    processes._encoder[HELPER] = Response.JSON(json_version)
    monkeypatch.setattr(processes, 'write', lambda process, line, neighbor=None: told.append(json.loads(line)))

    peer = Mock(neighbor=neighbor, stats={'send-refresh': 0, 'send-update': 0})
    peer.reactor.processes = processes
    protocol = Protocol(peer)

    wire: list[bytes] = []
    protocol.connection = Mock()
    protocol.connection.writer = lambda raw: iter([wire.append(raw) or True])
    return protocol, wire, told


@pytest.mark.parametrize('subtype', [RouteRefresh.request, RouteRefresh.start, RouteRefresh.end])
def test_a_refresh_we_sent_is_reported_as_a_refresh(monkeypatch: pytest.MonkeyPatch, subtype: int) -> None:
    protocol, wire, told = _session(monkeypatch, 'send-refresh')
    refresh = RouteRefresh(*FAMILY, subtype)

    list(protocol.send(refresh.message()))

    assert wire == [refresh.message()]
    (line,) = told
    assert line['type'] == 'refresh'
    assert line['neighbor']['direction'] == 'send'
    assert line['neighbor']['route-refresh'] == {
        'afi': 'ipv4',
        'safi': 'unicast',
        'subtype': str(refresh.reserved),
    }


def test_the_rib_sends_and_reports_both_markers_of_an_enhanced_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    protocol, wire, told = _session(monkeypatch, 'send-refresh')
    protocol.neighbor.rib.outgoing.resend(True)

    list(protocol.new_update(True))

    assert wire == [RouteRefresh(*FAMILY, marker).message() for marker in (RouteRefresh.start, RouteRefresh.end)]
    assert [line['neighbor']['route-refresh']['subtype'] for line in told] == ['begin', 'end']


def test_an_update_we_sent_is_still_reported_as_an_update(monkeypatch: pytest.MonkeyPatch) -> None:
    protocol, wire, told = _session(monkeypatch, 'send-update')
    # 10.0.0.0/24 withdrawn, and nothing else
    update = Message.MARKER + bytes([0, 27, Message.CODE.UPDATE, 0, 4, 24, 10, 0, 0, 0, 0])

    list(protocol.send(update))

    assert wire == [update]
    (line,) = told
    assert line['type'] == 'update'
    assert line['neighbor']['message']['update']['withdraw'] == {'ipv4 unicast': [{'nlri': '10.0.0.0/24'}]}
