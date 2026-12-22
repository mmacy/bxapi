from collections.abc import Callable
from typing import Any, Literal
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from osrlib.core.rng import RngStream, RngStreams
from osrlib.core.tables import EncounterTable
from osrlib.core.treasure import StockingTable
from osrlib.crawl.adventure import TownSpec
from osrlib.crawl.dungeon import AreaSpec, Direction, KeyedEncounter, KeyedMonster, LevelSpec
from osrlib.crawl.generation import (
    ADVENTURE_SIZES,
    LayoutSettings,
    generate_adventure,
    generate_dungeon,
    generate_level,
)
from osrlib.crawl.stocking import SlideLanding, stock_area, stock_level
from osrlib.data import load_encounter_tables, load_monsters
from osrlib.errors import ContentValidationError

from bxapi.adventures import adventure_document, builtin_adventures
from bxapi.app import create_app
from bxapi.settings import Settings
from tests.conftest import LOCAL_URL, PLAYER_KEY, REFEREE_KEY

LEVEL = "/v1/generate/level"
DUNGEON = "/v1/generate/dungeon"
STOCKED = "/v1/generate/stocked-level"
ADVENTURE = "/v1/generate/adventure"
SIZES = "/v1/generate/adventure-sizes"
STORED = "/v1/adventures/generate"

SMALL_LAYOUT = {"width": 12, "height": 12, "room_count": 2}
TOWN = {"name": "Hollin", "travel_turns": {"vault": 1}}
ADVENTURE_BODY = {"name": "The Sunken Vault", "town": TOWN, "dungeon_id": "vault"}
ALL_MONSTERS = {"rows": [{"roll_min": 1, "roll_max": 6, "contents": "monster", "treasure_chance_in_six": 3}]}
FIGHTER = {"name": "Brenna", "class_id": "fighter", "alignment": "lawful"}


def layout_stream(seed: int, number: int) -> RngStream:
    return RngStream.from_seed_material(seed, f"generation_layout:{number}")


def stocking_stream(seed: int, number: int) -> RngStream:
    return RngStream.from_seed_material(seed, f"generation_stocking:{number}")


