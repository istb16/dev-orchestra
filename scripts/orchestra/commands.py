"""The 2.0 command line: the parser, the dispatch, and the exit codes every command shares.

The design half: ``start``, ``status``, ``questions ask|record|answer|show``,
``design``, ``design review``, ``design approve`` and ``triage --design``.
The code half: ``implement``, ``test``, ``review``, ``triage``, ``fix``,
``accept`` and ``stop clear``. Beside them ``jobs wait|list|show|cancel``,
``hooks install|uninstall|status``, ``--version`` and the ``__worker`` a
detached job -- or one unit of ``implement`` -- is started with. A 1.x command
(``doctor``, ``run``, ``config``, ``units``...) is no command here and exits 2
as argparse refuses any unknown choice.

While a scope stop is recorded, every command but ``status``, ``jobs``,
``hooks`` and ``stop clear`` exits 10 before it asks git anything
(``stage_context.stop_before_git``).

Every command takes ``[--workflow ID] [--json]``, before or after its name.
The exit codes:

- 0: done;
- 1: a run failed (the role's CLI, or every reviewer);
- 2: refused -- the order, a gate, the cast, an argument; nothing was run;
- 3: a budget or a round cap is spent: report to the human instead of retrying;
- 4: ``jobs wait`` returned with a job still running (``jobs.EXIT_STILL_RUNNING``);
- 5: the plan is not approved (``approval.EXIT_APPROVAL_REQUIRED``);
- 6: questions are waiting for the human's answers;
- 7: merge conflicts, for the human to resolve (``units.EXIT_CONFLICTS``);
- 10: a scope stop is recorded (``stage_gate.EXIT_SCOPE_STOP``): touch nothing.

``jobs wait`` exits with a detached stage's own exit when it recorded one
(``stage_exit``): 3, 5, 6, 7 and 10 as the foreground command would.

The parser never prints usage and exits by itself: an error is said on
stderr and returned as 2, so the entry, a test and a stage worker all see one
exit code. ``allow_abbrev`` is off: ``--detach`` must not be reachable as
``--d``, nor ``--note`` as ``--n``, on a command that records a human gate.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Optional, Sequence, Tuple

from . import PROGRAM, WORKER_COMMAND, __version__, activity, approval, host, ledger, stage_gate
from . import jobs as jobs_mod
from . import questions as questions_mod
from . import units as units_mod
from .console import err, out

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED
EXIT_BUDGET_EXHAUSTED = ledger.EXIT_BUDGET_EXHAUSTED
EXIT_STILL_RUNNING = jobs_mod.EXIT_STILL_RUNNING
EXIT_APPROVAL_REQUIRED = approval.EXIT_APPROVAL_REQUIRED
EXIT_QUESTIONS_PENDING = questions_mod.EXIT_QUESTIONS_PENDING
EXIT_CONFLICTS = units_mod.EXIT_CONFLICTS
EXIT_SCOPE_STOP = stage_gate.EXIT_SCOPE_STOP

#: The commands a recorded scope stop does not refuse: they read, or lift it.
STOP_EXEMPT = ("status", "jobs", "hooks", "stop")


class UsageError(Exception):
    """An argument argparse refused: said on stderr, exit 2."""


class _Parser(argparse.ArgumentParser):
    """Raises instead of printing usage and exiting; the subparsers it makes are of this class too."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        raise UsageError("%s: %s" % (self.prog, message))


def _cursor(text: str) -> Tuple[Optional[str], int]:
    """``N``, or ``ID=N`` naming the job the cursor is for (1.x ``_job_cursor``)."""
    job_id, sep, count = text.rpartition("=")
    if sep and not job_id:
        raise argparse.ArgumentTypeError("%r names no job before its =" % text)
    return (job_id if sep else None, _bounded(0, activity.SINCE_MAX)(count))


def _bounded(low: int, high: int) -> Any:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a whole number" % text) from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError("%d is not between %d and %d" % (value, low, high))
        return value

    return parse


def _seconds(allow_zero: bool) -> Any:
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a number of seconds" % text) from None
        if value != value or value < 0 or (value == 0 and not allow_zero) or value == float("inf"):
            raise argparse.ArgumentTypeError("%r is not a usable number of seconds" % text)
        return value

    return parse


def _common(parser: argparse.ArgumentParser) -> None:
    """``--workflow`` and ``--json`` after a command's name, or its action's, too.

    A subparser parses into a namespace of its own and copies every
    attribute of it over its parent's, defaults included. A dest of their
    own keeps these from turning the top level's ``--json status`` back into
    False; no default at all (``SUPPRESS``) keeps an action's parser from
    doing the same to its command's: ``design --workflow X approve`` must
    approve in X, and ``questions --json show`` print JSON. Given at both
    levels, the action's wins.
    """
    parser.add_argument("--workflow", dest="workflow_local", default=argparse.SUPPRESS, metavar="ID")
    parser.add_argument("--json", dest="json_local", action="store_true", default=argparse.SUPPRESS)


