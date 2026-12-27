"""Change adventure and save payloads to exercise validation."""

from collections.abc import Callable
from typing import Any

from osrlib.data import load_monsters

__all__ = ["Change", "ability_param", "add_effect", "add_monster", "monster_field"]

type Change = Callable[[dict[str, Any]], None]
"""A change to a document's payload, in place."""


def add_monster(base: str, change: Callable[[dict[str, Any]], None]) -> Change:
    """Return a change that adds a copy of a bundled monster, changed, to an adventure payload."""

    def apply(payload: dict[str, Any]) -> None:
        monster: dict[str, Any] = load_monsters().get(base).model_dump(mode="json") | {"id": f"bog_{base}"}
        change(monster)
        payload["monsters"] = [*payload.get("monsters", []), monster]

    return apply


def ability_param(tag: str, key: str, value: object) -> Callable[[dict[str, Any]], None]:
    def change(monster: dict[str, Any]) -> None:
        ability = next(ability for ability in monster["abilities"] if ability["tag"] == tag)
        ability["params"][key] = value

    return change


def monster_field(key: str, value: object) -> Callable[[dict[str, Any]], None]:
    def change(monster: dict[str, Any]) -> None:
        monster[key] = value

    return change


def add_effect(kind: str, params: dict[str, object]) -> Change:
    """Return a change that puts an effect with the given params on the first party member."""

    def apply(payload: dict[str, Any]) -> None:
        effect = {
            "effect_id": "effect-0099",
            "definition": {"kind": kind, "params": params},
            "target_ref": payload["party_state"]["party"]["members"][0]["id"],
            "attached_round": 0,
        }
        payload["party_state"]["ledger"]["effects"].append(effect)

    return apply
