import copy
from types import MappingProxyType

import pytest
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, create_character
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, find_unknown_fields
from osrlib.crawl.commands import EnterDungeon, SessionMode
from osrlib.crawl.interpreter import Interpreter
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.errors import ContentValidationError, SaveVersionError
from osrlib.versioning import SCHEMA_VERSION

from bxapi.adventures import (
    ADVENTURE_KIND,
    BUILTIN_PREFIX,
    MAX_UNKNOWN_FIELDS,
    adventure_document,
    adventure_payload,
    builtin_adventures,
    find_adventure,
    is_builtin,
    load_adventure,
    parse_adventure,
    unknown_fields,
)
from bxapi.app import create_app
from bxapi.auth import Principal
from bxapi.db import Database
from bxapi.errors import ApiError
from bxapi.settings import Role, Settings

GAME = Principal(client="game", role=Role.PLAYER)
OTHER = Principal(client="other", role=Role.PLAYER)


def _barrow_document() -> dict:
    return copy.deepcopy(dict(builtin_adventures()["builtin-barrow"].document))


def test_every_builtin_parses_and_has_a_prefixed_id() -> None:
    adventures = builtin_adventures()
    assert "builtin-barrow" in adventures
    assert list(adventures) == sorted(adventures)
    for adventure_id, builtin in adventures.items():
        assert is_builtin(adventure_id)
        assert adventure_id.startswith(BUILTIN_PREFIX)
        assert builtin.id == adventure_id
        assert builtin.document["kind"] == ADVENTURE_KIND
        assert isinstance(builtin.adventure, Adventure)


def test_builtins_are_loaded_once_and_read_only() -> None:
    assert builtin_adventures() is builtin_adventures()
    assert isinstance(builtin_adventures(), MappingProxyType)
    assert all(isinstance(builtin.document, MappingProxyType) for builtin in builtin_adventures().values())


def test_a_document_round_trips() -> None:
    barrow = builtin_adventures()["builtin-barrow"].adventure
    document = adventure_document(barrow)
    assert document["kind"] == ADVENTURE_KIND
    assert document["schema_version"] == SCHEMA_VERSION
    assert parse_adventure(document) == barrow


def test_the_two_steps_make_up_parse_adventure() -> None:
    document = _barrow_document()
    before = copy.deepcopy(document)
    payload = adventure_payload(document)
    # The barrow's document has osrlib's schema version 5, in which a quest ends the adventure when it's completed.
    expected = copy.deepcopy(document["payload"])
    expected["quests"][0]["wins_on"] = "completion"
    assert payload == expected
    assert document == before
    assert load_adventure(payload) == parse_adventure(document)
    with pytest.raises(ContentValidationError):
        adventure_payload(document | {"kind": "save"})
    with pytest.raises(SaveVersionError):
        adventure_payload(document | {"schema_version": SCHEMA_VERSION + 1})
    with pytest.raises(ContentValidationError):
        load_adventure({"name": 5})


def test_the_steps_that_share_a_payload_never_change_it() -> None:
    planted = _barrow_document()
    planted["payload"]["town"]["motto"] = "Stay out"
    planted["payload"]["dungeons"][0]["levels"][0]["areas"][0]["trap"] = {
        "kind": "room",
        "trigger": "enter",
        "effect": {"damage_dice": "1d6"},
        "target": "party",
    }
    refused = copy.deepcopy(planted)
    refused["payload"]["dungeons"][0]["levels"][0]["areas"][1]["encounter"] = {
        "monsters": [{"template_id": "no_such_monster", "count_fixed": 1}]
    }
    odd = _barrow_document()
    odd["payload"].update({"town": {"name": "T", "extra": [1]}, "dungeons": [5, {"id": "d", "levels": "x"}]})
    for document in (_barrow_document(), planted, refused, odd):
        payload = adventure_payload(document)
        snapshot = copy.deepcopy(payload)
        found = find_unknown_fields(payload)
        assert payload == snapshot
        assert unknown_fields(payload) == ([warning for warning in found[:MAX_UNKNOWN_FIELDS]], len(found))
        assert payload == snapshot
        try:
            load_adventure(payload)
        except ContentValidationError:
            pass
        assert payload == snapshot
        assert find_unknown_fields(payload) == found


