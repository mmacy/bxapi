"""The problems of a refused adventure as a list: `errors` and `error_count` on an upload and on a check.

When an adventure document's `payload` doesn't fit osrlib's `Adventure` model, pydantic reports each problem with a
location, a message, and a type. The server sends them as `errors`, beside the `detail` that has them as one string.
"""

import copy
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.crawl.adventure import Adventure
from pydantic import ValidationError

from bxapi.adventures import adventure_document, builtin_adventures

PREFIX = "The document isn't a valid adventure. "


def a_document() -> dict[str, Any]:
    return copy.deepcopy(adventure_document(builtin_adventures()["builtin-barrow"].adventure))


def levels(document: dict[str, Any]) -> list[dict[str, Any]]:
    return document["payload"]["dungeons"][0]["levels"]


def pydantic_errors(document: dict[str, Any]) -> list[Any]:
    with pytest.raises(ValidationError) as refused:
        Adventure.model_validate(document["payload"])
    return list(refused.value.errors())


def refusals(client: TestClient, document: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the upload's problem document and the check's body for a document the server refuses."""
    uploaded = client.post("/v1/adventures", json=document)
    assert uploaded.status_code == 422, uploaded.text
    checked = client.post("/v1/adventures/validate", json=document)
    assert checked.status_code == 200, checked.text
    problem, body = uploaded.json(), checked.json()
    assert problem["code"] == "content_invalid"
    assert (body["valid"], body["code"]) == (False, "content_invalid")
    assert body["detail"] == problem["detail"]
    return problem, body


def test_a_payload_that_fails_the_schema_lists_each_problem(player: TestClient) -> None:
    document = a_document()
    document["payload"]["town"]["name"] = 7
    levels(document)[0]["width"] = "wide"
    del levels(document)[0]["height"]
    # The barrow has one dungeon, so pydantic also reports `dungeons` as too short, which the server leaves out.
    expected = [
        {"loc": list(entry["loc"]), "msg": entry["msg"], "type": entry["type"]}
        for entry in pydantic_errors(document)
        if entry["type"] != "too_short"
    ]
    assert {tuple(error["loc"]) for error in expected} == {
        ("town", "name"),
        ("dungeons", 0, "levels", 0, "width"),
        ("dungeons", 0, "levels", 0, "height"),
    }
    problem, body = refusals(player, document)
    assert problem["errors"] == body["errors"] == expected
    assert problem["error_count"] == body["error_count"] == 3
    for error in expected:
        assert f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" in problem["detail"]


def test_a_check_osrlib_makes_on_a_value_is_listed_at_the_value(player: TestClient) -> None:
    document = a_document()
    levels(document)[0]["wandering"] = {
        "table": {
            "id": "crypt",
            "label": "Crypt",
            "min_level": 1,
            "max_level": 1,
            "dice": "1d6",
            "rows": [
                {"roll": 2, "roll_max": 6, "name": "Rats", "entry": {"kind": "monster", "monster_ids": ["rat"]}}
                | {"count_dice": "1d6"}
            ],
        }
    }
    problem, body = refusals(player, document)
    assert problem["error_count"] == body["error_count"] == 1
    (error,) = problem["errors"]
    assert error["loc"] == ["dungeons", 0, "levels", 0, "wandering", "table"]
    assert error["type"] == "value_error"
    assert error["msg"].startswith("Value error, table 'crypt'")
    assert body["errors"] == [error]


def test_a_list_whose_every_item_is_refused_is_not_also_listed_as_too_short(player: TestClient) -> None:
    document = a_document()
    for level in levels(document):
        level["name"] = 7
    count = len(levels(document))
    # pydantic adds one "too short" problem for the levels and another for the dungeons that contain them.
    cascades = [entry for entry in pydantic_errors(document) if entry["type"] == "too_short"]
    assert [entry["loc"] for entry in cascades] == [("dungeons", 0, "levels"), ("dungeons",)]
    problem, body = refusals(player, document)
    assert [error["loc"] for error in problem["errors"]] == [
        ["dungeons", 0, "levels", index, "name"] for index in range(count)
    ]
    assert {error["type"] for error in problem["errors"]} == {"string_type"}
    assert problem["error_count"] == body["error_count"] == count
    assert body["errors"] == problem["errors"]
    assert "at least 1 item" not in problem["detail"]


def test_a_list_the_author_left_empty_is_listed_as_too_short(player: TestClient) -> None:
    document = a_document()
    document["payload"]["dungeons"][0]["levels"] = []
    problem, body = refusals(player, document)
    assert problem["errors"] == body["errors"]
    assert [(error["loc"], error["type"]) for error in problem["errors"]] == [(["dungeons", 0, "levels"], "too_short")]
    assert problem["error_count"] == 1


def test_a_problem_with_the_adventure_as_a_whole_has_an_empty_loc(player: TestClient) -> None:
    document = a_document()
    entry = {"id": "warden", "name": "The Warden", "kind": "npc", "referee_notes": "Guards the gate."}
    document["payload"]["roster"] = [entry, entry | {"name": "The Other Warden"}]
    problem, body = refusals(player, document)
    assert problem["errors"] == body["errors"]
    assert [error["loc"] for error in problem["errors"]] == [[]]
    assert problem["detail"].startswith(f"{PREFIX}payload: ")


def test_errors_has_the_first_20_problems_and_error_count_has_them_all(player: TestClient) -> None:
    document = a_document()
    document["payload"]["town"]["travel_turns"] = {f"d{n}": "many" for n in range(25)}
    problem, body = refusals(player, document)
    assert len(problem["errors"]) == 20
    assert problem["error_count"] == body["error_count"] == 25
    assert body["errors"] == problem["errors"]
    assert [error["loc"] for error in problem["errors"]] == [["town", "travel_turns", f"d{n}"] for n in range(20)]


def test_a_long_message_and_a_long_name_in_loc_are_cut(player: TestClient) -> None:
    document = a_document()
    document["payload"]["town"]["travel_turns"] = {"d" * 500: "many"}
    levels(document)[0]["wandering"] = {"table": {"id": "t" * 400, "label": "T", "min_level": 1, "rows": []}}
    problem, _ = refusals(player, document)
    by_field = {error["loc"][1]: error for error in problem["errors"]}
    assert by_field["travel_turns"]["loc"][2] == "d" * 125 + "..."
    long_message = [error["msg"] for error in problem["errors"] if "tttt" in error["msg"]]
    assert long_message and all(len(msg) == 256 and msg.endswith("...") for msg in long_message)


def test_a_refusal_that_is_not_a_schema_problem_has_no_list(player: TestClient) -> None:
    unknown_monster = a_document()
    levels(unknown_monster)[0]["areas"][1]["encounter"] = {
        "monsters": [{"template_id": "no_such_monster", "count_fixed": 1}]
    }
    wrong_kind = a_document() | {"kind": "save"}
    for document in (unknown_monster, wrong_kind):
        problem, body = refusals(player, document)
        assert "errors" not in problem and "error_count" not in problem
        assert body["errors"] == [] and body["error_count"] == 0


def test_a_document_from_a_newer_osrlib_has_no_list(player: TestClient) -> None:
    document = a_document()
    document["schema_version"] += 1
    body = player.post("/v1/adventures/validate", json=document).json()
    assert (body["valid"], body["code"]) == (False, "version_unsupported")
    assert body["errors"] == [] and body["error_count"] == 0


def test_the_openapi_document_describes_the_list(client: TestClient) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    invalid = schemas["InvalidAdventure"]
    assert {"errors", "error_count"} <= set(invalid["required"])
    assert invalid["properties"]["errors"]["items"] == {"$ref": "#/components/schemas/FieldError"}
    assert "content_invalid" in schemas["Problem"]["properties"]["errors"]["description"]
