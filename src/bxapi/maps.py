"""Settings and placements: loading a map, reading where an adventure is on it, and checking the two together.

A *setting* is osrlib's `Setting`, a hex map with towns. A *placement* is osrlib's `AdventurePlacement`, which says
where an adventure's dungeons and home town are on a setting. A setting comes from the client's stored ones or from an
adventure that includes its own map.

What a placement and a map can test, such as the items a party has, decides what the players see. So only a referee
chooses either one for a party that has a history. A route refuses a placement from a player before it calls anything
here, and [`campaign_setting`][bxapi.maps.campaign_setting] refuses a campaign's map from a player itself.

osrlib ignores a field that its models don't define, so `chated: false` in a placement would leave a hidden dungeon on
the players' map. A campaign's placement can't change after someone opens the adventure, so nothing puts a placement
with an unknown field into a campaign, wherever the placement came from.

A request model declares a placement as [`SentPlacement`][bxapi.maps.SentPlacement], which has the
unknown fields beside osrlib's model:

```python
from bxapi.maps import SentPlacement
from bxapi.models import RequestModel


class Place(RequestModel):
    placement: SentPlacement


body = Place.model_validate({"placement": {"town": "alder", "dungeons": {"mine": {"at": "0401", "chated": False}}}})
assert body.placement.placement.dungeons["mine"].charted
assert [field.location for field in body.placement.unknown_fields] == ["dungeons.mine.chated"]
```

The module is `maps` because `bxapi.settings` is the server's configuration.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from osrlib.crawl.adventure import (
    Adventure,
    AdventurePlacement,
    Setting,
    UnknownField,
    find_unknown_fields,
    validate_placement,
    validate_setting,
)
from osrlib.errors import ContentValidationError, SaveVersionError
from osrlib.persistence import load_setting
from osrlib.versioning import check_document
from pydantic import GetCoreSchemaHandler, ValidationError, ValidatorFunctionWrapHandler
from pydantic_core import CoreSchema, core_schema

from bxapi.adventures import MAX_UNKNOWN_FIELDS, builtin_adventures, find_adventure
from bxapi.auth import Principal
from bxapi.db import Database
from bxapi.errors import (
    MAX_DETAIL_LENGTH,
    ApiError,
    FieldError,
    PayloadValidationError,
    content_invalid,
    forbidden,
    invalid,
    not_found,
    shorten,
    stored_content_error,
)
from bxapi.models import has_control_character

__all__ = [
    "PlacementCheck",
    "Refusal",
    "SentPlacement",
    "SettingCheck",
    "campaign_setting",
    "find_adventure_and_placement",
    "find_bundled_setting",
    "find_setting",
    "inspect_placement",
    "inspect_setting",
    "parse_setting",
    "require_known_map_fields",
    "unknown_map_fields",
]

_MAX_PATH_STEP_LENGTH = 128

_FIELDS_NAMED = 5
"""How many unknown fields the message of a refused placement names. Its `errors` list more."""

_UNKNOWN_IN_REQUEST = (
    "The placement has fields that osrlib doesn't define and would ignore. Correct or remove each one, and send the "
    "request again."
)

_UNKNOWN_IN_IMPORT = (
    "The campaign's setting or an adventure's placement has fields that osrlib doesn't define and would ignore. "
    "Correct or remove each one in the document, and import it again."
)

_MODELS = {"setting": "Setting", "placement": "AdventurePlacement"}


def unknown_map_fields(
    part: Mapping[str, object], kind: Literal["setting", "placement"]
) -> tuple[list[UnknownField], int]:
    """Return the fields of a setting or a placement that osrlib's models don't define.

    It works as [`unknown_fields`][bxapi.adventures.unknown_fields] does for an adventure: at most
    [`MAX_UNKNOWN_FIELDS`][bxapi.adventures.MAX_UNKNOWN_FIELDS] warnings, in document order, with each string step of a
    path cut to 128 characters.

    Args:
        part: The `payload` of a setting document, or a placement, as decoded JSON.
        kind: Which of the two it is.

    Returns:
        The warnings, whose paths start at `part`, and the total number of unknown fields.

    Examples:
        ```python
        from bxapi.maps import unknown_map_fields

        warnings, count = unknown_map_fields({"town": "alder", "guide_when": []}, "placement")
        assert (warnings[0].location, warnings[0].model, count) == ("guide_when", "AdventurePlacement", 1)
        ```
    """
    # osrlib reads an object whose `kind` is "setting" as a whole document, whatever it's told to look for.
    # Neither model has a field with that name, so report it here and keep it from osrlib.
    found = [UnknownField(path=("kind",), model=_MODELS[kind])] if "kind" in part else []
    found.extend(find_unknown_fields({key: value for key, value in part.items() if key != "kind"}, kind=kind))
    shown = [
        UnknownField(
            path=tuple(shorten(step, _MAX_PATH_STEP_LENGTH) if isinstance(step, str) else step for step in field.path),
            model=field.model,
        )
        for field in found[:MAX_UNKNOWN_FIELDS]
    ]
    return shown, len(found)


def _refuse_unknown(found: Sequence[UnknownField], count: int, detail: str) -> NoReturn:
    named = [field.location for field in found[:_FIELDS_NAMED]]
    if count > len(named):
        named.append(f"and {count - len(named)} more")
    entries = [
        {"type": "extra_forbidden", "loc": field.path, "msg": f"osrlib's {field.model} has no field with this name."}
        for field in found
    ]
    error = PayloadValidationError(f"{detail} The fields: {', '.join(named)}", entries)
    error.error_count = count
    raise content_invalid(error)


@dataclass(frozen=True, slots=True)
class SentPlacement:
    """A placement from a request, with the fields that osrlib ignored in it.

    Use it as the type of a field in a request model. The field's schema is osrlib's `AdventurePlacement`, and a value
    that doesn't fit, such as a malformed hex address, gets 422 `validation_error`. An operation that reports unknown
    fields reads them from the object. Every other operation refuses them with
    [`known`][bxapi.maps.SentPlacement.known], which [`CampaignManager`][bxapi.campaign_manager.CampaignManager] calls
    itself.
    """

    placement: AdventurePlacement
    """The placement as osrlib reads it, without the unknown fields."""
    unknown_fields: tuple[UnknownField, ...] = ()
    """The first [`MAX_UNKNOWN_FIELDS`][bxapi.adventures.MAX_UNKNOWN_FIELDS] fields that osrlib doesn't define. Each
    path starts at the placement."""
    unknown_field_count: int = 0
    """How many there are, which can exceed the number of `unknown_fields`."""

    def known(self, *, detail: str = _UNKNOWN_IN_REQUEST) -> AdventurePlacement:
        """Return the placement if osrlib defines every field in it.

        Args:
            detail: What to tell the caller before the names of the fields, for a placement that didn't come from the
                request itself.

        Returns:
            The placement.

        Raises:
            ApiError: With status 422 and the code `content_invalid`, if the placement has an unknown field. `errors`
                lists the first 20, each with a `loc` that starts at the placement.

        Examples:
            ```python
            from osrlib.crawl.adventure import AdventurePlacement

            from bxapi.maps import SentPlacement

            placement = AdventurePlacement(town="alder")
            assert SentPlacement(placement).known() == placement
            ```
        """
        if self.unknown_field_count:
            _refuse_unknown(self.unknown_fields, self.unknown_field_count, detail)
        return self.placement

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        """Validate a value as osrlib's `AdventurePlacement`, and look for unknown fields in what the caller sent."""
        return core_schema.no_info_wrap_validator_function(cls._read, handler(AdventurePlacement))

    @classmethod
    def _read(cls, value: object, read: ValidatorFunctionWrapHandler) -> SentPlacement:
        if isinstance(value, SentPlacement):
            return value
        placement = read(value)
        fields, count = unknown_map_fields(value, "placement") if isinstance(value, Mapping) else ([], 0)
        return cls(placement, tuple(fields), count)


