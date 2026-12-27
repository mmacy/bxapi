"""`bxapi convert-database`, run on a file that bxapi 0.24.0 wrote.

`tests/data/layout_4.db.gz` is that file, and `tests/data/layout_4.json` lists what's in it.
`tests/data/build_layout_4.py` builds both with a checkout of the release.
"""

import gzip
import hashlib
import json
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bxapi.__main__ import main
from bxapi.conversion import convert_database
from bxapi.db import (
    LAYOUT_VERSION,
    PREVIOUS_LAYOUT_VERSION,
    Database,
    DatabaseConversionError,
    JsonObject,
    convert_previous_layout,
)
from bxapi.settings import Settings

from .conftest import OTHER_KEY, PLAYER_KEY, REFEREE_KEY
from .support.sessions import EAST, WEST, ok, problem, send

DATA = Path(__file__).parent / "data"
CONTENTS = json.loads((DATA / "layout_4.json").read_text())
IDS: dict[str, str] = CONTENTS["ids"]
"""The ids of the rows that the tests look for, by the names `build_layout_4.py` gives them."""

DOCUMENT_COLUMNS = {
    "ability_rolls": "scores",
    "characters": "document",
    "adventures": "document",
    "sessions": "document",
    "saves": "document",
}
COUNTED = {**{table: (column,) for table, column in DOCUMENT_COLUMNS.items()}, "adventures": ("info", "document")}


@pytest.fixture
def old(tmp_path: Path) -> Path:
    """The file that bxapi 0.24.0 wrote, in a directory of its own."""
    path = tmp_path / "old" / "bxapi.db"
    path.parent.mkdir()
    path.write_bytes(gzip.decompress((DATA / "layout_4.db.gz").read_bytes()))
    return path


@pytest.fixture
def new(keyed_settings: Settings) -> Path:
    """The path of the converted file, which is the database of the test's server."""
    return Path(keyed_settings.database)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rows(path: Path, query: str) -> list[dict[str, Any]]:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(query)]
    finally:
        connection.close()


def change_document(path: Path, table: str, row_id: str, change: Callable[[JsonObject], None]) -> None:
    """Change a stored document in the old file, as a server of that release could have stored it."""
    connection = sqlite3.connect(path)
    document = json.loads(connection.execute(f"SELECT document FROM {table} WHERE id = ?", (row_id,)).fetchone()[0])
    change(document)
    connection.execute(f"UPDATE {table} SET document = ? WHERE id = ?", (json.dumps(document), row_id))
    connection.commit()
    connection.close()


def leftovers(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir() if path.name.startswith(".bxapi-convert-"))


class Reader:
    """A reader that describes nothing, for the tests of how the rows are copied."""

    def session_ruleset(self, session_id: str, document: JsonObject) -> JsonObject:
        return {}

    def adventure_info(self, adventure_id: str, document: JsonObject) -> JsonObject | None:
        return {}

    def see_character(self, character_id: str, document: JsonObject) -> None:
        return None

    def see_save(self, save_id: str, document: JsonObject) -> None:
        return None


# What the new file has


def test_the_file_is_one_that_bxapi_0_24_0_wrote(old: Path) -> None:
    assert rows(old, "PRAGMA user_version") == [{"user_version": PREVIOUS_LAYOUT_VERSION}]
    assert {row["engine_version"] for row in rows(old, "SELECT engine_version FROM sessions")} == {"2.36.0"}
    assert "ruleset" not in rows(old, "SELECT * FROM sessions")[0]


