"""The request and response examples in the OpenAPI document.

`openapi_examples.json` in this package lists example exchanges with the server, in the order a
client makes them. Each one has a request, written as a template that can refer to the responses
of earlier exchanges, and the request and response that a server returned for it.
[`add_examples`][bxapi.openapi_examples.add_examples] copies the recorded requests and responses
into the document.

Some errors read the same on every operation, like 401 `unauthorized`, or can't be caused by a
request alone, like 503 `database_busy`. [`shared_problems`][bxapi.openapi_examples.shared_problems]
lists one example of each, built by the function the server calls to report the error.
`add_examples` shows it on each operation that lists the error's code and has no recorded example
of it.

`tests/test_openapi_examples.py` sends every request to a new server and fails when a response
differs from the recorded one, so an example can't go stale. To add or change an example, edit
its template in the file and record the responses again:

```sh
uv run python -m tests.test_openapi_examples
```
"""

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

from fastapi.routing import APIRoute
from osrlib.core.validation import Rejection
from osrlib.versioning import SCHEMA_VERSION

from bxapi.auth import misdirected_request, unauthorized
from bxapi.db import BUSY_TIMEOUT_SECONDS
from bxapi.errors import (
    ApiError,
    PayloadValidationError,
    Problem,
    campaign_busy,
    campaign_conflict,
    campaign_unreadable,
    content_invalid,
    content_too_large,
    database_busy,
    internal_error,
    invalid,
    replay_busy,
    replay_too_long,
    replay_unavailable,
    request_timeout,
    storage_full,
    unsupported_media_type,
    validation_error,
)
from bxapi.idempotency import key_in_progress, key_interrupted, key_reused
from bxapi.json_body import IMPORT_MULTIPLIER, SMALL_BODY_BYTES, allows_import, body_limit
from bxapi.rate_limit import rate_limited
from bxapi.routers import V1_ROUTERS
from bxapi.session_manager import LOCK_TIMEOUT_SECONDS, session_busy, session_unreadable
from bxapi.settings import Settings

__all__ = [
    "EXAMPLES_FILE",
    "EXAMPLE_REQUEST_ID",
    "SharedProblem",
    "add_examples",
    "error_codes",
    "load_examples",
    "shared_problems",
    "trim",
    "trim_note",
]

EXAMPLES_FILE = "openapi_examples.json"
"""The name of the file in the `bxapi` package that lists the examples."""

EXAMPLE_REQUEST_ID = "req_Zk3uY0mWq1x8Jr5cTt2aLw"
"""The `request_id` in each example from [`shared_problems`][bxapi.openapi_examples.shared_problems]."""


@cache
def load_examples() -> tuple[dict[str, Any], ...]:
    """Return the example exchanges, in the order a client makes them.

    Returns:
        One dict for each exchange, as the file lists it.
    """
    text = resources.files("bxapi").joinpath(EXAMPLES_FILE).read_text(encoding="utf-8")
    return tuple(json.loads(text))


@dataclass(frozen=True)
class SharedProblem:
    """An example of an error response that the OpenAPI document shows on more than one operation."""

    name: str
    """The example's name in the document, like `unauthorized`."""
    summary: str
    """A short title for the example."""
    description: str
    """When the server sends the response, as Markdown."""
    problem: Problem
    """The problem document the server sends."""
    operations: frozenset[str] = frozenset()
    """The `operationId` of each operation to show the example on. When it's empty, the example
    goes on every operation that lists its code, except an operation that another shared example
    of the same code lists."""