def _sub(parent: Any, name: str, help_text: str) -> argparse.ArgumentParser:
    parser = parent.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
    _common(parser)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROGRAM, allow_abbrev=False, description="dev-orchestra 2.0")
    parser.add_argument("--workflow", default=None, metavar="ID", help="the workflow to act on")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    start = _sub(commands, "start", "resolve the cast, freeze the tests and keep the request")
    start.add_argument("--request", required=True, metavar="FILE", help="the task, as a file (- for stdin)")

    _sub(commands, "status", "where this workflow is")

    questions = _sub(commands, "questions", "the questions asked before the plan")
    q_sub = questions.add_subparsers(dest="questions_command", metavar="ACTION", required=True)
    ask = _sub(q_sub, "ask", "run the questioner seat and record what it asks")
    ask.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")
    record = _sub(q_sub, "record", "record question blocks from a file")
    record.add_argument("--file", required=True, metavar="F", help="the blocks (- for stdin)")
    record.add_argument("--by", choices=questions_mod.ASKERS, default="orchestrator")
    answer = _sub(q_sub, "answer", "record the human's answer, as given")
    answer.add_argument("ids", nargs="+", metavar="ID")
    answer.add_argument("--option", default=None, metavar="KEY")
    answer.add_argument("--text", default=None)
    answer.add_argument("--delegate", action="store_true")
    answer.add_argument("--revise", action="store_true")
    show = _sub(q_sub, "show", "the recorded questions and answers")
    show.add_argument("--open", dest="open_only", action="store_true")

    design = _sub(commands, "design", "run the architect seat; or review / approve the plan")
    design.add_argument("--detach", dest="design_detach", action="store_true", help="run as a job")
    d_sub = design.add_subparsers(dest="design_command", metavar="ACTION")
    review = _sub(d_sub, "review", "one design round over the plan, by the cast's design-review seats")
    review.add_argument("--detach", action="store_true", help="run as a job")
    approve = _sub(d_sub, "approve", "record the human's yes to the plan, with their words")
    approve.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")

    triage = _sub(commands, "triage", "the conductor's decision on review findings")
    triage.add_argument("ids", nargs="*", metavar="ID")
    triage.add_argument("--design", action="store_true", help="findings of the design review")
    triage.add_argument(
        "--status", default=None, help="accepted (with --note), rejected, duplicate or needs-investigation"
    )
    triage.add_argument("--note", default=None)

    implement = _sub(commands, "implement", "run the implementer seat on the approved plan, guarded")
    implement.add_argument("--unit", default=None, metavar="NAME", help="run this one unit of ## Units again")
    implement.add_argument(
        "--continue",
        dest="continue_run",
        action="store_true",
        help="go on once the merge conflicts are resolved",
    )
    implement.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")

    test = _sub(commands, "test", "run the frozen test commands, guarded")
    test.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")

    code_review = _sub(commands, "review", "one code review round over the tested tree")
    code_review.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")

    fix = _sub(commands, "fix", "run the fixer seat on the accepted findings, in a worktree of its own")
    fix.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")

    accept = _sub(commands, "accept", "record the human's acceptance of the working tree, with their words")
    accept.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")

    stop = _sub(commands, "stop", "the recorded scope stop")
    s_sub = stop.add_subparsers(dest="stop_command", metavar="ACTION", required=True)
    s_clear = _sub(s_sub, "clear", "lift the scope stop, on the human's say-so")
    s_clear.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")

    jobs = _sub(commands, "jobs", "detached stages")
    j_sub = jobs.add_subparsers(dest="jobs_command", metavar="ACTION", required=True)
    _sub(j_sub, "list", "every recorded job, newest first")
    j_show = _sub(j_sub, "show", "one job")
    j_show.add_argument("job_id")
    j_show.add_argument("--output", action="store_true", help="also print its output")
    j_show.add_argument("--since", type=_bounded(0, activity.SINCE_MAX), default=0)
    j_show.add_argument("--activity", type=_bounded(0, activity.LATEST_MAX), default=10)
    j_wait = _sub(j_sub, "wait", "wait for jobs, with a deadline of your own")
    j_wait.add_argument("job_ids", nargs="+", metavar="job_id")
    j_wait.add_argument("--any", action="store_true")
    j_wait.add_argument("--timeout", type=_seconds(allow_zero=True), default=None)
    j_wait.add_argument("--poll", type=_seconds(allow_zero=False), default=1.0)
    j_wait.add_argument("--since", type=_cursor, action="append", default=[], metavar="[ID=]N")
    j_wait.add_argument("--activity", type=_bounded(0, activity.LATEST_MAX), default=10)
    j_cancel = _sub(j_sub, "cancel", "stop a running job")
    j_cancel.add_argument("job_id")

    hooks = _sub(commands, "hooks", "the reply-language hooks of Claude Code")
    h_sub = hooks.add_subparsers(dest="hooks_command", metavar="ACTION", required=True)
    h_install = _sub(h_sub, "install", "add the hooks, or bring them up to date")
    h_install.add_argument("--dry-run", action="store_true")
    h_uninstall = _sub(h_sub, "uninstall", "take them out")
    h_uninstall.add_argument("--dry-run", action="store_true")
    _sub(h_sub, "status", "whether they are installed")
    return parser


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    """The parsed arguments; :class:`UsageError` for anything argparse refuses."""
    return build_parser().parse_args(list(argv))


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run one command; its exit code. The entry has already hardened git and fixed the console."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--version"]:
        out("%s %s" % (PROGRAM, __version__))
        return EXIT_OK
    if argv and argv[0] == WORKER_COMMAND:
        # lazy: the worker loads no stage and no argument parser
        from . import worker

        return worker.main(argv)
    try:
        args = _parse(argv)
    except UsageError as exc:
        err(str(exc))
        return EXIT_REFUSED
    except SystemExit as exc:  # --help: argparse printed it and asks to exit
        return exc.code if isinstance(exc.code, int) else EXIT_OK
    if args.command != "hooks":
        host.refresh()
    return dispatch(args)


