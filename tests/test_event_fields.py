from fastapi.testclient import TestClient

from .support.characters import roll_characters
from .support.sessions import TO_BATTLE, Oracle, ok, send, start, unhandled


def test_a_group_event_names_the_group_as_the_view_does(player: TestClient, referee: TestClient) -> None:
    # A client takes a group's label and count from the event, so it keeps no count of its own.
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    for command in TO_BATTLE:
        outcome = send(player, session_id, command, include="view")
        assert unhandled(outcome) == unhandled(oracle.execute(command) | {"view": oracle.view()})
    [group] = outcome["view"]["encounter"]["groups"]
    declarations = [
        {"character_id": member, "action": "attack", "move": "close", "target_group_id": group["id"]}
        for member in outcome["view"]["encounter"]["declarers"]
    ]
    round_ = {"command_type": "resolve_battle_round", "declarations": declarations}
    fought = send(player, session_id, round_)
    assert fought == oracle.execute(round_)
    [index] = [index for index, event in enumerate(fought["events"]) if event["event_type"] == "group_moved"]
    moved = fought["events"][index]
    assert (moved["label"], moved["label_plural"], moved["count"]) == (
        group["label"],
        group["label_plural"],
        group["count"],
    )
    assert fought["messages"][index] == f"The 2 goblins ({group['id']}) are now 5' away."
    # The test seed fells the fighter in the first round. The death's condition event says the target is dead.
    deaths = [event for event in fought["events"] if event["event_type"] == "condition_gained"]
    assert [(event["condition"], event["target_dead"], event["target_petrified"]) for event in deaths] == [
        ("dead", True, False)
    ]
    log = ok(player.get(f"/v1/sessions/{session_id}/events", params={"limit": 500}))["events"]
    assert log[-len(fought["events"]) :] == fought["events"]
