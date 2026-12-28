"""The models that describe a campaign, and the functions that build them.

A *campaign* takes one party through several adventures. A *run* is one game of one of them, played as a session. A
row of the `campaigns` table has three JSON columns that this module defines:

- `document` is osrlib's campaign document. Only a referee may read it.
- `links` is what osrlib's document has no place for, as
  [`CampaignLinks`][bxapi.campaign_models.CampaignLinks].
- `info` is what every caller may read, from [`public_info`][bxapi.campaign_models.public_info].

[`CampaignManager`][bxapi.campaign_manager.CampaignManager] writes all three in one transaction, so they always describe
the same state. A router gets a [`CampaignInfo`][bxapi.campaign_models.CampaignInfo] or a
[`CampaignAdventureInfo`][bxapi.campaign_models.CampaignAdventureInfo] from the manager and never builds one.

The module also has what the campaign routers share: the type of an adventure's key, the campaign id in a path, the
fields that both ways to start a campaign take, and the OpenAPI entries of the errors that most operations return.
"""

from typing import Annotated, Literal

from fastapi import Path
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.campaign import Campaign, CampaignAdventure, CampaignRun
from pydantic import BaseModel, Field, model_validator

from bxapi.db import CampaignRow, JsonObject
from bxapi.models import ApiModel, NameText, RequestModel

__all__ = [
    "CAMPAIGN_BUSY",
    "CAMPAIGN_NAME_MAX_LENGTH",
    "CAMPAIGN_NOT_FOUND",
    "CAMPAIGN_UNREADABLE",
    "AdventureKey",
    "AdventureLink",
    "CampaignAdventureInfo",
    "CampaignId",
    "CampaignInfo",
    "CampaignLinks",
    "CampaignMapInfo",
    "CampaignRunInfo",
    "NewCampaignRequest",
    "RunLink",
    "campaign_adventure_info",
    "campaign_info",
    "public_info",
]

CAMPAIGN_NAME_MAX_LENGTH = 200
"""The longest name of a campaign, in characters, which is osrlib's own limit."""

CAMPAIGN_NOT_FOUND = "`not_found`: Your client has no campaign with this id. `GET /v1/campaigns` lists your campaigns."
"""The OpenAPI entry for the 404 of a campaign that the caller's client doesn't have."""

CAMPAIGN_BUSY = (
    "`campaign_busy`: The request waited more than 5 seconds for another request on the campaign, or another server "
    "process changed the campaign first. The request had no effect. Send it again."
)
"""The OpenAPI entry for 409 `campaign_busy`, which every operation that changes a campaign can return."""

CAMPAIGN_UNREADABLE = (
    "`campaign_unreadable`: The server's osrlib can't load the campaign's stored state, for example because a server "
    "running another osrlib version wrote it. Report the campaign's id and `request_id` to the server's operator."
)
"""The OpenAPI entry for 500 `campaign_unreadable`, which every operation that loads a stored campaign can return."""

CampaignId = Annotated[
    str,
    Path(
        description="Campaign `id` (`cmp_` followed by 22 characters), from `POST /v1/campaigns`, "
        "`POST /v1/campaigns/import`, `POST /v1/sessions/{session_id}/campaign`, or `GET /v1/campaigns`."
    ),
]
"""The type of the `campaign_id` path parameter."""

AdventureKey = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")]
"""The type of an adventure's `key` in a request body: 1 to 40 lowercase ASCII letters, digits, hyphens, or underscores,
starting with a letter or a digit.

osrlib refuses another key with a `ValueError` that it also raises for a key in use, so a request model has to check the
format first."""

RunOutcome = Literal["won", "left", "fallen", "abandoned"]
"""How a run ended."""


# What the server stores beside a campaign document


class AdventureLink(BaseModel):
    """What the server records about an adventure of a campaign, beside osrlib's document."""

    adventure_id: str | None = None
    """The source adventure's id, copied from the session on promotion. `None` after a campaign import
    or when the session came from an imported save."""
    published: bool = False
    """Whether a player may list and open the adventure before anyone has opened it."""


class RunLink(BaseModel):
    """The sessions of one run that the server knows of."""

    opened_by: str | None = None
    """The id of the session the server created for this run. `None` on promotion or import."""
    closed_by: str | None = None
    """The session that closed the run, including a session you promoted as run 1. `None` if the run
    is open, you abandoned it, or you imported it after it closed."""
    closed_revision: int | None = None
    """The revision of that session when it closed the run."""


