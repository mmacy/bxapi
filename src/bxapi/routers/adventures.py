"""Stored adventures and the adventures that come with the server."""

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Path, Request, Response
from osrlib.crawl.adventure import (
    Adventure,
    AdventureLength,
    PartySpec,
    UnknownField,
    home_town,
    measure_adventure,
)
from osrlib.errors import ContentValidationError, SaveVersionError

from bxapi.adventures import (
    adventure_document,
    adventure_payload,
    builtin_adventures,
    find_adventure,
    is_builtin,
    load_adventure,
    unknown_fields,
)
from bxapi.auth import CurrentPrincipal, RefereePrincipal
from bxapi.db import AdventureRow, Database
from bxapi.errors import (
    VALIDATION_ERROR,
    FieldError,
    PayloadValidationError,
    forbidden,
    not_found,
    problem_responses,
)
from bxapi.generation import AdventureGenerationFields, generate
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document
from bxapi.models import ApiModel
from bxapi.pagination import Page, PageQuery
from bxapi.reviews import AdventureReview, DocumentReview, ReviewQuery, run_review
from bxapi.seeds import Seed, referee_seed

__all__ = [
    "AdventureInfo",
    "AdventurePreview",
    "CreateGeneratedAdventureRequest",
    "DungeonInfo",
    "InvalidAdventure",
    "TownInfo",
    "UploadedAdventure",
    "ValidAdventure",
    "preview_adventure",
    "router",
]

router = APIRouter(prefix="/adventures", tags=["adventures"], route_class=IdempotentRoute)

AdventureId = Annotated[
    str,
    Path(
        description="Adventure `id`: `builtin-barrow` (or another `builtin-` id) for a built-in adventure, or `adv_` "
        "followed by 22 characters from `POST /v1/adventures` or `GET /v1/adventures`."
    ),
]

_DOCUMENT_BODY = Body(
    description='Adventure document envelope (`kind` set to `"adventure"`, `schema_version`, `engine_version`, and '
    "osrlib's `Adventure` model in `payload`), up to `BXAPI_MAX_BODY_BYTES` (8,388,608 bytes by default). Produced by "
    "[osr-forge](https://github.com/mmacy/osr-forge), [osr-editor](https://github.com/mmacy/osr-editor), or osrlib. "
    "See `adventure` on `GET /v1/sessions/{session_id}/referee-view` (`components.schemas.Adventure` in "
    "`/openapi.json`) for every field of `payload`."
)


_STORED_VERSION_UNSUPPORTED = (
    "`version_unsupported`: The stored adventure uses a newer schema version than `GET /v1/meta` reports. "
    "Choose another adventure or ask the operator to upgrade the server."
)
_NOT_FOUND = (
    "`not_found`: No built-in adventure and no adventure uploaded by your client has this id. "
    "`GET /v1/adventures` lists available ids."
)


class TownInfo(ApiModel):
    """Player-visible summary of an adventure's base town."""

    name: str
    """Town display name."""
    description: str
    """Player-facing town description written by the adventure's author, or `""` when none is set."""


class DungeonInfo(ApiModel):
    """Player-visible summary of one dungeon in an adventure, omitting level counts, maps, and description.

    The player view shows a dungeon's `description` only once the party has entered the dungeon.
    """

    id: str
    """Dungeon identifier within the adventure. Pass as `dungeon_id` in the `enter_dungeon` command
    on `POST /v1/sessions/{session_id}/commands`."""
    name: str
    """Dungeon display name, or `""` when none is set."""


