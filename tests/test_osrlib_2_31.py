"""Readying a carried weapon or shield in a fight, which osrlib 2.31.0 adds, through HTTP.

osrlib 2.31.0 lets a party member ready a weapon or a shield from their pack once monsters are met, where
`equip_item` isn't legal. In an encounter it's the `ready_item` command, in a battle a `ready_item` declaration, and on
a grid a `ready_item` tactical action. Each takes the member's action for the round, puts away what the item conflicts
with, and ends with an `item_readied` event. The player view's `encounter.ready_items` and the tactical turn preview's
`magic` options list what each member can ready, with the rejections and the items each readying puts away. The server
adds no logic for any of this, so each test plays a party beside an osrlib session that plays the same commands, and
compares each preview with what osrlib returns for that session.
"""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.battle import BattleCandidate, preview_battle_round
from osrlib.crawl.commands import BattleDeclaration

from .scenario import Scenario, event_codes
from .test_ammunition import battle_round
from .test_sessions import ENGAGE, ENTER, character_at, ok, opened_at
from .test_tactical_combat import DECLARE, armed_party, session_url, start_fight, tactical_view, turn_preview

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


def test_a_player_readies_a_weapon_in_an_encounter(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee)
    hild, bree = play.members

    # Exploring, a readying is out of mode, and equipping is how a member changes weapons.
    play.refuse(ready(hild, "two_handed_sword"), "session.command.wrong_mode")
    assert play.view()["encounter"] is None

    outcome = play.accept(goblins(40))
    assert outcome["mode"] == "encounter" and opened_at(outcome) == [40]
    listed = ok(player.get(session_url(play, "/commands")))["commands"]
    assert {"command_type": "ready_item", "kind": "play"} in listed
    assert {"command_type": "equip_item", "kind": "play"} not in listed
    detail = ok(player.get("/v1/rules/commands/ready_item"))
    assert (detail["kind"], detail["allowed_modes"]) == ("play", ["encounter"])
    assert {"character_id", "item_id"} <= set(detail["json_schema"]["required"])

    # Once monsters are met, equipping is out of mode, and the refusal changes nothing.
    play.refuse(equip(hild, "two_handed_sword"), "session.command.wrong_mode")

    # The session refuses an item that isn't a weapon or a shield, one that can't be equipped at all, one the member
    # doesn't carry, and a weapon the member's class may not use.
    for item_id, code in (
        ("leather", "items.ready.not_weapon_or_shield"),
        ("rations_standard", "items.equip.not_equippable"),
        ("two_handed_sword", "exploration.item.not_carried"),
        ("sword", "items.equip.weapon_not_allowed"),
    ):
        refused = play.refuse(ready(bree, item_id), code)
        assert refused["rejections"][0]["params"]["item"] == item_id

    # The player sends the command with a player key, and the round passes with the fighter holding the great sword.
    outcome = play.accept(ready(hild, "two_handed_sword"))
    [event] = readied(outcome)
    assert event_codes(outcome)[0] == ("item_readied", "items.item.readied")
    assert (event["character_id"], event["item_id"], event["put_away_ids"]) == (hild, "two_handed_sword", ["shield"])
    assert outcome["messages"][0] == f"{hild} readies the two-handed sword and puts away the shield."
    assert gear(play.view(), 0) == (["sword", "two_handed_sword"], None)


def test_the_player_view_lists_what_each_member_can_ready(player: TestClient, referee: TestClient) -> None:
    play = a_party(player, referee)
    hild, bree = play.members
    play.accept(goblins(40))

    # Every weapon and shield in each member's pack, and nothing else, with the session's answer and what it puts
    # away. Leather armour and a potion aren't listed.
    options = play.view()["encounter"]["ready_items"]
    assert options == {
        hild: [{"item_id": "two_handed_sword", "rejections": [], "puts_away": ["shield"]}],
        bree: [
            {"item_id": "mace", "rejections": [], "puts_away": []},
            {
                "item_id": "sword",
                "rejections": [
                    {"code": "items.equip.weapon_not_allowed", "params": {"class": "cleric", "item": "sword"}}
                ],
                "puts_away": [],
            },
        ],
    }

    # Each option's answer is the command's: a refusal has the option's rejections, and a readying puts away what the
    # option names. The commands go in marching order, and each takes a round the goblins spend waiting.
    for member, member_options in options.items():
        for option in member_options:
            command = ready(member, option["item_id"])
            if option["rejections"]:
                refused = play.refuse(command, *[rejection["code"] for rejection in option["rejections"]])
                assert refused["rejections"] == option["rejections"]
            else:
                [event] = readied(play.accept(command))
                assert event["put_away_ids"] == option["puts_away"]

    # The readied items are out of the packs, so the view lists only the shield Hild put away and Bree's sword.
    assert play.view()["encounter"]["ready_items"] == {
        hild: [{"item_id": "shield", "rejections": [], "puts_away": ["two_handed_sword"]}],
        bree: [options[bree][1]],
    }