class CampaignLinks(BaseModel):
    """The `links` column of a campaign: what osrlib's document has no place for."""

    adventures: dict[str, AdventureLink] = {}
    """An entry for each adventure, by its key."""
    runs: dict[int, RunLink] = {}
    """An entry for each run that the server opened or closed, by its number."""

    def run(self, number: int) -> RunLink:
        """Return what the server knows of a run, which is nothing for one that ended before an import."""
        return self.runs.get(number, RunLink())


# What the API returns


class CampaignMapInfo(ApiModel):
    """The map that all of a campaign's adventures share."""

    name: str
    """The map's display name."""
    width: int
    """How many columns of hexes the map has."""
    height: int
    """How many rows of hexes the map has."""


class CampaignRunInfo(ApiModel):
    """One run of a campaign: one game of one of its adventures, played as a session."""

    number: int
    """The run's number in the campaign, starting at 1. Pass it as `run` in the paths under
    `/v1/campaigns/{campaign_id}/runs`, and as `campaign_run` to `GET /v1/saves` to find the saves of this run."""
    key: str
    """The adventure's key within the campaign."""
    outcome: RunOutcome | None
    """How the run ended, or `null` while it's open.

    - `won`: The party won the adventure.
    - `left`: The party left the adventure without winning it.
    - `fallen`: The party fell. The campaign goes on if `over` is `false`.
    - `abandoned`: The party returned to its state before the run.
    """
    session_id: str | None
    """`open_run.session_id` identifies the session this server created when it opened the run. Restoring or
    attaching a session doesn't change it. `last_run.session_id` identifies the session that closed the run.
    When you keep an adventure on promotion, the promoted session closes run 1.
    Each is `null` if the corresponding operation happened before import. An abandoned run also has `null`.
    You can delete a session without changing either id. Filter `GET /v1/sessions` by `campaign_id` and
    `campaign_run` to find the run's remaining sessions."""


class CampaignInfo(ApiModel):
    """Metadata for a campaign, without anything that only a referee may read.

    `GET /v1/campaigns/{campaign_id}/view` returns the party.
    """

    id: str
    """Campaign identifier (`cmp_` followed by 22 characters). The server never uses it for another campaign."""
    document_id: str
    """The `id` inside the campaign document, which is also the `id` in both campaign views. It equals `id` for a
    campaign that started on this server. An imported campaign keeps the value from its document, so two campaigns can
    have the same `document_id`. Pass `id` to the API, never `document_id`."""
    name: str
    """Display name of the campaign."""
    revision: int
    """How many times the campaign has changed, starting at 0. Send it as `expected_revision` to have a change refused
    if another request changed the campaign first."""
    ruleset: Ruleset
    """The optional rules that each new run plays under, as osrlib's `Ruleset`. A run's session keeps the rules it
    started with."""
    setting: CampaignMapInfo | None
    """The map that the campaign's adventures share, or `null` for a campaign without one. A campaign's map is fixed
    when the campaign starts."""
    open_run: CampaignRunInfo | None
    """The run that's being played, or `null` between games. While a run is open, its session has the party, and the
    campaign has the party as it was before the run."""
    last_run: CampaignRunInfo | None
    """The run that ended most recently, or `null` if none has."""
    run_count: int
    """How many runs were opened, including the open one and abandoned ones."""
    over: bool
    """Whether the campaign has ended because the party fell and nobody could go on. A campaign that's over opens no
    more runs. You can still read it."""
    created_at: str
    """UTC timestamp when the server stored the campaign, in RFC 3339 format such as `"2026-11-20T22:01:05Z"`."""
    updated_at: str
    """UTC timestamp of the campaign's last change, or `created_at` when `revision` is 0. Commands in the session of the
    open run don't change it."""


class CampaignAdventureInfo(ApiModel):
    """One adventure of a campaign, as the caller may see it."""

    key: str
    """The adventure's key, which is unique in the campaign. Pass it as `key` to
    `POST /v1/campaigns/{campaign_id}/runs`."""
    name: str
    """Adventure title."""
    adventure_id: str | None
    """The `id` of the stored or built-in adventure that the entry was added from, or `null` in an imported campaign.
    A promotion copies the session's `adventure_id`, which is `null` for a session from an imported save.
    Deleting the stored adventure doesn't change the campaign."""
    placed: bool
    """Whether the adventure has a place on the campaign's map. Always `false` in a campaign without a map, where an
    adventure needs none. In a campaign with a map, a referee has to place an adventure before anyone can open it."""
    opened: bool
    """Whether anyone has opened this adventure. Even an abandoned run fixes the placement."""
    published: bool
    """Whether players can list and open this adventure before its first run. Once someone opens it, players
    can return even if you set `published` to `false`. This flag affects only the campaign. Players can still
    find the stored adventure in `GET /v1/adventures` and play it in a standalone session."""


