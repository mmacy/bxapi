import json
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bxapi.db import LAYOUT_VERSION, CampaignFields, Database, SessionFields, StorageFull, WriteConflict
from bxapi.errors import PROBLEM_MEDIA_TYPE, storage_full
from bxapi.openapi import build_openapi
from bxapi.settings import Settings

from .conftest import OTHER_KEY, PLAYER_KEY, REFEREE_KEY, problem_without_id
from .support.adventures import a_document
from .support.characters import FIGHTER
from .support.sessions import ok, problem, send, start, state

ME = "game"
ENVELOPE = {"schema_version": 4, "engine_version": "2.5.0"}


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode())


def _campaign(filler: str = "") -> CampaignFields:
    return {
        "name": "The long road",
        "info": {"runs": 1},
        "links": {"runs": {"1": "ses_1"}},
        "document": ENVELOPE | {"filler": filler},
    }


def _campaign_size(campaign: CampaignFields) -> int:
    return _size(campaign["info"]) + _size(campaign["links"]) + _size(campaign["document"])


def _session(filler: str = "") -> SessionFields:
    return {
        "name": "G",
        "adventure_id": None,
        "adventure_name": "B",
        "mode": "town",
        "clock_rounds": 0,
        "ruleset": {},
        "document": ENVELOPE | {"filler": filler},
    }


# The count


def test_the_count_follows_every_insert_update_and_delete() -> None:
    db = Database(":memory:")
    assert db.get_usage(ME) == 0
    scores = {"str": 12, "int": 9}
    db.insert_ability_roll(ME, scores=scores, seed=7, ability_score_method="3d6")
    expected = _size(scores)
    assert db.get_usage(ME) == expected

    sheet = {"name": "Hild", "notes": "x" * 500}
    character = db.insert_character(ME, name="Hild", class_id="fighter", level=1, max_hp=8, document=sheet)
    expected += _size(sheet)
    assert db.get_usage(ME) == expected

    info, document = {"name": "Barrow"}, {"payload": "y" * 300}
    adventure = db.insert_adventure(ME, name="Barrow", info=info, document=document)
    expected += _size(info) + _size(document)
    assert db.get_usage(ME) == expected

    first, second = ENVELOPE | {"log": []}, ENVELOPE | {"log": ["moved"] * 40}
    session = db.insert_session(
        ME,
        name="Game",
        adventure_id=None,
        adventure_name="Barrow",
        mode="town",
        clock_rounds=0,
        ruleset={},
        document=first,
    )
    expected += _size(first)
    assert db.get_usage(ME) == expected
    assert db.update_session(
        ME, session.id, expected_revision=0, document=second, mode="town", clock_rounds=1, revision=1, updated_at="t"
    )
    expected += _size(second) - _size(first)
    assert db.get_usage(ME) == expected
    assert db.rename_session(ME, session.id, "Another name")
    assert db.get_usage(ME) == expected

    save = db.insert_save(
        ME,
        session_id=session.id,
        adventure_id=None,
        adventure_name="Barrow",
        label=None,
        mode="town",
        clock_rounds=1,
        document=second,
    )
    expected += _size(second)
    assert db.get_usage(ME) == expected

    for delete, row_id, freed in (
        (db.delete_save, save.id, _size(second)),
        (db.delete_session, session.id, _size(second)),
        (db.delete_adventure, adventure.id, _size(info) + _size(document)),
        (db.delete_character, character.id, _size(sheet)),
    ):
        assert delete(ME, row_id)
        expected -= freed
        assert db.get_usage(ME) == expected
    assert expected == _size(scores)
    assert db.get_usage("other") == 0
    db.close()