class AdventurePreview(ApiModel):
    """Player-visible summary extracted from an adventure document."""

    name: str
    """Adventure title."""
    description: str
    """Player-facing introduction written by the adventure's author, or `""` when none is set."""
    hooks: list[str]
    """Plot hooks giving the party reasons to undertake the adventure."""
    party: PartySpec | None
    """Recommended character levels and party size as osrlib's `PartySpec`, or `null` when
    unspecified."""
    town: TownInfo
    """Starting town where new sessions of this adventure begin. For an adventure with a map, it's the town of the
    `setting` that the document's `placement` names."""
    dungeons: list[DungeonInfo]
    """Dungeons in the adventure, in document order. For an adventure with a map, the list leaves out
    each one that the party has to find or that a condition hides, so it can be empty. A session's player view can
    show such a dungeon from the start, such as one on the hex where the party starts."""
    size: Literal["small", "medium", "large"]
    """How long the adventure is, from the number of areas in all its dungeons, as osrlib's `measure_adventure`
    measures it: `small` for up to 23 areas, `medium` for 24 to 54, and `large` for 55 or more. Show it to players who
    choose an adventure to fit the time they have. Info leaves out the counts behind it, because the party learns them
    by playing."""
    author: str
    """One line of credit for whoever wrote or produced the adventure, up to 500 characters, or `""` when the document
    gives none."""
    based_on: str
    """One line that says what the adventure is based on, up to 500 characters, or `""` when the document gives
    none."""
    license_notice: str
    """License text or notice that has to travel with the adventure, or `""` when the document gives none. It can have
    line breaks and has no length limit of its own. Show it wherever you show `author`."""
    document_version: str
    """The author's version of the document, such as `"1.2"` or `"2026-12-01"`, up to 500 characters in any form the
    author likes, or `""` when the document gives none. It isn't the envelope's `schema_version` or
    `engine_version`."""
    cover: str
    """File name of the cover picture, relative to the folder of the author's document, such as `"art/cover.png"`, or
    `""` when the adventure has none. The server doesn't store or serve the picture, so your client needs its own copy
    of the file."""


class AdventureInfo(AdventurePreview):
    """Player-visible adventure summary along with storage metadata."""

    id: str | None
    """Adventure identifier (`builtin-` prefix for built-in adventures, or `adv_` followed by 22
    characters for client uploads), or `null` in the response from `POST /v1/adventures/validate`."""
    builtin: bool
    """Whether the adventure ships with the server (`true`) rather than belonging to your client
    (`false`). Built-in adventures cannot be deleted."""
    created_at: str | None
    """UTC timestamp when your client uploaded the adventure (RFC 3339 format, such as
    `"2026-11-20T22:01:05Z"`), or `null` for built-in adventures and validation previews."""


class UploadedAdventure(AdventureInfo):
    """Stored adventure info along with the review, length, and unknown-field warnings of the uploaded document."""

    review: DocumentReview
    """osrlib's review of the adventure, with its findings. A finding isn't a refusal: the server stores the adventure
    whatever the review finds. The server doesn't store the review. `GET /v1/adventures/{adventure_id}/review` runs it
    again, and returns the findings only to a `referee` key."""
    length: AdventureLength
    """osrlib's `AdventureLength`: the `size` that the info has, and the counts of levels, areas, and keyed encounters.
    Show the counts only to the author and the referee. The server doesn't store them, so only this response has
    them."""

    unknown_fields: list[UnknownField]
    """Fields of the document that osrlib's models don't define, as osrlib's `UnknownField`, in document order, at most
    100. A warning isn't a refusal: osrlib ignores the field when it loads the document, so it has no effect in
    play. Each has a `path` that starts at the document's `payload`, the `model` that the object containing the
    field validates as, and the `path` as one string in `location`. The server cuts each string step of a `path` to
    128 characters. The server doesn't store the warnings, so only this response has them."""
    unknown_field_count: int
    """How many unknown fields the document has, which can exceed the 100 entries of `unknown_fields`."""


class ValidAdventure(ApiModel):
    """Validation result when `POST /v1/adventures/validate` accepts an adventure document."""

    valid: Literal[True]
    """Always `true`."""
    adventure: AdventureInfo
    """Player-visible info that `POST /v1/adventures` would return, with `id` and `created_at` set to
    `null`."""
    review: DocumentReview
    """osrlib's review of the adventure, with its findings. A finding isn't a refusal, so a document with findings is
    valid."""
    length: AdventureLength
    """osrlib's `AdventureLength`: the `size` that the info has, and the counts of levels, areas, and keyed encounters.
    Show the counts only to the author and the referee."""
    unknown_fields: list[UnknownField]
    """Fields of the document that osrlib's models don't define, as osrlib's `UnknownField`, in document order, at most
    100. A warning isn't a refusal: osrlib ignores the field when it loads the document, so it has no effect in
    play. Each has a `path` that starts at the document's `payload`, the `model` that the object containing the
    field validates as, and the `path` as one string in `location`. The server cuts each string step of a `path` to
    128 characters."""
    unknown_field_count: int
    """How many unknown fields the document has, which can exceed the 100 entries of `unknown_fields`."""


