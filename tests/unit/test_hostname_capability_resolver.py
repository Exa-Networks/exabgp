"""Decoding a peer's Hostname capability asks nothing of the resolver.

HostName() looked up this host's names for its defaults, and the decoder builds one before
reading the peer's names into it. The first OPEN carrying the capability therefore called
socket.getfqdn() in the event loop, and every session waited for the resolver to answer.
"""

from __future__ import annotations

from typing import NoReturn

import pytest

from exabgp.bgp.message.open import Open
from exabgp.bgp.message.open.capability import Capability
from exabgp.bgp.message.open.capability.hostname import HostName
from exabgp.util import dns
from tests import negotiation


def _refuse(*_: object) -> NoReturn:
    raise AssertionError('decoding the Hostname capability asked the resolver')


@pytest.fixture(autouse=True)
def no_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing cached by an earlier test, and a lookup which fails the test."""
    monkeypatch.setattr(dns, '__host_name', '')
    monkeypatch.setattr(dns, '__domain_name', None)
    monkeypatch.setattr(dns.socket, 'gethostname', _refuse)
    monkeypatch.setattr(dns.socket, 'getfqdn', _refuse)


@pytest.mark.parametrize('names', [('peer', ''), ('peer', 'example.net')])
def test_a_received_hostname_capability_is_decoded_without_a_lookup(names: tuple[str, str]) -> None:
    session = negotiation.negotiated()
    body = negotiation.open_message([HostName(*names)]).pack_message(session)[19:]

    received = Open.unpack_message(body, session)

    capability = received.capabilities[Capability.CODE.HOSTNAME]
    assert (capability.host_name, capability.domain_name) == names
