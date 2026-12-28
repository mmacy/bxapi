"""The campaigns: reading them, and the one way that each of them changes.

A *campaign* takes one party through several adventures. A *run* is one game of one of them, played as an ordinary
session. While a run is open, its session has the party. [`create_app`][bxapi.app.create_app] makes one
[`CampaignManager`][bxapi.campaign_manager.CampaignManager] and puts it at `app.state.campaigns`. The campaign routers
call it for everything that reads or changes a campaign, and never call the `Database` methods for campaigns themselves.

The database is the record of every campaign. The manager has a bounded cache of loaded campaigns, and a cached one is
replaced and never changed. A change to a campaign goes through these steps:

1. Take the campaign's lock, and load the campaign, or use the cached one if its revision is the one in the database. A
   request waits at most [`LOCK_TIMEOUT_SECONDS`][bxapi.session_manager.LOCK_TIMEOUT_SECONDS] for the lock, and then
   gets 409 `campaign_busy`.
2. Copy the campaign, and change the copy.
3. Write the copy as a document, and load that document. osrlib accepts a few games at the end of a run that leave a
   campaign it can't load, such as one whose starting hour was edited in its save. Opening a run loads the new game's
   save in the same way.
4. If osrlib refuses what the server wrote, raise 409 `campaign_conflict` with the reason `state_invalid`. The campaign,
   its cached copy, its row, and its open run are as they were.
5. Write the row in one transaction, if the campaign still has the revision from step 1. If another process changed it,
   the request gets 409 `campaign_busy` and changes nothing.
6. Put the campaign from step 3 in the cache.

A request that needs a campaign and a session takes the campaign's lock first. No session command reads or changes a
campaign, so no request takes the two in the other order.

A read doesn't wait for the campaign's lock, so a change in progress doesn't hold it up. It uses the cached campaign, or
loads the row, and it sees the campaign before a change or after it, and never a part of one. A view of a cached
campaign and a copy of the same one take turns, so a view can wait for as long as a copy takes.
"""

import json
import logging
import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields

from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.core.validation import Rejection
from osrlib.crawl.adventure import Setting
from osrlib.crawl.campaign import Campaign, CampaignAdventure
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.crawl.states import PartyState
from osrlib.crawl.views import CampaignView
from osrlib.errors import ContentValidationError, OsrlibError, StartRefused
from osrlib.persistence import (
    MAX_CAMPAIGN_ADVENTURES,
    load_campaign,
    load_game,
    load_party_state,
    save_campaign,
    save_party_state,
)

from bxapi.auth import Principal
from bxapi.campaign_models import (
    AdventureLink,
    CampaignAdventureInfo,
    CampaignInfo,
    CampaignLinks,
    RunLink,
    campaign_adventure_info,
    campaign_info,
    public_info,
)
from bxapi.db import (
    CampaignFields,
    CampaignRow,
    Database,
    JsonObject,
    SessionInCampaign,
    SessionRow,
    WriteConflict,
    fits_integer_column,
)
from bxapi.errors import (
    MAX_DETAIL_LENGTH,
    ApiError,
    campaign_busy,
    campaign_conflict,
    campaign_refused,
    campaign_unreadable,
    conflict,
    hand_off_refused,
    invalid,
    not_found,
    player_rejections,
    session_in_campaign,
    shorten,
    stored_content_error,
)
from bxapi.ids import new_id
from bxapi.maps import SentPlacement, find_adventure_and_placement, require_known_map_fields
from bxapi.models import has_control_character
from bxapi.pagination import Page, PageParams, paginate
from bxapi.session_manager import LOCK_TIMEOUT_SECONDS, Held, SessionManager, session_busy, session_fields

__all__ = ["CACHED_CAMPAIGNS", "STANDALONE_ROAD_ADVICE", "CampaignManager", "OpenedCampaignRun", "party_state_document"]

CACHED_CAMPAIGNS = 32
"""The most campaigns the manager has loaded by default.

A loaded campaign has all of its adventures, so it's much larger than a session, and requests read it only between
games."""

_NOT_HANDED_OFF = {
    "session.start.expedition_open": (
        "The party left the adventure on the road, so osrlib can't start another game with it, and no command to this "
        "session changes that. Restore an earlier save, enter a town, and send leave_adventure there. Then send the "
        "request again with the new session."
    ),
    "session.start.party_fallen": (
        "The party fell, so osrlib can't start another game with it. If a character waits in town, send carry_on to "
        "the session, and then send the request again."
    ),
}
"""What to do about each reason that osrlib can take a party out of a session and not start a campaign with it."""

_UNKNOWN_IN_ADVENTURE = (
    "The placement that the adventure includes has fields that osrlib doesn't define and would ignore. Upload a "
    "corrected adventure and add that one, or send a placement."
)

_log = logging.getLogger("bxapi")

type _Key = tuple[str, str]
"""A client name and a campaign id. Another client's request never waits on this client's lock."""


@dataclass(frozen=True, slots=True)
class OpenedCampaignRun:
    """A run that [`open_run`][bxapi.campaign_manager.CampaignManager.open_run] opened."""

    run: int
    """The run's number."""
    session: SessionRow
    """The new session, at revision 0."""
    campaign: CampaignInfo
    """The campaign with the run open."""


@dataclass(frozen=True, slots=True)
class _Stored:
    """A campaign as the database has it. Nothing changes it."""

    row: CampaignRow
    campaign: Campaign
    links: CampaignLinks
    # osrlib's maps compute an index the first time that something reads it and add it to the model, which breaks a copy
    # that's running in another thread. A view and a copy of one loaded campaign take turns.
    guard: threading.Lock = field(default_factory=threading.Lock)

    def draft(self) -> _Draft:
        with self.guard:
            return _Draft(self.campaign.model_copy(deep=True), self.links.model_copy(deep=True))


@dataclass(slots=True)
class _Draft:
    """A private copy of a campaign for one request to change."""

    campaign: Campaign
    links: CampaignLinks


