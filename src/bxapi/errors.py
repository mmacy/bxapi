"""The error format the API returns, and the exceptions that produce it.

Every error response is a problem document as RFC 9457 defines it, sent as
`application/problem+json`. A client reads `code` to decide what to do and shows `detail` to
a person:

```json
{
  "type": "about:blank",
  "title": "Not Found",
  "status": 404,
  "detail": "No session has the id 'ses_x'.",
  "code": "not_found",
  "request_id": "req_Zk3uY0mWq1x8Jr5cTt2aLw",
  "resource": "session",
  "id": "ses_x"
}
```

`request_id` is the id the server gave the request, which the `X-Request-Id` response header has
too. The server logs it with the request, so whoever runs the server can find the request.

An endpoint raises [`ApiError`][bxapi.errors.ApiError], or calls one of the functions here
that build one, and [`install_error_handlers`][bxapi.errors.install_error_handlers] turns the
exception into the response. The same handlers convert a request that fails validation, an
osrlib exception, a busy database, and any other exception.

A command that osrlib refuses isn't an error. The command endpoint responds with status 200
and `accepted` set to `false`.
"""

import logging
import sqlite3
from collections.abc import Mapping, Sequence
from http import HTTPStatus
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from osrlib.core.validation import Rejection
from osrlib.errors import ContentValidationError, ReplayVersionError, SaveVersionError, StartRefused
from pydantic import BaseModel, ConfigDict, field_validator
from pydantic.json_schema import SkipJsonSchema
from starlette.exceptions import HTTPException as StarletteHTTPException

from bxapi.db import SessionRelation, StorageFull
from bxapi.models import left_out_when_none
from bxapi.request_ids import REQUEST_ID_HEADER, request_id_of
from bxapi.security_headers import API_HEADERS

__all__ = [
    "INTERNAL_ERROR",
    "MAX_CONTENT_MESSAGE_LENGTH",
    "MAX_DETAIL_LENGTH",
    "MAX_FIELD_ERRORS",
    "PROBLEM_MEDIA_TYPE",
    "VALIDATION_ERROR",
    "ApiError",
    "CampaignConflictReason",
    "DiceRange",
    "FieldError",
    "PayloadValidationError",
    "Problem",
    "ReplayLimit",
    "campaign_busy",
    "campaign_conflict",
    "campaign_refused",
    "campaign_unreadable",
    "conflict",
    "content_invalid",
    "content_too_large",
    "database_busy",
    "forbidden",
    "hand_off_refused",
    "install_error_handlers",
    "internal_error",
    "invalid",
    "is_reported_error",
    "not_found",
    "player_rejections",
    "problem_response",
    "problem_responses",
    "replay_busy",
    "replay_too_long",
    "replay_unavailable",
    "request_timeout",
    "session_in_campaign",
    "shorten",
    "storage_full",
    "stored_content_error",
    "unsupported_media_type",
    "validation_error",
]

PROBLEM_MEDIA_TYPE = "application/problem+json"
"""The media type of every error response."""

MAX_DETAIL_LENGTH = 1000
"""The most characters a problem document's `detail` has."""

MAX_FIELD_ERRORS = 20
"""The most entries the `errors` member of a `validation_error` or a `content_invalid` lists."""

MAX_CONTENT_MESSAGE_LENGTH = 256
"""The most characters the `msg` of an entry in the `errors` of a `content_invalid` has."""

VALIDATION_ERROR = (
    "`validation_error`: The request doesn't match the operation's schema. A required field is missing, a value has "
    "the wrong type or is out of range, or the body isn't valid JSON. `errors` lists the first 20 problems, and the "
    "`loc` of each is the path to the value. Fix the request before you send it again."
)
"""The OpenAPI entry for 422 `validation_error`, which every route under `/v1` that takes a body can return.

[`create_app`][bxapi.app.create_app] replaces it with an entry about query parameters on a route
that takes no body, and leaves it out on a route where every request matches the schema.
"""

INTERNAL_ERROR = (
    "`internal_error`: The server failed because of a bug. The response says nothing about the cause, and the server "
    "logs it. Report the request to the server's operator."
)
"""The OpenAPI entry for 500 `internal_error`, which every route under `/v1` can return."""

CampaignConflictReason = Literal[
    "run_open",
    "run_not_open",
    "other_session",
    "state_invalid",
    "key_taken",
    "adventures_full",
    "document_full",
    "no_map",
    "other_map",
    "already_opened",
]
"""The values of a `campaign_conflict` problem's `reason`."""

ReplayLimit = Literal["commands", "work"]
"""The values of a `replay_too_long` problem's `limit`."""

_CAMPAIGN_CONFLICTS: dict[str, str] = {
    "run_open": "The campaign has an open run. Close or abandon the run, then send the request again.",
    "run_not_open": "That run isn't the campaign's open run. Read open_run and last_run in the campaign's info.",
    "other_session": (
        "The session you chose doesn't belong to this run. "
        "Choose a session with the matching campaign id and run number."
    ),
    "state_invalid": (
        "osrlib can't read back what this request would store, so nothing changed. If you're closing a run, restore "
        "another save of the run and close the run with its session, or abandon the run. If you're opening one, open "
        "another adventure."
    ),
    "key_taken": (
        "An adventure already has that key, or a qualified id uses it for an item, a spell or other content. "
        "An unfinished quest can reserve the key for an item it needs. A character waiting in town can reserve "
        "the town's key. Send another key."
    ),
    "adventures_full": (
        "The campaign has reached its adventure limit. To play more adventures, a referee starts another "
        "campaign with the party state of the session that closed the last run."
    ),
    "document_full": (
        "With another adventure, the campaign would be larger than the server allows. To play more adventures, a "
        "referee starts another campaign with the party state of the session that closed the last run."
    ),
    "no_map": ("The campaign has no map. To use a placement or an adventure's map, create a campaign with a setting."),
    "other_map": (
        "The adventure bundles a map that isn't the campaign's. Send a placement for the campaign's map, or start a "
        "campaign with the adventure's map."
    ),
    "already_opened": "The first run fixes the adventure's placement. Add the adventure under another key.",
}

