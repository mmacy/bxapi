"""Free readying, which osrlib 2.32.0's ruleset option `readying_takes_action` turns on, through HTTP.

With `readying_takes_action` off, the session accepts the `ready_item` command in `battle` and `tactical` mode as well
as in `encounter` mode, and the readying takes no time. The `ready_item` battle declaration and tactical action stay
legal and still take the member's action. The player view's `encounter.readying_takes_action` tells a client which way
to send a readying, and `encounter.ready_items` judges the command wherever the session accepts it. osrlib 2.33.0's
`Command.allowed_modes_under` gives the modes the session accepts a command in under a ruleset, and
`GET /v1/sessions/{session_id}/commands` lists the commands by it. The server adds no logic for the rule, so each test
plays a party beside an osrlib session that plays the same commands, and checks the commands list against
`allowed_modes_under` in each mode the session reaches.
"""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.commands import ALL_COMMAND_CLASSES

from bxapi.commands import CommandKind, command_kind

from .scenario import Scenario
from .test_ammunition import battle_round
from .test_osrlib_2_31 import a_party, gear, goblins, grant, in_battle, readied, ready
from .test_sessions import ok
from .test_tactical_combat import DECLARE, TACTICAL, armed_party, session_url, start_fight, tactical_view, turn_preview

FREE = Ruleset(readying_takes_action=False)
"""The rules as written, except that readying is free."""
FREE_TACTICAL = TACTICAL.model_copy(update={"readying_takes_action": False})
"""Battles on a grid, with free readying."""


def listed(play: Scenario) -> list[str]:
    """Return the commands the session lists for a player, after checking each role's list against osrlib.

    Each role's list has, in osrlib's order, every command that `allowed_modes_under` makes legal in the oracle's mode
    under the oracle's ruleset and that the role may send, with the oracle's `mode` and `revision`.
    """
    game = play.oracle.game
    found: list[str] = []
    for client, is_referee in ((play.player, False), (play.referee, True)):
        expected = []
        for command_class in ALL_COMMAND_CLASSES:
            command_type = command_class.model_fields["command_type"].default
            kind = command_kind(command_type)
            if game.mode in command_class.allowed_modes_under(game.ruleset) and (
                is_referee or kind is CommandKind.PLAY
            ):
                expected.append({"command_type": command_type, "kind": kind.value})
        commands = ok(client.get(session_url(play, "/commands")))
        assert commands == {"mode": game.mode.value, "revision": play.oracle.revision, "commands": expected}
        if not is_referee:
            found = [choice["command_type"] for choice in commands["commands"]]
    return found


def rounds(play: Scenario) -> int:
    """Return the session's game clock in rounds."""
    return ok(play.player.get(session_url(play)))["clock"]["rounds"]


def action(member: str, **fields: Any) -> dict[str, Any]:
    return {"command_type": "take_tactical_action", "action": {"character_id": member} | fields}


def test_a_free_readying_in_an_encounter_passes_no_round(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee, ruleset=FREE)
    hild, _ = play.members
    assert "ready_item" not in listed(play)
    play.accept(goblins(40))
    assert "ready_item" in listed(play)
    encounter = play.view()["encounter"]
    assert encounter["readying_takes_action"] is False
    [option] = encounter["ready_items"][hild]
    assert option == {"item_id": "two_handed_sword", "rejections": [], "puts_away": ["shield"]}

    # The readying has its event and nothing else: the goblins don't act, and the clock doesn't move.
    before = rounds(play)
    outcome = play.accept(ready(hild, "two_handed_sword"))
    assert [event["event_type"] for event in outcome["events"]] == ["item_readied"]
    assert readied(outcome)[0]["put_away_ids"] == option["puts_away"]
    assert rounds(play) == before
    assert gear(play.view(), 0) == (["sword", "two_handed_sword"], None)


