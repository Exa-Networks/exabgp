"""The limit on the length of a command is not applied to what the daemon answers.

Both CLI helpers, socket and named pipe, ended with "received a command larger than ..." when
the daemon answered with a line of more than 1 MiB, which a `peer show` in JSON is from
about three hundred peers. The client was cut off, and so was every later one.
"""

from __future__ import annotations

import contextlib
import os
import select
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from exabgp.application.unixsocket import MAX_COMMAND_SIZE
from tests.cli_helper import TIMEOUT, Helper

LONG_ANSWER = b'[' + b'x' * (2 * MAX_COMMAND_SIZE) + b']\n'
TOO_LONG = b'x' * (MAX_COMMAND_SIZE + 2048)
SMALL = 512  # a pipe which is writable takes this much whole


@pytest.fixture
def helper() -> Iterator[Helper]:
    helper = Helper()
    yield helper
    helper.stop()


def answers(process: subprocess.Popen[bytes], data: bytes) -> None:
    """Write as the daemon, from a thread: the helper which refuses the data ends before it is all read."""

    def write() -> None:
        assert process.stdin is not None
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(process.stdin.fileno(), view) :]
        except OSError:
            return

    threading.Thread(target=write, daemon=True).start()


def test_the_socket_helper_survives_a_long_answer(helper: Helper) -> None:
    client = helper.connect()
    client.sendall(b'peer show\n')
    assert helper.daemon_reads() == 'peer show'
    answers(helper.process, LONG_ANSWER)

    # the start of it is enough to know it was taken: it is only forwarded once it is whole
    assert client.recv(1) == b'[', 'the helper has ended'
    assert helper.process.poll() is None


def test_the_socket_helper_still_refuses_a_command_which_never_ends(helper: Helper) -> None:
    client = helper.connect()
    client.sendall(TOO_LONG)
    assert helper.process.wait(TIMEOUT) == 1


@pytest.fixture
def pipes(tmp_path: Path) -> Path:
    for name in ('exabgp.in', 'exabgp.out'):
        os.mkfifo(tmp_path / name, 0o600)
    return tmp_path


@pytest.fixture
def pipe_helper(pipes: Path) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(
        [sys.executable, '-c', f'from exabgp.application.pipe import main; main({str(pipes) + "/"!r})'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == b'session ack enable\n'
    answers(process, b'done\n')
    yield process
    process.kill()
    process.communicate(timeout=TIMEOUT)


def test_the_pipe_helper_survives_a_long_answer(pipe_helper: subprocess.Popen[bytes], pipes: Path) -> None:
    reader = os.open(pipes / 'exabgp.out', os.O_RDWR | os.O_NONBLOCK)
    try:
        answers(pipe_helper, LONG_ANSWER)
        ready, _, _ = select.select([reader], [], [], TIMEOUT)
        assert ready, 'nothing was forwarded'
        assert pipe_helper.poll() is None
    finally:
        os.close(reader)


def test_the_pipe_helper_still_refuses_a_command_which_never_ends(
    pipe_helper: subprocess.Popen[bytes], pipes: Path
) -> None:
    # non-blocking: macOS does not wake a write whose reader has gone
    writer = os.open(pipes / 'exabgp.in', os.O_WRONLY | os.O_NONBLOCK)
    view = memoryview(TOO_LONG)
    try:
        with contextlib.suppress(BrokenPipeError):
            while view and pipe_helper.poll() is None:
                if select.select([], [writer], [], TIMEOUT)[1]:
                    view = view[os.write(writer, view[:SMALL]) :]
    finally:
        os.close(writer)
    assert pipe_helper.wait(TIMEOUT) == 1