def test_the_count_follows_every_write_of_a_campaign_and_a_setting() -> None:
    db = Database(":memory:")
    info, document = {"towns": ["alder"]}, ENVELOPE | {"kind": "setting"}
    setting = db.insert_setting(ME, name="The Grey Marsh", info=info, document=document)
    expected = _size(info) + _size(document)
    assert db.get_usage(ME) == expected
    assert db.delete_setting(ME, setting.id)
    assert db.get_usage(ME) == 0

    campaign = db.insert_campaign(ME, "cmp_1", osrlib_id="cmp_1", **_campaign())
    expected = _campaign_size(_campaign())
    assert db.get_usage(ME) == expected
    db.update_campaign(ME, campaign.id, expected_revision=0, needs_room=True, **_campaign("x" * 70))
    expected = _campaign_size(_campaign("x" * 70))
    assert db.get_usage(ME) == expected
    db.open_run(
        ME, campaign.id, expected_revision=1, run=1, session_id="ses_1", session=_session("y"), campaign=_campaign()
    )
    session_size = _size(_session("y")["document"])
    assert db.get_usage(ME) == _campaign_size(_campaign()) + session_size
    db.close_run(
        ME,
        campaign.id,
        expected_revision=2,
        run=1,
        session_id="ses_1",
        session_revision=0,
        campaign=_campaign("z" * 9),
    )
    assert db.get_usage(ME) == _campaign_size(_campaign("z" * 9)) + session_size
    assert db.delete_campaign(ME, campaign.id)
    assert db.get_usage(ME) == session_size
    # A promotion stores a campaign, and an attachment stores no document.
    db.promote_session(
        ME, "ses_1", expected_revision=0, opening_id=None, run=None, campaign_id="cmp_2", campaign=_campaign()
    )
    assert db.get_usage(ME) == _campaign_size(_campaign()) + session_size
    assert db.delete_campaign(ME, "cmp_2")
    db.insert_campaign(ME, "cmp_3", osrlib_id="cmp_1", **_campaign())
    used = db.get_usage(ME)
    db.attach_session(ME, "ses_1", expected_revision=0, campaign_id="cmp_3", campaign_revision=0, run=1)
    assert db.get_usage(ME) == used
    db.close()


def test_the_count_is_bytes_and_each_client_has_its_own() -> None:
    db = Database(":memory:")
    db.insert_character(ME, name="Æ", class_id="fighter", level=1, max_hp=8, document={"x": "\N{GRINNING FACE}"})
    db.insert_character("other", name="B", class_id="fighter", level=1, max_hp=8, document={})
    # The database writes JSON with every character outside ASCII as an escape.
    assert db.get_usage(ME) == len(b'{"x":"\\ud83d\\ude00"}')
    assert db.get_usage("other") == 2
    db.close()


def test_the_count_includes_a_stored_response_until_its_key_expires() -> None:
    db = Database(":memory:")
    assert db.claim_idempotency_key(ME, "roll", "f", now=1000, retention_seconds=100) is None
    assert db.get_usage(ME) == 0
    db.complete_idempotency_key(ME, "roll", status=200, body=b"x" * 64)
    assert db.get_usage(ME) == 64
    assert db.claim_idempotency_key(ME, "claimed-and-released", "f", now=1001, retention_seconds=100) is None
    db.release_idempotency_key(ME, "claimed-and-released")
    assert db.get_usage(ME) == 64
    assert db.claim_idempotency_key("other", "later", "f", now=1100, retention_seconds=100) is None
    assert db.get_usage(ME) == 0
    db.close()


def test_a_database_file_keeps_the_count_and_has_the_new_layout(tmp_path: Path) -> None:
    path = str(tmp_path / "bxapi.db")
    db = Database(path)
    db.insert_ability_roll(ME, scores={"str": 12}, seed=7, ability_score_method="3d6")
    db.close()
    again = Database(path)
    assert again.get_usage(ME) == len(b'{"str":12}')
    again.close()
    connection = sqlite3.connect(path)
    assert connection.execute("PRAGMA user_version").fetchone()[0] == LAYOUT_VERSION == 6
    triggers = connection.execute("SELECT count(*) FROM sqlite_schema WHERE type = 'trigger'").fetchone()[0]
    connection.close()
    assert triggers == 24


# The limit