def test_a_member_readies_for_free_between_battle_rounds_and_then_declares(
    player: TestClient, referee: TestClient
) -> None:
    play = in_battle(player, referee, ruleset=FREE)
    hild, bree = play.members
    assert listed(play) == ["resolve_battle_round", "ready_item"]
    encounter = play.view()["encounter"]
    assert encounter["readying_takes_action"] is False
    assert encounter["declarers"] == [hild, bree]
    # Each declarer's entry judges the command, with the member's id in each rejection, as a declaration's has it.
    assert encounter["ready_items"] == {
        hild: [{"item_id": "two_handed_sword", "rejections": [], "puts_away": ["shield"]}],
        bree: [
            {"item_id": "mace", "rejections": [], "puts_away": []},
            {
                "item_id": "sword",
                "rejections": [
                    {
                        "code": "items.equip.weapon_not_allowed",
                        "params": {"class": "cleric", "item": "sword", "character": bree},
                    }
                ],
                "puts_away": [],
            },
        ],
    }
    refused = play.refuse(ready(bree, "sword"), "items.equip.weapon_not_allowed")
    assert refused["rejections"] == encounter["ready_items"][bree][1]["rejections"]

    # The readying takes no time, and Hild is still a declarer.
    before = rounds(play)
    outcome = play.accept(ready(hild, "two_handed_sword"))
    assert [event["event_type"] for event in outcome["events"]] == ["item_readied"]
    assert outcome["mode"] == "battle" and rounds(play) == before
    assert play.view()["encounter"]["declarers"] == [hild, bree]
    assert gear(play.view(), 0) == (["sword", "two_handed_sword"], None)

    # In the same round, Hild attacks with the sword just readied. Bree's `ready_item` declaration is still legal, and
    # it takes her action for the round.
    attack = {
        "character_id": hild,
        "action": "attack",
        "target_group_id": "group-0001",
        "weapon_id": "two_handed_sword",
    }
    outcome = play.accept(battle_round(attack, {"character_id": bree, "action": "ready_item", "item_id": "mace"}))
    swings = [event for event in outcome["events"] if event["event_type"] == "attack_rolled"]
    assert [event["attack_name"] for event in swings if event["attacker_id"] == hild] == ["Two-handed sword"]
    assert [(event["character_id"], event["item_id"]) for event in readied(outcome)] == [(bree, "mace")]


def test_a_member_readies_for_free_on_the_grid_and_keeps_the_turn(player: TestClient, referee: TestClient) -> None:
    scenario = armed_party(player, referee, ruleset=FREE_TACTICAL)
    hild, wat = scenario.members
    scenario.play(grant(hild, "two_handed_sword"), grant(wat, "dagger"))
    start_fight(scenario)

    # Between rounds, the command is listed, nobody can send it, and the session refuses it.
    assert "ready_item" in listed(scenario)
    assert scenario.view()["encounter"]["ready_items"] == {}
    scenario.refuse(ready(hild, "two_handed_sword"), "tactical.round.not_open")

    scenario.accept(DECLARE)
    field = tactical_view(scenario)
    assert field["acting"] == [hild, wat]
    encounter = scenario.view()["encounter"]
    assert encounter["readying_takes_action"] is False
    assert encounter["ready_items"] == {
        hild: [{"item_id": "two_handed_sword", "rejections": [], "puts_away": ["shield"]}],
        wat: [{"item_id": "dagger", "rejections": [], "puts_away": []}],
    }
    assert "ready_item" in listed(scenario)

    # Hild readies the great sword for free: she's still acting, with her movement and her action.
    outcome = scenario.accept(ready(hild, "two_handed_sword"))
    [event] = readied(outcome)
    assert [event["event_type"] for event in outcome["events"]] == ["item_readied"]
    assert event["put_away_ids"] == encounter["ready_items"][hild][0]["puts_away"]
    after = tactical_view(scenario)
    assert (after["acting"], after["movement_left"]) == (field["acting"], field["movement_left"])
    preview = turn_preview(scenario, hild)
    assert preview["rejection"] is None and preview["moves"]
    assert gear(scenario.view(), 0) == (["sword", "two_handed_sword"], None)

    # The turn preview still offers the `ready_item` action, which is still legal and still ends the turn.
    [shield] = [option for option in preview["magic"] if option["action"] == "ready_item"]
    assert (shield["item_id"], shield["rejection"], shield["puts_away"]) == ("shield", None, ["two_handed_sword"])
    outcome = scenario.accept(action(wat, action="ready_item", item_id="dagger"))
    assert [event["event_type"] for event in outcome["events"]] == ["item_readied", "tactical_turn"]
    assert turn_preview(scenario, wat)["rejection"]["code"] == "tactical.turn.finished"
    scenario.refuse(ready(wat, "dagger"), "tactical.turn.finished")
    assert scenario.view()["encounter"]["ready_items"] == {
        hild: [{"item_id": "shield", "rejections": [], "puts_away": ["two_handed_sword"]}]
    }


