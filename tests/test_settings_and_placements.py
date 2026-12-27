"""Settings, placement checks and standalone sessions on a referee's map."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from osrlib.core.character import party_to_document
from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import AdventurePlacement, find_unknown_fields, validate_placement, validate_setting
from osrlib.crawl.commands import parse_command
from osrlib.crawl.interpreter import Interpreter
from osrlib.crawl.party import Party
from osrlib.crawl.review import review_adventure
from osrlib.crawl.session import GameSession
from osrlib.data import load_equipment, load_monsters
from osrlib.errors import ContentValidationError, StartRefused
from osrlib.messages import format_finding
from osrlib.persistence import load_setting
from osrlib.versioning import SCHEMA_VERSION

from bxapi.adventures import adventure_document
from bxapi.json_body import SMALL_BODY_BYTES
from bxapi.openapi_examples import EXAMPLE_REQUEST_ID, shared_problems
from bxapi.settings import Settings
from tests.conftest import REFEREE_KEY, problem_without_id
from tests.support.adventures import BARROW_ID, MARSH
from tests.support.characters import roll_characters
from tests.support.sessions import SEED, database, ok, problem, send, start, store_characters

SETTINGS = "/v1/settings"
VALIDATE = f"{SETTINGS}/validate"
SESSIONS = "/v1/sessions"
BARROW_CHECK = f"/v1/adventures/{BARROW_ID}/placement-checks"


def vale(at: str = "0202") -> dict[str, Any]:
    """A map without engine_version, with a different town and dimensions from the marsh."""
    return {
        "kind": "setting",
        "schema_version": SCHEMA_VERSION,
        "payload": {
            "id": "vale",
            "name": "The Vale",
            "region": {"rows": ["PPP", "PPP"], "legend": {"P": "clear"}},
            "towns": [{"id": "mill", "at": at, "town": {"name": "Millford"}}],
        },
    }


def placement(at: str = "0201", **site: Any) -> dict[str, Any]:
    return {"town": "mill", "dungeons": {"hall": {"at": at, **site}}}


@pytest.fixture
def setting_id(referee: TestClient) -> str:
    return ok(referee.post(SETTINGS, json=vale()), 201)["id"]


@pytest.fixture
def adventure_id(referee: TestClient) -> str:
    return ok(referee.post("/v1/adventures", json=adventure_document(MARSH)), 201)["id"]


# Settings


def test_validation_and_upload_report_unknown_fields_and_preserve_the_original_document(
    player: TestClient, referee: TestClient
) -> None:
    document = vale()
    document["payload"]["region"]["weather"] = "fog"
    setting = load_setting(document)
    validate_setting(setting)
    fields = [field.model_dump(mode="json") for field in find_unknown_fields(document["payload"], kind="setting")]
    assert len(fields) == 1
    warnings = {"unknown_fields": fields, "unknown_field_count": 1}
    info = {"key": setting.id, "name": setting.name, "width": setting.region.width, "height": setting.region.height}
    for caller in (player, referee):
        assert ok(caller.post(VALIDATE, json=document)) == {
            "valid": True,
            "setting": dict(info, id=None, created_at=None),
            **warnings,
        }
    assert ok(referee.get(SETTINGS))["total"] == 0
    problem(player.post(SETTINGS, json=document), 403, "referee_required")
    uploaded = ok(referee.post(SETTINGS, json=document), 201)
    assert uploaded["id"].startswith("set_") and len(uploaded["id"]) == 26
    assert uploaded["created_at"].endswith("Z")
    stored = dict(info, id=uploaded["id"], created_at=uploaded["created_at"])
    assert uploaded == stored | warnings
    path = f"{SETTINGS}/{stored['id']}"
    assert ok(referee.get(path)) == stored
    assert ok(referee.get(f"{path}/document")) == document
    again = ok(referee.post(SETTINGS, json=document), 201)
    assert again["id"] != stored["id"]
    assert ok(referee.get(SETTINGS, params={"limit": 1, "offset": 1})) == {
        "items": [stored],
        "total": 2,
        "limit": 1,
        "offset": 1,
    }


def test_a_draft_that_loads_but_fails_validation_never_uploads(player: TestClient, referee: TestClient) -> None:
    draft = vale("0909")
    draft["payload"]["climate"] = "wet"
    loaded = load_setting(draft)
    with pytest.raises(ContentValidationError) as caught:
        validate_setting(loaded)
    checked = ok(player.post(VALIDATE, json=draft))
    assert checked == {
        "valid": False,
        "code": "content_invalid",
        "detail": str(caught.value),
        "errors": [],
        "error_count": 0,
        "unknown_fields": [
            field.model_dump(mode="json") for field in find_unknown_fields(draft["payload"], kind="setting")
        ],
        "unknown_field_count": 1,
    }
    assert problem(referee.post(SETTINGS, json=draft), 422, checked["code"])["detail"] == checked["detail"]
    assert ok(referee.get(SETTINGS))["total"] == 0


def test_setting_field_errors_and_newer_versions_are_validation_results(referee: TestClient) -> None:
    malformed = vale()
    malformed["payload"]["name"] = 7
    checked = ok(referee.post(VALIDATE, json=malformed))
    refused = problem(referee.post(SETTINGS, json=malformed), 422, "content_invalid")
    assert checked["valid"] is False and checked["code"] == refused["code"]
    assert checked["errors"] == refused["errors"] and checked["errors"][0]["loc"] == ["name"]
    assert checked["error_count"] == refused["error_count"] == 1

    newer = vale() | {"schema_version": SCHEMA_VERSION + 1}
    checked = ok(referee.post(VALIDATE, json=newer))
    refused = problem(referee.post(SETTINGS, json=newer), 409, "version_unsupported")
    assert checked["valid"] is False and checked["code"] == refused["code"]
    assert checked["detail"] == refused["detail"] and checked["errors"] == []


def test_only_the_clients_referee_can_access_a_stored_map(
    player: TestClient, referee: TestClient, other: TestClient, setting_id: str
) -> None:
    def requests(caller: TestClient, key: str, characters: list[str]) -> tuple[Response, ...]:
        path = f"{SETTINGS}/{key}"
        request = {"setting_id": key, "placement": {"town": "mill"}}
        return (
            caller.get(path),
            caller.get(f"{path}/document"),
            caller.delete(path),
            caller.post(BARROW_CHECK, json=request),
            caller.post(SESSIONS, json={"adventure_id": BARROW_ID, "character_ids": characters, **request}),
        )

    problem(player.get(SETTINGS), 403, "referee_required")
    for response in requests(player, setting_id, store_characters(referee)):
        problem(response, 403, "referee_required")

    assert ok(other.get(SETTINGS))["total"] == 0
    # Keep the request id and the length of the setting id fixed so every header must match.
    other.headers["X-Request-Id"] = "compare-setting-lookups"
    characters = store_characters(other)
    missing_id = "set_" + "A" * 22
    foreign = requests(other, setting_id, characters)
    missing = requests(other, missing_id, characters)
    for hidden, absent in zip(foreign, missing, strict=True):
        refused = problem(hidden, 404, "not_found")
        assert (refused["resource"], refused["id"]) == ("setting", setting_id)
        assert hidden.status_code == absent.status_code
        assert hidden.headers == absent.headers
        assert hidden.content.replace(setting_id.encode(), missing_id.encode()) == absent.content

    path = f"{SETTINGS}/{setting_id}"
    assert ok(referee.get(path))["id"] == setting_id
    ok(referee.delete(path), 204)
    problem(referee.delete(path), 404, "not_found")
    problem(referee.get(f"{path}/document"), 404, "not_found")


def test_a_full_client_can_check_and_delete_a_map_but_cannot_store_another(
    keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    referee = make_client(keyed_settings.model_copy(update={"max_client_bytes": 1}), REFEREE_KEY)
    stored = ok(referee.post(SETTINGS, json=vale()), 201)
    problem(referee.post(SETTINGS, json=vale()), 507, "storage_full")
    assert ok(referee.post(VALIDATE, json=vale()))["valid"]
    assert ok(referee.get(SETTINGS))["total"] == 1
    ok(referee.delete(f"{SETTINGS}/{stored['id']}"), 204)
    assert ok(referee.get("/v1/meta"))["storage"]["used_bytes"] == 0


def test_settings_and_placement_checks_accept_document_sized_bodies(player: TestClient, referee: TestClient) -> None:
    notes = "x" * SMALL_BODY_BYTES
    document = vale()
    document["payload"]["notes"] = notes
    assert ok(player.post(VALIDATE, json=document))["valid"]
    stored = ok(referee.post(SETTINGS, json=document), 201)
    body = {"setting_id": stored["id"], "placement": {"town": "mill", "notes": notes}}
    result = ok(referee.post(BARROW_CHECK, json=body))
    assert result["valid"] and result["unknown_fields"][0]["location"] == "notes"


# Placement checks


@pytest.mark.parametrize("at", ["0201", "0909"])
def test_checks_report_unknown_fields_alongside_osrlibs_review_or_refusal(
    referee: TestClient, adventure_id: str, setting_id: str, at: str
) -> None:
    sent = placement(at, chated=False)
    site = AdventurePlacement.model_validate(sent)
    setting = load_setting(vale())
    options = {"referee": "absent", "combat_mode": "tactical"}
    path = f"/v1/adventures/{adventure_id}/placement-checks"
    result = ok(referee.post(path, json={"setting_id": setting_id, "placement": sent}, params=options))
    assert result.pop("unknown_field_count") == 1
    assert result.pop("unknown_fields") == [
        field.model_dump(mode="json") for field in find_unknown_fields(sent, kind="placement")
    ]
    if at == "0909":
        with pytest.raises(ContentValidationError) as caught:
            validate_placement(MARSH, setting, site)
        assert result == {
            "valid": False,
            "code": "content_invalid",
            "detail": str(caught.value),
            "errors": [],
            "error_count": 0,
        }
    else:
        validate_placement(MARSH, setting, site)
        placed = MARSH.model_copy(update={"setting": setting, "placement": site})
        findings = review_adventure(
            placed, load_monsters(), load_equipment(), Ruleset(referee="absent", combat_mode="tactical")
        )
        assert findings and result["valid"] is True
        review = result["review"]
        assert (review["referee"], review["combat_mode"]) == ("absent", "tactical")
        assert review["findings"] == [
            {"finding": finding.model_dump(mode="json"), "message": format_finding(finding)} for finding in findings
        ]
        assert sum(review["summary"].values()) == len(findings)
    assert ok(referee.get(f"/v1/adventures/{adventure_id}/parsed")) == MARSH.model_dump(mode="json")


def test_checks_require_both_resources_and_report_a_refused_stored_map(
    referee: TestClient, other: TestClient, adventure_id: str
) -> None:
    draft = vale("0909")
    row = database(referee).insert_setting("game", name="The Vale", info={}, document=draft)
    body = {"setting_id": row.id, "placement": placement()}
    path = f"/v1/adventures/{adventure_id}/placement-checks"
    result = ok(referee.post(path, json=body))
    assert result["valid"] is False and "0909" in result["detail"]
    party = {"adventure_id": adventure_id, "character_ids": store_characters(referee)}
    refused = problem(referee.post(SESSIONS, json=party | body), 422, "content_invalid")
    assert refused["detail"] == result["detail"]
    body["setting_id"] = ok(other.post(SETTINGS, json=vale()), 201)["id"]
    assert problem(other.post(path, json=body), 404, "not_found")["resource"] == "adventure"


# Sessions


def test_newer_map_and_adventure_schema_versions_are_check_results_but_block_session_creation(
    referee: TestClient, setting_id: str, adventure_id: str
) -> None:
    db = database(referee)
    newer = {"schema_version": SCHEMA_VERSION + 1}
    setting = db.insert_setting("game", name="The Vale", info={}, document=vale() | newer)
    adventure = db.insert_adventure("game", name=MARSH.name, info={}, document=adventure_document(MARSH) | newer)
    characters = store_characters(referee)
    headers = {"X-Request-Id": EXAMPLE_REQUEST_ID}
    example = next(item for item in shared_problems() if item.name == "campaign_adventure_of_newer_schema_version")
    for response in (
        referee.get(f"/v1/adventures/{adventure.id}/parsed", headers=headers),
        referee.get(f"/v1/adventures/{adventure.id}/review", headers=headers),
        referee.post("/v1/characters/generate-party", json={"adventure_id": adventure.id}, headers=headers),
    ):
        assert problem(response, 409, "version_unsupported") == example.problem.model_dump(mode="json")
    for map_id, game_id in ((setting.id, adventure_id), (setting_id, adventure.id)):
        body = {"setting_id": map_id, "placement": placement()}
        checked = ok(referee.post(f"/v1/adventures/{game_id}/placement-checks", json=body))
        assert checked["valid"] is False and checked["code"] == "version_unsupported"
        response = referee.post(SESSIONS, json={**body, "adventure_id": game_id, "character_ids": characters})
        assert problem(response, 409, "version_unsupported")["detail"] == checked["detail"]
    assert ok(referee.get(SESSIONS))["total"] == 0


def test_newer_party_and_character_schema_versions_block_session_creation_and_joining(referee: TestClient) -> None:
    members = roll_characters()
    newer = {"schema_version": SCHEMA_VERSION + 1}
    party = party_to_document(members) | newer
    first = members[0]
    character = database(referee).insert_character(
        "game",
        name=first.name,
        class_id=first.class_id,
        level=first.level,
        max_hp=first.max_hp,
        document=first.to_document() | newer,
    )
    for source in ({"party_document": party}, {"character_ids": [character.id]}):
        problem(referee.post(SESSIONS, json={"adventure_id": BARROW_ID, **source}), 409, "version_unsupported")
    assert ok(referee.get(SESSIONS))["total"] == 0

    session = start(referee)
    response = referee.post(
        f"{SESSIONS}/{session['id']}/members",
        json={"character_id": character.id},
        headers={"X-Request-Id": EXAMPLE_REQUEST_ID},
    )
    example = next(item for item in shared_problems() if item.name == "stored_character_newer_schema")
    headers = {"X-Request-Id": EXAMPLE_REQUEST_ID}
    path = f"/v1/characters/{character.id}"
    for result in (
        response,
        referee.get(path, headers=headers),
        referee.patch(path, json={"name": "Hild"}, headers=headers),
        referee.post("/v1/characters/generate-party", json={"character_ids": [character.id]}, headers=headers),
    ):
        assert problem(result, 409, "version_unsupported") == example.problem.model_dump(mode="json")
    assert ok(referee.get(f"{SESSIONS}/{session['id']}")) == session


def test_placement_checks_and_session_creation_require_a_boolean_for_charted(
    referee: TestClient, setting_id: str, adventure_id: str
) -> None:
    party = {"adventure_id": adventure_id, "character_ids": store_characters(referee)}
    path = f"/v1/adventures/{adventure_id}/placement-checks"
    for charted in (1, "yes"):
        body = {"setting_id": setting_id, "placement": placement(charted=charted)}
        for response in (referee.post(path, json=body), referee.post(SESSIONS, json=body | party)):
            refused = problem(response, 422, "validation_error")
            assert refused["errors"][0]["loc"] == ["body", "placement", "dungeons", "hall", "charted"]
    assert ok(referee.get(SESSIONS))["total"] == 0


def test_a_referees_map_replaces_the_bundled_map_for_travel_and_restores_from_a_save(
    player: TestClient, referee: TestClient, adventure_id: str, setting_id: str
) -> None:
    setting = load_setting(vale())
    site = AdventurePlacement.model_validate(placement())
    game = GameSession.new(Party(members=roll_characters()), MARSH, seed=SEED, setting=setting, placement=site)
    game.register_listener(Interpreter(game))
    session = start(referee, adventure_id=adventure_id, setting_id=setting_id, placement=placement())["id"]
    ok(referee.delete(f"{SETTINGS}/{setting_id}"), 204)
    for command in ({"command_type": "set_out"}, {"command_type": "travel", "direction": "north"}):
        parsed = parse_command(command)
        assert parsed is not None and game.execute(parsed).accepted
        outcome = send(player, session, command, include="view")
        assert outcome["accepted"]
        assert outcome["view"]["travel"] == game.view(Visibility.PLAYER).model_dump(mode="json")["travel"]
    assert ok(player.get(f"{SESSIONS}/{session}/view"))["travel"]["at"] == "0201"
    save = ok(player.post(f"{SESSIONS}/{session}/saves"), 201)
    restored = ok(player.post(f"/v1/saves/{save['id']}/restore"), 201)
    expected = game.view(Visibility.REFEREE).model_dump(mode="json")
    for session_id in (session, restored["id"]):
        view = ok(referee.get(f"{SESSIONS}/{session_id}/referee-view"))
        assert view["adventure"] == expected["adventure"]
        assert view["journey"] == expected["journey"]


def test_a_player_can_play_a_bundled_map_even_with_an_unknown_field_in_its_placement(
    player: TestClient, referee: TestClient
) -> None:
    document: Any = adventure_document(MARSH)
    document["payload"]["placement"]["dungeons"]["hall"]["chated"] = False
    uploaded = ok(player.post("/v1/adventures", json=document), 201)
    assert uploaded["unknown_field_count"] == 1
    body = {"adventure_id": uploaded["id"], "character_ids": store_characters(referee)}
    session = ok(player.post(SESSIONS, json=body), 201)
    assert ok(player.get(f"{SESSIONS}/{session['id']}/view"))["travel"]["at"] == "0404"


def test_only_a_referee_learns_why_a_stored_adventures_placement_fails(player: TestClient, referee: TestClient) -> None:
    document: Any = adventure_document(MARSH)
    document["payload"]["placement"]["dungeons"]["secret_dungeon"] = {"at": "0101"}
    row = database(referee).insert_adventure("game", name=MARSH.name, info={}, document=document)
    body = {"adventure_id": row.id, "character_ids": store_characters(referee)}
    shown = problem(referee.post(SESSIONS, json=body), 422, "content_invalid")
    hidden = problem(player.post(SESSIONS, json=body), 422, "content_invalid")
    assert "secret_dungeon" in shown["detail"]
    assert "secret_dungeon" not in str(hidden) and "errors" not in hidden


def test_a_player_cannot_probe_a_map_even_with_one_field_and_no_referee_in_the_ruleset(
    player: TestClient, referee: TestClient, setting_id: str
) -> None:
    body = {"adventure_id": BARROW_ID, "character_ids": store_characters(referee), "ruleset": {"referee": "absent"}}
    replies = []
    for fields in ({"placement": placement()}, {"setting_id": setting_id}, {"setting_id": "missing"}):
        for extra in ({}, {"placement": placement(chated=False)}):
            response = player.post(SESSIONS, json=body | fields | extra)
            problem(response, 403, "referee_required")
            replies.append(problem_without_id(response))
    assert all(reply == replies[0] for reply in replies)
    assert ok(player.get(SESSIONS))["total"] == 0


def test_a_referee_must_supply_both_map_fields_and_correct_any_unknown_field(
    referee: TestClient, adventure_id: str, setting_id: str
) -> None:
    body = {"adventure_id": adventure_id, "character_ids": store_characters(referee)}
    pair = {"setting_id": setting_id, "placement": placement(chated=False)}
    for missing in pair:
        partial = {key: value for key, value in pair.items() if key != missing}
        refusal = problem(referee.post(SESSIONS, json=body | partial), 422, "validation_error")
        assert refusal["errors"][0]["loc"] == ["body", missing]
    refusal = problem(referee.post(SESSIONS, json=body | pair), 422, "content_invalid")
    assert refusal["errors"][0]["loc"] == ["dungeons", "hall", "chated"]
    assert ok(referee.get(SESSIONS))["total"] == 0


def test_a_malformed_address_fails_the_request_and_a_site_off_the_map_fails_the_start(
    referee: TestClient, setting_id: str, adventure_id: str
) -> None:
    body = {"setting_id": setting_id, "placement": placement("201")}
    party = {"adventure_id": adventure_id, "character_ids": store_characters(referee)}
    path = f"/v1/adventures/{adventure_id}/placement-checks"
    for response in (referee.post(path, json=body), referee.post(SESSIONS, json=body | party)):
        refusal = problem(response, 422, "validation_error")
        assert refusal["errors"][0]["loc"] == ["body", "placement", "dungeons", "hall", "at"]

    body["placement"] = placement("0909")
    with pytest.raises(StartRefused) as caught:
        GameSession.new(
            Party(members=roll_characters()),
            MARSH,
            seed=SEED,
            setting=load_setting(vale()),
            placement=AdventurePlacement.model_validate(body["placement"]),
        )
    refusal = problem(referee.post(SESSIONS, json=body | party), 422, "content_invalid")
    assert refusal["detail"] == str(caught.value)
    assert refusal["rejections"] == [r.model_dump(mode="json") for r in caught.value.rejections]
    assert ok(referee.get(SESSIONS))["total"] == 0
