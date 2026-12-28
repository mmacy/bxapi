import contextlib
import dataclasses
import json
import multiprocessing
import re
import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from osrlib.crawl.adventure import validate_setting
from osrlib.errors import ContentValidationError
from osrlib.persistence import load_setting, save_setting

from bxapi.app import create_app
from bxapi.db import (
    LAYOUT_VERSION,
    SQLITE_INTEGER_MAX,
    SQLITE_INTEGER_MIN,
    CampaignFields,
    Database,
    DatabaseOpenError,
    JsonObject,
    SessionFields,
    SessionInCampaign,
    SessionOwner,
    SessionRow,
    WriteConflict,
    fits_integer_column,
    utc_now,
)
from bxapi.ids import new_id
from bxapi.settings import Settings

from .conftest import LOCAL_URL
from .support.adventures import MARSH

ME = "game"
OTHER = "other"


def _document(n: int = 0, *, schema_version: int = 4, engine_version: str = "2.4.0") -> dict[str, Any]:
    return {"kind": "save", "schema_version": schema_version, "engine_version": engine_version, "payload": {"n": n}}


def _session(db: Database, client: str = ME, *, mode: str = "town", name: str = "Run") -> str:
    row = db.insert_session(
        client,
        name=name,
        adventure_id="builtin-keep",
        adventure_name="The Keep",
        mode=mode,
        clock_rounds=0,
        ruleset={},
        document=_document(),
    )
    return row.id


def _advance(db: Database, client: str, session_id: str, expected: int) -> bool:
    return db.update_session(
        client,
        session_id,
        expected_revision=expected,
        document=_document(expected + 1),
        mode="dungeon",
        clock_rounds=10 * (expected + 1),
        revision=expected + 1,
        updated_at=utc_now(),
    )


_start: Any = None


def _set_start(barrier: Any) -> None:
    global _start
    _start = barrier


def _increment_until_done(path: str, session_id: str, attempts: int) -> int:
    """Read the revision and try to advance it, `attempts` times. Return how many writes won.

    A write that waits longer than the busy timeout for the write lock counts as a write that lost.
    SQLite's busy handler sleeps up to 100 ms between tries, so on a machine with slow commits a
    writer that has waited a while can lose the lock to the other processes for 5 seconds. The
    caller's check that the revision equals the number of wins still fails if such a write changed
    the row. Only the plain `SQLITE_BUSY` code counts as a loss. An extended code such as
    `SQLITE_BUSY_SNAPSHOT`, which SQLite returns without waiting, fails the test.
    """
    db = Database(path)
    won = 0
    _start.wait()
    for _ in range(attempts):
        revision = db.get_session_revision(ME, session_id)
        assert revision is not None
        try:
            won += _advance(db, ME, session_id, revision)
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
    db.close()
    return won


def _open_and_close(path: str) -> str:
    """Wait for the other processes, open a database on `path`, and return what went wrong, if anything."""
    _start.wait()
    try:
        Database(path).close()
    except Exception as error:
        return repr(error)
    return ""


@pytest.fixture(params=["memory", "file"])
def db(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Database]:
    database = Database(":memory:" if request.param == "memory" else str(tmp_path / "bxapi.db"))
    yield database
    database.close()


