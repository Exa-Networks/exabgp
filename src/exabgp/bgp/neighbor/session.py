"""session.py

Created by Thomas Mangin on 2024-01-01.
Copyright (c) 2009-2024 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from exabgp.bgp.message.open.asn import ASN
from exabgp.bgp.message.open.capability.role import RoleValue
from exabgp.protocol.family import AFI
from exabgp.protocol.ip import IP
from exabgp.util.psk import PSKError, decode_base64

if TYPE_CHECKING:
    from exabgp.bgp.message.open.routerid import RouterID
    from exabgp.bgp.neighbor.settings import SessionSettings

# MD5 password length constraint (RFC 2385)
MAX_MD5_PASSWORD_LENGTH = 80

# TCP-AO key length constraint (RFC 5925)
MAX_TCP_AO_KEY_LENGTH = 80


# Valid TCP-AO algorithms - import from canonical source to avoid duplication
# Use lazy import to avoid circular dependency
def _get_tcp_ao_algorithms() -> set[str]:
    from exabgp.reactor.network.tcp import TCP_AO_ALGORITHMS

    return set(TCP_AO_ALGORITHMS.keys())


@dataclass
class Session:
    """Connection/session-related configuration for a BGP neighbor.

    Encapsulates TCP connection parameters and auto-derivation logic.
    Uses IP.NoNextHop as sentinel for auto-discovery mode.
    """

    # Required - must be set during configuration
    peer_address: IP = field(default_factory=lambda: IP.NoNextHop)

    # With defaults (non-None where possible)
    local_address: IP = field(default_factory=lambda: IP.NoNextHop)  # NoNextHop = auto-discovery
    # local_address was auto, and is the one the connection gave: not configured, so not in __init__
    local_discovered: bool = field(default_factory=bool, init=False)  # by a factory: mypyc sets no other
    local_link_local: IP | None = None  # Link-local address for IPv6 (fe80::/10)
    local_as: ASN = field(default_factory=lambda: ASN(0))  # 0 = auto (mirror peer)
    peer_as: ASN = field(default_factory=lambda: ASN(0))  # 0 = auto
    router_id: RouterID | None = None  # Derived from local_address if None and IPv4
    md5_password: str = ''
    md5_base64: bool = False
    md5_ip: IP | None = None  # Derived from local_address if None
    # TCP-AO (RFC 5925) - mutually exclusive with MD5
    tcp_ao_keyid: int | None = None
    tcp_ao_algorithm: str = ''
    tcp_ao_password: str = ''
    tcp_ao_base64: bool = False
    connect: int = 0  # 0 = use default (179)
    listen: int = 0  # 0 = disabled
    passive: bool = False
    source_interface: str = ''
    outgoing_ttl: int | None = None
    incoming_ttl: int | None = None
    # RFC 9234 roles use NO_ROLE when no role block was configured; never test
    # truthiness, because RoleValue.PROVIDER is 0.
    role: RoleValue = RoleValue.NO_ROLE
    role_strict: bool = False
    role_otc: bool = True
    role_add_meta: bool = True
    # RFC 5065: the AS Confederation Identifier, 0 when not in a confederation, and the
    # Member-AS Numbers besides local-as. Set by ParseConfederation.apply.
    confederation: ASN = field(default_factory=lambda: ASN(0))
    confederation_members: tuple[ASN, ...] = ()

    def in_confederation(self, asn: ASN) -> bool:
        """Whether an AS is a Member-AS of our confederation, our own included."""
        return bool(self.confederation) and (asn == self.local_as or asn in self.confederation_members)

    def open_asn(self) -> ASN:
        """The AS we speak as: the confederation identifier to a peer outside it (RFC 5065 4)."""
        if self.confederation and not self.in_confederation(self.peer_as):
            return self.confederation
        return self.local_as

    @property
    def auto_discovery(self) -> bool:
        """True if local_address should be auto-discovered from TCP connection."""
        return self.local_address is IP.NoNextHop

    @property
    def local_automatic(self) -> bool:
        """True if the configuration says `local-address auto`, before and after it is discovered."""
        return self.auto_discovery or self.local_discovered

    def adopt_discovery(self, previous: Session) -> None:
        """Take over a running connection: where we are auto, its address is the one discovered."""
        if not self.auto_discovery or previous.auto_discovery:
            return
        self.local_address = previous.local_address
        self.local_discovered = True
        if self.router_id is None:
            self.router_id = previous.router_id

    def infer(self) -> None:
        """Derive optional fields from required ones.

        Called after configuration parsing to set derived defaults.
        """
        from exabgp.bgp.message.open.routerid import RouterID

        if self.md5_ip is None and not self.auto_discovery:
            self.md5_ip = self.local_address

        # Derive router_id from local_address if IPv4 and not auto-discovery
        if not self.router_id and not self.auto_discovery and self.local_address.afi == AFI.ipv4:
            self.router_id = RouterID(self.local_address.top())

    def missing(self) -> str:
        """Check for missing required session fields.

        Returns:
            Name of missing field, or empty string if complete.
        """
        if self.listen > 0 and self.auto_discovery:
            return 'local-address'
        if self.peer_address is IP.NoNextHop:
            return 'peer-address'
        if self.auto_discovery and not self.router_id:
            return 'router-id'
        if self.peer_address.afi == AFI.ipv6 and not self.router_id:
            return 'router-id'
        return ''

    def validate_md5(self) -> str:
        """Validate MD5 password configuration.

        Returns:
            Error message if invalid, empty string if valid.
        """
        if not self.md5_password:
            return ''

        # Check mutual exclusion with TCP-AO
        if self.tcp_ao_password:
            return 'MD5 and TCP-AO are mutually exclusive - cannot use both'

        # the socket takes the key as ASCII (reactor/network/tcp.md5): any other character was
        # accepted here and raised UnicodeEncodeError when the session connected
        try:
            password = decode_base64(self.md5_password) if self.md5_base64 else self.md5_password.encode('ascii')
        except PSKError as e:
            return f'Invalid MD5 password: {e}'
        except UnicodeEncodeError:
            return 'MD5 password must be ASCII, or base64 encoded with md5-base64 true'

        if len(password) > MAX_MD5_PASSWORD_LENGTH:
            return f'MD5 password must be no larger than {MAX_MD5_PASSWORD_LENGTH} bytes'

        return ''

    def validate_tcp_ao(self) -> str:
        """Validate TCP-AO configuration.

        Returns:
            Error message if invalid, empty string if valid.
        """
        if not self.tcp_ao_password:
            return ''

        # Check mutual exclusion with MD5
        if self.md5_password:
            return 'TCP-AO and MD5 are mutually exclusive - cannot use both'

        # Validate keyid
        if self.tcp_ao_keyid is None:
            return 'TCP-AO keyid is required when password is set'
        if not (0 <= self.tcp_ao_keyid <= 255):
            return f'TCP-AO keyid must be 0-255 (got: {self.tcp_ao_keyid})'

        # Validate algorithm
        if not self.tcp_ao_algorithm:
            return 'TCP-AO algorithm is required when password is set'
        tcp_ao_algorithms = _get_tcp_ao_algorithms()
        if self.tcp_ao_algorithm not in tcp_ao_algorithms:
            valid = ', '.join(sorted(tcp_ao_algorithms))
            return f'Invalid TCP-AO algorithm "{self.tcp_ao_algorithm}". Valid: {valid}'

        # Validate key length (must check byte length, not character length)
        try:
            if self.tcp_ao_base64:
                key_bytes = decode_base64(self.tcp_ao_password)
            else:
                key_bytes = self.tcp_ao_password.encode('utf-8')
        except PSKError as e:
            return f'Invalid TCP-AO key: {e}'

        if len(key_bytes) > MAX_TCP_AO_KEY_LENGTH:
            return f'TCP-AO key must be no larger than {MAX_TCP_AO_KEY_LENGTH} bytes'

        return ''

    def ip_self(self, afi: AFI) -> IP:
        """Get the local IP address for next-hop self.

        Args:
            afi: The address family of the route.

        Returns:
            The IP to use as next-hop self.

        Raises:
            TypeError: If address family mismatch prevents next-hop self.
        """
        if not self.auto_discovery and afi == self.local_address.afi:
            return self.local_address

        # attempting to not barf for next-hop self when the peer is IPv6. Only then: on an
        # IPv4 session with local-address auto the router-id is no address of the session,
        # and the route would go out with a next-hop nobody answers on.
        if afi == AFI.ipv4 and self.router_id is not None and self.peer_address.afi == AFI.ipv6:
            return self.router_id

        if self.auto_discovery and afi == self.peer_address.afi:
            raise TypeError(
                'use of "next-hop self": the local-address is auto, so the address of the session is not '
                'known when the route is made; set local-address, or give the next-hop',
            )
        local_afi = self.local_address.afi if not self.auto_discovery else 'unknown'
        raise TypeError(
            f'use of "next-hop self": the route ({afi}) does not have the same family as the BGP tcp session ({local_afi})',
        )

    def ip_link_local(self) -> IP | None:
        """Get the local link-local IPv6 address if available.

        Returns:
            Link-local IP or None if not set.
        """
        return self.local_link_local

    def connection_established(self, local: str) -> None:
        """Called after TCP connection to set auto-discovered values.

        Args:
            local: The local IP address as determined by the TCP connection.
        """
        from exabgp.bgp.message.open.routerid import RouterID

        if self.auto_discovery:
            self.local_address = IP.from_string(local)

        if self.router_id is None and self.local_address.afi == AFI.ipv4:
            self.router_id = RouterID(self.local_address.top())

        if self.md5_ip is None:
            self.md5_ip = self.local_address

    @classmethod
    def from_settings(cls, settings: SessionSettings) -> Session:
        """Create Session from validated settings.

        This factory method enables programmatic Session creation without
        parsing config files. Useful for testing and API-driven creation.

        Args:
            settings: SessionSettings with required fields populated.

        Returns:
            Configured Session instance with infer() called.

        Raises:
            ValueError: If settings validation fails.
        """
        error = settings.validate()
        if error:
            raise ValueError(error)

        assert settings.peer_address is not None
        assert settings.local_as is not None
        assert settings.peer_as is not None

        session = cls(
            peer_address=settings.peer_address,
            local_address=settings.local_address if settings.local_address else IP.NoNextHop,
            local_as=settings.local_as,
            peer_as=settings.peer_as,
            router_id=settings.router_id,
            md5_password=settings.md5_password,
            md5_base64=settings.md5_base64,
            tcp_ao_keyid=settings.tcp_ao_keyid,
            tcp_ao_algorithm=settings.tcp_ao_algorithm,
            tcp_ao_password=settings.tcp_ao_password,
            tcp_ao_base64=settings.tcp_ao_base64,
            connect=settings.connect,
            listen=settings.listen,
            passive=settings.passive,
            source_interface=settings.source_interface,
            outgoing_ttl=settings.outgoing_ttl,
            incoming_ttl=settings.incoming_ttl,
            role=settings.role,
            role_strict=settings.role_strict,
            role_otc=settings.role_otc,
            role_add_meta=settings.role_add_meta,
            md5_ip=settings.md5_ip,
            local_link_local=settings.local_link_local,
        )
        if settings.confederation is not None:
            session.confederation = settings.confederation
        session.confederation_members = settings.confederation_members
        session.infer()
        return session
