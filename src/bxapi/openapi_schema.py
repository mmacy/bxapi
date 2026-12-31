"""Build the OpenAPI schema from route metadata, server conventions, and recorded examples."""

import re
from collections.abc import Iterator
from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from bxapi.caching import REVALIDATE
from bxapi.errors import (
    INTERNAL_ERROR,
    PROBLEM_MEDIA_TYPE,
    VALIDATION_ERROR,
    problem_responses,
)
from bxapi.idempotency import IDEMPOTENCY_KEY_HEADER, REPLAYED_HEADER
from bxapi.json_body import MAX_JSON_DEPTH, SMALL_BODY_BYTES, allows_import, body_limit
from bxapi.licensing import LICENSE_LINK, LICENSE_PATH, links_license
from bxapi.openapi_examples import add_examples
from bxapi.request_ids import REQUEST_ID_HEADER
from bxapi.routers import V1_ROUTERS
from bxapi.routers.rules import CACHE_CONTROL as RULES_CACHE_CONTROL

__all__ = ["DESCRIPTION", "SHARED_ERRORS", "TAGS", "install_openapi", "operation_id"]

# The members that some error codes add to a problem document, as a Markdown table. Its rows are longer than a line
# of code, so they can't be in the triple-quoted description.
_PROBLEM_MEMBERS = "\n".join(
    (
        "| Code | Added members |",
        "| --- | --- |",
        "| `validation_error` | `errors`: the first 20 parts of the request that failed validation, each "
        "with `loc`, the path to the value, `msg`, and `type`. `error_count`: how many parts failed, "
        "including any that `errors` leaves out. |",
        "| `content_invalid` | `errors` (the first 20 problems) and `error_count` (the total) for an invalid "
        "adventure or setting payload or unknown placement fields. Only a referee sees these for stored content. "
        "`rejections` gives osrlib's reasons when it refuses to start a game for a reason outside the party. |",
        "| `party_invalid` | `rejections` gives osrlib's reasons when it refuses to start with the party. |",
        "| `not_found` | `resource`: the kind of resource the request asked for, such as `session`. `id`: the "
        "id in the request, or its first 128 characters followed by `...`. |",
        "| `revision_conflict` and `session_busy` | `revision`: the current revision of the session, or of the "
        "campaign for a `revision_conflict` on a campaign. |",
        "| `referee_command` | `command_type`: the `command_type` of the referee command a player sent. |",
        "| `referee_member` | `member_id`: the first party member the player's command orders whose orders only the "
        "referee gives. `rejections`: osrlib's reason for each such member, with the member's id in "
        "`params.character` and the code `party.control.referee_controls` or `party.control.deserting`. |",
        "| `character_invalid` | `rejections`: osrlib's reasons for refusing the character, each with `code` "
        "and `params`. When osrlib reports no rejections, `field` and `id` appear instead: the request field that "
        "failed and the value of the entry, plus `index` (from 0) when `field` is a list. |",
        "| `hand_off_refused` and `campaign_refused` | `rejections`: osrlib's reasons, each with `code` and "
        "`params`. |",
        "| `session_in_campaign` | `campaign_id` and `relation` identify the campaign and how it matches. |",
        "| `campaign_conflict` | `reason`: why the server refused the change, such as `run_open` or `key_taken`. |",
        "| `replay_too_long` | `limit`: the limit the save exceeds, `commands` or `work`. `value`: the save's own "
        "number. `maximum`: the most that the server allows. |",
        "| `storage_full` | `used_bytes`: the bytes of documents the server stores for your client. "
        "`max_bytes`: the most bytes the server stores for one client. |",
    )
)

