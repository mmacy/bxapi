from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.crawl.adventure import PartySpec, UnknownField, find_unknown_fields, measure_adventure
from osrlib.data import load_monsters
from osrlib.versioning import SCHEMA_VERSION

from bxapi.adventures import MAX_UNKNOWN_FIELDS, builtin_adventures, find_adventure, parse_adventure
from bxapi.auth import Principal
from bxapi.db import Database
from bxapi.settings import Role, Settings

from .support.adventures import BARROW, BARROW_ID, a_document

CREDIT_KEYS = {"author", "based_on", "license_notice", "document_version", "cover"}
INFO_KEYS = {
    *("id", "name", "builtin", "created_at", "description", "hooks", "party", "town", "dungeons", "size"),
    *CREDIT_KEYS,
}
WARNING_KEYS = {"unknown_fields", "unknown_field_count"}
REVIEW_KEYS = {"review", "length"}
NO_WARNINGS = {"unknown_fields": [], "unknown_field_count": 0}


def expected_info(adventure: Any) -> dict[str, Any]:
    return {
        "name": adventure.name,
        "description": adventure.description,
        "hooks": list(adventure.hooks),
        "party": None if adventure.party is None else adventure.party.model_dump(mode="json"),
        "town": {"name": adventure.town.name, "description": adventure.town.description},
        "dungeons": [{"id": dungeon.id, "name": dungeon.name} for dungeon in adventure.dungeons],
        "size": measure_adventure(adventure).size,
        **{key: getattr(adventure, key) for key in CREDIT_KEYS},
    }


def problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code
    return body


def test_upload_stores_the_document_as_uploaded(player: TestClient, keyed_settings: Settings) -> None:
    party = PartySpec(min_level=1, max_level=3, min_size=4, max_size=6)
    document = a_document(hooks=("A rumour in the tavern.",), party=party)
    response = player.post("/v1/adventures", json=document)
    assert response.status_code == 201
    info = response.json()
    assert set(info) == INFO_KEYS | WARNING_KEYS | REVIEW_KEYS
    assert info["id"].startswith("adv_") and info["builtin"] is False and info["created_at"]
    assert {key: info[key] for key in expected_info(BARROW)} == expected_info(parse_adventure(document))
    assert info["party"] == {"min_level": 1, "max_level": 3, "min_size": 4, "max_size": 6}

    db = Database(keyed_settings.database)
    assert db.get_adventure_document("game", info["id"]) == document
    assert find_adventure(db, Principal(client="game", role=Role.PLAYER), info["id"]) == parse_adventure(document)
    db.close()


def test_info_leaves_out_everything_a_player_may_not_know(player: TestClient) -> None:
    info = player.get(f"/v1/adventures/{BARROW_ID}").json()
    assert set(info) == INFO_KEYS
    assert set(info["town"]) == {"name", "description"}
    assert all(set(dungeon) == {"id", "name"} for dungeon in info["dungeons"])


def test_upload_errors(player: TestClient) -> None:
    broken = a_document()
    broken["payload"]["dungeons"][0]["levels"][0]["areas"][0]["encounter"] = {
        "monsters": [{"template_id": "no_such_monster", "count_fixed": 1}]
    }
    problem(player.post("/v1/adventures", json=broken), 422, "content_invalid")
    problem(player.post("/v1/adventures", json=a_document() | {"kind": "save"}), 422, "content_invalid")
    newer = a_document() | {"schema_version": SCHEMA_VERSION + 1}
    problem(player.post("/v1/adventures", json=newer), 409, "version_unsupported")
    problem(player.post("/v1/adventures", json=[a_document()]), 422, "validation_error")
    assert player.get("/v1/adventures").json()["total"] == len(builtin_adventures())


def test_validate_reports_without_storing(player: TestClient) -> None:
    good = player.post("/v1/adventures/validate", json=a_document())
    assert good.status_code == 200
    body = good.json()
    assert body.pop("review")["findings"] == []
    assert body.pop("length") == measure_adventure(parse_adventure(a_document())).model_dump(mode="json")
    assert body == {
        "valid": True,
        "adventure": expected_info(parse_adventure(a_document())) | {"id": None, "builtin": False, "created_at": None},
        **NO_WARNINGS,
    }
    for bad, code in (
        (a_document() | {"kind": "save"}, "content_invalid"),
        (a_document() | {"schema_version": SCHEMA_VERSION + 1}, "version_unsupported"),
    ):
        result = player.post("/v1/adventures/validate", json=bad)
        assert result.status_code == 200
        assert set(result.json()) == {"valid", "code", "detail", "errors", "error_count"} | WARNING_KEYS
        assert (result.json()["valid"], result.json()["code"]) == (False, code)
        assert player.post("/v1/adventures", json=bad).json()["code"] == code
    assert player.get("/v1/adventures").json()["total"] == len(builtin_adventures())


