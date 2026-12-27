# bxapi

bxapi is an HTTP API for the 1981 B/X (Basic/Expert) fantasy adventure game rules, built with [FastAPI](https://fastapi.tiangolo.com/) on [osrlib](https://github.com/mmacy/osrlib-python). Your client renders the interface and reads player input, while bxapi rolls dice, enforces B/X rules, persists games in SQLite, and serializes concurrent requests to each active game.

Use the stateless endpoints to query rules catalogs, roll dice, or generate characters, treasure, rooms, monsters, dungeon maps, and adventures without storing anything. Use the stateful endpoints to store characters and adventures (the towns, dungeons, and encounters a party plays), run dungeon-crawl sessions (active games in progress), and branch from saved snapshots.

## Prerequisites

- [git](https://git-scm.com/) to clone the repository.
- [uv](https://docs.astral.sh/uv/) to install dependencies and run the server. If Python 3.14 isn't installed, uv downloads it automatically.
- [curl](https://curl.se/) to send test requests from a terminal.

## Get it running

1. Clone the repository and start the server in local anonymous mode:

   ```sh
   git clone https://github.com/mmacy/bxapi.git
   cd bxapi
   BXAPI_ALLOW_ANONYMOUS=true uv run bxapi
   ```

   The first run takes longer while uv downloads Python 3.14 and installs dependencies. When startup finishes, the server listens on <http://127.0.0.1:8640>.

   Without configured API keys, bxapi starts only when `BXAPI_ALLOW_ANONYMOUS` is `true`. In that mode, the server requires no key, assigns callers to the `local` client with the `referee` role (which exposes hidden game state and referee commands), and accepts `/v1` requests only when the `Host` header is `localhost`, `127.0.0.1`, or `[::1]`. Use `BXAPI_ALLOW_ANONYMOUS=true` only on your workstation. Before exposing a server on a network, configure API keys as described in [Configure and deploy](docs/configuration.md#deploy-for-other-callers).

2. In a second terminal, check that the server is listening:

   ```sh
   curl -sS http://127.0.0.1:8640/health
   ```

   ```json
   {"status":"ok"}
   ```

3. Send a seeded roll to [`POST /v1/dice/roll`](https://mmacy.github.io/bxapi/reference/endpoint/dice#operation-roll_dice):

   ```sh
   curl -sS -X POST http://127.0.0.1:8640/v1/dice/roll -H "Content-Type: application/json" -d '{"expression": "3d6", "seed": 7}'
   ```

   ```json
   {"expression":"3d6","seed":7,"rolls":[{"rolls":[3,2,4],"modifier":0,"multiplier":1,"total":9}]}
   ```

   Passing `seed` reproduces the same roll on every run, whereas omitting `seed` lets the server pick and return a random one.

To start playing at the entrance to the Barrow, run [`quickstart.py`](examples/quickstart.py) in the second terminal. It creates seven equipped characters from the [roster](examples/roster.json), prepares their spells, and prints the URLs you can use to take your next turn.

```sh
uv run python examples/quickstart.py
```

To create a party and fight a battle step by step, follow [Play a game](docs/play-a-game.md). To watch a script play the first battle automatically, run [`examples/play_barrow.py`](examples/README.md#run-the-script).

## API reference and OpenAPI

The [API reference](https://mmacy.github.io/bxapi/reference/) documents every endpoint, parameter, request and response schema, convention, and error code, with a tested `curl` command for each operation.

A running server also serves interactive Swagger UI documentation at <http://127.0.0.1:8640/docs>, ReDoc at <http://127.0.0.1:8640/redoc>, and the raw OpenAPI 3.1 specification at <http://127.0.0.1:8640/openapi.json>:

```sh
curl -sS http://127.0.0.1:8640/openapi.json > openapi.json
```

To export the same OpenAPI document without starting a server, run `bxapi.openapi`. It builds the application with fixed in-memory settings, ignores `BXAPI_` environment variables and `.env`, and writes the JSON specification to standard output:

```sh
uv run python -m bxapi.openapi > openapi.json
```

## Guides

Read the guides and reference on GitHub or at <https://mmacy.github.io/bxapi/>:

- [Play a game](docs/play-a-game.md): step-by-step `curl` walkthrough from rolling ability scores through a saved battle and a battle on a grid of squares.
- [Play a campaign](docs/play-a-campaign.md) shows how to take a party between adventures, travel on a shared map, and move a game to another server.
- [Build a client](docs/client-guide.md): key topologies, game-loop state, retries and concurrency, custom and generated adventures, and referee workflows.
- [Configure and deploy](docs/configuration.md): `BXAPI_` environment variables, API key generation, CORS, SQLite backups, reverse proxies, and multi-process setups.
- [Example client](examples/README.md) shows how to start a game with a ready-made party or play the first battle automatically.
- [API reference](https://mmacy.github.io/bxapi/reference/): every endpoint, request and response schema, HTTP convention, and error code.
- [Open Game License](LICENSE-OGL.md): which parts of bxapi are Open Game Content, and the full license text.

## Contribute

Every pull request must pass these checks:

```sh
uv run ruff format --check
uv run ruff check
uv run pyright
uv run pytest -n auto
```

If you change documentation, routes, models, or OpenAPI examples, build the Docusaurus site in `website/` as well. Building the site requires [Node.js](https://nodejs.org/) 22 or later:

```sh
cd website
npm ci
npm run build
```

Read [AGENTS.md](AGENTS.md) for contributor rules and [docs/spec.md](docs/spec.md) for the API contract.

## License

The code is licensed under the [MIT license](LICENSE).

The rules and game content that the API returns come from osrlib, which compiles them from the Old-School Essentials System Reference Document. They're Open Game Content under the Open Game License 1.0a. [`LICENSE-OGL.md`](LICENSE-OGL.md) contains the license and its Section 15 copyright notice, and lists which parts of bxapi are Open Game Content:

- The rules and game content in API responses. Each successful response that contains it has the header `Link: </v1/rules/license>; rel="license"`.
- The rules and game content in the recorded example responses in `src/bxapi/openapi_examples.json`.
- The passages of the System Reference Document that osrlib's docstrings quote, which appear in the OpenAPI document and the API reference.

The rest of bxapi, including the built-in adventure in `src/bxapi/data/barrow.json`, is MIT-licensed and isn't Open Game Content. [`GET /v1/rules/license`](https://mmacy.github.io/bxapi/reference/endpoint/rules#operation-get_license) returns the license to API callers.

bxapi is an independent project and is not affiliated with or endorsed by Necrotic Gnome. "Old-School Essentials" is a trademark of Necrotic Gnome, used here only to identify the source document of the rules content. bxapi makes no claim of compatibility.
