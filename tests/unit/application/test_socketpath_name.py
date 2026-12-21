"""A command goes to the socket exabgp_api_socketpath names, whatever its file is called.

The daemon binds that path. The client kept its directory and looked in it for exabgp.sock,
so with any other name it found nothing, or the socket of another daemon.
"""

from __future__ import annotations

import os
import socket
import stat
from pathlib import Path
from typing import Any

import pytest

from exabgp.application import run, unixsocket


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sockets connected to, any file being taken for one: binding may be refused.

    Replaced at the socket, as a compiled cmdline_socket calls send_command_socket directly.
    """
    paths: list[str] = []

    class Socket:
        def __init__(self, *_: Any) -> None:
            return None

        def settimeout(self, _: float) -> None:
            return None

        def connect(self, path: str) -> None:
            paths.append(path)

        def sendall(self, _: bytes) -> None:
            return None

        def recv(self, _: int) -> bytes:
            return b'done\n'

        def close(self) -> None:
            return None

    monkeypatch.setattr(socket, 'socket', Socket)
    monkeypatch.setattr(stat, 'S_ISSOCK', stat.S_ISREG)
    # unix_socket() sets it, so it has to be put back
    monkeypatch.setenv('exabgp_cli_socket', '')
    return paths


@pytest.mark.parametrize('name', ['mine.sock', 'exabgp.sock', 'control'])
def test_the_command_goes_to_the_socket_the_daemon_binds(
    name: str, sent: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / name
    path.touch()
    monkeypatch.setenv('exabgp_api_socketpath', str(path))
    assert unixsocket.Control(f'{tmp_path}/').socket_path == str(path)
    assert run.cmdline_socket('exabgp', 'peer show', exit_on_completion=False)
    assert sent == [str(path)]


def test_a_named_socket_which_is_not_there_is_searched_for_as_before(
    sent: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    location = tmp_path / 'run'
    location.mkdir()
    (location / 'other.sock').touch()
    monkeypatch.setenv('exabgp_api_socketpath', str(location / 'mine.sock'))
    monkeypatch.setattr(run, 'ROOT', str(tmp_path))
    assert not os.path.exists('/run/other.sock')
    assert run.cmdline_socket('other', 'peer show', exit_on_completion=False)
    assert sent == [f'{location}/other.sock']
