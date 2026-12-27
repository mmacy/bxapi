"""Build the database and index that tests/test_documents_of_osrlib_3_2.py reads.

Run this script from a checkout of bxapi 0.26.0 with its locked dependencies installed.

```sh
uv run --no-sync python /path/to/this/repository/tests/data/build_osrlib_3_2.py
```

The server writes every row through its HTTP API. Two hex saves bracket an abstract round that
osrlib 4 plays on a grid. A third starts with the orc still 420 feet away. The campaign party
leaves the hall adventure on the road and closes its run.
"""

import contextlib
import gzip
import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from bxapi.app import create_app
from bxapi.settings import ApiKey, Settings

__all__ = ["main"]

KEY = "referee-key-0123456789"
TOWN = {"name": "Alder"}
SETTING = {
    "id": "vale",
    "name": "The Vale",
    "region": {"rows": ["P", "P"], "legend": {"P": "clear"}},
    "towns": [{"id": "alder", "at": "0101", "town": TOWN}],
}
PLACEMENT = {"town": "alder", "dungeons": {"hall": {"at": "0101"}}}
CACHE = {"id": "chest", "kind": "treasure_cache", "coins": {"gp": 5}}
LEVEL = {
    "number": 1,
    "width": 8,
    "height": 1,
    "entrance": [0, 0],
    "wandering": {"enabled": False},
    "light": "daylight",
    "edges": {f"{x},0:west": {"kind": "open"} for x in range(1, 8)},
    "areas": [{"id": "porch", "name": "Porch", "cells": [[0, 0]], "features": [CACHE]}],
}
ADVENTURE = {"name": "The Hall", "town": TOWN, "dungeons": [{"id": "hall", "name": "The Hall", "levels": [LEVEL]}]}
HILD = "character-0001"
ATTACKERS = {"template_id": "orc", "count_fixed": 1, "stance": "attacks", "aware": True, "party_aware": True}
TABLES = ("characters", "adventures", "settings", "campaigns", "sessions", "saves")


def _build(client: TestClient) -> dict[str, str]:
    """Create the games and record the server's ids by name."""
    ids: dict[str, str] = {}

    def create(path: str, **body: Any) -> str:
        response = client.post(f"/v1/{path}", json=body)
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def play(session: str, command: str, **fields: Any) -> str:
        response = client.post(f"/v1/sessions/{session}/commands", json={"command_type": command, **fields})
        assert response.status_code == 200 and response.json()["accepted"], response.text
        return response.json()["mode"]

    def save(session: str, name: str) -> None:
        ids[f"{name}_save"] = create(f"sessions/{session}/saves", label=name)

    def start(name: str, **fields: Any) -> str:
        ids[name] = create(
            "sessions", name=name, adventure_id=ids["hall"], character_ids=[ids["fighter"]], seed=9, **fields
        )
        return ids[name]

    meta = client.get("/v1/meta").json()
    assert (meta["schema_version"], meta["engine_version"]) == (6, "3.2.0")
    envelope = {"schema_version": meta["schema_version"], "engine_version": meta["engine_version"]}
    ids["fighter"] = create("characters", name="Hild", class_id="fighter", alignment="lawful", seed=7)
    ids["cleric"] = create("characters", name="Osric", class_id="cleric", alignment="lawful", seed=12)
    ids["hall"] = create("adventures", kind="adventure", payload=ADVENTURE, **envelope)
    ids["vale"] = create("settings", kind="setting", payload=SETTING, **envelope)

    shop = start("purchase")
    play(shop, "purchase_equipment", character_id=HILD, item_ids=["torch"])
    save(shop, "purchase")

    fallen = start("fallen")
    play(fallen, "enter_dungeon", dungeon_id="hall")
    assert play(fallen, "damage_member", character_id=HILD, amount=1000) == "game_over"
    save(fallen, "fallen")

    cache = start("cache")
    play(cache, "enter_dungeon", dungeon_id="hall")
    [handle] = client.get(f"/v1/sessions/{cache}/view").json()["features_here"]
    play(cache, "take_treasure", feature_id=handle)
    save(cache, "cache")

    rules = {"combat_mode": "tactical", "encumbrance": "none"}
    road = start("hex", ruleset=rules, setting_id=ids["vale"], placement=PLACEMENT)
    play(road, "set_out")
    assert play(road, "spawn_monsters", distance_feet=120, **ATTACKERS) == "battle"
    save(road, "hex_opening")
    assert play(road, "resolve_battle_round", declarations=[{"character_id": HILD, "action": "hold"}]) == "battle"
    save(road, "hex")

    distant = start("distant", ruleset=rules, setting_id=ids["vale"], placement=PLACEMENT)
    play(distant, "set_out")
    assert play(distant, "spawn_monsters", distance_feet=420, **ATTACKERS) == "battle"
    save(distant, "distant")

    dungeon = start("dungeon", ruleset=rules)
    play(dungeon, "enter_dungeon", dungeon_id="hall")
    assert play(dungeon, "spawn_monsters", distance_feet=40, **ATTACKERS) == "tactical"
    play(dungeon, "declare_tactical_round")
    save(dungeon, "dungeon")

    party = [ids["fighter"], ids["cleric"]]
    ids["campaign"] = create("campaigns", name="The Road", character_ids=party, setting_id=ids["vale"])
    path = f"/v1/campaigns/{ids['campaign']}"
    addition = {"key": "hall", "adventure_id": ids["hall"], "published": True, "placement": PLACEMENT}
    response = client.post(f"{path}/adventures", json=addition)
    assert response.status_code == 201, response.text
    opened = client.post(f"{path}/runs", json={"key": "hall", "seed": 1}).json()
    ids["visit"] = opened["session"]["id"]
    play(ids["visit"], "set_out")
    play(ids["visit"], "leave_adventure")
    closed = client.post(f"{path}/runs/{opened['run']}/close", json={"session_id": ids["visit"]})
    assert closed.status_code == 200 and closed.json()["last_run"]["outcome"] == "left", closed.text
    return ids


def main() -> None:
    """Write osrlib_3_2.db.gz and osrlib_3_2.json beside this script."""
    here = Path(__file__).resolve().parent
    key = ApiKey.model_validate({"client": "game", "key": KEY, "role": "referee"})
    with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
        database = Path(directory) / "bxapi.db"
        app = create_app(Settings(database=str(database), api_keys=(key,)))
        with TestClient(app, base_url="http://localhost", headers={"Authorization": f"Bearer {KEY}"}) as client:
            ids = _build(client)
        with contextlib.closing(sqlite3.connect(database)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
            rows = {}
            for table in TABLES:
                query = (
                    "SELECT id, client, created_at, json_extract(document, '$.schema_version') AS schema_version "
                    f"FROM {table} ORDER BY seq"
                )
                rows[table] = [dict(row) for row in connection.execute(query)]
                assert {row["schema_version"] for row in rows[table]} == {6}
        (here / "osrlib_3_2.db.gz").write_bytes(gzip.compress(database.read_bytes(), mtime=0))
    (here / "osrlib_3_2.json").write_text(json.dumps({"ids": ids, "rows": rows}, indent=2) + "\n")


if __name__ == "__main__":
    main()
