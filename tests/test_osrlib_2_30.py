"""Shared provisions, which osrlib 2.30.0 adds, through HTTP.

osrlib 2.30.0 feeds and waters the party from what it carries together. A member who carries no ration eats one from
the companion who carries the most, and the `provisions` event's `from_id` names that companion. When the rations
don't cover every member, they go to the members with the most days without food. One waterskin waters every member.
The player view's `supplies.food_days`, `food_short_first_ids`, and `water_short_ids` report the shared supplies. The
server adds no logic for any of this, so each test plays a party beside an osrlib session that plays the same
commands, passes days with the referee's `advance_time`, which makes no wandering checks, and reads what each role
gets.
"""

from typing import Any

from fastapi.testclient import TestClient

from .scenario import Scenario
from .test_sessions import ENTER, character_at

DAY = {"command_type": "advance_time", "n": 1, "unit": "day"}


def grant(member: str, item_id: str, quantity: int = 1) -> dict[str, Any]:
    return {"command_type": "grant_item", "character_id": member, "item_id": item_id, "quantity": quantity}


def a_party(player: TestClient, referee: TestClient, *, in_dungeon: bool = True) -> Scenario:
    """Return a session whose party is Hild, Bree, and Wren, in that marching order, carrying nothing."""
    party = [character_at("Hild", "fighter", 1), character_at("Bree", "cleric", 1), character_at("Wren", "thief", 1)]
    play = Scenario(player, referee, party)
    if in_dungeon:
        play.play(ENTER)
    return play


def meals(outcome: dict[str, Any]) -> list[tuple[str, str, str, str | None]]:
    """Return the `kind`, `code`, `character_id`, and `from_id` of each `provisions` event in an outcome."""
    return [
        (event["kind"], event["code"], event["character_id"], event["from_id"])
        for event in outcome["events"]
        if event["event_type"] == "provisions"
    ]


def food(view: dict[str, Any]) -> dict[str, Any]:
    """Return the food fields of a player view's `supplies`."""
    supplies = view["supplies"]
    keys = ("rations_standard", "rations_iron", "food_days", "food_days_shared", "food_short_first_ids")
    return {key: supplies[key] for key in keys}


def test_a_member_with_no_ration_eats_from_the_companion_who_carries_the_most(
    player: TestClient, referee: TestClient
) -> None:
    play = a_party(player, referee)
    hild, bree, wren = play.members
    play.play(grant(hild, "rations_standard"), grant(bree, "rations_iron", 3), grant(wren, "waterskin"))

    # Four rations feed three members for one day. At the feeding after it, one ration is left, and every member
    # will have eaten the day before, so the first member in marching order eats it.
    assert food(play.view()) == {
        "rations_standard": 1,
        "rations_iron": 3,
        "food_days": 1,
        "food_days_shared": 1,
        "food_short_first_ids": [bree, wren],
    }

    # Hild and Bree eat their own rations. Wren carries none and eats from Bree, who carries the most after that,
    # though Hild comes first in marching order.
    outcome = play.accept(DAY)
    assert meals(outcome) == [
        ("food", "exploration.provisions.consumed", hild, None),
        ("water", "exploration.provisions.consumed", hild, None),
        ("food", "exploration.provisions.consumed", bree, None),
        ("water", "exploration.provisions.consumed", bree, None),
        ("food", "exploration.provisions.consumed", wren, bree),
        ("water", "exploration.provisions.consumed", wren, None),
    ]
    [shared] = [line for line in outcome["messages"] if "pack" in line]
    assert shared == f"{wren} consumes the day's food from {bree}'s pack."
    view = play.view()
    assert view["deprivation"] == {}
    assert food(view) == {
        "rations_standard": 0,
        "rations_iron": 1,
        "food_days": 0,
        "food_days_shared": 0,
        "food_short_first_ids": [bree, wren],
    }

    # Hild carries nothing now, so Hild eats Bree's last ration, and the other two go short.
    outcome = play.accept(DAY)
    assert [meal for meal in meals(outcome) if meal[0] == "food"] == [
        ("food", "exploration.provisions.consumed", hild, bree),
        ("food", "exploration.provisions.short", bree, None),
        ("food", "exploration.provisions.short", wren, None),
    ]


