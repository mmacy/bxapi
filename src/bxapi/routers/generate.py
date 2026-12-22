"""Treasure, NPC parties, rooms, monsters, dungeon maps, and adventures generated without a game."""

from typing import Literal, Self

from fastapi import APIRouter
from osrlib.core import monsters as osr_monsters
from osrlib.core import npc as osr_npc
from osrlib.core import treasure as osr_treasure
from osrlib.core.dungeon_design import DungeonSettingRow
from osrlib.core.items import GeneratedTreasure
from osrlib.core.rng import RngStream, RngStreams, StreamName
from osrlib.core.tables import EncounterTable
from osrlib.core.treasure import StockingTable
from osrlib.crawl import generation as osr_generation
from osrlib.crawl import stocking as osr_stocking
from osrlib.crawl.dungeon import LevelSpec
from osrlib.crawl.generation import AdventureSize
from osrlib.data import load_monsters, load_treasure_tables
from pydantic import Field, model_validator

from bxapi.adventures import AdventureDocument, adventure_document_model
from bxapi.errors import VALIDATION_ERROR, invalid, problem_responses
from bxapi.generation import (
    MAX_DUNGEON_LEVELS,
    MAX_DUNGEON_ROOMS,
    MAX_STOCKED_AREAS,
    MAX_TOP_LEVEL,
    AdventureGenerationFields,
    TrapExamples,
    check_layout,
    generate,
    server_limit,
)
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document
from bxapi.licensing import LINKS_LICENSE
from bxapi.models import ApiModel, NameText, RequestModel
from bxapi.pagination import Page, PageQuery, paginate
from bxapi.seeds import Seed, seed_or_draw

__all__ = [
    "DungeonRequest",
    "DungeonResponse",
    "GenerateAdventureRequest",
    "GeneratedAdventureResponse",
    "LevelRequest",
    "LevelResponse",
    "MonstersRequest",
    "MonstersResponse",
    "NpcPartyRequest",
    "NpcPartyResponse",
    "RoomRequest",
    "RoomResponse",
    "StockedLevelRequest",
    "StockedLevelResponse",
    "TreasureRequest",
    "TreasureResponse",
    "router",
]

router = APIRouter(prefix="/generate", tags=["generate"], route_class=IdempotentRoute, dependencies=[LINKS_LICENSE])

STOCKING_STREAM = "stocking"
"""The key of the stream the server rolls rooms from. osrlib's `StreamName` has no member for it. The example in the
documentation of `stock_area` draws from a stream with this key. The same seed gives a different stream for a
different key, so changing the key changes every room."""


class TreasureRequest(RequestModel):
    """Treasure type, magic item tier, and optional seed for rolling a treasure hoard."""

    treasure_type: str = Field(min_length=1, max_length=8, examples=["A"])
    """Uppercase B/X treasure type letter from `"A"` to `"V"`, as listed in `GET /v1/rules/tables/treasure`."""
    tier: Literal["basic", "expert"]
    """Magic item table column: `"basic"` for parties of levels 1 to 3, or `"expert"` for parties of level 4 and
    higher."""
    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    hoard, or omit it to let the server draw a random seed."""


class TreasureResponse(ApiModel):
    """Rolled treasure hoard and the seed that produced it."""

    seed: Seed
    treasure: GeneratedTreasure
    """Coins, gems, jewellery, and magic items rolled by osrlib."""


class NpcPartyRequest(RequestModel):
    """Party tier, member count, and optional seed for generating an NPC adventuring party."""

    kind: Literal["basic", "expert"]
    """Party table: `"basic"` for levels 1 to 3, or `"expert"` for higher-level adventurers."""
    count: int = Field(ge=1, le=100)
    """Number of NPC adventurers to generate, from 1 to 100."""
    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    party, or omit it to let the server draw a random seed."""


class NpcPartyResponse(ApiModel):
    """Generated NPC adventuring party and the seed that produced it."""

    seed: Seed
    party: osr_npc.NpcParty
    """Generated adventurers (`members`), their shared `alignment`, and party `treasure`."""


