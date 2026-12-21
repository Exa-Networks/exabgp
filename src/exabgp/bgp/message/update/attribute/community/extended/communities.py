"""Extended community collection attributes (RFC 4360, RFC 5701).

Extended communities are 8-byte values used for VPN route targets,
traffic engineering, and FlowSpec actions. IPv6 extended communities
are 20 bytes.

Key classes:
    ExtendedCommunitiesBase: Abstract base for community collections
    ExtendedCommunities: IPv4 extended community attribute
    ExtendedCommunitiesIPv6: IPv6 extended community attribute

Created by Thomas Mangin on 2009-11-05.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from typing import Any, ClassVar, cast

from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.update.attribute.attribute import Attribute
from exabgp.bgp.message.update.attribute.community.extended.community import (
    ExtendedCommunity,
    ExtendedCommunityBase,
    ExtendedCommunityIPv6,
)
from exabgp.bgp.message.update.attribute.generic import GenericAttribute
from exabgp.util.types import Buffer

# Extended Community size constants (RFC 4360, RFC 5701)
EXTENDED_COMMUNITY_SIZE = 8  # Standard extended community size
EXTENDED_COMMUNITY_IPV6_SIZE = 20  # IPv6 extended community size


# ===================================================== ExtendedCommunitiesBase
# Abstract base class for extended community attributes


class ExtendedCommunitiesBase(Attribute, ABC):
    """Abstract base class for extended community attributes.

    Defines the common interface for ExtendedCommunities (code 16) and
    ExtendedCommunitiesIPv6 (code 25).
    """

    # RFC 7606 section 7.14 (Extended Community) and 7.15 (IPv6 Address Specific Extended
    # Community) both say treat-as-withdraw for a malformed attribute, not a session reset.
    # The flag lives on the base rather than on each subclass because the RFC gives both the
    # same answer, and a third extended community family added later should inherit it
    # rather than have to remember it.  Without it the Notify from_packet raises for a
    # length which is not a whole number of communities escapes AttributeCollection.parse
    # and drops the adjacency.
    TREAT_AS_WITHDRAW: ClassVar[bool] = True

    _packed: Buffer

    @property
    @abstractmethod
    def communities(self) -> list[Any]:
        """Get list of community objects by unpacking from bytes."""
        ...

    @abstractmethod
    def add(self, data: Any) -> ExtendedCommunitiesBase:
        """Add a community and return self (builder pattern)."""
        ...

    @abstractmethod
    def _with_communities(self, communities: Sequence[Any]) -> ExtendedCommunitiesBase:
        """A new attribute of the same code, holding these communities."""
        ...

    def index_detail(self) -> str:
        # The text of a community is a summary: it leaves out the T bit, the AS number and the
        # decimals of a rate. The octets tell two apart, in the one order the text shows too.
        octets = sorted(bytes(community.pack()) for community in self.communities)
        return ' extended-community-value 0x' + b''.join(octets).hex()

    def transitive_only(self) -> ExtendedCommunitiesBase | None:
        """These communities without the ones whose T bit is set, None when nothing is left.

        RFC 4360 6: a non-transitive community is removed before the route crosses into
        another AS. RFC 5701 2 gives the IPv6 Address Specific class the same T bit, so
        attribute 25 is stripped like attribute 16. Self when every community is
        transitive, so the common case allocates nothing.
        """
        communities = self.communities
        kept = [community for community in communities if community.transitive()]
        if len(kept) == len(communities):
            return self
        if not kept:
            return None
        stripped = self._with_communities(kept)
        assert stripped.ID == self.ID, 'a stripped set keeps its attribute code'
        assert len(stripped.communities) < len(communities), 'a stripped set is smaller than its original'
        return stripped


# ===================================================== ExtendedCommunities (16)
# https://www.iana.org/assignments/bgp-extended-communities


class ExtendedCommunities(ExtendedCommunitiesBase):
    """Extended Communities attribute (code 16).

    Stores packed wire-format bytes. Each extended community is 8 bytes.
    """

    ID: ClassVar = Attribute.CODE.EXTENDED_COMMUNITY
    FLAG: ClassVar = Attribute.Flag.TRANSITIVE | Attribute.Flag.OPTIONAL

    def __init__(self, packed: Buffer = b'') -> None:
        """Initialize from packed wire-format bytes.

        NO validation - trusted internal use only.
        Use from_packet() for wire data or make_extended_communities() for semantic construction.

        Args:
            packed: Raw extended communities bytes (concatenated 8-byte extended communities)
        """
        self._packed: Buffer = packed

    @classmethod
    def from_packet(cls, data: Buffer) -> ExtendedCommunities:
        """Validate and create from wire-format bytes.

        Args:
            data: Raw attribute value bytes from wire

        Returns:
            ExtendedCommunities instance

        Raises:
            Notify: If the length is not a multiple of 8, or a community does not decode
        """
        if len(data) % EXTENDED_COMMUNITY_SIZE != 0:
            raise Notify(3, 1, f'could not decode extended community {[hex(_) for _ in data]!s}')
        # Decoding each community here and throwing the result away is deliberate.
        # `communities` is a lazy property, so until this walk existed the only thing which
        # ever decoded an individual community was json() or __repr__(), called from the
        # API writer long after the UPDATE had left the decoder.  A Notify raised there
        # cannot become a NOTIFICATION: it reaches the reactor's catch-all, which drops the
        # session silently.  This is the boundary, so this is where the peer is judged.
        for offset in range(0, len(data), EXTENDED_COMMUNITY_SIZE):
            ExtendedCommunity.unpack_attribute(data[offset : offset + EXTENDED_COMMUNITY_SIZE], None)
        return cls(data)

    @classmethod
    def make_extended_communities(cls, communities: Sequence[ExtendedCommunityBase]) -> ExtendedCommunities:
        """Create from list of ExtendedCommunity objects.

        Args:
            communities: Sequence of ExtendedCommunityBase objects

        Returns:
            ExtendedCommunities instance
        """
        sorted_communities = sorted(communities)
        packed = b''.join(c.pack_attribute(Negotiated.UNSET) for c in sorted_communities)
        return cls(packed)

    def _with_communities(self, communities: Sequence[ExtendedCommunityBase]) -> ExtendedCommunities:
        return ExtendedCommunities.make_extended_communities(communities)

    def add(self, data: ExtendedCommunityBase) -> ExtendedCommunities:
        """Add an extended community and return self (builder pattern).

        Note: This unpacks, adds, sorts, and repacks.
        """
        communities = list(self.communities)
        communities.append(data)
        communities.sort()
        self._packed = b''.join(c.pack_attribute(Negotiated.UNSET) for c in communities)
        return self

    @property
    def communities(self) -> list[ExtendedCommunityBase]:
        """Get list of ExtendedCommunity objects by unpacking from bytes."""
        result: list[ExtendedCommunityBase] = []
        data = self._packed
        while data:
            result.append(ExtendedCommunity.unpack_attribute(data[:EXTENDED_COMMUNITY_SIZE], None))
            data = data[EXTENDED_COMMUNITY_SIZE:]
        return result

    def __len__(self) -> int:
        return len(self._packed)

    def pack_attribute(self, negotiated: Negotiated) -> bytes:
        if self._packed:
            return self._attribute(self._packed)
        return b''

    def __iter__(self) -> Iterator[ExtendedCommunityBase]:
        return iter(self.communities)

    def __repr__(self) -> str:
        communities = self.communities
        lc = len(communities)
        if lc > 1:
            return '[ {} ]'.format(' '.join(repr(community) for community in sorted(communities)))
        if lc == 1:
            return repr(communities[0])
        return ''

    def json(self, compact: bool = False) -> str:
        return '[ {} ]'.format(', '.join(community.json() for community in self.communities))

    @classmethod
    def unpack_attribute(cls, data: Buffer, negotiated: Negotiated) -> Attribute:
        return cls.from_packet(data)


Attribute.register()(ExtendedCommunities)


def extended_community_octets(attribute: Attribute) -> bytes:
    """The eight-octet communities of the attribute 16 of a route, whichever way it was given.

    An operator can write it as octets, `attribute [ 0x10 0xc0 0x... ]`. It is kept generic
    then, and sent as written, so what has to know the communities it holds reads them here.
    Octets which are not a whole number of communities are none.
    """
    assert attribute.ID == Attribute.CODE.EXTENDED_COMMUNITY, 'only attribute 16 holds eight-octet communities'
    if attribute.GENERIC:
        octets = bytes(cast(GenericAttribute, attribute).data)
    else:
        # the attribute stored under EXTENDED_COMMUNITY is the EXTENDED_COMMUNITY attribute
        octets = bytes(cast(ExtendedCommunities, attribute)._packed)
    return octets if len(octets) % EXTENDED_COMMUNITY_SIZE == 0 else b''


# ===================================================== ExtendedCommunitiesIPv6 (25)
# RFC 5701


class ExtendedCommunitiesIPv6(ExtendedCommunitiesBase):
    """IPv6 Extended Communities attribute (code 25).

    Stores packed wire-format bytes. Each IPv6 extended community is 20 bytes.
    """

    ID: ClassVar = Attribute.CODE.IPV6_EXTENDED_COMMUNITY
    FLAG: ClassVar = Attribute.Flag.TRANSITIVE | Attribute.Flag.OPTIONAL

    def __init__(self, packed: Buffer = b'') -> None:
        """Initialize from packed wire-format bytes."""
        self._packed: Buffer = packed

    @classmethod
    def from_packet(cls, data: Buffer) -> ExtendedCommunitiesIPv6:
        """Validate and create from wire-format bytes."""
        if len(data) % EXTENDED_COMMUNITY_IPV6_SIZE != 0:
            raise Notify(3, 1, f'could not decode ipv6 extended community {[hex(_) for _ in data]!s}')
        # The same eager walk as ExtendedCommunities.from_packet, for the same reason.
        for offset in range(0, len(data), EXTENDED_COMMUNITY_IPV6_SIZE):
            ExtendedCommunityIPv6.unpack_attribute(data[offset : offset + EXTENDED_COMMUNITY_IPV6_SIZE], None)
        return cls(data)

    @classmethod
    def make_extended_communities_ipv6(cls, communities: Sequence[ExtendedCommunityIPv6]) -> ExtendedCommunitiesIPv6:
        """Create from list of ExtendedCommunityIPv6 objects."""
        sorted_communities = sorted(communities)
        packed = b''.join(c.pack_attribute(Negotiated.UNSET) for c in sorted_communities)
        return cls(packed)

    def _with_communities(self, communities: Sequence[ExtendedCommunityIPv6]) -> ExtendedCommunitiesIPv6:
        return ExtendedCommunitiesIPv6.make_extended_communities_ipv6(communities)

    def add(self, data: ExtendedCommunityIPv6) -> ExtendedCommunitiesIPv6:
        """Add an IPv6 extended community and return self (builder pattern)."""
        communities = list(self.communities)
        communities.append(data)
        communities.sort()
        self._packed = b''.join(c.pack_attribute(Negotiated.UNSET) for c in communities)
        return self

    @property
    def communities(self) -> list[ExtendedCommunityBase]:
        """Get list of ExtendedCommunityIPv6 objects by unpacking from bytes."""
        result: list[ExtendedCommunityBase] = []
        data = self._packed
        while data:
            community = ExtendedCommunityIPv6.unpack_attribute(data[:EXTENDED_COMMUNITY_IPV6_SIZE], None)
            result.append(community)
            data = data[EXTENDED_COMMUNITY_IPV6_SIZE:]
        return result

    def __len__(self) -> int:
        return len(self._packed)

    def pack_attribute(self, negotiated: Negotiated) -> bytes:
        if self._packed:
            return self._attribute(self._packed)
        return b''

    def __iter__(self) -> Iterator[ExtendedCommunityBase]:
        return iter(self.communities)

    def __repr__(self) -> str:
        communities = self.communities
        lc = len(communities)
        if lc > 1:
            return '[ {} ]'.format(' '.join(repr(community) for community in sorted(communities)))
        if lc == 1:
            return repr(communities[0])
        return ''

    def json(self, compact: bool = False) -> str:
        return '[ {} ]'.format(', '.join(community.json() for community in self.communities))

    @classmethod
    def unpack_attribute(cls, data: Buffer, negotiated: Negotiated) -> Attribute:
        return cls.from_packet(data)


Attribute.register()(ExtendedCommunitiesIPv6)
