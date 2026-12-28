"""The examples in the OpenAPI document are what a server returns for their requests.

`src/bxapi/openapi_examples.json` lists example exchanges with request templates. A template can refer to a value
from an earlier exchange's response as `{name.field}`, like `{create_session.id}`, or to a whole response as `{name}`.
The tests send all requests to one fresh server in order and compare each response with the recorded one.
Each example gets request and resource ids based on its name. A fixed clock makes the timestamps repeatable.
The server uses `SEED` for random seeds and `_PLAYER_HANDLE_KEY` for session keys so rolls and feature handles
repeat across runs. Each request uses the API key for client `my-game` and the specified role, which defaults to
`player`. `_STATES` prepares the server for the exchanges that start from a state that no earlier exchange reaches.

Run this module to send the requests and record the responses again:

```sh
uv run python -m tests.test_openapi_examples
```
"""

import base64
import hashlib
import json
import re
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from importlib import resources
from itertools import count
from pathlib import Path
from typing import Any
from unittest import mock

from fastapi.testclient import TestClient
from osrlib.crawl.commands import DamageMember, LeaveAdventure, LeaveBehind

from bxapi.app import create_app
from bxapi.json_body import SMALL_BODY_BYTES
from bxapi.openapi import _FixedSettings, build_openapi
from bxapi.openapi_examples import (
    EXAMPLE_REQUEST_ID,
    EXAMPLES_FILE,
    error_codes,
    load_examples,
    shared_problems,
    trim,
)
from bxapi.settings import ApiKey, Role

from .support import campaigns as support
from .support.sessions import ok, save, start

SEED = 4127730658136791
"""The seed the server draws whenever a request has none."""

_PLAYER_HANDLE_KEY = bytes(range(32))
_REAL_TOKEN_BYTES = secrets.token_bytes
_KEYS = {Role.PLAYER: "my-game-player-key-0123", Role.REFEREE: "my-game-referee-key-0123"}

_TEMPLATE = re.compile(r"\{([a-z0-9_]+)((?:\.[A-Za-z0-9_]+)*)\}")


def _lookup(responses: dict[str, Any], name: str, fields: str) -> Any:
    value = responses[name]
    for field in fields.split(".")[1:]:
        value = value[int(field)] if isinstance(value, list) else value[field]
    return value


def _resolve(template: Any, responses: dict[str, Any]) -> Any:
    """Return a template with each reference to an earlier response replaced by its value."""
    if isinstance(template, dict):
        return {key: _resolve(value, responses) for key, value in template.items()}
    if isinstance(template, list):
        return [_resolve(value, responses) for value in template]
    if isinstance(template, str):
        whole = _TEMPLATE.fullmatch(template)
        if whole:
            return _lookup(responses, whole.group(1), whole.group(2))
        return _TEMPLATE.sub(lambda match: str(_lookup(responses, match.group(1), match.group(2))), template)
    return template


def _example_ids(name: str) -> Callable[[str], str]:
    """Generate repeatable ids for one exchange, in the same format as bxapi.ids.new_id."""
    sequence = count()

    def new_id(prefix: str) -> str:
        key = f"{name}.{prefix}.{next(sequence)}".encode()
        token = base64.urlsafe_b64encode(hashlib.sha256(key).digest()[:16]).decode().rstrip("=")
        return f"{prefix}_{token}"

    return new_id


def _settings() -> _FixedSettings:
    # The settings ignore the `BXAPI_` environment variables, so a key in your shell can't change the examples.
    keys = tuple(ApiKey.model_validate({"client": "my-game", "key": key, "role": role}) for role, key in _KEYS.items())
    return _FixedSettings(database=":memory:", api_keys=keys)


def _example_token_bytes(size: int) -> bytes:
    return _PLAYER_HANDLE_KEY if size == 32 else _REAL_TOKEN_BYTES(size)


