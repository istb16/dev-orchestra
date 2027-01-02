"""The one place that decides whether a stage may run now, and with which exit if not.

Every stage command asks :func:`check` first -- and a detached stage worker
asks it again before it runs -- so the order of the pipeline is written once,
and no two handlers can disagree about the same state. It reads only what the
stages record (the event stages, the approval, the questions, the design
review's report), the final-pass rules of ``round_state``, ``home_state`` (gate
digests, the scope stop, the live markers) and the design review's job records.
While a run is live, ``design approve``, ``accept`` and ``task accept`` also
read what says whose it is (``peers.split_live``): the home's worktree
registry, the registered Projects' records and the main checkout's
configuration. It writes nothing, launches nothing and runs no git: a refused
stage leaves ``state.json`` as it was.

Every gated stage is refused first, with exit 10, while a scope stop is
recorded -- in ``state.json`` or in the home, so deleting one of the two by
hand does not lift it -- and then, with exit 2, when a gate record in
``state.json`` differs from its digest in the home (it was written or edited
by something other than its handler). The one exception is the record the
gate command itself rewrites: ``design approve`` is not refused over a
``design_approval`` whose write was cut short, since rewriting it is the
repair (``approval.record`` pins before it writes), nor over the re-check of
a delegated approval, which it writes again too. Until a human approves, that
re-check holds the stages after the plan (:func:`recheck_refusal`).

What a handler needs to agree with its row is computed here, by one
function both call, not worked out twice: the design round a ``design
review`` would run (:func:`design_round`, which also returns the texts its
digest was taken of; :func:`evaluate` hands the handler the very round the
row checked, to freeze) and the round an approval is given over
(:func:`approval_round`).

The rows are the design half: ``start``, ``questions *``, ``design``, ``design
review``, ``design delegate`` (no human gate: the rules and the approver give
it, ``delegation``), ``design approve`` and ``triage --design``; and the code
half: ``implement`` and the ``unit`` a stage worker runs for it, ``test``,
``review``, ``triage``, ``triage --confirm``, ``fix``, ``accept`` and ``stop
clear``. ``stop clear`` is the one row a scope stop does not refuse -- it is
how a human lifts it -- and it shares the human-gate checks
(:func:`human_gate_refusal`) with ``triage --confirm``, and with ``design
approve`` and ``accept``, which alone do not wait for the runs of a Project's
other tasks. The test events are pinned in the home as the approval is
(:data:`TEST_EVENTS`), and ``test`` is the command that rewrites them;
``accept`` rewrites the acceptance. ``cast set`` is refused once the workflow
is accepted; the rest of its checks are its handler's (``cast_cmd``).

Under ``gates.level: A`` alone the human answers for two things more, each
missing one exit 5: the cast shown with the plan (:func:`cast_refusal`, in
the ``implement``, ``review`` and ``fix`` rows), and the triage before each
``fix`` (:func:`triage_unconfirmed`).

"Runs no git" holds for everything read before a row's own checks: the scope
stop, the gate records and the design half. The rows of ``review`` and
``accept`` compare the working tree with the trees the tests and the reviews
ran on, which only git can write (``workspace.write_tree``): they ask it only
after the stop was found absent, and still write nothing a later stage reads.
The round a ``review`` would run is computed here as the design round is
(:func:`code_round`), and handed to the handler, so the cap it was refused
at and the iteration it records cannot differ.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Tuple, Union

from . import acceptance as acceptance_mod
from . import approval as approval_mod
from . import cast as cast_mod
from . import (
    casting,
    fix_states,
    git_pointers,
    handoffs,
    home_state,
    host,
    miniyaml,
    next_steps,
    pipeline,
    review_tests,
    round_state,
    stop_kinds,
    units_merge,
)
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import questions as questions_mod
from . import units as units_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .config import LoadedConfig, validate_loaded
from .config_paths import global_config_path, shown_location
from .config_policy import file_warnings, project_ignored_warnings
from .config_trust import (
    TESTS,
    TESTS_COMMANDS,
    TESTS_REPOSITORIES,
)
from .console import plain
from .review_common import OUTSIDE_RANGE, TRIAGE_STATUSES, accepted_findings
from .review_consolidation import next_iteration, review_lineage, unresolved_blocking
from .review_snapshot import ReviewError, design_digest, same_snapshot, snapshot_stamp

#: Exit codes a refusal carries.
EXIT_REFUSED = 2
EXIT_SCOPE_STOP = 10

#: The stages this module gates (``pipeline.TABLE``'s gate rows).
STAGES = pipeline.GATES


#: The only stages a range or sweep workflow has after its round: it ends with triage.
RANGE_STAGES = ("triage",)

#: Where ``start`` keeps the request the workflow answers.
REQUEST_FILE = "request.md"

#: The record of every ``test`` and ``re-test`` event, as the home pins it.
TEST_EVENTS = "test_events"

#: Where ``state.json`` keeps the human's yes to the triage before a fix (``triage --confirm``,
#: ``gates.level: A``), and the stage of its run-log event.
TRIAGE_CONFIRMATION = "triage_confirmation"

#: The gate records of ``state.json`` the home pins (``home_state.record_gate``):
#: the approval, the triage's confirmation, the acceptance, the test events
#: (:func:`gate_value`), and the fix stop and the re-check, whose removal by
#: hand is refused as an edit is.
GATE_RECORDS = (
    approval_mod.STAGE,
    TRIAGE_CONFIRMATION,
    "workflow_acceptance",
    TEST_EVENTS,
    stop_kinds.FIX_STOP,
    stop_kinds.RECHECK,
)

#: Findings that block a design approval, a new revision, or a fix.
UNSETTLED = ("needs-triage", "needs-investigation")

#: The command that settles the design round's findings; the code round's is ``triage``.
_TRIAGE_DESIGN = "triage --design"


class Refusal(NamedTuple):
    """Why a stage may not run, and the exit it is refused with."""

    exit: int
    message: str
    #: Whether another command is the next step now, which ``next.json`` must say although nothing ran.
    moved: bool = False
    #: What else the human is to be told, each said as a warning after the message.
    warnings: Tuple[str, ...] = ()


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


#: The stages a fix stop holds: those that would build on the fix nobody has vouched for.
FIX_STOPPED = ("implement", "test", "review", "fix", "accept")


def fix_stop_refusal(state: Mapping[str, Any]) -> Optional[Refusal]:
    """Exit 10 while this workflow's fix check needs the human (``state["fix_stop"]``)."""
    found = stop_kinds.read_fix_stop(state)
    return None if found is None else Refusal(EXIT_SCOPE_STOP, found.note)


#: The stages the re-check of a delegated approval holds. Not ``unit``: its own batch set it pending.
RECHECK_HELD = ("implement", "test", "review", "fix", "accept")


def recheck_text(workspace: ws.Workspace, found: stop_kinds.Recheck) -> str:
    """What the human is shown of a re-check that holds: what was found, the diff, and the two choices."""
    plan = workspace.relative(workspace.plan_path)
    if found.status == stop_kinds.RECHECK_FAILED:
        lines = [
            "the approver approved %s, but what was changed under it touches files only a human may "
            "approve:" % plan
        ]
    else:
        lines = [
            "the approver approved %s, but a run under it ended before what it changed could be checked"
            % plan
        ]
    lines += ["  %s" % plain(path) for path in found.matched]
    lines.append("see what was changed with: %s" % "; ".join(found.diffs or ("git status", "git diff HEAD")))
    lines += [
        "show the human the plan and that change, and ask which they want:",
        '  - approve it and go on: `design approve --note "<their words>"`',
        "  - leave it unapproved and start a new run (nothing is removed automatically)",
    ]
    return "\n".join(lines)


def recheck_refusal(workspace: ws.Workspace, state: Mapping[str, Any]) -> Optional[Refusal]:
    """Exit 5 while the re-check of a delegated approval is pending or failed (``state["design_recheck"]``).

    Only a human's ``design approve`` ends it: with their approval in force
    the record no longer holds anything, and stays as it is.
    """
    found = stop_kinds.read_recheck(state)
    if found is None or not found.holds:
        return None
    approved = state.get(approval_mod.STAGE)
    if isinstance(approved, dict) and not approval_mod.delegated(approved):
        return None
    return Refusal(approval_mod.EXIT_APPROVAL_REQUIRED, recheck_text(workspace, found))


def _owed_check_refusal(state: Mapping[str, Any]) -> Optional[Refusal]:
    """Exit 2 while the last fix's check has not been made (``fix_states.owed_check``)."""
    if fix_states.owed_check(state) is None:
        return None
    return Refusal(EXIT_REFUSED, "the last fix has not been checked: run `test`, which checks it first")


#: The gate record each gate command rewrites, which its own check leaves out.
REWRITES: Mapping[str, str] = {
    "design_approve": approval_mod.STAGE,
    "triage_confirm": TRIAGE_CONFIRMATION,
    "test": TEST_EVENTS,
    "accept": acceptance_mod.STAGE,
}


