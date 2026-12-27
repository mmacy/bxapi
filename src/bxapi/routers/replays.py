"""Replaying saved games, to check that a save's command log still leads to its state."""

import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from osrlib.crawl.views import RefereeView, build_referee_view
from osrlib.versioning import engine_version
from pydantic.json_schema import SkipJsonSchema

from bxapi.auth import RefereePrincipal
from bxapi.db import Database
from bxapi.errors import INTERNAL_ERROR, ApiError, not_found, problem_responses, validation_error
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import MAX_JSON_DEPTH, SMALL_BODY_BYTES
from bxapi.licensing import LINKS_LICENSE
from bxapi.models import ApiModel, left_out_when_none
from bxapi.replay import ReplayOutcome, replay_stored_save
from bxapi.routers.saves import SaveId
from bxapi.settings import Settings

__all__ = ["ReplayResult", "router"]

router = APIRouter(prefix="/saves", tags=["saves"], route_class=IdempotentRoute)

_IncludeQuery = Annotated[
    Literal["view"] | None,
    Query(
        description="Pass `view` to include the replayed game's `RefereeView` in the response's `view` field. Omit to "
        "leave `view` out of the response."
    ),
]


async def _refuse_body(request: Request) -> None:
    """Refuse a request that has a body, with the errors that a body gets on an operation that takes one.

    FastAPI never reads the body of a route that declares none, so without this check the server would ignore it.
    `require_json_body` runs first, and answers a body that's too large or isn't declared as JSON.
    """
    if not await request.body():
        return
    try:
        await request.json()
    except json.JSONDecodeError as error:
        raise validation_error(
            [{"type": "json_invalid", "loc": ("body", error.pos), "msg": "JSON decode error"}]
        ) from error
    except (ValueError, RecursionError) as error:
        raise ApiError(400, "bad_request", "There was an error parsing the body") from error
    refused = validation_error([{"type": "extra_forbidden", "loc": ("body",), "msg": "The operation takes no body."}])
    raise ApiError(
        refused.status, refused.code, "The operation takes no body. Send the request without one.", **refused.extras
    )


class ReplayResult(ApiModel):
    """What the server found when it ran a save's command log again, from `POST /v1/saves/{save_id}/replay`."""

    outcome: ReplayOutcome
    """How the replay ended:

    - `matches`: osrlib ran every command and reached the saved state.
    - `differs`: osrlib ran every command and reached another state. `differences` lists where.
    - `stopped`: osrlib couldn't start from the save's opening, or refused one of the commands. `detail` says why.

    A game that a newer osrlib replays can differ or stop because the rules code changed. With `engine_version` equal to
    `recorded_engine_version`, look for a save document that something other than play changed."""
    commands: int
    """Number of commands in the save's log. A session logs each accepted command, and each command that the
    adventure's triggers and quests issued."""
    recorded_engine_version: str
    """osrlib version that started the game, from the save's opening. The `engine_version` of the save document can be
    newer, because an import writes the document again."""
    engine_version: str
    """osrlib version that replayed the game, the same as `engine_version` in `GET /v1/meta`."""
    differences: list[str]
    """Paths of the first 100 values that differ between the save document's `payload` and the replayed game, such as
    `party_state.clock.rounds` or `party_state.party.members.0.current_hp`. Periods join the keys, and a list item's
    key is its index from 0. When two lists have different lengths, the path is the list's. Empty unless `outcome` is
    `differs`.

    The server never lists `adventure_state.listener_state`, which a replay doesn't update, or `run.event_log`, which
    `events_match` reports on. A path can contain an ID that the adventure's author wrote."""
    events_match: bool | None
    """Whether the replay emitted exactly the events in the save's log. `null` when the save has no events or
    `outcome` is `stopped`. The value doesn't affect `outcome`: a save that something other than bxapi wrote can have
    part of its event log, or a log with events that its own code added."""
    detail: str | None
    """Reason the replay stopped, for a person to read, at most 1,000 characters. When osrlib refuses a command, it
    states the `command_type` and the codes of the rejections. `null` unless `outcome` is `stopped`."""
    view: RefereeView | SkipJsonSchema[None] = left_out_when_none()
    """osrlib's `RefereeView` of the replayed game after its last command, in the form that
    `GET /v1/sessions/{session_id}/referee-view` returns. A replay runs no listeners, the code that acts on an
    adventure's triggers and quests, so `listener_state` is the one from the save's opening: empty for a new game, and
    what the last visit left for a return to an adventure. Included only when the request passes `include=view` and
    `outcome` isn't `stopped`."""