def test_short_rations_go_to_the_members_longest_without_food(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee)
    hild, bree, wren = play.members
    play.play(grant(hild, "rations_standard"), grant(bree, "waterskin"))

    # One ration among three members who have all eaten: the first in marching order eats it.
    assert food(play.view())["food_short_first_ids"] == [bree, wren]
    play.accept(DAY)
    view = play.view()
    assert view["deprivation"] == {
        bree: {"food_days": 1, "water_days": 0},
        wren: {"food_days": 1, "water_days": 0},
    }
    # With no rations left, the list names every member.
    assert food(view)["food_days"] == 0 and food(view)["food_short_first_ids"] == [hild, bree, wren]

    # The next ration is Hild's, but Bree and Wren have gone longer without food, and Bree comes first of the two.
    play.play(grant(hild, "rations_standard"))
    assert food(play.view())["food_short_first_ids"] == [hild, wren]
    outcome = play.accept(DAY)
    assert [meal for meal in meals(outcome) if meal[0] == "food"] == [
        ("food", "exploration.provisions.short", hild, None),
        ("food", "exploration.provisions.consumed", bree, hild),
        ("food", "exploration.provisions.short", wren, None),
    ]
    assert play.view()["deprivation"] == {
        hild: {"food_days": 1, "water_days": 0},
        wren: {"food_days": 2, "water_days": 0},
    }


def test_one_waterskin_waters_every_member(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee)
    hild, bree, wren = play.members
    play.play(grant(hild, "rations_standard", 3))

    # With no waterskin in the party, every member goes short of water.
    supplies = play.view()["supplies"]
    assert (supplies["waterskins"], supplies["water_short_ids"]) == (0, [hild, bree, wren])
    outcome = play.accept(DAY)
    assert [meal[1] for meal in meals(outcome) if meal[0] == "water"] == ["exploration.provisions.short"] * 3

    # A waterskin that the last member carries waters all three, and the view names nobody.
    play.play(grant(wren, "waterskin"))
    supplies = play.view()["supplies"]
    assert (supplies["waterskins"], supplies["water_short_ids"]) == (1, [])
    outcome = play.accept(DAY)
    assert [meal for meal in meals(outcome) if meal[0] == "water"] == [
        ("water", "exploration.provisions.consumed", member, None) for member in (hild, bree, wren)
    ]
    # The three rations fed the party on the first day, so it now goes short of food alone.
    assert {days["water_days"] for days in play.view()["deprivation"].values()} == {0}


def test_in_town_a_member_with_no_ration_takes_none_from_a_companion(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee, in_dungeon=False)
    hild, bree, wren = play.members
    play.play(grant(hild, "rations_standard", 2))

    outcome = play.accept(DAY)
    assert [meal for meal in meals(outcome) if meal[0] == "food"] == [
        ("food", "exploration.provisions.consumed", member, None) for member in (hild, bree, wren)
    ]
    # Hild ate one ration, and the town fed the others.
    assert food(play.view())["rations_standard"] == 1


def test_a_player_reads_whose_ration_a_member_ate(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee)
    hild, bree, wren = play.members
    play.play(grant(hild, "rations_standard", 3), grant(hild, "waterskin"))
    play.accept(DAY)

    # A member's id is no secret from the players, so the player's copy of each provisions event is the referee's.
    def provisions(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [event for event in events if event["event_type"] == "provisions"]

    as_player = provisions(play.log())
    assert as_player == provisions(play.log(referee=True))
    assert [event["from_id"] for event in as_player if event["kind"] == "food"] == [None, hild, hild]
    page = player.get(f"/v1/sessions/{play.id}/events", params={"limit": 500}).json()
    assert f"{bree} consumes the day's food from {hild}'s pack." in page["messages"]
    assert f"{wren} consumes the day's food from {hild}'s pack." in page["messages"]
