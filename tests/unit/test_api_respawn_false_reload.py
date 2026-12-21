"""`respawn false` says what follows a helper's own exit, not what a reload may start.

Once such a helper had run, it was never started again by the same daemon. A full reload
which found its section changed stopped it to start it anew, and it was not started; a reload
which took it out and another which put it back left it out.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from exabgp.environment import Environment
from exabgp.reactor.api.processes import Processes

HELPER = 'helper'


def section(*command: str, respawn: bool = False) -> dict[str, dict[str, Any]]:
    return {HELPER: {'run': list(command), 'encoder': 'text', 'respawn': respawn}}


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


def test_a_full_reload_starts_the_changed_helper(processes: Processes) -> None:
    processes.start(section('/bin/cat'))

    processes.start(section('/bin/cat', '-u'), restart=True)

    assert processes._process[HELPER].args == ['/bin/cat', '-u']


@pytest.mark.parametrize('restart', [False, True])
def test_a_helper_put_back_is_started(processes: Processes, restart: bool) -> None:
    processes.start(section('/bin/cat'))
    processes.start({}, restart)

    processes.start(section('/bin/cat'), restart)

    assert HELPER in processes._process


@pytest.mark.parametrize('restart', [False, True])
def test_one_which_ended_by_itself_is_not_started_by_a_reload(processes: Processes, restart: bool) -> None:
    """As in 5.x: a one shot helper does not announce its routes again at every reload."""
    processes.start(section('/bin/cat'))
    processes._handle_problem(HELPER)

    processes.start(section('/bin/cat'), restart)

    assert HELPER not in processes._process
    assert processes.lost() == [HELPER]


def test_the_helper_a_full_reload_started_is_not_respawned_either(processes: Processes) -> None:
    processes.start(section('/bin/cat'))
    processes.start(section('/bin/cat', '-u'), restart=True)

    processes._handle_problem(HELPER)

    assert HELPER not in processes._process
