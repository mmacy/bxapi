from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, create_character, party_to_document
from osrlib.core.clock import TimeUnit
from osrlib.core.effects import Condition, EffectDefinition
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure
from osrlib.crawl.dungeon import DoorSpec, Edge, EdgeKind
from osrlib.crawl.gates import GateSpec, HasItemCondition
from osrlib.crawl.narrative import NarrativeBlock

from bxapi.adventures import adventure_document

from .support.adventures import BARROW
from .support.characters import roll_characters
from .support.effects import ASH, BREE, attach, codes, restored
from .support.scenario import Scenario, event_codes
from .support.sessions import EAST, ENGAGE, ENTER, Oracle, ok, save, send, start, unhandled

CONFUSION = EffectDefinition(
    kind="confusion", duration_unit=TimeUnit.ROUND, duration_amount=12, condition=Condition.CONFUSED
)
"""The effect a *confusion* spell puts on a creature. A referee can't set `confused`, so the test attaches it."""
LIGHT_UP = [
    {"command_type": "grant_item", "character_id": ASH, "item_id": "torch"},
    {"command_type": "grant_item", "character_id": ASH, "item_id": "tinder_box"},
]


def ruling(member: str, condition: str, *, clear: bool = False) -> dict[str, Any]:
    kind = "clear_member_condition" if clear else "set_member_condition"
    return {"command_type": kind, "character_id": member, "condition": condition}


def light_up(player: TestClient, referee: TestClient, session_id: str, oracle: Oracle) -> None:
    """Give the fighter a torch and light it, so the party can see to act."""
    for grant in LIGHT_UP:
        assert send(referee, session_id, grant) == oracle.execute(grant)
    light = {"command_type": "light_source", "character_id": ASH, "item_id": "torch", "until_lit": True}
    assert send(player, session_id, light) == oracle.execute(light)


def barrow_with_door(door: DoorSpec) -> Adventure:
    """Return the barrow with a door on the east side of the entrance."""
    dungeon = BARROW.dungeons[0]
    level = dungeon.levels[0]
    edges = {**level.edges, "1,0:west": Edge(kind=EdgeKind.DOOR, door=door)}
    levels = (level.model_copy(update={"edges": edges}), *dungeon.levels[1:])
    return BARROW.model_copy(update={"dungeons": (dungeon.model_copy(update={"levels": levels}),)})


def thief() -> Any:
    stream = RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM)
    return create_character(
        name="Cat", class_id="thief", alignment=Alignment.NEUTRAL, ruleset=Ruleset(), stream=stream
    ).character


def test_a_give_or_a_drop_of_nothing_is_refused(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    for command in (
        {"command_type": "give_items", "character_id": ASH, "recipient_id": BREE},
        {"command_type": "drop_items", "character_id": ASH, "coins": {"gp": 0}},
    ):
        refused = send(player, session_id, command)
        assert refused == oracle.execute(command)
        assert codes(refused["rejections"]) == ["exploration.item.nothing_named"]


SENTINEL = GateSpec(
    condition=HasItemCondition(item_id="holy_symbol"), narrative=NarrativeBlock(refusal="Show the sign.")
)
OPEN = {"command_type": "open_door", "direction": "east"}
FORCE = {"command_type": "force_door", "character_id": ASH, "direction": "east"}


@pytest.mark.parametrize(
    ("door", "command", "code"),
    [
        (DoorSpec(locked=True), FORCE, "exploration.door.not_stuck"),
        (DoorSpec(locked=True, requires=SENTINEL), OPEN, "exploration.door.gate_refused"),
        (DoorSpec(locked=True, stuck=True, requires=SENTINEL), FORCE, "exploration.door.gate_refused"),
    ],
    ids=["not stuck", "gate on open", "gate on force"],
)
def test_a_door_checks_its_lock_last(
    player: TestClient, referee: TestClient, door: DoorSpec, command: dict[str, Any], code: str
) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=barrow_with_door(door))
    play.accept(ENTER)
    play.refuse(command, code)


