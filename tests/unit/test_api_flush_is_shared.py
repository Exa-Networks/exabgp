"""A helper with many lines waiting does not keep the others from theirs.

One flush wrote ten lines in all, to the helpers in turn, and always began with the same one.
While that one had ten lines waiting at each flush, nothing was written to any other: the
answers they waited for stayed queued, with room in their pipes.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from exabgp.environment import Environment
from exabgp.reactor.api.processes import Processes


@pytest.fixture
def processes() -> Iterator[Processes]:
    with patch('exabgp.reactor.api.processes.getenv') as getenv, patch('exabgp.reactor.api.processes.log'):
        getenv.return_value = Environment()
        built = Processes()
        built._async_mode = True
        yield built


@pytest.fixture
def pipes() -> Iterator[Any]:
    opened: list[int] = []

    def make() -> tuple[int, int]:
        read_fd, write_fd = os.pipe()
        # an answer which was not written fails the test rather than blocking it
        os.set_blocking(read_fd, False)
        opened.extend((read_fd, write_fd))
        return read_fd, write_fd

    yield make
    for fd in opened:
        os.close(fd)


def helper(processes: Processes, name: str, write_fd: int) -> None:
    child = MagicMock()
    child.stdin.fileno.return_value = write_fd
    processes._process[name] = child


def test_every_helper_is_written_to_by_each_flush(processes: Processes, pipes: Any) -> None:
    busy_read, busy = pipes()
    other_read, other = pipes()
    helper(processes, 'busy', busy)
    helper(processes, 'other', other)
    for number in range(30):
        processes.write('busy', str(number))
    processes.write('other', 'done')

    asyncio.run(processes.flush_write_queue())

    assert os.read(other_read, 4096) == b'done\n'
    # what one helper is written by a flush is still bounded
    assert os.read(busy_read, 4096).splitlines() == [str(number).encode() for number in range(10)]
    assert processes.get_queue_size('busy') == 20
