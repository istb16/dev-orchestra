"""The one place that decides whether a stage may run now, and with which exit if not.

1.x spread the order of its pipeline over every command: each handler checked
what it remembered to check, and two handlers could disagree about the same
state. 2.0's stage commands all ask :func:`check` first -- and a detached
stage worker asks it again before it runs -- so the order is written once.
It reads only what the 1.x stages already record (the event stages, the
approval, the questions, the design review's report), the final-pass rules
of ``round_state``, and ``home_state`` (gate digests, the scope stop, the
live markers). It writes nothing, launches nothing and runs no git: a
refused stage leaves ``state.json`` byte-identical.

Every gated stage is refused first, with exit 10, while a scope stop is
recorded -- in ``state.json`` or in the home, so deleting one of the two by
hand does not lift it -- and then, with exit 2, when a gate record in
``state.json`` differs from its digest in the home (it was written or edited
by something other than its handler).

This is the design half (T2 PR 1): ``start``, ``questions *``, ``design``,
``design review``, ``design approve`` and ``triage --design``. The human-gate
checks (:func:`human_gate_refusal`) are shared with ``accept`` and ``stop
clear``, which come with the code half.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, NamedTuple, Optional

from . import approval as approval_mod
from . import cast as cast_mod
from . import home_state, push_guard, round_state
from . import ledger as ledger_mod
from . import questions as questions_mod
from . import workspace as ws
from .config import LoadedConfig
from .config_policy import project_ignored_warnings
from .config_trust import TESTS_COMMANDS
from .review_common import TRIAGE_STATUSES
from .review_consolidation import unresolved_blocking
from .review_snapshot import snapshot_stamp

#: Exit codes a refusal carries (T2 plan, command table).
EXIT_REFUSED = 2
EXIT_SCOPE_STOP = 10

#: The stages this module gates in PR 1.
STAGES = (
    "start",
    "questions_ask",
    "questions_record",
    "questions_answer",
    "design",
    "design_review",
    "design_approve",
    "triage_design",
)

#: The human gates: refused while a role run is live, or from a role's environment.
HUMAN_GATES = ("design_approve",)

#: Where ``start`` keeps the request the workflow answers.
REQUEST_FILE = "request.md"

#: The gate records of ``state.json`` the home pins (``home_state.record_gate``).
GATE_RECORDS = (approval_mod.STAGE, "workflow_acceptance")

#: Findings that block a design approval, a new revision, or a fix.
UNSETTLED = ("needs-triage", "needs-investigation")


class Refusal(NamedTuple):
    """Why a stage may not run, and the exit it is refused with."""

    exit: int
    message: str


def request_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.execution_dir, REQUEST_FILE)


# --------------------------------------------------------------------------- shared checks


def scope_stop_refusal(workspace: ws.Workspace, store: home_state.Store) -> Optional[Refusal]:
    """Exit 10 while a scope stop is recorded in ``state.json`` or the home."""
    recorded = workspace.read_state().get("scope_stop")
    stop = home_state.read_stop(store)
    if recorded is None and stop is None:
        return None
    found = stop if stop is not None else recorded
    kind = found.get("kind") if isinstance(found, dict) else "unknown"
    return Refusal(
        EXIT_SCOPE_STOP,
        "a scope stop is recorded (%s): touch nothing and report it to the human; "
        "only `stop clear --note` lifts it" % kind,
    )


def gate_record_refusal(
    workspace: ws.Workspace, store: home_state.Store, state: Dict[str, Any]
) -> Optional[Refusal]:
    """Exit 2 when a gate record in ``state.json`` is not the one its handler pinned."""
    for name in GATE_RECORDS:
        problem = home_state.gate_problem(store, workspace.workflow, name, state.get(name))
        if problem:
            return Refusal(EXIT_REFUSED, problem)
    return None


def human_gate_refusal(
    store: home_state.Store, note: Any, env: Optional[Mapping[str, str]] = None
) -> Optional[Refusal]:
    """The checks every human gate makes (T2 plan, 4c), in order.

    The note is required and one line; a launched role's environment
    (``GIT_ALLOW_PROTOCOL`` set to the push guard's value) is refused; any
    live marker refuses.
    """
    problem = approval_mod.note_problem(note)
    if problem:
        return Refusal(EXIT_REFUSED, problem)
    env = os.environ if env is None else env
    if env.get("GIT_ALLOW_PROTOCOL") == push_guard.NO_PROTOCOL:
        return Refusal(
            EXIT_REFUSED,
            "a human gate cannot be recorded from a launched role's environment "
            "(GIT_ALLOW_PROTOCOL=%s)" % push_guard.NO_PROTOCOL,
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


def _round_reviewed(data: Dict[str, Any]) -> bool:
    """Whether the report's round finished with every seat of it ``ok`` (none partial)."""
    found = data.get("snapshot")
    snapshot: Dict[str, Any] = found if isinstance(found, dict) else {}
    if not snapshot.get("round_id") or snapshot.get("unreviewed_round"):
        return False
    stamp = snapshot_stamp(snapshot)
    runs = [r for r in data.get("reviewers") or [] if isinstance(r, dict)]
    statuses = [r.get("status") for r in runs if r.get("snapshot") == stamp]
    return bool(statuses) and "partial" not in statuses and "ok" in statuses


def design_final_pass(
    workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any], design: _Design
) -> Dict[str, Any]:
    """``round_state.design_final_pass_from`` over this workflow's records."""
    events = [e for e in state.get("events") or [] if isinstance(e, dict)]
    book = ledger_mod.Ledger(workspace, ledger_mod.budget_settings(loaded.data))
    return round_state.design_final_pass_from(
        workspace,
        events,
        unresolved_blocking(design.data, loaded.blocking_severities()),
        iteration=int(design.data.get("iteration", 0) or 0),
        max_iterations=loaded.design_max_iterations(),
        of_current_plan=design.of_current_plan,
        approval=design.approval,
        architect_left=book.remaining("architect"),
        accepted=any(f.get("triage") == "accepted" for f in _findings(design.data)),
        wrote_plan=lambda event: event.get("wrote_plan", True) is not False,
    )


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
            at = ws.epoch_of(event.get("at")) if isinstance(event, dict) else None
            if event.get("stage") == "implementer" and at is not None and since is not None and at >= since:
                return Refusal(EXIT_REFUSED, "implement is recorded since the plan was approved")
    book = ledger_mod.Ledger(workspace, ledger_mod.budget_settings(loaded.data))
    reasons = book.check("architect")
    if reasons:
        return Refusal(ledger_mod.EXIT_BUDGET_EXHAUSTED, "budget spent: %s" % "; ".join(reasons))
    return None


