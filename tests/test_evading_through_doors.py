from typing import Any

from fastapi.testclient import TestClient

from .support.adventures import DOORED_HALL, ENTER_HALL
from .support.characters import caster_with_door_spells, character_at
from .support.scenario import Scenario, event_codes
from .support.sessions import EAST, ok, opened_at, problem

OPEN_EAST = {"command_type": "open_door", "direction": "east"}
WOLVES = {
    "command_type": "spawn_monsters",
    "template_id": "normal_wolf",
    "count_fixed": 2,
    "distance_feet": 240,
    "stance": "hostile",
}
"""Two hostile wolves 240 feet away, which run faster than the party, so an evasion becomes a pursuit."""
WAIT = {"command_type": "wait"}


def at_the_door(player: TestClient, referee: TestClient, *, spikes: bool = True) -> Scenario:
    """Return a scenario in which the party stands east of a door it opened, as wolves appear.

    Hild carries iron spikes when `spikes` is true.
    """
    wren = caster_with_door_spells()
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), wren], adventure=DOORED_HALL, seed=13)
    play.play(ENTER_HALL, OPEN_EAST, EAST)
    if spikes:
        play.play({"command_type": "grant_item", "character_id": play.members[0], "item_id": "iron_spikes"})
    assert opened_at(play.accept(WOLVES)) == [WOLVES["distance_feet"]]
    assert play.view()["mode"] == "encounter"
    return play


def edge(view: dict[str, Any]) -> dict[str, Any]:
    return view["explored"][0]["edges"]["1,0:west"]


def test_a_party_flees_through_a_door_and_wedges_it(player: TestClient, referee: TestClient) -> None:
    play = at_the_door(player, referee)
    assert edge(play.view())["door_open"] is True

    fled = play.accept({"command_type": "evade", "through": "west", "spike": True})
    assert event_codes(fled) == [
        ("door", "exploration.door.closed"),
        ("evasion", "encounter.evasion.pursuit"),
        ("pursuit", "encounter.pursuit.round"),
        ("item_consumed", "exploration.item.consumed"),
        ("door", "exploration.door.wedged"),
    ]
    assert fled["mode"] == "encounter"

    # The next round of the chase finds the door wedged shut, so the pursuit ends with the party on the far cell.
    escaped = play.accept(WAIT)
    assert event_codes(escaped) == [
        ("pursuit", "encounter.pursuit.blocked"),
        ("encounter_ended", "encounter.ended"),
        ("party_moved", "exploration.party.moved"),
    ]
    assert escaped["events"][1]["outcome"] == "escaped"
    assert (escaped["events"][2]["x"], escaped["events"][2]["y"]) == (0, 0)
    view = play.view()
    assert (view["mode"], view["location"]["position"]) == ("exploring", [0, 0])
    assert (edge(view)["door_open"], edge(view)["door_wedged"]) == (False, True)
    play.refuse({"command_type": "wedge_door", "direction": "east"}, "exploration.door.wedged")

    # The players read the same events the referee does, minus the referee's own.
    shown = [event["code"] for event in play.log()]
    assert shown == [event["code"] for event in play.log(referee=True) if event["visibility"] == "player"]


def test_a_party_flees_through_a_door_and_holds_it_with_a_spell(player: TestClient, referee: TestClient) -> None:
    play = at_the_door(player, referee)
    _, wren = play.members
    flee = {"command_type": "evade", "through": "west", "door_spell": "hold_portal", "caster_id": wren}
    fled = play.accept(flee)
    assert event_codes(fled)[-2:] == [("spell_cast", "magic.cast.cast"), ("door", "exploration.door.held")]
    assert fled["events"][-2]["target_ids"] == ["door:hall:1:1,0:west"]
    assert [spell["spell_id"] for spell in play.view()["party"][1]["memorized_spells"]] == ["knock"]

    escaped = play.accept(WAIT)
    assert event_codes(escaped)[0] == ("pursuit", "encounter.pursuit.blocked")
    view = play.view()
    assert (view["mode"], view["location"]["position"]) == ("exploring", [0, 0])
    assert (edge(view)["door_held"], edge(view)["door_wedged"]) == (True, False)
    play.refuse(OPEN_EAST, "exploration.door.held")


