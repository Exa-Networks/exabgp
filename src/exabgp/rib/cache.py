"""store.py

Created by Thomas Mangin on 2009-11-05.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from typing import TYPE_CHECKING, Self, cast

from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.logger import lazymsg, log
from exabgp.protocol.family import FamilyTuple

if TYPE_CHECKING:
    from exabgp.bgp.message.update.nlri.nlri import NLRI
    from exabgp.rib.route import Route


class Cache:
    cache: bool
    enabled: bool
    families: set[FamilyTuple]
    _seen: dict[FamilyTuple, dict[bytes, Route]]

    def __init__(self, cache: bool, families: set[FamilyTuple], enabled: bool = True) -> None:
        self.cache = cache
        self.enabled = enabled
        self._seen = {}
        # self._seen[family][route-index] = route
        # nlri.index() would be a few bytes shorter than route.index() but ..
        # we need route.index() in other part of the code
        # we pre-compute route.index() so that it is only allocted once
        self.families = families

    # A copy holds its own copy of every table. Built by __init__ and then given the state:
    # copy's generic path calls the class with no argument, which a compiled class refuses
    # (plan/wip-mypyc.md). __getstate__ lists every attribute, the subclasses' included.
    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        copied = type(self)(self.cache, set(self.families), self.enabled)
        memo[id(self)] = copied
        state = cast(dict[str, object], self.__getstate__())
        for name, value in state.items():
            setattr(copied, name, deepcopy(value, memo))
        return copied

    def clear_cache(self) -> None:
        self._seen = {}

    def delete_cached_family(self, families: set[FamilyTuple]) -> None:
        for family in list(self._seen.keys()):
            if family not in families:
                del self._seen[family]

    def cached_routes(
        self,
        families: list[FamilyTuple] | None = None,
    ) -> Iterator[Route]:
        """Yield all cached routes (announces only).

        Cache only stores announced routes. Withdraws remove routes from cache.
        """
        if not self.enabled:
            return
        # families can be None or []
        requested_families = self.families if families is None else set(families).intersection(self.families)

        # we use list() to make a snapshot of the data at the time we run the command
        for family in requested_families:
            yield from list(self._seen.get(family, {}).values())

    def announced_at(self, index: bytes) -> Route | None:
        """The cached route with this index, among the families cached_routes() yields."""
        if not self.enabled:
            return None
        for family in self.families:
            route = self._seen.get(family, {}).get(index)
            if route is not None:
                return route
        return None

    def in_cache(self, route: Route) -> bool:
        """Check if route is already in cache (for announce deduplication).

        Only used from add_to_rib() which handles announces.
        """
        if not self.enabled or not self.cache:
            return False

        cached = self._seen.get(route.nlri.family().afi_safi(), {}).get(route.index(), None)
        if not cached:
            return False

        if cached.attributes.index() != route.attributes.index():
            return False

        # Use route.nexthop (nexthop is stored in Route, not NLRI)
        #
        # An error comparing the two next hops used to fall through to `return True`, and
        # True is read by outgoing.py as permission to skip the announce. Nothing reaches
        # that today, as Route.nexthop always exists and every IP, NoNextHop included, has
        # index(); if a next hop without it ever appears, it must not drop the route.
        #
        # False is the safe direction for a deduplication check which cannot answer: it
        # re-announces something the peer may already have, where True loses a route the
        # peer never gets. Saying so in the log too, because reaching here at all means
        # a next hop shaped differently from what this function expects.
        try:
            cached_nexthop = cached.nexthop
            route_nexthop = route.nexthop
            if cached_nexthop.index() != route_nexthop.index():
                return False
        except AttributeError as exc:
            log.debug(
                lazymsg('cache.nexthop.incomparable error={error}', error=str(exc)),
                'rib',
            )
            return False

        return self._same_nlri(cached.nlri, route.nlri)

    @staticmethod
    def _same_nlri(cached: NLRI, nlri: NLRI) -> bool:
        """Whether two NLRI of one index are also the same bytes for the peer.

        The index is the route key, which leaves out what an NLRI only carries: the labels
        of a labelled route, the TEID, QFI and addresses of a MUP Type 1 ST route. A change
        of those alone is a route the peer does not have. Asked last, so only a route which
        is otherwise a duplicate is packed.
        """
        if cached is nlri:
            return True
        return bytes(cached.pack_nlri(Negotiated.UNSET)) == bytes(nlri.pack_nlri(Negotiated.UNSET))

    @staticmethod
    def _make_index(nlri: NLRI) -> bytes:
        """Compute cache index for an NLRI (family prefix + nlri index)."""
        afi, safi = nlri.family().afi_safi()
        return b'%02x%02x' % (afi.value, safi.value) + nlri.index()

    def update_cache(self, route: Route) -> None:
        """Add announced route to cache.

        Only used from _update_rib() which handles announces.
        For withdraws, use update_cache_withdraw().
        """
        if not self.enabled or not self.cache:
            return

        nlri = route.nlri
        family = nlri.family().afi_safi()
        index = route.index()

        # Store route in cache (announces only)
        self._seen.setdefault(family, {})[index] = route

    # remove a route from cache (for withdrawals)
    def update_cache_withdraw(self, nlri: NLRI) -> None:
        if not self.enabled or not self.cache:
            return

        family = nlri.family().afi_safi()
        index = self._make_index(nlri)

        if family in self._seen:
            self._seen[family].pop(index, None)
