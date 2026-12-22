import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.events import Visibility
from osrlib.crawl.commands import REFEREE_CONDITIONS

from bxapi.adventures import adventure_document

from .support.adventures import TRAPPED
from .support.characters import roll_characters
from .support.effects import ASH, BREE, SLEEP, attach, codes, restored
from .support.sessions import EAST, ENTER, Oracle, ok, player_bodies, problem, send, start, state, unhandled

GEM = {
    "command_type": "grant_valuable",
    "character_id": ASH,
    "kind": "gem",
    "name": "Blue stone",
    "phrase": "a blue stone the size of an egg",
    "value_gp": 50,
}
ROLLED_JEWELLERY = {"command_type": "grant_valuable", "character_id": BREE, "kind": "jewellery"}
DICE_RULINGS = [
    {"command_type": "grant_coins", "character_id": ASH, "coins_dice": "2d6", "denomination": "sp"},
    {"command_type": "damage_member", "character_id": ASH, "amount_dice": "1d2"},
    {"command_type": "heal_member", "character_id": ASH, "amount_dice": "1d2", "healing_source": "natural"},
]
"""One referee command in each dice form that osrlib 2.19.0 adds."""


def test_a_granted_valuable_reaches_the_pack_with_its_name(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    named = send(referee, session_id, GEM, visibility="referee")
    assert named == oracle.execute(GEM, Visibility.REFEREE)
    [acquired] = named["events"]
    assert (acquired["event_type"], acquired["origin"]) == ("item_acquired", "grant")
    [instance] = acquired["item_ids"]
    assert acquired["item_quantities"] == {instance: 1}
    assert (acquired["item_names"], acquired["valuable_names"]) == ({instance: "gem"}, {instance: "Blue stone"})
    assert named["messages"] == [f"{ASH} acquires a blue stone the size of an egg."]

    # A value left out is rolled on the treasure tables. The players get the same event as the referee.
    rolled = send(referee, session_id, ROLLED_JEWELLERY)
    assert rolled == oracle.execute(ROLLED_JEWELLERY)
    [piece] = rolled["events"]
    assert (piece["origin"], piece["valuable_names"]) == ("grant", {})
    assert rolled["messages"] == [f"{BREE} acquires a piece of jewellery."]
    log = ok(player.get(f"/v1/sessions/{session_id}/events"))["events"]
    assert [event for event in log if event["event_type"] == "item_acquired"] == [acquired, piece]
    assert ok(player.get(f"/v1/sessions/{session_id}/view")) == oracle.view()


def test_a_dice_ruling_rolls_where_only_a_referee_sees(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    for command in DICE_RULINGS:
        outcome = send(referee, session_id, command, visibility="referee")
        assert outcome == oracle.execute(command, Visibility.REFEREE)
        rolled = outcome["events"][0]
        assert rolled["event_type"] == "dice_rolled"
        assert rolled["expression"] == command.get("coins_dice", command.get("amount_dice"))
        assert outcome["messages"][0].startswith(f"Referee rolls {rolled['expression']}:")
    log = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["events"]
    assert log == [event.model_dump(mode="json") for event in oracle.log()]
    [coins, healing] = [event for event in log if event["event_type"] in {"item_acquired", "healing_applied"}]
    assert coins["coins"]["sp"] > 0
    assert healing["source"] == "natural"
    assert all("dice_rolled" not in body for body in player_bodies(player, session_id))


@pytest.mark.parametrize(
    ("command", "kind", "ctx"),
    [
        ({"command_type": "damage_member", "character_id": ASH, "amount_dice": "abc"}, "dice_invalid", None),
        ({"command_type": "advance_time", "n_dice": "1000d1000", "unit": "turn"}, "dice_invalid", None),
        (
            {"command_type": "damage_member", "character_id": ASH, "amount_dice": "100d100"},
            "dice_out_of_range",
            {"highest": 10_000, "limit": 1_000, "minimum": 1},
        ),
        (
            {"command_type": "advance_time", "n_dice": "100d100", "unit": "turn"},
            "dice_out_of_range",
            {"highest": 10_000, "limit": 4_032, "minimum": 1},
        ),
        (
            {"command_type": "spawn_monsters", "template_id": "goblin", "count_dice": "100d100", "distance_feet": 30},
            "dice_out_of_range",
            {"highest": 10_000, "limit": 100, "minimum": None},
        ),
    ],
)
def test_dice_a_command_cannot_use_name_their_field_and_their_range(
    referee: TestClient, command: dict[str, Any], kind: str, ctx: dict[str, Any] | None
) -> None:
    session_id = start(referee)["id"]
    refused = problem(referee.post(f"/v1/sessions/{session_id}/commands", json=command), 422, "validation_error")
    [entry] = refused["errors"]
    [field] = [name for name in command if name.endswith("_dice")]
    assert entry["loc"] == ["body", command["command_type"], field]
    assert (entry["type"], entry.get("ctx")) == (kind, ctx)
    assert ("ctx" in entry) == (ctx is not None), "the server leaves ctx out instead of sending null"


@pytest.mark.parametrize(
    "command",
    [
        {"command_type": "grant_coins", "character_id": ASH, "coins": {"gp": 5}, "coins_dice": "1d6"},
        {"command_type": "damage_member", "character_id": ASH},
        {"command_type": "heal_member", "character_id": ASH, "amount": 1, "amount_dice": "1d4"},
    ],
)
def test_a_dice_ruling_with_both_forms_or_neither_is_a_validation_error(
    referee: TestClient, command: dict[str, Any]
) -> None:
    session_id = start(referee)["id"]
    assert send(referee, session_id, ENTER)["accepted"]
    before = state(referee, session_id)
    refused = problem(referee.post(f"/v1/sessions/{session_id}/commands", json=command), 422, "validation_error")
    assert "exactly one of" in json.dumps(refused["errors"])
    assert state(referee, session_id) == before


def test_a_grant_of_no_coins_is_refused(referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    nothing = {"command_type": "grant_coins", "character_id": ASH, "coins": {"gp": 0}}
    refused = send(referee, session_id, nothing)
    assert refused == oracle.execute(nothing)
    assert codes(refused["rejections"]) == ["items.coins.nothing_named"]


def test_a_morale_ruling_reaches_only_a_referee(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    for command in (ENTER, EAST, EAST):
        assert send(player, session_id, command) == oracle.execute(command)
    before = player_bodies(player, session_id)
    ruling = {"command_type": "set_group_morale", "group_id": "group-0001", "score": 2}
    as_player = send(referee, session_id, ruling, include="view")
    assert unhandled(as_player) == unhandled(oracle.execute(ruling) | {"view": oracle.view()})
    assert (as_player["accepted"], as_player["events"], as_player["messages"]) == (True, [], [])
    after = player_bodies(player, session_id)
    # The revision moves on, and the player view and the player's events don't change.
    assert (after[1], after[3]) == (before[1], before[3])
    assert all("morale" not in body for body in after)

    cleared = ruling | {"score": None}
    as_referee = send(referee, session_id, cleared, visibility="referee")
    assert as_referee == oracle.execute(cleared, Visibility.REFEREE)
    assert as_referee["events"] == [
        {
            "code": "battle.morale.ruled",
            "visibility": "referee",
            "event_type": "group_morale_set",
            "group_id": "group-0001",
            "score": None,
        }
    ]
    unknown = ruling | {"group_id": "group-0009"}
    refused = send(referee, session_id, unknown)
    assert refused == oracle.execute(unknown)
    assert codes(refused["rejections"]) == ["encounter.group.unknown"]


def test_an_unwitnessed_trap_ruling_changes_nothing_a_player_sees(player: TestClient, referee: TestClient) -> None:
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(TRAPPED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=TRAPPED)
    # The test seed springs the guard room's trap as the party walks in.
    for command in (ENTER, EAST, EAST):
        assert unhandled(send(player, session_id, command)) == unhandled(oracle.execute(command))
    seen = ok(player.get(f"/v1/sessions/{session_id}/view"))
    [guard_room] = seen["explored"][0]["areas"]
    assert guard_room["trap_state"] == "sprung"
    events = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["events"]

    rearm = {
        "command_type": "set_trap_state",
        "dungeon_id": "barrow",
        "level_number": 1,
        "area_id": "guard_room",
        "state": "armed",
        "witnessed": False,
    }
    outcome = send(referee, session_id, rearm, visibility="referee")
    assert outcome == oracle.execute(rearm, Visibility.REFEREE)
    [ruled] = outcome["events"]
    assert (ruled["event_type"], ruled["state"], ruled["previous_state"]) == ("trap_state_set", "armed", "sprung")
    assert ok(player.get(f"/v1/sessions/{session_id}/view")) == seen
    assert ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["events"] == events
    # The referee view has the true state and what the party believes.
    truth = ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))["dungeon_state"]
    assert (truth["sprung_traps"], truth["trap_beliefs"]) == ([], {"barrow:1:guard_room": "sprung"})


def test_a_ruling_that_fells_the_party_ends_the_game_with_its_cause(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    for member in (ASH, BREE):
        blow = {"command_type": "damage_member", "character_id": member, "amount": 1_000}
        assert send(referee, session_id, blow) == oracle.execute(blow)
    log = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))
    [index] = [index for index, event in enumerate(log["events"]) if event["event_type"] == "game_over"]
    assert log["events"][index]["cause"] == "party_fallen"
    gained = [event for event in log["events"] if event["event_type"] == "condition_gained"]
    assert [(event["condition"], event["target_dead"]) for event in gained] == [("dead", True), ("dead", True)]


def test_a_referee_menu_reads_which_conditions_it_can_clear(player: TestClient, referee: TestClient) -> None:
    conditions = ok(referee.get("/v1/rules/commands/set_member_condition"))["json_schema"]["properties"]["condition"]
    assert conditions["enum"] == [str(condition) for condition in REFEREE_CONDITIONS]
    before = Oracle(roll_characters())
    assert before.execute(ENTER)["accepted"]
    attach(before.game, SLEEP, BREE)
    session_id, oracle = restored(player, referee, before.game)

    # Only the sleep spell holds the cleric asleep, so the referee's clear would end nothing.
    clearable = ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))["clear_member_condition_rejections"]
    assert clearable[ASH] == {}
    [other_cause] = clearable[BREE]["asleep"]
    assert (other_cause["code"], other_cause["params"]["reason"]) == ("party.condition.not_set", "other_cause")
    clear = {"command_type": "clear_member_condition", "character_id": BREE, "condition": "asleep"}
    refused = send(referee, session_id, clear)
    assert refused == oracle.execute(clear)
    assert refused["rejections"] == clearable[BREE]["asleep"]

    # Once the referee's own asleep is on the cleric too, the clear is accepted and ends the referee's effect alone.
    asleep = {"command_type": "set_member_condition", "character_id": BREE, "condition": "asleep"}
    assert send(referee, session_id, asleep) == oracle.execute(asleep)
    assert ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))["clear_member_condition_rejections"][BREE] == {
        "asleep": []
    }
    cleared = send(referee, session_id, clear, include="view")
    assert cleared == oracle.execute(clear) | {"view": oracle.view()}
    assert cleared["accepted"]
    assert "asleep" in next(member for member in cleared["view"]["party"] if member["id"] == BREE)["conditions"]
