"""api/__init__.py

API command processing.

Created by Thomas Mangin on 2009-08-25.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from exabgp.reactor.loop import Reactor

from exabgp.bgp.message import Operational
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.configuration.cli_process import API_PREFIX, TEXT_PREFIX
from exabgp.configuration.configuration import Configuration
from exabgp.configuration.grammar.read import read_operational
from exabgp.logger import lazyexc, lazymsg, log
from exabgp.protocol.family import AFI, SAFI, Family
from exabgp.reactor.api.dispatch import NoMatchingPeers, UnknownCommand
from exabgp.reactor.api.dispatch.common import Handler
from exabgp.reactor.api.dispatch.version import API_AUTO, API_V6, dispatch_for
from exabgp.reactor.api.tokeniser import formated
from exabgp.rib.route import Route
from exabgp.util.isolated import isolated_async

# API command parsing constants
API_REFRESH_TOKEN_COUNT = 2  # Refresh command requires 2 tokens (AFI and SAFI)
API_EOR_TOKEN_COUNT = 2  # EOR command requires 2 tokens (AFI and SAFI)
# the kinds of announce and withdraw a group applies (group._parse_routes)
GROUPED_ROUTES = frozenset({'route', 'ipv4', 'ipv6', 'flow', 'vpls', 'attribute', 'attributes'})
# the kinds of announce and withdraw which are not routes, applied at once inside a group too
SENT_AS_THEY_COME = frozenset({'eor', 'route-refresh', 'operational', 'watchdog'})

# ======================================================================= Parser
#


class API:
    def __init__(self, reactor: Reactor) -> None:
        self.reactor: Reactor = reactor
        self.configuration: Configuration = Configuration([])

    def log_message(self, message: str, level: str = 'INFO') -> None:
        log.info(lazymsg('api.message content={message}', message=message), 'processes', level)

    def log_failure(self, message: str, level: str = 'ERR') -> None:
        error = str(self.configuration.error)
        report = f'{message}\nreason: {error}' if error else message
        log.error(lazymsg('api.failure report={report}', report=report), 'processes', level)

    def log_exception(self, message: str, exc: BaseException, level: str = 'ERR') -> None:
        """Log a failure with full traceback when debug mode (-d) is enabled."""
        error = str(self.configuration.error)
        report = f'{message}\nreason: {error}' if error else message
        log.error(lazyexc('api.failure report={report} error={exc}', exc, report=report), 'processes', level)

    def answering(self, reactor: Reactor, service: str, failed: str = 'Unexpected error') -> isolated_async:
        """The guard of a command: what fails unhandled is logged, and answered to its helper."""

        async def report(exc: Exception) -> None:
            message = f'{failed}: {type(exc).__name__}: {exc!s}'
            self.log_exception(message, exc)
            await reactor.processes.answer_error(service, message)

        return isolated_async(report)

    @staticmethod
    def _answers_in_json(api_version: int, command: str) -> bool:
        """v6 answers in JSON; v4, and a helper still undecided, only when the command ends in `json`."""
        if api_version == API_V6:
            return True
        words = command.split()
        return words[-1] == 'json' if words else False

    def _command_and_format(self, reactor: Reactor, service: str, command: str) -> tuple[str, bool]:
        """The command to dispatch, and whether it is answered in JSON.

        ExaBGP's own CLI helper is answered in v6 JSON, but for a command starting with `text`,
        which `exabgpcli` sends: it is answered as 5.x did. It is said with each command, as one
        helper relays those of every client, and before it, as what follows may be a route.
        """
        if service.startswith(API_PREFIX) and command.startswith(TEXT_PREFIX):
            command = command[len(TEXT_PREFIX) :].strip()
            return command, self._answers_in_json(API_AUTO, command)
        api_version = reactor.processes.detect_api_version(service, command)
        return command, self._answers_in_json(api_version, command)

    @staticmethod
    def _waits_for_group_end(command: str) -> bool:
        """Whether an API 4 line with no selector, read inside a group, is held for the group to apply."""
        words = command.lower().split(None, 2)
        if not words or not words[0].startswith(('announce', 'withdraw')):
            return False
        # not a route, so not something a group can apply: held, it was answered done, never
        # sent, and failed the group at its end
        return len(words) < 2 or words[1] not in SENT_AS_THEY_COME

    def _held_by_group(
        self, reactor: Reactor, service: str, handler: Handler, peers: list[str], remaining: str, use_json: bool
    ) -> bool:
        """Hold `peer|neighbor <selector> announce|withdraw <route> ...` for the group it is written in.

        The API 4 lines which start with announce or withdraw are held before they are
        dispatched. A line starting with a selector is only known for one once dispatched,
        which also gives the peers named: without this, it was applied at once, before the
        lines written ahead of it.
        """
        from exabgp.reactor.api.command import announce as announce_cmd
        from exabgp.reactor.api.command import group as group_cmd

        if not group_cmd.is_grouping(service):
            return False
        if handler is announce_cmd.v6_announce:
            action = 'announce'
        elif handler is announce_cmd.v6_withdraw:
            action = 'withdraw'
        elif handler in announce_cmd.API_4_ROUTE_HANDLERS:
            # only `neighbor <selector> ...` is dispatched to them, the action still in front
            action, _, remaining = remaining.partition(' ')
        else:
            return False
        # what a group applies is routes: an EOR or a route-refresh is sent as it comes
        words = remaining.split()
        if not words or words[0] not in GROUPED_ROUTES:
            return False
        group_cmd.group_add_command(self, reactor, service, peers, f'{action} {remaining}', use_json)
        return True

    def process(self, reactor: Reactor, service: str, command: str) -> bool:
        """Process an API command (sync version).

        Uses parallel v4/v6 dispatchers based on API version setting.
        """
        from exabgp.reactor.api.command import group as group_cmd

        command, use_json = self._command_and_format(reactor, service, command)

        # Check if we're in group mode and this is an announce/withdraw command
        if group_cmd.is_grouping(service) and self._waits_for_group_end(command):
            # For multi-line groups, we use all peers (selector was on group start)
            peers = list(reactor.peers(service))
            group_cmd.group_add_command(self, reactor, service, peers, command, use_json)
            return True

        try:
            handler, peers, remaining = dispatch_for(
                reactor.processes.dispatch_version(service), command, reactor, service
            )
            if self._held_by_group(reactor, service, handler, peers, remaining, use_json):
                return True
            return handler(self, reactor, service, peers, remaining, use_json)
        except UnknownCommand:
            log.warning(lazymsg('api.command.unknown command={command}', command=command), 'api')
            reactor.processes.answer_error_sync(service)
            return False
        except NoMatchingPeers:
            log.warning(lazymsg('api.command.no_peers command={command}', command=command), 'api')
            reactor.processes.answer_error_sync(service)
            return False

    async def process_async(self, reactor: Reactor, service: str, command: str) -> bool:
        """Process an API command (async version).

        Uses parallel v4/v6 dispatchers based on API version setting.
        After calling the handler, flush any queued writes immediately.
        """
        from exabgp.reactor.api.command import group as group_cmd

        command, use_json = self._command_and_format(reactor, service, command)

        # Check if we're in group mode and this is an announce/withdraw command
        if group_cmd.is_grouping(service) and self._waits_for_group_end(command):
            # For multi-line groups, we use all peers (selector was on group start)
            peers = list(reactor.peers(service))
            group_cmd.group_add_command(self, reactor, service, peers, command, use_json)
            await reactor.processes.flush_write_queue()
            return True

        try:
            handler, peers, remaining = dispatch_for(
                reactor.processes.dispatch_version(service), command, reactor, service
            )
            if self._held_by_group(reactor, service, handler, peers, remaining, use_json):
                await reactor.processes.flush_write_queue()
                return True
            result = handler(self, reactor, service, peers, remaining, use_json)
            # Flush any queued writes immediately
            await reactor.processes.flush_write_queue()
            return bool(result)
        except UnknownCommand:
            log.warning(lazymsg('api.command.unknown command={command}', command=command), 'api')
            reactor.processes.answer_error_sync(service)
            await reactor.processes.flush_write_queue()
            return False
        except NoMatchingPeers:
            log.warning(lazymsg('api.command.no_peers command={command}', command=command), 'api')
            reactor.processes.answer_error_sync(service)
            await reactor.processes.flush_write_queue()
            return False

    def api_route(self, command: str, action: str = '') -> list[Route]:
        if action:
            # Clean format: command is "route 10.0.0.0/24 ...", action passed separately
            # partial() expects line to include "route ..." so use command as-is
            line = command
        else:
            # Legacy format: command is "announce route 10.0.0.0/24 ..."
            action, line = command.split(' ', 1)

        if not self.configuration.partial('static', line, action):
            return []

        if self.configuration.open_sections:
            return []

        return self.configuration.pop_routes()

    def api_announce_v4(self, command: str, action: str = '') -> list[Route]:
        if action:
            # Clean format: command is "ipv4 unicast ...", action passed separately
            _, line = command.split(' ', 1)
        else:
            # Legacy format: command is "announce ipv4 unicast ..."
            action, line = command.split(' ', 1)
            _, line = line.split(' ', 1)

        if not self.configuration.partial('ipv4', line, action):
            return []

        if self.configuration.open_sections:
            return []

        return self.configuration.pop_routes()

    def api_announce_v6(self, command: str, action: str = '') -> list[Route]:
        if action:
            # Clean format: command is "ipv6 unicast ...", action passed separately
            _, line = command.split(' ', 1)
        else:
            # Legacy format: command is "announce ipv6 unicast ..."
            action, line = command.split(' ', 1)
            _, line = line.split(' ', 1)

        if not self.configuration.partial('ipv6', line, action):
            return []

        if self.configuration.open_sections:
            return []

        return self.configuration.pop_routes()

    def api_flow(self, command: str, action: str = '') -> list[Route]:
        if action:
            # Clean format: command is "flow match ...", action passed separately
            _, line = command.split(' ', 1)
        else:
            # Legacy format: command is "announce flow match ..."
            action, _, line = command.split(' ', 2)

        if not self.configuration.partial('flow', line, action):
            return []

        if self.configuration.open_sections:
            return []

        return self.configuration.pop_routes()

    def api_vpls(self, command: str, action: str = '') -> list[Route]:
        if action:
            # Clean format: command is "vpls ...", action passed separately
            # partial() expects line to include "vpls ..." so use command as-is
            line = command
        else:
            # Legacy format: command is "announce vpls ..."
            action, line = command.split(' ', 1)

        if not self.configuration.partial('l2vpn', line, action):
            return []

        return self.configuration.pop_routes()

    def api_attributes(self, command: str, peers: list[str], action: str = '') -> list[Route]:
        if action:
            # Clean format: command is "attribute ...", action passed separately
            # partial() expects line to include "attribute ..." so use command as-is
            line = command
        else:
            # Legacy format: command is "announce attribute ..."
            action, line = command.split(' ', 1)

        if not self.configuration.partial('static', line, action):
            return []

        if self.configuration.open_sections:
            return []

        return self.configuration.pop_routes()

    def api_refresh(self, command: str, action: str = '') -> list[RouteRefresh] | None:
        if action:
            # Clean format: command is "route-refresh ipv4 unicast", action passed separately
            tokens = formated(command).split(' ')[1:]  # skip "route-refresh"
        else:
            # Legacy format: command is "announce route-refresh ipv4 unicast"
            tokens = formated(command).split(' ')[2:]  # skip "announce route-refresh"
        if len(tokens) != API_REFRESH_TOKEN_COUNT:
            return None
        afi = AFI.from_name(tokens.pop(0))
        safi = SAFI.from_name(tokens.pop(0))
        if afi is None or safi is None:
            return None
        return [RouteRefresh.make_route_refresh(afi, safi)]

    def api_eor(self, command: str, action: str = '') -> bool | Family:
        if action:
            # Clean format: command is "eor [ipv4 unicast]", action passed separately
            tokens = formated(command).split(' ')[1:]  # skip "eor"
        else:
            # Legacy format: command is "announce eor [ipv4 unicast]"
            tokens = formated(command).split(' ')[2:]  # skip "announce eor"
        number = len(tokens)

        if not number:
            return Family(AFI.ipv4, SAFI.unicast)

        if number != API_EOR_TOKEN_COUNT:
            return False

        afi = AFI.from_string(tokens[0])
        if afi == AFI.undefined:
            return False

        safi = SAFI.from_string(tokens[1])
        if safi == SAFI.undefined:
            return False

        return Family(afi, safi)

    def api_operational(self, command: str, action: str = '') -> bool | Operational | None:
        tokens = formated(command).split(' ')

        if action:
            # Clean format: command is "operational asm ...", action passed separately
            op = tokens[0].lower()
            what = tokens[1].lower()
            rest = tokens[2:]
        else:
            # Legacy format: command is "announce operational asm ..."
            op = tokens[1].lower()
            what = tokens[2].lower()
            rest = tokens[3:]

        if op != 'operational':
            return False

        # None or a class
        message: Operational | None = read_operational(what, rest)
        return message
