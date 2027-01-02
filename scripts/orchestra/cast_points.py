"""When a task's cast is changed after ``start``, and what it is changed by.

No command of its own: ``start`` proposes the first cast (:func:`propose`),
``design`` applies ``pre`` before the architect and ``post`` to the plan it
wrote, ``design approve`` applies ``post`` again when the plan was changed
since (:func:`apply_point`), ``review`` adds the seat a high-risk path of the
real diff needs (:func:`add_required`), ``accept`` looks once more for what no
review covered (:func:`review_gaps`), and the stages that spend most check
what the task has spent (:func:`check_spend`). In between the host may change
it with ``cast set`` (``cast_cmd``, through :func:`host_change`).

Each takes the cast its stage loaded and returns the one to run from: a new
dict, re-pinned through ``cast.replace``, or the same one when nothing
changed. A cast that moved in between is loaded and changed once more. A
cast with no ``bench`` -- a range's or a sweep's -- comes back as it is from
every one of them. ``cast.CastError`` when the cast cannot be replaced; the
stage then exits 2. ``accept`` alone goes on
(:func:`review_gaps`): all it would write is gaps.

What a rule asked for and no review gave is a gap (``gaps[]``): shown at the
human gates and by ``status``, and never a refusal.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import acceptance as acceptance_mod
from . import approval as approval_mod
from . import cast as cast_mod
from . import cast_judge, casting, cost_estimate, home_state, pipeline, run_log, stage_gate
from . import questions as questions_mod
from . import tasks as tasks_mod
from . import workspace as ws
from .stage_context import Context, store_of

#: What a point raises when the cast cannot be replaced: the stage says it and exits 2.
ERRORS = (cast_mod.CastError, home_state.HomeStateError, OSError)

#: How many of the newest task workflows the estimates are read from.
HISTORY_WORKFLOWS = 50

NO_ROUND_LEFT = "no design review round is left for it"
APPROVED_UNREVIEWED = "the plan is approved with no such review of the design"
NOT_SEEN = "no such review came back ok in the last round that had this file"
CHANGED_SINCE = "changed after the last security review"
WITHHELD = "its diff was withheld from the reviewers (review.exclude, or not read)"
UNREADABLE = "the change since the last reviewed tree could not be read"


class _Known:
    """What the workflows of this container say of costs, read once per point.

    Only those this home has a record of: a workflow directory that came
    with a branch must not decide which seats are cut.
    """

    def __init__(self, workspace: ws.Workspace, store: home_state.Store) -> None:
        self.workspace = workspace
        self.members = [
            member
            for member in tasks_mod.members(workspace.root, workspace.container)
            if home_state.workflow_digests(store, member.workflow) is not None
        ]
        found = [member for member in self.members if tasks_mod.is_task(member)]
        found.sort(key=_last_event_at, reverse=True)
        #: The newest task workflows: what the prices, and the judge's counts, are read from.
        self.history = found[:HISTORY_WORKFLOWS]
        self.medians = cost_estimate.medians(
            run for member in self.history for run in run_log.runs_of(member)
        )

    def spent(self) -> cost_estimate.Spent:
        """What every workflow of this workflow's task has cost."""
        for group in tasks_mod.by_task(self.members).values():
            if any(member.workflow == self.workspace.workflow for member in group):
                return cost_estimate.spent([member.state.get("ledger") for member in group], self.medians)
        return cost_estimate.Spent(0.0, 0)


def _last_event_at(member: tasks_mod.Member) -> str:
    events = member.state.get("events") or []
    return max((str(event.get("at") or "") for event in events if isinstance(event, dict)), default="")


def stages_run(state: Dict[str, Any]) -> Set[str]:
    """The cast stages a CLI was started for in this workflow: what no cut may touch any more."""
    names = {event: stage for stage, event in pipeline.CAST_EVENTS.items()}
    ran: Set[str] = set()
    for event in state.get("events") or []:
        if not isinstance(event, dict) or event.get("stage") not in names:
            continue
        runs = [event, *(event.get("reviewers") or [])]
        if any(isinstance(run, dict) and run.get("invoked") for run in runs):
            ran.add(names[event["stage"]])
    return ran


def _units(workspace: ws.Workspace) -> int:
    plan_text, _ = approval_mod.read_plan(workspace)
    return max(len(casting.units_of(plan_text)), 1)


