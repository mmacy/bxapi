"""A companion joins from the adventure, takes orders from the referee or a player, and keeps their sheet hidden."""

import pytest
from fastapi.testclient import TestClient
from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl import battle, tactical
from osrlib.crawl.adventure import CharacterSpec
from osrlib.crawl.battle import BattleCandidate
from osrlib.crawl.commands import BattleDeclaration

from tests.support.adventures import ENTER_HALL, HALL
from tests.support.characters import character_at
from tests.support.combat import battle_round, goblins
from tests.support.scenario import Scenario
from tests.support.sessions import ENGAGE, ok, problem

GUIDED_HALL = HALL.model_copy(
    update={
        "characters": (
            CharacterSpec(
                id="the-spy", name="Mirel", class_id="magic_user", appears_as="fighter", item_ids=("dagger", "torch")
            ),
        )
    }
)
"""The long hall with a magic-user who can join the party and who looks like a fighter."""

JOIN = {"command_type": "join_party", "character_ref": "the-spy"}
HOLD = {"action": "hold"}
GRID = Ruleset(combat_mode="tactical")
REFEREE_CONTROLS = "party.control.referee_controls"
AS_REFEREE = {"visibility": "referee"}


def _joined(player: TestClient, referee: TestClient, ruleset: Ruleset | None = None) -> tuple[Scenario, str]:
    """Return a session of a fighter and a cleric whom the companion Mirel has joined, and Mirel's member id."""
    party = [character_at("Hild", "fighter", 3), character_at("Bree", "cleric", 3)]
    play = Scenario(player, referee, party, adventure=GUIDED_HALL, ruleset=ruleset)
    play.accept(JOIN)
    return play, play.oracle.game.joined_characters["the-spy"]


def _fight(play: Scenario) -> None:
    """Take the party into the hall and into a fight with two goblins 20 feet away."""
    play.play(ENTER_HALL, {"command_type": "turn_party", "facing": "east"})
    if play.accept(goblins(20, stance="hostile"))["mode"] == "encounter":
        play.accept(ENGAGE)


def _url(play: Scenario, path: str) -> str:
    return f"/v1/sessions/{play.id}/{path}"


# Who gives the orders


def test_only_the_referee_orders_a_companion_the_referee_controls(player: TestClient, referee: TestClient) -> None:
    play, mirel = _joined(player, referee)
    hild, _ = play.members
    view = play.view()
    assert [entry["id"] for entry in view["companions"]] == [mirel]
    assert view["marching_order"] == [*play.members, mirel]
    drop = {"command_type": "drop_items", "character_id": mirel, "item_ids": ["torch"]}
    give = {"command_type": "give_items", "character_id": mirel, "recipient_id": hild, "item_ids": ["torch"]}
    play.accept(ENTER_HALL)
    play.forbid(drop, mirel)
    play.forbid(give, mirel)
    # A command that names the companion without an order to them goes through, and so does one for the whole party.
    play.accept({"command_type": "grant_item", "character_id": hild, "item_id": "torch"})
    play.accept(give | {"character_id": hild, "recipient_id": mirel})
    play.accept({"command_type": "move_party", "direction": "east"})
    play.accept(drop, by_referee=True)


def test_a_refused_order_comes_after_the_revision_check(player: TestClient, referee: TestClient) -> None:
    play, mirel = _joined(player, referee)
    drop = {"command_type": "drop_items", "character_id": mirel, "item_ids": ["torch"]}
    stale = player.post(_url(play, "commands"), json=drop, params={"expected_revision": 99})
    problem(stale, 409, "revision_conflict")
    # A player can't learn from the answer whether the companion could carry the order out.
    no_item = player.post(_url(play, "commands"), json=drop | {"item_ids": ["crown"]})
    problem(no_item, 403, "referee_member")


def test_players_order_a_companion_and_pass_them_on_when_the_ruleset_says_so(
    player: TestClient, referee: TestClient
) -> None:
    play, mirel = _joined(player, referee, Ruleset(companion_control="player"))
    hild, bree = play.members
    view = play.view()
    assert view["companions"] == []
    member = view["party"][-1]
    assert (member["id"], member["kind"], member["controller_id"]) == (mirel, "companion", hild)
    play.accept({"command_type": "take_control", "member_id": mirel, "character_id": bree})
    assert play.view()["party"][-1]["controller_id"] == bree
    _fight(play)
    play.accept(battle_round(*({"character_id": member} | HOLD for member in (hild, bree, mirel))))


