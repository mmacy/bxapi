"""Check how triggers, conditions, and feature use let a party play without a referee."""

import copy
import json
from collections.abc import Callable
from typing import Any

from fastapi.testclient import TestClient
from osrlib.core.events import Visibility
from osrlib.core.items import Coins
from osrlib.core.tables import MonsterEncounterEntry, ReactionResult
from osrlib.crawl.adventure import Adventure, TownSpec, find_unknown_fields
from osrlib.crawl.commands import EndEncounter, SetFlag
from osrlib.crawl.dungeon import (
    AreaSpec,
    DescriptionVariant,
    DungeonSpec,
    Edge,
    EdgeKind,
    FeatureSpec,
    FeatureUseSpec,
    KeyedEncounter,
    KeyedMonster,
    LevelSpec,
    ValuableSpec,
    WanderingRow,
    WanderingSpec,
    WanderingTable,
)
from osrlib.crawl.gates import FlagEqualsCondition, GateSpec, HasItemCondition
from osrlib.crawl.narrative import NarrativeBlock
from osrlib.crawl.triggers import (
    EncounterEndedPattern,
    EncounterStartedPattern,
    FeatureUsedPattern,
    ItemAcquiredPattern,
    ParleyAnsweredPattern,
    StanceChangedPattern,
    TimeElapsedPattern,
    TriggerSpec,
)
from osrlib.data import load_monsters

from bxapi.adventures import adventure_document

from .support.characters import roll_characters
from .support.scenario import Scenario, rejection_codes
from .support.sessions import EAST, WEST, ok, problem, split_handles, unhandled

__all__ = []

ENTER = {"command_type": "enter_dungeon", "dungeon_id": "mill"}
TO_TOWN = {"command_type": "travel_to_town"}
STANCES = {"attacks", "hostile", "uncertain", "indifferent", "friendly"}

SLUICE_OPEN = FlagEqualsCondition(key="sluice", value="open")
TOWN_TEXT = "A village beside a brimming millpond."
TOWN_TEXT_DRAINED = "A village beside a bed of cracked mud, where the millpond was."
WHEELHOUSE_TEXT = "The great wheel stands still, and the race is dry."
WHEELHOUSE_TEXT_OPEN = "Water roars down the race, and the great wheel turns."
LEVER_TEXT = "An iron lever stands upright beside the sluice gate."
LEVER_TEXT_OPEN = "An iron lever lies flat beside the open sluice gate."
STRONGBOX_TEXT = "A strongbox is bolted to the floor."
STRONGBOX_TEXT_OPEN = "Spray from the race beads on a strongbox bolted to the floor."
STRONGBOX_TEXT_EMPTIED = "The strongbox stands open and empty."
LEVER_LABEL = "Pull the lever"
WINCH_LABEL = "Wind the winch"
WINCH_REFUSAL = "The winch is locked, and the lock wants the miller's seal."
WINCH_SUCCESS = "The seal snaps off in the lock, and the winch turns."
SEAL_ID = "millers_seal"
SEAL_NAME = "The miller's seal"
POND_TURNS = 2
RAT_ROW = "the miller's rats"

