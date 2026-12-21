"""line/rib.py

Created by Thomas Mangin on 2017-07-01.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from exabgp.bgp.message.update.nlri.evpn.nlri import EVPN
from exabgp.bgp.message.update.nlri.flow import Flow
from exabgp.bgp.message.update.nlri.inet import INET
from exabgp.bgp.message.update.nlri.nlri import NLRI
from exabgp.bgp.message.update.nlri.vpls import VPLS
from exabgp.bgp.neighbor import NeighborTemplate
from exabgp.environment import getenv
from exabgp.reactor.api.response.json import api_family
from exabgp.util.intvalue import json_number

if TYPE_CHECKING:
    from exabgp.reactor.api import API
    from exabgp.reactor.loop import Reactor


def register_rib() -> None:
    pass


# the words of `rib show|flush|clear <direction> [neighbor] [<ip>] [options]` which are not
# the address of the neighbor the command is about; `routes` and `static` were always taken
# as meaning every neighbor
_RIB_WORDS = frozenset(
    {'in', 'out', 'extensive', 'inet', 'flow', 'l2vpn', 'json', 'text', 'neighbor', 'routes', 'static'}
)


def _named_address(words: list[str]) -> str:
    """The address of the neighbor a rib command names, or '' when it names none."""
    named = [word for word in words if word not in _RIB_WORDS]
    return named[0] if named else ''


def _of_address(reactor: Reactor, peers: list[str], address: str) -> list[str]:
    """The peers whose peer address is `address`, every one of them when it is ''.

    The address is compared with the address of each peer: looked for in the name of the
    peer instead, `neighbor 10.0.0.1` matched `neighbor 10.0.0.10` as well.
    """
    return [peer for peer in peers if not address or reactor.neighbor_ip(peer) == address]


def _show_adjrib_callback(
    reactor: Reactor,
    service: str,
    address: str,
    route_type: tuple[type[NLRI], ...],
    advertised: bool,
    rib_name: str,
    extensive: bool,
    use_json: bool,
) -> Any:
    def to_text(key: str, changes: list[Any]) -> None:
        for change in changes:
            if not isinstance(change.nlri, route_type):
                # log something about this drop?
                continue

            neighbor = reactor.neighbor_name(key) if extensive else reactor.neighbor_ip(key)
            afi, safi = api_family(change.nlri)
            family = f'{afi} {safi}'
            details = change.extensive() if extensive else str(change.nlri)
            msg = f'{neighbor} {family} {details}'
            reactor.processes.write(service, msg)

    def to_json(key: str, changes: list[Any]) -> None:
        jason: dict[str, dict[str, Any]] = {}
        neighbor = reactor.neighbor(key)
        neighbor_ip = reactor.neighbor_ip(key)
        routes = jason.setdefault(neighbor_ip, {'routes': []})['routes']

        if extensive and neighbor is not None:
            jason[neighbor_ip].update(NeighborTemplate.formated_dict(reactor.neighbor_cli_data(key)))

        for change in changes:
            if not isinstance(change.nlri, route_type):
                # log something about this drop?
                continue

            # After isinstance check, change.nlri is one of the route_type(s)
            nlri: Any = change.nlri
            afi, safi = api_family(nlri)
            route_entry: dict[str, Any] = {'family': f'{afi} {safi}'}
            if hasattr(nlri, 'cidr'):
                route_entry['prefix'] = str(nlri.cidr.prefix())
            else:
                route_entry['nlri'] = str(nlri)
            routes.append(route_entry)

        # one document for the chunk: written after each route, each document repeated the
        # routes of the chunk before it
        if routes:
            for line in json.dumps(jason, default=json_number).split('\n'):
                reactor.processes.write(service, line)

    async def callback() -> None:
        lines_per_yield = getenv().api.chunk
        # the environment refuses less (parsing.positive_integer): with none, no route is taken
        assert lines_per_yield >= 1, 'api.chunk is validated to be at least one'
        for key in _of_address(reactor, reactor.peers(), address):
            routes = reactor.neighor_rib(key, rib_name, advertised)
            while routes:
                extracted, routes = routes[:lines_per_yield], routes[lines_per_yield:]
                if use_json:
                    to_json(key, extracted)
                else:
                    to_text(key, extracted)
                await asyncio.sleep(0)  # Yield control after each chunk (matches original yield True)
        await reactor.processes.answer_done(service)

    return callback


def show_adj_rib(self: API, reactor: Reactor, service: str, peers: list[str], command: str, use_json: bool) -> bool:
    # command contains direction and options (e.g., "in extensive" or "out")
    words = command.split()
    extensive = 'extensive' in words

    # Get direction from first word
    rib = words[0] if words else ''
    if rib not in ('in', 'out'):
        reactor.processes.answer_error_sync(service)
        return False

    klass: tuple[type[NLRI], ...] = (NLRI,)

    if 'inet' in words:
        klass = (INET,)
    elif 'flow' in words:
        klass = (Flow,)
    elif 'l2vpn' in words:
        klass = (VPLS, EVPN)

    if 'json' in words:
        words.remove('json')
        use_json = True

    address = _named_address(words)
    callback = _show_adjrib_callback(reactor, service, address, klass, False, rib, extensive, use_json)
    reactor.asynchronous.schedule(service, command, callback())
    return True


def flush_adj_rib_out(
    self: API, reactor: Reactor, service: str, peers: list[str], command: str, use_json: bool
) -> bool:
    async def callback(self: API, peer_list: list[str]) -> None:
        peer_names = ', '.join(peer_list) if peer_list else 'all peers'
        self.log_message(f'flushing adjb-rib out for {peer_names}')
        for peer_name in peer_list:
            reactor.neighbor_rib_resend(peer_name)
            await asyncio.sleep(0)  # Yield control after each peer (matches original yield False)

        await reactor.processes.answer_done(service)

    try:
        peers = _of_address(reactor, peers, _named_address(command.split()))
        if not peers:
            self.log_failure(f'no neighbor matching the command : {command}', 'warning')
            reactor.processes.answer_error_sync(service)
            return False
        reactor.asynchronous.schedule(service, command, callback(self, peers))
        return True
    except ValueError:
        self.log_failure('issue parsing the command')
        reactor.processes.answer_error_sync(service)
        return False
    except IndexError:
        self.log_failure('issue parsing the command')
        reactor.processes.answer_error_sync(service)
        return False


def clear_adj_rib(self: API, reactor: Reactor, service: str, peers: list[str], command: str, use_json: bool) -> bool:
    async def callback(self: API, peer_list: list[str], direction: str) -> None:
        peer_names = ', '.join(peer_list) if peer_list else 'all peers'
        self.log_message(f'clearing adjb-rib-{direction} for {peer_names}')
        for peer_name in peer_list:
            if direction == 'out':
                reactor.configuration.release_announced_routes(peer_name)
                reactor.neighbor_rib_out_withdraw(peer_name)
            else:
                reactor.neighbor_rib_in_clear(peer_name)
            await asyncio.sleep(0)  # Yield control after each peer (matches original yield False)

        await reactor.processes.answer_done(service)

    try:
        peers = _of_address(reactor, peers, _named_address(command.split()))
        if not peers:
            self.log_failure(f'no neighbor matching the command : {command}', 'warning')
            reactor.processes.answer_error_sync(service)
            return False
        words = command.split()
        direction = 'in' if 'in' in words else 'out'
        reactor.asynchronous.schedule(service, command, callback(self, peers, direction))
        return True
    except ValueError:
        self.log_failure('issue parsing the command')
        reactor.processes.answer_error_sync(service)
        return False
    except IndexError:
        self.log_failure('issue parsing the command')
        reactor.processes.answer_error_sync(service)
        return False
