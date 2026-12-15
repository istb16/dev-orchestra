"""The one place that decides whether a stage may run now, and with which exit if not.

1.x spread the order of its pipeline over every command: each handler checked
what it remembered to check, and two handlers could disagree about the same
state. 2.0's stage commands all ask :func:`check` first -- and a detached
stage worker asks it again before it runs -- so the order is written once.
It reads only what the 1.x stages already record (the event stages, the
approval, the questions, the design review's report), the final-pass rules
of ``round_state``, ``home_state`` (gate digests, the scope stop, the
live markers) and the design review's job records. It writes nothing, launches nothing and runs no git: a
refused stage leaves ``state.json`` byte-identical.

Every gated stage is refused first, with exit 10, while a scope stop is
recorded -- in ``state.json`` or in the home, so deleting one of the two by
hand does not lift it -- and then, with exit 2, when a gate record in
``state.json`` differs from its digest in the home (it was written or edited
by something other than its handler). The one exception is the record the
gate command itself rewrites: ``design approve`` is not refused over a
``design_approval`` whose write was cut short, since rewriting it is the
repair (``approval.record`` pins before it writes).

What a handler needs to agree with its row is computed here, by one
function both call, not worked out twice: the design round a ``design
review`` would run (:func:`design_round`, which also returns the texts its
digest was taken of; :func:`evaluate` hands the handler the very round the
row checked, to freeze) and the round an approval is given over
(:func:`approval_round`).

The rows are the design half (T2 PR 1): ``start``, ``questions *``,
``design``, ``design review``, ``design approve`` and ``triage --design``;
and from the code half, ``test`` and ``stop clear``. ``stop clear`` is the
one row a scope stop does not refuse -- it is how a human lifts it -- and it
shares the human-gate checks (:func:`human_gate_refusal`) with ``design
approve``. The test events are pinned in the home as the approval is
(:data:`TEST_EVENTS`), and ``test`` is the command that rewrites them.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Union

from . import approval as approval_mod
from . import cast as cast_mod
from . import home_state, host, pipeline, review_tests, round_state
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import questions as questions_mod
from . import workspace as ws
from .config import LoadedConfig
from .config_policy import project_ignored_warnings
from .config_trust import TESTS, TESTS_COMMANDS
from .review_common import TRIAGE_STATUSES
from .review_consolidation import next_iteration, unresolved_blocking
from .review_snapshot import ReviewError, design_digest, snapshot_stamp

#: Exit codes a refusal carries (T2 plan, command table).
EXIT_REFUSED = 2
EXIT_SCOPE_STOP = 10

#: The stages this module gates in PR 1 (``pipeline.TABLE``'s gate rows).
STAGES = pipeline.GATES

#: The human gates: refused while a role run is live, or from a role's environment.
HUMAN_GATES = ("design_approve", "stop_clear")

#: Where ``start`` keeps the request the workflow answers.
REQUEST_FILE = "request.md"

#: The record of every ``test`` and ``re-test`` event, as the home pins it.
TEST_EVENTS = "test_events"

#: The gate records of ``state.json`` the home pins (``home_state.record_gate``):
#: the approval, the acceptance, and the test events (:func:`gate_value`).
GATE_RECORDS = (approval_mod.STAGE, "workflow_acceptance", TEST_EVENTS)

#: The writing stages whose ``ok`` event gives ``test`` something to test.
TESTED_WRITERS = ("implementer", "review_fixer")

#: Findings that block a design approval, a new revision, or a fix.
UNSETTLED = ("needs-triage", "needs-investigation")


class Refusal(NamedTuple):
    """Why a stage may not run, and the exit it is refused with."""

    exit: int
    message: str


def request_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.execution_dir, REQUEST_FILE)


# --------------------------------------------------------------------------- shared checks


def stop_refusal(recorded: Any, stop: Any) -> Optional[Refusal]:
    """Exit 10 when either record of a scope stop is there: ``state.json``'s or the home's."""
    if recorded is None and stop is None:
        return None
    found = stop if stop is not None else recorded
    kind = found.get("kind") if isinstance(found, dict) else "unknown"
    return Refusal(
        EXIT_SCOPE_STOP,
        "a scope stop is recorded (%s): touch nothing and report it to the human; "
        "only `stop clear --note` lifts it" % kind,
    )


def scope_stop_refusal(workspace: ws.Workspace, store: home_state.Store) -> Optional[Refusal]:
    """Exit 10 while a scope stop is recorded in ``state.json`` or the home. Runs no git."""
    return stop_refusal(workspace.read_state().get("scope_stop"), home_state.read_stop(store))


#: The gate record each gate command rewrites, which its own check leaves out.
REWRITES: Mapping[str, str] = {"design_approve": approval_mod.STAGE, "test": TEST_EVENTS}


def recorded_tests(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every ``test`` and ``re-test`` event of ``state``, in order."""
    return [
        e
        for e in state.get("events") or []
        if isinstance(e, dict) and e.get("stage") in review_tests.TEST_STAGES
    ]