_MAX_TEXT_SHOWN = 128

_MAX_TAG_SHOWN = 64

_MAX_LOGGED_CONTENT_CHARS = 100_000

_BUSY_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})

_log = logging.getLogger("bxapi")


def shorten(text: str, limit: int) -> str:
    """Return text cut to at most `limit` characters, ending in `...` when it was cut.

    Use it on any text that can repeat what a caller sent, before it goes into a response.

    Args:
        text: The text to shorten.
        limit: The most characters to return. At least 3.

    Returns:
        `text` unchanged when it fits, and otherwise its start followed by `...`.

    Examples:
        ```python
        from bxapi.errors import shorten

        assert shorten("goblin", 10) == "goblin"
        assert shorten("x" * 50, 10) == "xxxxxxx..."
        ```
    """
    return text if len(text) <= limit else text[: limit - 3] + "..."


class DiceRange(BaseModel):
    """The numbers behind a `dice_out_of_range` error: what the dice can roll, and what the field accepts."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    highest: int
    """Highest total the expression can roll."""
    limit: int
    """Most that `highest` may be. When `highest` is more than `limit`, the dice roll too high."""
    minimum: int | None
    """Least that `highest` may be, which is 1, or `null` for a field that accepts dice that never roll above 0, such
    as the `count_dice` of `spawn_monsters`."""


class FieldError(BaseModel):
    """One part of a request, or of an adventure document, that failed validation."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    loc: list[str | int]
    """Path to the invalid value, as field names and 0-based array indices. On `validation_error`, it starts with
    `body`, `query`, `path`, or `header`. For an adventure document, it starts at the document's `payload`, like
    `["dungeons", 0, "levels", 0, "wandering", "table"]`, and it's empty for a problem with the adventure as a
    whole. The server truncates each string segment to at most 128 characters."""
    msg: str
    """Human-readable validation failure message, at most 128 characters on `validation_error` and 256 for an
    adventure document. For an adventure document, it's pydantic's message, or osrlib's after `Value error, `, and
    `detail` has the same message after the location."""
    type: str
    """Machine-readable validation error identifier, such as `missing`, `extra_forbidden`,
    `string_control_character`, or `value_error` for a check that osrlib makes on a value. A dice expression in a
    command has `dice_invalid` when osrlib can't read it, and `dice_out_of_range` when its highest total is one the
    field doesn't accept."""
    ctx: DiceRange | SkipJsonSchema[None] = left_out_when_none()
    """Present on `dice_out_of_range`: the highest total the dice can roll and the range the field accepts, so you can
    word the error without parsing `msg`."""


