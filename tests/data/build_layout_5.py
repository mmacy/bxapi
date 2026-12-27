"""Build `layout_5.db.gz`, a database file as bxapi 0.25.1 writes it, and `layout_5.json`, which lists what's in it.

`tests/test_convert_database.py` converts the file, and `tests/test_documents_of_osrlib_2_38.py` plays the games in it.
bxapi 0.25.1 is the last release with table layout 5. Its osrlib is 2.38.0, which writes documents of osrlib's schema
version 5. Run this script with a checkout of that release and not with this one:

```sh
git worktree add --detach /tmp/bxapi-0.25.1 v0.25.1
cd /tmp/bxapi-0.25.1 && uv sync --locked
uv run python /path/to/this/repository/tests/data/build_layout_5.py
```

The script uses only the HTTP API, so that the server of that release writes every row. The file has:

- For the client `game`: two ability rolls, one of them used, a stored response for an `Idempotency-Key`, three
  characters, four uploaded adventures, three sessions, and three saves.
- For the client `other`: one character and one session.

Three of the adventures have something that osrlib 2.38.0 accepted and a later osrlib treats differently:

- `mapped` has a map in the members `setting` and `placement`, which osrlib 2.38.0 ignored. The party has to find two
  of its three dungeons.
- `badly_mapped` has a `setting` that isn't a map, so a later osrlib refuses the adventure.
- `reserved_adventure` has an area id of the form `@<key>/<id>`, which a later osrlib reserves. A session and a save
  play it.
"""

import contextlib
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

LEVEL = {"number": 1, "width": 2, "height": 1, "entrance": [0, 0], "wandering": {"enabled": False}}
MAPPED: dict[str, Any] = {
    "name": "Across the marsh",
    "town": {"name": "Anytown"},
    "dungeons": [
        {"id": "hall", "name": "The Long Hall", "levels": [LEVEL]},
        {"id": "vault", "name": "The Sunken Vault", "levels": [LEVEL]},
        {"id": "crypt", "name": "The Crypt of Names", "levels": [LEVEL]},
    ],
    "setting": {
        "id": "marsh",
        "name": "The Grey Marsh",
        "region": {"rows": ["SSSS", "SSSS", "SSSS", "SSSP"], "legend": {"S": "swamp", "P": "clear"}},
        "towns": [{"id": "alder", "at": "0404", "town": {"name": "Alder"}}],
    },
    "placement": {
        "town": "alder",
        "dungeons": {
            "hall": {"at": "0404"},
            "vault": {"at": "0201", "charted": False},
            "crypt": {
                "at": "0401",
                "shown_when": {"condition_type": "flag_equals", "key": "names_read", "value": True},
            },
        },
    },
}
"""An adventure whose map puts one dungeon on the party's first chart and leaves two for the party to find."""

TABLES = ("ability_rolls", "characters", "adventures", "sessions", "saves")


def _ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    return response.json()


def _character(client: TestClient, name: str, class_id: str, **more: Any) -> str:
    body = {"name": name, "class_id": class_id, "alignment": "lawful"} | more
    return _ok(client.post("/v1/characters", json=body), 201)["id"]


def _adventure(client: TestClient, document: dict[str, Any], **payload: Any) -> str:
    changed = document | {"payload": document["payload"] | payload}
    return _ok(client.post("/v1/adventures", json=changed), 201)["id"]


def _session(client: TestClient, commands: list[dict[str, Any]], **body: Any) -> str:
    session_id = _ok(client.post("/v1/sessions", json={"seed": 4242} | body), 201)["id"]
    for command in commands:
        assert _ok(client.post(f"/v1/sessions/{session_id}/commands", json=command))["accepted"], command
    return session_id


def _save(client: TestClient, session_id: str, label: str) -> str:
    return _ok(client.post(f"/v1/sessions/{session_id}/saves", json={"label": label}), 201)["id"]


def _build(database: Path) -> dict[str, str]:
    """Fill the database through the API, and return the ids that the tests look for by name."""
    app = create_app(Settings(database=str(database), api_keys=API_KEYS))

    def caller(key: str) -> TestClient:
        return TestClient(app, base_url="http://localhost", headers={"Authorization": f"Bearer {key}"})

    with caller(REFEREE_KEY) as referee, caller(PLAYER_KEY) as player, caller(OTHER_KEY) as other:
        unused_roll = _ok(player.post("/v1/ability-rolls"), 201)["id"]
        used_roll = _ok(referee.post("/v1/ability-rolls", headers={"Idempotency-Key": "layout-5-roll"}), 201)["id"]
        fighter = _character(referee, "Hild", "fighter", ability_roll_id=used_roll)
        cleric = _character(referee, "Osric", "cleric", seed=12)
        thief = _character(referee, "Wen", "thief", seed=13)
        party = [fighter, cleric, thief]

        barrow = _ok(referee.get("/v1/adventures/builtin-barrow/document"))
        second_barrow = _adventure(referee, barrow, name="The second barrow")
        mapped = _ok(referee.post("/v1/adventures", json=barrow | {"payload": MAPPED}), 201)["id"]
        badly_mapped = _adventure(referee, barrow, name="The coastal barrow", setting="a coastal town")
        reserved = json.loads(json.dumps(barrow).replace('"shrine"', '"@mines/shrine"'))
        reserved_adventure = _adventure(referee, reserved, name="The mines")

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
        on_the_second = _session(
            referee, [ENTER, EAST], name="The second game", adventure_id=second_barrow, character_ids=[fighter]
        )
        in_the_second = _save(referee, on_the_second, "In the second barrow")
        reserved_session = _session(
            referee, [ENTER, EAST], name="The mines", adventure_id=reserved_adventure, character_ids=[fighter]
        )
        reserved_save = _save(referee, reserved_session, "In the mines")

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
        "mapped": mapped,
        "badly_mapped": badly_mapped,
        "reserved_adventure": reserved_adventure,
        "on_the_barrow": on_the_barrow,
        "at_the_door": at_the_door,
        "on_the_second": on_the_second,
        "in_the_second": in_the_second,
        "reserved_session": reserved_session,
        "reserved_save": reserved_save,
        "others_character": others_character,
        "others_session": others_session,
    }


def _contents(database: Path) -> dict[str, Any]:
    """Read every row's id, client, and times, and each client's stored bytes, straight from the file."""
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    # The last connection to close moves the write-ahead log into the file and removes the log.
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
    assert [row[0] for row in connection.execute("SELECT DISTINCT engine_version FROM sessions")] == ["2.38.0"]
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
    here = Path(__file__).resolve().parent
    # In an empty directory, the server's settings don't read the checkout's `.env` file.
    with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
        database = Path(directory) / "bxapi.db"
        ids = _build(database)
        contents = _contents(database)
        assert sorted(path.name for path in Path(directory).iterdir()) == ["bxapi.db"]
        (here / "layout_5.db.gz").write_bytes(gzip.compress(database.read_bytes(), mtime=0))
    (here / "layout_5.json").write_text(json.dumps({"ids": ids} | contents, indent=2) + "\n")
    print(f"Wrote {here / 'layout_5.db.gz'} and {here / 'layout_5.json'}.", file=sys.stderr)


if __name__ == "__main__":
    main()