@cache
def shared_problems() -> tuple[SharedProblem, ...]:
    """Return the examples of the errors that the recorded exchanges don't cover.

    Each example's problem document comes from the function that the server calls to build that
    error, with the default settings where the detail states a limit. Its `request_id` is
    [`EXAMPLE_REQUEST_ID`][bxapi.openapi_examples.EXAMPLE_REQUEST_ID].

    Returns:
        Shared problem examples covering every error code, with operation-specific variants for
        65,536-byte body limits, query-parameter validation errors, and unreadable save documents.

    Examples:
        ```python
        from bxapi.openapi_examples import shared_problems

        names = [example.name for example in shared_problems()]
        assert "unauthorized" in names
        ```
    """
    max_bytes: int = Settings.model_fields["max_body_bytes"].default
    timeout_seconds: float = Settings.model_fields["body_timeout_seconds"].default
    per_minute: int = Settings.model_fields["rate_limit_per_minute"].default
    max_client_bytes: int = Settings.model_fields["max_client_bytes"].default
    max_replay_commands: int = Settings.model_fields["max_replay_commands"].default
    missing = {"type": "missing", "loc": ("body", "expression"), "msg": "Field required"}
    bad_limit = {
        "type": "greater_than_equal",
        "loc": ("query", "limit"),
        "msg": "Input should be greater than or equal to 1",
    }
    small_body_operations = tuple(
        route.name
        for router in V1_ROUTERS
        for route in router.routes
        if isinstance(route, APIRoute) and body_limit(route.endpoint) is not None
    )
    get_operations = tuple(
        route.name
        for router in V1_ROUTERS
        for route in router.routes
        if isinstance(route, APIRoute) and "GET" in (route.methods or ())
    )

    def shared(name: str, summary: str, description: str, error: ApiError, *operations: str) -> SharedProblem:
        problem = error.problem().model_copy(update={"request_id": EXAMPLE_REQUEST_ID})
        return SharedProblem(name, summary, description, problem, frozenset(operations))

    return (
        shared(
            "unauthorized",
            "Send no API key",
            "The response to a request under `/v1` with no API key, or with an unknown API key.",
            unauthorized(),
        ),
        shared(
            "misdirected_request",
            "Call an anonymous server by another host name",
            "The response to a request under `/v1` whose `Host` header isn't `localhost`, `127.0.0.1`, or `[::1]` "
            "when the server runs without API keys.",
            misdirected_request(),
        ),
        shared(
            "rate_limited",
            "Exceed the request rate limit",
            f"The response when a client exceeds {per_minute} requests per minute, the server's default limit.",
            rate_limited(per_minute, 1),
        ),
        shared(
            "bad_request",
            "Send a body that isn't UTF-8",
            "The response to a request body the server can't decode.",
            # FastAPI raises this error itself, and the server's handler only converts it.
            ApiError(400, "bad_request", "There was an error parsing the body"),
        ),
        shared(
            "request_timeout",
            "Send a body too slowly",
            f"The response when a request body takes more than {timeout_seconds:g} seconds to arrive, the server's "
            "default limit.",
            request_timeout(timeout_seconds),
        ),
        shared(
            "small_body_too_large",
            "Send a body over 65,536 bytes",
            f"The response to a body larger than {SMALL_BODY_BYTES:,} bytes on an operation that takes no document.",
            content_too_large(SMALL_BODY_BYTES, for_document=False),
            *small_body_operations,
        ),
        shared(
            "import_too_large",
            "Send an import larger than the referee limit",
            "A referee can send four times the ordinary document limit. A player gets the ordinary limit.",
            content_too_large(IMPORT_MULTIPLIER * max_bytes),
            *(
                route.name
                for router in V1_ROUTERS
                for route in router.routes
                if isinstance(route, APIRoute) and allows_import(route.endpoint)
            ),
        ),
        shared(
            "content_too_large",
            "Send a document body over the limit",
            f"The response to a document body larger than {max_bytes:,} bytes, the server's default "
            "`BXAPI_MAX_BODY_BYTES` limit.",
            content_too_large(max_bytes),
        ),
        shared(
            "unsupported_media_type",
            "Send a body without a JSON Content-Type",
            "The response to a request with a non-empty body and `Content-Type: text/plain`.",
            unsupported_media_type(),
        ),
        shared(
            "query_validation_error",
            "Pass an out-of-range query parameter",
            "The response to `?limit=0`. Each entry in `errors` locates one invalid parameter via `loc`.",
            validation_error([bad_limit]),
            *get_operations,
        ),
        shared(
            "validation_error",
            "Leave out a required field",
            "The response to `POST /v1/dice/roll` with `{}`. Each entry in `errors` locates one invalid field via "
            "`loc`.",
            validation_error([missing]),
        ),
        shared(
            "idempotency_key_in_progress",
            "Retry while the first request is still running",
            "The response to a duplicate `Idempotency-Key` while the initial request is still executing.",
            key_in_progress(),
        ),
        shared(
            "idempotency_key_interrupted",
            "Retry a request interrupted by a server failure",
            "The response when the initial request for this `Idempotency-Key` failed or stopped without recording an "
            "outcome.",
            key_interrupted(),
        ),
        shared(
            "idempotency_key_reused",
            "Reuse an idempotency key with a different request",
            "The response when your client sends an `Idempotency-Key` already bound to a different request body, "
            "path, query, method, or role.",
            key_reused(),
        ),
        shared(
            "session_busy",
            "Wait too long for the session lock",
            f"The response when another request holds the session lock for more than {LOCK_TIMEOUT_SECONDS:g} "
            "seconds. `revision` reports the session's current revision.",
            session_busy(3, waited_seconds=LOCK_TIMEOUT_SECONDS),
        ),
        shared(
            "internal_error",
            "Hit an unexpected server error",
            "The response when an unhandled exception occurs. Report `request_id` to the server's operator.",
            internal_error(),
        ),
        shared(
            "session_unreadable",
            "Load a session osrlib can't read",
            "The server's osrlib can't load the session or refuses its embedded adventure.",
            session_unreadable("session"),
        ),
        shared(
            "save_unreadable",
            "Load a save osrlib can't read",
            "The response when the server's osrlib can't load the save's stored document.",
            session_unreadable("save"),
            "restore_save",
            "replay_save",
        ),
        shared(
            "replay_unavailable",
            "Replay a game from before osrlib 3",
            "The response for a save that doesn't record the state its game started from.",
            replay_unavailable(),
        ),
        shared(
            "replay_too_long",
            "Replay a save with too many commands",
            f"The response when the save's log has more than {max_replay_commands:,} commands, the server's default "
            "`BXAPI_MAX_REPLAY_COMMANDS` limit.",
            replay_too_long("commands", max_replay_commands + 480, max_replay_commands),
        ),
        shared(
            "replay_busy",
            "Replay a save while another replay runs",
            "The response when the server is already replaying a save.",
            replay_busy(),
        ),
        shared(
            "stored_character_newer_schema",
            "Use a stored character with an unsupported schema version",
            "The stored character's schema version exceeds the version in `GET /v1/meta`.",
            ApiError(
                409,
                "version_unsupported",
                f"document schema_version {SCHEMA_VERSION + 1} is newer than the supported {SCHEMA_VERSION}",
            ),
            "add_session_member",
            "get_character",
            "rename_character",
        ),
        shared(
            "stored_character_invalid",
            "Read a character the server's osrlib refuses",
            "The response when the server's osrlib refuses a stored character that an older osrlib version accepted. "
            "`detail` is osrlib's reason.",
            # The server's handler for osrlib's ContentValidationError sends its message as the detail.
            ApiError(
                422,
                "content_invalid",
                "character document payload failed validation: 1 validation error for Character\ncustom_class\n  "
                "Value error, a class can have at most one divine_magic or arcane_magic ability, got "
                "['arcane_magic', 'divine_magic']",
            ),
            "get_character",
            "rename_character",
            "generate_party",
            "add_session_member",
        ),
        shared(
            "stored_adventure_invalid",
            "Read an adventure the server's osrlib refuses",
            "A referee sees osrlib's reason in `detail` and its location in `errors`. A player reviewing the "
            "adventure gets a fixed message without field errors.",
            content_invalid(
                PayloadValidationError(
                    f"The document isn't a valid adventure. monsters.0: {_REFUSED_MONSTER}",
                    [{"type": "value_error", "loc": ("monsters", 0), "msg": _REFUSED_MONSTER}],
                )
            ),
            "get_parsed_adventure",
            "review_adventure",
        ),
        shared(
            "campaign_busy",
            "Wait too long for another request on the campaign",
            f"The response when another request uses the campaign for more than {LOCK_TIMEOUT_SECONDS:g} seconds, or "
            "another server process changes the campaign first.",
            campaign_busy(),
        ),
        shared(
            "campaign_unreadable",
            "Load a campaign osrlib can't read",
            "The response when the server's osrlib can't load the campaign's stored document.",
            campaign_unreadable(),
        ),
        shared(
            "campaign_state_invalid",
            "Open a run that osrlib can't read back",
            "The response when the server's osrlib can't load the campaign or the session that the open would store.",
            campaign_conflict("state_invalid"),
            "open_campaign_run",
        ),
        shared(
            "campaign_adventure_of_newer_schema_version",
            "Use a stored adventure with a newer schema version",
            "The response when the stored adventure's schema version is newer than the server supports.",
            ApiError(
                409,
                "version_unsupported",
                f"document schema_version {SCHEMA_VERSION + 1} is newer than the supported {SCHEMA_VERSION}",
            ),
            "add_campaign_adventure",
            "get_parsed_adventure",
            "review_adventure",
            "generate_party",
        ),
        shared(
            "promote_newer_map",
            'Choose a map with a newer schema version for `keep: "party"`',
            "The stored setting or adventure uses a schema version the server can't read.",
            ApiError(
                409, "version_unsupported", f"document schema_version 999 is newer than the supported {SCHEMA_VERSION}"
            ),
            "promote_session",
        ),
        shared(
            "promote_invalid_party",
            'Send `keep: "party"` with invalid party data',
            "A referee sees osrlib's reason when the stored party can't start a campaign.",
            invalid(
                "party_invalid",
                "the marching day began after the current round",
                rejections=[Rejection(code="session.start.party_invalid")],
            ),
            "promote_session",
        ),
        shared(
            "storage_full",
            "Exceed the client storage quota",
            f"The response when your client already stores at least {max_client_bytes:,} bytes, the server's default "
            "`BXAPI_MAX_CLIENT_BYTES` limit.",
            storage_full(max_client_bytes + 20_480, max_client_bytes),
        ),
        shared(
            "database_busy",
            "Wait too long for the SQLite write lock",
            f"The response when the server waits {BUSY_TIMEOUT_SECONDS:g} seconds for the database write lock while "
            "other processes write.",
            database_busy(),
        ),
    )