class Problem(BaseModel):
    """RFC 9457 problem document returned in every 4xx and 5xx error response.

    Every problem document includes `type`, `title`, `status`, `detail`, `code`, and `request_id`.
    The server omits the other members unless the specific `code` adds them:

    - `validation_error` adds `errors` and `error_count`.
    - `content_invalid` adds `errors` and `error_count` for an invalid adventure or setting payload or unknown
      placement fields. Only a referee sees these fields for stored content. If osrlib refuses to start a game
      for a reason other than the party, `content_invalid` adds `rejections`.
    - `party_invalid` adds `rejections` when osrlib refuses to start a game with the party.
    - `not_found` adds `resource` and `id`.
    - `revision_conflict` and `session_busy` add `revision`.
    - `hand_off_refused` and `campaign_refused` add `rejections`.
    - `session_in_campaign` adds `campaign_id` and `relation`.
    - `campaign_conflict` adds `reason`.
    - `replay_too_long` adds `limit`, `value`, and `maximum`.
    - `referee_command` adds `command_type`.
    - `referee_member` adds `member_id` and `rejections`.
    - `character_invalid` adds `rejections` when osrlib reports them. Otherwise it adds `field`
      and `id`, plus `index` when `field` is a list.
    - `storage_full` adds `used_bytes` and `max_bytes`.

    Later releases may add members, so ignore any member your client doesn't recognize.
    """

    model_config = ConfigDict(extra="allow", use_attribute_docstrings=True)

    type: str = "about:blank"
    """Always `"about:blank"`. Branch on `code` rather than `type`."""
    title: str
    """Standard HTTP status phrase, such as `"Not Found"`."""
    status: int
    """HTTP status code, matching the response status."""
    detail: str
    """Human-readable explanation of what went wrong, at most 1,000 characters."""
    code: str
    """Stable snake_case error identifier, such as `"not_found"`, for programmatic branching."""
    request_id: str | SkipJsonSchema[None] = left_out_when_none()
    """Request identifier matching the `X-Request-Id` response header, logged by the server.
    Include it when reporting an error to the server's operator."""
    errors: list[FieldError] | SkipJsonSchema[None] = left_out_when_none()
    """First 20 request problems for `validation_error`. For `content_invalid`, the first 20 problems in an
    adventure or setting payload or unknown fields in a placement. Only a referee sees problems in stored content."""
    error_count: int | SkipJsonSchema[None] = left_out_when_none()
    """Present with `errors`: total number of validation failures, including any omitted from `errors`."""
    resource: str | SkipJsonSchema[None] = left_out_when_none()
    """Present on `not_found`: kind of resource requested, such as `"session"` or `"character"`."""
    id: str | SkipJsonSchema[None] = left_out_when_none()
    """On `not_found`, the requested id (truncated to 128 characters with `...`). On
    `character_invalid` without `rejections`, the offending id value, such as an unknown item id."""
    revision: int | SkipJsonSchema[None] = left_out_when_none()
    """Present on `revision_conflict` and `session_busy`: the current revision of the session, or of the campaign for
    a `revision_conflict` on a campaign."""
    command_type: str | SkipJsonSchema[None] = left_out_when_none()
    """Present on `referee_command`: the `command_type` of the referee command a player sent."""
    member_id: str | SkipJsonSchema[None] = left_out_when_none()
    """Present on `referee_member`: the in-session id of the first member the player's command orders whose orders
    only the referee gives, such as `"character-0003"`."""
    field: str | SkipJsonSchema[None] = left_out_when_none()
    """Present on `character_invalid` when osrlib reports no `rejections`: the offending request
    field, such as `"class_id"`, `"purchases"`, or `"equip_item_ids"`."""
    index: int | SkipJsonSchema[None] = left_out_when_none()
    """Present on `character_invalid` when `field` is a list: 0-based index of the offending
    entry."""
    used_bytes: int | SkipJsonSchema[None] = left_out_when_none()
    """Present on `storage_full`: bytes of documents currently stored for your client."""
    max_bytes: int | SkipJsonSchema[None] = left_out_when_none()
    """Present on `storage_full`: maximum bytes of documents the server stores for one client."""
    rejections: list[Rejection] | SkipJsonSchema[None] = left_out_when_none()
    """Present on `character_invalid` when osrlib reports rule violations: osrlib `Rejection`
    entries, each with `code` and `params`. Present on `referee_member`: one osrlib `Rejection` for each member the
    command orders whom no player may order, with the member's id in `params.character`. Its `code` is
    `party.control.referee_controls` for a member the referee controls, or `party.control.deserting` for a deserting
    retainer. Present on `party_invalid` when osrlib refuses to start a game with the party: osrlib's reasons, such as
    `session.start.party_invalid`. A `content_invalid` for a game that osrlib refuses to start has them too. Present
    on `hand_off_refused` when osrlib can't transfer the game or its party. Check for
    `session.hand_off.still_playing`, `session.hand_off.reserved_id`, `session.hand_off.key_in_use`,
    `campaign.game.in_campaign`, `campaign.game.earlier_runs`, `campaign.game.inconsistent`,
    `campaign.party.can_carry_on`, `campaign.ruleset.field_fixed`, `session.start.party_fallen`,
    `session.start.setting_invalid` or `session.start.expedition_open`.
    Present on `campaign_refused` when osrlib won't open the run, close it, or
    attach the session to it, such as `campaign.run.open`. For players, the server omits `params.id` from
    `session.hand_off.reserved_id`."""
    campaign_id: str | SkipJsonSchema[None] = left_out_when_none()
    """On `session_in_campaign`, the campaign's id. For `opening_only`, it's a candidate, the newest copy
    with the game's opening `document_id`."""
    relation: SessionRelation | SkipJsonSchema[None] = left_out_when_none()
    """How the session matches `campaign_id` on `session_in_campaign`. A promotion started the campaign
    (`promoted`), the session belongs to its open or ended run (`open_run` or `ended_run`), or only the
    document id matches (`opening_only`)."""
    reason: CampaignConflictReason | SkipJsonSchema[None] = left_out_when_none()
    """Present on `campaign_conflict`: why the server refused the change.

    - `run_open`: The campaign has an open run. Close or abandon the run, then change the ruleset.
    - `run_not_open`: The run in the path isn't the open one. Read `open_run` and `last_run` in the campaign's info.
    - `other_session`: The session you chose doesn't belong to this run. Choose a session with the matching
      campaign id and run number.
    - `state_invalid`: osrlib can't read back the campaign or the session that the request would store, for example
      because the save of the game was edited. Nothing changed. To end the run, restore another save of it and close
      the run with its session, or abandon the run. When the request opens a run, open another adventure.
    - `key_taken`: Another adventure has the key, or the party's history reserves it. Send another key.
    - `adventures_full`: The campaign has 100 adventures, the most that osrlib allows. Start another campaign with the
      party. A referee gets the party's state from the session that closed the last run, and creates the campaign
      with it.
    - `document_full`: With the adventure, the campaign document would be larger than `BXAPI_MAX_BODY_BYTES`. Do as
      for `adventures_full`.
    - `no_map`: The campaign has no map. Create the campaign with a setting to use a placement or this adventure's map.
    - `other_map`: The adventure bundles a map that isn't the campaign's. Send a `placement`, or start a campaign with
      the adventure's map.
    - `already_opened`: The first run fixes the adventure's placement. Add the adventure under
      another key."""
    limit: ReplayLimit | SkipJsonSchema[None] = left_out_when_none()
    """Present on `replay_too_long`: the limit that the save exceeds. `commands` is the number of commands in its log,
    and `work` is `floor(elapsed rounds × (saved party size + 16) / rounds per day)` from the opening."""
    value: int | SkipJsonSchema[None] = left_out_when_none()
    """Present on `replay_too_long`: the save's own number for `limit`, which is more than `maximum`."""
    maximum: int | SkipJsonSchema[None] = left_out_when_none()
    """Present on `replay_too_long`: the most that the server's settings allow for `limit`."""

    @field_validator("detail")
    @classmethod
    def _detail_is_short(cls, detail: str) -> str:
        return shorten(detail, MAX_DETAIL_LENGTH)


