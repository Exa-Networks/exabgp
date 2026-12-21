"""A peer which does not read what it is sent must hold back the sending, and nothing else.

Writing used to wait for the peer to make room, in the loop which also reads from it, checks
the hold timer and acts on a teardown. Two peers sending a table to each other each waited
for the other to read, for ever, and a peer which had hung was never dropped.

What the socket has no room for is now held by the Connection, which sends it as room comes.
The tests below are about what must not change with it: every octet goes once and in order,
no message is cut by another, and what is held is bounded.
"""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import Iterator
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message import Message, Notify
from exabgp.bgp.neighbor.capability import GracefulRestartConfig
from exabgp.reactor.network.connection import Connection
from exabgp.reactor.network.error import NetworkError
from exabgp.rib import RIB
from tests.session_pair import SOCKET_BUFFER_BYTES, Pair, announce, drain, eventually, make_peer, make_route
from tests.wire_reader import loopback_connection

# several times what two socket buffers hold
ROUTES = 1000

UPDATE = Message.CODE.UPDATE.value
NOTIFICATION = Message.CODE.NOTIFICATION.value


@pytest.fixture(autouse=True)
def own_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


@pytest.fixture
def ends() -> Iterator[tuple[Connection, socket.socket]]:
    """A Connection with small buffers, and the socket of the peer, which reads nothing by itself."""
    ours, theirs = socket.socketpair()
    for sock in (ours, theirs):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUFFER_BYTES)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER_BYTES)
    theirs.setblocking(False)
    connection = loopback_connection(ours)
    yield connection, theirs
    connection.close()
    theirs.close()


