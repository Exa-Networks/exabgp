"""The forms of the values of a route, written against the legacy parser.

Each value is tried in a one-line route (`route <prefix> next-hop <ip> <value>;`) and in a
route block (`route <prefix> { next-hop <ip>; <value>; }`).

Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

# (the value, as written after the prefix, whether the legacy parser accepts it)
ROUTE_VALUE_FORMS: list[tuple[str, bool]] = [
    # next-hop
    ('next-hop 10.0.0.2', True),
    ('next-hop self', True),
    ('next-hop SELF', True),
    ('next-hop 2001:db8::1', True),
    ('next-hop nowhere', False),
    ('next-hop', False),
    # origin
    ('origin igp', True),
    ('origin egp', True),
    ('origin incomplete', True),
    ('origin IGP', True),
    ('origin other', False),
    ('origin', False),
    # med, local-preference, aigp
    ('med 0', True),
    ('med 4294967295', True),
    ('med 4294967296', False),
    ('med -1', False),
    ('med x', False),
    ('med +1', False),
    ('med 1_0', False),
    ('med \u0661', False),
    ('community 6_5000:1', False),
    ('community 65000:+1', False),
    ('large-community 1:+2:3', False),
    ('extended-community target:6_5000:1', False),
    ('label 1_0', False),
    ('rd 6_5000:1', False),
    ('attribute [ 0x20 0xc0 0x+1 ]', False),
    ('local-preference 100', True),
    ('local-preference x', False),
    ('aigp 100', True),
    ('aigp 0x64', True),
    # RFC 7311 3.2: the maximum metric is malformed, so the configuration refuses it
    ('aigp 18446744073709551614', True),
    ('aigp 18446744073709551615', False),
    ('aigp 18446744073709551616', False),
    ('aigp x', False),
    # as-path
    ('as-path 65001', True),
    ('as-path [ 1 2 ]', True),
    ('as-path [ 1, 2 ]', True),
    ('as-path ( 3 4 )', True),
    ('as-path [ 1 ] ( 2 3 )', True),
    ('as-path confed-sequence [ 5 ] [ 1 ]', True),
    ('as-path confed-set ( 7 8 )', True),
    ('as-path [ ]', True),
    ('as-path ( )', False),
    ('as-path [ 1 2 )', False),
    ('as-path [ 1', False),
    ('as-path [ 1 two ]', False),
    ('as-path confed-set 7', False),
    ('as-path x', False),
    # communities
    ('community 1:1', True),
    ('community [ 1:1 2:2 ]', True),
    ('community [ 1:1 1:1 ]', True),
    ('community no-export', True),
    ('community NO_EXPORT', True),
    ('community [ no-advertise no-export-subconfed nopeer no-peer blackhole ]', True),
    ('community 0x10001', True),
    ('community 65537', True),
    ('community [ ]', True),
    ('community 65536:1', False),
    ('community 1:65536', False),
    ('community [ 1:1, 2:2 ]', False),
    ('community 4294967296', False),
    ('community nothing', False),
    ('community', False),
    ('large-community 1:2:3', True),
    ('large-community [ 1:2:3 1:2:3 ]', True),
    ('large-community [ 1:2:3 4:5:6 ]', True),
    ('large-community 1', True),
    ('large-community 0x1', True),
    ('large-community 1:2:4294967296', False),
    ('large-community 1:2', False),
    ('large-community x', False),
    ('extended-community target:65000:1', True),
    ('extended-community 65000:1', True),
    ('extended-community origin:10.0.0.1:1', True),
    ('extended-community target:4200000000:1', True),
    ('extended-community target:1L:1', True),
    ('extended-community [ target:1:1 origin:2:2 ]', True),
    ('extended-community redirect:65000:1', True),
    ('extended-community l2info:19:0:1500:111', True),
    ('extended-community bandwidth:1:1000', True),
    ('extended-community 0x0002fde800000001', True),
    ('extended-community redirect-to-nexthop', True),
    ('extended-community redirect-to-nexthop-ietf 10.0.0.1', True),
    ('extended-community copy-to-nexthop-ietf 2001:db8::1', False),  # an IPv6 address in an IPv4 route
    ('extended-community [ redirect-to-nexthop-ietf 10.0.0.1 target:1:1 ]', True),
    ('extended-community target:1.2.3.256:1', False),
    ('extended-community nothing:1:1', False),
    ('extended-community target:70000:70000', False),
    ('extended-community nothing', False),
    ('extended-community redirect-to-nexthop-ietf', False),
    ('extended-community 0x123', False),
    # aggregator, originator-id, cluster-list
    ('aggregator ( 65000:10.0.0.1 )', True),
    ('aggregator (65000:10.0.0.1)', True),
    ('aggregator 65000:10.0.0.1', True),
    ('aggregator ( 65000:10.0.0.1)', True),
    ('aggregator (65000:10.0.0.1 )', True),
    ('aggregator ( 65000:10.0.0.1', False),
    ('aggregator 65000', False),
    ('aggregator x:10.0.0.1', False),
    ('originator-id 10.0.0.1', True),
    ('originator-id 10.0.0', False),
    ('originator-id ::1', False),
    ('cluster-list 10.0.0.1', True),
    ('cluster-list [ 10.0.0.1 10.0.0.2 ]', True),
    ('cluster-list [ ]', False),
    ('cluster-list [ 10.0.0.1, 10.0.0.2 ]', False),
    ('cluster-list x', False),
    # otc, atomic-aggregate
    ('otc 65000', True),
    ('otc self', True),
    ('otc none', False),
    ('otc provider', False),  # needs a role on the neighbor
    ('otc x', False),
    ('atomic-aggregate', True),
    # generic attribute
    ('attribute [ 0x20 0xc0 0x00000001 ]', True),
    ('attribute [ 0x20 0xc0 0x0000000 ]', False),
    ('attribute [ 20 0xc0 0x00 ]', False),
    ('attribute [ 0x20 0xc0 0x00', False),
    ('attribute 0x20', False),
    # MPLS
    ('label 100', True),
    ('label [ 100 200 ]', True),
    ('label 1048575', True),
    ('label 1048576', False),
    ('label x', False),
    # with no label the route can not be sent: refused, as in 5.0 (with one, below)
    ('rd 65000:1', False),
    ('route-distinguisher 65000:1', False),
    ('route-distinguisher 65000', False),
    ('rd 10.0.0:1', False),
    ('rd 10.0.0.1:65536', False),
    ('rd 65000', False),
    ('rd x:1', False),
    ('path-information 1', True),
    ('path-information 0.0.0.1', True),
    ('path-information x', False),
    # segment routing
    ('bgp-prefix-sid [ 300 ]', True),
    ('bgp-prefix-sid [ 300, [ ( 800000,100 ) ] ]', True),
    ('bgp-prefix-sid [ 300, [ ( 800000,100 ), ( 1000000,5000 ) ] ]', True),
    ('bgp-prefix-sid [ x ]', False),
    # words the format does not expect are refused: they were skipped
    ('bgp-prefix-sid [ 300 junk ]', False),
    ('bgp-prefix-sid [ 300, [ ( 1 2,100 ) ] ]', False),
    ('bgp-prefix-sid [ 300, [ ( 800000,100 ) junk ] ]', False),
    ('bgp-prefix-sid [ 300, [ ( 800000,100 ) ( 1000000,5000 ) ] ]', True),
    ('bgp-prefix-sid 300', False),
    ('bgp-prefix-sid [ 300, [ ( 16777216,1 ) ] ]', False),
    ('bgp-prefix-sid-srv6 ( l3-service 2001:db8::1 )', True),
    ('bgp-prefix-sid-srv6 ( l3-service 2001:db8::1 0x48 )', True),
    ('bgp-prefix-sid-srv6 ( l2-service 2001:db8::1 0x48 )', True),
    ('bgp-prefix-sid-srv6 ( l3-service 2001:db8::1 0x48 [ 64, 24, 16, 0, 16, 64 ] )', True),
    ('bgp-prefix-sid-srv6 ( l4-service 2001:db8::1 )', False),
    ('bgp-prefix-sid-srv6 l3-service 2001:db8::1', False),
    ('bgp-prefix-sid-srv6 ( l3-service 2001:db8::1 0x48 [ 64, 24 ] )', False),
    # configuration only
    ('name a-route', True),
    ('split /25', True),
    ('split /24', True),
    ('split /23', False),  # shorter than the prefix: no more specific
    ('split 25', False),
    ('split /x', False),
    ('watchdog dog', True),
    ('watchdog withdraw', False),
    ('watchdog ANNOUNCE', False),
    ('withdraw', True),
    ('unknown 1', False),
]

ROUTE_DOCUMENTS_BODY: list[tuple[str, bool]] = [
    *(
        (f'static {{ route 10.0.0.0/24 {route} }}', True)
        for rd in ('rd 65000:1', 'rd 10.0.0.1:1', 'rd 4200000000:1', 'route-distinguisher 65000:1')
        for route in (f'next-hop 10.0.0.1 {rd} label 5;', f'{{ next-hop 10.0.0.1; {rd}; label 5; }}')
    ),
    ('static { route 10.0.0.0/24 next-hop 10.0.0.2; route 10.0.1.0/24 next-hop 10.0.0.2; }', True),
    ('static { route 10.0.0.0/24 next-hop 10.0.0.2; } static { route 10.0.1.0/24 next-hop 10.0.0.2; }', True),
    ('static { route 10.0.0.0/24; }', False),  # no next-hop, as every route but a flow needs
    ('static { route 10.0.0.1 next-hop 10.0.0.2; }', True),
    ('static { route 10.0.0.1/24 next-hop 10.0.0.2; }', False),  # host bits
    ('static { route 10.0.0.0/x next-hop 10.0.0.2; }', False),  # a mask which is no number was a host route
    ('static { route 10.0.0.0/24/8 next-hop 10.0.0.2; }', False),
    ('static { route nothing next-hop 10.0.0.2; }', False),
    ('static { route 2001:db8::/32 next-hop self; }', False),  # an IPv4 session
    ('static { route 2001:db8::/32 next-hop 2001:db8::1; }', True),
    ('family { ipv6 unicast; } static { route 10.0.0.0/24 next-hop 10.0.0.2; }', False),  # not negotiated
    ('family { ipv6 unicast; } static { route 10.0.0.0/24 next-hop 10.0.0.2 label 5; }', False),
    ('static { route 10.0.0.0/24 next-hop 10.0.0.2 name rd; }', True),
    ('static { route 10.0.0.0/24 next-hop 10.0.0.2 name label; }', True),
    ('static { route 10.0.0.0/24 next-hop 10.0.0.2 rd 1:1 label 5; }', True),
    ('static { route 10.0.0.0/24 next-hop 10.0.0.2 split /26 community 1:1; }', True),
    ('static { route 10.0.0.0/24 { next-hop 10.0.0.2; rd 1:1; label [ 5 6 ]; } }', True),
    ('static { route 10.0.0.0/24 { } }', False),
    ('static { route 10.0.0.0/24 { next-hop self; } }', True),
    ('static { route 2001:db8::/32 { next-hop self; } }', False),
    ('static { route { next-hop 10.0.0.2; } }', False),
    ('static { route 10.0.0.0/24 { split /25; } route 10.0.1.0/24 next-hop 10.0.0.2; }', False),
    ('static { route 10.0.0.0/24 { split /25; next-hop 10.0.0.2; } route 10.0.1.0/24 next-hop 10.0.0.2; }', True),
    ('static { attributes next-hop 10.0.0.2 nlri 10.0.0.0/24 10.0.1.0/24; }', True),
    ('static { attribute next-hop 10.0.0.2 nlri 10.0.0.0/24; }', True),
    ('static { attributes next-hop 10.0.0.2 origin igp; }', True),
    ('static { attributes next-hop self nlri 10.0.0.0/24; }', True),
    ('static { attributes next-hop 10.0.0.2 rd 1:1 nlri 10.0.0.0/24; }', False),
    ('static { attributes next-hop 10.0.0.2 rd 1:1 label 5 nlri 10.0.0.0/24; }', True),
    ('static { attributes nlri 10.0.0.0/24; }', False),
    ('static { attributes nlri; }', True),
    ('static { attributes next-hop 10.0.0.2 nlri nothing; }', False),
    ('static { attributes nothing 1 nlri 10.0.0.0/24; }', False),
    ('static { origin igp; }', False),
    ('static { unknown { } }', False),
    ('static { route 10.0.0.0/24 next-hop 10.0.0.2 atomic-aggregate extra; }', False),
    ('static { route 10.0.0.0/24 { next-hop 10.0.0.2; atomic-aggregate extra; } }', False),
]

# every static value tried in each announce family, compared only: which ones a family
# takes differs, and is what the comparison with the legacy parser finds out
ANNOUNCE_FAMILIES: dict[str, tuple[str, ...]] = {
    'ipv4': ('unicast', 'multicast', 'nlri-mpls', 'mpls-vpn'),
    'ipv6': ('unicast', 'multicast', 'nlri-mpls', 'mpls-vpn'),
}
ANNOUNCE_PREFIX = {'ipv4': '10.0.0.0/24', 'ipv6': '2001:db8::/48'}
ANNOUNCE_NEXTHOP = {'ipv4': '10.0.0.1', 'ipv6': '2001:db8::1'}

# (address family, family, what follows the family keyword, whether the legacy parser accepts it)
ANNOUNCE_FORMS: list[tuple[str, str, str, bool]] = [
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop 10.0.0.1', True),
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop self', True),
    ('ipv4', 'unicast', '10.0.0.0/24', False),
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop 10.0.0.1 med 4294967295', True),
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop 10.0.0.1 med 4294967296', False),
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop 10.0.0.1 local-preference 4294967296', False),
    # refused until 5.0's commands were checked against this tree (plan/done-old-commands.md)
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop 10.0.0.1 name x', True),
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop 10.0.0.1 path-information 1', True),
    ('ipv4', 'unicast', '10.0.0.0/24 next-hop 10.0.0.1 label 5', False),
    # a prefix of the other family is refused: it was taken, as a route of the block's family
    ('ipv4', 'unicast', '2001:db8::/48 next-hop 10.0.0.1', False),
    ('ipv4', 'unicast', 'nothing next-hop 10.0.0.1', False),
    ('ipv4', 'multicast', '224.0.0.0/24 next-hop 10.0.0.1', True),
    ('ipv4', 'multicast', '224.0.0.0/24 next-hop 10.0.0.1 path-information 1.2.3.4', False),
    ('ipv4', 'nlri-mpls', '10.0.0.0/24 next-hop 10.0.0.1 label 5', True),
    ('ipv4', 'nlri-mpls', '10.0.0.0/24 next-hop 10.0.0.1', False),
    ('ipv4', 'nlri-mpls', '10.0.0.0/24 label 5', False),
    ('ipv4', 'nlri-mpls', '10.0.0.0/24 next-hop 10.0.0.1 rd 1:1', False),
    ('ipv4', 'mpls-vpn', '10.0.0.0/24 next-hop 10.0.0.1 rd 1:1 label 5', True),
    ('ipv4', 'mpls-vpn', '10.0.0.0/24 next-hop 10.0.0.1', False),
    ('ipv4', 'mpls-vpn', '10.0.0.0/24 next-hop 10.0.0.1 label 5', False),
    ('ipv4', 'mpls-vpn', '10.0.0.0/24 next-hop 10.0.0.1 rd 1:1', False),
    ('ipv4', 'mpls-vpn', '10.0.0.0/24 next-hop 10.0.0.1 rd x', False),
    ('ipv4', 'labeled-unicast', '10.0.0.0/24 next-hop 10.0.0.1 label 5', False),
    ('ipv6', 'unicast', '2001:db8::/48 next-hop 2001:db8::1', True),
    ('ipv6', 'unicast', '2001:db8::/48 next-hop self', False),  # IPv4 self, and an IPv4 session
    ('ipv6', 'unicast', '10.0.0.0/24 next-hop 2001:db8::1', False),  # a prefix of the other family
    ('ipv6', 'multicast', 'nothing next-hop 2001:db8::1', False),
    ('ipv6', 'multicast', 'ff00::/8 next-hop 2001:db8::1', True),
    ('ipv6', 'nlri-mpls', '2001:db8::/48 next-hop 2001:db8::1 label 5', True),
    ('ipv6', 'nlri-mpls', '2001:db8::/48 next-hop 2001:db8::1 label x', False),
    ('ipv6', 'mpls-vpn', '2001:db8::/48 next-hop 2001:db8::1 rd x', False),
    ('ipv6', 'unicast', '2001:db8::/48 next-hop 2001:db8::1 name x', True),
    ('ipv6', 'mpls-vpn', '2001:db8::/48 next-hop 2001:db8::1 rd 1:1 label 5', True),
    ('ipv6', 'labeled-unicast', '2001:db8::/48 next-hop 2001:db8::1 label 5', False),
]

# rtc is only negotiated when asked for, the documents do
RTC_FORMS: list[tuple[str, bool]] = [
    ('origin-as 65001 route-target 65001:100 next-hop self', True),
    ('origin-as 65001 route-target target:65001:100 next-hop 10.0.0.1', True),
    ('origin-as 65001 route-target 10.0.0.1:100 next-hop self', True),
    ('default next-hop self', True),
    ('default next-hop self origin igp community 1:1', True),
    ('default origin-as 65001 next-hop self', False),
    ('origin-as 65001 next-hop self', False),
    ('route-target 65001:100 next-hop self', False),
    ('origin-as x route-target 65001:100', False),
    ('origin-as 65001 route-target 1:2:3', False),
    ('origin-as 65001 route-target origin:1:1', False),
    ('default next-hop self split /25', False),
    ('default next-hop self name x', False),
    ('default next-hop nowhere', False),
]

# an IPv6 /32 route on an IPv4 /32 neighbor: every NetMask of one length was one object,
# and the IPv6 prefix made the neighbor's /32 count 2**96 addresses (tests/unit/test_netmask_family.py)
NETMASK_DOCUMENT_BODY = 'announce { ipv6 { unicast 2001:db8::/32 next-hop 2001:db8::1; } }'
