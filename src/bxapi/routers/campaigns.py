"""Campaigns and their adventures.

Every endpoint here checks what the caller's role may send, and then calls the
[`CampaignManager`][bxapi.campaign_manager.CampaignManager] at `app.state.campaigns`, which finds the campaign, locks
it, and changes it. The role comes first, so a player's 403 says nothing about whether an adventure, a map, or a
campaign exists.

A player chooses content only for a new party. The conditions in an adventure, a placement, or a map can test what the
party has and where it really is, so whoever writes them can learn what the player view hides. A campaign's party gets
such secrets as it plays, and a referee therefore chooses all of a campaign's content, whatever its ruleset says.
"""

from typing import Annotated

from fastapi import APIRouter, Path, Request, Response
from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.party import Party
from osrlib.crawl.states import PartyState
from osrlib.crawl.views import CampaignView
from osrlib.persistence import load_party_state
from pydantic import Field, model_validator

from bxapi.auth import CurrentPrincipal, Principal, RefereePrincipal
from bxapi.campaign_manager import CampaignManager
from bxapi.campaign_models import (
    CAMPAIGN_BUSY,
    CAMPAIGN_NAME_MAX_LENGTH,
    CAMPAIGN_NOT_FOUND,
    CAMPAIGN_UNREADABLE,
    AdventureKey,
    CampaignAdventureInfo,
    CampaignId,
    CampaignInfo,
    NewCampaignRequest,
)
from bxapi.db import Database, JsonObject
from bxapi.errors import INTERNAL_ERROR, VALIDATION_ERROR, forbidden, problem_responses
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document, accepts_import
from bxapi.licensing import LINKS_LICENSE
from bxapi.maps import SentPlacement, campaign_setting
from bxapi.models import NameText, RequestModel
from bxapi.pagination import Page, PageQuery
from bxapi.parties import party_from_request
from bxapi.session_manager import MAX_PARTY_SIZE

__all__ = [
    "AddCampaignAdventureRequest",
    "CreateCampaignRequest",
    "UpdateCampaignAdventureRequest",
    "UpdateCampaignRequest",
    "router",
]

router = APIRouter(prefix="/campaigns", tags=["campaigns"], route_class=IdempotentRoute)

_AdventureKeyPath = Annotated[
    str,
    Path(
        description="The adventure's `key` in the campaign, such as `barrow`, from "
        "`GET /v1/campaigns/{campaign_id}/adventures`. It isn't the adventure's `adventure_id`."
    ),
]

_REVISION_CONFLICT = (
    "`revision_conflict`: `expected_revision` doesn't match the campaign's current `revision` (reported in "
    "`revision`). Nothing changed. Read the campaign again with `GET /v1/campaigns/{campaign_id}` before you decide "
    "whether to send the change."
)
_UNKNOWN_PLACEMENT_FIELD = (
    "a placement has a field that osrlib doesn't define, such as a misspelled `charted`, which `errors` lists"
)


# Models


class CreateCampaignRequest(NewCampaignRequest):
    """The party, the name, and the optional rules and map of a new campaign.

    Send exactly one of `character_ids`, `party_document`, and `party_state_document`. A player can send only
    `character_ids`.
    """

    character_ids: list[str] | None = Field(default=None, min_length=1, max_length=MAX_PARTY_SIZE)
    """Stored character `id` values from `POST /v1/characters` or `GET /v1/characters` (1 to 20 entries), in marching
    order with the front rank first. The campaign copies each character, so listing the same `id` twice creates two
    independent copies, and play never changes the stored character."""
    party_document: JsonObject | None = None
    """Referee only. Party document envelope (`kind` set to `"party"`, `schema_version`, `engine_version`, and
    `payload.characters` with 1 to 20 characters), as osrlib's `party_to_document` writes it."""
    party_state_document: JsonObject | None = None
    """Referee only. The state of a party that has already played (`kind` set to `"party_state"`), with up to 100
    members, from `GET /v1/sessions/{session_id}/party-state` or osrlib's `save_party_state`. The party keeps what it
    has, its clock, and the characters who wait for it in town."""
    ruleset: Ruleset | None = None
    """Optional B/X house-rule overrides for the campaign's runs, as osrlib's `Ruleset`. Any omitted field uses the
    standard 1981 B/X rule as written. Only a referee can change the ruleset later. Set `referee` to `"absent"` for
    games with no referee, in which the players give every member's orders. A referee key still has to add the
    campaign's adventures."""

    @model_validator(mode="after")
    def _one_party(self) -> CreateCampaignRequest:
        sources = (self.character_ids, self.party_document, self.party_state_document)
        if sum(source is not None for source in sources) != 1:
            raise ValueError("send exactly one of character_ids, party_document, and party_state_document")
        return self