DESCRIPTION = (
    """
bxapi runs games of the 1981 B/X (Basic/Expert) fantasy adventure game over HTTP.
[osrlib](https://github.com/mmacy/osrlib-python), a Python rules engine, applies every rule, while
bxapi adds API keys, SQLite storage, one-at-a-time access to each game, and RFC 9457 error
responses. Your client application draws the screen and reads the player's input. bxapi rolls the
dice, applies the rules, stores the game, and returns what happened.

The rules and game content in the responses are Open Game Content under the Open Game License
1.0a, and `GET /v1/rules/license` returns the license.

## Base URL

Each bxapi server runs at its own address. The `bxapi` command listens on
`http://127.0.0.1:8640` unless the server's `BXAPI_HOST` and `BXAPI_PORT` settings specify another
address, and the examples in this reference use `http://127.0.0.1:8640`. Every path in this
reference is relative to the server's address. Every operation except `GET /health` is under `/v1`.

## Play a game

1. `GET /v1/meta` checks your API key and returns your client name, role, and storage usage.
2. `POST /v1/ability-rolls` rolls six ability scores and lists the classes they qualify for.
3. `POST /v1/characters` creates a character from the roll and the player's choices. Save the
   character's `id`. To show the player the hit points and starting gold first, send the same
   choices to `POST /v1/ability-rolls/{roll_id}/preview`, which stores nothing.
4. `GET /v1/adventures` lists the adventures you can play. Every server includes `builtin-barrow`.
5. `POST /v1/sessions` starts a game of an adventure with a party of stored characters. Save the
   session's `id`.
6. `GET /v1/sessions/{session_id}/commands` lists the commands that are legal now.
7. `POST /v1/sessions/{session_id}/commands` sends one command and returns what happened.
8. `GET /v1/sessions/{session_id}/view` returns what the players can see, so your client can draw
   the screen. Pass `include=view` in step 7 to get the view in the command's response instead.

Repeat steps 6 to 8 until `ended` is `true` in a command's response. For a runnable end-to-end
walkthrough with shell variables, see [Play a game](https://mmacy.github.io/bxapi/docs/play-a-game/)
and [`examples/play_barrow.py`](https://github.com/mmacy/bxapi/blob/main/examples/play_barrow.py).

## Authentication

Send an API key as a bearer token in the `Authorization` header: `Authorization: Bearer <key>`.
Whoever runs the server configures its keys in the `BXAPI_API_KEYS` setting and assigns each key a
client name and a role. Every path under `/v1` requires an API key, whereas `GET /health`, `/docs`,
`/redoc`, and `/openapi.json` require none. A request with no key, or with an unknown key, gets 401
`unauthorized`.

A server started with no keys and `BXAPI_ALLOW_ANONYMOUS=true` asks for no key. It treats every
caller as a referee for the client `local`, and `GET /v1/meta` returns `auth_enabled` set to
`false`. Such a server answers a request under `/v1` only when the request's `Host` header is
`localhost`, `127.0.0.1`, or `[::1]`, with or without a port. A request with another host gets 421
`misdirected_request`.

Each key grants one of two roles:

- `player`: everything a game client needs. In a session, a player sees only what the players may
  see.
- `referee`: everything a player may do, plus the referee view, referee events, referee previews,
  referee commands, orders to a party member the referee controls, chosen seeds, character and
  save imports, and full adventure and save documents. Only a referee can start with a party
  document, manage stored settings, check placements, choose a session's map, replay saves,
  or export party states. In a campaign,
  only a referee can choose the map and adventures, keep an adventure on promotion,
  place or publish adventures, change the ruleset,
  attach a session to a run, or export or import the campaign.

A player request for a referee feature gets 403 `referee_required`. A player who sends a referee
command gets 403 `referee_command`, and one whose command orders a party member the referee controls
gets 403 `referee_member`.

A key identifies a client application, not a person. Every key for one client works with the same
characters, adventures, settings, sessions, saves, and campaigns, within what the key's role allows.
Only a referee key can store, read, or delete a setting. Another client's resources are hidden. A
request for one gets the same 404 `not_found` as an id that doesn't exist.

## Conventions

- **Ids.** A stored resource's id is a prefix followed by 22 random URL-safe characters: `rol_` for
  an ability roll, `chr_` for a character, `adv_` for an adventure, `set_` for a setting, `ses_`
  for a session, `sav_` for a save, and `cmp_` for a campaign. Built-in adventure ids start with
  `builtin-`.
- **Timestamps.** UTC timestamps in RFC 3339 format with whole seconds, such as
  `2026-11-20T22:01:05Z`.
- **Lists.** Every list operation except `GET /v1/sessions/{session_id}/events` accepts `limit` (1
  to 200, default 50) and `offset` (0 to 2^53 - 1, default 0), and returns `items`, `total`,
  `limit`, and `offset`. Add `limit` to `offset` for the next page, and stop when `offset` plus
  `limit` is `total` or greater. The server lists stored resources newest first. The session event
  log (`GET /v1/sessions/{session_id}/events`) uses `after` and `next_after` (`limit` 1 to 500,
  default 100) per `visibility` instead.
- **Documents.** A *document* is osrlib's JSON envelope for an adventure, a character, a party, the
  state of a party between games, a setting, a campaign, or a save. It is an object with `kind`,
  `schema_version`, `engine_version`, and `payload`. You can omit `engine_version` on a setting.
  Compare the document's `schema_version` with the value in `GET /v1/meta`. If you send a newer document
  or use a stored adventure, character, or setting with a newer schema version, you get 409 `version_unsupported`.
  Validation and placement checks report that code with `valid: false` and status 200. A newer schema version
  in a stored session or save gets 500 `session_unreadable` when you load the session or restore or replay the
  save. For a stored campaign, you get 500 `campaign_unreadable`.
- **Seeds.** osrlib draws every random number from one integer, the *seed* (0 to 2^53 - 1). The
  stateless operations under `/v1/dice` and `/v1/generate` accept an optional `seed` from any
  caller and return the seed they used. Sending the same request with the same seed returns the
  same result on the same osrlib version. For ability rolls, characters, and sessions, only a
  referee may choose a seed, and the server never returns it to a player. Each new session also
  gets a separate secret key for opaque player feature handles. Session and save documents store
  that key, while both views omit it.
- **Unknown fields.** A request body with a field the operation doesn't define gets 422
  `validation_error`. osrlib ignores unknown fields in commands and documents. A placement check
  reports unknown fields in the placement you send. If you send a placement with an unknown
  field to start a session or place a campaign adventure, you get 422 `content_invalid`. A campaign
  import also refuses unknown fields in the setting and placements.
- **osrlib's descriptions.** The schema descriptions for commands, events, views, and rules models
  come from osrlib. Where an osrlib description mentions a validation check, the server returns 422
  `validation_error` for a malformed command or request body, and 422 `content_invalid` for an
  uploaded or imported document. A name in code there, like `MAX_SCORE` or `load_ability_tables`,
  is a constant or a function in osrlib's Python package, documented in the
  [osrlib reference](https://mmacy.github.io/osrlib-python/). For the scores that an ability adjustment can reach,
  call `GET /v1/ability-rolls/{roll_id}/adjustment-limits`.
- **JSON bodies.** Send a request body as UTF-8 JSON with `Content-Type: application/json` (or an
  `application/*+json` media type). A non-empty body without a JSON `Content-Type` gets 415
  `unsupported_media_type`. The server refuses undecodable bytes, integers with more than 4,300
  digits, `NaN`, `Infinity`, numbers too large for a 64-bit float, strings with half of a UTF-16
  surrogate pair, or arrays and objects nested more than 100 levels deep, with 400 `bad_request`.
- **Body size.** For operations that don't take a document, send at most 65,536 bytes or
  `BXAPI_MAX_BODY_BYTES`, whichever is smaller. The document limit is `BXAPI_MAX_BODY_BYTES`
  (8,388,608 bytes by default). It applies to `POST /v1/adventures`, `POST /v1/adventures/validate`,
  `POST /v1/characters/import`,
  `POST /v1/settings`, `POST /v1/settings/validate`, `POST /v1/adventures/{adventure_id}/placement-checks`,
  `POST /v1/saves/import`, `POST /v1/sessions`, `POST /v1/generate/wandering-encounter`,
  `POST /v1/generate/stocked-level`, `POST /v1/campaigns`, `POST /v1/campaigns/import`,
  `POST /v1/sessions/{session_id}/campaign`,
  `POST /v1/campaigns/{campaign_id}/adventures`, and
  `PATCH /v1/campaigns/{campaign_id}/adventures/{key}`. A referee can send four times that limit to
  `POST /v1/saves/import`, `POST /v1/campaigns`, and `POST /v1/campaigns/import` (33,554,432 bytes by default).
  A larger body gets 413 `content_too_large`.
- **Compression.** Send `Accept-Encoding: gzip`, and the server compresses every response of 1,024
  bytes or more. Most HTTP clients send the header and decompress the response automatically.
- **Conditional requests and caching.** Every 200 response to a `GET` includes a weak `ETag`
  header. Send that `ETag` in `If-None-Match` to check whether your copy is still current: the
  server answers 304 with no body while the content is unchanged, or 200 with the new content when
  it has changed. Successful `GET` responses under `/v1/rules` include
  `Cache-Control: private, max-age=3600`, while other `/v1` `GET` responses include
  `Cache-Control: private, no-cache`.
- **HEAD.** Every `GET` operation also answers `HEAD` with the same status and headers and no body.
- **License link.** A successful response whose body contains Open Game Content, like a rules
  entry, a generated monster, a character, or a session view, includes the header
  `Link: </v1/rules/license>; rel="license"`. Each such operation lists the header with its
  responses.
- **Idempotency keys.** To retry a `POST` under `/v1` without running it twice, send an
  `Idempotency-Key` header (1 to 255 printable ASCII characters with no spaces, such as a UUID) on
  the first request and on every retry. The server stores a 2xx response for 24 hours and returns
  it with `Idempotent-Replayed: true` on a retry. When a request fails with a problem other than
  500 `internal_error`, nothing changed and the server releases the key so a retry runs the
  request again. Keys are scoped to your client.
- **Request ids.** Every response includes an `X-Request-Id` header, such as
  `req_Zk3uY0mWq1x8Jr5cTt2aLw`, which the server logs with the request. Send `X-Request-Id` with 1
  to 128 letters, digits, and `.`, `_`, `~`, or `-` to supply your own id. The server replaces any
  other value with a generated `req_` id.
- **Storage.** The server counts the bytes of the documents it stores for your client: ability
  rolls, characters, adventures, settings, sessions, saves, campaigns, and stored idempotency
  responses. `GET /v1/meta` returns the current count and the limit (`BXAPI_MAX_CLIENT_BYTES`,
  1,073,741,824 bytes by default, or `null` when disabled). At or above the limit, any request that
  would store a document gets 507 `storage_full` until you delete something. You can
  still close or abandon a campaign's run, so you can always finish one, and change a campaign's
  name or ruleset. Send a close or an abandon without an `Idempotency-Key`, because the server would
  have to store the response for the key.
- **Rate limits.** Each client has a token-bucket budget of `BXAPI_RATE_LIMIT_PER_MINUTE` requests
  per server process (600 per minute by default). You can spend the full budget in a burst and
  regain tokens steadily. A request over the limit gets 429 `rate_limited` with the seconds to wait
  in `Retry-After`.

## Refused commands

A command that the B/X rules forbid isn't an HTTP error. `POST /v1/sessions/{session_id}/commands`
and `POST /v1/sessions/{session_id}/members` return 200 with `accepted` set to `false` and osrlib's
`rejections`, and the session doesn't change. An HTTP 4xx or 5xx status means the request itself failed.

## Errors

Every error response is an RFC 9457 problem document with the media type
`application/problem+json`. Branch on `code`, which stays stable across releases. `detail` is a
human-readable sentence of at most 1,000 characters. Each operation lists the codes it can return
and how to handle each one.

```json
{
  "type": "about:blank",
  "title": "Not Found",
  "status": 404,
  "detail": "No session has the id 'ses_nope'.",
  "code": "not_found",
  "request_id": "req_Zk3uY0mWq1x8Jr5cTt2aLw",
  "resource": "session",
  "id": "ses_nope"
}
```

Every problem document includes `type`, `title`, `status`, `detail`, `code`, and `request_id`
(matching the response's `X-Request-Id` header). Specific codes add extra members:

"""
    + _PROBLEM_MEMBERS
    + """

Later releases may add members, so ignore any member your client doesn't recognize.

- For 409 `idempotency_key_in_progress` or `replay_busy`, 429 `rate_limited`, or 503 `database_busy`,
  wait the number of seconds in `Retry-After` before you retry.
- Retry 408 `request_timeout` right away. For 409 `session_busy` or `campaign_busy`, read the session
  or campaign first if you sent `expected_revision`. Otherwise, retry right away.
- If you lose a response, retry a `POST` with the same `Idempotency-Key`. Report a 500 error to the
  server operator with its `request_id`. For other errors, resolve the problem before you retry.
"""
)

