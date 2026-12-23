"""The `bxapi` command, which serves the API with uvicorn, and its `convert-database` command."""

import argparse
import copy
import json
import sys
from collections.abc import Sequence

import uvicorn
from pydantic import ValidationError
from pydantic_core import ErrorDetails
from pydantic_settings import SettingsError as EnvironmentSettingsError
from uvicorn.config import LOGGING_CONFIG

from bxapi.app import create_app
from bxapi.conversion import RefusedDocument, convert_database
from bxapi.db import LAYOUT_VERSION, DatabaseConversionError, DatabaseOpenError
from bxapi.settings import Settings, SettingsError

__all__ = ["main"]

_VALUE_ERROR_PREFIX = "Value error, "

_NOT_JSON = (
    "bxapi: a BXAPI_ variable that takes a list isn't valid JSON, and an empty value isn't valid JSON either. "
    "BXAPI_API_KEYS takes a JSON list, like "
    """'[{"client": "my-game", "key": "<at least 16 characters>", "role": "player"}]', and """
    """BXAPI_CORS_ORIGINS takes a JSON list, like '["https://game.example"]'."""
)


def _describe(problem: ErrorDetails) -> str:
    """Write one settings problem as a line that names the environment variable.

    The first element of the problem's location is the field name. Each later element is a
    position in a list (written as a 1-based entry number) or a field of an entry. The line never
    contains the value that failed.
    """
    message = problem["msg"].removeprefix(_VALUE_ERROR_PREFIX)
    location = problem["loc"]
    if not location:
        return message
    parts = [f"BXAPI_{str(location[0]).upper()}"]
    parts += [f"entry {part + 1}" if isinstance(part, int) else str(part) for part in location[1:]]
    return f"{', '.join(parts)}: {message}"


_CONVERT_DESCRIPTION = (
    "Write the contents of a database file from bxapi 0.24.0 to a new file that this version opens. Every session, "
    "save, character, adventure, and ability roll keeps its id. The command only reads the old file. Stop the old "
    "server first, run the command, and then start this version with BXAPI_DATABASE set to the new file. If the new "
    "file already exists in this version's layout, the command changes nothing."
)

_ROW_NAMES = {
    "sessions": ("session", "sessions"),
    "saves": ("save", "saves"),
    "characters": ("character", "characters"),
    "adventures": ("adventure", "adventures"),
    "ability_rolls": ("ability roll", "ability rolls"),
    "idempotency_keys": ("stored response", "stored responses"),
}
"""The singular and the plural of what each table stores, in the order the command reports them."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bxapi",
        description="Serve the bxapi HTTP API. With no command, bxapi starts the server, which reads its settings "
        "from the BXAPI_ environment variables.",
    )
    commands = parser.add_subparsers(dest="command", title="commands", metavar="COMMAND")
    convert = commands.add_parser(
        "convert-database",
        help="convert a database file from bxapi 0.24.0 to this version's table layout, as a new file",
        description=_CONVERT_DESCRIPTION,
    )
    convert.add_argument("source", metavar="OLD", help="the database file that bxapi 0.24.0 wrote")
    convert.add_argument("target", metavar="NEW", help="the file to write, in a directory that exists")
    return parser


def _refusal(document: RefusedDocument) -> str:
    if document.left_out:
        return (
            f"bxapi: osrlib can't parse the {document.kind} {document.id}, so the new file doesn't have it. "
            f"The old file still does. {document.reason}"
        )
    return (
        f"bxapi: osrlib refuses the {document.kind} {document.id}. The new file has it, and the server reports it "
        f"as a document that osrlib refuses. {document.reason}"
    )


def _convert(source: str, target: str) -> None:
    """Run `bxapi convert-database`: convert the file, and print what was written and what osrlib refuses."""
    try:
        conversion = convert_database(source, target)
    except DatabaseConversionError as error:
        raise SystemExit(f"bxapi: {error}") from None
    if conversion is None:
        print(f"bxapi: {target!r} already has table layout version {LAYOUT_VERSION}, so the command changed nothing.")
        return
    for document in conversion.refused:
        print(_refusal(document), file=sys.stderr)
    counts = [
        f"{conversion.rows[table]} {singular if conversion.rows[table] == 1 else plural}"
        for table, (singular, plural) in _ROW_NAMES.items()
    ]
    print(f"bxapi: converted {source!r} to {target!r}: {', '.join(counts[:-1])}, and {counts[-1]}.")


def _serve() -> None:
    """Run `bxapi` with no command: serve the API until the process is stopped."""
    try:
        settings = Settings()
        app = create_app(settings)
    except ValidationError as error:
        for problem in error.errors(include_url=False, include_context=False, include_input=False):
            print(f"bxapi: {_describe(problem)}", file=sys.stderr)
        raise SystemExit(1) from None
    except EnvironmentSettingsError as error:
        # pydantic-settings puts the field's name only in the error's text, so the line names both list variables
        # instead of parsing that text. The cause is the JSON error, which never contains the value.
        if not isinstance(error.__cause__, json.JSONDecodeError):
            raise
        print(_NOT_JSON, file=sys.stderr)
        raise SystemExit(1) from None
    except (SettingsError, DatabaseOpenError) as error:
        raise SystemExit(f"bxapi: {error}") from None
    log_config = copy.deepcopy(LOGGING_CONFIG)
    log_config["loggers"]["bxapi"] = {"handlers": ["default"], "level": "INFO", "propagate": False}
    uvicorn.run(
        app, host=settings.host, port=settings.port, log_config=log_config, access_log=False, server_header=False
    )


def main(argv: Sequence[str] | None = None) -> None:
    """Serve the API on the host and port in the settings, or run the command in the arguments.

    With no arguments, the command serves the API. Set `BXAPI_HOST`, `BXAPI_PORT`, and the other `BXAPI_`
    environment variables to configure it. It runs one process, and it runs until you stop it.
    It sends bxapi's log lines, like the one about API keys at startup, to the same place as
    uvicorn's. bxapi logs one line for each request, with the request's id, so the command turns
    uvicorn's own line for each request off. It also turns off the `Server` response header, which
    names uvicorn.

    When the settings are invalid, the database can't be opened, or the server has no API keys
    and `BXAPI_ALLOW_ANONYMOUS` isn't set, the command prints why and exits with status 1. For an
    invalid setting, it prints one line for each problem, like
    `bxapi: BXAPI_SESSION_CACHE_SIZE: Input should be greater than or equal to 1`, and never
    prints the value. For a list variable that isn't valid JSON, it prints one line that names
    `BXAPI_API_KEYS` and `BXAPI_CORS_ORIGINS` with an example of each.

    `bxapi convert-database OLD NEW` converts a database file that bxapi 0.24.0 wrote, as
    [`convert_database`][bxapi.conversion.convert_database] describes, and reads no `BXAPI_` variable. It prints
    one line with what it wrote, and on standard error one line for each document that osrlib refuses, and exits
    with status 0. When `NEW` already exists in this version's layout, it says so, changes nothing, and exits with
    status 0. When it can't convert the file, it prints why, leaves no file at `NEW`, and exits with status 1.

    Args:
        argv: The arguments, without the program's name. `None` means the arguments of the process.
    """
    arguments = _parser().parse_args(argv)
    if arguments.command == "convert-database":
        _convert(arguments.source, arguments.target)
    else:
        _serve()


if __name__ == "__main__":
    main()
