# Example client

Both scripts use only the Python standard library. Follow [Get it running](../README.md#get-it-running) to start a local anonymous server.

## Start with a ready-made party

Run [`quickstart.py`](quickstart.py) from the repository root to take control of seven first-level adventurers at the entrance to the Barrow.

```sh
uv run python examples/quickstart.py
```

On a server that requires API keys, pass a referee key because the script supplies seeds for the characters and the session.

```sh
uv run python examples/quickstart.py http://127.0.0.1:8640 --api-key "$REFEREE_KEY"
```

Each entry in [`roster.json`](roster.json) is the complete request body for `POST /v1/characters`. You can send one entry on its own, or use `POST /v1/generate/character` to preview it without storing it. Each character carries torches, a tinder box, rations, and a waterskin.

| Marching order | Class | Equipment and spells |
| --- | --- | --- |
| Flarg | Fighter | Plate mail, shield, sword |
| Doke | Dwarf | Chainmail, shield, hand axe, crowbar |
| Clarence | Cleric | Chainmail, shield, mace, holy symbol |
| Tinks | Thief | Leather armour, short sword, thieves' tools |
| Huge | Halfling | Leather armour, short bow, arrows, short sword |
| Elfy | Elf | Chainmail, shield, sword, *Magic Missile* |
| Mazpar | Magic-user | Dagger, *Sleep* |

Each run stores seven new characters and starts a new `builtin-barrow` session with seed `7`. The party rests in town, Elfy and Mazpar memorize their spells, and the party enters the dungeon and lights a torch. The script stops before the first move. It prints the session ID and the URLs for the player view and commands. You can continue with a player key for the same client.

To take the first step, set `SESSION` to the printed ID and send this command to your local anonymous server.

```sh
curl -sS -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands?include=view" \
  -H "Content-Type: application/json" -d '{"command_type":"move_party","direction":"east"}'
```

## Watch a battle

[`play_barrow.py`](play_barrow.py) starts a separate session and plays `builtin-barrow`, the built-in adventure, through its first monster battle.

The script illustrates the core request loop of a bxapi client:

- Creates a three-character party (`Brenna` the fighter, `Tomas` the cleric, and `Wren` the thief) with [`POST /v1/characters`](https://mmacy.github.io/bxapi/reference/endpoint/characters#operation-create_character), then starts a game session with [`POST /v1/sessions`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-create_session).
- Before each action, fetches legal commands from [`GET /v1/sessions/{session_id}/commands`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-list_session_commands) and selects a command using the current `mode` and player view.
- Sends each command to [`POST /v1/sessions/{session_id}/commands`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-send_command) with `include=view` so the response returns the updated player view in a single round-trip, then prints any rule `rejections` or event `messages`.
- Attaches a UUID `Idempotency-Key` header to every `POST` and makes up to four attempts total (one initial request plus up to three retries) on dropped connections or a subset of transient codes (`session_busy`, `database_busy`, `request_timeout`, and `idempotency_key_in_progress`), waiting the seconds in `Retry-After` (or 1 second when absent) between attempts. On any other [problem document](https://mmacy.github.io/bxapi/reference/#errors) (including `rate_limited`), it prints `code`, `detail`, and `request_id` and exits.

## Run the script

Reuse an existing local server if one is already listening on `http://127.0.0.1:8640`, or start a fresh anonymous server from the repository root first:

```sh
BXAPI_ALLOW_ANONYMOUS=true uv run bxapi
```

From a second terminal at the repository root, run the script against an anonymous server (the URL argument is optional and defaults to `http://127.0.0.1:8640`):

```sh
uv run python examples/play_barrow.py
```

If your running server requires an API key (for example, the keyed server from [Play a game](../docs/play-a-game.md#start-a-server-with-a-player-key) or [Configure and deploy](../docs/configuration.md#generate-and-configure-api-keys)), pass `--api-key`:

```sh
uv run python examples/play_barrow.py http://127.0.0.1:8640 --api-key player-key-0123456789
```

By default, the script stops after 40 commands if the first battle hasn't ended. Pass `--max-commands` to change that cap:

```sh
uv run python examples/play_barrow.py --max-commands 10
```

## Fight the battle on a grid

Pass `--tactical` to start the session with `combat_mode` set to `"tactical"` in its `ruleset`, so that the battle takes place on a grid of 5-foot squares, in `tactical` mode:

```sh
uv run python examples/play_barrow.py --tactical --max-commands 300
```

With the flag, the script also does the following:

- Sends `light_source` until Wren's torch burns, because on a grid the turn preview offers moves only over the ground the party has seen. Lighting a torch takes a roll, so the script can spend more than the default 40 commands before the battle starts. Raise the cap with `--max-commands`.
- Opens each round with `declare_tactical_round`.
- Reads [`GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-preview_tactical_turn) for each member in `encounter.tactical.acting` of the player view, and picks a move or an attack from the options the preview offers.
- Builds the `path` of each `move_combatant` in `path_to`, by following each move's `via` back to the member's own square. The script plans no path of its own.
- Sends every move before any attack, and a missile attack before a melee attack, because the party's turn runs in those phases. It ends the turn with `end_tactical_turn` when no member has a move or an attack left.

## How a run ends

Because dice rolls are random, each run prints different combat messages. The script stops when the first battle ends (`mode` returns to `exploring`) or monsters defeat the party (`mode` becomes `game_over`). To run the same game loop manually one request at a time, follow [Play a game](../docs/play-a-game.md).
