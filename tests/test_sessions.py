import copy
import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from osrlib.core.abilities import AbilityScore
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, Character, create_character, party_to_document
from osrlib.core.classes import ClassDefinition
from osrlib.core.clock import GameClock
from osrlib.core.effects import kill
from osrlib.core.events import Event, Visibility
from osrlib.core.items import MagicItemInstance
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.core.spells import MemorizedSpell, SpellTemplate, memorize_spells
from osrlib.crawl.adventure import Adventure, TownSpec
from osrlib.crawl.battle import BattleCandidate, preview_battle_round
from osrlib.crawl.commands import ALL_COMMAND_CLASSES, BattleDeclaration, SessionMode, SetFlag, parse_command
from osrlib.crawl.dungeon import (
    AreaSpec,
    DoorSpec,
    DungeonSpec,
    Edge,
    EdgeKind,
    FeatureSpec,
    KeyedMonster,
    LevelSpec,
    TrapEffect,
    TrapSpec,
    WanderingSpec,
)
from osrlib.crawl.events import player_copy
from osrlib.crawl.interpreter import Interpreter
from osrlib.crawl.narrative import NarrativeBlock
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.crawl.triggers import AreaEnteredPattern, FlagSetPattern, TriggerSpec
from osrlib.crawl.views import build_player_view
from osrlib.data import load_classes, load_monsters, load_spells
from osrlib.messages import format_message
from osrlib.persistence import load_game, save_game
from osrlib.versioning import SCHEMA_VERSION, engine_version

from bxapi.adventures import adventure_document, builtin_adventures
from bxapi.app import create_app
from bxapi.commands import command_kind
from bxapi.db import Database
from bxapi.routers.sessions import MAX_PREVIEW_CANDIDATE_TARGETS, MAX_PREVIEW_CANDIDATES
from bxapi.session_manager import MAX_PARTY_SIZE, SessionManager, session_busy, session_unreadable
from bxapi.settings import Settings

from .conftest import REFEREE_KEY, bearer, problem_without_id, serve
from .test_characters import two_list_caster

BARROW_ID = "builtin-barrow"
BARROW = builtin_adventures()[BARROW_ID].adventure
SEED = 4242
BIG_SEED = 6_118_204_771_930_557
ENTER = {"command_type": "enter_dungeon", "dungeon_id": "barrow"}
EAST = {"command_type": "move_party", "direction": "east"}
WEST = {"command_type": "move_party", "direction": "west"}
NORTH = {"command_type": "move_party", "direction": "north"}
ROUTE = [ENTER, EAST, WEST, EAST, WEST]
NOTE = {"command_type": "record_note", "text": "The referee notes a draught."}
JOURNAL = {"command_type": "add_journal_entry", "text": "A line from the referee."}
ENGAGE = {"command_type": "engage_battle"}
TO_BATTLE = [ENTER, EAST, EAST, ENGAGE]
"""Commands that take the test party into a battle with the barrow's goblins, with the test seed."""
FIGHTING_WITHDRAWAL = {"character_id": "character-0001", "action": "move", "move": "fighting_withdrawal"}
INFO_KEYS = {
    "id",
    "name",
    "adventure_id",
    "adventure_name",
    "mode",
    "ended",
    "revision",
    "clock",
    "schema_version",
    "engine_version",
    "created_at",
    "updated_at",
}


def roll_characters() -> list[Character]:
    stream = RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM)
    return [
        create_character(
            name=name, class_id=class_id, alignment=Alignment.LAWFUL, ruleset=Ruleset(), stream=stream
        ).character
        for name, class_id in (("Ash", "fighter"), ("Bree", "cleric"))
    ]


def database(client: TestClient) -> Database:
    """Return the database of a test client's application."""
    assert isinstance(client.app, FastAPI)
    return client.app.state.db


def manager(client: TestClient) -> SessionManager:
    """Return the session manager of a test client's application."""
    assert isinstance(client.app, FastAPI)
    return client.app.state.sessions


def store_characters(referee: TestClient) -> list[str]:
    """Import the test characters through the API with a referee key, and return their ids, Ash first."""
    imported = [ok(referee.post("/v1/characters/import", json=made.to_document()), 201) for made in roll_characters()]
    return [character["id"] for character in imported]


def create_characters(client: TestClient) -> list[str]:
    """Create two characters through the API, with dice the server rolls, and return their ids."""
    body = {"class_id": "fighter", "alignment": "lawful"}
    return [ok(client.post("/v1/characters", json=body | {"name": name}), 201)["id"] for name in ("Cato", "Dara")]


class Oracle:
    """An osrlib session that plays the game the server plays, with the outcomes the API returns."""

    def __init__(
        self,
        members: list[Character],
        *,
        seed: int = SEED,
        ruleset: Ruleset | None = None,
        adventure: Adventure = BARROW,
    ) -> None:
        self.game = GameSession.new(Party(members=members), adventure, seed=seed, ruleset=ruleset)
        self.game.register_listener(Interpreter(self.game))
        self.revision = 0

    @classmethod
    def loaded(cls, document: dict[str, Any]) -> Oracle:
        """Return an oracle that continues from a save document with one `Interpreter`, as a restored session does."""
        oracle = cls(roll_characters())
        oracle.game = load_game(copy.deepcopy(document))
        oracle.game.register_listener(Interpreter(oracle.game))
        return oracle

    def execute(self, command: dict[str, Any], visibility: Visibility = Visibility.PLAYER) -> dict[str, Any]:
        parsed = parse_command(command)
        assert parsed is not None
        result = self.game.execute(parsed)
        self.revision += result.accepted
        shown = visible(result.events, visibility)
        return {
            "accepted": result.accepted,
            "rejections": [rejection.model_dump(mode="json") for rejection in result.rejections],
            "events": [event.model_dump(mode="json") for event in shown],
            "messages": [format_message(event) for event in shown],
            "mode": self.game.mode.value,
            "ended": self.game.mode.terminal,
            "revision": self.revision,
        }

    def view(self, visibility: Visibility = Visibility.PLAYER) -> dict[str, Any]:
        return self.game.view(visibility).model_dump(mode="json")

    def log(self, visibility: Visibility = Visibility.PLAYER) -> list[Event]:
        return visible([event for event in self.game.event_log if isinstance(event, Event)], visibility)


def visible(events: Iterable[Event], visibility: Visibility) -> list[Event]:
    """Return the events a caller with `visibility` gets: every event for a referee, and osrlib's player copy of each
    player event for a player."""
    if visibility is Visibility.REFEREE:
        return list(events)
    return [copy for event in events if (copy := player_copy(event)) is not None]


