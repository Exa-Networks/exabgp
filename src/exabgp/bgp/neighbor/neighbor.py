"""neighbor.py

Created by Thomas Mangin on 2009-11-05.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import json
from collections import Counter, deque
from datetime import timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from exabgp.bgp.message import Message
from exabgp.bgp.message.open.capability import AddPath
from exabgp.bgp.message.open.capability.capability import CapabilityCode
from exabgp.bgp.message.open.capability.role import RoleValue
from exabgp.bgp.message.open.holdtime import HoldTime
from exabgp.bgp.message.operational import Operational
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.message.update.attribute import Attribute
from exabgp.bgp.message.update.attribute.aspath import SEQUENCE, ASPath
from exabgp.bgp.message.update.attribute.nexthop import NextHop
from exabgp.bgp.message.update.attribute.otc import OTCSelf
from exabgp.bgp.neighbor.capability import GRACEFUL_RESTART_MAX_TIME, GracefulRestartConfig, NeighborCapability
from exabgp.bgp.neighbor.session import Session
from exabgp.protocol.family import AFI, SAFI, Family, FamilyTuple
from exabgp.protocol.ip import IP
from exabgp.rib import RIB
from exabgp.util.intvalue import json_number

if TYPE_CHECKING:
    from exabgp.bgp.neighbor.settings import NeighborSettings
    from exabgp.rib.route import Route


# The definition of a neighbor (from reading the configuration)
class Neighbor:
    _GLOBAL: ClassVar[dict[str, int]] = {'uid': 1}

    # Singleton empty neighbor (initialized after class definition)
    EMPTY: ClassVar[Neighbor]

    # Session (connection-related) configuration
    session: Session

    # BGP policy configuration (non-session)
    description: str
    hold_time: HoldTime
    rate_limit: int
    host_name: str
    domain_name: str
    group_updates: bool
    as_set: str
    tunnel_encapsulation: str
    route_target_filter: bool
    enforce_first_as: bool
    flow_validation: str
    auto_flush: bool
    adj_rib_in: bool
    adj_rib_out: bool
    manual_eor: bool
    shutdown: bool

    # Other instance attributes
    api: dict[str, Any]
    capability: NeighborCapability
    range_size: int
    generated: bool
    _families: list[FamilyTuple]
    _nexthop: list[tuple[AFI, SAFI, AFI]]
    _addpath: list[FamilyTuple]
    prefix_limit: dict[FamilyTuple, int]
    rib: RIB
    routes: list[Route]
    previous: Neighbor | None
    eor: deque[Family]
    asm: dict[FamilyTuple, Operational]
    messages: deque[Operational]
    refresh: deque[RouteRefresh]
    counter: Counter[str]
    uid: str

    def __init__(self) -> None:
        # Session (connection-related) configuration
        self.session = Session()

        # BGP policy configuration
        self.description = ''
        self.hold_time = HoldTime(180)
        self.rate_limit = 0
        self.host_name = ''
        self.domain_name = ''
        self.group_updates = True
        self.as_set = 'withdraw'
        # RFC 9012 11: 'auto' filters a received Tunnel Encapsulation attribute on EBGP only
        self.tunnel_encapsulation = 'auto'
        # RFC 4684 5: the VPN routes are not filtered by the peer's membership unless asked
        self.route_target_filter = False
        # RFC 8955 6: the leftmost AS of an EBGP route is the peer's, unless it is a route server
        self.enforce_first_as = True
        # RFC 8955 6: off unless asked, many flow specifications arrive with no unicast route
        self.flow_validation = 'disable'
        self.auto_flush = True
        self.adj_rib_in = True
        self.adj_rib_out = True
        self.manual_eor = False
        # start administratively disabled, until `peer <ip> enable` (issue #1013)
        self.shutdown = False

        # API configuration
        self.api: dict[str, Any] = {}

        # Capability configuration (typed dataclass)
        self.capability = NeighborCapability()

        self.range_size = 1

        # True for neighbors dynamically created from a range (won't restart on disconnect)
        self.ephemeral = False

        self._families = []
        self._nexthop = []
        self._addpath = []
        # RFC 4486 4: per family, the most routes the peer may hold with us before (6, 1).
        # Not in __eq__: the peer never learns it, so a reload applies it without a reset
        self.prefix_limit = {}
        # Create disabled RIB with placeholder name - will be enabled by make_rib()
        self.rib = RIB.make_rib(
            name=f'disabled-{self._GLOBAL["uid"]}',
            adj_rib_in=True,
            adj_rib_out=True,
            families=set(),
            enabled=False,
        )

        # The routes we have parsed from the configuration
        self.routes = []
        self.previous = None

        self.eor = deque()
        self.asm = {}

        self.messages = deque()
        self.refresh = deque()

        self.counter = Counter()
        # It is possible to :
        # - have multiple exabgp toward one peer on the same host ( use of pid )
        # - have more than once connection toward a peer
        # - each connection has it own neihgbor (hence why identificator is not in Protocol)
        self.uid = f'{self._GLOBAL["uid"]}'
        self._GLOBAL['uid'] += 1

    @classmethod
    def _create_empty(cls) -> Neighbor:
        """Create the empty neighbor singleton. Called once at module load.

        Used for:
        - Decoding messages (transcoder)
        - Early connection rejection (incoming.py)

        Does NOT support ip_self() - will fail if called.
        """
        return cls()

    @classmethod
    def from_settings(cls, settings: NeighborSettings, rib: bool = True) -> Neighbor:
        """Create Neighbor from validated settings.

        This factory method enables programmatic Neighbor creation without
        parsing config files. Useful for testing and API-driven creation.

        Args:
            settings: NeighborSettings with required fields populated.
            rib: make the RIB now; the configuration makes it once multi-session is split

        Returns:
            Configured Neighbor instance with RIB enabled.

        Raises:
            ValueError: If settings validation fails.
        """
        error = settings.validate()
        if error:
            raise ValueError(error)

        neighbor = cls()

        # Create Session from settings (this calls session.infer())
        neighbor.session = Session.from_settings(settings.session)

        # Set BGP policy attributes
        neighbor.description = settings.description
        neighbor.hold_time = HoldTime(settings.hold_time)
        neighbor.rate_limit = settings.rate_limit
        neighbor.host_name = settings.host_name
        neighbor.domain_name = settings.domain_name
        neighbor.group_updates = settings.group_updates
        neighbor.as_set = settings.as_set
        neighbor.tunnel_encapsulation = settings.tunnel_encapsulation
        neighbor.route_target_filter = settings.route_target_filter
        neighbor.enforce_first_as = settings.enforce_first_as
        neighbor.flow_validation = settings.flow_validation
        neighbor.auto_flush = settings.auto_flush
        neighbor.adj_rib_in = settings.adj_rib_in
        neighbor.adj_rib_out = settings.adj_rib_out
        neighbor.manual_eor = settings.manual_eor
        neighbor.shutdown = settings.shutdown

        # Set capability (copy to avoid sharing mutable object)
        neighbor.capability = settings.capability.copy()

        # Add families
        for family in settings.families:
            neighbor.add_family(family)
        for afi, safi, nhafi in settings.nexthops:
            neighbor.add_nexthop(afi, safi, nhafi)
        for family in settings.addpaths:
            neighbor.add_addpath(family)

        # Set routes
        neighbor.routes = list(settings.routes)

        # Set API
        neighbor.api = dict(settings.api)
        neighbor.prefix_limit = dict(settings.prefix_limit)

        # Call infer for graceful_restart time derivation
        neighbor.infer()

        # Initialize RIB with families, unless the caller has more to decide first
        if rib:
            neighbor.make_rib()

        return neighbor

    def infer(self) -> None:
        # Delegate session-related inference to Session
        self.session.infer()

        # If graceful-restart is enabled but time is 0, use hold-time, which can be up to
        # 65535 where the Restart Time has twelve bits (RFC 4724 3): the most it can say
        if self.capability.graceful_restart.is_enabled() and self.capability.graceful_restart.time == 0:
            restart_time = min(int(self.hold_time), GRACEFUL_RESTART_MAX_TIME)
            self.capability.graceful_restart = GracefulRestartConfig.with_time(restart_time)

    def id(self) -> str:
        return f'neighbor-{self.uid}'

    # This set must be unique between peer, not full draft-ietf-idr-bgp-multisession-07
    def index(self) -> bytes:
        if self.session.listen != 0:
            return f'peer-ip {self.session.peer_address} listen {self.session.listen}'.encode()
        return self.name().encode()

    def make_rib(self) -> None:
        self.rib.enable(self.name(), self.adj_rib_in, self.adj_rib_out, set(self._families))

    # will resend all the routes once we reconnect
    def reset_rib(self) -> None:
        self.rib.reset()
        self.messages = deque()
        self.refresh = deque()

    # back to square one, all the routes are removed
    def clear_rib(self) -> None:
        self.rib.clear()
        self.messages = deque()
        self.refresh = deque()

    def name(self) -> str:
        if self.capability.multi_session.is_enabled():
            session = '/'.join(f'{afi.name()}-{safi.name()}' for (afi, safi) in self.families())
        else:
            session = 'in-open'
        local_addr = 'auto' if self.session.auto_discovery else self.session.local_address
        local_as = self.session.local_as if self.session.local_as else 'auto'
        peer_as = self.session.peer_as if self.session.peer_as else 'auto'
        # Two neighbours may share a link-local address on different links, so the
        # interface is part of who they are. It is only appended when set, leaving
        # the name of every other neighbour as it was.
        interface = f' source-interface {self.session.source_interface}' if self.session.source_interface else ''
        return f'neighbor {self.session.peer_address} local-ip {local_addr} local-as {local_as} peer-as {peer_as} router-id {self.session.router_id} family-allowed {session}{interface}'

    def families(self) -> list[FamilyTuple]:
        # this list() is important .. as we use the function to modify self._families
        return list(self._families)

    def nexthops(self) -> list[tuple[AFI, SAFI, AFI]]:
        # this list() is important .. as we use the function to modify self._nexthop
        return list(self._nexthop)

    def addpaths(self) -> list[FamilyTuple]:
        # this list() is important .. as we use the function to modify self._add_path
        return list(self._addpath)

    def add_family(self, family: FamilyTuple) -> None:
        # the families MUST be sorted for neighbor indexing name to be predictable for API users
        # this list() is important .. as we use the function to modify self._families
        if family not in self.families():
            afi, safi = family
            d: dict[AFI, list[SAFI]] = {}
            d[afi] = [
                safi,
            ]
            for afi, safi in self._families:
                d.setdefault(afi, []).append(safi)
            self._families = [(afi, safi) for afi in sorted(d) for safi in sorted(d[afi])]

    def add_nexthop(self, afi: AFI, safi: SAFI, nhafi: AFI) -> None:
        if (afi, safi, nhafi) not in self._nexthop:
            self._nexthop.append((afi, safi, nhafi))

    def add_addpath(self, family: FamilyTuple) -> None:
        # the families MUST be sorted for neighbor indexing name to be predictable for API users
        # this list() is important .. as we use the function to modify self._add_path
        if family not in self.addpaths():
            afi, safi = family
            d: dict[AFI, list[SAFI]] = {}
            d[afi] = [
                safi,
            ]
            for afi, safi in self._addpath:
                d.setdefault(afi, []).append(safi)
            self._addpath = [(afi, safi) for afi in sorted(d) for safi in sorted(d[afi])]

    def remove_family(self, family: FamilyTuple) -> None:
        if family in self.families():
            self._families.remove(family)

    def remove_nexthop(self, afi: AFI, safi: SAFI, nhafi: AFI) -> None:
        if (afi, safi, nhafi) in self.nexthops():
            self._nexthop.remove((afi, safi, nhafi))

    def remove_addpath(self, family: FamilyTuple) -> None:
        if family in self.addpaths():
            self._addpath.remove(family)

    def missing(self) -> str:
        return self.session.missing()

    # This function only compares the neighbor BUT NOT ITS ROUTES
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Neighbor):
            return False
        # Comparing local_address is skipped in the case where either
        # peer is configured to auto discover its local address. In
        # this case it can happen that one local_address is None and
        # the other one will be set to the auto disocvered IP address.
        auto_discovery = self.session.auto_discovery or other.session.auto_discovery
        return (
            self.session.router_id == other.session.router_id
            and self.session.local_as == other.session.local_as
            and self.session.peer_address == other.session.peer_address
            and self.session.peer_as == other.session.peer_as
            and self.session.passive == other.session.passive
            and self.session.listen == other.session.listen
            and self.session.connect == other.session.connect
            and self.hold_time == other.hold_time
            and self.rate_limit == other.rate_limit
            and self.host_name == other.host_name
            and self.domain_name == other.domain_name
            and self.session.md5_password == other.session.md5_password
            and self.session.md5_base64 == other.session.md5_base64
            and self.session.md5_ip == other.session.md5_ip
            and self.session.tcp_ao_keyid == other.session.tcp_ao_keyid
            and self.session.tcp_ao_algorithm == other.session.tcp_ao_algorithm
            and self.session.tcp_ao_password == other.session.tcp_ao_password
            and self.session.tcp_ao_base64 == other.session.tcp_ao_base64
            and self.session.source_interface == other.session.source_interface
            and self.session.incoming_ttl == other.session.incoming_ttl
            and self.session.outgoing_ttl == other.session.outgoing_ttl
            # Only the two role settings carried in the OPEN belong here. Reactor.reload()
            # reestablishes any neighbour comparing unequal, so adding `role_otc` or
            # `role_add_meta` would drop a session to change what the serializer marks or
            # which keys the API prints. Both are applied live through reconfigure().
            and self.session.role == other.session.role
            and self.session.role_strict == other.session.role_strict
            and self.session.confederation == other.session.confederation
            and self.session.confederation_members == other.session.confederation_members
            and self.group_updates == other.group_updates
            and self.as_set == other.as_set
            and self.tunnel_encapsulation == other.tunnel_encapsulation
            and self.route_target_filter == other.route_target_filter
            and self.enforce_first_as == other.enforce_first_as
            and self.flow_validation == other.flow_validation
            and self.auto_flush == other.auto_flush
            and self.adj_rib_in == other.adj_rib_in
            and self.adj_rib_out == other.adj_rib_out
            and (auto_discovery or self.session.local_address == other.session.local_address)
            and self.capability == other.capability
            and self.session.auto_discovery == other.session.auto_discovery
            and self.families() == other.families()
            # what the OPEN advertises for each family. Not prefix_limit: it is ours alone, the
            # peer never learns it, and reconfigure() applies it to the running session
            and sorted(self.addpaths()) == sorted(other.addpaths())
            and sorted(self.nexthops()) == sorted(other.nexthops())
        )

    def __ne__(self, other: object) -> bool:
        return not self == other

    def next_hop_refused(self, nexthop: IP) -> str:
        """Why a route with this next-hop can not be announced to this neighbor, '' when it can.

        A link-local next-hop reaches only the peer sharing the link, and only with the
        link-local next-hop capability. Configuration validation refused it, the API did
        not: `announce route 2001:db8::/32 next-hop fe80::1` raised when the RIB packed it.
        """
        if not nexthop.is_link_local():
            return ''
        if not self.capability.link_local_nexthop.is_enabled():
            return f'next-hop {nexthop} is link-local but the link-local next-hop capability is not enabled'
        # draft-ietf-idr-linklocal-capability 4: "Link-Local IPv6 next hops MUST NOT be
        # included" towards a peer more than one hop away. The encoder would withhold it.
        if self.is_multihop():
            return f'next-hop {nexthop} is link-local and can not reach the multihop peer {self.session.peer_address}'
        return ''

    def is_multihop(self) -> bool:
        """The peer may be more than one hop away: outgoing-ttl was set above one.

        exabgp has no interface table, so a session without outgoing-ttl is taken to be
        with a peer on the link, as it always has been.
        """
        ttl = self.session.outgoing_ttl
        return ttl is not None and ttl > 1

    def next_hop_is_the_peer(self, route: Route) -> str:
        """Why the next-hop of this route may not go to this neighbor, '' when it may.

        RFC 4271 5.1.3: "A route originated by a BGP speaker SHALL NOT be advertised to a
        peer using an address of that peer as NEXT_HOP". The next-hop of a route is the one
        of NEXT_HOP and of MP_REACH_NLRI alike, the RD of a VPN next-hop being added when it
        is packed. A flow route is left alone: its next-hop is where traffic is redirected.

        The route is the one given, `next-hop self` not resolved yet: self is our address,
        and so is the local-address written out, even when it is also the peer's (both
        ends of a session on one host, as the functional tests run).
        """
        if route.nlri.safi in FLOW_SAFIS:
            return ''
        peer = self.session.peer_address
        local = self.session.local_address
        candidates: list[IP] = [route.nexthop]
        attribute = route.attributes.parsed(NextHop)
        if attribute is None:
            # none, or one written as octets, which is sent as written and may be no address:
            # it does not give MP_REACH_NLRI the next-hop which a route needs there
            if Attribute.CODE.NEXT_HOP in route.attributes and route.nexthop is IP.NoNextHop:
                return f'{route.nlri} has its next-hop as attribute 0x03 only, it needs a next-hop'
        elif not attribute.SELF:
            candidates.append(IP.create_ip(attribute.pack_ip()))
        for nexthop in candidates:
            if nexthop.SELF or not nexthop.resolved:
                continue
            if _same_address(nexthop, peer) and not _same_address(nexthop, local):
                return f'next-hop {nexthop} is an address of the peer {peer} (RFC 4271 5.1.3)'
        return ''

    def as_path_not_ours(self, route: Route) -> str:
        """Why the AS_PATH of this route is not what RFC 4271 5.1.2 has us send, '' when it is.

        An originated route goes to an external peer with our AS first, in an AS_SEQUENCE.
        exabgp sends a configured AS_PATH as written, on purpose (route servers, injectors),
        so this is a warning for the operator and not a refusal. Without an AS_PATH, our AS
        is added when the route is packed. A Member-AS of our confederation is not external.
        """
        session = self.session
        if not session.local_as or not session.peer_as or session.local_as == session.peer_as:
            return ''
        if session.in_confederation(session.peer_as):
            return ''
        # none, or one written as octets: those are sent as written, whatever they hold
        as_path = route.attributes.parsed(ASPath)
        if as_path is None:
            return ''
        ours = session.open_asn()
        segments = as_path.aspath
        if segments and segments[0].ID == SEQUENCE.ID and len(segments[0]) and segments[0][0] == ours:
            return ''
        shown = as_path.string() or '[ ]'
        return f'as-path {shown} to external peer {session.peer_address} does not start with our AS {ours}'

    def ip_self(self, afi: AFI) -> IP:
        chosen = self.session.ip_self(afi)
        if not chosen.is_link_local():
            return chosen

        # An address with link scope reaches the peer sharing the link and nobody
        # beyond it, and only when the link-local next-hop capability is in use.
        # Refuse rather than announce a next-hop the peer can not resolve: routes
        # injected through the API never went through configuration validation.
        if not self.capability.link_local_nexthop.is_enabled():
            raise TypeError(
                'use of "next-hop self": the local-address is link-local but the link-local next-hop capability is not enabled',
            )
        if self.is_multihop():
            raise TypeError(
                'use of "next-hop self": a link-local local-address can not be used on a multihop session',
            )
        return chosen

    def resolve_self(self, route: Route) -> Route:
        otc = route.attributes.get(Attribute.CODE.OTC)
        if isinstance(otc, OTCSelf) and otc.role != RoleValue.NO_ROLE:
            if self.session.role == RoleValue.NO_ROLE:
                raise ValueError(f'otc {otc.role} requires a configured local role')
            if otc.role != self.session.role:
                raise ValueError(f'otc {otc.role} does not match configured local role {self.session.role}')

        nexthop = route.nexthop  # Use route.nexthop, not nlri.nexthop

        # A next hop the operator wrote is sent as written, whoever it belongs to. This is by
        # design: exabgp injects routes on behalf of other routers, so it is not "the
        # advertising PE" of RFC 7432 11.1, which the ledger records as not-applicable.
        if not nexthop.SELF:
            return route

        # Skip if already resolved
        if nexthop.resolved:
            return route

        # Resolve nexthop to concrete IP (immutable - returns new IP, doesn't mutate)
        neighbor_self = self.ip_self(route.nlri.afi)
        resolved_ip = nexthop.resolve(neighbor_self)
        # nexthop.SELF is True and not resolved, so resolve() returns concrete IP
        assert resolved_ip is not None

        # Create new route with resolved nexthop (no deepcopy needed!)
        new_route = route.with_nexthop(resolved_ip)

        # Handle NEXT_HOP attribute if present (IPv4 unicast/multicast legacy attribute)
        if Attribute.CODE.NEXT_HOP in route.attributes:
            from exabgp.bgp.message.update.attribute.collection import AttributeCollection
            from exabgp.bgp.message.update.attribute.nexthop import NextHopSelf

            nh_attr = route.attributes[Attribute.CODE.NEXT_HOP]
            if isinstance(nh_attr, NextHopSelf) and nh_attr.SELF and not nh_attr.resolved:
                # Resolve attribute (immutable - returns new NextHop)
                resolved_nh_attr = nh_attr.resolve(neighbor_self)
                # Create new attribute collection with resolved nexthop
                new_attrs = AttributeCollection()
                for code, attr in route.attributes.items():
                    if code == Attribute.CODE.NEXT_HOP:
                        new_attrs.add(resolved_nh_attr)
                    else:
                        new_attrs.add(attr)
                # Return route with both resolved nexthop and resolved attribute
                from exabgp.rib.route import Route

                return Route(new_route.nlri, new_attrs, nexthop=resolved_ip)

        return new_route

    def __str__(self) -> str:
        return NeighborTemplate.configuration(self, False)


# A flow route's next-hop is the redirection target of RFC 7674, not a route to the peer.
FLOW_SAFIS = frozenset({SAFI.flow_ip, SAFI.flow_vpn})

# RFC 4291 2.5.5.2: an IPv4-mapped IPv6 address is ::ffff:<IPv4>.
IPV4_MAPPED_PREFIX = bytes(10) + b'\xff\xff'


def _same_address(nexthop: IP, peer: IP) -> bool:
    """Whether the next-hop is the address of the peer, also as an IPv4-mapped IPv6 address."""
    packed = bytes(nexthop.pack_ip())
    peer_packed = bytes(peer.pack_ip())
    if not packed or not peer_packed:
        return False
    if len(packed) == 16 and len(peer_packed) == 4 and packed[:12] == IPV4_MAPPED_PREFIX:
        packed = packed[12:]
    return packed == peer_packed


def _en(value: bool | None) -> str:
    if value is None:
        return 'n/a'
    return 'enabled' if value else 'disabled'


def _pr(value: Any) -> str:
    if value is None:
        return 'n/a'
    return str(value)


def _addpath(send: bool, receive: bool) -> str:
    if send and receive:
        return 'send/receive'
    if send:
        return 'send'
    if receive:
        return 'receive'
    return 'disabled'


class NeighborTemplate:
    extensive_kv: ClassVar[str] = '   %-20s %15s %15s %15s'
    extensive_template: ClassVar[str] = """\