def _update(ctx: Context, cast: Dict[str, Any], change: Callable[[Dict[str, Any]], None]) -> Dict[str, Any]:
    """``cast`` with ``change`` applied to a copy, re-pinned; applied once more to a cast that moved."""
    store = store_of(ctx)
    for last in (False, True):
        changed = copy.deepcopy(cast)
        change(changed)
        if changed == cast:
            return cast
        try:
            cast_mod.replace(ctx.workspace, store, changed, cast_mod.sha_of(cast))
            return changed
        except cast_mod.CastMoved:
            if last:
                raise
            cast = cast_mod.load(ctx.workspace, store)
            if not cast_mod.has_bench(cast):
                return cast
    return cast


# --------------------------------------------------------------------------- the points


def propose(ctx: Context, cast: Dict[str, Any]) -> Dict[str, Any]:
    """The cast ``start`` writes: the default one with its ceiling, its estimate and its cuts.

    ``review.design.enabled: false`` is recorded here, once (``design_skip``): a setting changed
    later is for the next workflow.
    """
    if not cast_mod.has_bench(cast):
        return cast
    proposed = copy.deepcopy(cast)
    skip = ctx.loaded.design_skip()
    if skip is not None:
        proposed[casting.DESIGN_SKIP] = skip
    usd, source = ctx.loaded.issue_budget()
    casting.set_ceiling(proposed, usd, source)
    casting.fit(proposed, 1, _Known(ctx.workspace, store_of(ctx)).medians)
    return proposed


def apply_point(ctx: Context, cast: Dict[str, Any], point: str, stale: bool = False) -> Dict[str, Any]:
    """The cast after ``point`` (``casting.PRE`` or ``casting.POST``): its rules, then its cuts afresh.

    The casting judge is asked once, before anything changes, and what it
    answers is added beside the rules (``cast_judge``; its ``Interrupted``
    passes through). A point already applied to the same input is left as it
    is, and nobody is asked again. ``stale`` marks a ``post`` applied by
    ``design approve`` to a plan ``design`` did not write: the rules are
    asked, and nothing else is. A ``risk: high`` the judge answered earlier
    stays until it answers again: a run that failed, or was not made, lowers
    nothing. Under a recorded ``review.design.enabled: false`` the judge is
    asked afresh once ``design`` writes a plan, even when it is the very plan
    the rules were applied to.
    """
    if not cast_mod.has_bench(cast):
        return cast
    workspace = ctx.workspace
    state = workspace.read_state()
    request = ws.read_text(stage_gate.request_path(workspace))
    decisions = questions_mod.decisions_text(state)
    if point == casting.PRE:
        text, plan_sha = "%s\n%s" % (request, decisions), ""
        inputs = casting.pre_inputs(request, decisions)
    else:
        text, plan_sha = approval_mod.read_plan(workspace)
        inputs = casting.post_inputs(request, decisions, plan_sha)
    recorded = casting.point_of(cast, point)
    unjudged = (
        not stale and recorded.get("status") == casting.STALE and casting.recorded_skip(cast) is not None
    )
    if recorded.get("inputs_sha256") == inputs and not unjudged:
        return cast
    ran = stages_run(state)
    rules = casting.rules_at(point, ctx.loaded.casting_patterns(), text=text)
    known = _Known(workspace, store_of(ctx))
    units = _units(workspace)
    verdict: Optional[cast_judge.Verdict] = None
    if not stale:
        cast_mod.check_lock(workspace, store_of(ctx))
        plan = text if point == casting.POST else ""
        verdict = cast_judge.judge(ctx, cast, point, (request, decisions, plan), known.history)
    answer = verdict.answer if verdict is not None else None

    def change(changed: Dict[str, Any]) -> None:
        casting.restore(changed, ran)
        casting.undo_raises(changed)
        dropped = casting.drop_rule_seats(changed, ran, point)
        added = casting.compose(changed, rules, ran)
        ignored: List[str] = []
        if answer is not None:
            judged, unseated = casting.add_judged(changed, point, answer.perspectives, ran)
            added.extend(judged)
            ignored.extend([*answer.ignored, *unseated])
        entry: Dict[str, Any] = {
            "status": casting.STALE if stale else verdict.status if verdict is not None else cast_judge.OK,
            "inputs_sha256": inputs,
            "risk": answer.risk if answer is not None else None,
            "rules": [dict(found) for found in rules.matched],
            "added": [],
            "ignored": ignored,
        }
        if point == casting.POST:
            risky = [part["unit"] for part in answer.risky_parts] if answer is not None else []
            entry.update(plan_sha256=plan_sha or None, risky_units=risky)
            if not casting.plan_paths(text):
                entry[casting.NO_FILES] = True
            if casting.units_unreadable(text):
                entry[casting.UNITS_UNREADABLE] = True
        if verdict is not None and verdict.error:
            entry["error"] = verdict.error
        # Only an answer lowers it: not a hand edit, and not a judge that failed or was not run.
        if answer is None and casting.point_of(changed, point).get("risk") == "high":
            entry["risk"] = "high"
        # Recorded first: the host's choices are made under this point's matches, not the last one's.
        changed["judge_points"] = dict(changed.get("judge_points") or {}, **{point: entry})
        casting.apply_host(changed, ran)
        casting.refill(changed, dropped)
        entry["added"] = [
            label for label in added if casting.seat_of(changed, *label.split(":", 1)) is not None
        ]
        casting.raise_seats(changed)
        casting.fit(changed, units, known.medians, ran)
        _set_gaps(changed, "design_review", _design_gaps(ctx, changed, state, approving=False))
        _set_gaps(changed, "review", _bench_gaps(changed, "review", _design_match(changed)))

    return _update(ctx, cast, change)