def test_a_battle_round_preview_judges_a_readying(player: TestClient, referee: TestClient) -> None:
    play = in_battle(player, referee)
    hild, bree = play.members

    # In a battle, each declarer has an entry, and each rejection names the member.
    view = play.view()
    assert view["encounter"]["declarers"] == [hild, bree]
    assert view["encounter"]["ready_items"][hild] == [
        {"item_id": "two_handed_sword", "rejections": [], "puts_away": ["shield"]}
    ]
    [_, sword] = view["encounter"]["ready_items"][bree]
    assert sword["rejections"] == [
        {
            "code": "items.equip.weapon_not_allowed",
            "params": {"class": "cleric", "item": "sword", "character": bree},
        }
    ]

    # The preview judges a planned readying and a candidate of one, whose target the readying's checks ignore.
    great_sword = {"character_id": hild, "action": "ready_item", "item_id": "two_handed_sword"}
    declarations = [great_sword, {"character_id": bree, "action": "ready_item", "item_id": "leather"}]
    candidates = [
        {
            "declaration": {"character_id": bree, "action": "ready_item", "item_id": "sword"},
            "target_field": "targets",
            "target_ids": [hild],
        }
    ]
    body = {"declarations": declarations, "candidates": candidates}
    found = ok(player.post(session_url(play, "/battle-round/preview"), json=body))
    expected = preview_battle_round(
        play.oracle.game,
        [BattleDeclaration.model_validate(entry) for entry in declarations],
        [BattleCandidate.model_validate(entry) for entry in candidates],
    )
    assert found == expected.model_dump(mode="json")
    assert found["rejections"][hild] == []
    assert found["rejections"][bree] == [
        {"code": "items.ready.not_weapon_or_shield", "params": {"item": "leather", "character": bree}}
    ]
    [judged] = found["candidates"]
    assert judged["rejections"] == {hild: sword["rejections"]}

    # The round refuses what the preview refused. A readying with a move is refused too.
    play.refuse(battle_round(*declarations), "items.ready.not_weapon_or_shield")
    moving = great_sword | {"move": "close", "target_group_id": "group-0001"}
    hold = {"character_id": bree, "action": "hold"}
    play.refuse(battle_round(moving, hold), "battle.declaration.move_not_combinable")

    # The fighter readies the great sword in the party's magic phase, after the goblins' blows.
    outcome = play.accept(battle_round(great_sword, hold))
    [event] = readied(outcome)
    assert (event["item_id"], event["put_away_ids"]) == ("two_handed_sword", ["shield"])
    assert gear(play.view(), 0) == (["sword", "two_handed_sword"], None)


def test_a_readying_fizzles_when_a_blow_reveals_the_curse_of_the_shield_it_puts_away(
    player: TestClient, referee: TestClient
) -> None:
    play = in_battle(player, referee, shield="cursed_shield_minus_2")
    hild, bree = play.members
    great_sword = {"character_id": hild, "action": "ready_item", "item_id": "two_handed_sword"}

    # The curse isn't revealed yet, so it doesn't stop the shield going back to the pack.
    options = play.view()["encounter"]["ready_items"][hild]
    assert options == [{"item_id": "two_handed_sword", "rejections": [], "puts_away": [SHIELD_ID]}]

    # With the test seed, the goblins act first, and their first blow on Hild reveals the shield's curse. The
    # readying, checked again in the magic phase, fizzles, and Hild keeps the sword and the shield.
    outcome = play.accept(battle_round(great_sword, {"character_id": bree, "action": "hold"}))
    types = [event["event_type"] for event in outcome["events"]]
    assert types.index("curse_revealed") < types.index("declaration_fizzled")
    assert readied(outcome) == []
    [index] = [index for index, kind in enumerate(types) if kind == "declaration_fizzled"]
    fizzled = outcome["events"][index]
    assert (fizzled["code"], fizzled["actor_id"], fizzled["item_id"], fizzled["reason"]) == (
        "battle.ready.fizzled",
        hild,
        "two_handed_sword",
        "items.curse.stuck",
    )
    assert outcome["messages"][index] == f"{hild} can't ready the two-handed sword, and keeps what they hold."
    view = play.view()
    assert gear(view, 0) == (["sword"], SHIELD_ID)

    # Now the view and the round refuse the readying, because the shield can't come off.
    assert view["encounter"]["ready_items"][hild] == [
        {
            "item_id": "two_handed_sword",
            "rejections": [{"code": "items.curse.stuck", "params": {"item": SHIELD_ID, "character": hild}}],
            "puts_away": [SHIELD_ID],
        }
    ]
    play.refuse(battle_round(great_sword, {"character_id": bree, "action": "hold"}), "items.curse.stuck")


