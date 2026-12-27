"""Opening, closing, and abandoning a campaign's runs, and attaching a session to one, through the API."""

import itertools
import json
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from osrlib.core.character import Character
from osrlib.core.events import Visibility
from osrlib.core.validation import Rejection
from osrlib.core.wilderness import Terrain
from osrlib.crawl.adventure import Adventure, Setting, SettingTown, TownSpec
from osrlib.crawl.campaign import Campaign
from osrlib.crawl.interpreter import Interpreter
from osrlib.crawl.party import Party
from osrlib.crawl.quests import ObjectiveSpec, QuestSpec, TriggerClause
from osrlib.crawl.region import RegionSpec
from osrlib.crawl.session import GameSession
from osrlib.crawl.triggers import TimeElapsedPattern
from osrlib.errors import ContentValidationError
from osrlib.persistence import save_campaign
from osrlib.versioning import SCHEMA_VERSION

from bxapi.campaign_models import CampaignInfo
from bxapi.idempotency import IDEMPOTENCY_KEY_HEADER, REPLAYED_HEADER
from bxapi.settings import Settings

from .conftest import PLAYER_KEY, REFEREE_KEY
from .support.adventures import BARROW, BARROW_ID, MARSH
from .support.campaigns import a_campaign, add, campaigns_of, principal_of
from .support.characters import character_at, roll_characters
from .support.scenario import rejection_codes
from .support.sessions import SEED, Oracle, database, ok, problem, save, send, start, unhandled

ASH, BREE = "character-0001", "character-0002"
LEAVE = {"command_type": "leave_adventure"}
RESUME = {"command_type": "resume_adventure"}
SET_OUT = {"command_type": "set_out"}
NORTH = {"command_type": "travel", "direction": "north"}
KILL_ASH = {"command_type": "damage_member", "character_id": ASH, "amount": 1000}
BREE_STAYS = {"command_type": "leave_behind", "character_id": BREE}
WIN = [
    {"command_type": "activate_quest", "quest_id": "the-idol"},
    {"command_type": "complete_quest", "quest_id": "the-idol"},
]
TWO_DAYS = {"command_type": "advance_time", "unit": "day", "n": 2}
CURSED_SWORD = {"command_type": "grant_item", "character_id": ASH, "item_id": "sword_minus_1_cursed"}


# Requests


def runs_of(campaign_id: str) -> str:
    return f"/v1/campaigns/{campaign_id}/runs"


def open_run(client: TestClient, campaign_id: str, key: str = "barrow", **fields: Any) -> Any:
    return client.post(runs_of(campaign_id), json={"key": key, **fields})


def close(client: TestClient, campaign_id: str, run: int, session_id: str, **options: Any) -> Any:
    return client.post(f"{runs_of(campaign_id)}/{run}/close", json={"session_id": session_id}, **options)


def abandon(client: TestClient, campaign_id: str, run: int, **options: Any) -> Any:
    return client.post(f"{runs_of(campaign_id)}/{run}/abandon", **options)


def attach(client: TestClient, campaign_id: str, run: int, session_id: str) -> Any:
    return client.put(f"{runs_of(campaign_id)}/{run}/session", json={"session_id": session_id})


def restored(client: TestClient, save_id: str) -> str:
    return ok(client.post(f"/v1/saves/{save_id}/restore"), 201)["id"]


def idempotency_key(value: str) -> dict[str, str]:
    return {IDEMPOTENCY_KEY_HEADER: value}


def info_of(client: TestClient, campaign_id: str) -> dict[str, Any]:
    return campaigns_of(client).info(principal_of(client), campaign_id).model_dump(mode="json")


def stored(client: TestClient, campaign_id: str) -> Any:
    """Return everything the database has for a campaign of the client."""
    return database(client).get_campaign_with_document(principal_of(client).client, campaign_id)


def refused(response: Any, *codes: str) -> list[dict[str, Any]]:
    """Check that osrlib refused the request with `codes`, and return its rejections."""
    body = problem(response, 409, "campaign_refused")
    assert rejection_codes(body) == list(codes)
    return body["rejections"]


def conflict(response: Any, reason: str) -> None:
    assert problem(response, 409, "campaign_conflict")["reason"] == reason


@pytest.fixture
def campaign(referee: TestClient) -> CampaignInfo:
    """A campaign of Ash and Bree with the barrow published, at revision 1."""
    info = a_campaign(referee)
    add(referee, info.id)
    return info


def opened(client: TestClient, campaign_id: str, key: str = "barrow", *commands: dict[str, Any]) -> str:
    """Open a run, send commands to its session, each of which has to be accepted, and return the session's id."""
    session_id = ok(open_run(client, campaign_id, key), 201)["session"]["id"]
    for command in commands:
        assert send(client, session_id, command)["accepted"], command
    return session_id


# The paths, beside osrlib's own campaign