class InvalidAdventure(ApiModel):
    """Validation result when `POST /v1/adventures/validate` refuses an adventure document."""

    valid: Literal[False]
    """Always `false`."""
    code: Literal["content_invalid", "version_unsupported"]
    """Error code that `POST /v1/adventures` would return for the same document: `content_invalid`
    when the envelope, schema, references, or adventure name fail validation, or
    `version_unsupported` when `schema_version` exceeds the server's `schema_version`."""
    detail: str
    """Human-readable validation error details, at most 1,000 characters."""
    errors: list[FieldError]
    """The first 20 problems in the document's `payload`, when the payload doesn't fit osrlib's `Adventure` schema.
    Each has `loc`, the path to the value from the `payload`, `msg`, and `type`. Show an author this list in place
    of `detail`, which has the same problems as one string. The list is empty for any other refusal, which `detail`
    alone describes: a malformed envelope, a reference to something that doesn't exist, another check that osrlib
    makes on the adventure as a whole, a `name` with a control character, or `version_unsupported`."""
    error_count: int
    """How many problems the `payload` has, which can exceed the 20 entries of `errors`. 0 when `errors` is empty."""
    unknown_fields: list[UnknownField]
    """Fields of the document's `payload` that osrlib's models don't define, as for `ValidAdventure`. The list is
    empty when `code` is `version_unsupported`, or when the envelope is malformed or of another kind, because the
    server can't tell which fields the document should define. The warnings don't explain `detail`: a document can
    have unknown fields and be accepted, and a refused document can have none."""
    unknown_field_count: int
    """How many unknown fields the document has, which can exceed the 100 entries of `unknown_fields`."""


class CreateGeneratedAdventureRequest(AdventureGenerationFields):
    """Name, town, size, and other choices, and an optional referee seed, for generating and storing an adventure."""

    seed: Seed | None = None
    """Referee only. The seed (0 to 2^53 - 1) to generate the adventure from, for a test or a tool that needs a
    known dungeon. Omit it to let the server draw a seed, which it never returns. A player who sends `seed` gets
    403 `referee_required`, because the seed would let the player generate the same map."""


def _db(request: Request) -> Database:
    return request.app.state.db


def preview_adventure(adventure: Adventure) -> AdventurePreview:
    """Return the public description of an adventure, which the server stores as the `info` of an uploaded one.

    Args:
        adventure: The adventure.

    Returns:
        The adventure's name, description, hooks, party, town, dungeon names, size, and credits. For an adventure
        that bundles a setting, the town is the setting's, where the game starts, and the dungeons are the ones on
        the party's first chart.
    """
    town, dungeons = adventure.town, adventure.dungeons
    if adventure.setting is not None and adventure.placement is not None:
        town = home_town(adventure, adventure.setting, adventure.placement)
        sites = adventure.placement.dungeons
        dungeons = tuple(
            dungeon
            for dungeon in dungeons
            if (site := sites.get(dungeon.id)) is not None and site.charted and site.shown_when is None
        )
    return AdventurePreview(
        name=adventure.name,
        description=adventure.description,
        hooks=list(adventure.hooks),
        party=adventure.party,
        town=TownInfo(name=town.name, description=town.description),
        dungeons=[DungeonInfo(id=dungeon.id, name=dungeon.name) for dungeon in dungeons],
        size=measure_adventure(adventure).size,
        author=adventure.author,
        based_on=adventure.based_on,
        license_notice=adventure.license_notice,
        document_version=adventure.document_version,
        cover=adventure.cover,
    )


def _builtin_info(adventure_id: str, adventure: Adventure) -> AdventureInfo:
    return AdventureInfo(**dict(preview_adventure(adventure)), id=adventure_id, builtin=True, created_at=None)


