"""The conversion of a database file from the table layout of the release before this one.

A release that changes the tables can't open the file of the release before it, and a client such as a virtual
tabletop keeps only the ids of what the file stores. [`convert_database`][bxapi.conversion.convert_database] writes a
new file in this release's layout, with every id, and the `bxapi convert-database` command calls it. The server never
converts a file itself.

[`bxapi.db`][bxapi.db] copies the rows. This module reads each stored document with osrlib, to describe each
adventure again and to report the documents that this release's osrlib refuses.
"""

from dataclasses import dataclass
from typing import Literal

from osrlib.core.character import Character
from osrlib.persistence import load_game

from bxapi.adventures import parse_adventure
from bxapi.db import JsonObject, convert_previous_layout
from bxapi.routers.adventures import preview_adventure
from bxapi.session_manager import validate_loaded_adventure

__all__ = ["Conversion", "RefusedDocument", "convert_database"]

_MAP_MEMBERS = ("setting", "placement")
"""The members of an adventure's map, which osrlib 2.38.0 ignored as unknown, and which can hide a dungeon."""

_MAX_REASON_LENGTH = 300


@dataclass(frozen=True, slots=True)
class RefusedDocument:
    """A stored document that this release's osrlib refuses."""

    kind: Literal["session", "save", "character", "adventure"]
    """What the document is."""
    id: str
    """The id of its row."""
    reason: str
    """osrlib's reason on one line, cut to 300 characters. It can quote the document."""


@dataclass(frozen=True, slots=True)
class Conversion:
    """What a conversion wrote."""

    rows: dict[str, int]
    """The number of rows written to each table, by table name."""
    refused: list[RefusedDocument]
    """The documents that osrlib refuses, in the order the conversion read them. The new file has each of them, and
    the server answers for it as for any stored document that osrlib refuses."""


def _reason(error: Exception) -> str:
    # osrlib writes one problem to a line, and the reason goes on one line of a report.
    reason = " ".join(str(error).split()) or type(error).__name__
    return reason if len(reason) <= _MAX_REASON_LENGTH else reason[: _MAX_REASON_LENGTH - 3] + "..."


def _stored_info(document: JsonObject, info: JsonObject) -> JsonObject:
    """Return the info of an adventure that osrlib refuses: its present info, without the dungeons if it has a map.

    osrlib 2.38.0 ignored the map, so the present info lists every dungeon. The author may have meant the players to
    find some of them, and the server can't tell which.
    """
    payload = document.get("payload")
    has_map = isinstance(payload, dict) and any(payload.get(member) is not None for member in _MAP_MEMBERS)
    return info | {"dungeons": []} if has_map else info


class _Reader:
    """Reads each document with osrlib, and collects the ones it refuses.

    A stored document comes from a client, and osrlib has refused more of them with each release. So every method
    catches whatever reading a document raises and reports it, and one bad document doesn't cost the server the rest.
    """

    def __init__(self) -> None:
        self.refused: list[RefusedDocument] = []

    def _refuse(
        self, kind: Literal["session", "save", "character", "adventure"], row_id: str, error: Exception
    ) -> None:
        self.refused.append(RefusedDocument(kind=kind, id=row_id, reason=_reason(error)))

    def adventure_info(self, adventure_id: str, document: JsonObject, info: JsonObject) -> JsonObject:
        try:
            return preview_adventure(parse_adventure(document)).model_dump(mode="json")
        except Exception as error:
            self._refuse("adventure", adventure_id, error)
            return _stored_info(document, info)

    def see_session(self, session_id: str, document: JsonObject) -> None:
        try:
            validate_loaded_adventure(load_game(document))
        except Exception as error:
            self._refuse("session", session_id, error)

    def see_character(self, character_id: str, document: JsonObject) -> None:
        try:
            Character.from_document(document)
        except Exception as error:
            self._refuse("character", character_id, error)

    def see_save(self, save_id: str, document: JsonObject) -> None:
        try:
            validate_loaded_adventure(load_game(document))
        except Exception as error:
            self._refuse("save", save_id, error)


def convert_database(source: str, target: str) -> Conversion | None:
    """Convert a database file that bxapi 0.25.1 wrote to the layout of this release, as a new file.

    The new file has every session, save, character, adventure, ability roll, and stored response of the old one,
    each with the same id, client, and times, and the old file stays as it is.
    [`convert_previous_layout`][bxapi.db.convert_previous_layout] describes how it reads the old file and publishes
    the new one.

    Only an adventure's info changes. The function writes what an upload of the document stores now. The osrlib of
    bxapi 0.25.1 ignored a map in an adventure, so the info that bxapi 0.25.1 stored lists even the dungeons that the
    party has to find. When this release's osrlib refuses the adventure, the function leaves its info as it is, but
    removes the dungeons from it if the document has a map, because the server can't tell which are hidden.

    The function reads every document with this release's osrlib, which refuses some that an older osrlib accepted.
    It converts those too, and reports each one. The server then answers for it as for any stored document that
    osrlib refuses: 500 `session_unreadable` for a session it can't load or a save, and 422 `content_invalid` for a
    character or an adventure. When osrlib loads a session and refuses only its adventure, the session plays on, but
    the server can't restore a save of it.

    Args:
        source: The path of the file that bxapi 0.25.1 wrote.
        target: The path of the new file. Its directory must exist.

    Returns:
        What the conversion wrote, or `None` if `target` already exists in this release's layout. The function then
        changes nothing.

    Raises:
        bxapi.db.DatabaseConversionError: If the old file can't be read or isn't of the layout that bxapi 0.25.1
            writes, if `target` exists and isn't a file of this release's layout, or if the new file can't be written.
            No file is left at `target`.

    Examples:
        ```python
        import tempfile
        from pathlib import Path

        from bxapi.conversion import convert_database
        from bxapi.db import Database, DatabaseConversionError

        with tempfile.TemporaryDirectory() as directory:
            current = str(Path(directory) / "current.db")
            Database(current).close()
            try:
                convert_database(current, str(Path(directory) / "new.db"))
            except DatabaseConversionError as error:
                assert "needs no conversion" in str(error)
            assert convert_database("missing.db", current) is None
        ```
    """
    reader = _Reader()
    rows = convert_previous_layout(source, target, reader)
    return None if rows is None else Conversion(rows=rows, refused=reader.refused)
