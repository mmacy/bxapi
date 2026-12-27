"""Add stored characters to a session and check the party and revision after each request."""

import json
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.character import Character, party_to_document
from osrlib.crawl.adventure import Adventure, CharacterSpec
from osrlib.crawl.commands import JoinParty
from osrlib.crawl.triggers import DungeonEnteredPattern, TriggerSpec
from osrlib.persistence import save_game

from bxapi.adventures import adventure_document
from bxapi.session_manager import MAX_PARTY_SIZE
from bxapi.settings import Settings

from .support.adventures import BARROW_ID, ENTER_HALL, HALL
from .support.characters import character_at, roll_characters, two_list_caster
from .support.combat import battle_round, goblins
from .support.sessions import (
    ENGAGE,
    ENTER,
    SEED,
    TO_BATTLE,
    Oracle,
    database,
    ok,
    problem,
    save,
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
    view = ok(referee.get(f"/v1/sessions/{session_id}/view"))
    assert len(view["party"]) == MAX_PARTY_SIZE
    assert len(view["marching_order"]) == ok(referee.get("/v1/meta"))["max_party_size"]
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


def _guided_hall(*, joins_on_entry: bool) -> Adventure:
    """Return the long hall with two guides who can join, the first of them when the party enters if asked."""
    guides = tuple(CharacterSpec(id=ref, name=ref.title(), class_id="fighter") for ref in ("mirel", "tam"))
    trigger = TriggerSpec(
        id="guide-joins",
        when=DungeonEnteredPattern(dungeon_id="hall"),
        consequences=(JoinParty(character_ref="mirel"),),
    )
    return HALL.model_copy(update={"characters": guides, "triggers": (trigger,) if joins_on_entry else ()})


def _start_full(referee: TestClient, adventure: Adventure, *, members: int = MAX_PARTY_SIZE) -> str:
    """Start a session of first-level fighters, as many as the server allows, under the referee's control."""
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(adventure)), 201)
    crowd = party_to_document([character_at(f"Fighter {number}", "fighter", 1) for number in range(members)])
    return start(referee, adventure_id=uploaded["id"], party_document=crowd)["id"]


def _refuse_for_size(client: TestClient, session_id: str, command: dict[str, Any]) -> None:
    before = state(client, session_id)
    for path in ("commands", "commands/preview"):
        found = problem(client.post(f"/v1/sessions/{session_id}/{path}", json=command), 422, "party_invalid")
        assert str(MAX_PARTY_SIZE) in found["detail"]
    assert state(client, session_id) == before


def test_a_full_party_refuses_every_command_that_adds_a_member(referee: TestClient) -> None:
    session_id = _start_full(referee, _guided_hall(joins_on_entry=False))
    offer = {
        "command_type": "offer_retainer",
        "character_id": "character-0001",
        "applicant_id": "applicant-0001",
        "wage_cp_per_day": 100,
        "treasure_share_pct": 50,
    }
    join = {"command_type": "join_party", "character_ref": "tam"}
    _refuse_for_size(referee, session_id, offer)
    _refuse_for_size(referee, session_id, join)
    send(referee, session_id, ENTER_HALL)
    assert send(referee, session_id, goblins(60, stance="uncertain"))["mode"] == "encounter"
    _refuse_for_size(referee, session_id, {"command_type": "hold_until_encounter_ends", "command": join})
    leave = {"command_type": "leave_party", "character_ref": "tam"}
    assert send(referee, session_id, {"command_type": "hold_until_encounter_ends", "command": leave})["accepted"]


def _held(ref: str) -> dict[str, Any]:
    """Return a command that holds the join of a companion until the encounter ends."""
    return {
        "command_type": "hold_until_encounter_ends",
        "command": {"command_type": "join_party", "character_ref": ref},
    }


def test_a_held_join_takes_a_place_in_the_party(referee: TestClient) -> None:
    session_id = _start_full(referee, _guided_hall(joins_on_entry=False), members=MAX_PARTY_SIZE - 1)
    send(referee, session_id, ENTER_HALL)
    assert send(referee, session_id, goblins(60, stance="friendly"))["mode"] == "encounter"
    assert send(referee, session_id, _held("mirel"))["accepted"]
    _refuse_for_size(referee, session_id, _held("tam"))
    # The same companion takes one place, however often the referee holds the join.
    assert ok(referee.post(f"/v1/sessions/{session_id}/commands/preview", json=_held("mirel")))["rejections"] == []
    ended = send(referee, session_id, {"command_type": "part_ways"})
    assert ended["accepted"] and ended["mode"] == "exploring"
    party = ok(referee.get(f"/v1/sessions/{session_id}/view"))["marching_order"]
    assert len(party) == MAX_PARTY_SIZE


def test_a_full_party_refuses_a_character_who_stayed_in_town(referee: TestClient) -> None:
    ash, bree = store_characters(referee)
    body = {"adventure_id": BARROW_ID, "character_ids": [ash] * MAX_PARTY_SIZE}
    session_id = ok(referee.post("/v1/sessions", json=body), 201)["id"]
    first = ok(referee.get(f"/v1/sessions/{session_id}/view"))["marching_order"][0]
    assert send(referee, session_id, {"command_type": "leave_behind", "character_id": first})["accepted"]
    assert ok(add_member(referee, session_id, bree))["accepted"]
    rejoin = {"command_type": "rejoin", "character_id": first}
    _refuse_for_size(referee, session_id, rejoin)
    second = ok(referee.get(f"/v1/sessions/{session_id}/view"))["marching_order"][0]
    assert send(referee, session_id, {"command_type": "leave_behind", "character_id": second})["accepted"]
    assert send(referee, session_id, rejoin)["accepted"]
    assert len(ok(referee.get(f"/v1/sessions/{session_id}/view"))["marching_order"]) == MAX_PARTY_SIZE


def test_a_character_who_joins_through_a_trigger_can_pass_the_limit(referee: TestClient) -> None:
    session_id = _start_full(referee, _guided_hall(joins_on_entry=True))
    assert send(referee, session_id, ENTER_HALL)["accepted"]
    order = ok(referee.get(f"/v1/sessions/{session_id}/view"))["marching_order"]
    assert len(order) == MAX_PARTY_SIZE + 1
    _refuse_for_size(referee, session_id, {"command_type": "join_party", "character_ref": "tam"})

    # The server imports the save it wrote, and the restored session plays on.
    written = save(referee, session_id)
    document = ok(referee.get(f"/v1/saves/{written['id']}/document"))
    imported = ok(referee.post("/v1/saves/import", json=document), 201)
    restored = ok(referee.post(f"/v1/saves/{imported['id']}/restore"), 201)["id"]
    if send(referee, restored, goblins(20, stance="hostile"))["mode"] == "encounter":
        send(referee, restored, ENGAGE)
    declarations = [{"character_id": member, "action": "hold"} for member in order]
    url = f"/v1/sessions/{restored}/battle-round/preview"
    preview = ok(referee.post(url, json={"declarations": declarations}, params={"visibility": "referee"}))
    assert preview["rejections"] == {member: [] for member in order}
    assert send(referee, restored, battle_round(*declarations))["accepted"]


def test_an_import_allows_only_the_characters_who_joined_past_the_limit(referee: TestClient) -> None:
    crowd = [character_at("Hild", "fighter", 1) for _ in range(MAX_PARTY_SIZE + 1)]
    never_joined = save_game(Oracle(crowd, adventure=_guided_hall(joins_on_entry=True)).game)
    refused = problem(referee.post("/v1/saves/import", json=never_joined), 422, "content_invalid")
    assert str(MAX_PARTY_SIZE) in refused["detail"]