# osrlib's reason for refusing a bundled monster whose two armour classes disagree, which osrlib 2.16.0 started to
# refuse.
_REFUSED_MONSTER = (
    "Value error, barrow_goblin: ac 6 and ac_ascending 14 disagree: ac 6 is ac_ascending 13, because the two add up "
    "to 19"
)

_LISTED_CODE = re.compile(r"^- `([a-z_]+)`", re.MULTILINE)


def error_codes(response: dict[str, Any]) -> list[str]:
    """Return the error codes that an error response in the OpenAPI document lists.

    Args:
        response: A response object from the document, with the description that
            [`problem_responses`][bxapi.errors.problem_responses] writes.

    Returns:
        The codes, in the order the description lists them.

    Examples:
        ```python
        from bxapi.errors import problem_responses
        from bxapi.openapi_examples import error_codes

        response = problem_responses({404: ["`not_found`: No session has that id."]})[404]
        assert error_codes(response) == ["not_found"]
        ```
    """
    return _LISTED_CODE.findall(response.get("description", ""))


def _shared_example(code: str, operation_id: str) -> SharedProblem | None:
    matches = [example for example in shared_problems() if example.problem.code == code]
    specific = [example for example in matches if operation_id in example.operations]
    general = [example for example in matches if not example.operations]
    return next(iter(specific + general), None)