def _design_review(workspace: ws.Workspace, loaded: LoadedConfig, state: Dict[str, Any]) -> Optional[Refusal]:
    design = _design(workspace, state)
    if not design.plan_text:
        return Refusal(EXIT_REFUSED, "no plan to review: run `design` first")
    if design.of_current_plan:
        return Refusal(EXIT_REFUSED, "a design round already ran on this plan: revise it with `design` first")
    iteration = int(design.data.get("iteration", 0) or 0)
    cap = loaded.design_max_iterations()
    if iteration >= cap:
        return Refusal(
            ledger_mod.EXIT_BUDGET_EXHAUSTED,
            "design review round cap reached (%d of %d, review.design.max_iterations)" % (iteration, cap),
        )
    request = ws.read_text(request_path(workspace))
    decisions = questions_mod.decisions_text(state)
    size = len(design.plan_text) + len(request) + len(decisions)
    limit = int(loaded.context_settings().get("max_chars") or 0)
    if limit > 0 and size > limit:
        return Refusal(
            ledger_mod.EXIT_BUDGET_EXHAUSTED,
            "the plan, the request and the decisions are %s chars: over review.context.max_chars (%s)"
            % (ws.fmt_int(size), ws.fmt_int(limit)),
        )
    return None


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
    reviewed = design.of_current_plan is True and _round_reviewed(design.data)
    if not reviewed and design_final_pass(workspace, loaded, state, design).get("state") != "done":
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
    if stage not in STAGES:
        raise ValueError("stage_gate does not know the stage %r" % stage)
    args = args or {}
    refusal = scope_stop_refusal(workspace, store)
    if refusal:
        return refusal
    if stage == "start":
        return None  # start's own rows are start_refusal's
    if cast is None:
        return Refusal(EXIT_REFUSED, "no cast for workflow %s: run start first" % workspace.workflow)
    state = workspace.read_state()
    refusal = gate_record_refusal(workspace, store, state)
    if refusal:
        return refusal
    if stage == "questions_ask":
        return _questions_ask(workspace, loaded, state)
    if stage == "design":
        return _design_run(workspace, loaded, state)
    if stage == "design_review":
        return _design_review(workspace, loaded, state)
    if stage == "design_approve":
        return _design_approve(workspace, loaded, state, store, args, env)
    if stage == "triage_design":
        return _triage_design(workspace, args)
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
        lines += [w for w in project_ignored_warnings(loaded) if w.startswith(TESTS_COMMANDS + ":")]
        return Refusal(EXIT_REFUSED, "\n".join(lines))
    if approval_mod.requirement(loaded.design_settings().get("require_approval")) == "refused":
        return Refusal(EXIT_REFUSED, approval_mod.APPROVAL_OFF_REFUSAL)
    if resolution is not None and resolution.problems:
        return Refusal(EXIT_REFUSED, "the cast cannot be resolved:\n" + "\n".join(resolution.problems))
    return None
