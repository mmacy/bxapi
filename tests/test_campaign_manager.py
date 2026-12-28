"""The campaign manager against a real database file: each step of a change, and each race that it decides."""

import json
import logging
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, AdventurePlacement, SitePlacement
from osrlib.crawl.campaign import Campaign
from osrlib.crawl.commands import (
    AddJournalEntry,
    CarryOn,
    Command,
    DamageMember,
    LeaveAdventure,
    LeaveBehind,
    SetOut,
    Travel,
)
from osrlib.crawl.party import Party
from osrlib.crawl.region import HexDirection
from osrlib.errors import ContentValidationError
from osrlib.persistence import load_campaign, load_game, load_party_state, save_campaign
from pydantic import TypeAdapter, ValidationError

from bxapi.adventures import adventure_document
from bxapi.auth import Principal
from bxapi.campaign_manager import CampaignManager, OpenedCampaignRun, party_state_document
from bxapi.campaign_models import CampaignAdventureInfo, CampaignInfo
from bxapi.db import Database, SessionRow, StorageFull
from bxapi.errors import ApiError
from bxapi.maps import SentPlacement, campaign_setting
from bxapi.pagination import PageParams
from bxapi.session_manager import SessionManager, session_fields
from bxapi.settings import Role

from .support import campaigns as support
from .support.adventures import BARROW, BARROW_ID, MARSH
from .support.characters import roll_characters
from .support.sessions import ok

REFEREE = Principal(client="game", role=Role.REFEREE)
PLAYER = Principal(client="game", role=Role.PLAYER)
OTHER = Principal(client="other", role=Role.REFEREE)
SEED = 4242
TACTICAL = Ruleset.model_validate({"combat_mode": "tactical"})
ROOM = 8 * 1024 * 1024
FIRST_PAGE = PageParams(limit=50, offset=0)
LEAVE = LeaveAdventure()
NOTE = AddJournalEntry(text="We heard a bell.")
KILL_ALL = [DamageMember(character_id=f"character-000{number}", amount=500) for number in (1, 2)]


@dataclass
class Server:
    """What one server process has: a connection to the database file, and its two managers."""

    db: Database
    sessions: SessionManager
    campaigns: CampaignManager

    def campaign(self, *keys: str, published: bool = True, **fields: Any) -> str:
        """Create a campaign with the barrow under each key, and return its id."""
        values: dict[str, Any] = {"name": "The Salt Road", "party": a_party(), "ruleset": None, "setting": None}
        info = self.campaigns.create(REFEREE, **values | fields)
        for key in keys:
            self.add(info.id, key, published=published)
        return info.id

    def add(
        self,
        campaign_id: str,
        key: str = "barrow",
        *,
        adventure: Adventure | dict[str, Any] | None = None,
        placement: AdventurePlacement | None = None,
        published: bool = True,
    ) -> CampaignAdventureInfo:
        """Add the built-in barrow, or an adventure or an adventure document that's stored first."""
        adventure_id = BARROW_ID
        if adventure is not None:
            document = adventure_document(adventure) if isinstance(adventure, Adventure) else adventure
            adventure_id = self.db.insert_adventure("game", name="Stored", info={}, document=document).id
        return self.campaigns.add_adventure(
            REFEREE,
            campaign_id,
            adventure_id=adventure_id,
            key=key,
            placement=None if placement is None else SentPlacement(placement),
            published=published,
        )

    def open(
        self, campaign_id: str, key: str = "barrow", caller: Principal = REFEREE, **fields: Any
    ) -> OpenedCampaignRun:
        return self.campaigns.open_run(caller, campaign_id, key=key, name=None, seed=SEED, **fields)

    def close(self, campaign_id: str, opened: OpenedCampaignRun, caller: Principal = REFEREE) -> CampaignInfo:
        return self.campaigns.close_run(caller, campaign_id, opened.run, session_id=opened.session.id)

    def play(self, session_id: str, *commands: Command) -> None:
        for command in commands:
            result = self.sessions.execute("game", session_id, command).result
            assert result.accepted, result.rejections

    def standalone(self, *commands: Command, adventure: Adventure = BARROW, **fields: Any) -> str:
        """Start a session that belongs to no campaign, execute commands in it, and return its id."""
        values: dict[str, Any] = {"name": None, "adventure_id": BARROW_ID, "seed": SEED, "ruleset": None}
        row = self.sessions.start("game", adventure=adventure, party=a_party(), **values | fields)
        self.play(row.id, *commands)
        return row.id

    def restored(self, session_id: str, change: Callable[[dict[str, Any]], None] | None = None) -> str:
        """Store a copy of a session as another session of the same run, and return its id.

        `change` edits the copy's document first, as somebody can edit a save outside the server.
        """
        row = self.db.get_session_with_document("game", session_id)
        assert row is not None
        document = json.loads(json.dumps(row.document))
        if change is not None:
            change(document)
        fields = session_fields(load_game(document), name=None, adventure_id=BARROW_ID)
        links = {"campaign_id": row.campaign_id, "campaign_run": row.campaign_run}
        return self.db.insert_session("game", **links, **fields).id

    def stored(self, campaign_id: str) -> Any:
        """Return everything that the database has for a campaign."""
        return self.db.get_campaign_with_document("game", campaign_id)

    def info(self, campaign_id: str) -> CampaignInfo:
        return self.campaigns.info(REFEREE, campaign_id)


@pytest.fixture
def serve(tmp_path: Path) -> Iterator[Callable[..., Server]]:
    """Start server processes, as far as a campaign can tell, that share one database file."""
    opened: list[Database] = []

    def _serve(*, max_client_bytes: int = 0, max_document_bytes: int = ROOM, **options: Any) -> Server:
        db = Database(str(tmp_path / "campaigns.db"), max_client_bytes=max_client_bytes)
        opened.append(db)
        sessions = SessionManager(db, cache_size=8, lock_timeout=options.get("lock_timeout", 5.0))
        campaigns = CampaignManager(db, sessions, max_document_bytes=max_document_bytes, **options)
        return Server(db, sessions, campaigns)

    yield _serve
    for db in opened:
        db.close()


@pytest.fixture
def server(serve: Callable[..., Server]) -> Server:
    return serve()


def a_party() -> Party:
    return Party(members=roll_characters())


def refused(call: Callable[[], object], status: int, code: str, reason: str | None = None) -> ApiError:
    """Call a function that has to raise an `ApiError`, and return the error."""
    with pytest.raises(ApiError) as caught:
        call()
    error = caught.value
    assert (error.status, error.code) == (status, code), error
    assert error.problem().reason == reason
    return error


def codes(error: ApiError) -> list[str]:
    return [rejection.code for rejection in error.problem().rejections or []]


# Creating


def test_a_new_campaign_has_one_id_and_an_info_that_matches_its_document(server: Server) -> None:
    ruleset = TACTICAL
    info = server.campaigns.create(PLAYER, name="The Salt Road", party=a_party(), ruleset=ruleset, setting=None)
    assert info.id.startswith("cmp_") and info.id == info.document_id
    assert (info.name, info.revision, info.ruleset) == ("The Salt Road", 0, ruleset)
    assert (info.setting, info.open_run, info.last_run, info.run_count, info.over) == (None, None, None, 0, False)
    assert info.created_at == info.updated_at
    campaign = load_campaign(server.campaigns.document(REFEREE, info.id))
    assert (campaign.id, campaign.name, campaign.ruleset) == (info.id, info.name, ruleset)
    assert server.info(info.id) == info