def test_every_row_keeps_its_id_its_client_its_times_and_its_document(old: Path, new: Path) -> None:
    conversion = convert_database(str(old), str(new))
    assert conversion is not None
    assert rows(new, "PRAGMA user_version") == [{"user_version": LAYOUT_VERSION}]
    for table, column in DOCUMENT_COLUMNS.items():
        times = "created_at, updated_at" if table == "sessions" else "created_at"
        assert rows(new, f"SELECT id, client, {times} FROM {table} ORDER BY seq") == CONTENTS["rows"][table]
        copied = f"SELECT seq, id, {column} FROM {table} ORDER BY seq"
        assert rows(new, copied) == rows(old, copied)
        assert conversion.rows[table] == len(CONTENTS["rows"][table])
    keys = "SELECT * FROM idempotency_keys"
    assert rows(new, keys) == rows(old, keys)
    assert [{key: row[key] for key in ("client", "key", "status")} for row in rows(new, keys)] == CONTENTS[
        "idempotency_keys"
    ]
    unchanged = "SELECT * FROM {} ORDER BY seq"
    for table in ("ability_rolls", "characters", "saves"):
        assert rows(new, unchanged.format(table)) == rows(old, unchanged.format(table))


def test_the_new_file_is_private_and_has_the_tables_of_a_new_database(old: Path, new: Path, tmp_path: Path) -> None:
    convert_database(str(old), str(new))
    assert new.stat().st_mode & 0o777 == 0o600
    fresh = tmp_path / "fresh.db"
    Database(str(fresh)).close()
    schema = "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    assert rows(new, schema) == rows(fresh, schema)
    assert leftovers(new.parent) == []


def test_each_clients_stored_bytes_are_counted_again(old: Path, new: Path) -> None:
    convert_database(str(old), str(new))
    stored = {"game": 0, "other": 0}
    for table, columns in COUNTED.items():
        total = " + ".join(f"length(CAST({column} AS BLOB))" for column in columns)
        for row in rows(new, f"SELECT client, sum({total}) AS bytes FROM {table} GROUP BY client"):
            stored[row["client"]] += row["bytes"]
    stored["game"] += rows(new, "SELECT sum(length(body)) AS bytes FROM idempotency_keys")[0]["bytes"]
    assert {row["client"]: row["bytes"] for row in rows(new, "SELECT client, bytes FROM client_usage")} == stored
    # The client `game` has adventures, whose info grew, and the client `other` has none.
    assert stored["game"] > CONTENTS["usage"]["game"]
    assert stored["other"] == CONTENTS["usage"]["other"]


# What a server does with the new file


def test_a_converted_file_plays_on(old: Path, new: Path, keyed_settings: Settings, make_client: Any) -> None:
    convert_database(str(old), str(new))
    referee, player = make_client(keyed_settings, REFEREE_KEY), make_client(keyed_settings, PLAYER_KEY)
    other = make_client(keyed_settings, OTHER_KEY)

    game = ok(player.get(f"/v1/sessions/{IDS['on_the_barrow']}"))
    assert (game["name"], game["revision"], game["engine_version"]) == ("The first game", 3, "2.36.0")
    assert game["ruleset"]["companion_control"] == "player"
    assert game["ruleset"]["max_hp_at_first_level"] is True
    assert game["ruleset"]["referee"] == "present"
    assert send(player, IDS["on_the_barrow"], EAST)["accepted"]
    assert ok(player.get(f"/v1/sessions/{IDS['on_the_barrow']}"))["revision"] == 4
    assert ok(player.get(f"/v1/sessions/{IDS['on_the_barrow']}/view"))["mode"] == "exploring"

    restored = ok(referee.post(f"/v1/saves/{IDS['at_the_door']}/restore"), 201)
    assert restored["ruleset"] == game["ruleset"]
    assert send(player, restored["id"], WEST)["accepted"]

    assert ok(player.get(f"/v1/characters/{IDS['fighter']}"))["name"] == "Hild"
    info = ok(player.get(f"/v1/adventures/{IDS['second_barrow']}"))
    assert (info["name"], info["size"], info["author"], info["cover"]) == ("The second barrow", "small", "", "")
    party = [IDS["fighter"], IDS["cleric"], IDS["thief"]]
    started = ok(player.post("/v1/sessions", json={"adventure_id": IDS["second_barrow"], "character_ids": party}), 201)
    assert started["adventure_name"] == "The second barrow"

    fifth = {"name": "Ulf", "class_id": "fighter", "alignment": "neutral"}
    problem(player.post("/v1/characters", json=fifth | {"ability_roll_id": IDS["used_roll"]}), 409, "ability_roll_used")
    ok(player.post("/v1/characters", json=fifth | {"ability_roll_id": IDS["unused_roll"]}), 201)

    assert [session["id"] for session in ok(other.get("/v1/sessions"))["items"]] == [IDS["others_session"]]
    problem(other.get(f"/v1/sessions/{IDS['on_the_barrow']}"), 404, "not_found")
    assert ok(other.get(f"/v1/characters/{IDS['others_character']}"))["name"] == "Edda"
    assert ok(player.get("/v1/meta"))["storage"]["used_bytes"] > CONTENTS["usage"]["game"]


