"""The runs of a campaign: opening, closing, and abandoning one, and linking a session to one.

A *run* is one game of one of a campaign's adventures, played as an ordinary session. The
[`CampaignManager`][bxapi.campaign_manager.CampaignManager] at `app.state.campaigns` makes each change. The endpoints
here check the caller's role, call the manager, and describe the result.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request
from pydantic import Field

from bxapi.auth import CurrentPrincipal, RefereePrincipal
from bxapi.campaign_manager import CampaignManager
from bxapi.campaign_models import (
    CAMPAIGN_BUSY,
    CAMPAIGN_NOT_FOUND,
    CAMPAIGN_UNREADABLE,
    AdventureKey,
    CampaignId,
    CampaignInfo,
)
from bxapi.errors import INTERNAL_ERROR, VALIDATION_ERROR, problem_responses
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import MAX_JSON_DEPTH, SMALL_BODY_BYTES, refuse_body
from bxapi.models import ApiModel, NameText, RequestModel
from bxapi.routers.sessions import NAME_MAX_LENGTH, SessionInfo, session_info
from bxapi.seeds import Seed, referee_seed

__all__ = ["AttachSessionRequest", "CloseRunRequest", "OpenRunRequest", "OpenedRun", "router"]

router = APIRouter(prefix="/campaigns", tags=["campaigns"], route_class=IdempotentRoute)

RunNumber = Annotated[
    int,
    Path(
        ge=1,
        description="Number of the run in the campaign, starting at 1, from `run` in the response of "
        "`POST /v1/campaigns/{campaign_id}/runs` or from `open_run.number` in `GET /v1/campaigns/{campaign_id}`.",
    ),
]

_SESSION_ID_MAX_LENGTH = 128

_NOT_FOUND = (
    "`not_found`: Your client has no campaign or no session with the id in the request. `resource` is `campaign` or "
    "`session`, and `id` identifies the missing one. Check `GET /v1/campaigns` and `GET /v1/sessions`."
)
_SESSION_BUSY = (
    "`session_busy`: The request waited more than 5 seconds for another request running on the session, or another "
    "server process changed the session first. The request had no effect, and `revision` reports the session's current "
    "revision. Send it again."
)
_SESSION_UNREADABLE = (
    "`session_unreadable`: The server's osrlib can't load the session's stored state or refuses its embedded "
    "adventure. Report the session's id and `request_id` to the server's operator."
)


# Models


class OpenRunRequest(RequestModel):
    """The adventure to play next, for `POST /v1/campaigns/{campaign_id}/runs`."""

    key: AdventureKey
    """Key of the adventure in the campaign, from `GET /v1/campaigns/{campaign_id}/adventures`: 1 to 40 lowercase
    letters, digits, hyphens, or underscores, starting with a letter or a digit. It isn't the `adv_` id of a stored
    adventure."""
    name: NameText | None = Field(default=None, min_length=1, max_length=NAME_MAX_LENGTH)
    """Optional display name for the run's session, 1 to 200 characters without control characters. Defaults to the
    adventure's name when omitted or `null`."""
    seed: Annotated[Seed, Field(strict=True)] | None = None
    """Referee only. Master random seed (0 to 2^53 - 1) for every roll in the run. Omit to let the server draw a random
    seed. Never returned outside a referee save document."""
    expected_revision: Annotated[int, Field(strict=True, ge=0)] | None = None
    """Campaign `revision` that you last read. If another request has changed the campaign since, the server opens
    nothing and returns 409 `revision_conflict`. Omit to open the run at any revision."""


class OpenedRun(ApiModel):
    """A run that the server opened, with the session to play it in."""

    run: int
    """Number of the run in the campaign, starting at 1. Pass it as `run` in the paths that close and abandon the run,
    and as `campaign_run` to `GET /v1/sessions` and `GET /v1/saves`."""
    session: SessionInfo
    """The new session, at revision 0. Send commands to its `id`. `mode` is `returning` when the adventure has a
    closed run, wherever the party is. Otherwise it's `traveling` when the party is on the road on the campaign's map,
    and `town` when it isn't. An abandoned run doesn't count as closed, and it doesn't undo an earlier closed one."""
    campaign: CampaignInfo
    """The campaign with the run open. Until the run closes, the campaign still has the party as it was before the
    run."""


