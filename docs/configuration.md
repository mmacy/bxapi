# Configure and deploy

Configure a bxapi server with `BXAPI_` environment variables, issue API keys for your client applications, and harden the server before exposing it over a network.

## Configure settings

bxapi reads every setting once at startup from `BXAPI_` environment variables, falling back to a `.env` file in the working directory (`NAME=value`, one per line) for any variable not set in the environment. Restart the server after changing a setting. Write list-valued settings (`BXAPI_API_KEYS` and `BXAPI_CORS_ORIGINS`) as JSON:

```text
BXAPI_PORT=8700
BXAPI_DATABASE=/var/lib/bxapi/game.db
BXAPI_API_KEYS=[{"client": "my-game", "key": "player-key-0123456789", "role": "player"}]
```

If any setting fails validation, the server exits with status `1` and prints the variable name and error to standard error without echoing secret values:

```sh
BXAPI_SESSION_CACHE_SIZE=0 BXAPI_ALLOW_ANONYMOUS=true uv run bxapi
```

```text
bxapi: BXAPI_SESSION_CACHE_SIZE: Input should be greater than or equal to 1
```

For an invalid entry in `BXAPI_API_KEYS`, the error identifies the 1-based entry index and field name (`bxapi: BXAPI_API_KEYS, entry 1, key: the key must be at least 16 characters long`).