@pytest.fixture
def path(tmp_path: Path) -> str:
    return str(tmp_path / "shared.db")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Set the time that `utc_now` returns in `bxapi.db`."""

    def _set(stamp: str) -> None:
        monkeypatch.setattr("bxapi.db.utc_now", lambda: stamp)

    return _set


def test_utc_now_is_rfc3339_with_whole_seconds() -> None:
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", utc_now())


CHARACTER = {"name": "Hild", "class_id": "fighter", "level": 1, "max_hp": 8, "document": {"kind": "character"}}


def test_ability_roll_round_trip_and_client_filter(db: Database) -> None:
    roll = db.insert_ability_roll(ME, scores={"str": 9, "dex": 14}, seed=2**53 - 1, ability_score_method="3d6")
    assert roll.id.startswith("rol_")
    assert db.get_ability_roll(ME, roll.id) == roll
    assert db.get_ability_roll(OTHER, roll.id) is None
    assert db.get_ability_roll(ME, "rol_missing") is None


def test_a_character_from_a_roll_marks_the_roll_used_once(db: Database) -> None:
    roll = db.insert_ability_roll(ME, scores={"str": 9, "dex": 14}, seed=1, ability_score_method="3d6")

    assert db.insert_character_from_ability_roll(OTHER, roll.id, **CHARACTER) is None
    assert db.get_ability_roll(ME, roll.id) == roll
    assert db.list_characters(OTHER, limit=10, offset=0).total == 0

    row = db.insert_character_from_ability_roll(ME, roll.id, **CHARACTER)
    assert row is not None and row.id.startswith("chr_")
    assert db.get_character(ME, row.id) == row
    stored = db.get_ability_roll(ME, roll.id)
    assert stored is not None and stored.used
    assert stored.scores == {"str": 9, "dex": 14}

    assert db.insert_character_from_ability_roll(ME, roll.id, **CHARACTER) is None
    assert db.insert_character_from_ability_roll(ME, "rol_missing", **CHARACTER) is None
    assert db.list_characters(ME, limit=10, offset=0).total == 1


def test_a_failed_insert_leaves_the_roll_unused(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    roll = db.insert_ability_roll(ME, scores={}, seed=1, ability_score_method="3d6")
    existing = db.insert_character(ME, **CHARACTER)
    # A repeated id breaks the UNIQUE constraint after the roll is marked, inside the transaction.
    monkeypatch.setattr("bxapi.db.new_id", lambda prefix: existing.id)
    with pytest.raises(sqlite3.IntegrityError):
        db.insert_character_from_ability_roll(ME, roll.id, **CHARACTER)
    stored = db.get_ability_roll(ME, roll.id)
    assert stored is not None and not stored.used
    assert db.list_characters(ME, limit=10, offset=0).total == 1


def test_one_thread_creates_a_character_from_a_roll(db: Database) -> None:
    roll = db.insert_ability_roll(ME, scores={}, seed=1, ability_score_method="3d6")
    threads = 32
    barrier = threading.Barrier(threads)

    def create() -> bool:
        barrier.wait()
        return db.insert_character_from_ability_roll(ME, roll.id, **CHARACTER) is not None

    with ThreadPoolExecutor(threads) as pool:
        results = list(pool.map(lambda _: create(), range(threads)))
    assert results.count(True) == 1
    assert db.list_characters(ME, limit=50, offset=0).total == 1


def test_one_thread_creates_a_character_from_a_roll_across_two_databases(path: str) -> None:
    first, second = Database(path), Database(path)
    roll = first.insert_ability_roll(ME, scores={}, seed=1, ability_score_method="3d6")
    threads = 32
    barrier = threading.Barrier(threads)

    def create(index: int) -> bool:
        barrier.wait()
        database = first if index % 2 else second
        return database.insert_character_from_ability_roll(ME, roll.id, **CHARACTER) is not None

    with ThreadPoolExecutor(threads) as pool:
        results = list(pool.map(create, range(threads)))
    assert results.count(True) == 1
    assert first.list_characters(ME, limit=50, offset=0).total == 1
    first.close()
    second.close()


def test_character_round_trip_and_client_filter(db: Database) -> None:
    document = {"kind": "character", "payload": {"name": "Brother Aldric"}}
    row = db.insert_character(ME, name="Brother Aldric", class_id="cleric", level=1, max_hp=5, document=document)
    assert row.id.startswith("chr_")
    assert db.get_character(ME, row.id) == row
    assert db.get_character(OTHER, row.id) is None
    assert db.list_characters(OTHER, limit=50, offset=0).total == 0

    summary = db.list_characters(ME, limit=50, offset=0)
    assert summary.total == 1
    assert summary.items[0].name == "Brother Aldric"
    assert not hasattr(summary.items[0], "document")

    assert not db.delete_character(OTHER, row.id)
    assert db.get_character(ME, row.id) is not None
    assert db.delete_character(ME, row.id)
    assert db.get_character(ME, row.id) is None
    assert not db.delete_character(ME, row.id)


def test_adventure_round_trip_and_client_filter(db: Database) -> None:
    info = {"town": "Startingdale", "dungeons": [{"id": "d1", "levels": 2}]}
    document = {"kind": "adventure", "payload": {"secret": "the map"}}
    row = db.insert_adventure(ME, name="The Cold Vein", info=info, document=document)
    assert row.id.startswith("adv_")
    assert db.get_adventure(ME, row.id) == row
    assert row.info == info
    assert db.get_adventure_document(ME, row.id) == document

    assert db.get_adventure(OTHER, row.id) is None
    assert db.get_adventure_document(OTHER, row.id) is None
    assert db.list_adventures(OTHER, limit=50, offset=0).total == 0
    assert db.list_adventures(ME, limit=50, offset=0).items == [row]

    assert not db.delete_adventure(OTHER, row.id)
    assert db.delete_adventure(ME, row.id)
    assert db.get_adventure(ME, row.id) is None
    assert db.get_adventure_document(ME, row.id) is None


def test_session_round_trip_and_client_filter(db: Database) -> None:
    session_id = _session(db)
    row = db.get_session(ME, session_id)
    assert row is not None
    assert row.id.startswith("ses_")
    assert (row.revision, row.mode, row.schema_version, row.engine_version) == (0, "town", 4, "2.4.0")
    assert row.created_at == row.updated_at
    assert not hasattr(row, "document")

    full = db.get_session_with_document(ME, session_id)
    assert full is not None and full.document == _document()
    assert db.get_session_revision(ME, session_id) == 0

    assert db.get_session(OTHER, session_id) is None
    assert db.get_session_with_document(OTHER, session_id) is None
    assert db.get_session_revision(OTHER, session_id) is None
    assert db.list_sessions(OTHER, limit=50, offset=0).total == 0
    assert db.list_sessions(ME, limit=50, offset=0).items == [row]


def test_rename_session_filters_on_client(db: Database) -> None:
    session_id = _session(db)
    assert not db.rename_session(OTHER, session_id, "Stolen")
    assert db.rename_session(ME, session_id, "Second try")
    row = db.get_session(ME, session_id)
    assert row is not None
    assert (row.name, row.revision) == ("Second try", 0)
    assert not db.rename_session(ME, "ses_missing", "Nobody")


def test_update_session_writes_only_at_the_expected_revision(db: Database, clock: Callable[[str], None]) -> None:
    clock("2026-11-20T10:00:00Z")
    session_id = _session(db)
    newer = _document(1, schema_version=5, engine_version="2.5.0")

    def write(client: str, expected: int) -> bool:
        return db.update_session(
            client,
            session_id,
            expected_revision=expected,
            document=newer,
            mode="dungeon",
            clock_rounds=12,
            revision=expected + 1,
            updated_at="2026-11-20T10:05:00Z",
        )

    assert not write(OTHER, 0)
    assert not write(ME, 3)
    unchanged = db.get_session_with_document(ME, session_id)
    assert unchanged is not None and (unchanged.revision, unchanged.document) == (0, _document())

    assert write(ME, 0)
    row = db.get_session_with_document(ME, session_id)
    assert row is not None
    assert (row.revision, row.mode, row.clock_rounds) == (1, "dungeon", 12)
    assert (row.schema_version, row.engine_version) == (5, "2.5.0")
    assert (row.created_at, row.updated_at) == ("2026-11-20T10:00:00Z", "2026-11-20T10:05:00Z")
    assert row.document == newer

    assert not write(ME, 0)
    assert db.get_session_revision(ME, session_id) == 1


def test_update_session_from_two_databases_on_one_file(path: str) -> None:
    first, second = Database(path), Database(path)
    session_id = _session(first)
    assert first.get_session_revision(ME, session_id) == 0
    assert second.get_session_revision(ME, session_id) == 0

    assert _advance(first, ME, session_id, 0)
    assert not _advance(second, ME, session_id, 0)
    assert second.get_session_revision(ME, session_id) == 1
    assert _advance(second, ME, session_id, 1)
    assert first.get_session_revision(ME, session_id) == 2
    first.close()
    second.close()


def test_one_writer_wins_each_revision_across_threads_and_databases(path: str) -> None:
    first, second = Database(path), Database(path)
    session_id = _session(first)
    threads = 16
    barrier = threading.Barrier(threads)

    def write(index: int) -> bool:
        barrier.wait()
        return _advance(first if index % 2 else second, ME, session_id, 0)

    with ThreadPoolExecutor(threads) as pool:
        results = list(pool.map(write, range(threads)))
    assert results.count(True) == 1
    assert second.get_session_revision(ME, session_id) == 1
    first.close()
    second.close()


def test_no_write_is_lost_across_processes(path: str) -> None:
    db = Database(path)
    session_id = _session(db)
    processes, attempts = 4, 300
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(processes)
    with ProcessPoolExecutor(processes, mp_context=context, initializer=_set_start, initargs=(start,)) as pool:
        futures = [pool.submit(_increment_until_done, path, session_id, attempts) for _ in range(processes)]
        won = sum(future.result() for future in futures)
    row = db.get_session_with_document(ME, session_id)
    assert row is not None
    assert 0 < won < processes * attempts
    assert row.revision == won
    assert row.document == _document(won)
    db.close()


def test_delete_session_filters_on_client_and_leaves_saves(db: Database) -> None:
    session_id = _session(db)
    save = db.insert_save(
        ME,
        session_id=session_id,
        adventure_id="builtin-keep",
        adventure_name="The Keep",
        label=None,
        mode="town",
        clock_rounds=0,
        document={},
    )
    assert not db.delete_session(OTHER, session_id)
    assert db.get_session(ME, session_id) is not None
    assert db.delete_session(ME, session_id)
    assert db.get_session(ME, session_id) is None
    assert not db.delete_session(ME, session_id)
    assert db.get_save(ME, save.id) == save


def test_save_round_trip_and_client_filter(db: Database) -> None:
    document = _document(7)
    row = db.insert_save(
        ME,
        session_id="ses_gone",
        adventure_id="adv_gone",
        adventure_name="The Keep",
        label="Before the stairs",
        mode="dungeon",
        clock_rounds=30,
        document=document,
    )
    assert row.id.startswith("sav_")
    assert db.get_save(ME, row.id) == row
    assert db.get_save_document(ME, row.id) == document
    assert row.adventure_id == "adv_gone"
    imported = db.insert_save(
        ME,
        session_id=None,
        adventure_id=None,
        adventure_name="The Keep",
        label=None,
        mode="town",
        clock_rounds=0,
        document=document,
    )
    assert db.get_save(ME, imported.id) == imported
    assert imported.adventure_id is None

    assert db.get_save(OTHER, row.id) is None
    assert db.get_save_document(OTHER, row.id) is None
    assert db.list_saves(OTHER, limit=50, offset=0).total == 0

    assert not db.update_save_label(OTHER, row.id, "Mine now")
    assert db.update_save_label(ME, row.id, "At the stairs")
    stored = db.get_save(ME, row.id)
    assert stored is not None and stored.label == "At the stairs"
    assert db.update_save_label(ME, row.id, None)
    stored = db.get_save(ME, row.id)
    assert stored is not None and stored.label is None

    assert not db.delete_save(OTHER, row.id)
    assert db.delete_save(ME, row.id)
    assert db.get_save(ME, row.id) is None
    assert db.get_save_document(ME, row.id) is None
    assert not db.delete_save(ME, row.id)


def test_pages_are_newest_first_with_totals(db: Database) -> None:
    ids = [
        db.insert_character(ME, name=f"c{n}", class_id="fighter", level=1, max_hp=8, document={}).id for n in range(5)
    ]
    db.insert_character(OTHER, name="theirs", class_id="thief", level=1, max_hp=4, document={})

    pages = [db.list_characters(ME, limit=2, offset=offset) for offset in (0, 2, 4, 6)]
    assert [page.total for page in pages] == [5, 5, 5, 5]
    assert [[row.id for row in page.items] for page in pages] == [ids[4:2:-1], ids[2:0:-1], ids[0:1], []]


def test_rows_with_the_same_second_are_in_reverse_insert_order(db: Database, clock: Callable[[str], None]) -> None:
    clock("2026-11-20T12:00:00Z")
    ids = [_session(db, name=f"s{n}") for n in range(4)]
    listed = [row.id for row in db.list_sessions(ME, limit=50, offset=0).items]
    assert listed == ids[::-1]
    assert [row.id for row in db.list_sessions(ME, limit=50, offset=0).items] == listed


def test_created_at_orders_before_insert_order(db: Database, clock: Callable[[str], None]) -> None:
    clock("2026-11-20T12:00:05Z")
    later = db.insert_adventure(ME, name="later", info={}, document={})
    clock("2026-11-20T12:00:01Z")
    earlier = db.insert_adventure(ME, name="earlier", info={}, document={})
    assert db.list_adventures(ME, limit=50, offset=0).items == [later, earlier]


def test_session_pages_filter_on_mode(db: Database) -> None:
    town = [_session(db, mode="town") for _ in range(3)]
    dungeon = [_session(db, mode="dungeon") for _ in range(2)]
    _session(db, OTHER, mode="town")

    page = db.list_sessions(ME, limit=2, offset=0, mode="town")
    assert page.total == 3
    assert [row.id for row in page.items] == town[:0:-1]
    assert [row.id for row in db.list_sessions(ME, limit=50, offset=0, mode="dungeon").items] == dungeon[::-1]
    assert db.list_sessions(ME, limit=50, offset=0).total == 5
    assert db.list_sessions(ME, limit=50, offset=0, mode="victory").total == 0


def test_save_pages_filter_on_session(db: Database) -> None:
    def save(client: str, session_id: str | None) -> str:
        return db.insert_save(
            client,
            session_id=session_id,
            adventure_id=None,
            adventure_name="a",
            label=None,
            mode="town",
            clock_rounds=0,
            document={},
        ).id

    first = [save(ME, "ses_a") for _ in range(3)]
    save(ME, "ses_b")
    save(ME, None)
    save(OTHER, "ses_a")

    page = db.list_saves(ME, limit=2, offset=1, session_id="ses_a")
    assert page.total == 3
    assert [row.id for row in page.items] == first[1::-1]
    assert db.list_saves(ME, limit=50, offset=0).total == 5


def test_memory_database_is_shared_across_threads() -> None:
    db = Database(":memory:")
    with ThreadPoolExecutor(8) as pool:
        ids = list(
            pool.map(lambda _: db.insert_ability_roll(ME, scores={}, seed=1, ability_score_method="3d6").id, range(40))
        )
    assert all(db.get_ability_roll(ME, roll_id) is not None for roll_id in ids)

    roll = db.insert_ability_roll(ME, scores={"strength": 3}, seed=1, ability_score_method="3d6")
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(db.get_ability_roll, ME, roll.id).result() == roll
    db.close()


def test_two_databases_on_one_file_see_each_other(path: str) -> None:
    first, second = Database(path), Database(path)
    row = first.insert_character(ME, name="Shared", class_id="elf", level=1, max_hp=6, document={"n": 1})
    assert second.get_character(ME, row.id) == row
    assert second.delete_character(ME, row.id)
    assert first.get_character(ME, row.id) is None
    first.close()
    second.close()


def test_reopening_a_file_keeps_its_rows(path: str) -> None:
    db = Database(path)
    session_id = _session(db)
    db.close()
    reopened = Database(path)
    assert reopened.get_session_revision(ME, session_id) == 0
    reopened.close()


def test_closed_database_refuses_queries() -> None:
    db = Database(":memory:")
    db.close()
    with pytest.raises(sqlite3.ProgrammingError):
        db.get_session(ME, "ses_x")


def test_app_opens_the_database_and_closes_it_at_shutdown(settings: Settings) -> None:
    app = create_app(settings)
    db = app.state.db
    assert isinstance(db, Database)
    session_id = _session(db)
    with TestClient(app, base_url=LOCAL_URL) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/v1/meta").status_code == 200
        assert db.get_session_revision(ME, session_id) == 0
    with pytest.raises(sqlite3.ProgrammingError):
        db.get_session(ME, session_id)


def test_app_database_works_without_entering_the_client(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"database": ":memory:"}))
    TestClient(app).get("/health")
    assert app.state.db.insert_ability_roll(ME, scores={}, seed=1, ability_score_method="3d6").id.startswith("rol_")
    app.state.db.close()


def test_a_new_file_gets_the_layout_version(path: str) -> None:
    Database(path).close()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == LAYOUT_VERSION


def test_a_file_with_another_layout_version_is_refused(path: str) -> None:
    Database(path).close()
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version = {LAYOUT_VERSION + 1}")
    with pytest.raises(DatabaseOpenError) as refused:
        Database(path)
    message = str(refused.value)
    assert path in message
    assert f"version {LAYOUT_VERSION + 1}" in message and f"version {LAYOUT_VERSION}." in message


def test_a_file_with_tables_and_no_version_is_refused(path: str) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE notes (body TEXT)")
    with pytest.raises(DatabaseOpenError, match="version 0"):
        Database(path)


def test_an_empty_file_gets_the_tables(path: str) -> None:
    Path(path).touch()
    db = Database(path)
    assert db.get_session_revision(ME, _session(db)) == 0
    db.close()


@pytest.mark.parametrize("make", ["missing directory", "not a database"])
def test_an_unusable_path_is_refused_with_the_path(tmp_path: Path, make: str) -> None:
    if make == "missing directory":
        target = tmp_path / "missing" / "bxapi.db"
    else:
        target = tmp_path / "notes.txt"
        target.write_text("These are not the tables you are looking for. " * 100)
    with pytest.raises(DatabaseOpenError) as refused:
        Database(str(target))
    assert str(target) in str(refused.value)


def test_the_database_files_are_private(path: str) -> None:
    db = Database(path)
    _session(db)
    for suffix in ("", "-wal", "-shm"):
        mode = stat.S_IMODE(Path(path + suffix).stat().st_mode)
        assert mode == 0o600, f"{path + suffix} has mode {mode:o}"
    db.close()


def test_processes_that_open_a_new_file_together_all_succeed(tmp_path: Path) -> None:
    processes, rounds = 4, 30
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(processes)
    with ProcessPoolExecutor(processes, mp_context=context, initializer=_set_start, initargs=(start,)) as pool:
        for round_number in range(rounds):
            path = str(tmp_path / f"new-{round_number}.db")
            failures = [problem for problem in pool.map(_open_and_close, [path] * processes) if problem]
            assert not failures, f"round {round_number}: {failures[0]}"
            db = Database(path)
            assert db.get_session_revision(ME, _session(db)) == 0
            db.close()


def test_a_session_with_no_adventure_id_stores_null(db: Database) -> None:
    row = db.insert_session(
        ME,
        name="Imported",
        adventure_id=None,
        adventure_name="The Keep",
        mode="town",
        clock_rounds=0,
        ruleset={},
        document=_document(0),
    )
    assert row.adventure_id is None
    assert db.get_session(ME, row.id) == row


def test_the_integer_range_of_a_column() -> None:
    assert fits_integer_column(SQLITE_INTEGER_MAX) and fits_integer_column(SQLITE_INTEGER_MIN)
    assert not fits_integer_column(SQLITE_INTEGER_MAX + 1)
    assert not fits_integer_column(SQLITE_INTEGER_MIN - 1)


# Campaigns, settings, and the sessions of a campaign


def _campaign(n: int = 0, *, name: str = "The long road", **links: Any) -> CampaignFields:
    return {
        "name": name,
        "info": {"name": name, "n": n},
        "links": {"adventures": {}, "runs": links},
        "document": {"kind": "campaign", "schema_version": 6, "engine_version": "3.2.0", "payload": {"n": n}},
    }


def _setting_document() -> JsonObject:
    assert MARSH.setting is not None
    return dict(save_setting(MARSH.setting))


def _size(document: JsonObject) -> int:
    return len(json.dumps(document, separators=(",", ":")))


def _run_session(n: int = 0) -> SessionFields:
    return {
        "name": "Run",
        "adventure_id": None,
        "adventure_name": "The Keep",
        "mode": "town",
        "clock_rounds": 0,
        "ruleset": {"ascending_ac": True},
        "document": _document(n),
    }


def _insert_campaign(db: Database, client: str = ME, *, osrlib_id: str | None = None, name: str = "Road") -> str:
    campaign_id = new_id("cmp")
    return db.insert_campaign(client, campaign_id, osrlib_id=osrlib_id or campaign_id, **_campaign(name=name)).id


def _open(db: Database, campaign_id: str, *, expected: int = 0, run: int = 1) -> str:
    """Open a run and return the id of its session."""
    session_id = new_id("ses")
    fields = _campaign(expected + 1)
    fields["info"]["open_run"] = {"number": run}
    db.open_run(
        ME,
        campaign_id,
        expected_revision=expected,
        run=run,
        session_id=session_id,
        session=_run_session(),
        campaign=fields,
    )
    return session_id


def _close(db: Database, campaign_id: str, session_id: str, *, expected: int = 1, session_revision: int = 0) -> int:
    """Close run 1 and return the campaign's new revision."""
    return db.close_run(
        ME,
        campaign_id,
        expected_revision=expected,
        run=1,
        session_id=session_id,
        session_revision=session_revision,
        campaign=_campaign(expected + 1),
    ).revision


