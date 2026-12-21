"""A check which ends as its timeout fires is a check which timed out, not the end of the checker.

The process group is killed on a timeout. When the command had just ended there was no group
left to kill, and the error ended the checker, which left its routes announced.
"""

from __future__ import annotations

import signal
import subprocess
from typing import Any

import pytest

from exabgp.application.healthcheck import check


def test_the_timeout_fires_once_the_command_has_ended(monkeypatch: pytest.MonkeyPatch) -> None:
    communicate = subprocess.Popen.communicate

    def ends_with_the_alarm(process: subprocess.Popen[bytes], *arguments: Any, **options: Any) -> Any:
        answer = communicate(process, *arguments, **options)
        signal.raise_signal(signal.SIGALRM)
        return answer

    monkeypatch.setattr(subprocess.Popen, 'communicate', ends_with_the_alarm)
    before = signal.getsignal(signal.SIGALRM)
    try:
        assert check('true', 30) is False
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)