def test_a_member_readies_a_weapon_on_the_grid(player: TestClient, referee: TestClient) -> None:
    scenario = armed_party(player, referee)
    hild, wat = scenario.members
    scenario.play(grant(hild, "two_handed_sword"), grant(wat, "shield"))
    start_fight(scenario)
    scenario.accept(DECLARE)
    field = tactical_view(scenario)
    assert hild in field["acting"] and wat in field["acting"]
    # On a grid, the view's map is empty, and the turn preview lists the readyings.
    assert scenario.view()["encounter"]["ready_items"] == {}

    def readyings(member: str) -> list[dict[str, Any]]:
        return [option for option in turn_preview(scenario, member)["magic"] if option["action"] == "ready_item"]

    [shield] = readyings(wat)
    assert (shield["item_id"], shield["accepted_untargeted"], shield["puts_away"]) == ("shield", False, [])
    assert shield["rejection"]["code"] == "items.equip.shield_forbidden"
    [great_sword] = readyings(hild)
    assert (great_sword["item_id"], great_sword["accepted_untargeted"], great_sword["rejection"]) == (
        "two_handed_sword",
        True,
        None,
    )
    assert great_sword["puts_away"] == ["shield"]

    action = {"character_id": hild, "action": "ready_item", "item_id": "two_handed_sword"}
    refused = scenario.refuse(
        {"command_type": "take_tactical_action", "action": action | {"character_id": wat, "item_id": "shield"}},
        "items.equip.shield_forbidden",
    )
    assert refused["rejections"][0]["params"] == {"class": "thief"}
    outcome = scenario.accept({"command_type": "take_tactical_action", "action": action})
    [event] = readied(outcome)
    assert event["put_away_ids"] == great_sword["puts_away"]
    assert gear(scenario.view(), 0) == (["sword", "two_handed_sword"], None)
    # The readying takes the member's turn.
    assert turn_preview(scenario, hild)["rejection"]["code"] == "tactical.turn.finished"


def test_a_two_handed_weapon_puts_away_a_magic_shield_and_a_player_reads_the_referees_event(
    player: TestClient, referee: TestClient
) -> None:
    play = a_party(player, referee, shield="shield_plus_1")
    hild, _ = play.members
    play.accept(goblins(40))
    assert play.view()["encounter"]["ready_items"][hild] == [
        {"item_id": "two_handed_sword", "rejections": [], "puts_away": [SHIELD_ID]}
    ]

    outcome = play.accept(ready(hild, "two_handed_sword"), referee_events=True)
    [event] = readied(outcome)
    assert event["put_away_ids"] == [SHIELD_ID]
    # The event names the shield as the player view does, so a player never reads that it's a shield +1.
    assert event["item_names"] == {"two_handed_sword": "two-handed sword", SHIELD_ID: "shield with a faint aura"}
    assert event["item_names"][SHIELD_ID] == play.view()["item_names"][SHIELD_ID]
    assert gear(play.view(), 0) == (["sword", "two_handed_sword"], None)

    # The event has player visibility and hides nothing, so the player's copy is the referee's.
    as_player = [event for event in play.log() if event["event_type"] == "item_readied"]
    assert as_player == [event] == [event for event in play.log(referee=True) if event["event_type"] == "item_readied"]
    page = ok(player.get(session_url(play, "/events"), params={"limit": 500}))
    assert f"{hild} readies the two-handed sword and puts away the shield with a faint aura." in page["messages"]
