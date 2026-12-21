from __future__ import annotations

import logging
import os
import sys
import time
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from exabgp.environment.config import Environment

from exabgp.logger.format import FormatterFunc
from exabgp.logger.format import formater as get_formater
from exabgp.logger.handler import _get_syslog_address, get_logger, remote_syslog_address


def echo(message: str, source: str, level: str, timestamp: time.struct_time) -> str:
    """Fallback formatter that just returns the message unchanged"""
    return message


class option:
    logger: ClassVar[logging.Logger | None] = None
    # Formatter function - either a proper formatter or the echo fallback
    formater: ClassVar[FormatterFunc] = echo

    short: ClassVar[bool] = False
    level: ClassVar[str] = 'WARNING'
    logit: ClassVar[dict[str, bool]] = {}

    pid: ClassVar[int]  # Set in load()
    cwd: ClassVar[str] = ''

    # where the log should go, stdout, stderr, file, syslog, ...
    destination: ClassVar[str] = ''

    # Runtime configuration - which log sources are enabled based on environment
    # Initialized with defaults, updated by load()
    option: ClassVar[dict[str, bool]] = {
        'pdb': False,
        'reactor': False,
        'daemon': False,
        'processes': False,
        'configuration': False,
        'network': False,
        'statistics': False,
        'wire': False,
        'message': False,
        'rib': False,
        'timer': False,
        'routes': False,
        'parser': False,
        'startup': False,
        'cli': False,
        'api': False,
    }

    # Static defaults (kept for reference, not used by log_enabled)
    enabled: ClassVar[dict[str, bool]] = {
        'pdb': False,
        'reactor': False,
        'daemon': False,
        'processes': False,
        'configuration': False,
        'network': False,
        'statistics': False,
        'wire': False,
        'message': False,
        'rib': False,
        'timer': False,
        'routes': False,
        'parser': False,
        # Additional categories
        'startup': False,
        'cli': False,
        'api': False,
    }

    @classmethod
    def _set_level(cls, level: str) -> None:
        cls.level = level

        levels = 'FATAL CRITICAL ERROR WARNING INFO DEBUG NOTSET'
        index = levels.index(level)
        for name in levels.split():
            cls.logit[name] = levels.index(name) <= index

    @classmethod
    def log_enabled(cls, source: str, level: str) -> bool:
        return cls.option.get(source, True) and cls.logit.get(level, False)

    @classmethod
    def load(cls, env: Environment) -> None:
        cls.pid = os.getpid()
        cls.cwd = os.getcwd()

        cls.short = env.log.short

        cls._set_level(env.log.level)

        cls.option = {
            'pdb': env.debug.pdb,
            'reactor': env.log.enable and (env.log.all or env.log.reactor),
            'daemon': env.log.enable and (env.log.all or env.log.daemon),
            'processes': env.log.enable and (env.log.all or env.log.processes),
            'configuration': env.log.enable and (env.log.all or env.log.configuration),
            'network': env.log.enable and (env.log.all or env.log.network),
            'statistics': env.log.enable and (env.log.all or env.log.statistics),
            'wire': env.log.enable and (env.log.all or env.log.packets),
            'message': env.log.enable and (env.log.all or env.log.message),
            'rib': env.log.enable and (env.log.all or env.log.rib),
            'timer': env.log.enable and (env.log.all or env.log.timers),
            'routes': env.log.enable and (env.log.all or env.log.routes),
            'parser': env.log.enable and (env.log.all or env.log.parser),
            # Additional categories - always enabled when logging enabled
            'startup': env.log.enable,
            'cli': env.log.enable,
            'api': env.log.enable,
        }

        destination = env.log.destination

        if destination in ('stdout', 'stderr', 'syslog') or destination.startswith('host:'):
            cls.destination = destination
        elif destination.startswith('file:'):
            cls.destination = destination[5:]
        elif destination.startswith(('/', '~')):
            cls.destination = os.path.expanduser(destination)
        else:
            sys.stderr.write(
                f'warning: invalid log destination {destination!r}, '
                f'expected stdout, stderr, syslog, or an absolute file path; '
                f'falling back to stdout\n'
            )
            cls.destination = 'stdout'

    @classmethod
    def setup(cls, env: Environment) -> None:
        cls.load(env)

        # the time is used as we will need to re-init the logger once
        # we have dropped root privileges so that any permission issues
        # can be noticed at start time (and not once we try to rotate file for example)
        now = str(time.time())

        if cls.destination == 'stdout':
            cls.logger = get_logger(
                f'ExaBGP stdout {now}',
                format='%(message)s',
                stream=sys.stderr,
                level=cls.level,
            )
            fmt = get_formater(env.log.short, 'stdout')
            cls.formater = fmt if fmt else echo
            return

        if cls.destination == 'stderr':
            cls.logger = get_logger(
                f'ExaBGP stderr {now}',
                format='%(message)s',
                stream=sys.stderr,
                level=cls.level,
            )
            fmt = get_formater(env.log.short, 'stderr')
            cls.formater = fmt if fmt else echo
            return

        if cls.destination == 'syslog':
            cls.logger = get_logger(
                f'ExaBGP syslog {now}',
                format='%(message)s',
                address=_get_syslog_address(),
                level=cls.level,
            )
            fmt = get_formater(env.log.short, 'syslog')
            cls.formater = fmt if fmt else echo
            return

        if cls.destination.startswith('host:'):
            cls._setup_remote_syslog(env, now)
            return

        # anything else is treated as a file path
        filename = os.path.realpath(os.path.normpath(os.path.join(cls.cwd, cls.destination)))
        try:
            cls.logger = get_logger(
                f'ExaBGP file {now}',
                format='%(message)s',
                filename=filename,
                level=cls.level,
            )
        # dictConfig reports a handler it could not build as ValueError, the OSError being its cause
        except (OSError, ValueError) as exc:
            reason = exc.__cause__ or exc
            sys.stderr.write(f'warning: could not open log file {filename!r}: {reason}; falling back to stdout\n')
            cls.destination = 'stdout'
            cls.logger = get_logger(
                f'ExaBGP stdout {now}',
                format='%(message)s',
                stream=sys.stderr,
                level=cls.level,
            )
            fmt = get_formater(env.log.short, 'stdout')
            cls.formater = fmt if fmt else echo
            return
        fmt = get_formater(env.log.short, 'file')
        cls.formater = fmt if fmt else echo

    @classmethod
    def _setup_remote_syslog(cls, env: Environment, now: str) -> None:
        """host:<addr>[:<port>] logs to a remote syslog server over UDP, not to a local file."""
        try:
            address = remote_syslog_address(cls.destination[len('host:') :])
            # dictConfig reports a handler it could not build (an unresolvable host) as ValueError
            cls.logger = get_logger(f'ExaBGP syslog {now}', format='%(message)s', address=address, level=cls.level)
        except ValueError as exc:
            sys.stderr.write(f'warning: could not log to {cls.destination!r}: {exc}; falling back to stdout\n')
            cls.destination = 'stdout'
            cls.logger = get_logger(f'ExaBGP stdout {now}', format='%(message)s', stream=sys.stderr, level=cls.level)
            fmt = get_formater(env.log.short, 'stdout')
            cls.formater = fmt if fmt else echo
            return
        fmt = get_formater(env.log.short, 'syslog')
        cls.formater = fmt if fmt else echo
