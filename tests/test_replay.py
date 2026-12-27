"""Replaying a save's command log through the API."""

import json
import sqlite3
import threading
from collections.abc import Callable
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from osrlib.core.events import Visibility
from osrlib.crawl.campaign import Campaign
from osrlib.crawl.commands import LeaveAdventure, RecordNote, ResumeAdventure
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.persistence import replay_session, save_game
from osrlib.versioning import engine_version

from bxapi.errors import MAX_DETAIL_LENGTH
from bxapi.licensing import LICENSE_LINK
from bxapi.replay import MAX_DIFFERENCES
from bxapi.settings import Settings
from tests.conftest import REFEREE_KEY
from tests.support.adventures import HALL
from tests.support.characters import roll_characters
from tests.support.sessions import (
    ENGAGE,
    ENTER,
    NOTE,
    ROUTE,
    SEED,
    TO_BATTLE,
    Oracle,
    ok,
    problem,
    save,
    send,
    start,
    state,
)

TEN_DAYS = {"command_type": "advance_time", "n": 10, "unit": "day"}
HOLD = {
    "command_type": "resolve_battle_round",
    "declarations": [{"character_id": f"character-000{number}", "action": "hold"} for number in (1, 2)],
}


def played(*commands: dict[str, Any]) -> GameSession:
    """Return a barrow game that osrlib played, with an `Interpreter` as in every session of the server."""
    oracle = Oracle(roll_characters())
    for command in commands:
        assert oracle.execute(command)["accepted"], command
    return oracle.game


def stored(referee: TestClient, document: dict[str, Any]) -> str:
    """Import a save document and return the save's id."""
    return ok(referee.post("/v1/saves/import", json=document), 201)["id"]


def replayed(referee: TestClient, save_id: str, **params: str) -> dict[str, Any]:
    return ok(referee.post(f"/v1/saves/{save_id}/replay", params=params))


def everything_in(settings: Settings) -> list[str]:
    """Return every table and row of the server's database, as SQL."""
    with sqlite3.connect(settings.database) as connection:
        return list(connection.iterdump())


def test_a_save_of_a_played_session_matches_and_the_replay_changes_nothing(
    player: TestClient, referee: TestClient, keyed_settings: Settings
) -> None:
    session_id = start(referee)["id"]
    for command in (*TO_BATTLE, HOLD):
        assert send(player, session_id, command)["accepted"]
    save_id = save(player, session_id)["id"]
    log = ok(referee.get(f"/v1/saves/{save_id}/document"))["payload"]["run"]["command_log"]
    before = (state(player, session_id), ok(player.get(f"/v1/saves/{save_id}")), everything_in(keyed_settings))

    response = referee.post(f"/v1/saves/{save_id}/replay")

    assert ok(response) == {
        "outcome": "matches",
        "commands": len(log),
        "recorded_engine_version": engine_version(),
        "engine_version": engine_version(),
        "differences": [],
        "events_match": True,
        "detail": None,
    }
    assert response.headers["link"] == LICENSE_LINK
    assert (state(player, session_id), ok(player.get(f"/v1/saves/{save_id}")), everything_in(keyed_settings)) == before


