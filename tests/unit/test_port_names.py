"""Every service name exabgp knows a port by can be written in a flow route.

The lookup lowers the name and turns `_` into `-`, as every Resource does, but the names of
the ports were kept as the registry spells them: `ocs_cmu` or `CAIlic` were never found.
"""

from __future__ import annotations

import pytest

from exabgp.configuration.setup import create_minimal_configuration
from exabgp.protocol.ip.port import Port, _load_port_data
from exabgp.reactor.api import API


@pytest.mark.parametrize('name,port', [('http', 80), ('ocs_cmu', 428), ('ocs-cmu', 428), ('CAIlic', 216)])
def test_a_flow_route_takes_the_name_of_a_port(name: str, port: int) -> None:
    api = API(None)
    api.configuration = create_minimal_configuration(families='ipv4 flow')
    routes = api.api_flow(f'announce flow route {{ match {{ destination-port ={name}; }} then {{ discard; }} }}')
    assert len(routes) == 1, str(api.configuration.error)
    assert f'destination-port ={port}' in str(routes[0].nlri)


def test_every_name_of_the_registry_is_found() -> None:
    registry = _load_port_data()
    # a name held by several ports is the last one's, so the number is compared through it
    last = {name: port for port, name in registry.items()}
    assert {name: Port.from_string(name).value for name in last} == last


def test_a_number_and_an_unknown_name_are_read_as_before() -> None:
    assert Port.from_string('179').value == 179
    assert Port.from_string('0xB3').value == 179
    with pytest.raises(ValueError):
        Port.from_string('no_such_service')