def _stored_info(row: AdventureRow) -> AdventureInfo:
    preview = AdventurePreview.model_validate(row.info)
    return AdventureInfo(**dict(preview), id=row.id, builtin=False, created_at=row.created_at)


@router.post(
    "",
    status_code=201,
    summary="Upload an adventure",
    response_description="Stored adventure info with its newly assigned `adv_` id, and the document's review, length, "
    "and unknown-field warnings.",
    responses=problem_responses(
        {
            409: [
                "`version_unsupported`: The document's `schema_version` exceeds the `schema_version` that "
                "`GET /v1/meta` reports."
            ],
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib refuses the document: the envelope is malformed, `payload` fails osrlib's "
                "`Adventure` schema, a monster, item, area, or quest reference is unknown, a gameplay constraint "
                "fails (such as a treasure type letter outside `A` to `V`), a monster ability or spell effect param "
                'is one that play can\'t use (such as a `breath_weapon` `damage` of `"lots"` or a flag of `"yes"`), '
                "a number is past its limit (such as a trap's `fall_feet` above 9,999), two presentations of one "
                "value disagree (such as a monster's `ac` and `ac_ascending` that don't add up to 19), a "
                "`breath_weapon` covers nobody (such as a `length_feet` of 0), an id is longer than 200 characters, or "
                "the adventure's `name` contains a control character. Check `detail` and fix the document. When "
                "`payload` fails the schema, `errors` lists the first 20 problems, each with a `loc` that starts "
                "at `payload`, and `error_count` is how many there are.",
            ],
        }
    ),
)
@accepts_document
def upload_adventure(
    request: Request,
    principal: CurrentPrincipal,
    options: ReviewQuery,
    document: Annotated[dict[str, Any], _DOCUMENT_BODY],
) -> UploadedAdventure:
    """Validate an adventure document with osrlib, store it as uploaded, and return its player-safe info.

    Pass the returned `id` as `adventure_id` to `POST /v1/sessions` to start a game. The request body may be up to
    `BXAPI_MAX_BODY_BYTES` (8,388,608 bytes by default). Because the server runs every osrlib adventure check before
    storing, any uploaded adventure is ready to play on the current osrlib version. To check a document without
    storing it, call `POST /v1/adventures/validate` instead.

    osrlib ignores a field of the document that its models don't define, such as `target` where a trap's field is
    `affects`, so the field loads without an error and has no effect in play. The response lists each one in
    `unknown_fields`, with a `path` that starts at the document's `payload`, so you can show the author what the
    document has that osrlib ignores. `unknown_fields` has at most 100 entries, and `unknown_field_count` is the
    total. A warning never makes the server refuse the document, and the server stores the document as uploaded,
    unknown fields included. The server doesn't store the warnings, so `GET /v1/adventures/{adventure_id}` and
    `GET /v1/adventures` don't return them, and the response to this request is the only place to read them.

    The server also runs osrlib's review, which finds problems that don't stop an adventure from loading, such as a last
    quest that nobody can complete or a flag that nothing sets. Send `referee` and `combat_mode` with the values of the
    ruleset you'll play with, because they're the only options that the review reads. `review.findings` has at most 100
    problems, the worst first, each with a `message` to show the author, and `review.summary` counts every problem.
    `length` has the adventure's size and counts. Any role gets both, because the caller sent the document. A finding
    never makes the server refuse the document. To run the review again later, call
    `GET /v1/adventures/{adventure_id}/review`. The review takes about 25 milliseconds for a generated adventure of 75
    areas. osrlib limits its search, which can take about two seconds in the worst case.

    Uploading the same document twice creates two independent records with distinct `adv_` ids. To replace an
    adventure, upload the new version and delete the old one with `DELETE /v1/adventures/{adventure_id}`.
    """
    payload = adventure_payload(document)
    adventure = load_adventure(payload)
    preview = preview_adventure(adventure)
    review = run_review(adventure, options)
    row = _db(request).insert_adventure(
        principal.client, name=adventure.name, info=preview.model_dump(mode="json"), document=document
    )
    warnings, count = unknown_fields(payload)
    return UploadedAdventure(
        **dict(_stored_info(row)),
        review=review,
        length=measure_adventure(adventure),
        unknown_fields=warnings,
        unknown_field_count=count,
    )