class UpdateCampaignRequest(RequestModel):
    """The changes to make with `PATCH /v1/campaigns/{campaign_id}`. Send `name`, `ruleset`, or both."""

    name: NameText | None = Field(default=None, min_length=1, max_length=CAMPAIGN_NAME_MAX_LENGTH)
    """New display name, 1 to 200 characters without control characters such as tabs or newlines. Omit it or send
    `null` to leave the name as it is."""
    ruleset: Ruleset | None = None
    """Referee only. The optional rules for the campaign's next runs, as osrlib's `Ruleset`. It replaces the whole
    ruleset, so a field you leave out goes back to the standard 1981 B/X rule. To change one option, send the
    `ruleset` from the campaign's info with that option changed. Omit it or send `null` to leave the rules as they
    are."""
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    """The `revision` that you expect the campaign to have. If another request changed the campaign first, the server
    changes nothing and returns 409 `revision_conflict`. Omit to change the campaign whatever its revision is."""

    @model_validator(mode="after")
    def _some_change(self) -> UpdateCampaignRequest:
        if self.name is None and self.ruleset is None:
            raise ValueError("send at least one of name and ruleset")
        return self


class AddCampaignAdventureRequest(RequestModel):
    """The adventure to add with `POST /v1/campaigns/{campaign_id}/adventures`, and who may see it."""

    adventure_id: str = Field(min_length=1, max_length=128)
    """The `id` of a stored or built-in adventure from `POST /v1/adventures` or `GET /v1/adventures`, such as
    `"builtin-barrow"`. The campaign gets its own copy, so you can delete the stored adventure afterward."""
    key: AdventureKey
    """A short name for the adventure that no other adventure of the campaign has, such as `"barrow"`: 1 to 40
    lowercase ASCII letters, digits, hyphens, or underscores, starting with a letter or a digit. The other campaign
    operations name the adventure by its key, and the key can't change."""
    placement: SentPlacement | None = None
    """Where the adventure's dungeons and its home town are on the campaign's map, as osrlib's `AdventurePlacement`.
    Omit it or send `null` to use the placement that the adventure includes, which osrlib does only if the adventure
    also includes the campaign's map. If it includes no map, the adventure has no place yet, and you set one later with
    `PATCH /v1/campaigns/{campaign_id}/adventures/{key}`. A field that osrlib doesn't define is refused, whether the
    placement comes from this request or from the adventure. In a campaign without a map, leave it out."""
    published: bool = Field(default=False, strict=True)
    """Whether players may see and open the adventure in this campaign. `false` hides it from a player's campaign
    responses, until a referee publishes it or opens a run of it. It hides nothing else: a player can still read the
    stored adventure in `GET /v1/adventures` and start a session of it outside the campaign."""