def ok(response: Any, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    return None if status == 204 else response.json()


def problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == code
    return body


def start(client: TestClient, **fields: Any) -> dict[str, Any]:
    """Start a barrow session from a party document with the test seed."""
    body = {"adventure_id": BARROW_ID, "party_document": party_to_document(roll_characters()), "seed": SEED} | fields
    return ok(client.post("/v1/sessions", json={key: value for key, value in body.items() if value is not None}), 201)


def send(client: TestClient, session_id: str, command: dict[str, Any], **params: Any) -> dict[str, Any]:
    return ok(client.post(f"/v1/sessions/{session_id}/commands", json=command, params=params))


def split_handles(referee: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    """Return a referee view without `feature_handles`, and the feature references that have a handle.

    The server gives each session a random handle key, so its handles differ from the handles of an
    oracle that starts with the same seed. Everything else in the two views is equal.
    """
    rest = {key: value for key, value in referee.items() if key != "feature_handles"}
    handles = referee["feature_handles"]
    assert all(handle.startswith("feature:") for handle in handles.values())
    assert len(set(handles.values())) == len(handles)
    return rest, set(handles)


def state(client: TestClient, session_id: str) -> dict[str, Any]:
    """Return what a refused request must leave as it was."""
    return {
        "info": ok(client.get(f"/v1/sessions/{session_id}")),
        "view": ok(client.get(f"/v1/sessions/{session_id}/view")),
        "events": ok(client.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["total"],
    }


# Starting sessions


def test_a_session_from_stored_characters_plays_as_osrlib_does(player: TestClient, referee: TestClient) -> None:
    ash, bree = store_characters(referee)
    body = {"adventure_id": BARROW_ID, "character_ids": [bree, ash], "seed": SEED}
    session = ok(referee.post("/v1/sessions", json=body), 201)
    assert set(session) == INFO_KEYS
    assert session["id"].startswith("ses_") and len(session["id"]) == 26
    assert (session["name"], session["adventure_id"], session["adventure_name"]) == (
        BARROW.name,
        BARROW_ID,
        BARROW.name,
    )
    assert (session["mode"], session["ended"], session["revision"]) == ("town", False, 0)
    assert session["clock"] == {"rounds": 0, "turns": 0, "days": 0}
    assert (session["schema_version"], session["engine_version"]) == (SCHEMA_VERSION, engine_version())
    assert session["created_at"] == session["updated_at"]

    ash_character, bree_character = roll_characters()
    oracle = Oracle([bree_character, ash_character])
    assert ok(player.get(f"/v1/sessions/{session['id']}/view")) == oracle.view()
    assert [member["name"] for member in oracle.view()["party"]] == ["Bree", "Ash"]
    for command in [*ROUTE, NORTH]:
        assert send(player, session["id"], command) == oracle.execute(command)
    assert split_handles(ok(referee.get(f"/v1/sessions/{session['id']}/referee-view"))) == split_handles(
        oracle.view(Visibility.REFEREE)
    )


def test_a_player_session_draws_its_seed(player: TestClient) -> None:
    ids = create_characters(player)
    body = {"adventure_id": BARROW_ID, "character_ids": ids, "name": "Mine"}
    session = ok(player.post("/v1/sessions", json=body), 201)
    assert session["name"] == "Mine"
    assert send(player, session["id"], ENTER)["accepted"]


def test_a_character_can_join_twice(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    session = ok(referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": [ash, ash]}), 201)
    party = ok(referee.get(f"/v1/sessions/{session['id']}/view"))["party"]
    assert [member["id"] for member in party] == ["character-0001", "character-0002"]


def test_a_player_cannot_choose_the_seed_or_send_a_party_document(player: TestClient) -> None:
    ids = create_characters(player)
    seeded = {"adventure_id": BARROW_ID, "character_ids": ids, "seed": 1}
    problem(player.post("/v1/sessions", json=seeded), 403, "referee_required")
    documented = {"adventure_id": BARROW_ID, "party_document": party_to_document(roll_characters())}
    problem(player.post("/v1/sessions", json=documented), 403, "referee_required")
    assert ok(player.get("/v1/sessions"))["total"] == 0


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"character_ids": ["chr_x"], "party_document": {"kind": "party"}},
        {"character_ids": ["chr_x"], "sede": 1},
        {"character_ids": ["chr_x"], "seed": -1},
        {"character_ids": ["chr_x"], "seed": 2**53},
        {"character_ids": ["chr_x"], "ruleset": {"encumbrance": "heavy"}},
        {"character_ids": ["chr_x"], "ruleset": {"no_such_rule": True}},
        {"character_ids": ["chr_x"], "name": ""},
    ],
)
def test_a_malformed_session_request_is_a_validation_error(referee: TestClient, fields: dict[str, Any]) -> None:
    problem(referee.post("/v1/sessions", json={"adventure_id": BARROW_ID} | fields), 422, "validation_error")


def test_a_party_osrlib_refuses_is_party_invalid(referee: TestClient) -> None:
    problem(referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": []}), 422, "party_invalid")
    empty = {"kind": "party", "schema_version": SCHEMA_VERSION, "engine_version": engine_version()}
    empty_party = {"adventure_id": BARROW_ID, "party_document": empty | {"payload": {"characters": []}}}
    problem(referee.post("/v1/sessions", json=empty_party), 422, "party_invalid")
    twin = roll_characters()[0].model_copy(update={"id": "character-0002"})
    twins = {"adventure_id": BARROW_ID, "party_document": party_to_document([twin, twin])}
    problem(referee.post("/v1/sessions", json=twins), 422, "party_invalid")
    broken = {"adventure_id": BARROW_ID, "party_document": {"kind": "save", "payload": {}}}
    problem(referee.post("/v1/sessions", json=broken), 422, "content_invalid")
    assert ok(referee.get("/v1/sessions"))["total"] == 0


def test_osrlib_skips_an_id_a_party_document_member_has(referee: TestClient) -> None:
    first, second = roll_characters()
    document = party_to_document([first, second.model_copy(update={"id": "character-0001"})])
    session = ok(referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, "party_document": document}), 201)
    party = ok(referee.get(f"/v1/sessions/{session['id']}/view"))["party"]
    assert [member["id"] for member in party] == ["character-0002", "character-0001"]


def test_unknown_adventures_and_characters_are_404(referee: TestClient, other: TestClient) -> None:
    ash, _ = store_characters(referee)
    for body, missing, resource in (
        ({"adventure_id": "adv_" + "x" * 22, "character_ids": [ash]}, "adv_" + "x" * 22, "adventure"),
        ({"adventure_id": "builtin-nope", "character_ids": [ash]}, "builtin-nope", "adventure"),
        ({"adventure_id": BARROW_ID, "character_ids": [ash, "chr_missing"]}, "chr_missing", "character"),
    ):
        found = problem(referee.post("/v1/sessions", json=body), 404, "not_found")
        assert (found["resource"], found["id"]) == (resource, missing)
    borrowed = problem(
        other.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": [ash]}), 404, "not_found"
    )
    assert borrowed["id"] == ash


def test_a_ruleset_reaches_osrlib(referee: TestClient) -> None:
    rules = Ruleset(individual_initiative=True)
    session = start(referee, ruleset={"individual_initiative": True})
    assert ok(referee.get(f"/v1/sessions/{session['id']}/referee-view"))["ruleset"] == rules.model_dump(mode="json")
    plain = start(referee)
    assert ok(referee.get(f"/v1/sessions/{plain['id']}/referee-view"))["ruleset"] == Ruleset().model_dump(mode="json")
    # A client sends a table's whole ruleset, with the creation house rules in it, and the session keeps it.
    house = Ruleset(ability_score_method="4d6_drop_lowest", max_hp_at_first_level=True)
    table = start(referee, ruleset=house.model_dump(mode="json"))
    assert ok(referee.get(f"/v1/sessions/{table['id']}/referee-view"))["ruleset"] == house.model_dump(mode="json")


# Session info


def test_info_follows_play_and_rename_keeps_the_game(referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    for command in ROUTE:
        send(referee, session["id"], command)
        oracle.execute(command)
    current = ok(referee.get(f"/v1/sessions/{session['id']}"))
    clock = GameClock(rounds=oracle.game.clock.rounds)
    assert current["clock"] == {"rounds": clock.rounds, "turns": clock.turns, "days": clock.days}
    assert (current["mode"], current["revision"], current["created_at"]) == ("exploring", 5, session["created_at"])
    renamed = ok(referee.patch(f"/v1/sessions/{session['id']}", json={"name": "Second delve"}))
    assert renamed == current | {"name": "Second delve"}
    assert ok(referee.get(f"/v1/sessions/{session['id']}")) == renamed
    problem(referee.patch(f"/v1/sessions/{session['id']}", json={"name": "x", "nmae": "y"}), 422, "validation_error")
    problem(referee.patch(f"/v1/sessions/{session['id']}", json={}), 422, "validation_error")


def test_a_rename_in_another_application_shows_at_once(referee: TestClient, player: TestClient) -> None:
    session = start(referee)
    send(player, session["id"], ENTER)
    ok(referee.patch(f"/v1/sessions/{session['id']}", json={"name": "Renamed"}))
    assert ok(player.get(f"/v1/sessions/{session['id']}"))["name"] == "Renamed"
    assert send(player, session["id"], EAST)["revision"] == 2


def test_list_pages_and_filters_by_mode(referee: TestClient) -> None:
    first = start(referee, name="Stays in town")
    second = start(referee, name="Goes in")
    send(referee, second["id"], ENTER)
    every = ok(referee.get("/v1/sessions"))
    assert [item["id"] for item in every["items"]] == [second["id"], first["id"]]
    assert (every["total"], every["limit"], every["offset"]) == (2, 50, 0)
    assert every["items"][0] == ok(referee.get(f"/v1/sessions/{second['id']}"))
    exploring = ok(referee.get("/v1/sessions", params={"mode": "exploring"}))
    assert ([item["id"] for item in exploring["items"]], exploring["total"]) == ([second["id"]], 1)
    assert ok(referee.get("/v1/sessions", params={"mode": "victory"}))["items"] == []
    page = ok(referee.get("/v1/sessions", params={"limit": 1, "offset": 1}))
    assert [item["id"] for item in page["items"]] == [first["id"]]
    problem(referee.get("/v1/sessions", params={"mode": "flying"}), 422, "validation_error")


def test_delete_removes_the_session_in_every_application(referee: TestClient, player: TestClient) -> None:
    session = start(referee)
    session_id = session["id"]
    send(player, session_id, ENTER)
    send(referee, session_id, EAST)
    ok(referee.delete(f"/v1/sessions/{session_id}"), 204)
    for client in (referee, player):
        for response in (
            client.get(f"/v1/sessions/{session_id}"),
            client.get(f"/v1/sessions/{session_id}/view"),
            client.get(f"/v1/sessions/{session_id}/events"),
            client.post(f"/v1/sessions/{session_id}/commands", json=WEST),
            client.delete(f"/v1/sessions/{session_id}"),
        ):
            assert problem(response, 404, "not_found")["id"] == session_id
    assert ok(player.get("/v1/sessions"))["total"] == 0


# Commands


def test_the_commands_endpoint_lists_by_mode_and_role(player: TestClient, referee: TestClient) -> None:
    session = start(referee)

    def expected(mode: SessionMode, *, play_only: bool) -> list[dict[str, str]]:
        listed = []
        for command_class in ALL_COMMAND_CLASSES:
            command_type = command_class.model_fields["command_type"].default
            kind = command_kind(command_type).value
            if mode in command_class.allowed_modes_under(Ruleset()) and (kind == "play" or not play_only):
                listed.append({"command_type": command_type, "kind": kind})
        return listed

    for revision, mode in ((0, SessionMode.TOWN), (1, SessionMode.EXPLORING)):
        as_player = ok(player.get(f"/v1/sessions/{session['id']}/commands"))
        assert as_player == {"mode": mode.value, "revision": revision, "commands": expected(mode, play_only=True)}
        as_referee = ok(referee.get(f"/v1/sessions/{session['id']}/commands"))
        assert as_referee["commands"] == expected(mode, play_only=False)
        send(referee, session["id"], ENTER)


def test_the_new_commands_reach_each_role(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    as_player = ok(player.get(f"/v1/sessions/{session['id']}/commands"))["commands"]
    as_referee = ok(referee.get(f"/v1/sessions/{session['id']}/commands"))["commands"]
    for play in ("exchange_coins", "take_items", "set_party_columns"):
        assert {"command_type": play, "kind": "play"} in as_player
        assert {"command_type": play, "kind": "play"} in as_referee
    for referee_only in ("set_carrying_treasure", "set_trap_state"):
        assert {"command_type": referee_only, "kind": "referee"} in as_referee
        assert all(choice["command_type"] != referee_only for choice in as_player)


def test_an_exchange_of_coins_is_osrlibs(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    member = ok(player.get(f"/v1/sessions/{session['id']}/view"))["party"][0]
    purse = member["inventory"]["purse"]
    assert purse["gp"] > 3

    # osrlib refuses an exchange that doesn't come out exactly, and says how much would.
    inexact = {"command_type": "exchange_coins", "character_id": member["id"], "coins": {"gp": 3}, "into": "pp"}
    before = state(player, session["id"])
    refused = send(player, session["id"], inexact)
    assert refused == oracle.execute(inexact)
    assert refused["accepted"] is False
    assert [rejection["code"] for rejection in refused["rejections"]] == ["town.exchange.inexact"]
    assert state(player, session["id"]) == before

    fewest = inexact | {"coins": purse, "into": "fewest"}
    outcome = send(player, session["id"], fewest, include="view")
    assert outcome == oracle.execute(fewest) | {"view": outcome["view"]}
    assert outcome["accepted"] and outcome["revision"] == 1
    [exchanged] = outcome["events"]
    assert (exchanged["event_type"], exchanged["character_id"]) == ("coins_exchanged", member["id"])
    after = outcome["view"]["party"][0]
    assert after["inventory"]["purse"] == exchanged["received"]
    assert after["encumbrance"] == build_player_view(oracle.game).party[0].model_dump(mode="json")["encumbrance"]

    # osrlib exchanges coins only in town.
    send(player, session["id"], ENTER)
    oracle.execute(ENTER)
    outside = send(player, session["id"], fewest)
    assert outside == oracle.execute(fewest)
    assert [rejection["code"] for rejection in outside["rejections"]] == ["session.command.wrong_mode"]


def test_a_referee_sets_whether_a_member_carries_treasure(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    judged = {"command_type": "set_carrying_treasure", "character_id": "character-0001", "carrying": True}

    before = state(player, session["id"])
    problem(player.post(f"/v1/sessions/{session['id']}/commands", json=judged), 403, "referee_command")
    assert state(player, session["id"]) == before

    outcome = send(referee, session["id"], judged, include="view")
    assert outcome == oracle.execute(judged) | {"view": outcome["view"]}
    assert [event["event_type"] for event in outcome["events"]] == ["carrying_treasure_set"]
    member = outcome["view"]["party"][0]
    expected = build_player_view(oracle.game).party[0]
    assert member["encumbrance"]["carrying_treasure"] is True
    assert member["movement_rate_feet"] == expected.movement_rate_feet

    unknown = judged | {"character_id": "character-0099"}
    refused = send(referee, session["id"], unknown)
    assert refused == oracle.execute(unknown)
    assert [rejection["code"] for rejection in refused["rejections"]] == ["session.command.unknown_member"]


def barrow_with_guard_room(**changes: Any) -> Adventure:
    """Return the barrow with fields of its guard room, the area two steps east of the entrance, changed."""
    dungeon = BARROW.dungeons[0]
    level = dungeon.levels[0]
    guard_room, *others = level.areas
    areas = (guard_room.model_copy(update=changes), *others)
    levels = (level.model_copy(update={"areas": areas}), *dungeon.levels[1:])
    return BARROW.model_copy(update={"dungeons": (dungeon.model_copy(update={"levels": levels}),)})


TRAPPED = barrow_with_guard_room(
    encounter=None, trap=TrapSpec(kind="room", trigger="enter", effect=TrapEffect(damage_dice="1d2"))
)
"""The barrow with a room trap and no goblins in its guard room."""
DISARM = {
    "command_type": "set_trap_state",
    "dungeon_id": "barrow",
    "level_number": 1,
    "area_id": "guard_room",
    "state": "disarmed",
}


def test_a_referee_sets_a_trap_state(player: TestClient, referee: TestClient) -> None:
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(TRAPPED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=TRAPPED)

    before = state(player, session_id)
    refused = problem(player.post(f"/v1/sessions/{session_id}/commands", json=DISARM), 403, "referee_command")
    assert refused["command_type"] == "set_trap_state"
    assert state(player, session_id) == before

    outcome = send(referee, session_id, DISARM)
    assert outcome == oracle.execute(DISARM)
    assert (outcome["accepted"], outcome["revision"], outcome["events"]) == (True, 1, [])
    # The ruling's event has referee visibility, so it reaches a referee who asks for it and never a player.
    events = f"/v1/sessions/{session_id}/events"
    [ruling] = ok(referee.get(events, params={"visibility": "referee"}))["events"]
    assert ruling == oracle.log(Visibility.REFEREE)[0].model_dump(mode="json")
    assert (ruling["event_type"], ruling["trap_ref"], ruling["state"]) == (
        "trap_state_set",
        "barrow:1:guard_room",
        "disarmed",
    )
    assert ok(player.get(events))["total"] == 0

    # A disarmed trap never springs.
    for command in (ENTER, EAST):
        moved = send(player, session_id, command)
        assert moved == oracle.execute(command)
        assert all(event["event_type"] != "trap" for event in moved["events"])

    for command, code in (
        (DISARM | {"area_id": "shrine"}, "session.command.no_trap"),
        (DISARM | {"area_id": "crypt"}, "session.command.unknown_area"),
        (DISARM | {"level_number": 9}, "session.command.unknown_location"),
    ):
        rejected = send(referee, session_id, command)
        assert rejected == oracle.execute(command)
        assert (rejected["accepted"], [rejection["code"] for rejection in rejected["rejections"]]) == (False, [code])


def test_a_refused_command_is_a_200_that_changes_nothing(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    send(player, session["id"], ENTER)
    before = state(player, session["id"])
    document = database(referee).get_session_with_document("game", session["id"])
    outcome = send(player, session["id"], NORTH)
    assert outcome["accepted"] is False and outcome["rejections"] and outcome["events"] == outcome["messages"] == []
    assert outcome["revision"] == 1
    assert state(player, session["id"]) == before
    assert database(referee).get_session_with_document("game", session["id"]) == document


@pytest.mark.parametrize(
    "body",
    [
        {"command_type": "no_such_command"},
        {"command_type": "move_party"},
        {"command_type": "move_party", "direction": "up"},
        {"direction": "north"},
        ["move_party"],
        {"command_type": 5},
        {"command_type": None},
        {"command_type": ["move_party"]},
        {"command_type": {"move_party": True}},
        {"command_type": "move_party", "direction": 5},
        {"command_type": "move_party", "direction": ["east"]},
        {"command_type": "use_item", "character_id": 1, "item_id": "torch"},
        {"command_type": "use_item", "character_id": "character-0001", "item_id": "torch", "targets": "monster-0001"},
        {"command_type": "search", "character_id": "character-0001", "kind": None},
        {"command_type": "resolve_battle_round", "declarations": {}},
        {"command_type": "resolve_battle_round", "declarations": "hold"},
        {"command_type": "resolve_battle_round", "declarations": [["character-0001", "hold"]]},
        {
            "command_type": "resolve_battle_round",
            "declarations": [{"character_id": "character-0001", "action": "attack", "target_group_id": ["group-1"]}],
        },
        {"command_type": "prepare_spells", "character_id": "character-0001", "selections": {"spell_id": "sleep"}},
        {"command_type": "grant_item", "character_id": "character-0001", "item_id": "torch", "quantity": "many"},
    ],
)
def test_an_unknown_or_malformed_command_is_422(player: TestClient, referee: TestClient, body: Any) -> None:
    session = start(referee)
    before = state(player, session["id"])
    problem(player.post(f"/v1/sessions/{session['id']}/commands", json=body), 422, "validation_error")
    assert state(player, session["id"]) == before


def test_an_unknown_command_type_gets_a_short_message(referee: TestClient) -> None:
    session = start(referee)
    refused = problem(
        referee.post(f"/v1/sessions/{session['id']}/commands", json={"command_type": "fly"}), 422, "validation_error"
    )
    [error] = refused["errors"]
    assert error["type"] == "union_tag_invalid"
    assert error["msg"] == "'fly' isn't a value that 'command_type' accepts."


def test_a_long_unknown_command_type_is_cut_in_the_message(referee: TestClient) -> None:
    session = start(referee)
    refused = problem(
        referee.post(f"/v1/sessions/{session['id']}/commands", json={"command_type": "x" * 500}),
        422,
        "validation_error",
    )
    [error] = refused["errors"]
    assert error["msg"] == f"'{'x' * 61}...' isn't a value that 'command_type' accepts."


def test_a_command_with_no_command_type_gets_a_short_message(referee: TestClient) -> None:
    session = start(referee)
    refused = problem(
        referee.post(f"/v1/sessions/{session['id']}/commands", json={"direction": "north"}), 422, "validation_error"
    )
    [error] = refused["errors"]
    assert error["type"] == "union_tag_not_found"
    assert error["msg"] == "The body needs 'command_type'."


def test_an_unknown_field_in_a_command_is_ignored(referee: TestClient) -> None:
    session = start(referee)
    assert send(referee, session["id"], ENTER | {"from_a_newer_client": 1}) == Oracle(roll_characters()).execute(ENTER)


@pytest.mark.parametrize(
    "command",
    [
        JOURNAL,
        NOTE,
        {"command_type": "set_flag", "key": "cheat", "value": True},
        {"command_type": "set_carrying_treasure", "character_id": "character-0001", "carrying": True},
    ],
)
def test_a_player_cannot_send_a_referee_command(player: TestClient, referee: TestClient, command: Any) -> None:
    session = start(referee)
    before = state(player, session["id"])
    refused = problem(player.post(f"/v1/sessions/{session['id']}/commands", json=command), 403, "referee_command")
    assert refused["command_type"] == command["command_type"]
    assert state(player, session["id"]) == before
    assert send(referee, session["id"], command)["accepted"]


GRANT_VALUABLE = {
    "command_type": "grant_valuable",
    "character_id": "character-0001",
    "kind": "gem",
    "name": "Blue stone",
    "value_gp": 50,
}
SET_GROUP_MORALE = {"command_type": "set_group_morale", "group_id": "group-0001", "score": 12}


@pytest.mark.parametrize("command", [GRANT_VALUABLE, SET_GROUP_MORALE])
def test_a_player_cannot_send_the_referee_commands_of_osrlib_2_19(
    player: TestClient, referee: TestClient, command: Any
) -> None:
    session_id = start(referee)["id"]
    for step in (ENTER, EAST, EAST):
        assert send(referee, session_id, step)["accepted"]
    before = state(player, session_id)
    refused = problem(player.post(f"/v1/sessions/{session_id}/commands", json=command), 403, "referee_command")
    assert refused["command_type"] == command["command_type"]
    assert state(player, session_id) == before
    assert send(referee, session_id, command)["accepted"]


def test_referee_events_go_only_to_a_referee_who_asks(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    send(referee, session["id"], ENTER)
    oracle.execute(ENTER)
    as_player = send(referee, session["id"], NOTE)
    assert as_player["accepted"] and as_player["events"] == [] and as_player["messages"] == []
    oracle.execute(NOTE)
    as_referee = send(referee, session["id"], NOTE, visibility="referee")
    assert as_referee == oracle.execute(NOTE, Visibility.REFEREE)
    assert {event["visibility"] for event in as_referee["events"]} == {"referee"}

    before = state(player, session["id"])
    problem(
        player.post(f"/v1/sessions/{session['id']}/commands", json=EAST, params={"visibility": "referee"}),
        403,
        "referee_required",
    )
    assert state(player, session["id"]) == before
    problem(
        referee.post(f"/v1/sessions/{session['id']}/commands", json=EAST, params={"visibility": "x"}),
        422,
        "validation_error",
    )


def test_expected_revision(referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    assert send(referee, session["id"], ENTER, expected_revision=0) == oracle.execute(ENTER)
    stale = referee.post(f"/v1/sessions/{session['id']}/commands", json=EAST, params={"expected_revision": 0})
    assert problem(stale, 409, "revision_conflict")["revision"] == 1
    assert ok(referee.get(f"/v1/sessions/{session['id']}"))["revision"] == 1
    assert send(referee, session["id"], EAST, expected_revision=1) == oracle.execute(EAST)
    problem(
        referee.post(f"/v1/sessions/{session['id']}/commands", json=EAST, params={"expected_revision": -1}),
        422,
        "validation_error",
    )


def test_the_openapi_document_describes_every_command_and_event(client: TestClient) -> None:
    document = ok(client.get("/openapi.json"))
    operation = document["paths"]["/v1/sessions/{session_id}/commands"]["post"]
    union = operation["requestBody"]["content"]["application/json"]["schema"]
    schemas = document["components"]["schemas"]
    referenced = {entry["$ref"].rsplit("/", 1)[-1] for entry in union["oneOf"]}
    command_types = {schemas[name]["properties"]["command_type"].get("const") for name in referenced}
    assert command_types == {command.model_fields["command_type"].default for command in ALL_COMMAND_CLASSES}
    events = schemas["CommandOutcome"]["properties"]["events"]["items"]
    assert len(events["oneOf"]) > 50 and events["discriminator"]["propertyName"] == "event_type"
    assert operation["operationId"] == "send_command"


# Adding members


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


def preview(client: TestClient, session_id: str, declarations: list[dict[str, Any]]) -> Any:
    return client.post(f"/v1/sessions/{session_id}/battle-round/preview", json={"declarations": declarations})


def test_a_preview_is_osrlibs_and_changes_nothing(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    for command in TO_BATTLE:
        send(player, session["id"], command)
        oracle.execute(command)
    declarers = ok(player.get(f"/v1/sessions/{session['id']}/view"))["encounter"]["declarers"]
    before = state(player, session["id"])
    plans = [
        [],
        [{"character_id": declarers[0], "action": "attack", "target_group_id": "group-0001"}],
        [
            {"character_id": member, "action": "attack", "move": "close", "target_group_id": "group-0001"}
            for member in declarers
        ],
    ]
    for plan in plans:
        expected = preview_battle_round(oracle.game, [BattleDeclaration.model_validate(entry) for entry in plan])
        assert ok(preview(player, session["id"], plan)) == expected.model_dump(mode="json")
    assert state(player, session["id"]) == before
    # The preview takes no random number, so the round plays as it does in a session that never previewed.
    attack = {"command_type": "resolve_battle_round", "declarations": plans[2]}
    assert send(player, session["id"], attack) == oracle.execute(attack)


def test_a_preview_attributes_each_rejection_to_its_member(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    first, second = ok(player.get(f"/v1/sessions/{session['id']}/view"))["encounter"]["declarers"]
    plan = [
        {"character_id": first, "action": "hold"},
        {"character_id": second, "action": "attack", "target_group_id": "group-0001"},
    ]
    rejections = ok(preview(player, session["id"], plan))["rejections"]
    assert rejections[first] == []
    assert [rejection["code"] for rejection in rejections[second]] == ["combat.attack.out_of_reach"]
    assert rejections[second][0]["params"]["character"] == second
    # The refused round names the member too, so a client can attribute it without a preview.
    refused = send(player, session["id"], {"command_type": "resolve_battle_round", "declarations": plan})
    assert refused["accepted"] is False
    assert [rejection["params"]["character"] for rejection in refused["rejections"]] == [second]


def test_a_preview_outside_a_battle_is_409(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    found = problem(preview(player, session["id"], []), 409, "wrong_mode")
    assert found["mode"] == "town"
    assert found["required_mode"] == "battle"


@pytest.mark.parametrize(
    "plan",
    [
        [{"character_id": "character-0099", "action": "hold"}],
        [{"character_id": "character-0001", "action": "hold"}, {"character_id": "character-0001", "action": "hold"}],
    ],
)
def test_a_preview_of_a_member_who_cannot_declare_is_422(
    player: TestClient, referee: TestClient, plan: list[dict[str, Any]]
) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    problem(preview(player, session["id"], plan), 422, "declaration_invalid")


def candidate(member: str, target_ids: list[str], **declaration: Any) -> dict[str, Any]:
    """Return a `BattleCandidate` body that judges an `attack` by a member at group ids."""
    return {
        "declaration": {"character_id": member, "action": "attack"} | declaration,
        "target_field": "target_group_id",
        "target_ids": target_ids,
    }


def test_a_preview_judges_each_candidate_at_each_target(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    for command in TO_BATTLE:
        send(player, session["id"], command)
        oracle.execute(command)
    first, second = ok(player.get(f"/v1/sessions/{session['id']}/view"))["encounter"]["declarers"]
    plan = [{"character_id": second, "action": "hold"}]
    candidates = [
        candidate(first, ["group-0001", "group-0009"], move="close"),
        candidate(second, ["group-0001"]),
    ]
    body = {"declarations": plan, "candidates": candidates}
    found = ok(player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body))
    expected = preview_battle_round(
        oracle.game,
        [BattleDeclaration.model_validate(entry) for entry in plan],
        [BattleCandidate.model_validate(entry) for entry in candidates],
    )
    assert found == expected.model_dump(mode="json")
    closing, standing = found["candidates"]
    assert closing["rejections"]["group-0001"] == []
    assert [rejection["code"] for rejection in closing["rejections"]["group-0009"]] == [
        "battle.declaration.unknown_group"
    ]
    assert closing["attack_kinds"] == {"group-0001": "melee"}
    # The candidate takes the place of the member's planned `hold`, so the plan's own rejections don't change.
    assert [rejection["code"] for rejection in standing["rejections"]["group-0001"]] == ["combat.attack.out_of_reach"]
    assert found["rejections"] == {second: []}


def test_a_missile_candidate_is_judged_at_each_target_without_the_target_count(
    player: TestClient, referee: TestClient
) -> None:
    # osrlib 2.13.0 judged each target as the declaration's only target, so a caster with 3 missiles got
    # magic.cast.target_count at every target. osrlib 2.14.0 judges whether each target can take a missile.
    level = load_classes().get("magic_user").row(6)
    wren = Character(
        name="Wren",
        class_id="magic_user",
        race="human",
        level=6,
        xp=level.xp,
        scores=dict.fromkeys(AbilityScore, 10),
        alignment=Alignment.LAWFUL,
        max_hp=20,
        current_hp=20,
        spell_book=("magic_missile",),
        memorized_spells=(MemorizedSpell(spell_id="magic_missile"),),
    )
    session_id = start(referee, party_document=party_to_document([*roll_characters(), wren]))["id"]
    for command in TO_BATTLE[:3]:
        assert send(player, session_id, command)["accepted"]
    if ok(player.get(f"/v1/sessions/{session_id}"))["mode"] == "encounter":
        assert send(player, session_id, ENGAGE)["accepted"]
    battle = ok(player.get(f"/v1/sessions/{session_id}/view"))
    caster = battle["party"][2]
    assert caster["missile_counts"] == {"magic_missile": 3} and caster["id"] in battle["encounter"]["declarers"]
    monsters = [member["id"] for member in battle["encounter"]["groups"][0]["members"]]
    cast = {"character_id": caster["id"], "action": "cast", "spell_id": "magic_missile", "spell_mode": "missiles"}
    plan = [{"character_id": member, "action": "hold"} for member in battle["encounter"]["declarers"][:2]]
    body = {
        "declarations": [*plan, cast | {"targets": monsters[:1]}],
        "candidates": [{"declaration": cast, "target_field": "targets", "target_ids": [*monsters, "monster-0999"]}],
    }
    found = ok(player.post(f"/v1/sessions/{session_id}/battle-round/preview", json=body))
    [judgement] = found["candidates"]
    assert {target: judgement["rejections"][target] for target in monsters} == dict.fromkeys(monsters, [])
    assert [rejection["code"] for rejection in judgement["rejections"]["monster-0999"]] == ["magic.cast.unknown_target"]
    # The plan still refuses a declaration with fewer targets than the caster has missiles.
    [count] = found["rejections"][caster["id"]]
    assert (count["code"], count["params"]["expected"], count["params"]["supplied"]) == (
        "magic.cast.target_count",
        3,
        1,
    )


def test_a_preview_without_candidates_is_unchanged(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    plan = [{"character_id": "character-0001", "action": "attack", "target_group_id": "group-0001"}]
    without = ok(preview(player, session["id"], plan))
    assert without["candidates"] == []
    empty = {"declarations": plan, "candidates": []}
    assert ok(player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=empty)) == without


@pytest.mark.parametrize(
    ("candidates", "message"),
    [
        (
            [candidate("character-0001", ["group-0001"]), candidate("character-0099", ["group-0001"])],
            "candidate 1 for 'character-0099' names a member who isn't one of this round's declarers",
        ),
        (
            [candidate("character-0001", ["group-0001"], target_group_id="group-0001")],
            "candidate 0 for 'character-0001' already sets target_group_id",
        ),
        (
            [
                {
                    "declaration": {"character_id": "character-0002", "action": "use_item", "targets": ["a"]},
                    "target_field": "targets",
                    "target_ids": ["character-0001"],
                }
            ],
            "candidate 0 for 'character-0002' already sets targets",
        ),
        (
            [candidate("character-0001", ["group-0001", "group-0001"])],
            "candidate 0 for 'character-0001' repeats the target id 'group-0001'",
        ),
        (
            [{**candidate("character-0001", ["group-0001"]), "declaration": FIGHTING_WITHDRAWAL}],
            "candidate 0 for 'character-0001' makes a fighting_withdrawal, which can't be a candidate",
        ),
        (
            [
                {
                    **candidate("character-0001", ["group-0001"]),
                    "declaration": {"character_id": "character-0001", "action": "move", "move": "retreat"},
                }
            ],
            "candidate 0 for 'character-0001' makes a retreat, which can't be a candidate",
        ),
    ],
)
def test_a_malformed_candidate_is_422(
    player: TestClient, referee: TestClient, candidates: list[dict[str, Any]], message: str
) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    body = {"declarations": [], "candidates": candidates}
    response = player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body)
    found = problem(response, 422, "declaration_invalid")
    assert found["detail"] == f"osrlib can't judge the request: {message}"


@pytest.mark.parametrize(
    ("candidates", "error_type", "message"),
    [
        # One candidate more than the limit.
        (
            [candidate("character-0001", ["group-0001"])] * (MAX_PREVIEW_CANDIDATES + 1),
            "too_long",
            "List should have at most 64 items after validation, not 65",
        ),
        # One candidate and target pair more than the limit, over fewer candidates than the limit.
        (
            [candidate("character-0001", [f"group-{index:04}" for index in range(MAX_PREVIEW_CANDIDATE_TARGETS // 4)])]
            * 4
            + [candidate("character-0002", ["group-0001"])],
            "value_error",
            "Value error, the candidates list 257 target ids in all, and a preview judges at most 256",
        ),
    ],
)
def test_a_preview_over_a_candidate_limit_is_a_validation_error(
    referee: TestClient, candidates: list[dict[str, Any]], error_type: str, message: str
) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(referee, session["id"], command)
    body = {"declarations": [], "candidates": candidates}
    response = referee.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body)
    found = problem(response, 422, "validation_error")
    assert found["errors"] == [{"loc": ["body", "candidates"], "msg": message, "type": error_type}]


def test_a_preview_at_the_candidate_limits_is_judged(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    per_candidate = MAX_PREVIEW_CANDIDATE_TARGETS // MAX_PREVIEW_CANDIDATES
    candidates = [
        candidate(
            f"character-000{1 + index % 2}",
            [f"group-{index * per_candidate + offset:04}" for offset in range(per_candidate)],
        )
        for index in range(MAX_PREVIEW_CANDIDATES)
    ]
    body = {"declarations": [], "candidates": candidates}
    found = ok(player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body))
    assert sum(len(judgement["rejections"]) for judgement in found["candidates"]) == MAX_PREVIEW_CANDIDATE_TARGETS


@pytest.mark.parametrize(
    "body",
    [
        {"declarations": [{"character_id": "character-0001", "action": "hold"}] * (MAX_PARTY_SIZE + 1)},
        {"declarations": [], "candidates": [{"target_field": "target_group_id", "target_ids": []}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_field": "area"}]},
        {"declarations": [], "expected_revision": 3},
        {"declarations": [{"character_id": "character-0001", "action": "dance"}]},
        {},
        {"declarations": "hold"},
        {"declarations": {"character-0001": "hold"}},
        {"declarations": [{"character_id": 1, "action": "hold"}]},
        {"declarations": [], "candidates": {}},
        {"declarations": [], "candidates": [{"declaration": 5, "target_field": "targets", "target_ids": ["x"]}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_ids": "group-1"}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_ids": [1, 2]}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_field": None}]},
    ],
)
def test_a_malformed_preview_is_a_validation_error(referee: TestClient, body: dict[str, Any]) -> None:
    session = start(referee)
    response = referee.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body)
    problem(response, 422, "validation_error")


# Session rules


def bundled_spell(source_id: str, spell_id: str, name: str) -> SpellTemplate:
    """Return a copy of a built-in spell under a new id and name, as an adventure bundles one."""
    return load_spells().get(source_id).model_copy(update={"id": spell_id, "name": name})


GLIMMER = bundled_spell("magic_missile", "glimmer", "Glimmer")
BALM = bundled_spell("cure_light_wounds", "balm", "Balm")
WITCH = load_classes().get("magic_user").model_copy(update={"id": "witch", "name": "Witch"})


def start_with_custom_content(referee: TestClient) -> tuple[str, ClassDefinition]:
    """Start a session whose adventure bundles two spells, with a witch who has one of them in her book.

    Returns the session's id and the definition of the witch's class.
    """
    adventure = BARROW.model_copy(update={"spells": (GLIMMER, BALM)})
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(adventure)), 201)
    hex_the_witch = create_character(
        name="Hex",
        class_id=WITCH.id,
        custom_class=WITCH,
        alignment=Alignment.NEUTRAL,
        ruleset=Ruleset(),
        stream=RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM),
        spell_catalog=load_spells().model_copy(update={"spells": (*load_spells().spells, GLIMMER)}),
        starting_spell_ids=[GLIMMER.id],
    ).character
    party = party_to_document([*roll_characters(), hex_the_witch])
    session = start(referee, adventure_id=uploaded["id"], party_document=party)
    return session["id"], hex_the_witch.definition


def test_a_session_serves_the_spells_its_player_view_names(player: TestClient, referee: TestClient) -> None:
    session_id, _ = start_with_custom_content(referee)
    names = ok(player.get(f"/v1/sessions/{session_id}/view"))["spell_names"]
    assert names == {GLIMMER.id: GLIMMER.name}
    for caller in (player, referee):
        served = ok(caller.get(f"/v1/sessions/{session_id}/rules/spells/{GLIMMER.id}"))
        assert served == GLIMMER.model_dump(mode="json")
    problem(player.get(f"/v1/rules/spells/{GLIMMER.id}"), 404, "not_found")
    # A spell the view doesn't name gets the same answer whether the adventure bundles it, osrlib has it, or neither.
    answers = []
    for spell_id in (BALM.id, "fire_ball", "no_such_spell"):
        for caller in (player, referee):
            found = problem(caller.get(f"/v1/sessions/{session_id}/rules/spells/{spell_id}"), 404, "not_found")
            assert (found["resource"], found["id"]) == ("spell", spell_id)
            answers.append(found["detail"].replace(spell_id, "<id>"))
    assert len(set(answers)) == 1


def test_a_session_serves_a_bundled_spell_once_a_member_could_prepare_it(
    player: TestClient, referee: TestClient
) -> None:
    session_id, _ = start_with_custom_content(referee)
    path = f"/v1/sessions/{session_id}/rules/spells/{BALM.id}"
    before = ok(player.get(f"/v1/sessions/{session_id}/view"))
    cleric = next(member for member in before["party"] if member["class_id"] == "cleric")
    assert cleric["preparable_spells"] == [] and BALM.id not in before["spell_names"]
    problem(player.get(path), 404, "not_found")
    # A cleric gets a first spell slot at 2nd level, and osrlib then lists the spells the cleric could prepare.
    award = {"command_type": "award_xp", "character_id": cleric["id"], "amount": 2500}
    assert send(referee, session_id, award)["accepted"]
    after = ok(player.get(f"/v1/sessions/{session_id}/view"))
    cleric = next(member for member in after["party"] if member["class_id"] == "cleric")
    assert cleric["level"] == 2 and BALM.id in cleric["preparable_spells"]
    assert after["spell_names"][BALM.id] == BALM.name and after["spell_levels"][BALM.id] == BALM.level
    assert set(cleric["preparable_spells"]) <= set(after["spell_names"])
    for caller in (player, referee):
        assert ok(caller.get(path)) == BALM.model_dump(mode="json")
    for spell_id in cleric["preparable_spells"]:
        ok(player.get(f"/v1/sessions/{session_id}/rules/spells/{spell_id}"))


def test_a_session_serves_the_classes_of_its_party(player: TestClient, referee: TestClient) -> None:
    session_id, witch = start_with_custom_content(referee)
    party = ok(player.get(f"/v1/sessions/{session_id}/view"))["party"]
    assert [member["class_id"] for member in party] == ["fighter", "cleric", WITCH.id]
    path = f"/v1/sessions/{session_id}/rules/classes"
    assert ok(player.get(f"{path}/{WITCH.id}")) == witch.model_dump(mode="json")
    assert ok(player.get(f"{path}/{WITCH.id}"))["name"] == party[2]["class_name"]
    assert ok(player.get(f"{path}/cleric")) == ok(player.get("/v1/rules/classes/cleric"))
    problem(player.get(f"/v1/rules/classes/{WITCH.id}"), 404, "not_found")
    for class_id in ("thief", "no_such_class"):
        found = problem(referee.get(f"{path}/{class_id}"), 404, "not_found")
        assert (found["resource"], found["id"]) == ("class", class_id)


def test_session_rules_change_nothing(player: TestClient, referee: TestClient) -> None:
    session_id, _ = start_with_custom_content(referee)
    before = state(player, session_id)
    ok(player.get(f"/v1/sessions/{session_id}/rules/spells/{GLIMMER.id}"))
    ok(player.get(f"/v1/sessions/{session_id}/rules/classes/{WITCH.id}"))
    assert state(player, session_id) == before


# Views and events


def test_the_views_equal_osrlib_and_the_referee_view_is_for_referees(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    for command in ROUTE:
        send(player, session["id"], command)
        oracle.execute(command)
        assert ok(player.get(f"/v1/sessions/{session['id']}/view")) == oracle.view()
    problem(player.get(f"/v1/sessions/{session['id']}/referee-view"), 403, "referee_required")
    assert split_handles(ok(referee.get(f"/v1/sessions/{session['id']}/referee-view"))) == split_handles(
        oracle.view(Visibility.REFEREE)
    )


def test_the_event_log_pages_by_visibility(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    path = f"/v1/sessions/{session['id']}/events"
    assert ok(player.get(path)) == {"events": [], "messages": [], "next_after": 0, "total": 0}
    oracle = Oracle(roll_characters())
    for command in [*ROUTE, NOTE, EAST, NOTE]:
        send(referee, session["id"], command)
        oracle.execute(command)
    shown, everything = oracle.log(), oracle.log(Visibility.REFEREE)
    assert len(everything) > len(shown) > 4

    def page(client: TestClient, **params: Any) -> dict[str, Any]:
        return ok(client.get(path, params=params))

    middle = page(player, after=2, limit=3)
    assert middle == {
        "events": [event.model_dump(mode="json") for event in shown[2:5]],
        "messages": [format_message(event) for event in shown[2:5]],
        "next_after": 5,
        "total": len(shown),
    }
    every = page(referee, visibility="referee", limit=500)
    assert every["events"] == [event.model_dump(mode="json") for event in everything]
    assert every["messages"] == [format_message(event) for event in everything]
    assert page(referee, limit=500)["events"] == [event.model_dump(mode="json") for event in shown]
    end = len(shown)
    assert page(player, after=end + 10) == {"events": [], "messages": [], "next_after": end + 10, "total": end}
    problem(player.get(path, params={"visibility": "referee"}), 403, "referee_required")
    for params in ({"limit": 0}, {"limit": 501}, {"after": -1}):
        problem(player.get(path, params=params), 422, "validation_error")


def test_a_player_never_receives_the_seed_or_a_referee_event(player: TestClient, referee: TestClient) -> None:
    session = start(referee, seed=BIG_SEED)
    session_id = session["id"]
    bodies = []
    for command in ROUTE:
        bodies.append(player.post(f"/v1/sessions/{session_id}/commands", json=command).text)
        send(referee, session_id, NOTE)
        for path in ("", "/view", "/commands", "/events?limit=500"):
            bodies.append(player.get(f"/v1/sessions/{session_id}{path}").text)
    bodies.append(player.get("/v1/sessions").text)
    assert str(BIG_SEED) not in "\n".join(bodies)
    log = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["events"]
    assert log and all(event["visibility"] == "player" for event in log)
    assert "master_seed" not in ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))


def test_a_player_never_receives_the_keyed_area_records(player: TestClient, referee: TestClient) -> None:
    # osrlib 2.17.0 saves which keyed areas' monsters the party has met, which area it last entered, and the cell it
    # entered an encounter's area from. Only the save document has them.
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    bodies = []
    saved = ""
    for command in (ENTER, EAST, EAST, {"command_type": "evade", "drop": "none"}):
        outcome = send(player, session_id, command, include="view")
        assert outcome == oracle.execute(command) | {"view": outcome["view"]}
        bodies.append(json.dumps(outcome))
        for path in ("", "/view", "/events?limit=500"):
            bodies.append(player.get(f"/v1/sessions/{session_id}{path}").text)
        if oracle.game.mode is SessionMode.ENCOUNTER:
            saved = json.dumps(save_game(oracle.game))
    evaded = json.loads(bodies[-4])
    assert evaded["events"][-1]["event_type"] == "party_moved", "precondition: the party evades and moves back"
    assert evaded["view"]["location"]["position"] == [1, 0]
    for key in ("keyed_groups", "entry_checked_area", "entered_from"):
        assert key in saved
        assert all(key not in body for body in bodies)


DOPPELGANGER = (
    load_monsters()
    .get("goblin")
    .model_copy(
        update={"id": "barrow_doppelganger", "name": "Doppelganger", "family_id": "goblin", "display_name": "goblin"}
    )
)
"""A bundled monster that the players see as a goblin, as osrlib-python issue 511 describes."""
_GUARDS = BARROW.dungeons[0].levels[0].areas[0].encounter
assert _GUARDS is not None
DISGUISED = barrow_with_guard_room(
    encounter=_GUARDS.model_copy(
        update={
            "monsters": (_GUARDS.monsters[0].model_copy(update={"template_id": DOPPELGANGER.id, "count_fixed": 1}),)
        }
    )
).model_copy(update={"monsters": (DOPPELGANGER,)})
"""The barrow with the doppelganger alone in its guard room."""


def slay_the_doppelganger(client: TestClient, session_id: str, oracle: Oracle, **params: Any) -> list[dict[str, Any]]:
    """Fight the doppelganger with the test seed, which slays it in the first round, and return each outcome."""
    outcomes = []
    for command in TO_BATTLE:
        outcome = send(client, session_id, command, include="view", **params)
        assert outcome == oracle.execute(command, Visibility(params.get("visibility", "player"))) | {
            "view": outcome["view"]
        }
        outcomes.append(outcome)
    declarers = outcomes[-1]["view"]["encounter"]["declarers"]
    attack = {
        "command_type": "resolve_battle_round",
        "declarations": [
            {"character_id": member, "action": "attack", "move": "close", "target_group_id": "group-0001"}
            for member in declarers
        ],
    }
    outcome = send(client, session_id, attack, **params)
    assert outcome == oracle.execute(attack, Visibility(params.get("visibility", "player")))
    return [*outcomes, outcome]


def defeat_in(page: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Return the one `monster_defeated` event of a command outcome or an event page, and its message."""
    [index] = [index for index, event in enumerate(page["events"]) if event["event_type"] == "monster_defeated"]
    return page["events"][index], page["messages"][index]


def test_a_player_never_receives_a_disguised_monsters_template(player: TestClient, referee: TestClient) -> None:
    # osrlib 2.15.0 put the true template in every player's monster_defeated event and in its message.
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(DISGUISED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=DISGUISED)
    outcomes = slay_the_doppelganger(player, session_id, oracle)
    defeated, line = defeat_in(outcomes[-1])
    assert (defeated["template_id"], defeated["xp"], defeated["family_id"]) == ("", 0, "goblin")
    assert defeated["group_id"] == "group-0001"
    assert line == "monster-0001 (goblin) is slain."
    events = f"/v1/sessions/{session_id}/events"
    log = ok(player.get(events, params={"limit": 500}))
    assert defeat_in(log) == (defeated, line)
    bodies = [json.dumps(outcomes), json.dumps(log), player.get(f"/v1/sessions/{session_id}/view").text]
    assert "doppelganger" not in "\n".join(bodies).lower()

    # A referee who asks for referee visibility gets the event as osrlib emitted it, on both routes.
    true_defeat, true_line = defeat_in(ok(referee.get(events, params={"visibility": "referee", "limit": 500})))
    assert (true_defeat["template_id"], true_defeat["family_id"]) == (DOPPELGANGER.id, "goblin")
    assert true_defeat["xp"] > 0
    assert DOPPELGANGER.id in true_line
    other = start(referee, adventure_id=uploaded["id"])["id"]
    referee_outcomes = slay_the_doppelganger(
        referee, other, Oracle(roll_characters(), adventure=DISGUISED), visibility="referee"
    )
    assert defeat_in(referee_outcomes[-1]) == (true_defeat, true_line)


def without_area_handles(outcome: dict[str, Any]) -> dict[str, Any]:
    """Return a command outcome with the `area_handle` of each event left out."""
    return outcome | {"events": [{k: v for k, v in event.items() if k != "area_handle"} for event in outcome["events"]]}


def test_a_player_never_receives_a_trapped_areas_id(player: TestClient, referee: TestClient) -> None:
    # osrlib 2.15.0 put the trapped area's authored id in every player's trap event and in its message.
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(TRAPPED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=TRAPPED)
    for command in (ENTER, EAST):
        assert send(player, session_id, command) == oracle.execute(command)
    # The test seed springs the trap as the party first walks into the guard room.
    outcome = send(player, session_id, EAST, include="view")
    # The server's handle key is random, so its area handles differ from the oracle's.
    expected = oracle.execute(EAST) | {"view": outcome["view"]}
    assert without_area_handles(outcome) == without_area_handles(expected)
    [index] = [index for index, event in enumerate(outcome["events"]) if event["event_type"] == "trap"]
    sprung, line = outcome["events"][index], outcome["messages"][index]
    [guard_room] = outcome["view"]["explored"][0]["areas"]
    assert (sprung["code"], sprung["trap_ref"], sprung["area_handle"]) == (
        "exploration.trap.sprung",
        "",
        guard_room["handle"],
    )
    assert guard_room["trap_state"] == "sprung"
    assert line == "A trap springs on character-0001!"
    events = f"/v1/sessions/{session_id}/events"
    log = ok(player.get(events))
    assert sprung in log["events"]
    # The view names an area by its id once the party enters it, and so does the location_entered event. No other
    # event or message names it.
    assert guard_room["id"] == "guard_room"
    naming = [
        (event["event_type"], message)
        for event, message in zip(log["events"], log["messages"], strict=True)
        if "guard_room" in json.dumps(event) or "guard_room" in message
    ]
    assert naming == [("location_entered", 'The party enters the area "Guard room" (level 1).')]
    as_referee = ok(referee.get(events, params={"visibility": "referee"}))["events"]
    [true_trap] = [event for event in as_referee if event["event_type"] == "trap"]
    assert true_trap == sprung | {"trap_ref": "barrow:1:guard_room"}


def test_the_player_copies_keep_the_event_cursor(player: TestClient, referee: TestClient) -> None:
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(DISGUISED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=DISGUISED)
    slay_the_doppelganger(player, session_id, oracle)
    logged = [event for event in oracle.game.event_log if isinstance(event, Event)]
    # The log has events that the copy changes, and the cursor counts them as a filter on visibility does.
    filtered = [event for event in logged if event.visibility is Visibility.PLAYER]
    assert any(player_copy(event) != event for event in filtered)
    path = f"/v1/sessions/{session_id}/events"
    starts = range(0, len(filtered) + 4, 4)
    pages = [ok(player.get(path, params={"after": after, "limit": 4})) for after in starts]
    assert {page["total"] for page in pages} == {len(filtered)}
    assert [page["next_after"] for page in pages] == [after + len(filtered[after : after + 4]) for after in starts]
    assert [event for page in pages for event in page["events"]] == [
        event.model_dump(mode="json") for event in visible(logged, Visibility.PLAYER)
    ]
    assert len(visible(logged, Visibility.PLAYER)) == len(filtered)


def test_a_player_gets_only_the_type_and_code_of_an_unknown_event(
    player: TestClient, referee: TestClient, keyed_settings: Settings
) -> None:
    # A newer osrlib can write an event type this osrlib has no class for, and load_game leaves it as a dict.
    session_id = start(referee)["id"]
    send(referee, session_id, ENTER)
    future = {"event_type": "from_the_future", "code": "future.thing.happened"}
    unknown = [
        future | {"visibility": "player", "area_id": "lich_crypt"},
        future | {"visibility": "referee", "area_id": "lich_crypt"},
        future | {"area_id": "lich_crypt"},
    ]
    stored = database(referee).get_session_with_document("game", session_id)
    assert stored is not None
    document = copy.deepcopy(stored.document)
    document["payload"]["event_log"].extend(unknown)
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute(
            "UPDATE sessions SET document = ?, revision = revision + 1 WHERE id = ?", (json.dumps(document), session_id)
        )
    path = f"/v1/sessions/{session_id}/events"
    known = ok(player.get(path, params={"limit": 500}))["total"] - 1
    as_player = ok(player.get(path, params={"after": known}))
    assert as_player == {
        "events": [future | {"visibility": "player"}],
        "messages": ["future.thing.happened"],
        "next_after": known + 1,
        "total": known + 1,
    }
    everything = ok(referee.get(path, params={"visibility": "referee", "limit": 500}))
    assert everything["events"][-3:] == unknown
    assert everything["messages"][-3:] == ["future.thing.happened"] * 3


# Durability and concurrency


def test_a_rebuilt_application_continues_every_session(keyed_settings: Settings) -> None:
    oracle = Oracle(roll_characters())
    with TestClient(create_app(keyed_settings), headers=bearer(REFEREE_KEY)) as before:
        session = start(before)
        for command in ROUTE[:3]:
            assert send(before, session["id"], command) == oracle.execute(command)
    with TestClient(create_app(keyed_settings), headers=bearer(REFEREE_KEY)) as after:
        assert ok(after.get(f"/v1/sessions/{session['id']}"))["revision"] == 3
        assert ok(after.get(f"/v1/sessions/{session['id']}/view")) == oracle.view()
        for command in ROUTE[3:]:
            assert send(after, session["id"], command) == oracle.execute(command)
        assert split_handles(ok(after.get(f"/v1/sessions/{session['id']}/referee-view"))) == split_handles(
            oracle.view(Visibility.REFEREE)
        )


def test_a_cache_of_one_alternates_sessions(keyed_settings: Settings, make_client: Callable[..., TestClient]) -> None:
    client = make_client(keyed_settings.model_copy(update={"session_cache_size": 1}), REFEREE_KEY)
    first, second = start(client), start(client, seed=SEED + 1)
    oracles = {first["id"]: Oracle(roll_characters()), second["id"]: Oracle(roll_characters(), seed=SEED + 1)}
    for command in ROUTE:
        for session_id, oracle in oracles.items():
            assert send(client, session_id, command) == oracle.execute(command)
    for session_id, oracle in oracles.items():
        assert split_handles(ok(client.get(f"/v1/sessions/{session_id}/referee-view"))) == split_handles(
            oracle.view(Visibility.REFEREE)
        )


def test_two_applications_take_turns(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    for index, command in enumerate(ROUTE):
        sender, reader = (player, referee) if index % 2 == 0 else (referee, player)
        assert send(sender, session["id"], command) == oracle.execute(command)
        assert ok(reader.get(f"/v1/sessions/{session['id']}/view")) == oracle.view()
    assert ok(player.get(f"/v1/sessions/{session['id']}"))["revision"] == len(ROUTE)


# Tenancy


def test_another_client_cannot_read_or_change_a_session(referee: TestClient, other: TestClient) -> None:
    session = start(referee)
    session_id = session["id"]
    send(referee, session_id, ENTER)
    for response in (
        other.get(f"/v1/sessions/{session_id}"),
        other.patch(f"/v1/sessions/{session_id}", json={"name": "Taken"}),
        other.delete(f"/v1/sessions/{session_id}"),
        other.get(f"/v1/sessions/{session_id}/commands"),
        other.post(f"/v1/sessions/{session_id}/commands", json=EAST),
        other.post(f"/v1/sessions/{session_id}/battle-round/preview", json={"declarations": []}),
        other.get(f"/v1/sessions/{session_id}/view"),
        other.get(f"/v1/sessions/{session_id}/referee-view"),
        other.get(f"/v1/sessions/{session_id}/rules/spells/sleep"),
        other.get(f"/v1/sessions/{session_id}/rules/classes/fighter"),
        other.get(f"/v1/sessions/{session_id}/events"),
        other.post(f"/v1/sessions/{session_id}/saves", json={}),
    ):
        found = problem(response, 404, "not_found")
        assert (found["resource"], found["id"]) == ("session", session_id)
    assert ok(other.get("/v1/sessions"))["total"] == 0
    current = ok(referee.get(f"/v1/sessions/{session_id}"))
    assert (current["name"], current["revision"]) == (BARROW.name, 1)


def test_a_request_without_a_key_is_401(keyed_settings: Settings, make_client: Callable[..., TestClient]) -> None:
    anonymous = make_client(keyed_settings)
    problem(anonymous.get("/v1/sessions"), 401, "unauthorized")
    problem(anonymous.post("/v1/sessions/ses_x/commands", json=ENTER), 401, "unauthorized")


# Review fixes


def test_a_party_has_at_most_twenty_members(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    too_many = {"adventure_id": BARROW_ID, "character_ids": [ash] * (MAX_PARTY_SIZE + 1)}
    problem(referee.post("/v1/sessions", json=too_many), 422, "validation_error")
    character = roll_characters()[0]
    document = {"adventure_id": BARROW_ID, "party_document": party_to_document([character] * (MAX_PARTY_SIZE + 1))}
    problem(referee.post("/v1/sessions", json=document), 422, "party_invalid")
    assert ok(referee.get("/v1/sessions"))["total"] == 0
    largest = ok(referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": [ash] * 20}), 201)
    assert len(ok(referee.get(f"/v1/sessions/{largest['id']}/view"))["party"]) == MAX_PARTY_SIZE


def test_only_a_referee_sets_a_command_source(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    before = state(player, session["id"])
    forged = player.post(f"/v1/sessions/{session['id']}/commands", json=ENTER | {"source": "quest:the-idol"})
    problem(forged, 403, "referee_required")
    # The server checks the command's kind before its source, so a referee command with a source is referee_command.
    heal = {"command_type": "heal_member", "character_id": "character-0001", "amount": 1, "source": "dm-screen"}
    problem(player.post(f"/v1/sessions/{session['id']}/commands", json=heal), 403, "referee_command")
    assert state(player, session["id"]) == before
    assert send(referee, session["id"], ENTER | {"source": "dm-screen"})["accepted"]
    logged = ok(referee.get(f"/v1/sessions/{session['id']}/referee-view"))["command_log"]
    assert [entry["source"] for entry in logged if entry["command_type"] == "enter_dungeon"] == ["dm-screen"]


def test_a_stored_session_osrlib_cannot_load_is_unreadable_without_details(
    player: TestClient, referee: TestClient, keyed_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = start(referee)
    send(referee, session["id"], ENTER)
    document = ok(referee.post(f"/v1/sessions/{session['id']}/saves"), 201)
    stored = ok(referee.get(f"/v1/saves/{document['id']}/document"))
    stored["payload"]["mode"] = "SECRET-TRAP-AT-3,4"
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute(
            "UPDATE sessions SET document = ?, revision = revision + 1 WHERE id = ?",
            (json.dumps(stored), session["id"]),
        )
    session_id = session["id"]
    with caplog.at_level(logging.ERROR, logger="bxapi"):
        responses = [
            player.get(f"/v1/sessions/{session_id}/view"),
            player.get(f"/v1/sessions/{session_id}/events"),
            player.get(f"/v1/sessions/{session_id}/commands"),
            player.post(f"/v1/sessions/{session_id}/commands", json=EAST),
            referee.get(f"/v1/sessions/{session_id}/referee-view"),
        ]
    for response in responses:
        problem(response, 500, "session_unreadable")
        assert problem_without_id(response) == session_unreadable("session").problem().model_dump(mode="json")
        assert "SECRET" not in response.text
    assert session_id in caplog.text and "SECRET-TRAP-AT-3,4" in caplog.text
    assert ok(player.get(f"/v1/sessions/{session_id}"))["revision"] == 2


def test_session_busy_has_the_revision_when_a_request_waits_too_long(
    keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    client = make_client(keyed_settings, REFEREE_KEY)
    assert isinstance(client.app, FastAPI)
    client.app.state.sessions = SessionManager(client.app.state.db, cache_size=4, lock_timeout=0.05)
    session = start(client)
    send(client, session["id"], ENTER)
    entered, release = threading.Event(), threading.Event()

    def hold(_: GameSession) -> None:
        entered.set()
        release.wait(5)

    holder = threading.Thread(target=manager(client).read, args=("game", session["id"], hold))
    holder.start()
    try:
        assert entered.wait(5)
        busy = problem(client.post(f"/v1/sessions/{session['id']}/commands", json=EAST), 409, "session_busy")
        assert busy.pop("request_id").startswith("req_")
        assert busy == session_busy(1, waited_seconds=0.05).problem().model_dump(mode="json")
        problem(client.get(f"/v1/sessions/{session['id']}/view"), 409, "session_busy")
        problem(client.get(f"/v1/sessions/{session['id']}/commands"), 409, "session_busy")
    finally:
        release.set()
        holder.join(5)
    assert ok(client.get(f"/v1/sessions/{session['id']}"))["revision"] == 1
    assert send(client, session["id"], EAST)["revision"] == 2


def test_the_openapi_document_names_the_bodies_and_the_errors(client: TestClient) -> None:
    paths = ok(client.get("/openapi.json"))["paths"]
    save_body = paths["/v1/sessions/{session_id}/saves"]["post"]["requestBody"]
    restore_body = paths["/v1/saves/{save_id}/restore"]["post"]["requestBody"]
    assert save_body["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/CreateSaveRequest"}
    assert restore_body["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/RestoreSaveRequest"}
    assert not save_body.get("required") and not restore_body.get("required")
    for path, method in (
        ("/v1/sessions/{session_id}/commands", "post"),
        ("/v1/sessions/{session_id}/view", "get"),
        ("/v1/sessions/{session_id}/referee-view", "get"),
        ("/v1/sessions/{session_id}/events", "get"),
        ("/v1/saves/{save_id}/restore", "post"),
    ):
        assert "500" in paths[path][method]["responses"], path
    assert "409" in paths["/v1/sessions/{session_id}/view"]["get"]["responses"]


LOOP_DUNGEON = "loop"
HALL_TRIGGER = "trig-hall"


def repeating_adventure() -> Adventure:
    """Return an adventure whose one trigger fires each time the party enters the hall, east of the entrance."""
    level = LevelSpec(
        number=1,
        width=2,
        height=1,
        entrance=(0, 0),
        wandering=WanderingSpec(chance_in_six=0),
        edges={"1,0:west": Edge(kind=EdgeKind.OPEN)},
        areas=(AreaSpec(id="hall", name="Hall", description="An empty hall.", cells=((1, 0),)),),
    )
    trigger = TriggerSpec(
        id=HALL_TRIGGER,
        when=AreaEnteredPattern(dungeon_id=LOOP_DUNGEON, level_number=1, area_id="hall"),
        repeatable=True,
        consequences=(SetFlag(key="hall-entered", value=True),),
    )
    return Adventure(
        name="The Loop",
        town=TownSpec(name="Loopton", travel_turns={LOOP_DUNGEON: 1}),
        dungeons=(DungeonSpec(id=LOOP_DUNGEON, name="The Loop", levels=(level,)),),
        triggers=(trigger,),
    )


def firings(outcome: dict[str, Any]) -> int:
    return sum(1 for event in outcome["events"] if event["event_type"] == "trigger_fired")


def check_loop(client: TestClient, session_id: str, oracle: Oracle, *, evict: Callable[[], object]) -> None:
    """Walk in and out of the hall, and check that the trigger fires once each time, as with one `Interpreter`."""
    for _ in range(3):
        for command, fired in ((EAST, 1), (WEST, 0)):
            evict()
            outcome = send(client, session_id, command, visibility="referee")
            assert outcome == oracle.execute(command, Visibility.REFEREE)
            assert firings(outcome) == fired
            assert manager(client).read("game", session_id, lambda game: len(game.listeners)) == 1


def test_the_interpreter_runs_once_after_a_reload_a_restore_and_an_import(
    keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    client = make_client(keyed_settings.model_copy(update={"session_cache_size": 1}), REFEREE_KEY)
    loop = repeating_adventure()
    uploaded = ok(client.post("/v1/adventures", json=adventure_document(loop)), 201)
    session = start(client, adventure_id=uploaded["id"])
    other = start(client, adventure_id=uploaded["id"], seed=SEED + 1)
    oracle = Oracle(roll_characters(), adventure=loop)
    enter = {"command_type": "enter_dungeon", "dungeon_id": LOOP_DUNGEON}
    assert send(client, session["id"], enter) == oracle.execute(enter)

    def evict() -> None:
        ok(client.get(f"/v1/sessions/{other['id']}/view"))
        assert manager(client).loaded() == [("game", other["id"])]

    check_loop(client, session["id"], oracle, evict=evict)

    created = ok(client.post(f"/v1/sessions/{session['id']}/saves"), 201)
    document = ok(client.get(f"/v1/saves/{created['id']}/document"))
    restored = ok(client.post(f"/v1/saves/{created['id']}/restore"), 201)
    check_loop(client, restored["id"], Oracle.loaded(document), evict=evict)

    imported = ok(client.post("/v1/saves/import", json=document), 201)
    from_import = ok(client.post(f"/v1/saves/{imported['id']}/restore"), 201)
    check_loop(client, from_import["id"], Oracle.loaded(document), evict=evict)


# What osrlib refuses reaches the client as osrlib reports it


def test_a_party_document_osrlib_refuses_is_content_invalid(referee: TestClient) -> None:
    party: dict[str, Any] = party_to_document(roll_characters())
    party["payload"]["characters"].append(two_list_caster()["payload"])
    refused = problem(
        referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, "party_document": party}), 422, "content_invalid"
    )
    assert "at most one divine_magic or arcane_magic" in refused["detail"]
    assert ok(referee.get("/v1/sessions"))["total"] == 0


SPAWN = {"command_type": "spawn_monsters", "template_id": "goblin", "count_fixed": 2, "distance_feet": 30}


def test_a_referee_cannot_open_an_encounter_in_town_or_after_the_game_ends(referee: TestClient) -> None:
    session = start(referee)
    refused = send(referee, session["id"], SPAWN)
    assert (refused["accepted"], refused["rejections"][0]["code"]) == (False, "session.command.wrong_mode")
    ended = save_game(Oracle(roll_characters()).game)
    ended["payload"]["mode"] = "game_over"
    imported = ok(referee.post("/v1/saves/import", json=ended), 201)
    restored = ok(referee.post(f"/v1/saves/{imported['id']}/restore"), 201)
    assert restored["ended"]
    refused = send(referee, restored["id"], SPAWN)
    assert (refused["accepted"], refused["rejections"][0]["code"]) == (False, "session.command.wrong_mode")


@pytest.mark.parametrize(
    ("command", "code"),
    [
        (
            {"command_type": "purchase_healing", "service": "cure_disease", "spell_mode": "kill_green_slime"},
            "town.healing.mode_not_offered",
        ),
        (
            {"command_type": "purchase_healing", "service": "cure_disease", "spell_mode": "nope"},
            "magic.cast.unknown_mode",
        ),
    ],
)
def test_a_temple_usage_osrlib_refuses_is_a_rejection(
    player: TestClient, referee: TestClient, command: dict[str, Any], code: str
) -> None:
    session = start(referee)
    before = state(player, session["id"])
    command = command | {"character_id": "character-0001"}
    refused = send(player, session["id"], command)
    assert refused == Oracle(roll_characters()).execute(command)
    assert (refused["accepted"], refused["rejections"][0]["code"]) == (False, code)
    assert state(player, session["id"]) == before


def test_a_temple_purchase_names_its_usage(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    view = ok(player.get(f"/v1/sessions/{session['id']}/view"))
    usages = view["town_healing_mode_rejections"]["character-0001"]["cure_light_wounds"]
    assert set(usages) == set(view["town_healing_mode_names"]["cure_light_wounds"]) == {"heal", "cure_paralysis"}
    command = {
        "command_type": "purchase_healing",
        "character_id": "character-0001",
        "service": "cure_light_wounds",
        "spell_mode": "cure_paralysis",
    }
    refused = send(player, session["id"], command)
    assert refused["rejections"] == usages["cure_paralysis"]
    assert refused["rejections"][0]["params"]["reason"] == "not_paralysed"


DEEP_PRAYER = load_spells().get("cure_light_wounds").model_copy(update={"id": "deep_prayer", "level": 6})
"""*Cure light wounds* as a 6th-level cleric spell, which no built-in cleric has a slot for."""
DEEP_SCROLL = MagicItemInstance(
    instance_id="magic-item-0900",
    template_id="spell_scroll_1",
    identified=True,
    state={"spell_list": "cleric", "spells": (DEEP_PRAYER.id,)},
)


def test_a_scroll_of_a_spell_no_class_casts_is_a_rejection(player: TestClient, referee: TestClient) -> None:
    # osrlib reads a scroll's spell at the lowest level at which a built-in class of its list casts it. osrlib 2.13.0
    # raised ValueError for a spell with no such level, from a command and from the preview, which bxapi reported as
    # 500 internal_error and 422 declaration_invalid. osrlib 2.14.0 refuses the read with items.scroll.unknown_spell.
    bundled = BARROW.model_copy(update={"spells": (DEEP_PRAYER.model_copy(update={"name": "Deep prayer"}),)})
    adventure = ok(referee.post("/v1/adventures", json=adventure_document(bundled)), 201)
    ash, bree = roll_characters()
    bree.inventory.items.append(DEEP_SCROLL)
    session_id = start(referee, adventure_id=adventure["id"], party_document=party_to_document([ash, bree]))["id"]
    reader, other = "character-0002", "character-0001"
    for item_id in ("torch", "tinder_box"):
        grant = {"command_type": "grant_item", "character_id": reader, "item_id": item_id}
        assert send(referee, session_id, grant)["accepted"]
    assert send(player, session_id, ENTER)["accepted"]
    light = {"command_type": "light_source", "character_id": reader, "item_id": "torch"}
    assert send(player, session_id, light)["accepted"]
    refused = {"code": "items.scroll.unknown_spell", "params": {"item": DEEP_SCROLL.instance_id}}
    read = {"character_id": reader, "item_id": DEEP_SCROLL.instance_id, "spell_id": DEEP_PRAYER.id}
    command = {"command_type": "use_item", **read, "mode": "heal", "targets": [other]}
    assert send(player, session_id, command)["rejections"] == [refused]

    for move in (EAST, EAST):
        assert send(player, session_id, move)["accepted"]
    battle = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert battle["mode"] == "battle" and battle["encounter"]["declarers"] == [reader]
    monster = battle["encounter"]["groups"][0]["members"][0]["id"]
    declaration = {"action": "use_item", **read, "spell_mode": "heal"}
    planned = declaration | {"targets": [other]}
    in_battle = {"code": refused["code"], "params": refused["params"] | {"character": reader}}
    body = {
        "declarations": [planned],
        "candidates": [{"declaration": declaration, "target_field": "targets", "target_ids": [other, monster]}],
    }
    preview = ok(player.post(f"/v1/sessions/{session_id}/battle-round/preview", json=body))
    assert preview["rejections"] == {reader: [in_battle]}
    assert preview["candidates"][0]["rejections"] == {other: [in_battle], monster: [in_battle]}
    round_outcome = send(player, session_id, {"command_type": "resolve_battle_round", "declarations": [planned]})
    assert (round_outcome["accepted"], round_outcome["rejections"]) == (False, [in_battle])


def character_at(name: str, class_id: str, level: int) -> Character:
    """Return a character of `level` with scores of 10 and 400 hit points, so nobody falls by chance."""
    definition = load_classes().get(class_id)
    return Character(
        name=name,
        class_id=class_id,
        race=definition.race,
        level=level,
        xp=definition.row(level).xp,
        scores=dict.fromkeys(AbilityScore, 10),
        alignment=Alignment.LAWFUL,
        max_hp=400,
        current_hp=400,
    )


def closing_on_the_goblins(member_ids: list[str]) -> list[dict[str, Any]]:
    """Return a round in which the first two members close and attack, and the others close behind them."""
    attack = {"action": "attack", "move": "close", "target_group_id": "group-0001"}
    close = {"action": "move", "move": "close", "target_group_id": "group-0001"}
    return [{"character_id": member} | (attack if index < 2 else close) for index, member in enumerate(member_ids)]


@pytest.fixture
def served(keyed_settings: Settings) -> Iterator[str]:
    """The URL of a server that runs in a daemon thread and asks for an API key."""
    yield from serve(keyed_settings)


def test_a_round_with_seven_initiative_rollers_returns(served: str) -> None:
    # Under individual initiative, osrlib 2.16.0 re-rolled tied totals until every total differed, so a round with
    # seven rollers on one modifier never returned. osrlib 2.17.0 settles a tie with a roll-off. The server runs in a
    # daemon thread and the client gives up after a timeout, so a hang fails this test instead of stopping the run.
    stream = RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM)
    six = [
        create_character(
            name=f"Guard {index}", class_id="fighter", alignment=Alignment.LAWFUL, ruleset=Ruleset(), stream=stream
        ).character
        for index in range(6)
    ]
    rules = Ruleset(individual_initiative=True)
    oracle = Oracle([member.model_copy(deep=True) for member in six], ruleset=rules)
    with httpx2.Client(base_url=served, headers=bearer(REFEREE_KEY), timeout=30) as http:
        body = {
            "adventure_id": BARROW_ID,
            "party_document": party_to_document(six),
            "seed": SEED,
            "ruleset": rules.model_dump(mode="json"),
        }
        session_id = ok(http.post("/v1/sessions", json=body), 201)["id"]
        commands = f"/v1/sessions/{session_id}/commands"
        for command in TO_BATTLE:
            assert ok(http.post(commands, json=command)) == oracle.execute(command)
        member_ids = ok(http.get(f"/v1/sessions/{session_id}/view"))["encounter"]["declarers"]
        battle_round = {"command_type": "resolve_battle_round", "declarations": closing_on_the_goblins(member_ids)}
        outcome = ok(http.post(commands, json=battle_round))
    assert outcome == oracle.execute(battle_round)
    assert outcome["accepted"]
    [initiative] = [event for event in outcome["events"] if event["event_type"] == "initiative_rolled"]
    entries = initiative["entries"]
    assert len(entries) == 7
    assert sorted(initiative["order"]) == sorted(entry["key"] for entry in entries)
    totals = [entry["total"] for entry in entries]
    tied = [entry for entry in entries if totals.count(entry["total"]) > 1]
    assert tied, "precondition: a tie that a roll-off settles"
    assert all(len(entry["rolls"]) > 1 for entry in tied)


def test_a_drain_that_takes_the_declared_spell_disrupts_the_cast(player: TestClient, referee: TestClient) -> None:
    # A wight's hit disrupts the cast and drains a level, and the drain makes the caster forget the declared spell.
    # osrlib 2.16.0 raised ValueError from the round, which bxapi reported as 500 internal_error.
    wren = character_at("Wren", "magic_user", 5)
    wren.spell_book = ("haste",)
    memorize_spells(wren, load_classes().get("magic_user"), load_spells(), [MemorizedSpell(spell_id="haste")])
    party = [wren, character_at("Hild", "fighter", 3)]
    oracle = Oracle([member.model_copy(deep=True) for member in party], seed=13)
    session_id = start(referee, party_document=party_to_document(party), seed=13)["id"]
    spawn = {"command_type": "spawn_monsters", "template_id": "wight", "count_fixed": 3, "distance_feet": 5}
    for command in (ENTER, spawn, ENGAGE):
        assert send(referee, session_id, command) == oracle.execute(command)
    assert oracle.game.mode is SessionMode.BATTLE, "precondition: the seed opens a battle"
    caster, fighter = (member.id for member in oracle.game.party.members)
    haste = {"character_id": caster, "action": "cast", "spell_id": "haste", "spell_mode": "haste", "targets": [caster]}
    battle_round = {
        "command_type": "resolve_battle_round",
        "declarations": [haste, {"character_id": fighter, "action": "hold"}],
    }
    outcome = send(player, session_id, battle_round)
    assert outcome == oracle.execute(battle_round)
    assert outcome["accepted"]
    codes = [event["code"] for event in outcome["events"]]
    assert "magic.memory.forgotten" in codes, "precondition: the drain takes the declared spell"
    [disrupted] = [event for event in outcome["events"] if event["code"] == "magic.cast.disrupted"]
    assert (disrupted["caster_id"], disrupted["spell_id"]) == (caster, "haste")
    assert "magic.cast.cast" not in codes


def test_a_player_takes_from_a_dead_member_and_sets_the_columns(player: TestClient, referee: TestClient) -> None:
    ash, bree = roll_characters()
    kill(bree)
    oracle = Oracle([ash.model_copy(deep=True), bree.model_copy(deep=True)])
    session_id = start(referee, party_document=party_to_document([ash, bree]))["id"]
    taker, fallen = (member.id for member in oracle.game.party.members)

    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view["take_items_rejections"] == oracle.view()["take_items_rejections"]
    assert view["take_items_rejections"][fallen][taker] == []
    # The dead member can't act, so they can take nothing from the living one.
    assert [rejection["code"] for rejection in view["take_items_rejections"][taker][fallen]] == [
        "session.command.member_incapacitated"
    ]
    assert (view["party_columns"], view["rank_width"]) == (None, None)
    assert set(view["party_columns_rejections"]) == {"none", "1", "2"}

    take = {"command_type": "take_items", "character_id": taker, "from_id": fallen, "coins": {"gp": 10}}
    taken = send(player, session_id, take, include="view")
    assert taken == oracle.execute(take) | {"view": oracle.view()}
    [event] = taken["events"]
    assert (event["event_type"], event["code"]) == ("items_taken", "exploration.item.taken")
    assert (event["character_id"], event["from_id"], event["coins"]["gp"]) == (taker, fallen, 10)
    refused = send(player, session_id, take | {"character_id": fallen, "from_id": taker})
    assert refused == oracle.execute(take | {"character_id": fallen, "from_id": taker})
    assert not refused["accepted"]

    columns = {"command_type": "set_party_columns", "columns": 1}
    narrowed = send(player, session_id, columns, include="view")
    assert narrowed == oracle.execute(columns) | {"view": oracle.view()}
    assert [(event["event_type"], event["columns"]) for event in narrowed["events"]] == [("party_columns_set", 1)]
    assert (narrowed["view"]["party_columns"], narrowed["view"]["rank_width"]) == (1, 1)
    too_wide = {"command_type": "set_party_columns", "columns": 3}
    refused = send(player, session_id, too_wide)
    assert refused == oracle.execute(too_wide)
    assert [rejection["code"] for rejection in refused["rejections"]] == ["exploration.party.bad_columns"]


def barrow_with_door() -> Adventure:
    """Return the barrow with a door that has no lock on the east side of the entrance."""
    dungeon = BARROW.dungeons[0]
    level = dungeon.levels[0]
    edges = {**level.edges, "1,0:west": Edge(kind=EdgeKind.DOOR, door=DoorSpec())}
    levels = (level.model_copy(update={"edges": edges}), *dungeon.levels[1:])
    return BARROW.model_copy(update={"dungeons": (dungeon.model_copy(update={"levels": levels}),)})


DOORED = barrow_with_door()
"""The barrow with a door that has no lock east of the entrance."""


def hall(*, door: bool = False) -> Adventure:
    """Return an adventure whose one level is a dark hall 45 cells long, entered at its west end.

    In a dungeon, osrlib caps the distance of a spawn at the party's longest straight line of sight, which in the
    barrow is a few cells. A test that needs monsters farther off plays here. With `door`, a door that has no lock
    closes the east side of the entrance, and a party on the cell east of it sees 430 feet. The level has no
    wandering monsters.
    """
    edges = {f"{x},0:west": Edge(kind=EdgeKind.OPEN) for x in range(1, 45)}
    if door:
        edges["1,0:west"] = Edge(kind=EdgeKind.DOOR, door=DoorSpec())
    level = LevelSpec(
        number=1, width=45, height=1, entrance=(0, 0), edges=edges, wandering=WanderingSpec(enabled=False)
    )
    dungeon = DungeonSpec(id="hall", name="The Long Hall", levels=(level,))
    return Adventure(name="A Long Walk", town=TownSpec(name="Startingdale"), dungeons=(dungeon,))


HALL = hall()
DOORED_HALL = hall(door=True)
ENTER_HALL = {"command_type": "enter_dungeon", "dungeon_id": "hall"}


def opened_at(outcome: dict[str, Any]) -> list[int]:
    """Return the distance in feet at which each encounter in a command outcome opened.

    osrlib caps a spawn's `distance_feet` at the space around the party and accepts the spawn either way. A test
    that depends on the distance checks it with this function, so a cap fails the test where the spawn is sent.
    """
    return [event["distance_feet"] for event in outcome["events"] if event["event_type"] == "encounter_started"]


def test_a_pick_at_a_door_with_no_lock_finds_none(player: TestClient, referee: TestClient) -> None:
    stream = RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM)
    thief = create_character(
        name="Cat", class_id="thief", alignment=Alignment.NEUTRAL, ruleset=Ruleset(), stream=stream
    ).character
    party = [*roll_characters(), thief]
    oracle = Oracle([member.model_copy(deep=True) for member in party], adventure=DOORED)
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(DOORED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"], party_document=party_to_document(party))["id"]
    bearer_id, picker = oracle.game.party.members[0].id, oracle.game.party.members[2].id
    grants = [
        {"command_type": "grant_item", "character_id": picker, "item_id": "thieves_tools"},
        {"command_type": "grant_item", "character_id": bearer_id, "item_id": "torch"},
        {"command_type": "grant_item", "character_id": bearer_id, "item_id": "tinder_box"},
    ]
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    for grant in grants:
        assert send(referee, session_id, grant) == oracle.execute(grant)
    pick = {"command_type": "pick_lock", "character_id": picker, "direction": "east"}

    # In the dark, the players can't tell whether the door has a lock.
    dark = send(player, session_id, pick)
    assert dark == oracle.execute(pick)
    assert [rejection["code"] for rejection in dark["rejections"]] == ["exploration.action.requires_light"]

    light = {"command_type": "light_source", "character_id": bearer_id, "item_id": "torch", "until_lit": True}
    lit = send(player, session_id, light)
    assert lit == oracle.execute(light)
    [closing] = [event for event in lit["events"] if event["event_type"] == "light"]
    assert closing["code"] == "exploration.light.lit" and closing["tries"] >= 1

    found = send(player, session_id, pick, include="view")
    assert found == oracle.execute(pick) | {"view": oracle.view()}
    assert found["accepted"]
    assert [(event["event_type"], event["code"]) for event in found["events"]] == [
        ("door", "exploration.door.not_locked")
    ]
    again = send(player, session_id, pick)
    assert again == oracle.execute(pick)
    assert [rejection["code"] for rejection in again["rejections"]] == ["exploration.lock.not_locked"]


SPAWN_GOBLINS = {"command_type": "spawn_monsters", "template_id": "goblin", "count_fixed": 4, "distance_feet": 5}
"""A referee command that puts four goblins in front of the party, two of them behind the front rank of two."""


def test_an_attack_strikes_the_living_monster_it_names(player: TestClient, referee: TestClient) -> None:
    # osrlib 2.17.0 refused a living monster in an attack's targets with the reason not_fallen. osrlib 2.18.0 strikes
    # the monster that targets names, and refuses a melee blow at a monster behind the group's front rank with the
    # reason out_of_reach. The preview judges each monster as the round does.
    party = [character_at("Hild", "fighter", 3), character_at("Bran", "fighter", 3)]
    oracle = Oracle([member.model_copy(deep=True) for member in party], seed=13)
    session_id = start(referee, party_document=party_to_document(party), seed=13)["id"]
    for command in (ENTER, SPAWN_GOBLINS, ENGAGE):
        assert send(referee, session_id, command) == oracle.execute(command)
    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view == oracle.view()
    assert view["mode"] == "battle" and view["encounter"]["formation_width"] == 2
    hild, bran = view["encounter"]["declarers"]
    monsters = [member["id"] for member in view["encounter"]["groups"][0]["members"]]
    assert len(monsters) == 4

    attack = {"character_id": hild, "action": "attack", "target_group_id": "group-0001"}
    hold = {"character_id": bran, "action": "hold"}
    candidate = {"declaration": attack, "target_field": "targets", "target_ids": [*monsters, "monster-0999"]}
    body = {"declarations": [hold], "candidates": [candidate]}
    found = ok(player.post(f"/v1/sessions/{session_id}/battle-round/preview", json=body))
    expected = preview_battle_round(
        oracle.game, [BattleDeclaration.model_validate(hold)], [BattleCandidate.model_validate(candidate)]
    )
    assert found == expected.model_dump(mode="json")
    judged = found["candidates"][0]["rejections"]
    reasons = {target: [rejection["params"].get("reason") for rejection in judged[target]] for target in judged}
    assert reasons == {
        monsters[0]: [],
        monsters[1]: [],
        monsters[2]: ["out_of_reach"],
        monsters[3]: ["out_of_reach"],
        "monster-0999": ["not_in_group"],
    }

    for target in (monsters[2], "monster-0999"):
        refused_round = {"command_type": "resolve_battle_round", "declarations": [attack | {"targets": [target]}, hold]}
        refused = send(player, session_id, refused_round)
        assert refused == oracle.execute(refused_round)
        assert not refused["accepted"]
        [rejection] = refused["rejections"]
        assert rejection["code"] == "battle.declaration.unknown_target"
        assert rejection["params"]["reason"] == reasons[target][0]

    battle_round = {"command_type": "resolve_battle_round", "declarations": [attack | {"targets": [monsters[1]]}, hold]}
    outcome = send(player, session_id, battle_round)
    assert outcome == oracle.execute(battle_round)
    assert outcome["accepted"]
    blows = [event for event in outcome["events"] if event["event_type"] == "attack_rolled"]
    [blow] = [event for event in blows if event["attacker_id"] == hild]
    assert (blow["defender_id"], blow["missile"]) == (monsters[1], False)


def caster_with_door_spells() -> Character:
    """Return a third-level magic-user with *hold portal* and *knock* memorized."""
    wren = character_at("Wren", "magic_user", 3)
    wren.spell_book = ("hold_portal", "knock")
    memorize_spells(
        wren,
        load_classes().get("magic_user"),
        load_spells(),
        [MemorizedSpell(spell_id="hold_portal"), MemorizedSpell(spell_id="knock")],
    )
    return wren


def test_a_door_spell_names_a_door_from_the_view(player: TestClient, referee: TestClient) -> None:
    # osrlib 2.17.0 played knock, hold portal, and wizard lock as manual spells that accepted a cast with no target.
    # osrlib 2.18.0 takes a door reference from the player view's door_targets.
    party = [caster_with_door_spells(), character_at("Hild", "fighter", 3)]
    oracle = Oracle([member.model_copy(deep=True) for member in party], adventure=DOORED)
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(DOORED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"], party_document=party_to_document(party))["id"]
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view == oracle.view()
    [door] = view["door_targets"]
    assert (door["direction"], door["door_open"]) == ("east", False)
    for spell_id in ("hold_portal", "knock"):
        [usage] = view["spell_modes"][spell_id]
        checks = (usage["manual"], usage["min_targets"], usage["accepts_cells"], usage["accepts_doors"])
        assert checks == (False, 1, False, True)
    caster = view["party"][0]["id"]
    hold = {"command_type": "cast_spell", "character_id": caster, "spell_id": "hold_portal", "mode": "cast"}

    untargeted = send(player, session_id, hold | {"targets": []})
    assert untargeted == oracle.execute(hold | {"targets": []})
    assert [rejection["code"] for rejection in untargeted["rejections"]] == ["magic.cast.target_count"]
    at_a_cell = hold | {"targets": ["cell:barrow:1:0,0"]}
    refused_cell = send(player, session_id, at_a_cell)
    assert refused_cell == oracle.execute(at_a_cell)
    assert [rejection["code"] for rejection in refused_cell["rejections"]] == ["magic.cast.target_must_be_door"]

    held = send(player, session_id, hold | {"targets": [door["ref"]]}, include="view")
    assert held == oracle.execute(hold | {"targets": [door["ref"]]}) | {"view": oracle.view()}
    assert [(event["event_type"], event["code"]) for event in held["events"]] == [
        ("spell_cast", "magic.cast.cast"),
        ("door", "exploration.door.held"),
    ]
    edge = held["view"]["explored"][0]["edges"]["1,0:west"]
    assert (edge["door_held"], edge["door_wizard_locked"]) == (True, False)
    opening = {"command_type": "open_door", "direction": "east"}
    refused = send(player, session_id, opening)
    assert refused == oracle.execute(opening)
    assert [rejection["code"] for rejection in refused["rejections"]] == ["exploration.door.held"]

    knock = {"command_type": "cast_spell", "character_id": caster, "spell_id": "knock", "mode": "cast"}
    knocked = send(player, session_id, knock | {"targets": [door["ref"]]})
    assert knocked == oracle.execute(knock | {"targets": [door["ref"]]})
    assert ("door", "exploration.door.knocked") in [(event["event_type"], event["code"]) for event in knocked["events"]]

    # The hold's end and the caster's level are saved state, which only the save document has.
    bodies = [player.get(f"/v1/sessions/{session_id}{path}").text for path in ("", "/view", "/events?limit=500")]
    saved = json.dumps(save_game(oracle.game))
    for key in ("held_until_round", "hold_caster_level", "known_held", "wizard_lock_pick_failures"):
        assert key in saved
        assert all(key not in body for body in bodies)


HANDLE = re.compile(r"\b(feature|area):[0-9a-f]{64}")


def unhandled(value: Any) -> Any:
    """Return `value` with each feature or area handle in it replaced by its prefix.

    The server gives each session a random handle key, so its handles differ from an oracle's.
    """
    return json.loads(HANDLE.sub(r"\1:", json.dumps(value)))


GOBLIN_CHEST = FeatureSpec.model_validate(
    {"id": "goblin_chest", "kind": "treasure_cache", "description": "A chest.", "cell": [2, 0], "coins": {"gp": 20}}
)
GUARDED = barrow_with_guard_room(features=(GOBLIN_CHEST,))
"""The barrow with a chest that the goblins guard in their room."""
RESOLVE_GUARD_ROOM = {
    "command_type": "resolve_area",
    "dungeon_id": "barrow",
    "level_number": 1,
    "area_id": "guard_room",
}


def test_a_guarded_cache_is_refused_until_the_area_is_resolved(player: TestClient, referee: TestClient) -> None:
    # osrlib 2.17.0 left a guarded cache out of features_here and refused it with exploration.feature.unknown.
    # osrlib 2.18.0 lists it with guarded set and refuses it with exploration.feature.guarded.
    oracle = Oracle(roll_characters(), adventure=GUARDED)
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(GUARDED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    for command in (ENTER, EAST, EAST):
        assert send(player, session_id, command) == oracle.execute(command)
    assert oracle.game.mode is SessionMode.ENCOUNTER, "precondition: the party meets the goblins"
    early = send(referee, session_id, RESOLVE_GUARD_ROOM, visibility="referee")
    assert early == oracle.execute(RESOLVE_GUARD_ROOM, Visibility.REFEREE)
    assert [rejection["code"] for rejection in early["rejections"]] == ["session.area.encounter_open"]
    departed = {"command_type": "end_encounter", "outcome": "departed"}
    assert send(referee, session_id, departed) == oracle.execute(departed)

    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert unhandled(view) == unhandled(oracle.view())
    [handle] = view["features_here"]
    [chest] = [feature for feature in view["explored"][0]["features"] if feature["id"] == handle]
    assert chest["guarded"] is True
    take = {"command_type": "take_treasure", "character_id": view["party"][0]["id"], "feature_id": handle}
    oracle_take = take | {"feature_id": oracle.view()["features_here"][0]}
    refused = send(player, session_id, take)
    assert unhandled(refused) == unhandled(oracle.execute(oracle_take))
    assert refused["rejections"] == [{"code": "exploration.feature.guarded", "params": {"feature": handle}}]

    resolved = send(referee, session_id, RESOLVE_GUARD_ROOM, visibility="referee")
    assert resolved == oracle.execute(RESOLVE_GUARD_ROOM, Visibility.REFEREE)
    assert [(event["event_type"], event["visibility"]) for event in resolved["events"]] == [
        ("area_resolved", "referee")
    ]
    freed = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert [feature["guarded"] for feature in freed["explored"][0]["features"] if feature["id"] == handle] == [False]
    taken = send(player, session_id, take)
    assert unhandled(taken) == unhandled(oracle.execute(oracle_take))
    assert taken["accepted"]
    log = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["events"]
    assert "area_resolved" not in {event["event_type"] for event in log}


REFEREE_COMMANDS_2_18 = [
    {"command_type": "damage_member", "character_id": "character-0001", "amount": 3},
    {
        "command_type": "heal_member",
        "character_id": "character-0001",
        "amount": 1,
        "healing_source": "natural",
        "source": "dm-screen",
    },
    {"command_type": "heal_member", "character_id": "character-0001", "amount": 1},
    {"command_type": "set_member_condition", "character_id": "character-0002", "condition": "paralysed", "rounds": 5},
    {"command_type": "clear_member_condition", "character_id": "character-0002", "condition": "paralysed"},
    {"command_type": "increment_flag", "key": "skulls", "by": 2},
    RESOLVE_GUARD_ROOM,
    {
        "command_type": "set_hidden_state",
        "dungeon_id": "barrow",
        "level_number": 1,
        "feature_id": "idol_shrine",
        "found": True,
    },
]
"""One of each referee command that osrlib 2.18.0 adds, in an order that the barrow accepts after an entry."""


def test_the_referee_commands_of_osrlib_2_18(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    for command in REFEREE_COMMANDS_2_18:
        refused = problem(player.post(f"/v1/sessions/{session_id}/commands", json=command), 403, "referee_command")
        assert refused["command_type"] == command["command_type"]
    assert {command["command_type"] for command in REFEREE_COMMANDS_2_18} == {
        "damage_member",
        "heal_member",
        "set_member_condition",
        "clear_member_condition",
        "increment_flag",
        "resolve_area",
        "set_hidden_state",
    }

    outcomes: dict[str, list[dict[str, Any]]] = {}
    for command in REFEREE_COMMANDS_2_18:
        outcome = send(referee, session_id, command, visibility="referee")
        assert outcome == oracle.execute(command, Visibility.REFEREE)
        outcomes.setdefault(command["command_type"], []).append(outcome)
    codes = {
        kind: [[event["code"] for event in outcome["events"]] for outcome in found] for kind, found in outcomes.items()
    }
    assert codes["damage_member"] == [["combat.damage.dealt", "combat.state.hit_points"]]
    assert codes["heal_member"] == [["combat.healing.applied", "combat.state.hit_points"]] * 2
    assert codes["set_member_condition"] == [["effects.effect.attached", "effects.condition.gained"]]
    assert codes["clear_member_condition"] == [["effects.effect.released", "effects.condition.removed"]]
    assert codes["increment_flag"] == [["session.flag.set"]]
    # The party hasn't met the goblins, so resolving their room sends them away unmet.
    assert codes["resolve_area"] == [["session.area.resolved"]]
    # The shrine's idol isn't hidden, so osrlib refuses to set it found.
    [hidden] = outcomes["set_hidden_state"]
    assert [rejection["code"] for rejection in hidden["rejections"]] == ["session.command.not_hidden"]

    # heal_member's source is the issuer, as on every other command, and healing_source is the kind of healing.
    logged = ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))["command_log"]
    heals = [entry for entry in logged if entry["command_type"] == "heal_member"]
    assert [(entry["source"], entry["healing_source"]) for entry in heals] == [
        ("dm-screen", "natural"),
        (None, "magical"),
    ]
    log = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["events"]
    assert [event["code"] for event in log] == [event.code for event in oracle.log()]
    assert {"area_resolved", "flag_set"}.isdisjoint(event["event_type"] for event in log)
    # The player view states a member's hit points, so the report of each change to them is a player event.
    reports = [event for event in log if event["event_type"] == "hit_points_reported"]
    assert [(event["target_id"], event["visibility"]) for event in reports] == [("character-0001", "player")] * 3
    member = ok(player.get(f"/v1/sessions/{session_id}/view"))["party"][0]
    assert member["id"] == "character-0001"
    assert (reports[-1]["current_hp"], reports[-1]["max_hp"]) == (member["current_hp"], member["max_hp"])


STONE = FeatureSpec.model_validate(
    {
        "id": "loose_stone",
        "kind": "treasure_cache",
        "description": "A loose stone in the wall.",
        "cell": [1, 0],
        "coins": {"sp": 30},
        "hidden": True,
    }
)
WHISPERS = TriggerSpec(
    id="bones",
    name="The bones speak",
    when=AreaEnteredPattern(dungeon_id="barrow", level_number=1, area_id="guard_room"),
    narrative=NarrativeBlock(fired="The referee's line.", journal="The bones whisper.", speaker="the bones"),
)


def barrow_with_secrets() -> Adventure:
    """Return the barrow with a hidden cache east of the entrance, goblins of stated hit points, and a named trigger."""
    dungeon = BARROW.dungeons[0]
    level = dungeon.levels[0]
    guard_room, *others = level.areas
    assert guard_room.encounter is not None
    goblins = KeyedMonster(template_id="goblin", count_fixed=2, hit_points=(5, 6))
    encounter = guard_room.encounter.model_copy(update={"monsters": (goblins,)})
    areas = (guard_room.model_copy(update={"encounter": encounter}), *others)
    changed = level.model_copy(update={"areas": areas, "features": (*level.features, STONE)})
    dungeons = (dungeon.model_copy(update={"levels": (changed, *dungeon.levels[1:])}),)
    return BARROW.model_copy(update={"dungeons": dungeons, "triggers": (WHISPERS,)})


SECRETS = barrow_with_secrets()
"""The barrow with a hidden cache, goblins of stated hit points, and a trigger with a name and a speaker."""


def test_a_player_never_receives_what_the_author_hides(player: TestClient, referee: TestClient) -> None:
    # osrlib 2.18.0 adds a hidden cache, a keyed monster's stated hit points, a trigger's name, and saved state that
    # only the referee may read. The players get the cache once it's found, and the speaker of the trigger's journal.
    oracle = Oracle(roll_characters(), adventure=SECRETS)
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(SECRETS)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    bodies = [player.get(f"/v1/adventures/{uploaded['id']}").text, player.get("/v1/adventures").text]
    for command in (ENTER, EAST):
        outcome = send(player, session_id, command, include="view")
        assert outcome == oracle.execute(command) | {"view": oracle.view()}
        bodies.append(json.dumps(outcome))
    hidden = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert (hidden["features_here"], hidden["explored"][0]["features"]) == ([], [])

    found = {"command_type": "set_hidden_state", "dungeon_id": "barrow", "level_number": 1, "feature_id": "loose_stone"}
    revealed = send(referee, session_id, found | {"found": True}, visibility="referee")
    assert revealed == oracle.execute(found | {"found": True}, Visibility.REFEREE)
    assert [event["event_type"] for event in revealed["events"]] == ["hidden_state_set"]
    shown = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert unhandled(shown) == unhandled(oracle.view())
    [handle] = shown["features_here"]
    assert [feature["id"] for feature in shown["explored"][0]["features"]] == [handle]

    entered = send(player, session_id, EAST, include="view")
    assert unhandled(entered) == unhandled(oracle.execute(EAST) | {"view": oracle.view()})
    bodies.append(json.dumps(entered))
    [journal] = [event for event in entered["events"] if event["event_type"] == "journal_entry_added"]
    assert journal["speaker"] == "the bones"
    assert entered["view"]["journal"][-1]["speaker"] == "the bones"
    [goblins] = entered["view"]["encounter"]["groups"]
    assert all(set(member) == {"id", "status", "helpless"} for member in goblins["members"])
    referee_view = ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))
    assert [monster["max_hp"] for monster in referee_view["monsters"]] == [5, 6]
    [fired] = [event for event in referee_view["event_log"] if event["event_type"] == "trigger_fired"]
    assert (fired["name"], fired["speaker"]) == ("The bones speak", "the bones")

    # osrlib 2.19.0 to 2.21.0 add a morale ruling, a dice-form consequence's roll, the passing of dusk, the map of
    # conditions a referee can clear, and effect ids that count only the effects the players have been shown.
    paralyse = {"command_type": "set_member_condition", "character_id": "character-0002", "condition": "paralysed"}
    rulings = [
        {"command_type": "set_group_morale", "group_id": "group-0001", "score": 12},
        {"command_type": "heal_member", "character_id": "character-0001", "amount_dice": "1d4"},
        paralyse | {"rounds": 5},
    ]
    for command in rulings:
        assert send(referee, session_id, command, visibility="referee") == oracle.execute(command, Visibility.REFEREE)
    ruled = ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))
    assert ruled["clear_member_condition_rejections"]["character-0002"] == {"paralysed": []}
    dusk = {"command_type": "advance_time", "n": 60, "unit": "turn"}
    assert send(referee, session_id, dusk, visibility="referee") == oracle.execute(dusk, Visibility.REFEREE)
    events = f"/v1/sessions/{session_id}/events"
    referee_log = ok(referee.get(events, params={"visibility": "referee", "limit": 500}))["events"]
    player_log = ok(player.get(events, params={"limit": 500}))["events"]
    assert {"group_morale_set", "dice_rolled", "dawn_dusk"} <= {event["event_type"] for event in referee_log}
    for log, is_player_id in ((player_log, True), (referee_log, False)):
        paralysis = [
            event["effect_id"]
            for event in log
            if event["event_type"] in {"condition_gained", "condition_removed"} and event["condition"] == "paralysed"
        ]
        assert len(paralysis) == 2
        assert all(effect_id.startswith("player-effect-") is is_player_id for effect_id in paralysis)

    for path in ("", "/view", "/commands", "/events?limit=500"):
        bodies.append(player.get(f"/v1/sessions/{session_id}{path}").text)
    saved = json.dumps(save_game(oracle.game))
    for secret in (
        "The bones speak",
        "The referee's line.",
        "loose_stone",
        "hidden_state_set",
        "trigger_fired",
        "group_morale_set",
        "dice_rolled",
        "dawn_dusk",
    ):
        assert secret in saved
        assert all(secret not in body for body in bodies)
    for key in ("found_caches", "found_transitions", "reset_traps", "entry_found_away", "missiles_spent", "breath_day"):
        assert key in saved
        assert all(key not in body for body in bodies)
    for key in (
        "leader_line",
        "in_lair",
        "morale_ruling",
        "morale_checks_held",
        "trap_beliefs",
        "player_effect_ids",
        "disguise_ended",
    ):
        assert f'"{key}"' in saved
        assert all(f'"{key}"' not in body for body in bodies)
    assert all("clear_member_condition_rejections" not in body for body in bodies)


def feeding_triggers(fan_out: int) -> Adventure:
    """Return the barrow with two repeatable triggers that set each other's flag `fan_out` times each.

    osrlib-python issue 585 describes the pair.
    """
    feed_b = TriggerSpec(
        id="a", when=FlagSetPattern(key="a"), repeatable=True, consequences=(SetFlag(key="b", value=1),) * fan_out
    )
    feed_a = TriggerSpec(
        id="b", when=FlagSetPattern(key="b"), repeatable=True, consequences=(SetFlag(key="a", value=1),) * fan_out
    )
    return BARROW.model_copy(update={"triggers": (feed_b, feed_a)})


def test_triggers_that_feed_each_other_stop_at_the_command_limit(served: str) -> None:
    # With twenty consequences each, osrlib 2.17.0 issued millions of commands for one SetFlag, which held the
    # session's lock for minutes. osrlib 2.18.0 issues at most 1,000 commands for one command and records a note. The
    # server runs in a daemon thread and the client gives up after a timeout, so a hang fails this test.
    adventure = feeding_triggers(20)
    oracle = Oracle(roll_characters(), adventure=adventure)
    flag = {"command_type": "set_flag", "key": "a", "value": 1}
    with httpx2.Client(base_url=served, headers=bearer(REFEREE_KEY), timeout=30) as http:
        uploaded = ok(http.post("/v1/adventures", json=adventure_document(adventure)), 201)
        body = {"adventure_id": uploaded["id"], "party_document": party_to_document(roll_characters()), "seed": SEED}
        session_id = ok(http.post("/v1/sessions", json=body), 201)["id"]
        commands = f"/v1/sessions/{session_id}/commands"
        outcome = ok(http.post(commands, json=flag, params={"visibility": "referee"}))
        view = http.get(f"/v1/sessions/{session_id}/view")
    assert view.status_code == 200, view.text
    assert outcome == oracle.execute(flag, Visibility.REFEREE)
    assert outcome["accepted"]
    # The interpreter's notes of the depth limit count toward the 1,000 commands, and the note of the command limit
    # comes after them.
    assert len(oracle.game.command_log) == 1_002
    notes = [event["text"] for event in outcome["events"] if event["event_type"] == "note_recorded"]
    assert "the limit" in notes[-1] and "1000" in notes[-1]
