"""configuration.py

The configuration exabgp runs with: read from its files by the grammar (configuration/grammar),
and changed by the API commands.

Created by Thomas Mangin on 2009-08-25.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.configuration.cli_process import cli_processes
from exabgp.configuration.grammar.error import ConfigError
from exabgp.environment import getenv
from exabgp.logger import lazymsg, log
from exabgp.protocol.family import Family, FamilyTuple

if TYPE_CHECKING:
    from exabgp.bgp.message.operational import OperationalFamily
    from exabgp.bgp.neighbor import Neighbor
    from exabgp.configuration.settings import ConfigurationSettings
    from exabgp.rib.route import Route


def _sendable(name: str, neighbor: Neighbor, route: Route) -> bool:
    """Whether an API route goes to this neighbor, saying why not, or why it is unusual.

    RFC 4271 5.1.3: never to the peer whose address is the next-hop. The API refuses the
    route when that leaves no selected peer, so this is one peer of several: the others,
    whose traffic the route steers towards it, still get it. RFC 4271 5.1.2 has our AS
    first in the AS_PATH sent to an external peer; a path written otherwise is sent as
    written, on purpose, and the operator is told.
    """
    refused = neighbor.next_hop_is_the_peer(route)
    if refused:
        log.warning(
            lazymsg('route.skipped route={route} neighbor={n} reason={r}', route=route.nlri, n=name, r=refused),
            'configuration',
        )
        return False
    not_ours = neighbor.as_path_not_ours(route)
    if not_ours:
        log.warning(
            lazymsg('route.as_path.not_ours route={route} reason={r}', route=route.nlri, r=not_ours), 'configuration'
        )
    return True


def _withdrawable(neighbor: Neighbor, route: Route) -> Route:
    """The route to withdraw, `next-hop self` resolved when it can be, dropped when not.

    A withdrawal sends no next-hop: `withdraw route 2001:db8::/32 next-hop self` on an IPv4
    session raised TypeError resolving self, and the route stayed announced.
    """
    try:
        return neighbor.resolve_self(route)
    except TypeError:
        from exabgp.bgp.message.update.attribute import Attribute
        from exabgp.protocol.ip import IP
        from exabgp.rib.route import Route

        attributes = route.attributes.copy()
        if Attribute.CODE.NEXT_HOP in attributes:
            attributes.remove(Attribute.CODE.NEXT_HOP)
        return Route(route.nlri, attributes, nexthop=IP.NoNextHop)


class _Configuration:
    def __init__(self) -> None:
        self.processes: dict[str, Any] = {}
        self.neighbors: dict[str, Any] = {}
        # Global route store: index -> Route (shared across neighbors)
        self._routes: dict[bytes, Route] = {}
        # Neighbors holding each indexed route: index -> set of neighbor names
        self._route_peers: dict[bytes, set[str]] = {}

    def store_route(self, route: Route) -> bytes:
        """Store route in global store, incrementing refcount.

        Args:
            route: Route to store

        Returns:
            Route index (bytes)
        """
        index = route.index()
        if index in self._routes:
            # Route already exists, just increment refcount
            self._routes[index].ref_inc()
        else:
            # New route, add to store with refcount 1
            route.ref_inc()
            self._routes[index] = route
        return index

    def release_route(self, index: bytes) -> bool:
        """Release route reference, removing if refcount reaches zero.

        Args:
            index: Route index to release

        Returns:
            True if route was found and released, False otherwise
        """
        route = self._routes.get(index)
        if route is None:
            return False
        if route.ref_dec() <= 0:
            del self._routes[index]
            self._route_peers.pop(index, None)
        return True

    def release_route_peer(self, index: bytes, neighbor_name: str) -> bool:
        """Release a peer's reference to an indexed route if it holds one."""
        holders = self._route_peers.get(index)
        if holders is None or neighbor_name not in holders:
            return False
        holders.remove(neighbor_name)
        if not holders:
            del self._route_peers[index]
        self.release_route(index)
        return True

    def release_peer_routes(self, neighbor_name: str) -> None:
        """Release every indexed route reference held by a neighbor."""
        if not self._route_peers:
            return
        for index in [idx for idx, holders in self._route_peers.items() if neighbor_name in holders]:
            self.release_route_peer(index, neighbor_name)

    def release_announced_routes(self, neighbor_name: str) -> None:
        """Release the indexed routes a neighbor's adj-rib-out holds, which is about to be cleared.

        Not every one the neighbor has: a route its watchdog holds back is not announced, so
        the clear does not withdraw it.
        """
        neighbor = self.neighbors.get(neighbor_name)
        if not self._route_peers or neighbor is None:
            return
        for route in neighbor.rib.outgoing.cached_routes():
            self.release_route_peer(route.index(), neighbor_name)

    def _prune_route_peers(self) -> None:
        """Release indexed route references for removed neighbors or dropped families."""
        if not self._route_peers:
            return
        for index, holders in list(self._route_peers.items()):
            route = self._routes.get(index)
            family = route.nlri.family().afi_safi() if route is not None else None
            for neighbor_name in list(holders):
                neighbor = self.neighbors.get(neighbor_name)
                if neighbor is None or (family is not None and family not in neighbor.families()):
                    self.release_route_peer(index, neighbor_name)

    def get_route(self, index: bytes) -> Route | None:
        """Get route by index (O(1) lookup).

        Args:
            index: Route index

        Returns:
            Route if found, None otherwise
        """
        return self._routes.get(index)

    def _announce_route_peers(self, peers: list[str], route: Route, owner: str = '') -> list[str]:
        """Announce route to matching peers and return the names of peers that accepted it."""
        announced: list[str] = []
        peer_set = set(peers)
        for neighbor_name in self.neighbors:
            if neighbor_name in peer_set:
                neighbor = self.neighbors[neighbor_name]
                if route.nlri.family().afi_safi() in neighbor.families():
                    # resolve_self creates a copy with resolved nexthop
                    resolved = neighbor.resolve_self(route)
                    if _sendable(neighbor_name, neighbor, route):
                        # a route naming a watchdog is held by it, as a configured one is
                        neighbor.rib.outgoing.add_to_rib_watchdog(resolved, owner=owner)
                        announced.append(neighbor_name)
                else:
                    log.error(
                        lazymsg(
                            'route.family.unconfigured family={family} neighbor={neighbor}',
                            family=route.nlri.short(),
                            neighbor=neighbor_name,
                        ),
                        'configuration',
                    )
        return announced

    def announce_route(self, peers: list[str], route: Route, owner: str = '') -> bool:
        """Announce route to matching peers.

        Args:
            peers: List of peer names to announce to
            route: Route to announce
            owner: the API helper announcing it, whose death withdraws it

        Returns:
            True if route was announced to at least one peer
        """
        return bool(self._announce_route_peers(peers, route, owner))

    def withdraw_route(self, peers: list[str], route: Route) -> bool:
        """Withdraw route from matching peers.

        Args:
            peers: List of peer names to withdraw from
            route: Route to withdraw

        Returns:
            True if route was withdrawn from at least one peer
        """
        result = False
        peer_set = set(peers)
        index = route.index() if self._route_peers else b''
        for neighbor_name in self.neighbors:
            if neighbor_name in peer_set:
                neighbor = self.neighbors[neighbor_name]
                if route.nlri.family().afi_safi() in neighbor.families():
                    # resolve_self creates a copy with resolved nexthop
                    neighbor.rib.outgoing.del_from_rib(_withdrawable(neighbor, route))
                    if index:
                        self.release_route_peer(index, neighbor_name)
                    result = True
                else:
                    log.error(
                        lazymsg(
                            'route.family.unconfigured family={family} neighbor={neighbor}',
                            family=route.nlri.short(),
                            neighbor=neighbor_name,
                        ),
                        'configuration',
                    )
        return result

    def announce_route_indexed(self, peers: list[str], route: Route, owner: str = '') -> tuple[bytes, bool]:
        """Announce route and store in global index for API access.

        Args:
            peers: List of peer names to announce to
            route: Route to announce
            owner: the API helper announcing it, whose death withdraws it

        Returns:
            Tuple of (route_index, success) where success is True if
            route was announced to at least one peer
        """
        index = route.index()
        announced = self._announce_route_peers(peers, route, owner)
        if not announced:
            return index, False

        holders = self._route_peers.setdefault(index, set())
        for neighbor_name in announced:
            if neighbor_name not in holders:
                holders.add(neighbor_name)
                self.store_route(route)
        return index, True

    def withdraw_route_by_index(self, peers: list[str], index: bytes) -> bool:
        """Withdraw route by its index.

        Args:
            peers: List of peer names to withdraw from
            index: Route index (from announce_route_indexed or route.index())

        Returns:
            True if route was found and withdrawn from at least one peer
        """
        return self._withdraw_stored_index(peers, index) or self._withdraw_announced_index(peers, index)

    def _withdraw_announced_index(self, peers: list[str], index: bytes) -> bool:
        """Withdraw the route with this index from the peers announcing it, however it was given.

        `routes list` gives the index of every route of the adj-rib-out, those which were not
        announced by index included.
        """
        result = False
        peer_set = set(peers)
        for neighbor_name, neighbor in self.neighbors.items():
            if neighbor_name not in peer_set:
                continue
            route = neighbor.rib.outgoing.announced_at(index)
            if route is not None:
                neighbor.rib.outgoing.del_from_rib(_withdrawable(neighbor, route))
                result = True
        return result

    def _withdraw_stored_index(self, peers: list[str], index: bytes) -> bool:
        """Withdraw the route stored under this index from the peers it was announced to by index."""
        route = self.get_route(index)
        if route is None:
            return False

        holders = self._route_peers.get(index)
        peer_set = set(peers)
        # del_from_rib handles withdraws - no need to set action on route
        result = False
        for neighbor_name in self.neighbors:
            if neighbor_name in peer_set:
                if holders is not None and neighbor_name not in holders:
                    continue
                neighbor = self.neighbors[neighbor_name]
                if route.nlri.family().afi_safi() in neighbor.families():
                    neighbor.rib.outgoing.del_from_rib(_withdrawable(neighbor, route))
                    if holders is not None:
                        self.release_route_peer(index, neighbor_name)
                    else:
                        self.release_route(index)
                    result = True

        return result

    def inject_eor(self, peers: list[str], family: Family) -> bool:
        result = False
        for neighbor in self.neighbors:
            if neighbor in peers:
                result = True
                self.neighbors[neighbor].eor.append(family)
        return result

    def inject_operational(self, peers: list[str], operational: OperationalFamily) -> bool:
        result = True
        for neighbor in self.neighbors:
            if neighbor in peers:
                family = operational.family()
                if family in self.neighbors[neighbor].families():
                    if operational.NAME == 'ASM':
                        self.neighbors[neighbor].asm[family] = operational
                    self.neighbors[neighbor].messages.append(operational)
                else:
                    neighbor_err: str = neighbor
                    family_err = family

                    def _log_err(neighbor: str = neighbor_err, family: FamilyTuple = family_err) -> str:
                        return f'the route family {family} is not configured on neighbor {neighbor}'

                    log.error(_log_err, 'configuration')
                    result = False
        return result

    def inject_refresh(self, peers: list[str], refreshes: list[RouteRefresh]) -> bool:
        result = True
        for neighbor in self.neighbors:
            if neighbor in peers:
                for refresh in refreshes:
                    family = (refresh.afi, refresh.safi)
                    if family in self.neighbors[neighbor].families():
                        self.neighbors[neighbor].refresh.append(
                            RouteRefresh.make_route_refresh(refresh.afi, refresh.safi)
                        )
                    else:
                        family_err = family
                        neighbor_err: str = neighbor

                        def _log_refresh_err(family: FamilyTuple = family_err, neighbor: str = neighbor_err) -> str:
                            return f'the route family {family} is not configured on neighbor {neighbor}'

                        log.error(_log_refresh_err, 'configuration')
                        result = False
        return result


