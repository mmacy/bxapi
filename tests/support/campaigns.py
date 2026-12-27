"""Create campaigns in a chosen state through the application's `CampaignManager`, without the campaign routes.

Each function takes a test client and acts as its caller, on the database that the client's application uses. The
`player`, `referee`, and `other` fixtures have an application each and share the database file, so a campaign that you
create with one of them is there for the others.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, AdventurePlacement, Setting
from osrlib.crawl.commands import Command, GrantItem, LeaveAdventure
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.crawl.states import PartyState

from bxapi.auth import Principal, find_principal
from bxapi.campaign_manager import CampaignManager, OpenedCampaignRun
from bxapi.campaign_models import CampaignAdventureInfo, CampaignInfo
from bxapi.session_manager import SessionManager
from tests.support.adventures import BARROW, BARROW_ID
from tests.support.characters import roll_characters
from tests.support.sessions import SEED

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


def a_campaign(
    client: TestClient,
    *,
    party: Party | PartyState | None = None,
    setting: Setting | None = None,
    ruleset: Ruleset | None = None,
    name: str = "The Salt Road",
) -> CampaignInfo:
    """Create a campaign with no adventures, with Ash and Bree unless you pass another party."""
    party = Party(members=roll_characters()) if party is None else party
    return campaigns_of(client).create(principal_of(client), name=name, party=party, ruleset=ruleset, setting=setting)


def add(
    client: TestClient,
    campaign_id: str,
    *,
    key: str = "barrow",
    adventure: Adventure = BARROW,
    adventure_id: str = BARROW_ID,
    placement: AdventurePlacement | None = None,
    published: bool = True,
) -> CampaignAdventureInfo:
    """Add an adventure to a campaign, which is the built-in barrow unless you pass another."""
    return campaigns_of(client).add_adventure(
        principal_of(client),
        campaign_id,
        adventure_id=adventure_id,
        adventure=adventure,
        key=key,
        placement=placement,
        published=published,
    )


def open_run(client: TestClient, campaign_id: str, key: str = "barrow", *, seed: int = SEED) -> OpenedCampaignRun:
    """Open a run and return it with its session."""
    return campaigns_of(client).open_run(principal_of(client), campaign_id, key=key, name=None, seed=seed)


def play(client: TestClient, session_id: str, *commands: Command) -> None:
    """Execute commands in a session, each of which has to be accepted."""
    assert isinstance(client.app, FastAPI)
    sessions: SessionManager = client.app.state.sessions
    for command in commands:
        result = sessions.execute(principal_of(client).client, session_id, command).result
        assert result.accepted, result.rejections


def visit(client: TestClient, campaign_id: str, key: str = "barrow", *commands: Command) -> CampaignInfo:
    """Open a run, execute `commands`, leave the adventure, and close the run."""
    opened = open_run(client, campaign_id, key)
    play(client, opened.session.id, *commands, LeaveAdventure())
    return campaigns_of(client).close_run(principal_of(client), campaign_id, opened.run, session_id=opened.session.id)