class CloseRunRequest(RequestModel):
    """The session that played the run, for `POST /v1/campaigns/{campaign_id}/runs/{run}/close`."""

    session_id: str = Field(min_length=1, max_length=_SESSION_ID_MAX_LENGTH)
    """`id` of a session that belongs to the run and has ended. The campaign takes the party from this session. Its
    `campaign` has this campaign's `id` and this `run`: the session that opened the run, one restored from a save of the
    run, or one that a referee attached."""


class AttachSessionRequest(RequestModel):
    """The session to link, for `PUT /v1/campaigns/{campaign_id}/runs/{run}/session`."""

    session_id: str = Field(min_length=1, max_length=_SESSION_ID_MAX_LENGTH)
    """`id` of a session restored from an imported save of the run, from `POST /v1/saves/{save_id}/restore`. The game
    can still be in play."""


def _campaigns(request: Request) -> CampaignManager:
    return request.app.state.campaigns


# Endpoints


@router.post(
    "/{campaign_id}/runs",
    status_code=201,
    summary="Open a run",
    response_description="The run's number, its new session at revision 0, and the campaign with the run open.",
    responses=problem_responses(
        {
            403: ["`referee_required`: A player sent `seed`. Omit it, or call with a `referee` key."],
            404: [
                "`not_found`: Your client has no campaign with this id, or the campaign has no adventure with this "
                "`key` that you may open. `resource` is `campaign` or `adventure`. A player gets the same answer for "
                "an unknown key and for an adventure that a referee hasn't published. Check `GET /v1/campaigns` and "
                "`GET /v1/campaigns/{campaign_id}/adventures`."
            ],
            409: [
                "`campaign_refused`: osrlib won't open the run, and nothing changed. `rejections` has its reasons:\n"
                "  - `campaign.run.open`: The run numbered `params.run` is open. Play it to its end and close it, or "
                "abandon it.\n"
                "  - `campaign.over`: The party fell and nobody could go on. Start another campaign.\n"
                "  - `campaign.adventure.unplaced`: The adventure has no place on the campaign's map. A referee sends "
                "one with `PATCH /v1/campaigns/{campaign_id}/adventures/{key}`.\n"
                "  - `campaign.run.limit`: The campaign has had `params.limit` runs, the most that osrlib allows. "
                "Start another campaign.\n"
                "  - A code that starts with `session.start.`: osrlib can't start a game of this adventure with the "
                "campaign's party. Open another adventure.",
                "`campaign_conflict`: `reason` is `state_invalid`. osrlib can't read back the campaign or the session "
                "that the open would store, so the server stored nothing. Open another adventure, and report the "
                "campaign's id and `request_id` to the server's operator.",
                "`revision_conflict`: `expected_revision` doesn't match the campaign's `revision`, which the response "
                "reports in `revision`. Nothing changed. Read `GET /v1/campaigns/{campaign_id}`, and decide whether to "
                "open the run.",
                CAMPAIGN_BUSY,
            ],
            500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE],
        }
    ),
)
def open_campaign_run(
    request: Request, principal: CurrentPrincipal, campaign_id: CampaignId, body: OpenRunRequest
) -> OpenedRun:
    """Start a game of one of the campaign's adventures with the campaign's party, and return its new session.

    A *run* is one game of one adventure, played as an ordinary session. Take `key` from
    `GET /v1/campaigns/{campaign_id}/adventures`. Then play with `session.id` in
    `POST /v1/sessions/{session_id}/commands` and `GET /v1/sessions/{session_id}/view`. When the game has ended, bring
    the party back with `POST /v1/campaigns/{campaign_id}/runs/{run}/close`.

    A player can open an adventure that a referee published, or one that was opened before. A referee can open any
    adventure of the campaign, and can choose `seed`. A campaign has at most one open run, and a campaign that's over
    opens no more.

    Where the run starts depends on the campaign:

    - **A first visit without a map** starts in the adventure's town, in `town` mode.
    - **A first visit on the campaign's map** starts where the party stopped. A party that left the last adventure on
      the road starts in `traveling` mode on the same hex. The campaign's first run starts in the adventure's home town.
    - **A return to an adventure** that has a closed run starts in `returning` mode, with the adventure as the party
      left it. Send `resume_adventure` first, because the session refuses every other command in that mode. Then read
      `mode` in the outcome. It's usually `town` or `traveling`, and it can be `victory`, because the time away can
      complete a quest. In that case the game has ended, and you can close the run.

    An adventure whose earlier runs were all abandoned counts as a first visit.

    `open_run.session_id` in the campaign is the session that this operation starts, and it stays that session for as
    long as the run is open. To find every session or save of the run, such as a session that you restored from a save,
    pass `campaign_id` and `campaign_run` to `GET /v1/sessions` or `GET /v1/saves`.

    The server stores the session and the campaign together, or neither, and counts both toward your storage limit. The
    check includes the new session's document, so you can get 507 `storage_full` while `storage.used_bytes` in
    `GET /v1/meta` is still below `storage.max_bytes`. If you lose the response, read `open_run` in
    `GET /v1/campaigns/{campaign_id}`, or send the request again with the same `Idempotency-Key`. The server forgets the
    key of a refused open, so after you fix the cause, you can send the same request with the same key.
    """
    opened = _campaigns(request).open_run(
        principal,
        campaign_id,
        key=body.key,
        name=body.name,
        seed=referee_seed(body.seed, principal),
        expected_revision=body.expected_revision,
    )
    return OpenedRun(run=opened.run, session=session_info(opened.session), campaign=opened.campaign)


