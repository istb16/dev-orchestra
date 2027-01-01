"""``status`` and ``jobs list|show|wait|cancel``: what a workflow has done, and its detached stages.

``status`` is the one read that answers "where is this workflow": the cast it
runs from (or why it does not load), the stages done, the questions, the
design rounds against their cap, the approval, the code rounds with their
final pass (``stage_gate.code_final_pass``, the one ``accept`` reads), the
coverage each review's last report recorded (``coverage_of``), the
acceptance, the live runs, the scope stop and the ``fix-r<N>`` worktrees
``fix`` kept (listed, never removed). It reads; it never writes, so
it can be asked at any time, by the conductor or the human, without changing
what the next stage is let to do.

A job a stage worker ran carries ``stage_exit``, the exit code its stage gave, and ``jobs
wait`` exits with it. A detached ``design review`` at its cap therefore exits
3 from ``jobs wait`` as it would in the foreground, a detached ``questions
ask`` that asked something exits 6, a detached ``implement`` exits 5 when the
plan is no longer approved and 7 on merge conflicts, and any stage exits 10
on a scope stop. A job without one (a single run's) exits 0 or 1 by its
status. A wait that ran out exits 4 (``jobs.EXIT_STILL_RUNNING``) whatever
else is true; with no ``--timeout`` that is only past the job's own deadline.
"""

from __future__ import annotations

import contextlib
import os
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import acceptance as acceptance_mod
from . import approval as approval_mod
from . import cast as cast_mod
from . import (
    casting,
    delegated_history,
    fix_check,
    handoffs,
    home_state,
    instructions,
    interventions,
    next_steps,
    pipeline,
    project_store,
    records,
    stage_gate,
    stop_kinds,
    sweep_file,
)
from . import jobs as jobs_mod
from . import questions as questions_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .stage_context import Context, observe_records

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED

#: The run-log stages ``status`` lists as done, in pipeline order.
SHOWN_STAGES = (
    "start",
    "architect_questions",
    "architect",
    "design_review",
    approval_mod.STAGE,
    "implementer",
    "test",
    "review",
    "review_fixer",
    "fix_check",
    "re-test",
    acceptance_mod.STAGE,
)


# --------------------------------------------------------------------------- status


def _cast_section(ctx: Context) -> Tuple[Optional[Dict[str, Any]], str]:
    """The cast, or None and why it does not load."""
    if ctx.store is None:
        return None, "the 2.0 home cannot be opened"
    try:
        return cast_mod.load(ctx.workspace, ctx.store), ""
    except cast_mod.CastError as exc:
        return None, str(exc)


def _done(state: Dict[str, Any]) -> Dict[str, str]:
    """The last status of each shown stage that has one."""
    last: Dict[str, str] = {}
    for event in state.get("events") or []:
        if isinstance(event, dict) and event.get("stage") in SHOWN_STAGES:
            last[str(event["stage"])] = str(event.get("status") or "")
    return {stage: last[stage] for stage in SHOWN_STAGES if stage in last}


def kept_fix_worktrees(state: Dict[str, Any]) -> List[Dict[str, str]]:
    """The ``fix-r<N>`` worktrees this workflow's ``fix`` kept, by name and path.

    ``fix`` keeps its worktree after a conflict or a failed apply and
    records it as its event's ``worktree_kept``; nothing removes it later:
    listed so the human can, never removed here. Only this workflow's own
    records, and only paths still there: the directory beside the repository
    is shared by every workflow of it, and a ``fix`` still running has
    recorded nothing yet.
    """
    found: List[Dict[str, str]] = []
    seen = set()
    for event in state.get("events") or []:
        if not isinstance(event, dict) or event.get("stage") != "review_fixer":
            continue
        path = event.get("worktree_kept")
        if not isinstance(path, str) or not path or path in seen or not os.path.isdir(path):
            continue
        seen.add(path)
        found.append({"name": str(event.get("worktree") or os.path.basename(path)), "path": path})
    return found


