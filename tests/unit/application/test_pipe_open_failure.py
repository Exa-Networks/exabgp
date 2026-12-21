"""The pipe helper leaves, and says why, when it can not open the pipe it reads commands from.

It went on without the pipe, for ever: the daemon had a helper, and the CLI got no answer.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TIMEOUT = 10


@pytest.mark.skipif(os.geteuid() == 0, reason='root may open a pipe whatever its mode')
def test_a_pipe_which_can_not_be_opened_ends_the_helper(tmp_path: Path) -> None:
    for name in ('exabgp.in', 'exabgp.out'):
        os.mkfifo(tmp_path / name, 0o600)
    # it can be read, which is what is checked first, and not opened for both as the helper does
    (tmp_path / 'exabgp.in').chmod(0o400)

    helper = subprocess.Popen(
        [sys.executable, '-c', f'from exabgp.application.pipe import main; main({str(tmp_path) + "/"!r})'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # stdin is left open: its end would be a reason to leave too
        assert helper.wait(TIMEOUT) == 1
        assert helper.stderr is not None
        assert helper.stdout is not None
        assert f'could not open the named pipe {tmp_path}/exabgp.in' in helper.stderr.read().decode()
        assert helper.stdout.read() == b'', 'stdout is what the daemon takes commands from'
    finally:
        helper.kill()
        helper.communicate(timeout=TIMEOUT)
