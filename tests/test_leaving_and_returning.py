"""Characters who stay in town, trips that stay open, fallen parties, and returns to an adventure, through the API."""

import json
from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.clock import TimeUnit
from osrlib.crawl.commands import AdvanceTime, LeaveAdventure
from osrlib.crawl.session import GameSession
from osrlib.persistence import save_game

from bxapi.session_manager import MAX_PARTY_SIZE
from tests.support.adventures import ENTER_HALL, HALL, MARSH
from tests.support.characters import character_at
from tests.support.combat import goblins
from tests.support.scenario import Scenario
from tests.support.sessions import SEED, Oracle, ok, player_bodies, problem

TO_TOWN = {"command_type": "place_party", "location": {"kind": "town"}}
END = {"command_type": "end_expedition"}
LEAVE = {"command_type": "leave_adventure"}


def in_the_hall(player: TestClient, referee: TestClient) -> Scenario:
    party = [character_at("Hild", "fighter", 5), character_at("Bran", "fighter", 5)]
    return Scenario(player, referee, party, adventure=HALL)


def left_behind(member: str) -> dict[str, Any]:
    return {"command_type": "leave_behind", "character_id": member}


def rejoining(member: str) -> dict[str, Any]:
    return {"command_type": "rejoin", "character_id": member}


def carrying_on(*members: str) -> dict[str, Any]:
    return {"command_type": "carry_on", "character_ids": list(members)}


def referee_view(play: Scenario) -> dict[str, Any]:
    return ok(play.referee.get(f"/v1/sessions/{play.id}/referee-view"))


def fallen(player: TestClient, referee: TestClient) -> tuple[Scenario, str, str]:
    """Return a session that ended with Hild dead in the hall, while Bran stays in town."""
    play = in_the_hall(player, referee)
    hild, bran = play.members
    play.play(left_behind(bran), ENTER_HALL, {"command_type": "damage_member", "character_id": hild, "amount": 999})
    assert play.view()["mode"] == "game_over"
    return play, hild, bran


# Staying in town


def test_a_character_who_stays_in_town_can_rejoin(player: TestClient, referee: TestClient) -> None:
    play = in_the_hall(player, referee)
    hild, bran = play.members
    departed = play.accept(left_behind(bran))
    [removed] = [event for event in departed["events"] if event["event_type"] == "member_removed"]
    assert removed["waits_in_town"] is True
    view = play.view()
    assert view["marching_order"] == [hild]
    assert [away["id"] for away in view["away"]] == [bran]
    assert view["town_rejoin_rejections"] == {bran: []}
    outcome = play.accept(rejoining(bran))
    [added] = [event for event in outcome["events"] if event["event_type"] == "member_added"]
    assert added["returned"] is True
    assert added["previous_kind"] == added["kind"] == "player_character"
    assert play.view()["marching_order"] == [hild, bran] and play.view()["away"] == []
    play.refuse(rejoining(bran), "party.rejoin.not_away")


def test_only_a_referee_sees_the_record_of_a_character_who_stays_in_town(
    player: TestClient, referee: TestClient
) -> None:
    party = [character_at(name, "fighter", 5) for name in ("Hild", "Bran")]
    party[1].inventory.purse.gp = 73519
    play = Scenario(player, referee, party, adventure=HALL)
    _, bran = play.members
    play.play({"command_type": "advance_time", "n": 98765, "unit": "round"})
    outcome = play.accept(left_behind(bran), include="view")
    [record] = referee_view(play)["away"]
    assert record["character"]["inventory"]["purse"]["gp"] == 73519
    left_round = record["left_round"]
    assert left_round >= 98765
    # The clock goes on, so that no public value equals the round when the character left.
    later = play.accept({"command_type": "rest", "kind": "day"}, include="view")
    for view in (outcome["view"], later["view"], play.view()):
        [seen] = view["away"]
        assert seen == {
            "id": bran,
            "name": "Bran",
            "class_id": "fighter",
            "class_name": "Fighter",
            "kind": "player_character",
            "conditions": [],
            "dead": False,
            "level": 5,
            "town_id": None,
            "town_name": HALL.town.name,
        }
    log = json.dumps(play.log())
    for text in (json.dumps(later), log, *player_bodies(player, play.id)):
        for secret in ("73519", str(left_round), "left_round", "refused_by", "treasure_baseline_cp"):
            assert secret not in text
    assert "73519" not in json.dumps(outcome) and "left_round" not in json.dumps(outcome)


# Trips that stay open


