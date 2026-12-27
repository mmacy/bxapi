"""Documents that osrlib refuses when it loads them, on every route that takes one.

osrlib 2.13.0 refuses at load a document whose content would raise during play: a monster ability, a class
ability, a spell effect, or a saved effect param that play can't read, a flag that is neither true nor false, a
number with no sensible upper limit, and a save whose state refers to something play can't find. osrlib 2.14.0
also refuses a save in which any field has the wrong JSON type, at any depth, and a save whose open battle hides a
member who isn't in the party. osrlib 2.15.0 also refuses a spell whose missile count can fall below 1. osrlib 2.16.0
also refuses a monster, body armour, or a class's level row whose two presentations of one value disagree, such as an
`ac` and an `ac_ascending` that don't add up to 19, and a breath weapon whose area covers nobody. osrlib 2.17.0
also refuses a level whose `light` is neither `"dark"` nor `"daylight"`, and a save whose `keyed_groups` names a
monster the save doesn't have. osrlib 2.18.0 also refuses a trap, a door, a feature, a keyed encounter, or a trigger
whose new fields play can't use, a bundled spell with a `door` effect that doesn't target one door, and a boolean
where play reads a whole number. osrlib 2.20.0 also refuses a logged `evade` that sets `spike`
without `through`, and osrlib 2.21.0 also refuses a trigger whose `chance_in_six` isn't a whole number from 1 to 5, a
`dawn_dusk` pattern for another moment, an `advance_time` that has both `n` and `n_dice`, and a logged `dawn_dusk` event
whose code and moment disagree. Each test
sends one such document to a route and checks that the client gets 422 `content_invalid`, or, for a stored row
that a client can't write, 500 `session_unreadable` or 422 `content_invalid` as `docs/spec.md` describes.
"""

import copy
import json
import sqlite3
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.character import party_to_document
from osrlib.core.tables import MonsterEncounterEntry
from osrlib.crawl.adventure import CharacterSpec
from osrlib.crawl.commands import SetFlag
from osrlib.crawl.dungeon import WanderingRow, WanderingTable
from osrlib.crawl.region import ZoneSpec
from osrlib.crawl.triggers import FlagSetPattern, TriggerSpec
from osrlib.data import load_classes, load_equipment, load_spells
from osrlib.persistence import load_game, save_game

from bxapi.adventures import builtin_adventures
from bxapi.settings import Settings

from .support.adventures import BARROW_ID, MARSH, barrow_document
from .support.characters import FIGHTER, roll_characters, two_list_caster
from .support.documents import Change, ability_param, add_effect, add_monster, monster_field
from .support.sessions import EAST, ENTER, TO_BATTLE, Oracle, entered, in_the_barrow, ok, problem, save, send

# Adventure payloads


def attack_count(count: int) -> Callable[[dict[str, Any]], None]:
    def change(monster: dict[str, Any]) -> None:
        monster["attacks"][0]["attacks"][0]["count"] = count

    return change


def add_spell(base: str, key: str, value: object) -> Change:
    """Return a change that adds a copy of a built-in spell whose first usage has one param changed."""

    def apply(payload: dict[str, Any]) -> None:
        spell: dict[str, Any] = load_spells().get(base).model_dump(mode="json") | {"id": f"bog_{base}"}
        spell["name"] = f"Bog {spell['name']}"
        spell["modes"][0]["effect"]["params"][key] = value
        payload["spells"] = [*payload.get("spells", []), spell]

    return apply


def mismatched_leather() -> dict[str, Any]:
    """Return leather armour whose ascending armour class disagrees with its descending one."""
    leather: dict[str, Any] = load_equipment().get("leather").model_dump(mode="json")
    return leather | {"id": "bog_leather", "name": "Bog leather", "ac_ascending": leather["ac_ascending"] + 1}


def add_armour(payload: dict[str, Any]) -> None:
    payload["items"] = [*payload.get("items", []), mismatched_leather()]


def dusk_level(payload: dict[str, Any]) -> None:
    payload["dungeons"][0]["levels"][0]["light"] = "dusk"


def touchy_trap(payload: dict[str, Any]) -> None:
    trap = {
        "kind": "room",
        "trigger": "enter",
        "affects": "party",
        "effect": {"damage_dice": "1d2"},
        "chance_in_six": 7,
    }
    payload["dungeons"][0]["levels"][0]["areas"][0]["trap"] = trap


