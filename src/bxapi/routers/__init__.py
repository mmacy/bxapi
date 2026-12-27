"""The API's routers, one module per group of endpoints.

[`create_app`][bxapi.app.create_app] mounts every router in
[`V1_ROUTERS`][bxapi.routers.V1_ROUTERS] under `/v1`, behind the API key check. To add an
endpoint, add a route to the module for its group.
"""

from fastapi import APIRouter

from bxapi.routers import (
    adventures,
    campaign_runs,
    campaign_transfers,
    campaigns,
    characters,
    dice,
    generate,
    maps,
    meta,
    replays,
    rules,
    saves,
    sessions,
    wilderness,
)

__all__ = ["V1_ROUTERS"]

V1_ROUTERS: tuple[APIRouter, ...] = (
    meta.router,
    rules.router,
    wilderness.rules_router,
    dice.router,
    generate.router,
    wilderness.generate_router,
    characters.router,
    adventures.router,
    maps.router,
    sessions.router,
    saves.router,
    replays.router,
    campaigns.router,
    campaign_runs.router,
    campaign_transfers.router,
)
"""The routers mounted under `/v1`, in the order their groups appear in the OpenAPI document."""