def _add_shared_examples(operation_id: str, operation: dict[str, Any]) -> None:
    for status, response in operation["responses"].items():
        if not status.startswith(("4", "5")) or "content" not in response:
            continue
        media = next(iter(response["content"].values()))
        shown = {example["value"].get("code") for example in media.get("examples", {}).values()}
        for code in error_codes(response):
            example = None if code in shown else _shared_example(code, operation_id)
            if example is not None:
                media.setdefault("examples", {})[example.name] = {
                    "summary": example.summary,
                    "description": example.description,
                    "value": example.problem.model_dump(mode="json"),
                }


def _parent(document: Any, pointer: str) -> tuple[Any, str | int]:
    parts = pointer.removeprefix("/").split("/")
    for part in parts[:-1]:
        document = document[int(part)] if isinstance(document, list) else document[part]
    last = parts[-1]
    return document, int(last) if isinstance(document, list) else last


def trim(response: Any, cuts: dict[str, int]) -> Any:
    """Return a copy of a response with long values cut short, so the example stays readable.

    Args:
        response: A response body, as decoded JSON.
        cuts: A mapping from a JSON pointer, like `/text`, to the length to cut that value to.
            A list keeps that many items, an object keeps that many members, and a string keeps
            that many characters followed by `...`.

    Returns:
        The shortened copy.

    Examples:
        ```python
        from bxapi.openapi_examples import trim

        response = {"text": "abcdef", "items": [1, 2, 3], "edges": {"a": 1, "b": 2}}
        assert trim(response, {"/text": 3, "/items": 1, "/edges": 1}) == {
            "text": "abc...",
            "items": [1],
            "edges": {"a": 1},
        }
        ```
    """
    shortened = json.loads(json.dumps(response))
    for pointer, length in cuts.items():
        parent, key = _parent(shortened, pointer)
        value = parent[key]
        if isinstance(value, str):
            parent[key] = value[:length] + "..."
        elif isinstance(value, dict):
            parent[key] = dict(list(value.items())[:length])
        else:
            parent[key] = value[:length]
    return shortened


