"""``status``: what a workflow has done.

``status`` is the one read that answers "where is this workflow": the cast it
runs from (or why it does not load), the stages done, the questions, the
design rounds against their cap, the approval, the code rounds with their
final pass (``stage_gate.code_final_pass``, the one ``accept`` reads), the
coverage each review's last report recorded (``coverage_of``), the
acceptance, the live runs, the scope stop and the ``fix-r<N>`` worktrees
``fix`` kept (listed, never removed). It reads; it never writes, so
it can be asked at any time, by the conductor or the human, without changing
what the next stage is let to do.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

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
    records,
    stage_gate,
    stop_kinds,
    sweep_file,
)
from . import jobs as jobs_mod
from . import questions as questions_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .stage_context import Context

EXIT_OK = 0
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


def cast_section(ctx: Context) -> Tuple[Optional[Dict[str, Any]], str]:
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
        if not isinstance(event, dict) or event.get("stage") != pipeline.FIX_EVENT:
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
    cast, cast_problem = cast_section(ctx)
    design = stage_gate.design_view(workspace, state, level=loaded.gate_level(), cast=cast)
    code = stage_gate.code_report(workspace)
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
        "questions": {key: info[key] for key in ("state", "open", "architect_rounds", "max_rounds")},
        "design_review": _design_section(ctx, state, cast, design),
        "approval": _approval_section(ctx, design),
        "code_review": _code_section(ctx, state, code),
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


def _design_section(
    ctx: Context, state: Dict[str, Any], cast: Optional[Dict[str, Any]], design: Any
) -> Dict[str, Any]:
    """The design rounds; ``design`` is ``stage_gate.design_view``'s."""
    workspace, loaded = ctx.workspace, ctx.loaded
    skip = stage_gate.design_review_skip(workspace, state, cast) if cast is not None else None
    return {
        "iteration": int(design.data.get("iteration", 0) or 0),
        "max_iterations": loaded.design_max_iterations(),
        "final_pass": stage_gate.design_final_pass(workspace, loaded, state, design).get("state"),
        "unsettled": stage_gate.unsettled(design.data),
        "reviewed_current_plan": design.of_current_plan,
        # Whether this plan needs a design review, and why; None with no cast to say it.
        "skip": skip._asdict() if skip is not None else None,
    }


def _approval_section(ctx: Context, design: Any) -> Dict[str, Any]:
    section: Dict[str, Any] = {
        "state": design.approval.get("state"),
        "plan_sha256": design.digest or None,
        "overrides_instruction": [marker.to_dict() for marker in _markers(ctx)],
    }
    # Under ``gates.level: A`` alone, where the yes to the plan covers the cast too.
    if ctx.loaded.gate_level() == approval_mod.CAST_LEVEL:
        section.update(covers_cast=True, stale_reason=design.approval.get("stale_reason"))
    return section


def _code_section(ctx: Context, state: Dict[str, Any], code: Dict[str, Any]) -> Dict[str, Any]:
    """The code rounds, as ``review``, ``fix`` and ``accept`` read them: the same final pass ``accept`` is
    refused or allowed by."""
    workspace, loaded = ctx.workspace, ctx.loaded
    final = stage_gate.code_final_pass(workspace, loaded, state, code) if code.get("snapshot") else {}
    return {
        "iteration": int(code.get("iteration", 0) or 0),
        "max_iterations": loaded.code_max_iterations(),
        "final_pass": final.get("state"),
        "unsettled": stage_gate.unsettled(code),
        "accepted": [str(f.get("id")) for f in stage_gate.accepted_findings(code)],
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
    plan_text = ws.read_text(workspace.plan_path)
    if "Overrides-instruction:" not in plan_text:
        return []
    store = ctx.store
    recorded = home_state.instructions_digest(store, workspace.workflow) if store is not None else None
    return instructions.markers(plan_text, instructions.writing_texts(workspace, ctx.loaded, recorded))


def coverage_of(data: Any) -> Optional[Dict[str, Any]]:
    """The ``coverage`` of a consolidated report.

    No report at all is the only real "none": nothing has been reviewed. A
    report without the block is a damaged file, and ``round none, change
    none`` would claim it had been measured and found empty: it is None.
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
        return "%s coverage: unreadable" % label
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

    The conductor follows it: a mutating command that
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
            _reaching(entry, *reached) if reached and _acts_on_a_sweep(entry) else entry
            for entry in entries
            if reached or not _acts_on_a_sweep(entry)
        ]
    return {"issued_by": found.get("issued_by"), "allowed": entries}


def _acts_on_a_sweep(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("command") in ("release defer", "release fix-check")


def _reaching(entry: Dict[str, Any], chunk: str, since: str) -> Dict[str, Any]:
    """``entry`` with its findings named as they are reached now, and the ``--since`` it needs, or none."""
    found = entry.get("args")
    args = {k: v for k, v in found.items() if k != next_steps.SINCE} if isinstance(found, dict) else {}
    if isinstance(args.get("ids"), list):
        args["ids"] = [sweep_file.finding_key(chunk, str(key).rpartition("/")[2]) for key in args["ids"]]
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
        lines.append(_round_line("design review", d))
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
        lines.append(_round_line("code review", c))
    lines.append(_coverage_line("code review", data["coverage"]["code"]))
    exceeded = (data.get("fix") or {}).get("scope_exceeded")
    if isinstance(exceeded, dict):
        lines.append(handoffs.exceeded_line(exceeded, "last fix:"))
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


def _round_line(label: str, section: Dict[str, Any]) -> str:
    """Where the rounds of ``report``'s ``section`` stand, on one line."""
    line = "%s: round %d of %d" % (label, section["iteration"], section["max_iterations"])
    if section["final_pass"]:
        line += ", final pass: %s" % section["final_pass"]
    if section["unsettled"]:
        line += "; to triage: %s" % ", ".join(section["unsettled"])
    if section.get("accepted"):
        line += "; accepted: %s" % ", ".join(section["accepted"])
    return line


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
