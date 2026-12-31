"""Games in progress: starting them, sending them commands, and reading what the players see.

The endpoints that run a game or read a running one go through the
[`SessionManager`][bxapi.session_manager.SessionManager] at `app.state.sessions`, which runs one
request at a time on each session. Session info, the session list, renaming, deleting, and saving
read and write the database directly.
"""

from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Body, Path, Query, Request, Response
from osrlib.core.classes import ClassDefinition
from osrlib.core.clock import GameClock
from osrlib.core.events import Event, Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.core.spells import SpellTemplate
from osrlib.core.validation import Rejection
from osrlib.crawl import battle, tactical
from osrlib.crawl.battle import BattleCandidate, BattleRoundPreview
from osrlib.crawl.commands import (
    ALL_COMMAND_CLASSES,
    AddMember,
    AnyCommand,
    BattleDeclaration,
    Command,
    CommandKind,
    PaymentPreview,
    SessionMode,
    TacticalAction,
)
from osrlib.crawl.events import AnyEvent, player_copy
from osrlib.crawl.session import GameSession
from osrlib.crawl.tactical import TacticalAreaPreview, TacticalDeclarationPreview, TacticalTurnPreview
from osrlib.crawl.views import PlayerView, RefereeView, build_player_view, build_referee_view
from osrlib.errors import ContentValidationError
from osrlib.messages import format_message
from pydantic import Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from bxapi.adventures import find_adventure
from bxapi.auth import CurrentPrincipal, Principal, RefereePrincipal
from bxapi.creation import find_character
from bxapi.db import SQLITE_INTEGER_MAX, Database, JsonObject, SaveRow, SessionRow
from bxapi.errors import (
    INTERNAL_ERROR,
    VALIDATION_ERROR,
    ApiError,
    conflict,
    forbidden,
    invalid,
    not_found,
    problem_responses,
    stored_content_error,
    validation_error,
)
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document
from bxapi.licensing import LINKS_LICENSE
from bxapi.maps import SentPlacement, find_setting
from bxapi.models import ApiModel, NameText, RequestModel, left_out_when_none
from bxapi.pagination import Page, PageQuery
from bxapi.parties import party_from_request
from bxapi.seeds import Seed, referee_seed
from bxapi.session_manager import MAX_PARTY_SIZE, PaymentCommand, SessionManager

__all__ = [
    "MAX_PREVIEW_CANDIDATES",
    "MAX_PREVIEW_CANDIDATE_TARGETS",
    "NAME_MAX_LENGTH",
    "AddSessionMemberRequest",
    "BattleRoundPreviewRequest",
    "CampaignIdQuery",
    "CampaignLink",
    "CampaignRunQuery",
    "Clock",
    "CommandChoice",
    "CommandOutcome",
    "CommandPreview",
    "CreateSaveRequest",
    "CreateSessionRequest",
    "EventPage",
    "RenameSessionRequest",
    "SaveInfo",
    "SessionCommands",
    "SessionInfo",
    "router",
    "save_info",
    "session_info",
]

router = APIRouter(prefix="/sessions", tags=["sessions"], route_class=IdempotentRoute)

NAME_MAX_LENGTH = 200
"""The longest session name or save label, in characters."""

type _LoggedEvent = Event | dict[str, Any]
"""An entry of a session's event log. A save from a newer osrlib can have an event type this osrlib has no class
for, and osrlib's `load_game` returns that entry as a dict."""

if TYPE_CHECKING:
    # osrlib builds `AnyCommand` and `AnyEvent` from tuples of classes at run time, so a type checker can't read
    # them as types. It checks against the base classes. FastAPI and pydantic read the unions, which validate the
    # body as the command class that matches its `command_type`, serialize every field of each event, and put every
    # command and event class in the OpenAPI document.
    CommandBody = Command
    AnyEventModel = Event
else:
    CommandBody = AnyCommand
    AnyEventModel = AnyEvent

SessionId = Annotated[
    str,
    Path(
        description="Session `id` (`ses_` followed by 22 characters), from `POST /v1/sessions`, "
        "`POST /v1/saves/{save_id}/restore`, or `GET /v1/sessions`."
    ),
]

CampaignIdQuery = Annotated[
    str | None, Query(description="Filter by the campaign's server id (`cmp_` and 22 characters), even after deletion.")
]
CampaignRunQuery = Annotated[
    int | None,
    Query(
        ge=1,
        le=SQLITE_INTEGER_MAX,
        description="Filter by run number, starting at 1. "
        "Without `campaign_id`, match that number across all your campaigns.",
    ),
]

_NOT_FOUND = "`not_found`: Your client has no session with this id. `GET /v1/sessions` lists your sessions."
_BUSY = (
    "`session_busy`: The request waited more than 5 seconds for another request running on the session and made no "
    "changes. `revision` reports the session's current revision. Retry the request."
)
_UNREADABLE = (
    "`session_unreadable`: The server's osrlib can't load the session's stored state or refuses its embedded "
    "adventure. Report the session's id and `request_id` to the server's operator."
)
_REFEREE_EVENTS = (
    "`referee_required`: A player passed `visibility=referee`. Omit `visibility` (or pass `visibility=player`) to "
    "receive player-visible events."
)
VisibilityQuery = Annotated[
    Visibility,
    Query(
        description="Event visibility filter (`player` or `referee`, defaults to `player`). `player` returns osrlib's "
        "player copy of each player-visible event, whereas `referee` returns both player and referee events as "
        "osrlib emitted them (`referee` role required)."
    ),
]
ExpectedRevisionQuery = Annotated[
    int | None,
    Query(
        ge=0,
        description="Require the session to be at this exact `revision` (0 or greater) before running the "
        "command. Returns 409 `revision_conflict` if another command was already accepted. Omit to run at the "
        "current revision.",
    ),
]
IncludeQuery = Annotated[
    Literal["view"] | None,
    Query(
        description="Pass `view` to include the updated `PlayerView` in the response's `view` field, built while "
        "still holding the session lock at the returned `revision` (replacing a separate "
        "`GET /v1/sessions/{session_id}/view` call). Omit to leave `view` out of the response.",
    ),
]
_REVISION_CONFLICT = (
    "`revision_conflict`: `expected_revision` doesn't match the session's current `revision` (reported in "
    "`revision`). Nothing ran. Refresh `GET /v1/sessions/{session_id}/view` before deciding whether to send a new "
    "command."
)
_COMMAND_BUSY = (
    "`session_busy`: The request waited more than 5 seconds for the session lock, or another server process updated "
    "the session concurrently. Nothing took effect, and `revision` reports the current revision. If you passed "
    "`expected_revision`, check `GET /v1/sessions/{session_id}` first and retry only when `revision` still matches "
    "`expected_revision`. Otherwise retry directly."
)
_REFEREE_COMMAND = (
    "`referee_command`: A player sent a referee command (`command_type` identifies it). Check "
    "`GET /v1/sessions/{session_id}/commands` for commands your role may send. Schema validation runs "
    "first, so a malformed referee command returns 422 `validation_error` instead."
)
_REFEREE_MEMBER = (
    "`referee_member`: A player's command orders a member whose orders only the referee gives, such as a companion "
    "listed in the player view's `companions`. `member_id` has the first such member the command orders. Nothing ran. "
    "Send the command with a `referee` key, or wait until the referee gives the member's orders to a player character."
)
_REFEREE_PREVIEW = (
    "`referee_required`: A player passed `visibility=referee`. Omit `visibility`, or pass `visibility=player`, for "
    "the players' preview."
)
PreviewVisibilityQuery = Annotated[
    Visibility,
    Query(
        description="Who the preview is for (`player` or `referee`, defaults to `player`). `player` offers no choices "
        "for a companion the referee controls, whose sheet the players don't see, and answers a choice you send for "
        "one with the rejection `party.control.referee_controls`. `referee` judges every member (`referee` role "
        "required). The two are the same in a party with no such companion."
    ),
]
_NOT_TACTICAL = (
    "`wrong_mode`: The session isn't in `tactical` mode (`mode` reports its mode, and `required_mode` is "
    "`tactical`). Read `GET /v1/sessions/{session_id}/view` and call this operation only while `mode` is "
    "`tactical`."
)
_PARTY_FULL = (
    "`party_invalid`: The command adds a member (`add_member`, `enrol_recruit`, `offer_retainer`, `rejoin`, "
    "`join_party`, or a `hold_until_encounter_ends` with a `join_party`) and the party already has 20 members or "
    "more, or a `carry_on` names more than 20 characters. A companion whose `join_party` is held until the encounter "
    "ends counts as a member. A `leave_behind` also gets this code when 100 or more characters wait in town, "
    "unless the party has fallen. Use `rejoin` to bring someone back first. "
    "The server checks the party's size before osrlib checks the command, so a full party gets this code in any mode. "
    "Nothing ran, and `revision` stays as it was. To make room, dismiss a retainer with `dismiss_retainer`, take a "
    "dead member out with `leave_behind` in town, or have the referee send `remove_member`."
)


# Models


class Clock(ApiModel):
    """The party's elapsed game time across adventures, saves, and restores."""

    rounds: int
    """Total elapsed time in 10-second combat rounds."""
    turns: int
    """Total elapsed time in whole 10-minute exploration turns (`rounds` divided by 60)."""
    days: int
    """Total elapsed time in whole 24-hour days (`rounds` divided by 8,640)."""

    @classmethod
    def from_rounds(cls, rounds: int) -> Clock:
        """Return the clock for a number of rounds, with the turns and days that osrlib's `GameClock` counts."""
        clock = GameClock(rounds=rounds)
        return cls(rounds=clock.rounds, turns=clock.turns, days=clock.days)


class CampaignLink(ApiModel):
    """The campaign and run that a session or save belongs to."""

    id: str
    """Server id of the campaign, even if you deleted it after opening the run."""
    run: int
    """Run number within that campaign, starting at 1."""


class SessionInfo(ApiModel):
    """Metadata for a game session, returned by session list, create, get, rename, and restore operations."""

    id: str
    """Session identifier (`ses_` followed by 22 characters)."""
    name: str
    """Display name of the session. Defaults to `adventure_name` and can be updated via
    `PATCH /v1/sessions/{session_id}`."""
    campaign: CampaignLink | None
    """The run this session belongs to, including a link you restored from a save or a referee attached.
    A promotion with `keep: "adventure"` links this session to run 1. Otherwise the link stays unchanged.
    `null` for a session with no link."""
    promoted_to: str | None
    """The id of the latest campaign you started from this session, even if you deleted it. `null` if you
    haven't promoted this session. Each session you restore starts with `null`."""
    adventure_id: str | None
    """Adventure identifier that started the session, or `null` for a session from an imported save
    or an adventure in an imported campaign.
    Play continues unaffected if `adventure_id` is `null` or you deleted the original adventure,
    because each session embeds a copy of the adventure."""
    adventure_name: str
    """Title of the session's embedded adventure."""
    mode: SessionMode
    """Current session mode (`town`, `traveling`, `exploring`, `encounter`, `battle`, `tactical`, `returning`,
    `game_over`, `victory`, or `left`) after the last accepted command. `traveling` is the road between the places of
    an adventure that has a map, and `left` follows an accepted `leave_adventure`. Check `mode` after every battle
    command. A fight on a wilderness hex can start in `battle` and continue on a grid in `tactical`."""
    ended: bool
    """Whether the session is in a terminal mode (`game_over`, `victory`, or `left`)."""
    revision: int
    """Count of accepted command requests in this session. Starts at 0 when you start a standalone game,
    open a run, or restore a save."""
    clock: Clock
    """The party's elapsed game time, including time in earlier runs."""
    schema_version: int
    """osrlib save document schema version of the stored session."""
    engine_version: str
    """osrlib version string that last wrote the session."""
    ruleset: Ruleset
    """Optional rules the session plays under, as osrlib's `Ruleset`, with its defaults filled in. Only
    `winning_town` is missing at its default, `"home"`. A session keeps its ruleset for life. Read `referee` to learn
    whether the game has a referee: with `"absent"`, the players give every member's orders and no command gets 403
    `referee_member`. Read `combat_mode` to learn whether fights can use a grid, and
    `companion_control` for who gives a new companion's orders."""
    created_at: str
    """UTC timestamp when the server created the session, in RFC 3339 format such as
    `"2026-11-20T22:01:05Z"`."""
    updated_at: str
    """UTC timestamp of the last accepted command (RFC 3339 format), or `created_at` when `revision`
    is 0. Renaming the session leaves `updated_at` unchanged."""


class SaveInfo(ApiModel):
    """Metadata for a saved game snapshot, without its referee-only save document."""

    id: str
    """Save identifier (`sav_` followed by 22 characters). Pass to `POST /v1/saves/{save_id}/restore`
    or `GET /v1/saves/{save_id}`."""
    session_id: str | None
    """Source session `id` that produced the save (even if you later deleted that session), or
    `null` when imported via `POST /v1/saves/import`."""
    campaign: CampaignLink | None
    """The session's campaign link when you saved it, or `null` for an unlinked session or an imported save."""
    adventure_id: str | None
    """The session's `adventure_id` when you saved it, even if you later deleted the adventure. An imported
    save has `null`, as does a save from a session that has no `adventure_id`."""
    adventure_name: str
    """Title of the adventure embedded in the save."""
    label: str | None
    """Optional human-readable label (1 to 200 characters), or `null` when unlabeled."""
    mode: SessionMode
    """Session mode when you saved the session."""
    clock: Clock
    """Elapsed in-game time when you saved the session."""
    created_at: str
    """UTC timestamp when the server stored the save, in RFC 3339 format such as
    `"2026-11-20T22:01:05Z"`."""


class CreateSessionRequest(RequestModel):
    """Adventure, party, and optional map, ruleset and seed for starting a session.

    Provide either `character_ids` or `party_document`, never both.
    """

    adventure_id: str = Field(min_length=1, max_length=128)
    """Adventure `id` from `GET /v1/adventures` or `POST /v1/adventures`, such as `"builtin-barrow"`."""
    setting_id: str | None = Field(default=None, min_length=1, max_length=128)
    """Referee only. Map `id` from `GET /v1/settings` or `POST /v1/settings`. Send it with `placement` to
    replace any map in the adventure. Omit both to play the adventure as written."""
    placement: SentPlacement | None = None
    """Referee only. A placement identifies the home town and dungeon entrances on the map. Set `town` to the town's
    id and `dungeons` to the entrance sites by dungeon id. The server refuses unknown fields."""
    character_ids: list[str] | None = Field(default=None, max_length=MAX_PARTY_SIZE)
    """Stored character `id` values from `POST /v1/characters` or `GET /v1/characters` (1 to 20
    entries), in marching order with the front rank first. Required unless `party_document` is set.
    Sessions copy each character, so listing the same `id` twice creates two independent copies with
    distinct member and item instance ids."""
    party_document: JsonObject | None = None
    """Referee only. Party document envelope (`kind` set to `"party"`, `schema_version`,
    `engine_version`, and `payload.characters` with 1 to 20 characters) as written by osrlib's
    `party_to_document`. Mutually exclusive with `character_ids`."""
    name: NameText | None = Field(default=None, min_length=1, max_length=NAME_MAX_LENGTH)
    """Optional session display name, 1 to 200 characters without control characters. Defaults to the
    adventure's `name` when omitted or `null`."""
    ruleset: Ruleset | None = None
    """Optional B/X house-rule overrides as osrlib's `Ruleset`. Any omitted field uses the standard
    1981 B/X rule as written. `combat_mode` is `"abstract"` by default. Set it to `"tactical"` to use a grid of
    5-foot squares from the start of a dungeon fight or when a group willing to fight comes within 120 feet
    of a living member on a wilderness hex. `tactical_side_turns` and `back_stab_engaged_foe` apply only on
    the grid. Set `referee` to `"absent"` for a game with no referee. Players then give every member's
    orders. This also sets
    `companion_control` to `"player"`. In a game with a referee, `companion_control` is `"referee"` by
    default, and `"player"` gives each companion who joins from the adventure to a player character."""
    seed: Seed | None = None
    """Referee only. Master random seed (0 to 2^53 - 1) for every roll in the session. Omit to let
    the server draw a random seed. Never returned outside a referee save document."""

    @model_validator(mode="after")
    def _one_party(self) -> CreateSessionRequest:
        if (self.character_ids is None) == (self.party_document is None):
            raise ValueError("send either character_ids or party_document, and not both")
        return self


class RenameSessionRequest(RequestModel):
    """New display name for `PATCH /v1/sessions/{session_id}`."""

    name: NameText = Field(min_length=1, max_length=NAME_MAX_LENGTH)
    """New session name, 1 to 200 characters without control characters such as tabs or newlines."""


