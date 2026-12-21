"""Every way out of the main loop closes the sessions, tells and stops the helpers, and cleans up.

Only a signal did. A ^C, a helper which could not be written to, a socket error or the last
peer going (tcp.attempts) left the loop at once: the peers saw a lost connection instead of a
Cease, no helper was told the sessions were down or that ExaBGP was stopping, the helpers were
left running and the pid file stayed. 5.x went through shutdown() whatever had ended the loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

os.environ['exabgp_log_enable'] = 'false'

from exabgp.bgp.message import Message
from exabgp.reactor.api.processes import ProcessError
from exabgp.reactor.api.response import Response
from exabgp.reactor.interrupt import Signal
from exabgp.reactor.loop import Reactor
from exabgp.rib import RIB
from exabgp.version import json as json_version
from tests import negotiation
from tests.session_pair import Pair, make_peer

NOTIFICATION = Message.CODE.NOTIFICATION.value
ADMINISTRATIVE_SHUTDOWN = bytes([6, 2])


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Give each test its RIBs, and put back the umask and directory which Daemon() sets."""
    monkeypatch.setattr(RIB, '_cache', {})
    umask, directory = os.umask(0o022), os.getcwd()
    yield
    os.umask(umask)
    os.chdir(directory)


class Helper:
    """A helper process as the reactor sees one: a pipe it writes to, and a child it stops."""

    def __init__(self, reactor: Any) -> None:
        self._reads, self._writes = os.pipe()
        os.set_blocking(self._reads, False)
        os.set_blocking(self._writes, False)
        self._reactor = reactor
        self.child = MagicMock()
        self.child.poll.return_value = None
        self.child.stdin.fileno.return_value = self._writes
        self.child.stdout.fileno.return_value = self._writes
        reactor.processes._async_mode = True
        reactor.processes._process[negotiation.PROCESS] = self.child
        reactor.processes._encoder[negotiation.PROCESS] = Response.JSON(json_version)

    def fail_once(self, failure: Exception) -> None:
        """Have the next write to the helper, which the main loop makes, raise `failure`."""

        def fileno() -> int:
            self.child.stdin.fileno.side_effect = None
            raise failure

        self.child.stdin.fileno.side_effect = fileno
        self._reactor.processes.write(negotiation.PROCESS, '{}')

    def told(self) -> list[Any]:
        """What the helper was told, in order: the state of a neighbor, or the notification."""
        with contextlib.suppress(BlockingIOError):
            lines = os.read(self._reads, 1 << 16).decode().splitlines()
            events = [json.loads(line) for line in lines]
            return [event.get('neighbor', {}).get('state') or event.get('notification') for event in events]
        return []

    def close(self) -> None:
        os.close(self._reads)
        os.close(self._writes)


def leave(way: str, reactor: Any, helper: Helper, loop_task: asyncio.Task[None]) -> None:
    """Have the main loop end in the way asked for."""
    if way == 'signal':
        reactor.signal.received = Signal.SHUTDOWN
    elif way == 'ctrl-c':
        loop_task.cancel()  # what asyncio.run() does to the main task on SIGINT
    elif way == 'helper':
        helper.fail_once(ProcessError())
    else:
        assert way == 'select'
        helper.fail_once(OSError(errno.EBADF, 'Bad file descriptor'))


@pytest.mark.parametrize(
    'way, exit_code',
    [
        ('signal', Reactor.Exit.normal),
        ('ctrl-c', Reactor.Exit.normal),
        ('helper', Reactor.Exit.process),
        ('select', Reactor.Exit.select),
    ],
)
def test_peers_and_helpers_are_told_whatever_ends_the_loop(way: str, exit_code: int, tmp_path: Path) -> None:
    async def scenario() -> tuple[list[tuple[int, bytes]], list[Any], int]:
        one, two = make_peer(1), make_peer(2)
        negotiation.api_asks(one.neighbor, 'neighbor-changes')
        reactor = one.reactor
        helper = Helper(reactor)
        reactor.daemon.pid = str(tmp_path / 'pid')
        assert reactor.daemon.savepid()
        async with Pair(one, two) as pair:
            theirs = await pair.hang()
            negotiation.received(theirs)
            # the session runs already: the reactor is given the peer and does not start it
            one._async_task = pair.tasks[0]
            reactor.register_peer('one', one)
            loop_task = asyncio.create_task(reactor._async_main_loop())
            await asyncio.sleep(0.05)
            leave(way, reactor, helper, loop_task)
            await asyncio.wait_for(loop_task, 5)
            sent = negotiation.messages(negotiation.received(theirs))
        told = helper.told()
        helper.close()
        assert helper.child.terminate.called, 'the helper was left running'
        assert not (tmp_path / 'pid').exists(), 'the pid file was left behind'
        return sent, told, reactor.exit_code

    sent, told, code = asyncio.run(scenario())
    assert [(kind, body[:2]) for kind, body in sent if kind == NOTIFICATION] == [
        (NOTIFICATION, ADMINISTRATIVE_SHUTDOWN)
    ]
    assert told[-2:] == ['down', 'shutdown'], 'the helper is told of the session, then of the end'
    assert told.count('down') == 1
    assert code == exit_code


def test_the_last_peer_going_stops_the_helpers(tmp_path: Path) -> None:
    """With tcp.attempts set, the reactor leaves once it has no peer left."""

    async def scenario() -> tuple[list[Any], int]:
        reactor, _ = negotiation.reactor()
        helper = Helper(reactor)
        reactor.daemon.pid = str(tmp_path / 'pid')
        assert reactor.daemon.savepid()
        reactor._stopping = True
        await asyncio.wait_for(reactor._async_main_loop(), 5)
        told = helper.told()
        helper.close()
        assert helper.child.terminate.called, 'the helper was left running'
        assert not (tmp_path / 'pid').exists(), 'the pid file was left behind'
        return told, reactor.exit_code

    assert asyncio.run(scenario()) == (['shutdown'], Reactor.Exit.normal)