def approve_point(ctx: Context, cast: Dict[str, Any]) -> Dict[str, Any]:
    """The cast ``design approve`` leaves: ``post`` again on a plan it was not applied to, and the
    design review's gaps, now that no round will follow.

    No gap is written where the approval is refused for the round it lacks: that round will follow.
    """
    if not cast_mod.has_bench(cast):
        return cast
    _, plan_sha = approval_mod.read_plan(ctx.workspace)
    if casting.point_of(cast, casting.POST).get("plan_sha256") != (plan_sha or None):
        cast = apply_point(ctx, cast, casting.POST, stale=True)
    state = ctx.workspace.read_state()
    skip = stage_gate.approval_skip(ctx.workspace, state, cast)
    if skip is not None and skip.state != stage_gate.SKIPPED:
        return cast

    def change(changed: Dict[str, Any]) -> None:
        _set_gaps(changed, "design_review", _design_gaps(ctx, changed, state, approving=True))

    return _update(ctx, cast, change)


def host_change(
    ctx: Context, cast: Dict[str, Any], stage: str, choose: Callable[[Dict[str, Any]], None]
) -> Dict[str, Any]:
    """What ``cast set`` makes of ``cast``: ``choose``'s change, priced and cut afresh as at a point.

    ``stage`` is the one changed, "" for none: its gaps are worked out again.
    Nothing is stored: the caller records the change first.
    """
    state = ctx.workspace.read_state()
    changed = copy.deepcopy(cast)
    _refit(ctx, changed, state, choose)
    if stage == casting.DESIGN_REVIEW:
        _set_gaps(changed, stage, _design_gaps(ctx, changed, state, approving=False))
    elif stage == "review":
        _set_gaps(changed, stage, _bench_gaps(changed, stage, _design_match(changed)))
    return changed


def _refit(
    ctx: Context, changed: Dict[str, Any], state: Dict[str, Any], choose: Callable[[Dict[str, Any]], None]
) -> None:
    """Make ``choose``'s change to ``changed``, and price and cut it afresh as at a point."""
    ran = stages_run(state)
    casting.restore(changed, ran)
    casting.undo_raises(changed)
    choose(changed)
    casting.apply_host(changed, ran)
    casting.raise_seats(changed)
    known = _Known(ctx.workspace, store_of(ctx))
    casting.fit(changed, _units(ctx.workspace), known.medians, ran)


def small_change(ctx: Context, cast: Dict[str, Any], given: bool) -> Dict[str, Any]:
    """The cast with ``design --from`` recorded, or, when the architect writes the plan, no longer."""
    if casting.small_change(cast) == given:
        return cast
    return _update(ctx, cast, casting.begin_small_change if given else casting.end_small_change)


def ask_design_review(ctx: Context, cast: Dict[str, Any]) -> Dict[str, Any]:
    """The cast ``design review`` runs from: a recorded skip is over, and the stage counts in the estimate."""
    skip = casting.recorded_skip(cast)
    if skip is None or skip.get("asked"):
        return cast
    state = ctx.workspace.read_state()
    return _update(ctx, cast, lambda changed: _refit(ctx, changed, state, casting.ask_round))


