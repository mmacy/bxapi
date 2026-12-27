"""Replaying a saved game from its start, to check that its command log leads to the saved state.

A save has the game's *opening*, its state before the first command, and the log of every command the session
accepted. osrlib's `replay_session` runs the log again from the opening.
[`replay_stored_save`][bxapi.replay.replay_stored_save] does that and compares the result with the save. It writes
nothing.

A replay can use a processor for several seconds, and Python can't stop it halfway. So two settings limit what the
server replays, and each process replays one save at a time.
"""

import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from itertools import islice

from osrlib.core.clock import ROUNDS_PER_DAY
from osrlib.crawl.session import GameSession
from osrlib.errors import OsrlibError
from osrlib.persistence import replay_session, session_state

from bxapi.errors import MAX_DETAIL_LENGTH, replay_busy, replay_too_long, replay_unavailable, shorten
from bxapi.session_manager import load_stored_save

__all__ = ["MAX_DIFFERENCES", "Replay", "ReplayOutcome", "replay_stored_save"]

MAX_DIFFERENCES = 100
"""The most differences a [`Replay`][bxapi.replay.Replay] lists."""

_FIXED_WORK_PER_DAY = 16
"""The part of a day's work that doesn't depend on the party, in members.

osrlib spends time on each day that passes and on each member's day. In timed replays of 700 to 1,400 days with 1 to 20
members, the first cost about as much as 16 of the second."""

_replaying = threading.Lock()


class ReplayOutcome(StrEnum):
    """How a replay ended."""

    MATCHES = "matches"
    """The replay ran every command and reached the saved state."""
    DIFFERS = "differs"
    """The replay ran every command and reached another state."""
    STOPPED = "stopped"
    """The replay couldn't start from the opening, or osrlib refused one of the commands."""


@dataclass(frozen=True)
class Replay:
    """What replaying a save found."""

    outcome: ReplayOutcome
    """How the replay ended."""
    commands: int
    """How many commands the save's log has."""
    recorded_engine_version: str
    """The osrlib version that started the game."""
    differences: tuple[str, ...] = ()
    """The path of each value that differs between the save and the replay, at most
    [`MAX_DIFFERENCES`][bxapi.replay.MAX_DIFFERENCES] of them."""
    events_match: bool | None = None
    """Whether the replay emitted the events in the save's log. `None` if the save has no events or the replay
    stopped."""
    detail: str | None = None
    """Why the replay stopped, or `None`."""
    game: GameSession | None = None
    """The replayed game, or `None` if the replay stopped."""


