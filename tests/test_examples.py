"""The example client in `examples/` plays the built-in adventure against a running server."""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from bxapi.settings import Settings
from tests.conftest import PLAYER_KEY, serve

_SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "play_barrow.py"


@pytest.fixture
def open_url(settings: Settings) -> Iterator[str]:
    """The URL of a server that asks for no API key."""
    yield from serve(settings)


@pytest.fixture
def keyed_url(keyed_settings: Settings) -> Iterator[str]:
    """The URL of a server that asks for an API key."""
    yield from serve(keyed_settings)


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(_SCRIPT), *arguments], capture_output=True, text=True, timeout=60)


def test_example_plays_to_the_end_of_the_first_battle(open_url: str) -> None:
    result = _run(open_url)
    assert result.returncode == 0, result.stderr
    assert "The party enters The Barrow (level 1)." in result.stdout
    assert "Encounter: 2 goblins" in result.stdout
    assert "> resolve_battle_round" in result.stdout
    assert "The battle is over." in result.stdout


def test_example_plays_a_battle_on_the_grid(open_url: str) -> None:
    # Lighting the torch takes a roll each try, so the script needs more commands than the default limit allows.
    result = _run(open_url, "--tactical", "--max-commands", "300")
    assert result.returncode == 0, result.stderr
    assert "> light_source" in result.stdout
    assert "> declare_tactical_round" in result.stdout
    assert "> resolve_battle_round" not in result.stdout
    assert "The battle is over." in result.stdout


def test_example_sends_the_api_key(keyed_url: str) -> None:
    result = _run(keyed_url, "--api-key", PLAYER_KEY)
    assert result.returncode == 0, result.stderr
    assert "Started The Barrow of the Forgotten King" in result.stdout


def test_example_stops_after_the_command_limit(open_url: str) -> None:
    result = _run(open_url, "--max-commands", "2")
    assert result.returncode == 0, result.stderr
    assert "Sent 2 commands. Stopping." in result.stdout


def test_example_reports_a_missing_api_key(keyed_url: str) -> None:
    result = _run(keyed_url)
    assert result.returncode != 0
    assert "unauthorized" in result.stderr
