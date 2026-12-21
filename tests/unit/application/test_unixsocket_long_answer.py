"""An answer reaches the client whole, however long it is, and as fast as it is read."""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest

from tests.cli_helper import Helper, received

SEND_BUFFER = 8192
# more than the buffer holds, whatever the system makes of its size
LONG_LINE = b'[' + b'x' * (4 * SEND_BUFFER) + b']\n'
# an answer of about 2 MB, and the time a client which prints it may stop reading for
MANY = 60_000
BEHIND = 1.0


@pytest.fixture
def helper() -> Iterator[Helper]:
    helper = Helper()
    yield helper
    helper.stop()


def test_a_line_longer_than_the_socket_buffer_is_not_cut(helper: Helper) -> None:
    # the rest of a line was dropped once send() had taken the start of it
    client = helper.connect(send_buffer=SEND_BUFFER)
    client.sendall(b'rib show out\n')
    assert helper.daemon_reads() == 'rib show out'
    helper.daemon_says(LONG_LINE + b'done\n')

    answer = received(client, b'done\n')
    assert len(answer) == len(LONG_LINE + b'done\n')
    assert answer == LONG_LINE + b'done\n'


def test_an_answer_goes_on_as_soon_as_the_client_reads(helper: Helper) -> None:
    # once the client had fallen behind, its answer was handed to it one read a second
    client = helper.connect(send_buffer=SEND_BUFFER)
    client.sendall(b'rib show out\n')
    assert helper.daemon_reads() == 'rib show out'
    answer = b'route 10.0.0.0/24 next-hop 192.0.2.1\n' * MANY + b'done\n'
    helper.daemon_says(answer)  # returns once the helper has it: the daemon is waited for no more
    time.sleep(BEHIND)

    assert received(client, b'done\n', timeout=BEHIND * 4) == answer


def test_every_client_is_sent_its_answer_as_it_reads() -> None:
    helper = Helper(multi_client=True)
    try:
        client = helper.connect(send_buffer=SEND_BUFFER)
        client.sendall(b'rib show out\n')
        assert helper.daemon_reads() == 'rib show out'
        answer = b'route 10.0.0.0/24 next-hop 192.0.2.1\n' * MANY + b'done\n'
        helper.daemon_says(answer)
        time.sleep(BEHIND)

        assert received(client, b'done\n', timeout=BEHIND * 4) == answer
    finally:
        helper.stop()
