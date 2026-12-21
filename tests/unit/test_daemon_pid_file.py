"""The pid file holds the pid of this process and nothing else.

The file a killed daemon left behind was written over from its start and not emptied, so the
end of a longer pid stayed behind ours, for a supervisor reading the whole file to trip on.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.rib import RIB
from tests import negotiation

# above the largest pid of any system exabgp runs on, so no process has it, and still a pid_t
STALE = '2000000000'

# more than a pid_t holds: the system call can not even be made with it
NO_PID = '99999999999999999999'


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    """The Daemon of a reactor, whose constructor sets the umask and directory put back here."""
    monkeypatch.setattr(RIB, '_cache', {})
    umask, directory = os.umask(0o022), os.getcwd()
    reactor, _ = negotiation.reactor()
    reactor.daemon.pid = str(tmp_path / 'pid')
    yield reactor.daemon
    os.umask(umask)
    os.chdir(directory)


@pytest.mark.parametrize('left_behind', [None, f'{STALE}\n', f'{STALE}\n{STALE}\n', f'{NO_PID}\n'])
def test_the_file_holds_our_pid_alone(daemon: Any, left_behind: str | None) -> None:
    path = Path(daemon.pid)
    if left_behind is not None:
        path.write_text(left_behind)

    assert daemon.savepid()
    assert path.read_text() == f'{os.getpid()}\n'


def test_the_file_of_a_running_daemon_is_left_alone(daemon: Any) -> None:
    path = Path(daemon.pid)
    path.write_text(f'{os.getppid()}\nkept\n')

    assert not daemon.savepid()
    assert path.read_text() == f'{os.getppid()}\nkept\n'
