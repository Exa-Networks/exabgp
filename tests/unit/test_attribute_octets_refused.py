"""What can not be put on the wire as it is written is refused where it is read.

Each was accepted. A flag of two octets raised at every send and reset the session, for
ever; an extended community of another size than eight octets shifted the ones after it.
"""

from __future__ import annotations

import pytest

from exabgp.configuration.configuration import Configuration

ROUTE = 'route 10.0.0.0/24 next-hop 192.0.2.2'


def refusal(route: str) -> str:
    """Why the configuration is refused, or nothing."""
    text = (
        'neighbor 192.0.2.1 { router-id 1.1.1.1; local-address 192.0.2.2; local-as 1; peer-as 2; '
        f'static {{ {route}; }} }}'
    )
    configuration = Configuration([text], text=True)
    return '' if configuration.reload() else str(configuration.error)


def test_an_attribute_flag_is_one_octet() -> None:
    assert "'0x1c0' is not a valid attribute flag" in refusal(f'{ROUTE} attribute [ 0x99 0x1c0 0x00 ]')
    assert refusal(f'{ROUTE} attribute [ 0x99 0xc0 0x00 ]') == ''


@pytest.mark.parametrize('name', ['copy-to-nexthop-ietf', 'redirect-to-nexthop-ietf'])
def test_an_ipv6_address_is_no_extended_community(name: str) -> None:
    beside = '0x00020001000000010000'  # with it, the size of the whole is a multiple of eight again
    assert 'takes an IPv4 address' in refusal(f'{ROUTE} extended-community [ {name} 2001:db8::1 {beside} {beside} ]')
    assert 'takes an IPv4 address' in refusal(f'{ROUTE} extended-community {name} 2001:db8::1')
    assert refusal(f'{ROUTE} extended-community [ {name} 192.0.2.9 ]') == ''


def test_a_short_extended_community_is_refused() -> None:
    assert 'it is 8 octets' in refusal(f'{ROUTE} extended-community [ 0x00020001 0x00000001 ]')
    assert refusal(f'{ROUTE} extended-community 0x')
    assert refusal(f'{ROUTE} extended-community [ 0x0002000100000001 ]') == ''
