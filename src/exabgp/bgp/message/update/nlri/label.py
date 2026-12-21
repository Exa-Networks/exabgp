"""label.py (MPLS Labeled Routes)

Created by Thomas Mangin on 2014-06-27.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)

RFC References:
===============

RFC 3107 - Carrying Label Information in BGP-4
https://www.rfc-editor.org/rfc/rfc3107.html

    Defines how MPLS labels are carried in BGP UPDATE messages.
    Labels are prepended to the NLRI prefix within MP_REACH_NLRI.

    SAFI value: 4 (SAFI_NLRI_MPLS / nlri_mpls)

    Wire format for labeled NLRI:

        +---------------------------+
        |   Length (1 octet)        |  <- Total bits: label_bits + prefix_bits
        +---------------------------+
        |   Label 1 (3 octets)      |  <- 20-bit label + 3 exp + 1 BoS
        +---------------------------+
        |   Label 2 (3 octets)      |  <- Optional, if label stack
        +---------------------------+
        |   ...                     |
        +---------------------------+
        |   Label N (3 octets)      |  <- Last label has BoS=1
        +---------------------------+
        |   Prefix (variable)       |  <- IP prefix bytes
        +---------------------------+

    Label encoding (3 bytes / 24 bits):
        - Bits 0-19:  Label value (20 bits)
        - Bits 20-22: Experimental/TC (3 bits)
        - Bit 23:     Bottom of Stack (BoS) - 1 if last label

    Special label values:
        - 0x800000: Withdrawal label (label=524288 with BoS)
        - 0x000000: Next-hop label

    Length field calculation:
        Length = (num_labels * 24) + prefix_mask_bits

    Example: /24 prefix with one label
        Length = 24 + 24 = 48 bits
        Wire: [0x30][label 3 bytes][prefix 3 bytes] = 7 bytes total

RFC 8277 - Using BGP to Bind MPLS Labels to Address Prefixes
https://www.rfc-editor.org/rfc/rfc8277.html

    Obsoletes RFC 3107. Without the Multiple Labels Capability (code 8) exchanged,
    an NLRI binds exactly one label and the S bit is ignored on reception (2.2);
    with it, the S bit ends the stack (2.3). A withdraw carries one Compatibility
    field (2.4). The decoder is read_label_stack in inet.py.

Wire Format (_packed) - Packed-Bytes-First Pattern:
===================================================
    This class stores the complete wire format in _packed:

    _packed stores: [addpath:4?][mask:1][labels:3n][prefix:var]
    - mask = combined mask (label_bits + prefix_bits)
    - labels = raw MPLS label bytes (3 bytes per label)
    - prefix = truncated IP prefix bytes

    pack_nlri() returns _packed directly (zero-copy).

    Properties extract data lazily:
    - labels: scans for BOS bit to find label end
    - cidr: extracts from after labels

Class Hierarchy:
===============
    INET (inet.py) - base for unicast/multicast
      └── Label (this class) - adds MPLS label stack
            └── IPVPN (ipvpn.py) - adds Route Distinguisher
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from exabgp.bgp.message.open.capability.negotiated import Negotiated
    from exabgp.bgp.message.update.nlri.settings import INETSettings
    from exabgp.protocol.ip import IP

from exabgp.bgp.message import Action
from exabgp.bgp.message.update.nlri.cidr import CIDR
from exabgp.bgp.message.update.nlri.inet import INET, PATH_INFO_SIZE
from exabgp.bgp.message.update.nlri.nlri import NLRI, next_hop_text
from exabgp.bgp.message.update.nlri.qualifier import Labels, PathInfo
from exabgp.protocol.family import AFI, SAFI, Family
from exabgp.util.types import Buffer

# MPLS label size in bytes
LABEL_SIZE_BYTES = 3
# RFC 8277 2.4 (and RFC 3107 3): the label field of a withdrawal, which a receiver ignores
COMPATIBILITY_FIELD = b'\x80\x00\x00'
# the length octet counts bits: a /128 behind a label field and a route distinguisher still fits
MAX_LABELLED_MASK = 0xFF
# Bottom of Stack bit mask (lowest bit of the 24-bit label)
LABEL_BOS_MASK = 0x01

# ====================================================== MPLS
# RFC 3107


class LabelBase(INET):
    """Label NLRI using packed-bytes-first pattern.

    Wire format stored in _packed: [addpath:4?][mask:1][labels:3n][prefix:var]
    - mask = combined mask (label_bits + prefix_bits)
    - labels = raw MPLS label bytes, last has BOS bit set
    - prefix = truncated IP prefix bytes

    Properties extract data lazily:
    - labels: scans for BOS bit to find label end (if _has_labels)
    - cidr: extracts from after labels using _label_end_offset

    Uses class-level SAFI (always nlri_mpls) - no instance storage needed.
    """

    # _label_size is the number of label bytes in _packed, -1 when it is not known
    # and the stack has to be found by scanning for the bottom of stack bit
    __slots__ = ('_has_labels', '_label_size')

    # Fixed SAFI for Label NLRI - AFI varies (ipv4/ipv6) and is set at instance level by INET
    @property
    def safi(self) -> SAFI:
        return SAFI.nlri_mpls

    def __init__(self, packed: Buffer, afi: AFI, *, has_addpath: bool = False, has_labels: bool = False) -> None:
        """Create a Label NLRI from packed wire format bytes.

        Args:
            packed: Wire format bytes [addpath:4?][mask:1][labels:3n][prefix:var]
            afi: Address Family Identifier
            has_addpath: If True, packed includes 4-byte path identifier at start
            has_labels: If True, packed includes label bytes after the mask

        SAFI is always nlri_mpls (class-level). Use factory methods for creation.
        """
        INET.__init__(self, packed, afi, self.safi, has_addpath=has_addpath)
        self._has_labels = has_labels
        self._label_size = -1
        # Note: inherited rd=None from INET is fine (IPVPN overrides)

    @property
    def _label_end_offset(self) -> int:
        """Offset where labels end (i.e., where prefix bytes start).

        Uses _has_labels flag to determine if labels are present.
        If present, scans from mask+1 for BOS bit to find end of label stack.
        Returns offset relative to start of _packed.
        For NOLABEL case (no labels), returns mask offset + 1 (just after mask).
        """
        base = self._mask_offset  # 0 or 4 depending on AddPath

        # If no labels flag is set, return immediately after mask
        if not self._has_labels:
            return base + 1

        # The decoder knows how many bytes it read, and a label stack does not always
        # end with the bottom of stack bit: RFC 3107 withdraws use 0x800000, which
        # does not set it, and scanning would then swallow the rd and the prefix
        if self._label_size >= 0:
            assert self._label_size % LABEL_SIZE_BYTES == 0, 'a label stack is a whole number of labels'
            assert base + 1 + self._label_size <= len(self._packed), 'the label stack has to fit in the wire bytes'
            return base + 1 + self._label_size

        # There is no scanning fallback, because scanning cannot be made correct.  A label
        # stack does not always end with the bottom of stack bit: RFC 3107 uses 0x800000 to
        # withdraw, and that value does not set BOS, so a scanner runs past the stack and
        # eats the route distinguisher and the prefix behind it.  Measured on the loop this
        # replaces, with one withdraw label and a 10.0.0.0/24 prefix:
        #
        #     labels  label [ 524288 (8388608) 40960 (655360) ]   two, from one
        #     cidr    0.0.0.0/0                                   the prefix, gone
        #
        # So it answered plausibly and wrongly, and the comment above it described the bug
        # rather than preventing it.  Every factory records the size; nothing in src builds
        # one of these without going through a factory, and the suite reached this branch
        # zero times in 6479 calls.  A construction which forgets is a bug in us, and the
        # answer to it is to say so rather than to publish a default route.
        raise ValueError(
            f'{type(self).__name__} was built without recording its label size, '
            'so the end of the label stack cannot be found: use a factory method'
        )

    def _within_labels_limit(self, limit: int) -> Buffer:
        """The wire bytes with no more than `limit` labels, the top of the stack kept.

        RFC 8277 2 and 3.2.3: without the Multiple Labels Capability both ways a prefix is
        bound to one label, and never to more than the peer said it takes. The last label
        kept becomes the bottom of the stack, and the length loses the bits dropped.
        """
        assert limit >= 1, 'a labelled route keeps at least one label'
        if not self._has_labels or self._label_size <= limit * LABEL_SIZE_BYTES:
            return self._packed
        mask_at = self._mask_offset
        start = mask_at + 1
        kept = bytearray(self._packed[start : start + limit * LABEL_SIZE_BYTES])
        kept[-1] |= LABEL_BOS_MASK
        dropped_bits = (self._label_size - limit * LABEL_SIZE_BYTES) * 8
        mask = self._packed[mask_at] - dropped_bits
        assert mask >= 0, 'the length counted the labels it is now losing'
        return (
            bytes(self._packed[:mask_at])
            + bytes([mask])
            + bytes(kept)
            + bytes(self._packed[start + self._label_size :])
        )

    def label_count(self) -> int:
        if not self._has_labels:
            return 0
        return (self._label_end_offset - self._mask_offset - 1) // LABEL_SIZE_BYTES

    @property
    def labels(self) -> Labels:
        """Get Labels from wire bytes by scanning for BOS bit."""
        # Fast path: no labels
        if not self._has_labels:
            return Labels.NOLABEL

        base = self._mask_offset
        label_start = base + 1
        label_end = self._label_end_offset
        label_bytes = self._packed[label_start:label_end]

        if not label_bytes:
            return Labels.NOLABEL
        assert len(label_bytes) % LABEL_SIZE_BYTES == 0, 'a label stack is a whole number of labels'
        return Labels(label_bytes)

    @property
    def cidr(self) -> CIDR:
        """Extract CIDR from after labels in wire format.

        Wire format: [addpath?][mask][labels][prefix]
        CIDR needs [cidr_mask][prefix] where cidr_mask = mask - label_bits
        """
        base = self._mask_offset
        combined_mask = self._packed[base]
        label_end = self._label_end_offset

        # Calculate prefix-only mask (subtract label bits)
        label_bytes_count = label_end - (base + 1)
        label_bits = label_bytes_count * 8
        prefix_mask = combined_mask - label_bits

        # Extract prefix bytes from after labels
        prefix_bytes = self._packed[label_end:]

        # Build CIDR from mask + prefix
        cidr_packed = bytes([prefix_mask]) + prefix_bytes
        if self.afi == AFI.ipv4:
            return CIDR.from_ipv4(cidr_packed)
        return CIDR.from_ipv6(cidr_packed)

    @classmethod
    def from_cidr(
        cls,
        cidr: CIDR,
        afi: AFI,
        safi: SAFI = SAFI.nlri_mpls,  # Default to class SAFI; parameter kept for API compat
        path_info: PathInfo = PathInfo.DISABLED,
        labels: Labels | None = None,
    ) -> Self:
        """Factory method to create Label from a CIDR object.

        Args:
            cidr: CIDR prefix
            afi: Address Family Identifier
            safi: Ignored - Label always uses nlri_mpls (kept for API compatibility)
            path_info: AddPath path identifier
            labels: MPLS label stack (optional, defaults to NOLABEL)

        Returns:
            New Label instance with SAFI=nlri_mpls
        """
        # Build wire format: [addpath:4?][mask:1][labels:3n][prefix:var]
        labels_packed = labels.pack_labels() if labels is not None else b''
        has_labels = len(labels_packed) > 0
        combined_mask = len(labels_packed) * 8 + cidr.mask
        prefix_bytes = cidr.pack_ip()

        # Build packed data: [mask][labels][prefix]
        nlri_bytes = bytes([combined_mask]) + labels_packed + prefix_bytes

        has_addpath = path_info is not PathInfo.DISABLED
        if has_addpath:
            packed = bytes(path_info.pack_path()) + nlri_bytes
        else:
            packed = nlri_bytes

        # the safi parameter is ignored: Label always uses nlri_mpls
        instance = cls(packed, afi, has_addpath=has_addpath, has_labels=has_labels)
        instance._label_size = len(labels_packed)
        return instance

    @classmethod
    def from_settings(cls, settings: INETSettings) -> Self:
        """Create Label NLRI from validated settings.

        This factory method validates settings and creates an immutable Label
        instance with labels. Use this for deferred construction where all values
        are collected during parsing, then validated and used to create the NLRI.

        Args:
            settings: INETSettings with all required fields set (including labels)

        Returns:
            Immutable Label NLRI instance

        Raises:
            ValueError: If settings validation fails
        """
        error = settings.validate()
        if error:
            raise ValueError(error)

        # Assertions for type narrowing after validation
        assert settings.cidr is not None
        assert settings.afi is not None
        assert settings.safi is not None

        instance = cls.from_cidr(
            cidr=settings.cidr,
            afi=settings.afi,
            safi=settings.safi,
            path_info=settings.path_info,
            labels=settings.labels,
        )
        # Note: settings.nexthop is now passed to Route, not stored in NLRI
        return instance

    def feedback(self, action: Action) -> str:
        # Nexthop validation handled by Route.feedback()
        return ''

    def extensive(self) -> str:
        return self.prefix()

    def __str__(self) -> str:
        return self.extensive()

    def __repr__(self) -> str:
        return self.extensive()

    def __len__(self) -> int:
        # _packed includes everything: [addpath?][mask][labels][prefix]
        return len(self._packed)

    def __hash__(self) -> int:
        # The key __eq__ compares (NLRI.__eq__ is index()), which leaves the labels out:
        # hashing _packed put two equal routes with different labels in two buckets.
        return hash(self.index())

    def __copy__(self) -> Self:
        new = self._blank()
        # NLRI slots (includes Family slots: _afi, _safi)
        self._copy_nlri_slots(new)
        # INET slots
        new._has_addpath = self._has_addpath
        new._rd = self._rd
        # Label slots
        new._has_labels = self._has_labels
        new._label_size = self._label_size
        return new

    def __deepcopy__(self, memo: dict[Any, Any]) -> Self:
        from copy import deepcopy

        new = self._blank()
        memo[id(self)] = new
        # NLRI slots (includes Family slots: _afi, _safi)
        self._deepcopy_nlri_slots(new, memo)
        # INET slots
        new._has_addpath = self._has_addpath  # bool - immutable
        new._rd = deepcopy(self._rd, memo) if self._rd else None
        # Label slots
        new._has_labels = self._has_labels  # bool - immutable
        new._label_size = self._label_size  # int - immutable
        return new

    def prefix(self) -> str:
        return f'{INET.prefix(self)}{self.labels}'

    def v4_text(self, nexthop: IP | None = None) -> str:
        """As 5.x wrote it: the labels without their raw value, the next-hop before the rd."""
        return f'{INET.prefix(self)}{self.labels.text(raw=False)}{next_hop_text(nexthop)}{self.v4_qualifier()}'

    def v4_qualifier(self) -> str:
        """What 5.x wrote after the next-hop of the route: nothing, a route distinguisher for VPN."""
        return ''

    def v4_json(self, compact: bool = False, nexthop: IP | None = None) -> str:
        """As 5.x wrote it: each label without its raw value."""
        internal = [part for part in INET._internal(self) if part]
        if self.labels is not Labels.NOLABEL:
            internal.append(self.labels.json(raw=False))
        internal += [part for part in self.v4_json_qualifier() if part]
        prefix = f'"{self.cidr.prefix()}"'
        if compact and not internal:
            return prefix
        return '{{ {} }}'.format(', '.join([f'"nlri": {prefix}', *internal]))

    def v4_json_qualifier(self) -> list[str]:
        return []

    def _with_label_field(self, packed: Buffer) -> Buffer:
        """The NLRI with a label field: RFC 8277 2.4's Compatibility field when it has no label.

        A labelled NLRI always has one: a route given without a label (a withdrawal) was
        sent with none, the Length counted none, and a receiver read the first three octets
        of what followed as the label, withdrawing a route nobody announced.
        """
        offset = PATH_INFO_SIZE if self._has_addpath else 0
        # A length of 0 gets the field too: a /0 without one went out as Length 0, which
        # the section 2.2 encoding does not allow. On a withdrawal the decoder ends a one
        # field stack on 0x800000 (_ends_label_stack), so the route reads back as the
        # default route.
        if self._has_labels:
            return packed
        mask = packed[offset] + LABEL_SIZE_BYTES * 8
        if mask > MAX_LABELLED_MASK:
            # only a decoded NLRI can be this long, and it was read without a label field
            return packed
        return bytes(packed[:offset]) + bytes([mask]) + COMPATIBILITY_FIELD + bytes(packed[offset + 1 :])

    def _as_withdrawal(self) -> Buffer:
        """The wire bytes of RFC 8277 figure 4: one Compatibility field in place of the stack.

        "This encoding is used whether or not the Multiple Labels Capability has been sent
        or received on the session." Withdrawing with the stack the route was announced
        with sent two labels once the capability went both ways, and a receiver reading
        figure 4 took the second label for the start of the prefix.
        """
        if not self._has_labels:
            return self._with_label_field(self._packed)
        mask_at = self._mask_offset
        label_end = self._label_end_offset
        dropped_bits = (label_end - mask_at - 1 - LABEL_SIZE_BYTES) * 8
        mask = self._packed[mask_at] - dropped_bits
        assert 0 <= mask <= MAX_LABELLED_MASK, 'one field is never longer than the stack it replaces'
        withdrawal = (
            bytes(self._packed[:mask_at]) + bytes([mask]) + COMPATIBILITY_FIELD + bytes(self._packed[label_end:])
        )
        assert len(withdrawal) == len(self._packed) - dropped_bits // 8, 'only the stack changed'
        return withdrawal

    def pack_withdraw(self, negotiated: Negotiated) -> Buffer:
        """Pack the NLRI for MP_UNREACH_NLRI: RFC 8277 2.4, one Compatibility field of 0x800000."""
        return self._with_session_path_info(self._as_withdrawal(), negotiated)

    def pack_nlri(self, negotiated: Negotiated) -> Buffer:
        """Pack NLRI for wire transmission (zero-copy when possible).

        _packed format: [addpath:4?][mask:1][labels:3n][rd:8?][prefix:var]
        Wire format: [addpath:4?][mask:1][labels:3n][rd:8?][prefix:var]
        """
        packed = self._with_label_field(self._within_labels_limit(negotiated.labels_limit(self.afi, self.safi)))
        return self._with_session_path_info(packed, negotiated)

    def _with_session_path_info(self, packed: Buffer, negotiated: Negotiated) -> Buffer:
        """The packed NLRI with a path identifier exactly when the session sends ADD-PATH."""
        send_addpath = negotiated.addpath.send(self.afi, self.safi)
        if send_addpath:
            if self._has_addpath:
                return packed  # Zero-copy: return directly
            # Need to prepend NOPATH (4 zero bytes)
            return bytes(PathInfo.NOPATH.pack_path()) + packed
        else:
            if self._has_addpath:
                # Strip AddPath bytes (first 4 bytes)
                return packed[PATH_INFO_SIZE:]
            return packed  # Zero-copy: return directly

    def index(self) -> bytes:
        """Generate unique index for RIB lookup.

        Index uses prefix only (without labels) for uniqueness.
        """
        addpath: Buffer
        if self.path_info is PathInfo.NOPATH:
            addpath = b'no-pi'
        elif self.path_info is PathInfo.DISABLED:
            addpath = b'disabled'
        else:
            addpath = self.path_info.pack_path()
        mask = bytes([self.cidr.mask])
        return Family.index(self) + bytes(addpath) + mask + self.cidr.pack_ip()

    def prefix_index(self) -> bytes:
        mask = bytes([self.cidr.mask])
        return Family.index(self) + mask + self.cidr.pack_ip()

    def _internal(self, announced: bool = True) -> list[str]:
        r = INET._internal(self, announced)
        labels = self.labels
        if announced and labels is not Labels.NOLABEL:
            r.append(labels.json())
        return r

    # @classmethod
    # def _labels (cls, data, action):
    # 	mask = data[0]
    # 	data = data[1:]
    # 	labels = []
    # 	while data and mask >= 8:
    # 		label = int(unpack('!L',character(0) + data[:3])[0])
    # 		data = data[3:]
    # 		mask -= 24  	# 3 bytes
    # 		# The last 4 bits are the bottom of Stack
    # 		# The last bit is set for the last label
    # 		labels.append(label >> 4)
    # 		# This is a route withdrawal
    # 		if label == 0x800000 and action == Action.WITHDRAW:
    # 			break
    # 		# This is a next-hop
    # 		if label == 0x000000:
    # 			break
    # 		if label & 1:
    # 			break
    # 	return mask, Labels(labels), data
    #
    # @classmethod
    # def unpack_label (cls, afi, safi, data, action, addpath):
    # 	pathinfo, data = cls._pathinfo(data,addpath)
    # 	mask, labels, data = cls._labels(data,action)
    # 	nlri, data = cls.unpack_cidr(afi,safi,mask,data,action)
    # 	nlri.path_info = pathinfo
    # 	nlri.labels = labels
    # 	return nlri,data
    #
    # @classmethod
    # def unpack_nlri (cls, afi, safi, data, addpath):
    # 	return cls.unpack_label(afi,safi,data,addpath)


class Label(LabelBase):
    """The registered form of LabelBase, which holds the code.

    The split is not architectural: mutmut does not mutate the methods of a decorated class,
    and every decoder here carries a register decorator, so the code which parses what a
    peer sends was the one part of this tree mutation testing could not see. Keeping the
    body in an undecorated base and registering an empty subclass puts it back in reach.

    __slots__ is empty on purpose. Without it every instance would grow a __dict__,
    which is the memory the packed-bytes-first work went to some trouble to avoid.
    """

    __slots__ = ()


NLRI.register(AFI.ipv6, SAFI.nlri_mpls)(Label)
NLRI.register(AFI.ipv4, SAFI.nlri_mpls)(Label)
