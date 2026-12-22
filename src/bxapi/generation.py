"""Dungeon and adventure generation: the server's limits and the request fields that two routes share.

osrlib's generators lay out dungeon levels, stock their rooms, and build whole adventures from a
seed. `POST /v1/generate/level`, `POST /v1/generate/dungeon`, `POST /v1/generate/stocked-level`,
and `POST /v1/generate/adventure` return what osrlib generates without storing it, and
`POST /v1/adventures/generate` stores the adventure it generates.

The limits in this module are the server's, not rules of the game. Each one bounds the time the
server spends on one request and the size of its response. A request over a limit gets 422
`validation_error`.

[`AdventureGenerationFields`][bxapi.generation.AdventureGenerationFields] is the request body that
both adventure routes extend, and
[`generate`][bxapi.generation.generate] calls osrlib's `generate_adventure` with it.
"""

from typing import Annotated, Literal, LiteralString

from osrlib.core.treasure import StockingTable
from osrlib.crawl.adventure import TownSpec
from osrlib.crawl.generation import GeneratedAdventure, LayoutSettings
from osrlib.crawl.generation import generate_adventure as osr_generate_adventure
from osrlib.errors import ContentValidationError
from pydantic import Field
from pydantic_core import PydanticCustomError

from bxapi.errors import invalid
from bxapi.models import NameText, RequestModel

__all__ = [
    "MAX_DUNGEON_LEVELS",
    "MAX_DUNGEON_ROOMS",
    "MAX_LAYOUT_CELLS",
    "MAX_LAYOUT_ROOMS",
    "MAX_STOCKED_AREAS",
    "MAX_TOP_LEVEL",
    "AdventureGenerationFields",
    "TrapExamples",
    "check_layout",
    "generate",
    "server_limit",
]

MAX_TOP_LEVEL = 100
"""The highest number of a generated dungeon's top level, and of a generated level."""

MAX_LAYOUT_CELLS = 4096
"""The most cells (`width * height`) of each generated level: 64 by 64."""

MAX_LAYOUT_ROOMS = 64
"""The most rooms (`room_count`) of each generated level."""

MAX_DUNGEON_LEVELS = 10
"""The most levels of a dungeon from `POST /v1/generate/dungeon`."""

MAX_DUNGEON_ROOMS = 75
"""The most rooms (`levels * room_count`) of a dungeon from `POST /v1/generate/dungeon`. It's the 75
rooms of a `"large"` adventure: 3 levels of 25 rooms."""

MAX_STOCKED_AREAS = 300
"""The most areas of a level that `POST /v1/generate/stocked-level` stocks."""

TrapExamples = Annotated[list[Annotated[str, Field(max_length=64)]], Field(min_length=1, max_length=6)]
"""The type of a list of example room trap ids: 1 to 6 ids of at most 64 characters each."""


def server_limit(template: LiteralString, **context: object) -> PydanticCustomError:
    """Return the pydantic error for a request over one of the server's limits.

    Raise it from a model validator. The server sends it as 422 `validation_error`, with the
    error type `server_limit`.

    Args:
        template: What exceeds the limit, and the limit, with a `{name}` placeholder for each
            value in `context`.
        **context: The values of the placeholders.

    Returns:
        The error.

    Examples:
        ```python
        from bxapi.generation import server_limit

        error = server_limit("The level has {areas} areas, and the limit is {limit}.", areas=301, limit=300)
        assert error.type == "server_limit"
        assert error.message() == "The level has 301 areas, and the limit is 300."
        ```
    """
    return PydanticCustomError("server_limit", template, context)


def check_layout(layout: LayoutSettings) -> None:
    """Refuse layout settings that exceed the server's limits for one level.

    Args:
        layout: osrlib's settings for each level.

    Raises:
        pydantic_core.PydanticCustomError: With the type `server_limit`, if the level has more than
            [`MAX_LAYOUT_CELLS`][bxapi.generation.MAX_LAYOUT_CELLS] cells or more than
            [`MAX_LAYOUT_ROOMS`][bxapi.generation.MAX_LAYOUT_ROOMS] rooms.

    Examples:
        ```python
        import pytest
        from osrlib.crawl.generation import LayoutSettings
        from pydantic_core import PydanticCustomError

        from bxapi.generation import check_layout

        check_layout(LayoutSettings(width=64, height=64, room_count=64))
        with pytest.raises(PydanticCustomError):
            check_layout(LayoutSettings(width=65, height=64, room_count=13))
        ```
    """
    cells = layout.width * layout.height
    if cells > MAX_LAYOUT_CELLS:
        raise server_limit(
            "The layout has {cells} cells (width times height), and the server's limit is {limit}.",
            cells=f"{cells:,}",
            limit=f"{MAX_LAYOUT_CELLS:,}",
        )
    if layout.room_count > MAX_LAYOUT_ROOMS:
        raise server_limit(
            "The layout has {rooms} rooms, and the server's limit is {limit} for each level.",
            rooms=layout.room_count,
            limit=MAX_LAYOUT_ROOMS,
        )


