"""Settings and placements: loading a map, reading where an adventure is on it, and checking the two together.

A *setting* is osrlib's `Setting`, a hex map with towns. A *placement* is osrlib's `AdventurePlacement`, which says
where an adventure's dungeons and home town are on a setting. A setting comes from the client's stored ones or from an
adventure that includes its own map.

What a placement and a map can test, such as the items a party has, decides what the players see. So only a referee
chooses either one for a party that has a history. A route refuses a placement from a player before it calls anything
here, and [`campaign_setting`][bxapi.maps.campaign_setting] refuses a campaign's map from a player itself.

osrlib ignores a field that its models don't define, so `chated: false` in a placement would leave a hidden dungeon on
the players' map. A request model declares a placement as [`SentPlacement`][bxapi.maps.SentPlacement], which has the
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

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from osrlib.crawl.adventure import (
    Adventure,
    AdventurePlacement,
    Setting,
    UnknownField,
    find_unknown_fields,
    validate_placement,
    validate_setting,
)
from osrlib.errors import ContentValidationError
from osrlib.persistence import load_setting
from pydantic import GetCoreSchemaHandler, ValidationError, ValidatorFunctionWrapHandler
from pydantic_core import CoreSchema, core_schema

from bxapi.adventures import MAX_UNKNOWN_FIELDS, find_adventure
from bxapi.auth import Principal
from bxapi.db import Database
from bxapi.errors import (
    MAX_DETAIL_LENGTH,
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
    "SentPlacement",
    "campaign_setting",
    "find_bundled_setting",
    "find_setting",
    "parse_setting",
    "place_adventure",
    "unknown_map_fields",
]

_MAX_PATH_STEP_LENGTH = 128

_FIELDS_NAMED = 5
"""How many unknown fields the message of a refused placement names. Its `errors` list more."""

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


@dataclass(frozen=True, slots=True)
class SentPlacement:
    """A placement from a request, with the fields that osrlib ignored in it.

    Use it as the type of a field in a request model. The field's schema is osrlib's `AdventurePlacement`, and a value
    that doesn't fit, such as a malformed hex address, gets 422 `validation_error`. An operation that reports unknown
    fields reads them from the object. Every other operation calls [`known`][bxapi.maps.SentPlacement.known], which
    refuses them.
    """

    placement: AdventurePlacement
    """The placement as osrlib reads it, without the unknown fields."""
    unknown_fields: tuple[UnknownField, ...] = ()
    """The first [`MAX_UNKNOWN_FIELDS`][bxapi.adventures.MAX_UNKNOWN_FIELDS] fields that osrlib doesn't define. Each
    path starts at the placement."""
    unknown_field_count: int = 0
    """How many there are, which can exceed the number of `unknown_fields`."""

    def known(self) -> AdventurePlacement:
        """Return the placement if osrlib defines every field in it.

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
        if not self.unknown_field_count:
            return self.placement
        named = [field.location for field in self.unknown_fields[:_FIELDS_NAMED]]
        if self.unknown_field_count > len(named):
            named.append(f"and {self.unknown_field_count - len(named)} more")
        entries = [
            {
                "type": "extra_forbidden",
                "loc": field.path,
                "msg": f"osrlib's {field.model} has no field with this name.",
            }
            for field in self.unknown_fields
        ]
        error = PayloadValidationError(
            "The placement has a field that osrlib doesn't define and would ignore. Correct or remove each one: "
            + ", ".join(named),
            entries,
        )
        error.error_count = self.unknown_field_count
        raise content_invalid(error)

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
    try:
        adventure = find_adventure(db, principal, adventure_id)
    except ContentValidationError as error:
        raise stored_content_error(error, referee=principal.is_referee) from error
    if adventure.setting is None:
        raise invalid("content_invalid", "The adventure has no map. Name an adventure that includes a setting.")
    return adventure.setting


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


def place_adventure(
    adventure: Adventure, setting: Setting, placement: AdventurePlacement, *, referee: bool
) -> Adventure:
    """Check an adventure at a placement on a setting, and return it with the two as its own map.

    The result is what osrlib plays, so pass it to [`run_review`][bxapi.reviews.run_review] to review the adventure on
    the map.

    Args:
        adventure: The adventure, from [`find_adventure`][bxapi.adventures.find_adventure]. It doesn't change.
        setting: The map, from [`find_setting`][bxapi.maps.find_setting]. It replaces a map that the adventure includes.
        placement: Where the adventure is on the map.
        referee: Whether the caller is a referee.

    Returns:
        A copy of the adventure with `setting` and `placement`.

    Raises:
        ApiError: With status 422 and the code `content_invalid`, if osrlib can't play the adventure there, for example
            because a dungeon is off the map or on water. Only a referee's error has osrlib's reason, because it can
            name a hidden dungeon.
    """
    try:
        validate_placement(adventure, setting, placement)
    except ContentValidationError as error:
        raise stored_content_error(error, referee=referee) from error
    return adventure.model_copy(update={"setting": setting, "placement": placement})