@router.post(
    "/{campaign_id}/runs/{run}/close",
    summary="Close a run",
    response_description="The campaign with the party that came back, and no open run. When you repeat a close without "
    "an `Idempotency-Key`, the campaign as it is now.",
    responses=problem_responses(
        {
            404: [_NOT_FOUND],
            409: [
                "`campaign_refused`: osrlib won't take the party back from this game, and the run is still open. "
                "`rejections` has its reasons:\n"
                "  - `session.hand_off.still_playing`: The game hasn't ended. `params.mode` is its mode. Finish it, or "
                "send `leave_adventure` in town or on the road. In `returning` mode, send `resume_adventure` first.\n"
                "  - `campaign.party.can_carry_on`: The party fell, and `params.characters` lists who can go on. Send "
                "`carry_on` to the session with one or more of those ids, and then close the run again. On a map, "
                "there's one rejection for each town, with the town in `params.town`.\n"
                "  - `campaign.run.mismatch`: The game isn't the one that the run opened, for example because its save "
                "was edited. Restore another save of the run and close with its session, or abandon the run.\n"
                "  - `session.hand_off.reserved_id`: The game has an id of the form `@<key>/<id>`, so osrlib can't "
                "take its party back. Abandon the run.",
                "`campaign_conflict`: The run and the session don't allow the close, and nothing changed. `reason` is "
                "one of these:\n"
                "  - `run_not_open` means that `run` isn't the campaign's open run. Read `open_run` and `last_run` in "
                "`GET /v1/campaigns/{campaign_id}`.\n"
                "  - `other_session` means that the session doesn't belong to this run. Name a session whose "
                "`campaign` has this campaign's `id` and this `run`.\n"
                "  - `state_invalid` means that osrlib can't read back the campaign that the close would store, for "
                "example because the game's save was edited. Restore another save of the run and close with its "
                "session, or abandon the run.",
                CAMPAIGN_BUSY,
                _SESSION_BUSY,
            ],
            500: [INTERNAL_ERROR, _SESSION_UNREADABLE, CAMPAIGN_UNREADABLE],
        }
    ),
)
def close_campaign_run(
    request: Request, principal: CurrentPrincipal, campaign_id: CampaignId, run: RunNumber, body: CloseRunRequest
) -> CampaignInfo:
    """End a run with the session that played it, and take the party back into the campaign with what it has now.

    First end the game in the session: win the adventure, or send `leave_adventure` in town, or on the road on a map.
    `ended` in `GET /v1/sessions/{session_id}` is then `true`. After the close, `last_run.outcome` is `won`, `left`, or
    `fallen`. Read the party in `GET /v1/campaigns/{campaign_id}/view`, and open the next run with
    `POST /v1/campaigns/{campaign_id}/runs`. The session stays, and you can delete it without changing the campaign.

    **When the party has fallen:** If characters wait in a town and can go on, the close gets 409 `campaign_refused`
    with `campaign.party.can_carry_on`, one rejection for each town on a map. Send
    `{"command_type": "carry_on", "character_ids": [...]}` to `POST /v1/sessions/{session_id}/commands` with ids from
    one rejection, and close the run again. The campaign goes on with those characters. If nobody can go on, the close
    succeeds at once and `over` in the campaign is `true`.

    **When the run has several sessions:** Any session of the run can close it: the one that opened it, one that you
    restored from a save of the run, or one that a referee attached. The first one to close the run wins, and
    `last_run.session_id` reports it. Another session of the run then gets `run_not_open`. To find a run's sessions and
    saves, pass `campaign_id` and `campaign_run` to `GET /v1/sessions` and `GET /v1/saves`. If the session is gone,
    restore a save of the run and close with the new session. If you have no save, abandon the run.

    **When the run came from another server:** An imported save has no link to the run, so `GET /v1/saves` with
    `campaign_id` and `campaign_run` doesn't list it, and a session restored from it can't close the run until a referee
    links it with `PUT /v1/campaigns/{campaign_id}/runs/{run}/session`. If `open_run.session_id` is `null`, look for an
    imported save in `GET /v1/saves` without those filters before you give the run up. To avoid the search, make a save
    of the attached session. That save has the link, and so does a session restored from it.

    **Repeating a close is safe.** If the session in the request already closed this run, the server changes nothing
    and returns 200, even if you've deleted the session or opened another run since. After a lost response, send the
    request again without an `Idempotency-Key` to get the campaign as it is now. With the key of the first request, you
    get the first response again, which doesn't show a run that you opened since.

    **At the storage limit,** a close still works, and never gets 507 `storage_full` when you send it without an
    `Idempotency-Key`. With a key that the server hasn't seen, it gets 507 before it runs, because the server would have
    to store the response.
    """
    return _campaigns(request).close_run(principal, campaign_id, run, session_id=body.session_id)