def trim_note(cuts: dict[str, int], response: Any) -> str:
    """Return the sentence that tells the reader which values an example shortens.

    Args:
        cuts: The same mapping [`trim`][bxapi.openapi_examples.trim] takes.
        response: The shortened response.

    Returns:
        A sentence, or an empty string when `cuts` is empty.
    """
    notes = []
    for pointer, length in cuts.items():
        parent, key = _parent(response, pointer)
        value = parent[key]
        unit = "characters" if isinstance(value, str) else "members" if isinstance(value, dict) else "items"
        notes.append(f"`{pointer.removeprefix('/').replace('/', '.')}` is cut to its first {length} {unit}")
    return f"This example shows a shortened response: {' and '.join(notes)}." if notes else ""


def _request_line(recorded: dict[str, Any]) -> str:
    query = "&".join(f"{name}={value}" for name, value in recorded.get("query", {}).items())
    return f"`{recorded['method']} {recorded['path']}{'?' + query if query else ''}`"


def add_examples(schema: dict[str, Any]) -> None:
    """Add the recorded examples, and then the shared error examples, to an OpenAPI document.

    Each request body becomes an example on its operation's request body (successful 2xx exchanges
    first so client generators and UIs default to a valid request), and each response body becomes
    an example on the response for its status. Matching example names allow tools to pair requests
    with responses. Any error code listed on an operation without a recorded example receives its
    example from [`shared_problems`][bxapi.openapi_examples.shared_problems].

    Args:
        schema: The OpenAPI document to update in place.
    """
    operations = {
        operation["operationId"]: operation
        for path in schema.get("paths", {}).values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    exchanges = load_examples()
    ordered_for_requests = (
        *[exchange for exchange in exchanges if exchange["recorded"]["status"] < 300],
        *[exchange for exchange in exchanges if exchange["recorded"]["status"] >= 300],
    )
    for exchange in ordered_for_requests:
        recorded = exchange["recorded"]
        if "body" not in recorded:
            continue
        operation = operations[exchange["operation"]]
        line = _request_line(recorded)
        if exchange.get("role") == "referee":
            line += ", with a referee key"
        content = operation["requestBody"]["content"]
        media = next(iter(content.values()))
        media.setdefault("examples", {})[exchange["name"]] = {
            "summary": exchange["summary"],
            "description": line,
            "value": recorded["body"],
        }
    for exchange in exchanges:
        operation = operations[exchange["operation"]]
        recorded = exchange["recorded"]
        if recorded.get("response") is None:
            continue
        line = _request_line(recorded)
        if exchange.get("role") == "referee":
            line += ", with a referee key"
        response = operation["responses"][str(recorded["status"])]
        media = next(iter(response["content"].values()))
        description = " ".join(
            part
            for part in (f"The response to {line}.", trim_note(exchange.get("trim", {}), recorded["response"]))
            if part
        )
        media.setdefault("examples", {})[exchange["name"]] = {
            "summary": exchange["summary"],
            "description": description,
            "value": recorded["response"],
        }
    for operation_id, operation in operations.items():
        _add_shared_examples(operation_id, operation)
