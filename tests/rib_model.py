"""The peer of an outgoing RIB, for the tests which play random sequences of operations on one.

The peer decodes what `OutgoingRIB.updates()` yields as RFC 4271 and RFC 7313 say, so a test can
compare what it holds with what the operator asked for, whatever the RIB did in between.

A sequence is made from a seed, so a failure names one which can be run again, and is cut down
to the operations it needs before it is reported.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.message.update.attribute.collection import AttributeCollection
from exabgp.bgp.message.update.attribute.med import MED
from exabgp.bgp.message.update.collection import UpdateCollection
from exabgp.bgp.message.update.nlri.cidr import CIDR
from exabgp.bgp.message.update.nlri.inet import INET
from exabgp.bgp.message.update.nlri.nlri import NLRI
from exabgp.bgp.message.update.nlri.qualifier.path import PathInfo
from exabgp.protocol.family import AFI, SAFI, FamilyTuple
from exabgp.protocol.ip import IP
from exabgp.rib.outgoing import OutgoingRIB
from exabgp.rib.route import Route

IPV4: FamilyTuple = (AFI.ipv4, SAFI.unicast)
IPV6: FamilyTuple = (AFI.ipv6, SAFI.unicast)
PREFIXES = ['10.0.0.0', '10.0.1.0', '2001:db8::']

# a batch of these tests is a few dozen updates: a generator still going after these never ends
UPDATES_MAX = 1000

Operation = tuple[Any, ...]
Key = tuple[FamilyTuple, bytes]
Value = tuple[bytes, bytes]


def make_route(prefix: int, med: int, nexthop: int = 0, path: int | None = None) -> Route:
    ipv6 = ':' in PREFIXES[prefix]
    qualifiers = {} if path is None else {'path_info': PathInfo.make_from_integer(path)}
    cidr = CIDR.create_cidr(IP.pton(PREFIXES[prefix]), 24)
    nlri = INET.from_cidr(cidr, AFI.ipv6 if ipv6 else AFI.ipv4, SAFI.unicast, **qualifiers)
    attributes = AttributeCollection()
    attributes.add(MED.from_int(med))
    address = f'2001:db8::{nexthop + 1}' if ipv6 else f'192.0.2.{nexthop + 1}'
    return Route(nlri, attributes, nexthop=IP.from_string(address))


def value_of(route: Route) -> Value:
    return (route.attributes.index(), route.nexthop.index())


class ModelPeer:
    """What the peer holds; without ADD-PATH on the wire it holds one route for each prefix."""

    def __init__(self, addpath: bool = True) -> None:
        self.addpath = addpath
        self.table: dict[Key, Value] = {}
        self.stale: dict[FamilyTuple, set[Key]] = {}

    def key(self, nlri: NLRI) -> Key:
        return nlri.family().afi_safi(), nlri.index() if self.addpath else nlri.prefix_index()

    def receive(self, update: UpdateCollection | RouteRefresh) -> None:
        if isinstance(update, RouteRefresh):
            self._refresh(update)
            return
        for nlri in update.withdraws:
            key = self.key(nlri)
            self.table.pop(key, None)
            self.stale.get(key[0], set()).discard(key)
        for routed in update.announces:
            key = self.key(routed.nlri)
            self.table[key] = (update.attributes.index(), routed.nexthop.index())
            self.stale.get(key[0], set()).discard(key)

    def _refresh(self, update: RouteRefresh) -> None:
        """RFC 7313 4: what was held at the BoRR and not sent again goes with the EoRR."""
        family = (update.afi, update.safi)
        if update.reserved == RouteRefresh.BEGIN:
            self.stale[family] = {key for key in self.table if key[0] == family}
            return
        for key in self.stale.pop(family):
            self.table.pop(key, None)


class Link:
    """The updates of a RIB on their way to its peer, one at a time or all of them."""

    def __init__(self, rib: OutgoingRIB, peer: ModelPeer, *arguments: Any) -> None:
        self.rib = rib
        self.peer = peer
        self.arguments = arguments
        self.batch: Any = None

    def step(self, count: int) -> bool:
        """Send up to `count` updates, False when nothing is left to send."""
        for _ in range(count):
            if self.batch is None:
                if not self.rib.pending():
                    return False
                self.batch = self.rib.updates(*self.arguments)
            update = next(self.batch, None)
            if update is None:
                self.batch = None
                continue
            self.peer.receive(update)
        return True

    def drain(self) -> None:
        # not in the assert, which python -O leaves out
        more = self.step(UPDATES_MAX)
        assert not more, 'updates never end'

    def cut(self, peer: ModelPeer) -> None:
        """The session is lost. What the sending loop still takes is for nobody."""
        if self.batch is not None:
            left = list(self.batch)
            assert not left, 'a batch ends with its session'
        self.batch = None
        self.peer = peer


def play(
    sequences: int,
    draw: Callable[[random.Random], list[Operation]],
    run: Callable[[list[Operation]], None],
) -> None:
    """Run that many random sequences, reporting the first to fail with only what it needs."""

    def failure(operations: list[Operation]) -> str:
        try:
            run(operations)
        except AssertionError as exc:
            return str(exc).splitlines()[0] or 'an assertion failed'
        return ''

    for seed in range(sequences):
        operations = draw(random.Random(seed))
        if not failure(operations):
            continue
        position = 0
        while position < len(operations):
            shorter = operations[:position] + operations[position + 1 :]
            if failure(shorter):
                operations = shorter
            else:
                position += 1
        raise AssertionError(f'seed {seed}: {failure(operations)} after {operations}')
