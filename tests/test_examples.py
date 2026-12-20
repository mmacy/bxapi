"""The scripts in `examples/` play the built-in adventure against a running server."""

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from examples.play_barrow import Api

from bxapi.settings import Settings
from tests.conftest import PLAYER_KEY, REFEREE_KEY, serve

_SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "play_barrow.py"
_QUICKSTART = _SCRIPT.with_name("quickstart.py")


@pytest.fixture
def open_url(settings: Settings) -> Iterator[str]:
    """The URL of a server that asks for no API key."""
    yield from serve(settings)


@pytest.fixture
def keyed_url(keyed_settings: Settings) -> Iterator[str]:
    """The URL of a server that asks for an API key."""
    yield from serve(keyed_settings)


def _run(*arguments: str, script: Path = _SCRIPT) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(script), *arguments], capture_output=True, text=True, timeout=60)


def test_quickstart_leaves_a_party_ready_to_play(keyed_url: str) -> None:
    result = _run(keyed_url, "--api-key", REFEREE_KEY, script=_QUICKSTART)
    assert result.returncode == 0, result.stderr
    assert REFEREE_KEY not in result.stdout
    player = Api(keyed_url, PLAYER_KEY)
    (session,) = player.call("GET", "/v1/sessions")["items"]
    assert session["adventure_id"] == "builtin-barrow"
    base = f"/v1/sessions/{session['id']}"
    assert f"GET {keyed_url}{base}/view" in result.stdout
    assert f"POST {keyed_url}{base}/commands?include=view" in result.stdout
    view = player.call("GET", f"{base}/view")
    assert view["mode"] == "exploring"
    assert view["location"]["dungeon_id"] == "barrow"
    assert view["supplies"]["light_burning_rounds"] > 0
    assert view["supplies"]["food_days"] == 7
    assert view["supplies"]["water_short_ids"] == []

    party = view["party"]
    assert [(member["name"], member["class_id"]) for member in party] == [
        ("Flarg", "fighter"),
        ("Doke", "dwarf"),
        ("Clarence", "cleric"),
        ("Tinks", "thief"),
        ("Huge", "halfling"),
        ("Elfy", "elf"),
        ("Mazpar", "magic_user"),
    ]
    tools = {"Clarence": "holy_symbol", "Tinks": "thieves_tools", "Huge": "arrows"}
    for member in party:
        inventory = member["inventory"]
        assert inventory["wielded"]
        if member["class_id"] != "magic_user":
            assert inventory["worn_armour"]
        carried = {item["template"]["id"] for item in inventory["items"]}
        assert {"tinder_box", "torch", "rations_standard", "waterskin"} <= carried
        if member["name"] in tools:
            assert tools[member["name"]] in carried
    assert {m["name"]: m["memorized_spells"][0]["spell_id"] for m in party if m["memorized_spells"]} == {
        "Elfy": "magic_missile",
        "Mazpar": "sleep",
    }
    step = {"command_type": "move_party", "direction": "east"}
    assert player.call("POST", f"{base}/commands?include=view", step)["accepted"]


def test_quickstart_requires_a_referee_for_seeded_characters(keyed_url: str) -> None:
    result = _run(keyed_url, "--api-key", PLAYER_KEY, script=_QUICKSTART)
    assert result.returncode != 0
    assert "referee_required" in result.stderr
    assert Api(keyed_url, PLAYER_KEY).call("GET", "/v1/characters")["total"] == 0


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
