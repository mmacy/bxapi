"""Store hex maps and check where an adventure fits on one."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Path, Request, Response
from osrlib.crawl.adventure import Setting, UnknownField
from pydantic import Field

from bxapi.auth import RefereePrincipal
from bxapi.db import Database, SettingRow
from bxapi.errors import VALIDATION_ERROR, FieldError, not_found, problem_responses
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document
from bxapi.maps import (
    Refusal,
    SentPlacement,
    SettingCheck,
    inspect_placement,
    inspect_setting,
    parse_setting,
    unknown_map_fields,
)
from bxapi.models import ApiModel, RequestModel
from bxapi.pagination import Page, PageQuery
from bxapi.reviews import DocumentReview, ReviewQuery, run_review
from bxapi.routers.adventures import AdventureId

__all__ = [
    "CheckPlacementRequest",
    "InvalidMap",
    "SettingInfo",
    "UploadedSetting",
    "ValidPlacement",
    "ValidSetting",
    "router",
]

router = APIRouter(tags=["settings"], route_class=IdempotentRoute)

SettingId = Annotated[
    str, Path(description="Setting `id` (`set_` and 22 characters) from `POST /v1/settings` or `GET /v1/settings`.")
]
SettingDocument = Annotated[
    dict[str, Any],
    Body(
        description='Setting document with `kind` set to `"setting"`, `schema_version`, optional `engine_version`, '
        "and osrlib's `Setting` in `payload`. Send the whole document, up to `BXAPI_MAX_BODY_BYTES` "
        "(8,388,608 bytes by default)."
    ),
]

_REFEREE = "`referee_required`: Only a referee can manage stored maps. Use a key with the `referee` role."
_NOT_FOUND = "`not_found`: Your client has no setting with this id. Check the ids in `GET /v1/settings`."


class SettingInfo(ApiModel):
    """A hex map's name, dimensions and identifiers, without its contents."""

    id: str | None
    """Server id (`set_` and 22 characters) to pass as `setting_id`. Validation returns `null`."""
    key: str
    """The author's id for the map, from `payload.id`. Several uploads can have the same key."""
    name: str
    """The map's display name, from `payload.name`."""
    width: int
    """Number of columns of hexes, west to east."""
    height: int
    """Number of rows of hexes, north to south."""
    created_at: str | None
    """UTC time of upload in RFC 3339 format, or `null` during validation."""


class _MapWarnings(ApiModel):
    unknown_fields: tuple[UnknownField, ...]
    """The first 100 fields osrlib ignores, in document order. Each `path` starts at the setting's `payload` or
    at the placement. The server cuts each string in a path to 128 characters. Show the author each `location`."""
    unknown_field_count: int
    """Total number of unknown fields, including any beyond the first 100."""


class UploadedSetting(SettingInfo, _MapWarnings):
    """A stored setting's info and the warnings from its upload."""


class ValidSetting(_MapWarnings):
    """A setting ready to upload with `POST /v1/settings`."""

    valid: Literal[True]
    """Always `true`, even if osrlib ignores some fields."""
    setting: SettingInfo
    """The info an upload would return, with `null` for `id` and `created_at`."""


class CheckPlacementRequest(RequestModel):
    """A stored map and the sites to use for one adventure on it."""

    setting_id: str = Field(min_length=1, max_length=128)
    """Server id of the map from `POST /v1/settings` or `GET /v1/settings`."""
    placement: SentPlacement
    """osrlib's `AdventurePlacement` without a document envelope. Set `town` to a town id on the map and
    `dungeons` to the sites of the adventure's entrances, keyed by dungeon id."""


class ValidPlacement(_MapWarnings):
    """An adventure that osrlib accepts on the map, with the review of that combination."""

    valid: Literal[True]
    """Always `true`. Check `unknown_field_count` before you start a session."""
    review: DocumentReview
    """osrlib's review of the adventure on this map. Findings such as a dungeon cut off by water don't change
    `valid`. The summary counts all findings and the list shows the first 100, worst first."""


class InvalidMap(_MapWarnings):
    """Why osrlib refuses a setting document or an adventure on a map."""

    valid: Literal[False]
    """Always `false`. Correct the document or placement before you use it."""
    code: Literal["content_invalid", "version_unsupported"]
    """`version_unsupported` for a schema version newer than the one in `GET /v1/meta`, or `content_invalid`
    for any other refusal, such as a site outside the map."""
    detail: str
    """Reason for the refusal, up to 1,000 characters."""
    errors: list[FieldError]
    """First 20 problems in a document that doesn't fit osrlib's model. Each `loc` starts at `payload`.
    For other refusals this list is empty. Read `detail` for the reason."""
    error_count: int
    """Total number of field errors, including any beyond the first 20. Zero when `errors` is empty."""


