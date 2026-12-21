"""tunnel_encap/tlv.py

Base classes for Tunnel Encapsulation Attribute TLVs (RFC 9012).

Outer TLV (Tunnel Type TLV):
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
 |     Tunnel Type (2 octets)    |
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
 |     Length (2 octets)         |
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
 |     Value (variable)          |
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+

Sub-TLV (within tunnel type Value):
 For types 0-127:
 +-+-+-+-+-+-+-+-+
 | Type (1 octet)|
 +-+-+-+-+-+-+-+-+
 | Length (1 octet)              |  <- length of Value only
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
 |    Value (variable)           |
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+

 For types 128-255:
 +-+-+-+-+-+-+-+-+
 | Type (1 octet)|
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
 |    Length (2 octets)          |  <- length of Value only
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
 |    Value (variable)           |
 +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
"""

from __future__ import annotations

from struct import pack, unpack
from typing import Any, ClassVar

from exabgp.bgp.message.notification import Notify
from exabgp.util import hexstring
from exabgp.util.types import Buffer


class TunnelTypeTLV:
    """Base class for a Tunnel Type TLV within the Tunnel Encap attribute.

    Subclasses register themselves by tunnel type number via register().
    Each subclass handles the Value portion of one tunnel type.
    """

    TUNNEL_TYPE: ClassVar[int] = -1

    registered_tunnel_types: ClassVar[dict[int, type[TunnelTypeTLV]]] = {}

    def __init__(self, packed: Buffer) -> None:
        self._packed: bytes = bytes(packed)

    @classmethod
    def register(cls, tunnel_type: int | None = None) -> Any:
        def decorator(klass: type[TunnelTypeTLV]) -> type[TunnelTypeTLV]:
            ttype = tunnel_type if tunnel_type is not None else klass.TUNNEL_TYPE
            if ttype in cls.registered_tunnel_types:
                raise RuntimeError(f'Tunnel type {ttype} already registered')
            cls.registered_tunnel_types[ttype] = klass
            klass.TUNNEL_TYPE = ttype
            return klass

        return decorator

    @classmethod
    def unpack_tunnel(cls, tunnel_type: int, data: Buffer) -> TunnelTypeTLV:
        if tunnel_type in cls.registered_tunnel_types:
            return cls.registered_tunnel_types[tunnel_type].unpack(data)
        # RFC 9012 section 13: "The final octet of a TLV MUST also be the final octet of
        # its final sub-TLV."  That is a property of the framing, not of the meaning, so it
        # holds for a tunnel type we do not know as much as for one we do.  Walking the
        # chain here checks it without reading a single value: the same section forbids
        # interpreting an unrecognised sub-TLV, and the TLV is still kept as opaque bytes
        # so it is propagated exactly as it arrived.
        SubTLV.walk_subtlvs(data)
        return GenericTunnelTLV(tunnel_type, data)

    def pack(self) -> bytes:
        """Pack this tunnel TLV including outer type(2) + length(2) header."""
        value = self.pack_value()
        return pack('!HH', self.TUNNEL_TYPE, len(value)) + value

    def pack_value(self) -> bytes:
        return self._packed

    def json(self) -> str:
        return f'"tunnel-type-{self.TUNNEL_TYPE}": "{hexstring(self._packed)}"'

    def __str__(self) -> str:
        return f'tunnel-type:{self.TUNNEL_TYPE}'

    @classmethod
    def unpack(cls, data: Buffer) -> TunnelTypeTLV:
        raise NotImplementedError


class GenericTunnelTLV(TunnelTypeTLV):
    """Unknown tunnel type — store raw bytes."""

    def __init__(self, tunnel_type: int, data: Buffer) -> None:
        self._tunnel_type = tunnel_type
        self._packed = bytes(data)

    def pack(self) -> bytes:
        return pack('!HH', self._tunnel_type, len(self._packed)) + self._packed

    def __str__(self) -> str:
        return f'tunnel-type:{self._tunnel_type}'

    @classmethod
    def unpack(cls, data: Buffer) -> GenericTunnelTLV:
        raise NotImplementedError('GenericTunnelTLV is constructed directly, not via unpack()')

    def json(self) -> str:
        return f'"tunnel-type-{self._tunnel_type}": "{hexstring(self._packed)}"'


class MalformedSubTLV(Exception):
    """A sub-TLV decoder refusing the value it was handed.

    RFC 9012 section 13: "In general, if a TLV contains a sub-TLV that is malformed, the
    sub-TLV MUST be treated as if it were an unrecognized sub-TLV", and an unrecognized
    sub-TLV is left out of the interpretation and kept in what we propagate.  A decoder
    raises this rather than inventing a value out of the peer's bytes, and
    `SubTLV.unpack_subtlvs` wraps the value in a `GenericSubTLV`, which is what
    "unrecognized" already means in this file.

    Not a `Notify`: the session survives, and the enclosing Tunnel TLV is not malformed.
    The one exception the section makes, a malformed Tunnel Egress Endpoint sub-TLV which
    removes its whole TLV from the attribute, cannot arise here because exabgp registers
    no decoder for that sub-TLV and so never finds it malformed.
    """