def _promote(
    db: Database, session_id: str, *, expected: int = 0, opening_id: str | None = None, run: int | None = None
) -> str:
    campaign_id = new_id("cmp")
    return db.promote_session(
        ME,
        session_id,
        expected_revision=expected,
        opening_id=opening_id,
        run=run,
        campaign_id=campaign_id,
        campaign=_campaign(),
    ).id


def _get_session(db: Database, session_id: str) -> SessionRow:
    session = db.get_session(ME, session_id)
    assert session is not None
    return session


@contextlib.contextmanager
def _conflict(resource: str, resource_id: str, revision: int | None) -> Iterator[None]:
    with pytest.raises(WriteConflict) as raised:
        yield
    found = raised.value
    assert (found.resource, found.resource_id, found.revision) == (resource, resource_id, revision)


def _race(path: str, act: Callable[[Database], object], *, max_client_bytes: int = 0) -> list[object]:
    """Call `act` in eight threads on two databases of one file, and return what each call returned or raised."""
    databases = [Database(path, max_client_bytes=max_client_bytes) for _ in range(2)]
    barrier = threading.Barrier(8)

    def _try(index: int) -> object:
        barrier.wait()
        try:
            return act(databases[index % 2])
        except (WriteConflict, SessionInCampaign) as error:
            return error

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try, range(8)))
    for database in databases:
        database.close()
    return results