def test_a_flight_through_a_door_the_session_refuses_changes_nothing(player: TestClient, referee: TestClient) -> None:
    play = at_the_door(player, referee)
    _, wren = play.members
    through = {"command_type": "evade", "through": "west"}
    play.refuse(through | {"through": "north"}, "exploration.door.no_door")
    play.refuse(through | {"door_spell": "knock", "caster_id": wren}, "encounter.evade.not_a_door_spell")
    play.refuse(through | {"door_spell": "hold_portal", "caster_id": play.members[0]}, "magic.cast.not_memorized")
    play.refuse(through | {"door_spell": "no_such_spell", "caster_id": wren}, "magic.cast.unknown_spell")


def test_a_party_with_no_spike_cannot_wedge_a_door(player: TestClient, referee: TestClient) -> None:
    play = at_the_door(player, referee, spikes=False)
    play.refuse({"command_type": "evade", "through": "west", "spike": True}, "exploration.door.no_spike")


def test_a_party_cannot_flee_through_a_shut_door(player: TestClient, referee: TestClient) -> None:
    wren = caster_with_door_spells()
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), wren], adventure=DOORED_HALL, seed=13)
    play.play(ENTER_HALL, OPEN_EAST, EAST, {"command_type": "close_door", "direction": "west"}, WOLVES)
    play.refuse({"command_type": "evade", "through": "west"}, "encounter.evade.door_shut")
    play.refuse({"command_type": "evade", "through": "west", "spike": True}, "encounter.evade.door_shut")


def test_a_flight_the_models_cannot_build_is_a_validation_error(player: TestClient, referee: TestClient) -> None:
    play = at_the_door(player, referee)
    before = play.snapshot()
    _, wren = play.members
    for body in (
        {"command_type": "evade", "spike": True},
        {"command_type": "evade", "through": "west", "door_spell": "hold_portal"},
        {"command_type": "evade", "through": "west", "caster_id": wren},
        {"command_type": "evade", "door_spell": "hold_portal", "caster_id": wren},
    ):
        found = problem(player.post(f"/v1/sessions/{play.id}/commands", json=body), 422, "validation_error")
        assert found["errors"][0]["loc"] == ["body", "evade"]
    assert play.snapshot() == before
    assert ok(player.get(f"/v1/sessions/{play.id}"))["revision"] == before["revision"]


def test_a_party_cannot_flee_through_a_door_that_is_already_wedged_open(
    player: TestClient, referee: TestClient
) -> None:
    wren = caster_with_door_spells()
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), wren], adventure=DOORED_HALL, seed=13)
    hild, _ = play.members
    play.play(
        ENTER_HALL,
        OPEN_EAST,
        EAST,
        {"command_type": "grant_item", "character_id": hild, "item_id": "iron_spikes"},
        {"command_type": "wedge_door", "direction": "west"},
        WOLVES,
    )
    assert (edge(play.view())["door_open"], edge(play.view())["door_wedged"]) == (True, True)
    for flight in ({}, {"spike": True}):
        play.refuse({"command_type": "evade", "through": "west"} | flight, "exploration.door.wedged")


def test_a_pursuer_with_far_more_hit_dice_than_the_caster_breaks_a_held_door(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(
        player,
        referee,
        [character_at("Hild", "fighter", 3), caster_with_door_spells()],
        adventure=DOORED_HALL,
        seed=13,
    )
    # A griffon has 7 Hit Dice and the caster is third level, so the hold is no bar, and it flies faster than the party.
    griffon = WOLVES | {"template_id": "griffon", "count_fixed": 1, "distance_feet": 400}
    play.play(ENTER_HALL, OPEN_EAST, EAST)
    assert opened_at(play.accept(griffon)) == [griffon["distance_feet"]]
    _, wren = play.members
    play.accept({"command_type": "evade", "through": "west", "door_spell": "hold_portal", "caster_id": wren})
    assert edge(play.view())["door_held"] is True

    broken = play.accept(WAIT, referee_events=True)
    assert [event["code"] for event in broken["events"] if event["event_type"] == "door"] == [
        "exploration.door.hold_broken",
        "exploration.door.opened",
    ]
    hold = [event for event in broken["events"] if event["code"] == "exploration.door.hold_broken"]
    assert [event["visibility"] for event in hold] == ["referee"]
    # The players read that the door opened, and never what opened it.
    shown = [event["code"] for event in play.log() if event["event_type"] == "door"]
    assert shown[-1] == "exploration.door.opened" and "exploration.door.hold_broken" not in shown
    view = play.view()
    assert (view["mode"], edge(view)["door_held"]) == ("encounter", False)
