"""Wilderness travel, pursuit, and wandering encounters without a game session."""

from typing import Annotated, Literal, Self

from fastapi import APIRouter, Body, Query
from osrlib.core import npc, wilderness
from osrlib.core.monsters import IdAllocator
from osrlib.core.rng import RngStreams, StreamName
from osrlib.core.tables import EncounterTable, EncounterTableRow, roll_encounter_row
from osrlib.core.treasure import TREASURE_STREAM
from osrlib.core.wilderness import Terrain
from osrlib.crawl.session import WANDERING_STREAM
from osrlib.data import load_encounter_tables
from pydantic import Field, GetJsonSchemaHandler, GetPydanticSchema, model_validator
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from bxapi.errors import VALIDATION_ERROR, invalid, problem_responses
from bxapi.idempotency import IdempotentRoute
from bxapi.json_body import accepts_document
from bxapi.licensing import LINKS_LICENSE
from bxapi.models import ApiModel, RequestModel
from bxapi.routers.generate import NpcPartyResponse
from bxapi.routers.rules import CACHE_RULES
from bxapi.seeds import Seed, seed_or_draw

__all__ = [
    "EvasionChance",
    "HighLevelPartyRequest",
    "MarchResponse",
    "WanderingEncounterRequest",
    "WanderingEncounterResponse",
    "WildernessRollRequest",
    "WildernessRollResponse",
    "WildernessRules",
    "generate_router",
    "rules_router",
]

rules_router = APIRouter(prefix="/rules/wilderness", tags=["rules"], dependencies=[CACHE_RULES, LINKS_LICENSE])
generate_router = APIRouter(
    prefix="/generate", tags=["generate"], route_class=IdempotentRoute, dependencies=[LINKS_LICENSE]
)

_MAX_RATE_OR_SIZE = 1_000_000
_Land = Annotated[
    Terrain, Query(description="Terrain of the current hex from `GET /v1/rules/wilderness`. Choose land.")
]


def _describe_terrain(schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
    # Pydantic infers the fields of osrlib's dataclass but leaves their descriptions empty.
    result = handler(schema)
    definition = handler.resolve_ref_schema(result)
    definition["description"] = "Travel and encounter rules for one terrain."
    fields = definition["properties"]
    fields["cost"]["description"] = "Base movement rate in feet to cross a hex off road in four hours. Zero for water."
    fields["lost_in_six"]["description"] = "Chance in six of losing direction. Zero skips the check."
    fields["encounter_in_six"]["description"] = "Chance in six of meeting a wandering group."
    fields["column"]["description"] = "Key in `wilderness_by_terrain` in the encounter tables, or `null` for water."
    fields["dense_woodland"]["description"] = "Whether the terrain helps the fleeing side evade pursuit."
    return result


class WildernessRules(ApiModel):
    """Units of progress and rules for travel on a six-mile hex map."""

    hex_parts: int
    """Number of equal parts in a hex. Divide `crossed_after` by this number for the fraction crossed."""
    terrains: dict[
        Terrain, Annotated[wilderness.TerrainRules, GetPydanticSchema(get_pydantic_json_schema=_describe_terrain)]
    ]
    """Rules by terrain, including `water`, which a party on foot can't cross."""


class MarchResponse(ApiModel):
    """Time to the edge of the hex and progress after a partial or complete march."""

    rounds_to_leave: int
    """Ten-second rounds from the starting position to the next hex, rounded up."""
    crossed_after: int | None
    """Total parts crossed, including `crossed`, or `null` if you omitted `rounds`."""


class EvasionChance(ApiModel):
    """Odds of escaping a wilderness encounter."""

    chance: int
    """Percentage chance of escape, from 0 to 100. Use as `chance` for the `evasion` roll."""


@rules_router.get("", summary="Get the wilderness rules", response_description="Hex units and rules by terrain.")
def get_wilderness_rules() -> WildernessRules:
    """Look up travel costs, navigation checks, and encounter chances for each terrain. Any role can read them.

    Use a key from `terrains` as `terrain` in `GET /v1/rules/wilderness/march` or `GET /v1/rules/wilderness/evasion`.
    For an encounter check, pass the terrain's `encounter_in_six` as `chance_in_six` to
    `POST /v1/generate/wilderness-roll`. To inspect the encounter tables, see `GET /v1/rules/tables/{name}`
    with `name` set to `encounters`.
    """
    return WildernessRules(hex_parts=wilderness.HEX_PARTS, terrains=dict(wilderness.TERRAIN_RULES))


@rules_router.get(
    "/march",
    summary="Calculate a march across a hex",
    response_description="Rounds to leave the hex and progress after the requested rounds.",
    responses=problem_responses(
        {
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: The party can't make this march. Choose land, a positive rate and "
                "a starting position inside the hex. Omit `rounds` to find the most rounds you can march.",
            ]
        }
    ),
)
def calculate_march(
    terrain: _Land,
    rate: Annotated[
        int,
        Query(le=_MAX_RATE_OR_SIZE, description="Slowest member's base movement rate in feet, from 1 to 1,000,000."),
    ],
    road: Annotated[bool, Query(description="Whether the party follows a road. Defaults to off road.")] = False,
    crossed: Annotated[
        int, Query(description="Parts already crossed, from 0 (the start) to just under `hex_parts`.")
    ] = 0,
    rounds: Annotated[
        int | None,
        Query(description="Rounds to march, from 0 through `rounds_to_leave`. Omit to get only the time to leave."),
    ] = None,
) -> MarchResponse:
    """Calculate the time to leave a six-mile hex on foot. Any role can plan a march without moving a party.

    Pass `rounds` to find how far the party gets. To resume, use `crossed_after` as `crossed`, even if the pace
    changes. When it reaches `hex_parts` from `GET /v1/rules/wilderness`, start the next hex at zero.
    """
    try:
        remaining = wilderness.rounds_to_leave(terrain, rate, road=road, crossed=crossed)
        progress = (
            None if rounds is None else wilderness.crossed_after(terrain, rate, rounds, road=road, crossed=crossed)
        )
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    return MarchResponse(rounds_to_leave=remaining, crossed_after=progress)


