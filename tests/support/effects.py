"""Set up party effects and restore affected characters through the API."""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.clock import TimeUnit
from osrlib.core.effects import Condition, EffectDefinition
from osrlib.crawl.session import GameSession
from osrlib.persistence import save_game

from tests.support.sessions import Oracle, ok

__all__ = ["ASH", "BREE", "SLEEP", "attach", "codes", "restored"]

ASH = "character-0001"
"""The test party's fighter, first in marching order."""
BREE = "character-0002"
"""The test party's cleric."""
SLEEP = EffectDefinition(
    kind="sleep", duration_unit=TimeUnit.TURN, duration_amount=4, condition=Condition.ASLEEP, dispellable=True
)
"""The effect a *sleep* spell puts on a creature, which `wake_member` can end."""


def attach(game: GameSession, definition: EffectDefinition, member_id: str) -> None:
    """Put an effect on a member of an osrlib game, as a spell or a monster would."""
    game.ledger.attach(definition, member_id, clock=game.clock, allocator=game.allocator, registry=game.registry())


def restored(player: TestClient, referee: TestClient, game: GameSession) -> tuple[str, Oracle]:
    """Import a save of an osrlib game, restore it as a player, and return the session's id and an oracle that
    continues from the save."""
    document = save_game(game)
    imported = ok(referee.post("/v1/saves/import", json=document), 201)
    session = ok(player.post(f"/v1/saves/{imported['id']}/restore", json={}), 201)
    return session["id"], Oracle.loaded(document)


def codes(rejections: list[dict[str, Any]]) -> list[str]:
    return [rejection["code"] for rejection in rejections]