class RoomRequest(RequestModel):
    """Dungeon level and optional seed for stocking one dungeon room."""

    level_number: int = Field(ge=1)
    """Dungeon depth counting from 1 at the top level, used to select the wandering encounter table."""
    contents_table: StockingTable | None = None
    """A room-contents table to roll the room on in place of the SRD's, as osrlib's `StockingTable`, such as one with
    more monster rooms. Its rows cover the d6 from 1 to 6. `null` (the default) uses the SRD's table, which
    `GET /v1/rules/tables/treasure` returns as `stocking`."""
    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    stocked room, or omit it to let the server draw a random seed."""


class RoomResponse(ApiModel):
    """Stocked dungeon room result and the seed that produced it."""

    seed: Seed
    room: osr_stocking.StockedArea
    """Rolled room `contents` (`empty`, `monster`, `special`, or `trap`), `treasure_present`, and any `encounter`,
    `npc_party`, or unguarded `treasure`."""


class MonstersRequest(RequestModel):
    """Monster template id, count, and optional seed for spawning monsters with rolled hit points."""

    monster_id: str = Field(min_length=1, max_length=128, examples=["goblin"])
    """Monster template `id` from `GET /v1/rules/monsters`, such as `"goblin"`."""
    count: int = Field(default=1, ge=1, le=100)
    """Number of monster instances to spawn, from 1 to 100. Defaults to 1."""
    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    hit points, or omit it to let the server draw a random seed."""


class MonstersResponse(ApiModel):
    """Spawned monster instances and the seed that produced them."""

    seed: Seed
    monsters: list[osr_monsters.MonsterInstance]
    """Monster instances in spawn order (`monster-0001` onward), each with `template`, `max_hp`, and `current_hp`."""