def test_campaign_round_trip_and_client_filter(db: Database, clock: Callable[[str], None]) -> None:
    clock("2026-01-01T00:00:00Z")
    campaign_id = new_id("cmp")
    row = db.insert_campaign(ME, campaign_id, osrlib_id="another-servers-id", **_campaign())
    assert (row.id, row.osrlib_id, row.revision, row.name) == (campaign_id, "another-servers-id", 0, "The long road")
    assert (row.schema_version, row.engine_version) == (6, "3.2.0")
    assert (row.info, row.links) == (_campaign()["info"], _campaign()["links"])
    assert row.created_at == row.updated_at == "2026-01-01T00:00:00Z"
    assert db.get_campaign(ME, campaign_id) == row
    whole = db.get_campaign_with_document(ME, campaign_id)
    assert whole is not None and whole.document == _campaign()["document"] and whole.links == row.links
    assert db.get_campaign_revision(ME, campaign_id) == 0
    for client, missing in ((OTHER, campaign_id), (ME, "cmp_missing")):
        assert db.get_campaign(client, missing) is None
        assert db.get_campaign_with_document(client, missing) is None
        assert db.get_campaign_revision(client, missing) is None
        assert not db.delete_campaign(client, missing)
    newer = db.insert_campaign(ME, new_id("cmp"), osrlib_id="another-servers-id", **_campaign(name="Imported again"))
    page = db.list_campaigns(ME, limit=1, offset=0)
    assert (page.items, page.total) == ([newer], 2)
    assert db.list_campaigns(OTHER, limit=10, offset=0).total == 0
    assert db.delete_campaign(ME, campaign_id)
    assert db.get_campaign(ME, campaign_id) is None


