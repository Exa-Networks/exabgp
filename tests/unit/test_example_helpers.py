"""The helpers under etc/exabgp/run which users start from do what they are there to show.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from exabgp.reactor.api import API

RUN = pathlib.Path(__file__).resolve().parents[2] / 'etc' / 'exabgp' / 'run'

# each waits a second for an answer before a write, and exits once its stdin is closed
EXIT_WITHIN = 20


def test_the_example_program_announces_its_routes() -> None:
    ended = subprocess.run(
        [sys.executable, str(RUN / 'example-api-program.run')],
        input=b'done\ndone\n',
        capture_output=True,
        timeout=EXIT_WITHIN,
        check=False,
    )
    lines = ended.stdout.decode().splitlines()
    assert lines[:2] == [f'announce route 192.0.2.{host} next-hop 10.0.0.1' for host in (1, 2)], ended.stderr
    assert b'the read pipe was closed by the other side' in ended.stderr


# what dynamic-1 writes in one turn of its loop
DYNAMIC = ['announce flow', 'announce route', 'withdraw route', 'withdraw flow']


@pytest.mark.parametrize(
    ('name', 'interpreter'),
    [('dynamic-1.sh', 'sh'), ('dynamic-1.sh', 'dash'), ('dynamic-1.sh', 'bash'), ('dynamic-1.pl', 'perl')],
)
def test_each_command_of_dynamic_1_is_a_line_exabgp_takes(name: str, interpreter: str, tmp_path: pathlib.Path) -> None:
    program = shutil.which(interpreter)
    if program is None:
        pytest.skip(f'{interpreter} is not installed')
    # one turn, without the waits
    script = (RUN / name).read_text().replace('sleep 10', 'true' if name.endswith('.sh') else '1')
    once = (
        script.replace('done\n', 'break\ndone\n') if name.endswith('.sh') else script.replace('\n}\n', '\nlast;\n}\n')
    )
    (tmp_path / name).write_text(once)
    ended = subprocess.run(
        [program, str(tmp_path / name)], capture_output=True, text=True, timeout=EXIT_WITHIN, check=False
    )

    lines = ended.stdout.splitlines()
    assert [' '.join(line.split()[:2]) for line in lines] == DYNAMIC, ended.stderr
    api = API(MagicMock())
    for line in lines:
        assert api.api_flow(line) if 'flow' in line else api.api_route(line), line
