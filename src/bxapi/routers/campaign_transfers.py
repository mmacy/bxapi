"""Start a campaign from a session or a document, and export a party or a campaign."""

from typing import Annotated, Literal

from fastapi import APIRouter, Body, Request
from osrlib.core.ruleset import Ruleset
from pydantic import Field, model_validator

from bxapi.auth import CurrentPrincipal, RefereePrincipal, require_referee
from bxapi.campaign_manager import STANDALONE_ROAD_ADVICE, CampaignManager, party_state_document
from bxapi.campaign_models import CAMPAIGN_NOT_FOUND, AdventureKey, CampaignId, CampaignInfo, NewCampaignRequest
from bxapi.db import JsonObject
from bxapi.errors import INTERNAL_ERROR, VALIDATION_ERROR, forbidden, problem_responses
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document, accepts_import
from bxapi.licensing import LINKS_LICENSE
from bxapi.maps import campaign_setting
from bxapi.routers.sessions import SessionId
from bxapi.session_manager import SessionManager

__all__ = ["PromoteSessionRequest", "router"]

router = APIRouter(tags=["campaigns"], route_class=IdempotentRoute)

_HAND_OFF_REFUSED = (
    "`hand_off_refused`: Check `rejections` for `session.hand_off.reserved_id` first. It means an older save's "
    "adventure uses a local id of the form `@<key>/<id>`, which osrlib reserves for content from other adventures. "
    "You can still play that save, but you can't promote the session or export its party. "
    "For `session.hand_off.still_playing` alone, end the session first. "
    f"To continue with the party alone, win the adventure or leave in town. {STANDALONE_ROAD_ADVICE} "
    "You can't keep the adventure from a campaign run, even if you deleted the campaign."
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
    """Choose what to bring from an ended session into the new campaign."""

    keep: Literal["adventure", "party"]
    """Send `"adventure"` as a referee to record the game as run 1, including its progress, towns and map.
    Either role can send `"party"` to start without adventures or runs."""
    key: AdventureKey | None = None
    """With `keep: "adventure"`, a new key of 1 to 40 lowercase ASCII letters, digits, hyphens or underscores,
    starting with a letter or digit. Omit it or send `null` to use the game's key."""
    ruleset: Ruleset | None = None
    """Referee only. Omit or send `null` to use the session's ruleset. With `keep: "adventure"`, leave
    `xp_award_timing` and `deprivation_penalties` unchanged."""
    setting_id: str | None = Field(default=None, min_length=1, max_length=128)
    """Referee only with `keep: "party"`. Use the map from `POST /v1/settings`. Choose this or
    `map_adventure_id`. Omit both or send `null` for no map."""
    map_adventure_id: str | None = Field(default=None, min_length=1, max_length=128)
    """Referee only with `keep: "party"`. Use the map of an adventure from `GET /v1/adventures` without adding
    the adventure. Omit `setting_id` when you use this field."""

    @model_validator(mode="after")
    def _check_keep(self) -> PromoteSessionRequest:
        if self.keep == "adventure" and (self.setting_id is not None or self.map_adventure_id is not None):
            raise ValueError(
                'keep "adventure" uses the session\'s own map: leave out setting_id and map_adventure_id, '
                'or send keep "party"'
            )
        if self.keep == "party" and self.key is not None:
            raise ValueError('key names the adventure that the campaign keeps: leave it out with keep "party"')
        return self


@router.post(
    "/sessions/{session_id}/campaign",
    status_code=201,
    summary="Start a campaign from a standalone session",
    response_description=(
        'Campaign info at revision 0. With `keep: "adventure"`, `run_count` is 1 and `last_run` identifies the '
        'adventure and session. With `keep: "party"`, `run_count` is 0 and `last_run` is null.'
    ),
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Use a referee key to keep the adventure or choose a ruleset or map. "
                'With a player key, send `keep: "party"` and omit `ruleset`, `setting_id` and `map_adventure_id`.'
            ],
            404: [
                "`not_found`: Your client has no such session, setting, or adventure. Check the id for the "
                "`resource` in the response."
            ],
            409: [
                f"{_HAND_OFF_REFUSED}\n"
                "  - `campaign.game.in_campaign`: Import the original campaign with its run open, attach the "
                "session and close the run. To take the party alone, win or leave in town. If it left on the road, "
                "restore an earlier save and leave in town first.\n"
                "  - `campaign.game.earlier_runs`: The game continues earlier adventures. Take the party alone "
                "after settling any open trip.\n"
                "  - `session.hand_off.key_in_use`: The party, a town or the chart refers to another adventure "
                "with that key. Send another `key`.\n"
                "  - `campaign.party.can_carry_on`: Send `carry_on` with ids from one rejection's "
                "`params.characters`, then retry.\n"
                "  - `session.start.party_fallen`: Rescue someone or start over. When taking the party alone, "
                "try `carry_on` if someone waits in town.\n"
                "  - `campaign.ruleset.field_fixed`: Use the session's values for `params.fields`.\n"
                "  - `session.start.setting_invalid`: Take the party alone with a corrected map or none. "
                "If the party left on the road, restore an earlier save and leave in town first.\n"
                "  - `campaign.game.inconsistent`: The game fails a check a campaign needs. Read osrlib's reason "
                "in `detail` and promote a session from an earlier save.\n"
                "  - `session.start.expedition_open`: Restore an earlier save and leave in town. If `detail` offers "
                'it, a referee can send `keep: "adventure"` to continue the trip.',
                "`session_in_campaign`: Check `campaign_id` and `relation`. For `promoted` or `ended_run`, go on in "
                "that campaign. For `open_run`, end the game and close the run with the session you want to keep. "
                "For `opening_only`, only the document id matches. Find copies in `GET /v1/campaigns` and have a "
                "referee try attaching the session to an open run. For `ended_run` or `opening_only`, a referee can "
                "also export an ended game's party with `GET /v1/sessions/{session_id}/party-state` to start another "
                "campaign, unless the party fell or left on the road.",
                '`version_unsupported`: With `keep: "party"`, the setting or adventure uses a newer schema version '
                "than `GET /v1/meta` reports. Choose a supported map or ask the operator to upgrade the server.",
                _SESSION_BUSY,
            ],
            422: [
                f'{VALIDATION_ERROR} Send `name` and `keep`. Supply a map only with `keep: "party"` '
                'and a `key` only with `keep: "adventure"`.',
                "`party_invalid`: When taking the party alone, osrlib can't start a campaign with this party. "
                "Ask the referee to check `rejections` and restore a valid save.",
                "`content_invalid`: When taking the party alone, the adventure has no usable map or osrlib "
                "can't load the map or resulting campaign. Check `detail` with a referee key and correct the content.",
            ],
            500: [INTERNAL_ERROR, _SESSION_UNREADABLE],
        }
    ),
)
@accepts_document
def promote_session(
    request: Request, principal: CurrentPrincipal, session_id: SessionId, body: PromoteSessionRequest
) -> CampaignInfo:
    """Send a campaign `name` and choose what to `keep` after the standalone game ends.

    Check `ended` in `GET /v1/sessions/{session_id}`. If the party fell, send `carry_on` when someone can take over.

    - With `keep: "adventure"`, a referee records the session as the first closed run. The campaign includes
      the adventure's progress, towns, chart and the session's map, if any. A trip on the road stays open.
      Either role can return with `POST /v1/campaigns/{campaign_id}/runs` using `last_run.key`. Supply `key`
      here to replace the game's adventure key. The adventure starts with `opened: true` and `published: false`.
    - With `keep: "party"`, either role can bring the party, its belongings, clock and characters waiting in town.
      Win or leave in town first. Have a referee add adventures with `POST /v1/campaigns/{campaign_id}/adventures`.
      Even on the same map, the towns, chart and adventures start fresh.

    Only a referee can replace the session's ruleset. Start from the session's `ruleset` because omitted fields
    get osrlib's defaults. To keep the adventure, leave `xp_award_timing` and `deprivation_penalties` unchanged.

    You can promote a session once while you have the campaign. The game stays unchanged. The session's
    `promoted_to` identifies the latest campaign you started from it. If the session's `campaign` links to
    run 1 of that campaign, you kept the adventure. Earlier saves retain their links. Retry a lost response
    with the same `Idempotency-Key`. Another request can have set `promoted_to`.
    """
    campaigns: CampaignManager = request.app.state.campaigns
    if body.keep == "adventure":
        if not principal.is_referee:
            raise forbidden(
                "referee_required",
                "Only an API key with the referee role can keep the adventure. "
                'To start a campaign with the party alone, send keep: "party".',
            )
        return campaigns.promote_session(principal, session_id, name=body.name, key=body.key, ruleset=body.ruleset)
    if body.ruleset is not None:
        require_referee(principal)
    setting = campaign_setting(
        request.app.state.db, principal, setting_id=body.setting_id, map_adventure_id=body.map_adventure_id
    )
    return campaigns.promote_party(principal, session_id, name=body.name, ruleset=body.ruleset, setting=setting)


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

    To start another campaign with the party alone, win or leave in town. Pass the document as
    `party_state_document` to `POST /v1/campaigns`. You can export a party that left on the
    road or fell, but you can't start a campaign with it. If the party left on the road, restore an earlier save
    and leave in town. To try to continue an open trip from a standalone game, send `keep: "adventure"` to
    `POST /v1/sessions/{session_id}/campaign`. If the party fell, send `carry_on` with characters who can take over.
    Then export again.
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