def test_a_document_that_osrlib_refuses_is_converted_and_reported(
    old: Path, new: Path, keyed_settings: Settings, make_client: Any
) -> None:
    conversion = convert_database(str(old), str(new))
    assert conversion is not None
    assert [(document.kind, document.id, document.left_out) for document in conversion.refused] == [
        ("adventure", IDS["with_a_cover"], False),
        ("adventure", IDS["long_named"], False),
        ("session", IDS["on_the_long_named"], False),
        ("save", IDS["in_the_long_named"], False),
    ]
    assert "cover" in conversion.refused[0].reason
    assert all("at most 200" in document.reason for document in conversion.refused[1:])
    referee = make_client(keyed_settings, REFEREE_KEY)

    listed = {info["id"]: info for info in ok(referee.get("/v1/adventures"))["items"]}
    assert {IDS["second_barrow"], IDS["with_a_cover"], IDS["long_named"]} <= set(listed)
    # osrlib 2.36.0 ignored the cover, so the info has none.
    assert (listed[IDS["with_a_cover"]]["size"], listed[IDS["with_a_cover"]]["cover"]) == ("small", "")
    assert len(listed[IDS["long_named"]]["dungeons"][0]["name"]) > 200
    for adventure in ("with_a_cover", "long_named"):
        problem(referee.get(f"/v1/adventures/{IDS[adventure]}/parsed"), 422, "content_invalid")
        assert ok(referee.get(f"/v1/adventures/{IDS[adventure]}/document"))["kind"] == "adventure"

    assert ok(referee.get(f"/v1/sessions/{IDS['on_the_long_named']}"))["ruleset"]["referee"] == "present"
    problem(referee.get(f"/v1/sessions/{IDS['on_the_long_named']}/view"), 500, "session_unreadable")
    problem(referee.post(f"/v1/saves/{IDS['in_the_long_named']}/restore"), 500, "session_unreadable")
    assert ok(referee.get(f"/v1/saves/{IDS['in_the_long_named']}"))["label"] == "In the long barrow"


def test_a_save_is_reported_only_for_a_problem_other_than_a_reserved_id(old: Path, new: Path) -> None:
    def reserve(document: JsonObject) -> None:
        document |= json.loads(json.dumps(document).replace('"shrine"', '"@mines/shrine"'))

    def reserve_and_break(document: JsonObject) -> None:
        reserve(document)
        payload: Any = document["payload"]
        payload["adventure"]["quests"] *= 2

    change_document(old, "saves", IDS["at_the_door"], reserve)
    change_document(old, "sessions", IDS["on_the_barrow"], reserve_and_break)
    conversion = convert_database(str(old), str(new))
    assert conversion is not None
    reasons = {document.id: document.reason for document in conversion.refused}
    assert IDS["at_the_door"] not in reasons
    assert "not unique" in reasons[IDS["on_the_barrow"]]


def test_an_adventure_that_osrlib_cannot_parse_is_left_out(old: Path, new: Path) -> None:
    change_document(old, "adventures", IDS["second_barrow"], lambda document: document["payload"].update(dungeons=7))
    conversion = convert_database(str(old), str(new))
    assert conversion is not None
    assert (conversion.refused[0].id, conversion.refused[0].left_out) == (IDS["second_barrow"], True)
    assert conversion.rows["adventures"] == 2
    assert IDS["second_barrow"] not in [row["id"] for row in rows(new, "SELECT id FROM adventures")]
    # The session that plays the adventure has its own copy of it.
    assert rows(new, f"SELECT adventure_id FROM sessions WHERE id = '{IDS['on_the_second']}'") == [
        {"adventure_id": IDS["second_barrow"]}
    ]
    assert IDS["on_the_second"] not in [document.id for document in conversion.refused]


