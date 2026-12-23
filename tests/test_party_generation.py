"""Generated parties and renamed characters, compared with osrlib's `generate_party` for the same seed."""

import json
import sqlite3
from collections.abc import Callable
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, Character
from osrlib.core.effects import ActiveCondition, Condition
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.crawl import party_generation
from osrlib.crawl.adventure import PartySpec
from osrlib.crawl.party_generation import GeneratedParty

from bxapi.db import CharacterFields, Database, StorageFull
from bxapi.routers.characters import MAX_GENERATED_LEVEL
from bxapi.session_manager import MAX_PARTY_SIZE
from bxapi.settings import Settings

from .conftest import PLAYER_KEY
from .support.adventures import BARROW_ID, a_document
from .support.characters import FIGHTER, character_at, two_list_caster
from .support.sessions import ok, problem

GENERATE = "/v1/characters/generate-party"
SEED = 7
HOUSE_RULES = Ruleset(ability_score_method="4d6_drop_lowest", max_hp_at_first_level=True, hp_reroll_at_first_level=True)
STORED_KEYS = {"id", "name", "class_id", "level", "created_at", "character", "derived"}


def expected(*args: Any, ruleset: Ruleset | None = None, **choices: Any) -> GeneratedParty:
    """Return the party osrlib generates from `SEED`."""
    stream = RngStreams(master_seed=SEED).get(CHARACTER_CREATION_STREAM)
    return party_generation.generate_party(*args, ruleset=ruleset or Ruleset(), stream=stream, **choices)


def generate(client: TestClient, **body: Any) -> dict[str, Any]:
    return ok(client.post(GENERATE, json=body), 201)


def assert_same_party(found: dict[str, Any], wanted: GeneratedParty) -> None:
    """Check that a response has osrlib's characters and dice, in osrlib's order."""
    assert set(found) == {"alignment", "characters"}
    assert found["alignment"] == wanted.alignment
    assert len(found["characters"]) == len(wanted.members)
    for entry, member in zip(found["characters"], wanted.members, strict=True):
        assert entry["character"] == member.character.model_dump(mode="json")
        assert entry["rolls"] == member.model_dump(mode="json", exclude={"character"})
        assert (entry["name"], entry["class_id"], entry["level"]) == (
            member.character.name,
            member.character.class_id,
            member.character.level,
        )


def upload(client: TestClient, party: PartySpec) -> str:
    return ok(client.post("/v1/adventures", json=a_document(party=party)), 201)["id"]


def import_character(client: TestClient, character: Character) -> str:
    return ok(client.post("/v1/characters/import", json=character.to_document()), 201)["id"]


def create(client: TestClient) -> str:
    return ok(client.post("/v1/characters", json=FIGHTER), 201)["id"]


def total(client: TestClient) -> int:
    return client.get("/v1/characters").json()["total"]


# Generating a party


@pytest.mark.parametrize(
    ("body", "wanted"),
    [
        pytest.param({}, {}, id="no choices"),
        pytest.param({"count": 3, "level": 9}, {"count": 3, "level": 9}, id="count and level"),
        pytest.param({"adventure_id": BARROW_ID}, {}, id="an adventure with no party spec"),
        pytest.param(
            {"alignment": "chaotic", "names": ["Hild", "Wren"]},
            {"alignment": Alignment.CHAOTIC, "names": ["Hild", "Wren"]},
            id="alignment and names",
        ),
        pytest.param({"ruleset": HOUSE_RULES.model_dump(mode="json")}, {"ruleset": HOUSE_RULES}, id="house rules"),
    ],
)
def test_a_party_is_the_one_osrlib_generates(referee: TestClient, body: dict[str, Any], wanted: dict[str, Any]) -> None:
    assert_same_party(generate(referee, seed=SEED, **body), expected(**wanted))


def test_each_member_is_stored_as_a_character_and_can_start_a_session(player: TestClient, other: TestClient) -> None:
    members = ok(player.post(GENERATE), 201)["characters"]
    assert len(members) == 6
    for member in members:
        assert set(member) == STORED_KEYS | {"rolls"}
        stored = ok(player.get(f"/v1/characters/{member['id']}"))
        assert stored == {key: member[key] for key in STORED_KEYS}
        assert other.get(f"/v1/characters/{member['id']}").status_code == 404
    ids = [member["id"] for member in members]
    assert [item["id"] for item in player.get("/v1/characters").json()["items"]] == ids[::-1]
    session = ok(player.post("/v1/sessions", json={"adventure_id": BARROW_ID, "character_ids": ids}), 201)
    view = ok(player.get(f"/v1/sessions/{session['id']}/view"))
    assert [member["name"] for member in view["party"]] == [member["name"] for member in members]


