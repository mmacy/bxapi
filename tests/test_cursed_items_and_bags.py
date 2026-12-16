from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.items import CoinPurse, MagicItemInstance
from osrlib.core.spells import MemorizedSpell, memorize_spells
from osrlib.data import load_classes, load_spells

from .support.characters import character_at, roll_characters
from .support.combat import SHOT, battle_round
from .support.scenario import Scenario, rejection_codes
from .support.sessions import EAST, ENGAGE, ENTER

SWORD_ID = "magic-item-0001"


def entry(view: dict[str, Any], member: int, instance_id: str) -> dict[str, Any]:
    """Return a member's carried or wielded magic item entry."""
    inventory = view["party"][member]["inventory"]
    [found] = [item for item in [*inventory["items"], *inventory["wielded"]] if item.get("instance_id") == instance_id]
    return found


def test_a_bag_of_holding_that_takes_treasure_is_identified_in_the_first_view(
    player: TestClient, referee: TestClient
) -> None:
    ash, bree = roll_characters()
    ash.inventory.items.append(MagicItemInstance(instance_id="magic-item-0900", template_id="bag_of_holding"))
    ash.inventory.purse = CoinPurse(gp=1000)
    play = Scenario(player, referee, [ash, bree])

    first = play.view()
    bag = entry(first, 0, "magic-item-0900")
    assert (bag["identified"], bag["template_id"]) == (True, "bag_of_holding")
    assert first["party"][0]["encumbrance"]["carried_coins"] == 600

    # The session identified the bag as it started, so no command's events announce it.
    entered = play.accept(ENTER)
    assert "item_identified" not in {event["event_type"] for event in entered["events"]}
    assert "item_identified" not in {event["event_type"] for event in play.log()}


def test_a_curse_that_remove_curse_lifts_stays_on_the_item_and_stops_holding_the_bearer(
    player: TestClient, referee: TestClient
) -> None:
    priest = character_at("Cleric", "cleric", 8)
    priest.spell_book = ()
    memorize_spells(priest, load_classes().get("cleric"), load_spells(), [MemorizedSpell(spell_id="remove_curse_c")])
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), priest], seed=13)
    hild, cleric = play.members
    play.play(
        ENTER,
        {"command_type": "grant_item", "character_id": hild, "item_id": "sword_minus_1_cursed"},
        {"command_type": "equip_item", "character_id": hild, "item_id": SWORD_ID},
        EAST,
        {
            "command_type": "spawn_monsters",
            "template_id": "goblin",
            "count_fixed": 1,
            "distance_feet": 5,
            "stance": "hostile",
        },
        ENGAGE,
    )
    assert "cursed" not in entry(play.view(), 0, SWORD_ID)

    # The first blow identifies the sword and reveals the curse, which holds the bearer to it.
    blow = play.accept(battle_round({"character_id": hild} | SHOT, {"character_id": cleric, "action": "hold"}))
    assert {"item_identified", "curse_revealed"} <= {event["event_type"] for event in blow["events"]}
    handover = {"character_id": hild, "action": "give_item", "item_id": SWORD_ID, "targets": [cleric]}
    refused = play.refuse(battle_round(handover, {"character_id": cleric, "action": "hold"}), "items.curse.stuck")
    assert refused["rejections"][0]["params"] == {"item": SWORD_ID, "character": hild}
    play.accept(battle_round({"character_id": hild} | SHOT, {"character_id": cleric, "action": "hold"}))
    stuck = entry(play.view(), 0, SWORD_ID)
    assert (stuck["identified"], stuck["cursed"], stuck["stuck"]) == (True, True, True)
    unequip = {"command_type": "unequip_item", "character_id": hild, "item_id": SWORD_ID}
    assert rejection_codes(play.refuse(unequip, "items.curse.stuck")) == ["items.curse.stuck"]
    # Nothing else moves the sword off the bearer either, not even a member who takes it from a helpless one.
    goods = {"character_id": hild, "item_ids": [SWORD_ID]}
    drop = {"command_type": "drop_items"} | goods
    give = {"command_type": "give_items", "recipient_id": cleric} | goods
    for command in (drop, give):
        refused = play.refuse(command, "items.curse.stuck")
        assert refused["rejections"][0]["params"] == {"item": SWORD_ID}
    play.play({"command_type": "set_member_condition", "character_id": hild, "condition": "paralysed"})
    take = {"command_type": "take_items", "character_id": cleric, "from_id": hild, "item_ids": [SWORD_ID]}
    assert rejection_codes(play.refuse(take, "items.curse.stuck")) == ["items.curse.stuck"]
    play.play({"command_type": "clear_member_condition", "character_id": hild, "condition": "paralysed"})

    # A magic item has no price, so the market refuses the sword for that reason and not for the curse.
    play.play({"command_type": "place_party", "location": {"kind": "town"}})
    sale = {"command_type": "sell_treasure", "character_id": hild, "item_ids": [SWORD_ID]}
    assert rejection_codes(play.refuse(sale, "town.sell.no_fixed_value")) == ["town.sell.no_fixed_value"]
    here = {"kind": "dungeon", "dungeon_id": "barrow", "level_number": 1, "position": [1, 0], "facing": "east"}
    play.play({"command_type": "place_party", "location": here})

    play.accept(
        {
            "command_type": "cast_spell",
            "character_id": cleric,
            "spell_id": "remove_curse_c",
            "mode": "cast",
            "targets": [hild],
        }
    )
    freed = entry(play.view(), 0, SWORD_ID)
    assert (freed["cursed"], freed["stuck"]) == (True, False)
    play.accept(unequip)


def test_buying_an_item_again_adds_to_the_stack(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters())
    ash = play.members[0]
    play.play({"command_type": "grant_coins", "character_id": ash, "coins": {"gp": 500}})

    def torches() -> list[int]:
        items = play.view()["party"][0]["inventory"]["items"]
        return [
            item["quantity"] for item in items if item["instance_type"] == "item" and item["template"]["id"] == "torch"
        ]

    play.play({"command_type": "purchase_equipment", "character_id": ash, "item_ids": ["torch"]})
    assert torches() == [6]
    play.play({"command_type": "purchase_equipment", "character_id": ash, "item_ids": ["torch"]})
    assert torches() == [12]
    # One purchase that names the item twice also leaves one stack.
    play.play({"command_type": "purchase_equipment", "character_id": ash, "item_ids": ["torch", "torch"]})
    assert torches() == [24]