class CreateSaveRequest(RequestModel):
    """Optional request body for `POST /v1/sessions/{session_id}/saves`."""

    label: NameText | None = Field(default=None, min_length=1, max_length=NAME_MAX_LENGTH)
    """Optional label for save menus, 1 to 200 characters without control characters, or `null` (the
    default) for an unlabeled save."""


class AddSessionMemberRequest(RequestModel):
    """The stored character that joins the party on `POST /v1/sessions/{session_id}/members`."""

    character_id: str
    """Stored character `id` (`chr_` followed by 22 characters) from `POST /v1/characters`,
    `POST /v1/characters/import`, or `GET /v1/characters`. The session adds a copy, and the stored
    character stays as it is."""


MAX_PREVIEW_CANDIDATES = 64
"""The most candidates one battle round preview judges."""
MAX_PREVIEW_CANDIDATE_TARGETS = 256
"""The most candidate and target pairs one battle round preview judges, counted over every candidate's `target_ids`."""


class BattleRoundPreviewRequest(RequestModel):
    """The planned declarations and the candidate actions for `POST /v1/sessions/{session_id}/battle-round/preview`."""

    declarations: list[BattleDeclaration]
    """osrlib `BattleDeclaration` objects, at most one for each member ID in `encounter.declarers` of the player view,
    in any order. Pass any subset of the declarers, including none (`[]`)."""
    candidates: list[BattleCandidate] = Field(default=[], max_length=MAX_PREVIEW_CANDIDATES)
    """osrlib `BattleCandidate` objects: the actions a member could declare, each to be judged at every id in its
    `target_ids`. The response's `candidates` has one judgement for each, in the order you send them. Omit the field,
    or send `[]`, for a preview without candidates. At most 64 entries, with at most 256 target IDs counted over every
    candidate's `target_ids`.

    Build each candidate from a declaration that leaves its target out: set `declaration` to a `BattleDeclaration`
    for a member in `encounter.declarers`, with the field that `target_field` names left at its default
    (`target_group_id` `null`, or `targets` empty). Set `target_field` to `"target_group_id"` to judge group IDs from
    `encounter.groups`, or to `"targets"` to judge member, monster, or NPC IDs, and list the IDs in `target_ids`
    with none repeated."""

    @field_validator("candidates")
    @classmethod
    def _candidate_targets_fit(cls, candidates: list[BattleCandidate]) -> list[BattleCandidate]:
        pairs = sum(len(candidate.target_ids) for candidate in candidates)
        if pairs > MAX_PREVIEW_CANDIDATE_TARGETS:
            raise ValueError(
                f"the candidates list {pairs} target ids in all, and a preview judges at most "
                f"{MAX_PREVIEW_CANDIDATE_TARGETS}"
            )
        return candidates


class CommandChoice(ApiModel):
    """One command legal in the session's current mode for the caller's role."""

    command_type: str
    """Command discriminator value, such as `"move_party"`. Pass to
    `GET /v1/rules/commands/{command_type}` for its body schema or send in
    `POST /v1/sessions/{session_id}/commands`."""
    kind: CommandKind
    """Who may send the command: `"play"` (any caller) or `"referee"` (`referee` role only)."""


class SessionCommands(ApiModel):
    """Mode, revision, and legal commands for a session."""

    mode: SessionMode
    """Current session mode."""
    revision: int
    """Current session revision. Pass as `expected_revision` on
    `POST /v1/sessions/{session_id}/commands` to guard against concurrent moves."""
    commands: list[CommandChoice]
    """Commands legal in `mode` under the session's ruleset for your API key's role, in osrlib's catalog order
    (`player` keys receive only `play` commands). Execution can still return `accepted: false` when an in-world
    condition blocks the move."""


class CommandOutcome(ApiModel):
    """Result of a command on `POST /v1/sessions/{session_id}/commands` or `POST /v1/sessions/{session_id}/members`."""

    accepted: bool
    """Whether osrlib accepted and applied the command. When `false`, the session state and
    `revision` are unchanged."""
    rejections: list[Rejection]
    """Rule rejections (`code` and `params`) explaining why `accepted` is `false`, or `[]` when
    `accepted` is `true`."""
    events: list[AnyEventModel]
    """Ordered events emitted by the command and any triggered adventure logic, filtered to the
    requested `visibility` (`player` by default). For `player`, each is osrlib's player copy of the
    event, with the fields that can contain an id the adventure's author wrote blanked, such as a
    `monster_defeated` event's `template_id` and `xp`. For `referee`, each is the event as osrlib
    emitted it."""
    messages: list[str]
    """Human-readable English summary line for each entry in `events`, in matching order, formatted
    by osrlib's `format_message` from that entry, so a player's line names no blanked id."""
    mode: SessionMode
    """Session mode after the command. Check it after every command in a fight. On a wilderness hex, switch
    from whole rounds to individual turns if `battle` changes to `tactical`."""
    ended: bool
    """Whether `mode` is terminal (`game_over`, `victory`, or `left`)."""
    revision: int
    """Session revision after the command (incremented by 1 when `accepted` is `true`)."""
    view: PlayerView | SkipJsonSchema[None] = left_out_when_none()
    """Updated `PlayerView` at `revision` (matching `GET /v1/sessions/{session_id}/view`), with
    known map features and encounter member IDs, included only when the request passes
    `include=view`."""


class CommandPreview(ApiModel):
    """What a session would answer for a command now, from `POST /v1/sessions/{session_id}/commands/preview`."""

    rejections: list[Rejection]
    """The rejections (`code` and `params`) that `POST /v1/sessions/{session_id}/commands` would return for the
    command now, in the same order. An empty list means the session would accept the command."""
    revision: int
    """Session revision that the preview judged the command at. The preview leaves it unchanged. Pass it as
    `expected_revision` when you send the command, so the command runs only if nothing has changed since the
    preview."""


class EventPage(ApiModel):
    """Slice of a session's chronological event log for one visibility level."""

    events: list[AnyEventModel | JsonObject]
    """Events after the first `after` events of the requested `visibility`, oldest first. For
    `player`, each is osrlib's player copy of the logged event, with the fields that can contain an id
    the adventure's author wrote blanked, and an event written by a newer osrlib version without a
    local model class is a JSON object with only its `event_type`, `code`, and `visibility`. For
    `referee`, each is the event as logged, and an event without a local model class is the raw JSON
    object."""
    messages: list[str]
    """Human-readable English line for each entry in `events` (or the event's `code` for unrecognized
    event classes)."""
    next_after: int
    """Cursor value to pass as `after` on the next request to read subsequent events (`after` plus
    `len(events)`)."""
    total: int
    """Total number of events of the requested `visibility` currently in the session log."""


def _campaign_link(row: SessionRow | SaveRow) -> CampaignLink | None:
    if row.campaign_id is None or row.campaign_run is None:
        return None
    return CampaignLink(id=row.campaign_id, run=row.campaign_run)


def session_info(row: SessionRow) -> SessionInfo:
    """Return the session info for a row of the `sessions` table.

    Args:
        row: The session's row.

    Returns:
        The info.
    """
    mode = SessionMode(row.mode)
    return SessionInfo(
        id=row.id,
        name=row.name,
        campaign=_campaign_link(row),
        promoted_to=row.promoted_to,
        adventure_id=row.adventure_id,
        adventure_name=row.adventure_name,
        mode=mode,
        ended=mode.terminal,
        revision=row.revision,
        clock=Clock.from_rounds(row.clock_rounds),
        schema_version=row.schema_version,
        engine_version=row.engine_version,
        ruleset=Ruleset.model_validate(row.ruleset),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def save_info(row: SaveRow) -> SaveInfo:
    """Return the save info for a row of the `saves` table.

    Args:
        row: The save's row.

    Returns:
        The info.
    """
    return SaveInfo(
        id=row.id,
        session_id=row.session_id,
        campaign=_campaign_link(row),
        adventure_id=row.adventure_id,
        adventure_name=row.adventure_name,
        label=row.label,
        mode=SessionMode(row.mode),
        clock=Clock.from_rounds(row.clock_rounds),
        created_at=row.created_at,
    )


def _db(request: Request) -> Database:
    return request.app.state.db


def _sessions(request: Request) -> SessionManager:
    return request.app.state.sessions


def _require_visibility(visibility: Visibility, principal: Principal, *, of: str = "events") -> None:
    if visibility is Visibility.REFEREE and not principal.is_referee:
        raise forbidden("referee_required", f"Only an API key with the referee role can read referee {of}.")


def _shown(events: Iterable[_LoggedEvent], visibility: Visibility) -> list[_LoggedEvent]:
    """Return the events a caller with `visibility` may see, in log order.

    The `after` cursor of `GET /v1/sessions/{session_id}/events` counts these events. For player
    visibility, they're exactly the events for which osrlib's `player_copy` returns a copy.
    """
    if visibility is Visibility.REFEREE:
        return list(events)
    return [
        event
        for event in events
        if (event.visibility if isinstance(event, Event) else event.get("visibility")) == Visibility.PLAYER
    ]


def _sent(events: Iterable[_LoggedEvent], visibility: Visibility) -> list[_LoggedEvent]:
    """Return what the server sends a caller with `visibility` for some events, in order.

    A referee gets every event from the loaded game. A player gets osrlib's `player_copy` of each player
    event, which blanks the fields that can contain an id the adventure's author wrote, and nothing
    for a referee event.
    """
    if visibility is Visibility.REFEREE:
        return list(events)
    return [copy for event in events if (copy := player_copy(event)) is not None]


def _message(event: _LoggedEvent) -> str:
    return format_message(event) if isinstance(event, Event) else str(event.get("code", ""))


def _require_mode(game: GameSession, mode: SessionMode) -> None:
    """Raise the 409 `wrong_mode`, with the session's `mode` and the `required_mode`, unless the session is in `mode`.

    osrlib keeps a battle's state on `GameSession.battle` in both `battle` and `tactical` mode, so the mode, and not
    the battle, says which previews the session can answer.
    """
    if game.mode is not mode:
        raise conflict(
            "wrong_mode",
            f"The session is in {game.mode.value!r} mode, not {mode.value!r}.",
            mode=game.mode.value,
            required_mode=mode.value,
        )


def _referee_command(command: Command) -> ApiError:
    """Build the 403 for a player who sends a command that only a referee may send."""
    command_type = command.command_type
    return forbidden(
        "referee_command",
        f"Only an API key with the referee role can send {command_type!r}.",
        command_type=command_type,
    )


def _require_sender(command: Command, principal: Principal) -> None:
    """Raise the 403 for a player who sends a referee command, or a play command with a `source`."""
    if command.command_kind is CommandKind.REFEREE and not principal.is_referee:
        raise _referee_command(command)
    if command.source is not None and not principal.is_referee:
        raise forbidden("referee_required", "Only an API key with the referee role can set a command's source.")


def _carried_spells(game: GameSession) -> Iterator[SpellTemplate]:
    """Yield the definitions of spells from other adventures in the parts of the game's state that are in play.

    osrlib has no public function that returns them. The parts are the party's state, the adventure's own, the state of
    the adventure's town, or of every town on its map, and the state of its map. `setting_state` can also have towns
    and maps of other adventures, whose spells this game doesn't use.
    """
    setting = game.adventure.setting
    if setting is None:
        places = [state for key, state in game.setting_state.towns.items() if key == game.adventure_state.key]
    else:
        # The key of a town on a map is `<setting>:<town>`.
        towns = [state for key, state in game.setting_state.towns.items() if key.startswith(f"{setting.id}:")]
        places = [*towns, *(state for key, state in game.setting_state.regions.items() if key == setting.id)]
    for state in (game.party_state, game.adventure_state, *places):
        yield from state.spells


def _require_order(principal: Principal, command: Command) -> Callable[[GameSession], None]:
    """Return the check that raises the 403 for a player who orders a member whose orders only the referee gives.

    osrlib's `GameSession.command_permission` decides. The player role stands for all the players at once, so the
    server asks only whether some player may send the command, and never which one. The check reads who controls each
    member, so the session manager calls it under the session's lock.
    """

    def require(game: GameSession) -> None:
        if principal.is_referee:
            return
        permission = game.command_permission(command)
        if permission.allowed:
            return
        refused = [rejection for rejection in permission.rejections if "character" in rejection.params]
        if not refused:
            raise _referee_command(command)
        member_id = refused[0].params["character"]
        raise forbidden(
            "referee_member",
            f"Only an API key with the referee role can order {member_id!r}.",
            member_id=member_id,
            rejections=[rejection.model_dump(mode="json") for rejection in refused],
        )

    return require


def _run(
    request: Request,
    principal: Principal,
    session_id: str,
    command: Command,
    *,
    expected_revision: int | None,
    visibility: Visibility,
    include: Literal["view"] | None,
) -> CommandOutcome:
    """Execute a command on a session and return its outcome, with the events that `visibility` shows."""
    executed = _sessions(request).execute(
        principal.client,
        session_id,
        command,
        expected_revision=expected_revision,
        with_view=include == "view",
        authorize=_require_order(principal, command),
    )
    shown = [event for event in _sent(executed.result.events, visibility) if isinstance(event, Event)]
    return CommandOutcome(
        accepted=executed.result.accepted,
        rejections=list(executed.result.rejections),
        events=shown,
        messages=[format_message(event) for event in shown],
        mode=executed.mode,
        ended=executed.mode.terminal,
        revision=executed.revision,
        view=executed.view,
    )


# Endpoints


@router.post(
    "",
    status_code=201,
    summary="Start a session",
    response_description="New session info in `town` mode at revision 0.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: A player sent `seed`, `party_document`, `setting_id` or `placement`. "
                "Omit those fields and send `character_ids`, or call with a `referee` key."
            ],
            404: [
                "`not_found`: Your client has no adventure, setting or character matching an id in the request. "
                "Check `resource` and `id` against `GET /v1/adventures`, `GET /v1/settings` or `GET /v1/characters`."
            ],
            409: [
                "`version_unsupported`: The stored adventure, the stored setting you chose for the placement, a stored "
                "character or `party_document` uses a schema version newer than the server supports. Use documents "
                "that match the `schema_version` in `GET /v1/meta` or ask the operator to upgrade the server."
            ],
            422: [
                VALIDATION_ERROR
                + " Sending both `character_ids` and `party_document`, sending neither, or passing more than 20 "
                "`character_ids` returns this code too. Send `setting_id` and `placement` together or omit both. "
                "Use four digits for a hex address, such as `0201`.",
                "`party_invalid`: osrlib refuses the party (such as an empty `character_ids` list, or two members who "
                "share the same id), or `party_document` has more than 20 characters. `rejections` has osrlib's "
                "reasons when it refuses to start the game.",
                "`content_invalid`: `party_document` isn't a valid party document, or the server's osrlib refuses a "
                "stored adventure or a stored character that an older osrlib version accepted, such as a character "
                "whose custom class casts from two spell lists. Only a referee gets osrlib's message "
                "and field errors about a stored adventure. Players get a fixed message and any player-visible "
                "rejections. Fix the party document, upload a fixed adventure via "
                "`POST /v1/adventures` and start the session with the new `adventure_id`, or import a fixed character "
                "via `POST /v1/characters/import` and send its new id. A setting or placement that osrlib refuses, "
                "a site outside the map or an unknown placement field also gets this code. Check the map and fix "
                "any unknown fields with `POST /v1/adventures/{adventure_id}/placement-checks`.",
            ],
        }
    ),
)
@accepts_document
def create_session(request: Request, principal: CurrentPrincipal, body: CreateSessionRequest) -> SessionInfo:
    """Start a new game session of an adventure with a party of 1 to 20 characters, in `town` mode at revision 0.

    Take `adventure_id` from `GET /v1/adventures` (every server includes `builtin-barrow`) and `character_ids` from
    `POST /v1/characters` or `GET /v1/characters`. Save the returned `id`, then call
    `GET /v1/sessions/{session_id}/commands` for legal actions, `POST /v1/sessions/{session_id}/commands` to act, and
    `GET /v1/sessions/{session_id}/view` to render the screen.

    After the session ends, you can start a campaign with `POST /v1/sessions/{session_id}/campaign`. A referee
    can send `keep: "adventure"` to record this session as the first closed run and keep the adventure's progress,
    towns, chart and map. Open a run with `last_run.key` to return. Either role can send `keep: "party"` to leave
    the adventure, its progress, the towns and the chart behind.

    Either role can play the adventure with any map it includes. A referee can supply a map by sending
    `setting_id` and `placement` together. A placement identifies the adventure's home town and dungeon entrances
    on that map. The pair replaces any map and placement in the adventure for this session and its saves.

    If the placement contains an unknown field, the server refuses the request with 422 `content_invalid`.
    A misspelled `charted` could reveal a hidden dungeon. Check the placement first with
    `POST /v1/adventures/{adventure_id}/placement-checks` and correct every field in `unknown_fields`.

    Sessions copy their party members and adventure at start, so play never mutates stored characters or adventures.
    A referee may pass `party_document` (up to `BXAPI_MAX_BODY_BYTES`, 8,388,608 bytes by default) instead of
    `character_ids`, and may choose `seed`. The server also draws a separate secret key for opaque player feature
    handles. It never exposes `seed` or that key outside `GET /v1/saves/{save_id}/document`.
    """
    seed = referee_seed(body.seed, principal)
    if body.party_document is not None and not principal.is_referee:
        raise forbidden(
            "referee_required", "Only an API key with the referee role can start a session from a party document."
        )
    db = _db(request)
    setting = placement = None
    if body.setting_id is not None or body.placement is not None:
        if not principal.is_referee:
            raise forbidden("referee_required", "Only a referee can choose a session's map and placement.")
        if body.setting_id is None or body.placement is None:
            missing = "setting_id" if body.setting_id is None else "placement"
            raise validation_error(
                [{"type": "missing", "loc": ("body", missing), "msg": "Send setting_id and placement together."}]
            )
        placement = body.placement.known()
        setting = find_setting(db, principal, body.setting_id)
    adventure = find_adventure(db, principal, body.adventure_id)
    party = party_from_request(db, principal, character_ids=body.character_ids, party_document=body.party_document)
    try:
        row = _sessions(request).start(
            principal.client,
            name=body.name,
            adventure_id=body.adventure_id,
            adventure=adventure,
            party=party,
            seed=seed,
            ruleset=body.ruleset,
            setting=setting,
            placement=placement,
        )
    except ContentValidationError as error:
        error.add_note(f"adventure {body.adventure_id}")
        raise stored_content_error(error, referee=principal.is_referee) from error
    return session_info(row)