def test_the_barrow_starts_a_session() -> None:
    barrow = builtin_adventures()["builtin-barrow"].adventure
    stream = RngStreams(master_seed=1).get(CHARACTER_CREATION_STREAM)
    hero = create_character(
        name="Hild", class_id="fighter", alignment=Alignment.LAWFUL, ruleset=Ruleset(), stream=stream
    ).character
    session = GameSession.new(Party(members=[hero]), barrow, seed=1)
    session.register_listener(Interpreter(session))
    assert session.execute(EnterDungeon(dungeon_id=barrow.dungeons[0].id)).accepted
    assert session.mode is SessionMode.EXPLORING


def test_another_kind_of_document_is_refused() -> None:
    document = _barrow_document() | {"kind": "save"}
    with pytest.raises(ContentValidationError):
        parse_adventure(document)


def test_a_newer_schema_version_is_refused() -> None:
    document = _barrow_document() | {"schema_version": SCHEMA_VERSION + 1}
    with pytest.raises(SaveVersionError):
        parse_adventure(document)


def test_a_malformed_payload_lists_each_problem() -> None:
    document = _barrow_document()
    del document["payload"]["town"]
    document["payload"]["dungeons"] = 5
    with pytest.raises(ContentValidationError) as refused:
        parse_adventure(document)
    assert "town" in str(refused.value)
    assert "dungeons" in str(refused.value)


def test_a_long_list_of_problems_is_cut_short() -> None:
    document = _barrow_document()
    document["payload"]["town"]["travel_turns"] = {f"{'d' * 500}{n}": "many" for n in range(5000)}
    with pytest.raises(ContentValidationError) as refused:
        parse_adventure(document)
    message = str(refused.value)
    assert len(message) <= 1000
    assert message.startswith("The document isn't a valid adventure.")


def test_the_problems_end_with_how_many_more_there_are() -> None:
    document = _barrow_document()
    document["payload"]["town"]["travel_turns"] = {f"d{n}": "many" for n in range(25)}
    with pytest.raises(ContentValidationError) as refused:
        parse_adventure(document)
    message = str(refused.value)
    assert len(message) <= 1000
    listed = message.removeprefix("The document isn't a valid adventure. ").split("; ")
    shown = len(listed) - 1
    assert 5 <= shown <= 20
    assert listed[-1] == f"and {25 - shown} more"


def test_a_long_kind_is_not_repeated_in_full() -> None:
    document = _barrow_document() | {"kind": "k" * 100_000}
    with pytest.raises(ContentValidationError) as refused:
        parse_adventure(document)
    assert len(str(refused.value)) <= 1000


def test_a_dangling_reference_is_refused() -> None:
    document = _barrow_document()
    document["payload"]["town"]["travel_turns"] = {"no-such-dungeon": 1}
    with pytest.raises(ContentValidationError):
        parse_adventure(document)


def test_is_builtin_reads_only_the_prefix() -> None:
    assert is_builtin("builtin-anything")
    assert not is_builtin("adv_abc")


def test_find_adventure_reads_builtins_and_the_clients_adventures() -> None:
    db = Database(":memory:")
    barrow = builtin_adventures()["builtin-barrow"].adventure
    stored = db.insert_adventure("game", name=barrow.name, info={}, document=_barrow_document())
    assert find_adventure(db, GAME, "builtin-barrow") is barrow
    assert find_adventure(db, OTHER, "builtin-barrow") is barrow
    assert find_adventure(db, GAME, stored.id) == barrow
    for principal, adventure_id in [(OTHER, stored.id), (GAME, "adv_missing"), (GAME, "builtin-missing")]:
        with pytest.raises(ApiError) as refused:
            find_adventure(db, principal, adventure_id)
        assert (refused.value.status, refused.value.code) == (404, "not_found")
        assert refused.value.extras == {"resource": "adventure", "id": adventure_id}
    db.close()


def test_a_broken_builtin_stops_the_app_from_building(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise ContentValidationError("builtin-broken: the town has no name")

    monkeypatch.setattr("bxapi.app.builtin_adventures", broken)
    with pytest.raises(ContentValidationError, match="builtin-broken"):
        create_app(settings)
