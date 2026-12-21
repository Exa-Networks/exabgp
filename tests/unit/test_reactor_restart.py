"""Tests for Reactor.restart() neighbor, RIB, shutdown, and listener synchronization."""

from __future__ import annotations

import os
import socket
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.configuration.configuration import Configuration
from exabgp.logger.option import option
from exabgp.protocol.family import AFI, SAFI, Family
from exabgp.protocol.ip import IP
from exabgp.reactor.api.processes import Processes
from exabgp.reactor.loop import Reactor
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

        # Simulate session teardown completing before the next session starts.
        peer._prepare_next_session()

        self.assertIs(peer.neighbor, new_neighbor)
        self.assertEqual(int(peer.neighbor.hold_time), 90)
        self.assertIs(peer.neighbor.previous, old_neighbor)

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
        self.assertIs(peer.neighbor, reactor.configuration.neighbors[key])
        self.assertEqual(int(peer.neighbor.hold_time), 90)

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


if __name__ == '__main__':
    unittest.main()
