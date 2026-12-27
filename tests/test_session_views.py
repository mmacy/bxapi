"""Compare player and referee views, events, and hidden details with osrlib."""

import copy
import json
import sqlite3
from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.events import Event, Visibility
from osrlib.crawl.commands import SessionMode
from osrlib.crawl.events import player_copy
from osrlib.data import load_monsters
from osrlib.messages import format_message
from osrlib.persistence import save_game

from bxapi.adventures import adventure_document
from bxapi.settings import Settings

from .support.adventures import (
    BARROW,
    TRAPPED,
    barrow_with_guard_room,
)
from .support.characters import roll_characters
from .support.sessions import (
    EAST,
    ENTER,
    NOTE,
    ROUTE,
    TO_BATTLE,
    Oracle,
    database,
    ok,
    problem,
    send,
    split_handles,
    start,
    visible,
)

__all__ = []

BIG_SEED = 6_118_204_771_930_557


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
    document["payload"]["run"]["event_log"].extend(unknown)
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
