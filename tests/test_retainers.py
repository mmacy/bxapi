"""Players hire retainers in town, pay them after an adventure, and promote them, as osrlib rules it."""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import RetainerCandidate, TownRetainers, TownSpec

from tests.support.adventures import ENTER_HALL, HALL
from tests.support.characters import character_at
from tests.support.scenario import Scenario, event_codes
from tests.support.sessions import ok

HIRING_TOWN = HALL.model_copy(
    update={
        "town": TownSpec(
            name="Startingdale",
            retainers=TownRetainers(
                applicants_dice="1d4-4",
                search_fee_gp=5,
                candidates=(
                    RetainerCandidate(id="secret-fighter", name="Brenna", class_id="fighter"),
                    RetainerCandidate(id="secret-porter", name="Odo", class_id="normal_human", level=0),
                ),
            ),
        )
    }
)
"""The long hall below a town where a search costs 5 gp and finds a fighter and a porter."""

SEEK = {"command_type": "seek_retainers"}
SETTLE = {"command_type": "settle_retainers"}


def _offer(employer: str, applicant: dict[str, Any]) -> dict[str, Any]:
    return {
        "command_type": "offer_retainer",
        "character_id": employer,
        "applicant_id": applicant["id"],
        "wage_cp_per_day": 1000,
        "treasure_share_pct": 100,
    }


def _hire(play: Scenario, name: str) -> str:
    """Make each member in turn offer the applicant called `name` a place until one hires them, and return the id."""
    applicant = next(entry for entry in play.view()["town_applicants"] if entry["name"] == name)
    for employer in play.members:
        for event in play.accept(_offer(employer, applicant))["events"]:
            if event["event_type"] == "retainer_hired":
                return event["character_id"]
    raise AssertionError(f"{name} refused every offer")


def _in_town(player: TestClient, referee: TestClient, **rules: Any) -> Scenario:
    """Return a session of two rich fighters who have found a fighter and a porter to hire."""
    play = Scenario(
        player,
        referee,
        [character_at("Hild", "fighter", 2), character_at("Osric", "fighter", 2)],
        adventure=HIRING_TOWN,
        seed=3,
        ruleset=Ruleset(**rules),
    )
    for member in play.members:
        play.accept({"command_type": "grant_coins", "character_id": member, "coins": {"gp": 1000}})
    play.accept(SEEK)
    return play


def test_players_hire_order_pay_and_dismiss_a_retainer(player: TestClient, referee: TestClient) -> None:
    play = _in_town(player, referee)
    view = play.view()
    assert view["town_retainer_search_fee_gp"] == 5
    assert {entry["name"]: entry["class_id"] for entry in view["town_applicants"]} == {
        "Brenna": "fighter",
        "Odo": "normal_human",
    }
    assert "secret-" not in str(view), "the authored ids of the candidates are the referee's"

    brenna = _hire(play, "Brenna")
    member = play.view()["party"][-1]
    assert (member["id"], member["kind"], member["controller_id"]) == (
        brenna,
        "retainer",
        member["retainer"]["employer_id"],
    )
    assert member["retainer"]["wage_cp_per_day"] == 1000
    assert member["retainer"]["loyalty_bonus_cp"] is None, "no adventure to settle"
    play.accept({"command_type": "grant_coins", "character_id": brenna, "coins": {"gp": 1}})
    # The employer's player orders the retainer, in town and in the dungeon.
    play.accept({"command_type": "purchase_equipment", "character_id": brenna, "item_ids": ["torch"]})
    play.accept(ENTER_HALL)
    play.accept({"command_type": "drop_items", "character_id": brenna, "item_ids": ["torch"]})
    play.accept({"command_type": "grant_coins", "character_id": play.members[0], "coins": {"gp": 200}})
    play.accept({"command_type": "travel_to_town"})

    play.refuse(ENTER_HALL, "town.retainers.unsettled")
    retainer = play.view()["party"][-1]["retainer"]
    assert retainer["owed_cp"] > 0
    assert retainer["loyalty_bonus_cp"] == max(retainer["adventure_share_cp"], retainer["wage_cp_per_day"])
    bonus = {"member_id": brenna, "bonus_cp": retainer["loyalty_bonus_cp"]}
    settled = play.accept(SETTLE | {"bonuses": [bonus]})
    assert "retainer_paid" in [event_type for event_type, _ in event_codes(settled)]
    if brenna in [entry["id"] for entry in play.view()["party"]]:
        play.accept({"command_type": "dismiss_retainer", "member_id": brenna})
    assert brenna not in [entry["id"] for entry in play.view()["party"]]
    play.accept(ENTER_HALL)