def test_the_stored_document_is_the_osrlib_document(referee: TestClient, keyed_settings: Settings) -> None:
    members = generate(referee, seed=SEED, level=5, count=2)["characters"]
    db = Database(keyed_settings.database)
    rows = [db.get_character("game", member["id"]) for member in members]
    db.close()
    documents = [character.to_document() for character in expected(2, 5).characters]
    assert [row and row.document for row in rows] == documents


@pytest.mark.parametrize(
    ("spec", "size", "level"),
    [
        (PartySpec(min_level=3, max_level=5, min_size=4, max_size=8), 4, 3),
        (PartySpec(min_level=2, max_level=2, max_size=3), 3, 2),
        (PartySpec(min_level=20, max_level=30, min_size=1), 1, 14),
    ],
)
def test_an_adventure_decides_the_size_and_the_level_for_a_player(
    player: TestClient, referee: TestClient, spec: PartySpec, size: int, level: int
) -> None:
    adventure_id = upload(player, spec)
    assert [member["level"] for member in generate(player, adventure_id=adventure_id)["characters"]] == [level] * size
    assert_same_party(generate(referee, adventure_id=adventure_id, seed=SEED), expected(party_spec=spec))
    chosen = generate(referee, adventure_id=adventure_id, seed=SEED, count=2, level=1)
    assert_same_party(chosen, expected(2, 1, party_spec=spec))


def test_a_player_chooses_the_level_and_sees_it_in_the_list(player: TestClient) -> None:
    [member] = generate(player, level=9, count=1)["characters"]
    [summary] = player.get("/v1/characters").json()["items"]
    assert member["level"] == summary["level"] == 9


# Filling in a party


def test_new_characters_fill_in_around_the_stored_ones(referee: TestClient) -> None:
    friends = [character_at("Ash", "fighter", 2), character_at("Bree", "cleric", 1)]
    fallen = character_at("Cole", "thief", 1)
    fallen.conditions = (ActiveCondition(condition=Condition.DEAD),)
    ids = [import_character(referee, character) for character in (*friends, fallen)]
    before = [ok(referee.get(f"/v1/characters/{character_id}")) for character_id in ids]

    found = generate(referee, character_ids=ids, seed=SEED)
    assert_same_party(found, expected(members=[*friends, fallen]))
    assert len(found["characters"]) == 4
    assert {member["class_id"] for member in found["characters"]} >= {"magic_user", "thief"}
    assert [ok(referee.get(f"/v1/characters/{character_id}")) for character_id in ids] == before
    assert total(referee) == 7


def test_a_party_with_enough_characters_gets_none(player: TestClient) -> None:
    ash = create(player)
    assert generate(player, character_ids=[ash], count=0) == {"alignment": "lawful", "characters": []}
    assert generate(player, character_ids=[ash] * 6) == {"alignment": "lawful", "characters": []}
    assert total(player) == 1


# Refusals


def test_only_a_referee_chooses_the_seed(player: TestClient, referee: TestClient) -> None:
    problem(player.post(GENERATE, json={"seed": SEED}), 403, "referee_required")
    assert total(player) == 0
    generate(player, seed=None)
    generate(referee, seed=SEED)


def test_an_unknown_adventure_or_character_is_not_found(player: TestClient, other: TestClient) -> None:
    theirs = create(other)
    their_adventure = upload(other, PartySpec(min_level=1, max_level=1))
    for body, resource in (
        ({"adventure_id": their_adventure}, "adventure"),
        ({"adventure_id": "adv_missing"}, "adventure"),
        ({"character_ids": [theirs]}, "character"),
        ({"character_ids": ["chr_missing"]}, "character"),
    ):
        assert problem(player.post(GENERATE, json=body), 404, "not_found")["resource"] == resource
    assert total(player) == 0


