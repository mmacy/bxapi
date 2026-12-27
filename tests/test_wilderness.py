"""Compare stateless wilderness requests with osrlib on the same inputs and streams."""

from collections.abc import Iterator
from dataclasses import asdict, fields
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core import wilderness
from osrlib.core.monsters import IdAllocator
from osrlib.core.npc import NPC_PARTY_STREAM, HighLevelPartyRow, generate_high_level_party
from osrlib.core.rng import RngStreams, StreamName
from osrlib.core.tables import EncounterTable, roll_encounter_row
from osrlib.core.treasure import TREASURE_STREAM
from osrlib.core.wilderness import Terrain
from osrlib.crawl.session import WANDERING_STREAM
from osrlib.data import load_encounter_tables
from osrlib.errors import ContentValidationError

from bxapi.json_body import SMALL_BODY_BYTES
from bxapi.licensing import LICENSE_LINK
from bxapi.routers.rules import CACHE_CONTROL
from bxapi.seeds import MAX_SEED

from .support.sessions import ok, problem

__all__ = []

RULES = "/v1/rules/wilderness"
MARCH = f"{RULES}/march"
EVASION = f"{RULES}/evasion"
ROLL = "/v1/generate/wilderness-roll"
WANDERING = "/v1/generate/wandering-encounter"
PARTY = "/v1/generate/high-level-party"

CHASE = {"fleeing": 4, "pursuers": 3, "fleeing_rate": 60, "pursuit_rate": 90}
TABLE = {
    "id": "crypt",
    "label": "Crypt",
    "min_level": 1,
    "dice": "1d6",
    "rows": [
        {
            "roll": low,
            "roll_max": high,
            "name": name,
            "entry": {"kind": "monster", "monster_ids": [name.lower()]},
            "count_dice": "1d4",
        }
        for low, high, name in [(1, 4, "Skeleton"), (5, 6, "Zombie")]
    ],
}


def test_wilderness_rules_include_every_terrain(player: TestClient) -> None:
    assert ok(player.get(RULES)) == {
        "hex_parts": wilderness.HEX_PARTS,
        "terrains": {terrain.value: asdict(rule) for terrain, rule in wilderness.TERRAIN_RULES.items()},
    }


def test_openapi_describes_every_wilderness_rules_field(client: TestClient) -> None:
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert set(schemas["TerrainRules"]["properties"]) == {field.name for field in fields(wilderness.TerrainRules)}
    for name in ("TerrainRules", "WildernessRules", "MarchResponse", "EvasionChance"):
        for field, definition in schemas[name]["properties"].items():
            assert definition.get("description", "").strip(), f"{name}.{field}"


def test_march_with_and_without_a_duration(player: TestClient) -> None:
    terrain = Terrain.MOUNTAINS
    start = {"terrain": terrain.value, "rate": 30}
    remaining = wilderness.rounds_to_leave(terrain, 30)
    assert ok(player.get(MARCH, params=start)) == {"rounds_to_leave": remaining, "crossed_after": None}
    for rounds in (0, 360, remaining):
        assert ok(player.get(MARCH, params={**start, "rounds": rounds})) == {
            "rounds_to_leave": remaining,
            "crossed_after": wilderness.crossed_after(terrain, 30, rounds),
        }


def test_resume_a_march_on_a_road_at_a_different_rate(referee: TestClient) -> None:
    crossed = wilderness.crossed_after(Terrain.HILLS, 60, 120)
    params = {"terrain": "hills", "rate": 90, "road": True, "crossed": crossed, "rounds": 30}
    assert ok(referee.get(MARCH, params=params)) == {
        "rounds_to_leave": wilderness.rounds_to_leave(Terrain.HILLS, 90, road=True, crossed=crossed),
        "crossed_after": wilderness.crossed_after(Terrain.HILLS, 90, 30, road=True, crossed=crossed),
    }


@pytest.mark.parametrize(
    "fleeing_surprised,pursuers_surprised", [(False, False), (True, False), (False, True), (True, True)]
)
def test_evasion_chance(player: TestClient, fleeing_surprised: bool, pursuers_surprised: bool) -> None:
    surprise = {"fleeing_surprised": fleeing_surprised, "pursuers_surprised": pursuers_surprised}
    chance = wilderness.evasion_chance(Terrain.FOREST, **CHASE, **surprise)
    assert ok(player.get(EVASION, params={"terrain": "forest", **CHASE, **surprise})) == {"chance": chance}