def gate_value(state: Dict[str, Any], name: str) -> Any:
    """The gate record ``name`` as ``state.json`` holds it; None when there is none.

    The approval and the acceptance are keys of their own. The test events
    are pinned as their list, so editing a test's status in the run log --
    or adding one by hand -- refuses the later stages as an edited approval
    does (T2-N12j).
    """
    if name == TEST_EVENTS:
        return recorded_tests(state) or None
    return state.get(name)


def gate_record_refusal(
    workspace: ws.Workspace,
    store: home_state.Store,
    state: Dict[str, Any],
    rewriting: Optional[str] = None,
) -> Optional[Refusal]:
    """Exit 2 when a gate record in ``state.json`` is not the one its handler pinned.

    ``rewriting`` is the record the stage asking is about to write again
    (:data:`REWRITES`): a pin with no record, or a record with no pin, left by
    a write cut short is what that stage repairs, so it is not refused for it.
    Every other stage still is.
    """
    for name in GATE_RECORDS:
        if name == rewriting:
            continue
        problem = home_state.gate_problem(store, workspace.workflow, name, gate_value(state, name))
        if problem:
            return Refusal(EXIT_REFUSED, problem)
    return None


def human_gate_refusal(
    store: home_state.Store, note: Any, env: Optional[Mapping[str, str]] = None
) -> Optional[Refusal]:
    """The checks every human gate makes (T2 plan, 4c), in order.

    The note is required and one line; a launched role's environment is
    refused -- what marks one is ``host.role_marks``'s to say; any live
    marker refuses (read only: dead markers are left for the next hold to
    prune).
    """
    problem = approval_mod.note_problem(note)
    if problem:
        return Refusal(EXIT_REFUSED, problem)
    marks = host.role_marks(env)
    if marks:
        return Refusal(
            EXIT_REFUSED,
            "a human gate cannot be recorded from a launched role's environment (%s)" % ", ".join(marks),
        )
    live = home_state.live_markers(store)
    if live:
        shown = ", ".join("%s (pid %s)" % (m.get("stage"), m.get("pid")) for m in live)
        return Refusal(EXIT_REFUSED, "a role run is live (%s): wait for it, then ask the human again" % shown)
    return None


# --------------------------------------------------------------------------- what is read


class _Design(NamedTuple):
    """The design review as its report and the approval record say."""

    data: Dict[str, Any]
    plan_text: str
    digest: str
    of_current_plan: Optional[bool]
    approval: Dict[str, Any]


def _design(workspace: ws.Workspace, state: Dict[str, Any]) -> _Design:
    data = ws.read_json(workspace.design_review().consolidated_json_path, {}) or {}
    if not isinstance(data, dict):
        data = {}
    plan_text, digest = approval_mod.read_plan(workspace)
    of_current = approval_mod.findings_of_current_plan(workspace, plan_text, state) if plan_text else None
    info = approval_mod.current(workspace, True, asking=True, state=state)
    return _Design(data, plan_text, digest, of_current, info)


#: What :func:`design_final_pass` is given, for a stage that asks it after the
#: gate let it run (``design`` notes the one unreviewed revision it wrote).
design_view = _design


