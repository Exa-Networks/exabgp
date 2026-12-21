#!/usr/bin/env python3
"""Response/json.py

Created by Thomas Mangin on 2012-12-30.
Copyright (c) 2009-2017 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import json
import os
import socket
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, cast

from exabgp.bgp.message import Message
from exabgp.bgp.message.message import MessageCode
from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.open.capability.refresh import REFRESH
from exabgp.bgp.message.open.capability.role import RoleValue
from exabgp.bgp.message.update.attribute.mprnlri import NextHopWithLinkLocal
from exabgp.environment import getenv
from exabgp.protocol.family import AFI, SAFI, FamilyTuple
from exabgp.protocol.ip import IP
from exabgp.reactor.interrupt import Signal
from exabgp.util import hexstring
from exabgp.util.intvalue import IntValue, json_number

if TYPE_CHECKING:
    from exabgp.bgp.fsm import FSM
    from exabgp.bgp.message.notification import Notification
    from exabgp.bgp.message.open import Open
    from exabgp.bgp.message.operational import Operational, OperationalFamily
    from exabgp.bgp.message.refresh import RouteRefresh
    from exabgp.bgp.message.update import UpdateCollection
    from exabgp.bgp.message.update.collection import RouteLeak
    from exabgp.bgp.message.update.nlri import NLRI
    from exabgp.bgp.neighbor import Neighbor


def nop(_: float) -> float:
    return _


# The member of an UPDATE is named after the family of its routes, but for BGP-LS VPN: its
# routes have always been in the `bgp-ls bgp-ls` one, 5.x included, and helpers read it there.
_API_FAMILY: dict[FamilyTuple, FamilyTuple] = {(AFI.bgpls, SAFI.bgp_ls_vpn): (AFI.bgpls, SAFI.bgp_ls)}


def api_family(nlri: NLRI) -> FamilyTuple:
    """The family an UPDATE names as the one of this route."""
    family = nlri.family().afi_safi()
    return _API_FAMILY.get(family, family)


class _RawJSON:
    """JSON fragment already encoded by this module, printed as it is and never quoted.

    It holds the text rather than being a str: mypyc cannot compile a subclass of str.
    """

    __slots__ = ('text',)

    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text


class JSON:
    # shared by every encoder: one counter per neighbour, whichever encoder prints it
    _count: ClassVar[dict[str, int]] = {}

    def __init__(self, version: str) -> None:
        self.version = version
        self.time: Callable[[float], float] = nop
        self.compact = getenv().api.compact
        self.use_v4_json = False  # Set True for API v4 backward compat
        self.generic_attribute_format = False  # Output generic attributes as hex

    # def _reset (self, neighbor):
    #     self._count[neighbor.uid] = 0
    #     return 0

    def _counter(self, neighbor: Neighbor) -> int:
        increased = self._count.get(neighbor.uid, 0) + 1
        self._count[neighbor.uid] = increased
        return increased

    def _safi_display_name(self, afi: AFI, safi: SAFI) -> str:
        """Get SAFI display name - always uses canonical name for backward compat."""
        return str(safi)  # safi.name() via __str__ - always nlri-mpls for SAFI 4

    def _string(self, obj: Any) -> str:
        if isinstance(obj, _RawJSON):
            return obj.text
        if issubclass(obj.__class__, bool):
            return 'true' if obj else 'false'
        # IntValue: the numbers (HoldTime, ASN, ...) which stopped being int for mypyc
        if issubclass(obj.__class__, (int, IntValue)):
            return str(obj)
        return json.dumps(str(obj))

    def _json(self, content: str) -> _RawJSON:
        return _RawJSON(content)

    def _header(
        self,
        content: str,
        header: bytes,
        body: bytes,
        neighbor: Neighbor | None,
        message_type: str | None = None,
    ) -> str:
        peer = f'"host" : "{socket.gethostname()}", '
        pid = f'"pid" : {os.getpid()}, '
        ppid = f'"ppid" : {os.getppid()}, '
        counter = f'"counter": {self._counter(neighbor)}, ' if neighbor is not None else ''
        header_str = f'"header": "{hexstring(header)}", ' if header else ''
        body_str = f'"body": "{hexstring(body)}", ' if body else ''
        mtype = f'"type": "{message_type}", ' if message_type else 'default'

        return f'{{ "exabgp": "{self.version}", "time": {self.time(time.time())}, {peer}{pid}{ppid}{counter}{mtype}{header_str}{body_str}{content} }}'

    def _neighbor(self, neighbor: Neighbor, direction: str | None, content: str) -> str:
        local_addr = neighbor.session.local_address
        peer_addr = neighbor.session.peer_address
        local_as = neighbor.session.local_as
        peer_as = neighbor.session.peer_as
        router_id = neighbor.session.router_id
        rid_field = f', "router-id": "{router_id}"' if router_id else ''
        sep1 = ', ' if direction else ''
        dir_field = f'"direction": "{direction}"' if direction else ''
        sep2 = ', ' if content else ' '

        return f'"neighbor": {{ "address": {{ "local": "{local_addr}", "peer": "{peer_addr}" }}, "asn": {{ "local": {local_as}, "peer": {peer_as} }}{rid_field} {sep1}{dir_field}{sep2}{content} }}'

    def _kv(self, extra: dict[str, Any]) -> str:
        return ', '.join(f'"{k}": {self._string(v)}' for (k, v) in extra.items())

    def _json_kv(self, extra: dict[Any, Any]) -> str:
        # the key is a code (CapabilityCode): the object is filed under its name, and the
        # number is given inside it as "code"; API 4 files it under the number, as 5.x did
        if self.use_v4_json:
            return ', '.join(f'"{int(k)}": {v.json()}' for (k, v) in extra.items())
        return ', '.join(f'"{k}": {self._with_code(int(k), v.json())}' for (k, v) in extra.items())

    @staticmethod
    def _with_code(code: int, value: str) -> str:
        body = value.strip()
        assert body.startswith('{') and body.endswith('}'), f'capability {code} is not a JSON object: {body}'
        inside = body[1:-1].strip()
        return f'{{ "code": {code}, {inside} }}' if inside else f'{{ "code": {code} }}'

    def _json_list(self, extra: dict[str, Any]) -> str:
        return ', '.join(v.json() for v in extra.values())

    def _raw_kv(self, extra: dict[str, str]) -> str:
        """As _kv, for values which are JSON text already (what _update and _negotiated give)."""
        return ', '.join(f'"{k}": {v}' for (k, v) in extra.items())

    def _minimalkv(self, extra: dict[str, Any]) -> str:
        return ', '.join(f'"{k}": {self._string(v)}' for (k, v) in extra.items() if v)

    def up(self, neighbor: Neighbor) -> str:
        return self._header(
            self._neighbor(
                neighbor,
                None,
                self._kv(
                    {
                        'state': 'up',
                    },
                ),
            ),
            b'',
            b'',
            neighbor,
            message_type='state',
        )

    def connected(self, neighbor: Neighbor) -> str:
        return self._header(
            self._neighbor(
                neighbor,
                None,
                self._kv(
                    {
                        'state': 'connected',
                    },
                ),
            ),
            b'',
            b'',
            neighbor,
            message_type='state',
        )

    def down(self, neighbor: Neighbor, reason: str = '') -> str:
        return self._header(
            self._neighbor(
                neighbor,
                None,
                self._kv(
                    {
                        'state': 'down',
                        # _string() escapes with json.dumps; the hand rolled escaper which
                        # used to be here ran first and left the reason double escaped
                        'reason': reason,
                    },
                ),
            ),
            b'',
            b'',
            neighbor,
            message_type='state',
        )

    def shutdown(self) -> str:
        return self._header(
            self._kv(
                {
                    'notification': 'shutdown',
                },
            ),
            b'',
            b'',
            None,
            message_type='notification',
        )

    def _negotiated(self, negotiated: Negotiated) -> dict[str, str]:
        families = [f'{family[0]} {self._safi_display_name(family[0], family[1])}' for family in negotiated.families]
        # nexthop is list[tuple[AFI, SAFI, AFI]] per RFC5549 - third element is nexthop AFI
        nexthop = [f'{nh[0]} {self._safi_display_name(nh[0], nh[1])} {nh[2]}' for nh in negotiated.nexthop]
        add_path_send = [
            f'{family[0]} {self._safi_display_name(family[0], family[1])}'
            for family in negotiated.families
            if negotiated.addpath.send(*family)
        ]
        add_path_receive = [
            f'{family[0]} {self._safi_display_name(family[0], family[1])}'
            for family in negotiated.families
            if negotiated.addpath.receive(*family)
        ]
        roles = (
            {}
            if negotiated.role == RoleValue.NO_ROLE
            else {'role': str(negotiated.role), 'peer_role': str(negotiated.peer_role)}
        )
        kv_content = self._kv(
            {
                **roles,
                'message_size': negotiated.msg_size,
                'hold_time': negotiated.holdtime,
                'asn4': negotiated.asn4,
                'multisession': negotiated.multisession,
                'operational': negotiated.operational,
                'refresh': REFRESH.json(negotiated.refresh),
                'families': self._json(json.dumps(families, default=json_number)),
                'nexthop': self._json(json.dumps(nexthop, default=json_number)),
                'add_path': self._json(
                    json.dumps({'send': add_path_send, 'receive': add_path_receive}, default=json_number)
                ),
            },
        )
        return {'negotiated': f'{{ {kv_content} }} '}

    def negotiated(self, neighbor: Neighbor, negotiated: Negotiated) -> str:
        return self._header(
            self._neighbor(neighbor, None, self._raw_kv(self._negotiated(negotiated))),
            b'',
            b'',
            neighbor,
            message_type='negotiated',
        )

    def fsm(self, neighbor: Neighbor, fsm: FSM) -> str:
        return self._header(
            self._neighbor(neighbor, None, self._kv({'state': fsm.name()})),
            b'',
            b'',
            neighbor,
            message_type='fsm',
        )

    def signal(self, neighbor: Neighbor, signal: int) -> str:
        return self._header(
            self._neighbor(
                neighbor,
                None,
                self._kv(
                    {
                        'code': str(signal),
                        'name': Signal.name(signal),
                    },
                ),
            ),
            b'',
            b'',
            neighbor,
            message_type='signal',
        )

    def notification(
        self,
        neighbor: Neighbor,
        direction: str,
        message: Notification,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> str:
        # `message` is the Data field made readable, an RFC 9003 Shutdown Communication decoded;
        # `data` is the field as on the wire, and for API 4 the readable form, as 5.x gave it
        readable = message.text
        kv_content = self._kv(
            {
                'code': message.code,
                'subcode': message.subcode,
                'data': hexstring(message.v4_data if self.use_v4_json else message.data),
                'message': readable.decode('utf-8', 'replace'),
            },
        )
        return self._header(
            self._neighbor(
                neighbor,
                direction,
                self._kv(
                    {
                        'notification': self._json(f'{{ {kv_content} }} '),
                    },
                ),
            ),
            header,
            body,
            neighbor,
            message_type='notification',
        )

    def packets(
        self,
        neighbor: Neighbor,
        direction: str,
        category: MessageCode,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> str:
        kv_content = self._kv(
            {
                'category': category.value,
                'header': hexstring(header),
                'body': hexstring(body),
            },
        )
        message: dict[str, str] = {
            'message': f'{{ {kv_content} }} ',
        }
        if negotiated is not Negotiated.UNSET:
            message.update(self._negotiated(negotiated))
        return self._header(
            self._neighbor(neighbor, direction, self._raw_kv(message)),
            b'',
            b'',
            neighbor,
            message_type=Message.string(category),
        )

    def keepalive(self, neighbor: Neighbor, direction: str, header: bytes, body: bytes, negotiated: Negotiated) -> str:
        return self._header(self._neighbor(neighbor, direction, ''), header, body, neighbor, message_type='keepalive')

    def open(
        self,
        neighbor: Neighbor,
        direction: str,
        sent_open: Open,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> str:
        capabilities_content = self._json_kv(sent_open.capabilities)
        kv_content = self._kv(
            {
                'version': sent_open.version,
                'asn': sent_open.asn,
                'hold_time': sent_open.hold_time,
                'router_id': sent_open.router_id,
                'capabilities': self._json(f'{{ {capabilities_content} }}'),
            },
        )
        return self._header(
            self._neighbor(
                neighbor,
                direction,
                self._kv(
                    {
                        'open': self._json(f'{{ {kv_content} }}'),
                    },
                ),
            ),
            header,
            body,
            neighbor,
            message_type='open',
        )

    def _nlri_to_json(self, nlri: NLRI, nexthop: IP | None = None, leak: RouteLeak | None = None) -> str:
        """Convert NLRI to JSON string. Uses v4_json() for backward compat if enabled.

        Args:
            nlri: The NLRI object
            nexthop: Optional nexthop IP (passed to v4_json for backward compatibility)
        """
        extra: dict[str, Any] = {}
        if leak is not None:
            extra['meta'] = {'route-leak': leak.as_dict()}
        if isinstance(nexthop, NextHopWithLinkLocal):
            # RFC 2545 section 3 gives the MP_REACH Next Hop field for IPv6 a global address
            # "potentially followed by the link-local IPv6 address of the next hop". The
            # announce stays keyed by the global address, which is what that key has always
            # meant, and the second address is reported here. Without it the JSON for a 32
            # octet field cannot be told from the JSON for a 16 octet one.
            extra['link-local-next-hop'] = str(nexthop.link_local)
        if extra:
            rendered = nlri.v4_json(compact=False, nexthop=nexthop) if self.use_v4_json else nlri.json(compact=False)
            content = json.loads(rendered)
            content.update(extra)
            return json.dumps(content, default=json_number)
        if self.use_v4_json:
            return str(nlri.v4_json(compact=self.compact, nexthop=nexthop))
        return str(nlri.json(compact=self.compact))

    @staticmethod
    def _update_by_family(
        update_msg: UpdateCollection,
    ) -> tuple[dict[FamilyTuple, dict[str, list[tuple[NLRI, IP]]]], dict[FamilyTuple, list[NLRI]]]:
        """Group the announced NLRI by family then next-hop, and the withdrawn ones by family."""
        # plus stores: family -> nexthop_string -> list of (nlri, nexthop_ip) tuples
        plus: dict[FamilyTuple, dict[str, list[tuple[NLRI, IP]]]] = {}
        minus: dict[FamilyTuple, list[NLRI]] = {}

        assert not update_msg.IS_EOR, 'an End-of-RIB is its own message, see _update'
        for routed in update_msg.announces:
            nlri = routed.nlri
            nexthop_ip = routed.nexthop
            nexthop_str = str(nexthop_ip)
            plus.setdefault(api_family(nlri), {}).setdefault(nexthop_str, []).append((nlri, nexthop_ip))

        # Process withdraws - no nexthop needed
        for nlri in update_msg.withdraws:
            minus.setdefault(api_family(nlri), []).append(nlri)
        return plus, minus

    def _announce_sections(
        self, plus: dict[FamilyTuple, dict[str, list[tuple[NLRI, IP]]]], leaks: dict[FamilyTuple, RouteLeak] | None
    ) -> list[str]:
        """Render each family's announced NLRI as a `"<afi> <safi>": { "<next-hop>": [ ... ] }` member."""
        add = []
        for family, nexthops in plus.items():
            leak = leaks.get(family) if leaks else None
            safi_name = self._safi_display_name(family[0], family[1])
            s = f'"{family[0]} {safi_name}": {{ '
            m = ''
            for nexthop_str, nlri_tuples in nexthops.items():
                m += f'"{nexthop_str}": [ '
                m += ', '.join(self._nlri_to_json(nlri, nexthop_ip, leak) for nlri, nexthop_ip in nlri_tuples)
                m += ' ], '
            s += m[:-2]
            s += ' }'
            add.append(s)
        return add

    def _withdraw_sections(self, minus: dict[FamilyTuple, list[NLRI]]) -> list[str]:
        """Render each family's withdrawn NLRI as a `"<afi> <safi>": [ ... ]` member."""
        remove = []
        for family, nlris in minus.items():
            safi_name = self._safi_display_name(family[0], family[1])
            s = f'"{family[0]} {safi_name}": [ '
            s += ', '.join(self._nlri_to_json(nlri) for nlri in nlris)
            s += ' ]'
            remove.append(s)
        return remove

    def _update(self, update_msg: UpdateCollection, include_meta: bool = True) -> dict[str, str]:
        if update_msg.IS_EOR:
            # its own message, `{ "eor": {...} }`, as 4.2 and 5.x told it: filed as an announced
            # route with a "null" next-hop, a helper written for them never saw its End-of-RIB
            assert update_msg.nlris, 'an End-of-RIB has the NLRI which names its family'
            return {'message': self._nlri_to_json(update_msg.nlris[0])}
        plus, minus = self._update_by_family(update_msg)
        leaks = update_msg.route_leaks if include_meta else None
        add = self._announce_sections(plus, leaks)
        remove = self._withdraw_sections(minus)

        nlri_str = ''
        if add:
            add_str = ', '.join(add)
            nlri_str += f'"announce": {{ {add_str} }}'
        if add and remove:
            nlri_str += ', '
        if remove:
            remove_str = ', '.join(remove)
            nlri_str += f'"withdraw": {{ {remove_str} }}'

        # Include NEXT_HOP in attributes when withdraws present (it's not shown with NLRI for withdraws)
        include_nexthop = bool(minus)
        attributes = (
            ''
            if not update_msg.attributes
            else f'"attribute": {{ {update_msg.attributes.json(include_nexthop=include_nexthop, generic=self.generic_attribute_format)} }}'
        )
        if not attributes or not nlri_str:
            update_str = f'"update": {{ {attributes}{nlri_str} }}'
        else:
            update_str = f'"update": {{ {attributes}, {nlri_str} }}'

        return {'message': f'{{ {update_str} }}'}

    def update(
        self,
        neighbor: Neighbor,
        direction: str,
        update: UpdateCollection,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> str:
        message = self._update(update, include_meta=direction == 'receive' and neighbor.session.role_add_meta)
        if negotiated is not Negotiated.UNSET:
            message.update(self._negotiated(negotiated))
        return self._header(
            self._neighbor(neighbor, direction, self._raw_kv(message)),
            header,
            body,
            neighbor,
            message_type='update',
        )

    def refresh(
        self,
        neighbor: Neighbor,
        direction: str,
        refresh: RouteRefresh,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> str:
        kv_content = self._kv(
            {
                'afi': str(refresh.afi),
                'safi': str(refresh.safi),
                'subtype': str(refresh.reserved),
            },
        )
        return self._header(
            self._neighbor(
                neighbor,
                direction,
                self._kv(
                    {
                        'route-refresh': self._json(f'{{ {kv_content} }}'),
                    },
                ),
            ),
            header,
            body,
            neighbor,
            message_type='refresh',
        )

    def _operational_query(
        self, neighbor: Neighbor, direction: str, operational: OperationalFamily, header: bytes, body: bytes
    ) -> str:
        kv_content = self._kv(
            {
                'name': operational.NAME,
                'afi': str(operational.afi),
                'safi': str(operational.safi),
            },
        )
        return self._header(
            self._neighbor(
                neighbor,
                direction,
                self._kv(
                    {
                        'operational': self._json(f'{{ {kv_content} }}'),
                    },
                ),
            ),
            header,
            body,
            neighbor,
            message_type='operational',
        )

    def _operational_advisory(
        self, neighbor: Neighbor, direction: str, operational: OperationalFamily, header: bytes, body: bytes
    ) -> str:
        # the advisory is free text the peer chose, and it is not promised to be UTF-8:
        # decoding without an error handler put a UnicodeDecodeError in the API writer
        data = bytes(operational.data).decode('utf-8', 'replace')
        kv_content = self._kv(
            {
                'name': operational.NAME,
                'afi': str(operational.afi),
                'safi': str(operational.safi),
                'advisory': data,
            },
        )
        return self._header(
            self._neighbor(
                neighbor,
                direction,
                self._kv(
                    {
                        'operational': self._json(f'{{ {kv_content} }}'),
                    },
                ),
            ),
            header,
            body,
            neighbor,
            message_type='operational',
        )

    def _operational_counter(
        self, neighbor: Neighbor, direction: str, operational: Any, header: bytes, body: bytes
    ) -> str:
        kv_content = self._kv(
            {
                'name': operational.NAME,
                'afi': str(operational.afi),
                'safi': str(operational.safi),
                'router-id': str(operational.routerid),
                'sequence': operational.sequence,
                'counter': operational.counter,
            },
        )
        return self._header(
            self._neighbor(
                neighbor,
                direction,
                self._kv(
                    {
                        'operational': self._json(f'{{ {kv_content} }}'),
                    },
                ),
            ),
            header,
            body,
            neighbor,
            message_type='operational',
        )

    def operational(
        self,
        neighbor: Neighbor,
        direction: str,
        what: str,
        operational: Operational,
        header: bytes,
        body: bytes,
        negotiated: Negotiated,
    ) -> str:
        if what == 'advisory':
            return self._operational_advisory(neighbor, direction, cast('OperationalFamily', operational), header, body)
        if what == 'query':
            return self._operational_query(neighbor, direction, cast('OperationalFamily', operational), header, body)
        if what == 'counter':
            return self._operational_counter(neighbor, direction, operational, header, body)
        # elif what == 'interface':
        #     return self._operational_interface(peer,operational)
        # a peer choosing an unregistered type reaches this with category 'unknown', so it
        # is reported rather than raised: the reactor must not die of a type we do not know
        return self._operational_unknown(neighbor, direction, operational, header, body)

    def _operational_unknown(
        self, neighbor: Neighbor, direction: str, operational: Any, header: bytes, body: bytes
    ) -> str:
        kv_content = self._kv(
            {
                'name': operational.NAME,
                'type': str(operational.what),
                'data': hexstring(bytes(getattr(operational, 'data', b''))),
            },
        )
        return self._header(
            self._neighbor(
                neighbor,
                direction,
                self._kv(
                    {
                        'operational': self._json(f'{{ {kv_content} }}'),
                    },
                ),
            ),
            header,
            body,
            neighbor,
            message_type='operational',
        )
