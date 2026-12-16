"""`exabgpcli` is the command line of 4.2: the arguments are a command, the answer is text.

Programs written for 4.2 run it and parse what it prints. Andrisoft Wanguard runs `exabgpcli
show neighbor summary` every minute, and finds the state of a peer by counting the columns
from the right. The name was gone, `exabgp run` answers in JSON, and the table had grown a
column, so each of the three was enough to have every peer reported down.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from exabgp.application import exabgpcli, run, shell
from exabgp.application import main as application
from exabgp.configuration.cli_process import API_PREFIX, TEXT_PREFIX
from exabgp.environment import getenv
from tests import negotiation
from tests.api_daemon import FIRST, HELPER, SECOND, Daemon, PipedHelper

ROOT = Path(__file__).resolve().parent.parent.parent
CLI = f'{API_PREFIX}-pipe-1'
# how long the test daemon waits for a command before it gives up
ANSWER_TIMEOUT = 5
COMMAND_READ_SIZE = 4096
# the table 4.2 and 5.0 print, which Wanguard reads
SUMMARY_5X = 'Peer            AS        up/down state       |     #sent     #recvd'
ROW_5X = '10.0.0.5        65000     0:00:08 established           2          2'
# What a test patches is patched on these, and these are what it runs: compiled, the modules
# call each other directly and no patch is seen. Interpreted, they are the modules themselves.
COMMAND = negotiation.interpreted(exabgpcli)
TRANSPORT = negotiation.interpreted(run)


# ================================================================ the name of the program


@pytest.mark.parametrize('name', ['exabgpcli', '/usr/local/bin/exabgpcli', './exabgpcli'])
def test_the_name_is_recognised(name: str) -> None:
    assert exabgpcli.is_invoked_as(name)


@pytest.mark.parametrize(
    'name', ['exabgp', '/usr/sbin/exabgp', 'exabgp-cli', 'exabgp.pyz', '/opt/exabgpcli/exabgp', '']
)
def test_another_name_is_not(name: str) -> None:
    assert not exabgpcli.is_invoked_as(name)


def test_main_hands_the_whole_command_line_over(monkeypatch: pytest.MonkeyPatch) -> None:
    # `show` is no subcommand: without the name check it is read as a configuration file
    monkeypatch.delenv('exabgp_api_cli_mode', raising=False)
    monkeypatch.setattr(sys, 'argv', ['/usr/bin/exabgpcli', 'show', 'neighbor', 'summary'])
    with patch.object(exabgpcli, 'main', side_effect=SystemExit(0)) as called, pytest.raises(SystemExit):
        negotiation.interpreted(application).main()
    called.assert_called_once_with(['show', 'neighbor', 'summary'])


def test_a_symlink_to_the_program_is_enough(tmp_path: Path) -> None:
    link = tmp_path / 'exabgpcli'
    link.symlink_to(ROOT / 'src' / 'exabgp' / 'application' / 'main.py')
    environment = {**os.environ, 'PYTHONPATH': str(ROOT / 'src'), 'exabgp_api_pipename': 'no-such-daemon'}
    environment['exabgp_api_socketname'] = 'no-such-daemon'
    command = [sys.executable, str(link), '--help']
    found = subprocess.run(command, env=environment, capture_output=True, text=True, check=False)
    assert found.returncode == 0
    # argparse prints the name it was run as whoever answers: only `exabgp` has subcommands
    assert found.stdout.startswith('usage: exabgpcli ')
    assert 'healthcheck' not in found.stdout


def test_the_wrapper_of_a_checkout_runs_it_too() -> None:
    # bin/exabgpcli is as old as the command, and had been left starting the interactive CLI
    environment = {**os.environ, 'INTERPRETER': sys.executable}
    command = [str(ROOT / 'bin' / 'exabgpcli'), '--root', '/opt/exabgp', 'version']
    found = subprocess.run(command, env=environment, capture_output=True, text=True, check=False)
    assert found.returncode == 2
    assert 'EXABGP_ROOT' in found.stderr


# ===================================================================== installing the name


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An installed exabgp, which is what this process was run as."""
    installed = tmp_path / 'bin' / 'exabgp'
    installed.parent.mkdir()
    installed.write_text('#!/bin/sh\n')
    installed.chmod(0o755)
    monkeypatch.setattr(sys, 'argv', [str(installed)])
    return installed


