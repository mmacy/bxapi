"""Play the games bxapi 0.26.0 stored with osrlib 3.2.0, without converting the database."""

import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bxapi.settings import Settings
from tests.support.sessions import EAST, database, ok, problem, send

__all__ = []

DATA = Path(__file__).parent / "data"
IDS: dict[str, str] = json.loads((DATA / "osrlib_3_2.json").read_text())["ids"]
ENTER = {"command_type": "enter_dungeon", "dungeon_id": "hall"}


@pytest.fixture
def keyed_settings(keyed_settings: Settings) -> Settings:
    """Start each test on a fresh copy of the file that build_osrlib_3_2.py creates."""
    Path(keyed_settings.database).write_bytes(gzip.decompress((DATA / "osrlib_3_2.db.gz").read_bytes()))
    return keyed_settings


def _view(player: TestClient, session_id: str) -> dict[str, Any]:
    return ok(player.get(f"/v1/sessions/{session_id}/view"))


def _event(events: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    [event] = [event for event in events if event["event_type"] == kind]
    return event


@pytest.mark.parametrize(("game", "kind"), [("purchase", "item_acquired"), ("fallen", "game_over")])
def test_reading_the_log_upgrades_only_the_copy(player: TestClient, referee: TestClient, game: str, kind: str) -> None:
    session_id = IDS[game]
    path = f"/v1/sessions/{session_id}"
    before = database(player).get_session_with_document("game", session_id)
    assert before is not None and before.document["schema_version"] == 6
    document = ok(referee.get(f"/v1/saves/{IDS[game + '_save']}/document"))
    assert document["schema_version"] == 6
    old = _event(document["payload"]["run"]["event_log"], kind)
    event = _event(ok(player.get(f"{path}/events"))["events"], kind)
    assert event == _event(ok(referee.get(f"{path}/events?visibility=referee"))["events"], kind)
    assert _view(player, session_id)["mode"] == ("town" if game == "purchase" else "game_over")
    assert ok(player.get(path))["schema_version"] == 6
    assert database(player).get_session_with_document("game", session_id) == before
    if game == "purchase":
        assert old["item_ids"] == ["torch"] and event["item_ids"] == ["torch"] * 6
        assert old["item_quantities"] == event["item_quantities"] == {"torch": 6}
        assert send(player, session_id, ENTER)["accepted"]
    else:
        assert old["reason"] == "the party has fallen"
        assert event["cause"] == "party_fallen" and "reason" not in event
        placed = send(referee, session_id, {"command_type": "place_party", "location": {"kind": "town"}})
        assert placed["accepted"] and placed["mode"] == "town"
    assert ok(player.get(path))["schema_version"] == 7
    row = database(player).get_session_with_document("game", session_id)
    assert row is not None and row.document["schema_version"] == 7
    assert _event(row.document["payload"]["run"]["event_log"], kind) == event


def test_an_emptied_cache_stays_on_the_map(player: TestClient) -> None:
    view = _view(player, IDS["cache"])
    assert "emptied_caches" not in view
    [chest] = view["explored"][0]["features"]
    assert chest["kind"] == "treasure_cache" and chest["emptied"] is True
    assert send(player, IDS["cache"], EAST)["accepted"]


@pytest.mark.parametrize("game", ["purchase", "fallen", "cache", "dungeon", "hex"])
def test_a_save_restores_directly_and_after_export_and_import(
    player: TestClient, referee: TestClient, game: str
) -> None:
    save_id = IDS[f"{game}_save"]
    document = ok(referee.get(f"/v1/saves/{save_id}/document"))
    assert document["schema_version"] == 6
    imported = ok(referee.post("/v1/saves/import", json=document), 201)
    for candidate in (save_id, imported["id"]):
        restored = ok(player.post(f"/v1/saves/{candidate}/restore"), 201)
        assert restored["schema_version"] == 7
        assert _view(player, restored["id"]) == _view(player, IDS[game])
    assert ok(referee.get(f"/v1/saves/{save_id}/document")) == document


def test_the_next_round_opens_the_grid_in_an_old_hex_battle(player: TestClient) -> None:
    for session_id in (IDS["hex"], ok(player.post(f"/v1/saves/{IDS['hex_save']}/restore"), 201)["id"]):
        view = _view(player, session_id)
        assert view["mode"] == "battle" and view["encounter"]["tactical"] is None
        assert view["encounter"]["groups"][0]["distance_feet"] == 5
        hold = {"character_id": view["party"][0]["id"], "action": "hold"}
        switched = send(player, session_id, {"command_type": "resolve_battle_round", "declarations": [hold]})
        assert switched["accepted"] and switched["mode"] == "tactical"
        assert _event(switched["events"], "battlefield_set")["code"] == "tactical.field.open"
        assert _view(player, session_id)["encounter"]["tactical"]["width"] == 37


def test_the_dungeon_battle_continues_on_its_grid(player: TestClient) -> None:
    session_id = IDS["dungeon"]
    before = _view(player, session_id)["encounter"]["tactical"]
    assert before["round_open"] and before["seen"]
    ended = send(player, session_id, {"command_type": "end_tactical_turn"})
    assert ended["accepted"] and ended["mode"] == "tactical"
    after = _view(player, session_id)["encounter"]["tactical"]
    assert not after["round_open"] and after["seen"] == before["seen"]


def test_replay_uses_the_new_rules_even_when_restoring_preserves_the_mode(referee: TestClient) -> None:
    def replay(name: str) -> dict[str, Any]:
        result = ok(referee.post(f"/v1/saves/{IDS[name + '_save']}/replay"))
        assert result["recorded_engine_version"] == "3.2.0"
        return result

    for name in ("purchase", "fallen", "cache", "dungeon"):
        result = replay(name)
        assert result["outcome"] == "matches" and result["events_match"] is True
    opened = replay("hex_opening")
    assert opened["outcome"] == "differs" and opened["events_match"] is False
    assert {"run.mode", "run.battle.grid"} <= set(opened["differences"])
    later = replay("hex")
    assert later["outcome"] == "stopped" and later["events_match"] is None
    assert "resolve_battle_round" in later["detail"] and "session.command.wrong_mode" in later["detail"]


def test_the_stored_character_adventure_and_setting_start_a_new_game(player: TestClient, referee: TestClient) -> None:
    assert ok(player.get(f"/v1/characters/{IDS['fighter']}"))["name"] == "Hild"
    assert ok(player.get(f"/v1/adventures/{IDS['hall']}"))["name"] == "The Hall"
    assert ok(referee.get(f"/v1/settings/{IDS['vale']}/document"))["schema_version"] == 6
    body = {
        "character_ids": [IDS["fighter"]],
        "adventure_id": IDS["hall"],
        "setting_id": IDS["vale"],
        "placement": {"town": "alder", "dungeons": {"hall": {"at": "0101"}}},
    }
    session = ok(referee.post("/v1/sessions", json=body), 201)
    assert session["schema_version"] == 7
    assert send(player, session["id"], {"command_type": "set_out"})["accepted"]
    assert send(player, session["id"], ENTER)["mode"] == "exploring"
    document = ok(referee.get(f"/v1/adventures/{IDS['hall']}/document"))
    assert document["schema_version"] == 6
    problem(referee.post("/v1/adventures", json=document | {"schema_version": 8}), 409, "version_unsupported")


def test_the_campaign_party_resumes_its_trip(player: TestClient, referee: TestClient) -> None:
    path = f"/v1/campaigns/{IDS['campaign']}"
    last = ok(player.get(path))["last_run"]
    assert last["outcome"] == "left" and last["session_id"] == IDS["visit"]
    for client, route in ((player, "view"), (referee, "referee-view")):
        view = ok(client.get(f"{path}/{route}"))
        assert [member["name"] for member in view["party"]["members"]] == ["Hild", "Osric"]
    document = ok(referee.get(f"{path}/document"))
    assert document["schema_version"] == 6
    imported = ok(referee.post("/v1/campaigns/import", json=document), 201)
    assert imported["document_id"] == IDS["campaign"]
    opened = ok(player.post(f"{path}/runs", json={"key": "hall"}), 201)
    assert opened["run"] == 2 and opened["session"]["mode"] == "returning"
    resumed = send(player, opened["session"]["id"], {"command_type": "resume_adventure"}, include="view")
    assert resumed["accepted"] and resumed["mode"] == "traveling"
    assert resumed["view"]["travel"]["at"] == "0101"