def parse_setting(document: Mapping[str, object]) -> Setting:
    """Return the setting in a document, after every check that osrlib makes on one.

    osrlib's `load_setting` accepts a draft, so the function also calls `validate_setting`. It refuses a `name` with a
    control character too, because the server lists the name.

    Args:
        document: A setting document, as decoded JSON.

    Returns:
        The setting, ready to put adventures on.

    Raises:
        bxapi.errors.PayloadValidationError: If the payload doesn't fit osrlib's `Setting`. It's a
            `ContentValidationError` that has the problems as a list too.
        osrlib.errors.ContentValidationError: If the envelope is malformed or of another kind, if the map breaks one of
            osrlib's rules, or if the name has a control character. The API sends it as 422 `content_invalid`.
        osrlib.errors.SaveVersionError: If the document is stamped with a schema version newer than the installed osrlib
            reads. The API sends it as 409 `version_unsupported`.
    """
    try:
        setting = load_setting(document)
        validate_setting(setting)
        if has_control_character(setting.name):
            raise ContentValidationError("the setting's name has a control character, like a tab or a newline")
    except ContentValidationError as error:
        # osrlib's messages can repeat parts of the document.
        message = shorten(str(error), MAX_DETAIL_LENGTH)
        if isinstance(error.__cause__, ValidationError):
            raise PayloadValidationError(message, error.__cause__.errors()) from error
        raise ContentValidationError(message) from error
    return setting


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why osrlib refuses a document or a placement, for a response that reports the refusal with status 200."""

    code: Literal["content_invalid", "version_unsupported"]
    """The error code that an operation that needs the content returns for it."""
    detail: str
    """osrlib's reason, at most 1,000 characters."""
    errors: list[FieldError]
    """The first 20 problems in a payload that doesn't fit osrlib's model. Empty for any other refusal."""
    error_count: int
    """How many problems the payload has. 0 when `errors` is empty."""


