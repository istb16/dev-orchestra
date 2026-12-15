"""Where a workflow's review rounds stand: the final-pass rules 2.0's stages read.

1.x kept these in ``round_progress`` beside the panel planning that decided
which reviewers a round ran. 2.0's rounds run exactly the seats of
``cast.json``, so the planning half is gone (T6 replaces it), while the rules
for the one revision or fix the round that reached the iteration limit is
still owed are unchanged: ``stage_gate`` reads them to allow or refuse
``design approve`` and ``accept``, and ``status`` shows them, so the two
cannot disagree.

The functions are copied from 1.6.0's ``round_progress`` with their bodies
byte-identical, but for ``capped_revision_from`` and
``fixed_since_last_round``, which 2.0 adds beside them, and the
``rewriting`` argument of ``design_final_pass_from``, which only ``design
approve`` passes. The design half came with T2 PR 1; the code
half -- ``code_loop_decision``, ``recheck_next``, ``code_round_cap``,
``_code_final_pass`` and ``code_final_pass_from`` -- with PR 2, which
``review``, ``fix`` and ``accept`` read.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from . import approval as approval_mod
from . import config as config_mod
from . import review as review_mod
from . import review_loop
from . import workspace as ws


def reviewed_something(event: Dict[str, Any]) -> bool:
    """Whether this event is a round that put the change in front of a panel.

    The one positive mark such a round leaves is a reviewer that actually
    started: an entry with ``invoked`` true. Nothing else on the stage leaves
    one -- a refusal of either kind records an empty list, and ``clear_stalls``
    records a reason. The entries alone are not the mark: a reviewer that dies
    on provider startup or model resolution is recorded too, with ``invoked``
    false, and a round where every entry is one of those put the change in
    front of nobody. Asked this way round rather than by naming the statuses
    that do not count, so the next bookkeeping status added to the ledger
    cannot quietly become one that clears a refusal.
    """
    reviewers = event.get("reviewers")
    if not isinstance(reviewers, list):
        return False
    return any(isinstance(run, dict) and run.get("invoked") for run in reviewers)


def _ran_since_last_round(
    events: List[Dict[str, Any]],
    review_stage: str,
    run_stage: str,
    then_stages: Tuple[str, ...] = (),
    counts: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> Tuple[bool, bool]:
    """Whether ``run_stage`` answered after the last round that reviewed something.

    The first value: an ``ok`` run of ``run_stage`` with a usable result since
    that round, and one ``counts`` accepts when it is given. An event without
    ``answered`` predates the key and counts; an ``ok`` over silence saved
    nothing and does not. The second: whether any ``then_stages`` event,
    whatever its status, follows that run. Rounds that reviewed nothing --
    refusals, abandoned entries -- are not the round.
    """
    ran = False
    then = False
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        stage = event.get("stage")
        if stage == review_stage and reviewed_something(event):
            break
        if (
            stage == run_stage
            and event.get("status") == "ok"
            and event.get("answered", True) is not False
            and (counts is None or counts(event))
        ):
            ran = True
            break
        if stage in then_stages:
            then = True
    return ran, ran and then


def approved_as_recorded(info: Dict[str, Any]) -> bool:
    """Whether the recorded approval covers this plan and this design round.

    Read from the record rather than from ``state``: with
    approval not required the state is ``not-required`` whatever was
    recorded, and a plan the user did approve is still one they approved.
    """
    return info.get("matches_current_plan") is True and info.get("reviewed_since_approval") is False


def _design_final_pass(
    blocking: List[Dict[str, Any]],
    *,
    iteration: int,
    max_iterations: int,
    of_current_plan: Optional[bool],
    ran_since: bool,
    architect_left: Optional[int],
    approved: bool,
    implemented: bool,
    accepted: bool,
) -> Dict[str, Any]:
    """Where the one revision the round that reached the limit still gets stands.

    The limit counts reviews, not revisions: the last round's findings are
    folded in once more, and only the re-review of that revision is refused.
    ``status`` and ``review status --design`` both read this, so they cannot
    disagree about it. With none of the findings accepted there is nothing to
    fold in, and the spent budget is the stop it always was (``unaccepted``).
    """
    plan_changed = None
    if not blocking or iteration < max_iterations:
        state = None
    elif approved:
        state = "approved"
    elif implemented:
        # A plan already built on is not asked to change under the code.
        state = "implemented"
    elif of_current_plan is False or ran_since or of_current_plan is None:
        state = "done"
        plan_changed = True if of_current_plan is False else (None if of_current_plan is None else False)
    elif not accepted:
        state = "unaccepted"
    elif architect_left == 0:
        state = "blocked"
    else:
        state = "pending"
    return {"state": state, "pending": state == "pending", "plan_changed": plan_changed}


def capped_revision_from(
    workspace: ws.Workspace,
    events: List[Dict[str, Any]],
    *,
    iteration: int,
    max_iterations: int,
    of_current_plan: Optional[bool],
    approval: Dict[str, Any],
    wrote_plan: Callable[[Dict[str, Any]], bool],
    rewriting: bool = False,
) -> Optional[Dict[str, Any]]:
    """The ``done`` final pass of a revision after the last permitted round; None when it is not one.

    Added in 2.0 beside the 1.x rules above, which it does not change: they
    give a round without blocking findings no final pass at all, so a
    revision answering only the accepted lower findings of the last round
    could be neither reviewed (the cap) nor approved. Here the plan is that
    one revision when the round reached the limit, the plan is not the one it
    reviewed (or an architect run saved a plan since it), and the plan is
    neither approved nor built on yet -- the same tests as ``done`` above.
    ``rewriting`` (``design approve``, which writes the approval again)
    skips only the "already approved" exit.
    """
    if iteration < max_iterations:
        return None
    approved = approved_as_recorded(approval) and not rewriting
    if approved or approval_mod.implemented_since_plan(workspace, events):
        return None
    ran_since = _ran_since_last_round(events, "design_review", "architect", counts=wrote_plan)[0]
    if not (of_current_plan is False or ran_since or of_current_plan is None):
        return None
    plan_changed = True if of_current_plan is False else (None if of_current_plan is None else False)
    return {"state": "done", "pending": False, "plan_changed": plan_changed}


def design_final_pass_from(
    workspace: ws.Workspace,
    events: List[Dict[str, Any]],
    blocking: List[Dict[str, Any]],
    *,
    iteration: int,
    max_iterations: int,
    of_current_plan: Optional[bool],
    approval: Dict[str, Any],
    architect_left: Optional[int],
    accepted: bool,
    wrote_plan: Callable[[Dict[str, Any]], bool],
    rewriting: bool = False,
) -> Dict[str, Any]:
    """``_design_final_pass`` from the run log and the approval record.

    ``events`` and ``architect_left`` are the caller's: ``status`` reads them
    after clearing stalls and from its budget summary, ``review status`` from
    the run log as it is and from the ledger. ``wrote_plan`` says which
    architect runs revised the plan. ``rewriting`` (2.0's ``design
    approve``, which writes the approval again) skips only the ``approved``
    exit: the approval it is rewriting is no reason to refuse it.
    """
    return _design_final_pass(
        blocking,
        iteration=iteration,
        max_iterations=max_iterations,
        of_current_plan=of_current_plan,
        ran_since=_ran_since_last_round(events, "design_review", "architect", counts=wrote_plan)[0],
        architect_left=architect_left,
        approved=approved_as_recorded(approval) and not rewriting,
        implemented=approval_mod.implemented_since_plan(workspace, events),
        accepted=accepted,
    )


def code_loop_decision(
    loaded: config_mod.LoadedConfig,
    meta: Any,
    data: Dict[str, Any],
    iteration: int,
    max_iterations: int,
) -> review_loop.LoopDecision:
    """``review_loop.decide`` on the code review's report ``data`` and the snapshot ``meta`` on disk."""
    return review_loop.decide(
        loaded.whole_change_recheck(),
        data,
        meta if isinstance(meta, dict) else {},
        loaded.blocking_severities(),
        iteration,
        max_iterations,
    )


