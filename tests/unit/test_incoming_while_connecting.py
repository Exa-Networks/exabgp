"""A connection the peer opens while ours is still being opened is the one the session uses.

The task opening ours was left running. When its connect failed it closed the connection
accepted meanwhile, and when it succeeded it replaced it: the peer had been accepted, then
was sent neither an OPEN nor a NOTIFICATION.
"""

from __future__ import annotations

import asyncio
import errno
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message import Message, Open
from exabgp.bgp.message.open import ASN, Capabilities, HoldTime, RouterID, Version
from exabgp.protocol.family import AFI
from exabgp.reactor.network.incoming import Incoming
from exabgp.rib import RIB
from tests import negotiation
from tests.session_pair import eventually
from tests.wire_reader import tcp_socketpair

PATIENCE_SECONDS = 5.0

OPEN = Message.CODE.OPEN.value
KEEPALIVE = Message.CODE.KEEPALIVE.value


@pytest.fixture(autouse=True)
def own_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


class Connects:
    """What our own connect() does: the kernel's part of it waits for the test to say how it ends."""

    def __init__(self) -> None:
        self.attempts: list[asyncio.Future[socket.socket | None]] = []
        self.sockets: list[socket.socket] = []

    async def connect(self, sock: socket.socket, _address: Any) -> None:
        """Stands for loop.sock_connect, which Outgoing.establish_async awaits."""
        attempt: asyncio.Future[socket.socket | None] = asyncio.get_running_loop().create_future()
        self.attempts.append(attempt)
        self.sockets.append(sock)
        opened = await attempt
        if opened is None:
            raise ConnectionRefusedError(errno.ECONNREFUSED, 'Connection refused')
        # the socket is now one end of the pair the test has the other end of
        os.dup2(opened.fileno(), sock.fileno())

    def end(self, number: int, outcome: str, opened: socket.socket) -> None:
        """End an attempt, which giving it up may have done already; `goes on` leaves it."""
        attempt = self.attempts[number]
        if outcome != 'goes on' and not attempt.done():
            attempt.set_result(opened if outcome == 'succeeds' else None)


@asynccontextmanager
async def running(router_id: str = '192.0.2.1') -> AsyncIterator[tuple[Any, Connects]]:
    """A peer whose run() is opening a connection."""
    configured = negotiation.neighbor(local_as=65001, peer_as=65002, router_id=router_id)
    # the address to connect from, as the configuration sets it: with none, it is asked of the
    # socket, and a socket pair has no address to give
    configured.session.md5_ip = configured.session.local_address
    peer, _ = negotiation.peer(configured)
    connects = Connects()
    loop: Any = asyncio.get_running_loop()
    loop.sock_connect = connects.connect
    task = asyncio.create_task(peer.run())
    try:
        await eventually(lambda: len(connects.attempts) == 1, PATIENCE_SECONDS)
        yield peer, connects
    finally:
        peer._drop_contender()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if peer.proto is not None:
            peer.proto.close('the test is over')
        del loop.sock_connect


def accepted() -> tuple[Incoming, socket.socket]:
    ours, theirs = tcp_socketpair()
    theirs.setblocking(False)
    return Incoming(AFI.ipv4, '192.0.2.2', '192.0.2.1', ours), theirs


def pair() -> tuple[socket.socket, socket.socket]:
    ours, theirs = socket.socketpair()
    ours.setblocking(False)
    theirs.setblocking(False)
    return ours, theirs


def their_open() -> bytes:
    sent = Open.make_open(Version(4), ASN(65002), HoldTime(180), RouterID('192.0.2.2'), Capabilities())
    return sent.pack_message(negotiation.negotiated())


async def arrives(theirs: socket.socket, kind: int) -> None:
    """Wait for a message of this type on the peer's end of a connection."""
    found: list[int] = []

    def there() -> bool:
        found.extend(each for each, _ in negotiation.messages(negotiation.received(theirs)))
        return kind in found

    await eventually(there, PATIENCE_SECONDS)


@pytest.mark.parametrize('ours', ['fails', 'succeeds', 'goes on'])
def test_the_connection_accepted_while_ours_is_opened_gets_our_open(ours: str) -> None:
    async def scenario() -> None:
        mine, far = pair()
        async with running() as (peer, connects):
            connection, theirs = accepted()
            # in the pass of the event loop which accepts the other connection: the two race
            connects.end(0, ours, mine)
            assert peer.handle_connection(connection) is None

            await arrives(theirs, OPEN)
            assert peer.proto is not None and peer.proto.connection is connection
            theirs.sendall(their_open())
            await arrives(theirs, KEEPALIVE)

            assert len(connects.attempts) == 1, 'another connection was opened beside the one in use'
            assert connects.sockets[0].fileno() == -1, 'the socket of our own attempt was left open'
            assert negotiation.received(far) == b'', 'the session ran on the connection given up'
            theirs.close()
        mine.close()
        far.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('ours', ['fails', 'succeeds', 'goes on'])
def test_a_connection_kept_after_its_open_is_not_lost_to_the_next_attempt(ours: str) -> None:
    """A collision is being resolved, our connection ends, and run() is already opening another.

    The connection held is then the only one there is, and is adopted once its OPEN is read
    (RFC 4271 6.8): the attempt in progress must not close or replace it.
    """

    async def scenario() -> None:
        first, first_far = pair()
        second, second_far = pair()
        async with running() as (peer, connects):
            connects.end(0, 'succeeds', first)
            await eventually(lambda: peer.fsm == FSM.OPENSENT, PATIENCE_SECONDS)
            connection, theirs = accepted()
            assert peer.handle_connection(connection) is None
            await arrives(theirs, OPEN)
            assert peer._contender is not None, 'the connection is held for its OPEN'

            first_far.close()
            await eventually(lambda: peer.proto is None, PATIENCE_SECONDS)
            peer._delay.reset()
            await eventually(lambda: len(connects.attempts) == 2, PATIENCE_SECONDS)

            theirs.sendall(their_open())
            await eventually(lambda: peer._contender is None, PATIENCE_SECONDS)
            connects.end(1, ours, second)

            # from the OPENs already exchanged: a KEEPALIVE next, not a second OPEN
            await arrives(theirs, KEEPALIVE)
            assert peer.proto is not None and peer.proto.connection is connection
            assert connects.sockets[1].fileno() == -1, 'the socket of our own attempt was left open'
            assert negotiation.received(second_far) == b'', 'the session ran on the connection given up'
            theirs.close()
        for sock in (second, second_far):
            sock.close()

    asyncio.run(scenario())
