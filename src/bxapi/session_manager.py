"""The live sessions: loading them, running one command at a time on each, and writing each change.

[`create_app`][bxapi.app.create_app] makes one [`SessionManager`][bxapi.session_manager.SessionManager]
and puts it at `app.state.sessions`. The session routers call it for everything that runs a game
or reads a running one. Session info, the list of sessions, renaming, deleting, and saving use the
database directly, because the `sessions` table has the columns they need.

The database is the record of every session. The manager keeps a bounded cache of loaded
sessions so that a command doesn't have to load the save document each time. A loaded session is
a copy of what the database has:

- Each session has a lock. A request holds it while it executes a command or reads the session,
  so the server runs one request at a time on each session, and requests for separate sessions
  run in parallel.
  A request waits at most [`LOCK_TIMEOUT_SECONDS`][bxapi.session_manager.LOCK_TIMEOUT_SECONDS]
  for the lock, and then gets 409 `session_busy` without having done anything.
- Before a request uses a loaded copy, the manager compares the copy's revision with the
  revision in the database. When they differ, another server process changed the session, and
  the manager loads it again.
- After osrlib accepts a command, the manager writes the save document, the mode, the
  clock, and the new revision with a compare-and-swap: the write happens only if the database
  still has the revision the command started from. When it doesn't, another process wrote first,
  so the manager drops its loaded copy and the request gets 409 `session_busy`.
- The manager registers osrlib's `Interpreter` on every session it creates, restores, or loads,
  so the adventure's triggers and quests run, and a loaded session plays on as the original
  would have.
- A new session gets a cryptographically random key for osrlib's opaque player feature
  handles. The session's stored save contains the key, so cache and process reloads keep the same
  handles. Player and referee views never contain it. A restore uses the key in the save. A legacy
  save without a key stays keyless and keeps osrlib's seed-derived compatibility handles.
"""

import logging
import re
import secrets
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from osrlib.core.ruleset import Ruleset
from osrlib.core.validation import Rejection
from osrlib.crawl.adventure import Adventure, AdventurePlacement, Setting, validate_adventure
from osrlib.crawl.commands import (
    AddMember,
    CarryOn,
    Command,
    CommandResult,
    EnrolRecruit,
    HoldUntilEncounterEnds,
    JoinParty,
    LeaveBehind,
    OfferRetainer,
    PaymentPreview,
    PurchaseEquipment,
    PurchaseHealing,
    Rejoin,
    SeekRetainers,
    SessionMode,
    UseFeature,
)
from osrlib.crawl.interpreter import Interpreter
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.crawl.views import PlayerView, build_player_view
from osrlib.data import load_equipment, load_monsters
from osrlib.errors import ContentValidationError, OsrlibError, StartRefused
from osrlib.persistence import load_game, save_game
from pydantic import ValidationError

from bxapi.db import Database, SessionFields, SessionRow, utc_now
from bxapi.errors import ApiError, conflict, invalid, not_found

__all__ = [
    "LOCK_TIMEOUT_SECONDS",
    "MAX_PARTY_SIZE",
    "MAX_WAITING_CHARACTERS",
    "Executed",
    "Held",
    "PaymentCommand",
    "Previewed",
    "SessionManager",
    "Snapshot",
    "load_stored_save",
    "party_full",
    "party_too_large",
    "session_busy",
    "session_fields",
    "session_unreadable",
    "validate_loaded_adventure",
]

LOCK_TIMEOUT_SECONDS = 5.0
"""How long a request waits for a session's lock before it gets 409 `session_busy`.

Each waiting request occupies one of the server's worker threads, so the limit keeps requests for one slow session
from taking every thread and stalling requests for other sessions and other clients."""

MAX_PARTY_SIZE = 20
"""The most members in a new party or a `CarryOn` selection. A party at this size can't add members by command.
An adventure's triggers can still add members, and an imported save can have a larger party."""

MAX_WAITING_CHARACTERS = 100
"""The most characters a party can leave waiting in town by command. A fallen party's departures are permanent."""

PaymentCommand = PurchaseEquipment | PurchaseHealing | SeekRetainers | UseFeature
"""The commands that osrlib's `GameSession.preview_payment` accepts."""

