"""Start tactical battles and check turn previews against osrlib."""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, Character, create_character
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.core.spells import MemorizedSpell
from osrlib.crawl import tactical
from osrlib.crawl.adventure import Adventure, TownSpec
from osrlib.crawl.commands import SessionMode, TacticalAction
from osrlib.crawl.dungeon import DungeonSpec, Edge, EdgeKind, LevelSpec

from tests.support.scenario import Scenario
from tests.support.sessions import ENGAGE, ok, opened_at

__all__ = [
    "CORRIDOR",
    "DECLARE",
    "SEED",
    "SPAWN_GOBLINS",
    "TACTICAL",
    "area_preview",
    "armed_party",
    "round_preview",
    "session_url",
    "start_fight",
    "tactical_party",
    "tactical_view",
    "turn_preview",
]

SEED = 9
TACTICAL = Ruleset(combat_mode="tactical")
DECLARE = {"command_type": "declare_tactical_round"}
SPAWN_GOBLINS = {"command_type": "spawn_monsters", "template_id": "goblin", "count_fixed": 3, "distance_feet": 40}


def _lit_corridor() -> Adventure:
    """Return an adventure whose one level is a daylit corridor 20 cells long, so the party sees what it fights."""
    corridor = LevelSpec(
        number=1,
        width=20,
        height=1,
        entrance=(0, 0),
        light="daylight",
        edges={f"{x},0:west": Edge(kind=EdgeKind.OPEN) for x in range(1, 20)},
    )
    crypt = DungeonSpec(id="crypt", name="The Old Crypt", levels=(corridor,))
    return Adventure(name="A First Delve", town=TownSpec(name="Startingdale"), dungeons=(crypt,))


CORRIDOR = _lit_corridor()


def tactical_party(*members: tuple[str, str]) -> list[Character]:
    stream = RngStreams(master_seed=7).get(CHARACTER_CREATION_STREAM)
    party = []
    for name, class_id in members:
        made = create_character(
            name=name,
            class_id=class_id,
            alignment=Alignment.LAWFUL,
            ruleset=TACTICAL,
            stream=stream,
            starting_spell_ids=["sleep"] if class_id == "magic_user" else (),
        ).character
        if class_id == "magic_user":
            # The tests give her a fire ball to aim, whatever her level.
            made.memorized_spells = (MemorizedSpell(spell_id="fire_ball"),)
        party.append(made)
    return party


def armed_party(player: TestClient, referee: TestClient, *, ruleset: Ruleset = TACTICAL) -> Scenario:
    """Return a session of a fighter and a thief, armed, standing in the lit corridor and facing east."""
    scenario = Scenario(
        player,
        referee,
        tactical_party(("Hild", "fighter"), ("Wat", "thief")),
        adventure=CORRIDOR,
        seed=SEED,
        ruleset=ruleset,
    )
    gear = {scenario.members[0]: ("sword", "chainmail", "shield"), scenario.members[1]: ("short_sword", "leather")}
    for member_id, items in gear.items():
        for item_id in items:
            scenario.accept({"command_type": "grant_item", "character_id": member_id, "item_id": item_id})
            scenario.accept({"command_type": "equip_item", "character_id": member_id, "item_id": item_id})
    scenario.play(
        {"command_type": "enter_dungeon", "dungeon_id": "crypt"}, {"command_type": "turn_party", "facing": "east"}
    )
    return scenario


def start_fight(scenario: Scenario) -> dict[str, Any]:
    """Spawn three goblins as the referee, open the battle if the goblins didn't, and return the last outcome."""
    outcome = scenario.accept(SPAWN_GOBLINS)
    assert opened_at(outcome) == [SPAWN_GOBLINS["distance_feet"]]
    if outcome["mode"] == SessionMode.ENCOUNTER:
        outcome = scenario.accept(ENGAGE)
    assert outcome["mode"] == SessionMode.TACTICAL
    return outcome


def session_url(scenario: Scenario, path: str = "") -> str:
    return f"/v1/sessions/{scenario.id}{path}"


def tactical_view(scenario: Scenario) -> dict[str, Any]:
    """Return the player view's `encounter.tactical`, after checking the view against the oracle's."""
    return scenario.view()["encounter"]["tactical"]


def turn_preview(scenario: Scenario, member_id: str) -> dict[str, Any]:
    """Return a member's turn preview, after checking it against osrlib's for the oracle."""
    preview = ok(scenario.player.get(session_url(scenario, f"/tactical-turns/{member_id}/preview")))
    assert preview == tactical.preview_tactical_turn(scenario.oracle.game, member_id).model_dump(mode="json")
    return preview


def round_preview(scenario: Scenario) -> dict[str, Any]:
    """Return the declaration preview, after checking it against osrlib's for the oracle."""
    preview = ok(scenario.player.get(session_url(scenario, "/tactical-round/preview")))
    assert preview == tactical.preview_tactical_declaration(scenario.oracle.game).model_dump(mode="json")
    return preview


def area_preview(scenario: Scenario, action: dict[str, Any]) -> dict[str, Any]:
    """Return an action's area preview, after checking it against osrlib's for the oracle."""
    preview = ok(scenario.player.post(session_url(scenario, "/tactical-area/preview"), json=action))
    expected = tactical.preview_tactical_area(scenario.oracle.game, TacticalAction.model_validate(action))
    assert preview == expected.model_dump(mode="json")
    return preview