def test_update_campaign_writes_only_at_the_expected_revision(db: Database, clock: Callable[[str], None]) -> None:
    clock("2026-01-01T00:00:00Z")
    campaign_id = _insert_campaign(db, osrlib_id="kept")
    clock("2026-01-02T00:00:00Z")
    row = db.update_campaign(
        ME, campaign_id, expected_revision=0, needs_room=True, **_campaign(1, name="The short road", first="ses_1")
    )
    assert (row.revision, row.name, row.info["n"], row.osrlib_id) == (1, "The short road", 1, "kept")
    assert row.links["runs"] == {"first": "ses_1"}
    assert (row.created_at, row.updated_at) == ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z")
    assert db.get_campaign(ME, campaign_id) == row

    def update(client: str, row_id: str) -> None:
        db.update_campaign(client, row_id, expected_revision=0, needs_room=False, **_campaign(2))

    with _conflict("campaign", campaign_id, 1):
        update(ME, campaign_id)
    with _conflict("campaign", campaign_id, None):
        update(OTHER, campaign_id)
    with _conflict("campaign", "cmp_missing", None):
        update(ME, "cmp_missing")
    assert db.get_campaign(ME, campaign_id) == row


def test_open_run_stores_the_session_and_the_campaign(db: Database) -> None:
    campaign_id = _insert_campaign(db)
    session_id = new_id("ses")
    campaign, session = db.open_run(
        ME,
        campaign_id,
        expected_revision=0,
        run=1,
        session_id=session_id,
        session=_run_session(7),
        campaign=_campaign(1, first=session_id),
    )
    assert (campaign.revision, campaign.links["runs"]) == (1, {"first": session_id})
    assert db.get_campaign(ME, campaign_id) == campaign
    assert (session.id, session.revision, session.campaign_id, session.campaign_run) == (session_id, 0, campaign_id, 1)
    assert (session.promoted_to, session.ruleset) == (None, {"ascending_ac": True})
    assert _get_session(db, session_id) == session
    whole = db.get_session_with_document(ME, session_id)
    assert whole is not None and whole.document == _document(7)


