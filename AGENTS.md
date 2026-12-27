# Working on bxapi

bxapi serves the 1981 B/X rules over HTTP. [osrlib](https://github.com/mmacy/osrlib-python) applies every game rule. bxapi handles authentication, storage, and concurrent access to each session.

## Before you change code

- Read [docs/spec.md](docs/spec.md) before you add or change an endpoint. Update it in the same pull request when the API changes.
- Run `uv sync --locked`. Check names, fields, and behavior against the installed osrlib in `.venv/lib/python3.14/site-packages/osrlib/`. Other checkouts may be ahead of the release. Leave them untouched.
- Start branches from `origin/main` in the worktree you received. Never check out `main` in a worktree.

## Keep the boundaries intact

- Delegate every game rule, roll, and calculation to osrlib. Return its models unchanged wherever they exist. If osrlib lacks a public function for a rule, defer that feature.
- Scope every stored resource query to the caller's client. Return 404 for another client's resource. Default to the player view and player copies of events. Check the referee restrictions in the spec before exposing any field.
- Use `session_manager.py` to serialize access to a session. Keep SQL in `db.py`. For new document storage, update `_COUNTED_COLUMNS`, change `LAYOUT_VERSION`, and call `_require_room` before writing. Skip `_require_room` when closing or abandoning a run or changing a name or ruleset. When you change `LAYOUT_VERSION`, set `PREVIOUS_LAYOUT_VERSION` to the old number and rewrite `_row_changes` in `db.py` and the readers in `conversion.py`, so that `bxapi convert-database` converts a file of the last release. Build that release's test file with `tests/data/build_layout_5.py` as a model. Never convert a file at startup.
- Raise `ApiError` or use the helpers in `bxapi.errors` for HTTP failures. Add new codes to the spec. When osrlib refuses a valid command, return 200 with `accepted: false` and the rejections.

## Change an endpoint

1. Find the router under `src/bxapi/routers/`. Use a synchronous `def` with dependencies or `request.app.state`. Each function name becomes a client method through OpenAPI's `operationId`. Keep it unique and stable after merge.
2. Supply a summary, a Markdown docstring for client developers, and typed request and response models. Omit `Args:` and `Returns:` from route docstrings. For bxapi models, extend `RequestModel` for bodies and `ApiModel` for responses. Document each field on the line after it.
3. Set `route_class=IdempotentRoute` on routers that accept bodies. Use `@accepts_document` below the route decorator for osrlib documents. For save imports, campaign imports, and campaign creation, use `@accepts_import` instead to give referee keys four times the document limit. Update “Body size” in the spec.
4. For game content, add `LINKS_LICENSE` to the route's dependencies unless the router already includes it. Update `LINKED_OPERATIONS` in `tests/test_licensing.py` and “License link” in the spec. When osrlib changes the license, copy its text from the heading `DESIGNATION OF PRODUCT IDENTITY` through the end into `LICENSE-OGL.md`.
5. Document each error's code, cause, and remedy with `problem_responses`. Add a success and each route-specific error to `src/bxapi/openapi_examples.json`. Build common errors and errors a request alone can't trigger in `shared_problems` in `openapi_examples.py`.
6. Run `uv run python -m tests.test_openapi_examples` when responses change. Review the diff. Keep exchange names stable because the recorder derives example IDs from them.
7. Test through HTTP with the `client`, `player`, `referee`, and `other` fixtures in `tests/conftest.py`. Compare results to osrlib. Assert exact rolls only with a seed. Group tests by behavior and put shared helpers in `tests/support/`.

## Verify your work

Run the checks in [.github/workflows/ci.yml](.github/workflows/ci.yml) from the repository root.

```sh
uv sync --locked
uv run ruff format --check
uv run ruff check
uv run pyright
uv run pytest -n 4
```

The suite runs in parallel with `pytest-xdist`, and CI uses `-n auto`. Keep each test isolated: write only under its own `tmp_path`, and serve only on a free port.

Fix findings at the source. Don't add suppressions or ignore rules. The existing Pyright exception covers the `Settings` test fixture's `_env_file` argument.

- **API compatibility.** Run `bash scripts/check-api-compatibility.sh origin/main` with Go and full Git history. CI compares the server's OpenAPI export with the latest release on the base branch. Check warnings for changes that affect clients. Breaking changes and renamed operations fail the check. When an osrlib upgrade makes one that bxapi can't avoid, add oasdiff's line for it to `.github/accepted-api-changes/<latest release>.txt` and name it in the pull request.
- **Dependency changes.** When you add a Python dependency or raise a lower bound, run `uv sync --resolution lowest-direct` followed by `uv run --no-sync pytest -n 4` in a disposable copy. The first command rewrites `uv.lock`.
- **Guides, routes, models, or examples.** With Node.js 22 or newer, run `npm ci` and `npm run build` in `website/`. See [website/README.md](website/README.md) for editing and generator instructions.
- **Manual checks.** Start a local server on a spare port with a fresh database. Record its process ID and stop only that process. Open <http://127.0.0.1:8641/docs> to try requests.

```sh
BXAPI_PORT=8641 BXAPI_DATABASE="$(mktemp -d)/bxapi.db" BXAPI_ALLOW_ANONYMOUS=true uv run bxapi
```

## Style and review

- Use Python 3.14, built-in generics, and `__all__` in each module. Omit future annotations. Follow Google Python style and Ruff's 120-column limit. Update every caller when you refactor. Avoid compatibility aliases for internal names.
- Use Google-style Markdown docstrings. Link code as ``[`Name`][package.module.Name]``. Pytest lints and runs fenced Python examples.
- Write in active voice and present tense. Address the reader as “you” and use contractions. Define terms on first use. Use sentence-case headings and keep Markdown paragraphs on one line. Avoid promotional language, em dashes, en dashes, and semicolons.
- Explain what changed and why in each commit. Before opening a pull request, check that `git log --oneline origin/main..HEAD` lists only your commits. Write a short first-person description of the change, its purpose, and what to review. Use headings only for a change with several parts.
