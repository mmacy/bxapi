"""Build the barrow and test dungeons for session and adventure requests."""

import copy
from typing import Any

from osrlib.crawl.adventure import Adventure, TownSpec
from osrlib.crawl.dungeon import (
    DoorSpec,
    DungeonSpec,
    Edge,
    EdgeKind,
    LevelSpec,
    TrapEffect,
    TrapSpec,
    WanderingSpec,
)

from bxapi.adventures import adventure_document, builtin_adventures

__all__ = [
    "BARROW",
    "BARROW_ID",
    "DOORED_HALL",
    "ENTER_HALL",
    "HALL",
    "TRAPPED",
    "a_document",
    "barrow_document",
    "barrow_with_guard_room",
    "hall",
]

BARROW_ID = "builtin-barrow"
BARROW = builtin_adventures()[BARROW_ID].adventure


def barrow_with_guard_room(**changes: Any) -> Adventure:
    """Return the barrow with fields of its guard room, the area two steps east of the entrance, changed."""
    dungeon = BARROW.dungeons[0]
    level = dungeon.levels[0]
    guard_room, *others = level.areas
    areas = (guard_room.model_copy(update=changes), *others)
    levels = (level.model_copy(update={"areas": areas}), *dungeon.levels[1:])
    return BARROW.model_copy(update={"dungeons": (dungeon.model_copy(update={"levels": levels}),)})


TRAPPED = barrow_with_guard_room(
    encounter=None, trap=TrapSpec(kind="room", trigger="enter", effect=TrapEffect(damage_dice="1d2"))
)
"""The barrow with a room trap and no goblins in its guard room."""


def hall(*, door: bool = False) -> Adventure:
    """Return an adventure whose one level is a dark hall 45 cells long, entered at its west end.

    In a dungeon, osrlib caps the distance of a spawn at the party's longest straight line of sight, which in the
    barrow is a few cells. A test that needs monsters farther off plays here. With `door`, a door that has no lock
    closes the east side of the entrance, and a party on the cell east of it sees 430 feet. The level has no
    wandering monsters.
    """
    edges = {f"{x},0:west": Edge(kind=EdgeKind.OPEN) for x in range(1, 45)}
    if door:
        edges["1,0:west"] = Edge(kind=EdgeKind.DOOR, door=DoorSpec())
    level = LevelSpec(
        number=1, width=45, height=1, entrance=(0, 0), edges=edges, wandering=WanderingSpec(enabled=False)
    )
    dungeon = DungeonSpec(id="hall", name="The Long Hall", levels=(level,))
    return Adventure(name="A Long Walk", town=TownSpec(name="Startingdale"), dungeons=(dungeon,))


HALL = hall()
DOORED_HALL = hall(door=True)
ENTER_HALL = {"command_type": "enter_dungeon", "dungeon_id": "hall"}


def a_document(name: str = "Second Barrow", **changes: Any) -> dict[str, Any]:
    """Return a valid adventure document, the built-in barrow under another name."""
    adventure = BARROW.model_copy(update={"name": name, **changes})
    return copy.deepcopy(adventure_document(adventure))


def barrow_document() -> dict[str, Any]:
    return copy.deepcopy(dict(builtin_adventures()[BARROW_ID].document))
