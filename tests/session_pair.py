"""Two real peers with a session between them over a socket pair, for tests of the session loop.

Each side is a real Peer of a real Reactor (tests/negotiation.py) running the production
session code, given the socket its own connect() would have opened.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable
from typing import Any, Self

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message.open.holdtime import HoldTime
from exabgp.bgp.message.update.attribute import AttributeCollection, NextHop, Origin
from exabgp.bgp.message.update.nlri.cidr import CIDR
from exabgp.bgp.message.update.nlri.inet import INET
from exabgp.bgp.neighbor import Neighbor
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IP
from exabgp.reactor.network.outgoing import Outgoing
from exabgp.reactor.protocol import Protocol
from exabgp.rib.route import Route
from tests import negotiation

NEXT_HOP = '192.0.2.250'

# small enough for a few hundred routes to fill, the default being many times that on Linux
SOCKET_BUFFER_BYTES = 8192

# when to give up on the two sides reaching Established, which takes a few milliseconds on a
# machine with nothing else to do
ESTABLISH_SECONDS = 30.0


def make_peer(number: int, hold: int = 180, configure: Callable[[Neighbor], None] | None = None) -> Any:
    """Peer `number`, 1 or 2, of the pair, sending each route in an UPDATE of its own."""
    assert number in (1, 2), 'a pair has two peers'
    other = 3 - number
    configured = negotiation.neighbor(
        local_as=65000 + number,
        peer_as=65000 + other,
        local_address=f'192.0.2.{number}',
        peer_address=f'192.0.2.{other}',
        router_id=f'192.0.2.{number}',
    )
    configured.add_family((AFI.ipv4, SAFI.unicast))
    configured.hold_time = HoldTime(hold)
    configured.group_updates = False
    if configure is not None:
        configure(configured)
    negotiation.api_asks(configured)
    configured.make_rib()
    return negotiation.peer(configured)[0]


def make_route(index: int, base: int = 10) -> Route:
    """The route `index` of the /24 below `base`.0.0.0/8."""
    assert 0 <= index < 65536, 'the /8 has 65536 /24'
    cidr = CIDR.create_cidr(bytes([base, index >> 8, index & 255, 0]), 24)
    attributes = AttributeCollection()
    attributes.add(Origin.from_int(Origin.IGP))
    attributes.add(NextHop.from_string(NEXT_HOP))
    return Route(INET.from_cidr(cidr, AFI.ipv4, SAFI.unicast), attributes, nexthop=IP.from_string(NEXT_HOP))


def announce(peer: Any, count: int, base: int = 10) -> None:
    """Queue `count` routes for the peer, as so many announce commands would."""
    for index in range(count):
        peer.neighbor.rib.outgoing.add_to_rib(make_route(index, base))


def attach(peer: Any, sock: socket.socket) -> None:
    """Give the peer the socket as the connection it opened."""
    sock.setblocking(False)
    connection = Outgoing(AFI.ipv4, 'peer', 'local')
    connection.io = sock
    peer.proto = Protocol(peer)
    peer.proto.connection = connection


class Pair:
    """A session between two peers: `async with Pair(one, two) as pair:` has it established."""

    def __init__(self, one: Any, two: Any) -> None:
        self.peers = (one, two)
        self.sockets = socket.socketpair()
        self.tasks: list[asyncio.Task[None]] = []

    async def __aenter__(self) -> Self:
        for peer, sock in zip(self.peers, self.sockets, strict=True):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUFFER_BYTES)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER_BYTES)
            attach(peer, sock)
        self.tasks = [asyncio.create_task(peer._run_session()) for peer in self.peers]
        await eventually(lambda: all(peer.fsm == FSM.ESTABLISHED for peer in self.peers), ESTABLISH_SECONDS)
        return self

    async def __aexit__(self, *_: object) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for sock in self.sockets:
            sock.close()

    async def hang(self) -> socket.socket:
        """Stop the second peer without closing its socket, which is returned: it reads nothing more."""
        self.tasks[1].cancel()
        await asyncio.gather(self.tasks[1], return_exceptions=True)
        return self.sockets[1]


async def eventually(condition: Callable[[], bool], seconds: float) -> None:
    """Wait for the condition, failing the test when it is not met in time."""
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


async def drain(sock: socket.socket, seconds: float) -> bytes:
    """Read from the socket for `seconds`, or until the other end closes it."""
    loop = asyncio.get_running_loop()
    data = b''
    try:
        async with asyncio.timeout(seconds):
            while chunk := await loop.sock_recv(sock, 65536):
                data += chunk
    except TimeoutError:
        pass
    return data
