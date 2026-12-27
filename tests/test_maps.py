"""Loading a setting, reading a placement, and putting an adventure on a map."""

import copy
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from osrlib.crawl.adventure import AdventurePlacement, Setting
from osrlib.errors import ContentValidationError, SaveVersionError
from osrlib.persistence import save_setting
from pydantic import ValidationError

from bxapi.adventures import MAX_UNKNOWN_FIELDS, adventure_document, unknown_fields
from bxapi.auth import Principal
from bxapi.db import Database
from bxapi.errors import MAX_DETAIL_LENGTH, ApiError, PayloadValidationError, Problem
from bxapi.maps import (
    SentPlacement,
    campaign_setting,
    find_adventure_and_placement,
    find_bundled_setting,
    find_setting,
    inspect_placement,
    inspect_setting,
    parse_setting,
    unknown_map_fields,
)
from bxapi.models import RequestModel
from bxapi.settings import Role

from .support.adventures import BARROW_ID, MARSH

REFEREE = Principal(client="game", role=Role.REFEREE)
PLAYER = Principal(client="game", role=Role.PLAYER)
OTHER = Principal(client="other", role=Role.REFEREE)

assert MARSH.setting is not None and MARSH.placement is not None
SETTING: Setting = MARSH.setting
PLACEMENT: AdventurePlacement = MARSH.placement


class Place(RequestModel):
    placement: SentPlacement


@pytest.fixture
def db(tmp_path: Path) -> Any:
    database = Database(str(tmp_path / "maps.db"))
    yield database
    database.close()


def document(**changes: Any) -> dict[str, Any]:
    """Return the marsh's setting document with fields of its payload changed."""
    made: dict[str, Any] = json.loads(json.dumps(save_setting(SETTING)))
    made["payload"] |= changes
    return made


def placement(**hall: Any) -> dict[str, Any]:
    """Return the marsh's placement as JSON with fields of the hall's changed."""
    made = PLACEMENT.model_dump(mode="json")
    made["dungeons"]["hall"] |= hall
    return made


def refused(call: Callable[[], object], status: int, code: str) -> Problem:
    with pytest.raises(ApiError) as caught:
        call()
    problem = caught.value.problem()
    assert (problem.status, problem.code) == (status, code)
    return problem


# Settings


def test_a_stored_setting_is_loaded_for_its_client(db: Database) -> None:
    row = db.insert_setting("game", name=SETTING.name, info={}, document=document())
    for caller in (REFEREE, PLAYER):
        assert find_setting(db, caller, row.id) == SETTING
    for caller, setting_id in ((OTHER, row.id), (REFEREE, "set_none")):
        problem = refused(lambda caller=caller, wanted=setting_id: find_setting(db, caller, wanted), 404, "not_found")
        assert (problem.resource, problem.id) == ("setting", setting_id)


