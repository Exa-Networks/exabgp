"""The CLI helpers end with the daemon, however it goes, and take their socket with them.

Killed, the daemon tells its helpers nothing: their stdin ends. macOS and the BSDs say of it
that it can be read, and has hung up. It was read, for nothing, and again at once: the helper
used a whole core for ever. On Linux it ended, and left its socket file behind.
"""

from __future__ import annotations

import os
import select
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from exabgp.application import unixsocket

TIMEOUT = 5

SOCKET_HELPER = """
import socket
import sys
from exabgp.application import unixsocket

control = unixsocket.Control(sys.argv[1])
control.server_socket, _other = socket.socketpair()
control.loop()
"""

PIPE_HELPER = 'import sys; from exabgp.application.pipe import main; main(sys.argv[1])'


@pytest.mark.parametrize('program', [SOCKET_HELPER, PIPE_HELPER], ids=['socket', 'pipe'])
def test_the_daemon_is_gone(program: str, tmp_path: Path) -> None:
    for name in ('exabgp.in', 'exabgp.out'):
        os.mkfifo(tmp_path / name, 0o600)
    left_behind = tmp_path / 'exabgp.sock'
    if program is SOCKET_HELPER:
        left_behind.touch()  # binding is not allowed everywhere the unit tests run
    env = {name: value for name, value in os.environ.items() if not name.startswith('exabgp_api')}
    helper = subprocess.Popen(
        [sys.executable, '-c', program, f'{tmp_path}/'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env
    )
    try:
        assert helper.stdin is not None
        assert helper.stdout is not None
        assert helper.stdout.readline() == b'session ack enable\n'
        helper.stdin.write(b'done\n')
        helper.stdin.close()
        assert helper.wait(TIMEOUT) == 1
        assert not left_behind.exists()
    finally:
        helper.kill()
        helper.wait(TIMEOUT)
        assert helper.stdout is not None
        helper.stdout.close()


def test_a_hang_up_with_nothing_to_read_cleans_up_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What poll says of it on Linux."""

    class HungUp:
        def register(self, *_: Any) -> None:
            return None

        def poll(self, *_: Any) -> list[tuple[int, int]]:
            return [(0, select.POLLHUP)]

    monkeypatch.delenv('exabgp_api_socketpath', raising=False)
    monkeypatch.delenv('exabgp_api_socketname', raising=False)
    control = unixsocket.Control(f'{tmp_path}/')
    socket_file = Path(control.socket_path)
    socket_file.touch()
    monkeypatch.setattr(select, 'poll', HungUp)
    with pytest.raises(SystemExit) as left:
        control.read_on([0])
    assert left.value.code == 1
    assert not socket_file.exists()
