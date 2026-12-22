"""Interactive REPL mode for ExaBGP CLI with readline support"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import json
import os
import readline
import sys
from collections.abc import Callable

from exabgp.application.pipe import named_pipe
from exabgp.application.shortcuts import CommandShortcuts
from exabgp.application.unixsocket import socket_file, unix_socket
from exabgp.cli.colors import Colors
from exabgp.cli.completer import CommandCompleter
from exabgp.cli.formatter import OutputFormatter
from exabgp.cli.history import HistoryTracker
from exabgp.cli.persistent_connection import PersistentSocketConnection
from exabgp.environment import ROOT
from exabgp.util.isolated import isolated


class InteractiveCLI:
    """Interactive REPL for ExaBGP commands"""

    def __init__(
        self,
        send_command: Callable[[str], str],
        history_file: str | None = None,
        daemon_uuid: str | None = None,
        connected: Callable[[], bool] = lambda: True,
    ):
        """
        Initialize interactive CLI

        Args:
            send_command: Function to send commands to ExaBGP
            history_file: Path to save command history
            daemon_uuid: Optional daemon UUID for connection message
            connected: Whether the connection to ExaBGP is still up, which the
                background thread of a persistent connection decides
        """
        self.send_command = send_command
        self.connected = connected
        self.formatter = OutputFormatter()
        self.running = True
        self.daemon_uuid = daemon_uuid
        # Note: v6 API is JSON-only, so no output_encoding setting needed
        self.display_mode = 'text'  # Display mode ('json' or 'text') - controls CLI output formatting
        self.sync_mode = False  # Sync mode: wait for routes on wire before ACK (default: off)

        # Initialize command history tracker (for smart completion ranking)
        self.history_tracker = HistoryTracker()

        # Initialize completer with history tracker
        self.completer = CommandCompleter(send_command, history_tracker=self.history_tracker)

        # Setup history file
        if history_file is None:
            home = os.path.expanduser('~')
            history_file = os.path.join(home, '.exabgp_history')

        self.history_file = history_file
        self._setup_readline()

    def _setup_readline(self) -> None:
        """Configure readline for history and completion"""
        # Set up completion
        readline.set_completer(self.completer.complete)

        # Configure TAB completion behavior
        # Note: macOS uses libedit, Linux uses GNU readline - both supported
        if 'libedit' in readline.__doc__:
            # macOS libedit configuration
            # First, enable emacs mode to ensure arrow keys work properly
            readline.parse_and_bind('bind -e')  # Use emacs key bindings
            # Explicitly bind arrow keys for history navigation
            readline.parse_and_bind('bind ^[[A ed-prev-history')  # Up arrow
            readline.parse_and_bind('bind ^[[B ed-next-history')  # Down arrow
            readline.parse_and_bind('bind ^[[C ed-next-char')  # Right arrow
            readline.parse_and_bind('bind ^[[D ed-prev-char')  # Left arrow
            # Bind completion keys
            readline.parse_and_bind('bind ^I rl_complete')  # TAB key
            readline.parse_and_bind('bind ? rl_complete')  # ? key (help completion)
            # libedit doesn't support show-all-if-ambiguous, so we modify the completer
            # to return all matches at once (handled in complete() method)
        else:
            # GNU readline configuration
            readline.parse_and_bind('tab: complete')
            readline.parse_and_bind('?: complete')  # ? key (help completion)
            # Show all completions immediately (don't require double-TAB)
            readline.parse_and_bind('set show-all-if-ambiguous on')
            # Show completions on first TAB even if there are many matches
            readline.parse_and_bind('set completion-query-items -1')

        # Set up delimiters (what counts as word boundaries)
        readline.set_completer_delims(' \t\n')

        # Load history
        if os.path.exists(self.history_file):
            try:
                readline.read_history_file(self.history_file)
            except OSError as exc:
                # The file is there but unreadable, so this session starts with an empty
                # history and saving at exit will overwrite whatever it held.
                sys.stderr.write(f'could not read the command history from {self.history_file}: {exc}\n')
                sys.stderr.flush()

        # Set history size
        readline.set_history_length(1000)

        # Save history on exit
        atexit.register(self._save_history)

    def _save_history(self) -> None:
        """Save command history to file"""
        try:
            readline.write_history_file(self.history_file)
        except OSError as exc:
            # This runs from atexit, where nothing else will report it: without a word the
            # commands typed in this session are simply not there next time.
            sys.stderr.write(f'could not save the command history to {self.history_file}: {exc}\n')
            sys.stderr.flush()

    def run(self) -> None:
        """Run the interactive REPL"""
        self._print_banner()

        # the guard holds no break or continue, which mypyc can not compile inside the
        # try/finally a `with` is: _line says whether the session goes on
        while self.running:
            ending = False
            with isolated(self._unexpected):
                ending = self._line()
            if ending:
                break

    def _line(self) -> bool:
        """Read and run one line: whether the session ends with it."""
        try:
            # Display prompt and read command
            prompt = self.formatter.format_prompt()
            line = input(prompt).strip()

            # Check if background thread signaled shutdown
            if not self.connected():
                return True

            # Skip empty lines, and handle built-in REPL commands
            if not line or self._handle_builtin(line):
                return False

            # Send to ExaBGP
            self._execute_command(line)
            return False

        except EOFError:
            # Ctrl+D pressed
            sys.stdout.write('\n')  # Newline after ^D
            self._quit()
            return True
        except KeyboardInterrupt:
            # Ctrl+C pressed OR signal from background thread, which clears the
            # connection's running flag, not ours, before interrupting input()
            sys.stdout.write('\n')
            if self.connected():
                # User pressed Ctrl+C - quit normally
                self._quit()
            return True

    def _unexpected(self, exc: Exception) -> None:
        """A line which failed in a way nothing handles: said, and the next line read."""
        sys.stdout.write(f'{self.formatter.format_error(f"Unexpected error: {exc}")}\n')

    def _failed(self, command: str) -> Callable[[Exception], None]:
        """A command which failed: said, and recorded as failed in the history."""

        def report(exc: Exception) -> None:
            sys.stdout.write(f'{self.formatter.format_error(str(exc))}\n')
            self.history_tracker.record_command(command, success=False)

        return report

    def _print_banner(self) -> None:
        """Print welcome banner with ASCII art and version"""
        from exabgp.version import version as exabgp_version

        banner = rf"""
