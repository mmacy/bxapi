"""Create campaigns with the manager or compare two ways to start a campaign through HTTP.

Each function takes a test client and acts as its caller, on the database that the client's application uses. The
`player`, `referee`, and `other` fixtures have an application each and share the database file, so a campaign that you
create with one of them is there for the others.

The functions refuse what the routes refuse, with an error that fails the test: a name, a key, or a party that a request
can't have, and a player who asks for what only a referee may do. So a test can't start from a state that no client can
reach. The exception is `played_party`, which builds a party state outside the server, as a referee can import one.
"""

from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from osrlib.core.character import party_to_document
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure, AdventurePlacement, Setting
from osrlib.crawl.campaign import Campaign
from osrlib.crawl.commands import Command, GrantItem, LeaveAdventure, ResumeAdventure
from osrlib.crawl.party import Party
from osrlib.crawl.session import GameSession
from osrlib.crawl.states import PartyState
from osrlib.persistence import save_game
from pydantic import TypeAdapter

from bxapi.adventures import adventure_document
from bxapi.auth import Principal, find_principal, require_referee
from bxapi.campaign_manager import CampaignManager, OpenedCampaignRun
from bxapi.campaign_models import AdventureKey, CampaignAdventureInfo, CampaignInfo, NewCampaignRequest
from bxapi.db import CharacterFields, Database
from bxapi.maps import SentPlacement
from bxapi.parties import party_from_request
from bxapi.seeds import referee_seed
from tests.support.adventures import BARROW, BARROW_ID, MARSH
from tests.support.characters import roll_characters
from tests.support.sessions import SEED, database, ok, send

__all__ = [
    "GRANT_CURSED_SWORD",
    "a_campaign",
    "add",
    "campaigns_of",
    "open_run",
    "play",
    "play_both_ways",
    "played_party",
    "principal_of",
    "visit",
    "refused_game",
    "import_session",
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


def play_both_ways(
    player: TestClient, referee: TestClient, adventure: Adventure, *commands: dict[str, Any], seed: int = SEED
) -> tuple[str, str]:
    """Play the same game as run 1 and as a standalone game, then compare the resulting campaigns."""
    source = ok(referee.post("/v1/adventures", json=adventure_document(adventure)), 201)["id"]
    party = party_to_document(roll_characters())
    body = {"name": "The Salt Road", "party_document": party}
    if adventure.setting:
        body["map_adventure_id"] = source
    first = ok(referee.post("/v1/campaigns", json=body), 201)["id"]
    path = f"/v1/campaigns/{first}"
    ok(referee.post(f"{path}/adventures", json={"key": "a1", "adventure_id": source, "published": False}), 201)
    run = ok(referee.post(f"{path}/runs", json={"key": "a1", "seed": seed}), 201)["session"]["id"]
    standalone = ok(
        referee.post("/v1/sessions", json={"adventure_id": source, "party_document": party, "seed": seed}), 201
    )["id"]
    for session in (run, standalone):
        for command in commands:
            result = send(referee, session, command)
            assert result["accepted"], result["rejections"]
    ok(player.post(f"{path}/runs/1/close", json={"session_id": run}))
    promoted = ok(
        referee.post(
            f"/v1/sessions/{standalone}/campaign", json={"name": body["name"], "keep": "adventure", "key": "a1"}
        ),
        201,
    )
    assert promoted["revision"] == 0 and promoted["last_run"]["session_id"] == standalone
    assert promoted["open_run"] is None and promoted["run_count"] == 1 and not promoted["over"]

    def comparable(campaign_id: str, session_id: str) -> dict[str, Any]:
        base = f"/v1/campaigns/{campaign_id}"
        info = ok(player.get(base))
        for field in ("id", "document_id", "revision", "created_at", "updated_at"):
            info.pop(field)
        assert info["last_run"].pop("session_id") == session_id
        document = ok(referee.get(f"{base}/document"))
        document["payload"].pop("id")
        document["payload"]["runs"][0].pop("opening_digest")
        view = ok(player.get(f"{base}/view"))
        view.pop("id")
        full = ok(referee.get(f"{base}/referee-view"))
        full.pop("id")
        full["runs"][0].pop("opening_digest")
        adventures = ok(player.get(f"{base}/adventures"))
        assert adventures == ok(referee.get(f"{base}/adventures"))
        [entry] = adventures["items"]
        assert entry == {
            "key": "a1",
            "name": adventure.name,
            "adventure_id": source,
            "opened": True,
            "placed": adventure.setting is not None,
            "published": False,
        }
        return dict(info=info, document=document, view=view, full=full, adventures=adventures)

    assert comparable(first, run) == comparable(promoted["id"], standalone)
    return first, promoted["id"]


def refused_game(reason: str) -> dict[str, Any]:
    """Build a save that loads but can't become run 1."""
    party = Party(members=roll_characters())
    if reason == "in_campaign":
        campaign = Campaign.start("The Salt Road", party, id="salt")
        campaign.add_adventure(BARROW, key="barrow")
        game = campaign.open("barrow", seed=SEED)
    elif reason == "earlier_runs":
        first = GameSession.new(party, MARSH, seed=SEED, key="marsh")
        assert first.execute(LeaveAdventure()).accepted
        handoff = first.hand_off()
        second = MARSH.model_copy(update={"name": "Beyond the Marsh"})
        game = GameSession.new(handoff.party_state, second, seed=SEED, key="fen", setting_state=handoff.setting_state)
    elif reason == "inconsistent":
        game = GameSession.new(party, BARROW, seed=SEED)
    else:
        raise ValueError(reason)
    assert game.execute(LeaveAdventure()).accepted
    document = save_game(game)
    if reason == "inconsistent":
        del document["payload"]["run"]["opening"]["party_state"]["clock"]
    return document


def import_session(referee: TestClient, document: dict[str, Any]) -> dict[str, Any]:
    """Import a save and restore a session from it."""
    saved = ok(referee.post("/v1/saves/import", json=document), 201)
    return ok(referee.post(f"/v1/saves/{saved['id']}/restore"), 201)