_PARTY_REFUSALS = frozenset({"session.start.party_invalid", "session.start.party_fallen"})
"""The codes of osrlib's refusals of a new game that are about the party."""

_RESERVED_SLASH = re.compile(r'(?<=@)([a-z0-9][a-z0-9_-]{0,39})/(?!")')
"""The key and the slash of an id of the form `@<key>/<id>`, which osrlib 3.0 reserved, in an adventure's JSON.

The pattern leaves out a string that ends at the slash, because the form needs something after it. The id can be
anywhere in the string, because a name such as `lasting_modifier:@mines/bless` has to change together with the id in
it."""

_FIRST_STAND_IN = 0xA1
"""The first code point to try in place of the slash of a reserved id. It's the first printable one after ASCII."""

_log = logging.getLogger("bxapi")

type _Key = tuple[str, str]
"""A client name and a session id. The cache key includes the client, so a request finds only its
client's sessions."""


@dataclass(frozen=True, slots=True)
class Executed:
    """What happened when a session executed a command."""

    result: CommandResult
    """osrlib's result: whether the session accepted the command, and its rejections or events."""
    mode: SessionMode
    """The session's mode after the command."""
    revision: int
    """The session's revision after the command. A refused command leaves it unchanged."""
    view: PlayerView | None = None
    """osrlib's player view of the session after the command, when the caller asked for it."""


@dataclass(frozen=True, slots=True)
class Previewed:
    """What a session would answer for a command, without having executed it."""

    rejections: tuple[Rejection, ...]
    """osrlib's rejections, in the order `execute` returns them. Empty when the session would accept the command."""
    revision: int
    """The session's revision, which the preview leaves unchanged."""


@dataclass(frozen=True, slots=True)
class Snapshot[T]:
    """What a reader returned from a session, with the revision the session was at when it read."""

    value: T
    """What the reader returned."""
    revision: int
    """The session's revision while the reader ran. No command can run on the session between the read and this
    revision."""


@dataclass(frozen=True, slots=True)
class Held:
    """A game and revision from [`hold`][bxapi.session_manager.SessionManager.hold]."""

    game: GameSession
    """The stored game. Use it for osrlib's checks only. Never execute a command on it."""
    revision: int
    """The revision of the locked game."""


@dataclass(frozen=True, slots=True)
class _Loaded:
    game: GameSession
    revision: int


class _Slot:
    """The lock of one session, and its loaded copy while it's in the cache.

    `users` counts the requests that hold the lock or wait for it. The manager removes a slot when
    the session leaves the cache and `users` is 0. So a request that arrives after the manager evicts
    a session, while another request still uses it, waits on the same lock as that request.
    """

    __slots__ = ("loaded", "lock", "users")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0
        self.loaded: _Loaded | None = None


def session_fields(game: GameSession, *, name: str | None, adventure_id: str | None) -> SessionFields:
    """Return the session fields for [`open_run`][bxapi.db.Database.open_run] or a standalone session.

    Args:
        game: The game to store.
        name: The session's name, or `None` to use the adventure's name.
        adventure_id: The stored or built-in adventure's id, or `None` if the game has no such id.

    Returns:
        The save document and the session info that describes it.
    """
    return SessionFields(
        name=name if name is not None else game.adventure.name,
        adventure_id=adventure_id,
        adventure_name=game.adventure.name,
        mode=game.mode.value,
        clock_rounds=game.clock.rounds,
        ruleset=game.ruleset.model_dump(mode="json"),
        document=save_game(game),
    )


def session_unreadable(resource: str) -> ApiError:
    """Build the 500 for a stored session or save that osrlib can't load.

    The detail contains nothing from osrlib's message, which can quote the stored state.

    Args:
        resource: What the server tried to load: `"session"` or `"save"`.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `session_unreadable`.
    """
    return ApiError(500, "session_unreadable", f"The server can't load this {resource}'s stored state.")


