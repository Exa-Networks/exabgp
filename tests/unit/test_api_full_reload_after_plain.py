"""A full reload restarts a helper whose section changed since it was started.

A plain reload keeps a running helper whatever its section now says, and records the new
configuration. The full reload which followed compared that record with itself, found
nothing changed, and left the helper running its old command.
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
        yield built
        for name in list(built._process):
            built._terminate(name).join()


def test_a_change_a_plain_reload_read_is_applied_by_a_full_one(processes: Processes) -> None:
    processes.start(section('/bin/cat'))
    processes.start(section('/bin/cat', '-u'), restart=False)
    assert processes._process[HELPER].args == ['/bin/cat'], 'a plain reload restarts no helper'

    processes.start(section('/bin/cat', '-u'), restart=True)

    assert processes._process[HELPER].args == ['/bin/cat', '-u']


def test_a_change_taken_back_leaves_the_helper_running(processes: Processes) -> None:
    processes.start(section('/bin/cat'))
    original = processes._process[HELPER]
    processes.start(section('/bin/cat', '-u'), restart=False)

    processes.start(section('/bin/cat'), restart=True)

    assert processes._process[HELPER] is original


def test_a_helper_respawned_with_the_new_section_is_left_alone(processes: Processes) -> None:
    processes.start(section('/bin/cat'))
    processes.start(section('/bin/cat', '-u'), restart=False)
    processes._handle_problem(HELPER)
    respawned = processes._process[HELPER]
    assert respawned.args == ['/bin/cat', '-u']

    processes.start(section('/bin/cat', '-u'), restart=True)

    assert processes._process[HELPER] is respawned