def api_error(neighbors: dict[str, Any], processes: dict[str, dict[str, Any]]) -> str:
    """Why the api blocks of the neighbors can not run, or nothing.

    An api naming a process which is not defined was accepted: what this said was ignored,
    and the neighbor told no program anything.
    """
    for neighbor in neighbors.values():
        peer = neighbor.session.peer_address
        named = neighbor.api.get('processes', [])
        matching = neighbor.api.get('processes-match', [])
        if named and matching:
            return f'neighbor {peer}: processes and processes-match can not both be given'
        for name in named:
            if not processes.get(name, {}).get('run'):
                return f"neighbor {peer}: the api names the process '{name}', which is not defined"
        defined = [name for name, process in processes.items() if process.get('run')]
        if matching and not any(re.match(pattern, name) for pattern in matching for name in defined):
            return f'neighbor {peer}: no process matches {" or ".join(repr(each) for each in matching)}'
    return ''


class ConfigurationError:
    """The last error of a reload or of an API command, as `str()` gives it."""

    def __init__(self) -> None:
        self.message = ''
        # the grammar's error, when it was one: it knows its position and the words expected
        self.grammar: ConfigError | None = None

    def set(self, message: str) -> bool:
        self.message = message
        self.grammar = None
        return False

    def raised(self, error: ConfigError) -> bool:
        self.message = str(error)
        self.grammar = error
        return False

    def clear(self) -> None:
        self.message = ''
        self.grammar = None

    def as_dict(self) -> dict[str, Any]:
        """The error for a program to read, with no position when it has none."""
        if self.grammar is not None:
            return self.grammar.as_dict()
        return ConfigError('', self.message).as_dict()

    def __str__(self) -> str:
        return self.message


