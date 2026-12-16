from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.spells import MemorizedSpell, memorize_spells
from osrlib.data import load_classes, load_spells

from .support.characters import character_at
from .support.combat import battle_round
from .support.scenario import Scenario, event_codes
from .support.sessions import EAST, ENGAGE, ENTER, ok

OGRES = {
    "command_type": "spawn_monsters",
    "template_id": "ogre",
    "count_fixed": 2,
    "distance_feet": 5,
    "stance": "hostile",
}
"""Two hostile ogres within reach, so a battle opens at once."""
SCROLL_ID = "magic-item-0001"
WAND_ID = "magic-item-0002"


def hold(member: str) -> dict[str, Any]:
    return {"character_id": member, "action": "hold"}


def start(player: TestClient, referee: TestClient) -> tuple[Scenario, str, str, str]:
    """Return a scenario in the barrow's first room, and the ids of a fighter, a cleric, and a magic-user.

    The cleric carries a scroll of *cure light wounds* and a lit torch to read it by. The magic-user knows *sleep*,
    and carries an unidentified wand of cold and an unidentified staff of power, staff of striking, and staff of
    wizardry.
    """
    wren = character_at("Wren", "magic_user", 3)
    wren.spell_book = ("sleep",)
    memorize_spells(wren, load_classes().get("magic_user"), load_spells(), [MemorizedSpell(spell_id="sleep")])
    play = Scenario(
        player, referee, [character_at("Hild", "fighter", 3), character_at("Cleric", "cleric", 3), wren], seed=13
    )
    hild, cleric, wren_id = play.members
    play.play(ENTER, EAST)

    def grant(member: str, item_id: str, **fields: Any) -> dict[str, Any]:
        return {"command_type": "grant_item", "character_id": member, "item_id": item_id, **fields}

    play.play(
        grant(cleric, "spell_scroll_1", spell_ids=["cure_light_wounds"]),
        grant(wren_id, "wand_of_cold"),
        grant(wren_id, "staff_of_power"),
        grant(wren_id, "staff_of_striking"),
        grant(wren_id, "staff_of_wizardry"),
        grant(cleric, "torch"),
        grant(cleric, "tinder_box"),
        {"command_type": "light_source", "character_id": cleric, "item_id": "torch", "until_lit": True},
    )
    return play, hild, cleric, wren_id


def test_a_scroll_is_read_in_its_reversed_form_outside_a_battle(player: TestClient, referee: TestClient) -> None:
    play, hild, cleric, _ = start(player, referee)
    # Cure light wounds has the reversed form cause light wounds, whose one usage is `harm`.
    read = {
        "command_type": "use_item",
        "character_id": cleric,
        "item_id": SCROLL_ID,
        "spell_id": "cure_light_wounds",
        "mode": "harm",
        "targets": [hild],
        "reversed": True,
    }
    outcome = play.accept(read)
    assert event_codes(outcome)[:4] == [
        ("item_identified", "items.item.identified"),
        ("item_used", "items.scroll.read"),
        ("spell_cast", "magic.cast.cast"),
        ("damage_dealt", "combat.damage.dealt"),
    ]
    [cast] = [event for event in outcome["events"] if event["event_type"] == "spell_cast"]
    assert (cast["reversed"], cast["mode"], cast["target_ids"]) == (True, "harm", [hild])
    assert not [item for item in play.view()["party"][1]["inventory"]["items"] if item.get("instance_id") == SCROLL_ID]


def test_a_battle_declaration_reads_a_scroll_in_its_reversed_form(player: TestClient, referee: TestClient) -> None:
    play, hild, cleric, wren = start(player, referee)
    play.play(OGRES, ENGAGE)
    read = {
        "character_id": cleric,
        "action": "use_item",
        "item_id": SCROLL_ID,
        "spell_id": "cure_light_wounds",
        "spell_mode": "harm",
        "reversed": True,
        "targets": ["monster-0001"],
    }
    outcome = play.accept(battle_round(hold(hild), read, hold(wren)))
    [cast] = [event for event in outcome["events"] if event["event_type"] == "spell_cast"]
    assert (cast["caster_id"], cast["reversed"], cast["target_ids"]) == (cleric, True, ["monster-0001"])
    assert any(
        event["event_type"] == "damage_dealt" and event["target_id"] == "monster-0001" for event in outcome["events"]
    )


def test_a_battle_cast_of_a_spell_with_no_reversed_form_is_refused(player: TestClient, referee: TestClient) -> None:
    play, hild, cleric, wren = start(player, referee)
    play.play(OGRES, ENGAGE)
    cast = {
        "character_id": wren,
        "action": "cast",
        "spell_id": "sleep",
        "spell_mode": "hd_budget",
        "target_group_id": "group-0001",
    }
    refused = play.refuse(
        battle_round(hold(hild), hold(cleric), cast | {"reversed": True}), "magic.cast.not_reversible"
    )
    assert refused["rejections"][0]["params"] == {"spell": "sleep", "character": wren}
    play.accept(battle_round(hold(hild), hold(cleric), cast))