def _hidden_crypt(referee: TestClient, responses: dict[str, Any]) -> Any:
    """Add an adventure that the players can't see to the campaign."""
    path = f"/v1/campaigns/{responses['create_campaign']['id']}/adventures"
    return ok(referee.post(path, json={"adventure_id": "builtin-barrow", "key": "crypt"}), 201)


def _fallen_party(referee: TestClient, responses: dict[str, Any]) -> Any:
    """Leave one member in town and kill the other, in the session of the open run."""
    commands = (LeaveBehind(character_id="character-0002"), DamageMember(character_id="character-0001", amount=500))
    support.play(referee, responses["return_to_adventure"]["session"]["id"], *commands)
    return None


def _another_run(referee: TestClient, responses: dict[str, Any]) -> Any:
    ok(referee.post(f"/v1/campaigns/{responses['create_campaign']['id']}/runs", json={"key": "barrow"}), 201)
    return None


def _moved_run(referee: TestClient, _responses: dict[str, Any]) -> Any:
    """Import a campaign with an open run and a save of the run, and restore the save."""
    campaign = support.a_campaign(referee, name="The Long Road")
    support.add(referee, campaign.id)
    session = support.open_run(referee, campaign.id).session
    manager, caller = support.campaigns_of(referee), support.principal_of(referee)
    saved = ok(referee.get(f"/v1/saves/{save(referee, session.id)['id']}/document"))
    document = manager.document(caller, campaign.id)
    manager.delete(caller, campaign.id)
    imported = manager.import_document(caller, document)
    stored = ok(referee.post("/v1/saves/import", json=saved), 201)
    restored = ok(referee.post(f"/v1/saves/{stored['id']}/restore"), 201)
    return {"campaign": imported.model_dump(mode="json"), "session": restored}


def _campaign_game(referee: TestClient, _responses: dict[str, Any]) -> Any:
    return support.import_session(referee, support.refused_game("in_campaign"))


def _later_adventure(referee: TestClient, _responses: dict[str, Any]) -> Any:
    return support.import_session(referee, support.refused_game("earlier_runs"))


def _inconsistent_game(referee: TestClient, _responses: dict[str, Any]) -> Any:
    return support.import_session(referee, support.refused_game("inconsistent"))


def _left_in_town(referee: TestClient, _responses: dict[str, Any]) -> Any:
    session = start(referee)
    support.play(referee, session["id"], LeaveAdventure())
    return session


_STATES: dict[str, tuple[str, Callable[[TestClient, dict[str, Any]], Any]]] = {
    "open_hidden_adventure": ("hidden_crypt", _hidden_crypt),
    "close_run_after_party_fell": ("fallen_party", _fallen_party),
    "abandon_run": ("another_run", _another_run),
    "attach_session": ("moved_run", _moved_run),
    "promote_run_of_deleted_campaign": ("campaign_game", _campaign_game),
    "promote_later_adventure": ("later_adventure", _later_adventure),
    "promote_inconsistent_game": ("inconsistent_game", _inconsistent_game),
    "promote_party": ("left_in_town", _left_in_town),
}
"""For the first exchange that needs a state, the state's name and the function that prepares it as a referee. A
template refers to what the function returns by that name, as it refers to a response."""