def test_the_players_order_everyone_at_a_table_with_no_referee(player: TestClient, referee: TestClient) -> None:
    play, mirel = _joined(player, referee, Ruleset(referee="absent"))
    hild, bree = play.members
    view = play.view()
    assert view["companions"] == []
    member = view["party"][-1]
    assert (member["id"], member["kind"], member["ordered_by"]) == (mirel, "companion", hild)
    # The players see the whole sheet, so the class the author wrote for show has no effect.
    assert member["class_id"] == "magic_user"
    _fight(play)
    play.accept(battle_round(*({"character_id": member} | HOLD for member in (hild, bree, mirel))))
    # A referee command is still a referee's, because the adventure's own triggers send them.
    grant = {"command_type": "grant_item", "character_id": hild, "item_id": "torch"}
    body = problem(player.post(_url(play, "commands"), json=grant), 403, "referee_command")
    assert body["command_type"] == "grant_item"


def test_a_round_with_a_companion_the_referee_controls_is_the_referees(player: TestClient, referee: TestClient) -> None:
    play, mirel = _joined(player, referee)
    _fight(play)
    assert mirel in play.view()["encounter"]["declarers"]
    everyone = battle_round(*({"character_id": member} | HOLD for member in (*play.members, mirel)))
    play.forbid(everyone, mirel)
    play.refuse(
        battle_round(*({"character_id": member} | HOLD for member in play.members)),
        "battle.declaration.roster_mismatch",
    )
    play.accept(everyone, by_referee=True)


def test_a_player_ends_each_turn_by_name_on_a_grid(player: TestClient, referee: TestClient) -> None:
    play, mirel = _joined(player, referee, GRID)
    _fight(play)
    play.accept({"command_type": "declare_tactical_round"})
    end = {"command_type": "end_tactical_turn"}
    assert mirel in play.view()["encounter"]["tactical"]["acting"]
    play.forbid(end, mirel)
    play.forbid(end | {"character_id": mirel}, mirel)
    for member in play.members:
        play.accept(end | {"character_id": member})
    play.accept(end | {"character_id": mirel}, by_referee=True)


# What the players see


def test_a_player_never_sees_the_sheet_or_the_true_class_of_the_companion(
    player: TestClient, referee: TestClient
) -> None:
    play, mirel = _joined(player, referee)
    [shown] = play.view()["companions"]
    assert (shown["class_id"], shown["name"]) == ("fighter", "Mirel")
    [spell] = {entry.spell_id for entry in play.oracle.game.party.members[-1].memorized_spells}
    commands = ok(player.get(_url(play, "commands")))
    seen = str([play.view(), play.log(), commands, ok(player.get(f"/v1/sessions/{play.id}"))])
    assert "magic_user" not in seen and "the-spy" not in seen and spell not in seen
    # The class and the spells the view withholds get the 404 that a class nobody has gets, for either role.
    for caller in (player, referee):
        for class_id in ("magic_user", "thief"):
            found = problem(caller.get(_url(play, f"rules/classes/{class_id}")), 404, "not_found")
            assert (found["resource"], found["id"]) == ("class", class_id)
        problem(caller.get(_url(play, f"rules/spells/{spell}")), 404, "not_found")
    assert ok(player.get(_url(play, "rules/classes/cleric")))["id"] == "cleric"

    # Once a player controls the companion, their sheet is the players', and so are the class and the spells.
    play.accept({"command_type": "grant_control", "member_id": mirel, "character_id": play.members[0]})
    assert play.view()["party"][-1]["class_id"] == "magic_user"
    assert ok(player.get(_url(play, "rules/classes/magic_user")))["id"] == "magic_user"
    assert ok(player.get(_url(play, f"rules/spells/{spell}")))["id"] == spell


def test_the_declaration_error_names_nobodys_sheet(player: TestClient, referee: TestClient) -> None:
    play, mirel = _joined(player, referee)
    _fight(play)
    twice = {"declarations": [{"character_id": mirel} | HOLD] * 2}
    found = problem(player.post(_url(play, "battle-round/preview"), json=twice), 422, "declaration_invalid")
    assert mirel in found["detail"] and "magic" not in found["detail"]


