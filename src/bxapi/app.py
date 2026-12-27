"""The application factory.

[`create_app`][bxapi.app.create_app] builds the FastAPI application: the database, the error
handlers, the API key check, the request body limits, the cross-origin headers, the browser
security headers, compression, conditional requests, and every router. Serve it with the `bxapi`
command, or point an ASGI server at the factory:

```sh
uvicorn bxapi.app:create_app --factory --port 8640
```

The `bxapi` command sends bxapi's log lines, like the one about API keys at startup and the one
for each request, to the same place as uvicorn's. Another ASGI server shows them only if you
configure the `bxapi` logger.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bxapi import __version__, openapi_schema
from bxapi.adventures import builtin_adventures
from bxapi.auth import AuthMiddleware, authenticate
from bxapi.caching import ConditionalGetMiddleware, HeadMiddleware
from bxapi.campaign_manager import CampaignManager
from bxapi.db import Database
from bxapi.docs_pages import install_docs_pages
from bxapi.errors import (
    content_too_large,
    install_error_handlers,
    problem_response,
    request_timeout,
    unsupported_media_type,
)
from bxapi.idempotency import REPLAYED_HEADER
from bxapi.json_body import IMPORT_MULTIPLIER, allows_import
from bxapi.rate_limit import RateLimiter
from bxapi.request_ids import REQUEST_ID_HEADER, RequestIdMiddleware, request_id_of
from bxapi.routers import V1_ROUTERS, meta
from bxapi.security_headers import SecurityHeadersMiddleware
from bxapi.session_manager import SessionManager
from bxapi.settings import Settings, SettingsError

__all__ = ["COMPRESSION_MINIMUM_BYTES", "BodyLimitMiddleware", "create_app", "require_json_body"]

COMPRESSION_MINIMUM_BYTES = 1024
"""The smallest response body, in bytes, that the server compresses for a client that accepts gzip."""

_log = logging.getLogger("bxapi")

_NO_KEYS = (
    "bxapi has no API keys, so it won't start. To require a key, set BXAPI_API_KEYS to a JSON list like "
    '\'[{"client": "my-game", "key": "<at least 16 characters>", "role": "player"}]\'. To run on your own machine '
    "with no key, where every caller is a referee for the client 'local', set BXAPI_ALLOW_ANONYMOUS=true."
)

_JSON_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})

_OPENAPI_URL = "/openapi.json"


class BodyLimitMiddleware:
    """Refuse a request whose body is larger than the server allows or arrives too slowly.

    The middleware answers a request with a `Content-Length` over the size limit before it
    reads the body. For a request with no `Content-Length`, it counts the bytes as they arrive
    and stops reading when the count passes the limit. Either way the caller gets a 413 problem
    document with the code `content_too_large`.

    The whole body must arrive within the time limit, counted from when the application starts
    to read it. A body that takes longer gets a 408 problem document with the code
    `request_timeout`. The limit doesn't cover the request's headers or an idle connection,
    which a reverse proxy in front of the server has to limit.

    Args:
        app: The ASGI application to wrap.
        max_bytes: The document limit in bytes. Referees can send four times as much on import routes.
        timeout_seconds: The most time the body may take to arrive, in seconds.
    """

    def __init__(self, app: ASGIApp, max_bytes: int, timeout_seconds: float) -> None:
        self.app = app
        self.max_bytes = max_bytes
        # The middleware runs before routing, so collect the marked routes once at startup.
        self.import_paths = {
            (method, "/v1" + route.path)
            for router in V1_ROUTERS
            for route in router.routes
            if isinstance(route, APIRoute) and allows_import(route.endpoint)
            for method in route.methods or ()
        }
        self.timeout_seconds = timeout_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request to the wrapped application, and stop reading a body that breaks a limit."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.max_bytes
        principal = scope.get("state", {}).get("principal")
        if principal is not None and principal.is_referee and (scope["method"], scope["path"]) in self.import_paths:
            limit *= IMPORT_MULTIPLIER
        too_large = content_too_large(limit)
        too_slow = request_timeout(self.timeout_seconds)
        declared = Headers(scope=scope).get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            response = problem_response(too_large.problem(), request_id=request_id_of(scope))
            await response(scope, receive, send)
            return
        received = 0
        complete = False
        deadline: float | None = None

        async def limited_receive() -> Message:
            nonlocal received, complete, deadline
            if complete:
                # After the body, the application waits here for the client to disconnect, with no time limit.
                return await receive()
            if deadline is None:
                deadline = asyncio.get_running_loop().time() + self.timeout_seconds
            try:
                async with asyncio.timeout_at(deadline):
                    message = await receive()
            except TimeoutError:
                # FastAPI re-raises an HTTPException raised while it reads the body, and turns
                # any other exception into a 400.
                raise StarletteHTTPException(status_code=too_slow.status, detail=too_slow.detail) from None
            if message["type"] != "http.request" or not message.get("more_body", False):
                complete = True
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise StarletteHTTPException(status_code=too_large.status, detail=too_large.detail)
            return message

        await self.app(scope, limited_receive, send)


async def require_json_body(request: Request) -> None:
    """Refuse a request that has a body and doesn't declare the body as JSON.

    FastAPI parses a body as JSON only when the `Content-Type` header says it's JSON. Without this
    check, a request with another content type gets a 422 about the body's type, which doesn't
    say that the header is the cause. [`create_app`][bxapi.app.create_app] makes the function a
    dependency of every route under `/v1`.

    The function accepts the media type `application/json` and any `application` type whose name
    ends in `+json`, with or without parameters like `charset`. It accepts a request with an
    empty body, whatever its content type and however the client framed it, so a `POST` whose
    body is optional needs no header. The function is `async` only to read the body, which
    Starlette keeps for the endpoint. It does no other work.

    Args:
        request: The request.

    Raises:
        ApiError: With status 415 and the code `unsupported_media_type`, if a `POST`, `PUT`, or
            `PATCH` request has a body and its `Content-Type` isn't a JSON media type.
    """
    if request.method not in _JSON_BODY_METHODS or not await request.body():
        return
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    kind, _, subtype = media_type.partition("/")
    if kind != "application" or not (subtype == "json" or subtype.endswith("+json")):
        raise unsupported_media_type()


def _log_startup(settings: Settings) -> None:
    origins = ", ".join(settings.cors_origins) or "none"
    if settings.auth_enabled:
        clients = ", ".join(sorted({entry.client for entry in settings.api_keys}))
        _log.info(
            "bxapi requires an API key. Keys: %d. Clients: %s. CORS origins: %s.",
            len(settings.api_keys),
            clients,
            origins,
        )
    else:
        _log.warning(
            "bxapi asks for no API key, because BXAPI_API_KEYS is empty and BXAPI_ALLOW_ANONYMOUS is set. Every "
            "caller is a referee for the client 'local'. Keys: 0. CORS origins: %s.",
            origins,
        )


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    _log_startup(app.state.settings)
    yield
    app.state.db.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the bxapi application.

    Call it once per process. A test builds a separate application for each test, with settings
    that point at a temporary database.

    Every route under `/v1` requires a valid API key. `GET /health`, and the documentation at
    `/docs`, `/redoc`, and `/openapi.json`, need none. A server with no API keys starts only
    when [`allow_anonymous`][bxapi.settings.Settings.allow_anonymous] is set. It then asks for no
    key, and answers a request under `/v1` only when the request's `Host` header is `localhost`,
    `127.0.0.1`, or `[::1]`.

    The function loads the adventures that come with the server, so if an adventure file is
    broken, the server stops before it serves a request. It opens the database in the settings and puts
    it at `app.state.db`, and puts the
    [`SessionManager`][bxapi.session_manager.SessionManager] that runs the sessions at
    `app.state.sessions` and the [`CampaignManager`][bxapi.campaign_manager.CampaignManager] at
    `app.state.campaigns`. It opens the database here rather than at startup, so a test client that
    never runs the application's startup can still use it. When the server starts the
    application, the application logs one line about its API keys and CORS origins, as a warning
    when it asks for no key. When the server shuts the application down, the application closes
    the database.

    Args:
        settings: The settings to run with. When it's `None`, the function reads them from the
            `BXAPI_` environment variables.

    Returns:
        The application, ready to serve.

    Raises:
        SettingsError: If the settings have no API keys and don't set `allow_anonymous`.
        DatabaseOpenError: If the database file can't be opened or has another table layout.
        osrlib.errors.ContentValidationError: If an adventure that comes with the server isn't
            valid for the installed osrlib.

    Examples:
        ```python
        from fastapi.testclient import TestClient

        from bxapi.app import create_app
        from bxapi.settings import Settings

        client = TestClient(create_app(Settings(database=":memory:", allow_anonymous=True)))
        assert client.get("/health").json() == {"status": "ok"}
        ```
    """
    settings = settings if settings is not None else Settings()
    if not settings.auth_enabled and not settings.allow_anonymous:
        raise SettingsError(_NO_KEYS)
    builtin_adventures()
    app = FastAPI(
        title="bxapi",
        version=__version__,
        description=openapi_schema.DESCRIPTION,
        openapi_tags=openapi_schema.TAGS,
        license_info={"name": "MIT", "identifier": "MIT"},
        lifespan=_lifespan,
        generate_unique_id_function=openapi_schema.operation_id,
        # A path with a trailing slash is a 404, not a redirect to a path that may not exist either.
        redirect_slashes=False,
        # install_docs_pages adds the two documentation pages in place of FastAPI's.
        docs_url=None,
        redoc_url=None,
        openapi_url=_OPENAPI_URL if settings.docs_enabled else None,
    )
    if settings.docs_enabled:
        install_docs_pages(app, openapi_url=_OPENAPI_URL)
    openapi_schema.install_openapi(app)
    app.state.settings = settings
    app.state.db = Database(settings.database, max_client_bytes=settings.max_client_bytes)
    app.state.sessions = SessionManager(app.state.db, cache_size=settings.session_cache_size)
    app.state.campaigns = CampaignManager(app.state.db, app.state.sessions, max_document_bytes=settings.max_body_bytes)
    install_error_handlers(app)
    # Each middleware added wraps the ones before it. A request gets its id first, and every
    # response gets the browser security headers. A HEAD request becomes a GET, and the response
    # loses its body last, after compression. Then the request passes the CORS headers, the
    # conditional check, the API key check, and the body limits, so the server reads no body from
    # a caller without a key.
    app.add_middleware(
        BodyLimitMiddleware, max_bytes=settings.max_body_bytes, timeout_seconds=settings.body_timeout_seconds
    )
    app.add_middleware(AuthMiddleware, settings=settings, limiter=RateLimiter(settings.rate_limit_per_minute))
    app.add_middleware(ConditionalGetMiddleware, vary="Accept-Encoding")
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["WWW-Authenticate", "Retry-After", "ETag", "Link", REPLAYED_HEADER, REQUEST_ID_HEADER],
        )
    app.add_middleware(GZipMiddleware, minimum_size=COMPRESSION_MINIMUM_BYTES, compresslevel=6)
    app.add_middleware(HeadMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestIdMiddleware)
    app.include_router(meta.health_router)
    v1 = APIRouter(
        prefix="/v1",
        dependencies=[Depends(authenticate), Depends(require_json_body)],
        responses=openapi_schema.SHARED_ERRORS,
    )
    for router in V1_ROUTERS:
        v1.include_router(router)
    app.include_router(v1)
    return app