def _workflow(args: argparse.Namespace) -> str:
    return getattr(args, "workflow_local", None) or args.workflow or ""


def _as_json(args: argparse.Namespace) -> bool:
    return bool(args.json or getattr(args, "json_local", False))


def dispatch(args: argparse.Namespace) -> int:
    """Send parsed ``args`` to their handler. Handlers are imported here, so ``--version`` loads none."""
    command = args.command
    cwd = os.getcwd()
    as_json = _as_json(args)
    if command == "hooks":
        if args.hooks_command == "install":
            return host.hooks_install(args.dry_run, cwd)
        if args.hooks_command == "uninstall":
            return host.hooks_uninstall(args.dry_run)
        return host.hooks_status(as_json, cwd)

    # lazy: ``hooks`` loads no workflow
    from . import stage_context

    if command not in STOP_EXEMPT:
        # Before open_context, which asks git for the repository's top: after
        # a scope stop no git call is made (T2 plan, 4a).
        stopped = stage_context.stop_before_git(cwd, _workflow(args))
        if stopped:
            return stage_context.refuse(stopped)

    read_only = command in ("status", "jobs") or (command == "questions" and args.questions_command == "show")
    try:
        ctx = stage_context.open_context(
            cwd, _workflow(args), as_json=as_json, create=command == "start", need_store=not read_only
        )
    except stage_context.ContextError as exc:
        err(str(exc))
        return EXIT_REFUSED
    if command in ("status", "jobs"):
        return _status_or_jobs(ctx, args)
    if command in ("implement", "test", "fix", "stop"):
        return _build(ctx, args)
    if command in ("review", "accept") or (command == "triage" and not args.design):
        return _review(ctx, args)

    # lazy: ``status`` and ``jobs`` load no stage module
    from . import stages_design as stages

    if command == "start":
        return stages.start(ctx, args.request)
    if command == "questions":
        action = args.questions_command
        if action == "ask":
            return stages.questions_ask(ctx, args.detach)
        if action == "record":
            return stages.questions_record(ctx, args.file, args.by)
        if action == "answer":
            return stages.questions_answer(ctx, args.ids, args.option, args.text, args.delegate, args.revise)
        return stages.questions_show(ctx, args.open_only)
    if command == "design":
        action = args.design_command
        if action is None:
            return stages.design(ctx, args.design_detach)
        if args.design_detach:
            err("--detach goes after `design %s`" % action)
            return EXIT_REFUSED
        if action == "review":
            return stages.design_review(ctx, args.detach)
        return stages.design_approve(ctx, args.note)
    return stages.triage_design(ctx, args.ids, args.status, args.note)


def _build(ctx: Any, args: argparse.Namespace) -> int:
    """``implement``, ``test``, ``fix`` and ``stop clear``: the stages that run what a role wrote."""
    # lazy: only these commands run the build stages
    from . import stages_build

    if args.command == "implement":
        return stages_build.implement(ctx, args.detach, args.unit, args.continue_run)
    if args.command == "test":
        return stages_build.test(ctx, args.detach)
    if args.command == "fix":
        return stages_build.fix(ctx, args.detach)
    return stages_build.stop_clear(ctx, args.note)


def _review(ctx: Any, args: argparse.Namespace) -> int:
    """``review``, ``triage`` of code findings, and ``accept``."""
    # lazy: only these commands run the code review stages
    from . import stages_review

    if args.command == "review":
        return stages_review.review_round(ctx, args.detach)
    if args.command == "accept":
        return stages_review.accept(ctx, args.note)
    return stages_review.triage(ctx, args.ids, args.status, args.note)


def _status_or_jobs(ctx: Any, args: argparse.Namespace) -> int:
    """``status`` and ``jobs *``: read-only, so no stage module is loaded for them."""
    # lazy: only these two commands read it
    from . import status as status_mod

    if args.command == "status":
        return status_mod.status(ctx)
    action = args.jobs_command
    if action == "list":
        return status_mod.jobs_list(ctx)
    if action == "show":
        return status_mod.jobs_show(ctx, args.job_id, args.since, args.activity, args.output)
    if action == "wait":
        return status_mod.jobs_wait(
            ctx, args.job_ids, args.any, args.timeout, args.poll, args.since, args.activity
        )
    return status_mod.jobs_cancel(ctx, args.job_id)
