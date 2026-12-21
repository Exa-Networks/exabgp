"""attribute.py

Created by Thomas Mangin on 2009-11-05.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

from collections.abc import Callable
from struct import pack
from typing import TYPE_CHECKING, ClassVar, Self

from exabgp.util.intvalue import IntValue
from exabgp.util.types import Buffer

if TYPE_CHECKING:
    from exabgp.bgp.message.open.capability.negotiated import Negotiated

from exabgp.util.cache import Cache

# Attribute length encoding constants
ATTR_LENGTH_EXTENDED_MAX: int = 0xFF  # Maximum length for non-extended encoding (255)
ATTR_LENGTH_MAX: int = 0xFFFF  # Maximum length of an attribute, its length being two octets


class AttributeTooLong(ValueError):
    """An attribute given to us is longer than its length field can say, so it can not be sent."""

    def __init__(self, code: int, length: int) -> None:
        ValueError.__init__(self, f'attribute 0x{code:02x} is {length} octets long, over {ATTR_LENGTH_MAX}')


# ==================================================================== Attribute
#


class AttributeCodes:
    # This should move within the classes and not be here
    # RFC 4271
    ORIGIN: ClassVar[int] = 0x01
    AS_PATH: ClassVar[int] = 0x02
    NEXT_HOP: ClassVar[int] = 0x03
    MED: ClassVar[int] = 0x04
    LOCAL_PREF: ClassVar[int] = 0x05
    ATOMIC_AGGREGATE: ClassVar[int] = 0x06
    AGGREGATOR: ClassVar[int] = 0x07
    # RFC 1997
    COMMUNITY: ClassVar[int] = 0x08
    # RFC 4456
    ORIGINATOR_ID: ClassVar[int] = 0x09
    CLUSTER_LIST: ClassVar[int] = 0x0A  # 10
    # RFC 4760
    MP_REACH_NLRI: ClassVar[int] = 0x0E  # 14
    MP_UNREACH_NLRI: ClassVar[int] = 0x0F  # 15
    # RFC 4360
    EXTENDED_COMMUNITY: ClassVar[int] = 0x10  # 16
    # RFC 4893
    AS4_PATH: ClassVar[int] = 0x11  # 17
    AS4_AGGREGATOR: ClassVar[int] = 0x12  # 18
    # RFC6514
    PMSI_TUNNEL: ClassVar[int] = 0x16  # 22
    # RFC5512
    TUNNEL_ENCAP: ClassVar[int] = 0x17  # 23
    # RFC5701
    IPV6_EXTENDED_COMMUNITY: ClassVar[int] = 0x19  # 25
    AIGP: ClassVar[int] = 0x1A  # 26
    # RFC7752
    BGP_LS: ClassVar[int] = 0x1D  # 29
    # draft-ietf-idr-large-community
    LARGE_COMMUNITY: ClassVar[int] = 0x20  # 32
    # RFC 9234
    OTC: ClassVar[int] = 0x23  # 35
    # draft-ietf-idr-bgp-prefix-sid
    BGP_PREFIX_SID: ClassVar[int] = 0x28  # 40

    INTERNAL_OTC_NONE: ClassVar[int] = 0xFFF9
    INTERNAL_NAME: ClassVar[int] = 0xFFFA
    INTERNAL_WITHDRAW: ClassVar[int] = 0xFFFB
    INTERNAL_WATCHDOG: ClassVar[int] = 0xFFFC
    INTERNAL_SPLIT: ClassVar[int] = 0xFFFD
    INTERNAL_DISCARD: ClassVar[int] = 0xFFFE
    INTERNAL_TREAT_AS_WITHDRAW: ClassVar[int] = 0xFFFF  # Treat as Withdraw

    # Currently formatting is done with %-18s
    names: ClassVar[dict[int, str]] = {
        ORIGIN: 'origin',
        AS_PATH: 'as-path',
        NEXT_HOP: 'next-hop',
        MED: 'med',  # multi-exit-disc
        LOCAL_PREF: 'local-preference',
        ATOMIC_AGGREGATE: 'atomic-aggregate',
        AGGREGATOR: 'aggregator',
        COMMUNITY: 'community',
        LARGE_COMMUNITY: 'large-community',
        ORIGINATOR_ID: 'originator-id',
        CLUSTER_LIST: 'cluster-list',
        MP_REACH_NLRI: 'mp-reach-nlri',  # multi-protocol reacheable nlri
        MP_UNREACH_NLRI: 'mp-unreach-nlri',  # multi-protocol unreacheable nlri
        EXTENDED_COMMUNITY: 'extended-community',
        IPV6_EXTENDED_COMMUNITY: 'extended-community-ipv6',
        AS4_PATH: 'as4-path',
        AS4_AGGREGATOR: 'as4-aggregator',
        PMSI_TUNNEL: 'pmsi-tunnel',
        TUNNEL_ENCAP: 'tunnel-encaps',
        AIGP: 'aigp',
        BGP_LS: 'bgp-ls',
        OTC: 'otc',
        BGP_PREFIX_SID: 'bgp-prefix-sid',
        INTERNAL_OTC_NONE: 'internal-otc-none',
        0xFFFA: 'internal-name',
        0xFFFB: 'internal-withdraw',
        0xFFFC: 'internal-watchdog',
        0xFFFD: 'internal-split',
        0xFFFE: 'internal-discard',
        0xFFFF: 'internal-treath-as-withdraw',
    }

    @classmethod
    def name(cls, code: int) -> str:
        """Return human-readable name for an attribute code."""
        return cls.names.get(code, f'unknown-attribute-{hex(code)}')


class AttributeFlag(IntValue):
    EXTENDED_LENGTH: ClassVar[int] = 0x10  # .  16 - 0001 0000
    PARTIAL: ClassVar[int] = 0x20  # .  32 - 0010 0000
    TRANSITIVE: ClassVar[int] = 0x40  # .  64 - 0100 0000
    OPTIONAL: ClassVar[int] = 0x80  # . 128 - 1000 0000

    # RFC 4271 4.3: the lower-order four bits of the Attribute Flags octet are unused.
    UNUSED: ClassVar[int] = 0x0F  # .  15 - 0000 1111

    MASK_EXTENDED: ClassVar[int] = 0xEF  # . 239 - 1110 1111
    MASK_PARTIAL: ClassVar[int] = 0xDF  # . 223 - 1101 1111
    MASK_TRANSITIVE: ClassVar[int] = 0xBF  # . 191 - 1011 1111
    MASK_OPTIONAL: ClassVar[int] = 0x7F  # . 127 - 0111 1111
    MASK_UNUSED: ClassVar[int] = 0xF0  # . 240 - 1111 0000

    def __str__(self) -> str:
        r: list[str] = []
        v: int = self.value
        if v & 0x10:
            r.append('EXTENDED_LENGTH')
            v -= 0x10
        if v & 0x20:
            r.append('PARTIAL')
            v -= 0x20
        if v & 0x40:
            r.append('TRANSITIVE')
            v -= 0x40
        if v & 0x80:
            r.append('OPTIONAL')
            v -= 0x80
        if v:
            r.append(f'UNKNOWN {hex(v)}')
        return ' '.join(r)

    def matches(self, value: int) -> bool:
        return bool(self.value | 0x10 == value | 0x10)


class Attribute:
    # we need to define ID and FLAG inside of the subclasses
    # Note: Not ClassVar so GenericAttribute can override with properties
    ID: ClassVar[int] = 0x00
    FLAG: ClassVar[int] = 0x00

    # Should this Attribute be cached
    CACHING: ClassVar[bool] = False
    # Generic Class or implementation
    GENERIC: ClassVar[bool] = False

    # Attribute behavior flags (RFC-based defaults)
    # RFC 7606: malformed attribute handling - treat UPDATE as withdraw
    TREAT_AS_WITHDRAW: ClassVar[bool] = False
    # RFC 7606: silently discard malformed attribute
    DISCARD: ClassVar[bool] = False
    # RFC 4271: required in UPDATE message
    MANDATORY: ClassVar[bool] = False
    # Only one instance of this attribute allowed per UPDATE
    NO_DUPLICATE: ClassVar[bool] = False
    # Zero-length value is valid for this attribute
    VALID_ZERO: ClassVar[bool] = False
    # Skip this attribute in text/JSON output generation
    NO_GENERATION: ClassVar[bool] = False

    # Registered subclasses we know how to decode
    registered_attributes: ClassVar[dict[tuple[int, int], type[Attribute]]] = {}

    # what this implementation knows as attributes
    attributes_known: ClassVar[list[int]] = []
    attributes_well_know: ClassVar[list[int]] = []
    attributes_optional: ClassVar[list[int]] = []

    # Are we caching Attributes (configuration)
    caching: ClassVar[bool] = False

    # The attribute cache per attribute ID
    cache: ClassVar[dict[int, Cache[bytes, Attribute]]] = {}

    # ---------------------------------------------------------------------------

    CODE: ClassVar[type[AttributeCodes]] = AttributeCodes

    # ---------------------------------------------------------------------------

    Flag: ClassVar[type[AttributeFlag]] = AttributeFlag

    # ---------------------------------------------------------------------------

    @classmethod
    def _attribute(klass, value: Buffer) -> bytes:
        flag: int = klass.FLAG
        if flag & Attribute.Flag.OPTIONAL and not value:
            return b''
        length: int = len(value)
        if length > ATTR_LENGTH_MAX:
            raise AttributeTooLong(klass.ID, length)
        if length > ATTR_LENGTH_EXTENDED_MAX:
            flag |= Attribute.Flag.EXTENDED_LENGTH
        len_value: bytes
        if flag & Attribute.Flag.EXTENDED_LENGTH:
            len_value = pack('!H', length)
        else:
            len_value = bytes([length])
        return bytes([flag, klass.ID]) + len_value + value

    def _len(self, value: bytes) -> int:
        length: int = len(value)
        return length + 3 if length <= ATTR_LENGTH_EXTENDED_MAX else length + 4

    def pack_attribute(self, negotiated: Negotiated) -> Buffer:
        """Pack attribute for wire transmission. Must be overridden by subclasses."""
        raise NotImplementedError(f'{self.__class__.__name__} must implement pack_attribute()')

    @classmethod
    def unpack_attribute(cls, data: Buffer, negotiated: Negotiated) -> Attribute:
        """Unpack attribute from wire format. Must be overridden by subclasses."""
        raise NotImplementedError(f'{cls.__name__} must implement unpack_attribute()')

    def json(self, compact: bool = False) -> str:
        """Return JSON representation. Must be overridden by subclasses.

        `compact` is only read by BGP-LS; every other attribute accepts it and ignores it,
        so a caller can hold any attribute and pass it.
        """
        raise NotImplementedError(f'{self.__class__.__name__} must implement json()')

    def index_detail(self) -> str:
        """What AttributeCollection.index() needs beyond str() to tell two values apart.

        The index of a set of attributes is built from the text of each one, which is exact
        for every attribute whose str() renders its whole value, and those answer nothing
        here.  One whose text is a summary answers its value, or two different values would
        share an index and the RIB would take a changed route for the one already sent.
        """
        return ''

    def _comparable(self) -> tuple[int, int, object]:
        """What makes two attributes the same attribute carrying the same value.

        The wire bytes are the value, for every attribute which keeps them.  The few which
        build their value from a structure instead override this and say what theirs is,
        and the sentinels which stand for a decision rather than a value override it to
        say they have none.

        Written as a hook rather than as `self._packed` inside __eq__ so that an attribute
        which keeps neither fails loudly here instead of quietly comparing equal to every
        other instance of its kind, which is what the previous __eq__ did.
        """
        packed = getattr(self, '_packed', None)
        if packed is None:
            # a class which keeps neither wire bytes nor an override has no value to
            # compare, and answering "equal" for it is exactly the defect this replaced
            raise NotImplementedError(f'{type(self).__name__} must override _comparable() or keep _packed')
        return (self.ID, self.FLAG, bytes(packed))

    # An attribute is not changed once built: the builders which mutate (Communities.add,
    # the AS_PATH segments) run on an attribute still being made. So a copy is the
    # attribute itself, which is also the only copy the compiled build can make: copy's
    # generic path calls the class with no argument, and every __init__ wants its bytes.
    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        return self

    def __eq__(self, other: object) -> bool:
        """Same attribute, same value.

        This compared the ID and the FLAG and never the value, so any two extended
        community sets, large community sets, BGP-LS attributes or prefix SIDs compared
        equal whatever they carried.  AttributeCollection.sameValuesAs falls through to
        this for everything its community branch does not cover, and Route.__eq__ is built
        on that, so "these two routes carry the same attributes" was answered by counting
        the attributes rather than by reading them.
        """
        if not isinstance(other, Attribute):
            return NotImplemented
        return self._comparable() == other._comparable()

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Attribute):
            return NotImplemented
        return bool(self.ID < other.ID)

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Attribute):
            return NotImplemented
        return bool(self.ID <= other.ID)

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Attribute):
            return NotImplemented
        return bool(self.ID > other.ID)

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Attribute):
            return NotImplemented
        return bool(self.ID >= other.ID)

    @classmethod
    def _registry_key(cls, attribute_id: int, flag: int) -> tuple[int, int]:
        """The key `register()` stores under, and the only key a lookup may build.

        Two parts of the flags octet say nothing about which class decodes the attribute.
        Extended Length describes how the length field was encoded, and the lower four
        bits are unused: RFC 4271 4.3 requires them to be ignored on receipt, so a peer
        which sets one must still be understood.  Both are normalised away here.

        Optional, Transitive and Partial are not normalised away, because they do identify
        the attribute: the flag conflict handling in `AttributeCollection.parse` relies on
        this key missing when a peer sets one of the three wrongly.
        """
        return (attribute_id, (flag | Attribute.Flag.EXTENDED_LENGTH) & Attribute.Flag.MASK_UNUSED)

    @classmethod
    def register(
        cls, attribute_id: int | None = None, flag: int | None = None
    ) -> Callable[[type[Attribute]], type[Attribute]]:
        def register_attribute(klass: type[Attribute]) -> type[Attribute]:
            aid: int = klass.ID if attribute_id is None else attribute_id
            key: tuple[int, int] = cls._registry_key(aid, klass.FLAG if flag is None else flag)
            if key in cls.registered_attributes:
                raise RuntimeError('only one class can be registered per attribute')
            cls.registered_attributes[key] = klass
            cls.attributes_known.append(aid)
            if klass.FLAG & Attribute.Flag.OPTIONAL:
                cls.attributes_optional.append(aid)
            else:
                cls.attributes_well_know.append(aid)
            return klass

        return register_attribute

    @classmethod
    def registered(cls, attribute_id: int, flag: int) -> bool:
        return cls._registry_key(attribute_id, flag) in cls.registered_attributes

    @classmethod
    def klass(cls, attribute_id: int, flag: int) -> type[Attribute]:
        key: tuple[int, int] = cls._registry_key(attribute_id, flag)
        if key in cls.registered_attributes:
            kls: type[Attribute] = cls.registered_attributes[key]
            kls.ID = attribute_id
            return kls

        # every caller checks registered() first, so this is our bug, not the peer's.  It
        # was Notify(2, 4), an OPEN error, which a peer would have been sent
        raise RuntimeError(f'no class registered for attribute {attribute_id} with flag 0x{flag:02X}')

    @classmethod
    def klass_by_id(cls, attribute_id: int) -> type[Attribute] | None:
        """Get attribute class by ID, ignoring flag variations."""
        for (registered_aid, _), klass in cls.registered_attributes.items():
            if registered_aid == attribute_id:
                return klass
        return None

    @classmethod
    def unpack(cls, attribute_id: int, flag: int, data: Buffer, negotiated: Negotiated) -> Attribute:
        cache: bool = cls.caching and cls.CACHING

        # Convert to bytes for cache lookup (memoryview isn't hashable)
        cache_key: bytes = bytes(data)
        if cache and cache_key in cls.cache.get(cls.ID, {}):
            return cls.cache[cls.ID].retrieve(cache_key)

        key: tuple[int, int] = cls._registry_key(attribute_id, flag)
        if key in Attribute.registered_attributes:
            instance: Attribute = cls.klass(attribute_id, flag).unpack_attribute(data, negotiated)

            if cache:
                cls.cache[cls.ID].cache(cache_key, instance)
            return instance

        # An unknown attribute is not malformed: AttributeCollection.parse keeps it as a
        # generic one.  Only the read-only wire iterator asks for every code, and it skips
        # what this refuses.  It was Notify(2, 4), an OPEN error, meant for a peer
        raise ValueError(f'no class registered for attribute {attribute_id} with flag 0x{flag:02X}')

    @classmethod
    def setCache(cls) -> None:
        if not cls.cache:
            for attribute in Attribute.CODE.names:
                if attribute not in cls.cache:
                    cls.cache[attribute] = Cache()


# ============================================================== TreatAsWithdraw
#


class TreatAsWithdraw(Attribute):
    """Pseudo-attribute indicating update should be treated as withdraw."""

    ID: ClassVar[int] = 0xFFFF
    FLAG: ClassVar[int] = 0x00
    GENERIC: ClassVar[bool] = False
    NO_GENERATION: ClassVar[bool] = True

    aid: int | None

    def __init__(self, aid: int | None = None) -> None:
        self.aid = aid

    def _comparable(self) -> tuple[int, int, object]:
        """A decision, not a value: two of these are the same when they name the same cause."""
        return (self.ID, self.FLAG, self.aid)

    def __str__(self) -> str:
        if self.aid is None:
            return 'treat-as-withdraw'
        return f'treat-as-withdraw due to {Attribute.CODE.name(self.aid)}'


# ==================================================================== Discard
#


class Discard(Attribute):
    """Pseudo-attribute indicating update should be discarded."""

    ID: ClassVar[int] = 0xFFFE
    FLAG: ClassVar[int] = 0x00
    GENERIC: ClassVar[bool] = False
    NO_GENERATION: ClassVar[bool] = True

    aid: int | None

    def __init__(self, aid: int | None = None) -> None:
        self.aid = aid

    def _comparable(self) -> tuple[int, int, object]:
        """A decision, not a value: two of these are the same when they name the same cause."""
        return (self.ID, self.FLAG, self.aid)

    def __str__(self) -> str:
        if self.aid is None:
            return 'discard'
        return f'discard due to {Attribute.CODE.name(self.aid)}'


Attribute.setCache()