TAGS = [
    {
        "name": "meta",
        "description": """
Check that the server is reachable, verify an API key, and inspect the server's versions and your
client's storage usage.

- `GET /health`: returns `{"status": "ok"}` without an API key, for load balancer and container
  health checks.
- `GET /v1/meta`: checks your API key and returns `api_version`, `engine_version`,
  `schema_version` (the document format version), `auth_enabled`, your `client` name and `role`,
  `max_party_size` (the most members a party can have before the server refuses another), and your
  `storage` usage and limit.
""",
    },
    {
        "name": "rules",
        "description": """
Look up the B/X rules for character creation, equipment, encounters, and commands. Use the
wilderness rules to plan a march or calculate a group's chance of escape.

Each list operation returns a page of summaries, and each detail operation returns osrlib's full
model for one entry. Pass an entry's `id` from a list to the matching detail operation. Where a
list accepts `q`, it filters to entries whose `id` or `name` contains that text, ignoring case.
Every 200 response includes `Cache-Control: private, max-age=3600`, because the catalogs change
only when the server's osrlib version changes, and `Link: </v1/rules/license>; rel="license"`,
because the catalogs are Open Game Content. Both `player` and `referee` keys can read every
entry, including details that remain hidden in play until identified, such as whether a magic item
is cursed.

- `GET /v1/rules/classes` and `GET /v1/rules/classes/{class_id}`: character classes and level
  progressions. Use the class id when you create a character.
- `GET /v1/rules/equipment` and `GET /v1/rules/equipment/{item_id}` list and describe gear for
  `purchases` or a session's `purchase_equipment` command. Filter by `q` and `item_type`.
- `GET /v1/rules/spells` and `GET /v1/rules/spells/{spell_id}` list and describe spells. Filter
  by `q`, `class_id`, and `level`. Use spell ids in a new caster's `starting_spell_ids`.
- `GET /v1/rules/languages` lists spoken languages. Use ids with `choosable: true` in `extra_languages`.
- `GET /v1/rules/monsters` and `GET /v1/rules/monsters/{monster_id}` list and describe monster
  templates. Filter by `q` and use the id to generate monsters.
- `GET /v1/rules/magic-items` and `GET /v1/rules/magic-items/{item_id}` list and describe magic
  items. Filter by `q` and `category`.
- `GET /v1/rules/tables` lists the table sets. `GET /v1/rules/tables/{name}` returns `abilities`,
  `combat`, `encounters`, `treasure`, `dungeon-design`, or `retainers`.
- `GET /v1/rules/encounter-table` returns the wandering monster table for a dungeon's `level_number`.
- `GET /v1/rules/wilderness` returns travel costs and encounter chances by terrain.
- `GET /v1/rules/wilderness/march` calculates the rounds to leave a hex at your party's rate.
- `GET /v1/rules/wilderness/evasion` calculates the chance of escape from the terrain, group
  sizes, movement rates, and surprise.
- `GET /v1/rules/commands` and `GET /v1/rules/commands/{command_type}`: all session commands,
  filterable by `kind` (`play` or `referee`) and `mode`, with the JSON Schema for each command's
  request body.
- `GET /v1/rules/license`: the Open Game License 1.0a text and Section 15 notice for the rules
  content.
""",
    },
    {
        "name": "dice",
        "description": """
Roll B/X dice expressions such as `3d6`, `d%`, or `2d6+1x10` outside a session and get every
individual die alongside the final total. The server stores nothing.

A *seed* is an integer from 0 to 2^53 - 1 that determines every random number osrlib draws. Any
caller may pass `seed` to repeat a roll, or omit it to let the server draw and return a new one.

- `POST /v1/dice/roll`: takes `expression`, `times` (1 to 100), and an optional `seed`, and
  returns `rolls` and the `seed` used.
""",
    },
    {
        "name": "generate",
        "description": """
Generate characters, treasure, dungeons, and encounters outside a session. You can prepare a
whole adventure or roll for one room or one day on the road. The server stores no game content.

Every `POST` operation accepts an optional *seed* (an integer from 0 to 2^53 - 1 that determines every
random roll) from any caller and returns the `seed` it used. Sending the same request body with
that `seed` reproduces the exact result on the same osrlib version.

- `POST /v1/generate/character`: takes character creation choices and returns the character,
  derived stats, every creation roll, and `seed`.
- `GET /v1/generate/adventure-sizes` lists level counts and layouts by size. It takes no seed.
- `POST /v1/generate/adventure` builds a complete adventure document from a name, town, size,
  and starting level. To build the dungeon yourself, use the following operations.
- `POST /v1/generate/dungeon` connects empty levels with stairs and lists hidden rooms by level.
- `POST /v1/generate/level` builds a single empty level from a layout and level number.
- `POST /v1/generate/stocked-level` fills a level's empty areas and reports each roll.
- `POST /v1/generate/room` rolls contents, treasure presence, and any encounter for one room
  at a given dungeon level.
- `POST /v1/generate/treasure` rolls coins, valuables, and magic items for a `treasure_type`
  (`A` to `V`) and `tier` (`basic` or `expert`).
- `POST /v1/generate/wilderness-roll` resolves one check by `kind`, such as `encounter_check`.
- `POST /v1/generate/wandering-encounter` returns a row for a dungeon level, a table you supply,
  or a terrain. It doesn't roll how many appear.
- `POST /v1/generate/monsters` rolls hit points for `count` monsters (1 to 100) of one `monster_id`.
- `POST /v1/generate/npc-party` generates nonplayer characters (NPCs) with gear and treasure
  from `kind` (`basic` or `expert`) and `count` (1 to 100).
- `POST /v1/generate/high-level-party` builds a party from a wandering encounter row with `role_counts`.
""",
    },
    {
        "name": "characters",
        "description": """
Create, generate, import, inspect, rename, and delete stored player characters for starting game sessions. Each
session copies its party members when it starts, so play never modifies a stored character and one
stored character can start any number of sessions.

In B/X, players roll six ability scores before choosing a class. An *ability roll* stores those
six scores along with a *seed* (the integer that determines osrlib's random rolls), which the
server never reveals to players. Creating a character from that roll derives hit points and
starting gold from the same seed, so retrying after an invalid choice keeps the same rolls.

1. `POST /v1/ability-rolls` rolls and stores six scores, returning `id`, `scores`, and
   `eligible_class_ids`. `GET /v1/ability-rolls/{roll_id}` reads a stored roll again.
2. `GET /v1/ability-rolls/{roll_id}/adjustment-limits` returns how far the player can trade
   ability points for the class they pick, so your client can disable each control that can't
   change a score.
3. `POST /v1/ability-rolls/{roll_id}/preview` returns the character, hit points, and starting
   gold that the player's choices would give, without storing anything or using the roll. Call it
   as often as the player changes a choice.
4. `POST /v1/characters` creates and stores a first-level character from `ability_roll_id` (or
   freshly rolled scores) and the player's choices.
5. Pass the character's `id` in `character_ids` when you start a session or campaign.

For players who want to start at once, `POST /v1/characters/generate-party` generates and stores a
whole party, outfitted and with spells memorized, or fills the places left in one. Its characters
have the level the adventure calls for, or the `level` you send.

`GET /v1/characters` lists your client's stored characters, `GET /v1/characters/{character_id}`
returns one character with its derived stats, `PATCH /v1/characters/{character_id}` renames one,
and `DELETE /v1/characters/{character_id}` deletes one. Neither a rename nor a delete affects a
session that already has the character. A referee can import an osrlib *character document* (`kind`,
`schema_version`, `engine_version`, and `payload`) with `POST /v1/characters/import`. To roll a
character without storing it, use the character generator.
""",
    },
    {
        "name": "adventures",
        "description": """
List, validate, upload, inspect, and delete adventures that sessions can play. An *adventure*
defines a starting town, encounters, treasure, triggers, and quests. An adventure on a map
can omit dungeons. Every server includes the built-in adventure `builtin-barrow`, so you can start a session
without uploading anything.

An *adventure document* is osrlib's versioned JSON envelope (`kind` set to `"adventure"`,
`schema_version`, `engine_version`, and `payload`), as produced by
[osr-forge](https://github.com/mmacy/osr-forge), [osr-editor](https://github.com/mmacy/osr-editor),
or osrlib. *Adventure info* is the player-safe summary shown before play: title, description,
hooks, recommended party, town, dungeon names, size, and the author's credits, with maps, monsters,
and quests omitted. An adventure's *review* is osrlib's list of problems that don't stop it from
loading, such as a last quest that nobody can complete.

1. `GET /v1/adventures` lists built-in adventures first, followed by your client's uploads.
2. `POST /v1/adventures/validate` checks and reviews an adventure document and returns `valid`
   without storing anything.
3. `POST /v1/adventures` validates, reviews, and stores an adventure document, returning its `adv_`
   id.
4. `GET /v1/adventures/{adventure_id}/review` counts the problems of an adventure for the ruleset
   you'll play with, and lists them for a referee.
5. Use the adventure's `id` as `adventure_id` when you start a session or add it to a campaign.

To play a new dungeon without seeing the map first, `POST /v1/adventures/generate` generates
and stores an adventure and returns its info.

`GET /v1/adventures/{adventure_id}` returns one adventure's player-safe info,
`GET /v1/adventures/{adventure_id}/document` returns the full uploaded document to a referee, and
`GET /v1/adventures/{adventure_id}/parsed` shows a referee the fields and defaults osrlib uses.
`DELETE /v1/adventures/{adventure_id}` deletes a client upload without affecting sessions already
started from it.
""",
    },
    {
        "name": "settings",
        "description": """
Place adventures on a shared map. A *setting* is a hex map with towns. A *placement* identifies
an adventure's home town and dungeon entrances and controls which sites the players see.
Anyone can validate a map they supply. Only a referee can work with stored maps and placements
because they can reveal hidden sites.

1. `POST /v1/settings/validate` checks a setting document without storing it. Send `kind` set to
   `"setting"`, `schema_version`, optional `engine_version`, and the map in `payload`.
2. `POST /v1/settings` stores the document and returns its `set_` id. Upload a new copy to make changes.
3. `GET /v1/settings` lists stored maps. `GET /v1/settings/{setting_id}` returns one map's name and size.
4. `GET /v1/settings/{setting_id}/document` returns the uploaded map, including town ids.
5. `POST /v1/adventures/{adventure_id}/placement-checks` checks a placement on that map and
   reviews the adventure. Use the placement in a session or campaign.
6. `DELETE /v1/settings/{setting_id}` removes the stored map. Existing games retain their copies.
""",
    },
    {
        "name": "sessions",
        "description": """
Play one adventure with a party. A *session* records one game, either on its own or as a
visit to an adventure in a campaign. A standalone game starts in `town`. A campaign visit can
also start in `traveling` on the road or `returning` while the game waits for `resume_adventure`.

- A *command* is one action sent to the session, such as
  `{"command_type": "move_party", "direction": "east"}`, which osrlib either accepts or refuses.
- A *mode* is the current phase of play (`town`, `traveling`, `exploring`, `encounter`, `battle`,
  `tactical`, `returning`, `game_over`, `victory`, or `left`), which determines which commands are
  legal. Check `mode` after every command. In `battle` you declare a whole round at once. In `tactical`
  each member moves and acts on a grid of 5-foot squares. With `combat_mode` set to `"tactical"`,
  dungeon fights start on the grid. On a wilderness hex a fight starts there or switches from `battle`
  to `tactical` when a group willing to fight comes within 120 feet of a living member.
- An *event* is one recorded occurrence from a command, trigger, or quest, marked visible to all
  players (`player`) or to the referee alone (`referee`). A player gets osrlib's player copy of
  each player event, which blanks each field that can contain an id the adventure's author wrote.
- The *revision* counts accepted command requests in the session, starting at 0. A request that
  osrlib logs as several commands, such as a rest of several days, adds 1.
- The *player view* is everything the players may see at the current revision, whereas the
  *referee view* exposes the hidden map, monster hit points, flags, and logs to a referee.

1. `POST /v1/sessions` starts a session in `town` at revision 0 from an `adventure_id` and
   `character_ids` (or a referee's `party_document`).
2. `GET /v1/sessions/{session_id}/commands` lists the commands legal in the current mode for your
   role. The rules catalog has each command's body schema.
3. `POST /v1/sessions/{session_id}/commands` executes one command and returns `accepted`,
   `rejections`, `events`, `messages`, `mode`, `ended`, and `revision` (plus `view` when you pass
   `include=view`).
4. `GET /v1/sessions/{session_id}/view` returns the player view when you didn't request
   `include=view` in step 3.
5. Repeat steps 2 to 4 until `ended` is `true`.

To check a move or fill in a menu before you send a command, use a preview or look up a rule.

- `POST /v1/sessions/{session_id}/commands/preview` returns the rejections for a proposed command.
- `POST /v1/sessions/{session_id}/payment/preview` shows the coins and goods each member would pay.
- `POST /v1/sessions/{session_id}/battle-round/preview` checks declarations and targets for an abstract battle.
- `GET /v1/sessions/{session_id}/tactical-round/preview` lists declarations for a round on a grid.
- `GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview` lists moves and actions on a member's turn.
- `POST /v1/sessions/{session_id}/tactical-area/preview` shows which squares and creatures an action affects.
- `GET /v1/sessions/{session_id}/rules/spells/{spell_id}` returns a spell from the player view.
- `GET /v1/sessions/{session_id}/rules/classes/{class_id}` returns a party member's class definition.

`GET /v1/sessions/{session_id}/events` pages through the event log after a reconnect, and
`GET /v1/sessions/{session_id}/referee-view` returns the full game state to a referee, and
`POST /v1/sessions/{session_id}/members` lets a referee add one of your stored characters to the party.
`POST /v1/sessions/{session_id}/saves` saves the session. `GET /v1/sessions` lists your sessions,
`GET /v1/sessions/{session_id}` reads session metadata, `PATCH /v1/sessions/{session_id}` renames a
session, and `DELETE /v1/sessions/{session_id}` deletes a session while keeping its saves.
To find sessions and saves from a run, filter either list by `campaign_id` and `campaign_run`.

The server runs one command, view read, or event-log read at a time per session. A request that
waits longer than 5 seconds for the session lock gets 409 `session_busy`.

**Syncing, retries, and reconnects:**

- **Lost `POST` response:** Send a fresh `Idempotency-Key` with each new `POST` and reuse that key
  on retries so the server replays the stored 2xx outcome instead of running the move twice.
- **Guarding against concurrent moves:** Track `revision` from `POST /v1/sessions`,
  `GET /v1/sessions/{session_id}`, `GET /v1/sessions/{session_id}/commands`, or `CommandOutcome`
  (standalone `PlayerView` omits `revision`, so pass `include=view` on commands or pair view reads
  with `GET /v1/sessions/{session_id}`). Pass `expected_revision` on commands. On 409
  `revision_conflict`, refresh `GET /v1/sessions/{session_id}/view` before deciding your next
  move. On 409 `session_busy`, check `GET /v1/sessions/{session_id}` first if you sent
  `expected_revision`, or retry directly if you didn't.
- **Polling:** Send the previous `ETag` in `If-None-Match` on `GET /v1/sessions/{session_id}` or
  `GET /v1/sessions/{session_id}/view` to receive 304 with no body while state is unchanged.
- **Catching up on events:** `after` and `next_after` on `GET /v1/sessions/{session_id}/events`
  count events for the requested `visibility` and advance independently of `revision`. Persist
  `next_after` from `/events` rather than adding `len(CommandOutcome.events)` whenever another
  client or referee might also act on the session.
""",
    },
    {
        "name": "saves",
        "description": """
List, inspect, relabel, restore, export, import, and delete saved games. A *save* snapshots a
session after its last accepted command. Restoring a save starts a new session at revision 0 from
that snapshot while leaving both the save and the original session unchanged.

A *save document* is osrlib's versioned JSON envelope (`kind` set to `"save"`, `schema_version`,
`engine_version`, and `payload`) containing the full game state, including the master seed,
unexplored map, monster hit points, and logs. Because it exposes hidden state, only a referee may
export or import a save document.

1. Save a session and record the `sav_` id.
2. `GET /v1/saves` lists your saves. Filter by `session_id`, `campaign_id`, or `campaign_run` in any combination.
   `GET /v1/saves/{save_id}` returns one save's metadata.
3. `POST /v1/saves/{save_id}/restore` starts a new session from the save.
4. To check whether the commands still produce the saved state, a referee can replay the log
   with `POST /v1/saves/{save_id}/replay`. A replay changes neither the save nor the session.

`PATCH /v1/saves/{save_id}` updates or clears a save's `label`, and `DELETE /v1/saves/{save_id}`
deletes a save without affecting sessions restored from it. A referee exports a save document with
`GET /v1/saves/{save_id}/document` and imports one on any compatible server with
`POST /v1/saves/import`. A save and each session you restore from it keep the original session's
`campaign` link. An imported save always has `campaign` set to `null`.
""",
    },
    {
        "name": "campaigns",
        "description": """
Take a party through several adventures. A *campaign* records the party between games and
each adventure's progress. A *run* is one visit to an adventure. Play it as a session.
Only one run can be open at a time.

1. `POST /v1/campaigns` creates a campaign and returns its `cmp_` id. To promote an ended standalone game,
   use `POST /v1/sessions/{session_id}/campaign`. Either role can send `keep: "party"` after a win or
   a departure in town. A referee can send `keep: "adventure"` to record the game as run 1.
   Save before leaving on the road so you can restore that save and leave in town if promotion fails.
   A referee can also export an ended session's party with `GET /v1/sessions/{session_id}/party-state`.
2. A referee adds an adventure under a unique `key` with `POST /v1/campaigns/{campaign_id}/adventures`
   and can publish it or change its placement with `PATCH /v1/campaigns/{campaign_id}/adventures/{key}`.
3. `GET /v1/campaigns/{campaign_id}/adventures` lists adventure keys. Players see published
   adventures and any adventure someone has opened before. On a map, check for `placed: true` first.
4. `POST /v1/campaigns/{campaign_id}/runs` takes a key and returns a run number and a session.
5. When play ends, send the session id to `POST /v1/campaigns/{campaign_id}/runs/{run}/close`
   to update the party. To discard the run's progress, use
   `POST /v1/campaigns/{campaign_id}/runs/{run}/abandon`.
6. `GET /v1/campaigns/{campaign_id}/view` shows the party between games and adventures you've visited.
   `GET /v1/campaigns/{campaign_id}/referee-view` also shows a referee the unopened adventures.

`GET /v1/campaigns` lists campaigns. `GET /v1/campaigns/{campaign_id}` returns the open run,
the last ended run, and the campaign's revision, which counts changes separately from the session.
Use `PATCH /v1/campaigns/{campaign_id}` to rename a campaign or, as a referee, replace its ruleset
between runs. `DELETE /v1/campaigns/{campaign_id}` removes the campaign and leaves sessions and saves intact.

A referee can transfer a campaign with `GET /v1/campaigns/{campaign_id}/document` and
`POST /v1/campaigns/import`. For an open run, also transfer and restore a save, then link
the new session with `PUT /v1/campaigns/{campaign_id}/runs/{run}/session`.
See [Play a campaign](https://mmacy.github.io/bxapi/docs/play-a-campaign/).
""",
    },
]

