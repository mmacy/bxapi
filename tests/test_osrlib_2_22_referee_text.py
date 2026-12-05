"""Referee text and player text for places, which osrlib 2.22.0 adds, through HTTP.

osrlib 2.22.0 adds `referee_notes` to a town, a dungeon, a level, and an area, plus an adventure's `referee_sections`
and `roster`. osrlib never reads them, and no player view or event includes them. It also adds a dungeon's `description`
and a level's `name` and `description`, which the player view shows once the party reaches the place. The server adds
no logic for either, so the tests plant a distinct sentinel string in each field and search everything a player can
read.
"""

import copy
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.crawl.adventure import Adventure, RefereeSection, RosterEntry, TownSpec, find_unknown_fields
from osrlib.crawl.dungeon import (
    AreaSpec,
    Direction,
    DungeonSpec,
    Edge,
    EdgeKind,
    LevelSpec,
    TransitionSpec,
    WanderingSpec,
)

from bxapi.adventures import MAX_UNKNOWN_FIELDS, adventure_document, builtin_adventures

from .scenario import Scenario
from .test_sessions import BARROW_ID, EAST, WEST, ok, problem, roll_characters, start
from .test_sessions import ENTER as ENTER_BARROW

ENTER = {"command_type": "enter_dungeon", "dungeon_id": "annals"}
USE_STAIRS = {"command_type": "use_stairs"}
REFEREE_SENTINELS = {
    "town_notes": "SENTINEL-REFEREE-TOWN-7F3A",
    "dungeon_notes": "SENTINEL-REFEREE-DUNGEON-91C2",
    "level_notes": "SENTINEL-REFEREE-LEVEL-ONE-5D08",
    "second_level_notes": "SENTINEL-REFEREE-LEVEL-TWO-B4E6",
    "area_notes": "SENTINEL-REFEREE-AREA-2A97",
    "section_title": "SENTINEL-REFEREE-SECTION-TITLE-E310",
    "section_text": "SENTINEL-REFEREE-SECTION-TEXT-68BD",
    "roster_name": "SENTINEL-REFEREE-ROSTER-NAME-C45F",
    "roster_notes": "SENTINEL-REFEREE-ROSTER-NOTES-0D7E",
}
PLAYER_SENTINELS = {
    "dungeon_description": "SENTINEL-PLAYER-DUNGEON-3B91",
    "level_name": "SENTINEL-PLAYER-LEVEL-ONE-NAME-A8C4",
    "level_description": "SENTINEL-PLAYER-LEVEL-ONE-TEXT-17F5",
    "second_level_name": "SENTINEL-PLAYER-LEVEL-TWO-NAME-D2E9",
    "second_level_description": "SENTINEL-PLAYER-LEVEL-TWO-TEXT-6C03",
}
AREA_TEXT = "Dust lies thick on the hall's flagstones."
NEW_FIELDS = ("dungeon_description", "level_name", "level_description")


def the_annals() -> Adventure:
    """Return an adventure with a sentinel in every field that osrlib 2.22.0 adds, on two levels joined by stairs."""
    first = LevelSpec(
        number=1,
        width=2,
        height=1,
        entrance=(0, 0),
        wandering=WanderingSpec(chance_in_six=0),
        name=PLAYER_SENTINELS["level_name"],
        description=PLAYER_SENTINELS["level_description"],
        referee_notes=REFEREE_SENTINELS["level_notes"],
        edges={"1,0:west": Edge(kind=EdgeKind.OPEN)},
        areas=(
            AreaSpec(
                id="hall",
                name="Hall",
                description=AREA_TEXT,
                referee_notes=REFEREE_SENTINELS["area_notes"],
                cells=((1, 0),),
            ),
        ),
        transitions=(
            TransitionSpec(
                kind="stairs_down",
                position=(0, 0),
                to_dungeon_id="annals",
                to_level_number=2,
                to_position=(0, 0),
                to_facing=Direction.SOUTH,
            ),
        ),
    )
    second = LevelSpec(
        number=2,
        width=1,
        height=1,
        entrance=(0, 0),
        wandering=WanderingSpec(chance_in_six=0),
        name=PLAYER_SENTINELS["second_level_name"],
        description=PLAYER_SENTINELS["second_level_description"],
        referee_notes=REFEREE_SENTINELS["second_level_notes"],
        transitions=(
            TransitionSpec(
                kind="stairs_up",
                position=(0, 0),
                to_dungeon_id="annals",
                to_level_number=1,
                to_position=(0, 0),
                to_facing=Direction.NORTH,
            ),
        ),
    )
    return Adventure(
        name="The Annals",
        description="A ruined archive under the hill.",
        town=TownSpec(
            name="Ashford",
            description="A quiet village.",
            referee_notes=REFEREE_SENTINELS["town_notes"],
            travel_turns={"annals": 1},
        ),
        dungeons=(
            DungeonSpec(
                id="annals",
                name="The Annals",
                description=PLAYER_SENTINELS["dungeon_description"],
                referee_notes=REFEREE_SENTINELS["dungeon_notes"],
                levels=(first, second),
            ),
        ),
        referee_sections=(
            RefereeSection(kind="background", title=REFEREE_SENTINELS["section_title"], text="Why the archive fell."),
            RefereeSection(kind="running", title="Running it", text=REFEREE_SENTINELS["section_text"]),
        ),
        roster=(
            RosterEntry(
                id="warden",
                name=REFEREE_SENTINELS["roster_name"],
                kind="npc",
                referee_notes=REFEREE_SENTINELS["roster_notes"],
            ),
            RosterEntry(id="mice", name="The mice", kind="faction"),
        ),
    )


