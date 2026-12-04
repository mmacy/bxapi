from typing import Any

from fastapi.testclient import TestClient

from .scenario import Scenario
from .test_sessions import EAST, ENTER, WEST, character_at

TOWN = {"command_type": "travel_to_town"}
STAIRS = {"command_type": "use_stairs"}
TO_TOWN = {"command_type": "place_party", "location": {"kind": "town"}}
STAIRS_DOWN = {
    "command_type": "place_party",
    "location": {"kind": "dungeon", "dungeon_id": "barrow", "level_number": 1, "position": [4, 0], "facing": "east"},
}
AT_THE_ENTRANCE = {
    "command_type": "place_party",
    "location": {"kind": "dungeon", "dungeon_id": "barrow", "level_number": 1, "position": [0, 0], "facing": "east"},
}


def pair(player: TestClient, referee: TestClient) -> Scenario:
    return Scenario(player, referee, [character_at("Hild", "fighter", 3), character_at("Bran", "fighter", 3)], seed=13)


def condition(member: str, name: str) -> dict[str, Any]:
    return {"command_type": "set_member_condition", "character_id": member, "condition": name}


def test_an_overloaded_party_cannot_travel_to_town_and_the_view_stops_offering_the_trip(
    player: TestClient, referee: TestClient
) -> None:
    play = pair(player, referee)
    hild, _ = play.members
    play.play(ENTER)
    assert play.view()["can_travel_to_town"] is True
    play.play({"command_type": "grant_coins", "character_id": hild, "coins": {"gp": 3000}})
    view = play.view()
    assert (view["can_travel_to_town"], view["party"][0]["movement_rate_feet"]) == (False, 0)
    for command in (TOWN, EAST):
        refused = play.refuse(command, "exploration.move.cannot_move")
        assert refused["rejections"][0]["params"] == {"reason": "overloaded"}


def test_an_overloaded_party_in_town_cannot_enter_a_dungeon(player: TestClient, referee: TestClient) -> None:
    play = pair(player, referee)
    hild, _ = play.members
    play.play({"command_type": "grant_coins", "character_id": hild, "coins": {"gp": 3000}})
    refused = play.refuse(ENTER, "exploration.move.cannot_move")
    assert refused["rejections"][0]["params"] == {"reason": "overloaded"}


def test_a_party_with_a_paralysed_member_cannot_travel_to_town(player: TestClient, referee: TestClient) -> None:
    play = pair(player, referee)
    hild, _ = play.members
    play.play(ENTER, condition(hild, "paralysed"))
    assert play.view()["can_travel_to_town"] is False
    refused = play.refuse(TOWN, "exploration.move.cannot_move")
    assert refused["rejections"][0]["params"] == {"character": hild}
    play.play({"command_type": "clear_member_condition", "character_id": hild, "condition": "paralysed"})
    assert play.view()["can_travel_to_town"] is True
    play.play(TOWN)


def test_a_party_that_carries_a_statue_can_walk_climb_and_travel(player: TestClient, referee: TestClient) -> None:
    play = pair(player, referee)
    hild, _ = play.members
    play.play(ENTER, condition(hild, "petrified"))
    assert play.view()["party"][0]["conditions"] == ["petrified"]
    play.play(EAST, WEST, STAIRS_DOWN, STAIRS, AT_THE_ENTRANCE, TOWN)
    assert play.view()["mode"] == "town"
    play.play(ENTER)
    assert play.view()["mode"] == "exploring"


def test_a_party_with_no_living_member_cannot_move_in_town_or_underground(
    player: TestClient, referee: TestClient
) -> None:
    play = pair(player, referee)
    hild, bran = play.members
    play.play(ENTER)
    for member in (hild, bran):
        play.play({"command_type": "damage_member", "character_id": member, "amount": 999})
    assert play.view()["mode"] == "game_over"

    # A referee can place a dead party in town or in a dungeon, and it can't walk out of either.
    play.play(TO_TOWN)
    assert play.refuse(ENTER, "exploration.move.cannot_move")["rejections"][0]["params"] == {
        "reason": "no_living_member"
    }
    play.play(AT_THE_ENTRANCE)
    for command in (EAST, STAIRS, TOWN):
        refused = play.refuse(command, "exploration.move.cannot_move")
        assert refused["rejections"][0]["params"] == {"reason": "no_living_member"}
    assert play.view()["can_travel_to_town"] is False
