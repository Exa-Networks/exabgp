"""`session sync enable` is the choice of the helper which sent it, as `session ack` is.

The mode was kept under the helper's name when it died or was replaced, so the one started
in its place waited for its routes to be on the wire before each answer without asking to.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from exabgp.environment import Environment
from exabgp.reactor.api.processes import Processes

HELPER = 'helper'


def section(*command: str) -> dict[str, dict[str, Any]]:
    return {HELPER: {'run': list(command), 'encoder': 'text', 'respawn': True}}


@pytest.fixture
def processes() -> Iterator[Processes]:
    with patch('exabgp.reactor.api.processes.getenv') as getenv, patch('exabgp.reactor.api.processes.log'):
        environment = Environment()
        environment.api.respawn = True
        environment.api.terminate = False
        environment.api.ack = True
        environment.api.version = 6
        getenv.return_value = environment
        built = Processes()
        built.start(section('/bin/cat'))
        built.set_sync(HELPER, True)
        yield built
        for name in list(built._process):
            built._terminate(name).join()


def test_a_respawned_helper_has_the_default_mode(processes: Processes) -> None:
    processes._handle_problem(HELPER)

    assert HELPER in processes._process
    assert processes.get_sync(HELPER) is False


def test_the_helper_a_full_reload_starts_has_the_default_mode(processes: Processes) -> None:
    processes.start(section('/bin/cat', '-u'), restart=True)

    assert processes.get_sync(HELPER) is False


@pytest.mark.parametrize('restart', [False, True])
def test_a_helper_a_reload_keeps_keeps_its_mode(processes: Processes, restart: bool) -> None:
    processes.start(section('/bin/cat'), restart)

    assert processes.get_sync(HELPER) is True
