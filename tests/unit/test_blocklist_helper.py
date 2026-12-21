"""The blocklist helper goes on with a list whatever happens to one download of it.

etc/exabgp/run/api-blocklist.run has one thread per list, and nothing starts it again.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import pathlib
import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest

HELPER = pathlib.Path(__file__).resolve().parents[2] / 'etc' / 'exabgp' / 'run' / 'api-blocklist.run'


class Asleep(BaseException):
    """The thread has done one round, and waits for the next."""


class Rounds:
    """The blocklist thread, run one download at a time."""

    def __init__(self, module: Any) -> None:
        self.module = module
        self.slept: list[float] = []

    def list(self, url: str = 'https://example.com/list', refresh: int = 7200) -> Any:
        return self.module.blocklistThread(url, refresh)

    def one(self, thread: Any, get: Any) -> None:
        self.module.requestsGet = get
        with pytest.raises(Asleep):
            thread.run()


@pytest.fixture
def rounds(monkeypatch: pytest.MonkeyPatch) -> Rounds:
    # the helper needs two packages which are not ours: what is tested does not reach them
    for name in ('requests', 'requests_file'):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    loader = importlib.machinery.SourceFileLoader('api_blocklist', str(HELPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module: Any = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    driven = Rounds(module)

    def sleep(seconds: float) -> None:
        assert seconds >= 0  # as time.sleep() has it
        driven.slept.append(seconds)
        raise Asleep

    module.time = types.SimpleNamespace(sleep=sleep)
    module.threading = types.SimpleNamespace(Thread=lambda **_: types.SimpleNamespace(start=lambda: None))
    module.random = types.SimpleNamespace(randint=lambda low, high: low)
    return driven


def _whole(url: str) -> Any:
    return types.SimpleNamespace(iter_lines=lambda: [b'192.0.2.0/24 ; a comment', b'# another', b'198.51.100.7'])


def _cut(url: str) -> Any:
    def lines() -> Iterator[bytes]:
        yield b'203.0.113.0/24'
        raise OSError('connection broken')

    return types.SimpleNamespace(iter_lines=lines)


def test_a_download_cut_short_is_tried_again_and_the_list_kept(rounds: Rounds) -> None:
    thread = rounds.list()
    rounds.one(thread, _whole)
    assert thread._prefixes == ['192.0.2.0/24', '198.51.100.7/32']
    rounds.one(thread, _cut)
    assert thread._prefixes == ['192.0.2.0/24', '198.51.100.7/32']
    # sooner than the refresh, as for a download which did not start
    assert rounds.slept == [7200 - 300, 600 - 300]


@pytest.mark.parametrize('refresh', [60, 299])
def test_a_list_refreshed_often_is_not_asked_to_wait_less_than_nothing(rounds: Rounds, refresh: int) -> None:
    rounds.one(rounds.list(refresh=refresh), _whole)
    assert rounds.slept == [60]


@pytest.mark.parametrize('url', ['https://example.com/list', 'file:///var/tmp/badips.txt', 'file://localhost/tmp/ips'])
def test_a_url_the_helper_documents_is_taken(rounds: Rounds, url: str) -> None:
    assert rounds.list(url).getUrl() == url


@pytest.mark.parametrize('url', ['', 'example.com/list', 'https:///list', 'file://', '/var/tmp/badips.txt'])
def test_a_url_which_is_not_one_is_refused(rounds: Rounds, url: str) -> None:
    with pytest.raises(ValueError, match='not a valid url'):
        rounds.list(url)
