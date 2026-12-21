"""Each command typed at `exabgp cli` gets its own answer, and is run once.

The connection is driven by hand: no thread is started, and the queue the command waits on
reads the socket itself, as the reader thread would have done by then. What the daemon says,
and when, is then a line of the test rather than a race.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import signal
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from queue import Queue
from unittest.mock import patch

import pytest

from exabgp.application.cli import InteractiveCLI
from exabgp.cli.persistent_connection import PersistentSocketConnection

PONG = b'{"pong": "daemon-uuid-one", "active": true}\ndone\n'
# long enough for a queue which holds an answer, and all a missing one costs the suite
NO_ANSWER_SECONDS = 0.05


class ScriptedSocket:
    """One connection to the daemon: a ping is answered, any other line is given to the test."""

    def __init__(self, daemon: ScriptedDaemon) -> None:
        self.daemon = daemon
        self.inbox: list[bytes] = []
        self.sent: list[str] = []
        self.closed = False

    def connect(self, path: str) -> None:
        return None

    def settimeout(self, timeout: float) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def sendall(self, data: bytes) -> None:
        if self.closed:
            raise BrokenPipeError(32, 'Broken pipe')
        line = data.decode()
        self.sent.append(line)
        if line.startswith('session ping'):
            # a ping is answered as it is read, before the command queued ahead of it is run
            if self.daemon.responsive:
                pong = PONG if self.daemon.acks else PONG.removesuffix(b'done\n')
                self.inbox.extend([pong, *self.daemon.late])
                self.daemon.late = []
        else:
            self.inbox.extend([*self.daemon.late, *self.daemon.answer(line)])
            self.daemon.late = []

    def recv(self, size: int) -> bytes:
        self.daemon.reading(self)
        return self.inbox.pop(0) if self.inbox else b''

    @property
    def commands(self) -> list[str]:
        return [line for line in self.sent if not line.startswith('session ping')]


class ScriptedDaemon:
    def __init__(self) -> None:
        self.sockets: list[ScriptedSocket] = []
        self.responsive = True
        self.acks = True
        self.late: list[bytes] = []  # what it has yet to say about an earlier command
        self.answer: Callable[[str], list[bytes]] = lambda line: [b'done\n']
        self.reading: Callable[[ScriptedSocket], None] = lambda connection: None

    def open(self, *args: object) -> ScriptedSocket:
        self.sockets.append(ScriptedSocket(self))
        return self.sockets[-1]


class ReadingQueue(Queue[str]):
    """The answers, read from the socket by whoever waits for one."""

    def __init__(self, daemon: ScriptedDaemon, connection: PersistentSocketConnection) -> None:
        super().__init__()
        self.daemon = daemon
        self.connection = connection

    def get(self, block: bool = True, timeout: float | None = None) -> str:
        current = self.daemon.sockets[-1]
        while current.inbox:
            self.connection._read_once(current)
        return super().get(block, NO_ANSWER_SECONDS)


RunningThread = threading.Thread  # the fixture puts the idle one in its place


class IdleThread(threading.Thread):
    def start(self) -> None:
        return None


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ScriptedDaemon]:
    scripted = ScriptedDaemon()
    previous_handler = signal.getsignal(signal.SIGUSR1)
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path))
    try:
        with (
            patch('socket.socket', scripted.open),
            patch('threading.Thread', IdleThread),
            patch('readline.get_line_buffer', return_value=''),
        ):
            yield scripted
    finally:
        signal.signal(signal.SIGUSR1, previous_handler)


@pytest.fixture
def connection(daemon: ScriptedDaemon) -> PersistentSocketConnection:
    made = PersistentSocketConnection('/fake/path')
    made.pending_responses = ReadingQueue(daemon, made)
    made.pongs = ReadingQueue(daemon, made)
    return made


def _typed(connection: PersistentSocketConnection, command: str, capsys: pytest.CaptureFixture[str]) -> str:
    """What the operator sees after typing the command."""
    with patch('atexit.register'):  # nothing to save: no line is read
        cli = InteractiveCLI(connection.send_command, history_file='/nonexistent')
    capsys.readouterr()
    cli._execute_command(command)
    # the history is the one which ranks the completions: a failure must not count for it
    recorded = cli.history_tracker._stats[command]
    print(f'recorded: {recorded.success_count} worked, {recorded.failure_count} failed')
    return capsys.readouterr().out


@pytest.mark.parametrize(
    ('answer', 'shown'),
    [
        (b'done\n', '✓ Command sent\n✓ Command accepted\nrecorded: 1 worked, 0 failed\n'),
        (
            b'{"version": "6.0.0"}\ndone\n',
            '✓ Command sent\nversion: 6.0.0\nrecorded: 1 worked, 0 failed\n',
        ),
    ],
)
def test_a_command_which_works_is_shown_as_it_was(
    daemon: ScriptedDaemon,
    connection: PersistentSocketConnection,
    capsys: pytest.CaptureFixture[str],
    answer: bytes,
    shown: str,
) -> None:
    daemon.answer = lambda line: [answer]
    assert _typed(connection, 'system version', capsys) == shown


@pytest.mark.parametrize(
    ('answer', 'reason'),
    [
        # what the daemon answers an unknown command, or a selector which matches no peer
        (b'error\n', 'Command failed'),
        (b'{"error": "shutdown in progress"}\nerror\n', 'shutdown in progress'),
    ],
)
def test_a_refused_command_is_not_shown_as_accepted(
    daemon: ScriptedDaemon,
    connection: PersistentSocketConnection,
    capsys: pytest.CaptureFixture[str],
    answer: bytes,
    reason: str,
) -> None:
    daemon.answer = lambda line: [answer]
    shown = _typed(connection, 'peer * anounce eor', capsys)
    assert shown == f'✓ Command sent\nError: {reason}\nrecorded: 0 worked, 1 failed\n'


TEARDOWN = 'peer * teardown 6 2'


def test_a_command_reported_as_failed_is_not_run_by_the_reconnect(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.sockets[0].closed = True  # the daemon went away, and the reader has yet to see it
    assert connection.send_command(TEARDOWN) == 'Error: [Errno 32] Broken pipe'
    assert connection._reconnect(max_attempts=1, retry_delay=0) is True
    assert daemon.sockets[1].commands == []


def test_a_command_refused_for_want_of_a_connection_is_not_run_later(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    connection.socket = None
    assert connection.send_command(TEARDOWN) == 'Error: Not connected'
    assert connection._reconnect(max_attempts=1, retry_delay=0) is True
    assert daemon.sockets[1].commands == []


def test_a_command_lost_with_the_connection_is_run_by_the_reconnect(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.answer = lambda line: []  # written, and the daemon went away before it answered

    def reconnect(block: bool = True, timeout: float | None = None) -> str:
        daemon.answer = lambda line: [b'{"torn": "down"}\ndone\n']
        assert connection._reconnect(max_attempts=1, retry_delay=0) is True
        return ReadingQueue.get(answers, block, timeout)

    answers = connection.pending_responses
    assert isinstance(answers, ReadingQueue)
    with patch.object(answers, 'get', reconnect):
        assert connection.send_command(TEARDOWN) == '{"torn": "down"}'
    assert daemon.sockets[1].commands == [f'{TEARDOWN}\n']


def test_a_command_typed_while_reconnecting_is_run_once(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    """The main thread sends its command while the reader waits for the new connection's pong."""
    daemon.answer = lambda line: [b'{"torn": "down"}\ndone\n']
    waiting = threading.Event()
    reconnected = threading.Event()
    answered: list[str] = []

    class Answers(ReadingQueue):
        def get(self, block: bool = True, timeout: float | None = None) -> str:
            waiting.set()
            assert reconnected.wait(5)
            return super().get(block, timeout)

    connection.pending_responses = Answers(daemon, connection)
    typed = RunningThread(target=lambda: answered.append(connection.send_command(TEARDOWN)))

    def reading(current: ScriptedSocket) -> None:
        if current is not daemon.sockets[0] and not waiting.is_set():
            typed.start()
            assert waiting.wait(5)

    daemon.reading = reading
    assert connection._reconnect(max_attempts=1, retry_delay=0) is True
    reconnected.set()
    typed.join(5)
    assert daemon.sockets[1].commands == [f'{TEARDOWN}\n']
    assert answered == ['{"torn": "down"}']


