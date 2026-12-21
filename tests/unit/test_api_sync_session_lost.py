"""A command sent with `sync` is answered when the session it waits for ends.

The wait is for the routes to be on the wire, and only a flush ended it: a session which ended
first never flushes. The reactor waits for the commands it applies, so it waited too, and with
it the signals, the reload, every other helper and every incoming connection.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from exabgp.bgp.fsm import FSM
from exabgp.reactor.network.error import LostConnection
from tests.api_daemon import FIRST, HELPER, SECOND, Daemon

ANNOUNCE = 'announce route 10.0.0.0/24 next-hop 1.2.3.4 sync'
# how long the wait of a command is given to end, well above what it takes
PATIENCE_SECONDS = 2


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.establish()
    yield created
    created.close()


async def applying(daemon: Daemon, *commands: str) -> asyncio.Task[bool]:
    """What Reactor._pass awaits for these commands, run until it waits for the flush."""
    for command in commands:
        daemon.reactor.api.process(daemon.reactor, HELPER, command)
    task = asyncio.create_task(daemon.reactor.asynchronous._run_async())
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()
    assert daemon.neighbor(FIRST).rib.outgoing.flush_awaited()
    return task


async def ended(task: asyncio.Task[bool]) -> bool:
    done, _ = await asyncio.wait({task}, timeout=PATIENCE_SECONDS)
    if not done:
        task.cancel()
    return bool(done)


async def terminal_answers(daemon: Daemon) -> list[str]:
    await daemon.reactor.processes.flush_write_queue()
    return [line for line in daemon.helper.lines() if line in ('done', 'error')]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'command',
    [
        f'peer {FIRST} {ANNOUNCE}',
        f'peer {FIRST} withdraw route 10.0.0.0/24 sync',
        f'peer {FIRST} group {ANNOUNCE}',
    ],
)
async def test_a_session_lost_ends_the_wait(daemon: Daemon, command: str) -> None:
    task = await applying(daemon, command)
    daemon.peer(FIRST)._reset('closing connection', LostConnection('closed by the remote end'))
    assert await ended(task), 'the reactor still waits for a session which has ended'
    assert await terminal_answers(daemon) == ['done']


@pytest.mark.asyncio
async def test_a_route_not_sent_is_kept_for_the_next_session(daemon: Daemon) -> None:
    task = await applying(daemon, f'peer {FIRST} {ANNOUNCE}')
    daemon.peer(FIRST)._reset('closing connection', LostConnection('closed by the remote end'))
    assert await ended(task)
    assert daemon.announced(FIRST) == ['10.0.0.0/24']


@pytest.mark.asyncio
async def test_a_peer_disabled_behind_the_command_ends_the_wait(daemon: Daemon) -> None:
    """Written together, the peer is disabled before the announce runs, and no session follows."""
    task = await applying(daemon, f'peer {FIRST} {ANNOUNCE}', f'peer {FIRST} disable')
    peer = daemon.peer(FIRST)
    peer._reset('notification sent (6,2)', peer._teardown)
    assert await ended(task), 'the reactor still waits for a peer which is disabled'
    # one for each of the two commands
    assert await terminal_answers(daemon) == ['done', 'done']


@pytest.mark.asyncio
async def test_the_wait_for_the_other_peers_goes_on(daemon: Daemon) -> None:
    task = await applying(daemon, f'peer * {ANNOUNCE}')
    daemon.peer(FIRST)._reset('closing connection', LostConnection('closed by the remote end'))
    for _ in range(20):
        await asyncio.sleep(0)
    assert daemon.peer(SECOND).fsm == FSM.ESTABLISHED
    assert not task.done()
    daemon.neighbor(SECOND).rib.outgoing.fire_flush_callbacks()
    assert await ended(task)
    assert await terminal_answers(daemon) == ['done']
