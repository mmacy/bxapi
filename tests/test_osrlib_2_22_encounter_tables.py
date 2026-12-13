"""Wandering monster tables on other dice, which osrlib 2.22.0 adds, through every route that takes one.

osrlib 2.22.0 gives an `EncounterTable` a `dice` expression and gives each row a `roll_max`, so a level can roll its
wandering monsters on a d6, a 2d6, or another die, the way printed adventures do. The built-in tables stay on a d20. The
server adds no logic for this, so the tests check that the documents, the stocking route, and a running session agree
with osrlib on the same input.
"""

import copy
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.rng import RngStream
from osrlib.core.tables import EncounterTable, EncounterTableRow, MonsterEncounterEntry
from osrlib.core.treasure import StockingTable
from osrlib.crawl.adventure import Adventure, TownSpec, find_unknown_fields
from osrlib.crawl.dungeon import AreaSpec, DungeonSpec, Edge, EdgeKind, LevelSpec, WanderingSpec, WanderingTable
from osrlib.crawl.stocking import stock_level
from osrlib.data import load_encounter_tables, load_monsters
from osrlib.errors import ContentValidationError

from bxapi.adventures import adventure_document, builtin_adventures

from .scenario import Scenario
from .test_sessions import ok, problem, roll_characters

ENCOUNTERS = "/v1/rules/tables/encounters"
STOCKED = "/v1/generate/stocked-level"
ALL_MONSTERS = {"rows": [{"roll_min": 1, "roll_max": 6, "contents": "monster", "treasure_chance_in_six": 3}]}

D6_ROWS = (
    ("Ghoul", "ghoul", 1, 3),
    ("Zombie", "zombie", 4, 5),
    ("Wight", "wight", 6, None),
)
TWO_D6_ROWS = (
    ("Ghoul", "ghoul", 2, 5),
    ("Zombie", "zombie", 6, 8),
    ("Wight", "wight", 9, 11),
    ("Wraith", "wraith", 12, None),
)


def a_table(dice: str = "1d6", rows: tuple[tuple[str, str, int, int | None], ...] = D6_ROWS) -> EncounterTable:
    """Return a level 1 table on `dice` whose rows are one monster each, in ranges."""
    return EncounterTable(
        id="crypt",
        label="Crypt",
        min_level=1,
        max_level=1,
        dice=dice,
        rows=tuple(
            EncounterTableRow(
                roll=low,
                roll_max=high,
                name=name,
                entry=MonsterEncounterEntry(kind="monster", monster_ids=(monster_id,)),
                count_dice="1d2",
            )
            for name, monster_id, low, high in rows
        ),
    )


def monster_ids(table: EncounterTable) -> set[str]:
    return {
        monster_id
        for row in table.rows
        if isinstance(row.entry, MonsterEncounterEntry)
        for monster_id in row.entry.monster_ids
    }


def the_crypt(table: EncounterTable | None, *, chance: int = 0) -> Adventure:
    """Return an adventure whose one level has `table` for its wandering monsters and checks them every turn."""
    # A level's own table is a `WanderingTable`, whose rows can have a condition, so convert the plain table.
    own = None if table is None else WanderingTable.model_validate(table.model_dump(serialize_as_any=True))
    wandering = WanderingSpec(chance_in_six=chance, interval_turns=1, table=own, enabled=own is not None)
    level = LevelSpec(
        number=1,
        width=2,
        height=1,
        entrance=(0, 0),
        wandering=wandering,
        edges={"1,0:west": Edge(kind=EdgeKind.OPEN)},
        areas=(AreaSpec(id="hall", name="Hall", description="An empty hall.", cells=((1, 0),)),),
    )
    return Adventure(
        name="The Crypt",
        town=TownSpec(name="Gravesend", travel_turns={"crypt": 1}),
        dungeons=(DungeonSpec(id="crypt", name="The Crypt", levels=(level,)),),
    )