class UpdateCampaignAdventureRequest(RequestModel):
    """The changes to make with `PATCH /v1/campaigns/{campaign_id}/adventures/{key}`.

    Send `placement`, `published`, or both.
    """

    placement: SentPlacement | None = None
    """The adventure's new place on the campaign's map, as osrlib's `AdventurePlacement`. It replaces the whole
    placement, and it can't change after a run of the adventure was opened. A field that osrlib doesn't define is
    refused. Omit it or send `null` to leave the placement as it is."""
    published: bool | None = Field(default=None, strict=True)
    """Whether players may see and open the adventure in this campaign before anyone has opened it. `false` has no
    effect on an adventure that was opened, because the players know of it and can return to it. It hides the adventure
    from a player's campaign responses only: a player can still read the stored adventure in `GET /v1/adventures` and
    start a session of it outside the campaign. Omit it or send `null` to leave it as it is."""
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    """The `revision` that you expect the campaign to have, from `GET /v1/campaigns/{campaign_id}`. If another request
    changed the campaign first, the server changes nothing and returns 409 `revision_conflict`. Omit to change the
    adventure whatever the campaign's revision is."""

    @model_validator(mode="after")
    def _some_change(self) -> UpdateCampaignAdventureRequest:
        if self.placement is None and self.published is None:
            raise ValueError("send at least one of placement and published")
        return self


def _db(request: Request) -> Database:
    return request.app.state.db


def _campaigns(request: Request) -> CampaignManager:
    return request.app.state.campaigns


def _party(request: Request, principal: Principal, body: CreateCampaignRequest) -> Party | PartyState:
    if body.party_state_document is not None:
        return load_party_state(body.party_state_document)
    return party_from_request(
        _db(request), principal, character_ids=body.character_ids, party_document=body.party_document
    )


# Campaigns


@router.post(
    "",
    status_code=201,
    summary="Create a campaign",
    response_description="New campaign info at revision 0, with no adventures and no runs.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: A player sent `party_document`, `party_state_document`, `setting_id`, or "
                "`map_adventure_id`. The server looked up nothing. Send `character_ids` and no map, or call with a "
                "`referee` key."
            ],
            404: [
                "`not_found`: Your client has no stored character, setting, or adventure with an id in the request. "
                "`resource` is `character`, `setting`, or `adventure`, and `id` identifies the missing entry. Check "
                "`GET /v1/characters`, `GET /v1/settings`, and `GET /v1/adventures`."
            ],
            409: [
                "`version_unsupported`: The `schema_version` of `party_document` or `party_state_document` exceeds the "
                "`schema_version` that `GET /v1/meta` reports. Use a server that supports that schema version. "
                "The code also applies to a stored character, setting, or adventure whose schema version is newer than "
                "the server supports, because a later release of the server stored it. Name other content, or ask the "
                "server's operator to run the later release again."
            ],
            422: [
                VALIDATION_ERROR + " Sending no party or more than one, sending both `setting_id` and "
                "`map_adventure_id`, or passing more than 20 `character_ids` returns this code too.",
                "`party_invalid`: osrlib refuses the party, such as a `party_document` with no characters or with two "
                "that share an id, or `party_document` has more than 20 characters. A party state whose party fell or "
                "left its last adventure on the road gets this code too. `rejections` has osrlib's reasons when it "
                "refuses to start the campaign.",
                "`content_invalid`: `party_document` or `party_state_document` isn't a valid document of its kind, the "
                "party state's clock exceeds 2^63 - 1 rounds, the adventure in `map_adventure_id` includes no map, or "
                "the server's osrlib refuses a stored character, setting, or adventure that an older osrlib version "
                "accepted. Check `detail`, and fix the document or name other content.",
            ],
        }
    ),
)
@accepts_import
def create_campaign(request: Request, principal: CurrentPrincipal, body: CreateCampaignRequest) -> CampaignInfo:
    """Start a campaign, which takes one party through several adventures, and return its info at revision 0.

    Either role can start with `character_ids` from `POST /v1/characters` or `GET /v1/characters`. The campaign
    copies each character and starts without adventures. A referee adds one with
    `POST /v1/campaigns/{campaign_id}/adventures`. Either role can then open a published adventure with
    `POST /v1/campaigns/{campaign_id}/runs`.

    You can also play a standalone game with `POST /v1/sessions` and start a campaign after it ends. Send
    `POST /v1/sessions/{session_id}/campaign` with `keep: "adventure"` as a referee to keep the adventure's progress,
    towns, chart and map. The session becomes the first closed run. Open a run with `last_run.key` to return.
    Either role can send `keep: "party"` to start without the adventure, its progress, the towns or the chart.

    A referee can also send:

    - `party_document` or `party_state_document` in place of `character_ids`. The first is a new party of up to 20
      characters. The second is a party that has already played, with up to 100 members. osrlib refuses a party state
      whose party fell or left its last adventure on the road.
    - `setting_id` or `map_adventure_id`, for a map that all of the campaign's adventures share. The map can't be added
      or changed later.

    Only a referee may send these, because the text and conditions on a map can depend on what the party carries and
    would tell a player what an unidentified item is.

    A referee's body can be up to four times `BXAPI_MAX_BODY_BYTES` (33,554,432 bytes by default), because a party
    state has the party's history. A player's can be up to `BXAPI_MAX_BODY_BYTES` (8,388,608 bytes by default).
    """
    if not principal.is_referee and (body.party_document is not None or body.party_state_document is not None):
        raise forbidden(
            "referee_required", "Only an API key with the referee role can start a campaign from a party document."
        )
    # This refuses a player's map, so it runs before the server looks up any character.
    setting = campaign_setting(
        _db(request), principal, setting_id=body.setting_id, map_adventure_id=body.map_adventure_id
    )
    return _campaigns(request).create(
        principal, name=body.name, party=_party(request, principal, body), ruleset=body.ruleset, setting=setting
    )