def report(ctx: Context) -> Dict[str, Any]:
    """What ``status`` shows, as one dict (``--json`` prints it as it is)."""
    workspace, loaded = ctx.workspace, ctx.loaded
    state = workspace.read_state()
    cast, cast_problem = _cast_section(ctx)
    design = stage_gate.design_view(workspace, state, level=loaded.gate_level(), cast=cast)
    final = stage_gate.design_final_pass(workspace, loaded, state, design)
    findings = [f for f in design.data.get("findings") or [] if isinstance(f, dict)]
    unsettled = [
        str(f.get("id")) for f in findings if f.get("triage", "needs-triage") in stage_gate.UNSETTLED
    ]
    code = stage_gate.code_report(workspace)
    code_findings = [f for f in code.get("findings") or [] if isinstance(f, dict)]
    accepted = state.get(acceptance_mod.STAGE)
    info = questions_mod.current_for(loaded, workspace)
    stop = home_state.read_stop(ctx.store) if ctx.store is not None else None
    live = home_state.live_markers(ctx.store) if ctx.store is not None else []
    running = [j for j in jobs_mod.list_jobs(workspace) if j.get("status") not in jobs_mod.FINISHED]
    return {
        "workflow": workspace.workflow,
        "cast": None
        if cast is None
        else {
            stage: [cast_mod.seat_label(seat) for seat in cast_mod.seats(cast, stage)]
            for stage in cast_mod.stages_of(cast)
        },
        "cast_problem": cast_problem or None,
        # The estimate against the ceiling, the cuts and the review gaps; None for a cast without them.
        "casting": casting.cost_section(cast) if cast is not None else None,
        "diversity_notes": cast_mod.diversity_notes(cast, workspace) if cast is not None else [],
        "fallback_allow": cast_mod.fallback_allow(
            loaded, cast_mod.kind_of(cast) if cast is not None else pipeline.TASK
        ),
        "done": _done(state),
        "questions": {
            "state": info["state"],
            "open": info["open"],
            "architect_rounds": info["architect_rounds"],
            "max_rounds": info["max_rounds"],
        },
        "design_review": {
            "iteration": int(design.data.get("iteration", 0) or 0),
            "max_iterations": loaded.design_max_iterations(),
            "final_pass": final.get("state"),
            "unsettled": unsettled,
            "reviewed_current_plan": design.of_current_plan,
            # Whether this plan needs a design review, and why; None with no cast to say it.
            "skip": stage_gate.design_review_skip(workspace, state, cast)._asdict()
            if cast is not None
            else None,
        },
        "approval": {
            "state": design.approval.get("state"),
            "plan_sha256": design.digest or None,
            "overrides_instruction": [marker.to_dict() for marker in _markers(ctx)],
            # Under ``gates.level: A`` alone, where the yes to the plan covers the cast too.
            **(
                {"covers_cast": True, "stale_reason": design.approval.get("stale_reason")}
                if loaded.gate_level() == approval_mod.CAST_LEVEL
                else {}
            ),
        },
        # The code half, as ``review``, ``fix`` and ``accept`` read it: the same
        # final pass ``accept`` is refused or allowed by.
        "code_review": {
            "iteration": int(code.get("iteration", 0) or 0),
            "max_iterations": loaded.code_max_iterations(),
            "final_pass": stage_gate.code_final_pass(workspace, loaded, state, code).get("state")
            if code.get("snapshot")
            else None,
            "unsettled": [
                str(f.get("id"))
                for f in code_findings
                if f.get("triage", "needs-triage") in stage_gate.UNSETTLED
            ],
            "accepted": [str(f.get("id")) for f in stage_gate.accepted_findings(code)],
        },
        # What the last fix changed outside its allowed set and was not applied.
        "fix": {"scope_exceeded": handoffs.scope_exceeded(state)},
        # The last fix check, the stop it set for this workflow, and the last round's callers scope.
        "fix_check": fix_check.view(workspace),
        "fix_stop": state.get("fix_stop"),
        "scope": scope_section(workspace, state),
        "coverage": {"code": coverage_of(code), "design": coverage_of(design.data)},
        "acceptance": {"tree": accepted.get("tree")} if isinstance(accepted, dict) else None,
        "live_runs": [{"stage": m.get("stage"), "pid": m.get("pid")} for m in live],
        "scope_stop": stop,
        "running_jobs": [{"id": j.get("id"), "stage": j.get("stage")} for j in running],
        "kept_fix_worktrees": kept_fix_worktrees(state),
        "next": next_section(workspace),
        "records": records_section(workspace),
    }


