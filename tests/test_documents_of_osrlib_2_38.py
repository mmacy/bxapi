"""Rows that bxapi 0.25.1 wrote with osrlib 2.38.0, converted and read by this server.

`tests/data/layout_5.db.gz` is a file of that release, and `tests/data/build_layout_5.py` builds it. A conversion copies
each document as it is, and osrlib upgrades the document when the server reads it.
"""

import gzip
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.persistence import load_game, save_game
from osrlib.versioning import SCHEMA_VERSION

from bxapi.conversion import convert_database
from bxapi.settings import Settings
from tests.support.sessions import ok, problem, send

DATA = Path(__file__).parent / "data"
IDS: dict[str, str] = json.loads((DATA / "layout_5.json").read_text())["ids"]
"""The ids of the rows, by the names `build_layout_5.py` gives them."""

OLD_SCHEMA = 5
FINISH = {"command_type": "complete_quest", "quest_id": "the-idol"}


@pytest.fixture
def keyed_settings(keyed_settings: Settings, tmp_path: Path) -> Settings:
    """Settings whose database file is converted from the one that bxapi 0.25.1 wrote."""
    old = tmp_path / "layout_5.db"
    old.write_bytes(gzip.decompress((DATA / "layout_5.db.gz").read_bytes()))
    assert convert_database(str(old), keyed_settings.database) is not None
    return keyed_settings


def stored(settings: Settings, table: str, row_id: str) -> dict[str, Any]:
    connection = sqlite3.connect(settings.database)
    try:
        return json.loads(connection.execute(f"SELECT document FROM {table} WHERE id = ?", (row_id,)).fetchone()[0])
    finally:
        connection.close()


def test_the_file_has_documents_of_the_old_schema(keyed_settings: Settings) -> None:
    assert OLD_SCHEMA < SCHEMA_VERSION
    rows = {
        "characters": ["fighter"],
        "adventures": ["second_barrow", "reserved_adventure"],
        "sessions": ["on_the_second", "reserved_session"],
        "saves": ["in_the_second", "reserved_save"],
    }
    for table, names in rows.items():
        # An upload is stored as sent, and these came from the built-in barrow, which osrlib 2.24.0 wrote.
        engine = "2.24.0" if table == "adventures" else "2.38.0"
        for name in names:
            document = stored(keyed_settings, table, IDS[name])
            assert (document["schema_version"], document["engine_version"]) == (OLD_SCHEMA, engine), name


def test_an_old_session_reads_unchanged_and_plays_on(
    player: TestClient, referee: TestClient, keyed_settings: Settings
) -> None:
    session_id = IDS["on_the_second"]
    before = stored(keyed_settings, "sessions", session_id)
    assert ok(player.get(f"/v1/sessions/{session_id}"))["schema_version"] == OLD_SCHEMA
    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view["mode"] == "exploring" and [member["name"] for member in view["party"]] == ["Hild"]
    ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))
    assert ok(player.get(f"/v1/sessions/{session_id}/events"))["events"]
    # Reading writes nothing. The next accepted command stores the session in the new schema.
    assert stored(keyed_settings, "sessions", session_id) == before
    assert send(player, session_id, {"command_type": "move_party", "direction": "west"})["accepted"]
    assert stored(keyed_settings, "sessions", session_id)["schema_version"] == SCHEMA_VERSION
    assert ok(player.get(f"/v1/sessions/{session_id}"))["schema_version"] == SCHEMA_VERSION


def test_an_old_session_is_won_when_its_last_quest_is_complete(referee: TestClient) -> None:
    # Under osrlib 3, a new document's quest wins the adventure on the party's return to town instead.
    outcome = send(referee, IDS["on_the_second"], FINISH)
    assert (outcome["accepted"], outcome["mode"], outcome["ended"]) == (True, "victory", True)


def test_an_old_save_downloads_as_stored_restores_and_imports(
    player: TestClient, referee: TestClient, keyed_settings: Settings
) -> None:
    document = ok(referee.get(f"/v1/saves/{IDS['in_the_second']}/document"))
    assert document == stored(keyed_settings, "saves", IDS["in_the_second"])
    imported = ok(referee.post("/v1/saves/import", json=document), 201)["id"]
    for save_id in (IDS["in_the_second"], imported):
        restored = ok(referee.post(f"/v1/saves/{save_id}/restore"), 201)
        assert (restored["mode"], restored["schema_version"]) == ("exploring", SCHEMA_VERSION)
        assert send(referee, restored["id"], FINISH)["mode"] == "victory"