def _refused(
    code: Literal["content_invalid", "version_unsupported"],
    error: Exception,
    *,
    errors: Sequence[FieldError] = (),
    error_count: int = 0,
    warnings: Sequence[UnknownField] = (),
    count: int = 0,
) -> InvalidAdventure:
    return InvalidAdventure(
        valid=False,
        code=code,
        detail=str(error),
        errors=list(errors),
        error_count=error_count,
        unknown_fields=list(warnings),
        unknown_field_count=count,
    )


@router.post(
    "/validate",
    summary="Check an adventure document without storing it",
    response_description="`valid` with the adventure's info, review, and length when accepted, or the failure `code` "
    "and `detail`, and the document's unknown-field warnings in either case.",
)
@accepts_document
def validate_adventure(
    options: ReviewQuery, document: Annotated[dict[str, Any], _DOCUMENT_BODY]
) -> ValidAdventure | InvalidAdventure:
    """Run every check of `POST /v1/adventures` on an adventure document without storing anything.

    Use this endpoint in an editor or CI pipeline before calling `POST /v1/adventures`. Always returns HTTP 200 for a
    syntactically valid JSON object (up to `BXAPI_MAX_BODY_BYTES`): when accepted, `valid` is `true` and `adventure`
    contains the player-safe preview with `id` and `created_at` set to `null`. When refused, `valid` is `false`,
    `code` matches the error code `POST /v1/adventures` would return (`content_invalid` or `version_unsupported`),
    and `detail` explains what failed. When the document's `payload` doesn't fit osrlib's `Adventure` schema,
    `errors` lists the first 20 problems, each with `loc`, the path to the value from the `payload`, and
    `error_count` is how many there are. pydantic reports a list as too short when it refuses every item of the
    list. The server leaves that problem out, because the items' problems are in the list.

    Both results list the document's unknown fields in `unknown_fields`. osrlib ignores a field that its models don't
    define, such as `target` where a trap's field is `affects`, so the field loads without an error and has no effect
    in play. Show each warning to the author, with its `location`. A `path` starts at the document's `payload`.
    `unknown_fields` has at most 100 entries, each string step of a `path` is cut to 128 characters, and
    `unknown_field_count` is the total. A warning never changes `valid` and never changes the status. A document
    with warnings is accepted when it has no other problem, and a refused document can have warnings too. The lists
    are empty when the envelope is malformed or of another kind, and when `schema_version` is newer than the
    server's, because the server can't tell which fields the document should define.

    An accepted document also gets osrlib's review, which finds problems that don't stop an adventure from loading, such
    as a last quest that nobody can complete or a flag that nothing sets. Send `referee` and `combat_mode` with the
    values of the ruleset you'll play with, because they're the only options that the review reads. `review.findings`
    has at most 100 problems, the worst first, each with a `message` to show the author, and `review.summary` counts
    every problem. `length` has the adventure's size and counts. Any role gets both, because the caller sent the
    document. A finding never changes `valid`, so a CI pipeline that wants an adventure with no findings also checks
    that `review.findings` is empty. A refused document has no `review` and no `length`. The review takes about 25
    milliseconds for a generated adventure of 75 areas. osrlib limits its search, which can take about two seconds in
    the worst case.
    """
    try:
        payload = adventure_payload(document)
    except ContentValidationError as error:
        return _refused("content_invalid", error)
    except SaveVersionError as error:
        return _refused("version_unsupported", error)
    warnings, count = unknown_fields(payload)
    try:
        adventure = load_adventure(payload)
    except PayloadValidationError as error:
        return _refused(
            "content_invalid", error, errors=error.errors, error_count=error.error_count, warnings=warnings, count=count
        )
    except ContentValidationError as error:
        return _refused("content_invalid", error, warnings=warnings, count=count)
    info = AdventureInfo(**dict(preview_adventure(adventure)), id=None, builtin=False, created_at=None)
    return ValidAdventure(
        valid=True,
        adventure=info,
        review=run_review(adventure, options),
        length=measure_adventure(adventure),
        unknown_fields=warnings,
        unknown_field_count=count,
    )