def replay_stored_save(save_id: str, document: Mapping[str, object], *, max_commands: int, max_work: int) -> Replay:
    """Replay a stored save from its opening and compare the result with the save.

    Two parts of the state are left out of the comparison: `adventure_state.listener_state`, because a replay runs the
    commands that listeners issued and not the listeners, and `run.event_log`, which has its own answer in
    [`events_match`][bxapi.replay.Replay.events_match].

    Args:
        save_id: The save's id, for the log.
        document: The save's stored document. The function doesn't change it.
        max_commands: The most commands the log may have.
        max_work: The most work the replay may take: the days that passed in the game, times the number of party
            members plus 16.

    Returns:
        What the replay found.

    Raises:
        ApiError: With status 409 and the code `replay_busy` if this process is replaying another save,
            `replay_unavailable` if the save has no opening, or `replay_too_long` if the log is over a limit. With
            status 500 and the code `session_unreadable` if the installed osrlib can't load the save.

    Examples:
        ```python
        from osrlib.core.alignment import Alignment
        from osrlib.core.character import CHARACTER_CREATION_STREAM, create_character
        from osrlib.core.rng import RngStreams
        from osrlib.core.ruleset import Ruleset
        from osrlib.crawl.commands import EnterDungeon
        from osrlib.crawl.party import Party
        from osrlib.crawl.session import GameSession
        from osrlib.persistence import save_game

        from bxapi.adventures import builtin_adventures
        from bxapi.replay import replay_stored_save

        stream = RngStreams(master_seed=1).get(CHARACTER_CREATION_STREAM)
        hero = create_character(
            name="Hild", class_id="fighter", alignment=Alignment.LAWFUL, ruleset=Ruleset(), stream=stream
        ).character
        game = GameSession.new(Party(members=[hero]), builtin_adventures()["builtin-barrow"].adventure, seed=1)
        game.execute(EnterDungeon(dungeon_id="barrow"))

        replay = replay_stored_save("sav_example", save_game(game), max_commands=10, max_work=10)
        assert (replay.outcome, replay.commands, replay.events_match) == ("matches", 1, True)
        ```
    """
    with _only_replay():
        saved = load_stored_save(save_id, document)
        if saved.opening is None:
            raise replay_unavailable()
        commands = len(saved.command_log)
        version = str(saved.opening["engine_version"])

        def stopped(detail: str) -> Replay:
            return Replay(ReplayOutcome.STOPPED, commands, version, detail=shorten(detail, MAX_DETAIL_LENGTH))

        started = _opening_rounds(saved.opening)
        if started is None:
            return stopped(
                "the save's opening has no clock with a whole number of rounds, so there's no start to replay"
            )
        _require_within("commands", commands, max_commands)
        daily = len(saved.party.members) + _FIXED_WORK_PER_DAY
        _require_within("work", max(0, saved.clock.rounds - started) * daily // ROUNDS_PER_DAY, max_work)
        try:
            game = replay_session(document)
        except OsrlibError as error:
            return stopped(str(error))
        before, events = _compared_state(saved)
        after, replayed_events = _compared_state(game)
        differences = tuple(islice(_differences(before, after), MAX_DIFFERENCES))
        return Replay(
            ReplayOutcome.DIFFERS if differences else ReplayOutcome.MATCHES,
            commands,
            version,
            differences=differences,
            events_match=next(_differences(events, replayed_events), None) is None if events else None,
            game=game,
        )


@contextmanager
def _only_replay() -> Iterator[None]:
    # A request that waited would take a worker thread from the other requests for as long as the replay runs.
    if not _replaying.acquire(blocking=False):
        raise replay_busy()
    try:
        yield
    finally:
        _replaying.release()


def _opening_rounds(opening: Mapping[str, object]) -> int | None:
    # `load_game` checks that `party_state` is a map, and nothing inside it.
    match opening.get("party_state"):
        case {"clock": {"rounds": int(rounds)}} if not isinstance(rounds, bool) and rounds >= 0:
            return rounds
        case _:
            return None


def _require_within(limit: str, value: int, maximum: int) -> None:
    if value > maximum:
        raise replay_too_long(limit, value, maximum)


def _compared_state(game: GameSession) -> tuple[dict[str, object], list[object]]:
    """Return the game's state without the two parts that are left out of the comparison, and its events."""
    state = session_state(game)
    events = state["run"].pop("event_log")
    del state["adventure_state"]["listener_state"]
    return state, events


def _differences(saved: object, replayed: object, path: str = "") -> Iterator[str]:
    """Yield the path of each value that differs between two values from JSON."""
    if isinstance(saved, dict) and isinstance(replayed, dict):
        for key in {**saved, **replayed}:
            inner = f"{path}.{key}" if path else str(key)
            if key in saved and key in replayed:
                yield from _differences(saved[key], replayed[key], inner)
            else:
                yield shorten(inner, MAX_DETAIL_LENGTH)
    elif isinstance(saved, list) and isinstance(replayed, list) and len(saved) == len(replayed):
        for index, pair in enumerate(zip(saved, replayed, strict=True)):
            yield from _differences(*pair, f"{path}.{index}" if path else str(index))
    elif type(saved) is not type(replayed) or saved != replayed:
        # Python's `==` takes `true` and 1 for the same value, and so does `==` on a list or a dict that has them.
        yield shorten(path, MAX_DETAIL_LENGTH)