@pytest.mark.parametrize(
    ("change", "companion_control"),
    [
        pytest.param(lambda document: document["payload"].update(mode="nonsense"), "player", id="stated"),
        pytest.param(lambda document: document["payload"].update(ruleset=7), "referee", id="unreadable"),
    ],
)
def test_a_session_that_osrlib_cannot_load_has_the_ruleset_its_document_states(
    old: Path, new: Path, change: Callable[[JsonObject], None], companion_control: str
) -> None:
    change_document(old, "sessions", IDS["on_the_barrow"], change)
    conversion = convert_database(str(old), str(new))
    assert conversion is not None
    assert ("session", IDS["on_the_barrow"]) in [(document.kind, document.id) for document in conversion.refused]
    stored = rows(new, f"SELECT ruleset FROM sessions WHERE id = '{IDS['on_the_barrow']}'")[0]["ruleset"]
    assert json.loads(stored)["companion_control"] == companion_control
    assert json.loads(stored)["referee"] == "present"


# What the conversion leaves alone


def test_the_old_file_stays_as_it_was_and_a_second_run_changes_nothing(old: Path, new: Path) -> None:
    before = digest(old)
    assert convert_database(str(old), str(new)) is not None
    assert digest(old) == before
    converted = digest(new)
    assert convert_database(str(old), str(new)) is None
    # The second run doesn't read the old file, so it's safe once the old file is gone.
    old.unlink()
    assert convert_database(str(old), str(new)) is None
    assert digest(new) == converted


def test_a_write_ahead_log_beside_the_old_file_is_included(old: Path, new: Path, tmp_path: Path) -> None:
    writer = sqlite3.connect(old)
    writer.execute(
        "INSERT INTO ability_rolls (id, client, scores, seed, ability_score_method, used, created_at) "
        "VALUES ('rol_in_the_log', 'game', '{}', 1, '3d6', 0, '2026-12-23T00:00:00Z')"
    )
    writer.commit()
    # A copy made while the writer is open is what a server leaves when it stops without closing the file.
    stopped = tmp_path / "stopped"
    stopped.mkdir()
    for path in old.parent.iterdir():
        shutil.copy(path, stopped / path.name)
    writer.close()
    (stopped / "bxapi.db-shm").unlink()
    log = stopped / "bxapi.db-wal"
    assert log.stat().st_size > 0
    before = digest(stopped / "bxapi.db"), digest(log)

    conversion = convert_database(str(stopped / "bxapi.db"), str(new))
    assert conversion is not None
    assert conversion.rows["ability_rolls"] == len(CONTENTS["rows"]["ability_rolls"]) + 1
    assert "rol_in_the_log" in [row["id"] for row in rows(new, "SELECT id FROM ability_rolls")]
    assert (digest(stopped / "bxapi.db"), digest(log)) == before


def test_a_conversion_that_finds_the_new_file_made_meanwhile_leaves_it(old: Path, new: Path) -> None:
    class RacedReader(Reader):
        def see_character(self, character_id: str, document: JsonObject) -> None:
            if not new.exists():
                Database(str(new)).close()

    assert convert_previous_layout(str(old), str(new), RacedReader()) is None
    assert rows(new, "SELECT count(*) AS sessions FROM sessions") == [{"sessions": 0}]
    assert leftovers(new.parent) == []


# What stops a conversion


def refused(source: Path, target: Path) -> str:
    with pytest.raises(DatabaseConversionError) as raised:
        convert_database(str(source), str(target))
    assert leftovers(target.parent) == [] if target.parent.exists() else True
    return str(raised.value)


