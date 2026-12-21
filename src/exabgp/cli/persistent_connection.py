"""persistent_connection.py

Persistent Unix socket connection with background health monitoring for CLI.

Created by Thomas Mangin on 2010-01-15.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket as sock
import sys
import threading
import time
from queue import Empty, Queue
from typing import Any

from exabgp.cli.colors import Colors
from exabgp.util.isolated import isolated


def _rejection_reason(line: str) -> str:
    """Why the daemon turned the connection down: `error: <why>`, or {"error": "<why>"} for API 6."""
    if line.startswith('error:'):
        return line[len('error:') :].strip()
    try:
        return str(json.loads(line)['error'])
    except (ValueError, KeyError, TypeError):
        # not the JSON the daemon writes: the line as it came is the best there is to show
        return line


def _uncommunicative(exc: Exception) -> None:
    """The first exchange with the daemon failed: said, in a box on stderr, and exit 1."""
    sys.stderr.write('\n')
    sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
    sys.stderr.write('║  ERROR: Failed to communicate with ExaBGP daemon       ║\n')
    sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
    sys.stderr.write(f'║  {exc!s:<54} ║\n')
    sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
    sys.stderr.write('\n')
    sys.stderr.flush()
    sys.exit(1)


def _attempt_failed(exc: Exception) -> None:
    sys.stderr.write(f' ✗ Failed: {exc}\n')
    sys.stderr.flush()


class PersistentSocketConnection:
    """Persistent Unix socket connection with background health monitoring

    Implements fixes for multi-client connection issues:
    - Fix 1: Request ID tracking for response correlation
    - Fix 3: Command retry on reconnect
    """

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        self.socket: sock.socket | None = None
        self.daemon_uuid: str | None = None
        self.last_ping_time: float = 0.0
        self.consecutive_failures: int = 0
        self.max_failures: int = 3
        self.health_interval: int = 10  # seconds
        self.running: bool = True
        self.reconnecting: bool = False
        self.command_in_progress: bool = False  # Track if user command is being executed
        self.pending_user_command: bool = False  # Track if waiting for user command response
        self.lock = threading.Lock()

        # Client identity for connection tracking
        import uuid as uuid_lib

        self.client_uuid = str(uuid_lib.uuid4())
        self.client_start_time = time.time()

        # Fix 1: Request ID counter for correlating commands with responses
        self._request_id_counter: int = 0
        self._current_request_id: str | None = None

        # Fix 3: Store last command for retry on reconnect
        self._last_command: str | None = None
        self._command_needs_retry: bool = False

        # Response handling
        self.pending_responses: Queue[str] = Queue()
        self.response_buffer = ''

        # Connect
        self._connect()

        # Send initial synchronous ping to get daemon UUID (before showing prompt)
        self._initial_ping()

        # Setup signal handler for graceful shutdown
        self._setup_signal_handler()

        # Start background threads
        self.reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self.reader_thread.start()

        self.health_thread = threading.Thread(target=self._health_monitor, daemon=True)
        self.health_thread.start()

    def _generate_request_id(self) -> str:
        """Generate unique request ID for command tracking (Fix 1)."""
        with self.lock:
            self._request_id_counter += 1
            return f'{self.client_uuid[:8]}-{self._request_id_counter}'

    def _connect(self) -> None:
        """Establish socket connection"""
        self.socket = sock.socket(sock.AF_UNIX, sock.SOCK_STREAM)
        full_path = self.socket_path if self.socket_path.endswith('.sock') else self.socket_path + 'exabgp.sock'
        self.socket.connect(full_path)
        self.socket.settimeout(0.5)  # Initial timeout for sync ping

    def _initial_ping(self) -> None:
        """Send initial synchronous ping to get daemon UUID before starting background threads"""
        assert self.socket is not None, 'Socket must be connected before ping'
        with isolated(_uncommunicative):
            try:
                # Send ping (v6 API format)
                ping_cmd = f'session ping {self.client_uuid} {self.client_start_time}\n'
                try:
                    self.socket.sendall(ping_cmd.encode('utf-8'))
                except (BrokenPipeError, ConnectionResetError):
                    # Connection rejected before we could send
                    sys.stderr.write('\n')
                    sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
                    sys.stderr.write('║  ERROR: Connection rejected by daemon                  ║\n')
                    sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
                    sys.stderr.write('║  The ExaBGP daemon closed the connection.              ║\n')
                    sys.stderr.write('║  Please check if ExaBGP is running properly.           ║\n')
                    sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
                    sys.stderr.write('\n')
                    sys.stderr.flush()
                    sys.exit(1)

                # Read response synchronously
                response_buffer = ''
                while True:
                    data = self.socket.recv(4096)
                    if not data:
                        # Connection closed by daemon
                        sys.stderr.write('\n')
                        sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
                        sys.stderr.write('║  ERROR: Connection closed by daemon                    ║\n')
                        sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
                        sys.stderr.write('║  The ExaBGP daemon closed the connection unexpectedly. ║\n')
                        sys.stderr.write('║  Please check if ExaBGP is running properly.           ║\n')
                        sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
                        sys.stderr.write('\n')
                        sys.stderr.flush()
                        sys.exit(1)

                    response_buffer += data.decode('utf-8')

                    # Check if we have complete response (pong + done OR error + done)
                    if '\ndone\n' in response_buffer or response_buffer.endswith('done\n'):
                        break

                # Check for immediate rejection (error response from daemon)
                if response_buffer.startswith(('error:', '{"error": ')):
                    # Extract and display the error message from daemon: text, or JSON for API 6
                    error_msg = _rejection_reason(response_buffer.split('\n')[0])
                    sys.stderr.write('\n')
                    sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
                    sys.stderr.write('║  ERROR: Connection rejected by daemon                  ║\n')
                    sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
                    sys.stderr.write(f'║  {error_msg:<54} ║\n')
                    sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
                    sys.stderr.write('\n')
                    sys.stderr.flush()
                    sys.exit(1)

                # Parse response (handle both JSON and text formats)
                lines = response_buffer.split('\n')
                uuid_found = False
                is_active = True

                for line in lines:
                    line = line.strip()
                    if not line or line == 'done':
                        continue

                    # Try JSON format first
                    if line.startswith('{'):
                        # The daemon answers a ping in JSON or in text, and the reply may carry
                        # other lines. A line which opens with a brace and does not parse is
                        # neither form of pong, so the search simply moves on to the next line.
                        # The break stays outside the suppress: mypyc cannot compile a break
                        # inside the try/finally a with statement becomes.
                        parsed: Any = None
                        with contextlib.suppress(json.JSONDecodeError, ValueError):
                            parsed = json.loads(line)
                        if isinstance(parsed, dict) and 'pong' in parsed:
                            self.daemon_uuid = parsed['pong']
                            is_active = parsed.get('active', True)
                            uuid_found = True
                            break

                    # Try text format
                    if line.startswith('pong '):
                        parts = line.split()
                        if len(parts) >= 2:
                            self.daemon_uuid = parts[1]
                            uuid_found = True

                            # Check if we're active
                            if len(parts) >= 3 and parts[2].startswith('active='):
                                is_active = parts[2].split('=')[1].lower() == 'true'
                            break

                if uuid_found:
                    if not is_active:
                        # Connection established but marked as not active
                        sys.stderr.write('\n')
                        sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
                        sys.stderr.write('║  ERROR: Connection not active                          ║\n')
                        sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
                        sys.stderr.write('║  The daemon rejected this CLI session.                 ║\n')
                        sys.stderr.write('║  Please check daemon logs for details.                 ║\n')
                        sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
                        sys.stderr.write('\n')
                        sys.stderr.flush()
                        sys.exit(1)

                    # Print connection message BEFORE returning (so it appears before banner)
                    sys.stderr.write(f'✓ Connected to ExaBGP daemon (UUID: {self.daemon_uuid})\n')
                    sys.stderr.flush()

                # Switch to non-blocking for background threads
                self.socket.settimeout(0.1)

            except TimeoutError:
                sys.stderr.write('\n')
                sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
                sys.stderr.write('║  ERROR: Connection timeout                             ║\n')
                sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
                sys.stderr.write('║  ExaBGP daemon is not responding to commands.          ║\n')
                sys.stderr.write('║                                                        ║\n')
                sys.stderr.write('║  Possible causes:                                      ║\n')
                sys.stderr.write('║    • The daemon is busy or overloaded                  ║\n')
                sys.stderr.write('║    • The daemon crashed after accepting connection     ║\n')
                sys.stderr.write('║                                                        ║\n')
                sys.stderr.write('║  Please check if ExaBGP is running properly.           ║\n')
                sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
                sys.stderr.write('\n')
                sys.stderr.flush()
                sys.exit(1)

    def _setup_signal_handler(self) -> None:
        """Setup signal handler for graceful shutdown from background threads"""

        def signal_handler(signum: int, frame: object) -> None:
            """Handle SIGUSR1 by setting running flag to False"""
            self.running = False
            # Re-raise KeyboardInterrupt to break out of input()
            raise KeyboardInterrupt()

        # Use SIGUSR1 for graceful shutdown signaling
        signal.signal(signal.SIGUSR1, signal_handler)

    def _signal_shutdown(self) -> None:
        """Send shutdown signal to main thread (called from background thread)"""
        try:
            # Send SIGUSR1 to main thread to interrupt input()
            os.kill(os.getpid(), signal.SIGUSR1)
        except OSError as exc:
            # This is the only way a background thread can end the session, and the
            # caller has already told the user it is ending. Losing the signal leaves
            # the main thread blocked in input() believing it is still connected, so
            # stop the background threads here and say the session must be ended by hand.
            self.running = False
            sys.stderr.write(f'\nERROR: could not stop this CLI session ({exc})\n')
            sys.stderr.write('Press Ctrl+C to exit.\n')
            sys.stderr.flush()

    def _reconnect(self, max_attempts: int = 3, retry_delay: int = 2) -> bool:
        """
        Attempt to reconnect to ExaBGP daemon

        Args:
            max_attempts: Number of reconnection attempts
            retry_delay: Seconds to wait between attempts

        Returns:
            True if reconnection successful, False otherwise
        """
        # Signal to health monitor to stop pinging during reconnection. Under the lock, so a
        # command is either written to the old connection by now, or left to _resume()
        with self.lock:
            self.reconnecting = True

        sys.stderr.write('\n')
        sys.stderr.write('⚠ Connection to ExaBGP daemon lost, attempting to reconnect...\n')
        sys.stderr.flush()

        # Close old socket
        if self.socket:
            # This socket is being replaced. A close which fails because the daemon
            # has already dropped the connection has reached the state we wanted.
            with contextlib.suppress(OSError):
                self.socket.close()
            self.socket = None

        # Try to reconnect
        for attempt in range(1, max_attempts + 1):
            # an attempt which fails is said, and the next one made
            with isolated(_attempt_failed):
                try:
                    sys.stderr.write(f'  Attempt {attempt}/{max_attempts}...')
                    sys.stderr.flush()

                    # Wait before retry (except first attempt)
                    if attempt > 1:
                        time.sleep(retry_delay)

                    # Reconnect
                    self._connect()

                    # Send initial ping to verify connection and get new UUID
                    self._initial_ping()

                    # Success!
                    sys.stderr.write(' ✓ Reconnected successfully!\n')

                    # Print reconnection message in green
                    reconnect_msg = f'✓ Reconnected to ExaBGP daemon (UUID: {self.daemon_uuid})'
                    if Colors.supports_color():
                        sys.stderr.write(f'{Colors.GREEN}{reconnect_msg}{Colors.RESET}\n\n')
                    else:
                        sys.stderr.write(f'{reconnect_msg}\n\n')
                    sys.stderr.flush()

                    # Redraw prompt with preserved input
                    # readline.redisplay() from background thread doesn't work - must manually redraw
                    try:
                        import readline

                        # Get what user was typing
                        buffer = readline.get_line_buffer()

                        # Manually redraw using ANSI codes
                        # \r - return to start of line
                        # \033[K - clear from cursor to end of line
                        sys.stdout.write('\r\033[K')

                        # Write prompt with color
                        if Colors.supports_color():
                            prompt = f'{Colors.BOLD}{Colors.GREEN}exabgp{Colors.RESET}{Colors.BOLD}>{Colors.RESET} '
                        else:
                            prompt = 'exabgp> '
                        sys.stdout.write(prompt)

                        # Write the preserved input
                        sys.stdout.write(buffer)

                        # CRITICAL: Flush to make it appear immediately
                        sys.stdout.flush()

                    except (ImportError, OSError):
                        # Readline not available or failed, just write prompt manually
                        sys.stdout.write('\r\033[K')
                        if Colors.supports_color():
                            prompt = f'{Colors.BOLD}{Colors.GREEN}exabgp{Colors.RESET}{Colors.BOLD}>{Colors.RESET} '
                        else:
                            prompt = 'exabgp> '
                        sys.stdout.write(prompt)
                        sys.stdout.flush()

                    self._resume()
                    return True

                except SystemExit:
                    # _initial_ping raised SystemExit with user-friendly error (e.g., another client active)
                    # Stop all activity before exiting
                    self.reconnecting = False
                    self.running = False
                    raise

        # All attempts failed - stop all activity
        self.reconnecting = False
        self.running = False

        sys.stderr.write('\n')
        sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
        sys.stderr.write('║  ERROR: Could not reconnect to ExaBGP daemon           ║\n')
        sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
        sys.stderr.write(f'║  Failed after {max_attempts} attempts.                              ║\n')
        sys.stderr.write('║  Please check if ExaBGP is running.                    ║\n')
        sys.stderr.write('║                                                        ║\n')
        sys.stderr.write('║  Exiting CLI...                                        ║\n')
        sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
        sys.stderr.write('\n')
        sys.stderr.flush()
        return False

    def _resume(self) -> None:
        """The new connection is up: send it the command which waits for an answer, if any.

        A reconnect runs on the reader thread. It must only resend the bytes here and then
        return to _read_loop, because send_command() waits on a queue which this same
        reader thread fills.
        """
        # One lock for the resend and the flag: a command typed now either waits for this
        # one, or finds the reconnection over and is written once by its own thread.
        with self.lock:
            command = self._last_command
            if self._command_needs_retry and command:
                sys.stderr.write(f'⟳ Retrying command: {command[:50]}...\n')
                sys.stderr.flush()
                if self.socket is None:
                    raise ConnectionError('reconnected socket disappeared before command retry')
                self.socket.sendall((command + '\n').encode('utf-8'))
            # Success - resume health monitoring
            self.reconnecting = False

    def _read_loop(self) -> None:
        """Background thread: continuously read from socket"""
        while self.running:
            if self.socket is None:
                break
            # the guard holds no break or continue, which mypyc can not compile inside the
            # try/finally a `with` is: _read_once says whether the reader stops
            ending = False
            guard = isolated(self._lost)
            with guard:
                ending = self._read_once(self.socket)
            if ending or guard.failed:
                break

    def _read_once(self, connection: sock.socket) -> bool:
        """Read what the daemon sent and hand on each complete response: whether to stop."""
        try:
            data = connection.recv(4096)
        except TimeoutError:
            # No data available, continue
            return False
        if not data:
            # Socket closed - attempt reconnection
            if not self._reconnect():
                # Reconnection failed - signal main thread to exit
                self._signal_shutdown()
                return True
            # Reconnected successfully, reset buffer and continue
            self.response_buffer = ''
            return False

        self.response_buffer += data.decode('utf-8')
        self._dispatch_responses()
        return False

    def _dispatch_responses(self) -> None:
        """Hand each complete response in the buffer to the user, or to the health check."""
        # Parse complete responses (ending with 'done\n' or 'error\n')
        # 'done' marks successful completion, 'error' marks error completion
        completion_found = (
            '\ndone\n' in self.response_buffer
            or self.response_buffer.endswith('done\n')
            or '\nerror\n' in self.response_buffer
            or self.response_buffer.endswith('error\n')
        )

        while completion_found:
            # Try 'done' first, then 'error'
            if '\ndone\n' in self.response_buffer:
                response, self.response_buffer = self.response_buffer.split('\ndone\n', 1)
            elif self.response_buffer.endswith('done\n'):
                response = self.response_buffer[:-5]  # Remove 'done\n'
                self.response_buffer = ''
            elif '\nerror\n' in self.response_buffer:
                # The marker stays on what it ends: it is all which tells a refusal, and a
                # command refused without a reason was shown as accepted without it
                response, self.response_buffer = self.response_buffer.split('\nerror\n', 1)
                response += '\nerror'
            elif self.response_buffer.endswith('error\n'):
                response, self.response_buffer = self.response_buffer, ''
            else:
                break  # Should not reach here

            response = response.strip()

            # Check for next completion marker
            completion_found = (
                '\ndone\n' in self.response_buffer
                or self.response_buffer.endswith('done\n')
                or '\nerror\n' in self.response_buffer
                or self.response_buffer.endswith('error\n')
            )

            # Determine if this is a ping response (health check)
            # Ping responses can be in two formats:
            # - Text: "pong <uuid> active=true"
            # - JSON: {"pong": "<uuid>", "active": true}
            is_ping_response = False
            if response.startswith('pong '):
                # Text format ping response
                is_ping_response = True
            elif response.startswith('{') and '"pong"' in response and '"active"' in response:
                # JSON format ping response (check for both pong and active keys)
                # Only a reply we can parse is claimed as a health check. Anything
                # else goes to the user as the answer to the command they typed,
                # which is where an unreadable reply belongs.
                with contextlib.suppress(json.JSONDecodeError, ValueError):
                    parsed = json.loads(response)
                    if isinstance(parsed, dict) and 'pong' in parsed and 'active' in parsed:
                        is_ping_response = True

            # Route response based on whether we're waiting for user command
            with self.lock:
                waiting_for_user = self.pending_user_command

            if is_ping_response and not waiting_for_user:
                # Health check ping response - handle internally
                self._handle_ping_response(response)
            else:
                # User command response (or ping response during user command - route to user)
                self.pending_responses.put(response)

    def _lost(self, exc: Exception) -> None:
        """The connection broke under the reader: said once, and the CLI told to stop.

        The main thread is blocked in input(), so the flag is all it can be given: the user
        presses Enter and the loop sees it (and readline is cleaned up on the way out).
        """
        if not self.running:
            return
        sys.stderr.write(f'\n\nERROR: Connection to ExaBGP lost: {exc}\n')
        sys.stderr.write('Press Enter to exit...\n')
        sys.stderr.flush()
        self.running = False

    def _health_monitor(self) -> None:
        """Background thread: send periodic pings"""
        # Initial sync ping already done in __init__, start periodic monitoring
        while self.running:
            # Skip health checks if reconnecting
            if not self.reconnecting:
                current_time = time.time()
                if current_time - self.last_ping_time >= self.health_interval:
                    self._send_ping()

            time.sleep(1)  # Check every second

    def _send_ping(self) -> None:
        """Send ping command (internal, not user-initiated)"""
        # Skip if reconnecting or no socket
        if self.reconnecting or not self.socket:
            return

        with self.lock:
            # Skip ping if a user command is in progress or pending
            if self.command_in_progress or self.pending_user_command:
                return

            # A ping which cannot be written means the socket is gone. _read_loop is the
            # single place which tells the user that and reconnects, and it is about to
            # see the same broken socket, so reporting it here would only say it twice.
            with contextlib.suppress(OSError):
                # Include client UUID and start time to track active connection (v6 API format)
                ping_cmd = f'session ping {self.client_uuid} {self.client_start_time}\n'
                self.socket.sendall(ping_cmd.encode('utf-8'))
                self.last_ping_time = time.time()

    def _handle_ping_response(self, response: str) -> None:
        """Handle pong response from health check

        Supports both text and JSON formats:
        - Text: "pong <uuid> active=true"
        - JSON: {"pong": "<uuid>", "active": true}
        """
        new_uuid = None
        is_active = True  # Default for backward compatibility
        unreadable_json = False

        # Try JSON format first
        if response.startswith('{'):
            try:
                parsed = json.loads(response)
                if isinstance(parsed, dict) and 'pong' in parsed:
                    new_uuid = parsed['pong']
                    is_active = parsed.get('active', True)
            except (json.JSONDecodeError, ValueError):
                # A reply which opens with a brace and does not parse is a truncated or
                # corrupt frame, not a text pong. Handing it to the text parser below
                # would return its second word as the daemon UUID, which reads as a
                # daemon restart and then makes every later pong look like one too.
                unreadable_json = True

        # Fallback to text format
        if new_uuid is None and not unreadable_json:
            parts = response.split()
            if len(parts) >= 2:
                new_uuid = parts[1]

                # Check if we're the active client (format: "pong <daemon_uuid> active=true/false")
                if len(parts) >= 3 and parts[2].startswith('active='):
                    is_active = parts[2].split('=')[1].lower() == 'true'

        if new_uuid:
            if not is_active:
                # Another CLI client connected and replaced us
                warning = (
                    '\n'
                    '╔════════════════════════════════════════════════════════╗\n'
                    '║  Another CLI client connected                          ║\n'
                    '╠════════════════════════════════════════════════════════╣\n'
                    '║  This session has been replaced by a newer connection  ║\n'
                    '║  Exiting gracefully...                                 ║\n'
                    '╚════════════════════════════════════════════════════════╝\n'
                )
                sys.stderr.write(warning)
                sys.stderr.flush()
                # Another client connected - signal main thread to exit
                self._signal_shutdown()
                return

            if self.daemon_uuid is None:
                # First UUID discovery (shouldn't happen since _initial_ping sets it)
                # But keep as fallback for robustness
                self.daemon_uuid = new_uuid
                # Don't print connection message here - already printed in _initial_ping()
                self.consecutive_failures = 0
            elif new_uuid != self.daemon_uuid:
                # Daemon restarted!
                old_uuid = self.daemon_uuid
                self.daemon_uuid = new_uuid

                warning = (
                    '\n'
                    '╔════════════════════════════════════════════════════════╗\n'
                    '║  WARNING: ExaBGP daemon restarted                      ║\n'
                    '╠════════════════════════════════════════════════════════╣\n'
                    f'║  Previous UUID: {old_uuid:<38} ║\n'
                    f'║  New UUID:      {new_uuid:<38} ║\n'
                    '╚════════════════════════════════════════════════════════╝\n'
                )
                sys.stderr.write(warning)
                sys.stderr.flush()
                self.consecutive_failures = 0
            else:
                # Normal ping response
                self.consecutive_failures = 0
        else:
            # Malformed response
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.max_failures:
                sys.stderr.write(f'ERROR: ExaBGP daemon not responding after {self.max_failures} attempts\n')
                sys.stderr.flush()
                # Daemon not responding - signal main thread to exit
                self._signal_shutdown()
                return

    def send_command(self, command: str, is_retry: bool = False) -> str:
        """Send user command and wait for response.

        Fix 3: Commands can be retried after reconnection if they were in-flight.
        One typed during the reconnection is left for the end of it to send, so it is sent once.
        """
        # Mark command in progress to prevent ping interference
        with self.lock:
            self.command_in_progress = True
            self.pending_user_command = True
            # Fix 3: Store command for potential retry (but not if this IS a retry)
            if not is_retry:
                self._last_command = command
                self._command_needs_retry = True

        try:
            # Flush any stale responses from queue (e.g., pending ping responses)
            # This ensures we only get the response to THIS command
            while not self.pending_responses.empty():
                try:
                    self.pending_responses.get_nowait()
                except Empty:
                    break

            # Send command
            failure = self._write_command(command)
            if failure:
                return failure

            # Wait for response (with timeout)
            try:
                response: str = self.pending_responses.get(timeout=5.0)
                # Fix 3: Command completed successfully, no retry needed
                with self.lock:
                    self._command_needs_retry = False
                return response
            except Empty:
                # Nothing is waiting on this command any more, so a later reconnect must
                # not resend it: the daemon would run it a second time and the reply would
                # be flushed as a stale response by whichever command comes next.
                with self.lock:
                    self._command_needs_retry = False
                return 'Error: Timeout waiting for response'
        finally:
            # Always clear the flags when done (even on error/timeout)
            with self.lock:
                self.command_in_progress = False
                self.pending_user_command = False

    def _write_command(self, command: str) -> str:
        """Write the command, or leave it to the reconnection under way: why it failed, or ''."""
        with self.lock:
            if self.reconnecting:
                return ''
            try:
                if self.socket is not None:
                    self.socket.sendall((command + '\n').encode('utf-8'))
                    return ''
                failure = 'Error: Not connected'
            except OSError as exc:
                failure = f'Error: {exc}'
            # The user is told it failed, so a reconnect must not run it behind their back
            self._command_needs_retry = False
            return failure

    def close(self) -> None:
        """Close connection and stop threads"""
        # Ctrl+C here is the user asking to leave now, and leaving now is what close()
        # is for: the socket and the threads are released by the process exiting anyway.
        with contextlib.suppress(KeyboardInterrupt):
            self.running = False

            # Close socket (triggers read thread to exit)
            if self.socket:
                # The socket is being abandoned, so a shutdown or a close which fails
                # because the daemon has already gone has reached the state we wanted.
                with contextlib.suppress(OSError):
                    # Shutdown socket first (stops I/O operations)
                    self.socket.shutdown(sock.SHUT_RDWR)

                with contextlib.suppress(OSError):
                    # Then close the socket
                    self.socket.close()

            # Give threads a moment to exit
            time.sleep(0.2)