@router.post(
    "/{campaign_id}/runs/{run}/abandon",
    dependencies=[Depends(refuse_body)],
    summary="Abandon a run",
    response_description="The campaign with the party as it was before the run, and no open run. When you repeat an "
    "abandon without an `Idempotency-Key`, the campaign as it is now.",
    responses=problem_responses(
        {
            400: [
                "`bad_request`: The request has a body that the server can't decode as text, or one with a value it "
                "refuses, such as `NaN` or arrays and objects nested more than "
                f"{MAX_JSON_DEPTH} levels deep. Send the request without a body."
            ],
            404: [CAMPAIGN_NOT_FOUND],
            408: [
                "`request_timeout`: The request has a body that didn't arrive within `BXAPI_BODY_TIMEOUT_SECONDS` (30 "
                "seconds by default). Send the request without a body."
            ],
            409: [
                "`campaign_conflict`: `reason` is `run_not_open`, because `run` was closed or never opened. Nothing "
                "changed, and a later run that's open now stays open. Read `open_run` and `last_run` in "
                "`GET /v1/campaigns/{campaign_id}`.",
                CAMPAIGN_BUSY,
            ],
            413: [
                f"`content_too_large`: The request has a body of more than {SMALL_BODY_BYTES:,} bytes, or more than "
                "`BXAPI_MAX_BODY_BYTES` when set lower. Send the request without a body."
            ],
            415: [
                "`unsupported_media_type`: The request has a body without a JSON `Content-Type` header. Send the "
                "request without a body."
            ],
            422: [VALIDATION_ERROR + " A request with a body gets this code too. Send the request without one."],
            500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE],
        }
    ),
)
def abandon_campaign_run(
    request: Request, principal: CurrentPrincipal, campaign_id: CampaignId, run: RunNumber
) -> CampaignInfo:
    """Give up a run without its game, and put the party back where it was before the run.

    Use it when you lost the run's session and have no save of it, or when the players want to undo the whole run. The
    campaign loses everything that happened in the run: treasure, experience, deaths, time, and the changes to the
    adventure. No operation brings an abandoned run back. To keep what happened, end the game and call
    `POST /v1/campaigns/{campaign_id}/runs/{run}/close` instead. If you lost the session and have a save, find it with
    `GET /v1/saves?campaign_id=&campaign_run=`, restore it, and close the run with the new session. The operation takes
    no body, and the server refuses a request that has one.

    Before you abandon a run that came from another server, look for its imported save. `open_run.session_id` is `null`
    for such a run, and the filters don't find the save, because an imported save has no link to the run. Find it in
    `GET /v1/saves` without the filters, restore it, and have a referee attach the new session with
    `PUT /v1/campaigns/{campaign_id}/runs/{run}/session`. Then that session can close the run. A save that you make of
    an attached session has the link, so the filters find it.

    The run stays in the campaign's history with the outcome `abandoned`, and `last_run.session_id` is `null`. The
    adventure counts as opened, so a player can open it again even if a referee hasn't published it. The run's sessions
    and saves stay, and you can still play them, but none of them can close the run.

    Repeating an abandon is safe. If the run is already abandoned, the server changes nothing and returns 200, even if
    you've opened another run since. After a lost response, send the request again without an `Idempotency-Key` to get
    the campaign as it is now. With the key of the first request, you get the first response again, which doesn't show a
    run that you opened since. The path names the run, so a request that arrives late never abandons a later run.

    At the storage limit, an abandon still works, and never gets 507 `storage_full` when you send it without an
    `Idempotency-Key`. With a key that the server hasn't seen, it gets 507 before it runs, because the server would have
    to store the response.
    """
    return _campaigns(request).abandon_run(principal, campaign_id, run)


