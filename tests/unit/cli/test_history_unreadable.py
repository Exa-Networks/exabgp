"""A history file the CLI can not use neither stops it nor is lost.

The history only ranks the completions, and it is read each time the CLI starts.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from exabgp.cli.history import HistoryTracker


@pytest.fixture
def history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path))
    path = tmp_path / 'exabgp' / 'cli_history.json'
    path.parent.mkdir()
    return path


def _commands(path: Path) -> list[str]:
    return sorted(json.loads(path.read_text())['commands'])


MALFORMED = [
    b'',
    b'{"commands": {',
    b'\xff\xfe\x00garbage',
    b'[' * 200_000,
    b'[]',
    b'null',
    b'{"commands": []}',
    b'{"commands": {"peer list": 3}}',
    b'{"commands": {"peer list": {"count": "3"}}}',
    b'{"commands": {"peer list": {"last_used": null}}}',
]


@pytest.mark.parametrize('content', MALFORMED, ids=lambda content: repr(content[:40]))
def test_a_malformed_history_is_put_aside(history: Path, content: bytes, capsys: pytest.CaptureFixture[str]) -> None:
    history.write_bytes(content)
    tracker = HistoryTracker(enabled=True)
    aside = history.with_suffix('.json.corrupt')
    assert aside.read_bytes() == content
    assert str(aside) in capsys.readouterr().err

    tracker.record_command('peer list')
    assert tracker.get_frequency_bonus('peer list') == 5
    assert _commands(history) == ['peer list']


def test_a_malformed_history_which_can_not_be_put_aside_is_left_alone(
    history: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    history.write_bytes(b'{"commands": {')
    with patch('pathlib.Path.replace', side_effect=PermissionError(13, 'Permission denied')):
        tracker = HistoryTracker(enabled=True)
    assert 'Permission denied' in capsys.readouterr().err
    tracker.record_command('peer list')
    assert history.read_bytes() == b'{"commands": {'


@pytest.mark.parametrize('content', ['{}', '{"commands": {}}', '{"commands": {"peer list": {}}, "other": 1}'])
def test_a_history_with_less_in_it_is_read(history: Path, content: str, capsys: pytest.CaptureFixture[str]) -> None:
    history.write_text(content)
    HistoryTracker(enabled=True)
    assert history.read_text() == content
    assert capsys.readouterr().err == ''


def test_a_history_which_can_not_be_read_for_now_is_not_lost(history: Path) -> None:
    HistoryTracker(enabled=True).record_command('peer list')
    with patch('builtins.open', side_effect=OSError(24, 'Too many open files')):
        tracker = HistoryTracker(enabled=True)
    # the shortage is over when the next command is typed
    tracker.record_command('daemon status')
    assert _commands(history) == ['peer list']
    # and the next session goes on from it
    HistoryTracker(enabled=True).record_command('daemon status')
    assert _commands(history) == ['daemon status', 'peer list']
