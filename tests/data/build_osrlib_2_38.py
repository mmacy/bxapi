"""Build `osrlib_2_38.db.gz`, a database file as bxapi 0.25.1 writes it, and `osrlib_2_38.json`, the ids of its rows.

`tests/test_documents_of_osrlib_2_38.py` reads the file. bxapi 0.25.1 is the last release with an osrlib before 3.0, so
its documents have osrlib's schema version 5. Its table layout is the one of this release. Run this script with a
checkout of that release and not with this one:

```sh
git worktree add --detach /tmp/bxapi-0.25.1 v0.25.1
cd /tmp/bxapi-0.25.1 && uv sync --locked
uv run python /path/to/this/repository/tests/data/build_osrlib_2_38.py
```

The script uses only the HTTP API, so that the server of that release writes every row. The file has these rows for
the client `game`:

- A character.
- An uploaded adventure, the barrow under another name, whose last quest ends the adventure.
- An uploaded adventure with an area id of the form `@<key>/<id>`, which osrlib 3.0 reserves.
- A session of each adventure in the dungeon, and a save of each session.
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

REFEREE_KEY = "referee-key-0123456789"
"""The referee's key of `tests/conftest.py`, so that a test reads the file with its usual clients."""


def _ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    return response.json()


def _upload(client: TestClient, payload: dict[str, Any], document: dict[str, Any]) -> str:
    return _ok(client.post("/v1/adventures", json=document | {"payload": payload}), 201)["id"]


def _session(client: TestClient, adventure_id: str, character_id: str) -> tuple[str, str]:
    """Start a session, take the party into the dungeon, and return the ids of the session and of a save of it."""
    body = {"adventure_id": adventure_id, "character_ids": [character_id], "seed": 4242}
    session_id = _ok(client.post("/v1/sessions", json=body), 201)["id"]
    for command in (
        {"command_type": "enter_dungeon", "dungeon_id": "barrow"},
        {"command_type": "move_party", "direction": "east"},
    ):
        assert _ok(client.post(f"/v1/sessions/{session_id}/commands", json=command))["accepted"], command
    return session_id, _ok(client.post(f"/v1/sessions/{session_id}/saves", json={}), 201)["id"]


def _build(database: Path) -> dict[str, str]:
    """Fill the database through the API, and return the ids that the test looks for by name."""
    keys = (ApiKey.model_validate({"client": "game", "key": REFEREE_KEY, "role": "referee"}),)
    settings = Settings(database=str(database), api_keys=keys)
    headers = {"Authorization": f"Bearer {REFEREE_KEY}"}
    with TestClient(create_app(settings), base_url="http://localhost", headers=headers) as client:
        body = {"name": "Hild", "class_id": "fighter", "alignment": "lawful", "seed": 7}
        character = _ok(client.post("/v1/characters", json=body), 201)["id"]
        document = _ok(client.get("/v1/adventures/builtin-barrow/document"))
        payload = document["payload"] | {"name": "The second barrow"}
        adventure = _upload(client, payload, document)
        reserved_payload = json.loads(json.dumps(payload).replace('"shrine"', '"@mines/shrine"'))
        reserved_adventure = _upload(client, reserved_payload | {"name": "The mines"}, document)
        session, save = _session(client, adventure, character)
        reserved_session, reserved_save = _session(client, reserved_adventure, character)
    return {
        "character": character,
        "adventure": adventure,
        "session": session,
        "save": save,
        "reserved_adventure": reserved_adventure,
        "reserved_session": reserved_session,
        "reserved_save": reserved_save,
    }


def main() -> None:
    """Write the two files beside this script."""
    here = Path(__file__).resolve().parent
    # In an empty directory, the server's settings don't read the checkout's `.env` file.
    with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
        database = Path(directory) / "bxapi.db"
        ids = _build(database)
        connection = sqlite3.connect(database)
        # The last connection to close moves the write-ahead log into the file and removes the log.
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert connection.execute("SELECT DISTINCT engine_version FROM sessions").fetchall() == [("2.38.0",)]
        connection.close()
        (here / "osrlib_2_38.db.gz").write_bytes(gzip.compress(database.read_bytes(), mtime=0))
    (here / "osrlib_2_38.json").write_text(json.dumps(ids, indent=2) + "\n")
    print(f"Wrote {here / 'osrlib_2_38.db.gz'} and {here / 'osrlib_2_38.json'}.", file=sys.stderr)


if __name__ == "__main__":
    main()