def session_busy(revision: int, *, waited_seconds: float | None = None) -> ApiError:
    """Build the 409 for a request that did nothing because another request had the session.

    Args:
        revision: The session's revision.
        waited_seconds: How long the request waited for the session's lock before it gave up.
            `None` means that another server process wrote the session after this request read it.

    Returns:
        An [`ApiError`][bxapi.errors.ApiError] with the code `session_busy` and the session's
        `revision`.
    """
    if waited_seconds is None:
        cause = (
            "Another server process wrote the session after this request read it and before this request wrote it, "
            "so the command had no effect."
        )
    else:
        cause = (
            f"Another request used the session for more than {waited_seconds:g} seconds, so this request did nothing."
        )
    return conflict(
        "session_busy",
        f"{cause} The session is at revision {revision}. If you sent expected_revision, read the session before you "
        "decide what to do: when the revision has changed, the same request gets revision_conflict. If you didn't "
        "send expected_revision, send the request again.",
        revision=revision,
    )


def _unreadable(resource: str, resource_id: str, error: OsrlibError) -> ApiError:
    # osrlib's message can quote the stored document, which can contain what only the referee may see, so the
    # message goes to the log and never to the caller.
    _log.error("osrlib can't load the stored %s %s: %s", resource, resource_id, error)
    return session_unreadable(resource)


def party_too_large() -> ApiError:
    """Return the 422 `party_invalid` for a party that would have more members than the server allows.

    The limit is [`MAX_PARTY_SIZE`][bxapi.session_manager.MAX_PARTY_SIZE].
    """
    return invalid("party_invalid", f"A new party or a `carry_on` selection can have at most {MAX_PARTY_SIZE} members.")


def party_full() -> ApiError:
    """Return the 422 `party_invalid` for a command that adds a member to a party that has no room for one.

    The limit is [`MAX_PARTY_SIZE`][bxapi.session_manager.MAX_PARTY_SIZE].
    """
    return invalid(
        "party_invalid", f"No command can add a member to a party that already has {MAX_PARTY_SIZE} members or more."
    )


def validate_loaded_adventure(game: GameSession) -> None:
    """Run osrlib's checks on the adventure in a loaded save, the checks `GameSession.new` runs on a new game.

    osrlib's `load_game` makes only some of the checks of `validate_adventure`. Without the others, a save can load
    and then fail during play, or show the players a hidden objective.

    One difference from a new game is allowed. osrlib 3.0 reserved ids of the form `@<key>/<id>`, and it still plays
    an older game whose adventure has one. When osrlib refuses the adventure, the server gives those ids another form
    in a copy, everywhere in the adventure, and checks the copy. The adventure passes only if the copy has no problem.

    Args:
        game: A session from `load_game`.

    Raises:
        osrlib.errors.ContentValidationError: If the adventure has any problem other than a reserved id, such as a
            reference to a monster, an item, an area, or a quest that doesn't exist, or a treasure type letter
            outside `A` to `V`. A save stored under an earlier osrlib can fail a check that the installed
            osrlib added.
    """
    try:
        validate_adventure(game.adventure, load_monsters(), load_equipment())
    except ContentValidationError:
        unreserved = _without_reserved_ids(game.adventure)
        if unreserved is None:
            raise
        try:
            validate_adventure(unreserved, load_monsters(), load_equipment())
        except ContentValidationError:
            pass
        else:
            return
        # osrlib's reasons for the adventure in the save, and not for the copy.
        raise


def _without_reserved_ids(adventure: Adventure) -> Adventure | None:
    """Return a copy in which no id has the reserved form, or `None` if the adventure has none or can't be copied.

    The copy has another character in place of each reserved id's slash, one that the adventure doesn't have anywhere.
    So equal ids stay equal, different ids stay different, and every id keeps its length and its `@`, and every other
    check of osrlib's has the same result for the copy.
    """
    text = adventure.model_dump_json()
    if _RESERVED_SLASH.search(text) is None:
        return None
    used = set(text)
    # Only a text that has every printable character of Unicode leaves none to use.
    unused = (character for code in range(_FIRST_STAND_IN, sys.maxunicode + 1) if (character := chr(code)) not in used)
    stand_in = next((character for character in unused if character.isprintable()), None)
    if stand_in is None:
        return None
    try:
        return Adventure.model_validate_json(_RESERVED_SLASH.sub(rf"\1{stand_in}", text))
    except ValidationError:
        return None