def high_risk(ctx: Context, cast: Dict[str, Any], paths: Sequence[str]) -> List[str]:
    """The ``paths`` of a round's change or plan that match a high-risk pattern; [] for a cast left
    as it is."""
    if not cast_mod.has_bench(cast):
        return []
    return casting.high_risk_matches(paths, ctx.loaded.casting_patterns())


def add_required(ctx: Context, cast: Dict[str, Any], risky: Sequence[str]) -> Dict[str, Any]:
    """The cast with the security seat the round's ``risky`` paths need, raised to opus.

    The first such path is recorded in ``judge_points["diff"]`` and stays for
    the task: a later plan does not take back what a real diff showed.
    Nothing is cut.
    """
    if not cast_mod.has_bench(cast) or not risky:
        return cast
    known = _Known(ctx.workspace, store_of(ctx))
    units = _units(ctx.workspace)
    ran = stages_run(ctx.workspace.read_state())
    rules = casting.Rules((casting.Add("review", casting.SECURITY_SEAT, casting.HIGH_RISK, True),), ())

    def change(changed: Dict[str, Any]) -> None:
        before = copy.deepcopy(changed["stages"])
        if not casting.rule_matches(changed, casting.DIFF, casting.HIGH_RISK):
            matched = {"rules": [{"id": casting.HIGH_RISK, "match": risky[0]}]}
            changed["judge_points"] = dict(changed.get("judge_points") or {}, **{casting.DIFF: matched})
        casting.compose(changed, rules, ())
        casting.undo_raises(changed)
        casting.raise_seats(changed)
        if changed["stages"] != before:
            casting.price(changed, units, known.medians)
            casting.verdict(changed, units, known.medians, ran)
        _set_gaps(changed, "review", _bench_gaps(changed, "review", risky[0]))

    return _update(ctx, cast, change)


def check_spend(ctx: Context, cast: Dict[str, Any], stage: str) -> Dict[str, Any]:
    """The cast ``stage`` runs from, once what the task has spent is held to the whole ceiling.

    Past it, ``over_ceiling`` is recorded once, and ``stage`` takes every cut
    allowed in it unless it ran before. The run itself is never refused.
    """
    ceiling = cast.get("ceiling")
    if not cast_mod.has_bench(cast) or not isinstance(ceiling, dict):
        return cast
    known = _Known(ctx.workspace, store_of(ctx))
    spent = known.spent()
    issue_usd = float(ceiling["issue_usd"])
    if spent.usd <= issue_usd:
        return cast
    ran = stages_run(ctx.workspace.read_state())
    units = _units(ctx.workspace)
    at = ws.utcnow()

    def change(changed: Dict[str, Any]) -> None:
        if not isinstance(changed.get("over_ceiling"), dict):
            changed["over_ceiling"] = {
                "at": at,
                "stage": stage,
                "spent_usd": spent.usd,
                "issue_usd": issue_usd,
                "spent_estimated_runs": spent.estimated_runs,
            }
        if stage not in ran:
            casting.fit(changed, units, known.medians, ran, only=stage)

    return _update(ctx, cast, change)


# --------------------------------------------------------------------------- gaps


def _gap(stage: str, match: Optional[str], why: str) -> Dict[str, Any]:
    return {
        "stage": stage,
        "perspective": casting.SECURITY_SEAT,
        "rule": casting.HIGH_RISK,
        "match": match,
        "why": why,
    }


def _set_gaps(cast: Dict[str, Any], stage: str, found: List[Dict[str, Any]]) -> None:
    """Replace the gaps of ``stage``: they are what is missing now, not a history."""
    cast["gaps"] = [
        *(gap for gap in cast.get("gaps") or [] if isinstance(gap, dict) and gap.get("stage") != stage),
        *found,
    ]


def _design_match(cast: Dict[str, Any]) -> Optional[str]:
    """The path ``high-risk-path`` matched in the plan, else in the request; None when it did not."""
    for point in (casting.POST, casting.PRE):
        for entry in casting.rule_matches(cast, point, casting.HIGH_RISK):
            return str(entry.get("match"))
    return None