def _db(request: Request) -> Database:
    return request.app.state.db


def _preview(setting: Setting) -> SettingInfo:
    return SettingInfo(
        id=None,
        key=setting.id,
        name=setting.name,
        width=setting.region.width,
        height=setting.region.height,
        created_at=None,
    )


def _stored_info(row: SettingRow) -> SettingInfo:
    return SettingInfo(id=row.id, created_at=row.created_at, **row.info)


def _invalid(refusal: Refusal, source: SettingCheck | SentPlacement) -> InvalidMap:
    return InvalidMap(
        valid=False,
        code=refusal.code,
        detail=refusal.detail,
        errors=refusal.errors,
        error_count=refusal.error_count,
        unknown_fields=source.unknown_fields,
        unknown_field_count=source.unknown_field_count,
    )


@router.post(
    "/settings",
    status_code=201,
    summary="Upload a setting",
    response_description="Stored map info with a new `set_` id and warnings about unknown fields.",
    responses=problem_responses(
        {
            403: [_REFEREE],
            409: [
                "`version_unsupported`: The document uses a newer schema version than the server supports. "
                "Export it for the `schema_version` in `GET /v1/meta` or upgrade the server."
            ],
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: The envelope or map fails validation, or the name contains a control character. "
                "Fix the problems in `detail` and `errors`, then check the map with `POST /v1/settings/validate`.",
            ],
        }
    ),
)
@accepts_document
def upload_setting(request: Request, principal: RefereePrincipal, document: SettingDocument) -> UploadedSetting:
    """Use a referee key to validate and store a hex map with towns for one or more adventures.

    Send a setting document as written by osrlib's `save_setting`. The server stores the document as you sent it,
    including fields osrlib ignores. Only the upload response lists warnings about those fields. To change a map,
    upload a new document. Each upload gets a separate `id`, even if the map's `key` stays the same.

    Pass `id` as `setting_id` with a placement to `POST /v1/adventures/{adventure_id}/placement-checks` before
    you start a session or add an adventure to a campaign. To check the map without storing it,
    use `POST /v1/settings/validate`.
    """
    setting = parse_setting(document)
    fields, count = unknown_map_fields(document["payload"], "setting")
    info = _preview(setting).model_dump(exclude_none=True)
    row = _db(request).insert_setting(principal.client, name=setting.name, info=info, document=document)
    return UploadedSetting(**dict(_stored_info(row)), unknown_fields=tuple(fields), unknown_field_count=count)


@router.post(
    "/settings/validate",
    summary="Validate a setting",
    response_description="The map's info or the reasons validation failed, with warnings in either case.",
)
@accepts_document
def validate_setting(document: SettingDocument) -> ValidSetting | InvalidMap:
    """Check a hex map before upload. Either role can check a document without storing it or reading stored maps.

    The server runs the same checks as `POST /v1/settings`, including checks on references that osrlib can load
    in a draft. Read `valid` on the 200 response. If true, a referee can upload the document. Otherwise fix the
    problems in `detail` and `errors`. A schema version newer than the server supports gives `valid: false`
    with `code` set to `version_unsupported`. Check `unknown_fields` either way. The list is empty for an
    unsupported schema version, a malformed envelope or another document kind.
    """
    found = inspect_setting(document)
    if found.refusal is not None:
        return _invalid(found.refusal, found)
    assert found.setting is not None
    return ValidSetting(
        valid=True,
        setting=_preview(found.setting),
        unknown_fields=found.unknown_fields,
        unknown_field_count=found.unknown_field_count,
    )


@router.get(
    "/settings",
    summary="List settings",
    response_description="A page of your client's maps, newest first.",
    responses=problem_responses({403: [_REFEREE]}),
)
def list_settings(request: Request, principal: RefereePrincipal, page: PageQuery) -> Page[SettingInfo]:
    """Use a referee key to list your client's uploaded hex maps, newest first.

    Choose a map by name and dimensions. Use its `id` to read `GET /v1/settings/{setting_id}/document` for
    town ids and terrain. Pass it as `setting_id` to `POST /v1/adventures/{adventure_id}/placement-checks`,
    `POST /v1/sessions`, or `POST /v1/campaigns`.
    """
    rows = _db(request).list_settings(principal.client, limit=page.limit, offset=page.offset)
    return Page(items=[_stored_info(row) for row in rows.items], total=rows.total, limit=page.limit, offset=page.offset)