class LevelRequest(RequestModel):
    """Layout settings, level number, arrival, and optional seed for laying out one dungeon level."""

    layout: osr_generation.LayoutSettings = osr_generation.LayoutSettings()
    """osrlib's `LayoutSettings`: the grid size, the number of rooms, and the odds for stuck, locked, and secret
    doors. Set only the fields you want to change. The default is a 30 by 30 grid of 13 rooms. The server limits
    `width * height` to 4,096 cells and `room_count` to 64."""
    number: int = Field(default=1, ge=1, le=MAX_TOP_LEVEL)
    """The level's number, from 1 to 100. A session uses it to pick the level's wandering monster table and its
    unguarded treasure, so a deeper number gives tougher monsters. Defaults to 1."""
    arrival: Literal["edge", "anywhere"] = "edge"
    """Where the party arrives: `"edge"` (the default) puts the arrival cell near a side of the grid, for a level
    the party walks into from town. `"anywhere"` puts it anywhere at least 4 cells from each side, for a level the
    party reaches by stairs."""
    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    level, or omit it to let the server draw a random seed."""

    @model_validator(mode="after")
    def _within_limits(self) -> Self:
        check_layout(self.layout)
        return self


class LevelResponse(ApiModel):
    """Laid-out dungeon level and the seed that produced it."""

    seed: Seed
    generated: osr_generation.GeneratedLevel
    """osrlib's `GeneratedLevel`: the `level`, with its `entrance` on the arrival cell, empty rooms, and no
    transitions, the `stairs_down` cell chosen for a way down, and the `hidden_room_ids`."""


class DungeonRequest(RequestModel):
    """Layout settings, level count, numbering, names, and optional seed for laying out a dungeon map."""

    layout: osr_generation.LayoutSettings = osr_generation.LayoutSettings()
    """osrlib's `LayoutSettings` that every level gets: the grid size, the number of rooms, and the odds for stuck,
    locked, and secret doors. Set only the fields you want to change. The default is a 30 by 30 grid of 13 rooms.
    The server limits `width * height` to 4,096 cells and `room_count` to 64 on each level."""
    levels: int = Field(default=1, ge=1, le=MAX_DUNGEON_LEVELS)
    """How many levels to lay out, from 1 to 10, joined by stairs. `levels * layout.room_count` can be at most 75.
    Defaults to 1."""
    top_level: int = Field(default=1, ge=1, le=MAX_TOP_LEVEL)
    """The number of the top level, from 1 to 100. The levels below it are numbered on from it. Defaults to 1."""
    dungeon_id: NameText = Field(default="dungeon", min_length=1, max_length=64)
    """The dungeon's id, 1 to 64 characters with no control character. The stairs refer to it, and so does a
    town's `travel_turns`. Defaults to `"dungeon"`."""
    name: NameText = Field(default="", max_length=200)
    """The dungeon's name to show the player, 0 to 200 characters with no control character. Defaults to `""`."""
    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    dungeon, or omit it to let the server draw a random seed."""

    @model_validator(mode="after")
    def _within_limits(self) -> Self:
        check_layout(self.layout)
        rooms = self.levels * self.layout.room_count
        if rooms > MAX_DUNGEON_ROOMS:
            raise server_limit(
                "The dungeon has {rooms} rooms (levels times room_count), and the server's limit is {limit}.",
                rooms=rooms,
                limit=MAX_DUNGEON_ROOMS,
            )
        return self


class DungeonResponse(ApiModel):
    """Laid-out dungeon map and the seed that produced it."""

    seed: Seed
    generated: osr_generation.GeneratedDungeon
    """osrlib's `GeneratedDungeon`: the `dungeon`, with its levels top first and joined by stairs, and the
    `hidden_room_ids` of each level."""


class StockedLevelRequest(RequestModel):
    """Level, optional tables, slide landing, trap examples, and optional seed for stocking a level's empty rooms."""

    level: LevelSpec
    """The level to stock, as osrlib's `LevelSpec`, such as `generated.level` from `POST /v1/generate/level` or a
    level of `generated.dungeon` from `POST /v1/generate/dungeon`. It has at most 300 areas. Its `number` picks
    the encounter table when you send no `encounter_table`."""
    encounter_table: EncounterTable | None = None
    """A wandering monster table to roll each monster room on, as osrlib's `EncounterTable`, such as the level's
    `wandering.table`. Every monster it lists must be in `GET /v1/rules/monsters`. osrlib rolls the table's `dice`,
    such as `"2d6"`, and takes the row whose `roll` to `roll_max` covers the total, so the rows cover every total of
    the dice with no gap and no overlap. `null` (the default) uses the table for `level.number` from
    `GET /v1/rules/tables/encounters`, which is rolled on a d20."""
    contents_table: StockingTable | None = None
    """A room-contents table to roll each room on in place of the SRD's, as osrlib's `StockingTable`, such as one
    with more monster rooms. Its rows cover the d6 from 1 to 6. `null` (the default) uses the SRD's table, which
    `GET /v1/rules/tables/treasure` returns as `stocking`."""
    slide_landing: osr_stocking.SlideLanding | None = None
    """Where a slide trap drops the party, as osrlib's `SlideLanding`: a `dungeon_id`, a `level_number` greater than
    `level.number`, a `position`, and a `facing`. A good landing is the arrival cell of the stairs up from the level
    below. `null` (the default) leaves the slide out of the traps a room can get, which suits the bottom level."""
    trap_examples: TrapExamples | None = None
    """The ids of the example room traps a trap room can get, from `room_traps` in
    `GET /v1/rules/tables/dungeon-design`: 1 to 6 ids, in any order. Leave out an example you don't want, such as
    `"gas"`, which is save or die for the whole party. `null` (the default) allows all six."""
    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    stocking, or omit it to let the server draw a random seed."""

    @model_validator(mode="after")
    def _within_limits(self) -> Self:
        areas = len(self.level.areas)
        if areas > MAX_STOCKED_AREAS:
            raise server_limit(
                "The level has {areas} areas, and the server's limit is {limit}.", areas=areas, limit=MAX_STOCKED_AREAS
            )
        return self


class StockedLevelResponse(ApiModel):
    """Stocked dungeon level and the seed that produced it."""

    seed: Seed
    stocked: osr_stocking.StockedLevel
    """osrlib's `StockedLevel`: the stocked `level`, and one entry in `rooms` for each area, in the order of
    `level.areas`, with what the dice gave it."""


class GenerateAdventureRequest(AdventureGenerationFields):
    """Name, town, size, and other choices, and optional seed, for generating a stocked adventure."""

    seed: Seed | None = None
    """Optional seed (0 to 2^53 - 1). Pass the `seed` from an earlier response with the same body to reproduce the
    adventure, or omit it to let the server draw a random seed."""


class GeneratedAdventureResponse(ApiModel):
    """Generated adventure document, osrlib's report of what the dice gave each level, and the seed used.

    `levels`, `hidden_room_ids`, and `lair_room_ids` have one entry for each level, top first, so index `i`
    describes `document.payload.dungeons[0].levels[i]`.
    """

    seed: Seed
    document: AdventureDocument
    """The adventure document, ready to send to `POST /v1/adventures` as it is or after you edit it."""
    setting: DungeonSettingRow
    """The row of the SRD's dungeon setting table that osrlib rolled or that you chose, such as a temple. It changes
    nothing in the adventure, so use it for your own descriptions."""
    levels: tuple[osr_stocking.StockedLevel, ...]
    """One osrlib `StockedLevel` for each level, top first. Its `level` equals the document's level. Its `rooms`
    report what the dice gave each area: read `stocked.contents` for the `"special"` rooms you design yourself, and
    `trap_example` for the example room trap of each trap room. The lair's entry has `stocked` set to `null`."""
    hidden_room_ids: tuple[tuple[str, ...], ...]
    """The ids of each level's hidden rooms, top first: rooms whose only way in is one secret door."""
    lair_room_ids: tuple[str | None, ...]
    """The room id of each level's lair, top first, or `null` for every level when `lairs` is `false`."""


