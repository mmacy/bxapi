"""Create campaigns in a chosen state through the application's `CampaignManager`, without the campaign routes.

Each function takes a test client and acts as its caller, on the database that the client's application uses. The
`player`, `referee`, and `other` fixtures have an application each and share the database file, so a campaign that you
create with one of them is there for the others.

The functions refuse what the routes refuse, with an error that fails the test: a name, a key, or a party that a request
can't have, and a player who asks for what only a referee may do. So a test can't start from a state that no client can
reach. The exception is `played_party`, which builds a party state outside the server, as a referee can import one.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from osrlib.core.character import party_to_document
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, AdventurePlacement, Setting
from osrlib.crawl.commands import Command, GrantItem, LeaveAdventure, ResumeAdventure
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.crawl.states import PartyState
from pydantic import TypeAdapter

from bxapi.adventures import adventure_document
from bxapi.auth import Principal, find_principal, require_referee
from bxapi.campaign_manager import CampaignManager, OpenedCampaignRun
from bxapi.campaign_models import AdventureKey, CampaignAdventureInfo, CampaignInfo, NewCampaignRequest
from bxapi.db import CharacterFields, Database
from bxapi.maps import SentPlacement
from bxapi.parties import party_from_request
from bxapi.seeds import referee_seed
from tests.support.adventures import BARROW, BARROW_ID
from tests.support.characters import roll_characters
from tests.support.sessions import SEED, database, ok, send

__all__ = [
    "GRANT_CURSED_SWORD",
    "a_campaign",
    "add",
    "campaigns_of",
    "open_run",
    "play",
    "played_party",
    "principal_of",
    "visit",
]

GRANT_CURSED_SWORD = GrantItem(character_id="character-0001", item_id="sword_minus_1_cursed")
"""A command for `played_party` that gives Ash an item whose curse no player may learn of."""


def campaigns_of(client: TestClient) -> CampaignManager:
    """Return the campaign manager of a test client's application."""
    assert isinstance(client.app, FastAPI)
    return client.app.state.campaigns


def principal_of(client: TestClient) -> Principal:
    """Return the caller that the server sees when a test client sends a request."""
    assert isinstance(client.app, FastAPI)
    principal = find_principal(client.app.state.settings, client.headers.get("authorization"))
    assert principal is not None
    return principal


def played_party(*commands: Command, adventure: Adventure = BARROW, ruleset: Ruleset | None = None) -> PartyState:
    """Return the state of the test party after a game in which it ran `commands` and then left the adventure."""
    game = GameSession.new(Party(members=roll_characters()), adventure, seed=SEED, ruleset=ruleset)
    for command in (*commands, LeaveAdventure()):
        result = game.execute(command)
        assert result.accepted, result.rejections
    return game.hand_off().party_state


def _stored_characters(db: Database, client: str) -> list[str]:
    rows = db.insert_characters(
        client,
        [
            CharacterFields(
                name=character.name,
                class_id=character.class_id,
                level=character.level,
                max_hp=character.max_hp,
                document=character.to_document(),
            )
            for character in roll_characters()
        ],
    )
    return [row.id for row in rows]


def a_campaign(
    client: TestClient,
    *,
    party: list[str] | Party | PartyState | None = None,
    setting: Setting | None = None,
    ruleset: Ruleset | None = None,
    name: str = "The Salt Road",
) -> CampaignInfo:
    """Create a campaign with no adventures, from stored characters unless you pass a party.

    Without a `party`, the function stores Ash and Bree for the client first. A list has the ids of characters that are
    stored already. Only a referee may pass a `Party` or a `PartyState`, which a request sends as a document, or a
    `setting`.
    """
    principal = principal_of(client)
    request = NewCampaignRequest(name=name)
    if setting is not None or isinstance(party, Party | PartyState):
        require_referee(principal)
    db = database(client)
    if party is None:
        party = _stored_characters(db, principal.client)
    if isinstance(party, list):
        party = party_from_request(db, principal, character_ids=party, party_document=None)
    elif isinstance(party, Party):
        party = party_from_request(db, principal, character_ids=None, party_document=party_to_document(party.members))
    return campaigns_of(client).create(principal, name=request.name, party=party, ruleset=ruleset, setting=setting)


def add(
    client: TestClient,
    campaign_id: str,
    *,
    key: str = "barrow",
    adventure: Adventure | str = BARROW_ID,
    placement: AdventurePlacement | None = None,
    published: bool = True,
) -> CampaignAdventureInfo:
    """Add an adventure to a campaign as a referee: one that's stored, by its id, or one to upload first."""
    principal = require_referee(principal_of(client))
    if isinstance(adventure, Adventure):
        adventure = ok(client.post("/v1/adventures", json=adventure_document(adventure)), 201)["id"]
        assert isinstance(adventure, str)
    return campaigns_of(client).add_adventure(
        principal,
        campaign_id,
        adventure_id=adventure,
        key=TypeAdapter(AdventureKey).validate_python(key),
        placement=None if placement is None else SentPlacement(placement),
        published=published,
    )


def open_run(
    client: TestClient, campaign_id: str, key: str = "barrow", *, seed: int | None = None
) -> OpenedCampaignRun:
    """Open a run and return it with its session.

    A referee's run has the seed `SEED` unless you pass another. A player may not pass one, so the server draws it.
    """
    principal = principal_of(client)
    if seed is None and principal.is_referee:
        seed = SEED
    return campaigns_of(client).open_run(principal, campaign_id, key=key, name=None, seed=referee_seed(seed, principal))


def play(client: TestClient, session_id: str, *commands: Command) -> None:
    """Send commands to a session, each of which has to be accepted. Only a referee may send a referee command."""
    for command in commands:
        outcome = send(client, session_id, command.model_dump(mode="json"))
        assert outcome["accepted"], outcome["rejections"]


def visit(client: TestClient, campaign_id: str, key: str = "barrow", *commands: Command) -> CampaignInfo:
    """Open a run, resume an adventure that the party returns to, send `commands`, leave, and close the run."""
    opened = open_run(client, campaign_id, key)
    if opened.session.mode == "returning":
        play(client, opened.session.id, ResumeAdventure())
    play(client, opened.session.id, *commands, LeaveAdventure())
    return campaigns_of(client).close_run(principal_of(client), campaign_id, opened.run, session_id=opened.session.id)
