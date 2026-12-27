"""Build a new party for a session or campaign from the caller's characters or a party document."""

from collections.abc import Mapping, Sequence

from osrlib.core.character import party_from_document
from osrlib.crawl.party import Party
from pydantic import ValidationError

from bxapi.auth import Principal
from bxapi.creation import find_character
from bxapi.db import Database
from bxapi.errors import invalid
from bxapi.session_manager import MAX_PARTY_SIZE, party_too_large

__all__ = ["party_from_request"]


def party_from_request(
    db: Database,
    principal: Principal,
    *,
    character_ids: Sequence[str] | None,
    party_document: Mapping[str, object] | None,
) -> Party:
    """Build a party in marching order from exactly one source.

    Check that the caller may supply a party document before calling this function.

    Args:
        db: The database of stored characters.
        principal: The caller whose characters to load.
        character_ids: Stored character ids in order, or `None` for a party document.
        party_document: A referee's osrlib party document, or `None` for stored characters.

    Returns:
        A party with an independent copy of each character, even for repeated ids.

    Raises:
        bxapi.errors.ApiError: With 404 `not_found` for an unknown character or 422 `party_invalid`
            if the party exceeds 20 members or the characters can't form a party.
        osrlib.errors.ContentValidationError: If osrlib refuses a character or the document.
        osrlib.errors.SaveVersionError: If the document uses a newer schema version than the server supports.
    """
    if party_document is not None:
        # Count before osrlib parses the characters, so a huge document costs no more than the count.
        listed = party_document.get("payload")
        characters = listed.get("characters") if isinstance(listed, dict) else None
        if isinstance(characters, list) and len(characters) > MAX_PARTY_SIZE:
            raise party_too_large()
        members = party_from_document(party_document)
    else:
        members = [find_character(db, principal.client, character_id) for character_id in character_ids or ()]
    if len(members) > MAX_PARTY_SIZE:
        raise party_too_large()
    try:
        return Party(members=members)
    except ValidationError as error:
        problems = "; ".join(entry["msg"] for entry in error.errors())
        raise invalid("party_invalid", f"The characters can't form a party. {problems}") from error