def recorded_tests(state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every ``test`` and ``re-test`` event of ``state``, in order."""
    return [e for e in _events(state) if e.get("stage") in pipeline.TEST_STAGES]


def gate_value(state: Dict[str, Any], name: str) -> Any:
    """The gate record ``name`` as ``state.json`` holds it; None when there is none.

    The approval and the acceptance are keys of their own. The test events
    are pinned as their list, so editing a test's status in the run log --
    or adding one by hand -- refuses the later stages as an edited approval
    does.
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
    Every other stage still is. ``design approve`` rewrites the re-check's
    record as well as its own. Nor is a fix stop refused for a missing pin
    its check could not write, and said so in the record (``pinned: false``).
    """
    rewritten = (rewriting, stop_kinds.RECHECK) if rewriting == approval_mod.STAGE else (rewriting,)
    for name in GATE_RECORDS:
        if name in rewritten:
            continue
        value = gate_value(state, name)
        unpinned = isinstance(value, dict) and value.get(stop_kinds.PINNED) is False
        if name == stop_kinds.FIX_STOP and unpinned:
            digests = home_state.gate_digests(store, workspace.workflow)
            if name not in digests:
                continue
        problem = home_state.gate_problem(store, workspace.workflow, name, value)
        if problem:
            if name == stop_kinds.FIX_STOP:  # no stage rewrites it: the human's word is the way out
                problem += "; only `stop clear --note` lifts it"
            elif name == stop_kinds.RECHECK:
                problem += "; only a human's `design approve --note` writes it again"
            return Refusal(EXIT_REFUSED, problem)
    return None


def recorded_fix_stop(workspace: ws.Workspace, store: home_state.Store) -> Optional[stop_kinds.FixStop]:
    """The fix stop in ``state.json``, or an unknown one when only its pin in the home is left.

    Its key was removed by hand then: the stop still holds.
    """
    found = stop_kinds.read_fix_stop(workspace.read_state())
    if found is None and stop_kinds.FIX_STOP in home_state.gate_digests(store, workspace.workflow):
        return stop_kinds.FixStop(stop_kinds.UNKNOWN, "its report")
    return found


def fix_stopped(
    workspace: ws.Workspace, store: home_state.Store
) -> Iterator[Tuple[ws.Workspace, stop_kinds.FixStop]]:
    """Each workflow of ``workspace``'s container that holds a fix stop, and the stop."""
    for name in workflow_mod.names(workspace.container):
        other = ws.Workspace(workspace.root, workspace.container, name)
        stop = recorded_fix_stop(other, store)
        if stop is not None:
            yield other, stop


def human_gate_refusal(
    store: home_state.Store,
    note: Any,
    env: Optional[Mapping[str, str]] = None,
    asking: Optional[ws.Workspace] = None,
) -> Optional[Refusal]:
    """The checks every human gate makes, in order.

    The note is required and one line; a launched role's environment is
    refused -- what marks one is ``host.role_marks``'s to say; any live
    marker refuses (read only: dead markers are left for the next hold to
    prune).

    ``design approve``, ``accept`` and ``task accept`` give the workspace
    ``asking``: they concern one worktree, so a Project's task does not wait
    for the runs of its other tasks (``peers.split_live``). The handler names
    those once its gate passed (``peers.note_passed_over``). Every other gate
    waits for every run.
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
    if live and asking is not None:
        # lazy: `hooks` and `--version` load this module, and no records
        from . import peers

        live = peers.split_live(store, live, asking)[0]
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


def cast_shown(cast: Mapping[str, Any]) -> str:
    """The digest of what the human's yes to the cast covers: the host's choices, the ceiling, and the
    word to go on over it. A cut of the CLI's own is none of them, so it does not ask the human again."""
    return home_state.digest_of(
        {
            "host": cast.get("host") or [],
            "ceiling": cast.get("ceiling"),
            "infeasible_ack": cast.get("infeasible_ack"),
        }
    )


def _shown_under(level: str, cast: Optional[Mapping[str, Any]]) -> Optional[str]:
    """What ``approval.current`` compares: :func:`cast_shown` under level A, None under any other."""
    return cast_shown(cast) if cast is not None and level == approval_mod.CAST_LEVEL else None


def _design(
    workspace: ws.Workspace,
    state: Dict[str, Any],
    *,
    level: str,
    cast: Optional[Mapping[str, Any]] = None,
) -> _Design:
    """``level`` is the ``gates.level`` in force, which the approval's state depends on; ``cast`` is given
    by a caller that asks whether the approval still covers it."""
    data = design_report(workspace)
    plan_text, digest = approval_mod.read_plan(workspace)
    of_current = approval_mod.findings_of_current_plan(workspace, plan_text, state) if plan_text else None
    shown = _shown_under(level, cast)
    info = approval_mod.current(
        workspace,
        True,
        asking=True,
        state=state,
        level=level,
        cast_shown=shown,
        review_owed=cast is not None and review_first(workspace, state, cast) is not None,
    )
    return _Design(data, plan_text, digest, of_current, info)


#: What :func:`design_final_pass` is given, for a stage that asks it after the
#: gate let it run (``design`` notes the one unreviewed revision it wrote).
design_view = _design


def design_report(workspace: ws.Workspace) -> Dict[str, Any]:
    """The design review's consolidated report, or ``{}`` when no round has one."""
    return ws.read_object(workspace.design_review().consolidated_json_path) or {}


def _events(state: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [e for e in state.get("events") or [] if isinstance(e, dict)]


def _snapshot(data: Mapping[str, Any]) -> Dict[str, Any]:
    """What the report ``data`` says of the snapshot its latest round ran on."""
    found = data.get("snapshot")
    return found if isinstance(found, dict) else {}


def _findings(data: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [f for f in data.get("findings") or [] if isinstance(f, dict)]


def unsettled(data: Mapping[str, Any]) -> List[str]:
    """The ids of the findings of the report ``data`` still to triage (:data:`UNSETTLED`)."""
    return [str(f.get("id")) for f in _findings(data) if f.get("triage", "needs-triage") in UNSETTLED]


def _unsettled_refusal(data: Mapping[str, Any], command: str = "triage") -> Optional[Refusal]:
    """Exit 2 while the report ``data`` has findings ``command`` has not settled."""
    ids = unsettled(data)
    if not ids:
        return None
    return Refusal(
        EXIT_REFUSED,
        "untriaged or needs-investigation %sfindings (%s): triage them first, with `%s`"
        % ("design " if command == _TRIAGE_DESIGN else "", ", ".join(ids), command),
    )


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


def round_statuses(data: Dict[str, Any]) -> List[Any]:
    """The statuses of the seats of the report's latest round, read by the snapshot they ran on."""
    snapshot = _snapshot(data)
    stamp = snapshot_stamp(snapshot)
    runs = [r for r in data.get("reviewers") or [] if isinstance(r, dict)]
    return [r.get("status") for r in runs if r.get("snapshot") == stamp]


def _round_reviewed(data: Dict[str, Any]) -> bool:
    """Whether the report's round finished with every seat of it ``ok`` (none partial)."""
    snapshot = _snapshot(data)
    if not snapshot.get("round_id") or snapshot.get("unreviewed_round"):
        return False
    statuses = round_statuses(data)
    return bool(statuses) and "partial" not in statuses and "ok" in statuses


def round_stands(workspace: ws.Workspace, design: _Design) -> bool:
    """Whether the latest design round is one the plan as it is can be approved over."""
    return design.of_current_plan is True and (
        approval_round(workspace, design.data).unreviewed or _round_reviewed(design.data)
    )


def _round_retryable(data: Dict[str, Any]) -> bool:
    """Whether the latest round is no completed review: every seat of it failed or was partial.

    Such a round may run again on the same plan, in the same iteration
    (``review.next_iteration`` keeps the count for the same snapshot): what
    failed was the reviewers, not the plan, and a provider outage must not
    cost a revision. A round with one ``ok`` seat is a review, and a re-run
    of it is refused as before.
    """
    snapshot = _snapshot(data)
    if snapshot.get("unreviewed_round"):
        return True
    statuses = round_statuses(data)
    return bool(statuses) and "ok" not in statuses


def design_final_pass(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    design: _Design,
    rewriting: bool = False,
) -> Dict[str, Any]:
    """``round_state.design_final_pass_from`` over this workflow's records.

    One addition: after the last permitted round, its one revision is ``done``
    -- approved without re-review -- whether or not that round had blocking
    findings. ``round_state``'s rule gives no state at all without one, which
    left a revision answering only accepted low findings with neither a review
    nor an approval to go to.

    ``rewriting``: asked by ``design approve``, which writes the approval
    again (:data:`REWRITES`). The approval already recorded for this plan is
    then no exit of the final pass -- approving it again is the repair of its
    pin -- while every other exit stands. ``status`` and the other readers
    leave it False, and see that approval as ``approved``.
    """
    events = _events(state)
    book = ledger_mod.book_of(workspace, loaded)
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
    design: _Design,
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

    ``design`` is :func:`_design`'s view. ``ReviewError`` with no plan.
    """
    scope = workspace.design_review()
    request = request_path(workspace)
    if not os.path.isfile(request):
        request = ""
    decisions = questions_mod.decisions_text(state)
    plan_text, request_text, digest = design_digest(scope, scope.plan_path, request, decisions)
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


# --------------------------------------------------------------------------- the design review skipped

#: The states of :func:`design_review_skip`.
SKIPPED = next_steps.SKIPPED
PENDING = next_steps.PENDING
OWED = next_steps.OWED

#: The reason of a review owed with no ``review.design.enabled: false`` recorded.
REQUIRED = "required"


class DesignSkip(NamedTuple):
    """Whether this plan needs a design review, and why."""

    state: str
    #: What follows "design review: " on a screen.
    reason: str

    @property
    def line(self) -> str:
        """The line a screen shows; "" when the setting has no part in it."""
        return "" if self.reason == REQUIRED else "design review: %s" % self.reason


def skipped(skip: Mapping[str, Any]) -> DesignSkip:
    """The state of a design review the recorded setting ``skip`` skipped."""
    return DesignSkip(SKIPPED, "skipped by %s" % casting.skip_setting(skip))


def design_review_skip(
    workspace: ws.Workspace,
    state: Dict[str, Any],
    cast: Mapping[str, Any],
    plan_sha256: Optional[str] = None,
) -> DesignSkip:
    """Whether ``review.design.enabled: false`` skips the design review of the plan (``plan_sha256``, else
    the one on disk): the one answer every screen and gate reads.

    :data:`OWED`: the review must run. :data:`PENDING`: the casting points have not judged this request
    and this plan yet; ``design approve`` applies the plan's again before it asks. :data:`SKIPPED`: no
    review is needed, and only a human approves the plan.
    """
    skip = casting.recorded_skip(cast)
    if skip is None:
        return DesignSkip(OWED, REQUIRED)
    setting = casting.skip_setting(skip)

    def owed(why: str) -> DesignSkip:
        return DesignSkip(OWED, "required although %s: %s" % (setting, why))

    # The danger first: ``design review`` marks every round it runs as asked for.
    why = casting.danger(cast, casting.DESIGN_REVIEW)
    if why is not None:
        return owed("the change is dangerous, %s" % why)
    if casting.round_asked(cast):
        return owed("it was asked for")
    pre, post = casting.point_of(cast, casting.PRE), casting.point_of(cast, casting.POST)
    judged = casting.pre_inputs(ws.read_text(request_path(workspace)), questions_mod.decisions_text(state))
    if pre and pre.get("inputs_sha256") != judged:
        return owed("the request or its answers changed after they were judged")
    if plan_sha256 is None:
        plan_sha256 = approval_mod.read_plan(workspace)[1]
    if not pre or not post or post.get("plan_sha256") != (plan_sha256 or None):
        return DesignSkip(PENDING, "not required by %s unless the change turns out dangerous" % setting)
    unclear = casting.untold(cast)
    if (
        unclear is None
        and casting.small_change(cast)
        and not casting.rule_matches(cast, casting.POST, casting.SMALL_PLAN)
    ):
        unclear = "the plan is not one of at most %d code files" % casting.SMALL_PLAN_FILES
    return skipped(skip) if unclear is None else owed(unclear)


def small_change_stands(skip: Optional[DesignSkip], cast: Mapping[str, Any]) -> bool:
    """Whether the plan of ``design --from`` needs no design review: ``design delegate`` may approve it."""
    return skip is not None and skip.state == SKIPPED and casting.small_change(cast)


def approval_skip(
    workspace: ws.Workspace,
    state: Dict[str, Any],
    cast: Mapping[str, Any],
    plan_sha256: Optional[str] = None,
) -> Optional[DesignSkip]:
    """:func:`design_review_skip` where an approval rests on it: the setting is recorded and no design
    round exists. None otherwise: the round answers, or its lack refuses."""
    rounds = approval_mod.design_round(workspace) or design_report(workspace).get("snapshot")
    if casting.recorded_skip(cast) is None or rounds:
        return None
    return design_review_skip(workspace, state, cast, plan_sha256)


def review_first(
    workspace: ws.Workspace, state: Dict[str, Any], cast: Mapping[str, Any]
) -> Optional[DesignSkip]:
    """Why the recorded approval, given because the design review was skipped, no longer holds: the plan
    needs that review after all, whatever the cause. None while it holds.

    Only before code is recorded: after it the plan is no longer revised, and the approval is judged as
    any other is.
    """
    if approval_mod.review_skipped(state) is None or implement_recorded(state):
        return None
    skip = approval_skip(workspace, state, cast)
    return skip if skip is not None and skip.state == OWED else None


def design_reviewed(state: Mapping[str, Any]) -> bool:
    """Whether a design round of this workflow ever came back with a review."""
    return any(
        isinstance(run, dict) and run.get("status") in ("ok", "partial")
        for event in _events(state)
        if event.get("stage") == pipeline.CAST_EVENTS[casting.DESIGN_REVIEW]
        for run in event.get("reviewers") or []
    )


# --------------------------------------------------------------------------- the rows


def _approval_of(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], cast: Mapping[str, Any]
) -> Dict[str, Any]:
    """The approval's state for a stage that leaves level A's cast to :func:`cast_refusal`."""
    owed, level = review_first(workspace, state, cast) is not None, loaded.gate_level()
    return approval_mod.current(workspace, True, asking=True, state=state, level=level, review_owed=owed)


def _questions_ask(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], cast: Mapping[str, Any]
) -> Optional[Refusal]:
    info = _approval_of(workspace, loaded, state, cast)
    if info["state"] == "approved":
        return Refusal(EXIT_REFUSED, "the plan is approved: no more questions are asked for it")
    rounds = questions_mod.architect_rounds(questions_mod.read(state))
    limit = loaded.design_settings().get("max_question_rounds")
    if questions_mod.cap_reached({"architect_rounds": rounds, "max_rounds": limit}):
        return Refusal(EXIT_REFUSED, questions_mod.cap_line(rounds, limit))
    return None


def implement_recorded(state: Mapping[str, Any]) -> bool:
    """Whether this workflow has run an implementer, or holds the re-check of a run under a delegated
    approval."""
    implemented = any(e.get("stage") == "implementer" for e in _events(state))
    return implemented or stop_kinds.read_recheck(state) is not None


def _design_run(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], given: bool = False
) -> Optional[Refusal]:
    """``given``: ``design --from``, which runs no architect, so it waits for no round of its questions
    and spends no attempt."""
    refusal = _questions_refusal(state, "refusing to run the architect")
    if refusal:
        return refusal
    if not given and questions_mod.round_owed(loaded, workspace):
        return Refusal(
            EXIT_REFUSED,
            "design.ask_questions asks for the architect's questions before the first plan: run "
            "`questions ask` first",
        )
    design = _design(workspace, state, level=loaded.gate_level())
    refusal = _unsettled_refusal(design.data, _TRIAGE_DESIGN)
    if refusal:
        return refusal
    # Whatever was approved since: code written under this plan is never put under another one.
    if implement_recorded(state):
        return Refusal(
            EXIT_REFUSED,
            "implement is recorded for this workflow: its plan is no longer revised; start a new run for "
            "another plan",
        )
    if given:
        return None
    book = ledger_mod.book_of(workspace, loaded)
    reasons = book.check("architect")
    if reasons:
        return Refusal(ledger_mod.EXIT_BUDGET_EXHAUSTED, "budget spent: %s" % "; ".join(reasons))
    return None


def _design_round_refusal(loaded: LoadedConfig, design: _Design, planned: DesignRound) -> Optional[Refusal]:
    """Why the plan gets no other round: it had one, or the cap is reached."""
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
    return None


def design_round_closed(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    store: home_state.Store,
    design: _Design,
) -> bool:
    """Whether ``design review`` would refuse another round of the plan as it is, for the proposal."""
    if not design.plan_text:
        return False
    try:
        planned = design_round(workspace, state, store, design)
    except ReviewError:
        return False
    return _design_round_refusal(loaded, design, planned) is not None


def _design_review(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], store: home_state.Store
) -> Union[Refusal, DesignRound]:
    """The refusal, or the round the row let run -- which the handler then runs (:func:`evaluate`)."""
    design = _design(workspace, state, level=loaded.gate_level())
    if not design.plan_text:
        return Refusal(EXIT_REFUSED, "no plan to review: run `design` first")
    try:
        planned = design_round(workspace, state, store, design)
    except ReviewError as exc:
        return Refusal(EXIT_REFUSED, str(exc))
    refusal = _design_round_refusal(loaded, design, planned)
    if refusal:
        return refusal
    spent = ledger_mod.book_of(workspace, loaded).runtime_refusal()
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
    cast: Mapping[str, Any],
    args: Mapping[str, Any],
    env: Optional[Mapping[str, str]],
) -> Optional[Refusal]:
    """With no design round at all and ``review.design.enabled: false`` recorded, whether one is needed is
    left to the handler: it judges an edited plan again first (``cast_points.approve_point``)."""
    refusal = human_gate_refusal(store, args.get("note"), env, asking=workspace)
    if refusal:
        return refusal
    design = _design(workspace, state, level=loaded.gate_level())
    if not design.plan_text:
        return Refusal(EXIT_REFUSED, "no plan to approve: run `design` first")
    bound = approval_round(workspace, design.data)
    skip = approval_skip(workspace, state, cast)
    if not bound.reported or skip is not None:
        if design_round_running(workspace, store):
            return Refusal(
                EXIT_REFUSED,
                "not recording an approval: the latest design round has no report yet -- it is still "
                "running. Wait for it, present its findings, and ask again.",
            )
    if not bound.reported:
        return Refusal(
            EXIT_REFUSED,
            "not recording an approval: the latest design round has no report yet -- it did not finish. "
            "Run `design review` again, present its findings, and ask again.",
        )
    # A round that ran to the end with no review is approved over as it is,
    # and said so: there is nothing to wait for, and a retry is the conductor's call.
    reviewed = round_stands(workspace, design)
    # Approving the plan the record already approves is the repair of its pin
    # (REWRITES): that approval is no reason to refuse, the rest of the final pass is.
    final = design_final_pass(workspace, loaded, state, design, rewriting=True)
    # Under level A the cast may be all that changed since: the human said yes to this very plan, after
    # the last permitted round, and code written under it must not leave them no way to say it again.
    # ``design`` was read without the cast, so any other change since is what its state says.
    again = loaded.gate_level() == approval_mod.CAST_LEVEL and design.approval.get("state") == "approved"
    if skip is None and not reviewed and not again and final.get("state") != "done":
        return Refusal(
            EXIT_REFUSED,
            "no finished, complete design round reviewed this plan: run `design review` (or, after the "
            "last permitted round, revise the plan once with `design`)",
        )
    unsettled_findings = _unsettled_refusal(design.data, _TRIAGE_DESIGN)
    return unsettled_findings or _questions_refusal(state, "not recording an approval")


def delegation_open(
    loaded: LoadedConfig,
    state: Mapping[str, Any],
    plan_sha256: str,
    review: str = OWED,
    small_change: bool = False,
) -> bool:
    """Whether ``design delegate`` may still approve this plan, for the proposal: at the level that
    delegates, with no approver started on the plan and no code written. Never a plan whose design
    review is skipped, or may be (``review``, a :class:`DesignSkip` state): a human approves that one,
    unless it is ``design --from``'s (``small_change``)."""
    return (
        loaded.gate_level() == approval_mod.DELEGATING_LEVEL
        and (review == OWED or (review == SKIPPED and small_change))
        and bool(plan_sha256)
        and not approval_mod.attempt_of(state, plan_sha256).get("launched")
        and not implement_recorded(state)
    )


def _design_delegate(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], cast: Mapping[str, Any]
) -> Optional[Refusal]:
    """What must be done, or is done, before the bar is asked; what the bar itself decides is exit 5.

    A plan whose design review is skipped, or may be, goes on to the bar, which leaves it to the human
    unless it is ``design --from``'s.

    Over an implementer's run or its re-check the handler answers, with exit
    5: the human alone approves a plan code was written under, and a refusal
    here would leave ``next.json`` as it is. Over a delegated approval in
    force with no code written it answers too, with exit 0 and no run: a
    ``design delegate`` killed after it recorded left ``next.json`` behind.
    """
    level = loaded.gate_level()
    if level != approval_mod.DELEGATING_LEVEL:
        return Refusal(
            EXIT_REFUSED,
            "gates.level is %s: only level %s delegates a design approval; ask the human and run "
            "`design approve`" % (level, approval_mod.DELEGATING_LEVEL),
        )
    design = _design(workspace, state, level=level, cast=cast)
    if not design.plan_text:
        return Refusal(EXIT_REFUSED, "no plan to approve: run `design` first")
    recheck = stop_kinds.read_recheck(state)
    if design.approval.get("state") == "approved" and not (recheck is not None and recheck.holds):
        if approval_mod.delegated(state.get(approval_mod.STAGE)) and not implement_recorded(state):
            return None
        return Refusal(EXIT_REFUSED, "this plan is already approved")
    if implement_recorded(state):
        return None
    if not approval_round(workspace, design.data).reported:
        return Refusal(EXIT_REFUSED, "the latest design round has no report yet: run `design review`")
    skip = approval_skip(workspace, state, cast)
    unowed = skip is not None and skip.state != OWED
    if not unowed and not (design.of_current_plan is True and _round_reviewed(design.data)):
        if design_final_pass(workspace, loaded, state, design).get("state") != "done":
            return Refusal(
                EXIT_REFUSED,
                "no finished, complete design round reviewed this plan: run `design review`",
            )
    unsettled_findings = _unsettled_refusal(design.data, _TRIAGE_DESIGN)
    return unsettled_findings or _questions_refusal(state, "not delegating the approval")


def _decision_refusal(args: Mapping[str, Any], answer: str) -> Optional[Refusal]:
    """Exit 2 unless ``--status`` is one a round of either sort takes, with the note ``answer`` (the
    revision or the fix) needs of an accepted finding."""
    status = args.get("status")
    if status not in TRIAGE_STATUSES or status == "needs-triage":
        return Refusal(EXIT_REFUSED, "--status must be accepted, rejected, duplicate or needs-investigation")
    if status == "accepted" and not str(args.get("note") or "").strip():
        why = "an accepted finding needs --note: what the %s is to do about it" % answer
        return Refusal(EXIT_REFUSED, why)
    return None


def _named_refusal(args: Mapping[str, Any], data: Mapping[str, Any], sort: str) -> Optional[Refusal]:
    """Exit 2 unless the ids name findings of the report ``data``, of the latest ``sort`` round."""
    ids = [str(i) for i in args.get("ids") or []]
    if not ids:
        return Refusal(EXIT_REFUSED, "name the finding(s) to triage")
    known = {str(f.get("id")) for f in _findings(data)}
    for finding_id in ids:
        if finding_id.startswith("P"):
            return Refusal(EXIT_REFUSED, "%s is a pre-existing note, not a finding of the round" % finding_id)
        if finding_id not in known:
            return Refusal(EXIT_REFUSED, "%s is not a finding of the latest %s round" % (finding_id, sort))
    return None


def _triage_design(workspace: ws.Workspace, args: Mapping[str, Any]) -> Optional[Refusal]:
    data = design_report(workspace)
    if not data.get("snapshot"):
        return Refusal(EXIT_REFUSED, "no design round to triage: run `design review` first")
    return _decision_refusal(args, "revision") or _named_refusal(args, data, "design")


def last_writer(state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The latest ``ok`` event of a writing stage (:data:`pipeline.WRITING_EVENTS`), or None."""
    for event in reversed(_events(state)):
        if event.get("stage") in pipeline.WRITING_EVENTS and event.get("status") == "ok":
            return event
    return None


def written_for(plan_sha256: str, state: Dict[str, Any]) -> Dict[str, Any]:
    """The fields of an ``implementer`` event that say what it carried out: the plan, and the answers."""
    return {
        "plan_sha256": plan_sha256 or None,
        "decisions_sha256": questions_mod.decisions_digest(state),
    }


def units_left(workspace: ws.Workspace) -> List[str]:
    """The units of the plan that are not merged, once any of them was started."""
    digest, found, _ = _plan_units(workspace)
    entries = units_mod.records(units_mod.load_state(workspace), digest)
    return [u.name for u in found if entries and units_mod.status_of(entries, u.name) != units_mod.MERGED]


def written(workspace: ws.Workspace, state: Dict[str, Any]) -> bool:
    """Whether the code of this plan, under these answers, is in the working tree.

    The latest ``ok`` implementer run carried out both (:func:`written_for`;
    an event that does not say is of another plan), and no unit is left to merge.
    """
    digest, found, problem = _plan_units(workspace)
    ran = next(
        (
            event
            for event in reversed(_events(state))
            if event.get("stage") == "implementer" and event.get("status") == "ok"
        ),
        None,
    )
    wanted = written_for(digest, state)
    if ran is None or any(key not in ran or ran[key] != value for key, value in wanted.items()):
        return False
    entries = units_mod.records(units_mod.load_state(workspace), digest)
    return not problem and all(units_mod.status_of(entries, u.name) == units_mod.MERGED for u in found)


def _test_run(state: Dict[str, Any]) -> Optional[Refusal]:
    if last_writer(state) is None:
        return Refusal(EXIT_REFUSED, "nothing to test: no implement or fix is recorded for this workflow")
    return None


#: The most ``implement --repair`` runs between two passing tests: what two runs did not repair is the
#: human's to look at.
MAX_REPAIRS = 2

#: The exits of a command that did not start, which no change to the code repairs.
_NOT_STARTED = (126, 127)


def repair_refused(workspace: ws.Workspace, state: Dict[str, Any]) -> str:
    """Why ``implement --repair`` may not run now; "" when it may.

    The last ``test`` failed by a command that ran to its end, on the tree
    as it is now, and the code is whole. A test that timed out, did not
    start or rewrote the tree is the human's.
    """
    tests = recorded_tests(state)
    last = tests[-1] if tests else None
    if last is None or last.get("status") != "failed":
        return "the last test did not fail"
    commands = last.get("commands")
    ended = commands[-1] if isinstance(commands, list) and commands else None
    if last.get("tree_after") or not isinstance(ended, dict) or ended.get("status") != "failed":
        return "the last test failed by changing the working tree, not by a command"
    if ended.get("timed_out") or ended.get("exit_code") in _NOT_STARTED:
        return "the last test's command did not run to its end"
    if units_left(workspace):
        return "units of the plan are left to merge"
    repairs = 0
    for event in reversed(_events(state)):
        if event.get("stage") in pipeline.TEST_STAGES and event.get("status") == "ok":
            break
        if event.get("stage") == "implementer" and event.get("repair"):
            repairs += 1
    if repairs >= MAX_REPAIRS:
        return "%d repairs in a row did not make the tests pass" % repairs
    tree = review_tests.tree_detail(workspace.root).get("tree") or ""
    if review_tests.tested_status(workspace, tree) != "failed":
        return "the working tree changed since the last test: run `test` first"
    return ""


def _stop_clear(
    workspace: ws.Workspace,
    store: home_state.Store,
    args: Mapping[str, Any],
    env: Optional[Mapping[str, str]],
) -> Optional[Refusal]:
    """``stop clear``'s rows: a stop of either sort to clear, then the human-gate checks.

    No stop refuses it.
    """
    if scope_stop_refusal(workspace, store) is None and recorded_fix_stop(workspace, store) is None:
        return Refusal(EXIT_REFUSED, "no scope stop is recorded: there is nothing to clear")
    return human_gate_refusal(store, args.get("note"), env)


# --------------------------------------------------------------------------- the code half


def code_report(workspace: ws.Workspace) -> Dict[str, Any]:
    """The code review's consolidated report, or ``{}`` when no round has one."""
    return ws.read_object(workspace.consolidated_json_path) or {}


def cast_refusal(
    loaded: LoadedConfig, state: Mapping[str, Any], cast: Mapping[str, Any], what: str
) -> Optional[Refusal]:
    """Exit 5 under ``gates.level: A`` unless the approval was given with the cast as it is now.

    The cast alone: ``implement`` asks for the rest of the approval beside
    it (:func:`_approved_refusal`), ``review`` and ``fix`` do not.
    """
    shown = _shown_under(loaded.gate_level(), cast)
    entry = state.get(approval_mod.STAGE)
    recorded = entry.get(approval_mod.CAST_SHOWN) if isinstance(entry, dict) else None
    if shown is None or recorded == shown:
        return None
    why = (
        "the approval on record was given without the cast being shown, and gates.level A needs both"
        if recorded is None
        else "the cast was changed after it was approved with the plan"
    )
    return Refusal(
        approval_mod.EXIT_APPROVAL_REQUIRED,
        "%s: %s (%s): show the human the plan and the cast (`status` prints it) and record their yes to "
        'both with `design approve --note "<their words>"`' % (what, why, approval_mod.CAST_CHANGED),
    )


def _approved_refusal(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], cast: Mapping[str, Any], what: str
) -> Optional[Refusal]:
    """Exit 5 unless the approval covers this plan, this design round, these answers and, under level A,
    this cast."""
    info = _approval_of(workspace, loaded, state, cast)
    if info["state"] == "approved":
        return cast_refusal(loaded, state, cast, what)
    reason = info.get("stale_reason")
    if reason == approval_mod.REVIEW_OWED:
        owed = review_first(workspace, state, cast)
        return Refusal(
            approval_mod.EXIT_APPROVAL_REQUIRED,
            "%s: the plan was approved without a design review, and it needs one now (%s): the review is "
            "%s. Run `design review`, present its findings, and ask the human again"
            % (what, reason, plain(owed.reason) if owed is not None else OWED),
            moved=True,
        )
    shown = "%s, %s" % (info["state"], reason) if reason else str(info["state"])
    return Refusal(
        approval_mod.EXIT_APPROVAL_REQUIRED,
        "%s: the plan is not approved (%s): show the plan to the human and record their yes with "
        '`design approve --note "<their words>"`' % (what, shown),
    )


def _plan_units(workspace: ws.Workspace) -> "tuple[str, List[units_mod.Unit], str]":
    """The plan's sha256, its units, and why they cannot be read ("" when they can)."""
    plan_text, digest = approval_mod.read_plan(workspace)
    try:
        return digest, units_mod.parse(plan_text), ""
    except units_mod.UnitsError as exc:
        return digest, [], str(exc)


def conflicted_units(workspace: ws.Workspace, plan_sha256: str) -> Dict[str, Dict[str, Any]]:
    """The unit records of this plan whose merge left conflicts (``implement --continue``'s)."""
    entries = units_mod.records(units_mod.load_state(workspace), plan_sha256)
    return {name: r for name, r in entries.items() if r.get("status") == units_mod.CONFLICTED}


def markers_left(workspace: ws.Workspace, name: str, record: Dict[str, Any]) -> List[str]:
    """The files of unit ``name``'s conflicts that still hold its markers."""
    recorded = record.get("conflicts")
    paths = [str(path) for path in (recorded if isinstance(recorded, list) else []) if isinstance(path, str)]
    return units_merge.markers_left(workspace.root, name, paths)


def _implement_run(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    cast: Mapping[str, Any],
    args: Mapping[str, Any],
) -> Optional[Refusal]:
    """``implement``'s rows that read the workflow alone (the platform's are the handler's)."""
    refusal = _approved_refusal(workspace, loaded, state, cast, "refusing to implement")
    if refusal:
        return refusal
    unit = args.get("unit")
    if args.get("keep") and not args.get("continue"):
        return Refusal(EXIT_REFUSED, "--keep goes with --continue")
    if args.get("repair"):
        if unit or args.get("continue"):
            return Refusal(EXIT_REFUSED, "--repair takes neither --unit nor --continue")
        why = repair_refused(workspace, state)
        return Refusal(EXIT_REFUSED, "no repair to run: %s" % why) if why else None
    if not unit and not args.get("continue"):
        return None
    digest, found, problem = _plan_units(workspace)
    if problem:
        return Refusal(EXIT_REFUSED, "the plan's units cannot be read: %s" % problem)
    if unit and unit not in [u.name for u in found]:
        return Refusal(EXIT_REFUSED, "--unit %s: the plan has no such unit under ## Units" % unit)
    if args.get("continue"):
        conflicted = conflicted_units(workspace, digest)
        if not conflicted:
            return Refusal(EXIT_REFUSED, "nothing to continue: no unit of this plan has merge conflicts")
        named = [path for record in conflicted.values() for path in record.get("conflicts") or []]
        keep = [units_mod.normalise(str(path)) for path in args.get("keep") or []]
        strays = [path for path in keep if path not in named]
        if strays:
            return Refusal(
                EXIT_REFUSED,
                "--keep %s: not among the conflicts (%s)" % (", ".join(strays), ", ".join(named)),
            )
        left = [path for name, record in conflicted.items() for path in markers_left(workspace, name, record)]
        if left:
            return Refusal(
                units_mod.EXIT_CONFLICTS,
                "conflict markers are still in %s: resolve them, then `implement --continue`"
                % ", ".join(left),
            )
        # A binary, deleted or mode conflict leaves no marker: the merge kept the working version.
        untouched = [
            path
            for record in conflicted.values()
            for path in units_merge.untouched(workspace.root, record.get("conflict_files"))
            if path not in keep
        ]
        if untouched:
            return Refusal(
                units_mod.EXIT_CONFLICTS,
                "%s still hold the version the merge kept, without the unit's change: resolve them, or keep "
                "that version with `implement --continue --keep PATH`" % ", ".join(untouched),
            )
    return None


def _unit_run(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    cast: Mapping[str, Any],
    store: home_state.Store,
    args: Mapping[str, Any],
) -> Optional[Refusal]:
    """A unit's worker, asked again before it runs: the approval, and no stop on its batch."""
    refusal = _approved_refusal(workspace, loaded, state, cast, "refusing to run the unit")
    if refusal:
        return refusal
    batch = str(args.get("batch") or "")
    if not batch or not args.get("unit"):
        return Refusal(EXIT_REFUSED, "a unit worker names its unit and its batch")
    try:
        stopped = home_state.batch_stopped(store, batch)
    except home_state.HomeStateError as exc:
        return Refusal(EXIT_REFUSED, str(exc))
    if stopped is not None:
        return Refusal(
            EXIT_SCOPE_STOP, "the unit's batch is stopped (%s): nothing runs" % stopped.get("kind")
        )
    return None


class CodeRound(NamedTuple):
    """The code round ``review`` would run now, as its row and its handler both count it."""

    iteration: int
    #: The highest round this one may be.
    cap: int
    lineage: str
    #: The working tree as a git tree: the one the tests passed on.
    tree: str
    #: Whether the snapshot takes the whole change for ``review.whole_change_recheck``.
    recheck: bool
    #: Whether ``review.incremental_rounds`` lets the snapshot narrow to the fix.
    incremental: bool


def whole_change_owed(workspace: ws.Workspace, loaded: LoadedConfig, lineage: Optional[str] = None) -> bool:
    """Whether the whole-change round is owed and ``review`` would grant it: one answer for both.

    ``code_round`` sizes ``review``'s round cap on it and ``accept`` refuses
    on it, so ``accept`` never sends to a ``review`` that would refuse the
    round. ``round_state.recheck_next`` on this review's ``lineage`` (read
    now when not given), and only while ``review.incremental_rounds`` lets a
    round narrow to the fix at all.
    """
    if not loaded.review_settings().get("incremental_rounds", True):
        return False
    if lineage is None:
        book = ledger_mod.book_of(workspace, loaded)
        lineage = review_lineage(workspace, book.workflow_id())
    return round_state.recheck_next(loaded, workspace, None, lineage)


def code_round(workspace: ws.Workspace, loaded: LoadedConfig, data: Dict[str, Any], tree: str) -> CodeRound:
    """The round ``review`` would run on ``tree``, before any snapshot is taken.

    The same tree as the round the report holds is that round again (a retry,
    say after every reviewer failed): its iteration. Any other is the next one,
    or the first of a new review (``review_lineage``). The spare whole-change
    round is ``round_state.recheck_next``'s, asked of the report and snapshot
    still on disk, before a new one is taken. That round is owed on the very
    tree the clean fix-only round reviewed, and takes a snapshot of another
    scope: the next round, not a retry.
    """
    book = ledger_mod.book_of(workspace, loaded)
    lineage = review_lineage(workspace, book.workflow_id())
    recheck = whole_change_owed(workspace, loaded, lineage)
    snapshot = _snapshot(data)
    same = bool(tree) and not recheck and str(snapshot.get("tested_tree") or "") == tree
    sha = str(snapshot.get("sha256") or "") if same else ""
    iteration = next_iteration(workspace, lineage, sha)
    incremental = bool(loaded.review_settings().get("incremental_rounds", True))
    cap = loaded.code_max_iterations() + (1 if recheck and loaded.whole_change_recheck() else 0)
    return CodeRound(iteration, cap, lineage, tree, recheck, incremental)


def code_round_capped(workspace: ws.Workspace, loaded: LoadedConfig) -> bool:
    """Whether ``review`` would refuse the working tree at the round cap, for the proposal."""
    planned = code_round(workspace, loaded, code_report(workspace), ws.write_tree(workspace.root) or "")
    return planned.iteration > planned.cap


def review_seats(cast: Mapping[str, Any]) -> str:
    """The digest of the cast's review seats, which a round's event keeps for :func:`round_done`.

    Without what they are estimated to cost: the cast is priced again as runs are paid for.
    """
    seats = cast_mod.seats(dict(cast), "review")
    return home_state.digest_of([{k: v for k, v in s.items() if not k.startswith("est_")} for s in seats])


#: The key of a round's event that says which answers its reviewers were given.
DECISIONS = "decisions_sha256"


def round_done(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    cast: Mapping[str, Any],
    tree: str = "",
    owed: Optional[bool] = None,
) -> str:
    """The step that comes after the round ``tree`` already had; "" while ``review`` may run one.

    One more may run over the same tree when no seat of the last came back
    ``ok``, when one did not and no accepted finding would be lost, when its
    snapshot is not the one on disk, when a fix ran since, when the whole
    change is owed its round, when the cast's review seats are others now, and
    when the human's answers are and no finding would be lost.
    ``tree`` is the working tree, written here when not given, and ``owed``
    what :func:`whole_change_owed` says, asked here when not given.
    """
    data, state = code_report(workspace), workspace.read_state()
    snapshot = _snapshot(data)
    tested = str(snapshot.get("tested_tree") or "")
    statuses = round_statuses(data)
    if not tested or snapshot.get("unreviewed_round") or "ok" not in statuses:
        return ""
    if any(status != "ok" for status in statuses) and not accepted_findings(data):
        return ""
    meta = workspace.read_snapshot_meta()
    if not isinstance(meta, dict) or not same_snapshot(meta, snapshot):
        return ""
    events = _events(state)
    last = next((event for event in reversed(events) if event.get("stage") == "review"), {})
    if last.get("seats") != review_seats(cast) or round_state.fixed_since_last_round(events):
        return ""
    answers = questions_mod.decisions_digest(state)
    if last.get(DECISIONS, answers) != answers and not accepted_findings(data) and not unsettled(data):
        return ""
    if whole_change_owed(workspace, loaded) if owed is None else owed:
        return ""
    now = tree or ws.write_tree(workspace.root)
    if not now or not review_tests.same_tree(workspace, now, tested):
        return ""
    return "fix" if accepted_findings(data) else "accept"


def _tests_on(workspace: ws.Workspace, tree: str, what: str) -> Optional[Refusal]:
    """Exit 2 unless the last test recorded on ``tree`` passed (``review_tests.tested_status``)."""
    status = review_tests.tested_status(workspace, tree)
    if status == "ok":
        return None
    if status:
        return Refusal(
            EXIT_REFUSED, "%s: the last test on the current tree failed: fix it, then `test`" % what
        )
    return Refusal(
        EXIT_REFUSED,
        "%s: no test passed on the current tree: run `test` on it first (a change since the "
        "last test needs a test of its own)" % what,
    )


def _review_run(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], cast: Mapping[str, Any]
) -> Union[Refusal, CodeRound]:
    refusal = cast_refusal(loaded, state, cast, "refusing to review")
    if refusal:
        return refusal
    tree = ws.write_tree(workspace.root)
    if not tree:
        return Refusal(EXIT_REFUSED, "git could not record the working tree, so no test can vouch for it")
    refusal = _tests_on(workspace, tree, "refusing to review")
    if refusal:
        return refusal
    data = code_report(workspace)
    refusal = _unsettled_refusal(data)
    if refusal:
        return refusal
    planned = code_round(workspace, loaded, data, tree)
    step = round_done(workspace, loaded, cast, tree, planned.recheck)
    if step:
        return Refusal(
            EXIT_REFUSED,
            "this tree already had its review (round %s), and nothing calls for another: a second one "
            "would drop what the first one found. Run `%s` next" % (data.get("iteration"), step),
        )
    if planned.iteration > planned.cap:
        return Refusal(
            ledger_mod.EXIT_BUDGET_EXHAUSTED,
            "code review round cap reached: round %d of %d (review.code.max_iterations). The round that "
            "reached the limit still gets its fix and re-test; only the re-review is refused."
            % (planned.iteration, planned.cap),
        )
    spent = ledger_mod.book_of(workspace, loaded).runtime_refusal()
    if spent:
        return Refusal(ledger_mod.EXIT_BUDGET_EXHAUSTED, "refusing to run the code review: %s" % spent)
    return planned


def _triage_code(
    workspace: ws.Workspace, args: Mapping[str, Any], kind: str = pipeline.TASK
) -> Optional[Refusal]:
    """``triage`` without ``--design``: the code report's findings, as ``triage --design`` checks its own.

    ``pre-existing`` says a finding is older than the range, so only a range
    or sweep takes it, and with the reason.
    """
    data = code_report(workspace)
    if not data.get("snapshot"):
        return Refusal(EXIT_REFUSED, "no code round to triage: run `review` first")
    status = args.get("status")
    if status == OUTSIDE_RANGE:
        if kind == pipeline.TASK:
            return Refusal(EXIT_REFUSED, "--status pre-existing is for a range or sweep workflow only")
        if not str(args.get("note") or "").strip():
            return Refusal(EXIT_REFUSED, "--status pre-existing needs --note: why the range did not cause it")
    else:
        refusal = _decision_refusal(args, "fix")
        if refusal:
            return refusal
    if status != "accepted" and (args.get("scope") or args.get("not")):
        return Refusal(EXIT_REFUSED, "--scope and --not go with --status accepted only")
    return _named_refusal(args, data, "code")


def _fixable_refusal(state: Dict[str, Any], data: Dict[str, Any]) -> Optional[Refusal]:
    """Exit 2 unless the triaged round ``data`` has accepted findings a fix can take now."""
    if not data.get("snapshot"):
        return Refusal(EXIT_REFUSED, "no code round to fix: run `review` first")
    # A second fix would replace what the first one owes, and its base tree with it.
    refusal = _owed_check_refusal(state) or _unsettled_refusal(data)
    if refusal:
        return refusal
    if not accepted_findings(data) or round_state.fixed_since_last_round(_events(state)):
        return Refusal(EXIT_REFUSED, "no open accepted finding: nothing to fix since the last round")
    noteless = [
        str(f.get("id"))
        for f in accepted_findings(data)
        if not isinstance(f.get("triage_note"), str) or not str(f.get("triage_note")).strip()
    ]
    if noteless:
        return Refusal(
            EXIT_REFUSED,
            "accepted with no triage note (%s): re-triage with --note, what the fix is to do"
            % ", ".join(noteless),
        )
    return None


def _fix_run(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], cast: Mapping[str, Any]
) -> Optional[Refusal]:
    """``fix``'s rows that read the workflow alone (the platform's are the handler's)."""
    data = code_report(workspace)
    refusal = cast_refusal(loaded, state, cast, "refusing to fix") or _fixable_refusal(state, data)
    if refusal:
        return refusal
    reasons = ledger_mod.book_of(workspace, loaded).check("review_fixer")
    if reasons:
        return Refusal(ledger_mod.EXIT_BUDGET_EXHAUSTED, "budget spent: %s" % "; ".join(reasons))
    return unconfirmed_refusal(loaded, state, data)


