"""Tests for Reactor.restart() neighbor, RIB, shutdown, and listener synchronization."""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.message.update.nlri.inet import INET
from exabgp.configuration.configuration import Configuration
from exabgp.environment import getenv
from exabgp.logger.option import option
from exabgp.protocol.family import AFI, SAFI, Family
from exabgp.protocol.ip import IP
from exabgp.reactor.api.processes import Processes
from exabgp.reactor.loop import Reactor
from exabgp.reactor.network.outgoing import Outgoing
from exabgp.reactor.peer import Peer
from exabgp.reactor.protocol import Protocol
from exabgp.rib import RIB
from tests.negotiation import needs_replaceable_methods


def _free_ports(count: int) -> list[int]:
    held = [socket.create_server(('127.0.0.1', 0)) for _ in range(count)]
    ports = [sock.getsockname()[1] for sock in held]
    for sock in held:
        sock.close()
    return ports


def _neighbor_block(
    peer_ip: str,
    *,
    local_ip: str = '127.0.0.1',
    hold_time: int = 180,
    listen: int = 0,
    passive: bool = True,
    shutdown: bool = False,
    manual_eor: bool = False,
    static_prefix: str = '',
) -> str:
    lines = [
        f'neighbor {peer_ip} {{',
        f'    router-id {local_ip};',
        f'    local-address {local_ip};',
        '    local-as 65001;',
        '    peer-as 65002;',
        f'    hold-time {hold_time};',
        f'    passive {"true" if passive else "false"};',
        '    family { ipv4 unicast; }',
    ]
    if listen:
        lines.append(f'    listen {listen};')
    if shutdown:
        lines.append('    shutdown true;')
    if manual_eor:
        lines.append('    manual-eor true;')
    if static_prefix:
        lines.append(f'    static {{ route {static_prefix} next-hop {local_ip}; }}')
    lines.append('}')
    return '\n'.join(lines) + '\n'


def _bound(reactor: Reactor) -> set[tuple[str, int]]:
    return {(local, port) for (local, port, _, _, _) in reactor.listener._sockets.values()}


def _cached_prefixes(peer: Peer) -> set[str]:
    return {
        str(route.nlri.cidr) for route in peer.neighbor.rib.outgoing.cached_routes() if isinstance(route.nlri, INET)
    }