def test_a_database_with_a_limit_refuses_each_write_at_the_limit() -> None:
    db = Database(":memory:", max_client_bytes=100)
    sheet = {"notes": "x" * 200}
    character = db.insert_character(ME, name="Hild", class_id="fighter", level=1, max_hp=8, document=sheet)
    used = db.get_usage(ME)
    assert used == _size(sheet) > 100
    session_fields: dict[str, Any] = {"adventure_id": None, "adventure_name": "B", "mode": "town", "clock_rounds": 0}
    writes: list[Callable[[], object]] = [
        lambda: db.require_room(ME),
        lambda: db.insert_ability_roll(ME, scores={}, seed=1, ability_score_method="3d6"),
        lambda: db.insert_character(ME, name="B", class_id="fighter", level=1, max_hp=8, document={}),
        lambda: db.insert_adventure(ME, name="B", info={}, document={}),
        lambda: db.insert_session(ME, name="G", ruleset={}, document=dict(ENVELOPE), **session_fields),
        lambda: db.insert_save(ME, session_id=None, label=None, document={}, **session_fields),
        lambda: db.claim_idempotency_key(ME, "new", "f", now=1000, retention_seconds=100),
    ]
    for write in writes:
        with pytest.raises(StorageFull) as refused:
            write()
        assert (refused.value.used_bytes, refused.value.max_bytes) == (used, 100)
    assert db.get_usage(ME) == used
    assert db.list_characters(ME, limit=10, offset=0).total == 1
    db.insert_character("other", name="B", class_id="fighter", level=1, max_hp=8, document={})
    assert db.delete_character(ME, character.id)
    for write in writes:
        write()
    db.close()


def test_a_full_client_can_finish_a_run_but_not_start_one() -> None:
    db = Database(":memory:", max_client_bytes=1_000)
    db.insert_campaign(ME, "cmp_1", osrlib_id="cmp_1", **_campaign())
    db.open_run(
        ME, "cmp_1", expected_revision=0, run=1, session_id="ses_1", session=_session(), campaign=_campaign("r")
    )
    db.insert_session(ME, **_session())
    db.insert_session(ME, campaign_id="cmp_1", campaign_run=2, **_session("x" * 1_000))
    lone = db.list_sessions(ME, limit=10, offset=0).items[1].id
    used = db.get_usage(ME)
    assert used > 1_000

    refused: list[Callable[[], object]] = [
        lambda: db.insert_setting(ME, name="M", info={}, document=dict(ENVELOPE)),
        lambda: db.insert_campaign(ME, "cmp_2", osrlib_id="cmp_2", **_campaign()),
        lambda: db.update_campaign(ME, "cmp_1", expected_revision=1, needs_room=True, **_campaign()),
        lambda: db.open_run(
            ME, "cmp_1", expected_revision=1, run=2, session_id="ses_2", session=_session(), campaign=_campaign()
        ),
        lambda: db.promote_session(
            ME, lone, expected_revision=0, opening_id=None, run=None, campaign_id="cmp_2", campaign=_campaign()
        ),
    ]
    for write in refused:
        with pytest.raises(StorageFull):
            write()
    assert (db.get_usage(ME), db.get_campaign_revision(ME, "cmp_1")) == (used, 1)
    assert db.get_session(ME, "ses_2") is None

    # A close and a change that needs no room succeed, even when the campaign grows.
    closed = _campaign("closed" * 50)
    assert db.close_run(
        ME, "cmp_1", expected_revision=1, run=1, session_id="ses_1", session_revision=0, campaign=closed
    )
    assert db.get_usage(ME) > used
    renamed = _campaign("renamed" * 50)
    assert db.update_campaign(ME, "cmp_1", expected_revision=2, needs_room=False, **renamed).revision == 3
    db.close()


STORES: dict[str, Callable[[Database, str], object]] = {
    "ability_roll": lambda db, _: db.insert_ability_roll(ME, scores={}, seed=1, ability_score_method="3d6"),
    "character": lambda db, _: db.insert_character(ME, name="B", class_id="fighter", level=1, max_hp=8, document={}),
    "adventure": lambda db, _: db.insert_adventure(ME, name="B", info={}, document={}),
    "setting": lambda db, _: db.insert_setting(ME, name="M", info={}, document=dict(ENVELOPE)),
    "session": lambda db, _: db.insert_session(ME, **_session()),
    "save": lambda db, session_id: db.insert_save(
        ME,
        session_id=session_id,
        adventure_id=None,
        adventure_name="B",
        label=None,
        mode="town",
        clock_rounds=0,
        document={},
    ),
    "command": lambda db, session_id: db.update_session(
        ME,
        session_id,
        expected_revision=0,
        document=dict(ENVELOPE),
        mode="town",
        clock_rounds=1,
        revision=1,
        updated_at="t",
    ),
}