@pytest.mark.parametrize(
    ("door", "command", "obstacle"),
    [
        (DoorSpec(locked=True, stuck=True), OPEN, "stuck"),
        (DoorSpec(locked=True), OPEN, "locked"),
        (DoorSpec(locked=True, stuck=True), FORCE, "locked"),
    ],
)
def test_the_first_attempt_reveals_an_obstacle_and_the_next_is_refused(
    player: TestClient, referee: TestClient, door: DoorSpec, command: dict[str, Any], obstacle: str
) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=barrow_with_door(door))
    play.accept(ENTER)
    view = play.view()
    before = view["explored"][0]["edges"]["1,0:west"]
    assert not before["door_locked"] and not before["door_stuck"]
    code = f"exploration.door.{obstacle}"
    found = play.accept(command, include="view")
    assert event_codes(found) == [("door", code)]
    assert found["view"]["clock_rounds"] == view["clock_rounds"]
    after = found["view"]["explored"][0]["edges"]["1,0:west"]
    assert after == before | {f"door_{obstacle}": True}
    play.refuse(command, code)

    saved = save(player, play.id)
    restored_game = ok(player.post(f"/v1/saves/{saved['id']}/restore"), 201)
    restored_view = ok(player.get(f"/v1/sessions/{restored_game['id']}/view"))
    assert restored_view["explored"][0]["edges"]["1,0:west"] == after


def test_a_thief_finds_no_lock_on_an_open_door_and_no_strength_when_weakened(
    player: TestClient, referee: TestClient
) -> None:
    adventure = barrow_with_door(DoorSpec(starts_open=True))
    party = [*roll_characters(), thief()]
    oracle = Oracle([member.model_copy(deep=True) for member in party], adventure=adventure)
    uploaded = ok(referee.post("/v1/adventures", json=adventure_document(adventure)), 201)
    session_id = start(referee, adventure_id=uploaded["id"], party_document=party_to_document(party))["id"]
    picker = "character-0003"
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    tools = {"command_type": "grant_item", "character_id": picker, "item_id": "thieves_tools"}
    assert send(referee, session_id, tools) == oracle.execute(tools)
    light_up(player, referee, session_id, oracle)
    pick = {"command_type": "pick_lock", "character_id": picker, "direction": "east"}
    weaken = ruling(picker, "weakened")
    for code, then in (("exploration.lock.not_locked", weaken), ("session.command.member_weakened", None)):
        door = ok(player.get(f"/v1/sessions/{session_id}/view"))["explored"][0]["edges"]["1,0:west"]
        refused = send(player, session_id, pick)
        assert refused == oracle.execute(pick)
        assert codes(refused["rejections"]) == [code]
        assert door["pick_lock_rejections"][picker] == refused["rejections"]
        if then is not None:
            assert send(referee, session_id, then) == oracle.execute(then)


def test_a_confused_member_cant_be_told_to_act(player: TestClient, referee: TestClient) -> None:
    before = Oracle(roll_characters())
    assert before.execute(ENTER)["accepted"]
    for grant in LIGHT_UP:
        assert before.execute(grant)["accepted"]
    attach(before.game, CONFUSION, ASH)
    session_id, oracle = restored(player, referee, before.game)
    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view == oracle.view()
    assert codes(view["take_items_rejections"][BREE][ASH]) == ["session.command.member_confused"]
    assert {kind: codes(found) for kind, found in view["search_rejections"][ASH].items()} == {
        kind: ["session.command.member_confused"] for kind in ("secret_doors", "room_traps", "construction")
    }
    for command in (
        {"command_type": "give_items", "character_id": ASH, "recipient_id": BREE, "item_ids": ["torch"]},
        {"command_type": "light_source", "character_id": ASH, "item_id": "torch"},
        {"command_type": "wake_member", "character_id": ASH, "target_id": BREE},
    ):
        refused = send(player, session_id, command)
        assert refused == oracle.execute(command)
        assert refused["rejections"] == [{"code": "session.command.member_confused", "params": {"character": ASH}}]