def crypt_document(table: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the crypt's document, with `table` in place of the level's table when one is given."""
    document: dict[str, Any] = copy.deepcopy(adventure_document(the_crypt(a_table())))
    if table is not None:
        document["payload"]["dungeons"][0]["levels"][0]["wandering"]["table"] = table
    return document


def table_dict(**changes: Any) -> dict[str, Any]:
    return a_table().model_dump(mode="json") | changes


def rows_of(*ranges: tuple[int, int | None]) -> list[dict[str, Any]]:
    """Return table rows as the document writes them, each on a `giant_rat`, for the given `roll` and `roll_max`."""
    return [
        {
            "roll": low,
            "roll_max": high,
            "name": f"Row {low}",
            "entry": {"kind": "monster", "monster_ids": ["giant_rat"], "variant_dice": None},
            "count_dice": "1d2",
            "count_fixed": None,
        }
        for low, high in ranges
    ]


def test_every_built_in_table_is_rolled_on_a_d20_with_one_total_in_each_row(client: TestClient) -> None:
    tables = load_encounter_tables()
    body = ok(client.get(ENCOUNTERS))
    assert body == json.loads(tables.model_dump_json())
    assert len(body["tables"]) == len(tables.tables) == 6
    for table in body["tables"]:
        assert table["dice"] == "1d20"
        assert [row["roll"] for row in table["rows"]] == list(range(1, 21))
        assert [row["roll_max"] for row in table["rows"]] == [None] * 20


@pytest.mark.parametrize(
    ("dice", "rows"), [("1d6", D6_ROWS), ("2d6", TWO_D6_ROWS)], ids=["1d6 with ranges", "2d6 with ranges"]
)
def test_an_adventure_with_its_own_table_on_other_dice_is_valid_and_has_no_unknown_fields(
    player: TestClient, referee: TestClient, dice: str, rows: tuple[tuple[str, str, int, int | None], ...]
) -> None:
    table = a_table(dice, rows)
    document: dict[str, Any] = adventure_document(the_crypt(table))
    written = document["payload"]["dungeons"][0]["levels"][0]["wandering"]["table"]
    assert (written["dice"], [row["roll_max"] for row in written["rows"]]) == (dice, [row[3] for row in rows])
    assert find_unknown_fields(document["payload"]) == ()

    checked = ok(player.post("/v1/adventures/validate", json=document))
    assert checked["valid"] is True
    assert (checked["unknown_fields"], checked["unknown_field_count"]) == ([], 0)
    uploaded = ok(player.post("/v1/adventures", json=document), 201)
    assert (uploaded["unknown_fields"], uploaded["unknown_field_count"]) == ([], 0)
    assert ok(referee.get(f"/v1/adventures/{uploaded['id']}/document")) == document


REFUSED_TABLES: dict[str, tuple[dict[str, Any], str]] = {
    "gap in the rows": (table_dict(rows=rows_of((1, 2), (4, 6))), "no row covers 3"),
    "overlap between rows": (table_dict(rows=rows_of((1, 3), (3, 6))), "which an earlier row covers"),
    "row above the highest total": (table_dict(rows=rows_of((1, 6), (7, None))), "a row goes up to 7"),
    "row below the lowest total": (
        table_dict(dice="2d6", rows=rows_of((1, 4), (5, 12))),
        "below the lowest total",
    ),
    "dice with a modifier": (table_dict(dice="1d6+1"), "modifier"),
    "dice that can roll more than 100": (table_dict(dice="2d100", rows=rows_of((2, 200))), "can roll 200"),
    "die size osrlib doesn't accept": (table_dict(dice="1d7", rows=rows_of((1, 7))), "1d7"),
    "roll_max below roll": (table_dict(rows=rows_of((1, 3), (4, 3), (4, 6))), "below its roll"),
}
"""Tables osrlib 2.22.0 refuses, and a part of the reason it gives."""


@pytest.mark.parametrize(("table", "reason"), REFUSED_TABLES.values(), ids=REFUSED_TABLES.keys())
def test_a_table_osrlib_refuses_is_content_invalid_on_upload_and_validate(
    player: TestClient, table: dict[str, Any], reason: str
) -> None:
    with pytest.raises((ValueError, ContentValidationError)):
        EncounterTable.model_validate(table)
    document = crypt_document(table)
    refused = problem(player.post("/v1/adventures", json=document), 422, "content_invalid")
    assert reason in refused["detail"]
    checked = ok(player.post("/v1/adventures/validate", json=document))
    assert (checked["valid"], checked["code"]) == (False, "content_invalid")
    assert reason in checked["detail"]
    assert ok(player.get("/v1/adventures", params={"limit": 200}))["total"] == len(builtin_adventures())


def test_a_problem_longer_than_256_characters_is_cut_and_the_detail_stays_within_1000(player: TestClient) -> None:
    # osrlib's message quotes the table's id, so a long id pushes the reason past the cut.
    table = table_dict(id="t" * 400, rows=rows_of((1, 2), (4, 6)))
    for refused in (
        problem(player.post("/v1/adventures", json=crypt_document(table)), 422, "content_invalid")["detail"],
        ok(player.post("/v1/adventures/validate", json=crypt_document(table)))["detail"],
    ):
        assert len(refused) <= 1000
        first = refused.removeprefix("The document isn't a valid adventure. ").split("; ")[0]
        assert first.startswith("dungeons.0.levels.0.wandering.table: Value error, table 'tttt")
        assert len(first) == 256 and first.endswith("...")
        assert "no row covers" not in refused


def a_level_to_stock() -> dict[str, Any]:
    areas = [AreaSpec(id=f"room-{i}", cells=((i % 10, i // 10),)) for i in range(20)]
    level = LevelSpec(number=1, width=10, height=2, entrance=(0, 0), areas=tuple(areas))
    return level.model_dump(mode="json")


@pytest.mark.parametrize(
    ("dice", "rows"), [("1d6", D6_ROWS), ("2d6", TWO_D6_ROWS)], ids=["1d6 with ranges", "2d6 with ranges"]
)
def test_a_stocked_level_rolls_on_a_table_with_other_dice_as_osrlib_does(
    client: TestClient, dice: str, rows: tuple[tuple[str, str, int, int | None], ...]
) -> None:
    table = a_table(dice, rows)
    level = a_level_to_stock()
    body = {
        "level": level,
        "encounter_table": table.model_dump(mode="json"),
        "contents_table": ALL_MONSTERS,
        "seed": 17,
    }
    response = client.post(STOCKED, json=body)
    assert response.status_code == 200, response.text
    expected = stock_level(
        LevelSpec.model_validate(level),
        catalog=load_monsters(),
        stream=RngStream.from_seed_material(17, "generation_stocking:1"),
        table=table,
        contents_table=StockingTable.model_validate(ALL_MONSTERS),
    )
    assert response.json() == {"seed": 17, "stocked": expected.model_dump(mode="json")}

    # Every room holds one of the table's monsters, and the built-in table for level 1 has none of them, so the
    # request's table is the one that was rolled.
    appearing = {
        monster["template_id"]
        for area in response.json()["stocked"]["level"]["areas"]
        for monster in (area["encounter"] or {"monsters": []})["monsters"]
    }
    assert appearing and appearing <= monster_ids(table)
    assert monster_ids(table).isdisjoint(monster_ids(load_encounter_tables().for_level(1)))
    assert len(appearing) > 1


def test_a_wandering_check_in_play_rolls_on_the_levels_table(player: TestClient, referee: TestClient) -> None:
    table = a_table("2d6", TWO_D6_ROWS)
    adventure = the_crypt(table, chance=6)
    enter = {"command_type": "enter_dungeon", "dungeon_id": "crypt"}
    rest = {"command_type": "rest", "kind": "turn"}
    labels: set[str] = set()
    for seed in range(1, 9):
        play = Scenario(player, referee, roll_characters(), adventure=adventure, seed=seed)
        play.play(enter)
        outcome = play.accept(rest)
        started = [event for event in outcome["events"] if event["event_type"] == "encounter_started"]
        assert len(started) == 1, (seed, outcome["events"])
        assert set(started[0]["group_labels"]) <= {row[0].lower() for row in TWO_D6_ROWS}
        assert 1 <= started[0]["count"] <= 2
        labels.update(started[0]["group_labels"])
        assert play.view()["mode"] in ("encounter", "battle")
    assert len(labels) > 1
