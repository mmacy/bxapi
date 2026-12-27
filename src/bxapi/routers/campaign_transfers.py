"""Start a campaign from a session or a document, and export a party or a campaign."""

from typing import Annotated

from fastapi import APIRouter, Body, Request
from osrlib.core.ruleset import Ruleset

from bxapi.auth import CurrentPrincipal, RefereePrincipal, require_referee
from bxapi.campaign_manager import CampaignManager, party_state_document
from bxapi.campaign_models import CAMPAIGN_NOT_FOUND, CampaignId, CampaignInfo, NewCampaignRequest
from bxapi.db import JsonObject
from bxapi.errors import INTERNAL_ERROR, VALIDATION_ERROR, problem_responses
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document, accepts_import
from bxapi.licensing import LINKS_LICENSE
from bxapi.maps import campaign_setting
from bxapi.routers.sessions import SessionId
from bxapi.session_manager import SessionManager

__all__ = ["PromoteSessionRequest", "router"]

router = APIRouter(tags=["campaigns"], route_class=IdempotentRoute)

_HAND_OFF_REFUSED = (
    "`hand_off_refused`: Check `rejections`. For `session.hand_off.still_playing`, end the session before you "
    "export its party. To promote it, end it in town. "
    "`session.hand_off.reserved_id` means an older save's adventure uses a local id of the form `@<key>/<id>`, "
    "which osrlib reserves for content from other adventures. You can still play the save, but you can't promote "
    "that session or export its party."
)
_SESSION_BUSY = (
    "`session_busy`: Another request held the session lock for more than 5 seconds or another server process "
    "changed the session first. Retry the request."
)
_SESSION_UNREADABLE = (
    "`session_unreadable`: The server's osrlib can't load the stored session or its adventure. "
    "Report the session's id and `request_id` to the server's operator."
)


class PromoteSessionRequest(NewCampaignRequest):
    """Name the campaign for the session's party. Only a referee may choose its rules or map."""

    ruleset: Ruleset | None = None
    """Optional rules for the campaign's runs. Only a referee may supply them. Omit or send `null` to use the
    session's ruleset."""


@router.post(
    "/sessions/{session_id}/campaign",
    status_code=201,
    summary="Start a campaign with a standalone session's party",
    response_description="The new campaign's info at revision 0, with no adventures or runs.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may choose a ruleset or map. Omit `ruleset`, `setting_id`, "
                "and `map_adventure_id` or use a referee key."
            ],
            404: [
                "`not_found`: Your client has no such session, setting, or adventure. Check the id for the "
                "`resource` in the response."
            ],
            409: [
                f"{_HAND_OFF_REFUSED} For `session.start.expedition_open`, restore an earlier save and enter a town "
                "before leaving. For `session.start.party_fallen`, send `carry_on` if someone can take over.",
                "`session_in_campaign`: The session belongs to a campaign or you already promoted it. "
                "Use the campaign identified by `campaign_id`.",
                "`version_unsupported`: The stored setting or adventure uses a newer schema version than "
                "`GET /v1/meta` reports. Choose a map the server supports or ask the operator to upgrade the server.",
                _SESSION_BUSY,
            ],
            422: [
                VALIDATION_ERROR,
                "`party_invalid`: osrlib can't start a campaign with this party. Ask the referee to check "
                "`rejections` and restore a valid save.",
                "`content_invalid`: The adventure has no usable map or osrlib can't load the map or resulting "
                "campaign. Check `detail` with a referee key and correct the content.",
            ],
            500: [INTERNAL_ERROR, _SESSION_UNREADABLE],
        }
    ),
)
@accepts_document
def promote_session(
    request: Request, principal: CurrentPrincipal, session_id: SessionId, body: PromoteSessionRequest
) -> CampaignInfo:
    """Either role can start a campaign with the party of an ended session. Send the new campaign's `name`.

    Check `ended` in `GET /v1/sessions/{session_id}` first. To return to an adventure, start with
    `POST /v1/campaigns` before you play it. Promotion preserves the party,
    what it carries, its clock, and who waits in town. You lose the adventure's progress, the town's state, and
    the map. Only a referee can choose a map or override the rules here. Have a referee add adventures with
    `POST /v1/campaigns/{campaign_id}/adventures`. If you add the adventure you just played, it starts over.

    Enter a town before you send `leave_adventure`. Leaving on the road ends a standalone session for good.
    Even on the same map, the party can't start another game. Only an earlier save lets you try again.

    You can promote a session once while you have the campaign. Restoring one of its saves makes a separate
    session you can promote too. If you delete the campaign, you can promote the original session again.
    """
    if body.ruleset is not None:
        require_referee(principal)
    setting = campaign_setting(
        request.app.state.db, principal, setting_id=body.setting_id, map_adventure_id=body.map_adventure_id
    )
    campaigns: CampaignManager = request.app.state.campaigns
    return campaigns.promote_session(principal, session_id, name=body.name, ruleset=body.ruleset, setting=setting)


