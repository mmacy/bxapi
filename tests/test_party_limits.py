from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.character import party_to_document
from osrlib.crawl.adventure import Adventure, validate_adventure
from osrlib.crawl.commands import LeaveBehind
from osrlib.data import load_equipment, load_monsters
from osrlib.errors import ContentValidationError
from osrlib.persistence import save_game
from pydantic import ValidationError

from bxapi.errors import MAX_DETAIL_LENGTH

from .support.adventures import BARROW_ID, a_document
from .support.characters import roll_characters
from .support.sessions import Oracle, database, ok, problem, send, store_characters

__all__ = []


def test_new_parties_allow_twenty_characters_from_either_source(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    first = roll_characters()[0]
    for size in (20, 21):
        for source, code in (
            ({"character_ids": [ash] * size}, "validation_error"),
            ({"party_document": party_to_document([first] * size)}, "party_invalid"),
        ):
            response = referee.post("/v1/sessions", json={"adventure_id": BARROW_ID, **source})
            if size == 20:
                assert ok(response, 201)["revision"] == 0
            else:
                problem(response, 422, code)


def _check_both(client: TestClient, session: str, command: dict[str, Any], *, limited: bool) -> None:
    path = f"/v1/sessions/{session}"
    before = ok(client.get(path))["revision"]
    for suffix in ("commands/preview", "commands"):
        response = client.post(f"{path}/{suffix}", json=command)
        if limited:
            problem(response, 422, "party_invalid")
        else:
            ok(response)
        if limited or suffix == "commands/preview":
            assert ok(client.get(path))["revision"] == before


def test_command_and_preview_check_each_addition_and_the_carry_on_selection(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    join = {"command_type": "join_party", "character_ref": "guide"}
    commands = [
        {"command_type": "enrol_recruit", "name": "Ash", "alignment": "lawful", "class_id": "fighter"},
        {
            "command_type": "offer_retainer",
            "character_id": "character-0001",
            "applicant_id": "applicant-0001",
            "wage_cp_per_day": 100,
            "treasure_share_pct": 50,
        },
        join,
        {"command_type": "hold_until_encounter_ends", "command": join},
        {"command_type": "rejoin", "character_id": "away"},
        {"command_type": "add_member", "character": roll_characters()[1].model_dump(mode="json")},
    ]
    for size in (19, 20):
        body = {"adventure_id": BARROW_ID, "character_ids": [ash] * size}
        session = ok(referee.post("/v1/sessions", json=body), 201)["id"]
        for command in commands:
            _check_both(referee, session, command, limited=size == 20)
        selection = {"command_type": "carry_on", "character_ids": [f"away-{i}" for i in range(size + 1)]}
        _check_both(referee, session, selection, limited=size == 20)


def test_only_a_standing_party_needs_room_to_leave_a_character_in_town(referee: TestClient) -> None:
    game = Oracle(roll_characters() + roll_characters()[:1]).game
    assert game.execute(LeaveBehind(character_id="character-0001")).accepted
    document = save_game(game)
    state = document["payload"]["party_state"]
    waiting = state["away"][0]
    state["away"] = [waiting | {"character": waiting["character"] | {"id": f"waiting-{i}"}} for i in range(99)]
    leave = {"command_type": "leave_behind", "character_id": "character-0002"}
    for count in (99, 100):
        imported = ok(referee.post("/v1/saves/import", json=document), 201)
        session = ok(referee.post(f"/v1/saves/{imported['id']}/restore"), 201)["id"]
        _check_both(referee, session, leave, limited=count == 100)
        if count == 99:
            assert len(ok(referee.get(f"/v1/sessions/{session}/view"))["away"]) == 100
            state["away"].append(waiting)
        else:
            for member in ("character-0002", "character-0003"):
                damage = {"command_type": "damage_member", "character_id": member, "amount": 999}
                assert send(referee, session, damage)["accepted"]
            assert ok(referee.get(f"/v1/sessions/{session}/view"))["party_fallen"]
            _check_both(referee, session, leave, limited=False)


def test_only_the_referee_gets_the_stored_adventures_validation_errors(referee: TestClient, player: TestClient) -> None:
    document = a_document()
    document["payload"]["town"]["travel_turns"] = {"hidden-dungeon": "invalid"}
    row = database(referee).insert_adventure("game", name="Old", info={}, document=document)
    body = {"adventure_id": row.id, "character_ids": store_characters(referee)}
    for path in ("/v1/sessions", "/v1/characters/generate-party"):
        visible = problem(player.post(path, json=body), 422, "content_invalid")
        assert "hidden-dungeon" not in str(visible)
        assert {"errors", "error_count"}.isdisjoint(visible)
        full = problem(referee.post(path, json=body), 422, "content_invalid")
        assert "hidden-dungeon" in full["detail"]
        assert full["errors"][0]["loc"][-1] == "hidden-dungeon"


@pytest.mark.parametrize("turns", [2, "invalid"])
@pytest.mark.parametrize("over_limit", [False, True])
def test_start_logs_the_adventure_id_and_counts_omitted_characters(
    referee: TestClient, player: TestClient, caplog: pytest.LogCaptureFixture, turns: int | str, over_limit: bool
) -> None:
    document = a_document()
    count = 2200 if over_limit else 40
    document["payload"]["town"]["travel_turns"] = {f"dungeon-{i:02}-café": turns for i in range(count)}
    with pytest.raises((ContentValidationError, ValidationError)) as caught:
        adventure = Adventure.model_validate(document["payload"])
        validate_adventure(adventure, load_monsters(), load_equipment())
    message = str(caught.value)
    assert len(message) > MAX_DETAIL_LENGTH and f"dungeon-{count - 1}" in message
    if over_limit:
        omitted = len(message) - 100_000
        assert omitted > 0
        expected = f"{message[:100_000]}... [characters omitted: {omitted}]"
    else:
        assert len(message) <= 100_000
        expected = message

    row = database(referee).insert_adventure("game", name="Old", info={}, document=document)
    body = {"adventure_id": row.id, "character_ids": store_characters(referee)}
    for client in (player, referee):
        caplog.clear()
        response = client.post("/v1/sessions", json=body)
        detail = problem(response, 422, "content_invalid")["detail"]
        [logged] = [line for line in caplog.messages if row.id in line]
        assert logged.endswith(expected)
        if client is player:
            assert "dungeon-" not in response.text
        else:
            assert "dungeon-00" in detail and len(detail) <= MAX_DETAIL_LENGTH