SHARED_ERRORS = problem_responses(
    {
        401: [
            "`unauthorized`: The request has no API key or has an unknown key. Send "
            "`Authorization: Bearer <key>` with a key configured on the server. Retrying the same request fails."
        ],
        421: [
            "`misdirected_request`: The server runs without API keys, and the request's `Host` header isn't "
            "`localhost`, `127.0.0.1`, or `[::1]`. Call the server by one of those names, or configure API keys on "
            "the server. A server with API keys never returns this code."
        ],
        422: [VALIDATION_ERROR],
        429: [
            "`rate_limited`: Your client exceeded the per-minute request budget (`BXAPI_RATE_LIMIT_PER_MINUTE`, 600 "
            "by default). Wait the seconds in the `Retry-After` header and retry. Requests without a valid API key "
            "share a separate budget and receive 429 instead of 401 `unauthorized` when that budget is exhausted."
        ],
        500: [INTERNAL_ERROR],
        503: [
            "`database_busy`: The server waited 5 seconds for the SQLite write lock while other processes wrote. "
            "Wait the 1 second in the `Retry-After` header and retry."
        ],
    }
)
SHARED_ERRORS[401]["headers"] = {
    "WWW-Authenticate": {
        "description": "`Bearer`, the authentication scheme the server accepts.",
        "schema": {"type": "string"},
    }
}
SHARED_ERRORS[429]["headers"] = {
    "Retry-After": {
        "description": "Whole seconds to wait before retrying, at least `1`.",
        "schema": {"type": "integer"},
    }
}
SHARED_ERRORS[503]["headers"] = {
    "Retry-After": {
        "description": "For `database_busy`, wait 1 second before you retry.",
        "schema": {"type": "integer"},
    }
}