class Twin:
    """A campaign on the server beside one in osrlib, which plays the same runs with the same seeds.

    A referee opens each run, because only a referee chooses a seed, and a player closes and abandons it.
    """

    def __init__(
        self,
        player: TestClient,
        referee: TestClient,
        *,
        party: list[Character] | None = None,
        setting: Setting | None = None,
    ) -> None:
        self.player = player
        self.referee = referee
        members = roll_characters() if party is None else party
        copies = [member.model_copy(deep=True) for member in members]
        info = a_campaign(referee, party=None if party is None else Party(members=members), setting=setting)
        self.id = info.id
        self.campaign = Campaign.start(info.name, Party(members=copies), id=info.id, setting=setting)
        self.run = 0
        self.session_id = ""
        self.oracle: Oracle | None = None

    def add(self, key: str, adventure: Adventure = BARROW) -> None:
        add(self.referee, self.id, key=key, adventure=BARROW_ID if adventure is BARROW else adventure)
        self.campaign.add_adventure(adventure, key=key)

    def open(self, key: str, *, seed: int = SEED) -> str:
        """Open a run on both sides and return the session's mode."""
        body = ok(open_run(self.referee, self.id, key, seed=seed), 201)
        game = self.campaign.open(key, seed=seed)
        game.register_listener(Interpreter(game))
        self.oracle = Oracle.__new__(Oracle)
        self.oracle.game, self.oracle.revision = game, 0
        self.run, self.session_id = body["run"], body["session"]["id"]
        run = self.campaign.open_run
        assert run is not None and body["run"] == run.number
        assert (body["session"]["mode"], body["session"]["clock"]["rounds"]) == (game.mode, game.clock.rounds)
        self._compare(body["campaign"])
        self.view()
        return body["session"]["mode"]

    @property
    def game(self) -> GameSession:
        assert self.oracle is not None
        return self.oracle.game

    def play(self, *commands: dict[str, Any]) -> dict[str, Any]:
        """Send commands to both games, check that the outcomes are equal and accepted, and return the last one."""
        assert self.oracle is not None
        outcome: dict[str, Any] = {}
        for command in commands:
            outcome = send(self.referee, self.session_id, command, visibility="referee")
            assert unhandled(outcome) == unhandled(self.oracle.execute(command, Visibility.REFEREE))
            assert outcome["accepted"], outcome["rejections"]
        return outcome

    def view(self) -> dict[str, Any]:
        """Return the player's view of the session, after checking that it's osrlib's."""
        assert self.oracle is not None
        view = ok(self.player.get(f"/v1/sessions/{self.session_id}/view"))
        assert unhandled(view) == unhandled(self.oracle.view())
        return view

    def close(self) -> dict[str, Any]:
        """Close the run on both sides and return the campaign's info."""
        info = ok(close(self.player, self.id, self.run, self.session_id))
        self.campaign.close(self.game)
        assert info["last_run"]["session_id"] == self.session_id
        self._compare(info)
        return info

    def refused_close(self) -> list[dict[str, Any]]:
        """Check that both sides refuse the close with the same rejections and change nothing, and return them."""
        before = stored(self.referee, self.id)
        expected = [rejection.model_dump(mode="json") for rejection in self.campaign.check_close(self.game)]
        body = problem(close(self.player, self.id, self.run, self.session_id), 409, "campaign_refused")
        assert body["rejections"] == expected and expected
        assert stored(self.referee, self.id) == before
        return expected

    def abandon(self) -> dict[str, Any]:
        info = ok(abandon(self.player, self.id, self.run))
        self.campaign.abandon()
        self._compare(info)
        return info

    def _compare(self, info: dict[str, Any]) -> None:
        """Check a campaign's info and its document against osrlib's campaign."""
        assert info == info_of(self.player, self.id)
        opened_run = self.campaign.open_run
        assert (info["open_run"] or {}).get("number") == (opened_run.number if opened_run else None)
        assert (info["run_count"], info["over"]) == (len(self.campaign.runs), self.campaign.over)
        ended = [run for run in self.campaign.runs if run.outcome is not None]
        last_run = info["last_run"]
        assert ([last_run["number"], last_run["key"], last_run["outcome"]] if last_run else None) == (
            [ended[-1].number, ended[-1].key, ended[-1].outcome] if ended else None
        )
        assert stored(self.referee, self.id).document == json.loads(json.dumps(save_campaign(self.campaign)))


def test_a_party_finishes_or_leaves_an_adventure_and_plays_another(player: TestClient, referee: TestClient) -> None:
    twin = Twin(player, referee)
    for key in ("mines", "tomb", "tower"):
        twin.add(key)
    assert twin.open("mines") == "town"
    assert [rejection["params"] for rejection in twin.refused_close()] == [{"mode": "town"}]
    assert twin.play(CURSED_SWORD, *WIN)["mode"] == "victory"
    assert twin.close()["last_run"]["outcome"] == "won"
    assert twin.open("tomb") == "town"
    twin.play(LEAVE)
    info = twin.close()
    assert (info["last_run"]["outcome"], info["open_run"], info["run_count"]) == ("left", None, 2)
    twin.open("tower")
    assert "sword_minus_1_cursed" in json.dumps(ok(referee.get(f"/v1/sessions/{twin.session_id}/referee-view")))


def test_a_party_returns_to_an_adventure_and_has_to_resume_it(player: TestClient, referee: TestClient) -> None:
    twin = Twin(player, referee)
    twin.add("mines")
    twin.add("tomb")
    twin.open("mines")
    twin.play({"command_type": "enter_dungeon", "dungeon_id": "barrow"}, {"command_type": "travel_to_town"}, LEAVE)
    twin.close()
    assert twin.open("tomb") == "town"
    twin.play(TWO_DAYS, LEAVE)
    twin.close()

    assert twin.open("mines") == "returning"
    assert rejection_codes(send(player, twin.session_id, LEAVE)) == ["session.command.wrong_mode"]
    (rejection,) = twin.refused_close()
    assert (rejection["code"], rejection["params"]) == ("session.hand_off.still_playing", {"mode": "returning"})
    outcome = twin.play(RESUME)
    assert outcome["mode"] == "town"
    assert [event["rounds_away"] for event in outcome["events"] if event["event_type"] == "adventure_resumed"] == [
        2 * 8640
    ]
    twin.play(LEAVE)
    assert twin.close()["run_count"] == 3


def test_a_return_can_win_the_adventure_at_once(player: TestClient, referee: TestClient) -> None:
    a_day_passes = TriggerClause(pattern=TimeElapsedPattern(turns=144))
    vigil = QuestSpec(
        id="vigil",
        name="The Vigil",
        objectives=(ObjectiveSpec(id="wait", name="Wait a day", when=a_day_passes),),
        concludes_adventure=True,
    )
    twin = Twin(player, referee)
    twin.add("mines", BARROW.model_copy(update={"name": "The Long Vigil", "quests": (vigil,)}))
    twin.add("tomb")
    twin.open("mines")
    twin.play(LEAVE)
    assert twin.close()["last_run"]["outcome"] == "left"
    twin.open("tomb")
    twin.play(TWO_DAYS, LEAVE)
    twin.close()
    assert twin.open("mines") == "returning"
    assert twin.play(RESUME)["mode"] == "victory"
    assert twin.close()["last_run"]["outcome"] == "won"