@router.get("", summary="List the sessions", response_description="A page of session info, newest first.")
def list_sessions(
    request: Request,
    principal: CurrentPrincipal,
    page: PageQuery,
    mode: Annotated[
        SessionMode | None,
        Query(
            description="Filter to sessions in this mode (`town`, `traveling`, `exploring`, `encounter`, `battle`, "
            "`tactical`, `returning`, `game_over`, `victory`, or `left`). Omit to return sessions in all modes."
        ),
    ] = None,
    campaign_id: CampaignIdQuery = None,
    campaign_run: CampaignRunQuery = None,
) -> Page[SessionInfo]:
    """Return a page of your client's sessions, ordered newest first.

    Use this list for a game-selection menu, passing `mode` to filter (for example, `victory` for completed wins).
    Filter by `campaign_id`, `campaign_run`, or both to find sessions of a campaign, including restored copies.
    Each session matches every filter you pass. The server reads stored metadata without waiting for a session lock.
    """
    rows = _db(request).list_sessions(
        principal.client,
        limit=page.limit,
        offset=page.offset,
        mode=None if mode is None else mode.value,
        campaign_id=campaign_id,
        campaign_run=campaign_run,
    )
    return Page(items=[session_info(row) for row in rows.items], total=rows.total, limit=page.limit, offset=page.offset)


@router.get(
    "/{session_id}",
    summary="Get a session",
    response_description="Session metadata.",
    responses=problem_responses({404: [_NOT_FOUND]}),
)
def get_session(request: Request, principal: CurrentPrincipal, session_id: SessionId) -> SessionInfo:
    """Return metadata for one session, including its campaign link, mode, revision, and clock.

    Reads the `sessions` table directly without waiting on the session lock. Poll `revision` (with `If-None-Match`)
    to check whether another request advanced the game. To render what the players see in play, call
    `GET /v1/sessions/{session_id}/view`.
    """
    row = _db(request).get_session(principal.client, session_id)
    if row is None:
        raise not_found("session", session_id)
    return session_info(row)


@router.patch(
    "/{session_id}",
    summary="Rename a session",
    response_description="Updated session metadata.",
    responses=problem_responses({404: [_NOT_FOUND]}),
)
def rename_session(
    request: Request, principal: CurrentPrincipal, session_id: SessionId, body: RenameSessionRequest
) -> SessionInfo:
    """Update a session's display `name` without modifying game state, `revision`, or `updated_at`."""
    db = _db(request)
    row = (
        db.get_session(principal.client, session_id)
        if db.rename_session(principal.client, session_id, body.name)
        else None
    )
    if row is None:
        raise not_found("session", session_id)
    return session_info(row)


@router.delete(
    "/{session_id}",
    status_code=204,
    summary="Delete a session",
    response_description="The server deleted the session. The response has no body.",
    responses=problem_responses({404: [_NOT_FOUND]}),
)
def delete_session(request: Request, principal: CurrentPrincipal, session_id: SessionId) -> Response:
    """Delete a session and reclaim its bytes in your client's storage quota (`GET /v1/meta`).

    Saves created from this session remain intact: they keep `session_id` for filtering via
    `GET /v1/saves?session_id=` and can still start new sessions via `POST /v1/saves/{save_id}/restore`. Repeating a
    completed delete returns 404 `not_found`.
    """
    if not _db(request).delete_session(principal.client, session_id):
        raise not_found("session", session_id)
    _sessions(request).forget(principal.client, session_id)
    return Response(status_code=204)


@router.get(
    "/{session_id}/commands",
    summary="List the commands that are legal in a session now",
    response_description="Current `mode`, `revision`, and legal commands for your role.",
    responses=problem_responses({404: [_NOT_FOUND], 409: [_BUSY], 500: [INTERNAL_ERROR, _UNREADABLE]}),
)
def list_session_commands(request: Request, principal: CurrentPrincipal, session_id: SessionId) -> SessionCommands:
    """Return the session's current `mode`, `revision`, and the commands legal in that mode for your API key's role.

    Call this operation to populate an action menu. Inspect `GET /v1/rules/commands/{command_type}` for a command's
    fields, then submit the command to `POST /v1/sessions/{session_id}/commands`. `player` keys receive only `play`
    commands, whereas `referee` keys receive both `play` and `referee` commands.

    The list is for the session's own ruleset, which can make a command legal in more modes than its `allowed_modes`
    in `GET /v1/rules/commands` lists. With the ruleset option `readying_takes_action` off, `ready_item` is legal in
    `battle` and `tactical` mode as well as `encounter` mode. With `combat_mode` set to `"tactical"`, a referee
    can also send `set_battlefield` in `battle` mode on a hex. A command outside its allowed modes gets
    `session.command.wrong_mode`.

    The server reads the session under the session lock, so `mode`, `revision`, and `commands` describe the same
    state. A listed command can still return `accepted: false` when executed if an in-world check fails (such as
    walking into a wall with `move_party`). Pass the returned `revision` as `expected_revision` when sending the
    command to prevent acting on stale state.
    """

    def legal(game: GameSession) -> tuple[SessionMode, list[CommandChoice]]:
        choices = []
        for command_class in ALL_COMMAND_CLASSES:
            command_type = command_class.model_fields["command_type"].default
            kind = command_class.command_kind
            in_mode = game.mode in command_class.allowed_modes_under(game.ruleset)
            if in_mode and (principal.is_referee or kind is CommandKind.PLAY):
                choices.append(CommandChoice(command_type=command_type, kind=kind))
        return game.mode, choices

    read = _sessions(request).snapshot(principal.client, session_id, legal)
    mode, choices = read.value
    return SessionCommands(mode=mode, revision=read.revision, commands=choices)


