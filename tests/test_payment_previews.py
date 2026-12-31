"""Check how the party shares a price before spending any coins or goods."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.crawl.adventure import CharacterSpec, TownRetainers, TownSpec
from osrlib.crawl.commands import PurchaseEquipment, PurchaseHealing, SeekRetainers, UseFeature
from osrlib.crawl.dungeon import FeatureSpec, FeatureUseSpec, PriceItemSpec, PriceSpec
from osrlib.crawl.session import GameSession
from osrlib.errors import ContentValidationError

from tests.support.adventures import HALL
from tests.support.characters import character_at, roll_characters
from tests.support.combat import grant
from tests.support.scenario import Scenario
from tests.support.sessions import ok, problem, start, state

__all__ = []


def _url(session_id: str) -> str:
    return f"/v1/sessions/{session_id}/payment/preview"


def test_a_preview_splits_the_price_down_to_the_last_copper_without_spending_it(
    player: TestClient, referee: TestClient
) -> None:
    party = [character_at("Hild", "fighter", 1), character_at("Bree", "cleric", 1)]
    town = TownSpec(name="Fordham", retainers=TownRetainers(search_fee_gp=15))
    play = Scenario(player, referee, party, adventure=HALL.model_copy(update={"town": town}))
    first, patient = play.members
    for member in play.members:
        play.accept({"command_type": "grant_coins", "character_id": member, "coins": {"gp": 12, "sp": 5}})
    play.accept({"command_type": "damage_member", "character_id": patient, "amount": 5})

    def preview(command: PurchaseEquipment | SeekRetainers | PurchaseHealing) -> dict[str, Any]:
        body = command.model_dump(mode="json", exclude_none=True)
        result = ok(player.post(_url(play.id), json=body))
        assert result == play.oracle.game.preview_payment(command).model_dump(mode="json")
        return result

    before = state(player, play.id)
    assert preview(PurchaseEquipment(character_id=patient, item_ids=("torch",)))["payers"] == [patient]
    assert preview(SeekRetainers())["payments_cp"] == [1250, 250]
    healing = PurchaseHealing(character_id=patient, service="cure_light_wounds")
    shares = preview(healing)
    assert state(player, play.id) == before

    paid = play.accept(healing.model_dump(mode="json"))["events"][0]
    assert paid["payers"] == shares["payers"] == [patient, first]
    assert paid["payments_cp"] == shares["payments_cp"] == [1250, 1250]
    assert paid["payments_gp"] == []
    assert paid in play.log()


def test_a_feature_preview_lists_the_goods_each_member_would_give(player: TestClient, referee: TestClient) -> None:
    price = PriceSpec(value_cp=15, items=(PriceItemSpec(item_id="torch"),))
    ferry = FeatureSpec(id="ferry", kind="custom", use=FeatureUseSpec(label="Cross", price=price))
    town = TownSpec(name="Fordham", features=(ferry,))
    play = Scenario(player, referee, roll_characters(), adventure=HALL.model_copy(update={"town": town}))
    play.accept(grant(play.members[1], "torch"))
    [feature] = play.view()["town_features"]
    preview = ok(player.post(_url(play.id), json={"command_type": "use_feature", "feature_id": feature["id"]}))
    # Each session has its own feature handles.
    [other_feature] = play.oracle.view()["town_features"]
    expected = play.oracle.game.preview_payment(UseFeature(feature_id=other_feature["id"]))
    assert preview == expected.model_dump(mode="json")
    assert preview["payers"] == play.members
    assert preview["payments_cp"] == [15, 0]
    assert preview["item_ids"] == [[], ["torch"]]


def test_a_free_search_and_a_refused_purchase_have_no_payers(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, [character_at("Hild", "fighter", 1)])
    free = ok(player.post(_url(play.id), json={"command_type": "seek_retainers"}))
    assert free == {"rejections": [], "payers": [], "payments_cp": [], "item_ids": []}
    buy = {"command_type": "purchase_equipment", "character_id": play.members[0], "item_ids": ["torch"]}
    refused = ok(player.post(_url(play.id), json=buy))
    outcome = play.refuse(buy, "items.purchase.insufficient_funds")
    assert refused == free | {"rejections": outcome["rejections"]}


def test_payment_previews_check_the_client_the_sender_and_control_of_the_buyer(
    player: TestClient, referee: TestClient, other: TestClient
) -> None:
    guide = CharacterSpec(id="guide", name="Mirel", class_id="fighter")
    play = Scenario(player, referee, roll_characters(), adventure=HALL.model_copy(update={"characters": (guide,)}))
    play.accept({"command_type": "join_party", "character_ref": guide.id})
    [companion] = play.view()["companions"]
    buy = {"command_type": "purchase_equipment", "character_id": companion["id"], "item_ids": ["torch"]}
    url = _url(play.id)
    problem(other.post(url, json=buy), 404, "not_found")
    problem(player.post(url, json=buy | {"source": "dm-screen"}), 403, "referee_required")
    assert problem(player.post(url, json=buy), 403, "referee_member")["member_id"] == companion["id"]
    preview = ok(referee.post(url, json=buy))
    assert preview["payers"] == [play.members[0]]


@pytest.mark.parametrize(
    "body", [{}, {"command_type": "purchase_equipment"}, {"command_type": "enter_dungeon", "dungeon_id": "barrow"}]
)
def test_only_complete_payment_commands_get_a_preview(client: TestClient, body: dict[str, Any]) -> None:
    problem(client.post(_url(start(client)["id"]), json=body), 422, "validation_error")


def test_a_failed_payment_preview_logs_the_copy_error_privately(
    player: TestClient, referee: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    url = _url(start(referee)["id"])
    search = {"command_type": "seek_retainers"}

    def refuse(self: GameSession, command: object) -> None:
        raise ContentValidationError("unknown hidden vault")

    with monkeypatch.context() as patch:
        patch.setattr(GameSession, "preview_payment", refuse)
        response = player.post(url, json=search)
        problem(response, 500, "session_unreadable")
        assert "vault" not in response.text and "unknown hidden vault" in caplog.text
    assert ok(player.post(url, json=search))["rejections"] == []