class SubTLV:
    """Base class for Sub-TLVs within a Tunnel Type value.

    Wire format per RFC 9012:
    - Types 0-127: type(1) + length(1) + value(variable)
    - Types 128-255: type(1) + length(2) + value(variable)
    """

    SUBTYPE: ClassVar[int] = -1

    registered_subtypes: ClassVar[dict[int, type[SubTLV]]] = {}

    def __init__(self, packed: Buffer) -> None:
        self._packed: bytes = bytes(packed)

    @classmethod
    def register(cls, subtype: int | None = None) -> Any:
        def decorator(klass: type[SubTLV]) -> type[SubTLV]:
            stype = subtype if subtype is not None else klass.SUBTYPE
            if stype in cls.registered_subtypes:
                raise RuntimeError(f'SubTLV subtype {stype} already registered')
            cls.registered_subtypes[stype] = klass
            klass.SUBTYPE = stype
            return klass

        return decorator

    @classmethod
    def walk_subtlvs(cls, data: Buffer) -> list[tuple[int, Buffer]]:
        """Split a Tunnel TLV value into its sub-TLVs without interpreting any of them.

        Framing only: the type number picks the width of the length field and nothing
        else is read.  RFC 9012 section 13 makes a chain which does not end exactly at
        the end of its TLV malformed, and `TunnelEncap.TREAT_AS_WITHDRAW` turns the
        `Notify` raised here into the treat-as-withdraw the section asks for.

        Bounded: each iteration reads a header of at least two octets and then drops at
        least that many from `data`, so the walk runs at most `len(data) // 2` times.
        """
        framed: list[tuple[int, Buffer]] = []
        while data:
            subtype = data[0]

            # RFC 9012 section 14.6: a sub-TLV type below 128 carries a one octet length,
            # 128 and above carries two.
            if subtype < 128:
                if len(data) < 2:
                    raise Notify.short(3, 1, f'Sub-TLV header of type {subtype}', 2, len(data))
                length: int = data[1]
                header_size = 2
            else:
                if len(data) < 3:
                    raise Notify.short(3, 1, f'Sub-TLV header of type {subtype}', 3, len(data))
                length = unpack('!H', data[1:3])[0]
                header_size = 3

            if len(data) < header_size + length:
                raise Notify.short(3, 1, 'Sub-TLV', header_size + length, len(data))
            framed.append((subtype, data[header_size : header_size + length]))
            data = data[header_size + length :]
        return framed

    @classmethod
    def unpack_subtlvs(cls, data: Buffer) -> list[SubTLV]:
        result: list[SubTLV] = []
        for subtype, value in cls.walk_subtlvs(data):
            if subtype in cls.registered_subtypes:
                try:
                    subtlv = cls.registered_subtypes[subtype].unpack(value)
                except MalformedSubTLV:
                    subtlv = GenericSubTLV(subtype, value)
            else:
                subtlv = GenericSubTLV(subtype, value)
            result.append(subtlv)
        return result

    def pack(self) -> bytes:
        """Pack sub-TLV with type + length + value header per RFC 9012."""
        value = self.pack_value()
        if self.SUBTYPE < 128:
            return pack('!BB', self.SUBTYPE, len(value)) + value
        else:
            return pack('!BH', self.SUBTYPE, len(value)) + value

    def pack_value(self) -> bytes:
        return self._packed

    def json(self) -> str:
        raise NotImplementedError

    @classmethod
    def unpack(cls, data: Buffer) -> SubTLV:
        raise NotImplementedError


class GenericSubTLV(SubTLV):
    """Unknown sub-TLV type — store raw bytes."""

    def __init__(self, subtype: int, data: Buffer) -> None:
        self._subtype = subtype
        self._packed = bytes(data)

    def pack(self) -> bytes:
        """Pack with proper length encoding per RFC 9012."""
        if self._subtype < 128:
            return pack('!BB', self._subtype, len(self._packed)) + self._packed
        else:
            return pack('!BH', self._subtype, len(self._packed)) + self._packed

    @classmethod
    def unpack(cls, data: Buffer) -> GenericSubTLV:
        raise NotImplementedError('GenericSubTLV is constructed directly')

    def json(self) -> str:
        return f'"unknown-subtlv-{self._subtype}": "{hexstring(self._packed)}"'

    def __str__(self) -> str:
        # the default is the address of the object, which AttributeCollection.index() would hold
        return f'unknown-subtlv-{self._subtype}:{hexstring(self._packed)}'