def unconfirmed_refusal(
    loaded: LoadedConfig, state: Dict[str, Any], data: Dict[str, Any]
) -> Optional[Refusal]:
    """Under ``gates.level: A``, why a ``fix`` may not carry out the report ``data``; None otherwise.

    Exit 5 without the human's yes to that very triage, exit 2 when it leaves
    nothing to fix. The handler asks it again of the report it builds the
    brief from: a ``triage`` may have landed after the row was checked.
    """
    if loaded.gate_level() != approval_mod.CAST_LEVEL:
        return None
    refusal = _fixable_refusal(state, data)
    if refusal or _confirmed(state, data):
        return refusal
    return Refusal(
        approval_mod.EXIT_APPROVAL_REQUIRED,
        "refusing to fix: the human has not confirmed this triage (%s), and gates.level A asks them "
        "before each fix: show them each accepted finding with its note, scope and --not, and record "
        'their yes with `triage --confirm --note "<their words>"`'
        % ", ".join(str(f.get("id")) for f in accepted_findings(data)),
    )


def confirmed_triage(data: Mapping[str, Any]) -> Dict[str, Any]:
    """What ``triage --confirm`` is a yes to, as its record holds it: the round of the report ``data``,
    its accepted findings, and the digest of both with what the fix is told of each finding
    (``handoffs.TOLD_FIELDS``)."""
    snapshot = _snapshot(data)
    accepted = accepted_findings(dict(data))
    round_id = snapshot.get("round_id")
    told = [{key: f.get(key) for key in handoffs.TOLD_FIELDS} for f in accepted]
    return {
        "round_id": round_id,
        "findings": [str(f.get("id")) for f in accepted],
        "triage_sha256": home_state.digest_of({"round": round_id, "findings": told}),
    }