LEVER = FeatureSpec(
    id="lever",
    kind="custom",
    description=LEVER_TEXT,
    description_when=(DescriptionVariant(condition=SLUICE_OPEN, text=LEVER_TEXT_OPEN),),
    use=FeatureUseSpec(label=LEVER_LABEL, turns=1),
)
WINCH = FeatureSpec(
    id="winch",
    kind="custom",
    description="A winch with a brass lock on its pawl.",
    use=FeatureUseSpec(
        label=WINCH_LABEL,
        requires=GateSpec(
            condition=HasItemCondition(item_id=SEAL_ID, consumes=True),
            narrative=NarrativeBlock(refusal=WINCH_REFUSAL, success=WINCH_SUCCESS),
        ),
    ),
)
MILLSTONE = FeatureSpec(id="millstone", kind="custom", description="A cracked millstone leans on the wall.")
STRONGBOX = FeatureSpec(
    id="strongbox",
    kind="treasure_cache",
    description=STRONGBOX_TEXT,
    description_when=(DescriptionVariant(condition=SLUICE_OPEN, text=STRONGBOX_TEXT_OPEN),),
    description_emptied=STRONGBOX_TEXT_EMPTIED,
    coins=Coins(gp=10),
    valuables=(ValuableSpec(id=SEAL_ID, kind="jewellery", name=SEAL_NAME, value_gp=300),),
)
WANDERING = WanderingSpec(
    chance_in_six=6,
    interval_turns=1,
    table=WanderingTable(
        id="mill",
        label="The mill",
        min_level=1,
        max_level=1,
        dice="1d6",
        rows=(
            WanderingRow(
                roll=1,
                roll_max=6,
                name=RAT_ROW,
                entry=MonsterEncounterEntry(kind="monster", monster_ids=("giant_rat",)),
                count_fixed=1,
                requires=FlagEqualsCondition(key="rats", value="loose"),
            ),
        ),
    ),
)


def journal(trigger_id: str, when: Any, text: str, *consequences: Any) -> TriggerSpec:
    """Return a repeatable trigger that writes a journal line, so a test can count its firings in the player view."""
    return TriggerSpec(
        id=trigger_id, when=when, repeatable=True, consequences=consequences, narrative=NarrativeBlock(journal=text)
    )


TRIGGERS = (
    journal(
        "sluice-opens",
        FeatureUsedPattern(dungeon_id="mill", level_number=1, feature_id="lever"),
        "The sluice gate grinds open.",
        SetFlag(key="sluice", value="open"),
    ),
    journal("winch-wound", FeatureUsedPattern(dungeon_id="mill", level_number=1, feature_id="winch"), "The winch."),
    journal("seal-taken", ItemAcquiredPattern(item_id=SEAL_ID), "The seal is cold in the hand."),
    journal(
        "pond-drains",
        TimeElapsedPattern(turns=POND_TURNS, since_flag="sluice"),
        "The millpond has drained.",
        SetFlag(key="pond", value="drained"),
    ),
    journal("goblins-met", EncounterStartedPattern(template_id="goblin"), "Goblins look up from the grain."),
    journal("goblins-settle", StanceChangedPattern(cause="opened"), "The goblins watch.", SetFlag(key="met", value=1)),
    # Whatever the goblins answer, the talk ends the meeting, so the test doesn't depend on the reaction roll.
    journal(
        "goblins-answer",
        ParleyAnsweredPattern(template_id="goblin"),
        "The goblins answer.",
        EndEncounter(outcome="parley", resolve_area=True),
    ),
    journal("goblins-left", EncounterEndedPattern(outcome="parley"), "The granary is quiet."),
)


def the_mill() -> Adventure:
    """Return an adventure with every authored field that osrlib 2.29.0 adds.

    The level is a row of four cells under the open sky: the entrance, a wheelhouse with a lever and a winch, a
    counting room with a strongbox, and a granary with two goblins. Every wandering check hits, and the one row of
    the level's table is absent until a flag says the rats are loose.
    """
    level = LevelSpec(
        number=1,
        width=4,
        height=1,
        entrance=(0, 0),
        light="daylight",
        wandering=WANDERING,
        edges={f"{x},0:west": Edge(kind=EdgeKind.OPEN) for x in (1, 2, 3)},
        areas=(
            AreaSpec(
                id="wheelhouse",
                name="Wheelhouse",
                description=WHEELHOUSE_TEXT,
                description_when=(DescriptionVariant(condition=SLUICE_OPEN, text=WHEELHOUSE_TEXT_OPEN),),
                cells=((1, 0),),
                features=(LEVER, WINCH, MILLSTONE),
            ),
            AreaSpec(id="counting_room", name="Counting room", cells=((2, 0),), features=(STRONGBOX,)),
            AreaSpec(
                id="granary",
                name="Granary",
                cells=((3, 0),),
                encounter=KeyedEncounter(
                    monsters=(KeyedMonster(template_id="goblin", count_fixed=2),),
                    stance=ReactionResult.INDIFFERENT,
                    aware=True,
                    party_aware=True,
                    distance_feet=10,
                    hoard=False,
                    carried_treasure=False,
                ),
            ),
        ),
    )
    return Adventure(
        name="The Mill",
        town=TownSpec(
            name="Millbrook",
            description=TOWN_TEXT,
            description_when=(
                DescriptionVariant(condition=FlagEqualsCondition(key="pond", value="drained"), text=TOWN_TEXT_DRAINED),
            ),
            travel_turns={"mill": 1},
        ),
        dungeons=(DungeonSpec(id="mill", name="The Mill", levels=(level,)),),
        triggers=TRIGGERS,
    )