@router.post(
    "/{session_id}/commands",
    dependencies=[LINKS_LICENSE],
    summary="Send a command to a session",
    response_description="Command outcome, with the updated player-visible session view when `include=view` "
    "(`accepted: false` with `rejections` when refused by the B/X rules).",
    responses=problem_responses(
        {
            403: [
                _REFEREE_COMMAND,
                _REFEREE_MEMBER,
                "`referee_required`: A player passed `visibility=referee` or set a non-`null` `source` on the "
                "command. Omit both.",
            ],
            404: [_NOT_FOUND],
            409: [_REVISION_CONFLICT, _COMMAND_BUSY],
            422: [
                VALIDATION_ERROR + " Missing or unknown `command_type` values return this code too.",
                _PARTY_FULL,
            ],
            500: [
                INTERNAL_ERROR,
                _UNREADABLE,
            ],
        }
    ),
)
def send_command(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    command: CommandBody,
    expected_revision: ExpectedRevisionQuery = None,
    visibility: VisibilityQuery = Visibility.PLAYER,
    include: IncludeQuery = None,
) -> CommandOutcome:
    """Execute one osrlib command, such as `{"command_type": "move_party", "direction": "north"}`.

    Select the command variant with `command_type` (up to 65,536 bytes). `GET /v1/sessions/{session_id}/commands`
    lists commands legal in the current mode for your role, and `GET /v1/rules/commands/{command_type}` returns each
    command's JSON Schema. Command models ignore unknown fields. Display `messages` to the player and update your UI
    from `view` (pass `include=view` to receive `PlayerView` alongside `revision` in one atomic response, or call
    `GET /v1/sessions/{session_id}/view`).

    Mapping `PlayerView` fields into common multi-field commands:

    - **Town purchases (`purchase_equipment`):** Pass a party member's `party[i].id` (such as `"character-0001"`) as
      `character_id` and repeat equipment `id` values in `item_ids` once per purchase lot (unlike `purchases` on
      `POST /v1/characters`, which takes `{item_id, quantity}` objects). The buyer's purse pays first, and then the
      other purses in marching order, the dead included. A companion the referee controls pays nothing. The view's
      `town_healing_funds_gp` is the most the party can pay for equipment too, and a higher price gets
      `items.purchase.insufficient_funds`. The `item_acquired` event lists one id per unit in `item_ids`.
      One `"torch"` in the command buys six torches for 1 gp, so the event lists `"torch"` six times and
      `item_quantities` has `{"torch": 6}`. When another purse contributes, `payers` and `payments_cp`
      list who paid and how much in copper pieces, in the same order. Use `payments_gp` only when every share
      is a whole number of gold pieces. For the exact shares before you buy, send the command to
      `POST /v1/sessions/{session_id}/payment/preview`.
    - **Town services:** A town can lack a shop, a treasure buyer, a money changer, a temple, or a hiring hall. The
      view's `town_service_kinds` lists the ones it has, and a command that needs another gets
      `town.service.not_offered`. `town_service` in `GET /v1/rules/commands` is the kind that each command needs.
    - **Selling treasure (`sell_treasure`):** Pass the instance ids of gems and jewellery in `item_ids`. The view's
      `town_sell_rejections` has the reasons a piece can't be sold, such as `town.sell.still_needed` for one the
      adventure still needs. One refused piece refuses the whole sale, so leave those pieces out.
    - **Temple services (`purchase_healing`):** Pass `character_id` and a `service` from `town_healing_prices`.
      Leave `caster_level` out for the lowest level that can perform the service, which
      `town_healing_caster_levels` gives. Leave `spell_mode` out for the service's first usage, or set it to a usage
      key from `town_healing_mode_names`, such as `"cure_paralysis"` on `cure_light_wounds`.
    - **Out-of-battle spells (`cast_spell`):** Pass `character_id`, `spell_id`, and `mode` set to the `key` of an
      entry in the player view's `spell_modes[spell_id]` (such as `"heal"` on `cure_light_wounds`, not the session's
      `SessionMode`), plus target IDs in `targets` (such as `["character-0001"]`). A usage whose `accepts_cells` is
      `true` also takes a cell of the level the party stands on, in the form `"cell:barrow:1:0,0"`. A usage whose
      `accepts_doors` is `true`, such as *knock*'s, *hold portal*'s, or *wizard lock*'s, takes one door reference,
      the `ref` of an entry in the player view's `door_targets`, such as `"door:barrow:1:1,0:west"`, and osrlib
      refuses a cast with no target with `magic.cast.target_count`. A usage whose `one_target_per_missile` is `true`
      takes exactly the caster's `mode_missile_counts[spell_id][mode]` targets (`reversed_mode_missile_counts` for
      a reversed cast).
    - **Scrolls (`use_item`):** An identified spell scroll's entry in a member's `inventory` lists the spells left on
      it in `spells`. Pass one of them as `spell_id`, or leave `spell_id` out to read the first. An identified
      scroll whose spell the session's catalog doesn't have, such as a scroll carried in from another adventure,
      stays in the inventory, and reading it gets `items.scroll.unknown_spell`, with the scroll's instance id in
      the `item` param, both here and in a battle's `use_item` declaration. An identified scroll of a spell that no
      built-in class casts gets the same rejection, such as a spell an adventure adds on a list only a custom class
      uses, or a 6th-level cleric spell. osrlib reads a scroll at the lowest level at which a built-in class casts
      its spell, so a custom class that casts from the spell's list gets the rejection too.
      A read of an unidentified scroll is accepted and takes the round. A member who can't use its script gets an
      `item_used` event at `items.scroll.unusable`, and the scroll stays unidentified. A read that names a spell the
      scroll doesn't hold, or a usage or targets the spell can't take, identifies the scroll, casts nothing, and
      reports `items.scroll.misread`. An unidentified magic item that isn't a potion, scroll, rod, staff, or wand
      reports `items.item.no_effect`, unless it's a sword that gives light. A blind member's read of any scroll gets
      `items.scroll.reader_blind`. An unidentified rod, staff, or wand that the member can't work is accepted the
      same way, costs the round or the member's action with no charge spent, and reports `items.device.unusable`.
      Set `reversed` to `true`, here and on a battle `use_item` or `cast` declaration, to use the reverse of a
      reversible spell, with the reverse's usage key as `mode` or `spell_mode`. osrlib refuses a spell with no
      reverse with `magic.cast.not_reversible`.
    - **Opening a door (`open_door`, `force_door`).** Check the `door` event before you move. The first
      `open_door` that discovers a stuck or locked door succeeds with `exploration.door.stuck` or
      `exploration.door.locked` and leaves the door shut. A `force_door` that discovers a lock also succeeds
      without forcing the door. A repeat that finds the same obstacle gets a rejection with the same code.
    - **Fleeing through a door (`evade`):** Set `through` to the direction of an open door from the party's cell.
      Add `spike` set to `true` to wedge the door with an iron spike, or `door_spell` (`"hold_portal"` or
      `"wizard_lock"`) with the `caster_id` of a member who has it memorized. osrlib refuses a direction with no
      door with `exploration.door.no_door`, a shut door with `encounter.evade.door_shut`, a door that is already
      wedged with `exploration.door.wedged`, a `spike` with no iron spikes in the party with
      `exploration.door.no_spike`, and a `door_spell` that holds or locks no door with
      `encounter.evade.not_a_door_spell`.
    - **Ammunition (`attack` declarations):** A shot uses up one unit, and a shot that fizzles uses none. Leave
      `ammunition_id` out to fire the plain ammunition for the weapon, or set it to a catalog id or an enchanted
      stack's instance id. osrlib refuses a missing supply with `battle.declaration.no_ammunition`, an id that
      isn't ammunition with `battle.declaration.not_ammunition`, an id the member doesn't carry with
      `battle.declaration.ammunition_not_carried`, and ammunition the weapon can't fire with
      `combat.attack.wrong_ammunition`.
    - **Battle rounds (`resolve_battle_round`):** Include exactly one `BattleDeclaration` in `declarations` for each
      member ID in `encounter.declarers`. Pass `target_group_id` from `encounter.groups[i].id` (such as
      `"group-0001"`) for `attack`, `close`, thrown splash items, and spells whose usage has a `target_group` of
      `"required"` or `"optional"` in `spell_modes` (such as `fire_ball`, or `sleep` with `spell_mode: "hd_budget"`).
      Every `area` usage is `"optional"`, except *bless* and both *protection from evil 10' radius* spells, which
      are `"none"` and refuse a group with `battle.declaration.area_for_allies`. Leave `target_group_id` out to
      centre the area on the one member in `targets`, or on the caster when `targets` is empty. In battle, spell
      casts set `spell_mode` rather than `mode`. Spells and scrolls with `single` or `up_to_n` targeting (such as
      `magic_missile` with `spell_mode: "missiles"`) take individual `"monster-NNNN"` or `"npc-NNNN"` IDs from
      `encounter.groups[i].members` in `targets`. Use an entry whose `status` is `"alive"`. An `attack`, a shot, or
      a thrown flask can name one monster of its group in `targets`. A melee blow can name a monster of the group's
      front rank, the first `encounter.formation_width` living members, and a shot or a flask can name any monster
      of the group.
      When the named monster is gone by the time the blow comes up, the blow goes to the first living monster of
      the front rank, passing over an invisible one in a group that a member can see, and the `attack_rolled`
      event's `defender_id` names the monster struck. osrlib refuses an invisible monster of a group that a member
      can see with `battle.declaration.invisible_target`, and other names with
      `battle.declaration.unknown_target`, whose `reason` param is `"count"`, `"not_in_group"`, `"out_of_reach"`
      (a melee blow behind the front rank), or `"back_stab"`. To strike a fallen creature, name it the same way, or
      as the one ID in `targets` of a `damage` spell. Under the `individual_initiative` ruleset option, read the
      order of play from the `initiative_rolled` event's `order`, because two entries can have the same `total` and
      a roll-off settles the tie. A participant with a fixed place is in the event's `fixed` instead of `entries`.
      An afraid member can only retreat, and osrlib refuses their other declarations with
      `battle.declaration.member_afraid`. Declare `action` `"wake"` with the sleeper as the one ID in `targets` to
      shake awake a member whom a *sleep* spell put to sleep.
    - **Fights on a wilderness hex.** Check `mode` after every command. With `combat_mode` set to `"tactical"`,
      the fight starts on a grid or moves there when a group willing to fight comes within 120 feet of a living
      member. The session checks at the start, after each abstract round and when a group joins. In `battle`,
      closing stops at 120 feet from such a group. A melee attack from farther away gets
      `combat.attack.out_of_reach`. A weapon you can also throw, such as a dagger, counts as a missile
      and gets `combat.attack.out_of_range` beyond its long range. To close without attacking,
      declare `action` `"move"` with `move` `"close"` and `target_group_id`. In `tactical`, another
      `resolve_battle_round` gets `session.command.wrong_mode`. Refresh positions, movement rates and ranges
      from the player view with `include=view`.
    - **Battles on a grid (`declare_tactical_round`, `move_combatant`, `take_tactical_action`,
      `end_tactical_turn`):** In `tactical` mode, a round opens with `declare_tactical_round`. Its `declarations`
      has an entry only for a member who declares a fighting withdrawal or a retreat from melee, a weapon, a spell,
      a scroll, or a gaze defense, and `GET /v1/sessions/{session_id}/tactical-round/preview` lists those choices.
      Each member in `encounter.tactical.acting` of the player view then moves with `move_combatant` and acts with
      `take_tactical_action`, and `GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview` lists the
      squares, targets, and magic the session accepts for a member now. A `move_combatant` `path` starts with the
      member's own square, and each later square is one of the eight squares next to the one before it. A straight
      step costs 2 movement points and a diagonal step 3. On a battlefield the session builds from the map, a path
      can cross ground the party hasn't seen: the member stops before the first step the terrain refuses and pays
      for that step, and a `combatant_blocked` event has the `square`, the `problem`, and the `cost`. The session
      refuses a path with a step the player view rules out, with `tactical.move.illegal_step`: a straight step
      across a side the view lists in `walls` and not in `exits` has the problem `"wall"`, and a diagonal step past
      such a wall or past a `blocked` square has `"cut_corner"`.
      `end_tactical_turn` ends the turn of the member in `character_id`, or of every member who can act now when
      you leave it out. The monsters take their turns inside these commands, and when every turn of the round is
      over, the next command is a new `declare_tactical_round`. To leave, pass `exit` and a `path` to its square in
      `move_combatant`. On a hex, check the events after `battle.ended.fled` for evasion or a day of flight.
      With tactical combat enabled, a referee can send `set_battlefield` in `encounter` mode or in `battle`
      on a hex to supply the map for the grid. In `tactical` it replaces the field and places everyone again.
      Once you declare a round or monsters take a surprise round on the grid, the command gets
      `tactical.field.round_declared`.
    - **Treasure caches (`inspect_treasure`, `remove_treasure_trap`, `take_treasure`):** Pass a handle from the
      player view's `features_here` as `feature_id`. The list has the `explored[i].features[j].id` of each treasure
      cache the party can reach from where it stands. osrlib refuses a cache whose `guarded` is `true` with
      `exploration.feature.guarded`. The handle starts with `feature:`. Don't parse it. A referee
      tool reads the same handle from `feature_handles` in the referee view. osrlib also accepts the feature's
      authored ID from the adventure document, a legacy form, and resolves either form only among the features at
      the party's location.
    - **Working a feature (`use_feature`):** Each entry in a feature's `uses` is an act the party can choose, such as
      pulling a lever or paying a ferryman. Show its `label` and `price` on a control, and send the feature's `id` as
      `feature_id` and the act's `id`, a handle that starts with `use:`, as `use_id`. Map features are in the player
      view's `explored[i].features`, for `exploring` and `encounter` mode, and the town's are in `town_features`, for
      `town` mode. Set `character_id` to choose who acts, or leave it out for the first living member who can. An
      act's `rejections` has the rejections of a command with no `character_id`, and `member_rejections` has them for
      each member. osrlib refuses a feature the party can't reach from where it stands with
      `exploration.feature.unknown`, a feature that offers no act with `exploration.feature.not_usable`, a missing
      `use_id` when there are several acts with `exploration.feature.use_required`, an act that isn't on offer with
      `exploration.feature.use_unknown`, an act in front of monsters who aren't calm with
      `exploration.feature.not_calm`, a party in which no living member can act with
      `exploration.feature.nobody_able_to_act`, a gate the party doesn't meet with
      `exploration.feature.gate_refused`, and a price it can't pay with `exploration.feature.cannot_pay`. The last two
      have the author's text in the `refusal` param when the author wrote one. The outcome has an `items_removed`
      event for each member who pays, a `feature_used` event with `feature_handle` and `use_handle`, then the events of
      the time the act takes. The adventure's triggers decide what the act does, and their events follow.
    - **Talking to monsters (`parley`):** A `parley` moves the monsters' stance at most one step toward the reaction
      roll, and never below `"uncertain"`, so the party can send it again to move the stance further. The outcome has
      a `parley_answered` event with the `stance` after the parley and whether it `changed`, and a `stance_changed`
      event follows when it did. An adventure's triggers can react to the answer, such as by ending the encounter when
      the monsters are friendly, so read `mode` in the returned view. A `parley` during a pursuit gets
      `encounter.parley.mid_pursuit`.
    - **Calm monsters (`part_ways`, `approach`):** While `encounter.stance` is `"indifferent"` or `"friendly"` and
      there's no battle or pursuit, `part_ways` ends the encounter and leaves the party where it is. Any other stance
      gets `encounter.part_ways.not_calm`. Monsters of a keyed area stay there and stay calm, and the view lists them
      in the area's `groups` while the party stands in it. `approach` opens the encounter with them again, and gets
      `encounter.approach.no_calm_group` when there are none.
    - **Pursuits (`wait`):** In a dungeon chase, `wait` runs one round. Set `until_pursuit_ends` to `true` to run
      rounds until the pursuit ends or a round changes the chase. The party then gives up the chance to drop food or
      treasure between rounds. When `encounter.pursuit_gap_feet` is still set afterward, the pursuit goes on. With no
      pursuit, the command gets `encounter.wait.no_pursuit`.
    - **Waking a sleeper (`wake_member`):** Pass the member who acts as `character_id` and the sleeper as
      `target_id`. The player view's `wake_member_rejections`, keyed by the sleeper and then by the waker, gives the
      rejections each pair would get. Only a sleep from a *sleep* spell ends this way, and another sleep, such as a
      referee's `asleep`, gets `exploration.wake.not_enchanted`. The outcome has a `sleeper_woken` event.
    - **Readying a weapon or shield (`ready_item`):** Once monsters are met, `equip_item` gets
      `session.command.wrong_mode`, and a member readies a weapon, gear with a combat use such as a torch, or a
      shield from their pack instead. The player view's `encounter.readying_takes_action` says how. When it's `true`,
      the default, a readying takes the member's action for the round: send `ready_item` with `character_id` and
      `item_id` in `encounter` mode, declare `action` `"ready_item"` with `item_id` in `battle` mode, and in
      `tactical` mode send it as the `action` of a `take_tactical_action`. The session refuses the `ready_item`
      command in `battle` and `tactical` mode with `session.command.wrong_mode`. When it's `false`, a readying is
      free: send the `ready_item` command in `encounter`, `battle`, or `tactical` mode, and it passes no time. A
      declarer sends it between battle rounds and then declares any action for the round, and on a grid a member in
      `encounter.tactical.acting` sends it before their action and keeps their action and their movement. The
      declaration and the tactical action stay legal and still take the member's action. A free readying on a grid
      gets the turn's rejections, such as `tactical.turn.not_yours`, and a confused member's free readying in a
      battle gets `session.command.member_confused`. Take the `item_id` from the player view's
      `encounter.ready_items`, which judges the form to send now, or for a tactical action from a `"ready_item"`
      option in the tactical turn preview's `magic`. The readying first puts back in the pack the worn shield for a
      two-handed weapon, or the worn shield and every wielded two-handed weapon for a shield. The outcome has an
      `item_readied` event whose `put_away_ids` lists those items. osrlib refuses an item that isn't in the member's
      pack with `exploration.item.not_carried`, an item that can't be equipped with `items.equip.not_equippable`,
      armour, a ring, or another item that isn't a weapon or a shield with `items.ready.not_weapon_or_shield`, an item
      the member's class may not use with `items.equip.shield_forbidden`, `items.equip.weapon_not_allowed`, or
      `items.equip.weapon_forbidden`, and a readying that has to put away an item whose curse is revealed with
      `items.curse.stuck`. A battle readying resolves in the party's magic phase. When a monster's blow earlier in the
      round reveals the curse of a shield it has to put away, it fizzles with a `declaration_fizzled` event at
      `battle.ready.fizzled`, whose `reason` is `items.curse.stuck`, and nothing changes.
    - **Members who won't act:** Outside a battle, a confused member gets `session.command.member_confused` from a
      command in which they act, such as `give_items`, `light_source`, or `wake_member`. While an encounter is open,
      an afraid member gets `session.command.member_afraid` from `give_items`, `take_items`, `use_item`, `parley`,
      `turn_undead`, `wake_member`, and `ready_item`. A thief weakened by *raise dead* or a referee's `weakened` gets
      `session.command.member_weakened` from `pick_lock`, `inspect_treasure`, and `remove_treasure_trap`. The player
      view's rejection maps give the same answers.
    - **Long rests (`rest`):** With `kind` `"day"`, set `days` from 1 to 28 to rest that many days in one command.
      `days` above 1 with another `kind` gets 422 `validation_error`. The rest stops early for an encounter, a death,
      another change to the party's situation, or food or water that won't last the next day. When `days` is above 1, a
      `rest_ended` event gives the `reason`, the full `days` rested, and `days_asked`, unless the session ended. The
      view's `rests` says what each kind of rest would do. osrlib sends `conclude_rest` itself to close a long rest, so
      a client never needs it.
    - **Daily provisions:** Any command that passes time, such as `rest` or `advance_time`, feeds and waters the
      party at the start of each new day, with a `provisions` event for each living member who isn't petrified, food
      then water, in marching order. The events for a companion the referee controls go only to a referee. The party
      eats and drinks from what it carries together. A member who carries no ration eats one from another member,
      the one who carries the most, and the food event's `from_id` is that other member's `party[i].id`. It's `null`
      when the member ate their own ration, went short, or was fed in town, and on every water event. When the food
      came from a companion the referee controls, a player's copy has `from_id` set to `null` and `source_hidden` set
      to `true`. When the rations don't cover every member, the members with the most days without food eat first. One
      waterskin that any member carries waters every member.
    - **Hiring retainers (`seek_retainers`, `offer_retainer`):** In town, `seek_retainers` spends a day, costs the
      view's `town_retainer_search_fee_gp`, and fills `town_applicants` with the people for hire and the terms they
      ask. Send `offer_retainer` with the player character who hires as `character_id`, the applicant's `id` as
      `applicant_id`, and the offered `wage_cp_per_day` and `treasure_share_pct`. The answer is an `offer_answered`
      event at `town.hiring.offer_accepted`, `town.hiring.offer_refused`, or `town.hiring.offer_ill_will`. A
      retainer who accepts joins at the back of the marching order. `town_seek_retainers_rejections` and
      `town_offer_rejections` say ahead of time what the session would refuse. They don't count the server's limit
      on the party's size: when `marching_order` has `max_party_size` IDs or more (`GET /v1/meta`), an offer gets 422
      `party_invalid`.
    - **Paying and losing retainers (`settle_retainers`, `dismiss_retainer`, `promote_retainer`):** After a trip,
      send `settle_retainers` in `town` or `traveling` to pay each retainer and any bonus you specify in `bonuses`.
      Until you do, `enter_dungeon`, `set_out`, `travel`, and `enter_town` can get `town.retainers.unsettled`.
      A retainer's pay is in `party[i].retainer`,
      whose `loyalty_bonus_cp` is the smallest bonus that makes them more loyal, or `null` when no bonus would.
      `dismiss_retainer` lets one go in town. When a player's character dies, `promote_retainer` makes one of that
      character's retainers a player character. While no player character stands, it accepts any retainer or companion
      who does. `promote_rejections` in the view answers for each member.
    - **Party changes (`roll_recruit`, `enrol_recruit`, `leave_behind`, `rejoin`):** In town, `roll_recruit` spends a
      day and rolls ability scores for a new player character, who waits in the view's `town_recruit`. A second
      `roll_recruit` replaces the one who waits. `enrol_recruit` takes a `name`, a `class_id`, an `alignment`, and the
      choices `town_recruit` lists for the class, and adds the character at the back of the marching order with gold
      and no gear. `leave_behind` takes a dead or petrified member, or a living player character who retires, out of
      the party with everything they carry, so take what the party wants first. An item the adventure still needs
      stays with the party. `town_roll_recruit_rejections`, `town_enrol_recruit_rejections`, and
      `town_leave_behind_rejections` tell you what osrlib would refuse. They don't count the server's limits.
      Check the length of the view's `away` list. With 100 or more entries, `leave_behind` gets 422
      `party_invalid` in preview and execution. Send `rejoin` with a `character_id` from `away` to bring a member back,
      even in a later run. Read `waits_in_town` on `member_removed` to see who can come back and `previous_kind`
      on `member_added` to see whether a returning retainer changed roles.
      On a map, return to the town where they wait. When `party_fallen` is `true`, departures
      are permanent, the waiting limit doesn't apply, and `rejoin` gets `party.fallen`.
      An `enrol_recruit` or a `rejoin` for a party that already has `max_party_size` members gets 422 `party_invalid`.
    - **Winning.** Show victory on `session.adventure.completed`. With `wins_on` set to `"return"`, the party
      can get `session.quest.completed` before it returns to town and ends the trip. Unless the ruleset has
      `winning_town` set to `"any"`, the party must return home.
    - **Ending a trip (`end_expedition`).** While `expedition_open` is `true`, the party hasn't shared out the
      treasure. `travel_to_town` and `enter_town` end the trip. If a referee sends `place_party` to move the party to
      town without `ends_expedition: true`, send `end_expedition` there. Until you do, `leave_adventure` and the
      command that starts a trip (`set_out` on a map or `enter_dungeon` without one) get `town.expedition.open`.
    - **Leaving and returning (`leave_adventure`, `resume_adventure`).** Leaving ends the session in `left` mode,
      or `game_over` if the party fell. To start a new campaign with the party alone, enter town before leaving.
      Save before you leave a standalone game on the road. After you leave, a referee can try to keep the adventure
      with `keep: "adventure"` on `POST /v1/sessions/{session_id}/campaign`. If the server refuses the promotion,
      restore that save and leave in town. If a campaign opened the game, you can
      continue the trip only in that campaign. Close the run with
      `POST /v1/campaigns/{campaign_id}/runs/{run}/close` and open the next with
      `POST /v1/campaigns/{campaign_id}/runs`. The party continues from the same hex. In `returning` mode, send
      `resume_adventure` first and check the new mode. Time away can give the party victory.
    - **Continuing after a fall (`carry_on`).** While `party_fallen` is `true`, starting a trip or ending an
      expedition gets `party.fallen` until a fallen member recovers. In any ended session with a fallen party,
      `carry_on` permanently replaces the party with characters from `away`. Choose `character_ids` from one town.
      More than `max_party_size` gets 422 `party_invalid`. The mode and `ended` stay the same. Close the run
      or promote the standalone party. In `game_over`, a referee can also send `place_party` to resume play.
    - **Overland travel (`set_out`, `travel`, `enter_town`, `enter_dungeon`, `leave_dungeon`):** An adventure with a map
      is one whose document has a `setting` and a `placement`. Without a map, `enter_dungeon` works from town, and
      osrlib refuses the others. With one, `enter_dungeon` from town gets `travel.map.use_road`, and without one,
      `set_out` gets `travel.map.none`. Those two come before any other reason in town, even a fallen party. `set_out`
      takes the party from town to `traveling` mode, where each `travel` in a `direction` moves it toward the next hex.
      The view's `travel` has the map as the party knows it and the hex where the party believes it is. A lost party can
      be somewhere else. The referee view's `journey` gives the true position. On the road, a night's rest lasts
      eight hours or until dawn, whichever takes longer, unless something interrupts it.
    - **A normal human's class (`choose_class`):** A `normal_human` who has gained experience becomes a 1st-level
      cleric, fighter, magic-user, or thief. Read `class_choice_rejections` for the classes the session accepts. Send
      one first-level spell id in `spell_ids` for a magic-user, and none for the others.
    - **Members the referee controls:** A player may order a member in `party` whose `ordered_by` isn't `null`. The
      referee gives the orders of the others and of each member in `companions`. A player's command that orders one
      gets 403 `referee_member`, whose `rejections` has osrlib's reason for each such member. A command the party
      carries out together, such as `move_party`, doesn't order any one member, and neither does naming the member as a
      target or a recipient. `order_fields` in `GET /v1/rules/commands` lists the fields that name the members a
      command orders. `resolve_battle_round` needs a declaration from every member in `encounter.declarers`, so when
      one of them is such a companion, a `referee` key sends the round with everyone's declarations. On a grid, send
      `end_tactical_turn` with the `character_id` of each member you order, because without one it orders every member
      who can act. The referee also orders a deserting retainer, but any player may send the deserter's own entry in a
      `resolve_battle_round` or a `declare_tactical_round`, and an `end_tactical_turn` for them, so that the round can
      close. A game whose ruleset sets `referee` to `"absent"` has no members like these.
    - **Hazards (`apply_hazard`, `lift_modifier`):** These referee commands strike the members in `character_ids` with a
      saving throw, damage, a condition, or a lasting modifier, and remove a lasting modifier by its `modifier_id`. The
      players see the modifier in the member's `effects`, under an opaque `modifier_handle`.
    - **Referee dice (`grant_coins`, `damage_member`, `heal_member`):** Send a fixed `coins` or `amount`, or a dice
      expression in `coins_dice` (with a `denomination`) or `amount_dice`, and exactly one of the two. A command
      with both or neither gets 422 `validation_error`. The dice form's outcome starts with a `dice_rolled` event
      that has referee visibility. `heal_member`'s `healing_source` is `"magical"`, the default, or `"natural"`.
      `advance_time` takes the same choice between `n` and `n_dice`, a dice expression such as `"1d4"` for the
      number of `unit`s, with the same 422, and its `dice_rolled` event comes first. `roll_flag` rolls its `expression`
      and stores the total, at most 1,000,000, in the flag `key`. Dice the command can't use get
      a 422 `validation_error` whose entry in `errors` has the `type` `dice_invalid` or `dice_out_of_range`, and a
      `loc` that ends in the field's name.

    When osrlib refuses a command under the B/X rules, this operation still returns HTTP 200 with `accepted` set to
    `false` and rule `rejections`, leaving the session and `revision` unchanged. When accepted, the server persists
    the updated state before responding, increments `revision` by 1, and returns the command's events followed by any
    triggered quest or area events (filtered by `visibility`, which defaults to `player`). `revision` goes up by 1 for a
    rest of several days too, although osrlib logs each day as a command of its own.

    With `player` visibility, each event is osrlib's player copy of the event (from `player_copy`), and `messages` is
    built from the copies. The copy blanks each field that can contain an id the adventure's author wrote or a value
    that would tell the players what the view hides, such as a defeated monster's `template_id` and `xp` or a trap's
    `trap_ref`. Read the opaque handles and ids beside them instead: `area_handle` and `feature_id` on a `trap`
    event, `feature_handle` and `use_handle` on a `feature_used` event, `modifier_handle` on a `lasting_modifier` event,
    `finds` on a `search_completed` event, and `family_id` and `group_id` on a `monster_defeated` event. With
    `referee` visibility, every event is as osrlib emitted it.

    An event about a monster group, such as `group_moved`, has the group's label and count after the event (`label`,
    `label_plural`, and `count`, or `group_label`, `group_label_plural`, and `group_count`), as `encounter.groups`
    shows them, so read a group's count from its latest event. A `condition_gained` or `condition_removed` event's
    `target_dead` and `target_petrified` give the target's state after the change. The death of a creature whose
    template `appears_as` another sends the players a `monster_revealed` event with its true family and names.

    To retry safely after a lost connection or timeout, send an `Idempotency-Key` header (which replays the original
    `CommandOutcome`) or pass `expected_revision` (which returns 409 `revision_conflict` if the first attempt
    already succeeded). A retry with `Idempotent-Replayed: true` can return the original event and view
    fields for 24 hours from the first request, even across an upgrade. Fetch the session's `events` and
    `view` again for the current format.
    """
    _require_visibility(visibility, principal)
    _require_sender(command, principal)
    return _run(
        request,
        principal,
        session_id,
        command,
        expected_revision=expected_revision,
        visibility=visibility,
        include=include,
    )


