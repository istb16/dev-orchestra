"""What the review rounds cost and what they found, read back from the run logs.

The reporting half of ``optimization``, behind ``optimization report``.
``summarise_rounds`` counts what the level decided over every review round and
what refused rounds saved, ``reviewer_scorecard`` scores each reviewer by what
it was paid and how its findings were triaged, and ``architect_revisions``
prices the plan revisions an architect made, completed and failed alike.
``tier_choices`` counts the model tiers the implementer and review fixer ran on.
``risk_judge_summary`` sets the risk judge's recorded answers beside the rules'.
``units_summary`` counts the work units' runs and the units judge's records.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from . import tier_record
from .config_common import SPECIALIST_KINDS, risk_judge_ran
from .optimization import HIGH_RISK_SLOT, REFUSED, USUAL_SLOT, WHEN_RE_REVIEW, WHEN_RELEVANCE
from .review_common import SEVERITIES
from .review_consolidation import round_key
from .workspace import is_int


def summarise_rounds(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """What the level decided, over every review round in a run log.

    Read from ``.ai/state.json`` rather than from the ledger, because the
    ledger is one workflow and the question is about many: a level's effect is
    a rate, not a number. ``budget reset`` starts a fresh ledger; the event log
    keeps accumulating.

    The saving is reported as an estimate and labelled as one. What a refused
    round *would* have cost is unknowable -- it did not happen -- so the
    figure is the mean of the rounds that did run, in the same repository,
    which is the closest honest stand-in.

    Design rounds are counted under their own keys and nowhere else. A plan has
    no diff to measure and no test result to gate on, so no level decided
    anything for a design round -- its ``optimization`` block, where it has
    one, records only who sat on the panel -- which is why it cannot join the
    figures above. Counting it nowhere at all is what
    shipped, and it hid a real cost from the one command whose job is to say
    what review cost: measured on one workflow, two design rounds and 350,429
    billed tokens sat in ``tokens show`` and appeared in this report as zero.
    ``design_rounds`` counts the rounds that ran, as ``ran`` does for code,
    and ``design_refused`` the ones that were refused before they could --
    counting those nowhere would hide the same cost from the other end.

    A refusal is broken down by what refused it, because the two are not worth
    the same. ``estimated_saving`` prices only the gate's: a round refused for
    the size of its change was always going to be dearer than the mean, so
    charging it the mean understates it, and a figure that understates by an
    unknown amount is worse than one that is explicitly not being claimed. An
    event recorded before ``refused_by`` existed is read as the gate's, which
    is what it was -- nothing else refused a round then.
    """
    rounds = [
        event
        for event in events
        if isinstance(event, dict)
        and event.get("stage") == "review"
        and isinstance(event.get("optimization"), dict)
    ]
    # Only rounds that finished, and matched on what a finished round *is*
    # rather than on a list of the ways one ends badly: ``end`` writes whatever
    # status it is handed and ``clear_stalls`` adds its own, so an exclusion
    # list is a thing to keep in sync with every status ever added. A round that
    # raised or was abandoned after a kill billed nothing, and counting it in
    # the divisor halves the per-round figure of the round that did run.
    design = [
        event
        for event in events
        if isinstance(event, dict) and event.get("stage") == "design_review" and event.get("status") == "ok"
    ]
    design_refused = sum(
        1
        for event in events
        if isinstance(event, dict)
        and event.get("stage") == "design_review"
        and event.get("status") == REFUSED
    )
    code = _tally_code_rounds(rounds)
    spend = code.spend
    design_spend = _tally_design_rounds(design)

    ran = len(rounds) - code.refused
    billed = spend["billed_tokens"]
    per_round = billed // ran if (ran and billed) else None
    ran_rounds = [event for event in rounds if event.get("status") != REFUSED]
    relevance = _relevance_counts(ran_rounds)
    relevance["estimated_saving"] = _relevance_saving(relevance, billed, spend["reviewer_runs"])
    re_review = _relevance_counts(ran_rounds, when=WHEN_RE_REVIEW)
    re_review["estimated_saving"] = _relevance_saving(re_review, billed, spend["reviewer_runs"])
    design_billed = design_spend["billed_tokens"]
    design_relevance = _relevance_counts(design)
    design_relevance["estimated_saving"] = _relevance_saving(
        design_relevance, design_billed, design_spend["reviewer_runs"]
    )
    # Its own number, never averaged with the code figure above: a plan and a
    # diff are not the same unit of work, and a mean of the two sizes neither.
    design_per_round = design_billed // len(design) if (design and design_billed) else None
    return {
        "rounds": len(rounds),
        "ran": ran,
        "refused": code.refused,
        "refused_by": code.refused_by,
        "levels": code.levels,
        "gates": code.gates,
        "escalated": code.escalated,
        "escalation_patterns": code.patterns,
        "always_escalated": bool(rounds) and code.escalated == len(rounds),
        "panel_reduced": code.reduced,
        "conditional": code.conditional,
        # Seats a role relevance rule was asked about, in the rounds that ran.
        # The saving prices each seat left out at the stage's mean billed
        # tokens per reviewer run: an estimate, labelled as the gate's is.
        "relevance": relevance,
        # Seats a re-review round left out or kept for an open finding, priced
        # as ``relevance`` is and counted apart from it.
        "re_review": re_review,
        "design_relevance": design_relevance,
        "rounds_without_a_test_result": code.unrecorded,
        "reviewer_runs": spend["reviewer_runs"],
        "measured_runs": spend["measured_runs"],
        "billed_tokens": billed,
        "billed_per_round": per_round,
        # The gate's refusals alone -- see the docstring for why a round
        # refused for size is left out rather than priced at the mean.
        "estimated_saving": (per_round * code.refused_by.get("gate", 0)) if per_round else 0,
        "design_rounds": len(design),
        "design_refused": design_refused,
        "design_reviewer_runs": design_spend["reviewer_runs"],
        "design_measured_runs": design_spend["measured_runs"],
        "design_billed_tokens": design_billed,
        "design_billed_per_round": design_per_round,
        **_tool_fields(spend, ""),
        **_tool_fields(design_spend, "design_"),
        # Code rounds that ran, split on whether a reviewer was handed
        # surrounding context -- see ``_with_context``.
        "by_context": {name: _finish_context_group(group) for name, group in code.by_context.items()},
        # Runs of one snapshot with and without it -- see ``_pair_rounds``.
        "paired": _pair_rounds(code.measured),
    }


def _tool_fields(spend: Dict[str, Any], prefix: str) -> Dict[str, Any]:
    """The tool-use figures of one stage's ``spend``, each key behind ``prefix``.

    Per *run*, over the runs that reported -- never over ``reviewer_runs``.
    None rather than zero where nothing reported: a panel of CLIs that do not
    count tools has not measured no tool use. Output chars are over the runs
    that reported them: agy counts calls and not their output.
    """
    fields = {
        "tool_reported_runs": spend["tool_reported_runs"],
        "tool_output_reported_runs": spend["tool_output_reported_runs"],
        "tool_uses": spend["tool_uses"],
        "tool_output_chars": spend["tool_output_chars"],
        "tool_uses_per_run": _per_run(spend["tool_uses"], spend["tool_reported_runs"]),
        "tool_output_chars_per_run": _per_run(spend["tool_output_chars"], spend["tool_output_reported_runs"]),
    }
    return {prefix + key: value for key, value in fields.items()}


class _CodeRounds:
    """What ``summarise_rounds`` counts over the code rounds, refused ones included."""

    def __init__(self) -> None:
        self.levels: Dict[str, int] = {}
        self.gates: Dict[str, int] = {}
        self.patterns: Dict[str, int] = {}
        self.refused_by: Dict[str, int] = {}
        self.escalated = 0
        self.reduced = 0
        self.refused = 0
        self.unrecorded = 0
        self.conditional = {"added": 0, "left_out": 0, "declared_rounds": 0}
        #: The seven figures of ``_spend_group``, over the rounds that ran.
        self.spend = _spend_group()
        self.by_context = {"with": _context_group(), "without": _context_group()}
        #: The rounds that ran and recorded a ``measurement`` block.
        self.measured: List[Dict[str, Any]] = []


def _tally_code_rounds(rounds: Sequence[Dict[str, Any]]) -> _CodeRounds:
    code = _CodeRounds()
    for event in rounds:
        plan = event["optimization"]
        _bump(code.levels, str(plan.get("level") or "?"))
        _bump(code.gates, str(plan.get("gate") or "?"))
        if plan.get("escalated"):
            code.escalated += 1
            # Which pattern, not just how many. A dial that is escalated out of
            # existence on every round looks identical in a count to one that
            # never fires, and only the pattern says which -- and whether it is
            # the one to replace.
            for hit in plan.get("high_risk") or []:
                if isinstance(hit, dict) and hit.get("pattern"):
                    _bump(code.patterns, str(hit["pattern"]))
        if plan.get("reviewer_limit") is not None:
            code.reduced += 1
        if not str(plan.get("test_status") or ""):
            code.unrecorded += 1
        # Refused rounds too: the decision was made and recorded either way.
        # An event from before conditional reviewers carries neither key. A
        # role relevance record is counted under `relevance` instead, and a
        # re-review record under `re_review`.
        for record in plan.get("conditional") or []:
            if isinstance(record, dict) and record.get("when") not in (WHEN_RELEVANCE, WHEN_RE_REVIEW):
                code.conditional["added" if record.get("runs") else "left_out"] += 1
        if plan.get("declared"):
            code.conditional["declared_rounds"] += 1
        if event.get("status") == REFUSED:
            code.refused += 1
            _bump(code.refused_by, str(event.get("refused_by") or "gate"))
            continue
        figures = _spend_figures(event)
        _add_figures(code.spend, figures)
        _add_to_context_group(code.by_context["with" if _with_context(event) else "without"], event, figures)
        if isinstance(event.get("measurement"), dict):
            code.measured.append(event)
    return code


def _tally_design_rounds(design: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """The seven figures of ``_spend_group``, over the design rounds that ran."""
    spend = _spend_group()
    for event in design:
        _add_figures(spend, _spend_figures(event))
    return spend


#: What ``inputs_differ`` calls each prompt input, where the key is not a name.
_INPUT_NAMES = {"context_sha256": "context"}

PAIRED_NOTE = "small-sample observation over pairs of runs on one snapshot, not a statistical result"


def _pair_rounds(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Code rounds run twice on one snapshot, with and without surrounding context.

    Only rounds run with ``review run --surrounding``, which record the whole
    snapshot identity; the side is the flag's value, never whether context
    was adopted. The latest run of each side makes the pair. A pair is listed
    whatever it holds, and counted toward the totals only when everything but
    the context was held equal: the panel, a delivered review from every run,
    the other prompt inputs -- and when the context side adopted anything.
    """
    sides: Dict[Tuple[Any, ...], Dict[str, Dict[str, Any]]] = {}
    for event in events:
        side = _pair_side(event)
        if side is None:
            continue
        slot = sides.setdefault(_pair_key(event), {})
        if side not in slot or str(event.get("at") or "") >= str(slot[side].get("at") or ""):
            slot[side] = event
    pairs = []
    totals = {"with": _spend_group(), "without": _spend_group()}
    for key, slot in sides.items():
        if "with" not in slot or "without" not in slot:
            continue
        pair = _pair(key, slot["with"], slot["without"])
        pairs.append(pair)
        if pair["counted"]:
            for name in ("with", "without"):
                for field in totals[name]:
                    totals[name][field] += pair[name][field]
    pairs.sort(key=lambda pair: str(pair["with"].get("at") or ""))
    finished = {name: _finish_pair_group(group) for name, group in totals.items()}
    return {
        "pairs": pairs,
        "pairs_total": sum(1 for pair in pairs if pair["counted"]),
        "pairs_listed": len(pairs),
        "with": finished["with"],
        "without": finished["without"],
        "delta": _pair_delta(finished["with"], finished["without"]),
        "note": PAIRED_NOTE,
    }