@router.get("", summary="List the campaigns", response_description="A page of campaign info, newest first.")
def list_campaigns(request: Request, principal: CurrentPrincipal, page: PageQuery) -> Page[CampaignInfo]:
    """Return a page of your client's campaigns, ordered newest first.

    Either role can list campaigns. Use `over` to mark finished campaigns. If `open_run` is `null`, choose an
    adventure from `GET /v1/campaigns/{campaign_id}/adventures`. Otherwise, pass the campaign's `id` and the run's
    `number` as `campaign_id` and `campaign_run` to `GET /v1/sessions` to find sessions you can continue.
    """
    return _campaigns(request).list_campaigns(principal, page)


@router.get(
    "/{campaign_id}",
    summary="Get a campaign",
    response_description="Campaign metadata.",
    responses=problem_responses({404: [CAMPAIGN_NOT_FOUND]}),
)
def get_campaign(request: Request, principal: CurrentPrincipal, campaign_id: CampaignId) -> CampaignInfo:
    """Return metadata for one campaign, including its revision, its ruleset, its map, and its open and last runs.

    Either role can use the `id` from `GET /v1/campaigns` to recover after a lost response. Check `open_run` for
    the run in progress and `last_run` for the most recent result. `open_run.session_id` names the session this
    server created when it opened the run. It can be gone or `null` after import. Restoring or attaching a session
    doesn't change it. Filter `GET /v1/sessions` by `campaign_id` and `campaign_run` to find those sessions.

    Pass `revision` as `expected_revision` to guard against another client changing the campaign first.

    To show the party between games, call `GET /v1/campaigns/{campaign_id}/view`. During a run, the party is in the
    run's session, so call `GET /v1/sessions/{session_id}/view` instead.
    """
    return _campaigns(request).info(principal, campaign_id)


@router.patch(
    "/{campaign_id}",
    summary="Rename a campaign or change its rules",
    response_description="Updated campaign metadata.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: A player sent `ruleset`. Leave it out to change only `name`, or call with a "
                "`referee` key."
            ],
            404: [CAMPAIGN_NOT_FOUND],
            409: [
                "`campaign_conflict`: The request has a `ruleset` and a run is open, so `reason` is `run_open`. "
                "Nothing changed, not even the name. Close the run with "
                "`POST /v1/campaigns/{campaign_id}/runs/{run}/close` or abandon it, and then send the request again.",
                _REVISION_CONFLICT,
                CAMPAIGN_BUSY,
            ],
            422: [VALIDATION_ERROR + " Sending neither `name` nor `ruleset` returns this code too."],
            500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE],
        }
    ),
)
def update_campaign(
    request: Request, principal: CurrentPrincipal, campaign_id: CampaignId, body: UpdateCampaignRequest
) -> CampaignInfo:
    """Change a campaign's `name`, its `ruleset`, or both, and raise its `revision` by 1.

    Read `GET /v1/campaigns/{campaign_id}` for the current revision. Either role can rename a campaign, even
    during a run. Only a referee can change the ruleset, and only between runs, because it can reveal details
    about companions. The rules apply from the next `POST /v1/campaigns/{campaign_id}/runs`. Existing sessions
    keep their rules.

    The server makes both changes or neither. A client at its storage limit can still call this operation.
    """
    if body.ruleset is not None and not principal.is_referee:
        raise forbidden(
            "referee_required", "Only an API key with the referee role can change the ruleset of a campaign."
        )
    return _campaigns(request).update(
        principal,
        campaign_id,
        name=body.name,
        ruleset=body.ruleset,
        expected_revision=body.expected_revision,
    )