def _rolls(seed: int) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Yield inputs and osrlib results, starting at the beginning of the stream for each request."""
    for terrain in (Terrain.JUNGLE, Terrain.CITY):
        die, turn = wilderness.roll_losing_direction(terrain, RngStreams(seed).get(wilderness.TRAVEL_STREAM))
        yield {"kind": "losing_direction", "terrain": terrain.value}, {"roll": die, "turn": turn}
    die, fed = wilderness.roll_foraging(RngStreams(seed).get(wilderness.TRAVEL_STREAM))
    yield {"kind": "foraging"}, {"roll": die, "fed": fed}

    hour = wilderness.roll_encounter_hour(RngStreams(seed).get(wilderness.WILDERNESS_STREAM))
    yield {"kind": "encounter_hour"}, {"hour": hour}
    for chance in (0, 3, 6):
        die, met = wilderness.roll_encounter_check(chance, RngStreams(seed).get(wilderness.WILDERNESS_STREAM))
        yield {"kind": "encounter_check", "chance_in_six": chance}, {"roll": die, "encounter": met}

    for surprised in (True, False):
        feet = wilderness.roll_encounter_distance(
            surprised=surprised, stream=RngStreams(seed).get(StreamName.ENCOUNTER)
        )
        yield {"kind": "encounter_distance", "surprised": surprised}, {"feet": feet}
    for chance in (0, 70, 100):
        die, escaped = wilderness.roll_evasion(chance, RngStreams(seed).get(StreamName.ENCOUNTER))
        yield {"kind": "evasion", "chance": chance}, {"roll": die, "escaped": escaped}
    for rate in (60, 120):
        rates = {"fleeing_rate": 60, "pursuit_rate": rate}
        die, caught = wilderness.roll_catch_up(**rates, stream=RngStreams(seed).get(StreamName.ENCOUNTER))
        yield {"kind": "catch_up", **rates}, {"roll": die, "caught": caught}
    direction = wilderness.roll_flight_direction(RngStreams(seed).get(StreamName.ENCOUNTER))
    yield {"kind": "flight_direction"}, {"roll": direction}


@pytest.mark.parametrize("seed", [0, 42, MAX_SEED])
def test_wilderness_rolls_match_their_streams(player: TestClient, seed: int) -> None:
    for inputs, result in _rolls(seed):
        response = player.post(ROLL, json={"seed": seed, **inputs})
        assert ok(response) == {"kind": inputs["kind"], "seed": seed, **result}, inputs
        assert response.headers["link"] == LICENSE_LINK


def test_both_unions_use_kind(client: TestClient) -> None:
    operation = client.get("/openapi.json").json()["paths"][ROLL]["post"]
    for part in (operation["requestBody"], operation["responses"]["200"]):
        schema = part["content"]["application/json"]["schema"]
        assert schema["discriminator"]["propertyName"] == "kind"
        assert set(schema["discriminator"]["mapping"]) == {body["kind"] for body, _ in _rolls(42)}
        assert len(schema["oneOf"]) == 8


@pytest.mark.parametrize("seed", [0, 5, 42])
def test_dungeon_encounters_return_only_the_selected_row(player: TestClient, seed: int) -> None:
    for source, table in (
        ({"level_number": 5}, load_encounter_tables().for_level(5)),
        ({"encounter_table": TABLE}, EncounterTable.model_validate(TABLE)),
    ):
        row = roll_encounter_row(table, RngStreams(seed).get(WANDERING_STREAM))
        response = player.post(WANDERING, json={"seed": seed, **source})
        assert ok(response) == {"seed": seed, "row": row.model_dump(mode="json")}
        assert response.headers["link"] == LICENSE_LINK


def test_custom_encounter_table_has_the_document_limit(player: TestClient) -> None:
    table = {**TABLE, "label": "x" * SMALL_BODY_BYTES}
    row = roll_encounter_row(EncounterTable.model_validate(table), RngStreams(0).get(WANDERING_STREAM))
    assert ok(player.post(WANDERING, json={"encounter_table": table, "seed": 0})) == {
        "seed": 0,
        "row": row.model_dump(mode="json"),
    }


def test_wilderness_monsters_keep_their_count_dice(referee: TestClient) -> None:
    row = wilderness.roll_wilderness_encounter(Terrain.FOREST, RngStreams(42).get(wilderness.WILDERNESS_STREAM))
    assert row.count_dice
    assert ok(referee.post(WANDERING, json={"terrain": "forest", "seed": 42})) == {
        "seed": 42,
        "row": row.model_dump(mode="json"),
    }


def test_generate_the_party_from_the_selected_row(player: TestClient, referee: TestClient) -> None:
    row = wilderness.roll_wilderness_encounter(Terrain.CLEAR, RngStreams(114).get(wilderness.WILDERNESS_STREAM))
    assert isinstance(row, HighLevelPartyRow)
    found = ok(player.post(WANDERING, json={"terrain": "clear", "seed": 114}))
    assert found == {"seed": 114, "row": row.model_dump(mode="json")}
    streams = RngStreams(42)
    party = generate_high_level_party(
        row,
        npc_stream=streams.get(NPC_PARTY_STREAM),
        treasure_stream=streams.get(TREASURE_STREAM),
        allocator=IdAllocator(),
    )
    for caller in (player, referee):
        response = caller.post(PARTY, json={"row": found["row"], "seed": 42})
        assert ok(response) == {"seed": 42, "party": party.model_dump(mode="json")}
        assert response.headers["link"] == LICENSE_LINK
    problem(player.post(PARTY, json={"row": {**found["row"], "role_counts": [1]}}), 422, "validation_error")


@pytest.mark.parametrize("dice", ["zzz", "1d7"])
def test_high_level_party_rejects_invalid_count_dice(player: TestClient, dice: str) -> None:
    row = ok(player.post(WANDERING, json={"terrain": "clear", "seed": 114}))["row"]
    row["count_dice"] = dice
    with pytest.raises(ContentValidationError) as error:
        HighLevelPartyRow.model_validate(row)
    refusal = problem(player.post(PARTY, json={"row": row}), 422, "content_invalid")
    assert refusal["detail"] == str(error.value)


def test_both_roles_can_repeat_drawn_seeds(player: TestClient, referee: TestClient) -> None:
    row = ok(player.post(WANDERING, json={"terrain": "clear", "seed": 114}))["row"]
    for path, body in ((ROLL, {"kind": "foraging"}), (WANDERING, {"level_number": 2}), (PARTY, {"row": row})):
        first = ok(player.post(path, json=body))
        assert 0 <= first["seed"] <= MAX_SEED
        assert ok(referee.post(path, json={**body, "seed": first["seed"]})) == first
        for seed in (-1, MAX_SEED + 1):
            problem(player.post(path, json={**body, "seed": seed}), 422, "validation_error")


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"level_number": 1, "terrain": "hills"},
        {"level_number": 1, "encounter_table": TABLE},
        {"encounter_table": TABLE, "terrain": "city"},
    ],
)
def test_wandering_needs_exactly_one_source(client: TestClient, body: dict[str, Any]) -> None:
    problem(client.post(WANDERING, json=body), 422, "validation_error")


@pytest.mark.parametrize(
    "body", [{}, {"kind": "unknown"}, {"kind": "foraging", "terrain": "clear"}, {"kind": "evasion"}]
)
def test_kind_selects_the_required_and_allowed_fields(client: TestClient, body: dict[str, Any]) -> None:
    problem(client.post(ROLL, json=body), 422, "validation_error")


@pytest.mark.parametrize(
    "path,params",
    [
        (MARCH, {"terrain": "water", "rate": 60}),
        (MARCH, {"terrain": "clear", "rate": 0}),
        (MARCH, {"terrain": "clear", "rate": 60, "crossed": wilderness.HEX_PARTS}),
        (MARCH, {"terrain": "clear", "rate": 60, "rounds": -1}),
        (MARCH, {"terrain": "clear", "rate": 60, "rounds": wilderness.rounds_to_leave(Terrain.CLEAR, 60) + 1}),
        (EVASION, {**CHASE, "terrain": "water"}),
        (EVASION, {**CHASE, "terrain": "forest", "fleeing": 0}),
        (EVASION, {**CHASE, "terrain": "forest", "pursuit_rate": -1}),
    ],
)
def test_refused_calculations_have_no_rules_headers(client: TestClient, path: str, params: dict[str, Any]) -> None:
    response = client.get(path, params=params)
    problem(response, 422, "content_invalid")
    assert "cache-control" not in response.headers
    assert "link" not in response.headers


@pytest.mark.parametrize(
    "path,body",
    [
        (ROLL, {"kind": "losing_direction", "terrain": "water"}),
        (ROLL, {"kind": "encounter_check", "chance_in_six": 7}),
        (ROLL, {"kind": "evasion", "chance": 101}),
        (ROLL, {"kind": "catch_up", "fleeing_rate": -1, "pursuit_rate": 0}),
        (WANDERING, {"terrain": "water"}),
        (WANDERING, {"level_number": 0}),
        (WANDERING, {"encounter_table": {**TABLE, "dice": "1d7"}}),
    ],
)
def test_refused_roll_arguments(client: TestClient, path: str, body: dict[str, Any]) -> None:
    problem(client.post(path, json=body), 422, "content_invalid")


def test_limits_on_rates_and_group_sizes(client: TestClient) -> None:
    for value in (1_000_000, 1_000_001):
        responses = [
            client.get(MARCH, params={"terrain": "clear", "rate": value}),
            *(client.get(EVASION, params={**CHASE, "terrain": "forest", key: value}) for key in CHASE),
            *(
                client.post(ROLL, json={"kind": "catch_up", "fleeing_rate": 60, "pursuit_rate": 90, key: value})
                for key in ("fleeing_rate", "pursuit_rate")
            ),
        ]
        for response in responses:
            if value == 1_000_000:
                ok(response)
            else:
                problem(response, 422, "validation_error")


def test_rules_cache_and_license_headers_for_both_roles(player: TestClient, referee: TestClient) -> None:
    for path, params in (
        (RULES, {}),
        (MARCH, {"terrain": "clear", "rate": 60}),
        (EVASION, {"terrain": "clear", **CHASE}),
    ):
        first = player.get(path, params=params)
        ok(first)
        again = referee.get(path, params=params, headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304
        for response in (first, again):
            assert response.headers["cache-control"] == CACHE_CONTROL
            assert response.headers["link"] == LICENSE_LINK
