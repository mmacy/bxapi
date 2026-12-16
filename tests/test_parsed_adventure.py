"""`GET /v1/adventures/{adventure_id}/parsed`: an adventure as the server's osrlib reads it.

The document route returns what the author uploaded, which lacks every field the author left to a default. The parsed
route returns osrlib's `Adventure`, the value a session's referee view returns as `adventure`.
"""

import copy
from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.character import party_to_document
from osrlib.crawl.adventure import Adventure
from osrlib.data import load_monsters
from osrlib.versioning import SCHEMA_VERSION, engine_version

from bxapi.adventures import adventure_document, builtin_adventures
from bxapi.db import Database
from bxapi.settings import Settings

from .support.adventures import BARROW_ID
from .support.characters import roll_characters
from .support.sessions import SEED, ok, problem, start

# A document with only the fields osrlib requires, so that every other field of the parsed adventure is a default.
SPARSE: dict[str, Any] = {
    "kind": "adventure",
    "schema_version": SCHEMA_VERSION,
    "engine_version": engine_version(),
    "payload": {
        "name": "The Old Well",
        "town": {"name": "Millbrook"},
        "dungeons": [
            {
                "id": "well",
                "name": "The Old Well",
                "levels": [
                    {
                        "number": 1,
                        "width": 2,
                        "height": 1,
                        "entrance": [0, 0],
                        "edges": {"1,0:west": {"kind": "open"}},
                        "areas": [{"id": "cistern", "cells": [[1, 0]]}],
                        "wandering": {
                            "table": {
                                "id": "well_shaft",
                                "label": "The well shaft",
                                "min_level": 1,
                                "rows": [
                                    {"roll": roll, "name": "Giant rats", "count_dice": "1d4"}
                                    | {"entry": {"kind": "monster", "monster_ids": ["giant_rat"]}}
                                    for roll in range(1, 21)
                                ],
                            }
                        },
                    }
                ],
            }
        ],
    },
}


def parsed(document: dict[str, Any]) -> dict[str, Any]:
    return Adventure.model_validate(document["payload"]).model_dump(mode="json")


def start_body(adventure_id: str) -> dict[str, Any]:
    return {"adventure_id": adventure_id, "party_document": party_to_document(roll_characters()), "seed": SEED}


def upload(client: TestClient, document: dict[str, Any]) -> str:
    return ok(client.post("/v1/adventures", json=document), 201)["id"]


def test_a_built_in_adventure_is_osrlibs_model(referee: TestClient) -> None:
    body = ok(referee.get(f"/v1/adventures/{BARROW_ID}/parsed"))
    assert body == builtin_adventures()[BARROW_ID].adventure.model_dump(mode="json")
    assert "payload" not in body and "kind" not in body


def test_the_parsed_adventure_has_the_defaults_the_document_leaves_out(referee: TestClient) -> None:
    adventure_id = upload(referee, SPARSE)
    stored = ok(referee.get(f"/v1/adventures/{adventure_id}/document"))
    assert stored == SPARSE
    body = ok(referee.get(f"/v1/adventures/{adventure_id}/parsed"))
    assert body == parsed(SPARSE)
    written = stored["payload"]["dungeons"][0]["levels"][0]
    level = body["dungeons"][0]["levels"][0]
    assert "name" not in written and level["name"] == ""
    assert "dice" not in written["wandering"]["table"] and level["wandering"]["table"]["dice"] == "1d20"
    assert "enabled" not in written["wandering"] and level["wandering"]["enabled"] is True
    assert "referee_sections" not in stored["payload"] and body["referee_sections"] == []
    assert "roster" not in stored["payload"] and body["roster"] == []


def test_the_parsed_adventure_is_the_referee_views_adventure(referee: TestClient) -> None:
    for adventure_id in (BARROW_ID, upload(referee, SPARSE)):
        session = start(referee, adventure_id=adventure_id)
        in_view = ok(referee.get(f"/v1/sessions/{session['id']}/referee-view"))["adventure"]
        assert ok(referee.get(f"/v1/adventures/{adventure_id}/parsed")) == in_view


def test_the_parsed_adventure_has_no_field_that_osrlib_ignores(referee: TestClient) -> None:
    document = copy.deepcopy(SPARSE)
    document["payload"]["motto"] = "Stay out"
    document["payload"]["town"]["mayor"] = "Odo"
    adventure_id = upload(referee, document)
    assert ok(referee.get(f"/v1/adventures/{adventure_id}/document")) == document
    body = ok(referee.get(f"/v1/adventures/{adventure_id}/parsed"))
    assert body == parsed(SPARSE)
    assert "motto" not in body and "mayor" not in body["town"]


def test_only_a_referee_reads_a_parsed_adventure(player: TestClient, referee: TestClient) -> None:
    adventure_id = upload(player, SPARSE)
    for target in (BARROW_ID, adventure_id):
        refused = player.get(f"/v1/adventures/{target}/parsed")
        problem(refused, 403, "referee_required")
        assert "cistern" not in refused.text and "burial" not in refused.text
        assert referee.get(f"/v1/adventures/{target}/parsed").status_code == 200


def test_a_parsed_adventure_has_no_license_link(referee: TestClient) -> None:
    # The document route has none either: an adventure is its author's text, and the catalog entries are elsewhere.
    for route in ("document", "parsed"):
        assert "link" not in referee.get(f"/v1/adventures/{BARROW_ID}/{route}").headers


def test_a_stored_document_that_osrlib_now_refuses_is_content_invalid(
    referee: TestClient, keyed_settings: Settings
) -> None:
    # A document can only get into the database past osrlib's checks, so write one there as an older osrlib would.
    document: dict[str, Any] = adventure_document(builtin_adventures()[BARROW_ID].adventure)
    payload: dict[str, Any] = copy.deepcopy(parsed(document))
    goblin = load_monsters().get("goblin").model_dump(mode="json")
    payload["monsters"] = [goblin | {"id": "barrow_goblin", "ac_ascending": goblin["ac_ascending"] + 1}]
    document = document | {"payload": payload}
    db = Database(keyed_settings.database)
    stored = db.insert_adventure("game", name="Older", info={}, document=document)
    db.close()
    assert ok(referee.get(f"/v1/adventures/{stored.id}/document")) == document
    refused = problem(referee.get(f"/v1/adventures/{stored.id}/parsed"), 422, "content_invalid")
    assert "ac_ascending" in refused["detail"]
    in_session = problem(referee.post("/v1/sessions", json=start_body(stored.id)), 422, "content_invalid")
    assert in_session["detail"] == refused["detail"]