@pytest.mark.parametrize(
    "body",
    [
        {"count": 0},
        {"count": -1},
        {"count": MAX_PARTY_SIZE + 1},
        {"count": "six"},
        {"level": 0},
        {"level": MAX_GENERATED_LEVEL + 1},
        {"character_ids": ["chr_x"] * (MAX_PARTY_SIZE + 1)},
        {"names": ["Hild"] * (MAX_PARTY_SIZE + 1)},
        {"names": [""]},
        {"names": ["   "]},
        {"names": ["\N{IDEOGRAPHIC SPACE}"]},
        {"names": ["x" * 101]},
        {"names": ["Hild\n"]},
        {"alignment": "good"},
        {"ruleset": {"ability_score_method": "2d6"}},
        {"party_spec": {"min_level": 9, "max_level": 9}},
    ],
)
def test_a_malformed_body_is_a_validation_error(referee: TestClient, body: dict[str, Any]) -> None:
    problem(referee.post(GENERATE, json=body), 422, "validation_error")
    assert total(referee) == 0


def test_the_level_limit_is_osrlibs() -> None:
    assert expected(1, MAX_GENERATED_LEVEL).characters[0].level == MAX_GENERATED_LEVEL
    for count, level in ((1, MAX_GENERATED_LEVEL + 1), (0, 1), (1, 0)):
        with pytest.raises(ValueError, match=r"count|level"):
            expected(count, level)


def test_a_party_has_at_most_20_members_with_the_ones_it_has(referee: TestClient) -> None:
    ash = create(referee)
    crowd = upload(referee, PartySpec(min_level=1, max_level=1, min_size=MAX_PARTY_SIZE + 1))
    for body in (
        {"count": MAX_PARTY_SIZE, "character_ids": [ash]},
        {"count": 1, "character_ids": [ash] * MAX_PARTY_SIZE},
        {"adventure_id": crowd},
    ):
        refused = problem(referee.post(GENERATE, json=body), 422, "party_invalid")
        assert str(MAX_PARTY_SIZE) in refused["detail"]
    assert total(referee) == 1
    # Without a count, only osrlib knows the size. With one, the server refuses the request before it calls osrlib.
    with mock.patch("bxapi.routers.characters.party_generation.generate_party") as called:
        body = {"count": MAX_PARTY_SIZE, "character_ids": [ash]}
        problem(referee.post(GENERATE, json=body), 422, "party_invalid")
    called.assert_not_called()
    assert len(generate(referee, count=MAX_PARTY_SIZE - 1, character_ids=[ash])["characters"]) == MAX_PARTY_SIZE - 1
    assert len(generate(referee, count=MAX_PARTY_SIZE)["characters"]) == MAX_PARTY_SIZE


# Storage


def test_a_party_is_stored_whole_or_not_at_all(
    keyed_settings: Settings, make_client: Callable[..., TestClient]
) -> None:
    client = make_client(keyed_settings.model_copy(update={"max_client_bytes": 10_000}), PLAYER_KEY)
    refused = problem(client.post(GENERATE), 507, "storage_full")
    assert (refused["used_bytes"], refused["max_bytes"]) == (0, 10_000)
    assert total(client) == 0
    assert client.get("/v1/meta").json()["storage"]["used_bytes"] == 0
    # As with any other document, the last one can pass the limit.
    assert len(generate(client, count=2)["characters"]) == 2


def test_the_database_counts_every_document_but_the_last() -> None:
    def named(name: str) -> CharacterFields:
        return CharacterFields(name=name, class_id="fighter", level=1, max_hp=8, document={"name": name})

    size = len(json.dumps({"name": "A"}, separators=(",", ":")))
    db = Database(":memory:", max_client_bytes=3 * size)
    with pytest.raises(StorageFull) as refused:
        db.insert_characters("game", [named(name) for name in "ABCD"])
    assert (refused.value.used_bytes, refused.value.max_bytes) == (0, 3 * size)
    assert db.list_characters("game", limit=10, offset=0).total == 0
    assert [row.name for row in db.insert_characters("game", [named(name) for name in "ABC"])] == ["A", "B", "C"]
    assert db.get_usage("game") == 3 * size
    assert db.insert_characters("game", []) == []
    with pytest.raises(StorageFull):
        db.insert_characters("game", [named("D")])
    db.close()


