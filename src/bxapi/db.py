"""The SQLite database, and the only code in bxapi that runs SQL.

[`create_app`][bxapi.app.create_app] opens one [`Database`][bxapi.db.Database] for the file in
the settings and puts it at `app.state.db`. An endpoint reads it from `request.app.state.db`.

Every method that reads, changes, or deletes a row takes the caller's client name and matches
only that client's rows. A row that belongs to another client looks the same as a row that
doesn't exist: a read returns `None`, and an update or a delete returns `False`. The methods that write a campaign
depend on more than one row or revision, so they raise [`WriteConflict`][bxapi.db.WriteConflict] instead.

A JSON column goes in as a Python object and comes out as one. The database stores it as text.

The database counts the bytes of every document it stores for each client, in the `client_usage`
table, and a `Database` opened with a limit refuses to store more for a client that has reached
it. [`StorageFull`][bxapi.db.StorageFull] describes the count and the check.
"""

import contextlib
import errno
import json
import os
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypedDict, Unpack

from bxapi.ids import new_id

__all__ = [
    "BUSY_TIMEOUT_SECONDS",
    "LAYOUT_VERSION",
    "PREVIOUS_LAYOUT_VERSION",
    "SQLITE_INTEGER_MAX",
    "SQLITE_INTEGER_MIN",
    "AbilityRollRow",
    "AdventureRow",
    "CampaignDocumentRow",
    "CampaignFields",
    "CampaignRow",
    "CharacterDocumentRow",
    "CharacterFields",
    "CharacterRow",
    "Database",
    "DatabaseConversionError",
    "DatabaseOpenError",
    "DocumentReader",
    "IdempotencyRow",
    "JsonObject",
    "RowPage",
    "SaveRow",
    "SessionDocumentRow",
    "SessionFields",
    "SessionInCampaign",
    "SessionOwner",
    "SessionRelation",
    "SessionRow",
    "SettingRow",
    "StorageFull",
    "WriteConflict",
    "convert_previous_layout",
    "fits_integer_column",
    "utc_now",
]

type JsonObject = dict[str, Any]
"""A JSON object as Python decodes it, like a document or a set of ability scores."""

BUSY_TIMEOUT_SECONDS = 5.0
"""How long a statement waits for another connection's write lock before it fails."""

LAYOUT_VERSION = 6
"""The version of the table layout, which the server writes to the file's `PRAGMA user_version`.

A server opens only a file with this version, or an empty file. A change to the tables changes this number, and
[`convert_previous_layout`][bxapi.db.convert_previous_layout] then converts a file of the layout before it. The server
itself never converts a file."""

PREVIOUS_LAYOUT_VERSION = 5
"""The table layout that [`convert_previous_layout`][bxapi.db.convert_previous_layout] reads, which bxapi 0.25.1
wrote. Layout 6 added the tables `campaigns` and `settings`, the columns `campaign_id`, `campaign_run`, and
`promoted_to` of `sessions`, and the columns `campaign_id` and `campaign_run` of `saves`."""


SQLITE_INTEGER_MIN = -(2**63)
"""The smallest integer an `INTEGER` column stores."""

SQLITE_INTEGER_MAX = 2**63 - 1
"""The largest integer an `INTEGER` column stores. `sqlite3` raises `OverflowError` for a larger one."""

