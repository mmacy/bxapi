from fastapi.testclient import TestClient

from .support.characters import character_at
from .support.combat import battle_round
from .support.scenario import Scenario
from .support.sessions import EAST, ENGAGE, ENTER

GHOUL = {
    "command_type": "spawn_monsters",
    "template_id": "ghoul",
    "count_fixed": 1,
    "distance_feet": 5,
    "stance": "hostile",
}


def test_a_ghoul_whose_claw_paralyses_a_member_turns_its_other_attacks_on_someone_else(
    player: TestClient, referee: TestClient
) -> None:
    party = [character_at(name, "fighter", 1) for name in ("Hild", "Bran", "Cy")]
    play = Scenario(player, referee, party, seed=5)
    play.play(ENTER, EAST, GHOUL, ENGAGE)
    declarations = [{"character_id": member, "action": "hold"} for member in play.members]
    outcome = play.accept(battle_round(*declarations))

    # The seed has the first claw hit and paralyse its target, and the same routine's later attacks go elsewhere.
    events = [
        event
        for event in outcome["events"]
        if event["event_type"] == "attack_rolled" or event["event_type"] == "condition_gained"
    ]
    paralysed = [event["target_id"] for event in events if event.get("condition") == "paralysed"]
    assert paralysed, "the seed should give a paralysing hit"
    first = next(index for index, event in enumerate(events) if event.get("condition") == "paralysed")
    later = [event["defender_id"] for event in events[first + 1 :] if event["event_type"] == "attack_rolled"]
    assert later, "the ghoul should have attacks left in its routine"
    assert paralysed[0] not in later