@router.delete(
    "/{campaign_id}",
    status_code=204,
    summary="Delete a campaign",
    response_description="The server deleted the campaign. The response has no body.",
    responses=problem_responses({404: [CAMPAIGN_NOT_FOUND], 409: [CAMPAIGN_BUSY]}),
)
def delete_campaign(request: Request, principal: CurrentPrincipal, campaign_id: CampaignId) -> Response:
    """Delete a campaign, even one with an open run, and reclaim its bytes in your client's storage quota.

    Either role can delete a campaign, even one a referee created. You lose the party between runs and the
    progress in each adventure. You can't undo this. To keep a copy, have a referee export it first with
    `GET /v1/campaigns/{campaign_id}/document`.

    The campaign's sessions and saves stay. If a run is open, you can still play its session to the end, but
    you can't close the run, so no campaign gets the party back. Each session and save keeps the deleted campaign's id
    in `campaign`, so `campaign_id` still finds them in `GET /v1/sessions` and `GET /v1/saves`. Repeating a completed
    delete returns 404 `not_found`.
    """
    _campaigns(request).delete(principal, campaign_id)
    return Response(status_code=204)


@router.get(
    "/{campaign_id}/view",
    dependencies=[LINKS_LICENSE],
    summary="Get the players' view of a campaign",
    response_description="osrlib's `CampaignView` of the campaign for the players.",
    responses=problem_responses({404: [CAMPAIGN_NOT_FOUND], 500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE]}),
)
def get_campaign_view(request: Request, principal: CurrentPrincipal, campaign_id: CampaignId) -> CampaignView:
    """Return osrlib's `CampaignView` of what the players know: the party, the history of runs, and the map.

    Either role can read this view at any time. Use it between runs. During a run (`run_open: true`), it still
    shows the party and map from before the run. Read `GET /v1/sessions/{session_id}/view` for current play.
    If you lost the session id, filter `GET /v1/sessions` by `campaign_id` and `campaign_run`.

    `adventures` lists only the adventures that somebody opened. For the ones that a player can open, including new ones
    that a referee published, call `GET /v1/campaigns/{campaign_id}/adventures`.

    In a campaign with a map, `at` and `chart` show where the party *believes* it is. A lost party can be elsewhere.
    A referee gets the same players' view here.

    The view's `id` is the campaign's `document_id`. Use the `cmp_` id from `GET /v1/campaigns` in API paths.
    """
    return _campaigns(request).view(principal, campaign_id, Visibility.PLAYER)


@router.get(
    "/{campaign_id}/referee-view",
    dependencies=[LINKS_LICENSE],
    summary="Get the referee's view of a campaign",
    response_description="osrlib's `CampaignView` of the campaign for the referee.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may read the referee's view. Players call "
                "`GET /v1/campaigns/{campaign_id}/view`."
            ],
            404: [CAMPAIGN_NOT_FOUND],
            500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE],
        }
    ),
)
def get_campaign_referee_view(request: Request, principal: RefereePrincipal, campaign_id: CampaignId) -> CampaignView:
    """Requires a `referee` API key. Return osrlib's `CampaignView` with every adventure of the campaign.

    This view adds unopened adventures to `GET /v1/campaigns/{campaign_id}/view`. Check publication and placement
    with `GET /v1/campaigns/{campaign_id}/adventures`.

    Both views hide unidentified items' identities. On a map, `at` and `chart` show where the party believes it
    is. For its true position between runs, read `GET /v1/campaigns/{campaign_id}/document`. During a run, read
    `journey` in `GET /v1/sessions/{session_id}/referee-view`.

    The view's `id` is the campaign's `document_id`. Use the `cmp_` id from `GET /v1/campaigns` in API paths.
    """
    return _campaigns(request).view(principal, campaign_id, Visibility.REFEREE)


