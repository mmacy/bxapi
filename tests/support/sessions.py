"""Run session requests and compare their results with a separate osrlib session."""

import copy
import json
import re
from collections.abc import Iterable
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from osrlib.core.character import Character, party_to_document
from osrlib.core.events import Event, Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure
from osrlib.crawl.commands import parse_command
from osrlib.crawl.events import player_copy
from osrlib.crawl.interpreter import Interpreter
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.messages import format_message
from osrlib.persistence import load_game, save_game

from bxapi.db import Database
from tests.support.adventures import BARROW, BARROW_ID
from tests.support.characters import roll_characters

__all__ = [
    "EAST",
    "ENGAGE",
    "ENTER",
    "NOTE",
    "Oracle",
    "ROUTE",
    "SEED",
    "TO_BATTLE",
    "WEST",
    "database",
    "entered",
    "event_pages",
    "in_the_barrow",
    "ok",
    "opened_at",
    "player_bodies",
    "problem",
    "save",
    "send",
    "split_handles",
    "start",
    "state",
    "store_characters",
    "unhandled",
    "visible",
]

SEED = 4242
ENTER = {"command_type": "enter_dungeon", "dungeon_id": "barrow"}
EAST = {"command_type": "move_party", "direction": "east"}
WEST = {"command_type": "move_party", "direction": "west"}
ENGAGE = {"command_type": "engage_battle"}
TO_BATTLE = [ENTER, EAST, EAST, ENGAGE]
"""Commands that take the test party into a battle with the barrow's goblins, with the test seed."""
ROUTE = [ENTER, EAST, WEST, EAST, WEST]
NOTE = {"command_type": "record_note", "text": "The referee notes a draught."}


def database(client: TestClient) -> Database:
    """Return the database of a test client's application."""
    assert isinstance(client.app, FastAPI)
    return client.app.state.db


def store_characters(referee: TestClient) -> list[str]:
    """Import the test characters through the API with a referee key, and return their ids, Ash first."""
    imported = [ok(referee.post("/v1/characters/import", json=made.to_document()), 201) for made in roll_characters()]
    return [character["id"] for character in imported]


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


def opened_at(outcome: dict[str, Any]) -> list[int]:
    """Return the distance in feet at which each encounter in a command outcome opened.

    osrlib caps a spawn's `distance_feet` at the space around the party and accepts the spawn either way. A test
    that depends on the distance checks it with this function, so a cap fails the test where the spawn is sent.
    """
    return [event["distance_feet"] for event in outcome["events"] if event["event_type"] == "encounter_started"]


HANDLE = re.compile(r"\b(feature|use|area|modifier):[0-9a-f]{64}")


def unhandled(value: Any) -> Any:
    """Return `value` with each opaque handle in it replaced by its prefix.

    The server gives each session a random handle key, so its handles differ from an oracle's.
    """
    return json.loads(HANDLE.sub(r"\1:", json.dumps(value)))


def event_pages(client: TestClient, session_id: str, *, limit: int = 7, **params: Any) -> list[dict[str, Any]]:
    """Read a session's event log from its start to its end, `limit` events at a time, and return the pages."""
    pages: list[dict[str, Any]] = []
    after = 0
    while not pages or after < pages[-1]["total"]:
        query = {"after": after, "limit": limit} | params
        page = ok(client.get(f"/v1/sessions/{session_id}/events", params=query))
        assert len(page["events"]) == len(page["messages"]) == min(limit, page["total"] - after)
        assert page["next_after"] == after + len(page["events"])
        pages.append(page)
        after = page["next_after"]
    assert len({page["total"] for page in pages}) == 1
    return pages


def player_bodies(player: TestClient, session_id: str) -> list[str]:
    """Return what a player reads of a session: its info, its player view, its commands, and its events."""
    read = [ok(player.get(f"/v1/sessions/{session_id}{path}")) for path in ("", "/view", "/commands")]
    return [json.dumps(body) for body in (*read, *event_pages(player, session_id))]


def save(client: TestClient, session_id: str, **body: Any) -> dict[str, Any]:
    return ok(client.post(f"/v1/sessions/{session_id}/saves", json=body), 201)


def entered(client: TestClient, **fields: Any) -> str:
    """Start a barrow session, enter the dungeon, and return the session's id."""
    session = start(client, **fields)
    assert send(client, session["id"], ENTER)["accepted"]
    return session["id"]


def in_the_barrow() -> dict[str, Any]:
    """Return the save document of a game whose party stands at the barrow's entrance."""
    oracle = Oracle(roll_characters())
    assert oracle.execute(ENTER)["accepted"]
    return save_game(oracle.game)
