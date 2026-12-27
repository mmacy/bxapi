"""A session on the server beside an osrlib oracle, for tests that play a scenario through HTTP.

Every command goes to the server and to the oracle, and the test fails when the two outcomes differ, so each test
that plays through [`Scenario`][tests.support.scenario.Scenario] has checked the server against osrlib at each step.
"""

from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.character import Character, party_to_document
from osrlib.core.events import Visibility
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure
from osrlib.crawl.commands import ALL_COMMAND_CLASSES, CommandKind, parse_command
from osrlib.messages import format_message

from bxapi.adventures import adventure_document
from tests.support.adventures import BARROW, BARROW_ID
from tests.support.sessions import SEED, Oracle, event_pages, ok, problem, start, unhandled

__all__ = ["Scenario", "rejection_codes", "event_codes"]

_KINDS = {
    command_class.model_fields["command_type"].default: command_class.command_kind
    for command_class in ALL_COMMAND_CLASSES
}


def rejection_codes(outcome: dict[str, Any]) -> list[str]:
    """Return the code of each rejection in a command outcome."""
    return [rejection["code"] for rejection in outcome["rejections"]]


def event_codes(outcome: dict[str, Any]) -> list[tuple[str, str]]:
    """Return the event type and code of each event in a command outcome."""
    return [(event["event_type"], event["code"]) for event in outcome["events"]]


class Scenario:
    """A session that a player and a referee client drive, and an osrlib oracle that plays the same commands."""

    def __init__(
        self,
        player: TestClient,
        referee: TestClient,
        party: list[Character],
        *,
        adventure: Adventure = BARROW,
        seed: int = SEED,
        ruleset: Ruleset | None = None,
    ) -> None:
        self.player = player
        self.referee = referee
        self.oracle = Oracle(
            [member.model_copy(deep=True) for member in party], adventure=adventure, seed=seed, ruleset=ruleset
        )
        if adventure is BARROW:
            adventure_id = BARROW_ID
        else:
            adventure_id = ok(referee.post("/v1/adventures", json=adventure_document(adventure)), 201)["id"]
        fields = {"ruleset": ruleset.model_dump(mode="json")} if ruleset is not None else {}
        self.id = start(
            referee, adventure_id=adventure_id, party_document=party_to_document(party), seed=seed, **fields
        )["id"]
        self.members = [member.id for member in self.oracle.game.party.members if member.id is not None]

    @classmethod
    def restored(cls, player: TestClient, referee: TestClient, document: dict[str, Any]) -> Scenario:
        """Return a scenario that continues from a save document, which the referee imports and restores."""
        scenario = cls.__new__(cls)
        scenario.player = player
        scenario.referee = referee
        scenario.oracle = Oracle.loaded(document)
        imported = ok(referee.post("/v1/saves/import", json=document), 201)
        scenario.id = ok(referee.post(f"/v1/saves/{imported['id']}/restore"), 201)["id"]
        scenario.members = [member.id for member in scenario.oracle.game.party.members if member.id is not None]
        return scenario

    def send(
        self, command: dict[str, Any], *, by_referee: bool = False, referee_events: bool = False, **params: Any
    ) -> dict[str, Any]:
        """Play a command on the server and on the oracle, check that the outcomes are equal, and return the outcome.

        A play command goes out with the player key and a referee command with the referee key. With `by_referee`, the
        referee sends a play command too. With `referee_events`, the referee also asks for every event and the oracle
        returns every event.
        """
        visibility = Visibility.REFEREE if referee_events else Visibility.PLAYER
        play = _KINDS[command["command_type"]] is CommandKind.PLAY
        sender = self.player if play and not by_referee else self.referee
        if referee_events:
            sender = self.referee
            params = params | {"visibility": "referee"}
        outcome = ok(sender.post(f"/v1/sessions/{self.id}/commands", json=command, params=params))
        expected = self.oracle.execute(command, visibility)
        if "view" in params.get("include", ""):
            expected = expected | {"view": self.oracle.view()}
        assert unhandled(outcome) == unhandled(expected)
        return outcome

    def accept(self, command: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        """Play a command and check that the session accepted it."""
        outcome = self.send(command, **kwargs)
        assert outcome["accepted"], outcome["rejections"]
        return outcome

    def refuse(self, command: dict[str, Any], *codes: str, **kwargs: Any) -> dict[str, Any]:
        """Play a command, check that the session refused it with `codes` and left its state alone, and return it."""
        before = self.snapshot()
        outcome = self.send(command, **kwargs)
        assert not outcome["accepted"] and rejection_codes(outcome) == list(codes), outcome
        assert self.snapshot() == before
        return outcome

    def forbid(self, command: dict[str, Any], member_id: str) -> None:
        """Check that a player can't send or preview a command, because it orders `member_id`, and that nothing ran."""
        before = self.snapshot()
        found = [
            problem(self.player.post(f"/v1/sessions/{self.id}/{path}", json=command), 403, "referee_member")
            for path in ("commands", "commands/preview")
        ]
        assert [body["member_id"] for body in found] == [member_id] * 2
        assert found[0]["detail"] == found[1]["detail"]
        parsed = parse_command(command)
        assert parsed is not None
        permission = self.oracle.game.command_permission(parsed)
        assert not permission.allowed
        assert permission.rejections[0].params["character"] == member_id
        expected = [rejection.model_dump(mode="json") for rejection in permission.rejections]
        assert [body["rejections"] for body in found] == [expected] * 2
        assert self.snapshot() == before

    def play(self, *commands: dict[str, Any]) -> None:
        """Play each command, and check that the session accepted it."""
        for command in commands:
            self.accept(command)

    def snapshot(self) -> dict[str, Any]:
        """Return the player's view and the revision, which a refused command leaves as they were."""
        info = ok(self.player.get(f"/v1/sessions/{self.id}"))
        return {"revision": info["revision"], "view": ok(self.player.get(f"/v1/sessions/{self.id}/view"))}

    def view(self) -> dict[str, Any]:
        """Return the player's view, after checking that it equals the oracle's except for the feature handles."""
        view = ok(self.player.get(f"/v1/sessions/{self.id}/view"))
        assert unhandled(view) == unhandled(self.oracle.view())
        return view

    def log(self, *, referee: bool = False) -> list[dict[str, Any]]:
        """Return every event the player (or the referee) can read, in order.

        The function reads the log in small pages, and checks that the events and their messages are the oracle's.
        """
        visibility = Visibility.REFEREE if referee else Visibility.PLAYER
        pages = event_pages(self.referee if referee else self.player, self.id, visibility=visibility.value)
        events = [event for page in pages for event in page["events"]]
        expected = self.oracle.log(visibility)
        assert unhandled(events) == unhandled([event.model_dump(mode="json") for event in expected])
        messages = [message for page in pages for message in page["messages"]]
        assert messages == [format_message(event) for event in expected]
        return events
