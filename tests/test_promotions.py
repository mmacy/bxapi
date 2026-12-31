"""Start a campaign with a standalone game or its party and follow the session across saves and retries."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from osrlib.core.character import party_to_document
from osrlib.core.clock import TimeUnit
from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, SettingTown, SitePlacement, TownSpec
from osrlib.crawl.campaign import Campaign
from osrlib.crawl.commands import (
    AdvanceTime,
    CarryOn,
    DamageMember,
    EnterTown,
    LeaveAdventure,
    LeaveBehind,
    SetOut,
    Travel,
)
from osrlib.crawl.dungeon import DescriptionVariant
from osrlib.crawl.gates import HasItemCondition
from osrlib.crawl.party import Party
from osrlib.crawl.region import HexDirection
from osrlib.crawl.session import GameSession
from osrlib.data import load_spells
from osrlib.errors import StartRefused
from osrlib.persistence import load_campaign, load_game, load_party_state, save_game, save_setting

from bxapi.adventures import adventure_document
from bxapi.errors import player_rejections
from bxapi.idempotency import IN_PROGRESS_SECONDS, RETENTION_SECONDS, request_fingerprint
from bxapi.licensing import LICENSE_LINK
from bxapi.openapi_examples import shared_problems
from bxapi.pagination import PageParams
from tests.conftest import problem_without_id
from tests.support.adventures import BARROW, BARROW_ID, HALL, MARSH, pearl_quest, two_towns
from tests.support.campaigns import (
    GRANT_CURSED_SWORD,
    a_campaign,
    add,
    campaigns_of,
    import_session,
    open_run,
    play,
    play_both_ways,
    played_party,
    principal_of,
    refused_game,
)
from tests.support.characters import character_at, roll_characters
from tests.support.sessions import SEED, Oracle, database, ok, problem, save, send, start, state, store_characters

__all__ = []

PARTY = {"name": "The Salt Road", "keep": "party"}
ADVENTURE = PARTY | {"keep": "adventure"}
IMPORT = "/v1/campaigns/import"
PAGE = PageParams(limit=50, offset=0)
WAIT = LeaveBehind(character_id="character-0002")
LEAVE = LeaveAdventure()
IN_TOWN = (GRANT_CURSED_SWORD, AdvanceTime(n=3, unit=TimeUnit.ROUND), WAIT)


def _ended(referee: TestClient) -> str:
    session_id = start(referee)["id"]
    play(referee, session_id, LEAVE)
    return session_id


def _export(referee: TestClient, campaign_id: str) -> dict[str, Any]:
    response = referee.get(f"/v1/campaigns/{campaign_id}/document")
    assert response.headers["link"] == LICENSE_LINK
    return ok(response)


def test_promotion_keeps_the_party_and_session_rules(player: TestClient, referee: TestClient) -> None:
    session = start(referee, ruleset={"combat_mode": "tactical"})
    session_id = session["id"]
    play(referee, session_id, *IN_TOWN, LEAVE)
    before = state(player, session_id)
    events = ok(player.get(f"/v1/sessions/{session_id}/events"))
    info = ok(player.post(f"/v1/sessions/{session_id}/campaign", json=PARTY), 201)
    assert info["id"] == info["document_id"] and info["id"].startswith("cmp_")
    assert info["ruleset"] == session["ruleset"]
    assert info["run_count"] == 0 and info["setting"] is None
    manager, caller = campaigns_of(player), principal_of(player)
    assert manager.list_adventures(caller, info["id"], PAGE).total == 0
    party = manager.view(caller, info["id"], Visibility.PLAYER).party
    assert party == played_party(*IN_TOWN).view()
    view = before["view"]
    assert party.clock_rounds == view["clock_rounds"] == 3
    assert [member.id for member in party.members] == [member["id"] for member in view["party"]]
    [waiting] = view["away"]
    assert waiting["town_name"] == BARROW.town.name
    # Keeping only the party leaves the original adventure's town behind.
    assert party.model_dump(mode="json")["away"] == [waiting | {"town_name": ""}]
    assert party.members[0].inventory["items"][0]["display"] == view["party"][0]["inventory"]["items"][0]["display"]
    assert before["info"]["campaign"] is None and before["info"]["promoted_to"] is None
    before["info"]["promoted_to"] = info["id"]
    assert state(player, session_id) == before
    assert ok(player.get(f"/v1/sessions/{session_id}/events")) == events


def test_the_first_run_starts_with_the_promoted_party(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    play(referee, session_id, *IN_TOWN, LEAVE)
    before = ok(player.get(f"/v1/sessions/{session_id}/view"))
    campaign = ok(player.post(f"/v1/sessions/{session_id}/campaign", json=PARTY), 201)
    add(referee, campaign["id"], key="fresh")
    opened = open_run(player, campaign["id"], "fresh")
    after = ok(player.get(f"/v1/sessions/{opened.session.id}/view"))
    for field in ("party", "clock_rounds"):
        assert after[field] == before[field]
    [waiting] = before["away"]
    assert after["away"] == [waiting | {"town_name": ""}]


def test_promotion_refuses_a_stored_map_with_a_newer_schema_version(referee: TestClient) -> None:
    assert MARSH.setting is not None
    db, client = database(referee), principal_of(referee).client
    newer = {"schema_version": 999}
    setting = db.insert_setting(client, name=MARSH.setting.name, info={}, document=save_setting(MARSH.setting) | newer)
    adventure = db.insert_adventure(client, name=MARSH.name, info={}, document=adventure_document(MARSH) | newer)
    path = f"/v1/sessions/{_ended(referee)}/campaign"
    example = next(entry.problem for entry in shared_problems() if entry.name == "promote_newer_map")
    for choice in ({"setting_id": setting.id}, {"map_adventure_id": adventure.id}):
        error = problem(referee.post(path, json=PARTY | choice), 409, "version_unsupported")
        assert error["detail"] == example.detail
    ok(referee.post(path, json=PARTY), 201)


def test_only_a_referee_can_choose_rules_and_map(player: TestClient, referee: TestClient) -> None:
    adventure = ok(referee.post("/v1/adventures", json=adventure_document(MARSH)), 201)
    session_id = _ended(referee)
    path = f"/v1/sessions/{session_id}/campaign"
    before = state(player, session_id)
    for field in (
        {"ruleset": {}},
        {"setting_id": "set_unknown"},
        {"map_adventure_id": "adv_unknown"},
        {"map_adventure_id": adventure["id"]},
    ):
        response = player.post(path, json=PARTY | field)
        problem(response, 403, "referee_required")
        if "ruleset" not in field:
            assert problem_without_id(response) == problem_without_id(
                player.post(path, json=PARTY | {"map_adventure_id": BARROW_ID})
            )
        assert state(player, session_id) == before
        assert campaigns_of(player).list_campaigns(principal_of(player), PAGE).total == 0
    problem(referee.post(path, json=PARTY | {"map_adventure_id": BARROW_ID}), 422, "content_invalid")
    problem(referee.post(path, json=PARTY | {"setting_id": "set_unknown"}), 404, "not_found")
    options = {"ruleset": {"combat_mode": "tactical"}, "map_adventure_id": adventure["id"]}
    info = ok(referee.post(path, json=PARTY | options), 201)
    assert info["ruleset"]["combat_mode"] == "tactical"
    assert MARSH.setting and info["setting"]["name"] == MARSH.setting.name


def test_a_player_cannot_promote_with_a_map_that_reveals_an_unidentified_item(
    player: TestClient, referee: TestClient
) -> None:
    session_id = start(referee, ruleset={"referee": "absent"})["id"]
    play(referee, session_id, GRANT_CURSED_SWORD, LEAVE)
    before = state(player, session_id)
    [sword] = before["view"]["party"][0]["inventory"]["items"]
    assert sword["identified"] is False
    assert "cursed" not in json.dumps(before["view"])

    told = DescriptionVariant(text="The smith backs away.", condition=HasItemCondition(item_id="sword_minus_1_cursed"))
    town = TownSpec(name="Startingdale", description="The smith nods.", description_when=(told,))
    alder = SettingTown(id="alder", at="0404", town=town)
    assert MARSH.setting is not None
    setting = MARSH.setting.model_copy(update={"towns": (alder,)})
    adventure = MARSH.model_copy(update={"setting": setting})
    uploaded = ok(player.post("/v1/adventures", json=adventure_document(adventure)), 201)

    path = f"/v1/sessions/{session_id}/campaign"
    body = PARTY | {"map_adventure_id": uploaded["id"]}
    problem(player.post(path, json=body), 403, "referee_required")
    assert state(player, session_id) == before
    assert ok(player.get("/v1/campaigns"))["total"] == 0
    info = ok(referee.post(path, json=body), 201)
    assert info["setting"]["name"] == setting.name


def test_a_session_still_in_play_has_no_hand_off(player: TestClient, referee: TestClient) -> None:
    path = f"/v1/sessions/{start(referee)['id']}"
    refused = problem(player.post(f"{path}/campaign", json=PARTY), 409, "hand_off_refused")
    assert "End the session first." in refused["detail"]
    assert "win the adventure or leave in town" in refused["detail"]
    export = problem(referee.get(f"{path}/party-state"), 409, "hand_off_refused")
    assert export["detail"] == refused["detail"]
    expected = [r.model_dump(mode="json") for r in Oracle(roll_characters()).game.check_hand_off()]
    assert refused["rejections"] == export["rejections"] == expected


def test_a_party_that_left_on_the_road_can_export_but_cannot_start_again(
    player: TestClient, referee: TestClient
) -> None:
    adventure = ok(referee.post("/v1/adventures", json=adventure_document(MARSH)), 201)
    session_id = start(referee, adventure_id=adventure["id"])["id"]
    play(referee, session_id, SetOut(), Travel(direction=HexDirection.NORTH), LEAVE)
    path = f"/v1/sessions/{session_id}"
    error = problem(player.post(f"{path}/campaign", json=PARTY), 409, "hand_off_refused")
    assert [r["code"] for r in error["rejections"]] == ["session.start.expedition_open"]
    assert "earlier save" in error["detail"] and "enter a town" in error["detail"]
    assert load_party_state(ok(referee.get(f"{path}/party-state"))).expedition is not None
    assert 'keep: "adventure"' in error["detail"]
    ok(referee.post(f"{path}/campaign", json=ADVENTURE), 201)


def test_carry_on_after_the_party_falls_then_promote(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    play(referee, session_id, WAIT, DamageMember(character_id="character-0001", amount=500))
    path = f"/v1/sessions/{session_id}"
    error = problem(player.post(f"{path}/campaign", json=PARTY), 409, "hand_off_refused")
    assert [r["code"] for r in error["rejections"]] == ["session.start.party_fallen"]
    assert "carry_on" in error["detail"]
    assert load_party_state(ok(referee.get(f"{path}/party-state"))).fallen
    play(player, session_id, CarryOn(character_ids=("character-0002",)))
    ok(player.post(f"{path}/campaign", json=PARTY), 201)


def test_a_promotion_belongs_to_one_session_until_deletion(player: TestClient, referee: TestClient) -> None:
    session_id = _ended(referee)
    path = f"/v1/sessions/{session_id}/campaign"
    first = ok(player.post(path, json=PARTY), 201)
    error = problem(referee.post(path, json=PARTY), 409, "session_in_campaign")
    assert error["campaign_id"] == first["id"]
    saved = save(player, session_id)
    restored = ok(player.post(f"/v1/saves/{saved['id']}/restore"), 201)
    assert saved["campaign"] is restored["campaign"] is restored["promoted_to"] is None
    second = ok(player.post(f"/v1/sessions/{restored['id']}/campaign", json=PARTY), 201)
    campaigns_of(player).delete(principal_of(player), first["id"])
    third = ok(player.post(path, json=PARTY), 201)
    assert len({first["id"], second["id"], third["id"]}) == 3


def test_a_run_already_has_a_campaign(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player)
    add(referee, campaign.id)
    session = open_run(player, campaign.id).session
    play(player, session.id, LEAVE)
    response = player.post(f"/v1/sessions/{session.id}/campaign", json=PARTY)
    assert problem(response, 409, "session_in_campaign")["campaign_id"] == campaign.id


def test_a_restored_save_of_a_closed_run_still_belongs_to_its_campaign(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player)
    add(referee, campaign.id)
    opened = open_run(player, campaign.id)
    play(player, opened.session.id, LEAVE)
    saved = save(player, opened.session.id)
    manager, caller = campaigns_of(player), principal_of(player)
    manager.close_run(caller, campaign.id, opened.run, session_id=opened.session.id)
    restored = ok(player.post(f"/v1/saves/{saved['id']}/restore"), 201)
    path = f"/v1/sessions/{restored['id']}/campaign"
    assert problem(player.post(path, json=PARTY), 409, "session_in_campaign")["campaign_id"] == campaign.id
    manager.delete(caller, campaign.id)
    ok(player.post(path, json=PARTY), 201)


def test_concurrent_promotions_create_one_campaign(player: TestClient, referee: TestClient) -> None:
    path = f"/v1/sessions/{_ended(referee)}/campaign"
    ready = Barrier(2)

    def promote(client: TestClient):
        ready.wait(timeout=5)
        return client.post(path, json=PARTY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        created, refused = sorted(pool.map(promote, (player, referee)), key=lambda response: response.status_code)
    campaign_id = ok(created, 201)["id"]
    error = problem(refused, 409, "session_in_campaign")
    assert (error["campaign_id"], error["relation"]) == (campaign_id, "promoted")
    listed = campaigns_of(player).list_campaigns(principal_of(player), PAGE)
    assert listed.total == 1 and listed.items[0].id == campaign_id


ASH, BREE = "character-0001", "character-0002"
LEFT = {"command_type": "leave_adventure"}
RESUME = {"command_type": "resume_adventure"}
WIN = [
    {"command_type": "activate_quest", "quest_id": "the-idol"},
    {"command_type": "complete_quest", "quest_id": "the-idol"},
]
ROAD = [{"command_type": "set_out"}, {"command_type": "travel", "direction": "north"}]


def _open(client: TestClient, campaign: str, key: str = "a1", **options: Any) -> dict[str, Any]:
    return ok(client.post(f"/v1/campaigns/{campaign}/runs", json={"key": key, **options}), 201)["session"]


def _add(referee: TestClient, campaign: str, adventure_id: str, key: str) -> dict[str, Any]:
    return ok(
        referee.post(
            f"/v1/campaigns/{campaign}/adventures", json={"key": key, "adventure_id": adventure_id, "published": True}
        ),
        201,
    )


def _upload(client: TestClient, adventure: Adventure) -> str:
    return ok(client.post("/v1/adventures", json=adventure_document(adventure)), 201)["id"]


def _return(player: TestClient, campaign: str) -> str:
    session = _open(player, campaign)
    assert session["mode"] == "returning"
    assert send(player, session["id"], RESUME)["accepted"]
    return session["id"]


def _taken(referee: TestClient, campaign: str, key: str) -> str:
    response = referee.post(f"/v1/campaigns/{campaign}/adventures", json={"key": key, "adventure_id": BARROW_ID})
    error = problem(response, 409, "campaign_conflict")
    assert error["reason"] == "key_taken"
    return error["detail"]


def test_a_won_game_is_run_1_either_way(player: TestClient, referee: TestClient) -> None:
    for campaign in play_both_ways(
        player, referee, BARROW, {"command_type": "advance_time", "unit": "round", "n": 3}, *WIN
    ):
        view = ok(player.get(f"/v1/campaigns/{campaign}/view"))
        [adventure] = view["adventures"]
        assert adventure["status"] == "won"
        [run] = view["runs"]
        assert (run["number"], run["key"], run["outcome"], run["closed_round"]) == (1, "a1", "won", 3)


def test_a_party_goes_back_to_the_first_adventure_either_way(player: TestClient, referee: TestClient) -> None:
    commands = [
        {"command_type": "enter_dungeon", "dungeon_id": "barrow"},
        {"command_type": "travel_to_town"},
        {"command_type": "add_journal_entry", "text": "A bell rings."},
        {"command_type": "set_flag", "key": "bell", "value": 7},
        LEFT,
    ]
    for campaign in play_both_ways(player, referee, BARROW, *commands):
        original = ok(player.get(f"/v1/campaigns/{campaign}"))["last_run"]["session_id"]
        returned = _return(player, campaign)
        for session in (original, returned):
            path = f"/v1/sessions/{session}"
            view = ok(player.get(f"{path}/view"))
            assert [0, 0] in view["explored"][0]["cells"]
            assert ("the-idol", "active") in [(q["id"], q["status"]) for q in view["quests"]]
            assert "A bell rings." in [entry["text"] for entry in view["journal"]]
            assert "flags" not in view and "flag_rounds" not in view
            problem(player.get(f"{path}/referee-view"), 403, "referee_required")
            full = ok(referee.get(f"{path}/referee-view"))
            assert full["flags"]["bell"] == 7
            assert full["flag_rounds"]["bell"] == view["clock_rounds"]


def test_the_first_adventures_key_is_taken_either_way(player: TestClient, referee: TestClient) -> None:
    for campaign in play_both_ways(player, referee, BARROW, LEFT):
        _taken(referee, campaign, "a1")


def test_a_needed_valuable_sells_after_the_win_either_way(player: TestClient, referee: TestClient) -> None:
    commands = [
        {"command_type": "enter_dungeon", "dungeon_id": "hall"},
        {"command_type": "take_treasure", "feature_id": "shell", "recipient_id": ASH},
        {"command_type": "travel_to_town"},
        LEFT,
    ]
    for campaign in play_both_ways(player, referee, pearl_quest(), *commands):
        _add(referee, campaign, BARROW_ID, "second")
        second = _open(player, campaign, "second")["id"]
        view = ok(player.get(f"/v1/sessions/{second}/view"))
        [pearl] = view["party"][0]["inventory"]["valuables"]
        sale = {"command_type": "sell_treasure", "item_ids": [pearl["instance_id"]]}
        assert [r["code"] for r in send(player, second, sale)["rejections"]] == ["town.sell.still_needed"]
        play(player, second, LEAVE)
        base = f"/v1/campaigns/{campaign}/runs"
        ok(player.post(f"{base}/2/close", json={"session_id": second}))
        first = _return(player, campaign)
        assert send(referee, first, {"command_type": "complete_quest", "quest_id": "vigil"})["mode"] == "victory"
        ok(player.post(f"{base}/3/close", json={"session_id": first}))
        second = _open(player, campaign, "second")["id"]
        assert send(player, second, RESUME)["accepted"]
        assert send(player, second, sale)["accepted"]


def test_the_chart_and_the_place_are_kept_either_way(player: TestClient, referee: TestClient) -> None:
    assert MARSH.placement
    placement = MARSH.placement.model_copy(
        update={
            "dungeons": {
                "hall": SitePlacement(at="0404", charted=False),
                "vault": SitePlacement(at="0201", charted=False),
            }
        }
    )
    adventure = MARSH.model_copy(update={"placement": placement, "dungeons": MARSH.dungeons[:2]})
    for campaign in play_both_ways(
        player, referee, adventure, {"command_type": "set_out"}, {"command_type": "enter_town"}, LEFT
    ):
        view = ok(player.get(f"/v1/campaigns/{campaign}/view"))
        assert (view["at"], view["town_id"]) == ("0404", "alder")
        [site] = view["chart"]["sites"]
        assert (site["adventure"], site["dungeon_id"]) == ("a1", "hall")
        assert "Sunken Vault" not in json.dumps(view)


def test_the_next_adventure_starts_where_the_party_stopped_either_way(player: TestClient, referee: TestClient) -> None:
    downs = two_towns()
    commands = [*ROAD, {"command_type": "enter_town"}, {"command_type": "leave_behind", "character_id": BREE}, LEFT]
    for campaign in play_both_ways(player, referee, downs, *commands, seed=1):
        _add(referee, campaign, _upload(referee, downs.model_copy(update={"name": "The Next Hill"})), "hill")
        session = _open(player, campaign, "hill")
        assert session["clock"]["rounds"] == _export(referee, campaign)["payload"]["runs"][0]["closed_round"] > 0
        path = f"/v1/sessions/{session['id']}"
        assert ok(player.get(f"{path}/view"))["town_name"] == "Birch"
        rejoin = {"command_type": "rejoin", "character_id": BREE}
        assert ok(player.post(f"{path}/commands/preview", json=rejoin))["rejections"] == []


def test_a_trip_goes_on_after_a_departure_on_the_road_either_way(player: TestClient, referee: TestClient) -> None:
    for campaign in play_both_ways(player, referee, MARSH, *ROAD, LEFT):
        at = ok(player.get(f"/v1/campaigns/{campaign}/view"))["at"]
        view = ok(player.get(f"/v1/sessions/{_return(player, campaign)}/view"))
        assert view["mode"] == "traveling" and view["expedition_open"]
        assert view["travel"]["at"] == at != "0404"


def test_a_lost_party_stays_lost_either_way(player: TestClient, referee: TestClient) -> None:
    for campaign in play_both_ways(player, referee, MARSH, *ROAD, LEFT, seed=13):
        journey = _export(referee, campaign)["payload"]["party_state"]["journey"]
        assert journey["at"] != journey["reckoned"]
        for client, route in ((player, "view"), (referee, "referee-view")):
            assert ok(client.get(f"/v1/campaigns/{campaign}/{route}"))["at"] == journey["reckoned"]


def _promote(client: TestClient, session: str, **changes: Any) -> dict[str, Any]:
    return ok(client.post(f"/v1/sessions/{session}/campaign", json=ADVENTURE | changes), 201)


def _restore(client: TestClient, saved: dict[str, Any]) -> dict[str, Any]:
    return ok(client.post(f"/v1/saves/{saved['id']}/restore"), 201)


def _document(referee: TestClient, saved: dict[str, Any]) -> dict[str, Any]:
    return ok(referee.get(f"/v1/saves/{saved['id']}/document"))


@pytest.mark.parametrize("rename", [False, True])
def test_the_game_supplies_the_key_unless_you_replace_it(player: TestClient, referee: TestClient, rename: bool) -> None:
    source = _upload(referee, HALL.model_copy(update={"name": "Flat return"}))
    session = start(referee, adventure_id=source)["id"]
    play(player, session, LEAVE)
    assert referee.delete(f"/v1/adventures/{source}").status_code == 204
    info = _promote(referee, session, **({"key": "a1"} if rename else {}))
    key = info["last_run"]["key"]
    assert key == ("a1" if rename else "flat-return")
    [entry] = ok(player.get(f"/v1/campaigns/{info['id']}/adventures"))["items"]
    assert entry["adventure_id"] == source
    _taken(referee, info["id"], key)
    if rename:
        _add(referee, info["id"], BARROW_ID, "flat-return")
    assert _open(player, info["id"], key)["mode"] == "returning"


def test_an_import_keeps_the_games_explicit_key_without_a_source_id(referee: TestClient) -> None:
    game = GameSession.new(Party(members=roll_characters()), HALL, seed=SEED, key="custom")
    assert game.execute(LEAVE).accepted
    session = import_session(referee, save_game(game))
    info = _promote(referee, session["id"])
    assert info["last_run"]["key"] == "custom"
    [entry] = ok(referee.get(f"/v1/campaigns/{info['id']}/adventures"))["items"]
    assert entry["adventure_id"] is None


def test_party_only_reserves_a_key_only_while_something_refers_to_it(player: TestClient, referee: TestClient) -> None:
    source = _upload(referee, HALL)
    session = start(referee, adventure_id=source)["id"]
    play(player, session, LEAVE)
    fresh = _promote(player, session, keep="party")["id"]
    _add(referee, fresh, source, "a-long-walk")
    assert _open(player, fresh, "a-long-walk")["mode"] == "town"
    barrow = _promote(player, _ended(referee), keep="party")["id"]
    [(reserved, items)] = load_campaign(_export(referee, barrow)).party_state.needed.items()
    assert any("jade-idol" in item for item in items)
    _taken(referee, barrow, reserved)


def test_a_spell_in_a_book_reserves_the_adventures_key(player: TestClient, referee: TestClient) -> None:
    spell = load_spells().get("magic_missile").model_copy(update={"id": "glimmer", "name": "Glimmer"})
    mage = character_at("Hex", "magic_user", 1)
    mage.spell_book = (spell.id,)
    source = _upload(referee, HALL.model_copy(update={"spells": (spell,)}))
    session = start(referee, adventure_id=source, party_document=party_to_document([mage]))["id"]
    play(player, session, LEAVE)
    campaign = _promote(player, session, keep="party")["id"]
    party = load_campaign(_export(referee, campaign)).party_state
    assert not party.needed and not party.away
    [member] = party.party.members
    assert member.spell_book == ("@a-long-walk/glimmer",)
    assert "spell" in _taken(referee, campaign, "a-long-walk")


def test_invalid_choices_fail_before_role_checks_and_store_nothing(player: TestClient, referee: TestClient) -> None:
    session = _ended(referee)
    path = f"/v1/sessions/{session}/campaign"
    before = state(player, session)
    for client in (player, referee):
        for fields in (
            {},
            {"keep": None},
            {"keep": "map"},
            {"keep": "adventure", "key": "Bad"},
            {"keep": "adventure", "setting_id": "set_none"},
            {"keep": "adventure", "map_adventure_id": BARROW_ID},
            {"keep": "party", "key": "a1"},
            {"keep": "party", "setting_id": "set_none", "map_adventure_id": BARROW_ID},
        ):
            error = problem(client.post(path, json={"name": "North", **fields}), 422, "validation_error")
            if not fields:
                assert error["errors"][0]["loc"] == ["body", "keep"]
    assert state(player, session) == before
    assert ok(player.get("/v1/campaigns"))["total"] == 0
    _promote(referee, session, setting_id=None, map_adventure_id=None, ruleset=None)
    _promote(player, _ended(referee), keep="party", key=None)


def test_a_player_cannot_keep_an_uploaded_adventure_that_tests_for_a_curse(
    player: TestClient, referee: TestClient
) -> None:
    told = DescriptionVariant(text="The smith backs away.", condition=HasItemCondition(item_id="sword_minus_1_cursed"))
    town = TownSpec(name="Alder", description="The smith nods.", description_when=(told,))
    source = _upload(player, HALL.model_copy(update={"town": town}))
    body = {"character_ids": store_characters(referee), "ruleset": {"referee": "absent"}, "adventure_id": source}
    session = ok(player.post("/v1/sessions", json=body), 201)["id"]
    play(player, session, LEAVE)
    for request in (
        ADVENTURE,
        PARTY | {"ruleset": {}},
        PARTY | {"setting_id": "set_missing"},
        PARTY | {"map_adventure_id": source},
    ):
        response = player.post(f"/v1/sessions/{session}/campaign", json=request)
        error = problem(response, 403, "referee_required")
        assert problem_without_id(response) == problem_without_id(
            player.post("/v1/sessions/ses_missing/campaign", json=request)
        )
        if request == ADVENTURE:
            assert 'keep: "party"' in error["detail"]
    assert ok(player.get("/v1/campaigns"))["total"] == 0


def test_party_on_the_same_map_gets_a_fresh_chart(referee: TestClient) -> None:
    source = _upload(referee, MARSH)
    session = start(referee, adventure_id=source)["id"]
    play(referee, session, LEAVE)
    info = _promote(referee, session, keep="party", map_adventure_id=source)
    assert info["setting"] and info["run_count"] == 0 and info["last_run"] is None
    assert ok(referee.get(f"/v1/campaigns/{info['id']}/view"))["chart"]["sites"] == []


def _refusal(referee: TestClient, client: TestClient, session: str, code: str, **options: Any) -> dict[str, Any]:
    """Compare the refusal to osrlib on a save of the very same game, and check all three resources."""
    saved = save(referee, session)
    document = _document(referee, saved)
    game = load_game(document)
    db = database(referee)
    owner = principal_of(referee).client
    before = db.get_session_with_document(owner, session)
    campaigns = ok(referee.get("/v1/campaigns"))
    rules = Ruleset.model_validate(options["ruleset"]) if "ruleset" in options else None
    if options.get("keep") == "party":
        expected = game.check_hand_off()
        if not expected:
            with pytest.raises(StartRefused) as raised:
                Campaign.start(PARTY["name"], game.hand_off().party_state, id="test", ruleset=rules or game.ruleset)
            expected = raised.value.rejections
    else:
        expected = Campaign.check_from_game(game, key=options.get("key"), ruleset=rules)
    assert expected[0].code == code
    shown = expected if principal_of(client).is_referee else player_rejections(expected)
    error = problem(client.post(f"/v1/sessions/{session}/campaign", json=ADVENTURE | options), 409, "hand_off_refused")
    assert error["rejections"] == [r.model_dump(mode="json") for r in shown]
    assert db.get_session_with_document(owner, session) == before
    assert _document(referee, saved) == document and ok(referee.get(f"/v1/saves/{saved['id']}")) == saved
    assert ok(referee.get("/v1/campaigns")) == campaigns
    return error


@pytest.mark.parametrize("reason", ["in_campaign", "earlier_runs", "inconsistent"])
def test_a_game_that_cannot_be_run_1(referee: TestClient, reason: str) -> None:
    document = refused_game(reason)
    session = import_session(referee, document)["id"]
    error = _refusal(referee, referee, session, f"campaign.game.{reason}")
    assert "edit" not in error["detail"]
    if reason == "inconsistent":
        with pytest.raises(StartRefused) as raised:
            Campaign.from_game(PARTY["name"], load_game(document), id="test")
        assert str(raised.value) in error["detail"]


def test_a_key_in_the_partys_history_cannot_replace_the_games_key(referee: TestClient) -> None:
    party = played_party()
    [reserved] = party.needed
    game = GameSession.new(party, HALL, seed=SEED)
    assert game.execute(LEAVE).accepted
    session = import_session(referee, save_game(game))["id"]
    _refusal(referee, referee, session, "session.hand_off.key_in_use", key=reserved)


def test_still_playing_and_reserved_ids_match_the_hand_off_for_each_role(
    referee: TestClient, player: TestClient
) -> None:
    active = start(referee)["id"]
    game = Oracle(roll_characters()).game
    assert game.execute(LEAVE).accepted
    document = save_game(game)
    payload = document["payload"]
    payload["adventure"] = json.loads(json.dumps(payload["adventure"]).replace('"shrine"', '"@mines/shrine"'))
    reserved = import_session(referee, document)["id"]
    for session, reason in ((active, "still_playing"), (reserved, "reserved_id")):
        for client, keep in ((referee, "adventure"), (referee, "party"), (player, "party")):
            _refusal(referee, client, session, f"session.hand_off.{reason}", keep=keep)


def test_fixed_rules_apply_even_when_omitted_and_other_changes_reach_run_2(referee: TestClient) -> None:
    changed = {"xp_award_timing": "immediate", "deprivation_penalties": True}
    for original, replacement in (({}, changed), (changed, {})):
        session = start(referee, ruleset=original)["id"]
        play(referee, session, LEAVE)
        error = _refusal(referee, referee, session, "campaign.ruleset.field_fixed", ruleset=replacement)
        assert error["rejections"][0]["params"]["fields"] == sorted(changed)
        info = _promote(referee, session, ruleset=original | {"combat_mode": "tactical"})
        run = _open(referee, info["id"], info["last_run"]["key"])
        assert run["ruleset"] == info["ruleset"] and run["ruleset"]["combat_mode"] == "tactical"


KILL = DamageMember(character_id=ASH, amount=1000)


def test_each_town_offers_its_own_group_to_carry_on(referee: TestClient, player: TestClient) -> None:
    characters = [character_at(name, "fighter", 5) for name in ("Hild", "Bran", "Cole")]
    session = start(
        referee, adventure_id=_upload(referee, two_towns()), party_document=party_to_document(characters), seed=1
    )["id"]
    play(player, session, WAIT)
    for command in [*ROAD, {"command_type": "enter_town"}]:
        assert send(player, session, command)["accepted"]
    play(referee, session, LeaveBehind(character_id="character-0003"), KILL)
    error = _refusal(referee, referee, session, "campaign.party.can_carry_on")
    assert [r["params"] for r in error["rejections"]] == [
        {"town": "alder", "characters": [BREE]},
        {"town": "birch", "characters": ["character-0003"]},
    ]
    play(player, session, CarryOn(character_ids=("character-0003",)))
    assert _promote(referee, session)["last_run"]["outcome"] == "fallen"


def test_nobody_can_carry_on(player: TestClient, referee: TestClient) -> None:
    session = start(referee)["id"]
    play(referee, session, KILL, DamageMember(character_id=BREE, amount=1000))
    for client, keep in ((referee, "adventure"), (player, "party")):
        _refusal(referee, client, session, "session.start.party_fallen", keep=keep)


@pytest.mark.parametrize("outcome", ["fallen", "won", "left"])
def test_carry_on_preserves_the_outcome(player: TestClient, referee: TestClient, outcome: str) -> None:
    session = start(referee)["id"]
    play(player, session, WAIT)
    for command in {"won": WIN, "left": [LEFT], "fallen": []}[outcome]:
        assert send(referee, session, command)["accepted"]
    play(referee, session, KILL)
    path = f"/v1/sessions/{session}"
    if outcome == "fallen":
        assert ok(player.get(path))["mode"] == "game_over"
    _refusal(referee, player, session, "session.start.party_fallen", keep="party")
    error = _refusal(referee, referee, session, "campaign.party.can_carry_on")
    play(player, session, CarryOn(character_ids=tuple(error["rejections"][0]["params"]["characters"])))
    copy = _restore(player, save(player, session))
    assert _promote(player, copy["id"], keep="party")["run_count"] == 0
    info = _promote(referee, session)
    assert info["last_run"]["outcome"] == outcome
    if outcome == "fallen":
        before = _export(referee, info["id"])
        assert send(referee, session, {"command_type": "place_party", "location": {"kind": "town"}})["accepted"]
        assert _export(referee, info["id"]) == before


def _belongs(client: TestClient, session: str, campaign: str, relation: str, keep: str = "adventure") -> str:
    response = client.post(f"/v1/sessions/{session}/campaign", json=ADVENTURE | {"keep": keep})
    error = problem(response, 409, "session_in_campaign")
    assert (error["campaign_id"], error["relation"]) == (campaign, relation)
    return error["detail"]


def _delete(client: TestClient, campaign: str) -> None:
    assert client.delete(f"/v1/campaigns/{campaign}").status_code == 204


def _run(campaign: str) -> str:
    return f"/v1/campaigns/{campaign}/runs/1"


def _attach(referee: TestClient, campaign: str, session: str):
    return referee.put(f"{_run(campaign)}/session", json={"session_id": session})


def _close(player: TestClient, campaign: str, session: str):
    return player.post(f"{_run(campaign)}/close", json={"session_id": session})


def test_run_1_links_only_saves_that_read_the_promotion(player: TestClient, referee: TestClient) -> None:
    session = start(referee)["id"]
    play(referee, session, *IN_TOWN, LEAVE)
    earlier = save(player, session)
    revision = ok(player.get(f"/v1/sessions/{session}"))["revision"]
    info = _promote(referee, session)
    campaign = info["id"]
    stored = database(referee).get_campaign(principal_of(referee).client, campaign)
    assert stored is not None
    assert stored.links["runs"]["1"] == {"opened_by": None, "closed_by": session, "closed_revision": revision}
    link = {"id": campaign, "run": 1}
    for keep in ("adventure", "party"):
        _belongs(referee, session, campaign, "promoted", keep)
    later = save(player, session)
    assert earlier["campaign"] is None and later["campaign"] == link
    before = _restore(player, earlier)
    after = _restore(player, later)
    assert before["campaign"] is None and after["campaign"] == link
    assert before["promoted_to"] is after["promoted_to"] is None
    _belongs(referee, after["id"], campaign, "ended_run")
    filters = {"campaign_id": campaign, "campaign_run": 1}
    sessions = ok(player.get("/v1/sessions", params=filters))["items"]
    assert {row["id"] for row in sessions} == {session, after["id"]}
    assert ok(player.get("/v1/saves", params=filters))["items"] == [later]
    assert ok(player.get("/v1/saves", params={"session_id": session}))["total"] == 2
    assert ok(_close(player, campaign, session)) == info
    for row in sessions:
        assert ok(_attach(referee, campaign, row["id"])) == row
    for response in (
        _close(player, campaign, after["id"]),
        _close(player, campaign, before["id"]),
        player.post(f"{_run(campaign)}/abandon"),
        _attach(referee, campaign, before["id"]),
    ):
        assert problem(response, 409, "campaign_conflict")["reason"] == "run_not_open"
    problem(_attach(referee, campaign, "ses_missing"), 404, "not_found")
    _promote(referee, before["id"])
    imported = import_session(referee, _document(referee, later))
    assert imported["campaign"] is imported["promoted_to"] is None
    _promote(referee, imported["id"])
    document = _export(referee, campaign)
    copy = ok(referee.post(IMPORT, json=document), 201)
    assert copy["last_run"] == info["last_run"] | {"session_id": None}
    [entry] = ok(player.get(f"/v1/campaigns/{copy['id']}/adventures"))["items"]
    assert entry["adventure_id"] is None
    assert player.delete(f"/v1/sessions/{session}").status_code == 204
    assert ok(player.get(f"/v1/campaigns/{campaign}")) == info
    assert _export(referee, campaign) == document


def test_save_reads_the_link_before_the_promotion_commits(player: TestClient, referee: TestClient) -> None:
    session = _ended(referee)
    db = database(player)
    insert = db.insert_save

    def promote_then_store(*args: Any, **kwargs: Any):
        _promote(referee, session)
        return insert(*args, **kwargs)

    with mock.patch.object(db, "insert_save", side_effect=promote_then_store):
        saved = save(player, session)
    assert saved["campaign"] is None
    _promote(referee, _restore(player, saved)["id"])


@pytest.mark.parametrize("keep", ["adventure", "party"])
def test_second_promotion_preserves_the_link_on_an_earlier_save(
    player: TestClient, referee: TestClient, keep: str
) -> None:
    session = _ended(referee)
    first = _promote(referee, session)["id"]
    link = {"id": first, "run": 1}
    _delete(player, first)
    path = f"/v1/sessions/{session}"
    assert ok(player.get(path))["promoted_to"] == first
    saved = save(player, session)
    second = _promote(referee, session, keep=keep)["id"]
    info = ok(player.get(path))
    assert info["promoted_to"] == second
    assert info["campaign"] == ({"id": second, "run": 1} if keep == "adventure" else link)
    copy = _restore(player, saved)
    assert copy["campaign"] == saved["campaign"] == link and copy["promoted_to"] is None
    _promote(referee, copy["id"])


def _new_campaign(referee: TestClient, adventure: Adventure = BARROW) -> str:
    body = {"name": "North", "character_ids": store_characters(referee)}
    source = _upload(referee, adventure)
    if adventure.setting:
        body["map_adventure_id"] = source
    campaign = ok(referee.post("/v1/campaigns", json=body), 201)["id"]
    _add(referee, campaign, source, "a1")
    return campaign


def test_a_linked_run_takes_precedence_over_newer_copies(player: TestClient, referee: TestClient) -> None:
    campaign = _new_campaign(referee)
    session = _open(player, campaign)["id"]
    copy = ok(referee.post(IMPORT, json=_export(referee, campaign)), 201)["id"]
    assert "End the game" in _belongs(referee, session, campaign, "open_run")
    error = problem(_close(player, campaign, session), 409, "campaign_refused")
    assert error["rejections"][0]["code"] == "session.hand_off.still_playing"
    assert problem(_attach(referee, copy, session), 409, "session_in_campaign")["relation"] == "open_run"
    play(player, session, LEAVE)
    _belongs(referee, session, campaign, "open_run")
    ok(_close(player, campaign, session))
    _belongs(referee, session, campaign, "ended_run")
    assert problem(_attach(referee, copy, session), 409, "session_in_campaign")["relation"] == "ended_run"
    promoted = _ended(referee)
    _promote(referee, promoted)
    assert problem(_attach(referee, copy, promoted), 409, "session_in_campaign")["relation"] == "promoted"


@pytest.mark.parametrize("origin", ["standalone", "deleted", "imported"])
def test_advice_before_leaving_on_the_road(player: TestClient, referee: TestClient, origin: str) -> None:
    campaign = None
    if origin == "standalone":
        session = start(referee, adventure_id=_upload(referee, MARSH))["id"]
    else:
        campaign = _new_campaign(referee, MARSH)
        session = _open(referee, campaign, seed=SEED)["id"]
    play(player, session, SetOut(), Travel(direction=HexDirection.NORTH))
    if campaign is not None:
        _delete(player, campaign)
    if origin == "imported":
        restored = import_session(referee, _document(referee, save(player, session)))
        assert restored["campaign"] is None
        session = restored["id"]

    path = f"/v1/sessions/{session}"
    assert ok(player.get(path))["mode"] == "traveling"
    party = problem(player.post(f"{path}/campaign", json=PARTY), 409, "hand_off_refused")
    export = problem(referee.get(f"{path}/party-state"), 409, "hand_off_refused")
    assert party["rejections"] == export["rejections"]
    assert party["rejections"][0]["code"] == "session.hand_off.still_playing"
    assert party["detail"] == export["detail"]
    assert "win the adventure or leave in town" in party["detail"]
    adventure = problem(referee.post(f"{path}/campaign", json=ADVENTURE), 409, "hand_off_refused")
    if origin == "standalone":
        assert adventure["detail"] == party["detail"]
        assert 'keep: "adventure"' in party["detail"] and "road" in party["detail"]
    else:
        assert "road" not in party["detail"] and 'keep: "adventure"' not in party["detail"]
        assert adventure["rejections"][0]["code"] == "campaign.game.in_campaign"
        assert "win the adventure or leave in town" in adventure["detail"]


def test_a_save_before_leaving_on_the_road_lets_the_party_recover(player: TestClient, referee: TestClient) -> None:
    original = start(referee, adventure_id=_upload(referee, MARSH))["id"]
    document = _document(referee, save(player, original))
    del document["payload"]["run"]["opening"]["party_state"]["clock"]
    session = import_session(referee, document)["id"]
    play(player, session, SetOut(), Travel(direction=HexDirection.NORTH))
    party = _refusal(referee, player, session, "session.hand_off.still_playing", keep="party")
    adventure = _refusal(referee, referee, session, "session.hand_off.still_playing")
    export = problem(referee.get(f"/v1/sessions/{session}/party-state"), 409, "hand_off_refused")
    assert party["detail"] == adventure["detail"] == export["detail"]
    assert "Save before" in party["detail"] and "on the road" in party["detail"]
    assert "a referee can try" in party["detail"] and 'keep: "adventure"' in party["detail"]
    assert "restore that save and leave in town" in party["detail"]

    saved = save(player, session)
    play(player, session, LEAVE)
    _refusal(referee, referee, session, "campaign.game.inconsistent")
    refused = _refusal(referee, player, session, "session.start.expedition_open", keep="party")
    assert 'keep: "adventure"' not in refused["detail"]
    restored = _restore(player, saved)["id"]
    play(player, restored, Travel(direction=HexDirection.SOUTH), EnterTown(), LEAVE)
    assert _promote(player, restored, keep="party")["run_count"] == 0


def test_a_reserved_id_takes_priority_even_when_a_campaign_opened_the_game(
    player: TestClient, referee: TestClient
) -> None:
    campaign = _new_campaign(referee)
    original = _open(referee, campaign, seed=SEED)["id"]
    _delete(player, campaign)
    document = _document(referee, save(player, original))
    payload = document["payload"]
    payload["adventure"] = json.loads(json.dumps(payload["adventure"]).replace('"shrine"', '"@mines/hidden-shrine"'))
    session = import_session(referee, document)["id"]
    party = _refusal(referee, player, session, "session.hand_off.still_playing", keep="party")
    adventure = _refusal(referee, referee, session, "campaign.game.in_campaign")
    export = problem(referee.get(f"/v1/sessions/{session}/party-state"), 409, "hand_off_refused")
    assert party["rejections"][1] == {"code": "session.hand_off.reserved_id", "params": {}}
    assert "@mines/hidden-shrine" not in json.dumps(party)
    assert export["rejections"][1]["params"]["id"] == "@mines/hidden-shrine"
    assert party["detail"] == export["detail"] == adventure["detail"]
    assert "reserved id" in party["detail"] and "leave in town" not in party["detail"]

    play(player, session, LEAVE)
    ended = _refusal(referee, player, session, "session.hand_off.reserved_id", keep="party")
    assert ended["detail"] == party["detail"]
    assert "@mines/hidden-shrine" not in json.dumps(ended)


@pytest.mark.parametrize("road", [False, True])
def test_a_run_of_a_deleted_campaign_gets_a_way_out(player: TestClient, referee: TestClient, road: bool) -> None:
    campaign = _new_campaign(referee, MARSH)
    session = _open(referee, campaign, seed=SEED)["id"]
    if road:
        play(player, session, SetOut(), Travel(direction=HexDirection.NORTH))
    play(player, session, LEAVE)
    _delete(player, campaign)
    refused = _refusal(referee, referee, session, "campaign.game.in_campaign")
    assert 'keep: "party"' in refused["detail"] and "road" in refused["detail"]
    if road:
        for client in (player, referee):
            error = _refusal(referee, client, session, "session.start.expedition_open", keep="party")
            assert "earlier save" in error["detail"] and 'keep: "adventure"' not in error["detail"]
    else:
        new = _promote(player, session, keep="party")
        info = ok(player.get(f"/v1/sessions/{session}"))
        assert info["promoted_to"] == new["id"] and info["campaign"] == {"id": campaign, "run": 1}


@pytest.mark.parametrize("newest_open", [True, False])
def test_only_the_opening_matches_the_newest_copy(referee: TestClient, other: TestClient, newest_open: bool) -> None:
    campaign = _new_campaign(referee)
    before = _export(referee, campaign)
    session = _open(referee, campaign, seed=SEED)["id"]
    during = _export(referee, campaign)
    document = _document(referee, save(referee, session))
    copies = {}
    for opened in (not newest_open, newest_open):
        copies[opened] = ok(other.post(IMPORT, json=during if opened else before), 201)["id"]
    copy = import_session(other, document)["id"]
    detail = _belongs(other, copy, copies[newest_open], "opening_only")
    assert "run 1" not in detail and "document_id" in detail
    assert problem(_attach(other, copies[False], copy), 409, "campaign_conflict")["reason"] == "run_not_open"
    assert ok(_attach(other, copies[True], copy))["campaign"] == {"id": copies[True], "run": 1}
    _belongs(other, copy, copies[True], "open_run")


def test_attachment_checks_the_seed_before_linking_to_a_copy(referee: TestClient) -> None:
    campaign = _new_campaign(referee)
    other = ok(referee.post(IMPORT, json=_export(referee, campaign)), 201)["id"]
    session = _open(referee, campaign, seed=1)["id"]
    _open(referee, other, seed=2)
    copy = import_session(referee, _document(referee, save(referee, session)))["id"]
    _belongs(referee, copy, other, "opening_only")
    error = problem(_attach(referee, other, copy), 409, "campaign_refused")
    assert error["rejections"][0]["code"] == "campaign.run.mismatch"
    ok(_attach(referee, campaign, copy))
    _belongs(referee, copy, campaign, "open_run")


def test_an_earlier_party_can_start_elsewhere_without_deleting_either_copy(
    referee: TestClient, other: TestClient
) -> None:
    campaign = _new_campaign(referee, MARSH)
    session = _open(referee, campaign, seed=SEED)["id"]
    earlier = _document(referee, save(referee, session))
    play(referee, session, SetOut(), Travel(direction=HexDirection.NORTH), LEAVE)
    later = _document(referee, save(referee, session))
    copy = import_session(other, later)["id"]
    # Only another client has this document id.
    _refusal(other, other, copy, "campaign.game.in_campaign")
    document = _export(referee, campaign)
    ok(other.post(IMPORT, json=document), 201)
    newest = ok(other.post(IMPORT, json=document), 201)["id"]
    for keep in ("party", "adventure"):
        detail = _belongs(other, copy, newest, "opening_only", keep)
        assert "delet" not in detail and "earlier save" in detail

    def start_with_party(session_id: str):
        party = ok(other.get(f"/v1/sessions/{session_id}/party-state"))
        return other.post("/v1/campaigns", json={"name": "South", "party_state_document": party})

    error = problem(start_with_party(copy), 422, "party_invalid")
    assert error["rejections"][0]["code"] == "session.start.expedition_open"
    town = import_session(other, earlier)["id"]
    play(other, town, LEAVE)
    _belongs(other, town, newest, "opening_only", "party")
    ok(start_with_party(town), 201)
    assert ok(other.get("/v1/campaigns"))["total"] == 3


def test_retry_after_refusal_success_and_deletion(player: TestClient, referee: TestClient) -> None:
    session = start(referee)["id"]
    path = f"/v1/sessions/{session}/campaign"
    key = {"Idempotency-Key": "north"}
    fresh = {"Idempotency-Key": "south"}
    problem(referee.post(path, json=ADVENTURE, headers=key), 409, "hand_off_refused")
    play(player, session, LEAVE)
    info = ok(referee.post(path, json=ADVENTURE, headers=key), 201)
    problem(referee.post(path, json=PARTY, headers=key), 422, "idempotency_key_reused")
    problem(player.post(path, json=ADVENTURE, headers=key), 422, "idempotency_key_reused")
    problem(referee.post(path, json=ADVENTURE, headers=fresh), 409, "session_in_campaign")
    for count in (1, 0):
        replay = referee.post(path, json=ADVENTURE, headers=key)
        assert ok(replay, 201) == info and replay.headers["Idempotent-Replayed"] == "true"
        assert ok(player.get("/v1/campaigns"))["total"] == count
        if count:
            _delete(player, info["id"])
    assert ok(referee.post(path, json=ADVENTURE, headers=fresh), 201)["id"] != info["id"]


def test_a_name_only_retry_checks_the_old_key_before_the_model(player: TestClient, referee: TestClient) -> None:
    session = _ended(referee)
    path = f"/v1/sessions/{session}/campaign"
    response = player.post(path, json=PARTY)
    info = ok(response, 201)
    db = database(player)
    client = principal_of(player).client
    body = {"name": PARTY["name"]}
    fingerprint = request_fingerprint(
        "POST", path, b"", "player", player.build_request("POST", path, json=body).content
    )
    now = int(time.time())
    for key, claimed_at in (("old", now), ("pending", now), ("interrupted", now - IN_PROGRESS_SECONDS)):
        existing = db.claim_idempotency_key(
            client, key, fingerprint, now=claimed_at, retention_seconds=RETENTION_SECONDS
        )
        assert existing is None
    db.complete_idempotency_key(client, "old", status=201, body=response.content)
    replay = player.post(path, json=body, headers={"Idempotency-Key": "old"})
    assert ok(replay, 201) == info and replay.headers["Idempotent-Replayed"] == "true"
    pending = player.post(path, json=body, headers={"Idempotency-Key": "pending"})
    problem(pending, 409, "idempotency_key_in_progress")
    interrupted = player.post(path, json=body, headers={"Idempotency-Key": "interrupted"})
    problem(interrupted, 409, "idempotency_key_interrupted")
    problem(player.post(path, json=body, headers={"Idempotency-Key": "new"}), 422, "validation_error")


def test_two_different_promotions_store_only_the_winner(referee: TestClient) -> None:
    session = _ended(referee)
    path = f"/v1/sessions/{session}"
    ready = Barrier(2)

    def promote(body: dict[str, str]):
        ready.wait(timeout=5)
        return referee.post(f"{path}/campaign", json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        won, lost = sorted(pool.map(promote, (ADVENTURE, PARTY)), key=lambda response: response.status_code)
    info = ok(won, 201)
    error = problem(lost, 409, "session_in_campaign")
    assert error["relation"] == "promoted" and error["campaign_id"] == info["id"]
    assert ok(referee.get(f"/v1/campaigns/{info['id']}")) == info
    assert ok(referee.get("/v1/campaigns"))["total"] == 1
    row = ok(referee.get(path))
    assert row["promoted_to"] == info["id"]
    winner = json.loads(won.request.content)["keep"]
    assert info["run_count"] == (1 if winner == "adventure" else 0)
    assert row["campaign"] == ({"id": info["id"], "run": 1} if winner == "adventure" else None)