class _Slot:
    """The lock of one campaign. `users` counts the requests that have the lock or wait for it."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0


def party_state_document(game: GameSession) -> JsonObject:
    """Return the party of an ended game as a `party_state` document that osrlib can load.

    Call it in [`read`][bxapi.session_manager.SessionManager.read], for a caller who's a referee, because the document
    has secrets such as an unidentified item's powers. The game doesn't change. osrlib can still refuse to start a
    campaign with the party, because a party that left on the road or fell can be handed off.

    osrlib loads fewer items from a `party_state` document than a session can have. So the function loads what it wrote,
    and refuses a document that nobody could use.
    [`promote_session`][bxapi.campaign_manager.CampaignManager.promote_session] has no such limit.

    Args:
        game: The session's game.

    Returns:
        osrlib's `party_state` document.

    Raises:
        ApiError: With status 409 and the code `hand_off_refused`, if osrlib refuses the hand-off, for example because
            the game hasn't ended, or if it can't load the document. The error has osrlib's `rejections`, which is empty
            in the second case, where `detail` has the reason.
    """
    document = save_party_state(_hand_off(game, referee=True))
    try:
        load_party_state(json.loads(_written(document)))
    except ContentValidationError as error:
        detail = f"osrlib can't load the party from a party_state document. {error}"
        raise hand_off_refused([], shorten(detail, MAX_DETAIL_LENGTH)) from error
    return document


STANDALONE_ROAD_ADVICE = (
    "Save before you leave a standalone game on the road. After you leave, a referee can try to keep the adventure "
    'with keep: "adventure". If the server refuses the promotion, restore that save and leave in town.'
)
"""Advice for a game that osrlib can't fully check until play ends."""

_FINISH_IN_TOWN = "To continue with the party alone, win the adventure or leave in town."
_ROAD_LIMIT = (
    "That doesn't work for a party that left on the road. "
    "For one that did, restore an earlier save and leave in town first."
)
_HAND_OFF_DETAILS = {
    "session.hand_off.reserved_id": (
        "The adventure uses a reserved id. You can still play the save, but you can't promote this session "
        "or export its party."
    ),
    "session.hand_off.key_in_use": "The party, a town or the chart already refers to that key. Send another key.",
    "campaign.game.in_campaign": (
        "The game is a run of a campaign that your client doesn't have here, so it can't become run 1 of another. "
        "If you have an export of that campaign with the run still open, import it, attach this session, and close "
        f'the run. Otherwise send keep: "party". {_ROAD_LIMIT}'
    ),
    "campaign.game.earlier_runs": (
        "The game continues earlier adventures that a new campaign would have no record of. "
        f'Send keep: "party". {_ROAD_LIMIT}'
    ),
    "campaign.party.can_carry_on": (
        "Send carry_on with ids from one rejection's params.characters, and then this request again."
    ),
    "session.start.party_fallen": "Nobody can carry on. Rescue a fallen member in the session, or start over.",
    "campaign.ruleset.field_fixed": (
        "Give the fields in params.fields the values that they have in the session's ruleset."
    ),
    "session.start.setting_invalid": (
        "The game's map doesn't pass the checks of the server's osrlib. Send keep: \"party\", "
        "with a corrected map or none, unless the party left on the road."
    ),
}


def _advice_code(game: GameSession, rejections: tuple[Rejection, ...]) -> str:
    """Give a reserved id priority because ending the game can't fix it."""
    code = rejections[0].code
    if code in {"campaign.game.in_campaign", "campaign.game.earlier_runs"}:
        # osrlib checks the opening before it checks whether the party can leave the game.
        rejections = game.check_hand_off()
    if any(reason.code == "session.hand_off.reserved_id" for reason in rejections):
        return "session.hand_off.reserved_id"
    return code


def _still_playing(rejections: tuple[Rejection, ...]) -> str:
    """Offer to keep an open trip only for a standalone game."""
    codes = {reason.code for reason in rejections}
    if "campaign.game.in_campaign" in codes:
        return f"A campaign opened this game, so you can't keep the adventure in a new campaign. {_FINISH_IN_TOWN}"
    if "campaign.game.earlier_runs" in codes:
        return f"This game continues earlier adventures. {_FINISH_IN_TOWN}"
    detail = f"End the session first. {_FINISH_IN_TOWN}"
    if codes == {"session.hand_off.still_playing"}:
        return f"{detail} {STANDALONE_ROAD_ADVICE}"
    return detail


def _why_not_kept(game: GameSession, error: StartRefused, *, referee: bool) -> str | None:
    code = _advice_code(game, error.rejections)
    if code == "campaign.game.inconsistent":
        detail = (
            "The game's record doesn't pass the checks that a campaign needs. "
            "Restore an earlier save and promote its session."
        )
        return shorten(f"{detail} osrlib reports {error}", MAX_DETAIL_LENGTH) if referee else detail
    if not game.mode.terminal and code != "session.hand_off.reserved_id":
        return _still_playing(error.rejections)
    return _HAND_OFF_DETAILS.get(code)


def _hand_off(game: GameSession, *, referee: bool) -> PartyState:
    if rejections := game.check_hand_off():
        code = _advice_code(game, rejections)
        detail = _HAND_OFF_DETAILS.get(code)
        if code == "session.hand_off.still_playing":
            # A party hand-off doesn't check whether the game's opening belongs to a campaign.
            detail = _still_playing(Campaign.check_from_game(game))
        raise hand_off_refused(_shown(rejections, referee=referee), detail)
    return game.hand_off().party_state


def _shown(rejections: tuple[Rejection, ...], *, referee: bool) -> list[Rejection]:
    return list(rejections) if referee else player_rejections(rejections)


def _written(document: Mapping[str, object]) -> str:
    # The database writes the same text, and osrlib's documents are ASCII in it, so its length is its size in bytes.
    return json.dumps(document, separators=(",", ":"))


def _missing_adventure(key: str) -> ApiError:
    return not_found("adventure", key, among="in the campaign")


def _entry(campaign: Campaign, key: str) -> CampaignAdventure:
    for entry in campaign.adventures:
        if entry.key == key:
            return entry
    raise _missing_adventure(key)


def _was_opened(campaign: Campaign, key: str) -> bool:
    return any(run.key == key for run in campaign.runs)


