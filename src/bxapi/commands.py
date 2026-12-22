"""Which osrlib commands a player may send, and which members of a party a player may give orders to.

osrlib has two kinds of command. A play command is an action the players choose, like moving
the party or attacking. A referee command is an action the referee takes, like granting an
item or spawning monsters. A player who could send referee commands could give their party
anything, so the command endpoint accepts a referee command only from a caller with the
referee [`Role`][bxapi.settings.Role].

osrlib marks the kind only in each command's documentation, so this module lists the play
commands by name. A test compares the list with osrlib's documentation, and fails when a new
osrlib release adds a command this module doesn't classify.

A play command can still order a member whose orders only the referee gives, such as a companion that an
adventure put in the party. osrlib's `GameSession.ordered_members` names the members a command orders, and
[`member_for_the_referee`][bxapi.commands.member_for_the_referee] finds the first one a player may not order.
"""

from enum import StrEnum

from osrlib.crawl.commands import Command
from osrlib.crawl.session import GameSession

__all__ = ["PLAY_COMMAND_TYPES", "CommandKind", "command_kind", "member_for_the_referee"]


class CommandKind(StrEnum):
    """Who may send a command: `play` for any caller (`player` or `referee`), or `referee` for a `referee` key only."""

    PLAY = "play"
    """A player or a referee."""
    REFEREE = "referee"
    """Only a referee."""


PLAY_COMMAND_TYPES: frozenset[str] = frozenset(
    {
        "cast_spell",
        "choose_class",
        "close_door",
        "declare_tactical_round",
        "dismiss_retainer",
        "drop_items",
        "end_tactical_turn",
        "engage_battle",
        "enter_dungeon",
        "equip_item",
        "evade",
        "exchange_coins",
        "extinguish_source",
        "force_door",
        "give_items",
        "inspect_treasure",
        "learn_spell",
        "light_source",
        "listen_at_door",
        "move_combatant",
        "move_party",
        "offer_retainer",
        "open_door",
        "parley",
        "pick_lock",
        "prepare_spells",
        "promote_retainer",
        "purchase_equipment",
        "purchase_healing",
        "ready_item",
        "remove_treasure_trap",
        "reorder_party",
        "resolve_battle_round",
        "rest",
        "search",
        "seek_retainers",
        "sell_treasure",
        "settle_retainers",
        "set_party_columns",
        "take_control",
        "take_items",
        "take_tactical_action",
        "take_treasure",
        "travel_to_town",
        "turn_party",
        "turn_undead",
        "unequip_item",
        "use_feature",
        "use_item",
        "use_stairs",
        "wait",
        "wake_member",
        "wedge_door",
    }
)
"""The `command_type` of every play command."""


def command_kind(command_type: str) -> CommandKind:
    """Return whether a command is a play command or a referee command.

    A command type that isn't in
    [`PLAY_COMMAND_TYPES`][bxapi.commands.PLAY_COMMAND_TYPES] counts as a referee command, so
    a player can't send a command type that the list leaves out.

    Args:
        command_type: The command's `command_type`, like `"move_party"`.

    Returns:
        The command's kind.

    Examples:
        ```python
        from bxapi.commands import CommandKind, command_kind

        assert command_kind("move_party") is CommandKind.PLAY
        assert command_kind("grant_item") is CommandKind.REFEREE
        ```
    """
    return CommandKind.PLAY if command_type in PLAY_COMMAND_TYPES else CommandKind.REFEREE


def member_for_the_referee(game: GameSession, command: Command) -> str | None:
    """Return the first member a command orders whom a player may not order, or `None` when a player may send it.

    The player role stands for all the players at once, so a player may order any member who has a controller, whether
    that's a player character, a retainer, or a companion that a player character controls. A member with no controller
    takes orders from the referee.

    A retainer who fails a loyalty check deserts and has no controller either, and a player may order one while an
    encounter is open. A battle round needs a declaration for a deserter, and a turn on a grid has to end, so a game
    with no referee couldn't finish the fight otherwise. osrlib refuses every order that would keep a deserter from
    fleeing.

    Call it while no other request can use the session, and before osrlib executes the command.

    Args:
        game: The session the command is for.
        command: The command a player sent.

    Returns:
        The member's in-session id, such as `"character-0003"`, or `None`.
    """
    party = game.party
    for member_id in game.ordered_members(command):
        if party.controller_of(member_id) is not None:
            continue
        record = party.retainer_record(member_id)
        if game.encounter is None or record is None or not record.deserting:
            return member_id
    return None
