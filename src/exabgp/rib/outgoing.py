"""store.py

Created by Thomas Mangin on 2009-11-05.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import TYPE_CHECKING, cast

from exabgp.bgp.message import UpdateCollection
from exabgp.bgp.message.open.capability.role import RoleValue
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.message.update.attribute.attribute import Attribute
from exabgp.bgp.message.update.attribute.otc import OTCSelf
from exabgp.bgp.message.update.collection import RoutedNLRI
from exabgp.bgp.message.update.nlri.qualifier.path import PathInfo
from exabgp.bgp.message.update.nlri.rtc import RTC
from exabgp.logger import lazymsg, log
from exabgp.protocol.family import AFI, SAFI, FamilyTuple
from exabgp.protocol.ip import IP
from exabgp.rib.cache import Cache
from exabgp.rib.route import Route

if TYPE_CHECKING:
    from exabgp.bgp.message.open.capability.negotiated import Negotiated
    from exabgp.bgp.message.update.attribute.collection import AttributeCollection
    from exabgp.bgp.message.update.nlri.nlri import NLRI

# This is needs to be an ordered dict
RIBdict = dict


# RFC 4684 5: the families whose routes the peer's Route Target membership filters
MEMBERSHIP_FILTERED_FAMILIES: frozenset[FamilyTuple] = frozenset(
    {(AFI.ipv4, SAFI.mpls_vpn), (AFI.ipv6, SAFI.mpls_vpn), (AFI.l2vpn, SAFI.evpn)}
)
RTC_FAMILY: FamilyTuple = (AFI.ipv4, SAFI.rtc)

# RFC 7911 3: the Path Identifier is four octets
PATH_IDENTIFIER_MAX = 0xFFFFFFFF


class _PathSelection:
    """What one prefix has sent to a peer which limits its paths, and what it is holding.

    `advertised` is an index and not a route: enforcement only counts, and the routes
    themselves live in the adj-rib-out cache when the operator asked for one. `candidates`
    holds the withheld paths, and only those, because a withheld path is the one thing this
    class knows which is written down nowhere else: it is what a later withdraw promotes.
    """

    def __init__(self) -> None:
        self.candidates: dict[bytes, Route] = {}
        self.advertised: set[bytes] = set()

    def empty(self) -> bool:
        return not self.candidates and not self.advertised


# watchdog name -> '+' for the routes announced, '-' for those held withdrawn -> route-index -> route
WatchdogRoutes = dict[str, dict[str, dict[bytes, Route]]]


class OutgoingRIB(Cache):
    _watchdog: WatchdogRoutes
    _new_nlri: dict[bytes, Route]
    _new_attr_af_nlri: dict[bytes, dict[FamilyTuple, dict[bytes, Route]]]
    _new_attribute: dict[bytes, AttributeCollection]
    _refresh_families: set[FamilyTuple]
    _refresh_routes: list[Route]

    # New structure for withdraws - avoids deepcopy by not modifying nlri.action
    # Indexed by family -> nlri_index -> (NLRI, AttributeCollection)
    _pending_withdraws: dict[FamilyTuple, dict[bytes, tuple[NLRI, AttributeCollection]]]

    def __init__(self, cache: bool, families: set[FamilyTuple], enabled: bool = True) -> None:
        Cache.__init__(self, cache, families, enabled)

        self._watchdog = {}
        self.families = families

        # which API helper announced a route, so its routes can go when it dies (issue #304)
        # _owned[helper][route-index] = route, and _owner[route-index] = helper
        # a route from the configuration, or re-announced by it, has no owner
        self._owned: dict[str, dict[bytes, Route]] = {}
        self._owner: dict[bytes, str] = {}
        # _watchdog has the routes of the configuration, and this what each helper gave the same
        # watchdogs: the watchdog announces those as that helper's, and they go with the helper,
        # leaving the watchdog the configured route they were in front of
        self._helper_watchdog: dict[str, WatchdogRoutes] = {}
        # the configured routes held withdrawn which a reload gave after a helper gave its own:
        # the watchdog announces those, the last given, and not the helper's
        self._configured_last: set[bytes] = set()

        # RFC 4684 5: the adj-rib-in of the same neighbour, where its membership is held
        self.membership: Cache | None = None

        # RFC 7911 2: a route received from a peer and re-advertised is sent under a Path
        # Identifier we chose, since the sender's was only unique on its own session.
        # (peer, route-index as received) -> ours, one entry per such route in the RIB.
        self._path_identifiers: dict[tuple[str, bytes], PathInfo] = {}
        self._path_identifiers_free: list[int] = []
        self._path_identifier_next = 1

        # using route-index and not nlri-index as it is cached as same us memory
        # even if it is a few bytes longer
        self._new_nlri = {}  # self._new_nlri[route-index] = route
        self._new_attr_af_nlri = {}  # self._new_attr_af_nlri[attr-index][family][route-index] = route
        self._new_attribute = {}  # self._new_attribute[attr-index] = attributes

        # _new_nlri: we are modifying this nlri
        # this is useful to iterate and find nlri currently handled

        # _new_attr_af_nlri: add or remove the nlri
        # this is the best way to iterate over NLRI when generating updates
        # sharing attributes, then family

        # _new_attribute: attributes of one of the routes
        # makes our life easier, but could be removed

        # Separate storage for withdraws - indexed by family, then nlri_index
        # This avoids needing to deepcopy and modify nlri.action
        self._pending_withdraws = {}

        self._refresh_families = set()
        self._refresh_routes = []
        self._path_selection: dict[FamilyTuple, dict[bytes, _PathSelection]] = {}
        # Only indexes, not replay copies: one entry per advertised route an egress policy
        # (RFC 9234 OTC, RFC 4684 membership) may refuse later, so the refusal withdraws it.
        self._policy_advertised: dict[FamilyTuple, set[bytes]] = {}
        self._session_epoch = 0

        # Flush callbacks for sync mode - fire when updates() exhausts
        self._flush_callbacks: list[asyncio.Event] = []

        self.reset()

    # will resend all the routes once we reconnect
    def reset(self) -> None:
        # WARNING : this function can run while we are in the updates() loop too !
        #
        # It used to drain that loop to clear the queues, which it can no longer do: a
        # drained batch admits paths against the peer's limit, and the peer this batch was
        # for has gone. Clearing the queues here does the same job, and the epoch is how
        # the loop still running finds out it is generating for a session which has ended.
        self._session_epoch += 1
        # a new session is sent the whole adj-rib-out, filtered by the membership it then has
        self._membership_replay = False
        self._refresh_families = set()
        self._refresh_routes = []
        self._new_nlri = {}
        self._new_attr_af_nlri = {}
        self._new_attribute = {}
        self._pending_withdraws = {}

    def session_reset(self) -> None:
        self._path_selection.clear()
        self._policy_advertised.clear()
        self.reset()

    # back to square one, all the routes are removed
    def clear(self) -> None:
        self.clear_cache()
        self.reset()
        self._owned.clear()
        self._owner.clear()
        self._path_identifiers.clear()
        self._path_identifiers_free.clear()
        self._path_identifier_next = 1

    def _own(self, route_index: bytes, route: Route, owner: str) -> None:
        """Record who announced a route: an API helper, or nobody ('') for the configuration."""
        previous = self._owner.pop(route_index, None)
        if previous is not None:
            routes = self._owned[previous]
            del routes[route_index]
            if not routes:
                del self._owned[previous]
        if owner:
            self._owner[route_index] = owner
            self._owned.setdefault(owner, {})[route_index] = route
        assert (route_index in self._owner) == bool(owner)

    def owned(self, owner: str) -> list[Route]:
        return list(self._owned.get(owner, {}).values())

    def owned_indexes(self, owner: str) -> set[bytes]:
        indexes = set(self._owned.get(owner, ()))
        for routes in self._helper_watchdog.get(owner, {}).values():
            for indexed in routes.values():
                indexes.update(indexed)
        return indexes

    def _watchdog_withdrawn(self, route_index: bytes) -> bool:
        """A watchdog holds the configured route withdrawn.

        On both sides it is announced: a reload gave it again with `withdraw`, which is how it
        starts, after the watchdog announced it.
        """
        return any(
            route_index in routes.get('-', {}) and route_index not in routes.get('+', {})
            for routes in self._watchdog.values()
        )

    def withdraw_owner(self, owner: str, configured: list[Route]) -> int:
        """Withdraw every route an API helper announced, as it is gone.

        A route which replaced one from the configuration gives it back rather than
        leaving the prefix unannounced, unless a watchdog is holding that one withdrawn.
        Returns how many routes the helper owned.
        """
        held = self._forget_watchdog_owner(owner)
        routes = self._owned.get(owner, {})
        if not self.enabled or not routes:
            return held
        restore = {route.index(): route for route in configured}
        count = len(routes)
        for route_index, route in list(routes.items()):
            original = restore.get(route_index)
            if original is not None and not self._watchdog_withdrawn(route_index):
                self.add_to_rib(original, True, owner='')
            else:
                self.del_from_rib(route)
        assert owner not in self._owned
        return count + held

    def _forget_watchdog_owner(self, owner: str) -> int:
        """Take the routes `owner` gave a watchdog off it, return how many it held withdrawn."""
        given = self._helper_watchdog.pop(owner, {})
        return sum(len(routes.get('-', {})) for routes in given.values())

    def _helper_routes(self, watchdog: str) -> Iterator[tuple[str, dict[str, dict[bytes, Route]]]]:
        """Each helper which gave this watchdog routes, with the routes it gave it."""
        for owner, given in self._helper_watchdog.items():
            if watchdog in given:
                yield owner, given[watchdog]

    def _give_to_watchdog(self, watchdog: str, route: Route, owner: str, sign: str) -> None:
        """Record a route under its watchdog, in place of the ones it replaces there.

        A helper's route goes in front of the configured one, which is kept for when the helper
        is gone. Any other is replaced: the last to give a route to a watchdog has it.
        """
        given = self._helper_watchdog.setdefault(owner, {}) if owner else self._watchdog
        index = route.index()
        self._configured_last.discard(index)
        if not owner and sign == '-':
            self._configured_last.add(index)
        # one held withdrawn leaves the one announced where it is: the peer still has it
        replaced = ('+', '-') if sign == '+' else ('-',)
        for other, routes in self._helper_routes(watchdog):
            if other == owner:
                continue
            for side in replaced:
                routes.get(side, {}).pop(index, None)
        routes = given.setdefault(watchdog, {})
        for side in replaced:
            routes.get(side, {}).pop(index, None)
        routes.setdefault(sign, {})[index] = route

    def delete_cached_family(self, families: set[FamilyTuple]) -> None:
        super().delete_cached_family(families)
        for family in list(self._path_selection):
            if family not in families:
                del self._path_selection[family]
        for family in list(self._policy_advertised):
            if family not in families:
                del self._policy_advertised[family]

    def pending(self) -> bool:
        if not self.enabled:
            return False
        return (
            len(self._new_nlri) != 0
            or len(self._refresh_routes) != 0
            or len(self._pending_withdraws) != 0
            or self._membership_replay
        )

    def register_flush_callback(self) -> asyncio.Event:
        """Register callback to be fired when RIB is flushed to wire.

        Returns an asyncio.Event that will be set when updates() generator exhausts.
        Used by sync mode API commands to wait for routes to be sent on wire.
        """
        event = asyncio.Event()
        self._flush_callbacks.append(event)
        log.debug(lazymsg('rib.flush.callback.registered total={n}', n=len(self._flush_callbacks)), 'rib')
        return event

    def flush_awaited(self) -> bool:
        """Whether an API command is waiting for the next flush to reach the wire."""
        return bool(self._flush_callbacks)

    def fire_flush_callbacks(self) -> None:
        """Fire all registered flush callbacks.

        Called when updates() generator exhausts (all routes sent to wire).
        Sets all registered events and clears the callback list.
        """
        if self._flush_callbacks:
            log.debug(lazymsg('rib.flush.callbacks.firing count={n}', n=len(self._flush_callbacks)), 'rib')
            for event in self._flush_callbacks:
                event.set()
            self._flush_callbacks.clear()

    def resend(self, enhanced_refresh: bool, family: FamilyTuple | None = None) -> None:
        if not self.enabled:
            return
        # RFC 7313 4: the EoRR says "the re-advertisement of the entire Adj-RIB-Out" is
        # complete. Without one there is nothing to replay, and a BoRR followed at once by
        # an EoRR has the peer purge every route it holds from us. The configuration turns
        # the cache on with route refresh, but a reload turning both off swaps the tables
        # of a session still running until its teardown.
        if not self.cache:
            log.warning(
                lazymsg('rib.resend.skipped reason=no-adj-rib-out enhanced={enhanced}', enhanced=enhanced_refresh),
                'rib',
            )
            return
        requested_families = set(self.families)

        if family is not None:
            requested_families = set(self.families).intersection([family])

        if enhanced_refresh:
            self._refresh_families.update(requested_families)

        # What a refresh replays is the adj-rib-out, and nothing else. A limited family used
        # to replay its held paths from _path_selection when there was no cache, which made
        # "adj-rib-out false" mean one thing for a family with a limit and another for a
        # family without one, in the same neighbour.
        for route in self.cached_routes(list(requested_families)):
            self._refresh_routes.append(route)

    def withdraw(self, families: set[FamilyTuple] | None = None) -> None:
        if not self.enabled:
            return
        if not families:
            families = self.families
        requested_families = set(families).intersection(self.families)

        # Same reasoning as resend(): what can be withdrawn is what the adj-rib-out holds.
        for route in self.cached_routes(list(requested_families)):
            self.del_from_rib(route)

    def queued_routes(self) -> Iterator[Route]:
        if not self.enabled:
            return
        yield from self._new_nlri.values()

    def replace_restart(self, previous: list[Route], new: list[Route]) -> None:
        if not self.enabled:
            return
        # this requires that all routes are announcements
        indexed: dict[bytes, Route] = {}

        for route in previous:
            indexed[route.index()] = route

        for route in new:
            indexed.pop(route.index(), None)

        for route in self.cached_routes(list(self.families)):
            self.add_to_rib(route, True)

        for index in list(indexed):
            self.del_from_rib(indexed.pop(index))

    def _clear_watchdog(self, index: bytes) -> bool:
        """Remove `index` from every watchdog, whoever gave it; return True if it was held withdrawn."""
        was_withdrawn = self._leave_watchdogs(index)
        for given in self._helper_watchdog.values():
            for routes in given.values():
                routes.get('+', {}).pop(index, None)
                was_withdrawn = routes.get('-', {}).pop(index, None) is not None or was_withdrawn
        return was_withdrawn

    def _leave_watchdogs(self, index: bytes, but: str = '') -> bool:
        """Remove the configured route from every watchdog but one; return True if one held it withdrawn."""
        self._configured_last.discard(index)
        was_withdrawn = False
        for name, routes in self._watchdog.items():
            if name == but:
                continue
            routes.get('+', {}).pop(index, None)
            was_withdrawn = routes.get('-', {}).pop(index, None) is not None or was_withdrawn
        return was_withdrawn

    def replace_reload(self, previous: list[Route], new: list[Route]) -> None:
        if not self.enabled:
            return
        # this requires that all routes are announcements
        indexed: dict[bytes, Route] = {}

        for route in previous:
            indexed[route.index()] = route

        for route in new:
            index = route.index()
            previously = indexed.pop(index, None)
            if previously is not None:
                self._reload_watchdog(previously, route)
                continue
            named = route.attributes.watchdog()
            if not named:
                self._clear_watchdog(index)  # new, and no watchdog's: a helper's one has no say in it
            if named and self._watchdog_withdrawn(index):
                continue
            if named and any(index in routes.get('+', {}) for routes in self._watchdog.values()):
                # its watchdog has it since the configuration was read, and may have been told
                # to announce it since: `withdraw` is how the route started, not how it is now
                self.add_to_rib(route, True, owner='')
            else:
                self.add_to_rib_watchdog(route, owner='', force=True)

        for index in list(indexed):
            route = indexed.pop(index)
            announced = self._may_be_announced(route)
            if not self._clear_watchdog(index) or announced:
                self.del_from_rib(route)

    def _may_be_announced(self, route: Route) -> bool:
        """Whether the peer has the route, or is to: with no adj-rib-out kept, nothing says it has not."""
        if not self.cache:
            return True
        index = route.index()
        return index in self._seen.get(route.nlri.family().afi_safi(), {}) or index in self._new_nlri

    def _reload_watchdog(self, previous: Route, route: Route) -> None:
        """Obey a configuration which changed the watchdog of a route, or how it starts.

        Only what the configuration said before tells: the watchdog may have announced since a
        route which starts withdrawn, and reading that again is not a change.
        """
        was, now = previous.attributes.watchdog(), route.attributes.watchdog()
        same_watchdog = (was.name if was else None) == (now.name if now else None)
        if same_watchdog and previous.attributes.withdraw() == route.attributes.withdraw():
            return
        self.add_to_rib_watchdog(route, owner='', force=True)
        if not now or not route.attributes.withdraw():
            return
        index = route.index()
        for routes in self._watchdog.values():
            routes.get('+', {}).pop(index, None)
        if index in self._owner:
            return  # what the peer has is a helper's, which the configuration does not withdraw
        if self._may_be_announced(route):
            self.del_from_rib(route)

    def add_to_rib_watchdog(self, route: Route, owner: str = '', *, force: bool = False) -> bool:
        """Add a route, unless it names a watchdog and asks to start withdrawn: hold it then."""
        if not self.enabled:
            return False
        index = route.index()
        watchdog = route.attributes.watchdog()
        withdraw = route.attributes.withdraw()
        if watchdog:
            if not owner:
                self._leave_watchdogs(index, but=watchdog.name)
            self._give_to_watchdog(watchdog.name, route, owner, '-' if withdraw else '+')
            if withdraw:
                return True
        elif not owner:
            self._leave_watchdogs(index)
        self.add_to_rib(route, force, owner=owner)
        return True

    def announce_watchdog(self, watchdog: str) -> None:
        if not self.enabled:
            return
        helpers = list(self._helper_routes(watchdog))
        # a helper's route is in front of the configured one, which only changes sides
        hidden = {index for _, routes in helpers for indexed in routes.values() for index in indexed}
        hidden -= self._configured_last
        configured = self._watchdog.get(watchdog, {})
        for index, route in list(configured.get('-', {}).items()):
            if index not in hidden:
                self.add_to_rib(route, owner='')
                self._give_to_watchdog(watchdog, route, '', '+')
                continue
            configured.setdefault('+', {})[index] = route
            del configured['-'][index]
        for owner, routes in helpers:
            for route in list(routes.get('-', {}).values()):
                self.add_to_rib(route, owner=owner)
                self._give_to_watchdog(watchdog, route, owner, '+')

    def withdraw_watchdog(self, watchdog: str) -> None:
        if not self.enabled:
            return
        given = [routes for _, routes in self._helper_routes(watchdog)]
        for sides in ([self._watchdog.get(watchdog, {})], given):
            # held withdrawn beside the one announced, a route came after it, with a reload or
            # from another helper
            newer = {index for routes in sides for index in routes.get('-', {})}
            for routes in sides:
                for index, route in list(routes.get('+', {}).items()):
                    self.del_from_rib(route)
                    del routes['+'][index]
                    if index not in newer:
                        routes.setdefault('-', {})[index] = route

    def del_from_rib(self, route: Route) -> None:
        """Remove a route from the RIB.

        Args:
            route: The Route to remove
        """
        if not self.enabled:
            return

        attrs = route.attributes
        nlri = self._readvertised(route.nlri, attrs, withdraw=True)
        if nlri is not route.nlri:
            route = Route(nlri, attrs, route.nexthop)
        route_index = route.index()
        self._own(route_index, route, '')
        self._del_from_rib_impl(nlri, attrs, route_index)

    def del_nlri_from_rib(self, nlri: NLRI, attributes: AttributeCollection | None = None) -> None:
        """Remove an NLRI from the RIB.

        Args:
            nlri: The NLRI to remove
            attributes: Optional attributes (unused, kept for API compatibility)
        """
        if not self.enabled:
            return

        nlri = self._readvertised(nlri, attributes, withdraw=True)
        route_index = self._make_index(nlri)
        if route_index in self._owner:
            self._own(route_index, self._owned[self._owner[route_index]][route_index], '')
        self._del_from_rib_impl(nlri, attributes, route_index)

    def drop_unsent(self, route: Route) -> None:
        """Take out a route the peer was never sent, so no withdrawal of it is queued either."""
        if not self.enabled:
            return
        nlri = self._readvertised(route.nlri, route.attributes, withdraw=True)
        family = nlri.family().afi_safi()
        withdrawn = self._pending_withdraws.get(family, {})
        queued = nlri.index() in withdrawn
        self._del_from_rib_impl(nlri, route.attributes, Route(nlri, route.attributes, route.nexthop).index())
        if not queued:
            withdrawn.pop(nlri.index(), None)
            if not withdrawn:
                self._pending_withdraws.pop(family, None)

    def _readvertised(self, nlri: NLRI, attributes: AttributeCollection | None, withdraw: bool) -> NLRI:
        """The NLRI a received route is sent as: the same prefix under a Path Identifier of ours.

        Routes we originate, and routes without an identifier, are sent as they are. The
        identifier is kept for as long as the route is in the RIB, so an update of the
        route replaces the path the peer holds rather than adding one.
        """
        if attributes is None or not attributes.learned_from or not nlri.carries_path_info():
            return nlri
        key = (attributes.learned_from, nlri.index())
        if withdraw:
            path_info = self._path_identifiers.pop(key, None)
            if path_info is None:
                # never announced here, so the peer holds nothing under any identifier of ours
                return nlri
            self._path_identifiers_free.append(int.from_bytes(bytes(path_info.pack_path()), 'big'))
            return nlri.with_path_info(path_info)
        path_info = self._path_identifiers.get(key)
        if path_info is None:
            path_info = PathInfo.make_from_integer(self._allocate_path_identifier())
            self._path_identifiers[key] = path_info
        return nlri.with_path_info(path_info)

    def _allocate_path_identifier(self) -> int:
        if self._path_identifiers_free:
            return self._path_identifiers_free.pop()
        identifier = self._path_identifier_next
        # one identifier per route in the RIB: four billion routes is not a state we reach
        if identifier > PATH_IDENTIFIER_MAX:
            raise RuntimeError('every ADD-PATH Path Identifier is in use')
        self._path_identifier_next += 1
        assert len(self._path_identifiers) < identifier, 'an identifier is allocated only once'
        return identifier

    def _del_from_rib_impl(self, nlri: NLRI, attrs: AttributeCollection | None, route_index: bytes) -> None:
        """Shared implementation for route removal."""

        log.debug(lazymsg('rib.remove nlri={nlri}', nlri=nlri), 'rib')

        route_family = nlri.family().afi_safi()
        nlri_index = nlri.index()

        attr_af_nlri = self._new_attr_af_nlri
        new_nlri = self._new_nlri

        # remove previous announcement if cancelled/replaced before being sent
        prev_route = new_nlri.get(route_index, None)
        if prev_route:
            prev_route_index = prev_route.index()
            prev_route_attr_index = prev_route.attributes.index()
            attr_af_nlri.setdefault(prev_route_attr_index, {}).setdefault(route_family, RIBdict({})).pop(
                prev_route_index,
                None,
            )
            # Also remove from _new_nlri since we're withdrawing it
            new_nlri.pop(route_index, None)

        # Store withdraw in separate structure - no deepcopy needed!
        # Store (NLRI, AttributeCollection) tuple, action is determined by which dict it's in
        from exabgp.bgp.message.update.attribute.collection import AttributeCollection as AttrsClass

        self._pending_withdraws.setdefault(route_family, {})[nlri_index] = (nlri, attrs if attrs else AttrsClass())

        # Update cache to remove the announced route
        self.update_cache_withdraw(nlri)

    def add_to_resend(self, route: Route) -> None:
        if not self.enabled:
            return
        self._refresh_routes.append(route)

    def add_to_rib(self, route: Route, force: bool = False, owner: str | None = None) -> None:
        """Add a route to the RIB.

        Args:
            route: The Route to add (must have resolved nexthop)
            force: If True, add even if already in cache
            owner: the API helper announcing it, '' for the configuration,
                None to leave whoever owns it (a replay of what is already there)
        """
        if not self.enabled:
            return

        log.debug(lazymsg('rib.insert route={route}', route=route), 'rib')

        nlri = self._readvertised(route.nlri, route.attributes, withdraw=False)
        if nlri is not route.nlri:
            route = Route(nlri, route.attributes, route.nexthop)

        if owner is not None:
            self._own(route.index(), route, owner)

        if not force and self.in_cache(route):
            return

        self._update_rib(route)

    def add_nlri_to_rib(self, nlri: NLRI, attributes: AttributeCollection, force: bool = False) -> None:
        """Add an NLRI with attributes to the RIB.

        Convenience method that creates a Route and delegates to add_to_rib.

        Args:
            nlri: The NLRI to add
            attributes: The attributes for the route
            force: If True, add even if already in cache
        """
        route = Route(nlri, attributes, nexthop=IP.NoNextHop)
        self.add_to_rib(route, force)

    def _update_rib(self, route: Route) -> None:
        # Validate: Routes entering RIB must have resolved nexthop
        # NextHopSelf/IPSelf should be resolved via neighbor.resolve_self() before reaching RIB
        nexthop = route.nexthop
        if getattr(nexthop, 'SELF', False) and not getattr(nexthop, 'resolved', True):
            raise RuntimeError(
                f'Route has unresolved NextHopSelf sentinel - call neighbor.resolve_self() before adding to RIB: {route.nlri}'
            )

        # route.nlri.index does not prepend the family
        route_index = route.index()
        route_family = route.nlri.family().afi_safi()
        route_attr_index = route.attributes.index()

        attr_af_nlri = self._new_attr_af_nlri
        new_nlri = self._new_nlri
        new_attr = self._new_attribute

        # Note: Cancel logic removed - announce does NOT cancel pending withdraw
        # This allows withdraw+announce sequences to both be sent
        # See plan/plan-announce-cancels-withdraw-optimization.md for future optimization

        # add the route to the list to be announced
        attr_af_nlri.setdefault(route_attr_index, {}).setdefault(route_family, RIBdict({}))[route_index] = route
        new_nlri[route_index] = route
        new_attr[route_attr_index] = route.attributes
        self.update_cache(route)

    def updates(
        self,
        grouped: bool,
        paths_limit: dict[FamilyTuple, int] | None = None,
        negotiated: Negotiated | None = None,
    ) -> Iterator[UpdateCollection | RouteRefresh]:
        if not self.enabled:
            return
        epoch = self._session_epoch
        for update in self._generate_updates(grouped, paths_limit or {}, negotiated):
            yield update
            # A disconnect can reset the RIB while the consumer is sending.
            if epoch != self._session_epoch:
                return

    def _admit_path(self, route: Route, limit: int, refresh: bool = False) -> bool:
        if not limit:
            return True
        family = route.nlri.family().afi_safi()
        prefixes = self._path_selection.get(family)
        if prefixes is None:
            prefixes = self._path_selection[family] = {}
        prefix = route.nlri.prefix_index()
        selection = prefixes.get(prefix)
        if selection is None:
            selection = prefixes[prefix] = _PathSelection()
        index = route.index()
        if index in selection.advertised:
            return True
        if len(selection.advertised) >= limit:
            # A refresh replays what the peer already has, so it must not overwrite a path
            # held since before it with the same one arriving again.
            if refresh:
                selection.candidates.setdefault(index, route)
            else:
                selection.candidates[index] = route
            # A route the operator configured is not reaching the peer. It is held, not
            # dropped, and show adj-rib out still lists it, so without this line there is
            # nothing anywhere to tell them the peer never received it.
            log.debug(
                lazymsg(
                    'rib.paths_limit.withheld family={family} prefix={prefix} limit={limit}',
                    family=family,
                    prefix=route.nlri,
                    limit=limit,
                ),
                'rib',
            )
            return False
        # It is going out, so it is no longer something to promote later.
        selection.candidates.pop(index, None)
        selection.advertised.add(index)
        assert len(selection.advertised) <= limit
        assert not (selection.advertised & selection.candidates.keys()), 'a path is sent or held, never both'
        return True

    @staticmethod
    def _paths_share_the_wire(nlri: NLRI, negotiated: Negotiated | None) -> bool:
        """The Path Identifier of `nlri` is not on the wire to this peer, its paths are one route.

        RFC 4271 9.2: without ADD-PATH send for the family every path of a prefix is the
        same route to this peer. Only a route which carries a Path Identifier is concerned;
        a prefix with none has one route already.
        """
        if negotiated is None or not nlri.carries_path_info():
            return False
        return not negotiated.addpath.send(nlri.afi, nlri.safi)

    @classmethod
    def _path_limit(cls, nlri: NLRI, limit: int, negotiated: Negotiated | None) -> int:
        """How many paths of the prefix of `nlri` the peer may be sent, 0 for no limit.

        Paths which share the wire are sent one, and when that one goes the next takes its
        place (_promote_paths, _replaced_or_withdrawn). Routes with no Path Identifier are
        not tracked: it would cost memory for every route of every session, for nothing.
        """
        return 1 if cls._paths_share_the_wire(nlri, negotiated) else limit

    def _withdraw_path(self, nlri: NLRI, advertised_only: bool = False, tracked: bool = True) -> bool:
        family = nlri.family().afi_safi()
        prefixes = self._path_selection.get(family)
        # an untracked route was never admitted against a limit, even in a family where others were
        if prefixes is None or not tracked:
            advertised_indices = self._policy_advertised.get(family)
            if advertised_indices is None:
                return not advertised_only
            index = self._make_index(nlri)
            present = index in advertised_indices
            advertised_indices.discard(index)
            return present if advertised_only else True
        prefix = nlri.prefix_index()
        selection = prefixes.get(prefix)
        if selection is None:
            return False
        index = self._make_index(nlri)
        selection.candidates.pop(index, None)
        advertised = index in selection.advertised
        selection.advertised.discard(index)
        if selection.empty():
            del prefixes[prefix]
        return advertised

    def _held_paths(self, family: FamilyTuple, prefix: bytes) -> bool:
        """Some path of this prefix is held back, and could take the place of one withdrawn."""
        selection = self._path_selection.get(family, {}).get(prefix)
        return selection is not None and bool(selection.candidates)

    def _promote_paths(
        self,
        changed: dict[tuple[FamilyTuple, bytes], None],
        paths_limit: dict[FamilyTuple, int],
        grouped: bool,
        negotiated: Negotiated | None,
    ) -> Iterator[UpdateCollection]:
        # A promoted path is an announce like any other, so it batches like one.
        promoted: dict[tuple[bytes, FamilyTuple], list[Route]] = {}
        for family, prefix in changed:
            selection = self._path_selection.get(family, {}).get(prefix)
            if selection is None:
                continue
            admitted = len(selection.advertised)
            # Held paths only, in the order they were offered, since ExaBGP has no view of
            # which path is better. list() because a promoted one leaves the collection.
            for index, route in list(selection.candidates.items()):
                limit = self._path_limit(route.nlri, paths_limit.get(family, 0), negotiated)
                if limit and admitted >= limit:
                    break
                if not self._export_allowed(route, negotiated):
                    del selection.candidates[index]
                    continue
                admitted += 1
                # The counterpart of rib.paths_limit.withheld: the slot freed by a withdraw
                # is what lets this one through, and both halves belong in the log.
                log.debug(
                    lazymsg(
                        'rib.paths_limit.promoted family={family} prefix={prefix} limit={limit}',
                        family=family,
                        prefix=route.nlri,
                        limit=limit,
                    ),
                    'rib',
                )
                promoted.setdefault((route.attributes.index(), family), []).append(route)

        for (_, family), routes in promoted.items():
            for update in self._announce_updates(routes, routes[0].attributes, family, grouped):
                for entry in update.announces:
                    selection = self._path_selection[family][entry.nlri.prefix_index()]
                    index = self._make_index(entry.nlri)
                    selection.candidates.pop(index, None)
                    selection.advertised.add(index)
                yield update

    def _replaced_or_withdrawn(
        self, deferred: dict[tuple[FamilyTuple, bytes], tuple[NLRI, AttributeCollection]]
    ) -> Iterator[UpdateCollection]:
        """RFC 4271 9.2: the withdrawals held back for a path which could replace them.

        A prefix which was sent another path in this batch has its replacement on the wire,
        which replaces the withdrawn path: one which was not, because the path left was
        refused or withdrawn too, is withdrawn now.
        """
        for (family, prefix), (nlri, attributes) in deferred.items():
            selection = self._path_selection.get(family, {}).get(prefix)
            if selection is not None and selection.advertised:
                continue
            yield UpdateCollection([], [nlri], attributes)

    def _generate_updates(
        self, grouped: bool, paths_limit: dict[FamilyTuple, int], negotiated: Negotiated | None
    ) -> Iterator[UpdateCollection | RouteRefresh]:
        # Everything this batch will send is taken and replaced in one go, because the RIB
        # keeps accepting while we generate: add_to_rib, del_from_rib and resend() all run
        # from the reactor between two of our yields, and would otherwise change the
        # collections we are walking.
        attr_af_nlri = self._new_attr_af_nlri
        new_attr = self._new_attribute
        latest_routes = self._new_nlri
        self._new_nlri = {}
        self._new_attr_af_nlri = {}
        self._new_attribute = {}
        pending_withdraws = self._pending_withdraws
        self._pending_withdraws = {}
        refresh_families = self._refresh_families
        refresh_routes = self._take_refresh_routes()
        self._refresh_families = set()

        changed: dict[tuple[FamilyTuple, bytes], None] = {}
        # Route refresh goes first: the flush which asked for it comes, to the operator,
        # before anything they announced afterwards in the same reactor cycle.
        for afi, safi in refresh_families:
            yield RouteRefresh.make_route_refresh(afi, safi, RouteRefresh.BEGIN)
        for route in refresh_routes.values():
            family = route.nlri.family().afi_safi()
            if route.nlri.index() in pending_withdraws.get(family, {}):
                continue
            replacement = latest_routes.pop(route.index(), None)
            if replacement is not None:
                route = replacement
            yield from self._select_updates(
                [route],
                route.attributes,
                family,
                paths_limit.get(family, 0),
                grouped,
                negotiated,
                changed,
                replacement is None,
            )
        for afi, safi in refresh_families:
            yield RouteRefresh.make_route_refresh(afi, safi, RouteRefresh.END)

        # Withdraws go before announces, which preserves the order the operator asked for
        # and is what lets a withdrawal free a slot an announce in this same batch can use.
        # A dict rather than a set: which prefixes get backfilled is decided here, and the
        # order they are offered in should be the order they were withdrawn, not the order
        # their hashes happen to fall in.
        deferred: dict[tuple[FamilyTuple, bytes], tuple[NLRI, AttributeCollection]] = {}
        for family, withdrawals in pending_withdraws.items():
            limit = paths_limit.get(family, 0)
            yield from self._withdraw_updates(family, withdrawals, grouped, changed, (limit, negotiated, deferred))

        # The buckets go out in the order they were first created. A route queued A, B, A
        # has A's bucket before B's, so B would be sent last and stay with the peer.
        position = {attr_index: rank for rank, attr_index in enumerate(attr_af_nlri)}
        no_role = negotiated is None or negotiated.role == RoleValue.NO_ROLE
        for attr_index, per_family in attr_af_nlri.items():
            for family, routes in per_family.items():
                limit = paths_limit.get(family, 0)
                selected = self._still_wanted(routes, latest_routes, position, attr_index, no_role)
                if selected:
                    yield from self._select_updates(
                        selected, new_attr[attr_index], family, limit, grouped, negotiated, changed
                    )
        # Only prefixes touched by withdrawals need candidate promotion.
        yield from self._promote_paths(changed, paths_limit, grouped, negotiated)
        yield from self._replaced_or_withdrawn(deferred)

    @staticmethod
    def _still_wanted(
        routes: dict[bytes, Route],
        latest_routes: dict[bytes, Route],
        position: dict[bytes, int],
        attr_index: bytes,
        no_role: bool,
    ) -> list[Route]:
        """The routes of one attribute bucket which still go out in this batch.

        Role eligibility is a transition of the latest desired route, not the order in
        which its attribute buckets were first created. Without a role an earlier attribute
        set still goes out, as a redefinition always has, if the latest follows it.
        """
        return [
            route
            for index, route in routes.items()
            if index in latest_routes
            and (
                latest_routes[index] is route
                or (no_role and position[latest_routes[index].attributes.index()] > position[attr_index])
            )
        ]

    def _take_refresh_routes(self) -> dict[bytes, Route]:
        """The routes to replay in this batch, once each, the queue left empty for the next."""
        if self._membership_replay:
            self._membership_replay = False
            self._refresh_routes.extend(self.cached_routes(list(MEMBERSHIP_FILTERED_FAMILIES)))
        refresh_routes = {route.index(): route for route in self._refresh_routes}
        self._refresh_routes = []
        return refresh_routes

    def _export_allowed(self, route: Route, negotiated: Negotiated | None) -> bool:
        """Egress policy: what may leave towards this peer, checked as each route goes out."""
        return (
            self._community_allowed(route, negotiated)
            and self._otc_allowed(route, negotiated)
            and self._membership_allowed(route, negotiated)
        )

    def _membership_allowed(self, route: Route, negotiated: Negotiated | None) -> bool:
        """RFC 4684 5: a VPN route goes out only for a Route Target the peer is a member of."""
        if negotiated is None or not negotiated.filters_by_route_target:
            return True
        if route.nlri.family().afi_safi() not in MEMBERSHIP_FILTERED_FAMILIES:
            return True
        targets = route.attributes.route_targets()
        # Not optimised, on purpose: O(memberships x route targets) for each route, so
        # O(VPN routes x memberships x route targets) for a batch, and membership_changed()
        # replays the whole VPN adj-rib-out for any change. 200k routes and 2k memberships
        # is some 400M admits() per replay. The fix, if a large deployment needs it, is an
        # index by Route Target (exact match for a 96 bit membership, one table per prefix
        # length for the partial ones and the default) and the reverse, Route Target to the
        # routes carrying it, so a change replays only those routes. Left out because the
        # option is off by default and a few hundred memberships cost nothing.
        if self.membership is not None:
            for member in self.membership.cached_routes([RTC_FAMILY]):
                # the cache holds only RTC NLRI under the RTC family
                rtc = cast(RTC, member.nlri)
                if any(rtc.admits(target) for target in targets):
                    return True
        log.debug(
            lazymsg(
                'rib.route-target.refused neighbor={neighbor} family="{family}" prefix={prefix}',
                neighbor=negotiated.peer_address,
                family=route.nlri.family(),
                prefix=route.nlri,
            ),
            'rib',
        )
        return False

    def membership_changed(self) -> None:
        """The peer's membership changed: offer it the VPN routes again, admitted or withdrawn.

        A flag, not a resend: a peer sends its membership in as many UPDATEs as it likes, and
        each resend would queue the whole VPN table again before the next batch is built.
        """
        if self.enabled:
            self._membership_replay = True

    @staticmethod
    def _community_allowed(route: Route, negotiated: Negotiated | None) -> bool:
        if negotiated is None:
            return True
        community = route.attributes.community_forbids(negotiated)
        if not community:
            return True
        log.info(
            lazymsg(
                'rib.community.refused reason={community} neighbor={neighbor} learned-from={source} '
                'family="{family}" prefix={prefix}',
                community=community,
                neighbor=negotiated.peer_address,
                source=route.attributes.learned_from,
                family=route.nlri.family(),
                prefix=route.nlri,
            ),
            'rib',
        )
        return False

    @staticmethod
    def _otc_allowed(route: Route, negotiated: Negotiated | None) -> bool:
        if negotiated is None or route.attributes.otc_allowed(negotiated, route.nlri.family().afi_safi()):
            return True
        otc = route.attributes[Attribute.CODE.OTC]
        if isinstance(otc, OTCSelf) and otc.role != RoleValue.NO_ROLE and otc.role != negotiated.role:
            log.warning(
                lazymsg(
                    'rib.otc.refused reason=role-mismatch neighbor={neighbor} local-role={role} '
                    'expected-local-role={expected} family="{family}" prefix={prefix}',
                    neighbor=negotiated.neighbor.session.peer_address,
                    role=negotiated.role,
                    expected=otc.role,
                    family=route.nlri.family(),
                    prefix=route.nlri,
                ),
                'reactor',
            )
            return False
        value = negotiated.local_as if isinstance(otc, OTCSelf) else str(otc)
        log.warning(
            lazymsg(
                'rib.otc.refused reason=otc-restricted neighbor={neighbor} peer-role={role} peer-as=AS{asn} '
                'expected-peer-role=customer,rs-client family="{family}" prefix={prefix} route-otc=AS{otc}',
                neighbor=negotiated.neighbor.session.peer_address,
                role=negotiated.peer_role,
                asn=negotiated.peer_as,
                family=route.nlri.family(),
                prefix=route.nlri,
                otc=value,
            ),
            'reactor',
        )
        return False

    def _select_updates(
        self,
        routes: list[Route],
        attributes: AttributeCollection,
        family: FamilyTuple,
        limit: int,
        grouped: bool,
        negotiated: Negotiated | None,
        changed: dict[tuple[FamilyTuple, bytes], None],
        refresh: bool = False,
    ) -> Iterator[UpdateCollection]:
        eligible = []
        refused: list[NLRI] = []
        for route in routes:
            if not self._export_allowed(route, negotiated):
                # Invalidate held candidates as well as advertisements. Otherwise a
                # later withdrawal could promote a superseded, OTC-free candidate.
                tracked = bool(self._path_limit(route.nlri, limit, negotiated))
                if self._withdraw_path(route.nlri, advertised_only=True, tracked=tracked):
                    changed[(family, route.nlri.prefix_index())] = None
                    refused.append(route.nlri)
                continue
            eligible.append(route)
        # Every route here came out of one attribute bucket of one family, so the refusals
        # share both and can travel together. They still go out before the announcements
        # below, which is where they were emitted from before they were collected.
        yield from self._withdraw_collections(refused, attributes, grouped)
        selected = []
        grouped = grouped and family in (
            (AFI.ipv4, SAFI.unicast),
            (AFI.ipv4, SAFI.mcast_vpn),
            (AFI.ipv6, SAFI.mcast_vpn),
        )
        for route in eligible:
            route_limit = self._path_limit(route.nlri, limit, negotiated)
            if not self._admit_path(route, route_limit, refresh):
                continue
            if not route_limit and self._policy_may_refuse(family, negotiated):
                self._policy_advertised.setdefault(family, set()).add(route.index())
            if grouped:
                selected.append(route)
            else:
                yield from self._announce_updates([route], attributes, family, False)
        if selected:
            yield from self._announce_updates(selected, attributes, family, grouped)

    @staticmethod
    def _policy_may_refuse(family: FamilyTuple, negotiated: Negotiated | None) -> bool:
        """A route of this family sent now may be refused later, and must then be withdrawn."""
        if negotiated is None:
            return False
        if negotiated.filters_by_route_target and family in MEMBERSHIP_FILTERED_FAMILIES:
            return True
        return negotiated.role in (RoleValue.CUSTOMER, RoleValue.RS_CLIENT, RoleValue.PEER) and family in (
            (AFI.ipv4, SAFI.unicast),
            (AFI.ipv6, SAFI.unicast),
        )

    def _withdraw_updates(
        self,
        family: FamilyTuple,
        withdrawals: dict[bytes, tuple[NLRI, AttributeCollection]],
        grouped: bool,
        changed: dict[tuple[FamilyTuple, bytes], None],
        session: tuple[int, Negotiated | None, dict[tuple[FamilyTuple, bytes], tuple[NLRI, AttributeCollection]]],
    ) -> Iterator[UpdateCollection]:
        """The withdrawals of one family, as few UpdateCollection as they can share.

        Keyed by attribute index, because that is the one thing a withdrawal still carries:
        `messages()` drops the attributes of a unicast or multicast withdrawal, but an MP
        family which is neither sends them, so two withdrawals with different attributes are
        two different messages and must not be merged.

        Insertion order is kept within a group, and no withdrawal moves past an announcement:
        the caller emits every withdrawal before the first announce of the batch, except
        the ones `deferred` takes, which a held path may replace (_replaced_or_withdrawn).

        `session` is the family's paths limit, the session's Negotiated and `deferred`.
        """
        limit, negotiated, deferred = session
        batched: dict[bytes, tuple[AttributeCollection, list[NLRI]]] = {}
        for nlri, attributes in withdrawals.values():
            if family in self._path_selection:
                changed[(family, nlri.prefix_index())] = None
            route_limit = self._path_limit(nlri, limit, negotiated)
            # A path a limited peer was never sent has nothing to withdraw from it.
            if not self._withdraw_path(nlri, tracked=bool(route_limit)):
                continue
            # on the wire the path held replaces this one: it is withdrawn only if none goes out
            if self._paths_share_the_wire(nlri, negotiated) and self._held_paths(family, nlri.prefix_index()):
                deferred[(family, nlri.prefix_index())] = (nlri, attributes)
                continue
            if not grouped:
                yield UpdateCollection([], [nlri], attributes)
                continue
            entry = batched.get(attributes.index())
            if entry is None:
                batched[attributes.index()] = (attributes, [nlri])
                continue
            entry[1].append(nlri)
        for attributes, nlris in batched.values():
            yield UpdateCollection([], nlris, attributes)

    @staticmethod
    def _withdraw_collections(
        nlris: list[NLRI], attributes: AttributeCollection, grouped: bool
    ) -> Iterator[UpdateCollection]:
        """Withdrawals already known to share a family and an attribute set.

        Unlike `_announce_updates` there is no family test. What stops an announcement of
        ipv6 unicast from being grouped is the next hop, which one MP_REACH_NLRI carries once
        for every NLRI in it; a withdrawal has no next hop, so no family is excluded.
        """
        if not nlris:
            return
        if grouped:
            yield UpdateCollection([], nlris, attributes)
            return
        for nlri in nlris:
            yield UpdateCollection([], [nlri], attributes)

    @staticmethod
    def _announce_updates(
        routes: list[Route], attributes: AttributeCollection, family: FamilyTuple, grouped: bool
    ) -> Iterator[UpdateCollection]:
        if grouped and family in ((AFI.ipv4, SAFI.unicast), (AFI.ipv4, SAFI.mcast_vpn), (AFI.ipv6, SAFI.mcast_vpn)):
            announces = [RoutedNLRI(route.nlri, route.nexthop) for route in routes]
            yield UpdateCollection(announces, [], attributes)
            return
        for route in routes:
            yield UpdateCollection([RoutedNLRI(route.nlri, route.nexthop)], [], attributes)
