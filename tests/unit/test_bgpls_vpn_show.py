"""`rib show in` names a BGP-LS VPN route `bgp-ls bgp-ls`, as it always has.

The route is filed under bgp-ls-vpn (SAFI 72) since it is decoded with the SAFI it arrived on.
What a helper reads has to stay what it was, as it does in the UPDATE events.
"""

from __future__ import annotations

from collections.abc import Iterator
from struct import pack

import pytest

from exabgp.bgp.message.action import Action
from exabgp.bgp.message.update.attribute import AttributeCollection
from exabgp.bgp.message.update.nlri.nlri import NLRI
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IPv4
from exabgp.rib.route import Route
from tests import negotiation
from tests.api_daemon import CONFIGURATION, FIRST, Daemon, answer

RD = bytes([0, 1, 10, 0, 0, 1, 0, 7])


def tlv(kind: int, value: bytes) -> bytes:
    return pack('!HH', kind, len(value)) + value


@pytest.fixture(params=['json', 'text'])
def daemon(request: pytest.FixtureRequest) -> Iterator[Daemon]:
    configuration = CONFIGURATION.replace('l2vpn vpls;', 'l2vpn vpls; bgp-ls bgp-ls-vpn;')
    created = Daemon(configuration, encoder=request.param)
    yield created
    created.close()


def test_show_in_names_bgp_ls_for_the_vpn_safi(daemon: Daemon) -> None:
    wire = tlv(1, RD + bytes([1]) + bytes(8) + tlv(256, tlv(512, pack('!L', 1))))
    nlri, _ = NLRI.unpack_nlri(AFI.bgpls, SAFI.bgp_ls_vpn, wire, Action.ANNOUNCE, False, negotiation.negotiated())
    assert nlri.family().afi_safi() == (AFI.bgpls, SAFI.bgp_ls_vpn)
    route = Route(nlri, AttributeCollection(), IPv4.from_string('10.0.0.1'))
    daemon.neighbor(FIRST).rib.incoming.update_cache(route)

    lines = daemon.send('rib show in')

    if lines[0].startswith(f'{FIRST} '):
        assert lines[0].startswith(f'{FIRST} bgp-ls bgp-ls ')
    else:
        ((shown,),) = [peer[FIRST]['routes'] for peer in answer(lines)]
        assert shown['family'] == 'bgp-ls bgp-ls'
    assert lines[-1] == 'done'
