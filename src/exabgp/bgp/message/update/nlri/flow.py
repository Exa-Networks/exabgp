"""FlowSpec NLRI implementation (RFC 5575, RFC 8955).

This module implements BGP FlowSpec for traffic filtering rules.
FlowSpec allows BGP to distribute traffic filter rules that can be
used for DDoS mitigation, traffic engineering, and access control.

Key classes:
    Flow: The main NLRI class for FlowSpec rules
    IPrefix4/IPrefix6: Source/destination prefix components
    IOperation subclasses: Port, protocol, DSCP, TCP flag filters

Wire format:
    FlowSpec NLRI consists of a length prefix followed by ordered
    filter components. Each component has a type ID and encoded value.

Component types (RFC 5575 Section 4):
    ID 1: Destination prefix
    ID 2: Source prefix
    ID 3: IP protocol (IPv4) / Next header (IPv6)
    ID 4: Port (any)
    ID 5: Destination port
    ID 6: Source port
    ID 7: ICMP type
    ID 8: ICMP code
    ID 9: TCP flags
    ID 10: Packet length
    ID 11: DSCP (IPv4) / Traffic class (IPv6)
    ID 12: Fragment flags
    ID 13: Flow label (IPv6 only)

Created by Thomas Mangin on 2010-01-14.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import copy
from struct import pack
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Self,
)
from typing import (
    Protocol as TypingProtocol,
)

from exabgp.util.intvalue import json_number
from exabgp.util.mypyc import trait
from exabgp.util.types import Buffer

if TYPE_CHECKING:
    from exabgp.bgp.message.open.capability.negotiated import Negotiated
    from exabgp.bgp.message.update.nlri.settings import FlowSettings

from exabgp.bgp.message.action import Action
from exabgp.bgp.message.notification import Notify
from exabgp.bgp.message.update.nlri.cidr import CIDR
from exabgp.bgp.message.update.nlri.nlri import NLRI
from exabgp.bgp.message.update.nlri.qualifier import PathInfo, RouteDistinguisher
from exabgp.protocol import Protocol
from exabgp.protocol.family import AFI, SAFI, Family
from exabgp.protocol.ip import IP
from exabgp.protocol.ip.fragment import Fragment
from exabgp.protocol.ip.icmp import ICMPCode, ICMPType
from exabgp.protocol.ip.port import Port
from exabgp.protocol.ip.tcp.flag import TCPFlag
from exabgp.protocol.resource import BaseValue, NumericValue

# =================================================================== Flow Components


class FlowRule(TypingProtocol):
    """Protocol defining the common interface for flow rules (IPrefix and IOperation subclasses).

    Both IPrefix4/IPrefix6 and IOperation subclasses implement these attributes,
    allowing them to be used interchangeably in Flow NLRI rules collections.
    """

    ID: ClassVar[int]
    NAME: ClassVar[str]
    operations: int
    afi: ClassVar[AFI]

    def pack(self) -> bytes: ...

    def short(self) -> str: ...


# Flow validation constants
MAX_PACKET_LENGTH: int = 0xFFFF  # Maximum packet length (16-bit value)
MAX_DSCP_VALUE: int = 0x3F  # Maximum DSCP value (6 bits, 0b00111111)
MAX_OCTET_VALUE: int = 0xFF  # protocol, next header, ICMP type and code: one octet of the IP header
# RFC 8955 4.2.2.9: two octets match TCP header octets 13 and 14 'with the data offset
# (leftmost 4 bits) always treated as 0', so a bitmask with any of those four bits set
# asks for something no packet can match
MAX_TCP_FLAGS: int = 0x0FFF
MAX_FLOW_LABEL: int = 0xFFFFF  # Maximum flow label value (20 bits)


class IComponent:
    """Base interface for FlowSpec filter components.

    All FlowSpec components (prefixes, ports, protocols, etc.) inherit from this.
    Components must define ID (component type) and implement pack()/make().

    Attributes:
        ID: Component type identifier (set by subclasses)
        NAME: Human-readable component name (set by subclasses)
        FLAG: Component flag (default False)
        operations: Operator byte for non-prefix components (default 0 for prefixes)
        decoder: Value decoder function (set by subclasses)
    """

    ID: ClassVar[int]  # Component type identifier, set by subclasses
    NAME: ClassVar[str] = ''  # Human-readable name, set by subclasses
    FLAG: ClassVar[bool] = False
    decoder: ClassVar[Callable[[bytes], BaseValue]]  # Value decoder, set by subclasses
    # how the component is read: 'prefix', 'numeric' or 'binary', set by IPrefix and the
    # string mixins (declared, not given a value: here it would shadow theirs)
    OPERATION: ClassVar[str]

    # Operator byte - 0 for prefix types, set by IOperation subclasses
    operations: int = 0

    def pack(self) -> Buffer:
        """Pack the component to wire format. Must be overridden by subclasses."""
        raise NotImplementedError(f'{self.__class__.__name__} must implement pack()')

    def pack_matched(self, received: int) -> bytes:
        """The component as a peer sent it, each bit a receiver ignores zeroed, and no resizing.

        `received` is the octet it started with on the wire: for an operation, its operator.
        """
        raise NotImplementedError(f'{self.__class__.__name__} must implement pack_matched()')

    @classmethod
    def make(cls, bgp: Buffer) -> tuple[IComponent, Buffer]:
        """Unpack component from wire format. Must be overridden by subclasses."""
        raise NotImplementedError(f'{cls.__name__} must implement make()')


class CommonOperator:
    """Base class for FlowSpec operator byte encoding (RFC 5575 Section 4).

    The operator byte format: [EOL][AND][LEN(2 bits)][OP(4 bits)]
    - EOL: End of list marker
    - AND: Logical AND with previous (vs OR)
    - LEN: Value length encoding (1, 2, 4, or 8 bytes)
    - OP: Operation-specific bits (numeric or binary)
    """

    # power (2,x) is the same as 1 << x which is what the RFC say the len is
    power: ClassVar[dict[int, int]] = {
        0: 1,
        1: 2,
        2: 4,
        3: 8,
    }
    rewop: ClassVar[dict[int, int]] = {
        1: 0,
        2: 1,
        4: 2,
        8: 3,
    }
    len_position: ClassVar[int] = 0x30

    EOL: ClassVar[int] = 0x80  # 0b10000000
    AND: ClassVar[int] = 0x40  # 0b01000000
    LEN: ClassVar[int] = 0x30  # 0b00110000
    NOP: ClassVar[int] = 0x00

    # The AND bit and the comparison bits, with the reserved bits left out. Each flavour of
    # operator reserves a different part of the low nibble, so the subclasses narrow this.
    OPERATOR: ClassVar[int] = 0xFF ^ (EOL | LEN)

    @staticmethod
    def eol(data: int) -> int:
        return data & CommonOperator.EOL

    @classmethod
    def operator(cls, data: int) -> int:
        return data & cls.OPERATOR

    @staticmethod
    def length(data: int) -> int:
        return 1 << ((data & CommonOperator.LEN) >> 4)


class NumericOperator(CommonOperator):
    """Numeric comparison operators for FlowSpec (RFC 5575 Section 4.2.2).

    Used for port, length, DSCP comparisons. Supports <, >, =, !=, <=, >=.
    """

    # reserved= 0x08  # 0b00001000
    LT: ClassVar[int] = 0x04  # 0b00000100
    GT: ClassVar[int] = 0x02  # 0b00000010
    EQ: ClassVar[int] = 0x01  # 0b00000001
    NEQ: ClassVar[int] = LT | GT
    TRUE: ClassVar[int] = LT | GT | EQ
    FALSE: ClassVar[int] = 0x00
    # RFC 8955 section 4.2.1.1 lays the octet out as | e | a | len | 0 | lt | gt | eq |, so
    # bit 0x08 is reserved and MUST be ignored on decoding. Keeping it left NumericString
    # unable to find 0x09 in its table, and a match on TCP reached the API as `protocol
    # 09tcp`.
    OPERATOR: ClassVar[int] = CommonOperator.AND | TRUE


class BinaryOperator(CommonOperator):
    """Binary/bitmask operators for FlowSpec (RFC 5575 Section 4.2.2).

    Used for TCP flags and fragment flags. Supports include, match, not.
    """

    # reserved= 0x0C  # 0b00001100
    INCLUDE: ClassVar[int] = 0x00  # 0b00000000
    NOT: ClassVar[int] = 0x02  # 0b00000010
    MATCH: ClassVar[int] = 0x01  # 0b00000001
    DIFF: ClassVar[int] = NOT | MATCH
    # RFC 8955 section 4.2.1.2 lays the octet out as | e | a | len | 0 | 0 | not | m |, so
    # the two bits 0x0C are reserved and MUST be ignored on decoding, one more than the
    # numeric operator reserves.
    OPERATOR: ClassVar[int] = CommonOperator.AND | DIFF


def _len_to_bit(value: int) -> int:
    return NumericOperator.rewop[value] << 4


def _bit_to_len(value: int) -> int:
    return NumericOperator.power[(value & CommonOperator.len_position) >> 4]


# RFC 8955 section 4.2.1.1: the two length bits encode one, two, four or eight bytes
_VALUE_WIDTHS: tuple[int, ...] = (1, 2, 4, 8)


def _number(string: bytes) -> NumericValue:
    value = 0
    for c in string:
        value = (value << 8) + c
    return NumericValue(value)


# Interface ..................


@trait
class FlowIPv4:
    """Marker class for FlowSpec components valid for IPv4."""

    afi: ClassVar[AFI] = AFI.ipv4


@trait
class FlowIPv6:
    """Marker class for FlowSpec components valid for IPv6."""

    afi: ClassVar[AFI] = AFI.ipv6


@trait
class IPrefix:
    OPERATION: ClassVar[str] = 'prefix'


# Prococol


class IPrefix4(IComponent, IPrefix, FlowIPv4):
    """IPv4 FlowSpec prefix using packed-bytes-first pattern.

    Wire format stored in _packed: [mask][truncated_ip...]
    CIDR unpacked on demand via property.
    """

    # Must be defined in subclasses (NAME and operations inherited from IComponent)
    CODE: ClassVar[int] = -1
    ID: ClassVar[int]

    def __init__(self, packed: Buffer) -> None:
        """Create from wire format bytes [mask][truncated_ip...].

        Args:
            packed: NLRI wire format bytes (mask byte + truncated IP)
        """
        self._packed = packed

    # Built through __init__, for the reason IOperation gives. The octets are not changed.
    def __copy__(self) -> Self:
        return type(self)(self._packed)

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        new = self.__copy__()
        memo[id(self)] = new
        return new

    @property
    def cidr(self) -> CIDR:
        """CIDR - unpacked from wire bytes on demand."""
        return CIDR.from_ipv4(self._packed)

    @classmethod
    def make_prefix4(cls, raw: bytes, netmask: int) -> Self:
        """Factory to create from full IP bytes and mask (for config parsing).

        Args:
            raw: Full IP address bytes (4 bytes for IPv4)
            netmask: Prefix length

        Returns:
            New instance of cls with packed wire format
        """
        packed = bytes([netmask]) + raw[: CIDR.size(netmask)]
        return cls(packed)

    def pack(self) -> Buffer:
        """Pack to wire format: [ID][mask][truncated_ip...]"""
        return bytes([self.ID]) + self._packed

    def pack_prefix(self) -> Buffer:
        """Alias for pack() - backwards compatibility."""
        return self.pack()

    def pack_matched(self, received: int) -> bytes:
        """pack() without the bits past the length, whose value RFC 4271 4.3 calls irrelevant."""
        mask = self._packed[0]
        return bytes([self.ID, mask]) + CIDR.clear_host_bits(self._packed[1:], mask)

    def short(self) -> str:
        return str(self.cidr)

    def __str__(self) -> str:
        return str(self.cidr)

    @classmethod
    def make(cls, bgp: Buffer) -> tuple[IComponent, Buffer]:
        """Unpack from wire format, storing raw bytes."""
        cidr = CIDR.from_ipv4(bgp)
        packed = bgp[: len(cidr)]  # mask byte + truncated IP bytes
        return cls(packed), bgp[len(cidr) :]


IPV6_ADDRESS_BITS: int = 128
IPV6_ADDRESS_BYTES: int = IPV6_ADDRESS_BITS // 8


def _pattern_size_bytes(length: int, offset: int) -> int:
    """How many octets the pattern of an IPv6 FlowSpec prefix takes.

    RFC 8956 section 3.1: "The encoded pattern contains enough octets for the bits used in
    matching (length minus offset bits)", not the ceil(length / 8) octets a plain prefix
    carries.  The two only agree when the offset is zero.
    """
    return (length - offset + 7) // 8


def _address_from_pattern(pattern: bytes, length: int, offset: int) -> bytes:
    """The sixteen octet address a pattern stands for: the pattern shifted right by offset.

    The padding is dropped rather than carried into the address.  RFC 8956 section 3.1
    says it "MUST be ignored on decoding", and two components describing the same match
    have to render alike and hash to the same RIB index.
    """
    bits = length - offset
    matched = int.from_bytes(pattern, 'big') >> (len(pattern) * 8 - bits) if bits > 0 else 0
    return (matched << (IPV6_ADDRESS_BITS - length)).to_bytes(IPV6_ADDRESS_BYTES, 'big')


def _pattern_from_address(address: bytes, length: int, offset: int) -> bytes:
    """The bits of an address between offset and length, left aligned and zero padded."""
    bits = length - offset
    if bits <= 0:
        return b''
    size = _pattern_size_bytes(length, offset)
    value = int.from_bytes(address.ljust(IPV6_ADDRESS_BYTES, b'\x00'), 'big')
    matched = (value >> (IPV6_ADDRESS_BITS - length)) & ((1 << bits) - 1)
    return (matched << (size * 8 - bits)).to_bytes(size, 'big')


class IPrefix6(IComponent, IPrefix, FlowIPv6):
    """IPv6 FlowSpec prefix using packed-bytes-first pattern.

    Wire format stored in _packed: [mask][truncated_ip...]
    Offset stored separately (IPv6 FlowSpec specific).
    CIDR unpacked on demand via property.
    """

    # Must be defined in subclasses (NAME and operations inherited from IComponent)
    CODE: ClassVar[int] = -1
    ID: ClassVar[int]

    def __init__(self, packed: Buffer, offset: int) -> None:
        """Create from wire format bytes [mask][truncated_ip...] and offset.

        Args:
            packed: NLRI wire format bytes (mask byte + truncated IP)
            offset: IPv6 FlowSpec offset value
        """
        self._packed = packed
        self._offset = offset

    # Built through __init__, for the reason IOperation gives. The octets are not changed.
    def __copy__(self) -> Self:
        return type(self)(self._packed, self._offset)

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        new = self.__copy__()
        memo[id(self)] = new
        return new

    @property
    def cidr(self) -> CIDR:
        """CIDR - unpacked from wire bytes on demand."""
        return CIDR.from_ipv6(self._packed)

    @property
    def offset(self) -> int:
        """IPv6 FlowSpec offset value."""
        return self._offset

    @classmethod
    def make_prefix6(cls, raw: bytes, netmask: int, offset: int) -> Self:
        """Factory to create from full IP bytes, mask and offset (for config parsing).

        Args:
            raw: Full IP address bytes (16 bytes for IPv6)
            netmask: Prefix length
            offset: IPv6 FlowSpec offset value

        Returns:
            New instance of cls with packed wire format
        """
        packed = bytes([netmask]) + raw[: CIDR.size(netmask)]
        return cls(packed, offset)

    def pack(self) -> bytes:
        """Pack to wire format: [ID][length][offset][pattern...]

        The pattern is the length-minus-offset bits of the address, left aligned, and not
        the whole prefix: a /64-104 goes out as the five octets RFC 8956 section 3.8.1
        writes rather than as thirteen no other implementation could read.
        """
        length = self.cidr.mask
        pattern = _pattern_from_address(bytes(self.cidr.pack_ip()), length, self._offset)
        return bytes([self.ID, length, self._offset]) + pattern

    def pack_prefix(self) -> bytes:
        """Alias for pack() - backwards compatibility."""
        return self.pack()

    def pack_matched(self, received: int) -> bytes:
        """pack(), which writes the matched bits and zeroes the padding (RFC 8956 3.1)."""
        return self.pack()

    def short(self) -> str:
        return f'{self.cidr}/{self._offset}'

    def __str__(self) -> str:
        return f'{self.cidr}/{self._offset}'

    @classmethod
    def make(cls, bgp: Buffer) -> tuple[IComponent, Buffer]:
        """Unpack from wire format [length][offset][pattern...], storing [length][ip...].

        Sizing the pattern from the length alone, as a plain prefix is sized, read
        ceil(length / 8) octets where RFC 8956 section 3.1 writes
        ceil((length - offset) / 8).  The RFC's own first example then ran off the end of
        its NLRI and came back as NLRI.INVALID: no IPv6 flow specification carrying an
        offset could be read at all, and none exabgp sent could be read by anybody else.
        """
        if len(bgp) < 2:
            raise Notify(3, 10, 'not enough data to extract the length and offset of a flow ipv6 prefix')
        length, offset = bgp[0], bgp[1]
        # RFC 8956 section 3.1: "If length = 0 and offset = 0, this component matches every
        # address; otherwise, length MUST be in the range offset < length < 129 or the
        # component is malformed."  The offset half was never compared to anything, so a
        # match on bits 64 through 32, which do not exist, was accepted from any peer.
        if (length, offset) != (0, 0) and not offset < length <= IPV6_ADDRESS_BITS:
            raise Notify(
                3,
                10,
                f'flow ipv6 prefix of length {length:d} and offset {offset:d} is outside the range RFC 8956 allows',
            )
        size = _pattern_size_bytes(length, offset)
        pattern = bytes(bgp[2 : 2 + size])
        if len(pattern) != size:
            raise Notify(
                3,
                10,
                f'flow ipv6 prefix needs {size:d} octets of pattern but only {len(pattern):d} are left',
            )
        address = _address_from_pattern(pattern, length, offset)
        return cls(bytes([length]) + address[: CIDR.size(length)], offset), bgp[2 + size :]


class IOperation(IComponent):
    """Base class for FlowSpec operation components (ports, protocols, etc.).

    Operation components consist of operator byte(s) and value(s).
    Subclasses define how values are encoded (1, 2, or 4 bytes).

    Attributes:
        operations: Operator bits (AND, comparison operators, EOL)
        value: The numeric value being compared
    """

    operations: int
    value: BaseValue

    # the value sizes this component can hold, in bytes: the operator byte can announce
    # 1, 2, 4 or 8, but each component only encodes some of them (RFC 8955 section 4)
    VALUE_SIZES: ClassVar[tuple[int, ...]] = (1, 2, 4, 8)
    first: bool | None

    def __init__(self, operations: int, value: BaseValue) -> None:
        self.operations = operations
        self.value = value
        self.first = None  # handled by pack/str

    # Built through __init__: copy's generic path calls the class with no argument, which a
    # compiled class refuses (plan/wip-mypyc.md). The value is not changed once built.
    def __copy__(self) -> Self:
        new = type(self)(self.operations, self.value)
        new.first = self.first
        return new

    def __deepcopy__(self, memo: dict[int, object]) -> Self:
        new = self.__copy__()
        memo[id(self)] = new
        return new

    def pack(self) -> Buffer:
        """Pack to wire format: [operator][value...]"""
        length, value = self.encode(self.value)
        op = self.operations | _len_to_bit(length)
        return bytes([op]) + value

    def pack_matched(self, received: int) -> bytes:
        """The operator and the value, without the bits the operator and a bitmask reserve.

        The width is the sender's and is kept: RFC 8955 5.1 orders two flows by the octets of
        their components, so 80 in one octet and 80 in two are two NLRI.
        """
        operator = self.operations | received & (CommonOperator.EOL | CommonOperator.LEN)
        return bytes([operator]) + int(self.value).to_bytes(CommonOperator.length(received), 'big')

    def pack_operation(self) -> Buffer:
        """Alias for pack() - backwards compatibility."""
        return self.pack()

    def encode(self, value: BaseValue) -> tuple[int, Buffer]:
        raise NotImplementedError('this method must be implemented by subclasses')

    @classmethod
    def value_limit(cls) -> int:
        """One more than the largest value `encode` can write, the widest of VALUE_SIZES."""
        return 1 << (8 * max(cls.VALUE_SIZES))

    # def decode (self, value):
    # 	raise NotImplementedError('this method must be implemented by subclasses')


# class IOperationIPv4 (IOperation):
# 	def encode (self, value):
#       return 4, socket.pton(socket.AF_INET,value)


class IOperationByte(IOperation):
    VALUE_SIZES: ClassVar[tuple[int, ...]] = (1,)

    def encode(self, value: BaseValue) -> tuple[int, bytes]:
        return 1, bytes([int(value)])

    # def decode (self, bgp):
    # 	return bgp[0],bgp[1:]


class IOperationByteShort(IOperation):
    VALUE_SIZES: ClassVar[tuple[int, ...]] = (1, 2)

    def encode(self, value: BaseValue) -> tuple[int, bytes]:
        if value < (1 << 8):
            return 1, bytes([int(value)])
        return 2, pack('!H', int(value))


class IOperationByteShortLong(IOperation):
    VALUE_SIZES: ClassVar[tuple[int, ...]] = (1, 2, 4)

    def encode(self, value: BaseValue) -> tuple[int, bytes]:
        if value < (1 << 8):
            return 1, bytes([int(value)])
        if value < (1 << 16):
            return 2, pack('!H', int(value))
        return 4, pack('!L', int(value))


class IOperationLong(IOperation):
    """Always four octets on the way out, any width the operator allows on the way in."""

    VALUE_SIZES: ClassVar[tuple[int, ...]] = (1, 2, 4)

    def encode(self, value: BaseValue) -> tuple[int, bytes]:
        return 4, pack('!L', int(value))


# String representation for Numeric and Binary Tests


@trait
class NumericString:
    """Mixin providing string representation for numeric operations."""

    OPERATION: ClassVar[str] = 'numeric'
    # Set by subclasses - always present when short() is called
    operations: int
    value: BaseValue

    _string: ClassVar[dict[int, str]] = {
        NumericOperator.TRUE: 'true',
        NumericOperator.LT: '<',
        NumericOperator.GT: '>',
        NumericOperator.EQ: '=',
        NumericOperator.LT | NumericOperator.EQ: '<=',
        NumericOperator.GT | NumericOperator.EQ: '>=',
        NumericOperator.NEQ: '!=',
        NumericOperator.FALSE: 'false',
        NumericOperator.AND | NumericOperator.TRUE: '&true',
        NumericOperator.AND | NumericOperator.LT: '&<',
        NumericOperator.AND | NumericOperator.GT: '&>',
        NumericOperator.AND | NumericOperator.EQ: '&=',
        NumericOperator.AND | NumericOperator.LT | NumericOperator.EQ: '&<=',
        NumericOperator.AND | NumericOperator.GT | NumericOperator.EQ: '&>=',
        NumericOperator.AND | NumericOperator.NEQ: '&!=',
        NumericOperator.AND | NumericOperator.FALSE: '&false',
    }

    def short(self) -> str:
        op = self.operations & (CommonOperator.EOL ^ 0xFF)
        if op in [NumericOperator.TRUE, NumericOperator.FALSE]:
            return self._string[op]
        value = self.value.short()
        return '{}{}'.format(self._string.get(op, f'{op:02X}'), value)

    def __str__(self) -> str:
        return self.short()


@trait
class BinaryString:
    """Mixin providing string representation for binary/bitmask operations."""

    OPERATION: ClassVar[str] = 'binary'
    # Set by subclasses - always present when short() is called
    operations: int
    value: BaseValue

    _string: ClassVar[dict[int, str]] = {
        BinaryOperator.INCLUDE: '',
        BinaryOperator.NOT: '!',
        BinaryOperator.MATCH: '=',
        BinaryOperator.NOT | BinaryOperator.MATCH: '!=',
        BinaryOperator.AND | BinaryOperator.INCLUDE: '&',
        BinaryOperator.AND | BinaryOperator.NOT: '&!',
        BinaryOperator.AND | BinaryOperator.MATCH: '&=',
        BinaryOperator.AND | BinaryOperator.NOT | BinaryOperator.MATCH: '&!=',
    }

    def short(self) -> str:
        op = self.operations & (CommonOperator.EOL ^ 0xFF)
        return '{}{}'.format(self._string.get(op, f'{op:02X}'), self.value)

    def __str__(self) -> str:
        return self.short()


# Components ..............................


def converter(function: Callable[[str], int | BaseValue], klass: type[BaseValue]) -> Callable[[str], BaseValue]:
    def _integer(value: str) -> BaseValue:
        return klass(int(function(value)))

    return _integer


def bounded(
    function: Callable[[str], int | BaseValue], klass: type[BaseValue], maximum: int
) -> Callable[[str], BaseValue]:
    """converter, refusing a value the component's field cannot hold.

    Without it a protocol of 300 parsed, and the route then failed when it was packed, out
    of reach of the line which caused it.
    """

    def _integer(value: str) -> BaseValue:
        number = int(function(value))
        if not 0 <= number <= maximum:
            raise ValueError(f'{value} is out of range for this component, it is 0 to {maximum}')
        return klass(number)

    return _integer


def decoder(
    function: Callable[[bytes], int | BaseValue], klass: type[BaseValue] = NumericValue
) -> Callable[[bytes], BaseValue]:
    def _inner(value: bytes) -> BaseValue:
        # klass is always a BaseValue subclass, return type is guaranteed
        result: BaseValue = klass(int(function(value)))
        return result

    return _inner


def packet_length(data: str) -> int:
    _str_bad_length = 'cloudflare already found that invalid max-packet length for for you ..'
    number = int(data)
    if number > MAX_PACKET_LENGTH:
        raise ValueError(_str_bad_length)
    return number


def port_value(data: str) -> int:
    _str_bad_port = 'you tried to set an invalid port number ..'
    try:
        number = Port.from_string(data)
    except ValueError:
        raise ValueError(_str_bad_port) from None
    return number.value


def _dscp(string: bytes) -> NumericValue:
    # RFC 8955 4.2.2.11: the DSCP is the six low bits, and the other bits of the octet,
    # the ECN field of the IP header, are ignored on receipt
    return NumericValue(int(_number(string)) & MAX_DSCP_VALUE)


def dscp_value(data: str) -> int:
    _str_bad_dscp = 'you tried to filter a flow using an invalid dscp for a component ..'
    number = int(data)
    if number < 0 or number > MAX_DSCP_VALUE:  # 0b00111111
        raise ValueError(_str_bad_dscp)
    return number


def class_value(data: str) -> int:
    # RFC 8956 3: type 11 applies to IPv6 as RFC 8955 defines it, the six bit DSCP
    _str_bad_class = 'you tried to filter a flow using an invalid traffic class for a component ..'
    number = int(data)
    if number < 0 or number > MAX_DSCP_VALUE:
        raise ValueError(_str_bad_class)
    return number


def label_value(data: str) -> int:
    _str_bad_label = 'you tried to filter a flow using an invalid traffic label for a component ..'
    number = int(data)
    if number < 0 or number > MAX_FLOW_LABEL:  # 20 bits 5 bytes
        raise ValueError(_str_bad_label)
    return number


# Protocol Shared


@trait
class FlowDestination:
    ID: ClassVar[int] = 0x01
    NAME: ClassVar[str] = 'destination'


@trait
class FlowSource:
    ID: ClassVar[int] = 0x02
    NAME: ClassVar[str] = 'source'


# Prefix
class Flow4Destination(IPrefix4, FlowDestination):
    NAME: ClassVar[str] = 'destination-ipv4'


# Prefix
class Flow4Source(IPrefix4, FlowSource):
    NAME: ClassVar[str] = 'source-ipv4'


# Prefix
class Flow6Destination(IPrefix6, FlowDestination):
    NAME: ClassVar[str] = 'destination-ipv6'


# Prefix
class Flow6Source(IPrefix6, FlowSource):
    NAME: ClassVar[str] = 'source-ipv6'


class FlowIPProtocol(IOperationByte, NumericString, FlowIPv4):
    """IPv4 IP protocol filter (e.g., TCP=6, UDP=17, ICMP=1)."""

    ID: ClassVar[int] = 0x03
    NAME: ClassVar[str] = 'protocol'
    converter: ClassVar[Callable[[str], BaseValue]] = bounded(Protocol.from_string, Protocol, MAX_OCTET_VALUE)
    # _number, not ord: RFC 8955 lets the operator announce any of the four widths, and
    # ord() reads exactly one byte. The width is checked against the RFC, not against
    # what this component encodes, so the decoder has to read whatever arrives.
    decoder: ClassVar[Callable[[bytes], BaseValue]] = decoder(_number, Protocol)


class FlowNextHeader(IOperationByte, NumericString, FlowIPv6):
    """IPv6 next header filter (equivalent to IPv4 protocol)."""

    ID: ClassVar[int] = 0x03
    NAME: ClassVar[str] = 'next-header'
    converter: ClassVar[Callable[[str], BaseValue]] = bounded(Protocol.from_string, Protocol, MAX_OCTET_VALUE)
    # _number, not ord: RFC 8955 lets the operator announce any of the four widths, and
    # ord() reads exactly one byte. The width is checked against the RFC, not against
    # what this component encodes, so the decoder has to read whatever arrives.
    decoder: ClassVar[Callable[[bytes], BaseValue]] = decoder(_number, Protocol)


class FlowAnyPort(IOperationByteShort, NumericString, FlowIPv4, FlowIPv6):
    """Filter on source OR destination port (matches either)."""

    ID: ClassVar[int] = 0x04
    NAME: ClassVar[str] = 'port'
    converter: ClassVar[Callable[[str], BaseValue]] = converter(port_value, NumericValue)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _number


class FlowDestinationPort(IOperationByteShort, NumericString, FlowIPv4, FlowIPv6):
    ID: ClassVar[int] = 0x05
    NAME: ClassVar[str] = 'destination-port'
    converter: ClassVar[Callable[[str], BaseValue]] = converter(port_value, NumericValue)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _number


class FlowSourcePort(IOperationByteShort, NumericString, FlowIPv4, FlowIPv6):
    ID: ClassVar[int] = 0x06
    NAME: ClassVar[str] = 'source-port'
    converter: ClassVar[Callable[[str], BaseValue]] = converter(port_value, NumericValue)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _number


class FlowICMPType(IOperationByte, NumericString, FlowIPv4, FlowIPv6):
    ID: ClassVar[int] = 0x07
    NAME: ClassVar[str] = 'icmp-type'
    converter: ClassVar[Callable[[str], BaseValue]] = bounded(ICMPType.from_string, ICMPType, MAX_OCTET_VALUE)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = decoder(_number, ICMPType)


class FlowICMPCode(IOperationByte, NumericString, FlowIPv4, FlowIPv6):
    ID: ClassVar[int] = 0x08
    NAME: ClassVar[str] = 'icmp-code'
    converter: ClassVar[Callable[[str], BaseValue]] = bounded(ICMPCode.from_string, ICMPCode, MAX_OCTET_VALUE)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = decoder(_number, ICMPCode)


class FlowTCPFlag(IOperationByteShort, BinaryString, FlowIPv4, FlowIPv6):
    """TCP flags bitmask filter (SYN, ACK, FIN, RST, etc.)."""

    ID: ClassVar[int] = 0x09
    NAME: ClassVar[str] = 'tcp-flags'
    FLAG: ClassVar[bool] = True
    converter: ClassVar[Callable[[str], BaseValue]] = bounded(TCPFlag.named, TCPFlag, MAX_TCP_FLAGS)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = decoder(_number, TCPFlag)


class FlowPacketLength(IOperationByteShort, NumericString, FlowIPv4, FlowIPv6):
    ID: ClassVar[int] = 0x0A
    NAME: ClassVar[str] = 'packet-length'
    converter: ClassVar[Callable[[str], BaseValue]] = converter(packet_length, NumericValue)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _number


# RFC2474
class FlowDSCP(IOperationByte, NumericString, FlowIPv4):
    ID: ClassVar[int] = 0x0B
    NAME: ClassVar[str] = 'dscp'
    converter: ClassVar[Callable[[str], BaseValue]] = converter(dscp_value, NumericValue)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _dscp


# RFC2460
class FlowTrafficClass(IOperationByte, NumericString, FlowIPv6):
    ID: ClassVar[int] = 0x0B
    NAME: ClassVar[str] = 'traffic-class'
    converter: ClassVar[Callable[[str], BaseValue]] = converter(class_value, NumericValue)
    # RFC 8956 3 applies type 11 to IPv6 as RFC 8955 defines it: six bits of DSCP
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _dscp


# RFC 8955 section 4.2.2.12 lays the fragment bitmask out as | 0 0 0 0 | LF FF IsF DF |,
# RFC 8956 section 3.6 as | 0 0 0 0 | LF FF IsF 0 |: IPv6 has no Don't Fragment header
# field, so the bit RFC 8955 gives to DF is a reserved zero for AFI 2.  Both documents say
# of their reserved bits "MUST be set to 0 on NLRI encoding and MUST be ignored during
# decoding", so what a family does not define is dropped as the value is read.  Kept, a
# bitmask of 0xF5 was rendered "dont-fragment+first-fragment+unknown fragment type 245",
# and an IPv6 bitmask of 0x01 was published as a match on a field IPv6 does not have.
FRAGMENT_BITS_IPV4: int = Fragment.DONT | Fragment.IS | Fragment.FIRST | Fragment.LAST
FRAGMENT_BITS_IPV6: int = Fragment.IS | Fragment.FIRST | Fragment.LAST
FRAGMENT_OCTET_MAX: int = 0xFF


def _fragment(defined_bits: int) -> Callable[[bytes], BaseValue]:
    """Build the fragment value decoder of one family, dropping the bits it reserves."""

    def _masked(value: bytes) -> BaseValue:
        return Fragment(_number(value).value & defined_bits)

    return _masked


def _fragment_named(defined_bits: int) -> Callable[[str], BaseValue]:
    """Build the fragment value reader of one family, refusing the bits it reserves.

    RFC 8955 4.2.2.12 and RFC 8956 3.6: the bitmask is one octet, and its reserved bits
    "MUST be set to 0 on NLRI encoding".  A number is read as bits, so `fragment 255` was
    sent as 0C 80 FF and `fragment 256` as 0C 90 0100, two octets.
    """

    def _named(word: str) -> BaseValue:
        value = int(Fragment.named(word))
        if value & ~defined_bits:
            raise ValueError(
                f'fragment {word} sets a reserved bit, the fragment bits are 0x{defined_bits:02x} '
                f'({" ".join(Fragment.names[bit] for bit in sorted(Fragment.names) if bit & defined_bits)})'
            )
        assert value <= FRAGMENT_OCTET_MAX, 'the defined bits fit in the one octet of the bitmask'
        return Fragment(value)

    return _named


class FlowFragment(IOperationByteShort, BinaryString, FlowIPv4):
    """IPv4 fragmentation flags filter (DF, IsFragment, First, Last)."""

    ID: ClassVar[int] = 0x0C
    NAME: ClassVar[str] = 'fragment'
    FLAG: ClassVar[bool] = True
    converter: ClassVar[Callable[[str], BaseValue]] = _fragment_named(FRAGMENT_BITS_IPV4)
    # IOperationByteShort, so the operator byte may announce a two byte value: decode with
    # _number rather than ord, which takes a single byte and raised TypeError on the rest
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _fragment(FRAGMENT_BITS_IPV4)


class FlowFragmentIPv6(IOperationByteShort, BinaryString, FlowIPv6):
    """IPv6 fragmentation flags filter (IsFragment, First, Last).

    Type 12 for AFI 2, split from `FlowFragment` the way type 11 is already split between
    `FlowDSCP` and `FlowTrafficClass`: the component is the same on the wire but the set of
    bits the family defines is not, and the decoder is the only place that difference can
    be applied.
    """

    ID: ClassVar[int] = 0x0C
    NAME: ClassVar[str] = 'fragment'
    FLAG: ClassVar[bool] = True
    converter: ClassVar[Callable[[str], BaseValue]] = _fragment_named(FRAGMENT_BITS_IPV6)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _fragment(FRAGMENT_BITS_IPV6)


# draft-raszuk-idr-flow-spec-v6-01
# RFC 8956 3.7: the 20 bit flow label is encoded in four octets, whatever its value
class FlowFlowLabel(IOperationLong, NumericString, FlowIPv6):
    ID: ClassVar[int] = 0x0D
    NAME: ClassVar[str] = 'flow-label'
    converter: ClassVar[Callable[[str], BaseValue]] = converter(label_value, NumericValue)
    decoder: ClassVar[Callable[[bytes], BaseValue]] = _number


_BOTH_FAMILIES: frozenset[AFI] = frozenset((AFI.ipv4, AFI.ipv6))


def component_families(rule: Any) -> frozenset[AFI]:  # Any is FlowRule
    """The address families whose flow routes a component means the same thing in.

    Type 3 is the IP protocol in IPv4 and the upper-layer protocol in IPv6, the same value, so
    `protocol` and `next-header` belong to both. A fragment component encodes the same bits in
    both families unless it asks for dont-fragment, a bit only IPv4 defines (RFC 8956 3.6). Every
    other component has the family its class is marked with.
    """
    if isinstance(rule, (FlowIPProtocol, FlowNextHeader)):
        return _BOTH_FAMILIES
    if isinstance(rule, FlowFragment) and not int(rule.value) & Fragment.DONT:
        return _BOTH_FAMILIES
    families = frozenset(
        afi for afi, marker in ((AFI.ipv4, FlowIPv4), (AFI.ipv6, FlowIPv6)) if isinstance(rule, marker)
    )
    assert families, 'every flow component is marked with the families it is valid for'
    return families


def family_conflict(rules: dict[int, list[Any]], rule: Any, afi: AFI | None = None) -> str:
    """Why `rule` cannot join `rules`, or '' when it can.

    RFC 8955 and RFC 8956 give IPv4 and IPv6 flow routes an AFI each, so every component of one
    rule must mean the same thing in one family: two components with no family in common cannot
    share a rule. `afi`, when given, is the family the route was announced in. The components
    of a rule are bounded by the configuration line which wrote them.
    """
    families = component_families(rule)
    if afi is not None and afi not in families:
        return f'{rule.NAME} {rule} cannot be used in an {afi} flow route, a flow route matches one address family'
    for existing in (component for components in rules.values() for component in components):
        if not families & component_families(existing):
            return (
                f'{rule.NAME} {rule} cannot be combined with {existing.NAME} {existing}, '
                'a flow route matches one address family'
            )
    return ''


def rule_conflict(rules: dict[int, list[Any]], rule: Any, afi: AFI | None = None) -> str:
    """Why `rule` cannot join `rules`, or '' when it can: its family, or a second prefix.

    RFC 8955 section 4.2: "A given component type MAY (exactly once) be present".  Every
    other component type is one component whatever its operations, so only a prefix, which
    `_pack_from_rules` writes one component per rule, can be repeated by adding a rule.
    """
    conflict = family_conflict(rules, rule, afi)
    if conflict:
        return conflict
    if rule.ID in (FlowDestination.ID, FlowSource.ID) and rules.get(rule.ID):
        (existing,) = rules[rule.ID]
        return (
            f'{rule.NAME} {rule} cannot be added to {existing.NAME} {existing}, '
            'a flow route matches one destination and one source prefix at most, the type is present once'
        )
    return ''


# ..........................................................

# Flow NLRI encoding constants
FLOW_LENGTH_EXTENDED_MASK: int = 0xF0  # Mask for extended length (upper 4 bits)
FLOW_LENGTH_EXTENDED_VALUE: int = 0xF0  # Value indicating extended length (240)
FLOW_LENGTH_LOWER_MASK: int = 0x0F  # Mask for lower 4 bits in extended length
# RFC 8955 4.1: an extended length is "encoded using 3 hex digits (0xfnnn)", so the low
# nibble of the first octet holds bits 8 to 11 of the length and the second octet holds
# bits 0 to 7.  This was 16, which read 0xf12c as 65580 rather than 300, so every Flow
# NLRI of 256 octets or more was refused with Notify(3, 10) - and that raise happens
# before the try/except in unpack_nlri, so a legal UPDATE from a conforming peer closed
# the session rather than invalidating one NLRI.  pack_nlri has always written the
# correct 12 bit form, so exabgp could not read back what it had just written.
# Lengths 240 to 255 worked, because the nibble is zero there, which is why this lasted.
FLOW_LENGTH_EXTENDED_SHIFT: int = 8  # Shift for extended length calculation
FLOW_LENGTH_COMPACT_MAX: int = 0xF0  # Maximum length for compact encoding (240)
FLOW_LENGTH_EXTENDED_MAX: int = 0x0FFF  # Maximum length for extended encoding (4095)

decode: dict[AFI, dict[int, str]] = {AFI.ipv4: {}, AFI.ipv6: {}}
factory: dict[AFI, dict[int, type[IComponent]]] = {AFI.ipv4: {}, AFI.ipv6: {}}

# Named rather than found with dir() and globals(): a compiled module (plan/wip-mypyc.md)
# has neither, and the walk registered nothing, so every component was refused.
COMPONENTS: tuple[type[IComponent], ...] = (
    Flow4Destination,
    Flow4Source,
    Flow6Destination,
    Flow6Source,
    FlowAnyPort,
    FlowDSCP,
    FlowDestinationPort,
    FlowFlowLabel,
    FlowFragment,
    FlowFragmentIPv6,
    FlowICMPCode,
    FlowICMPType,
    FlowIPProtocol,
    FlowNextHeader,
    FlowPacketLength,
    FlowSourcePort,
    FlowTCPFlag,
    FlowTrafficClass,
)

for kls in COMPONENTS:
    _ID = kls.ID
    assert _ID, f'{kls.__name__} is a component without a type code'

    _afis = []
    if issubclass(kls, FlowIPv4):
        _afis.append(AFI.ipv4)
    if issubclass(kls, FlowIPv6):
        _afis.append(AFI.ipv6)

    for _afi in _afis:
        factory[_afi][_ID] = kls
        name = kls.NAME

        assert kls.OPERATION in ('prefix', 'numeric', 'binary'), f'{kls.__name__} does not say how it is read'
        decode[_afi][_ID] = kls.OPERATION


# ..........................................................


class Flow(NLRI):
    """FlowSpec NLRI for traffic filtering rules (RFC 5575) using packed-bytes-first pattern.

    Wire format stored in _packed (excluding length prefix).
    Rules parsed lazily on access via rules property.
    When rules are modified via add(), _packed is marked stale and recomputed on next pack.

    Two modes:
    - Packed mode: created from wire bytes, rules parsed lazily
    - Builder mode: created empty for config, rules added via add()
    """

    __slots__ = ('_packed_stale', '_rd_override', '_received_key', '_rules_cache')

    nexthop: Any

    def __init__(self, packed: Buffer, afi: AFI, safi: SAFI) -> None:
        """Create a Flow NLRI from wire format bytes.

        Args:
            packed: Wire format bytes (excluding length prefix) - RD + rules for flow_vpn, just rules for flow_ip
            afi: Address Family Identifier (ipv4 or ipv6)
            safi: Subsequent Address Family Identifier (flow_ip or flow_vpn)
        """
        NLRI.__init__(self, afi, safi)
        self._packed = packed
        self._rules_cache: dict[int, list[IComponent]] | None = None
        self._packed_stale = False
        self._rd_override: RouteDistinguisher | None = None
        # what identifies a received flow, when it is not _packed: see _without_ignored_bits
        self._received_key: bytes | None = None

    @classmethod
    def make_flow(
        cls,
        afi: AFI = AFI.ipv4,
        safi: SAFI = SAFI.flow_ip,
    ) -> Flow:
        """Factory method to create an empty Flow NLRI for building rules.

        This is the preferred way to create a Flow for configuration.
        After creation, use add() to add rules.

        Args:
            afi: Address Family Identifier (ipv4 or ipv6)
            safi: Subsequent Address Family Identifier (flow_ip or flow_vpn)

        Returns:
            New Flow instance ready for adding rules via add()
        """
        # Start with empty packed - will be computed when needed
        packed = RouteDistinguisher.NORD.pack_rd() if safi in (SAFI.flow_vpn,) else b''
        instance = cls(packed, afi, safi)
        instance._rules_cache = {}  # Enable builder mode with empty rules
        return instance

    @classmethod
    def from_settings(cls, settings: FlowSettings) -> Flow:
        """Create Flow NLRI from validated settings.

        This factory method validates settings and creates an immutable Flow
        instance. Use this for deferred construction where all values are
        collected during parsing, then validated and used to create the NLRI.

        Args:
            settings: FlowSettings with all required fields set

        Returns:
            Immutable Flow NLRI instance

        Raises:
            ValueError: If settings validation fails
        """
        error = settings.validate()
        if error:
            raise ValueError(error)

        # Assertions for type narrowing after validation
        assert settings.afi is not None
        assert settings.safi is not None

        instance = cls.make_flow(
            afi=settings.afi,
            safi=settings.safi,
        )
        # Note: settings.nexthop is now passed to Route, not stored in NLRI

        # Set rules if provided
        if settings.rules:
            instance._rules_cache = settings.rules.copy()
            instance._packed_stale = True  # Mark for recomputation

        # Set rd if provided
        if settings.rd is not None:
            instance._rd_override = settings.rd
            instance._packed_stale = True

        instance.addpath = settings.path_info
        return instance

    @property
    def rules(self) -> dict[int, list[IComponent]]:
        """Rules dict - parsed lazily from _packed on first access."""
        if self._rules_cache is not None:
            return self._rules_cache
        self._rules_cache = self._parse_rules()
        return self._rules_cache

    @property
    def rd(self) -> RouteDistinguisher:
        """Route Distinguisher - from _rd_override if set, else from _packed for flow_vpn."""
        # Check override first (set via setter)
        if self._rd_override is not None:
            return self._rd_override
        # Extract from packed bytes if flow_vpn
        if self.safi in (SAFI.flow_vpn,) and len(self._packed) >= 8:
            return RouteDistinguisher(self._packed[:8])
        return RouteDistinguisher.NORD

    @rd.setter
    def rd(self, value: RouteDistinguisher) -> None:
        """Set RD - triggers packed recomputation."""
        # Parse rules first if needed
        _ = self.rules
        # Update the RD in packed by rebuilding
        self._packed_stale = True
        # Store the new RD value - it will be used when repacking
        self._rd_override = value

    def _parse_rules(self) -> dict[int, list[IComponent]]:
        """Parse rules from _packed bytes."""
        rules: dict[int, list[IComponent]] = {}
        bgp = self._packed

        # flow_vpn carries a mandatory 8-byte Route Distinguisher before any rule bytes.
        # A payload shorter than that has no RD to strip: reject it here, before the rule
        # loop below gets a chance to read what should have been RD bytes as a rule.
        if self.safi in (SAFI.flow_vpn,):
            if len(bgp) < 8:
                raise Notify(3, 10, 'flow-vpn NLRI too short for its route distinguisher')
            bgp = bgp[8:]

        try:
            previous = 0  # no component type is zero, so the first one always passes
            while bgp:
                what, bgp = bgp[0], bgp[1:]

                if what not in decode.get(self.afi, {}):
                    # not `break`: keeping the rules parsed so far turns the peer's filter
                    # into a shorter one, and a flow with no component at all matches
                    # everything, so a controller reading it would rate limit or discard
                    # all traffic. RFC 8955 section 4.3 treats a malformed FlowSpec NLRI
                    # as a withdraw, which is what returning INVALID does here.
                    raise Notify(3, 10, f'flow component {what:d} is not one this family defines')

                self._check_component_order(what, previous)
                previous = what

                decoded = decode[self.afi][what]
                # decode and factory are filled in the same loop, so a component in one and
                # not the other is our own tables disagreeing, not the peer's doing
                assert what in factory.get(self.afi, {}), 'every flow component has a decoder'
                klass = factory[self.afi][what]

                if decoded == 'prefix':
                    adding, bgp = klass.make(bgp)
                    rules.setdefault(adding.ID, []).append(adding)
                else:
                    # our own table: every component which is not a prefix is an operation
                    assert issubclass(klass, IOperation), f'flow component {what} is neither a prefix nor an operation'
                    bgp = self._parse_operations(what, klass, bgp, rules)
        except IndexError:
            # every read above is now bounded, so this is our own bug and not the peer's:
            # tell the caller rather than announcing a route which is not what was sent
            raise Notify(3, 10, 'flow NLRI ran past the end of its own payload') from None

        # RFC 8955 section 4.2 encodes the value as <[component]+>, one component or more.
        # A filter with no component at all is the intersection of nothing, which matches
        # every packet, so a zero length NLRI reached the API as the bare string `flow` and
        # a controller acting on it would have rate limited or discarded all traffic on the
        # box. Section 10 defers to RFC 7606, so this is a treat-as-withdraw like the order
        # and duplicate rules above: the Notify is caught in `unpack_nlri`.
        if not rules:
            raise Notify(3, 10, 'flow NLRI carries no component, which would match every packet')

        return rules

    @staticmethod
    def _check_component_order(what: int, previous: int) -> None:
        """RFC 8955 section 4.2, the two rules the wire order has to obey.

        "Components MUST follow strict type ordering by increasing numerical order", and
        "a given component type MAY (exactly once) be present".  Neither was checked: the
        rules are kept in a dict keyed by type, so a filter which arrived as port then
        destination was re-rendered in the RFC's order and the API reported something the
        peer never sent.  The duplicate is worse than the reorder.  A packet matches the
        intersection of every component, so two type 3 components can never both hold, yet
        the second one's operations were appended to the first one's list with its AND bit
        clear: "protocol tcp AND protocol udp", which matches nothing, was reported as
        "protocol [ =tcp =udp ]", which matches both.

        Section 10 defers to RFC 7606, so this is a treat-as-withdraw: the Notify raised
        here is caught in `unpack_nlri` and turned into `NLRI.INVALID`.

        A repeated destination or source prefix used to be exempt, because `Flow.add` let
        the configuration write one.  It is a repeated component like any other, and
        `rule_conflict` now stops exabgp from encoding it, so nothing needs the exemption.
        """
        if what < previous:
            raise Notify(
                3,
                10,
                f'flow component {what:d} follows component {previous:d}, which is not the increasing type order required',
            )
        if what == previous:
            raise Notify(3, 10, f'flow component {what:d} is present more than once')

    @staticmethod
    def _parse_operations(
        what: int,
        klass: type[IOperation],
        bgp: Buffer,
        rules: dict[int, list[IComponent]],
    ) -> Buffer:
        """Read the operator and value pairs of one component, up to its end of list.

        Returns what is left of the payload.
        """
        # RFC 8955 sections 4.2.1.1 and 4.2.1.2 reserve a different part of the operator
        # octet for each flavour, so the mask has to come from the component's own class.
        operator_class = BinaryOperator if klass.OPERATION == 'binary' else NumericOperator
        end: int = 0
        first = True
        while not end:
            if not bgp:
                raise Notify(3, 10, f'flow component {what:d} ends without its end of list operator')
            byte, bgp = bgp[0], bgp[1:]
            end = CommonOperator.eol(byte)
            operator = operator_class.operator(byte)
            if first:
                # RFC 8955 section 4.2.1.1: in the first operator octet of a sequence the
                # AND bit MUST be treated as always unset. Kept, it rendered as `&=tcp`,
                # an AND against a pair which does not exist.
                operator &= CommonOperator.AND ^ 0xFF
                first = False
            length = CommonOperator.length(byte)
            # RFC 8955 section 4.2.1.1: the operator's length field says how many bytes the
            # value takes, and a sender may use any of the four. VALUE_SIZES says what this
            # component *encodes*, which is a different question: refusing a wider encoding
            # dropped a destination port of 80 sent in four bytes, silently, as an INVALID
            # NLRI. The decoders read whatever width is announced, so what has to be checked
            # is that the bytes are actually there.
            if length not in _VALUE_WIDTHS:
                raise Notify(
                    3,
                    10,
                    f'flow component {what:d} announces a {length:d} byte value, which is not a width RFC 8955 defines',
                )
            value_bytes, bgp = bytes(bgp[:length]), bgp[length:]
            if len(value_bytes) != length:
                raise Notify(
                    3,
                    10,
                    f'flow component {what:d} announces a {length:d} byte value but only {len(value_bytes):d} are left',
                )
            adding_val = klass.decoder(value_bytes)
            # The width is the sender's choice, the value is not: a protocol of 262 matches
            # no packet, could not be packed again, and would reach the API as a filter the
            # configuration refuses. RFC 8955 section 4.2 makes it a malformed NLRI.
            if adding_val >= klass.value_limit():
                raise Notify(
                    3,
                    10,
                    f'flow component {what:d} has a value of {adding_val:d}, too large for the field it matches',
                )
            rules.setdefault(what, []).append(klass(operator, adding_val))
        return bgp

    def feedback(self, action: Action) -> str:
        # Nexthop validation handled by Route.feedback()
        return ''

    def __len__(self) -> int:
        # If packed is valid (not stale), use it; otherwise recompute
        if not self._packed_stale and self._packed:
            packed = self._encode_length(self._packed)
        else:
            packed = self._pack_from_rules()
        return len(packed)

    def rule_conflict(self, rule: Any) -> str:  # Any is FlowRule
        """Why `rule` cannot be added to this flow route, or '' when it can."""
        return rule_conflict(self.rules, rule)

    def unmatchable(self) -> str:
        """Why no packet can match this flow route, or '' when one can.

        RFC 8955 4.2: a specification which can never match SHOULD NOT be propagated, and the
        section's own example is an ICMP type or code combined with a port: ICMP has no ports.
        """
        icmp = [FlowICMPType.ID, FlowICMPCode.ID]
        ports = [FlowAnyPort.ID, FlowDestinationPort.ID, FlowSourcePort.ID]
        if any(ID in self.rules for ID in icmp) and any(ID in self.rules for ID in ports):
            return 'a flow route matching an ICMP type or code and a port matches no packet, ICMP has no ports'
        return ''

    def add(self, rule: Any) -> bool:  # Any is FlowRule
        """Add a rule to the Flow NLRI, False when rule_conflict() refuses it.

        A rule is refused when it has no family in common with another, or when it would be a
        second destination or source prefix: RFC 8955 4.2 allows each component type once.
        Adding rules marks _packed as stale, requiring recomputation on next pack.
        """
        ID = rule.ID
        if self.rule_conflict(rule):
            return False
        # a rule written in a match block learns its family from what it matches: an IPv6 prefix
        # or an IPv6-only component (flow-label, traffic-class) makes it an IPv6 flow route
        if component_families(rule) == frozenset((AFI.ipv6,)):
            self._afi = AFI.ipv6
        self.rules.setdefault(ID, []).append(rule)
        self._packed_stale = True  # Mark packed as stale after modification
        return True

    def _encode_length(self, components: Buffer) -> Buffer:
        """Encode length prefix for wire format."""
        lc = len(components)
        if lc < FLOW_LENGTH_COMPACT_MAX:
            return bytes([lc]) + components
        # RFC 8955 4.1: "The highest value that can be represented with this encoding is 4095"
        if lc <= FLOW_LENGTH_EXTENDED_MAX:
            return pack('!H', lc | (FLOW_LENGTH_EXTENDED_VALUE << 8)) + components
        raise Notify(
            3,
            0,
            'my administrator attempted to announce a Flow Spec rule larger than encoding allows, protecting the innocent the only way I can',
        )

    def _pack_from_rules(self) -> Buffer:
        """Recompute wire format from rules dict.

        TODO: REFACTOR - This method modifies rule operations in-place (EOL bits)
        and does computation in addition to serialization. Flow already uses the
        Settings pattern (FlowSettings) for construction. Should adopt the Collection
        pattern (like AttributeCollection) where a FlowRuleCollection handles rule
        preparation, and _pack_from_rules() becomes pure serialization.
        """
        ordered_rules: list[Buffer] = []
        # the order is a RFC requirement
        for ID in sorted(self.rules.keys()):
            rules = self.rules[ID]
            # for each component get all the operation to do
            # the format use does not prevent two opposing rules meaning that no packet can ever match
            for rule in rules:
                rule.operations &= CommonOperator.EOL ^ 0xFF
            if rules:
                rules[-1].operations |= CommonOperator.EOL
            # and add it to the last rule
            if ID not in (FlowDestination.ID, FlowSource.ID):
                ordered_rules.append(bytes([ID]))
            ordered_rules.append(b''.join(rule.pack() for rule in rules))

        # Use rd_override if set (from rd setter), otherwise use rd property
        rd_to_use = self._rd_override or self.rd
        components = bytes(rd_to_use.pack_rd()) + b''.join(ordered_rules)

        # Update _packed and clear stale flag
        self._packed = components
        self._packed_stale = False
        self._received_key = None  # it was the key of the octets just replaced

        return self._encode_length(components)

    def _path_identifier(self, negotiated: Negotiated) -> bytes:
        """RFC 7911 3: with ADD-PATH send negotiated, the four octets before every NLRI.

        A route configured without `path-information` is sent with 0, as INET does.
        """
        if not negotiated.addpath.send(self.afi, self.safi):
            return b''
        path = PathInfo.NOPATH if self.addpath is PathInfo.DISABLED else self.addpath
        return bytes(path.pack_path())

    def pack_nlri(self, negotiated: Negotiated) -> Buffer:
        if not self._packed_stale and self._packed:
            return self._path_identifier(negotiated) + bytes(self._encode_length(self._packed))
        return self._path_identifier(negotiated) + bytes(self._pack_from_rules())

    def _route_key(self) -> bytes:
        """What names this flow in the RIB, whatever its Path Identifier: the filter, as encoded."""
        if not self._packed_stale and self._packed:
            key = self._packed if self._received_key is None else self._received_key
            return bytes(self._encode_length(key))
        return bytes(self._pack_from_rules())

    def _without_ignored_bits(self) -> bytes:
        """The octets a peer sent with each bit a receiver ignores zeroed.

        The padding of a prefix, the reserved bits of an operator or a bitmask and the AND of a
        first operator say nothing of the packets matched. The rules leave them out, so with
        them in the key one filter was two routes shown alike, and withdrawing it as it is
        shown left the other. Every component keeps its size, so what was written so far is
        also how far _packed was read.
        """
        wire = self._packed
        key = bytearray(wire[:8]) if self.safi in (SAFI.flow_vpn,) else bytearray()
        for ID in sorted(self.rules):
            if decode[self.afi][ID] != 'prefix':  # a prefix packs its type itself
                key.append(ID)
            for rule in self.rules[ID]:
                key += rule.pack_matched(wire[len(key)])
        assert len(key) == len(wire), 'only bits are cleared, no octet comes or goes'
        return bytes(key)

    def index(self) -> bytes:
        # the path identifier is part of the route: two flows with one match and two
        # identifiers are two paths, and one must not replace the other in the RIB
        path = b'disabled' if self.addpath is PathInfo.DISABLED else bytes(self.addpath.pack_path())
        return bytes(Family.index(self)) + path + self._route_key()

    def prefix_index(self) -> bytes:
        """The key the paths of one flow share: index() without the Path Identifier.

        The prefix-limit and the paths-limit count by it, so a key holding the identifier
        made every path a prefix of its own.
        """
        if self.addpath is PathInfo.DISABLED:
            return self.index()
        return bytes(Family.index(self)) + self._route_key()

    def __hash__(self) -> int:
        # the key __eq__ compares: the octets sent can differ between two equal flows
        return hash(self.index())

    def carries_path_info(self) -> bool:
        return self.addpath is not PathInfo.DISABLED

    def with_path_info(self, path_info: PathInfo) -> Self:
        assert self.carries_path_info(), 'only a route holding a Path Identifier has one to replace'
        assert path_info is not PathInfo.DISABLED, 'a replacement is a Path Identifier'
        new = copy(self)
        # a copy shares the lists of rules, and add() on one flow would change the other
        new._rules_cache = {ID: list(rules) for ID, rules in self.rules.items()}
        new.addpath = path_info
        assert new.prefix_index() == self.prefix_index(), 'only the Path Identifier changes'
        return new

    def _rules(self) -> str:
        string: list[str] = []
        for index in sorted(self.rules):
            rules = self.rules[index]
            r_str: list[str] = []
            for idx, rule in enumerate(rules):
                # only add ' ' after the first element
                if idx and not rule.operations & NumericOperator.AND:
                    r_str.append(' ')
                # All concrete IComponent subclasses (IPrefix, IOperation) have short()
                # via direct definition or mixins (NumericString, BinaryString)
                short_fn = getattr(rule, 'short', None)
                r_str.append(short_fn() if short_fn else str(rule))
            line = ''.join(r_str)
            if len(r_str) > 1:
                line = f'[ {line} ]'
            string.append(f' {rules[0].NAME} {line}')
        return ''.join(string)

    def extensive(self) -> str:
        rd = '' if self.rd is RouteDistinguisher.NORD else str(self.rd)
        return 'flow' + self._rules() + rd + repr(self.addpath)

    def __str__(self) -> str:
        return self.extensive()

    def _fresh(self) -> Self:
        return type(self)(self._packed, self.afi, self.safi)

    def __copy__(self) -> Self:
        new = self._fresh()
        # NLRI slots (includes Family slots: _afi, _safi)
        self._copy_nlri_slots(new)
        # Flow slots
        new._rules_cache = self._rules_cache
        new._packed_stale = self._packed_stale
        new._rd_override = self._rd_override
        new._received_key = self._received_key
        return new

    def __deepcopy__(self, memo: dict[Any, Any]) -> Flow:
        from copy import deepcopy

        new = self._fresh()
        memo[id(self)] = new
        # NLRI slots (includes Family slots: _afi, _safi)
        self._deepcopy_nlri_slots(new, memo)
        # Flow slots
        new._rules_cache = deepcopy(self._rules_cache, memo)
        new._packed_stale = self._packed_stale
        new._rd_override = deepcopy(self._rd_override, memo) if self._rd_override else None
        new._received_key = self._received_key  # bytes - immutable
        return new

    def _json_members(self, compact: bool = False) -> list[str]:
        """Build the JSON members of this flow, each one complete on its own.

        A flow which parsed no rule contributes no rule member, and one without a route
        distinguisher contributes no rd member, so the members are returned as a list and
        joined by the caller.  Concatenating pre-separated fragments used to leave the
        separator of the first surviving one at the front, and `{, "string": "flow" }` is
        a line no API consumer can parse.
        """
        members: list[str] = []
        for index in sorted(self.rules):
            rules = self.rules[index]
            # rules joined by AND belong to one element, the rest are separate elements
            elements: list[str] = []
            for idx, rule in enumerate(rules):
                if idx and rule.operations & NumericOperator.AND:
                    elements[-1] += str(rule)
                else:
                    elements.append(str(rule))
            # an element is quoted once, by json.dumps, rather than being assembled out of
            # quoted pieces and then repaired with .replace('""', ''): a rule which renders
            # as the empty string had its quotes deleted and left `[ , "is-fragment" ]`,
            # which is the same unreadable line the leading comma used to produce
            members.append(
                '"{}": [ {} ]'.format(rules[0].NAME, ', '.join(json.dumps(e, default=json_number) for e in elements))
            )
        if self.rd is not RouteDistinguisher.NORD:
            members.append(self.rd.json())
        if self.addpath is not PathInfo.DISABLED:
            members.append(self.addpath.json())
        return members

    def json(self, announced: bool = True, compact: bool = False) -> str:
        """Serialize Flow NLRI to JSON (v6 format - no nexthop)."""
        members = self._json_members(compact)
        members.append(f'"string": {json.dumps(self.extensive(), default=json_number)}')
        return '{' + ', '.join(members) + ' }'

    def v4_json(self, compact: bool = False, nexthop: IP | None = None) -> str:
        """Serialize Flow NLRI to JSON for API v4 backward compatibility (includes nexthop)."""
        members = self._json_members(compact)
        nh = nexthop if nexthop is not None else IP.NoNextHop
        if nh is not IP.NoNextHop:
            members.append(f'"next-hop": "{nh}"')
        # as 5.x wrote it, the string ends with the next-hop the route has
        members.append(f'"string": {json.dumps(self.v4_text(nh), default=json_number)}')
        return '{' + ', '.join(members) + ' }'

    @classmethod
    def unpack_nlri(
        cls, afi: AFI, safi: SAFI, data: Buffer, action: Action, addpath: bool, negotiated: Negotiated
    ) -> tuple[NLRI, Buffer]:
        """Unpack Flow NLRI from wire format, storing raw bytes."""
        # RFC 7911 3: with ADD-PATH negotiated the peer puts a four byte Path
        # Identifier in front of every NLRI of this family, and it has to come off
        # before the NLRI is read.
        path_info, data = NLRI.consume_path_information(data, addpath)
        if len(data) < 1:
            raise Notify(3, 10, 'Flow NLRI too short: need at least 1 byte for length')
        length, data = data[0], data[1:]

        if length & FLOW_LENGTH_EXTENDED_MASK == FLOW_LENGTH_EXTENDED_VALUE:  # bigger than 240
            if len(data) < 1:
                raise Notify(3, 10, 'Flow NLRI extended length truncated: need 1 more byte')
            extra, data = data[0], data[1:]
            length = ((length & FLOW_LENGTH_LOWER_MASK) << FLOW_LENGTH_EXTENDED_SHIFT) + extra

        if length > len(data):
            raise Notify.short(3, 10, 'Flow NLRI', length, len(data))

        over = data[length:]
        packed = bytes(data[:length])

        # Create Flow with packed bytes - rules will be parsed lazily
        nlri = cls(packed, afi, safi)
        nlri.addpath = path_info

        # Validate by parsing (this populates _rules_cache)
        try:
            # the wire order and the "exactly once" rule are checked as the components are
            # read, in _check_component_order: a dict keyed by type cannot show either.
            rules = nlri.rules  # Trigger lazy parsing

            # Check AFI compatibility for source/destination
            src_rules = rules.get(FlowSource.ID, [])
            dst_rules = rules.get(FlowDestination.ID, [])
            if src_rules and dst_rules:
                # src_rules[0] and dst_rules[0] are IPrefix subclasses with afi
                src_afi = getattr(src_rules[0], 'afi', None)
                dst_afi = getattr(dst_rules[0], 'afi', None)
                if src_afi is not None and dst_afi is not None and src_afi != dst_afi:
                    raise Notify(
                        3,
                        10,
                        'components are incompatible (mix ipv4/ipv6)',
                    )

            # here and not in __init__: a configured flow is keyed on what it sends
            key = nlri._without_ignored_bits()
            nlri._received_key = None if key == packed else key
            return nlri, over
        except Notify:
            return NLRI.INVALID, over
        except ValueError:
            return NLRI.INVALID, over
        except IndexError:
            return NLRI.INVALID, over


NLRI.register(AFI.ipv6, SAFI.flow_vpn)(Flow)
NLRI.register(AFI.ipv4, SAFI.flow_vpn)(Flow)
NLRI.register(AFI.ipv6, SAFI.flow_ip)(Flow)
NLRI.register(AFI.ipv4, SAFI.flow_ip)(Flow)