def test_a_stored_setting_that_osrlib_refuses_tells_only_a_referee_why(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    broken = document()
    broken["payload"]["towns"][0]["at"] = "0909"
    row = db.insert_setting("game", name="Broken", info={}, document=broken)
    with caplog.at_level(logging.WARNING, logger="bxapi"):
        told = refused(lambda: find_setting(db, REFEREE, row.id), 422, "content_invalid")
        kept = refused(lambda: find_setting(db, PLAYER, row.id), 422, "content_invalid")
    assert "0909" in told.detail
    assert len(caplog.messages) == 2
    assert all(f"setting {row.id}" in line and "0909" in line for line in caplog.messages)
    assert row.id not in told.model_dump_json()
    assert all(secret not in kept.model_dump_json() for secret in (row.id, "Broken", "alder", "0909"))


def test_a_setting_document_gets_every_check() -> None:
    assert parse_setting(document()) == SETTING
    draft = document(towns=[])
    with pytest.raises(ContentValidationError):
        parse_setting(draft)
    with pytest.raises(ContentValidationError, match="control character"):
        parse_setting(document(name="The\tMarsh"))
    with pytest.raises(ContentValidationError):
        parse_setting(document() | {"kind": "adventure"})
    with pytest.raises(SaveVersionError):
        parse_setting(document() | {"schema_version": 999})


def test_a_malformed_setting_lists_its_problems_and_keeps_the_message_short() -> None:
    wrong = document(name=7, towns="x" * 5000)
    with pytest.raises(PayloadValidationError) as caught:
        parse_setting(wrong)
    assert len(str(caught.value)) <= MAX_DETAIL_LENGTH
    assert {error.loc[0] for error in caught.value.errors} == {"name", "towns"}


def test_an_adventure_gives_a_campaign_the_map_that_it_includes(db: Database) -> None:
    stored = db.insert_adventure("game", name=MARSH.name, info={}, document=adventure_document(MARSH))
    assert find_bundled_setting(db, REFEREE, stored.id) == SETTING
    assert "no map" in refused(lambda: find_bundled_setting(db, REFEREE, BARROW_ID), 422, "content_invalid").detail
    refused(lambda: find_bundled_setting(db, OTHER, stored.id), 404, "not_found")


def test_a_campaigns_map_comes_from_either_field_and_only_for_a_referee(db: Database) -> None:
    row = db.insert_setting("game", name=SETTING.name, info={}, document=document())
    stored = db.insert_adventure("game", name=MARSH.name, info={}, document=adventure_document(MARSH))
    assert campaign_setting(db, REFEREE, setting_id=row.id, map_adventure_id=None) == SETTING
    assert campaign_setting(db, REFEREE, setting_id=None, map_adventure_id=stored.id) == SETTING
    assert campaign_setting(db, PLAYER, setting_id=None, map_adventure_id=None) is None
    # A player gets the same answer for a map that exists and one that doesn't.
    for fields in ({"setting_id": row.id}, {"setting_id": "set_none"}, {"map_adventure_id": stored.id}):
        both: dict[str, Any] = {"setting_id": None, "map_adventure_id": None} | fields
        refused(lambda both=both: campaign_setting(db, PLAYER, **both), 403, "referee_required")


# Unknown fields


def test_a_misspelled_field_in_a_placement_is_found_and_refused() -> None:
    sent = Place.model_validate({"placement": placement(chated=False)}).placement
    assert (sent.placement, sent.unknown_field_count) == (PLACEMENT, 1)
    assert [field.location for field in sent.unknown_fields] == ["dungeons.hall.chated"]
    problem = refused(sent.known, 422, "content_invalid")
    assert "dungeons.hall.chated" in problem.detail and problem.errors is not None
    assert [(error.loc, error.type) for error in problem.errors] == [
        (["dungeons", "hall", "chated"], "extra_forbidden")
    ]


def test_a_placement_that_osrlib_defines_is_returned() -> None:
    sent = Place.model_validate({"placement": placement()}).placement
    assert (sent.known(), sent.unknown_fields, sent.unknown_field_count) == (PLACEMENT, (), 0)
    assert Place(placement=sent).placement is sent
    assert Place.model_validate({"placement": PLACEMENT}).placement.known() == PLACEMENT


def test_a_kind_in_a_placement_hides_no_other_unknown_field() -> None:
    for kind in ("setting", "adventure", "placement"):
        sent = Place.model_validate({"placement": placement(chated=False) | {"kind": kind, "payload": {}}}).placement
        found = {field.location for field in sent.unknown_fields}
        assert found == {"kind", "payload", "dungeons.hall.chated"}


def test_a_refusal_of_many_unknown_fields_stays_short() -> None:
    many = {f"{number}-{'x' * 300}": 1 for number in range(MAX_UNKNOWN_FIELDS + 50)}
    sent = Place.model_validate({"placement": placement() | many}).placement
    assert (len(sent.unknown_fields), sent.unknown_field_count) == (MAX_UNKNOWN_FIELDS, MAX_UNKNOWN_FIELDS + 50)
    problem = refused(sent.known, 422, "content_invalid")
    assert problem.error_count == MAX_UNKNOWN_FIELDS + 50
    assert problem.errors is not None and len(problem.errors) == 20
    assert len(problem.detail) <= MAX_DETAIL_LENGTH and "and 145 more" in problem.detail


def test_a_malformed_address_is_an_error_in_the_request() -> None:
    with pytest.raises(ValidationError) as caught:
        Place.model_validate({"placement": placement(at="nowhere")})
    assert caught.value.errors()[0]["loc"] == ("placement", "dungeons", "hall", "at")


def test_the_schema_of_a_sent_placement_is_osrlibs() -> None:
    class Osrlib(RequestModel):
        placement: AdventurePlacement

    ours, theirs = Place.model_json_schema(), Osrlib.model_json_schema()
    assert ours["$defs"] == theirs["$defs"] and ours["properties"] == theirs["properties"]


def test_unknown_fields_of_a_setting_match_those_of_the_same_map_in_an_adventure() -> None:
    payload = document(climate="wet")["payload"]
    payload["region"]["weather"] = "rain"
    found, count = unknown_map_fields(payload, "setting")
    assert ({field.location for field in found}, count) == ({"climate", "region.weather"}, 2)
    adventure: Any = copy.deepcopy(adventure_document(MARSH)["payload"])
    adventure["setting"] = payload
    assert {field.location for field in unknown_fields(adventure)[0]} == {
        f"setting.{field.location}" for field in found
    }


# Checking a document or a placement for a response


def test_a_checked_setting_has_its_unknown_fields_whether_or_not_osrlib_accepts_it() -> None:
    found = inspect_setting(document(climate="wet"))
    assert (found.setting, found.refusal, found.unknown_field_count) == (SETTING, None, 1)
    off_the_map = [document()["payload"]["towns"][0] | {"at": "0909"}]
    for changes, errors in (({"towns": off_the_map}, 0), ({"towns": []}, 1), ({"name": 7}, 1)):
        found = inspect_setting(document(climate="wet", **changes))
        assert found.setting is None and found.refusal is not None
        assert (found.refusal.code, found.refusal.error_count) == ("content_invalid", errors)
        assert len(found.refusal.errors) == errors and found.refusal.detail
        assert [field.location for field in found.unknown_fields] == ["climate"]


def test_a_checked_setting_from_a_newer_osrlib_or_of_another_kind_has_no_unknown_fields() -> None:
    for envelope, code in (({"schema_version": 999}, "version_unsupported"), ({"kind": "party"}, "content_invalid")):
        found = inspect_setting(document(climate="wet") | envelope)
        assert found.refusal is not None and found.refusal.code == code
        assert (found.setting, found.unknown_fields, found.unknown_field_count) == (None, (), 0)


def test_a_document_without_an_engine_version_is_a_setting_and_is_stored_as_sent(db: Database) -> None:
    made = document()
    del made["engine_version"]
    assert parse_setting(made) == SETTING and inspect_setting(made).refusal is None
    row = db.insert_setting("game", name=SETTING.name, info={}, document=made)
    assert row.engine_version == "" and db.get_setting_document("game", row.id) == made
    assert find_setting(db, REFEREE, row.id) == SETTING


def _stored(
    db: Database, adventure: dict[str, Any] | None = None, setting: dict[str, Any] | None = None
) -> dict[str, str]:
    plain: Any = adventure_document(MARSH.model_copy(update={"setting": None, "placement": None}))
    return {
        "adventure_id": db.insert_adventure("game", name="A", info={}, document=adventure or plain).id,
        "setting_id": db.insert_setting("game", name="S", info={}, document=setting or document()).id,
    }


def test_an_adventure_is_checked_at_a_placement_on_a_setting(db: Database) -> None:
    ids = _stored(db)
    found = inspect_placement(db, REFEREE, **ids, placement=PLACEMENT)
    assert (found.adventure, found.refusal) == (MARSH, None)
    # The setting replaces a map that the adventure includes.
    other = _stored(db, adventure_document(MARSH), document(name="The Green Marsh"))
    found = inspect_placement(db, REFEREE, **other, placement=PLACEMENT)
    assert found.adventure is not None and found.adventure.setting is not None
    assert found.adventure.setting.name == "The Green Marsh"


def test_a_place_off_the_map_is_a_refusal_that_names_the_dungeon(db: Database) -> None:
    sent = placement()
    sent["dungeons"]["crypt"]["at"] = "0909"
    off_the_map = Place.model_validate({"placement": sent}).placement.placement
    found = inspect_placement(db, REFEREE, **_stored(db), placement=off_the_map)
    assert found.adventure is None and found.refusal is not None
    assert found.refusal.code == "content_invalid" and "crypt" in found.refusal.detail


def test_stored_content_that_osrlib_refuses_is_a_refusal_and_a_missing_id_is_an_error(db: Database) -> None:
    broken: Any = adventure_document(MARSH)
    broken["payload"]["name"] = 7
    newer = document() | {"schema_version": 999}
    for ids, code in (
        (_stored(db, adventure=broken), "content_invalid"),
        (_stored(db, setting=document(towns=[])), "content_invalid"),
        (_stored(db, setting=newer), "version_unsupported"),
    ):
        found = inspect_placement(db, REFEREE, **ids, placement=PLACEMENT)
        assert found.adventure is None and found.refusal is not None and found.refusal.code == code
    for missing in ({"adventure_id": "adv_none"}, {"setting_id": "set_none"}):
        ids = _stored(db, adventure=broken, setting=document(towns=[])) | missing
        problem = refused(lambda ids=ids: inspect_placement(db, REFEREE, **ids, placement=PLACEMENT), 404, "not_found")
        assert problem.id in missing.values()


# The placement that an adventure includes


def test_an_adventure_is_found_with_the_unknown_fields_of_its_own_placement(db: Database) -> None:
    made: Any = adventure_document(MARSH)
    made["payload"]["placement"]["dungeons"]["vault"]["chated"] = False
    adventure, bundled = find_adventure_and_placement(db, REFEREE, _stored(db, adventure=made)["adventure_id"])
    assert adventure == MARSH and bundled is not None
    assert (bundled.placement, bundled.unknown_field_count) == (PLACEMENT, 1)
    assert [field.location for field in bundled.unknown_fields] == ["dungeons.vault.chated"]
    assert find_adventure_and_placement(db, REFEREE, BARROW_ID)[1] is None
    refused(lambda: find_adventure_and_placement(db, REFEREE, "adv_none"), 404, "not_found")