def test_a_retry_with_a_key_generates_one_party(player: TestClient) -> None:
    headers = {"Idempotency-Key": "party-1"}
    first = player.post(GENERATE, json={"count": 2}, headers=headers)
    again = player.post(GENERATE, json={"count": 2}, headers=headers)
    assert again.headers["idempotent-replayed"] == "true"
    assert again.json() == first.json()
    assert total(player) == 2


# Renaming


def test_a_rename_changes_the_name_and_nothing_else(player: TestClient, keyed_settings: Settings) -> None:
    [member] = generate(player, count=1)["characters"]
    path = f"/v1/characters/{member['id']}"
    before = ok(player.get(path))
    db = Database(keyed_settings.database)
    old = db.get_character("game", member["id"])
    renamed = ok(player.patch(path, json={"name": "Hild \N{GRINNING FACE}"}))
    new = db.get_character("game", member["id"])
    used = db.get_usage("game")
    db.close()

    assert renamed == before | {
        "name": "Hild \N{GRINNING FACE}",
        "character": before["character"] | {"name": "Hild \N{GRINNING FACE}"},
    }
    assert ok(player.get(path)) == renamed
    [summary] = player.get("/v1/characters").json()["items"]
    assert summary["name"] == renamed["name"]
    assert old is not None and new is not None
    assert new.document == old.document | {"payload": old.document["payload"] | {"name": renamed["name"]}}
    assert used == len(json.dumps(new.document, separators=(",", ":")))
    assert ok(player.patch(path, json={"name": renamed["name"]})) == renamed


def test_a_session_keeps_the_name_a_character_joined_with(player: TestClient) -> None:
    hild = create(player)
    start = {"adventure_id": BARROW_ID, "character_ids": [hild]}
    names = []
    first = player.post("/v1/sessions", json=start).json()
    ok(player.patch(f"/v1/characters/{hild}", json={"name": "Brenna"}))
    for session in (first, player.post("/v1/sessions", json=start).json()):
        names.append(ok(player.get(f"/v1/sessions/{session['id']}/view"))["party"][0]["name"])
    assert names == ["Hild", "Brenna"]


def test_a_rename_follows_the_rule_for_a_new_characters_name(player: TestClient) -> None:
    path = f"/v1/characters/{create(player)}"
    for body in (
        {"name": ""},
        {"name": "x" * 101},
        {"name": "Hild\x1b[2J"},
        {"name": None},
        {},
        {"name": "A", "level": 9},
    ):
        problem(player.patch(path, json=body), 422, "validation_error")
    assert ok(player.get(path))["name"] == "Hild"
    for name in ("x" * 100, "   "):
        assert ok(player.patch(path, json={"name": name}))["name"] == name


def test_another_clients_character_is_not_found(player: TestClient, other: TestClient) -> None:
    hild = create(player)
    refused = problem(other.patch(f"/v1/characters/{hild}", json={"name": "Mine"}), 404, "not_found")
    assert (refused["resource"], refused["id"]) == ("character", hild)
    problem(player.patch("/v1/characters/chr_missing", json={"name": "Mine"}), 404, "not_found")
    assert ok(player.get(f"/v1/characters/{hild}"))["name"] == "Hild"


def test_a_full_client_can_rename_a_character(keyed_settings: Settings, make_client: Callable[..., TestClient]) -> None:
    client = make_client(keyed_settings.model_copy(update={"max_client_bytes": 100}), PLAYER_KEY)
    hild = create(client)
    problem(client.post("/v1/characters", json=FIGHTER), 507, "storage_full")
    assert ok(client.patch(f"/v1/characters/{hild}", json={"name": "Hild the Bold"}))["name"] == "Hild the Bold"


def test_a_stored_character_osrlib_refuses_is_neither_renamed_nor_a_member(
    referee: TestClient, keyed_settings: Settings
) -> None:
    hild = create(referee)
    with sqlite3.connect(keyed_settings.database) as connection:
        connection.execute("UPDATE characters SET document = ? WHERE id = ?", (json.dumps(two_list_caster()), hild))
    problem(referee.patch(f"/v1/characters/{hild}", json={"name": "Brenna"}), 422, "content_invalid")
    problem(referee.post(GENERATE, json={"character_ids": [hild]}), 422, "content_invalid")
    [summary] = referee.get("/v1/characters").json()["items"]
    assert summary["name"] == "Hild"