def test_an_unidentified_device_that_cannot_work_is_used_for_free_of_charge(
    player: TestClient, referee: TestClient
) -> None:
    play, hild, cleric, wren = start(player, referee)
    play.play(OGRES, ENGAGE)
    use = {"character_id": wren, "action": "use_item", "item_id": WAND_ID}
    outcome = play.accept(battle_round(hold(hild), hold(cleric), use))
    [used] = [event for event in outcome["events"] if event["event_type"] == "item_used"]
    assert (used["code"], used["instance_id"], used["character_id"]) == ("items.device.unusable", WAND_ID, wren)
    assert "item_identified" not in {event["event_type"] for event in outcome["events"]}
    [wand] = [item for item in play.view()["party"][2]["inventory"]["items"] if item.get("instance_id") == WAND_ID]
    assert wand["identified"] is False

    # Aimed at a group, the same wand works, and the party learns what it is.
    play.accept(battle_round(hold(hild), hold(cleric), use | {"target_group_id": "group-0001"}))
    [wand] = [item for item in play.view()["party"][2]["inventory"]["items"] if item.get("instance_id") == WAND_ID]
    assert (wand["identified"], wand["template_id"]) == (True, "wand_of_cold")


def test_an_identified_area_wand_with_no_group_is_refused_and_previewed(
    player: TestClient, referee: TestClient
) -> None:
    play, hild, cleric, wren = start(player, referee)
    play.play(OGRES, ENGAGE)
    use = {"character_id": wren, "action": "use_item", "item_id": WAND_ID}
    play.accept(battle_round(hold(hild), hold(cleric), use | {"target_group_id": "group-0001"}))
    declarations = [hold(hild), hold(cleric), use]
    refused = play.refuse(battle_round(*declarations), "battle.declaration.item_needs_group")
    assert refused["rejections"][0]["params"] == {"character": wren, "item": WAND_ID}
    found = ok(player.post(f"/v1/sessions/{play.id}/battle-round/preview", json={"declarations": declarations}))
    assert [rejection["code"] for rejection in found["rejections"][wren]] == ["battle.declaration.item_needs_group"]


def test_a_magic_user_cannot_equip_an_unidentified_staff_and_cannot_tell_which(
    player: TestClient, referee: TestClient
) -> None:
    play, _, _, wren = start(player, referee)
    staves = [
        item["instance_id"]
        for item in play.view()["party"][2]["inventory"]["items"]
        if item["instance_type"] == "magic_item" and item["display"].startswith("a staff")
    ]
    assert len(staves) == 3
    for staff in staves:
        refused = play.refuse(
            {"command_type": "equip_item", "character_id": wren, "item_id": staff}, "items.equip.weapon_not_allowed"
        )
        assert refused["rejections"][0]["params"] == {"class": "magic_user", "item": "staff"}


def test_an_unidentified_staff_that_cannot_work_outside_a_battle_takes_the_round_and_stays_unknown(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), character_at("Wren", "magic_user", 3)])
    wren, staff_id = play.members[1], "magic-item-0001"
    play.play(ENTER, {"command_type": "grant_item", "character_id": wren, "item_id": "staff_of_healing"})
    rounds = ok(player.get(f"/v1/sessions/{play.id}"))["clock"]["rounds"]
    outcome = play.accept({"command_type": "use_item", "character_id": wren, "item_id": staff_id})
    assert event_codes(outcome) == [("item_used", "items.device.unusable")]
    assert outcome["events"][0]["item_names"] == {staff_id: "staff"}
    assert ok(player.get(f"/v1/sessions/{play.id}"))["clock"]["rounds"] == rounds + 1
    [staff] = [item for item in play.view()["party"][1]["inventory"]["items"] if item.get("instance_id") == staff_id]
    assert staff["identified"] is False


def test_an_identified_scroll_of_a_spell_with_no_reversed_form_is_refused_in_reverse(
    player: TestClient, referee: TestClient
) -> None:
    play, hild, cleric, wren = start(player, referee)
    sleep_scroll = {
        "command_type": "grant_item",
        "character_id": wren,
        "item_id": "spell_scroll_1",
        "spell_ids": ["sleep"],
    }
    scroll_id = "magic-item-0006"
    play.play(
        sleep_scroll,
        {"command_type": "identify_item", "character_id": wren, "item_id": scroll_id},
    )
    read = {
        "command_type": "use_item",
        "character_id": wren,
        "item_id": scroll_id,
        "spell_id": "sleep",
        "mode": "hd_budget",
        "targets": [hild],
    }
    refused = play.refuse(read | {"reversed": True}, "magic.cast.not_reversible")
    assert refused["rejections"][0]["params"] == {"spell": "sleep"}

    play.play(OGRES, ENGAGE)
    declaration = {
        "character_id": wren,
        "action": "use_item",
        "item_id": scroll_id,
        "spell_id": "sleep",
        "spell_mode": "hd_budget",
        "target_group_id": "group-0001",
    }
    refused = play.refuse(
        battle_round(hold(hild), hold(cleric), declaration | {"reversed": True}), "magic.cast.not_reversible"
    )
    assert refused["rejections"][0]["params"] == {"spell": "sleep", "character": wren}
    play.accept(battle_round(hold(hild), hold(cleric), declaration))
