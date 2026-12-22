"""A reload keeps a session whose `local-address auto` was resolved by its connection.

Protocol.connect() writes the address it connected from where NoNextHop said `auto`, so
the running neighbor no longer looked automatic. The same file reloaded compared as
modified and the session was reset, and the next connection was bound to the md5-ip which
the first one had rightly left alone.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from exabgp.bgp.fsm import FSM
from exabgp.bgp.neighbor import Neighbor
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.ip import IP
from exabgp.reactor.api.processes import Processes
from exabgp.reactor.loop import Reactor
from exabgp.reactor.network.outgoing import Outgoing
from exabgp.reactor.peer import Peer
from exabgp.rib import RIB
from tests import negotiation

DISCOVERED = '127.0.0.1'
OTHER = '127.0.0.9'


@pytest.fixture(autouse=True)
def isolated_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Connections open nothing: the address each was to be bound to is recorded here."""
    negotiation.needs_replaceable_methods()
    asked: list[str] = []

    async def establish(self: Outgoing) -> bool:
        asked.append(self.local)
        self.local = self.local or DISCOVERED
        return True

    monkeypatch.setattr(Outgoing, 'establish_async', establish)
    return asked


def text(local: str, extra: str = '') -> str:
    return (
        f'neighbor 127.0.0.2 {{ router-id 192.0.2.1; local-address {local}; local-as 65001; '
        f'peer-as 65002; {extra} family {{ ipv4 unicast; }} }}\n'
    )


class Daemon:
    """A real reactor over a configuration file, with its one peer established."""

    def __init__(self, path: Path, configuration: str) -> None:
        self.path = path
        self.path.write_text(configuration)
        self.reactor = Reactor(Configuration([str(path)]))
        self.reactor.processes = Processes()
        # nothing to listen on: these sessions are the ones we open
        self.reactor._ips = []
        assert self.reactor.reload(), str(self.reactor.configuration.error)
        self.peer = self.current()
        self.connect()

    def current(self) -> Peer:
        (peer,) = [peer for peer in self.reactor._peers.values() if not peer.stopping()]
        return peer

    def connect(self) -> None:
        asyncio.run(self.peer._connect())
        self.peer.fsm.change(FSM.ESTABLISHED)

    def reload(self, configuration: str) -> None:
        self.path.write_text(configuration)
        loaded = self.reactor.reload()
        assert loaded, str(self.reactor.configuration.error)


@pytest.fixture
def config(tmp_path: Path) -> Path:
    # a Reactor sets the umask of the process, so the file has to exist and stay writable
    path = tmp_path / 'exabgp.conf'
    path.touch(mode=0o600)
    return path


@pytest.mark.parametrize('local', ['auto', DISCOVERED])
def test_an_unchanged_reload_keeps_the_session(config: Path, bound: list[str], local: str) -> None:
    daemon = Daemon(config, text(local))
    before = daemon.peer.neighbor

    # twice: the neighbor the first reload brought is the one the second compares
    for _ in range(2):
        daemon.reload(text(local))

        assert daemon.current() is daemon.peer
        assert daemon.peer._teardown is None, f'the session is reset: {daemon.peer._teardown}'
        assert daemon.peer.neighbor is not before, 'the reload brought no neighbor, so this proves nothing'
        assert str(daemon.peer.neighbor.session.local_address) == DISCOVERED
        assert daemon.peer.proto is not None
        assert daemon.peer.proto.neighbor is daemon.peer.neighbor


@pytest.mark.parametrize('before,after', [('auto', OTHER), (DISCOVERED, OTHER), (OTHER, 'auto')])
def test_a_reload_which_changes_the_local_address_ends_the_session(
    config: Path, bound: list[str], before: str, after: str
) -> None:
    daemon = Daemon(config, text(before))

    daemon.reload(text(after))

    assert daemon.current() is not daemon.peer
    assert not daemon.peer._restart, 'the session on the old address goes on'


def test_another_change_still_resets_an_automatic_session(config: Path, bound: list[str]) -> None:
    daemon = Daemon(config, text('auto', 'hold-time 180;'))

    daemon.reload(text('auto', 'hold-time 90;'))

    assert daemon.current() is daemon.peer
    teardown = daemon.peer._teardown
    assert teardown is not None
    assert (teardown.code, teardown.subcode) == (6, 3)


def test_every_connection_of_an_automatic_session_is_bound_as_the_first(config: Path, bound: list[str]) -> None:
    daemon = Daemon(config, text('auto', f'md5-ip {OTHER}; md5-password secret;'))
    daemon.peer.proto = None
    daemon.connect()

    assert bound == ['', '']


def discovered(address: str) -> Neighbor:
    neighbor = negotiation.neighbor(local_address=None)
    connected = negotiation.neighbor(local_address=address)
    neighbor.session.adopt_discovery(connected.session)
    return neighbor


def test_neighbors_differ_by_a_configured_local_address() -> None:
    running = discovered(DISCOVERED)

    assert running == negotiation.neighbor(local_address=None)
    assert running == discovered(OTHER)
    assert running != negotiation.neighbor(local_address=OTHER)
    assert negotiation.neighbor(local_address=DISCOVERED) != negotiation.neighbor(local_address=None)


def test_a_configured_local_address_is_not_replaced_by_the_one_in_use() -> None:
    configured = negotiation.neighbor(local_address=OTHER)

    configured.session.adopt_discovery(discovered(DISCOVERED).session)

    assert configured.session.local_address == IP.from_string(OTHER)
    assert not configured.session.local_automatic