def test_a_character_waits_in_town_and_comes_back_in_a_later_run(player: TestClient, referee: TestClient) -> None:
    twin = Twin(player, referee)
    twin.add("mines")
    twin.add("tomb")
    twin.open("mines")
    twin.play(BREE_STAYS)
    assert [waiting["id"] for waiting in twin.view()["away"]] == [BREE]
    twin.play(LEAVE)
    twin.close()
    twin.open("tomb")
    assert [member["id"] for member in twin.view()["party"]] == [ASH]
    twin.play({"command_type": "rejoin", "character_id": BREE})
    assert [member["id"] for member in twin.view()["party"]] == [ASH, BREE]
    twin.play(LEAVE)
    twin.close()


def test_a_fallen_party_carries_on_and_goes_back_for_the_fallen(player: TestClient, referee: TestClient) -> None:
    twin = Twin(player, referee)
    twin.add("mines")
    twin.open("mines")
    assert twin.play(BREE_STAYS, KILL_ASH)["mode"] == "game_over"
    (rejection,) = twin.refused_close()
    assert (rejection["code"], rejection["params"]) == ("campaign.party.can_carry_on", {"characters": [BREE]})
    outcome = twin.play({"command_type": "carry_on", "character_ids": rejection["params"]["characters"]})
    assert outcome["mode"] == "game_over"
    assert twin.view()["party_fallen"] is False
    info = twin.close()
    assert (info["last_run"]["outcome"], info["over"]) == ("fallen", False)
    assert twin.open("mines") == "returning"
    twin.play(RESUME)
    assert [member["id"] for member in twin.view()["party"]] == [BREE]


def test_a_campaign_is_over_when_nobody_can_go_on(player: TestClient, referee: TestClient) -> None:
    twin = Twin(player, referee)
    twin.add("mines")
    twin.open("mines")
    twin.play(KILL_ASH, KILL_ASH | {"character_id": BREE})
    info = twin.close()
    assert (info["last_run"]["outcome"], info["over"], info["open_run"]) == ("fallen", True, None)
    refused(open_run(player, twin.id, "mines"), "campaign.over")


def test_a_party_leaves_on_the_road_and_opens_the_next_adventure_on_the_same_hex(
    player: TestClient, referee: TestClient
) -> None:
    twin = Twin(player, referee, setting=MARSH.setting)
    twin.add("marsh", MARSH)
    twin.add("fen", MARSH)
    assert twin.open("marsh") == "town"
    assert twin.play(SET_OUT, NORTH, LEAVE)["mode"] == "left"
    before = twin.view()["travel"]
    twin.close()
    assert twin.open("fen") == "traveling"
    after = twin.view()["travel"]
    assert after["at"] == before["at"] != "0404"
    twin.play(LEAVE)
    twin.close()
    assert twin.open("marsh") == "returning"
    assert twin.play(RESUME)["mode"] == "traveling"
    assert twin.view()["travel"]["at"] == before["at"]


def _two_towns() -> Adventure:
    """Return the marsh's adventure on a map of clear land with the towns Alder and Birch, one hex apart."""
    setting = Setting(
        id="downs",
        name="The Downs",
        region=RegionSpec(rows=("PPPPPPP",) * 7, legend={"P": Terrain.CLEAR}),
        towns=(
            SettingTown(id="alder", at="0404", town=TownSpec(name="Alder")),
            SettingTown(id="birch", at="0403", town=TownSpec(name="Birch")),
        ),
    )
    return MARSH.model_copy(update={"setting": setting})


def test_each_town_with_a_character_who_can_go_on_has_its_own_rejection(
    player: TestClient, referee: TestClient
) -> None:
    downs = _two_towns()
    party = [character_at(name, "fighter", 5) for name in ("Hild", "Bran", "Cole")]
    twin = Twin(player, referee, party=party, setting=downs.setting)
    twin.add("downs", downs)
    twin.open("downs", seed=1)
    cole = "character-0003"
    twin.play(BREE_STAYS, SET_OUT, NORTH, {"command_type": "enter_town"})
    twin.play({"command_type": "leave_behind", "character_id": cole}, KILL_ASH)
    rejections = twin.refused_close()
    assert [(rejection["code"], rejection["params"]) for rejection in rejections] == [
        ("campaign.party.can_carry_on", {"town": "alder", "characters": [BREE]}),
        ("campaign.party.can_carry_on", {"town": "birch", "characters": [cole]}),
    ]
    both = send(player, twin.session_id, {"command_type": "carry_on", "character_ids": [BREE, cole]})
    assert rejection_codes(both) == ["party.carry_on.apart"]
    twin.play({"command_type": "carry_on", "character_ids": [cole]})
    assert twin.close()["last_run"]["outcome"] == "fallen"


def test_an_abandoned_run_leaves_the_party_and_the_adventure_as_they_were(
    player: TestClient, referee: TestClient
) -> None:
    twin = Twin(player, referee)
    twin.add("mines")
    twin.open("mines")
    twin.play(CURSED_SWORD, LEAVE)
    info = twin.abandon()
    expected = {"number": 1, "key": "mines", "outcome": "abandoned", "session_id": None}
    assert (info["open_run"], info["last_run"]) == (None, expected)
    # The adventure has no closed run, so the party doesn't return to it.
    assert twin.open("mines") == "town"
    twin.play(LEAVE)
    twin.close()
    # An abandoned run after a closed one changes nothing about the closed one.
    for _ in range(2):
        assert twin.open("mines") == "returning"
        twin.abandon()


# Finding your place again


def test_a_client_that_lost_the_response_to_an_open_reads_the_campaign(
    player: TestClient, campaign: CampaignInfo
) -> None:
    body = ok(open_run(player, campaign.id), 201)
    expected = {"number": 1, "key": "barrow", "outcome": None, "session_id": body["session"]["id"]}
    assert info_of(player, campaign.id)["open_run"] == expected == body["campaign"]["open_run"]


