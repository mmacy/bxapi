import json

from fastapi.testclient import TestClient
from osrlib.core.events import Visibility
from osrlib.crawl.adventure import Adventure
from osrlib.crawl.dungeon import KeyedMonster
from osrlib.data import load_monsters

from bxapi.adventures import adventure_document

from .support.adventures import BARROW, barrow_with_guard_room
from .support.characters import roll_characters
from .support.sessions import TO_BATTLE, Oracle, ok, player_bodies, send, start, unhandled

GUARDS = BARROW.dungeons[0].levels[0].areas[0].encounter
assert GUARDS is not None
MIMIC = (
    load_monsters()
    .get("goblin")
    .model_copy(
        update={
            "id": "barrow_mimic",
            "name": "Mimic",
            "display_name": "mimic",
            "display_name_plural": "mimics",
            "family_id": "mimic",
            "categories": ("enchanted",),
            "appears_as": "goblin",
            "intro": "A mimic that wears a goblin's shape.",
        }
    )
)
"""A bundled monster with a goblin's statistics that the players see as a goblin until it dies."""
WARDEN = (
    load_monsters()
    .get("goblin")
    .model_copy(
        update={
            "id": "barrow_warden",
            "name": "Warden",
            "intro": "The baron's murdered brother, who guards the barrow out of guilt.",
            "player_intro": "A warden in grey mail bars the way.",
        }
    )
)
"""A bundled monster with no disguise, whose author wrote an `intro` for the referee and another for the players."""
DISGUISED = Adventure.model_validate(
    barrow_with_guard_room(
        encounter=GUARDS.model_copy(
            update={"monsters": (GUARDS.monsters[0].model_copy(update={"template_id": MIMIC.id, "count_fixed": 1}),)}
        )
    )
    .model_copy(update={"monsters": (MIMIC,)})
    .model_dump(mode="json")
)
"""The barrow with the mimic alone in its guard room."""
WARDED = Adventure.model_validate(
    barrow_with_guard_room(
        encounter=GUARDS.model_copy(
            update={"monsters": (GUARDS.monsters[0].model_copy(update={"template_id": WARDEN.id, "count_fixed": 1}),)}
        )
    )
    .model_copy(update={"monsters": (WARDEN,)})
    .model_dump(mode="json")
)
"""The barrow with the warden alone in its guard room."""
TRUE_NAMES = ("mimic", "enchanted")
"""Strings in the mimic's template that a player must not read while it lives. Its id contains the first."""

LEADER = KeyedMonster(template_id="goblin", count_fixed=1, hit_points=(7,))
LED = Adventure.model_validate(
    barrow_with_guard_room(
        encounter=GUARDS.model_copy(
            update={"monsters": (GUARDS.monsters[0].model_copy(update={"leader_line": 1}), LEADER), "in_lair": True}
        )
    ).model_dump(mode="json")
)
"""The barrow with goblins led by a goblin of 7 hit points, in their lair."""


