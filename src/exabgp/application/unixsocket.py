"""socket.py

Unix socket-based CLI control process for ExaBGP.
Similar to pipe.py but uses Unix domain sockets instead of named pipes.

Created: 2025-11-19
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import signal
import socket
import stat
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import NoReturn

from exabgp.reactor.network.error import error
from exabgp.util.backlog import Backlog
from exabgp.util.isolated import isolated

kb = 1024
mb = kb * 1024

# a single API command must fit in one line, and the backlog is what we could not forward yet
MAX_COMMAND_SIZE = mb


def command_too_large(pending: bytes, limit: int = MAX_COMMAND_SIZE) -> bool:
    """Whether what has been read can never be dispatched and must stop growing.

    A command is dispatched on its newline, so bytes with no newline in them are a command
    still arriving.  If they pass the limit, no newline is coming.

    A function, so a test can hand it bytes: the check it replaced was tested by reading
    this file as text and asserting the constant's name appeared in it.
    """
    return b'\n' not in pending and len(pending) > limit


MAX_BACKLOG_SIZE = 100 * mb

# how much is read at once: a command is short, and an answer can be all the routes there are
COMMAND_READ_SIZE = kb
ANSWER_READ_SIZE = 64 * kb

# what a turned away client may have sent, read and dropped before closing it, and for how long
TURN_AWAY_DRAIN_SIZE = 64 * kb
TURN_AWAY_DRAIN_SECONDS = 0.2

# what a client may have waiting to be given to the daemon before we stop reading from it
HELD_SIZE = mb

# how long the daemon says nothing, with a client kept waiting, before we ask where it is, and
# how often we look: `exabgp cli` waits half a second for the answer to its first ping
SILENCE_SECONDS = 0.2
# how many pings in a row are answered with nothing else said before the daemon is done: it runs
# what it read in the same pass, but for a connection coming in, which can put it off by two
QUIET_ROUND_TRIPS = 3
POLL_MILLISECONDS = 1000
POLL_WAITING_MILLISECONDS = 100

# what ends an answer, and what the daemon says when it drops the commands it has not run
TERMINATORS = (b'done\n', b'error\n')
QUEUE_CLEARED = (b'asynchronous queue cleared\n', b'{"status": "asynchronous queue cleared"}\n')

SESSION_ACK_ENABLE = b'session ack enable\n'

# the commands which change whether commands are acknowledged, as API 6 and API 4 write them
ACK_ENABLE = (b'session ack enable', b'enable-ack')
ACK_DISABLE = (b'session ack disable', b'disable-ack')
ACK_SILENCE = (b'session ack silence', b'silence-ack')
RESET = (b'session reset', b'reset')

# our own ping asks for text, which tells its answer from the JSON the CLI asks for
OUR_PING = b'session ping text\n'
PING = (b'session ping', b'ping')
TEXT_PONG = b'pong '


class ResponseType(Enum):
    """Type of response from ExaBGP reactor."""

    UNICAST = 'unicast'  # Response to specific client command
    BROADCAST = 'broadcast'  # Event broadcast to all clients


@dataclass
class ClientConnection:
    """Track individual CLI client connection."""

    socket: socket.socket
    fd: int
    write_queue: deque[bytes] = field(default_factory=deque)
    connected_at: float = 0.0
    queued: int = 0  # bytes in write_queue

    def __post_init__(self) -> None:
        if self.connected_at == 0.0:
            self.connected_at = time.time()

    def queue(self, line: bytes) -> None:
        """Have a line sent, in pieces: what a socket does not take of a piece is copied to be kept."""
        for start in range(0, len(line), ANSWER_READ_SIZE):
            self.write_queue.append(line[start : start + ANSWER_READ_SIZE])
        self.queued += len(line)

    def flush(self) -> bool:
        """Send what the socket takes of what is queued, False once the client is gone."""
        while self.write_queue:
            line = self.write_queue[0]
            try:
                sent = self.socket.send(line)
            except OSError as exc:
                # a blocked socket is tried again once it has room
                return exc.errno in error.block
            self.queued -= sent
            if sent != len(line):
                # Partial send - update buffer
                self.write_queue[0] = line[sent:]
                return True
            self.write_queue.popleft()
        return True


class Resync(Enum):
    """Where we are in finding out that the daemon is done with the commands it was given."""

    NONE = 'none'  # we are not
    PONG = 'pong'  # a ping was sent, its pong is to come
    DONE = 'done'  # it came and another was sent: `done` is next, if commands are acknowledged
    LAST_DONE = 'last-done'  # the last pong came, and only its `done` is to come


class Exchange:
    """Whose commands the daemon has been given, and has not all answered.

    Nothing in an answer says which command it is for, and they do not come in the order the
    commands were given: the daemon runs some of them at once, `session ping`, and others,
    `rib show`, once it has read all there was to read. What is certain is that each command
    ends with one `done` or `error`. So the daemon is only given the commands of one client at
    a time, and what it says is for that client until it has said as many.

    That count can be wrong. The daemon stops acknowledging, unasked, when its answers are not
    read, and a command given just before `session ack disable` may lose its `done`. When it is
    silent with another client waiting, we ping it. A silence proves nothing, a command can be
    long, so nothing is assumed until it answers. A pong is said as the ping is read, before
    what was read with it is run: only once QUIET_ROUND_TRIPS more pings are answered, and
    nothing else was heard meanwhile, is all that was asked before over.
    """

    def __init__(self) -> None:
        self.owner: int | None = None
        # the ends of answers to come: those of the commands up to the first `session reset`,
        # then of those from it to the next one, as it drops commands which are then not answered
        self._ends: deque[int] = deque([0])
        self._acknowledged = True
        self._text_pings = 0  # those of the client, answered before ours
        self._resync = Resync.NONE
        self._quiet_round_trips = 0
        self._heard_since_ping = False
        self._last_activity = 0.0
        self.ping_due = False  # the caller sends OUR_PING, and clears this

    def busy(self) -> bool:
        """Whether the daemon still has something to say to the owner."""
        return self._resync is not Resync.NONE or any(self._ends)

    def may_ask(self, client: int) -> bool:
        return self._resync is Resync.NONE and (self.owner == client or not self.busy())

    def sent(self, owner: int | None, line: bytes) -> None:
        """The daemon was given this command."""
        assert owner == self.owner or not self.busy(), 'one client is answered at a time'
        assert self._resync is Resync.NONE, 'nothing is asked until we know where the daemon is'
        self.owner = owner
        self._last_activity = time.monotonic()
        if line.startswith(b'debug '):
            return  # it is logged, and not answered
        words = line.removeprefix(b'text ').split()

        def names(commands: tuple[bytes, ...]) -> bool:
            return any(words[: len(command.split())] == command.split() for command in commands)

        answered = self._acknowledged
        if names(ACK_ENABLE):
            answered = self._acknowledged = True
        elif names(ACK_DISABLE):
            # this one is answered, the next ones are not
            answered, self._acknowledged = True, False
        elif names(ACK_SILENCE):
            answered = self._acknowledged = False
        if names(PING) and b'text' in line.lower().removeprefix(b'text ').split():
            self._text_pings += 1
        if not answered:
            return
        if names(RESET):
            self._ends.append(0)
        self._ends[-1] += 1

    def left(self, client: int) -> None:
        """The client is gone: what it is still to be told is for nobody."""
        if self.owner == client:
            self.owner = None

    def kept_waiting(self) -> None:
        """A client is not given its turn: ask the daemon where it is, if it says nothing."""
        if not self.busy() or time.monotonic() - self._last_activity < SILENCE_SECONDS:
            return
        # not twice: the first pong is still to come, however long that takes. But the `done`
        # after one does not come late, so without it we have to start again.
        if self._resync in (Resync.NONE, Resync.LAST_DONE):
            self._ping()
            # what was asked before it may only be run after it is answered
            self._heard_since_ping = True

    def _ping(self) -> None:
        self._resync = Resync.PONG
        self._heard_since_ping = False
        self.ping_due = True

    def _over(self) -> None:
        """Nothing asked before now is still to be answered."""
        self._resync = Resync.NONE
        self._ends = deque([0])
        self._text_pings = 0

    def heard(self, line: bytes) -> bool:
        """Take account of a line the daemon said, True if it answers us and not a client."""
        self._last_activity = time.monotonic()
        if self._resync in (Resync.DONE, Resync.LAST_DONE):
            # the pong and its `done` are said together, so this tells if there is one
            self._acknowledged = line in TERMINATORS
            if self._resync is Resync.DONE:
                self._resync = Resync.PONG
            else:
                self._over()
            if self._acknowledged:
                return True
        if line.startswith(TEXT_PONG):
            if self._text_pings:
                self._text_pings -= 1
            elif self._resync is Resync.PONG:
                self._ponged()
                return True
        self._heard_since_ping = True
        self._count(line)
        return False

    def _ponged(self) -> None:
        """Our ping was answered: once more, unless enough of them were with nothing else said."""
        self._quiet_round_trips = 0 if self._heard_since_ping else self._quiet_round_trips + 1
        if self._quiet_round_trips < QUIET_ROUND_TRIPS:
            self._ping()
            self._resync = Resync.DONE
        elif self._acknowledged:
            self._resync = Resync.LAST_DONE
        else:
            self._over()

    def _count(self, line: bytes) -> None:
        if line in QUEUE_CLEARED and len(self._ends) > 1:
            # the commands before the reset are answered, or were dropped
            self._ends.popleft()
        elif line in TERMINATORS and self._ends[0]:
            self._ends[0] -= 1


class ResponseRouter:
    """Route responses to appropriate client(s).

    Thread-safe response routing with request ID tracking.
    - Fix 1: Request IDs allow correlating responses to specific client commands
    - Fix 2: Lock protects active_command_client from race conditions
    - the exchange says which client the daemon is answering; the active client is only
      used when it is answering none, acknowledgements being off
    """

    def __init__(self) -> None:
        self.exchange = Exchange()
        self.active_command_client: int | None = None  # fd of client executing command
        self.lock = threading.Lock()  # Fix 2: Protect active_command_client
        # Fix 1: Track pending requests by request_id -> client_fd
        self.pending_requests: dict[str, int] = {}

    def register_request(self, request_id: str, client_fd: int) -> None:
        """Register a pending request with its client fd (Fix 1)."""
        with self.lock:
            self.pending_requests[request_id] = client_fd

    def set_active_client(self, client_fd: int) -> None:
        """Set the active command client (Fix 2: thread-safe)."""
        with self.lock:
            self.active_command_client = client_fd

    def _extract_request_id(self, line: str) -> str | None:
        """Extract request_id from response if present (Fix 1).

        Supports formats:
        - Text: "pong <uuid> active=true request_id=<id>"
        - JSON: {"pong": ..., "request_id": "<id>"}
        - General: any response with request_id=<id> suffix
        """
        # Check for request_id= in text format
        if 'request_id=' in line:
            match = re.search(r'request_id=(\S+)', line)
            if match:
                return match.group(1)

        # A line which opens with a brace but does not parse is a plain text response which
        # happens to start that way. It carries no request_id, and that is what we return.
        if line.startswith('{'):
            with contextlib.suppress(json.JSONDecodeError, ValueError):
                parsed = json.loads(line)
                if isinstance(parsed, dict) and 'request_id' in parsed:
                    return str(parsed['request_id'])

        return None

    def classify_response(self, line: str) -> ResponseType:
        """Determine if response is unicast or broadcast."""
        stripped = line.strip()

        # Terminators always unicast to requesting client
        if stripped in ('done', 'error'):
            return ResponseType.UNICAST

        # Broadcast patterns (events from reactor)
        broadcast_patterns = [
            r'^neighbor \S+ state ',
            r'^neighbor \S+ up$',
            r'^neighbor \S+ down$',
            r'^neighbor \S+ connected$',
            r'^neighbor \S+ closing$',
            r'^neighbor \S+ announced ',
            r'^neighbor \S+ withdrawn ',
            r'^neighbor \S+ received ',
            r'^neighbor \S+ operational ',
        ]

        for pattern in broadcast_patterns:
            if re.match(pattern, line):
                return ResponseType.BROADCAST

        # Default: unicast (command response)
        return ResponseType.UNICAST

    def route_response(self, line: bytes, clients: dict[int, ClientConnection]) -> None:
        """Route response to appropriate client(s).

        Fix 1: First try to route by request_id if present.
        Fix 2: Use lock when accessing active_command_client.
        """
        line_str = line.decode('utf-8', errors='replace')
        response_type = self.classify_response(line_str)

        if response_type == ResponseType.BROADCAST:
            # Send to ALL clients
            for client in clients.values():
                client.queue(line)
            return

        owner, answering = self.exchange.owner, self.exchange.busy()
        if not self.exchange.heard(line):
            # Fix 1: Try to route by request_id first
            request_id = self._extract_request_id(line_str)
            target_client: int | None = None

            with self.lock:
                if request_id and request_id in self.pending_requests:
                    target_client = self.pending_requests[request_id]
                elif answering:
                    # nobody, when the client has left
                    target_client = owner
                elif self.active_command_client:
                    target_client = self.active_command_client

                # Route to target client
                if target_client and target_client in clients:
                    clients[target_client].queue(line)

                    # Clear tracking after done/error
                    stripped = line_str.strip()
                    if stripped in ('done', 'error'):
                        # Clear request_id tracking
                        if request_id and request_id in self.pending_requests:
                            del self.pending_requests[request_id]
                        # Clear active client
                        if self.active_command_client == target_client:
                            self.active_command_client = None


def unix_socket(root: str, socketname: str = 'exabgp') -> list[str]:
    """Discover Unix socket path for CLI communication.

    Searches standard locations for socket file.
    Returns [location] if found, or list of search locations if not found.
    """
    locations = [
        '/run/exabgp/',
        f'/run/{os.getuid()}/',
        '/run/',
        '/var/run/exabgp/',
        f'/var/run/{os.getuid()}/',
        '/var/run/',
        root + '/run/exabgp/',
        root + f'/run/{os.getuid()}/',
        root + '/run/',
        root + '/var/run/exabgp/',
        root + f'/var/run/{os.getuid()}/',
        root + '/var/run/',
    ]

    # Check for explicit path override
    explicit_path = os.environ.get('exabgp_api_socketpath', '')
    if explicit_path and os.path.exists(explicit_path):
        try:
            if stat.S_ISSOCK(os.stat(explicit_path).st_mode):
                os.environ['exabgp_cli_socket'] = os.path.dirname(explicit_path) + '/'
                return [os.path.dirname(explicit_path) + '/']
        except OSError as exc:
            # The operator named this socket, and what follows ignores it and searches the
            # standard locations, where it can find another daemon's socket and connect to
            # it as if nothing had happened.
            sys.stderr.write(f'warning: cannot use exabgp_api_socketpath {explicit_path}: {exc}\n')
            sys.stderr.flush()

    for location in locations:
        socket_path = location + socketname + '.sock'
        try:
            if stat.S_ISSOCK(os.stat(socket_path).st_mode):
                os.environ['exabgp_cli_socket'] = location
                return [location]
        except OSError:
            continue

    return locations


def socket_file(location: str, socketname: str = 'exabgp') -> str:
    """The socket to connect to in the location unix_socket() found.

    The one exabgp_api_socketpath names can have any name, and is what the daemon bound.
    """
    explicit_path = os.environ.get('exabgp_api_socketpath', '')
    if explicit_path and location == os.path.dirname(explicit_path) + '/':
        with contextlib.suppress(OSError):
            if stat.S_ISSOCK(os.stat(explicit_path).st_mode):
                return explicit_path
    return f'{location}{socketname}.sock'


def env(app: str, section: str, name: str, default: str) -> str:
    """Get environment variable with fallback."""
    r = os.environ.get(f'{app}.{section}.{name}', None)
    if r is None:
        r = os.environ.get(f'{app}_{section}_{name}', None)
    if r is None:
        return default
    return r


class Control:
    """Unix socket server for CLI control.

    Creates a Unix domain socket server that forwards messages between:
    - Unix socket (CLI commands) <-> stdout (to ExaBGP)
    - stdin (from ExaBGP) <-> Unix socket (responses to CLI)
    """

    terminating = False

    def __init__(self, location: str) -> None:
        # Check for explicit socket path override
        explicit_path = os.environ.get('exabgp_api_socketpath', '')
        if explicit_path:
            self.socket_path = explicit_path
        else:
            socketname = env('exabgp', 'api', 'socketname', 'exabgp')
            self.socket_path = location + socketname + '.sock'

        self.server_socket: socket.socket | None = None

        # Multi-client support configuration
        multi_client_str = env('exabgp', 'api', 'multi_client', 'false').lower()
        self.multi_client_mode = multi_client_str in ('true', '1', 'yes')
        self.max_clients = int(env('exabgp', 'api', 'max_clients', '10'))

        # Multi-client tracking
        self.clients: dict[int, ClientConnection] = {}  # fd -> ClientConnection
        self.response_router = ResponseRouter()

        # Legacy single-client tracking (for backward compatibility)
        self.client_socket: socket.socket | None = None
        self.client_fd: int | None = None
        # the commands of a client which left before they could be given to the daemon are kept
        # as those of a client numbered below zero, which no descriptor is
        self._departed = 0
        # what the client has yet to be sent goes with it, and is never the next one's
        self._client: ClientConnection | None = None

        # The daemon's end: its commands go out on stdout, its answers come in on stdin
        self._stdin = 0
        self._stdout = 1

        # What loop() reads from each descriptor, where it forwards it, and what it holds
        self._read: dict[int, Callable[[int], bytes]] = {}
        self._write: dict[int, Callable[[bytes], int]] = {}
        self._backlog: dict[int, Backlog] = {}
        self._store: dict[int, bytes] = {}

    def init(self) -> bool:
        """Initialize socket server, saying what goes wrong on stderr: stdout is the daemon's to read."""
        # Remove stale socket file if it exists
        try:
            if os.path.exists(self.socket_path):
                # Check if it's actually a socket
                if stat.S_ISSOCK(os.stat(self.socket_path).st_mode):
                    # Try to connect to see if it's still active
                    test_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    try:
                        test_sock.connect(self.socket_path)
                        test_sock.close()
                        sys.stderr.write(
                            f'error: socket already exists and is active ({os.path.abspath(self.socket_path)})\n'
                        )
                        sys.stderr.flush()
                        return False
                    except OSError:
                        # Socket exists but nothing is listening - it's stale, remove it
                        os.unlink(self.socket_path)
                else:
                    sys.stderr.write(
                        f'error: a file exists which is not a socket ({os.path.abspath(self.socket_path)})\n'
                    )
                    sys.stderr.flush()
                    return False
        except OSError as exc:
            sys.stderr.write(f'error: could not check socket file {os.path.abspath(self.socket_path)}: {exc}\n')
            sys.stderr.flush()
            return False

        # Create directory if it doesn't exist
        socket_dir = os.path.dirname(self.socket_path)
        if socket_dir and not os.path.exists(socket_dir):
            try:
                os.makedirs(socket_dir, mode=0o700, exist_ok=True)
                # mode= is filtered by the umask: exabgp's default of 0o137 left 0o600, a
                # directory nobody can enter, and binding the socket inside it then failed
                os.chmod(socket_dir, 0o700)
                sys.stderr.write(f'created socket directory: {socket_dir}\n')
                sys.stderr.flush()
            except OSError as exc:
                sys.stderr.write(f'error: could not create socket directory {socket_dir}: {exc}\n')
                sys.stderr.flush()
                return False

        # Create Unix domain socket
        try:
            self.server_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.server_socket.bind(self.socket_path)
            # Use higher backlog for multi-client mode
            backlog = self.max_clients if self.multi_client_mode else 1
            self.server_socket.listen(backlog)
            self.server_socket.setblocking(False)
        except OSError as exc:
            sys.stderr.write(f'error: could not create socket {os.path.abspath(self.socket_path)}: {exc}\n')
            sys.stderr.flush()
            return False

        signal.signal(signal.SIGINT, self.terminate)
        signal.signal(signal.SIGTERM, self.terminate)
        return True

    def _disconnect_client(self, fd: int) -> None:
        """Disconnect a specific client (multi-client mode).

        The daemon is not told: it keeps no list of clients, and the 'done' answering a
        'bye' would be routed to whichever client asked last, as the end of its command.
        """
        if fd not in self.clients:
            return

        client = self.clients[fd]

        # A close which fails is a socket the client has already torn down, which is the state
        # closing it was meant to reach.
        with contextlib.suppress(OSError):
            client.socket.close()

        # Remove from tracking
        del self.clients[fd]

        # Fix 2: Clear active command client if it was this client (thread-safe)
        with self.response_router.lock:
            if self.response_router.active_command_client == fd:
                self.response_router.active_command_client = None
            # Also clear any pending requests for this client
            stale_requests = [rid for rid, cfd in self.response_router.pending_requests.items() if cfd == fd]
            for rid in stale_requests:
                del self.response_router.pending_requests[rid]

    def cleanup_client(self) -> None:
        """Clean up client connection only (keep server listening).

        Note: Only closes the socket, not clearing client_fd.
        The main loop will detect this state and clean up data structures.
        """
        if self.client_socket:
            # A close which fails is a socket the client has already torn down, which is the
            # state closing it was meant to reach.
            with contextlib.suppress(OSError):
                self.client_socket.close()
            self.client_socket = None
            # Do NOT clear client_fd here - main loop needs it to clean up dicts

    def cleanup(self) -> None:
        """Clean up all resources (server shutdown)."""
        # Disconnect all clients
        for fd in list(self.clients.keys()):
            self._disconnect_client(fd)

        # Legacy cleanup
        self.cleanup_client()
        self.client_fd = None  # Full cleanup includes clearing fd

        if self.server_socket:
            # We are shutting down, so a listening socket which refuses to close is already in
            # the state we want it in.
            with contextlib.suppress(OSError):
                self.server_socket.close()
            self.server_socket = None

        # Remove socket file
        try:
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
        except OSError as exc:
            # The socket file outlives us, and the next start has to connect to it to prove it
            # is stale before it can bind its own.
            sys.stderr.write(f'cannot remove the socket file {os.path.abspath(self.socket_path)}: {exc}\n')
            sys.stderr.flush()

    def terminate(self, signum: int | None = None, frame: object = None) -> None:
        """Signal handler for clean shutdown."""
        if self.terminating:
            sys.exit(1)
        self.terminating = True
        self.cleanup()
        sys.exit(0)

    @staticmethod
    def _turn_away(new_socket: socket.socket, message: bytes) -> None:
        """Tell a client we cannot serve why, then close it."""
        try:
            new_socket.setblocking(True)
            new_socket.sendall(message)
            # A client which has already hung up cannot be half closed, and the close below
            # is all we wanted from it.
            with contextlib.suppress(OSError):
                new_socket.shutdown(socket.SHUT_WR)
            Control._drain(new_socket)
            new_socket.close()
        except OSError:
            # The rejection could not be delivered, so dropping the connection has to say it
            # instead.
            with contextlib.suppress(OSError):
                new_socket.close()

    @staticmethod
    def _drain(new_socket: socket.socket) -> None:
        """Read and drop what the client sent, until it hangs up, briefly.

        On Linux, closing a unix socket with unread data in it resets the connection: the
        client, reading the refusal, got ECONNRESET instead of the end of the stream.
        """
        deadline = time.monotonic() + TURN_AWAY_DRAIN_SECONDS
        drained = 0
        with contextlib.suppress(OSError, ValueError):
            while drained < TURN_AWAY_DRAIN_SIZE:
                # ValueError: settimeout refuses the negative time left once the deadline passed
                new_socket.settimeout(deadline - time.monotonic())
                data = new_socket.recv(TURN_AWAY_DRAIN_SIZE)
                if not data:
                    return
                drained += len(data)

    def read_on(self, reading: list[int | None]) -> list[int]:
        """Poll file descriptors for readable data."""
        sleep_time = POLL_WAITING_MILLISECONDS if self._waiting() else POLL_MILLISECONDS

        # a client which has answers waiting is also looked at for room to take more of them
        waiting = self._clients_behind()
        poller = select.poll()
        for io in reading:
            if io is not None:
                wanted = select.POLLOUT if io in waiting else 0
                # a client whose commands wait for their turn is not read past a point: it is
                # the one which waits then, in its own write
                if io not in self._store or self._held(io) < HELD_SIZE:
                    wanted |= select.POLLIN | select.POLLPRI
                poller.register(io, wanted | select.POLLHUP | select.POLLNVAL | select.POLLERR)

        # compiled, a signal taken since the last call is only recorded, and nothing here would
        # run its handler: this does, and changes no mask
        signal.pthread_sigmask(signal.SIG_BLOCK, ())

        ready = []
        for io, event in poller.poll(sleep_time):
            if event & select.POLLIN or event & select.POLLPRI:
                ready.append(io)
            elif event & select.POLLHUP or event & select.POLLERR or event & select.POLLNVAL:
                # Connection closed or error
                if io in self._store and io != self._stdin:
                    # Client disconnected - what it sent before it left is still to be read,
                    # and the end of it is what has the main loop clean up
                    ready.append(io)
                else:
                    # stdin/server socket issue
                    self._daemon_gone()
        return ready

    def _clients_behind(self) -> set[int]:
        """The clients which have been sent only part of what is for them."""
        return {fd for fd, client in self._connected().items() if client.write_queue}

    def _connected(self) -> dict[int, ClientConnection]:
        """The clients there are, in either mode."""
        if self.multi_client_mode:
            return self.clients
        return {self._client.fd: self._client} if self._client else {}

    def _grow(self, source: int, chunk: bytes) -> None:
        """store only grows here, so the cap is only checked here.

        It used to be checked in the first branch of _consume() alone, and the three
        drains below appended to store without it.

        It is a cap on a command. What the daemon answers on stdin is one line however many
        peers or routes it is about, and only has to fit in the memory allowed for a backlog.
        """
        self._store[source] += chunk
        if source == self._stdin:
            self._check_memory(source)
            return
        if command_too_large(self._store[source]):
            sys.stderr.write(f'received a command larger than {MAX_COMMAND_SIZE:d} bytes - exiting\n')
            sys.stderr.flush()
            sys.exit(1)

    def _client_left(self, fd: int) -> None:
        """Drop the buffers of a client which has gone, but for the commands it was waiting to give."""
        self.response_router.exchange.left(fd)
        self._read.pop(fd, None)
        self._write.pop(fd, None)
        backlog = self._backlog.pop(fd)
        held = self._store.pop(fd) + b''.join(backlog.popleft() for _ in range(len(backlog)))
        commands = held[: held.rfind(b'\n') + 1]
        if not commands:
            return
        self._departed -= 1
        self._write[self._departed] = self._client_writer(self._departed)
        self._backlog[self._departed] = Backlog()
        self._store[self._departed] = commands
        if sum(len(self._store[source]) for source in self._store if source < 0) > MAX_BACKLOG_SIZE:
            self._too_much_memory()

    def _held(self, source: int) -> int:
        """How much a client has waiting for its turn: nothing, while it has no whole command."""
        store = self._store[source]
        return len(store) + self._backlog[source].nbytes if b'\n' in store else 0

    def _check_memory(self, source: int) -> None:
        """Memory limit check, on the bytes queued and not on the number of sources."""
        if self._backlog[source].nbytes + len(self._store[source]) > MAX_BACKLOG_SIZE:
            self._too_much_memory()

    @staticmethod
    def _too_much_memory() -> NoReturn:
        sys.stderr.write('using too much memory - exiting\n')
        sys.stderr.flush()
        sys.exit(1)

    def _consume(self, source: int) -> None:
        size = ANSWER_READ_SIZE if source == self._stdin else COMMAND_READ_SIZE
        if not self._backlog[source] and b'\n' not in self._store[source]:
            self._grow(source, self._read[source](size))
        else:
            self._backlog[source].append(self._read[source](size))
            self._check_memory(source)

    def _enable_ack(self) -> None:
        """Enable ACK for this CLI control process (v6 API format)."""
        try:
            os.write(self._stdout, SESSION_ACK_ENABLE)
            # Read and discard the 'done' response
            poller = select.poll()
            poller.register(self._stdin, select.POLLIN)
            if not poller.poll(1000):
                # it is still to come, and is not the answer to what the first client asks
                self.response_router.exchange.sent(None, SESSION_ACK_ENABLE)
            else:
                response = b''
                while b'\n' not in response:
                    chunk = os.read(self._stdin, 1024)
                    if not chunk:
                        break
                    response += chunk
        except OSError as exc:
            # Without the acknowledgement the reactor stops sending 'done', and every CLI
            # client on this socket waits out its timeout on every command it sends.
            sys.stderr.write(f'cannot enable API acknowledgements: {exc}\n')
            sys.stderr.flush()

    def _daemon_gone(self) -> NoReturn:
        """Nobody is left to forward to: end, and leave no socket for a client to find."""
        self.cleanup()
        sys.exit(1)

    def _std_reader(self, number: int) -> bytes:
        try:
            data = os.read(self._stdin, number)
            if not data:
                # the end of the stream: it would be read, for nothing, for ever
                self._daemon_gone()
            return data
        except OSError as exc:
            if exc.errno in error.block:
                return b''
            sys.exit(1)

    def _socket_reader(self, number: int) -> bytes:
        if not self.client_socket:
            return b''
        try:
            data = self.client_socket.recv(number)
            if not data:
                # Empty read means client closed connection (EOF)
                self.cleanup_client()
            return data
        except OSError as exc:
            if exc.errno in error.block:
                return b''
            # Client disconnected with error
            self.cleanup_client()
            return b''

    def _client_reader(self, client_fd: int) -> Callable[[int], bytes]:
        """What reads one client's commands in multi client mode."""

        def reader(number: int) -> bytes:
            if client_fd not in self.clients:
                return b''
            try:
                data = self.clients[client_fd].socket.recv(number)
                if not data:
                    # EOF - client closed
                    self._disconnect_client(client_fd)
                return data
            except OSError as exc:
                if exc.errno in error.block:
                    return b''
                self._disconnect_client(client_fd)
                return b''

        return reader

    def _client_writer(self, client_fd: int) -> Callable[[bytes], int]:
        """What forwards a client's commands to the daemon, and marks it as the one to answer."""

        def writer(line: bytes) -> int:
            # Fix 2: Use thread-safe setter for active client
            self.response_router.set_active_client(client_fd)
            try:
                sent = os.write(self._stdout, line)
            except OSError as exc:
                if exc.errno in error.block:
                    return 0
                sys.exit(1)
            if sent == len(line):
                self.response_router.exchange.sent(client_fd, line)
            return sent

        return writer

    def _reading_list(self) -> list[int | None] | None:
        """The descriptors to poll in this state, or None once the server socket is closed."""
        if self.multi_client_mode:
            # Multi-client mode: monitor all client FDs
            reading: list[int | None] = [self._stdin, *self.clients.keys()]
            if self.server_socket:
                reading.append(self.server_socket.fileno())
            return reading
        if self.client_fd:
            # Legacy single-client mode. The server socket stays polled so that a second
            # client is told why it cannot connect, rather than left in the accept queue.
            reading = [self._stdin, self.client_fd]
            if self.server_socket:
                reading.append(self.server_socket.fileno())
            return reading
        if self.server_socket:
            return [self._stdin, self.server_socket.fileno()]
        return None

    def _must_read_first(self) -> bool:
        """Whether a client holds a place we would refuse, and has something to say: it may be leaving.

        The poll which found the newcomer may have looked at the others before it: they are
        looked at again, as a client which left did so before the next one came.
        """
        if self.multi_client_mode:
            holding = list(self.clients) if len(self.clients) >= self.max_clients else []
        else:
            holding = [self.client_fd] if self.client_fd else []
        if not holding:
            return False
        poller = select.poll()
        for fd in holding:
            poller.register(fd, select.POLLIN)
        return bool(poller.poll(0))

    def _accept(self, server_socket: socket.socket) -> bool:
        """Take the connection waiting on the server socket, False if that failed."""
        try:
            new_socket, _ = server_socket.accept()
            if self.multi_client_mode:
                self._accept_multi(new_socket)
            else:
                self._accept_single(new_socket)
        except OSError:
            return False
        return True

    def _accept_multi(self, new_socket: socket.socket) -> None:
        if len(self.clients) >= self.max_clients:
            # Max clients reached - reject
            self._turn_away(new_socket, b'error: maximum concurrent clients reached\ndone\n')
            return

        new_socket.setblocking(False)
        new_fd = new_socket.fileno()
        self.clients[new_fd] = ClientConnection(socket=new_socket, fd=new_fd)

        # Initialize data structures for client
        self._read[new_fd] = self._client_reader(new_fd)
        self._write[new_fd] = self._client_writer(new_fd)
        self._backlog[new_fd] = Backlog()
        self._store[new_fd] = b''

    def _accept_single(self, new_socket: socket.socket) -> None:
        if self.client_socket:
            # Already have a client - reject immediately
            self._turn_away(new_socket, b'error: another CLI client is already connected\ndone\n')
            return

        self.client_socket = new_socket
        self.client_socket.setblocking(False)
        self.client_fd = self.client_socket.fileno()

        # Initialize data structures for client
        self._read[self.client_fd] = self._socket_reader
        self._write[self.client_fd] = self._client_writer(self.client_fd)
        self._backlog[self.client_fd] = Backlog()
        self._store[self.client_fd] = b''
        self._client = ClientConnection(socket=new_socket, fd=self.client_fd)

    def _read_multi(self, ready: list[int]) -> None:
        for client_fd in list(self.clients.keys()):
            if client_fd in ready:
                self._consume(client_fd)
                # Check if client disconnected
                if client_fd not in self.clients:
                    # Cleanup happened in socket reader
                    self._client_left(client_fd)

    def _read_single(self, ready: list[int]) -> None:
        """Read the client's commands."""
        if not (self.client_fd and self.client_fd in ready):
            return
        self._consume(self.client_fd)
        # Check if client disconnected (empty read)
        if not (self.client_fd and not self.client_socket):
            return

        # Cleanup happened in socket_reader, or when an answer could not be sent. The daemon is
        # not told: it keeps no list of clients, so there is nothing for it to forget.
        self._client_left(self.client_fd)
        self._client = None
        self.client_fd = None  # Clear fd after cleanup

    def _forward_lines(self, source: int, writer: Callable[[bytes], int]) -> None:
        """Hand the complete lines held for source to writer, until it takes no more."""
        while True:
            held, taken = self._store[source], 0
            sent = 1
            # bounded: each turn hands over part of what is held, or is the last
            while sent and (end := held.find(b'\n', taken) + 1):
                sent = writer(held[taken:end])
                taken += sent
            self._store[source] = held[taken:]

            # bounded: each turn takes a read off the backlog
            if not sent or not self._backlog[source]:
                return
            self._grow(source, self._backlog[source].popleft())

    def _route_daemon_output(self) -> None:
        """Queue each line from the daemon for the client(s) it is for."""
        *lines, self._store[self._stdin] = self._store[self._stdin].split(b'\n')
        for line in lines:
            if self._client:
                # the only one there is, it hears what no command explains too
                self.response_router.set_active_client(self._client.fd)
            self.response_router.route_response(line + b'\n', self._connected())

        if self._client and self._client.queued > MAX_BACKLOG_SIZE:
            self._too_much_memory()

    def _flush_client_queues(self) -> None:
        for client_fd, client in list(self._connected().items()):
            if client.flush():
                continue
            # Client disconnected
            if self.multi_client_mode:
                self._disconnect_client(client_fd)
                self._client_left(client_fd)
            else:
                self.cleanup_client()

    def _waiting(self) -> list[int]:
        """The clients with a command to give the daemon, those which waited longest first."""
        return [source for source in self._write if b'\n' in self._store[source]]

    def _forward_client_commands(self) -> None:
        """Pass the complete commands of clients to the daemon, one client at a time."""
        exchange = self.response_router.exchange
        waiting = self._waiting()
        for source in waiting:
            if not exchange.may_ask(source):
                continue
            if exchange.busy() and len(waiting) > 1:
                # its turn lasts until it is answered, as long as no other one waits
                continue
            self._forward_lines(source, self._write[source])
            # its next turn comes after that of every other client
            self._write[source] = self._write.pop(source)
            if source < 0:
                self._client_left(source)

        if self._waiting():
            exchange.kept_waiting()
        if exchange.ping_due:
            exchange.ping_due = False
            os.write(self._stdout, OUR_PING)

    def loop(self) -> None:
        """Main event loop."""
        standard_in = self._stdin = sys.stdin.fileno()
        self._stdout = sys.stdout.fileno()

        self._enable_ack()

        # Data structures for buffering
        self._read = {standard_in: self._std_reader}
        self._write = {}
        self._backlog = {standard_in: Backlog()}
        self._store = {standard_in: b''}

        while True:
            reading = self._reading_list()
            if reading is None:
                # Server socket closed during cleanup - exit gracefully
                break

            ready = self.read_on(reading)

            if not ready and not self.client_socket and not self.clients and not self._waiting():
                # Timeout, no client, nor a command one left with us - continue waiting
                continue

            # Accept new client connection, unless it has to wait for another one to be read:
            # it is still there to be accepted next time round
            if (
                self.server_socket
                and self.server_socket.fileno() in ready
                and not self._must_read_first()
                and not self._accept(self.server_socket)
            ):
                continue

            # Read from client sockets
            if self.multi_client_mode:
                self._read_multi(ready)
            else:
                self._read_single(ready)

            # Read from stdin (ExaBGP responses)
            if standard_in in ready:
                self._consume(standard_in)

            # Write pending data
            self._route_daemon_output()
            self._flush_client_queues()
            self._forward_client_commands()

    def run(self) -> None:
        """Run the socket server."""
        if not self.init():
            sys.exit(1)
        with isolated(self._crashed):
            try:
                self.loop()
            except KeyboardInterrupt:
                self.cleanup()
                sys.exit(0)

    def _crashed(self, exc: Exception) -> None:
        """The loop failed: what and where on stderr, the pipes and sockets cleaned, exit 1."""
        sys.stderr.write(f'{exc}\n\n')
        sys.stderr.write(''.join(traceback.format_exception(exc)))
        sys.stderr.flush()
        self.cleanup()
        sys.exit(1)


def main(location: str = '') -> None:
    """Entry point for socket-based CLI control process."""
    if not location:
        location = os.environ.get('exabgp_cli_socket', '')
    if not location:
        argv_str = ' '.join(sys.argv)
        sys.stderr.write(f'usage {sys.executable} {argv_str}\n')
        sys.stderr.write(
            "run with 'env exabgp_cli_socket=<location>' if you are trying to mess with ExaBGP's internals\n"
        )
        sys.stderr.flush()
        sys.exit(1)
    Control(location).run()


if __name__ == '__main__':
    main()