def test_a_free_readying_waits_for_another_members_turn(player: TestClient, referee: TestClient) -> None:
    ruleset = FREE_TACTICAL.model_copy(update={"tactical_side_turns": "combatants"})
    scenario = armed_party(player, referee, ruleset=ruleset)
    hild, wat = scenario.members
    scenario.play(grant(wat, "dagger"))
    start_fight(scenario)
    scenario.accept(DECLARE)

    # Under `combatants` turns, once Hild has moved, her turn is the one in progress, and Wat can't ready until it ends.
    [square] = [combatant["square"] for combatant in tactical_view(scenario)["combatants"] if combatant["id"] == hild]
    step = next(move for move in turn_preview(scenario, hild)["moves"] if move["via"] == square)
    scenario.accept({"command_type": "move_combatant", "character_id": hild, "path": [square, step["square"]]})
    assert tactical_view(scenario)["acting"] == [hild]
    assert wat not in scenario.view()["encounter"]["ready_items"]
    refused = scenario.refuse(ready(wat, "dagger"), "tactical.turn.not_yours")
    assert refused["rejections"][0]["params"] == {"character": wat}


def test_a_save_keeps_free_readying(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee, ruleset=FREE)
    hild, _ = play.members
    save = ok(player.post(session_url(play, "/saves")), 201)
    document = ok(referee.get(f"/v1/saves/{save['id']}/document"))
    assert document["payload"]["ruleset"]["readying_takes_action"] is False

    restored = Scenario.restored(player, referee, document)
    restored.accept(goblins(40))
    assert "ready_item" in listed(restored)
    assert restored.view()["encounter"]["readying_takes_action"] is False
    before = rounds(restored)
    outcome = restored.accept(ready(hild, "two_handed_sword"))
    assert [event["event_type"] for event in outcome["events"]] == ["item_readied"]
    assert rounds(restored) == before


def test_by_default_readying_takes_the_action_and_the_command_is_for_encounters(
    player: TestClient, referee: TestClient
) -> None:
    play = a_party(player, referee)
    hild, bree = play.members
    play.accept(goblins(40))
    assert "ready_item" in listed(play)
    assert play.view()["encounter"]["readying_takes_action"] is True
    before = rounds(play)
    assert readied(play.accept(ready(hild, "two_handed_sword")))
    assert rounds(play) > before

    battle = in_battle(player, referee)
    assert listed(battle) == ["resolve_battle_round"]
    assert battle.view()["encounter"]["readying_takes_action"] is True
    battle.refuse(ready(bree, "mace"), "session.command.wrong_mode")

    grid = armed_party(player, referee)
    grid_hild, _ = grid.members
    grid.play(grant(grid_hild, "two_handed_sword"))
    start_fight(grid)
    grid.accept(DECLARE)
    assert "ready_item" not in listed(grid)
    encounter = grid.view()["encounter"]
    assert (encounter["readying_takes_action"], encounter["ready_items"]) == (True, {})
    grid.refuse(ready(grid_hild, "two_handed_sword"), "session.command.wrong_mode")
