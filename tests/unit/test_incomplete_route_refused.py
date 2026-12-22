"""A route which can never be sent is refused where it is given, by the configuration and by the API.

It was loaded, or answered done. Its UPDATE then raised at every send, and the session was
reset, and reset again, for ever: with it went every other route of the neighbor.
"""

from __future__ import annotations

import pytest

from exabgp.bgp.message.update.collection import validate_announce_nlri
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.ip import IP

NO_NEXTHOP = [
    ('ipv4 unicast', 'static { route 10.0.0.0/24 med 1; }'),
    ('ipv4 unicast', 'static { route 10.0.0.0/24 { med 1; } }'),
    ('ipv4 multicast', 'announce { ipv4 { multicast 224.0.0.0/24; } }'),
    ('ipv4 nlri-mpls', 'static { route 10.0.0.0/24 label 5; }'),
    ('ipv4 mpls-vpn', 'static { route 10.0.0.0/24 rd 1:1 label 5; }'),
    ('ipv4 mup', 'announce { ipv4 { mup mup-isd 10.0.1.0/24 rd 100:100; } }'),
    ('ipv4 rtc', 'static { rtc default; }'),
]
# a route held back has a next-hop too: it is sent once its watchdog is announced
HELD_BACK = [
    ('ipv4 unicast', 'static { route 10.0.0.0/24 withdraw; }'),
    ('ipv4 unicast', 'static { route 10.0.0.0/24 { watchdog dog; withdraw; } }'),
]
NO_LABEL = [
    ('ipv4 mpls-vpn', 'static { route 10.0.0.0/24 { rd 1:1; next-hop 192.0.2.9; } }'),
    ('ipv4 nlri-mpls', 'announce { ipv4 { nlri-mpls 10.0.0.0/24 next-hop 192.0.2.9; } }'),
]
WHOLE = [
    ('ipv4 unicast', 'static { attributes origin igp; }'),  # announces no route at all
    ('ipv4 mpls-vpn', 'static { route 10.0.0.0/24 rd 1:1 label 5 next-hop self; }'),
    ('ipv4 flow', 'flow { route x { match { source 10.0.0.1/32; } then { discard; } } }'),
]


def loaded(family: str, body: str) -> Configuration:
    text = (
        'neighbor 192.0.2.1 { router-id 1.1.1.1; local-address 192.0.2.2; local-as 1; peer-as 2; '
        f'family {{ {family}; }} {body} }}'
    )
    configuration = Configuration([text], text=True)
    configuration.reload()
    return configuration


@pytest.mark.parametrize(('family', 'body'), NO_NEXTHOP + HELD_BACK)
def test_a_route_with_no_next_hop_is_refused(family: str, body: str) -> None:
    configuration = loaded(family, body)
    assert not configuration.neighbors
    assert 'announce requires nexthop' in str(configuration.error)


@pytest.mark.parametrize(('family', 'body'), NO_LABEL)
def test_a_labelled_route_with_no_label_is_refused(family: str, body: str) -> None:
    configuration = loaded(family, body)
    assert not configuration.neighbors
    assert 'announce requires labels' in str(configuration.error)


@pytest.mark.parametrize(('family', 'body'), WHOLE)
def test_a_whole_route_is_loaded(family: str, body: str) -> None:
    ((neighbor),) = loaded(family, body).neighbors.values()
    assert len(neighbor.routes) == 1


def test_the_api_refuses_what_the_encoder_can_not_send() -> None:
    """Only unicast and multicast were asked for a next-hop, the others were answered done."""
    configuration = loaded('ipv4 mpls-vpn', '')
    (route,) = configuration.parse_route_text('route 10.0.0.0/24 rd 1:1 label 5')
    assert 'requires nexthop' in str(validate_announce_nlri(route.nlri, route.nexthop))
    assert validate_announce_nlri(route.nlri, IP.from_string('192.0.2.9')) is None


def test_a_next_hop_given_as_octets_only_is_named() -> None:
    """The reason is that of the attribute, not that there is no next-hop."""
    octets = 'attribute [ 0x03 0x40 0x01020304 ]'
    assert 'attribute 0x03 only' in str(loaded('ipv4 unicast', f'static {{ route 10.0.0.0/24 {octets}; }}').error)