@router.put(
    "/{campaign_id}/runs/{run}/session",
    summary="Attach a session to a run",
    response_description="The session, whose `campaign` is now this run.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may attach a session to a run. Send an API key with the `referee` "
                "role."
            ],
            404: [_NOT_FOUND],
            409: [
                "`campaign_refused`: `rejections` has `campaign.run.mismatch`: the session's game isn't the one that "
                "the run opened. Import and restore a save of this run, and attach that session.",
                "`campaign_conflict`: `reason` is `run_not_open`, because `run` isn't the campaign's open run. Read "
                "`open_run` in `GET /v1/campaigns/{campaign_id}`.",
                "`session_in_campaign`: The session belongs to another run or to another campaign that your client "
                "has, or that campaign was started from it. `campaign_id` identifies the campaign. Attach a session "
                "restored from an imported save, which has no link.",
                CAMPAIGN_BUSY,
                _SESSION_BUSY,
            ],
            500: [INTERNAL_ERROR, _SESSION_UNREADABLE, CAMPAIGN_UNREADABLE],
        }
    ),
)
def attach_campaign_session(
    request: Request, principal: RefereePrincipal, campaign_id: CampaignId, run: RunNumber, body: AttachSessionRequest
) -> SessionInfo:
    """Requires a `referee` API key. Link a session to the campaign's open run, so that the session can close the run.

    Use it only after you move a campaign with an open run from another server. A run that you opened on this server has
    its session already, and a save of that session and a session restored from the save get the link from it.

    1. On the old server, save the session, and get `GET /v1/campaigns/{campaign_id}/document` and
       `GET /v1/saves/{save_id}/document`.
    2. Here, send them to `POST /v1/campaigns/import` and `POST /v1/saves/import`.
    3. Restore the save with `POST /v1/saves/{save_id}/restore`.
    4. Attach the new session with this operation. `run` is `open_run.number` in the imported campaign.
    5. Save the attached session with `POST /v1/sessions/{session_id}/saves`. If you lose the session, this save is the
       one that you can find and restore without a referee.
    6. Play on in the session, and close the run with it when the game has ended.

    The server compares the game with the run, and links only a game that the run opened. The game can still be in play.
    Afterward, the session's `campaign` is this run, and so is the `campaign` of each save that you make of the session
    and of each session restored from such a save. `GET /v1/saves` with `campaign_id` and `campaign_run` lists those
    saves. The imported save itself stays without a link, so the filters never list it. If you have to recover from it
    again, find it by its `id`, restore it, and attach the new session too.

    Only the session's link changes. The game, the session's `revision`, and the campaign stay as they are.
    `open_run.session_id` stays `null` in an imported campaign, because it's the session that opened the run on this
    server. To find the attached session, pass `campaign_id` and `campaign_run` to `GET /v1/sessions`.

    Repeating an attach is safe. If the session already has this link, the server changes nothing and returns 200, even
    if the run has ended.
    """
    return session_info(_campaigns(request).attach_session(principal, campaign_id, run, session_id=body.session_id))
