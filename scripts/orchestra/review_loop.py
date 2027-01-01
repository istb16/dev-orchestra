"""Where the code review loop stands after a round, and what it does next.

Pure: every input is read by the caller, so ``status`` and ``review``
cannot disagree about the same report.
"""

from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Sequence

from .review_common import SEVERITIES
from .review_consolidation import unresolved_blocking

#: What "above Low" means for ``review.whole_change_recheck``.
_ABOVE_LOW = ("critical", "high", "medium")


class LoopDecision(NamedTuple):
    """What a round's report calls for."""

    #: The unresolved findings that call for another round.
    wanted: List[Dict[str, Any]]
    #: The next snapshot takes the whole change because the loop asked for it.
    recheck_next: bool
    budget_left: bool
    #: Fix the accepted findings, re-test and stop: nothing to re-review.
    finish: bool


def above_low_severities(blocking: Sequence[str]) -> List[str]:
    """Medium and up, plus whatever ``review.re_review_severities`` blocks on.

    The union keeps a project that made Low blocking blocking on Low.
    """
    wanted = set(_ABOVE_LOW) | set(blocking)
    return [severity for severity in SEVERITIES if severity in wanted]


def decide(
    enabled: bool,
    data: Dict[str, Any],
    blocking_severities: Sequence[str],
    iteration: int,
    max_iterations: int,
) -> LoopDecision:
    """The loop's next step from the consolidated report ``data``.

    Off, another round is taken while blocking findings remain and the
    budget lasts. On, the cut-off is anything above Low; a clean fix-only
    round is followed by one whole-change round, which may be the spare one
    past ``max_iterations``, and a clean whole-change round finishes the
    review. A report whose snapshot says no scope counts as fix-only: one
    more whole-change round rather than one fewer.
    """
    recheck = bool(enabled and data)
    severities = above_low_severities(blocking_severities) if recheck else blocking_severities
    wanted = unresolved_blocking(data, severities)
    budget_left = iteration < max_iterations
    if not recheck or wanted:
        return LoopDecision(wanted=wanted, recheck_next=False, budget_left=budget_left, finish=False)
    if (data.get("snapshot") or {}).get("scope") == "whole":
        return LoopDecision(wanted=wanted, recheck_next=False, budget_left=budget_left, finish=True)
    # The one spare round: a clean fix-only round at the cap still gets its
    # whole-change review.
    spare = iteration <= max_iterations
    return LoopDecision(wanted=wanted, recheck_next=spare, budget_left=spare, finish=False)
