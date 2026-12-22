"""Every field of a Session is set on the object by its constructor.

mypyc makes the class of a dataclass without the defaults of its fields. One which __init__
does not take, and which has a plain default, is read from the class in plain Python and is
undefined once compiled: no session of the compiled build could connect.
"""

from __future__ import annotations

import dataclasses

from exabgp.bgp.neighbor.session import Session


def test_the_constructor_sets_every_field() -> None:
    session = Session()
    for field in dataclasses.fields(Session):
        getattr(session, field.name)
    if hasattr(session, '__dict__'):  # interpreted, where a default of the class would hide it
        assert vars(session).keys() == {field.name for field in dataclasses.fields(Session)}
    assert session.local_discovered is False