def key_to_a_door_with_no_lock(payload: dict[str, Any]) -> None:
    door = {"locked": False, "key_item_id": "torch"}
    payload["dungeons"][0]["levels"][0]["edges"]["1,0:west"] = {"kind": "door", "door": door}


def unguarded_cache_outside_a_keyed_area(payload: dict[str, Any]) -> None:
    payload["dungeons"][0]["levels"][0]["areas"][1]["features"][0]["guarded"] = False


def one_listed_hit_point_total_for_two_goblins(payload: dict[str, Any]) -> None:
    payload["dungeons"][0]["levels"][0]["areas"][0]["encounter"]["monsters"][0]["hit_points"] = [5]


def long_trigger_name(payload: dict[str, Any]) -> None:
    trigger = TriggerSpec(id="named", when=FlagSetPattern(key="a"), consequences=(SetFlag(key="b", value=1),))
    payload["triggers"] = [*payload["triggers"], trigger.model_dump(mode="json") | {"name": "x" * 201}]


def hold_portal_for_several_doors(payload: dict[str, Any]) -> None:
    spell: dict[str, Any] = load_spells().get("hold_portal").model_dump(mode="json")
    spell |= {"id": "bog_hold_portal", "name": "Bog hold portal"}
    spell["modes"][0]["targeting"] |= {"mode": "up_to_n", "count": 2}
    payload["spells"] = [*payload.get("spells", []), spell]


def deep_pit(payload: dict[str, Any]) -> None:
    pit = {"kind": "room", "trigger": "enter", "affects": "party", "effect": {"fall_feet": 10_000}}
    payload["dungeons"][0]["levels"][0]["areas"][0]["trap"] = pit


def trigger_with(**fields: Any) -> Change:
    """Return a change that adds a guard room trigger, with `fields` changed, to an adventure payload."""

    def apply(payload: dict[str, Any]) -> None:
        when = {"pattern_type": "area_entered", "dungeon_id": "barrow", "level_number": 1, "area_id": "guard_room"}
        trigger = {
            "id": "bog_trigger",
            "when": when,
            "consequences": [{"command_type": "set_flag", "key": "a", "value": 1}],
        }
        payload["triggers"] = [*payload["triggers"], trigger | fields]

    return apply


BOTH_TIME_FORMS = {"command_type": "advance_time", "n": 1, "n_dice": "1d4", "unit": "turn"}


ADVENTURES_OSRLIB_REFUSES: dict[str, tuple[Change, str]] = {
    "breath damage": (add_monster("black_dragon", ability_param("breath_weapon", "damage", "lots")), "damage"),
    "breath uses per day": (
        add_monster("black_dragon", ability_param("breath_weapon", "uses_per_day", "three")),
        "uses_per_day",
    ),
    "spell effect param": (add_spell("magic_missile", "missiles_base", "many"), "missiles_base"),
    "no missiles at 1st level": (add_spell("magic_missile", "missiles_base", 0), "can't be below 1"),
    "spell effect flag": (add_spell("feeblemind", "permanent", "yes"), "permanent"),
    "monster ability flag": (
        add_monster("ghoul", ability_param("paralysis", "attacks_others", "yes")),
        "attacks_others",
    ),
    "fall of 10,000 feet": (deep_pit, "fall_feet"),
    "101 attacks": (add_monster("goblin", attack_count(101)), "less than or equal to 100"),
    "armour classes disagree": (add_monster("goblin", monster_field("ac_ascending", 14)), "ac 6 and ac_ascending 14"),
    "attack bonus and thac0 disagree": (
        add_monster("goblin", monster_field("attack_bonus", 1)),
        "thac0 19 and attack_bonus 1",
    ),
    "body armour classes disagree": (add_armour, "ac 7 and ac_ascending 13"),
    "breath that covers nobody": (
        add_monster("black_dragon", ability_param("breath_weapon", "length_feet", 0)),
        "covers nobody",
    ),
    "level light that is neither dark nor daylight": (dusk_level, "light"),
    "trap chance above 6 in 6": (touchy_trap, "chance_in_six"),
    "key to a door with no lock": (key_to_a_door_with_no_lock, "key_item_id"),
    "unguarded cache outside a keyed area": (unguarded_cache_outside_a_keyed_area, "guarded"),
    "listed hit points that don't match the count": (one_listed_hit_point_total_for_two_goblins, "hit_points"),
    "trigger name longer than 200 characters": (long_trigger_name, "200"),
    "door spell with several targets": (hold_portal_for_several_doors, "door effect"),
    "breath uses per day that is a boolean": (
        add_monster("black_dragon", ability_param("breath_weapon", "uses_per_day", True)),
        "uses_per_day",
    ),
    "trigger chance of 0 in 6": (trigger_with(chance_in_six=0), "chance_in_six"),
    "trigger chance of 6 in 6": (trigger_with(chance_in_six=6), "chance_in_six"),
    "trigger chance that is a boolean": (trigger_with(chance_in_six=True), "chance_in_six"),
    "trigger chance that is a decimal": (trigger_with(chance_in_six=2.5), "chance_in_six"),
    "trigger for a moment that isn't dawn or dusk": (
        trigger_with(when={"pattern_type": "dawn_dusk", "moment": "noon"}),
        "moment",
    ),
    "trigger that advances time by a count and by dice": (
        trigger_with(consequences=[BOTH_TIME_FORMS]),
        "exactly one of n or n_dice",
    ),
}
"""Changes to an adventure payload that osrlib refuses when it loads it, and a part of the reason it gives."""

