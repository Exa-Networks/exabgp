"""Each answer goes to the client which asked for it, and to no other.

What the daemon said went to whoever was connected, or in multi client mode to whoever had
asked last. A client which left before its answer came (Ctrl-C on a long `rib show`) had it
delivered to the next one, whose own first answer then ended at the `done` of the other.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator

import pytest

from exabgp.application.unixsocket import HELD_SIZE, QUIET_ROUND_TRIPS
from tests.cli_helper import PING, PONG, Helper, received

SETTLE = 0.3
SILENCE = 0.5
CLI_PATIENCE = 0.5
LONG_SILENCE = 1.5
LONG = b'the first client asked for this\n' * 40_000 + b'done\n'


@pytest.fixture
def helper() -> Iterator[Helper]:
    helper = Helper()
    yield helper
    helper.stop()


@pytest.fixture
def multi() -> Iterator[Helper]:
    helper = Helper(multi_client=True)
    yield helper
    helper.stop()


def leaves(helper: Helper, command: str) -> None:
    """A client which asks, and does not wait for the answer."""
    client = helper.connect()
    client.sendall(f'{command}\n'.encode())
    assert helper.daemon_reads() == command
    client.close()
    time.sleep(SETTLE)


@pytest.mark.parametrize('kind', ['helper', 'multi'])
def test_an_answer_still_to_come_is_not_the_next_clients(kind: str, request: pytest.FixtureRequest) -> None:
    helper = request.getfixturevalue(kind)
    leaves(helper, 'rib show out')
    second = helper.connect()
    second.sendall(b'peer show\n')

    helper.daemon_says(b'a route\nanother\ndone\n')
    assert helper.daemon_runs() == 'peer show'
    helper.daemon_says(b'{"peer": 1}\ndone\n')
    assert received(second, b'done\n') == b'{"peer": 1}\ndone\n'
    assert received(second, b'\0', timeout=SILENCE) == b''


def test_what_a_client_had_not_read_is_not_the_next_clients(helper: Helper) -> None:
    first = helper.connect()
    first.sendall(b'rib show out\n')
    assert helper.daemon_reads() == 'rib show out'
    helper.daemon_says(LONG)
    time.sleep(SETTLE)
    first.close()

    second = helper.connect()
    second.sendall(b'peer show\n')
    assert helper.daemon_reads() == 'peer show'
    helper.daemon_says(b'{"peer": 1}\ndone\n')
    assert received(second, b'done\n') == b'{"peer": 1}\ndone\n'


def test_two_clients_asking_together_each_get_their_own(multi: Helper) -> None:
    first, second = multi.connect(), multi.connect()
    first.sendall(b'one\n')
    assert multi.daemon_reads() == 'one'
    second.sendall(b'two\n')

    multi.daemon_says(b'answer one\ndone\n')
    assert multi.daemon_runs() == 'two'
    multi.daemon_says(b'answer two\ndone\n')
    assert received(first, b'done\n') == b'answer one\ndone\n'
    assert received(second, b'done\n') == b'answer two\ndone\n'


def test_the_helpers_own_acknowledgement_is_not_a_clients() -> None:
    """The daemon took more than the second the helper waits to answer `session ack enable`."""
    helper = Helper(acknowledged=False)
    try:
        client = helper.connect()
        client.sendall(b'peer show\n')
        helper.daemon_says(b'done\n')
        assert helper.daemon_runs() == 'peer show'
        helper.daemon_says(b'{"peer": 1}\ndone\n')
        assert received(client, b'done\n') == b'{"peer": 1}\ndone\n'
    finally:
        helper.stop()


@pytest.mark.parametrize('off', ['session ack disable', 'session ack silence', 'disable-ack', 'text silence-ack'])
def test_without_acknowledgements_every_client_still_gets_its_lines(helper: Helper, off: str) -> None:
    first = helper.connect()
    first.sendall(f'{off}\n'.encode())
    assert helper.daemon_reads() == off
    if 'disable' in off:
        helper.daemon_says(b'done\n')
        assert received(first, b'done\n') == b'done\n'
    first.sendall(b'peer show\n')
    assert helper.daemon_reads() == 'peer show'
    helper.daemon_says(b'{"peer": 1}\n')
    assert received(first, b'\n') == b'{"peer": 1}\n'
    first.close()
    time.sleep(SETTLE)

    second = helper.connect()
    second.sendall(b'peer show\n')
    assert helper.daemon_reads() == 'peer show'
    helper.daemon_says(b'{"peer": 2}\n')
    assert received(second, b'\n', timeout=1.0) == b'{"peer": 2}\n'

    second.sendall(b'session ack enable\n')
    assert helper.daemon_reads() == 'session ack enable'
    helper.daemon_says(b'done\n')
    assert received(second, b'done\n') == b'done\n'


def test_an_answer_whose_end_never_comes_does_not_keep_the_next_client(helper: Helper) -> None:
    # the daemon stops acknowledging by itself when a helper does not read: no command says so
    leaves(helper, 'peer show')
    helper.daemon_says(b'{"peer": 1}\n')
    second = helper.connect()
    second.sendall(b'peer show\n')

    # each pong is all there is to its answer
    for _ in range(1 + QUIET_ROUND_TRIPS):
        assert helper.daemon_reads() == PING
        helper.daemon_says(PONG)
    assert helper.daemon_reads() == 'peer show'
    helper.daemon_says(b'{"peer": 2}\n')
    assert received(second, b'\n') == b'{"peer": 2}\n'


def test_a_long_silence_is_not_the_end_of_an_answer(helper: Helper) -> None:
    leaves(helper, 'rib show out')
    second = helper.connect()
    second.sendall(b'peer show\n')
    assert helper.daemon_reads() == PING
    # it is asked once, and is busy: nothing else is sent, nor given to the client
    assert helper.daemon_is_given_nothing(LONG_SILENCE)

    # the pong is said as the ping is read, ahead of what was still to run
    helper.daemon_says(PONG + b'done\n' + b'a route\ndone\n')
    for _ in range(1 + QUIET_ROUND_TRIPS):
        # something was said since the first of these was sent, so it does not count
        assert helper.daemon_reads() == PING
        helper.daemon_says(PONG + b'done\n')
    assert helper.daemon_reads() == 'peer show'
    helper.daemon_says(b'{"peer": 2}\ndone\n')
    assert received(second, b'done\n') == b'{"peer": 2}\ndone\n'


def test_a_daemon_still_answering_is_asked_again(helper: Helper) -> None:
    leaves(helper, 'rib show out')
    second = helper.connect()
    second.sendall(b'peer show\n')
    assert helper.daemon_reads() == PING
    helper.daemon_says(PONG + b'done\n')
    assert helper.daemon_reads() == PING
    helper.daemon_says(b'a route\n' + PONG + b'done\n')
    for _ in range(QUIET_ROUND_TRIPS):
        assert helper.daemon_reads() == PING
        helper.daemon_says(PONG + b'done\n')
    assert helper.daemon_reads() == 'peer show'
    helper.daemon_says(b'{"peer": 2}\ndone\n')
    assert received(second, b'done\n') == b'{"peer": 2}\ndone\n'


def test_a_text_ping_of_a_client_is_not_taken_for_ours(helper: Helper) -> None:
    first = helper.connect()
    first.sendall(b'session ping text\n')
    assert helper.daemon_reads() == PING
    helper.daemon_says(PONG + b'done\n')
    assert received(first, b'done\n') == PONG + b'done\n'
    first.sendall(b'rib show out\n')
    assert helper.daemon_reads() == 'rib show out'
    first.close()
    time.sleep(SETTLE)

    second = helper.connect()
    second.sendall(b'peer show\n')
    for _ in range(1 + QUIET_ROUND_TRIPS):
        assert helper.daemon_reads() == PING
        helper.daemon_says(PONG + b'done\n')
    assert helper.daemon_reads() == 'peer show'


def test_what_a_client_asked_before_it_left_is_run_in_its_turn(helper: Helper) -> None:
    leaves(helper, 'rib show out')
    second = helper.connect()
    second.sendall(b'peer * teardown 6\npeer * announce eor\n')
    second.close()
    time.sleep(SETTLE)
    # with nobody connected any more
    helper.daemon_says(b'a route\ndone\n')
    assert [helper.daemon_runs(), helper.daemon_reads()] == ['peer * teardown 6', 'peer * announce eor']
    third = helper.connect()
    third.sendall(b'peer show\n')
    helper.daemon_says(b'done\ndone\n')
    assert helper.daemon_runs() == 'peer show'
    helper.daemon_says(b'{"peer": 3}\ndone\n')
    assert received(third, b'done\n') == b'{"peer": 3}\ndone\n'


def test_a_client_which_keeps_asking_does_not_keep_the_others_waiting(multi: Helper) -> None:
    busy, other = multi.connect(), multi.connect()
    busy.sendall(b'one\n')
    assert multi.daemon_reads() == 'one'
    other.sendall(b'other\n')
    time.sleep(SETTLE)
    busy.sendall(b'two\n')
    time.sleep(SETTLE)
    multi.daemon_says(b'done\n')
    assert multi.daemon_runs() == 'other'
    multi.daemon_says(b'done\n')
    assert multi.daemon_runs() == 'two'


def test_a_client_is_answered_before_exabgp_cli_gives_up(helper: Helper) -> None:
    leaves(helper, 'peer show')  # and this is never answered
    second = helper.connect()
    since = time.monotonic()
    second.sendall(b'session ping 7f1c 1\n')
    assert helper.daemon_runs() == 'session ping 7f1c 1'
    assert time.monotonic() - since < CLI_PATIENCE


def test_what_waits_for_its_turn_is_bounded(multi: Helper) -> None:
    first, second = multi.connect(), multi.connect()
    first.sendall(b'one\n')
    assert multi.daemon_reads() == 'one'
    second.setblocking(False)
    command, sent = b'peer show\n' * 1000, 0
    deadline = time.monotonic() + SETTLE * 10
    while time.monotonic() < deadline and sent < 4 * HELD_SIZE:
        with contextlib.suppress(BlockingIOError):
            sent += second.send(command)
    # what the helper keeps, and what the system does between the two
    assert HELD_SIZE <= sent < 2 * HELD_SIZE


def test_a_reset_takes_the_answers_it_cancelled_with_it(helper: Helper) -> None:
    # `session reset` drops the commands of the service which have not run: they are not answered
    first = helper.connect()
    first.sendall(b'rib show out\nsession reset\n')
    assert [helper.daemon_reads(), helper.daemon_reads()] == ['rib show out', 'session reset']
    helper.daemon_says(b'{"status": "asynchronous queue cleared"}\ndone\n')
    assert received(first, b'done\n') == b'{"status": "asynchronous queue cleared"}\ndone\n'
    first.close()
    time.sleep(SETTLE)

    second = helper.connect()
    second.sendall(b'peer show\n')
    assert helper.daemon_reads() == 'peer show'
    helper.daemon_says(b'{"peer": 1}\ndone\n')
    assert received(second, b'done\n', timeout=1.0) == b'{"peer": 1}\ndone\n'