@router.post(
    "/treasure",
    summary="Roll treasure for a treasure type",
    response_description="Rolled treasure hoard and the seed used.",
    responses=problem_responses(
        {
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib has no treasure type with that letter. Send an uppercase letter from "
                "`A` to `V`.",
            ]
        }
    ),
)
def generate_treasure(body: TreasureRequest) -> TreasureResponse:
    """Roll coins, gems, jewellery, and magic items for one B/X treasure type without storing anything.

    osrlib's `generate_treasure` rolls each entry in `GET /v1/rules/tables/treasure` in table order. `coins` reports
    each denomination (`pp`, `gp`, `ep`, `sp`, `cp`), `valuables` lists rolled gems and jewellery with `value_gp`,
    and each entry in `magic_items` includes `template_id` for lookup via `GET /v1/rules/magic-items/{item_id}`. A
    rolled gem or piece of jewellery has no name of its own, so its `phrase` is empty. A monster's treasure letters
    appear on `GET /v1/rules/monsters/{monster_id}` under `treasure`.

    Any caller may pass `seed` to repeat a roll, or omit it to get a new random seed. In an active session, osrlib
    rolls area and lair treasure automatically during play.
    """
    seed = seed_or_draw(body.seed)
    try:
        load_treasure_tables().treasure_type(body.treasure_type)
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    streams = RngStreams(master_seed=seed)
    treasure = osr_treasure.generate_treasure(
        body.treasure_type,
        tier=body.tier,
        stream=streams.get(osr_treasure.TREASURE_STREAM),
        allocator=osr_monsters.IdAllocator(),
    )
    return TreasureResponse(seed=seed, treasure=treasure)