class NewCampaignRequest(RequestModel):
    """The name and map options you can supply when you create a campaign or promote a session."""

    name: NameText = Field(min_length=1, max_length=CAMPAIGN_NAME_MAX_LENGTH)
    """Display name of the campaign, 1 to 200 characters without control characters such as tabs or newlines."""
    setting_id: str | None = Field(default=None, min_length=1, max_length=128)
    """Referee only. The `id` of a stored map from `POST /v1/settings` for the campaign's adventures to share. Send
    this, `map_adventure_id`, or neither. Without a map, each adventure has a town of its own. A campaign's map can't
    change later."""
    map_adventure_id: str | None = Field(default=None, min_length=1, max_length=128)
    """Referee only. The `id` of an adventure that includes a map, to use that map for the campaign. It doesn't add the
    adventure to the campaign. Send this, `setting_id`, or neither."""

    @model_validator(mode="after")
    def _one_map(self) -> NewCampaignRequest:
        if self.setting_id is not None and self.map_adventure_id is not None:
            raise ValueError("send at most one of setting_id and map_adventure_id")
        return self


# Building them


def _run_info(run: CampaignRun, session_id: str | None) -> CampaignRunInfo:
    return CampaignRunInfo(number=run.number, key=run.key, outcome=run.outcome, session_id=session_id)


def public_info(campaign: Campaign, links: CampaignLinks) -> JsonObject:
    """Return the `info` column of a campaign: the public fields that aren't columns of their own.

    [`CampaignManager`][bxapi.campaign_manager.CampaignManager] stores the result with each change, so a list of
    campaigns loads no document.

    Args:
        campaign: The campaign.
        links: What the server knows of its runs.

    Returns:
        The fields of [`CampaignInfo`][bxapi.campaign_models.CampaignInfo] from `ruleset` to `over`, as JSON.
    """
    opened = campaign.open_run
    ended = next((run for run in reversed(campaign.runs) if run.outcome is not None), None)
    setting = None
    if campaign.setting is not None:
        region = campaign.setting.region
        setting = CampaignMapInfo(name=campaign.setting.name, width=region.width, height=region.height)
    open_run = None if opened is None else _run_info(opened, links.run(opened.number).opened_by)
    last_run = None if ended is None else _run_info(ended, links.run(ended.number).closed_by)
    return {
        "ruleset": campaign.ruleset.model_dump(mode="json"),
        "setting": None if setting is None else setting.model_dump(mode="json"),
        "open_run": None if open_run is None else open_run.model_dump(mode="json"),
        "last_run": None if last_run is None else last_run.model_dump(mode="json"),
        "run_count": len(campaign.runs),
        "over": campaign.over,
    }


def campaign_info(row: CampaignRow) -> CampaignInfo:
    """Return the campaign info for a row of the `campaigns` table.

    Args:
        row: The campaign's row.

    Returns:
        The info, which any role may read.
    """
    return CampaignInfo(
        id=row.id,
        document_id=row.osrlib_id,
        name=row.name,
        revision=row.revision,
        created_at=row.created_at,
        updated_at=row.updated_at,
        **row.info,
    )


def campaign_adventure_info(
    campaign: Campaign, entry: CampaignAdventure, links: CampaignLinks
) -> CampaignAdventureInfo:
    """Return the info for one adventure of a campaign.

    Args:
        campaign: The campaign.
        entry: The adventure's entry in `campaign.adventures`.
        links: What the server records about the campaign's adventures.

    Returns:
        The info. The caller decides whether a player may see it.
    """
    link = links.adventures.get(entry.key, AdventureLink())
    return CampaignAdventureInfo(
        key=entry.key,
        name=entry.adventure.name,
        adventure_id=link.adventure_id,
        placed=entry.placement is not None,
        opened=any(run.key == entry.key for run in campaign.runs),
        published=link.published,
    )
