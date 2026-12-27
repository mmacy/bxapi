"""Adventures with a map through the API: overland travel, and what a player learns of a lost party."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bxapi.adventures import adventure_document
from tests.support.adventures import MARSH
from tests.support.characters import character_at
from tests.support.combat import goblins
from tests.support.scenario import Scenario
from tests.support.sessions import ok, player_bodies, problem

SET_OUT = {"command_type": "set_out"}
NORTH = {"command_type": "travel", "direction": "north"}
LEAVE = {"command_type": "leave_adventure"}

LOST_SEED = 16
"""A seed with which the party loses its way on its first step north and never notices."""

FLIGHT_SEED = 7
"""A seed with which the party fails to evade the goblins at once and runs for a day."""

REFEREE_EVENTS = {"hex_reached", "course_rolled", "encounter_check", "evasion_rolled", "flight_rolled"}


def on_the_marsh(player: TestClient, referee: TestClient, *, seed: int = LOST_SEED) -> Scenario:
    party = [character_at("Hild", "fighter", 5), character_at("Bran", "fighter", 5)]
    return Scenario(player, referee, party, adventure=MARSH, seed=seed)


def types_of(events: list[dict[str, Any]]) -> set[str]:
    return {event["event_type"] for event in events}


def referee_view(play: Scenario) -> dict[str, Any]:
    return ok(play.referee.get(f"/v1/sessions/{play.id}/referee-view"))


def what_a_player_reads(play: Scenario) -> str:
    """Return everything about the session that a player can read, as text."""
    return "\n".join(player_bodies(play.player, play.id))


# The adventure's info


def test_the_info_of_an_adventure_with_a_map_has_the_town_where_the_game_starts(
    player: TestClient, referee: TestClient
) -> None:
    created = ok(referee.post("/v1/adventures", json=adventure_document(MARSH)), 201)
    info = ok(player.get(f"/v1/adventures/{created['id']}"))
    assert info["town"] == {"name": "Alder", "description": "A town on stilts."}


def test_the_info_of_an_adventure_with_a_map_names_no_place_the_party_has_to_find(
    player: TestClient, referee: TestClient
) -> None:
    document = adventure_document(MARSH)
    validated = ok(player.post("/v1/adventures/validate", json=document))["adventure"]
    created = ok(referee.post("/v1/adventures", json=document), 201)
    info = ok(player.get(f"/v1/adventures/{created['id']}"))
    assert info["dungeons"] == validated["dungeons"] == [{"id": "hall", "name": "The Long Hall"}]
    shown = json.dumps([info, validated])
    for secret in ("vault", "Sunken", "crypt", "Names", "Heron", "marsh", "names_read", "swamp"):
        assert secret not in shown
    problem(player.get(f"/v1/adventures/{created['id']}/document"), 403, "referee_required")
    # The list has what osrlib's player view shows on the party's first chart.
    view = on_the_marsh(player, referee).view()
    assert [site["dungeon_id"] for site in view["travel"]["chart"]["sites"]] == ["hall"]


# Travel


def test_a_party_travels_on_the_map_and_comes_back_to_town(player: TestClient, referee: TestClient) -> None:
    play = on_the_marsh(player, referee)
    play.refuse({"command_type": "enter_dungeon", "dungeon_id": "hall"}, "travel.map.use_road")
    play.play(SET_OUT)
    assert ok(player.get(f"/v1/sessions/{play.id}"))["mode"] == play.view()["mode"] == "traveling"
    assert play.view()["expedition_open"] is True
    play.play({"command_type": "enter_dungeon", "dungeon_id": "hall"}, {"command_type": "leave_dungeon"})
    play.play({"command_type": "enter_town"})
    view = play.view()
    assert (view["mode"], view["expedition_open"]) == ("town", False)


def test_a_travelling_session_restores_from_a_save(player: TestClient, referee: TestClient) -> None:
    play = on_the_marsh(player, referee)
    play.play(SET_OUT, NORTH)
    saved = ok(player.post(f"/v1/sessions/{play.id}/saves", json={}), 201)
    document = ok(referee.get(f"/v1/saves/{saved['id']}/document"))
    again = Scenario.restored(player, referee, document)
    assert again.view()["travel"] == play.view()["travel"]
    assert referee_view(again)["journey"] == referee_view(play)["journey"]
    again.play(NORTH)


def test_a_player_never_learns_that_the_party_is_lost(player: TestClient, referee: TestClient) -> None:
    play = on_the_marsh(player, referee)
    outcomes = [play.accept(command, include="view") for command in (SET_OUT, NORTH, NORTH)]

    # The party believes that it went straight north, and the referee sees where it is.
    journey = referee_view(play)["journey"]
    assert (journey["at"], journey["reckoned"]) == ("0603", "0402")
    view = play.view()
    assert view["travel"]["at"] == "0402"
    assert "journey" not in view

    referee_log = play.log(referee=True)
    assert {"hex_reached", "course_rolled", "encounter_check"} <= types_of(referee_log)
    assert {event["at"] for event in referee_log if event["event_type"] == "hex_reached"} == {"0504", "0603"}
    seen = [event for outcome in outcomes for event in outcome["events"]]
    assert not REFEREE_EVENTS & types_of(seen + play.log())
    assert [event["at"] for event in play.log() if event["event_type"] == "hex_entered"] == ["0403", "0402"]
    # Each move names a neighbour of the hex where the party believes it is, and 0504 is one of 0404 and of 0403.
    for outcome in outcomes:
        assert outcome["view"]["travel"].pop("moves")
    for text in (what_a_player_reads(play), json.dumps(outcomes)):
        for secret in ('"0504"', '"0603"', "reckoned", "veer", "journey"):
            assert secret not in text
    problem(player.get(f"/v1/sessions/{play.id}/referee-view"), 403, "referee_required")
    problem(player.get(f"/v1/sessions/{play.id}/events", params={"visibility": "referee"}), 403, "referee_required")


def test_a_player_never_sees_the_rolls_of_a_flight_on_the_road(player: TestClient, referee: TestClient) -> None:
    play = on_the_marsh(player, referee, seed=FLIGHT_SEED)
    play.play(SET_OUT, goblins(90, stance="hostile"))
    outcome = play.accept({"command_type": "evade"}, include="view")
    assert {"evasion_rolled", "flight_rolled"} <= types_of(play.log(referee=True))
    assert not REFEREE_EVENTS & types_of(outcome["events"] + play.log())
    text = what_a_player_reads(play) + json.dumps(outcome)
    assert "evasion_rolled" not in text and "flight_rolled" not in text


# Leaving


@pytest.mark.parametrize("on_the_road", [False, True])
def test_leaving_the_adventure_ends_the_session(player: TestClient, referee: TestClient, on_the_road: bool) -> None:
    play = on_the_marsh(player, referee)
    if on_the_road:
        play.play(SET_OUT)
    outcome = play.accept(LEAVE)
    assert (outcome["mode"], outcome["ended"]) == ("left", True)
    info = ok(player.get(f"/v1/sessions/{play.id}"))
    assert (info["mode"], info["ended"]) == ("left", True)
    listed = ok(player.get("/v1/sessions", params={"mode": "left"}))
    assert [item["id"] for item in listed["items"]] == [play.id]
    play.refuse(SET_OUT, "session.command.wrong_mode")