class ApiError(Exception):
    """An error the API reports to the caller as a problem document.

    Raise it from an endpoint, or from code an endpoint calls, when the server can't carry out
    the request. The handler that
    [`install_error_handlers`][bxapi.errors.install_error_handlers] registers sends it as a
    [`Problem`][bxapi.errors.Problem].

    Args:
        status: The HTTP status code of the response.
        code: The fixed snake_case name of the error.
        detail: What went wrong, written for a person.
        headers: Extra response headers, like `WWW-Authenticate` on a 401.
        **extras: Extra members of the problem document, like `resource="session"`.

    Examples:
        ```python
        from bxapi.errors import ApiError

        error = ApiError(409, "revision_conflict", "The session has moved on.", revision=12)
        assert error.problem().model_dump()["revision"] == 12
        ```
    """

    def __init__(
        self, status: int, code: str, detail: str, *, headers: dict[str, str] | None = None, **extras: Any
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.headers = headers
        self.extras = extras

    def problem(self) -> Problem:
        """Return the problem document for this error."""
        return Problem(
            title=HTTPStatus(self.status).phrase, status=self.status, detail=self.detail, code=self.code, **self.extras
        )


class PayloadValidationError(ContentValidationError):
    """A document whose payload doesn't fit osrlib's model for it, with each problem pydantic found.

    It's an osrlib `ContentValidationError`, so the handler that
    [`install_error_handlers`][bxapi.errors.install_error_handlers] registers sends it as 422 `content_invalid`.
    The handler adds [`errors`][bxapi.errors.PayloadValidationError.errors] and
    [`error_count`][bxapi.errors.PayloadValidationError.error_count] to the problem document.

    Args:
        detail: Every problem as one message, for the problem document's `detail`.
        entries: pydantic's errors for the payload, as `ValidationError.errors()` lists them. Each is a mapping
            with `type`, `loc`, and `msg`, and optionally `ctx`.

    Attributes:
        errors: The first [`MAX_FIELD_ERRORS`][bxapi.errors.MAX_FIELD_ERRORS] problems. Each `loc` starts at the
            payload, and each `msg` is at most
            [`MAX_CONTENT_MESSAGE_LENGTH`][bxapi.errors.MAX_CONTENT_MESSAGE_LENGTH] characters.
        error_count: How many problems the payload has, which can exceed the number of `errors`.

    Examples:
        ```python
        from bxapi.errors import PayloadValidationError

        entry = {"type": "string_type", "loc": ("town", "name"), "msg": "Input should be a valid string"}
        error = PayloadValidationError("town.name: Input should be a valid string", [entry])
        assert error.errors[0].loc == ["town", "name"]
        assert error.error_count == 1
        ```
    """

    def __init__(self, detail: str, entries: Sequence[Any]) -> None:
        super().__init__(detail)
        self.errors = [
            _field_error(entry, str(entry["msg"]), MAX_CONTENT_MESSAGE_LENGTH) for entry in entries[:MAX_FIELD_ERRORS]
        ]
        self.error_count = len(entries)


def not_found(resource: str, resource_id: str, *, among: str = "") -> ApiError:
    """Build the 404 for an identifier that matches nothing the caller can read.

    Use it for a resource that belongs to another client too, so a caller can't learn that the
    identifier exists.

    Args:
        resource: The kind of resource, like `"session"`.
        resource_id: The identifier the caller sent. The response repeats at most its first 128
            characters.
        among: Where the server looked, when it's narrower than everything of that kind, like
            `"in the session's player view"`. The detail states it after the resource.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `not_found`.

    Examples:
        ```python
        from bxapi.errors import not_found

        error = not_found("spell", "fire_ball", among="in the session's player view")
        assert error.detail == "No spell in the session's player view has the id 'fire_ball'."
        assert error.extras == {"resource": "spell", "id": "fire_ball"}
        ```
    """
    shown = resource_id if len(resource_id) <= _MAX_TEXT_SHOWN else resource_id[:_MAX_TEXT_SHOWN] + "..."
    where = f" {among}" if among else ""
    return ApiError(404, "not_found", f"No {resource}{where} has the id {shown!r}.", resource=resource, id=shown)


def forbidden(code: str, detail: str, **extras: Any) -> ApiError:
    """Build the 403 for a caller whose role doesn't allow the request.

    Args:
        code: The error code, like `"referee_required"`.
        detail: What the caller may not do.
        **extras: Extra members of the problem document.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with status 403.
    """
    return ApiError(403, code, detail, **extras)


def conflict(code: str, detail: str, **extras: Any) -> ApiError:
    """Build the 409 for a request that conflicts with the state of a resource.

    Args:
        code: The error code, like `"revision_conflict"`.
        detail: What the request conflicts with.
        **extras: Extra members of the problem document.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with status 409.
    """
    return ApiError(409, code, detail, **extras)


def hand_off_refused(rejections: Sequence[Rejection], detail: str | None = None) -> ApiError:
    """Build the 409 for a session whose party osrlib can't take out of it, or can't start a campaign with.

    Args:
        rejections: osrlib's reasons. For a player, leave out any param that quotes the adventure.
        detail: What stops the hand-off and what to do about it, or `None` for a sentence that refers to
            `rejections`.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `hand_off_refused`.
    """
    return conflict(
        "hand_off_refused",
        detail or "The party can't leave this session for another game. See `rejections` for osrlib's reasons.",
        rejections=list(rejections),
    )


def session_in_campaign(campaign_id: str, relation: SessionRelation) -> ApiError:
    """Explain why a session can't join or start a campaign.

    Args:
        campaign_id: The client's matching campaign.
        relation: How the session matches it.

    Returns:
        A 409 with the campaign id, relation and next steps.
    """
    export = (
        "Then a referee exports the party with GET /v1/sessions/{session_id}/party-state and sends it to "
        "POST /v1/campaigns. That doesn't work for a party that left on the road or has fallen."
    )
    if relation == "promoted":
        detail = f"You already promoted this session. Go on in the campaign {campaign_id}."
    elif relation == "open_run":
        detail = (
            f"This session belongs to the open run of the campaign {campaign_id}. Another session of the same "
            "run can be further along. End the game, then close the run with the session you want to keep."
        )
    elif relation == "ended_run":
        detail = (
            f"This session's run has ended. Go on in the campaign {campaign_id}. "
            f"To play on with this copy's party instead, end its game. {export}"
        )
    else:
        detail = (
            "The game in this session was opened by a campaign with the same document_id as the campaign "
            f"{campaign_id}. "
            "The server hasn't checked that the game belongs to this copy, so it started no new campaign. "
            "If a campaign with that document_id has an open run, a referee can try to attach the session to it, "
            "and the server then checks the game. To start a new campaign with the party instead, end the game. "
            f"{export} If it left on the road, restore an earlier save and leave in town first."
        )
    return conflict("session_in_campaign", detail, campaign_id=campaign_id, relation=relation)


def campaign_refused(rejections: Sequence[Rejection]) -> ApiError:
    """Build the 409 for a run that osrlib won't open or close, or whose game isn't the session's.

    Args:
        rejections: osrlib's reasons.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `campaign_refused`.
    """
    return conflict(
        "campaign_refused",
        "osrlib won't open the run, close it, or attach the session to it, so nothing changed. See `rejections` for "
        "osrlib's reasons.",
        rejections=list(rejections),
    )


def campaign_conflict(reason: str, detail: str | None = None) -> ApiError:
    """Build the 409 for a change that a campaign's state rules out, when osrlib has no code for the cause.

    Args:
        reason: One of the values of [`CampaignConflictReason`][bxapi.errors.CampaignConflictReason].
        detail: What rules the change out and what to do about it, or `None` for the sentence for `reason`.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `campaign_conflict` and the `reason`.

    Raises:
        KeyError: If `reason` isn't one of those values.

    Examples:
        ```python
        from bxapi.errors import campaign_conflict

        error = campaign_conflict("run_open")
        assert error.extras == {"reason": "run_open"}
        assert error.detail.startswith("The campaign has an open run.")
        ```
    """
    default = _CAMPAIGN_CONFLICTS[reason]
    return conflict("campaign_conflict", detail or default, reason=reason)


def campaign_busy() -> ApiError:
    """Build the 409 for a request that did nothing because another request had the campaign.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `campaign_busy`.
    """
    return conflict(
        "campaign_busy",
        "Another request used or changed the campaign, so this request did nothing. Send it again.",
    )


def campaign_unreadable() -> ApiError:
    """Build the 500 for a stored campaign that osrlib can't load.

    The detail contains nothing from osrlib's message, which can quote the stored state. The caller logs the message
    with the campaign's id.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `campaign_unreadable`.
    """
    return ApiError(500, "campaign_unreadable", "The server can't load this campaign's stored state.")


def replay_unavailable() -> ApiError:
    """Build the 409 for a save that has no record of how its game began.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `replay_unavailable`.
    """
    return conflict(
        "replay_unavailable",
        "This save lacks the opening needed for replay. You can still restore it.",
    )


def replay_too_long(limit: str, value: int, maximum: int) -> ApiError:
    """Build the 409 for a save whose replay would take the server too long.

    Args:
        limit: The limit the save exceeds: one of the values of [`ReplayLimit`][bxapi.errors.ReplayLimit].
        value: The save's own number.
        maximum: The most that the server allows.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `replay_too_long`, and `limit`, `value`, and `maximum`
        as extra members.
    """
    return conflict(
        "replay_too_long",
        f"Replay exceeds the `{limit}` limit ({value} of {maximum}). Try an earlier save.",
        limit=limit,
        value=value,
        maximum=maximum,
    )


def replay_busy(retry_after: int = 1) -> ApiError:
    """Build the 409 for a replay that didn't start because the server is running another one.

    Args:
        retry_after: The seconds to wait before the client sends the request again.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `replay_busy` and a `Retry-After` header.
    """
    return ApiError(
        409,
        "replay_busy",
        "Another replay is running. Wait the number of seconds in Retry-After before you retry.",
        headers={"Retry-After": str(retry_after)},
    )


def invalid(code: str, detail: str, **extras: Any) -> ApiError:
    """Build the 422 for a request that's well formed but that the server can't accept.

    Args:
        code: The error code, like `"character_invalid"`.
        detail: What's wrong with the request.
        **extras: Extra members of the problem document, like a list of rejections.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with status 422.
    """
    return ApiError(422, code, detail, **extras)


def validation_error(entries: Sequence[Any]) -> ApiError:
    """Build the 422 for a request that doesn't match the operation's schema.

    Args:
        entries: pydantic's errors for the request, as `RequestValidationError.errors()` lists
            them. Each is a mapping with `type`, `loc`, and `msg`, and optionally `ctx`.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `validation_error`. Its `errors`
        member lists the first 20 entries, and `error_count` states how many there are.

    Examples:
        ```python
        from bxapi.errors import validation_error

        entry = {"type": "missing", "loc": ("body", "expression"), "msg": "Field required"}
        problem = validation_error([entry]).problem()
        assert problem.errors is not None and problem.errors[0].loc == ["body", "expression"]
        ```
    """
    return ApiError(
        422,
        "validation_error",
        "The request failed validation. See `errors` for each field.",
        errors=[_field_error(entry, _message(entry), _MAX_TEXT_SHOWN) for entry in entries[:MAX_FIELD_ERRORS]],
        error_count=len(entries),
    )


def content_invalid(error: ContentValidationError) -> ApiError:
    """Build the 422 for a document or a value that osrlib refuses.

    Args:
        error: osrlib's error. Its message becomes the problem document's `detail`.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `content_invalid`. For a
        [`PayloadValidationError`][bxapi.errors.PayloadValidationError], its `errors` member lists the first 20
        problems, and `error_count` states how many there are. For osrlib's `StartRefused`, its
        `rejections` member has osrlib's reasons.

    Examples:
        ```python
        from osrlib.errors import ContentValidationError

        from bxapi.errors import PayloadValidationError, content_invalid

        problem = content_invalid(ContentValidationError("2d isn't a dice expression")).problem()
        assert problem.errors is None

        entry = {"type": "string_type", "loc": ("town", "name"), "msg": "Input should be a valid string"}
        refused = PayloadValidationError("town.name: Input should be a valid string", [entry])
        assert content_invalid(refused).problem().error_count == 1
        ```
    """
    return _content_error(error, "content_invalid")


def _content_error(error: ContentValidationError, code: str) -> ApiError:
    if isinstance(error, PayloadValidationError):
        return invalid(code, str(error), errors=error.errors, error_count=error.error_count)
    if isinstance(error, StartRefused):
        return invalid(code, str(error), rejections=list(error.rejections))
    return invalid(code, str(error))


def player_rejections(rejections: Sequence[Rejection]) -> list[Rejection]:
    """Return osrlib's reasons in order without exposing a reserved id from stored content.

    Args:
        rejections: The reasons osrlib gave for refusing a start, hand-off, or run.

    Returns:
        The same reasons with only `params.id` of `session.hand_off.reserved_id` omitted.
        The original reasons stay intact for the referee.
    """
    visible = []
    for rejection in rejections:
        if rejection.code == "session.hand_off.reserved_id":
            params = {key: value for key, value in rejection.params.items() if key != "id"}
            rejection = rejection.model_copy(update={"params": params})
        visible.append(rejection)
    return visible


def stored_content_error(error: ContentValidationError, *, referee: bool, code: str = "content_invalid") -> ApiError:
    """Log up to 100,000 characters of osrlib's message and build a 422 for invalid stored content.

    For longer messages, the log ends with the number of characters omitted.
    Use `error.add_note` to identify the stored resource in the log. The response omits the notes.

    Args:
        error: The failure while reading or checking a stored adventure, map, or campaign.
        referee: Whether the caller may see the message, field errors, and all rejection parameters.
        code: The problem code, such as `party_invalid` for a party osrlib refuses.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError]. Players get a fixed message and any reasons
        from [`player_rejections`][bxapi.errors.player_rejections].
    """
    # The adventure parser chains its shortened detail to the original validation failure.
    cause = error.__cause__
    original = cause if isinstance(error, PayloadValidationError) or isinstance(cause, ContentValidationError) else None
    context = ", ".join((code, *getattr(error, "__notes__", ())))
    message = str(original or error)
    omitted = len(message) - _MAX_LOGGED_CONTENT_CHARS
    if omitted > 0:
        message = f"{message[:_MAX_LOGGED_CONTENT_CHARS]}... [characters omitted: {omitted}]"
    _log.warning("osrlib refused stored content (%s): %s", context, message)
    if referee:
        return _content_error(error, code)
    detail = "The server can't use the stored content. Ask the referee to check it."
    if isinstance(error, StartRefused):
        return invalid(code, detail, rejections=player_rejections(error.rejections))
    return invalid(code, detail)


def internal_error() -> ApiError:
    """Build the 500 for an exception the server doesn't expect.

    The detail says nothing about the cause, because an exception's message can contain anything.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `internal_error`.
    """
    return ApiError(500, "internal_error", "The server failed to handle the request.")


def database_busy() -> ApiError:
    """Build the 503 for a request that waited too long for the database's write lock.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `database_busy` and the header
        `Retry-After: 1`.
    """
    return ApiError(
        503,
        "database_busy",
        "Another process is writing to the database. Send the request again.",
        headers={"Retry-After": "1"},
    )


def storage_full(used_bytes: int, max_bytes: int) -> ApiError:
    """Build the 507 for a request that would store more for a client that has reached its limit.

    Args:
        used_bytes: The bytes of documents the server stores for the client.
        max_bytes: The most bytes the server stores for one client.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `storage_full`, and `used_bytes` and
        `max_bytes` as extra members.
    """
    return ApiError(
        507,
        "storage_full",
        f"The server stores {used_bytes} bytes for your client, and the limit is {max_bytes}. The request stored "
        "nothing. Delete sessions, saves, adventures, characters, campaigns, or settings you no longer need, and send "
        "the request again.",
        used_bytes=used_bytes,
        max_bytes=max_bytes,
    )


def content_too_large(max_bytes: int, *, for_document: bool = True) -> ApiError:
    """Build the 413 for a request body over a size limit.

    Args:
        max_bytes: The largest body the server accepts for the request, in bytes.
        for_document: Whether `max_bytes` is the document limit for this request and role.
            `False` when it's the smaller limit of an operation that takes no
            document, [`SMALL_BODY_BYTES`][bxapi.json_body.SMALL_BODY_BYTES].

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `content_too_large`.
    """
    scope = "" if for_document else " for an operation that takes no document"
    return ApiError(
        413, "content_too_large", f"The request body is larger than the {max_bytes} bytes this server accepts{scope}."
    )


def request_timeout(timeout_seconds: float) -> ApiError:
    """Build the 408 for a request body that didn't arrive in time.

    Args:
        timeout_seconds: The most time the server waits for a body, in seconds.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `request_timeout`.
    """
    return ApiError(
        408,
        "request_timeout",
        f"The request body didn't arrive within the {timeout_seconds:g} seconds this server waits.",
    )


def unsupported_media_type() -> ApiError:
    """Build the 415 for a request body that the request doesn't declare as JSON.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `unsupported_media_type`.
    """
    return ApiError(
        415,
        "unsupported_media_type",
        "The request has a body, and its Content-Type header doesn't say that the body is JSON. Send the body as "
        "JSON with the header Content-Type: application/json.",
    )


def problem_response(
    problem: Problem, headers: dict[str, str] | None = None, *, request_id: str | None = None
) -> JSONResponse:
    """Return the HTTP response for a problem document.

    Args:
        problem: The problem to send.
        headers: Extra response headers.
        request_id: The request's id, from [`request_id_of`][bxapi.request_ids.request_id_of].
            The response has it as the problem's `request_id` and in the `X-Request-Id` header.

    Returns:
        A response with the problem's status and the `application/problem+json` media type.
    """
    if request_id is not None:
        problem = problem.model_copy(update={"request_id": request_id})
        headers = {**(headers or {}), REQUEST_ID_HEADER: request_id}
    return JSONResponse(
        status_code=problem.status,
        content=problem.model_dump(mode="json"),
        media_type=PROBLEM_MEDIA_TYPE,
        headers=headers,
    )


def problem_responses(errors: Mapping[int, Sequence[str]]) -> dict[int | str, dict[str, Any]]:
    """Return the `responses` argument that documents an endpoint's error statuses in OpenAPI.

    Pass the result to a route decorator. For each status, list one entry for each error code the
    endpoint returns with that status. Start the entry with the code, then say what causes it and
    what the caller does about it. Every route under `/v1` can also return 401, 500, and 503, and
    most can return 422, which [`create_app`][bxapi.app.create_app] documents once for all of them.
    A route that lists
    422 or 500 replaces that shared entry, so it starts its list with
    [`VALIDATION_ERROR`][bxapi.errors.VALIDATION_ERROR] or
    [`INTERNAL_ERROR`][bxapi.errors.INTERNAL_ERROR]. `create_app` changes the media type of each of
    these responses to `application/problem+json` when it builds the OpenAPI document.

    Args:
        errors: A mapping from each error status to its entries, each a line of Markdown.

    Returns:
        A mapping from each status to its OpenAPI response, with the entries as a Markdown list.

    Examples:
        ```python
        from bxapi.errors import problem_responses

        responses = problem_responses({404: ["`not_found`: No session has that id."]})
        assert responses[404]["description"] == "- `not_found`: No session has that id."
        ```
    """
    return {
        status: {"description": "\n".join(f"- {entry}" for entry in entries), "model": Problem}
        for status, entries in errors.items()
    }


def _quoted(name: str) -> str:
    # Pydantic puts quotes around a discriminator's name in `ctx` but not around the tag.
    return "'" + name.strip("'") + "'"


def _message(entry: Any) -> str:
    # Pydantic's message for an unknown tag lists every valid tag, and the response would cut it off at
    # _MAX_TEXT_SHOWN characters in the middle of the list.
    context = entry.get("ctx") or {}
    match entry["type"]:
        case "union_tag_invalid" if "tag" in context and "discriminator" in context:
            tag = shorten(str(context["tag"]), _MAX_TAG_SHOWN)
            return f"'{tag}' isn't a value that {_quoted(str(context['discriminator']))} accepts."
        case "union_tag_not_found" if "discriminator" in context:
            return f"The body needs {_quoted(str(context['discriminator']))}."
        case _:
            return str(entry["msg"])


def _location(entry: Any) -> list[str | int]:
    return [part if isinstance(part, int) else shorten(str(part), _MAX_TEXT_SHOWN) for part in entry["loc"]]


def _field_error(entry: Any, message: str, limit: int) -> FieldError:
    # Pydantic's own `ctx` can hold an exception or part of the request, so only osrlib's dice numbers are sent.
    kind = str(entry["type"])
    ctx = DiceRange.model_validate(entry["ctx"]) if kind == "dice_out_of_range" else None
    return FieldError(loc=_location(entry), msg=shorten(message, limit), type=kind, ctx=ctx)


def _is_busy(error: BaseException) -> bool:
    # The extended result codes, like SQLITE_BUSY_SNAPSHOT, have the primary code in the low byte.
    # An OperationalError that Python code raises, rather than SQLite, has no code.
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(error, sqlite3.OperationalError) and code is not None and code & 0xFF in _BUSY_CODES


def is_reported_error(error: BaseException) -> bool:
    """Return whether the server reports an exception as a problem other than 500 `internal_error`.

    The server raises each of these exceptions on purpose, before the request changes anything or
    in place of the change: an [`ApiError`][bxapi.errors.ApiError], a request that fails
    validation, an osrlib content or version error, a busy database, a client at its storage
    limit, and Starlette's `HTTPException`. Any other exception is a bug, and the request may have changed something
    before it.

    Args:
        error: The exception an endpoint raised.

    Returns:
        `True` if one of the handlers that
        [`install_error_handlers`][bxapi.errors.install_error_handlers] registers turns the
        exception into a problem document with a code other than `internal_error`.

    Examples:
        ```python
        from bxapi.errors import is_reported_error, not_found

        assert is_reported_error(not_found("session", "ses_x"))
        assert not is_reported_error(KeyError("name"))
        ```
    """
    reported = (
        ApiError,
        RequestValidationError,
        ContentValidationError,
        SaveVersionError,
        ReplayVersionError,
        StarletteHTTPException,
        StorageFull,
    )
    return isinstance(error, reported) or _is_busy(error)


def install_error_handlers(app: FastAPI) -> None:
    """Register the handlers that turn exceptions into problem documents.

    [`create_app`][bxapi.app.create_app] calls it once. The handlers cover:

    - [`ApiError`][bxapi.errors.ApiError], sent as raised.
    - A request FastAPI can't validate, sent as 422 `validation_error`. `errors` lists the
      first 20 of pydantic's errors, without the values the caller sent, and `error_count`
      states how many there are. For a `command_type` that's missing or unknown, the `msg` is a
      short sentence instead of pydantic's message, which lists every valid value.
    - osrlib's `ContentValidationError`, sent as 422 `content_invalid`. A
      [`PayloadValidationError`][bxapi.errors.PayloadValidationError] adds `errors` and `error_count`.
    - osrlib's `SaveVersionError` and `ReplayVersionError`, sent as 409
      `version_unsupported`.
    - [`StorageFull`][bxapi.db.StorageFull], raised when a client has reached the limit on its
      stored bytes, sent as 507 `storage_full`.
    - SQLite's busy and locked errors, raised when a statement waits
      [`BUSY_TIMEOUT_SECONDS`][bxapi.db.BUSY_TIMEOUT_SECONDS] for the database's write lock
      while other processes write, sent as 503 `database_busy` with the header `Retry-After: 1`.
    - Starlette's `HTTPException`, like the 404 for a path with no route.
    - Any other exception, logged with its traceback and sent as 500 `internal_error` with no
      detail about the cause.

    Every `detail` is at most [`MAX_DETAIL_LENGTH`][bxapi.errors.MAX_DETAIL_LENGTH] characters,
    because an osrlib message can repeat a large part of the document the caller sent. Every
    response has the request's id, as the problem's `request_id` and in the `X-Request-Id` header.

    Args:
        app: The application to register the handlers on.
    """

    def respond(request: Request, error: ApiError) -> JSONResponse:
        return problem_response(error.problem(), error.headers, request_id=request_id_of(request.scope))

    @app.exception_handler(ApiError)
    def _api_error(request: Request, error: ApiError) -> JSONResponse:
        return respond(request, error)

    @app.exception_handler(RequestValidationError)
    def _request_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
        return respond(request, validation_error(error.errors()))

    @app.exception_handler(ContentValidationError)
    def _content_validation_error(request: Request, error: ContentValidationError) -> JSONResponse:
        return respond(request, content_invalid(error))

    @app.exception_handler(SaveVersionError)
    @app.exception_handler(ReplayVersionError)
    def _version_error(request: Request, error: Exception) -> JSONResponse:
        return respond(request, ApiError(409, "version_unsupported", str(error)))

    @app.exception_handler(StorageFull)
    def _storage_full(request: Request, error: StorageFull) -> JSONResponse:
        return respond(request, storage_full(error.used_bytes, error.max_bytes))

    @app.exception_handler(sqlite3.OperationalError)
    def _database_error(request: Request, error: sqlite3.OperationalError) -> JSONResponse:
        if not _is_busy(error):
            raise error
        return respond(request, database_busy())

    @app.exception_handler(StarletteHTTPException)
    def _http_exception(request: Request, error: StarletteHTTPException) -> JSONResponse:
        phrase = HTTPStatus(error.status_code).phrase
        code = phrase.lower().replace(" ", "_").replace("-", "_")
        detail = error.detail if isinstance(error.detail, str) else phrase
        headers = dict(error.headers) if error.headers else None
        return respond(request, ApiError(error.status_code, code, detail, headers=headers))

    @app.exception_handler(Exception)
    def _unexpected(request: Request, error: Exception) -> JSONResponse:
        request_id = request_id_of(request.scope)
        _log.exception(
            "unhandled error on %s %s, request %s", request.method, request.url.path, request_id, exc_info=error
        )
        response = respond(request, internal_error())
        # Starlette sends this response from outside every middleware, so SecurityHeadersMiddleware can't add its
        # headers and HeadMiddleware can't drop the body.
        response.headers.update(API_HEADERS)
        if request.method == "HEAD":
            response.body = b""
        return response
