"""install.py

Make the neighbors a configuration read with the grammar describes, as the legacy parser
made them at the end of a neighbor section (ParseNeighbor._post_finalize).

Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

from copy import deepcopy

from exabgp.bgp.message.operational import OperationalFamily
from exabgp.bgp.neighbor import Neighbor
from exabgp.bgp.neighbor.settings import NeighborSettings
from exabgp.protocol.family import FamilyTuple
from exabgp.protocol.ip import IPRange

# a neighbor, and the operational messages to send it
Prepared = tuple[Neighbor, list[OperationalFamily]]


def _init(neighbor: Neighbor, operational: list[OperationalFamily]) -> None:
    families = neighbor.families()
    for route in neighbor.routes:
        if route.nlri.family().afi_safi() in families:
            neighbor.rib.outgoing.add_to_rib_watchdog(route)
    for message in operational:
        family = message.family()
        if family not in families:
            continue
        if message.NAME == 'ASM':
            neighbor.asm[family] = message
        else:
            neighbor.messages.append(message)


def session_of(neighbor: Neighbor, family: FamilyTuple) -> Neighbor:
    """One session of a multi-session neighbor: the neighbor with this family alone.

    draft-ietf-idr-bgp-multisession-07 groups sessions by their MULTIPROTOCOL capability, one
    family each (trivial groups), so the session advertises its family and no other: its
    name, its RIB, its ADD-PATH and next-hop families all follow from it.
    """
    session = deepcopy(neighbor)
    for other in neighbor.families():
        if other != family:
            session.remove_family(other)
    for other in neighbor.addpaths():
        if other != family:
            session.remove_addpath(other)
    for afi, safi, nexthop_afi in neighbor.nexthops():
        if (afi, safi) != family:
            session.remove_nexthop(afi, safi, nexthop_afi)
    return session


def prepare(neighbor_settings: list[NeighborSettings]) -> list[Prepared]:
    """The neighbors, one per family for a multi-session neighbor, with no RIB yet.

    make_rib() gives a neighbor the tables RIB._cache kept for its name, those of the running
    session. Whatever can refuse a configuration comes before it: this, then api_error().
    """
    prepared: list[Prepared] = []
    for each in neighbor_settings:
        neighbor = Neighbor.from_settings(each, rib=False)
        neighbor.routes = [neighbor.resolve_self(route) for route in neighbor.routes]
        # the peer-address of a configured neighbor is always a range, read by IP_RANGE
        assert isinstance(neighbor.session.peer_address, IPRange)
        neighbor.range_size = neighbor.session.peer_address.mask.size()
        if neighbor.capability.multi_session.is_enabled() and len(neighbor.families()) > 1:
            sessions = [session_of(neighbor, family) for family in neighbor.families()]
        else:
            sessions = [neighbor]
        prepared.extend((session, each.operational) for session in sessions)
    return prepared


def by_name(prepared: list[Prepared]) -> dict[str, Neighbor]:
    return {neighbor.name(): neighbor for neighbor, _ in prepared}


def install(prepared: list[Prepared]) -> None:
    """Give each neighbor its RIB, its routes and its messages: the running sessions change here."""
    for neighbor, operational in prepared:
        neighbor.make_rib()
        _init(neighbor, operational)
