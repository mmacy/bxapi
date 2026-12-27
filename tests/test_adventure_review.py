"""Check the review of an adventure, its length, and the credits in its info through HTTP."""

from collections import Counter
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, RefereeSection, TownSpec, measure_adventure
from osrlib.crawl.dungeon import AreaSpec, DoorSpec, DungeonSpec, Edge, EdgeKind, LevelSpec
from osrlib.crawl.gates import FlagEqualsCondition, GateSpec, TimeOfDayCondition
from osrlib.crawl.generation import generate_adventure
from osrlib.crawl.quests import ObjectiveSpec, QuestSpec, TriggerClause
from osrlib.crawl.review import ReviewSeverity, review_adventure
from osrlib.crawl.triggers import AreaEnteredPattern, FlagSetPattern, TownEnteredPattern, TriggerSpec
from osrlib.data import load_equipment, load_monsters
from osrlib.messages import format_finding

from bxapi.adventures import adventure_document, builtin_adventures, parse_adventure
from bxapi.db import Database
from bxapi.reviews import MAX_FINDINGS
from bxapi.settings import Settings

from .support.adventures import BARROW_ID, a_document

RULESETS = [
    {},
    {"referee": "present", "combat_mode": "tactical"},
    {"referee": "absent"},
    {"referee": "absent", "combat_mode": "tactical"},
]
CREDITS = {
    "author": "Written by Orla Finch",
    "based_on": "Adapted from the author's 2019 zine",
    "license_notice": "Copyright 2026 Orla Finch.\nAll rights reserved.",
    "document_version": "1.2",
    "cover": "art/cover.png",
}
SECRETS = ("portcullis", "tomb", "The heir did it", "clause")


def sealed_tomb() -> Adventure:
    """Return an adventure whose findings differ for each value of `referee` and of `combat_mode`.

    A gated door that only a referee or, in a tactical game, a monster can open hides the area that the last quest
    needs. A trigger waits for a night that never falls, which no referee can change.
    """
    gate = GateSpec(condition=FlagEqualsCondition(key="portcullis", value="raised"))
    level = LevelSpec(
        number=1,
        width=2,
        height=1,
        entrance=(0, 0),
        edges={"1,0:west": Edge(kind=EdgeKind.DOOR, door=DoorSpec(requires=gate))},
        areas=(AreaSpec(id="tomb", cells=((1, 0),), referee_notes="The heir did it."),),
    )
    enter = TriggerClause(pattern=AreaEnteredPattern(dungeon_id="crypt", level_number=1, area_id="tomb"))
    return Adventure(
        name="The Tomb",
        town=TownSpec(name="Ford"),
        dungeons=(DungeonSpec(id="crypt", levels=(level,)),),
        referee_sections=(RefereeSection(title="Background", text="The heir did it."),),
        triggers=(
            TriggerSpec(id="nightfall", when=TownEnteredPattern(), conditions=(TimeOfDayCondition(period="night"),)),
        ),
        quests=(
            QuestSpec(
                id="last-clause",
                name="Reach it",
                objectives=(ObjectiveSpec(id="enter", when=enter),),
                concludes_adventure=True,
            ),
        ),
        dawn_hour=0,
        dusk_hour=24,
    )


def expected_review(adventure: Adventure, query: dict[str, Any]) -> dict[str, Any]:
    ruleset = Ruleset(**query)
    findings = review_adventure(adventure, load_monsters(), load_equipment(), ruleset)
    severities = Counter(finding.severity for finding in findings)
    return {
        "referee": ruleset.referee,
        "combat_mode": ruleset.combat_mode,
        "summary": {severity.value: severities[severity] for severity in ReviewSeverity},
        "findings": [
            {"finding": finding.model_dump(mode="json"), "message": format_finding(finding)}
            for finding in findings[:MAX_FINDINGS]
        ],
    }


def test_the_sealed_tomb_reviews_differently_for_each_option() -> None:
    reviews = [expected_review(sealed_tomb(), query)["summary"] for query in RULESETS]
    assert reviews[0]["never_happens"] and not reviews[0]["unfinishable"] and not reviews[0]["needs_referee"]
    assert reviews[2]["unfinishable"] and reviews[2]["needs_referee"]
    assert not reviews[3]["unfinishable"]


