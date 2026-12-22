"""A helper is not given the answers to the commands of the one it replaces.

The commands a helper leaves when it exits are still applied, under its name, which is the name
of the helper respawned in its place. That one read a `done`, or a whole `show`, for each: it
had asked for nothing, or took them for the answers to its own first commands, and stayed off
by that many. A `session ack disable` among them silenced it as well.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Iterator
from typing import Any, cast

import pytest

from exabgp.reactor.api.processes import Processes
from exabgp.reactor.loop import Reactor
from exabgp.rib import RIB
from tests.api_daemon import FIRST, HELPER, Daemon
from tests.negotiation import needs_replaceable_methods

ROUTE = 'peer * announce route 10.1.0.0/24 next-hop 1.2.3.4'
OTHER = 'peer * announce route 10.2.0.0/24 next-hop 1.2.3.4'


class Exited:
    """The Popen of a helper which wrote `data` and exited."""

    def __init__(self, data: bytes) -> None:
        reader, writer = os.pipe()
        os.write(writer, data)
        os.close(writer)
        self.stdout = os.fdopen(reader, 'rb')
        self.stdin = None

    def poll(self) -> int | None:
        return 1

    def terminate(self) -> None:
        """It has no child to stop."""

    def wait(self, timeout: float | None = None) -> int | None:
        return 1


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[Daemon]:
    needs_replaceable_methods()
    monkeypatch.setattr(RIB, '_cache', {})
    # the passes are about the commands: no peer connects
    monkeypatch.setattr(Reactor, 'active_peers', lambda _: set())
    built = Daemon()
    built.reactor._listen_to_helpers()
    built.reactor.processes._async_mode = True
    yield built
    built.close()


Exit = Callable[..., None]


@pytest.fixture
def exits(daemon: Daemon, monkeypatch: pytest.MonkeyPatch) -> Exit:
    """The running helper writes its last lines and exits, and is respawned on the same pipe."""
    processes = daemon.reactor.processes
    successor: Any = daemon.helper
    section = dict(processes._configuration[HELPER], run=['/usr/bin/true'], respawn=True)
    section['on-exit'] = 'keep'
    processes._configuration[HELPER] = section
    processes._restart[HELPER] = True
    processes.respawn_number = 5

    def spawned(_: Processes, process: str, run: Any, child_env: dict[str, str]) -> None:
        processes._process[process] = successor

    monkeypatch.setattr(Processes, '_spawn', spawned)
    monkeypatch.setattr(Processes, '_update_fds', lambda _: None)

    def leave(*lines: str) -> None:
        processes._process[HELPER] = cast(Any, Exited(''.join(f'{line}\n' for line in lines).encode()))
        processes._async_reader_callback(HELPER)

    return leave


def writes(daemon: Daemon, *lines: str) -> None:
    """The successor writes these before the reactor's next pass."""
    daemon.reactor.processes._command_queue.extend((HELPER, line) for line in lines)


def read_after_a_pass(daemon: Daemon) -> list[str]:
    asyncio.run(daemon.reactor._pass())
    return daemon.helper.lines()


@pytest.mark.parametrize('command', [ROUTE, 'session ping', 'peer * show', 'no such command'])
def test_the_successor_is_not_answered_for_it(daemon: Daemon, exits: Exit, command: str) -> None:
    exits(command)

    assert read_after_a_pass(daemon) == []


def test_what_it_left_is_still_applied(daemon: Daemon, exits: Exit) -> None:
    exits(ROUTE)
    read_after_a_pass(daemon)

    assert daemon.announced(FIRST) == ['10.1.0.0/24']


@pytest.mark.parametrize('command', [OTHER, 'session ack enable'])
def test_the_successor_is_answered_for_its_own(daemon: Daemon, exits: Exit, command: str) -> None:
    """In the same pass, and once: whether it is answered at once or by a callback."""
    exits(ROUTE, 'session ack enable', ROUTE)
    writes(daemon, command)

    assert read_after_a_pass(daemon) == ['done']


def test_the_successor_of_a_helper_which_left_nothing_is_answered(daemon: Daemon, exits: Exit) -> None:
    exits()
    writes(daemon, OTHER)

    assert read_after_a_pass(daemon) == ['done']


@pytest.mark.parametrize('command', ['session ack disable', 'session ack silence', 'session sync enable'])
def test_a_mode_it_set_is_not_that_of_the_successor(daemon: Daemon, exits: Exit, command: str) -> None:
    exits(command)
    read_after_a_pass(daemon)

    assert daemon.reactor.processes.get_ack(HELPER) is True
    assert daemon.reactor.processes.get_sync(HELPER) is False


def test_a_command_being_applied_when_it_exits_is_not_answered(daemon: Daemon, exits: Exit) -> None:
    """The callback of a command awaits, and the event loop finds the helper gone meanwhile."""
    writes(daemon, 'peer * show')

    async def one_pass() -> None:
        asyncio.get_running_loop().call_soon(exits)
        await daemon.reactor._pass()

    asyncio.run(one_pass())
    # the first line may have been written to the helper which asked, and went with its queue
    assert daemon.helper.lines() == []

    writes(daemon, OTHER)
    assert read_after_a_pass(daemon) == ['done']


def test_two_exits_in_a_row_leave_the_third_helper_answered(daemon: Daemon, exits: Exit) -> None:
    exits(ROUTE)
    exits(ROUTE, 'session ping')
    writes(daemon, OTHER)

    assert read_after_a_pass(daemon) == ['done']


def test_a_reset_of_the_successor_does_not_leave_it_unanswered(daemon: Daemon, exits: Exit) -> None:
    exits(ROUTE)
    writes(daemon, 'session reset')
    read_after_a_pass(daemon)

    assert daemon.send(OTHER) == ['done']


def test_an_event_reaches_the_successor_meanwhile(daemon: Daemon, exits: Exit) -> None:
    exits(ROUTE)

    daemon.reactor.processes.write(HELPER, 'neighbor up', daemon.neighbor(FIRST))

    assert read_after_a_pass(daemon) == ['neighbor up']


def test_the_shutdown_reaches_the_successor_meanwhile(daemon: Daemon, exits: Exit) -> None:
    exits(ROUTE)
    # what stopping a child process takes, which the pipe of these tests is not
    child: Any = daemon.helper
    child.stdout = child.stdin
    child.terminate = child.wait = lambda **_: None

    daemon.reactor.processes.terminate()

    assert '"shutdown"' in ''.join(daemon.helper.lines())
    assert daemon.reactor.asynchronous.ready(), 'nothing is scheduled which will never run'
