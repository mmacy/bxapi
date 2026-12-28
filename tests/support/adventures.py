"""Build the barrow and test dungeons for session and adventure requests."""

import copy
from typing import Any

from osrlib.core.wilderness import Terrain
from osrlib.crawl.adventure import Adventure, AdventurePlacement, Setting, SettingTown, SitePlacement, TownSpec
from osrlib.crawl.dungeon import (
    DoorSpec,
    DungeonSpec,
    Edge,
    EdgeKind,
    FeatureSpec,
    LevelSpec,
    TrapEffect,
    TrapSpec,
    ValuableSpec,
    WanderingSpec,
)
from osrlib.crawl.gates import FlagEqualsCondition, HasItemCondition
from osrlib.crawl.quests import ObjectiveSpec, QuestSpec, TriggerClause
from osrlib.crawl.region import HexSpec, RegionSpec
from osrlib.crawl.triggers import TimeElapsedPattern

from bxapi.adventures import adventure_document, builtin_adventures

__all__ = [
    "BARROW",
    "BARROW_ID",
    "DOORED_HALL",
    "ENTER_HALL",
    "HALL",
    "MARSH",
    "TRAPPED",
    "a_document",
    "barrow_document",
    "barrow_with_guard_room",
    "hall",
    "two_towns",
    "pearl_quest",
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


def _marsh() -> Adventure:
    """Return an adventure on a map of swamp, where a party without a road soon loses its way.

    The party starts in Alder, at the middle of the map, whose hex is clear. The hall is on the starting chart. The
    party has to find the vault, and a flag hides the crypt.
    """
    level = LevelSpec(number=1, width=2, height=1, entrance=(0, 0), wandering=WanderingSpec(enabled=False))
    names = {"hall": "The Long Hall", "vault": "The Sunken Vault", "crypt": "The Crypt of Names"}
    setting = Setting(
        id="marsh",
        name="The Grey Marsh",
        region=RegionSpec(
            rows=("SSSSSSS",) * 3 + ("SSSPSSS",) + ("SSSSSSS",) * 3,
            legend={"S": Terrain.SWAMP, "P": Terrain.CLEAR},
            places=(HexSpec(at="0101", name="The Heron Stone"),),
        ),
        towns=(SettingTown(id="alder", at="0404", town=TownSpec(name="Alder", description="A town on stilts.")),),
    )
    placement = AdventurePlacement(
        town="alder",
        dungeons={
            "hall": SitePlacement(at="0404"),
            "vault": SitePlacement(at="0201", charted=False),
            "crypt": SitePlacement(at="0601", shown_when=FlagEqualsCondition(key="names_read", value=True)),
        },
    )
    return Adventure(
        name="Across the Marsh",
        town=TownSpec(name="Anytown", description="Never shown."),
        dungeons=tuple(DungeonSpec(id=key, name=name, levels=(level,)) for key, name in names.items()),
        setting=setting,
        placement=placement,
    )


MARSH = _marsh()
"""An adventure with a map, for overland travel. See `_marsh`."""


def a_document(name: str = "Second Barrow", **changes: Any) -> dict[str, Any]:
    """Return a valid adventure document, the built-in barrow under another name."""
    adventure = BARROW.model_copy(update={"name": name, **changes})
    return copy.deepcopy(adventure_document(adventure))


def barrow_document() -> dict[str, Any]:
    return copy.deepcopy(dict(builtin_adventures()[BARROW_ID].document))


def two_towns() -> Adventure:
    """Return the marsh's adventure on a map of clear land with the towns Alder and Birch, one hex apart."""
    setting = Setting(
        id="downs",
        name="The Downs",
        region=RegionSpec(rows=("PPPPPPP",) * 7, legend={"P": Terrain.CLEAR}),
        towns=(
            SettingTown(id="alder", at="0404", town=TownSpec(name="Alder")),
            SettingTown(id="birch", at="0403", town=TownSpec(name="Birch")),
        ),
    )
    return MARSH.model_copy(update={"setting": setting})


def pearl_quest() -> Adventure:
    """Put a pearl at the hall entrance and require it for a quest that lasts a day."""
    pearl = ValuableSpec(id="pearl", kind="gem", name="Black pearl", value_gp=100)
    cache = FeatureSpec(id="shell", kind="treasure_cache", cell=(0, 0), valuables=(pearl,))
    dungeon = HALL.dungeons[0]
    level = dungeon.levels[0].model_copy(update={"features": (cache,)})
    when = TriggerClause(pattern=TimeElapsedPattern(turns=144), conditions=(HasItemCondition(item_id="pearl"),))
    quest = QuestSpec(
        id="vigil",
        name="The Vigil",
        objectives=(ObjectiveSpec(id="wait", name="Keep the pearl", when=when),),
        concludes_adventure=True,
    )
    return HALL.model_copy(update={"dungeons": (dungeon.model_copy(update={"levels": (level,)}),), "quests": (quest,)})
