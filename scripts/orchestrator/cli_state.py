"""The state, budget, token and summary commands."""

from __future__ import annotations

import argparse
import os
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import activity as activity_mod
from . import config as config_mod
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import optimization_render as opt_render
from . import optimization_report as opt_report
from . import review as review_mod
from . import units_run
from . import workflow as workflow_mod
from . import workspace as ws
from .cli_args import _add_command_group, _add_json_flag, _bounded_int, _seconds
from .cli_common import _emit_json, _err, _ledger, _out, _workspace, _workspace_and_config, _wrote_plan

# --------------------------------------------------------------------------- state


def cmd_jobs_list(args: argparse.Namespace) -> int:
    workspace = _workspace(args)
    found = jobs_mod.list_jobs(workspace)
    if args.json:
        _emit_json(found)
        return 0
    if not found:
        _out("No jobs recorded.")
        return 0
    for job in found:
        _out(
            "%-34s %-10s %-14s %s"
            % (job.get("id"), job.get("status"), job.get("stage"), job.get("started_at"))
        )
    return 0


def cmd_jobs_show(args: argparse.Namespace) -> int:
    workspace, loaded = _workspace_and_config(args)
    job = jobs_mod.read_job(workspace, args.job_id)
    if job is None:
        _err("no such job: %s" % args.job_id)
        return 2
    progress = loaded.progress_settings()
    act = jobs_mod.read_activity(workspace, job, args.since, args.activity, progress.quiet_notice_seconds)
    if args.json:
        _emit_json(_with_activity(job, act))
        return 0
    _out(jobs_mod.render(job, act))
    if args.output and job.get("output_file"):
        _out("")
        _out(ws.read_text(str(job["output_file"])))
    return 0