@rules_router.get(
    "/evasion",
    summary="Calculate the chance of evading pursuit",
    response_description="Percentage chance of escape.",
    responses=problem_responses(
        {
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: The terrain is water, a group is empty or a rate is negative. "
                "Choose land, at least one member per side and nonnegative rates.",
            ]
        }
    ),
)
def calculate_evasion_chance(
    terrain: _Land,
    fleeing: Annotated[int, Query(le=_MAX_RATE_OR_SIZE, description="Number trying to escape, at least 1.")],
    pursuers: Annotated[int, Query(le=_MAX_RATE_OR_SIZE, description="Number giving chase, at least 1.")],
    fleeing_rate: Annotated[
        int, Query(le=_MAX_RATE_OR_SIZE, description="Movement rate of the fleeing side, zero or more.")
    ],
    pursuit_rate: Annotated[
        int, Query(le=_MAX_RATE_OR_SIZE, description="Pursuers' movement rate in the same units, zero or more.")
    ],
    fleeing_surprised: Annotated[bool, Query(description="Whether the pursuers surprised the fleeing side.")] = False,
    pursuers_surprised: Annotated[bool, Query(description="Whether the fleeing side surprised the pursuers.")] = False,
) -> EvasionChance:
    """Find the chance of escape from the terrain, group sizes, speeds, and surprise. Either role can calculate it.

    Choose the encounter terrain from `GET /v1/rules/wilderness`. Use the same units for both rates.
    The limit for each rate and group size is 1,000,000.
    To attempt escape, pass `chance` to `POST /v1/generate/wilderness-roll` with
    `kind` set to `evasion`.
    """
    try:
        chance = wilderness.evasion_chance(
            terrain,
            fleeing=fleeing,
            pursuers=pursuers,
            fleeing_rate=fleeing_rate,
            pursuit_rate=pursuit_rate,
            fleeing_surprised=fleeing_surprised,
            pursuers_surprised=pursuers_surprised,
        )
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    return EvasionChance(chance=chance)


class _SeededRequest(RequestModel):
    seed: Seed | None = None
    """Pass the seed from an earlier response to repeat it, or omit it to let the server draw one."""


class _SeededRoll(ApiModel):
    seed: Seed
    """Seed for this roll. Send it with the same inputs to repeat the result on the same osrlib version."""


class LosingDirectionRequest(_SeededRequest):
    """Check the party's course as it travels overland."""

    kind: Literal["losing_direction"]
    """Check whether the party veers off course."""
    terrain: Terrain
    """Land terrain of the current hex from `GET /v1/rules/wilderness`."""