_BODY_ERRORS = {
    400: "- `bad_request`: The body doesn't decode as text, or contains a disallowed value: an integer with more "
    "than 4,300 digits, `NaN`, `Infinity`, a number too large for a 64-bit float, a string with half of a UTF-16 "
    f"surrogate pair, or arrays and objects nested more than {MAX_JSON_DEPTH} levels deep. Check `detail` and send "
    "UTF-8 JSON without those values. Retrying the same body fails.",
    408: "- `request_timeout`: The full request body didn't arrive within `BXAPI_BODY_TIMEOUT_SECONDS` (30 seconds "
    "by default). Retry the request.",
    413: "- `content_too_large`: The request body exceeds the limit for document operations (`BXAPI_MAX_BODY_BYTES`, "
    "8,388,608 bytes by default). Send a smaller body. Retrying the same body fails.",
    415: "- `unsupported_media_type`: The request includes a non-empty body without a JSON `Content-Type` header. "
    "Send `Content-Type: application/json`.",
}

_SMALL_BODY_TOO_LARGE = (
    f"- `content_too_large`: The request body exceeds {SMALL_BODY_BYTES:,} bytes (the limit for operations that take "
    "no document), or exceeds `BXAPI_MAX_BODY_BYTES` when set lower. Send a smaller body. Retrying the same body "
    "fails."
)

