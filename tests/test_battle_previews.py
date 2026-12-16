"""Check battle previews, candidate targets, and request limits through HTTP."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from osrlib.core.abilities import AbilityScore
from osrlib.core.alignment import Alignment
from osrlib.core.character import Character, party_to_document
from osrlib.core.spells import MemorizedSpell
from osrlib.crawl.battle import BattleCandidate, preview_battle_round
from osrlib.crawl.commands import BattleDeclaration
from osrlib.data import load_classes

from bxapi.routers.sessions import MAX_PREVIEW_CANDIDATE_TARGETS, MAX_PREVIEW_CANDIDATES
from bxapi.session_manager import MAX_PARTY_SIZE

from .support.characters import roll_characters
from .support.sessions import ENGAGE, TO_BATTLE, Oracle, ok, problem, send, start, state

__all__ = []

FIGHTING_WITHDRAWAL = {"character_id": "character-0001", "action": "move", "move": "fighting_withdrawal"}


def preview(client: TestClient, session_id: str, declarations: list[dict[str, Any]]) -> Any:
    return client.post(f"/v1/sessions/{session_id}/battle-round/preview", json={"declarations": declarations})


def test_a_preview_is_osrlibs_and_changes_nothing(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    for command in TO_BATTLE:
        send(player, session["id"], command)
        oracle.execute(command)
    declarers = ok(player.get(f"/v1/sessions/{session['id']}/view"))["encounter"]["declarers"]
    before = state(player, session["id"])
    plans = [
        [],
        [{"character_id": declarers[0], "action": "attack", "target_group_id": "group-0001"}],
        [
            {"character_id": member, "action": "attack", "move": "close", "target_group_id": "group-0001"}
            for member in declarers
        ],
    ]
    for plan in plans:
        expected = preview_battle_round(oracle.game, [BattleDeclaration.model_validate(entry) for entry in plan])
        assert ok(preview(player, session["id"], plan)) == expected.model_dump(mode="json")
    assert state(player, session["id"]) == before
    # The preview takes no random number, so the round plays as it does in a session that never previewed.
    attack = {"command_type": "resolve_battle_round", "declarations": plans[2]}
    assert send(player, session["id"], attack) == oracle.execute(attack)


def test_a_preview_attributes_each_rejection_to_its_member(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    first, second = ok(player.get(f"/v1/sessions/{session['id']}/view"))["encounter"]["declarers"]
    plan = [
        {"character_id": first, "action": "hold"},
        {"character_id": second, "action": "attack", "target_group_id": "group-0001"},
    ]
    rejections = ok(preview(player, session["id"], plan))["rejections"]
    assert rejections[first] == []
    assert [rejection["code"] for rejection in rejections[second]] == ["combat.attack.out_of_reach"]
    assert rejections[second][0]["params"]["character"] == second
    # The refused round names the member too, so a client can attribute it without a preview.
    refused = send(player, session["id"], {"command_type": "resolve_battle_round", "declarations": plan})
    assert refused["accepted"] is False
    assert [rejection["params"]["character"] for rejection in refused["rejections"]] == [second]


def test_a_preview_outside_a_battle_is_409(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    found = problem(preview(player, session["id"], []), 409, "wrong_mode")
    assert found["mode"] == "town"
    assert found["required_mode"] == "battle"


@pytest.mark.parametrize(
    "plan",
    [
        [{"character_id": "character-0099", "action": "hold"}],
        [{"character_id": "character-0001", "action": "hold"}, {"character_id": "character-0001", "action": "hold"}],
    ],
)
def test_a_preview_of_a_member_who_cannot_declare_is_422(
    player: TestClient, referee: TestClient, plan: list[dict[str, Any]]
) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    problem(preview(player, session["id"], plan), 422, "declaration_invalid")


def candidate(member: str, target_ids: list[str], **declaration: Any) -> dict[str, Any]:
    """Return a `BattleCandidate` body that judges an `attack` by a member at group ids."""
    return {
        "declaration": {"character_id": member, "action": "attack"} | declaration,
        "target_field": "target_group_id",
        "target_ids": target_ids,
    }


def test_a_preview_judges_each_candidate_at_each_target(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    oracle = Oracle(roll_characters())
    for command in TO_BATTLE:
        send(player, session["id"], command)
        oracle.execute(command)
    first, second = ok(player.get(f"/v1/sessions/{session['id']}/view"))["encounter"]["declarers"]
    plan = [{"character_id": second, "action": "hold"}]
    candidates = [
        candidate(first, ["group-0001", "group-0009"], move="close"),
        candidate(second, ["group-0001"]),
    ]
    body = {"declarations": plan, "candidates": candidates}
    found = ok(player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body))
    expected = preview_battle_round(
        oracle.game,
        [BattleDeclaration.model_validate(entry) for entry in plan],
        [BattleCandidate.model_validate(entry) for entry in candidates],
    )
    assert found == expected.model_dump(mode="json")
    closing, standing = found["candidates"]
    assert closing["rejections"]["group-0001"] == []
    assert [rejection["code"] for rejection in closing["rejections"]["group-0009"]] == [
        "battle.declaration.unknown_group"
    ]
    assert closing["attack_kinds"] == {"group-0001": "melee"}
    # The candidate takes the place of the member's planned `hold`, so the plan's own rejections don't change.
    assert [rejection["code"] for rejection in standing["rejections"]["group-0001"]] == ["combat.attack.out_of_reach"]
    assert found["rejections"] == {second: []}


def test_a_missile_candidate_is_judged_at_each_target_without_the_target_count(
    player: TestClient, referee: TestClient
) -> None:
    # osrlib 2.13.0 judged each target as the declaration's only target, so a caster with 3 missiles got
    # magic.cast.target_count at every target. osrlib 2.14.0 judges whether each target can take a missile.
    level = load_classes().get("magic_user").row(6)
    wren = Character(
        name="Wren",
        class_id="magic_user",
        race="human",
        level=6,
        xp=level.xp,
        scores=dict.fromkeys(AbilityScore, 10),
        alignment=Alignment.LAWFUL,
        max_hp=20,
        current_hp=20,
        spell_book=("magic_missile",),
        memorized_spells=(MemorizedSpell(spell_id="magic_missile"),),
    )
    session_id = start(referee, party_document=party_to_document([*roll_characters(), wren]))["id"]
    for command in TO_BATTLE[:3]:
        assert send(player, session_id, command)["accepted"]
    if ok(player.get(f"/v1/sessions/{session_id}"))["mode"] == "encounter":
        assert send(player, session_id, ENGAGE)["accepted"]
    battle = ok(player.get(f"/v1/sessions/{session_id}/view"))
    caster = battle["party"][2]
    assert caster["missile_counts"] == {"magic_missile": 3} and caster["id"] in battle["encounter"]["declarers"]
    monsters = [member["id"] for member in battle["encounter"]["groups"][0]["members"]]
    cast = {"character_id": caster["id"], "action": "cast", "spell_id": "magic_missile", "spell_mode": "missiles"}
    plan = [{"character_id": member, "action": "hold"} for member in battle["encounter"]["declarers"][:2]]
    body = {
        "declarations": [*plan, cast | {"targets": monsters[:1]}],
        "candidates": [{"declaration": cast, "target_field": "targets", "target_ids": [*monsters, "monster-0999"]}],
    }
    found = ok(player.post(f"/v1/sessions/{session_id}/battle-round/preview", json=body))
    [judgement] = found["candidates"]
    assert {target: judgement["rejections"][target] for target in monsters} == dict.fromkeys(monsters, [])
    assert [rejection["code"] for rejection in judgement["rejections"]["monster-0999"]] == ["magic.cast.unknown_target"]
    # The plan still refuses a declaration with fewer targets than the caster has missiles.
    [count] = found["rejections"][caster["id"]]
    assert (count["code"], count["params"]["expected"], count["params"]["supplied"]) == (
        "magic.cast.target_count",
        3,
        1,
    )


def test_a_preview_without_candidates_is_unchanged(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    plan = [{"character_id": "character-0001", "action": "attack", "target_group_id": "group-0001"}]
    without = ok(preview(player, session["id"], plan))
    assert without["candidates"] == []
    empty = {"declarations": plan, "candidates": []}
    assert ok(player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=empty)) == without


@pytest.mark.parametrize(
    ("candidates", "message"),
    [
        (
            [candidate("character-0001", ["group-0001"]), candidate("character-0099", ["group-0001"])],
            "candidate 1 for 'character-0099' names a member who isn't one of this round's declarers",
        ),
        (
            [candidate("character-0001", ["group-0001"], target_group_id="group-0001")],
            "candidate 0 for 'character-0001' already sets target_group_id",
        ),
        (
            [
                {
                    "declaration": {"character_id": "character-0002", "action": "use_item", "targets": ["a"]},
                    "target_field": "targets",
                    "target_ids": ["character-0001"],
                }
            ],
            "candidate 0 for 'character-0002' already sets targets",
        ),
        (
            [candidate("character-0001", ["group-0001", "group-0001"])],
            "candidate 0 for 'character-0001' repeats the target id 'group-0001'",
        ),
        (
            [{**candidate("character-0001", ["group-0001"]), "declaration": FIGHTING_WITHDRAWAL}],
            "candidate 0 for 'character-0001' makes a fighting_withdrawal, which can't be a candidate",
        ),
        (
            [
                {
                    **candidate("character-0001", ["group-0001"]),
                    "declaration": {"character_id": "character-0001", "action": "move", "move": "retreat"},
                }
            ],
            "candidate 0 for 'character-0001' makes a retreat, which can't be a candidate",
        ),
    ],
)
def test_a_malformed_candidate_is_422(
    player: TestClient, referee: TestClient, candidates: list[dict[str, Any]], message: str
) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    body = {"declarations": [], "candidates": candidates}
    response = player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body)
    found = problem(response, 422, "declaration_invalid")
    assert found["detail"] == f"osrlib can't judge the request: {message}"


@pytest.mark.parametrize(
    ("candidates", "error_type", "message"),
    [
        # One candidate more than the limit.
        (
            [candidate("character-0001", ["group-0001"])] * (MAX_PREVIEW_CANDIDATES + 1),
            "too_long",
            "List should have at most 64 items after validation, not 65",
        ),
        # One candidate and target pair more than the limit, over fewer candidates than the limit.
        (
            [candidate("character-0001", [f"group-{index:04}" for index in range(MAX_PREVIEW_CANDIDATE_TARGETS // 4)])]
            * 4
            + [candidate("character-0002", ["group-0001"])],
            "value_error",
            "Value error, the candidates list 257 target ids in all, and a preview judges at most 256",
        ),
    ],
)
def test_a_preview_over_a_candidate_limit_is_a_validation_error(
    referee: TestClient, candidates: list[dict[str, Any]], error_type: str, message: str
) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(referee, session["id"], command)
    body = {"declarations": [], "candidates": candidates}
    response = referee.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body)
    found = problem(response, 422, "validation_error")
    assert found["errors"] == [{"loc": ["body", "candidates"], "msg": message, "type": error_type}]


def test_a_preview_at_the_candidate_limits_is_judged(player: TestClient, referee: TestClient) -> None:
    session = start(referee)
    for command in TO_BATTLE:
        send(player, session["id"], command)
    per_candidate = MAX_PREVIEW_CANDIDATE_TARGETS // MAX_PREVIEW_CANDIDATES
    candidates = [
        candidate(
            f"character-000{1 + index % 2}",
            [f"group-{index * per_candidate + offset:04}" for offset in range(per_candidate)],
        )
        for index in range(MAX_PREVIEW_CANDIDATES)
    ]
    body = {"declarations": [], "candidates": candidates}
    found = ok(player.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body))
    assert sum(len(judgement["rejections"]) for judgement in found["candidates"]) == MAX_PREVIEW_CANDIDATE_TARGETS


@pytest.mark.parametrize(
    "body",
    [
        {"declarations": [{"character_id": "character-0001", "action": "hold"}] * (MAX_PARTY_SIZE + 1)},
        {"declarations": [], "candidates": [{"target_field": "target_group_id", "target_ids": []}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_field": "area"}]},
        {"declarations": [], "expected_revision": 3},
        {"declarations": [{"character_id": "character-0001", "action": "dance"}]},
        {},
        {"declarations": "hold"},
        {"declarations": {"character-0001": "hold"}},
        {"declarations": [{"character_id": 1, "action": "hold"}]},
        {"declarations": [], "candidates": {}},
        {"declarations": [], "candidates": [{"declaration": 5, "target_field": "targets", "target_ids": ["x"]}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_ids": "group-1"}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_ids": [1, 2]}]},
        {"declarations": [], "candidates": [candidate("character-0001", []) | {"target_field": None}]},
    ],
)
def test_a_malformed_preview_is_a_validation_error(referee: TestClient, body: dict[str, Any]) -> None:
    session = start(referee)
    response = referee.post(f"/v1/sessions/{session['id']}/battle-round/preview", json=body)
    problem(response, 422, "validation_error")
