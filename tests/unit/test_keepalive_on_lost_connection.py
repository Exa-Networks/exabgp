"""A connection found lost by a KEEPALIVE is a lost connection, as when an UPDATE finds it.

The failure to write it was turned into a Hold Timer Expired: the helpers were told of a
NOTIFICATION sent on a connection already gone, and of a session closed for that.
"""

import os
from unittest.mock import MagicMock

import pytest

os.environ['exabgp_log_enable'] = 'false'
os.environ['exabgp_log_level'] = 'CRITICAL'

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message import Message
from exabgp.bgp.message.open.holdtime import HoldTime
from exabgp.logger.option import option
from exabgp.reactor.keepalive import KA
from exabgp.reactor.network.error import LostConnection
from exabgp.reactor.peer import Peer
from exabgp.reactor.protocol import Protocol


def lost(_):
    yield False
    raise LostConnection('the TCP connection was closed by the remote end')


@pytest.mark.parametrize('found_by', ['update', 'keepalive'])
def test_the_helpers_are_told_of_a_lost_connection(monkeypatch, found_by):
    monkeypatch.setattr(option, 'logger', MagicMock())
    monkeypatch.setattr(option, 'formater', MagicMock(return_value=''))
    neighbor = MagicMock()
    neighbor.api = {'neighbor-changes': ['helper'], 'send-notification': ['helper'], 'fsm': []}
    neighbor.generated = False
    reactor = MagicMock()
    peer = Peer(neighbor, reactor)
    proto = Protocol(peer)
    proto.connection = MagicMock()
    proto.connection.writer = lost
    proto._to_api = MagicMock()
    peer.proto = proto
    peer.fsm.change(FSM.ESTABLISHED)

    keepalive = KA(
        lambda: 'session', MagicMock(negotiated=MagicMock(holdtime=HoldTime(180)), new_keepalive=proto.new_keepalive)
    )
    keepalive.send_timer.need_ka = lambda: True

    def main():
        if found_by == 'keepalive':
            for _ in range(5):
                yield keepalive()
        else:
            yield from proto.send(b'\xff' * 16 + b'\x00\x17' + bytes([Message.CODE.UPDATE]) + b'\x00' * 4)

    peer._establish = lambda: iter(())
    peer._main = main
    list(peer._run())

    reactor.processes.down.assert_called_once_with(neighbor, 'closing connection')
    assert not proto._to_api.called, 'told of a NOTIFICATION which could not be sent'
