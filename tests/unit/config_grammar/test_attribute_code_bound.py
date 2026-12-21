"""The code of an `attribute [ 0x<code> 0x<flag> 0x<data> ]` is one octet (RFC 4271 4.3).

A larger one was taken: the API answered done, the route went into the RIB, and packing it then
raised, which reset the session each time the routes were sent.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from exabgp.bgp.message.update.attribute import Attribute
from exabgp.configuration.check import _negotiated
from exabgp.configuration.grammar.error import ConfigError
from exabgp.configuration.grammar.read import read_command
from tests.api_daemon import FIRST, Daemon

ROUTE = 'route 10.0.0.0/24 next-hop 1.2.3.4 attribute'
PLAIN = bytes.fromhex('180a0000')  # the route itself, at the end of an UPDATE


@pytest.fixture
def daemon() -> Iterator[Daemon]:
    created = Daemon()
    created.send('session ping')
    yield created
    created.close()


def _sent(daemon: Daemon) -> list[bytes]:
    neighbor = daemon.neighbor(FIRST)
    _, negotiated = _negotiated(neighbor)
    updates = neighbor.rib.outgoing.updates(neighbor.group_updates, negotiated=negotiated)
    return [bytes(message) for update in updates for message in update.messages(negotiated)]


@pytest.mark.parametrize('code', ['0x100', '0x1ff', '0xfff8', '0x10000'])
def test_a_code_past_one_octet_is_refused_where_it_is_written(code: str) -> None:
    with pytest.raises(ConfigError, match='attribute code') as error:
        read_command('static', f'{ROUTE} [ {code} 0xc0 0x00 ]', True)
    assert error.value.where == 'line 1:48'


def test_a_code_past_one_octet_does_not_reach_the_rib(daemon: Daemon) -> None:
    assert daemon.send(f'peer * announce {ROUTE} [ 0x100 0xc0 0x00 ]')[-1] == 'error'
    assert daemon.announced(FIRST) == []


def test_the_largest_code_is_sent(daemon: Daemon) -> None:
    assert daemon.send(f'peer * announce {ROUTE} [ 0xff 0xc0 0x00 ]') == ['done']
    (update,) = _sent(daemon)
    assert update.endswith(bytes.fromhex('c0ff0100') + PLAIN)


def test_a_code_exabgp_keeps_for_itself_is_still_left_out_of_the_update(daemon: Daemon) -> None:
    """These were always taken: the attribute is never packed, and the route is sent without it."""
    code = Attribute.CODE.INTERNAL_NAME
    assert daemon.send(f'peer * announce {ROUTE} [ 0x{code:x} 0xc0 0x00 ]') == ['done']
    (update,) = _sent(daemon)
    assert update.endswith(PLAIN)
    assert b'\xc0\xfa' not in update
