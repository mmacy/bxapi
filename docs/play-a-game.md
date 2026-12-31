# Play a game

Walk through a dungeon-crawl session (one game in progress) of `builtin-barrow`, the adventure included with bxapi, from rolling ability scores (the six core traits such as strength and dexterity) to saving and restoring a battle, and then through a battle fought on a grid of squares. A game client sends these same requests. Complete [Get it running](../README.md#get-it-running) first if you haven't installed bxapi yet.

## Start a server with a player key

1. Stop any running bxapi process and start a server configured with one `player` API key, which restricts responses to player-visible state:

   ```sh
   BXAPI_API_KEYS='[{"client": "my-game", "key": "player-key-0123456789", "role": "player"}]' uv run bxapi
   ```

2. In a second terminal, store the key in `KEY` and verify it against [`GET /v1/meta`](https://mmacy.github.io/bxapi/reference/endpoint/meta#operation-get_meta):

   ```sh
   export KEY=player-key-0123456789
   curl -sS -w '\n' http://127.0.0.1:8640/v1/meta -H "Authorization: Bearer $KEY"
   ```

   ```json
   {
     "api_version": "0.29.0",
     "engine_version": "4.3.0",
     "schema_version": 7,
     "auth_enabled": true,
     "client": "my-game",
     "role": "player",
     "max_party_size": 20,
     "storage": {"used_bytes": 0, "max_bytes": 1073741824}
   }
   ```

The output blocks below format and abbreviate the server's compact JSON with `...`. Because osrlib rolls ability scores, hit points (the damage a character can take), starting gold, and combat dice randomly, your numbers will differ from the examples.

## Roll ability scores and create a party

1. Roll six 3d6 ability scores with [`POST /v1/ability-rolls`](https://mmacy.github.io/bxapi/reference/endpoint/characters#operation-create_ability_roll) to see which B/X classes the roll qualifies for. `eligible_class_ids` always includes `normal_human`, a person with no adventuring class. `rolls.rolls` lists the three d6 behind each score, for a client that animates the dice. `rolls.sub_par` says whether the scores are poor enough that the B/X rules let a referee allow a new roll:

   ```sh
   curl -sS -w '\n' -X POST http://127.0.0.1:8640/v1/ability-rolls -H "Authorization: Bearer $KEY"
   ```

   ```json
   {
     "id": "rol_yQsuUWgqmzpnDA6Sm51kQA",
     "scores": {"str": 6, "int": 12, "wis": 17, "dex": 11, "con": 5, "cha": 11},
     "ability_score_method": "3d6",
     "rolls": {
       "scores": {"str": 6, "int": 12, "wis": 17, "dex": 11, "con": 5, "cha": 11},
       "rolls": {"str": [1, 3, 2], "int": [4, 5, 3], "wis": [6, 5, 6], "dex": [2, 4, 5], "con": [1, 1, 3], "cha": [3, 6, 2]},
       "dropped": {},
       "sub_par": false
     },
     "eligible_class_ids": ["cleric", "elf", "fighter", "magic_user", "normal_human", "thief"],
     "used": false,
     "created_at": "2026-11-21T05:24:33Z"
   }
   ```

2. Replace `rol_yQsuUWgqmzpnDA6Sm51kQA` with the `id` from your response and export `ROLL`:

   ```sh
   export ROLL=rol_yQsuUWgqmzpnDA6Sm51kQA
   ```

3. Preview a fighter from that roll with [`POST /v1/ability-rolls/{roll_id}/preview`](https://mmacy.github.io/bxapi/reference/endpoint/characters#operation-preview_character) to see the hit points and starting gold before the player shops. The server stores nothing and leaves `$ROLL` unused:

   ```sh
   curl -sS -w '\n' -X POST http://127.0.0.1:8640/v1/ability-rolls/$ROLL/preview -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"name": "Brenna", "class_id": "fighter", "alignment": "lawful"}'
   ```

   ```json
   {
     "character": {"name": "Brenna", "scores": {...}, "max_hp": 3, "current_hp": 3, "inventory": {"purse": {"gp": 90, ...}, ...}, ...},
     "derived": {"thac0": 19, "armour_class": 9, ...},
     "rolls": {
       "ability_rolls": {...},
       "hit_point_roll": {"rolls": [5], "hit_points": 3, "maximized": false},
       "gold_roll": {"rolls": [3, 2, 4], "modifier": 0, "multiplier": 10, "total": 90}
     }
   }
   ```

   The purchases, the equipment, and every other choice except the class and the `ruleset` leave `hit_point_roll` and `gold_roll` as they are. So you can show the player 90 gp, let them shop, and preview again to check the purchases before you create the character.

   To show the player how far they can trade ability points before you preview, call [`GET /v1/ability-rolls/{roll_id}/adjustment-limits`](https://mmacy.github.io/bxapi/reference/endpoint/characters#operation-get_adjustment_limits) with `class_id=fighter`. The limits depend only on the roll and the class.

4. Create a fighter from that roll with [`POST /v1/characters`](https://mmacy.github.io/bxapi/reference/endpoint/characters#operation-create_character), buying and equipping leather armour (20 gp) and a sword (10 gp) from [`GET /v1/rules/equipment`](https://mmacy.github.io/bxapi/reference/endpoint/rules#operation-list_equipment):

   ```sh
   curl -sS -w '\n' -X POST http://127.0.0.1:8640/v1/characters -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d "{\"name\": \"Brenna\", \"class_id\": \"fighter\", \"alignment\": \"lawful\", \"ability_roll_id\": \"$ROLL\", \"purchases\": [{\"item_id\": \"leather\"}, {\"item_id\": \"sword\"}], \"equip_item_ids\": [\"leather\", \"sword\"]}"
   ```

   ```json
   {
     "id": "chr_PUtflt1xPCTJIwhqMcAIrA",
     "name": "Brenna",
     "class_id": "fighter",
     "level": 1,
     "created_at": "2026-11-21T05:24:33Z",
     "character": {"name": "Brenna", "scores": {...}, "max_hp": 3, "current_hp": 3, "inventory": {...}, ...},
     "derived": {"thac0": 19, "attack_bonus": 0, "armour_class": 7, "armour_class_ascending": 12, "saves": {...}, ...}
   }
   ```

   Brenna has the 3 hit points that the preview showed, and 60 gp: the 90 gp from the preview less the 30 gp kit. Every starting gold roll (3d6 × 10 gp, from 30 to 180 gp) covers this 30 gp kit. If a player requests gear costing more than the rolled gold (such as `chainmail`, `shield`, and `sword` for 60 gp total), the server returns 422 `character_invalid` with `items.purchase.insufficient_funds` in `rejections` and leaves `$ROLL` unused with the same gold roll so the player can retry with cheaper gear. A preview with the same choices returns the same 422, so you can check the gear before you create the character. A player can also buy gear after the session starts, in `town` mode, with `purchase_equipment` and `equip_item`.

5. Create a cleric and a thief without `ability_roll_id` so the server rolls their scores inline. The thief also buys torches (1 gp for six) and a tinder box (3 gp), which the party lights in [Fight a battle on a grid](#fight-a-battle-on-a-grid):

   ```sh
   curl -sS -w '\n' -X POST http://127.0.0.1:8640/v1/characters -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"name": "Tomas", "class_id": "cleric", "alignment": "lawful", "purchases": [{"item_id": "mace"}, {"item_id": "leather"}], "equip_item_ids": ["mace", "leather"]}'
   curl -sS -w '\n' -X POST http://127.0.0.1:8640/v1/characters -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"name": "Wren", "class_id": "thief", "alignment": "neutral", "purchases": [{"item_id": "dagger"}, {"item_id": "leather"}, {"item_id": "torch"}, {"item_id": "tinder_box"}], "equip_item_ids": ["dagger", "leather"]}'
   ```

6. Replace the three `chr_` IDs below with the `id` values returned for Brenna, Tomas, and Wren:

   ```sh
   export BRENNA=chr_PUtflt1xPCTJIwhqMcAIrA
   export TOMAS=chr_kqRWmM-1d1lMQFy-4CFVnw
   export WREN=chr_8l3D6o0BvEL_V99x7NUK1w
   ```

## Start a session and enter the dungeon

1. Start a session of `builtin-barrow` with [`POST /v1/sessions`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-create_session), passing `character_ids` in marching order (front rank first):

   ```sh
   curl -sS -w '\n' -X POST http://127.0.0.1:8640/v1/sessions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d "{\"adventure_id\": \"builtin-barrow\", \"character_ids\": [\"$BRENNA\", \"$TOMAS\", \"$WREN\"]}"
   ```

   ```json
   {
     "id": "ses_Bq2lhAvBgBLVtCRWuWkVUQ",
     "name": "The Barrow of the Forgotten King",
     "adventure_id": "builtin-barrow",
     "adventure_name": "The Barrow of the Forgotten King",
     "mode": "town",
     "ended": false,
     "revision": 0,
     "clock": {"rounds": 0, "turns": 0, "days": 0},
     "schema_version": 7,
     "engine_version": "4.3.0",
     "ruleset": {"encumbrance": "basic", "combat_mode": "abstract", "referee": "present", ...},
     "created_at": "2026-11-21T05:24:33Z",
     "updated_at": "2026-11-21T05:24:33Z"
   }
   ```

   The session copies each character and the adventure at start, so play never modifies your stored characters.

2. Replace `ses_Bq2lhAvBgBLVtCRWuWkVUQ` with the `id` from your response and export `SESSION`:

   ```sh
   export SESSION=ses_Bq2lhAvBgBLVtCRWuWkVUQ
   ```

3. List the commands legal in `town` mode with [`GET /v1/sessions/{session_id}/commands`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-list_session_commands):

   ```sh
   curl -sS -w '\n' "http://127.0.0.1:8640/v1/sessions/$SESSION/commands" -H "Authorization: Bearer $KEY"
   ```

   ```json
   {
     "mode": "town",
     "revision": 0,
     "commands": [
       {"command_type": "reorder_party", "kind": "play"},
       {"command_type": "give_items", "kind": "play"},
       ...
       {"command_type": "enter_dungeon", "kind": "play"}
     ]
   }
   ```

   To inspect the required fields for any `command_type`, check [`POST /v1/sessions/{session_id}/commands`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-send_command) or fetch its JSON Schema from [`GET /v1/rules/commands/{command_type}`](https://mmacy.github.io/bxapi/reference/endpoint/rules#operation-get_command).

4. Check who would pay for six more torches with [`POST /v1/sessions/{session_id}/payment/preview`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-preview_payment). Send one `torch` for a lot of six. Use Brenna's id in the session, `character-0001`.

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/payment/preview" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type":"purchase_equipment","character_id":"character-0001","item_ids":["torch"]}'
   ```

   ```json
   {"rejections":[],"payers":["character-0001"],"payments_cp":[100],"item_ids":[[]]}
   ```

   In this example Brenna would spend 100 copper pieces (1 gp) and give up no goods. If her purse is empty, another party member can pay. The preview leaves the party's money, gear and revision unchanged.

5. Enter the `barrow` dungeon:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "enter_dungeon", "dungeon_id": "barrow"}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [...],
     "messages": [
       "The party enters The Barrow (level 1).",
       "A new quest: The Jade Idol. The temple wants the Jade Idol off the barrow king's altar and back on its own."
     ],
     "mode": "exploring",
     "ended": false,
     "revision": 1
   }
   ```

   `mode` switches to `exploring` and `revision` increments to `1`. Inside a session, osrlib assigns party members sequential IDs in marching order (`character-0001` for Brenna, `character-0002` for Tomas, and `character-0003` for Wren).

## Move and trigger an encounter

1. Try moving `north` into a wall:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "move_party", "direction": "north"}'
   ```

   ```json
   {"accepted":false,"rejections":[{"code":"exploration.move.blocked","params":{"direction":"north"}}],"events":[],"messages":[],"mode":"exploring","ended":false,"revision":1}
   ```

   Because the HTTP request itself is valid, the server returns `200 OK` with `accepted` set to `false`, osrlib's `rejections`, and `revision` unchanged at `1` (see [Refused commands](https://mmacy.github.io/bxapi/reference/#refused-commands)).

2. Step `east` into `(1, 0)`, then step `east` again with `include=view` to enter the guard room and receive the updated player view in the same response:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "move_party", "direction": "east"}'
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands?include=view" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "move_party", "direction": "east"}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [...],
     "messages": [
       "The party moves to (2, 0), facing east.",
       "The party enters the area \"Guard room\" (level 1).",
       "Encounter: 2 goblins at 20'.",
       "The monsters' bearing: hostile."
     ],
     "mode": "encounter",
     "ended": false,
     "revision": 3,
     "view": {
       "party": [
         {"id": "character-0001", "name": "Brenna", "current_hp": 3, "max_hp": 3, ...},
         {"id": "character-0002", "name": "Tomas", "current_hp": 4, "max_hp": 4, ...},
         {"id": "character-0003", "name": "Wren", "current_hp": 3, "max_hp": 3, ...}
       ],
       "location": {"kind": "dungeon", "dungeon_id": "barrow", "level_number": 1, "position": [2, 0], "facing": "east"},
       "hour": 8,
       "daytime": true,
       "explored": [{"dungeon_id": "barrow", "level_number": 1, "cells": [[0, 0], [1, 0], [2, 0]], "edges": {...}}],
       "encounter": {
         "groups": [{"id": "group-0001", "label": "goblin", "label_plural": "goblins", "family_id": "goblin", "count": 2, "distance_feet": 20, "approaching": false, "fled": false, ...}],
         "stance": "hostile",
         "in_battle": false,
         "declarers": ["character-0001", "character-0002", "character-0003"],
         "front_rank": ["character-0001", "character-0002"],
         "formation_width": 2,
         ...
       },
       ...
     }
   }
   ```

   You can also fetch the player view separately at any time with [`GET /v1/sessions/{session_id}/view`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-get_player_view). Check `mode` in your response before continuing: most runs enter `encounter` mode (where the party can `parley`, `evade`, `engage_battle`, or `wait`), whereas an immediate monster attack or surprise roll can transition directly into `battle` mode (or even end a short fight). `hour` and `daytime` give the time of day, which starts at 8 in the barrow and moves with the game clock. The barrow's levels are dark at every hour, but a level whose `light` is `"open_sky"` is lit only by day, and the players get a `light` event when dawn or dusk passes there.

## Fight a battle round

1. If your session is in `encounter` mode, start combat with `engage_battle` and pass `include=view` to inspect `view.encounter` (if your session is already in `battle` mode, skip to step 2, or skip to [Save and restore](#save-and-restore) if surprise already ended combat):

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands?include=view" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "engage_battle"}'
   ```

2. In `battle` mode, `resolve_battle_round` requires one declaration for every character in `view.encounter.declarers`, and only characters in `view.encounter.front_rank` can make melee attacks. When all three party members are still in `declarers` and `front_rank` contains only `character-0001` and `character-0002` (corridor width `2`), osrlib refuses a melee attack from `character-0003` (`Wren`) with `battle.declaration.not_in_front_rank`:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "resolve_battle_round", "declarations": [{"character_id": "character-0001", "action": "attack", "target_group_id": "group-0001", "move": "close"}, {"character_id": "character-0002", "action": "attack", "target_group_id": "group-0001", "move": "close"}, {"character_id": "character-0003", "action": "attack", "target_group_id": "group-0001", "move": "close"}]}'
   ```

   ```json
   {"accepted":false,"rejections":[{"code":"battle.declaration.not_in_front_rank","params":{"character":"character-0003"}}],"events":[],"messages":[],"mode":"battle","ended":false,"revision":4}
   ```

   To learn which declaration osrlib would refuse before you send the round, send the same declarations to [`POST /v1/sessions/{session_id}/battle-round/preview`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-preview_battle_round). The preview changes nothing in the session, and its `rejections` lists each member's refusals under that member's id:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/battle-round/preview" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"declarations": [{"character_id": "character-0001", "action": "attack", "target_group_id": "group-0001", "move": "close"}, {"character_id": "character-0002", "action": "attack", "target_group_id": "group-0001", "move": "close"}, {"character_id": "character-0003", "action": "attack", "target_group_id": "group-0001", "move": "close"}]}'
   ```

   To learn which groups an action reaches before the player picks a target, add `candidates` to the same request. Each candidate is a declaration without its target, the field the target goes in, and the target IDs to try. Name `weapon_id` in every attack candidate, so the answer is about the weapon the player picks. This one asks whether Wren (`character-0003`) could close and attack `group-0001` with a dagger beside the other two members' plans:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/battle-round/preview" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"declarations": [{"character_id": "character-0001", "action": "attack", "target_group_id": "group-0001", "move": "close"}, {"character_id": "character-0002", "action": "attack", "target_group_id": "group-0001", "move": "close"}], "candidates": [{"declaration": {"character_id": "character-0003", "action": "attack", "move": "close", "weapon_id": "dagger"}, "target_field": "target_group_id", "target_ids": ["group-0001"]}]}'
   ```

   The response's `candidates` has one entry for each candidate. Its `rejections` lists the refusals for each target ID, and an empty list means the session would accept the action at that target. Its `attack_kinds` says whether the attack would be a melee or a missile attack there: a dagger is a missile attack when the close stops short of the group. To let the player pick which goblin a member strikes, send a candidate whose `target_field` is `"targets"` and whose `target_ids` are the ids in the group's `members`, and put the chosen id in the declaration's `targets`. A melee blow can name only a monster in the group's front rank, and osrlib refuses one further back with `battle.declaration.unknown_target` and the `reason` `out_of_reach`.

3. Submit one valid declaration per character in your current `view.encounter.declarers` (if a surprise round already closed the gap to 5 feet or knocked out a character, omit `"move": "close"` or drop that character's entry to match `view.encounter`):

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/commands?include=view" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "resolve_battle_round", "declarations": [{"character_id": "character-0001", "action": "attack", "target_group_id": "group-0001", "move": "close"}, {"character_id": "character-0002", "action": "attack", "target_group_id": "group-0001", "move": "close"}, {"character_id": "character-0003", "action": "hold"}]}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [...],
     "messages": [
       "Battle round 1 begins.",
       "Initiative (side): party 3, monsters 1. Order: character-0001, character-0002, character-0003, group-0001.",
       "character-0001 closes to 5' from the 2 goblins (group-0001).",
       "character-0002 closes to 5' from the 2 goblins (group-0001).",
       ...
     ],
     "mode": "battle",
     "ended": false,
     "revision": 5,
     "view": {...}
   }
   ```

   If any party member drops to `0` hit points, they gain the `dead` condition and drop out of the next round's `declarers`, so always read `view.encounter.declarers` before building the next round's declarations. The death's `condition_gained` event has `target_dead` set to `true`. An event about a monster group, such as a `group_moved` event, whose line reads like "The 2 goblins (group-0001) are now 5' away.", has the group's `label`, `label_plural`, and `count` after the event, so a client can update its board from the events alone. If a monster group fails a morale check (`battle.side.fled`), it retreats each round, but `fled` stays `false` until it is more than 120 feet from every living party member. Once `fled` becomes `true`, osrlib refuses declarations targeting that group with `battle.declaration.unknown_group`.

   A member with a bow fires one piece of ammunition for each shot, from the stack that the declaration's optional `ammunition_id` names, or from the plain ammunition for the weapon when it names none. A shot with no ammunition left gets `battle.declaration.no_ammunition`. To run from an encounter through an open door, send `evade` with `through` set to the door's direction, and add `spike` or a `door_spell` with a `caster_id` to hold the door behind the party. [Build a client](client-guide.md) lists the refusals.

## Save and restore

1. Snapshot the session with [`POST /v1/sessions/{session_id}/saves`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-save_session):

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$SESSION/saves" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"label": "After round 1"}'
   ```

   ```json
   {
     "id": "sav_E6NKZNiBl4c2jL_rkyY8Bg",
     "session_id": "ses_Bq2lhAvBgBLVtCRWuWkVUQ",
     "adventure_id": "builtin-barrow",
     "adventure_name": "The Barrow of the Forgotten King",
     "label": "After round 1",
     "mode": "battle",
     "clock": {"rounds": 121, "turns": 2, "days": 0},
     "created_at": "2026-11-21T05:24:33Z"
   }
   ```

   `clock` tracks total in-game time since the adventure began (two 10-minute dungeon exploration turns equal 120 10-second rounds, plus 1 combat round), which is separate from the session's HTTP `revision`.

2. Replace `sav_E6NKZNiBl4c2jL_rkyY8Bg` with your save's `id` and branch a new session from that checkpoint with [`POST /v1/saves/{save_id}/restore`](https://mmacy.github.io/bxapi/reference/endpoint/saves#operation-restore_save):

   ```sh
   export SAVE=sav_E6NKZNiBl4c2jL_rkyY8Bg
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/saves/$SAVE/restore" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"name": "Second try"}'
   ```

   Restoring returns a new `ses_` ID at `revision` `0` while leaving both the original `$SESSION` and `$SAVE` untouched. Export the returned `id` to `SESSION` before sending commands to the restored game.

## Fight a battle on a grid

The default `combat_mode` is `"abstract"`. You play a whole round with one `resolve_battle_round` command, without a map. Set `combat_mode` to `"tactical"` to fight the goblins on a *battlefield*, a grid of 5-foot squares where each member moves and acts in turn. In a dungeon you start the fight in `tactical` mode. On a wilderness hex you can start in `battle` and switch to `tactical` at close range, so check `mode` after every command.

Start a second session for the tactical battle. Each session uses copies of your stored characters, so you can use the same three again.

1. Start a session with the `ruleset` and export its `id` as `GRID`:

   ```sh
   curl -sS -w '\n' -X POST http://127.0.0.1:8640/v1/sessions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d "{\"adventure_id\": \"builtin-barrow\", \"character_ids\": [\"$BRENNA\", \"$TOMAS\", \"$WREN\"], \"ruleset\": {\"combat_mode\": \"tactical\"}}"
   export GRID=ses_aaYvs4isy7ZheRF97Uv3eA
   ```

2. Enter the dungeon, and have Wren (`character-0003`) light a torch:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "enter_dungeon", "dungeon_id": "barrow"}'
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "light_source", "character_id": "character-0003", "item_id": "torch"}'
   ```

   The barrow is dark. On a battlefield the party sees every monster that isn't invisible, in the light or not, but the player view shows only the squares of the cells the party has walked into or its light has shown it and the squares along the line of sight from a member to a monster, and the previews below offer moves only over those squares. Lighting a torch takes a roll. When the second response's `messages` says `"character-0003 fumbles with the tinder box and gets no flame."`, send the command again until it says `"character-0003 lights a torch."`.

3. Step `east` twice to meet the goblins in the guard room. If the second response's `mode` is `encounter`, send `engage_battle` too. Pass `include=view` on the last command:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "move_party", "direction": "east"}'
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands?include=view" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "move_party", "direction": "east"}'
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands?include=view" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "engage_battle"}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [...],
     "messages": [
       "Battle is joined!",
       "The fight spreads across the ground around the party.",
       "character-0001 stands at (5, 0), facing east.",
       "character-0002 stands at (5, 1), facing northeast.",
       "character-0003 stands at (4, 0), facing east.",
       "The goblin monster-0001 stands at (7, 0), facing west.",
       "The goblin monster-0002 stands at (7, 1), facing northwest."
     ],
     "mode": "tactical",
     "ended": false,
     "revision": 5,
     "view": {
       "encounter": {
         "groups": [{"id": "group-0001", "label": "goblin", "count": 2, "distance_feet": 10, "seen_by": ["character-0001", "character-0002", "character-0003"], ...}],
         "tactical": {
           "width": null,
           "height": null,
           "origin": null,
           "seen": [[0, 0], [1, 0], [2, 0], ..., [8, 1], [9, 1]],
           "blocked": [],
           "walls": ["0,0:north", "0,0:west", "1,0:north", ..., "8,2:north", "9,2:north"],
           "exits": [],
           "combatants": [
             {"id": "character-0001", "group_id": null, "square": [5, 0], "facing": "east", "side": "party", "able": true, "turn_over": false},
             {"id": "character-0002", "group_id": null, "square": [5, 1], "facing": "northeast", "side": "party", "able": true, "turn_over": false},
             {"id": "character-0003", "group_id": null, "square": [4, 0], "facing": "east", "side": "party", "able": true, "turn_over": false},
             {"id": "monster-0001", "group_id": "group-0001", "square": [7, 0], "facing": "west", "side": "monsters", "able": true, "turn_over": false},
             {"id": "monster-0002", "group_id": "group-0001", "square": [7, 1], "facing": "northwest", "side": "monsters", "able": true, "turn_over": false}
           ],
           "round_open": false,
           "acting": [],
           "movement_left": {"character-0001": 12, "character-0002": 12, "character-0003": 12},
           "round": 0,
           ...
         },
         ...
       },
       ...
     }
   }
   ```

   `view.encounter.tactical` is the battlefield as the players know it. A square is an `[x, y]` pair, where `x` grows to the east and `y` to the south. The session built this battlefield from the dungeon map, so the view gives the squares the party sees in `seen` and no `width` or `height`, and it numbers the squares on the dungeon level, two to a 10-foot cell. `walls` lists the sides of those squares that no combatant can cross, each as the `north` or `west` side of a square: `"9,2:north"` is the wall south of the square `[9, 1]`. `combatants` lists each member and each monster on the field that isn't invisible. A group's `distance_feet` is the distance on the grid from the nearest member to the nearest of those goblins, here two squares, and it changes as the combatants move. Your squares and dice differ from these, so take every id and square below from your own responses. If the goblins attacked at once and the fight is over, read on without sending the commands.

4. A round opens with `declare_tactical_round`. Read [`GET /v1/sessions/{session_id}/tactical-round/preview`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-preview_tactical_round) first to learn what each member can declare:

   ```sh
   curl -sS -w '\n' "http://127.0.0.1:8640/v1/sessions/$GRID/tactical-round/preview" -H "Authorization: Bearer $KEY"
   ```

   ```json
   {
     "rejection": null,
     "members": [
       {"character_id": "character-0001", "moves": [], "weapons": ["sword"], "slow_weapons": [], "spells": [], "scrolls": [], "gaze_defenses": ["avert_eyes"]},
       {"character_id": "character-0002", "moves": [], "weapons": ["mace"], "slow_weapons": [], "spells": [], "scrolls": [], "gaze_defenses": ["avert_eyes"]},
       {"character_id": "character-0003", "moves": [], "weapons": ["dagger", "torch"], "slow_weapons": [], "spells": [], "scrolls": [], "gaze_defenses": ["avert_eyes"]}
     ]
   }
   ```

   A member declares only a spell, a scroll, a slow weapon such as a two-handed sword, a fighting withdrawal or a retreat from an enemy beside them, or a guard against a gaze. Nobody here has any of those to declare, so open the round with no declarations:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands?include=view" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "declare_tactical_round"}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [...],
     "messages": [
       "Round 1 begins on the battlefield.",
       "Initiative (side): party 5, monsters 1. Order: character-0001, character-0002, character-0003, monster-0001, monster-0002.",
       "character-0001 may act.",
       "character-0002 may act.",
       "character-0003 may act."
     ],
     "mode": "tactical",
     "ended": false,
     "revision": 6,
     "view": {"encounter": {"tactical": {"round_open": true, "acting": ["character-0001", "character-0002", "character-0003"], "phase": "movement", "side_acting": "party", ...}, ...}, ...}
   }
   ```

   osrlib rolls initiative inside the command. When the goblins win it, they move and attack before the response, and its `messages` and `events` tell what they did. `view.encounter.tactical.acting` lists the members who can act now.

5. Ask what Brenna (`character-0001`) can do with [`GET /v1/sessions/{session_id}/tactical-turns/{character_id}/preview`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-preview_tactical_turn):

   ```sh
   curl -sS -w '\n' "http://127.0.0.1:8640/v1/sessions/$GRID/tactical-turns/character-0001/preview" -H "Authorization: Bearer $KEY"
   ```

   ```json
   {
     "character_id": "character-0001",
     "rejection": null,
     "move_rejection": null,
     "moves": [
       {"square": [6, 0], "via": [5, 0], "cost": 2, "movement_left": 10, "ends_move": true, "hazards": []},
       {"square": [4, 1], "via": [5, 0], "cost": 3, "movement_left": 9, "ends_move": false, "hazards": []},
       {"square": [6, 1], "via": [5, 0], "cost": 3, "movement_left": 9, "ends_move": true, "hazards": []},
       {"square": [3, 0], "via": [4, 0], "cost": 4, "movement_left": 8, "ends_move": false, "hazards": []},
       ...
     ],
     "pass_through": [[[4, 0], [5, 0]], [[5, 1], [5, 0]]],
     "exits": [],
     "attacks": [],
     "body_attacks": [],
     "can_hide": false,
     "doors": [],
     "disrupted": false,
     "magic": []
   }
   ```

   `moves` lists every square Brenna can end a move on. A straight step costs 2 movement points and a diagonal step 3, and she has 12. A move's `via` is the square before it on the path osrlib planned. To build the path to `[3, 0]`, follow `via` back to Brenna's own square: `[3, 0]` comes from `[4, 0]`, which `pass_through` lists because Wren stands there, and `[4, 0]` comes from `[5, 0]`, Brenna's square. The path is `[[5, 0], [4, 0], [3, 0]]`. `ends_move` is `true` on the squares beside a goblin, where a move has to stop. `attacks` is empty because no goblin is in reach of her sword yet.

6. Move Brenna beside the first goblin with `move_combatant`. The `path` starts with her own square:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "move_combatant", "character_id": "character-0001", "path": [[5, 0], [6, 0]]}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [
       {"code": "tactical.combatant.moved", "visibility": "player", "event_type": "combatant_moved", "combatant_id": "character-0001", "group_id": null, "label": "", "path": [[5, 0], [6, 0]], "player_path": null, "player_cost": null, "facing": "east", "cost": 2, "movement_left": 10, "move": null}
     ],
     "messages": ["character-0001 moves to (6, 0), facing east."],
     "mode": "tactical",
     "ended": false,
     "revision": 7
   }
   ```

   To learn whether the session would accept a command before you send it, such as a path the player drew by hand, send the command to [`POST /v1/sessions/{session_id}/commands/preview`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-preview_command). The response has the `rejections` the command would get and changes nothing in the session:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands/preview" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "move_combatant", "character_id": "character-0002", "path": [[5, 1], [7, 1]]}'
   ```

   ```json
   {"rejections":[{"code":"tactical.move.illegal_step","params":{"character":"character-0002","step":1,"problem":"not_a_step"}}],"revision":7}
   ```

7. Read Brenna's turn preview again. Beside the goblin she can't move on, and `attacks` now lists what her sword reaches:

   ```json
   {
     "character_id": "character-0001",
     "rejection": null,
     "move_rejection": {"code": "tactical.move.in_melee", "params": {"character": "character-0001", "enemy": "monster-0001"}},
     "moves": [],
     "attacks": [
       {"target_id": "monster-0001", "weapon_id": "sword", "ammunition_id": null, "kind": "melee", "range_band": null, "back_stab": null},
       {"target_id": "monster-0002", "weapon_id": "sword", "ammunition_id": null, "kind": "melee", "range_band": null, "back_stab": null}
     ],
     ...
   }
   ```

   Send one of them with `take_tactical_action`, whose `action` names the member, the `"attack"`, the target, and the weapon:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "take_tactical_action", "action": {"character_id": "character-0001", "action": "attack", "targets": ["monster-0001"], "weapon_id": "sword"}}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [...],
     "messages": [
       "character-0001 hits monster-0001 with Sword: rolled 20-1 = 19, needing 13.",
       "monster-0001 takes 2 damage from character-0001.",
       "monster-0001 is dead.",
       "monster-0001 is killed.",
       "character-0001 is done for the round."
     ],
     "mode": "tactical",
     "ended": false,
     "revision": 8
   }
   ```

   Under side initiative, the party's turn runs in the phases of the B/X rules: movement, missile attacks, spells, and then melee attacks. A command of a later phase closes the earlier ones for the whole party, so move every member before anyone attacks, and throw or shoot before anyone strikes in melee. A member's turn preview has `tactical.phase.passed` in `move_rejection` once the movement phase has passed. The ruleset's `tactical_side_turns` set to `"combatants"` gives each member a whole turn instead.

8. Tomas and Wren could move and act the same way. Here they do nothing, and one `end_tactical_turn` ends the turn of every member who is still in `acting`:

   ```sh
   curl -sS -w '\n' -X POST "http://127.0.0.1:8640/v1/sessions/$GRID/commands?include=view" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"command_type": "end_tactical_turn"}'
   ```

   ```json
   {
     "accepted": true,
     "rejections": [],
     "events": [...],
     "messages": [
       "character-0002 is done for the round.",
       "character-0003 is done for the round.",
       "The goblin monster-0002 may act.",
       "The goblin (group-0001) breaks and runs!",
       "monster-0002 misses character-0001 with weapon: rolled 6+0 = 6, needing 11.",
       "character-0001 turns to face southeast.",
       "The goblin monster-0002 is done for the round.",
       "Round 1 ends."
     ],
     "mode": "tactical",
     "ended": false,
     "revision": 9,
     "view": {"encounter": {"tactical": {"round_open": false, "acting": [], "round": 1, ...}, ...}, ...}
   }
   ```

   The goblins' turns run inside the command. When `view.encounter.tactical.round_open` is `false`, the round is over: send `declare_tactical_round` again, and repeat steps 5 to 8 until `mode` is no longer `tactical`. A won battle returns the session to `exploring`.

9. Read the battle back from the event log with [`GET /v1/sessions/{session_id}/events`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-list_events):

   ```sh
   curl -sS -w '\n' "http://127.0.0.1:8640/v1/sessions/$GRID/events?limit=500" -H "Authorization: Bearer $KEY"
   ```

   Use the events to animate the fight. Here `battlefield_set` opens the grid, `combatant_placed` gives each visible combatant's first square, a `tactical_round` event opens and ends each round, a `tactical_turn` event starts and ends each turn, and a `combatant_moved` event has the `path` of each move. With a `player` key you get a visible goblin's whole path. An invisible goblin's move goes only to the referee. Refresh `view.encounter.tactical.combatants` when a monster becomes visible or rises in place, because the event doesn't include its square.

A member who casts a spell or reads a scroll that covers an area aims it at a square. [`POST /v1/sessions/{session_id}/tactical-area/preview`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-preview_tactical_area) returns the squares the area would cover and the creatures it would take, the party's own members included, before the player commits.

To see a whole battle screen built on these responses, read osrlib's [tactical battle example](https://mmacy.github.io/osrlib-python/front-ends/tactical-battle/). It's a terminal program in Python that calls osrlib directly, and it draws the battlefield from the same `TacticalView` that the player view has in `encounter.tactical` and offers the player only what the same previews allow.

To take the party to another adventure, follow [Play a campaign](play-a-campaign.md).

Read [Build a client](client-guide.md) next for key topologies, safe retries (`Idempotency-Key` and `expected_revision`), `ETag` polling, custom adventures, and referee tools, or inspect [`examples/play_barrow.py`](../examples/README.md) to see both battle loops automated in Python.