def test_the_view_is_osrlibs_referee_view_of_the_replayed_game(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    for command in ROUTE:
        assert send(player, session_id, command)["accepted"]
    save_id = save(player, session_id)["id"]
    result = replayed(referee, save_id, include="view")
    document = ok(referee.get(f"/v1/saves/{save_id}/document"))
    assert result["view"] == replay_session(document).view(Visibility.REFEREE).model_dump(mode="json")
    # A replay runs no listeners, so it has no state of theirs.
    assert result["view"] | {"listener_state": {"osrlib.interpreter": {}}} == ok(
        referee.get(f"/v1/sessions/{session_id}/referee-view")
    )
    problem(referee.post(f"/v1/saves/{save_id}/replay", params={"include": "events"}), 422, "validation_error")


def test_a_return_to_an_adventure_matches(referee: TestClient) -> None:
    campaign = Campaign.start("The Long Walk", Party(members=roll_characters()), id="long-walk")
    campaign.add_adventure(HALL, key="hall")
    first = campaign.open("hall", seed=SEED)
    assert first.execute(LeaveAdventure()).accepted
    campaign.close(first)
    back = campaign.open("hall", seed=SEED + 1)
    assert back.mode.value == "returning"
    assert replayed(referee, stored(referee, save_game(back)))["outcome"] == "matches"
    for command in (ResumeAdventure(), RecordNote(text="Back again.")):
        assert back.execute(command).accepted
    result = replayed(referee, stored(referee, save_game(back)))
    assert (result["outcome"], result["commands"], result["events_match"]) == ("matches", 2, True)


def test_a_save_without_events_matches_and_says_nothing_of_its_events(referee: TestClient) -> None:
    without = replayed(referee, stored(referee, save_game(played(*ROUTE), include_event_log=False)))
    assert (without["outcome"], without["differences"], without["events_match"]) == ("matches", [], None)
    new = replayed(referee, stored(referee, save_game(played())))
    assert (new["outcome"], new["commands"], new["events_match"]) == ("matches", 0, None)


def test_events_that_differ_leave_the_outcome_alone(referee: TestClient) -> None:
    document = save_game(played(*ROUTE))
    del document["payload"]["run"]["event_log"][-1]
    result = replayed(referee, stored(referee, document))
    assert (result["outcome"], result["differences"], result["events_match"]) == ("matches", [], False)


def test_an_edited_save_differs_where_it_was_edited(referee: TestClient) -> None:
    document = save_game(played(*ROUTE, NOTE))
    payload = document["payload"]
    payload["party_state"]["clock"]["rounds"] += 60
    payload["party_state"]["party"]["members"][1]["current_hp"] = 1
    payload["party_state"]["party"]["members"][1]["max_hp"] = 9
    payload["adventure_state"]["journal"] = []
    result = replayed(referee, stored(referee, document), include="view")
    assert (result["outcome"], result["events_match"], result["detail"]) == ("differs", True, None)
    assert {"party_state.clock.rounds", "party_state.party.members.1.max_hp"} <= set(result["differences"])
    assert not any(path.startswith(("run.", "adventure.")) for path in result["differences"])
    # The view is of the replayed game, and not of the edited save.
    assert result["view"]["party"]["members"][1]["max_hp"] == roll_characters()[1].max_hp


def test_the_differences_stop_at_the_first_hundred(referee: TestClient) -> None:
    document = save_game(played(ENTER))
    flags = {f"bell-{number}": True for number in range(MAX_DIFFERENCES + 50)}
    document["payload"]["adventure_state"]["flags"] = flags
    result = replayed(referee, stored(referee, document))
    assert result["outcome"] == "differs"
    assert result["differences"] == [f"adventure_state.flags.bell-{number}" for number in range(MAX_DIFFERENCES)]


def test_a_log_with_a_command_the_game_refuses_stops(referee: TestClient) -> None:
    document = save_game(played(ENTER))
    log = document["payload"]["run"]["command_log"]
    log.append(ENGAGE)
    result = replayed(referee, stored(referee, document), include="view")
    assert (result["outcome"], result["commands"], result["differences"]) == ("stopped", len(log), [])
    assert result["events_match"] is None
    assert "'engage_battle' was rejected: ['session.command.wrong_mode']" in result["detail"]
    assert "view" not in result


def without_state(opening: dict[str, Any]) -> None:
    opening["party_state"] = {}


def with_clock(clock: object) -> Callable[[dict[str, Any]], None]:
    def change(opening: dict[str, Any]) -> None:
        opening["party_state"]["clock"] = clock

    return change


@pytest.mark.parametrize(
    "change",
    [
        without_state,
        with_clock("noon"),
        with_clock({"rounds": "noon"}),
        with_clock({"rounds": "0"}),
        with_clock({"rounds": -1}),
        with_clock({"rounds": True}),
        with_clock({"rounds": 0.5}),
    ],
)
def test_an_opening_without_a_usable_clock_stops_before_the_replay(
    referee: TestClient, change: Callable[[dict[str, Any]], None]
) -> None:
    document = save_game(played(ENTER))
    change(document["payload"]["run"]["opening"])
    save_id = stored(referee, document)
    with mock.patch("bxapi.replay.replay_session") as called:
        result = replayed(referee, save_id)
    called.assert_not_called()
    commands = len(document["payload"]["run"]["command_log"])
    assert (result["outcome"], result["commands"], result["events_match"]) == ("stopped", commands, None)
    assert "clock" in result["detail"]


def test_an_opening_osrlib_refuses_stops_with_a_short_message(referee: TestClient) -> None:
    document = save_game(played(ENTER))
    members = document["payload"]["run"]["opening"]["party_state"]["party"]["members"]
    for member in members:
        member |= dict.fromkeys(member, None)
    result = replayed(referee, stored(referee, document))
    assert result["outcome"] == "stopped"
    assert "party_state.party.members.0.name" in result["detail"]
    assert len(result["detail"]) <= MAX_DETAIL_LENGTH


def test_a_save_from_before_osrlib_3_has_nothing_to_replay_from(referee: TestClient) -> None:
    document = save_game(played(ENTER))
    del document["payload"]["run"]["opening"]
    save_id = stored(referee, document)
    problem(referee.post(f"/v1/saves/{save_id}/replay"), 409, "replay_unavailable")
    ok(referee.post(f"/v1/saves/{save_id}/restore"), 201)


def test_a_log_over_the_command_limit_is_refused(
    keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    game = played(*ROUTE)
    most = len(game.command_log)
    referee = make_client(keyed_settings.model_copy(update={"max_replay_commands": most}), REFEREE_KEY)
    assert replayed(referee, stored(referee, save_game(game)))["outcome"] == "matches"
    longer = stored(referee, save_game(played(*ROUTE, NOTE)))
    refused = problem(referee.post(f"/v1/saves/{longer}/replay"), 409, "replay_too_long")
    assert (refused["limit"], refused["value"], refused["maximum"]) == ("commands", most + 1, most)


def test_a_log_over_the_work_limit_is_refused(keyed_settings: Settings, make_client: Callable[..., TestClient]) -> None:
    # Ten days, times two members and 16.
    limited = keyed_settings.model_copy(update={"max_replay_work": 180})
    referee = make_client(limited, REFEREE_KEY)
    assert replayed(referee, stored(referee, save_game(played(TEN_DAYS))))["outcome"] == "matches"
    longer = stored(referee, save_game(played(TEN_DAYS, TEN_DAYS)))
    refused = problem(referee.post(f"/v1/saves/{longer}/replay"), 409, "replay_too_long")
    assert (refused["limit"], refused["value"], refused["maximum"]) == ("work", 360, 180)


def test_the_work_counts_from_the_opening(keyed_settings: Settings, make_client: Callable[..., TestClient]) -> None:
    referee = make_client(keyed_settings.model_copy(update={"max_replay_work": 1}), REFEREE_KEY)
    earlier = played(TEN_DAYS, {"command_type": "leave_adventure"})
    later = GameSession.new(earlier.hand_off().party_state, HALL, seed=SEED)
    assert later.clock.days == 10
    assert replayed(referee, stored(referee, save_game(later)))["outcome"] == "matches"


def test_a_second_replay_is_refused_while_one_runs(referee: TestClient) -> None:
    save_id = stored(referee, save_game(played(ENTER)))
    running, finish = threading.Event(), threading.Event()

    def slow(document: dict[str, Any]) -> GameSession:
        running.set()
        assert finish.wait(10)
        return replay_session(document)

    first: list[dict[str, Any]] = []
    with mock.patch("bxapi.replay.replay_session", slow):
        thread = threading.Thread(target=lambda: first.append(replayed(referee, save_id)))
        thread.start()
        try:
            assert running.wait(10)
            refused = referee.post(f"/v1/saves/{save_id}/replay")
            # A restore needs no replay, so it runs.
            ok(referee.post(f"/v1/saves/{save_id}/restore"), 201)
        finally:
            finish.set()
            thread.join(10)
    problem(refused, 409, "replay_busy")
    assert refused.headers["retry-after"] == "1"
    assert [result["outcome"] for result in first] == ["matches"]
    assert replayed(referee, save_id)["outcome"] == "matches"


def test_a_failed_replay_lets_the_next_one_run(referee: TestClient, keyed_settings: Settings) -> None:
    good = stored(referee, save_game(played(ENTER)))
    bad = stored(referee, save_game(played(ENTER)))
    document = save_game(played(ENTER))
    document["payload"]["run"]["mode"] = "SECRET-TRAP-AT-3,4"
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute("UPDATE saves SET document = ? WHERE id = ?", (json.dumps(document), bad))
    response = referee.post(f"/v1/saves/{bad}/replay")
    problem(response, 500, "session_unreadable")
    assert "SECRET" not in response.text
    assert replayed(referee, good)["outcome"] == "matches"


def test_a_replay_is_for_the_referee_of_the_client_that_has_the_save(
    player: TestClient, referee: TestClient, other: TestClient
) -> None:
    save_id = stored(referee, save_game(played(ENTER)))
    problem(player.post(f"/v1/saves/{save_id}/replay"), 403, "referee_required")
    missing = problem(other.post(f"/v1/saves/{save_id}/replay"), 404, "not_found")
    assert (missing["resource"], missing["id"]) == ("save", save_id)
    problem(referee.post("/v1/saves/sav_missing/replay"), 404, "not_found")
