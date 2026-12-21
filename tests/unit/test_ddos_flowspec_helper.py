"""The DDoS webhook helper writes the FlowSpec rule it was asked for, and nothing else.

etc/exabgp/run/api-ddos-flowspec.run turns the JSON a detection system posts into commands
ExaBGP reads one per line, so a value which carries a newline is a second command.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import pathlib
import sys
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from exabgp.reactor.api import API

HELPER = pathlib.Path(__file__).resolve().parents[2] / 'etc' / 'exabgp' / 'run' / 'api-ddos-flowspec.run'

PROTOCOLS = [
    *('tcp', 'udp', 'icmp', 'icmpv6', 'gre', 'ospf', 'sctp'),
    *('ipip', 'igmp', 'egp', 'pim', 'vrrp', 'l2tp', 'ipv6-icmp'),
]

Post = Callable[..., tuple[list[int], str]]


@pytest.fixture
def helper(monkeypatch: pytest.MonkeyPatch) -> Any:
    # the helper is not a .py file: say what it is, and leave no __pycache__ next to it
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    loader = importlib.machinery.SourceFileLoader('api_ddos_flowspec', str(HELPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def post(helper: Any, monkeypatch: pytest.MonkeyPatch) -> Post:
    """Post a body: the status codes answered, and what was written for ExaBGP."""

    def send(body: Any, length: str | None = None) -> tuple[list[int], str]:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        handler = helper.WebhookHandler.__new__(helper.WebhookHandler)
        handler.headers = {'Content-Length': str(len(raw)) if length is None else length}
        handler.rfile = io.BytesIO(raw)
        codes: list[int] = []
        handler._respond = lambda code, answer: codes.append(code)
        written = io.StringIO()
        with monkeypatch.context() as patched:
            patched.setattr(sys, 'stdout', written)
            handler.do_POST()
        return codes, written.getvalue()

    return send


@pytest.mark.parametrize(
    'prefix',
    ['203.0.113.0/24', '203.0.113.7', '203.0.113.7/24', '2001:db8::/32', '2001:DB8::1/128', '::ffff:192.0.2.1/128'],
)
def test_a_prefix_is_written_as_it_was_posted(post: Post, prefix: str) -> None:
    codes, written = post({'action': 'mitigate', 'source': prefix, 'protocol': 'UDP', 'port': 53})
    assert codes == [200]
    assert written == (
        f'announce flow route {{ match {{ source {prefix}; protocol UDP; destination-port =53; }} '
        'then { rate-limit 0; } }\n'
    )


@pytest.mark.parametrize('action', ['mitigate', 'clear'])
@pytest.mark.parametrize('field', ['source', 'destination'])
@pytest.mark.parametrize(
    'value',
    ['fe80::%x\nshutdown\n#', 'fe80::%x\nshutdown\n#/64', 'fe80::1%eth0', 'fe80::1%x; } then { accept; } }'],
)
def test_the_scope_of_an_address_is_refused(post: Post, action: str, field: str, value: str) -> None:
    codes, written = post({'action': action, field: value})
    assert codes == [400]
    assert written == ''


@pytest.mark.parametrize('field', ['source', 'destination', 'protocol', 'port', 'source_port'])
@pytest.mark.parametrize('value', ['{0}\nshutdown', '\n{0}', '{0}\r', '{0}; }}', ' {0}'])
def test_no_field_adds_to_the_command(post: Post, field: str, value: str) -> None:
    valid = {'source': '192.0.2.0/24', 'destination': '192.0.2.0/24', 'protocol': 'udp', 'port': '53'}
    good = valid.get(field, '53')
    codes, written = post({'action': 'mitigate', 'source': '192.0.2.0/24', field: value.format(good)})
    assert len(codes) == 1
    # a port is parsed, and only the number is written: int() takes the blanks around it
    assert written.count('\n') == (codes == [200])
    assert 'shutdown' not in written


@pytest.mark.parametrize('protocol', [*PROTOCOLS, 'ICMPv6'])
def test_a_protocol_taken_by_the_webhook_is_one_exabgp_takes(post: Post, protocol: str) -> None:
    rule = {'destination': '192.0.2.0/24', 'protocol': protocol}
    for action in ('mitigate', 'clear'):
        codes, written = post({'action': action, **rule})
        assert codes == [200]
        assert API(MagicMock()).api_flow(written.strip())


@pytest.mark.parametrize(('protocol', 'number'), [('icmpv6', 58), ('ipv6-icmp', 58), ('vrrp', 112), ('l2tp', 115)])
def test_a_protocol_exabgp_has_no_name_for_is_sent_as_its_number(post: Post, protocol: str, number: int) -> None:
    _, written = post({'action': 'mitigate', 'destination': '192.0.2.0/24', 'protocol': protocol})
    assert f'protocol {number};' in written


VALID = {'action': 'mitigate', 'source': '192.0.2.0/24'}


@pytest.mark.parametrize(
    'body',
    [
        [],
        [VALID],
        'mitigate',
        3,
        None,
        b'[' * 200_000,
        {**VALID, 'action': None},
        {**VALID, 'action': ['mitigate']},
        {**VALID, 'protocol': 6},
        {**VALID, 'protocol': ['udp']},
        {**VALID, 'port': [53]},
        b'{"action": "mitigate", "source": "192.0.2.0/24", "port": 1e999}',
        {**VALID, 'source': 5},
        {**VALID, 'source': ['192.0.2.0/24']},
        {**VALID, 'source': {'prefix': '192.0.2.0/24'}},
    ],
    ids=lambda body: repr(body)[:60],
)
def test_a_body_of_another_shape_is_answered(post: Post, body: Any) -> None:
    assert post(body) == ([400], '')


@pytest.mark.parametrize('length', ['', 'ten', '-1', '1e3'])
def test_a_length_which_is_not_one_is_answered(post: Post, length: str) -> None:
    assert post(VALID, length=length) == ([400], '')