class Configuration(_Configuration):
    def __init__(self, configurations: list[str], text: bool = False) -> None:
        _Configuration.__init__(self)
        self.api_encoder: str = getenv().api.encoder

        self._configurations: list[str] = configurations
        self._text: bool = text

        self.error = ConfigurationError()
        # the routes an API command read, until the API takes them
        self._command_routes: list[Route] = []
        # how many sections the last API command left open: its routes are then not used
        self.open_sections = 0
        self._previous_neighbors: dict[str, Any] = {}
        # what the configuration was made from, for serialise(): processes and neighbors are
        # changed once running (the API ones are added, a multi-session neighbor is split)
        self._settings: ConfigurationSettings | None = None

    @classmethod
    def from_settings(cls, settings: ConfigurationSettings) -> Configuration:
        """Create Configuration from validated settings, without reading a file.

        Raises:
            ValueError: If settings validation fails.
        """
        from exabgp.bgp.neighbor.neighbor import Neighbor
        from exabgp.configuration.settings import ProcessSettings

        error = settings.validate()
        if error:
            raise ValueError(error)

        config = cls(configurations=[])
        # the reactor takes each process as a dict keyed by configuration keyword
        config.processes = {
            name: process.to_dict() if isinstance(process, ProcessSettings) else process
            for name, process in settings.processes.items()
        }
        for neighbor_settings in settings.neighbors:
            neighbor = Neighbor.from_settings(neighbor_settings)
            config.neighbors[neighbor.name()] = neighbor
        config._settings = settings
        return config

    def reload(self) -> bool:
        """Read the configuration again."""
        try:
            return self._reload()
        except KeyboardInterrupt:
            return self.error.set('configuration reload aborted by ^C or SIGINT')
        except Exception as exc:
            if getenv().debug.configuration:
                raise
            return self.error.set(f'problem parsing configuration file\nerror message: {exc}')

    def _reload(self) -> bool:
        from exabgp.configuration.grammar.install import by_name, install, prepare
        from exabgp.configuration.grammar.read import read_file, read_text

        # created by from_settings(): nothing to read, the neighbors are there
        if not self._configurations and self.neighbors:
            return True

        # taking the first configuration available (FIFO buffer)
        fname = self._configurations.pop(0)
        self._configurations.append(fname)

        self.error.clear()
        self._previous_neighbors = self.neighbors
        try:
            settings = read_text(fname) if self._text else read_file(os.path.realpath(fname))
        except ConfigError as exc:
            self._previous_neighbors = {}
            return self.error.raised(exc)
        except (ValueError, OSError) as exc:
            self._previous_neighbors = {}
            return self.error.set(str(exc))

        processes = cli_processes()
        processes.update({name: process.to_dict() for name, process in settings.processes.items()})
        prepared = prepare(settings.neighbors)
        neighbors = by_name(prepared)
        # checked before anything is replaced: a reload which fails keeps what was running, and
        # install() changes the RIB of the running neighbors
        error = api_error(neighbors, processes)
        if error:
            self._previous_neighbors = {}
            return self.error.set(error)

        install(prepared)
        self.processes = processes
        self.neighbors = neighbors
        self._settings = settings
        # the neighbor before the reload, for the routes which are gone
        for name, neighbor in self.neighbors.items():
            if name in self._previous_neighbors:
                neighbor.previous = self._previous_neighbors[name]
        self._previous_neighbors = {}
        self._prune_route_peers()

        self._link()
        return True

    def _link(self) -> None:
        for neighbor in self.neighbors.values():
            api = neighbor.api
            processes = []
            if api.get('processes', []):
                processes = api['processes']
            elif api.get('processes-match', []):
                processes = [k for k in self.processes for pm in api['processes-match'] if re.match(pm, k)]

            for process in processes:
                self.processes.setdefault(process, {})['neighbor-changes'] = api['neighbor-changes']
                self.processes.setdefault(process, {})['negotiated'] = api['negotiated']
                self.processes.setdefault(process, {})['fsm'] = api['fsm']
                self.processes.setdefault(process, {})['signal'] = api['signal']
                for way in ('send', 'receive'):
                    for name in ('parsed', 'packets', 'consolidate'):
                        key = f'{way}-{name}'
                        if api[key]:
                            self.processes[process].setdefault(key, []).append(neighbor.session.router_id)
                    for name in ('open', 'update', 'notification', 'keepalive', 'refresh', 'operational'):
                        key = f'{way}-{name}'
                        if api[key]:
                            self.processes[process].setdefault(key, []).append(neighbor.session.router_id)

    def partial(self, section: str, text: str, action: str = 'announce') -> bool:
        """Read an API command as a statement of `section`; its routes are taken with pop_routes()."""
        from exabgp.configuration.grammar.read import read_command

        self.error.clear()
        self._command_routes = []
        self.open_sections = 0
        try:
            routes, self.open_sections = read_command(section, text, action == 'announce')
        except ValueError as exc:
            log.debug(lazymsg('configuration.parse.error message={error}', error=str(exc)), 'configuration')
            return self.error.set(str(exc))
        self._command_routes = routes
        return True

    def pop_routes(self) -> list[Route]:
        """The routes of the last API command, given once."""
        routes, self._command_routes = self._command_routes, []
        return routes

    def parse_route_text(self, route_text: str, action: str = 'announce') -> list[Route]:
        """Parse route text into Route objects, the neighbors left as they are.

        Returns:
            List of parsed Route objects, empty list if parsing failed.

        Example:
            config = create_minimal_configuration(families='ipv4 unicast')
            routes = config.parse_route_text('route 10.0.0.0/24 next-hop 1.2.3.4')
            for route in routes:
                neighbor.rib.outgoing.add_to_rib(neighbor.resolve_self(route))
        """
        if not self.partial('static', route_text, action):
            return []
        return self.pop_routes()

    def serialise(self) -> str:
        """The configuration as text, which reads back to the same processes and neighbors.

        The routes are left out: they are what the API changes, and a neighbor printed with
        str() is a display, not a configuration. Empty when nothing was read yet.
        """
        from dataclasses import replace

        from exabgp.configuration.grammar.render import render
        from exabgp.configuration.grammar.tree.root import ROOT
        from exabgp.configuration.settings import ConfigurationSettings, ProcessSettings

        if self._settings is None:
            return ''
        processes = {
            name: process if isinstance(process, ProcessSettings) else ProcessSettings.from_dict(process)
            for name, process in self._settings.processes.items()
        }
        neighbors = [replace(neighbor, routes=[]) for neighbor in self._settings.neighbors]
        return render(ROOT, ConfigurationSettings(neighbors=neighbors, processes=processes))

    def to_dict(self) -> dict[str, Any]:
        """Export parsed configuration as a serializable dict.

        Returns a dictionary containing:
        - neighbors: dict mapping peer addresses to neighbor configuration
        - processes: dict of configured processes

        The returned dict can be serialized to JSON using ConfigEncoder.
        """
        return {
            'neighbors': {name: self._neighbor_to_dict(neighbor) for name, neighbor in self.neighbors.items()},
            'processes': self.processes,
        }

    def _neighbor_to_dict(self, neighbor: Any) -> dict[str, Any]:
        """Convert Neighbor object to serializable dict.

        Args:
            neighbor: Neighbor instance to convert

        Returns:
            Dictionary with all neighbor configuration fields
        """
        return {
            'description': neighbor.description,
            'hold_time': neighbor.hold_time,
            'rate_limit': neighbor.rate_limit,
            'host_name': neighbor.host_name,
            'domain_name': neighbor.domain_name,
            'group_updates': neighbor.group_updates,
            'auto_flush': neighbor.auto_flush,
            'adj_rib_in': neighbor.adj_rib_in,
            'adj_rib_out': neighbor.adj_rib_out,
            'manual_eor': neighbor.manual_eor,
            'shutdown': neighbor.shutdown,
            'session': neighbor.session,
            'capability': neighbor.capability,
            'api': neighbor.api,
            'families': [(afi, safi) for afi, safi in neighbor.families()],
            'nexthops': [(afi, safi, nhafi) for afi, safi, nhafi in neighbor.nexthops()],
            'addpaths': [(afi, safi) for afi, safi in neighbor.addpaths()],
            'routes': [route for route in neighbor.routes],
        }
