"""Everything a helper wrote before it exited is read, not only the first read of it.

The async reader took one read of 16384 octets and, finding the helper gone, let go of its
pipe with what was left in it. A helper which writes its routes and ends lost all but the
first few hundred of them, and nothing said so.
"""

from __future__ import annotations

import asyncio
import io
import os
from collections.abc import Iterator
from typing import Any, cast

import pytest

from exabgp.environment import getenv
from exabgp.logger import log
from exabgp.reactor.api.processes import Processes

log.init(getenv())

HELPER = 'helper'
LINE = b'announce route 10.0.0.1/32 next-hop 1.2.3.4\n'
# more than two reads, and less than the 65536 octets a pipe holds
MANY = 1000


class Exited:
    """The parts of subprocess.Popen the reader touches: a process which ended, and its stdout."""

    def __init__(self, stdout: io.BufferedReader) -> None:
        self.stdout = stdout

    def poll(self) -> int | None:
        return 0

    def terminate(self) -> None:
        """It has no child to stop."""

    def wait(self, timeout: float | None = None) -> int | None:
        return 0


@pytest.fixture
def pipe() -> Iterator[tuple[int, int]]:
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    yield read_fd, write_fd
    for fd in (read_fd, write_fd):
        try:
            os.close(fd)
        except OSError:
            # a test closes the writer itself, as the exit of a helper does
            pass


@pytest.fixture
def processes(pipe: tuple[int, int]) -> Iterator[Processes]:
    loop = asyncio.new_event_loop()
    built = Processes()
    built.respawn_number = 0
    stdout = io.BufferedReader(io.FileIO(pipe[0], 'rb', closefd=False))
    built._process[HELPER] = cast(Any, Exited(stdout))
    built._async_mode = True
    built._loop = loop
    loop.add_reader(pipe[0], built._async_reader_callback, HELPER)
    yield built
    loop.remove_reader(pipe[0])
    loop.close()


def commands(processes: Processes) -> int:
    return sum(1 for _, command in processes._command_queue if command != Processes.EXITED)


def test_every_command_of_a_helper_which_exited_is_queued(pipe: tuple[int, int], processes: Processes) -> None:
    processes._configuration[HELPER] = dict(processes._configuration.get(HELPER, {})) | {'on-exit': 'withdraw'}
    os.write(pipe[1], LINE * MANY)
    os.close(pipe[1])

    processes._async_reader_callback(HELPER)

    assert commands(processes) == MANY
    assert processes.lost() == [HELPER]
    # its routes are withdrawn after its last command, not between two of them
    assert processes._command_queue[-1] == (HELPER, Processes.EXITED)


def test_a_child_of_the_helper_holding_the_pipe_does_not_hide_the_exit(
    pipe: tuple[int, int], processes: Processes
) -> None:
    """The writing end is still open somewhere, so the pipe is empty and never at its end."""
    os.write(pipe[1], LINE * MANY)

    processes._async_reader_callback(HELPER)

    assert commands(processes) == MANY
    assert processes.lost() == [HELPER]


def test_what_is_read_after_the_exit_is_bounded(
    pipe: tuple[int, int], processes: Processes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child of the helper which never stops writing can not hold the reactor in the reader."""
    monkeypatch.setattr(Processes, 'MAX_READS_AFTER_EXIT', 1)
    os.write(pipe[1], LINE * MANY)

    processes._async_reader_callback(HELPER)

    assert 0 < commands(processes) < MANY
    assert processes.lost() == [HELPER]


def test_a_full_queue_pauses_the_reading_of_a_helper_which_exited(
    pipe: tuple[int, int], processes: Processes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cap on the queue holds, and the exit waits for what is still in the pipe."""
    monkeypatch.setattr(Processes, 'MAX_COMMANDS_PER_PASS', 100)
    monkeypatch.setattr(Processes, 'MAX_QUEUED_COMMANDS', 200)
    os.write(pipe[1], LINE * MANY)
    os.close(pipe[1])
    read_at_once = 16384 // len(LINE) + 1

    applied: list[str] = []
    # bounded: a pass takes 100 of the 1000 commands, and one more takes the exit
    for _ in range(2 * MANY // 100):
        if HELPER in processes._process and processes._loop is not None and processes._loop.remove_reader(pipe[0]):
            processes._loop.add_reader(pipe[0], processes._async_reader_callback, HELPER)
            processes._async_reader_callback(HELPER)
        assert len(processes._command_queue) <= 200 + read_at_once
        applied.extend(command for _, command in processes.received_async())

    assert applied.count(LINE.decode().strip()) == MANY
    assert applied[-1] == Processes.EXITED
    assert processes.lost() == [HELPER]


def test_a_line_too_long_after_the_exit_ends_the_helper_once(
    pipe: tuple[int, int], processes: Processes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Processes, 'MAX_COMMAND_SIZE', 20000)
    os.write(pipe[1], b'x' * 40000)

    processes._async_reader_callback(HELPER)

    assert commands(processes) == 0
    assert processes._ended == [HELPER]
    assert HELPER not in processes._buffer
