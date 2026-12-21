"""`exabgp cli` connects to the socket the daemon binds, as `exabgp run` does.

It looked for exabgp.sock whatever exabgp_api_socketname said, so the operator of a second
daemon was told there was none, or typed at the first one.
"""

from __future__ import annotations

import os
import socket
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from exabgp.application import cli, main
from exabgp.environment import getenv


@pytest.fixture
def connected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """The paths connected to, any file being taken for a socket: binding one may be refused."""
    paths: list[str] = []

    class Socket:
        def __init__(self, *_: Any) -> None:
            return None

        def connect(self, path: str) -> None:
            paths.append(path)
            raise ConnectionRefusedError(61, 'Connection refused')

        def close(self) -> None:
            return None

    monkeypatch.setattr(socket, 'socket', Socket)
    monkeypatch.setattr(stat, 'S_ISSOCK', stat.S_ISREG)
    monkeypatch.setattr(cli, 'ROOT', str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['exabgp', 'cli'])
    monkeypatch.delenv('exabgp_api_socketpath', raising=False)
    monkeypatch.setenv('exabgp_cli_socket', '')  # unix_socket() sets it, so it has to be put back
    (tmp_path / 'run').mkdir()
    return paths


@pytest.mark.parametrize('name', ['exabgp', 'second'])
def test_the_name_of_the_socket(
    name: str, connected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / 'run' / f'{name}.sock').touch()
    monkeypatch.setattr(getenv().api, 'socketname', name)
    assert not os.path.exists(f'/run/{name}.sock')
    main.main()
    assert connected == [f'{tmp_path}/run/{name}.sock']


def test_the_path_of_the_socket(connected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / 'control'
    path.touch()
    monkeypatch.setenv('exabgp_api_socketpath', str(path))
    main.main()
    assert connected == [str(path)]