def test_a_trip_stays_open_in_town_until_the_party_ends_it(player: TestClient, referee: TestClient) -> None:
    play = in_the_hall(player, referee)
    play.refuse(END, "town.expedition.none_open")
    play.play(ENTER_HALL, TO_TOWN)
    assert play.view()["expedition_open"] is True
    play.refuse(ENTER_HALL, "town.expedition.open")
    play.refuse(LEAVE, "town.expedition.open")
    play.play(END)
    assert play.view()["expedition_open"] is False
    play.play(ENTER_HALL, TO_TOWN | {"ends_expedition": True})
    assert play.view()["expedition_open"] is False


# Fallen parties


def test_carrying_on_replaces_a_fallen_party_and_a_referee_resumes_the_game(
    player: TestClient, referee: TestClient
) -> None:
    play, hild, bran = fallen(player, referee)
    outcome = play.accept(carrying_on(bran))
    assert (outcome["mode"], outcome["ended"]) == ("game_over", True)
    view = play.view()
    assert view["marching_order"] == [bran] and view["party_fallen"] is False
    assert hild not in [member["id"] for member in view["party"]]
    play.refuse(carrying_on(bran), "party.carry_on.not_fallen")
    play.refuse(ENTER_HALL, "session.command.wrong_mode")
    # A referee brings the new party back into play.
    placed = play.accept(TO_TOWN | {"ends_expedition": True})
    assert (placed["mode"], placed["ended"]) == ("town", False)
    play.play(ENTER_HALL)


def test_a_new_member_does_not_restore_a_fallen_party(player: TestClient, referee: TestClient) -> None:
    play, _, bran = fallen(player, referee)
    play.play(TO_TOWN)
    recruit = character_at("Wren", "thief", 1).to_document()["payload"]
    play.play({"command_type": "add_member", "character": recruit})
    for command in (ENTER_HALL, rejoining(bran)):
        play.refuse(command, "party.fallen")
    outcome = play.accept(LEAVE)
    assert (outcome["mode"], outcome["ended"]) == ("game_over", True)


# The server's limit


def test_carrying_on_with_more_characters_than_the_server_allows_is_refused(
    player: TestClient, referee: TestClient
) -> None:
    play, _, _ = fallen(player, referee)
    before = play.snapshot()
    crowd = carrying_on(*(f"character-{number:04}" for number in range(1, MAX_PARTY_SIZE + 2)))
    for path in ("commands", "commands/preview"):
        found = problem(player.post(f"/v1/sessions/{play.id}/{path}", json=crowd), 422, "party_invalid")
        assert str(MAX_PARTY_SIZE) in found["detail"]
    assert play.snapshot() == before
    play.refuse(carrying_on(*crowd["character_ids"][:MAX_PARTY_SIZE]), "party.rejoin.not_away")


# Returning to an adventure


def test_an_imported_return_resumes_and_a_player_sees_nothing_of_the_time_away(
    player: TestClient, referee: TestClient
) -> None:
    # No operation starts a session from a party that comes back, so only a save that osrlib wrote has one.
    first = Oracle([character_at("Hild", "fighter", 5)], adventure=MARSH)
    [hild] = [member.id for member in first.game.party.members]
    assert hild is not None
    for command in (
        {"command_type": "set_out"},
        goblins(90, stance="friendly"),
        {"command_type": "part_ways"},
        {"command_type": "enter_town"},
        {"command_type": "set_flag", "key": "bell", "value": True},
        LEAVE,
    ):
        assert first.execute(command)["accepted"], command
    left = first.game.hand_off()
    # The party spends three days in another adventure before it comes back.
    elsewhere = GameSession.new(left.party_state, HALL, seed=SEED)
    assert elsewhere.execute(AdvanceTime(n=3, unit=TimeUnit.DAY)).accepted
    assert elsewhere.execute(LeaveAdventure()).accepted
    later = elsewhere.hand_off().party_state
    back = GameSession.new(
        later, MARSH, seed=SEED, setting_state=left.setting_state, adventure_state=left.adventure_state
    )
    play = Scenario.restored(player, referee, save_game(back))
    assert play.view()["mode"] == "returning"
    play.refuse({"command_type": "set_out"}, "session.command.wrong_mode")

    before, seen = len(play.log(referee=True)), play.log()
    outcome = play.accept({"command_type": "resume_adventure"}, include="view")
    assert (outcome["mode"], outcome["ended"]) == ("town", False)
    happened = play.log(referee=True)[before:]
    missed = [event for event in happened if event["visibility"] == "referee"]
    assert "dawn_dusk" in {event["event_type"] for event in missed}
    assert [event["event_type"] for event in outcome["events"]] == ["adventure_resumed"]
    assert play.log() == seen + outcome["events"]
    for text in (json.dumps(outcome), *player_bodies(player, play.id)):
        assert "dawn_dusk" not in text
    play.play({"command_type": "set_out"})
