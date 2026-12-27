"""Promote standalone sessions and transfer osrlib documents through HTTP."""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.clock import GameClock, TimeUnit
from osrlib.core.events import Visibility
from osrlib.crawl.adventure import SettingTown, TownSpec
from osrlib.crawl.campaign import Campaign
from osrlib.crawl.commands import AdvanceTime, CarryOn, DamageMember, LeaveAdventure, LeaveBehind, SetOut, Travel
from osrlib.crawl.dungeon import DescriptionVariant
from osrlib.crawl.gates import HasItemCondition
from osrlib.crawl.party import Party
from osrlib.crawl.region import HexDirection
from osrlib.persistence import load_campaign, load_party_state, save_campaign, save_game, save_setting
from osrlib.versioning import SCHEMA_VERSION

from bxapi.adventures import adventure_document
from bxapi.licensing import LICENSE_LINK
from bxapi.openapi_examples import shared_problems
from bxapi.pagination import PageParams
from bxapi.settings import Settings
from tests.conftest import PLAYER_KEY, REFEREE_KEY, problem_without_id
from tests.support.adventures import BARROW, BARROW_ID, MARSH
from tests.support.campaigns import (
    GRANT_CURSED_SWORD,
    a_campaign,
    add,
    campaigns_of,
    open_run,
    play,
    played_party,
    principal_of,
    visit,
)
from tests.support.characters import roll_characters
from tests.support.sessions import SEED, Oracle, database, ok, problem, save, start, state

__all__ = []

NAME = {"name": "The Salt Road"}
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


def _round_trip(referee: TestClient, campaign_id: str) -> str:
    document = _export(referee, campaign_id)
    imported = ok(referee.post(IMPORT, json=document), 201)
    assert imported["id"] != campaign_id
    assert _export(referee, imported["id"]) == document
    return imported["id"]


def test_promotion_keeps_the_party_and_session_rules(player: TestClient, referee: TestClient) -> None:
    session = start(referee, ruleset={"combat_mode": "tactical"})
    session_id = session["id"]
    play(referee, session_id, *IN_TOWN, LEAVE)
    before = state(player, session_id)
    info = ok(player.post(f"/v1/sessions/{session_id}/campaign", json=NAME), 201)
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
    assert party.model_dump(mode="json")["away"] == view["away"] != []
    assert party.members[0].inventory["items"][0]["display"] == view["party"][0]["inventory"]["items"][0]["display"]
    assert state(player, session_id) == before


