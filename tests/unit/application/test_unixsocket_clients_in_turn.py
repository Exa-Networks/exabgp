"""A client is not turned away in the name of one which has just left.

The helper accepted before it read, so a client leaving and the next one arriving, seen in
one poll, had the newcomer told that another client was connected. `exabgp run --batch`
connects once a command: the refused ones were never run.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.cli_helper import Helper, received

REFUSED = b'error: another CLI client is already connected\ndone\n'


@pytest.fixture
def helper() -> Iterator[Helper]:
    helper = Helper()
    yield helper
    helper.stop()


def test_a_client_arriving_as_the_last_one_leaves_is_served(helper: Helper) -> None:
    first = helper.connect()
    first.sendall(b'one\n')
    assert helper.daemon_reads() == 'one'
    helper.daemon_says(b'done\n')
    assert received(first, b'done\n') == b'done\n'

    helper.pause()
    # what ends the poll the helper was in, so that the next one finds the two others together
    first.sendall(b'unfinished')
    first.close()
    second = helper.connect()
    second.sendall(b'two\n')
    helper.resume()

    assert helper.daemon_reads() == 'two'
    helper.daemon_says(b'done\n')
    assert received(second, b'done\n') == b'done\n'


def test_what_a_client_wrote_before_leaving_is_still_run(helper: Helper) -> None:
    first = helper.connect()
    first.sendall(b'one\n')
    assert helper.daemon_reads() == 'one'

    helper.pause()
    first.sendall(b'two\n')
    first.close()
    second = helper.connect()
    second.sendall(b'three\n')
    helper.resume()

    assert helper.daemon_reads() == 'two'
    helper.daemon_says(b'done\ndone\n')
    assert helper.daemon_runs() == 'three'


def test_a_client_is_turned_away_while_another_one_is_connected(helper: Helper) -> None:
    first = helper.connect()
    first.sendall(b'one\n')
    assert helper.daemon_reads() == 'one'
    second = helper.connect()
    assert received(second, REFUSED) == REFUSED
