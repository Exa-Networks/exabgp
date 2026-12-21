"""A peer which resets its connection before it is looked at costs that connection alone.

The kernel no longer has an address for such a connection, and getpeername() raises. That
ended the look at the connections accepted with it: they stayed in _accepted, where each
says its listening socket is still busy, and nothing was accepted on those sockets again.
"""

from __future__ import annotations

import os
import select
import socket
from collections.abc import Iterator

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.reactor.listener import Listener
from exabgp.reactor.network.incoming import Incoming
from exabgp.rib import RIB
from tests import negotiation


@pytest.fixture
def servers() -> Iterator[list[socket.socket]]:
    opened = [socket.create_server(('127.0.0.1', 0)) for _ in range(2)]
    for server in opened:
        server.setblocking(False)
    yield opened
    for server in opened:
        server.close()


@pytest.fixture
def listener(monkeypatch: pytest.MonkeyPatch, servers: list[socket.socket]) -> Listener:
    monkeypatch.setattr(RIB, '_cache', {})
    reactor, _ = negotiation.reactor()
    built: Listener = reactor.listener
    built.serving = True
    for server in servers:
        host, port = server.getsockname()[:2]
        built._sockets[server] = (host, port, '', None, '')
    return built


def connect(server: socket.socket) -> socket.socket:
    """Connect, and wait for the server to have it: connect() may return before accept() would."""
    client = socket.create_connection(server.getsockname())
    ready, _, _ = select.select([server], [], [], 5)
    assert ready, 'the connection did not reach the server'
    return client


def served(listener: Listener, servers: list[socket.socket]) -> int:
    """Connect to each server, and count the connections the listener makes of it."""
    clients = [connect(server) for server in servers]
    assert listener.incoming(), 'nothing was accepted'
    connections: list[Incoming] = list(listener._connected())
    for each in [*clients, *connections]:
        each.close()
    return len(connections)


def test_the_other_sockets_go_on_accepting(listener: Listener, servers: list[socket.socket]) -> None:
    assert served(listener, servers) == 2, 'the control: both are served'

    # an accepted socket with no peer, as one whose peer reset it: getpeername() raises ENOTCONN
    reset = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client = connect(servers[1])
    waiting, _ = servers[1].accept()
    listener._accepted.update({servers[0]: reset, servers[1]: waiting})

    connections = list(listener._connected())

    assert len(connections) == 1, 'the connection accepted beside the one reset is served'
    assert reset.fileno() == -1, 'the socket of the connection reset was left open'
    assert listener._accepted == {}
    assert served(listener, servers) == 2, 'both sockets accept again'
    for each in (client, *connections):
        each.close()
