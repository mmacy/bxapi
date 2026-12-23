from typing import Any

from fastapi.testclient import TestClient

from .support.characters import character_at
from .support.scenario import Scenario
from .support.sessions import EAST, ENTER, ok

GOBLINS = {
    "command_type": "spawn_monsters",
    "template_id": "goblin",
    "count_fixed": 2,
    "distance_feet": 30,
    "stance": "indifferent",
}
"""Two goblins 30 feet away that don't attack, so the encounter stays outside a battle."""
LIGHTNING_ID = "magic-item-0001"
FEAR_ID = "magic-item-0002"


def use(member: str, item_id: str, group: str = "group-0001") -> dict[str, Any]:
    return {"command_type": "use_item", "character_id": member, "item_id": item_id, "target_id": group}


def encounter_with_wands(player: TestClient, referee: TestClient, seed: int) -> tuple[Scenario, str]:
    """Return a scenario with two goblins in an open encounter, and the magic-user who holds two wands.

    The first wand is a wand of lightning bolts (`LIGHTNING_ID`) and the second a wand of fear (`FEAR_ID`).
    """
    play = Scenario(
        player, referee, [character_at("Hild", "fighter", 3), character_at("Wren", "magic_user", 3)], seed=seed
    )
    wren = play.members[1]
    for item_id in ("wand_of_lightning_bolts", "wand_of_fear"):
        play.play({"command_type": "grant_item", "character_id": wren, "item_id": item_id})
    play.play(ENTER, EAST, GOBLINS)
    assert play.view()["mode"] == "encounter"
    return play, wren


def defeated(play: Scenario) -> list[tuple[str, int]]:
    """Return the outcome and experience of each monster that the party defeated, from the referee's view."""
    view = ok(play.referee.get(f"/v1/sessions/{play.id}/referee-view"))
    return [(record["outcome"], record["xp"]) for record in view["defeated_monsters"]]


def ended(outcome: dict[str, Any]) -> list[str]:
    return [event["outcome"] for event in outcome["events"] if event["event_type"] == "encounter_ended"]


def test_a_wand_that_kills_the_last_monster_outside_a_battle_wins_the_encounter(
    player: TestClient, referee: TestClient
) -> None:
    play, wren = encounter_with_wands(player, referee, 13)
    outcome = play.accept(use(wren, LIGHTNING_ID))
    assert ended(outcome) == ["victory"]
    assert [event["outcome"] for event in outcome["events"] if event["event_type"] == "monster_defeated"] == [
        "slain",
        "slain",
    ]
    view = play.view()
    assert view["mode"] == "exploring" and view["encounter"] is None
    # The experience waits in the referee's record, and a player's event states none of it.
    assert defeated(play) == [("slain", 5), ("slain", 5)]
    assert [event["xp"] for event in outcome["events"] if event["event_type"] == "monster_defeated"] == [0, 0]


def test_a_monster_that_resists_a_wand_outside_a_battle_attacks(player: TestClient, referee: TestClient) -> None:
    play, wren = encounter_with_wands(player, referee, 13)
    frightened = play.accept(use(wren, FEAR_ID))
    # One goblin saves, and the other runs away as the round closes. The one that stayed turns hostile and attacks.
    [escaped] = [event for event in frightened["events"] if event["event_type"] == "monster_escaped"]
    assert (escaped["label"], escaped["count"]) == ("goblin", 1)
    [turned] = [event for event in frightened["events"] if event["event_type"] == "stance_changed"]
    assert (turned["stance"], turned["cause"]) == ("hostile", "attacked")
    assert ended(frightened) == [] and frightened["mode"] == "battle"
    stayed = [group["id"] for group in play.view()["encounter"]["groups"] if not group["fled"]]
    assert stayed == ["group-0001"]