@router.post(
    "/{session_id}/members",
    dependencies=[LINKS_LICENSE],
    summary="Add a stored character to a session's party",
    response_description="Command outcome of osrlib's `add_member` command, with a `member_added` event that has the "
    "new member's id when osrlib accepts it (`accepted: false` with `rejections` when osrlib refuses it).",
    responses=problem_responses(
        {
            403: ["`referee_required`: A player called this operation, which needs a `referee` key. Nothing ran."],
            404: [
                _NOT_FOUND,
                "`not_found`: Your client has no stored character with `character_id` (`resource` is `character`). "
                "`GET /v1/characters` lists your characters.",
            ],
            409: [
                _REVISION_CONFLICT,
                _COMMAND_BUSY,
                "`version_unsupported`: The stored character uses a schema version newer than the server supports. "
                "Choose a character that matches the `schema_version` in `GET /v1/meta` or ask the operator to "
                "upgrade the server.",
            ],
            422: [
                VALIDATION_ERROR,
                _PARTY_FULL,
                "`content_invalid`: The server's osrlib refuses the stored character, which an older osrlib version "
                "accepted, such as a character whose custom class casts from two spell lists. `detail` has osrlib's "
                "reason. Import a fixed character via `POST /v1/characters/import` and send its new id.",
            ],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def add_session_member(
    request: Request,
    principal: RefereePrincipal,
    session_id: SessionId,
    body: AddSessionMemberRequest,
    expected_revision: ExpectedRevisionQuery = None,
    visibility: VisibilityQuery = Visibility.PLAYER,
    include: IncludeQuery = None,
) -> CommandOutcome:
    """Requires a `referee` API key. Add a copy of one of your stored characters to the back of a running party.

    Send `{"character_id": "chr_..."}`. The server loads the stored character, sends osrlib's `add_member` command
    with it, and returns the same `CommandOutcome` as `POST /v1/sessions/{session_id}/commands`. When osrlib accepts
    the command, the outcome's `member_added` event has the member's in-session id in `character_id` (such as
    `"character-0002"`), which later commands take. The new member stands at the back of the marching order. Send
    `reorder_party` to move them.

    osrlib decides whether the character may join. It accepts `add_member` in `town`, `traveling`, and `exploring` mode
    only, and only for a fresh character: one with no condition, such as `dead`, no stat modifier, and no magic item or
    valuable. When osrlib refuses, this operation returns HTTP 200 with `accepted` set to `false` and osrlib's
    `rejections`, such as `session.command.wrong_mode` or `party.add.under_effects`, and the session and `revision`
    stay as they were. When osrlib accepts, the server stores the session and increments `revision` by 1.

    The server adds no member by command to a party that already has 20. With such a party, this operation returns 422
    `party_invalid` before osrlib checks the command, so a full party gets `party_invalid` even in a mode where
    osrlib would refuse `add_member`. Nothing changes, and `revision` stays as it was.

    The session plays a copy of the character, as a session started with `character_ids` on `POST /v1/sessions`
    does. The stored character stays as it is, so you can add it to other sessions, or to the same session again as
    a second member.

    To add a character that isn't stored, such as one built with osrlib, send the whole character in an `add_member`
    command to `POST /v1/sessions/{session_id}/commands` instead.

    `expected_revision`, `visibility`, `include`, and the `Idempotency-Key` header work as they do on
    `POST /v1/sessions/{session_id}/commands`, so the default `player` visibility returns osrlib's player copy of
    each event. Send an `Idempotency-Key` or pass `expected_revision` to retry safely
    after a lost connection.
    """
    command = AddMember(character=find_character(_db(request), principal.client, body.character_id))
    return _run(
        request,
        principal,
        session_id,
        command,
        expected_revision=expected_revision,
        visibility=visibility,
        include=include,
    )


@router.post(
    "/{session_id}/battle-round/preview",
    summary="Preview a battle round",
    response_description="osrlib's `BattleRoundPreview`: each declaration's rejections, keyed by member ID, where the "
    "members would stand, and a judgement for each candidate you sent.",
    responses=problem_responses(
        {
            403: [_REFEREE_PREVIEW],
            404: [_NOT_FOUND],
            409: [
                "`wrong_mode`: The session isn't in `battle` mode (`mode` reports its mode, and `required_mode` is "
                "`battle`). Read `GET /v1/sessions/{session_id}/view` and preview a round only while `mode` is "
                "`battle`. In `tactical` mode, call `GET /v1/sessions/{session_id}/tactical-round/preview` instead.",
                _BUSY,
            ],
            422: [
                VALIDATION_ERROR + " More than 64 `candidates`, or more than 256 target "
                "IDs counted over every candidate's `target_ids` returns this code too. Split the candidates over "
                "several previews.",
                "`declaration_invalid`: osrlib can't judge a declaration or a candidate, and `detail` ends with "
                "osrlib's reason. A declaration names a member who isn't in `encounter.declarers`, or two declarations "
                "name the same member. Or a candidate names a member who isn't in `encounter.declarers`, its "
                "declaration already sets the field that `target_field` names, its `target_ids` repeats an ID, or its "
                "declaration is a `move` with `fighting_withdrawal` or `retreat`. osrlib's reason for a candidate "
                "starts with `candidate`, the candidate's zero-based position in `candidates`, and the member's ID, "
                "such as `candidate 0 for 'character-0001' already sets target_group_id`. Fix that declaration or "
                "candidate before you send the request again.",
            ],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def preview_battle_round(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    body: BattleRoundPreviewRequest,
    visibility: PreviewVisibilityQuery = Visibility.PLAYER,
) -> BattleRoundPreview:
    """Judge the declarations planned so far for a battle round, and show where they would leave the party.

    This operation is for a battle in `battle` mode, which osrlib fights without a map, one `resolve_battle_round`
    command for each round. Check `mode` after every command. A fight on a wilderness hex can switch to
    `tactical`, where this preview gets 409 `wrong_mode`. Plan the next round on the grid with
    `GET /v1/sessions/{session_id}/tactical-round/preview`.

    Call this after each choice on a battle screen, with every declaration made so far, to learn which declarations
    the session would refuse and whose they are. `rejections` has one entry for each declaration you sent, keyed by
    the declaring member's ID, with the same `code` and `params` that `resolve_battle_round` returns on
    `POST /v1/sessions/{session_id}/commands`. An empty list means the session would accept that declaration. When
    you send one declaration for each member in `encounter.declarers` and every list in `rejections` is empty,
    `resolve_battle_round` accepts the same declarations.

    `advance_feet` gives how far forward of the party line each living member would stand once the planned moves
    are made, in feet. `front_rank` gives each group's projected front rank, keyed by group ID, and `ranks` gives
    the party's projected rows toward the nearest group, nearest row first. The projection leaves out what the
    monsters do, because the session decides that after it rolls initiative.

    `can_hide` lists the declarers who could declare `hide` beside the other planned declarations, and
    `can_back_stab` lists the declarers who could declare an `attack` with `back_stab`. Use them to offer those two
    choices only to a member the session would accept them from.

    To learn which targets each action on a member's menu reaches before the player picks one, send the actions in
    `candidates`. A candidate is an osrlib `BattleCandidate`: a `declaration` that leaves out its target, the
    `target_field` that each target ID goes in (`"target_group_id"` or `"targets"`), and the `target_ids` to judge
    it at. Build one candidate for each choice on the menu:

    - A melee attack is an `attack` with `weapon_id`, at group IDs in `target_group_id`.
    - A close and attack is the same `attack` with `move` set to `"close"`.
    - Each missile weapon the member wields is an `attack` of its own with that `weapon_id`.
    - A spell is a `cast` with `spell_id`, `spell_mode`, and `reversed`. Use `target_group_id` for a spell aimed at a
      group, and `targets` for one aimed at a member, a monster, or an NPC. For a usage whose
      `one_target_per_missile` is `true`, such as `magic_missile` cast by a 6th-level magic-user with 3 missiles,
      each target's entry says whether that target can take one missile, and no entry has
      `magic.cast.target_count`. Let the player pick exactly the caster's `mode_missile_counts[spell_id][spell_mode]`
      targets from the IDs whose entries are empty. The plan's `rejections` still refuse a cast with too few or too
      many targets. A `use_item` that reads a scroll of such a spell is judged the same way.
    - A potion given to another member, or a touch with an item such as a staff of healing, is a `use_item` with
      `item_id`, at member IDs in `targets`.
    - Handing over an item is a `give_item` with `item_id`, at member IDs in `targets`.

    A `ready_item`, which readies a weapon or a shield from the member's pack, takes no target. Judge it in
    `declarations`. While the player view's `encounter.readying_takes_action` is `true`, its `encounter.ready_items`
    has the round's answer for each weapon and shield in each declarer's pack and the items each readying would put
    away. While it's `false`, a declarer can ready for free with the `ready_item` command between rounds and then
    declare any action, and `encounter.ready_items` judges that command. The declaration stays legal and still takes
    the member's action.

    Name `weapon_id` in every `attack` candidate. When you leave it out, the session picks the weapon at the member's
    projected distance to each group, and the answer doesn't say which weapon it judged. A `move` with
    `fighting_withdrawal` or `retreat` can't be a candidate, because it takes no target and can turn the plan into a
    formation move. Send it in `declarations` instead. The preview accepts a `turn_undead` whether or not the
    encounter has undead, and neither the preview nor the player view says ahead of time whether the turn would
    affect any group.

    The response's `candidates` has one `BattleCandidateJudgement` for each candidate, in the order you sent them.
    Its `rejections` maps each target ID to every reason the session would refuse the action there, with the same
    `code` and `params` as the plan's `rejections`, and an empty list means the session would accept it. A rejection
    that doesn't depend on the target, such as `battle.declaration.weapon_not_wielded`, appears under every target,
    and an ID that names nothing gets the rejection the same declaration would get in the plan, such as
    `battle.declaration.unknown_group`. Its `attack_kinds` maps each target ID of an `attack` candidate to `"melee"`
    or `"missile"`, the kind of attack the member would make there. A target refused before the session decides the
    kind of attack, for example because its group is unknown, has no entry.

    Each candidate is judged in place of the member's own planned declaration, after every other member's planned
    move, as `can_hide` is judged. The member's own planned move isn't made first, so a candidate that closes is judged
    from where the member stands now. A candidate's entry reports only its own rejections: a close that would push
    another member's planned close and attack out of the front rank is still accepted, and the other member's
    rejection shows in the next preview. The judgement doesn't say which of the other planned declarations the
    candidate would make the session refuse. To send the action the player picks, set the target in the candidate's
    declaration and put it in `declarations`, replacing the member's earlier declaration.

    A declaration or a candidate for a companion the referee controls gets only the rejection
    `party.control.referee_controls`, and `can_hide` and `can_back_stab` leave the companion out. A referee passes
    `visibility=referee` to judge every declarer.

    A request takes at most 64 candidates and 256 target IDs counted over every candidate's `target_ids`. Split a
    larger menu over several previews.

    The preview takes the session lock, rolls no dice, passes no game time, and changes nothing: `revision` stays the
    same, so the request takes no `expected_revision` and needs no `Idempotency-Key`.
    """
    _require_visibility(visibility, principal, of="previews")

    def preview(game: GameSession) -> BattleRoundPreview:
        _require_mode(game, SessionMode.BATTLE)
        try:
            return battle.preview_battle_round(game, body.declarations, body.candidates, visibility=visibility)
        except ValueError as error:
            raise invalid("declaration_invalid", f"osrlib can't judge the request: {error}") from error

    return _sessions(request).read(principal.client, session_id, preview)


@router.get(
    "/{session_id}/tactical-round/preview",
    summary="Preview what each member may declare for a tactical round",
    response_description="osrlib's `TacticalDeclarationPreview`: for each member who can act, the moves, weapons, "
    "spells, scrolls, and gaze guards they may declare for the next round.",
    responses=problem_responses(
        {
            403: [_REFEREE_PREVIEW],
            404: [_NOT_FOUND],
            409: [_NOT_TACTICAL, _BUSY],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def preview_tactical_round(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    visibility: PreviewVisibilityQuery = Visibility.PLAYER,
) -> TacticalDeclarationPreview:
    """List what each party member may declare before a round of a tactical battle opens.

    Use this preview in `tactical` mode, including when a fight on a hex moves to a grid of 5-foot squares.
    The round count continues from the abstract rounds. Each round on the grid opens with a
    `declare_tactical_round` command, which states what the members declare before initiative is rolled. Call this
    operation between rounds, while `encounter.tactical.round_open` in the player view is `false`, to build that
    command from choices the session accepts.

    `members` has one osrlib `TacticalDeclarationOption` for each living member on the field who can act, in
    marching order. Build one `TacticalDeclaration` for each member who declares something, and leave out a member
    who declares nothing:

    - `moves` lists `"fighting_withdrawal"` and `"retreat"` for a member who stands next to an enemy the party
      sees. Send the choice as the declaration's `move`. A member next to an enemy can move this round only by the
      move they declare.
    - `weapons` lists the weapons the member wields, and `slow_weapons` the ones among them that are slow, such as
      a two-handed sword. Send a slow weapon as `weapon_id` to attack with it this round. The member's turn then
      comes after everyone who isn't slow.
    - `spells` lists the memorized spells the member may declare, each in the forms they can cast. Send a choice's
      `spell_id` and `reversed`. The member names the spell's target later, with the `cast` action.
    - `scrolls` lists the instance IDs of the spell scrolls the member may declare to read. Send one as `item_id`.
    - `gaze_defenses` lists the guards against a petrifying gaze: `"avert_eyes"` for every member, and `"mirror"`
      for a member who carries one. Send one as `gaze_defense`, beside any other choice. The list is the same
      whether or not a creature with such a gaze is on the field.

    Each choice is one that `declare_tactical_round` accepts for that member alone. While a round is in progress,
    `rejection` is `tactical.round.already_open` and `members` is empty. Call
    `GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview` then.

    `members` leaves out each companion the referee controls. A referee passes `visibility=referee` to get an entry
    for every member.

    The preview takes the session lock, rolls no dice, and changes nothing, so `revision` stays the same.
    """
    _require_visibility(visibility, principal, of="previews")

    def preview(game: GameSession) -> TacticalDeclarationPreview:
        _require_mode(game, SessionMode.TACTICAL)
        return tactical.preview_tactical_declaration(game, visibility=visibility)

    return _sessions(request).read(principal.client, session_id, preview)


@router.get(
    "/{session_id}/tactical-turns/{character_id}/preview",
    summary="Preview a member's turn in a tactical battle",
    response_description="osrlib's `TacticalTurnPreview`: the squares the member can move to, the exits, the "
    "attacks, the doors, and the magic actions the session accepts from them now, or the rejection that every "
    "command for them would get.",
    responses=problem_responses(
        {
            403: [_REFEREE_PREVIEW],
            404: [
                _NOT_FOUND,
                "`not_found`: The session's party has no member with this `character_id` (`resource` is `member`). "
                "Read the ids from `party[i].id` on `GET /v1/sessions/{session_id}/view`.",
            ],
            409: [_NOT_TACTICAL, _BUSY],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def preview_tactical_turn(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    character_id: Annotated[
        str,
        Path(
            description="In-session ID of a party member, from `party[i].id` in the player view, such as "
            "`character-0001`."
        ),
    ],
    visibility: PreviewVisibilityQuery = Visibility.PLAYER,
) -> TacticalTurnPreview:
    """List what a party member may do now in a tactical battle: move, leave, attack, hide, use a door, or use magic.

    Call this operation for each member in `encounter.tactical.acting` of the player view, and again after each
    command, to offer the player only choices the session accepts. Every option in the response is a command that
    `POST /v1/sessions/{session_id}/commands` accepts now.

    When the member can't act now, `rejection` has the rejection that every tactical command for them would get,
    and the lists are empty. Its code is `tactical.round.not_open` between rounds, `tactical.turn.not_yours` or
    `tactical.turn.finished` when it isn't the member's turn, and a `tactical.actor` code for a member who is off
    the field or can't act, such as `tactical.actor.left_field`. That answer is a 200, because it's what a client
    needs to grey out the member.

    **Moves.** `moves` has one `TacticalMoveOption` for each square the member can stop on, with its `cost` in
    movement points (2 for a straight step, 3 for a diagonal one) and the `movement_left` after it. To build the
    path that `move_combatant` takes, start a list with the option's `square`, then add its `via`, the square before
    it on the planned path. Find the entry whose `square` equals that `via`, in `moves` or as the first square of a
    pair in `pass_through`, add that entry's `via`, and repeat until no entry has the square, which is the member's
    own square. Reverse the list and send it as `path`. `pass_through` lists the squares a planned path crosses
    where no move can end, such as another member's square. An option whose `ends_move` is `true` stops the move
    there, next to an enemy or in a *web*. `hazards` lists the webs and pools of burning oil that the planned path
    can't avoid. `move_rejection` says why the member can't move at all, such as `tactical.move.in_melee`.

    **Exits.** `exits` lists the exits the member can leave the battle by. Build the path to an option's `square`
    as for a move, or send that square alone when the member stands on it, and send the option's `exit` as
    `move_combatant`'s `exit`. While the fight continues, `encounter.tactical.left` lists the members who've
    left. Once one member has left and nobody still on the field can move, the party flees, carrying
    those who can't move. On a hex, check `mode` and `travel` after `battle.ended.fled`. Successful evasion
    returns the party to `traveling`, as does victory. If the monsters still pursue after a day of flight,
    `mode` is `encounter`. Check `encounter.evade_rejections` before offering `evade` again.

    **Attacks.** `attacks` has one `TacticalAttackOption` for each monster the party sees and each weapon the member
    wields that can attack it. Send `take_tactical_action` with an `action` of `"attack"`, the option's `target_id`
    as the one ID in `targets`, and its `weapon_id` and `ammunition_id`. Set `back_stab` to `true` only when the
    option's `back_stab` isn't `null`. `body_attacks` lists the same for the bodies of fallen creatures, such as a
    troll's.

    **Other actions.** `can_hide` says whether the session accepts a `hide`. `doors` lists the doors the member
    can open or close, each with the `action` and `door_side` to send. `magic` has one `TacticalMagicOption` for
    each magic action the member has the means for: the declared cast, each item, the turning, each item to hand
    over, the wake, and each weapon, piece of gear with a combat use such as a torch, or shield in the member's pack
    to ready. Send its `action`, `spell_id`, `spell_mode`, `reversed`, and `item_id`, and then nothing more when
    `accepted_untargeted` is `true`, one ID from its `targets`, or an `aim` that meets the rule in its `aim`. An
    option whose `rejection` is set is refused whatever it names. A `"ready_item"` option's `puts_away` lists the
    items the readying would put back in the pack first, such as the shield for a two-handed sword, so warn the
    player before they choose it. A `"ready_item"` action ends the member's turn. While the player view's
    `encounter.readying_takes_action` is `false`, the member can instead ready for free with the `ready_item` command
    before their action and keep their action and their movement, and the view's `encounter.ready_items` judges that
    command. To show the squares and creatures an aimed area would cover, call
    `POST /v1/sessions/{session_id}/tactical-area/preview`.

    A turn preview of a companion the referee controls has the `rejection` `party.control.referee_controls` and empty
    lists. A referee passes `visibility=referee` to plan that companion's turn.

    The preview plans moves as the players know the field, with either `visibility`: it plans moves only over squares
    the party has seen, and lists attacks only at monsters the party sees, which are the monsters on the field that
    aren't invisible. A path the preview doesn't offer can still be legal, such as one across ground the party hasn't
    seen. To judge a path the player draws, send its `move_combatant` to
    `POST /v1/sessions/{session_id}/commands/preview`.

    The preview takes the session lock, rolls no dice, and changes nothing, so `revision` stays the same.
    """
    _require_visibility(visibility, principal, of="previews")

    def preview(game: GameSession) -> TacticalTurnPreview:
        _require_mode(game, SessionMode.TACTICAL)
        if all(member.id != character_id for member in game.party.members):
            raise not_found("member", character_id, among="of the session's party")
        return tactical.preview_tactical_turn(game, character_id, visibility=visibility)

    return _sessions(request).read(principal.client, session_id, preview)


@router.post(
    "/{session_id}/tactical-area/preview",
    summary="Preview the area of an action in a tactical battle",
    response_description="osrlib's `TacticalAreaPreview`: the squares the action's area covers and the creatures "
    "it takes, or the rejections the action would get.",
    responses=problem_responses(
        {
            403: [_REFEREE_PREVIEW],
            404: [_NOT_FOUND],
            409: [_NOT_TACTICAL, _BUSY],
            422: [VALIDATION_ERROR],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def preview_tactical_area(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    action: TacticalAction,
    visibility: PreviewVisibilityQuery = Visibility.PLAYER,
) -> TacticalAreaPreview:
    """Show where a member's area spell or device would fall in a tactical battle, and which creatures it would take.

    Call this operation as the player points an action at a square, for a magic option whose `aim` is set in
    `GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview`, to draw the area and mark the creatures
    before the player commits. The body is the osrlib `TacticalAction` that `take_tactical_action` takes: the
    option's `action`, `spell_id`, `spell_mode`, `reversed`, and `item_id`, the member as `character_id`, the
    square as `aim`, and `toward` for a line such as *lightning bolt*'s.

    `rejections` lists the rejections that `take_tactical_action` would return for the action now, such as
    `tactical.turn.not_yours` or a rejection of the aim. When it's empty, the session would accept the action, and
    the other two members describe it:

    - `squares` lists the squares the area covers that the party has seen, ordered by `y`, then `x`. It's empty
      for an action that places no area.
    - `affected` lists the IDs of the creatures the party sees that the action would take, members included when
      the session's `aoe_friendly_fire` ruleset option is on. For a usage that takes a count or spends a Hit Dice
      budget, such as *sleep*'s, it lists the candidates in the order the dice would take them.

    With either `visibility`, a creature the party can't see is never listed, and neither is a square it hasn't seen.
    An action of a companion the referee controls gets only the rejection `party.control.referee_controls`, unless a
    referee passes `visibility=referee`. An action that names its targets instead of placing an area gets no squares,
    and `affected` has the creatures it names. An accepted action that isn't magic, such as an attack, and the use of
    an item the party hasn't identified, get neither.

    The preview takes the session lock, rolls no dice, and changes nothing, so `revision` stays the same.
    """
    _require_visibility(visibility, principal, of="previews")

    def preview(game: GameSession) -> TacticalAreaPreview:
        _require_mode(game, SessionMode.TACTICAL)
        return tactical.preview_tactical_area(game, action, visibility=visibility)

    return _sessions(request).read(principal.client, session_id, preview)


@router.post(
    "/{session_id}/payment/preview",
    summary="Preview a payment",
    response_description="Each member's share of the price, or the reasons the session would refuse the command.",
    responses=problem_responses(
        {
            403: [_REFEREE_MEMBER, "`referee_required`: A player set a non-`null` `source` on the command. Omit it."],
            404: [_NOT_FOUND],
            409: [_BUSY],
            422: [VALIDATION_ERROR + " Choose a `command_type` that has a payment preview."],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def preview_payment(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    command: Annotated[PaymentCommand, Body(discriminator="command_type")],
) -> PaymentPreview:
    """Show who would pay and what each member would give.

    Send a `purchase_equipment`, `purchase_healing`, `seek_retainers`, or `use_feature` command exactly as you'd
    send it to `POST /v1/sessions/{session_id}/commands`. The same role checks apply.

    Check `rejections` first. A refusal and a free service both have empty payment lists. Otherwise, for each
    member in `payers`, read the same index in `payments_cp` for the cost in copper pieces after change and in
    `item_ids` for the goods they'd give. The preview includes a buyer who pays alone. It covers the price of
    the command and excludes separate tolls, wages and anything a trap or trigger takes.

    The server holds the session lock while osrlib tries the command on a copy. The session, its dice, event log
    and revision stay unchanged. A later command can change the price or who pays.
    """
    _require_sender(command, principal)
    return _sessions(request).preview_payment(
        principal.client, session_id, command, authorize=_require_order(principal, command)
    )


@router.post(
    "/{session_id}/commands/preview",
    summary="Preview a command",
    response_description="The rejections the session would return for the command now, and the revision it judged "
    "the command at.",
    responses=problem_responses(
        {
            403: [
                _REFEREE_COMMAND,
                _REFEREE_MEMBER,
                "`referee_required`: A player set a non-`null` `source` on the command. Omit it.",
            ],
            404: [_NOT_FOUND],
            409: [_BUSY],
            422: [
                VALIDATION_ERROR + " Missing or unknown `command_type` values return this code too.",
                _PARTY_FULL + " `POST /v1/sessions/{session_id}/commands` returns the same problem for the command.",
            ],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def preview_command(
    request: Request, principal: CurrentPrincipal, session_id: SessionId, command: CommandBody
) -> CommandPreview:
    """Return the rejections that `POST /v1/sessions/{session_id}/commands` would return for a command now.

    Send the command as you would send it to `POST /v1/sessions/{session_id}/commands`. An empty `rejections` means
    the session would accept the command now. Use this operation for a command the player is about to send that no
    narrower preview covers, such as a `move_combatant` with a path the player drew by hand. In a tactical battle,
    `GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview` lists the accepted choices at a lower
    cost, and in `battle` mode `POST /v1/sessions/{session_id}/battle-round/preview` judges a round's declarations.

    osrlib runs the command on a copy of the session, which it makes with a save and a load, and discards the copy.
    The session, its `revision`, and its event log stay as they are, and the response has no events. The copy runs
    the whole command, including the monsters' turns that a tactical command sets off, so a preview takes as long as
    the command itself, plus the save and the load, and holds the session lock for that time. Call it once for a
    command, not on every cursor move.

    The same party limits apply to previews and commands. When 100 characters wait in town, `leave_behind`
    gets 422 `party_invalid` unless the party has fallen.

    The role checks are the ones `POST /v1/sessions/{session_id}/commands` makes: a player who previews a referee
    command gets 403 `referee_command`, a player who previews an order to a member whose orders only the referee gives
    gets 403 `referee_member`, and a player who sets `source` gets 403 `referee_required`. The answer is
    for the session at the response's `revision`. Pass that as `expected_revision` when you send the command, and
    a 409 `revision_conflict` then means the session changed after the preview.

    The request takes no `expected_revision`, `visibility`, or `include`, and needs no `Idempotency-Key`, because
    it changes nothing.
    """
    _require_sender(command, principal)
    previewed = _sessions(request).preview(
        principal.client, session_id, command, authorize=_require_order(principal, command)
    )
    return CommandPreview(rejections=list(previewed.rejections), revision=previewed.revision)


@router.get(
    "/{session_id}/view",
    dependencies=[LINKS_LICENSE],
    summary="Get the player view",
    response_description="osrlib's player-visible session state, including known map and encounter IDs.",
    responses=problem_responses({404: [_NOT_FOUND], 409: [_BUSY], 500: [INTERNAL_ERROR, _UNREADABLE]}),
)
def get_player_view(request: Request, principal: CurrentPrincipal, session_id: SessionId) -> PlayerView:
    """Return osrlib's `PlayerView`: everything the players may see at the session's current revision.

    Render your game screen from this object (or pass `include=view` to `POST /v1/sessions/{session_id}/commands` to
    receive `PlayerView` alongside `revision` in one response, because standalone `PlayerView` omits `revision`).
    Acquires the session lock so the snapshot always reflects state between commands. The view never includes
    unexplored cells, monster hit points, referee rolls, or the secret feature-handle key.

    Key fields for rendering a client UI:

    - `mode`: current session mode, which governs legal commands (`GET /v1/sessions/{session_id}/commands`).
    - `hour` and `daytime`: the hour of the day, 0 to 23, and whether it's day by the adventure's `dawn_hour` and
      `dusk_hour`. A level in `explored` whose `light` is `"open_sky"` is lit by day and dark at night, and the
      players get a `light` event at `exploration.light.dawn` or `exploration.light.dusk` when the hour passes one
      there.
    - `effects`: each member's effects. A light from a carried item has `light_source` (`"torch"`, `"lantern"`, or
      `"sword"`), and a torch's `in_hand` is `true` when a battle `attack` that names no weapon swings it. An effect
      whose `kind` is `"lasting_modifier"` is a curse or a blessing that the adventure or the referee laid on the
      member, with a `label` to show, its `modifiers`, and an opaque `modifier_handle`. The member's `thac0`, `saves`,
      and `armour_class` don't include it.
    - `location`: `kind` is `"town"` in town, or `"dungeon"` with `dungeon_id`, `level_number`, `[x, y]` `position`,
      and `facing`.
    - `party`: party members in marching order, with in-session `id` (such as `"character-0001"`, passed as
      `character_id` to commands), hit points, conditions, inventory, `scores`, `armour_class`, `thac0`, `saves`,
      `movement_rate_feet`, `encumbrance`, and `thief_skills`. Combat stats include bonuses and curses from worn
      unidentified magic items while `inventory` masks unidentified names (such as `"a shield with a faint aura"`).
      An identified spell scroll's `inventory` entry has `spells`, the spells left on it in the order `use_item`
      reads them, to offer as `use_item`'s `spell_id`. A revealed curse sets an item's `cursed`, and `stuck` is
      `true` while it binds the bearer, so `unequip_item`, `drop_items`, `give_items`, and `take_items` refuse it
      with `items.curse.stuck`. An ammunition entry's `template.fired_by` lists the weapons that fire it, and an
      enchanted stack shows `base_item_id` and `fired_by` before the party identifies it.
    - `party`, for a game with retainers or companions: a member's `kind` is `"player_character"`, `"retainer"`, or
      `"companion"`. `ordered_by` is the player character whose player may give the member's orders, or `null` when only
      the referee may. `controller_id` is the player character who controls the member. `retainer` has a retainer's
      terms, what they're owed, and whether they're `deserting`.
      `retainer_limit` and `reputation` describe a member as an employer.
    - `companions` and `marching_order`: `companions` lists each companion the referee controls as osrlib's
      `CompanionView`, with only what the party can observe: name, apparent class, weapons in hand, armour and shield
      worn, conditions, and whether they're dead. They aren't in `party`. Draw the party in the order of
      `marching_order`, and look each ID up in `party` and then in `companions`.
    - `town_applicants`, `town_seek_retainers_rejections`, `town_retainer_search_fee_gp`, `town_offer_rejections`, and
      `town_hiring_ill_will`: what a hiring screen in town needs. `town_settle_rejections`, `town_settle_funds_cp`,
      `town_enter_dungeon_rejections`, `town_dismiss_rejections`, and `promote_rejections` answer for paying,
      dismissing, and promoting members, and `class_choice_rejections` for a normal human's class. `promote_rejections`
      has an entry for every member in `marching_order`.
    - `town_recruit`: the player character who waits after a `roll_recruit`, with the ability scores and what each
      class asks for, or `null`. `town_roll_recruit_rejections`, `town_enrol_recruit_rejections`, and
      `town_leave_behind_rejections` list osrlib's reasons for refusing `roll_recruit`, `enrol_recruit`, and
      `leave_behind`. They don't count the server's limits. Even with no rejections, `leave_behind` gets
      422 `party_invalid` when `away` has 100 or more entries unless `party_fallen` is `true`.
    - `town_features`: the people and places in town that the party can do something with, in the form of a feature in
      `explored`. The view has them in every mode, and `use_feature` accepts them in `town` mode.
    - `town_offered_services` and `town_service_kinds`: the places the author listed, each with its `kind`, `name`, and
      `description`, and the kinds of service the town has. When the author listed none, the first is empty and the
      second has every kind. `town_services` is the author's free text and affects no command.
    - `town_sell_rejections`: in town, why `sell_treasure` would refuse each gem or piece of jewellery, keyed by its
      instance ID.
    - `travel` shows the map as the party knows it, or `null` without a map. Use `travel.moves` for the next
      step. Check each move's `can_lose_way` and `forced_may_owe_rest` for risks before marching and
      `travel.day.days_until_rest` for how many marching days remain. `travel.at` shows where the party believes
      it is. On a map, `can_travel_to_town` is always `false`.
    - `expedition_open` tells you whether the party still has a trip to settle. `expedition_members` lists
      participants and `award_survivors` lists who would share a positive award on return. Check `victory_pending`
      for a quest victory that awaits a safe return. After a fall, `fallen_members` lists who fell.
    - `away` lists the characters waiting in town with their `town_id`, `town_name`, and level when known.
      In town, `town_rejoin_rejections` gives osrlib's reasons for refusing `rejoin` by character ID. Check
      `party_fallen` before you offer `rejoin` or `carry_on`.
    - `dungeons`: IDs and names of dungeons the party has entered. `can_travel_to_town` states whether
      `travel_to_town` is currently usable from the party's position. It's `false` for a party that can't walk,
      such as an overloaded one, and `exploration.move.cannot_move` refuses the step, the stairs, the trip, and
      the start into a dungeon.
    - `explored`: the party's known map for each level. Each entry includes mapped `cells` and `edges`, entered
      `areas` with their names, descriptions, and walked cells, visible `features` with opaque `feature:` IDs,
      known `transitions` without destinations or gates, and `entrance` when that cell is known. A feature's
      `emptied` is `true` once the party empties that authored cache. A generated cache disappears instead.
      Read `emptied` here in place of the old `emptied_caches` list. The `trap_state` of a feature or an area
      is the trap's state as the party knows it, including `"removed"` for a trap that a thief or a referee's
      `set_trap_state` disarmed. An edge's `trap_state` marks a known room trap beyond that edge, which can be a
      door or an open side, and shows `"sprung"` over `"found"` over `"removed"` when the edge has two. A door's
      `door_held` and `door_wizard_locked` are `true` while a *hold portal* or a *wizard lock* that the party knows
      of is on it. `door_stuck` and `door_locked` record obstacles the party has discovered. A `false` value
      leaves that obstacle uncertain. A cache's `guarded` is `true` while monsters the party met in its area guard it.
      Feature cache contents, hidden caches and transitions that the party hasn't found, and destinations that the
      party hasn't learned stay omitted. A feature's `uses` lists the acts the party can choose with `use_feature`.
      Each has an opaque `use:` handle in `id`, a `label` such as `"Pull the lever"`, a `price` or `null`, the
      `rejections` the command would get now, and `member_rejections` for each member who could act. The rejections
      are empty in `town`, `battle`, and `tactical` mode, where the command can't work the feature. `use_label` and
      `use_rejections` repeat the act of a feature with exactly one, and are empty for a feature with several. An
      area's `groups` lists the calm monsters that the party left there, to offer an `approach`, and
      `groups_description` is their text. Both are empty for every area but the one the party stands in. An
      area's and a feature's `description` and the view's `town_description` have the text that is current when
      the server builds the view. An adventure can give each one other text for a state of the game, and a cache
      other text once the party has emptied it, so show the text of the latest view.
    - `features_here`: the feature IDs that `inspect_treasure`, `remove_treasure_trap`, and `take_treasure` accept as
      `feature_id` from where the party stands. It's empty outside `exploring` mode. It lists a guarded cache, which
      the three commands refuse with `exploration.feature.guarded`. A cache in a room whose monsters the party
      hasn't met looks and answers as a cache in an empty room does.
    - `door_targets`: the doors on the sides of the party's cell that a door spell can name, each with the `ref` to
      send in `targets`, its `direction`, and `door_open`. It's filled in `exploring` and `encounter` mode.
    - Exploration rejection maps: in `exploring` mode, the rejections the session would give five commands from each
      member now, keyed by member ID, with an empty list where it would accept the command. Read them to disable a
      member's control and show the reason instead of sending the command to find out. On each door of the party's
      cell, an edge's `listen_rejections` answers `listen_at_door` and its `pick_lock_rejections` answers
      `pick_lock`, with the door's direction from the party's cell as `direction`. `search_rejections` answers
      `search` of the party's cell, keyed by member ID and then by `kind` (`"secret_doors"`, `"room_traps"`, or
      `"construction"`). On each feature in `features_here`, `inspect_rejections` answers `inspect_treasure` and
      `remove_trap_rejections` answers `remove_treasure_trap`. Each map has an entry for every member, the dead
      included, and is empty on every other edge and feature and in every other mode. A remove-trap entry has
      `exploration.feature.unknown` until the party finds a trap on the cache, whether or not it has one, and a
      pick-lock entry answers for a door as for a locked one until the party unlocks it or learns that it has no
      lock. A `pick_lock` at a closed door with no lock is accepted with a `door` event at
      `exploration.door.not_locked`, and from then on the entry has `exploration.lock.not_locked`. A door that
      stands open with no lock has `exploration.lock.not_locked` at once. A failed pick
      has a `door` event at `exploration.door.pick_failed`, and a pick at a wizard lock the party knows of gets
      `exploration.lock.wizard_locked`.
      The codes also include `session.command.member_confused` for a confused member and
      `session.command.member_weakened` for a weakened thief's pick, inspection, or removal.
    - `encounter.tactical`: osrlib's `TacticalView` of a battle on a grid, and `null` in every other mode. It has
      the battlefield as the party knows it, each member and each monster on the field that isn't invisible with
      its `square` and `facing`, the `bodies` of fallen monsters and NPCs, `round_open`, who can act in `acting`,
      and each member's `movement_left` in movement points. `session_played` lists the confused members whose turns
      the session plays this round.
      A square is 5 feet across and is an `[x, y]` pair, where `x` grows to the east and `y` to the south. When the
      session builds the field from the map, the squares are numbered on the dungeon level, two to a 10-foot cell,
      `seen` lists the squares the party sees, and `width`, `height`, and `origin` are `null`. `seen` has the
      squares of the cells in the party's map memory, the squares of the combatants and the bodies, and the squares
      along each open line of sight from a member to a monster or a body, which leave `seen` when the line closes.
      `walls` lists the walls beside a seen square and each side of a seen square where the ground ends in rock or
      at the end of the battlefield. Read `exits` first, because an exit takes precedence over a wall.
      On a referee's field or the open field of a wilderness hex, `seen` is `null`. Draw the full rectangle from
      `width`, `height` and `origin`. The open field measures 37 by 25 squares from `[0, 0]`, with an exit on
      every outer edge. Keys in `walls` and `exits` name a square's `north` or `west` side. On the open field,
      `"37,12:west"` is the east edge of `[36, 12]` and `"6,25:north"` is the south edge of `[6, 24]`.
      Use the turn preview's `square` and `exit` together. The view omits a campfire's square.
      Read `lit` and `seen_by` on each group for lighting.
    - `encounter.groups[].approaching` is `true` for a group on its way to the grid on a hex. Leave it out of
      target lists. Its `distance_feet` measures the gap to where the party formed up. At 120 feet,
      the group tries to enter on the next declaration. Otherwise `distance_feet` on a grid measures from the
      nearest member to the nearest visible monster in the group, or is `null` if none is visible there.
      A group that joins a grid within 120 feet on a hex or at any distance in a dungeon shows
      `approaching: false` and `distance_feet: null` while it waits to enter. Arriving monsters try the east
      edge first on the open field or the monsters' anchor first on other fields. Read `combatants` for
      positions. Darkness doesn't hide monsters here. Keep declaring rounds and ending turns while `mode`
      is `tactical`, even when the field looks empty. If no living monster is on the field or waiting to
      enter, the nearest approaching group can advance to 120 feet in one round.
    - `take_items_rejections`: the rejections a `take_items` would get now, keyed by the member whose goods are
      taken and then by the member who takes them. Offer a member's goods to another member when the list is
      empty. The taker has to be able to act, and the source has to be dead, paralysed, or asleep.
    - `wake_member_rejections`: the rejections a `wake_member` would get now, keyed by the sleeper and then by the
      member who wakes them, in `town`, `exploring`, and `encounter` mode, and empty in the other modes. A member
      who isn't asleep gets `exploration.wake.not_asleep`, and one whose sleep doesn't come from a *sleep* spell
      gets `exploration.wake.not_enchanted`.
    - `party_columns`, `rank_width`, and `party_columns_rejections`: the party's `set_party_columns` setting
      (`null` when the space decides), how many members stand side by side in each rank, and the rejections a
      `set_party_columns` with each value would get now, keyed `"none"`, `"1"`, `"2"`, and so on.
    - `spell_names`, `reversed_spell_names`, and `spell_levels`: the name and level of every spell ID the view
      shows. Each member's `spell_slots`, `preparable_spells`, and `learnable_spells` give what a `prepare_spells` or
      `learn_spell` dialog offers that member. A member's `can_prepare_now` says whether the session accepts a
      `prepare_spells` from them now, `needs_sleep_to_prepare` says whether they have to sleep first, and
      `reverses_at` says whether they choose a reversible spell's form at `"memorize"` or at `"cast"`. The names
      include the spells on an identified scroll.
    - `spell_modes` and `reversed_spell_modes`: what a cast dialog offers for each spell in `spell_names`, in its
      normal form and its reverse. Each entry is osrlib's `SpellModeView` of one usage: its `key`, which you send as
      `cast_spell`'s `mode`, a battle `cast` declaration's `spell_mode`, or a scroll's `mode`, its `display_name`,
      whether it's `manual`, what a manual usage is aimed at in `manual_target`, and the checks the session makes
      of its targets (`targeting`, `min_targets`, `max_targets`, `accepts_cells`, `accepts_doors`, `target_group`,
      `one_target_per_missile`, and `scroll_missile_count`). A usage whose `accepts_doors` is `true` takes one ref
      from `door_targets`.
      `spell_ranges` and `reversed_spell_ranges` give each form's range as osrlib's `RangeSpec`, and
      `spell_range_texts` and `reversed_spell_range_texts` give it as the spell's page prints it, to show the player.
      Each member's `mode_missile_counts` and `reversed_mode_missile_counts` give how many targets that member's
      cast of each missile usage takes, keyed by spell ID and then by usage key, such as
      `{"magic_missile": {"missiles": 3}}`. `missile_counts` and `reversed_missile_counts` give the first missile
      usage's count of each spell, which differs from another usage's count only for a spell that an adventure
      bundles.
    - A member's `encumbrance`: osrlib's `EncumbranceView` of what the member carries under the session's
      encumbrance option. `mode` is the option (`"none"`, `"basic"`, or `"detailed"`), `carried_coins` is the
      weight that option counts, `max_load_coins` is the most the member can carry and still move, `movement_bands`
      lists the detailed encumbrance bands as `{up_to_coins, movement_rate_feet}`, and `carrying_treasure` is the
      referee's judgment that `set_carrying_treasure` sets. `treasure_room_coins` is how many more coins of
      treasure the member can take and still move, or `null` under `none`. Show a load such as "1,590 of 1,600
      coins" from it, and read `movement_rate_feet` for the rate. Send `exchange_coins` in town to lighten a purse.
    - `item_names` and `item_names_plural`: what to call each item ID the view shows, in a member's `inventory` or
      in the `contents` of a pile in `piles`. `valuable_names` has the own name of each gem or piece of jewellery
      that has one, keyed by its instance ID, to show in a list. `valuable_phrases` has what to call each of those
      pieces in the middle of a sentence, with its article and its case, such as `"a silver altar candlestick"` or
      `"Ossor's Eye"`. A gem or piece of jewellery in a member's `inventory` has `authored_id`, the ID the
      adventure's author gave the piece, or `""` when the author gave it none.
    - `encounter`: active encounter state, or `null`. In `battle` mode, use `declarers` to build
      `resolve_battle_round`. Pass a
      group's `id` as `target_group_id` for attacks, `close`, thrown splash items, and spells whose usage names a
      group (such as `fire_ball` and `sleep`). Each group also has `members` with individual `"monster-NNNN"` or
      `"npc-NNNN"` IDs, coarse `status` values, visible `conditions`, and `helpless`, which is `true` when players see
      that the creature is asleep, paralysed, or turned to stone. A group that no member can see has empty
      `visible_conditions` and `condition_counts`. In `battle` mode, use an `"alive"` member's `id` in `targets`
      for a `single` or `up_to_n` spell or scroll, or for an `attack`. In `tactical` mode, choose targets from
      `GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview`. A group's `waiting_or_unseen` means
      it has no visible figure and could still be waiting to enter. On a hex, `grid_at_feet` gives the distance
      at which combat moves to the grid and `tactical.monster_entry` shows the first entry square when known.
      In `encounter` mode, `round_commands` lists the play commands that take at least one round.
      `turn_undead_rejections` gives, for each member, the
      rejections a turning by that member would get now. `engage_rejections` gives the rejections an
      `engage_battle` would get now, such as `encounter.engage.nobody_able_to_act`. `ready_items` lists, for each
      member, each weapon, piece of gear with a combat use such as a torch, and shield in their pack as osrlib's
      `ReadyItemOption`: the `item_id` to send, the `rejections` the session would give the readying now, and
      `puts_away`, the equipped items it would put back in the pack first. `readying_takes_action` says how to send a
      readying. When it's `true`, the default, a readying takes the member's action: the `ready_item` command in
      `encounter` mode, a `ready_item` declaration in `battle` or a `ready_item` action in `tactical`.
      When it's `false`, a readying is free. Send the
      `ready_item` command in `encounter`, `battle`, or `tactical` mode. `ready_items` judges the form to send now,
      with an entry for every member in `encounter` mode, for each declarer in `battle` mode, and while readying is
      free for each member in `encounter.tactical.acting` in `tactical` mode. It's empty in every other case, and on
      a grid the turn preview's `magic` lists the `ready_item` actions. A group of a disguised creature shows the
      `label`, `family_id`, and `categories` of the template it appears as until the creature dies.
      A group's `intro` is the description of the creature the players are shown, or `""` when it has none. For a
      monster the adventure bundles, that's the `player_intro` its author wrote.
      In `tactical` mode, `ranks`, `front_rank`, `declarers`, `advance_feet`, `turn_undead_rejections`,
      `can_hide`, `hiding` and `can_back_stab` are empty, as are each group's `member_distance_feet` and
      `front_rank`. Use the turn preview for the member's choices. Outside `tactical` mode, `ranks` lists
      the rows of living members toward the nearest group in marching order. Its first row is `front_rank`.
      To find catalog templates matching a group's `family_id`, search
      `GET /v1/rules/monsters` with `q` and check `family_id` on `GET /v1/rules/monsters/{monster_id}`. In
      `encounter` mode, `evade_rejections` maps each `evade` `drop` value (`"none"`, `"treasure"`, and `"food"`) to
      the rejections the session would give that `evade` now, and an empty list means it would accept it. Read it to
      enable or disable each choice of a flee menu, and show the reason, such as
      `encounter.evade.nobody_able_to_act` when no living member can act or `encounter.evade.cannot_move` when a
      member can't move. `encounter.evade.cannot_move` has a `reason` param, `"entangled"` or `"overloaded"`, and
      a `character` param with the first member in marching order that the reason applies to. The map is empty in
      `battle` and `tactical`, where the session refuses `evade`. While monsters pursue the party, `pursuit_gap_feet`
      is the distance to the nearest pursuer, and each group's `distance_feet` follows the chase. A group's
      `pursuing` is `true` while it chases the party. A group that stops pursuing, such as one that fell more than
      120' behind, stays in `groups` with `pursuing` set to `false` and a `distance_feet` that grows as the party
      flees. Your client decides from `pursuing` and `distance_feet` whether to show such a group. A keyed area's
      encounter opens when the party walks into the area, not on a step inside it. On a return visit, survivors the
      party left hostile meet it hostile, and calm ones open no encounter. `description` is the author's text for what
      the creatures are doing. A party that evades or escapes a keyed area's monsters goes back to the cell it entered
      the area from, and a `party_moved` event is the last event of that command. `evade_returns_to` has that cell, or
      `null` when the party would stay where it is.
    - `journal` and `quests`: discovered journal entries, and active and failed quests. A quest's `status` is
      `"active"`, or `"failed"` once the party can no longer complete it, so show the two apart. A completed quest
      leaves the list. Each journal entry has a `speaker`, the attribution the author wrote, or `null`, and a quest's
      `speaker` is `""` when the author gave none.
    - `party_light` shows what lights the party now (`daylight`, `campfire`, `carried`, or `none`). A light
      effect's `light_radius_feet` still gives its range when darkness suppresses it.
    - `supplies`: how long the party's light and food last, in rounds and days, so a client can show "light left"
      and "food left" without counting items. `light_reserve_usable` says whether the party has what a
      `light_source` for a carried torch or lantern needs. The party eats and drinks from what it carries together,
      so `food_days` is the party's rations divided by the number of living members who aren't petrified, rounded
      down, and `food_days_shared` is the same number. `food_short_first_ids` names the members who go short at the
      first feeding the rations don't cover. `waterskins` counts the living members' waterskins. `water_short_ids`
      names every living member who isn't petrified when none of them carries a waterskin, and it's empty when any
      of them carries one. `supplies` leaves out what a companion the referee controls carries, but counts the
      companion among the members who eat and drink. So the party's food can last longer than `food_days` says, and a
      companion's waterskin can water members whom `water_short_ids` names. In town, meals use no packed rations.
    - `rests`: what each `kind` of `rest` would do if the party took it now: how long it lasts, the hour it ends,
      whether it counts as sleep, whom it heals, and whether monsters can interrupt it. It's empty when the party
      can't rest. `clears_rest_owed` tells you whether the rest settles a day off owed after marching.
      The hour at any `clock_rounds` is `(start_hour + clock_rounds // 360) % 24`.
    - `town_healing_prices`: gold-piece prices for temple services accepted by `purchase_healing`.
      `town_healing_funds_gp` pools the coins the party can spend on a fee or equipment before rounding down
      to whole gold pieces. A service is affordable when its price is at most that number.
    - `town_healing_rejections` and `town_healing_caster_levels`: in `town` mode, for each member ID and then each
      temple service, the rejections `purchase_healing` without `caster_level` or `spell_mode` would get, leaving the
      fee out, and the lowest cleric level that can perform each service the member can receive. An empty list means
      the temple can perform the service for that member, and the temple refuses a service that would do nothing,
      with `town.healing.no_effect` and a `reason` param. Read both to build the temple screen, and send the level as
      `caster_level`. Both maps are empty outside `town` mode.
    - `town_healing_mode_rejections` and `town_healing_mode_names`: for each service that the temple sells in more
      than one usage, such as `cure_light_wounds` in `heal` and `cure_paralysis`, the same answer as
      `town_healing_rejections` for each usage, keyed by member ID, service, and usage key, and each usage's display
      name. Offer each usage with an empty list, and send its key as `purchase_healing`'s `spell_mode`.
      `town_healing_rejections` answers for each service's first usage only.
    """
    return _sessions(request).read(principal.client, session_id, build_player_view)


@router.get(
    "/{session_id}/rules/spells/{spell_id:path}",
    dependencies=[LINKS_LICENSE],
    summary="Get a spell the player view names",
    response_description="osrlib's `SpellTemplate`, from the session's spell catalog.",
    responses=problem_responses(
        {
            404: [
                _NOT_FOUND,
                "`not_found`: The player view's `spell_names` has no entry for this spell id (`resource` is `spell`). "
                "Read the ids from `GET /v1/sessions/{session_id}/view`. For a built-in spell the view doesn't name, "
                "call `GET /v1/rules/spells/{spell_id}`.",
            ],
            409: [_BUSY],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def get_session_spell(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    spell_id: Annotated[
        str,
        Path(
            description="Spell id from a key of `spell_names` in the player view, such as `magic_missile`, or "
            "`@mines/glow` for a spell from another adventure."
        ),
    ],
) -> SpellTemplate:
    """Return osrlib's `SpellTemplate` for a spell that the session's player view names in `spell_names`.

    A session's adventure can add spells to the built-in catalog, and `GET /v1/rules/spells/{spell_id}` serves only
    the built-in ones. This operation also answers for a spell the adventure adds, and for a spell from another
    adventure, whose id has the form `@<key>/<id>`. Such a spell isn't in osrlib's `GameSession.effective_spells`, and
    the game's state has its definition.

    The player view already has what a cast dialog needs: each usage's key, label, and target checks in
    `spell_modes`, each form's range in `spell_ranges` and `spell_range_texts`, and each member's missile counts in
    `mode_missile_counts`. Call this operation for the rest of the spell, such as its `spell_list`, its `duration`, and
    the text in `intro` and in each mode's `prose`, to show a spell's full description.

    The operation serves the spells in `spell_names` and no others: the ones in a member's `spell_book`,
    `memorized_spells`, `preparable_spells`, or `learnable_spells`, the ones on an identified scroll, the ones behind an
    effect on a member, and the `starting_spell_ids` that a class in `town_recruit` offers. So it answers for a spell
    the adventure adds as soon as a member could prepare or learn it, or a recruit could start with it. A spell the view
    doesn't name gets 404 `not_found`, whether or not the session's catalog has it, so the response doesn't reveal a
    spell on an unidentified scroll or a spell the adventure keeps for its monsters. A player and a referee get the same
    answer.
    """

    def read(game: GameSession) -> SpellTemplate:
        if spell_id not in build_player_view(game).spell_names:
            raise not_found("spell", spell_id, among="in the session's player view")
        for spell in (*game.effective_spells.spells, *_carried_spells(game)):
            if spell.id == spell_id:
                return spell
        raise not_found("spell", spell_id, among="in the session's catalogs")

    return _sessions(request).read(principal.client, session_id, read)


@router.get(
    "/{session_id}/rules/classes/{class_id}",
    dependencies=[LINKS_LICENSE],
    summary="Get a party member's class",
    response_description="osrlib's `ClassDefinition` of the party member's class.",
    responses=problem_responses(
        {
            404: [
                _NOT_FOUND,
                "`not_found`: No party member in the player view has this `class_id` (`resource` is `class`). Read "
                "the ids from `party[i].class_id` on `GET /v1/sessions/{session_id}/view`.",
            ],
            409: [_BUSY],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def get_session_class(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    class_id: Annotated[
        str,
        Path(description="Class id from `party[i].class_id` in the player view, such as `magic_user`."),
    ],
) -> ClassDefinition:
    """Return osrlib's `ClassDefinition` for the class of a party member, including a class the party brought.

    A character can have a custom class that osrlib's catalog doesn't include, and `GET /v1/rules/classes/{class_id}`
    serves only the built-in classes. This operation returns the definition osrlib uses for the member, read from
    `Character.definition`. `progression` has one row for each level, with the `spell_slots` a spell dialog needs,
    `thac0`, `saves`, and the XP the level takes.

    The operation serves the classes of the members in the player view's `party` and no others. When two members have
    the same `class_id`, it returns the definition of the first in marching order. Any other class gets 404
    `not_found`. So does the true class of a companion the referee controls, because the view's `companions` might show
    another. The class it shows there is always a built-in one, so read it from `GET /v1/rules/classes/{class_id}`. A
    player and a referee get the same answer.
    """

    def read(game: GameSession) -> ClassDefinition:
        shown = {member.id for member in build_player_view(game).party if member.class_id == class_id}
        for member in game.party.members:
            if member.id in shown:
                return member.definition
        raise not_found("class", class_id, among="of a member of the session's party")

    return _sessions(request).read(principal.client, session_id, read)


@router.get(
    "/{session_id}/referee-view",
    dependencies=[LINKS_LICENSE],
    summary="Get the referee view",
    response_description="osrlib's `RefereeView` of the session.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may read the referee view. Players call "
                "`GET /v1/sessions/{session_id}/view`."
            ],
            404: [_NOT_FOUND],
            409: [_BUSY],
            500: [INTERNAL_ERROR, _UNREADABLE],
        }
    ),
)
def get_referee_view(request: Request, principal: RefereePrincipal, session_id: SessionId) -> RefereeView:
    """Requires a `referee` API key. Return osrlib's `RefereeView` of the session.

    Acquires the session lock to return a consistent snapshot containing the full embedded adventure (`adventure`,
    with the `referee_notes`, `referee_sections`, and `roster` that the player view leaves out), all spawned
    monsters with hit points and group `monster_ids`, active effects, trigger flags, `command_log`, and `event_log`.
    `command_log` has the one-day rests and one-round waits that a long `rest` or `wait` is made of, and the
    `conclude_rest` that closes a long rest, rather than the command you sent.
    `away` includes the full records of characters waiting in town.
    `winning_quests` lists active quests whose completion now would call for immediate victory. The field
    is absent when no quest qualifies.
    On a map, `journey` shows the party's true position. Keep it private. The player view's `travel.at` shows
    where the party believes it is.
    `flag_rounds` has the round of each flag's most recent write, from which an adventure's `time_elapsed` trigger
    that names the flag counts its turns.
    The view omits the master seed, RNG state, and secret feature-handle key. `feature_handles` maps each feature to
    the `feature:` ID the player view shows for it, keyed `"{dungeon}:{level}:{feature id}"` for an authored feature,
    `"town:{feature id}"` for a feature of the town, and by cache ID for a generated cache. Use the view to power a
    referee dashboard or choose referee commands for `POST /v1/sessions/{session_id}/commands`. To create a restorable
    snapshot or export the master seed and feature-handle key, call `POST /v1/sessions/{session_id}/saves` and `GET
    /v1/saves/{save_id}/document` instead.

    `clear_member_condition_rejections` gives, for each member and each condition the member has that a referee can
    set, the rejections a `clear_member_condition` would get. An empty list means the clear ends the referee's
    effect, and `party.condition.not_set` with the `reason` `"other_cause"` means that only another cause, such as a
    *sleep* spell, gives the member the condition. `GET /v1/rules/commands/set_member_condition` lists the
    conditions a referee can set in its schema's `condition` enum. `dungeon_state.trap_beliefs` has what the party
    believes of a trap after a `set_trap_state` that it didn't witness.
    """
    return _sessions(request).read(principal.client, session_id, build_referee_view)


@router.get(
    "/{session_id}/events",
    dependencies=[LINKS_LICENSE],
    summary="Read the event log",
    response_description="Chronological page of events and messages, with `next_after` cursor.",
    responses=problem_responses(
        {403: [_REFEREE_EVENTS], 404: [_NOT_FOUND], 409: [_BUSY], 500: [INTERNAL_ERROR, _UNREADABLE]}
    ),
)
def list_events(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    after: Annotated[
        int,
        Query(
            ge=0,
            description="Number of events of the requested `visibility` to skip (0 or greater, defaults to 0). Pass "
            "`next_after` from the previous response to fetch new events.",
        ),
    ] = 0,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=500,
            description="Maximum number of events to return, from 1 to 500. Defaults to 100.",
        ),
    ] = 100,
    visibility: VisibilityQuery = Visibility.PLAYER,
) -> EventPage:
    """Return a chronological page of events logged since the game began, oldest first.

    `after` counts events within the requested `visibility` (`player` by default, or `referee` with a referee key).
    Pass `next_after` from the previous page as `after` to catch up after a reconnect. You have reached the end of
    the log when `next_after` equals `total`.

    With `player` visibility, you get osrlib's player copy of each player event in the loaded game.
    `messages` uses the copies. Each copy blanks fields that can contain an id the adventure's author wrote,
    such as a trap's `trap_ref` or a defeated monster's `template_id`. It also blanks a defeated monster's `xp`.
    If a newer osrlib wrote an event this server doesn't recognize, the player gets only its `event_type`,
    `code` and `visibility`. With `referee` visibility, you get every event from the loaded game with all its
    fields. osrlib returns a copy for every player event, so `after`, `next_after` and `total` count the log's
    player events one for one.

    On a wilderness hex, `battlefield_set` with code `tactical.field.open` includes `width` and `height` even
    for players. Visible placements follow. A `group_approached` event (`tactical.group.approached`) reports
    `group_id` and `distance_feet` for a group still off the field. Refresh `encounter.tactical.combatants`
    when a monster rises in place or becomes visible, because the event doesn't include its square.

    The log uses the current event format even for an older save. Read `cause` on `game_over` and use the
    matching line in `messages` for display. A purchase lists one id per unit in `item_acquired.item_ids`.
    A command response with `Idempotent-Replayed: true` can still use the format from before an upgrade.

    Because `POST /v1/sessions/{session_id}/commands` already returns the events caused by each command, you only
    need this endpoint when reconnecting, syncing across multiple clients, or reading events from before a save was
    restored. `CommandOutcome` omits `next_after`, and one command can emit zero or several events, so persist
    `next_after` from this endpoint rather than adding `len(CommandOutcome.events)` when other callers may also act
    on the session.
    """
    _require_visibility(visibility, principal)

    def read(game: GameSession) -> list[_LoggedEvent]:
        return _shown(game.event_log, visibility)

    shown = _sessions(request).read(principal.client, session_id, read)
    window = shown[after : after + limit]
    # Copy only the page, so the copies cost time in proportion to `limit` and not to the length of the log.
    page = _sent(window, visibility)
    return EventPage(
        events=page,
        messages=[_message(event) for event in page],
        next_after=after + len(window),
        total=len(shown),
    )


@router.post(
    "/{session_id}/saves",
    status_code=201,
    summary="Save a session",
    response_description="New save metadata.",
    responses=problem_responses({404: [_NOT_FOUND]}),
)
def save_session(
    request: Request,
    principal: CurrentPrincipal,
    session_id: SessionId,
    body: Annotated[CreateSaveRequest, Body(default_factory=CreateSaveRequest)],
) -> SaveInfo:
    """Snapshot the session after its last accepted command into a new save and return the save's metadata.

    The save copies the session's `campaign` link so you can find and restore a checkpoint of this run.

    The request body is optional: pass `label` to name the checkpoint in save menus, or send an empty body. Reads
    the persisted session row without waiting for any command currently holding the session lock, and leaves the
    session and its `revision` unchanged. Pass the returned `id` to `POST /v1/saves/{save_id}/restore` to start a
    new session from this point, or to `GET /v1/saves/{save_id}/document` (referee only) to export the save.
    """
    db = _db(request)
    row = db.get_session_with_document(principal.client, session_id)
    if row is None:
        raise not_found("session", session_id)
    saved = db.insert_save(
        principal.client,
        session_id=row.id,
        campaign_id=row.campaign_id,
        campaign_run=row.campaign_run,
        adventure_id=row.adventure_id,
        adventure_name=row.adventure_name,
        label=body.label,
        mode=row.mode,
        clock_rounds=row.clock_rounds,
        document=row.document,
    )
    return save_info(saved)
