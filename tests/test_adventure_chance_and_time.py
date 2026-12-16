from fastapi.testclient import TestClient
from osrlib.crawl.adventure import Adventure, TownSpec
from osrlib.crawl.dungeon import AreaSpec, DungeonSpec, Edge, EdgeKind, LevelSpec, WanderingSpec
from osrlib.crawl.narrative import NarrativeBlock
from osrlib.crawl.triggers import AreaEnteredPattern, DawnDuskPattern, TriggerSpec

from .support.characters import roll_characters
from .support.scenario import Scenario
from .support.sessions import EAST, WEST, ok, problem

CHANCE = 3
DRAUGHT = TriggerSpec(
    id="draught",
    name="A draught",
    when=AreaEnteredPattern(dungeon_id="loop", level_number=1, area_id="hall"),
    repeatable=True,
    chance_in_six=CHANCE,
    narrative=NarrativeBlock(
        fired="The referee rolls for a draught.", journal="A draught stirs the dust.", speaker="wind"
    ),
)
NIGHTFALL = TriggerSpec(
    id="nightfall",
    when=DawnDuskPattern(moment="dusk"),
    repeatable=True,
    narrative=NarrativeBlock(fired="The referee marks the dusk.", journal="Night falls.", speaker="the watch"),
)


def the_loop() -> Adventure:
    """Return an adventure with a hall that a draught fills on a 3 in 6 chance each time the party enters, and a
    trigger that fires at every dusk."""
    level = LevelSpec(
        number=1,
        width=2,
        height=1,
        entrance=(0, 0),
        wandering=WanderingSpec(chance_in_six=0),
        edges={"1,0:west": Edge(kind=EdgeKind.OPEN)},
        areas=(AreaSpec(id="hall", name="Hall", description="An empty hall.", cells=((1, 0),)),),
    )
    return Adventure(
        name="The Loop",
        town=TownSpec(name="Loopton", travel_turns={"loop": 1}),
        dungeons=(DungeonSpec(id="loop", name="The Loop", levels=(level,)),),
        triggers=(DRAUGHT, NIGHTFALL),
    )


LOOP = the_loop()
ENTER_LOOP = {"command_type": "enter_dungeon", "dungeon_id": "loop"}


def test_a_trigger_with_a_chance_rolls_a_die_the_players_never_see(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=LOOP)
    play.play(ENTER_LOOP)
    entries = 10
    for _ in range(entries):
        play.accept(EAST, referee_events=True)
        play.accept(WEST, referee_events=True)

    referee_log = play.log(referee=True)
    rolls = [event for event in referee_log if event["event_type"] == "dice_rolled"]
    fired = [event for event in referee_log if event["event_type"] == "trigger_fired"]
    assert len(rolls) == entries
    assert {event["expression"] for event in rolls} == {"1d6"}
    assert len(fired) == sum(1 for roll in rolls if roll["total"] <= CHANCE)
    assert 0 < len(fired) < entries, "the seed should give both outcomes"
    assert {event["trigger_id"] for event in fired} == {"draught"}

    # The command log records each roll with the trigger as its source, so a replay draws the same dice.
    commands = ok(referee.get(f"/v1/sessions/{play.id}/referee-view"))["command_log"]
    assert [(entry["expression"], entry["source"]) for entry in commands if entry["command_type"] == "roll_dice"] == [
        ("1d6", "trigger:draught")
    ] * entries

    # The players read the journal line of each firing, and nothing of the die, the chance, or the trigger.
    shown = play.log()
    assert {"dice_rolled", "trigger_fired"}.isdisjoint(event["event_type"] for event in shown)
    journal = [event for event in shown if event["event_type"] == "journal_entry_added"]
    assert [(event["text"], event["speaker"]) for event in journal] == [("A draught stirs the dust.", "wind")] * len(
        fired
    )
    bodies = [
        player.get(f"/v1/sessions/{play.id}{path}").text for path in ("", "/view", "/commands", "/events?limit=500")
    ]
    for secret in ("chance_in_six", "dice_rolled", "roll_dice", "adjudication", "trigger:draught", "trigger_fired"):
        assert all(secret not in body for body in bodies), secret


def test_a_trigger_at_dusk_fires_once_for_each_dusk_a_command_passes(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=LOOP)
    play.play(ENTER_LOOP)
    passing = {"command_type": "advance_time", "n": 2, "unit": "day"}
    outcome = play.accept(passing, referee_events=True)
    moments = [event["moment"] for event in outcome["events"] if event["event_type"] == "dawn_dusk"]
    assert sorted(moments) == ["dawn", "dawn", "dusk", "dusk"]
    assert len([event for event in outcome["events"] if event["event_type"] == "trigger_fired"]) == 2

    shown = play.log()
    assert "dawn_dusk" not in {event["event_type"] for event in shown}
    assert [event["text"] for event in shown if event["event_type"] == "journal_entry_added"] == ["Night falls."] * 2


def test_a_span_of_time_rolled_on_dice_is_a_referee_roll(player: TestClient, referee: TestClient) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=LOOP)
    play.play(ENTER_LOOP)
    outcome = play.accept({"command_type": "advance_time", "n_dice": "1d4", "unit": "turn"}, referee_events=True)
    [roll] = [event for event in outcome["events"] if event["event_type"] == "dice_rolled"]
    [passed] = [event for event in outcome["events"] if event["event_type"] == "time_advanced"]
    assert roll["expression"] == "1d4" and 1 <= roll["total"] <= 4
    assert (passed["n"], passed["unit"]) == (roll["total"], "turn")
    assert {"dice_rolled", "time_advanced"}.isdisjoint(event["event_type"] for event in play.log())
    commands = ok(referee.get(f"/v1/sessions/{play.id}/referee-view"))["command_log"]
    assert commands[-1]["n_dice"] == "1d4" and commands[-1]["n"] is None


def test_an_advance_of_time_that_gives_both_forms_is_a_validation_error(
    player: TestClient, referee: TestClient
) -> None:
    play = Scenario(player, referee, roll_characters(), adventure=LOOP)
    before = play.snapshot()
    for body in (
        {"command_type": "advance_time", "n": 1, "n_dice": "1d4", "unit": "turn"},
        {"command_type": "advance_time", "unit": "turn"},
    ):
        found = problem(referee.post(f"/v1/sessions/{play.id}/commands", json=body), 422, "validation_error")
        assert found["errors"][0]["loc"] == ["body", "advance_time"]
        assert found["errors"][0]["msg"] == "Value error, exactly one of n or n_dice is required"
    assert play.snapshot() == before
