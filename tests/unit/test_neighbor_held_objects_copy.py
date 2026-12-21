"""A neighbor could not be deep-copied, in the mypyc build, when it held some objects to send.

copy rebuilds an object by calling its class with no argument. Plain Python does not mind, a
class compiled by mypyc runs __init__, which refuses. The prefixes of a flow route and the
OPERATIONAL and ROUTE-REFRESH messages had no copy of their own, so:

- `configuration validate` ended in a TypeError on a neighbor with an `operational` section
- a connection to a neighbor which is a range, which is given a copy of it, did too, when the
  range had such a message, or the withdrawal of a flow route, waiting

`as_compiled` makes copy as strict in plain Python as it is there, so these tests find a class
which lacks a copy without a mypyc build. The compiled stage of qa/bin/test_everything runs
them on one as well.
"""

from __future__ import annotations

import copy
import inspect
from collections.abc import Iterator
from typing import Any, cast

import pytest

from exabgp.bgp.message.open.capability.negotiated import Negotiated
from exabgp.bgp.message.operational import Advisory
from exabgp.bgp.message.refresh import RouteRefresh
from exabgp.bgp.message.update.nlri.flow import (
    Flow,
    Flow4Destination,
    Flow4Source,
    Flow6Destination,
    Flow6Source,
)
from exabgp.bgp.neighbor import Neighbor
from exabgp.configuration.check import check_generation
from exabgp.configuration.configuration import Configuration
from exabgp.protocol.family import AFI, SAFI
from exabgp.protocol.ip import IP
from exabgp.rib import RIB

CONFIGURATION = """neighbor {peer} {{
    router-id 192.0.2.2;
    local-address 192.0.2.2;
    local-as 65001;
    peer-as 65002;
    {passive}
    capability {{ operational; route-refresh; }}
    family {{ ipv4 unicast; ipv4 flow; ipv6 flow; }}
    {body}
}}"""

OPERATIONAL = """operational {
    asm afi ipv4 safi unicast advisory "peering, noc@example.com";
    rpcq afi ipv4 safi unicast sequence 1;
}"""

FLOWS = """flow {
    route four { match { source 10.0.0.0/24; destination 10.0.1.0/24; } then { discard; } }
    route six { match { source 2001:db8::/32/0; destination 2001:db8:1::/64/32; } then { discard; } }
}"""


@pytest.fixture(autouse=True)
def isolated_ribs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RIB, '_cache', {})


@pytest.fixture(autouse=True)
def as_compiled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """copy's generic path refuses what a compiled class refuses: an __init__ short of an argument."""
    generic = cast(Any, copy)._reconstruct

    def strict(x: Any, memo: Any, func: Any, args: tuple[Any, ...], *rest: Any, **named: Any) -> Any:
        klass = type(x)
        # an object with a __reduce__ of its own gives the arguments, copyreg.__newobj__ has none
        if klass.__module__.startswith('exabgp.') and func.__name__ == '__newobj__' and args == (klass,):
            try:
                signature = inspect.signature(klass.__init__)
            except ValueError:  # compiled, and so as strict by itself
                signature = None
            if signature is not None:
                signature.bind(x)  # the TypeError of a call which misses an argument
        return generic(x, memo, func, args, *rest, **named)

    monkeypatch.setattr(copy, '_reconstruct', strict)
    yield


def configured(body: str, peer: str = '192.0.2.1', passive: str = '') -> dict[str, Neighbor]:
    configuration = Configuration([CONFIGURATION.format(peer=peer, passive=passive, body=body)], text=True)
    assert configuration.reload(), str(configuration.error)
    return configuration.neighbors


@pytest.mark.parametrize(
    'prefix',
    [
        Flow4Destination.make_prefix4(IP.pton('10.0.1.0'), 24),
        Flow4Source.make_prefix4(IP.pton('10.0.0.0'), 23),
        Flow6Destination.make_prefix6(IP.pton('2001:db8:1::'), 64, 32),
        Flow6Source.make_prefix6(IP.pton('2001:db8::'), 32, 0),
    ],
    ids=['destination-ipv4', 'source-ipv4', 'destination-ipv6', 'source-ipv6'],
)
def test_the_prefix_of_a_flow_is_copied(prefix: Any) -> None:
    for copied in (copy.copy(prefix), copy.deepcopy(prefix)):
        assert copied is not prefix
        assert type(copied) is type(prefix)
        assert bytes(copied.pack()) == bytes(prefix.pack())
        assert str(copied) == str(prefix)


def test_a_flow_with_prefixes_is_deep_copied() -> None:
    (neighbor,) = configured(FLOWS).values()
    assert len(neighbor.routes) == 2

    for route in neighbor.routes:
        copied = copy.deepcopy(route.nlri)
        assert copied is not route.nlri
        assert copied == route.nlri
        assert str(copied) == str(route.nlri)
        assert bytes(copied.pack_nlri(Negotiated.UNSET)) == bytes(route.nlri.pack_nlri(Negotiated.UNSET))


def test_the_same_prefix_held_twice_is_one_in_the_copy() -> None:
    prefix = Flow4Source.make_prefix4(IP.pton('10.0.0.0'), 24)

    first, second = copy.deepcopy([prefix, prefix])

    assert first is second


@pytest.mark.parametrize(
    'message',
    [
        Advisory.ASM.make_advisory(AFI.ipv4, SAFI.unicast, b'hello'),
        RouteRefresh.make_route_refresh(AFI.ipv4, SAFI.unicast),
    ],
    ids=['operational', 'route-refresh'],
)
def test_a_message_waiting_to_be_sent_is_its_own_copy(message: Any) -> None:
    assert copy.copy(message) is message
    assert copy.deepcopy(message) is message


def test_a_neighbor_with_an_operational_section_validates() -> None:
    neighbors = configured(OPERATIONAL)
    (neighbor,) = neighbors.values()
    assert neighbor.asm and neighbor.messages, 'nothing is waiting, so this tests nothing'

    assert check_generation(neighbors)


def test_a_range_is_copied_with_what_it_has_to_send() -> None:
    (template,) = configured(f'{OPERATIONAL} {FLOWS}', peer='192.0.2.0/30', passive='passive;').values()
    assert template.range_size > 1
    template.refresh.append(RouteRefresh.make_route_refresh(AFI.ipv4, SAFI.unicast))
    for route in template.routes:
        template.rib.outgoing.del_from_rib(route)

    neighbor = copy.deepcopy(template)

    assert list(neighbor.messages) == list(template.messages)
    assert list(neighbor.refresh) == list(template.refresh)
    sent = [
        [str(nlri) for update in each.rib.outgoing.updates(False) for nlri in update.withdraws]
        for each in (neighbor, template)
    ]
    assert len(sent[0]) == 2 and sent[0] == sent[1]


def test_a_flow_added_to_the_copy_is_not_in_the_original() -> None:
    original = Flow.make_flow()
    assert original.add(Flow4Destination.make_prefix4(IP.pton('10.0.1.0'), 24))
    copied = copy.deepcopy(original)

    assert copied.add(Flow4Source.make_prefix4(IP.pton('10.0.0.0'), 24))

    assert copied != original
    assert 'source' not in str(original)