Neighbor {peer-address}

    Session                        Local
{local-address}
{state}
{duration}

    Setup                          Local          Remote
{as}
{id}
{hold}

    Capability                     Local          Remote
{capabilities}

    Families                       Local          Remote        Add-Path
{families}

    Message Statistic               Sent        Received
{messages}

    Prefix Statistic
{prefixes}
""".replace('\t', '  ')

    # the columns of 4.2 and 5.0, and no more: what parses them counts from the right. The JSON
    # has the rest.
    summary_header: ClassVar[str] = 'Peer            AS        up/down state       |     #sent     #recvd'
    summary_template: ClassVar[str] = '%-15s %-7s %9s %-12s %10d %10d'

    # The api flags of a process, by the key neighbor.api files them under, and the word printed for each.
    _api_global: ClassVar[dict[str, str]] = {
        'neighbor-changes': 'neighbor-changes',
        'negotiated': 'negotiated',
        'fsm': 'fsm',
        'signal': 'signal',
    }

    _api_receive: ClassVar[dict[str, str]] = {
        'receive-packets': 'packets',
        'receive-parsed': 'parsed',
        'receive-consolidate': 'consolidate',
        f'receive-{Message.CODE.NOTIFICATION.SHORT}': 'notification',
        f'receive-{Message.CODE.OPEN.SHORT}': 'open',
        f'receive-{Message.CODE.KEEPALIVE.SHORT}': 'keepalive',
        f'receive-{Message.CODE.UPDATE.SHORT}': 'update',
        f'receive-{Message.CODE.ROUTE_REFRESH.SHORT}': 'refresh',
        f'receive-{Message.CODE.OPERATIONAL.SHORT}': 'operational',
    }

    _api_send: ClassVar[dict[str, str]] = {
        'send-packets': 'packets',
        'send-parsed': 'parsed',
        'send-consolidate': 'consolidate',
        f'send-{Message.CODE.NOTIFICATION.SHORT}': 'notification',
        f'send-{Message.CODE.OPEN.SHORT}': 'open',
        f'send-{Message.CODE.KEEPALIVE.SHORT}': 'keepalive',
        f'send-{Message.CODE.UPDATE.SHORT}': 'update',
        f'send-{Message.CODE.ROUTE_REFRESH.SHORT}': 'refresh',
        f'send-{Message.CODE.OPERATIONAL.SHORT}': 'operational',
    }

    @classmethod
    def configuration(cls, neighbor: Neighbor, with_routes: bool = True) -> str:
        """The neighbor as configuration text, for display: not every line of it reads back."""
        routes_str = cls._configuration_routes(neighbor) if with_routes else ''
        families = cls._configuration_families(neighbor)
        nexthops = cls._configuration_nexthops(neighbor)
        addpaths = cls._configuration_addpaths(neighbor)

        apis = cls._configuration_apis(neighbor)

        returned = (
            f'neighbor {neighbor.session.peer_address} {{\n'
            + cls._configuration_statements(neighbor)
            + cls._configuration_role(neighbor)
            + cls._configuration_confederation(neighbor)
            + cls._configuration_capability(neighbor.capability)
            + f'\tfamily {{{families}\n'
            f'\t}}\n'
            f'\tnexthop {{{nexthops}\n'
            f'\t}}\n'
            f'\tadd-path {{{addpaths}\n'
            f'\t}}\n' + f'{apis}{routes_str}'
            f'}}'
        )

        return returned.replace('\t', '  ')

    @staticmethod
    def _configuration_statements(neighbor: Neighbor) -> str:
        """The single line statements of the neighbor, those left at their default included."""
        md5_base64_str = 'true' if neighbor.session.md5_base64 else 'false'

        return (
            f'\tdescription "{neighbor.description}";\n'
            f'\trouter-id {neighbor.session.router_id};\n'
            f'\thost-name {neighbor.host_name};\n'
            f'\tdomain-name {neighbor.domain_name};\n'
            f'\tlocal-address {neighbor.session.local_address if not neighbor.session.auto_discovery else "auto"};\n'
            f'\tsource-interface {neighbor.session.source_interface};\n'
            f'\tlocal-as {neighbor.session.local_as};\n'
            f'\tpeer-as {neighbor.session.peer_as};\n'
            f'\thold-time {neighbor.hold_time};\n'
            f'\trate-limit {"disable" if neighbor.rate_limit == 0 else neighbor.rate_limit};\n'
            f'\tmanual-eor {"true" if neighbor.manual_eor else "false"};\n'
            f'\tshutdown {"true" if neighbor.shutdown else "false"};\n'
            f'\n\tpassive {"true" if neighbor.session.passive else "false"};\n'
            + (f'\n\tlisten {neighbor.session.listen};\n' if neighbor.session.listen else '')
            + (f'\n\tconnect {neighbor.session.connect};\n' if neighbor.session.connect else '')
            + f'\tgroup-updates {"true" if neighbor.group_updates else "false"};\n'
            f'\tas-set {neighbor.as_set};\n'
            f'\ttunnel-encapsulation {neighbor.tunnel_encapsulation};\n'
            f'\troute-target-filter {"true" if neighbor.route_target_filter else "false"};\n'
            f'\tenforce-first-as {"true" if neighbor.enforce_first_as else "false"};\n'
            f'\tflow-validation {neighbor.flow_validation};\n'
            f'\tauto-flush {"true" if neighbor.auto_flush else "false"};\n'
            f'\tadj-rib-in {"true" if neighbor.adj_rib_in else "false"};\n'
            f'\tadj-rib-out {"true" if neighbor.adj_rib_out else "false"};\n'
            + (f'\tmd5-password "{neighbor.session.md5_password}";\n' if neighbor.session.md5_password else '')
            + f'\tmd5-base64 {md5_base64_str};\n'
            + (f'\tmd5-ip "{neighbor.session.md5_ip}";\n' if not neighbor.session.auto_discovery else '')
            + (f'\toutgoing-ttl {neighbor.session.outgoing_ttl};\n' if neighbor.session.outgoing_ttl else '')
            + (f'\tincoming-ttl {neighbor.session.incoming_ttl};\n' if neighbor.session.incoming_ttl else '')
        )

    @classmethod
    def _configuration_apis(cls, neighbor: Neighbor) -> str:
        """One api block per process, each with the flags set for that process."""
        apis = ''
        for process in neighbor.api.get('processes', []) if neighbor.api else []:
            apis += cls._configuration_api(neighbor, process)
        return apis

    @classmethod
    def _configuration_api(cls, neighbor: Neighbor, process: str) -> str:
        """The api block of one process, its receive and send blocks left out when empty."""
        _global = cls._api_flags(neighbor, process, cls._api_global, '\t\t')
        _receive = cls._api_flags(neighbor, process, cls._api_receive, '\t\t\t')
        _send = cls._api_flags(neighbor, process, cls._api_send, '\t\t\t')

        _api = '\tapi {\n'
        _api += f'\t\tprocesses [ {process} ];\n'
        _api += ''.join(_global)
        if _receive:
            _api += '\t\treceive {\n'
            _api += ''.join(_receive)
            _api += '\t\t}\n'
        if _send:
            _api += '\t\tsend {\n'
            _api += ''.join(_send)
            _api += '\t\t}\n'
        _api += '\t}\n'
        return _api

    @staticmethod
    def _api_flags(neighbor: Neighbor, process: str, extension: dict[str, str], indent: str) -> list[str]:
        """The lines of the flags in extension which are set for process."""
        return [f'{indent}{name};\n' for api, name in extension.items() if process in neighbor.api[api]]

    @staticmethod
    def _configuration_routes(neighbor: Neighbor) -> str:
        """The routes queued in the outgoing RIB, as a static block."""
        routes_str = '\nstatic { '
        for route in neighbor.rib.outgoing.queued_routes():
            routes_str += f'\n\t\t{route.extensive()}'
        routes_str += '\n}'
        return routes_str

    @staticmethod
    def _configuration_families(neighbor: Neighbor) -> str:
        """The lines of the family block, with the prefix-limit of the families which have one."""
        families = ''
        for afi, safi in neighbor.families():
            limit = neighbor.prefix_limit.get((afi, safi), 0)
            prefix_limit = f' prefix-limit {limit}' if limit else ''
            families += f'\n\t\t{afi.name()} {safi.name()}{prefix_limit};'
        return families

    @staticmethod
    def _configuration_nexthops(neighbor: Neighbor) -> str:
        """The lines of the nexthop block."""
        nexthops = ''
        for afi, safi, nexthop in neighbor.nexthops():
            nexthops += f'\n\t\t{afi.name()} {safi.name()} {nexthop.name()};'
        return nexthops

    @staticmethod
    def _configuration_addpaths(neighbor: Neighbor) -> str:
        """The lines of the add-path block, with the limit of the families which have one."""
        addpaths = ''
        for afi, safi in neighbor.addpaths():
            limit = neighbor.capability.paths_limit_per_family.get((afi, safi), 0)
            if limit > 0:
                addpaths += f'\n\t\t{afi.name()} {safi.name()} limit {limit};'
            else:
                addpaths += f'\n\t\t{afi.name()} {safi.name()};'
        return addpaths

    @classmethod
    def _configuration_capability(cls, cap: NeighborCapability) -> str:
        """The capability block, a capability the peer must also announce said as require."""
        add_path_str = AddPath().named(cap.add_path) if cap.add_path else 'disable'
        graceful_str = str(cap.graceful_restart.time) if cap.graceful_restart.is_enabled() else 'disable'

        def state(enabled: bool, code: int) -> str:
            if code in cap.required:
                return 'require'
            return 'enable' if enabled else 'disable'

        return (
            '\tcapability {\n'
            f'\t\tasn4 {state(cap.asn4.is_enabled(), CapabilityCode.FOUR_BYTES_ASN)};\n'
            + ''.join(f'\t\t{keyword} {word};\n' for keyword, word in cap.route_refresh_statements())
            + f'\t\tgraceful-restart {graceful_str};\n'
            f'\t\tsoftware-version {state(bool(cap.software_version), CapabilityCode.SOFTWARE_VERSION)};\n'
            f'\t\tnexthop {state(cap.nexthop.is_enabled(), CapabilityCode.NEXTHOP)};\n'
            f'\t\tadd-path {add_path_str};\n'
            f'\t\tmulti-session {"enable" if cap.multi_session.is_enabled() else "disable"};\n'
            f'\t\toperational {state(cap.operational.is_enabled(), CapabilityCode.OPERATIONAL)};\n'
            + cls._configuration_capability_optional(cap)
            + '\t}\n'
        )

    @staticmethod
    def _configuration_capability_optional(cap: NeighborCapability) -> str:
        # not otherwise in the dump, so only written when leaving them out would lose something
        lines = ''
        # Unset is a value of its own, enabled on IBGP and in a confederation and disabled
        # otherwise: printed as either word it would read back as that word on every session.
        if not cap.aigp.is_unset():
            lines += f'\t\taigp {"enable" if cap.aigp.is_enabled() else "disable"};\n'
        if CapabilityCode.EXTENDED_MESSAGE in cap.required:
            lines += '\t\textended-message require;\n'
        if CapabilityCode.LINK_LOCAL_NEXTHOP in cap.required:
            lines += '\t\tlink-local-nexthop require;\n'
        if cap.multiple_labels:
            lines += f'\t\tmultiple-labels {cap.multiple_labels};\n'
        return lines

    @staticmethod
    def _configuration_role(neighbor: Neighbor) -> str:
        session = neighbor.session
        if session.role == RoleValue.NO_ROLE:
            return ''
        return (
            '\trole {\n'
            f'\t\tlocal {session.role};\n'
            f'\t\tstrict {"enable" if session.role_strict else "disable"};\n'
            f'\t\tadd-meta {"enable" if session.role_add_meta else "disable"};\n'
            '\t}\n'
        )

    @staticmethod
    def _configuration_confederation(neighbor: Neighbor) -> str:
        session = neighbor.session
        if not session.confederation:
            return ''
        members = ' '.join(str(asn) for asn in session.confederation_members)
        return f'\tconfederation {{\n\t\tidentifier {session.confederation};\n\t\tmembers [ {members} ];\n\t}}\n'

    @classmethod
    def as_dict(cls, answer: dict[str, Any]) -> dict[str, Any]:
        up = answer['duration']

        formated: dict[str, Any] = {
            'state': 'up' if up else 'down',
            'duration': answer['duration'] if up else answer['down'],
            'fsm': answer['state'],
            'local': {
                'capabilities': {},
                'families': {},
                'add-path': {},
            },
            'peer': {
                'capabilities': {},
                'families': {},
                'add-path': {},
            },
            'messages': {'sent': {}, 'received': {}},
            'capabilities': [],
            'families': [],
            'add-path': {},
        }

        for (a, s), (lf, pf, aps, apr) in answer['families'].items():
            k = f'{a} {s}'
            formated['local']['families'][k] = lf
            formated['peer']['families'][k] = pf.to_bool()
            formated['local']['add-path'][k] = aps.to_bool()
            formated['peer']['add-path'][k] = apr.to_bool()
            if lf and pf.is_enabled():
                formated['families'].append(k)
            formated['add-path'][k] = _addpath(aps.is_enabled(), apr.is_enabled())

        for k, (lc, pc) in answer['capabilities'].items():
            formated['local']['capabilities'][k] = lc.to_bool()
            formated['peer']['capabilities'][k] = pc.to_bool()
            if lc.is_enabled() and pc.is_enabled():
                formated['capabilities'].append(k)

        for k, (ms, mr) in answer['messages'].items():
            formated['messages']['sent'][k] = ms
            formated['messages']['received'][k] = mr

        formated['local']['address'] = answer['local-address']
        formated['local']['as'] = answer['local-as']
        formated['local']['id'] = answer['local-id']
        formated['local']['hold'] = answer['local-hold']

        formated['peer']['address'] = answer['peer-address']
        formated['peer']['as'] = answer['peer-as']
        formated['peer']['id'] = answer['peer-id']
        formated['peer']['hold'] = answer['peer-hold']

        if 'prefixes' in answer:
            formated['prefixes'] = answer['prefixes']

        return formated

    @classmethod
    def formated_dict(cls, answer: dict[str, Any]) -> dict[str, Any]:
        if answer['duration']:
            duration_value = timedelta(seconds=answer['duration'])
            duration = f'    {"up for":<20} {duration_value!s:>15} {"":<15} {"":<15}'
        else:
            down_value = timedelta(seconds=answer['down'])
            duration = f'    {"down for":<20} {down_value!s:>15} {"":<15} {"":<15}'

        formated: dict[str, Any] = {
            'peer-address': answer['peer-address'],
            'local-address': f'    {"local":<20} {answer["local-address"]:>15} {"":<15} {"":<15}',
            'state': f'    {"state":<20} {answer["state"]:>15} {"":<15} {"":<15}',
            'duration': duration,
            'as': f'    {"AS":<20} {answer["local-as"]:>15} {_pr(answer["peer-as"]):>15} {"":<15}',
            'id': f'    {"ID":<20} {answer["local-id"]:>15} {_pr(answer["peer-id"]):>15} {"":<15}',
            'hold': f'    {"hold-time":<20} {answer["local-hold"]:>15} {_pr(answer["peer-hold"]):>15} {"":<15}',
            'capabilities': '\n'.join(
                f'    {f"{k}:":<20} {_en(lc.to_bool()):>15} {_en(pc.to_bool()):>15} {"":<15}'
                for k, (lc, pc) in answer['capabilities'].items()
            ),
            'families': '\n'.join(
                f'    {f"{a} {s}:":<20} {_en(lf):>15} {_en(rf.to_bool()):>15} '
                f'{_addpath(aps.is_enabled(), apr.is_enabled()):>15}'
                for (a, s), (lf, rf, aps, apr) in answer['families'].items()
            ),
            'messages': '\n'.join(
                f'    {f"{k}:":<20} {ms!s:>15} {mr!s:>15} {"":<15}' for k, (ms, mr) in answer['messages'].items()
            ),
            'prefixes': '\n'.join(
                f'    {f"{k}:":<20} {v!s:>15} {"":<15} {"":<15}' for k, v in answer.get('prefixes', {}).items()
            ),
        }

        return formated

    @classmethod
    def to_json(cls, answer: dict[str, Any]) -> str:
        return json.dumps(cls.formated_dict(answer), default=json_number)

    @classmethod
    def extensive(cls, answer: dict[str, Any]) -> str:
        return cls.extensive_template.format(**cls.formated_dict(answer))

    @classmethod
    def summary(cls, answer: dict[str, Any]) -> str:
        peer_addr = str(answer['peer-address'])
        peer_as_str = _pr(answer['peer-as'])
        # Convert timedelta to string before formatting to support Python 3.12+
        if answer['duration']:
            duration_str = str(timedelta(seconds=answer['duration']))
        else:
            duration_str = 'down'
        state_str = answer['state'].lower()
        update_in = answer['messages']['update'][0]
        update_out = answer['messages']['update'][1]
        return f'{peer_addr:<15} {peer_as_str:<7} {duration_str:>9} {state_str:<12} {update_in:>10} {update_out:>10}'


# Initialize the empty neighbor singleton
Neighbor.EMPTY = Neighbor._create_empty()
