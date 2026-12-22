"""A helper of qa/old sleeps from the daemon's answer, not from when it wrote its command.

On a busy machine the daemon read an announce and the withdraw written 0.1s later together,
sent neither, and test_old_scripts failed now and then in the CI.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
TOOL = ROOT / 'qa' / 'bin' / 'test_old_scripts'

HELPER = """
import sys, time
for command in ('announce', 'withdraw'):
    sys.stdout.write(command + chr(10))
    sys.stdout.flush()
    time.sleep(0.1)
"""
STALLED_SECONDS = 0.6


def helper_clock(built: Path) -> Path:
    loader = importlib.machinery.SourceFileLoader('old_scripts_tool', str(TOOL))
    spec = importlib.util.spec_from_loader('old_scripts_tool', loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules['old_scripts_tool'] = module
    try:
        loader.exec_module(module)
        return module.helper_clock(built)
    finally:
        del sys.modules['old_scripts_tool']


def test_the_second_command_waits_for_the_answer_to_the_first(tmp_path: Path) -> None:
    script = tmp_path / 'etc' / 'exabgp' / 'run' / 'helper.run'
    script.parent.mkdir(parents=True)
    script.write_text(HELPER)
    helper = subprocess.Popen(
        [sys.executable, str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={**os.environ, 'PYTHONPATH': str(helper_clock(tmp_path))},
    )
    assert helper.stdin is not None and helper.stdout is not None
    with helper:
        assert os.read(helper.stdout.fileno(), 100) == b'announce\n'
        # a daemon with no CPU: it has read the command, and has yet to answer it
        os.set_blocking(helper.stdout.fileno(), False)
        time.sleep(STALLED_SECONDS)
        early = helper.stdout.read(100)
        os.set_blocking(helper.stdout.fileno(), True)
        os.write(helper.stdin.fileno(), b'done\n')
        assert not early, 'written while the daemon had not answered'
        assert os.read(helper.stdout.fileno(), 100) == b'withdraw\n'
        os.write(helper.stdin.fileno(), b'done\n')