class AdventureGenerationFields(RequestModel):
    """The choices for a generated adventure, which osrlib's `generate_adventure` takes."""

    name: NameText = Field(min_length=1, max_length=200, examples=["The Sunken Vault"])
    """The adventure's name, which is also the dungeon's name: 1 to 200 characters with no control character."""
    town: TownSpec
    """The base town, as osrlib's `TownSpec`, where a session on the adventure starts. Its `travel_turns` can name
    `dungeon_id` and no other dungeon. Leave `travel_turns` empty for a dungeon the party reaches with no travel
    time."""
    size: Literal["small", "medium", "large"] = "small"
    """`"small"` (the default) is 1 level of 13 rooms on a 30 by 30 grid, `"medium"` is 2 levels of 17 rooms on 32
    by 32, and `"large"` is 3 levels of 25 rooms on 40 by 40. `GET /v1/generate/adventure-sizes` returns these numbers
    as data."""
    top_level: int = Field(default=1, ge=1, le=MAX_TOP_LEVEL)
    """The number of the dungeon's top level, from 1 to 100. The levels below it are numbered on from it. A level's
    number picks its encounter table and its unguarded treasure, and the adventure's `party` is the range of level
    numbers, so pass a higher number for a party of higher-level characters. Defaults to 1."""
    setting: str | None = Field(default=None, max_length=64)
    """The `id` of a row of `settings` in `GET /v1/rules/tables/dungeon-design`, such as `"temple"`, or `null` (the
    default) to let osrlib roll one. The setting changes nothing in the adventure. The response's `setting` reports
    it for your own descriptions."""
    dungeon_id: NameText = Field(default="dungeon", min_length=1, max_length=64)
    """The dungeon's id, 1 to 64 characters with no control character. Send it as `dungeon_id` in the
    `enter_dungeon` command. osrlib accepts any id, and the server refuses a control character because a session's
    views show the id. Defaults to `"dungeon"`."""
    contents_table: StockingTable | None = None
    """A room-contents table to roll each room on in place of the SRD's, as osrlib's `StockingTable`, such as one
    with more monster rooms. Its rows cover the d6 from 1 to 6. `null` (the default) uses the SRD's table, which
    `GET /v1/rules/tables/treasure` returns as `stocking`."""
    trap_examples: TrapExamples | None = None
    """The ids of the example room traps a trap room can get, from `room_traps` in
    `GET /v1/rules/tables/dungeon-design`: 1 to 6 ids. Leave out an example you don't want, such as `"gas"`, which
    is save or die for the whole party. A list that allows only `"slide"` gets 422 `content_invalid`, because the
    bottom level has no level below for a slide. `null` (the default) allows all six."""
    lairs: bool = True
    """Whether each level gets a lair: a room of monsters with their lair treasure, in the level's highest-numbered
    room that isn't hidden. Defaults to `true`."""


def generate(fields: AdventureGenerationFields, seed: int) -> GeneratedAdventure:
    """Call osrlib's `generate_adventure` with a request's fields and a seed.

    Args:
        fields: The request.
        seed: The seed, from 0 to 2^53 - 1.

    Returns:
        osrlib's generated adventure and its report of what the dice gave each level.

    Raises:
        ApiError: With status 422 and the code `content_invalid`, when osrlib refuses an
            argument: an unknown `setting` or trap example id, a list of trap examples that
            allows only the slide, or a town whose `travel_turns` names another dungeon.
        RuntimeError: When the adventure osrlib generates fails osrlib's own validation, which
            is a defect in osrlib. The server sends it as 500 `internal_error`.

    Examples:
        ```python
        from osrlib.crawl.adventure import TownSpec

        from bxapi.generation import AdventureGenerationFields, generate

        fields = AdventureGenerationFields(name="The Barrow", town=TownSpec(name="Hollin"))
        generated = generate(fields, 2026)
        assert len(generated.adventure.dungeons[0].levels[0].areas) == 13
        ```
    """
    try:
        return osr_generate_adventure(
            name=fields.name,
            town=fields.town,
            seed=seed,
            size=fields.size,
            top_level=fields.top_level,
            setting=fields.setting,
            dungeon_id=fields.dungeon_id,
            contents_table=fields.contents_table,
            trap_examples=tuple(fields.trap_examples) if fields.trap_examples is not None else None,
            lairs=fields.lairs,
        )
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    except ContentValidationError as error:
        # osrlib validates the adventure before it returns it, so a failure here is osrlib's defect, not the caller's.
        raise RuntimeError("osrlib generated an adventure that fails its own validation") from error
