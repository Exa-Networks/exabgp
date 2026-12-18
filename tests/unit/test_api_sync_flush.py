"""Tests for sync-mode API flush callback registration and deadlock prevention."""

from __future__ import annotations

import asyncio
import os
import socket
import time

import pytest

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message.open import HoldTime, Open, RouterID, Version
from exabgp.bgp.message.open.asn import ASN
from exabgp.bgp.message.open.capability import Capabilities, Capability
from exabgp.bgp.message.open.capability.mp import MultiProtocol
from exabgp.configuration.configuration import Configuration
from exabgp.logger import log
from exabgp.protocol.family import AFI, FamilyTuple
from exabgp.reactor.api import command as _api_commands  # noqa: F401
from exabgp.reactor.api.command import group
from exabgp.reactor.api.processes import Processes
from exabgp.reactor.loop import Reactor
from exabgp.reactor.network.incoming import Incoming
from exabgp.reactor.peer import Peer
from exabgp.reactor.protocol import Protocol
from exabgp.rib import RIB

CONFIG = """
process helper {
    run /usr/bin/true;
    encoder json;
}

neighbor 127.0.0.1 {
    router-id 10.0.0.1;
    local-address 127.0.0.1;
    local-as 65000;
    peer-as 65001;
    family {
        ipv4 unicast;
        ipv6 unicast;
    }
    api {
        processes [ helper ];
    }
}

neighbor 127.0.0.10 {
    router-id 10.0.0.1;
    local-address 127.0.0.1;
    local-as 65000;
    peer-as 65002;
    family {
        ipv4 unicast;
    }
    api {
        processes [ helper ];
    }
}
"""


def _tcp_socketpair() -> tuple[socket.socket, socket.socket]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(1)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(srv.getsockname())
    accepted, _ = srv.accept()
    srv.close()
    return accepted, client


class _SyncHarness:
    def __init__(self) -> None:
        log.silence()
        RIB._cache = {}
        self.cfg = Configuration([CONFIG], text=True)
        assert self.cfg.reload(), str(self.cfg.error)
        self.reactor = Reactor(self.cfg)
        self.reactor.processes = Processes()
        self.r_fd, w_fd = os.pipe()
        os.set_blocking(self.r_fd, False)

        class _Helper:
            def __init__(self, fd: int) -> None:
                self.stdin = os.fdopen(fd, 'wb')
                self.stdout = None

        self.helper = _Helper(w_fd)
        self.reactor.processes._process['helper'] = self.helper  # type: ignore[assignment]
        self.reactor.processes._configuration['helper'] = {'encoder': 'json'}
        self.reactor.processes._select_encoder('helper', {'encoder': 'json'})
        self.reactor.processes._ack['helper'] = True
        self.reactor.processes._ackjson['helper'] = False
        self.reactor.processes.setup_async_readers(asyncio.get_running_loop())

        self.sockets: list[socket.socket] = []
        self.peers: list[Peer] = []
        for key, neighbor in self.cfg.neighbors.items():
            peer = Peer(neighbor, self.reactor)
            self.reactor.register_peer(key, peer)
            s_our, s_their = _tcp_socketpair()
            s_their.setblocking(False)
            self.sockets.extend([s_our, s_their])
            families: list[FamilyTuple] = list(neighbor.families())
            conn = Incoming(AFI.ipv4, str(neighbor.session.peer_address), '127.0.0.1', s_our)
            peer.proto = Protocol(peer).accept(conn)
            peer.fsm.change(FSM.ESTABLISHED)
            caps = Capabilities()
            mp = MultiProtocol()
            mp.extend(families)
            caps[Capability.CODE.MULTIPROTOCOL] = mp
            o_sent = Open.make_open(Version(4), ASN(65000), HoldTime(90), RouterID('10.0.0.1'), caps)
            o_recv = Open.make_open(Version(4), neighbor.session.peer_as, HoldTime(90), RouterID('10.0.0.2'), caps)
            peer.proto.negotiated.sent(o_sent)
            peer.proto.negotiated.received(o_recv)
            self.peers.append(peer)

    def read_helper(self) -> list[str]:
        try:
            return os.read(self.r_fd, 65536).decode('utf-8').splitlines()
        except BlockingIOError:
            return []

    async def pump_peers_once(self) -> None:
        for peer in self.peers:
            await peer._send_route_updates(None, True, 25)

    async def send_command(self, cmd: str, timeout: float = 0.5) -> tuple[bool, list[str]]:
        self.reactor.api.process(self.reactor, 'helper', cmd)
        pass_task = asyncio.create_task(self.reactor._pass())
        deadline = time.monotonic() + timeout
        while not pass_task.done() and time.monotonic() < deadline:
            await self.pump_peers_once()
            await asyncio.sleep(0.01)

        completed = pass_task.done()
        if completed:
            await pass_task
        else:
            pass_task.cancel()
            try:
                await pass_task
            except asyncio.CancelledError:
                pass

        await self.reactor.processes.flush_write_queue()
        return completed, self.read_helper()

    def close(self) -> None:
        for _, coro in self.reactor.asynchronous._async:
            coro.close()
        self.reactor.asynchronous._async.clear()
        group.clear_group('helper')
        for peer in self.peers:
            if peer.proto and peer.proto.connection:
                peer.proto.connection.close()
        for sock in self.sockets:
            try:
                sock.close()
            except OSError:
                pass
        os.close(self.r_fd)
        self.helper.stdin.close()