@router.post(
    "/generate",
    status_code=201,
    summary="Generate an adventure and store it",
    response_description="Stored adventure info with its newly assigned `adv_` id.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: A player sent `seed`. Leave `seed` out, or send the request with a `referee` key."
            ],
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib refuses the arguments: `setting` or an id in `trap_examples` isn't in "
                '`GET /v1/rules/tables/dungeon-design`, `trap_examples` allows only `"slide"`, which the bottom level '
                "has no level below for, or `town.travel_turns` names a dungeon other than `dungeon_id`. `detail` is "
                "osrlib's reason. Fix the request.",
            ],
        }
    ),
)
def create_generated_adventure(
    request: Request, principal: CurrentPrincipal, body: CreateGeneratedAdventureRequest
) -> AdventureInfo:
    """Generate a stocked adventure with osrlib's `generate_adventure`, store it, and return its player-safe info.

    The body takes the same choices as `POST /v1/generate/adventure`, and osrlib generates the same kind of
    adventure. The server stores the adventure document as `POST /v1/adventures` stores an upload, and returns only
    the information a player may read, so no caller sees the map. Pass the returned `id` as `adventure_id` to
    `POST /v1/sessions` to start a game, and send `enter_dungeon` with the `dungeon_id` you chose (`"dungeon"` by
    default). A referee can read the whole document with `GET /v1/adventures/{adventure_id}/document`.

    The stored adventure is like an upload in every way: `GET /v1/adventures` lists it, its document counts toward
    your client's storage, and `DELETE /v1/adventures/{adventure_id}` deletes it. A session embeds a copy of its
    adventure, so you can delete the adventure once the session has started. The server doesn't store osrlib's
    report of the dice, the `setting`, `levels`, `hidden_room_ids`, and `lair_room_ids` that
    `POST /v1/generate/adventure` returns.

    A client whose storage is full gets 507 `storage_full` before the server generates anything. A `"large"`
    adventure takes about 0.1 seconds and stores about 130 kB, and a `"small"` one about 15 milliseconds and 20 kB.
    """
    seed = referee_seed(body.seed, principal)
    db = _db(request)
    db.require_room(principal.client)
    adventure = generate(body, seed).adventure
    row = db.insert_adventure(
        principal.client,
        name=adventure.name,
        info=preview_adventure(adventure).model_dump(mode="json"),
        document=adventure_document(adventure),
    )
    return _stored_info(row)


@router.get("", summary="List the adventures", response_description="A page of adventure info.")
def list_adventures(request: Request, principal: CurrentPrincipal, page: PageQuery) -> Page[AdventureInfo]:
    """Return playable adventures: built-in adventures in id order first, then your client's uploads newest first.

    Display the returned `AdventureInfo` entries in an adventure picker and pass the chosen `id` as `adventure_id` to
    `POST /v1/sessions`. `total`, `limit`, and `offset` paginate across built-in and uploaded adventures as one
    combined list. Every server includes `builtin-barrow`.
    """
    builtins = [
        _builtin_info(adventure_id, builtin.adventure) for adventure_id, builtin in builtin_adventures().items()
    ]
    items = builtins[page.offset : page.offset + page.limit]
    stored = _db(request).list_adventures(
        principal.client, limit=page.limit - len(items), offset=max(0, page.offset - len(builtins))
    )
    items += [_stored_info(row) for row in stored.items]
    return Page(items=items, total=len(builtins) + stored.total, limit=page.limit, offset=page.offset)


@router.get(
    "/{adventure_id}",
    summary="Get an adventure's info",
    response_description="Player-visible adventure info.",
    responses=problem_responses({404: [_NOT_FOUND]}),
)
def get_adventure(request: Request, principal: CurrentPrincipal, adventure_id: AdventureId) -> AdventureInfo:
    """Return player-safe info for one built-in or uploaded adventure before play.

    Includes `name`, `description`, `hooks`, recommended `party`, `town`, dungeon `id` and `name` entries, the
    adventure's `size`, and the author's credit, license notice, version, and cover file name, while omitting maps,
    keyed rooms, monsters, treasure, triggers, and quests. To learn whether the adventure plays with no referee, call
    `GET /v1/adventures/{adventure_id}/review`. Pass `id` as `adventure_id` to
    `POST /v1/sessions` to start a game, or call `GET /v1/adventures/{adventure_id}/document` with a `referee` key to
    read the full document.
    """
    builtin = builtin_adventures().get(adventure_id)
    if builtin is not None:
        return _builtin_info(adventure_id, builtin.adventure)
    row = None if is_builtin(adventure_id) else _db(request).get_adventure(principal.client, adventure_id)
    if row is None:
        raise not_found("adventure", adventure_id)
    return _stored_info(row)