def test_a_player_sees_a_disguise_until_the_creature_dies(player: TestClient, referee: TestClient) -> None:
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(DISGUISED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=DISGUISED)
    bodies = [player.get(f"/v1/adventures/{uploaded['id']}").text, player.get("/v1/adventures").text]
    for command in TO_BATTLE:
        outcome = send(player, session_id, command, include="view")
        assert unhandled(outcome) == unhandled(oracle.execute(command) | {"view": oracle.view()})
        bodies.append(json.dumps(outcome))
    [group] = outcome["view"]["encounter"]["groups"]
    goblin = load_monsters().get("goblin")
    assert (group["label"], group["label_plural"], group["family_id"], group["categories"]) == (
        "goblin",
        "goblins",
        goblin.family_id,
        list(goblin.categories),
    )
    # The players read the description of the creature they see, and the mimic's own stays with the referee.
    assert goblin.player_intro and group["intro"] == goblin.player_intro
    declarers = outcome["view"]["encounter"]["declarers"]
    declarations = [
        {"character_id": member, "action": "attack", "move": "close", "target_group_id": group["id"]}
        for member in declarers
    ]
    bodies.append(
        player.post(f"/v1/sessions/{session_id}/battle-round/preview", json={"declarations": declarations}).text
    )
    bodies.extend(player_bodies(player, session_id))
    living = "\n".join(bodies).lower()
    assert all(name not in living for name in TRUE_NAMES)
    # A referee reads the true template.
    [monster] = ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))["monsters"]
    assert (monster["template"]["id"], monster["template"]["appears_as"]) == (MIMIC.id, "goblin")

    # The test seed slays the mimic in the first round, and its death shows the players what it was.
    round_ = {"command_type": "resolve_battle_round", "declarations": declarations}
    slain = send(player, session_id, round_)
    assert slain == oracle.execute(round_)
    [index] = [index for index, event in enumerate(slain["events"]) if event["event_type"] == "monster_revealed"]
    revealed = slain["events"][index]
    assert revealed == {
        "code": "encounter.monster.revealed",
        "visibility": "player",
        "event_type": "monster_revealed",
        "monster_id": monster["id"],
        "group_id": group["id"],
        "family_id": "mimic",
        "display_name": "mimic",
        "display_name_plural": "mimics",
        "apparent_family_id": goblin.family_id,
        "categories": ["enchanted"],
    }
    assert slain["messages"][index] == f"{monster['id']} dies and reverts to its true form: mimic."
    assert slain["events"][index + 1]["event_type"] == "death"
    log = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))
    assert revealed in log["events"]
    # The template's id stays with the referee after the death too.
    assert MIMIC.id not in "\n".join(player_bodies(player, session_id))


def test_a_player_reads_the_intro_of_a_bundled_monster(player: TestClient, referee: TestClient) -> None:
    # osrlib shows a bundled template's `player_intro` to the players when the party meets the creature, and keeps its
    # `intro` for the referee. The server returns osrlib's view and events unchanged.
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(WARDED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=WARDED)
    # No player reads the text before the party meets the creature.
    before = [player.get(f"/v1/adventures/{uploaded['id']}").text, *player_bodies(player, session_id)]
    assert WARDEN.player_intro not in "\n".join(before)
    started = []
    for command in TO_BATTLE:
        outcome = send(player, session_id, command, include="view")
        assert unhandled(outcome) == unhandled(oracle.execute(command) | {"view": oracle.view()})
        started += [event for event in outcome["events"] if event["event_type"] == "encounter_started"]
    [opening] = started
    assert opening["group_intros"] == [WARDEN.player_intro]
    [group] = outcome["view"]["encounter"]["groups"]
    assert group["intro"] == WARDEN.player_intro
    assert WARDEN.intro not in "\n".join([*before, *player_bodies(player, session_id)])


def test_a_leader_line_and_a_lair_reach_no_player(player: TestClient, referee: TestClient) -> None:
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(LED)), 201)
    session_id = start(referee, adventure_id=uploaded["id"])["id"]
    oracle = Oracle(roll_characters(), adventure=LED)
    bodies = [player.get(f"/v1/adventures/{uploaded['id']}").text]
    for command in TO_BATTLE:
        outcome = send(player, session_id, command, include="view")
        assert unhandled(outcome) == unhandled(oracle.execute(command) | {"view": oracle.view()})
        bodies.append(json.dumps(outcome))
    assert [group["count"] for group in outcome["view"]["encounter"]["groups"]] == [2, 1]
    bodies.extend(player_bodies(player, session_id))
    for key in ("leader_line", "in_lair", "morale", '"line"', "hit_points"):
        assert all(key not in body for body in bodies)
    referee_view = ok(referee.get(f"/v1/sessions/{session_id}/referee-view"))
    [guards] = referee_view["dungeon_state"]["keyed_groups"]["barrow:1:guard_room"][:1]
    assert guards["line"] == 0
    assert oracle.view(Visibility.REFEREE)["adventure"]["dungeons"][0]["levels"][0]["areas"][0]["encounter"]["in_lair"]