# A campaign's adventures


@router.get(
    "/{campaign_id}/adventures",
    summary="List a campaign's adventures",
    response_description="A page of the campaign's adventures, in the order they were added.",
    responses=problem_responses({404: [CAMPAIGN_NOT_FOUND], 500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE]}),
)
def list_campaign_adventures(
    request: Request, principal: CurrentPrincipal, campaign_id: CampaignId, page: PageQuery
) -> Page[CampaignAdventureInfo]:
    """Return a page of the campaign's adventures that you may see, in the order a referee added them.

    Choose a campaign from `GET /v1/campaigns`. A player sees published adventures and any adventure someone
    has opened, even in an abandoned run. `total` counts only those adventures. A referee sees them all.

    Pass `key` to `POST /v1/campaigns/{campaign_id}/runs` to visit or return. On a map, check for `placed: true`
    first.
    """
    return _campaigns(request).list_adventures(principal, campaign_id, page)


@router.post(
    "/{campaign_id}/adventures",
    status_code=201,
    summary="Add an adventure to a campaign",
    response_description="The new adventure of the campaign. `placed` says whether it has a place on the map.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may add an adventure to a campaign. The server looked up nothing. "
                "Send an API key with the `referee` role."
            ],
            404: [
                "`not_found`: Your client has no campaign with this id, or no adventure with this `adventure_id`. "
                "`resource` is `campaign` or `adventure`. Check `GET /v1/campaigns` and `GET /v1/adventures`."
            ],
            409: [
                "`campaign_conflict`: The campaign can't take the adventure as the request has it. For the `reason` "
                "`key_taken`, send another `key`: an adventure of the campaign has it, or the party's history reserves "
                "it. For `no_map`, leave `placement` out and choose an adventure without a map, or create a campaign "
                "with a map. For `other_map`, send a `placement` for the campaign's map. For `adventures_full` (100 "
                "adventures) and `document_full` (the campaign's document would exceed `BXAPI_MAX_BODY_BYTES`), start "
                "another campaign: read the party with `GET /v1/sessions/{session_id}/party-state` from the session "
                "that closed the last run, and send it as `party_state_document` to `POST /v1/campaigns`. For that, "
                "the party has to be in a town.",
                "`version_unsupported`: The stored adventure's `schema_version` exceeds the `schema_version` that "
                "`GET /v1/meta` reports, because a later release of the server stored it. Add another adventure, or "
                "ask the server's operator to run the later release again.",
                CAMPAIGN_BUSY,
            ],
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib can't play the adventure at the placement, such as one that names an "
                f"unknown town or a hex off the map, or {_UNKNOWN_PLACEMENT_FIELD}. Send a corrected `placement`. The "
                "code also applies to the placement that the adventure includes and to a stored adventure that the "
                "server's osrlib refuses. For those, upload a corrected adventure with `POST /v1/adventures`.",
            ],
            500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE],
        }
    ),
)
@accepts_document
def add_campaign_adventure(
    request: Request, principal: RefereePrincipal, campaign_id: CampaignId, body: AddCampaignAdventureRequest
) -> CampaignAdventureInfo:
    """Requires a `referee` API key. Add a copy of a stored or built-in adventure to a campaign, under a key.

    Take `adventure_id` from `POST /v1/adventures` or `GET /v1/adventures`, and send `published: true` to let players
    see the adventure and open it. Otherwise, only a referee sees it until you publish it with
    `PATCH /v1/campaigns/{campaign_id}/adventures/{key}` or open a run of it. An opened adventure stays in the players'
    list, although its `published` is still `false`. Open a run with `POST /v1/campaigns/{campaign_id}/runs`. You can
    add an adventure while a run is open.

    In a campaign with a map, an adventure needs a place on the map before anyone can open it:

    - Check the `placement` with `POST /v1/adventures/{adventure_id}/placement-checks`, then send it here.
    - Leave `placement` out for an adventure that includes the same map as the campaign, and osrlib uses the placement
      that the adventure includes. The response then has `placed: true`, although you sent no placement.
    - Leave `placement` out for an adventure with no map, and the response has `placed: false`. Place the adventure
      later with `PATCH /v1/campaigns/{campaign_id}/adventures/{key}`.

    The server refuses a placement with a field that osrlib doesn't define, wherever the placement came from, because a
    misspelled `charted` or `shown_when` would show a hidden dungeon to the players.

    Only a referee can add adventures, including built-in ones, even with `referee` set to `"absent"`.
    An author can write conditions that reveal an unidentified item or a lost party's true position.

    A campaign can have 100 adventures. Adding the same adventure under a second key gives it progress of its own. If
    you get no response, send the request again with the same `Idempotency-Key`. Without one, a repeated request that
    already took effect gets 409 `campaign_conflict` with the `reason` `key_taken`, or `adventures_full` if it added
    the hundredth adventure. Check `GET /v1/campaigns/{campaign_id}/adventures` for the key.
    """
    return _campaigns(request).add_adventure(
        principal,
        campaign_id,
        adventure_id=body.adventure_id,
        key=body.key,
        placement=body.placement,
        published=body.published,
    )


