"""A helper which reads none of its answers stops being answered, a cut answer included.

Once a pipe has been full for UNREAD_ANSWERS_SECONDS with only answers waiting behind it,
they are dropped and no more are sent. A pipe can fill in the middle of a long answer: the
end of that line, first in the queue, no longer looked like an answer, so nothing was ever
dropped and the queue grew for as long as the helper ran.
"""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from exabgp.environment import Environment
from exabgp.reactor.api.processes import Processes

HELPER = 'helper'
FIRST_OCTETS = 7


@pytest.fixture
def processes(monkeypatch: pytest.MonkeyPatch) -> Iterator[Processes]:
    monkeypatch.setattr(Processes, 'UNREAD_ANSWERS_SECONDS', 0.0)
    with patch('exabgp.reactor.api.processes.getenv') as getenv, patch('exabgp.reactor.api.processes.log'):
        getenv.return_value = Environment()
        built = Processes()
        built._async_mode = True
        child = MagicMock()
        child.stdin.fileno.return_value = 7
        built._process[HELPER] = child
        built._ack[HELPER] = True
        yield built


def pipe_with_room_for(octets: int) -> Callable[[int, bytes], int]:
    """An os.write to a pipe nobody reads, which has room for `octets` more."""
    room = octets

    def write(_: int, data: bytes) -> int:
        nonlocal room
        if not room:
            raise OSError(errno.EAGAIN, 'again')
        written = min(room, len(data))
        room -= written
        return written

    return write


def flush(processes: Processes, times: int, write: Any) -> None:
    with patch('exabgp.reactor.api.processes.os.write', side_effect=write):
        for _ in range(times):
            asyncio.run(processes.flush_write_queue())


def test_the_answers_behind_a_cut_one_are_dropped(processes: Processes) -> None:
    for line in ('error: no such peer', 'error', 'done', 'done'):
        processes.write(HELPER, line)

    flush(processes, 3, pipe_with_room_for(FIRST_OCTETS))

    assert processes.get_ack(HELPER) is False
    # the end of the line which was begun is kept: without it, whatever is written next
    # would be read as part of that line
    assert list(processes._write_queue[HELPER]) == [b'error: no such peer\n'[FIRST_OCTETS:]]


def test_the_helper_is_given_up_on_once(processes: Processes) -> None:
    processes.write(HELPER, 'error: no such peer')
    processes.write(HELPER, 'error')
    write = pipe_with_room_for(FIRST_OCTETS)
    flush(processes, 3, write)
    processes.set_ack(HELPER, True)

    flush(processes, 3, write)

    assert processes.get_ack(HELPER) is True, 'nothing more was dropped, so nothing changes'


def test_a_cut_event_is_not_an_answer(processes: Processes) -> None:
    processes.write(HELPER, 'neighbor 192.0.2.1 up')
    processes.write(HELPER, 'done')

    flush(processes, 3, pipe_with_room_for(FIRST_OCTETS))

    assert processes.get_ack(HELPER) is True
    assert processes.get_queue_size(HELPER) == 2


def test_an_event_cut_after_a_cut_answer_is_not_one_either(processes: Processes) -> None:
    processes.write(HELPER, 'error: no such peer')
    processes.write(HELPER, 'neighbor 192.0.2.1 up')
    flush(processes, 1, pipe_with_room_for(FIRST_OCTETS))

    # the answer ends, and the event is cut in its turn
    flush(processes, 4, pipe_with_room_for(len('error: no such peer\n')))

    assert processes.get_ack(HELPER) is True
    assert list(processes._write_queue[HELPER]) == [b'neighbor 192.0.2.1 up\n'[FIRST_OCTETS:]]