def _findings(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [f for f in data.get("findings") or [] if isinstance(f, dict)]


def _unsettled(data: Dict[str, Any]) -> List[str]:
    return [str(f.get("id")) for f in _findings(data) if f.get("triage", "needs-triage") in UNSETTLED]


def _open_questions(state: Dict[str, Any]) -> List[str]:
    return questions_mod.open_ids(questions_mod.read(state))


def _questions_refusal(state: Dict[str, Any], what: str) -> Optional[Refusal]:
    still_open = _open_questions(state)
    if still_open:
        return Refusal(
            questions_mod.EXIT_QUESTIONS_PENDING,
            "%s: design question(s) still open (%s); ask the human and record their answers"
            % (what, ", ".join(still_open)),
        )
    return None


def _round_statuses(data: Dict[str, Any]) -> List[Any]:
    """The statuses of the seats of the report's latest round, read by the snapshot they ran on."""
    found = data.get("snapshot")
    snapshot: Dict[str, Any] = found if isinstance(found, dict) else {}
    stamp = snapshot_stamp(snapshot)
    runs = [r for r in data.get("reviewers") or [] if isinstance(r, dict)]
    return [r.get("status") for r in runs if r.get("snapshot") == stamp]


def _round_reviewed(data: Dict[str, Any]) -> bool:
    """Whether the report's round finished with every seat of it ``ok`` (none partial)."""
    found = data.get("snapshot")
    snapshot: Dict[str, Any] = found if isinstance(found, dict) else {}
    if not snapshot.get("round_id") or snapshot.get("unreviewed_round"):
        return False
    statuses = _round_statuses(data)
    return bool(statuses) and "partial" not in statuses and "ok" in statuses


def _round_retryable(data: Dict[str, Any]) -> bool:
    """Whether the latest round is no completed review: every seat of it failed or was partial.

    Such a round may run again on the same plan, in the same iteration
    (``review.next_iteration`` keeps the count for the same snapshot): what
    failed was the reviewers, not the plan, and a provider outage must not
    cost a revision. A round with one ``ok`` seat is a review, and a re-run
    of it is refused as before.
    """
    found = data.get("snapshot")
    snapshot: Dict[str, Any] = found if isinstance(found, dict) else {}
    if snapshot.get("unreviewed_round"):
        return True
    statuses = _round_statuses(data)
    return bool(statuses) and "ok" not in statuses


def design_final_pass(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    design: _Design,
    rewriting: bool = False,
) -> Dict[str, Any]:
    """``round_state.design_final_pass_from`` over this workflow's records.

    One addition (T2 plan): after the last permitted round, its one revision
    is ``done`` -- approved without re-review -- whether or not that round
    had blocking findings. ``round_state``'s rule, kept as 1.x had it, gives
    no state at all without one, which left a revision answering only
    accepted low findings with neither a review nor an approval to go to.

    ``rewriting``: asked by ``design approve``, which writes the approval
    again (:data:`REWRITES`). The approval already recorded for this plan is
    then no exit of the final pass -- approving it again is the repair of its
    pin -- while every other exit stands. ``status`` and the other readers
    leave it False, and see that approval as ``approved``.
    """
    events = [e for e in state.get("events") or [] if isinstance(e, dict)]
    book = ledger_mod.Ledger(workspace, ledger_mod.budget_settings(loaded.data))
    blocking = unresolved_blocking(design.data, loaded.blocking_severities())
    iteration = int(design.data.get("iteration", 0) or 0)
    max_iterations = loaded.design_max_iterations()
    final = round_state.design_final_pass_from(
        workspace,
        events,
        blocking,
        iteration=iteration,
        max_iterations=max_iterations,
        of_current_plan=design.of_current_plan,
        approval=design.approval,
        architect_left=book.remaining("architect"),
        accepted=any(f.get("triage") == "accepted" for f in _findings(design.data)),
        wrote_plan=lambda event: event.get("wrote_plan", True) is not False,
        rewriting=rewriting,
    )
    if final.get("state") is None and not blocking and iteration > 0:
        revised = round_state.capped_revision_from(
            workspace,
            events,
            iteration=iteration,
            max_iterations=max_iterations,
            of_current_plan=design.of_current_plan,
            approval=design.approval,
            wrote_plan=lambda event: event.get("wrote_plan", True) is not False,
            rewriting=rewriting,
        )
        if revised is not None:
            final = revised
    return final


#: The ``design review`` row: its live marker's stage and its detached job's.
_DESIGN_REVIEW = pipeline.by_command("design review")


def design_round_running(workspace: ws.Workspace, store: home_state.Store) -> bool:
    """Whether a design round of this workflow may be running now. Reads only.

    A live marker of a design review held for this workflow (or one that
    cannot be read, which may be one), or a detached ``design review`` job
    of this workspace that a worker claimed and :func:`jobs.may_still_run`
    does not rule out. A job not claimed yet has run nothing, so it has
    written no round; and the asking worker's own job is not another round.
    A round whose meta is written and whose report is not, with neither of
    these, died: its process is gone, and it will never be reported.
    """
    for marker in home_state.live_markers(store):
        if marker.get("stage") in (_DESIGN_REVIEW.cast, "unknown") and marker.get("workflow") in (
            workspace.workflow,
            "",
        ):
            return True
    me = os.getpid()
    for path in ws.list_files(jobs_mod.jobs_dir(workspace), ".json"):
        job = ws.read_json(path, None)
        if not isinstance(job, dict) or job.get("stage") != _DESIGN_REVIEW.job:
            continue
        if not job.get("claimed_at") or job.get("pid") == me:
            continue
        if jobs_mod.may_still_run(job):
            return True
    return False


class DesignRound(NamedTuple):
    """The design round ``design review`` would run now, as its row and its handler both count it.

    The texts are the ones the digest was taken of, in the one read: the
    handler freezes and reviews these, so the snapshot's digest and the
    iteration recorded come from the same read.
    """

    iteration: int
    digest: str
    #: Whether it is the latest round run again on the same plan (:func:`_round_retryable`).
    retry: bool
    #: Whether the latest round has its report (``approval_round``'s ``reported``):
    #: False while a round is running, or died before its report.
    reported: bool
    #: Whether a round without its report is still running (:func:`design_round_running`);
    #: False when every round has its report.
    running: bool
    plan_text: str
    request_text: str
    #: The request file the digest read, or "" when there is none.
    request_path: str
    decisions: str


def design_round(
    workspace: ws.Workspace,
    state: Dict[str, Any],
    store: home_state.Store,
    design: Optional[_Design] = None,
) -> DesignRound:
    """The round ``design review`` would run, and the iteration its report is written with.

    ``review.next_iteration`` over the digest of the plan, the request and
    the decisions: the same snapshot stays in its iteration (a retry), any
    other is the next one. Counted within the workflow's own report, which
    in 2.0 lives in the workflow's directory: no lineage (the report records
    none either), so no git call, and the handler records this very number
    -- the cap this row refuses at and the iteration ``round_state`` later
    reads cannot differ.

    A retry is only of the latest round: the report read must be the one of
    the round the snapshot meta names. While a retry runs, the meta already
    names the new round and the report still the failed one, and a second
    ``design review`` then is refused as a round still running. A round
    with no report and nothing running for it (:func:`design_round_running`)
    died -- its reviewers raised, or its process was killed -- and nobody
    saw anything of it: it may run again on the same plan, in the iteration
    it would have had, whatever the earlier report says. A provider outage
    must not cost a revision, and neither must a killed worker.

    ``design`` is :func:`_design`'s view when the caller has read it (read
    here otherwise). ``ReviewError`` with no plan.
    """
    scope = workspace.design_review()
    request = request_path(workspace)
    if not os.path.isfile(request):
        request = ""
    decisions = questions_mod.decisions_text(state)
    plan_text, request_text, digest = design_digest(scope, scope.plan_path, request, decisions)
    if design is None:
        design = _design(workspace, state)
    reported = approval_round(workspace, design.data).reported
    running = not reported and design_round_running(workspace, store)
    died = not reported and not running
    retry = bool(design.of_current_plan) and (died or (reported and _round_retryable(design.data)))
    return DesignRound(
        next_iteration(scope, "", digest),
        digest,
        retry,
        reported,
        running,
        plan_text,
        request_text,
        request,
        decisions,
    )


class ApprovalRound(NamedTuple):
    """The design round an approval is given over, as ``design approve`` records it."""

    #: The round id the record names (None: no design round has an id).
    round_id: Optional[str]
    #: The latest round ran to the end with no reviewer's review in it.
    unreviewed: bool
    #: False while the latest round has no report: it is running, or died.
    reported: bool


def approval_round(workspace: ws.Workspace, data: Dict[str, Any]) -> ApprovalRound:
    """Which round an approval is bound to: the one whose report the human was shown.

    The latest round (``approval.design_round``) when it has a report, or
    when it ran to the end unreviewed (``approval.unreviewed_round``); not
    ``reported`` when it has neither -- still running, or died before its
    report -- and nothing may be approved over it yet.
    """
    latest = approval_mod.design_round(workspace)
    round_id = approval_mod.reported_round(data)
    unreviewed = latest is not None and latest != round_id and latest == approval_mod.unreviewed_round(data)
    if unreviewed:
        return ApprovalRound(latest, True, True)
    return ApprovalRound(round_id, False, latest == round_id)


# --------------------------------------------------------------------------- the rows


def _questions_ask(workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any]) -> Optional[Refusal]:
    info = approval_mod.current(workspace, True, asking=True, state=state)
    if info["state"] == "approved":
        return Refusal(EXIT_REFUSED, "the plan is approved: no more questions are asked for it")
    rounds = questions_mod.architect_rounds(questions_mod.read(state))
    limit = loaded.design_settings().get("max_question_rounds")
    if questions_mod.cap_reached({"architect_rounds": rounds, "max_rounds": limit}):
        return Refusal(
            EXIT_REFUSED,
            "round cap reached (%d of %s, design.max_question_rounds): present the open points together "
            "and ask the human how to proceed" % (rounds, limit),
        )
    return None