def _refusal(error: ContentValidationError | SaveVersionError | ApiError) -> Refusal:
    """Return the refusal in an error, or raise the error again if it's about something else, like a missing id."""
    if isinstance(error, SaveVersionError):
        return Refusal("version_unsupported", shorten(str(error), MAX_DETAIL_LENGTH), [], 0)
    refused = content_invalid(error) if isinstance(error, ContentValidationError) else error
    if refused.code != "content_invalid":
        raise refused
    problem = refused.problem()
    return Refusal("content_invalid", problem.detail, problem.errors or [], problem.error_count or 0)


@dataclass(frozen=True, slots=True)
class SettingCheck:
    """What [`inspect_setting`][bxapi.maps.inspect_setting] found. Either `setting` or `refusal` is `None`."""

    setting: Setting | None
    """The setting, if osrlib accepts the document."""
    refusal: Refusal | None
    """Why osrlib refuses the document."""
    unknown_fields: tuple[UnknownField, ...]
    """The first [`MAX_UNKNOWN_FIELDS`][bxapi.adventures.MAX_UNKNOWN_FIELDS] fields that osrlib doesn't define, each
    with a path that starts at the document's `payload`. Empty if the envelope is malformed, is of another kind, or has
    a newer `schema_version`, because the server can't tell which fields the document should define."""
    unknown_field_count: int
    """How many there are, which can exceed the number of `unknown_fields`."""


def inspect_setting(document: Mapping[str, object]) -> SettingCheck:
    """Check a setting document, and report what's wrong with it instead of raising an error.

    It makes the checks of [`parse_setting`][bxapi.maps.parse_setting]. It also looks for unknown fields, in a payload
    that osrlib refuses too.

    Args:
        document: A setting document, as decoded JSON.

    Returns:
        The setting or the refusal, and the unknown fields.

    Examples:
        ```python
        from bxapi.maps import inspect_setting

        document = {"kind": "setting", "schema_version": 6, "payload": {"id": "vale", "climate": "wet"}}
        found = inspect_setting(document)
        assert found.setting is None and found.refusal is not None
        assert found.refusal.code == "content_invalid"
        assert [field.location for field in found.unknown_fields] == ["climate"]
        ```
    """
    try:
        fields, count = unknown_map_fields(check_document(document, "setting"), "setting")
    except (ContentValidationError, SaveVersionError) as error:
        return SettingCheck(None, _refusal(error), (), 0)
    try:
        return SettingCheck(parse_setting(document), None, tuple(fields), count)
    except ContentValidationError as error:
        return SettingCheck(None, _refusal(error), tuple(fields), count)