class LosingDirectionResult(_SeededRoll):
    """Change in heading from the party's intended course."""

    kind: Literal["losing_direction"]
    """Result of the navigation check."""
    roll: int | None
    """d6 roll, or `null` in a city or settled terrain."""
    turn: int = Field(ge=-1, le=1)
    """Turn one hex side left (-1), go straight (0), or turn one side right (1)."""


class ForagingRequest(_SeededRequest):
    """Find food during a day's march."""

    kind: Literal["foraging"]
    """Roll for how many people the party can feed."""


class ForagingResult(_SeededRoll):
    """Food the party finds today."""

    kind: Literal["foraging"]
    """Result of the search for food."""
    roll: int
    """d6 roll for finding food."""
    fed: int
    """People the party can feed, or zero if the search fails."""


class EncounterHourRequest(_SeededRequest):
    """Schedule the daily wilderness encounter check."""

    kind: Literal["encounter_hour"]
    """Roll the delay before the check."""


class EncounterHourResult(_SeededRoll):
    """Time until the encounter check."""

    kind: Literal["encounter_hour"]
    """Result of scheduling the check."""
    hour: int
    """Hours to wait, from 1 to 12. Use the terrain the party occupies then for `encounter_check`."""


class EncounterCheckRequest(_SeededRequest):
    """Check for a wandering group on the current hex."""

    kind: Literal["encounter_check"]
    """Roll to see whether an encounter occurs."""
    chance_in_six: int
    """Chance from 0 to 6. Use the terrain's `encounter_in_six` from `GET /v1/rules/wilderness`."""


class EncounterCheckResult(_SeededRoll):
    """Whether a wandering group appears."""

    kind: Literal["encounter_check"]
    """Result of the daily encounter check."""
    roll: int | None
    """d6 roll, or `null` when the chance is zero."""
    encounter: bool
    """Whether to roll for a group with `POST /v1/generate/wandering-encounter`."""


class EncounterDistanceRequest(_SeededRequest):
    """Set the initial distance between two groups outdoors."""

    kind: Literal["encounter_distance"]
    """Roll the distance at first contact."""
    surprised: bool
    """Whether at least one side is surprised."""


class EncounterDistanceResult(_SeededRoll):
    """Starting distance in a wilderness encounter."""

    kind: Literal["encounter_distance"]
    """Result of the distance roll."""
    feet: int
    """Distance in feet between the two sides when they meet."""


class EvasionRequest(_SeededRequest):
    """Attempt to escape a wilderness encounter."""

    kind: Literal["evasion"]
    """Roll for escape."""
    chance: int
    """Percentage chance from 0 to 100, as returned by `GET /v1/rules/wilderness/evasion`."""


class EvasionResult(_SeededRoll):
    """Outcome of an escape attempt."""

    kind: Literal["evasion"]
    """Result of the escape roll."""
    roll: int | None
    """Percentile roll, or `null` when the chance is 0 or 100."""
    escaped: bool
    """Whether the fleeing group escapes."""


class CatchUpRequest(_SeededRequest):
    """Check whether pursuers catch up in a day."""

    kind: Literal["catch_up"]
    """Roll for pursuit after a failed escape."""
    fleeing_rate: int = Field(le=_MAX_RATE_OR_SIZE)
    """Movement rate of the fleeing side, from 0 to 1,000,000."""
    pursuit_rate: int = Field(le=_MAX_RATE_OR_SIZE)
    """Pursuers' movement rate in the same units, from 0 to 1,000,000."""


class CatchUpResult(_SeededRoll):
    """Outcome of a day of pursuit."""

    kind: Literal["catch_up"]
    """Result of the pursuit check."""
    roll: int | None
    """d2 roll, or `null` if the pursuers are no faster."""
    caught: bool
    """Whether the pursuers catch the fleeing group."""


class FlightDirectionRequest(_SeededRequest):
    """Choose a direction after a failed evasion."""

    kind: Literal["flight_direction"]
    """Roll for the neighbouring hex the group flees toward."""


class FlightDirectionResult(_SeededRoll):
    """Direction the fleeing group takes."""

    kind: Literal["flight_direction"]
    """Result of the direction roll."""
    roll: int = Field(ge=1, le=6)
    """Neighbour number from 1 to 6, in your map's direction order."""