@router.get(
    "/{adventure_id}/document",
    summary="Get an adventure document",
    response_description="Full adventure document envelope.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may read an adventure document. Send an API key with the "
                "`referee` role."
            ],
            404: [_NOT_FOUND],
        }
    ),
)
def get_adventure_document(request: Request, principal: RefereePrincipal, adventure_id: AdventureId) -> dict[str, Any]:
    """Requires a `referee` API key. Return the complete adventure document as uploaded.

    Exposes dungeon maps, keyed monsters, treasure, triggers, quests, and the text the author wrote for the referee
    alone (`referee_notes`, `referee_sections`, `roster`, and each level's `guidance`), so players receive 403
    `referee_required` (use `GET /v1/adventures/{adventure_id}` for player-safe info). Returns uploaded documents
    verbatim, including any unknown fields osrlib ignores, and also exports built-in adventures such as
    `builtin-barrow` so you can inspect or adapt them in an editor and re-upload via `POST /v1/adventures`.

    A document as uploaded has only the fields its author wrote, so a field that osrlib fills with a default can be
    missing, like a level's `name` or a wandering table's `dice`. To read the adventure with every field, call
    `GET /v1/adventures/{adventure_id}/parsed`.
    """
    builtin = builtin_adventures().get(adventure_id)
    if builtin is not None:
        return dict(builtin.document)
    document = None if is_builtin(adventure_id) else _db(request).get_adventure_document(principal.client, adventure_id)
    if document is None:
        raise not_found("adventure", adventure_id)
    return document


@router.get(
    "/{adventure_id}/parsed",
    summary="Get an adventure as osrlib reads it",
    response_description="osrlib's `Adventure`, with every field.",
    responses=problem_responses(
        {
            403: [
                "`referee_required`: Only a referee may read a whole adventure. Send an API key with the `referee` "
                "role."
            ],
            404: [_NOT_FOUND],
            409: [_STORED_VERSION_UNSUPPORTED],
            422: [
                "`content_invalid`: The server's osrlib refuses the stored document, which an older osrlib version "
                "accepted. `detail` has osrlib's reason, and `errors` lists the problems when the document's "
                "`payload` no longer fits osrlib's `Adventure` schema. Read the document with "
                "`GET /v1/adventures/{adventure_id}/document`, fix it, upload it with `POST /v1/adventures`, and "
                "delete this adventure."
            ],
        }
    ),
)
def get_parsed_adventure(request: Request, principal: RefereePrincipal, adventure_id: AdventureId) -> Adventure:
    """Requires a `referee` API key. Return the adventure as the server's osrlib parses it, as osrlib's `Adventure`.

    The response has every field of the model. Where the document leaves a field out, the response has the default
    that osrlib plays the adventure with, like `""` for a level's `name`, `[]` for `referee_sections`, and `"1d20"`
    for a wandering table's `dice`. It has no envelope and none of the unknown fields that osrlib ignores. You can
    use the same code to display `adventure` from `GET /v1/sessions/{session_id}/referee-view` during play.
    The session can have a different map and placement.

    Read `wins_on` on a concluding quest to check when the party wins. For schema version 5 and earlier,
    osrlib sets it to `"completion"` even if the document says otherwise. In schemas 6 and 7 it defaults to `"return"`.
    Set it explicitly before you upgrade an older adventure if you want to keep its ending.

    Like the document, the response exposes dungeon maps, keyed monsters, treasure, triggers, quests, and the text
    the author wrote for the referee alone, so players receive 403 `referee_required` (use
    `GET /v1/adventures/{adventure_id}` for player-safe info). To edit an adventure and upload it again, read
    `GET /v1/adventures/{adventure_id}/document` instead, which returns the document as uploaded.

    The server parses the stored document on each request, as `POST /v1/sessions` does, so the response follows the
    server's osrlib and not the version that the document's `engine_version` names.
    """
    return find_adventure(_db(request), principal, adventure_id)