╔══════════════════════════════════════════════════════════╗
║ ___________             __________  __________________   ║
║ \_   _____/__  ________ \______   \/  _____/\______   \  ║
║  |    __)_\  \/  /\__  \ |    |  _/   \  ___ |     ___/  ║
║  |        \>    <  / __ \|    |   \    \_\  \|    |      ║
║ /_________/__/\__\(______/________/\________/|____|      ║
║                                                          ║
║  Version: {exabgp_version:<46} ║
╚══════════════════════════════════════════════════════════╝
"""
        if self.formatter.use_color:
            sys.stdout.write(f'{Colors.BOLD}{Colors.CYAN}{banner}{Colors.RESET}')
        else:
            sys.stdout.write(banner)

        # Print connection message if daemon UUID is available
        if self.daemon_uuid:
            conn_msg = f'✓ Connected to ExaBGP daemon (UUID: {self.daemon_uuid})'
            if self.formatter.use_color:
                sys.stdout.write(f'{Colors.GREEN}{conn_msg}{Colors.RESET}\n')
            else:
                sys.stdout.write(f'{conn_msg}\n')
        sys.stdout.write('\n')

        # Print usage instructions
        help_text = """Type 'help' for available commands
Type 'exit' or press Ctrl+D/Ctrl+C to quit
Tab completion and command history enabled

Display Format (optional prefix):
  json <command>  - Display output as JSON
  text <command>  - Display output as text tables
  Example: json show neighbor
"""
        if self.formatter.use_color:
            sys.stdout.write(f'{Colors.DIM}{help_text}{Colors.RESET}\n')
        else:
            sys.stdout.write(f'{help_text}\n')

    def _handle_builtin(self, line: str) -> bool:
        """
        Handle REPL built-in commands

        Args:
            line: Command line

        Returns:
            True if command was handled, False otherwise
        """
        tokens = line.split()
        if not tokens:
            return True

        cmd = tokens[0].lower()

        if cmd in ('exit', 'quit', 'q'):
            self._quit()
            return True

        # alone: `clear adj-rib out` is for the daemon, as in exabgpcli
        if cmd == 'clear' and len(tokens) == 1:
            # Clear screen
            os.system('clear' if os.name != 'nt' else 'cls')
            return True

        if cmd == 'history':
            # Show command history
            self._show_history()
            return True

        if cmd == 'set' and len(tokens) >= 3:
            setting = tokens[1].lower()
            value = tokens[2].lower()

            if setting == 'encoding':
                # v6 API is JSON-only, encoding cannot be changed
                sys.stdout.write(
                    f'{self.formatter.format_error("API v6 is JSON-only. Use 'set display' to change output formatting.")}\n'
                )
                return True

            elif setting == 'display':
                # Set display mode: 'set display json' or 'set display text'
                if value in ('json', 'text'):
                    self.display_mode = value
                    if value == 'text':
                        sys.stdout.write(
                            f'{self.formatter.format_info("Display mode set to text (JSON will be formatted as tables)")}\n'
                        )
                    else:
                        sys.stdout.write(
                            f'{self.formatter.format_info("Display mode set to json (raw JSON display)")}\n'
                        )
                else:
                    sys.stdout.write(
                        f'{self.formatter.format_error(f"Invalid display {value!r}. Use json or text.")}\n'
                    )
                return True

            elif setting == 'sync':
                # Set sync mode: 'set sync on' or 'set sync off'
                if value in ('on', 'off'):
                    new_sync = value == 'on'
                    if new_sync != self.sync_mode:
                        # Send session sync enable/disable to daemon (v6 API format)
                        sync_cmd = 'session sync enable' if new_sync else 'session sync disable'
                        result = self.send_command(sync_cmd)
                        if result and result.startswith('Error:'):
                            sys.stdout.write(f'{self.formatter.format_error(result[7:])}\n')
                            return True
                        self.sync_mode = new_sync
                    if new_sync:
                        sys.stdout.write(
                            f'{self.formatter.format_info("Sync mode ON: announce/withdraw will wait for routes to be sent on wire")}\n'
                        )
                    else:
                        sys.stdout.write(
                            f'{self.formatter.format_info("Sync mode OFF: announce/withdraw return immediately (default)")}\n'
                        )
                else:
                    sys.stdout.write(
                        f'{self.formatter.format_error(f"Invalid sync value {value!r}. Use on or off.")}\n'
                    )
                return True

        # Not a builtin
        return False

    def _is_read_command(self, command: str) -> bool:
        """
        Determine if a command is read-only (returns data) or write (modifies state)

        Args:
            command: Command string (may have been partially parsed)

        Returns:
            True if read command, False if write command
        """
        # Read-only commands that support display format override
        read_prefixes = ('show', 'list', 'help', 'version')
        # Write commands that modify state (ignore display prefix)
        write_prefixes = ('announce', 'withdraw', 'flush', 'clear', 'shutdown', 'reload', 'restart')

        # Get first token of command
        tokens = command.split()
        if not tokens:
            return False

        first_token = tokens[0].lower()

        # Check for read commands
        if first_token in read_prefixes:
            return True

        # Check for write commands
        if first_token in write_prefixes:
            return False

        # Builtin CLI commands are read-only
        if first_token in ('exit', 'quit', 'q', 'clear', 'history', 'set'):
            return True

        # Default: treat unknown commands as read (safer - allows user to see output)
        return True

    def _execute_command(self, command: str) -> None:
        """
        Execute a command and display the result

        Args:
            command: Command to execute
        """
        with isolated(self._failed(command)):
            tokens = command.split()

            # Check for display format prefix (json/text at START)
            # This controls how the CLI displays output, not the API encoding
            display_override = None
            if tokens and tokens[0].lower() in ('json', 'text'):
                display_override = tokens[0].lower()
                # Strip display prefix from command
                command = ' '.join(tokens[1:])
                tokens = command.split()  # Re-tokenize

            # Check if this is a read command (write commands ignore display prefix)
            is_read = self._is_read_command(command)
            if display_override and not is_read:
                # Ignore display prefix for write commands (no output to format)
                display_override = None

            # CLI uses v6 API format natively - no transformation needed
            # Commands are sent directly to daemon in v6 format:
            #   daemon shutdown, peer * announce route, peer show, etc.
            # Note: v6 API is JSON-only, so no encoding suffix needed

            result = self.send_command(command)

            # Check for socket/timeout errors
            if result and result.startswith('Error: '):
                # Socket write failed or timeout - show error without "Command sent"
                sys.stdout.write(f'{self.formatter.format_error(result[7:])}\n')  # Strip "Error: " prefix
                # Record command failure
                self.history_tracker.record_command(command, success=False)
                return

            # Socket write succeeded - show immediate feedback
            sys.stdout.write(f'{self.formatter.format_success("Command sent")}\n')

            # Format and display daemon response
            result_stripped = result.strip()

            # Check for success with no data FIRST (before formatting which may print "done")
            # Empty response or "done" means command was accepted
            if not result_stripped or result_stripped in ('done', 'done\nerror\n'):
                # Command succeeded but no output - show success confirmation
                sys.stdout.write(f'{self.formatter.format_success("Command accepted")}\n')
                # Record command success
                self.history_tracker.record_command(command, success=True)
                return

            # Check if response ends with API error marker
            is_error = result_stripped.endswith('error')

            if is_error:
                # Split on rightmost 'error' marker to extract error details
                parts = result_stripped.rsplit('error', 1)
                error_content = parts[0].strip() if len(parts) > 1 else ''

                if error_content:
                    # Try to parse as JSON error
                    try:
                        error_data = json.loads(error_content)
                        if isinstance(error_data, dict) and 'error' in error_data:
                            # JSON error format: {"error": "message"}
                            sys.stdout.write(f'{self.formatter.format_error(error_data["error"])}\n')
                        else:
                            # JSON but not error format - show as-is
                            sys.stdout.write(f'{self.formatter.format_error(error_content)}\n')
                    except (json.JSONDecodeError, ValueError):
                        # Not JSON - treat as text error
                        # Format: "error: message" or just "message"
                        if error_content.startswith('error:'):
                            sys.stdout.write(f'{self.formatter.format_error(error_content[6:].strip())}\n')
                        else:
                            sys.stdout.write(f'{self.formatter.format_error(error_content)}\n')
                else:
                    # Just "error" with no details
                    sys.stdout.write(f'{self.formatter.format_error("Command failed")}\n')
                # Record command failure
                self.history_tracker.record_command(command, success=False)
                return

            # Not an error - format normally
            # Determine display mode (display_override takes precedence over session default)
            # Note: v6 API always returns JSON, so no format mismatch validation needed
            display_to_use = display_override if display_override else self.display_mode

            formatted = self.formatter.format_command_output(result, display_mode=display_to_use)

            if formatted:
                # Regular output - display as-is
                sys.stdout.write(f'{formatted}\n')

            # Record command success (got valid response)
            self.history_tracker.record_command(command, success=True)

    def _quit(self) -> None:
        """Exit the REPL"""
        self.running = False
        # Send bye command to server and wait for acknowledgment
        # We are leaving either way, and the daemon reads the closing socket as the same
        # goodbye. An impatient Ctrl+C during that wait is the user asking for exactly this.
        with contextlib.suppress(Exception, KeyboardInterrupt):
            self.send_command('bye')
        sys.stdout.write(f'{self.formatter.format_info("Goodbye!")}\n')

    def _show_history(self) -> None:
        """Display command history"""
        history_len = readline.get_current_history_length()

        if history_len == 0:
            sys.stdout.write(f'{self.formatter.format_info("No commands in history")}\n')
            return

        sys.stdout.write(f'{self.formatter.format_info(f"Command history ({history_len} entries):")}\n')

        # Show last 20 commands
        start = max(1, history_len - 19)
        for i in range(start, history_len + 1):
            item = readline.get_history_item(i)
            if item:
                if self.formatter.use_color:
                    sys.stdout.write(f'{Colors.DIM}{i:4d}{Colors.RESET}  {item}\n')
                else:
                    sys.stdout.write(f'{i:4d}  {item}\n')


def _unconnected(title: str) -> Callable[[Exception], None]:
    """Say, in a box on stderr, that the daemon could not be reached, and why."""

    def report(exc: Exception) -> None:
        sys.stderr.write('\n')
        sys.stderr.write('╔════════════════════════════════════════════════════════╗\n')
        sys.stderr.write(f'║  ERROR: {title:<46} ║\n')
        sys.stderr.write('╠════════════════════════════════════════════════════════╣\n')
        sys.stderr.write(f'║  {exc!s:<54} ║\n')
        sys.stderr.write('╚════════════════════════════════════════════════════════╝\n')
        sys.stderr.write('\n')
        sys.stderr.flush()

    return report


def _cli_error(exc: Exception) -> None:
    sys.stderr.write(f'CLI error: {exc}\n')
    sys.stderr.flush()


def cmdline_interactive(pipename: str, socketname: str, use_pipe_transport: bool, cmdarg: argparse.Namespace) -> int:
    """
    Entry point for interactive CLI mode

    Args:
        pipename: Name of the named pipe
        socketname: Name of the Unix socket
        use_pipe_transport: If True, use pipe; otherwise use socket
        cmdarg: Command-line arguments

    Returns:
        Exit code (0 for success)
    """
    # Initialize connection variable for cleanup
    connection = None

    # Determine transport method
    if use_pipe_transport:
        # Use named pipe transport
        pipes = named_pipe(ROOT, pipename)
        if len(pipes) != 1:
            sys.stderr.write(f"Could not find ExaBGP's named pipe ({pipename})\n")
            sys.stderr.write('Available pipes:\n - ')
            sys.stderr.write('\n - '.join(pipes))
            sys.stderr.write('\n')
            sys.stderr.flush()
            return 1

        pipe_path = pipes[0]

        def send_command_pipe(command: str) -> str:
            """Send command via named pipe and return response"""
            try:
                # Expand shortcuts
                expanded = CommandShortcuts.expand_shortcuts(command)

                # Open pipe and send command
                with open(pipe_path, 'w') as writer:
                    writer.write(expanded + '\n')
                    writer.flush()

                # Read response (simplified - real implementation needs proper response handling)
                # For now, return acknowledgment
                return 'Command sent'
            except OSError as exc:
                return f'Error: {exc}'

        send_func = send_command_pipe
        daemon_uuid = None

        def connected() -> bool:
            # a named pipe has no background thread to say it went away
            return True
    else:
        # Use Unix socket transport
        sockets = unix_socket(ROOT, socketname)
        if len(sockets) != 1:
            sys.stderr.write(f"Could not find ExaBGP's Unix socket ({socketname}.sock)\n")
            sys.stderr.write('Available sockets:\n - ')
            sys.stderr.write('\n - '.join(sockets))
            sys.stderr.write('\n')
            sys.stderr.flush()
            return 1

        socket_path = socket_file(sockets[0], socketname)

        # Create persistent connection with health monitoring
        # _initial_ping() raises SystemExit having said why, which goes through untouched
        with isolated(_unconnected('Unexpected error connecting to ExaBGP')):
            try:
                connection = PersistentSocketConnection(socket_path)
            except OSError as exc:
                _unconnected('Could not connect to ExaBGP daemon')(exc)
                return 1
        if connection is None:
            return 1

        def send_command_persistent(command: str) -> str:
            """Send command via persistent connection"""
            expanded = CommandShortcuts.expand_shortcuts(command)
            return connection.send_command(expanded)

        def connected() -> bool:
            return connection.running

        send_func = send_command_persistent
        daemon_uuid = connection.daemon_uuid

    # Create and run interactive CLI
    try:
        with isolated(_cli_error):
            cli = InteractiveCLI(send_func, daemon_uuid=daemon_uuid, connected=connected)
            cli.run()
            return 0
        return 1
    finally:
        # Clean up persistent connection if it exists
        if connection is not None:
            # The process is about to exit and the return code is already decided, so a
            # socket which refuses to close cleanly has nothing left to tell anyone.
            with contextlib.suppress(Exception, KeyboardInterrupt):
                connection.close()
