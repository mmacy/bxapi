"""Build `layout_4.db.gz`, a database file as bxapi 0.24.0 writes it, and `layout_4.json`, which lists what's in it.

`tests/test_convert_database.py` converts the file. bxapi 0.24.0 is the last release with table layout 4, and its
osrlib is 2.36.0, so run this script with a checkout of that release and not with this one:

```sh
git worktree add --detach /tmp/bxapi-0.24.0 v0.24.0
cd /tmp/bxapi-0.24.0 && uv sync --locked
uv run python /path/to/this/repository/tests/data/build_layout_4.py
```

The script uses only the HTTP API, so that the server of that release writes every row. The file has:

- For the client `game`: two ability rolls, one of them used, a stored response for an `Idempotency-Key`, three
  characters, three uploaded adventures, three sessions, and two saves.
- For the client `other`: one character and one session.

Two of the adventures are ones that osrlib 2.38.0 refuses. One has a `cover` that isn't a file name, a key that
osrlib 2.36.0 ignored. The other has a dungeon whose name is over 200 characters, and a session and a save that
play it.
"""

import gzip
import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from bxapi.app import create_app
from bxapi.settings import ApiKey, Settings

PLAYER_KEY = "player-key-0123456789"
REFEREE_KEY = "referee-key-0123456789"
OTHER_KEY = "other-key-0123456789"
"""The keys of `tests/conftest.py`, so that a test reads the converted file with its usual clients."""

API_KEYS = (
    ApiKey.model_validate({"client": "game", "key": PLAYER_KEY, "role": "player"}),
    ApiKey.model_validate({"client": "game", "key": REFEREE_KEY, "role": "referee"}),
    ApiKey.model_validate({"client": "other", "key": OTHER_KEY, "role": "referee"}),
)

ENTER = {"command_type": "enter_dungeon", "dungeon_id": "barrow"}
EAST = {"command_type": "move_party", "direction": "east"}
WEST = {"command_type": "move_party", "direction": "west"}

TABLES = ("ability_rolls", "characters", "adventures", "sessions", "saves")


def _ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    return response.json()


def _character(client: TestClient, name: str, class_id: str, **more: Any) -> str:
    body = {"name": name, "class_id": class_id, "alignment": "lawful"} | more
    return _ok(client.post("/v1/characters", json=body), 201)["id"]


def _adventure(client: TestClient, barrow: dict[str, Any], name: str, **payload: Any) -> str:
    document = barrow | {"payload": barrow["payload"] | {"name": name} | payload}
    return _ok(client.post("/v1/adventures", json=document), 201)["id"]


def _session(client: TestClient, commands: list[dict[str, Any]], **body: Any) -> str:
    session_id = _ok(client.post("/v1/sessions", json={"seed": 4242} | body), 201)["id"]
    for command in commands:
        assert _ok(client.post(f"/v1/sessions/{session_id}/commands", json=command))["accepted"], command
    return session_id


def _save(client: TestClient, session_id: str, label: str) -> str:
    return _ok(client.post(f"/v1/sessions/{session_id}/saves", json={"label": label}), 201)["id"]


def _build(database: Path) -> dict[str, str]:
    """Fill the database through the API, and return the ids that the test looks for by name."""
    settings = Settings(database=str(database), api_keys=API_KEYS, _env_file=None)  # pyright: ignore[reportCallIssue]
    app = create_app(settings)

    def caller(key: str) -> TestClient:
        return TestClient(app, base_url="http://localhost", headers={"Authorization": f"Bearer {key}"})

    with caller(REFEREE_KEY) as referee, caller(PLAYER_KEY) as player, caller(OTHER_KEY) as other:
        unused_roll = _ok(player.post("/v1/ability-rolls"), 201)["id"]
        used_roll = _ok(referee.post("/v1/ability-rolls", headers={"Idempotency-Key": "layout-4-roll"}), 201)["id"]
        fighter = _character(referee, "Hild", "fighter", ability_roll_id=used_roll)
        cleric = _character(referee, "Osric", "cleric", seed=12)
        thief = _character(referee, "Wen", "thief", seed=13)
        party = [fighter, cleric, thief]

        barrow = _ok(referee.get("/v1/adventures/builtin-barrow/document"))
        dungeon = barrow["payload"]["dungeons"][0]
        second_barrow = _adventure(referee, barrow, "The second barrow")
        with_a_cover = _adventure(referee, barrow, "The barrow with a cover", cover="https://example.com/cover.png")
        long_named = _adventure(
            referee, barrow, "The barrow with a long name", dungeons=[dungeon | {"name": "The barrow " + "o" * 200}]
        )

        on_the_barrow = _session(
            referee,
            [ENTER, EAST],
            name="The first game",
            adventure_id="builtin-barrow",
            character_ids=party,
            ruleset={"companion_control": "player", "max_hp_at_first_level": True},
        )
        at_the_door = _save(player, on_the_barrow, "At the door")
        assert _ok(player.post(f"/v1/sessions/{on_the_barrow}/commands", json=WEST))["accepted"]
        on_the_second = _session(referee, [], name="The second game", adventure_id=second_barrow, character_ids=party)
        on_the_long_named = _session(
            referee, [ENTER], name="The long game", adventure_id=long_named, character_ids=party
        )
        in_the_long_named = _save(referee, on_the_long_named, "In the long barrow")

        others_character = _character(other, "Edda", "dwarf", seed=14)
        others_session = _session(
            other, [ENTER], name="Another table", adventure_id="builtin-barrow", character_ids=[others_character]
        )
    return {
        "unused_roll": unused_roll,
        "used_roll": used_roll,
        "fighter": fighter,
        "cleric": cleric,
        "thief": thief,
        "second_barrow": second_barrow,
        "with_a_cover": with_a_cover,
        "long_named": long_named,
        "on_the_barrow": on_the_barrow,
        "at_the_door": at_the_door,
        "on_the_second": on_the_second,
        "on_the_long_named": on_the_long_named,
        "in_the_long_named": in_the_long_named,
        "others_character": others_character,
        "others_session": others_session,
    }


def _contents(database: Path) -> dict[str, Any]:
    """Read every row's id, client, and times, and each client's stored bytes, straight from the file."""
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    # The last connection to close moves the write-ahead log into the file and removes the log.
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
    rows = {}
    for table in TABLES:
        times = "created_at, updated_at" if table == "sessions" else "created_at"
        rows[table] = [dict(row) for row in connection.execute(f"SELECT id, client, {times} FROM {table} ORDER BY seq")]
    keys = [dict(row) for row in connection.execute("SELECT client, key, status FROM idempotency_keys")]
    usage = {row["client"]: row["bytes"] for row in connection.execute("SELECT client, bytes FROM client_usage")}
    connection.close()
    return {"rows": rows, "idempotency_keys": keys, "usage": usage}


def main() -> None:
    """Write the two files beside this script."""
    here = Path(__file__).parent
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "bxapi.db"
        ids = _build(database)
        contents = _contents(database)
        assert sorted(path.name for path in Path(directory).iterdir()) == ["bxapi.db"]
        (here / "layout_4.db.gz").write_bytes(gzip.compress(database.read_bytes(), mtime=0))
    (here / "layout_4.json").write_text(json.dumps({"ids": ids} | contents, indent=2) + "\n")
    print(f"Wrote {here / 'layout_4.db.gz'} and {here / 'layout_4.json'}.", file=sys.stderr)


if __name__ == "__main__":
    main()