@router.get(
    "/sessions/{session_id}/party-state",
    summary="Export an ended session's party",
    response_description="The party's state as an osrlib `party_state` document.",
    dependencies=[LINKS_LICENSE],
    responses=problem_responses(
        {
            403: ["`referee_required`: The party state includes hidden items. Use a referee key."],
            404: ["`not_found`: Your client has no session with this id. Check `GET /v1/sessions`."],
            409: [
                f"{_HAND_OFF_REFUSED} If osrlib can't reload the document, `rejections` is empty. "
                "Check `detail` and restore an earlier save.",
                _SESSION_BUSY,
            ],
            500: [INTERNAL_ERROR, _SESSION_UNREADABLE],
        }
    ),
)
def get_party_state(request: Request, principal: RefereePrincipal, session_id: SessionId) -> JsonObject:
    """Use a referee key to export the party, including its belongings, clock, and characters waiting in town.

    First check `ended` in `GET /v1/sessions/{session_id}`. The server checks that osrlib can reload the
    document before sending it. The limit is 5,000 inventory entries and
    valuables across all characters, including those in town. Each stack counts once.

    Pass the document as `party_state_document` to `POST /v1/campaigns`. You can export a party that left on the
    road or fell, but you can't start a campaign with it. If the party left on the road, restore an earlier save
    and leave in town. If the party fell, send `carry_on` with characters who can take over. Then export again.
    """
    sessions: SessionManager = request.app.state.sessions
    return sessions.read(principal.client, session_id, party_state_document)


@router.get(
    "/campaigns/{campaign_id}/document",
    summary="Export a campaign",
    response_description="The complete osrlib `campaign` document, including any open run.",
    dependencies=[LINKS_LICENSE],
    responses=problem_responses(
        {
            403: ["`referee_required`: The campaign document includes hidden content. Use a referee key."],
            404: [CAMPAIGN_NOT_FOUND],
        }
    ),
)
def get_campaign_document(request: Request, principal: RefereePrincipal, campaign_id: CampaignId) -> JsonObject:
    """Use a referee key to export a campaign for `POST /v1/campaigns/import` on this or another server.

    Choose a campaign from `GET /v1/campaigns`. Between runs, this document shows the party's true position.
    Both campaign views show where the party thinks it is. During a run, read `journey` in
    `GET /v1/sessions/{session_id}/referee-view` for the current position.

    During an open run, the campaign records the party as it was before the run. To move the game in progress too,
    save its session and export the save separately with `GET /v1/saves/{save_id}/document`.
    """
    campaigns: CampaignManager = request.app.state.campaigns
    return campaigns.document(principal, campaign_id)


@router.post(
    "/campaigns/import",
    status_code=201,
    summary="Import a campaign document",
    response_description="The new campaign's info at revision 0, including its new id and original `document_id`.",
    responses=problem_responses(
        {
            403: ["`referee_required`: Only a referee may import a campaign. Use a referee key."],
            409: [
                "`version_unsupported`: The document's `schema_version` exceeds the version in `GET /v1/meta`. "
                "Import it on a server that supports that schema version."
            ],
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib can't load the campaign, the clock exceeds 2^63 - 1 rounds, the campaign "
                "name, document id, or an adventure name contains a control character, or the setting or a placement "
                "contains an unknown field. Check `detail` and correct the document.",
            ],
        }
    ),
)
@accepts_import
def import_campaign(
    request: Request,
    principal: RefereePrincipal,
    document: Annotated[
        JsonObject,
        Body(
            description="The whole `campaign` document from `GET /v1/campaigns/{campaign_id}/document` or osrlib's "
            "`save_campaign`, up to four times `BXAPI_MAX_BODY_BYTES` with a referee key."
        ),
    ],
) -> CampaignInfo:
    """Use a referee key to store a campaign from bxapi or osrlib, with up to 100 party members.

    Each import creates a new campaign with a fresh `cmp_` id. Use that id in requests. The server preserves
    osrlib's id as `document_id` and leaves the original campaign unchanged. Every imported adventure has
    `published: false` and `adventure_id: null`. Players can return to adventures someone already opened.
    Publish the others with `PATCH /v1/campaigns/{campaign_id}/adventures/{key}` so players can open them.

    To continue an open run, import its save with `POST /v1/saves/import` and restore it with
    `POST /v1/saves/{save_id}/restore`. Call `PUT /v1/campaigns/{campaign_id}/runs/{run}/session` with the
    new campaign id, `open_run.number`, and the restored session's id.
    """
    campaigns: CampaignManager = request.app.state.campaigns
    return campaigns.import_document(principal, document)
