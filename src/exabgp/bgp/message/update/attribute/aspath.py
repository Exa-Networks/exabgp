"""AS_PATH and AS4_PATH attribute implementation (RFC 4271, RFC 6793).

AS_PATH contains the sequence of ASNs traversed to reach a destination.
Supports AS_SEQUENCE, AS_SET, and confederation variants.

Key classes:
    ASPath: Base AS path segment container
    AS2Path: 2-byte ASN path (AS_PATH attribute)
    AS4Path: 4-byte ASN path (AS4_PATH attribute)
    SEQUENCE/SET: Path segment types
    CONFED_SEQUENCE/CONFED_SET: Confederation segment types

Created by Thomas Mangin on 2009-11-05.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from struct import error, unpack
from typing import TYPE_CHECKING, ClassVar, Self, TypeVar, overload

from exabgp.util.intvalue import json_number
from exabgp.util.types import Buffer

if TYPE_CHECKING:
    from exabgp.bgp.message.open.capability.negotiated import Negotiated

from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.open.asn import AS_TRANS, ASN
from exabgp.bgp.message.update.attribute.attribute import Attribute

# =================================================================== ASPath (2)
# only 2-4% of duplicated data therefore it is not worth to cache


# HEAD and TAIL print a segment the way the configuration writes it, so a path shown by
# exabgp can be given back to it:  as-path [ 1 2 ] ( 3 4 ) confed-sequence [ 5 ]


class Segment:
    """One AS_PATH segment: its AS numbers in order, the subclass says which kind.

    This was a list subclass, which mypyc cannot compile. It keeps what the code used of
    the list: iteration, length, indexing, slicing to a segment of the same kind, append
    and extend, and equality with another segment or a list of the same AS numbers.
    """

    ID: ClassVar[int]
    NAME: ClassVar[str]
    HEAD: ClassVar[str]
    TAIL: ClassVar[str]
    # what the code asks of a segment, answered by the segment rather than by its class:
    # whether its AS numbers are in order (a sequence, not a set), and whether it is one of
    # the confederation's (RFC 5065), which leave the confederation stripped
    ORDERED: ClassVar[bool]
    CONFED: ClassVar[bool]

    def __init__(self, asns: Iterable[ASN] = ()) -> None:
        self.asns: list[ASN] = list(asns)

    def __iter__(self) -> Iterator[ASN]:
        return iter(self.asns)

    def __len__(self) -> int:
        return len(self.asns)

    def __bool__(self) -> bool:
        return bool(self.asns)

    @overload
    def __getitem__(self, index: int) -> ASN: ...

    @overload
    def __getitem__(self: _Segment, index: slice) -> _Segment: ...

    def __getitem__(self, index: int | slice) -> ASN | Self:
        if isinstance(index, slice):
            return type(self)(self.asns[index])
        return self.asns[index]

    def append(self, asn: ASN) -> None:
        self.asns.append(asn)

    def extend(self, asns: Iterable[ASN]) -> None:
        self.asns.extend(asns)

    # a list compared equal to any list of the same numbers, whatever the segment kind, and
    # defining __eq__ leaves the class unhashable, as the list was
    def __eq__(self, other: object) -> bool:
        if isinstance(other, Segment):
            return self.asns == other.asns
        if isinstance(other, list):
            return self.asns == other
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        # the operator, not a call to __eq__: it answers NotImplemented the way Python does,
        # where a compiled bool-typed local would refuse it
        return not self == other

    def __repr__(self) -> str:
        return repr(self.asns)


_Segment = TypeVar('_Segment', bound=Segment)


class SET(Segment):
    ID: ClassVar[int] = 0x01
    NAME: ClassVar[str] = 'as-set'
    HEAD: ClassVar[str] = '('
    TAIL: ClassVar[str] = ')'
    ORDERED: ClassVar[bool] = False
    CONFED: ClassVar[bool] = False


class SEQUENCE(Segment):
    ID: ClassVar[int] = 0x02
    NAME: ClassVar[str] = 'as-sequence'
    HEAD: ClassVar[str] = '['
    TAIL: ClassVar[str] = ']'
    ORDERED: ClassVar[bool] = True
    CONFED: ClassVar[bool] = False


class CONFED_SEQUENCE(Segment):
    ID: ClassVar[int] = 0x03
    NAME: ClassVar[str] = 'as-confed-sequence'
    HEAD: ClassVar[str] = 'confed-sequence ['
    TAIL: ClassVar[str] = ']'
    ORDERED: ClassVar[bool] = True
    CONFED: ClassVar[bool] = True


class CONFED_SET(Segment):
    ID: ClassVar[int] = 0x04
    NAME: ClassVar[str] = 'as-confed-set'
    HEAD: ClassVar[str] = 'confed-set ['
    TAIL: ClassVar[str] = ']'
    ORDERED: ClassVar[bool] = False
    CONFED: ClassVar[bool] = True


# TypeVar for segment types - allows slicing to preserve type
SegmentType = TypeVar('SegmentType', SET, SEQUENCE, CONFED_SEQUENCE, CONFED_SET)

# The four path segment types under one name. An AS path is a tuple of these.
PathSegment = SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET


class ASPath(Attribute):
    """AS Path attribute (code 2).

    Stores packed wire-format bytes. The wire format can be either 2-byte or 4-byte
    ASNs depending on the negotiated capability. The _asn4 flag tracks which format
    is stored.
    """

    ID: ClassVar = Attribute.CODE.AS_PATH
    FLAG: ClassVar = Attribute.Flag.TRANSITIVE

    AS_SET: ClassVar[int] = SET.ID
    AS_SEQUENCE: ClassVar[int] = SEQUENCE.ID
    AS_CONFED_SEQUENCE: ClassVar[int] = CONFED_SEQUENCE.ID
    AS_CONFED_SET: ClassVar[int] = CONFED_SET.ID

    # AS_PATH segment constants (RFC 4271)
    SEGMENT_MAX_LENGTH: ClassVar[int] = 255  # Maximum number of ASNs in single segment

    TREAT_AS_WITHDRAW: ClassVar[bool] = True
    MANDATORY: ClassVar[bool] = True
    VALID_ZERO: ClassVar[bool] = True

    Empty: ClassVar[ASPath | None] = None

    _DISPATCH: ClassVar[dict[int, type[SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET]]] = {
        SET.ID: SET,
        SEQUENCE.ID: SEQUENCE,
        CONFED_SEQUENCE.ID: CONFED_SEQUENCE,
        CONFED_SET.ID: CONFED_SET,
    }

    def __init__(self, packed: Buffer, asn4: bool = False) -> None:
        """Initialize from packed wire-format bytes.

        NO validation - trusted internal use only.
        Use from_packet() for wire data or make_aspath() for semantic construction.

        Args:
            packed: Raw attribute value bytes
            asn4: True if packed uses 4-byte ASNs, False for 2-byte
        """
        self._packed: Buffer = packed
        self._asn4: bool = asn4

    @classmethod
    def from_packet(cls, data: Buffer, asn4: bool) -> ASPath:
        """Validate and create from wire-format bytes.

        Args:
            data: Raw attribute value bytes from wire
            asn4: True if data uses 4-byte ASNs, False for 2-byte

        Returns:
            ASPath instance

        Raises:
            Notify: If data format is invalid
        """
        # Validate by attempting to parse - will raise Notify on error
        cls._unpack_segments_static(data, asn4)
        return cls(data, asn4)

    @classmethod
    def make_aspath(
        cls, segments: Sequence[SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET], asn4: bool = False
    ) -> ASPath:
        """Create from parsed segments.

        Args:
            segments: Sequence of AS path segments (SET, SEQUENCE, etc.)
            asn4: True to pack with 4-byte ASNs, False for 2-byte

        Returns:
            ASPath instance
        """
        packed = cls._pack_segments_raw(tuple(segments), asn4)
        return cls(packed, asn4)

    @property
    def aspath(self) -> tuple[SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET, ...]:
        """Get parsed AS path segments by unpacking from bytes."""
        return self._unpack_segments_static(self._packed, self._asn4)

    @property
    def index(self) -> Buffer:
        """Get the original packed data, used for indexing/caching."""
        return self._packed

    @property
    def as_seq(self) -> list[ASN]:
        """Get ASNs from SEQUENCE segments (flattened)."""
        result: list[ASN] = []
        for seg in self.aspath:
            if seg.ORDERED:
                result.extend(seg)
        return result

    def has_confed(self) -> bool:
        """Whether the path holds an AS_CONFED_SEQUENCE or an AS_CONFED_SET (RFC 5065)."""
        return any(seg.CONFED for seg in self.aspath)

    def without_confed(self) -> ASPath:
        """The path a peer outside the confederation may be sent (RFC 5065 5)."""
        outside = tuple(seg for seg in self.aspath if not seg.CONFED)
        return type(self)(self._pack_segments_raw(outside, self._asn4), self._asn4)

    def has_set(self) -> bool:
        """Whether the path holds an AS_SET or an AS_CONFED_SET, both deprecated by RFC 9774."""
        return any(not seg.ORDERED for seg in self.aspath)

    @property
    def as_set(self) -> list[ASN]:
        """Get ASNs from SET segments (flattened)."""
        result: list[ASN] = []
        for seg in self.aspath:
            if not seg.ORDERED:
                result.extend(seg)
        return result

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ASPath):
            return False
        return (
            self.ID == other.ID
            and self.FLAG == other.FLAG
            and self._asn4 == other._asn4
            and self._packed == other._packed
        )

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __len__(self) -> int:
        return len(self._packed)

    def __repr__(self) -> str:
        return self.string()

    def string(self) -> str:
        parts = []
        for content in self.aspath:
            part = '{} {} {}'.format(content.HEAD, ' '.join(str(_) for _ in content), content.TAIL)
            parts.append(part)
        return ' '.join(parts)

    def index_detail(self) -> str:
        # An empty path has no text, as no path has none, but they are sent apart: an external
        # peer gets our AS in place of a missing AS_PATH, and an empty one as it was written.
        return '' if self._packed else f' empty-as-path-0x{self.ID:02x}'

    def json(self, compact: bool = False) -> str:
        jason = {}
        for pos, content in enumerate(self.aspath):
            jason[pos] = {
                'element': content.NAME,
                'value': [asn.value for asn in content],
            }
        return json.dumps(jason, default=json_number)

    @classmethod
    def _unpack_segments_static(
        cls, data: Buffer, asn4: bool
    ) -> tuple[SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET, ...]:
        """Unpack segments from wire format."""
        unpacker = '!L' if asn4 else '!H'
        length = 4 if asn4 else 2
        aspath: list[SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET] = []

        try:
            while data:
                stype = data[0]
                slen = data[1]

                if stype not in cls._DISPATCH:
                    raise Notify(3, 11, f'unknown segment type {stype}')

                # RFC 7606 7.2 and RFC 6793 6 both make a Path Segment Length of zero
                # malformed. It used to be read as an empty segment, so `02 00` announced
                # the route. An attribute of zero LENGTH, carrying no segment at all, is a
                # different thing and stays legal: this loop is never entered for it.
                if slen == 0:
                    raise Notify(3, 11, 'zero length AS path segment sent')

                end = 2 + (slen * length)
                sdata = data[2:end]
                data = data[end:]
                asns = cls._DISPATCH[stype]()

                for _ in range(slen):
                    asn = unpack(unpacker, sdata[:length])[0]
                    asns.append(ASN(asn))
                    sdata = sdata[length:]

                aspath.append(asns)

        except IndexError:
            raise Notify(3, 11, 'not enough data to decode AS_PATH or AS4_PATH') from None
        except error:  # struct
            raise Notify(3, 11, 'not enough data to decode AS_PATH or AS4_PATH') from None

        return tuple(aspath)

    @classmethod
    def _pack_segments_raw(
        cls, segments: tuple[SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET, ...], asn4: bool
    ) -> bytes:
        """Pack segments to wire format (without attribute header)."""
        result = b''
        for content in segments:
            result += cls._segment(content.ID, content, asn4)
        return result

    @classmethod
    def _segment(cls, seg_type: int, values: SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET, asn4: bool) -> bytes:
        length = len(values)
        if length == 0:
            return b''
        if length > cls.SEGMENT_MAX_LENGTH:
            first_half = type(values)(values[: cls.SEGMENT_MAX_LENGTH])
            second_half = type(values)(values[cls.SEGMENT_MAX_LENGTH :])
            return cls._segment(seg_type, first_half, asn4) + cls._segment(seg_type, second_half, asn4)
        return bytes([seg_type, length]) + b''.join(v.pack_asn(asn4) for v in values)

    def pack_attribute(self, negotiated: Negotiated) -> bytes:
        """Pack for sending to peer.

        Handles format conversion based on negotiated capability:
        - If peer supports ASN4: send with 4-byte ASNs
        - If peer doesn't support ASN4: send with 2-byte ASNs, use AS_TRANS for large ASNs,
          and add AS4_PATH attribute for the real values
        """
        if negotiated.asn4:
            # Peer supports ASN4, ensure we pack with 4-byte format
            if self._asn4:
                # Already in 4-byte format
                return self._attribute(self._packed)
            else:
                # Convert from 2-byte to 4-byte format
                return self._attribute(self._pack_segments_raw(self.aspath, asn4=True))

        # Peer doesn't support ASN4, need 2-byte format with possible AS_TRANS
        has_large_asn = False
        astrans = []

        for content in self.aspath:
            local = content.__class__()
            for asn in content:
                if not asn.asn4():
                    local.append(asn)
                else:
                    local.append(AS_TRANS)
                    has_large_asn = True
            astrans.append(local)

        message = self._attribute(self._pack_segments_raw(tuple(astrans), asn4=False))
        if not has_large_asn:
            return message

        # RFC 6793 4.2.2 and 6: the AS4_PATH built beside the AS_PATH MUST exclude every
        # AS_CONFED_SEQUENCE and AS_CONFED_SET segment. Copying the path unfiltered leaked
        # confederation membership past the confederation border, in an attribute the RFC
        # says may not carry those segment types at all. A path made of nothing but
        # confederation segments leaves no AS4_PATH to send.
        outside = tuple(c for c in self.aspath if not c.CONFED)
        as4_packed = AS4Path._pack_segments_raw(outside, asn4=True)
        if as4_packed:
            message += AS4Path._attribute(as4_packed)

        return message

    @classmethod
    def unpack_attribute(cls, data: Buffer, negotiated: Negotiated) -> Attribute:
        if not bytes(data):
            assert cls.Empty is not None  # Set after class definition
            return cls.Empty
        return cls.from_packet(data, negotiated.asn4)


Attribute.register()(ASPath)


ASPath.Empty = ASPath(b'', asn4=False)


# Backward compatibility alias
AS2Path = ASPath


# ================================================================= AS4Path (17)


class AS4Path(ASPath):
    """AS4_PATH attribute (code 17). Always uses 4-byte ASNs."""

    ID: ClassVar = Attribute.CODE.AS4_PATH
    FLAG: ClassVar = Attribute.Flag.TRANSITIVE | Attribute.Flag.OPTIONAL

    # RFC 6793 section 6 chose attribute discard for a malformed AS4_PATH and said why:
    # the path which matters during the transition is the one in AS_PATH, and that one is
    # still there. RFC 7606 section 7 leaves attribute 17 to that rule. Inherited from
    # ASPath, TREAT_AS_WITHDRAW withdrew every prefix in the UPDATE instead.
    TREAT_AS_WITHDRAW: ClassVar[bool] = False
    DISCARD: ClassVar[bool] = True
    # RFC 6793 6: an AS4_PATH "too small (i.e., less than 6) for the attribute to carry at
    # least one AS number" is malformed, and RFC 7606 4 lets only AS_PATH and
    # ATOMIC_AGGREGATE be empty. Inherited from ASPath, an empty one was accepted and merged.
    VALID_ZERO: ClassVar[bool] = False

    def __init__(self, packed: Buffer, asn4: bool = True) -> None:
        """Initialize from packed wire-format bytes.

        AS4Path always uses 4-byte ASNs, so asn4 parameter is ignored.
        """
        super().__init__(packed, asn4=True)

    @classmethod
    def from_packet(cls, data: Buffer, asn4: bool = True) -> AS4Path:
        """Validate and create from wire-format bytes.

        AS4Path always uses 4-byte ASNs.
        """
        # Validate by attempting to parse - will raise Notify on error
        segments = cls._unpack_segments_static(data, asn4=True)

        # RFC 6793 6: AS_CONFED_SEQUENCE and AS_CONFED_SET must never be carried in an
        # AS4_PATH, and one which arrives with them has those path segments discarded, the
        # attribute fields adjusted, and the UPDATE processed as it stands. Keeping them let
        # a peer outside our confederation put a confederation AS number into the path we
        # publish, because the merge folds AS_CONFED_SEQUENCE into as_seq with the rest.
        outside = tuple(s for s in segments if not s.CONFED)
        if len(outside) != len(segments):
            return cls(cls._pack_segments_raw(outside, asn4=True))
        return cls(data)

    @classmethod
    def make_aspath(
        cls, segments: Sequence[SET | SEQUENCE | CONFED_SEQUENCE | CONFED_SET], asn4: bool = True
    ) -> AS4Path:
        """Create from parsed segments. Always uses 4-byte ASNs."""
        packed = cls._pack_segments_raw(tuple(segments), asn4=True)
        return cls(packed)

    def pack_attribute(self, negotiated: Negotiated | None = None) -> bytes:
        """Pack AS4_PATH. Always uses 4-byte format."""
        return self._attribute(self._packed)

    @classmethod
    def unpack_attribute(cls, data: Buffer, negotiated: Negotiated) -> Attribute:
        if not len(data):
            raise Notify(3, 11, 'an AS4_PATH of length zero carries no AS number')
        return cls.from_packet(data)


Attribute.register()(AS4Path)
