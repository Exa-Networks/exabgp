"""The routes commands: routes by index.

    peer <selector> routes [<afi> [<safi>]] list
    peer <selector> routes add <route>
    peer <selector> routes remove <route>
    peer <selector> routes remove index <hex>

Each runs on a real Reactor (tests/api_daemon.py) with two neighbors, of which only the first
carries ipv6. The answer is JSON, and like every other answer it ends with done, or with
error when the command did not do what it was asked.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from tests.api_daemon import FIRST, HELPER, SECOND, Daemon, answer, failed
from tests.negotiation import needs_replaceable_methods


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    yield created
    created.close()


def index(daemon: Daemon, address: str, prefix: str) -> str:
    """The index of a route the outgoing RIB of a neighbor holds, as the API writes it."""
    for route in daemon.neighbor(address).rib.outgoing.cached_routes(None):
        if str(route.nlri) == prefix:
            return route.index().hex()
    raise AssertionError(f'{prefix} is not in the RIB of {address}')


# ============================================================================== list


def test_list_of_nothing(daemon: Daemon) -> None:
    assert daemon.send('peer * routes list') == ['[]', 'done']


def test_list_gives_each_route_of_each_neighbor_with_its_index(daemon: Daemon) -> None:
    daemon.send('peer * announce route 10.0.0.0/24 next-hop 1.2.3.4')
    daemon.send(f'peer {FIRST} announce route 2001:db8::/32 next-hop 2001:db8::1')
    lines = daemon.send('peer * routes list')
    (listed,) = answer(lines)
    assert sorted(listed, key=lambda entry: (entry['neighbor'], entry['route'])) == [
        {
            'index': index(daemon, FIRST, '10.0.0.0/24'),
            'route': '10.0.0.0/24 next-hop 1.2.3.4',
            'neighbor': daemon.key(FIRST),
        },
        {
            'index': index(daemon, FIRST, '2001:db8::/32'),
            'route': '2001:db8::/32 next-hop 2001:db8::1',
            'neighbor': daemon.key(FIRST),
        },
        {
            'index': index(daemon, SECOND, '10.0.0.0/24'),
            'route': '10.0.0.0/24 next-hop 1.2.3.4',
            'neighbor': daemon.key(SECOND),
        },
    ]
    assert lines[-1] == 'done'


def test_list_of_the_neighbor_named(daemon: Daemon) -> None:
    daemon.send('peer * announce route 10.0.0.0/24 next-hop 1.2.3.4')
    ((listed,),) = answer(daemon.send(f'peer {SECOND} routes list'))
    assert listed['neighbor'] == daemon.key(SECOND)


@pytest.mark.parametrize(
    ('family', 'routes'),
    [
        ('ipv6', ['2001:db8::/32 next-hop 2001:db8::1']),
        ('ipv4', ['10.0.0.0/24 next-hop 1.2.3.4']),
        ('ipv4 unicast', ['10.0.0.0/24 next-hop 1.2.3.4']),
        ('ipv4 flow', []),
    ],
)
def test_list_of_one_family(daemon: Daemon, family: str, routes: list[str]) -> None:
    daemon.send(f'peer {FIRST} announce route 10.0.0.0/24 next-hop 1.2.3.4')
    daemon.send(f'peer {FIRST} announce route 2001:db8::/32 next-hop 2001:db8::1')
    (listed,) = answer(daemon.send(f'peer {FIRST} routes {family} list'))
    assert [entry['route'] for entry in listed] == routes


# =============================================================================== add


def test_add_announces_the_route_and_answers_its_index(daemon: Daemon) -> None:
    lines = daemon.send(f'peer {SECOND} routes add route 10.0.0.0/24 next-hop 1.2.3.4')
    assert answer(lines) == [
        {'index': index(daemon, SECOND, '10.0.0.0/24'), 'route': '10.0.0.0/24 next-hop 1.2.3.4', 'success': True}
    ]
    assert lines[-1] == 'done'
    assert daemon.announced(SECOND) == ['10.0.0.0/24']
    assert daemon.announced(FIRST) == []
    # owned by the helper, so withdrawn when it exits
    assert [str(route.nlri) for route in daemon.neighbor(SECOND).rib.outgoing.owned(HELPER)] == ['10.0.0.0/24']


def test_add_of_several_routes_answers_each(daemon: Daemon) -> None:
    lines = daemon.send('peer * routes add attributes next-hop 1.2.3.4 nlri 10.7.0.0/24 10.8.0.0/24')
    (added,) = answer(lines)
    assert [(entry['route'], entry['success']) for entry in added] == [
        ('10.7.0.0/24 next-hop 1.2.3.4', True),
        ('10.8.0.0/24 next-hop 1.2.3.4', True),
    ]
    assert lines[-1] == 'done'
    assert daemon.announced(SECOND) == ['10.7.0.0/24', '10.8.0.0/24']


def test_add_of_a_route_which_can_not_be_sent_says_why(daemon: Daemon) -> None:
    lines = daemon.send('peer * routes add route 10.0.0.0/24')
    assert answer(lines) == [
        {'route': '10.0.0.0/24', 'success': False, 'error': 'announce requires nexthop: 10.0.0.0/24'}
    ]
    assert lines[-1] == 'error'
    assert daemon.announced(FIRST) == []


def test_add_of_a_route_no_neighbor_named_carries(daemon: Daemon) -> None:
    lines = daemon.send(f'peer {SECOND} routes add route 2001:db8::/32 next-hop 2001:db8::1')
    ((added,),) = [answer(lines)]
    assert added['success'] is False
    assert lines[-1] == 'error'
    assert daemon.announced(SECOND) == []


@pytest.mark.parametrize(
    ('command', 'reason'),
    [
        ('peer * routes add', 'routes add requires route specification'),
        ('peer * routes add garbage', 'Could not parse route: garbage'),
    ],
)
def test_add_refuses_what_is_not_a_route(daemon: Daemon, command: str, reason: str) -> None:
    assert daemon.send(command) == [failed(reason), 'error']
    assert daemon.announced(FIRST) == []


# ============================================================================ remove


def test_remove_by_route(daemon: Daemon) -> None:
    daemon.send('peer * routes add route 10.0.0.0/24 next-hop 1.2.3.4')
    removed = index(daemon, FIRST, '10.0.0.0/24')
    lines = daemon.send(f'peer {FIRST} routes remove route 10.0.0.0/24')
    assert answer(lines) == [{'removed': True, 'route': '10.0.0.0/24', 'index': removed}]
    assert lines[-1] == 'done'
    assert daemon.announced(FIRST) == []
    assert daemon.announced(SECOND) == ['10.0.0.0/24']


def test_remove_by_index(daemon: Daemon) -> None:
    (added,) = answer(daemon.send('peer * routes add route 10.0.0.0/24 next-hop 1.2.3.4'))
    lines = daemon.send(f'peer * routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': True, 'index': added['index']}]
    assert lines[-1] == 'done'
    assert daemon.announced(FIRST) == []
    assert daemon.announced(SECOND) == []


def test_remove_by_index_one_peer_at_a_time(daemon: Daemon) -> None:
    (added,) = answer(daemon.send('peer * routes add route 10.0.0.0/24 next-hop 1.2.3.4'))
    lines = daemon.send(f'peer {FIRST} routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': True, 'index': added['index']}]
    assert lines[-1] == 'done'
    assert daemon.announced(FIRST) == []
    assert daemon.announced(SECOND) == ['10.0.0.0/24']

    lines = daemon.send(f'peer {SECOND} routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': True, 'index': added['index']}]
    assert lines[-1] == 'done'
    assert daemon.announced(SECOND) == []
    assert daemon.reactor.configuration.get_route(bytes.fromhex(added['index'])) is None


def test_remove_by_route_releases_indexed_entry(daemon: Daemon) -> None:
    (added,) = answer(daemon.send(f'peer {FIRST} routes add route 10.9.0.0/24 next-hop 1.2.3.4'))
    lines = daemon.send(f'peer {FIRST} routes remove route 10.9.0.0/24')
    assert answer(lines) == [{'removed': True, 'route': '10.9.0.0/24', 'index': added['index']}]
    assert lines[-1] == 'done'
    assert daemon.announced(FIRST) == []
    assert daemon.reactor.configuration.get_route(bytes.fromhex(added['index'])) is None


def test_helper_exit_releases_indexed_route(daemon: Daemon) -> None:
    (added,) = answer(daemon.send('peer * routes add route 10.9.1.0/24 next-hop 1.2.3.4'))
    raw_index = bytes.fromhex(added['index'])
    assert daemon.reactor.configuration.get_route(raw_index) is not None

    daemon.reactor._withdraw_helper_routes(HELPER)
    asyncio.run(daemon._run_scheduled())

    assert daemon.announced(FIRST) == []
    assert daemon.announced(SECOND) == []
    assert daemon.reactor.configuration.get_route(raw_index) is None
    assert daemon.reactor.configuration._route_peers == {}


@pytest.mark.asyncio
async def test_the_reset_of_a_respawned_helper_leaves_its_predecessor_withdrawn(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`session reset` drops what its helper has scheduled. The withdrawal of the routes of the
    helper before it had the same name, and went with it: they stayed announced, owned by no one."""
    needs_replaceable_methods()

    async def no_peer_to_run() -> bool:
        return False

    reactor = daemon.reactor
    monkeypatch.setattr(reactor, '_run_async_peers', no_peer_to_run)
    line = 'peer * announce route 10.9.8.0/24 next-hop 1.2.3.4'
    reactor.processes._command_queue.append((HELPER, line))
    await reactor._pass()
    assert daemon.announced(FIRST) == ['10.9.8.0/24']

    # read in the same pass: the end of the helper, and the first lines of its successor
    kept = 'peer * announce route 10.9.9.0/24 next-hop 1.2.3.4'
    for command in (reactor.processes.EXITED, 'session reset', kept):
        reactor.processes._command_queue.append((HELPER, command))
    await reactor._pass()
    assert daemon.announced(FIRST) == ['10.9.9.0/24']
    assert daemon.announced(SECOND) == ['10.9.9.0/24']