def _design_run(workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any]) -> Optional[Refusal]:
    refusal = _questions_refusal(state, "refusing to run the architect")
    if refusal:
        return refusal
    design = _design(workspace, state)
    unsettled = _unsettled(design.data)
    if unsettled:
        return Refusal(
            EXIT_REFUSED,
            "the latest design round has untriaged or needs-investigation findings (%s): triage them "
            "with `triage --design` first" % ", ".join(unsettled),
        )
    approved = state.get(approval_mod.STAGE)
    if isinstance(approved, dict):
        since = ws.epoch_of(approved.get("approved_at"))
        for event in state.get("events") or []:
            if not isinstance(event, dict):
                continue
            at = ws.epoch_of(event.get("at"))
            if event.get("stage") == "implementer" and at is not None and since is not None and at >= since:
                return Refusal(EXIT_REFUSED, "implement is recorded since the plan was approved")
    book = ledger_mod.Ledger(workspace, ledger_mod.budget_settings(loaded.data))
    reasons = book.check("architect")
    if reasons:
        return Refusal(ledger_mod.EXIT_BUDGET_EXHAUSTED, "budget spent: %s" % "; ".join(reasons))
    return None


def _design_review(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], store: home_state.Store
) -> Union[Refusal, DesignRound]:
    """The refusal, or the round the row let run -- which the handler then runs (:func:`evaluate`)."""
    design = _design(workspace, state)
    if not design.plan_text:
        return Refusal(EXIT_REFUSED, "no plan to review: run `design` first")
    try:
        planned = design_round(workspace, state, store, design)
    except ReviewError as exc:
        return Refusal(EXIT_REFUSED, str(exc))
    if design.of_current_plan and not planned.retry:
        if planned.running:
            return Refusal(
                EXIT_REFUSED,
                "a design round on this plan has no report yet -- it is still running: "
                "wait for it (`jobs wait`) before running another",
            )
        return Refusal(EXIT_REFUSED, "a design round already ran on this plan: revise it with `design` first")
    cap = loaded.design_max_iterations()
    if planned.iteration > cap:
        return Refusal(
            ledger_mod.EXIT_BUDGET_EXHAUSTED,
            "design review round cap reached: round %d of %d (review.design.max_iterations). The round "
            "that reached the limit still gets its revision; only the re-review is refused."
            % (planned.iteration, cap),
        )
    spent = ledger_mod.Ledger(workspace, ledger_mod.budget_settings(loaded.data)).runtime_refusal()
    if spent:
        return Refusal(ledger_mod.EXIT_BUDGET_EXHAUSTED, "refusing to run the design review: %s" % spent)
    size = len(planned.plan_text) + len(planned.request_text) + len(planned.decisions)
    limit = int(loaded.context_settings().get("max_chars") or 0)
    if limit > 0 and size > limit:
        return Refusal(
            ledger_mod.EXIT_BUDGET_EXHAUSTED,
            "the plan, the request and the decisions are %s chars: over review.context.max_chars (%s)"
            % (ws.fmt_int(size), ws.fmt_int(limit)),
        )
    return planned