def test_monsters_frightened_outside_a_battle_escape_and_the_last_kill_wins_the_encounter(
    player: TestClient, referee: TestClient
) -> None:
    # The seed surprises the goblins, so the one that saves can't attack before the party's next command.
    play, wren = encounter_with_wands(player, referee, 24)
    frightened = play.accept(use(wren, FEAR_ID))
    assert ended(frightened) == [] and frightened["mode"] == "encounter"
    encounter = play.view()["encounter"]
    assert encounter["stance"] == "hostile" and [group["count"] for group in encounter["groups"]] == [1, 1]

    outcome = play.accept(use(wren, LIGHTNING_ID))
    assert [event["event_type"] for event in outcome["events"]].count("monster_escaped") == 1
    assert ended(outcome) == ["victory"]
    assert sorted(event["outcome"] for event in outcome["events"] if event["event_type"] == "monster_defeated") == [
        "routed",
        "slain",
    ]
    assert play.view()["mode"] == "exploring"
    assert sorted(defeated(play)) == [("routed", 5), ("slain", 5)]


def test_an_encounter_whose_monsters_all_run_away_outside_a_battle_wins(
    player: TestClient, referee: TestClient
) -> None:
    play, wren = encounter_with_wands(player, referee, 21)
    outcome = play.accept(use(wren, FEAR_ID))
    assert [event["event_type"] for event in outcome["events"]].count("monster_escaped") >= 1
    assert ended(outcome) == ["victory"]
    assert [event["outcome"] for event in outcome["events"] if event["event_type"] == "monster_defeated"] == [
        "routed",
        "routed",
    ]
    assert play.view()["mode"] == "exploring"
    assert defeated(play) == [("routed", 5), ("routed", 5)]


def test_a_scroll_spell_that_kills_the_last_monster_outside_a_battle_wins_the_encounter(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(
        player, referee, [character_at("Hild", "fighter", 3), character_at("Wren", "magic_user", 5)], seed=13
    )
    wren = play.members[1]
    scroll = {
        "command_type": "grant_item",
        "character_id": wren,
        "item_id": "spell_scroll_1",
        "spell_ids": ["fire_ball"],
    }
    play.play(scroll, {"command_type": "grant_item", "character_id": wren, "item_id": "torch"})
    play.play({"command_type": "grant_item", "character_id": wren, "item_id": "tinder_box"}, ENTER)
    play.play({"command_type": "light_source", "character_id": wren, "item_id": "torch", "until_lit": True}, EAST)
    play.play(GOBLINS | {"count_fixed": 1})
    read = {
        "command_type": "use_item",
        "character_id": wren,
        "item_id": "magic-item-0001",
        "spell_id": "fire_ball",
        "mode": "damage",
        "targets": ["monster-0001"],
    }
    outcome = play.accept(read)
    assert ended(outcome) == ["victory"]
    assert defeated(play) == [("slain", 5)]
    assert play.view()["mode"] == "exploring"


def test_a_turning_that_turns_every_monster_ends_the_encounter_outside_a_battle(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), character_at("Cleric", "cleric", 3)], seed=2)
    cleric = play.members[1]
    play.play(ENTER, EAST, GOBLINS | {"template_id": "zombie"})
    outcome = play.accept({"command_type": "turn_undead", "character_id": cleric})
    # Turning ends the encounter on the spot. No group gets away later, so no event says that one escaped.
    assert ended(outcome) == ["turned"]
    assert "monster_escaped" not in {event["event_type"] for event in outcome["events"]}
    assert [record[0] for record in defeated(play)] == ["routed", "routed"]
    assert play.view()["mode"] == "exploring"


def test_a_turning_at_npc_adventurers_fails_and_play_goes_on(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), character_at("Cleric", "cleric", 3)], seed=2)
    npcs = {
        "command_type": "spawn_npc_party",
        "party_kind": "basic",
        "count_fixed": 2,
        "distance_feet": 30,
        "stance": "indifferent",
    }
    play.play(ENTER, EAST, npcs)
    outcome = play.accept({"command_type": "turn_undead", "character_id": play.members[1]})
    assert ended(outcome) == []