ANNALS = the_annals()


def annals_document() -> dict[str, Any]:
    return copy.deepcopy(adventure_document(ANNALS))


def text_of(*bodies: Any) -> str:
    """Return the serialized JSON of every body, to search for a string anywhere in it."""
    return "\n".join(json.dumps(body, sort_keys=True) for body in bodies)


def leaked(reads: list[str], sentinels: dict[str, str]) -> list[str]:
    """Return the names of the sentinels that appear in any of the texts."""
    return [name for name, sentinel in sentinels.items() if any(sentinel in read for read in reads)]


def what_a_player_can_read(player: TestClient, session_id: str, adventure_id: str) -> list[str]:
    """Return the text of every response a player gets about the adventure and the session."""
    paths = [
        ("/v1/adventures", {"limit": 200}),
        (f"/v1/adventures/{adventure_id}", {}),
        ("/v1/sessions", {"limit": 200}),
        (f"/v1/sessions/{session_id}", {}),
        (f"/v1/sessions/{session_id}/view", {}),
        (f"/v1/sessions/{session_id}/commands", {}),
        (f"/v1/sessions/{session_id}/events", {"limit": 500}),
        ("/v1/saves", {"limit": 200}),
    ]
    responses = [player.get(path, params=params) for path, params in paths]
    for (path, _), response in zip(paths, responses, strict=True):
        assert response.status_code == 200, (path, response.status_code, response.text)
    return [response.text for response in responses]


def test_every_referee_field_uploads_without_a_warning(player: TestClient, referee: TestClient) -> None:
    document = annals_document()
    assert find_unknown_fields(document["payload"]) == ()
    for sentinel in REFEREE_SENTINELS.values():
        assert sentinel in text_of(document)

    checked = ok(player.post("/v1/adventures/validate", json=document))
    assert checked["valid"] is True
    assert (checked["unknown_fields"], checked["unknown_field_count"]) == ([], 0)
    uploaded = ok(player.post("/v1/adventures", json=document), 201)
    assert (uploaded["unknown_fields"], uploaded["unknown_field_count"]) == ([], 0)
    assert ok(referee.get(f"/v1/adventures/{uploaded['id']}/document")) == document


def test_a_player_reads_no_referee_text_from_the_adventure_routes(player: TestClient) -> None:
    document = annals_document()
    validated = player.post("/v1/adventures/validate", json=document)
    uploaded = player.post("/v1/adventures", json=document)
    assert (validated.status_code, uploaded.status_code) == (200, 201)
    adventure_id = uploaded.json()["id"]
    listed = player.get("/v1/adventures", params={"limit": 200})
    shown = player.get(f"/v1/adventures/{adventure_id}")
    assert (listed.status_code, shown.status_code) == (200, 200)
    reads = [validated.text, uploaded.text, listed.text, shown.text]
    assert "The Annals" in reads[-1]
    assert leaked(reads, REFEREE_SENTINELS) == []