def _design_approve(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    store: home_state.Store,
    args: Mapping[str, Any],
    env: Optional[Mapping[str, str]],
) -> Optional[Refusal]:
    refusal = human_gate_refusal(store, args.get("note"), env)
    if refusal:
        return refusal
    design = _design(workspace, state)
    if not design.plan_text:
        return Refusal(EXIT_REFUSED, "no plan to approve: run `design` first")
    bound = approval_round(workspace, design.data)
    if not bound.reported:
        if design_round_running(workspace, store):
            return Refusal(
                EXIT_REFUSED,
                "not recording an approval: the latest design round has no report yet -- it is still "
                "running. Wait for it, present its findings, and ask again.",
            )
        return Refusal(
            EXIT_REFUSED,
            "not recording an approval: the latest design round has no report yet -- it did not finish. "
            "Run `design review` again, present its findings, and ask again.",
        )
    # A round that ran to the end with no review is approved over as it is,
    # and said so: there is nothing to wait for, and a retry is the conductor's call.
    reviewed = design.of_current_plan is True and (bound.unreviewed or _round_reviewed(design.data))
    # Approving the plan the record already approves is the repair of its pin
    # (REWRITES): that approval is no reason to refuse, the rest of the final pass is.
    final = design_final_pass(workspace, loaded, state, design, rewriting=True)
    if not reviewed and final.get("state") != "done":
        return Refusal(
            EXIT_REFUSED,
            "no finished, complete design round reviewed this plan: run `design review` (or, after the "
            "last permitted round, revise the plan once with `design`)",
        )
    unsettled = _unsettled(design.data)
    if unsettled:
        return Refusal(
            EXIT_REFUSED,
            "untriaged or needs-investigation design findings (%s): triage them first" % ", ".join(unsettled),
        )
    return _questions_refusal(state, "not recording an approval")