@pytest.mark.parametrize("fills_the_client", [False, True])
def test_an_open_that_loses_stores_nothing(path: str, fills_the_client: bool) -> None:
    db = Database(path)
    campaign_id = _insert_campaign(db)
    # With this limit, the open that wins leaves the client over the limit, and the others still learn that they lost.
    limit = db.get_usage(ME) + _size(_run_session()["document"]) + 1 if fills_the_client else 0
    results = _race(path, lambda database: _open(database, campaign_id), max_client_bytes=limit)
    opened = [result for result in results if isinstance(result, str)]
    lost = [result for result in results if isinstance(result, WriteConflict)]
    assert (len(opened), len(lost)) == (1, 7)
    assert {(error.resource, error.revision) for error in lost} == {("campaign", 1)}
    assert [row.id for row in db.list_sessions(ME, limit=10, offset=0).items] == opened
    assert db.get_campaign_revision(ME, campaign_id) == 1
    db.close()


def test_an_open_of_a_missing_campaign_stores_nothing(db: Database) -> None:
    campaign_id = _insert_campaign(db, OTHER)
    with _conflict("campaign", campaign_id, None):
        _open(db, campaign_id)
    assert db.list_sessions(ME, limit=10, offset=0).total == 0
    assert db.get_campaign_revision(OTHER, campaign_id) == 0


