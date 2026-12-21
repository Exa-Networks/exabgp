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


if __name__ == '__main__':
    unittest.main()
