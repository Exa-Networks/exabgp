"""The ping which opens a connection: what is said when it fails, and who carries on.

At startup a daemon which does not answer ends the CLI. When reconnecting, it is one attempt
which failed, as a daemon being restarted takes the connection before it can answer.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Iterator
from typing import ClassVar
from unittest.mock import patch

import pytest

from exabgp.cli.persistent_connection import PersistentSocketConnection

Reply = bytes | Exception

PONG: Reply = b'{"pong": "daemon-uuid-one", "active": true}\ndone\n'
BORDER = '═' * 56


def _box(*lines: str) -> str:
    title, *rest = lines
    return '\n'.join(['', f'╔{BORDER}╗', title, f'╠{BORDER}╣', *rest, f'╚{BORDER}╝', '', ''])


PLEASE_CHECK = '║  Please check if ExaBGP is running properly.           ║'

# what the daemon does with the first ping, and what is then on stderr: a reply is what recv()
# gives, and `None` a connection closed before the ping is written
FAILURES: dict[str, tuple[Reply | None, str]] = {
    'refused': (
        None,
        _box(
            '║  ERROR: Connection rejected by daemon                  ║',
            '║  The ExaBGP daemon closed the connection.              ║',
            PLEASE_CHECK,
        ),
    ),
    'closed': (
        b'',
        _box(
            '║  ERROR: Connection closed by daemon                    ║',
            '║  The ExaBGP daemon closed the connection unexpectedly. ║',
            PLEASE_CHECK,
        ),
    ),
    'silent': (
        TimeoutError('timed out'),
        _box(
            '║  ERROR: Connection timeout                             ║',
            '║  ExaBGP daemon is not responding to commands.          ║',
            '║                                                        ║',
            '║  Possible causes:                                      ║',
            '║    • The daemon is busy or overloaded                  ║',
            '║    • The daemon crashed after accepting connection     ║',
            '║                                                        ║',
            PLEASE_CHECK,
        ),
    ),
    'reset': (
        ConnectionResetError(54, 'Connection reset by peer'),
        _box(
            '║  ERROR: Failed to communicate with ExaBGP daemon       ║',
            f'║  {"[Errno 54] Connection reset by peer":<54} ║',
        ),
    ),
}

# answers which say no: asking again would be told the same
REFUSALS: dict[str, tuple[Reply, str]] = {
    'another client': (
        b'error: another CLI client is already connected\ndone\n',
        _box(
            '║  ERROR: Connection rejected by daemon                  ║',
            f'║  {"another CLI client is already connected":<54} ║',
        ),
    ),
    'not active': (
        b'pong daemon-uuid-one active=false\ndone\n',
        _box(
            '║  ERROR: Connection not active                          ║',
            '║  The daemon rejected this CLI session.                 ║',
            '║  Please check daemon logs for details.                 ║',
        ),
    ),
}


class OneReplySocket:
    """A connection to the daemon which gives one reply, the next of `replies`, then closes."""

    replies: ClassVar[list[Reply | None]] = []

    def __init__(self, *args: object) -> None:
        self.inbox: list[Reply] = []

    def connect(self, path: str) -> None:
        return None

    def settimeout(self, timeout: float) -> None:
        return None

    def close(self) -> None:
        return None

    def sendall(self, data: bytes) -> None:
        reply = self.replies.pop(0)
        if reply is None:
            raise BrokenPipeError(32, 'Broken pipe')
        self.inbox.append(reply)

    def recv(self, size: int) -> bytes:
        reply = self.inbox.pop(0) if self.inbox else b''
        if isinstance(reply, Exception):
            raise reply
        return reply


class IdleThread(threading.Thread):
    def start(self) -> None:
        return None


@pytest.fixture
def replies() -> Iterator[list[Reply | None]]:
    previous_handler = signal.getsignal(signal.SIGUSR1)
    OneReplySocket.replies = []
    try:
        with (
            patch('socket.socket', OneReplySocket),
            patch('threading.Thread', IdleThread),
            patch('time.sleep'),
            patch('readline.get_line_buffer', return_value=''),
        ):
            yield OneReplySocket.replies
    finally:
        signal.signal(signal.SIGUSR1, previous_handler)


@pytest.mark.parametrize('case', sorted(FAILURES | REFUSALS))
def test_a_first_ping_which_fails_ends_the_cli(
    case: str, replies: list[Reply | None], capsys: pytest.CaptureFixture[str]
) -> None:
    reply, said = (FAILURES | REFUSALS)[case]
    replies.append(reply)
    with pytest.raises(SystemExit) as ending:
        PersistentSocketConnection('/fake/path')
    assert ending.value.code == 1
    assert capsys.readouterr().err == said


@pytest.mark.parametrize('case', sorted(FAILURES))
def test_a_reconnection_goes_on_after_an_attempt_which_fails(
    case: str, replies: list[Reply | None], capsys: pytest.CaptureFixture[str]
) -> None:
    replies.append(PONG)
    connection = PersistentSocketConnection('/fake/path')
    replies.extend([FAILURES[case][0], PONG])
    # the closed socket is what makes the reader reconnect
    assert connection.socket is not None
    assert connection._read_once(connection.socket) is False
    assert (connection.running, connection.reconnecting) == (True, False)
    said = capsys.readouterr().err
    assert 'Attempt 1/3... ✗ Failed: ' in said
    assert 'Attempt 2/3...✓ Connected to ExaBGP daemon' in said


@pytest.mark.parametrize('case', sorted(FAILURES))
def test_a_reconnection_which_gives_up_ends_the_cli(case: str, replies: list[Reply | None]) -> None:
    replies.append(PONG)
    connection = PersistentSocketConnection('/fake/path')
    replies.extend([FAILURES[case][0]] * 3)
    assert connection.socket is not None
    with pytest.raises(KeyboardInterrupt):  # what the signal does to the input() waiting
        connection._read_once(connection.socket)
    assert connection.running is False


@pytest.mark.parametrize('case', sorted(REFUSALS))
def test_a_reconnection_which_is_refused_ends_the_cli(
    case: str, replies: list[Reply | None], capsys: pytest.CaptureFixture[str]
) -> None:
    reply, said = REFUSALS[case]
    replies.append(PONG)
    connection = PersistentSocketConnection('/fake/path')
    replies.extend([reply, PONG])
    assert connection.socket is not None
    with pytest.raises(KeyboardInterrupt):
        connection._read_once(connection.socket)
    assert connection.running is False
    assert replies == [PONG]
    assert said in capsys.readouterr().err
