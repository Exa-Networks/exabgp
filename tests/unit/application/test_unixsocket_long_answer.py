"""An answer reaches the client whole, however long its lines are."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.cli_helper import Helper, received

SEND_BUFFER = 8192
# more than the buffer holds, whatever the system makes of its size
LONG_LINE = b'[' + b'x' * (4 * SEND_BUFFER) + b']\n'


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
