"""The review of an adventure: osrlib's findings, counted, each with its sentence.

An adventure that osrlib accepts can still have a last quest nobody can complete, or text that only a referee would
read. osrlib's [`review_adventure`][osrlib.crawl.review.review_adventure] finds those problems.
[`run_review`][bxapi.reviews.run_review] calls it with the two options of a ruleset that the review reads, which
[`ReviewQuery`][bxapi.reviews.ReviewQuery] takes from a request's query parameters.

A finding names parts of the adventure that a player hasn't seen. So a caller who sent the document gets a
[`DocumentReview`][bxapi.reviews.DocumentReview], which always has the findings, and the review of a stored adventure is
an [`AdventureReview`][bxapi.reviews.AdventureReview], which leaves them out for a player.
"""

from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import Depends, Query
from osrlib.core.ruleset import Ruleset
from osrlib.crawl.adventure import Adventure
from osrlib.crawl.review import ReviewFinding, ReviewSeverity, review_adventure
from osrlib.data import load_equipment, load_monsters
from osrlib.messages import format_finding
from pydantic.json_schema import SkipJsonSchema

from bxapi.models import ApiModel, left_out_when_none

__all__ = [
    "MAX_FINDINGS",
    "AdventureReview",
    "DocumentReview",
    "ReviewOptions",
    "ReviewQuery",
    "ReviewSummary",
    "ReviewedFinding",
    "run_review",
]

MAX_FINDINGS = 100
"""The most findings the server returns for one review."""

RefereeOption = Literal["present", "absent"]
CombatModeOption = Literal["abstract", "tactical"]


@dataclass(frozen=True)
class ReviewOptions:
    """The options of a ruleset that osrlib's review reads."""

    referee: RefereeOption = "present"
    """Whether a referee runs the game."""
    combat_mode: CombatModeOption = "abstract"
    """Whether fights can use a grid. This affects which dungeon doors monsters can open."""


def _review_options(
    referee: Annotated[
        RefereeOption,
        Query(
            description="Whether a referee runs the game to review the adventure for: `present` or `absent`. Send the "
            "`referee` of the `ruleset` you'll start the session with. With `absent`, the review also reports what "
            "only a referee could make happen, read aloud, or rule on. Defaults to `present`."
        ),
    ] = "present",
    combat_mode: Annotated[
        CombatModeOption,
        Query(
            description="Your session's `combat_mode`, `abstract` (default) or `tactical`. With `referee=absent`, "
            "the quest check assumes monsters can open gated doors on dungeon levels where a tactical fight "
            "can occur. This setting doesn't change the checks on the hex map."
        ),
    ] = "abstract",
) -> ReviewOptions:
    return ReviewOptions(referee=referee, combat_mode=combat_mode)


ReviewQuery = Annotated[ReviewOptions, Depends(_review_options)]
"""Annotate an endpoint parameter with this type to read `referee` and `combat_mode` from the query."""


class ReviewSummary(ApiModel):
    """How many findings a review has of each osrlib `ReviewSeverity`, from the worst to the mildest.

    The counts include every finding, even when `findings` is cut to 100. The adventure plays with no referee when
    `unfinishable`, `not_checked`, and `needs_referee` are all 0 in a review with `referee` set to `absent`. The
    summary names no place in the adventure and quotes none of its text.
    """

    unfinishable: int
    """The number of reasons that the party can't complete any quest that concludes the adventure. Warn the players
    before they start when it isn't 0."""
    not_checked: int
    """1 when the adventure is too large for osrlib to work out whether it can be finished, and 0 otherwise. Tell the
    players that the adventure wasn't checked."""
    never_happens: int
    """The number of findings about content that can't happen in play. The adventure can still be finishable without
    that content, which is for the author to fix."""
    needs_referee: int
    """The number of findings about content that the adventure leaves to a referee, when the game has none. The
    adventure plays, and the players miss what the referee would have told them or ruled."""


class ReviewedFinding(ApiModel):
    """One problem that the review found, with a sentence that describes it."""

    finding: ReviewFinding
    """osrlib's `ReviewFinding`, unchanged: its `code`, `severity`, and `params`, the `path` to the part of the
    adventure with the problem, and that path as one string in `location`. The `path` starts at the document's
    `payload`."""
    message: str
    """The finding as an English sentence from osrlib's `format_finding`. It says what's wrong and not where, so show it
    beside `finding.location`."""


class _Review(ApiModel):
    referee: RefereeOption
    """The `referee` that the review ran with."""
    combat_mode: CombatModeOption
    """The `combat_mode` that the review ran with."""
    summary: ReviewSummary
    """How many findings the review has of each severity."""


class DocumentReview(_Review):
    """osrlib's review of the adventure document in the request, with the findings for any role.

    The review reports problems in an adventure that osrlib accepts. No findings means that osrlib found no problem,
    which isn't a promise that the adventure has none.
    """

    findings: list[ReviewedFinding]
    """The findings in osrlib's order: from the worst severity to the mildest, then in the order of the document, at
    most 100. When the review found more, these are the worst ones, and the counts in `summary` add up to the total.
    Empty when the review found nothing."""


class AdventureReview(_Review):
    """osrlib's review of a stored or built-in adventure, with the findings only for a referee.

    The review reports problems in an adventure that osrlib accepts. No findings means that osrlib found no problem,
    which isn't a promise that the adventure has none.
    """

    findings: list[ReviewedFinding] | SkipJsonSchema[None] = left_out_when_none()
    """Referee only. The findings in osrlib's order: from the worst severity to the mildest, then in the order of the
    document, at most 100. When the review found more, these are the worst ones, and the counts in `summary` add up to
    the total. Empty when the review found nothing. The response to a `player` key leaves `findings` out, because a
    finding describes parts of the adventure that the players haven't seen."""


def run_review(adventure: Adventure, options: ReviewOptions) -> DocumentReview:
    """Review an adventure with osrlib, and count what it finds.

    The function takes about 25 milliseconds for a large generated adventure, and osrlib's limit on its search keeps
    the search to about two seconds for any document.

    Args:
        adventure: An adventure that passed osrlib's checks, such as the result of
            [`load_adventure`][bxapi.adventures.load_adventure].
        options: The options of the ruleset to review the adventure for.

    Returns:
        The review with its first [`MAX_FINDINGS`][bxapi.reviews.MAX_FINDINGS] findings, in osrlib's order. Its
        summary counts them all.

    Examples:
        ```python
        from bxapi.adventures import builtin_adventures
        from bxapi.reviews import ReviewOptions, run_review

        barrow = builtin_adventures()["builtin-barrow"].adventure
        review = run_review(barrow, ReviewOptions(referee="absent"))
        assert review.findings == []
        assert review.summary.unfinishable == 0
        ```
    """
    ruleset = Ruleset(referee=options.referee, combat_mode=options.combat_mode)
    findings = review_adventure(adventure, load_monsters(), load_equipment(), ruleset)
    severities = Counter(finding.severity for finding in findings)
    return DocumentReview(
        referee=options.referee,
        combat_mode=options.combat_mode,
        summary=ReviewSummary(
            unfinishable=severities[ReviewSeverity.UNFINISHABLE],
            not_checked=severities[ReviewSeverity.NOT_CHECKED],
            never_happens=severities[ReviewSeverity.NEVER_HAPPENS],
            needs_referee=severities[ReviewSeverity.NEEDS_REFEREE],
        ),
        findings=[
            ReviewedFinding(finding=finding, message=format_finding(finding)) for finding in findings[:MAX_FINDINGS]
        ],
    )
