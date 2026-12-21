"""nlri.py

Created by Evelio Vila on 2016-11-26. eveliovila@gmail.com
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from struct import pack, unpack
from typing import TYPE_CHECKING, Any, ClassVar, Self, TypeVar, cast

from exabgp.util.types import Buffer

if TYPE_CHECKING:
    from exabgp.bgp.message.open.capability.negotiated import Negotiated

from exabgp.bgp.message import Action
from exabgp.bgp.message.notification import NLRIDiscard, Notify
from exabgp.bgp.message.update.nlri import NLRI
from exabgp.bgp.message.update.nlri.qualifier import RouteDistinguisher
from exabgp.bgp.message.update.nlri.qualifier.path import PathInfo
from exabgp.protocol.family import AFI, SAFI, Family

# https://tools.ietf.org/html/rfc7752#section-3.2
#
#      0                   1                   2                   3
#      0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
#     +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
#     |            NLRI Type          |     Total NLRI Length         |
#     +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
#     |                                                               |
#     //                  Link-State NLRI (variable)                 //
#     |                                                               |
#     +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
#
#      0                   1                   2                   3
#      0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
#     +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
#     |            NLRI Type          |     Total NLRI Length         |
#     +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
#     |                                                               |
#     +                       Route Distinguisher                     +
#     |                                                               |
#     +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
#     |                                                               |
#     //                  Link-State NLRI (variable)                 //
#     |                                                               |
#     +-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
#
#                   +------+---------------------------+
#                   | Type | NLRI Type                 |
#                   +------+---------------------------+
#                   |  1   | Node NLRI                 |
#                   |  2   | Link NLRI                 |
#                   |  3   | IPv4 Topology Prefix NLRI |
#                   |  4   | IPv6 Topology Prefix NLRI |
#                   +------+---------------------------+
# ==================================================================== BGP LINK_STATE
#            +-------------+----------------------------------+
#            | Protocol-ID | NLRI information source protocol |
#            +-------------+----------------------------------+
#            |      1      | IS-IS Level 1                    |
#            |      2      | IS-IS Level 2                    |
#            |      3      | OSPFv2                           |
#            |      4      | Direct                           |
#            |      5      | Static configuration             |
#            |      6      | OSPFv3                           |
#            |      7      | BGP                              |
#            |      8      | RSVP-TE                          |
#            |      9      | Segment Routing                  |
#            +-------------+----------------------------------+
# ===================================================================== PROTO_ID

# The IANA "BGP-LS Protocol-IDs" registry, which has grown since RFC 7752 listed six
# codes: 7 is BGP (RFC 9086), 8 is RSVP-TE and 9 is Segment Routing.
#
# This names the codes; it does not gate them.  RFC 9552 8.2.2 says a Link-State NLRI
# "MUST NOT be considered malformed or invalid based on the inclusion/exclusion of TLVs
# or contents of the TLV fields", and the Protocol-ID is the contents of a field.  A
# decoder which refused what it had not heard of took the session down the day a peer
# started advertising Segment Routing topology, which is the failure this registry used
# to cause when it was used as a whitelist.
PROTO_CODES: dict[int, str] = {
    1: 'isis_l1',
    2: 'isis_l2',
    3: 'ospf_v2',
    4: 'direct',
    5: 'static',
    6: 'ospfv3',
    7: 'bgp',
    8: 'rsvp_te',
    9: 'segment_routing',
    # not RFC/draft defined
    227: 'freertr',
}

T = TypeVar('T', bound='BGPLS')


class BGPLS(NLRI):
    # BGPLS has no additional instance attributes beyond NLRI base class
    __slots__ = ()

    registered_bgpls: ClassVar[dict[int, type[BGPLS]]] = {}

    CODE: ClassVar[int] = -1
    NAME: ClassVar[str] = 'Unknown'
    SHORT_NAME: ClassVar[str] = 'unknown'

    # Type declaration: subclasses may pass packed data or leave as empty
    _packed: Buffer

    def __init__(self, addpath: PathInfo | None = None) -> None:
        NLRI.__init__(self, AFI.bgpls, SAFI.bgp_ls)
        self._packed = b''

    def pack_nlri(self, negotiated: Negotiated) -> Buffer:
        # RFC 7911 ADD-PATH is possible for BGP-LS but not yet implemented
        # TODO: implement addpath support when negotiated.addpath.send(AFI.bgpls, self.safi)
        # Wire format: [type(2)][length(2)][payload] - _packed includes header
        return self._wire()

    def index(self) -> bytes:
        # Wire format: [family][type(2)][length(2)][payload] - _packed includes header
        return bytes(Family.index(self)) + self._wire()

    def _wire(self) -> bytes:
        """The bytes this NLRI occupies on the wire, route distinguisher included.

        RFC 7752 section 3.2 puts the route distinguisher between the header and the
        descriptors of a VPN NLRI, and counts it in the announced length.  unpack_nlri
        slices it out so the descriptor parsers see the payload alone, and `_packed` is
        what is left.  Handing that back announced a route belonging to no VPN, under a
        length eight bytes short, which this decoder then refused to read again: what a
        decoder accepts it has to be able to re-encode (EXA_STYLE 1.1).

        An unregistered code never reaches that slice, so its `_packed` is already the
        whole announced wire.  The non-VPN SAFI carries the NORD sentinel and an NLRI built
        from configuration may carry no route distinguisher at all, and one is only ever
        sliced out when there is a real one, so the route distinguisher is the test rather
        than `self.safi`: a generic of the bgp-ls-vpn SAFI has none to put back.
        """
        route_d = getattr(self, 'route_d', None)
        if route_d is None or route_d is RouteDistinguisher.NORD:
            return bytes(self._packed)
        packed_rd = bytes(route_d.pack_rd())
        assert len(packed_rd) == RouteDistinguisher.LENGTH, 'a route distinguisher is eight octets'
        descriptors = bytes(self._packed[4:])
        announced = len(descriptors) + len(packed_rd)
        assert announced <= 0xFFFF, 'a BGP-LS NLRI announces its length in two octets'
        return pack('!HH', self.CODE, announced) + packed_rd + descriptors

    @classmethod
    def unpack_bgpls_nlri(cls, data: Buffer, rd: RouteDistinguisher) -> BGPLS:
        """Unpack NLRI-type-specific data. Override in subclasses."""
        raise NotImplementedError(f'{cls.__name__} must implement unpack_bgpls_nlri')

    def extensive(self) -> str:
        # the text API has always named bgp-ls for both SAFI, and is read by that name
        return f'afi {self.afi} safi {SAFI.bgp_ls}'

    def __len__(self) -> int:
        # _packed includes 4-byte header
        return len(self._packed)

    def __hash__(self) -> int:
        # _packed includes header
        return hash((self.afi, self.safi, self.CODE, self._packed))

    def __str__(self) -> str:
        # _packed includes 4-byte header, payload starts at offset 4
        payload = self._packed[4:] if len(self._packed) > 4 else b''
        return 'bgp-ls:{}:{}'.format(
            self.registered_bgpls.get(self.CODE, self).SHORT_NAME.lower(),
            '0x' + ''.join(f'{_:02x}' for _ in payload),
        )

    # BGP-LS NLRI keep their descriptors in slots and everything else in an instance
    # __dict__: route_d today, set by every subclass and read by __eq__, __hash__ and
    # json().  The copy methods used to say "BGPLS has empty __slots__ - nothing else to
    # copy", which is true of this class and false of every subclass of it, so a copied
    # route lost its route distinguisher and then raised AttributeError when compared.
    #
    # This copies whatever the instance holds rather than naming route_d.  Naming it would
    # be the same mistake one attribute later, which is exactly what the first version of
    # this fix did.
    def _copy_instance_state(self, new: BGPLS, memo: dict[Any, Any] | None = None) -> None:
        """Carry the instance state across a copy, deeply when asked to.

        From __getstate__(): a compiled class (plan/wip-mypyc.md) has no __dict__, and lists
        its attributes there. The interpreter answers (dict, slots) for a class with both.
        """
        state = self.__getstate__()
        parts = state if isinstance(state, tuple) else (state,)
        for part in parts:
            for attribute, value in cast(dict[str, Any], part or {}).items():
                setattr(new, attribute, deepcopy(value, memo) if memo is not None else value)

    def __copy__(self) -> BGPLS:
        new = self._fresh()
        # NLRI slots (includes Family slots: _afi, _safi)
        self._copy_nlri_slots(new)
        self._copy_instance_state(new)
        return new

    def __deepcopy__(self, memo: dict[Any, Any]) -> BGPLS:
        new = self._fresh()
        memo[id(self)] = new
        # NLRI slots (includes Family slots: _afi, _safi)
        self._deepcopy_nlri_slots(new, memo)
        self._copy_instance_state(new, memo)
        return new

    @classmethod
    def register_bgpls(cls, klass: type[BGPLS]) -> type[BGPLS]:
        if klass.CODE in cls.registered_bgpls:
            raise RuntimeError('only one BGP LINK_STATE registration allowed')
        cls.registered_bgpls[klass.CODE] = klass
        return klass

    # [type(2)][length(2)][protocol-id(1)][identifier(8)] before the first TLV
    DESCRIPTOR_OFFSET: ClassVar[int] = 13

    @classmethod
    def check_length(cls, data: Buffer, minimum: int) -> None:
        """Reject wire data too short for this NLRI type.

        Args:
            data: Complete wire format, header included
            minimum: Smallest acceptable size, header included

        Raises:
            Notify: If the data is shorter than the minimum
        """
        if len(data) < minimum:
            raise Notify.short(3, 10, f'BGP-LS {cls.__name__} NLRI', minimum, len(data))

    @classmethod
    def iter_tlvs(cls, data: Buffer) -> Iterator[tuple[int, Buffer]]:
        """Walk a sequence of TLVs, checking every boundary as it goes.

        Args:
            data: The TLV sequence

        Yields:
            (type, value) for each TLV

        Raises:
            Notify: If a TLV header is truncated or a TLV runs past the data
        """
        while data:
            if len(data) < 4:
                raise Notify(3, 10, f'BGP-LS {cls.__name__} NLRI ends with a truncated TLV header')
            tlv_type, tlv_length = unpack('!HH', bytes(data[:4]))
            if len(data) < 4 + tlv_length:
                raise Notify(
                    3,
                    10,
                    f'BGP-LS {cls.__name__} NLRI TLV {tlv_type} claims {tlv_length} bytes but only {len(data) - 4} remain',
                )
            yield tlv_type, data[4 : 4 + tlv_length]
            data = data[4 + tlv_length :]

    @classmethod
    def iter_ordered_tlvs(cls, data: Buffer) -> Iterator[tuple[int, Buffer]]:
        """iter_tlvs, refusing the NLRI when a TLV is not in the order RFC 9552 5.1 sets.

        Ascending by type, then, for TLVs of one type, by Length, then by Value compared
        as opaque octets. 8.2.2 lists the rule among the syntactic checks a speaker MUST
        perform, and the length still frames the NLRI, so only this NLRI is discarded.
        """
        previous: tuple[int, int, bytes] = (0, 0, b'')
        for tlv_type, value in cls.iter_tlvs(data):
            current = (tlv_type, len(value), bytes(value))
            if current < previous:
                raise NLRIDiscard(
                    f'BGP-LS {cls.__name__} NLRI TLV {tlv_type} follows TLV {previous[0]}, not in ascending order'
                )
            previous = current
            yield tlv_type, value

    @classmethod
    def unpack_nlri(
        cls, afi: AFI, safi: SAFI, data: Buffer, action: Action, addpath: bool, negotiated: Negotiated
    ) -> tuple[NLRI, Buffer]:
        # RFC 7911 3: with ADD-PATH negotiated the peer puts a four byte Path
        # Identifier in front of every NLRI of this family, and it has to come off
        # before the NLRI is read.
        original_size = len(data)
        path_info, data = NLRI.consume_path_information(data, addpath)
        # BGP-LS NLRI header: type(2) + length(2) = 4 bytes minimum
        if len(data) < 4:
            raise Notify.short(3, 10, 'BGP-LS NLRI', 4, len(data))
        code, length = unpack('!HH', bytes(data[:4]))

        # the announced length covers the route distinguisher, so anything below its
        # size leaves a negative payload length. Only a registered code does that
        # subtraction: an unregistered one keeps the whole wire format, and refusing it
        # here reset the session over an NLRI which used to be stored as a generic and
        # rendered perfectly well.
        if safi == SAFI.bgp_ls_vpn and code in cls.registered_bgpls and length < 8:
            raise Notify(3, 10, f'BGP-LS VPN NLRI announces {length} bytes, less than its route distinguisher')

        if len(data) < length + 4:
            raise Notify.short(3, 10, 'BGP-LS NLRI', length + 4, len(data))

        # the length was read and checked above, so the next NLRI starts past this one
        skip = original_size - len(data) + length + 4
        try:
            klass = cls._decoded(code, length, data, safi)
        except NLRIDiscard as discard:
            discard.skip = skip
            assert discard.skip > 0, 'a discarded NLRI is stepped over, not re-read'
            raise
        except Notify as error:
            # RFC 9552 8.2.2: everything below this point is inside a length which frames
            # the NLRI, so whatever is wrong in there, a sub-TLV of the wrong size, a TLV
            # running past the Total NLRI Length, a mandatory TLV missing, the error lets
            # us "skip the malformed NLRI(s) and continue the processing of the rest of the
            # BGP UPDATE message".  Only a length which does not fit, refused above, leaves
            # no way to find the next NLRI and resets the session.
            framed = NLRIDiscard(error.detail)
            framed.skip = skip
            assert framed.skip > 0, 'a discarded NLRI is stepped over, not re-read'
            raise framed from error
        klass.addpath = path_info
        return klass, data[length + 4 :]

    @classmethod
    def _decoded(cls, code: int, length: int, data: Buffer, safi: SAFI) -> BGPLS:
        """The NLRI of `code` from its framed bytes, parsed now rather than lazily."""
        if code in cls.registered_bgpls:
            if safi == SAFI.bgp_ls_vpn:
                # Only this branch reads a route distinguisher, so only this branch needs
                # the twelve bytes holding one. Asking for them before the header was read
                # refused a short generic which the peer had framed correctly, and made the
                # decoder refuse the four bytes such a generic packs back out.
                if len(data) < 12:
                    raise Notify.short(3, 10, 'BGP-LS VPN NLRI', 12, len(data))
                # Extract Route Distinguisher (between header and payload)
                rd: RouteDistinguisher = RouteDistinguisher.unpack_routedistinguisher(bytes(data[4:12]))
                # Reconstruct wire format without RD: [type(2)][length(2)][payload]
                # Original length includes RD (8 bytes), subtract for payload-only length
                payload_length = length - 8
                wire_format = pack('!HH', code, payload_length) + bytes(data[12 : length + 4])
                klass = cls.registered_bgpls[code].unpack_bgpls_nlri(wire_format, rd)
            else:
                rd = RouteDistinguisher.NORD
                # Complete wire format including 4-byte header
                wire_format = bytes(data[0 : length + 4])
                klass = cls.registered_bgpls[code].unpack_bgpls_nlri(wire_format, rd)
        else:
            # GenericBGPLS receives complete wire format including header
            wire_format = bytes(data[0 : length + 4])
            klass = GenericBGPLS(code, wire_format)

        # the descriptors parse lazily, so a sub-tlv this decoder cannot read used to be
        # accepted here and fail later in the API writer calling json(): a raw exception
        # several layers from the wire, where nothing treats it as a protocol error.
        # Parse now, so a malformed sub-tlv is refused at the boundary, where unpack_nlri
        # turns it into the NLRI discard of RFC 9552 8.2.2
        klass.check()

        # the constructors name the bgp-ls SAFI. A route has to be of the family the session
        # negotiated, which is the one the RIB, its limits and its stale routes are asked for
        klass._safi = safi
        return klass

    def check(self) -> None:
        """Parse eagerly whatever this NLRI parses lazily, at the boundary.

        A class with no lazy descriptors has nothing to do.  A class with them overrides
        this and touches its own parse, so the Notify comes out of unpack_nlri, as the
        NLRIDiscard which drops this NLRI alone: EXA_STYLE.md 1.1, validate once, at the
        boundary.
        """

    def _raw(self) -> str:
        # _packed includes 4-byte header
        return ''.join(f'{_:02X}' for _ in self._packed)


NLRI.register(AFI.bgpls, SAFI.bgp_ls_vpn)(BGPLS)
NLRI.register(AFI.bgpls, SAFI.bgp_ls)(BGPLS)


class GenericBGPLS(BGPLS):
    __slots__ = ('_code',)

    def _fresh(self) -> Self:
        return type(self)(self._code, self._packed)

    def __init__(self, code: int, packed: Buffer) -> None:
        """Create GenericBGPLS with complete wire format.

        Args:
            code: NLRI type code
            packed: Complete wire format including 4-byte header [type(2)][length(2)][payload]
        """
        BGPLS.__init__(self)
        self._code = code
        self._packed = packed

    @property
    def route_code(self) -> int:
        """Route type code - stored from wire bytes.

        Note: Named route_code to avoid overriding base BGPLS.CODE ClassVar.
        """
        return self._code

    def json(self, announced: bool = True, compact: bool = False) -> str:
        return f'{{ "code": {self.route_code:d}, "parsed": false, "raw": "{self._raw()}" }}'