def test_the_adventure_info_names_the_dungeons_and_leaves_out_their_text(player: TestClient) -> None:
    info = ok(player.post("/v1/adventures", json=annals_document()), 201)
    assert info["dungeons"] == [{"id": "annals", "name": "The Annals"}]
    assert info["town"] == {"name": "Ashford", "description": "A quiet village."}
    assert PLAYER_SENTINELS["dungeon_description"] not in text_of(info)
    assert ok(player.get(f"/v1/adventures/{info['id']}"))["dungeons"] == [{"id": "annals", "name": "The Annals"}]


def test_no_referee_text_reaches_a_player_while_the_party_plays_through_the_adventure(
    player: TestClient, referee: TestClient
) -> None:
    adventure_id = ok(player.post("/v1/adventures", json=annals_document()), 201)["id"]
    play = Scenario(player, referee, roll_characters(), adventure=ANNALS)
    outcomes: list[str] = []
    reads: list[str] = what_a_player_can_read(player, play.id, adventure_id)
    # The route goes down the stairs and back up them, so the party reaches every place the adventure has.
    for command in (ENTER, EAST, WEST, USE_STAIRS, USE_STAIRS):
        outcomes.append(text_of(play.accept(command, include="view")))
        reads += what_a_player_can_read(player, play.id, adventure_id)
    reads += outcomes
    assert any(AREA_TEXT in read for read in reads), "the player reads an area's description"
    assert leaked(reads, PLAYER_SENTINELS) == list(PLAYER_SENTINELS), "the search finds the text a player may read"
    assert leaked(reads, REFEREE_SENTINELS) == []


def test_a_referee_reads_every_referee_text_and_a_player_is_refused(player: TestClient, referee: TestClient) -> None:
    document = annals_document()
    adventure_id = ok(player.post("/v1/adventures", json=document), 201)["id"]
    play = Scenario(player, referee, roll_characters(), adventure=ANNALS)
    play.play(ENTER, EAST)
    saved = ok(referee.post(f"/v1/sessions/{play.id}/saves", json={}), 201)

    stored = ok(referee.get(f"/v1/adventures/{adventure_id}/document"))
    in_view = ok(referee.get(f"/v1/sessions/{play.id}/referee-view"))["adventure"]
    in_save = ok(referee.get(f"/v1/saves/{saved['id']}/document"))
    for name, sentinel in REFEREE_SENTINELS.items():
        for where, body in (("document", stored), ("referee view", in_view), ("save", in_save)):
            assert sentinel in text_of(body), (name, where)
    assert in_view == ANNALS.model_dump(mode="json")
    assert stored == document

    for response in (
        player.get(f"/v1/adventures/{adventure_id}/document"),
        player.get(f"/v1/sessions/{play.id}/referee-view"),
        player.get(f"/v1/saves/{saved['id']}/document"),
    ):
        problem(response, 403, "referee_required")
        assert leaked([response.text], REFEREE_SENTINELS) == []


def test_no_event_has_referee_text_in_the_players_log_or_the_referees(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=ANNALS)
    play.play(ENTER, EAST)
    play.accept(WEST, referee_events=True)
    assert leaked([text_of(play.log())], REFEREE_SENTINELS) == []
    assert leaked([text_of(play.log(referee=True))], REFEREE_SENTINELS) == []


def break_roster_ids(payload: dict[str, Any]) -> None:
    payload["roster"][1]["id"] = payload["roster"][0]["id"]


def empty_section_text(payload: dict[str, Any]) -> None:
    payload["referee_sections"][0]["text"] = ""


def unknown_section_kind(payload: dict[str, Any]) -> None:
    payload["referee_sections"][0]["kind"] = "epilogue"


def empty_roster_name(payload: dict[str, Any]) -> None:
    payload["roster"][0]["name"] = ""


REFUSED_CHANGES = {
    "two roster entries with one id": (break_roster_ids, "roster ids must be unique"),
    "referee section with no text": (empty_section_text, "referee_sections.0.text"),
    "referee section of an unknown kind": (unknown_section_kind, "referee_sections.0.kind"),
    "roster entry with no name": (empty_roster_name, "roster.0.name"),
}


