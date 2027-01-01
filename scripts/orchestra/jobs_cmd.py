"""``jobs list|show|wait|cancel``: the detached stages of a workflow.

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
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import interventions, records, stage_gate
from . import jobs as jobs_mod
from . import workspace as ws
from .console import emit_json, err, out
from .stage_context import Context, observe_records

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED


def _with_activity(job: Dict[str, Any], act: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``job`` as ``--json`` prints it: with an ``activity`` key only when the job has an activity file."""
    if act is None:
        return job
    return {**job, "activity": act}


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
        code = jobs_mod.job_exit(job)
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
