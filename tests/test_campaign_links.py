import pytest
from fastapi.testclient import TestClient

from bxapi.ids import new_id
from bxapi.session_manager import session_fields

from .support.adventures import BARROW_ID
from .support.characters import roll_characters
from .support.sessions import Oracle, database, ok, problem, save, start

__all__ = []


def _linked(client: TestClient, campaign_id: str, run: int) -> str:
    game = Oracle(roll_characters()).game
    row = database(client).insert_session(
        "game",
        campaign_id=campaign_id,
        campaign_run=run,
        **session_fields(game, name=None, adventure_id=BARROW_ID),
    )
    return row.id


def test_saves_and_restores_copy_a_link_but_import_never_reads_it_from_the_document(
    player: TestClient, referee: TestClient
) -> None:
    campaign_id = new_id("cmp")
    link = {"id": campaign_id, "run": 3}
    session_id = _linked(referee, campaign_id, 3)
    assert ok(player.get(f"/v1/sessions/{session_id}"))["campaign"] == link
    checkpoint = save(player, session_id)
    assert checkpoint["campaign"] == link
    restored = ok(player.post(f"/v1/saves/{checkpoint['id']}/restore"), 201)
    assert restored["campaign"] == link
    assert save(player, restored["id"])["campaign"] == link
    document = ok(referee.get(f"/v1/saves/{checkpoint['id']}/document"))
    document["payload"]["run"]["opening"].update(campaign_id=campaign_id, run_number=3)
    imported = ok(referee.post("/v1/saves/import", json=document), 201)
    assert imported["campaign"] is None
    assert ok(player.post(f"/v1/saves/{imported['id']}/restore"), 201)["campaign"] is None
    standalone = start(referee)
    assert standalone["campaign"] is None and save(player, standalone["id"])["campaign"] is None


@pytest.mark.parametrize("resource", ["sessions", "saves"])
def test_campaign_filters_are_independent_and_client_scoped(
    player: TestClient, other: TestClient, resource: str
) -> None:
    first, second = new_id("cmp"), new_id("cmp")
    path = f"/v1/{resource}"
    sessions = [_linked(player, first, 1), _linked(player, first, 2), _linked(player, second, 1)]
    a, b, c = sessions if resource == "sessions" else [save(player, sid)["id"] for sid in sessions]

    def matches(**params: str | int) -> list[str]:
        page = ok(player.get(path, params=params))
        assert page["total"] == len(page["items"])
        return [item["id"] for item in page["items"]]

    assert matches(campaign_id=first) == [b, a]
    assert matches(campaign_run=1) == [c, a]
    assert matches(campaign_id=first, campaign_run=1) == [a]
    assert matches(campaign_id=second, campaign_run=2) == []
    if resource == "sessions":
        assert matches(campaign_id=first, mode="exploring") == []
    else:
        assert matches(campaign_id=first, session_id=sessions[1]) == [b]
    for filters in ({"campaign_id": first}, {"campaign_run": 1}, {"campaign_id": first, "campaign_run": 1}):
        assert ok(other.get(path, params=filters))["total"] == 0
    for number in (0, 2**63):
        problem(player.get(path, params={"campaign_run": number}), 422, "validation_error")