def test_an_afraid_member_runs_instead_of_acting(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    for command in (ENTER, EAST, EAST):
        assert unhandled(send(player, session_id, command)) == unhandled(oracle.execute(command))
    for command in (
        {"command_type": "grant_item", "character_id": ASH, "item_id": "torch"},
        ruling(ASH, "afraid"),
        ruling(BREE, "afraid"),
    ):
        assert send(referee, session_id, command) == oracle.execute(command)
    encounter = ok(player.get(f"/v1/sessions/{session_id}/view"))["encounter"]
    turn = {"command_type": "turn_undead", "character_id": BREE}
    for command in (
        {"command_type": "give_items", "character_id": ASH, "recipient_id": BREE, "item_ids": ["torch"]},
        turn,
    ):
        refused = send(player, session_id, command)
        assert refused == oracle.execute(command)
        assert codes(refused["rejections"]) == ["session.command.member_afraid"]
    assert encounter["turn_undead_rejections"][BREE] == refused["rejections"]

    # In a battle, an afraid member can only retreat.
    for command in (ruling(BREE, "afraid", clear=True), ENGAGE):
        assert unhandled(send(referee, session_id, command)) == unhandled(oracle.execute(command))
    declarations = [
        {"character_id": member, "action": "attack", "move": "close", "target_group_id": "group-0001"}
        for member in (ASH, BREE)
    ]
    judged = ok(player.post(f"/v1/sessions/{session_id}/battle-round/preview", json={"declarations": declarations}))
    assert {member: codes(found) for member, found in judged["rejections"].items()} == {
        ASH: ["battle.declaration.member_afraid"],
        BREE: [],
    }
    round_ = {"command_type": "resolve_battle_round", "declarations": declarations}
    refused = send(player, session_id, round_)
    assert refused == oracle.execute(round_)
    assert refused["rejections"] == judged["rejections"][ASH]


def test_a_party_with_nobody_able_to_act_cant_engage(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    for command in (ENTER, EAST, EAST):
        assert unhandled(send(player, session_id, command)) == unhandled(oracle.execute(command))
    for member in (ASH, BREE):
        asleep = ruling(member, "asleep")
        assert send(referee, session_id, asleep) == oracle.execute(asleep)
    encounter = ok(player.get(f"/v1/sessions/{session_id}/view"))["encounter"]
    assert codes(encounter["engage_rejections"]) == ["encounter.engage.nobody_able_to_act"]
    refused = send(player, session_id, ENGAGE)
    assert refused == oracle.execute(ENGAGE)
    assert refused["rejections"] == encounter["engage_rejections"]


def test_a_read_of_an_unidentified_item_tells_the_players_little(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    light_up(player, referee, session_id, oracle)
    grants = [
        {
            "command_type": "grant_item",
            "character_id": ASH,
            "item_id": "spell_scroll_1",
            "spell_ids": ["magic_missile"],
        },
        {
            "command_type": "grant_item",
            "character_id": BREE,
            "item_id": "spell_scroll_1",
            "spell_ids": ["cure_light_wounds"],
        },
        {"command_type": "grant_item", "character_id": ASH, "item_id": "ring_of_protection"},
    ]
    instances = []
    for grant in grants:
        granted = send(referee, session_id, grant)
        assert granted == oracle.execute(grant)
        instances.append(granted["events"][0]["item_ids"][0])
    arcane, divine, ring = instances

    reads: list[tuple[dict[str, Any], list[str], str]] = [
        # A fighter can't use the script, and the scroll stays unidentified.
        (
            {"command_type": "use_item", "character_id": ASH, "item_id": arcane},
            ["items.scroll.unusable"],
            f"{ASH} looks over the scroll, but its script is of a kind they can't use.",
        ),
        # A cleric who names a spell the scroll doesn't hold learns what it holds and casts nothing.
        (
            {"command_type": "use_item", "character_id": BREE, "item_id": divine, "spell_id": "light"},
            ["items.item.identified", "items.scroll.misread"],
            f"{BREE} reads the spell scroll with 1 spell and learns what it holds, but casts nothing from it.",
        ),
        (
            {"command_type": "use_item", "character_id": ASH, "item_id": ring},
            ["items.item.no_effect"],
            f"{ASH} tries the ring, and nothing happens.",
        ),
    ]
    for command, expected_codes, line in reads:
        used = send(player, session_id, command)
        assert used == oracle.execute(command)
        assert [event["code"] for event in used["events"]] == expected_codes
        assert used["messages"][-1] == line

    blind = ruling(BREE, "blind")
    assert send(referee, session_id, blind) == oracle.execute(blind)
    read = {"command_type": "use_item", "character_id": BREE, "item_id": divine}
    refused = send(player, session_id, read)
    assert refused == oracle.execute(read)
    assert codes(refused["rejections"]) == ["items.scroll.reader_blind"]
    assert ok(player.get(f"/v1/sessions/{session_id}/view")) == oracle.view()
