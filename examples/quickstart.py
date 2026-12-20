"""Start a game with seven equipped adventurers and leave them at the Barrow entrance.

Run `python examples/quickstart.py` against a local anonymous server. On a server
that requires keys, pass the URL and `--api-key` with a referee key.
"""

import argparse
import json
from pathlib import Path
from typing import Any

from play_barrow import Api, light_torch

__all__ = ["main"]


def main() -> None:
    """Create the roster, prepare the party in town, and enter the dungeon."""
    parser = argparse.ArgumentParser(description="Start a game at the Barrow entrance with seven adventurers.")
    parser.add_argument("url", nargs="?", default="http://127.0.0.1:8640", help="the server's URL")
    parser.add_argument("--api-key", help="a referee key, when the server requires one")
    arguments = parser.parse_args()
    api = Api(arguments.url, arguments.api_key)

    roster = json.loads(Path(__file__).with_name("roster.json").read_text(encoding="utf-8"))
    ids = []
    for choices in roster:
        character = api.call("POST", "/v1/characters", choices)
        ids.append(character["id"])
        print(f"Created {character['name']} ({character['class_id']}).")

    start = {"adventure_id": "builtin-barrow", "character_ids": ids, "seed": 7}
    session = api.call("POST", "/v1/sessions", start)
    base = f"/v1/sessions/{session['id']}"
    print(f"Started {session['name']} as {session['id']}.")

    def send(command: dict[str, Any]) -> dict[str, Any]:
        outcome = api.call("POST", f"{base}/commands?include=view", command)
        if not outcome["accepted"]:
            reasons = ", ".join(rejection["code"] for rejection in outcome["rejections"])
            raise SystemExit(f"The session refused {command['command_type']} ({reasons}).")
        for message in outcome["messages"]:
            print(message)
        return outcome["view"]

    # Use the member ids the session assigns. Each arcane caster starts with one spell.
    rested = send({"command_type": "rest", "kind": "night"})
    for member in rested["party"]:
        if member["spell_book"]:
            send(
                {
                    "command_type": "prepare_spells",
                    "character_id": member["id"],
                    "selections": [{"spell_id": member["spell_book"][0]}],
                }
            )
    view = send({"command_type": "enter_dungeon", "dungeon_id": "barrow"})
    if torch := light_torch(view):
        send(torch)

    print(f"GET {api.base_url}{base}/view")
    print(f"GET {api.base_url}{base}/commands")
    print(f"POST {api.base_url}{base}/commands?include=view")


if __name__ == "__main__":
    main()