WildernessRollRequest = Annotated[
    LosingDirectionRequest
    | ForagingRequest
    | EncounterHourRequest
    | EncounterCheckRequest
    | EncounterDistanceRequest
    | EvasionRequest
    | CatchUpRequest
    | FlightDirectionRequest,
    Body(discriminator="kind"),
]

WildernessRollResponse = Annotated[
    LosingDirectionResult
    | ForagingResult
    | EncounterHourResult
    | EncounterCheckResult
    | EncounterDistanceResult
    | EvasionResult
    | CatchUpResult
    | FlightDirectionResult,
    Field(discriminator="kind"),
]


@generate_router.post(
    "/wilderness-roll",
    summary="Roll a wilderness check",
    response_description="The requested kind of check, its result and the seed used.",
    responses=problem_responses(
        {
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: The terrain is water, a chance is out of range or a rate is negative. "
                "Use land, 0 to 6 for `chance_in_six`, 0 to 100 for `chance` and nonnegative rates.",
            ]
        }
    ),
)
def roll_wilderness(body: WildernessRollRequest) -> WildernessRollResponse:
    """Roll one travel, encounter, or pursuit check without a session. The response has the same `kind` as the request.

    Get the usual encounter chance from `GET /v1/rules/wilderness`. If an `encounter_check` succeeds, send the
    terrain to `POST /v1/generate/wandering-encounter` to find out who appears. For `evasion`, get the chance
    from `GET /v1/rules/wilderness/evasion`. If escape fails, roll `flight_direction` and `catch_up`.

    Either role can supply a seed. Each request starts a fresh stream. The same seed and body give the same
    result from the same osrlib version. When osrlib needs no die for a check, `roll` is `null`.
    """
    seed = seed_or_draw(body.seed)
    streams = RngStreams(master_seed=seed)
    try:
        match body:
            case LosingDirectionRequest():
                roll, turn = wilderness.roll_losing_direction(body.terrain, streams.get(wilderness.TRAVEL_STREAM))
                return LosingDirectionResult(kind=body.kind, seed=seed, roll=roll, turn=turn)
            case ForagingRequest():
                roll, fed = wilderness.roll_foraging(streams.get(wilderness.TRAVEL_STREAM))
                return ForagingResult(kind=body.kind, seed=seed, roll=roll, fed=fed)
            case EncounterHourRequest():
                hour = wilderness.roll_encounter_hour(streams.get(wilderness.WILDERNESS_STREAM))
                return EncounterHourResult(kind=body.kind, seed=seed, hour=hour)
            case EncounterCheckRequest():
                roll, encounter = wilderness.roll_encounter_check(
                    body.chance_in_six, streams.get(wilderness.WILDERNESS_STREAM)
                )
                return EncounterCheckResult(kind=body.kind, seed=seed, roll=roll, encounter=encounter)
            case EncounterDistanceRequest():
                feet = wilderness.roll_encounter_distance(
                    surprised=body.surprised, stream=streams.get(StreamName.ENCOUNTER)
                )
                return EncounterDistanceResult(kind=body.kind, seed=seed, feet=feet)
            case EvasionRequest():
                roll, escaped = wilderness.roll_evasion(body.chance, streams.get(StreamName.ENCOUNTER))
                return EvasionResult(kind=body.kind, seed=seed, roll=roll, escaped=escaped)
            case CatchUpRequest():
                roll, caught = wilderness.roll_catch_up(
                    fleeing_rate=body.fleeing_rate,
                    pursuit_rate=body.pursuit_rate,
                    stream=streams.get(StreamName.ENCOUNTER),
                )
                return CatchUpResult(kind=body.kind, seed=seed, roll=roll, caught=caught)
            case FlightDirectionRequest():
                roll = wilderness.roll_flight_direction(streams.get(StreamName.ENCOUNTER))
                return FlightDirectionResult(kind=body.kind, seed=seed, roll=roll)
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error


class WanderingEncounterRequest(_SeededRequest):
    """Choose exactly one source for a wandering encounter."""

    level_number: int | None = None
    """Dungeon level, counting from 1 at the top. See `GET /v1/rules/encounter-table`."""
    encounter_table: EncounterTable | None = None
    """Your dungeon table. Its rows must cover all totals of its dice in order, without gaps or overlaps.
    The server rolls on the table as given without checking whether its monster ids exist in the built-in
    catalog. `POST /v1/generate/stocked-level` checks every monster id."""
    terrain: Terrain | None = None
    """Land terrain from `GET /v1/rules/wilderness` for an outdoor encounter."""

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if sum(value is not None for value in (self.level_number, self.encounter_table, self.terrain)) != 1:
            raise ValueError("Supply exactly one of level_number, encounter_table or terrain.")
        return self


