"""`exabgp server --api-version 4` is exabgp.api.version from the command line."""

from __future__ import annotations

import argparse

import pytest

from exabgp.application.server import command_line_options, setargs
from exabgp.environment.config import Environment


def held_to(*arguments: str) -> int:
    parser = argparse.ArgumentParser()
    setargs(parser)
    env = Environment()
    env.api.version = 6
    command_line_options(env, parser.parse_args([*arguments, 'exabgp.conf']))
    return env.api.version


@pytest.mark.parametrize(('given', 'version'), [('4', 4), ('5', 4), ('6', 6), ('auto', 0)])
def test_the_option_sets_the_version(given: str, version: int) -> None:
    assert held_to('--api-version', given) == version


def test_without_it_the_environment_decides() -> None:
    assert held_to() == 6


def test_a_version_which_does_not_exist_is_refused_with_the_reason(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        held_to('--api-version', '3')
    assert 'API version must be auto, 4, 5 or 6, got 3' in capsys.readouterr().err
