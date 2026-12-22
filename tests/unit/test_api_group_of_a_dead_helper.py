"""The group a helper left open when it exited is not the group of the one after it.

What a helper wrote is queued when it is read and applied by the next pass of the reactor.
The group of a helper which exited was cleared at once, before the commands it had left in the
queue: a `group start` among them opened a group nobody would ever end. The helper started in
its place had each of its routes answered `done` and held in that group, never announced.
Cleared at once, a group begun by an earlier read was also lost to its own `group end`.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from typing import Any, cast

import pytest

from exabgp.reactor.api.command import group
from exabgp.reactor.api.processes import Processes
from exabgp.rib import RIB
from tests.api_daemon import FIRST, HELPER, Daemon
from tests.negotiation import needs_replaceable_methods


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


@pytest.fixture(params=[('json', 'peer * announce'), ('text', 'announce')], ids=['v6', 'v4'])
def announce(request: pytest.FixtureRequest) -> tuple[str, str]:
    return cast('tuple[str, str]', request.param)


@pytest.fixture
def daemon(announce: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[Daemon]:
    monkeypatch.setattr(RIB, '_cache', {})
    built = Daemon(encoder=announce[0])
    yield built
    built.close()


def exits(daemon: Daemon, data: bytes, monkeypatch: pytest.MonkeyPatch, on_exit: str = 'keep') -> None:
    """The running helper writes `data` and exits, and is respawned: the same pipe is then its successor's."""
    needs_replaceable_methods()
    processes = daemon.reactor.processes
    successor: Any = daemon.helper
    section = dict(processes._configuration[HELPER], run=['/usr/bin/true'], respawn=True)
    section['on-exit'] = on_exit
    processes._configuration[HELPER] = section
    processes._restart[HELPER] = True
    processes.respawn_number = 5
    processes._process[HELPER] = cast(Any, Exited(data))

    def spawned(_: Processes, process: str, run: Any, child_env: dict[str, str]) -> None:
        processes._process[process] = successor

    monkeypatch.setattr(Processes, '_spawn', spawned)
    monkeypatch.setattr(Processes, '_update_fds', lambda _: None)
    processes._async_reader_callback(HELPER)
    assert cast(Any, processes._process[HELPER]) is successor


def apply(daemon: Daemon) -> None:
    """One pass of the reactor over what was queued."""
    asyncio.run(daemon.reactor._pass())


@pytest.fixture(autouse=True)
def no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """The passes are about the commands: no peer connects."""
    from exabgp.reactor.loop import Reactor

    monkeypatch.setattr(Reactor, 'active_peers', lambda _: set())


@pytest.mark.parametrize('on_exit', ['keep', 'withdraw'])
def test_the_successor_is_not_in_the_group(
    daemon: Daemon, announce: tuple[str, str], monkeypatch: pytest.MonkeyPatch, on_exit: str
) -> None:
    line = f'{announce[1]} route 10.1.0.0/24 next-hop 1.2.3.4'
    exits(daemon, f'group start\n{line}\n'.encode(), monkeypatch, on_exit)
    apply(daemon)
    daemon.helper.lines()

    assert not group.is_grouping(HELPER)
    assert daemon.send(f'{announce[1]} route 10.2.0.0/24 next-hop 1.2.3.4') == ['done']
    assert daemon.announced(FIRST) == ['10.2.0.0/24']


def test_a_group_ended_by_its_last_lines_is_applied_whole(
    daemon: Daemon, announce: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon.send('group start')
    daemon.send(f'{announce[1]} route 10.1.0.0/24 next-hop 1.2.3.4')

    line = f'{announce[1]} route 10.2.0.0/24 next-hop 1.2.3.4'
    exits(daemon, f'{line}\ngroup end\n'.encode(), monkeypatch)
    apply(daemon)

    assert daemon.announced(FIRST) == ['10.1.0.0/24', '10.2.0.0/24']
    assert not group.is_grouping(HELPER)


def test_a_group_left_open_with_nothing_queued_is_dropped_at_once(
    daemon: Daemon, announce: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    daemon.send('group start')

    exits(daemon, b'', monkeypatch)

    assert not group.is_grouping(HELPER)


def test_the_group_of_the_successor_is_its_own(
    daemon: Daemon, announce: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its commands are queued behind those of the helper before it, in the same pass."""
    exits(daemon, b'group start\n', monkeypatch)
    queue = daemon.reactor.processes._command_queue
    queue.append((HELPER, 'group start'))
    queue.append((HELPER, f'{announce[1]} route 10.2.0.0/24 next-hop 1.2.3.4'))

    apply(daemon)

    assert group.is_grouping(HELPER)
    daemon.send('group end')
    assert daemon.announced(FIRST) == ['10.2.0.0/24']