def test_a_campaign_with_a_map_shows_the_map(server: Server) -> None:
    info = server.info(server.campaign(setting=MARSH.setting))
    assert info.setting is not None
    assert info.setting.model_dump() == {"name": "The Grey Marsh", "width": 7, "height": 7}


def test_a_party_with_a_history_starts_a_campaign_with_what_it_has(server: Server) -> None:
    party = support.played_party(support.GRANT_CURSED_SWORD)
    campaign_id = server.campaign("barrow", party=party)
    document = json.dumps(server.campaigns.document(REFEREE, campaign_id))
    assert "sword_minus_1_cursed" in document
    assert "cursed" not in server.campaigns.view(PLAYER, campaign_id, Visibility.PLAYER).model_dump_json()
    assert server.close(campaign_id, _left(server, server.open(campaign_id))).run_count == 1


def test_a_party_that_osrlib_refuses_starts_no_campaign(server: Server) -> None:
    session_id = server.standalone(*KILL_ALL)
    fallen = load_party_state(server.sessions.read("game", session_id, party_state_document))
    error = refused(lambda: server.campaign(party=fallen), 422, "party_invalid")
    assert codes(error) == ["session.start.party_fallen"]
    assert server.campaigns.list_campaigns(REFEREE, FIRST_PAGE).total == 0


def test_a_party_whose_clock_the_server_cannot_store_starts_no_campaign(server: Server) -> None:
    party = support.played_party()
    party.clock.rounds = 2**63
    refused(lambda: server.campaign(party=party), 422, "content_invalid")


def test_a_client_at_its_limit_starts_no_campaign(serve: Callable[..., Server]) -> None:
    server = serve(max_client_bytes=1)
    server.db.insert_setting("game", name="Full", info={}, document={"schema_version": 1, "engine_version": "3"})
    with pytest.raises(StorageFull):
        server.campaign()


# Reading