def _replay() -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Send every example request to a new server, and yield each example with what the server returned."""
    settings = _settings()
    responses: dict[str, Any] = {}
    with (
        mock.patch("bxapi.seeds.draw_seed", return_value=SEED),
        mock.patch("bxapi.session_manager.secrets.token_bytes", side_effect=_example_token_bytes),
        mock.patch("bxapi.db.datetime") as clock,
        TestClient(create_app(settings)) as client,
    ):
        clock.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
        for exchange in load_examples():
            request = exchange["request"]
            key = _KEYS[Role(exchange.get("role", Role.PLAYER))]
            new_id = _example_ids(exchange["name"])
            with (
                mock.patch("bxapi.db.new_id", new_id),
                mock.patch("bxapi.campaign_manager.new_id", new_id),
                mock.patch("bxapi.request_ids.new_id", new_id),
            ):
                if exchange["name"] in _STATES:
                    state, prepare = _STATES[exchange["name"]]
                    referee = TestClient(client.app, headers={"Authorization": f"Bearer {_KEYS[Role.REFEREE]}"})
                    responses[state] = prepare(referee, responses)
                sent: dict[str, Any] = {"method": request["method"], "path": _resolve(request["path"], responses)}
                if "query" in request:
                    sent["query"] = _resolve(request["query"], responses)
                if "body" in request:
                    sent["body"] = _resolve(request["body"], responses)
                response = client.request(
                    sent["method"],
                    sent["path"],
                    params=sent.get("query"),
                    json=sent.get("body"),
                    headers={"Authorization": f"Bearer {key}"},
                )
            body = response.json() if response.content else None
            responses[exchange["name"]] = body
            shown = trim(body, exchange["trim"]) if "trim" in exchange else body
            yield exchange, {**sent, "status": response.status_code, "response": shown}


def test_every_example_is_what_the_server_returns() -> None:
    checked = 0
    for exchange, live in _replay():
        recorded = exchange["recorded"]
        assert live == recorded, (
            f"{exchange['name']}: the server's response differs from the recorded one. Record the examples again "
            "with `uv run python -m tests.test_openapi_examples`, and check the difference."
        )
        checked += 1
    assert checked == len(load_examples())


def test_every_example_belongs_to_its_operation() -> None:
    operations = {
        operation["operationId"]: (method.upper(), path)
        for path, item in build_openapi()["paths"].items()
        for method, operation in item.items()
    }
    names = [exchange["name"] for exchange in load_examples()]
    assert len(names) == len(set(names))
    assert {exchange["operation"] for exchange in load_examples()} == set(operations), "every operation has an example"
    for exchange in load_examples():
        method, template = operations[exchange["operation"]]
        pattern = re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(template))
        assert exchange["request"]["method"] == method, exchange["name"]
        assert re.fullmatch(pattern, exchange["recorded"]["path"]), exchange["name"]


def test_the_document_shows_each_example() -> None:
    document = build_openapi()
    paths = document["paths"]
    for exchange in load_examples():
        recorded = exchange["recorded"]
        operation = next(
            operation
            for item in paths.values()
            for operation in item.values()
            if operation["operationId"] == exchange["operation"]
        )
        if "body" in recorded:
            media = next(iter(operation["requestBody"]["content"].values()))
            assert media["examples"][exchange["name"]]["value"] == recorded["body"]
        if recorded["response"] is not None:
            media = next(iter(operation["responses"][str(recorded["status"])]["content"].values()))
            assert media["examples"][exchange["name"]]["value"] == recorded["response"]


def test_promote_session_shows_each_campaign_game_rejection() -> None:
    operation = build_openapi()["paths"]["/v1/sessions/{session_id}/campaign"]["post"]
    examples = operation["responses"]["409"]["content"]["application/problem+json"]["examples"]
    codes = {
        reason["code"]
        for example in examples.values()
        if example["value"]["code"] == "hand_off_refused"
        for reason in example["value"]["rejections"]
    }
    assert {"campaign.game.in_campaign", "campaign.game.earlier_runs", "campaign.game.inconsistent"} <= codes


def test_every_listed_error_has_an_example() -> None:
    missing = []
    for path, item in build_openapi()["paths"].items():
        for method, operation in item.items():
            for status, response in operation["responses"].items():
                if not status.startswith(("4", "5")):
                    continue
                media = next(iter(response["content"].values()))
                shown = {example["value"]["code"] for example in media.get("examples", {}).values()}
                missing += [
                    f"{method.upper()} {path} {status} {code}" for code in error_codes(response) if code not in shown
                ]
    assert not missing, (
        "add an exchange to src/bxapi/openapi_examples.json for each of these errors, or a shared example to "
        f"shared_problems() if a request alone can't cause it: {missing}"
    )


def test_shared_example_names_differ_from_the_exchange_names() -> None:
    shared = [example.name for example in shared_problems()]
    assert len(shared) == len(set(shared))
    assert not set(shared) & {exchange["name"] for exchange in load_examples()}


def test_the_shared_examples_are_what_the_server_returns() -> None:
    shared = {example.name: example.problem.model_dump(mode="json") for example in shared_problems()}
    settings = _settings()
    request_id = {"X-Request-Id": EXAMPLE_REQUEST_ID}
    key = {**request_id, "Authorization": f"Bearer {_KEYS[Role.REFEREE]}"}
    json_body = {**key, "Content-Type": "application/json"}
    with TestClient(create_app(settings)) as client:
        client.post("/v1/dice/roll", json={"expression": "1d6"}, headers={**key, "Idempotency-Key": "roll-1"})
        sent = {
            "idempotency_key_reused": client.post(
                "/v1/dice/roll", json={"expression": "2d6"}, headers={**key, "Idempotency-Key": "roll-1"}
            ),
            "unauthorized": client.get("/v1/meta", headers=request_id),
            "validation_error": client.post("/v1/dice/roll", json={}, headers=key),
            "query_validation_error": client.get("/v1/sessions?limit=0", headers=key),
            "bad_request": client.post("/v1/dice/roll", content=b'{"expression": "\xff1d6"}', headers=json_body),
            "unsupported_media_type": client.post(
                "/v1/dice/roll", content=b'{"expression": "1d6"}', headers={**key, "Content-Type": "text/plain"}
            ),
            "small_body_too_large": client.post(
                "/v1/dice/roll", content=b" " * (SMALL_BODY_BYTES + 1), headers=json_body
            ),
            "content_too_large": client.post(
                "/v1/adventures/validate", content=b" " * (settings.max_body_bytes + 1), headers=json_body
            ),
        }
    anonymous = _FixedSettings(database=":memory:", allow_anonymous=True)
    with TestClient(create_app(anonymous), base_url="http://game.example") as client:
        sent["misdirected_request"] = client.get("/v1/meta", headers=request_id)
    with TestClient(create_app(settings)) as client:
        # The budget regains a request every tenth of a second, so the first refusal comes a few requests late.
        for _ in range(2 * settings.rate_limit_per_minute):
            sent["rate_limited"] = client.get("/v1/meta", headers=key)
            if sent["rate_limited"].status_code == 429:
                break
    for name, response in sent.items():
        assert response.json() == shared[name], name


def test_each_operations_first_request_example_succeeds_and_error_examples_fit_the_route() -> None:
    document = build_openapi()
    statuses = {exchange["name"]: exchange["recorded"]["status"] for exchange in load_examples()}
    for path, item in document["paths"].items():
        for method, operation in item.items():
            if "requestBody" in operation:
                examples = next(iter(operation["requestBody"]["content"].values()))["examples"]
                first = next(iter(examples))
                assert statuses[first] < 300, f"{method.upper()} {path}: first request example {first} failed"
            if method == "get" and "validation_error" in error_codes(operation["responses"].get("422", {})):
                examples = operation["responses"]["422"]["content"]["application/problem+json"]["examples"]
                invalid = [e["value"] for e in examples.values() if e["value"]["code"] == "validation_error"]
                assert invalid and all(value["errors"][0]["loc"][0] == "query" for value in invalid), path
    roll_413 = document["paths"]["/v1/dice/roll"]["post"]["responses"]["413"]["content"]["application/problem+json"]
    assert f"{SMALL_BODY_BYTES}" in roll_413["examples"]["small_body_too_large"]["value"]["detail"]
    upload_413 = document["paths"]["/v1/adventures"]["post"]["responses"]["413"]["content"]["application/problem+json"]
    assert "content_too_large" in upload_413["examples"]


def _record() -> None:
    path = Path(str(resources.files("bxapi").joinpath(EXAMPLES_FILE)))
    load_examples.cache_clear()
    exchanges = [{**exchange, "recorded": live} for exchange, live in _replay()]
    path.write_text(json.dumps(exchanges, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Recorded {len(exchanges)} examples in {path}.")


if __name__ == "__main__":
    _record()
