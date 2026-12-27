"""The conversion of a database file from the table layout of the release before this one.

A release that changes the tables can't open the file of the release before it, and a client such as a virtual
tabletop keeps only the ids of what the file stores. [`convert_database`][bxapi.conversion.convert_database] writes a
new file in this release's layout, with every id, and the `bxapi convert-database` command calls it. The server never
converts a file itself.

[`bxapi.db`][bxapi.db] copies the rows. This module reads each stored document with osrlib, for the values of the
columns that the layout adds or changes, and to report the documents that this release's osrlib refuses.
"""

from dataclasses import dataclass
from typing import Literal

from osrlib.core.character import Character
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure
from osrlib.persistence import load_game
from pydantic import ValidationError

from bxapi.adventures import parse_adventure
from bxapi.db import JsonObject, convert_previous_layout
from bxapi.routers.adventures import preview_adventure
from bxapi.session_manager import validate_loaded_adventure

__all__ = ["Conversion", "RefusedDocument", "convert_database"]

_IGNORED_BEFORE = ("author", "based_on", "license_notice", "document_version", "cover")
"""The members of an adventure that osrlib 2.36.0 ignored as unknown, and that a later osrlib reads and checks."""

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
    left_out: bool = False
    """Whether the conversion left the row out of the new file. It leaves out only an adventure that osrlib can't
    parse at all, because it can't describe one. Every other refused document is in the new file, and the server
    answers for it as for any stored document that osrlib refuses."""


@dataclass(frozen=True, slots=True)
class Conversion:
    """What a conversion wrote."""

    rows: dict[str, int]
    """The number of rows written to each table, by table name."""
    refused: list[RefusedDocument]
    """The documents that osrlib refuses, in the order the conversion read them."""


def _reason(error: Exception) -> str:
    # osrlib writes one problem to a line, and the reason goes on one line of a report.
    reason = " ".join(str(error).split()) or type(error).__name__
    return reason if len(reason) <= _MAX_REASON_LENGTH else reason[: _MAX_REASON_LENGTH - 3] + "..."


def _info_as_the_last_release_read_it(document: JsonObject) -> JsonObject | None:
    """Describe an adventure that this osrlib refuses, from a parse without the checks that a session needs.

    An adventure that breaks a rule of a later osrlib, such as a name over 200 characters, still parses. One with a
    member that osrlib 2.36.0 ignored and a later osrlib refuses, such as a `cover` that isn't a file name, parses
    without those members, which is how the last release read it. The function returns `None` for a document that
    doesn't parse either way, or whose adventure osrlib can't measure.
    """
    payload = document.get("payload")
    if not isinstance(payload, dict):
        return None
    without_ignored = {key: value for key, value in payload.items() if key not in _IGNORED_BEFORE}
    for candidate in (payload, without_ignored):
        try:
            return preview_adventure(Adventure.model_validate(candidate)).model_dump(mode="json")
        except ValidationError:
            continue
        except Exception:
            return None
    return None


def _stored_ruleset(document: JsonObject) -> Ruleset:
    """Return the ruleset in a save document that osrlib can't load, or the rules as written if it has none."""
    try:
        return Ruleset.model_validate(document["payload"]["ruleset"])
    except Exception:
        return Ruleset()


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

    def session_ruleset(self, session_id: str, document: JsonObject) -> JsonObject:
        ruleset = None
        try:
            game = load_game(document)
            ruleset = game.ruleset
            validate_loaded_adventure(game)
        except Exception as error:
            self._refuse("session", session_id, error)
        if ruleset is None:
            ruleset = _stored_ruleset(document)
        return ruleset.model_dump(mode="json")

    def adventure_info(self, adventure_id: str, document: JsonObject) -> JsonObject | None:
        try:
            return preview_adventure(parse_adventure(document)).model_dump(mode="json")
        except Exception as error:
            info = _info_as_the_last_release_read_it(document)
            self.refused.append(
                RefusedDocument(kind="adventure", id=adventure_id, reason=_reason(error), left_out=info is None)
            )
        return info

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
    """Convert a database file that bxapi 0.24.0 wrote to the layout of this release, as a new file.

    The new file has every session, save, character, adventure, ability roll, and stored response of the old one,
    each with the same id, client, and times, and the old file stays as it is.
    [`convert_previous_layout`][bxapi.db.convert_previous_layout] describes how it reads the old file and publishes
    the new one. This function supplies what the new layout needs from each document:

    - **A session's ruleset** comes from the session's document. For a document that osrlib can't load, it's the
      ruleset the document states.
    - **An adventure's info** is what an upload stores now, with the adventure's size and credits. For a document
      that osrlib refuses, the function describes the adventure as bxapi 0.24.0 read it. It leaves an adventure out
      only when osrlib can't parse the document even so.

    The function reads every document with this release's osrlib, which refuses some that an older osrlib accepted.
    It converts the rest and reports each refused one. The new file has it, and the server answers for it as for any
    stored document that osrlib refuses: 500 `session_unreadable` for a session or a save, and 422 `content_invalid`
    for a character or an adventure.

    Args:
        source: The path of the file that bxapi 0.24.0 wrote.
        target: The path of the new file. Its directory must exist.

    Returns:
        What the conversion wrote, or `None` if `target` already exists in this release's layout. The function then
        changes nothing.

    Raises:
        bxapi.db.DatabaseConversionError: If the old file can't be read or isn't of the layout that bxapi 0.24.0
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
