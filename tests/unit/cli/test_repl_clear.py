"""`clear` alone clears the screen of `exabgp cli`, `clear adj-rib out` is for the daemon.

Any line starting with `clear` cleared the screen and was sent nowhere, where `exabgpcli`
and `exabgp run` clear the RIB.
"""

from __future__ import annotations

import os

import pytest

from exabgp.application.cli import InteractiveCLI


@pytest.mark.parametrize(
    ('line', 'screen'),
    [('clear', True), ('CLEAR ', True), ('clear adj-rib out', False), ('clear adj-rib in', False)],
)
def test_only_clear_alone_is_of_the_screen(monkeypatch: pytest.MonkeyPatch, line: str, screen: bool) -> None:
    monkeypatch.setenv('exabgp_cli_history', 'false')
    ran: list[str] = []
    monkeypatch.setattr(os, 'system', ran.append)
    cli = InteractiveCLI(send_command=lambda command: '')
    assert cli._handle_builtin(line) is screen
    assert bool(ran) is screen
