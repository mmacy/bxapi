"""The health check, and the endpoint that reports the server's versions and the caller."""

from fastapi import APIRouter, Request
from osrlib.versioning import SCHEMA_VERSION, engine_version

from bxapi import __version__
from bxapi.auth import CurrentPrincipal
from bxapi.models import ApiModel
from bxapi.session_manager import MAX_PARTY_SIZE
from bxapi.settings import Role

__all__ = ["Health", "Meta", "Storage", "health_router", "router"]

health_router = APIRouter(tags=["meta"])
router = APIRouter(tags=["meta"])


class Health(ApiModel):
    """Liveness response body returned by `GET /health`."""

    status: str = "ok"
    """Always `"ok"`."""


class Storage(ApiModel):
    """Stored document byte usage and quota for your client application.

    Counts the stored JSON bytes of your client's ability rolls, characters, adventures, settings,
    sessions, saves, campaigns, and 24-hour idempotency replay responses.
    """

    used_bytes: int
    """Bytes currently stored for your client. Deleting a stored document frees its bytes."""
    max_bytes: int | None
    """Maximum bytes the server stores for one client (`BXAPI_MAX_CLIENT_BYTES`, 1,073,741,824 by
    default), or `null` when storage quotas are disabled. When `used_bytes` reaches `max_bytes`,
    requests that store new documents fail with 507 `storage_full`."""


class Meta(ApiModel):
    """Server versions, authentication mode, caller identity, party size limit, and client storage usage."""

    api_version: str
    """Installed bxapi version string, such as `"0.1.0"`."""
    engine_version: str
    """Installed osrlib rules engine version string, such as `"2.9.0"`."""
    schema_version: int
    """Highest document schema version this server supports. You get 409 `version_unsupported` when you send
    a newer document or use a stored adventure, character, or setting with a newer schema version.
    Validation and placement checks report the code with 200 and `valid: false`. Restoring or replaying
    a newer stored save, or loading a newer stored session, gets 500 `session_unreadable`."""
    auth_enabled: bool
    """Whether the server requires a bearer API key under `/v1`."""
    client: str
    """Client application name bound to your API key, or `"local"` when `auth_enabled` is `false`."""
    role: Role
    """Role granted to your API key (`"player"` or `"referee"`)."""
    max_party_size: int
    """Maximum size of a new party or a `carry_on` selection. A party with a history can already exceed
    this limit. Count all ids in `marching_order`, including dead members and companions, and any pending
    joins. At or above the limit, commands that add members get 422 `party_invalid`. The rejections in
    osrlib's views don't include this server limit."""
    storage: Storage
    """Current document storage usage and quota for `client`."""


@health_router.get("/health", summary="Check that the server is up", response_description='`{"status": "ok"}`.')
def get_health() -> Health:
    """Return `{"status": "ok"}` while the HTTP server is accepting requests.

    Requires no API key, touches no database tables, and has no rate limit, so load balancers
    and container health probes can poll it frequently. Does not verify database connectivity or API
    keys. To verify an API key and inspect server versions, call `GET /v1/meta`.
    """
    return Health()


@router.get(
    "/meta",
    summary="Get the server's versions and the caller's role",
    response_description="Server versions, authentication mode, the caller, the party size limit, and storage usage.",
)
def get_meta(request: Request, principal: CurrentPrincipal) -> Meta:
    """Verify your API key and return the server's versions, your client and role, and your storage usage.

    Call this operation at application startup. A 200 response confirms that your bearer token is
    valid, and `role` indicates whether your key can call referee-only operations (`"referee"`) or
    player operations (`"player"`). Before you send an osrlib document, compare its `schema_version`
    with the server's. For a newer schema version, the response depends on the operation.

    - **409 `version_unsupported`.** This applies when you upload an adventure or setting, import a character,
      save, or campaign, or supply a party document or party state. It also applies when you use stored content
      to read or rename a character, parse or review an adventure, generate a party, start a session or campaign,
      add a session member, add a campaign adventure, or choose a map on promotion. Use a compatible document
      or ask the operator to upgrade the server.
    - **200 with `valid: false`.** Adventure validation, setting validation, and placement checks report
      `version_unsupported` in `code`. Check `valid` before you use the document or placement.
    - **500 `session_unreadable`.** `POST /v1/saves/{save_id}/restore` and `POST /v1/saves/{save_id}/replay`
      return this code when the server can't load a stored save. Requests that load a stored session can
      fail the same way. For a stored campaign, the code is `campaign_unreadable`. Report the resource id
      and `request_id` to the operator.

    Keep `max_party_size` to limit how many characters a player picks for a new session, and to turn off
    `offer_retainer` and other ways to add a member while a session's party is full.

    Inspect `storage.used_bytes` and `storage.max_bytes` to monitor your client's document quota
    before hitting 507 `storage_full` or to confirm space reclaimed after deleting resources.
    """
    return Meta(
        api_version=__version__,
        engine_version=engine_version(),
        schema_version=SCHEMA_VERSION,
        auth_enabled=request.app.state.settings.auth_enabled,
        client=principal.client,
        role=principal.role,
        max_party_size=MAX_PARTY_SIZE,
        storage=Storage(
            used_bytes=request.app.state.db.get_usage(principal.client),
            max_bytes=request.app.state.settings.max_client_bytes or None,
        ),
    )