@pytest.mark.parametrize("query", RULESETS)
def test_validate_and_upload_return_osrlibs_findings_to_a_player(player: TestClient, query: dict[str, str]) -> None:
    adventure = sealed_tomb()
    document = adventure_document(adventure)
    length = measure_adventure(adventure).model_dump(mode="json")
    checked = player.post("/v1/adventures/validate", json=document, params=query).json()
    assert checked["valid"] is True
    uploaded = player.post("/v1/adventures", json=document, params=query)
    assert uploaded.status_code == 201
    for body in (checked, uploaded.json()):
        assert body["review"] == expected_review(adventure, query)
        assert all("location" in entry["finding"] for entry in body["review"]["findings"])
        assert body["length"] == length


@pytest.mark.parametrize("query", RULESETS)
def test_only_a_referee_reads_the_findings_of_a_stored_adventure(
    player: TestClient, referee: TestClient, query: dict[str, str]
) -> None:
    adventure = sealed_tomb()
    stored = player.post("/v1/adventures", json=adventure_document(adventure)).json()["id"]
    path = f"/v1/adventures/{stored}/review"
    expected = expected_review(adventure, query)
    assert expected["findings"]
    assert referee.get(path, params=query).json() == expected
    shown = player.get(path, params=query)
    assert shown.status_code == 200
    assert shown.json() == {key: value for key, value in expected.items() if key != "findings"}
    assert not any(secret in shown.text for secret in SECRETS)


@pytest.mark.parametrize("query", RULESETS)
def test_the_built_in_adventures_can_be_reviewed(
    player: TestClient, referee: TestClient, query: dict[str, str]
) -> None:
    for adventure_id, builtin in builtin_adventures().items():
        expected = expected_review(builtin.adventure, query)
        assert referee.get(f"/v1/adventures/{adventure_id}/review", params=query).json() == expected
        assert "findings" not in player.get(f"/v1/adventures/{adventure_id}/review", params=query).json()


def test_a_long_list_of_findings_is_cut_to_the_worst_100_and_counted(player: TestClient, referee: TestClient) -> None:
    waiting = tuple(TriggerSpec(id=f"t{n}", when=FlagSetPattern(key=f"flag-{n}", value="up")) for n in range(150))
    adventure = sealed_tomb().model_copy(update={"triggers": waiting})
    query = {"referee": "absent"}
    expected = expected_review(adventure, query)
    assert len(expected["findings"]) == MAX_FINDINGS == 100
    assert expected["findings"][0]["finding"]["severity"] == "unfinishable"
    assert sum(expected["summary"].values()) > 150
    document = adventure_document(adventure)
    uploaded = player.post("/v1/adventures", json=document, params=query).json()
    path = f"/v1/adventures/{uploaded['id']}/review"
    assert uploaded["review"] == expected
    assert player.post("/v1/adventures/validate", json=document, params=query).json()["review"] == expected
    assert referee.get(path, params=query).json() == expected
    assert player.get(path, params=query).json()["summary"] == expected["summary"]


def test_a_referee_gets_an_empty_list_when_the_review_finds_nothing(referee: TestClient) -> None:
    review = referee.get(f"/v1/adventures/{BARROW_ID}/review", params={"referee": "absent"}).json()
    assert review["findings"] == []
    assert set(review["summary"].values()) == {0}


@pytest.mark.parametrize("query", [{"referee": "none"}, {"combat_mode": "grid"}])
def test_an_unknown_option_is_a_validation_error_and_stores_nothing(player: TestClient, query: dict[str, str]) -> None:
    for response in (
        player.get(f"/v1/adventures/{BARROW_ID}/review", params=query),
        player.post("/v1/adventures/validate", json=a_document(), params=query),
        player.post("/v1/adventures", json=a_document(), params=query),
    ):
        assert (response.status_code, response.json()["code"]) == (422, "validation_error")
        assert response.json()["errors"][0]["loc"] == ["query", *query]
    assert player.get("/v1/adventures").json()["total"] == len(builtin_adventures())


