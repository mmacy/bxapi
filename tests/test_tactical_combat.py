"""A tactical battle, fought on a grid of 5-foot squares, through the API.

The tests play each battle through [`Scenario`][tests.scenario.Scenario], which checks every command outcome
against an osrlib session that plays the same commands, and they compare each preview with what osrlib returns for
that session.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, Character, create_character
from osrlib.core.effects import Condition, EffectDefinition
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.core.spells import MemorizedSpell
from osrlib.core.tactical import distance_feet
from osrlib.crawl import tactical
from osrlib.crawl.adventure import Adventure, TownSpec
from osrlib.crawl.commands import ALL_COMMAND_CLASSES, SessionMode, TacticalAction
from osrlib.crawl.dungeon import DungeonSpec, Edge, EdgeKind, LevelSpec
from osrlib.crawl.session import GameSession
from osrlib.errors import ContentValidationError
from osrlib.persistence import save_game

from bxapi.session_manager import MAX_PARTY_SIZE

from .conftest import problem_without_id
from .scenario import Scenario, event_codes, rejection_codes
from .test_sessions import EAST, ENGAGE, ENTER, TO_BATTLE, Oracle, ok, opened_at, problem, roll_characters, start

SEED = 9
TACTICAL = Ruleset(combat_mode="tactical")
DEFAULT_COMBAT_MODE = Ruleset().combat_mode
"""osrlib's default `combat_mode`, the battle fought without a map."""
DECLARE = {"command_type": "declare_tactical_round"}
END_TURNS = {"command_type": "end_tactical_turn"}
SPAWN_GOBLINS = {"command_type": "spawn_monsters", "template_id": "goblin", "count_fixed": 3, "distance_feet": 40}
HALL = {"width": 16, "height": 4}
"""A battlefield a referee supplies: a hall 80 feet by 20 feet."""
TACTICAL_PLAY_COMMANDS = ["declare_tactical_round", "move_combatant", "end_tactical_turn", "take_tactical_action"]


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


def _dark_cave() -> Adventure:
    """Return an adventure whose one level is dark: a corridor 20 cells long with open ground south of it.

    One cell of the southern row, 40 feet east of the entrance, is solid rock: the squares `[8, 2]`, `[9, 2]`,
    `[8, 3]`, and `[9, 3]`. A torch at the entrance doesn't reach it.
    """
    rock = 4
    edges = {f"{x},0:west": Edge(kind=EdgeKind.OPEN) for x in range(1, 20)}
    edges |= {f"{x},1:west": Edge(kind=EdgeKind.OPEN) for x in range(1, 20) if rock not in (x, x - 1)}
    edges |= {f"{x},1:north": Edge(kind=EdgeKind.OPEN) for x in range(20) if x != rock}
    cave = LevelSpec(number=1, width=20, height=2, entrance=(0, 0), edges=edges)
    crypt = DungeonSpec(id="crypt", name="The Old Crypt", levels=(cave,))
    return Adventure(name="A First Delve", town=TownSpec(name="Startingdale"), dungeons=(crypt,))


CAVE = _dark_cave()
ROCK = [8, 2]
"""The first square of the cave's rock that a member who walks east along the row `y = 2` comes to."""


def _party(*members: tuple[str, str]) -> list[Character]:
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
        player, referee, _party(("Hild", "fighter"), ("Wat", "thief")), adventure=CORRIDOR, seed=SEED, ruleset=ruleset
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


def _in_battle(player: TestClient, referee: TestClient, *, ruleset: Ruleset = TACTICAL) -> Scenario:
    scenario = armed_party(player, referee, ruleset=ruleset)
    start_fight(scenario)
    return scenario


def session_url(scenario: Scenario, path: str = "") -> str:
    return f"/v1/sessions/{scenario.id}{path}"


def tactical_view(scenario: Scenario) -> dict[str, Any]:
    """Return the player view's `encounter.tactical`, after checking the view against the oracle's."""
    return scenario.view()["encounter"]["tactical"]


def _round_preview(scenario: Scenario) -> dict[str, Any]:
    """Return the declaration preview, after checking it against osrlib's for the oracle."""
    preview = ok(scenario.player.get(session_url(scenario, "/tactical-round/preview")))
    assert preview == tactical.preview_tactical_declaration(scenario.oracle.game).model_dump(mode="json")
    return preview


def turn_preview(scenario: Scenario, member_id: str) -> dict[str, Any]:
    """Return a member's turn preview, after checking it against osrlib's for the oracle."""
    preview = ok(scenario.player.get(session_url(scenario, f"/tactical-turns/{member_id}/preview")))
    assert preview == tactical.preview_tactical_turn(scenario.oracle.game, member_id).model_dump(mode="json")
    return preview


def _area_preview(scenario: Scenario, action: dict[str, Any]) -> dict[str, Any]:
    """Return an action's area preview, after checking it against osrlib's for the oracle."""
    preview = ok(scenario.player.post(session_url(scenario, "/tactical-area/preview"), json=action))
    expected = tactical.preview_tactical_area(scenario.oracle.game, TacticalAction.model_validate(action))
    assert preview == expected.model_dump(mode="json")
    return preview