def _confirmed(state: Mapping[str, Any], data: Mapping[str, Any]) -> bool:
    """Whether the recorded ``triage --confirm`` is a yes to the report ``data`` as it is."""
    record = state.get(TRIAGE_CONFIRMATION)
    return isinstance(record, dict) and record.get("triage_sha256") == confirmed_triage(data)["triage_sha256"]


def fix_due(workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any]) -> bool:
    """Whether, under ``gates.level: A``, the triaged round still has a ``fix`` to take: what a
    ``design approve`` given again for a changed cast goes back to. False under any other level."""
    return (
        loaded.gate_level() == approval_mod.CAST_LEVEL
        and _fixable_refusal(state, code_report(workspace)) is None
    )


def triage_due(workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any]) -> List[str]:
    """Under ``gates.level: A``, the findings of the current code round still to triage, which a
    ``design approve`` given again goes back to. Empty once a fix ran since the round, and under any
    other level."""
    data = code_report(workspace)
    if (
        loaded.gate_level() != approval_mod.CAST_LEVEL
        or not data.get("snapshot")
        or round_state.fixed_since_last_round(_events(state))
    ):
        return []
    return unsettled(data)


def triage_unconfirmed(workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any]) -> bool:
    """Whether ``gates.level: A`` still wants the human's yes to the triage a ``fix`` would carry out.

    False with nothing to fix. A triage changed since, or a new round, wants
    another yes; a ``fix`` run again on the same findings does not.
    """
    return fix_due(workspace, loaded, state) and not _confirmed(state, code_report(workspace))


