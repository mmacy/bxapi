import re
from collections.abc import Callable
from importlib import resources
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bxapi.licensing import LICENSE_LINK
from bxapi.openapi import build_openapi
from bxapi.settings import Settings

LICENSE_FILE = Path(__file__).parents[1] / "LICENSE-OGL.md"
# The heading on a line of its own. A preamble may quote the heading in a sentence, as osrlib main's copy does,
# and that mention is not the start of the license text.
BODY_START = re.compile(r"^DESIGNATION OF PRODUCT IDENTITY$", re.MULTILINE)
FIGHTER = {"name": "Brenna", "class_id": "fighter", "alignment": "lawful"}

# The operations whose successful responses contain content from osrlib's catalogs.
LINKED_OPERATIONS = {
    "list_classes",
    "get_class",
    "list_monsters",
    "get_monster",
    "list_spells",
    "get_spell",
    "list_equipment",
    "get_equipment_item",
    "list_magic_items",
    "get_magic_item",
    "list_languages",
    "list_tables",
    "get_table",
    "get_encounter_table",
    "list_commands",
    "get_command",
    "get_license",
    "get_wilderness_rules",
    "calculate_march",
    "calculate_evasion_chance",
    "generate_character",
    "generate_treasure",
    "generate_npc_party",
    "generate_room",
    "generate_monsters",
    "generate_level",
    "generate_dungeon",
    "generate_stocked_level",
    "generate_adventure",
    "list_adventure_sizes",
    "roll_wilderness",
    "roll_wandering_encounter",
    "generate_high_level_party",
    "preview_character",
    "create_character",
    "generate_party",
    "import_character",
    "get_character",
    "rename_character",
    "send_command",
    "add_session_member",
    "get_player_view",
    "get_session_spell",
    "get_session_class",
    "get_referee_view",
    "list_events",
    "get_save_document",
    "replay_save",
    "get_campaign_view",
    "get_campaign_referee_view",
    "get_party_state",
    "get_campaign_document",
}


def _body(text: str) -> str:
    heading = BODY_START.search(text)
    assert heading is not None, "the license file has no DESIGNATION OF PRODUCT IDENTITY heading line"
    return text[heading.start() :]


def _start(client: TestClient) -> tuple[str, str]:
    character = client.post("/v1/characters", json=FIGHTER).json()["id"]
    session = client.post("/v1/sessions", json={"adventure_id": "builtin-barrow", "character_ids": [character]})
    return character, session.json()["id"]


def test_the_license_body_starts_at_the_heading_line_not_at_a_mention() -> None:
    preamble = 'Everything from "DESIGNATION OF PRODUCT IDENTITY" on reproduces the page.\n\n'
    license_text = "DESIGNATION OF PRODUCT IDENTITY\n\nThe names.\n\nEND OF LICENSE\n"
    assert _body(preamble + license_text) == license_text


def test_the_license_file_has_the_license_osrlib_installs() -> None:
    installed = resources.files("osrlib.data").joinpath("LICENSE-OGL.md").read_text(encoding="utf-8")
    assert _body(LICENSE_FILE.read_text(encoding="utf-8")) == _body(installed)