class WanderingEncounterResponse(ApiModel):
    """The row osrlib selected and the seed for repeating the selection."""

    seed: Seed
    """Seed used to select the row."""
    row: npc.HighLevelPartyRow | EncounterTableRow
    """Selected row with `count_fixed` or `count_dice`. High-level parties include `role_counts`."""


@generate_router.post(
    "/wandering-encounter",
    summary="Roll a wandering encounter",
    response_description="The selected encounter row and the seed used.",
    responses=problem_responses(
        {
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib refuses the level, terrain or table dice. Use a level of 1 "
                "or more, land terrain or a table with supported dice such as `1d6`.",
            ]
        }
    ),
)
@accepts_document
def roll_wandering_encounter(body: WanderingEncounterRequest) -> WanderingEncounterResponse:
    """Select a row when you know an encounter occurs. The server doesn't roll how many appear.

    After a successful `encounter_check` with `POST /v1/generate/wilderness-roll`, send the same `terrain`.
    To see the tables first, request `GET /v1/rules/tables/{name}` with `name` set to `encounters`.

    Send exactly one of `level_number` for a built-in dungeon table, `encounter_table` for a table of your own,
    or `terrain` for a wilderness encounter. The body can be up to `BXAPI_MAX_BODY_BYTES` (8,388,608 by default).
    Either role can pass `seed` to repeat the selection on the same osrlib version.

    If the row has `role_counts`, pass the whole row to `POST /v1/generate/high-level-party`. Otherwise, read
    `count_fixed` or roll `count_dice` with `POST /v1/dice/roll`. For ordinary adventurers, pass the count and
    `entry.party_kind` as `count` and `kind` to `POST /v1/generate/npc-party`.
    """
    seed = seed_or_draw(body.seed)
    streams = RngStreams(master_seed=seed)
    try:
        if body.terrain is not None:
            row = wilderness.roll_wilderness_encounter(body.terrain, streams.get(wilderness.WILDERNESS_STREAM))
        else:
            table = body.encounter_table
            if table is None:
                assert body.level_number is not None
                table = load_encounter_tables().for_level(body.level_number)
            row = roll_encounter_row(table, streams.get(WANDERING_STREAM))
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    return WanderingEncounterResponse(seed=seed, row=row)


class HighLevelPartyRequest(_SeededRequest):
    """A wilderness encounter with a high-level leader and followers."""

    row: npc.HighLevelPartyRow
    """Complete `row` with `role_counts` from `POST /v1/generate/wandering-encounter`."""


@generate_router.post(
    "/high-level-party",
    summary="Generate a high-level NPC party",
    response_description="The leader, followers, shared treasure and seed used.",
    responses=problem_responses(
        {
            422: [
                VALIDATION_ERROR,
                "`content_invalid`: osrlib can't parse `row.count_dice` or doesn't support the die size. "
                "Send the high-level party row from `POST /v1/generate/wandering-encounter` unchanged. "
                "The server already returns `null` for `count_dice` in these rows.",
            ]
        }
    ),
)
def generate_high_level_party(body: HighLevelPartyRequest) -> NpcPartyResponse:
    """Generate a high-level nonplayer character (NPC) and followers from a wilderness encounter.

    Send the full `row` from `POST /v1/generate/wandering-encounter` when it includes `role_counts`. The counts
    determine the party size. Read `party.members` for the leader first, then the followers in role order.
    For basic or expert adventurers without `role_counts`, use `POST /v1/generate/npc-party`.

    Either role can supply a seed. The same seed and row give the same party on the same osrlib version.
    The server doesn't store the members.
    """
    seed = seed_or_draw(body.seed)
    streams = RngStreams(master_seed=seed)
    try:
        party = npc.generate_high_level_party(
            body.row,
            npc_stream=streams.get(npc.NPC_PARTY_STREAM),
            treasure_stream=streams.get(TREASURE_STREAM),
            allocator=IdAllocator(),
        )
    except ValueError as error:
        raise invalid("content_invalid", str(error)) from error
    return NpcPartyResponse(seed=seed, party=party)