def test_a_battle_round_preview_judges_the_companion_only_for_the_referee(
    player: TestClient, referee: TestClient
) -> None:
    play, mirel = _joined(player, referee)
    _fight(play)
    spell = play.oracle.game.party.members[-1].memorized_spells[0].spell_id
    declarations = [{"character_id": play.members[0]} | HOLD, {"character_id": mirel} | HOLD]
    attack = {"character_id": mirel, "action": "attack", "weapon_id": "dagger"}
    candidate = {"declaration": attack, "target_field": "target_group_id", "target_ids": ["group-0001"]}
    body = {"declarations": declarations, "candidates": [candidate]}
    url = _url(play, "battle-round/preview")
    for caller, visibility in ((player, None), (referee, None), (player, "player"), (referee, "referee")):
        params = {} if visibility is None else {"visibility": visibility}
        found = ok(caller.post(url, json=body, params=params))
        expected = battle.preview_battle_round(
            play.oracle.game,
            [BattleDeclaration.model_validate(entry) for entry in declarations],
            [BattleCandidate.model_validate(candidate)],
            visibility=Visibility(visibility or "player"),
        )
        assert found == expected.model_dump(mode="json")
        codes = [rejection["code"] for rejection in found["rejections"][mirel]]
        assert codes == ([] if visibility == "referee" else [REFEREE_CONTROLS])
    # A player's answer is the same whatever the companion could do.
    guesses = [
        ok(player.post(url, json={"declarations": [{"character_id": mirel, "action": "cast", "spell_id": guess}]}))
        for guess in (spell, "fire_ball")
    ]
    assert guesses[0] == guesses[1]
    problem(player.post(url, json=body, params=AS_REFEREE), 403, "referee_required")


def test_tactical_previews_judge_the_companion_only_for_the_referee(player: TestClient, referee: TestClient) -> None:
    play, mirel = _joined(player, referee, GRID)
    _fight(play)
    game = play.oracle.game

    declaring = _url(play, "tactical-round/preview")
    for caller, visibility, members in (
        (player, None, play.members),
        (referee, None, play.members),
        (referee, "referee", [*play.members, mirel]),
    ):
        found = ok(caller.get(declaring, params={} if visibility is None else {"visibility": visibility}))
        expected = tactical.preview_tactical_declaration(game, visibility=Visibility(visibility or "player"))
        assert found == expected.model_dump(mode="json")
        assert [option["character_id"] for option in found["members"]] == members
    problem(player.get(declaring, params=AS_REFEREE), 403, "referee_required")

    play.accept({"command_type": "declare_tactical_round"})
    turn = _url(play, f"tactical-turns/{mirel}/preview")
    refused = ok(player.get(turn))
    assert refused["rejection"]["code"] == REFEREE_CONTROLS and not refused["moves"] and not refused["magic"]
    full = ok(referee.get(turn, params=AS_REFEREE))
    assert full == tactical.preview_tactical_turn(game, mirel, visibility=Visibility.REFEREE).model_dump(mode="json")
    assert full["rejection"] is None and full["moves"]
    problem(player.get(turn, params=AS_REFEREE), 403, "referee_required")
    problem(player.get(_url(play, "tactical-turns/character-0099/preview")), 404, "not_found")

    area = _url(play, "tactical-area/preview")
    action = {"character_id": mirel, "action": "hold"}
    assert [entry["code"] for entry in ok(player.post(area, json=action))["rejections"]] == [REFEREE_CONTROLS]
    assert ok(referee.post(area, json=action, params=AS_REFEREE))["rejections"] == []
    problem(player.post(area, json=action, params=AS_REFEREE), 403, "referee_required")


@pytest.mark.parametrize("visibility", ["players", "", "Referee"])
def test_an_unknown_visibility_is_a_validation_error(player: TestClient, referee: TestClient, visibility: str) -> None:
    play, mirel = _joined(player, referee)
    url = _url(play, f"tactical-turns/{mirel}/preview")
    problem(player.get(url, params={"visibility": visibility}), 422, "validation_error")