def test_a_file_of_another_layout_is_not_converted(old: Path, new: Path, tmp_path: Path) -> None:
    assert "can't open" in refused(tmp_path / "missing.db", new)

    current = tmp_path / "current.db"
    Database(str(current)).close()
    assert "needs no conversion" in refused(current, new)

    older = tmp_path / "older.db"
    shutil.copy(old, older)
    connection = sqlite3.connect(older)
    connection.execute("PRAGMA user_version = 3")
    connection.close()
    message = refused(older, new)
    assert "version 3" in message and f"version {PREVIOUS_LAYOUT_VERSION} only" in message

    text = tmp_path / "notes.txt"
    text.write_text("This isn't a database. " * 100)
    assert "can't convert" in refused(text, new)
    assert not new.exists()


def test_a_file_at_the_new_path_is_never_replaced(old: Path, tmp_path: Path) -> None:
    assert "the same file" not in refused(old, tmp_path / "no-such-directory" / "bxapi.db")
    assert "are both" in refused(old, old)

    taken = tmp_path / "taken.db"
    taken.write_text("This isn't a database. " * 100)
    before = digest(taken)
    assert "isn't a database file" in refused(old, taken)

    copy = tmp_path / "copy.db"
    shutil.copy(old, copy)
    assert f"version {PREVIOUS_LAYOUT_VERSION}, not {LAYOUT_VERSION}" in refused(old, copy)
    assert digest(taken) == before


def test_a_failure_partway_leaves_no_file(old: Path, new: Path) -> None:
    class FailingReader(Reader):
        def see_save(self, save_id: str, document: JsonObject) -> None:
            raise RuntimeError("the reader failed")

    with pytest.raises(RuntimeError, match="the reader failed"):
        convert_previous_layout(str(old), str(new), FailingReader())
    assert not new.exists()
    assert sorted(path.name for path in new.parent.iterdir()) == ["old"]


def test_a_document_that_is_not_json_stops_the_conversion(old: Path, new: Path) -> None:
    connection = sqlite3.connect(old)
    connection.execute("UPDATE saves SET document = '{' WHERE id = ?", (IDS["at_the_door"],))
    connection.commit()
    connection.close()
    message = refused(old, new)
    assert IDS["at_the_door"] in message and "isn't JSON" in message
    assert not new.exists()


# The command


def test_the_command_reports_what_it_wrote_and_what_osrlib_refuses(
    old: Path, new: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["convert-database", str(old), str(new)])
    printed = capsys.readouterr()
    assert printed.out == (
        f"bxapi: converted {str(old)!r} to {str(new)!r}: 4 sessions, 2 saves, 4 characters, 3 adventures, "
        "2 ability rolls, and 1 stored response.\n"
    )
    warnings = printed.err.splitlines()
    assert len(warnings) == 4 and all(warning.startswith("bxapi: osrlib refuses the ") for warning in warnings)
    for name in ("with_a_cover", "long_named", "on_the_long_named", "in_the_long_named"):
        assert IDS[name] in printed.err

    main(["convert-database", str(old), str(new)])
    printed = capsys.readouterr()
    assert printed.out == f"bxapi: {str(new)!r} already has table layout version 5, so the command changed nothing.\n"
    assert printed.err == ""


def test_the_command_names_an_adventure_it_leaves_out(old: Path, new: Path, capsys: pytest.CaptureFixture[str]) -> None:
    change_document(old, "adventures", IDS["second_barrow"], lambda document: document["payload"].update(dungeons=7))
    main(["convert-database", str(old), str(new)])
    printed = capsys.readouterr()
    assert f"bxapi: osrlib can't parse the adventure {IDS['second_barrow']}, so the new file doesn't have it." in (
        printed.err
    )
    assert "2 adventures" in printed.out


def test_the_command_exits_with_a_status_when_it_cannot_convert(
    old: Path, new: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["convert-database", str(tmp_path / "missing.db"), str(new)])
    assert str(stopped.value.code).startswith("bxapi: bxapi can't open the database file ")
    assert not new.exists()

    with pytest.raises(SystemExit) as stopped:
        main(["convert-database", str(old)])
    assert stopped.value.code == 2
    assert "NEW" in capsys.readouterr().err
