"""The reviewer scorecard in words: the lines ``report metrics`` prints under its figures.

The figures come from ``scorecard``. This module reads nothing; it words what
it is given.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import scorecard as opt_report
from . import workspace as ws

_OPT_LABEL_WIDTH = 22
_OPT_ROW = "  %%-%ds %%s" % _OPT_LABEL_WIDTH


def _usd(value: Optional[float]) -> str:
    # Two places, not the four of ``workspace.fmt_usd``: a per-accepted figure is
    # read as a price, and a fraction of a cent on it is noise to the reader.
    return "-" if value is None else "$%.2f" % value


_SCORECARD_OUTCOMES = ("reported", "accepted", "rejected", "duplicate", "open")

#: Under a stage whose recorded rounds were not all readable. The rounds that
#: were lost are not a random few: they are the early rounds, before the fixes,
#: so no correction is possible and the most that can be said is that the
#: figures lean -- not by how much, and not which way.
_SCORECARD_BIAS = (
    "  Reported and accepted are counted over the rounds whose report could be read; a round\n"
    "  with none is left out of every figure, its cost included. Before 0.11.0 only a workflow's\n"
    "  last round was kept, and the lost rounds reviewed the %s before its findings were fixed,\n"
    "  so what survives is not a sample of the whole: a rejection rate over it is biased, and the\n"
    "  direction of the bias is not known. Per-accepted figures are taken over the readable\n"
    "  rounds only; the unread rounds could move them either way."
)

_SCORECARD_FLOORS = (
    "  Cost totals are floors: a run that reported nothing adds nothing, and one that reported\n"
    "  tokens but no price (Codex) adds no dollars."
)

_SCORECARD_ALONE = (
    "  Found alone is an upper bound on what dropping the reviewer would lose: a duplicate no\n"
    "  candidate link joined is counted as found alone. Its accepted count is split by the last severity\n"
    "  a round gave the finding (a round that gave none leaves it as it was); other is any severity but\n"
    "  critical, high, medium or low, or none at all.\n"
    "  Rates are printed from %d decided findings; below that the counts stand alone."
)

#: Under a stage where some seat ran several models.
_SCORECARD_MODELS = (
    "  A seat that ran several models gets a row per model under it; a finding counts for the model\n"
    "  of the run that first reported it, and ? is a run, or a first-reporting round, with no model\n"
    "  recorded. A ? made only of failed runs that reported nothing gets no row; --json keeps it."
)

_SCORECARD_EFFORT = (
    "Review effort, code and design together: %d accepted over %d of %d recorded round(s); %s billed,"
)

#: Under the figure for both stages together. Added although the per-round
#: figures are not: those divide by a round, which is a different unit of work
#: for a plan and for a diff, and this divides by an accepted finding, which is
#: one defect the owner decided to fix whichever stage found it.
_SCORECARD_TOTAL = (
    "  Added here because both stages count the same thing, a finding the owner accepted; the\n"
    "  per-round figures above are not added, because a round of each is a different unit of\n"
    "  work. Read it beside the two stage figures: the mix of stages moves it, and it is taken\n"
    "  over the readable rounds only."
)


def _scorecard_counts(group: Dict[str, Any], alone: bool) -> str:
    counts = tuple(int(group.get(field) or 0) for field in _SCORECARD_OUTCOMES)
    row = "%d reported: %d accepted, %d rejected, %d duplicate, %d open" % counts
    if alone:
        accepted = int(group.get("alone_accepted") or 0)
        note = "%d accepted" % accepted
        split = group.get("alone_accepted_by_severity") or {}
        # Only the buckets that hold something: an all-zero split adds nothing.
        parts = [
            "%d %s" % (int(split[name]), name) for name in opt_report.SEVERITY_BUCKETS if split.get(name)
        ]
        if accepted and parts:
            note += ": " + ", ".join(parts)
        row += "; %d found alone (%s)" % (int(group.get("alone") or 0), note)
    return row


def _scorecard_spend(group: Dict[str, Any], panel: bool, per_run: bool = False) -> str:
    """Runs and what they cost; the panel says how many of its runs were priced.

    ``per_run`` adds the figures per run, which only a model row prints.
    """
    runs = int(group.get("runs") or 0)
    row = "%d run(s)" % runs
    if group.get("failed_runs"):
        row += " (%d failed)" % int(group["failed_runs"])
    billed = int(group.get("billed_tokens") or 0)
    if not group.get("measured_runs") and not billed:
        return row + ", nothing reported"
    row += ", %s billed" % ws.fmt_int(billed)
    if per_run and group.get("billed_per_run") is not None:
        row += ", %s per run" % ws.fmt_int(int(group["billed_per_run"]))
    priced = int(group.get("priced_runs") or 0)
    if not priced:
        return row + ", no cost reported"
    if panel:
        return row + ", %s over %d of %d run(s)" % (_usd(group.get("cost_usd")), priced, runs)
    row += ", %s over %d priced run(s)" % (_usd(group.get("cost_usd")), priced)
    if per_run and group.get("cost_per_run") is not None:
        row += ", %s per run" % _usd(group["cost_per_run"])
    return row


def _scorecard_per_accepted(group: Dict[str, Any]) -> str:
    per = group.get("billed_per_accepted")
    if per is None:
        return "per accepted withheld under %d accepted" % opt_report.SCORECARD_MIN_DECIDED
    cost = group.get("cost_per_accepted")
    if cost is None:
        # Said, not left out: a reviewer that prices nothing did not find its
        # findings for free, and a missing column reads as if it had.
        return "%s billed per accepted, $ -" % ws.fmt_int(per)
    return "%s billed / %s per accepted" % (ws.fmt_int(per), _usd(cost))


def _scorecard_rates(group: Dict[str, Any]) -> str:
    rate = group.get("rejection_rate")
    if rate is None:
        # Accepted is a part of decided, so under this threshold both are.
        return "rates withheld under %d decided" % opt_report.SCORECARD_MIN_DECIDED
    return "%.0f%% rejected, %s" % (rate * 100, _scorecard_per_accepted(group))


def _scorecard_cost_row(group: Dict[str, Any], panel: bool) -> str:
    """The second line of a scorecard row: what the runs cost, and the rates."""
    return "%s; %s" % (_scorecard_spend(group, panel), _scorecard_rates(group))


def _shown_models(figures: Dict[str, Any]) -> Dict[str, Any]:
    """A reviewer's ``per_model`` as text shows it.

    A ``?`` entry made only of failed runs that reported nothing is left out:
    it says nothing about the models. A ``?`` entry with a run that did not
    fail stays, so its runs and their cost are not dropped. ``--json`` keeps
    both.
    """
    return {
        model: group
        for model, group in (figures.get("per_model") or {}).items()
        if model != "?"
        or int(group.get("reported") or 0)
        or int(group.get("failed_runs") or 0) < int(group.get("runs") or 0)
    }


def _scorecard_model_rows(models: Dict[str, Any]) -> List[str]:
    """A seat's rows per model: its counts, then its spend and rates."""
    lines: List[str] = []
    # Ordered by runs already, as the report writes them.
    for model, group in models.items():
        label = "  " + model
        # A label wider than the column goes on a line of its own, so the figures
        # stay aligned with the rows around them.
        if len(label) > _OPT_LABEL_WIDTH:
            lines.append("  " + label)
            label = ""
        lines.append(_OPT_ROW % (label, _scorecard_counts(group, True)))
        spend = _scorecard_spend(group, False, per_run=True)
        lines.append(_OPT_ROW % ("", "%s; %s" % (spend, _scorecard_rates(group))))
    return lines