def _shell(*words: str) -> int:
    return shell.cmdline(application.arguments().parse_args(['shell', *words]))


def test_the_name_is_not_installed_by_the_package() -> None:
    with (ROOT / 'pyproject.toml').open('rb') as reader:
        assert exabgpcli.NAME not in tomllib.load(reader)['project']['scripts']


def test_install_links_the_name_next_to_the_program(program: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _shell('install', 'exabgpcli') == 0
    link = program.parent / 'exabgpcli'
    # relative, so the directory can be moved, or packaged
    assert os.readlink(link) == 'exabgp'
    assert str(link) in capsys.readouterr().out


def test_install_in_another_directory(program: Path, tmp_path: Path) -> None:
    other = tmp_path / 'other'
    other.mkdir()
    assert _shell('install', 'exabgpcli', '--directory', str(other)) == 0
    assert (other / 'exabgpcli').resolve() == program.resolve()


def test_installing_twice_is_no_error(program: Path) -> None:
    assert [_shell('install', 'exabgpcli') for _ in range(2)] == [0, 0]


@pytest.mark.parametrize('action', ['install', 'uninstall'])
def test_a_file_which_is_not_ours_is_left_alone(program: Path, action: str, capsys: pytest.CaptureFixture[str]) -> None:
    # the exabgpcli of a 4.2 still on the host, for one
    theirs = program.parent / 'exabgpcli'
    theirs.write_text('4.2')
    assert _shell(action, 'exabgpcli') == 1
    assert theirs.read_text() == '4.2'
    assert str(theirs) in capsys.readouterr().err


def test_a_program_which_can_not_be_executed_is_refused(program: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # `python3 exabgp.pyz` runs without the bit, a link to it does not
    program.chmod(0o644)
    assert _shell('install', 'exabgpcli') == 1
    assert 'chmod +x' in capsys.readouterr().err
    assert not (program.parent / 'exabgpcli').exists()


def test_a_directory_which_does_not_exist_is_refused(program: Path, tmp_path: Path) -> None:
    assert _shell('install', 'exabgpcli', '--directory', str(tmp_path / 'none')) == 1


def test_uninstall_removes_the_link_and_not_the_program(program: Path) -> None:
    _shell('install', 'exabgpcli')
    assert _shell('uninstall', 'exabgpcli') == 0
    assert not os.path.lexists(program.parent / 'exabgpcli')
    assert program.exists()


def test_uninstalling_what_is_not_there_is_no_error(program: Path) -> None:
    assert _shell('uninstall', 'exabgpcli') == 0


def test_a_directory_means_nothing_to_a_completion(program: Path, tmp_path: Path) -> None:
    assert _shell('install', 'bash', '--directory', str(tmp_path)) == 1


# ============================================================================ the command


@pytest.mark.parametrize(
    ('typed', 'sent'),
    [
        # what 5.0 expanded each of these to
        ('show neighbor summary', 'show neighbor summary'),
        ('s n s', 'show neighbor summary'),
        ('show neigh summary', 'show neighbor summary'),
        ('sh neigh summ', 'show neighbor summary'),
        ('show neighbor 10.0.0.1 summary', 'show neighbor 10.0.0.1 summary'),
        ('show adj out extensive', 'show adj-rib out extensive'),
        ('show neighbour ext', 'show neighbor extensive'),
        ('with route 10.0.0.0/24 next-hop self', 'withdraw route 10.0.0.0/24 next-hop self'),
        ('neighbor 10.0.0.1 ann route 10.0.0.0/24', 'neighbor 10.0.0.1 announce route 10.0.0.0/24'),
        # a word which abbreviates nothing is left alone
        ('announce route 10.0.0.0/24 next-hop self', 'announce route 10.0.0.0/24 next-hop self'),
        ('announce watchdog sum', 'announce watchdog sum'),
        ('version', 'version'),
    ],
)
def test_abbreviations_are_those_of_5_0(typed: str, sent: str) -> None:
    assert exabgpcli.expand(typed) == sent


@pytest.fixture
def daemon_pipe(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[list[bytes]]:
    """The two named pipes of a daemon which answers `request.param` to one command."""
    directory = tempfile.mkdtemp()
    command, answer = (os.path.join(directory, f'exabgp.{way}') for way in ('in', 'out'))
    os.mkfifo(command)
    os.mkfifo(answer)
    received: list[bytes] = []

    def serve() -> None:
        with open(command, 'rb') as reader:
            received.append(reader.readline())
        with open(answer, 'wb') as writer:
            writer.write(request.param)

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    monkeypatch.delenv('exabgp_cli_transport', raising=False)
    with (
        patch.object(COMMAND, 'named_pipe', return_value=[f'{directory}/']),
        patch.object(TRANSPORT, 'named_pipe', return_value=[f'{directory}/']),
    ):
        yield received
    serving.join(ANSWER_TIMEOUT)
    shutil.rmtree(directory)


def _status(words: list[str]) -> object:
    # the copy of the command imported the compiled transport, not the copy of it
    with patch.object(COMMAND, 'cmdline_pipe', TRANSPORT.cmdline_pipe), pytest.raises(SystemExit) as exited:
        COMMAND.main(words)
    return exited.value.code


@pytest.mark.parametrize('daemon_pipe', [f'{SUMMARY_5X}\ndone\n'.encode()], indirect=True)
def test_the_command_asks_for_text_and_prints_the_answer(
    daemon_pipe: list[bytes], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _status(['show', 'neighbor', 'summary']) == 0
    assert daemon_pipe == [b'text show neighbor summary\n']
    assert capsys.readouterr().out == f'{SUMMARY_5X}\n'


@pytest.mark.parametrize('daemon_pipe', [f'{SUMMARY_5X}\n{ROW_5X}\ndone\n'.encode()], indirect=True)
def test_the_deprecation_does_not_reach_what_reads_the_table(
    daemon_pipe: list[bytes], capfd: pytest.CaptureFixture[str]
) -> None:
    assert _status(['show', 'neighbor', 'summary']) == 0
    printed = capfd.readouterr()
    assert printed.out == f'{SUMMARY_5X}\n{ROW_5X}\n'
    assert printed.err == exabgpcli.DEPRECATED
    assert 'exabgp run' in printed.err


@pytest.mark.parametrize('daemon_pipe', [f'{SUMMARY_5X}\n{ROW_5X}\ndone\n'.encode()], indirect=True)
def test_the_deprecation_comes_first_for_who_merges_the_two_outputs(daemon_pipe: list[bytes], tmp_path: Path) -> None:
    # after the table it has as many words as a row, and would be read as a peer
    merged = tmp_path / 'merged'
    with merged.open('w') as both, patch.object(sys, 'stdout', both), patch.object(sys, 'stderr', both):
        assert _status(['show', 'neighbor', 'summary']) == 0
    assert merged.read_text() == f'{exabgpcli.DEPRECATED}{SUMMARY_5X}\n{ROW_5X}\n'
    assert not exabgpcli.DEPRECATED.startswith('Peer')


@pytest.mark.parametrize('daemon_pipe', [b'done\n'], indirect=True)
def test_an_expanded_command_is_echoed(daemon_pipe: list[bytes], capsys: pytest.CaptureFixture[str]) -> None:
    assert _status(['s', 'n', 's']) == 0
    assert daemon_pipe == [b'text show neighbor summary\n']
    assert capsys.readouterr().out == 'command: show neighbor summary\n'


@pytest.mark.parametrize('daemon_pipe', [b'error\n'], indirect=True)
def test_a_refused_command_exits_0_as_it_did(daemon_pipe: list[bytes], capsys: pytest.CaptureFixture[str]) -> None:
    assert _status(['nonsense']) == 0
    assert 'ExaBGP returns an error' in capsys.readouterr().err


@pytest.mark.parametrize('daemon_pipe', [b'done\n'], indirect=True)
def test_no_command_asks_for_help(daemon_pipe: list[bytes]) -> None:
    assert _status([]) == 0
    assert daemon_pipe == [b'text help\n']


def test_the_unix_socket_is_used_when_there_is_no_pipe(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # mkdtemp and not tmp_path: a unix socket path must fit in about a hundred bytes
    directory = tempfile.mkdtemp()
    path = os.path.join(directory, f'{getenv().api.socketname}.sock')
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    server.settimeout(ANSWER_TIMEOUT)
    received: list[bytes] = []

    def serve() -> None:
        connection, _ = server.accept()
        with connection:
            received.append(connection.recv(COMMAND_READ_SIZE))
            connection.sendall(b'exabgp 6.0.0\ndone\n')

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    monkeypatch.setenv('exabgp_api_socketpath', path)
    monkeypatch.delenv('exabgp_cli_socket', raising=False)
    monkeypatch.delenv('exabgp_cli_transport', raising=False)
    try:
        with patch.object(COMMAND, 'named_pipe', return_value=['/run/', '/var/run/']):
            assert _status(['version']) == 0
    finally:
        serving.join(ANSWER_TIMEOUT)
        server.close()
        shutil.rmtree(directory)
    assert received == [b'text version\n']
    assert capsys.readouterr().out == 'exabgp 6.0.0\n'


def test_no_daemon_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('exabgp_cli_transport', 'pipe')
    with patch.object(TRANSPORT, 'named_pipe', return_value=['/run/', '/var/run/']):
        assert _status(['show', 'neighbor', 'summary']) == 1


def test_the_root_option_of_4_2_is_refused_with_what_replaced_it(capsys: pytest.CaptureFixture[str]) -> None:
    # nothing is patched, so this one runs the command as it was built
    with pytest.raises(SystemExit) as exited:
        exabgpcli.main(['--root', '/opt/exabgp', 'version'])
    assert exited.value.code == 2
    assert 'EXABGP_ROOT' in capsys.readouterr().err


# ============================================================================= the daemon


class CliDaemon(Daemon):
    """A daemon whose helper is the one ExaBGP runs for its own command line."""

    def __init__(self) -> None:
        super().__init__()
        self.cli = PipedHelper()
        processes = self.reactor.processes
        processes._process[CLI] = self.cli  # type: ignore[assignment]
        processes._configuration[CLI] = {'encoder': 'text'}
        processes._select_encoder(CLI, {'encoder': 'text'})
        processes._ackjson[CLI] = False
        processes._ack[CLI] = True

    def ask(self, command: str) -> list[str]:
        """Write `command` as the command line does, and return what it reads."""
        self.reactor.api.process(self.reactor, CLI, command)
        self.send('# nothing, so what the command scheduled is run')
        return self.cli.lines()

    def close(self) -> None:
        super().close()
        self.cli.close()


@pytest.fixture
def daemon() -> Iterator[CliDaemon]:
    running = CliDaemon()
    yield running
    running.close()


def _state_as_wanguard_reads_it(line: str) -> str:
    """WANbgp splits on blanks, keeps the lines of 6 to 8 words and takes the third from the end."""
    words = line.split()
    assert 6 <= len(words) <= 8
    return words[-3]


def test_a_command_asking_for_text_is_answered_the_table_of_5_0(daemon: CliDaemon) -> None:
    daemon.establish(FIRST)
    header, *rows, done = daemon.ask(f'{TEXT_PREFIX}show neighbor summary')
    assert header == SUMMARY_5X
    assert [(row.split()[0], _state_as_wanguard_reads_it(row)) for row in rows] == [
        (FIRST, 'established'),
        (SECOND, 'idle'),
    ]
    assert done == 'done'


def test_the_next_command_is_answered_in_json_again(daemon: CliDaemon) -> None:
    # one helper serves every client: asking for text must not outlive the command
    daemon.ask(f'{TEXT_PREFIX}show neighbor summary')
    shown, done = daemon.ask('show neighbor summary')
    assert [entry['peer']['address'] for entry in json.loads(shown)] == [FIRST, SECOND]
    assert done == 'done'


def test_a_text_command_ending_in_json_is_answered_in_json(daemon: CliDaemon) -> None:
    shown, _ = daemon.ask(f'{TEXT_PREFIX}show neighbor json')
    assert [entry['peer']['address'] for entry in json.loads(shown)] == [FIRST, SECOND]


def test_a_route_asked_for_in_text_is_announced(daemon: CliDaemon) -> None:
    assert daemon.ask(f'{TEXT_PREFIX}announce route 10.0.0.0/24 next-hop 1.2.3.4') == ['done']
    assert daemon.announced(FIRST) == ['10.0.0.0/24']


def test_the_helper_of_an_operator_can_not_ask_for_text(daemon: CliDaemon) -> None:
    assert daemon.send(f'{TEXT_PREFIX}show neighbor summary')[-1] == 'error'
    assert HELPER != CLI