def test_peer_delete_releases_indexed_route(daemon: Daemon) -> None:
    (added,) = answer(daemon.send('peer * routes add route 10.9.2.0/24 next-hop 1.2.3.4'))
    raw_index = bytes.fromhex(added['index'])
    route = daemon.reactor.configuration.get_route(raw_index)
    assert route is not None
    assert route._refcount == 2

    lines = daemon.send(f'peer delete {FIRST}')
    assert lines[-1] == 'done'
    assert route._refcount == 1
    assert daemon.reactor.configuration.get_route(raw_index) is route

    lines = daemon.send(f'peer {SECOND} routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': True, 'index': added['index']}]
    assert lines[-1] == 'done'
    assert daemon.announced(SECOND) == []
    assert route._refcount == 0
    assert daemon.reactor.configuration.get_route(raw_index) is None
    assert raw_index not in daemon.reactor.configuration._route_peers


def test_clear_of_the_adj_rib_out_releases_indexed_route(daemon: Daemon) -> None:
    """The index was kept, so removing it reported the withdrawal of a route already gone."""
    (added,) = answer(daemon.send('peer * routes add route 10.9.3.0/24 next-hop 1.2.3.4'))
    assert daemon.send(f'rib clear out {FIRST}') == ['done']
    assert daemon.announced(FIRST) == []

    lines = daemon.send(f'peer {FIRST} routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': False, 'index': added['index']}]
    assert lines[-1] == 'error'

    # the other neighbor was not cleared, and its route is still known by its index
    lines = daemon.send(f'peer {SECOND} routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': True, 'index': added['index']}]
    assert daemon.announced(SECOND) == []
    assert daemon.reactor.configuration.get_route(bytes.fromhex(added['index'])) is None