def _pair_key(event: Dict[str, Any]) -> Tuple[Any, ...]:
    """The workflow directory and the frozen snapshot -- never the budget epoch."""
    block = event["measurement"]
    return (
        str(block.get("workflow") or ""),
        str(block.get("snapshot") or ""),
        str(block.get("tree") or ""),
        block.get("head"),
        block.get("base"),
    )


def _pair_side(event: Dict[str, Any]) -> Optional[str]:
    mode = event["measurement"].get("surrounding")
    return {"none": "without", "enclosing": "with"}.get(str(mode or ""))


def _panel(event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Who reviewed, and in what role: the role changes the prompt a reviewer gets."""
    return [
        {
            "id": run.get("id"),
            "provider": run.get("provider"),
            "model": run.get("model"),
            "role": run.get("role"),
        }
        for run in event.get("reviewers") or []
        if isinstance(run, dict)
    ]


def _undelivered(event: Dict[str, Any], side: str) -> List[Dict[str, Any]]:
    """The runs of one side that did not deliver a review."""
    return [
        {"side": side, "id": run.get("id"), "status": run.get("status")}
        for run in event.get("reviewers") or []
        if isinstance(run, dict) and run.get("status") != "ok"
    ]


def _inputs_differ(with_event: Dict[str, Any], without_event: Dict[str, Any]) -> List[str]:
    """The prompt inputs the two runs did not share, by name.

    A run that recorded none differs in every one the other recorded, and in
    ``inputs`` itself when neither did: nothing says they were equal.
    """
    ours = with_event["measurement"].get("inputs")
    theirs = without_event["measurement"].get("inputs")
    if not isinstance(ours, dict) or not isinstance(theirs, dict):
        return ["inputs"]
    keys = list(ours) + [key for key in theirs if key not in ours]
    return [_INPUT_NAMES.get(str(key), str(key)) for key in keys if ours.get(key) != theirs.get(key)]


def _pair(key: Tuple[Any, ...], with_event: Dict[str, Any], without_event: Dict[str, Any]) -> Dict[str, Any]:
    panel, without_panel = _panel(with_event), _panel(without_event)

    def members(entries: List[Dict[str, Any]]) -> set:
        return {(entry["id"], entry["provider"], entry["model"], entry["role"]) for entry in entries}

    same_panel = members(panel) == members(without_panel)
    undelivered = _undelivered(with_event, "with") + _undelivered(without_event, "without")
    inputs_differ = _inputs_differ(with_event, without_event)
    nothing_adopted = not _with_context(with_event)
    adopted, trimmed = _round_context_chars(with_event)
    context_chars = 0
    for run in with_event.get("reviewers") or []:
        record = run.get("surrounding") if isinstance(run, dict) else None
        if isinstance(record, dict):
            context_chars = max(context_chars, _int(record.get("context_chars")))
    sides = {"with": _pair_side_figures(with_event), "without": _pair_side_figures(without_event)}
    return {
        "workflow": key[0],
        "epoch": {
            "with": with_event["measurement"].get("epoch"),
            "without": without_event["measurement"].get("epoch"),
        },
        "snapshot": key[1],
        "tree": key[2],
        "same_panel": same_panel,
        "delivered": not undelivered,
        "same_inputs": not inputs_differ,
        "nothing_adopted": nothing_adopted,
        "counted": same_panel and not undelivered and not inputs_differ and not nothing_adopted,
        "panel": panel,
        "without_panel": None if same_panel else without_panel,
        "undelivered": undelivered,
        "inputs_differ": inputs_differ,
        "change_chars": _round_change_chars(with_event),
        "adopted_chars": adopted,
        "context_chars": context_chars,
        "trimmed_chars": trimmed,
        "with": sides["with"],
        "without": sides["without"],
        "delta": _pair_delta(sides["with"], sides["without"]),
    }


def _spend_group() -> Dict[str, int]:
    keys = (
        "reviewer_runs measured_runs billed_tokens tool_reported_runs tool_output_reported_runs "
        "tool_uses tool_output_chars"
    )
    return dict.fromkeys(keys.split(), 0)


def _spend_figures(event: Dict[str, Any]) -> Dict[str, int]:
    """One round's reviewer spend and tool activity, keyed as ``_spend_group``."""
    runs, reported, billed = _reviewer_spend(event)
    said, called, printed, printed_runs = _reviewer_tools(event)
    return {
        "reviewer_runs": runs,
        "measured_runs": reported,
        "billed_tokens": billed,
        "tool_reported_runs": said,
        "tool_output_reported_runs": printed_runs,
        "tool_uses": called,
        "tool_output_chars": printed,
    }


def _add_figures(group: Dict[str, int], figures: Dict[str, int]) -> None:
    for field, value in figures.items():
        group[field] += value


def _finish_pair_group(group: Dict[str, int]) -> Dict[str, Any]:
    finished: Dict[str, Any] = dict(group)
    finished["billed_per_run"] = _per_run(group["billed_tokens"], group["measured_runs"])
    finished["tool_uses_per_run"] = _per_run(group["tool_uses"], group["tool_reported_runs"])
    finished["tool_output_chars_per_run"] = _per_run(
        group["tool_output_chars"], group["tool_output_reported_runs"]
    )
    return finished


def _pair_side_figures(event: Dict[str, Any]) -> Dict[str, Any]:
    return dict(_finish_pair_group(_spend_figures(event)), at=event.get("at"))


def _pair_delta(with_side: Dict[str, Any], without_side: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """With minus without, per run; None where either side has nothing to divide."""
    delta: Dict[str, Optional[float]] = {}
    for field in ("billed_per_run", "tool_uses_per_run", "tool_output_chars_per_run"):
        ours, theirs = with_side.get(field), without_side.get(field)
        delta[field] = None if ours is None or theirs is None else round(ours - theirs, 1)
    return delta


def _with_context(event: Dict[str, Any]) -> bool:
    """Whether a round handed any reviewer surrounding context.

    Read off the round's own summary, and off the reviewer entries for a
    round without one. A round that adopted nothing -- the body went over as
    a file, the budget was spent -- showed no context and is not a round
    with it, whatever the setting said.
    """
    block = event.get("surrounding")
    if isinstance(block, dict):
        return _int(block.get("adopted_chars")) > 0
    return any(
        _int((run.get("surrounding") or {}).get("adopted_chars")) > 0
        for run in event.get("reviewers") or []
        if isinstance(run, dict) and isinstance(run.get("surrounding"), dict)
    )


def _round_change_chars(event: Dict[str, Any]) -> Optional[int]:
    """The size of the diff a code round reviewed, or None where unrecorded.

    Every reviewer of a code round is handed the same diff, so the first
    entry that recorded a size answers for the round.
    """
    for run in event.get("reviewers") or []:
        if not isinstance(run, dict):
            continue
        chars = run.get("change_chars")
        if is_int(chars) and chars > 0:
            return chars
    return None


def _round_context_chars(event: Dict[str, Any]) -> Tuple[int, int]:
    """Adopted and left-out context chars of one round, counted once per round."""
    block = event.get("surrounding")
    if isinstance(block, dict):
        return _int(block.get("adopted_chars")), _int(block.get("trimmed_chars"))
    adopted = trimmed = 0
    for run in event.get("reviewers") or []:
        record = run.get("surrounding") if isinstance(run, dict) else None
        if isinstance(record, dict):
            adopted = max(adopted, _int(record.get("adopted_chars")))
            trimmed = max(trimmed, _int(record.get("trimmed_chars")))
    return adopted, trimmed


def _int(value: Any) -> int:
    return value if is_int(value) else 0


def _context_group() -> Dict[str, int]:
    keys = (
        "rounds reviewer_runs measured_runs billed_tokens tool_reported_runs tool_output_reported_runs "
        "tool_uses tool_output_chars sized_rounds change_chars sized_billed_tokens billed_run_change_chars "
        "sized_tool_output_chars output_run_change_chars sized_billed_runs sized_output_runs "
        "adopted_chars trimmed_chars"
    )
    return dict.fromkeys(keys.split(), 0)


def _add_to_context_group(group: Dict[str, int], event: Dict[str, Any], figures: Dict[str, int]) -> None:
    """Add one round to a group, weighting its size by the runs that reported.

    The raw totals move with the size of each change and with the number of
    reviewers in the panel, and a reduced panel is an ordinary thing for a
    small change to get. Dividing by "size times reporting runs" instead
    gives what one run spent per 1k chars of change, which neither moves.
    Only rounds that recorded their size count toward the normalised
    figures, numerator and denominator alike. Output chars are weighted by
    the runs that reported output, not every run that reported tools.
    """
    reported, printed_runs = figures["measured_runs"], figures["tool_output_reported_runs"]
    group["rounds"] += 1
    _add_figures(group, figures)
    adopted, trimmed = _round_context_chars(event)
    group["adopted_chars"] += adopted
    group["trimmed_chars"] += trimmed
    size = _round_change_chars(event)
    if size is None:
        return
    group["sized_rounds"] += 1
    group["change_chars"] += size
    group["sized_billed_tokens"] += figures["billed_tokens"]
    group["billed_run_change_chars"] += size * reported
    group["sized_billed_runs"] += reported
    group["sized_tool_output_chars"] += figures["tool_output_chars"]
    group["output_run_change_chars"] += size * printed_runs
    group["sized_output_runs"] += printed_runs


def _finish_context_group(group: Dict[str, int]) -> Dict[str, Any]:
    finished: Dict[str, Any] = dict(group)
    rounds, billed = group["rounds"], group["billed_tokens"]
    finished["billed_per_round"] = billed // rounds if (rounds and billed) else None
    finished["tool_uses_per_run"] = _per_run(group["tool_uses"], group["tool_reported_runs"])
    finished["tool_output_chars_per_run"] = _per_run(
        group["tool_output_chars"], group["tool_output_reported_runs"]
    )
    finished["billed_per_run_per_1k_change_chars"] = _per_1k(
        group["sized_billed_tokens"], group["billed_run_change_chars"]
    )
    finished["tool_output_chars_per_run_per_1k_change_chars"] = _per_1k(
        group["sized_tool_output_chars"], group["output_run_change_chars"]
    )
    return finished


def _per_1k(total: int, weighted_chars: int) -> Optional[float]:
    """``total`` per 1,000 run-weighted chars of change, or None with nothing to divide by."""
    if not weighted_chars:
        return None
    return round(total / (weighted_chars / 1000.0), 1)


def _per_run(total: int, runs: int) -> Optional[float]:
    """A per-run average, or None when nobody reported one to average."""
    if not runs:
        return None
    return round(total / float(runs), 1)


def _reviewer_tools(event: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """One round's reported tool activity: runs that said, calls, output
    chars, and runs that said how much output.

    The first figure is the denominator of calls, and it is not
    ``reviewer_runs``. Codex reports no tool activity at all, so dividing a
    Claude reviewer's tool calls by a mixed panel halves the figure for no
    reason but the panel's composition -- and the comparison this exists for
    would then move whenever a reviewer is added or dropped. The last is the
    denominator of output chars, for the same reason: agy counts calls but
    not their output.

    An ``int`` is a report, zero included: a reviewer that opened nothing is
    the result this measurement is looking for.
    """
    reported = uses = chars = printed_runs = 0
    for run in event.get("reviewers") or []:
        if not isinstance(run, dict):
            continue
        usage = run.get("usage") or {}
        called = usage.get("tool_uses")
        if not is_int(called):
            continue
        reported += 1
        uses += called
        output = usage.get("tool_output_chars")
        if is_int(output):
            chars += output
            printed_runs += 1
    return reported, uses, chars, printed_runs


def _reviewer_spend(event: Dict[str, Any]) -> Tuple[int, int, int]:
    """One round's reviewer runs, how many reported usage, and what they billed.

    A run that reported nothing still ran, so it is counted and contributes
    nothing to the total -- which is why the two counts are reported side by
    side and the billed figure is a floor.
    """
    runs = reported = billed = 0
    for run in event.get("reviewers") or []:
        if not isinstance(run, dict):
            continue
        runs += 1
        spent = (run.get("usage") or {}).get("billed_tokens")
        if spent:
            reported += 1
            billed += int(spent)
    return runs, reported, billed


def _bump(counter: Dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _relevance_counts(events: Sequence[Dict[str, Any]], when: str = WHEN_RELEVANCE) -> Dict[str, Any]:
    """What the role relevance rules decided over ``events``, from their ``when`` records.

    ``when`` is ``relevance`` by default; ``re-review`` counts what the
    re-review cut decided instead, in the same shape.

    ``left_out_by_level`` is by the level the round's ``optimization`` block
    records -- the level in force on a code round, the configured one on a
    design round -- so it shows how much of the saving came from ``quality``
    rounds, where a wrong skip would cost most. An event from before the
    rules carries no such record, and adds nothing.
    """
    counts: Dict[str, Any] = {"judged": 0, "added": 0, "left_out": 0, "left_out_by_level": {}}
    for event in events:
        plan = event.get("optimization")
        if not isinstance(plan, dict):
            continue
        level = str(plan.get("level") or "?")
        for record in plan.get("conditional") or []:
            if not isinstance(record, dict) or record.get("when") != when:
                continue
            counts["judged"] += 1
            if record.get("runs"):
                counts["added"] += 1
            else:
                counts["left_out"] += 1
                _bump(counts["left_out_by_level"], level)
    return counts


def _relevance_saving(counts: Dict[str, Any], billed: int, runs: int) -> int:
    """Each seat left out, at the stage's mean billed tokens per reviewer run; 0 with no mean."""
    if not (billed and runs):
        return 0
    return int(counts["left_out"]) * (billed // runs)


#: The ``by_tier`` key of a run on the role's own model, which has no tier name.
OWN_MODEL = "own_model"


def tier_choices(per_workflow_events: Sequence[Sequence[Dict[str, Any]]]) -> Dict[str, Any]:
    """Which tier the implementer and review fixer ran on, who chose it, and how it went.

    ``per_workflow_events`` is each workflow's run log. Only the end events
    that recorded a ``tier_choice`` are counted: a run with no ``light`` tier
    configured, or from before the CLI chose tiers, records none and adds
    nothing. Per stage:

    * ``runs``, then ``by_source`` (``auto``, ``explicit``, ``off``) and
      ``by_tier`` (the tier name, or ``own_model``);
    * ``light_failed``: runs on ``light`` that did not end ``ok``, or ended
      ``ok`` without answering (``tier_record.light_failed``, the predicate
      the retry is decided by);
    * ``retried_on_role_model``: runs the CLI sent to the role's own model
      because the last light run of the stage had failed, counted on the
      choice's ``cause``, never on its display ``reason``.
    """
    stages: Dict[str, Dict[str, Any]] = {}
    for stage in tier_record.ROLES:
        stages[stage] = {
            "runs": 0,
            "by_source": dict.fromkeys(
                (tier_record.SOURCE_AUTO, tier_record.SOURCE_EXPLICIT, tier_record.SOURCE_OFF), 0
            ),
            "by_tier": {},
            "light_failed": 0,
            "retried_on_role_model": 0,
        }
    for events in per_workflow_events:
        for event in events:
            if not isinstance(event, dict) or event.get("stage") not in stages:
                continue
            choice = event.get("tier_choice")
            if not isinstance(choice, dict):
                continue
            group = stages[str(event["stage"])]
            group["runs"] += 1
            _bump(group["by_source"], str(choice.get("source") or "?"))
            tier = event.get("tier") or choice.get("tier")
            _bump(group["by_tier"], str(tier) if tier else OWN_MODEL)
            if tier_record.light_failed(dict(event, tier=tier)):
                group["light_failed"] += 1
            retried = choice.get("cause") == tier_record.CAUSE_RETRY
            if retried and choice.get("source") == tier_record.SOURCE_AUTO:
                group["retried_on_role_model"] += 1
    return stages


#: The reviewer kinds a risk judge record answers for, in the order they print.
#: The list the judge is asked by, from the role vocabulary rather than from
#: ``risk_judge``, which runs the judge: this module reads records and decides nothing.
JUDGED_KINDS = SPECIALIST_KINDS

#: The severities the per-workflow figures count, when accepted.
_SERIOUS = ("critical", "high")

_AGREEMENT = ("both", "rules_only", "judge_only", "neither")


def _agreement_group() -> Dict[str, Any]:
    group: Dict[str, Any] = dict.fromkeys(_AGREEMENT, 0)
    return group


def _add_agreement(group: Dict[str, Any], judge: bool, rules: bool) -> None:
    if judge and rules:
        group["both"] += 1
    elif rules:
        group["rules_only"] += 1
    elif judge:
        group["judge_only"] += 1
    else:
        group["neither"] += 1


def _judge_record(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    record = event.get("risk_judge")
    return record if isinstance(record, dict) else None


def _judge_records(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One record per ``round_id``, in the order the rounds ran.

    A re-run of a judged round records ``skipped`` beside the record of the run
    that judged it, and a round the judge did not run for (``budget_spent``,
    ``refused``, ...) is judged on its re-run. So the round's record is its
    first one the judge ran for (``risk_judge_ran``, as the judge decides),
    else its first one that is not ``skipped``, else its first one. An event
    with no ``round_id`` is a round of its own.
    """
    chosen: Dict[Any, Dict[str, Any]] = {}
    for position, event in enumerate(events):
        record = _judge_record(event)
        if record is None:
            continue
        key: Any = str(event.get("round_id") or "") or ("position", position)
        held = chosen.get(key)
        if held is None or _record_rank(record) > _record_rank(held):
            chosen[key] = record
    return list(chosen.values())


def _record_rank(record: Dict[str, Any]) -> int:
    """2 for a record the judge ran for, 1 for another one not ``skipped``, 0 for ``skipped``."""
    if risk_judge_ran(record):
        return 2
    return 0 if record.get("status") == "skipped" else 1


def _round_high_risk(events: Sequence[Dict[str, Any]]) -> Optional[Tuple[bool, bool]]:
    """``(rules, judge)`` high-risk of a round the judge answered for; None when it did not."""
    for record in _judge_records(events):
        if record.get("status") != "ok":
            continue
        high = record.get("high_risk") or {}
        return bool(high.get("rules")), bool(high.get("judge"))
    return None


def _judge_workflow(item: Dict[str, Any], records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """One workflow's high-risk rounds and accepted critical/high findings, rules beside judge.

    A finding is counted in the round that first reported it, and only when
    the judge answered for that round: elsewhere there is no judge answer to
    set it beside. Its triage is the last explicit one over the workflow.
    """
    events = [event for event in item.get("events") or [] if isinstance(event, dict)]
    rounds = [entry for entry in item.get("rounds") or [] if isinstance(entry, dict)]
    read = [group for group in _match_rounds(events, rounds) if group["round"] is not None]
    read.sort(key=lambda group: group["order"])
    answered = [record for record in records if record.get("status") == "ok"]
    entry: Dict[str, Any] = {
        "workflow": str(item.get("workflow") or ""),
        "rounds_judged": len(answered),
        "rules_high_risk_rounds": sum(
            1 for record in answered if (record.get("high_risk") or {}).get("rules")
        ),
        "judge_high_risk_rounds": sum(
            1 for record in answered if (record.get("high_risk") or {}).get("judge")
        ),
        "accepted_critical_high": 0,
        "on_rules_high_risk": 0,
        "on_judge_high_risk": 0,
    }
    high_risk = [_round_high_risk(group["events"]) for group in read]
    for finding in _unique_findings(read):
        if finding.get("triage") != "accepted" or finding.get("severity") not in _SERIOUS:
            continue
        flags = high_risk[finding["first"]]
        if flags is None:
            continue
        entry["accepted_critical_high"] += 1
        entry["on_rules_high_risk"] += int(flags[0])
        entry["on_judge_high_risk"] += int(flags[1])
    return entry


def risk_judge_summary(inputs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Where the risk judge and the rules agreed, over every code round it recorded.

    ``inputs`` is what ``reviewer_scorecard`` takes; only the code entries are
    read. Each round counts once, by ``round_id`` -- see ``_judge_records``.

    * ``rounds`` and ``statuses``: every record, whatever became of the run;
    * ``high_risk`` and ``kinds``: only the rounds the judge answered for
      (``ok``). Each kind's ``both``, ``rules_only``, ``judge_only`` and
      ``neither`` count the rounds the rules decided; ``no_rule`` counts the
      ones they did not (``rules: null``), split by ``basis`` in
      ``no_rule_by_basis``. ``high_risk`` adds ``declared``;
    * ``risk``: the judge's answers;
    * ``usage``: the judge's runs, billed tokens and seconds;
    * ``workflows``: per workflow with a record, see ``_judge_workflow``.
    """
    kinds: Dict[str, Dict[str, Any]] = {}
    for kind in JUDGED_KINDS:
        kinds[kind] = _agreement_group()
        kinds[kind].update(no_rule=0, no_rule_by_basis={})
    high_risk = _agreement_group()
    high_risk["declared"] = 0
    statuses: Dict[str, int] = {}
    risk: Dict[str, int] = {}
    usage = {"runs": 0, "measured_runs": 0, "billed_tokens": 0, "seconds": 0.0}
    workflows: List[Dict[str, Any]] = []
    total = 0
    for item in inputs:
        if item.get("stage", "code") != "code":
            continue
        events = [event for event in item.get("events") or [] if isinstance(event, dict)]
        records = _judge_records(events)
        if not records:
            continue
        total += len(records)
        workflows.append(_judge_workflow(item, records))
        for record in records:
            status = str(record.get("status") or "?")
            _bump(statuses, status)
            # A run that raised has neither, but its attempt was spent.
            if (
                record.get("attempted") is True
                or record.get("duration") is not None
                or record.get("usage") is not None
            ):
                usage["runs"] += 1
                usage["seconds"] += float(record.get("duration") or 0.0)
            spent = record.get("usage")
            if isinstance(spent, dict):
                usage["measured_runs"] += int(bool(spent.get("measured")))
                usage["billed_tokens"] += _int(spent.get("billed_tokens"))
            if status != "ok":
                continue
            _bump(risk, str(record.get("risk") or "?"))
            high = record.get("high_risk") or {}
            _add_agreement(high_risk, bool(high.get("judge")), bool(high.get("rules")))
            high_risk["declared"] += int(bool(high.get("declared")))
            for kind in JUDGED_KINDS:
                block = (record.get("kinds") or {}).get(kind) or {}
                if block.get("judge") is None:
                    continue
                group = kinds[kind]
                if block.get("rules") is None:
                    group["no_rule"] += 1
                    _bump(group["no_rule_by_basis"], str(block.get("basis") or "none"))
                    continue
                _add_agreement(group, bool(block["judge"]), bool(block["rules"]))
    usage["seconds"] = round(usage["seconds"], 2)
    return {
        "rounds": total,
        "statuses": statuses,
        "risk": risk,
        "high_risk": high_risk,
        "kinds": kinds,
        "usage": usage,
        "workflows": workflows,
    }


#: Where a unit's implementer run ran, from its end event's ``in_place``; ``unknown``
#: for an event from before the key was recorded.
UNIT_RUN_PLACES = ("parallel", "in_place", "unknown")


def _unit_run_place(event: Dict[str, Any]) -> str:
    in_place = event.get("in_place")
    if in_place is True:
        return "in_place"
    if in_place is False:
        return "parallel"
    return "unknown"


def _units_judge_records(value: Any) -> List[Dict[str, Any]]:
    """The records kept in ``state["units_judge"]``; anything else reads as none."""
    if not isinstance(value, list):
        return []
    return [record for record in value if isinstance(record, dict)]


def units_summary(inputs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Work units and the units judge, over every workflow; ``{}`` when nothing was recorded.

    Each input is ``{"workflow", "events", "units_judge"}``: the workflow's run
    log and its ``state["units_judge"]`` records. The judge is read from those
    records only, never from the ledger's ``units_judge`` end events, which
    describe the same runs: reading both would count each run twice.

    * ``workflows`` and ``split``: the workflows with an implementer run, and
      those of them where one of the runs was a unit's;
    * ``unit_runs``: the units' implementer runs by ``UNIT_RUN_PLACES``;
    * ``conflicts``: ``units merge`` stopping on a conflict;
    * ``judge``: the records by status, answer and outcome, how many were
      used and restored, the architect's split beside the judge's answer for
      the ones it answered (``ok``), and usage.
    """
    places: Dict[str, int] = dict.fromkeys(UNIT_RUN_PLACES, 0)
    with_runs = 0
    split = 0
    conflicts = 0
    records: List[Dict[str, Any]] = []
    for item in inputs:
        events = [event for event in item.get("events") or [] if isinstance(event, dict)]
        runs = [
            event for event in events if event.get("stage") == "implementer" and tier_record.is_run_end(event)
        ]
        unit_runs = [event for event in runs if event.get("unit")]
        with_runs += int(bool(runs))
        split += int(bool(unit_runs))
        for event in unit_runs:
            places[_unit_run_place(event)] += 1
        conflicts += sum(
            1 for event in events if event.get("stage") == "units" and event.get("status") == "conflicted"
        )
        records.extend(_units_judge_records(item.get("units_judge")))
    if not (sum(places.values()) or conflicts or records):
        return {}
    return {
        "workflows": with_runs,
        "split": split,
        "unit_runs": places,
        "conflicts": conflicts,
        "judge": _units_judge_figures(records),
    }


def _units_judge_figures(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    statuses: Dict[str, int] = {}
    answers: Dict[str, int] = {}
    outcomes: Dict[str, int] = {}
    transitions: Dict[str, int] = {}
    used = 0
    restored = 0
    usage = {"runs": 0, "measured_runs": 0, "billed_tokens": 0, "seconds": 0.0}
    for record in records:
        status = str(record.get("status") or "?")
        _bump(statuses, status)
        if record.get("outcome"):
            _bump(outcomes, str(record["outcome"]))
        used += int(record.get("used") is True)
        restored += int(record.get("restored") is True)
        # As the risk judge's: a run that raised has neither, but its attempt was spent.
        if (
            record.get("attempted") is True
            or record.get("duration") is not None
            or record.get("usage") is not None
        ):
            usage["runs"] += 1
            usage["seconds"] += float(_money(record.get("duration")) or 0.0)
        spent = record.get("usage")
        if isinstance(spent, dict):
            usage["measured_runs"] += int(bool(spent.get("measured")))
            usage["billed_tokens"] += _int(spent.get("billed_tokens"))
        if status != "ok":
            continue
        answer = str(record.get("answer") or "?")
        _bump(answers, answer)
        architect = record.get("architect")
        before = str((architect.get("split") if isinstance(architect, dict) else None) or "?")
        _bump(transitions, "%s->%s" % (before, answer))
    usage["seconds"] = round(usage["seconds"], 2)
    return {
        "records": len(records),
        "statuses": statuses,
        "answers": answers,
        "outcomes": outcomes,
        "used": used,
        "restored": restored,
        "transitions": transitions,
        "usage": usage,
    }


#: Below this many decided findings no rate is printed, and below this many
#: accepted ones no per-accepted figure. Under ten, one finding moves a rate by
#: ten points or more, and that is noise, not a measurement. The counts are
#: always printed; only the division is withheld.
SCORECARD_MIN_DECIDED = 10

#: A reviewer run that returned a review, whole or in part. Anything else is a
#: run that was paid for, or at least attempted, and produced nothing to triage.
_REVIEWED = ("ok", "partial")

#: A triage value ``consolidate_findings`` never writes as its default, so a
#: record holding one is a decision even in a report from before decisions
#: were stamped with ``triage_set_at``.
_EXPLICIT_TRIAGE = ("accepted", "rejected", "duplicate", "needs-investigation")

_SCORE_SPEND = ("runs", "failed_runs", "measured_runs", "priced_runs", "billed_tokens", "cost_usd")
_SCORE_FINDINGS = ("reported", "accepted", "rejected", "duplicate", "open")
_SCORE_ROUNDS = ("rounds_recorded", "rounds_read", "rounds_unreviewed", "rerun_rounds")
#: The model slots a seat's figures are split by, in the order they print.
_SLOTS = (USUAL_SLOT, HIGH_RISK_SLOT)
#: The buckets a found-alone, accepted count is split by, in the order they print.
SEVERITY_BUCKETS = (*SEVERITIES, "other")


def _severity_bucket(value: Any) -> str:
    """A finding's severity bucket; anything not one of ``SEVERITIES``, or none, is ``other``."""
    bucket = str(value or "").strip().lower()
    return bucket if bucket in SEVERITIES else "other"


def reviewer_scorecard(inputs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """What each reviewer found, what the owner kept of it, and what it cost.

    ``inputs`` is one entry per workflow and stage: ``stage`` (``code`` or
    ``design``), ``events`` (that stage's finished events) and ``rounds``
    (``review.recorded_rounds``). Cost and runs come from the events, findings
    and triage from the rounds' reports, and the two are matched round by
    round -- see ``_match_rounds``. A round with events and no report to read
    is a hole, and its cost is left out with its findings: a per-accepted
    figure has to divide what one set of rounds cost by what the same set
    found.

    Findings are counted once per workflow and stage, by ``key``: a finding
    nobody fixed comes back in every later round, carrying its triage, and
    counting it per round would make the most persistent finding the most
    accepted one.

    Each reviewer and slot splits ``alone_accepted`` by the finding's last
    severity in ``alone_accepted_by_severity``, and each slot carries the same
    figures per model in ``per_model``: a run counts for its own model, and a
    finding for the model of the run that first reported it -- ``?`` when that
    round has no run of the reporter or the run recorded no model.
    """
    stages: Dict[str, Dict[str, Any]] = {}
    for stage in ("code", "design"):
        stages[stage] = dict.fromkeys(_SCORE_ROUNDS, 0)
        stages[stage].update(workflows_read=0, reviewers={}, panel=_score_group(), findings=0)
    for item in inputs:
        stage = stages["design" if item.get("stage") == "design" else "code"]
        events = [
            event
            for event in item.get("events") or []
            if isinstance(event, dict) and event.get("status") == "ok"
        ]
        rounds = [entry for entry in item.get("rounds") or [] if isinstance(entry, dict)]
        groups = _match_rounds(events, rounds)
        read = [group for group in groups if group["round"] is not None]
        read.sort(key=lambda group: group["order"])
        counted = [group for group in groups if group["round"] is not None or group["unreviewed"]]
        stage["rounds_recorded"] += len(groups)
        stage["rounds_read"] += len(read)
        stage["rounds_unreviewed"] += sum(1 for group in groups if group["unreviewed"])
        # Among the rounds whose cost is in: the note that goes with it says
        # both runs of the pair were paid for, which is not so of a hole.
        stage["rerun_rounds"] += sum(1 for group in counted if group["rerun"])
        if read:
            stage["workflows_read"] += 1
        for group in counted:
            for event in group["events"]:
                _add_spend(stage, event)
        _add_left_out(stage, sorted(counted, key=lambda group: group["order"]))
        for finding in _unique_findings(read):
            _score_finding(stage, finding)
    for stage in stages.values():
        stage["findings"] = stage["panel"]["reported"]
        stage["reviewers"] = {name: _finish_score(group, True) for name, group in stage["reviewers"].items()}
        stage["panel"] = _finish_score(stage["panel"], False)
    total = _score_group()
    for field in _SCORE_SPEND + _SCORE_FINDINGS:
        total[field] = stages["code"]["panel"][field] + stages["design"]["panel"][field]
    total = _finish_score(total, False)
    for field in _SCORE_ROUNDS:
        total[field] = stages["code"][field] + stages["design"][field]
    return {"code": stages["code"], "design": stages["design"], "total": total}


def _round_key_of_event(event: Dict[str, Any]) -> Tuple[Any, ...]:
    """The round an event paid for, as far as the event can say.

    ``("sha", sha12, round_id)`` when its reviewer entries agree on one
    snapshot stamp, ``("iteration", n)`` when they carry none or disagree. A
    re-run with ``--only`` and both runs of a ``--surrounding`` pair share the
    key, and are one round.
    """
    runs = [run for run in event.get("reviewers") or [] if isinstance(run, dict)]
    stamps = {str(run.get("snapshot") or "") for run in runs} - {"", "unknown"}
    if len(stamps) == 1:
        return ("sha", stamps.pop(), str(event.get("round_id") or ""))
    return ("iteration", _int(event.get("iteration")))


def _match_rounds(events: Sequence[Dict[str, Any]], rounds: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per round the events paid for, with the report it matched.

    In order of certainty, and no report is matched twice:

    1. an event with a round id matches the report of exactly that round;
    2. one without (recorded before events carried it) matches the report of
       its sha, only when there is exactly one. Two reports of one sha are two
       rounds of the same content, and taking the newer would pin the old
       round's cost on the new round's findings -- so it is a hole instead;
    3. one with no snapshot stamp at all matches the live report, when their
       iterations agree and nothing more certain has taken it.

    A round where no reviewer returned a review is not a hole, and is not read
    even when a report matched it: whatever that report holds, no reviewer of
    the round put it there. Its runs and cost still count.

    ``order`` is the position of the round's latest event. Events arrive in
    the order they were written, which a report's ``generated_at`` -- to the
    second -- cannot always tell.
    """
    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
    order: Dict[Tuple[Any, ...], int] = {}
    for position, event in enumerate(events):
        key = _round_key_of_event(event)
        groups.setdefault(key, []).append(event)
        order[key] = position
    keys = [round_key(entry) for entry in rounds]
    live = next((index for index, entry in enumerate(rounds) if entry.get("live")), None)
    matched: Dict[Tuple[Any, ...], int] = {}
    taken: set = set()

    def take(key: Tuple[Any, ...], index: int) -> None:
        matched[key] = index
        taken.add(index)

    for key in groups:
        if key[0] == "sha" and key[2]:
            for index, found in enumerate(keys):
                if found == (key[1], key[2]) and index not in taken:
                    take(key, index)
                    break
    for key in groups:
        if key[0] == "sha" and not key[2]:
            candidates = [index for index, found in enumerate(keys) if found[0] == key[1]]
            if len(candidates) == 1 and candidates[0] not in taken:
                take(key, candidates[0])
    for key in groups:
        if key[0] == "iteration" and live is not None and live not in taken:
            if _int(rounds[live].get("iteration")) == key[1]:
                take(key, live)

    result = []
    for key, members in groups.items():
        reviewed = any(
            isinstance(run, dict) and run.get("status") in _REVIEWED
            for event in members
            for run in event.get("reviewers") or []
        )
        found = rounds[matched[key]] if key in matched and reviewed else None
        result.append(
            {
                "key": key,
                "events": members,
                "order": order[key],
                "round": found,
                "unreviewed": not reviewed,
                "rerun": any(
                    isinstance(event.get("measurement"), dict) and event["measurement"].get("rerun") is True
                    for event in members
                ),
            }
        )
    return result


def _explicit_triage(finding: Dict[str, Any]) -> bool:
    """Whether a finding's triage is a decision rather than a rebuilt default.

    ``triage_set_at`` is written by every ``review triage``, so a finding put
    back to ``needs-triage`` by its owner is a decision too: it withdraws an
    earlier acceptance. Without the stamp, only a value the rebuild never
    writes says so.
    """
    return bool(finding.get("triage_set_at")) or finding.get("triage") in _EXPLICIT_TRIAGE


def _unique_findings(groups: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One record per finding ``key`` over one workflow's rounds of one stage.

    ``groups`` are the read rounds of ``_match_rounds``, in the order they
    ran, oldest first. The last *explicit* triage wins: a finding the carry
    missed comes back as ``needs-triage`` by default, and that default must
    not undo an acceptance made in the round before. A candidate duplicate
    link is resolved inside the round that made it, since ids are positions
    renumbered every round.

    Each reporter's model slot is the one its run had in the first round that
    named it, and ``usual`` when that round has no run of it; its model is
    that run's too, and ``?`` when there is no such run or it recorded none.
    ``first`` is the position in ``groups`` of the round that first reported
    the finding, and ``severity`` the last one a round gave it, a round that
    gave none (missing, empty or blank) leaving it as it was -- none, and so
    ``other``, only when no round gave one.
    """
    unique: Dict[str, Dict[str, Any]] = {}
    for position, group in enumerate(groups):
        report = group["round"]
        runs = _round_runs(group["events"])
        findings = [finding for finding in report.get("findings") or [] if isinstance(finding, dict)]
        by_id = {str(finding.get("id") or ""): finding for finding in findings}
        for finding in findings:
            key = str(finding.get("key") or "") or "%d:%s" % (position, finding.get("id"))
            record = unique.setdefault(
                key,
                {
                    "reported_by": [],
                    "slots": {},
                    "models": {},
                    "triage": None,
                    "paired": False,
                    "first": position,
                },
            )
            severity = finding.get("severity")
            if isinstance(severity, str) and severity.strip():
                # Stored as every reader compares it: `High` is `high`.
                record["severity"] = severity.strip().lower()
            else:
                record.setdefault("severity", None)
            ours = [str(name) for name in finding.get("reported_by") or []]
            for name in ours:
                if name not in record["reported_by"]:
                    record["reported_by"].append(name)
                    run = runs.get(name)
                    record["slots"][name] = _slot_of(run) if run is not None else USUAL_SLOT
                    record["models"][name] = _model_of(run) if run is not None else "?"
            if _explicit_triage(finding):
                record["triage"] = finding.get("triage")
            if _alone_pairs(finding, by_id, ours):
                record["paired"] = True
    return list(unique.values())


def _alone_pairs(finding: Dict[str, Any], by_id: Dict[str, Dict[str, Any]], ours: List[str]) -> bool:
    """Whether this round linked the finding to another reviewer's as a duplicate.

    Either side triaged ``duplicate`` will do: a finding judged a copy of
    someone else's was not found alone, and neither was the one it copied.
    A link between two findings of one reviewer says nothing about the panel.
    """
    for other_id in finding.get("possible_duplicates") or []:
        other = by_id.get(str(other_id))
        if not other:
            continue
        theirs = [str(name) for name in other.get("reported_by") or []]
        if not any(name not in ours for name in theirs):
            continue
        if "duplicate" in (finding.get("triage"), other.get("triage")):
            return True
    return False


def _score_group() -> Dict[str, Any]:
    group: Dict[str, Any] = dict.fromkeys(_SCORE_SPEND + _SCORE_FINDINGS, 0)
    group["cost_usd"] = 0.0
    return group


def _score_reviewer(stage: Dict[str, Any], name: str) -> Dict[str, Any]:
    group = stage["reviewers"].get(name)
    if group is None:
        group = stage["reviewers"][name] = _score_group()
        group.update(alone=0, alone_accepted=0, models={})
        group["alone_accepted_by_severity"] = dict.fromkeys(SEVERITY_BUCKETS, 0)
    return group


def _slot_of(run: Dict[str, Any]) -> str:
    """The model slot a run took its model from; a record without one is ``usual``."""
    return HIGH_RISK_SLOT if run.get("model_slot") == HIGH_RISK_SLOT else USUAL_SLOT


def _model_of(run: Dict[str, Any]) -> str:
    """The model a run ran on; ``?`` when it recorded none."""
    return str(run.get("model") or "?")


def _round_runs(events: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Each reviewer id of a round to the run that speaks for it; a later event of the round wins.

    A run that did not review returned no findings, so it is taken only while
    no run of that reviewer in the round did.
    """
    runs: Dict[str, Dict[str, Any]] = {}
    reviewed: set = set()
    for event in events:
        for run in event.get("reviewers") or []:
            if not isinstance(run, dict):
                continue
            name = str(run.get("id") or "?")
            if run.get("status") in _REVIEWED:
                reviewed.add(name)
            elif name in reviewed:
                continue
            runs[name] = run
    return runs


def _score_slot(group: Dict[str, Any], slot: str) -> Dict[str, Any]:
    """A reviewer's figures on one model slot, created on first use."""
    models = group["models"]
    if slot not in models:
        models[slot] = _score_group()
        models[slot].update(alone=0, alone_accepted=0, by_model={}, per_model={})
        models[slot]["alone_accepted_by_severity"] = dict.fromkeys(SEVERITY_BUCKETS, 0)
    return models[slot]


def _score_model(slot: Dict[str, Any], model: str) -> Dict[str, Any]:
    """A slot's figures on one model, created on first use."""
    per_model = slot["per_model"]
    if model not in per_model:
        per_model[model] = _score_group()
        per_model[model].update(alone=0, alone_accepted=0)
        per_model[model]["alone_accepted_by_severity"] = dict.fromkeys(SEVERITY_BUCKETS, 0)
    return per_model[model]


def _add_spend(stage: Dict[str, Any], event: Dict[str, Any]) -> None:
    """One event's runs, added to each reviewer, its slot and model, and to the panel.

    A run that reported nothing still ran, and adds nothing to the totals --
    which is why they are floors.
    """
    for run in event.get("reviewers") or []:
        if not isinstance(run, dict):
            continue
        raw_usage = run.get("usage")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        billed = _int(usage.get("billed_tokens"))
        cost = usage.get("cost_usd")
        priced = isinstance(cost, (int, float)) and not isinstance(cost, bool)
        reviewer = _score_reviewer(stage, str(run.get("id") or "?"))
        slot = _score_slot(reviewer, _slot_of(run))
        model = _model_of(run)
        _bump(slot["by_model"], model)
        for group in (reviewer, slot, _score_model(slot, model), stage["panel"]):
            group["runs"] += 1
            if run.get("status") not in _REVIEWED:
                group["failed_runs"] += 1
            if usage.get("measured") is True or billed > 0:
                group["measured_runs"] += 1
            group["billed_tokens"] += billed
            if priced:
                group["priced_runs"] += 1
                group["cost_usd"] += float(cast(float, cost))


def _add_left_out(stage: Dict[str, Any], groups: Sequence[Dict[str, Any]]) -> None:
    """Each conditional reviewer's condition, and the rounds it sat out.

    ``groups`` are the rounds whose spend is in, oldest first, so a reviewer's
    runs and the rounds it was left out of are over the same set. A round is
    sat out once however many events it has, and not at all when one of them
    -- a re-run with ``--only``, say -- ran the reviewer after all. An event
    from before conditional reviewers carries no record, and adds nothing.

    The condition shown is the one of the latest record by its event's
    ``at``: workflows arrive most recently active first, so the order they
    are read in says nothing about which is newer. An event with no ``at``
    loses to one with, and among those the last read wins.
    """
    for group in groups:
        ran = {
            str(run.get("id") or "?")
            for event in group["events"]
            for run in event.get("reviewers") or []
            if isinstance(run, dict)
        }
        left: set = set()
        for event in group["events"]:
            raw_plan = event.get("optimization")
            plan = raw_plan if isinstance(raw_plan, dict) else {}
            at = str(event.get("at") or "")
            for record in plan.get("conditional") or []:
                if not isinstance(record, dict) or not record.get("id"):
                    continue
                name = str(record["id"])
                score = _score_reviewer(stage, name)
                # ISO stamps to the second compare as strings. A tie goes to
                # the event read later, which inside one workflow is the newer.
                if at >= score.get("when_at", ""):
                    score["when"] = str(record.get("when") or "?")
                    score["when_at"] = at
                score.setdefault("left_out_rounds", 0)
                if not record.get("runs"):
                    left.add(name)
        for name in left - ran:
            stage["reviewers"][name]["left_out_rounds"] += 1


def _final_triage(record: Dict[str, Any]) -> str:
    """``accepted``, ``rejected``, ``duplicate``, or ``open`` for anything undecided."""
    triage = record.get("triage")
    return triage if triage in ("accepted", "rejected", "duplicate") else "open"


def _score_finding(stage: Dict[str, Any], record: Dict[str, Any]) -> None:
    """One finding, once to every reviewer who reported it and once to the panel."""
    outcome = _final_triage(record)
    reporters = record["reported_by"]
    # Found alone only when one reviewer reported it and no round linked it to
    # another reviewer's as a duplicate. A duplicate nobody linked is still
    # counted here, which is what makes this an upper bound.
    alone = len(reporters) == 1 and not record["paired"]
    bucket = _severity_bucket(record.get("severity"))
    for name in reporters:
        reviewer = _score_reviewer(stage, name)
        slot = _score_slot(reviewer, record["slots"].get(name, USUAL_SLOT))
        model = _score_model(slot, record["models"].get(name, "?"))
        for group in (reviewer, slot, model):
            group["reported"] += 1
            group[outcome] += 1
            if alone:
                group["alone"] += 1
                if outcome == "accepted":
                    group["alone_accepted"] += 1
                    group["alone_accepted_by_severity"][bucket] += 1
    stage["panel"]["reported"] += 1
    stage["panel"][outcome] += 1


def _finish_score(group: Dict[str, Any], alone: bool) -> Dict[str, Any]:
    """The counts, plus the rates they support -- None where they support none.

    ``cost_per_accepted`` is None as well where no run was priced: a panel of
    reviewers that report no price has not found findings for free.
    """
    finished: Dict[str, Any] = {}
    if "by_model" in group:
        finished["by_model"] = dict(group["by_model"])
    finished.update((field, group[field]) for field in _SCORE_SPEND + _SCORE_FINDINGS)
    finished["cost_usd"] = round(float(group["cost_usd"]), 4)
    measured = group["measured_runs"]
    priced = group["priced_runs"]
    finished["billed_per_run"] = group["billed_tokens"] // measured if measured else None
    finished["cost_per_run"] = round(group["cost_usd"] / priced, 4) if priced else None
    if alone:
        finished["alone"] = group.get("alone", 0)
        finished["alone_accepted"] = group.get("alone_accepted", 0)
        finished["alone_accepted_by_severity"] = dict(
            group.get("alone_accepted_by_severity") or dict.fromkeys(SEVERITY_BUCKETS, 0)
        )
    # Only a reviewer some round recorded as conditional has either.
    if "when" in group:
        finished["when"] = group["when"]
        finished["left_out_rounds"] = group["left_out_rounds"]
    decided = group["accepted"] + group["rejected"] + group["duplicate"]
    accepted = group["accepted"]
    finished["rejection_rate"] = (
        round(group["rejected"] / float(decided), 3) if decided >= SCORECARD_MIN_DECIDED else None
    )
    enough = accepted >= SCORECARD_MIN_DECIDED
    finished["billed_per_accepted"] = group["billed_tokens"] // accepted if enough else None
    finished["cost_per_accepted"] = (
        round(group["cost_usd"] / accepted, 4) if enough and group["priced_runs"] else None
    )
    # Only a reviewer has them: the panel and the total are not split by slot.
    if "models" in group:
        models = group["models"]
        finished["models"] = {slot: _finish_score(models[slot], True) for slot in _SLOTS if slot in models}
    # Only a slot has them, most runs first, then by name.
    if "per_model" in group:
        per_model = group["per_model"]
        order = sorted(per_model, key=lambda model: (-per_model[model]["runs"], model))
        finished["per_model"] = {model: _finish_score(per_model[model], True) for model in order}
    return finished


def architect_revisions(workflows: Sequence[Tuple[Sequence[Dict[str, Any]], Any]]) -> Dict[str, Any]:
    """What revising a plan cost, continuing the architect's session or not.

    ``workflows`` is ``[(events, wrote_plan), ...]``: each workflow's run log
    and the predicate saying whether an event wrote that workflow's plan.
    Only such architect runs count. The first one that succeeded and answered
    is the initial design; every plan-writing run after it is an attempt at a
    revision, in the ``resumed`` group when it continued a session and in
    ``fresh`` otherwise.

    Each revision is measured against its own workflow's initial run, by cost:
    plans differ in size far more than a resumed run differs from a fresh one,
    so absolute figures pooled across workflows would compare the plans. An
    initial run is only a base when it reported a cost above zero -- the mock
    provider reports a measured zero.
    """
    groups = {"resumed": _revision_group(), "fresh": _revision_group()}
    reasons: Dict[str, int] = {}
    attempts = 0
    for events, wrote_plan in workflows:
        runs = [
            event
            for event in events
            if isinstance(event, dict) and event.get("stage") == "architect" and wrote_plan(event)
        ]
        for event in runs:
            resume = event.get("resume")
            if isinstance(resume, dict) and resume.get("requested") and resume.get("mode") == "fresh":
                _bump(reasons, str(resume.get("reason")))
        initial_index = next((index for index, event in enumerate(runs) if _completed(event)), None)
        if initial_index is None:
            continue
        base = _money(runs[initial_index].get("cost_usd"))
        base = base if base is not None and base > 0 else None
        for event in runs[initial_index + 1 :]:
            attempts += 1
            resume = event.get("resume")
            resumed = isinstance(resume, dict) and resume.get("mode") == "resumed"
            _add_revision(groups["resumed" if resumed else "fresh"], event, base)
    return {
        "attempts": attempts,
        "resumed": _finish_revision_group(groups["resumed"]),
        "fresh": _finish_revision_group(groups["fresh"]),
        "fallbacks": {"total": sum(reasons.values()), "reasons": reasons},
    }


def _completed(event: Dict[str, Any]) -> bool:
    return event.get("status") == "ok" and event.get("answered", True) is not False


def _money(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _count_of(value: Any) -> Optional[int]:
    return value if is_int(value) else None


def _revision_group() -> Dict[str, Any]:
    group: Dict[str, Any] = {
        "runs": 0,
        "measured_runs": 0,
        "priced_runs": 0,
        "ratio_runs": 0,
        "billed_tokens": 0,
        "cost_usd": 0.0,
        "cost_ratio_sum": 0.0,
        "duration_seconds": 0.0,
        "context_runs": 0,
        "context_tokens": 0,
    }
    group["failed_attempts"] = {
        "rejected": 0,
        "stalled": 0,
        "failed": 0,
        "priced": 0,
        "ratio_attempts": 0,
        "cost_usd": 0.0,
        "cost_ratio_sum": 0.0,
        "duration_seconds": 0.0,
    }
    return group


def _add_revision(group: Dict[str, Any], event: Dict[str, Any], base: Optional[float]) -> None:
    cost = _money(event.get("cost_usd"))
    duration = _money(event.get("duration_seconds")) or 0.0
    if not _completed(event):
        failed = group["failed_attempts"]
        resume = event.get("resume")
        if isinstance(resume, dict) and resume.get("outcome") == "rejected":
            failed["rejected"] += 1
        elif event.get("status") == "stalled":
            failed["stalled"] += 1
        else:
            failed["failed"] += 1
        failed["duration_seconds"] += duration
        if cost is not None:
            failed["priced"] += 1
            failed["cost_usd"] += cost
            if base is not None:
                failed["ratio_attempts"] += 1
                failed["cost_ratio_sum"] += cost / base
        return
    group["runs"] += 1
    group["duration_seconds"] += duration
    billed = _count_of(event.get("billed_tokens"))
    if billed is not None:
        group["measured_runs"] += 1
        group["billed_tokens"] += billed
    if cost is not None:
        group["priced_runs"] += 1
        group["cost_usd"] += cost
        if base is not None:
            group["ratio_runs"] += 1
            group["cost_ratio_sum"] += cost / base
    context = _count_of(event.get("context_tokens"))
    if context is not None:
        group["context_runs"] += 1
        group["context_tokens"] += context


def _finish_revision_group(group: Dict[str, Any]) -> Dict[str, Any]:
    finished = dict(group)

    def mean(total: float, count: int, digits: int) -> Optional[float]:
        return round(total / count, digits) if count else None

    finished["billed_per_run"] = mean(group["billed_tokens"], group["measured_runs"], 1)
    finished["cost_per_run"] = mean(group["cost_usd"], group["priced_runs"], 6)
    finished["cost_ratio_mean"] = mean(group["cost_ratio_sum"], group["ratio_runs"], 4)
    finished["duration_per_run"] = mean(group["duration_seconds"], group["runs"], 2)
    finished["context_per_run"] = mean(group["context_tokens"], group["context_runs"], 1)
    # What one completed revision cost, counting the attempts that failed on
    # the way to it: a cheap resumed run that often stalls is not cheap.
    spent = group["cost_ratio_sum"] + group["failed_attempts"]["cost_ratio_sum"]
    finished["cost_per_completed_ratio"] = mean(spent, group["ratio_runs"], 4)
    failed = dict(group["failed_attempts"])
    for totals in (finished, failed):
        totals["cost_usd"] = round(totals["cost_usd"], 6)
        totals["cost_ratio_sum"] = round(totals["cost_ratio_sum"], 4)
        totals["duration_seconds"] = round(totals["duration_seconds"], 2)
    finished["failed_attempts"] = failed
    return finished