def a_level(areas: int, number: int = 1) -> dict[str, Any]:
    """Return a level of one-cell areas in rows of 20."""
    cells = [AreaSpec(id=f"room-{i}", cells=((i % 20, i // 20),)) for i in range(areas)]
    level = LevelSpec(number=number, width=20, height=(areas + 19) // 20, entrance=(0, 0), areas=tuple(cells))
    return level.model_dump(mode="json")


def a_generated_level(seed: int = 3) -> LevelSpec:
    return generate_level(LayoutSettings(), stream=layout_stream(seed, 1)).level


def problem(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == code
    return body


def map_of(dungeon: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the geometry of each level of a dungeon, without the rooms' contents."""
    return [
        {
            "number": level["number"],
            "size": (level["width"], level["height"]),
            "edges": level["edges"],
            "areas": [(area["id"], area["name"], area["cells"]) for area in level["areas"]],
            "transitions": level["transitions"],
            "entrance": level["entrance"],
        }
        for level in dungeon["levels"]
    ]


# The dungeon design tables are tested with the other tables in tests/test_rules.py.

# POST /v1/generate/level


@pytest.mark.parametrize(("number", "arrival"), [(1, "edge"), (3, "anywhere")])
def test_a_level_is_what_osrlib_lays_out(client: TestClient, number: int, arrival: Literal["edge", "anywhere"]) -> None:
    body = {"layout": SMALL_LAYOUT | {"room_count": 3}, "number": number, "arrival": arrival, "seed": 41}
    response = client.post(LEVEL, json=body)
    assert response.status_code == 200
    expected = generate_level(
        LayoutSettings(width=12, height=12, room_count=3),
        stream=layout_stream(41, number),
        number=number,
        arrival=arrival,
    )
    assert response.json() == {"seed": 41, "generated": expected.model_dump(mode="json")}
    assert response.headers["link"] == '</v1/rules/license>; rel="license"'


def test_a_level_has_the_default_layout_when_the_body_is_empty(client: TestClient) -> None:
    generated = client.post(LEVEL, json={"seed": 2}).json()["generated"]
    assert generated == generate_level(LayoutSettings(), stream=layout_stream(2, 1)).model_dump(mode="json")
    assert len(generated["level"]["areas"]) == 13


def test_an_edge_level_is_the_one_level_of_a_dungeon(client: TestClient) -> None:
    level = client.post(LEVEL, json={"layout": SMALL_LAYOUT, "number": 4, "seed": 8}).json()["generated"]
    dungeon = client.post(DUNGEON, json={"layout": SMALL_LAYOUT, "top_level": 4, "seed": 8}).json()["generated"]
    assert dungeon["dungeon"]["levels"] == [level["level"]]
    assert dungeon["hidden_room_ids"] == [level["hidden_room_ids"]]


def test_a_level_at_each_limit_is_accepted(client: TestClient) -> None:
    response = client.post(LEVEL, json={"layout": {"width": 64, "height": 64, "room_count": 64}, "number": 100})
    assert response.status_code == 200
    assert len(response.json()["generated"]["level"]["areas"]) == 64
    assert response.json()["generated"]["level"]["number"] == 100


@pytest.mark.parametrize(
    ("body", "loc", "error_type"),
    [
        ({"layout": {"width": 65, "height": 64, "room_count": 13}}, ["body"], "server_limit"),
        ({"layout": {"width": 64, "height": 64, "room_count": 65}}, ["body"], "server_limit"),
        ({"number": 101}, ["body", "number"], "less_than_equal"),
        ({"number": 0}, ["body", "number"], "greater_than_equal"),
        ({"arrival": "middle"}, ["body", "arrival"], "literal_error"),
        ({"layout": {"width": 12, "height": 12, "room_count": 5}}, ["body", "layout"], "value_error"),
        ({"layout": {"width": 12.5}}, ["body", "layout", "width"], "int_type"),
        ({"layout": {"rooms": 4}}, ["body", "layout", "rooms"], "extra_forbidden"),
        ({"seed": -1}, ["body", "seed"], "greater_than_equal"),
        ({"Number": 2}, ["body", "Number"], "extra_forbidden"),
    ],
)
def test_a_level_over_a_limit_or_off_the_schema_is_a_validation_error(
    client: TestClient, body: dict[str, Any], loc: list[str], error_type: str
) -> None:
    error = problem(client.post(LEVEL, json=body), 422, "validation_error")["errors"][0]
    assert (error["loc"], error["type"]) == (loc, error_type)
    if error_type == "server_limit":
        assert "the server's limit is" in error["msg"]


# POST /v1/generate/dungeon


def test_a_dungeon_is_what_osrlib_lays_out(client: TestClient) -> None:
    body = {"layout": SMALL_LAYOUT, "levels": 3, "top_level": 2, "dungeon_id": "pit", "name": "The Pit", "seed": 5}
    response = client.post(DUNGEON, json=body)
    assert response.status_code == 200
    expected = generate_dungeon(
        LayoutSettings(width=12, height=12, room_count=2),
        dungeon_id="pit",
        streams=[layout_stream(5, number) for number in (2, 3, 4)],
        top_level=2,
        name="The Pit",
    )
    assert response.json() == {"seed": 5, "generated": expected.model_dump(mode="json")}
    assert [level["number"] for level in response.json()["generated"]["dungeon"]["levels"]] == [2, 3, 4]


def test_a_dungeon_has_one_level_named_dungeon_by_default(client: TestClient) -> None:
    dungeon = client.post(DUNGEON, json={"seed": 1}).json()["generated"]["dungeon"]
    assert (dungeon["id"], dungeon["name"], len(dungeon["levels"])) == ("dungeon", "", 1)


def test_the_adventure_sizes_are_osrlibs(player: TestClient) -> None:
    body = player.get(SIZES).json()
    assert body["items"] == [size.model_dump(mode="json") for size in ADVENTURE_SIZES.values()]
    assert [entry["size"] for entry in body["items"]] == ["small", "medium", "large"]
    assert player.get(SIZES, params={"limit": 1, "offset": 1}).json()["items"] == body["items"][1:2]


@pytest.mark.parametrize("size", ADVENTURE_SIZES)
def test_a_dungeon_at_a_sizes_settings_is_the_map_of_that_adventure(client: TestClient, size: str) -> None:
    [entry] = [entry for entry in client.get(SIZES).json()["items"] if entry["size"] == size]
    levels = entry["level_count"]
    common = {"top_level": 2, "dungeon_id": "vault", "seed": 77}
    body = {"layout": entry["layout"], "levels": levels}
    dungeon = client.post(DUNGEON, json=body | common | {"name": ADVENTURE_BODY["name"]}).json()["generated"]
    adventure = client.post(ADVENTURE, json=ADVENTURE_BODY | common | {"size": size}).json()
    assert map_of(dungeon["dungeon"]) == map_of(adventure["document"]["payload"]["dungeons"][0])
    assert dungeon["hidden_room_ids"] == adventure["hidden_room_ids"]
    assert len(dungeon["dungeon"]["levels"]) == levels


def test_a_dungeon_at_each_limit_is_accepted(client: TestClient) -> None:
    ten = {"layout": {"width": 20, "height": 20, "room_count": 7}, "levels": 10, "top_level": 100}
    response = client.post(DUNGEON, json=ten | {"dungeon_id": "d" * 64, "name": "n" * 200})
    assert response.status_code == 200
    assert [level["number"] for level in response.json()["generated"]["dungeon"]["levels"]] == list(range(100, 110))
    large = {"layout": {"width": 40, "height": 40, "room_count": 25}, "levels": 3}
    assert client.post(DUNGEON, json=large).status_code == 200
    widest = {"layout": {"width": 64, "height": 64, "room_count": 64}}
    assert client.post(DUNGEON, json=widest).status_code == 200


@pytest.mark.parametrize(
    ("body", "loc", "error_type"),
    [
        ({"levels": 11, "layout": {"width": 12, "height": 12, "room_count": 1}}, ["body", "levels"], "less_than_equal"),
        ({"levels": 4, "layout": {"width": 30, "height": 30, "room_count": 19}}, ["body"], "server_limit"),
        ({"layout": {"width": 100, "height": 41, "room_count": 13}}, ["body"], "server_limit"),
        ({"layout": {"width": 64, "height": 64, "room_count": 65}}, ["body"], "server_limit"),
        ({"levels": 0}, ["body", "levels"], "greater_than_equal"),
        ({"top_level": 101}, ["body", "top_level"], "less_than_equal"),
        ({"dungeon_id": ""}, ["body", "dungeon_id"], "string_too_short"),
        ({"dungeon_id": "d" * 65}, ["body", "dungeon_id"], "string_too_long"),
        ({"dungeon_id": "pit\n"}, ["body", "dungeon_id"], "string_control_character"),
        ({"name": "n" * 201}, ["body", "name"], "string_too_long"),
        ({"name": "The\x1b[2J Pit"}, ["body", "name"], "string_control_character"),
    ],
)
def test_a_dungeon_over_a_limit_or_off_the_schema_is_a_validation_error(
    client: TestClient, body: dict[str, Any], loc: list[str], error_type: str
) -> None:
    error = problem(client.post(DUNGEON, json=body), 422, "validation_error")["errors"][0]
    assert (error["loc"], error["type"]) == (loc, error_type)


# POST /v1/generate/stocked-level


def test_a_stocked_level_is_what_osrlib_stocks(client: TestClient) -> None:
    level = a_generated_level()
    landing = SlideLanding(dungeon_id="dungeon", level_number=2, position=(5, 5), facing=Direction.NORTH)
    traps = ["pit", "slide", "mist"]
    body = {
        "level": level.model_dump(mode="json"),
        "slide_landing": landing.model_dump(mode="json"),
        "trap_examples": traps,
        "seed": 12,
    }
    response = client.post(STOCKED, json=body)
    assert response.status_code == 200
    expected = stock_level(
        level,
        catalog=load_monsters(),
        stream=stocking_stream(12, 1),
        slide_landing=landing,
        trap_examples=tuple(traps),
    )
    assert response.json() == {"seed": 12, "stocked": expected.model_dump(mode="json")}
    rooms = response.json()["stocked"]["rooms"]
    assert {room["trap_example"] for room in rooms} - {None} <= set(traps)


def test_a_stocked_level_rolls_on_the_tables_in_the_request(client: TestClient) -> None:
    level = a_generated_level()
    table = load_encounter_tables().for_level(3)
    body = {
        "level": level.model_dump(mode="json"),
        "encounter_table": table.model_dump(mode="json"),
        "contents_table": ALL_MONSTERS,
        "seed": 4,
    }
    response = client.post(STOCKED, json=body)
    expected = stock_level(
        level,
        catalog=load_monsters(),
        stream=stocking_stream(4, 1),
        table=table,
        contents_table=StockingTable.model_validate(ALL_MONSTERS),
    )
    assert response.json()["stocked"] == expected.model_dump(mode="json")
    assert {room["stocked"]["contents"] for room in response.json()["stocked"]["rooms"]} == {"monster"}


def test_a_stocked_level_keeps_the_rooms_keyed_by_hand(client: TestClient) -> None:
    level = a_level(3)
    keyed = KeyedEncounter(monsters=(KeyedMonster(template_id="goblin", count_fixed=6),), hoard=True)
    level["areas"][1]["encounter"] = keyed.model_dump(mode="json")
    stocked = client.post(STOCKED, json={"level": level, "seed": 9}).json()["stocked"]
    assert stocked["level"]["areas"][1] == level["areas"][1]
    assert stocked["rooms"][1] == {"area_id": "room-1", "stocked": None, "trap_example": None}


def test_a_stocked_level_of_300_areas_is_accepted(client: TestClient) -> None:
    response = client.post(STOCKED, json={"level": a_level(300)})
    assert response.status_code == 200
    assert len(response.json()["stocked"]["rooms"]) == 300


@pytest.mark.parametrize(
    ("changes", "loc", "error_type"),
    [
        ({"level": a_level(301)}, ["body"], "server_limit"),
        ({"level": {"number": 1}}, ["body", "level", "width"], "missing"),
        ({"trap_examples": []}, ["body", "trap_examples"], "too_short"),
        ({"trap_examples": ["pit"] * 7}, ["body", "trap_examples"], "too_long"),
        ({"trap_examples": ["p" * 65]}, ["body", "trap_examples", 0], "string_too_long"),
        ({"contents_table": {"rows": []}}, ["body", "contents_table", "rows"], "too_short"),
        (
            {"slide_landing": {"dungeon_id": "", "level_number": 2, "position": [0, 0], "facing": "north"}},
            ["body", "slide_landing", "dungeon_id"],
            "string_too_short",
        ),
        ({"Seed": 1}, ["body", "Seed"], "extra_forbidden"),
    ],
)
def test_a_stocked_level_over_a_limit_or_off_the_schema_is_a_validation_error(
    client: TestClient, changes: dict[str, Any], loc: list[str | int], error_type: str
) -> None:
    error = problem(client.post(STOCKED, json={"level": a_level(2)} | changes), 422, "validation_error")["errors"][0]
    assert (error["loc"], error["type"]) == (loc, error_type)


def _table_with_an_unknown_monster() -> dict[str, Any]:
    table = load_encounter_tables().for_level(1).model_dump(mode="json")
    row = next(row for row in table["rows"] if row["entry"]["kind"] == "monster")
    row["entry"]["monster_ids"] = ["no_such_monster"]
    EncounterTable.model_validate(table)
    return table


@pytest.mark.parametrize(
    ("changes", "detail"),
    [
        ({"encounter_table": _table_with_an_unknown_monster()}, "no_such_monster"),
        (
            {"slide_landing": {"dungeon_id": "dungeon", "level_number": 1, "position": [0, 0], "facing": "north"}},
            "lower level",
        ),
        ({"trap_examples": ["pit", "trapdoor"]}, "trapdoor"),
        ({"trap_examples": ["slide"]}, "slide_landing"),
    ],
)
def test_arguments_osrlib_refuses_are_content_invalid_for_a_stocked_level(
    client: TestClient, changes: dict[str, Any], detail: str
) -> None:
    body = problem(client.post(STOCKED, json={"level": a_level(2)} | changes), 422, "content_invalid")
    assert detail in body["detail"]


def test_a_stocked_level_body_can_be_larger_than_a_small_body(client: TestClient) -> None:
    level = a_level(300)
    level["areas"][0]["description"] = "x" * 70_000
    response = client.post(STOCKED, json={"level": level})
    assert response.status_code == 200


# POST /v1/generate/room with a contents table


def test_a_room_rolls_on_the_contents_table_in_the_request(client: TestClient) -> None:
    for seed in range(10):
        response = client.post(
            "/v1/generate/room", json={"level_number": 2, "contents_table": ALL_MONSTERS, "seed": seed}
        )
        expected = stock_area(
            2,
            catalog=load_monsters(),
            stream=RngStreams(master_seed=seed).get("stocking"),
            contents_table=StockingTable.model_validate(ALL_MONSTERS),
        )
        assert response.json() == {"seed": seed, "room": expected.model_dump(mode="json")}
        assert response.json()["room"]["contents"] == "monster"


# POST /v1/generate/adventure


def test_an_adventure_is_what_osrlib_generates(client: TestClient) -> None:
    body = ADVENTURE_BODY | {
        "size": "medium",
        "top_level": 2,
        "setting": "temple",
        "contents_table": ALL_MONSTERS,
        "trap_examples": ["pit", "gas"],
        "lairs": False,
        "seed": 2026,
    }
    response = client.post(ADVENTURE, json=body)
    assert response.status_code == 200
    generated = generate_adventure(
        name="The Sunken Vault",
        town=TownSpec.model_validate(TOWN),
        seed=2026,
        size="medium",
        top_level=2,
        setting="temple",
        dungeon_id="vault",
        contents_table=StockingTable.model_validate(ALL_MONSTERS),
        trap_examples=("pit", "gas"),
        lairs=False,
    )
    assert response.json() == {
        "seed": 2026,
        "document": adventure_document(generated.adventure),
        "setting": generated.setting.model_dump(mode="json"),
        "levels": [level.model_dump(mode="json") for level in generated.levels],
        "hidden_room_ids": [list(ids) for ids in generated.hidden_room_ids],
        "lair_room_ids": [None, None],
    }
    assert response.headers["link"] == '</v1/rules/license>; rel="license"'


def test_an_adventure_has_osrlibs_defaults(client: TestClient) -> None:
    body = client.post(ADVENTURE, json={"name": "Pit", "town": {"name": "Hollin"}, "seed": 7}).json()
    generated = generate_adventure(name="Pit", town=TownSpec(name="Hollin"), seed=7)
    assert body["document"] == adventure_document(generated.adventure)
    assert body["lair_room_ids"] == list(generated.lair_room_ids) != [None]
    payload = body["document"]["payload"]
    assert (payload["dungeons"][0]["id"], len(payload["dungeons"][0]["levels"])) == ("dungeon", 1)


def test_an_adventure_at_each_limit_is_accepted(client: TestClient) -> None:
    body = {"name": "n" * 200, "town": {"name": "Hollin"}, "top_level": 100, "dungeon_id": "d" * 64}
    response = client.post(
        ADVENTURE, json=body | {"trap_examples": ["falling_block", "gas", "mist", "pit", "scything_blade", "slide"]}
    )
    assert response.status_code == 200
    assert response.json()["document"]["payload"]["party"]["min_level"] == 100


@pytest.mark.parametrize(
    ("changes", "loc", "error_type"),
    [
        ({"name": ""}, ["body", "name"], "string_too_short"),
        ({"name": "n" * 201}, ["body", "name"], "string_too_long"),
        ({"name": "Vault\t"}, ["body", "name"], "string_control_character"),
        ({"size": "huge"}, ["body", "size"], "literal_error"),
        ({"top_level": 101}, ["body", "top_level"], "less_than_equal"),
        ({"setting": "s" * 65}, ["body", "setting"], "string_too_long"),
        ({"trap_examples": ["pit"] * 7}, ["body", "trap_examples"], "too_long"),
        ({"dungeon_id": "vault\x00"}, ["body", "dungeon_id"], "string_control_character"),
        ({"town": {"travel_turns": {"vault": 1}}}, ["body", "town", "name"], "missing"),
        ({"lairs": "maybe"}, ["body", "lairs"], "bool_parsing"),
    ],
)
def test_an_adventure_off_the_schema_is_a_validation_error(
    client: TestClient, changes: dict[str, Any], loc: list[str], error_type: str
) -> None:
    error = problem(client.post(ADVENTURE, json=ADVENTURE_BODY | changes), 422, "validation_error")["errors"][0]
    assert (error["loc"], error["type"]) == (loc, error_type)


ADVENTURE_REFUSALS = [
    ({"setting": "volcano"}, "volcano"),
    ({"trap_examples": ["pit", "trapdoor"]}, "trapdoor"),
    ({"trap_examples": ["slide"]}, "only the slide"),
    ({"town": {"name": "Hollin", "travel_turns": {"crypt": 2}}}, "crypt"),
]


@pytest.mark.parametrize(("changes", "detail"), ADVENTURE_REFUSALS)
def test_arguments_osrlib_refuses_are_content_invalid_for_an_adventure(
    client: TestClient, changes: dict[str, Any], detail: str
) -> None:
    assert detail in problem(client.post(ADVENTURE, json=ADVENTURE_BODY | changes), 422, "content_invalid")["detail"]


def test_an_adventure_osrlib_refuses_after_generating_it_is_an_internal_error(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    refused = ContentValidationError("the generated adventure is invalid")
    with (
        TestClient(create_app(settings), base_url=LOCAL_URL, raise_server_exceptions=False) as api,
        mock.patch("bxapi.generation.osr_generate_adventure", side_effect=refused),
    ):
        problem(api.post(ADVENTURE, json=ADVENTURE_BODY), 500, "internal_error")
        problem(api.post(STORED, json=ADVENTURE_BODY), 500, "internal_error")
        assert api.get("/v1/adventures").json()["total"] == len(builtin_adventures())
    assert "fails its own validation" in caplog.text


# Every new generate operation

GENERATORS = [
    (LEVEL, {"layout": SMALL_LAYOUT}),
    (DUNGEON, {"layout": SMALL_LAYOUT, "levels": 2}),
    (STOCKED, {"level": a_level(4)}),
    (ADVENTURE, ADVENTURE_BODY),
]


@pytest.mark.parametrize(("url", "body"), GENERATORS)
def test_the_same_seed_gives_the_same_body_and_no_seed_draws_one(
    client: TestClient, url: str, body: dict[str, Any]
) -> None:
    first = client.post(url, json=body | {"seed": 2026})
    assert first.status_code == 200
    assert first.json() == client.post(url, json=body | {"seed": 2026}).json()
    drawn = client.post(url, json=body).json()
    assert drawn["seed"] != 2026
    assert client.post(url, json=body | {"seed": drawn["seed"]}).json() == drawn


@pytest.mark.parametrize(("url", "body"), GENERATORS)
def test_a_player_can_generate_with_a_seed(player: TestClient, url: str, body: dict[str, Any]) -> None:
    response = player.post(url, json=body | {"seed": 5})
    assert (response.status_code, response.json()["seed"]) == (200, 5)
    assert player.post(url, json=body, headers={"Authorization": ""}).status_code == 401


def test_the_openapi_document_describes_the_new_operations(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    schemas = schema["components"]["schemas"]
    operations = {
        LEVEL: ("generate_level", "LevelResponse", "GeneratedLevel"),
        DUNGEON: ("generate_dungeon", "DungeonResponse", "GeneratedDungeon"),
        STOCKED: ("generate_stocked_level", "StockedLevelResponse", "StockedLevel"),
        ADVENTURE: ("generate_adventure", "GeneratedAdventureResponse", "AdventureDocument"),
        STORED: ("create_generated_adventure", "AdventureInfo", None),
    }
    for url, (operation_id, response_model, osrlib_type) in operations.items():
        operation = schema["paths"][url]["post"]
        assert operation["operationId"] == operation_id
        assert operation["summary"]
        assert "osrlib" in operation["description"]
        success = next(status for status in operation["responses"] if status.startswith("2"))
        ok = operation["responses"][success]["content"]["application/json"]["schema"]
        assert ok == {"$ref": f"#/components/schemas/{response_model}"}
        if osrlib_type is not None:
            assert osrlib_type in str(schemas[response_model])
    assert schemas["AdventureDocument"]["properties"]["payload"]["$ref"] == "#/components/schemas/Adventure"
    for model in (
        "LevelRequest",
        "LevelResponse",
        "DungeonRequest",
        "DungeonResponse",
        "StockedLevelRequest",
        "StockedLevelResponse",
        "GenerateAdventureRequest",
        "GeneratedAdventureResponse",
        "CreateGeneratedAdventureRequest",
        "AdventureDocument",
    ):
        for name, prop in schemas[model]["properties"].items():
            described = prop.get("description") or any(branch.get("description") for branch in prop.get("anyOf", []))
            assert described, f"{model}.{name}"


# POST /v1/adventures/generate


def test_a_referees_stored_adventure_is_the_one_generate_returns(referee: TestClient) -> None:
    body = ADVENTURE_BODY | {"size": "medium", "seed": 31}
    generated = referee.post(ADVENTURE, json=body).json()
    response = referee.post(STORED, json=body)
    assert response.status_code == 201
    info = response.json()
    assert "link" not in response.headers
    assert "seed" not in info
    assert info["id"].startswith("adv_") and info["builtin"] is False
    assert info["dungeons"] == [{"id": "vault", "name": "The Sunken Vault"}]
    assert info["party"] == {"min_level": 1, "max_level": 2, "min_size": None, "max_size": None}
    assert referee.get(f"/v1/adventures/{info['id']}/document").json() == generated["document"]
    assert referee.get(f"/v1/adventures/{info['id']}").json() == info


def test_a_player_can_store_a_generated_adventure_without_a_seed(
    player: TestClient, referee: TestClient, other: TestClient
) -> None:
    before = player.get("/v1/meta").json()["storage"]["used_bytes"]
    response = player.post(STORED, json=ADVENTURE_BODY)
    assert response.status_code == 201
    adventure_id = response.json()["id"]
    assert player.get("/v1/meta").json()["storage"]["used_bytes"] > before + 10_000
    problem(player.get(f"/v1/adventures/{adventure_id}/document"), 403, "referee_required")
    assert referee.get(f"/v1/adventures/{adventure_id}/document").status_code == 200
    assert adventure_id in [item["id"] for item in player.get("/v1/adventures").json()["items"]]
    problem(other.get(f"/v1/adventures/{adventure_id}"), 404, "not_found")
    assert player.delete(f"/v1/adventures/{adventure_id}").status_code == 204
    assert player.get("/v1/meta").json()["storage"]["used_bytes"] == before


def test_a_player_who_sends_a_seed_gets_403_and_nothing_is_stored(player: TestClient) -> None:
    problem(player.post(STORED, json=ADVENTURE_BODY | {"seed": 1}), 403, "referee_required")
    assert player.get("/v1/adventures").json()["total"] == len(builtin_adventures())


@pytest.mark.parametrize(("changes", "detail"), ADVENTURE_REFUSALS)
def test_a_refused_generation_stores_nothing(client: TestClient, changes: dict[str, Any], detail: str) -> None:
    assert detail in problem(client.post(STORED, json=ADVENTURE_BODY | changes), 422, "content_invalid")["detail"]
    assert client.get("/v1/adventures").json()["total"] == len(builtin_adventures())


def test_a_stored_adventure_off_the_schema_is_a_validation_error(client: TestClient) -> None:
    error = problem(client.post(STORED, json=ADVENTURE_BODY | {"top_level": 101}), 422, "validation_error")
    assert error["errors"][0]["loc"] == ["body", "top_level"]


def test_a_full_client_gets_507_before_the_server_generates_anything(
    keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    referee = make_client(keyed_settings.model_copy(update={"max_client_bytes": 1_000}), REFEREE_KEY)
    assert referee.post(STORED, json=ADVENTURE_BODY).status_code == 201
    with mock.patch("bxapi.generation.osr_generate_adventure", side_effect=AssertionError("generated")) as osrlib:
        problem(referee.post(STORED, json=ADVENTURE_BODY), 507, "storage_full")
        assert not osrlib.called
    assert referee.get("/v1/adventures").json()["total"] == len(builtin_adventures()) + 1


def test_a_session_plays_a_generated_stored_adventure(referee: TestClient) -> None:
    adventure = referee.post(STORED, json=ADVENTURE_BODY | {"seed": 3}).json()
    character = referee.post("/v1/characters", json=FIGHTER).json()
    session = referee.post("/v1/sessions", json={"adventure_id": adventure["id"], "character_ids": [character["id"]]})
    assert session.status_code == 201, session.text
    assert referee.delete(f"/v1/adventures/{adventure['id']}").status_code == 204
    command = {"command_type": "enter_dungeon", "dungeon_id": "vault"}
    outcome = referee.post(f"/v1/sessions/{session.json()['id']}/commands", json=command).json()
    assert outcome["accepted"] is True, outcome["rejections"]
    assert outcome["events"][0]["location_id"] == "vault"


def test_the_document_from_generate_uploads_unchanged(
    make_client: Callable[..., TestClient], keyed_settings: Settings
) -> None:
    referee = make_client(keyed_settings, REFEREE_KEY)
    player = make_client(keyed_settings, PLAYER_KEY)
    document = player.post(ADVENTURE, json=ADVENTURE_BODY | {"size": "large", "seed": 99}).json()["document"]
    uploaded = player.post("/v1/adventures", json=document)
    assert uploaded.status_code == 201, uploaded.text
    assert (uploaded.json()["unknown_fields"], uploaded.json()["unknown_field_count"]) == ([], 0)
    assert referee.get(f"/v1/adventures/{uploaded.json()['id']}/document").json() == document
    validated = referee.post("/v1/adventures/validate", json=document).json()
    assert (validated["valid"], validated["unknown_fields"], validated["unknown_field_count"]) == (True, [], 0)