def recheck_next(
    loaded: config_mod.LoadedConfig, workspace: ws.Workspace, base: Optional[str], lineage: str
) -> bool:
    """Whether the next snapshot takes the whole change because the review loop asks for it.

    Asked of the report and the snapshot still on disk, before a new one
    replaces them, and only of a report from the same review: ``lineage`` is
    ``review_mod.review_lineage`` now, and ``base`` the one the next snapshot
    asks for. The base is compared by commit (``review_mod.same_base``), as
    the snapshot's own narrowing is: another name for the same commit is the
    same change, and still owes its whole-change round. A report of another
    branch or workflow, or a base naming another commit, starts or redefines
    the review, and gets no spare round.

    Unlike the narrowing (``review_snapshot._reviewed_tree``), this does not
    ask that the report reviewed the snapshot on disk: a whole-change snapshot
    retaken before it was reviewed -- a reviewer failed, say -- is still the
    round the clean fix-only report asked for. The report's own
    ``snapshot.scope`` says what it reviewed.
    """
    data = ws.read_json(workspace.consolidated_json_path, {}) or {}
    if not isinstance(data, dict) or str(data.get("lineage") or "") != lineage:
        return False
    meta = workspace.read_snapshot_meta()
    if not isinstance(meta, dict):
        return False
    if not review_mod.same_base(workspace.root, meta, base):
        return False
    iteration = int(data.get("iteration", 0) or 0)
    return code_loop_decision(loaded, meta, data, iteration, loaded.code_max_iterations()).recheck_next