@router.post(
    "/npc-party",
    summary="Generate a party of NPC adventurers",
    response_description="Generated NPC party and the seed used.",
)
def generate_npc_party(body: NpcPartyRequest) -> NpcPartyResponse:
    """Roll a party of NPC adventurers with classes, levels, scores, equipment, spells, and treasure.

    osrlib's `generate_npc_party` rolls each adventurer as an osrlib `Character` in `party.members`, matching the
    `character` structure on `GET /v1/characters/{character_id}`, and rolls shared alignment and treasure. Any
    caller may pass `seed` to reproduce the party, or omit it to draw a new seed.

    The server stores nothing. Use the result for rival parties or hirelings in external tools. To place an NPC
    party directly into a running session, a referee sends `spawn_npc_party` to
    `POST /v1/sessions/{session_id}/commands`.
    """
    seed = seed_or_draw(body.seed)
    streams = RngStreams(master_seed=seed)
    party = osr_npc.generate_npc_party(
        body.kind,
        count=body.count,
        npc_stream=streams.get(osr_npc.NPC_PARTY_STREAM),
        treasure_stream=streams.get(osr_treasure.TREASURE_STREAM),
        allocator=osr_monsters.IdAllocator(),
    )
    return NpcPartyResponse(seed=seed, party=party)


@router.post(
    "/room",
    summary="Stock a dungeon room",
    response_description="Stocked room contents and the seed used.",
)
def generate_room(body: RoomRequest) -> RoomResponse:
    """Roll the contents and treasure of one dungeon room using osrlib's `stock_area` and the B/X stocking tables.

    Rolls `room.contents` (`empty`, `monster`, `special`, or `trap`) and `room.treasure_present` on the SRD's
    room-contents table, or on `contents_table` when you send one. For a `monster` room, rolls on the level's
    wandering encounter table (`GET /v1/rules/tables/encounters`) and populates `room.encounter` with monster
    `template_id` values (for `GET /v1/rules/monsters/{monster_id}`) or `room.npc_party`. For an unguarded treasure
    room, populates `room.treasure`.

    The server stores nothing. Use the result when authoring an adventure document (`POST /v1/adventures`), calling
    once per room with a new seed (or passing `seed` to reproduce a room). To stock every empty room of a level in one
    call, with a trap for each trap room, call `POST /v1/generate/stocked-level` instead.
    """
    seed = seed_or_draw(body.seed)
    streams = RngStreams(master_seed=seed)
    room = osr_stocking.stock_area(
        body.level_number,
        catalog=load_monsters(),
        stream=streams.get(STOCKING_STREAM),
        contents_table=body.contents_table,
    )
    return RoomResponse(seed=seed, room=room)


@router.post(
    "/monsters",
    summary="Spawn monsters with rolled hit points",
    response_description="Spawned monster instances with rolled hit points and the seed used.",
    responses=problem_responses(
        {
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib has no monster template with `monster_id`. Look up valid ids with "
                "`GET /v1/rules/monsters`.",
            ]
        }
    ),
)
def generate_monsters(body: MonstersRequest) -> MonstersResponse:
    """Spawn one or more monster instances from a catalog template, each with independently rolled hit points.

    osrlib's `spawn_monster` rolls hit points for each instance in order, assigning ids `monster-0001`,
    `monster-0002`, and so on. Each entry includes the full `MonsterTemplate` (matching
    `GET /v1/rules/monsters/{monster_id}`) in `template` alongside `max_hp` and `current_hp`. Any caller may pass
    `seed` to reproduce the rolls, or omit it to draw a new seed.

    The server stores nothing. To spawn monsters into a running session's encounter, a referee sends the
    `spawn_monsters` command to `POST /v1/sessions/{session_id}/commands` instead.
    """
    seed = seed_or_draw(body.seed)
    try:
        template = load_monsters().get(body.monster_id)
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    stream = RngStreams(master_seed=seed).get(osr_monsters.MONSTER_SPAWN_STREAM)
    allocator = osr_monsters.IdAllocator()
    monsters = [
        osr_monsters.spawn_monster(template, id=allocator.allocate("monster"), stream=stream) for _ in range(body.count)
    ]
    return MonstersResponse(seed=seed, monsters=monsters)


def _layout_stream(seed: int, number: int) -> RngStream:
    return RngStream.from_seed_material(seed, f"{StreamName.GENERATION_LAYOUT}:{number}")


