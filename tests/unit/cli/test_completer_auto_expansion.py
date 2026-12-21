"""TAB completes the words cut short earlier in the line, and only words of the command.

An address, a name or the value of an attribute is what the operator chose. Taking one for the
start of something longer changes which peer or which routes the command is for.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from exabgp.cli.completer import CommandCompleter


@pytest.fixture
def completer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[CommandCompleter]:
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path))
    peers = [{'peer-address': address, 'peer-as': 1, 'state': None} for address in ('10.0.0.10', '2001:db8::10')]
    with patch('atexit.register'):  # there is no readline history to save
        yield CommandCompleter(lambda command: json.dumps(peers))


@pytest.mark.parametrize(
    'line',
    [
        'peer 10.0.0.1 teardown',
        'peer 2001:db8::1 teardown',
        'show neighbor 10.0.0.1 sum',
        'peer * announce route 10.0.0.0/24 watchdog lab next-hop 192.0.2.1',
        'peer * announce route 10.0.0.0/24 name wat next-hop 192.0.2.1',
        'peer * announce route 10.0.0.0/24 origin e',
        'peer * announce route 10.0.0.0/24 community [ 1:1 lab ] med 5',
    ],
)
def test_what_the_operator_chose_is_left_alone(completer: CommandCompleter, line: str) -> None:
    assert completer._try_auto_expand_tokens(line.split()) == (line.split(), False)


@pytest.mark.parametrize(
    ('typed', 'expanded'),
    [
        ('peer * ann route', 'peer * announce route'),
        ('peer 10.0.0.1 tear', 'peer 10.0.0.1 teardown'),
        # the start of an address is not one
        ('peer 10.0.0 teardown', 'peer 10.0.0.10 teardown'),
        ('peer * ann route 10.0.0.0/24 next-h 192.0.2.1', 'peer * announce route 10.0.0.0/24 next-hop 192.0.2.1'),
        # past the value, the words of the command again
        (
            'peer * announce route 10.0.0.0/24 watchdog lab next-h 192.0.2.1 community [ 1:1 ] local-p 5',
            'peer * announce route 10.0.0.0/24 watchdog lab next-hop 192.0.2.1 community [ 1:1 ] local-preference 5',
        ),
        # a keyword with no value is followed by a keyword
        ('peer * announce route 10.0.0.0/24 withdraw next-h', 'peer * announce route 10.0.0.0/24 withdraw next-hop'),
    ],
)
def test_a_word_cut_short_is_completed(completer: CommandCompleter, typed: str, expanded: str) -> None:
    assert completer._try_auto_expand_tokens(typed.split()) == (expanded.split(), True)