def test_an_old_adventure_keeps_its_ending(player: TestClient, referee: TestClient) -> None:
    adventure_id = IDS["second_barrow"]
    assert ok(player.get(f"/v1/adventures/{adventure_id}"))["name"] == "The second barrow"
    document = ok(referee.get(f"/v1/adventures/{adventure_id}/document"))
    assert document["schema_version"] == OLD_SCHEMA and "wins_on" not in document["payload"]["quests"][0]
    parsed = ok(referee.get(f"/v1/adventures/{adventure_id}/parsed"))
    assert parsed["quests"][0]["wins_on"] == "completion"

    body = {"adventure_id": adventure_id, "character_ids": [IDS["fighter"]], "seed": 1}
    session_id = ok(referee.post("/v1/sessions", json=body), 201)["id"]
    assert send(referee, session_id, {"command_type": "enter_dungeon", "dungeon_id": "barrow"})["accepted"]
    assert send(referee, session_id, FINISH)["mode"] == "victory"

    # The same payload under the new schema version wins on the party's return.
    renewed = ok(referee.post("/v1/adventures", json=document | {"schema_version": SCHEMA_VERSION}), 201)
    parsed = ok(referee.get(f"/v1/adventures/{renewed['id']}/parsed"))
    assert parsed["quests"][0]["wins_on"] == "return"


def test_an_old_character_reads_and_renames(player: TestClient) -> None:
    path = f"/v1/characters/{IDS['fighter']}"
    assert ok(player.get(path))["name"] == "Hild"
    assert ok(player.patch(path, json={"name": "Hilde"}))["name"] == "Hilde"
    assert ok(player.get(path))["character"]["name"] == "Hilde"


def test_an_old_game_with_a_reserved_id_plays_on_and_its_saves_restore_and_import(
    player: TestClient, referee: TestClient
) -> None:
    # osrlib 3 reserves ids of the form @<key>/<id> in a new adventure, and still loads an older save that has one.
    session_id = IDS["reserved_session"]
    west = {"command_type": "move_party", "direction": "west"}
    assert send(player, session_id, west)["accepted"]
    later = ok(player.post(f"/v1/sessions/{session_id}/saves", json={}), 201)["id"]
    for save_id in (IDS["reserved_save"], later):
        document = ok(referee.get(f"/v1/saves/{save_id}/document"))
        assert "@mines/shrine" in json.dumps(document)
        imported = ok(referee.post("/v1/saves/import", json=document), 201)["id"]
        for stored_id in (save_id, imported):
            restored = ok(player.post(f"/v1/saves/{stored_id}/restore"), 201)["id"]
            assert send(player, restored, {"command_type": "rest", "kind": "turn"})["accepted"]


def test_the_text_of_an_old_adventure_does_not_decide_whether_its_save_loads(
    referee: TestClient, keyed_settings: Settings
) -> None:
    # The server checks a copy with an unused character in each reserved id, so it needs one whatever the text has.
    old = stored(keyed_settings, "saves", IDS["reserved_save"])
    old["payload"]["adventure"]["description"] = "~^|" + "".join(map(chr, range(0xA1, 0x2000)))
    renewed = save_game(load_game(old))
    assert (old["schema_version"], renewed["schema_version"]) == (OLD_SCHEMA, SCHEMA_VERSION)
    for document in (old, renewed):
        imported = ok(referee.post("/v1/saves/import", json=document), 201)["id"]
        ok(referee.post(f"/v1/saves/{imported}/restore"), 201)
        # The text excuses no other problem.
        document["payload"]["adventure"]["quests"] *= 2
        refused = problem(referee.post("/v1/saves/import", json=document), 422, "content_invalid")
        assert "not unique" in refused["detail"]


def test_an_adventure_with_a_reserved_id_is_refused_and_only_a_referee_learns_the_id(
    player: TestClient, referee: TestClient
) -> None:
    adventure_id = IDS["reserved_adventure"]
    refused = problem(referee.get(f"/v1/adventures/{adventure_id}/parsed"), 422, "content_invalid")
    assert "@mines/shrine" in refused["detail"]
    party = {"adventure_id": adventure_id, "character_ids": [IDS["fighter"]]}
    requests: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", "/v1/sessions", party),
        ("POST", "/v1/characters/generate-party", party),
        ("GET", f"/v1/adventures/{adventure_id}/review", None),
    ]
    for method, path, body in requests:
        assert "@mines/shrine" in problem(referee.request(method, path, json=body), 422, "content_invalid")["detail"]
        shown = player.request(method, path, json=body)
        detail = problem(shown, 422, "content_invalid")["detail"]
        assert detail == "The server can't use the stored content. Ask the referee to check it."
        assert "shrine" not in shown.text and not {"errors", "rejections"} & set(shown.json())
    document = ok(referee.get(f"/v1/adventures/{adventure_id}/document"))
    refused = problem(referee.post("/v1/adventures", json=document), 422, "content_invalid")
    assert "@mines/shrine" in refused["detail"]
