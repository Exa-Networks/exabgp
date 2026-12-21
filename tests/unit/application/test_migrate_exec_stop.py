"""`exabgp migrate api --exec` passes on the SIGTERM it is sent: the program it wraps is not left behind.

The daemon signals its helper only, which is the bridge. The bridge died of it, and the
program went on without a daemon, holding its port or its addresses against the next one.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

TIMEOUT = 10
# what the daemon gives a helper between SIGTERM and SIGKILL (Processes._terminate_run)
GRACE = 2

POLITE = """
import os, signal, sys, time

def stop(*_):
    print('withdraw route 10.0.0.0/24', flush=True)
    sys.exit(0)

signal.signal(signal.SIGTERM, stop)
print(f'announce watchdog {os.getpid()}', flush=True)
time.sleep(60)
"""
STUBBORN = """
import os, signal, time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(f'announce watchdog {os.getpid()}', flush=True)
time.sleep(60)
"""

Bridge = Callable[[str], tuple[subprocess.Popen[str], int]]


@pytest.fixture
def bridge(tmp_path: Path) -> Iterator[Bridge]:
    started: list[subprocess.Popen[str]] = []

    def run(program: str) -> tuple[subprocess.Popen[str], int]:
        """The bridge around this program, and the pid of the program."""
        script = tmp_path / 'program.py'
        script.write_text(program)
        command = [sys.executable, '-m', 'exabgp', 'migrate', 'api', '-f', '4', '-t', 'main']
        process = subprocess.Popen(
            [*command, '--exec', sys.executable, str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            process_group=0,
        )
        started.append(process)
        assert process.stdout is not None
        line = process.stdout.readline()
        assert line.startswith('peer * announce watchdog '), line
        return process, int(line.split()[-1])

    yield run
    for process in started:
        # the group is the bridge, still to be waited for, and the program if it was left behind
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=TIMEOUT)


def ended(pid: int) -> bool:
    """Whether the process goes away, given a moment: it is not our child to wait for."""
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_the_program_is_stopped_with_the_bridge(bridge: Bridge) -> None:
    process, program = bridge(POLITE)
    process.terminate()
    process.wait(GRACE)
    assert ended(program), 'the program was left behind'
    # what it says as it leaves still reaches the daemon
    assert process.stdout is not None
    assert process.stdout.read() == 'peer * withdraw route 10.0.0.0/24\n'


def test_a_program_which_ignores_the_signal_is_killed_in_time(bridge: Bridge) -> None:
    process, program = bridge(STUBBORN)
    process.terminate()
    process.wait(GRACE)
    assert ended(program), 'the program was left behind'