def test_the_list_pages_across_built_in_and_stored_adventures(player: TestClient) -> None:
    builtins = len(builtin_adventures())
    stored = [player.post("/v1/adventures", json=a_document(f"Copy {index}")).json() for index in range(3)]
    everything = player.get("/v1/adventures", params={"limit": 200}).json()
    ids = [item["id"] for item in everything["items"]]
    assert ids == [*builtin_adventures(), *(info["id"] for info in reversed(stored))]
    assert everything["total"] == builtins + 3
    for limit in range(1, builtins + 4):
        for offset in range(builtins + 5):
            page = player.get("/v1/adventures", params={"limit": limit, "offset": offset}).json()
            assert [item["id"] for item in page["items"]] == ids[offset : offset + limit]
            assert (page["total"], page["limit"], page["offset"]) == (builtins + 3, limit, offset)


def test_get_and_document_for_a_built_in(player: TestClient, referee: TestClient) -> None:
    info = player.get(f"/v1/adventures/{BARROW_ID}").json()
    assert info == expected_info(BARROW) | {"id": BARROW_ID, "builtin": True, "created_at": None}
    problem(player.get(f"/v1/adventures/{BARROW_ID}/document"), 403, "referee_required")
    document = referee.get(f"/v1/adventures/{BARROW_ID}/document")
    assert document.status_code == 200
    assert document.json() == builtin_adventures()[BARROW_ID].document
    level_two = next(level for level in document.json()["payload"]["dungeons"][0]["levels"] if level["number"] == 2)
    assert {
        "chance_in_six": level_two["wandering"]["chance_in_six"],
        "interval_turns": level_two["wandering"]["interval_turns"],
    } == {"chance_in_six": 1, "interval_turns": 2}


def test_the_document_of_a_stored_adventure_is_for_referees(player: TestClient, referee: TestClient) -> None:
    document = a_document()
    info = player.post("/v1/adventures", json=document).json()
    problem(player.get(f"/v1/adventures/{info['id']}/document"), 403, "referee_required")
    assert referee.get(f"/v1/adventures/{info['id']}/document").json() == document


@pytest.mark.parametrize("adventure_id", ["adv_" + "x" * 22, "builtin-missing"])
def test_unknown_ids_are_404(referee: TestClient, adventure_id: str) -> None:
    for response in (
        referee.get(f"/v1/adventures/{adventure_id}"),
        referee.get(f"/v1/adventures/{adventure_id}/document"),
        referee.get(f"/v1/adventures/{adventure_id}/parsed"),
        referee.get(f"/v1/adventures/{adventure_id}/review"),
        referee.delete(f"/v1/adventures/{adventure_id}"),
    ):
        body = problem(response, 404, "not_found")
        assert (body["resource"], body["id"]) == ("adventure", adventure_id)


def test_delete(player: TestClient, referee: TestClient) -> None:
    problem(player.delete(f"/v1/adventures/{BARROW_ID}"), 403, "adventure_read_only")
    problem(referee.delete(f"/v1/adventures/{BARROW_ID}"), 403, "adventure_read_only")
    info = player.post("/v1/adventures", json=a_document()).json()
    deleted = player.delete(f"/v1/adventures/{info['id']}")
    assert (deleted.status_code, deleted.content) == (204, b"")
    problem(player.get(f"/v1/adventures/{info['id']}"), 404, "not_found")


def test_another_client_sees_only_the_built_ins(player: TestClient, other: TestClient) -> None:
    info = player.post("/v1/adventures", json=a_document()).json()
    for response in (
        other.get(f"/v1/adventures/{info['id']}"),
        other.get(f"/v1/adventures/{info['id']}/document"),
        other.get(f"/v1/adventures/{info['id']}/parsed"),
        other.get(f"/v1/adventures/{info['id']}/review"),
        other.delete(f"/v1/adventures/{info['id']}"),
    ):
        problem(response, 404, "not_found")
    listed = other.get("/v1/adventures").json()
    assert [item["id"] for item in listed["items"]] == list(builtin_adventures())
    assert listed["total"] == len(builtin_adventures())
    assert player.get(f"/v1/adventures/{info['id']}").json() == {k: info[k] for k in INFO_KEYS}