# The closing quotes are on the last statement's line, because pytest-examples reads a line that starts with
# three quotes as the start of a docstring, and then finds no example in the docstrings after it.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ability_rolls (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    client TEXT NOT NULL,
    scores TEXT NOT NULL,
    seed INTEGER NOT NULL,
    ability_score_method TEXT NOT NULL,
    used INTEGER NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS characters (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    client TEXT NOT NULL,
    name TEXT NOT NULL,
    class_id TEXT NOT NULL,
    level INTEGER NOT NULL,
    max_hp INTEGER NOT NULL,
    document TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS characters_by_client ON characters (client, created_at, seq);
CREATE TABLE IF NOT EXISTS adventures (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    client TEXT NOT NULL,
    name TEXT NOT NULL,
    info TEXT NOT NULL,
    document TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS adventures_by_client ON adventures (client, created_at, seq);
CREATE TABLE IF NOT EXISTS sessions (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    client TEXT NOT NULL,
    name TEXT NOT NULL,
    adventure_id TEXT,
    adventure_name TEXT NOT NULL,
    mode TEXT NOT NULL,
    revision INTEGER NOT NULL,
    clock_rounds INTEGER NOT NULL,
    schema_version INTEGER NOT NULL,
    engine_version TEXT NOT NULL,
    ruleset TEXT NOT NULL,
    document TEXT NOT NULL,
    campaign_id TEXT,
    campaign_run INTEGER,
    promoted_to TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS sessions_by_client ON sessions (client, created_at, seq);
CREATE INDEX IF NOT EXISTS sessions_by_campaign ON sessions (client, campaign_id, campaign_run);
CREATE TABLE IF NOT EXISTS saves (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    client TEXT NOT NULL,
    session_id TEXT,
    adventure_id TEXT,
    adventure_name TEXT NOT NULL,
    label TEXT,
    mode TEXT NOT NULL,
    clock_rounds INTEGER NOT NULL,
    document TEXT NOT NULL,
    campaign_id TEXT,
    campaign_run INTEGER,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS saves_by_client ON saves (client, created_at, seq);
CREATE INDEX IF NOT EXISTS saves_by_session ON saves (client, session_id, created_at, seq);
CREATE INDEX IF NOT EXISTS saves_by_campaign ON saves (client, campaign_id, campaign_run);
CREATE TABLE IF NOT EXISTS campaigns (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    client TEXT NOT NULL,
    osrlib_id TEXT NOT NULL,
    name TEXT NOT NULL,
    revision INTEGER NOT NULL,
    info TEXT NOT NULL,
    links TEXT NOT NULL,
    document TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    engine_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS campaigns_by_client ON campaigns (client, created_at, seq);
CREATE INDEX IF NOT EXISTS campaigns_by_osrlib_id ON campaigns (client, osrlib_id);
CREATE TABLE IF NOT EXISTS settings (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    client TEXT NOT NULL,
    name TEXT NOT NULL,
    info TEXT NOT NULL,
    document TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    engine_version TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS settings_by_client ON settings (client, created_at, seq);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    client TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status INTEGER,
    body BLOB,
    claimed_at INTEGER NOT NULL,
    PRIMARY KEY (client, key)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idempotency_keys_by_age ON idempotency_keys (claimed_at);
CREATE TABLE IF NOT EXISTS client_usage (
    client TEXT NOT NULL PRIMARY KEY,
    bytes INTEGER NOT NULL
) STRICT, WITHOUT ROWID;"""

_COUNTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "ability_rolls": ("scores",),
    "characters": ("document",),
    "adventures": ("info", "document"),
    "sessions": ("document",),
    "saves": ("document",),
    "campaigns": ("info", "links", "document"),
    "settings": ("info", "document"),
    "idempotency_keys": ("body",),
}
"""The columns whose bytes count toward a client's usage, for each table."""


def _byte_count(row: str, columns: tuple[str, ...]) -> str:
    # A cast to BLOB makes `length` count bytes and not characters. A stored response is NULL until its request ends.
    return " + ".join(f"coalesce(length(CAST({row}.{column} AS BLOB)), 0)" for column in columns)


def _usage_triggers() -> list[str]:
    """Return the statements that create the triggers that keep `client_usage` equal to what the tables store."""
    statements = []
    for table, columns in _COUNTED_COLUMNS.items():
        new, old = _byte_count("NEW", columns), _byte_count("OLD", columns)
        statements += [
            f"CREATE TRIGGER {table}_usage_insert AFTER INSERT ON {table} BEGIN "
            "INSERT OR IGNORE INTO client_usage (client, bytes) VALUES (NEW.client, 0); "
            f"UPDATE client_usage SET bytes = bytes + {new} WHERE client = NEW.client; END",
            f"CREATE TRIGGER {table}_usage_update AFTER UPDATE OF {', '.join(columns)} ON {table} BEGIN "
            f"UPDATE client_usage SET bytes = bytes + {new} - ({old}) WHERE client = NEW.client; END",
            f"CREATE TRIGGER {table}_usage_delete AFTER DELETE ON {table} BEGIN "
            f"UPDATE client_usage SET bytes = bytes - ({old}) WHERE client = OLD.client; END",
        ]
    return statements


def _layout_statements() -> list[str]:
    """Return the statements that create the tables, the indexes, and the triggers in an empty file."""
    return [statement for statement in [*_SCHEMA.split(";"), *_usage_triggers()] if statement.strip()]


class DatabaseOpenError(Exception):
    """The server can't use a database file.

    [`Database`][bxapi.db.Database] raises it when SQLite can't open the file, when the file
    isn't a SQLite database, and when the file's table layout version isn't
    [`LAYOUT_VERSION`][bxapi.db.LAYOUT_VERSION]. The message states the path.
    """


class DatabaseConversionError(Exception):
    """A database file can't be converted to this server's table layout.

    [`convert_previous_layout`][bxapi.db.convert_previous_layout] raises it. The message states the path and the
    cause.
    """


class DocumentReader(Protocol):
    """What [`convert_previous_layout`][bxapi.db.convert_previous_layout] asks about the documents it copies.

    The conversion calls one method for each stored document, with the row's id and the document as decoded JSON.
    It copies the document itself unchanged. A method that raises stops the conversion, so a reader that wants the
    other rows converted returns a value for a document it can't read.
    """

    def adventure_info(self, adventure_id: str, document: JsonObject, info: JsonObject) -> JsonObject:
        """Return the new value of an adventure's `info` column, given its document and its present info."""
        ...

    def see_session(self, session_id: str, document: JsonObject) -> None:
        """Look at a session document, which the conversion copies whatever this method does."""
        ...

    def see_character(self, character_id: str, document: JsonObject) -> None:
        """Look at a character document, which the conversion copies whatever this method does."""
        ...

    def see_save(self, save_id: str, document: JsonObject) -> None:
        """Look at a save document, which the conversion copies whatever this method does."""
        ...


class StorageFull(Exception):
    """A client has reached the limit on the bytes the server stores for it.

    The database counts, for each client, the bytes of every document it stores: ability
    scores, character documents, adventure documents and their info, session documents, save
    documents, campaign documents with their info and links, setting documents and their info, and
    the stored responses of idempotency keys. Triggers on those tables add to the
    count in `client_usage` on an insert, change it on an update, and subtract from it on a
    delete, in the transaction of the statement itself. So the count is right however a row
    changes, in any process that shares the file.

    A [`Database`][bxapi.db.Database] with a limit raises this exception from each method that
    stores a document, when the client's count is already at the limit or over it. The method
    then stores nothing. The check doesn't count the document the method is about to store, so
    a client can pass the limit by the size of one document, and can't store anything more until
    it deletes something. [`insert_characters`][bxapi.db.Database.insert_characters] and
    [`open_run`][bxapi.db.Database.open_run] store several documents, and each counts all of them but
    the last. They can raise this exception for a client whose count is still under the limit.

    A client at the limit can still finish what it started. So
    [`close_run`][bxapi.db.Database.close_run] never raises this exception, and
    [`update_campaign`][bxapi.db.Database.update_campaign] raises it only for a change that needs room.

    Args:
        used_bytes: The bytes the server stores for the client.
        max_bytes: The limit.
    """

    def __init__(self, used_bytes: int, max_bytes: int) -> None:
        super().__init__(f"the client has {used_bytes} bytes stored, and the limit is {max_bytes}")
        self.used_bytes = used_bytes
        self.max_bytes = max_bytes


class WriteConflict(Exception):
    """A campaign or a session isn't as the caller read it, so the method wrote nothing.

    The [`Database`][bxapi.db.Database] methods that change a campaign take the revision that the caller read, and
    check it in the transaction that writes. They raise this exception when another writer got there first, or
    deleted the row. The caller tells the two apart with `revision`.

    Args:
        resource: Which of the two rows isn't as the caller read it.
        resource_id: The row's id.
        revision: The revision the row has now, or `None` if the client has no such row.
    """

    def __init__(self, resource: Literal["campaign", "session"], resource_id: str, revision: int | None) -> None:
        found = "doesn't exist" if revision is None else f"is at revision {revision}"
        super().__init__(f"the {resource} {resource_id} {found}, which isn't what the caller read")
        self.resource: Literal["campaign", "session"] = resource
        self.resource_id = resource_id
        self.revision = revision


SessionRelation = Literal["promoted", "open_run", "ended_run", "opening_only"]


@dataclass(frozen=True, slots=True)
class SessionOwner:
    """The client's campaign that prevents promotion or attachment, and how the server found it."""

    campaign_id: str
    relation: SessionRelation


class SessionInCampaign(Exception):
    """The session has a campaign or its opening matches a campaign document."""

    def __init__(self, owner: SessionOwner) -> None:
        super().__init__(f"the session matches campaign {owner.campaign_id} ({owner.relation})")
        self.owner = owner


def _create_private_file(path: str) -> None:
    # SQLite gives the -wal and -shm files the permissions of the database file, so creating the
    # database file with mode 0600 makes all three readable and writable only by their owner.
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    os.close(descriptor)


def fits_integer_column(value: int) -> bool:
    """Return whether an `INTEGER` column can store a value.

    Check an integer that comes from a client's document before you store it, like the clock of an
    imported save, so that the server refuses a value out of range before the insert fails.

    Args:
        value: The integer to store.

    Returns:
        `True` if the value is from [`SQLITE_INTEGER_MIN`][bxapi.db.SQLITE_INTEGER_MIN] to
        [`SQLITE_INTEGER_MAX`][bxapi.db.SQLITE_INTEGER_MAX].

    Examples:
        ```python
        from bxapi.db import fits_integer_column

        assert fits_integer_column(2**63 - 1)
        assert not fits_integer_column(10**30)
        ```
    """
    return SQLITE_INTEGER_MIN <= value <= SQLITE_INTEGER_MAX


def utc_now() -> str:
    """Return the current UTC time in the API's timestamp format.

    Returns:
        An RFC 3339 timestamp with whole seconds, like `"2026-11-20T22:01:05Z"`.

    Examples:
        ```python
        from bxapi.db import utc_now

        stamp = utc_now()
        assert len(stamp) == 20 and stamp.endswith("Z")
        ```
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class RowPage[Row]:
    """One page of rows, newest first, and how many rows match in all."""

    items: list[Row]
    """The rows on this page."""
    total: int
    """How many rows match the query, on every page together."""


@dataclass(frozen=True, slots=True)
class AbilityRollRow:
    """A row of `ability_rolls`: six ability scores rolled before the player picks a class."""

    id: str
    """The roll's id, which starts with `rol_`."""
    scores: JsonObject
    """The scores, as the caller stored them."""
    seed: int
    """The seed the scores were rolled from. When the server creates a character from the roll, it
    draws the rest of the creation rolls from the same seed. Never return it to a client."""
    ability_score_method: str
    """The method the scores were rolled with, a value of osrlib's `Ruleset.ability_score_method`.
    The server needs it to roll the same dice again from the seed."""
    used: bool
    """Whether a character was created from the roll."""
    created_at: str
    """When the roll was stored."""


@dataclass(frozen=True, slots=True)
class CharacterRow:
    """A row of `characters` without its document: the fields of a character summary."""

    id: str
    """The character's id, which starts with `chr_`."""
    name: str
    """The character's name."""
    class_id: str
    """The character's class."""
    level: int
    """The character's level."""
    max_hp: int
    """The character's maximum hit points."""
    created_at: str
    """When the character was stored."""


@dataclass(frozen=True, slots=True)
class CharacterDocumentRow(CharacterRow):
    """A row of `characters` with its document."""

    document: JsonObject
    """The character document."""


class CharacterFields(TypedDict):
    """The fields of a new character to store: a row of `characters` without the id and the time."""

    name: str
    """The character's name."""
    class_id: str
    """The character's class."""
    level: int
    """The character's level."""
    max_hp: int
    """The character's maximum hit points."""
    document: JsonObject
    """The character document."""


@dataclass(frozen=True, slots=True)
class AdventureRow:
    """A row of `adventures` without its document."""

    id: str
    """The adventure's id, which starts with `adv_`."""
    name: str
    """The adventure's name."""
    info: JsonObject
    """The adventure info, as the caller stored it."""
    created_at: str
    """When the adventure was stored."""


@dataclass(frozen=True, slots=True)
class SessionRow:
    """A row of `sessions` without its document: the fields of session info."""

    id: str
    """The session's id, which starts with `ses_`."""
    name: str
    """The session's name."""
    adventure_id: str | None
    """The id of the adventure the session plays, or `None` for a session restored from a save that has no
    adventure id, like an imported save. The adventure may have been deleted since the session started."""
    adventure_name: str
    """The name of the adventure the session plays."""
    mode: str
    """The session's mode after its last accepted command."""
    revision: int
    """How many of the session's command requests osrlib has accepted."""
    clock_rounds: int
    """The game clock, in rounds."""
    schema_version: int
    """The `schema_version` key of the session's document."""
    engine_version: str
    """The `engine_version` key of the session's document."""
    ruleset: JsonObject
    """The session's ruleset, as osrlib's `Ruleset` writes it. A session keeps its ruleset for life, so the column
    is written once, when the session is stored."""
    campaign_id: str | None
    """The id of the campaign the session is a run of, or `None`. The client may have deleted the campaign since."""
    campaign_run: int | None
    """The number of the run in that campaign, from 1. `None` when `campaign_id` is `None`."""
    promoted_to: str | None
    """The id of the campaign that was started with this session's party, or `None`. The client may have deleted the
    campaign since. A save doesn't have this value, so a session restored from one has `None`."""
    created_at: str
    """When the session was stored."""
    updated_at: str
    """When the session's document was last written."""


@dataclass(frozen=True, slots=True)
class SessionDocumentRow(SessionRow):
    """A row of `sessions` with its document, read in one query so the two match."""

    document: JsonObject
    """The session's save document."""


class SessionFields(TypedDict):
    """The fields of a new session to store, apart from its link to a campaign."""

    name: str
    """The session's name."""
    adventure_id: str | None
    """The id of the adventure the session plays, or `None` for a session that has none, like one restored from an
    imported save, or a run of an adventure in an imported campaign."""
    adventure_name: str
    """The name of the adventure the session plays."""
    mode: str
    """The session's mode."""
    clock_rounds: int
    """The game clock, in rounds."""
    ruleset: JsonObject
    """The session's ruleset, as osrlib's `Ruleset` writes it in JSON mode."""
    document: JsonObject
    """The session's save document. Its `schema_version` and `engine_version` keys are copied into their columns."""


@dataclass(frozen=True, slots=True)
class SaveRow:
    """A row of `saves` without its document: the fields of save info."""

    id: str
    """The save's id, which starts with `sav_`."""
    session_id: str | None
    """The session the save was made from, or `None` for an imported save."""
    adventure_id: str | None
    """The id of the adventure the save's session played, or `None` for an imported save."""
    adventure_name: str
    """The name of the adventure in the save."""
    label: str | None
    """The player's label for the save, or `None` if it has none."""
    mode: str
    """The session's mode when the save was made."""
    clock_rounds: int
    """The game clock when the save was made, in rounds."""
    campaign_id: str | None
    """The `campaign_id` of the save's session when the save was made, or `None` for an imported save."""
    campaign_run: int | None
    """The `campaign_run` of the save's session when the save was made, or `None` for an imported save."""
    created_at: str
    """When the save was stored."""


@dataclass(frozen=True, slots=True)
class CampaignRow:
    """A row of `campaigns` without its document: the fields of campaign info."""

    id: str
    """The campaign's id, which starts with `cmp_`. The server never uses it for another campaign."""
    osrlib_id: str
    """osrlib's `Campaign.id`, which the `opening` of each run's save document has. It's the same as `id` for a
    campaign that started on this server. Two campaigns of a client can have the same one, because a client can
    import a campaign document twice."""
    name: str
    """The campaign's name."""
    revision: int
    """How many times the campaign has changed since it was stored."""
    info: JsonObject
    """The campaign's public fields, as the caller stored them, so a list reads no document."""
    links: JsonObject
    """What osrlib's document has no place for, as the caller stored it: the stored adventure behind each key and
    whether players see it, and the sessions that opened and closed each run."""
    schema_version: int
    """The `schema_version` key of the campaign's document."""
    engine_version: str
    """The `engine_version` key of the campaign's document."""
    created_at: str
    """When the campaign was stored."""
    updated_at: str
    """When the campaign last changed."""


@dataclass(frozen=True, slots=True)
class CampaignDocumentRow(CampaignRow):
    """A row of `campaigns` with its document, read in one query so the two match."""

    document: JsonObject
    """The campaign document."""


class CampaignFields(TypedDict):
    """The fields that each write of a campaign stores together, so that they always describe the same state."""

    name: str
    """The campaign's name."""
    info: JsonObject
    """The campaign's public fields."""
    links: JsonObject
    """What osrlib's document has no place for, as [`CampaignRow`][bxapi.db.CampaignRow] describes."""
    document: JsonObject
    """The campaign document. Its `schema_version` and `engine_version` keys are copied into their columns."""


@dataclass(frozen=True, slots=True)
class SettingRow:
    """A row of `settings` without its document."""

    id: str
    """The setting's id, which starts with `set_`."""
    name: str
    """The setting's name."""
    info: JsonObject
    """The setting info, as the caller stored it."""
    schema_version: int
    """The `schema_version` key of the setting's document."""
    engine_version: str
    """The `engine_version` key of the setting's document, or `""` when the document has none or it isn't a string.
    osrlib reads such a document, and the upload is stored unchanged."""
    created_at: str
    """When the setting was stored."""


@dataclass(frozen=True, slots=True)
class IdempotencyRow:
    """What the server recorded for one `Idempotency-Key` of one client."""

    fingerprint: str
    """A hash of the request that claimed the key, from
    [`request_fingerprint`][bxapi.idempotency.request_fingerprint]."""
    status: int | None
    """The status of the stored response. `None` while the request that claimed the key runs, and 0 when that
    request failed in a way that leaves its effect unknown."""
    body: bytes | None
    """The body of the stored response, or `None` when the row has no response."""
    claimed_at: int
    """When the request claimed the key, in seconds since the Unix epoch."""


type _Row = AbilityRollRow | CharacterRow | AdventureRow | SessionRow | SaveRow | CampaignRow | SettingRow


def _columns(row_type: type[_Row]) -> str:
    return ", ".join(field.name for field in fields(row_type))


def _values(row: _Row) -> dict[str, Any]:
    # `dataclasses.asdict` would deep-copy every document, so copy the top level only.
    return {field.name: getattr(row, field.name) for field in fields(row)}


def _dumps(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def _decoded(row: sqlite3.Row, *json_columns: str) -> dict[str, Any]:
    values = dict(row)
    for column in json_columns:
        values[column] = json.loads(values[column])
    return values


def _ability_roll(row: sqlite3.Row) -> AbilityRollRow:
    values = _decoded(row, "scores")
    values["used"] = bool(values["used"])
    return AbilityRollRow(**values)


def _character_row(fields: CharacterFields) -> CharacterDocumentRow:
    return CharacterDocumentRow(id=new_id("chr"), created_at=utc_now(), **fields)


def _character_values(row: CharacterDocumentRow) -> dict[str, Any]:
    return _values(row) | {"document": _dumps(row.document)}


def _session_row(
    session_id: str, session: SessionFields, campaign_id: str | None, campaign_run: int | None
) -> SessionDocumentRow:
    schema_version, engine_version = _envelope_versions(session["document"])
    now = utc_now()
    return SessionDocumentRow(
        id=session_id,
        revision=0,
        schema_version=schema_version,
        engine_version=engine_version,
        campaign_id=campaign_id,
        campaign_run=campaign_run,
        promoted_to=None,
        created_at=now,
        updated_at=now,
        **session,
    )


def _session_values(row: SessionDocumentRow) -> dict[str, Any]:
    return _values(row) | {"ruleset": _dumps(row.ruleset), "document": _dumps(row.document)}


def _campaign_values(campaign: CampaignFields) -> dict[str, Any]:
    """Return the columns that every write of a campaign sets, with their JSON as text."""
    schema_version, engine_version = _envelope_versions(campaign["document"])
    return {
        "name": campaign["name"],
        "info": _dumps(campaign["info"]),
        "links": _dumps(campaign["links"]),
        "document": _dumps(campaign["document"]),
        "schema_version": schema_version,
        "engine_version": engine_version,
        "updated_at": utc_now(),
    }


def _campaign_row(row: sqlite3.Row) -> CampaignRow:
    return CampaignRow(**_decoded(row, "info", "links"))


def _without_document(row: SessionDocumentRow) -> SessionRow:
    return SessionRow(**{field.name: getattr(row, field.name) for field in fields(SessionRow)})


def _filter(client: str, **columns: object) -> tuple[str, list[object]]:
    """Return a WHERE clause for the client's rows that have the value given for each column, and its parameters.

    A column whose value is `None` isn't part of the clause.
    """
    chosen = {"client": client} | {column: value for column, value in columns.items() if value is not None}
    return " AND ".join(f"{column} = ?" for column in chosen), list(chosen.values())


def _insert_statement(table: str, client: str, values: dict[str, Any]) -> tuple[str, list[Any]]:
    values = {"client": client} | values
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    return f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", list(values.values())


def _envelope_versions(document: JsonObject) -> tuple[int, str]:
    return int(document["schema_version"]), str(document["engine_version"])


class Database:
    """The server's SQLite database.

    The constructor opens the file, creates the tables in an empty file, and turns on write-ahead
    logging for a file database. It refuses a file whose table layout version isn't
    [`LAYOUT_VERSION`][bxapi.db.LAYOUT_VERSION]. One `Database` uses one connection, and a lock
    lets one thread at a time run a query on it, so every endpoint thread can share it. With `":memory:"`, every thread
    sees the same data, and the data is gone when you close the database.

    Two processes can open the same file. Each method that changes rows is one SQLite
    transaction, so a conditional update, like
    [`update_session`][bxapi.db.Database.update_session], checks and writes the row with no
    other connection in between. A statement waits up to
    [`BUSY_TIMEOUT_SECONDS`][bxapi.db.BUSY_TIMEOUT_SECONDS] for another process to finish a
    write.

    A list is newest first. Rows with the same `created_at` are in the reverse of the order
    they were inserted.

    Args:
        path: The path of the database file, or `":memory:"`. The constructor creates the file
            if it doesn't exist, readable and writable only by its owner (mode 0600), and SQLite
            gives its `-wal` and `-shm` files the same mode.
        max_client_bytes: The most bytes of documents to store for one client, as
            [`StorageFull`][bxapi.db.StorageFull] describes. 0 means no limit.

    Raises:
        DatabaseOpenError: If the file can't be opened, isn't a SQLite database, or has another
            table layout version.

    Examples:
        ```python
        from bxapi.db import Database

        db = Database(":memory:")
        roll = db.insert_ability_roll("local", scores={"str": 12}, seed=7, ability_score_method="3d6")
        fields = {"name": "Hild", "class_id": "fighter", "level": 1, "max_hp": 8, "document": {}}
        assert db.insert_character_from_ability_roll("local", roll.id, **fields) is not None
        assert db.insert_character_from_ability_roll("local", roll.id, **fields) is None
        assert db.get_ability_roll("other", roll.id) is None
        db.close()
        ```
    """

    def __init__(self, path: str, *, max_client_bytes: int = 0) -> None:
        self._lock = threading.Lock()
        self._max_client_bytes = max_client_bytes
        try:
            if path != ":memory:":
                _create_private_file(path)
            self._connection = sqlite3.connect(
                path, timeout=BUSY_TIMEOUT_SECONDS, check_same_thread=False, autocommit=True
            )
        except (OSError, sqlite3.Error) as error:
            raise DatabaseOpenError(f"bxapi can't open the database file {path!r}: {error}") from error
        try:
            self._connection.row_factory = sqlite3.Row
            if path != ":memory:":
                self._use_write_ahead_log()
            self._create_tables(path)
        except sqlite3.Error as error:
            self._connection.close()
            raise DatabaseOpenError(f"bxapi can't use the database file {path!r}: {error}") from error
        except BaseException:
            self._connection.close()
            raise

    def _use_write_ahead_log(self) -> None:
        # While another process creates the same file, the pragma fails at once instead of waiting
        # for the busy timeout. Retry it for as long as a statement waits.
        deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
        while True:
            try:
                self._connection.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as error:
                busy = error.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                if not busy or time.monotonic() >= deadline:
                    raise
            time.sleep(0.01)

    def _create_tables(self, path: str) -> None:
        if self._layout_version() == LAYOUT_VERSION:
            return
        with self._write_transaction() as connection:
            # Read the version again under the write lock: another process may have created the tables meanwhile.
            found = self._layout_version()
            if found == LAYOUT_VERSION:
                return
            if found != 0 or connection.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]:
                raise DatabaseOpenError(
                    f"The database file {path!r} has table layout version {found}, and this server uses version "
                    f"{LAYOUT_VERSION}. Point BXAPI_DATABASE at a new file, or at a file this version of bxapi created."
                )
            for statement in _layout_statements():
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {LAYOUT_VERSION}")

    def _layout_version(self) -> int:
        return self._connection.execute("PRAGMA user_version").fetchone()[0]

    def close(self) -> None:
        """Close the connection. Any later call on the database raises `sqlite3.ProgrammingError`."""
        with self._lock:
            self._connection.close()

    # Usage

    def get_usage(self, client: str) -> int:
        """Return the bytes of documents the database stores for a client.

        [`StorageFull`][bxapi.db.StorageFull] lists what the count includes.
        """
        with self._lock:
            return self._usage(client)

    def require_room(self, client: str) -> None:
        """Check that a client is under the limit, before work that ends by storing a document.

        Args:
            client: The client to check.

        Raises:
            StorageFull: If the database has a limit and stores that many bytes or more for the
                client.
        """
        with self._lock:
            self._require_room(client)

    def _usage(self, client: str) -> int:
        row = self._connection.execute("SELECT bytes FROM client_usage WHERE client = ?", (client,)).fetchone()
        return 0 if row is None else row["bytes"]

    def _require_room(self, client: str, adding: int = 0) -> None:
        # The caller holds the lock. A method that stores a document calls it in the write transaction that stores the
        # document, after the checks of what the caller read, so the loser of a race learns that it lost and not that
        # the winner filled the client's room. `adding` is the bytes to store before the last document.
        if self._max_client_bytes and (used := self._usage(client)) + adding >= self._max_client_bytes:
            raise StorageFull(used, self._max_client_bytes)

    # Ability rolls

    def insert_ability_roll(
        self, client: str, *, scores: JsonObject, seed: int, ability_score_method: str
    ) -> AbilityRollRow:
        """Store a new, unused ability roll.

        Args:
            client: The client the roll belongs to.
            scores: The rolled scores.
            seed: The seed the scores were rolled from.
            ability_score_method: The method the scores were rolled with.

        Returns:
            The stored roll, with a new id.
        """
        row = AbilityRollRow(
            id=new_id("rol"),
            scores=scores,
            seed=seed,
            ability_score_method=ability_score_method,
            used=False,
            created_at=utc_now(),
        )
        values = _values(row) | {"scores": _dumps(scores), "used": 0}
        self._insert("ability_rolls", client, values)
        return row

    def get_ability_roll(self, client: str, roll_id: str) -> AbilityRollRow | None:
        """Return a roll, or `None` if the client has no roll with that id."""
        row = self._one(
            f"SELECT {_columns(AbilityRollRow)} FROM ability_rolls WHERE id = ? AND client = ?", roll_id, client
        )
        return None if row is None else _ability_roll(row)

    # Characters

    def insert_character(self, client: str, **character: Unpack[CharacterFields]) -> CharacterDocumentRow:
        """Store a new character.

        Args:
            client: The client the character belongs to.
            **character: The character's [`CharacterFields`][bxapi.db.CharacterFields].

        Returns:
            The stored character, with a new id.
        """
        row = _character_row(character)
        self._insert("characters", client, _character_values(row))
        return row

    def insert_characters(self, client: str, characters: Sequence[CharacterFields]) -> list[CharacterDocumentRow]:
        """Store several new characters in one transaction: all of them, or none.

        Args:
            client: The client the characters belong to.
            characters: The characters to store. An empty sequence stores nothing.

        Returns:
            The stored characters in the same order, each with a new id.

        Raises:
            StorageFull: If the client would reach the limit on its stored bytes before the last
                character is stored. The method then stores none of them.

        Examples:
            ```python
            from bxapi.db import CharacterFields, Database

            db = Database(":memory:")
            hild = CharacterFields(name="Hild", class_id="fighter", level=1, max_hp=8, document={})
            wren = CharacterFields(name="Wren", class_id="thief", level=1, max_hp=4, document={})
            assert [row.name for row in db.insert_characters("local", [hild, wren])] == ["Hild", "Wren"]
            db.close()
            ```
        """
        rows = [_character_row(character) for character in characters]
        if not rows:
            return rows
        stored = [_character_values(row) for row in rows]
        with self._write_transaction() as connection:
            # Every character of JSON text is one byte, because `_dumps` escapes characters outside ASCII.
            self._require_room(client, adding=sum(len(values["document"]) for values in stored[:-1]))
            for values in stored:
                connection.execute(*_insert_statement("characters", client, values))
        return rows

    def insert_character_from_ability_roll(
        self, client: str, roll_id: str, **character: Unpack[CharacterFields]
    ) -> CharacterDocumentRow | None:
        """Mark an unused ability roll used and store the character created from it, in one transaction.

        When two requests create a character from the same roll at once, only one of them
        stores a character. If the insert fails, the roll stays unused. Both guarantees hold across
        threads and across processes that share the file. Deleting the character later leaves the
        roll used. Check the character's choices before you call this method, so that the roll
        stays unused when osrlib refuses a choice.

        Args:
            client: The client the roll and the character belong to.
            roll_id: The roll's id.
            **character: The character's [`CharacterFields`][bxapi.db.CharacterFields].

        Returns:
            The stored character, with a new id. `None` if the roll was already used, or the
            client has no roll with that id. In that case the method stores nothing.
        """
        row = _character_row(character)
        insert, params = _insert_statement("characters", client, _character_values(row))
        with self._write_transaction() as connection:
            claimed = connection.execute(
                "UPDATE ability_rolls SET used = 1 WHERE id = ? AND client = ? AND used = 0", (roll_id, client)
            )
            if claimed.rowcount == 0:
                return None
            self._require_room(client)
            connection.execute(insert, params)
        return row

    def get_character(self, client: str, character_id: str) -> CharacterDocumentRow | None:
        """Return a character with its document, or `None` if the client has no character with that id."""
        row = self._one(
            f"SELECT {_columns(CharacterDocumentRow)} FROM characters WHERE id = ? AND client = ?", character_id, client
        )
        return None if row is None else CharacterDocumentRow(**_decoded(row, "document"))

    def list_characters(self, client: str, *, limit: int, offset: int) -> RowPage[CharacterRow]:
        """Return a page of the client's characters, newest first, without their documents.

        Args:
            client: The client whose characters to list.
            limit: The largest number of rows to return.
            offset: How many rows to skip before the first one returned.

        Returns:
            The page, and how many characters the client has.
        """
        rows, total = self._page(_columns(CharacterRow), "characters", "client = ?", [client], limit, offset)
        return RowPage(items=[CharacterRow(**dict(row)) for row in rows], total=total)

    def rename_character(self, client: str, character_id: str, *, name: str, document: JsonObject) -> bool:
        """Change a character's name. Return `False` if the client has no character with that id.

        The name is in the row and in the document, so the call writes both in one statement. It works for
        a client at the limit on its stored bytes, and the client's count changes by the difference in the
        document's size.

        Args:
            client: The client the character belongs to.
            character_id: The character's id.
            name: The new name.
            document: The character document with the new name in it, and no other change.
        """
        return self._change(
            "UPDATE characters SET name = ?, document = ? WHERE id = ? AND client = ?",
            name,
            _dumps(document),
            character_id,
            client,
        )

    def delete_character(self, client: str, character_id: str) -> bool:
        """Delete a character. Return `False` if the client has no character with that id."""
        return self._change("DELETE FROM characters WHERE id = ? AND client = ?", character_id, client)

    # Adventures

    def insert_adventure(self, client: str, *, name: str, info: JsonObject, document: JsonObject) -> AdventureRow:
        """Store a new adventure.

        Args:
            client: The client the adventure belongs to.
            name: The adventure's name.
            info: The adventure info to return to players.
            document: The adventure document.

        Returns:
            The stored adventure, with a new id.
        """
        row = AdventureRow(id=new_id("adv"), name=name, info=info, created_at=utc_now())
        values = _values(row) | {"info": _dumps(info), "document": _dumps(document)}
        self._insert("adventures", client, values)
        return row

    def get_adventure(self, client: str, adventure_id: str) -> AdventureRow | None:
        """Return an adventure without its document, or `None` if the client has no adventure with that id."""
        row = self._one(
            f"SELECT {_columns(AdventureRow)} FROM adventures WHERE id = ? AND client = ?", adventure_id, client
        )
        return None if row is None else AdventureRow(**_decoded(row, "info"))

    def get_adventure_document(self, client: str, adventure_id: str) -> JsonObject | None:
        """Return an adventure's document, or `None` if the client has no adventure with that id."""
        row = self._one("SELECT document FROM adventures WHERE id = ? AND client = ?", adventure_id, client)
        return None if row is None else json.loads(row["document"])

    def list_adventures(self, client: str, *, limit: int, offset: int) -> RowPage[AdventureRow]:
        """Return a page of the client's adventures, newest first, without their documents.

        Args:
            client: The client whose adventures to list.
            limit: The largest number of rows to return.
            offset: How many rows to skip before the first one returned.

        Returns:
            The page, and how many adventures the client has stored.
        """
        rows, total = self._page(_columns(AdventureRow), "adventures", "client = ?", [client], limit, offset)
        return RowPage(items=[AdventureRow(**_decoded(row, "info")) for row in rows], total=total)

    def delete_adventure(self, client: str, adventure_id: str) -> bool:
        """Delete an adventure. Return `False` if the client has no adventure with that id."""
        return self._change("DELETE FROM adventures WHERE id = ? AND client = ?", adventure_id, client)

    # Sessions

    def insert_session(
        self,
        client: str,
        *,
        campaign_id: str | None = None,
        campaign_run: int | None = None,
        **session: Unpack[SessionFields],
    ) -> SessionRow:
        """Store a new session at revision 0.

        The method copies `schema_version` and `engine_version` from the document's keys into
        their columns, and stores the ruleset in its own, so a caller can build session info without
        reading the document. To store the session of a new run, call [`open_run`][bxapi.db.Database.open_run].

        Args:
            client: The client the session belongs to.
            campaign_id: For a session restored from a save, the save's `campaign_id`. The campaign may have been
                deleted since.
            campaign_run: For a session restored from a save, the save's `campaign_run`.
            **session: The session's [`SessionFields`][bxapi.db.SessionFields].

        Returns:
            The stored session, with a new id. `created_at` and `updated_at` are the same.

        Raises:
            KeyError: If the document has no `schema_version` or `engine_version` key.
            StorageFull: If the client has reached the limit on its stored bytes.
        """
        row = _session_row(new_id("ses"), session, campaign_id, campaign_run)
        self._insert("sessions", client, _session_values(row))
        return _without_document(row)

    def get_session(self, client: str, session_id: str) -> SessionRow | None:
        """Return a session without its document, or `None` if the client has no session with that id."""
        row = self._one(f"SELECT {_columns(SessionRow)} FROM sessions WHERE id = ? AND client = ?", session_id, client)
        return None if row is None else SessionRow(**_decoded(row, "ruleset"))

    def get_session_with_document(self, client: str, session_id: str) -> SessionDocumentRow | None:
        """Return a session with its document, or `None` if the client has no session with that id.

        The row and the document come from one query, so `revision` is the revision of that
        document.
        """
        row = self._one(
            f"SELECT {_columns(SessionDocumentRow)} FROM sessions WHERE id = ? AND client = ?", session_id, client
        )
        return None if row is None else SessionDocumentRow(**_decoded(row, "ruleset", "document"))

    def get_session_revision(self, client: str, session_id: str) -> int | None:
        """Return a session's revision, or `None` if the client has no session with that id."""
        row = self._one("SELECT revision FROM sessions WHERE id = ? AND client = ?", session_id, client)
        return None if row is None else row["revision"]

    def list_sessions(
        self,
        client: str,
        *,
        limit: int,
        offset: int,
        mode: str | None = None,
        campaign_id: str | None = None,
        campaign_run: int | None = None,
    ) -> RowPage[SessionRow]:
        """Return a page of the client's sessions, newest first, without their documents.

        Each filter that isn't `None` narrows the list, so a session has to match all of them.

        Args:
            client: The client whose sessions to list.
            limit: The largest number of rows to return.
            offset: How many rows to skip before the first one returned.
            mode: Return only the sessions in this mode.
            campaign_id: Return only the sessions of this campaign, which may have been deleted.
            campaign_run: Return only the sessions of the run with this number. It has to fit an `INTEGER` column.

        Returns:
            The page, and how many of the client's sessions match the filters.
        """
        where, params = _filter(client, mode=mode, campaign_id=campaign_id, campaign_run=campaign_run)
        rows, total = self._page(_columns(SessionRow), "sessions", where, params, limit, offset)
        return RowPage(items=[SessionRow(**_decoded(row, "ruleset")) for row in rows], total=total)

    def rename_session(self, client: str, session_id: str, name: str) -> bool:
        """Change a session's name. Return `False` if the client has no session with that id.

        The name isn't part of the game, so the call changes neither `revision` nor `updated_at`.
        """
        return self._change("UPDATE sessions SET name = ? WHERE id = ? AND client = ?", name, session_id, client)

    def update_session(
        self,
        client: str,
        session_id: str,
        *,
        expected_revision: int,
        document: JsonObject,
        mode: str,
        clock_rounds: int,
        revision: int,
        updated_at: str,
    ) -> bool:
        """Write a session's new state, if the session still has the expected revision.

        The check and the write are one transaction, so no other thread, and no other process that
        shares the file, can write the row between them. When two writers start from the same revision, one gets
        `True` and the other gets `False` and changes nothing. The method copies `schema_version`
        and `engine_version` from the document's keys into their columns.

        Args:
            client: The client the session belongs to.
            session_id: The session's id.
            expected_revision: The revision the session must have for the write to happen.
            document: The session's new save document.
            mode: The session's new mode.
            clock_rounds: The new game clock, in rounds.
            revision: The session's new revision.
            updated_at: The time of the write, from [`utc_now`][bxapi.db.utc_now].

        Returns:
            `True` if the session had `expected_revision` and the call wrote the new state.
            `False` if its revision was different, or the client has no session with that id.

        Raises:
            KeyError: If the document has no `schema_version` or `engine_version` key.
            StorageFull: If the session has `expected_revision` and the client has reached the limit on its
                stored bytes. The method writes nothing.
        """
        schema_version, engine_version = _envelope_versions(document)
        sql = (
            "UPDATE sessions SET document = ?, mode = ?, clock_rounds = ?, revision = ?, schema_version = ?,"
            " engine_version = ?, updated_at = ? WHERE id = ? AND client = ?"
        )
        params = (
            _dumps(document),
            mode,
            clock_rounds,
            revision,
            schema_version,
            engine_version,
            updated_at,
            session_id,
            client,
        )
        with self._write_transaction() as connection:
            found = connection.execute(
                "SELECT revision FROM sessions WHERE id = ? AND client = ?", (session_id, client)
            ).fetchone()
            if found is None or found["revision"] != expected_revision:
                return False
            self._require_room(client)
            connection.execute(sql, params)
            return True

    def delete_session(self, client: str, session_id: str) -> bool:
        """Delete a session and leave its saves. Return `False` if the client has no session with that id."""
        return self._change("DELETE FROM sessions WHERE id = ? AND client = ?", session_id, client)

    # Saves

    def insert_save(
        self,
        client: str,
        *,
        session_id: str | None,
        adventure_id: str | None,
        adventure_name: str,
        label: str | None,
        mode: str,
        clock_rounds: int,
        document: JsonObject,
        campaign_id: str | None = None,
        campaign_run: int | None = None,
    ) -> SaveRow:
        """Store a new save.

        Args:
            client: The client the save belongs to.
            session_id: The session the save was made from, or `None` for an imported save.
            adventure_id: The id of the adventure the session played, or `None` for an imported save.
            adventure_name: The name of the adventure in the save.
            label: The player's label, or `None`.
            mode: The session's mode when the save was made.
            clock_rounds: The game clock when the save was made, in rounds.
            document: The save document.
            campaign_id: The session's `campaign_id`, or `None` for an imported save.
            campaign_run: The session's `campaign_run`, or `None` for an imported save.

        Returns:
            The stored save, with a new id.
        """
        row = SaveRow(
            id=new_id("sav"),
            session_id=session_id,
            adventure_id=adventure_id,
            adventure_name=adventure_name,
            label=label,
            mode=mode,
            clock_rounds=clock_rounds,
            campaign_id=campaign_id,
            campaign_run=campaign_run,
            created_at=utc_now(),
        )
        self._insert("saves", client, _values(row) | {"document": _dumps(document)})
        return row

    def get_save(self, client: str, save_id: str) -> SaveRow | None:
        """Return a save without its document, or `None` if the client has no save with that id."""
        row = self._one(f"SELECT {_columns(SaveRow)} FROM saves WHERE id = ? AND client = ?", save_id, client)
        return None if row is None else SaveRow(**dict(row))

    def get_save_document(self, client: str, save_id: str) -> JsonObject | None:
        """Return a save's document, or `None` if the client has no save with that id."""
        row = self._one("SELECT document FROM saves WHERE id = ? AND client = ?", save_id, client)
        return None if row is None else json.loads(row["document"])

    def list_saves(
        self,
        client: str,
        *,
        limit: int,
        offset: int,
        session_id: str | None = None,
        campaign_id: str | None = None,
        campaign_run: int | None = None,
    ) -> RowPage[SaveRow]:
        """Return a page of the client's saves, newest first, without their documents.

        Each filter that isn't `None` narrows the list, so a save has to match all of them.

        Args:
            client: The client whose saves to list.
            limit: The largest number of rows to return.
            offset: How many rows to skip before the first one returned.
            session_id: Return only the saves made from this session.
            campaign_id: Return only the saves made from a session of this campaign, which may have been deleted.
            campaign_run: Return only the saves made from a session of the run with this number. It has to fit an
                `INTEGER` column.

        Returns:
            The page, and how many of the client's saves match the filters.
        """
        where, params = _filter(client, session_id=session_id, campaign_id=campaign_id, campaign_run=campaign_run)
        rows, total = self._page(_columns(SaveRow), "saves", where, params, limit, offset)
        return RowPage(items=[SaveRow(**dict(row)) for row in rows], total=total)

    def update_save_label(self, client: str, save_id: str, label: str | None) -> bool:
        """Change a save's label. Return `False` if the client has no save with that id."""
        return self._change("UPDATE saves SET label = ? WHERE id = ? AND client = ?", label, save_id, client)

    def delete_save(self, client: str, save_id: str) -> bool:
        """Delete a save. Return `False` if the client has no save with that id."""
        return self._change("DELETE FROM saves WHERE id = ? AND client = ?", save_id, client)

    # Campaigns

    def insert_campaign(
        self, client: str, campaign_id: str, *, osrlib_id: str, **campaign: Unpack[CampaignFields]
    ) -> CampaignRow:
        """Store a new campaign at revision 0.

        To start a campaign with the party of a session, call
        [`promote_session`][bxapi.db.Database.promote_session].

        Args:
            client: The client the campaign belongs to.
            campaign_id: A new id, from [`new_id`][bxapi.ids.new_id] with the prefix `cmp`. The caller draws it,
                because the document of a campaign that starts on this server contains it.
            osrlib_id: The `id` of osrlib's `Campaign`.
            **campaign: The campaign's [`CampaignFields`][bxapi.db.CampaignFields].

        Returns:
            The stored campaign.

        Raises:
            KeyError: If the document has no `schema_version` or `engine_version` key.
            StorageFull: If the client has reached the limit on its stored bytes.
        """
        with self._write_transaction() as connection:
            self._require_room(client)
            return self._insert_campaign(connection, client, campaign_id, osrlib_id, campaign)

    def get_campaign(self, client: str, campaign_id: str) -> CampaignRow | None:
        """Return a campaign without its document, or `None` if the client has no campaign with that id."""
        row = self._one(
            f"SELECT {_columns(CampaignRow)} FROM campaigns WHERE id = ? AND client = ?", campaign_id, client
        )
        return None if row is None else _campaign_row(row)

    def get_campaign_with_document(self, client: str, campaign_id: str) -> CampaignDocumentRow | None:
        """Return a campaign with its document, or `None` if the client has no campaign with that id.

        The row and the document come from one query, so `revision` is the revision of that document.
        """
        row = self._one(
            f"SELECT {_columns(CampaignDocumentRow)} FROM campaigns WHERE id = ? AND client = ?", campaign_id, client
        )
        return None if row is None else CampaignDocumentRow(**_decoded(row, "info", "links", "document"))

    def get_campaign_revision(self, client: str, campaign_id: str) -> int | None:
        """Return a campaign's revision, or `None` if the client has no campaign with that id."""
        row = self._one("SELECT revision FROM campaigns WHERE id = ? AND client = ?", campaign_id, client)
        return None if row is None else row["revision"]

    def list_campaigns(self, client: str, *, limit: int, offset: int) -> RowPage[CampaignRow]:
        """Return a page of the client's campaigns, newest first, without their documents.

        Args:
            client: The client whose campaigns to list.
            limit: The largest number of rows to return.
            offset: How many rows to skip before the first one returned.

        Returns:
            The page, and how many campaigns the client has.
        """
        rows, total = self._page(_columns(CampaignRow), "campaigns", "client = ?", [client], limit, offset)
        return RowPage(items=[_campaign_row(row) for row in rows], total=total)

    def update_campaign(
        self,
        client: str,
        campaign_id: str,
        *,
        expected_revision: int,
        needs_room: bool,
        **campaign: Unpack[CampaignFields],
    ) -> CampaignRow:
        """Write a campaign's new state and add 1 to its revision, if it still has the expected revision.

        Use it for each change that affects no session: a name, a ruleset, an adventure, a placement, and giving up
        an open run. The check and the write are one transaction, so when two writers start from the same revision,
        one succeeds and the other changes nothing.

        Args:
            client: The client the campaign belongs to.
            campaign_id: The campaign's id.
            expected_revision: The revision the campaign must have.
            needs_room: Whether to refuse the write when the client is at the limit on its stored bytes. Pass `False`
                for a change that a client at the limit can still make: a name, a ruleset, or giving up a run.
            **campaign: The campaign's new [`CampaignFields`][bxapi.db.CampaignFields].

        Returns:
            The campaign as stored, at `expected_revision + 1`.

        Raises:
            KeyError: If the document has no `schema_version` or `engine_version` key.
            StorageFull: If `needs_room` is `True` and the client has reached the limit on its stored bytes.
            WriteConflict: If the campaign has another revision, or the client has no campaign with that id.
        """
        with self._write_transaction() as connection:
            self._require_campaign(connection, client, campaign_id, expected_revision)
            if needs_room:
                self._require_room(client)
            return self._write_campaign(connection, client, campaign_id, expected_revision, campaign)

    def delete_campaign(self, client: str, campaign_id: str) -> bool:
        """Delete a campaign. Return `False` if the client has no campaign with that id.

        The campaign's sessions and saves stay, with their `campaign_id`. A session of a deleted campaign, or one
        promoted to it, can be promoted or attached again.
        """
        return self._change("DELETE FROM campaigns WHERE id = ? AND client = ?", campaign_id, client)

    # Campaigns and sessions together

    def open_run(
        self,
        client: str,
        campaign_id: str,
        *,
        expected_revision: int,
        run: int,
        session_id: str,
        session: SessionFields,
        campaign: CampaignFields,
    ) -> tuple[CampaignRow, SessionRow]:
        """Store the session of a new run and the campaign that records the run, in one transaction.

        Either both are stored or neither is. When two requests open a run from the same revision, in any thread or
        process, one succeeds and the other stores nothing.

        Args:
            client: The client the campaign belongs to.
            campaign_id: The campaign's id.
            expected_revision: The revision the campaign must have.
            run: The new run's number, which becomes the session's `campaign_run`.
            session_id: A new id for the session, from [`new_id`][bxapi.ids.new_id] with the prefix `ses`. The caller
                draws it, because the campaign's `links` and `info` contain it.
            session: The new session's fields.
            campaign: The campaign's new fields, with the open run in them.

        Returns:
            The campaign as stored, at `expected_revision + 1`, and the session, at revision 0.

        Raises:
            KeyError: If either document has no `schema_version` or `engine_version` key.
            StorageFull: If the client has reached the limit on its stored bytes, or would reach it with the
                session's document alone. The method stores two documents, and the check counts all but the last.
            WriteConflict: If the campaign has another revision, or the client has no campaign with that id.
        """
        row = _session_row(session_id, session, campaign_id, run)
        values = _session_values(row)
        with self._write_transaction() as connection:
            self._require_campaign(connection, client, campaign_id, expected_revision)
            # Every character of JSON text is one byte, because `_dumps` escapes characters outside ASCII.
            self._require_room(client, adding=len(values["document"]))
            stored = self._write_campaign(connection, client, campaign_id, expected_revision, campaign)
            connection.execute(*_insert_statement("sessions", client, values))
        return stored, _without_document(row)

    def close_run(
        self,
        client: str,
        campaign_id: str,
        *,
        expected_revision: int,
        run: int,
        session_id: str,
        session_revision: int,
        campaign: CampaignFields,
    ) -> CampaignRow:
        """Write a campaign that has taken its party back from a session, if neither has changed, in one transaction.

        The check of the session makes sure that the campaign gets the party as the game left it. If another process
        executed a command after the caller read the session, or deleted the session, the method writes nothing. The
        method doesn't change the session. It never raises [`StorageFull`][bxapi.db.StorageFull], so a client can
        always finish a run.

        Args:
            client: The client the campaign belongs to.
            campaign_id: The campaign's id.
            expected_revision: The revision the campaign must have.
            run: The number of the run to close, which the session must be a session of.
            session_id: The id of the session that closes the run.
            session_revision: The revision the session must have.
            campaign: The campaign's new fields, with the run closed in them.

        Returns:
            The campaign as stored, at `expected_revision + 1`.

        Raises:
            KeyError: If the document has no `schema_version` or `engine_version` key.
            WriteConflict: If the campaign or the session has another revision, or the client has no such campaign, or
                no session with that id that's linked to the run.
        """
        with self._write_transaction() as connection:
            linked = connection.execute(
                "SELECT revision FROM sessions WHERE id = ? AND client = ? AND campaign_id = ? AND campaign_run = ?",
                (session_id, client, campaign_id, run),
            ).fetchone()
            found = None if linked is None else linked["revision"]
            if found != session_revision:
                raise WriteConflict("session", session_id, found)
            self._require_campaign(connection, client, campaign_id, expected_revision)
            return self._write_campaign(connection, client, campaign_id, expected_revision, campaign)

    def find_session_campaign(
        self, client: str, session_id: str, *, opening_id: str | None = None
    ) -> SessionOwner | None:
        """Find the linked campaign, the latest promotion, or a candidate from an imported save.

        The newest copy with the opening's document id comes last in priority. Only attachment checks
        whether the game matches a particular copy's open run.

        Args:
            client: The client the session belongs to.
            session_id: The session's id.
            opening_id: The `campaign_id` in the `opening` of the session's document, or `None` to leave it out.

        Returns:
            The campaign and relation, or `None` if the client lacks the session or a matching campaign.
        """
        with self._read_transaction() as connection:
            return self._campaign_of(connection, client, session_id, opening_id)

    def promote_session(
        self,
        client: str,
        session_id: str,
        *,
        expected_revision: int,
        opening_id: str | None,
        campaign_id: str,
        campaign: CampaignFields,
        run: int | None,
    ) -> CampaignRow:
        """Store a new campaign with a session's party, and record it on the session, in one transaction.

        A promotion doesn't change the session's revision, so the method also checks that the session belongs to no
        campaign. When two requests promote a session at once, in any thread or process, one succeeds and the other
        stores nothing.

        Args:
            client: The client the session belongs to.
            session_id: The session's id.
            expected_revision: The revision the session must have.
            opening_id: The `campaign_id` in the `opening` of the session's document, or `None` if it has none.
            campaign_id: A new id for the campaign, from [`new_id`][bxapi.ids.new_id] with the prefix `cmp`. It
                becomes the campaign's `osrlib_id` too.
            campaign: The new campaign's fields.
            run: The number to link to the session, or `None` to preserve its current link.

        Returns:
            The stored campaign, at revision 0.

        Raises:
            KeyError: If the document has no `schema_version` or `engine_version` key.
            SessionInCampaign: If the session already belongs to a campaign the client has, as
                [`find_session_campaign`][bxapi.db.Database.find_session_campaign] describes.
            StorageFull: If the client has reached the limit on its stored bytes.
            WriteConflict: If the session has another revision, or the client has no session with that id.
        """
        with self._write_transaction() as connection:
            self._require_session(connection, client, session_id, expected_revision)
            if (owner := self._campaign_of(connection, client, session_id, opening_id)) is not None:
                raise SessionInCampaign(owner)
            self._require_room(client)
            stored = self._insert_campaign(connection, client, campaign_id, campaign_id, campaign)
            connection.execute(
                "UPDATE sessions SET promoted_to = ?, campaign_id = coalesce(?, campaign_id),"
                " campaign_run = coalesce(?, campaign_run) WHERE id = ? AND client = ?",
                (campaign_id, campaign_id if run is not None else None, run, session_id, client),
            )
            return stored

    def attach_session(
        self,
        client: str,
        session_id: str,
        *,
        expected_revision: int,
        campaign_id: str,
        campaign_revision: int,
        run: int,
    ) -> SessionRow:
        """Link a session to a run of a campaign, if neither has changed, in one transaction.

        The method writes only the session's `campaign_id` and `campaign_run`. It changes neither revision, stores no
        document, and leaves the campaign's `links` as they are. When the session already has this link, the method
        returns it and checks nothing else, so a repeated request succeeds.

        Args:
            client: The client the session belongs to.
            session_id: The session's id.
            expected_revision: The revision the session must have.
            campaign_id: The campaign's id.
            campaign_revision: The revision the campaign must have.
            run: The number of the run.

        Returns:
            The session, with the link.

        Raises:
            SessionInCampaign: If the session is linked to another campaign the client has, or to another run of this
                one, or was promoted to a campaign the client has.
            WriteConflict: If the session or the campaign has another revision, or the client doesn't have one of them.
        """
        select = f"SELECT {_columns(SessionRow)} FROM sessions WHERE id = ? AND client = ?"
        with self._write_transaction() as connection:
            row = connection.execute(select, (session_id, client)).fetchone()
            if row is None or (row["campaign_id"], row["campaign_run"]) != (campaign_id, run):
                self._require_session(connection, client, session_id, expected_revision)
                self._require_campaign(connection, client, campaign_id, campaign_revision)
                if (owner := self._campaign_of(connection, client, session_id, None)) is not None:
                    raise SessionInCampaign(owner)
                connection.execute(
                    "UPDATE sessions SET campaign_id = ?, campaign_run = ? WHERE id = ? AND client = ?",
                    (campaign_id, run, session_id, client),
                )
                row = connection.execute(select, (session_id, client)).fetchone()
        return SessionRow(**_decoded(row, "ruleset"))

    # Each of these runs in a transaction of the method that calls it.

    def _insert_campaign(
        self, connection: sqlite3.Connection, client: str, campaign_id: str, osrlib_id: str, campaign: CampaignFields
    ) -> CampaignRow:
        values = _campaign_values(campaign)
        values |= {"id": campaign_id, "osrlib_id": osrlib_id, "revision": 0, "created_at": values["updated_at"]}
        connection.execute(*_insert_statement("campaigns", client, values))
        return self._stored_campaign(connection, client, campaign_id)

    def _write_campaign(
        self,
        connection: sqlite3.Connection,
        client: str,
        campaign_id: str,
        expected_revision: int,
        campaign: CampaignFields,
    ) -> CampaignRow:
        # The caller has checked that the campaign has `expected_revision`.
        values = _campaign_values(campaign) | {"revision": expected_revision + 1}
        connection.execute(
            f"UPDATE campaigns SET {', '.join(f'{column} = ?' for column in values)} WHERE id = ? AND client = ?",
            [*values.values(), campaign_id, client],
        )
        return self._stored_campaign(connection, client, campaign_id)

    @staticmethod
    def _stored_campaign(connection: sqlite3.Connection, client: str, campaign_id: str) -> CampaignRow:
        sql = f"SELECT {_columns(CampaignRow)} FROM campaigns WHERE id = ? AND client = ?"
        return _campaign_row(connection.execute(sql, (campaign_id, client)).fetchone())

    @staticmethod
    def _require_campaign(connection: sqlite3.Connection, client: str, campaign_id: str, revision: int) -> None:
        sql = "SELECT revision FROM campaigns WHERE id = ? AND client = ?"
        row = connection.execute(sql, (campaign_id, client)).fetchone()
        if row is None or row["revision"] != revision:
            raise WriteConflict("campaign", campaign_id, None if row is None else row["revision"])

    @staticmethod
    def _require_session(connection: sqlite3.Connection, client: str, session_id: str, revision: int) -> None:
        sql = "SELECT revision FROM sessions WHERE id = ? AND client = ?"
        row = connection.execute(sql, (session_id, client)).fetchone()
        if row is None or row["revision"] != revision:
            raise WriteConflict("session", session_id, None if row is None else row["revision"])

    @staticmethod
    def _campaign_of(
        connection: sqlite3.Connection, client: str, session_id: str, opening_id: str | None
    ) -> SessionOwner | None:
        # The link comes before the promotion, and both before a campaign that only shares the opening's id. A
        # comparison with NULL is NULL, which matches no row and sorts last.
        row = connection.execute(
            "SELECT campaigns.id, campaigns.id = sessions.promoted_to AS promoted,"
            " campaigns.id = sessions.campaign_id AS linked, sessions.campaign_run,"
            " json_extract(campaigns.info, '$.open_run.number') AS open_run"
            " FROM sessions JOIN campaigns ON campaigns.client = sessions.client AND"
            " (campaigns.id = sessions.campaign_id OR campaigns.id = sessions.promoted_to OR campaigns.osrlib_id = ?)"
            " WHERE sessions.id = ? AND sessions.client = ? ORDER BY campaigns.id = sessions.campaign_id DESC,"
            " campaigns.id = sessions.promoted_to DESC, campaigns.seq DESC LIMIT 1",
            (opening_id, session_id, client),
        ).fetchone()
        if row is None:
            return None
        if row["promoted"]:
            return SessionOwner(row["id"], "promoted")
        if row["linked"]:
            if row["open_run"] is not None and row["open_run"] == row["campaign_run"]:
                return SessionOwner(row["id"], "open_run")
            return SessionOwner(row["id"], "ended_run")
        return SessionOwner(row["id"], "opening_only")

    # Settings

    def insert_setting(self, client: str, *, name: str, info: JsonObject, document: JsonObject) -> SettingRow:
        """Store a new setting, which never changes afterward.

        Args:
            client: The client the setting belongs to.
            name: The setting's name.
            info: The setting's public fields, so a list reads no document.
            document: The setting document, as the client uploaded it. osrlib reads one that has no
                `engine_version`, so this method stores it too.

        Returns:
            The stored setting, with a new id.

        Raises:
            KeyError: If the document has no `schema_version` key, which osrlib's `load_setting` requires.
            StorageFull: If the client has reached the limit on its stored bytes.
        """
        engine_version = document.get("engine_version")
        row = SettingRow(
            id=new_id("set"),
            name=name,
            info=info,
            schema_version=int(document["schema_version"]),
            engine_version=engine_version if isinstance(engine_version, str) else "",
            created_at=utc_now(),
        )
        self._insert("settings", client, _values(row) | {"info": _dumps(info), "document": _dumps(document)})
        return row

    def get_setting(self, client: str, setting_id: str) -> SettingRow | None:
        """Return a setting without its document, or `None` if the client has no setting with that id."""
        row = self._one(f"SELECT {_columns(SettingRow)} FROM settings WHERE id = ? AND client = ?", setting_id, client)
        return None if row is None else SettingRow(**_decoded(row, "info"))

    def get_setting_document(self, client: str, setting_id: str) -> JsonObject | None:
        """Return a setting's document, or `None` if the client has no setting with that id."""
        row = self._one("SELECT document FROM settings WHERE id = ? AND client = ?", setting_id, client)
        return None if row is None else json.loads(row["document"])

    def list_settings(self, client: str, *, limit: int, offset: int) -> RowPage[SettingRow]:
        """Return a page of the client's settings, newest first, without their documents.

        Args:
            client: The client whose settings to list.
            limit: The largest number of rows to return.
            offset: How many rows to skip before the first one returned.

        Returns:
            The page, and how many settings the client has.
        """
        rows, total = self._page(_columns(SettingRow), "settings", "client = ?", [client], limit, offset)
        return RowPage(items=[SettingRow(**_decoded(row, "info")) for row in rows], total=total)

    def delete_setting(self, client: str, setting_id: str) -> bool:
        """Delete a setting. Return `False` if the client has no setting with that id.

        A campaign or a session that uses the setting has its own copy.
        """
        return self._change("DELETE FROM settings WHERE id = ? AND client = ?", setting_id, client)

    # Idempotency keys

    def claim_idempotency_key(
        self, client: str, key: str, fingerprint: str, *, now: int, retention_seconds: int
    ) -> IdempotencyRow | None:
        """Claim an idempotency key for a request, unless the client already used the key.

        The check and the insert are one transaction, so of two requests that claim the same key at
        once, in any thread or process, exactly one gets `None`. The method first deletes every
        client's keys that were claimed `retention_seconds` ago or earlier.

        Args:
            client: The caller's client.
            key: The `Idempotency-Key` the request sent.
            fingerprint: A hash of the request.
            now: The current time, in seconds since the Unix epoch.
            retention_seconds: How long the server remembers a key.

        Returns:
            `None` if the method claimed the key, so the caller runs the request. Otherwise the row of
            the earlier request with that key, and the method changes nothing.

        Raises:
            StorageFull: If the key is new and the client has reached the limit on its stored
                bytes, which the stored response would add to. The method still deletes the
                old keys, which frees the bytes of their responses.
        """
        used = 0
        with self._write_transaction() as connection:
            connection.execute("DELETE FROM idempotency_keys WHERE claimed_at <= ?", (now - retention_seconds,))
            row = connection.execute(
                "SELECT fingerprint, status, body, claimed_at FROM idempotency_keys WHERE client = ? AND key = ?",
                (client, key),
            ).fetchone()
            if row is not None:
                return IdempotencyRow(**dict(row))
            used = self._usage(client)
            if not self._max_client_bytes or used < self._max_client_bytes:
                connection.execute(
                    "INSERT INTO idempotency_keys (client, key, fingerprint, claimed_at) VALUES (?, ?, ?, ?)",
                    (client, key, fingerprint, now),
                )
                return None
        # Raised after the transaction commits, so the delete of the old keys stays.
        raise StorageFull(used, self._max_client_bytes)

    def complete_idempotency_key(self, client: str, key: str, *, status: int, body: bytes | None) -> None:
        """Record the outcome of the request that claimed a key.

        Args:
            client: The caller's client.
            key: The claimed key.
            status: The status of the response to store, or 0 when the request failed in a way that leaves
                its effect unknown.
            body: The body of the response to store, or `None` with a status of 0.
        """
        self._change(
            "UPDATE idempotency_keys SET status = ?, body = ? WHERE client = ? AND key = ?", status, body, client, key
        )

    def release_idempotency_key(self, client: str, key: str) -> None:
        """Forget a claimed key whose request changed nothing, so the client can send the request again.

        The method deletes the key only while it has no recorded outcome.

        Args:
            client: The caller's client.
            key: The claimed key.
        """
        self._change("DELETE FROM idempotency_keys WHERE client = ? AND key = ? AND status IS NULL", client, key)

    # The methods above build SQL only from the constants in this module, and pass every value
    # from a caller as a parameter.

    def _insert(self, table: str, client: str, values: dict[str, Any]) -> None:
        sql, params = _insert_statement(table, client, values)
        # The write lock comes before the check, so two processes can't both pass it and then both store a document.
        with self._write_transaction() as connection:
            self._require_room(client)
            connection.execute(sql, params)

    def _one(self, sql: str, *params: object) -> sqlite3.Row | None:
        with self._lock:
            return self._connection.execute(sql, params).fetchone()

    def _change(self, sql: str, *params: object) -> bool:
        with self._lock:
            return self._connection.execute(sql, params).rowcount > 0

    def _page(
        self, columns: str, table: str, where: str, params: Sequence[object], limit: int, offset: int
    ) -> tuple[list[sqlite3.Row], int]:
        with self._read_transaction() as connection:
            total = connection.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]
            rows = connection.execute(
                f"SELECT {columns} FROM {table} WHERE {where} ORDER BY created_at DESC, seq DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return rows, total

    @contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        # BEGIN IMMEDIATE takes the file's write lock before the first statement, so another
        # process can't change a row between this transaction's check and its write.
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield self._connection
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise
            self._connection.execute("COMMIT")

    @contextmanager
    def _read_transaction(self) -> Iterator[sqlite3.Connection]:
        # One transaction makes the count and the page read the same snapshot, even while
        # another process writes.
        with self._lock:
            self._connection.execute("BEGIN")
            try:
                yield self._connection
            finally:
                self._connection.execute("COMMIT")


type _RowChange = Callable[[dict[str, Any]], dict[str, Any]]


def _row_changes(reader: DocumentReader) -> dict[str, _RowChange]:
    """Return, for each table the conversion copies, the function that turns an old row into a new one.

    The tables are in the order the conversion copies them. It doesn't copy `client_usage`, because the triggers of
    the new file count each row as it arrives. The old layout has no `campaigns` and no `settings`. A row has the
    columns of the old layout, so each column that the new one adds to `sessions` and `saves` is null.
    """

    def unchanged(row: dict[str, Any]) -> dict[str, Any]:
        return row

    def character(row: dict[str, Any]) -> dict[str, Any]:
        reader.see_character(row["id"], json.loads(row["document"]))
        return row

    def adventure(row: dict[str, Any]) -> dict[str, Any]:
        info = reader.adventure_info(row["id"], json.loads(row["document"]), json.loads(row["info"]))
        return row | {"info": _dumps(info)}

    def session(row: dict[str, Any]) -> dict[str, Any]:
        reader.see_session(row["id"], json.loads(row["document"]))
        return row

    def save(row: dict[str, Any]) -> dict[str, Any]:
        reader.see_save(row["id"], json.loads(row["document"]))
        return row

    return {
        "ability_rolls": unchanged,
        "characters": character,
        "adventures": adventure,
        "sessions": session,
        "saves": save,
        "idempotency_keys": unchanged,
    }


def _copy_table(old: sqlite3.Connection, new: sqlite3.Connection, table: str, change: _RowChange) -> int:
    # The cursor reads one row at a time, so the conversion holds one document in memory however many the file has.
    written = 0
    for row in old.execute(f"SELECT * FROM {table}"):
        try:
            values = change(dict(row))
        except json.JSONDecodeError as error:
            raise DatabaseConversionError(
                f"The row {row['id']!r} of the table {table!r} holds a document that isn't JSON, which no bxapi "
                f"writes, so the file can't be converted: {error}"
            ) from error
        placeholders = ", ".join("?" for _ in values)
        new.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({placeholders})", list(values.values()))
        written += 1
    return written


def _write_this_layout(old: sqlite3.Connection, path: str, reader: DocumentReader) -> dict[str, int]:
    """Fill an empty file with the tables of this layout and the converted rows, in one transaction."""
    new = sqlite3.connect(path, autocommit=True)
    try:
        # One read transaction gives every table the same snapshot, even while a server still writes the old file.
        old.execute("BEGIN")
        new.execute("BEGIN IMMEDIATE")
        for statement in _layout_statements():
            new.execute(statement)
        counts = {table: _copy_table(old, new, table, change) for table, change in _row_changes(reader).items()}
        # The version is the last write, so a file that a failed conversion leaves never passes for a finished one.
        new.execute(f"PRAGMA user_version = {LAYOUT_VERSION}")
        new.execute("COMMIT")
        old.execute("COMMIT")
        found = new.execute("PRAGMA integrity_check").fetchone()[0]
        if found != "ok":
            raise sqlite3.DatabaseError(f"SQLite's integrity check of the new file says {found!r}")
    finally:
        new.close()
    return counts


def _read_only(path: str) -> sqlite3.Connection:
    # The `ro` mode reads a write-ahead log beside the file and never writes to the file itself.
    uri = f"{Path(path).absolute().as_uri()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_SECONDS, autocommit=True)
    connection.row_factory = sqlite3.Row
    return connection


def _layout_of(path: str) -> int:
    """Return the table layout version of a database file, or raise `sqlite3.Error` for a file that isn't one."""
    connection = _read_only(path)
    try:
        return connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


def _already_converted(source: str, target: str) -> None:
    """Check that an existing target is a file of this layout, which the conversion then leaves as it is."""
    if os.path.exists(source) and os.path.samefile(source, target):
        raise DatabaseConversionError(
            f"The source and the target are both {target!r}. The conversion writes a new file and leaves the old one "
            "as it is, so give the new file another path."
        )
    try:
        found = _layout_of(target)
    except sqlite3.Error as error:
        raise DatabaseConversionError(f"{target!r} exists and isn't a database file bxapi can read: {error}") from error
    if found != LAYOUT_VERSION:
        raise DatabaseConversionError(
            f"{target!r} exists and has table layout version {found}, not {LAYOUT_VERSION}. bxapi doesn't replace a "
            "file, so move it away or give the new file another path."
        )


def _publish(temporary: str, target: str) -> bool:
    """Give the finished file its name, unless a file already has the name. Return whether it did."""
    try:
        # A hard link fails when the name is taken, so two conversions at once can't replace each other's file.
        os.link(temporary, target)
    except FileExistsError:
        return False
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EACCES):
            raise
        # The file system has no hard links.
        if os.path.lexists(target):
            return False
        os.rename(temporary, target)
    directory = os.path.dirname(os.path.abspath(target))
    with contextlib.suppress(OSError):
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return True


def convert_previous_layout(source: str, target: str, reader: DocumentReader) -> dict[str, int] | None:
    """Write the contents of a database file of the previous table layout to a new file of this layout.

    Use it to move a server to the release that changed the layout. The function reads a file with layout
    [`PREVIOUS_LAYOUT_VERSION`][bxapi.db.PREVIOUS_LAYOUT_VERSION] and writes one with layout
    [`LAYOUT_VERSION`][bxapi.db.LAYOUT_VERSION]. Every row keeps its id, its client, its times, and its place in a
    list, and every stored document is copied byte for byte. The function takes the new `info` of each adventure from
    `reader`, leaves the columns that the new layout adds null, and leaves the tables that it adds empty. It counts
    each client's stored bytes again, because a new `info` changes them.

    The function never writes to the old file. It reads it through a read-only connection, in one transaction, so it
    includes what a write-ahead log beside the file holds, and it reads a consistent copy even while a server uses
    the file. SQLite can create empty `-wal` and `-shm` files beside the old file to do so. Stop the old server
    first, or the new file lacks what the server writes afterward.

    It builds the new file under a temporary name in the target's directory, readable and writable only by its
    owner, and gives it the target's name once it's complete. A failure removes the temporary file and leaves no
    file at `target`. The function holds one document in memory at a time.

    Args:
        source: The path of the database file to read.
        target: The path of the file to write. Its directory must exist.
        reader: The new value of each adventure's `info`, as [`DocumentReader`][bxapi.db.DocumentReader] describes.

    Returns:
        The number of rows written to each table, by table name. `None` if `target` already exists with layout
        [`LAYOUT_VERSION`][bxapi.db.LAYOUT_VERSION]: the function then reads nothing and writes nothing, so a
        second run is safe.

    Raises:
        DatabaseConversionError: If `source` can't be opened, isn't a SQLite database, or has a layout other than
            [`PREVIOUS_LAYOUT_VERSION`][bxapi.db.PREVIOUS_LAYOUT_VERSION]. Also if `target` exists and isn't a file
            of this layout, if the new file can't be written, if a stored document isn't JSON, or if SQLite
            fails while it copies a row.
    """
    if os.path.lexists(target):
        return _already_converted(source, target)
    try:
        old = _read_only(source)
    except sqlite3.Error as error:
        raise DatabaseConversionError(f"bxapi can't open the database file {source!r}: {error}") from error
    temporary = None
    try:
        found = old.execute("PRAGMA user_version").fetchone()[0]
        if found == LAYOUT_VERSION:
            raise DatabaseConversionError(
                f"The database file {source!r} already has table layout version {LAYOUT_VERSION}, so it needs no "
                "conversion. Point BXAPI_DATABASE at it."
            )
        if found != PREVIOUS_LAYOUT_VERSION:
            raise DatabaseConversionError(
                f"The database file {source!r} has table layout version {found}. This version of bxapi converts a "
                f"file with version {PREVIOUS_LAYOUT_VERSION} only, to version {LAYOUT_VERSION}."
            )
        directory = os.path.dirname(os.path.abspath(target))
        descriptor, temporary = tempfile.mkstemp(prefix=".bxapi-convert-", suffix=".tmp", dir=directory)
        os.close(descriptor)
        counts = _write_this_layout(old, temporary, reader)
        if not _publish(temporary, target):
            return _already_converted(source, target)
        return counts
    except sqlite3.Error as error:
        raise DatabaseConversionError(f"bxapi can't convert the database file {source!r}: {error}") from error
    except OSError as error:
        raise DatabaseConversionError(f"bxapi can't write the new database file {target!r}: {error}") from error
    finally:
        old.close()
        if temporary is not None:
            for leftover in (temporary, temporary + "-journal"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(leftover)
