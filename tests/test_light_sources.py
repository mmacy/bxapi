from fastapi.testclient import TestClient

from .support.characters import roll_characters
from .support.effects import ASH, BREE, codes
from .support.sessions import ENTER, Oracle, ok, send, start


def test_the_view_names_each_light_and_who_holds_it(player: TestClient, referee: TestClient) -> None:
    session_id = start(referee)["id"]
    oracle = Oracle(roll_characters())
    assert send(player, session_id, ENTER) == oracle.execute(ENTER)
    torches = {"command_type": "grant_item", "character_id": ASH, "item_id": "torch", "quantity": 6}
    granted = send(referee, session_id, torches)
    assert granted == oracle.execute(torches)
    assert granted["events"][0]["item_quantities"] == {"torch": 6}
    assert granted["messages"] == [f"{ASH} acquires 6 torches."]
    for item_id in ("tinder_box", "lantern", "oil_flask", "oil_flask"):
        grant = {"command_type": "grant_item", "character_id": ASH, "item_id": item_id}
        assert send(referee, session_id, grant) == oracle.execute(grant)

    # A torch lit from the stack a member wields burns in hand.
    plays = [
        {"command_type": "equip_item", "character_id": ASH, "item_id": "torch"},
        {"command_type": "light_source", "character_id": ASH, "item_id": "torch", "until_lit": True},
        {"command_type": "light_source", "character_id": ASH, "item_id": "lantern", "until_lit": True},
    ]
    for command in plays:
        lit = send(player, session_id, command, include="view")
        assert lit == oracle.execute(command) | {"view": oracle.view()}
    assert [(effect["light_source"], effect["in_hand"]) for effect in lit["view"]["effects"]] == [
        ("torch", True),
        ("lantern", False),
    ]
    again = plays[2] | {"until_lit": False}
    refused = send(player, session_id, again)
    assert refused == oracle.execute(again)
    assert codes(refused["rejections"]) == ["exploration.light.already_burning"]

    # A give hands over an unlit torch first, and the only lantern with its light.
    for item_id, lit_ids in (("torch", []), ("lantern", ["lantern"])):
        give = {"command_type": "give_items", "character_id": ASH, "recipient_id": BREE, "item_ids": [item_id]}
        given = send(player, session_id, give, include="view")
        assert given == oracle.execute(give) | {"view": oracle.view()}
        assert given["events"][0]["lit_item_ids"] == lit_ids
    assert [(effect["character_id"], effect["light_source"]) for effect in given["view"]["effects"]] == [
        (ASH, "torch"),
        (BREE, "lantern"),
    ]
    # A dropped lantern goes out after it leaves the member's hand.
    drop = {"command_type": "drop_items", "character_id": BREE, "item_ids": ["lantern"]}
    dropped = send(player, session_id, drop)
    assert dropped == oracle.execute(drop)
    assert [event["code"] for event in dropped["events"]] == [
        "exploration.item.dropped",
        "exploration.light.extinguished",
    ]
    assert ok(player.get(f"/v1/sessions/{session_id}/view")) == oracle.view()