def test_the_first_run_starts_with_the_promoted_party(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    play(referee, session_id, *IN_TOWN, LEAVE)
    before = ok(player.get(f"/v1/sessions/{session_id}/view"))
    campaign = ok(player.post(f"/v1/sessions/{session_id}/campaign", json=NAME), 201)
    add(referee, campaign["id"], key="fresh")
    opened = open_run(player, campaign["id"], "fresh")
    after = ok(player.get(f"/v1/sessions/{opened.session.id}/view"))
    for field in ("party", "clock_rounds", "away"):
        assert after[field] == before[field]


def test_promotion_refuses_a_stored_map_with_a_newer_schema_version(referee: TestClient) -> None:
    assert MARSH.setting is not None
    db, client = database(referee), principal_of(referee).client
    newer = {"schema_version": 999}
    setting = db.insert_setting(client, name=MARSH.setting.name, info={}, document=save_setting(MARSH.setting) | newer)
    adventure = db.insert_adventure(client, name=MARSH.name, info={}, document=adventure_document(MARSH) | newer)
    path = f"/v1/sessions/{_ended(referee)}/campaign"
    example = next(entry.problem for entry in shared_problems() if entry.name == "promote_newer_map")
    for choice in ({"setting_id": setting.id}, {"map_adventure_id": adventure.id}):
        error = problem(referee.post(path, json=NAME | choice), 409, "version_unsupported")
        assert error["detail"] == example.detail
    ok(referee.post(path, json=NAME), 201)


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
        response = player.post(path, json=NAME | field)
        problem(response, 403, "referee_required")
        if "ruleset" not in field:
            assert problem_without_id(response) == problem_without_id(
                player.post(path, json=NAME | {"map_adventure_id": BARROW_ID})
            )
        assert state(player, session_id) == before
        assert campaigns_of(player).list_campaigns(principal_of(player), PAGE).total == 0
    problem(referee.post(path, json=NAME | {"map_adventure_id": BARROW_ID}), 422, "content_invalid")
    problem(referee.post(path, json=NAME | {"setting_id": "set_unknown"}), 404, "not_found")
    options = {"ruleset": {"combat_mode": "tactical"}, "map_adventure_id": adventure["id"]}
    info = ok(referee.post(path, json=NAME | options), 201)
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
    body = NAME | {"map_adventure_id": uploaded["id"]}
    problem(player.post(path, json=body), 403, "referee_required")
    assert state(player, session_id) == before
    assert ok(player.get("/v1/campaigns"))["total"] == 0
    info = ok(referee.post(path, json=body), 201)
    assert info["setting"]["name"] == setting.name


def test_a_session_still_in_play_has_no_hand_off(player: TestClient, referee: TestClient) -> None:
    path = f"/v1/sessions/{start(referee)['id']}"
    refused = problem(player.post(f"{path}/campaign", json=NAME), 409, "hand_off_refused")
    assert "End it before you export its party." in refused["detail"]
    assert "To promote it, end it in town." in refused["detail"]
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
    error = problem(player.post(f"{path}/campaign", json=NAME), 409, "hand_off_refused")
    assert [r["code"] for r in error["rejections"]] == ["session.start.expedition_open"]
    assert "earlier save" in error["detail"] and "enter a town" in error["detail"]
    assert load_party_state(ok(referee.get(f"{path}/party-state"))).expedition is not None


def test_carry_on_after_the_party_falls_then_promote(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    play(referee, session_id, WAIT, DamageMember(character_id="character-0001", amount=500))
    path = f"/v1/sessions/{session_id}"
    error = problem(player.post(f"{path}/campaign", json=NAME), 409, "hand_off_refused")
    assert [r["code"] for r in error["rejections"]] == ["session.start.party_fallen"]
    assert "carry_on" in error["detail"]
    assert load_party_state(ok(referee.get(f"{path}/party-state"))).fallen
    play(player, session_id, CarryOn(character_ids=("character-0002",)))
    ok(player.post(f"{path}/campaign", json=NAME), 201)


def test_a_promotion_belongs_to_one_session_until_deletion(player: TestClient, referee: TestClient) -> None:
    session_id = _ended(referee)
    path = f"/v1/sessions/{session_id}/campaign"
    first = ok(player.post(path, json=NAME), 201)
    error = problem(referee.post(path, json=NAME), 409, "session_in_campaign")
    assert error["campaign_id"] == first["id"]
    saved = save(player, session_id)
    restored = ok(player.post(f"/v1/saves/{saved['id']}/restore"), 201)
    second = ok(player.post(f"/v1/sessions/{restored['id']}/campaign", json=NAME), 201)
    campaigns_of(player).delete(principal_of(player), first["id"])
    third = ok(player.post(path, json=NAME), 201)
    assert len({first["id"], second["id"], third["id"]}) == 3


def test_a_run_already_has_a_campaign(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player)
    add(referee, campaign.id)
    session = open_run(player, campaign.id).session
    play(player, session.id, LEAVE)
    response = player.post(f"/v1/sessions/{session.id}/campaign", json=NAME)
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
    assert problem(player.post(path, json=NAME), 409, "session_in_campaign")["campaign_id"] == campaign.id
    manager.delete(caller, campaign.id)
    ok(player.post(path, json=NAME), 201)


def test_concurrent_promotions_create_one_campaign(player: TestClient, referee: TestClient) -> None:
    path = f"/v1/sessions/{_ended(referee)}/campaign"
    ready = Barrier(2)

    def promote(client: TestClient):
        ready.wait(timeout=5)
        return client.post(path, json=NAME)

    with ThreadPoolExecutor(max_workers=2) as pool:
        created, refused = sorted(pool.map(promote, (player, referee)), key=lambda response: response.status_code)
    campaign_id = ok(created, 201)["id"]
    assert problem(refused, 409, "session_in_campaign")["campaign_id"] == campaign_id
    listed = campaigns_of(player).list_campaigns(principal_of(player), PAGE)
    assert listed.total == 1 and listed.items[0].id == campaign_id


def test_documents_are_private_and_sessions_belong_to_the_client(
    player: TestClient, referee: TestClient, other: TestClient
) -> None:
    path = f"/v1/sessions/{_ended(referee)}"
    problem(other.post(f"{path}/campaign", json=NAME), 404, "not_found")
    problem(other.get(f"{path}/party-state"), 404, "not_found")
    problem(player.get(f"{path}/party-state"), 403, "referee_required")
    campaign = ok(player.post(f"{path}/campaign", json=NAME), 201)
    document = f"/v1/campaigns/{campaign['id']}/document"
    problem(player.get(document), 403, "referee_required")
    problem(other.get(document), 404, "not_found")
    problem(player.post(IMPORT, json=ok(referee.get(document))), 403, "referee_required")


def test_party_state_is_the_hand_off_osrlib_loads(referee: TestClient) -> None:
    session_id = start(referee)["id"]
    play(referee, session_id, *IN_TOWN, LEAVE)
    response = referee.get(f"/v1/sessions/{session_id}/party-state")
    assert response.headers["link"] == LICENSE_LINK
    document = ok(response)
    assert document["kind"] == "party_state"
    assert load_party_state(document) == played_party(*IN_TOWN)


def test_only_a_referee_sees_the_reserved_id_in_a_hand_off_refusal(player: TestClient, referee: TestClient) -> None:
    game = Oracle(roll_characters()).game
    assert game.execute(LEAVE).accepted
    document = save_game(game)
    payload = document["payload"]
    payload["adventure"] = json.loads(json.dumps(payload["adventure"]).replace('"shrine"', '"@mines/shrine"'))
    saved = ok(referee.post("/v1/saves/import", json=document), 201)
    restored = ok(referee.post(f"/v1/saves/{saved['id']}/restore"), 201)
    path = f"/v1/sessions/{restored['id']}/campaign"
    hidden = problem(player.post(path, json=NAME), 409, "hand_off_refused")
    full = problem(referee.post(path, json=NAME), 409, "hand_off_refused")
    export = problem(referee.get(f"/v1/sessions/{restored['id']}/party-state"), 409, "hand_off_refused")
    assert export["rejections"] == full["rejections"]
    assert export["rejections"][0]["code"] == "session.hand_off.reserved_id"
    assert export["detail"] == full["detail"] == hidden["detail"]
    assert "@mines/shrine" not in json.dumps(hidden)
    assert full["rejections"][0]["params"].pop("id") == "@mines/shrine"
    assert hidden["rejections"] == full["rejections"]


def test_a_party_with_5001_items_cannot_export_its_state(referee: TestClient) -> None:
    game = Oracle(roll_characters()).game
    assert game.execute(GRANT_CURSED_SWORD).accepted and game.execute(LEAVE).accepted
    document = save_game(game)
    party = document["payload"]["party_state"]
    items = party["party"]["members"][0]["inventory"]["items"]
    items[:] = [dict(items[0], instance_id=f"magic-item-{n:04d}") for n in range(1, 5002)]
    party["allocator"]["counters"]["magic-item"] = 5001
    saved = ok(referee.post("/v1/saves/import", json=document), 201)
    session = ok(referee.post(f"/v1/saves/{saved['id']}/restore"), 201)
    path = f"/v1/sessions/{session['id']}"
    error = problem(referee.get(f"{path}/party-state"), 409, "hand_off_refused")
    assert error["rejections"] == [] and "5,001" in error["detail"]
    ok(referee.post(f"{path}/campaign", json=NAME), 201)


def test_each_import_preserves_the_view_and_resets_adventure_links(player: TestClient, referee: TestClient) -> None:
    original = a_campaign(referee)
    add(referee, original.id, key="played")
    add(referee, original.id, key="next")
    before = visit(referee, original.id, "played", GRANT_CURSED_SWORD)
    document = _export(referee, original.id)
    manager, caller = campaigns_of(referee), principal_of(referee)
    view = campaigns_of(player).view(principal_of(player), original.id, Visibility.PLAYER)
    ids = {original.id}
    for _ in range(2):
        info = ok(referee.post(IMPORT, json=document), 201)
        assert info["id"].startswith("cmp_") and len(info["id"]) == 26 and info["id"] not in ids
        ids.add(info["id"])
        assert info["revision"] == 0 and info["document_id"] == view.id == original.id
        assert campaigns_of(player).view(principal_of(player), info["id"], Visibility.PLAYER) == view
        entries = manager.list_adventures(caller, info["id"], PAGE).items
        assert {entry.key for entry in entries} == {"played", "next"}
        assert all(not entry.published and entry.adventure_id is None for entry in entries)
        assert _export(referee, info["id"]) == document
    assert manager.info(caller, original.id) == before
    assert _export(referee, original.id) == document
    assert all(
        entry.published and entry.adventure_id for entry in manager.list_adventures(caller, original.id, PAGE).items
    )


@pytest.mark.parametrize("opened", [False, True])
def test_a_campaign_from_osrlib_can_have_an_open_run(referee: TestClient, opened: bool) -> None:
    campaign = Campaign.start("Salt", played_party(), id="from/osrlib")
    campaign.add_adventure(BARROW, key="vault")
    if opened:
        campaign.open("vault", seed=SEED)
    info = ok(referee.post(IMPORT, json=save_campaign(campaign)), 201)
    assert info["id"].startswith("cmp_") and info["document_id"] == campaign.id
    assert info["open_run"] == ({"number": 1, "key": "vault", "outcome": None, "session_id": None} if opened else None)
    assert load_campaign(_export(referee, info["id"])) == campaign


def test_move_an_open_run_with_its_save(referee: TestClient, other: TestClient) -> None:
    original = a_campaign(referee)
    add(referee, original.id)
    session_id = open_run(referee, original.id).session.id
    play(referee, session_id, GRANT_CURSED_SWORD)
    saved = save(referee, session_id)
    game = ok(referee.get(f"/v1/saves/{saved['id']}/document"))

    imported = ok(other.post(IMPORT, json=_export(referee, original.id)), 201)
    copied = ok(other.post("/v1/saves/import", json=game), 201)
    restored = ok(other.post(f"/v1/saves/{copied['id']}/restore"), 201)
    assert restored["campaign"] is None
    assert imported["open_run"]["session_id"] is None
    path = f"/v1/sessions/{restored['id']}/campaign"
    assert problem(other.post(path, json=NAME), 409, "session_in_campaign")["campaign_id"] == imported["id"]

    manager, caller = campaigns_of(other), principal_of(other)
    run = imported["open_run"]["number"]
    manager.attach_session(caller, imported["id"], run, session_id=restored["id"])
    play(other, restored["id"], LEAVE)
    closed = manager.close_run(caller, imported["id"], run, session_id=restored["id"])
    assert closed.last_run and closed.last_run.session_id == restored["id"]
    assert manager.view(caller, closed.id, Visibility.PLAYER).party == played_party(GRANT_CURSED_SWORD).view()


def test_an_export_of_100_members_imports_again(referee: TestClient) -> None:
    ash = roll_characters()[0]
    party = Party(members=[ash.model_copy(deep=True) for _ in range(100)])
    document = save_campaign(Campaign.start("The Hundred", party, id="hundred"))
    first = ok(referee.post(IMPORT, json=document), 201)
    second = ok(referee.post(IMPORT, json=_export(referee, first["id"])), 201)
    assert len(load_campaign(_export(referee, second["id"])).party_state.party.members) == 100


def test_a_campaign_imports_after_the_party_fell_and_carried_on(referee: TestClient) -> None:
    campaign = a_campaign(referee)
    add(referee, campaign.id)
    opened = open_run(referee, campaign.id)
    play(
        referee,
        opened.session.id,
        WAIT,
        DamageMember(character_id="character-0001", amount=500),
        CarryOn(character_ids=("character-0002",)),
    )
    manager, caller = campaigns_of(referee), principal_of(referee)
    manager.close_run(caller, campaign.id, opened.run, session_id=opened.session.id)
    imported = manager.info(caller, _round_trip(referee, campaign.id))
    assert imported.last_run and imported.last_run.outcome == "fallen"
    assert not imported.over


def test_a_campaign_imports_with_100_characters_waiting_in_town(referee: TestClient) -> None:
    party = played_party(WAIT)
    for number in range(3, 102):
        waiting = party.away[0].model_copy(deep=True)
        waiting.character.id = f"character-{number:04d}"
        party.away.append(waiting)
    party.allocator.counters["character"] = 101
    campaign = a_campaign(referee, party=party)
    imported = _round_trip(referee, campaign.id)
    view = campaigns_of(referee).view(principal_of(referee), imported, Visibility.PLAYER)
    assert len(view.party.away) == 100


def test_a_lost_party_imports_with_its_true_and_believed_positions(referee: TestClient) -> None:
    campaign = a_campaign(referee, setting=MARSH.setting)
    add(referee, campaign.id, key="marsh", adventure=MARSH)
    opened = open_run(referee, campaign.id, "marsh", seed=13)
    play(referee, opened.session.id, SetOut(), Travel(direction=HexDirection.NORTH), LEAVE)
    manager, caller = campaigns_of(referee), principal_of(referee)
    manager.close_run(caller, campaign.id, opened.run, session_id=opened.session.id)
    imported = _round_trip(referee, campaign.id)
    journey = load_campaign(_export(referee, imported)).party_state.journey
    assert journey and journey.reckoned is not None and journey.at != journey.reckoned
    for visibility in (Visibility.PLAYER, Visibility.REFEREE):
        assert manager.view(caller, imported, visibility).at == journey.reckoned


def test_import_rejects_an_unstorable_clock(referee: TestClient) -> None:
    document = save_campaign(Campaign.start("Salt", played_party(), id="salt"))
    party = document["payload"]["party_state"]
    party["clock"]["rounds"] = 2**63
    party["provisions_day"] = GameClock(rounds=2**63).days
    assert load_campaign(document).party_state.clock.rounds == 2**63
    assert "clock" in problem(referee.post(IMPORT, json=document), 422, "content_invalid")["detail"]


@pytest.mark.parametrize("field", ["name", "id", "adventure"])
def test_import_rejects_control_characters(referee: TestClient, field: str) -> None:
    campaign = Campaign.start("Salt", played_party(), id="salt")
    campaign.add_adventure(BARROW, key="vault")
    document = save_campaign(campaign)
    payload = document["payload"]
    if field == "adventure":
        payload["adventures"][0]["adventure"]["name"] = "The\tVault"
    else:
        payload[field] = "Salt\nRoad"
    error = problem(referee.post(IMPORT, json=document), 422, "content_invalid")
    assert "control character" in error["detail"]


def test_import_rejects_an_unknown_setting_field(referee: TestClient) -> None:
    campaign = a_campaign(referee, setting=MARSH.setting)
    document = _export(referee, campaign.id)
    document["payload"]["setting"]["towns"][0]["chated"] = False
    error = problem(referee.post(IMPORT, json=document), 422, "content_invalid")
    assert error["errors"][0]["loc"] == ["setting", "towns", 0, "chated"]
    assert campaigns_of(referee).list_campaigns(principal_of(referee), PAGE).total == 1


def test_import_rejects_an_unknown_placement_field(referee: TestClient) -> None:
    campaign = Campaign.start("Salt", played_party(), id="salt", setting=MARSH.setting)
    campaign.add_adventure(MARSH, key="marsh")
    document = save_campaign(campaign)
    document["payload"]["adventures"][0]["placement"]["dungeons"]["vault"]["chated"] = False
    error = problem(referee.post(IMPORT, json=document), 422, "content_invalid")
    assert error["errors"][0]["loc"] == ["adventures", 0, "placement", "dungeons", "vault", "chated"]


def test_import_requires_a_supported_campaign_document(referee: TestClient) -> None:
    problem(referee.post(IMPORT, json=adventure_document(BARROW)), 422, "content_invalid")
    document = save_campaign(Campaign.start("Salt", played_party(), id="salt"))
    document["schema_version"] = SCHEMA_VERSION + 1
    problem(referee.post(IMPORT, json=document), 409, "version_unsupported")


def test_only_a_referee_can_import_over_the_ordinary_body_limit(
    keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    body = json.dumps(save_campaign(Campaign.start("Salt", played_party(), id="salt"))).encode()
    limit = len(body) // 2
    settings = keyed_settings.model_copy(update={"max_body_bytes": limit})
    headers = {"Content-Type": "application/json"}
    player = make_client(settings, PLAYER_KEY)
    referee = make_client(settings, REFEREE_KEY)
    problem(player.post(IMPORT, content=body, headers=headers), 413, "content_too_large")
    ok(referee.post(IMPORT, content=body, headers=headers), 201)
    problem(referee.post(IMPORT, content=body.ljust(4 * limit + 1), headers=headers), 413, "content_too_large")