def code_round_cap(loaded: config_mod.LoadedConfig, meta: Any) -> int:
    """``review_loop.round_cap`` for the snapshot ``meta``: the highest round it may run.

    ``review run`` passes the snapshot on disk, the round about to run;
    ``status`` passes the report's ``snapshot``, the round it reports, so
    retaking a snapshot does not change the cap of a round already reviewed.
    """
    return review_loop.round_cap(
        loaded.whole_change_recheck(), meta if isinstance(meta, dict) else {}, loaded.code_max_iterations()
    )


def _code_final_pass(
    wanted: List[Dict[str, Any]],
    *,
    budget_left: bool,
    finish: bool,
    fixed_since: bool,
    retested_since: bool,
    fixer_left: Optional[int],
    accepted: bool,
) -> Dict[str, Any]:
    """The code review's counterpart: the last round gets its fix and re-test.

    ``wanted``, ``budget_left`` and ``finish`` are ``review_loop.decide``'s.
    Only accepted findings are fixed, so with none accepted the spent budget
    stops as it always did (``unaccepted``). A review that finished on a
    clean whole-change round owes the same fix and re-test to the accepted
    findings it left -- Lows -- and nothing when it left none.
    """
    owed = accepted if finish else bool(wanted) and not budget_left
    if not owed:
        state = None
    elif fixed_since:
        state = "done" if retested_since else "retest"
    elif not accepted:
        state = "unaccepted"
    elif fixer_left == 0:
        state = "blocked"
    else:
        state = "pending"
    return {"state": state, "pending": state == "pending"}


def fixed_since_last_round(events: List[Dict[str, Any]]) -> bool:
    """Whether a fixer run answered after the last code round that reviewed something.

    2.0's, beside the copied rules: what ``fix`` and ``accept`` ask to tell
    an accepted finding still open from one already fixed. The same reading
    of the run log as :func:`code_final_pass_from`'s ``fixed_since``.
    """
    return _ran_since_last_round(events, "review", "review_fixer")[0]


def code_final_pass_from(
    events: List[Dict[str, Any]],
    wanted: List[Dict[str, Any]],
    *,
    budget_left: bool,
    fixer_left: Optional[int],
    accepted: bool,
    finish: bool = False,
) -> Dict[str, Any]:
    """``_code_final_pass`` from the run log; ``events`` and ``fixer_left`` are the caller's."""
    fixed, retested = _ran_since_last_round(events, "review", "review_fixer", ("test", "re-test"))
    return _code_final_pass(
        wanted,
        budget_left=budget_left,
        finish=finish,
        fixed_since=fixed,
        retested_since=retested,
        fixer_left=fixer_left,
        accepted=accepted,
    )