_LIMIT_ERROR = (
    "`validation_error`: The request doesn't match the operation's schema, or exceeds one of the server's limits. A "
    "required field is missing, a value has the wrong type or is out of range, osrlib's model for a field refuses "
    "its value, or the body isn't valid JSON. An error with the type `server_limit` states the limit. `errors` lists "
    "the first 20 problems, and the `loc` of each is the path to the value. Fix the request before you send it again."
)

_CONTENT_INVALID_STOCKING = (
    "`content_invalid`: osrlib refuses the arguments: the encounter table lists a monster that "
    "`GET /v1/rules/monsters` doesn't have, its `dice` or a row's `count_dice` isn't a dice expression osrlib "
    "accepts, `slide_landing.level_number` isn't greater than `level.number`, "
    "`trap_examples` has an id that isn't in `GET /v1/rules/tables/dungeon-design`, or `trap_examples` allows only "
    '`"slide"` and the request has no `slide_landing`. `detail` is osrlib\'s reason. Fix the request.'
)

_CONTENT_INVALID_ADVENTURE = (
    "`content_invalid`: osrlib refuses the arguments: `setting` or an id in `trap_examples` isn't in "
    '`GET /v1/rules/tables/dungeon-design`, `trap_examples` allows only `"slide"`, which the bottom level has no '
    "level below for, or `town.travel_turns` names a dungeon other than `dungeon_id`. `detail` is osrlib's reason. "
    "Fix the request."
)


@router.post(
    "/level",
    summary="Lay out one dungeon level",
    response_description="Laid-out level and the seed used.",
    responses=problem_responses({422: [_LIMIT_ERROR]}),
)
def generate_level(body: LevelRequest) -> LevelResponse:
    """Lay out one empty dungeon level with osrlib's `generate_level`, without storing anything.

    osrlib grows the level outward from the cell where the party arrives, `generated.level.entrance`, adds loops
    and dead ends, and chooses `generated.stairs_down`, the corridor cell farthest along the path from the arrival
    cell, for a way down. The level has exactly `layout.room_count` rooms. A room is an area whose `id` and `name`
    are its number (`"1"`, `"2"`, and so on), in order of the length of the path from the arrival cell. The party can
    reach every room and the stairs cell from the arrival cell without a locked or secret door. A hidden room's only
    way in is one secret door, and `generated.hidden_room_ids` lists them. The rooms have no encounter, treasure, or
    trap, and the level has no transitions.

    To fill the rooms, send `generated.level` to `POST /v1/generate/stocked-level`. For several levels joined by
    stairs, call `POST /v1/generate/dungeon` instead. With `arrival` set to `"edge"`, the level is the same as the
    one level of `POST /v1/generate/dungeon` with the same `layout` and `seed` and `top_level` set to `number`.

    The server limits `layout.width * layout.height` to 4,096 cells and `layout.room_count` to 64. A request over a
    limit gets 422 `validation_error`. A level at both limits takes about 0.2 seconds and returns about 110 kB.

    The same body and seed return the same level on the same osrlib version. A later osrlib version can lay out a
    different level from the same seed, so store a level you want to keep.
    """
    seed = seed_or_draw(body.seed)
    generated = osr_generation.generate_level(
        body.layout, stream=_layout_stream(seed, body.number), number=body.number, arrival=body.arrival
    )
    return LevelResponse(seed=seed, generated=generated)


