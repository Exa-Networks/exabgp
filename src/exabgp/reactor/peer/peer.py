"""BGP peer management and FSM implementation.

This module implements the BGP Finite State Machine (FSM) for managing
peer connections. Each Peer object represents a BGP neighbor and handles
connection establishment, message exchange, and session teardown.

Key classes:
    Peer: Main class managing a single BGP neighbor connection
    FSMRunner: Encapsulates generator-based FSM state
    Stats: Tracks peer statistics (messages sent/received, uptime)

FSM States (RFC 4271):
    IDLE: Initial state, waiting to start connection
    ACTIVE: Listening for incoming connection
    CONNECT: Attempting outbound connection
    OPENSENT: OPEN message sent, waiting for peer's OPEN
    OPENCONFIRM: OPENs exchanged, waiting for KEEPALIVE
    ESTABLISHED: Session active, exchanging UPDATE messages

Created by Thomas Mangin on 2009-08-25.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import Callable, Generator, Iterator
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn, cast

if TYPE_CHECKING:
    from exabgp.bgp.neighbor import Neighbor
    from exabgp.reactor.loop import Reactor
    from exabgp.reactor.network.incoming import Incoming
    from exabgp.reactor.peer.context import PeerContext
    from exabgp.reactor.peer.handlers import RouteRefreshHandler, UpdateHandler

# import traceback
from exabgp.bgp.fsm import FSM
from exabgp.bgp.message import Message, NotificationReceived, Notify, Open
from exabgp.bgp.message.direction import Direction
from exabgp.bgp.message.open.capability import REFRESH, Capability, Negotiated
from exabgp.bgp.message.open.capability.graceful import Graceful
from exabgp.bgp.message.update import Update, UpdateCollection
from exabgp.bgp.message.update.attribute import AttributeCollection
from exabgp.bgp.timer import ReceiveTimer
from exabgp.debug.report import format_exception
from exabgp.environment import getenv
from exabgp.logger import lazyexc, lazymsg, log
from exabgp.protocol.family import FamilyTuple
from exabgp.reactor.api.processes import ProcessError
from exabgp.reactor.delay import Delay
from exabgp.reactor.keepalive import KA
from exabgp.reactor.network.error import NetworkError
from exabgp.reactor.protocol import Protocol, UpdateSender
from exabgp.reactor.ratelimit import RateLimit
from exabgp.reactor.timing import LoopTimer, timed_async
from exabgp.rib.route import Route
from exabgp.util.enumeration import TriState
from exabgp.util.isolated import isolated

# RFC 4724 4.1 and 4.2 pull in opposite directions on the very first OPEN a process sends.
# If this run follows an earlier one we are the Restarting Speaker and MUST set the Restart
# State bit; if it is a genuine first start we are the Receiving Speaker and MUST NOT.
# Nothing on this box can tell the two apart: exabgp keeps no state between runs, and the
# pid file is optional, is not per neighbor, and says nothing about the session. So the
# first OPEN claims the restart. The bit only asks the peer not to wait for our End-of-RIB
# before advertising to us, so that is the cheap way to be wrong, and it is right in the
# case which costs something. Every later OPEN of this process is a reconnection rather
# than a restart, and _establish() clears the flag so that it says so.
FORCE_GRACEFUL = True


# RFC 5492 3: the NOTIFICATION a speaker which predates capabilities sends for them
UNSUPPORTED_OPTIONAL_PARAMETER = (2, 4)

# how long an established peer waits on its socket before it looks at its RIB again, when
# no API command wakes it first (ASYNC.readers)
MESSAGE_READ_SECONDS = 0.1

# the statistics counted per session, all zero when a peer is made
SESSION_COUNTERS = (
    'receive-open',
    'send-open',
    'receive-notification',
    'send-notification',
    'receive-update',
    'send-update',
    'receive-refresh',
    'send-refresh',
    'receive-keepalive',
    'send-keepalive',
    'receive-operational',
    'send-operational',
    'receive-prefixes',
    'receive-withdraws',
)


class Interrupted(Exception):
    pass


class Stop(Exception):
    pass


# ======================================================================== Counter


class Stats(dict[str, Any]):
    """Tracks peer statistics with change notification.

    Stores message counters, timestamps, and FSM state.
    Yields formatted strings for changed values via changed_statistics().
    """

    # one underscore, not two: mypyc does not mangle a private name the way Python does
    _format: ClassVar[dict[str, Callable[[Any], str]]] = {
        'complete': lambda t: 'time {}'.format(time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(t)))
    }

    def __init__(self, *args: tuple[Any, ...]) -> None:
        dict.__init__(self, args)
        self._changed: set[str] = set()

    def __setitem__(self, key: str, val: Any) -> None:
        dict.__setitem__(self, key, val)
        self._changed.add(key)

    def changed_statistics(self) -> Iterator[str]:
        for name in self._changed:
            formater = self._format.get(name, lambda v: f'counter {v}')
            yield f'statistics for {name} {formater(self[name])}'
        self._changed = set()


# ======================================================================== FSMRunner


class FSMRunner:
    """Encapsulates peer generator state machine.

    Replaces the old tri-state: None (ready), False (terminated), Generator (running).
    """

    def __init__(self) -> None:
        self._generator: Generator[Message, None, None] | None = None
        self._terminated: bool = False

    @property
    def running(self) -> bool:
        """True if generator is active."""
        return self._generator is not None

    @property
    def terminated(self) -> bool:
        """True if peer should not restart."""
        return self._terminated

    def set(self, gen: Generator[Message, None, None]) -> None:
        """Start running a generator."""
        self._generator = gen
        self._terminated = False

    def clear(self) -> None:
        """Stop generator, allow restart."""
        self._generator = None

    def terminate(self) -> None:
        """Stop generator, prevent restart."""
        self._generator = None
        self._terminated = True

    def reset(self) -> None:
        """Clear terminated flag (for reestablish)."""
        self._terminated = False

    def advance(self) -> Message:
        """Call next() on generator. Raises StopIteration when done."""
        if self._generator is None:
            raise StopIteration
        return next(self._generator)


# ======================================================================== Peer


class Peer:
    """Manages a single BGP peer connection and FSM.

    Handles the complete lifecycle of a BGP session:
    - Connection establishment (active/passive)
    - OPEN message exchange and capability negotiation
    - UPDATE message sending/receiving
    - KEEPALIVE timer management
    - Graceful restart and session teardown

    Supports both sync (generator) and async (asyncio) operation modes.
    """

    def __init__(self, neighbor: Neighbor, reactor: Reactor) -> None:
        # Maximum connection attempts (0 = unlimited)
        self.max_connection_attempts: int = getenv().tcp.attempts
        self.connection_attempts: int = 0
        self.bind: bool = bool(getenv().tcp.bind)

        now: float = time.time()

        self.reactor: Reactor = reactor
        self.neighbor: Neighbor = neighbor
        # The next restart neighbor definition
        self._neighbor: Neighbor | None = None
        # Static routes from earlier unapplied reloads so back-to-back reloads withdraw them
        self._staged_previous_routes: list[Route] = []
        # True when restart() ran while an active session was disabled
        self._deferred_reestablish: bool = False
        # True when an active reestablish() was explicitly forced (e.g. restart())
        self._forced_reestablish: bool = False

        self.proto: Protocol | None = None
        self.fsm: FSM = FSM(self, FSM.IDLE)
        self.stats: Stats = Stats()
        self.stats.update(
            {
                'fsm': self.fsm,
                'creation': now,  # when the peer was created
                'reset': now,  # time of last reset
                'complete': 0,  # when did the peer got established
                'up': 0,
                'down': 0,
            },
        )
        self.stats.update(dict.fromkeys(SESSION_COUNTERS, 0))

        self.fsm_runner: FSMRunner = FSMRunner()
        self._async_task: asyncio.Task[None] | None = None  # For async mode
        # The task of the session in progress, inside _async_task: a connection which
        # replaces the session, or a stop, cancels it, and _async_task goes on
        self._session_task: asyncio.Task[None] | None = None
        # RFC 4271 6.8: a connection which collided with ours in OpenSent, held until its
        # OPEN says which of the two is kept, and the task reading that OPEN
        self._contender: Protocol | None = None
        self._contender_task: asyncio.Task[None] | None = None

        # The peer should restart after a stop
        self._restart: bool = True
        # Whether the next OPEN we send claims the RFC 4724 Restart State bit. True until
        # this process has held a session with this neighbor, and again after an operator
        # asked for the session to be re-established.
        self._restarted: bool = FORCE_GRACEFUL

        # We have been asked to teardown the session with this code
        # The NOTIFICATION to close the session with, once one is asked for.  It was the
        # Cease subcode as an int, which made a subcode of 0 look like no teardown at all
        self._teardown: Notify | None = None
        # The teardown was asked for by an operator (API teardown, disable): RFC 4486 4 has
        # it sent even with Graceful Restart, which only a restart of ours keeps quiet
        self._teardown_by_operator: bool = False
        # the families our End-of-RIB went out for on this session (RFC 7313 4)
        self._end_of_rib_sent: set[FamilyTuple] = set()
        # The Cease the operator disabled the session with, None while it is enabled.  It is
        # also the teardown disable() asked for, so enable() can tell that one from any other.
        self._disable: Notify | None = Notify(6, 2) if neighbor.shutdown else None

        self._delay: Delay = Delay()
        self._rate: RateLimit = RateLimit()
        self.recv_timer: ReceiveTimer | None = None
        # RFC 4724 4.2: the peer's Restart Time, counting from the loss of its Graceful
        # Restart session, and the session its stale routes were received on
        self._restart_timer: asyncio.TimerHandle | None = None
        self._restart_negotiated: Negotiated | None = None
        # RFC 5492 3: the peer refused an OPEN for its Capabilities Optional Parameter
        # (Unsupported Optional Parameter, 2/4), so our OPENs to it carry none from now on
        self.capabilities_refused = False

    def id(self) -> str:
        return f'peer-{self.neighbor.uid}'

    def _close(self, message: str = '', error: str | Exception = '') -> None:
        if self.fsm not in (FSM.IDLE, FSM.ACTIVE):
            try:
                if self.neighbor.api and self.neighbor.api['neighbor-changes']:
                    self.reactor.processes.down(self.neighbor, message)
            except ProcessError:
                log.debug(
                    lazymsg('peer.close.api.failed reason=process_error'),
                    self.id(),
                )
        self.fsm.change(FSM.IDLE)
        # An API command sent with sync waits for this session to flush, which it never will
        # now, and the reactor waits with it. Its routes stay in the RIB for the next session.
        self.neighbor.rib.outgoing.fire_flush_callbacks()

        self.stats.update(
            {
                'fsm': self.fsm,
                'reset': time.time(),
                'complete': 0,
                'receive-open': 0,
                'send-open': 0,
                'receive-notification': 0,
                'send-notification': 0,
                'receive-update': 0,
                'send-update': 0,
                'receive-refresh': 0,
                'send-refresh': 0,
                'receive-keepalive': 0,
                'send-keepalive': 0,
                'receive-operational': 0,
                'send-operational': 0,
                'receive-prefixes': 0,
                'receive-withdraws': 0,
            },
        )

        if self.proto:
            try:
                message = f'peer reset, message [{message}] error[{error}]'
            except UnicodeDecodeError as msg_err:
                message = f'peer reset, message [{message}] error[{msg_err}]'
            self.proto.close(message)
        self._delay.increase()

        self.proto = None

    def _reset(self, message: str = '', error: str | Exception = '') -> None:
        # RFC 4724 4.2 is about the TCP session being lost; a NOTIFICATION ends the
        # session without Graceful Restart
        if isinstance(error, NetworkError):
            self._retain_for_restart()
        self._close(message, error)

        if not self._restart or self.neighbor.ephemeral:
            self.fsm_runner.terminate()
            return

        self._prepare_next_session()

    def _prepare_next_session(self) -> None:
        """Ready the peer for the session after the one which has just ended."""
        self.fsm_runner.clear()
        self._teardown = None
        self._teardown_by_operator = False
        self._deferred_reestablish = False
        self._forced_reestablish = False

        # Swap to any reloaded neighbor and apply its static-route delta before reset_rib()
        # clears pending queues, so deleted routes leave the cached RIB without queueing
        # withdraws for the next session or leaking across a subsequent idle reload.
        if self._neighbor:
            if self.neighbor is not self._neighbor:
                self.neighbor.messages.clear()
                self.neighbor.refresh.clear()
                self.neighbor = self._neighbor
            self._neighbor = None
            previous = self._take_reload_previous(self.neighbor)
            if previous or self.neighbor.routes:
                self.neighbor.rib.outgoing.replace_reload(previous, self.neighbor.routes)
            self.neighbor.rib.reset()
        else:
            self.neighbor.reset_rib()

    def _peer_graceful_restart(self) -> Graceful | None:
        """The Graceful Restart capability the peer sent on the established session, if it did."""
        if self.proto is None or self.fsm != FSM.ESTABLISHED:
            return None
        received = self.proto.negotiated.received_open
        if received is None or not received.capabilities.announced(Capability.CODE.GRACEFUL_RESTART):
            return None
        graceful = received.capabilities[Capability.CODE.GRACEFUL_RESTART]
        # a mocked session answers every attribute; only the capability says it is the capability
        if graceful.ID != Capability.CODE.GRACEFUL_RESTART:
            return None
        return cast(Graceful, graceful)

    def _retain_for_restart(self) -> None:
        """RFC 4724 4.2: keep a Graceful Restart peer's routes as stale for its Restart Time."""
        restart = self._peer_graceful_restart()
        if restart is None:
            return
        assert self.proto is not None, 'the capability was read from the session'
        deleted = self.neighbor.rib.incoming.retain_for_restart(list(restart.families()))
        if deleted:
            log.info(lazymsg('graceful-restart.restarted-again removed={n}', n=len(deleted)), self.id())
            self.tell_api_withdrawn(deleted, self.proto.negotiated)
        self._restart_negotiated = self.proto.negotiated
        self._cancel_restart_timer()
        self._restart_timer = asyncio.get_running_loop().call_later(restart.restart_time, self._restart_time_expired)
        log.info(lazymsg('graceful-restart.retained restart-time={t}', t=restart.restart_time), self.id())

    def _cancel_restart_timer(self) -> None:
        if self._restart_timer is not None:
            self._restart_timer.cancel()
            self._restart_timer = None

    def _restart_time_expired(self) -> None:
        """RFC 4724 4.2: no new session within the Restart Time, the stale routes go."""
        self._restart_timer = None
        expired = self.neighbor.rib.incoming.expire_restart()
        log.info(lazymsg('graceful-restart.expired removed={n}', n=len(expired)), self.id())
        self.tell_api_withdrawn(expired, self._restart_negotiated)

    def _resume_incoming(self) -> None:
        """A session starts: keep what a restart retained for the families its new OPEN allows.

        RFC 4724 4.2: the stale routes of a family go at once when the new OPEN has no
        Graceful Restart capability, does not name the family, or clears its Forwarding
        State bit for it. They go too when the new session did not negotiate the family:
        its End-of-RIB, which would end them, is ignored (UpdateHandler._end_of_rib), so
        nothing else would before the Restart Time this new session cancels.
        """
        self._cancel_restart_timer()
        incoming = self.neighbor.rib.incoming
        assert self.proto is not None
        received = self.proto.negotiated.received_open
        graceful: Graceful | None = None
        if received is not None and received.capabilities.announced(Capability.CODE.GRACEFUL_RESTART):
            graceful = cast(Graceful, received.capabilities[Capability.CODE.GRACEFUL_RESTART])
        kept: set[FamilyTuple] = set()
        removed: list[Route] = []
        negotiated = set(self.proto.negotiated.families)
        for family in incoming.restarting_families():
            forwarding = graceful is not None and graceful.get(family, 0) & Graceful.FORWARDING_STATE
            if forwarding and family in negotiated:
                kept.add(family)
                continue
            removed.extend(incoming.end_restart(family))
        incoming.start_session(kept)
        self.tell_api_withdrawn(removed, self._restart_negotiated)

    def tell_api_withdrawn(self, routes: list[Route], negotiated: Negotiated | None) -> None:
        """Tell the API processes that routes the peer sent are gone, as a withdrawal would."""
        if not routes or negotiated is None or not self.neighbor.api:
            return
        api = self.neighbor.api
        if not api['receive-update'] or not (api['receive-parsed'] or api['receive-consolidate']):
            return
        collection = UpdateCollection([], [route.nlri for route in routes], AttributeCollection())
        update = Update.from_collection(collection)
        self.reactor.processes.message(Message.CODE.UPDATE, self, 'receive', update, b'', b'', negotiated)

    def _stop(self, message: str, cease: Notify | None) -> None:
        self.fsm_runner.clear()
        self._cancel_session()
        self._drop_contender()
        self._cancel_restart_timer()
        if self.proto:
            if cease is not None:
                self._cease_now(cease)
            self._close(f'stop, message [{message}]')

    def _cancel_session(self) -> None:
        """Stop the task running the session, which must not act on what replaces it."""
        task = self._session_task
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()

    def _cease_now(self, cease: Notify) -> None:
        """Send a Cease on the current connection, and close it, without waiting.

        For a session ended from outside the task running it, which is cancelled and will
        not send it. Only a session which got as far as our OPEN is told: before it, RFC
        4271 8.2.2 drops the TCP connection and says nothing.
        """
        if self.proto is None or self.proto.connection is None:
            return
        if self.fsm not in (FSM.OPENSENT, FSM.OPENCONFIRM, FSM.ESTABLISHED):
            return
        packed = cease.notification.pack_message(self.proto.negotiated)
        if self.proto.connection.send_and_close(packed):
            self.stats['send-notification'] += 1
            log.debug(lazymsg('notification.sent code={c} subcode={sc}', c=cease.code, sc=cease.subcode), self.id())

    def _closes_gracefully(self) -> bool:
        """Whether the session ends without a NOTIFICATION, for the peer to keep our routes (RFC 4724)."""
        if self.fsm != FSM.ESTABLISHED or self.proto is None or self.proto.negotiated.sent_open is None:
            return False
        if not self.neighbor.capability.graceful_restart:
            return False
        return self.proto.negotiated.sent_open.capabilities.announced(Capability.CODE.GRACEFUL_RESTART)

    # logging

    def me(self, message: str) -> str:
        return f'peer {self.neighbor.session.peer_address} ASN {self.neighbor.session.peer_as:<7} {message}'

    # control

    def can_reconnect(self) -> bool:
        """Check if peer can attempt another connection"""
        if self.max_connection_attempts == 0:  # unlimited
            return True
        return self.connection_attempts < self.max_connection_attempts

    def stopping(self) -> bool:
        """The peer has been told to go away and is not coming back.

        reestablish() sets a teardown too, and that peer is returning, so the teardown
        alone does not say this. Only a peer which will not restart is on its way out.
        """
        return self._teardown is not None and not self._restart

    def stop(self) -> None:
        self._cancel_restart_timer()
        self._teardown = Notify(6, 3)
        self._teardown_by_operator = False
        self._restart = False
        self._restarted = False
        self._neighbor = None
        self._deferred_reestablish = False
        self._forced_reestablish = False
        self._staged_previous_routes.clear()
        self._delay.reset()
        self.fsm.change(FSM.IDLE)
        self.stats.update(
            {
                'fsm': self.fsm,
                'reset': time.time(),
                'complete': 0,
                'receive-open': 0,
                'send-open': 0,
                'receive-notification': 0,
                'send-notification': 0,
                'receive-update': 0,
                'send-update': 0,
                'receive-refresh': 0,
                'send-refresh': 0,
                'receive-keepalive': 0,
                'send-keepalive': 0,
                'receive-operational': 0,
                'send-operational': 0,
            },
        )
        self.neighbor.rib.uncache()

    def remove(self) -> None:
        # RFC 4486 4: a peer de-configured SHOULD be sent Peer De-configured
        self._stop('removed', Notify(6, 3, 'the peer was removed from the configuration'))
        self.stop()

    def shutdown(self) -> None:
        # RFC 4486 4: Administrative Shutdown, unless Graceful Restart was negotiated: the
        # peer then keeps our routes while we restart, which a NOTIFICATION would end
        cease = None if self._closes_gracefully() else Notify(6, 2, 'exabgp is shutting down')
        self._stop('shutting down', cease)
        self.stop()

    def resend(self, enhanced: bool, family: FamilyTuple | None = None) -> None:
        outgoing = self.neighbor.rib.outgoing
        held_back = self._borr_held_back(enhanced, family)
        for each in self._resend_families(family):
            outgoing.resend(enhanced and each not in held_back, each)
        self._delay.reset()

    def _resend_families(self, family: FamilyTuple | None) -> set[FamilyTuple]:
        """The families a refresh of ours replays: configured, and negotiated once established.

        RFC 2918 4: the <AFI, SAFI> of a ROUTE-REFRESH "should be one of the <AFI, SAFI>
        that the peer has advertised". The configured families alone sent a BoRR and an
        EoRR for a family the peer said it does not have.
        """
        requested = set(self.neighbor.rib.outgoing.families) if family is None else {family}
        if self.proto is not None:
            requested &= set(self.proto.negotiated.families)
        return requested

    def _borr_held_back(self, enhanced: bool, family: FamilyTuple | None) -> set[FamilyTuple]:
        """The families a BoRR may not be sent for yet.

        RFC 7313 4: a speaker doing Graceful Restart "MUST NOT send a BoRR for an <AFI, SAFI>
        to a neighbor before it sends the EoR".  Those families are replayed without the
        markers, as a plain refresh.
        """
        if not enhanced or self.proto is None or self.proto.negotiated.sent_open is None:
            return set()
        if not self.proto.negotiated.sent_open.capabilities.announced(Capability.CODE.GRACEFUL_RESTART):
            return set()
        requested = set(self.neighbor.rib.outgoing.families) if family is None else {family}
        return requested - self._end_of_rib_sent

    def _take_reload_previous(self, neighbor: Neighbor) -> list[Route]:
        """Return static routes from all unapplied reload baselines and clear them."""
        previous = list(self._staged_previous_routes)
        self._staged_previous_routes.clear()
        if neighbor.previous is not None:
            previous.extend(neighbor.previous.routes)
            neighbor.previous = None
        return previous

    def _stage_neighbor(self, restart_neighbor: Neighbor | None) -> None:
        """Record a reloaded Neighbor, preserving all unapplied route baselines across back-to-back reloads."""
        if restart_neighbor is None:
            return
        if self._neighbor is not None:
            if self._neighbor.previous is not None:
                self._staged_previous_routes.extend(self._neighbor.previous.routes)
                self._neighbor.previous = None
            self._staged_previous_routes.extend(self._neighbor.routes)
        self._neighbor = restart_neighbor

    def defer_neighbor(self, restart_neighbor: Neighbor, *, reestablish: bool = False) -> None:
        """Queue a reloaded Neighbor for after the active session tears down, keeping its teardown intact."""
        self._stage_neighbor(restart_neighbor)
        if reestablish:
            self._deferred_reestablish = True

    def reestablish(self, restart_neighbor: Neighbor | None = None, *, forced: bool = False) -> None:
        # we want to tear down the session and re-establish it
        self._drop_contender()
        self._teardown = Notify(6, 3)
        self._teardown_by_operator = False
        self._restart = True
        self._restarted = True
        if forced or self._deferred_reestablish or (restart_neighbor is None and self._neighbor is None):
            self._forced_reestablish = True
        self._deferred_reestablish = False
        self._stage_neighbor(restart_neighbor)
        self._delay.reset()

    def _rebind_proto(self) -> None:
        """Point an active Protocol and its Negotiated state at the current Neighbor."""
        if self.proto is None:
            return
        self.neighbor.session.adopt_discovery(self.proto.neighbor.session)
        self.proto.neighbor = self.neighbor
        self.proto.negotiated.neighbor = self.neighbor
        self.proto.negotiated.role_otc = self.neighbor.session.role_otc

    def reconfigure(
        self,
        restart_neighbor: Neighbor | None = None,
        *,
        reset_delay: bool = False,
        restarted: bool = False,
        cancel_pending: bool = False,
    ) -> None:
        if cancel_pending and self.proto is None:
            self._cancel_session()
            self._drop_contender()
            if not self.disabled() and self._restart:
                self._teardown = None
                self._teardown_by_operator = False
                self._forced_reestablish = False
        # we want to update the route which were in the configuration file
        self._stage_neighbor(restart_neighbor)
        # Update self.neighbor immediately so API processes see the new configuration
        # during RELOAD (SIGUSR1), not just during connection reset
        if restart_neighbor:
            self.neighbor = restart_neighbor
            self._rebind_proto()

            # If peer is not ESTABLISHED, update RIB directly since the main loop
            # isn't running to process the _neighbor variable later.
            # GitHub issue #1126: stale adj-rib when neighbor offline during reload
            if self.fsm != FSM.ESTABLISHED:
                previous = self._take_reload_previous(restart_neighbor)
                self.neighbor.rib.outgoing.replace_reload(previous, restart_neighbor.routes)
                self._neighbor = None  # Prevent double-processing when peer connects
        if restarted:
            self._restarted = True
        if reset_delay:
            self._delay.reset()

    def _announce_up_to_the_api(self) -> None:
        if not (self.neighbor.api and self.neighbor.api['neighbor-changes']):
            return
        try:
            self.reactor.processes.up(self.neighbor)
        except ProcessError:
            # RFC 4486 Out of Resources: we cannot carry on for want of a local resource,
            # the helper process.  This was (6, 0), which IANA lists as Reserved
            raise Notify(6, 8, 'the API process could not be told the session is up') from None

    def teardown(self, notify: Notify, restart: bool = True) -> None:
        self._restart = restart
        self._teardown = notify
        self._teardown_by_operator = True
        self._delay.reset()

    def disabled(self) -> bool:
        return self._disable is not None

    def has_session(self) -> bool:
        """Whether a TCP connection is currently established or handshaking."""
        return self.proto is not None

    def disable(self, notify: Notify) -> None:
        """Close the session with `notify` and do not open another until enable().

        The peer stays in the reactor, so its RIB, and what the API announces to it while it
        is down, is sent once it is enabled again (issue #1013).
        """
        if (
            self.has_session()
            and self._teardown is not None
            and not self._teardown_by_operator
            and self._restart
            and (self._forced_reestablish or self._neighbor is None or self.neighbor == self._neighbor)
        ):
            self._deferred_reestablish = True
        self._forced_reestablish = False
        self._disable = notify
        self.teardown(notify)
        self._drop_contender()
        if self.proto is None:
            self._cancel_session()

    def enable(self, *, recheck_reload: bool = True) -> None:
        # a disable the session has not acted on yet is withdrawn, not carried out later
        # against the next session; if a reload deferred a modified neighbor (or a restart)
        # while that session was still open, switch to a (6, 3) reestablish instead.
        if self._teardown is not None and self._teardown is self._disable:
            if (
                recheck_reload
                and self.has_session()
                and (self._deferred_reestablish or (self._neighbor is not None and self.neighbor != self._neighbor))
            ):
                self._drop_contender()
                self._teardown = Notify(6, 3)
                self._teardown_by_operator = False
                self._restarted = True
                self._forced_reestablish = self._deferred_reestablish
            else:
                self._teardown = None
                self._teardown_by_operator = False
                self._forced_reestablish = False
                if self.fsm == FSM.ESTABLISHED:
                    self._restarted = False
                if recheck_reload and self.has_session() and self._neighbor is not None:
                    pending = self._neighbor
                    self.neighbor = pending
                    self._rebind_proto()
                    if self.fsm != FSM.ESTABLISHED:
                        previous = self._take_reload_previous(pending)
                        self.neighbor.rib.outgoing.replace_reload(previous, pending.routes)
                        self._neighbor = None
        self._deferred_reestablish = False
        self._disable = None
        self._delay.reset()

    def _park(self) -> None:
        """What _reset would do, for a disabled peer which has no session to reset.

        A teardown asked for meanwhile, by disable() or by a reload's reestablish(), has
        nothing to close, and left pending it would close the first session after enable().
        The neighbour a reload handed over is taken now, not after that session.
        """
        if self.fsm != FSM.IDLE:
            self.fsm.change(FSM.IDLE)
        self._teardown = None
        self._teardown_by_operator = False
        self._deferred_reestablish = False
        self._forced_reestablish = False
        if self._neighbor:
            self.neighbor = self._neighbor
            self._neighbor = None
            previous = self._take_reload_previous(self.neighbor)
            if previous or self.neighbor.routes:
                self.neighbor.rib.outgoing.replace_reload(previous, self.neighbor.routes)

    def socket(self) -> int:
        if self.proto:
            return self.proto.fd()
        return -1

    def handle_connection(self, connection: Incoming) -> Iterator[bool] | None:
        log.debug(lazymsg('peer.fsm.state state={s}', s=self.fsm.name()), self.id())

        # a peer whose neighbour has been removed from the configuration cannot serve this
        # connection: its next turn drops it from the reactor. Accepting one anyway left
        # the socket owned by an object nobody held any more, stuck in CLOSE_WAIT.
        if self.stopping():
            log.debug(
                lazymsg('peer.connection.rejected connection={c} reason=peer_removed', c=connection.name()),
                self.id(),
            )
            return connection.notification(6, 3, b'no session configured for the peer')

        # RFC 4486 4: a connection the speaker "decides to disallow" is Connection Rejected
        if self._disable is not None:
            log.debug(
                lazymsg('peer.connection.rejected connection={c} reason=disabled', c=connection.name()),
                self.id(),
            )
            return connection.notification(6, 5, b'the session is administratively disabled')

        # RFC 4724 4.2: a peer which advertised Graceful Restart and connects again while we
        # still hold its session established has restarted, and the old session is over.
        # Only once the new connection has sent a valid OPEN: ending the session on the TCP
        # handshake alone let anyone reaching us from the peer's address reset it
        if self._peer_graceful_restart() is not None:
            self._hold_contender(connection, restart=True)
            return None

        # if the other side fails, we go back to idle
        if self.fsm == FSM.ESTABLISHED:
            log.debug(
                lazymsg('peer.connection.rejected connection={c} reason=already_established', c=connection.name()),
                self.id(),
            )
            return connection.notification(6, 7, b'could not accept the connection, already established')

        if self.fsm == FSM.OPENCONFIRM and self._openconfirm_wins_collision():
            log.debug(
                lazymsg(
                    'peer.connection.rejected connection={c} reason=higher_router_id_outgoing', c=connection.name()
                ),
                self.id(),
            )
            return connection.notification(
                6,
                7,
                b'could not accept the connection, as another connection is already in open-confirm and will go through',
            )

        # RFC 4271 6.8: in OpenSent the peer's BGP Identifier is not known yet. Closing ours
        # at once, whatever it was, closed both connections when both speakers did it
        if self.fsm == FSM.OPENSENT:
            self._hold_contender(connection, restart=False)
            return None

        # accept the connection
        if self.proto:
            log.debug(
                lazymsg('peer.connection.closing connection={c} reason=higher_router_id_incoming', c=connection.name()),
                self.id(),
            )
            self._supersede()
        self._abandon_connect()
        self.proto = Protocol(self).accept(connection)
        self.fsm_runner.clear()
        # Let's make sure we do some work with this connection
        self._delay.reset()
        return None

    def _abandon_connect(self) -> None:
        """Stop the task still opening our own connection, the peer's having come first.

        Left to run, a connection which then failed closed the one accepted meanwhile, and
        one which succeeded took its place: either way the peer was sent nothing on it. The
        loop in run() starts a session on the connection accepted. A task which waits for a
        connection (bgp.passive, FSM ACTIVE) is given this one, and is left alone.
        """
        assert self.proto is None, 'a session with a connection is superseded, not abandoned'
        if self.fsm != FSM.ACTIVE:
            self._cancel_session()

    def _supersede(self) -> None:
        """Close the connection an incoming one replaces, and stop the task running it.

        RFC 4271 6.8 closes the losing connection of a collision with a Cease, which RFC
        4486 4 makes Connection Collision Resolution. It was closed without one, and the
        task left running on it carried on with the incoming connection: the hold timer of
        a session it never opened sent Hold Timer Expired on it.
        """
        self._cancel_session()
        self._cease_now(Notify(6, 7, 'connection collision resolution'))
        self._close('closing outgoing connection as we have another incoming on with higher router-id')

    def _outgoing_wins_collision(self, received: Open) -> bool:
        """RFC 4271 6.8: whether our connection is kept over the one the peer initiated.

        The convention is to compare the BGP Identifiers of the peers involved in the
        collision and to retain only the connection initiated by the BGP speaker with the
        higher-valued BGP Identifier. RFC 6286 2.3: identical identifiers, which only an
        external peer may have, keep the connection of the speaker with the larger AS
        number, the four-octet one.
        """
        assert self.neighbor.session.router_id is not None  # Must exist at this point
        local_id = bytes(self.neighbor.session.router_id.pack_ip())
        remote_id = bytes(received.router_id.pack_ip())
        if remote_id != local_id:
            return remote_id < local_id
        remote_as = received.asn
        if received.capabilities.announced(Capability.CODE.FOUR_BYTES_ASN):
            remote_as = received.capabilities.four_octet_asn()
        # with no local-as we speak with the peer's own AS, and nothing can tell us apart
        local_as = self.neighbor.session.open_asn() if self.neighbor.session.local_as else remote_as
        return int(remote_as) < int(local_as)

    def _openconfirm_wins_collision(self) -> bool:
        """RFC 4271 6.8: whether the session in OpenConfirm is kept over a new connection.

        The OPEN that session received stands for the one the new connection will send: both
        come from the same speaker, and say the same identifier and AS.
        """
        assert self.proto is not None and self.proto.negotiated.received_open is not None
        return self._outgoing_wins_collision(self.proto.negotiated.received_open)

    def _hold_contender(self, connection: Incoming, restart: bool) -> None:
        """Keep a connection until its OPEN is read, sending ours on it first.

        RFC 4271 6.8: one colliding with ours in OpenSent (`restart` False), whose OPEN says
        the peer's BGP Identifier, which decides which of the two is closed. RFC 4724 4.2:
        one arriving while the session of a Graceful Restart peer is established (`restart`
        True), which ends that session only once its OPEN is found valid. Why it was held
        is fixed now: a collision is never taken for a restart because our session reached
        Established while its OPEN was awaited. One connection is held at a time: a newer
        one replaces it, as the peer gave up on it.
        """
        self._drop_contender()
        reason = 'graceful_restart' if restart else 'collision'
        log.debug(
            lazymsg('peer.connection.holding connection={c} reason={r}', c=connection.name(), r=reason), self.id()
        )
        contender = Protocol(self)
        contender.connection = connection
        self._contender = contender
        self._contender_task = asyncio.get_running_loop().create_task(
            self._resolve_collision(contender, connection, restart)
        )

    def _drop_contender(self) -> None:
        """Close the connection held for its OPEN, and stop the task reading it."""
        task, self._contender_task = self._contender_task, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        contender, self._contender = self._contender, None
        if contender is not None and contender.connection is not None:
            contender.connection.close()
            contender.connection = None

    async def _exchange_opens(self, contender: Protocol) -> tuple[Open | None, Open]:
        """Send our OPEN on a held connection, then read the peer's: what was sent, and read.

        Our OPEN goes first, as on any connection we accept: a peer which waits for it before
        sending its own (RFC 4271 DelayOpen, or an exabgp mirroring our AS) otherwise never
        sends one, and was dropped after bgp.openwait on every attempt. With no local-as we
        mirror the peer's AS, which only its OPEN on this connection says: then we read
        first, as every session mirroring the AS does, and None was sent.
        """
        assert contender.connection is not None
        sent = await contender.new_open() if contender.neighbor.session.local_as else None
        received = await contender.read_open(contender.connection.peer)
        return sent, received

    async def _resolve_collision(self, contender: Protocol, connection: Incoming, restart: bool) -> None:
        """Exchange OPENs on the held connection, then keep one connection of two."""
        assert contender.connection is not None
        wait = getenv().bgp.openwait
        try:
            sent, received = await asyncio.wait_for(self._exchange_opens(contender), timeout=wait)
        except Notify as notify:
            self._refuse_contender(contender, notify)
            return
        except (TimeoutError, NetworkError, NotificationReceived) as exc:
            # nothing to tell: the peer closed it, or never sent the OPEN it is held for
            log.debug(lazymsg('peer.connection.dropped reason=collision error={e}', e=str(exc)), self.id())
            self._drop_contender()
            return
        assert self._contender is contender, 'a replaced contender has its task cancelled'
        cease = self._contender_cease(received, sent, restart)
        if cease is not None:
            self._refuse_contender(contender, cease)
            return
        self._contender = None
        self._contender_task = None
        if self.fsm == FSM.ESTABLISHED:
            assert restart and self._peer_graceful_restart() is not None, 'only a restart replaces a session'
            self._replace_restarted_session(connection, received, sent)
            return
        self._take_contender(connection, received, sent)

    def _contender_cease(self, received: Open, sent: Open | None, restart: bool) -> Notify | None:
        """The Cease closing the connection held for its OPEN, None when it is the one kept."""
        if self.stopping():
            return Notify(6, 3, 'no session configured for the peer')
        if self._disable is not None:
            return Notify(6, 5, 'the session is administratively disabled')
        if self.fsm == FSM.ESTABLISHED:
            # RFC 4271 6.8: a collision with an established connection closes the new one.
            # RFC 4724 4.2 overrides it for a connection which arrived during that session
            if restart and self._peer_graceful_restart() is not None:
                return self._restart_open_error(received, sent)
            return Notify(6, 7, 'could not accept the connection, already established')
        if self.fsm not in (FSM.OPENSENT, FSM.OPENCONFIRM):
            # ours ended before the OPEN came: the peer's is the only connection left
            return None
        if self._outgoing_wins_collision(received):
            return Notify(6, 7, 'connection collision resolution')
        return None

    def _restart_open_error(self, received: Open, sent: Open | None) -> Notify | None:
        """The Notify refusing the OPEN of a restarted peer's new connection, None when it is valid.

        The established session ends only for an OPEN the new session would accept, as
        checked against the OPEN we sent on the new connection, or on the session when we
        mirror the AS and sent none yet: anything less, a stranger reaching us from the
        peer's address, would reset a working session.
        """
        assert self.proto is not None and self.proto.negotiated.sent_open is not None
        probe = Negotiated.make_negotiated(self.neighbor, Direction.IN)
        probe.sent(sent if sent is not None else self.proto.negotiated.sent_open)
        probe.received(received)
        error = probe.validate(self.neighbor)
        return None if error is None else Notify(*error)

    def _refuse_contender(self, contender: Protocol, notify: Notify) -> None:
        """Send `notify` on the connection held for its OPEN, and close it."""
        assert contender.connection is not None
        log.debug(
            lazymsg(
                'peer.connection.rejected code={c} subcode={sc} reason=collision', c=notify.code, sc=notify.subcode
            ),
            self.id(),
        )
        if contender.connection.send_and_close(notify.notification.pack_message(contender.negotiated)):
            self.stats['send-notification'] += 1
        self._drop_contender()

    def _take_contender(self, connection: Incoming, received: Open, sent: Open | None) -> None:
        """Close ours with a Cease, and go on with the connection whose OPEN was read."""
        log.debug(
            lazymsg('peer.connection.closing connection={c} reason=higher_router_id_incoming', c=connection.name()),
            self.id(),
        )
        if self.proto:
            self._supersede()
        self._adopt(connection, received, sent)

    def _replace_restarted_session(self, connection: Incoming, received: Open, sent: Open | None) -> None:
        """RFC 4724 4.2: end the session of a restarted peer as a lost TCP session, and take its new one.

        The previous TCP session "is simply closed": no NOTIFICATION, which would end the
        session without Graceful Restart. Refused instead, the peer waited for our hold timer,
        whose expiry sent Hold Timer Expired and dropped the routes the restart keeps.
        """
        log.debug(
            lazymsg('peer.connection.replacing connection={c} reason=graceful_restart', c=connection.name()),
            self.id(),
        )
        self._cancel_session()
        self._retain_for_restart()
        self._close('the peer restarted, its new connection replaces the session')
        assert self.proto is None, 'the old connection must be closed before the new one is taken'
        self._prepare_next_session()
        self._adopt(connection, received, sent)

    def _adopt(self, connection: Incoming, received: Open, sent: Open | None) -> None:
        """Make the held connection the session, which goes on from the OPENs exchanged on it."""
        assert connection.io is not None, 'the connection kept is the one whose OPEN was just read'
        # ours may have ended while the OPEN was awaited, and another be on its way already
        self._abandon_connect()
        # made again, so the session is over the neighbour of now, should a reload have run
        taken = Protocol(self).accept(connection)
        taken.open_read = received
        taken.open_sent = sent
        self.proto = taken
        self.fsm_runner.clear()
        self._delay.reset()

    def established(self) -> bool:
        return self.fsm == FSM.ESTABLISHED

    def negotiated_families(self) -> str:
        if self.proto:
            families = [f'{x[0]}/{x[1]}' for x in self.proto.negotiated.families]
        else:
            families = [f'{x[0]}/{x[1]}' for x in self.neighbor.families()]

        if len(families) > 1:
            joined = ' '.join(families)
            return f'[ {joined} ]'
        if len(families) == 1:
            return families[0]

        return ''

    async def _connect(self) -> None:
        """Establishes connection using asyncio

        Raises:
            Interrupted: If connection fails or is interrupted
        """
        # Increment connection attempt counter
        self.connection_attempts += 1

        proto = Protocol(self)
        try:
            # Use async connect instead of generator
            connected = await proto.connect()

            if not connected:
                if self.proto:
                    self._close(
                        f'connection to {self.neighbor.session.peer_address}:{self.neighbor.session.connect} failed'
                    )
                raise Interrupted('connection failed')

            if proto.neighbor is not self.neighbor:
                self.neighbor.session.adopt_discovery(proto.neighbor.session)
                proto.neighbor = self.neighbor
                proto.negotiated = Negotiated.make_negotiated(self.neighbor, Direction.IN)

            self.proto = proto

        except asyncio.CancelledError:
            if proto.connection is not None:
                proto.connection.close()
                proto.connection = None
            raise

        except Stop:
            # Connection failed
            if self.proto:
                self._close(
                    f'connection to {self.neighbor.session.peer_address}:{self.neighbor.session.connect} failed'
                )
            raise Interrupted('connection failed') from None

    async def _send_open(self) -> Open:
        """Sends OPEN message using async I/O, unless it went out while the connection was held"""
        assert self.proto is not None
        if self.proto.open_sent is not None:
            already, self.proto.open_sent = self.proto.open_sent, None
            return already
        return await self.proto.new_open()

    async def _read_open(self) -> Open:
        """Reads OPEN message using async I/O"""
        assert self.proto is not None
        assert self.neighbor.session.peer_address is not None
        wait = getenv().bgp.openwait
        try:
            # Use asyncio timeout instead of ReceiveTimer
            message = await asyncio.wait_for(
                self.proto.read_open(self.neighbor.session.peer_address.top()), timeout=wait
            )
            return message
        except TimeoutError:
            # RFC 4271 8.2.2: the hold timer expiring in OpenSent sends Hold Timer Expired.
            # (5, 1) is RFC 6608's for a message which arrived, and here none did
            raise Notify(4, 0, f'no OPEN received within {wait} seconds') from None

    async def _send_ka(self) -> None:
        """Sends KEEPALIVE message using async I/O"""
        assert self.proto is not None
        await self.proto.new_keepalive('OPENCONFIRM')

    async def _read_ka(self) -> None:
        """Reads KEEPALIVE message using async I/O"""
        assert self.proto is not None
        assert self.recv_timer is not None
        # RFC 4271 8.2.2, OpenConfirm: the hold timer expiring sends Hold Timer Expired.
        # A hold time of zero runs no timer, but a peer which never sends its KEEPALIVE
        # must not hold the session forever, so that one waits as long as for an OPEN.
        holdtime = int(self.proto.negotiated.holdtime)
        wait = holdtime if holdtime else getenv().bgp.openwait
        try:
            message = await asyncio.wait_for(self.proto.read_keepalive(), timeout=wait)
        except TimeoutError:
            raise Notify(4, 0, f'no KEEPALIVE received within {wait} seconds') from None
        self.recv_timer.check_ka_timer(message)

    async def _establish(self) -> None:
        """Establishes BGP connection using async I/O"""
        async with timed_async(f'peer_establish_{self.id()}', warn_threshold_ms=5000):
            # try to establish the outgoing connection
            self.fsm.change(FSM.ACTIVE)

            if getenv().bgp.passive:
                try:
                    while not self.proto:
                        # as run() waits for a neighbor with `passive true`: a sleep of
                        # nothing kept the event loop, and a whole core, busy
                        await asyncio.sleep(0.1)
                except asyncio.CancelledError:
                    if self.proto is None:
                        self.fsm.change(FSM.IDLE)
                    raise

            self.fsm.change(FSM.IDLE)

            if not self.proto:
                await self._connect()
            self.fsm.change(FSM.CONNECT)
            assert self.proto is not None  # Set by _connect() or handle_connection()
            assert self.proto.connection is not None

            # normal sending of OPEN first ...
            if self.neighbor.session.local_as:
                sent_open = await self._send_open()
                self.proto.negotiated.sent(sent_open)
                self.fsm.change(FSM.OPENSENT)

            # read the peer's open
            received_open = await self._read_open()
            self.proto.negotiated.received(received_open)

            # if we mirror the ASN, we need to read first and send second
            if not self.neighbor.session.local_as:
                sent_open = await self._send_open()
                self.proto.negotiated.sent(sent_open)
                self.fsm.change(FSM.OPENSENT)

            # RFC 8654 4: what we receive is set by our OPEN alone, so only once it went out.
            # It was copied before the OPEN of a session mirroring the AS, and stayed 4096
            self.proto.connection.msg_size = self.proto.negotiated.receive_msg_size

            self.proto.validate_open()
            self.fsm.change(FSM.OPENCONFIRM)

            self.recv_timer = ReceiveTimer(self.proto.connection.session, self.proto.negotiated.holdtime, 4, 0)
            await self._send_ka()
            await self._read_ka()
            self.fsm.change(FSM.ESTABLISHED)
            self.stats['complete'] = time.time()
            # RFC 4724 4.2: whatever this process may have been a restart of, it has now
            # peered. A session we re-establish from here is a reconnection and not a
            # restart of this speaker, so the next OPEN must not claim the Restart State
            # bit. Only reestablish(), where an operator asked for one, sets it again.
            if self._teardown is None or self._teardown_by_operator:
                self._restarted = False

        # let the caller know that we were sucesfull (async version doesn't need return value)

    # -------------------------------------------------------------------------
    # Helper methods for _main()
    # -------------------------------------------------------------------------

    async def _send_operational_messages(self) -> None:
        """Send operational messages from the neighbor's message queue."""
        assert self.proto is not None, 'Protocol must be established'
        new_operational = self.neighbor.messages.popleft() if self.neighbor.messages else None
        if new_operational is None:
            return
        # A message the session can not carry is dropped, so the queue does not grow
        if not self.sends_operational():
            log.warning(lazymsg('operational.dropped message={m}', m=new_operational.extensive()), self.id())
            return
        await self.proto.new_operational(new_operational, self.proto.negotiated)

    def sends_operational(self) -> bool:
        """Whether an OPERATIONAL message may be sent on the established session.

        draft-ietf-idr-operational-message-00 3.1: we may send one "only if it has received
        the OPERATIONAL message capability" from the peer. Our own configuration only says
        we offered the capability, so the negotiation decides, as for ROUTE-REFRESH.
        """
        if self.proto is None or self.fsm != FSM.ESTABLISHED:
            return False
        return self.proto.negotiated.operational

    def refreshable_families(self) -> list[FamilyTuple]:
        """The families a ROUTE-REFRESH may be sent for on the established session.

        RFC 2918 4: we may send one "only if it has received the Route Refresh Capability
        from its peer", for a family the peer advertised. Our own configuration only says
        we offered the capability, so the negotiation decides.
        """
        if self.proto is None or self.fsm != FSM.ESTABLISHED:
            return []
        if self.proto.negotiated.refresh == REFRESH.ABSENT:
            return []
        return list(self.proto.negotiated.families)

    def eor_families(self) -> list[FamilyTuple]:
        """The families an End-of-RIB may be sent for on the established session: the negotiated ones."""
        if self.proto is None or self.fsm != FSM.ESTABLISHED:
            return []
        return list(self.proto.negotiated.families)

    async def _send_refresh_messages(self) -> None:
        """Send route refresh messages from the neighbor's refresh queue."""
        assert self.proto is not None, 'Protocol must be established'
        new_refresh = self.neighbor.refresh.popleft() if self.neighbor.refresh else None
        if new_refresh is None:
            return
        # A refresh the session can not carry is dropped, so the queue does not grow
        if (new_refresh.afi, new_refresh.safi) not in self.refreshable_families():
            log.warning(lazymsg('refresh.dropped message={m}', m=str(new_refresh)), self.id())
            return
        await self.proto.new_refresh(new_refresh)

    async def _send_route_updates(
        self,
        new_routes: UpdateSender | None,
        include_withdraw: bool,
        routes_per_iteration: int,
    ) -> tuple[UpdateSender | None, bool]:
        """Send route updates from the outgoing RIB.

        Returns:
            Tuple of (updated new_routes generator, updated include_withdraw flag)
        """
        assert self.proto is not None, 'Protocol must be established'
        if not new_routes and not self._holding_for_commands():
            if self.neighbor.rib.outgoing.pending():
                log.debug(lazymsg('peer.update.generator.creating'), self.id())
                new_routes = self.proto.new_update_generator(include_withdraw)
            elif self.neighbor.rib.outgoing.flush_awaited():
                self.neighbor.rib.outgoing.fire_flush_callbacks()

        if new_routes:
            for _ in range(routes_per_iteration):
                if not await new_routes.step():
                    log.debug(lazymsg('peer.update.generator.exhausted'), self.id())
                    new_routes = None
                    include_withdraw = True
                    self.neighbor.rib.outgoing.fire_flush_callbacks()
                    break
                # Yield control to allow async API readers to process commands
                await asyncio.sleep(0)
                # the peer is not reading fast enough: the rest once it has read this
                if self.proto.unsent():
                    break

        return (new_routes, include_withdraw)

    async def _send_eor_messages(
        self,
        send_eor: bool,
        new_routes: UpdateSender | None,
    ) -> bool:
        """Send End-of-RIB markers.

        Returns:
            Updated send_eor flag
        """
        assert self.proto is not None, 'Protocol must be established'
        # an End-of-RIB says the routes before it are all there, which they are not yet
        if self._holding_for_commands():
            return send_eor

        if not new_routes and send_eor:
            send_eor = False
            await self.proto.new_eors()
            self._end_of_rib_sent.update(self.proto.negotiated.families)
            log.debug(lazymsg('eor.sent.all'), self.id())

        # Manual EOR from API commands, behind the routes announced before it as in 5.x
        elif not new_routes and self.neighbor.eor:
            new_eor = self.neighbor.eor.popleft()
            family = (new_eor.afi, new_eor.safi)
            # RFC 4724 2: the marker is an UPDATE of the family, which RFC 4760 8 has us send
            # only for a family the peer advertised. The API checked the session the command
            # arrived on; this may be a later one, so the queue is checked again here.
            if family not in self.eor_families():
                log.warning(
                    lazymsg('eor.dropped family={a}/{s} reason=not-negotiated', a=family[0], s=family[1]), self.id()
                )
                return send_eor
            await self.proto.new_eors(new_eor.afi, new_eor.safi)
            self._end_of_rib_sent.add(family)

        return send_eor

    async def _send_pending(
        self,
        new_routes: UpdateSender | None,
        include_withdraw: bool,
        send_eor: bool,
        routes_per_iteration: int,
    ) -> tuple[UpdateSender | None, bool, bool]:
        """Send what waits to be sent, starting nothing while the peer has yet to read the last of it.

        Returns:
            Tuple of (updated new_routes, updated include_withdraw flag, updated send_eor flag)
        """
        assert self.proto is not None, 'Protocol must be established'
        if not self.proto.unsent():
            await self._send_operational_messages()
        if not self.proto.unsent():
            await self._send_refresh_messages()
        if not self.proto.unsent():
            new_routes, include_withdraw = await self._send_route_updates(
                new_routes, include_withdraw, routes_per_iteration
            )
        if not self.proto.unsent():
            send_eor = await self._send_eor_messages(send_eor, new_routes)
        return new_routes, include_withdraw, send_eor

    def _holding_for_commands(self) -> bool:
        """Whether to leave the RIB alone while the reactor applies API commands.

        The commands a helper wrote together are applied in one pass, but their
        coroutines yield to the loop: a batch started then would carry the first of
        them without the rest. A command waiting for this very flush (sync) is not
        kept waiting, or it and the peer would each wait for the other.
        """
        if not self.reactor.asynchronous.applying_commands:
            return False
        return not self.neighbor.rib.outgoing.flush_awaited()

    def _teardown_asked(self) -> bool:
        """Read teardown state afresh after another task may have changed it.

        Testing the attribute directly in a loop narrows it to None across awaits.
        The compiled build enforces that stale narrowing when another task sets a Notify.
        """
        return self._teardown is not None

    def _has_pending_work(
        self,
        new_routes: UpdateSender | None,
        message: Message | None,
    ) -> bool:
        """Check if there's pending work that requires immediate attention."""
        return bool(new_routes or message is not None or self.neighbor.messages or self.neighbor.eor)

    def _session_context(self, routes_per_iteration: int) -> PeerContext:
        """The context the inbound message handlers share for this session."""
        assert self.proto is not None
        refresh_enhanced = self.proto.negotiated.refresh == REFRESH.ENHANCED

        from exabgp.reactor.peer.context import PeerContext

        return PeerContext(
            proto=self.proto,
            neighbor=self.neighbor,
            negotiated=self.proto.negotiated,
            refresh_enhanced=refresh_enhanced,
            routes_per_iteration=routes_per_iteration,
            peer_id=self.id(),
            stats=self.stats,
        )

    def _announce_session_up(self) -> None:
        """Log the session up, count it, and tell the API processes."""
        assert self.proto is not None
        assert self.proto.connection is not None
        log.info(
            lazymsg('peer.connected peer={p} connection={c}', p=self.id(), c=self.proto.connection.name()),
            'reactor',
        )
        self.stats['up'] += 1
        self._announce_up_to_the_api()

    def _reannounce_asm(self) -> None:
        """Re-announce ASM messages on restart, for the families this neighbor has.

        Only to a peer which advertised the OPERATIONAL capability on this session
        (draft-ietf-idr-operational-message-00 3.1): what is kept is replayed on the next
        session which negotiates it.
        """
        if not self.sends_operational():
            return
        for family in self.neighbor.asm:
            if family in self.neighbor.families():
                self.neighbor.messages.appendleft(self.neighbor.asm[family])

    def _restore_outgoing_rib(self) -> None:
        """Initialize the outgoing RIB with the routes of the previous configuration."""
        previous = self.neighbor.previous.routes if self.neighbor.previous else []
        current = self.neighbor.routes
        self.neighbor.rib.outgoing.replace_restart(previous, current)
        self.neighbor.previous = None

    def _apply_reload(self) -> None:
        """Move the outgoing RIB to the routes of a configuration reloaded while established."""
        if self._neighbor:
            pending = self._neighbor
            self.neighbor = pending
            self._rebind_proto()
            previous = self._take_reload_previous(pending)
            self.neighbor.rib.outgoing.replace_reload(previous, pending.routes)
            self._neighbor = None

    def _read_wait(self, new_routes: UpdateSender | None) -> float:
        """How long to wait for a message: not at all with routes ready to be sent.

        Waiting between two batches kept a quiet peer to some 250 messages a second. There
        is nothing to hurry for while the peer has yet to read what it was last sent.

        A route queued since the RIB was last looked at counts as ready. The reactor ends
        the wait of a peer which is reading, and this one was not: the route waited all of
        it, and one withdrawn meanwhile was never sent. While commands are applied the RIB
        is left alone, and the reactor ends the wait once they are.
        """
        assert self.proto is not None
        if self.proto.unsent():
            return MESSAGE_READ_SECONDS
        if new_routes or (self.neighbor.rib.outgoing.pending() and not self._holding_for_commands()):
            return 0.0
        return MESSAGE_READ_SECONDS

    async def _keep_to_rate_limit(self) -> None:
        """Wait for the next turn the `rate-limit` of the neighbor allows, or for a teardown."""
        while not self._teardown_asked():
            wait = self._rate.wait(self.neighbor.rate_limit)
            if wait <= 0:
                return
            await asyncio.sleep(min(wait, MESSAGE_READ_SECONDS))

    async def _read_message_or_none(self, wait: float = MESSAGE_READ_SECONDS) -> Message | None:
        """Read the next message, or None when none arrived in time or API commands were applied.

        Waiting the whole timeout with a route just queued delayed it by as much: a helper's
        announce and its withdraw 0.1s later could meet in one flush, and the announce was
        never sent. The reactor ends the wait once its commands are applied, as the timeout
        would, so a read cut short loses no bytes (Connection._reader_async). So does the
        connection, once a peer which was not reading has taken what it was sent.
        """
        assert self.proto is not None
        assert self.proto.connection is not None
        connection = self.proto.connection
        readers = self.reactor.asynchronous.readers
        message: Message | None
        try:
            async with asyncio.timeout(wait) as deadline:
                readers.add(deadline)
                connection.when_sent = lambda: self._read_no_longer(deadline)
                try:
                    message = await self.proto.read_message()
                finally:
                    connection.when_sent = None
                    readers.discard(deadline)
        except TimeoutError:
            message = None
            await asyncio.sleep(0)
        return message

    @staticmethod
    def _read_no_longer(deadline: asyncio.Timeout) -> None:
        """End the wait of _read_message_or_none, as if its time had passed."""
        if not deadline.expired():
            deadline.reschedule(asyncio.get_running_loop().time())

    def _log_changed_statistics(self) -> None:
        """Log every statistic which changed since the last time we asked."""
        for counter_line in self.stats.changed_statistics():
            log.info(lazymsg('statistics.changed info={counter_line}', counter_line=counter_line), 'statistics')

    async def _handle_inbound(
        self,
        ctx: PeerContext,
        message: Message,
        update_handler: UpdateHandler,
        route_refresh_handler: RouteRefreshHandler,
    ) -> None:
        """Give a received message to the handler which takes it, if any does."""
        if update_handler.can_handle(message):
            await update_handler.handle_async(ctx, message)
        elif route_refresh_handler.can_handle(message):
            await route_refresh_handler.handle_async(ctx, message)
        elif message.ID == Message.CODE.OPEN:
            # RFC 6608 4: an OPEN in Established is unexpected, and the Data field is its type.
            # It was dropped, and the peer left believing a new session had started
            raise Notify(5, 3, 'OPEN on an established session', data=bytes([Message.CODE.OPEN.value]))

    def _ends_quietly(self) -> bool:
        """Whether the teardown which ended the loop closes the session without a NOTIFICATION."""
        if self._teardown_by_operator or not self.neighbor.capability.graceful_restart:
            return False
        assert self.proto is not None
        assert self.proto.negotiated.sent_open is not None
        return self.proto.negotiated.sent_open.capabilities.announced(Capability.CODE.GRACEFUL_RESTART)

    async def _finish_last_message(self) -> None:
        """Before a session is closed without a NOTIFICATION, let the message being sent go whole."""
        assert self.proto is not None
        try:
            await self.proto.all_sent()
        except NetworkError as exc:
            log.debug(lazymsg('session.closing.unsent error={e}', e=str(exc)), self.id())

    def _raise_session_end(self) -> NoReturn:
        """Raise the teardown which ended the loop, or close quietly for a restart of ours under Graceful Restart.

        RFC 4486 4: an operator's teardown or disable is sent, Graceful Restart or not. It
        was closed quietly, and the peer kept our routes as stale for its Restart Time.
        """
        assert self.proto is not None
        assert self.proto.negotiated.sent_open is not None
        # Graceful restart handling
        log.debug(
            lazymsg('async.mainloop.ended graceful_restart={gr}', gr=bool(self.neighbor.capability.graceful_restart)),
            self.id(),
        )
        if self._ends_quietly():
            log.error(lazymsg('session.closing reason=graceful_restart'), self.id())
            self._close('graceful restarted negotiated, closing without sending any notification')
            raise NetworkError('closing')

        assert self._teardown is not None
        raise self._teardown

    async def _main(self) -> int:
        """Main BGP message processing loop using async I/O.

        Uses extracted helper methods for cleaner code structure.
        """
        assert self.proto is not None
        assert self.proto.connection is not None
        assert self.recv_timer is not None
        assert self.proto.negotiated.sent_open is not None

        if self._teardown is not None:
            raise self._teardown

        # Initialize session state, keeping what a Graceful Restart retained (RFC 4724 4.2)
        self._resume_incoming()
        self._end_of_rib_sent = set()
        send_eor = not self.neighbor.manual_eor
        routes_per_iteration = 1 if self.neighbor.rate_limit > 0 else 25

        # Create context for handlers
        ctx = self._session_context(routes_per_iteration)

        # Announce to the process BGP is up
        self._announce_session_up()
        self._reannounce_asm()
        send_ka = KA(self.proto.connection.session, self.proto)
        self._restore_outgoing_rib()

        self._delay.reset()
        log.debug(lazymsg('async.mainloop.started'), self.id())

        await self._main_loop(ctx, send_ka, routes_per_iteration, send_eor)
        if self._ends_quietly():
            await self._finish_last_message()
        self._raise_session_end()

    async def _main_loop(self, ctx: PeerContext, send_ka: KA, routes_per_iteration: int, send_eor: bool) -> None:
        """Read, handle and send until a teardown is asked for, or an exception ends the session."""
        assert self.proto is not None
        assert self.recv_timer is not None
        include_withdraw = False
        new_routes: UpdateSender | None = None

        from exabgp.reactor.peer.handlers import RouteRefreshHandler, UpdateHandler

        update_handler = UpdateHandler()
        route_refresh_handler = RouteRefreshHandler(self.resend)

        # Timing instrumentation for peer message loop
        peer_loop_timer = LoopTimer(f'peer_main_{self.id()}', warn_threshold_ms=50)

        try:
            while not self._teardown_asked():
                await self._keep_to_rate_limit()
                peer_loop_timer.start()

                # Handle configuration reload
                self._apply_reload()
                ctx.neighbor = self.neighbor

                # Read message with timeout
                message = await self._read_message_or_none(self._read_wait(new_routes))

                # Keepalive handling
                self.recv_timer.check_ka(message)
                if not self.proto.unsent():
                    await send_ka.send_if_needed()

                # Log statistics changes
                self._log_changed_statistics()

                # Process inbound messages using handlers
                if message is not None:
                    ctx.neighbor = self.neighbor
                    await self._handle_inbound(ctx, message, update_handler, route_refresh_handler)

                # Send outbound messages using async helpers
                new_routes, include_withdraw, send_eor = await self._send_pending(
                    new_routes, include_withdraw, send_eor, routes_per_iteration
                )

                # Yield control based on pending work
                if self._has_pending_work(new_routes, message):
                    await asyncio.sleep(0)
                else:
                    await asyncio.sleep(0.001)
                    if self._teardown_asked():
                        log.debug(lazymsg('async.mainloop.exiting teardown={td}', td=str(self._teardown)), self.id())
                        break

                # Log timing for this iteration
                peer_loop_timer.stop()
                peer_loop_timer.log_if_slow()

        except NetworkError as network:
            # Separate names keep compiled handlers from sharing incompatible exception types.
            log.debug(lazymsg('async.network.error error={exc}', exc=network), self.id())
            raise
        except Exception as exc:
            log.error(lazyexc('async.mainloop.exception error={exc}', exc), self.id())
            raise

    def _unhandled(self, exc: Exception) -> None:
        """A failure of the peer loop no handler names: logged, and the session reset."""
        log.error(lazymsg('peer.exception.unhandled error={msg}', msg=format_exception(exc)), 'reactor')
        self._reset()

    async def _run(self) -> None:
        """Main peer loop using async/await"""
        # what no handler below names is not filtered either: logged, and the peer reset
        with isolated(self._unhandled):
            try:
                await self._establish()
                await self._main()

            # CONNECTION FAILURE
            except NetworkError as network:
                # Check if maximum connection attempts reached
                if not self.can_reconnect():
                    log.debug(
                        lazymsg('peer.connection.max_attempts_reached'),
                        self.id(),
                    )
                    self.stop()

                self._reset('closing connection', network)
                return

            # NOTIFY THE PEER OF AN ERROR
            except Notify as notify:
                # RFC 5492 3: a peering refused for want of a capability "SHOULD NOT be
                # re-established automatically", the peer would only be refused again
                if (notify.code, notify.subcode) == Notify.UNSUPPORTED_CAPABILITY:
                    self.stop()
                if self.proto:
                    try:
                        await self.proto.new_notification(notify)
                    except (NetworkError, ProcessError):
                        log.error(lazymsg('notification.send.failed'), self.id())
                    self._reset(f'notification sent ({notify.code},{notify.subcode})', notify)
                else:
                    self._reset()

                if not self.can_reconnect():
                    log.debug(
                        lazymsg('peer.connection.max_attempts_reached'),
                        self.id(),
                    )
                    self.stop()

                return

            # THE PEER NOTIFIED US OF AN ERROR
            except NotificationReceived as notification:
                if (notification.code, notification.subcode) == UNSUPPORTED_OPTIONAL_PARAMETER:
                    self.capabilities_refused = True
                    log.warning(lazymsg('open.capabilities.refused action=retry-without-capabilities'), self.id())
                # Check if maximum connection attempts reached
                if not self.can_reconnect():
                    log.debug(
                        lazymsg('peer.connection.max_attempts_reached'),
                        self.id(),
                    )
                    self.stop()

                self._reset(
                    f'notification received ({notification.code},{notification.subcode})',
                    notification,
                )
                return

            # PROBLEM WRITING TO OUR FORKED PROCESSES
            except ProcessError as process:
                self._reset('process problem', process)
                return

            # ....
            except Interrupted as interruption:
                self._reset(f'connection received before we could fully establish one ({interruption})')
                return

    def _will_restart(self) -> bool:
        """Read _restart afresh after an await (mypyc narrows attributes across awaits)."""
        return self._restart

    async def run(self) -> None:
        """Entry point for peer - runs the peer FSM using async/await"""
        if self.reactor.processes.broken(self.neighbor):
            # Process respawning handled by Processes._handle_problem().
            # This branch handles cases where respawning failed or was disabled.
            log.error(lazymsg('process.lost action=stopping'), 'processes')
            if self.reactor.processes.terminate_on_error:
                self.reactor.shutdown()
            else:
                self.stop()
            return

        # Wait for restart conditions
        while True:
            if self.fsm in [FSM.OPENCONFIRM, FSM.ESTABLISHED]:
                log.debug(lazymsg('peer.stopping reason=other_connection_established'), self.id())
                await asyncio.sleep(0.1)  # Wait a bit before checking again
                continue

            # a disabled peer waits here, with no session.  A stop() still ends the loop, and
            # a connection accepted just before the disable runs on, to be sent its Cease
            if self._disable is not None and self._restart and self.proto is None:
                self._park()
                await asyncio.sleep(0.1)
                continue

            if self.neighbor.session.passive and self._restart and self.proto is None:
                await asyncio.sleep(0.1)
                continue

            if self._delay.backoff():
                await asyncio.sleep(0.1)  # Backoff delay
                continue

            if self._restart:
                log.debug(lazymsg('peer.connection.initializing peer={p}', p=self.id()), 'reactor')
                await self._run_session()
                # A stopped or ephemeral peer ends this task; cancelled pre-connect or superseded
                # attempts loop around to park (when disabled/passive) or retry.
                if not self._will_restart() or (self.neighbor.ephemeral and self.proto is None):
                    break
                if self.disabled() or self.neighbor.session.passive:
                    continue
                await asyncio.sleep(0.1)  # Clean loop delay
            else:
                break

    async def _run_session(self) -> None:
        """Run one session in a task of its own, which _cancel_session can end alone."""
        self._session_task = asyncio.create_task(self._run())
        try:
            await self._session_task
        except asyncio.CancelledError:
            # this task was cancelled, not only the session: carry the cancellation on
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            log.debug(lazymsg('peer.session.cancelled'), self.id())
        finally:
            self._session_task = None

    def start_async_task(self) -> None:
        """Start the async peer task"""
        if self._async_task is None or self._async_task.done():
            self._async_task = asyncio.create_task(self.run())

    def stop_async_task(self) -> None:
        """Stop the async peer task (for async mode)"""
        if self._async_task and not self._async_task.done():
            self._async_task.cancel()

    def cli_data(self) -> dict[str, Any]:
        peer: defaultdict[str, Any] = defaultdict(lambda: None)

        have_peer = self.proto is not None
        have_open = self.proto and self.proto.negotiated.received_open

        if have_peer:
            assert self.proto is not None  # Guarded by have_peer
            peer.update(
                {
                    'multi-session': self.proto.negotiated.multisession,
                    'operational': self.proto.negotiated.operational,
                },
            )

        if have_open:
            assert self.proto is not None  # Guarded by have_open
            assert self.proto.negotiated.received_open is not None
            assert self.proto.negotiated.sent_open is not None
            capa = self.proto.negotiated.received_open.capabilities
            peer.update(
                {
                    'router-id': self.proto.negotiated.sent_open.router_id,
                    'peer-id': self.proto.negotiated.received_open.router_id,
                    'hold-time': self.proto.negotiated.received_open.hold_time,
                    'asn4': self.proto.negotiated.asn4,
                    'route-refresh': capa.announced(Capability.CODE.ROUTE_REFRESH),
                    'multi-session': capa.announced(Capability.CODE.MULTISESSION)
                    or capa.announced(Capability.CODE.MULTISESSION_CISCO),
                    'add-path': capa.announced(Capability.CODE.ADD_PATH),
                    'extended-message': capa.announced(Capability.CODE.EXTENDED_MESSAGE),
                    'graceful-restart': capa.announced(Capability.CODE.GRACEFUL_RESTART),
                },
            )

        cap = self.neighbor.capability
        capabilities: dict[str, tuple[TriState, TriState]] = {
            'asn4': (cap.asn4, TriState.from_bool(peer['asn4'])),
            'route-refresh': (cap.route_refresh, TriState.from_bool(peer['route-refresh'])),
            'multi-session': (
                cap.multi_session,
                TriState.from_bool(peer['multi-session']),
            ),
            'operational': (
                cap.operational,
                TriState.from_bool(peer['operational']),
            ),
            'add-path': (
                TriState.from_bool(bool(cap.add_path)),
                TriState.from_bool(peer['add-path']),
            ),
            'extended-message': (
                cap.extended_message,
                TriState.from_bool(peer['extended-message']),
            ),
            'graceful-restart': (
                TriState.from_bool(bool(cap.graceful_restart)),
                TriState.from_bool(peer['graceful-restart']),
            ),
        }

        families: dict[FamilyTuple, tuple[bool, TriState, TriState, TriState]] = {}
        for family in self.neighbor.families():
            common: TriState
            send_addpath: TriState
            recv_addpath: TriState
            if have_open:
                assert self.proto is not None  # Guarded by have_open
                common = TriState.from_bool(family in self.proto.negotiated.families)
                send_addpath = TriState.from_bool(self.proto.negotiated.addpath.send(*family))
                recv_addpath = TriState.from_bool(self.proto.negotiated.addpath.receive(*family))
            else:
                common = TriState.UNSET
                send_addpath = TriState.UNSET if family in self.neighbor.addpaths() else TriState.FALSE
                recv_addpath = TriState.UNSET if family in self.neighbor.addpaths() else TriState.FALSE
            families[family] = (True, common, send_addpath, recv_addpath)

        messages = {}
        total_sent = 0
        total_rcvd = 0
        for message in ('open', 'notification', 'keepalive', 'update', 'refresh'):
            sent = self.stats[f'send-{message}']
            rcvd = self.stats[f'receive-{message}']
            total_sent += sent
            total_rcvd += rcvd
            messages[message] = (sent, rcvd)
        messages['total'] = (total_sent, total_rcvd)

        prefixes = {
            'received': self.stats['receive-prefixes'],
            'withdrawn': self.stats['receive-withdraws'],
        }

        return {
            'down': int(self.stats['reset'] - self.stats['creation']),
            'duration': (int(time.time() - self.stats['complete']) if self.stats['complete'] else 0),
            'local-address': str(self.neighbor.session.local_address),
            'peer-address': str(self.neighbor.session.peer_address),
            'local-as': int(self.neighbor.session.local_as),
            'peer-as': int(self.neighbor.session.peer_as),
            'local-id': str(self.neighbor.session.router_id),
            'peer-id': None if peer['peer-id'] is None else str(peer['peer-id']),
            'local-hold': int(self.neighbor.hold_time),
            'peer-hold': None if peer['hold-time'] is None else int(peer['hold-time']),
            'state': 'DISABLED' if self._disable is not None and self.fsm == FSM.IDLE else self.fsm.name(),
            'capabilities': capabilities,
            'families': families,
            'messages': messages,
            'prefixes': prefixes,
        }