def test_a_player_never_reads_the_hiring_roll_or_the_loyalty(player: TestClient, referee: TestClient) -> None:
    play = _in_town(player, referee)
    _hire(play, "Brenna")
    play.play(ENTER_HALL, {"command_type": "travel_to_town"}, SETTLE)
    assert play.log() == [event.model_dump(mode="json") for event in play.oracle.log()]
    seen = {event["event_type"] for event in play.log()}
    all_events = {event["event_type"] for event in play.log(referee=True)}
    assert {"offer_answered", "retainer_hired"} <= seen
    assert {"hiring_reaction_rolled", "loyalty_checked"} <= all_events - seen
    assert "loyalty" not in str(play.view()["party"][-1]["retainer"])


def test_a_player_promotes_the_retainer_of_a_dead_employer(player: TestClient, referee: TestClient) -> None:
    # With the peril checks on, the death of the employer can make the retainer desert.
    play = _in_town(player, referee, retainer_peril_checks=False)
    brenna = _hire(play, "Brenna")
    employer = play.view()["party"][-1]["retainer"]["employer_id"]
    promote = {"command_type": "promote_retainer", "member_id": brenna}
    play.refuse(promote, "party.promote.employer_living")
    play.play({"command_type": "damage_member", "character_id": employer, "amount": 1000}, promote)
    member = play.view()["party"][-1]
    assert (member["id"], member["kind"], member["controller_id"]) == (brenna, "player_character", brenna)


def test_a_player_chooses_the_class_of_a_normal_human_who_gains_experience(
    player: TestClient, referee: TestClient
) -> None:
    play = _in_town(player, referee)
    odo = _hire(play, "Odo")
    choose = {"command_type": "choose_class", "character_id": odo, "class_id": "thief"}
    [rejection] = play.view()["class_choice_rejections"][odo]["thief"]
    play.refuse(choose, rejection["code"])
    play.play(
        {"command_type": "award_xp", "character_id": odo, "amount": 100},
        choose,
    )
    member = play.view()["party"][-1]
    assert (member["class_id"], member["level"], member["kind"]) == ("thief", 1, "retainer")
    served = ok(player.get(f"/v1/sessions/{play.id}/rules/classes/thief"))
    assert served["id"] == "thief"


def test_a_player_cannot_order_a_retainer_the_referee_took_over(player: TestClient, referee: TestClient) -> None:
    play = _in_town(player, referee)
    brenna = _hire(play, "Brenna")
    employer = play.view()["party"][-1]["controller_id"]
    play.accept({"command_type": "grant_coins", "character_id": brenna, "coins": {"gp": 5}})
    buy = {"command_type": "purchase_equipment", "character_id": brenna, "item_ids": ["torch"]}
    play.accept({"command_type": "revoke_control", "member_id": brenna})
    assert play.view()["party"][-1]["controller_id"] is None
    play.forbid(buy, brenna)
    play.forbid({"command_type": "dismiss_retainer", "member_id": brenna}, brenna)
    play.accept(buy, by_referee=True)
    play.accept({"command_type": "grant_control", "member_id": brenna, "character_id": employer})
    play.accept(buy)
