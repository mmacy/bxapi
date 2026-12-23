"""Check the commands that osrlib plays as several commands in one request."""

from typing import Any

from fastapi.testclient import TestClient

from .support.characters import roll_characters
from .support.scenario import Scenario
from .support.sessions import ok, problem

__all__ = []


def logged(play: Scenario) -> list[str]:
    """Return the type of each command in the referee view's command log."""
    view = ok(play.referee.get(f"/v1/sessions/{play.id}/referee-view"))
    return [entry["command_type"] for entry in view["command_log"]]


def rested(outcome: dict[str, Any]) -> list[tuple[str, int, int]]:
    """Return the reason, the days rested, and the days asked for of each `rest_ended` event."""
    ends = [event for event in outcome["events"] if event["event_type"] == "rest_ended"]
    return [(event["reason"], event["days"], event["days_asked"]) for event in ends]


def test_a_rest_of_several_days_is_one_revision_and_several_log_entries(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(player, referee, roll_characters())
    before = play.view()
    [day] = [rest for rest in before["rests"] if rest["kind"] == "day"]
    outcome = play.accept({"command_type": "rest", "kind": "day", "days": 3})
    assert outcome["revision"] == 1
    assert rested(outcome) == [("completed", 3, 3)]
    assert logged(play) == ["rest", "rest", "rest", "conclude_rest"]
    after = play.view()
    assert after["clock_rounds"] == day["ends_clock_rounds"] + 2 * 8640
    assert after["hour"] == (after["start_hour"] + after["clock_rounds"] // 360) % 24


def test_a_rest_of_one_day_has_no_closing_event(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters())
    assert rested(play.accept({"command_type": "rest", "kind": "day"})) == []
    assert logged(play) == ["rest"]


def test_days_belong_to_a_rest_of_whole_days(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters())
    for body in ({"kind": "night", "days": 2}, {"kind": "day", "days": 29}, {"kind": "day", "days": 0}):
        command = {"command_type": "rest"} | body
        problem(player.post(f"/v1/sessions/{play.id}/commands", json=command), 422, "validation_error")