@router.post(
    "/{save_id}/replay",
    dependencies=[LINKS_LICENSE, Depends(_refuse_body)],
    summary="Replay a save",
    response_description="How the replay ended, and where its result differs from the save.",
    responses=problem_responses(
        {
            400: [
                "`bad_request`: The request has a body that the server can't decode as text, or one with a value it "
                "refuses, such as `NaN` or arrays and objects nested more than "
                f"{MAX_JSON_DEPTH} levels deep. Send the request without a body."
            ],
            403: [
                "`referee_required`: Only a referee may replay a save, because the result shows hidden state. Send an "
                "API key with the `referee` role."
            ],
            404: ["`not_found`: Your client has no save with this id. `GET /v1/saves` lists your saves."],
            408: [
                "`request_timeout`: The request has a body that didn't arrive within `BXAPI_BODY_TIMEOUT_SECONDS` (30 "
                "seconds by default). Send the request without a body."
            ],
            409: [
                "`replay_unavailable`: The game began before osrlib 3, so its save doesn't record the state the game "
                "started from. No server can replay it. `POST /v1/saves/{save_id}/restore` still works.",
                "`replay_too_long`: The save's log is over one of the server's limits. `limit` is `commands` or "
                "`work`, `value` is the log's, and `maximum` is the server's. Replay an earlier save of the "
                "game, or ask the server's operator to raise `BXAPI_MAX_REPLAY_COMMANDS` or `BXAPI_MAX_REPLAY_WORK`.",
                "`replay_busy`: The server is replaying another save. Wait the seconds in the `Retry-After` header "
                "and retry.",
            ],
            413: [
                f"`content_too_large`: The request has a body of more than {SMALL_BODY_BYTES:,} bytes, or more than "
                "`BXAPI_MAX_BODY_BYTES` when set lower. Send the request without a body."
            ],
            415: [
                "`unsupported_media_type`: The request has a body without a JSON `Content-Type` header. Send the "
                "request without a body."
            ],
            422: [
                "`validation_error`: `include` has a value other than `view`, or the request has a body. `errors` "
                "lists the problems, and `loc` starts with `query` or `body`. Fix the request before you send it again."
            ],
            500: [
                INTERNAL_ERROR,
                "`session_unreadable`: The server's osrlib can't load the save's stored document or refuses its "
                "embedded adventure. Report `save_id` and `request_id` to the server's operator.",
            ],
        }
    ),
)
def replay_save(
    request: Request, principal: RefereePrincipal, save_id: SaveId, include: _IncludeQuery = None
) -> ReplayResult:
    """Requires a `referee` API key. Run a save's command log again from the start of its game and compare the results.

    Use a replay to check that a save is what its commands lead to, to find out whether a newer osrlib plays a game
    differently, or to reproduce a bug. To continue a game, call `POST /v1/saves/{save_id}/restore` instead. To replay a
    session that's still running, first call `POST /v1/sessions/{session_id}/saves`, and pass the new save's `id` here.
    The operation takes no body, and the server refuses a request that has one.

    osrlib starts from the save's *opening*, the state, seed, and ruleset from before the first command, and runs every
    command in the log. The server then compares the replayed game with the save. All three values of `outcome` are 200
    responses, because a log that no longer runs is an answer too.

    A replay changes nothing. The save and the session it was made from stay as they are, and the server stores nothing
    unless you pass `Idempotency-Key`.

    A replay takes about as long as the game's commands took to run: usually up to several seconds, and longer for
    battles between dozens of combatants. Two server settings limit it. `BXAPI_MAX_REPLAY_COMMANDS` (2,000 by default)
    limits the commands in the log. `BXAPI_MAX_REPLAY_WORK` (50,000 by default) limits the work of the time that passes
    in the game: the days since the opening, times the number of party members plus 16, which allows 2,500 days for a
    party of 4. A save over either limit gets 409 `replay_too_long`. Each server process replays one save at a time and
    never queues a second one: it answers 409 `replay_busy` at once, and you send the request again later.
    """
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    document = db.get_save_document(principal.client, save_id)
    if document is None:
        raise not_found("save", save_id)
    replay = replay_stored_save(
        save_id, document, max_commands=settings.max_replay_commands, max_work=settings.max_replay_work
    )
    view = build_referee_view(replay.game) if include == "view" and replay.game is not None else None
    return ReplayResult(
        outcome=replay.outcome,
        commands=replay.commands,
        recorded_engine_version=replay.recorded_engine_version,
        engine_version=engine_version(),
        differences=list(replay.differences),
        events_match=replay.events_match,
        detail=replay.detail,
        view=view,
    )
