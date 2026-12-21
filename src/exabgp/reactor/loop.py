"""Main reactor event loop for ExaBGP.

The Reactor is the central coordinator managing BGP peers, API processes,
configuration reloading, and signal handling. Supports both generator-based
(legacy) and asyncio operation modes.

Key classes:
    Reactor: Main event loop and peer manager

Key responsibilities:
    - Manage peer lifecycle (create, restart, remove)
    - Handle configuration reload (SIGUSR1)
    - Coordinate API command processing
    - Signal handling (SIGTERM, SIGHUP, etc.)

Created by Thomas Mangin on 2012-06-10.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import asyncio
import errno
import re
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from exabgp.bgp.neighbor import Neighbor

from exabgp.bgp.fsm import FSM
from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.open.capability.refresh import REFRESH
from exabgp.configuration.cli_process import API_PREFIX
from exabgp.environment import getenv
from exabgp.logger import lazyexc, lazymsg, log
from exabgp.protocol.family import FamilyTuple
from exabgp.reactor.api import API
from exabgp.reactor.api.processes import ProcessError, Processes
from exabgp.reactor.asynchronous import ASYNC
from exabgp.reactor.daemon import Daemon
from exabgp.reactor.interrupt import Signal
from exabgp.reactor.listener import Listener
from exabgp.reactor.peer import Peer
from exabgp.reactor.timing import LoopTimer
from exabgp.rib.route import Route
from exabgp.util.isolated import isolated
from exabgp.version import version


class ReactorExit:
    """The process exit codes, named by what went wrong."""

    normal: ClassVar[int] = 0
    validate: ClassVar[int] = 0
    listening: ClassVar[int] = 1
    configuration: ClassVar[int] = 1
    privileges: ClassVar[int] = 1
    log: ClassVar[int] = 1
    pid: ClassVar[int] = 1
    socket: ClassVar[int] = 1
    io_error: ClassVar[int] = 1
    process: ClassVar[int] = 1
    select: ClassVar[int] = 1
    unknown: ClassVar[int] = 1


class Reactor:
    # mypyc compiles no class nested in a class body: Reactor.Exit names the module level one
    Exit: ClassVar[type[ReactorExit]] = ReactorExit

    # [hex(ord(c)) for c in os.popen('clear').read()]
    clear: ClassVar[bytes] = b'\x1b[H\x1b[2J'

    # How long a reactor with nothing to do waits before it looks again. What cannot wait
    # that long wakes it (wake()); a signal, a connection or a peer which ended are found
    # by the next look, so this is the most any of them is delayed by.
    IDLE_WAIT_SECONDS: ClassVar[float] = 0.01

    def __init__(self, configuration: Any) -> None:
        self._ips: list[Any] = getenv().tcp.bind
        self._port: int = getenv().tcp.port
        self._stopping: bool = getenv().tcp.attempts > 0
        self.exit_code: int = self.Exit.unknown

        # Daemon identity for CLI health monitoring
        self.daemon_uuid: str = str(uuid.uuid4())
        self.daemon_start_time: float = time.time()

        self.max_loop_time: float = getenv().reactor.speed
        self._sleep_time: float = self.max_loop_time / 100
        self._busyspin: dict[int, int] = {}
        self._ratelimit: dict[str, dict[int, int]] = {}
        self.early_drop: bool = getenv().daemon.drop

        self.processes: Processes

        self.configuration: Any = configuration
        self.asynchronous: ASYNC = ASYNC()
        self.signal: Signal = Signal()
        self.daemon: Daemon = Daemon(self)
        self.listener: Listener = Listener(self)
        self.api: API = API(self)

        self._peers: dict[str, Peer] = {}
        self._dynamic_peers: set[str] = set()  # Dynamic peers created via API

        self._saved_pid: bool = False
        # set once api.terminate has stopped the daemon because a helper was lost
        self._helper_lost: bool = False
        # a reload signalled while routes were on their way to a peer, done once they are out
        self._reload_waiting: int = Signal.NONE
        # an instance value so a test can make the wait long enough to see what ends it
        self.idle_wait_seconds: float = self.IDLE_WAIT_SECONDS
        self._wake: asyncio.Event = asyncio.Event()

    def _termination(self, reason: str, exit_code: int) -> None:
        self.exit_code = exit_code
        self.signal.received = Signal.SHUTDOWN
        log.critical(lazymsg('reactor.termination reason={r}', r=reason), 'reactor')

    def wake(self) -> None:
        """End the wait of an idle reactor: there is something for it to look at now."""
        self._wake.set()

    def _listen_to_helpers(self) -> None:
        """Have what a helper writes, and its going away, wake the reactor.

        One which goes leaves commands: what follows them is run after them, as a command.
        """
        self.processes.wake = self.wake
        self.processes.defer = self.asynchronous.schedule

    def _work_waiting(self) -> bool:
        """Whether the next pass already has something to do, so must not be waited for."""
        return (
            self.signal.received != Signal.NONE
            or self._reload_waiting != Signal.NONE
            or not self.asynchronous.ready()
            or self.processes.waiting()
        )

    async def _idle(self) -> None:
        """Wait until woken, or until it is time to look anyway.

        The loop used to end each pass with asyncio.sleep(0) and so never let the event
        loop sleep: a daemon with nothing to do took a whole core.
        """
        # Nobody waking us is the usual way out, so the wait ends itself: the pass which
        # follows is then the periodic look at what does not announce itself.
        alarm = asyncio.get_running_loop().call_later(self.idle_wait_seconds, self._wake.set)
        try:
            await self._wake.wait()
        finally:
            alarm.cancel()
            self._wake.clear()

    def _terminate_on_lost_helper(self) -> None:
        """With api.terminate set, shut down once any helper is gone for good.

        The sessions are closed, so the peers drop every route the helper announced
        rather than keep them with nobody left to withdraw them (issue #304).
        """
        if self._helper_lost or not self.processes.terminate_on_error:
            return
        # A clean shutdown already requested (for instance by the helper itself right
        # before exiting) must keep its normal exit code rather than turning into an error.
        if self.signal.received == Signal.SHUTDOWN:
            return
        lost = self.processes.lost()
        if not lost:
            return
        self._helper_lost = True
        log.critical(lazymsg('process.lost processes={p} action=terminate', p=','.join(lost)), 'reactor')
        # the same way out as a SIGTERM, which closes every session and leaves the loop
        self.signal.received = Signal.SHUTDOWN

    @staticmethod
    def _task_failed(key: str) -> Callable[[Exception], None]:
        """Log what ended the task of the peer `key`."""

        def report(exc: Exception) -> None:
            log.error(lazyexc('peer.task.failed peer={key} error={exc}', exc, key=key), 'reactor')

        return report

    def _withdraw_helper_routes(self, service: str) -> None:
        """Withdraw every route a helper which exited had announced (issue #304).

        It is scheduled like a command, so it runs after the commands the helper sent
        before it died, and before any from its respawned successor.
        """

        async def callback() -> None:
            for name, neighbor in self.configuration.neighbors.items():
                released = neighbor.rib.outgoing.owned_indexes(service) if self.configuration._route_peers else set()
                routes = [neighbor.resolve_self(route) for route in neighbor.routes]
                count = neighbor.rib.outgoing.withdraw_owner(service, routes)
                for index in released:
                    self.configuration.release_route_peer(index, name)
                if count:
                    log.warning(
                        lazymsg(
                            'process.exited.withdraw process={p} neighbor={n} routes={c}', p=service, n=name, c=count
                        ),
                        'processes',
                    )

        # not under the name of the service: a respawned helper has the same one, and its
        # `session reset` would drop this with what it has scheduled itself
        self.asynchronous.schedule(str(uuid.uuid1()), 'withdraw routes of exited helper', callback())

    def _prevent_spin(self) -> bool:
        second: int = int(time.time())
        if second not in self._busyspin:
            self._busyspin = {second: 0}
        self._busyspin[second] += 1
        if self._busyspin[second] > self.max_loop_time:
            time.sleep(self._sleep_time)
            return True
        return False

    def _rate_limited(self, peer: str, rate: int) -> bool:
        if rate <= 0:
            return False
        second: int = int(time.time())
        ratelimit: dict[int, int] = self._ratelimit.get(peer, {})
        if second not in ratelimit:
            self._ratelimit[peer] = {second: rate - 1}
            return False
        if self._ratelimit[peer][second] > 0:
            self._ratelimit[peer][second] -= 1
            return False
        return True

    async def _wait_for_io(self, sleeptime: int) -> list[int]:
        """Wait for I/O using asyncio (async version)

        Async wrapper for event loop integration.
        This is a simplified version for the hybrid approach foundation.
        Full integration will use asyncio I/O multiplexing.

        Args:
            sleeptime: Milliseconds to wait

        Returns:
            List of ready file descriptors (empty in this foundation version)
        """
        # Convert milliseconds to seconds
        sleep_seconds = sleeptime / 1000.0

        try:
            # Use asyncio.sleep for cooperative yielding
            await asyncio.sleep(sleep_seconds)

            # Return empty list (foundation version)
            # Full implementation will integrate with asyncio I/O
            return []

        except KeyboardInterrupt:
            self._termination('^C received', self.Exit.normal)
            return []
        except (OSError, asyncio.CancelledError):
            self._prevent_spin()
            return []

    async def _run_async_peers(self) -> bool:
        """Run all active peers concurrently as asyncio tasks: whether one was started or ended

        This method manages peer lifecycle:
        - Creates async tasks for each peer
        - Monitors task completion/failure
        - Handles peer removal when tasks complete
        - Coordinates concurrent peer execution
        - Applies rate limiting (matches sync mode line 565)
        """
        changed = False

        # Start all active peers as async tasks
        for key in self.active_peers():
            peer = self._peers[key]

            # Limit the number of message handling per second (matches sync mode)
            if self._rate_limited(key, peer.neighbor.rate_limit):
                continue

            if peer._async_task is None:
                peer.start_async_task()
                changed = True

        # Wait briefly to allow tasks to run
        await asyncio.sleep(0)

        # Check for completed/failed peers
        completed_peers = []
        for key in list(self._peers.keys()):
            peer = self._peers[key]
            if peer._async_task is not None and peer._async_task.done():
                # a task which failed is reported, and removed as one which completed
                with isolated(self._task_failed(key)):
                    peer._async_task.result()
                completed_peers.append(key)

        # Remove completed peers
        for key in completed_peers:
            if key in self._peers:
                del self._peers[key]

        return changed or bool(completed_peers)

    async def _pass(self) -> bool:
        """Look once at the connections, the peers, the helpers and what is scheduled.

        Returns whether anything was found to do, which is what says the next pass
        should follow at once.
        """
        busy = False

        # Check for incoming connections
        if self.listener.incoming():
            busy = True
            self.asynchronous.schedule(
                str(uuid.uuid1()),
                'checking for new connection(s)',
                self.listener.new_connections(),
            )

        # Run all peers concurrently (matches sync mode line 563-597)
        if await self._run_async_peers():
            busy = True

        # Process API commands (matches sync mode line 600-602)
        # Read at least one message per process if there is some and parse it
        for service, command in self.processes.received_async():
            busy = True
            if command == Processes.EXITED:
                self._withdraw_helper_routes(service)
                continue
            self.api.process(self, service, command)

        # Run async scheduled tasks (matches sync mode line 604)
        # Must use _run_async() instead of run() since event loop is already running
        if self.asynchronous._async:
            busy = True
            await self.asynchronous._run_async()

        # Flush API process write queue (send ACKs and responses)
        await self.processes.flush_write_queue()

        return busy

    async def _async_main_loop(self) -> None:
        """Async version of the main event loop

        This replaces the generator-based event loop in run() with
        async/await patterns while maintaining identical behavior.

        A pass which found something to do is followed by the next at once
        (asyncio.sleep(0), which only yields to the peer tasks), so work is done as
        fast as it comes. A pass which found nothing waits in _idle().
        """
        # Timing instrumentation for performance analysis
        loop_timer = LoopTimer('async_main_loop', warn_threshold_ms=100)

        while True:
            loop_timer.start()
            try:
                # Handle signals
                signaled = self._signalled()
                if signaled == Signal.SHUTDOWN:
                    self.exit_code = self.Exit.process if self._helper_lost else self.Exit.normal
                    self.shutdown()
                    break
                if signaled == Signal.RESTART:
                    self.restart()
                    continue
                if signaled != Signal.NONE:
                    # a reload, done
                    continue

                busy = await self._pass()

                self._terminate_on_lost_helper()

                if busy or self._work_waiting():
                    # Yield control to peer tasks, and go round again
                    await asyncio.sleep(0)
                else:
                    await self._idle()

                # Check if stopping and no peers left
                if self._stopping and not self._peers.keys():
                    self._termination('exiting on peer termination', self.Exit.normal)
                    break

                # Log timing for this iteration
                loop_timer.stop()
                loop_timer.log_if_slow()

            except asyncio.CancelledError:
                # Raised when asyncio.run() cancels tasks (e.g., on Ctrl+C)
                self._termination('^C received', self.Exit.normal)
                break
            except KeyboardInterrupt:
                self._termination('^C received', self.Exit.normal)
                break
            except SystemExit:
                self._termination('exiting', self.Exit.normal)
                break
            except OSError as exc:
                # Handle OS errors
                if exc.errno == errno.EINTR:
                    self._termination('I/O Error received, most likely ^C during IO', self.Exit.io_error)
                elif exc.errno in (errno.EBADF, errno.EINVAL):
                    self._termination('problem using select, stopping', self.Exit.select)
                else:
                    self._termination('socket error received', self.Exit.socket)
                break
            except ProcessError:
                self._termination('Problem when sending message(s) to helper program, stopping', self.Exit.process)
                break

    # peer related functions

    def active_peers(self) -> set[str]:
        peers: set[str] = set()
        for key, peer in self._peers.items():
            # a peer on its way out is given a turn whatever its state, because only a
            # peer which runs can report it has finished and be dropped from _peers. A
            # passive one with no connection was skipped here, so nothing ever acted on
            # its teardown: it stayed in `show neighbor summary` for the life of the
            # process, and shutdown, which waits for _peers to empty, could not finish.
            if peer.stopping():
                peers.add(key)
                continue
            if peer.neighbor.session.passive and not peer.proto:
                continue
            # nor does a disabled one with no session: its routes wait for it, and a reload
            # waiting for them to be sent would wait for as long as it stays disabled
            if peer.disabled() and not peer.proto:
                continue
            peers.add(key)
        return peers

    def established_peers(self) -> set[str]:
        peers: set[str] = set()
        for key, peer in self._peers.items():
            if peer.fsm == FSM.ESTABLISHED:
                peers.add(key)
        return peers

    def peers(self, service: str = '') -> list[str]:
        matching: list[str] = []
        for peer_name, peer in self._peers.items():
            if service == '':
                matching.append(peer_name)
                continue
            if service.startswith(API_PREFIX):
                matching.append(peer_name)
                continue
            if peer.neighbor.api and service in peer.neighbor.api['processes']:
                matching.append(peer_name)
                continue
            if peer.neighbor.api and any(True for r in peer.neighbor.api['processes-match'] if re.match(r, service)):
                matching.append(peer_name)
                continue

        return matching

    def handle_connection(self, peer_name: str, connection: Any) -> Any:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=incoming_connection', p=peer_name), 'reactor')
            return None
        return peer.handle_connection(connection)

    def neighbor(self, peer_name: str) -> Neighbor | None:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=neighbor_lookup', p=peer_name), 'reactor')
            return None
        return peer.neighbor

    def neighbor_name(self, peer_name: str) -> str:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=name_lookup', p=peer_name), 'reactor')
            return ''
        return peer.neighbor.name()

    def neighbor_ip(self, peer_name: str) -> str:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=ip_lookup', p=peer_name), 'reactor')
            return ''
        return str(peer.neighbor.session.peer_address)

    def neighbor_cli_data(self, peer_name: str) -> dict[str, Any]:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=cli_data', p=peer_name), 'reactor')
            return {}
        return peer.cli_data()

    def neighor_rib(self, peer_name: str, rib_name: str, advertised: bool = False) -> list[Route]:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=rib_lookup', p=peer_name), 'reactor')
            return []
        families: list[Any] | None = None
        if advertised:
            families = peer.proto.negotiated.families if peer.proto else []
        rib = peer.neighbor.rib.outgoing if rib_name == 'out' else peer.neighbor.rib.incoming
        return list(rib.cached_routes(families))

    def neighbor_rib_resend(self, peer_name: str) -> None:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=rib_resend', p=peer_name), 'reactor')
            return
        # RFC 7313 4 applies "only if a BGP speaker has received" Enhanced Route Refresh,
        # which the negotiation says; our own configuration only says we would offer it
        enhanced = peer.proto is not None and peer.proto.negotiated.refresh == REFRESH.ENHANCED
        peer.resend(enhanced)

    def neighbor_refreshable(self, peer_name: str) -> list[FamilyTuple]:
        """The families the established session of this peer may send a ROUTE-REFRESH for."""
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=refreshable', p=peer_name), 'reactor')
            return []
        return peer.refreshable_families()

    def neighbor_eor_families(self, peer_name: str) -> list[FamilyTuple]:
        """The families the established session of this peer may send an End-of-RIB for."""
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=eor', p=peer_name), 'reactor')
            return []
        return peer.eor_families()

    def neighbor_operational(self, peer_name: str) -> bool:
        """Whether the established session of this peer may carry an OPERATIONAL message."""
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=operational', p=peer_name), 'reactor')
            return False
        return peer.sends_operational()

    def neighbor_rib_out_withdraw(self, peer_name: str) -> None:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=outgoing_withdraw', p=peer_name), 'reactor')
            return
        peer.neighbor.rib.outgoing.withdraw()

    def neighbor_rib_in_clear(self, peer_name: str) -> None:
        if not (peer := self._peers.get(peer_name, None)):
            log.critical(lazymsg('peer.notfound peer={p} operation=incoming_clear', p=peer_name), 'reactor')
            return
        peer.neighbor.rib.incoming.clear()

    # ...

    def _pending_adjribout(self) -> bool:
        """Whether routes are on their way to a peer: only a session can be sending them.

        A peer with no session keeps its routes queued for as long as it is down, and a
        reload waiting for those would wait for as long as that.
        """
        for peer in self.established_peers():
            rib = self._peers[peer].neighbor.rib
            if rib.outgoing.pending():
                return True
        return False

    def _signalled(self) -> int:
        """Take the signal received, and the reload waiting for routes: the one to act on now.

        SHUTDOWN and RESTART are returned for the caller. A reload waits until no routes are
        on their way to a peer, and is done here once they are gone, then returned. It was
        dropped instead: the signal was re-armed before the wait, so nothing remembered it.
        """
        self.signal.report()
        signaled = self.signal.received
        if signaled != Signal.NONE:
            for key in self._peers:
                peer = self._peers[key]
                if peer.neighbor.api and peer.neighbor.api['signal']:
                    peer.reactor.processes.signal(peer.neighbor, self.signal.number)
            self.signal.rearm()
            if signaled not in (Signal.RELOAD, Signal.FULL_RELOAD):
                return signaled
            # a full reload asked for while one waits is not lost to a plain one after it
            if self._reload_waiting != Signal.FULL_RELOAD:
                self._reload_waiting = signaled

        if self._reload_waiting == Signal.NONE or self._pending_adjribout():
            return Signal.NONE
        signaled, self._reload_waiting = self._reload_waiting, Signal.NONE
        self.reload()
        self.processes.start(self.configuration.processes, signaled == Signal.FULL_RELOAD)
        return signaled

    def check(self, route: str, nlri_only: bool = False) -> bool:
        from exabgp.configuration.check import check_message, check_nlri

        if not self.reload():
            return False

        check = check_nlri if nlri_only else check_message

        neighbors = self.configuration.neighbors
        for neighbor in neighbors.values():
            if not check(neighbor, route):
                return False
        return True

    def display(self, route: str, nlri_only: bool = False, generic: bool = False, command: bool = False) -> bool:
        from exabgp.configuration.check import display_message, display_nlri

        if not self.reload():
            return False

        neighbors = self.configuration.neighbors
        for neighbor in neighbors.values():
            if nlri_only:
                if not display_nlri(neighbor, route):
                    return False
            else:
                if not display_message(neighbor, route, generic=generic, command=command):
                    return False
        return True

    def run(self) -> int:
        """Main entry point - runs the asyncio event loop."""
        return asyncio.run(self.run_async())

    async def run_async(self) -> int:
        """Async version of run() - main entry point for asyncio mode

        Performs the same setup as run() but uses async event loop.
        """
        self.daemon.daemonise()

        # Create processes after closing file descriptors
        self.processes = Processes()
        self._listen_to_helpers()

        # Wire up ASYNC error handler so failed callbacks send error to CLI
        self.asynchronous.set_error_handler(self.processes.answer_error_sync)

        # Mark signal handler as ready - any signals received before this point are queued
        self.signal.mark_ready()

        # Setup listeners
        for ip in self._ips:
            if not self.listener.listen_on(ip, None, self._port, None, False):
                log.critical(
                    lazymsg('startup.failed.listener ip={ip} port={port}', ip=ip, port=self._port),
                    'reactor',
                )
                return self.Exit.listening

        if not self.reload():
            return self.Exit.configuration

        # reload() has already done this; repeating it here is what turns a port we could
        # not bind into a refusal to start, which a reload cannot do to a running daemon
        if not self._listen_for_neighbors():
            return self.Exit.listening

        # Start processes
        if not self.early_drop:
            self.processes.start(self.configuration.processes)

        # Drop privileges
        if not self.daemon.drop_privileges():
            log.critical(lazymsg('daemon.privileges.drop.failed user={u}', u=self.daemon.user), 'reactor')
            log.critical(lazymsg('daemon.privileges.help env=exabgp.daemon.user'), 'reactor')
            return self.Exit.privileges

        if self.early_drop:
            self.processes.start(self.configuration.processes)

        # Initialize logging with dropped privileges
        log.init(getenv())

        if not self.daemon.savepid():
            return self.Exit.pid

        # Setup async readers for API processes (after all processes are started)
        loop = asyncio.get_running_loop()
        self.processes.setup_async_readers(loop)
        log.debug(lazymsg('async.api.readers.configured'), 'reactor')

        # Wait for initial delay if configured
        wait = getenv().tcp.delay
        if wait:
            sleeptime = (wait * 60) - int(time.time()) % (wait * 60)
            log.debug(lazymsg('reactor.waiting seconds={s}', s=sleeptime), 'reactor')
            await asyncio.sleep(float(sleeptime))

        # Run the async main event loop
        await self._async_main_loop()

        return self.exit_code

    def register_peer(self, name: str, peer: Peer) -> None:
        self._peers[name] = peer

    def teardown_peer(self, name: str, notify: Notify) -> None:
        self._peers[name].teardown(notify)

    def disable_peer(self, name: str, notify: Notify) -> None:
        self._peers[name].disable(notify)

    def enable_peer(self, name: str) -> None:
        self._peers[name].enable()

    def shutdown(self) -> None:
        """Terminate all the current BGP connections"""
        log.critical(lazymsg('reactor.shutdown'), 'reactor')
        if self.listener is not Listener.STOPPED:
            self.listener.stop()
            self.listener = Listener.STOPPED
        for key in self._peers:
            self._peers[key].shutdown()
        self.asynchronous.clear()
        self.processes.terminate()
        self.daemon.removepid()
        self._stopping = True

    def _listen_for_neighbors(self) -> bool:
        """Bind what the configuration asks for, and close what it no longer asks for.

        This used to run once, in run(), so the set of listening sockets was whatever the
        configuration said at startup. A neighbour with its own `listen` port added by a
        reload had no socket until the daemon was restarted, and one removed by a reload
        kept its port bound for the life of the process, still accepting connections which
        nothing would serve. Running it on every reload keeps the sockets and the
        configuration saying the same thing.

        Returns whether every wanted socket is bound, so startup can refuse to continue.
        """
        listening = True
        wanted: set[tuple[str, int]] = {(ip.top(), self._port) for ip in self._ips}

        for neighbor in self.configuration.neighbors.values():
            if not neighbor.session.listen:
                continue
            md5_ip = neighbor.session.md5_ip
            # Session.missing() refuses listen without a local address, infer() makes it the md5-ip
            assert md5_ip is not None, f'{neighbor.name()} listens with no address to bind'
            wanted.add((md5_ip.top(), neighbor.session.listen))
            if self.listener.listen_on(
                md5_ip,
                neighbor.session.peer_address,
                neighbor.session.listen,
                neighbor.session.md5_password,
                neighbor.session.md5_base64,
                neighbor.session.tcp_ao_keyid,
                neighbor.session.tcp_ao_algorithm,
                neighbor.session.tcp_ao_password,
                neighbor.session.tcp_ao_base64,
                neighbor.session.source_interface,
            ):
                continue
            log.critical(
                lazymsg(
                    'startup.failed.listener ip={ip} port={port} neighbor={n}',
                    ip=md5_ip,
                    port=neighbor.session.listen,
                    n=neighbor.name(),
                ),
                'reactor',
            )
            listening = False

        self.listener.close_unwanted(wanted)
        # RFC 5082 3 where the SYN is not kept: the neighbours behind a socket decide its minimum
        self.listener.install_shared_minimum(list(self.configuration.neighbors.values()))
        return listening

    def _apply_configuration(self, *, reestablish_all: bool = False) -> None:
        for key, peer in self._peers.items():
            if key not in self.configuration.neighbors:
                log.debug(lazymsg('peer.removing name={name}', name=peer.neighbor.name()), 'reactor')
                peer.remove()

        for key, neighbor in self.configuration.neighbors.items():
            existing = self._peers.get(key)
            if existing is None or existing.stopping():
                if existing is not None:
                    cease = (
                        None
                        if existing._closes_gracefully() and not existing._teardown_by_operator
                        else existing._teardown
                    )
                    existing._stop('replaced', cease)
                    existing.stop_async_task()
                    if existing.neighbor.rib.outgoing is neighbor.rib.outgoing:
                        if existing.neighbor.rib.incoming.restarting_families():
                            existing._restart_time_expired()
                        existing._stage_neighbor(neighbor)
                        previous = existing._take_reload_previous(neighbor)
                        if previous:
                            neighbor.rib.outgoing.replace_reload(previous, neighbor.routes)
                        neighbor.rib.reset()
                    else:
                        neighbor.previous = None
                log.debug(lazymsg('peer.adding name={name}', name=neighbor.name()), 'reactor')
                self._peers[key] = Peer(neighbor, self)
            else:
                peer = existing
                deferred_reestablish = peer._deferred_reestablish
                self._reload_shutdown(peer, neighbor, recheck_reload=False)
                # Keep a disabled peer's (6, 2) teardown intact; and when no session is
                # active, swap the Neighbor directly via reconfigure() instead of leaving
                # a stale Neighbor and a pending (6, 3) teardown for the next connection.
                modified = peer.neighbor != neighbor
                status = (
                    'peer.modified'
                    if modified
                    else ('peer.restarting' if reestablish_all or deferred_reestablish else 'peer.unchanged')
                )
                if peer.has_session():
                    if peer.disabled():
                        log.debug(lazymsg('{s} key={key} action=defer', s=status, key=key), 'reactor')
                        peer.defer_neighbor(neighbor, reestablish=reestablish_all)
                    elif reestablish_all or modified or deferred_reestablish:
                        log.debug(lazymsg('{s} key={key} action=reestablish', s=status, key=key), 'reactor')
                        peer.reestablish(neighbor, forced=reestablish_all or deferred_reestablish)
                    elif peer._teardown is not None:
                        log.debug(lazymsg('{s} key={key} action=defer', s=status, key=key), 'reactor')
                        peer.defer_neighbor(neighbor)
                    else:
                        # finding what route changed and sending the delta is not obvious
                        log.debug(lazymsg('{s} key={key} action=reconfigure', s=status, key=key), 'reactor')
                        peer.reconfigure(neighbor)
                else:
                    log.debug(lazymsg('{s} key={key} action=reconfigure', s=status, key=key), 'reactor')
                    peer.reconfigure(
                        neighbor,
                        reset_delay=not peer.disabled()
                        and not neighbor.session.passive
                        and (reestablish_all or modified),
                        restarted=not peer.disabled() and reestablish_all,
                        cancel_pending=reestablish_all or modified or peer.disabled(),
                    )
            for ip in self._ips:
                if ip.afi == neighbor.session.peer_address.afi:
                    self.listener.listen_on(
                        ip,
                        neighbor.session.peer_address,
                        self._port,
                        neighbor.session.md5_password,
                        neighbor.session.md5_base64,
                        neighbor.session.tcp_ao_keyid,
                        neighbor.session.tcp_ao_algorithm,
                        neighbor.session.tcp_ao_password,
                        neighbor.session.tcp_ao_base64,
                    )

        self._listen_for_neighbors()

    def reload(self) -> bool:
        """Reload the configuration and send to the peer the route which changed"""
        log.info(lazymsg('config.reload version={v}', v=version), 'configuration')

        reloaded = self.configuration.reload()

        if not reloaded:
            log.error(lazymsg('config.reload.failed'), 'configuration')
            log.error(lazymsg('config.reload.error error={e}', e=str(self.configuration.error)), 'configuration')
            return False

        self._apply_configuration(reestablish_all=False)
        log.info(lazymsg('config.loaded'), 'reactor')

        return True

    @staticmethod
    def _reload_shutdown(peer: Peer, neighbor: Neighbor, *, recheck_reload: bool = True) -> None:
        """Apply `shutdown` if the reload changed it, and otherwise leave the peer be.

        `peer <ip> disable` and `enable` change the state without changing the file, so a
        reload which kept `shutdown` as it was must not undo them.  It is not part of
        Neighbor.__eq__ either: reestablishing the session would send (6, 3) first.
        """
        current = peer._neighbor if peer._neighbor is not None else peer.neighbor
        if current.shutdown == neighbor.shutdown:
            return
        if neighbor.shutdown:
            peer.disable(Notify(6, 2, 'disabled by a configuration reload'))
        else:
            peer.enable(recheck_reload=recheck_reload)

    def restart(self) -> None:
        """Kill the BGP session and restart it"""
        log.info(lazymsg('reactor.restart version={v}', v=version), 'reactor')

        reloaded = self.configuration.reload()

        if reloaded is not True:
            # Configuration reload failed - do not proceed with stale/invalid config
            error_msg = reloaded if isinstance(reloaded, str) else str(self.configuration.error) or 'unknown error'
            log.warning(lazymsg('config.reload.failed error={e}', e=error_msg), 'reactor')
            return

        self._apply_configuration(reestablish_all=True)
        self.processes.start(self.configuration.processes, True)

    # def nexthops (self, peers):
    # 	return dict((peer,self._peers[peer].neighbor['local-address']) for peer in peers)