@router.get(
    "/settings/{setting_id}",
    summary="Get a setting's info",
    response_description="The map's name, dimensions, ids and upload time.",
    responses=problem_responses({403: [_REFEREE], 404: [_NOT_FOUND]}),
)
def get_setting(request: Request, principal: RefereePrincipal, setting_id: SettingId) -> SettingInfo:
    """Use a referee key to look up one map from `GET /v1/settings` without downloading its document.

    The info reflects the map at upload. To check it with the current osrlib, send the document from
    `GET /v1/settings/{setting_id}/document` to `POST /v1/settings/validate`.
    """
    row = _db(request).get_setting(principal.client, setting_id)
    if row is None:
        raise not_found("setting", setting_id)
    return _stored_info(row)


@router.get(
    "/settings/{setting_id}/document",
    summary="Get a setting document",
    response_description="The full setting document as uploaded.",
    responses=problem_responses({403: [_REFEREE], 404: [_NOT_FOUND]}),
)
def get_setting_document(request: Request, principal: RefereePrincipal, setting_id: SettingId) -> dict[str, Any]:
    """Use a referee key to download a map from `GET /v1/settings`, including places the players haven't found.

    The document includes unknown fields and omits any defaults the author left out. Use `payload.towns` and
    `payload.region` to choose a home town and dungeon sites. To save edits, upload a new copy with `POST /v1/settings`.
    """
    document = _db(request).get_setting_document(principal.client, setting_id)
    if document is None:
        raise not_found("setting", setting_id)
    return document


@router.delete(
    "/settings/{setting_id}",
    status_code=204,
    summary="Delete a setting",
    response_description="The server deleted the map. The response has no body.",
    responses=problem_responses({403: [_REFEREE], 404: [_NOT_FOUND]}),
)
def delete_setting(request: Request, principal: RefereePrincipal, setting_id: SettingId) -> Response:
    """Use a referee key to delete a map from `GET /v1/settings` and free its storage.

    Existing sessions, saves, and campaigns have their own copies. New requests for this id get 404 `not_found`,
    including a second delete. Download `GET /v1/settings/{setting_id}/document` first if you need a copy.
    """
    if not _db(request).delete_setting(principal.client, setting_id):
        raise not_found("setting", setting_id)
    return Response(status_code=204)


@router.post(
    "/adventures/{adventure_id}/placement-checks",
    summary="Check an adventure's placement",
    response_description="The review or the reasons the placement failed, with unknown fields in either case.",
    responses=problem_responses(
        {
            403: ["`referee_required`: A check can reveal hidden sites. Use a key with the `referee` role."],
            404: [
                "`not_found`: The adventure or setting isn't available to your client. Check `resource` and `id` "
                "against `GET /v1/adventures` and `GET /v1/settings`."
            ],
            422: [VALIDATION_ERROR + " Use a four-digit string such as `0201` for each hex address."],
        }
    ),
)
@accepts_document
def check_placement(
    request: Request,
    principal: RefereePrincipal,
    adventure_id: AdventureId,
    body: CheckPlacementRequest,
    options: ReviewQuery,
) -> ValidPlacement | InvalidMap:
    """Use a referee key to check an adventure's home town and dungeon sites on a stored hex map.

    Choose an adventure from `GET /v1/adventures` and a map from `GET /v1/settings`. The server checks the pair
    without changing either document. Set `referee` and `combat_mode` to match your ruleset. With `referee=absent`,
    `combat_mode=tactical` lets the quest check account for monsters opening gated dungeon doors. Both combat
    modes use the same checks for sites and routes on the hex map.

    Read `valid` on the 200 response. A site outside the map gives `false` with the reason in `detail`. If either
    stored document uses a schema version newer than the server supports, you get `valid: false` with
    `code` set to `version_unsupported`. A valid placement gets a review, even if the party might miss a dungeon.

    Check `unknown_fields` whether the placement is valid or invalid.
    For example, osrlib ignores `chated: false`, so players could see a hidden site. Fix any unknown fields
    before sending `setting_id` and `placement` to `POST /v1/sessions`. To share the map across adventures,
    send `setting_id` to `POST /v1/campaigns` and `placement` to `POST /v1/campaigns/{campaign_id}/adventures`.
    Both standalone sessions and campaigns reject unknown placement fields.
    """
    sent = body.placement
    found = inspect_placement(
        _db(request), principal, adventure_id=adventure_id, setting_id=body.setting_id, placement=sent.placement
    )
    if found.refusal is not None:
        return _invalid(found.refusal, sent)
    assert found.adventure is not None
    return ValidPlacement(
        valid=True,
        review=run_review(found.adventure, options),
        unknown_fields=sent.unknown_fields,
        unknown_field_count=sent.unknown_field_count,
    )