def test_the_openapi_document_names_the_operations(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    operations = {
        ("/v1/adventures", "post"): "upload_adventure",
        ("/v1/adventures", "get"): "list_adventures",
        ("/v1/adventures/validate", "post"): "validate_adventure",
        ("/v1/adventures/{adventure_id}", "get"): "get_adventure",
        ("/v1/adventures/{adventure_id}", "delete"): "delete_adventure",
        ("/v1/adventures/{adventure_id}/document", "get"): "get_adventure_document",
        ("/v1/adventures/{adventure_id}/parsed", "get"): "get_parsed_adventure",
        ("/v1/adventures/{adventure_id}/review", "get"): "review_adventure",
    }
    for (path, method), operation_id in operations.items():
        operation = paths[path][method]
        assert operation["operationId"] == operation_id
        assert operation["tags"] == ["adventures"]
        assert operation["summary"] and operation["description"]


def test_two_uploads_of_one_document_make_two_adventures(player: TestClient, referee: TestClient) -> None:
    document = a_document()
    document["payload"]["unknown_to_osrlib"] = {"kept": True}
    first = player.post("/v1/adventures", json=document).json()
    second = player.post("/v1/adventures", json=document).json()
    assert first["id"] != second["id"]
    assert player.get("/v1/adventures").json()["total"] == len(builtin_adventures()) + 2
    assert referee.get(f"/v1/adventures/{first['id']}/document").json() == document


def test_a_monster_whose_regeneration_osrlib_cannot_build_is_content_invalid(player: TestClient) -> None:
    troll: dict[str, Any] = load_monsters().get("troll").model_dump(mode="json") | {"id": "bog_troll"}
    regeneration = next(ability for ability in troll["abilities"] if ability["tag"] == "regeneration")
    regeneration["params"]["per_round"] = "three"
    document = a_document()
    document["payload"]["monsters"] = [troll]
    refused = problem(player.post("/v1/adventures", json=document), 422, "content_invalid")
    assert "per_round" in refused["detail"]
    checked = player.post("/v1/adventures/validate", json=document).json()
    assert (checked["valid"], checked["code"]) == (False, "content_invalid")
    assert player.get("/v1/adventures").json()["total"] == len(builtin_adventures())


def with_trap_target(document: dict[str, Any]) -> dict[str, Any]:
    """Plant the misspelling of a trap's `affects` that the osrlib documentation uses as its example."""
    area = document["payload"]["dungeons"][0]["levels"][0]["areas"][0]
    area["trap"] = {"kind": "room", "trigger": "enter", "effect": {"damage_dice": "1d6"}, "target": "party"}
    return document


def expected_warnings(document: dict[str, Any], limit: int = MAX_UNKNOWN_FIELDS) -> list[dict[str, Any]]:
    found = find_unknown_fields(document["payload"])
    return [warning.model_dump(mode="json") for warning in found[:limit]]


def test_a_misspelled_field_is_a_warning_on_validate_and_upload(player: TestClient) -> None:
    document = with_trap_target(a_document())
    expected = expected_warnings(document)
    assert [warning["location"] for warning in expected] == ["dungeons[0].levels[0].areas[0].trap.target"]
    assert expected[0]["model"] == "TrapSpec"
    assert expected[0]["path"] == ["dungeons", 0, "levels", 0, "areas", 0, "trap", "target"]

    checked = player.post("/v1/adventures/validate", json=document)
    assert checked.status_code == 200
    assert checked.json()["valid"] is True
    assert checked.json()["unknown_fields"] == expected
    assert checked.json()["unknown_field_count"] == 1

    uploaded = player.post("/v1/adventures", json=document)
    assert uploaded.status_code == 201
    assert uploaded.json()["unknown_fields"] == expected
    assert uploaded.json()["unknown_field_count"] == 1


def test_the_stored_document_keeps_the_field_and_no_read_shows_a_warning(
    player: TestClient, referee: TestClient
) -> None:
    document = with_trap_target(a_document())
    info = player.post("/v1/adventures", json=document).json()
    assert info["unknown_field_count"] == 1
    stored = referee.get(f"/v1/adventures/{info['id']}/document").json()
    assert stored == document
    assert stored["payload"]["dungeons"][0]["levels"][0]["areas"][0]["trap"]["target"] == "party"
    for reader in (player, referee):
        shown = reader.get(f"/v1/adventures/{info['id']}").json()
        assert set(shown) == INFO_KEYS
    listed = player.get("/v1/adventures", params={"limit": 200}).json()
    assert all(set(item) == INFO_KEYS for item in listed["items"])


def test_the_built_in_adventures_have_no_unknown_fields(player: TestClient, referee: TestClient) -> None:
    for adventure_id in builtin_adventures():
        document = referee.get(f"/v1/adventures/{adventure_id}/document").json()
        assert find_unknown_fields(document["payload"]) == ()
        assert player.post("/v1/adventures/validate", json=document).json()["unknown_fields"] == []


def test_a_long_list_of_warnings_is_cut_to_100_and_counted(player: TestClient) -> None:
    document = a_document()
    document["payload"]["town"].update({f"extra_{index:03}": index for index in range(150)})
    expected = expected_warnings(document)
    assert len(find_unknown_fields(document["payload"])) == 150
    assert len(expected) == MAX_UNKNOWN_FIELDS == 100
    for response in (
        player.post("/v1/adventures/validate", json=document),
        player.post("/v1/adventures", json=document),
    ):
        assert response.status_code in (200, 201)
        assert response.json()["unknown_fields"] == expected
        assert response.json()["unknown_field_count"] == 150


def test_a_long_key_in_a_path_is_cut_to_128_characters(player: TestClient) -> None:
    key = "k" * 200
    document = a_document()
    document["payload"]["town"][key] = 1
    warning = player.post("/v1/adventures/validate", json=document).json()["unknown_fields"][0]
    assert warning["path"] == ["town", key[:125] + "..."]
    assert len(warning["path"][1]) == 128
    assert warning["location"] == UnknownField(path=("town", key[:125] + "..."), model="TownSpec").location
    assert warning["location"].startswith('town["kkk') and warning["location"].endswith('..."]')
    assert warning["model"] == "TownSpec"
    uploaded = player.post("/v1/adventures", json=document).json()
    assert uploaded["unknown_fields"] == [warning]


def test_a_document_osrlib_refuses_still_gets_its_warnings_from_validate(player: TestClient) -> None:
    document = with_trap_target(a_document())
    document["payload"]["dungeons"][0]["levels"][0]["areas"][1]["encounter"] = {
        "monsters": [{"template_id": "no_such_monster", "count_fixed": 1}]
    }
    checked = player.post("/v1/adventures/validate", json=document).json()
    assert (checked["valid"], checked["code"]) == (False, "content_invalid")
    assert checked["unknown_fields"] == expected_warnings(document)
    assert checked["unknown_field_count"] == 1
    problem(player.post("/v1/adventures", json=document), 422, "content_invalid")


def test_a_document_with_a_newer_schema_or_a_bad_envelope_has_no_warnings(player: TestClient) -> None:
    newer = with_trap_target(a_document()) | {"schema_version": SCHEMA_VERSION + 1}
    wrong_kind = with_trap_target(a_document()) | {"kind": "save"}
    for document, code in ((newer, "version_unsupported"), (wrong_kind, "content_invalid")):
        checked = player.post("/v1/adventures/validate", json=document).json()
        assert (checked["valid"], checked["code"]) == (False, code)
        assert checked["unknown_fields"] == [] and checked["unknown_field_count"] == 0
    missing = a_document()
    del missing["payload"]
    assert player.post("/v1/adventures/validate", json=missing).json()["unknown_field_count"] == 0


PAYLOADS: list[Any] = [
    None,
    True,
    7,
    "payload",
    [],
    [{"name": "x"}],
    {},
    {"name": 5, "town": "Startingdale", "dungeons": "none", "hooks": {"a": 1}},
    {"town": None, "dungeons": [5, None, "x", [], {"id": 1}]},
    {"town": {"name": "T"}, "dungeons": [{"id": "d", "levels": [7, {"areas": "x", "edges": [1], "extra": 1}]}]},
    {"town": {"name": "T", "extra": 1}, "dungeons": [{"id": "d", "levels": [{"areas": [{"trap": 5, "extra": 1}]}]}]},
    {"triggers": [{"consequences": [{"tag": None}, {"tag": "no_such_command", "extra": 1}, 3, {}]}], "quests": [[]]},
    {"monsters": [1, None, {"abilities": [{"tag": 5}, {"tag": "regeneration", "params": [], "extra": 1}]}]},
]


@pytest.mark.parametrize("payload", PAYLOADS, ids=range(len(PAYLOADS)))
def test_a_malformed_payload_never_causes_a_server_error(player: TestClient, payload: Any) -> None:
    document = a_document() | {"payload": payload}
    checked = player.post("/v1/adventures/validate", json=document)
    assert checked.status_code == 200, checked.text
    assert checked.json()["valid"] is False
    uploaded = player.post("/v1/adventures", json=document)
    assert uploaded.status_code == 422, uploaded.text
    found = find_unknown_fields(payload)
    assert checked.json()["unknown_field_count"] == len(found)
    assert checked.json()["unknown_fields"] == [warning.model_dump(mode="json") for warning in found]


def test_every_json_object_body_gets_an_answer(player: TestClient) -> None:
    for body in ({}, {"kind": "adventure"}, {"payload": {}}, {"kind": "adventure", "schema_version": 1, "payload": {}}):
        assert player.post("/v1/adventures/validate", json=body).status_code == 200
        assert player.post("/v1/adventures", json=body).status_code in (409, 422)
