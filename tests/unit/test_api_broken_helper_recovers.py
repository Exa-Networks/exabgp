"""A helper which runs again no longer stops the peers started after it had failed.

A failed start, or a write to a helper which had just died, records the helper as broken, and
Peer.run() stops a peer which starts while a helper is broken. Nothing took the helper off
that record: once respawned, or started by a reload which corrected its command, it ran, and
every peer started from then on was stopped until ExaBGP itself was restarted.
"""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

from exabgp.environment import Environment
from exabgp.reactor.api.processes import Processes
from tests import negotiation

HELPER = 'helper'


def running(*command: str) -> dict[str, Any]:
    return {'run': list(command), 'encoder': 'text', 'respawn': True}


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


def broken(processes: Processes) -> bool:
    return processes.broken(negotiation.neighbor())


def fail_a_write(processes: Processes) -> None:
    """The write which finds the helper dead before the reader has told of its exit."""
    processes.write(HELPER, 'an event')
    with patch('exabgp.reactor.api.processes.os.write', side_effect=OSError(errno.EPIPE, 'broken pipe')):
        asyncio.run(processes.flush_write_queue())


def test_a_respawned_helper_is_no_longer_broken(processes: Processes) -> None:
    processes.start({HELPER: running('/bin/cat')})
    processes._async_mode = True
    fail_a_write(processes)
    assert broken(processes)

    processes._handle_problem(HELPER)

    assert HELPER in processes._process
    assert not broken(processes)
    assert processes.lost() == []


@pytest.mark.parametrize('restart', [False, True])
def test_a_helper_a_reload_corrects_is_no_longer_broken(processes: Processes, restart: bool) -> None:
    processes.start({HELPER: running('/no/such/program')})
    assert broken(processes)

    processes.start({HELPER: running('/bin/cat')}, restart)

    assert HELPER in processes._process
    assert not broken(processes)


def test_a_helper_which_still_does_not_start_stays_broken(processes: Processes) -> None:
    processes.start({HELPER: running('/no/such/program')})
    processes.start({HELPER: running('/no/such/program')})

    assert broken(processes)
    assert processes._broken == [HELPER]


def test_another_helper_starting_does_not_clear_it(processes: Processes) -> None:
    processes.start({HELPER: running('/no/such/program'), 'other': running('/bin/cat')})

    assert broken(processes)


def test_a_helper_written_to_in_vain_is_recorded_once(processes: Processes) -> None:
    processes.start({HELPER: running('/bin/cat')})
    processes._async_mode = True
    fail_a_write(processes)
    fail_a_write(processes)

    assert processes._broken == [HELPER]