@router.post(
    "/dungeon",
    summary="Lay out a dungeon map",
    response_description="Laid-out dungeon and the seed used.",
    responses=problem_responses({422: [_LIMIT_ERROR]}),
)
def generate_dungeon(body: DungeonRequest) -> DungeonResponse:
    """Lay out a dungeon of empty levels joined by stairs with osrlib's `generate_dungeon`, without storing anything.

    osrlib lays out each level as `POST /v1/generate/level` does, from a stream of its own: the top level with the
    party arriving at an edge, and each level below with the party arriving anywhere. Then it joins them. Each level
    but the bottom one gets a `stairs_down` transition on its stairs cell, leading to the arrival cell of the level
    below, and each level but the top one gets a `stairs_up` transition back. Only the top level has an `entrance`.
    With more than one level, each room's `name` has the level number as a prefix, such as `"2-5"`, and its `id`
    stays `"5"`. `generated.hidden_room_ids` has one list for each level, top first.

    To play the dungeon, fill its rooms with `POST /v1/generate/stocked-level`, put the dungeon in the `dungeons`
    of an adventure document's `payload`, and upload the document with `POST /v1/adventures`.

    `POST /v1/generate/adventure` lays out its map from the same streams of the seed. So with `layout` set to the
    settings of an adventure `size` and `levels` set to its level count, and the same `seed`, `top_level`,
    `dungeon_id`, and `name`, this map has the cells, edges, transitions, and room ids of that adventure's map.
    `GET /v1/generate/adventure-sizes` lists the settings and the level count of each size.

    The server limits each level as `POST /v1/generate/level` does, `levels` to 10, and `levels * layout.room_count`
    to 75 rooms. A request over a limit gets 422 `validation_error`. A dungeon at the limits takes up to about 0.2
    seconds and returns up to about 150 kB.

    The same body and seed return the same dungeon on the same osrlib version. A later osrlib version can lay out a
    different dungeon from the same seed, so store a dungeon you want to keep.
    """
    seed = seed_or_draw(body.seed)
    numbers = range(body.top_level, body.top_level + body.levels)
    generated = osr_generation.generate_dungeon(
        body.layout,
        dungeon_id=body.dungeon_id,
        streams=[_layout_stream(seed, number) for number in numbers],
        top_level=body.top_level,
        name=body.name,
    )
    return DungeonResponse(seed=seed, generated=generated)


@router.post(
    "/stocked-level",
    summary="Stock the empty rooms of a level",
    response_description="Stocked level, what the dice gave each area, and the seed used.",
    responses=problem_responses({422: [_LIMIT_ERROR, _CONTENT_INVALID_STOCKING]}),
)
@accepts_document
def generate_stocked_level(body: StockedLevelRequest) -> StockedLevelResponse:
    """Fill the empty areas of a level from the B/X stocking tables with osrlib's `stock_level`, storing nothing.

    osrlib rolls each area that has no `encounter`, `treasure`, `trap`, or `features`, in the order of
    `level.areas`, on the room-contents table, and then:

    - A monster room gets an `encounter` from the encounter table. When the roll gives a party of NPC adventurers,
      the area gets nothing, and its entry in `stocked.rooms` reports the party in `stocked.npc_party`.
    - An empty room that rolls treasure gets unguarded `treasure`, which a session rolls when the party first enters.
    - A trap room gets one of the SRD's example room traps as its `trap`, and keeps any treasure it rolled. Its entry
      in `stocked.rooms` has the example's id in `trap_example`. `room_traps` in
      `GET /v1/rules/tables/dungeon-design` describes each example.
    - A special room gets nothing, and you design it.

    An area that already has content keeps it and draws nothing, so you can key the rooms that matter by hand and let
    the dice fill the rest. Its entry in `stocked.rooms` has `stocked` set to `null`. `stocked.rooms[i]` describes
    `stocked.level.areas[i]`. A slide trap needs `slide_landing`, and without one no room gets the slide.

    osrlib looks every monster of the encounter table up in the built-in catalog, `GET /v1/rules/monsters`, so this
    operation can't stock a level with the monsters an adventure bundles in its `monsters`. An `encounter_table`
    that lists a monster the catalog doesn't have gets 422 `content_invalid`.

    The request body can be up to `BXAPI_MAX_BODY_BYTES` (8,388,608 bytes by default), and `level` can have at most
    300 areas. A level of 300 areas takes about 35 milliseconds.

    The same body and seed return the same level on the same osrlib version. The server rolls on the seed's stream
    for `level.number`, which `POST /v1/generate/adventure` also stocks that level from, but the adventure places a
    lair from the stream first, so the two stock a level differently.
    """
    seed = seed_or_draw(body.seed)
    try:
        stocked = osr_stocking.stock_level(
            body.level,
            catalog=load_monsters(),
            stream=RngStream.from_seed_material(seed, f"{StreamName.GENERATION_STOCKING}:{body.level.number}"),
            table=body.encounter_table,
            contents_table=body.contents_table,
            slide_landing=body.slide_landing,
            trap_examples=tuple(body.trap_examples) if body.trap_examples is not None else None,
        )
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    return StockedLevelResponse(seed=seed, stocked=stocked)


