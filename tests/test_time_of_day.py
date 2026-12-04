from typing import Any

from fastapi.testclient import TestClient
from osrlib.crawl.adventure import Adventure
from osrlib.crawl.dungeon import DoorSpec, Edge, EdgeKind
from osrlib.crawl.gates import GateSpec, TimeOfDayCondition
from osrlib.crawl.narrative import NarrativeBlock
from osrlib.crawl.triggers import AreaEnteredPattern, TriggerSpec

from bxapi.adventures import adventure_document

from .test_referee_rulings import player_bodies
from .test_sessions import (
    EAST,
    ENTER,
    Oracle,
    barrow_with_guard_room,
    ok,
    roll_characters,
    send,
    start,
    unhandled,
)
from .test_waking import codes

NIGHT = TimeOfDayCondition(period="night")
NIGHT_DOOR = GateSpec(
    condition=NIGHT,
    narrative=NarrativeBlock(refusal="The door opens only after dark.", success="The door swings open in the dark."),
)
BATS = TriggerSpec(
    id="bats",
    when=AreaEnteredPattern(dungeon_id="barrow", level_number=1, area_id="guard_room"),
    conditions=(NIGHT,),
    narrative=NarrativeBlock(journal="Bats pour out of the guard room."),
)


def barrow_under_the_sky() -> Adventure:
    """Return the barrow open to the sky from 5 p.m., with a door east of the entrance that opens only at night, an
    empty guard room whose bats come out after dark, and no wandering monsters."""
    adventure = barrow_with_guard_room(encounter=None)
    dungeon = adventure.dungeons[0]
    level = dungeon.levels[0]
    edges = {**level.edges, "1,0:west": Edge(kind=EdgeKind.DOOR, door=DoorSpec(requires=NIGHT_DOOR))}
    level = level.model_copy(
        update={"edges": edges, "light": "open_sky", "wandering": level.wandering.model_copy(update={"enabled": False})}
    )
    dungeons = (dungeon.model_copy(update={"levels": (level, *dungeon.levels[1:])}),)
    changes = {"start_hour": 17, "dawn_hour": 6, "dusk_hour": 18, "dungeons": dungeons, "triggers": (BATS,)}
    return Adventure.model_validate(adventure.model_dump(mode="json") | changes)


UNDER_THE_SKY = barrow_under_the_sky()
OPEN = {"command_type": "open_door", "direction": "east"}
REST = {"command_type": "rest", "kind": "turn"}
NIGHT_REST = {"command_type": "rest", "kind": "night"}


def lights(outcome: dict[str, Any]) -> list[tuple[str, str]]:
    """Return the code and message of each `light` event in a command outcome."""
    return [
        (event["code"], message)
        for event, message in zip(outcome["events"], outcome["messages"], strict=True)
        if event["event_type"] == "light"
    ]


def test_the_hour_divides_day_from_night(player: TestClient, referee: TestClient) -> None:
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(UNDER_THE_SKY)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=UNDER_THE_SKY)
    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view == oracle.view()
    assert (view["hour"], view["daytime"]) == (17, True)

    entered = send(player, session_id, ENTER, include="view")
    assert entered == oracle.execute(ENTER) | {"view": oracle.view()}
    assert entered["view"]["explored"][0]["light"] == "open_sky"

    # By day, the gate on the door refuses the party with the author's text, and the refusal costs nothing.
    refused = send(player, session_id, OPEN)
    assert refused == oracle.execute(OPEN)
    assert refused["rejections"] == [
        {
            "code": "exploration.door.gate_refused",
            "params": {"direction": "east", "refusal": "The door opens only after dark."},
        }
    ]
    # Rest until dusk. The players see the daylight fade on a level open to the sky.
    dusk: list[tuple[str, str]] = []
    while not dusk:
        rested = send(player, session_id, REST, include="view")
        assert rested == oracle.execute(REST) | {"view": oracle.view()}
        dusk = lights(rested)
    assert dusk == [("exploration.light.dusk", "Dusk falls, and the daylight fades.")]
    assert (rested["view"]["hour"], rested["view"]["daytime"]) == (18, False)

    opened = send(player, session_id, OPEN)
    assert opened == oracle.execute(OPEN)
    assert [event["narrative"] for event in opened["events"]] == ["The door swings open in the dark."]
    for command in (EAST, EAST):
        moved = send(player, session_id, command)
        assert unhandled(moved) == unhandled(oracle.execute(command))
    assert [event["text"] for event in moved["events"] if event["event_type"] == "journal_entry_added"] == [
        "Bats pour out of the guard room."
    ]

    # Two nights of rest take the party past dawn.
    dawn: list[tuple[str, str]] = []
    while not dawn:
        rested = send(player, session_id, NIGHT_REST, include="view")
        assert unhandled(rested) == unhandled(oracle.execute(NIGHT_REST) | {"view": oracle.view()})
        dawn = lights(rested)
    assert dawn == [("exploration.light.dawn", "Dawn breaks, and daylight lights the way.")]
    assert rested["view"]["daytime"] is True
    # The players never read the trigger's id or its condition.
    assert all('"time_of_day"' not in body and '"bats"' not in body for body in player_bodies(player, session_id))


def test_a_session_starts_at_eight_by_default(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert (view["hour"], view["daytime"]) == (8, True)
    assert codes(view["wake_member_rejections"]["character-0001"]["character-0002"]) == ["exploration.wake.not_asleep"]
