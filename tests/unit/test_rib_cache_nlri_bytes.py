"""A route announced again with other bytes in its NLRI is sent, the same one is not.

The key of a route in the RIB leaves out what its NLRI only carries: the labels of a
labelled or VPN route (RFC 8277), and the TEID, QFI and addresses of a MUP Type 1 ST route.
The check for a route the peer already has compared that key, the attributes and the next
hop, so a new label or a new TEID was taken for a route already sent, and never sent.
"""

from __future__ import annotations

import pytest

from exabgp.configuration.setup import create_minimal_configuration
from exabgp.reactor.api import API
from exabgp.rib import RIB
from exabgp.rib.outgoing import OutgoingRIB

T1ST = 'mup mup-t1st 192.168.0.2/32 rd 100:100 teid {} qfi {} endpoint {}{} next-hop 10.0.0.2'
LABELLED = 'nlri-mpls 10.0.0.0/24 next-hop 1.2.3.4 label {}'
VPN = 'mpls-vpn 10.0.0.0/24 next-hop 1.2.3.4 rd 65000:1 label {}'
FIRST_T1ST = T1ST.format(1, 9, '10.0.0.1', '')

CHANGED = {
    'mup teid': ('ipv4 mup', FIRST_T1ST, T1ST.format(2, 9, '10.0.0.1', '')),
    'mup qfi': ('ipv4 mup', FIRST_T1ST, T1ST.format(1, 5, '10.0.0.1', '')),
    'mup endpoint': ('ipv4 mup', FIRST_T1ST, T1ST.format(1, 9, '10.0.0.9', '')),
    'mup source': ('ipv4 mup', FIRST_T1ST, T1ST.format(1, 9, '10.0.0.1', ' source 10.0.0.7')),
    'nlri-mpls label': ('ipv4 nlri-mpls', LABELLED.format(100), LABELLED.format(200)),
    'nlri-mpls inner label': ('ipv4 nlri-mpls', LABELLED.format('[100 200]'), LABELLED.format('[100 300]')),
    'mpls-vpn label': ('ipv4 mpls-vpn', VPN.format(100), VPN.format(200)),
}


@pytest.fixture(autouse=True)
def isolated_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


class Announcer:
    """An API helper announcing to one neighbor, and what the neighbor is then sent."""

    def __init__(self, family: str) -> None:
        self.api = API(None)
        self.api.configuration = create_minimal_configuration(families=family)
        (self.neighbor,) = self.api.configuration.neighbors.values()

    @property
    def rib(self) -> OutgoingRIB:
        outgoing: OutgoingRIB = self.neighbor.rib.outgoing
        return outgoing

    def announce(self, line: str) -> list[str]:
        (route,) = self.api.api_announce_v4(f'announce ipv4 {line}')
        self.rib.add_to_rib(self.neighbor.resolve_self(route))
        return [str(routed.nlri) for update in self.rib.updates(False) for routed in update.announces]


@pytest.mark.parametrize('family,first,second', CHANGED.values(), ids=CHANGED.keys())
def test_a_route_with_new_nlri_bytes_is_sent(family: str, first: str, second: str) -> None:
    helper = Announcer(family)
    (before,) = helper.announce(first)
    (after,) = helper.announce(second)
    assert after != before
    # it replaced the route, rather than sit next to it
    assert [str(route.nlri) for route in helper.rib.cached_routes()] == [after]


@pytest.mark.parametrize('family,first,second', CHANGED.values(), ids=CHANGED.keys())
def test_the_same_route_again_is_not_sent(family: str, first: str, second: str) -> None:
    helper = Announcer(family)
    for line in (first, second):
        assert len(helper.announce(line)) == 1
        assert helper.announce(line) == []


def test_an_unlabelled_route_again_is_not_sent() -> None:
    helper = Announcer('ipv4 unicast')
    line = 'unicast 10.0.0.0/24 next-hop 1.2.3.4'
    assert len(helper.announce(line)) == 1
    assert helper.announce(line) == []