_SCHEMAS = "#/components/schemas/"
_PROBLEM_REF = _SCHEMAS + "Problem"
_FASTAPI_VALIDATION_REF = _SCHEMAS + "HTTPValidationError"


def operation_id(route: APIRoute) -> str:
    """Use the endpoint function name as the generated client method name."""
    return route.name


def _refs(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref" and isinstance(item, str):
                yield item
            else:
                yield from _refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _refs(item)


def _problem_content() -> dict[str, Any]:
    return {PROBLEM_MEDIA_TYPE: {"schema": {"$ref": _PROBLEM_REF}}}


def _describe_problems(
    schema: dict[str, Any], small_body_operations: frozenset[str], import_operations: frozenset[str]
) -> None:
    for path_name, path in schema.get("paths", {}).items():
        for operation in path.values():
            responses = operation.setdefault("responses", {})
            if path_name.startswith("/v1/") and "requestBody" in operation:
                for status, description in _BODY_ERRORS.items():
                    if status == 413 and operation.get("operationId") in small_body_operations:
                        description = _SMALL_BODY_TOO_LARGE
                    elif status == 413 and operation.get("operationId") in import_operations:
                        description = (
                            "- `content_too_large`: The body exceeds `BXAPI_MAX_BODY_BYTES` (8,388,608 bytes by "
                            "default) for a player or four times that limit (33,554,432 bytes by default) for a "
                            "referee. Send a smaller body or ask the operator to raise the limit."
                        )
                    responses.setdefault(str(status), {"description": description, "content": _problem_content()})
            for response in responses.values():
                json_schema = response.get("content", {}).get("application/json", {}).get("schema", {})
                if json_schema.get("$ref") in (_PROBLEM_REF, _FASTAPI_VALIDATION_REF):
                    # FastAPI documents every response model as application/json. The server
                    # sends every error as a problem document.
                    response["content"] = _problem_content()
    schemas = schema.get("components", {}).get("schemas", {})
    # HTTPValidationError refers to ValidationError, so check it first.
    for name in ("HTTPValidationError", "ValidationError"):
        rest = {
            "paths": schema.get("paths", {}),
            "schemas": {key: value for key, value in schemas.items() if key != name},
        }
        if name in schemas and _SCHEMAS + name not in set(_refs(rest)):
            del schemas[name]


_IDEMPOTENCY_ERRORS = {
    "409": [
        "`idempotency_key_in_progress`: The first request with this `Idempotency-Key` is still running. Wait the 1 "
        "second in the `Retry-After` header and retry.",
        "`idempotency_key_interrupted`: The server failed or stopped while handling the first request with this "
        "`Idempotency-Key` and has no record of whether it took effect. Inspect the target resource first. If the "
        "change didn't take effect, send the request again with a new key.",
    ],
    "422": [
        "`idempotency_key_reused`: Your client already sent this `Idempotency-Key` with a different method, path, "
        "query, body, or role. Generate a new key for each distinct request.",
    ],
}


def _describe_idempotency(schema: dict[str, Any]) -> None:
    key = {
        "name": IDEMPOTENCY_KEY_HEADER,
        "in": "header",
        "required": False,
        "description": "Client-chosen key (1 to 255 printable ASCII characters with no spaces, such as a UUID) that "
        "deduplicates retries of this `POST` for 24 hours. Resending the identical request with the same key returns "
        "the stored 2xx response with `Idempotent-Replayed: true` instead of running the operation again.",
        "schema": {"type": "string", "minLength": 1, "maxLength": 255, "pattern": "^[!-~]+$"},
        "example": "0b6f7c1e-3f9a-4f0e-9f57-2d1c6e8a4b11",
    }
    # One definition of the response header, which every POST operation refers to.
    schema.setdefault("components", {}).setdefault("headers", {})[REPLAYED_HEADER] = {
        "description": "`true` when the response is replayed from an earlier `POST` with the same `Idempotency-Key`. "
        "Omitted on the initial response.",
        "schema": {"type": "string", "enum": ["true"]},
    }
    replayed = {"$ref": f"#/components/headers/{REPLAYED_HEADER}"}
    for path_name, path in schema.get("paths", {}).items():
        operation = path.get("post")
        if operation is None or not path_name.startswith("/v1/"):
            continue
        operation.setdefault("parameters", []).append(dict(key))
        responses = operation.setdefault("responses", {})
        for status, response in responses.items():
            if status.startswith("2"):
                response.setdefault("headers", {})[REPLAYED_HEADER] = replayed
        for status, entries in _IDEMPOTENCY_ERRORS.items():
            listed = "\n".join(f"- {entry}" for entry in entries)
            response = responses.setdefault(status, {"description": "", "content": _problem_content()})
            response["description"] = "\n".join(part for part in (response["description"], listed) if part)
        retry_after = responses["409"].setdefault("headers", {})
        codes = "`idempotency_key_in_progress`"
        if operation["operationId"] == "replay_save":
            codes += " or `replay_busy`"
        retry_after["Retry-After"] = {
            "description": f"For {codes}, wait 1 second before you retry.",
            "schema": {"type": "integer"},
        }


_STORAGE_FULL = (
    "- `storage_full`: Stored documents for your client have reached `BXAPI_MAX_CLIENT_BYTES` (1,073,741,824 bytes by "
    "default). Generating a party or opening a campaign's run also returns this code below the limit, when the "
    "characters before the last one, or the run's new session, would bring your stored documents to it. `used_bytes` "
    "and `max_bytes` report your current usage and limit, and the request stored nothing. "
    "Delete unused sessions, saves, adventures, characters, campaigns, or settings, then retry. Stateless operations "
    "such as dice rolls return this code only when `Idempotency-Key` is set, because storing the replay response "
    "counts toward the limit."
)


def _describe_storage(schema: dict[str, Any], small_body_operations: frozenset[str]) -> None:
    # Any POST can store an idempotency response. A PATCH needs room only when it stores a document.
    for path_name, path in schema.get("paths", {}).items():
        if not path_name.startswith("/v1/"):
            continue
        for method, operation in path.items():
            if method == "post" or (method == "patch" and operation["operationId"] not in small_body_operations):
                operation.setdefault("responses", {})["507"] = {
                    "description": _STORAGE_FULL,
                    "content": _problem_content(),
                }


def _describe_conditional_gets(schema: dict[str, Any]) -> None:
    if_none_match = {
        "name": "If-None-Match",
        "in": "header",
        "required": False,
        "description": "The `ETag` of a cached response for this request, such as "
        '`W/"5f0c1b6de0a94d7f8f3f0f5b7a1c2d3e"`, or `*`. While the content is unchanged, the server answers 304 '
        "with no body.",
        "schema": {"type": "string"},
        "example": 'W/"5f0c1b6de0a94d7f8f3f0f5b7a1c2d3e"',
    }
    headers = schema.setdefault("components", {}).setdefault("headers", {})
    headers["ETag"] = {
        "description": "Weak entity tag for the uncompressed response body, such as "
        '`W/"5f0c1b6de0a94d7f8f3f0f5b7a1c2d3e"`. Send it in `If-None-Match` to check whether the content has '
        "changed.",
        "schema": {"type": "string"},
    }
    etag = {"$ref": "#/components/headers/ETag"}
    rules_cache = {
        "description": f"`{RULES_CACHE_CONTROL}`. Rules catalogs change only when the server's osrlib version changes.",
        "schema": {"type": "string"},
    }
    revalidate_cache = {
        "description": f"`{REVALIDATE}`. Revalidate with `If-None-Match` before reusing a cached copy.",
        "schema": {"type": "string"},
    }
    for path_name, path in schema.get("paths", {}).items():
        operation = path.get("get")
        if operation is None:
            continue
        operation.setdefault("parameters", []).append(dict(if_none_match))
        responses = operation.setdefault("responses", {})
        ok_headers = responses.setdefault("200", {}).setdefault("headers", {})
        ok_headers["ETag"] = etag
        not_modified_headers: dict[str, Any] = {"ETag": etag}
        if path_name.startswith("/v1/rules/"):
            ok_headers["Cache-Control"] = dict(rules_cache)
            not_modified_headers["Cache-Control"] = dict(rules_cache)
        elif path_name.startswith("/v1/"):
            ok_headers["Cache-Control"] = dict(revalidate_cache)
            not_modified_headers["Cache-Control"] = dict(revalidate_cache)
        responses["304"] = {
            "description": "The response whose `ETag` you sent in `If-None-Match` is still current. The response "
            "has no body.",
            "headers": not_modified_headers,
        }


def _describe_request_ids(schema: dict[str, Any]) -> None:
    # One header definition, which every response of every operation refers to.
    schema.setdefault("components", {}).setdefault("headers", {})[REQUEST_ID_HEADER] = {
        "description": "The request identifier, such as `req_Zk3uY0mWq1x8Jr5cTt2aLw`, which the server logs with "
        "the request. Echoes the request's `X-Request-Id` header when it contains 1 to 128 letters, digits, and "
        "`.`, `_`, `~`, or `-`. Otherwise the server generates a `req_` id.",
        "schema": {"type": "string"},
    }
    reference = {"$ref": f"#/components/headers/{REQUEST_ID_HEADER}"}
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            for response in operation.get("responses", {}).values():
                response.setdefault("headers", {})[REQUEST_ID_HEADER] = reference


def _describe_license_links(schema: dict[str, Any], operations: frozenset[str]) -> None:
    # One header definition, which the successful and 304 responses of each operation that links the license refer to.
    schema.setdefault("components", {}).setdefault("headers", {})["Link"] = {
        "description": f"`{LICENSE_LINK}`. The body contains Open Game Content under the Open Game License 1.0a, "
        f"and `GET {LICENSE_PATH}` returns the license.",
        "schema": {"type": "string"},
    }
    reference = {"$ref": "#/components/headers/Link"}
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            if operation.get("operationId") not in operations:
                continue
            for status, response in operation.get("responses", {}).items():
                if status.startswith("2") or status == "304":
                    response.setdefault("headers", {})["Link"] = reference


def _discriminators(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        if isinstance(value.get("discriminator"), dict):
            yield value
        for item in value.values():
            yield from _discriminators(item)
    elif isinstance(value, list):
        for item in value:
            yield from _discriminators(item)


def _require_discriminators(schema: dict[str, Any]) -> None:
    # osrlib gives each tag field, like `command_type`, a default, so pydantic leaves it out of
    # `required`. A union can't be narrowed on an optional property, and the server needs the tag
    # to pick the member anyway, so this function removes `default` and adds the tag to `required`
    # in each member that a discriminator refers to.
    schemas = schema.get("components", {}).get("schemas", {})
    for union in list(_discriminators(schema)):
        tag = union["discriminator"]["propertyName"]
        members = set(union["discriminator"].get("mapping", {}).values())
        members.update(option.get("$ref") for option in union.get("oneOf", []) if isinstance(option, dict))
        for ref in members:
            if not isinstance(ref, str) or not ref.startswith(_SCHEMAS):
                continue
            member = schemas.get(ref.removeprefix(_SCHEMAS))
            if member is not None and tag in member.get("properties", {}):
                member["properties"][tag].pop("default", None)
                required = member.setdefault("required", [])
                if tag not in required:
                    required.append(tag)


_QUERY_VALIDATION_ERROR = (
    "- `validation_error`: A query parameter has the wrong type or is out of range. `errors` lists the first 20 "
    "problems, and the `loc` of each is the path to the value. Fix the request before you send it again."
)


def _can_fail_validation(parameter: dict[str, Any]) -> bool:
    if parameter["in"] == "query":
        return True
    if parameter["in"] == "path":
        # A path parameter that takes any string matches every request that reaches the route.
        constraints = set(parameter["schema"]) - {"type", "title", "description"}
        return parameter["schema"].get("type") != "string" or bool(constraints)
    return False


def _describe_validation_errors(schema: dict[str, Any]) -> None:
    # The shared 422 entry describes a request body. An operation without a body fails validation only on a query
    # parameter or a constrained path parameter, and an operation with neither never returns `validation_error`.
    shared = f"- {VALIDATION_ERROR}"
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            responses = operation.get("responses", {})
            response = responses.get("422")
            if response is None or "requestBody" in operation:
                continue
            entries = response["description"].split("\n")
            if shared not in entries:
                continue
            if any(_can_fail_validation(parameter) for parameter in operation.get("parameters", [])):
                entries[entries.index(shared)] = _QUERY_VALIDATION_ERROR
            else:
                entries.remove(shared)
            if entries:
                response["description"] = "\n".join(entries)
            else:
                del responses["422"]


# Google-style `Examples:` and `Attributes:` sections: the heading, then lines that are blank or indented.
# `Attributes:` repeats the schema's properties, and `Examples:` contains Python snippets for osrlib callers.
_STRIPPED_SECTIONS = re.compile(r"^(?:Examples|Attributes):\n(?:(?: {4}.*)?\n)*(?: {4}.*)?", re.MULTILINE)
_MODES_SECTION = re.compile(r"^Modes:\n {4}(.+)$", re.MULTILINE)
_DOC_SECTION = re.compile(r"^(Rejections|Events|Raises):\n((?:(?: {4}.*)?\n)*(?: {4}.*)?)", re.MULTILINE)
_EXCEPTION_PREFIX = re.compile(r"^(?:ValueError|ContentValidationError): (?:If )?", re.MULTILINE)
_PYTHON_BLOCK = re.compile(r"^`{3}python\n.*?^`{3}$", re.MULTILINE | re.DOTALL)
_BLANK_LINES = re.compile(r"\n{3,}")
_PYTHON_LITERALS = {"`None`": "`null`", "`True`": "`true`", "`False`": "`false`"}
# Keys whose values are data, not schemas, so a `description` key inside them isn't a description.
_DATA_KEYS = frozenset({"default", "enum", "example", "examples", "const"})

_COMMAND_SOURCE_DESCRIPTION = (
    "Referee only. Who or what issued the command, such as a trigger id, a quest id, or the name of a subsystem in "
    "your application (at least 1 character), or `null` when unset. The session records `source` in `command_log` "
    "without changing how the command executes. A player who sets `source` gets 403 `referee_required`."
)

_SCHEMA_OVERRIDES = {
    "AbilityScore": (
        "One of the six B/X ability scores: `str` (Strength), `int` (Intelligence), `wis` (Wisdom), `dex` "
        "(Dexterity), `con` (Constitution), or `cha` (Charisma). Score objects use these six lowercase strings as "
        "keys and require all six."
    ),
    "CoinDenomination": (
        "One of the five B/X coin denominations: `pp` (platinum), `gp` (gold), `ep` (electrum), `sp` (silver), or "
        "`cp` (copper). Each value matches the corresponding field name on `Coins`."
    ),
    "JsonObject": "A JSON object with string keys.",
}


def _format_doc_section(match: re.Match[str]) -> str:
    heading, body = match.group(1), match.group(2)
    dedented = "\n".join(line.removeprefix("    ") for line in body.splitlines()).strip()
    if heading != "Raises":
        return f"**{heading}:**\n\n{dedented}\n\n"
    # Join wrapped lines of each `Exception: If ...` entry, then turn each into a validation bullet.
    joined = re.sub(r"\n {4}", " ", dedented)
    bullets = [f"- Invalid when {_EXCEPTION_PREFIX.sub('', line)}" for line in joined.splitlines() if line.strip()]
    return "**Validation:**\n\n" + "\n".join(bullets) + "\n\n"


def _json_description(text: str) -> str:
    text = _PYTHON_BLOCK.sub("", _STRIPPED_SECTIONS.sub("", text))
    text = _MODES_SECTION.sub(r"**Modes:** \1", text)
    text = _DOC_SECTION.sub(_format_doc_section, text)
    text = _BLANK_LINES.sub("\n\n", text).strip()
    for python, json_value in _PYTHON_LITERALS.items():
        text = text.replace(python, json_value)
    return text


def _describe_in_json_terms(value: object) -> None:
    # osrlib's docstrings become the descriptions of its models. Their examples are Python code that a client of the
    # HTTP API can't run, and they write `None`, `True`, and `False` where a client reads JSON.
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "description" and isinstance(item, str):
                value[key] = _json_description(item)
            elif key not in _DATA_KEYS:
                _describe_in_json_terms(item)
    elif isinstance(value, list):
        for item in value:
            _describe_in_json_terms(item)


def _describe_commands_and_schemas(schema: dict[str, Any]) -> None:
    schemas = schema.get("components", {}).get("schemas", {})
    for name, description in _SCHEMA_OVERRIDES.items():
        if name in schemas:
            schemas[name]["description"] = description
    command_body = (
        schema.get("paths", {})
        .get("/v1/sessions/{session_id}/commands", {})
        .get("post", {})
        .get("requestBody", {})
        .get("content", {})
        .get("application/json", {})
        .get("schema", {})
    )
    for option in command_body.get("oneOf", []):
        ref = option.get("$ref") if isinstance(option, dict) else None
        if not isinstance(ref, str) or not ref.startswith(_SCHEMAS):
            continue
        member = schemas.get(ref.removeprefix(_SCHEMAS), {})
        properties = member.get("properties", {})
        tag = properties.get("command_type")
        if isinstance(tag, dict) and isinstance(tag.get("const"), str):
            tag["description"] = f'Always `"{tag["const"]}"`. Pass it in every request body to select this command.'
        issuer = properties.get("source")
        if isinstance(issuer, dict):
            issuer["description"] = _COMMAND_SOURCE_DESCRIPTION
    paths = schema.get("paths", {})
    if "/v1/generate/character" in paths and "/v1/generate/treasure" in paths:
        reordered: dict[str, Any] = {}
        character_path = paths["/v1/generate/character"]
        for path_name, item in paths.items():
            if path_name == "/v1/generate/character":
                continue
            if path_name == "/v1/generate/treasure":
                reordered["/v1/generate/character"] = character_path
            reordered[path_name] = item
        schema["paths"] = reordered


def install_openapi(app: FastAPI) -> None:
    """Install the OpenAPI schema builder that documents bxapi's shared HTTP behavior.

    Args:
        app: The application that serves the schema.
    """

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = get_openapi(
                title=app.title,
                version=app.version,
                description=app.description,
                routes=app.routes,
                tags=app.openapi_tags,
                license_info=app.license_info,
            )
            small_body_operations = frozenset(
                route.name
                for router in V1_ROUTERS
                for route in router.routes
                if isinstance(route, APIRoute) and body_limit(route.endpoint) is not None
            )
            licensed_operations = frozenset(
                route.name
                for router in V1_ROUTERS
                for route in router.routes
                if isinstance(route, APIRoute) and links_license(route)
            )
            import_operations = frozenset(
                route.name
                for router in V1_ROUTERS
                for route in router.routes
                if isinstance(route, APIRoute) and allows_import(route.endpoint)
            )
            _describe_problems(schema, small_body_operations, import_operations)
            _describe_validation_errors(schema)
            _describe_idempotency(schema)
            _describe_storage(schema, small_body_operations)
            _describe_conditional_gets(schema)
            _describe_license_links(schema, licensed_operations)
            _describe_request_ids(schema)
            _require_discriminators(schema)
            _describe_in_json_terms(schema.get("components", {}).get("schemas", {}))
            _describe_commands_and_schemas(schema)
            add_examples(schema)
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi
