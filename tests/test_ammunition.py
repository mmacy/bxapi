from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.crawl.battle import BattleCandidate, preview_battle_round
from osrlib.crawl.commands import BattleDeclaration

from .scenario import Scenario, event_codes
from .test_sessions import EAST, ENGAGE, ENTER_HALL, HALL, character_at, ok, opened_at

OGRES = {
    "command_type": "spawn_monsters",
    "template_id": "ogre",
    "count_fixed": 6,
    "distance_feet": 120,
    "stance": "hostile",
}
"""Six hostile ogres 120 feet away. They need four rounds to close, and arrows won't rout them."""
SHOT = {"action": "attack", "target_group_id": "group-0001"}


def archers(player: TestClient, referee: TestClient) -> Scenario:
    """Return a scenario of Hild and Bran one cell into the long hall, which has room for the tests' distances."""
    play = Scenario(
        player,
        referee,
        [character_at("Hild", "fighter", 3), character_at("Bran", "fighter", 3)],
        adventure=HALL,
        seed=13,
    )
    play.play(ENTER_HALL, EAST)
    return play


def meet(play: Scenario, spawn: dict[str, Any]) -> None:
    """Spawn monsters, check that they appear at the distance the spawn asks, and open the battle."""
    assert opened_at(play.accept(spawn)) == [spawn["distance_feet"]]
    play.play(ENGAGE)


def battle_round(*declarations: dict[str, Any]) -> dict[str, Any]:
    return {"command_type": "resolve_battle_round", "declarations": list(declarations)}


def units(view: dict[str, Any], member: int) -> dict[str, int]:
    """Return the units of ammunition a member carries, keyed by catalog id or an enchanted stack's instance id."""
    counts: dict[str, int] = {}
    for item in view["party"][member]["inventory"]["items"]:
        if item["instance_type"] == "magic_item":
            counts[item["instance_id"]] = item["quantity"]
        elif item["template"]["item_type"] == "ammunition":
            counts[item["template"]["id"]] = counts.get(item["template"]["id"], 0) + item["quantity"]
    return counts


def archers_in_battle(player: TestClient, referee: TestClient) -> tuple[Scenario, str, str, str]:
    """Return a scenario in a battle with ogres, and the ids of Hild, Bran, and Hild's enchanted stack.

    Hild wields a short bow and carries three arrows, a silver tipped arrow, ten arrows +1, crossbow bolts, and a
    ration. Bran wields a short bow and carries no ammunition.
    """
    play = archers(player, referee)
    hild, bran = play.members
    for member in (hild, bran):
        play.play({"command_type": "grant_item", "character_id": member, "item_id": "short_bow"})
        play.play({"command_type": "equip_item", "character_id": member, "item_id": "short_bow"})
    for item_id in ("arrows", "arrows", "arrows", "silver_tipped_arrow", "arrows_plus_1", "crossbow_bolts"):
        play.play({"command_type": "grant_item", "character_id": hild, "item_id": item_id})
    play.play({"command_type": "grant_item", "character_id": hild, "item_id": "rations_standard"})
    meet(play, OGRES)
    view = play.view()
    assert view["mode"] == "battle"
    [stack] = [item for item in view["party"][0]["inventory"]["items"] if item["instance_type"] == "magic_item"]
    return play, hild, bran, stack["instance_id"]


def test_the_player_view_lists_the_weapons_that_fire_each_stack(player: TestClient, referee: TestClient) -> None:
    play, _, _, enchanted = archers_in_battle(player, referee)
    view = play.view()
    items = {
        item["template"]["id"]: item["template"]
        for item in view["party"][0]["inventory"]["items"]
        if item["instance_type"] == "item"
    }
    assert items["arrows"]["fired_by"] == ["short_bow", "long_bow"]
    assert items["silver_tipped_arrow"]["fired_by"] == ["short_bow", "long_bow"]
    assert items["crossbow_bolts"]["fired_by"] == ["crossbow"]
    # An enchanted stack that nobody has identified still shows what fires it, and shows no more than that.
    [stack] = [item for item in view["party"][0]["inventory"]["items"] if item.get("instance_id") == enchanted]
    assert (stack["identified"], stack["fired_by"], stack["base_item_id"]) == (
        False,
        ["short_bow", "long_bow"],
        "arrows",
    )
    assert stack["display"] == "an arrow with a faint aura"
    assert "arrows_plus_1" not in str(view)


def test_each_shot_uses_up_one_unit(player: TestClient, referee: TestClient) -> None:
    play, hild, bran, enchanted = archers_in_battle(player, referee)
    assert units(play.view(), 0) == {
        "arrows": 3,
        "silver_tipped_arrow": 1,
        enchanted: 10,
        "crossbow_bolts": 1,
    }
    hold = {"character_id": bran, "action": "hold"}
    shot = play.accept(battle_round({"character_id": hild} | SHOT, hold))
    [blow] = [
        event for event in shot["events"] if event["event_type"] == "attack_rolled" and event["attacker_id"] == hild
    ]
    assert (blow["attacker_id"], blow["attack_name"], blow["missile"]) == (hild, "Short bow", True)
    assert units(play.view(), 0)["arrows"] == 2
    play.accept(battle_round({"character_id": hild} | SHOT, hold))
    play.accept(battle_round({"character_id": hild} | SHOT, hold))
    after = units(play.view(), 0)
    assert "arrows" not in after
    assert after == {"silver_tipped_arrow": 1, enchanted: 10, "crossbow_bolts": 1}

    # With the plain arrows gone, a shot that names no ammunition is refused, and the other stacks stay unused.
    refused = play.refuse(battle_round({"character_id": hild} | SHOT, hold), "battle.declaration.no_ammunition")
    assert refused["rejections"][0]["params"]["character"] == hild
    assert units(play.view(), 0) == after


def test_a_member_with_a_bow_and_no_arrows_is_refused(player: TestClient, referee: TestClient) -> None:
    play, hild, bran, _ = archers_in_battle(player, referee)
    declarations = [{"character_id": hild, "action": "hold"}, {"character_id": bran} | SHOT]
    refused = play.refuse(battle_round(*declarations), "battle.declaration.no_ammunition")
    assert refused["rejections"][0]["params"]["character"] == bran

    # The preview judges the round and each target as the round does.
    candidate = {
        "declaration": {"character_id": bran, "action": "attack"},
        "target_field": "target_group_id",
        "target_ids": ["group-0001"],
    }
    body = {"declarations": declarations, "candidates": [candidate]}
    found = ok(player.post(f"/v1/sessions/{play.id}/battle-round/preview", json=body))
    expected = preview_battle_round(
        play.oracle.game,
        [BattleDeclaration.model_validate(entry) for entry in declarations],
        [BattleCandidate.model_validate(candidate)],
    )
    assert found == expected.model_dump(mode="json")
    assert [rejection["code"] for rejection in found["rejections"][bran]] == ["battle.declaration.no_ammunition"]
    [judged] = found["candidates"]
    assert [rejection["code"] for rejection in judged["rejections"]["group-0001"]] == [
        "battle.declaration.no_ammunition"
    ]
    assert found["rejections"][hild] == []


@pytest.mark.parametrize(
    ("ammunition_id", "code"),
    [
        ("rations_standard", "battle.declaration.not_ammunition"),
        ("crossbow_bolts", "combat.attack.wrong_ammunition"),
        ("sling_stones", "battle.declaration.ammunition_not_carried"),
        ("magic-item-0099", "battle.declaration.ammunition_not_carried"),
    ],
)
def test_ammunition_the_bow_cannot_fire_is_refused_and_previewed(
    player: TestClient, referee: TestClient, ammunition_id: str, code: str
) -> None:
    play, hild, bran, _ = archers_in_battle(player, referee)
    declarations = [
        {"character_id": bran, "action": "hold"},
        {"character_id": hild} | SHOT | {"ammunition_id": ammunition_id},
    ]
    play.refuse(battle_round(*declarations), code)
    body = {"declarations": declarations}
    found = ok(player.post(f"/v1/sessions/{play.id}/battle-round/preview", json=body))
    assert [rejection["code"] for rejection in found["rejections"][hild]] == [code]
    assert found["rejections"][bran] == []


def test_a_shot_names_the_plain_ammunition_it_fires(player: TestClient, referee: TestClient) -> None:
    play, hild, bran, enchanted = archers_in_battle(player, referee)
    hold = {"character_id": bran, "action": "hold"}
    silver = {"character_id": hild} | SHOT | {"ammunition_id": "silver_tipped_arrow"}
    body = {"declarations": [hold, silver]}
    found = ok(player.post(f"/v1/sessions/{play.id}/battle-round/preview", json=body))
    assert found["rejections"][hild] == []
    play.accept(battle_round(silver, hold))
    # The silver tipped arrow was the only one of its stack, so the stack is gone, and the plain arrows are whole.
    assert units(play.view(), 0) == {"arrows": 3, enchanted: 10, "crossbow_bolts": 1}
    play.refuse(battle_round(silver, hold), "battle.declaration.ammunition_not_carried")


def test_a_shot_names_an_enchanted_stack(player: TestClient, referee: TestClient) -> None:
    play, hild, bran, enchanted = archers_in_battle(player, referee)
    hold = {"character_id": bran, "action": "hold"}
    shot = {"character_id": hild} | SHOT | {"ammunition_id": enchanted}
    fired = play.accept(battle_round(shot, hold))
    codes = event_codes(fired)
    assert ("attack_rolled", "combat.attack.hit") in codes or ("attack_rolled", "combat.attack.miss") in codes
    assert units(play.view(), 0) == {"arrows": 3, "silver_tipped_arrow": 1, enchanted: 9, "crossbow_bolts": 1}

    # The first attack roll with an enchanted stack identifies it, so its entry names the stack and says it fires.
    [identified] = [event for event in fired["events"] if event["event_type"] == "item_identified"]
    assert (identified["instance_id"], identified["template_id"]) == (enchanted, "arrows_plus_1")
    [stack] = [item for item in play.view()["party"][0]["inventory"]["items"] if item.get("instance_id") == enchanted]
    assert (stack["identified"], stack["template_id"], stack["fired_by"]) == (
        True,
        "arrows_plus_1",
        ["short_bow", "long_bow"],
    )


def test_a_shot_at_a_group_that_is_gone_by_the_time_it_flies_uses_no_ammunition(
    player: TestClient, referee: TestClient
) -> None:
    play = archers(player, referee)
    hild, bran = play.members
    for member in (hild, bran):
        for command in (
            {"command_type": "grant_item", "character_id": member, "item_id": "short_bow"},
            {"command_type": "equip_item", "character_id": member, "item_id": "short_bow"},
            {"command_type": "grant_item", "character_id": member, "item_id": "arrows"},
        ):
            play.play(command)
    goblin = OGRES | {"template_id": "goblin", "count_fixed": 1, "distance_feet": 60}
    meet(play, goblin)

    # Hild's arrow kills the only goblin, so Bran's shot, which flies after it, has no target and fizzles.
    outcome = play.accept(battle_round({"character_id": hild} | SHOT, {"character_id": bran} | SHOT))
    codes = event_codes(outcome)
    assert ("death", "combat.death.died") in codes
    [fizzled] = [event for event in outcome["events"] if event["event_type"] == "declaration_fizzled"]
    assert (fizzled["code"], fizzled["reason"]) == ("battle.missile.fizzled", "battle.declaration.no_target")
    view = play.view()
    assert (units(view, 0), units(view, 1)) == ({}, {"arrows": 1})


def test_an_attack_that_names_no_weapon_passes_over_a_bow_with_no_arrows(
    player: TestClient, referee: TestClient
) -> None:
    play = archers(player, referee)
    hild, bran = play.members
    for item_id in ("short_bow", "dagger"):
        play.play({"command_type": "grant_item", "character_id": hild, "item_id": item_id})
        play.play({"command_type": "equip_item", "character_id": hild, "item_id": item_id})
    play.play({"command_type": "grant_item", "character_id": bran, "item_id": "short_bow"})
    play.play({"command_type": "equip_item", "character_id": bran, "item_id": "short_bow"})
    meet(play, OGRES | {"template_id": "goblin", "count_fixed": 1, "distance_feet": 20})

    # Bran has only the bow, so the shot is refused. Hild has a dagger as well, so the attack uses it.
    play.refuse(
        battle_round({"character_id": hild, "action": "hold"}, {"character_id": bran} | SHOT),
        "battle.declaration.no_ammunition",
    )
    outcome = play.accept(battle_round({"character_id": hild} | SHOT, {"character_id": bran, "action": "hold"}))
    [blow] = [
        event for event in outcome["events"] if event["event_type"] == "attack_rolled" and event["attacker_id"] == hild
    ]
    assert blow["attack_name"] == "Dagger"


def test_a_silver_tipped_arrow_harms_a_werewolf_and_a_plain_arrow_does_not(
    player: TestClient, referee: TestClient
) -> None:
    results: dict[str, tuple[int, int]] = {}
    for ammunition in ("arrows", "silver_tipped_arrow"):
        play = archers(player, referee)
        hild, bran = play.members
        for command in (
            {"command_type": "grant_item", "character_id": hild, "item_id": "short_bow"},
            {"command_type": "equip_item", "character_id": hild, "item_id": "short_bow"},
            *[{"command_type": "grant_item", "character_id": hild, "item_id": ammunition}] * 8,
        ):
            play.play(command)
        meet(play, OGRES | {"template_id": "werewolf", "count_fixed": 1, "distance_feet": 150})
        hits = damage = 0
        for _ in range(6):
            shot = {"character_id": hild} | SHOT | {"ammunition_id": ammunition}
            outcome = play.accept(battle_round(shot, {"character_id": bran, "action": "hold"}))
            hits += sum(
                event["event_type"] == "attack_rolled"
                and event["attacker_id"] == hild
                and event["code"] == "combat.attack.hit"
                for event in outcome["events"]
            )
            damage += sum(
                event["event_type"] == "damage_dealt" and event["attacker_id"] == hild for event in outcome["events"]
            )
        results[ammunition] = (hits, damage)
    plain_hits, plain_damage = results["arrows"]
    silver_hits, silver_damage = results["silver_tipped_arrow"]
    assert plain_hits > 0 and plain_damage == 0
    assert silver_hits > 0 and silver_damage == silver_hits