def _is_shown(info: CampaignAdventureInfo, principal: Principal) -> bool:
    return principal.is_referee or info.published or info.opened


def _require_open(stored: _Stored, run: int) -> None:
    opened = stored.campaign.open_run
    if opened is None or opened.number != run:
        raise campaign_conflict("run_not_open")


class CampaignManager:
    """The server's campaigns, each changed by one request at a time.

    Every method takes the caller, and finds only the campaigns of the caller's client. A method that needs the
    `referee` role says so, and the router has to refuse a player before it calls the method. The methods that a player
    may call leave out what a player may not see.

    Each method that changes a campaign either makes the whole change or none of it. It returns the campaign's info, or
    what else it says, from the row it wrote.

    Args:
        db: The database that stores the campaigns.
        sessions: The manager of the sessions, which a campaign's runs are.
        max_document_bytes: The size at which a campaign takes no more adventures. Nothing else about a campaign is
            refused for its size.
        cache_size: The most campaigns to have loaded. When a request loads one more, the manager drops the campaign
            used longest ago.
        lock_timeout: How long a request waits for a campaign's lock, in seconds.

    Examples:
        ```python
        from osrlib.core.alignment import Alignment
        from osrlib.core.character import CHARACTER_CREATION_STREAM, create_character
        from osrlib.core.rng import RngStreams
        from osrlib.core.ruleset import Ruleset
        from osrlib.crawl.commands import LeaveAdventure
        from osrlib.crawl.party import Party

        from bxapi.auth import Principal
        from bxapi.campaign_manager import CampaignManager
        from bxapi.db import Database
        from bxapi.session_manager import SessionManager
        from bxapi.settings import Role

        stream = RngStreams(master_seed=1).get(CHARACTER_CREATION_STREAM)
        hero = create_character(
            name="Hild", class_id="fighter", alignment=Alignment.LAWFUL, ruleset=Ruleset(), stream=stream
        ).character

        db = Database(":memory:")
        sessions = SessionManager(db, cache_size=8)
        campaigns = CampaignManager(db, sessions, max_document_bytes=8 * 1024 * 1024)
        referee = Principal(client="local", role=Role.REFEREE)

        campaign = campaigns.create(
            referee, name="The Salt Road", party=Party(members=[hero]), ruleset=None, setting=None
        )
        campaigns.add_adventure(
            referee,
            campaign.id,
            adventure_id="builtin-barrow",
            key="barrow",
            placement=None,
            published=True,
        )
        opened = campaigns.open_run(referee, campaign.id, key="barrow", name=None, seed=7)
        sessions.execute("local", opened.session.id, LeaveAdventure())
        closed = campaigns.close_run(referee, campaign.id, opened.run, session_id=opened.session.id)
        assert closed.open_run is None
        assert closed.last_run is not None and closed.last_run.outcome == "left"
        db.close()
        ```
    """

    def __init__(
        self,
        db: Database,
        sessions: SessionManager,
        *,
        max_document_bytes: int,
        cache_size: int = CACHED_CAMPAIGNS,
        lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self._db = db
        self._sessions = sessions
        self._max_document_bytes = max_document_bytes
        self._cache_size = cache_size
        self._lock_timeout = lock_timeout
        # The mutex guards `_slots`, each slot's `users`, and `_cache`. A request never waits for a
        # campaign's lock while it has the mutex.
        self._mutex = threading.Lock()
        self._slots: dict[_Key, _Slot] = {}
        self._cache: OrderedDict[_Key, _Stored] = OrderedDict()

    # Starting campaigns

    def create(
        self,
        principal: Principal,
        *,
        name: str,
        party: Party | PartyState,
        ruleset: Ruleset | None,
        setting: Setting | None,
    ) -> CampaignInfo:
        """Start a campaign with a new party, or with a party from an earlier game.

        Args:
            principal: The caller. Only a referee may pass a `PartyState` or a `setting`.
            name: The campaign's name, already checked.
            party: A new party from [`party_from_request`][bxapi.parties.party_from_request], or a party with a history
                from osrlib's `load_party_state`. It doesn't change.
            ruleset: The optional rules for the campaign's runs, or `None` for the rules as written.
            setting: The map from [`campaign_setting`][bxapi.maps.campaign_setting], or `None`.

        Returns:
            The stored campaign, with no adventures.

        Raises:
            ApiError: With status 422 and the code `party_invalid`, if osrlib can't start a campaign with the party. The
                error has osrlib's `rejections`. With status 422 and the code `content_invalid`, if osrlib refuses the
                map, or if the party's clock is larger than the server can store.
            StorageFull: If the client has reached the limit on its stored bytes.
        """
        if isinstance(party, PartyState):
            _require_storable_clock(party)
        campaign_id = new_id("cmp")
        try:
            campaign = Campaign.start(name, party, id=campaign_id, ruleset=ruleset, setting=setting)
        except StartRefused as error:
            raise invalid("party_invalid", str(error), rejections=list(error.rejections)) from error
        except ContentValidationError as error:
            raise stored_content_error(error, referee=principal.is_referee) from error
        return self._store_new(
            principal,
            _Draft(campaign, CampaignLinks()),
            lambda stored: self._db.insert_campaign(principal.client, campaign_id, osrlib_id=campaign.id, **stored),
        )

    def import_document(self, principal: Principal, document: Mapping[str, object]) -> CampaignInfo:
        """Store a campaign document from another server, or from osrlib, as a new campaign.

        The campaign gets a new id, and its document keeps its own. No player may open an adventure of it that wasn't
        opened before, until a referee publishes it. If the document has an open run, link a session to the run with
        [`attach_session`][bxapi.campaign_manager.CampaignManager.attach_session].

        Args:
            principal: The caller, who has to be a referee.
            document: The campaign document, as decoded JSON.

        Returns:
            The stored campaign, at revision 0.

        Raises:
            ApiError: With status 422 and the code `content_invalid`, if the setting or an adventure's placement
                has a field that osrlib doesn't define, if the campaign's name, its id, or the name of one of its
                adventures has a control character, or if its clock is larger than the server can store.
            osrlib.errors.ContentValidationError: If osrlib refuses the document. The API sends it as 422
                `content_invalid`.
            osrlib.errors.SaveVersionError: If the document needs a newer osrlib. The API sends it as 409
                `version_unsupported`.
            StorageFull: If the client has reached the limit on its stored bytes.
        """
        campaign = load_campaign(document)
        require_known_map_fields(document)
        texts = {
            "The campaign's name": [campaign.name],
            "The campaign's id": [campaign.id],
            "The name of one of the campaign's adventures": [entry.adventure.name for entry in campaign.adventures],
        }
        for what, values in texts.items():
            if any(has_control_character(value) for value in values):
                raise invalid("content_invalid", f"{what} has a control character, like a tab or a newline.")
        _require_storable_clock(campaign.party_state)
        links = CampaignLinks(adventures={entry.key: AdventureLink() for entry in campaign.adventures})
        return self._store_new(
            principal,
            _Draft(campaign, links),
            lambda stored: self._db.insert_campaign(principal.client, new_id("cmp"), osrlib_id=campaign.id, **stored),
        )

    def promote_session(
        self, principal: Principal, session_id: str, *, name: str, key: str | None, ruleset: Ruleset | None
    ) -> CampaignInfo:
        """Record an ended standalone session as the first closed run of a new campaign.

        Args:
            principal: The referee who chose to keep the adventure.
            session_id: The session to link to run 1.
            name: The campaign's name.
            key: A replacement adventure key, or `None` for the game's key.
            ruleset: Rules for later runs, or `None` for the game's rules.

        Returns:
            The new campaign's info with the promoted session in `last_run`.

        Raises:
            ApiError: If the session doesn't exist, is busy or unreadable, already has a campaign, or
                osrlib refuses the game (`hand_off_refused`).
            StorageFull: If the client has reached its storage limit.
        """

        def build(held: Held, campaign_id: str) -> _Draft:
            try:
                campaign = Campaign.from_game(name, held.game, id=campaign_id, key=key, ruleset=ruleset)
            except StartRefused as error:
                if error.rejections[0].code == "campaign.game.inconsistent":
                    _log.warning("osrlib can't make a campaign from the session %s: %s", session_id, error)
                raise hand_off_refused(
                    _shown(error.rejections, referee=principal.is_referee),
                    _why_not_kept(held.game, error, referee=principal.is_referee),
                ) from error
            [entry] = campaign.adventures
            source = self._session(principal.client, session_id).adventure_id
            links = CampaignLinks(
                adventures={entry.key: AdventureLink(adventure_id=source)},
                runs={1: RunLink(closed_by=session_id, closed_revision=held.revision)},
            )
            return _Draft(campaign, links)

        return self._promote(principal, session_id, build, run=1)

    def promote_party(
        self, principal: Principal, session_id: str, *, name: str, ruleset: Ruleset | None, setting: Setting | None
    ) -> CampaignInfo:
        """Start a campaign with the party of an ended session.

        Only the party comes along, with what it has, its clock, and the characters who wait in town. The game stays
        as it is. The database records the promotion, so the session can't be promoted again while the client has the
        campaign.

        Args:
            principal: The caller. Only a referee may pass a `ruleset` or a `setting`.
            session_id: The session's id.
            name: The campaign's name, already checked.
            ruleset: The optional rules for the campaign's runs, or `None` for the session's.
            setting: The map from [`campaign_setting`][bxapi.maps.campaign_setting], or `None`.

        Returns:
            The stored campaign, with no adventures.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no such session. With status 409 and
                the code `session_in_campaign`, if the session belongs to a campaign the client has, or
                `hand_off_refused`, if osrlib can't take the party out of the session or can't start a campaign with a
                party that left on the road or fell, or `session_busy`. With status 422 and the code `party_invalid` or
                `content_invalid`, if osrlib refuses the party or the map for another reason. With status 500 and the
                code `session_unreadable`, if osrlib can't load the session.
            StorageFull: If the client has reached the limit on its stored bytes.
        """

        def build(held: Held, campaign_id: str) -> _Draft:
            party = _hand_off(held.game, referee=principal.is_referee)
            rules = held.game.ruleset if ruleset is None else ruleset
            try:
                campaign = Campaign.start(name, party, id=campaign_id, ruleset=rules, setting=setting)
            except StartRefused as error:
                code = error.rejections[0].code
                if (detail := _NOT_HANDED_OFF.get(code)) is not None:
                    if code == "session.start.expedition_open" and not Campaign.check_from_game(held.game):
                        detail = (
                            "The party left the adventure on the road, so it can't start another game. "
                            'A referee can send keep: "adventure" to keep the trip open. To take the party alone, '
                            "restore an earlier save, enter a town, and send leave_adventure there."
                        )
                    raise hand_off_refused(_shown(error.rejections, referee=principal.is_referee), detail) from error
                raise stored_content_error(error, referee=principal.is_referee, code="party_invalid") from error
            except ContentValidationError as error:
                raise stored_content_error(error, referee=principal.is_referee) from error
            return _Draft(campaign, CampaignLinks())

        return self._promote(principal, session_id, build, run=None)

    def _promote(
        self, principal: Principal, session_id: str, build: Callable[[Held, str], _Draft], *, run: int | None
    ) -> CampaignInfo:
        client = principal.client
        with self._sessions.hold(client, session_id) as held, _write_conflicts():
            # An imported save's opening can contain anything, and only text can be a campaign's id.
            opening_id = (held.game.opening or {}).get("campaign_id")
            opening_id = opening_id if isinstance(opening_id, str) else None
            owner = self._db.find_session_campaign(client, session_id, opening_id=opening_id)
            if owner is not None:
                raise session_in_campaign(owner.campaign_id, owner.relation)
            campaign_id = new_id("cmp")
            return self._store_new(
                principal,
                build(held, campaign_id),
                lambda stored: self._db.promote_session(
                    client,
                    session_id,
                    expected_revision=held.revision,
                    opening_id=opening_id,
                    campaign_id=campaign_id,
                    campaign=stored,
                    run=run,
                ),
            )

    # Reading campaigns

    def list_campaigns(self, principal: Principal, page: PageParams) -> Page[CampaignInfo]:
        """Return a page of the client's campaigns, newest first. It loads no document."""
        rows = self._db.list_campaigns(principal.client, limit=page.limit, offset=page.offset)
        return Page(
            items=[campaign_info(row) for row in rows.items], total=rows.total, limit=page.limit, offset=page.offset
        )

    def info(self, principal: Principal, campaign_id: str) -> CampaignInfo:
        """Return a campaign's info. It loads no document, so it works for a campaign that osrlib can't load.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no campaign with the id.
        """
        row = self._db.get_campaign(principal.client, campaign_id)
        if row is None:
            raise not_found("campaign", campaign_id)
        return campaign_info(row)

    def document(self, principal: Principal, campaign_id: str) -> JsonObject:
        """Return a campaign's document, as the server stores it.

        It doesn't load the campaign, so a referee can also export one that osrlib can't load.

        Args:
            principal: The caller, who has to be a referee. The document has every secret of the campaign.
            campaign_id: The campaign's id.

        Returns:
            osrlib's campaign document, which
            [`import_document`][bxapi.campaign_manager.CampaignManager.import_document]
                accepts.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no campaign with the id.
        """
        row = self._db.get_campaign_with_document(principal.client, campaign_id)
        if row is None:
            raise not_found("campaign", campaign_id)
        return row.document

    def view(self, principal: Principal, campaign_id: str, visibility: Visibility) -> CampaignView:
        """Return osrlib's view of a campaign.

        Args:
            principal: The caller. Only a referee may ask for the referee's view.
            campaign_id: The campaign's id.
            visibility: `Visibility.PLAYER` for the view that leaves out the adventures nobody opened, whatever the
                caller's role is, or `Visibility.REFEREE`.

        Returns:
            osrlib's `CampaignView`, unchanged. Its `id` is the `document_id` of the campaign's info.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no campaign with the id. With status
                500 and the code `campaign_unreadable`, if osrlib can't load it.
        """
        stored = self._current(principal.client, campaign_id)
        with stored.guard:
            return stored.campaign.view(visibility)

    def list_adventures(self, principal: Principal, campaign_id: str, page: PageParams) -> Page[CampaignAdventureInfo]:
        """Return a page of the campaign's adventures that the caller may see, in the order they were added.

        A referee gets all of them. A player gets the published ones and the ones that were opened before, and `total`
        counts only those.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no campaign with the id. With status
                500 and the code `campaign_unreadable`, if osrlib can't load it.
        """
        stored = self._current(principal.client, campaign_id)
        infos = [campaign_adventure_info(stored.campaign, entry, stored.links) for entry in stored.campaign.adventures]
        return paginate([info for info in infos if _is_shown(info, principal)], page)

    # Changing campaigns

    def update(
        self,
        principal: Principal,
        campaign_id: str,
        *,
        name: str | None = None,
        ruleset: Ruleset | None = None,
        expected_revision: int | None = None,
    ) -> CampaignInfo:
        """Change a campaign's name, its ruleset, or both. A client at its storage limit can still do it.

        Args:
            principal: The caller. Only a referee may change the ruleset.
            campaign_id: The campaign's id.
            name: The new name, already checked, or `None` to leave it.
            ruleset: The optional rules for the next runs, or `None` to leave them.
            expected_revision: The revision the caller expects the campaign to have, or `None` to skip the check.

        Returns:
            The changed campaign.

        Raises:
            ApiError: With status 409 and the code `campaign_conflict`, if a run is open and `ruleset` isn't `None` (the
                reason `run_open`), or `revision_conflict`. Also the errors of every change: 404 `not_found`, 409
                `campaign_busy`, and 500 `campaign_unreadable`.
        """
        with self._locked(principal, campaign_id, expected_revision) as stored:
            if ruleset is not None and stored.campaign.open_run is not None:
                raise campaign_conflict("run_open")
            draft = stored.draft()
            if name is not None:
                draft.campaign.name = name
            if ruleset is not None:
                draft.campaign.ruleset = ruleset
            return self._update(principal, stored, draft, needs_room=False)

    def delete(self, principal: Principal, campaign_id: str) -> None:
        """Delete a campaign, even one with an open run. Its sessions and saves stay.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no campaign with the id. With status
                409 and the code `campaign_busy`, if another request had the campaign for longer than the lock timeout.
        """
        # A campaign that osrlib can't load can be deleted too, so this doesn't load it.
        with self._waiting((principal.client, campaign_id)):
            if not self._db.delete_campaign(principal.client, campaign_id):
                raise not_found("campaign", campaign_id)
            self._forget((principal.client, campaign_id))

    def add_adventure(
        self,
        principal: Principal,
        campaign_id: str,
        *,
        adventure_id: str,
        key: str,
        placement: SentPlacement | None,
        published: bool,
    ) -> CampaignAdventureInfo:
        """Add an adventure to a campaign. A run can be open.

        Args:
            principal: The caller, who has to be a referee.
            campaign_id: The campaign's id.
            adventure_id: The id of a stored or built-in adventure. The campaign gets its own copy.
            key: The adventure's key in the campaign. The request model has to check it as an
                [`AdventureKey`][bxapi.campaign_models.AdventureKey], because osrlib's error for a malformed key is the
                one that this method reports as `key_taken`.
            placement: Where the adventure is on the campaign's map, as the request has it. With `None`, osrlib uses the
                placement that the adventure includes if its map is the campaign's. Otherwise the adventure has no place
                yet.
            published: Whether players may see and open the adventure.

        Returns:
            The new adventure. Its `placed` says whether it has a place on the map.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no such adventure or campaign. With
                status 409 and the code `campaign_conflict`, and the reason `adventures_full`, `key_taken`, `no_map`,
                `other_map`, or `document_full`. With status 422 and the code `content_invalid`, if osrlib refuses the
                adventure or can't play it at the placement, or if the placement has a field that osrlib doesn't define,
                wherever the placement came from. Also 409 `campaign_busy` and 500 `campaign_unreadable`.
            osrlib.errors.SaveVersionError: If a newer osrlib wrote the stored adventure. The API sends it as 409
                `version_unsupported`.
            StorageFull: If the client has reached the limit on its stored bytes.
        """
        sent = None if placement is None else placement.known()
        adventure, bundled = find_adventure_and_placement(self._db, principal, adventure_id)
        with self._locked(principal, campaign_id) as stored:
            campaign = stored.campaign
            if len(campaign.adventures) >= MAX_CAMPAIGN_ADVENTURES:
                raise campaign_conflict("adventures_full")
            if any(entry.key == key for entry in campaign.adventures):
                raise campaign_conflict("key_taken")
            if campaign.setting is None and (sent is not None or adventure.setting is not None):
                raise campaign_conflict("no_map")
            draft = stored.draft()
            if sent is None and adventure.setting is not None:
                if adventure.setting != draft.campaign.setting:
                    raise campaign_conflict("other_map")
                if bundled is not None:
                    bundled.known(detail=_UNKNOWN_IN_ADVENTURE)
            try:
                draft.campaign.add_adventure(adventure, key=key, placement=sent)
            except ContentValidationError as error:
                raise stored_content_error(error, referee=principal.is_referee) from error
            except ValueError as error:
                # The checks above cover osrlib's other reasons. The keys that a party's history reserves are private to
                # osrlib, and it reports one with a plain ValueError.
                raise campaign_conflict("key_taken") from error
            draft.links.adventures[key] = AdventureLink(adventure_id=adventure_id, published=published)
            self._update(principal, stored, draft, needs_room=True, max_bytes=self._max_document_bytes)
            return campaign_adventure_info(draft.campaign, _entry(draft.campaign, key), draft.links)

    def update_adventure(
        self,
        principal: Principal,
        campaign_id: str,
        key: str,
        *,
        placement: SentPlacement | None = None,
        published: bool | None = None,
        expected_revision: int | None = None,
    ) -> CampaignAdventureInfo:
        """Place an adventure on the campaign's map, publish it, or hide it again.

        Args:
            principal: The caller, who has to be a referee.
            campaign_id: The campaign's id.
            key: The adventure's key.
            placement: Its new place on the map, as the request has it, or `None` to leave it.
            published: Whether players may see and open the adventure before anyone has opened it, or `None` to leave
                it.
            expected_revision: The revision the caller expects the campaign to have, or `None` to skip the check.

        Returns:
            The changed adventure.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no campaign with the id or the
                campaign has no adventure with the key. With status 409 and the code `campaign_conflict`, if `placement`
                isn't `None` and the campaign has no map (the reason `no_map`) or the adventure was opened
                (`already_opened`), or `revision_conflict`. With status 422 and the code `content_invalid`, if osrlib
                can't play the adventure at the placement, or if the placement has a field that osrlib doesn't define.
                Also 409 `campaign_busy` and 500 `campaign_unreadable`.
            StorageFull: If the client has reached the limit on its stored bytes.
        """
        sent = None if placement is None else placement.known()
        with self._locked(principal, campaign_id, expected_revision) as stored:
            _entry(stored.campaign, key)
            draft = stored.draft()
            if sent is not None:
                if stored.campaign.setting is None:
                    raise campaign_conflict("no_map")
                if _was_opened(stored.campaign, key):
                    raise campaign_conflict("already_opened")
                try:
                    draft.campaign.place_adventure(key, sent)
                except ContentValidationError as error:
                    raise stored_content_error(error, referee=principal.is_referee) from error
            if published is not None:
                draft.links.adventures.setdefault(key, AdventureLink()).published = published
            self._update(principal, stored, draft, needs_room=True)
            return campaign_adventure_info(draft.campaign, _entry(draft.campaign, key), draft.links)

    # The runs

    def open_run(
        self,
        principal: Principal,
        campaign_id: str,
        *,
        key: str,
        name: str | None,
        seed: int,
        expected_revision: int | None = None,
    ) -> OpenedCampaignRun:
        """Start a game of one of the campaign's adventures, and store it as a new session.

        The session and the campaign are stored in one transaction. The session then takes commands as any other does.

        Args:
            principal: The caller. A player may open an adventure that's published or was opened before.
            campaign_id: The campaign's id.
            key: The adventure's key.
            name: The session's name, or `None` for the adventure's name.
            seed: The master seed, from [`referee_seed`][bxapi.seeds.referee_seed].
            expected_revision: The revision the caller expects the campaign to have, or `None` to skip the check.

        Returns:
            The run's number, the session, and the campaign.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no campaign with the id, or if the
                campaign has no adventure with the key that the caller may open. A player can't tell an unpublished key
                from an unknown one. With status 409 and the code `campaign_refused`, if osrlib won't open the run, for
                example because another is open. The error has osrlib's `rejections`. With status 409 and the code
                `campaign_conflict` (the reason `state_invalid`) or `revision_conflict`. Also 409 `campaign_busy` and
                500 `campaign_unreadable`.
            StorageFull: If the client has reached the limit on its stored bytes, or would reach it with the session.
        """
        client = principal.client
        with self._locked(principal, campaign_id, expected_revision) as stored:
            info = campaign_adventure_info(stored.campaign, _entry(stored.campaign, key), stored.links)
            if not _is_shown(info, principal):
                raise _missing_adventure(key)
            draft = stored.draft()
            try:
                game = draft.campaign.open(key, seed=seed, player_handle_key=secrets.token_bytes(32))
            except StartRefused as error:
                # The response has the codes, and the message can name authored content.
                _log.warning("osrlib refused to open a run of the campaign %s: %s", campaign_id, error)
                raise campaign_refused(_shown(error.rejections, referee=principal.is_referee)) from error
            number = draft.campaign.runs[-1].number
            session_id = new_id("ses")
            draft.links.runs[number] = RunLink(opened_by=session_id)
            session = session_fields(game, name=name, adventure_id=info.adventure_id)
            try:
                playable = load_game(json.loads(_written(session["document"])))
            except OsrlibError as error:
                raise _state_invalid(campaign_id, error) from error
            rows: list[SessionRow] = []

            def write(changed: CampaignFields) -> CampaignRow:
                campaign_row, session_row = self._db.open_run(
                    client,
                    campaign_id,
                    expected_revision=stored.row.revision,
                    run=number,
                    session_id=session_id,
                    session=session,
                    campaign=changed,
                )
                rows.append(session_row)
                return campaign_row

            opened = OpenedCampaignRun(
                run=number, campaign=self._commit(principal, stored, draft, write), session=rows[0]
            )
        self._sessions.adopt(client, opened.session, playable)
        return opened

    def close_run(self, principal: Principal, campaign_id: str, run: int, *, session_id: str) -> CampaignInfo:
        """End a run with the session that played it, and take the party back into the campaign.

        A client at its storage limit can still close a run. A repeated close by the session that closed the run changes
        nothing and returns the campaign as it is now, even if the session has been deleted since.

        Args:
            principal: The caller.
            campaign_id: The campaign's id.
            run: The run's number.
            session_id: The id of a session of the run that has ended.

        Returns:
            The campaign with the run closed.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no such campaign or session. With
                status 409 and the code `campaign_conflict`, and the reason `run_not_open`, `other_session`, or
                `state_invalid`. With status 409 and the code `campaign_refused`, if osrlib won't close the run with the
                game as it is, for example because the game hasn't ended. The error has osrlib's `rejections`. Also 409
                `campaign_busy` and `session_busy`, and 500 `campaign_unreadable` and `session_unreadable`.
        """
        client = principal.client
        with self._locked(principal, campaign_id) as stored:
            if stored.links.run(run).closed_by == session_id:
                return campaign_info(stored.row)
            _require_open(stored, run)
            session = self._session(client, session_id)
            if (session.campaign_id, session.campaign_run) != (campaign_id, run):
                raise campaign_conflict("other_session")
            with self._sessions.hold(client, session_id) as held:
                draft = stored.draft()
                if rejections := draft.campaign.check_close(held.game):
                    raise campaign_refused(_shown(rejections, referee=principal.is_referee))
                draft.campaign.close(held.game)
                link = draft.links.runs.setdefault(run, RunLink())
                link.closed_by, link.closed_revision = session_id, held.revision
                try:
                    return self._commit(
                        principal,
                        stored,
                        draft,
                        lambda changed: self._db.close_run(
                            client,
                            campaign_id,
                            expected_revision=stored.row.revision,
                            run=run,
                            session_id=session_id,
                            session_revision=held.revision,
                            campaign=changed,
                        ),
                    )
                except WriteConflict as error:
                    if error.resource == "session" or error.revision is None:
                        raise
                    # Another process changed the campaign. If it ended this run, say so, as if it had been first.
                    latest = self._current(client, campaign_id)
                    if latest.links.run(run).closed_by == session_id:
                        return campaign_info(latest.row)
                    _require_open(latest, run)
                    raise

    def abandon_run(self, principal: Principal, campaign_id: str, run: int) -> CampaignInfo:
        """Give up a run, and put the party back where it was before the run.

        A client at its storage limit can still abandon a run. Abandoning a run again changes nothing and returns the
        campaign as it is now. The run's sessions stay, and none of them can close the run anymore.

        Args:
            principal: The caller.
            campaign_id: The campaign's id.
            run: The run's number.

        Returns:
            The campaign with the run abandoned.

        Raises:
            ApiError: With status 409 and the code `campaign_conflict` (the reason `run_not_open`), if the run isn't
                open and wasn't abandoned. Also the errors of every change: 404 `not_found`, 409 `campaign_busy`, and
                500 `campaign_unreadable`.
        """
        with self._locked(principal, campaign_id) as stored:
            if any(entry.number == run and entry.outcome == "abandoned" for entry in stored.campaign.runs):
                return campaign_info(stored.row)
            _require_open(stored, run)
            draft = stored.draft()
            draft.campaign.abandon()
            return self._update(principal, stored, draft, needs_room=False)

    def attach_session(self, principal: Principal, campaign_id: str, run: int, *, session_id: str) -> SessionRow:
        """Link a session to the open run that its game belongs to, so that the session can close the run.

        A run that this server opened has linked sessions already. Use it after you import a campaign with an open run
        and restore an imported save of that run. It changes only the session's link: neither revision, and nothing in
        the campaign's info. When the session already has the link, it changes nothing, even if the run has ended.

        Args:
            principal: The caller, who has to be a referee.
            campaign_id: The campaign's id.
            run: The run's number.
            session_id: The session's id. The game can still be in play.

        Returns:
            The session, with the link.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no such campaign or session. With
                status 409 and the code `campaign_conflict` (the reason `run_not_open`), `session_in_campaign`, if the
                session belongs to another campaign the client has or to another run of this one, or `campaign_refused`,
                if the game isn't the one that the run opened. Also 409 `campaign_busy` and `session_busy`, and 500
                `campaign_unreadable` and `session_unreadable`.
        """
        client = principal.client
        with self._locked(principal, campaign_id) as stored:
            # Another process can link the session at any time. Reading the owner first means that a link to this run,
            # made before either read, is seen below. The transaction sees one that's made after them.
            owner = self._db.find_session_campaign(client, session_id)
            session = self._session(client, session_id)
            if (session.campaign_id, session.campaign_run) == (campaign_id, run):
                return session
            _require_open(stored, run)
            if owner is not None:
                raise session_in_campaign(owner.campaign_id, owner.relation)
            with self._sessions.hold(client, session_id) as held:
                with stored.guard:
                    rejections = stored.campaign.check_close(held.game)
                mismatches = [rejection for rejection in rejections if rejection.code == "campaign.run.mismatch"]
                if mismatches:
                    raise campaign_refused(mismatches)
                return self._db.attach_session(
                    client,
                    session_id,
                    expected_revision=held.revision,
                    campaign_id=campaign_id,
                    campaign_revision=stored.row.revision,
                    run=run,
                )

    # How a campaign changes

    @contextmanager
    def _locked(
        self, principal: Principal, campaign_id: str, expected_revision: int | None = None
    ) -> Iterator[_Stored]:
        """Take a campaign's lock and yield the campaign, and turn a conflict of the caller's write into its error."""
        with self._waiting((principal.client, campaign_id)), _write_conflicts():
            stored = self._current(principal.client, campaign_id)
            revision = stored.row.revision
            if expected_revision is not None and expected_revision != revision:
                raise conflict(
                    "revision_conflict",
                    f"The campaign is at revision {revision}, not {expected_revision}. Read the campaign and decide "
                    "whether to send the change again.",
                    revision=revision,
                )
            yield stored

    def _update(
        self, principal: Principal, stored: _Stored, draft: _Draft, *, needs_room: bool, max_bytes: int | None = None
    ) -> CampaignInfo:
        """Commit a change that affects no session."""
        return self._commit(
            principal,
            stored,
            draft,
            lambda changed: self._db.update_campaign(
                principal.client,
                stored.row.id,
                expected_revision=stored.row.revision,
                needs_room=needs_room,
                **changed,
            ),
            max_bytes=max_bytes,
        )

    def _commit(
        self,
        principal: Principal,
        stored: _Stored,
        draft: _Draft,
        write: Callable[[CampaignFields], CampaignRow],
        *,
        max_bytes: int | None = None,
    ) -> CampaignInfo:
        """Prove that a changed copy can be read back, write it, and cache what was read. Every change ends here.

        The caller has the campaign's lock. `write` stores the fields in one transaction, if the campaign still has the
        revision of `stored`.
        """
        document = save_campaign(draft.campaign)
        text = _written(document)
        if max_bytes is not None and len(text) > max_bytes:
            raise campaign_conflict("document_full")
        try:
            campaign = load_campaign(json.loads(text))
        except OsrlibError as error:
            raise _state_invalid(stored.row.id, error) from error
        return self._write(principal, campaign, draft.links, document, write)

    def _store_new(
        self, principal: Principal, draft: _Draft, write: Callable[[CampaignFields], CampaignRow]
    ) -> CampaignInfo:
        """Prove that a new campaign can be read back, write it, and cache what was read."""
        document = save_campaign(draft.campaign)
        try:
            campaign = load_campaign(json.loads(_written(document)))
        except ContentValidationError as error:
            raise stored_content_error(error, referee=principal.is_referee) from error
        return self._write(principal, campaign, draft.links, document, write)

    def _write(
        self,
        principal: Principal,
        campaign: Campaign,
        links: CampaignLinks,
        document: JsonObject,
        write: Callable[[CampaignFields], CampaignRow],
    ) -> CampaignInfo:
        changed = CampaignFields(
            name=campaign.name,
            info=public_info(campaign, links),
            links=links.model_dump(mode="json"),
            document=document,
        )
        row = write(changed)
        self._remember((principal.client, row.id), _Stored(row, campaign, links))
        return campaign_info(row)

    # The locks and the cache

    @contextmanager
    def _waiting(self, key: _Key) -> Iterator[None]:
        with self._mutex:
            slot = self._slots.setdefault(key, _Slot())
            slot.users += 1
        try:
            if not slot.lock.acquire(timeout=self._lock_timeout):
                client, campaign_id = key
                if self._db.get_campaign_revision(client, campaign_id) is None:
                    raise not_found("campaign", campaign_id)
                raise campaign_busy()
            try:
                yield
            finally:
                slot.lock.release()
        finally:
            with self._mutex:
                slot.users -= 1
                if slot.users == 0:
                    del self._slots[key]

    def _current(self, client: str, campaign_id: str) -> _Stored:
        """Return the campaign as the database has it now, from the cache if its revision is current."""
        key = (client, campaign_id)
        with self._mutex:
            cached = self._cache.get(key)
        if cached is not None and cached.row.revision == self._db.get_campaign_revision(client, campaign_id):
            self._remember(key, cached)
            return cached
        found = self._db.get_campaign_with_document(client, campaign_id)
        if found is None:
            self._forget(key)
            raise not_found("campaign", campaign_id)
        try:
            campaign = load_campaign(found.document)
        except OsrlibError as error:
            self._forget(key)
            # osrlib's message can quote the stored document, so it goes to the log and never to the caller.
            _log.error("osrlib can't load the stored campaign %s: %s", campaign_id, error)
            raise campaign_unreadable() from error
        row = CampaignRow(**{column.name: getattr(found, column.name) for column in fields(CampaignRow)})
        stored = _Stored(row, campaign, CampaignLinks.model_validate(row.links))
        self._remember(key, stored)
        return stored

    def _remember(self, key: _Key, stored: _Stored) -> None:
        """Put a campaign in the cache as the latest used, and drop the oldest past the limit."""
        with self._mutex:
            # A read doesn't take the campaign's lock, so another request can have written and cached a later
            # revision since this one read.
            cached = self._cache.get(key)
            if cached is None or cached.row.revision < stored.row.revision:
                self._cache[key] = stored
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    def _forget(self, key: _Key) -> None:
        with self._mutex:
            self._cache.pop(key, None)

    def _session(self, client: str, session_id: str) -> SessionRow:
        row = self._db.get_session(client, session_id)
        if row is None:
            raise not_found("session", session_id)
        return row


def _require_storable_clock(party: PartyState) -> None:
    if not fits_integer_column(party.clock.rounds):
        raise invalid("content_invalid", "The party's game clock is larger than the server can store.")


def _state_invalid(campaign_id: str, error: OsrlibError) -> ApiError:
    _log.warning("osrlib can't read back a change to the campaign %s: %s", campaign_id, error)
    return campaign_conflict("state_invalid")


@contextmanager
def _write_conflicts() -> Iterator[None]:
    """Turn the database's refusal of a write, which stored nothing, into the error that the caller gets."""
    try:
        yield
    except SessionInCampaign as error:
        raise session_in_campaign(error.owner.campaign_id, error.owner.relation) from error
    except WriteConflict as error:
        if error.revision is None:
            raise not_found(error.resource, error.resource_id) from error
        if error.resource == "session":
            raise session_busy(error.revision) from error
        raise campaign_busy() from error