def test_a_repeated_close_returns_the_campaign_as_it_is_now(player: TestClient, campaign: CampaignInfo) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    closed = ok(close(player, campaign.id, 1, session_id))
    assert ok(close(player, campaign.id, 1, session_id)) == closed
    opened(player, campaign.id)
    ok(player.delete(f"/v1/sessions/{session_id}"), 204)
    again = ok(close(player, campaign.id, 1, session_id))
    assert again == info_of(player, campaign.id) and again["open_run"]["number"] == 2


def test_a_run_whose_session_is_gone_is_closed_from_a_save(player: TestClient, campaign: CampaignInfo) -> None:
    first = opened(player, campaign.id, "barrow", LEAVE)
    save(player, first)
    ok(close(player, campaign.id, 1, first))
    second = opened(player, campaign.id, "barrow", RESUME)
    saved = save(player, second)
    ok(player.delete(f"/v1/sessions/{second}"), 204)
    assert problem(close(player, campaign.id, 2, second), 404, "not_found")["resource"] == "session"
    assert info_of(player, campaign.id)["open_run"]["number"] == 2

    found = ok(player.get("/v1/saves", params={"campaign_id": campaign.id, "campaign_run": 2}))["items"]
    assert [item["id"] for item in found] == [saved["id"]]
    session_id = restored(player, saved["id"])
    listed = ok(player.get("/v1/sessions", params={"campaign_id": campaign.id, "campaign_run": 2}))["items"]
    assert [item["id"] for item in listed] == [session_id]
    # `open_run` still has the session that opened the run.
    assert info_of(player, campaign.id)["open_run"]["session_id"] == second
    assert send(player, session_id, LEAVE)["accepted"]
    assert ok(close(player, campaign.id, 2, session_id))["last_run"]["session_id"] == session_id


def test_a_save_of_an_earlier_run_plays_on_and_closes_no_later_run(player: TestClient, campaign: CampaignInfo) -> None:
    first = opened(player, campaign.id)
    saved = save(player, first)
    assert send(player, first, LEAVE)["accepted"]
    ok(close(player, campaign.id, 1, first))
    old = restored(player, saved["id"])
    assert send(player, old, LEAVE)["accepted"]
    conflict(close(player, campaign.id, 1, old), "run_not_open")
    opened(player, campaign.id)
    before = stored(player, campaign.id)
    conflict(close(player, campaign.id, 2, old), "other_session")
    conflict(close(player, campaign.id, 1, old), "run_not_open")
    assert stored(player, campaign.id) == before


def test_a_run_with_no_session_and_no_save_is_abandoned(player: TestClient, campaign: CampaignInfo) -> None:
    ok(player.delete(f"/v1/sessions/{opened(player, campaign.id)}"), 204)
    info = ok(abandon(player, campaign.id, 1))
    assert (info["open_run"], info["last_run"]["outcome"]) == (None, "abandoned")
    assert ok(open_run(player, campaign.id), 201)["run"] == 2


def moved(referee: TestClient, campaign_id: str, change: Callable[[dict[str, Any]], None] | None = None) -> Any:
    """Move a campaign with an open run and a save of it to where nothing knows them, and return what the import made.

    `change` edits the save's document on the way.
    """
    session_id = info_of(referee, campaign_id)["open_run"]["session_id"]
    document = ok(referee.get(f"/v1/saves/{save(referee, session_id)['id']}/document"))
    exported = json.loads(json.dumps(stored(referee, campaign_id).document))
    campaigns_of(referee).delete(principal_of(referee), campaign_id)
    ok(referee.delete(f"/v1/sessions/{session_id}"), 204)
    if change is not None:
        change(document)
    imported = campaigns_of(referee).import_document(principal_of(referee), exported)
    return imported, ok(referee.post("/v1/saves/import", json=document), 201)["id"]