MILL = the_mill()


def mill_document() -> dict[str, Any]:
    return copy.deepcopy(adventure_document(MILL))


FEATURES: dict[str, Callable[[dict[str, Any]], bool]] = {
    "lever": lambda feature: feature["use_label"] == LEVER_LABEL,
    "winch": lambda feature: feature["use_label"] == WINCH_LABEL,
    "millstone": lambda feature: feature["kind"] == "custom" and not feature["use_label"],
    "strongbox": lambda feature: feature["kind"] == "treasure_cache",
}
"""How a test finds each feature of the mill in a player view, which lists a feature under a handle."""


def at_the_mill(player: TestClient, referee: TestClient, *route: dict[str, Any]) -> Scenario:
    """Return a session at the mill whose party has entered the dungeon and walked `route`."""
    play = Scenario(player, referee, roll_characters(), adventure=MILL)
    play.play(ENTER, *route)
    return play


def feature_in(view: dict[str, Any], name: str) -> dict[str, Any]:
    """Return a player view's entry for a feature of the mill."""
    [found] = [feature for feature in view["explored"][0]["features"] if FEATURES[name](feature)]
    return found


def work(
    play: Scenario, name: str, command_type: str = "use_feature", *, referee_events: bool = False
) -> dict[str, Any]:
    """Send a feature command with the handle the player view gives, and check the outcome against the oracle's.

    The server gives each session its own handle key, so the oracle gets the handle that its own view gives the
    same feature.
    """
    command = {"command_type": command_type, "feature_id": feature_in(play.view(), name)["id"]}
    sender, params, visibility = play.player, {}, Visibility.PLAYER
    if referee_events:
        sender, params, visibility = play.referee, {"visibility": "referee"}, Visibility.REFEREE
    outcome = ok(sender.post(f"/v1/sessions/{play.id}/commands", json=command, params=params))
    twin = command | {"feature_id": feature_in(play.oracle.view(), name)["id"]}
    assert unhandled(outcome) == unhandled(play.oracle.execute(twin, visibility))
    return outcome


def refused(play: Scenario, name: str, command_type: str = "use_feature") -> list[dict[str, Any]]:
    """Send a feature command that the session refuses, check that nothing changed, and return the rejections."""
    before = play.snapshot()
    outcome = work(play, name, command_type)
    assert not outcome["accepted"] and outcome["events"] == []
    assert play.snapshot() == before
    return outcome["rejections"]