@pytest.mark.parametrize("store", STORES.values(), ids=STORES)
def test_a_write_waits_for_another_process_before_it_checks_the_limit(
    tmp_path: Path, store: Callable[[Database, str], object]
) -> None:
    path = str(tmp_path / "bxapi.db")
    db = Database(path, max_client_bytes=500)
    session_id = db.insert_session(ME, **_session()).id
    other = sqlite3.connect(path, autocommit=True)
    other.execute("BEGIN IMMEDIATE")
    other.execute(
        "INSERT INTO characters (id, client, name, class_id, level, max_hp, document, created_at)"
        " VALUES ('chr_x', ?, 'F', 'fighter', 1, 8, ?, 't')",
        (ME, json.dumps("x" * 500)),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(store, db, session_id)
        # Time for the write to reach the lock. One that read the count first would then store its document.
        with pytest.raises(TimeoutError):
            waiting.result(timeout=0.3)
        other.execute("COMMIT")
        with pytest.raises(StorageFull):
            waiting.result(timeout=10)
    other.close()
    assert db.get_usage(ME) == _size(_session()["document"]) + _size("x" * 500)
    assert db.get_session_revision(ME, session_id) == 0
    db.close()


def test_a_full_client_learns_that_it_lost_before_it_learns_that_it_is_full() -> None:
    db = Database(":memory:", max_client_bytes=400)
    roll = db.insert_ability_roll(ME, scores={"str": 12}, seed=7, ability_score_method="3d6")
    fields: dict[str, Any] = {"name": "Hild", "class_id": "fighter", "level": 1, "max_hp": 8}
    assert db.insert_character_from_ability_roll(ME, roll.id, document={}, **fields) is not None
    session_id = db.insert_session(ME, **_session()).id
    update: dict[str, Any] = {"document": ENVELOPE | {"n": 1}, "mode": "town", "clock_rounds": 1, "updated_at": "t"}
    assert db.update_session(ME, session_id, expected_revision=0, revision=1, **update)
    db.insert_campaign(ME, "cmp_1", osrlib_id="cmp_1", **_campaign("x" * 400))
    assert db.get_usage(ME) > 400

    assert db.insert_character_from_ability_roll(ME, roll.id, document={}, **fields) is None
    assert not db.update_session(ME, session_id, expected_revision=0, revision=1, **update)
    with pytest.raises(WriteConflict):
        db.update_campaign(ME, "cmp_1", expected_revision=7, needs_room=True, **_campaign())
    db.close()


def test_an_open_counts_its_session_before_it_stores_the_campaign() -> None:
    db = Database(":memory:", max_client_bytes=600)
    db.insert_campaign(ME, "cmp_1", osrlib_id="cmp_1", **_campaign())

    def open_run(filler: str) -> None:
        db.open_run(
            ME, "cmp_1", expected_revision=0, run=1, session_id="ses_1", session=_session(filler), campaign=_campaign()
        )

    with pytest.raises(StorageFull):
        open_run("x" * 600)
    assert db.get_campaign_revision(ME, "cmp_1") == 0 and db.get_session(ME, "ses_1") is None
    open_run("x" * 100)
    assert db.get_campaign_revision(ME, "cmp_1") == 1
    db.close()


def test_a_full_client_cannot_use_an_ability_roll_or_write_a_session() -> None:
    db = Database(":memory:", max_client_bytes=150)
    roll = db.insert_ability_roll(ME, scores={"str": 12}, seed=7, ability_score_method="3d6")
    session = db.insert_session(
        ME,
        name="G",
        adventure_id=None,
        adventure_name="B",
        mode="town",
        clock_rounds=0,
        ruleset={},
        document=ENVELOPE | {"x": ""},
    )
    filler = db.insert_character(ME, name="F", class_id="fighter", level=1, max_hp=8, document={"x": "y" * 200})
    fields: dict[str, Any] = {"name": "Hild", "class_id": "fighter", "level": 1, "max_hp": 8, "document": {}}
    update: dict[str, Any] = {"mode": "town", "clock_rounds": 1, "revision": 1, "updated_at": "t"}
    with pytest.raises(StorageFull):
        db.insert_character_from_ability_roll(ME, roll.id, **fields)
    with pytest.raises(StorageFull):
        db.update_session(ME, session.id, expected_revision=0, document=dict(ENVELOPE), **update)
    unused = db.get_ability_roll(ME, roll.id)
    assert unused is not None and not unused.used
    assert db.get_session_revision(ME, session.id) == 0
    assert db.delete_character(ME, filler.id)
    assert db.insert_character_from_ability_roll(ME, roll.id, **fields) is not None
    assert db.update_session(ME, session.id, expected_revision=0, document=dict(ENVELOPE), **update)
    db.close()


def test_a_refused_claim_still_forgets_the_expired_keys() -> None:
    db = Database(":memory:", max_client_bytes=50)
    assert db.claim_idempotency_key(ME, "old", "f", now=1000, retention_seconds=100) is None
    db.complete_idempotency_key(ME, "old", status=200, body=b"x" * 80)
    earlier = db.claim_idempotency_key(ME, "old", "f", now=1050, retention_seconds=100)
    assert earlier is not None and earlier.status == 200
    with pytest.raises(StorageFull):
        db.claim_idempotency_key(ME, "new", "f", now=1050, retention_seconds=100)
    assert db.claim_idempotency_key(ME, "new", "f", now=1100, retention_seconds=100) is None
    assert db.get_usage(ME) == 0
    db.close()


# The server


@pytest.fixture
def small(keyed_settings: Settings) -> Settings:
    """Settings with three API keys and room for 20,000 bytes of documents for each client."""
    return keyed_settings.model_copy(update={"max_client_bytes": 20_000})


def _usage(client: TestClient) -> dict[str, Any]:
    return client.get("/v1/meta").json()["storage"]


def _fill(client: TestClient) -> dict[str, Any]:
    """Create characters until the server refuses one, and return the refusal's problem document."""
    for _ in range(100):
        response = client.post("/v1/characters", json=FIGHTER)
        if response.status_code != 201:
            assert response.status_code == 507, response.text
            assert response.headers["content-type"] == PROBLEM_MEDIA_TYPE
            return problem_without_id(response)
    raise AssertionError("the server never refused a character")


def test_meta_reports_the_count_and_the_limit(small: Settings, make_client: Callable[..., TestClient]) -> None:
    player = make_client(small, PLAYER_KEY)
    assert _usage(player) == {"used_bytes": 0, "max_bytes": 20_000}
    stored = player.post("/v1/characters", json=FIGHTER).json()
    used = _usage(player)["used_bytes"]
    assert 0 < used < 20_000
    assert _usage(make_client(small, REFEREE_KEY))["used_bytes"] == used
    assert _usage(make_client(small, OTHER_KEY))["used_bytes"] == 0
    assert player.delete(f"/v1/characters/{stored['id']}").status_code == 204
    assert _usage(player)["used_bytes"] == 0
    unlimited = make_client(small.model_copy(update={"max_client_bytes": 0, "database": ":memory:"}), PLAYER_KEY)
    assert _usage(unlimited) == {"used_bytes": 0, "max_bytes": None}


def test_a_client_at_the_limit_gets_507_until_it_deletes_something(
    small: Settings, make_client: Callable[..., TestClient]
) -> None:
    player = make_client(small, PLAYER_KEY)
    problem = _fill(player)
    used = _usage(player)["used_bytes"]
    assert used >= 20_000
    assert problem == storage_full(used, 20_000).problem().model_dump(mode="json")
    total = player.get("/v1/characters").json()["total"]

    assert player.post("/v1/ability-rolls").status_code == 507
    assert player.post("/v1/adventures", json=a_document()).status_code == 507
    assert player.post("/v1/adventures/validate", json=a_document()).status_code == 200
    assert player.get("/v1/characters").json()["total"] == total
    assert make_client(small, OTHER_KEY).post("/v1/characters", json=FIGHTER).status_code == 201

    newest = player.get("/v1/characters").json()["items"][0]["id"]
    assert player.delete(f"/v1/characters/{newest}").status_code == 204
    assert _usage(player)["used_bytes"] < 20_000
    assert player.post("/v1/characters", json=FIGHTER).status_code == 201


def test_a_full_client_can_still_read_rename_and_roll_without_a_key(
    small: Settings, make_client: Callable[..., TestClient]
) -> None:
    referee = make_client(small.model_copy(update={"max_client_bytes": 60_000}), REFEREE_KEY)
    session = start(referee)
    save = referee.post(f"/v1/sessions/{session['id']}/saves").json()
    _fill(referee)
    revision = referee.get(f"/v1/sessions/{session['id']}").json()["revision"]

    command = {"command_type": "enter_dungeon", "dungeon_id": "barrow"}
    refused = referee.post(f"/v1/sessions/{session['id']}/commands", json=command)
    assert (refused.status_code, refused.json()["code"]) == (507, "storage_full")
    assert referee.get(f"/v1/sessions/{session['id']}").json()["revision"] == revision
    assert referee.post(f"/v1/sessions/{session['id']}/saves").status_code == 507
    assert referee.post(f"/v1/saves/{save['id']}/restore").status_code == 507

    assert referee.get(f"/v1/sessions/{session['id']}/view").status_code == 200
    assert referee.patch(f"/v1/sessions/{session['id']}", json={"name": "Renamed"}).status_code == 200
    assert referee.patch(f"/v1/saves/{save['id']}", json={"label": "Kept"}).status_code == 200
    assert referee.post("/v1/dice/roll", json={"expression": "1d6"}).status_code == 200
    with_key = referee.post("/v1/dice/roll", json={"expression": "1d6"}, headers={"Idempotency-Key": "roll-1"})
    assert (with_key.status_code, with_key.json()["code"]) == (507, "storage_full")

    assert referee.delete(f"/v1/saves/{save['id']}").status_code == 204
    accepted = referee.post(f"/v1/sessions/{session['id']}/commands", json=command)
    assert (accepted.status_code, accepted.json()["revision"]) == (200, revision + 1)
    assert referee.post("/v1/dice/roll", json={"expression": "1d6"}, headers={"Idempotency-Key": "roll-1"}).is_success


def test_the_count_is_what_the_tables_store_after_play(small: Settings, make_client: Callable[..., TestClient]) -> None:
    referee = make_client(small.model_copy(update={"max_client_bytes": 10**9}), REFEREE_KEY)
    session = start(referee)
    referee.post(
        f"/v1/sessions/{session['id']}/commands", json={"command_type": "enter_dungeon", "dungeon_id": "barrow"}
    )
    referee.post(f"/v1/sessions/{session['id']}/saves", json={"label": "Before the door"})
    referee.post("/v1/characters", json=FIGHTER, headers={"Idempotency-Key": "create"})
    referee.post("/v1/ability-rolls")
    connection = sqlite3.connect(small.database)
    stored = sum(
        connection.execute(
            f"SELECT coalesce(sum(length(CAST({column} AS BLOB))), 0) FROM {table} WHERE client = ?", (ME,)
        ).fetchone()[0]
        for table, column in [
            ("ability_rolls", "scores"),
            ("characters", "document"),
            ("sessions", "document"),
            ("saves", "document"),
            ("idempotency_keys", "body"),
        ]
    )
    connection.close()
    assert _usage(referee)["used_bytes"] == stored > 10_000


def test_the_openapi_document_lists_507_on_every_operation_that_can_store_a_document() -> None:
    document = build_openapi()
    for path, item in document["paths"].items():
        for method, operation in item.items():
            listed = "507" in operation["responses"]
            stores = method == "post" or operation["operationId"] == "update_campaign_adventure"
            assert listed == (stores and path.startswith("/v1/")), (method, path)
    problem = document["components"]["schemas"]["Problem"]["properties"]
    assert {"used_bytes", "max_bytes"} <= set(problem)
    assert "BXAPI_MAX_CLIENT_BYTES" in document["info"]["description"]


def test_a_full_client_cannot_promote_either_way(small: Settings, make_client: Callable[..., TestClient]) -> None:
    referee = make_client(small.model_copy(update={"max_client_bytes": 60_000}), REFEREE_KEY)
    session = start(referee)["id"]
    assert send(referee, session, {"command_type": "leave_adventure"})["accepted"]
    _fill(referee)
    before = state(referee, session)
    for keep in ("party", "adventure"):
        response = referee.post(f"/v1/sessions/{session}/campaign", json={"name": "North", "keep": keep})
        problem(response, 507, "storage_full")
        assert state(referee, session) == before
        assert ok(referee.get("/v1/campaigns"))["total"] == 0
