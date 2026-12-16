from fastapi.testclient import TestClient

from .support.characters import roll_characters
from .support.effects import ASH, BREE, SLEEP, attach, codes, restored
from .support.sessions import ENTER, TO_BATTLE, Oracle, ok, send

WAKE = {"command_type": "wake_member", "character_id": ASH, "target_id": BREE}


def test_a_player_wakes_a_member_whom_a_sleep_spell_put_to_sleep(player: TestClient, referee: TestClient) -> None:
    before = Oracle(roll_characters())
    assert before.execute(ENTER)["accepted"]
    attach(before.game, SLEEP, BREE)
    session_id, oracle = restored(player, referee, before.game)

    # wake_member_rejections is keyed by the sleeper, then by the member who would wake them.
    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view == oracle.view()
    assert view["wake_member_rejections"][BREE] == {ASH: []}
    assert codes(view["wake_member_rejections"][ASH][BREE]) == ["session.command.member_incapacitated"]

    woken = send(player, session_id, WAKE, include="view")
    assert woken == oracle.execute(WAKE) | {"view": oracle.view()}
    assert [event["event_type"] for event in woken["events"]] == ["sleeper_woken", "condition_removed"]
    [shaken, _] = woken["events"]
    assert (shaken["code"], shaken["waker_id"], shaken["sleeper_id"]) == ("magic.sleep.woken", ASH, BREE)
    assert woken["messages"][0] == f"{ASH} shakes {BREE} awake."
    log = ok(player.get(f"/v1/sessions/{session_id}/events"))["events"]
    assert shaken in log

    # The view's map and the command agree on a member who is awake.
    awake = woken["view"]["wake_member_rejections"][BREE][ASH]
    assert codes(awake) == ["exploration.wake.not_asleep"]
    refused = send(player, session_id, WAKE)
    assert refused == oracle.execute(WAKE)
    assert refused["rejections"] == awake

    # A referee's asleep isn't the sleep spell's, so the players can't shake it off.
    ruling = {"command_type": "set_member_condition", "character_id": BREE, "condition": "asleep"}
    assert send(referee, session_id, ruling) == oracle.execute(ruling)
    enchanted = ok(player.get(f"/v1/sessions/{session_id}/view"))["wake_member_rejections"][BREE][ASH]
    assert codes(enchanted) == ["exploration.wake.not_enchanted"]
    refused = send(player, session_id, WAKE)
    assert refused == oracle.execute(WAKE)
    assert refused["rejections"] == enchanted


def test_a_battle_wake_declaration_wakes_the_sleeper(player: TestClient, referee: TestClient) -> None:
    # With seed 1, the goblins act first and neither blow stops the fighter from shaking the cleric awake.
    before = Oracle(roll_characters(), seed=1)
    for command in TO_BATTLE:
        assert before.execute(command)["accepted"]
    attach(before.game, SLEEP, BREE)
    session_id, oracle = restored(player, referee, before.game)

    view = ok(player.get(f"/v1/sessions/{session_id}/view"))
    assert view == oracle.view()
    assert view["encounter"]["declarers"] == [ASH]
    assert view["wake_member_rejections"] == {}
    declaration = {"character_id": ASH, "action": "wake", "targets": [BREE]}
    judged = ok(player.post(f"/v1/sessions/{session_id}/battle-round/preview", json={"declarations": [declaration]}))
    assert judged["rejections"] == {ASH: []}

    round_ = {"command_type": "resolve_battle_round", "declarations": [declaration]}
    outcome = send(player, session_id, round_)
    assert outcome == oracle.execute(round_)
    [index] = [index for index, event in enumerate(outcome["events"]) if event["event_type"] == "sleeper_woken"]
    assert (outcome["events"][index]["waker_id"], outcome["events"][index]["sleeper_id"]) == (ASH, BREE)
    assert outcome["messages"][index] == f"{ASH} shakes {BREE} awake."
    assert ok(player.get(f"/v1/sessions/{session_id}/view")) == oracle.view()
