from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.spells import MemorizedSpell, memorize_spells
from osrlib.data import load_classes, load_spells

from .support.characters import character_at
from .support.combat import battle_round
from .support.scenario import Scenario
from .support.sessions import EAST, ENGAGE, ENTER

GOBLINS = {
    "command_type": "spawn_monsters",
    "template_id": "goblin",
    "count_fixed": 3,
    "distance_feet": 30,
    "stance": "hostile",
}


def caster() -> Any:
    """Return a fifth-level magic-user with *sleep*, *invisibility*, and *dispel magic* memorized."""
    wren = character_at("Wren", "magic_user", 5)
    wren.spell_book = ("sleep", "invisibility", "dispel_magic")
    memorize_spells(
        wren,
        load_classes().get("magic_user"),
        load_spells(),
        [MemorizedSpell(spell_id=spell_id) for spell_id in ("sleep", "invisibility", "dispel_magic")],
    )
    return wren


def conditions(log: list[dict[str, Any]], event_type: str = "condition_gained") -> list[dict[str, Any]]:
    return [event for event in log if event["event_type"] == event_type]


def test_effects_the_players_never_saw_do_not_count_in_their_effect_ids(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), caster()], seed=13)
    hild, wren = play.members
    play.play(ENTER, EAST, GOBLINS, ENGAGE)
    group = play.view()["encounter"]["groups"][0]
    assert group["seen_by"] == []

    # The party can't see the goblins in the dark, so *sleep* puts three effects on creatures the players never see.
    sleep = {
        "character_id": wren,
        "action": "cast",
        "spell_id": "sleep",
        "spell_mode": "hd_budget",
        "target_group_id": "group-0001",
    }
    play.accept(battle_round({"character_id": hild, "action": "hold"}, sleep), referee_events=True)
    hidden = conditions(play.log(referee=True))
    assert [(event["condition"], event["effect_id"], event["visibility"]) for event in hidden] == [
        ("asleep", f"effect-000{number}", "referee") for number in (1, 2, 3)
    ]
    assert conditions(play.log()) == []

    # The next effects the players see take the first player ids, whatever number the session gave them.
    paralyse = {"command_type": "set_member_condition", "character_id": hild, "condition": "paralysed", "rounds": 5}
    clear = {"command_type": "clear_member_condition", "character_id": hild, "condition": "paralysed"}
    play.play(paralyse, clear, paralyse, clear)
    gained, removed = conditions(play.log()), conditions(play.log(), "condition_removed")
    assert [event["effect_id"] for event in gained] == ["player-effect-0001", "player-effect-0002"]
    assert [event["effect_id"] for event in removed] == ["player-effect-0001", "player-effect-0002"]
    assert all(event.get("player_effect_id") is None for event in [*gained, *removed])
    assert [event["effect_id"] for event in conditions(play.log(referee=True)) if event["target_id"] == hild] == [
        "effect-0004",
        "effect-0005",
    ]
    referee_copies = [event for event in conditions(play.log(referee=True)) if event["target_id"] == hild]
    assert [event["player_effect_id"] for event in referee_copies] == [event["effect_id"] for event in gained]

    # A dispel's event lists the effects it ended by player id too, and the referee's copy has both lists. The dispel
    # here ends an effect that the players saw, *invisibility* on Hild, and leaves the sleeping goblins alone.
    hold = {"character_id": hild, "action": "hold"}
    invisibility = {
        "character_id": wren,
        "action": "cast",
        "spell_id": "invisibility",
        "spell_mode": "invisibility",
        "targets": [hild],
    }
    play.accept(battle_round(hold, invisibility), referee_events=True)
    [made] = [event for event in conditions(play.log()) if event["condition"] == "invisible"]
    assert made["effect_id"] == "player-effect-0003"
    dispel = {"character_id": wren, "action": "cast", "spell_id": "dispel_magic", "spell_mode": "dispel"}
    play.accept(battle_round(hold, dispel), referee_events=True)
    [shown] = conditions(play.log(), "magic_dispelled")
    [truth] = conditions(play.log(referee=True), "magic_dispelled")
    assert truth["released_effect_ids"] == ["effect-0006"]
    assert truth["released_player_effect_ids"] == ["player-effect-0003"]
    assert shown["released_effect_ids"] == truth["released_player_effect_ids"]
    assert shown["released_player_effect_ids"] == shown["surviving_player_effect_ids"] == []
    [lifted] = [event for event in conditions(play.log(), "condition_removed") if event["condition"] == "invisible"]
    assert lifted["effect_id"] == "player-effect-0003"

    # The view's effects name no effect id, so nothing there can disagree with an event.
    for effect in play.view()["effects"]:
        assert not [key for key in effect if key.endswith("effect_id") or key == "id"]


def test_the_effect_ids_the_players_read_do_not_change_with_what_they_cannot_see(
    player: TestClient, referee: TestClient
) -> None:
    """Two sessions that differ only in the unseen goblins' sleep show their players the same effect ids."""
    ids: list[str] = []
    for puts_them_to_sleep in (False, True):
        play = Scenario(player, referee, [character_at("Hild", "fighter", 3), caster()], seed=13)
        hild, wren = play.members
        play.play(ENTER, EAST, GOBLINS, ENGAGE)
        if puts_them_to_sleep:
            sleep = {
                "character_id": wren,
                "action": "cast",
                "spell_id": "sleep",
                "spell_mode": "hd_budget",
                "target_group_id": "group-0001",
            }
            play.accept(battle_round({"character_id": hild, "action": "hold"}, sleep))
        play.play({"command_type": "set_member_condition", "character_id": hild, "condition": "paralysed", "rounds": 5})
        [gained] = conditions(play.log())
        ids.append(gained["effect_id"])
    assert ids == ["player-effect-0001", "player-effect-0001"]
