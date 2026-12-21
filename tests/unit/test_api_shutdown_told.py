"""A helper is told of the shutdown before it is stopped, as 5.x told it.

terminate() wrote the message as every other line is written, which on the event loop only
queues it, and stopped the helpers without sending their queue: none was ever told, nor
given what else was waiting for it, the `done` of its own `shutdown` command included.
"""

from __future__ import annotations

import collections
import os
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from exabgp.environment import Environment
from exabgp.reactor.api.processes import Processes
from exabgp.reactor.api.response import Response
from exabgp.version import json as json_version
from exabgp.version import text_v4


@pytest.fixture
def processes() -> Iterator[Processes]:
    with patch('exabgp.reactor.api.processes.getenv') as getenv, patch('exabgp.reactor.api.processes.log'):
        environment = Environment()
        environment.api.respawn = False
        environment.api.terminate = False
        environment.api.ack = True
        getenv.return_value = environment
        built = Processes()
        built._async_mode = True
        yield built


@pytest.fixture
def pipes() -> Iterator[Any]:
    """Makes pipes as a helper's stdin is made, the writing end not blocking."""
    opened: list[int] = []

    def make() -> tuple[int, int]:
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        opened.extend((read_fd, write_fd))
        return read_fd, write_fd

    yield make
    for fd in opened:
        try:
            os.close(fd)
        except OSError:
            # a test closes the reading end itself, as a helper which died does
            pass


def helper(processes: Processes, name: str, write_fd: int, encoder: Any = None) -> None:
    child = MagicMock()
    child.stdin.fileno.return_value = write_fd
    child.stdout.fileno.return_value = write_fd
    processes._process[name] = child
    processes._encoder[name] = encoder or Response.V4.Text(text_v4)


def fill(write_fd: int) -> None:
    # bounded: each write takes room from a pipe nobody reads
    while True:
        try:
            os.write(write_fd, b'x' * 512)
        except BlockingIOError:
            return


def test_a_text_helper_is_written_the_shutdown_of_5_x(processes: Processes, pipes: Any) -> None:
    read_fd, write_fd = pipes()
    helper(processes, 'helper', write_fd)

    processes.terminate()

    # 5.x ended the message with a newline, and the writer of the line added one
    assert os.read(read_fd, 4096) == f'shutdown {os.getpid()} {os.getppid()}\n\n'.encode()


def test_a_json_helper_is_written_the_shutdown_as_one_line(processes: Processes, pipes: Any) -> None:
    read_fd, write_fd = pipes()
    helper(processes, 'helper', write_fd, Response.JSON(json_version))

    processes.terminate()

    line = os.read(read_fd, 4096)
    assert line.endswith(b'\n') and line.count(b'\n') == 1
    assert b'"type": "notification", "notification": "shutdown"' in line


def test_what_was_waiting_is_written_first(processes: Processes, pipes: Any) -> None:
    """More lines than one flush of the reactor writes."""
    read_fd, write_fd = pipes()
    helper(processes, 'helper', write_fd)
    for number in range(25):
        processes.write('helper', f'line {number}')

    processes.terminate()

    lines = os.read(read_fd, 4096).decode().splitlines()
    assert lines[:25] == [f'line {number}' for number in range(25)]
    assert lines[25].startswith('shutdown ')


def test_a_helper_which_does_not_read_delays_neither_the_stop_nor_the_others(processes: Processes, pipes: Any) -> None:
    _, stuck = pipes()
    fill(stuck)
    read_fd, write_fd = pipes()
    helper(processes, 'stuck', stuck)
    helper(processes, 'reads', write_fd)

    began = time.monotonic()
    processes.terminate()

    assert time.monotonic() - began < 2
    assert os.read(read_fd, 4096).startswith(b'shutdown ')


def test_a_helper_already_gone_does_not_stop_the_others_being_told(processes: Processes, pipes: Any) -> None:
    gone_read, gone = pipes()
    os.close(gone_read)
    read_fd, write_fd = pipes()
    helper(processes, 'gone', gone)
    helper(processes, 'reads', write_fd)

    processes.terminate()

    assert os.read(read_fd, 4096).startswith(b'shutdown ')


def test_a_closed_stdin_does_not_stop_the_others_being_told(processes: Processes, pipes: Any) -> None:
    read_fd, write_fd = pipes()
    helper(processes, 'closed', -1)
    closed: Any = processes._process['closed']
    closed.stdin.fileno.side_effect = ValueError('I/O operation on closed file')
    processes._write_queue['closed'] = collections.deque([b'orphan\n'])
    helper(processes, 'reads', write_fd)

    processes.terminate()

    assert os.read(read_fd, 4096).startswith(b'shutdown ')