@pytest.mark.parametrize(
    "path", ["/v1/rules/classes", "/v1/rules/monsters/goblin", "/v1/rules/spells/sleep", "/v1/rules/license"]
)
def test_a_rules_response_links_the_license(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["link"] == LICENSE_LINK


def test_session_and_character_responses_with_game_content_link_the_license(client: TestClient) -> None:
    character, session = _start(client)
    command = client.post(
        f"/v1/sessions/{session}/commands", json={"command_type": "enter_dungeon", "dungeon_id": "barrow"}
    )
    assert command.status_code == 200
    save = client.post(f"/v1/sessions/{session}/saves").json()["id"]
    for response in (
        command,
        client.get(f"/v1/characters/{character}"),
        client.get(f"/v1/sessions/{session}/view"),
        client.get(f"/v1/sessions/{session}/referee-view"),
        client.get(f"/v1/sessions/{session}/events"),
        client.get(f"/v1/saves/{save}/document"),
    ):
        assert response.status_code == 200, response.url
        assert response.headers["link"] == LICENSE_LINK, response.url


def test_a_response_without_game_content_has_no_link(client: TestClient) -> None:
    character, session = _start(client)
    for response in (
        client.get("/health"),
        client.get("/v1/meta"),
        client.post("/v1/dice/roll", json={"expression": "1d6"}),
        client.get("/v1/characters"),
        client.get(f"/v1/sessions/{session}"),
        client.post(f"/v1/sessions/{session}/saves"),
        client.delete(f"/v1/characters/{character}"),
    ):
        assert response.is_success, response.url
        assert "link" not in response.headers, response.url


def test_a_failed_request_has_no_link(client: TestClient) -> None:
    response = client.get("/v1/rules/monsters/tarrasque")
    assert response.status_code == 404
    assert "link" not in response.headers


def test_a_304_and_a_head_keep_the_link(client: TestClient) -> None:
    first = client.get("/v1/rules/monsters/goblin")
    again = client.get("/v1/rules/monsters/goblin", headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["link"] == LICENSE_LINK
    head = client.head("/v1/rules/monsters/goblin")
    assert head.status_code == 200
    assert head.headers["link"] == LICENSE_LINK


def test_a_replayed_response_keeps_the_link(client: TestClient) -> None:
    body = {"monster_id": "goblin", "count": 2, "seed": 7}
    headers = {"Idempotency-Key": "goblins-1"}
    first = client.post("/v1/generate/monsters", json=body, headers=headers)
    replay = client.post("/v1/generate/monsters", json=body, headers=headers)
    assert first.headers["link"] == LICENSE_LINK
    assert replay.headers["idempotent-replayed"] == "true"
    assert replay.headers["link"] == LICENSE_LINK
    assert replay.json() == first.json()


def test_a_replayed_response_without_game_content_has_no_link(client: TestClient) -> None:
    headers = {"Idempotency-Key": "roll-1"}
    client.post("/v1/dice/roll", json={"expression": "1d6"}, headers=headers)
    replay = client.post("/v1/dice/roll", json={"expression": "1d6"}, headers=headers)
    assert replay.headers["idempotent-replayed"] == "true"
    assert "link" not in replay.headers


def test_a_browser_script_can_read_the_link(settings: Settings, make_client: Callable[..., TestClient]) -> None:
    allowed = "https://game.example"
    client = make_client(settings.model_copy(update={"cors_origins": (allowed,)}))
    response = client.get("/v1/rules/classes", headers={"Origin": allowed})
    assert response.headers["link"] == LICENSE_LINK
    exposed = {name.strip().lower() for name in response.headers["access-control-expose-headers"].split(",")}
    assert "link" in exposed


def test_the_openapi_document_lists_the_link_on_each_linked_operation() -> None:
    document = build_openapi()
    assert document["components"]["headers"]["Link"]["description"].startswith(f"`{LICENSE_LINK}`")
    linked = set()
    for item in document["paths"].values():
        for operation in item.values():
            for status, response in operation["responses"].items():
                listed = "Link" in response.get("headers", {})
                if status.startswith("2") or status == "304":
                    if listed:
                        linked.add(operation["operationId"])
                else:
                    assert not listed, (operation["operationId"], status)
    assert linked == LINKED_OPERATIONS


def test_the_openapi_description_names_the_license() -> None:
    info = build_openapi()["info"]
    description = " ".join(info["description"].split())
    assert "Open Game Content under the Open Game License 1.0a" in description
    assert "`GET /v1/rules/license` returns the license" in description
    assert info["license"] == {"name": "MIT", "identifier": "MIT"}
