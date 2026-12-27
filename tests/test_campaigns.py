"""Campaigns and their adventures through the API: who may do what, what each request changes, and each refusal."""

import json
import sqlite3
from collections.abc import Callable
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from osrlib.core.character import party_to_document
from osrlib.core.clock import GameClock
from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, SettingTown, TownSpec
from osrlib.crawl.commands import GrantItem, LeaveAdventure, SetOut, Travel
from osrlib.crawl.dungeon import DescriptionVariant
from osrlib.crawl.gates import FlagEqualsCondition, HasItemCondition
from osrlib.crawl.party import Party
from osrlib.crawl.region import HexDirection
from osrlib.crawl.session import GameSession
from osrlib.crawl.states import PartyState
from osrlib.persistence import load_campaign, load_party_state, save_party_state, save_setting
from osrlib.versioning import SCHEMA_VERSION

from bxapi.adventures import adventure_document
from bxapi.campaign_models import CampaignInfo
from bxapi.settings import Settings

from .conftest import PLAYER_KEY, REFEREE_KEY, problem_without_id
from .support.adventures import BARROW, BARROW_ID, MARSH
from .support.campaigns import (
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
from .support.characters import roll_characters
from .support.sessions import SEED, database, ok, problem, store_characters

CAMPAIGNS = "/v1/campaigns"
NAME = "The Salt Road"
JSON = {"Content-Type": "application/json"}
LOST_SEED = 16
"""A seed with which the test party loses its way on the marsh and never notices."""

ABSENT = Ruleset.model_validate({"referee": "absent"})
assert MARSH.setting is not None and MARSH.placement is not None
PLACEMENT: dict[str, Any] = MARSH.placement.model_dump(mode="json")
PLAIN_MARSH = MARSH.model_copy(update={"setting": None, "placement": None})
"""The marsh's dungeons with no map, so that an adventure can be added before it has a place."""


def upload(client: TestClient, adventure: Adventure | dict[str, Any]) -> str:
    document = adventure if isinstance(adventure, dict) else adventure_document(adventure)
    return ok(client.post("/v1/adventures", json=document), 201)["id"]


def store_setting(client: TestClient) -> str:
    """Store the marsh's map for the client, without the route that uploads one."""
    assert MARSH.setting is not None
    document = dict(save_setting(MARSH.setting))
    info = {"key": "marsh", "width": 7, "height": 7}
    return database(client).insert_setting(principal_of(client).client, name="Marsh", info=info, document=document).id


def info_of(client: TestClient, campaign_id: str) -> dict[str, Any]:
    return ok(client.get(f"{CAMPAIGNS}/{campaign_id}"))


def adventures_of(client: TestClient, campaign_id: str, **params: Any) -> dict[str, Any]:
    return ok(client.get(f"{CAMPAIGNS}/{campaign_id}/adventures", params=params))


def keys(page: dict[str, Any]) -> list[str]:
    return [entry["key"] for entry in page["items"]]


def everything(player: TestClient, referee: TestClient, campaign_id: str) -> dict[str, Any]:
    """Return all that a refused request must leave as it was."""
    return {
        "info": info_of(player, campaign_id),
        "adventures": adventures_of(referee, campaign_id),
        "players_adventures": adventures_of(player, campaign_id),
        "view": ok(player.get(f"{CAMPAIGNS}/{campaign_id}/view")),
        "document": campaigns_of(referee).document(principal_of(referee), campaign_id),
    }


def conflict(response: Any, reason: str) -> None:
    assert problem(response, 409, "campaign_conflict")["reason"] == reason


def party_document(size: int) -> dict[str, Any]:
    return party_to_document([character for _ in range(size) for character in roll_characters()][:size])


def party_state_document(size: int) -> dict[str, Any]:
    """Return the party state of a party of `size` after a game that it left in town."""
    members = [character for _ in range(size) for character in roll_characters()][:size]
    game = GameSession.new(Party(members=members), BARROW, seed=SEED)
    assert game.execute(LeaveAdventure()).accepted
    return dict(save_party_state(game.hand_off().party_state))


def body_of(party: PartyState) -> dict[str, Any]:
    return {"name": NAME, "party_state_document": dict(save_party_state(party))}


# What a player may not choose


def test_a_player_cannot_find_where_a_lost_party_is(player: TestClient, referee: TestClient) -> None:
    # The players upload an adventure that includes the campaign's map and a guide who is always there. A guide gives a
    # lost party its bearings, so opening the adventure would show the party's true hex.
    assert MARSH.placement is not None
    always = FlagEqualsCondition(key="never_set", value=True, negate=True)
    guided = MARSH.model_copy(
        update={"name": "The Guide", "placement": MARSH.placement.model_copy(update={"guided_when": (always,)})}
    )
    campaign = a_campaign(referee, setting=MARSH.setting).id
    add(referee, campaign, key="marsh", adventure=MARSH)
    opened = open_run(referee, campaign, "marsh", seed=LOST_SEED)
    north = Travel(direction=HexDirection.NORTH)
    play(player, opened.session.id, SetOut(), north, north, LeaveAdventure())
    campaigns_of(player).close_run(principal_of(player), campaign, opened.run, session_id=opened.session.id)

    before = everything(player, referee, campaign)
    journey = before["document"]["payload"]["party_state"]["journey"]
    true, believed = journey["at"], journey["reckoned"]
    assert true != believed == before["view"]["at"]

    guide = upload(player, guided)
    addition = {"adventure_id": guide, "key": "guide", "published": True}
    problem(player.post(f"{CAMPAIGNS}/{campaign}/adventures", json=addition), 403, "referee_required")
    creation = {"name": NAME, "character_ids": store_characters(referee), "map_adventure_id": guide}
    problem(player.post(CAMPAIGNS, json=creation), 403, "referee_required")
    assert everything(player, referee, campaign) == before
    assert ok(player.get(CAMPAIGNS))["total"] == 1

    # A referee's same requests succeed, and the guide shows the hex that the player asked for.
    assert ok(referee.post(f"{CAMPAIGNS}/{campaign}/adventures", json=addition), 201)["placed"] is True
    assert ok(referee.post(CAMPAIGNS, json=creation), 201)["setting"]["name"] == "The Grey Marsh"
    shown = open_run(player, campaign, "guide").session.id
    assert ok(player.get(f"/v1/sessions/{shown}/view"))["travel"]["at"] == true


def test_a_player_cannot_identify_a_cursed_sword_in_a_game_with_no_referee(
    player: TestClient, referee: TestClient
) -> None:
    told = DescriptionVariant(text="The smith backs away.", condition=HasItemCondition(item_id="sword_minus_1_cursed"))
    town = TownSpec(name="Startingdale", description="The smith nods.", description_when=(told,))
    teller = BARROW.model_copy(update={"name": "The Smith", "town": town})
    cursed, good = (
        ok(referee.post(CAMPAIGNS, json=body_of(party) | {"ruleset": {"referee": "absent"}}), 201)["id"]
        for party in (
            played_party(GRANT_CURSED_SWORD),
            played_party(GrantItem(character_id="character-0001", item_id="sword_plus_1")),
        )
    )
    # The players can't tell the two swords apart.
    before = everything(player, referee, cursed)
    assert before["info"]["ruleset"]["referee"] == "absent"
    party = before["view"]["party"]
    assert party == ok(player.get(f"{CAMPAIGNS}/{good}/view"))["party"]
    [sword] = party["members"][0]["inventory"]["items"]
    assert sword["identified"] is False
    assert "cursed" not in json.dumps(before["view"])

    smith = upload(player, teller)
    addition = {"adventure_id": smith, "key": "smith", "published": True}
    problem(player.post(f"{CAMPAIGNS}/{cursed}/adventures", json=addition), 403, "referee_required")
    assert MARSH.setting is not None
    alder = SettingTown(id="alder", at="0404", town=town)
    on_the_map = upload(
        player, MARSH.model_copy(update={"setting": MARSH.setting.model_copy(update={"towns": (alder,)})})
    )
    # tests/test_campaign_transfers.py makes the same check of a map for `POST /v1/sessions/{session_id}/campaign`.
    creation = {"name": NAME, "character_ids": store_characters(referee), "map_adventure_id": on_the_map}
    problem(player.post(CAMPAIGNS, json=creation), 403, "referee_required")
    assert everything(player, referee, cursed) == before

    # A referee's same requests succeed, and the smith would have told the players which sword is cursed.
    ok(referee.post(CAMPAIGNS, json=creation), 201)
    for campaign, text in ((cursed, "The smith backs away."), (good, "The smith nods.")):
        ok(referee.post(f"{CAMPAIGNS}/{campaign}/adventures", json=addition), 201)
        session = open_run(player, campaign, "smith").session.id
        assert ok(player.get(f"/v1/sessions/{session}/view"))["town_description"] == text


@pytest.mark.parametrize("field", ["party_document", "party_state_document", "setting_id", "map_adventure_id"])
def test_a_player_creates_a_campaign_only_with_stored_characters_and_no_map(
    player: TestClient, referee: TestClient, field: str
) -> None:
    party = {"character_ids": store_characters(referee)}
    values: dict[str, Any] = {
        "party_document": party_document(2),
        "party_state_document": party_state_document(2),
        "setting_id": store_setting(referee),
        "map_adventure_id": upload(player, MARSH),
    }
    source = {} if field.startswith("party") else party
    body = {"name": NAME, **source, field: values[field]}
    refused = problem_without_id(player.post(CAMPAIGNS, json=body))
    assert (refused["status"], refused["code"]) == (403, "referee_required")
    # The refusal comes before the server looks up anything, so it's the same for content that doesn't exist.
    missing: dict[str, Any] = {"party_document": {}, "party_state_document": {}}
    unknown = body | {field: missing.get(field, "nothing")}
    if source:
        unknown["character_ids"] = ["chr_nobody"]
    assert problem_without_id(player.post(CAMPAIGNS, json=unknown)) == refused
    assert ok(player.get(CAMPAIGNS))["total"] == 0
    created = ok(referee.post(CAMPAIGNS, json=body), 201)
    assert (created["setting"] is not None) == (field in ("setting_id", "map_adventure_id"))


def test_a_player_changes_no_ruleset_and_no_adventure(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player).id
    add(referee, campaign, published=True)
    add(referee, campaign, key="hidden", published=False)
    before = everything(player, referee, campaign)
    path = f"{CAMPAIGNS}/{campaign}"
    refused = [
        (player.patch, path, {"ruleset": {"combat_mode": "tactical"}}),
        (player.patch, path, {"ruleset": {"combat_mode": "tactical"}, "name": "Other"}),
        (player.post, f"{path}/adventures", {"adventure_id": BARROW_ID, "key": "more"}),
        (player.patch, f"{path}/adventures/barrow", {"published": False}),
        (player.patch, f"{path}/adventures/barrow", {"placement": PLACEMENT}),
    ]
    for send, where, body in refused:
        problem(send(where, json=body), 403, "referee_required")
    problem(player.get(f"{path}/referee-view"), 403, "referee_required")
    assert everything(player, referee, campaign) == before

    # A player can't tell an unknown key, an unknown adventure, or an unknown campaign from one that exists.
    same = [
        player.patch(f"{path}/adventures/{key}", json={"published": True}) for key in ("barrow", "hidden", "nothing")
    ]
    same.append(player.patch(f"{CAMPAIGNS}/cmp_none/adventures/barrow", json={"published": True}))
    assert len({json.dumps(problem_without_id(response)) for response in same}) == 1
    same = [
        player.post(f"{CAMPAIGNS}/{where}/adventures", json={"adventure_id": adventure, "key": "more"})
        for where, adventure in ((campaign, BARROW_ID), (campaign, "adv_none"), ("cmp_none", BARROW_ID))
    ]
    assert len({json.dumps(problem_without_id(response)) for response in same}) == 1

    assert ok(referee.patch(path, json=refused[0][2]))["ruleset"]["combat_mode"] == "tactical"
    ok(referee.post(f"{path}/adventures", json=refused[2][2]), 201)
    assert ok(referee.patch(f"{path}/adventures/barrow", json={"published": False}))["published"] is False
    ok(referee.get(f"{path}/referee-view"))


# Creating


def test_a_player_creates_a_campaign_from_stored_characters(player: TestClient, referee: TestClient) -> None:
    ash, bree = store_characters(referee)
    body = {"name": NAME, "character_ids": [bree, ash, ash], "ruleset": {"individual_initiative": True}}
    created = ok(player.post(CAMPAIGNS, json=body), 201)
    assert created["id"].startswith("cmp_") and created["document_id"] == created["id"]
    assert created["ruleset"]["individual_initiative"] is True
    rest = {key: created[key] for key in ("name", "revision", "setting", "open_run", "last_run", "run_count", "over")}
    assert rest == {
        "name": NAME,
        "revision": 0,
        "setting": None,
        "open_run": None,
        "last_run": None,
        "run_count": 0,
        "over": False,
    }
    assert info_of(player, created["id"]) == created
    view = ok(player.get(f"{CAMPAIGNS}/{created['id']}/view"))
    assert [member["name"] for member in view["party"]["members"]] == ["Bree", "Ash", "Ash"]
    assert len({member["id"] for member in view["party"]["members"]}) == 3
    # The campaign has copies.
    ok(player.delete(f"/v1/characters/{ash}"), 204)
    assert ok(player.get(f"{CAMPAIGNS}/{created['id']}/view")) == view


def test_a_retry_with_the_same_key_creates_one_campaign(player: TestClient, referee: TestClient) -> None:
    body = {"name": NAME, "character_ids": store_characters(referee)}
    first = player.post(CAMPAIGNS, json=body, headers={"Idempotency-Key": "salt"})
    again = player.post(CAMPAIGNS, json=body, headers={"Idempotency-Key": "salt"})
    assert ok(first, 201) == ok(again, 201)
    assert again.headers["idempotent-replayed"] == "true"
    assert ok(player.get(CAMPAIGNS))["total"] == 1


def test_a_referee_starts_a_campaign_with_a_party_that_has_a_history(referee: TestClient) -> None:
    party = played_party(GRANT_CURSED_SWORD)
    created = ok(referee.post(CAMPAIGNS, json=body_of(party)), 201)["id"]
    stored = load_campaign(campaigns_of(referee).document(principal_of(referee), created)).party_state
    assert stored.clock == party.clock and stored.needed == party.needed
    assert [member.inventory for member in stored.party.members] == [m.inventory for m in party.party.members]
    # The party still needs its items for the barrow, which reserves the key that osrlib made for it.
    (reserved,) = party.needed
    body = {"adventure_id": BARROW_ID, "key": reserved}
    conflict(referee.post(f"{CAMPAIGNS}/{created}/adventures", json=body), "key_taken")


def test_a_party_that_left_on_the_road_starts_no_campaign(referee: TestClient) -> None:
    road = played_party(SetOut(), Travel(direction=HexDirection.NORTH), adventure=MARSH)
    refused = problem(referee.post(CAMPAIGNS, json=body_of(road)), 422, "party_invalid")
    assert [rejection["code"] for rejection in refused["rejections"]] == ["session.start.expedition_open"]
    assert ok(referee.get(CAMPAIGNS))["total"] == 0


def test_a_campaign_needs_exactly_one_party_and_at_most_one_map(referee: TestClient) -> None:
    sources: dict[str, Any] = {
        "character_ids": store_characters(referee),
        "party_document": party_document(2),
        "party_state_document": party_state_document(2),
    }
    names = list(sources)
    combinations = [[], *([a, b] for a in names for b in names if a < b), names]
    for chosen in combinations:
        body = {"name": NAME, **{name: sources[name] for name in chosen}}
        refused = problem(referee.post(CAMPAIGNS, json=body), 422, "validation_error")
        assert "exactly one of character_ids" in refused["errors"][0]["msg"]
    both = {"setting_id": store_setting(referee), "map_adventure_id": upload(referee, MARSH)}
    body = {"name": NAME, "character_ids": sources["character_ids"]}
    refused = problem(referee.post(CAMPAIGNS, json=body | both), 422, "validation_error")
    assert "at most one of setting_id and map_adventure_id" in refused["errors"][0]["msg"]
    for name in names:
        ok(referee.post(CAMPAIGNS, json={"name": NAME, name: sources[name]}), 201)
    for name, value in both.items():
        created = ok(referee.post(CAMPAIGNS, json=body | {name: value}), 201)
        assert created["setting"] == {"name": "The Grey Marsh", "width": 7, "height": 7}


def test_a_new_party_has_1_to_20_members_and_one_with_a_history_can_have_100(referee: TestClient) -> None:
    ash, _ = store_characters(referee)
    for size, status in ((0, 422), (1, 201), (20, 201), (21, 422)):
        response = referee.post(CAMPAIGNS, json={"name": NAME, "character_ids": [ash] * size})
        assert response.status_code == status, response.text
        if status == 422:
            problem(response, 422, "validation_error")
        response = referee.post(CAMPAIGNS, json={"name": NAME, "party_document": party_document(size)})
        assert response.status_code == status, response.text
        if status == 422:
            problem(response, 422, "party_invalid")
    for size in (21, 100):
        body = {"name": NAME, "party_state_document": party_state_document(size)}
        created = ok(referee.post(CAMPAIGNS, json=body), 201)
        members = ok(referee.get(f"{CAMPAIGNS}/{created['id']}/view"))["party"]["members"]
        assert len(members) == size
    crowd = party_state_document(100)
    party = crowd["payload"]["party"]
    party["members"].append(party["members"][0] | {"id": "character-9999"})
    problem(referee.post(CAMPAIGNS, json={"name": NAME, "party_state_document": crowd}), 422, "content_invalid")


def test_a_campaign_name_has_1_to_200_characters_and_no_control_character(
    player: TestClient, referee: TestClient
) -> None:
    party = store_characters(referee)
    campaign = a_campaign(player).id
    for name, accepted in (("", False), ("R", True), ("R" * 200, True), ("R" * 201, False), ("The\x1b Road", False)):
        for response, status in (
            (player.post(CAMPAIGNS, json={"name": name, "character_ids": party}), 201),
            (player.patch(f"{CAMPAIGNS}/{campaign}", json={"name": name}), 200),
        ):
            if accepted:
                assert ok(response, status)["name"] == name
            else:
                problem(response, 422, "validation_error")


def test_a_campaign_of_missing_or_unusable_content_is_not_created(referee: TestClient, other: TestClient) -> None:
    party = store_characters(referee)
    theirs = {"setting_id": store_setting(other), "map_adventure_id": upload(other, MARSH)}
    body: dict[str, Any] = {"name": NAME, "character_ids": party}
    for field, resource in (("setting_id", "setting"), ("map_adventure_id", "adventure")):
        for wanted in ("nothing", theirs[field]):
            missing = problem(referee.post(CAMPAIGNS, json=body | {field: wanted}), 404, "not_found")
            assert (missing["resource"], missing["id"]) == (resource, wanted)
    for wanted in ("chr_nobody", store_characters(other)[0]):
        missing = problem(referee.post(CAMPAIGNS, json=body | {"character_ids": [wanted]}), 404, "not_found")
        assert (missing["resource"], missing["id"]) == ("character", wanted)
    problem(referee.post(CAMPAIGNS, json=body | {"map_adventure_id": BARROW_ID}), 422, "content_invalid")

    for field, document in (
        ("party_document", party_document(2)),
        ("party_state_document", party_state_document(2)),
    ):
        newer = {"name": NAME, field: document | {"schema_version": 99}}
        problem(referee.post(CAMPAIGNS, json=newer), 409, "version_unsupported")
        other_kind = {"name": NAME, field: document | {"kind": "save"}}
        problem(referee.post(CAMPAIGNS, json=other_kind), 422, "content_invalid")
    assert ok(referee.get(CAMPAIGNS))["total"] == 0


def test_a_party_whose_clock_the_database_cannot_store_starts_no_campaign(referee: TestClient) -> None:
    for rounds, accepted in ((2**63 - 1, True), (2**63, False)):
        party = played_party()
        party.clock = GameClock(rounds=rounds)
        party.provisions_day = party.clock.days
        # osrlib reads the document, so only the server's own limit refuses it.
        assert load_party_state(save_party_state(party)).clock.rounds == rounds
        response = referee.post(CAMPAIGNS, json=body_of(party))
        if accepted:
            ok(response, 201)
        else:
            assert "clock" in problem(response, 422, "content_invalid")["detail"]
    assert ok(referee.get(CAMPAIGNS))["total"] == 1


def test_stored_content_of_a_newer_schema_version_is_unsupported(referee: TestClient, keyed_settings: Settings) -> None:
    # A database can have such content after its server went back to an older release.
    assert MARSH.setting is not None
    newer = SCHEMA_VERSION + 1
    party = store_characters(referee)
    adventure, setting = upload(referee, MARSH), store_setting(referee)
    campaign = a_campaign(referee, setting=MARSH.setting).id
    before = info_of(referee, campaign)

    def restamp(table: str, resource_id: str) -> None:
        with sqlite3.connect(keyed_settings.database) as connection:
            change = f"UPDATE {table} SET document = json_set(document, '$.schema_version', ?) WHERE id = ?"
            assert connection.execute(change, (newer, resource_id)).rowcount == 1

    restamp("adventures", adventure)
    restamp("settings", setting)
    body = {"name": NAME, "character_ids": party}
    refused = [
        referee.post(CAMPAIGNS, json=body | {"map_adventure_id": adventure}),
        referee.post(CAMPAIGNS, json=body | {"setting_id": setting}),
        referee.post(f"{CAMPAIGNS}/{campaign}/adventures", json={"adventure_id": adventure, "key": "marsh"}),
    ]
    restamp("characters", party[0])
    refused.append(referee.post(CAMPAIGNS, json=body))
    for response in refused:
        assert f"schema_version {newer}" in problem(response, 409, "version_unsupported")["detail"]
    assert info_of(referee, campaign) == before
    assert ok(referee.get(CAMPAIGNS))["total"] == 1


def test_only_a_referee_sends_a_larger_body_for_a_new_campaign(
    keyed_settings: Settings, make_client: Callable[..., TestClient], referee: TestClient
) -> None:
    party = store_characters(referee)
    content = json.dumps({"name": NAME, "character_ids": party}).encode()
    limit = 70_000
    small = keyed_settings.model_copy(update={"max_body_bytes": limit})
    for key, largest in ((PLAYER_KEY, limit), (REFEREE_KEY, 4 * limit)):
        client = make_client(small, key)
        ok(client.post(CAMPAIGNS, headers=JSON, content=content.ljust(largest)), 201)
        problem(client.post(CAMPAIGNS, headers=JSON, content=content.ljust(largest + 1)), 413, "content_too_large")


# Reading


def test_a_client_reads_and_changes_only_its_own_campaigns(
    player: TestClient, referee: TestClient, other: TestClient
) -> None:
    campaign = a_campaign(player).id
    add(referee, campaign)
    before = everything(player, referee, campaign)
    path = f"{CAMPAIGNS}/{campaign}"
    assert ok(other.get(CAMPAIGNS))["total"] == 0
    for client, where in ((other, path), (referee, f"{CAMPAIGNS}/cmp_none")):
        for response in (
            client.get(where),
            client.patch(where, json={"name": "Taken"}),
            client.patch(where, json={"ruleset": {}}),
            client.delete(where),
            client.get(f"{where}/view"),
            client.get(f"{where}/referee-view"),
            client.get(f"{where}/adventures"),
            client.post(f"{where}/adventures", json={"adventure_id": BARROW_ID, "key": "more"}),
            client.patch(f"{where}/adventures/barrow", json={"published": False}),
        ):
            missing = problem(response, 404, "not_found")
            assert (missing["resource"], missing["id"]) == ("campaign", where.rpartition("/")[2])
    assert everything(player, referee, campaign) == before


def test_both_roles_read_a_campaign_and_find_it_in_the_list(player: TestClient, referee: TestClient) -> None:
    names = ["First", "Second", "Third"]
    created = [a_campaign(player, name=name) for name in names]
    for client in (player, referee):
        listed = ok(client.get(CAMPAIGNS))
        assert [item["name"] for item in listed["items"]] == names[::-1]
        assert listed["items"][0] == info_of(client, created[2].id)
        assert CampaignInfo.model_validate(listed["items"][0]) == created[2]
        page = ok(client.get(CAMPAIGNS, params={"limit": 1, "offset": 1}))
        assert [item["name"] for item in page["items"]] == ["Second"]
        assert (page["total"], page["limit"], page["offset"]) == (3, 1, 1)
    for path in (CAMPAIGNS, f"{CAMPAIGNS}/{created[0].id}/adventures"):
        for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}, {"offset": 2**53}):
            problem(player.get(path, params=params), 422, "validation_error")


