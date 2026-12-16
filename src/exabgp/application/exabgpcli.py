"""exabgpcli.py

The command line of ExaBGP 4.2, for the programs which still run it: the arguments are one
command, and what it answers is printed as the text 4.2 and 5.0 printed.

It is what exabgp does when it is run by that name, so a symbolic link to the program, to the
zipapp or to the one-file binary is all it takes. No package installs that link: it is
deprecated, so who still needs it asks for it, with `exabgp shell install exabgpcli`.

Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys

from exabgp.application.pipe import named_pipe
from exabgp.application.run import cmdline_pipe, cmdline_socket
from exabgp.application.shortcuts import CommandShortcuts
from exabgp.configuration.cli_process import TEXT_PREFIX
from exabgp.environment import ROOT, getenv
from exabgp.environment import base as environment

NAME = 'exabgpcli'

# on stderr and before the answer: what runs this parses stdout, and even where both go to the
# same place, Wanguard skips what comes before the header of the table
DEPRECATED = 'warning: exabgpcli is deprecated, use "exabgp run", which answers in JSON\n'


def is_invoked_as(program: str) -> bool:
    """Whether this is the name the program was run by, argv[0]."""
    return os.path.basename(program) == NAME


def _program() -> str:
    """The path of the program being run, not followed: it may be a link to its current version."""
    program = sys.argv[0]
    if not os.path.dirname(program):
        program = shutil.which(program) or program
    return os.path.abspath(program)


def _refused(reason: str) -> int:
    sys.stderr.write(f'error: {reason}\n')
    return 1


def _is_link_to(link: str, program: str) -> bool:
    return os.path.islink(link) and os.path.realpath(link) == os.path.realpath(program)


def install(directory: str | None) -> int:
    """Link the name to the program, in `directory` or next to it. A file of the name is never replaced."""
    program = _program()
    folder = os.path.abspath(directory or os.path.dirname(program))
    link = os.path.join(folder, NAME)
    if not os.access(program, os.X_OK):
        # `python3 exabgp.pyz` does not need the bit, what runs a link to it does
        return _refused(f'{program} is not executable, and a link to it would not be: chmod +x it first')
    if _is_link_to(link, program):
        sys.stdout.write(f'{link} is already installed\n')
        return 0
    if os.path.lexists(link):
        return _refused(f'{link} exists and is not a link to {program}, it was left as it is')
    try:
        # relative in its own directory, which can then be moved
        os.symlink(os.path.basename(program) if folder == os.path.dirname(program) else program, link)
    except OSError as exc:
        return _refused(f'could not create {link}: {exc.strerror}')
    sys.stdout.write(f'installed {link}, which is deprecated: use "exabgp run" in anything new\n')
    return 0


def uninstall(directory: str | None) -> int:
    """Remove the link `install` made, and nothing else of that name."""
    program = _program()
    link = os.path.join(os.path.abspath(directory or os.path.dirname(program)), NAME)
    if not os.path.lexists(link):
        sys.stdout.write(f'{link} is not installed\n')
        return 0
    if not _is_link_to(link, program):
        return _refused(f'{link} is not a link to {program}, it was left as it is')
    try:
        os.unlink(link)
    except OSError as exc:
        return _refused(f'could not remove {link}: {exc.strerror}')
    sys.stdout.write(f'removed {link}\n')
    return 0


def expand(command: str) -> str:
    """The command with its abbreviations written out, those 5.0 took included."""
    return CommandShortcuts.expand_shortcuts(command, long_prefix=True)


def _arguments() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=NAME,
        description='Send one command to a running ExaBGP, and print its answer as text (deprecated)',
        epilog='"exabgp run" answers in JSON, and "exabgp cli" is interactive',
        allow_abbrev=False,
    )
    parser.add_argument('-e', '--env', metavar='FILE', help='environment configuration file')
    parser.add_argument('-f', '--root', metavar='ROOT', help=argparse.SUPPRESS)
    parser.add_argument('--pipename', metavar='NAME', help='name of the pipe')
    parser.add_argument('command', nargs='*', help='command to run, "help" lists them')
    return parser


def _uses_pipe(pipename: str) -> bool:
    """Whether to write to the named pipes rather than to the Unix socket.

    4.2 only had the pipes, and a packager opens them to the users who may control ExaBGP,
    where the socket is for the user running it: they are used whenever they are there.
    """
    transport = os.environ.get('exabgp_cli_transport', '').lower()
    if transport in ('pipe', 'socket'):
        return transport == 'pipe'
    return len(named_pipe(ROOT, pipename)) == 1


def main(words: list[str]) -> None:
    """Send the command `words` are, print its answer, and exit.

    The exit code is the one of 4.2 and 5.0: 0 once the command was sent, refused or not, and
    1 when there is no ExaBGP to send it to.
    """
    parser = _arguments()
    options = parser.parse_args(words)
    if options.root is not None:
        parser.error('--root is not supported any more, set EXABGP_ROOT in the environment')
    if options.env is not None:
        environment.ENVFILE = options.env

    sys.stderr.write(DEPRECATED)
    sys.stderr.flush()

    typed = ' '.join(options.command)
    if not typed:
        sys.stdout.write('no command provided, sending "help"\n')
        typed = 'help'

    command = expand(typed)
    if command != typed:
        sys.stdout.write(f'command: {command}\n')
    sys.stdout.flush()

    api = getenv().api
    pipename = options.pipename or api.pipename
    try:
        if _uses_pipe(pipename):
            cmdline_pipe(pipename, f'{TEXT_PREFIX}{command}', exit_on_completion=False)
        else:
            cmdline_socket(api.socketname, f'{TEXT_PREFIX}{command}', exit_on_completion=False)
    except RuntimeError:
        # what went wrong was printed where it was found
        sys.exit(1)
    sys.exit(0)


if __name__ == '__main__':
    # what bin/exabgpcli runs, from a checkout
    main(sys.argv[1:])