def _with_activity(job: Dict[str, Any], act: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``job`` as ``--json`` prints it: with an ``activity`` key only when the
    job has an activity file. The record on disk is not changed."""
    if act is None:
        return job
    return {**job, "activity": act}


def cmd_jobs_wait(args: argparse.Namespace) -> int:
    """Bounded wait: returning while the job runs is an outcome, not an error."""
    workspace, loaded = _workspace_and_config(args)
    for job_id in args.job_ids:
        if jobs_mod.read_job(workspace, job_id) is None:
            _err("no such job: %s" % job_id)
            return 2
    cursors = _cursors(args)
    if cursors is None:
        return 2
    # Without --timeout, one wait is progress.wait_seconds: one report's worth,
    # or longer when no report is wanted.
    progress = loaded.progress_settings()
    timeout = progress.wait_seconds if args.timeout is None else args.timeout
    until = _turns_stuck(workspace, args.job_ids, progress.quiet_notice_seconds)
    if len(args.job_ids) > 1:
        return _wait_for_jobs(args, workspace, progress, timeout, cursors, until)
    job = jobs_mod.wait(workspace, args.job_ids[0], timeout=timeout, poll=args.poll, until=until)
    since = cursors.get(args.job_ids[0], 0)
    act = jobs_mod.read_activity(workspace, job, since, args.activity, progress.quiet_notice_seconds)
    if args.json:
        _emit_json(_with_activity(job, act))
    else:
        _out(jobs_mod.render(job, act))
        if job.get("status") == "succeeded" and job.get("output_file"):
            _out("")
            _out(ws.read_text(str(job["output_file"])))
    if job.get("waited_out"):
        return 4
    # A refused `--output` write exits non-zero in the foreground, and waiting
    # on the job is the same caller asking the same question about the same
    # file. The run may well have succeeded; the file it was told to fill did
    # not get filled, and that is what the next command in the chain reads.
    if job.get("output_written") is False:
        return 1
    return 0 if job.get("status") == "succeeded" else 1


#: How often the early return of ``jobs wait`` reads a job's activity, and so
#: how late the stuck note can reach the user however long the wait is. The
#: same figure caps the wait's sleep (``jobs.UNTIL_POLL_SECONDS``), so the two
#: cannot drift apart.
STUCK_CHECK_SECONDS = jobs_mod.UNTIL_POLL_SECONDS


def _turns_stuck(
    workspace: ws.Workspace, job_ids: List[str], quiet_notice_seconds: int
) -> Optional[Callable[[Dict[str, Any]], bool]]:
    """The ``until`` of ``jobs wait``: true once a job becomes ``may_be_stuck``.

    True only on the change from not stuck to stuck: one already stuck when
    the wait begins has its note in each report, and ending every wait on it
    would undo the long wait. Once it recovers, turning stuck again ends the
    wait like any other. None when the stuck notice is off. Each job's
    activity is read at most every :data:`STUCK_CHECK_SECONDS`.
    """
    if quiet_notice_seconds <= 0:
        return None
    #: Each running job's last read: when, and whether it was stuck then.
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


def _cursors(args: argparse.Namespace) -> Optional[Dict[str, int]]:
    """Each job's ``--since``; a job not named starts from 0. None, said, when they cannot be told apart.

    With one id a bare number is its cursor, as it always was; with several
    each takes ``ID=N``, since each job has a line count of its own.
    """
    cursors: Dict[str, int] = {}
    for job_id, count in args.since:
        if job_id is None:
            if len(args.job_ids) > 1:
                _err("--since %d: with several jobs, give each one's cursor as --since ID=N" % count)
                return None
            job_id = args.job_ids[0]
        elif job_id not in args.job_ids:
            _err("--since %s=%d: %s is not one of the jobs waited for" % (job_id, count, job_id))
            return None
        cursors[job_id] = count
    return cursors


def _wait_for_jobs(
    args: argparse.Namespace,
    workspace: ws.Workspace,
    progress: config_mod.Progress,
    timeout: float,
    cursors: Dict[str, int],
    until: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> int:
    """``jobs wait`` with several ids: all of them, or with ``--any`` the first to finish.

    Each job's activity is read from its own cursor, and the ``next:`` line
    is one command carrying every running job's. Exit 4 when the wait ran
    out, 1 when a finished job failed (or its ``--output`` was refused),
    otherwise 0.
    """
    found = jobs_mod.wait_many(
        workspace, args.job_ids, args.any, timeout=timeout, poll=args.poll, until=until
    )
    quiet = progress.quiet_notice_seconds
    reports = []
    for job in found:
        since = cursors.get(str(job.get("id")), 0)
        reports.append((job, jobs_mod.read_activity(workspace, job, since, args.activity, quiet)))
    if args.json:
        _emit_json({"jobs": [_with_activity(job, act) for job, act in reports]})
    else:
        for index, (job, act) in enumerate(reports):
            if index:
                _out("")
            _out(jobs_mod.render(job, act, several=True))
            if job.get("status") == "succeeded" and job.get("output_file"):
                _out("")
                _out(ws.read_text(str(job["output_file"])))
        running = [(job, act) for job, act in reports if job.get("status") not in jobs_mod.FINISHED]
        if running:
            ids = " ".join(str(job.get("id")) for job, _ in running)
            since = "".join(
                " --since %s=%d" % (job.get("id"), int(act.get("count") or 0))
                for job, act in running
                if act is not None
            )
            _out("")
            _out("next: jobs wait %s%s%s" % (ids, " --any" if args.any else "", since))
    if any(job.get("waited_out") for job in found):
        return 4
    finished = [job for job in found if job.get("status") in jobs_mod.FINISHED]
    if any(job.get("output_written") is False or job.get("status") != "succeeded" for job in finished):
        return 1
    return 0


def cmd_jobs_cancel(args: argparse.Namespace) -> int:
    workspace = _workspace(args)
    try:
        job = jobs_mod.cancel(workspace, args.job_id)
    except KeyError:
        _err("no such job: %s" % args.job_id)
        return 2
    if job.get("unit") and job.get("status") == "cancelled":
        name = str(job["unit"])
        cancelled = units_run.cancel(workspace, name, job.get("id"))
        if cancelled.worktree_kept:
            _err("warning: %s's worktree could not be removed; units clean tries again" % name)
        if cancelled.left_in_tree:
            _err(
                "warning: %s ran in place; its edits stay in the working tree: %s"
                % (name, ", ".join(cancelled.left_in_tree))
            )
    _out(jobs_mod.render(job))
    # The worker may still be running, so the job was left unfinished.
    return 1 if job.get("not_stopped") else 0


def cmd_budget_show(args: argparse.Namespace) -> int:
    book = _ledger(args)
    summary = book.summary()
    if args.json:
        _emit_json(summary)
        return 0
    _out("Workflow started: %s" % summary["started_at"])
    for stage, entry in summary["budgets"].items():
        _out("  %-14s %d/%d used" % (stage, entry["used"], entry["limit"]))
    total = summary["total_delegated_runs"]
    _out("  %-14s %s/%s used" % ("delegated runs", total["used"], total["limit"]))
    runtime = summary["runtime"]
    if runtime["remaining"] is not None:
        # Shown as used/limit like every other budget above it, and labelled:
        # this counts delegated execution, not how long the workflow has been
        # open, so a figure far below the wall clock is not a bug.
        _out("  %-14s %.0f/%ss used (delegated execution)" % ("runtime", runtime["used"], runtime["limit"]))
    # Whether or not the cap is on: the figure says what the runs cost, not
    # how close they are to a limit.
    if runtime["suspended"]:
        _out(
            "  %-14s %.0fs of delegated run time spent asleep was not charged"
            % ("runtime", runtime["suspended"])
        )
    for stage, repeats in (summary["signatures"] or {}).items():
        if repeats and int(repeats) > 1:
            _out("  %-14s same outcome %s times in a row" % (stage, repeats))
    for stage, entry in (summary["passes"] or {}).items():
        # One attempt covers every piece of a pass; only a rerun spends another.
        _out(
            "  %-14s pass open: %s run (plan %s)"
            % (stage, ", ".join(entry["pieces"]) or "none", entry["key"][:12] or "not approved")
        )
    return 0


def cmd_budget_consume(args: argparse.Namespace) -> int:
    """Claim an attempt at a stage the orchestrator runs itself, such as tests."""
    book = _ledger(args)
    try:
        book.consume(args.stage, force=args.force)
    except ledger_mod.BudgetExhausted as exc:
        _err("refusing another %s attempt: %s" % (args.stage, exc))
        _err("Report what is still failing instead of retrying.")
        return ledger_mod.EXIT_BUDGET_EXHAUSTED
    remaining = book.remaining(args.stage)
    suffix = "" if remaining is None else " (%d left)" % remaining
    _out("%s attempt recorded%s" % (args.stage, suffix))
    return 0


def cmd_budget_reset(args: argparse.Namespace) -> int:
    _ledger(args).reset()
    # It used to claim a fresh workflow, which was wrong twice over: the work
    # done so far is still the same workflow, and the token account survives a
    # reset. Saying otherwise invited reading `tokens show` as a contradiction.
    _out("Budgets reset; the token account is kept.")
    return 0


_TOKEN_ROW = "  %-18s %5s %9s %9s %9s %9s %9s %7s %9s"


def _token_row(name: str, account: Dict[str, Any]) -> str:
    def num(field: str) -> str:
        value = int(account.get(field) or 0)
        return ws.fmt_int(value) if value else "-"

    def tool(field: str) -> str:
        """Unreported prints ``-``; a measured zero prints ``0``.

        ``num`` renders both as ``-``, which is right for tokens -- a run that
        billed nothing did not happen -- and wrong here: a reviewer that opened
        no files is a result, and the finding this whole count exists to
        produce. Only ``tool_reported_runs`` separates the two.
        """
        if not int(account.get("tool_reported_runs") or 0):
            return "-"
        return ws.fmt_int(int(account.get(field) or 0))

    runs = "%s/%s" % (account.get("measured_runs") or 0, account.get("runs") or 0)
    cost = float(account.get("cost_usd") or 0.0)
    return _TOKEN_ROW % (
        name,
        runs,
        num("input_tokens"),
        num("output_tokens"),
        num("total_tokens"),
        num("billed_tokens"),
        ws.fmt_usd(cost) if cost else "-",
        tool("tool_uses"),
        tool("tool_output_chars"),
    )


def cmd_tokens_show(args: argparse.Namespace) -> int:
    """What the workflow has spent. Accounting only -- it refuses nothing."""
    book = _ledger(args)
    report = book.token_report()
    if args.json:
        _emit_json(report)
        return 0
    for line in _token_lines(report):
        _out(line)
    return 0


def _token_lines(report: Dict[str, Any]) -> List[str]:
    """``tokens show`` as text: the table, then a note for each way it falls short."""
    totals = report["totals"]
    if not totals["runs"]:
        return ["No delegated runs recorded yet."]

    header = ("stage", "meas.", "input", "output", "total", "billed", "cost", "tools", "tool out")
    lines = [_TOKEN_ROW % header]
    for stage, account in sorted(report["by_stage"].items()):
        lines.append(_token_row(stage, account))
    lines.append(_token_row("ALL", totals))
    if report["by_label"]:
        lines.append("")
        lines.append("Per reviewer and tier:")
        for label, account in sorted(report["by_label"].items()):
            lines.append(_token_row(label, account))

    lines.append("")
    chars = int(totals.get("prompt_chars") or 0)
    if chars:
        lines.append(
            "Prompt text this repo composed: %s chars over %d run(s). "
            "That is the part it can shorten." % (ws.fmt_int(chars), totals["runs"])
        )
    reported_tools = int(totals.get("tool_reported_runs") or 0)
    if reported_tools:
        lines.append(
            "`tools` counts every tool call, whatever it was called. `tool out` is what "
            "those tools printed back -- not source read: `wc -l` returns 3 characters "
            "for a 200-line file and `cat` returns the file. How much of this repository "
            "a delegated run actually read is not knowable from here."
        )
    silent_tools = max(int(totals["runs"]) - reported_tools, 0)
    if silent_tools:
        lines.append(
            "%d of %d run(s) reported no tool activity (Codex does not); the tool "
            "columns cover only the runs that did." % (silent_tools, totals["runs"])
        )
    if not report["complete"]:
        silent = int(totals["runs"]) - int(totals["measured_runs"])
        lines.append(
            "%d of %d run(s) reported no usage, so every total above is a floor, "
            "not a total." % (silent, totals["runs"])
        )
    if not report.get("priced", True):
        unpriced = int(totals["runs"]) - int(totals.get("priced_runs") or 0)
        lines.append(
            "%d of %d run(s) reported tokens but no cost, so the cost column is a "
            "floor even where the token counts are not. Comparing providers on it "
            "understates the ones that price nothing." % (unpriced, totals["runs"])
        )
    return lines


def _workflows_recorded(args: argparse.Namespace, workspace: ws.Workspace) -> List[Dict[str, Any]]:
    """Each workflow's run log, with the workspace its review reports are in.

    Kept apart per workflow, where ``_rounds_recorded`` flattens them: an
    event names its round by a sha and an iteration, and both repeat from one
    workflow to the next, so matching an event to the report of its round only
    means something inside one workflow. Which workflows are read is the same
    rule as there.
    """
    if getattr(args, "workflow", ""):
        return [
            {
                "workflow": workspace.workflow,
                "workspace": workspace,
                "events": list(workspace.read_state().get("events") or []),
            }
        ]

    found: List[Dict[str, Any]] = []
    for entry in workflow_mod.listing(workspace.container):
        state = ws.read_json(os.path.join(entry["dir"], "state.json"), {}) or {}
        # Not a mapping reads as nothing recorded, as it does in the listing.
        events = state.get("events") if isinstance(state, dict) else None
        if isinstance(events, list):
            found.append(
                {
                    "workflow": entry["workflow"],
                    "workspace": ws.Workspace(workspace.root, workspace.container, entry["workflow"]),
                    "events": [item for item in events if isinstance(item, dict)],
                }
            )
    if not any(item["events"] for item in found):
        # Nothing recorded in any workflow: this one's own state, empty or not.
        events = [item for item in (workspace.read_state().get("events") or []) if isinstance(item, dict)]
        found = [{"workflow": workspace.workflow, "workspace": workspace, "events": events}]
    return found


def _rounds_recorded(
    args: argparse.Namespace,
    workspace: ws.Workspace,
    workflows: Optional[List[Dict[str, Any]]] = None,
) -> "tuple[List[Dict[str, Any]], str]":
    """Every review round recorded in this project, and what was read.

    A level's effect is a rate -- how often it refused a round, how often it
    cut the panel -- and a rate needs rounds. Reading the run log rather than
    the ledger was what supplied them, because `budget reset` starts a fresh
    ledger while the event log keeps accumulating. Splitting the run log per
    workflow took that away again: one workflow is a handful of rounds, which
    is not a rate. So the default reads every workflow here.

    `--workflow` narrows it to one, which is the question "what did the level
    do *in this piece of work*" rather than "in this repository".

    ``workflows`` is what ``_workflows_recorded`` returned, for a caller that
    needs both views and should read the logs once.
    """
    if workflows is None:
        workflows = _workflows_recorded(args, workspace)
    events = [event for item in workflows for event in item["events"]]
    if getattr(args, "workflow", ""):
        return events, workspace.relative(workspace.state_path)

    # One sequence out of several logs. The counts do not depend on the order,
    # but "what happened over time" reads wrong when it is per directory.
    events.sort(key=lambda item: str(item.get("at") or ""))
    return events, workspace.relative(workspace.container)


def cmd_optimization_report(args: argparse.Namespace) -> int:
    """What the level decided, over every round this project has recorded."""
    workspace = _workspace(args)
    workflows = _workflows_recorded(args, workspace)
    events, source = _rounds_recorded(args, workspace, workflows)
    report = opt_report.summarise_rounds(events)
    # Beside the event summary rather than inside it: that one reads the run
    # log alone, and what a round found is only in the round's report.
    inputs = _scorecard_inputs(workflows)
    report["scorecard"] = opt_report.reviewer_scorecard(inputs)
    # Only once a round has a record: under `rules` the report stays as it was.
    judged = opt_report.risk_judge_summary(inputs)
    if judged["rounds"]:
        report["risk_judge"] = judged
    report["architect_revisions"] = opt_report.architect_revisions(
        [(item["events"], _wrote_plan(item["workspace"])) for item in workflows]
    )
    report["tiers"] = opt_report.tier_choices([item["events"] for item in workflows])
    # Only once a unit ran, merged with a conflict or was judged: without units
    # the report stays as it was.
    units = opt_report.units_summary(_units_inputs(workflows))
    if units:
        report["units"] = units
    if args.json:
        _emit_json(report)
        return 0

    for line in opt_render.report_lines(report, source):
        _out(line)
    return 0


def _units_inputs(workflows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per workflow for ``opt_report.units_summary``: its run log and judge records.

    The records are in the workflow's state rather than its run log, so they
    are read from there.
    """
    return [
        {
            "workflow": item["workflow"],
            "events": item["events"],
            "units_judge": item["workspace"].read_state().get("units_judge"),
        }
        for item in workflows
    ]


def _scorecard_inputs(workflows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One entry per workflow and stage, for ``opt_report.reviewer_scorecard``.

    Per workflow, because a round is matched to its report by a sha and an
    iteration, and both repeat across workflows. Per stage, because the design
    review keeps its reports in a directory of its own.
    """
    inputs = []
    for item in workflows:
        scopes = (
            ("code", "review", item["workspace"]),
            ("design", "design_review", item["workspace"].design_review()),
        )
        for stage, name, scope in scopes:
            events = [
                event
                for event in item["events"]
                if isinstance(event, dict) and event.get("stage") == name and event.get("status") == "ok"
            ]
            inputs.append(
                {
                    "workflow": item["workflow"],
                    "stage": stage,
                    "events": events,
                    "rounds": review_mod.recorded_rounds(scope),
                }
            )
    return inputs


def cmd_progress_record(args: argparse.Namespace) -> int:
    """Record a stage outcome so a loop that achieves nothing can be stopped."""
    book = _ledger(args)
    repeats = book.register_signature(args.stage, args.signature)
    allowed = int(book.settings.get("max_repeats_without_progress") or 0)
    stop = bool(allowed and repeats >= allowed)
    if args.json:
        _emit_json({"stage": args.stage, "repeats": repeats, "stop": stop})
    elif stop:
        _out(
            "%s has produced the same outcome %d times: stop and report, since "
            "retrying is not making progress." % (args.stage, repeats)
        )
    else:
        _out("%s outcome recorded (seen %d time(s))." % (args.stage, repeats))
    return 0


# --------------------------------------------------------------------------- parser


def _job_cursor(text: str) -> "tuple[Optional[str], int]":
    """An argparse type: ``N``, or ``ID=N`` naming the job the cursor is for."""
    job_id, sep, count = text.rpartition("=")
    if sep and not job_id:
        raise argparse.ArgumentTypeError("%r names no job before its =" % text)
    return (job_id if sep else None, _bounded_int(0, activity_mod.SINCE_MAX)(count))


def _add_activity_flags(parser: argparse.ArgumentParser, *, per_job: bool = False) -> None:
    if per_job:
        parser.add_argument(
            "--since",
            type=_job_cursor,
            action="append",
            default=[],
            metavar="[ID=]N",
            help="only tool uses after this one (the cursor `next:` prints); with several jobs, "
            "ID=N for each, repeated",
        )
    else:
        parser.add_argument(
            "--since",
            type=_bounded_int(0, activity_mod.SINCE_MAX),
            default=0,
            help="only tool uses after this one (the cursor `next:` prints)",
        )
    parser.add_argument(
        "--activity",
        type=_bounded_int(0, activity_mod.LATEST_MAX),
        default=10,
        help="how many of the latest tool uses to show (default 10)",
    )


def _add_jobs_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    jobs_sub = _add_command_group(subparsers, "jobs", "detached runs, so no call blocks forever")
    jobs_list = jobs_sub.add_parser("list", help="every recorded job, newest first")
    _add_json_flag(jobs_list)
    jobs_list.set_defaults(func=cmd_jobs_list)

    jobs_show = jobs_sub.add_parser("show", help="one job")
    jobs_show.add_argument("job_id")
    jobs_show.add_argument("--output", action="store_true", help="also print its output")
    _add_json_flag(jobs_show)
    _add_activity_flags(jobs_show)
    jobs_show.set_defaults(func=cmd_jobs_show)
    jobs_wait = jobs_sub.add_parser("wait", help="wait for jobs, with a deadline of your own")
    jobs_wait.add_argument("job_ids", nargs="+", metavar="job_id")
    jobs_wait.add_argument(
        "--any", action="store_true", help="with several jobs: return when the first one finishes"
    )
    jobs_wait.add_argument(
        "--timeout",
        type=_seconds(allow_zero=True),
        default=None,
        help=(
            "seconds to wait while it runs (default progress.wait_seconds: progress.interval_seconds,"
            " 180, or 540 under progress.updates false); a job turning stuck ends the wait early"
        ),
    )
    jobs_wait.add_argument("--poll", type=_seconds(), default=1.0)
    _add_json_flag(jobs_wait)
    _add_activity_flags(jobs_wait, per_job=True)
    jobs_wait.set_defaults(func=cmd_jobs_wait)
    jobs_cancel = jobs_sub.add_parser("cancel", help="stop a running job")
    jobs_cancel.add_argument("job_id")
    jobs_cancel.set_defaults(func=cmd_jobs_cancel)


def _add_budget_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    budget_sub = _add_command_group(subparsers, "budget", "attempt budgets that stop runaway loops")
    budget_show = budget_sub.add_parser("show", help="what has been spent")
    _add_json_flag(budget_show)
    budget_show.set_defaults(func=cmd_budget_show)
    budget_consume = budget_sub.add_parser("consume", help="claim an attempt at a stage")
    budget_consume.add_argument("stage", help="a stage the orchestrator runs itself, e.g. test")
    budget_consume.add_argument("--force", action="store_true")
    budget_consume.set_defaults(func=cmd_budget_consume)
    budget_reset = budget_sub.add_parser("reset", help="start the budgets again, keeping the token account")
    budget_reset.set_defaults(func=cmd_budget_reset)


def _add_tokens_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    # Separate from `budget` on purpose: attempts are enforced, tokens are only
    # counted, and putting them under one command invites reading one as the
    # other.
    tokens_sub = _add_command_group(subparsers, "tokens", "what the workflow has spent, per stage")
    tokens_show = tokens_sub.add_parser("show", help="the token account (reported, never enforced)")
    _add_json_flag(tokens_show)
    tokens_show.set_defaults(func=cmd_tokens_show)


def _add_optimization_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    optimization_parser = subparsers.add_parser(
        "optimization", help="what optimization.level has decided, over time"
    )
    optimization_sub = optimization_parser.add_subparsers(dest="optimization_command", required=True)
    optimization_report = optimization_sub.add_parser(
        "report", help="rounds refused, panels cut, and what that came to"
    )
    _add_json_flag(optimization_report)
    optimization_report.set_defaults(func=cmd_optimization_report)


def _add_progress_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    progress_sub = _add_command_group(subparsers, "progress", "detect a loop that is going nowhere")
    progress_record = progress_sub.add_parser("record", help="record a stage outcome signature")
    progress_record.add_argument("stage")
    progress_record.add_argument("--signature", required=True, help="e.g. the failing test summary")
    _add_json_flag(progress_record)
    progress_record.set_defaults(func=cmd_progress_record)
