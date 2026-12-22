from fastapi.testclient import TestClient

from .acceptance.conftest import ADVENTURE, QUEST_ID
from .support.characters import character_at
from .support.scenario import Scenario, event_codes, rejection_codes


def test_a_failed_quest_stays_in_the_player_view_and_cannot_be_completed(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(player, referee, [character_at("Hild", "fighter", 2)], adventure=ADVENTURE)
    [quest] = play.view()["quests"]
    assert (quest["id"], quest["status"]) == (QUEST_ID, "active")

    fail = {"command_type": "fail_quest", "quest_id": QUEST_ID}
    refused = player.post(f"/v1/sessions/{play.id}/commands", json=fail)
    assert (refused.status_code, refused.json()["code"]) == (403, "referee_command")

    assert ("quest_failed", "session.quest.failed") in event_codes(play.accept(fail))
    assert "quest_failed" in {event["event_type"] for event in play.log()}
    [quest] = play.view()["quests"]
    assert (quest["id"], quest["status"]) == (QUEST_ID, "failed")
    complete = play.send({"command_type": "complete_quest", "quest_id": QUEST_ID})
    assert rejection_codes(complete) == ["session.command.quest_state"]
