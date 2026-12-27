"""Look up the spells and classes available to a particular party."""

from fastapi.testclient import TestClient
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, create_character, party_to_document
from osrlib.core.classes import ClassDefinition
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.core.spells import SpellTemplate
from osrlib.crawl.commands import LeaveAdventure
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.data import load_classes, load_spells
from osrlib.persistence import save_game

from bxapi.adventures import adventure_document

from .support.adventures import BARROW, MARSH
from .support.characters import roll_characters
from .support.sessions import ok, problem, send, start, state

__all__ = []


def bundled_spell(source_id: str, spell_id: str, name: str) -> SpellTemplate:
    """Return a copy of a built-in spell under a new id and name, as an adventure bundles one."""
    return load_spells().get(source_id).model_copy(update={"id": spell_id, "name": name})


GLIMMER = bundled_spell("magic_missile", "glimmer", "Glimmer")
BALM = bundled_spell("cure_light_wounds", "balm", "Balm")
WITCH = load_classes().get("magic_user").model_copy(update={"id": "witch", "name": "Witch"})


def start_with_custom_content(referee: TestClient) -> tuple[str, ClassDefinition]:
    """Start a session whose adventure bundles two spells, with a witch who has one of them in her book.

    Returns the session's id and the definition of the witch's class.
    """
    adventure = BARROW.model_copy(update={"spells": (GLIMMER, BALM)})
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(adventure)), 201)
    hex_the_witch = create_character(
        name="Hex",
        class_id=WITCH.id,
        custom_class=WITCH,
        alignment=Alignment.NEUTRAL,
        ruleset=Ruleset(),
        stream=RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM),
        spell_catalog=load_spells().model_copy(update={"spells": (*load_spells().spells, GLIMMER)}),
        starting_spell_ids=[GLIMMER.id],
    ).character
    party = party_to_document([*roll_characters(), hex_the_witch])
    session = start(referee, adventure_id=uploaded["id"], party_document=party)
    return session["id"], hex_the_witch.definition


def test_a_session_serves_the_spells_its_player_view_names(player: TestClient, referee: TestClient) -> None:
    session_id, _ = start_with_custom_content(referee)
    names = ok(player.get(f"/v1/sessions/{session_id}/view"))["spell_names"]
    assert names == {GLIMMER.id: GLIMMER.name}
    for caller in (player, referee):
        served = ok(caller.get(f"/v1/sessions/{session_id}/rules/spells/{GLIMMER.id}"))
        assert served == GLIMMER.model_dump(mode="json")
    problem(player.get(f"/v1/rules/spells/{GLIMMER.id}"), 404, "not_found")
    # A spell the view doesn't name gets the same answer whether the adventure bundles it, osrlib has it, or neither.
    answers = []
    for spell_id in (BALM.id, "fire_ball", "no_such_spell"):
        for caller in (player, referee):
            found = problem(caller.get(f"/v1/sessions/{session_id}/rules/spells/{spell_id}"), 404, "not_found")
            assert (found["resource"], found["id"]) == ("spell", spell_id)
            answers.append(found["detail"].replace(spell_id, "<id>"))
    assert len(set(answers)) == 1


def test_a_session_serves_a_bundled_spell_once_a_member_could_prepare_it(
    player: TestClient, referee: TestClient
) -> None:
    session_id, _ = start_with_custom_content(referee)
    path = f"/v1/sessions/{session_id}/rules/spells/{BALM.id}"
    before = ok(player.get(f"/v1/sessions/{session_id}/view"))
    cleric = next(member for member in before["party"] if member["class_id"] == "cleric")
    assert cleric["preparable_spells"] == [] and BALM.id not in before["spell_names"]
    problem(player.get(path), 404, "not_found")
    # A cleric gets a first spell slot at 2nd level, and osrlib then lists the spells the cleric could prepare.
    award = {"command_type": "award_xp", "character_id": cleric["id"], "amount": 2500}
    assert send(referee, session_id, award)["accepted"]
    after = ok(player.get(f"/v1/sessions/{session_id}/view"))
    cleric = next(member for member in after["party"] if member["class_id"] == "cleric")
    assert cleric["level"] == 2 and BALM.id in cleric["preparable_spells"]
    assert after["spell_names"][BALM.id] == BALM.name and after["spell_levels"][BALM.id] == BALM.level
    assert set(cleric["preparable_spells"]) <= set(after["spell_names"])
    for caller in (player, referee):
        assert ok(caller.get(path)) == BALM.model_dump(mode="json")
    for spell_id in cleric["preparable_spells"]:
        ok(player.get(f"/v1/sessions/{session_id}/rules/spells/{spell_id}"))