def test_a_client_finds_only_its_own_campaigns(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    manager = server.campaigns
    assert manager.list_campaigns(OTHER, FIRST_PAGE).total == 0
    calls: list[Callable[[], object]] = [
        lambda: manager.info(OTHER, campaign_id),
        lambda: manager.document(OTHER, campaign_id),
        lambda: manager.view(OTHER, campaign_id, Visibility.REFEREE),
        lambda: manager.list_adventures(OTHER, campaign_id, FIRST_PAGE),
        lambda: manager.update(OTHER, campaign_id, name="Mine"),
        lambda: manager.delete(OTHER, campaign_id),
        lambda: manager.update_adventure(OTHER, campaign_id, "barrow", published=False),
        lambda: server.open(campaign_id, caller=OTHER),
        lambda: manager.close_run(OTHER, campaign_id, 1, session_id="ses_none"),
        lambda: manager.abandon_run(OTHER, campaign_id, 1),
        lambda: manager.attach_session(OTHER, campaign_id, 1, session_id="ses_none"),
    ]
    for call in calls:
        error = refused(call, 404, "not_found")
        assert (error.problem().resource, error.problem().id) == ("campaign", campaign_id)
    assert server.info(campaign_id).revision == 1


def test_campaigns_are_listed_newest_first_and_without_their_documents(server: Server) -> None:
    ids = [server.campaign(name=name) for name in ("First", "Second", "Third")]
    page = server.campaigns.list_campaigns(PLAYER, PageParams(limit=2, offset=0))
    assert ([info.id for info in page.items], page.total) == ([ids[2], ids[1]], 3)


def test_a_view_leaves_out_what_the_visibility_says(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    for visibility in Visibility:
        expected = load_campaign(server.campaigns.document(REFEREE, campaign_id)).view(visibility)
        assert server.campaigns.view(REFEREE, campaign_id, visibility) == expected
    # Nobody has opened the adventure, so osrlib keeps it from the players.
    assert "Barrow" not in server.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER).model_dump_json()


def test_a_player_lists_the_published_adventures_and_the_ones_that_were_opened(server: Server) -> None:
    campaign_id = server.campaign("hidden", "played", published=False)
    server.add(campaign_id, "shown")
    server.campaigns.abandon_run(REFEREE, campaign_id, server.open(campaign_id, "played").run)
    listed = server.campaigns.list_adventures(PLAYER, campaign_id, FIRST_PAGE)
    assert ([(info.key, info.opened, info.published) for info in listed.items], listed.total) == (
        [("played", True, False), ("shown", False, True)],
        2,
    )
    everything = server.campaigns.list_adventures(REFEREE, campaign_id, PageParams(limit=1, offset=0))
    assert ([info.key for info in everything.items], everything.total) == (["hidden"], 3)


def test_a_campaign_that_osrlib_cannot_load_can_still_be_read_and_deleted(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    campaign_id = server.campaign("barrow")
    row = server.stored(campaign_id)
    broken = row.document | {"payload": {"secret": "the crypt"}}
    fields: Any = {"name": row.name, "info": row.info, "links": row.links, "document": broken}
    server.db.update_campaign("game", campaign_id, expected_revision=1, needs_room=False, **fields)
    with caplog.at_level(logging.ERROR, logger="bxapi"):
        for call in (
            lambda: server.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER),
            lambda: server.campaigns.list_adventures(REFEREE, campaign_id, FIRST_PAGE),
            lambda: server.campaigns.update(REFEREE, campaign_id, name="Other"),
        ):
            error = refused(call, 500, "campaign_unreadable")
            assert "crypt" not in error.problem().model_dump_json()
    assert campaign_id in caplog.text
    assert server.info(campaign_id).name == "The Salt Road"
    assert server.campaigns.document(REFEREE, campaign_id) == broken
    server.campaigns.delete(REFEREE, campaign_id)
    refused(lambda: server.info(campaign_id), 404, "not_found")


# Name, ruleset, and the adventures


def test_a_change_of_name_and_ruleset_raises_the_revision_and_reaches_the_document(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    ruleset = TACTICAL
    info = server.campaigns.update(REFEREE, campaign_id, name="The Long Road", ruleset=ruleset, expected_revision=1)
    assert (info.name, info.ruleset, info.revision) == ("The Long Road", ruleset, 2)
    campaign = load_campaign(server.campaigns.document(REFEREE, campaign_id))
    assert (campaign.name, campaign.ruleset) == ("The Long Road", ruleset)
    error = refused(
        lambda: server.campaigns.update(REFEREE, campaign_id, name="Late", expected_revision=1),
        409,
        "revision_conflict",
    )
    assert error.problem().revision == 2
    assert server.info(campaign_id) == info


def test_an_open_run_keeps_the_ruleset_and_not_the_name(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    server.open(campaign_id)
    before = server.stored(campaign_id)
    refused(
        lambda: server.campaigns.update(REFEREE, campaign_id, name="New", ruleset=Ruleset()),
        409,
        "campaign_conflict",
        "run_open",
    )
    assert server.stored(campaign_id) == before
    assert server.campaigns.update(PLAYER, campaign_id, name="New").name == "New"


def test_an_adventure_is_added_to_the_campaign_with_its_source(server: Server) -> None:
    campaign_id = server.campaign()
    info = server.add(campaign_id, "barrow", published=False)
    assert info.model_dump() == {
        "key": "barrow",
        "name": BARROW.name,
        "adventure_id": BARROW_ID,
        "placed": False,
        "opened": False,
        "published": False,
    }
    assert load_campaign(server.campaigns.document(REFEREE, campaign_id)).adventures[0].adventure == BARROW
    assert server.campaigns.update_adventure(REFEREE, campaign_id, "barrow", published=True).published
    assert server.info(campaign_id).revision == 2


def test_each_reason_for_not_adding_an_adventure(serve: Callable[..., Server]) -> None:
    server = serve()
    placement = MARSH.placement
    assert placement is not None and MARSH.setting is not None
    plain = server.campaign("barrow")
    before = server.stored(plain)
    refused(lambda: server.add(plain, "barrow"), 409, "campaign_conflict", "key_taken")
    refused(lambda: server.add(plain, "marsh", adventure=MARSH), 409, "campaign_conflict", "no_map")
    refused(lambda: server.add(plain, "placed", placement=placement), 409, "campaign_conflict", "no_map")
    with mock.patch("bxapi.campaign_manager.MAX_CAMPAIGN_ADVENTURES", 1):
        refused(lambda: server.add(plain, "more"), 409, "campaign_conflict", "adventures_full")
    small = serve(max_document_bytes=len(json.dumps(before.document, separators=(",", ":"))) + 100)
    refused(lambda: small.add(plain, "more"), 409, "campaign_conflict", "document_full")
    assert server.stored(plain) == before

    other_map = MARSH.setting.model_copy(update={"name": "The Green Marsh"})
    mapped = server.campaign(setting=other_map)
    refused(lambda: server.add(mapped, "marsh", adventure=MARSH), 409, "campaign_conflict", "other_map")
    assert server.add(mapped, "marsh", adventure=MARSH, placement=placement).placed


def test_a_key_that_the_party_reserves_is_taken(server: Server) -> None:
    # The unfinished barrow still needs its idol, and osrlib records that under a key that it makes from the name.
    party = support.played_party()
    (reserved,) = party.needed
    campaign_id = server.campaign(party=party)
    refused(lambda: server.add(campaign_id, reserved), 409, "campaign_conflict", "key_taken")
    assert server.add(server.campaign(), reserved).key == reserved


def test_a_placement_changes_until_the_adventure_is_opened(server: Server) -> None:
    campaign_id = server.campaign(setting=MARSH.setting)
    plain = MARSH.model_copy(update={"setting": None, "placement": None})
    assert not server.add(campaign_id, "marsh", adventure=plain).placed
    error = refused(lambda: server.open(campaign_id, "marsh"), 409, "campaign_refused")
    assert codes(error)

    placement = MARSH.placement
    assert placement is not None
    place = server.campaigns.update_adventure
    off_the_map = placement.model_copy(
        update={"dungeons": dict(placement.dungeons) | {"hall": SitePlacement(at="0909")}}
    )
    refused(lambda: place(REFEREE, campaign_id, "marsh", placement=SentPlacement(off_the_map)), 422, "content_invalid")
    assert server.info(campaign_id).revision == 1
    assert place(REFEREE, campaign_id, "marsh", placement=SentPlacement(placement), expected_revision=1).placed
    refused(
        lambda: place(REFEREE, campaign_id, "marsh", published=False, expected_revision=1), 409, "revision_conflict"
    )
    server.open(campaign_id, "marsh")
    refused(
        lambda: place(REFEREE, campaign_id, "marsh", placement=SentPlacement(placement)),
        409,
        "campaign_conflict",
        "already_opened",
    )
    assert not place(REFEREE, campaign_id, "marsh", published=False).published
    missing = refused(lambda: place(REFEREE, campaign_id, "vault", published=True), 404, "not_found")
    assert (missing.problem().resource, missing.problem().id) == ("adventure", "vault")


def _misspelled(placement: dict[str, Any]) -> dict[str, Any]:
    """Misspell the field that keeps the marsh's vault off the players' map."""
    placement["dungeons"]["vault"]["chated"] = placement["dungeons"]["vault"].pop("charted")
    return placement


def test_a_misspelled_field_enters_no_campaign_wherever_the_placement_comes_from(server: Server) -> None:
    placement = MARSH.placement
    assert placement is not None
    campaign_id = server.campaign(setting=MARSH.setting)
    server.add(campaign_id, "placed", adventure=MARSH)
    before = server.stored(campaign_id)

    # In the request.
    sent = TypeAdapter(SentPlacement).validate_python(_misspelled(placement.model_dump(mode="json")))
    for call in (
        lambda: server.campaigns.update_adventure(REFEREE, campaign_id, "placed", placement=sent),
        lambda: server.campaigns.add_adventure(
            REFEREE, campaign_id, adventure_id=BARROW_ID, key="new", placement=sent, published=True
        ),
    ):
        assert "dungeons.vault.chated" in refused(call, 422, "content_invalid").problem().detail

    # In a stored adventure, whose upload only reported it.
    document: Any = adventure_document(MARSH)
    _misspelled(document["payload"]["placement"])
    error = refused(lambda: server.add(campaign_id, "stored", adventure=document), 422, "content_invalid").problem()
    assert "dungeons.vault.chated" in error.detail and "Upload a corrected adventure" in error.detail
    assert server.stored(campaign_id) == before
    # osrlib doesn't use the adventure's own placement when the request has one, or on another map.
    assert server.add(campaign_id, "stored", adventure=document, placement=placement).placed
    refused(lambda: server.add(server.campaign(), "m", adventure=document), 409, "campaign_conflict", "no_map")

    # In a campaign document.
    exported = _exported(server, campaign_id)
    _misspelled(exported["payload"]["adventures"][1]["placement"])
    error = refused(lambda: server.campaigns.import_document(REFEREE, exported), 422, "content_invalid").problem()
    assert error.errors is not None
    assert [entry.loc for entry in error.errors] == [["adventures", 1, "placement", "dungeons", "vault", "chated"]]
    assert "adventures[1].placement.dungeons.vault.chated" in error.detail
    assert server.campaigns.list_campaigns(REFEREE, FIRST_PAGE).total == 2


def test_a_misspelled_field_in_a_setting_is_refused_only_in_an_import(server: Server) -> None:
    campaign_id = server.campaign(setting=MARSH.setting)
    server.add(campaign_id, "marsh", adventure=MARSH)
    exported = _exported(server, campaign_id)
    assert server.campaigns.import_document(REFEREE, exported).document_id == campaign_id
    exported["payload"]["setting"]["towns"][0]["chated"] = False
    exported["payload"]["adventures"][0]["placement"]["guide_when"] = []
    error = refused(lambda: server.campaigns.import_document(REFEREE, exported), 422, "content_invalid").problem()
    assert error.errors is not None
    assert [entry.loc for entry in error.errors] == [
        ["setting", "towns", 0, "chated"],
        ["adventures", 0, "placement", "guide_when"],
    ]
    assert "setting.towns[0].chated" in error.detail
    assert server.campaigns.list_campaigns(REFEREE, FIRST_PAGE).total == 2

    # An upload reported the field in a stored setting and in a map that an adventure includes.
    document: Any = adventure_document(MARSH)
    document["payload"]["setting"]["towns"][0]["chated"] = False
    setting_document = {**document, "kind": "setting", "payload": document["payload"]["setting"]}
    stored = server.db.insert_setting("game", name="Marsh", info={}, document=setting_document)
    adventure = server.db.insert_adventure("game", name="Marsh", info={}, document=document)
    for source in (
        {"setting_id": stored.id, "map_adventure_id": None},
        {"setting_id": None, "map_adventure_id": adventure.id},
    ):
        mapped = server.campaign(setting=campaign_setting(server.db, REFEREE, **source))
        assert server.add(mapped, "marsh", adventure=document).placed


def test_a_missing_adventure_is_not_added(server: Server) -> None:
    campaign_id = server.campaign()
    error = refused(
        lambda: server.campaigns.add_adventure(
            REFEREE, campaign_id, adventure_id="adv_none", key="new", placement=None, published=True
        ),
        404,
        "not_found",
    )
    assert (error.problem().resource, error.problem().id) == ("adventure", "adv_none")


def test_a_placement_needs_a_map(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    placement = SentPlacement(AdventurePlacement(town="alder"))
    refused(
        lambda: server.campaigns.update_adventure(REFEREE, campaign_id, "barrow", placement=placement),
        409,
        "campaign_conflict",
        "no_map",
    )


# Runs


def _left(server: Server, opened: OpenedCampaignRun) -> OpenedCampaignRun:
    server.play(opened.session.id, LEAVE)
    return opened


def test_a_run_is_opened_played_and_closed(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    opened = server.open(campaign_id, caller=PLAYER)
    session = opened.session
    assert (session.campaign_id, session.campaign_run, session.adventure_id) == (campaign_id, 1, BARROW_ID)
    assert (session.name, session.revision) == (BARROW.name, 0)
    assert opened.campaign.open_run is not None
    expected = {"number": 1, "key": "barrow", "outcome": None, "session_id": session.id}
    assert opened.campaign.open_run.model_dump() == expected
    assert server.info(campaign_id) == opened.campaign
    # The commands need no second load of the session.
    with mock.patch.object(server.db, "get_session_with_document", side_effect=AssertionError("loaded again")):
        server.play(session.id, NOTE)

    refused_close = refused(lambda: server.close(campaign_id, opened), 409, "campaign_refused")
    assert codes(refused_close) == ["session.hand_off.still_playing"]
    closed = server.close(campaign_id, _left(server, opened), PLAYER)
    assert (closed.open_run, closed.run_count, closed.revision) == (None, 1, 3)
    assert closed.last_run is not None
    assert closed.last_run.model_dump() == expected | {"outcome": "left"}
    links = server.stored(campaign_id).links["runs"]["1"]
    assert links == {"opened_by": session.id, "closed_by": session.id, "closed_revision": 2}


def test_a_closed_run_gives_the_campaign_the_party_of_the_game(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    opened = server.open(campaign_id)
    server.play(opened.session.id, support.GRANT_CURSED_SWORD, LEAVE)
    before = server.campaigns.document(REFEREE, campaign_id)
    server.close(campaign_id, opened)
    assert "sword_minus_1_cursed" not in json.dumps(before)
    assert "sword_minus_1_cursed" in json.dumps(server.campaigns.document(REFEREE, campaign_id))


def test_a_player_opens_only_what_a_player_can_list(server: Server) -> None:
    campaign_id = server.campaign("barrow", published=False)
    hidden = refused(lambda: server.open(campaign_id, caller=PLAYER), 404, "not_found")
    unknown = refused(lambda: server.open(campaign_id, "nowhere", caller=PLAYER), 404, "not_found")
    assert hidden.problem().detail.replace("barrow", "nowhere") == unknown.problem().detail
    server.campaigns.abandon_run(PLAYER, campaign_id, server.open(campaign_id).run)
    assert server.open(campaign_id, caller=PLAYER).run == 2


def test_a_second_run_waits_for_the_first(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    server.open(campaign_id)
    before = server.stored(campaign_id)
    error = refused(lambda: server.open(campaign_id), 409, "campaign_refused")
    assert codes(error) == ["campaign.run.open"]
    assert server.stored(campaign_id) == before


def test_a_repeated_close_returns_the_campaign_as_it_is_now(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    first = _left(server, server.open(campaign_id))
    server.close(campaign_id, first)
    second = server.open(campaign_id)
    server.db.delete_session("game", first.session.id)
    assert server.close(campaign_id, first) == second.campaign == server.info(campaign_id)


def test_a_session_closes_only_the_run_that_it_is_a_game_of(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    first = _left(server, server.open(campaign_id))
    twin = server.restored(first.session.id)
    server.close(campaign_id, first)
    close = server.campaigns.close_run
    refused(lambda: close(REFEREE, campaign_id, 1, session_id=twin), 409, "campaign_conflict", "run_not_open")
    refused(lambda: close(REFEREE, campaign_id, 7, session_id=twin), 409, "campaign_conflict", "run_not_open")
    second = server.open(campaign_id)
    refused(lambda: close(REFEREE, campaign_id, 2, session_id=twin), 409, "campaign_conflict", "other_session")
    standalone = server.standalone(LEAVE)
    refused(lambda: close(REFEREE, campaign_id, 2, session_id=standalone), 409, "campaign_conflict", "other_session")
    missing = refused(lambda: close(REFEREE, campaign_id, 2, session_id="ses_gone"), 404, "not_found")
    assert missing.problem().resource == "session"
    assert server.info(campaign_id) == second.campaign


def test_either_session_of_a_run_can_close_it(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    opened = _left(server, server.open(campaign_id))
    twin = server.restored(opened.session.id)
    info = server.campaigns.close_run(REFEREE, campaign_id, 1, session_id=twin)
    assert info.last_run is not None and info.last_run.session_id == twin
    refused(lambda: server.close(campaign_id, opened), 409, "campaign_conflict", "run_not_open")


def test_an_abandoned_run_leaves_the_party_as_it_was(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    party = server.campaigns.document(REFEREE, campaign_id)["payload"]["party_state"]
    opened = server.open(campaign_id)
    server.play(opened.session.id, support.GRANT_CURSED_SWORD, LEAVE)
    info = server.campaigns.abandon_run(PLAYER, campaign_id, 1)
    assert info.open_run is None and info.last_run is not None
    assert (info.last_run.outcome, info.last_run.session_id) == ("abandoned", None)
    assert server.campaigns.document(REFEREE, campaign_id)["payload"]["party_state"] == party
    refused(lambda: server.close(campaign_id, opened), 409, "campaign_conflict", "run_not_open")

    server.open(campaign_id)
    again = server.campaigns.abandon_run(PLAYER, campaign_id, 1)
    assert again == server.info(campaign_id) and again.open_run is not None and again.open_run.number == 2


def test_a_late_abandon_names_a_run_that_is_no_longer_open(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    server.close(campaign_id, _left(server, server.open(campaign_id)))
    opened = server.open(campaign_id)
    for run in (1, 9):
        refused(
            lambda run=run: server.campaigns.abandon_run(REFEREE, campaign_id, run),
            409,
            "campaign_conflict",
            "run_not_open",
        )
    assert server.info(campaign_id) == opened.campaign


def test_a_deleted_session_leaves_its_run_open_until_it_is_abandoned(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    opened = server.open(campaign_id)
    server.db.delete_session("game", opened.session.id)
    refused(lambda: server.close(campaign_id, opened), 404, "not_found")
    assert server.info(campaign_id).open_run is not None
    assert server.campaigns.abandon_run(REFEREE, campaign_id, 1).open_run is None


def test_a_fallen_party_carries_on_before_the_run_closes(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    opened = server.open(campaign_id)
    server.play(opened.session.id, LeaveBehind(character_id="character-0002"), KILL_ALL[0])
    error = refused(lambda: server.close(campaign_id, opened), 409, "campaign_refused")
    assert codes(error) == ["campaign.party.can_carry_on"]
    server.play(opened.session.id, CarryOn(character_ids=("character-0002",)))
    info = server.close(campaign_id, opened)
    assert info.last_run is not None and (info.last_run.outcome, info.over) == ("fallen", False)
    assert server.open(campaign_id).run == 2


def test_a_campaign_is_over_when_nobody_can_go_on(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    opened = server.open(campaign_id)
    server.play(opened.session.id, *KILL_ALL)
    info = server.close(campaign_id, opened)
    assert info.over and info.last_run is not None and info.last_run.outcome == "fallen"
    assert codes(refused(lambda: server.open(campaign_id), 409, "campaign_refused"))
    assert server.campaigns.view(PLAYER, campaign_id, Visibility.PLAYER)


# A change that osrlib can't read back


def test_a_game_that_was_edited_in_its_save_changes_nothing(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    campaign_id = server.campaign("barrow")
    opened = _left(server, server.open(campaign_id))

    def later(document: dict[str, Any]) -> None:
        document["payload"]["party_state"]["start_hour"] = 9

    edited = server.restored(opened.session.id, later)
    before = server.stored(campaign_id)
    with server.sessions.hold("game", edited) as held:
        assert load_campaign(before.document).check_close(held.game) == ()
    with caplog.at_level(logging.WARNING, logger="bxapi"):
        refused(
            lambda: server.campaigns.close_run(REFEREE, campaign_id, 1, session_id=edited),
            409,
            "campaign_conflict",
            "state_invalid",
        )
    assert campaign_id in caplog.text
    assert server.stored(campaign_id) == before
    with mock.patch.object(server.db, "get_campaign_with_document", side_effect=AssertionError("loaded again")):
        view = server.campaigns.view(REFEREE, campaign_id, Visibility.REFEREE)
    assert view == load_campaign(before.document).view(Visibility.REFEREE)
    info = server.close(campaign_id, opened)
    assert info.last_run is not None and info.last_run.session_id == opened.session.id


@pytest.mark.parametrize("loader", ["load_game", "load_campaign"])
def test_an_open_stores_nothing_if_either_document_cannot_be_read_back(server: Server, loader: str) -> None:
    campaign_id = server.campaign("barrow")
    before = server.stored(campaign_id)
    with mock.patch(f"bxapi.campaign_manager.{loader}", side_effect=ContentValidationError("the crypt")):
        error = refused(lambda: server.open(campaign_id), 409, "campaign_conflict", "state_invalid")
    assert "crypt" not in error.problem().model_dump_json()
    assert server.stored(campaign_id) == before
    assert server.db.list_sessions("game", limit=10, offset=0).total == 0
    assert server.open(campaign_id).run == 1


def _start(server: Server, caller: Principal) -> CampaignInfo:
    return server.campaigns.create(caller, name="Road", party=a_party(), ruleset=None, setting=None)


def test_a_party_that_osrlib_cannot_read_back_starts_no_campaign(server: Server) -> None:
    with mock.patch("bxapi.campaign_manager.load_campaign", side_effect=ContentValidationError("the crypt")):
        for caller, told in ((REFEREE, True), (PLAYER, False)):
            error = refused(lambda caller=caller: _start(server, caller), 422, "content_invalid")
            assert ("crypt" in error.problem().detail) is told
    assert server.campaigns.list_campaigns(REFEREE, FIRST_PAGE).total == 0


# Two at once


class Gate:
    """Hold a database method in one thread until the test lets it go on."""

    def __init__(self, db: Database, method: str) -> None:
        self.reached = threading.Event()
        self.released = threading.Event()
        self._real = getattr(db, method)
        self._patch = mock.patch.object(db, method, side_effect=self._wait)
        self.calls = 0

    def _wait(self, *args: Any, **fields: Any) -> Any:
        self.calls += 1
        self.reached.set()
        assert self.released.wait(10)
        return self._real(*args, **fields)

    def __enter__(self) -> Gate:
        self._patch.__enter__()
        return self

    def __exit__(self, *error: Any) -> None:
        self.released.set()
        self._patch.__exit__(*error)


def _outcome(call: Callable[[], object]) -> str:
    try:
        call()
    except ApiError as error:
        return error.code
    return "ok"


def test_the_second_of_two_opens_waits_and_then_finds_a_run_open(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    with ThreadPoolExecutor(2) as pool, Gate(server.db, "open_run") as gate:
        first = pool.submit(server.open, campaign_id)
        assert gate.reached.wait(10)
        second = pool.submit(_outcome, lambda: server.open(campaign_id))
        with pytest.raises(TimeoutError):
            second.result(0.1)
        gate.released.set()
        assert first.result(10).run == 1
        assert second.result(10) == "campaign_refused"
        assert gate.calls == 1
    assert server.info(campaign_id).run_count == 1


def test_a_change_waits_only_so_long_for_the_lock(serve: Callable[..., Server]) -> None:
    server, elsewhere = serve(lock_timeout=0.05), serve()
    campaign_id, other_id = server.campaign(), server.campaign()
    with ThreadPoolExecutor(1) as pool, Gate(server.db, "update_campaign") as gate:
        slow = pool.submit(_outcome, lambda: server.campaigns.update(REFEREE, campaign_id, name="Slow"))
        assert gate.reached.wait(10)
        refused(lambda: server.add(campaign_id), 409, "campaign_busy")
        refused(lambda: server.campaigns.delete(REFEREE, campaign_id), 409, "campaign_busy")
        # A read and another campaign don't wait.
        assert server.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER).name == "The Salt Road"
        server.campaigns.delete(REFEREE, other_id)
        elsewhere.campaigns.delete(REFEREE, campaign_id)
        refused(lambda: server.add(campaign_id), 404, "not_found")
        gate.released.set()
        assert slow.result(10) == "not_found"


def test_a_stale_copy_is_never_used(serve: Callable[..., Server]) -> None:
    here, there = serve(), serve()
    campaign_id = here.campaign("barrow")
    here.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER)
    there.campaigns.update(REFEREE, campaign_id, name="From There")
    assert here.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER).name == "From There"
    opened = there.open(campaign_id)
    assert _outcome(lambda: here.open(campaign_id)) == "campaign_refused"
    here.play(opened.session.id, LEAVE)
    assert here.close(campaign_id, opened).run_count == 1
    assert there.open(campaign_id).run == 2


def _just_before(server: Server, method: str, action: Callable[[], object]) -> Any:
    """Have another process act after a change was made and just before it's written."""
    real = getattr(server.db, method)

    def late(*args: Any, **fields: Any) -> Any:
        action()
        return real(*args, **fields)

    return mock.patch.object(server.db, method, side_effect=late)


def test_the_slower_of_two_processes_changes_nothing(serve: Callable[..., Server]) -> None:
    here, there = serve(), serve()
    campaign_id = here.campaign("barrow")
    with _just_before(here, "update_campaign", lambda: there.campaigns.update(REFEREE, campaign_id, name="Theirs")):
        refused(lambda: here.campaigns.update(REFEREE, campaign_id, name="Ours"), 409, "campaign_busy")
    assert here.info(campaign_id).name == "Theirs"
    with _just_before(here, "open_run", lambda: there.open(campaign_id)):
        refused(lambda: here.open(campaign_id), 409, "campaign_busy")
    assert here.db.list_sessions("game", limit=10, offset=0).total == 1
    assert here.info(campaign_id).run_count == 1
    with _just_before(here, "update_campaign", lambda: there.campaigns.delete(REFEREE, campaign_id)):
        refused(lambda: here.campaigns.update(REFEREE, campaign_id, name="Ours"), 404, "not_found")


def test_a_close_takes_the_party_only_as_the_stored_session_has_it(serve: Callable[..., Server]) -> None:
    here, there = serve(), serve()
    campaign_id = here.campaign("barrow")
    opened = here.open(campaign_id)
    here.play(opened.session.id, LEAVE)
    before = here.stored(campaign_id)
    with _just_before(here, "close_run", lambda: there.play(opened.session.id, NOTE)):
        error = refused(lambda: here.close(campaign_id, opened), 409, "session_busy")
    assert error.problem().revision == 2
    assert here.stored(campaign_id) == before
    with _just_before(here, "close_run", lambda: there.db.delete_session("game", opened.session.id)):
        refused(lambda: here.close(campaign_id, opened), 404, "not_found")
    assert here.stored(campaign_id) == before


def test_the_slower_of_two_closes_hears_that_the_run_has_ended(serve: Callable[..., Server]) -> None:
    here, there = serve(), serve()
    campaign_id = here.campaign("barrow", "second", "third")
    opened = _left(here, here.open(campaign_id))
    twin = here.restored(opened.session.id)
    with _just_before(here, "close_run", lambda: there.close(campaign_id, opened)):
        refused(
            lambda: here.campaigns.close_run(REFEREE, campaign_id, 1, session_id=twin),
            409,
            "campaign_conflict",
            "run_not_open",
        )
    last_run = here.info(campaign_id).last_run
    assert last_run is not None and last_run.session_id == opened.session.id

    # The same session closed by both, after which the other process opens another run.
    second = _left(here, here.open(campaign_id, "second"))

    def close_and_go_on() -> None:
        there.close(campaign_id, second)
        there.open(campaign_id, "third")

    with _just_before(here, "close_run", close_and_go_on):
        assert here.close(campaign_id, second) == there.info(campaign_id)
    assert here.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER).run_open


def test_a_close_is_sent_again_after_an_unrelated_change(serve: Callable[..., Server]) -> None:
    here, there = serve(), serve()
    campaign_id = here.campaign("barrow")
    opened = _left(here, here.open(campaign_id))
    with _just_before(here, "close_run", lambda: there.campaigns.update(REFEREE, campaign_id, name="Theirs")):
        refused(lambda: here.close(campaign_id, opened), 409, "campaign_busy")
    assert here.close(campaign_id, opened).name == "Theirs"


@pytest.mark.parametrize("step", ["find_session_campaign", "get_session", "attach_session"])
def test_two_processes_attach_the_same_session_at_once(serve: Callable[..., Server], step: str) -> None:
    here, there = serve(), serve()
    info, session_id = _imported_run(here)

    def attach(server: Server) -> SessionRow:
        return server.campaigns.attach_session(REFEREE, info.id, 1, session_id=session_id)

    with _just_before(here, step, lambda: attach(there)):
        assert attach(here).campaign_id == info.id


def test_a_close_waits_for_a_command_in_the_session(serve: Callable[..., Server]) -> None:
    server = serve(lock_timeout=0.05)
    campaign_id = server.campaign("barrow")
    opened = server.open(campaign_id)
    with ThreadPoolExecutor(1) as pool, server.sessions.hold("game", opened.session.id):
        assert pool.submit(_outcome, lambda: server.close(campaign_id, opened)).result(10) == "session_busy"
    assert server.close(campaign_id, _left(server, opened)).open_run is None


def test_changes_from_many_threads_in_two_processes_are_all_kept(serve: Callable[..., Server]) -> None:
    servers = [serve(), serve()]
    campaign_id = servers[0].campaign()
    keys = [f"barrow-{number}" for number in range(12)]

    def add(number: int) -> None:
        while (outcome := _outcome(lambda: servers[number % 2].add(campaign_id, keys[number]))) != "ok":
            assert outcome == "campaign_busy"

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(add, range(len(keys))))
    for server in servers:
        listed = server.campaigns.list_adventures(REFEREE, campaign_id, FIRST_PAGE)
        assert sorted(info.key for info in listed.items) == sorted(keys)
    assert servers[0].info(campaign_id).revision == len(keys)


def test_a_view_and_a_copy_of_one_loaded_campaign_take_turns(server: Server) -> None:
    # The first view of a campaign with a map adds an index to osrlib's models, which breaks a copy that's running.
    campaign_id = server.campaign(setting=MARSH.setting)
    server.add(campaign_id, "marsh", adventure=MARSH)
    viewing, copied, view_ended = threading.Event(), threading.Event(), threading.Event()
    real_view, real_copy = Campaign.view, Campaign.model_copy

    def view(campaign: Campaign, visibility: Visibility) -> Any:
        viewing.set()
        assert not copied.wait(0.2), "the campaign was copied during a view"
        seen = real_view(campaign, visibility)
        view_ended.set()
        return seen

    def copy(campaign: Campaign, **options: Any) -> Any:
        copied.set()
        assert view_ended.is_set()
        return real_copy(campaign, **options)

    with (
        mock.patch.object(Campaign, "view", view),
        mock.patch.object(Campaign, "model_copy", copy),
        ThreadPoolExecutor(2) as pool,
    ):
        seen = pool.submit(server.campaigns.view, REFEREE, campaign_id, Visibility.REFEREE)
        assert viewing.wait(10)
        renamed = pool.submit(server.campaigns.update, REFEREE, campaign_id, name="Later")
        assert (seen.result(10).name, renamed.result(10).name) == ("The Salt Road", "Later")


def test_a_slow_read_leaves_the_later_campaign_in_the_cache(serve: Callable[..., Server]) -> None:
    server = serve()
    campaign_id = serve().campaign()
    real = server.db.get_campaign_with_document
    loads: list[str] = []

    def slow(client: str, wanted: str) -> Any:
        found = real(client, wanted)
        loads.append(wanted)
        if len(loads) == 1:
            server.campaigns.update(REFEREE, campaign_id, name="Later")
        return found

    with mock.patch.object(server.db, "get_campaign_with_document", side_effect=slow):
        names = [server.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER).name for _ in range(2)]
    # The change loads the campaign itself, and the second view finds what the change cached.
    assert (names, len(loads)) == (["The Salt Road", "Later"], 2)


def test_a_failure_to_cache_the_new_session_leaves_it_playable(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    with mock.patch("bxapi.session_manager.Interpreter", side_effect=RuntimeError("no listener")):
        opened = server.open(campaign_id)
    assert server.info(campaign_id).open_run is not None
    assert server.close(campaign_id, _left(server, opened)).open_run is None


def test_the_cache_drops_the_campaign_used_longest_ago(serve: Callable[..., Server]) -> None:
    server = serve(cache_size=1)
    first, second = server.campaign(), server.campaign()
    with mock.patch.object(server.db, "get_campaign_with_document", wraps=server.db.get_campaign_with_document) as load:
        for campaign_id in (second, first, first):
            server.campaigns.view(REFEREE, campaign_id, Visibility.PLAYER)
    assert [call.args[1] for call in load.call_args_list] == [first]


# The storage limit


def test_a_client_at_its_limit_can_finish_a_run_and_not_start_one(serve: Callable[..., Server]) -> None:
    roomy, full = serve(), serve(max_client_bytes=1)
    campaign_id = roomy.campaign("barrow")
    for call in (
        lambda: full.open(campaign_id),
        lambda: full.add(campaign_id, "more"),
        lambda: full.campaigns.update_adventure(REFEREE, campaign_id, "barrow", published=False),
    ):
        with pytest.raises(StorageFull):
            call()
    assert roomy.info(campaign_id).revision == 1
    assert full.campaigns.update(REFEREE, campaign_id, name="Full", ruleset=Ruleset()).name == "Full"
    opened = _left(roomy, roomy.open(campaign_id))
    assert full.close(campaign_id, opened).open_run is None
    roomy.open(campaign_id)
    assert full.campaigns.abandon_run(REFEREE, campaign_id, 2).open_run is None


# Promoting a session


def _promote(
    server: Server, session_id: str, caller: Principal = REFEREE, *, keep: str = "party", ruleset: Ruleset | None = None
) -> CampaignInfo:
    if keep == "adventure":
        return server.campaigns.promote_session(caller, session_id, name="The Salt Road", ruleset=ruleset, key=None)
    return server.campaigns.promote_party(caller, session_id, name="The Salt Road", ruleset=ruleset, setting=None)


def test_a_session_is_promoted_once_while_the_client_has_the_campaign(server: Server) -> None:
    ruleset = TACTICAL
    session_id = server.standalone(support.GRANT_CURSED_SWORD, LEAVE, ruleset=ruleset)
    info = _promote(server, session_id, PLAYER)
    assert (info.ruleset, info.revision, info.run_count) == (ruleset, 0, 0)
    assert info.id == info.document_id
    assert "sword_minus_1_cursed" in json.dumps(server.campaigns.document(REFEREE, info.id))
    session = server.db.get_session("game", session_id)
    assert session is not None and session.promoted_to == info.id
    error = refused(lambda: _promote(server, session_id), 409, "session_in_campaign")
    assert error.problem().campaign_id == info.id
    server.campaigns.delete(REFEREE, info.id)
    again = _promote(server, session_id, ruleset=Ruleset())
    assert again.id != info.id and again.ruleset == Ruleset()


def test_a_session_of_a_run_is_not_promoted(server: Server) -> None:
    campaign_id = server.campaign("barrow")
    opened = _left(server, server.open(campaign_id))
    error = refused(lambda: _promote(server, opened.session.id), 409, "session_in_campaign")
    assert error.problem().campaign_id == campaign_id
    # A restored import of the run has no link, and its opening names the campaign.
    row = server.db.get_session_with_document("game", opened.session.id)
    assert row is not None
    fields = session_fields(load_game(row.document), name=None, adventure_id=None)
    unlinked = server.db.insert_session("game", **fields).id
    refused(lambda: _promote(server, unlinked), 409, "session_in_campaign")


def test_a_session_still_in_play_is_not_promoted(server: Server) -> None:
    session_id = server.standalone()
    error = refused(lambda: _promote(server, session_id), 409, "hand_off_refused")
    assert codes(error) == ["session.hand_off.still_playing"]
    refused(lambda: _promote(server, "ses_none"), 404, "not_found")


def test_a_party_on_the_road_or_fallen_starts_no_campaign_and_the_error_says_what_to_do(server: Server) -> None:
    away = server.standalone(SetOut(), Travel(direction=HexDirection.NORTH), LEAVE, adventure=MARSH)
    error = refused(lambda: _promote(server, away), 409, "hand_off_refused")
    assert codes(error) == ["session.start.expedition_open"]
    assert "earlier save" in error.problem().detail
    fallen = server.standalone(*KILL_ALL)
    error = refused(lambda: _promote(server, fallen), 409, "hand_off_refused")
    assert codes(error) == ["session.start.party_fallen"]
    assert "carry_on" in error.problem().detail
    assert server.campaigns.list_campaigns(REFEREE, FIRST_PAGE).total == 0


@pytest.mark.parametrize("keep", ["adventure", "party"])
def test_a_promotion_is_refused_if_another_process_changed_the_session(serve: Callable[..., Server], keep: str) -> None:
    here, there = serve(), serve()
    session_id = here.standalone(LEAVE)
    with _just_before(here, "promote_session", lambda: there.play(session_id, NOTE)):
        refused(lambda: _promote(here, session_id, keep=keep), 409, "session_busy")
    with _just_before(here, "promote_session", lambda: _promote(there, session_id, keep=keep)):
        error = refused(lambda: _promote(here, session_id, keep=keep), 409, "session_in_campaign")
        assert error.problem().relation == "promoted"
    assert here.campaigns.list_campaigns(REFEREE, FIRST_PAGE).total == 1


def test_an_ended_session_gives_the_document_of_a_party_that_starts_a_campaign(server: Server) -> None:
    session_id = server.standalone(support.GRANT_CURSED_SWORD)
    error = refused(lambda: server.sessions.read("game", session_id, party_state_document), 409, "hand_off_refused")
    assert codes(error) == ["session.hand_off.still_playing"]
    server.play(session_id, LEAVE)
    document = server.sessions.read("game", session_id, party_state_document)
    assert document["kind"] == "party_state" and "sword_minus_1_cursed" in json.dumps(document)
    assert server.info(server.campaign(party=load_party_state(document))).run_count == 0


def test_a_party_with_more_than_a_document_can_have_is_promoted_and_not_exported(server: Server) -> None:
    session_id = server.standalone(support.GRANT_CURSED_SWORD, LEAVE)
    with mock.patch("osrlib.persistence.MAX_PARTY_STATE_ITEMS", 0):
        error = refused(lambda: server.sessions.read("game", session_id, party_state_document), 409, "hand_off_refused")
        assert codes(error) == [] and "separate items" in error.problem().detail
        assert _promote(server, session_id).run_count == 0


# Importing and attaching


def _exported(server: Server, campaign_id: str) -> dict[str, Any]:
    return json.loads(json.dumps(server.campaigns.document(REFEREE, campaign_id)))


def test_an_imported_campaign_keeps_its_document_id_and_gets_a_new_id(server: Server) -> None:
    campaign_id = server.campaign("played", "hidden")
    server.close(campaign_id, _left(server, server.open(campaign_id, "played")))
    document = _exported(server, campaign_id)
    info = server.campaigns.import_document(REFEREE, document)
    assert info.id != campaign_id and info.document_id == campaign_id
    assert (info.revision, info.run_count) == (0, 1)
    assert info.last_run is not None and info.last_run.session_id is None
    assert server.campaigns.document(REFEREE, info.id) == document
    listed = server.campaigns.list_adventures(REFEREE, info.id, FIRST_PAGE).items
    assert [(entry.key, entry.adventure_id, entry.published) for entry in listed] == [
        ("played", None, False),
        ("hidden", None, False),
    ]
    assert [entry.key for entry in server.campaigns.list_adventures(PLAYER, info.id, FIRST_PAGE).items] == ["played"]
    assert server.open(info.id, "played", caller=PLAYER).session.adventure_id is None


@pytest.mark.parametrize("field", ["name", "id", "adventure"])
def test_an_import_with_a_control_character_is_refused(server: Server, field: str) -> None:
    campaign = load_campaign(_exported(server, server.campaign("barrow")))
    if field == "name":
        campaign.name = "The\nRoad"
    document = save_campaign(campaign)
    payload: Any = document["payload"]
    if field == "id":
        payload["id"] = "cmp\tone"
    if field == "adventure":
        payload["adventures"][0]["adventure"]["name"] = "The\tBarrow"
    refused(lambda: server.campaigns.import_document(REFEREE, document), 422, "content_invalid")
    assert server.campaigns.list_campaigns(REFEREE, FIRST_PAGE).total == 1


def _imported_run(server: Server) -> tuple[CampaignInfo, str]:
    """Return an imported campaign with an open run, and a session of the run that has no link."""
    campaign_id = server.campaign("barrow")
    opened = server.open(campaign_id)
    document = _exported(server, campaign_id)
    row = server.db.get_session_with_document("game", opened.session.id)
    assert row is not None
    server.campaigns.delete(REFEREE, campaign_id)
    server.db.delete_session("game", opened.session.id)
    fields = session_fields(load_game(row.document), name=None, adventure_id=None)
    return server.campaigns.import_document(REFEREE, document), server.db.insert_session("game", **fields).id


def test_an_attached_session_closes_the_run_of_an_imported_campaign(server: Server) -> None:
    info, session_id = _imported_run(server)
    assert info.open_run is not None and info.open_run.session_id is None

    def close() -> CampaignInfo:
        return server.campaigns.close_run(REFEREE, info.id, 1, session_id=session_id)

    def attach() -> SessionRow:
        return server.campaigns.attach_session(REFEREE, info.id, 1, session_id=session_id)

    refused(close, 409, "campaign_conflict", "other_session")
    before = server.stored(info.id)
    session = attach()
    assert (session.campaign_id, session.campaign_run, session.revision) == (info.id, 1, 0)
    assert server.stored(info.id) == before
    assert attach() == session
    server.play(session_id, LEAVE)
    closed = close()
    assert closed.last_run is not None and closed.last_run.session_id == session_id
    assert attach().campaign_run == 1


def test_each_reason_for_not_attaching_a_session(server: Server) -> None:
    info, session_id = _imported_run(server)
    attach = server.campaigns.attach_session
    standalone = server.standalone()
    error = refused(lambda: attach(REFEREE, info.id, 1, session_id=standalone), 409, "campaign_refused")
    assert codes(error) == ["campaign.run.mismatch"]
    refused(lambda: attach(REFEREE, info.id, 2, session_id=session_id), 409, "campaign_conflict", "run_not_open")
    refused(lambda: attach(REFEREE, info.id, 1, session_id="ses_none"), 404, "not_found")
    elsewhere = server.campaign("barrow")
    linked = server.open(elsewhere).session.id
    error = refused(lambda: attach(REFEREE, info.id, 1, session_id=linked), 409, "session_in_campaign")
    assert error.problem().campaign_id == elsewhere
    assert server.info(info.id) == info


# The application's manager, and the helpers for the routes' tests


def test_the_application_has_a_manager_that_the_test_helpers_use(player: TestClient, referee: TestClient) -> None:
    campaign = support.a_campaign(referee)
    assert support.add(referee, campaign.id).adventure_id == BARROW_ID
    info = support.visit(player, campaign.id)
    assert info.last_run is not None and info.last_run.outcome == "left"
    assert support.campaigns_of(referee).info(support.principal_of(referee), campaign.id) == info
    # A party that returns to an adventure has to resume it before it can leave.
    assert support.visit(player, campaign.id).run_count == 2


def test_a_player_starts_a_campaign_with_stored_characters_through_the_helper(
    player: TestClient, referee: TestClient
) -> None:
    campaign = support.a_campaign(player)
    stored = ok(player.get("/v1/characters"))["items"]
    assert {character["name"] for character in stored} == {"Ash", "Bree"}
    ids = [character["id"] for character in stored if character["name"] == "Bree"]
    alone = support.a_campaign(player, party=ids)
    for info, names in ((campaign, ["Ash", "Bree"]), (alone, ["Bree"])):
        document = support.campaigns_of(referee).document(REFEREE, info.id)
        assert [member.name for member in load_campaign(document).party_state.party.members] == names
    refused(lambda: support.a_campaign(player, party=["chr_none"]), 404, "not_found")

    # A request sends any other party as a document, and only a referee may send one.
    refused(lambda: support.a_campaign(player, party=a_party()), 403, "referee_required")
    assert ok(player.get("/v1/characters"))["total"] == 2
    assert support.campaigns_of(player).list_campaigns(PLAYER, FIRST_PAGE).total == 2
    assert support.a_campaign(referee, party=a_party()).run_count == 0


def test_the_helpers_store_a_custom_adventure_under_its_own_id(referee: TestClient) -> None:
    campaign = support.a_campaign(referee, setting=MARSH.setting)
    added = support.add(referee, campaign.id, key="marsh", adventure=MARSH)
    assert added.adventure_id is not None and added.adventure_id != BARROW_ID
    assert ok(referee.get(f"/v1/adventures/{added.adventure_id}"))["name"] == MARSH.name
    assert support.open_run(referee, campaign.id, "marsh").session.adventure_id == added.adventure_id


def test_the_helpers_do_only_what_a_request_can(player: TestClient, referee: TestClient) -> None:
    campaign = support.a_campaign(referee)
    support.add(referee, campaign.id)
    opened = support.open_run(player, campaign.id)
    refused(lambda: support.a_campaign(player, setting=MARSH.setting), 403, "referee_required")
    refused(lambda: support.a_campaign(player, party=support.played_party()), 403, "referee_required")
    refused(lambda: support.add(player, campaign.id, key="more"), 403, "referee_required")
    refused(lambda: support.open_run(player, campaign.id, seed=7), 403, "referee_required")
    with pytest.raises(AssertionError, match="referee_command"):
        support.play(player, opened.session.id, support.GRANT_CURSED_SWORD)
    crowd = Party(members=[character for _ in range(11) for character in roll_characters()][:21])
    refused(lambda: support.a_campaign(referee, party=crowd), 422, "party_invalid")
    for call in (
        lambda: support.a_campaign(referee, name="The\nRoad"),
        lambda: support.add(referee, campaign.id, key="The Barrow"),
    ):
        with pytest.raises(ValidationError):
            call()