def test_the_views_are_osrlibs_own(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(referee, setting=MARSH.setting, party=played_party(GRANT_CURSED_SWORD)).id
    add(referee, campaign, key="marsh", adventure=MARSH)
    add(referee, campaign, key="barrow", published=True)
    visit(referee, campaign, "marsh")
    loaded = load_campaign(campaigns_of(referee).document(principal_of(referee), campaign))
    expected = {who: loaded.view(who).model_dump(mode="json") for who in Visibility}
    path = f"{CAMPAIGNS}/{campaign}"
    assert ok(player.get(f"{path}/view")) == ok(referee.get(f"{path}/view")) == expected[Visibility.PLAYER]
    assert ok(referee.get(f"{path}/referee-view")) == expected[Visibility.REFEREE]
    # The players' view leaves out an adventure that nobody opened, even a published one.
    opened = [[entry["key"] for entry in expected[who]["adventures"]] for who in Visibility]
    assert opened == [["marsh"], ["marsh", "barrow"]]
    assert "chart" in expected[Visibility.PLAYER]
    assert "cursed" not in json.dumps([expected[who] for who in Visibility])


def test_a_view_has_the_document_id_of_an_imported_campaign(player: TestClient, referee: TestClient) -> None:
    source = a_campaign(referee).id
    add(referee, source)
    document = campaigns_of(referee).document(principal_of(referee), source)
    imported = campaigns_of(referee).import_document(principal_of(referee), document)
    assert info_of(player, imported.id)["document_id"] == source != imported.id
    assert ok(player.get(f"{CAMPAIGNS}/{imported.id}/view"))["id"] == source
    # An import knows no stored adventure, and players see nothing of it until a referee publishes it.
    assert adventures_of(player, imported.id)["items"] == []
    [entry] = adventures_of(referee, imported.id)["items"]
    assert (entry["adventure_id"], entry["published"]) == (None, False)


def test_a_campaign_that_osrlib_cannot_load_can_be_read_and_deleted(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player).id
    row = database(referee).get_campaign_with_document("game", campaign)
    assert row is not None
    broken = {**row.document, "payload": {"secret": "the crypt"}}
    fields: Any = {"name": row.name, "info": row.info, "links": row.links, "document": broken}
    database(referee).update_campaign("game", campaign, expected_revision=0, needs_room=False, **fields)
    path = f"{CAMPAIGNS}/{campaign}"
    for response in (
        player.get(f"{path}/view"),
        player.get(f"{path}/adventures"),
        referee.get(f"{path}/referee-view"),
        player.patch(path, json={"name": "Other"}),
        referee.post(f"{path}/adventures", json={"adventure_id": BARROW_ID, "key": "barrow"}),
        referee.patch(f"{path}/adventures/barrow", json={"published": True}),
    ):
        assert "crypt" not in json.dumps(problem(response, 500, "campaign_unreadable"))
    assert info_of(player, campaign)["name"] == NAME
    ok(player.delete(path), 204)


# Changing


def test_any_role_renames_a_campaign_and_a_referee_changes_its_rules(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player, ruleset=ABSENT).id
    path = f"{CAMPAIGNS}/{campaign}"
    renamed = ok(player.patch(path, json={"name": "The Long Road", "ruleset": None}))
    assert (renamed["name"], renamed["revision"]) == ("The Long Road", 1)
    assert renamed["ruleset"]["referee"] == "absent"
    # The ruleset in the request replaces the whole ruleset.
    changed = ok(referee.patch(path, json={"ruleset": {"combat_mode": "tactical"}}))
    assert changed["ruleset"] == Ruleset.model_validate({"combat_mode": "tactical"}).model_dump(mode="json")
    assert (changed["name"], changed["revision"]) == ("The Long Road", 2)
    assert info_of(player, campaign) == changed
    assert ok(player.get(f"{path}/view"))["name"] == "The Long Road"
    for body in ({}, {"name": None}, {"expected_revision": 2}, {"name": "R", "title": "R"}, {"ruleset": {"rules": 1}}):
        problem(referee.patch(path, json=body), 422, "validation_error")
    assert info_of(player, campaign) == changed


def test_a_value_of_another_json_type_changes_nothing(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player).id
    path = f"{CAMPAIGNS}/{campaign}"
    adding: dict[str, Any] = {"adventure_id": BARROW_ID, "key": "new"}

    def refuse(send: Callable[..., Any], where: str, change: dict[str, Any], field: str, values: list[Any]) -> None:
        before = everything(player, referee, campaign)
        for value in values:
            errors = problem(send(where, json=change | {field: value}), 422, "validation_error")["errors"]
            assert [error["loc"] for error in errors] == [["body", field]]
        assert everything(player, referee, campaign) == before

    # Each of the first values equals the current revision to a parser that converts types.
    refuse(player.patch, path, {"name": "Other"}, "expected_revision", [False, "0", 0.5])
    refuse(referee.post, f"{path}/adventures", adding, "published", [1, "yes", None])
    add(referee, campaign, published=False)
    refuse(referee.patch, f"{path}/adventures/barrow", {"published": True}, "expected_revision", [True, "1", 1.5])
    refuse(referee.patch, f"{path}/adventures/barrow", {"placement": None}, "published", [1, "yes"])


def test_an_open_run_keeps_the_rules_and_not_the_name(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player).id
    add(referee, campaign)
    opened = open_run(player, campaign)
    path = f"{CAMPAIGNS}/{campaign}"
    both = {"name": "Other", "ruleset": {"combat_mode": "tactical"}}
    conflict(referee.patch(path, json=both), "run_open")
    info = info_of(player, campaign)
    assert info["name"] == NAME
    assert info["open_run"] == {"number": 1, "key": "barrow", "outcome": None, "session_id": opened.session.id}
    assert ok(player.patch(path, json={"name": "Other"}))["name"] == "Other"
    play(player, opened.session.id, LeaveAdventure())
    campaigns_of(player).close_run(principal_of(player), campaign, opened.run, session_id=opened.session.id)
    changed = ok(referee.patch(path, json=both))
    assert changed["ruleset"]["combat_mode"] == "tactical"
    assert changed["last_run"]["session_id"] == opened.session.id


def test_a_change_with_an_old_revision_is_refused(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player).id
    add(referee, campaign)
    path = f"{CAMPAIGNS}/{campaign}"
    for client, where, change in (
        (player, path, {"name": "Other"}),
        (referee, f"{path}/adventures/barrow", {"published": False}),
    ):
        before = info_of(player, campaign)
        current = before["revision"]
        for stale in (current - 1, current + 1):
            refused = problem(client.patch(where, json=change | {"expected_revision": stale}), 409, "revision_conflict")
            assert refused["revision"] == current
        assert info_of(player, campaign) == before
        problem(client.patch(where, json=change | {"expected_revision": -1}), 422, "validation_error")
        ok(client.patch(where, json=change | {"expected_revision": current}))
        assert info_of(player, campaign)["revision"] == current + 1


def test_a_deleted_campaign_leaves_its_sessions_and_saves(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player).id
    add(referee, campaign)
    session = open_run(player, campaign).session.id
    saved = ok(player.post(f"/v1/sessions/{session}/saves"), 201)["id"]
    # The run is still open.
    ok(player.delete(f"{CAMPAIGNS}/{campaign}"), 204)
    problem(player.get(f"{CAMPAIGNS}/{campaign}"), 404, "not_found")
    problem(player.delete(f"{CAMPAIGNS}/{campaign}"), 404, "not_found")
    assert ok(player.get(CAMPAIGNS))["total"] == 0
    link = {"id": campaign, "run": 1}
    assert ok(player.get(f"/v1/sessions/{session}"))["campaign"] == link
    assert ok(player.get(f"/v1/saves/{saved}"))["campaign"] == link
    listed = ok(player.get("/v1/sessions", params={"campaign_id": campaign}))
    assert [item["id"] for item in listed["items"]] == [session]
    play(player, session, LeaveAdventure())


# A campaign's adventures


def test_a_player_lists_what_a_referee_published_and_what_was_opened(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(player).id
    path = f"{CAMPAIGNS}/{campaign}/adventures"
    added = ok(referee.post(path, json={"adventure_id": BARROW_ID, "key": "barrow"}), 201)
    assert added == {
        "key": "barrow",
        "name": BARROW.name,
        "adventure_id": BARROW_ID,
        "placed": False,
        "opened": False,
        "published": False,
    }
    ok(referee.post(path, json={"adventure_id": BARROW_ID, "key": "hidden"}), 201)
    empty = adventures_of(player, campaign)
    assert (empty["items"], empty["total"]) == ([], 0)
    assert keys(adventures_of(referee, campaign)) == ["barrow", "hidden"]

    shown = ok(referee.patch(f"{path}/barrow", json={"published": True}))
    assert shown == added | {"published": True}
    listed = adventures_of(player, campaign)
    assert (listed["items"], listed["total"]) == ([shown], 1)

    # Unpublishing hides an adventure again only if nobody opened it.
    ok(referee.patch(f"{path}/barrow", json={"published": False}))
    assert keys(adventures_of(player, campaign)) == []
    visit(referee, campaign)
    assert adventures_of(player, campaign)["items"] == [added | {"opened": True}]
    # Opening an adventure that was never published shows it too.
    ok(referee.post(path, json={"adventure_id": BARROW_ID, "key": "surprise"}), 201)
    open_run(referee, campaign, "surprise")
    assert [(entry["key"], entry["published"]) for entry in adventures_of(player, campaign)["items"]] == [
        ("barrow", False),
        ("surprise", False),
    ]
    page = adventures_of(referee, campaign, limit=1, offset=1)
    assert (keys(page), page["total"]) == (["hidden"], 3)
    # The stored adventure was never hidden.
    ok(player.get(f"/v1/adventures/{BARROW_ID}"))


def test_an_adventure_gets_its_place_from_the_request_or_from_itself(referee: TestClient) -> None:
    campaign = a_campaign(referee, setting=MARSH.setting).id
    path = f"{CAMPAIGNS}/{campaign}/adventures"
    marsh, plain = upload(referee, MARSH), upload(referee, PLAIN_MARSH)
    placed = [
        ok(referee.post(path, json={"adventure_id": adventure, "key": key} | extra), 201)["placed"]
        for adventure, key, extra in (
            (marsh, "own", {}),
            (marsh, "null", {"placement": None}),
            (plain, "sent", {"placement": PLACEMENT}),
            (plain, "none", {}),
        )
    ]
    assert placed == [True, True, True, False]
    moved = ok(referee.patch(f"{path}/none", json={"placement": PLACEMENT, "published": True}))
    assert (moved["placed"], moved["published"]) == (True, True)
    document = load_campaign(campaigns_of(referee).document(principal_of(referee), campaign))
    assert [entry.placement for entry in document.adventures] == [MARSH.placement] * 4
    # The campaign has a copy.
    ok(referee.delete(f"/v1/adventures/{marsh}"), 204)
    assert keys(adventures_of(referee, campaign)) == ["own", "null", "sent", "none"]


def test_a_key_has_1_to_40_lowercase_characters(referee: TestClient) -> None:
    campaign = a_campaign(referee).id
    path = f"{CAMPAIGNS}/{campaign}/adventures"
    for key in ("b", "7-barrows_2", "b" * 40):
        assert ok(referee.post(path, json={"adventure_id": BARROW_ID, "key": key}), 201)["key"] == key
    for key in ("", "b" * 41, "Barrow", "-barrow", "_barrow", "the barrow", "b\n", "barr\u00f6w", "@barrow", None):
        problem(referee.post(path, json={"adventure_id": BARROW_ID, "key": key}), 422, "validation_error")
    # A malformed key in a path is a key that the campaign doesn't have.
    for key in ("Barrow", "@barrow", "nothing"):
        missing = problem(referee.patch(f"{path}/{key}", json={"published": True}), 404, "not_found")
        assert (missing["resource"], missing["id"]) == ("adventure", key)
    assert adventures_of(referee, campaign)["total"] == 3


def test_each_reason_that_a_campaign_refuses_an_adventure(
    referee: TestClient, keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    assert MARSH.setting is not None
    plain = a_campaign(referee).id
    add(referee, plain)
    green = a_campaign(referee, setting=MARSH.setting.model_copy(update={"name": "The Green Marsh"})).id
    marsh = upload(referee, MARSH)
    before = [info_of(referee, plain), info_of(referee, green)]
    path = f"{CAMPAIGNS}/{plain}/adventures"
    more = {"adventure_id": BARROW_ID, "key": "more"}
    conflict(referee.post(path, json=more | {"key": "barrow"}), "key_taken")
    conflict(referee.post(path, json=more | {"adventure_id": marsh}), "no_map")
    conflict(referee.post(path, json=more | {"placement": PLACEMENT}), "no_map")
    conflict(referee.patch(f"{path}/barrow", json={"placement": PLACEMENT, "published": False}), "no_map")
    other_map = {"adventure_id": marsh, "key": "marsh"}
    conflict(referee.post(f"{CAMPAIGNS}/{green}/adventures", json=other_map), "other_map")
    with mock.patch("bxapi.campaign_manager.MAX_CAMPAIGN_ADVENTURES", 1):
        conflict(referee.post(path, json=more), "adventures_full")
    size = len(json.dumps(campaigns_of(referee).document(principal_of(referee), plain), separators=(",", ":")))
    small = make_client(keyed_settings.model_copy(update={"max_body_bytes": size + 100}), REFEREE_KEY)
    conflict(small.post(path, json=more), "document_full")
    assert [info_of(referee, plain), info_of(referee, green)] == before
    assert ok(referee.get(f"{CAMPAIGNS}/{plain}/adventures"))["items"][0]["published"] is True
    placed = ok(referee.post(f"{CAMPAIGNS}/{green}/adventures", json=other_map | {"placement": PLACEMENT}), 201)
    assert placed["placed"] is True


def test_a_placement_is_fixed_once_somebody_opened_the_adventure(player: TestClient, referee: TestClient) -> None:
    campaign = a_campaign(referee, setting=MARSH.setting).id
    add(referee, campaign, key="marsh", adventure=MARSH)
    path = f"{CAMPAIGNS}/{campaign}/adventures/marsh"
    ok(referee.patch(path, json={"placement": PLACEMENT}))
    opened = open_run(player, campaign, "marsh")
    # An abandoned run counts too.
    campaigns_of(player).abandon_run(principal_of(player), campaign, opened.run)
    before = info_of(referee, campaign)
    conflict(referee.patch(path, json={"placement": PLACEMENT, "published": False}), "already_opened")
    assert info_of(referee, campaign) == before
    assert ok(referee.patch(path, json={"published": False}))["published"] is False


def test_a_placement_that_osrlib_cannot_use_changes_nothing(referee: TestClient) -> None:
    campaign = a_campaign(referee, setting=MARSH.setting).id
    add(referee, campaign, key="marsh", adventure=MARSH)
    before = info_of(referee, campaign)
    path = f"{CAMPAIGNS}/{campaign}/adventures"
    plain = upload(referee, PLAIN_MARSH)

    def placing(placement: dict[str, Any]) -> list[Any]:
        return [
            referee.post(path, json={"adventure_id": plain, "key": "new", "placement": placement}),
            referee.patch(f"{path}/marsh", json={"placement": placement}),
        ]

    vault = PLACEMENT["dungeons"]["vault"]
    misspelled = PLACEMENT | {"dungeons": PLACEMENT["dungeons"] | {"vault": {"at": vault["at"], "chated": False}}}
    for response in placing(misspelled):
        refused = problem(response, 422, "content_invalid")
        assert "dungeons.vault.chated" in refused["detail"]
        assert [entry["loc"] for entry in refused["errors"]] == [["dungeons", "vault", "chated"]]
    for unusable in (
        PLACEMENT | {"town": "nowhere"},
        PLACEMENT | {"dungeons": PLACEMENT["dungeons"] | {"vault": {"at": "0909"}}},
    ):
        for response in placing(unusable):
            problem(response, 422, "content_invalid")
    for response in placing(PLACEMENT | {"dungeons": {"vault": {"at": "north"}}}):
        problem(response, 422, "validation_error")
    for body in ({}, {"placement": None}, {"published": None}, {"expected_revision": 1}, {"publish": True}):
        problem(referee.patch(f"{path}/marsh", json=body), 422, "validation_error")

    # The field can be in the placement that the adventure includes, whose upload only reported it.
    document: Any = adventure_document(MARSH)
    document["payload"]["placement"] = misspelled
    stored = upload(referee, document)
    refused = problem(referee.post(path, json={"adventure_id": stored, "key": "new"}), 422, "content_invalid")
    assert "Upload a corrected adventure" in refused["detail"]
    missing = problem(referee.post(path, json={"adventure_id": "adv_none", "key": "new"}), 404, "not_found")
    assert (missing["resource"], missing["id"]) == ("adventure", "adv_none")
    assert info_of(referee, campaign) == before


def test_a_large_placement_fits_in_the_body_and_a_large_name_does_not(referee: TestClient) -> None:
    campaign = a_campaign(referee, setting=MARSH.setting).id
    path = f"{CAMPAIGNS}/{campaign}"
    marsh = upload(referee, PLAIN_MARSH)
    size = 70_000
    body = json.dumps({"adventure_id": marsh, "key": "marsh", "placement": PLACEMENT}).encode()
    ok(referee.post(f"{path}/adventures", headers=JSON, content=body.ljust(size)), 201)
    change = json.dumps({"placement": PLACEMENT}).encode()
    ok(referee.patch(f"{path}/adventures/marsh", headers=JSON, content=change.ljust(size)))
    renamed = referee.patch(path, headers=JSON, content=b'{"name": "Other"}'.ljust(size))
    problem(renamed, 413, "content_too_large")


# Storage


def test_a_client_at_its_limit_renames_and_deletes_and_adds_nothing(
    keyed_settings: Settings, make_client: Callable[..., TestClient], player: TestClient, referee: TestClient
) -> None:
    party = store_characters(referee)
    campaign = a_campaign(player).id
    add(referee, campaign)
    before = everything(player, referee, campaign)
    # The client already stores more than this.
    full = make_client(keyed_settings.model_copy(update={"max_client_bytes": 1}), REFEREE_KEY)
    path = f"{CAMPAIGNS}/{campaign}"
    for response in (
        full.post(CAMPAIGNS, json={"name": NAME, "character_ids": party}),
        full.post(f"{path}/adventures", json={"adventure_id": BARROW_ID, "key": "more"}),
        full.patch(f"{path}/adventures/barrow", json={"published": False}),
    ):
        problem(response, 507, "storage_full")
    assert everything(player, referee, campaign) == before
    assert ok(player.get(CAMPAIGNS))["total"] == 1

    longer = "A Much Longer Name for the Same Old Road"
    changed = ok(full.patch(path, json={"name": longer, "ruleset": {"combat_mode": "tactical"}}))
    assert (changed["name"], changed["ruleset"]["combat_mode"]) == (longer, "tactical")
    ok(full.get(f"{path}/view"))
    ok(full.delete(path), 204)


def test_only_the_views_link_the_license(referee: TestClient) -> None:
    campaign = a_campaign(referee).id
    path = f"{CAMPAIGNS}/{campaign}"
    for where, linked in (("/view", True), ("/referee-view", True), ("", False), ("/adventures", False)):
        response = referee.get(path + where)
        ok(response)
        assert ("link" in response.headers) == linked, where