VERSION = '{"version": "6.0.0"}'


def test_the_pong_of_a_health_check_is_not_the_answer_to_a_command(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.answer = lambda line: [f'{VERSION}\ndone\n'.encode()]
    connection._send_ping()  # and the command is typed before the pong is read
    assert connection.send_command('system version') == VERSION


def test_a_ping_typed_by_the_operator_is_answered(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.answer = lambda line: [PONG]
    connection._send_ping()
    assert connection.send_command('ping') == '{"pong": "daemon-uuid-one", "active": true}'


def test_a_late_answer_is_not_given_to_the_next_command(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.answer = lambda line: []
    assert connection.send_command('rib show out') == 'Error: Timeout waiting for response'
    daemon.late = [b'{"routes": []}\ndone\n']
    daemon.answer = lambda line: [f'{VERSION}\ndone\n'.encode()]
    assert connection.send_command('system version') == VERSION
    assert connection.send_command('system version') == VERSION
    assert daemon.sockets[0].commands == ['rib show out\n', 'system version\n', 'system version\n']


def test_a_command_never_answered_does_not_cost_the_next_one_its_answer(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.answer = lambda line: []
    assert connection.send_command('session ack silence') == 'Error: Timeout waiting for response'
    daemon.answer = lambda line: [b'done\n']
    assert connection.send_command('session ack enable') == ''


def test_a_command_is_not_sent_to_a_daemon_still_busy_with_the_last_one(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.answer = lambda line: []
    daemon.responsive = False
    assert connection.send_command('rib show out') == 'Error: Timeout waiting for response'
    answer = connection.send_command(TEARDOWN)
    assert answer == 'Error: Not sent, still waiting for the answer to the previous command'
    assert daemon.sockets[0].commands == ['rib show out\n']
    # nor by a reconnection, as the operator was told it was not sent
    daemon.responsive = True
    assert connection._reconnect(max_attempts=1, retry_delay=0) is True
    assert daemon.sockets[1].commands == []
    # and the new connection owes nothing
    daemon.answer = lambda line: [f'{VERSION}\ndone\n'.encode()]
    assert connection.send_command('system version') == VERSION


@pytest.mark.parametrize(
    ('received', 'answers'),
    [
        ([b'error\n{"a": 1}\ndone\n'], ['error', '{"a": 1}']),
        ([b'{"error": "no"}\nerror\ndone\n'], ['{"error": "no"}\nerror', '']),
        ([b'{"a": 1}\ndone\nerror\n'], ['{"a": 1}', 'error']),
        # a line which ends in a marker is not one
        ([b'neighbor 192.0.2.1 is not done\nup\ndone\n'], ['neighbor 192.0.2.1 is not done\nup']),
        ([b'the last error\n', b'none\ndone\n'], ['the last error\nnone']),
        # and one can be cut anywhere
        ([b'{"a"', b': 1}\ndo', b'ne', b'\n'], ['{"a": 1}']),
        ([b'done', b'\n'], ['']),
    ],
)
def test_answers_are_told_apart_however_they_are_read(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection, received: list[bytes], answers: list[str]
) -> None:
    current = daemon.sockets[0]
    current.inbox = list(received)
    while current.inbox:
        connection._read_once(current)
    assert list(connection.pending_responses.queue) == answers


def test_the_answer_to_an_interrupted_command_is_not_given_to_the_next_one(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    daemon.answer = lambda line: []
    interrupted = patch.object(connection.pending_responses, 'get', side_effect=KeyboardInterrupt)
    with interrupted, pytest.raises(KeyboardInterrupt):
        connection.send_command('rib show out')
    daemon.late = [b'{"routes": []}\ndone\n']
    daemon.answer = lambda line: [f'{VERSION}\ndone\n'.encode()]
    assert connection.send_command('system version') == VERSION


def test_the_health_checks_leave_nothing_behind(daemon: ScriptedDaemon, connection: PersistentSocketConnection) -> None:
    for _ in range(3):
        connection._send_ping()
        while daemon.sockets[0].inbox:
            connection._read_once(daemon.sockets[0])
    assert (connection.pings_in_flight, connection.pongs.qsize(), connection.pending_responses.qsize()) == (0, 0, 0)


def test_acknowledgements_turned_off_can_be_turned_on_again(
    daemon: ScriptedDaemon, connection: PersistentSocketConnection
) -> None:
    assert connection.send_command('session ack disable') == ''
    daemon.acks = False
    daemon.answer = lambda line: []
    assert connection.send_command('peer * announce eor') == 'Error: Timeout waiting for response'
    daemon.answer = lambda line: [b'done\n']
    assert not connection.send_command('session ack enable').startswith('Error')
    assert daemon.sockets[0].commands[-1] == 'session ack enable\n'
    daemon.acks = True
    daemon.answer = lambda line: [f'{VERSION}\ndone\n'.encode()]
    assert connection.send_command('system version') == VERSION
