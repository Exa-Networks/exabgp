"""network.py

Created by Thomas Mangin on 2009-09-06.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)

Messages are read with reader_async() and written with writer_async(), both on asyncio.
writer() is the generator Incoming.notification() still uses to refuse an unconfigured peer.
"""

from __future__ import annotations

import asyncio
import random
import select
import socket
from collections.abc import Callable, Iterator
from typing import ClassVar

from exabgp.bgp.message import Message
from exabgp.bgp.message.message import MessageCode
from exabgp.bgp.message.open.capability.extended import ExtendedMessage
from exabgp.environment import getenv
from exabgp.logger import lazyformat, lazymsg, log
from exabgp.protocol.family import AFI
from exabgp.reactor.network.error import (
    LostConnection,
    NetworkError,
    NotConnected,
    NotifyError,
    TooSlowError,
    errno,
    error,
)
from exabgp.util.errstr import errstr
from exabgp.util.types import Buffer

# the type returned with an error found in the header, in place of the one it carries
UNREAD = MessageCode(0)

# from .error import *


class Connection:
    direction: ClassVar[str] = 'undefined'
    identifier: ClassVar[dict[str, int]] = {}

    # What may be held for a peer which is not reading: the rest of one message, extended or
    # not, and the short ones (End-of-RIB of each family) sent with it. A session starts
    # nothing else while something is held, so this is a limit it does not reach.
    UNSENT_BYTES_MAX: ClassVar[int] = 2 * ExtendedMessage.EXTENDED_SIZE

    def __init__(self, afi: AFI, peer: str, local: str) -> None:
        self.msg_size: int = ExtendedMessage.INITIAL_SIZE
        self.defensive: bool = getenv().debug.defensive

        self.afi: AFI = afi
        self.peer: str = peer
        self.local: str = local

        self.io: socket.socket | None = None
        self.established: bool = False
        self._wpoller: dict[socket.socket, select.poll] = {}

        # A read interrupted by its caller's deadline has already taken bytes out of the
        # kernel buffer, where they cannot be read again, so the progress it made has to
        # outlive the coroutine which made it. See _reader_async.
        self._read_buffer: bytearray | None = None
        self._read_offset_bytes: int = 0
        self._read_header: memoryview | None = None
        self._read_length_bytes: int = 0
        self._read_message_type: MessageCode = UNREAD
        # set while a read waits for the socket: the event loop watches the descriptor then,
        # and has to be told before it is closed and given to another connection
        self._read_waiting: asyncio.Future[None] | None = None

        # What was given to writer_async and the socket had no room for, sent in order by
        # _send_unsent when it has some. _sent_all is set while there is nothing.
        self._unsent: bytearray = bytearray()
        self._sent_all: asyncio.Event = asyncio.Event()
        self._sent_all.set()
        self._write_loop: asyncio.AbstractEventLoop | None = None
        # called once when the last of what was held has gone
        self.when_sent: Callable[[], None] | None = None

        self.id: int = self.identifier.get(self.direction, 1)

    def _forget_partial_read(self) -> None:
        """Drop a half read message. The bytes are gone, so nothing may resume onto them."""
        self._read_buffer = None
        self._read_offset_bytes = 0
        self._read_header = None
        self._read_length_bytes = 0
        self._read_message_type = UNREAD

    def success(self) -> int:
        identifier = self.identifier.get(self.direction, 1) + 1
        self.identifier[self.direction] = identifier
        return identifier

    # Just in case ..
    def __del__(self) -> None:
        self.close()

    def name(self) -> str:
        return f'{self.direction}-{self.id} {self.local}-{self.peer}'

    def session(self) -> str:
        return f'{self.direction}-{self.id}'

    def fd(self) -> int:
        if self.io:
            return self.io.fileno()
        # the socket is closed (fileno() == -1) or not open yet (io is None)
        return -1

    def close(self) -> None:
        # Before the guard below: closing forgets a half read message whether or not the
        # socket was already gone. _reader_async calls close() on a connection with no io,
        # and a close which sometimes leaves the state behind would have to be reasoned
        # about at every call site rather than here.
        self._forget_partial_read()

        if not self.io:
            return
        self._stop_waiting_to_read()
        self._forget_unsent()
        log.warning(lazymsg('connection.closing name={n}', n=self.name()), source=self.session())
        try:
            self.io.close()
            log.warning(lazymsg('connection.closed peer={p}', p=self.peer), source=self.session())
        except OSError as exc:
            log.warning(lazymsg('connection.close.error error={e}', e=exc), source=self.session())
        self.io = None

    def send_and_close(self, data: Buffer) -> bool:
        """Write `data` without waiting for the socket, then close it: whether all of it went.

        For the NOTIFICATION of a session ended from outside the task running it (a
        shutdown, a removal, a collision): nothing will await a write once the session is
        gone. A message this short fits in any send buffer a peer is still reading from,
        and one too full to take it belongs to a peer which would not read it anyway.
        What is still held goes first: `data` in the middle of another message would be
        read as a part of it, so it is not sent when the rest of that message can not be.
        """
        written = False
        if self.io is not None:
            try:
                if self._unsent:
                    del self._unsent[: self.io.send(self._unsent)]
                if not self._unsent:
                    written = self.io.send(data) == len(data)
            except OSError as exc:
                log.debug(lazymsg('tcp.send.unsent peer={p} error={e}', p=self.peer, e=errstr(exc)), self.session())
        self.close()
        return written

    def writing(self) -> bool:
        if self.io is None:
            return False

        poller = self._wpoller.get(self.io, None)
        if poller is None:
            poller = select.poll()
            poller.register(self.io, select.POLLOUT | select.POLLHUP | select.POLLNVAL | select.POLLERR)
            self._wpoller = {self.io: poller}

        ready = False
        for _, event in poller.poll(0):
            if event & select.POLLOUT:
                ready = True
            elif event & select.POLLHUP or event & select.POLLERR or event & select.POLLNVAL:
                self._wpoller = {}
                ready = True
        return ready

    async def _recv_with_progress(self, view: memoryview) -> int:
        """Receive into the unread part of `view`, losing nothing to a cancellation.

        The caller reads under a deadline, which can expire in the same event loop pass as
        the bytes arrive. loop.sock_recv_into takes them out of the kernel in a callback of
        its own, before this coroutine runs again, and the cancellation then discards the
        count of what was taken: the stream is cut in the middle of a message. So only the
        wait goes through the event loop. The bytes are taken here, with no await between
        taking them and the caller recording them, and a cancelled wait took none.
        """
        # ends with the data, an error or the caller's deadline: each turn waits for the socket
        while True:
            if self.io is None:
                raise NotConnected('the TCP connection was closed while reading from it')
            try:
                return self.io.recv_into(view[self._read_offset_bytes :])
            except (BlockingIOError, InterruptedError):
                await self._readable()

    async def _readable(self) -> None:
        """Wait until the socket has something to read, or is closed, without reading it."""
        assert self.io is not None, 'the caller has just tried to read from the socket'
        assert self._read_waiting is None, 'one task reads a connection'
        loop = asyncio.get_running_loop()
        waiting: asyncio.Future[None] = loop.create_future()
        loop.add_reader(self.io.fileno(), self._stop_waiting_to_read)
        self._read_waiting = waiting
        try:
            await waiting
        finally:
            # not when close() came first: the descriptor may be another connection's by now
            if self._read_waiting is waiting:
                self._stop_waiting_to_read()

    def _stop_waiting_to_read(self) -> None:
        """End the wait of _readable, and have the event loop forget the socket."""
        waiting, self._read_waiting = self._read_waiting, None
        if waiting is None or self.io is None:
            return
        waiting.get_loop().remove_reader(self.io.fileno())
        if not waiting.done():
            waiting.set_result(None)

    async def _reader_async(self, number: int) -> memoryview:
        """Read exactly 'number' bytes from socket using zero-copy buffer (async version).

        Uses recv_into() to write directly to a pre-allocated buffer,
        avoiding intermediate allocations. Returns a memoryview for zero-copy
        slicing by downstream consumers.

        NOTE: asyncio event loop properly integrates with I/O polling,
        so we don't need manual polling or busy-waiting. The event loop
        handles yielding control automatically while waiting for data.
        """
        if not self.io:
            self.close()
            raise NotConnected('Trying to read on a closed TCP connection')
        if number == 0:
            return memoryview(b'')

        # The caller reads under a deadline and cancels this coroutine when it expires.
        # recv_into has already removed whatever it read from the kernel buffer, so
        # letting the frame take the partial buffer with it loses those bytes for good and
        # the next read parses the middle of a message as a header. Keep the progress on
        # the connection and resume onto it instead.
        assert self._read_buffer is None or len(self._read_buffer) == number, (
            'a resumed read must ask for the size it was interrupted at, one read at a time'
        )
        if self._read_buffer is None:
            self._read_buffer = bytearray(number)
            self._read_offset_bytes = 0
        view = memoryview(self._read_buffer)

        while self._read_offset_bytes < number:
            try:
                # nothing is awaited between the bytes being taken and being counted below
                nbytes = await self._recv_with_progress(view)

                if not nbytes:
                    self.close()
                    log.warning(
                        lazymsg('tcp.session.lost name={n} peer={p}', n=self.name(), p=self.peer), self.session()
                    )
                    raise LostConnection('the TCP connection was closed by the remote end')

                self._read_offset_bytes += nbytes

            except TimeoutError as exc:
                self.close()
                log.warning(lazymsg('tcp.timeout name={n} peer={p}', n=self.name(), p=self.peer), self.session())
                raise TooSlowError(f'Timeout while reading data from the network ({errstr(exc)})') from None
            except OSError as exc:
                if exc.args[0] in error.fatal:
                    self.close()
                    raise LostConnection(f'issue reading on the socket: {errstr(exc)}') from None
                else:
                    log.critical(
                        lazymsg('tcp.read.error name={n} peer={p}', n=self.name(), p=self.peer), self.session()
                    )
                    raise NetworkError(f'Problem while reading data from the network ({errstr(exc)})') from None

        # Complete: hand the buffer to the caller and stop owning it, so the next read
        # allocates its own rather than resuming onto a message already delivered.
        assert self._read_offset_bytes == number, 'a completed read consumed exactly what it asked for'
        self._read_buffer = None
        self._read_offset_bytes = 0

        log.debug(lazyformat('received TCP payload', bytes(view)), self.session())
        return view

    def writer(self, data: Buffer) -> Iterator[bool]:
        if not self.io:
            # Connection already closed - nothing to write. Return True to signal
            # completion immediately, allowing the caller to proceed with cleanup.
            yield True
            return
        while not self.writing():
            yield False
        log.debug(lazyformat('sending TCP payload', data), self.session())
        # The first while is here to setup the try/catch block once as it is very expensive
        while True:
            try:
                while True:
                    if self.defensive and random.randint(0, 2):
                        raise OSError(errno.EAGAIN, 'raising network error on purpose')

                    # we can not use sendall as in case of network buffer filling
                    # it does raise and does not let you know how much was sent
                    number = self.io.send(data)
                    if not number:
                        self.close()
                        log.warning(
                            lazymsg('tcp.connection.lost name={n} peer={p}', n=self.name(), p=self.peer), self.session()
                        )
                        raise LostConnection('lost the TCP connection')

                    data = data[number:]
                    if not data:
                        yield True
                        return
                    yield False
            except OSError as exc:
                if exc.args[0] in error.block:
                    log.debug(
                        lazymsg(
                            'tcp.blocking.write name={n} peer={p} error={e}', n=self.name(), p=self.peer, e=errstr(exc)
                        ),
                        self.session(),
                    )
                    yield False
                elif exc.errno == errno.EPIPE:
                    # The TCP connection is gone.
                    self.close()
                    raise NetworkError('Broken TCP connection') from None
                elif exc.args[0] in error.fatal:
                    self.close()
                    log.critical(
                        lazymsg(
                            'tcp.send.error name={n} peer={p} error={e}', n=self.name(), p=self.peer, e=errstr(exc)
                        ),
                        self.session(),
                    )
                    raise NetworkError(f'Problem while writing data to the network ({errstr(exc)})') from None
                # what error could it be !
                else:
                    log.critical(
                        lazymsg('tcp.write.error name={n} peer={p}', n=self.name(), p=self.peer), self.session()
                    )
                    yield False

    async def writer_async(self, data: Buffer) -> None:
        """Send `data`, holding what the socket has no room for instead of waiting for it.

        A peer which is slow to read, or busy sending to us, fills the socket. Waiting here
        stopped the session from reading, so two peers sending a table to each other each
        waited for the other for ever, and neither the hold timer nor a teardown could end
        it. The event loop sends what is held, in the order it was given, while the session
        goes on. The session asks unsent() before it starts sending anything more.
        """
        if not self.io:
            return

        log.debug(lazyformat('sending TCP payload', data), self.session())

        if self._unsent and len(self._unsent) + len(data) > self.UNSENT_BYTES_MAX:
            await self._sent_all.wait()
            if self.io is None:
                raise NotConnected('the TCP connection was closed while writing to it')

        # behind what is held, never in the middle of it
        if self._unsent:
            self._unsent += data
            return

        try:
            sent = self._send_now(data)
        except OSError as exc:
            raise self._write_failed(exc) from None

        if sent < len(data):
            self._hold(memoryview(data)[sent:])

    def unsent(self) -> bool:
        """Whether something written is still held, the peer not reading fast enough."""
        return bool(self._unsent)

    async def all_sent(self) -> None:
        """Wait until nothing written is held any more: it was sent, or the connection closed."""
        await self._sent_all.wait()

    def _send_now(self, data: Buffer | bytearray) -> int:
        """Send what the socket has room for, and return how much that was."""
        assert self.io is not None, 'the caller checked the socket'
        try:
            return self.io.send(data)
        except (BlockingIOError, InterruptedError) as exc:
            log.debug(
                lazymsg('tcp.blocking.write name={n} peer={p} error={e}', n=self.name(), p=self.peer, e=errstr(exc)),
                self.session(),
            )
            return 0

    def _hold(self, data: Buffer) -> None:
        """Keep `data` and have the event loop send it when the socket has room."""
        assert self.io is not None, 'only what an open socket refused is held'
        assert not self._unsent, 'what is written behind something held is added to it'
        self._unsent += data
        self._sent_all.clear()
        self._write_loop = asyncio.get_running_loop()
        self._write_loop.add_writer(self.io.fileno(), self._send_unsent)

    def _send_unsent(self) -> None:
        """Send what the socket now takes of what is held. Called by the event loop."""
        if self.io is None:
            return
        try:
            del self._unsent[: self._send_now(self._unsent)]
        except OSError as exc:
            # nobody awaits this: closing ends the read in progress, which ends the session
            self._write_failed(exc)
            self.close()
            return
        if self._unsent:
            return
        self._forget_unsent()
        if self.when_sent is not None:
            self.when_sent()

    def _forget_unsent(self) -> None:
        """Drop what is held, if anything, and have the event loop forget the socket."""
        self._unsent.clear()
        loop, self._write_loop = self._write_loop, None
        if loop is not None and self.io is not None:
            loop.remove_writer(self.io.fileno())
        self._sent_all.set()

    def _write_failed(self, exc: OSError) -> NetworkError:
        """Close the connection if it is lost, and return what the writer is to raise."""
        if exc.errno == errno.EPIPE:
            # The TCP connection is gone
            self.close()
            return NetworkError('Broken TCP connection')
        if exc.args[0] in error.fatal:
            self.close()
            log.critical(
                lazymsg('tcp.send.error name={n} peer={p} error={e}', n=self.name(), p=self.peer, e=errstr(exc)),
                self.session(),
            )
        else:
            log.critical(lazymsg('tcp.write.error name={n} peer={p}', n=self.name(), p=self.peer), self.session())
        return NetworkError(f'Problem while writing data to the network ({errstr(exc)})')

    async def reader_async(self) -> tuple[int, MessageCode, Buffer, Buffer, NotifyError | None]:
        """Read BGP message header and body with zero-copy buffers (async version).

        Uses asyncio for I/O operations with recv_into() for zero-copy reads.
        Returns memoryview for header and body to enable zero-copy slicing
        by downstream message parsers.

        Returns: (length, msg_type, header, body, error)
        """
        # The header is kept across a cancelled read for the same reason the partial buffer
        # inside _reader_async is. Without it, a deadline expiring between the header read
        # and the body read starts over, and the body is parsed as though it were a header.
        # The error returns below happen before the header is stored: each one ends the
        # session, so there is nothing left to resume.
        if self._read_header is None:
            # Read BGP header (19 bytes)
            header = await self._reader_async(Message.HEADER_LEN)

            if header[:16] != Message.MARKER:
                report = 'The packet received does not contain a BGP marker'
                return 0, UNREAD, header, memoryview(b''), NotifyError(1, 1, report)

            msg = Message.CODE.of(header[18])
            length = int.from_bytes(header[16:18], 'big')

            if length < Message.HEADER_LEN or length > self.msg_size:
                report = f'{Message.CODE.name(msg)} has an invalid message length of {length}'
                return length, UNREAD, header, memoryview(b''), NotifyError(1, 2, report, bytes(header[16:18]))

            if Message.header_refuses(msg, length):
                # RFC 4271 6.1: the Data field MUST contain the erroneous Length field
                report = f'{Message.CODE.name(msg)} has an invalid message length of {length}'
                return length, UNREAD, header, memoryview(b''), NotifyError(1, 2, report, bytes(header[16:18]))

            if length == Message.HEADER_LEN:
                return length, msg, header, memoryview(b''), None

            self._read_header = header
            self._read_length_bytes = length
            self._read_message_type = msg

        header = self._read_header
        length = self._read_length_bytes
        msg = self._read_message_type
        number = length - Message.HEADER_LEN
        assert number > 0, 'a message with no body is returned before the header is stored'

        # Read body
        body = await self._reader_async(number)

        self._read_header = None
        self._read_length_bytes = 0
        self._read_message_type = UNREAD

        return length, msg, header, body, None
