"""The helpers under etc/exabgp/run which users start from do what they are there to show.

Created by Thomas Mangin on 2026-12-21.
Copyright (c) 2009-2026 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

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