def test_a_refused_document_has_no_review_and_no_length(player: TestClient) -> None:
    document = a_document()
    document["payload"]["town"]["travel_turns"] = {"no-such-dungeon": 1}
    checked = player.post("/v1/adventures/validate", json=document).json()
    assert checked["valid"] is False
    assert not {"review", "length"} & set(checked)


def test_a_player_never_reads_why_osrlib_refuses_a_stored_adventure(
    player: TestClient, referee: TestClient, keyed_settings: Settings
) -> None:
    stored = player.post("/v1/adventures", json=a_document()).json()
    document = a_document()
    document["payload"]["dungeons"][0]["levels"][0]["areas"][1]["encounter"] = {
        "monsters": [{"template_id": "no_such_monster", "count_fixed": 1}]
    }
    malformed = a_document()
    malformed["payload"]["dungeons"][0]["levels"][0]["width"] = "wide"
    info = {key: stored[key] for key in player.get(f"/v1/adventures/{BARROW_ID}").json()}
    db = Database(keyed_settings.database)
    ids = [db.insert_adventure("game", name="Old", info=info, document=bad).id for bad in (document, malformed)]
    db.close()
    for adventure_id in ids:
        refused = player.get(f"/v1/adventures/{adventure_id}/review")
        assert (refused.status_code, refused.json()["code"]) == (422, "content_invalid")
        assert refused.json()["detail"] == "The server can't use the stored content. Ask the referee to check it."
        assert "errors" not in refused.json()
    reasons = [referee.get(f"/v1/adventures/{adventure_id}/review").json() for adventure_id in ids]
    assert "no_such_monster" in reasons[0]["detail"]
    assert reasons[1]["errors"][0]["loc"] == ["dungeons", 0, "levels", 0, "width"]


def test_info_has_the_authors_credits_unchanged(player: TestClient) -> None:
    document = a_document(**CREDITS)
    checked = player.post("/v1/adventures/validate", json=document).json()["adventure"]
    uploaded = player.post("/v1/adventures", json=document).json()
    read = player.get(f"/v1/adventures/{uploaded['id']}").json()
    listed = player.get("/v1/adventures", params={"limit": 200}).json()["items"][-1]
    for info in (checked, uploaded, read, listed):
        assert {key: info[key] for key in CREDITS} == CREDITS
    plain = player.post("/v1/adventures", json=a_document()).json()
    assert {plain[key] for key in CREDITS} == {""}


@pytest.mark.parametrize("size", ["small", "medium", "large"])
def test_info_has_the_size_and_no_counts(player: TestClient, size: Any) -> None:
    adventure = generate_adventure(name="Vault", town=TownSpec(name="Hollin"), seed=7, size=size).adventure
    uploaded = player.post("/v1/adventures", json=adventure_document(adventure)).json()
    assert uploaded["length"] == measure_adventure(adventure).model_dump(mode="json")
    info = player.get(f"/v1/adventures/{uploaded['id']}").json()
    assert info["size"] == size
    assert not {"length", "review", "level_count", "area_count", "keyed_encounter_count"} & set(info)


def test_a_generated_adventure_has_its_size(player: TestClient) -> None:
    body = {"name": "Vault", "town": {"name": "Hollin"}, "size": "medium"}
    generated = player.post("/v1/adventures/generate", json=body)
    assert generated.status_code == 201
    assert generated.json()["size"] == "medium"
    assert not {"length", "review"} & set(generated.json())


def test_the_review_reads_the_stored_document(player: TestClient, referee: TestClient) -> None:
    document = adventure_document(sealed_tomb())
    stored = player.post("/v1/adventures", json=document).json()["id"]
    saved = referee.get(f"/v1/adventures/{stored}/document").json()
    review = referee.get(f"/v1/adventures/{stored}/review", params={"referee": "absent"}).json()
    assert review == expected_review(parse_adventure(saved), {"referee": "absent"})
