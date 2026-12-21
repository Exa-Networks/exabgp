"""An env file configparser refuses is reported in one line, naming the file, and not as a traceback.

main() turns EnvironmentValueError into `error: ...` and exit code 1. The errors of
configparser itself, for a `%` which is not doubled or an option given twice, went past it.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from exabgp.application.main import main
from exabgp.environment import base
from exabgp.environment.config import Environment, EnvironmentValueError

PERCENT = '[exabgp.log]\ndestination = /var/log/exabgp-%Y.log\n'


@pytest.fixture
def envfile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / 'exabgp.env'
    monkeypatch.setattr(base, 'ENVFILE', str(path))
    monkeypatch.setattr(Environment, '_instance', None)
    monkeypatch.setattr(Environment, '_setup_done', False)
    for name in list(os.environ):
        if name.startswith('exabgp'):
            monkeypatch.delenv(name)
    return path


@pytest.mark.parametrize(
    ('content', 'reason'),
    [
        (PERCENT, "'%' must be followed by '%' or '('"),
        ('[exabgp.log]\ndestination = %(nowhere)s\n', 'nowhere'),
        ('[exabgp.log]\nlevel = INFO\nlevel = DEBUG\n', "option 'level' in section 'exabgp.log' already exists"),
        ('[exabgp.log]\nall = true\n[exabgp.log]\nlevel = DEBUG\n', "section 'exabgp.log' already exists"),
        ('level = INFO\n', 'File contains no section headers'),
        ('[exabgp.log]\nno value here\n', 'contains parsing errors'),
        (b'[exabgp.log]\nlevel = \xff\n', "codec can't decode"),
    ],
    ids=['percent', 'unknown reference', 'option twice', 'section twice', 'no section', 'no value', 'not text'],
)
def test_the_error_is_one_line_which_names_the_file(
    envfile: Path, capsys: pytest.CaptureFixture[str], content: str | bytes, reason: str
) -> None:
    envfile.write_bytes(content if isinstance(content, bytes) else content.encode())
    with patch('sys.argv', ['exabgp', 'configuration', 'validate', 'etc/exabgp/conf-ipself6.conf']):
        assert main() == 1
    (told,) = capsys.readouterr().err.splitlines()
    assert told.startswith('error: ')
    assert str(envfile) in told
    assert reason in told


def test_the_option_with_the_bad_value_is_named(envfile: Path) -> None:
    envfile.write_text(PERCENT)
    with pytest.raises(EnvironmentValueError, match='invalid value for exabgp.log.destination in the env file'):
        Environment.setup()


def test_a_bad_value_the_environment_replaces_is_not_read(envfile: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    envfile.write_text(PERCENT + 'level = INFO  # note\n')
    monkeypatch.setenv('exabgp.log.destination', 'stderr')
    Environment.setup()
    env = Environment.instance()
    assert (env.log.destination, env.log.level) == ('stderr', 'INFO')


def test_a_doubled_percent_is_one(envfile: Path) -> None:
    envfile.write_text(PERCENT.replace('%', '%%'))
    Environment.setup()
    assert Environment.instance().log.destination == '/var/log/exabgp-%Y.log'
