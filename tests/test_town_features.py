"""Check the features and services of a town: what the view lists, what an act costs, and what the town refuses."""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.crawl.adventure import Adventure, TownServiceSpec, TownSpec
from osrlib.crawl.commands import TownServiceKind
from osrlib.crawl.dungeon import DungeonSpec, FeatureSpec, FeatureUseSpec, LevelSpec, PriceSpec
from osrlib.crawl.narrative import NarrativeBlock

from bxapi.adventures import adventure_document

from .support.characters import roll_characters
from .support.scenario import Scenario, rejection_codes
from .support.sessions import ok, problem, send

__all__ = []

REFUSAL = "The ferryman shakes his head and holds out a palm."
FERRYMAN = FeatureSpec(
    id="ferryman",
    kind="custom",
    description="A ferryman leans on his pole.",
    uses=(
        FeatureUseSpec(id="ask", label="Ask about the river"),
        FeatureUseSpec(id="cross", label="Buy a crossing", price=PriceSpec(value_cp=100)),
        FeatureUseSpec(
            id="buy_the_boat",
            label="Buy the boat",
            price=PriceSpec(value_cp=100_000_000),
            narrative=NarrativeBlock(refusal=REFUSAL),
        ),
    ),
)
TOWN = TownSpec(
    name="Fordham",
    features=(FERRYMAN,),
    offered_services=(
        TownServiceSpec(kind=TownServiceKind.OUTFITTER, name="Odd's Chandlery", description="Rope and oil."),
    ),
)
FORD = Adventure(
    name="The Ford",
    town=TOWN,
    dungeons=(
        DungeonSpec(id="cave", name="The Cave", levels=(LevelSpec(number=1, width=1, height=1, entrance=(0, 0)),)),
    ),
)


def acts(play: Scenario) -> dict[str, dict[str, Any]]:
    """Return the ferryman's acts in the player view, keyed by label."""
    [feature] = play.view()["town_features"]
    return {act["label"]: act for act in feature["uses"]}


def test_a_player_pays_for_an_act_in_town_by_its_handles(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=FORD)
    [feature] = play.view()["town_features"]
    offered = acts(play)
    assert list(offered) == ["Ask about the river", "Buy a crossing", "Buy the boat"]
    # A feature with several acts has no single label.
    assert (feature["use_label"], feature["use_rejections"]) == ("", [])
    crossing = offered["Buy a crossing"]
    assert (crossing["price"]["value_cp"], crossing["rejections"]) == (100, [])

    use = {"command_type": "use_feature", "feature_id": feature["id"]}
    assert rejection_codes(send(player, play.id, use)) == ["exploration.feature.use_required"]
    boat = send(player, play.id, use | {"use_id": offered["Buy the boat"]["id"]})
    assert boat["rejections"] == offered["Buy the boat"]["rejections"]
    [refused] = boat["rejections"]
    assert (refused["code"], refused["params"]["refusal"]) == ("exploration.feature.cannot_pay", REFUSAL)

    second = play.members[1]
    paid = send(player, play.id, use | {"use_id": crossing["id"], "character_id": second})
    assert paid["accepted"]
    assert [event["event_type"] for event in paid["events"]] == ["items_removed", "feature_used"]
    used = paid["events"][1]
    assert (used["feature_id"], used["use_id"]) == ("", "")
    assert (used["feature_handle"], used["use_handle"]) == (feature["id"], crossing["id"])
    assert (used["character_id"], used["dungeon_id"], used["level_number"]) == (second, None, None)

    handles = ok(referee.get(f"/v1/sessions/{play.id}/referee-view"))["feature_handles"]
    assert handles["town:ferryman"] == feature["id"]


def test_a_town_refuses_a_service_it_does_not_list(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=FORD)
    view = play.view()
    assert view["town_service_kinds"] == ["outfitter"]
    assert view["town_offered_services"] == [
        {"kind": "outfitter", "name": "Odd's Chandlery", "description": "Rope and oil."}
    ]
    play.refuse({"command_type": "seek_retainers"}, "town.service.not_offered")


def test_an_upload_with_an_overlong_id_is_refused(player: TestClient) -> None:
    for length, valid in ((200, True), (201, False)):
        level = LevelSpec(number=1, width=1, height=1, entrance=(0, 0))
        cave = DungeonSpec(id="c" * length, name="The Cave", levels=(level,))
        document = adventure_document(FORD.model_copy(update={"dungeons": (cave,)}))
        assert ok(player.post("/v1/adventures/validate", json=document))["valid"] is valid
        if not valid:
            problem(player.post("/v1/adventures", json=document), 422, "content_invalid")