def confirmation_refused(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], cast: Optional[Mapping[str, Any]]
) -> bool:
    """Whether a ``fix`` that exited 5 wants ``triage --confirm``, and not ``design approve``: the re-check
    and the cast, which its row asks first, are no reason."""
    return (
        cast is not None
        and recheck_refusal(workspace, state) is None
        and cast_refusal(loaded, state, cast, "") is None
        and triage_unconfirmed(workspace, loaded, state)
    )


def _triage_confirm(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    store: home_state.Store,
    args: Mapping[str, Any],
    env: Optional[Mapping[str, str]],
) -> Optional[Refusal]:
    """``triage --confirm``'s rows: the human-gate checks, the level that asks for it, and a triage to
    confirm. It waits for every run, as ``stop clear`` does."""
    refusal = human_gate_refusal(store, args.get("note"), env)
    if refusal:
        return refusal
    level = loaded.gate_level()
    if level != approval_mod.CAST_LEVEL:
        return Refusal(
            EXIT_REFUSED,
            "gates.level is %s: only level %s confirms the triage before a fix; run `fix`"
            % (level, approval_mod.CAST_LEVEL),
        )
    return _fixable_refusal(state, code_report(workspace))


def code_final_pass(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], data: Dict[str, Any]
) -> Dict[str, Any]:
    """``round_state.code_final_pass_from`` over this workflow's records.

    The loop is decided on the report; the fixer's attempts left come from
    the ledger, read only.
    """
    book = ledger_mod.book_of(workspace, loaded)
    iteration = int(data.get("iteration", 0) or 0)
    loop = round_state.code_loop_decision(loaded, data, iteration, loaded.code_max_iterations())
    return round_state.code_final_pass_from(
        _events(state),
        loop.wanted,
        budget_left=loop.budget_left,
        fixer_left=book.remaining("review_fixer"),
        accepted=bool(accepted_findings(data)),
        finish=loop.finish,
    )


