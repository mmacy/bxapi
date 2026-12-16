"""Build battle commands and check the equipment a party member readies."""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.ruleset import Ruleset

from tests.support.characters import character_at
from tests.support.scenario import Scenario
from tests.support.sessions import ENGAGE, ENTER, opened_at

__all__ = [
    "SHIELD_ID",
    "SHOT",
    "a_party",
    "battle_round",
    "equip",
    "gear",
    "goblins",
    "grant",
    "in_battle",
    "readied",
    "ready",
]

SHOT = {"action": "attack", "target_group_id": "group-0001"}


def battle_round(*declarations: dict[str, Any]) -> dict[str, Any]:
    return {"command_type": "resolve_battle_round", "declarations": list(declarations)}


SHIELD_ID = "magic-item-0001"
"""The instance id of the first magic item the referee grants in a session."""


def grant(member: str, item_id: str) -> dict[str, Any]:
    return {"command_type": "grant_item", "character_id": member, "item_id": item_id, "quantity": 1}


def equip(member: str, item_id: str) -> dict[str, Any]:
    return {"command_type": "equip_item", "character_id": member, "item_id": item_id}


def ready(member: str, item_id: str) -> dict[str, Any]:
    return {"command_type": "ready_item", "character_id": member, "item_id": item_id}


def goblins(distance_feet: int, **fields: Any) -> dict[str, Any]:
    return {
        "command_type": "spawn_monsters",
        "template_id": "goblin",
        "count_fixed": 2,
        "distance_feet": distance_feet,
    } | fields


def a_party(
    player: TestClient, referee: TestClient, *, shield: str = "shield", ruleset: Ruleset | None = None
) -> Scenario:
    """Return a session in the barrow whose fighter Hild wields a sword and wears `shield`, beside the cleric Bree.

    Hild's pack holds a two-handed sword. Bree's pack holds a mace, a sword, which a cleric may not use, leather armour,
    and a ration. With the catalog id of a magic shield, the referee grants it as `SHIELD_ID`. The session plays under
    `ruleset`, or under the rules as written when it's `None`.
    """
    party = [character_at("Hild", "fighter", 1), character_at("Bree", "cleric", 1)]
    play = Scenario(player, referee, party, ruleset=ruleset)
    hild, bree = play.members
    worn = "shield" if shield == "shield" else SHIELD_ID
    play.play(
        grant(hild, "sword"),
        grant(hild, shield),
        grant(hild, "two_handed_sword"),
        equip(hild, "sword"),
        equip(hild, worn),
        grant(bree, "mace"),
        grant(bree, "sword"),
        grant(bree, "leather"),
        grant(bree, "rations_standard"),
        ENTER,
    )
    return play


def in_battle(
    player: TestClient, referee: TestClient, *, shield: str = "shield", ruleset: Ruleset | None = None
) -> Scenario:
    """Return `a_party` in a battle with two hostile goblins 5' away."""
    play = a_party(player, referee, shield=shield, ruleset=ruleset)
    spawn = goblins(5, stance="hostile")
    outcome = play.accept(spawn)
    assert opened_at(outcome) == [spawn["distance_feet"]]
    if outcome["mode"] == "encounter":
        outcome = play.accept(ENGAGE)
    assert outcome["mode"] == "battle"
    return play


def readied(outcome: dict[str, Any]) -> list[dict[str, Any]]:
    return [event for event in outcome["events"] if event["event_type"] == "item_readied"]


def gear(view: dict[str, Any], index: int) -> tuple[list[str], str | None]:
    """Return the ids of what a member wields and the id of the shield they wear, as a command names each."""

    def item_id(entry: dict[str, Any]) -> str:
        return entry["instance_id"] if entry["instance_type"] == "magic_item" else entry["template"]["id"]

    inventory = view["party"][index]["inventory"]
    shield = inventory["shield"]
    return [item_id(entry) for entry in inventory["wielded"]], None if shield is None else item_id(shield)