def _path(preview: dict[str, Any], square: list[int]) -> list[list[int]]:
    """Build the path to a square a turn preview offers, by following each `via` back to the member's square."""
    vias = {tuple(move["square"]): move["via"] for move in preview["moves"]}
    vias |= {tuple(passed): via for passed, via in preview["pass_through"]}
    path = [square]
    while tuple(path[-1]) in vias:
        path.append(vias[tuple(path[-1])])
    return path[::-1]


def _attack(member_id: str, option: dict[str, Any]) -> dict[str, Any]:
    action = {
        "character_id": member_id,
        "action": "attack",
        "targets": [option["target_id"]],
        "weapon_id": option["weapon_id"],
        "ammunition_id": option["ammunition_id"],
        "back_stab": option["back_stab"] is not None,
    }
    return {"command_type": "take_tactical_action", "action": action}


def _steps_apart(a: list[int], b: list[int]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


def _next_command(scenario: Scenario) -> dict[str, Any]:
    """Choose the party's next command from the view and the previews alone, as a client does.

    Between rounds, the party declares nothing. In a round, each member with nobody to attack moves to the offered
    square nearest a monster, then each member attacks, and then the party ends its turns.
    """
    field = tactical_view(scenario)
    if not field["round_open"]:
        _round_preview(scenario)
        return DECLARE
    monsters = [combatant["square"] for combatant in field["combatants"] if combatant["side"] == "monsters"]
    previews = [turn_preview(scenario, member_id) for member_id in field["acting"]]
    for preview in previews:
        if not preview["attacks"] and preview["moves"] and monsters:
            nearest = min(
                preview["moves"],
                key=lambda move: (min(_steps_apart(move["square"], monster) for monster in monsters), move["cost"]),
            )
            path = _path(preview, nearest["square"])
            assert path == [list(square) for square in _oracle_path(scenario, preview["character_id"], nearest)]
            return {"command_type": "move_combatant", "character_id": preview["character_id"], "path": path}
    for preview in previews:
        if preview["attacks"]:
            return _attack(preview["character_id"], preview["attacks"][0])
    return END_TURNS


def _oracle_path(scenario: Scenario, member_id: str, move: dict[str, Any]) -> tuple[tuple[int, int], ...]:
    """Return the path osrlib's `TacticalTurnPreview.path` plans to a move's square."""
    planned = tactical.preview_tactical_turn(scenario.oracle.game, member_id).path(tuple(move["square"]))
    assert planned is not None
    return planned


def _preview_command(client: TestClient, scenario: Scenario, command: dict[str, Any]) -> dict[str, Any]:
    return ok(client.post(session_url(scenario, "/commands/preview"), json=command))


# Starting a session, and the operations that already existed


def test_a_session_takes_the_tactical_ruleset_fields(player: TestClient, referee: TestClient) -> None:
    fields = {"combat_mode": "tactical", "tactical_side_turns": "combatants", "back_stab_engaged_foe": False}
    session = start(player, party_document=None, seed=None, character_ids=_stored(referee), ruleset=fields)
    save = ok(player.post(f"/v1/sessions/{session['id']}/saves"), 201)
    ruleset = ok(referee.get(f"/v1/saves/{save['id']}/document"))["payload"]["ruleset"]
    assert {name: ruleset[name] for name in fields} == fields

    default = start(player, party_document=None, seed=None, character_ids=_stored(referee))
    save = ok(player.post(f"/v1/sessions/{default['id']}/saves"), 201)
    assert ok(referee.get(f"/v1/saves/{save['id']}/document"))["payload"]["ruleset"]["combat_mode"] == (
        DEFAULT_COMBAT_MODE
    )


def _stored(referee: TestClient) -> list[str]:
    return [ok(referee.post("/v1/characters/import", json=made.to_document()), 201)["id"] for made in roll_characters()]


def test_an_unknown_combat_mode_is_a_validation_error(player: TestClient, referee: TestClient) -> None:
    body = {"adventure_id": "builtin-barrow", "character_ids": _stored(referee), "ruleset": {"combat_mode": "hexes"}}
    found = problem(player.post("/v1/sessions", json=body), 422, "validation_error")
    assert found["errors"][0]["loc"] == ["body", "ruleset", "combat_mode"]


def test_session_info_and_the_commands_list_follow_a_tactical_battle(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    info = ok(player.get(session_url(scenario)))
    assert info["mode"] == "tactical" and not info["ended"]
    listed = ok(player.get("/v1/sessions", params={"mode": "tactical"}))
    assert [item["id"] for item in listed["items"]] == [scenario.id]
    assert ok(player.get("/v1/sessions", params={"mode": "battle"}))["total"] == 0

    legal = {
        command_class.model_fields["command_type"].default
        for command_class in ALL_COMMAND_CLASSES
        if SessionMode.TACTICAL in command_class.allowed_modes
    }
    for_player = ok(player.get(session_url(scenario, "/commands")))
    assert for_player["mode"] == "tactical"
    assert [choice["command_type"] for choice in for_player["commands"]] == TACTICAL_PLAY_COMMANDS
    for_referee = {
        choice["command_type"]: choice["kind"]
        for choice in ok(referee.get(session_url(scenario, "/commands")))["commands"]
    }
    assert set(for_referee) == legal
    assert for_referee["set_battlefield"] == "referee"
    assert {kind for name, kind in for_referee.items() if name in TACTICAL_PLAY_COMMANDS} == {"play"}

    catalog = ok(player.get("/v1/rules/commands", params={"mode": "tactical", "kind": "play"}))
    assert [entry["command_type"] for entry in catalog["items"]] == TACTICAL_PLAY_COMMANDS


def test_the_player_view_has_the_battle_on_the_grid(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    encounter = scenario.view()["encounter"]
    field = encounter["tactical"]
    assert encounter["declarers"] == [] and encounter["ranks"] == []
    assert not field["round_open"] and field["round"] == 0 and field["acting"] == []
    sides = [combatant["side"] for combatant in field["combatants"]]
    assert sides == ["party", "party", "monsters", "monsters", "monsters"]
    # The session builds this battlefield from the map, so the view gives the seen squares and no size.
    assert field["width"] is None and field["height"] is None and field["origin"] is None
    assert all(combatant["square"] in field["seen"] for combatant in field["combatants"])
    assert set(field["movement_left"]) == set(scenario.members)


def test_a_groups_distance_is_measured_on_the_grid(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)

    def distance() -> int | None:
        """Return the goblins' `distance_feet`, after checking it against the squares the view shows."""
        encounter = scenario.view()["encounter"]
        sides: dict[str, list[tuple[int, int]]] = {"party": [], "monsters": []}
        for combatant in encounter["tactical"]["combatants"]:
            sides[combatant["side"]].append(tuple(combatant["square"]))
        [group] = encounter["groups"]
        assert group["distance_feet"] == min(distance_feet(a, b) for a in sides["party"] for b in sides["monsters"])
        return group["distance_feet"]

    opened = distance()
    scenario.accept(DECLARE)
    member_id = tactical_view(scenario)["acting"][0]
    preview = turn_preview(scenario, member_id)
    # A move that ends beside a goblin leaves the group 5 feet away, whatever distance the encounter opened at.
    beside = next(move for move in preview["moves"] if move["ends_move"])
    scenario.accept(
        {"command_type": "move_combatant", "character_id": member_id, "path": _path(preview, beside["square"])}
    )
    assert opened is not None and distance() == 5 < opened


def test_a_battle_without_the_ruleset_field_is_not_tactical(player: TestClient, referee: TestClient) -> None:
    scenario = armed_party(player, referee, ruleset=Ruleset())
    outcome = scenario.accept(SPAWN_GOBLINS)
    assert opened_at(outcome) == [SPAWN_GOBLINS["distance_feet"]]
    if outcome["mode"] == SessionMode.ENCOUNTER:
        outcome = scenario.accept(ENGAGE)
    assert outcome["mode"] == SessionMode.BATTLE
    assert scenario.view()["encounter"]["tactical"] is None
    scenario.refuse(DECLARE, "session.command.wrong_mode")


# A whole battle


def test_a_seeded_tactical_battle_plays_from_the_first_round_to_its_end(
    player: TestClient, referee: TestClient
) -> None:
    scenario = armed_party(player, referee)
    opened = start_fight(scenario)
    assert ("battlefield_set", "tactical.field.derived") in event_codes(opened)
    assert event_codes(opened).count(("combatant_placed", "tactical.combatant.placed")) == 5

    sent: list[str] = []
    for _ in range(100):
        if ok(player.get(session_url(scenario)))["mode"] != SessionMode.TACTICAL:
            break
        command = _next_command(scenario)
        revision = ok(player.get(session_url(scenario)))["revision"]
        # The preview says the session accepts the command, and the session then does.
        assert _preview_command(player, scenario, command) == {"rejections": [], "revision": revision}
        outcome = scenario.accept(command, expected_revision=revision)
        assert outcome["revision"] == revision + 1
        sent.append(command["command_type"])
    else:
        pytest.fail("the battle didn't end in 100 commands")

    assert set(sent) == set(TACTICAL_PLAY_COMMANDS)
    final = ok(player.get(session_url(scenario)))
    # With this seed, the party kills one goblin and the other two fail their morale and run.
    assert final["mode"] == scenario.oracle.game.mode.value == SessionMode.EXPLORING
    assert scenario.view()["encounter"] is None
    log = scenario.log()
    assert [event["code"] for event in log if event["event_type"] == "battle_ended"] == ["battle.ended.victory"]
    types = {event["event_type"] for event in log}
    assert {
        "battlefield_set",
        "combatant_placed",
        "tactical_round",
        "tactical_initiative_rolled",
        "tactical_turn",
        "combatant_moved",
        "combatant_faced",
        "combatant_left",
        "attack_rolled",
    } <= types
    rounds = [event for event in log if event["event_type"] == "tactical_round"]
    assert [event["code"] for event in rounds[:2]] == ["tactical.round.opened", "tactical.round.ended"]


# The previews


def test_the_declaration_preview_lists_each_members_choices(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    preview = _round_preview(scenario)
    assert preview["rejection"] is None
    assert [option["character_id"] for option in preview["members"]] == scenario.members
    assert preview["members"][0]["weapons"] == ["sword"]
    assert "avert_eyes" in preview["members"][0]["gaze_defenses"]

    scenario.accept(DECLARE)
    during = _round_preview(scenario)
    assert during["rejection"]["code"] == "tactical.round.already_open" and during["members"] == []


def test_the_turn_preview_offers_what_the_session_accepts(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    fighter = scenario.members[0]
    between = turn_preview(scenario, fighter)
    assert between["rejection"] == {"code": "tactical.round.not_open", "params": {}}
    assert between["moves"] == [] and between["attacks"] == []

    scenario.accept(DECLARE)
    field = tactical_view(scenario)
    assert fighter in field["acting"]
    preview = turn_preview(scenario, fighter)
    assert preview["rejection"] is None and preview["moves"]
    start_square = next(combatant["square"] for combatant in field["combatants"] if combatant["id"] == fighter)
    for move in preview["moves"]:
        path = _path(preview, move["square"])
        assert path[0] == start_square and path[-1] == move["square"]
        assert path == [list(square) for square in _oracle_path(scenario, fighter, move)]
        assert move["movement_left"] == field["movement_left"][fighter] - move["cost"]
    # The other member's square is one a path crosses and no move ends on.
    other = next(combatant["square"] for combatant in field["combatants"] if combatant["id"] == scenario.members[1])
    assert other in [passed for passed, _ in preview["pass_through"]]
    assert other not in [move["square"] for move in preview["moves"]]

    stopping = next(move for move in preview["moves"] if move["ends_move"])
    moved = scenario.accept(
        {"command_type": "move_combatant", "character_id": fighter, "path": _path(preview, stopping["square"])}
    )
    assert ("combatant_moved", "tactical.combatant.moved") in event_codes(moved)
    after = turn_preview(scenario, fighter)
    assert after["move_rejection"]["code"] == "tactical.move.in_melee" and after["moves"] == []
    assert after["attacks"] and {option["kind"] for option in after["attacks"]} == {"melee"}
    struck = scenario.accept(_attack(fighter, after["attacks"][0]))
    assert "attack_rolled" in [event_type for event_type, _ in event_codes(struck)]
    assert turn_preview(scenario, fighter)["rejection"]["code"] == "tactical.turn.finished"


def test_the_turn_preview_answers_404_for_an_id_that_is_no_member(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    scenario.accept(DECLARE)
    # A monster's id and an id of nothing get the same answer, so the response says nothing about the monsters.
    for unknown in ("monster-0001", "character-0099"):
        found = problem(player.get(session_url(scenario, f"/tactical-turns/{unknown}/preview")), 404, "not_found")
        assert (found["resource"], found["id"]) == ("member", unknown)


def test_the_area_preview_shows_where_a_fire_ball_falls(player: TestClient, referee: TestClient) -> None:
    party = _party(("Hild", "fighter"), ("Ysolde", "magic_user"))
    scenario = Scenario(player, referee, party, adventure=CORRIDOR, seed=2, ruleset=TACTICAL)
    fighter, mage = scenario.members
    scenario.accept({"command_type": "enter_dungeon", "dungeon_id": "crypt"})
    spawned = scenario.accept(SPAWN_GOBLINS | {"distance_feet": 10})
    assert opened_at(spawned) == [10]
    hall = {"command_type": "set_battlefield", "battlefield": HALL, "party_anchor": [6, 1], "monster_anchor": [7, 1]}
    supplied = scenario.accept(hall)
    assert event_codes(supplied)[0][0] == "battlefield_set"
    if spawned["mode"] == SessionMode.ENCOUNTER:
        scenario.accept(ENGAGE)
    field = tactical_view(scenario)
    # A battlefield the referee supplies is shown whole, with its size.
    assert (field["width"], field["height"], field["seen"]) == (HALL["width"], HALL["height"], None)

    assert {"spell_id": "fire_ball", "reversed": False} in _round_preview(scenario)["members"][1]["spells"]
    scenario.accept(DECLARE | {"declarations": [{"character_id": mage, "spell_id": "fire_ball"}]})
    assert tactical_view(scenario)["casting"] == [mage]
    option = next(option for option in turn_preview(scenario, mage)["magic"] if option["action"] == "cast")
    assert option["aim"]["kind"] == "point" and option["rejection"] is None
    cast = {name: option[name] for name in ("action", "spell_id", "spell_mode", "reversed")} | {"character_id": mage}

    near = _area_preview(scenario, cast | {"aim": [8, 1]})
    far = _area_preview(scenario, cast | {"aim": [12, 1]})
    assert near["rejections"] == [] and far["rejections"] == []
    assert near["squares"] and [8, 1] in near["squares"] and [12, 1] in far["squares"]
    # Aimed beside the party, the blast takes the members too. Farther off, it takes only goblins.
    assert {fighter, mage} <= set(near["affected"])
    assert not {fighter, mage} & set(far["affected"])
    missing = _area_preview(scenario, cast)
    assert rejection_codes(missing) == ["tactical.aim.missing"] and missing["squares"] == []
    assert rejection_codes(_area_preview(scenario, cast | {"character_id": fighter, "aim": [8, 1]})) != []

    burned = scenario.accept({"command_type": "take_tactical_action", "action": cast | {"aim": [12, 1]}})
    assert event_codes(burned)[0][0] == "spell_cast"


@pytest.mark.parametrize("ruleset", [Ruleset(), TACTICAL], ids=["town", "exploring"])
def test_the_tactical_previews_need_a_tactical_battle(
    player: TestClient, referee: TestClient, ruleset: Ruleset
) -> None:
    session = start(referee, ruleset=ruleset.model_dump(mode="json"))
    if ruleset is TACTICAL:
        ok(player.post(f"/v1/sessions/{session['id']}/commands", json=ENTER))
    mode = ok(player.get(f"/v1/sessions/{session['id']}"))["mode"]
    action = {"character_id": "character-0001", "action": "hide"}
    requests = [
        player.get(f"/v1/sessions/{session['id']}/tactical-round/preview"),
        player.get(f"/v1/sessions/{session['id']}/tactical-turns/character-0001/preview"),
        player.post(f"/v1/sessions/{session['id']}/tactical-area/preview", json=action),
    ]
    for response in requests:
        found = problem(response, 409, "wrong_mode")
        assert found["mode"] == mode
        assert found["required_mode"] == "tactical"
        assert found["detail"] == f"The session is in {mode!r} mode, not 'tactical'."
    assert ok(player.get(f"/v1/sessions/{session['id']}"))["revision"] == session["revision"] + (ruleset is TACTICAL)


def test_each_kind_of_battle_refuses_the_previews_of_the_other(player: TestClient, referee: TestClient) -> None:
    plain = start(referee)
    for command in TO_BATTLE:
        ok(player.post(f"/v1/sessions/{plain['id']}/commands", json=command))
    assert ok(player.get(f"/v1/sessions/{plain['id']}"))["mode"] == "battle"
    ok(player.post(f"/v1/sessions/{plain['id']}/battle-round/preview", json={"declarations": []}))
    refused = problem(player.get(f"/v1/sessions/{plain['id']}/tactical-round/preview"), 409, "wrong_mode")
    assert (refused["mode"], refused["required_mode"]) == ("battle", "tactical")

    scenario = _in_battle(player, referee)
    refused = problem(
        player.post(session_url(scenario, "/battle-round/preview"), json={"declarations": []}), 409, "wrong_mode"
    )
    assert (refused["mode"], refused["required_mode"]) == ("tactical", "battle")
    assert refused["detail"] == "The session is in 'tactical' mode, not 'battle'."
    scenario.refuse({"command_type": "resolve_battle_round", "declarations": []}, "session.command.wrong_mode")


def test_the_previews_of_another_clients_session_are_404(
    player: TestClient, referee: TestClient, other: TestClient
) -> None:
    scenario = _in_battle(player, referee)
    action = {"character_id": scenario.members[0], "action": "hide"}
    requests = [
        other.get(session_url(scenario, "/tactical-round/preview")),
        other.get(session_url(scenario, f"/tactical-turns/{scenario.members[0]}/preview")),
        other.post(session_url(scenario, "/tactical-area/preview"), json=action),
        other.post(session_url(scenario, "/commands/preview"), json=DECLARE),
    ]
    for response in requests:
        assert problem(response, 404, "not_found")["resource"] == "session"


def test_the_previews_add_no_license_link_and_change_no_revision(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    scenario.accept(DECLARE)
    before = scenario.snapshot()
    action = {"character_id": scenario.members[0], "action": "hide"}
    responses = [
        player.get(session_url(scenario, "/tactical-round/preview")),
        player.get(session_url(scenario, f"/tactical-turns/{scenario.members[0]}/preview")),
        player.post(session_url(scenario, "/tactical-area/preview"), json=action),
        player.post(session_url(scenario, "/commands/preview"), json=END_TURNS),
    ]
    for response in responses:
        ok(response)
        assert "link" not in response.headers
    assert scenario.snapshot() == before


# Roles and visibility


def test_only_a_referee_sets_the_battlefield(player: TestClient, referee: TestClient) -> None:
    scenario = armed_party(player, referee)
    command = {"command_type": "set_battlefield", "battlefield": HALL, "party_anchor": [1, 1], "monster_anchor": [9, 1]}
    for path in ("/commands", "/commands/preview"):
        refused = problem(player.post(session_url(scenario, path), json=command), 403, "referee_command")
        assert refused["command_type"] == "set_battlefield"
    # Outside an encounter, osrlib refuses the command, and the preview gives the referee the same rejection.
    previewed = _preview_command(referee, scenario, command)
    assert rejection_codes(previewed) == ["session.command.wrong_mode"]
    scenario.refuse(command, "session.command.wrong_mode")

    start_fight(scenario)
    assert _preview_command(referee, scenario, command)["rejections"] == []
    replaced = scenario.accept(command)
    assert ("battlefield_set", "tactical.field.supplied") in event_codes(replaced)
    assert tactical_view(scenario)["width"] == HALL["width"]


def _placed(log: list[dict[str, Any]]) -> list[str]:
    """Return the id of each combatant that a log's `combatant_placed` events put on the battlefield, sorted."""
    return sorted(event["combatant_id"] for event in log if event["event_type"] == "combatant_placed")


def test_a_party_without_light_sees_the_monsters_it_fights(player: TestClient, referee: TestClient) -> None:
    # The barrow is dark, and this party has no light. On a battlefield, only invisibility hides a monster.
    scenario = Scenario(player, referee, roll_characters(), ruleset=TACTICAL)
    scenario.play(*TO_BATTLE)
    grid = ok(referee.get(session_url(scenario, "/referee-view")))["battle"]["grid"]
    monsters = sorted(combatant for combatant in grid["positions"] if combatant.startswith("monster-"))
    assert monsters

    encounter = scenario.view()["encounter"]
    field = encounter["tactical"]
    squares = {combatant["id"]: combatant["square"] for combatant in field["combatants"]}
    assert list(squares) == scenario.members + monsters
    # The view adds each monster's square to the squares the party has seen.
    assert all(square in field["seen"] for square in squares.values())
    [group] = encounter["groups"]
    assert group["distance_feet"] == min(
        distance_feet(tuple(squares[member_id]), tuple(squares[monster_id]))
        for member_id in scenario.members
        for monster_id in monsters
    )
    assert _placed(scenario.log()) == sorted(scenario.members + monsters)


def _met_unseen_goblins() -> dict[str, Any]:
    """Return the save of a party that has met the barrow's goblins and hasn't engaged them, with each goblin invisible.

    osrlib makes a monster invisible only by a spell cast in a battle, so a save is how a battle opens on monsters
    that the party can't see. Each goblin has the effect a spell of *invisibility* leaves in the session's ledger,
    which the goblin's first attack ends.
    """
    oracle = Oracle(roll_characters(), ruleset=TACTICAL)
    for command in (ENTER, EAST, EAST):
        assert oracle.execute(command)["accepted"]
    game = oracle.game
    encounter = game.encounter
    assert encounter is not None and game.mode is SessionMode.ENCOUNTER
    invisibility = EffectDefinition(kind="invisibility", condition=Condition.INVISIBLE)
    for group in encounter.groups:
        for monster_id in group.monster_ids:
            game.ledger.attach(
                invisibility, monster_id, clock=game.clock, allocator=game.allocator, registry=game.registry()
            )
    return save_game(game)


def test_a_player_reads_no_referee_data_of_a_tactical_battle(player: TestClient, referee: TestClient) -> None:
    # Every goblin is invisible, so the party fights monsters it can't see.
    scenario = Scenario.restored(player, referee, _met_unseen_goblins())
    scenario.accept(ENGAGE)
    assert ok(player.get(session_url(scenario)))["mode"] == "tactical"
    problem(player.get(session_url(scenario, "/referee-view")), 403, "referee_required")
    problem(player.get(session_url(scenario, "/events"), params={"visibility": "referee"}), 403, "referee_required")
    problem(
        player.post(session_url(scenario, "/commands"), json=DECLARE, params={"visibility": "referee"}),
        403,
        "referee_required",
    )

    grid = ok(referee.get(session_url(scenario, "/referee-view")))["battle"]["grid"]
    monsters = sorted(combatant for combatant in grid["positions"] if combatant.startswith("monster-"))
    assert monsters
    field = tactical_view(scenario)
    assert [combatant["id"] for combatant in field["combatants"]] == scenario.members
    assert field["width"] is None and field["height"] is None
    # A group whose monsters are all invisible has no distance on the grid.
    assert [group["distance_feet"] for group in scenario.view()["encounter"]["groups"]] == [None]

    # The referee's log places each monster and gives the size of the field. The players' log has neither.
    def field_set(log: list[dict[str, Any]]) -> dict[str, Any]:
        return next(event for event in log if event["event_type"] == "battlefield_set")

    told, kept = scenario.log(), scenario.log(referee=True)
    assert _placed(kept) == sorted(scenario.members + monsters) and _placed(told) == sorted(scenario.members)
    assert (field_set(kept)["width"], field_set(kept)["height"]) == (
        grid["battlefield"]["width"],
        grid["battlefield"]["height"],
    )
    assert field_set(told)["width"] is None and field_set(told)["height"] is None
    assert told == [event.model_dump(mode="json") for event in scenario.oracle.log()]

    # An attack ends the attacker's invisibility. The view lists a goblin from then on, and no goblin before that.
    opened = scenario.accept(DECLARE)
    revealed = {
        event["target_id"]
        for event in opened["events"]
        if event["event_type"] == "condition_removed" and event["condition"] == "invisible"
    }
    assert revealed <= set(monsters)
    field = tactical_view(scenario)
    assert {combatant["id"] for combatant in field["combatants"] if combatant["side"] == "monsters"} == revealed
    # The players read nothing of a goblin's walk while it's invisible.
    walked = {event["combatant_id"] for event in opened["events"] if event["event_type"] == "combatant_moved"}
    assert walked <= revealed | set(scenario.members)
    for member_id in field["acting"]:
        preview = turn_preview(scenario, member_id)
        assert {attack["target_id"] for attack in preview["attacks"]} <= revealed
        assert all(move["square"] in field["seen"] for move in preview["moves"])


def test_a_player_gets_the_player_copies_of_the_tactical_events(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    scenario.accept(DECLARE)
    preview = turn_preview(scenario, scenario.members[0])
    stopping = next(move for move in preview["moves"] if move["ends_move"])
    scenario.accept(
        {
            "command_type": "move_combatant",
            "character_id": scenario.members[0],
            "path": _path(preview, stopping["square"]),
        }
    )
    scenario.accept(END_TURNS)

    told = scenario.log()
    expected = [event.model_dump(mode="json") for event in scenario.oracle.log()]
    assert told == expected
    page = ok(player.get(session_url(scenario, "/events"), params={"limit": 500}))
    assert page["total"] == page["next_after"] == len(expected)
    assert {event["visibility"] for event in told} == {"player"}
    assert all(event["unseen"] == [] for event in told if event["event_type"] == "tactical_initiative_rolled")
    # A move's copy keeps the planning fields for the players' copy empty.
    moves = [event for event in told if event["event_type"] == "combatant_moved"]
    assert moves and all(event["player_path"] is None and event["player_cost"] is None for event in moves)
    kept = scenario.log(referee=True)
    assert len(kept) > len(told)
    assert [event for event in kept if event["visibility"] == "player"] != []


def test_a_move_over_unseen_ground_is_accepted_and_stops_at_the_rock(player: TestClient, referee: TestClient) -> None:
    scenario = Scenario(
        player, referee, _party(("Hild", "fighter"), ("Wat", "fighter")), adventure=CAVE, seed=SEED, ruleset=TACTICAL
    )
    walker = scenario.members[1]
    scenario.play(
        {"command_type": "enter_dungeon", "dungeon_id": "crypt"}, {"command_type": "turn_party", "facing": "east"}
    )
    # The party has no light, so it has seen the cell it stands in and the squares between it and the goblin.
    spawned = scenario.accept(SPAWN_GOBLINS | {"count_fixed": 1, "distance_feet": 60})
    assert opened_at(spawned) == [60]
    if spawned["mode"] == SessionMode.ENCOUNTER:
        scenario.accept(ENGAGE)
    scenario.accept(DECLARE)

    field = tactical_view(scenario)
    assert walker in field["acting"] and field["blocked"] == []
    start = next(combatant["square"] for combatant in field["combatants"] if combatant["id"] == walker)
    budget = field["movement_left"][walker]
    # South-east to the row of the rock, and then east into it. The party has seen none of that ground.
    into_rock = [start, [start[0] + 1, ROCK[1]], *([x, ROCK[1]] for x in range(start[0] + 2, ROCK[0] + 1))]
    assert all(square not in field["seen"] for square in into_rock[1:])
    move = {"command_type": "move_combatant", "character_id": walker}
    # The session refuses neither path, so a preview tells a player nothing of the ground the party hasn't seen.
    for path in (into_rock, into_rock[:-1]):
        assert _preview_command(player, scenario, move | {"path": path})["rejections"] == []
    # The view lists the wall west of the party's cell, and the session refuses a step across a wall it lists.
    assert f"{start[0] - 1},{start[1]}:west" in field["walls"]
    into_wall = [start, [start[0] - 1, start[1]], [start[0] - 2, start[1]]]
    refusal = {"code": "tactical.move.illegal_step", "params": {"character": walker, "step": 2, "problem": "wall"}}
    assert _preview_command(player, scenario, move | {"path": into_wall})["rejections"] == [refusal]
    assert scenario.send(move | {"path": into_wall})["rejections"] == [refusal]

    walked = scenario.accept(move | {"path": into_rock})
    [moved] = [event for event in walked["events"] if event["event_type"] == "combatant_moved"]
    [stopped] = [event for event in walked["events"] if event["event_type"] == "combatant_blocked"]
    assert moved["path"] == into_rock[:-1]
    assert (stopped["combatant_id"], stopped["square"], stopped["problem"]) == (walker, ROCK, "blocked")
    assert stopped["visibility"] == "player" and stopped["cost"] > 0
    # The member pays for the squares walked and for the step the rock refused.
    field = tactical_view(scenario)
    assert field["movement_left"][walker] == budget - moved["cost"] - stopped["cost"]
    # The member now stands beside the rock, and the view lists the side of the square where the ground ends.
    assert moved["path"][-1] in field["seen"] and f"{ROCK[0]},{ROCK[1]}:west" in field["walls"]


# Previewing a command


def test_a_command_preview_changes_nothing(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    scenario.accept(DECLARE)

    def state() -> dict[str, Any]:
        save = ok(player.post(session_url(scenario, "/saves")), 201)
        return {
            "info": ok(player.get(session_url(scenario))),
            "view": ok(player.get(session_url(scenario, "/view"))),
            "referee_view": ok(referee.get(session_url(scenario, "/referee-view"))),
            "events": ok(referee.get(session_url(scenario, "/events"), params={"visibility": "referee", "limit": 500})),
            "document": ok(referee.get(f"/v1/saves/{save['id']}/document")),
        }

    before = state()
    revision = before["info"]["revision"]
    # A command the session would accept, which would run the monsters' turns and roll their attacks.
    assert _preview_command(player, scenario, END_TURNS) == {"rejections": [], "revision": revision}
    # A command the session would refuse gets the rejections that sending it gets.
    stray = {"command_type": "move_combatant", "character_id": scenario.members[0], "path": [[0, 0], [9, 9]]}
    previewed = _preview_command(player, scenario, stray)
    assert previewed["revision"] == revision and previewed["rejections"]
    assert state() == before
    assert scenario.send(stray)["rejections"] == previewed["rejections"]

    # The previewed command still runs as it would have with no preview: the oracle never previewed it.
    scenario.accept(END_TURNS, expected_revision=revision)


def test_a_command_preview_makes_the_role_checks_of_a_command(player: TestClient, referee: TestClient) -> None:
    scenario = armed_party(player, referee)
    url = session_url(scenario, "/commands/preview")
    grant = {"command_type": "grant_item", "character_id": scenario.members[0], "item_id": "torch"}
    sent = problem_without_id(player.post(session_url(scenario, "/commands"), json=grant))
    assert problem_without_id(player.post(url, json=grant)) == sent
    assert sent["code"] == "referee_command"
    assert _preview_command(referee, scenario, grant)["rejections"] == []

    sourced = {"command_type": "move_party", "direction": "east", "source": "trigger:door"}
    sent = problem_without_id(player.post(session_url(scenario, "/commands"), json=sourced))
    assert problem_without_id(player.post(url, json=sourced)) == sent
    assert sent["code"] == "referee_required"

    problem(player.post(url, json={"command_type": "teleport"}), 422, "validation_error")
    problem(player.post(url, json={"command_type": "move_party", "direction": "up"}), 422, "validation_error")
    # The preview stored nothing and ran nothing.
    assert "torch" not in str(ok(player.get(session_url(scenario, "/view")))["party"][0]["inventory"])


def test_a_command_preview_refuses_a_member_for_a_full_party(referee: TestClient) -> None:
    members = roll_characters()
    crowd = [members[0].model_copy(deep=True) for _ in range(MAX_PARTY_SIZE)]
    scenario = Scenario(referee, referee, crowd)
    command = {"command_type": "add_member", "character": members[1].model_dump(mode="json")}
    sent = problem_without_id(referee.post(session_url(scenario, "/commands"), json=command))
    assert problem_without_id(referee.post(session_url(scenario, "/commands/preview"), json=command)) == sent
    assert sent["code"] == "party_invalid"


def test_a_command_preview_that_osrlib_cannot_copy_is_session_unreadable(
    referee: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session = start(referee)

    def refuse(self: GameSession, command: object) -> None:
        raise ContentValidationError("the save names the secret vault")

    monkeypatch.setattr(GameSession, "preview", refuse)
    response = referee.post(f"/v1/sessions/{session['id']}/commands/preview", json=ENTER)
    found = problem(response, 500, "session_unreadable")
    assert "vault" not in response.text and found["detail"] == "The server can't load this session's stored state."
    assert "the save names the secret vault" in caplog.text
    monkeypatch.undo()
    assert ok(referee.post(f"/v1/sessions/{session['id']}/commands/preview", json=ENTER))["rejections"] == []


# Saves


def test_a_save_in_the_middle_of_a_round_restores_the_round(player: TestClient, referee: TestClient) -> None:
    scenario = _in_battle(player, referee)
    fighter, thief = scenario.members
    scenario.accept(DECLARE)
    preview = turn_preview(scenario, fighter)
    stopping = next(move for move in preview["moves"] if move["ends_move"])
    scenario.accept(
        {"command_type": "move_combatant", "character_id": fighter, "path": _path(preview, stopping["square"])}
    )
    field = tactical_view(scenario)
    assert field["round_open"] and field["movement_left"][fighter] < field["movement_left"][thief]

    save = ok(player.post(session_url(scenario, "/saves"), json={"label": "Mid-round"}), 201)
    assert save["mode"] == "tactical"
    restored = ok(player.post(f"/v1/saves/{save['id']}/restore"), 201)
    assert restored["mode"] == "tactical" and restored["revision"] == 0
    copy = f"/v1/sessions/{restored['id']}"
    assert ok(player.get(f"{copy}/view")) == scenario.view()
    assert ok(player.get(f"{copy}/tactical-turns/{fighter}/preview")) == turn_preview(scenario, fighter)
    assert ok(player.get(f"{copy}/tactical-turns/{thief}/preview")) == turn_preview(scenario, thief)

    # Both sessions play on with the same dice, so the same commands get the same outcomes.
    attack = _attack(fighter, turn_preview(scenario, fighter)["attacks"][0])
    for command in (attack, END_TURNS):
        original = scenario.accept(command)
        replayed = ok(player.post(f"{copy}/commands", json=command))
        assert {**replayed, "revision": original["revision"]} == original
    assert ok(player.get(f"{copy}/view")) == scenario.view()

    # An imported copy of the save document restores to the same round too.
    document = ok(referee.get(f"/v1/saves/{save['id']}/document"))
    assert document["payload"]["mode"] == "tactical"
    imported = ok(referee.post("/v1/saves/import", json=document), 201)
    again = ok(referee.post(f"/v1/saves/{imported['id']}/restore"), 201)
    assert ok(player.get(f"/v1/sessions/{again['id']}/view"))["encounter"]["tactical"] == field