def _triage_design(workspace: ws.Workspace, args: Mapping[str, Any]) -> Optional[Refusal]:
    data = ws.read_json(workspace.design_review().consolidated_json_path, {}) or {}
    if not isinstance(data, dict) or not data.get("snapshot"):
        return Refusal(EXIT_REFUSED, "no design round to triage: run `design review` first")
    status = args.get("status")
    if status not in TRIAGE_STATUSES or status == "needs-triage":
        return Refusal(EXIT_REFUSED, "--status must be accepted, rejected, duplicate or needs-investigation")
    if status == "accepted" and not str(args.get("note") or "").strip():
        return Refusal(EXIT_REFUSED, "an accepted finding needs --note: what the revision is to do about it")
    ids = [str(i) for i in args.get("ids") or []]
    if not ids:
        return Refusal(EXIT_REFUSED, "name the finding(s) to triage")
    known = {str(f.get("id")) for f in _findings(data)}
    for finding_id in ids:
        if finding_id.startswith("P"):
            return Refusal(EXIT_REFUSED, "%s is a pre-existing note, not a finding of the round" % finding_id)
        if finding_id not in known:
            return Refusal(EXIT_REFUSED, "%s is not a finding of the latest design round" % finding_id)
    return None


def last_writer(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The latest ``ok`` event of a writing stage (:data:`TESTED_WRITERS`), or None."""
    for event in reversed(state.get("events") or []):
        if isinstance(event, dict) and event.get("stage") in TESTED_WRITERS and event.get("status") == "ok":
            return event
    return None


def _test_run(state: Dict[str, Any]) -> Optional[Refusal]:
    if last_writer(state) is None:
        return Refusal(EXIT_REFUSED, "nothing to test: no implement or fix is recorded for this workflow")
    return None


def _stop_clear(
    workspace: ws.Workspace,
    store: home_state.Store,
    args: Mapping[str, Any],
    env: Optional[Mapping[str, str]],
) -> Optional[Refusal]:
    """``stop clear``'s rows: a stop to clear, then the human-gate checks. No scope stop refuses it."""
    if scope_stop_refusal(workspace, store) is None:
        return Refusal(EXIT_REFUSED, "no scope stop is recorded: there is nothing to clear")
    return human_gate_refusal(store, args.get("note"), env)


def check(
    stage: str,
    workspace: ws.Workspace,
    cast: Optional[Dict[str, Any]],
    loaded: LoadedConfig,
    store: home_state.Store,
    args: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[Refusal]:
    """Why ``stage`` may not run now, or None when it may.

    ``cast`` is what ``cast.load`` returned (None only for ``start``);
    ``args`` the command's own arguments where a row reads them (``note``,
    ``ids``, ``status``); ``env`` the environment a human gate is judged in
    (``os.environ`` by default). Reads, never writes.
    """
    found = evaluate(stage, workspace, cast, loaded, store, args, env)
    return found if isinstance(found, Refusal) else None


def evaluate(
    stage: str,
    workspace: ws.Workspace,
    cast: Optional[Dict[str, Any]],
    loaded: LoadedConfig,
    store: home_state.Store,
    args: Optional[Mapping[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Union[Refusal, DesignRound, None]:
    """:func:`check`, with what the row checked when the stage may run.

    For ``design_review`` that is the :class:`DesignRound` the row counted
    and held to the cap and ``max_chars``: the handler runs that very round
    (``stage_context.cast_and_checked``) -- a second read could find another
    plan, past the limits this one was checked against. None for the others.
    """
    if stage not in STAGES:
        raise ValueError("stage_gate does not know the stage %r" % stage)
    # The scope stop comes first, then the gate records, then the stage's own row;
    # ``stop clear`` alone is what a stop does not refuse.
    args = args or {}
    if stage == "stop_clear":
        return _stop_clear(workspace, store, args, env)
    refusal = scope_stop_refusal(workspace, store)
    if refusal:
        return refusal
    if stage == "start":
        return None  # start's own rows are start_refusal's
    if cast is None:
        return Refusal(EXIT_REFUSED, "no cast for workflow %s: run start first" % workspace.workflow)
    state = workspace.read_state()
    refusal = gate_record_refusal(workspace, store, state, REWRITES.get(stage))
    if refusal:
        return refusal
    if stage == "questions_ask":
        return _questions_ask(workspace, loaded, state)
    if stage == "design":
        return _design_run(workspace, loaded, state)
    if stage == "design_review":
        return _design_review(workspace, loaded, state, store)
    if stage == "design_approve":
        return _design_approve(workspace, loaded, state, store, args, env)
    if stage == "triage_design":
        return _triage_design(workspace, args)
    if stage == "test":
        return _test_run(state)
    return None  # questions record and answer: only their own arguments are left to check


def start_refusal(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    store: home_state.Store,
    request_text: str,
    resolution: Optional[cast_mod.Resolution] = None,
) -> Optional[Refusal]:
    """``start``'s rows, after :func:`check`'s scope stop: each exit 2.

    The workflow already has a cast; no request; no global ``tests.commands``
    (a project value is ignored and named); ``design.require_approval:
    false``; a seat problem, or a stage with no available seat (``resolution``,
    from ``cast.resolve``). A home inside the workspace is refused before
    this, by ``home_state.open_store``.
    """
    refusal = check("start", workspace, None, loaded, store)
    if refusal:
        return refusal
    if os.path.lexists(cast_mod.cast_path(workspace)):
        return Refusal(EXIT_REFUSED, "the workflow already has %s" % cast_mod.FILE)
    if not request_text.strip():
        return Refusal(EXIT_REFUSED, "no request: give the task with --request FILE (or - for stdin)")
    if not loaded.tests_settings().commands:
        lines = ["no tests.commands in the global config: `test` would have nothing to run"]
        lines += [
            w for w in project_ignored_warnings(loaded) if w.startswith((TESTS_COMMANDS + ":", TESTS + ":"))
        ]
        return Refusal(EXIT_REFUSED, "\n".join(lines))
    if approval_mod.requirement(loaded.design_settings().get("require_approval")) == "refused":
        return Refusal(EXIT_REFUSED, approval_mod.APPROVAL_OFF_REFUSAL)
    if resolution is not None and resolution.problems:
        return Refusal(EXIT_REFUSED, "the cast cannot be resolved:\n" + "\n".join(resolution.problems))
    return None