ADVENTURE_CASES = pytest.mark.parametrize(
    ("change", "reason"), ADVENTURES_OSRLIB_REFUSES.values(), ids=ADVENTURES_OSRLIB_REFUSES.keys()
)


@ADVENTURE_CASES
def test_an_adventure_osrlib_refuses_is_content_invalid(player: TestClient, change: Change, reason: str) -> None:
    document = barrow_document()
    change(document["payload"])
    refused = problem(player.post("/v1/adventures", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    checked = ok(player.post("/v1/adventures/validate", json=document))
    assert (checked["valid"], checked["code"]) == (False, "content_invalid")
    assert reason in checked["detail"]
    assert ok(player.get("/v1/adventures"))["total"] == len(builtin_adventures())


@ADVENTURE_CASES
def test_a_save_whose_adventure_osrlib_refuses_is_content_invalid(
    referee: TestClient, change: Change, reason: str
) -> None:
    document = in_the_barrow()
    change(document["payload"]["adventure"])
    refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    assert ok(referee.get("/v1/saves"))["total"] == 0


def monster_that_no_catalog_has(payload: dict[str, Any]) -> None:
    """Add a zone where every day on the road meets a monster that doesn't exist."""
    row = WanderingRow(
        roll=1, roll_max=20, name="?", entry=MonsterEncounterEntry(monster_ids=("missing",)), count_fixed=1
    )
    table = WanderingTable(id="bog", label="Bog", min_level=1, dice="1d20", rows=(row,))
    zone = ZoneSpec(id="bog", hexes=("0404", "0504", "0603"), chance_in_six=6, table=table)
    payload["setting"]["region"]["zones"] = [zone.model_dump(mode="json")]


def hidden_objective_of_a_second_quest(payload: dict[str, Any]) -> None:
    """Add a quest with the id of the first one, whose progress would show the players a hidden objective."""
    quest = copy.deepcopy(payload["quests"][0])
    quest["activation"] = {"pattern": {"pattern_type": "flag_set", "key": "never"}}
    quest["objectives"][0] |= {"hidden": True, "name": "The hidden agent is Alice"}
    payload["quests"].append(quest)


def reserve_the_shrine(payload: dict[str, Any]) -> None:
    """Give the shrine an id of the form that osrlib 3.0 reserved, wherever the adventure has the id."""
    payload |= json.loads(json.dumps(payload).replace('"shrine"', '"@mines/shrine"'))


def reserved_id_and_unguarded_cache(payload: dict[str, Any]) -> None:
    reserve_the_shrine(payload)
    unguarded_cache_outside_a_keyed_area(payload)


def reserved_id_and_long_name(payload: dict[str, Any]) -> None:
    reserve_the_shrine(payload)
    long_trigger_name(payload)


def character_with_a_reserved_id(payload: dict[str, Any]) -> None:
    """Add a character whose id is reserved and also starts with the `@` of a party selector."""
    payload["characters"] = [CharacterSpec(id="@mines/bob", name="Bob", class_id="fighter").model_dump(mode="json")]


def in_the_marsh() -> dict[str, Any]:
    return save_game(Oracle(roll_characters(), adventure=MARSH).game)


SAVES_ONLY_VALIDATION_REFUSES: dict[str, tuple[Callable[[], dict[str, Any]], Change, str]] = {
    "unknown monster in a zone of the map": (in_the_marsh, monster_that_no_catalog_has, "missing"),
    "two quests with one id": (in_the_barrow, hidden_objective_of_a_second_quest, "not unique"),
    "reserved id and an unguarded cache": (in_the_barrow, reserved_id_and_unguarded_cache, "guarded"),
    "character with a reserved id": (in_the_barrow, character_with_a_reserved_id, "party selector"),
}
"""Saves that osrlib's `load_game` loads although `validate_adventure` refuses their adventure, each with its change to
the adventure and a part of osrlib's reason."""


@pytest.mark.parametrize(
    ("saved", "change", "reason"),
    SAVES_ONLY_VALIDATION_REFUSES.values(),
    ids=SAVES_ONLY_VALIDATION_REFUSES.keys(),
)
def test_a_save_that_loads_is_refused_when_its_adventure_is_not_valid(
    referee: TestClient, keyed_settings: Settings, saved: Callable[[], dict[str, Any]], change: Change, reason: str
) -> None:
    created = save(referee, entered(referee))
    document = saved()
    change(document["payload"]["adventure"])
    load_game(document)
    refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute("UPDATE saves SET document = ? WHERE id = ?", (json.dumps(document), created["id"]))
    unreadable = problem(referee.post(f"/v1/saves/{created['id']}/restore"), 500, "session_unreadable")
    assert reason not in unreadable["detail"]
    assert ok(referee.get("/v1/saves"))["total"] == ok(referee.get("/v1/sessions"))["total"] == 1


def test_a_reserved_id_does_not_excuse_an_adventure_over_osrlibs_limits(referee: TestClient) -> None:
    document = in_the_barrow()
    reserved_id_and_long_name(document["payload"]["adventure"])
    refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
    assert "200" in refused["detail"]


def test_a_save_may_have_an_adventure_whose_only_problem_is_a_reserved_id(
    player: TestClient, referee: TestClient
) -> None:
    # An upload of this adventure is refused, and osrlib plays an older game of it.
    document = in_the_barrow()
    reserve_the_shrine(document["payload"]["adventure"])
    # The character that the server uses first in place of the slash is already in the adventure.
    document["payload"]["adventure"]["description"] = "About 100 ~ 200 years old, by @mines/shrine."
    imported = ok(referee.post("/v1/saves/import", json=document), 201)["id"]
    kept = ok(referee.get(f"/v1/saves/{imported}/document"))["payload"]["adventure"]
    assert "@mines/shrine" in [area["id"] for area in kept["dungeons"][0]["levels"][0]["areas"]]
    restored = ok(player.post(f"/v1/saves/{imported}/restore"), 201)["id"]
    assert send(player, restored, {"command_type": "rest", "kind": "turn"})["accepted"]


@ADVENTURE_CASES
def test_a_stored_adventure_osrlib_refuses_is_content_invalid(
    referee: TestClient, keyed_settings: Settings, change: Change, reason: str
) -> None:
    # An earlier osrlib accepted each of these adventures, so a database can have one.
    stored = ok(referee.post("/v1/adventures", json=barrow_document()), 201)
    document = barrow_document()
    change(document["payload"])
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute("UPDATE adventures SET document = ? WHERE id = ?", (json.dumps(document), stored["id"]))
    characters = [ok(referee.post("/v1/characters", json=FIGHTER), 201)["id"]]
    body = {"adventure_id": stored["id"], "character_ids": characters}
    refused = problem(referee.post("/v1/sessions", json=body), 422, "content_invalid")
    assert reason in refused["detail"]
    assert ok(referee.get("/v1/sessions"))["total"] == 0


# Character payloads


def class_ability_param(payload: dict[str, Any]) -> None:
    detection = next(ability for ability in load_classes().get("dwarf").abilities if ability.tag == "detect_room_traps")
    payload["custom_class"]["abilities"].append(
        detection.model_dump(mode="json") | {"params": {"chance_in_six": "two"}}
    )


def unknown_magic_item(payload: dict[str, Any]) -> None:
    payload["inventory"]["items"].append(
        {"instance_type": "magic_item", "instance_id": "magic-item-0099", "template_id": "no_such_sword"}
    )


def class_row_disagrees(payload: dict[str, Any]) -> None:
    payload["custom_class"]["progression"][0]["attack_bonus"] = 1


def carried_armour_disagrees(payload: dict[str, Any]) -> None:
    payload["inventory"]["items"].append({"instance_type": "item", "template": mismatched_leather(), "quantity": 1})


CHARACTERS_OSRLIB_REFUSES: dict[str, tuple[Change, str]] = {
    "class ability param": (class_ability_param, "chance_in_six"),
    "unknown magic item": (unknown_magic_item, "no_such_sword"),
    "class row thac0 and attack bonus disagree": (class_row_disagrees, "thac0 19 and attack_bonus 1"),
    "carried armour classes disagree": (carried_armour_disagrees, "ac 7 and ac_ascending 13"),
}
"""Changes to a character payload with a custom class that osrlib refuses when it loads it, and a part of the
reason it gives."""

CHARACTER_CASES = pytest.mark.parametrize(
    ("change", "reason"), CHARACTERS_OSRLIB_REFUSES.values(), ids=CHARACTERS_OSRLIB_REFUSES.keys()
)


def refused_character(change: Change) -> dict[str, Any]:
    """Return the document of a character with a custom class, changed."""
    document = two_list_caster()
    document["payload"]["custom_class"]["abilities"].pop()
    change(document["payload"])
    return document


@CHARACTER_CASES
def test_a_character_osrlib_refuses_is_content_invalid(referee: TestClient, change: Change, reason: str) -> None:
    document = refused_character(change)
    refused = problem(referee.post("/v1/characters/import", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    party = party_to_document([]) | {"payload": {"characters": [document["payload"]]}}
    refused = problem(
        referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, "party_document": party}), 422, "content_invalid"
    )
    assert reason in refused["detail"]
    saved = in_the_barrow()
    member = saved["payload"]["party_state"]["party"]["members"][0]
    member["class_id"], member["custom_class"] = document["payload"]["class_id"], document["payload"]["custom_class"]
    change(member)
    refused = problem(referee.post("/v1/saves/import", json=saved), 422, "content_invalid")
    assert reason in refused["detail"]
    assert ok(referee.get("/v1/characters"))["total"] == 0
    assert ok(referee.get("/v1/sessions"))["total"] == 0
    assert ok(referee.get("/v1/saves"))["total"] == 0


@CHARACTER_CASES
def test_a_stored_character_osrlib_refuses_is_content_invalid(
    referee: TestClient, keyed_settings: Settings, change: Change, reason: str
) -> None:
    # An earlier osrlib accepted each of these characters, so a database can have one.
    stored = ok(referee.post("/v1/characters", json=FIGHTER), 201)
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute(
            "UPDATE characters SET document = ? WHERE id = ?", (json.dumps(refused_character(change)), stored["id"])
        )
    for response in (
        referee.get(f"/v1/characters/{stored['id']}"),
        referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": [stored["id"]]}),
    ):
        assert reason in problem(response, 422, "content_invalid")["detail"]
    assert ok(referee.get("/v1/sessions"))["total"] == 0


# Save payloads


def bad_map_key(payload: dict[str, Any]) -> None:
    payload["adventure_state"]["dungeon"]["explored"]["barrow"] = [[0, 0]]


def member_without_id(payload: dict[str, Any]) -> None:
    payload["party_state"]["party"]["members"][0]["id"] = None


def members_with_one_id(payload: dict[str, Any]) -> None:
    payload["party_state"]["party"]["members"][1]["id"] = payload["party_state"]["party"]["members"][0]["id"]


def exploring_in_town(payload: dict[str, Any]) -> None:
    payload["adventure_state"]["dungeon"]["location"] = {"kind": "town"}


def provisions_day_off_the_clock(payload: dict[str, Any]) -> None:
    payload["party_state"]["provisions_day"] = payload["party_state"]["provisions_day"] + 5


def keyed_group_without_its_monster(payload: dict[str, Any]) -> None:
    payload["adventure_state"]["dungeon"]["keyed_groups"] = {"barrow:1:guard_room": [{"monster_ids": ["monster-0999"]}]}


def wrong_type(*path: str, value: object) -> tuple[Change, str]:
    """Return a change that sets the field at `path` in a save payload to `value`, and the path osrlib reports."""

    def apply(payload: dict[str, Any]) -> None:
        parent = payload
        for key in path[:-1]:
            parent = parent[key]
        parent[path[-1]] = value

    return apply, ".".join(path)


WRONG_TYPES_OSRLIB_REFUSES: dict[str, tuple[Change, str]] = {
    # Each of these made osrlib 2.13.0's load_game raise AttributeError, so the import returned 500 internal_error.
    "listener_state is a list": wrong_type("adventure_state", "listener_state", value=[]),
    "listener_state is a number": wrong_type("adventure_state", "listener_state", value=1),
    "listener_state is null": wrong_type("adventure_state", "listener_state", value=None),
    "quests is a string": wrong_type("adventure_state", "quests", value="x"),
    "quests is a list": wrong_type("adventure_state", "quests", value=[]),
    "rng_streams is a number": wrong_type("run", "rng_streams", value=0),
    "rng_streams is a string": wrong_type("run", "rng_streams", value="x"),
    "deprivation is a number": wrong_type("party_state", "deprivation", value=0.5),
    "deprivation is a string": wrong_type("party_state", "deprivation", value="x"),
    "death_records is a number": wrong_type("party_state", "death_records", value=1),
    "last_prepared_sleep is a string": wrong_type("party_state", "last_prepared_sleep", value="x"),
    "last_prepared_sleep is false": wrong_type("party_state", "last_prepared_sleep", value=False),
    # Each of these loaded in osrlib 2.13.0, and the referee view then returned 500 internal_error.
    "heard_areas has numbers": wrong_type("adventure_state", "heard_areas", value=[99, 99]),
    "alerted_areas has numbers": wrong_type("adventure_state", "alerted_areas", value=[0, 0]),
    "a flag is a list": wrong_type("adventure_state", "flags", "door", value=[1]),
    # osrlib 2.13.0 read each of these silently.
    "fired_triggers is a string": wrong_type("adventure_state", "fired_triggers", value="abc"),
    "flags is a list": wrong_type("adventure_state", "flags", value=[]),
    "monsters is a list": wrong_type("adventure_state", "monsters", value=[]),
    "npcs is a list": wrong_type("adventure_state", "npcs", value=[]),
    "journal is a map": wrong_type("adventure_state", "journal", value={}),
    "defeated_monsters is a map": wrong_type("party_state", "expedition", "defeated_monsters", value={}),
    "command_log is a map": wrong_type("run", "command_log", value={}),
    "event_log is a map": wrong_type("run", "event_log", value={}),
    "a listener_state entry is a list of pairs": (
        wrong_type("adventure_state", "listener_state", "osrlib.interpreter", value=[["a", 1]])[0],
        "adventure_state.listener_state.osrlib.interpreter",
    ),
    "noise_since_check is a number": wrong_type("adventure_state", "noise_since_check", value=7),
}
"""Changes that give a field of a save payload the wrong JSON type, and the path that osrlib's refusal names."""


def logged_command(command: dict[str, Any]) -> Change:
    """Return a change that appends a command to a save payload's command log."""

    def apply(payload: dict[str, Any]) -> None:
        payload["run"]["command_log"].append(command)

    return apply


def logged_dusk_with_the_code_of_dawn(payload: dict[str, Any]) -> None:
    event = {"event_type": "dawn_dusk", "code": "session.time.dawn", "moment": "dusk", "rounds_total": 3600}
    payload["run"]["event_log"].append(event | {"visibility": "referee"})


SAVES_OSRLIB_REFUSES: dict[str, tuple[Change, str]] = {
    **WRONG_TYPES_OSRLIB_REFUSES,
    "saved effect param": (add_effect("light", {"light_radius_feet": "far"}), "light_radius_feet"),
    "saved effect flag": (add_effect("darkness", {"blocks_infravision": "yes"}), "blocks_infravision"),
    "unknown magic item": (
        lambda payload: unknown_magic_item(payload["party_state"]["party"]["members"][0]),
        "no_such_sword",
    ),
    "map key": (bad_map_key, "{dungeon}:{level}"),
    "member without an id": (member_without_id, "has no id"),
    "two members with one id": (members_with_one_id, "more than one member"),
    "provisions day": (provisions_day_off_the_clock, "provisions_day"),
    "exploring in town": (exploring_in_town, "isn't in a dungeon"),
    "bundled spell with no missiles": (
        lambda payload: add_spell("magic_missile", "missiles_base", 0)(payload["adventure"]),
        "can't be below 1",
    ),
    "bundled monster whose armour classes disagree": (
        lambda payload: add_monster("goblin", monster_field("ac_ascending", 14))(payload["adventure"]),
        "ac 6 and ac_ascending 14",
    ),
    "bundled breath that covers nobody": (
        lambda payload: add_monster("black_dragon", ability_param("breath_weapon", "length_feet", 0))(
            payload["adventure"]
        ),
        "covers nobody",
    ),
    "carried armour classes disagree": (
        lambda payload: carried_armour_disagrees(payload["party_state"]["party"]["members"][0]),
        "ac 7 and ac_ascending 13",
    ),
    "keyed group names a missing monster": (keyed_group_without_its_monster, "monster-0999"),
    "bundled level light that is neither dark nor daylight": (
        lambda payload: dusk_level(payload["adventure"]),
        "light",
    ),
    "bundled trap chance above 6 in 6": (lambda payload: touchy_trap(payload["adventure"]), "chance_in_six"),
    "bundled breath uses per day that is a boolean": (
        lambda payload: add_monster("black_dragon", ability_param("breath_weapon", "uses_per_day", True))(
            payload["adventure"]
        ),
        "uses_per_day",
    ),
    "bundled trigger chance of 6 in 6": (
        lambda payload: trigger_with(chance_in_six=6)(payload["adventure"]),
        "chance_in_six",
    ),
    "bundled trigger that advances time by a count and by dice": (
        lambda payload: trigger_with(consequences=[BOTH_TIME_FORMS])(payload["adventure"]),
        "exactly one of n or n_dice",
    ),
    "logged advance of time by a count and by dice": (logged_command(BOTH_TIME_FORMS), "malformed command"),
    "logged evasion that wedges no door": (
        logged_command({"command_type": "evade", "spike": True}),
        "malformed command",
    ),
    "logged dusk with the code of dawn": (logged_dusk_with_the_code_of_dawn, "doesn't match moment"),
}
"""Changes to a save payload that osrlib refuses when it loads it, and a part of the reason it gives."""

SAVE_CASES = pytest.mark.parametrize(
    ("change", "reason"), SAVES_OSRLIB_REFUSES.values(), ids=SAVES_OSRLIB_REFUSES.keys()
)


@SAVE_CASES
def test_a_save_osrlib_refuses_is_content_invalid(referee: TestClient, change: Change, reason: str) -> None:
    document = in_the_barrow()
    change(document["payload"])
    refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    assert ok(referee.get("/v1/saves"))["total"] == 0


def test_a_save_whose_encounter_names_a_missing_monster_is_content_invalid(referee: TestClient) -> None:
    oracle = Oracle(roll_characters())
    for command in (ENTER, EAST, EAST):
        assert oracle.execute(command)["accepted"]
    document = save_game(oracle.game)
    assert document["payload"]["run"]["mode"] == "encounter"
    document["payload"]["run"]["encounter"]["groups"][0]["monster_ids"].append("monster-0999")
    refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
    assert "monster-0999" in refused["detail"]


def test_a_save_whose_battle_hides_a_missing_member_is_content_invalid(referee: TestClient) -> None:
    # osrlib 2.13.0 loaded such a save, and the next battle round raised ValueError, which bxapi reported as 500.
    oracle = Oracle(roll_characters())
    for command in TO_BATTLE:
        assert oracle.execute(command)["accepted"]
    document = save_game(oracle.game)
    assert document["payload"]["run"]["mode"] == "battle"
    document["payload"]["run"]["battle"]["hiding"] = {"character-0099": True}
    refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
    assert "character-0099" in refused["detail"]
    assert ok(referee.get("/v1/saves"))["total"] == 0


@SAVE_CASES
def test_a_stored_save_osrlib_refuses_is_unreadable(
    player: TestClient, referee: TestClient, keyed_settings: Settings, change: Change, reason: str
) -> None:
    # A database can have such a save only if someone edited it, or if an earlier osrlib wrote it.
    session_id = entered(referee)
    created = save(referee, session_id)
    document = in_the_barrow()
    change(document["payload"])
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute("UPDATE saves SET document = ? WHERE id = ?", (json.dumps(document), created["id"]))
        connection.execute(
            "UPDATE sessions SET document = ?, revision = revision + 1 WHERE id = ?", (json.dumps(document), session_id)
        )
    problem(referee.post(f"/v1/saves/{created['id']}/restore"), 500, "session_unreadable")
    for response in (
        player.get(f"/v1/sessions/{session_id}/view"),
        player.post(f"/v1/sessions/{session_id}/commands", json=EAST),
    ):
        unreadable = problem(response, 500, "session_unreadable")
        assert reason not in unreadable["detail"]