@pytest.mark.asyncio
async def test_duplicate_announce_sync_does_not_deadlock() -> None:
    h = _SyncHarness()
    try:
        ok1, lines1 = await h.send_command('peer 127.0.0.1 announce route 10.0.0.0/24 next-hop 1.2.3.4 sync')
        assert ok1
        assert lines1 == ['done']

        ok2, lines2 = await h.send_command('peer 127.0.0.1 announce route 10.0.0.0/24 next-hop 1.2.3.4 sync')
        assert ok2
        assert lines2 == ['done']
        assert not h.peers[0].neighbor.rib.outgoing.flush_awaited()
    finally:
        h.close()


@pytest.mark.asyncio
async def test_multipeer_family_mismatch_sync_does_not_deadlock() -> None:
    h = _SyncHarness()
    try:
        ok, lines = await h.send_command('peer * announce route 2001:db8::/32 next-hop 2001:db8::1 sync')
        assert ok
        assert lines == ['done']
        assert not h.peers[0].neighbor.rib.outgoing.flush_awaited()
        assert not h.peers[1].neighbor.rib.outgoing.flush_awaited()
    finally:
        h.close()


@pytest.mark.asyncio
async def test_watchdog_initial_withdraw_sync_does_not_deadlock() -> None:
    h = _SyncHarness()
    try:
        ok, lines = await h.send_command(
            'peer 127.0.0.1 announce route 10.1.0.0/24 next-hop 1.2.3.4 watchdog dog1 withdraw sync'
        )
        assert ok
        assert lines == ['done']
        assert not h.peers[0].neighbor.rib.outgoing.flush_awaited()
    finally:
        h.close()


@pytest.mark.asyncio
async def test_refused_announce_route_sync_does_not_leak_flush_callback() -> None:
    h = _SyncHarness()
    try:
        ok, lines = await h.send_command('peer 127.0.0.1 announce route 10.2.0.0/24 sync')
        assert ok
        assert lines[-1] == 'error'

        rib = h.peers[0].neighbor.rib.outgoing
        assert len(rib._flush_callbacks) == 0
        assert not rib.flush_awaited()

        h.reactor.asynchronous.applying_commands = True
        assert h.peers[0]._holding_for_commands() is True
    finally:
        h.close()


@pytest.mark.asyncio
async def test_send_route_updates_fires_awaited_callback_when_not_pending() -> None:
    h = _SyncHarness()
    try:
        peer = h.peers[0]
        event = peer.neighbor.rib.outgoing.register_flush_callback()
        assert not peer.neighbor.rib.outgoing.pending()
        assert not event.is_set()

        await peer._send_route_updates(None, True, 25)
        assert event.is_set()
        assert not peer.neighbor.rib.outgoing.flush_awaited()
    finally:
        h.close()