def test_a_run_moved_from_another_server_goes_on_once_its_session_is_attached(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    opened(player, campaign.id)
    imported, save_id = moved(referee, campaign.id)
    assert imported.id != campaign.id
    assert imported.open_run is not None and imported.open_run.session_id is None
    session_id = restored(referee, save_id)
    conflict(close(player, imported.id, 1, session_id), "other_session")

    before = stored(referee, imported.id)
    attached = ok(attach(referee, imported.id, 1, session_id))
    assert attached == ok(player.get(f"/v1/sessions/{session_id}"))
    assert (attached["campaign"], attached["revision"]) == ({"id": imported.id, "run": 1}, 0)
    assert ok(attach(referee, imported.id, 1, session_id)) == attached
    # The campaign doesn't change, and still says that no session on this server opened the run.
    assert stored(referee, imported.id) == before
    listed = ok(player.get("/v1/sessions", params={"campaign_id": imported.id, "campaign_run": 1}))["items"]
    assert [item["id"] for item in listed] == [session_id]

    # A new save has the link, and the imported one never gets it.
    linked = save(player, session_id)
    assert linked["campaign"] == {"id": imported.id, "run": 1}
    found = ok(player.get("/v1/saves", params={"campaign_id": imported.id, "campaign_run": 1}))["items"]
    assert [item["id"] for item in found] == [linked["id"]]
    from_linked = ok(player.get(f"/v1/sessions/{restored(player, linked['id'])}"))
    assert from_linked["campaign"] == {"id": imported.id, "run": 1}
    assert ok(player.get(f"/v1/saves/{save_id}"))["campaign"] is None
    again = restored(referee, save_id)
    assert ok(player.get(f"/v1/sessions/{again}"))["campaign"] is None
    ok(attach(referee, imported.id, 1, again))

    assert send(player, session_id, LEAVE)["accepted"]
    closed = ok(close(player, imported.id, 1, session_id))
    assert (closed["open_run"], closed["last_run"]["session_id"]) == (None, session_id)
    assert ok(attach(referee, imported.id, 1, session_id))["campaign"] == {"id": imported.id, "run": 1}


# What each operation returns and who may call it


def test_an_open_returns_the_run_the_session_and_the_campaign(player: TestClient, campaign: CampaignInfo) -> None:
    body = ok(open_run(player, campaign.id, name="The first night", expected_revision=1), 201)
    assert set(body) == {"run", "session", "campaign"}
    assert "digest" not in json.dumps(body)
    assert body["session"] == ok(player.get(f"/v1/sessions/{body['session']['id']}"))
    assert body["campaign"] == info_of(player, campaign.id)
    session = body["session"]
    assert (session["name"], session["mode"], session["revision"]) == ("The first night", "town", 0)
    assert (session["campaign"], session["adventure_id"]) == ({"id": campaign.id, "run": body["run"]}, BARROW_ID)
    assert body["campaign"]["revision"] == 2


def test_a_player_opens_what_is_published_or_was_opened_before(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    add(referee, campaign.id, key="crypt", published=False)
    before = stored(referee, campaign.id)
    hidden, unknown = (problem(open_run(player, campaign.id, key), 404, "not_found") for key in ("crypt", "vault"))
    assert (hidden["resource"], hidden["id"]) == ("adventure", "crypt")
    for body, key in ((hidden, "crypt"), (unknown, "vault")):
        del body["request_id"]
        assert json.dumps(body).count(key) == 2
    assert json.loads(json.dumps(hidden).replace("crypt", "vault")) == unknown
    assert stored(referee, campaign.id) == before

    ok(open_run(referee, campaign.id, "crypt"), 201)
    ok(abandon(player, campaign.id, 1))
    assert ok(open_run(player, campaign.id, "crypt"), 201)["run"] == 2


def test_only_a_referee_chooses_the_seed(player: TestClient, referee: TestClient, campaign: CampaignInfo) -> None:
    before = stored(referee, campaign.id)
    problem(open_run(player, campaign.id, seed=7), 403, "referee_required")
    assert stored(referee, campaign.id) == before
    body = ok(open_run(referee, campaign.id, seed=7), 201)
    assert "seed" not in body
    document = ok(referee.get(f"/v1/saves/{save(referee, body['session']['id'])['id']}/document"))
    assert document["payload"]["run"]["opening"]["seed"] == 7


def test_only_a_referee_attaches_a_session(player: TestClient, referee: TestClient, campaign: CampaignInfo) -> None:
    opened(player, campaign.id)
    imported, save_id = moved(referee, campaign.id)
    session_id = restored(player, save_id)
    problem(attach(player, imported.id, 1, session_id), 403, "referee_required")
    assert ok(player.get(f"/v1/sessions/{session_id}"))["campaign"] is None


@pytest.mark.parametrize("role", ["player", "referee"])
def test_either_role_opens_closes_and_abandons(role: str, campaign: CampaignInfo, request: Any) -> None:
    client: TestClient = request.getfixturevalue(role)
    session_id = opened(client, campaign.id, "barrow", LEAVE)
    assert ok(close(client, campaign.id, 1, session_id))["last_run"]["outcome"] == "left"
    ok(open_run(client, campaign.id), 201)
    assert ok(abandon(client, campaign.id, 2))["last_run"]["outcome"] == "abandoned"


def test_another_clients_campaign_and_session_do_not_exist(
    player: TestClient, other: TestClient, campaign: CampaignInfo
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    before = stored(player, campaign.id)
    for response in (
        open_run(other, campaign.id),
        close(other, campaign.id, 1, session_id),
        abandon(other, campaign.id, 1),
        attach(other, campaign.id, 1, session_id),
    ):
        body = problem(response, 404, "not_found")
        assert (body["resource"], body["id"]) == ("campaign", campaign.id)

    theirs = a_campaign(other)
    add(other, theirs.id)
    opened(other, theirs.id)
    for response in (close(other, theirs.id, 1, session_id), attach(other, theirs.id, 1, session_id)):
        body = problem(response, 404, "not_found")
        assert (body["resource"], body["id"]) == ("session", session_id)
    assert stored(player, campaign.id) == before


def test_a_malformed_request_changes_nothing(player: TestClient, referee: TestClient, campaign: CampaignInfo) -> None:
    before = stored(player, campaign.id)
    for body in (
        {},
        {"key": "The Barrow"},
        {"key": "barrow", "name": "The\nRoad"},
        {"key": "barrow", "name": ""},
        {"key": "barrow", "expected_revision": -1},
        {"key": "barrow", "adventure_id": BARROW_ID},
    ):
        problem(player.post(runs_of(campaign.id), json=body), 422, "validation_error")
    # Revision 1 is the campaign's, so a value read as 1 would open the run.
    for field, value in itertools.product(("expected_revision", "seed"), (True, "1", 1.5)):
        refused_type = problem(
            referee.post(runs_of(campaign.id), json={"key": "barrow", field: value}), 422, "validation_error"
        )
        assert [error["loc"] for error in refused_type["errors"]] == [["body", field]], value
    assert stored(player, campaign.id) == before
    problem(close(player, campaign.id, 0, "ses_x"), 422, "validation_error")
    problem(player.post(f"{runs_of(campaign.id)}/1/close", json={}), 422, "validation_error")
    # A client that sends a session means to close the run, so the server doesn't throw the game away.
    opened(player, campaign.id)
    problem(abandon(player, campaign.id, 1, json={"session_id": "ses_x"}), 422, "validation_error")
    problem(abandon(player, campaign.id, 1, content=b"x"), 415, "unsupported_media_type")
    info = info_of(player, campaign.id)
    assert (info["revision"], info["open_run"]["number"]) == (before.revision + 1, 1)


# The refusals


def test_a_refused_open_names_each_reason_and_changes_nothing(player: TestClient, referee: TestClient) -> None:
    mapped = a_campaign(referee, setting=MARSH.setting)
    add(referee, mapped.id, key="barrow")
    add(referee, mapped.id, key="marsh", adventure=MARSH)
    before = stored(referee, mapped.id)
    (rejection,) = refused(open_run(player, mapped.id), "campaign.adventure.unplaced")
    assert rejection["params"] == {"key": "barrow"}
    assert stored(referee, mapped.id) == before
    opened(player, mapped.id, "marsh")
    open_now = stored(referee, mapped.id)
    (rejection,) = refused(open_run(player, mapped.id, "marsh"), "campaign.run.open")
    assert rejection["params"] == {"run": 1}
    assert stored(referee, mapped.id) == open_now
    assert ok(player.get("/v1/sessions"))["total"] == 1


def test_a_stale_open_is_refused(player: TestClient, referee: TestClient, campaign: CampaignInfo) -> None:
    add(referee, campaign.id, key="tomb")
    before = stored(referee, campaign.id)
    assert problem(open_run(player, campaign.id, expected_revision=1), 409, "revision_conflict")["revision"] == 2
    assert stored(referee, campaign.id) == before
    ok(open_run(player, campaign.id, expected_revision=2), 201)


def test_a_session_of_another_game_closes_and_joins_no_run(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    standalone = start(referee)["id"]
    assert send(player, standalone, LEAVE)["accepted"]
    before = stored(referee, campaign.id)
    conflict(close(player, campaign.id, 1, standalone), "other_session")
    conflict(close(player, campaign.id, 2, session_id), "run_not_open")
    refused(attach(referee, campaign.id, 1, standalone), "campaign.run.mismatch")
    conflict(attach(referee, campaign.id, 2, standalone), "run_not_open")
    for request in (close, attach):
        body = problem(request(referee, campaign.id, 1, "ses_gone"), 404, "not_found")
        assert (body["resource"], body["id"]) == ("session", "ses_gone")

    elsewhere = a_campaign(referee)
    add(referee, elsewhere.id)
    opened(player, elsewhere.id)
    conflict(close(player, elsewhere.id, 1, session_id), "other_session")
    assert problem(attach(referee, elsewhere.id, 1, session_id), 409, "session_in_campaign")["campaign_id"] == (
        campaign.id
    )
    assert ok(player.get(f"/v1/sessions/{session_id}"))["campaign"] == {"id": campaign.id, "run": 1}
    assert stored(referee, campaign.id) == before


def test_a_session_of_an_earlier_run_joins_no_later_one(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    first = opened(player, campaign.id, "barrow", LEAVE)
    ok(close(player, campaign.id, 1, first))
    opened(player, campaign.id)
    assert problem(attach(referee, campaign.id, 2, first), 409, "session_in_campaign")["campaign_id"] == campaign.id


def test_a_game_that_was_edited_in_its_save_closes_no_run(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    opened(player, campaign.id, "barrow", LEAVE)

    def later(document: dict[str, Any]) -> None:
        document["payload"]["party_state"]["start_hour"] = 9

    imported, save_id = moved(referee, campaign.id, later)
    session_id = restored(referee, save_id)
    ok(attach(referee, imported.id, 1, session_id))
    before = stored(referee, imported.id)
    conflict(close(player, imported.id, 1, session_id), "state_invalid")
    assert stored(referee, imported.id) == before
    assert ok(abandon(player, imported.id, 1))["open_run"] is None


def test_an_open_that_osrlib_cannot_read_back_stores_nothing(player: TestClient, campaign: CampaignInfo) -> None:
    before = stored(player, campaign.id)
    with mock.patch("bxapi.campaign_manager.load_game", side_effect=ContentValidationError("the crypt")):
        response = open_run(player, campaign.id)
    conflict(response, "state_invalid")
    assert "crypt" not in response.text
    assert stored(player, campaign.id) == before
    assert ok(player.get("/v1/sessions"))["total"] == 0


def test_a_player_never_reads_an_id_of_the_adventure_in_a_rejection(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    rejection = Rejection(code="session.hand_off.reserved_id", params={"id": "@tomb/secret_door"})
    with mock.patch.object(Campaign, "check_close", return_value=(rejection,)):
        shown = refused(close(player, campaign.id, 1, session_id), rejection.code)
        full = refused(close(referee, campaign.id, 1, session_id), rejection.code)
    assert (shown[0]["params"], full[0]["params"]) == ({}, rejection.params)


def test_a_stored_campaign_or_session_that_osrlib_cannot_load_is_reported(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    row = stored(referee, campaign.id)
    failure = ContentValidationError("the crypt")
    referee_app = referee.app
    assert isinstance(referee_app, FastAPI)
    referee_app.state.sessions.forget("game", session_id)
    with mock.patch("bxapi.session_manager.load_game", side_effect=failure):
        assert "crypt" not in close(referee, campaign.id, 1, session_id).text
        problem(close(referee, campaign.id, 1, session_id), 500, "session_unreadable")
    broken: Any = {
        "name": row.name,
        "info": row.info,
        "links": row.links,
        "document": row.document | {"payload": {"secret": "the crypt"}},
    }
    database(referee).update_campaign("game", campaign.id, expected_revision=row.revision, needs_room=False, **broken)
    for response in (
        open_run(player, campaign.id),
        close(player, campaign.id, 1, session_id),
        abandon(player, campaign.id, 1),
        attach(referee, campaign.id, 1, session_id),
    ):
        problem(response, 500, "campaign_unreadable")
        assert "crypt" not in response.text

    # A document from a server with a newer osrlib is the server's to report, and not the client's to change.
    broken["document"] = row.document | {"schema_version": SCHEMA_VERSION + 1}
    database(referee).update_campaign(
        "game", campaign.id, expected_revision=row.revision + 1, needs_room=False, **broken
    )
    problem(open_run(player, campaign.id), 500, "campaign_unreadable")


# Repeats, races, and stopping halfway


def test_a_repeated_abandon_changes_nothing_and_a_late_one_finds_no_open_run(
    player: TestClient, campaign: CampaignInfo
) -> None:
    first = opened(player, campaign.id)
    abandoned = ok(abandon(player, campaign.id, 1))
    assert ok(abandon(player, campaign.id, 1)) == abandoned
    # The session plays on, and can't close the run.
    assert send(player, first, LEAVE)["accepted"]
    conflict(close(player, campaign.id, 1, first), "run_not_open")
    second = opened(player, campaign.id, "barrow", LEAVE)
    again = ok(abandon(player, campaign.id, 1))
    assert again == info_of(player, campaign.id) and again["open_run"]["number"] == 2
    ok(close(player, campaign.id, 2, second))
    before = stored(player, campaign.id)
    for run in (2, 3):
        conflict(abandon(player, campaign.id, run), "run_not_open")
    assert stored(player, campaign.id) == before


def outcomes(*requests: Callable[[], Any]) -> list[Any]:
    """Send requests at once, each in a thread of its own, and return the responses in the order of the requests."""
    ready = threading.Barrier(len(requests))

    def send_together(request: Callable[[], Any]) -> Any:
        ready.wait(10)
        return request()

    with ThreadPoolExecutor(len(requests)) as pool:
        return list(pool.map(send_together, requests))


def test_one_of_two_opens_at_once_starts_a_run(player: TestClient, referee: TestClient, campaign: CampaignInfo) -> None:
    # The same server process first, and then two that share the database file.
    for run, clients in enumerate(((player, player), (player, referee)), start=1):
        responses = outcomes(*(lambda client=client: open_run(client, campaign.id) for client in clients))
        assert sorted(response.status_code for response in responses) == [201, 409]
        won, lost = sorted(responses, key=lambda response: response.status_code)
        assert lost.json()["code"] in (
            {"campaign_refused"} if clients[0] is clients[1] else {"campaign_refused", "campaign_busy"}
        )
        assert won.json()["run"] == run
        assert ok(player.get("/v1/sessions", params={"campaign_id": campaign.id}))["total"] == run
        ok(abandon(player, campaign.id, run))


def just_before(client: TestClient, method: str, action: Callable[[], object]) -> Any:
    """Have something else happen after a request prepared its change and just before the server writes it."""
    db = database(client)
    real = getattr(db, method)

    def late(*args: Any, **fields: Any) -> Any:
        action()
        return real(*args, **fields)

    return mock.patch.object(db, method, side_effect=late)


def test_the_slower_of_two_server_processes_changes_nothing(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    def rename() -> None:
        campaigns_of(referee).update(principal_of(referee), campaign.id, name="Another name")

    with just_before(player, "open_run", rename):
        problem(open_run(player, campaign.id), 409, "campaign_busy")
    assert ok(player.get("/v1/sessions"))["total"] == 0
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    with just_before(player, "close_run", rename):
        problem(close(player, campaign.id, 1, session_id), 409, "campaign_busy")
    with just_before(player, "update_campaign", rename):
        problem(abandon(player, campaign.id, 1), 409, "campaign_busy")
    assert ok(close(player, campaign.id, 1, session_id))["name"] == "Another name"


def _managers(client: TestClient) -> Iterator[Any]:
    assert isinstance(client.app, FastAPI)
    yield client.app.state.campaigns
    yield client.app.state.sessions


def test_a_request_waits_only_so_long_for_the_campaign(
    player: TestClient, campaign: CampaignInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    for manager in _managers(player):
        monkeypatch.setattr(manager, "_lock_timeout", 0.05)
    reached, released = threading.Event(), threading.Event()

    def wait() -> None:
        reached.set()
        assert released.wait(10)

    with ThreadPoolExecutor(1) as pool, just_before(player, "close_run", wait):
        first = pool.submit(close, player, campaign.id, 1, session_id)
        try:
            assert reached.wait(10)
            for response in (
                open_run(player, campaign.id),
                close(player, campaign.id, 1, session_id),
                abandon(player, campaign.id, 1),
            ):
                problem(response, 409, "campaign_busy")
        finally:
            released.set()
        assert ok(first.result(10))["open_run"] is None


def test_a_close_waits_for_a_command_and_takes_only_the_game_that_is_stored(
    player: TestClient, referee: TestClient, campaign: CampaignInfo, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    before = stored(player, campaign.id)
    _, sessions = _managers(player)
    # A command that's running in this process has the session's lock.
    with monkeypatch.context() as patch, sessions.hold("game", session_id), ThreadPoolExecutor(1) as pool:
        patch.setattr(sessions, "_lock_timeout", 0.05)
        response = pool.submit(close, player, campaign.id, 1, session_id).result(10)
        assert problem(response, 409, "session_busy")["revision"] == 1
    # One in another process changes the session's revision.
    note = {"command_type": "add_journal_entry", "text": "We heard a bell."}
    with just_before(player, "close_run", lambda: send(referee, session_id, note)):
        assert problem(close(player, campaign.id, 1, session_id), 409, "session_busy")["revision"] == 2
    assert stored(player, campaign.id) == before
    ok(close(player, campaign.id, 1, session_id))


def test_a_session_deleted_during_its_close_leaves_the_run_open(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    before = stored(player, campaign.id)
    with just_before(player, "close_run", lambda: ok(referee.delete(f"/v1/sessions/{session_id}"), 204)):
        assert problem(close(player, campaign.id, 1, session_id), 404, "not_found")["resource"] == "session"
    assert stored(player, campaign.id) == before


def test_one_of_two_sessions_of_a_run_closes_it(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    for run, clients in enumerate(((player, player), (player, referee)), start=1):
        session_id = ok(open_run(player, campaign.id), 201)["session"]["id"]
        if run > 1:
            assert send(player, session_id, RESUME)["accepted"]
        assert send(player, session_id, LEAVE)["accepted"]
        sessions = [session_id, restored(player, save(player, session_id)["id"])]
        responses = outcomes(
            *(
                lambda client=client, run=run, named=named: close(client, campaign.id, run, named)
                for client, named in zip(clients, sessions, strict=True)
            )
        )
        won, lost = sorted(responses, key=lambda response: response.status_code)
        conflict(lost, "run_not_open")
        winner = sessions[responses.index(won)]
        assert ok(won)["last_run"]["session_id"] == winner
        assert info_of(player, campaign.id)["last_run"]["session_id"] == winner


def test_a_session_of_a_deleted_campaign_closes_no_run_of_its_import(
    player: TestClient, referee: TestClient, campaign: CampaignInfo
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    exported = json.loads(json.dumps(stored(referee, campaign.id).document))
    manager, caller = campaigns_of(referee), principal_of(referee)
    manager.delete(caller, campaign.id)
    imported = manager.import_document(caller, exported)
    assert (imported.id != campaign.id, imported.document_id) == (True, campaign.id)
    assert problem(close(player, campaign.id, 1, session_id), 404, "not_found")["resource"] == "campaign"
    conflict(close(player, imported.id, 1, session_id), "other_session")
    # A referee can link it, because the game is the one that the run opened and the client has no other campaign of it.
    assert ok(attach(referee, imported.id, 1, session_id))["campaign"] == {"id": imported.id, "run": 1}
    assert ok(close(player, imported.id, 1, session_id))["open_run"] is None


def test_an_open_succeeds_when_the_session_cannot_be_cached(player: TestClient, campaign: CampaignInfo) -> None:
    with mock.patch("bxapi.session_manager.Interpreter", side_effect=RuntimeError("no listener")):
        session_id = ok(open_run(player, campaign.id), 201)["session"]["id"]
    assert send(player, session_id, LEAVE)["accepted"]
    ok(close(player, campaign.id, 1, session_id))


# Idempotency keys


def test_a_refused_open_runs_again_with_its_key_after_the_cause_is_fixed(
    player: TestClient, campaign: CampaignInfo
) -> None:
    first = opened(player, campaign.id, "barrow", LEAVE)

    def send_open() -> Any:
        return player.post(runs_of(campaign.id), json={"key": "barrow"}, headers=idempotency_key("second-visit"))

    refused(send_open(), "campaign.run.open")
    refused(send_open(), "campaign.run.open")
    ok(close(player, campaign.id, 1, first))
    response = send_open()
    assert ok(response, 201)["run"] == 2 and REPLAYED_HEADER not in response.headers
    again = send_open()
    assert ok(again, 201) == response.json() and again.headers[REPLAYED_HEADER] == "true"
    assert info_of(player, campaign.id)["run_count"] == 2


def test_a_refused_close_runs_again_with_its_key(player: TestClient, campaign: CampaignInfo) -> None:
    session_id = opened(player, campaign.id)
    key = idempotency_key("the-close")
    refused(close(player, campaign.id, 1, session_id, headers=key), "session.hand_off.still_playing")
    assert send(player, session_id, LEAVE)["accepted"]
    assert ok(close(player, campaign.id, 1, session_id, headers=key))["open_run"] is None


def test_a_key_repeats_the_first_response_and_no_key_reads_the_campaign_again(
    player: TestClient, campaign: CampaignInfo
) -> None:
    session_id = opened(player, campaign.id, "barrow", LEAVE)
    key = idempotency_key("the-close")
    closed = ok(close(player, campaign.id, 1, session_id, headers=key))
    opened(player, campaign.id)
    assert ok(close(player, campaign.id, 1, session_id, headers=key)) == closed
    assert ok(close(player, campaign.id, 1, session_id)) == info_of(player, campaign.id) != closed

    key = idempotency_key("the-abandon")
    abandoned = ok(abandon(player, campaign.id, 2, headers=key))
    opened(player, campaign.id)
    assert ok(abandon(player, campaign.id, 2, headers=key)) == abandoned
    assert ok(abandon(player, campaign.id, 2)) == info_of(player, campaign.id) != abandoned


# The storage limit


@pytest.fixture
def full(keyed_settings: Settings, make_client: Callable[..., TestClient]) -> Callable[[str], TestClient]:
    """Build clients of a server on the same database, where every client is past its storage limit."""
    return lambda key: make_client(keyed_settings.model_copy(update={"max_client_bytes": 1}), key)


def test_a_client_at_its_limit_finishes_runs_and_opens_none(
    player: TestClient, campaign: CampaignInfo, full: Callable[[str], TestClient]
) -> None:
    at_limit = full(PLAYER_KEY)
    before = stored(player, campaign.id)
    problem(open_run(at_limit, campaign.id), 507, "storage_full")
    assert stored(player, campaign.id) == before
    assert ok(player.get("/v1/sessions"))["total"] == 0

    session_id = opened(player, campaign.id, "barrow", LEAVE)
    before = stored(player, campaign.id)
    problem(close(at_limit, campaign.id, 1, session_id, headers=idempotency_key("close")), 507, "storage_full")
    assert stored(player, campaign.id) == before
    closed = ok(close(at_limit, campaign.id, 1, session_id))
    assert (closed["open_run"], closed["revision"]) == (None, before.revision + 1)

    opened(player, campaign.id)
    before = stored(player, campaign.id)
    problem(abandon(at_limit, campaign.id, 2, headers=idempotency_key("abandon")), 507, "storage_full")
    assert stored(player, campaign.id) == before
    abandoned = ok(abandon(at_limit, campaign.id, 2))
    assert (abandoned["open_run"], abandoned["revision"]) == (None, before.revision + 1)


def test_an_open_counts_the_new_session_toward_the_limit(
    player: TestClient, campaign: CampaignInfo, keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    used = ok(player.get("/v1/meta"))["storage"]["used_bytes"]
    almost_full = make_client(keyed_settings.model_copy(update={"max_client_bytes": used + 1}), PLAYER_KEY)
    before = stored(player, campaign.id)
    body = problem(open_run(almost_full, campaign.id), 507, "storage_full")
    assert body["used_bytes"] == used < body["max_bytes"]
    assert stored(player, campaign.id) == before
    assert ok(player.get("/v1/sessions"))["total"] == 0


def test_a_client_at_its_limit_attaches_a_session(
    player: TestClient, referee: TestClient, campaign: CampaignInfo, full: Callable[[str], TestClient]
) -> None:
    opened(player, campaign.id)
    imported, save_id = moved(referee, campaign.id)
    session_id = restored(referee, save_id)
    assert ok(attach(full(REFEREE_KEY), imported.id, 1, session_id))["campaign"] == {"id": imported.id, "run": 1}