def _bench_gaps(cast: Dict[str, Any], stage: str, match: Optional[str]) -> List[Dict[str, Any]]:
    """The gap of a security seat ``match`` needs in ``stage`` and nothing can sit in."""
    if match is None or casting.seat_of(cast, stage, casting.SECURITY_SEAT) is not None:
        return []
    if casting.host_removed(cast, stage, casting.SECURITY_SEAT):
        return [_gap(stage, match, "the seat was removed by the host")]
    refused = cast_mod.bench_seat(cast, stage, casting.SECURITY_SEAT).get("refused")
    return [_gap(stage, match, "no seat can be added: %s" % (refused or "the bench has none"))]


def _reviewed_ok(event: Dict[str, Any]) -> bool:
    """Whether a security seat came back ``ok`` in the round of ``event``."""
    return any(
        isinstance(run, dict)
        and run.get("status") == "ok"
        and run_log.perspective_of(run.get("id")) == casting.SECURITY_SEAT
        for run in event.get("reviewers") or []
    )


def _rounds(state: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    name = pipeline.CAST_EVENTS[stage]
    return [e for e in state.get("events") or [] if isinstance(e, dict) and e.get("stage") == name]


def _design_gaps(
    ctx: Context, cast: Dict[str, Any], state: Dict[str, Any], approving: bool
) -> List[Dict[str, Any]]:
    """The design review's gap: a security review the plan needs, not made, with no round to come."""
    match = _design_match(cast)
    if match is None:
        return []
    reviewed = [event for event in _rounds(state, "design_review") if _reviewed_ok(event)]
    plan_text, _ = approval_mod.read_plan(ctx.workspace)
    current = high_risk(ctx, cast, casting.planned_paths(plan_text))
    if current:
        covered = {str(path) for event in reviewed for path in event.get("high_risk") or []}
        match = next((path for path in current if path not in covered), None)
        if match is None:
            return []
    elif reviewed:  # the request's match alone: any such review of the design answers it
        return []
    missing = _bench_gaps(cast, "design_review", match)
    if missing:
        return missing
    if approving:
        return [_gap("design_review", match, APPROVED_UNREVIEWED)]
    view = stage_gate.design_view(ctx.workspace, state, level=ctx.loaded.gate_level())
    iteration = int(view.data.get("iteration", 0) or 0)
    if iteration >= ctx.loaded.design_max_iterations():
        return [_gap("design_review", match, NO_ROUND_LEFT)]
    return []


def review_gaps(
    ctx: Context, cast: Dict[str, Any], reviewed: Dict[str, Any]
) -> Tuple[Dict[str, Any], Optional[str]]:
    """The cast ``accept`` leaves, with each high-risk path of the change no security review saw.

    A path of a round is covered when a security seat came back ``ok`` in the
    last round whose event lists it (``high_risk``), unless that round withheld
    its diff (``high_risk_withheld``). ``reviewed`` is
    ``stage_gate.AcceptView``'s relation of the accepted tree to the last
    reviewed one: what changed between them no round saw, and a difference
    that cannot be read is a gap itself.

    Returns the cast with those gaps and None, or, when it could not be
    re-pinned, the same cast unstored and why: a gap never refuses.
    """
    if not cast_mod.has_bench(cast):
        return cast, None
    needed: List[str] = []
    seen: Set[str] = set()
    hidden: Set[str] = set()
    for event in _rounds(ctx.workspace.read_state(), "review"):
        listed = [str(path) for path in event.get("high_risk") or []]
        withheld = {str(path) for path in event.get("high_risk_withheld") or []}
        needed.extend(listed)
        seen.difference_update(listed)  # an earlier round saw an earlier version of it
        hidden.difference_update(listed)
        hidden.update(withheld)
        if _reviewed_ok(event):
            seen.update(path for path in listed if path not in withheld)
    since = high_risk(ctx, cast, [str(path) for path in reviewed.get("files") or []])
    found = [
        _gap("review", path, CHANGED_SINCE if path in since else WITHHELD if path in hidden else NOT_SEEN)
        for path in dict.fromkeys([*needed, *since])
        if path in since or path not in seen
    ]
    if reviewed.get("state") == acceptance_mod.UNKNOWN:
        found.append(_gap("review", None, UNREADABLE))

    def change(changed: Dict[str, Any]) -> None:
        _set_gaps(changed, "review", found)

    try:
        return _update(ctx, cast, change), None
    except ERRORS as exc:
        shown = copy.deepcopy(cast)
        change(shown)
        return shown, str(exc)