class TestReactorRestart(unittest.TestCase):
    """Verify Reactor.restart() keeps peers, configuration neighbors, shutdown state, and listeners in sync."""

    _saved_logger: Any
    _saved_formater: Any
    _saved_rib_cache: dict[str, RIB]
    _saved_env: dict[str, str | None]
    _saved_umask: int
    _tmpdir: tempfile.TemporaryDirectory[str]
    _reactors: list[Reactor]

    def setUp(self) -> None:
        self._saved_umask = os.umask(0o022)
        self._saved_logger = option.logger
        self._saved_formater = option.formater
        option.logger = Mock()
        option.formater = Mock(return_value='formatted message')
        self._saved_rib_cache = dict(RIB._cache)
        RIB._cache.clear()
        self._saved_env = {k: os.environ.get(k) for k in ('exabgp_cli_pipe', 'exabgp_cli_socket')}
        os.environ.pop('exabgp_cli_pipe', None)
        os.environ.pop('exabgp_cli_socket', None)
        self._tmpdir = tempfile.TemporaryDirectory()
        self._reactors = []

    def tearDown(self) -> None:
        for reactor in self._reactors:
            reactor.listener.stop()
        self._reactors.clear()
        self._tmpdir.cleanup()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        RIB._cache.clear()
        RIB._cache.update(self._saved_rib_cache)
        option.logger = self._saved_logger
        option.formater = self._saved_formater
        os.umask(self._saved_umask)

    def _build_reactor(self, config_text: str) -> tuple[Reactor, Path, int]:
        global_port = _free_ports(1)[0]
        config_path = Path(self._tmpdir.name) / 'exabgp.conf'
        config_path.write_text(config_text, encoding='utf-8')
        configuration = Configuration([str(config_path)])
        reactor = Reactor(configuration)
        reactor.processes = Processes()
        reactor._ips = [IP.from_string('127.0.0.1')]
        reactor._port = global_port
        self._reactors.append(reactor)
        self.assertTrue(reactor.reload(), str(configuration.error))
        return reactor, config_path, global_port

    def test_restart_replaces_peer_neighbor_so_api_queues_and_config_stay_in_sync(self) -> None:
        """Restart must pass the reloaded Neighbor to Peer.reestablish().

        Without passing the reloaded Neighbor, peer.neighbor stays on the pre-restart
        object while configuration.neighbors holds the new one, so API inject_eor() and
        inject_refresh() enqueue onto a Neighbor the peer never reads and config edits
        are ignored.
        """
        initial = _neighbor_block('127.0.0.2', hold_time=180, manual_eor=True, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_neighbor = peer.neighbor
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        updated = _neighbor_block('127.0.0.2', hold_time=90, manual_eor=True, static_prefix='10.0.2.0/24')
        config_path.write_text(updated, encoding='utf-8')

        reactor.restart()

        new_neighbor = reactor.configuration.neighbors[key]
        self.assertIsNot(new_neighbor, old_neighbor)
        self.assertIs(peer._neighbor, new_neighbor)
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
        self.assertTrue(peer._restarted)

        # Before teardown finishes, the staged Neighbor keeps the previous baseline.
        self.assertIs(new_neighbor.previous, old_neighbor)

        # Simulate session teardown completing before the next session starts.
        peer._prepare_next_session()

        self.assertIs(peer.neighbor, new_neighbor)
        self.assertEqual(int(peer.neighbor.hold_time), 90)
        self.assertIsNone(peer.neighbor.previous)
        self.assertEqual(_cached_prefixes(peer), {'10.0.2.0/24'})

        # API-injected EOR and route-refresh must land on the peer's active Neighbor.
        family = Family(AFI.ipv4, SAFI.unicast)
        refresh = RouteRefresh.make_route_refresh(AFI.ipv4, SAFI.unicast)
        self.assertTrue(reactor.configuration.inject_eor([key], family))
        self.assertTrue(reactor.configuration.inject_refresh([key], [refresh]))
        self.assertEqual(len(peer.neighbor.eor), 1)
        self.assertEqual(len(peer.neighbor.refresh), 1)

    def test_restart_adds_new_neighbor_removes_old_and_updates_listeners(self) -> None:
        """Restart must add new neighbors, remove deleted ones, and reconcile listen ports."""
        port_a, port_b = _free_ports(2)
        initial = _neighbor_block('127.0.0.2', listen=port_a)
        reactor, config_path, global_port = self._build_reactor(initial)

        (key_a,) = reactor.configuration.neighbors.keys()
        self.assertIn(('127.0.0.1', port_a), _bound(reactor))

        replacement = _neighbor_block('127.0.0.3', listen=port_b)
        config_path.write_text(replacement, encoding='utf-8')

        reactor.restart()

        (key_b,) = reactor.configuration.neighbors.keys()
        self.assertNotEqual(key_a, key_b)
        self.assertIn(key_b, reactor._peers)
        self.assertIs(reactor._peers[key_b].neighbor, reactor.configuration.neighbors[key_b])
        self.assertTrue(reactor._peers[key_a].stopping())
        self.assertIn(key_a, reactor.active_peers())
        self.assertEqual(_bound(reactor), {('127.0.0.1', global_port), ('127.0.0.1', port_b)})

    def test_restart_applies_shutdown_true_with_administrative_shutdown(self) -> None:
        """Enabling shutdown alongside config edits must keep Cease (6, 2) and operator flag."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, shutdown=False)
        reactor, config_path, _ = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        self.assertFalse(peer.disabled())

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, shutdown=True), encoding='utf-8')

        reactor.restart()

        self.assertTrue(peer.disabled())
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 2))
        self.assertTrue(peer._teardown_by_operator)
        self.assertIs(peer._neighbor, reactor.configuration.neighbors[key])

        peer._prepare_next_session()

        self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
        self.assertEqual(int(peer.neighbor.hold_time), 90)
        self.assertIsNone(peer._neighbor)

    def test_restart_applies_shutdown_false_re_enabling_disabled_peer(self) -> None:
        """Clearing shutdown before restart must enable the peer with the new Neighbor."""
        initial = _neighbor_block('127.0.0.2', shutdown=True)
        reactor, config_path, _ = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        self.assertTrue(peer.disabled())

        config_path.write_text(_neighbor_block('127.0.0.2', shutdown=False, hold_time=120), encoding='utf-8')

        reactor.restart()

        self.assertFalse(peer.disabled())
        self.assertIsNone(peer._teardown)
        self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
        self.assertEqual(int(peer.neighbor.hold_time), 120)

    def test_restart_reestablishes_unchanged_neighbor_with_new_instance(self) -> None:
        """Even when config text is unchanged, restart must tear down and swap to the new Neighbor."""
        config_text = _neighbor_block('127.0.0.2', hold_time=180)
        reactor, _, _ = self._build_reactor(config_text)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_neighbor = peer.neighbor
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        reactor.restart()

        new_neighbor = reactor.configuration.neighbors[key]
        self.assertIsNot(new_neighbor, old_neighbor)
        self.assertIs(peer._neighbor, new_neighbor)
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))

    def test_restart_updates_unconnected_passive_peer_immediately_without_teardown(self) -> None:
        """An unconnected passive peer must swap Neighbor immediately with no pending teardown."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, manual_eor=True)
        reactor, config_path, _ = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, manual_eor=True), encoding='utf-8')

        reactor.restart()

        new_neighbor = reactor.configuration.neighbors[key]
        self.assertIs(peer.neighbor, new_neighbor)
        self.assertEqual(int(peer.neighbor.hold_time), 90)
        self.assertIsNone(peer._neighbor)
        self.assertIsNone(peer._teardown)

        family = Family(AFI.ipv4, SAFI.unicast)
        refresh = RouteRefresh.make_route_refresh(AFI.ipv4, SAFI.unicast)
        self.assertTrue(reactor.configuration.inject_eor([key], family))
        self.assertTrue(reactor.configuration.inject_refresh([key], [refresh]))
        self.assertEqual(len(peer.neighbor.eor), 1)
        self.assertEqual(len(peer.neighbor.refresh), 1)

    def test_reload_passive_to_active_makes_peer_active_immediately(self) -> None:
        """Switching passive true -> false on an idle peer must take effect without waiting for a connection."""
        initial = _neighbor_block('127.0.0.2', passive=True)
        reactor, config_path, _ = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        self.assertNotIn(key, reactor.active_peers())

        config_path.write_text(_neighbor_block('127.0.0.2', passive=False), encoding='utf-8')

        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
        self.assertFalse(peer.neighbor.session.passive)
        self.assertIsNone(peer._teardown)
        self.assertIn(key, reactor.active_peers())

    def test_restart_preserves_api_disabled_peer(self) -> None:
        """A peer disabled via API (shutdown false in config) keeps its (6, 2) teardown across restart."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, shutdown=False)
        reactor, config_path, _ = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.disable(Notify(6, 2, 'maintenance'))

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, shutdown=False), encoding='utf-8')

        reactor.restart()

        self.assertTrue(peer.disabled())
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 2))
        self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
        self.assertEqual(int(peer.neighbor.hold_time), 90)

    def test_restart_resets_backoff_delay_on_unconnected_active_peer(self) -> None:
        """Restarting an unconnected active peer swaps Neighbor immediately and resets backoff delay."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, config_path, _ = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer._delay.increase()
        peer._delay.increase()
        self.assertGreater(peer._delay._next, 0)

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, passive=False), encoding='utf-8')

        reactor.restart()

        self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
        self.assertEqual(int(peer.neighbor.hold_time), 90)
        self.assertIsNone(peer._teardown)
        self.assertEqual(peer._delay._next, 0)

    def test_restart_invalid_config_preserves_running_peers_and_listeners(self) -> None:
        """A syntax error during restart must leave existing peers and sockets untouched."""
        port_a = _free_ports(1)[0]
        initial = _neighbor_block('127.0.0.2', listen=port_a)
        reactor, config_path, global_port = self._build_reactor(initial)

        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_neighbor = peer.neighbor

        config_path.write_text('neighbor 127.0.0.2 { invalid-keyword !!! }\n', encoding='utf-8')

        reactor.restart()

        self.assertIs(peer.neighbor, old_neighbor)
        self.assertIsNone(peer._neighbor)
        self.assertIsNone(peer._teardown)
        self.assertEqual(_bound(reactor), {('127.0.0.1', global_port), ('127.0.0.1', port_a)})

    def test_global_passive_idle_peer_reconfigures_immediately(self) -> None:
        """Under exabgp.bgp.passive, a spinning _session_task with proto=None is not an active session."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_passive = getenv().bgp.passive

        async def scenario() -> None:
            getenv().bgp.passive = True
            try:
                peer._session_task = asyncio.create_task(peer._establish())
                await asyncio.sleep(0.02)
                self.assertIsNone(peer.proto)
                self.assertFalse(peer.has_session())

                config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, passive=False), encoding='utf-8')
                self.assertTrue(reactor.reload(), str(reactor.configuration.error))

                self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
                self.assertEqual(int(peer.neighbor.hold_time), 90)
                self.assertIsNone(peer._teardown)
                await asyncio.sleep(0)
                assert peer._session_task is not None
                self.assertTrue(peer._session_task.cancelled())

                config_path.write_text(_neighbor_block('127.0.0.2', hold_time=60, passive=False), encoding='utf-8')
                peer._session_task = asyncio.create_task(peer._establish())
                await asyncio.sleep(0.02)
                reactor.restart()

                self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
                self.assertEqual(int(peer.neighbor.hold_time), 60)
                self.assertIsNone(peer._teardown)
                await asyncio.sleep(0)
                assert peer._session_task is not None
                self.assertTrue(peer._session_task.cancelled())
            finally:
                if peer._session_task is not None and not peer._session_task.done():
                    peer._session_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await peer._session_task
                getenv().bgp.passive = old_passive

        asyncio.run(scenario())

    def test_reload_and_restart_cancel_inflight_connect_and_reset_delay(self) -> None:
        """Cancelling an in-flight _connect() closes its socket and keeps backoff reset."""
        needs_replaceable_methods()
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        sock_a, sock_b = socket.socketpair()
        connected_event = asyncio.Event()
        never_finish = asyncio.Event()
        old_passive = getenv().bgp.passive

        async def fake_connect(proto_self: Protocol) -> bool:
            conn = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
            conn.io = sock_a
            proto_self.connection = conn
            connected_event.set()
            await never_finish.wait()
            return False

        async def scenario() -> None:
            getenv().bgp.passive = False
            try:
                peer._delay.increase()
                peer._delay.increase()
                self.assertGreater(peer._delay._next, 0)
                with patch.object(Protocol, 'connect', fake_connect):
                    peer._session_task = asyncio.create_task(peer._connect())
                    await asyncio.wait_for(connected_event.wait(), timeout=2.0)

                    config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, passive=False), encoding='utf-8')
                    self.assertTrue(reactor.reload(), str(reactor.configuration.error))

                    self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
                    self.assertIsNone(peer._teardown)
                    self.assertEqual(peer._delay._next, 0)
                    with self.assertRaises(asyncio.CancelledError):
                        await peer._session_task
                    self.assertEqual(sock_a.fileno(), -1)
                    self.assertEqual(peer._delay._next, 0)
            finally:
                getenv().bgp.passive = old_passive
                sock_a.close()
                sock_b.close()

        asyncio.run(scenario())

    def test_disable_during_inflight_connect_cancels_and_parks_peer_run(self) -> None:
        """Disabling mid-_connect() cancels the attempt, closes the socket, and keeps Peer.run() alive."""
        needs_replaceable_methods()
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, _, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        sock_a, sock_b = socket.socketpair()
        connected_event = asyncio.Event()
        never_finish = asyncio.Event()
        old_passive = getenv().bgp.passive

        async def fake_connect(proto_self: Protocol) -> bool:
            conn = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
            conn.io = sock_a
            proto_self.connection = conn
            connected_event.set()
            await never_finish.wait()
            return False

        async def scenario() -> None:
            getenv().bgp.passive = False
            task = asyncio.create_task(peer.run())
            try:
                with patch.object(Protocol, 'connect', fake_connect):
                    await asyncio.wait_for(connected_event.wait(), timeout=2.0)
                    peer.disable(Notify(6, 2, 'maintenance'))
                    await asyncio.sleep(0.05)

                    self.assertFalse(task.done())
                    self.assertEqual(sock_a.fileno(), -1)
                    self.assertTrue(peer.disabled())
                    self.assertIsNone(peer._teardown)
            finally:
                peer.stop()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                getenv().bgp.passive = old_passive
                sock_a.close()
                sock_b.close()

        asyncio.run(scenario())

    def test_disable_and_reenable_reloads_do_not_leak_removed_static_route(self) -> None:
        """Removing a static route alongside shutdown=true must not resurrect it on re-enable."""
        initial = _neighbor_block('127.0.0.2', shutdown=False, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        self.assertEqual(_cached_prefixes(peer), {'10.0.1.0/24'})

        config_path.write_text(_neighbor_block('127.0.0.2', shutdown=True), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer._close('closing')
        peer._prepare_next_session()
        self.assertEqual(_cached_prefixes(peer), set())

        config_path.write_text(_neighbor_block('127.0.0.2', shutdown=False), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertEqual(_cached_prefixes(peer), set())

    def test_reestablish_followed_by_idle_reload_does_not_leak_removed_static_route(self) -> None:
        """Applying neighbor.previous in _prepare_next_session() prevents idle reload from losing deletions."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer._close('closing')
        peer._prepare_next_session()
        self.assertEqual(_cached_prefixes(peer), set())

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=60), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertEqual(_cached_prefixes(peer), set())

    def test_back_to_back_reloads_while_established_preserve_route_baseline(self) -> None:
        """Two reloads before teardown must preserve the first reload's previous route baseline."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=60), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        peer._close('closing')
        peer._prepare_next_session()
        self.assertEqual(_cached_prefixes(peer), set())

    def test_quick_disable_then_enable_reload_reestablishes_modified_session(self) -> None:
        """Enabling before teardown after a modified shutdown reload must switch to (6, 3) reestablish."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, shutdown=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, shutdown=True), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertTrue(peer.disabled())

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, shutdown=False), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        self.assertFalse(peer.disabled())
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
        self.assertIs(peer._neighbor, reactor.configuration.neighbors[key])

    def test_api_disable_reload_modified_then_api_enable_reestablishes(self) -> None:
        """API enable after a deferred modified reload switches teardown from (6, 2) to (6, 3)."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, shutdown=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        peer.disable(Notify(6, 2, 'maintenance'))
        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, shutdown=False), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer._restarted = False

        peer.enable()

        self.assertFalse(peer.disabled())
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
        self.assertFalse(peer._teardown_by_operator)
        self.assertTrue(peer._restarted)

    def test_api_disable_reload_route_only_then_api_enable_applies_reload(self) -> None:
        """A route-only reload deferred while disabled is applied by _apply_reload() after enable()."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        peer.disable(Notify(6, 2, 'maintenance'))
        config_path.write_text(
            _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.2.0/24'), encoding='utf-8'
        )
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer.enable()

        self.assertIsNone(peer._teardown)
        new_neighbor = reactor.configuration.neighbors[key]
        self.assertIs(peer._neighbor, new_neighbor)
        peer._apply_reload()
        self.assertIs(peer.neighbor, new_neighbor)
        self.assertIsNone(peer._neighbor)
        self.assertEqual(_cached_prefixes(peer), {'10.0.2.0/24'})

    def test_reload_active_to_passive_preserves_delay_and_parks_peer_run(self) -> None:
        """Switching passive false -> true keeps backoff delay and stops Peer.run() from dialing."""
        initial = _neighbor_block('127.0.0.2', passive=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer._delay.increase()
        peer._delay.increase()
        initial_delay = peer._delay._next
        self.assertGreater(initial_delay, 0)

        config_path.write_text(_neighbor_block('127.0.0.2', passive=True), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        self.assertEqual(peer._delay._next, initial_delay)
        self.assertNotIn(key, reactor.active_peers())

        called = False

        async def fail_if_connect(proto_self: Protocol) -> bool:
            nonlocal called
            called = True
            return False

        async def scenario() -> None:
            with patch.object(Protocol, 'connect', fail_if_connect):
                task = asyncio.create_task(peer.run())
                try:
                    await asyncio.sleep(0.15)
                    self.assertFalse(called)
                finally:
                    peer.stop()
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task

        asyncio.run(scenario())

    def test_reload_and_reestablish_drop_held_contender(self) -> None:
        """A held contender without an active proto must be dropped on modified reload and reestablish."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=True)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]

        async def scenario() -> None:
            sock_a, sock_b = socket.socketpair()
            sock_c, sock_d = socket.socketpair()
            try:
                contender = Protocol(peer)
                conn_a = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
                conn_a.io = sock_a
                contender.connection = conn_a
                peer._contender = contender
                peer._contender_task = asyncio.create_task(asyncio.sleep(60))
                await asyncio.sleep(0)

                config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, passive=True), encoding='utf-8')
                self.assertTrue(reactor.reload(), str(reactor.configuration.error))
                await asyncio.sleep(0)

                self.assertIsNone(peer._contender)
                self.assertIsNone(peer._contender_task)
                self.assertEqual(sock_a.fileno(), -1)
                self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])

                contender2 = Protocol(peer)
                conn_c = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
                conn_c.io = sock_c
                contender2.connection = conn_c
                peer._contender = contender2
                peer._contender_task = asyncio.create_task(asyncio.sleep(60))
                await asyncio.sleep(0)

                peer.reestablish()
                await asyncio.sleep(0)

                self.assertIsNone(peer._contender)
                self.assertIsNone(peer._contender_task)
                self.assertEqual(sock_c.fileno(), -1)
            finally:
                sock_a.close()
                sock_b.close()
                sock_c.close()
                sock_d.close()

        asyncio.run(scenario())

    def test_readding_removed_stopping_peer_creates_fresh_peer(self) -> None:
        """Re-adding a neighbor while its old stopping() peer is still in _peers replaces it cleanly."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=True)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        old_peer = reactor._peers[key]

        async def scenario() -> None:
            old_peer._async_task = asyncio.create_task(asyncio.sleep(60))
            await asyncio.sleep(0)

            config_path.write_text(_neighbor_block('127.0.0.3', hold_time=180, passive=True), encoding='utf-8')
            self.assertTrue(reactor.reload(), str(reactor.configuration.error))
            self.assertTrue(old_peer.stopping())
            self.assertIn(key, reactor._peers)

            config_path.write_text(initial, encoding='utf-8')
            self.assertTrue(reactor.reload(), str(reactor.configuration.error))

            new_peer = reactor._peers[key]
            self.assertIsNot(new_peer, old_peer)
            self.assertFalse(new_peer.stopping())
            self.assertTrue(new_peer._restart)
            self.assertIsNone(new_peer._teardown)
            await asyncio.sleep(0)
            assert old_peer._async_task is not None
            self.assertTrue(old_peer._async_task.cancelled())

        asyncio.run(scenario())

    def test_restarted_flag_on_unconnected_peer_for_restart_vs_reload(self) -> None:
        """restart() sets _restarted=True on unconnected enabled peers; reload() and disabled restart() do not."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer._restarted = False

        # Unchanged reload
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertFalse(peer._restarted)

        # Modified reload
        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=120, passive=False), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertFalse(peer._restarted)

        # Restart on enabled peer sets _restarted
        reactor.restart()
        self.assertTrue(peer._restarted)

        # Restart on disabled peer leaves _restarted False
        peer._restarted = False
        peer.disable(Notify(6, 2, 'maintenance'))
        reactor.restart()
        self.assertFalse(peer._restarted)

    def test_reload_modified_connected_peer_reestablishes(self) -> None:
        """reload() (reestablish_all=False) on a connected modified peer must call reestablish()."""
        initial = _neighbor_block('127.0.0.2', hold_time=180)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
        self.assertIs(peer._neighbor, reactor.configuration.neighbors[key])

    def test_reset_delay_matrix_on_unconnected_active_peer(self) -> None:
        """Verify reset_delay covers all combinations of disabled, reestablish_all, and modified."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]

        # Unchanged reload: preserve delay
        peer._delay.increase()
        peer._delay.increase()
        saved = peer._delay._next
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertEqual(peer._delay._next, saved)

        # Unchanged restart: reset delay
        reactor.restart()
        self.assertEqual(peer._delay._next, 0)

        # Modified reload: reset delay
        peer._delay.increase()
        peer._delay.increase()
        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, passive=False), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertEqual(peer._delay._next, 0)

        # Disabled restart (modified): preserve delay
        peer.disable(Notify(6, 2, 'maintenance'))
        peer._delay.increase()
        peer._delay.increase()
        saved = peer._delay._next
        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=60, passive=False), encoding='utf-8')
        reactor.restart()
        self.assertEqual(peer._delay._next, saved)

    def test_back_to_back_reloads_withdraw_intermediate_static_routes(self) -> None:
        """Back-to-back reloads [A] -> [B] -> [C] must withdraw B as well as A, and reestablish(None) keeps staging."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        config_path.write_text(
            _neighbor_block('127.0.0.2', hold_time=90, static_prefix='10.0.2.0/24'), encoding='utf-8'
        )
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        config_path.write_text(
            _neighbor_block('127.0.0.2', hold_time=60, static_prefix='10.0.3.0/24'), encoding='utf-8'
        )
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        # reestablish() without a neighbor argument must not discard the staged reload.
        staged = reactor.configuration.neighbors[key]
        peer.reestablish()
        self.assertIs(peer._neighbor, staged)

        peer._close('closing')
        peer._prepare_next_session()
        self.assertEqual(_cached_prefixes(peer), {'10.0.3.0/24'})

        # Same invariant for route-only back-to-back reloads applied via _apply_reload().
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        config_path.write_text(
            _neighbor_block('127.0.0.2', hold_time=60, static_prefix='10.0.4.0/24'), encoding='utf-8'
        )
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        config_path.write_text(
            _neighbor_block('127.0.0.2', hold_time=60, static_prefix='10.0.5.0/24'), encoding='utf-8'
        )
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer._apply_reload()
        self.assertEqual(_cached_prefixes(peer), {'10.0.5.0/24'})

    def test_teardown_then_modified_reload_during_connect_keeps_peer_alive(self) -> None:
        """Restartable teardown + modified reload mid-_connect() must not exit Peer.run() or drop the peer."""
        needs_replaceable_methods()
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        sock_a, sock_b = socket.socketpair()
        connected_event = asyncio.Event()
        never_finish = asyncio.Event()
        old_passive = getenv().bgp.passive

        async def fake_connect(proto_self: Protocol) -> bool:
            conn = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
            conn.io = sock_a
            proto_self.connection = conn
            connected_event.set()
            await never_finish.wait()
            return False

        async def scenario() -> None:
            getenv().bgp.passive = False
            try:
                with patch.object(Protocol, 'connect', fake_connect):
                    peer.start_async_task()
                    await asyncio.wait_for(connected_event.wait(), timeout=2.0)

                    peer.teardown(Notify(6, 4))
                    config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, passive=False), encoding='utf-8')
                    self.assertTrue(reactor.reload(), str(reactor.configuration.error))
                    await asyncio.sleep(0.05)

                    assert peer._async_task is not None
                    self.assertFalse(peer._async_task.done())
                    self.assertTrue(peer._restart)
                    self.assertIsNone(peer._teardown)
                    await reactor._run_async_peers()
                    self.assertIn(key, reactor._peers)
            finally:
                peer.stop()
                if peer._async_task is not None and not peer._async_task.done():
                    peer._async_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await peer._async_task
                getenv().bgp.passive = old_passive
                sock_a.close()
                sock_b.close()

        asyncio.run(scenario())

    def test_quick_disable_edit_then_enable_revert_does_not_teardown_established_session(self) -> None:
        """Reverting shutdown+edits back to the live Neighbor must not spuriously tear down the session."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, shutdown=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, shutdown=True), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertTrue(peer.disabled())

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=180, shutdown=False), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        self.assertFalse(peer.disabled())
        self.assertIsNone(peer._teardown)
        self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])

    def test_api_disable_restart_unchanged_then_api_enable_reestablishes(self) -> None:
        """API enable after restart() on an unchanged disabled active session must trigger (6, 3) reestablish."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, shutdown=False)
        reactor, _, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        peer._restarted = False

        peer.disable(Notify(6, 2, 'maintenance'))
        reactor.restart()
        self.assertTrue(peer.disabled())
        self.assertTrue(peer._deferred_reestablish)

        peer.enable()

        self.assertFalse(peer.disabled())
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
        self.assertFalse(peer._teardown_by_operator)
        self.assertTrue(peer._restarted)
        self.assertFalse(peer._deferred_reestablish)

    def test_global_passive_disable_resets_fsm_to_idle_and_reports_disabled(self) -> None:
        """Disabling under exabgp.bgp.passive must reset FSM to IDLE so cli_data reports DISABLED."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, _, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_passive = getenv().bgp.passive

        async def scenario() -> None:
            getenv().bgp.passive = True
            task = asyncio.create_task(peer.run())
            try:
                await asyncio.sleep(0.02)
                self.assertEqual(peer.fsm, FSM.ACTIVE)
                peer.disable(Notify(6, 2, 'maintenance'))
                await asyncio.sleep(0.05)

                self.assertFalse(task.done())
                self.assertTrue(peer.disabled())
                self.assertEqual(peer.fsm, FSM.IDLE)
                self.assertEqual(peer.cli_data()['state'], 'DISABLED')
            finally:
                peer.stop()
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                getenv().bgp.passive = old_passive

        asyncio.run(scenario())

    def test_replacing_stopping_peer_closes_open_proto_and_cancels_restart_timer(self) -> None:
        """Replacing a stopping() peer must close its open socket and cancel any Graceful Restart timer."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=True)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        old_peer = reactor._peers[key]

        async def scenario() -> None:
            sock_a, sock_b = socket.socketpair()
            try:
                proto = Protocol(old_peer)
                conn = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
                conn.io = sock_a
                proto.connection = conn
                old_peer.proto = proto
                old_peer.teardown(Notify(6, 3), restart=False)
                self.assertTrue(old_peer.stopping())
                timer = asyncio.get_running_loop().call_later(60, old_peer._restart_time_expired)
                old_peer._restart_timer = timer

                config_path.write_text(initial, encoding='utf-8')
                self.assertTrue(reactor.reload(), str(reactor.configuration.error))

                new_peer = reactor._peers[key]
                self.assertIsNot(new_peer, old_peer)
                self.assertEqual(sock_a.fileno(), -1)
                self.assertIsNone(old_peer.proto)
                self.assertTrue(timer.cancelled())
                self.assertIsNone(old_peer._restart_timer)
            finally:
                sock_a.close()
                sock_b.close()

        asyncio.run(scenario())

    def test_disable_and_enable_drop_contender_on_active_session(self) -> None:
        """disable() drops held contenders even when proto is active, and enable() drops them on (6, 3) upgrade."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=True)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.OPENSENT)

        async def scenario() -> None:
            sock_a, sock_b = socket.socketpair()
            sock_c, sock_d = socket.socketpair()
            try:
                contender = Protocol(peer)
                conn_a = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
                conn_a.io = sock_a
                contender.connection = conn_a
                peer._contender = contender
                peer._contender_task = asyncio.create_task(asyncio.sleep(60))
                await asyncio.sleep(0)

                peer.disable(Notify(6, 2, 'maintenance'))
                await asyncio.sleep(0)

                self.assertIsNone(peer._contender)
                self.assertIsNone(peer._contender_task)
                self.assertEqual(sock_a.fileno(), -1)

                # Attach another contender while disabled with a deferred modified reload, then enable().
                config_path.write_text(_neighbor_block('127.0.0.2', hold_time=90, passive=True), encoding='utf-8')
                self.assertTrue(reactor.reload(), str(reactor.configuration.error))

                contender2 = Protocol(peer)
                conn_c = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
                conn_c.io = sock_c
                contender2.connection = conn_c
                peer._contender = contender2
                peer._contender_task = asyncio.create_task(asyncio.sleep(60))
                await asyncio.sleep(0)

                peer.enable()
                await asyncio.sleep(0)

                self.assertIsNone(peer._contender)
                self.assertIsNone(peer._contender_task)
                self.assertEqual(sock_c.fileno(), -1)
                self.assertIsNotNone(peer._teardown)
                assert peer._teardown is not None
                self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
            finally:
                sock_a.close()
                sock_b.close()
                sock_c.close()
                sock_d.close()

        asyncio.run(scenario())

    def test_unchanged_reload_during_connect_rebinds_proto_and_preserves_auto_discovery(self) -> None:
        """An unchanged reload mid-_connect() rebinds proto.neighbor/negotiated and keeps auto-discovered address."""
        needs_replaceable_methods()
        auto_cfg = (
            'neighbor 127.0.0.2 {\n'
            '    router-id 127.0.0.1;\n'
            '    local-address auto;\n'
            '    local-as 65001;\n'
            '    peer-as 65002;\n'
            '    hold-time 180;\n'
            '    passive false;\n'
            '    family { ipv4 unicast; }\n'
            '}\n'
        )
        reactor, config_path, _ = self._build_reactor(auto_cfg)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_neighbor = peer.neighbor
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_connect(proto_self: Protocol) -> bool:
            started.set()
            await release.wait()
            proto_self.neighbor.session.local_address = IP.from_string('127.0.0.99')
            return True

        async def scenario() -> None:
            with patch.object(Protocol, 'connect', fake_connect):
                task = asyncio.create_task(peer._connect())
                await asyncio.wait_for(started.wait(), timeout=2.0)

                config_path.write_text(auto_cfg, encoding='utf-8')
                self.assertTrue(reactor.reload(), str(reactor.configuration.error))
                new_neighbor = reactor.configuration.neighbors[key]
                self.assertIsNot(new_neighbor, old_neighbor)

                release.set()
                await asyncio.wait_for(task, timeout=2.0)

                assert peer.proto is not None
                self.assertIs(peer.proto.neighbor, new_neighbor)
                self.assertIs(peer.proto.negotiated._neighbor, new_neighbor)
                self.assertEqual(str(new_neighbor.session.local_address), '127.0.0.99')

        asyncio.run(scenario())

    def test_api_disable_route_reload_enable_while_handshaking_swaps_neighbor(self) -> None:
        """enable() while handshaking (OPENSENT) applies a deferred non-modified neighbor immediately."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.OPENSENT)

        peer.disable(Notify(6, 2, 'maintenance'))
        config_path.write_text(
            _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.2.0/24'), encoding='utf-8'
        )
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        new_neighbor = reactor.configuration.neighbors[key]
        self.assertIs(peer._neighbor, new_neighbor)

        peer.enable()

        self.assertIsNone(peer._teardown)
        self.assertFalse(peer._teardown_by_operator)
        self.assertIs(peer.neighbor, new_neighbor)
        self.assertIsNone(peer._neighbor)
        self.assertEqual(_cached_prefixes(peer), {'10.0.2.0/24'})

    def test_ephemeral_peer_superseded_stays_running_until_proto_clears(self) -> None:
        """An ephemeral peer whose session is superseded must keep running until its adopted proto clears."""
        needs_replaceable_methods()
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, _, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.neighbor.ephemeral = True

        async def scenario() -> None:
            first_started = asyncio.Event()
            second_started = asyncio.Event()
            finish_second = asyncio.Event()
            calls = 0

            async def fake_run() -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    first_started.set()
                    await asyncio.sleep(60)
                else:
                    second_started.set()
                    await finish_second.wait()
                    peer.proto = None

            with patch.object(peer, '_run', side_effect=fake_run):
                task = asyncio.create_task(peer.run())
                try:
                    await asyncio.wait_for(first_started.wait(), timeout=2.0)

                    adopted = Protocol(peer)
                    peer._cancel_session()
                    peer.proto = adopted
                    await asyncio.wait_for(second_started.wait(), timeout=2.0)
                    self.assertFalse(task.done())
                    self.assertIs(peer.proto, adopted)

                    finish_second.set()
                    await asyncio.wait_for(task, timeout=2.0)
                    self.assertTrue(task.done())
                    self.assertIsNone(peer.proto)
                finally:
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task

        asyncio.run(scenario())

    def test_replacing_stopping_peer_sends_cease_and_purges_removed_static_routes(self) -> None:
        """Replacing a stopping() peer sends its Cease, purges removed routes, and avoids phantom withdraws."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=True, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        old_peer = reactor._peers[key]

        sock_a, sock_b = socket.socketpair()
        try:
            proto = Protocol(old_peer)
            conn = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
            conn.io = sock_a
            proto.connection = conn
            old_peer.proto = proto
            old_peer.fsm.change(FSM.ESTABLISHED)
            outgoing = old_peer.neighbor.rib.outgoing
            outgoing._refresh_families.add((AFI.ipv4, SAFI.unicast))
            outgoing._policy_advertised[(AFI.ipv4, SAFI.unicast)] = {b'stale'}
            old_peer.neighbor.rib.incoming._restart_stale[(AFI.ipv4, SAFI.unicast)] = {b'stale-gr'}
            old_peer.teardown(Notify(6, 3), restart=False)
            self.assertTrue(old_peer.stopping())

            config_path.write_text(_neighbor_block('127.0.0.2', hold_time=180, passive=True), encoding='utf-8')
            self.assertTrue(reactor.reload(), str(reactor.configuration.error))

            new_peer = reactor._peers[key]
            self.assertIsNot(new_peer, old_peer)
            self.assertEqual(sock_a.fileno(), -1)
            sock_b.settimeout(1.0)
            data = sock_b.recv(4096)
            self.assertGreaterEqual(len(data), 21)
            self.assertEqual(data[:16], b'\xff' * 16)
            self.assertEqual(data[18], 3)  # NOTIFICATION
            self.assertEqual((data[19], data[20]), (6, 3))

            self.assertEqual(_cached_prefixes(new_peer), set())
            self.assertEqual(new_peer.neighbor.rib.outgoing._pending_withdraws, {})
            self.assertEqual(new_peer.neighbor.rib.outgoing._refresh_families, set())
            self.assertEqual(new_peer.neighbor.rib.outgoing._policy_advertised, {})
            self.assertEqual(new_peer.neighbor.rib.incoming.restarting_families(), set())
            # A second reload must not resurrect the removed route.
            self.assertTrue(reactor.reload(), str(reactor.configuration.error))
            self.assertEqual(_cached_prefixes(reactor._peers[key]), set())
        finally:
            sock_a.close()
            sock_b.close()

        # If existing.stop() already uncached the RIB, replacement must clear previous and queue no withdraws.
        config_path.write_text(initial, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        old_peer2 = reactor._peers[key]
        old_peer2.stop()
        self.assertTrue(old_peer2.stopping())

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=180, passive=True), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        new_peer2 = reactor._peers[key]
        self.assertIsNot(new_peer2, old_peer2)
        self.assertIsNot(old_peer2.neighbor.rib.outgoing, new_peer2.neighbor.rib.outgoing)
        self.assertIsNone(new_peer2.neighbor.previous)
        self.assertEqual(new_peer2.neighbor.rib.outgoing._pending_withdraws, {})

    def test_deferred_restart_survives_config_reenable_and_disable_bounce(self) -> None:
        """Deferred restart() must survive shutdown true->false reload and API disable->enable->disable->enable."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, shutdown=False)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        peer._restarted = False

        # (a) config shutdown true + restart() -> config shutdown false + reload()
        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=180, shutdown=True), encoding='utf-8')
        reactor.restart()
        self.assertTrue(peer.disabled())
        self.assertTrue(peer._deferred_reestablish)

        config_path.write_text(_neighbor_block('127.0.0.2', hold_time=180, shutdown=False), encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertFalse(peer.disabled())
        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
        self.assertFalse(peer._teardown_by_operator)
        self.assertTrue(peer._restarted)

        # (b) API disable -> restart -> enable -> disable -> enable before teardown completes
        reactor2, _, _ = self._build_reactor(initial)
        (key2,) = reactor2.configuration.neighbors.keys()
        peer2 = reactor2._peers[key2]
        peer2.proto = Protocol(peer2)
        peer2.fsm.change(FSM.ESTABLISHED)
        peer2._restarted = False
        peer2.disable(Notify(6, 2, 'maintenance-1'))
        reactor2.restart()
        self.assertTrue(peer2._deferred_reestablish)
        peer2.enable()
        self.assertIsNotNone(peer2._teardown)
        assert peer2._teardown is not None
        self.assertEqual((peer2._teardown.code, peer2._teardown.subcode), (6, 3))
        peer2._restarted = False

        peer2.disable(Notify(6, 2, 'maintenance-2'))
        self.assertTrue(peer2._deferred_reestablish)
        peer2.enable()
        self.assertFalse(peer2.disabled())
        self.assertIsNotNone(peer2._teardown)
        assert peer2._teardown is not None
        self.assertEqual((peer2._teardown.code, peer2._teardown.subcode), (6, 3))
        self.assertFalse(peer2._teardown_by_operator)
        self.assertTrue(peer2._restarted)

    def test_live_and_handshaking_reload_rebinds_proto_and_negotiated(self) -> None:
        """Unchanged reloads via reconfigure, enable, and _apply_reload rebind proto.neighbor and negotiated."""
        cfg = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(cfg)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        # 1. reconfigure() on ESTABLISHED session
        config_path.write_text(cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        n1 = reactor.configuration.neighbors[key]
        n1.session.role_otc = False
        peer.reconfigure(n1)
        self.assertIs(peer.proto.neighbor, n1)
        self.assertIs(peer.proto.negotiated.neighbor, n1)
        self.assertFalse(peer.proto.negotiated.role_otc)

        # 2. enable() while handshaking (OPENSENT)
        peer.fsm.change(FSM.OPENSENT)
        peer.disable(Notify(6, 2, 'maintenance'))
        config_path.write_text(cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        n2 = reactor.configuration.neighbors[key]
        n2.session.role_otc = True
        peer.enable()
        self.assertIs(peer.neighbor, n2)
        self.assertIsNone(peer._neighbor)
        self.assertIs(peer.proto.neighbor, n2)
        self.assertIs(peer.proto.negotiated.neighbor, n2)
        self.assertTrue(peer.proto.negotiated.role_otc)

        # 3. enable() while ESTABLISHED updates neighbor and proto immediately, keeps _neighbor for _apply_reload()
        peer.fsm.change(FSM.ESTABLISHED)
        peer.disable(Notify(6, 2, 'maintenance'))
        config_path.write_text(
            _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.2.0/24'), encoding='utf-8'
        )
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        n3 = reactor.configuration.neighbors[key]
        n3.session.role_otc = False
        peer.enable()
        self.assertIs(peer.neighbor, n3)
        self.assertIs(peer._neighbor, n3)
        self.assertIs(peer.proto.neighbor, n3)
        self.assertIs(peer.proto.negotiated.neighbor, n3)
        self.assertFalse(peer.proto.negotiated.role_otc)

        # 4. _apply_reload() rebinds proto.neighbor and negotiated.role_otc
        n3.session.role_otc = True
        peer._apply_reload()
        self.assertIsNone(peer._neighbor)
        self.assertIs(peer.proto.neighbor, n3)
        self.assertIs(peer.proto.negotiated.neighbor, n3)
        self.assertTrue(peer.proto.negotiated.role_otc)
        self.assertEqual(_cached_prefixes(peer), {'10.0.2.0/24'})

    def test_prepare_next_session_preserves_reloaded_messages_and_watchdog_withdrawn_routes(self) -> None:
        """_prepare_next_session keeps reloaded queues, and watchdog-withdrawn routes stay withdrawn."""
        base = _neighbor_block('127.0.0.2', hold_time=180)
        watchdog_cfg = (
            'neighbor 127.0.0.2 {\n'
            '    router-id 127.0.0.1;\n'
            '    local-address 127.0.0.1;\n'
            '    local-as 65001;\n'
            '    peer-as 65002;\n'
            '    hold-time 90;\n'
            '    passive true;\n'
            '    family { ipv4 unicast; }\n'
            '    static { route 10.0.9.0/24 next-hop 127.0.0.1 watchdog wd1 withdraw; }\n'
            '}\n'
        )
        reactor, config_path, _ = self._build_reactor(base)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_neighbor = peer.neighbor
        old_msg = Mock(name='old_msg')
        old_ref = Mock(name='old_ref')
        old_neighbor.messages.append(old_msg)
        old_neighbor.refresh.append(old_ref)

        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        config_path.write_text(watchdog_cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        new_neighbor = reactor.configuration.neighbors[key]
        new_msg = Mock(name='new_msg')
        new_ref = Mock(name='new_ref')
        new_neighbor.messages.append(new_msg)
        new_neighbor.refresh.append(new_ref)

        peer._close('closing')
        peer._prepare_next_session()

        self.assertEqual(len(old_neighbor.messages), 0)
        self.assertEqual(len(old_neighbor.refresh), 0)
        self.assertEqual(list(peer.neighbor.messages), [new_msg])
        self.assertEqual(list(peer.neighbor.refresh), [new_ref])
        self.assertEqual(_cached_prefixes(peer), set())
        self.assertIn('wd1', peer.neighbor.rib.outgoing._watchdog)
        self.assertEqual(len(peer.neighbor.rib.outgoing._watchdog['wd1'].get('-', {})), 1)

        # _park() also preserves watchdog-withdrawn state.
        config_path.write_text(base, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer._park()
        config_path.write_text(watchdog_cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer.defer_neighbor(reactor.configuration.neighbors[key])
        peer._park()
        self.assertEqual(_cached_prefixes(peer), set())
        self.assertEqual(len(peer.neighbor.rib.outgoing._watchdog['wd1'].get('-', {})), 1)

        # Unconnected reconfigure() also preserves watchdog-withdrawn state.
        config_path.write_text(base, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        config_path.write_text(watchdog_cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        self.assertEqual(_cached_prefixes(peer), set())
        self.assertEqual(len(peer.neighbor.rib.outgoing._watchdog['wd1'].get('-', {})), 1)

    def test_establish_preserves_restarted_flag_when_teardown_armed_during_handshake(self) -> None:
        """_establish() must not clear _restarted when _teardown is already armed."""
        needs_replaceable_methods()
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=False)
        reactor, _, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        proto = Protocol(peer)
        proto.connection = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
        peer.proto = proto
        peer._restarted = True
        peer._teardown = Notify(6, 3)

        async def noop(*args: Any, **kwargs: Any) -> None:
            return None

        old_passive = getenv().bgp.passive

        async def scenario() -> None:
            getenv().bgp.passive = False
            try:
                fake_open = Mock()
                with (
                    patch.object(peer, '_send_open', return_value=fake_open),
                    patch.object(peer, '_read_open', return_value=fake_open),
                    patch.object(proto.negotiated, 'sent', return_value=None),
                    patch.object(proto.negotiated, 'received', return_value=None),
                    patch.object(proto, 'validate_open', return_value=None),
                    patch.object(peer, '_send_ka', side_effect=noop),
                    patch.object(peer, '_read_ka', side_effect=noop),
                ):
                    await peer._establish()
                self.assertEqual(peer.fsm, FSM.ESTABLISHED)
                self.assertTrue(peer._restarted)

                # Operator disable()/teardown() during initial handshake must clear _restarted.
                for op_teardown in (
                    lambda p: p.disable(Notify(6, 2, 'maintenance')),
                    lambda p: p.teardown(Notify(6, 4)),
                ):
                    p2 = Peer(peer.neighbor, reactor)
                    proto2 = Protocol(p2)
                    proto2.connection = Outgoing(AFI.ipv4, '127.0.0.2', '127.0.0.1')
                    p2.proto = proto2
                    p2._restarted = True
                    op_teardown(p2)
                    with (
                        patch.object(p2, '_send_open', return_value=fake_open),
                        patch.object(p2, '_read_open', return_value=fake_open),
                        patch.object(proto2.negotiated, 'sent', return_value=None),
                        patch.object(proto2.negotiated, 'received', return_value=None),
                        patch.object(proto2, 'validate_open', return_value=None),
                        patch.object(p2, '_send_ka', side_effect=noop),
                        patch.object(p2, '_read_ka', side_effect=noop),
                    ):
                        await p2._establish()
                    self.assertEqual(p2.fsm, FSM.ESTABLISHED)
                    self.assertFalse(p2._restarted)
            finally:
                getenv().bgp.passive = old_passive

        asyncio.run(scenario())

    def test_prepare_next_session_preserves_queues_when_neighbor_already_swapped(self) -> None:
        """_prepare_next_session keeps reloaded queues when reconfigure()/enable() already swapped self.neighbor."""
        cfg = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(cfg)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        # (a) reconfigure() path on ESTABLISHED peer
        config_path.write_text(cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        new_n1 = reactor.configuration.neighbors[key]
        self.assertIs(peer.neighbor, new_n1)
        self.assertIs(peer._neighbor, new_n1)
        msg1 = Mock(name='msg1')
        ref1 = Mock(name='ref1')
        new_n1.messages.append(msg1)
        new_n1.refresh.append(ref1)

        peer._close('disconnect-1')
        peer._prepare_next_session()
        self.assertEqual(list(peer.neighbor.messages), [msg1])
        self.assertEqual(list(peer.neighbor.refresh), [ref1])

        # (b) enable() path on ESTABLISHED peer
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        peer.disable(Notify(6, 2, 'maintenance'))
        config_path.write_text(cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        new_n2 = reactor.configuration.neighbors[key]
        peer.enable()
        self.assertIs(peer.neighbor, new_n2)
        self.assertIs(peer._neighbor, new_n2)
        msg2 = Mock(name='msg2')
        ref2 = Mock(name='ref2')
        new_n2.messages.append(msg2)
        new_n2.refresh.append(ref2)

        peer._close('disconnect-2')
        peer._prepare_next_session()
        self.assertEqual(list(peer.neighbor.messages), [msg2])
        self.assertEqual(list(peer.neighbor.refresh), [ref2])

    def test_replace_reload_watchdog_transitions(self) -> None:
        """replace_reload handles watchdog add/remove/transition without phantom withdraws or stale entries."""
        base = _neighbor_block('127.0.0.2', hold_time=180)
        announced_cfg = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.9.0/24')
        wd_cfg = (
            'neighbor 127.0.0.2 {\n'
            '    router-id 127.0.0.1;\n'
            '    local-address 127.0.0.1;\n'
            '    local-as 65001;\n'
            '    peer-as 65002;\n'
            '    hold-time 180;\n'
            '    passive true;\n'
            '    family { ipv4 unicast; }\n'
            '    static { route 10.0.9.0/24 next-hop 127.0.0.1 watchdog wd1 withdraw; }\n'
            '}\n'
        )
        # 1. Removing a never-announced watchdog-withdrawn route queues no withdraw and clears _watchdog.
        reactor, config_path, _ = self._build_reactor(wd_cfg)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        self.assertEqual(_cached_prefixes(peer), set())
        config_path.write_text(base, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer._apply_reload()
        self.assertEqual(peer.neighbor.rib.outgoing._pending_withdraws, {})
        self.assertEqual(peer.neighbor.rib.outgoing._watchdog.get('wd1', {}).get('-', {}), {})

        # 2. Removing watchdog wd1 withdraw from an existing route clears '-' and announces it.
        reactor2, config_path2, _ = self._build_reactor(wd_cfg)
        (key2,) = reactor2.configuration.neighbors.keys()
        peer2 = reactor2._peers[key2]
        peer2.proto = Protocol(peer2)
        peer2.fsm.change(FSM.ESTABLISHED)
        config_path2.write_text(announced_cfg, encoding='utf-8')
        self.assertTrue(reactor2.reload(), str(reactor2.configuration.error))
        peer2._apply_reload()
        self.assertEqual(_cached_prefixes(peer2), {'10.0.9.0/24'})
        self.assertEqual(peer2.neighbor.rib.outgoing._watchdog.get('wd1', {}).get('-', {}), {})

        # 3. Adding watchdog wd1 withdraw to an announced route withdraws it and records it in '-'.
        reactor3, config_path3, _ = self._build_reactor(announced_cfg)
        (key3,) = reactor3.configuration.neighbors.keys()
        peer3 = reactor3._peers[key3]
        peer3.proto = Protocol(peer3)
        peer3.fsm.change(FSM.ESTABLISHED)
        self.assertEqual(_cached_prefixes(peer3), {'10.0.9.0/24'})
        config_path3.write_text(wd_cfg, encoding='utf-8')
        self.assertTrue(reactor3.reload(), str(reactor3.configuration.error))
        peer3._apply_reload()
        self.assertEqual(_cached_prefixes(peer3), set())
        self.assertEqual(len(peer3.neighbor.rib.outgoing._watchdog['wd1'].get('-', {})), 1)

        # 4. Adding a non-watchdog static route for a prefix held withdrawn under an API watchdog announces it.
        reactor4, _, _ = self._build_reactor(base)
        (key4,) = reactor4.configuration.neighbors.keys()
        peer4 = reactor4._peers[key4]
        outgoing4 = peer4.neighbor.rib.outgoing
        (api_route,) = reactor4.configuration.parse_route_text(
            'route 10.0.9.0/24 next-hop 127.0.0.1 watchdog wd1 withdraw'
        )
        outgoing4.add_to_rib_watchdog(api_route, owner='helper')
        (cfg_route,) = reactor4.configuration.parse_route_text('route 10.0.9.0/24 next-hop 127.0.0.1')
        outgoing4.replace_reload([], [cfg_route])
        self.assertEqual(_cached_prefixes(peer4), {'10.0.9.0/24'})
        self.assertEqual(outgoing4._watchdog.get('wd1', {}).get('-', {}), {})
        self.assertEqual(outgoing4.owned_indexes('helper'), set())

    def test_forced_restart_survives_modified_disable_and_revert(self) -> None:
        """restart() survives disable + config revert before enable; non-forced reload cancels and clears _restarted."""
        base = _neighbor_block('127.0.0.2', hold_time=180)
        modified = _neighbor_block('127.0.0.2', hold_time=90)

        # (a) forced restart() with modified config -> disable -> revert reload -> enable
        reactor, config_path, _ = self._build_reactor(base)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        peer._restarted = False

        config_path.write_text(modified, encoding='utf-8')
        reactor.restart()
        peer.disable(Notify(6, 2, 'maintenance'))
        config_path.write_text(base, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        peer.enable()

        self.assertIsNotNone(peer._teardown)
        assert peer._teardown is not None
        self.assertEqual((peer._teardown.code, peer._teardown.subcode), (6, 3))
        self.assertFalse(peer._teardown_by_operator)
        self.assertTrue(peer._restarted)

        # (b) non-forced modified reload -> disable -> revert reload -> enable
        reactor2, config_path2, _ = self._build_reactor(base)
        (key2,) = reactor2.configuration.neighbors.keys()
        peer2 = reactor2._peers[key2]
        peer2.proto = Protocol(peer2)
        peer2.fsm.change(FSM.ESTABLISHED)
        peer2._restarted = False

        config_path2.write_text(modified, encoding='utf-8')
        self.assertTrue(reactor2.reload(), str(reactor2.configuration.error))
        self.assertTrue(peer2._restarted)
        peer2.disable(Notify(6, 2, 'maintenance'))
        config_path2.write_text(base, encoding='utf-8')
        self.assertTrue(reactor2.reload(), str(reactor2.configuration.error))
        peer2.enable()

        self.assertIsNone(peer2._teardown)
        self.assertFalse(peer2._restarted)

    def test_main_loop_refreshes_ctx_neighbor_after_live_reload_during_read(self) -> None:
        """_main_loop refreshes ctx.neighbor after _read_message_or_none() when reconfigure() runs mid-read."""
        needs_replaceable_methods()
        cfg = _neighbor_block('127.0.0.2', hold_time=180, static_prefix='10.0.1.0/24')
        reactor, config_path, _ = self._build_reactor(cfg)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)
        peer.recv_timer = Mock()
        ctx = peer._session_context(routes_per_iteration=25)
        old_neighbor = peer.neighbor
        self.assertIs(ctx.neighbor, old_neighbor)

        config_path.write_text(cfg, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))
        new_neighbor = reactor.configuration.neighbors[key]
        self.assertIsNot(new_neighbor, old_neighbor)
        # Undo the reload on peer so we can trigger reconfigure() inside _read_message_or_none().
        peer.neighbor = old_neighbor
        peer._neighbor = None
        ctx.neighbor = old_neighbor

        seen_ctx_neighbor: list[Any] = []
        fake_message = Mock(name='inbound_msg')

        async def fake_read(_wait: float) -> Any:
            peer.reconfigure(new_neighbor)
            return fake_message

        async def fake_handle(call_ctx: Any, message: Any, update_handler: Any, route_refresh_handler: Any) -> None:
            seen_ctx_neighbor.append(call_ctx.neighbor)
            peer._teardown = Notify(6, 4)

        send_ka = Mock()
        send_ka.send_if_needed = Mock(side_effect=lambda: asyncio.sleep(0))

        async def noop_async(*args: Any, **kwargs: Any) -> Any:
            if args and len(args) == 3:
                return (None, False)
            return False

        async def scenario() -> None:
            with (
                patch.object(peer, '_read_message_or_none', side_effect=fake_read),
                patch.object(peer, '_handle_inbound', side_effect=fake_handle),
                patch.object(peer, '_send_operational_messages', side_effect=noop_async),
                patch.object(peer, '_send_refresh_messages', side_effect=noop_async),
                patch.object(peer, '_send_route_updates', side_effect=noop_async),
                patch.object(peer, '_send_eor_messages', side_effect=noop_async),
            ):
                await peer._main_loop(ctx, send_ka, 25, False)

        asyncio.run(scenario())
        self.assertEqual(seen_ctx_neighbor, [new_neighbor])

    def test_stop_clears_staged_neighbor_and_unchanged_reload_defers_during_teardown(self) -> None:
        """Peer.stop() clears _neighbor, and unchanged reload during active teardown defers instead of overwriting."""
        initial = _neighbor_block('127.0.0.2', hold_time=180, passive=True)
        reactor, config_path, _ = self._build_reactor(initial)
        (key,) = reactor.configuration.neighbors.keys()
        peer = reactor._peers[key]
        old_neighbor = peer.neighbor
        peer.proto = Protocol(peer)
        peer.fsm.change(FSM.ESTABLISHED)

        peer.teardown(Notify(6, 4))
        config_path.write_text(initial, encoding='utf-8')
        self.assertTrue(reactor.reload(), str(reactor.configuration.error))

        new_neighbor = reactor.configuration.neighbors[key]
        self.assertIsNot(new_neighbor, old_neighbor)
        self.assertIs(peer.neighbor, old_neighbor)
        self.assertIs(peer._neighbor, new_neighbor)

        peer.stop()
        self.assertIsNone(peer._neighbor)


if __name__ == '__main__':
    unittest.main()