@router.patch(
    "/{campaign_id}/adventures/{key}",
    summary="Place or publish a campaign's adventure",
    response_description="The changed adventure of the campaign.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may change a campaign's adventure. Send an API key with the "
                "`referee` role."
            ],
            404: [
                "`not_found`: Your client has no campaign with this id, or the campaign has no adventure with this "
                "key. `resource` is `campaign` or `adventure`. Check `GET /v1/campaigns` and "
                "`GET /v1/campaigns/{campaign_id}/adventures`."
            ],
            409: [
                "`campaign_conflict`: The request has a `placement` that the campaign can't use. For the `reason` "
                "`no_map`, the campaign has no map, so its adventures need no placement. For `already_opened`, a run "
                "of the adventure was opened, which fixes the placement, so add the adventure under another key. "
                "Nothing changed, not even `published`.",
                _REVISION_CONFLICT,
                CAMPAIGN_BUSY,
            ],
            422: [
                VALIDATION_ERROR + " Sending neither `placement` nor `published` returns this code too.",
                "`content_invalid`: osrlib can't play the adventure at the placement, such as one that names an "
                f"unknown town or a hex off the map, or {_UNKNOWN_PLACEMENT_FIELD}. Send a corrected `placement`.",
            ],
            500: [INTERNAL_ERROR, CAMPAIGN_UNREADABLE],
        }
    ),
)
@accepts_document
def update_campaign_adventure(
    request: Request,
    principal: RefereePrincipal,
    campaign_id: CampaignId,
    key: _AdventureKeyPath,
    body: UpdateCampaignAdventureRequest,
) -> CampaignAdventureInfo:
    """Requires a `referee` API key. Set an adventure's place on the campaign's map, publish it, or hide it again.

    Take `key` from `GET /v1/campaigns/{campaign_id}/adventures`. If you still have the source adventure and
    setting, test a new placement with `POST /v1/adventures/{adventure_id}/placement-checks` first.

    Send `published: true` when the players may learn of the adventure. A player can then list it with
    `GET /v1/campaigns/{campaign_id}/adventures` and open it with `POST /v1/campaigns/{campaign_id}/runs`. Sending
    `published: false` hides it again only if nobody has opened it.

    You can change the `placement` until somebody opens the adventure for the first time. An abandoned run counts. The
    server makes both changes or neither, and raises the campaign's `revision` by 1. The copy of the adventure in the
    campaign can't be edited: upload another and add it under another key.
    """
    return _campaigns(request).update_adventure(
        principal,
        campaign_id,
        key,
        placement=body.placement,
        published=body.published,
        expected_revision=body.expected_revision,
    )
