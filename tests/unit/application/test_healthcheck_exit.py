"""SIGTERM ends the checker, and its addresses go with it, whatever it was waiting for.

Every command waited for an answer, those of the exit included. A daemon which is stopping
answers nothing, so with two addresses or more the checker waited until the daemon killed
it, two seconds later, and its addresses stayed on the box. And the commands of the exit
were written from the signal handler: while an answer was awaited, reading the next one
inside the interrupted read is refused by Python, and the checker died with a traceback.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

# the addresses are recorded instead of set: the test needs no privilege, and the box is left alone
CHECKER = """
import sys
import exabgp.application.healthcheck
from tests.negotiation import interpreted

healthcheck = interpreted(exabgp.application.healthcheck)  # its functions are replaced below
sys.modules[healthcheck.__name__] = healthcheck  # where it looks for its own docstring

report = sys.argv.pop(1)

def add(ips, *_):
    return set(ips)

def remove(ips, *_):
    with open(report, 'w') as removed:
        removed.write(' '.join(sorted(map(str, ips))))
    return set(ips)

healthcheck.setup_ips = add
healthcheck.remove_ips = remove
healthcheck.main()
"""
OPTIONS = ['--no-syslog', '--rise', '1', '--interval', '60']
TIMEOUT = 20
# what the daemon gives a helper between SIGTERM and SIGKILL (Processes._terminate_run)
GRACE = 2
SETTLE = 0.5

Start = Callable[..., subprocess.Popen[bytes]]


@pytest.fixture
def removed(tmp_path: Path) -> Path:
    return tmp_path / 'removed'


@pytest.fixture
def start(removed: Path) -> Iterator[Start]:
    started: list[subprocess.Popen[bytes]] = []

    def run(*addresses: str) -> subprocess.Popen[bytes]:
        arguments = [word for address in addresses for word in ('--ip', address)]
        checker = subprocess.Popen(
            [sys.executable, '-c', CHECKER, str(removed), *OPTIONS, *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        started.append(checker)
        return checker

    yield run
    for checker in started:
        checker.kill()
        checker.communicate(timeout=TIMEOUT)


def says(checker: subprocess.Popen[bytes], answer: bytes) -> None:
    assert checker.stdin is not None
    checker.stdin.write(answer)
    checker.stdin.flush()


def announces(checker: subprocess.Popen[bytes], address: str) -> None:
    assert checker.stdout is not None
    assert checker.stdout.readline().startswith(f'peer * announce route {address} '.encode())


def after_exit(checker: subprocess.Popen[bytes]) -> tuple[int, list[str]]:
    """The exit code, and what was written since the last line read."""
    code = checker.wait(GRACE)
    assert checker.stdout is not None
    return code, checker.stdout.read().decode().splitlines()


def test_a_stopping_daemon_does_not_hold_the_addresses(start: Start, removed: Path) -> None:
    checker = start('10.0.0.1/32', '10.0.0.2/32')
    for address in ('10.0.0.1/32', '10.0.0.2/32'):
        announces(checker, address)
        says(checker, b'done\n')
    time.sleep(SETTLE)

    # as Processes.terminate does it, and from there on nothing is answered
    says(checker, b'shutdown\n')
    checker.terminate()

    assert after_exit(checker) == (
        0,
        [
            'peer * withdraw route 10.0.0.1/32 next-hop self',
            'peer * withdraw route 10.0.0.2/32 next-hop self',
        ],
    )
    assert removed.read_text() == '10.0.0.1/32 10.0.0.2/32'


def test_a_checker_waiting_for_an_answer_can_be_stopped(start: Start, removed: Path) -> None:
    checker = start('10.0.0.1/32')
    announces(checker, '10.0.0.1/32')
    time.sleep(SETTLE)  # it is now reading the answer, which does not come
    checker.terminate()

    assert after_exit(checker) == (0, ['peer * withdraw route 10.0.0.1/32 next-hop self'])
    assert removed.read_text() == '10.0.0.1/32'