@router.get(
    "/adventure-sizes",
    summary="List the sizes of a generated adventure",
    response_description="A page of osrlib's `AdventureSize` entries, smallest first.",
)
def list_adventure_sizes(page: PageQuery) -> Page[AdventureSize]:
    """Return what each `size` of `POST /v1/generate/adventure` builds: its number of levels, and each level's layout.

    Use it to label a choice of sizes, such as "Medium: 2 levels of 17 rooms". Each level has exactly
    `layout.room_count` rooms on a grid of `layout.width` by `layout.height` cells, so the adventure has `level_count`
    times `layout.room_count` rooms. Pass an entry's `size` as the `size` of `POST /v1/generate/adventure`.

    To build the same map without an adventure, pass an entry's `layout` as `layout` and its `level_count` as `levels`
    to `POST /v1/generate/dungeon`. To build a map of another size, change the layout first.
    """
    return paginate(list(osr_generation.ADVENTURE_SIZES.values()), page)


@router.post(
    "/adventure",
    summary="Generate a stocked adventure",
    response_description="Generated adventure document, what the dice gave each level, and the seed used.",
    responses=problem_responses({422: [VALIDATION_ERROR, _CONTENT_INVALID_ADVENTURE]}),
)
def generate_adventure(body: GenerateAdventureRequest) -> GeneratedAdventureResponse:
    """Generate a stocked, playable adventure with osrlib's `generate_adventure`, without storing it.

    osrlib runs the SRD's "Designing a Dungeon" steps. It takes the dungeon setting you name in `setting` or rolls
    one, lays out the dungeon at `size`, and puts a lair on each level unless `lairs` is `false`: a monster group
    with its lair treasure, in the highest-numbered room that isn't hidden. It stocks every other room as
    `POST /v1/generate/stocked-level` does, gives each hidden room without treasure the level's unguarded treasure,
    and adds a trigger that spawns each party of NPC adventurers a monster room rolled when the party first enters
    the room. It validates the adventure before it returns it. osrlib writes no prose, so the adventure's
    `description`, `hooks`, and room descriptions are empty, and the adventure has no quests. Its `party` is the
    range of level numbers.

    `document` is the adventure document. Upload it with `POST /v1/adventures` as it is, or after you edit it. The
    other fields report what the document doesn't record, with one entry for each level, so index `i` describes
    `document.payload.dungeons[0].levels[i]`. Read `levels[i].rooms` for the rooms whose `stocked.contents` is
    `"special"`, which you design, and the `trap_example` of each trap room.

    Any role can call this operation, and the response shows the whole map. To start a game on a dungeon that no
    player has seen, call `POST /v1/adventures/generate`, which stores the adventure and returns only the
    information a player may read.

    A `"small"` adventure takes about 15 milliseconds and returns about 50 kB, a `"medium"` one about 40 milliseconds
    and 120 kB, and a `"large"` one about 0.1 seconds and 280 kB.

    The same body and seed return the same adventure on the same osrlib version. A later osrlib version can generate
    a different adventure from the same seed, so store the adventure you generate.
    """
    seed = seed_or_draw(body.seed)
    generated = generate(body, seed)
    document = adventure_document_model(generated.adventure)
    return GeneratedAdventureResponse(
        seed=seed,
        document=document,
        setting=generated.setting,
        levels=generated.levels,
        hidden_room_ids=generated.hidden_room_ids,
        lair_room_ids=generated.lair_room_ids,
    )
