"""The CLI socket helper, driven from its two ends: the daemon's pipes, and its clients.

`exabgp.application.unixsocket` runs here as in production, in a process of its own whose
stdin and stdout are the daemon's side. Only the listening socket is replaced, by one end of
a socket pair over which the clients are handed: binding a path in the file system is not
allowed everywhere the unit tests run, and the helper can then be paused while clients come
and go, which gives it their arrivals and departures in one poll, in a known order.
"""

from __future__ import annotations

import os
import select
import signal
import socket
import subprocess
import sys
import time

TIMEOUT = 10.0
READ_SIZE = 65536

# what the helper asks when the daemon has kept a client waiting, and the first line it is answered
PING = 'session ping text'
PONG = b'pong 7f1c active=true\n'

HELPER = """
import socket
import sys
from exabgp.application import unixsocket

class Listening(socket.socket):
    def accept(self):
        _, (client, *_), _, _ = socket.recv_fds(self, 1, 1)
        return socket.socket(fileno=client), ''

control = unixsocket.Control('/nowhere/')
control.server_socket = Listening(fileno=int(sys.argv[1]))
control.loop()
"""


class Helper:
    def __init__(self, multi_client: bool = False, acknowledged: bool = True) -> None:
        self._listening, theirs = socket.socketpair()
        env = dict(os.environ)
        env.pop('exabgp_api_socketpath', None)
        env['exabgp_api_multi_client'] = 'true' if multi_client else 'false'
        self.process = subprocess.Popen(
            [sys.executable, '-c', HELPER, str(theirs.fileno())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(theirs.fileno(),),
            env=env,
        )
        theirs.close()
        self._heard = b''
        self._clients: list[socket.socket] = []
        first = self.daemon_reads()  # not in the assert, which python -O leaves out
        assert first == 'session ack enable'
        if acknowledged:
            self.daemon_says(b'done\n')

    def daemon_reads(self) -> str:
        """The next command the daemon is given."""
        assert self.process.stdout is not None
        deadline = time.monotonic() + TIMEOUT
        while b'\n' not in self._heard:
            ready, _, _ = select.select([self.process.stdout], [], [], max(0.0, deadline - time.monotonic()))
            assert ready, f'the daemon was given no command, only {self._heard!r}'
            chunk = os.read(self.process.stdout.fileno(), READ_SIZE)
            assert chunk, 'the helper has ended'
            self._heard += chunk
        line, self._heard = self._heard.split(b'\n', 1)
        return line.decode()

    def daemon_runs(self) -> str:
        """The next command of a client, the pings of the helper itself being answered."""
        while (command := self.daemon_reads()) == PING:
            self.daemon_says(PONG + b'done\n')
        return command

    def daemon_is_given_nothing(self, wait: float) -> bool:
        assert self.process.stdout is not None
        ready, _, _ = select.select([self.process.stdout], [], [], wait)
        return not ready and not self._heard

    def daemon_says(self, data: bytes) -> None:
        """What the daemon writes, returning once the helper, or the pipe, has taken it all."""
        assert self.process.stdin is not None
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def connect(self, send_buffer: int = 0) -> socket.socket:
        """A new client, for which the helper may be given a smaller buffer than the system's."""
        ours, theirs = socket.socketpair()
        if send_buffer:
            theirs.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, send_buffer)
        socket.send_fds(self._listening, [b'c'], [theirs.fileno()])
        ours.settimeout(TIMEOUT)
        # theirs stays open here too: macOS ends a socket whose last descriptor is in transit
        self._clients += [ours, theirs]
        return ours

    def pause(self) -> None:
        """Stop the helper, returning once it has: what comes next is seen in one poll by resume()."""
        self.process.send_signal(signal.SIGSTOP)
        _, status = os.waitpid(self.process.pid, os.WUNTRACED)
        assert os.WIFSTOPPED(status), 'the helper has ended'

    def resume(self) -> None:
        self.process.send_signal(signal.SIGCONT)

    def stop(self) -> None:
        for client in self._clients:
            client.close()
        self._listening.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.communicate(timeout=TIMEOUT)


def received(client: socket.socket, until: bytes, timeout: float = TIMEOUT) -> bytes:
    """What the client is sent, up to `until`, the end of the stream, or the timeout."""
    data = b''
    deadline = time.monotonic() + timeout
    while not data.endswith(until) and time.monotonic() < deadline:
        ready, _, _ = select.select([client], [], [], max(0.0, deadline - time.monotonic()))
        if not ready:
            break
        chunk = client.recv(READ_SIZE)
        if not chunk:
            break
        data += chunk
    return data