def _scorecard_rows(scorecard: Dict[str, Any]) -> List[str]:
    """The scorecard: one block per stage, then both together.

    A stage with no report to read is left out rather than printed as zeroes,
    which would read as a panel that found nothing.
    """
    lines: List[str] = []
    for stage, label, subject in (("code", "code review", "code"), ("design", "design review", "plan")):
        block = scorecard.get(stage) or {}
        read = int(block.get("rounds_read") or 0)
        if not read:
            continue
        recorded = int(block.get("rounds_recorded") or 0)
        unreviewed = int(block.get("rounds_unreviewed") or 0)
        head = "Reviewer scorecard, %s: %d of %d recorded round(s)" % (label, read, recorded)
        head += " had a report to read"
        if unreviewed:
            head += "; %d round(s) no reviewer reviewed" % unreviewed
        lines.extend(["", head + "."])
        model_rows = False
        for name, group in sorted((block.get("reviewers") or {}).items()):
            lines.append(_OPT_ROW % (name, _scorecard_counts(group, True)))
            lines.append(_OPT_ROW % ("", _scorecard_cost_row(group, False)))
            models = _shown_models(group)
            if len(models) > 1:
                model_rows = True
                lines.extend(_scorecard_model_rows(models))
        panel = block.get("panel") or {}
        lines.append(_OPT_ROW % ("panel", _scorecard_counts(panel, False)))
        lines.append(_OPT_ROW % ("", _scorecard_cost_row(panel, True)))
        if recorded - read - unreviewed > 0:
            lines.extend((_SCORECARD_BIAS % subject).splitlines())
        lines.extend(_SCORECARD_FLOORS.splitlines())
        lines.extend((_SCORECARD_ALONE % opt_report.SCORECARD_MIN_DECIDED).splitlines())
        if model_rows:
            lines.extend(_SCORECARD_MODELS.splitlines())
    if not lines:
        return lines
    total = scorecard.get("total") or {}
    priced = int(total.get("priced_runs") or 0)
    cost = "no cost reported"
    if priced:
        cost = "%s over %d priced run(s)" % (_usd(total.get("cost_usd")), priced)
    counts = (
        int(total.get("accepted") or 0),
        int(total.get("rounds_read") or 0),
        int(total.get("rounds_recorded") or 0),
        ws.fmt_int(int(total.get("billed_tokens") or 0)),
    )
    lines.append("")
    lines.append(_SCORECARD_EFFORT % counts)
    lines.append("  %s; %s" % (cost, _scorecard_per_accepted(total)))
    lines.extend(_SCORECARD_TOTAL.splitlines())
    return lines


#: The name other modules call (``metrics``); the body above is the copied one.
rows = _scorecard_rows
