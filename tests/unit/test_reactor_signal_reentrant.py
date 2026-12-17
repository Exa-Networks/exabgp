"""A signal which arrives while a line of the log is being written is still acted on.

The handlers logged before they recorded what was asked for. Python runs a handler between
two bytecodes of whatever is running, the write of a log line included, and the buffered
stream under stderr refuses to be entered twice: the handler raised a RuntimeError, which
the logging module caught, printed and forgot. The daemon had been told to stop, and ran on.

Each case runs in a process of its own: what it tests is the real handlers, installed, on a
real buffered stream, which pytest must not share.
"""

from __future__ import annotations

import signal
import subprocess
import sys

import pytest

TIMEOUT_SECONDS = 60

# The raw stream under stderr sends the signal from inside its write, as the buffered stream
# which called it holds its lock: what a signal landing during the write of a line does.
DAEMON = """
import io
import os
import signal
import sys

from exabgp.environment import getenv
from exabgp.logger import lazymsg, log
from exabgp.reactor.interrupt import Signal

number, is_ready = int(sys.argv[1]), sys.argv[2] == 'ready'


class Stderr(io.RawIOBase):
    to_send = 0

    def writable(self):
        return True

    def write(self, data):
        if Stderr.to_send:
            signum, Stderr.to_send = Stderr.to_send, 0
            signal.raise_signal(signum)
        return os.write(2, bytes(data))


sys.stderr = io.TextIOWrapper(io.BufferedWriter(Stderr()), line_buffering=True)
env = getenv()
env.log.enable = True
env.log.all = True
env.log.destination = 'stderr'
log.init(env)

signals = Signal()
if is_ready:
    signals.mark_ready()

Stderr.to_send = number
log.critical(lazymsg('interrupted line'), 'reactor')
assert not Stderr.to_send, 'the line was not written, so no signal was sent'
if not is_ready:
    signals.mark_ready()
print(Signal.name(signals.received), signals.number)
signals.report()
"""


def run(signum: int, state: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, '-c', DAEMON, str(int(signum)), state],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


@pytest.mark.parametrize('state', ['ready', 'starting'])
@pytest.mark.parametrize(
    ('signum', 'action'),
    [
        (signal.SIGTERM, 'shutdown'),
        (signal.SIGHUP, 'shutdown'),
        (signal.SIGALRM, 'restart'),
        (signal.SIGUSR1, 'reload'),
        (signal.SIGUSR2, 'full reload'),
    ],
)
def test_a_signal_during_the_write_of_a_log_line_is_kept(signum: signal.Signals, action: str, state: str) -> None:
    result = run(signum, state)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f'{action} {int(signum)}', result.stderr
    assert 'Logging error' not in result.stderr
    # the line it interrupted is whole, and what was received is said after it, once
    assert result.stderr.index('interrupted line') < result.stderr.index(f'signal.received signal={signum.name}')
    assert result.stderr.count('signal.received') == 1