| Variable | Default | Description |
| --- | --- | --- |
| `BXAPI_DATABASE` | `bxapi.db` | Path to the SQLite database file, or `:memory:` for an ephemeral in-memory database lost on shutdown. When creating a file, the server sets permissions to `0600` (owner read/write only). |
| `BXAPI_API_KEYS` | none | JSON array of API key objects (`client`, `key`, and optional `role`). Required unless `BXAPI_ALLOW_ANONYMOUS` is `true`. |
| `BXAPI_ALLOW_ANONYMOUS` | `false` | Allows startup when `BXAPI_API_KEYS` is empty, treating every caller as `referee` for client `local` and restricting `/v1` requests to `Host` values `localhost`, `127.0.0.1`, or `[::1]`. Ignored when `BXAPI_API_KEYS` contains any key. |
| `BXAPI_CORS_ORIGINS` | none | JSON array of allowed browser origins (`scheme://host[:port]`, with no path or trailing slash. The server rejects `*`.) When unset, the server sends no CORS headers. |
| `BXAPI_RATE_LIMIT_PER_MINUTE` | `600` | Per-process token-bucket request limit per minute for each `client` name under `/v1` (unauthenticated requests share one bucket of the same size). Set to `0` to disable. |
| `BXAPI_SESSION_CACHE_SIZE` | `256` | Maximum active sessions kept in memory per process (minimum `1`). Every accepted command writes through to SQLite immediately. Eviction drops the least-recently-used in-memory copy and reloads it from SQLite on demand. |
| `BXAPI_MAX_CLIENT_BYTES` | `1073741824` | Maximum stored document bytes per `client` across ability rolls, characters, adventures and settings (info and document), sessions, saves, campaigns (info, links, and document), and 24-hour idempotency replay bodies (`1` GiB by default, shared across processes via SQLite). Set to `0` to disable. |
| `BXAPI_MAX_BODY_BYTES` | `8388608` | Maximum request body size in bytes for documents (8 MiB by default, minimum 1,024 bytes). The ordinary limit applies to [`POST /v1/generate/stocked-level`](https://mmacy.github.io/bxapi/reference/endpoint/generate#operation-generate_stocked_level), [`POST /v1/generate/wandering-encounter`](https://mmacy.github.io/bxapi/reference/endpoint/generate#operation-roll_wandering_encounter), [`POST /v1/characters/import`](https://mmacy.github.io/bxapi/reference/endpoint/characters#operation-import_character), [`POST /v1/adventures`](https://mmacy.github.io/bxapi/reference/endpoint/adventures#operation-upload_adventure), [`POST /v1/adventures/validate`](https://mmacy.github.io/bxapi/reference/endpoint/adventures#operation-validate_adventure), [`POST /v1/settings`](https://mmacy.github.io/bxapi/reference/endpoint/settings#operation-upload_setting), [`POST /v1/settings/validate`](https://mmacy.github.io/bxapi/reference/endpoint/settings#operation-validate_setting), [`POST /v1/adventures/{adventure_id}/placement-checks`](https://mmacy.github.io/bxapi/reference/endpoint/settings#operation-check_placement), [`POST /v1/sessions`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-create_session), [`POST /v1/campaigns/{campaign_id}/adventures`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-add_campaign_adventure), [`PATCH /v1/campaigns/{campaign_id}/adventures/{key}`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-update_campaign_adventure), and [`POST /v1/sessions/{session_id}/campaign`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-promote_session). On [`POST /v1/saves/import`](https://mmacy.github.io/bxapi/reference/endpoint/saves#operation-import_save), [`POST /v1/campaigns`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-create_campaign), and [`POST /v1/campaigns/import`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-import_campaign), a referee key allows four times the ordinary limit (32 MiB by default). A player key keeps the ordinary limit. Only a referee can import a save or campaign. All other operations use the smaller of `BXAPI_MAX_BODY_BYTES` and 65,536 bytes. |
| `BXAPI_BODY_TIMEOUT_SECONDS` | `30` | Maximum seconds allowed for a request body to arrive once reading starts (greater than `0`). Slower uploads fail with 408 `request_timeout`. |
| `BXAPI_MAX_REPLAY_COMMANDS` | `2000` | Maximum number of commands in the log of a save that a referee replays with [`POST /v1/saves/{save_id}/replay`](https://mmacy.github.io/bxapi/reference/endpoint/saves#operation-replay_save) (minimum `1`). Longer logs fail with 409 `replay_too_long`. A replay uses one processor core and slows other requests in the same process until it finishes. A command outside battle takes about half a millisecond, and one in a battle takes several milliseconds. On an Apple M1 Max, a replay at the default limit takes 6 to 7 seconds when every command is part of a battle between 4 characters and 6 monsters, and 13 to 17 seconds for battles between 8 characters and 12 monsters. On a small or shared machine, lower this setting first, because it's the only limit on battles. |
| `BXAPI_MAX_REPLAY_WORK` | `50000` | Maximum work for advancing the clock during replay (minimum `1`). The server calculates `floor(elapsed rounds × (saved party size + 16) / rounds per day)` from the opening. More work fails with 409 `replay_too_long`. The default allows 2,500 days for a party of 4, which take about 3 seconds on the same machine. Lower it in proportion on a slower one. |
| `BXAPI_DOCS_ENABLED` | `true` | Serves unauthenticated API docs at `/docs`, `/redoc`, and `/openapi.json` when `true`, or returns 404 on all three paths when `false`. |
| `BXAPI_HOST` | `127.0.0.1` | Bind address for the `bxapi` CLI command (`0.0.0.0` listens on all interfaces). |
| `BXAPI_PORT` | `8640` | Bind port for the `bxapi` CLI command (`0` to `65535`). |

To size `BXAPI_MAX_BODY_BYTES`, measure the largest request body a referee sends to import a save, import a campaign, or create a campaign. Divide its size in bytes by four and round up to a whole byte. Compare the result with the full size of the largest request body subject to the ordinary document limit. Set `BXAPI_MAX_BODY_BYTES` to at least the larger value. For example, a 40 MiB save import needs at least 10 MiB. If you also upload a 12 MiB adventure, set the limit to at least 12 MiB (`12582912` bytes). Raising the limit also lets players send larger documents.

## Generate and configure API keys

Each object in `BXAPI_API_KEYS` configures one bearer token:

- `client`: application identifier (`1` to `64` characters matching `^[A-Za-z0-9][A-Za-z0-9._-]*$`). Keys with the same `client` share stored resources, rate limits, and storage quotas (see [Build a client](client-guide.md#choose-a-key-and-client-topology)).
- `key`: secret string of at least `16` printable ASCII characters (`0x21` to `0x7E`) with no spaces. Every entry in `BXAPI_API_KEYS` must have a distinct `key`.
- `role`: `"player"` (default) or `"referee"`.

1. Generate a random secret and store it in a shell variable:

   ```sh
   PLAYER_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
   echo "$PLAYER_KEY"
   ```

2. Pass the key in `BXAPI_API_KEYS` (or write it into `.env`) and start the server:

   ```sh
   BXAPI_API_KEYS="[{\"client\": \"my-game\", \"key\": \"$PLAYER_KEY\", \"role\": \"player\"}]" uv run bxapi
   ```

   At startup, bxapi logs the key count, client names, and allowed CORS origins without logging any secret:

   ```text
   INFO:     bxapi requires an API key. Keys: 1. Clients: my-game. CORS origins: none.
   ```

3. From a second terminal (with `PLAYER_KEY` exported to the same secret), verify that `/health` answers without a key, `/v1/meta` rejects unauthenticated requests with `401`, and your bearer token resolves to `my-game` with the `player` role:

   ```sh
   curl -sS -w '\n' http://127.0.0.1:8640/health
   curl -sSi http://127.0.0.1:8640/v1/meta | head -n 1
   curl -sS -w '\n' http://127.0.0.1:8640/v1/meta -H "Authorization: Bearer $PLAYER_KEY"
   ```

When you run locally with `BXAPI_ALLOW_ANONYMOUS=true` and no `BXAPI_API_KEYS`, the server checks the `Host` header on `/v1` requests and rejects anything other than `localhost`, `127.0.0.1`, or `[::1]` with 421 `misdirected_request`. That check blocks DNS-rebinding attacks from untrusted websites open in your local browser, which send their domain in `Host`. When you configure `BXAPI_API_KEYS`, bxapi accepts any `Host` header because unauthenticated requests fail with 401 `unauthorized`.

## Deploy for other callers

### Put a reverse proxy in front

Never run a shared server with `BXAPI_ALLOW_ANONYMOUS=true` (any local process or network peer can forge `Host: localhost` if the port is reachable). Keep `BXAPI_HOST` set to `127.0.0.1` (or a private interface) and place a reverse proxy such as nginx or Caddy in front of bxapi to handle:

- **TLS termination** so clients don't send bearer tokens in cleartext.
- **Header and idle-connection timeouts**, because `BXAPI_BODY_TIMEOUT_SECONDS` bounds only request-body reads after headers arrive.
- **Per-IP connection and request rate limits**, because `BXAPI_RATE_LIMIT_PER_MINUTE` throttles by authenticated `client` name (with one shared bucket for invalid keys) rather than by client IP address.

### Allow browser origins

If a browser single-page application calls bxapi directly, list its exact origin (`scheme://host[:port]`) in `BXAPI_CORS_ORIGINS`:

```sh
BXAPI_API_KEYS="[{\"client\": \"my-game\", \"key\": \"$PLAYER_KEY\", \"role\": \"player\"}]" BXAPI_CORS_ORIGINS='["https://game.example"]' uv run bxapi
```

bxapi answers unauthenticated `OPTIONS` preflight requests automatically and exposes `WWW-Authenticate`, `Retry-After`, `ETag`, `Link`, `Idempotent-Replayed`, and `X-Request-Id` to browser scripts via `Access-Control-Expose-Headers`. Embed only a `player` key in browser code, never a `referee` key.

### Store and back up the SQLite database

Create dedicated database and backup directories owned by the service account with `0700` permissions, and set `BXAPI_DATABASE` to a file inside the database directory. Because the database stores each session's master seed, bxapi creates new database files (along with SQLite's `-wal` and `-shm` write-ahead log files while running) with `0600` permissions, whereas existing or restored files keep their current permissions. Plan disk capacity for `BXAPI_MAX_CLIENT_BYTES` per configured `client`, plus one extra document per client and SQLite table and index overhead.

Don't copy a live database with `cp`, which can miss committed frames still in `-wal`. Run SQLite's online `.backup` command inside your `0700` backup directory under a restrictive `umask` so the backup file is never world-readable while being written:

```sh
(umask 077 && sqlite3 /var/lib/bxapi/game.db ".backup /var/backups/bxapi/game-backup.db")
```

To restore from a backup, stop all bxapi processes, copy the backup to `BXAPI_DATABASE` with `0600` permissions owned by the service account, and start the server again. bxapi never converts a database file at startup: if a database file's `PRAGMA user_version` doesn't match the installed release's table layout version, startup fails with an error naming the path and versions. To move a file to a release that changed the tables, see [Upgrade a database](#upgrade-a-database).

### Upgrade a database

**From bxapi 0.26.0, back up the database and use the same file.** Stop all processes that use it before you upgrade. Both releases use table layout 6, so skip `bxapi convert-database`. The new server reads schema 6 documents and writes schema 7. Once it writes a document, bxapi 0.26.0 can't read that document. To roll back, restore the backup. You'll lose changes since the backup.

**From bxapi 0.25.1, convert the file first.** That release uses table layout 5. `bxapi convert-database` writes the contents to a new file that this release opens. Every session, save, character, adventure, and ability roll keeps its id, its client, and its times, so a client that stored the ids needs no change.

1. Stop every bxapi process that uses the old file. The command reads a consistent copy even if you don't, but the new file then lacks what the old server writes afterward.
2. Run the command from the new release as the service account, with the old file and a path for the new one. The new file's directory must exist and needs room for a second copy.

   ```sh
   bxapi convert-database /var/lib/bxapi/game.db /var/lib/bxapi/game-layout-6.db
   ```

3. Set `BXAPI_DATABASE` to the new file and start the server.

The command prints one line with the number of rows it wrote and exits with status 0. It reads no `BXAPI_` variable.

- **The old file:** The command only reads it, including a `-wal` file that an unclean stop left beside it. SQLite can create empty `-wal` and `-shm` files there. Keep the old file until you're satisfied with the new one. To go back, point bxapi 0.25.1 at it.
- **The new file:** The command creates it with `0600` permissions, owned by the user who runs the command. It never replaces a file. It builds the file under a temporary name and renames it when it's complete.
- **A second run:** When the new file already exists in the new layout, the command changes nothing, says so, and exits with status 0. A container can run it before each start of the server:

  ```sh
  [ ! -e /data/bxapi.db ] || bxapi convert-database /data/bxapi.db /data/bxapi-layout-6.db
  BXAPI_DATABASE=/data/bxapi-layout-6.db bxapi
  ```

- **A failure:** The command prints the cause, leaves no file at the new path, and exits with status 1. It fails when the old file is missing, isn't a file from bxapi 0.25.1, or when the new path holds something else.
- **Adventures with a map:** bxapi 0.25.1 ignored the map in an adventure document and listed every dungeon in the adventure's info. The command writes that info again, so players stop seeing the dungeons that the party has to find.
- **Documents the new osrlib refuses:** Each osrlib release refuses some documents that an older one accepted, such as an adventure whose map isn't valid. The command prints one line for each to standard error, with its id, and converts it with the rest. The server then answers for it as the [API specification](spec.md) describes: 500 `session_unreadable` when a request loads a session or restores a save, and 422 `content_invalid` for a character or an adventure. You can still list, rename, and delete such a session or save. If a refused adventure has a map, its info lists no dungeons. Upload a corrected adventure to replace it.
- **Older files:** The command converts only layout 5, which bxapi 0.25 wrote. To move a file from bxapi 0.24.0, convert it with bxapi 0.25.1 first, and then convert the result with this release. bxapi has no conversion for a file from bxapi 0.23 or earlier.

### Read access logs and trace errors

When started with the `bxapi` command, the server emits one `INFO` line per completed request to the `bxapi.access` logger:

```text
INFO:     request_id=req_Zk3uY0mWq1x8Jr5cTt2aLw method=POST path=/v1/sessions/ses_BVmUCi5oRTQ0qSr1NadnJw/commands status=200 duration_ms=2.3 client=my-game
```

Access logs omit API keys, query strings, and bodies, and print `client=-` when authentication fails. On a 500 `internal_error`, the server logs the Python traceback with the same `request_id`. Because callers can supply a custom `X-Request-Id` header, treat `request_id` as a correlation handle rather than a unique or authenticated identifier.

If you run the ASGI application factory directly (for example, `uvicorn bxapi.app:create_app --factory --port 8640`) instead of `uv run bxapi`, configure Python's `bxapi` logger at level `INFO` in your server logging configuration so uvicorn emits startup and access lines.

### Run multiple server processes

The `bxapi` command runs a single process. To scale on one machine, run multiple processes on separate ports behind your reverse proxy against the same local SQLite database file (never place a SQLite WAL database on a network filesystem such as NFS or SMB, and independent hosts don't share state):

- **Session concurrency:** Before executing a command, each process verifies the session's `revision` in SQLite and commits only if no other process updated the row in the meantime. If another process wrote first, the losing request makes no changes and returns 409 `session_busy` with the current `revision`.
- **SQLite write locks:** Processes serialize database writes and wait up to 5 seconds for the write lock before returning 503 `database_busy` with `Retry-After: 1`.
- **Quotas and rate limits:** SQLite tracks `BXAPI_MAX_CLIENT_BYTES` across all processes, whereas each process tracks `BXAPI_RATE_LIMIT_PER_MINUTE` in memory (so *N* processes allow up to *N* times `BXAPI_RATE_LIMIT_PER_MINUTE` requests per minute).
- **Version parity:** Configure every process with the exact same `BXAPI_API_KEYS`, bxapi version, and osrlib version. If one process writes a session with an incompatible osrlib version, another process that can't deserialize it returns 500 `session_unreadable`.

### Keep the license available

A server that other callers reach distributes Open Game Content: the rules and game content that osrlib compiles from the Old-School Essentials System Reference Document. The Open Game License 1.0a requires a copy of the license with every copy of that content. `GET /v1/rules/license` returns the license to every API key, and each response that contains the content has the header `Link: </v1/rules/license>; rel="license"`. If your reverse proxy filters paths or response headers, let `GET /v1/rules/license` and the `Link` header through. [The license file](../LICENSE-OGL.md) lists which parts of bxapi are Open Game Content.

### Disable public API docs

`/docs`, `/redoc`, and `/openapi.json` require no API key (the HTML pages load version-pinned, Subresource-Integrity-hashed bundles from `cdn.jsdelivr.net` under a strict `Content-Security-Policy`). Set `BXAPI_DOCS_ENABLED=false` if you don't want a public deployment to serve them. You can still export `openapi.json` offline with `uv run python -m bxapi.openapi > openapi.json`.