#: The relations of the accepted tree to the reviewed and tested trees that ``accept`` takes.
ACCEPTED_RELATIONS = (acceptance_mod.SAME, acceptance_mod.ORCHESTRATOR_ONLY)


class AcceptView(NamedTuple):
    """What ``accept``'s row read, and the handler records as it is."""

    tree: str
    reviewed: Dict[str, Any]
    tested: Dict[str, Any]
    final_pass: Optional[str]


def _reviewed_refusal(
    workspace: ws.Workspace, loaded: LoadedConfig, data: Dict[str, Any]
) -> Optional[Refusal]:
    """Exit 2 unless the report ``data`` is of the snapshot on disk, by a seat that came back ``ok``, and
    no whole-change round is owed."""
    meta = workspace.read_snapshot_meta()
    if not isinstance(meta, dict) or not same_snapshot(meta, _snapshot(data)):
        # ``review`` takes its snapshot before it may refuse the round (over
        # ``max_chars``, say): the snapshot on disk is then one no seat saw.
        return Refusal(
            EXIT_REFUSED,
            "the review snapshot on disk was not reviewed: the last report is of another snapshot; "
            "run `review`",
        )
    if "ok" not in round_statuses(data):
        return Refusal(EXIT_REFUSED, "no reviewer came back ok on the reviewed snapshot: run `review` again")
    if whole_change_owed(workspace, loaded):
        return Refusal(
            EXIT_REFUSED,
            "review.whole_change_recheck: the last round reviewed the fix only, and the whole change "
            "is owed its round: run `review`",
        )
    return None


