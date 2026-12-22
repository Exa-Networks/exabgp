"""`clear` alone clears the screen of `exabgp cli`, `clear adj-rib out` is for the daemon.

Any line starting with `clear` cleared the screen and was sent nowhere, where `exabgpcli`
and `exabgp run` clear the RIB.
"""

from __future__ import annotations

import os

import pytest

from exabgp.application.cli import InteractiveCLI
from exabgp.configuration.configuration import Configuration
from exabgp.reactor.api.command.rib import clear_adj_rib
from exabgp.reactor.api.dispatch.version import API_AUTO, dispatch_for
from tests.negotiation import established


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


def test_the_clear_of_a_rib_reaches_the_daemon_which_does_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('exabgp_cli_history', 'false')
    sent: list[str] = []

    def send(command: str) -> str:
        sent.append(command)
        return 'done'

    InteractiveCLI(send_command=send)._execute_command('clear adj-rib out')
    assert sent == ['clear adj-rib out']

    neighbor = 'neighbor 10.0.0.1 { router-id 1.1.1.1; local-address 10.0.0.2; local-as 1; peer-as 2; }'
    configuration = Configuration([neighbor], text=True)
    assert configuration.reload(), configuration.error
    handler, peers, rest = dispatch_for(API_AUTO, sent[0], established(configuration), '')
    assert (handler, len(peers), rest) == (clear_adj_rib, 1, 'out')
