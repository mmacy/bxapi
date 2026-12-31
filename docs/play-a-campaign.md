# Play a campaign

A *campaign* lets the same party leave one adventure, play another, then come back to the first. Each visit is a *run*. You play it as a session, just as in [Play a game](play-a-game.md). When you close the run, the campaign records the party and the adventure's progress. Only one run can be open at a time.

You can decide after the first adventure whether to [turn a standalone game into a campaign](#turn-a-standalone-game-into-a-campaign). A referee can bring the adventure along so you can pick up where you left off.

## Choose the keys

Use a player key and a referee key for the same client. A player can upload an adventure with a map and choose it for a standalone session. A new party has no history for the adventure to reveal. A player can also validate a map, create a campaign from stored characters, choose its initial rules, promote a party, and open, play, close, or abandon runs.

Only a referee can choose a stored map for a standalone session. Send `setting_id` together with a *placement*, which locates the adventure's home town and dungeon entrances on the map. In a campaign, only a referee chooses the map and adds adventures, even built-in ones. You need a referee key to keep an adventure or choose a map when you promote a session. If your backend sends a referee key for players, decide who may keep an adventure.

A referee manages stored maps and checks and supplies placements. Even a placement check can tell you which hexes contain water. Conditions in town descriptions or at dungeon entrances can test items, party members, position, and *flags*, named values that record what happened in the game. An author could reveal a cursed sword or a lost party's true location. These restrictions apply from the start, even with `referee` set to `"absent"` in the ruleset.

Only a referee can change the rules between runs or override them on promotion. Those choices can reveal details about *companions*, characters who join the party through the story. You also need a referee key to start with a party document or a *party state*, which records the party's members, possessions, clock, and current trip. A referee can replay a save, move a campaign and its saves to another server, and link a restored session to the imported run so it can close that run.

Use curl 7.82 or later and jq. If you still have the server from [Play a game](play-a-game.md) running on port 8640, stop it first. Start bxapi with both example keys. In a deployed client, send referee requests only from a trusted backend.

```text
BXAPI_API_KEYS='[{"client":"my-game","key":"player-key-0123456789","role":"player"},{"client":"my-game","key":"referee-key-0123456789","role":"referee"}]' uv run bxapi
```

In another terminal, define two helpers. Pass the key, method, and path to `bx_request`, followed by `--json` and a body when the operation takes one. Use `send_move` for a player command in the current session. The examples use jq to show just the fields you need next. Your server generates its own ids. The sample responses below omit whitespace.

```sh
base=http://127.0.0.1:8640/v1
player=player-key-0123456789
referee=referee-key-0123456789
bx_request() {
  local key=$1 method=$2 route=$3
  shift 3
  curl -sS -X "$method" "$base/$route" -H "Authorization: Bearer $key" "$@"
}
send_move() {
  bx_request "$player" POST "sessions/$session/commands?include=view" --json "$1"
}
```

## Finish one adventure and start another

Generate two stored characters and a second adventure to play after the built-in barrow. You can also use the `chr_` ids and adventure ids you already have.

```sh
party=$(bx_request "$player" POST characters/generate-party --json '{"count":2}' | jq -c '[.characters[].id]')
vault=$(bx_request "$player" POST adventures/generate --json '{
  "name":"The Sunken Vault","town":{"name":"Hollin","travel_turns":{"vault":1}},"dungeon_id":"vault"
}' | jq -er .id)
campaign=$(bx_request "$player" POST campaigns --json "{\"name\":\"The Long Road\",\"character_ids\":$party}" | jq -er .id)
```

A referee uses [`POST /v1/campaigns/{campaign_id}/adventures`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-add_campaign_adventure) to add the adventures and assigns each a *key*, a short name unique within the campaign. Set `published` to `true` so players can list and open the adventure. Once anyone opens it, players can return even if the referee unpublishes it. Publication affects only the campaign. It doesn't hide a stored adventure from [`GET /v1/adventures`](https://mmacy.github.io/bxapi/reference/endpoint/adventures#operation-list_adventures).

```sh
bx_request "$referee" POST "campaigns/$campaign/adventures" --json \
  '{"adventure_id":"builtin-barrow","key":"barrow","published":true}' | jq .key
bx_request "$referee" POST "campaigns/$campaign/adventures" --json \
  "{\"adventure_id\":\"$vault\",\"key\":\"vault\",\"published\":true}" | jq .key
bx_request "$player" GET "campaigns/$campaign/adventures" | jq '[.items[].key]'
```

Open the barrow with [`POST /v1/campaigns/{campaign_id}/runs`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-open_campaign_run). Save both the run number and the session id from the 201 response. The campaign revision counts changes to the campaign. Each new session starts at revision 0.

```sh
open_run() {
  local opened
  opened=$(bx_request "$player" POST "campaigns/$campaign/runs" --json "{\"key\":\"$1\"}")
  run=$(jq -er .run <<<"$opened")
  session=$(jq -er .session.id <<<"$opened")
  jq '{run, mode:.session.mode, revision:.session.revision}' <<<"$opened"
}
close_run() {
  bx_request "$player" POST "campaigns/$campaign/runs/$run/close" --json "{\"session_id\":\"$session\"}"
}
open_run barrow
```

```json
{"run":1,"mode":"town","revision":0}
```

Send commands with [`POST /v1/sessions/{session_id}/commands`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-send_command). Play until `mode` is `victory`, or leave from town as in this example. Completing a quest can still leave you with a trip home. Wait for `session.adventure.completed` before showing victory. When the session ends, send its id to [`POST /v1/campaigns/{campaign_id}/runs/{run}/close`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-close_campaign_run). Check `accepted` after every command. If it's false, read `rejections` before you continue.

```sh
send_move '{"command_type":"leave_adventure"}' | jq '{accepted,mode,ended}'
close_run | jq '{open_run, outcome:.last_run.outcome}'
bx_request "$player" GET "campaigns/$campaign/view" | jq .run_open
open_run vault
```

```text
{"accepted":true,"mode":"left","ended":true}
{"open_run":null,"outcome":"left"}
false
{"run":2,"mode":"town","revision":0}
```

Read [`GET /v1/campaigns/{campaign_id}/view`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-get_campaign_view) between runs. During a run it still shows the party from before the visit. For the current party, read [`GET /v1/sessions/{session_id}/view`](https://mmacy.github.io/bxapi/reference/endpoint/sessions#operation-get_player_view).

## Leave someone in town and return to an adventure

Leave the second character in town at the vault. Use the member id from `marching_order` in the session view. Here the two new characters have ids `character-0001` and `character-0002`. To bring the character back, send `rejoin` with the id in `away`, either now or in a later run. On a shared map, return to the town where the character waits. Without a map, any town works.

```sh
send_move '{"command_type":"leave_behind","character_id":"character-0002"}' | jq '[.view.away[].id]'
send_move '{"command_type":"leave_adventure"}' | jq .mode
close_run | jq .last_run.number
open_run barrow
```

```text
["character-0002"]
"left"
2
{"run":3,"mode":"returning","revision":0}
```

When you open an adventure with a closed run, send `resume_adventure` first. Every other command gets `session.command.wrong_mode`. Check the resulting mode. Time away can finish a quest and give you `victory` immediately. Otherwise, continue in `town` or `traveling`. In this game you're in town. Check `town_rejoin_rejections` in the player view for the id of the character waiting here. An empty list for that id means osrlib allows them to return.

```sh
send_move '{"command_type":"resume_adventure"}' | jq .mode
send_move '{"command_type":"rejoin","character_id":"character-0002"}' | jq .view.marching_order
```

## Carry on after the party falls

To try a rescue on your test server, leave the second member in town again and have the referee strike down the first. Try to close the run.

```sh
send_move '{"command_type":"leave_behind","character_id":"character-0002"}' | jq .accepted
bx_request "$referee" POST "sessions/$session/commands?include=view" --json \
  '{"command_type":"damage_member","character_id":"character-0001","amount":1000}' | jq '{mode,fallen:.view.party_fallen}'
close_run | jq '{status,code,rejections}'
```

```json
{"status":409,"code":"campaign_refused","rejections":[
  {"code":"campaign.party.can_carry_on","params":{"characters":["character-0002"]}}
]}
```

If nobody can continue, the close succeeds and `over` is `true`. Otherwise, choose ids from one rejection. On a map you get one per eligible town. osrlib checks which retainers can come too. Send `carry_on` while `party_fallen` is true in an ended session. It replaces the fallen party permanently and leaves the mode unchanged. Close again, then open another adventure or return to search for the fallen.

```sh
send_move '{"command_type":"carry_on","character_ids":["character-0002"]}' | jq '{mode,ended,fallen:.view.party_fallen}'
close_run | jq '{outcome:.last_run.outcome,over}'
```

```text
{"mode":"game_over","ended":true,"fallen":false}
{"outcome":"fallen","over":false}
```

## Travel between adventures

A *setting* is a hex map with towns. Choose the map when you create the campaign. You can't add or replace it later.

Make a map with two towns one hex apart. Either key can check the document with [`POST /v1/settings/validate`](https://mmacy.github.io/bxapi/reference/endpoint/settings#operation-validate_setting). Check `valid` and `unknown_fields` even on a 200 response, then upload it with the referee key.

```sh
map='{"kind":"setting","schema_version":7,"payload":{
  "id":"vale","name":"The Vale","region":{"rows":["PPP","PPP"],"legend":{"P":"clear"}},
  "towns":[{"id":"mill","at":"0202","town":{"name":"Millford"}},
           {"id":"hill","at":"0201","town":{"name":"Hilltop"}}]}}'
bx_request "$player" POST settings/validate --json "$map" | jq '{valid,unknown_fields}'
setting=$(bx_request "$referee" POST settings --json "$map" | jq -er .id)
campaign=$(bx_request "$referee" POST campaigns --json \
  "{\"name\":\"The Vale\",\"character_ids\":$party,\"setting_id\":\"$setting\"}" | jq -er .id)
```

To use a map that an adventure includes, supply its id in `map_adventure_id` instead of `setting_id`. You still need to add the adventure. If its map matches the campaign's, you can omit `placement` to use its bundled placement. Check for `placed: true` before opening a run.

Check each placement with [`POST /v1/adventures/{adventure_id}/placement-checks`](https://mmacy.github.io/bxapi/reference/endpoint/settings#operation-check_placement) and read the findings before adding the adventure. The check can report a misspelling such as `chated` for `charted` in `unknown_fields` even with `valid: true`. Fix every unknown field first. Otherwise, adding the adventure gets 422 `content_invalid` and the campaign stays unchanged.

```sh
place_adventure() {
  local check
  check=$(bx_request "$referee" POST "adventures/$1/placement-checks" --json \
    "{\"setting_id\":\"$setting\",\"placement\":$3}")
  jq '{valid,unknown_fields,findings:.review.findings}' <<<"$check"
  jq -e '.valid and .unknown_field_count == 0' <<<"$check" >/dev/null || return 1
  bx_request "$referee" POST "campaigns/$campaign/adventures" --json \
    "{\"adventure_id\":\"$1\",\"key\":\"$2\",\"published\":true,\"placement\":$3}" | jq '{key,placed}'
}
place_adventure builtin-barrow barrow '{"town":"mill","dungeons":{"barrow":{"at":"0202"}}}'
place_adventure "$vault" vault '{"town":"hill","dungeons":{"vault":{"at":"0201"}}}'
```

Start at Millford. Only a referee can choose a run's seed. Use 1 here to repeat the march, then play with the player key. After each step, check both `mode` and `view.travel.at`. If an encounter interrupts the march, resolve it before you continue. This campaign uses the default abstract combat rules. If you enable tactical combat, check `mode` after every command. A fight on a hex can begin in `tactical` or switch from `battle` to `tactical` when a group willing to fight comes within 120 feet of a living member. Follow the [battle screens in the client guide](client-guide.md#drive-the-ui-from-catalogs-command-schemas-and-views) until travel resumes.

After you set out, check `can_lose_way` and `forced_may_owe_rest` on each move in `view.travel.moves`. Read `view.travel.day.days_until_rest` to plan a stop. When the party owes rest, choose an option with `clears_rest_owed` in `view.rests`. A `hex_entered` event gives the local `town_name` and a map of visible dungeon ids to names in `entrances`.

Even with `accepted: true` and `mode: "traveling"`, the party can stray. If `view.travel.at` differs from the intended hex (`0201` for Hilltop), the party may have lost its way. Pick a direction toward Hilltop from `view.travel.moves` with no `rejections` and travel again. Wait until `view.travel.town_id` is `"hill"` before leaving this adventure. In the next run, check that `travel.enter_town_rejections` in the session view is empty before sending `enter_town`.

The player view and both campaign views show where the party thinks it is. A referee can check `journey` in the session's referee view during play or export the campaign document between runs for the true position.

```sh
opened=$(bx_request "$referee" POST "campaigns/$campaign/runs" --json '{"key":"barrow","seed":1}')
run=$(jq -er .run <<<"$opened")
session=$(jq -er .session.id <<<"$opened")
send_move '{"command_type":"set_out"}' | jq .mode
send_move '{"command_type":"travel","direction":"north"}' | jq '{mode,at:.view.travel.at,town:.view.travel.town_id}'
send_move '{"command_type":"leave_adventure"}' | jq .mode
close_run | jq .last_run.outcome
open_run vault
bx_request "$player" GET "sessions/$session/view" | jq .travel.enter_town_rejections
send_move '{"command_type":"enter_town"}' | jq '{mode,at:.view.travel.at,open:.view.expedition_open}'
```

```text
"traveling"
{"mode":"traveling","at":"0201","town":"hill"}
"left"
"left"
{"run":2,"mode":"traveling","revision":0}
[]
{"mode":"town","at":"0201","open":false}
```

Leaving on the road lets the next run continue on the same hex. Entering Hilltop ends the trip, awards any remaining experience, and makes the retainers' shares due. To visit a dungeon, send `set_out`, travel to its entrance, then send `enter_dungeon`. Use `leave_dungeon` to return to the road.

## Turn a standalone game into a campaign

After a standalone session ends, choose what to bring along with [`POST /v1/sessions/{session_id}/campaign`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-promote_session). If the party fell and someone can take over, send `carry_on` first.

Save before you leave a standalone game on the road. After you leave, a referee can try to keep the adventure with `keep: "adventure"`. If the server accepts the promotion, the next run continues the trip from the same hex. If it refuses, restore that save and leave in town.

Start a separate game in the barrow using the characters in `$party`. Leave in town and use a referee key to keep the adventure as run 1.

```sh
solo=$(bx_request "$player" POST sessions --json \
  "{\"adventure_id\":\"builtin-barrow\",\"character_ids\":$party}" | jq -er .id)
bx_request "$player" POST "sessions/$solo/commands" --json '{"command_type":"leave_adventure"}' | jq .mode
kept=$(bx_request "$referee" POST "sessions/$solo/campaign" --json '{"name":"The Survivors","keep":"adventure"}')
jq '{run_count,last_run}' <<<"$kept"
```

Check that `run_count` is 1 and `last_run.session_id` is `$solo`. Use `last_run.key` to go back. The referee doesn't need to publish an adventure you've already played. The new session starts in `returning` mode. Send `resume_adventure` and check the mode again.

```sh
survivors=$(jq -er .id <<<"$kept")
visit=$(bx_request "$player" POST "campaigns/$survivors/runs" --json "$(jq -c '.last_run | {key}' <<<"$kept")")
jq .session.mode <<<"$visit"
back=$(jq -er .session.id <<<"$visit")
bx_request "$player" POST "sessions/$back/commands" --json '{"command_type":"resume_adventure"}' | jq .mode
```

```text
"returning"
"town"
```

To start with **only the party**, enter a town before you send `leave_adventure`. Either key works. Start another session for this example because you've already promoted the first one.

```sh
solo=$(bx_request "$player" POST sessions --json \
  "{\"adventure_id\":\"builtin-barrow\",\"character_ids\":$party}" | jq -er .id)
bx_request "$player" POST "sessions/$solo/commands" --json '{"command_type":"leave_adventure"}' | jq .mode
bx_request "$player" POST "sessions/$solo/campaign" --json '{"name":"A New Road","keep":"party"}' | jq .run_count
```

```text
"left"
0
```

The party brings its possessions, clock and characters waiting in town. The campaign starts without the adventure's progress, town state or chart. Have the referee add and publish adventures, then open the first run. If you play the barrow again, it starts over. Use a new key if the party still needs the idol.

## Recover an open run

Return to the game in the Vale. Save it before moving servers.

```sh
save=$(bx_request "$player" POST "sessions/$session/saves" | jq -er .id)
bx_request "$player" GET "campaigns/$campaign" | jq .open_run
bx_request "$player" GET "saves?campaign_id=$campaign&campaign_run=$run" | jq '[.items[].id]'
```

- **Lost open response.** Read `open_run.number`, `open_run.key`, and `open_run.session_id` with [`GET /v1/campaigns/{campaign_id}`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-get_campaign). The id identifies the original session this server created. Restoring or attaching another session doesn't replace it.
- **Lost close response.** Repeat the close with the same run number and session id, without an `Idempotency-Key`. If that session already closed the run, you get 200 and current campaign info. Check `last_run`.
- **Missing session.** Filter sessions and saves by `campaign_id` and `campaign_run`. Restore a save with [`POST /v1/saves/{save_id}/restore`](https://mmacy.github.io/bxapi/reference/endpoint/saves#operation-restore_save) and use the returned session id to play and close. A save from another run can't close this one.
- **No session or save.** Send [`POST /v1/campaigns/{campaign_id}/runs/{run}/abandon`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-abandon_campaign_run) without a body. You lose this visit's progress. The party returns to its state before the run.

## Move a game in progress

Use a referee key on each server. In a third terminal, start a second local server with the same test keys and a fresh database.

```text
BXAPI_PORT=8641 BXAPI_DATABASE="$(mktemp -d)/bxapi.db" BXAPI_API_KEYS='[{"client":"my-game","key":"player-key-0123456789","role":"player"},{"client":"my-game","key":"referee-key-0123456789","role":"referee"}]' uv run bxapi
```

Return to the terminal with your helpers. The campaign document contains the party as it was before the open run. Transfer the save separately to include current play. After you import both documents, restore the save and link the new session with [`PUT /v1/campaigns/{campaign_id}/runs/{run}/session`](https://mmacy.github.io/bxapi/reference/endpoint/campaigns#operation-attach_campaign_session). Keep both documents private. Send the original bytes so large integers survive the move.

```sh
transfer=$(mktemp -d)
bx_request "$referee" GET "campaigns/$campaign/document" >"$transfer/campaign.json"
bx_request "$referee" GET "saves/$save/document" >"$transfer/save.json"
base=http://127.0.0.1:8641/v1
imported=$(bx_request "$referee" POST campaigns/import --json "@$transfer/campaign.json")
campaign=$(jq -er .id <<<"$imported")
run=$(jq -er .open_run.number <<<"$imported")
save=$(bx_request "$referee" POST saves/import --json "@$transfer/save.json" | jq -er .id)
session=$(bx_request "$player" POST "saves/$save/restore" | jq -er .id)
bx_request "$referee" PUT "campaigns/$campaign/runs/$run/session" --json "{\"session_id\":\"$session\"}" | jq .campaign
bx_request "$player" POST "sessions/$session/saves" | jq .campaign
```

Use the new campaign's `id` in paths. Both campaign views return the original `document_id` as `id`. The imported run's `open_run.session_id` stays `null` after attachment. The imported save has no campaign link either. The last request creates a linked save you can find with the run filters. A referee must republish any unopened adventures players should see.

Try recovering from the linked save with the player key. Restore it, leave the adventure in Hilltop, then repeat the close as if you lost the response. Both calls report the same run.

```sh
linked=$(bx_request "$player" GET "saves?campaign_id=$campaign&campaign_run=$run" | jq -er '.items[0].id')
session=$(bx_request "$player" POST "saves/$linked/restore" | jq -er .id)
send_move '{"command_type":"leave_adventure"}' | jq .mode
close_run | jq '.last_run | {number,outcome}'
close_run | jq '.last_run | {number,outcome}'
```

To try abandoning a visit, open the barrow once more. Abandoning this run leaves the party in Hilltop.

```sh
open_run barrow
bx_request "$player" POST "campaigns/$campaign/runs/$run/abandon" | jq '.last_run | {number,outcome}'
```
