"""A log file which can not be opened: the operator is told why, and the log goes to stdout.

The fallback waited for an OSError, but logging.config.dictConfig raises a ValueError for a
handler it could not build, so an unusable exabgp.log.destination ended in a traceback.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from exabgp.environment import getenv
from exabgp.logger.option import option


@pytest.fixture(autouse=True)
def restored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ('logger', 'formater', 'destination', 'level', 'logit', 'option', 'short', 'cwd'):
        monkeypatch.setattr(option, name, getattr(option, name))
    monkeypatch.setattr(option, 'pid', 0, raising=False)
    env = getenv()
    for name in ('destination', 'level'):
        monkeypatch.setattr(env.log, name, getattr(env.log, name))


def unusable(directory: Path, case: str) -> tuple[Path, str]:
    """A path no log can be written to, and what the system says of it."""
    if case == 'missing directory':
        return directory / 'missing' / 'exabgp.log', 'No such file or directory'
    return directory, 'Is a directory'


@pytest.mark.parametrize('prefix', ['', 'file:'], ids=['path', 'file:'])
@pytest.mark.parametrize('case', ['missing directory', 'a directory'])
def test_an_unusable_log_file_falls_back_to_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str, prefix: str
) -> None:
    path, reason = unusable(tmp_path.resolve(), case)
    env = getenv()
    env.log.destination = f'{prefix}{path}'
    option.setup(env)

    (told,) = capsys.readouterr().err.splitlines()
    assert told.startswith(f'warning: could not open log file {str(path)!r}: ')
    assert reason in told
    assert told.endswith('; falling back to stdout')
    assert option.destination == 'stdout'
    assert option.logger is not None
    assert [type(handler) for handler in option.logger.handlers] == [logging.StreamHandler]


def test_a_usable_log_file_is_written_to(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path.resolve() / 'exabgp.log'
    env = getenv()
    env.log.destination = str(path)
    env.log.level = 'WARNING'
    option.setup(env)
    assert option.logger is not None
    option.logger.warning('kept in the file')
    for handler in option.logger.handlers:
        handler.close()
    assert capsys.readouterr().err == ''
    assert path.read_text() == 'kept in the file\n'