def find_setting(db: Database, principal: Principal, setting_id: str) -> Setting:
    """Return the stored setting with an id.

    The function parses the stored document again, so the installed osrlib checks a map that was stored under an older
    one.

    Args:
        db: The database.
        principal: The caller, whose client the setting belongs to.
        setting_id: The id from the request.

    Returns:
        The setting.

    Raises:
        ApiError: With status 404 and the code `not_found`, if the client has no setting with the id. With status 422
            and the code `content_invalid`, if the installed osrlib refuses the stored document. Only a referee's error
            has osrlib's reason.
    """
    document = db.get_setting_document(principal.client, setting_id)
    if document is None:
        raise not_found("setting", setting_id)
    try:
        return parse_setting(document)
    except ContentValidationError as error:
        error.add_note(f"setting {setting_id}")
        raise stored_content_error(error, referee=principal.is_referee) from error


def find_bundled_setting(db: Database, principal: Principal, adventure_id: str) -> Setting:
    """Return the setting that a stored or built-in adventure includes.

    Args:
        db: The database.
        principal: The caller, whose client the adventure belongs to.
        adventure_id: The id from the request.

    Returns:
        The setting.

    Raises:
        ApiError: With status 404 and the code `not_found`, if no adventure has the id. With status 422 and the code
            `content_invalid`, if the adventure has no map, or if the installed osrlib refuses the adventure. Only a
            referee's error has osrlib's reason.
    """
    adventure = find_adventure(db, principal, adventure_id)
    if adventure.setting is None:
        raise invalid("content_invalid", "The adventure has no map. Name an adventure that includes a setting.")
    return adventure.setting


def find_adventure_and_placement(
    db: Database, principal: Principal, adventure_id: str
) -> tuple[Adventure, SentPlacement | None]:
    """Return a stored or built-in adventure, and the placement in its document with the fields that osrlib ignored.

    An upload stores a document with unknown fields and reports them, so the placement that an adventure includes can
    have one. Use this function to put an adventure on a campaign's map. To play an adventure in a session of its own,
    call [`find_adventure`][bxapi.adventures.find_adventure], because the upload already reported the fields.

    Args:
        db: The database.
        principal: The caller, whose client the adventure belongs to.
        adventure_id: The id from the request.

    Returns:
        The adventure, and its placement, or `None` if it includes none. The function doesn't refuse unknown fields.

    Raises:
        ApiError: With status 404 and the code `not_found`, if no adventure has the id. With status 422 and the code
            `content_invalid`, if the installed osrlib refuses the adventure. Only a referee's error has osrlib's
            reason.
    """
    adventure = find_adventure(db, principal, adventure_id)
    if adventure.placement is None:
        return adventure, None
    builtin = builtin_adventures().get(adventure_id)
    document = db.get_adventure_document(principal.client, adventure_id) if builtin is None else builtin.document
    if document is None:
        # Another request deleted the adventure after the first read.
        raise not_found("adventure", adventure_id)
    payload: Any = document["payload"]
    fields, count = unknown_map_fields(payload["placement"], "placement")
    return adventure, SentPlacement(adventure.placement, tuple(fields), count)