def _final_pass_refusal(
    state: Mapping[str, Any], data: Dict[str, Any], final: Optional[str]
) -> Optional[Refusal]:
    """Exit 2 while accepted findings of ``data`` are not fixed, or their fix not tested; ``final`` is the
    state of :func:`code_final_pass`."""
    if final == "blocked":
        return Refusal(
            EXIT_REFUSED,
            "the code final pass is blocked: accepted findings are not fixed and the fixer's budget "
            "(review_fixer) is spent",
        )
    if final in ("pending", "retest"):
        step = "fix them" if final == "pending" else "run `test` on the fix"
        return Refusal(EXIT_REFUSED, "the code final pass is %s: %s before accepting" % (final, step))
    if final is None and accepted_findings(data) and not round_state.fixed_since_last_round(_events(state)):
        return Refusal(EXIT_REFUSED, "accepted findings are not fixed: run `fix`, `test` and `review` first")
    return None


def _accept(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    state: Dict[str, Any],
    store: home_state.Store,
    args: Mapping[str, Any],
    env: Optional[Mapping[str, str]],
) -> Union[Refusal, AcceptView]:
    """``accept``'s rows, in the command table's order, after the human-gate checks.

    One reading the table leaves open is settled here: after the last
    permitted round, the fix it still gets is re-tested and *not*
    re-reviewed (``round_state``'s final pass ``done``), so the reviewed tree
    is then allowed to differ; the tested tree never is.
    """
    refusal = human_gate_refusal(store, args.get("note"), env, asking=workspace)
    if refusal:
        return refusal
    data = code_report(workspace)
    if not data.get("snapshot"):
        return Refusal(EXIT_REFUSED, "nothing reviewed to accept: run `review` first")
    left = units_left(workspace)
    if left:
        return Refusal(
            EXIT_REFUSED,
            "only a part of the plan is in the working tree: unit(s) %s are not merged. Run `implement`; "
            "where it is refused for good, start a new run for the rest" % ", ".join(left),
        )
    refusal = _owed_check_refusal(state) or _unsettled_refusal(data)
    if refusal:
        return refusal
    refusal = _reviewed_refusal(workspace, loaded, data)
    if refusal:
        return refusal
    final = code_final_pass(workspace, loaded, state, data).get("state")
    refusal = _final_pass_refusal(state, data, final)
    if refusal:
        return refusal
    tested_events = review_tests.test_events(workspace)
    if not tested_events or tested_events[-1].get("status") != "ok":
        return Refusal(EXIT_REFUSED, "the last test did not pass: fix it and run `test` before accepting")
    tree = acceptance_mod.working_tree(workspace.root)
    if not tree:
        return Refusal(EXIT_REFUSED, "git could not record the working tree")
    dirty = acceptance_mod.dirty_submodules(workspace.root)
    if dirty is None or dirty:
        shown = ", ".join(dirty) if dirty else "git could not check them"
        return Refusal(EXIT_REFUSED, "submodules have edits no tree records (%s): commit them first" % shown)
    reviewed = acceptance_mod.reviewed_relation(workspace, tree)
    tested = acceptance_mod.tested_relation(workspace, tree)
    checks = [("tested", tested, acceptance_mod.TESTED_SUBJECT, acceptance_mod.TESTED_UNKNOWN)]
    if final != "done":
        checks.insert(
            0, ("reviewed", reviewed, acceptance_mod.REVIEWED_SUBJECT, acceptance_mod.REVIEWED_UNKNOWN)
        )
    for label, relation, subject, unknown in checks:
        if relation.get("state") not in ACCEPTED_RELATIONS:
            return Refusal(
                EXIT_REFUSED,
                "the working tree is not the %s one: %s"
                % (label, acceptance_mod.relation_text(relation, subject, unknown)),
            )
    return AcceptView(tree, reviewed, tested, final)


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
) -> Union[Refusal, DesignRound, CodeRound, AcceptView, None]:
    """:func:`check`, with what the row checked when the stage may run.

    For ``design_review`` that is the :class:`DesignRound` the row counted
    and held to the cap and ``max_chars``: the handler runs that very round
    (``stage_context.cast_and_checked``) -- a second read could find another
    plan, past the limits this one was checked against. For ``review`` the
    :class:`CodeRound` the cap was checked on, and for ``accept`` the trees
    and relations the row accepted (:class:`AcceptView`). None for the others.
    """
    if stage not in STAGES:
        raise ValueError("stage_gate does not know the stage %r" % stage)
    # The scope stop comes first, then the workflow's fix stop, then the gate records, then
    # the re-check of a delegated approval, then the stage's own row; ``stop clear`` alone is
    # what a stop does not refuse.
    args = args or {}
    if stage == "stop_clear":
        return _stop_clear(workspace, store, args, env)
    refusal = scope_stop_refusal(workspace, store)
    if refusal:
        return refusal
    if stage in ("start", "review_range", "review_changes"):
        return None  # start's own rows are start_refusal's; a range needs no tests and has no workflow yet
    if cast is None:
        return Refusal(EXIT_REFUSED, "no cast for workflow %s: run start first" % workspace.workflow)
    kind = cast_mod.kind_of(cast)
    if kind != pipeline.TASK and stage not in RANGE_STAGES:
        return Refusal(
            EXIT_REFUSED,
            "workflow %s is a %s review, not a task: only `triage` runs on it" % (workspace.workflow, kind),
        )
    state = workspace.read_state()
    refusal = fix_stop_refusal(state) if stage in FIX_STOPPED else None
    if refusal:
        return refusal
    refusal = gate_record_refusal(workspace, store, state, REWRITES.get(stage))
    if refusal:
        return refusal
    refusal = recheck_refusal(workspace, state) if stage in RECHECK_HELD else None
    if refusal:
        return refusal
    if stage == "questions_ask":
        return _questions_ask(workspace, loaded, state, cast)
    if stage == "design":
        return _design_run(workspace, loaded, state, bool(args.get("from")))
    if stage == "design_review":
        return _design_review(workspace, loaded, state, store)
    if stage == "design_delegate":
        return _design_delegate(workspace, loaded, state, cast)
    if stage == "design_approve":
        return _design_approve(workspace, loaded, state, store, cast, args, env)
    if stage == "triage_design":
        return _triage_design(workspace, args)
    if stage == "test":
        return _test_run(state)
    if stage == "implement":
        return _implement_run(workspace, loaded, state, cast, args)
    if stage == "unit":
        return _unit_run(workspace, loaded, state, cast, store, args)
    if stage == "review":
        return _review_run(workspace, loaded, state, cast)
    if stage == "triage":
        return _triage_code(workspace, args, kind)
    if stage == "triage_confirm":
        return _triage_confirm(workspace, loaded, state, store, args, env)
    if stage == "fix":
        return _fix_run(workspace, loaded, state, cast)
    if stage == "accept":
        return _accept(workspace, loaded, state, store, args, env)
    if stage == "cast_set" and state.get(acceptance_mod.STAGE) is not None:
        return Refusal(EXIT_REFUSED, "the workflow is accepted: its cast runs nothing any more")
    return None  # questions record and answer: only their own arguments are left to check


