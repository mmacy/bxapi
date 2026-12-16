from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.spells import MemorizedSpell, memorize_spells
from osrlib.data import load_classes, load_spells

from .support.characters import character_at
from .support.scenario import Scenario
from .support.sessions import ENTER

CELL = "cell:barrow:1:{x},0"


def darkness(caster: str, x: int) -> dict[str, Any]:
    """Return a cast of the reverse of *light* at the barrow cell `(x, 0)`, which is *darkness*."""
    return {
        "command_type": "cast_spell",
        "character_id": caster,
        "spell_id": "light_mu",
        "mode": "darken",
        "targets": [CELL.format(x=x)],
        "reversed": True,
    }


def test_darkness_cast_on_a_cell_puts_out_the_light_of_a_party_within_its_radius(
    player: TestClient, referee: TestClient
) -> None:
    wren = character_at("Wren", "magic_user", 3)
    wren.spell_book = ("light_mu",)
    memorize_spells(
        wren, load_classes().get("magic_user"), load_spells(), [MemorizedSpell(spell_id="light_mu", reversed=True)] * 2
    )
    play = Scenario(player, referee, [character_at("Hild", "fighter", 3), wren], seed=13)
    hild, wren_id = play.members
    for command in (
        ENTER,
        {"command_type": "grant_item", "character_id": hild, "item_id": "torch"},
        {"command_type": "grant_item", "character_id": hild, "item_id": "tinder_box"},
        {"command_type": "light_source", "character_id": hild, "item_id": "torch", "until_lit": True},
    ):
        play.play(command)

    def searches() -> list[str]:
        rejections = play.view()["search_rejections"]
        return sorted({rejection["code"] for member in rejections.values() for rejection in member["secret_doors"]})

    assert searches() == []

    # Darkness three cells away, beyond its 15 foot radius, leaves the party's torch working.
    play.play(darkness(wren_id, 3))
    assert searches() == []

    # Darkness on the party's own cell puts the torch out for as long as the spell lasts, and the torch keeps burning.
    before = play.view()["supplies"]["light_burning_rounds"]
    play.play(darkness(wren_id, 0))
    assert searches() == ["exploration.action.requires_light"]
    assert play.view()["supplies"]["light_burning_rounds"] <= before