def test_clear_of_the_adj_rib_in_keeps_the_indexed_route(daemon: Daemon) -> None:
    (added,) = answer(daemon.send(f'peer {FIRST} routes add route 10.9.3.0/24 next-hop 1.2.3.4'))
    assert daemon.send('rib clear in') == ['done']
    lines = daemon.send(f'peer {FIRST} routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': True, 'index': added['index']}]


def test_clear_keeps_the_index_of_a_route_its_watchdog_holds_back(daemon: Daemon) -> None:
    """It is not announced, so the clear does not withdraw it: its watchdog announces it later."""
    (added,) = answer(daemon.send(f'peer {FIRST} routes add route 10.9.4.0/24 next-hop 1.2.3.4 watchdog dog withdraw'))
    assert daemon.announced(FIRST) == []
    assert daemon.send(f'rib clear out {FIRST}') == ['done']
    assert daemon.reactor.configuration.get_route(bytes.fromhex(added['index'])) is not None
    daemon.send('peer * announce watchdog dog')
    assert daemon.announced(FIRST) == ['10.9.4.0/24']


@pytest.mark.parametrize('nexthop', ['1.2.3.4', 'self'])
def test_remove_by_the_index_listed_for_a_route_announced(daemon: Daemon, nexthop: str) -> None:
    """`routes list` gives an index for every route, and only one `routes add` gave was taken."""
    daemon.send(f'peer * announce route 10.9.5.0/24 next-hop {nexthop}')
    ((listed,),) = answer(daemon.send(f'peer {FIRST} routes list'))
    lines = daemon.send(f'peer {FIRST} routes remove index {listed["index"]}')
    assert answer(lines) == [{'removed': True, 'index': listed['index']}]
    assert lines[-1] == 'done'
    # from the neighbor named, and it alone
    assert daemon.announced(FIRST) == []
    assert daemon.announced(SECOND) == ['10.9.5.0/24']

    lines = daemon.send(f'peer {FIRST} routes remove index {listed["index"]}')
    assert answer(lines) == [{'removed': False, 'index': listed['index']}]
    assert lines[-1] == 'error'