def test_a_session_serves_the_classes_of_its_party(player: TestClient, referee: TestClient) -> None:
    session_id, witch = start_with_custom_content(referee)
    party = ok(player.get(f"/v1/sessions/{session_id}/view"))["party"]
    assert [member["class_id"] for member in party] == ["fighter", "cleric", WITCH.id]
    path = f"/v1/sessions/{session_id}/rules/classes"
    assert ok(player.get(f"{path}/{WITCH.id}")) == witch.model_dump(mode="json")
    assert ok(player.get(f"{path}/{WITCH.id}"))["name"] == party[2]["class_name"]
    assert ok(player.get(f"{path}/cleric")) == ok(player.get("/v1/rules/classes/cleric"))
    problem(player.get(f"/v1/rules/classes/{WITCH.id}"), 404, "not_found")
    for class_id in ("thief", "no_such_class"):
        found = problem(referee.get(f"{path}/{class_id}"), 404, "not_found")
        assert (found["resource"], found["id"]) == ("class", class_id)


def test_session_rules_change_nothing(player: TestClient, referee: TestClient) -> None:
    session_id, _ = start_with_custom_content(referee)
    before = state(player, session_id)
    ok(player.get(f"/v1/sessions/{session_id}/rules/spells/{GLIMMER.id}"))
    ok(player.get(f"/v1/sessions/{session_id}/rules/classes/{WITCH.id}"))
    assert state(player, session_id) == before


def test_a_session_serves_a_spell_the_party_brought_from_another_adventure(
    player: TestClient, referee: TestClient
) -> None:
    # No operation takes a party from one adventure to the next, so only a save that osrlib wrote has such a spell.
    witch = create_character(
        name="Hex",
        class_id="magic_user",
        alignment=Alignment.NEUTRAL,
        ruleset=Ruleset(),
        stream=RngStreams(master_seed=5).get(CHARACTER_CREATION_STREAM),
        spell_catalog=load_spells().model_copy(update={"spells": (*load_spells().spells, GLIMMER)}),
        starting_spell_ids=[GLIMMER.id],
    ).character
    first = GameSession.new(Party(members=[witch]), BARROW.model_copy(update={"spells": (GLIMMER,)}), seed=1)
    assert first.execute(LeaveAdventure()).accepted
    second = GameSession.new(first.hand_off().party_state, BARROW, seed=1)
    imported = ok(referee.post("/v1/saves/import", json=save_game(second)), 201)
    session_id = ok(player.post(f"/v1/saves/{imported['id']}/restore"), 201)["id"]
    [brought] = [spell for spell in ok(player.get(f"/v1/sessions/{session_id}/view"))["spell_names"] if "/" in spell]
    assert brought.startswith("@") and brought.endswith(f"/{GLIMMER.id}")
    for name in (brought, brought.replace("/", "%2F")):
        spell = ok(player.get(f"/v1/sessions/{session_id}/rules/spells/{name}"))
        assert (spell["id"], spell["name"]) == (brought, GLIMMER.name)
    problem(player.get(f"/v1/sessions/{session_id}/rules/spells/@nowhere/{GLIMMER.id}"), 404, "not_found")


def test_a_session_serves_a_spell_that_only_its_map_or_town_defines(player: TestClient, referee: TestClient) -> None:
    # osrlib finds the definition of a carried spell in the state of the map and the towns that are in play.
    flare = bundled_spell("magic_missile", "@mines/flare", "Flare").model_dump(mode="json")
    [ash, *_] = roll_characters()
    ash.spell_book = ("@mines/flare",)
    region = {"charted": [], "sites": {}}
    blocks = [
        (MARSH, ("regions", "marsh")),
        (MARSH, ("towns", "marsh:alder")),
        (BARROW, ("towns", "the-barrow-of-the-forgotten-king")),
    ]
    for adventure, (kind, key) in blocks:
        document = save_game(GameSession.new(Party(members=[ash.model_copy(deep=True)]), adventure, seed=1))
        setting_state = document["payload"]["setting_state"]
        if kind == "towns":
            assert list(setting_state["towns"]) == [key]
        # A spell of a place that isn't in play stays out of reach.
        setting_state.setdefault("regions", {})["elsewhere"] = region | {"spells": [flare | {"id": "@far/flare"}]}
        setting_state[kind].setdefault(key, dict(region))["spells"] = [flare]
        imported = ok(referee.post("/v1/saves/import", json=document), 201)
        session_id = ok(player.post(f"/v1/saves/{imported['id']}/restore"), 201)["id"]
        assert "@mines/flare" in ok(player.get(f"/v1/sessions/{session_id}/view"))["spell_names"]
        path = f"/v1/sessions/{session_id}/rules/spells"
        assert ok(player.get(f"{path}/@mines/flare")) == flare
        problem(player.get(f"{path}/@far/flare"), 404, "not_found")