def load_stored_save(save_id: str, document: Mapping[str, object]) -> GameSession:
    """Load a stored save document to restore it, and check its adventure.

    Args:
        save_id: The save's id, for the log.
        document: The save's stored document.

    Returns:
        The loaded session, with no listeners registered.

    Raises:
        ApiError: With status 500 and the code `session_unreadable`, if the installed osrlib can't load the
            document or refuses its adventure. The response contains nothing from osrlib's message, and the
            server logs the message with the save's id.
    """
    try:
        game = load_game(document)
        validate_loaded_adventure(game)
    except OsrlibError as error:
        raise _unreadable("save", save_id, error) from error
    return game


class SessionManager:
    """The server's running sessions, each loaded at most once and used by one request at a time.

    Args:
        db: The database that stores the sessions.
        cache_size: The most sessions to keep loaded. When a request loads one more, the manager
            drops the session used longest ago. A request that's using a dropped session finishes
            with its copy, and the next request loads the session from the database again.
        lock_timeout: How long a request waits for a session's lock, in seconds.
        now: The function that returns the current time for `updated_at`, in the format of
            [`utc_now`][bxapi.db.utc_now].

    Examples:
        ```python
        from osrlib.core.alignment import Alignment
        from osrlib.core.character import CHARACTER_CREATION_STREAM, create_character
        from osrlib.core.rng import RngStreams
        from osrlib.core.ruleset import Ruleset
        from osrlib.crawl.commands import EnterDungeon
        from osrlib.crawl.party import Party

        from bxapi.adventures import builtin_adventures
        from bxapi.db import Database
        from bxapi.session_manager import SessionManager

        stream = RngStreams(master_seed=1).get(CHARACTER_CREATION_STREAM)
        hero = create_character(
            name="Hild", class_id="fighter", alignment=Alignment.LAWFUL, ruleset=Ruleset(), stream=stream
        ).character
        barrow = builtin_adventures()["builtin-barrow"].adventure

        db = Database(":memory:")
        manager = SessionManager(db, cache_size=8)
        row = manager.start(
            "local",
            name=None,
            adventure_id="builtin-barrow",
            adventure=barrow,
            party=Party(members=[hero]),
            seed=7,
            ruleset=None,
        )
        executed = manager.execute("local", row.id, EnterDungeon(dungeon_id="barrow"))
        assert executed.result.accepted and executed.revision == 1
        assert db.get_session_revision("local", row.id) == 1
        db.close()
        ```
    """

    def __init__(
        self,
        db: Database,
        *,
        cache_size: int,
        lock_timeout: float = LOCK_TIMEOUT_SECONDS,
        now: Callable[[], str] = utc_now,
    ) -> None:
        self._db = db
        self._cache_size = cache_size
        self._lock_timeout = lock_timeout
        self._now = now
        # The mutex guards `_slots`, `_cache`, and each slot's `users` and `loaded`. A request never
        # waits for a session's lock while it holds the mutex, so the two can't deadlock.
        self._mutex = threading.Lock()
        self._slots: dict[_Key, _Slot] = {}
        self._cache: OrderedDict[_Key, _Slot] = OrderedDict()

    # Starting sessions

    def start(
        self,
        client: str,
        *,
        name: str | None,
        adventure_id: str,
        adventure: Adventure,
        party: Party,
        seed: int,
        ruleset: Ruleset | None,
        setting: Setting | None = None,
        placement: AdventurePlacement | None = None,
    ) -> SessionRow:
        """Start a new game in town and store it at revision 0.

        The game gets a fresh 32-byte key for opaque player feature handles. osrlib stores the
        key in the session's save document. The player and referee views never return the key.

        Args:
            client: The client the session belongs to.
            name: The session's name, or `None` for the adventure's name.
            adventure_id: The id of the adventure, for session info.
            adventure: The adventure to play.
            party: The party, in marching order. `GameSession.new` gives each member without an
                id the next `character-NNNN` id.
            seed: The master seed.
            ruleset: The optional rules, or `None` for the rules as written.
            setting: The map to use in place of any map the adventure includes.
            placement: The adventure's home town and dungeon sites on that map. Pass both
                `setting` and `placement`, or omit both to use the adventure as written.

        Returns:
            The stored session.

        Raises:
            ApiError: With status 422 and the code `party_invalid`, if the party has more than
                [`MAX_PARTY_SIZE`][bxapi.session_manager.MAX_PARTY_SIZE] members, or if osrlib refuses
                the party, like one in which two members arrive with the same id. The error then has
                osrlib's `rejections`. osrlib keeps an id a member already has, and skips it when it
                assigns ids to the others. A command identifies a party member by id.
            osrlib.errors.StartRefused: If `GameSession.new` refuses the adventure, setting, or placement.
            ValueError: If you pass only one of `setting` and `placement`.
        """
        if len(party.members) > MAX_PARTY_SIZE:
            raise party_too_large()
        try:
            game = GameSession.new(
                party,
                adventure,
                seed=seed,
                ruleset=ruleset,
                player_handle_key=secrets.token_bytes(32),
                setting=setting,
                placement=placement,
            )
        except StartRefused as error:
            # The API reports a party that osrlib can't start with as party_invalid, and any other refusal is about
            # the adventure.
            if any(rejection.code in _PARTY_REFUSALS for rejection in error.rejections):
                raise invalid("party_invalid", str(error), rejections=list(error.rejections)) from error
            raise
        return self._store_new(client, name=name, adventure_id=adventure_id, game=game)

    def restore(
        self,
        client: str,
        *,
        name: str | None,
        adventure_id: str | None,
        game: GameSession,
        campaign_id: str | None = None,
        campaign_run: int | None = None,
    ) -> SessionRow:
        """Store a session that osrlib's `load_game` loaded from a save document, as a new session at revision 0.

        Args:
            client: The client the new session belongs to.
            name: The session's name, or `None` for the adventure's name.
            adventure_id: The id of the adventure the save's session played, or `None` when the
                save has no adventure id, like an imported save.
            game: The loaded session, with no listeners registered.
            campaign_id: The save's campaign id, if linked.
            campaign_run: The run number from the same save, if linked.

        Returns:
            The stored session.
        """
        return self._store_new(
            client, name=name, adventure_id=adventure_id, game=game, campaign_id=campaign_id, campaign_run=campaign_run
        )

    def _store_new(
        self,
        client: str,
        *,
        name: str | None,
        adventure_id: str | None,
        game: GameSession,
        campaign_id: str | None = None,
        campaign_run: int | None = None,
    ) -> SessionRow:
        _attach_listeners(game)
        row = self._db.insert_session(
            client,
            campaign_id=campaign_id,
            campaign_run=campaign_run,
            **session_fields(game, name=name, adventure_id=adventure_id),
        )
        with self._locked((client, row.id)) as slot:
            self._remember((client, row.id), slot, _Loaded(game, row.revision))
        return row

    def adopt(self, client: str, row: SessionRow, game: GameSession) -> None:
        """Register listeners and cache a game after [`open_run`][bxapi.db.Database.open_run] commits.

        If either step fails, the server logs the failure and can load the game on the next request.

        Args:
            client: The client the session belongs to.
            row: The session row the database returned.
            game: The game you stored, with no listeners registered.
        """
        try:
            _attach_listeners(game)
            key = (client, row.id)
            with self._locked(key) as slot:
                self._remember(key, slot, _Loaded(game, row.revision))
        except Exception:
            _log.exception("Couldn't cache the stored session %s", row.id)

    # Using sessions

    @contextmanager
    def hold(self, client: str, session_id: str) -> Iterator[Held]:
        """Lock a session for a read at a known revision.

        If a campaign change depends on the read, take the campaign's lock first. Check the session revision
        in the transaction too, because another server process can still write the session.

        Args:
            client: The caller's client.
            session_id: The session's id.

        Yields:
            The game and its revision. Use the game only for reads inside the block.

        Raises:
            ApiError: With 404 `not_found` if the client has no such session, 409 `session_busy`
                if the lock times out, or 500 `session_unreadable` if osrlib can't load the game.
        """
        key = (client, session_id)
        with self._locked(key) as slot:
            loaded = self._current(key, slot)
            yield Held(loaded.game, loaded.revision)

    def execute(
        self,
        client: str,
        session_id: str,
        command: Command,
        *,
        expected_revision: int | None = None,
        with_view: bool = False,
        authorize: Callable[[GameSession], None] | None = None,
    ) -> Executed:
        """Execute one command, and write the session to the database if osrlib accepted it.

        The database has the new state before the method returns. When osrlib refuses the
        command, the method writes nothing and leaves the revision as it was.

        The manager refuses a command that adds a member, such as `AddMember`, `EnrolRecruit`, or `Rejoin`, on a
        party of [`MAX_PARTY_SIZE`][bxapi.session_manager.MAX_PARTY_SIZE] members before osrlib sees it, so the size
        check comes before osrlib's own checks, like the one for the session's mode. It refuses a `CarryOn` that names
        more characters than that in the same way. A `LeaveBehind` needs room in town unless the party has fallen.

        Args:
            client: The caller's client.
            session_id: The session's id.
            command: The command to execute.
            expected_revision: The revision the caller expects the session to have, or `None` to
                skip the check.
            with_view: Whether to build osrlib's player view after the command, before any other
                request can use the session.
            authorize: A function that raises an [`ApiError`][bxapi.errors.ApiError] when the caller may not send the
                command to the session as it is now. The manager calls it while it holds the session's lock, after the
                check of `expected_revision` and before every other check. The function must not change the session.

        Returns:
            osrlib's result, with the session's mode and revision after the command.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no session with
                that id. With status 409 and the code `revision_conflict`, if `expected_revision`
                isn't the session's revision. With status 409 and the code `session_busy`, if
                another request held the session's lock for longer than the lock timeout, or if
                another server process wrote the session after this request read it and before
                this request wrote it. With status 422 and the code `party_invalid`, if the
                command adds a member and the party already has
                [`MAX_PARTY_SIZE`][bxapi.session_manager.MAX_PARTY_SIZE] members, or if a `CarryOn`
                names more characters than that, or a `LeaveBehind` would exceed the waiting limit. With status 500
                and the code `session_unreadable`, if osrlib can't load the stored session. Also any error that
                `authorize` raises.
            StorageFull: If the client has reached the limit on its stored bytes. The method
                executes nothing.
        """
        key = (client, session_id)
        # An accepted command stores the session's document again, so a client at its storage limit gets
        # the refusal before osrlib does any work.
        self._db.require_room(client)
        with self._locked(key) as slot:
            loaded = self._current(key, slot)
            if expected_revision is not None and expected_revision != loaded.revision:
                raise conflict(
                    "revision_conflict",
                    f"The session is at revision {loaded.revision}, not {expected_revision}. Read the view and decide "
                    "whether to send the command again.",
                    revision=loaded.revision,
                )
            game = loaded.game
            if authorize is not None:
                authorize(game)
            _require_room_in_party(game, command)
            try:
                result = game.execute(command)
                if not result.accepted:
                    view = build_player_view(game) if with_view else None
                    return Executed(result=result, mode=game.mode, revision=loaded.revision, view=view)
                revision = loaded.revision + 1
                written = self._db.update_session(
                    client,
                    session_id,
                    expected_revision=loaded.revision,
                    document=save_game(game),
                    mode=game.mode.value,
                    clock_rounds=game.clock.rounds,
                    revision=revision,
                    updated_at=self._now(),
                )
            except BaseException:
                # osrlib may have applied part of the command before the exception, and the
                # database doesn't have it, so the loaded copy no longer matches the database.
                self._drop(key, slot)
                raise
            if not written:
                self._drop(key, slot)
                raise self._busy(key)
            self._remember(key, slot, _Loaded(game, revision))
            view = build_player_view(game) if with_view else None
            return Executed(result=result, mode=game.mode, revision=revision, view=view)

    def preview(
        self,
        client: str,
        session_id: str,
        command: Command,
        *,
        authorize: Callable[[GameSession], None] | None = None,
    ) -> Previewed:
        """Return the rejections that [`execute`][bxapi.session_manager.SessionManager.execute] would return now.

        osrlib's `GameSession.preview` runs the command on a copy of the session, which it makes with a save and a
        load, so the session, its revision, and its event log stay as they are, and the manager writes nothing. The
        copy runs the whole command, the monsters' turns of a tactical battle included, so a preview takes as long
        as the command and holds the session's lock for that time.

        The manager refuses a command that adds a member to a party of
        [`MAX_PARTY_SIZE`][bxapi.session_manager.MAX_PARTY_SIZE] members before osrlib sees it, as `execute` does.

        Args:
            client: The caller's client.
            session_id: The session's id.
            command: The command to judge.
            authorize: A function that raises an [`ApiError`][bxapi.errors.ApiError] when the caller may not send the
                command, as for `execute`.

        Returns:
            osrlib's rejections and the session's revision.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no session with
                that id. With status 409 and the code `session_busy`, if another request held the
                session's lock for longer than the lock timeout. With status 422 and the code
                `party_invalid`, if the command adds a member and the party already has
                [`MAX_PARTY_SIZE`][bxapi.session_manager.MAX_PARTY_SIZE] members, a `CarryOn` names more than
                that, or a `LeaveBehind` would exceed the waiting limit. With status 500 and the code
                `session_unreadable`, if osrlib can't load the stored session, or can't load the copy it makes
                for the preview. Also any error that `authorize` raises.
        """
        with self._for_preview(client, session_id, command, authorize) as loaded:
            return Previewed(rejections=loaded.game.preview(command), revision=loaded.revision)

    def preview_payment(
        self,
        client: str,
        session_id: str,
        command: PaymentCommand,
        *,
        authorize: Callable[[GameSession], None],
    ) -> PaymentPreview:
        """Show how the party would pay for a command without changing the session.

        Args:
            client: The caller's client.
            session_id: The session's id.
            command: A purchase, retainer search or feature use.
            authorize: The check for who may order the member under the session lock.

        Returns:
            osrlib's payment shares or rejections from a copy of the game.

        Raises:
            ApiError: If the session is missing, busy or unreadable, or `authorize` refuses the command.
        """
        with self._for_preview(client, session_id, command, authorize) as loaded:
            return loaded.game.preview_payment(command)

    @contextmanager
    def _for_preview(
        self,
        client: str,
        session_id: str,
        command: Command,
        authorize: Callable[[GameSession], None] | None,
    ) -> Iterator[Held]:
        """Check the order under lock and handle failures to load the copy that both previews use."""
        with self.hold(client, session_id) as loaded:
            if authorize is not None:
                authorize(loaded.game)
            _require_room_in_party(loaded.game, command)
            try:
                yield loaded
            except OsrlibError as error:
                raise _unreadable("session", session_id, error) from error

    def read[T](self, client: str, session_id: str, reader: Callable[[GameSession], T]) -> T:
        """Call a function on a session while no command can run on it, and return its result.

        Use it to build a view or to read the event log. The function must not change the
        session: the manager doesn't write anything after it returns.

        Args:
            client: The caller's client.
            session_id: The session's id.
            reader: The function to call with the loaded session.

        Returns:
            What `reader` returned.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no session with
                that id. With status 409 and the code `session_busy`, if another request held the
                session's lock for longer than the lock timeout. With status 500 and the code
                `session_unreadable`, if osrlib can't load the stored session.
        """
        return self.snapshot(client, session_id, reader).value

    def snapshot[T](self, client: str, session_id: str, reader: Callable[[GameSession], T]) -> Snapshot[T]:
        """Call a function on a session while no command can run on it, and return its result with the revision.

        It works as [`read`][bxapi.session_manager.SessionManager.read] does. Use it when a response reports the
        revision beside what it read from the session, so the two describe the same state. The function must not
        change the session.

        Args:
            client: The caller's client.
            session_id: The session's id.
            reader: The function to call with the loaded session.

        Returns:
            What `reader` returned, and the revision of the session it read.

        Raises:
            ApiError: With status 404 and the code `not_found`, if the client has no session with
                that id. With status 409 and the code `session_busy`, if another request held the
                session's lock for longer than the lock timeout. With status 500 and the code
                `session_unreadable`, if osrlib can't load the stored session.
        """
        key = (client, session_id)
        with self._locked(key) as slot:
            loaded = self._current(key, slot)
            return Snapshot(value=reader(loaded.game), revision=loaded.revision)

    def forget(self, client: str, session_id: str) -> None:
        """Drop a session's loaded copy, if the cache has one. Call it after you delete the session.

        Args:
            client: The client the session belonged to.
            session_id: The session's id.
        """
        key = (client, session_id)
        with self._mutex:
            slot = self._cache.pop(key, None)
            if slot is not None:
                slot.loaded = None
                if slot.users == 0:
                    del self._slots[key]

    def loaded(self) -> list[tuple[str, str]]:
        """Return the client and id of each session in the cache, from the one used longest ago to the latest."""
        with self._mutex:
            return list(self._cache)

    # The cache

    @contextmanager
    def _locked(self, key: _Key) -> Iterator[_Slot]:
        with self._mutex:
            slot = self._slots.get(key)
            if slot is None:
                slot = self._slots[key] = _Slot()
            slot.users += 1
        try:
            if not slot.lock.acquire(timeout=self._lock_timeout):
                raise self._busy(key, waited_seconds=self._lock_timeout)
            try:
                yield slot
            finally:
                slot.lock.release()
        finally:
            with self._mutex:
                slot.users -= 1
                if slot.users == 0 and slot.loaded is None:
                    del self._slots[key]

    def _busy(self, key: _Key, *, waited_seconds: float | None = None) -> ApiError:
        """Return the 409 `session_busy` for a session, with its revision, or the 404 if it no longer exists."""
        client, session_id = key
        revision = self._db.get_session_revision(client, session_id)
        if revision is None:
            return not_found("session", session_id)
        return session_busy(revision, waited_seconds=waited_seconds)

    def _current(self, key: _Key, slot: _Slot) -> _Loaded:
        """Return the session as the database has it now. The caller holds the slot's lock."""
        client, session_id = key
        with self._mutex:
            loaded = slot.loaded
        if loaded is not None:
            stored = self._db.get_session_revision(client, session_id)
            if stored == loaded.revision:
                self._remember(key, slot, loaded)
                return loaded
        row = self._db.get_session_with_document(client, session_id)
        if row is None:
            self._drop(key, slot)
            raise not_found("session", session_id)
        try:
            game = load_game(row.document)
            validate_loaded_adventure(game)
        except OsrlibError as error:
            self._drop(key, slot)
            raise _unreadable("session", session_id, error) from error
        _attach_listeners(game)
        loaded = _Loaded(game, row.revision)
        self._remember(key, slot, loaded)
        return loaded

    def _remember(self, key: _Key, slot: _Slot, loaded: _Loaded) -> None:
        """Put a loaded session in the cache as the latest used, and evict the oldest past the limit."""
        with self._mutex:
            slot.loaded = loaded
            self._cache[key] = slot
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_size:
                old_key, old = self._cache.popitem(last=False)
                old.loaded = None
                if old.users == 0:
                    del self._slots[old_key]

    def _drop(self, key: _Key, slot: _Slot) -> None:
        """Take a session out of the cache. The caller holds the slot's lock, so the slot stays."""
        with self._mutex:
            slot.loaded = None
            self._cache.pop(key, None)