def of_type(events: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [event for event in events if event["event_type"] == event_type]


def journal_lines(events: list[dict[str, Any]]) -> list[str]:
    return [event["text"] for event in of_type(events, "journal_entry_added")]


def referee_view(play: Scenario) -> dict[str, Any]:
    """Return the referee view, after checking that it equals the oracle's except for the feature handles.

    The command log and the event log have the handle of each feature the party worked, so the check leaves the
    handles out of them too.
    """
    view = ok(play.referee.get(f"/v1/sessions/{play.id}/referee-view"))
    rest, features = split_handles(view)
    expected, expected_features = split_handles(play.oracle.view(Visibility.REFEREE))
    assert (unhandled(rest), features) == (unhandled(expected), expected_features)
    return view


def what_a_player_reads(play: Scenario) -> str:
    """Return the text of the player's view of the session and of every event in the player's log."""
    return json.dumps([play.view(), play.log()])


def test_a_player_works_a_feature_and_a_trigger_gives_the_act_its_effect(
    player: TestClient, referee: TestClient
) -> None:
    play = at_the_mill(player, referee, EAST)
    listed = ok(player.get(f"/v1/sessions/{play.id}/commands"))["commands"]
    assert {"command_type": "use_feature", "kind": "play"} in listed

    before = play.view()
    lever = feature_in(before, "lever")
    assert lever["id"].startswith("feature:") and lever["kind"] == "custom"
    assert (lever["use_label"], lever["use_rejections"], lever["description"]) == (LEVER_LABEL, [], LEVER_TEXT)
    [pull] = lever["uses"]
    assert pull["id"].startswith("use:")
    assert pull == {
        "id": pull["id"],
        "label": LEVER_LABEL,
        "price": None,
        "rejections": [],
        "member_rejections": {member: [] for member in play.members},
    }
    millstone = feature_in(before, "millstone")
    assert (millstone["uses"], millstone["use_label"], millstone["use_rejections"]) == ([], "", [])
    # The party works a lever and takes nothing from it, so the view doesn't list it with the caches.
    assert before["features_here"] == []

    outcome = work(play, "lever")
    assert outcome["accepted"] and outcome["mode"] == "exploring"
    [used] = of_type(outcome["events"], "feature_used")
    assert used == {
        "event_type": "feature_used",
        "code": "exploration.feature.used",
        "visibility": "player",
        "feature_id": "",
        "feature_handle": lever["id"],
        "use_id": "",
        "use_handle": pull["id"],
        "character_id": play.members[0],
        "dungeon_id": "mill",
        "level_number": 1,
        "area_id": "wheelhouse",
        "label": LEVER_LABEL,
        "narrative": None,
    }
    # The referee's copy has the authored id, which the trigger matched.
    [as_referee] = of_type(play.log(referee=True), "feature_used")
    assert as_referee == used | {"feature_id": "lever"}

    # The trigger on the act opens the sluice, and the players read its journal line and the new descriptions.
    assert journal_lines(outcome["events"]) == ["The sluice gate grinds open."]
    assert {"trigger_fired", "flag_set"}.isdisjoint(event["event_type"] for event in outcome["events"])
    assert referee_view(play)["flags"] == {"sluice": "open"}
    after = play.view()
    assert feature_in(after, "lever")["description"] == LEVER_TEXT_OPEN
    assert [(area["id"], area["description"]) for area in after["explored"][0]["areas"]] == [
        ("wheelhouse", WHEELHOUSE_TEXT_OPEN)
    ]
    # The use takes one turn.
    assert after["clock_rounds"] - before["clock_rounds"] == 60

    # The party can work a feature any number of times, and a repeatable trigger fires each time.
    again = work(play, "lever")
    assert again["accepted"] and journal_lines(again["events"]) == ["The sluice gate grinds open."]
    assert play.view()["clock_rounds"] - after["clock_rounds"] == 60


def test_the_view_gives_the_rejection_a_use_would_get(player: TestClient, referee: TestClient) -> None:
    play = at_the_mill(player, referee, EAST)
    winch = feature_in(play.view(), "winch")
    locked = [
        {"code": "exploration.feature.gate_refused", "params": {"feature": winch["id"], "refusal": WINCH_REFUSAL}}
    ]
    assert winch["use_rejections"] == locked
    assert refused(play, "winch") == locked
    millstone = feature_in(play.view(), "millstone")
    assert refused(play, "millstone") == [
        {"code": "exploration.feature.not_usable", "params": {"feature": millstone["id"]}}
    ]

    # From the next room, the lever and the winch are out of reach, and the strongbox there has no use.
    play.play(EAST)
    view = play.view()
    for name in ("lever", "winch"):
        out_of_reach = [{"code": "exploration.feature.unknown", "params": {"feature": feature_in(view, name)["id"]}}]
        assert feature_in(view, name)["use_rejections"] == out_of_reach
        assert refused(play, name) == out_of_reach
    strongbox = feature_in(view, "strongbox")
    assert (strongbox["use_label"], strongbox["use_rejections"]) == ("", [])
    assert rejection_codes({"rejections": refused(play, "strongbox")}) == ["exploration.feature.not_usable"]
    # An authored id reaches only the features where the party stands, as a handle does.
    for authored in ("lever", "no_such_feature"):
        play.refuse({"command_type": "use_feature", "feature_id": authored}, "exploration.feature.unknown")
    play.refuse({"command_type": "use_feature", "feature_id": "strongbox"}, "exploration.feature.not_usable")

    # In an encounter, the party can work the features where it stands, and the lever and the winch are elsewhere.
    play.play(EAST)
    view = play.view()
    assert view["mode"] == "encounter"
    for name in ("lever", "winch"):
        out_of_reach = [{"code": "exploration.feature.unknown", "params": {"feature": feature_in(view, name)["id"]}}]
        assert feature_in(view, name)["use_rejections"] == out_of_reach
        assert refused(play, name) == out_of_reach

    # In a battle, the view still has each label and gives no rejections, and the session refuses the command for its
    # mode.
    play.play({"command_type": "engage_battle"})
    view = play.view()
    assert view["mode"] == "battle"
    for name in ("lever", "winch"):
        assert feature_in(view, name)["use_rejections"] == []
        assert rejection_codes({"rejections": refused(play, name)}) == ["session.command.wrong_mode"]


def test_a_gate_takes_a_valuable_the_adventure_names(player: TestClient, referee: TestClient) -> None:
    play = at_the_mill(player, referee, EAST, EAST)
    # Until the party takes the seal, nothing a player reads names it.
    unopened = what_a_player_reads(play)
    assert SEAL_ID not in unopened and SEAL_NAME not in unopened

    taken = work(play, "strongbox", "take_treasure")
    assert taken["accepted"]
    [share, coins_only] = of_type(taken["events"], "item_acquired")
    [seal] = share["item_ids"]
    holder = share["character_id"]
    assert seal.startswith("valuable-") and share["valuable_authored_ids"] == {seal: SEAL_ID}
    assert share["valuable_names"] == {seal: SEAL_NAME}
    assert (coins_only["item_ids"], coins_only["valuable_authored_ids"]) == ([], {})
    # The trigger names the seal by its authored id.
    assert journal_lines(taken["events"]) == ["The seal is cold in the hand."]
    view = play.view()
    [member] = [member for member in view["party"] if member["id"] == holder]
    [carried] = member["inventory"]["valuables"]
    assert (carried["instance_id"], carried["authored_id"], carried["name"]) == (seal, SEAL_ID, SEAL_NAME)

    # The winch's gate is a has_item condition on the seal's id, and it takes the seal as its toll.
    play.play(WEST)
    assert feature_in(play.view(), "winch")["use_rejections"] == []
    wound = work(play, "winch")
    assert wound["accepted"]
    assert [event["event_type"] for event in wound["events"]] == [
        "item_consumed",
        "feature_used",
        "journal_entry_added",
    ]
    [toll] = of_type(wound["events"], "item_consumed")
    assert (toll["character_id"], toll["item_id"]) == (holder, seal)
    assert toll["valuable_names"] == {seal: SEAL_NAME}
    assert toll["valuable_phrases"] == {seal: "the miller's seal"}
    [used] = of_type(wound["events"], "feature_used")
    assert (used["label"], used["narrative"], used["feature_id"]) == (WINCH_LABEL, WINCH_SUCCESS, "")
    after = play.view()
    assert all(member["inventory"]["valuables"] == [] for member in after["party"])
    assert rejection_codes({"rejections": feature_in(after, "winch")["use_rejections"]}) == [
        "exploration.feature.gate_refused"
    ]


def test_a_referee_removes_a_valuable_by_its_authored_id(player: TestClient, referee: TestClient) -> None:
    play = at_the_mill(player, referee, EAST, EAST)
    taken = work(play, "strongbox", "take_treasure")
    [holder] = [event["character_id"] for event in of_type(taken["events"], "item_acquired") if event["item_ids"]]
    play.play(WEST)
    assert feature_in(play.view(), "winch")["use_rejections"] == []

    play.accept({"command_type": "remove_item", "character_id": holder, "item_id": SEAL_ID})
    view = play.view()
    assert all(member["inventory"]["valuables"] == [] for member in view["party"])
    assert view["valuable_names"] == {}
    # The condition on the seal's id stops holding, so the gate refuses the winch again.
    assert refused(play, "winch") == [
        {
            "code": "exploration.feature.gate_refused",
            "params": {"feature": feature_in(view, "winch")["id"], "refusal": WINCH_REFUSAL},
        }
    ]
    play.refuse({"command_type": "remove_item", "character_id": holder, "item_id": SEAL_ID}, "items.remove.not_carried")


def test_the_text_the_players_read_follows_the_adventures_state(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=MILL)
    assert play.view()["town_description"] == TOWN_TEXT
    play.play(ENTER, EAST, EAST)

    def texts() -> dict[str, str]:
        view = play.view()
        [wheelhouse] = [area for area in view["explored"][0]["areas"] if area["id"] == "wheelhouse"]
        return {
            "town": view["town_description"],
            "wheelhouse": wheelhouse["description"],
            "lever": feature_in(view, "lever")["description"],
            "strongbox": feature_in(view, "strongbox")["description"],
        }

    written = {"town": TOWN_TEXT, "wheelhouse": WHEELHOUSE_TEXT, "lever": LEVER_TEXT, "strongbox": STRONGBOX_TEXT}
    opened = {"wheelhouse": WHEELHOUSE_TEXT_OPEN, "lever": LEVER_TEXT_OPEN, "strongbox": STRONGBOX_TEXT_OPEN}
    assert texts() == written
    # A player reads the text for the state the adventure is in, and none of the texts for its other states.
    hidden = (TOWN_TEXT_DRAINED, *opened.values(), STRONGBOX_TEXT_EMPTIED, "description_when", "description_emptied")
    shown = what_a_player_reads(play)
    assert [text for text in hidden if text in shown] == []

    play.accept({"command_type": "set_flag", "key": "sluice", "value": "open"})
    assert texts() == written | opened
    play.accept({"command_type": "set_flag", "key": "pond", "value": "drained"})
    assert texts() == written | opened | {"town": TOWN_TEXT_DRAINED}
    play.accept({"command_type": "set_flag", "key": "sluice", "value": "shut"})
    assert texts() == written | {"town": TOWN_TEXT_DRAINED}

    # An emptied cache shows its own text, whichever variant holds.
    play.accept({"command_type": "set_flag", "key": "sluice", "value": "open"})
    assert work(play, "strongbox", "take_treasure")["accepted"]
    assert feature_in(play.view(), "strongbox")["emptied"] is True
    assert texts() == written | opened | {"town": TOWN_TEXT_DRAINED, "strongbox": STRONGBOX_TEXT_EMPTIED}
    # No event has the text, so a client reads it from the view.
    assert [text for text in (*written.values(), *hidden) if text in json.dumps(play.log(referee=True))] == []


def test_a_count_of_turns_fires_a_trigger_and_the_players_see_what_it_does(
    player: TestClient, referee: TestClient
) -> None:
    play = at_the_mill(player, referee, EAST)
    assert referee_view(play)["flag_rounds"] == {}
    assert work(play, "lever")["accepted"]
    opened_at = play.view()["clock_rounds"]
    assert referee_view(play)["flag_rounds"] == {"sluice": opened_at}

    # Each search takes a turn, and the count from the sluice's flag ends on the second.
    first, second = (
        play.accept({"command_type": "search", "character_id": member, "kind": "secret_doors"})
        for member in play.members
    )
    assert journal_lines(first["events"]) == []
    assert journal_lines(second["events"]) == ["The millpond has drained."]
    assert "time_elapsed" not in {event["event_type"] for event in first["events"] + second["events"]}
    assert "time_elapsed" not in {event["event_type"] for event in play.log()}
    assert play.view()["town_description"] == TOWN_TEXT_DRAINED

    [mark] = of_type(play.log(referee=True), "time_elapsed")
    assert mark == {
        "event_type": "time_elapsed",
        "code": "session.time.elapsed",
        "visibility": "referee",
        "turns": POND_TURNS,
        "since_flag": "sluice",
        "occurrence": 1,
        "rounds_total": opened_at + 60 * POND_TURNS,
        "missed_for": None,
    }
    rounds = {"sluice": opened_at, "pond": mark["rounds_total"]}
    assert referee_view(play)["flag_rounds"] == rounds
    # The rounds of the flag writes are the referee's.
    assert "flag_rounds" not in play.view()
    assert "flag_rounds" not in what_a_player_reads(play)
    problem(player.get(f"/v1/sessions/{play.id}/referee-view"), 403, "referee_required")

    # A save has the rounds, and a session restored from it counts from them.
    saved = ok(player.post(f"/v1/sessions/{play.id}/saves", json={}), 201)
    document = ok(referee.get(f"/v1/saves/{saved['id']}/document"))
    assert document["payload"]["adventure_state"]["flag_rounds"] == rounds
    again = Scenario.restored(player, referee, document)
    assert referee_view(again)["flag_rounds"] == rounds
    # Another pull writes the flag again, which starts the count over from that write.
    assert work(again, "lever")["accepted"]
    pulled_at = again.view()["clock_rounds"]
    assert referee_view(again)["flag_rounds"] == rounds | {"sluice": pulled_at}
    passed = again.accept({"command_type": "advance_time", "n": POND_TURNS, "unit": "turn"}, referee_events=True)
    [next_mark] = of_type(passed["events"], "time_elapsed")
    assert (next_mark["since_flag"], next_mark["rounds_total"]) == ("sluice", pulled_at + 60 * POND_TURNS)
    assert journal_lines(passed["events"]) == ["The millpond has drained."]


def test_a_wandering_row_whose_condition_fails_finds_nothing(player: TestClient, referee: TestClient) -> None:
    play = at_the_mill(player, referee, EAST)
    # Every check on the level hits, and the table's one row needs a flag that nothing has set.
    quiet = work(play, "lever", referee_events=True)
    [check] = of_type(quiet["events"], "wandering_check")
    assert (check["chance"], check["encounter"], check["absent_row"]) == (6, False, RAT_ROW)
    assert check["visibility"] == "referee" and 1 <= check["roll"] <= 6
    assert quiet["mode"] == "exploring" and of_type(quiet["events"], "encounter_started") == []
    shown = what_a_player_reads(play)
    assert "wandering_check" not in shown and "absent_row" not in shown and RAT_ROW not in shown

    # Once the flag holds, the same check finds the row's creature.
    play.accept({"command_type": "set_flag", "key": "rats", "value": "loose"})
    loud = work(play, "lever", referee_events=True)
    [check] = of_type(loud["events"], "wandering_check")
    assert (check["chance"], check["encounter"], check["absent_row"]) == (6, True, None)
    [started] = of_type(loud["events"], "encounter_started")
    intro = load_monsters().get("giant_rat").intro
    assert intro and started["group_intros"] == [intro]
    # A wandering group belongs to no area.
    assert (started["count"], len(started["monster_ids"]), started["area_ref"]) == (1, 1, None)
    assert loud["mode"] in ("encounter", "battle")
    [group] = play.view()["encounter"]["groups"]
    assert (group["intro"], [member["id"] for member in group["members"]]) == (intro, started["monster_ids"])


def test_an_adventure_runs_a_meeting_with_monsters_with_no_referee(player: TestClient, referee: TestClient) -> None:
    play = at_the_mill(player, referee, EAST, EAST)
    met = play.accept(EAST)
    assert met["mode"] == "encounter"
    intro = load_monsters().get("goblin").player_intro
    [group] = play.view()["encounter"]["groups"]
    goblins = [member["id"] for member in group["members"]]
    assert intro and group["intro"] == intro and len(goblins) == 2
    # The events name the encounter's creatures and its area, which the party stands in.
    where = {"monster_ids": goblins, "area_ref": "mill:1:granary"}
    [started] = of_type(met["events"], "encounter_started")
    assert started["group_intros"] == [intro]
    assert {key: started[key] for key in where} == where
    [opening] = of_type(met["events"], "stance_changed")
    assert opening == {
        "event_type": "stance_changed",
        "code": "encounter.stance.changed",
        "visibility": "player",
        "stance": "indifferent",
        "cause": "opened",
        **where,
    }
    # The triggers on the encounter opening and on its first stance have fired.
    assert journal_lines(met["events"]) == ["Goblins look up from the grain.", "The goblins watch."]
    assert referee_view(play)["flags"] == {"met": 1}

    # A group that joins the open encounter has its description in its event and in the view.
    rat = {"command_type": "spawn_monsters", "template_id": "giant_rat", "count_fixed": 1, "distance_feet": 10}
    [joined] = of_type(play.accept(rat)["events"], "encounter_group_joined")
    rat_intro = load_monsters().get("giant_rat").intro
    assert rat_intro and joined["intro"] == rat_intro and len(joined["monster_ids"]) == 1
    assert [group["intro"] for group in play.view()["encounter"]["groups"]] == [intro, rat_intro]
    where = where | {"monster_ids": goblins + joined["monster_ids"]}

    speaker = play.members[0]
    talked = play.accept({"command_type": "parley", "character_id": speaker})
    [answer] = of_type(talked["events"], "parley_answered")
    assert answer["stance"] in STANCES
    assert answer == {
        "event_type": "parley_answered",
        "code": "encounter.parley.answered",
        "visibility": "player",
        "character_id": speaker,
        "stance": answer["stance"],
        "changed": answer["stance"] != "indifferent",
        **where,
    }
    # A stance event follows the answer only when the roll changed the stance.
    by_parley = [event for event in of_type(talked["events"], "stance_changed") if event["cause"] == "parley"]
    assert [event["stance"] for event in by_parley] == [answer["stance"]] * answer["changed"]
    assert all({key: event[key] for key in where} == where for event in by_parley)
    assert "reaction_rolled" not in {event["event_type"] for event in talked["events"]}

    # The trigger on the answer ends the encounter, and the trigger on that ending fires in the same command. The
    # interpreter runs a trigger's consequences before it writes the trigger's journal line.
    [ended] = of_type(talked["events"], "encounter_ended")
    assert ended == {
        "event_type": "encounter_ended",
        "code": "encounter.ended",
        "visibility": "player",
        "outcome": "parley",
        **where,
    }
    assert journal_lines(talked["events"]) == ["The granary is quiet.", "The goblins answer."]
    assert talked["mode"] == "exploring" and play.view()["encounter"] is None
    # The ending resolved the area, so the party meets nobody when it walks in again.
    assert [play.accept(step)["mode"] for step in (WEST, EAST)] == ["exploring", "exploring"]


def test_every_new_authored_field_uploads_without_a_warning(player: TestClient, referee: TestClient) -> None:
    document = mill_document()
    written = json.dumps(document)
    for field in ('"use"', '"description_when"', '"description_emptied"', '"requires"', f'"id": "{SEAL_ID}"'):
        assert field in written, field
    patterns = {trigger["when"]["pattern_type"] for trigger in document["payload"]["triggers"]}
    assert patterns >= {
        "encounter_started",
        "parley_answered",
        "stance_changed",
        "encounter_ended",
        "time_elapsed",
        "feature_used",
    }
    assert find_unknown_fields(document["payload"]) == ()

    checked = ok(player.post("/v1/adventures/validate", json=document))
    assert checked["valid"] is True
    assert (checked["unknown_fields"], checked["unknown_field_count"]) == ([], 0)
    uploaded = ok(player.post("/v1/adventures", json=document), 201)
    assert (uploaded["unknown_fields"], uploaded["unknown_field_count"]) == ([], 0)
    assert ok(referee.get(f"/v1/adventures/{uploaded['id']}/document")) == document
    # The level's own table comes back with its row's condition.
    [row] = document["payload"]["dungeons"][0]["levels"][0]["wandering"]["table"]["rows"]
    assert row["requires"] == {"condition_type": "flag_equals", "key": "rats", "value": "loose", "negate": False}