@router.get(
    "/{adventure_id}/review",
    summary="Review an adventure",
    response_description="The number of findings of each severity, and for a referee, the findings.",
    responses=problem_responses(
        {
            404: [_NOT_FOUND],
            409: [_STORED_VERSION_UNSUPPORTED],
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: The server's osrlib refuses the stored document, which an older osrlib version "
                "accepted. For a `referee` key, `detail` has osrlib's reason, and `errors` lists the problems when the "
                "document's `payload` no longer fits osrlib's `Adventure` schema. For a `player` key, `detail` says "
                "only that osrlib refuses the document, because the reason can name parts of the adventure that the "
                "players haven't seen. Upload a fixed document with `POST /v1/adventures`, and delete this adventure.",
            ],
        }
    ),
)
def review_adventure(
    request: Request, principal: CurrentPrincipal, adventure_id: AdventureId, options: ReviewQuery
) -> AdventureReview:
    """Review a built-in or stored adventure with osrlib, and return how many problems it has of each severity.

    Call it before you start a session, to warn the players about an adventure that can't be finished or that needs a
    referee the game doesn't have. The review finds problems that don't stop an adventure from loading, such as a last
    quest that nobody can complete, a flag that nothing sets, or text that only a referee would read. Send `referee`
    and `combat_mode` with the values of the `ruleset` you'll pass to `POST /v1/sessions`, because they're the only
    options that the review reads. Only the quest check with `referee=absent` uses `combat_mode`. In a tactical
    game it allows for monsters opening gated dungeon doors. Combat on hexes doesn't change the map checks.
    With `referee=absent`, the adventure plays with no referee when `unfinishable`,
    `not_checked`, and `needs_referee` are all 0 in `summary`.

    Any role gets `summary`, which has only counts. A `referee` key also gets `findings`, each with osrlib's
    `ReviewFinding` and a `message` to show the author. The response to a `player` key leaves `findings` out, because a
    finding describes parts of the adventure that the players haven't seen. `findings` has at most 100 entries, the
    worst first, and `summary` counts every finding. To review a document that you have, with its findings for any role,
    call `POST /v1/adventures/validate`.

    The server runs the review on each request and stores nothing. It takes about 25 milliseconds for a generated
    adventure of 75 areas. osrlib limits its search, which can take about two seconds in the worst case. An adventure
    that reaches the limit before osrlib can tell whether it can be finished has 1 in `not_checked`.
    """
    adventure = find_adventure(_db(request), principal, adventure_id)
    review = run_review(adventure, options)
    return AdventureReview(
        referee=review.referee,
        combat_mode=review.combat_mode,
        summary=review.summary,
        findings=review.findings if principal.is_referee else None,
    )


@router.delete(
    "/{adventure_id}",
    status_code=204,
    summary="Delete a stored adventure",
    response_description="The server deleted the adventure. The response has no body.",
    responses=problem_responses(
        {
            403: ["`adventure_read_only`: Built-in adventures ship with the server and cannot be deleted."],
            404: ["`not_found`: Your client has no uploaded adventure with this id."],
        }
    ),
)
def delete_adventure(request: Request, principal: CurrentPrincipal, adventure_id: AdventureId) -> Response:
    """Delete an adventure uploaded by your client and reclaim its bytes in your storage quota (`GET /v1/meta`).

    Sessions already started from this adventure embed a copy and continue unaffected. Attempting to delete a
    built-in adventure such as `builtin-barrow` fails with 403 `adventure_read_only`, and repeating a completed
    delete returns 404 `not_found`.
    """
    if adventure_id in builtin_adventures():
        raise forbidden("adventure_read_only", f"The adventure {adventure_id!r} comes with the server.")
    if is_builtin(adventure_id) or not _db(request).delete_adventure(principal.client, adventure_id):
        raise not_found("adventure", adventure_id)
    return Response(status_code=204)