def message(number: int, size: int = 4096) -> bytes:
    """An UPDATE sized message whose body names it, so that a missing or misplaced one shows."""
    body = number.to_bytes(4, 'big') * ((size - Message.HEADER_LEN) // 4)
    return Message.MARKER + (Message.HEADER_LEN + len(body)).to_bytes(2, 'big') + bytes([UPDATE]) + body


async def fill(connection: Connection, first: int = 0) -> list[bytes]:
    """Write messages until one is held, and return them."""
    sent = []
    # bounded: the buffers of the socket pair hold far less than this many messages
    for number in range(first, first + 1000):
        sent.append(message(number))
        await connection.writer_async(sent[-1])
        if connection.unsent():
            return sent
    raise AssertionError('the socket never filled')


def whole_messages(data: bytes) -> list[tuple[int, bytes]]:
    """The messages received, leaving out one cut by the end of the connection."""
    found = []
    while len(data) >= Message.HEADER_LEN:
        assert data[:16] == Message.MARKER, 'a message was cut by another'
        length = int.from_bytes(data[16:18], 'big')
        if len(data) < length:
            break
        found.append((data[18], data[Message.HEADER_LEN : length]))
        data = data[length:]
    return found


# --- the connection --------------------------------------------------------------------


def test_what_is_held_is_sent_once_and_in_order(ends: tuple[Connection, socket.socket]) -> None:
    connection, theirs = ends

    async def scenario() -> tuple[bytes, bytes]:
        sent = await fill(connection)
        # written behind what is held, a short one included: it must not overtake
        for number, size in ((5001, 23), (5002, 4096), (5003, 27)):
            sent.append(message(number, size))
            await connection.writer_async(sent[-1])
        reading = asyncio.create_task(drain(theirs, 0.3))
        await asyncio.wait_for(connection.all_sent(), 2)
        sent.append(message(6000))
        await connection.writer_async(sent[-1])
        return b''.join(sent), await reading

    sent, got = asyncio.run(scenario())
    assert got == sent


def test_what_is_held_is_bounded(ends: tuple[Connection, socket.socket]) -> None:
    """Past the limit a writer waits, as it always did, rather than have the memory grow."""
    connection, theirs = ends

    async def scenario() -> tuple[bytes, bytes]:
        written: list[bytes] = []
        held: list[int] = []

        async def write() -> None:
            for number in range(200):
                await connection.writer_async(message(number))
                written.append(message(number))
                held.append(len(connection._unsent))

        writing = asyncio.create_task(write())
        await asyncio.sleep(0.1)
        assert not writing.done(), 'nothing limits what is held'
        assert len(connection._unsent) <= Connection.UNSENT_BYTES_MAX
        reading = asyncio.create_task(drain(theirs, 1))
        await asyncio.wait_for(writing, 2)
        assert max(held) <= Connection.UNSENT_BYTES_MAX
        return b''.join(written), await reading

    sent, got = asyncio.run(scenario())
    assert got == sent


@pytest.mark.parametrize('reads', [False, True])
def test_the_cease_of_a_session_ended_from_outside_never_lands_inside_a_message(
    ends: tuple[Connection, socket.socket], reads: bool
) -> None:
    """send_and_close does not wait: the Cease goes behind the message being sent, or not at all."""
    connection, theirs = ends
    cease = message(9999, 23)

    async def scenario() -> tuple[list[bytes], bool, bytes]:
        sent = await fill(connection)
        got = b''
        if reads:
            # make room without the event loop having had a turn to use it
            got = theirs.recv(1 << 20)
        told = connection.send_and_close(cease)
        return sent, told, got + await drain(theirs, 1)

    sent, told, got = asyncio.run(scenario())
    assert told is reads
    if reads:
        assert got == b''.join(sent) + cease
    else:
        assert b''.join(sent).startswith(got), 'something followed a message which was not whole'


def test_a_connection_lost_while_something_is_held_ends_the_read(ends: tuple[Connection, socket.socket]) -> None:
    """Nobody awaits the event loop's own writes, so their failure must reach the reader."""
    connection, theirs = ends

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        await fill(connection)
        assert connection.io is not None
        descriptor = connection.io.fileno()
        reading = asyncio.create_task(connection.reader_async())
        await asyncio.sleep(0)
        theirs.close()
        with pytest.raises(NetworkError):
            await asyncio.wait_for(reading, 1)
        assert not connection.unsent(), 'a lost connection still holds what it could not send'
        assert not loop.remove_writer(descriptor), 'the closed descriptor was still watched'
        await asyncio.wait_for(connection.all_sent(), 1)

    asyncio.run(scenario())


# --- the session -----------------------------------------------------------------------


def received(*peers: Any) -> list[int]:
    return [peer.stats['receive-prefixes'] for peer in peers]


def test_two_peers_sending_to_each_other_at_once_both_get_every_route() -> None:
    async def scenario() -> list[int]:
        one, two = make_peer(1), make_peer(2)
        announce(one, ROUTES, 10)
        announce(two, ROUTES, 11)
        async with Pair(one, two):
            await eventually(lambda: received(one, two) == [ROUTES, ROUTES], 30)
            return received(one, two)

    assert asyncio.run(scenario()) == [ROUTES, ROUTES]


async def blocked(hold: int = 180, configure: Any = None) -> tuple[Any, Pair, socket.socket]:
    """A peer whose session has something held, the other side having stopped reading."""
    one, two = make_peer(1, hold, configure), make_peer(2, hold, configure)
    pair = await Pair(one, two).__aenter__()
    theirs = await pair.hang()
    announce(one, ROUTES)
    await eventually(lambda: one.proto.unsent(), 10)
    return one, pair, theirs


def test_a_peer_which_hung_is_dropped_when_the_hold_timer_expires() -> None:
    async def scenario() -> None:
        _one, pair, _ = await blocked(hold=3)
        done, _ = await asyncio.wait([pair.tasks[0]], timeout=8)
        await pair.__aexit__()
        assert done, 'the hold timer did not end the session'

    asyncio.run(scenario())


def test_a_teardown_ends_the_session_of_a_peer_which_hung() -> None:
    async def scenario() -> list[tuple[int, bytes]]:
        one, pair, theirs = await blocked()
        one.teardown(Notify(6, 4))
        done, _ = await asyncio.wait([pair.tasks[0]], timeout=3)
        got = await drain(theirs, 1)
        await pair.__aexit__()
        assert done, 'the teardown did not end the session'
        return whole_messages(got)

    kinds = {kind for kind, _ in asyncio.run(scenario())}
    assert UPDATE in kinds
    assert NOTIFICATION not in kinds, 'the message being sent was not finished: a Cease can not follow it'


def test_a_peer_slow_to_read_gets_the_cease_behind_a_whole_message() -> None:
    async def scenario() -> list[tuple[int, bytes]]:
        one, pair, theirs = await blocked()
        one.teardown(Notify(6, 4))
        got = await drain(theirs, 3)
        await asyncio.wait([pair.tasks[0]], timeout=1)
        await pair.__aexit__()
        received = whole_messages(got)
        assert sum(Message.HEADER_LEN + len(body) for _, body in received) == len(got), 'a message was cut'
        return received

    received = asyncio.run(scenario())
    assert received[-1] == (NOTIFICATION, bytes([6, 4]))
    assert {kind for kind, _ in received[:-1]} <= {UPDATE, Message.CODE.KEEPALIVE.value}


def test_a_session_closed_for_a_graceful_restart_finishes_its_message() -> None:
    """It is closed without a NOTIFICATION, and must not leave a message cut either."""

    def graceful(configured: Any) -> None:
        configured.capability.graceful_restart = GracefulRestartConfig.with_time(120)

    async def scenario() -> bytes:
        one, pair, theirs = await blocked(configure=graceful)
        one.reestablish()
        got = await drain(theirs, 3)
        await pair.__aexit__()
        return got

    got = asyncio.run(scenario())
    received = whole_messages(got)
    assert sum(Message.HEADER_LEN + len(body) for _, body in received) == len(got), 'a message was cut'
    assert NOTIFICATION not in {kind for kind, _ in received}


def test_a_reload_is_applied_while_the_peer_does_not_read() -> None:
    async def scenario() -> None:
        one, pair, theirs = await blocked()
        reloaded = make_peer(1).neighbor
        reloaded.rib = one.neighbor.rib
        reloaded.routes = [make_route(0, base=99)]
        one.reconfigure(reloaded)
        await eventually(lambda: one._neighbor is None, 2)
        assert one.proto.unsent(), 'the peer read something: the test proves nothing'
        assert one.fsm == FSM.ESTABLISHED
        # and the route of the new configuration goes once the peer reads
        got = b''
        for _ in range(60):
            got += await drain(theirs, 0.5)
            if any(b'\x18\x63\x00\x00' in body for _, body in whole_messages(got)):
                break
        else:
            raise AssertionError('the route of the reloaded configuration was never sent')
        await pair.__aexit__()

    asyncio.run(scenario())


def test_a_flush_is_not_reported_while_something_is_held() -> None:
    """A helper which used `sync` is answered once its routes have gone, not when they are held."""

    async def scenario() -> None:
        one, pair, theirs = await blocked()
        flushed = one.neighbor.rib.outgoing.register_flush_callback()
        await asyncio.sleep(0.5)
        assert one.proto.unsent()
        assert not flushed.is_set(), 'reported as sent to a peer which reads nothing'
        reading = asyncio.create_task(drain(theirs, 40))
        await asyncio.wait_for(flushed.wait(), 40)
        assert one.stats['send-update'] >= ROUTES
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
        await pair.__aexit__()

    asyncio.run(scenario())
