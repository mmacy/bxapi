"""Add stored characters to a session and check the party and revision after each request."""

import json
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.character import Character

from bxapi.session_manager import MAX_PARTY_SIZE
from bxapi.settings import Settings

from .support.adventures import BARROW_ID
from .support.characters import roll_characters, two_list_caster
from .support.sessions import (
    ENTER,
    SEED,
    TO_BATTLE,
    Oracle,
    database,
    ok,
    problem,
    send,
    start,
    state,
    store_characters,
)

__all__ = []


def add_member(client: TestClient, session_id: str, character_id: str, **params: Any) -> Any:
    return client.post(f"/v1/sessions/{session_id}/members", json={"character_id": character_id}, params=params)


def stored_character(client: TestClient, character_id: str) -> Character:
    """Return the character that the database of a test client's application stores for the client `game`."""
    row = database(client).get_character("game", character_id)
    assert row is not None
    return Character.from_document(row.document)


def test_a_stored_character_joins_the_party_as_osrlibs_add_member_does(player: TestClient, referee: TestClient) -> None:
    ash, bree = store_characters(referee)
    session = ok(player.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": [ash]}), 201)
    stored = ok(referee.get(f"/v1/characters/{bree}"))
    oracle = Oracle([stored_character(referee, ash)])
    expected = oracle.execute(
        {"command_type": "add_member", "character": stored_character(referee, bree).model_dump(mode="json")}
    )

    outcome = ok(add_member(referee, session["id"], bree, expected_revision=0))

    assert outcome == expected
    assert outcome["accepted"] and outcome["revision"] == 1
    joined = outcome["events"][0]
    assert (joined["event_type"], joined["character_id"], joined["name"]) == ("member_added", "character-0002", "Bree")
    party = ok(player.get(f"/v1/sessions/{session['id']}/view"))["party"]
    assert [(member["id"], member["name"]) for member in party] == [
        ("character-0001", "Ash"),
        ("character-0002", "Bree"),
    ]
    assert ok(player.get(f"/v1/sessions/{session['id']}"))["revision"] == 1
    assert ok(referee.get(f"/v1/characters/{bree}")) == stored

    # The stored character stays stored, so a second request adds a second copy with its own id.
    again = ok(add_member(referee, session["id"], bree, include="view", visibility="referee"))
    assert (again["events"][0]["character_id"], again["revision"]) == ("character-0003", 2)
    assert [member["id"] for member in again["view"]["party"]] == ["character-0001", "character-0002", "character-0003"]


def test_a_player_cant_add_a_member(player: TestClient, referee: TestClient) -> None:
    ash, bree = store_characters(referee)
    session = ok(player.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": [ash]}), 201)
    before = state(player, session["id"])
    problem(add_member(player, session["id"], bree), 403, "referee_required")
    assert state(player, session["id"]) == before


@pytest.mark.parametrize("whose", ["unknown", "other"])
def test_a_character_the_client_doesnt_store_is_not_found(referee: TestClient, other: TestClient, whose: str) -> None:
    session = start(referee)
    if whose == "other":
        character_id = store_characters(other)[0]
    else:
        character_id = "chr_5mJq0nY2bXr8TzW4cH1eKd"
    before = state(referee, session["id"])
    refused = problem(add_member(referee, session["id"], character_id), 404, "not_found")
    assert (refused["resource"], refused["id"]) == ("character", character_id)
    assert state(referee, session["id"]) == before


def test_adding_a_member_to_an_unknown_session_is_not_found(referee: TestClient, other: TestClient) -> None:
    ash, _ = store_characters(referee)
    session = start(other)
    refused = problem(add_member(referee, session["id"], ash), 404, "not_found")
    assert (refused["resource"], refused["id"]) == ("session", session["id"])


def test_adding_a_member_at_a_stale_revision_is_a_conflict(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    session = start(referee)
    send(referee, session["id"], ENTER)
    before = state(referee, session["id"])
    refused = problem(add_member(referee, session["id"], ash, expected_revision=0), 409, "revision_conflict")
    assert refused["revision"] == 1
    assert state(referee, session["id"]) == before


def test_adding_a_member_again_with_the_same_idempotency_key_replays_the_outcome(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    session = start(referee)
    path = f"/v1/sessions/{session['id']}/members"
    key = {"Idempotency-Key": "add-ash-1"}
    first = referee.post(path, json={"character_id": ash}, headers=key)
    again = referee.post(path, json={"character_id": ash}, headers=key)
    assert first.status_code == again.status_code == 200
    assert again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    party = ok(referee.get(f"/v1/sessions/{session['id']}/view"))["party"]
    assert len(party) == 3
    assert ok(referee.get(f"/v1/sessions/{session['id']}"))["revision"] == 1


def test_a_character_osrlib_refuses_to_add_is_a_rejection(referee: TestClient) -> None:
    dead: dict[str, Any] = roll_characters()[0].to_document()
    dead["payload"]["conditions"] = [{"condition": "dead", "effect_id": None}]
    ghost = ok(referee.post("/v1/characters/import", json=dead), 201)["id"]
    ash, _ = store_characters(referee)
    session = start(referee)
    before = state(referee, session["id"])

    refused = ok(add_member(referee, session["id"], ghost))
    assert (refused["accepted"], refused["revision"], refused["events"]) == (False, 0, [])
    assert refused["rejections"] == [{"code": "party.add.under_effects", "params": {"name": "Ash"}}]
    assert state(referee, session["id"]) == before

    for command in TO_BATTLE:
        send(referee, session["id"], command)
    in_battle = ok(add_member(referee, session["id"], ash))
    assert (in_battle["accepted"], in_battle["mode"]) == (False, "battle")
    assert [rejection["code"] for rejection in in_battle["rejections"]] == ["session.command.wrong_mode"]


def test_a_stored_character_osrlib_refuses_to_load_is_content_invalid(
    referee: TestClient, keyed_settings: Settings
) -> None:
    ash, _ = store_characters(referee)
    session = start(referee)
    # An earlier osrlib accepted a class that casts from two lists, so a database can have such a character.
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute("UPDATE characters SET document = ? WHERE id = ?", (json.dumps(two_list_caster()), ash))
    before = state(referee, session["id"])
    refused = problem(add_member(referee, session["id"], ash), 422, "content_invalid")
    assert "at most one divine_magic or arcane_magic" in refused["detail"]
    assert state(referee, session["id"]) == before


@pytest.mark.parametrize("route", ["members", "commands"])
def test_a_full_party_refuses_another_member(referee: TestClient, route: str) -> None:
    ash, bree = store_characters(referee)
    body = {"adventure_id": BARROW_ID, "character_ids": [ash] * (MAX_PARTY_SIZE - 1)}
    session_id = ok(referee.post("/v1/sessions", json=body), 201)["id"]

    def join() -> Any:
        if route == "members":
            return add_member(referee, session_id, bree)
        character = stored_character(referee, bree).model_dump(mode="json")
        return referee.post(
            f"/v1/sessions/{session_id}/commands", json={"command_type": "add_member", "character": character}
        )

    assert ok(join())["accepted"]
    assert len(ok(referee.get(f"/v1/sessions/{session_id}/view"))["party"]) == MAX_PARTY_SIZE
    before = state(referee, session_id)
    refused = problem(join(), 422, "party_invalid")
    assert str(MAX_PARTY_SIZE) in refused["detail"]
    assert state(referee, session_id) == before


def test_the_party_size_check_comes_before_osrlibs_mode_check(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    body = {"adventure_id": BARROW_ID, "character_ids": [ash] * MAX_PARTY_SIZE, "seed": SEED}
    session_id = ok(referee.post("/v1/sessions", json=body), 201)["id"]
    for command in TO_BATTLE:
        send(referee, session_id, command)
    assert ok(referee.get(f"/v1/sessions/{session_id}"))["mode"] == "battle"
    before = state(referee, session_id)
    problem(add_member(referee, session_id, ash), 422, "party_invalid")
    assert state(referee, session_id) == before
