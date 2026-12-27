import copy
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.data import load_monsters
from osrlib.persistence import save_game

from bxapi.adventures import builtin_adventures

from .support.adventures import barrow_document
from .support.characters import roll_characters
from .support.documents import Change, ability_param, add_effect, add_monster, monster_field
from .support.sessions import EAST, ENTER, Oracle, in_the_barrow, ok, problem


def hours(**fields: int) -> Change:
    """Return a change that sets the adventure's hours."""

    def apply(payload: dict[str, Any]) -> None:
        payload.update(fields)

    return apply


def consequence(command: dict[str, Any]) -> Change:
    """Return a change that adds a trigger with one consequence to an adventure payload."""

    def apply(payload: dict[str, Any]) -> None:
        trigger = {"id": "reward", "when": {"pattern_type": "flag_set", "key": "a"}, "consequences": [command]}
        payload["triggers"] = [*payload["triggers"], trigger]

    return apply


def treasure_trap_on_leaving(payload: dict[str, Any]) -> None:
    trap = {"kind": "treasure", "trigger": "leave", "effect": {"damage_dice": "1d2"}}
    payload["dungeons"][0]["levels"][0]["areas"][1]["features"][0]["trap"] = trap


def leader_line(line: object) -> Change:
    """Return a change that gives the guard room's goblins a `leader_line`."""

    def apply(payload: dict[str, Any]) -> None:
        payload["dungeons"][0]["levels"][0]["areas"][0]["encounter"]["monsters"][0]["leader_line"] = line

    return apply


ADVENTURES_OSRLIB_REFUSES: dict[str, tuple[Change, str]] = {
    "dawn after dusk": (hours(dawn_hour=18, dusk_hour=6), "dawn_hour 18 must be earlier than dusk_hour 6"),
    "start hour of 24": (hours(start_hour=24), "start_hour"),
    "dice that can't roll above 0": (
        consequence({"command_type": "grant_coins", "character_id": "@first", "coins_dice": "1d4-4"}),
        "can roll at most 0",
    ),
    "dice that can roll above the limit": (
        consequence({"command_type": "heal_member", "character_id": "@first", "amount_dice": "11d100"}),
        "can roll 1100, and the healing is at most 1,000",
    ),
    "dice with both forms": (
        consequence({"command_type": "damage_member", "character_id": "@first", "amount": 1, "amount_dice": "1d4"}),
        "exactly one of amount or amount_dice",
    ),
    "damage that names a member": (
        consequence({"command_type": "damage_member", "character_id": "character-0001", "amount": 1}),
        "'@party' or '@first'",
    ),
    "valuable worth more than 1,000,000 gp": (
        consequence({"command_type": "grant_valuable", "character_id": "@first", "kind": "gem", "value_gp": 1_000_001}),
        "value_gp",
    ),
    "treasure trap that springs on leaving": (treasure_trap_on_leaving, "a treasure trap springs on open"),
    "leader line that leads itself": (leader_line(0), "names itself as its leader_line"),
    "leader line that names no line": (leader_line(5), "has leader_line 5"),
    "leader line that is a boolean": (leader_line(True), "leader_line has to be a whole number"),
    "disguise as a missing monster": (
        add_monster("goblin", monster_field("appears_as", "no_such_monster")),
        "appears as unknown monster 'no_such_monster'",
    ),
    "disguise as itself": (add_monster("goblin", monster_field("appears_as", "bog_goblin")), "appears as itself"),
    "curse with no casters": (add_monster("sprite", ability_param("curse", "casters", 0)), "casters"),
}
"""Changes to an adventure payload that osrlib 2.19.0 refuses when it loads it, and a part of the reason it gives."""


@pytest.mark.parametrize(("change", "reason"), ADVENTURES_OSRLIB_REFUSES.values(), ids=ADVENTURES_OSRLIB_REFUSES.keys())
def test_an_adventure_with_a_field_osrlib_cant_play_is_content_invalid(
    player: TestClient, change: Change, reason: str
) -> None:
    document = barrow_document()
    change(document["payload"])
    refused = problem(player.post("/v1/adventures", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    checked = ok(player.post("/v1/adventures/validate", json=document))
    assert (checked["valid"], checked["code"]) == (False, "content_invalid")
    assert reason in checked["detail"]
    assert ok(player.get("/v1/adventures"))["total"] == len(builtin_adventures())


def met_the_goblins() -> dict[str, Any]:
    """Return the save document of a game whose party has walked in on the barrow's goblins."""
    oracle = Oracle(roll_characters())
    for command in (ENTER, EAST, EAST):
        assert oracle.execute(command)["accepted"]
    return save_game(oracle.game)


def belief_in_a_missing_trap(payload: dict[str, Any]) -> None:
    payload["adventure_state"]["dungeon"]["trap_beliefs"] = {"barrow:1:shrine": "found"}


def guards_on_a_missing_line(payload: dict[str, Any]) -> None:
    payload["adventure_state"]["dungeon"]["keyed_groups"]["barrow:1:guard_room"][0]["line"] = 4


def stored_template_disguised_as_itself(payload: dict[str, Any]) -> None:
    monster = load_monsters().get("goblin").model_dump(mode="json") | {"id": "bog_goblin", "appears_as": "bog_goblin"}
    payload["adventure"]["monsters"] = [*payload["adventure"].get("monsters", []), monster]


SAVES_OSRLIB_REFUSES: dict[str, tuple[Any, Change, str]] = {
    "trap belief about no trap": (in_the_barrow, belief_in_a_missing_trap, "names no trap of the adventure"),
    "keyed group on a missing line": (met_the_goblins, guards_on_a_missing_line, "has line 4"),
    "stored template disguised as itself": (in_the_barrow, stored_template_disguised_as_itself, "appears as itself"),
    "sword light without a string instance id": (
        in_the_barrow,
        add_effect("light", {"source": "sword", "instance_id": 7, "light_radius_feet": 30}),
        "string instance_id",
    ),
    "torch light whose in_hand isn't a boolean": (
        in_the_barrow,
        add_effect("light", {"source": "torch", "in_hand": "yes", "light_radius_feet": 30}),
        "in_hand mark is true or false",
    ),
    "movement share of 0 percent": (
        in_the_barrow,
        add_effect("slow", {"movement_multiplier_pct": 0}),
        "movement_multiplier_pct",
    ),
}
"""Saves that osrlib 2.19.0 refuses to load: the game to save, a change to its payload, and a part of the reason."""


@pytest.mark.parametrize(("game", "change", "reason"), SAVES_OSRLIB_REFUSES.values(), ids=SAVES_OSRLIB_REFUSES.keys())
def test_a_save_with_state_osrlib_cant_play_is_content_invalid(
    referee: TestClient, game: Any, change: Change, reason: str
) -> None:
    document = copy.deepcopy(game())
    change(document["payload"])
    refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    assert ok(referee.get("/v1/saves"))["total"] == 0