def require_known_map_fields(document: Mapping[str, object]) -> None:
    """Refuse a campaign document whose setting or placements have a field that osrlib doesn't define.

    An import is the only time that anyone could learn of the field. The upload of a setting or an adventure reports its
    unknown fields, so a campaign that takes its map from a stored one needs no check of the setting.

    Args:
        document: A campaign document that osrlib's `load_campaign` accepts, as decoded JSON.

    Raises:
        ApiError: With status 422 and the code `content_invalid`, if the setting or a placement has an unknown field.
            `errors` lists the first 20, each with a `loc` that starts at the document's `payload`.
    """
    payload: Any = document["payload"]
    found: list[UnknownField] = []
    total = 0

    def look(part: Mapping[str, object] | None, kind: Literal["setting", "placement"], *path: str | int) -> None:
        nonlocal total
        if part is not None:
            fields, count = unknown_map_fields(part, kind)
            found.extend(UnknownField(path=(*path, *field.path), model=field.model) for field in fields)
            total += count

    look(payload.get("setting"), "setting", "setting")
    for index, entry in enumerate(payload["adventures"]):
        look(entry.get("placement"), "placement", "adventures", index, "placement")
    if total:
        _refuse_unknown(found, total, _UNKNOWN_IN_IMPORT)


def campaign_setting(
    db: Database, principal: Principal, *, setting_id: str | None, map_adventure_id: str | None
) -> Setting | None:
    """Return the map for a new campaign, from the two map fields of a request.

    Pass the fields of a [`NewCampaignRequest`][bxapi.campaign_models.NewCampaignRequest], which allows at most one of
    them.

    Args:
        db: The database.
        principal: The caller.
        setting_id: The id of a stored setting, or `None`.
        map_adventure_id: The id of an adventure that includes a map, or `None`.

    Returns:
        The setting, or `None` for a campaign without a map.

    Raises:
        ApiError: With status 403 and the code `referee_required`, if a player sent either field, because a town's text
            on the map can depend on what the party has. Also the errors of [`find_setting`][bxapi.maps.find_setting]
            and [`find_bundled_setting`][bxapi.maps.find_bundled_setting].
    """
    if setting_id is None and map_adventure_id is None:
        return None
    if not principal.is_referee:
        raise forbidden("referee_required", "Only an API key with the referee role can choose a campaign's map.")
    if setting_id is not None:
        return find_setting(db, principal, setting_id)
    assert map_adventure_id is not None
    return find_bundled_setting(db, principal, map_adventure_id)


@dataclass(frozen=True, slots=True)
class PlacementCheck:
    """What [`inspect_placement`][bxapi.maps.inspect_placement] found. Either `adventure` or `refusal` is `None`."""

    adventure: Adventure | None
    """The adventure with the setting and the placement, if osrlib can play it there. Pass it to
    [`run_review`][bxapi.reviews.run_review]."""
    refusal: Refusal | None
    """Why osrlib can't play the adventure there."""


def inspect_placement(
    db: Database, principal: Principal, *, adventure_id: str, setting_id: str, placement: AdventurePlacement
) -> PlacementCheck:
    """Check a stored adventure at a placement on a stored setting, and report what's wrong instead of raising an error.

    osrlib can refuse the stored adventure or the stored setting too, for example after the server's osrlib was
    upgraded. That's a refusal like any other. Only a missing adventure or setting is an error, even when osrlib refuses
    the other one.

    Args:
        db: The database.
        principal: The caller, who has to be a referee, because a refusal can name a hidden dungeon.
        adventure_id: The adventure's id from the request.
        setting_id: The setting's id from the request.
        placement: The `placement` of the request's [`SentPlacement`][bxapi.maps.SentPlacement], which has the unknown
            fields to report beside this result.

    Returns:
        The placed adventure or the refusal.

    Raises:
        ApiError: With status 404 and the code `not_found`, if the client has no such adventure or setting.
    """
    adventure: Adventure | Refusal
    setting: Setting | Refusal
    try:
        adventure = find_adventure(db, principal, adventure_id)
    except (ApiError, SaveVersionError) as error:
        adventure = _refusal(error)
    try:
        setting = find_setting(db, principal, setting_id)
    except (ApiError, SaveVersionError) as error:
        setting = _refusal(error)
    if isinstance(adventure, Refusal):
        return PlacementCheck(None, adventure)
    if isinstance(setting, Refusal):
        return PlacementCheck(None, setting)
    try:
        validate_placement(adventure, setting, placement)
    except ContentValidationError as error:
        return PlacementCheck(None, _refusal(error))
    return PlacementCheck(adventure.model_copy(update={"setting": setting, "placement": placement}), None)