def test_remove_by_index_of_a_route_added_to_another_neighbor(daemon: Daemon) -> None:
    (added,) = answer(daemon.send(f'peer {FIRST} routes add route 10.9.6.0/24 next-hop 1.2.3.4'))
    daemon.send(f'peer {SECOND} announce route 10.9.6.0/24 next-hop 1.2.3.4')
    lines = daemon.send(f'peer {SECOND} routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': True, 'index': added['index']}]
    assert daemon.announced(SECOND) == []
    # the one added is untouched, index included
    assert daemon.announced(FIRST) == ['10.9.6.0/24']
    assert answer(daemon.send(f'peer {FIRST} routes remove index {added["index"]}'))[0]['removed'] is True


def test_remove_by_index_takes_the_routes_added_before_those_announced(daemon: Daemon) -> None:
    (added,) = answer(daemon.send(f'peer {FIRST} routes add route 10.9.7.0/24 next-hop 1.2.3.4'))
    daemon.send(f'peer {SECOND} announce route 10.9.7.0/24 next-hop 1.2.3.4')
    daemon.send(f'peer * routes remove index {added["index"]}')
    assert daemon.announced(FIRST) == []
    assert daemon.announced(SECOND) == ['10.9.7.0/24']


def test_remove_of_an_index_which_is_not_there(daemon: Daemon) -> None:
    (added,) = answer(daemon.send('peer * routes add route 10.0.0.0/24 next-hop 1.2.3.4'))
    daemon.send(f'peer * routes remove index {added["index"]}')
    lines = daemon.send(f'peer * routes remove index {added["index"]}')
    assert answer(lines) == [{'removed': False, 'index': added['index']}]
    assert lines[-1] == 'error'


@pytest.mark.parametrize(
    ('command', 'reason'),
    [
        ('peer * routes remove', 'routes remove requires route spec or index'),
        ('peer * routes remove index zz', 'Invalid hex index: zz'),
        ('peer * routes remove garbage', 'Could not parse route: garbage'),
    ],
)
def test_remove_refuses_what_is_not_a_route(daemon: Daemon, command: str, reason: str) -> None:
    daemon.send('peer * routes add route 10.0.0.0/24 next-hop 1.2.3.4')
    assert daemon.send(command) == [failed(reason), 'error']
    assert daemon.announced(FIRST) == ['10.0.0.0/24']


def test_routes_needs_an_action(daemon: Daemon) -> None:
    assert daemon.send('peer * routes') == [failed('routes requires action: list, add, or remove'), 'error']
    assert daemon.send('peer * routes ipv4 unicast') == [
        failed('routes requires action: list, add, or remove'),
        'error',
    ]


def test_with_ack_disabled_the_answer_is_still_given(daemon: Daemon) -> None:
    """Disabling ack drops done and error. It dropped the JSON of the routes commands too,
    which were the only queries a helper with ack disabled could not get an answer to."""
    daemon.send('session ack disable')
    (added,) = answer(daemon.send('peer * routes add route 10.0.0.0/24 next-hop 1.2.3.4'))
    assert added['success'] is True
    assert daemon.send('peer * routes ipv6 list') == ['[]']
