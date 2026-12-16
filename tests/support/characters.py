"""Build characters and party members for HTTP tests."""

from typing import Any

import pytest
from osrlib.core.abilities import AbilityScore
from osrlib.core.alignment import Alignment
from osrlib.core.character import CHARACTER_CREATION_STREAM, Character, CharacterCreationResult, create_character
from osrlib.core.rng import RngStreams
from osrlib.core.ruleset import Ruleset
from osrlib.core.spells import MemorizedSpell, memorize_spells
from osrlib.data import load_classes, load_spells
from osrlib.errors import ContentValidationError

__all__ = [
    "FIGHTER",
    "caster_with_door_spells",
    "character_at",
    "osrlib_character",
    "roll_characters",
    "two_list_caster",
]


def roll_characters() -> list[Character]:
    stream = RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM)
    return [
        create_character(
            name=name, class_id=class_id, alignment=Alignment.LAWFUL, ruleset=Ruleset(), stream=stream
        ).character
        for name, class_id in (("Ash", "fighter"), ("Bree", "cleric"))
    ]


def character_at(name: str, class_id: str, level: int) -> Character:
    """Return a character of `level` with scores of 10 and 400 hit points, so nobody falls by chance."""
    definition = load_classes().get(class_id)
    return Character(
        name=name,
        class_id=class_id,
        race=definition.race,
        level=level,
        xp=definition.row(level).xp,
        scores=dict.fromkeys(AbilityScore, 10),
        alignment=Alignment.LAWFUL,
        max_hp=400,
        current_hp=400,
    )


def caster_with_door_spells() -> Character:
    """Return a third-level magic-user with *hold portal* and *knock* memorized."""
    wren = character_at("Wren", "magic_user", 3)
    wren.spell_book = ("hold_portal", "knock")
    memorize_spells(
        wren,
        load_classes().get("magic_user"),
        load_spells(),
        [MemorizedSpell(spell_id="hold_portal"), MemorizedSpell(spell_id="knock")],
    )
    return wren


FIGHTER = {"name": "Hild", "class_id": "fighter", "alignment": "lawful"}


def osrlib_character(
    seed: int, class_id: str = "fighter", *, ruleset: Ruleset | None = None, **choices: Any
) -> CharacterCreationResult:
    return create_character(
        name="Hild",
        class_id=class_id,
        alignment=Alignment.LAWFUL,
        ruleset=ruleset or Ruleset(),
        stream=RngStreams(master_seed=seed).get(CHARACTER_CREATION_STREAM),
        **choices,
    )


def two_list_caster() -> dict[str, Any]:
    """Return the document of a character whose custom class casts from both spell lists, which osrlib refuses."""
    witch = load_classes().get("magic_user").model_copy(update={"id": "witch", "name": "Witch"})
    hex_the_witch = create_character(
        name="Hex",
        class_id=witch.id,
        custom_class=witch,
        alignment=Alignment.NEUTRAL,
        ruleset=Ruleset(),
        stream=RngStreams(master_seed=8).get(CHARACTER_CREATION_STREAM),
        starting_spell_ids=["sleep"],
    ).character
    document: dict[str, Any] = hex_the_witch.to_document()
    divine = next(ability for ability in load_classes().get("cleric").abilities if ability.tag == "divine_magic")
    document["payload"]["custom_class"]["abilities"].append(divine.model_dump(mode="json"))
    with pytest.raises(ContentValidationError, match="at most one divine_magic or arcane_magic"):
        Character.from_document(document)
    return document