def start_refusal(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    store: home_state.Store,
    request_text: str,
    resolution: Optional[cast_mod.Resolution] = None,
) -> Optional[Refusal]:
    """``start``'s rows, after :func:`check`'s scope stop: each exit 2.

    The workflow already has a cast; no request; a configuration that is
    not valid, every problem named; no test command, from ``tests.commands``
    or the repository's ``tests.repositories`` entry in the global config (a
    project value is ignored and named), after those two so that it hides neither; a
    seat problem, or a stage with no available seat (``resolution``, from
    ``cast.resolve``). The two about the configuration carry its warnings
    too. A home inside the workspace is refused before this, by
    ``home_state.open_store``.
    """
    refusal = check("start", workspace, None, loaded, store)
    if refusal:
        return refusal
    if os.path.lexists(cast_mod.cast_path(workspace)):
        return Refusal(EXIT_REFUSED, "the workflow already has %s" % cast_mod.FILE)
    if not request_text.strip():
        return Refusal(EXIT_REFUSED, "no request: give the task with --request FILE (or - for stdin)")
    problems = validate_loaded(loaded)
    if problems:
        lines = ["the configuration is not valid:", *("  - %s" % plain(line) for line in problems)]
        return _config_refusal(loaded, lines)
    if not loaded.tests_settings().commands:
        lines = _no_test_commands(loaded)
        named = tuple(key + ":" for key in (TESTS_COMMANDS, TESTS_REPOSITORIES, TESTS))
        lines += [w for w in project_ignored_warnings(loaded) if w.startswith(named)]
        return Refusal(EXIT_REFUSED, "\n".join(lines))
    if resolution is not None and resolution.problems:
        return Refusal(EXIT_REFUSED, "the cast cannot be resolved:\n" + "\n".join(resolution.problems))
    return None


def _no_test_commands(loaded: LoadedConfig) -> List[str]:
    """Why ``test`` has nothing to run, and the two keys that would give it a command, as YAML to write.

    A linked worktree is told its main checkout's path: that entry serves every worktree.
    """
    checkout = git_pointers.main_checkout(loaded.root) or loaded.root
    return [
        "no tests.commands in the global config, and no command for this repository in tests.repositories: "
        "`test` would have nothing to run",
        "set one of them in %s, for every repository or for this one:"
        % shown_location(loaded.global_path or global_config_path()),
        "  tests:",
        "    commands:",
        "      - [python, -m, pytest]",
        "    repositories:",
        "      %s:" % miniyaml.dumps(checkout).strip(),
        "        commands:",
        "          - [python, -m, pytest]",
    ]


def _config_refusal(loaded: LoadedConfig, lines: List[str]) -> Refusal:
    """``lines``, with the files' warnings: ``start`` stops before it gives them itself."""
    return Refusal(EXIT_REFUSED, "\n".join(lines), warnings=tuple(file_warnings(loaded)))