def _require_room_in_party(game: GameSession, command: Command) -> None:
    """Check room for the party or the characters waiting in town before execution or preview.

    A `CarryOn` replaces the whole party, so the number of characters it names is the size of the new one. A join that
    the referee has held until the encounter ends already has a place, because the server can't refuse it when it runs.
    A held departure frees no place until it happens.
    """
    if isinstance(command, HoldUntilEncounterEnds):
        command = command.command
    if isinstance(command, LeaveBehind) and not game.party_state.fallen:
        if len(game.party_state.away) >= MAX_WAITING_CHARACTERS:
            raise invalid(
                "party_invalid",
                f"At least {MAX_WAITING_CHARACTERS} characters already wait in town. "
                "Use rejoin before leaving another character behind.",
            )
    if isinstance(command, CarryOn) and len(command.character_ids) > MAX_PARTY_SIZE:
        raise party_too_large()
    if not isinstance(command, AddMember | EnrolRecruit | JoinParty | OfferRetainer | Rejoin):
        return
    joining = {
        held.character_ref
        for held in game.held_commands
        if isinstance(held, JoinParty) and held.character_ref not in game.joined_characters
    }
    if isinstance(command, JoinParty):
        joining.add(command.character_ref)
        added = len(joining)
    else:
        added = len(joining) + 1
    if len(game.party.members) + added > MAX_PARTY_SIZE:
        raise party_full()


def _attach_listeners(game: GameSession) -> None:
    # A save contains data and no code, so the server registers the listener again on every session it builds.
    game.register_listener(Interpreter(game))
