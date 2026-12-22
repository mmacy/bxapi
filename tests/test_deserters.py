"""A player can finish a fight in which a retainer deserts, and osrlib lets the deserter do nothing but flee."""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.ruleset import Ruleset

from tests.support.adventures import ENTER_HALL, HALL
from tests.support.characters import character_at
from tests.support.combat import battle_round, goblins
from tests.support.scenario import Scenario
from tests.support.sessions import ENGAGE

HOLD = {"action": "hold"}


def _with_a_retainer(player: TestClient, referee: TestClient, **rules: Any) -> tuple[Scenario, str, str]:
    """Return a session in the hall of a fighter and their retainer, who has a torch, and the ids of the two."""
    party = [character_at("Hild", "fighter", 3), character_at("Odo", "fighter", 1)]
    play = Scenario(player, referee, party, adventure=HALL, ruleset=Ruleset(**rules))
    hild, odo = play.members
    play.play(
        {"command_type": "set_retainer", "member_id": odo, "employer_id": hild},
        {"command_type": "grant_item", "character_id": odo, "item_id": "torch"},
        ENTER_HALL,
        {"command_type": "turn_party", "facing": "east"},
    )
    return play, hild, odo


def _desert(play: Scenario, member: str) -> None:
    """Have the retainer fail a loyalty check, which takes their orders from the employer's player."""
    play.play(
        {"command_type": "set_retainer", "member_id": member, "loyalty": 2},
        {"command_type": "check_loyalty", "member_id": member},
    )


def _is_deserting(play: Scenario) -> bool:
    member = play.view()["party"][-1]
    assert member["controller_id"] is None
    return member["retainer"]["deserting"]


def test_a_player_declares_a_deserters_retreat_in_a_battle(player: TestClient, referee: TestClient) -> None:
    play, hild, odo = _with_a_retainer(player, referee)
    if play.accept(goblins(5, stance="hostile"))["mode"] == "encounter":
        play.accept(ENGAGE)
    _desert(play, odo)
    assert _is_deserting(play)
    assert odo in play.view()["encounter"]["declarers"]
    attack = {"character_id": odo, "action": "attack", "target_group_id": "group-0001"}
    play.refuse(battle_round({"character_id": hild} | HOLD, attack), "battle.declaration.member_deserting")
    retreat = {"character_id": odo, "action": "move", "move": "retreat"}
    play.accept(battle_round({"character_id": hild} | HOLD, retreat))


def test_a_player_ends_a_deserters_turn_on_a_grid(player: TestClient, referee: TestClient) -> None:
    play, hild, odo = _with_a_retainer(player, referee, combat_mode="tactical")
    if play.accept(goblins(40, stance="hostile"))["mode"] == "encounter":
        play.accept(ENGAGE)
    _desert(play, odo)
    assert _is_deserting(play)
    play.accept({"command_type": "declare_tactical_round"})
    hide = {"command_type": "take_tactical_action", "action": {"character_id": odo, "action": "ready_item"}}
    play.refuse(hide, "battle.declaration.member_deserting")
    play.accept({"command_type": "end_tactical_turn"})


def test_osrlib_refuses_a_players_order_to_a_deserter_before_the_battle(
    player: TestClient, referee: TestClient
) -> None:
    play, hild, odo = _with_a_retainer(player, referee)
    outcome = play.accept(goblins(60, stance="uncertain"))
    assert outcome["mode"] == "encounter"
    _desert(play, odo)
    give = {"command_type": "give_items", "character_id": odo, "recipient_id": hild, "item_ids": ["torch"]}
    play.refuse(give, "session.command.member_deserting")
    play.refuse(
        {"command_type": "drop_items", "character_id": odo, "item_ids": ["torch"]}, "session.command.member_deserting"
    )


def test_a_player_cannot_order_a_deserter_who_lingers_after_the_fight(player: TestClient, referee: TestClient) -> None:
    play, hild, odo = _with_a_retainer(player, referee)
    # A deserter leaves as soon as no encounter is open, unless they can't walk away.
    play.accept({"command_type": "set_member_condition", "character_id": odo, "condition": "asleep"})
    _desert(play, odo)
    assert _is_deserting(play)
    give = {"command_type": "give_items", "character_id": odo, "recipient_id": hild, "item_ids": ["torch"]}
    play.forbid(give, odo)
