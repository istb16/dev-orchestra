"""``status`` and ``jobs list|show|wait|cancel``: what a workflow has done, and its detached stages.

``status`` is the one read that answers "where is this workflow": the cast it
runs from (or why it does not load), the stages done, the questions, the
design rounds against their cap, the approval, the code rounds with their
final pass (``stage_gate.code_final_pass``, the one ``accept`` reads), the
acceptance, the live runs, the scope stop and the ``fix-r<N>`` worktrees
``fix`` kept (listed, never removed). It reads; it never writes, so
it can be asked at any time, by the conductor or the human, without changing
what the next stage is let to do.

``jobs`` is 1.x ``cli_state``'s, with one change (T2 plan, 4b): a job a stage
worker ran carries ``stage_exit``, the exit code its stage gave, and ``jobs
wait`` exits with it. A detached ``design review`` at its cap therefore exits
3 from ``jobs wait`` as it would in the foreground, a detached ``questions
ask`` that asked something exits 6, a detached ``implement`` exits 5 when the
plan is no longer approved and 7 on merge conflicts, and any stage exits 10
on a scope stop. A job without one (a single run's) exits 0 or 1 by its
status. A wait that ran out exits 4 (``jobs.EXIT_STILL_RUNNING``) whatever
else is true.
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import acceptance as acceptance_mod
from . import approval as approval_mod
from . import cast as cast_mod
from . import home_state, stage_gate
from . import jobs as jobs_mod
from . import questions as questions_mod
from . import workspace as ws
from .console import emit_json, err, out
from .stage_context import Context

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
    design = stage_gate.design_view(workspace, state)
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
            for stage in cast_mod.STAGES
        },
        "cast_problem": cast_problem or None,
        "diversity_notes": cast_mod.diversity_notes(cast) if cast is not None else [],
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
        },
        "approval": {
            "state": design.approval.get("state"),
            "require_approval": approval_mod.requirement_shown(
                loaded.design_settings().get("require_approval")
            ),
            "plan_sha256": design.digest or None,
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
        "acceptance": {"tree": accepted.get("tree")} if isinstance(accepted, dict) else None,
        "live_runs": [{"stage": m.get("stage"), "pid": m.get("pid")} for m in live],
        "scope_stop": stop,
        "running_jobs": [{"id": j.get("id"), "stage": j.get("stage")} for j in running],
        "kept_fix_worktrees": kept_fix_worktrees(state),
    }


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
    for note in data["diversity_notes"]:
        lines.append("  note: %s" % note)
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
    line = "design review: round %d of %d" % (d["iteration"], d["max_iterations"])
    if d["final_pass"] and d["final_pass"] != "none":
        line += ", final pass: %s" % d["final_pass"]
    if d["unsettled"]:
        line += "; to triage: %s" % ", ".join(d["unsettled"])
    lines.append(line)
    a = data["approval"]
    lines.append("plan approval: %s (design.require_approval: %s)" % (a["state"], a["require_approval"]))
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
    return lines


# --------------------------------------------------------------------------- jobs


def _with_activity(job: Dict[str, Any], act: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``job`` as ``--json`` prints it: with an ``activity`` key only when the job has an activity file."""
    if act is None:
        return job
    return {**job, "activity": act}


def job_exit(job: Dict[str, Any]) -> int:
    """The exit ``jobs wait`` gives for one job: 4 while it runs, else its ``stage_exit``, else 0 or 1."""
    if job.get("waited_out") or job.get("status") not in jobs_mod.FINISHED:
        return jobs_mod.EXIT_STILL_RUNNING
    code = job.get("stage_exit")
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    if job.get("output_written") is False:
        return EXIT_FAILED
    return EXIT_OK if job.get("status") == "succeeded" else EXIT_FAILED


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


#: How often the early return of ``jobs wait`` reads a job's activity (1.x ``STUCK_CHECK_SECONDS``).
STUCK_CHECK_SECONDS = jobs_mod.UNTIL_POLL_SECONDS


def _turns_stuck(
    workspace: ws.Workspace, job_ids: Sequence[str], quiet_notice_seconds: int
) -> Optional[Callable[[Dict[str, Any]], bool]]:
    """The ``until`` of ``jobs wait``: true once a job becomes ``may_be_stuck`` (1.x, as it was)."""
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
    """Each job's ``--since``; None, said, when they cannot be told apart (1.x ``_cursors``)."""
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
    """Bounded wait. Exit 4 when it ran out, else the first non-zero job exit, else 0."""
    workspace = ctx.workspace
    for job_id in job_ids:
        if jobs_mod.read_job(workspace, job_id) is None:
            err("no such job: %s" % job_id)
            return EXIT_REFUSED
    cursors = cursors_of(job_ids, since)
    if cursors is None:
        return EXIT_REFUSED
    progress = ctx.loaded.progress_settings()
    wait_for = float(progress.wait_seconds) if timeout is None else timeout
    until = _turns_stuck(workspace, job_ids, progress.quiet_notice_seconds)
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
    if any(job.get("waited_out") for job in found):
        return jobs_mod.EXIT_STILL_RUNNING
    finished = [job for job in found if job.get("status") in jobs_mod.FINISHED]
    for job in finished:
        code = job_exit(job)
        if code:
            return code
    return EXIT_OK


def jobs_cancel(ctx: Context, job_id: str) -> int:
    """Stop a running job. No unit runs in PR 1, so there is no worktree to clean up."""
    try:
        job = jobs_mod.cancel(ctx.workspace, job_id)
    except KeyError:
        err("no such job: %s" % job_id)
        return EXIT_REFUSED
    if ctx.as_json:
        emit_json(job)
    else:
        out(jobs_mod.render(job))
    return EXIT_FAILED if job.get("not_stopped") else EXIT_OK