def test_an_open_whose_session_cannot_be_stored_leaves_the_campaign(db: Database) -> None:
    campaign_id = _insert_campaign(db)
    taken = _session(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.open_run(
            ME,
            campaign_id,
            expected_revision=0,
            run=1,
            session_id=taken,
            session=_run_session(),
            campaign=_campaign(1),
        )
    row = db.get_campaign(ME, campaign_id)
    assert row is not None and (row.revision, row.info["n"]) == (0, 0)


def test_close_run_writes_only_when_the_session_is_as_read(db: Database) -> None:
    campaign_id = _insert_campaign(db)
    session_id = _open(db, campaign_id)
    assert _advance(db, ME, session_id, 0)
    with _conflict("session", session_id, 1):
        _close(db, campaign_id, session_id, session_revision=0)
    with _conflict("campaign", campaign_id, 1):
        _close(db, campaign_id, session_id, expected=0, session_revision=1)
    assert db.get_campaign_revision(ME, campaign_id) == 1
    before = _get_session(db, session_id)
    assert _close(db, campaign_id, session_id, session_revision=1) == 2
    assert _get_session(db, session_id) == before
    with _conflict("campaign", campaign_id, 2):
        _close(db, campaign_id, session_id, session_revision=1)


def test_close_run_refuses_a_session_that_is_gone_or_of_another_run(db: Database) -> None:
    campaign_id = _insert_campaign(db)
    session_id = _open(db, campaign_id)
    unlinked, second_run = _session(db), _open(db, campaign_id, expected=1, run=2)
    for other in (unlinked, second_run, "ses_missing"):
        with _conflict("session", other, None):
            _close(db, campaign_id, other, expected=2)
    assert db.delete_session(ME, session_id)
    with _conflict("session", session_id, None):
        _close(db, campaign_id, session_id, expected=2)
    assert db.get_campaign_revision(ME, campaign_id) == 2


def test_one_close_of_a_run_wins(path: str) -> None:
    db = Database(path)
    campaign_id = _insert_campaign(db)
    session_id = _open(db, campaign_id)
    results = _race(path, lambda database: _close(database, campaign_id, session_id))
    assert results.count(2) == 1 and sum(isinstance(result, WriteConflict) for result in results) == 7
    assert db.get_campaign_revision(ME, campaign_id) == 2
    db.close()


@pytest.mark.parametrize("run", [None, 1])
def test_promote_session_stores_a_campaign_and_records_it(db: Database, run: int | None) -> None:
    session_id = _session(db)
    before = _get_session(db, session_id)
    campaign_id = _promote(db, session_id, run=run)
    campaign = db.get_campaign(ME, campaign_id)
    assert campaign is not None and (campaign.osrlib_id, campaign.revision) == (campaign_id, 0)
    # The promotion doesn't change the session's revision.
    assert _get_session(db, session_id) == dataclasses.replace(
        before, promoted_to=campaign_id, campaign_id=campaign_id if run else None, campaign_run=run
    )
    with pytest.raises(SessionInCampaign) as raised:
        _promote(db, session_id)
    assert raised.value.owner == SessionOwner(campaign_id, "promoted")
    assert db.list_campaigns(ME, limit=10, offset=0).total == 1
    # Once the campaign is gone, the session can be promoted again.
    assert db.delete_campaign(ME, campaign_id)
    assert _get_session(db, session_id).promoted_to == campaign_id
    again = _promote(db, session_id)
    assert _get_session(db, session_id).promoted_to == again


def test_promote_session_writes_only_when_the_session_is_as_read(db: Database) -> None:
    session_id = _session(db)
    assert _advance(db, ME, session_id, 0)
    with _conflict("session", session_id, 1):
        _promote(db, session_id)
    others = _session(db, OTHER)
    with _conflict("session", others, None):
        _promote(db, others)
    assert db.list_campaigns(ME, limit=10, offset=0).total == 0
    assert _get_session(db, session_id).promoted_to is None


@pytest.mark.parametrize("fills_the_client", [False, True])
def test_one_promotion_of_a_session_wins(path: str, fills_the_client: bool) -> None:
    db = Database(path)
    session_id = _session(db)
    limit = db.get_usage(ME) + 1 if fills_the_client else 0
    results = _race(path, lambda database: _promote(database, session_id), max_client_bytes=limit)
    promoted = [result for result in results if isinstance(result, str)]
    assert len(promoted) == 1
    assert [result.owner.campaign_id for result in results if isinstance(result, SessionInCampaign)] == promoted * 7
    assert [row.id for row in db.list_campaigns(ME, limit=10, offset=0).items] == promoted
    db.close()


def test_a_session_belongs_to_a_campaign_by_its_link_its_promotion_or_its_opening(db: Database) -> None:
    session_id = _session(db)
    assert db.find_session_campaign(ME, session_id) is None
    imported = _insert_campaign(db, osrlib_id="first-server")
    assert db.find_session_campaign(ME, session_id) is None
    assert db.find_session_campaign(ME, session_id, opening_id="first-server") == SessionOwner(imported, "opening_only")
    with pytest.raises(SessionInCampaign, match=imported):
        _promote(db, session_id, opening_id="first-server")
    # Another client's campaign with that id doesn't count.
    assert db.delete_campaign(ME, imported)
    _insert_campaign(db, OTHER, osrlib_id="first-server")
    assert db.find_session_campaign(ME, session_id, opening_id="first-server") is None
    promoted = _promote(db, session_id, opening_id="first-server")
    assert db.find_session_campaign(ME, session_id) == SessionOwner(promoted, "promoted")
    assert db.find_session_campaign(OTHER, session_id) is None

    campaign_id = _insert_campaign(db)
    run = _open(db, campaign_id)
    assert db.find_session_campaign(ME, run) == SessionOwner(campaign_id, "open_run")
    # Two campaigns can have one `osrlib_id`. The session's link decides between them.
    _insert_campaign(db, osrlib_id=campaign_id)
    assert db.find_session_campaign(ME, run, opening_id=campaign_id) == SessionOwner(campaign_id, "open_run")
    with pytest.raises(SessionInCampaign, match=campaign_id):
        _promote(db, run, opening_id=campaign_id)
    _close(db, campaign_id, run)
    assert db.find_session_campaign(ME, run) == SessionOwner(campaign_id, "ended_run")


@pytest.mark.parametrize("newest_open", [True, False])
def test_the_opening_alone_matches_the_newest_copy_in_either_order(db: Database, newest_open: bool) -> None:
    session = _session(db)
    copies = {}
    for opened in (not newest_open, newest_open):
        copies[opened] = _insert_campaign(db, osrlib_id="road")
        if opened:
            _open(db, copies[opened])
    owner = SessionOwner(copies[newest_open], "opening_only")
    assert db.find_session_campaign(ME, session, opening_id="road") == owner
    with pytest.raises(SessionInCampaign) as error:
        _promote(db, session, opening_id="road")
    assert error.value.owner == owner


@pytest.mark.parametrize("run", [None, 1])
def test_failure_after_insert_rolls_back_the_new_campaign(db: Database, run: int | None) -> None:
    session = _session(db)
    before = _get_session(db, session)
    insert = db._insert_campaign

    def insert_then_fail(*args: Any, **kwargs: Any) -> None:
        insert(*args, **kwargs)
        raise RuntimeError("failed after insert")

    with (
        mock.patch.object(db, "_insert_campaign", side_effect=insert_then_fail),
        pytest.raises(RuntimeError, match="failed after insert"),
    ):
        _promote(db, session, run=run)
    assert db.list_campaigns(ME, limit=10, offset=0).total == 0
    assert _get_session(db, session) == before


def test_attach_session_links_a_session_and_changes_no_revision(db: Database) -> None:
    campaign_id = _insert_campaign(db, osrlib_id="first-server")
    session_id = _session(db)
    before, campaign = _get_session(db, session_id), db.get_campaign(ME, campaign_id)

    def attach(row_id: str = session_id, to: str = campaign_id, *, revision: int = 0, campaign_revision: int = 0):
        return db.attach_session(
            ME, row_id, expected_revision=revision, campaign_id=to, campaign_revision=campaign_revision, run=3
        )

    with _conflict("session", session_id, 0):
        attach(revision=1)
    with _conflict("campaign", campaign_id, 0):
        attach(campaign_revision=1)
    with _conflict("campaign", "cmp_missing", None):
        attach(to="cmp_missing")
    with _conflict("session", "ses_missing", None):
        attach("ses_missing")
    assert _get_session(db, session_id) == before

    linked = attach()
    assert linked == dataclasses.replace(before, campaign_id=campaign_id, campaign_run=3)
    assert _get_session(db, session_id) == linked and db.get_campaign(ME, campaign_id) == campaign
    # A repeat succeeds, even after the session and the campaign change.
    assert _advance(db, ME, session_id, 0)
    assert attach().revision == 1
    assert _close_attached(db, campaign_id, session_id) == 1


def _close_attached(db: Database, campaign_id: str, session_id: str) -> int:
    return db.close_run(
        ME,
        campaign_id,
        expected_revision=0,
        run=3,
        session_id=session_id,
        session_revision=1,
        campaign=_campaign(1),
    ).revision


def test_attach_session_refuses_a_session_of_a_campaign_the_client_has(db: Database) -> None:
    target, other = _insert_campaign(db), _insert_campaign(db)
    of_other_run, of_target = _open(db, other), _open(db, target)
    promoted = _session(db)
    promoted_to = _promote(db, promoted)

    def attach(session_id: str) -> SessionRow:
        return db.attach_session(ME, session_id, expected_revision=0, campaign_id=target, campaign_revision=1, run=2)

    for session_id, owner in ((of_other_run, other), (of_target, target), (promoted, promoted_to)):
        before = _get_session(db, session_id)
        with pytest.raises(SessionInCampaign) as raised:
            attach(session_id)
        assert raised.value.owner.campaign_id == owner
        assert _get_session(db, session_id) == before
    # A link to a deleted campaign doesn't count.
    assert db.delete_campaign(ME, other)
    assert attach(of_other_run).campaign_id == target


def test_deleting_a_campaign_leaves_its_sessions_and_saves(db: Database) -> None:
    campaign_id = _insert_campaign(db)
    session_id = _open(db, campaign_id)
    save = db.insert_save(
        ME,
        session_id=session_id,
        adventure_id=None,
        adventure_name="The Keep",
        label=None,
        mode="town",
        clock_rounds=0,
        document=_document(5),
        campaign_id=campaign_id,
        campaign_run=1,
    )
    assert db.delete_campaign(ME, campaign_id)
    session = _get_session(db, session_id)
    assert (session.campaign_id, session.campaign_run) == (campaign_id, 1)
    assert db.find_session_campaign(ME, session_id) is None
    assert db.list_sessions(ME, limit=10, offset=0, campaign_id=campaign_id).items == [session]
    assert db.get_save(ME, save.id) == save and save.campaign_id == campaign_id
    assert db.get_save_document(ME, save.id) == _document(5)
    assert db.list_saves(ME, limit=10, offset=0, campaign_id=campaign_id, campaign_run=1).items == [save]


def test_sessions_and_saves_have_a_campaign_link_and_lists_filter_on_it(db: Database) -> None:
    first, second = _insert_campaign(db), _insert_campaign(db)
    links = [(first, 1), (first, 2), (second, 1), (None, None)]
    sessions, saves = [], []
    for campaign_id, run in links:
        session = db.insert_session(ME, campaign_id=campaign_id, campaign_run=run, **_run_session())
        assert (session.campaign_id, session.campaign_run, session.promoted_to) == (campaign_id, run, None)
        assert _get_session(db, session.id) == session
        save = db.insert_save(
            ME,
            session_id=session.id,
            adventure_id=None,
            adventure_name="The Keep",
            label=None,
            mode="town",
            clock_rounds=0,
            document=_document(),
            campaign_id=campaign_id,
            campaign_run=run,
        )
        assert (save.campaign_id, save.campaign_run) == (campaign_id, run)
        assert db.get_save(ME, save.id) == save
        sessions.append(session.id)
        saves.append(save.id)
    filters: list[tuple[dict[str, Any], list[int]]] = [
        ({}, [3, 2, 1, 0]),
        ({"campaign_id": first}, [1, 0]),
        ({"campaign_id": first, "campaign_run": 2}, [1]),
        ({"campaign_run": 1}, [2, 0]),
        ({"campaign_id": "cmp_missing"}, []),
    ]
    for chosen, expected in filters:
        found = db.list_sessions(ME, limit=10, offset=0, **chosen)
        assert ([row.id for row in found.items], found.total) == ([sessions[n] for n in expected], len(expected))
        made = db.list_saves(ME, limit=10, offset=0, **chosen)
        assert ([row.id for row in made.items], made.total) == ([saves[n] for n in expected], len(expected))
        assert db.list_sessions(OTHER, limit=10, offset=0, **chosen).total == 0
    assert db.list_sessions(ME, limit=10, offset=0, campaign_id=first, mode="dungeon").total == 0
    assert db.list_saves(ME, limit=10, offset=0, campaign_id=first, session_id=sessions[2]).total == 0


def test_setting_round_trip_and_client_filter(db: Database) -> None:
    info, document = {"id": "marsh", "towns": ["alder"]}, _document() | {"kind": "setting"}
    row = db.insert_setting(ME, name="The Grey Marsh", info=info, document=document)
    assert row.id.startswith("set_")
    assert (row.name, row.info, row.schema_version, row.engine_version) == ("The Grey Marsh", info, 4, "2.4.0")
    assert db.get_setting(ME, row.id) == row
    assert db.get_setting_document(ME, row.id) == document
    newer = db.insert_setting(ME, name="The Coast", info={}, document=document)
    page = db.list_settings(ME, limit=1, offset=0)
    assert (page.items, page.total) == ([newer], 2)
    assert db.list_settings(OTHER, limit=10, offset=0).total == 0
    for client, missing in ((OTHER, row.id), (ME, "set_missing")):
        assert db.get_setting(client, missing) is None
        assert db.get_setting_document(client, missing) is None
        assert not db.delete_setting(client, missing)
    assert db.delete_setting(ME, row.id)
    assert db.get_setting(ME, row.id) is None


@pytest.mark.parametrize("stamp", [{}, {"engine_version": None}, {"engine_version": 3.2}])
def test_a_setting_without_an_engine_version_is_stored_as_sent(db: Database, stamp: dict[str, Any]) -> None:
    document = {key: value for key, value in _setting_document().items() if key != "engine_version"} | stamp
    # osrlib reads the document, so the database has to store it.
    validate_setting(load_setting(document))
    row = db.insert_setting(ME, name="The Grey Marsh", info={}, document=document)
    assert (row.engine_version, row.schema_version) == ("", document["schema_version"])
    assert db.get_setting(ME, row.id) == row
    assert db.get_setting_document(ME, row.id) == document


def test_a_setting_needs_the_schema_version_that_osrlib_needs(db: Database) -> None:
    document = {key: value for key, value in _setting_document().items() if key != "schema_version"}
    with pytest.raises(ContentValidationError, match="schema_version"):
        load_setting(document)
    with pytest.raises(KeyError, match="schema_version"):
        db.insert_setting(ME, name="The Grey Marsh", info={}, document=document)
    assert db.list_settings(ME, limit=10, offset=0).total == 0
