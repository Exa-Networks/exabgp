"""The CLI socket helper with the daemon which answers it: the reactor's own command handling.

The daemon does not answer in the order it is asked. `session ping` is answered as it is read
and `rib show` once all there was to read has been, so of the two sent together the second
is answered first. The helper gave the pong to nobody and the routes to who had asked for it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator

import pytest

from tests.api_daemon import HELPER, Daemon
from tests.cli_helper import Helper, received

SILENCE = 0.5
SLOW, FAST = 'rib show out', 'session ping'


class Both:
    """A helper, and the daemon it runs under, which works when told to."""

    def __init__(self, multi_client: bool) -> None:
        self.daemon = Daemon()
        self.helper = Helper(multi_client=multi_client)

    def run(self, *commands: str) -> list[str]:
        """One pass of the reactor over these commands: what it answered, given to the helper."""
        for command in commands:
            self.daemon.reactor.api.process(self.daemon.reactor, HELPER, command)
        asyncio.run(self.daemon._run_scheduled())
        lines = self.daemon.helper.lines()
        self.helper.daemon_says(''.join(f'{line}\n' for line in lines).encode())
        return lines

    def one_pass(self, command: str) -> None:
        """As the reactor does it: what is not run in this pass is left for the next."""
        reactor = self.daemon.reactor
        reactor.api.process(reactor, HELPER, command)
        asyncio.run(reactor.asynchronous._run_async())
        self.helper.daemon_says(''.join(f'{line}\n' for line in self.daemon.helper.lines()).encode())

    def run_until(self, last: str) -> None:
        """Run each command the helper gives, up to this one."""
        command = ''
        while command != last:
            command = self.helper.daemon_reads()
            self.run(command)

    def stop(self) -> None:
        self.helper.stop()
        self.daemon.close()


@pytest.fixture(params=[False, True], ids=['single', 'multi'])
def both(request: pytest.FixtureRequest) -> Iterator[Both]:
    both = Both(request.param)
    yield both
    both.stop()


def is_pong(answer: bytes) -> bool:
    line, *rest = answer.decode().splitlines()
    return 'pong' in json.loads(line) and rest == ['done']


def test_the_daemon_answers_the_ping_first(both: Both) -> None:
    # what the others rest on: if this changes, they no longer show anything
    lines = both.run(SLOW, FAST)
    assert 'pong' in lines[0]
    assert lines.count('done') == 2


def test_a_client_after_one_which_left_gets_its_own_answer(both: Both) -> None:
    first = both.helper.connect()
    first.sendall(f'{SLOW}\n'.encode())
    assert both.helper.daemon_reads() == SLOW
    first.close()
    second = both.helper.connect()
    second.sendall(f'{FAST}\n'.encode())
    # the daemon has yet to run the first: whatever it is given meanwhile, it runs with it
    given = both.helper.daemon_reads()
    both.run(SLOW, given)
    if given != FAST:
        both.run_until(FAST)
    assert is_pong(received(second, b'done\n'))
    assert received(second, b'\0', timeout=SILENCE) == b''


def test_a_command_put_off_to_a_later_pass_is_waited_for(both: Both) -> None:
    """A connection coming in holds back what is queued behind it, and another helper is ahead."""
    asynchronous = both.daemon.reactor.asynchronous

    async def nothing() -> None:
        return None

    def connection() -> Iterator[None]:
        yield None

    asynchronous.schedule('another helper', 'first', nothing())
    asynchronous.schedule('listener', 'checking for new connection(s)', connection())
    for _ in range(asynchronous.LIMIT + 1):
        asynchronous.schedule('another helper', 'more', nothing())

    first = both.helper.connect()
    first.sendall(f'{SLOW}\n'.encode())
    assert both.helper.daemon_reads() == SLOW
    both.one_pass(SLOW)
    first.close()
    second = both.helper.connect()
    second.sendall(f'{FAST}\n'.encode())
    command = ''
    while command != FAST:
        command = both.helper.daemon_reads()
        both.one_pass(command)
    assert is_pong(received(second, b'done\n'))
    assert received(second, b'\0', timeout=SILENCE) == b''


def test_two_clients_at_once_each_get_their_own() -> None:
    both = Both(multi_client=True)
    try:
        first, second = both.helper.connect(), both.helper.connect()
        first.sendall(f'{SLOW}\n'.encode())
        assert both.helper.daemon_reads() == SLOW
        second.sendall(f'{FAST}\n'.encode())
        given = both.helper.daemon_reads()
        both.run(SLOW, given)
        if given != FAST:
            both.run_until(FAST)
        routes = received(first, b'done\n')
        assert routes.endswith(b'done\n')
        assert b'pong' not in routes
        assert is_pong(received(second, b'done\n'))
    finally:
        both.stop()


def test_the_daemon_stopped_acknowledging(both: Both) -> None:
    both.daemon.reactor.processes.set_ack(HELPER, False)  # as it does when its answers are not read
    first = both.helper.connect()
    first.sendall(f'{FAST}\n'.encode())
    both.run_until(FAST)
    assert received(first, b'\n')
    first.close()
    second = both.helper.connect()
    second.sendall(b'session ack enable\n')
    both.run_until('session ack enable')
    assert received(second, b'done\n') == b'done\n'
