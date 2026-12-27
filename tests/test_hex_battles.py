"""Follow a fight on a wilderness hex through HTTP alongside a seeded osrlib game."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.effects import Condition, EffectDefinition
from osrlib.core.events import Visibility
from osrlib.core.ruleset import EncumbranceMode, Ruleset
from osrlib.crawl import tactical
from osrlib.crawl.battle import preview_battle_round
from osrlib.crawl.commands import BattleDeclaration
from osrlib.persistence import save_game

from tests.support.adventures import MARSH
from tests.support.combat import battle_round, equip, goblins, grant
from tests.support.scenario import Scenario, event_codes
from tests.support.sessions import ENGAGE, Oracle, ok, problem, save, split_handles
from tests.support.tactical import (
    DECLARE,
    area_preview,
    round_preview,
    session_url,
    tactical_party,
    tactical_view,
    turn_preview,
)

__all__ = []

RULES = Ruleset(combat_mode="tactical", encumbrance=EncumbranceMode.NONE)
SET_OUT = {"command_type": "set_out"}
END = {"command_type": "end_tactical_turn"}
FIELD = {
    "command_type": "set_battlefield",
    "battlefield": {"width": 16, "height": 4},
    "party_anchor": [1, 1],
    "monster_anchor": [14, 1],
}


def _orc(feet: int, stance: str = "attacks") -> dict[str, Any]:
    return goblins(feet, template_id="orc", count_fixed=1, stance=stance, aware=True, party_aware=True)


def _fighter(player: TestClient, referee: TestClient, *, seed: int = 3, rules: Ruleset | None = RULES) -> Scenario:
    return Scenario(player, referee, tactical_party(("Hild", "fighter")), adventure=MARSH, seed=seed, ruleset=rules)


def _bow_range(view: dict[str, Any]) -> int:
    [bow] = view["party"][0]["inventory"]["wielded"]
    return bow["template"]["missile_ranges"]["long"]["max_feet"]


def test_closing_opens_the_field_and_changes_the_numbers_and_previews(player: TestClient, referee: TestClient) -> None:
    play = _fighter(player, referee)
    [archer] = play.members
    play.play(grant(archer, "short_bow"), grant(archer, "arrows"), equip(archer, "short_bow"), SET_OUT, _orc(420))
    before = play.view()
    [group] = before["encounter"]["groups"]
    assert before["mode"] == "battle" and group["distance_feet"] == 420
    assert (before["party"][0]["encounter_rate_feet"], _bow_range(before)) == (120, 450)

    move = {"character_id": archer, "action": "move", "move": "close", "target_group_id": group["id"]}
    close = battle_round(move)
    url = session_url(play, "/battle-round/preview")
    expected = preview_battle_round(play.oracle.game, [BattleDeclaration.model_validate(move)])
    assert ok(player.post(url, json={"declarations": [move]})) == expected.model_dump(mode="json")
    assert play.accept(close)["mode"] == "battle"
    assert play.view()["encounter"]["groups"][0]["member_distance_feet"][archer] == 180

    outcome = play.accept(close, include="view")
    assert outcome["mode"] == "tactical" and not outcome["ended"]
    view = outcome["view"]
    assert view["encounter"]["in_battle"] and view["encounter"]["groups"][0]["distance_feet"] == 120
    assert (view["party"][0]["encounter_rate_feet"], _bow_range(view)) == (40, 150)
    referee_view = ok(referee.get(session_url(play, "/referee-view")))
    assert split_handles(referee_view) == split_handles(play.oracle.view(Visibility.REFEREE))
    grid = view["encounter"]["tactical"]
    assert (grid["round"], grid["round_open"]) == (2, False)
    assert (grid["width"], grid["height"], grid["origin"], grid["seen"]) == (37, 25, [0, 0], None)
    assert not grid["walls"] and not grid["blocked"]
    assert len(grid["exits"]) == 124 and set(grid["exits"]) == set(tactical.open_field().battlefield.exits)

    field, member, monster = outcome["events"][-3:]
    assert (field["event_type"], field["code"], field["width"], field["height"]) == (
        "battlefield_set",
        "tactical.field.open",
        37,
        25,
    )
    assert play.log()[-3:] == [field, member, monster]
    assert [member["event_type"], monster["event_type"]] == ["combatant_placed"] * 2
    assert [(e["combatant_id"], e["square"]) for e in (member, monster)] == [
        (archer, [6, 12]),
        ("monster-0001", [30, 12]),
    ]
    wrong = problem(player.post(url, json={"declarations": []}), 409, "wrong_mode")
    assert (wrong["mode"], wrong["required_mode"]) == ("tactical", "battle")
    play.refuse(close, "session.command.wrong_mode")
    play.accept(DECLARE)
    assert tactical_view(play)["round"] == 3


def test_a_melee_attack_cant_close_past_120_feet(player: TestClient, referee: TestClient) -> None:
    play = _fighter(player, referee)
    [member] = play.members
    play.play(grant(member, "sword"), equip(member, "sword"), SET_OUT, _orc(180))
    order = {"character_id": member, "move": "close", "target_group_id": "group-0001"}
    refused = play.refuse(battle_round(order | {"action": "attack"}), "combat.attack.out_of_reach")
    assert refused["rejections"][0]["params"]["distance_feet"] == 120
    assert play.accept(battle_round(order | {"action": "move"}))["mode"] == "tactical"


def test_the_party_moves_and_casts_on_a_field_that_opens_at_once(player: TestClient, referee: TestClient) -> None:
    party = tactical_party(("Hild", "fighter"), ("Ysolde", "magic_user"))
    play = Scenario(player, referee, party, adventure=MARSH, seed=3, ruleset=RULES)
    fighter, mage = play.members
    play.accept(SET_OUT)
    assert play.accept(_orc(120))["mode"] == "tactical"
    assert {"spell_id": "fire_ball", "reversed": False} in round_preview(play)["members"][1]["spells"]
    play.accept(DECLARE | {"declarations": [{"character_id": mage, "spell_id": "fire_ball"}]})
    step = next(move for move in turn_preview(play, fighter)["moves"] if move["square"] == [7, 12])
    play.accept({"command_type": "move_combatant", "character_id": fighter, "path": [step["via"], step["square"]]})
    spell = next(option for option in turn_preview(play, mage)["magic"] if option["action"] == "cast")
    cast = {key: spell[key] for key in ("action", "spell_id", "spell_mode", "reversed")}
    cast.update(character_id=mage, aim=[15, 12])
    area = area_preview(play, cast)
    assert [15, 12] in area["squares"] and area["affected"] == [] and not area["rejections"]
    play.accept({"command_type": "take_tactical_action", "action": cast})
    play.accept(END)
    assert not tactical_view(play)["round_open"]


def test_reinforcements_open_the_grid_while_the_first_group_approaches(player: TestClient, referee: TestClient) -> None:
    play = _fighter(player, referee)
    play.play(SET_OUT, _orc(240))
    assert play.view()["mode"] == "battle"
    for command, feet in ((_orc(90), 240), (DECLARE, 120)):
        outcome = play.accept(command)
        assert outcome["mode"] == "tactical"
        [event] = [event for event in outcome["events"] if event["event_type"] == "group_approached"]
        assert event["code"] == "tactical.group.approached"
        encounter = play.view()["encounter"]
        group = encounter["groups"][0]
        assert group["approaching"] and group["distance_feet"] == feet
        assert event["distance_feet"] == feet and event["group_id"] == group["id"]
        assert event["label"] == "orc" and event["label_plural"] == "orcs" and event["count"] == 1
        assert event in play.log() and event in play.log(referee=True)
        assert all(c["group_id"] != group["id"] for c in encounter["tactical"]["combatants"])
    attack = {"character_id": play.members[0], "action": "attack", "targets": ["monster-0001"]}
    play.refuse({"command_type": "take_tactical_action", "action": attack}, "tactical.target.unknown")
    play.accept(END)
    arrived = play.accept(DECLARE)
    [placed] = [event for event in arrived["events"] if event["code"] == "tactical.combatant.entered"]
    assert placed["group_id"] == "group-0001" and placed["square"] == [36, 12]
    assert not play.view()["encounter"]["groups"][0]["approaching"]
    assert placed["combatant_id"] in [c["id"] for c in tactical_view(play)["combatants"]]


def test_a_save_preserves_abstract_rounds_and_the_approaching_group(player: TestClient, referee: TestClient) -> None:
    play = _fighter(player, referee)
    hold = battle_round({"character_id": play.members[0], "action": "hold"})
    play.play(SET_OUT, _orc(420), hold, _orc(90))
    save_id = save(player, play.id)["id"]
    document = ok(referee.get(f"/v1/saves/{save_id}/document"))
    grid = document["payload"]["run"]["battle"]["grid"]
    assert grid["opened_after"] == 1
    assert grid["approaching"] == {"group-0001": 300}
    restored = Scenario.restored(player, referee, document)
    assert restored.view()["encounter"] == play.view()["encounter"]
    # The round before the switch doesn't prevent a referee from changing the field.
    restored.accept(FIELD)
    assert restored.view()["encounter"]["groups"][0]["distance_feet"] == 300
    restored.accept(DECLARE)
    assert tactical_view(restored)["round"] == 2


def test_a_near_spawn_waits_for_entry_at_the_east_edge(player: TestClient, referee: TestClient) -> None:
    play = _fighter(player, referee)
    play.play(SET_OUT, _orc(90), _orc(90))
    waiting = play.view()["encounter"]["groups"][1]
    assert waiting["distance_feet"] is None and not waiting["approaching"]
    opened = play.accept(DECLARE)
    [entry] = [event for event in opened["events"] if event["code"] == "tactical.combatant.entered"]
    assert entry["group_id"] == waiting["id"] and entry["square"][0] == 36
    assert play.view()["encounter"]["groups"][1]["distance_feet"] == 150


@pytest.mark.parametrize(("seed", "mode"), [(3, "traveling"), (7, "encounter")])
def test_crossing_an_edge_leads_to_evasion_or_a_day_of_flight(
    player: TestClient, referee: TestClient, seed: int, mode: str
) -> None:
    play = _fighter(player, referee, seed=seed)
    play.play(SET_OUT, _orc(120), DECLARE)
    [member] = play.members
    leave = next(option for option in turn_preview(play, member)["exits"] if option["exit"] == "0,12:west")
    path = tactical.preview_tactical_turn(play.oracle.game, member).path(tuple(leave["square"]), exit=leave["exit"])
    outcome = play.accept(
        {"command_type": "move_combatant", "character_id": member, "path": path, "exit": leave["exit"]}
    )
    codes = [event["code"] for event in outcome["events"]]
    assert outcome["mode"] == mode and "battle.ended.fled" in codes
    if mode == "traveling":
        assert "encounter.evasion.succeeded" in codes
    else:
        assert "encounter.evasion.pursuit" in codes and "encounter.flight.pursued" in codes
        assert play.view()["travel"]["at"] == "0405"
    assert "encounter.evasion.rolled" not in codes and "encounter.flight.rolled" not in codes
    assert "encounter.evasion.rolled" in [e["code"] for e in play.log(referee=True)]


@pytest.mark.parametrize("mode", ["encounter", "battle", "tactical"])
def test_only_the_referee_can_supply_a_map_before_the_first_grid_round(
    player: TestClient, referee: TestClient, mode: str
) -> None:
    play = _fighter(player, referee)
    play.play(SET_OUT, _orc(180 if mode == "battle" else 120, "indifferent" if mode == "encounter" else "attacks"))
    assert play.view()["mode"] == mode
    for route in ("/commands", "/commands/preview"):
        problem(player.post(session_url(play, route), json=FIELD), 403, "referee_command")
    listed = ok(referee.get(session_url(play, "/commands")))
    assert "set_battlefield" in [entry["command_type"] for entry in listed["commands"]]
    outcome = play.accept(FIELD)
    if mode != "tactical":
        assert event_codes(outcome) == [("battlefield_set", "tactical.field.stored")]
        command = ENGAGE if mode == "encounter" else battle_round({"character_id": play.members[0], "action": "hold"})
        outcome = play.accept(command)
    assert ("battlefield_set", "tactical.field.supplied") in event_codes(outcome)
    assert tactical_view(play)["width"] == 16
    play.play(DECLARE, END)
    play.refuse(FIELD, "tactical.field.round_declared")


def test_the_default_rules_keep_the_whole_fight_abstract(player: TestClient, referee: TestClient) -> None:
    play = _fighter(player, referee, seed=9, rules=None)
    [member] = play.members
    play.play(grant(member, "sword"), equip(member, "sword"), SET_OUT, _orc(180) | {"hit_points": [1]})
    order = {"character_id": member, "target_group_id": "group-0001", "move": "close"}
    for action in ("move", "attack", "attack"):
        view = play.view()
        assert view["mode"] == "battle" and view["encounter"]["tactical"] is None
        assert view["encounter"]["groups"][0]["approaching"] is False
        play.accept(battle_round(order | {"action": action}))
    assert play.view()["mode"] == "game_over"
    assert not {"battlefield_set", "group_approached"} & {e["event_type"] for e in play.log()}


def test_a_player_sees_the_open_field_but_no_position_for_an_invisible_orc(
    player: TestClient, referee: TestClient
) -> None:
    oracle = Oracle(tactical_party(("Ysolde", "magic_user")), adventure=MARSH, seed=3, ruleset=RULES)
    for command in (SET_OUT, _orc(120, "indifferent")):
        assert oracle.execute(command)["accepted"]
    game = oracle.game
    assert game.encounter is not None
    [monster] = game.encounter.groups[0].monster_ids
    invisible = EffectDefinition(kind="invisibility", condition=Condition.INVISIBLE)
    game.ledger.attach(invisible, monster, clock=game.clock, allocator=game.allocator, registry=game.registry())
    play = Scenario.restored(player, referee, save_game(game))
    [mage] = play.members
    opened = play.accept(ENGAGE)
    [field] = [e for e in opened["events"] if e["event_type"] == "battlefield_set"]
    assert (field["code"], field["width"], field["height"]) == ("tactical.field.open", 37, 25)
    assert all(c["id"] != monster for c in tactical_view(play)["combatants"])
    assert play.view()["encounter"]["groups"][0]["distance_feet"] is None
    [hidden] = [e for e in play.log(referee=True) if e.get("combatant_id") == monster]
    assert hidden["event_type"] == "combatant_placed" and hidden["square"] == [30, 12]
    assert not any(e.get("combatant_id") == monster for e in play.log())
    declarations = round_preview(play)
    assert declarations["members"][0]["spells"]
    declared = play.accept(DECLARE | {"declarations": [{"character_id": mage, "spell_id": "fire_ball"}]})
    assert not any(e.get("combatant_id") == monster for e in declared["events"])
    preview = turn_preview(play, mage)
    spell = next(option for option in preview["magic"] if option["action"] == "cast")
    cast = {key: spell[key] for key in ("action", "spell_id", "spell_mode", "reversed")}
    area = area_preview(play, cast | {"character_id": mage, "aim": hidden["square"]})
    assert hidden["square"] in area["squares"] and monster not in area["affected"]
    for response in (declarations, preview, area, declared["events"]):
        assert monster not in str(response)