def scope_section(workspace: ws.Workspace, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The callers scope of the last code round, counted; None when there is none.

    ``source`` says of what: ``round``, what the reviewers were given
    (``callers_scope`` of the last ``review`` event), or, before any round
    recorded one, ``frozen``, what ``review-scope.json`` holds.
    """
    source, found = "round", None
    for event in reversed(state.get("events") or []):
        if isinstance(event, dict) and event.get("stage") == "review":
            found = event.get("callers_scope")
            break
    if isinstance(found, dict):
        entries = found.get("entries") or 0
    else:
        source, found = "frozen", ws.read_json(workspace.scope_path, None)
        if not isinstance(found, dict):
            return None
        entries = len(found.get("entries") or [])
    return {
        "status": found.get("status"),
        "reason": found.get("reason"),
        "source": source,
        "entries": entries,
        "cut": len(found.get("cut") or []),
        "used_chars": found.get("used_chars"),
        "file": workspace.relative(workspace.scope_path),
    }


def _markers(ctx: Context) -> List[instructions.Marker]:
    """The plan's ``Overrides-instruction:`` markers, matched against the instructions ``start`` froze."""
    workspace = ctx.workspace
    plan_text = ws.read_text(workspace.plan_path) if os.path.isfile(workspace.plan_path) else ""
    if "Overrides-instruction:" not in plan_text:
        return []
    store = ctx.store
    recorded = home_state.instructions_digest(store, workspace.workflow) if store is not None else None
    return instructions.markers(plan_text, instructions.writing_texts(workspace, ctx.loaded, recorded))


def coverage_of(data: Any) -> Optional[Dict[str, Any]]:
    """The ``coverage`` of a consolidated report.

    No report at all is the only real "none": nothing has been reviewed. A
    report with no ``coverage`` block is a round from before coverage was
    recorded, and calling it ``round none, change none`` would claim it had
    been measured and found empty: it is None, and said as such.
    """
    if not isinstance(data, dict) or not data:
        return {
            "round": "none",
            "change": "none",
            "unverified_since": None,
            "change_chars": None,
            "inline_chars": None,
        }
    coverage = data.get("coverage")
    return coverage if isinstance(coverage, dict) else None


def _coverage_line(label: str, coverage: Optional[Dict[str, Any]]) -> str:
    if coverage is None:
        return "%s coverage: not recorded -- this report predates it" % label
    return "%s coverage: round %s, change %s" % (
        label,
        _coverage_value(coverage.get("round")),
        _coverage_value(coverage.get("change")),
    )


#: What ``coverage.round`` and ``coverage.change`` may be (``review_consolidation``).
COVERAGE_VALUES = ("complete", "unverified", "withheld", "none")


def _coverage_value(value: Any) -> str:
    """A coverage value when it is an allowed one; else what it holds, control characters shown as ``\\xNN``.

    The report is a file a role can write: an escape sequence in it must not reach the terminal.
    """
    if isinstance(value, str) and value in COVERAGE_VALUES:
        return value
    return "invalid (%s)" % plain(str(value))


def next_section(workspace: ws.Workspace) -> Optional[Dict[str, Any]]:
    """What ``next.json`` says the pipeline expects now: ``{issued_by, allowed}``, or None before any.

    The conductor follows it (the skill's rule k): a mutating command that
    matches no ``allowed`` entry is counted as an ``off-path-command``.
    """
    found = ws.read_json(workspace.next_path, None)
    if not isinstance(found, dict):
        return None
    allowed = found.get("allowed")
    entries = list(allowed) if isinstance(allowed, list) else []
    if any(_acts_on_a_sweep(entry) for entry in entries):
        # Written when its sweep may have been the latest: a newer one changes how the workflow is reached.
        reached = sweep_file.addressed(workspace.container, workspace.workflow)
        entries = [
            _reaching(entry, reached[1] if reached else "") if _acts_on_a_sweep(entry) else entry
            for entry in entries
            if reached or not _acts_on_a_sweep(entry)
        ]
    return {"issued_by": found.get("issued_by"), "allowed": entries}


def _acts_on_a_sweep(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("command") in ("release defer", "release fix-check")


def _reaching(entry: Dict[str, Any], since: str) -> Dict[str, Any]:
    """``entry`` with the ``--since`` it needs now, or with none."""
    found = entry.get("args")
    args = {k: v for k, v in found.items() if k != next_steps.SINCE} if isinstance(found, dict) else {}
    return dict(entry, args=dict(args, **({next_steps.SINCE: since} if since else {})))


def records_section(workspace: ws.Workspace) -> Dict[str, Any]:
    """The records as a dry-run verify finds them, and the interventions recorded, by kind.

    Nothing is written: an edit found here is recorded by the next command
    that observes (``interventions.observe``), not by ``status``.
    """
    counts: Dict[str, int] = dict.fromkeys(interventions.KINDS, 0)
    for line in ws.read_jsonl(workspace.interventions_path):
        kind = line.get("kind")
        if isinstance(kind, str):
            counts[kind] = counts.get(kind, 0) + 1
    # The human gates' lines only: a re-check's line is the CLI's own, and approves nothing.
    approvals = [
        line
        for line in ws.read_jsonl(workspace.approvals_path)
        if str(line.get("gate")) in interventions.GATE_RECORDS
    ]
    section: Dict[str, Any] = {
        "interventions": {"total": sum(counts.values()), "by_kind": counts},
        "approvals": len(approvals),
        "verified": None,
        "broken": None,
        "unrecorded_edits": [],
        "reanchored": False,
        "error": None,
    }
    try:
        found = records.verify(workspace, dry_run=True)
    except records.RecordsError as exc:
        section["error"] = str(exc)
        return section
    section["verified"] = found.clean
    section["broken"] = found.broken
    section["unrecorded_edits"] = [edit.get("path") for edit in found.edits]
    section["reanchored"] = bool(found.reanchors)
    return section


def interrupted(workspace: ws.Workspace) -> Optional[Dict[str, Any]]:
    """The command a scope stop interrupted, ``{command, args}``: what ``stop clear`` proposes again.

    Read from ``next.json`` while it still carries the stop's exit 10 (the
    stopped command's, or its stage worker's); None when it does not.
    """
    found = ws.read_json(workspace.next_path, None)
    issued = found.get("issued_by") if isinstance(found, dict) else None
    if not isinstance(issued, dict) or issued.get("exit") != stage_gate.EXIT_SCOPE_STOP:
        return None
    args = issued.get("args")
    return {"command": issued.get("command"), "args": dict(args) if isinstance(args, dict) else {}}


def _fix_stop_cleared(state: Dict[str, Any]) -> bool:
    """Whether the last ``stop clear`` lifted a fix stop, whatever its record held."""
    for event in reversed(state.get("events") or []):
        if isinstance(event, dict) and event.get("stage") == "stop_clear":
            return stop_kinds.read_fix_stop(event) is not None
    return False


#: The exits whose proposal reads the workflow's state (``next_steps.propose``).
_VIEW_EXITS = (0, 3, approval_mod.EXIT_APPROVAL_REQUIRED, 6)


def _range_view(workspace: ws.Workspace) -> Optional[Dict[str, Any]]:
    """What is left to do on a range or sweep workflow; None on a task's.

    ``unsettled`` are finding ids, ``fixable`` and ``deferrable`` the keys
    ``release fix-check`` and ``release defer`` take, for the critical and
    high findings of a sweep they can reach, and ``since`` the tag they need
    for it (``sweep_file.addressed``). A cast that seats no fix checker, the
    cross-change round's, has nothing fixable.
    """
    cast = ws.read_json(cast_mod.cast_path(workspace), {})
    if not isinstance(cast, dict) or cast_mod.kind_of(cast) == pipeline.TASK:
        return None
    findings = [f for f in stage_gate.code_report(workspace).get("findings") or [] if isinstance(f, dict)]
    reached = sweep_file.addressed(workspace.container, workspace.workflow)

    def keys(*triages: str) -> List[str]:
        if reached is None:
            return []
        return [
            sweep_file.finding_key(reached[0], f.get("id"))
            for f in findings
            if f.get("triage") in triages and f.get("severity") in sweep_file.BLOCKING
        ]

    return {
        "unsettled": [
            str(f.get("id")) for f in findings if f.get("triage", "needs-triage") in stage_gate.UNSETTLED
        ],
        "fixable": keys("accepted") if fix_check.STAGE in cast_mod.stages_of(cast) else [],
        "deferrable": keys(*sweep_file.DEFERRABLE),
        next_steps.SINCE: reached[1] if reached else "",
    }


def _skip_view(ctx: Context) -> Dict[str, Any]:
    """``design_review.skip`` alone, for an exit whose row reads nothing else; {} where no
    ``review.design.enabled: false`` is recorded."""
    cast = _cast_section(ctx)[0]
    if cast is None or casting.recorded_skip(cast) is None:
        return {}
    skip = stage_gate.design_review_skip(ctx.workspace, ctx.workspace.read_state(), cast)
    return {"design_review": {"skip": skip._asdict()}}


def _round_done(ctx: Context, command: str, code: Optional[int]) -> bool:
    """Whether the step after ``command`` may be a ``review`` that ``stage_gate.round_done`` refuses."""
    if command == "stop clear":
        stopped = interrupted(ctx.workspace)
        asks = isinstance(stopped, dict) and stopped.get("command") == "review"
    else:
        asks = (command, code) in (("test", 0), ("review", EXIT_REFUSED))
    cast = _cast_section(ctx)[0] if asks else None
    return cast is not None and bool(stage_gate.round_done(ctx.workspace, ctx.loaded, cast))


def proposal_view(ctx: Context, command: str, code: Optional[int]) -> Dict[str, Any]:
    """The view ``next_steps.propose`` reads after ``command`` exited ``code``, built before ``conclude``.

    :func:`report`, plus what only the proposal reads (so ``status --json``
    keeps its keys): ``design_review.accepted`` (the accepted findings of a
    round over the current plan, which a revision still owes),
    ``whole_change_owed`` (``stage_gate.whole_change_owed``), ``delegation``
    (``stage_gate.delegation_open``; after ``design delegate``'s exit 5, the
    conditions that failed, alone), ``project_task`` (``project_store.own_task``), ``written``
    (``stage_gate.written``, after ``design approve`` only), ``interrupted`` and, under
    ``gates.level: A`` alone, ``fix_due`` (``stage_gate.fix_due``) and ``triage_due``
    (``stage_gate.triage_due``), both beside a true ``written``, and
    ``triage_unconfirmed`` (``stage_gate.triage_unconfirmed``; after ``fix``'s exit 5, whether that is why).
    ``plan_fixed`` is there, and true, only with ``review.design.enabled: false`` recorded and code
    written: ``design`` refuses to revise the plan then.
    ``round_done`` is there, and true, where a ``review`` would be proposed and refused
    (``stage_gate.round_done``): after ``test``, after a ``review`` the gate refused, and after the
    ``stop clear`` of one.
    ``stop clear`` of any other command reads only ``interrupted`` and what it just cleared, so it
    asks git nothing; an exit whose row reads no state gets an empty view. After ``design
    approve``'s exit 2 or 5, and after a ``cast set``, it is ``design_review.skip`` alone
    (:func:`_skip_view`); after ``implement``'s exit 5, ``review_owed``: whether the plan needs a
    design review it never had before the human is asked again.
    """
    done = _round_done(ctx, command, code)
    if command == "stop clear" and not done:
        return {
            "interrupted": interrupted(ctx.workspace),
            "fix_stop_cleared": _fix_stop_cleared(ctx.workspace.read_state()),
            "fix_check_owed": fix_check.pending(ctx.workspace) is not None,
        }
    refused = command == "design approve" and code in (EXIT_REFUSED, approval_mod.EXIT_APPROVAL_REQUIRED)
    if refused or command == "cast set":
        return _skip_view(ctx)
    if code not in _VIEW_EXITS and not done:
        return {}
    ranged = _range_view(ctx.workspace)
    if ranged is not None:
        return {"range": ranged}
    state = ctx.workspace.read_state()
    if code == approval_mod.EXIT_APPROVAL_REQUIRED:
        if command == "fix":
            cast = _cast_section(ctx)[0]
            unconfirmed = stage_gate.confirmation_refused(ctx.workspace, ctx.loaded, state, cast)
            return {"triage_unconfirmed": True} if unconfirmed else {}
        if command == "implement":
            cast = _cast_section(ctx)[0]
            skip = stage_gate.approval_skip(ctx.workspace, state, cast) if cast is not None else None
            return {"review_owed": True} if skip is not None and skip.state == stage_gate.OWED else {}
        if command != "design delegate":
            return {}
        digest = approval_mod.read_plan(ctx.workspace)[1]
        failed = approval_mod.failed_conditions(state, digest)
        return {"delegation": {"offer": False, "failed": failed}, **_skip_view(ctx)}
    view = report(ctx)
    design = stage_gate.design_view(ctx.workspace, state, level=ctx.loaded.gate_level())
    accepted: List[str] = []
    if design.of_current_plan:
        accepted = [
            str(f.get("id"))
            for f in design.data.get("findings") or []
            if isinstance(f, dict) and f.get("triage") == "accepted"
        ]
    view["design_review"] = dict(view["design_review"], accepted=accepted)
    cast = _cast_section(ctx)[0]
    if cast is not None and casting.recorded_skip(cast) is not None and stage_gate.implement_recorded(state):
        view["plan_fixed"] = True
    view["whole_change_owed"] = (
        bool(stage_gate.code_report(ctx.workspace).get("snapshot"))
        and command in ("review", "triage")
        and stage_gate.whole_change_owed(ctx.workspace, ctx.loaded)
    )
    needed = (view["design_review"]["skip"] or {}).get("state", stage_gate.OWED)
    view["delegation"] = {"offer": stage_gate.delegation_open(ctx.loaded, state, design.digest, needed)}
    view["written"] = command == "design approve" and stage_gate.written(ctx.workspace, state)
    if view["written"] and stage_gate.fix_due(ctx.workspace, ctx.loaded, state):
        view["fix_due"] = True
    due = stage_gate.triage_due(ctx.workspace, ctx.loaded, state) if view["written"] else []
    if due:
        view["triage_due"] = due
    view["interrupted"] = interrupted(ctx.workspace)
    if stage_gate.triage_unconfirmed(ctx.workspace, ctx.loaded, state):
        view["triage_unconfirmed"] = True
    view["project_task"] = project_store.own_task(ctx.workspace, ctx.store) is not None
    if done:
        view["round_done"] = True
    return view


def status(ctx: Context) -> int:
    """``status``: exit 2 when there is no workflow here to report on, else 0."""
    workspace = ctx.workspace
    has_any = (
        bool(workspace.workflow)
        and os.path.isdir(workspace.dir)
        and (os.path.lexists(cast_mod.cast_path(workspace)) or os.path.isfile(workspace.state_path))
    )
    if not has_any:
        err("no workflow here to report on: run `start --request FILE` first")
        return EXIT_REFUSED
    data = report(ctx)
    # Not in ``report``: every command's proposal builds that, and this reads every workflow of the task.
    data["delegated_approvals"] = delegated_history.of_task(workspace, ctx.store)
    if ctx.as_json:
        emit_json(data)
        return EXIT_OK
    for line in render(data):
        out(line)
    return EXIT_OK


def render(data: Dict[str, Any]) -> List[str]:
    """``report`` as the text ``status`` prints."""
    lines = ["workflow: %s" % data["workflow"]]
    if data["cast"] is None:
        lines.append("cast: does not load -- %s" % data["cast_problem"])
    else:
        lines.append("cast:")
        for stage, seats in data["cast"].items():
            lines.append("  %-13s %s" % (stage, ", ".join(seats)))
    found = data.get("casting")
    lines.extend("  %s" % plain(line) for line in casting.cost_lines(found) + casting.gap_lines(found))
    for note in data["diversity_notes"]:
        lines.append("  note: %s" % note)
    lines.append(cast_mod.allowlist_text(data["fallback_allow"]))
    done = data["done"]
    lines.append(
        "done: %s" % (", ".join("%s (%s)" % item for item in done.items()) if done else "nothing yet")
    )
    q = data["questions"]
    lines.append(
        "questions: %s, %d architect round(s) of %s%s"
        % (
            q["state"],
            q["architect_rounds"],
            q["max_rounds"],
            "; open: %s" % ", ".join(q["open"]) if q["open"] else "",
        )
    )
    d = data["design_review"]
    skip = stage_gate.DesignSkip(**d["skip"]) if d.get("skip") else None
    if skip is not None and skip.line:
        lines.append(plain(skip.line))
    if skip is None or skip.state == stage_gate.OWED:
        line = "design review: round %d of %d" % (d["iteration"], d["max_iterations"])
        if d["final_pass"] and d["final_pass"] != "none":
            line += ", final pass: %s" % d["final_pass"]
        if d["unsettled"]:
            line += "; to triage: %s" % ", ".join(d["unsettled"])
        lines.append(line)
    lines.append(_coverage_line("design review", data["coverage"]["design"]))
    a = data["approval"]
    line = "plan approval: %s" % a["state"]
    if a.get("covers_cast"):
        line += " (%s)" % a["stale_reason"] if a.get("stale_reason") else ""
        if a["state"] in ("pending", "stale"):
            line += "; the human's yes covers the cast above too: show them both"
    lines.append(line)
    for marker in a.get("overrides_instruction") or []:
        counts = marker.get("in_decisions") and marker.get("matched")
        lines.append(
            '  override marker %s (line %s): %s -- "%s"%s'
            % (
                marker.get("id"),
                marker.get("line"),
                marker.get("role"),
                plain(str(marker.get("quoted"))),
                "" if counts else " (warning: it overrides nothing)",
            )
        )
    lines.extend("  %s" % line for line in delegated_history.lines_of(data.get("delegated_approvals") or []))
    c = data["code_review"]
    if c["iteration"]:
        line = "code review: round %d of %d" % (c["iteration"], c["max_iterations"])
        if c["final_pass"] and c["final_pass"] != "none":
            line += ", final pass: %s" % c["final_pass"]
        if c["unsettled"]:
            line += "; to triage: %s" % ", ".join(c["unsettled"])
        if c["accepted"]:
            line += "; accepted: %s" % ", ".join(c["accepted"])
        lines.append(line)
    lines.append(_coverage_line("code review", data["coverage"]["code"]))
    exceeded = (data.get("fix") or {}).get("scope_exceeded")
    if isinstance(exceeded, dict):
        paths = [plain(str(path)) for path in exceeded.get("paths") or []]
        lines.append(
            "last fix: %d file(s) outside its allowed set, not applied: %s (see %s)"
            % (len(paths), ", ".join(paths), plain(str(exceeded.get("file"))))
        )
    lines.extend(_fix_check_lines(data))
    if data["acceptance"] is not None:
        lines.append("accepted tree: %s" % str(data["acceptance"]["tree"] or "")[:12])
    for run in data["live_runs"]:
        lines.append("live run: %s (pid %s)" % (run["stage"], run["pid"]))
    if data["scope_stop"] is not None:
        stop = data["scope_stop"]
        kind = stop.get("kind") if isinstance(stop, dict) else "unknown"
        lines.append("SCOPE STOP: %s -- touch nothing and report it to the human" % kind)
    for job in data["running_jobs"]:
        lines.append("running job: %s (%s)" % (job["id"], job["stage"]))
    for kept in data["kept_fix_worktrees"]:
        lines.append(
            "kept fix worktree: %s at %s (nothing removes it: remove it when done)"
            % (kept["name"], kept["path"])
        )
    lines.extend(_next_lines(data.get("next")))
    lines.extend(_records_lines(data.get("records")))
    return lines


def _fix_check_lines(data: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    scope = data.get("scope")
    if isinstance(scope, dict) and scope.get("status") == "failed":
        lines.append("callers scope: missing -- %s" % plain(str(scope.get("reason"))))
    check = data.get("fix_check")
    if isinstance(check, dict):
        lines.append("fix check: round %s, %s" % (check.get("round"), plain(str(check.get("status")))))
        if check.get("tree_matches") is False:
            lines.append(fix_check.ANOTHER_TREE)
    stop = stop_kinds.read_fix_stop(data)
    if stop is not None:
        lines.append("FIX STOP: %s" % plain(stop.note))
    return lines


def _entry_text(entry: Any) -> str:
    if not isinstance(entry, dict):
        return str(entry)
    text = str(entry.get("command") or "")
    found = entry.get("args")
    args: Dict[str, Any] = found if isinstance(found, dict) else {}
    for key, value in args.items():
        if key == "ids":
            text += " " + (" ".join(str(v) for v in value) if isinstance(value, list) else str(value))
        elif value is True:
            text += " --%s" % key
        else:
            text += " --%s %s" % (key, value)
    return text + (" (human gate)" if entry.get("gate") else "")


def _next_lines(found: Any) -> List[str]:
    if not isinstance(found, dict):
        return []
    allowed = found.get("allowed") or []
    carried = found.get("issued_by")
    issued: Dict[str, Any] = carried if isinstance(carried, dict) else {}
    if allowed:
        return ["next: %s" % "; or ".join(_entry_text(entry) for entry in allowed)]
    if issued.get("exit") is None and issued.get("job"):
        return ["next: jobs wait %s" % issued["job"]]
    return ["next: nothing proposed after `%s` -- report to the human" % issued.get("command")]


def _records_lines(found: Any) -> List[str]:
    if not isinstance(found, dict):
        return []
    if found.get("error"):
        return ["records: not verified -- %s" % found["error"]]
    counts = (found.get("interventions") or {}).get("by_kind") or {}
    shown = ", ".join("%s %d" % (kind, count) for kind, count in counts.items() if count)
    total = (found.get("interventions") or {}).get("total") or 0
    line = "records: %d intervention(s)%s" % (total, " (%s)" % shown if shown else "")
    if found.get("broken"):
        line += "; the chain is broken (%s)" % found["broken"].get("reason")
    elif found.get("unrecorded_edits"):
        line += "; edited by hand, not yet recorded: %s" % ", ".join(map(str, found["unrecorded_edits"]))
    return [line]


# --------------------------------------------------------------------------- jobs


def _with_activity(job: Dict[str, Any], act: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``job`` as ``--json`` prints it: with an ``activity`` key only when the job has an activity file."""
    if act is None:
        return job
    return {**job, "activity": act}


#: The exit ``jobs wait`` gives for one job (``jobs.job_exit``, which ``drive`` reads too).
job_exit = jobs_mod.job_exit


def job_output(workspace: ws.Workspace, job: Dict[str, Any]) -> Optional[str]:
    """A job's output (``jobs.read_output``); None, said, when the record points elsewhere."""
    text = jobs_mod.read_output(workspace, job)
    if text is None:
        err("job %s: its output_file is not the job's own output; it was not read" % (job.get("id") or "?"))
    return text


def jobs_list(ctx: Context) -> int:
    found = jobs_mod.list_jobs(ctx.workspace)
    if ctx.as_json:
        emit_json(found)
        return EXIT_OK
    if not found:
        out("No jobs recorded.")
        return EXIT_OK
    for job in found:
        out(
            "%-34s %-10s %-14s %s"
            % (job.get("id"), job.get("status"), job.get("stage"), job.get("started_at"))
        )
    return EXIT_OK


def jobs_show(ctx: Context, job_id: str, since: int = 0, latest: int = 10, output: bool = False) -> int:
    workspace = ctx.workspace
    job = jobs_mod.read_job(workspace, job_id)
    if job is None:
        err("no such job: %s" % job_id)
        return EXIT_REFUSED
    quiet = ctx.loaded.progress_settings().quiet_notice_seconds
    act = jobs_mod.read_activity(workspace, job, since, latest, quiet)
    if ctx.as_json:
        emit_json(_with_activity(job, act))
        return EXIT_OK
    out(jobs_mod.render(job, act))
    if output and job.get("output_file"):
        text = job_output(workspace, job)
        if text is None:
            return EXIT_REFUSED
        out("")
        out(text)
    return EXIT_OK


#: How often the early return of ``jobs wait`` reads a job's activity.
STUCK_CHECK_SECONDS = jobs_mod.UNTIL_POLL_SECONDS


def _turns_stuck(
    workspace: ws.Workspace, job_ids: Sequence[str], quiet_notice_seconds: int
) -> Optional[Callable[[Dict[str, Any]], bool]]:
    """The ``until`` of ``jobs wait``: true once a job becomes ``may_be_stuck``."""
    if quiet_notice_seconds <= 0:
        return None
    seen: Dict[str, Tuple[float, bool]] = {}
    started = time.monotonic()

    def stuck(job: Dict[str, Any]) -> bool:
        act = jobs_mod.read_activity(workspace, job, 0, 0, quiet_notice_seconds)
        return bool(act and act.get("may_be_stuck"))

    for job_id in job_ids:
        job = jobs_mod.read_job(workspace, job_id)
        if job is None or job.get("status") in jobs_mod.FINISHED:
            continue
        seen[job_id] = (started, stuck(job))

    def until(job: Dict[str, Any]) -> bool:
        job_id = str(job.get("id"))
        last = seen.get(job_id)
        now = time.monotonic()
        if last is None or now - last[0] < STUCK_CHECK_SECONDS:
            return False
        now_stuck = stuck(job)
        seen[job_id] = (now, now_stuck)
        return now_stuck and not last[1]

    return until


def cursors_of(
    job_ids: Sequence[str], since: Sequence[Tuple[Optional[str], int]]
) -> Optional[Dict[str, int]]:
    """Each job's ``--since``; None, said, when they cannot be told apart."""
    cursors: Dict[str, int] = {}
    for job_id, count in since:
        if job_id is None:
            if len(job_ids) > 1:
                err("--since %d: with several jobs, give each one's cursor as --since ID=N" % count)
                return None
            job_id = job_ids[0]
        elif job_id not in job_ids:
            err("--since %s=%d: %s is not one of the jobs waited for" % (job_id, count, job_id))
            return None
        cursors[job_id] = count
    return cursors


def jobs_wait(
    ctx: Context,
    job_ids: Sequence[str],
    any_: bool = False,
    timeout: Optional[float] = None,
    poll: float = 1.0,
    since: Sequence[Tuple[Optional[str], int]] = (),
    latest: int = 10,
) -> int:
    """Bounded wait. Exit 4 when it ran out, else the first non-zero job exit, else 0.

    Without ``--timeout`` it waits until the jobs end or the latest of their
    own deadlines (``jobs.job_deadline``), saying every
    ``progress.wait_seconds`` that they still run: exit 4, still recorded as a
    ``wait-loop``, comes only past that deadline. An explicit ``--timeout``
    waits that long, as before.
    """
    workspace = ctx.workspace
    for job_id in job_ids:
        if jobs_mod.read_job(workspace, job_id) is None:
            err("no such job: %s" % job_id)
            return EXIT_REFUSED
    cursors = cursors_of(job_ids, since)
    if cursors is None:
        return EXIT_REFUSED
    progress = ctx.loaded.progress_settings()
    until = _turns_stuck(workspace, job_ids, progress.quiet_notice_seconds)
    if timeout is None:
        found, wait_for = _wait_to_deadline(ctx, job_ids, any_, poll, until, float(progress.wait_seconds))
    else:
        wait_for = timeout
        found = jobs_mod.wait_many(workspace, list(job_ids), any_, timeout=wait_for, poll=poll, until=until)
    reports = []
    for job in found:
        cursor = cursors.get(str(job.get("id")), 0)
        reports.append(
            (job, jobs_mod.read_activity(workspace, job, cursor, latest, progress.quiet_notice_seconds))
        )
    several = len(found) > 1
    if ctx.as_json:
        if several:
            emit_json({"jobs": [_with_activity(job, act) for job, act in reports]})
        else:
            emit_json(_with_activity(*reports[0]))
    else:
        for index, (job, act) in enumerate(reports):
            if index:
                out("")
            out(jobs_mod.render(job, act, several=several))
            if job.get("output_file") and job.get("status") in jobs_mod.FINISHED:
                text = job_output(workspace, job)
                if text:
                    out("")
                    out(text)
        running = [(job, act) for job, act in reports if job.get("status") not in jobs_mod.FINISHED]
        if several and running:
            ids = " ".join(str(job.get("id")) for job, _ in running)
            cursor_text = "".join(
                " --since %s=%d" % (job.get("id"), int(act.get("count") or 0))
                for job, act in running
                if act is not None
            )
            out("")
            out("next: jobs wait %s%s%s" % (ids, " --any" if any_ else "", cursor_text))
    waited_out = [str(job.get("id")) for job in found if job.get("waited_out")]
    if waited_out:
        _note_wait_out(ctx, waited_out, wait_for)
        return jobs_mod.EXIT_STILL_RUNNING
    finished = [job for job in found if job.get("status") in jobs_mod.FINISHED]
    for job in finished:
        code = job_exit(job)
        if code:
            return code
    return EXIT_OK


def _wait_to_deadline(
    ctx: Context,
    job_ids: Sequence[str],
    any_: bool,
    poll: float,
    until: Optional[Callable[[Dict[str, Any]], bool]],
    every: float,
) -> Tuple[List[Dict[str, Any]], float]:
    """``jobs wait`` with no ``--timeout``: the jobs as they ended or stood at their deadline, and it.

    Waits in pieces of ``every`` seconds, saying on stderr after each one
    that a job still runs -- or that it may be stuck, when ``until`` says so
    -- and goes on until the jobs end or the latest deadline among them.
    ``until`` true for a running job ends the wait there, as it always did.
    """
    workspace = ctx.workspace
    jobs = [jobs_mod.read_job(workspace, job_id) or {"id": job_id} for job_id in job_ids]
    left = max(jobs_mod.remaining_seconds(ctx.loaded, job) for job in jobs)
    total = left
    end = time.monotonic() + left
    piece = max(every, 1.0)
    stuck: List[bool] = []

    def noted(job: Dict[str, Any]) -> bool:
        hit = until is not None and bool(until(job))
        if hit:
            stuck.append(True)
        return hit

    watch = noted if until is not None else None
    while True:
        remaining = max(end - time.monotonic(), 0.0)
        found = jobs_mod.wait_many(
            workspace, list(job_ids), any_, timeout=min(piece, remaining), poll=poll, until=watch
        )
        done = [job for job in found if job.get("status") in jobs_mod.FINISHED]
        if (done and (any_ or len(done) == len(found))) or stuck or time.monotonic() >= end:
            return found, total
        for job in found:
            if job.get("status") in jobs_mod.FINISHED:
                continue
            err(
                "note: job %s is still running (%s s so far; its deadline is in %d s)"
                % (job.get("id"), jobs_mod.elapsed_seconds(job), int(max(end - time.monotonic(), 0)))
            )


def _note_wait_out(ctx: Context, job_ids: Sequence[str], timeout: float) -> None:
    """One ``wait-loop`` record for this exit 4; the job is left running."""
    try:
        interventions.note_wait_out(ctx, ", ".join(job_ids), timeout)
    except records.RecordsError as exc:
        err("warning: the wait-loop record was not written: %s" % exc)


def cancelled_issued_by(job: Dict[str, Any]) -> Dict[str, Any]:
    """The ``issued_by`` ``jobs cancel`` writes in ``next.json``: the cancelled job's command, exit 1.

    The command and its key arguments are the job's ``stage_run`` (a unit's
    is ``implement --unit NAME``), so running it again is a ``manual-rerun``.
    """
    found = job.get("stage_run")
    stage_run: Dict[str, Any] = found if isinstance(found, dict) else {}
    command = str(stage_run.get("stage") or job.get("stage") or "")
    given = stage_run.get("args") if isinstance(stage_run.get("args"), dict) else {}
    if command == "unit":
        command, given = "implement", {"unit": (given or {}).get("unit")}
    invocation = interventions.invocation(command, dict(given or {}))
    return {
        "command": invocation.command,
        "args": dict(invocation.args),
        "exit": EXIT_FAILED,
        "job": job.get("id"),
        "cancelled_by": "jobs cancel",
    }


def jobs_cancel(ctx: Context, job_id: str) -> int:
    """Stop a running job; a unit's worktree is left as it is.

    A job that was running and is now cancelled writes ``next.json`` with
    the cancelled job's ``issued_by`` (exit 1, ``cancelled_by``) and nothing
    allowed; the cancel itself is counted when it was not proposed. A job
    already finished -- cancelled before this call included -- is left as it
    was, and nothing is recorded; nor is anything for an unknown job id
    (exit 2).
    """
    busy = observe_records(ctx)
    if busy is not None:
        return busy
    try:
        job, ended = jobs_mod.cancel_reporting(ctx.workspace, job_id)
    except KeyError:
        err("no such job: %s" % job_id)
        with contextlib.suppress(records.RecordsError):
            interventions.discard(ctx)
        return EXIT_REFUSED
    try:
        if ended:
            interventions.conclude(ctx, EXIT_FAILED, issued_by=cancelled_issued_by(job))
        else:
            interventions.discard(ctx)
    except (records.RecordsError, OSError) as exc:
        err("warning: the job was cancelled, but its records were not written: %s" % exc)
    if ctx.as_json:
        emit_json(job)
    else:
        out(jobs_mod.render(job))
    return EXIT_FAILED if job.get("not_stopped") else EXIT_OK