@pytest.mark.parametrize(("change", "reason"), REFUSED_CHANGES.values(), ids=REFUSED_CHANGES.keys())
def test_referee_text_osrlib_refuses_is_content_invalid_on_upload_and_validate(
    player: TestClient, change: Any, reason: str
) -> None:
    document = annals_document()
    change(document["payload"])
    with pytest.raises(ValueError):
        Adventure.model_validate(document["payload"])
    refused = problem(player.post("/v1/adventures", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    checked = ok(player.post("/v1/adventures/validate", json=document))
    assert (checked["valid"], checked["code"]) == (False, "content_invalid")
    assert reason in checked["detail"]
    assert ok(player.get("/v1/adventures", params={"limit": 200}))["total"] == len(builtin_adventures())


def test_an_unknown_field_in_a_roster_entry_or_a_section_is_reported_with_its_place(player: TestClient) -> None:
    document = annals_document()
    document["payload"]["roster"][1]["mood"] = "nervous"
    document["payload"]["referee_sections"][0]["colour"] = "red"
    document["payload"]["dungeons"][0]["levels"][0]["areas"][0]["referee_note"] = "A misspelling of referee_notes."
    expected = [warning.model_dump(mode="json") for warning in find_unknown_fields(document["payload"])]
    assert {(warning["location"], warning["model"]) for warning in expected} == {
        ("roster[1].mood", "RosterEntry"),
        ("referee_sections[0].colour", "RefereeSection"),
        ("dungeons[0].levels[0].areas[0].referee_note", "AreaSpec"),
    }
    assert len(expected) <= MAX_UNKNOWN_FIELDS

    for response in (
        player.post("/v1/adventures/validate", json=document),
        player.post("/v1/adventures", json=document),
    ):
        assert response.status_code in (200, 201)
        assert response.json()["unknown_fields"] == expected
        assert response.json()["unknown_field_count"] == 3


def test_a_player_sees_the_text_of_a_dungeon_and_a_level_only_once_the_party_reaches_it(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=ANNALS)
    first = PLAYER_SENTINELS
    in_town = play.view()
    assert (in_town["dungeons"], in_town["explored"]) == ([], [])
    assert leaked([text_of(in_town)], PLAYER_SENTINELS) == []

    play.accept(ENTER)
    entered = play.view()
    assert [(dungeon["id"], dungeon["name"], dungeon["description"]) for dungeon in entered["dungeons"]] == [
        ("annals", "The Annals", first["dungeon_description"])
    ]
    [level] = entered["explored"]
    assert (level["level_number"], level["name"], level["description"]) == (
        1,
        first["level_name"],
        first["level_description"],
    )
    assert leaked([text_of(entered)], PLAYER_SENTINELS) == ["dungeon_description", "level_name", "level_description"]

    play.accept(EAST)
    play.accept(WEST)
    play.accept(USE_STAIRS)
    deeper = play.view()
    levels = {level["level_number"]: level for level in deeper["explored"]}
    assert levels[1]["name"] == first["level_name"]
    assert (levels[2]["name"], levels[2]["description"]) == (
        first["second_level_name"],
        first["second_level_description"],
    )
    assert [dungeon["description"] for dungeon in deeper["dungeons"]] == [first["dungeon_description"]]


def test_the_view_of_an_adventure_without_the_new_fields_has_them_empty(
    player: TestClient, referee: TestClient
) -> None:
    barrow = builtin_adventures()[BARROW_ID].adventure
    assert barrow.dungeons[0].description == "" and barrow.dungeons[0].levels[0].name == ""
    uploaded = ok(
        player.post("/v1/adventures", json=copy.deepcopy(dict(builtin_adventures()[BARROW_ID].document))), 201
    )
    session = start(referee, adventure_id=uploaded["id"])
    for command in (ENTER_BARROW, EAST):
        ok(referee.post(f"/v1/sessions/{session['id']}/commands", json=command))
    view = ok(player.get(f"/v1/sessions/{session['id']}/view"))
    assert [dungeon["description"] for dungeon in view["dungeons"]] == [""]
    assert view["explored"] and all((level["name"], level["description"]) == ("", "") for level in view["explored"])

    play = Scenario(player, referee, roll_characters())
    play.play(ENTER_BARROW, EAST)
    assert all((level["name"], level["description"]) == ("", "") for level in play.view()["explored"])
    assert [dungeon["description"] for dungeon in play.view()["dungeons"]] == [""]
