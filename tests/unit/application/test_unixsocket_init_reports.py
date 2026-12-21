"""What the socket helper has to say as it starts is for the operator, not for the daemon.

Its stdout is where the daemon takes commands from. `created socket directory: ...` was read as
one, and the `error` it was answered taken as the answer to what the helper asked next.
"""

from __future__ import annotations

import os
import signal
import socket
from pathlib import Path
from typing import Any

import pytest

from exabgp.application import unixsocket


class Unbound:
    """A socket with no file, as binding one is not allowed everywhere the unit tests run."""

    refuses = ''

    def __init__(self, *_: Any) -> None:
        return None

    def _call(self, name: str) -> None:
        if name == self.refuses:
            raise OSError(1, 'Operation not permitted')

    def connect(self, _: str) -> None:
        self._call('connect')

    def bind(self, _: str) -> None:
        self._call('bind')

    def listen(self, _: int) -> None:
        return None

    def setblocking(self, _: bool) -> None:
        return None

    def close(self) -> None:
        return None


@pytest.fixture
def location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv('exabgp_api_socketpath', raising=False)
    monkeypatch.delenv('exabgp_api_socketname', raising=False)
    monkeypatch.setattr(Unbound, 'refuses', '')
    monkeypatch.setattr(socket, 'socket', Unbound)
    monkeypatch.setattr(signal, 'signal', lambda *_: None)
    return f'{tmp_path}/run/'


def test_the_directory_it_creates(location: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert unixsocket.Control(location).init()
    assert capsys.readouterr() == ('', f'created socket directory: {location[:-1]}\n')


def test_a_file_in_the_way(location: str, capsys: pytest.CaptureFixture[str]) -> None:
    os.mkdir(location)
    Path(location, 'exabgp.sock').touch()
    assert not unixsocket.Control(location).init()
    said = capsys.readouterr()
    assert (said.out, 'a file exists which is not a socket' in said.err) == ('', True)


def test_a_socket_which_can_not_be_made(
    location: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    os.mkdir(location)
    monkeypatch.setattr(Unbound, 'refuses', 'bind')
    assert not unixsocket.Control(location).init()
    said = capsys.readouterr()
    assert (said.out, 'error: could not create socket' in said.err) == ('', True)
