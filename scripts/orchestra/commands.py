"""The 2.0 command line: the parser, the dispatch, and the exit codes every command shares.

The design half: ``start``, ``status``, ``questions ask|record|answer|show``,
``design``, ``design review``, ``design delegate``, ``design approve`` and
``triage --design``.
The code half: ``implement``, ``test``, ``review``, ``triage``, ``triage
--confirm``, ``fix``, ``accept`` and ``stop clear``; ``cast set`` (``cast_cmd``) changes who runs
them. What is merged already: ``review range`` (``range_review``) and ``release
sweep|check|defer|fix-check`` (``release``), which make and conclude workflows
of their own. The Projects: ``project save|show`` and ``task confirm``
(``project_commands``), ``task update|reject`` (``project_accept``), which
touch no workflow; ``start --task PROJECT.TASK`` starts one of their tasks
(``project_start``) and ``task accept`` (``project_accept``) accepts it with
its workflow. Beside them ``drive`` and ``drive status`` (``drive.py``), ``jobs
wait|list|show|cancel``, ``intervene``, ``hooks install|uninstall|status``,
``report metrics`` (``metrics``), ``doctor`` (``health``), ``config show|set``
(``config_cmd``), ``--version`` and the ``__worker`` a detached job -- or one
unit of ``implement`` -- is started with. An unknown command exits 2, refused
by argparse.

While a scope stop is recorded, every command but ``status``, ``jobs``,
``hooks``, ``intervene``, ``doctor``, ``drive status``, ``config show`` and ``stop clear``
exits 10 before it asks git anything (``stage_context.stop_before_git``); those open their
context with no git call (``stage_context.open_context_without_git``).
``doctor`` exits 0 or 1, a configuration that does not load included.

The records: each command is named for them (``interventions.begin``),
observed before its cast is loaded -- the records verified, what was edited
by hand recorded, the command classified against ``next.json`` -- and
concluded after its handler returns, or raises: its kinds
(``off-path-command``, ``manual-rerun``) and the new ``next.json`` are
written then. A refusal (2) writes neither. ``intervene --kind K --reason
TEXT`` records a hand action the CLI cannot see (``outside-cli``).

Every command takes ``[--workflow ID] [--json]``, before or after its name.
The exit codes:

- 0: done;
- 1: a run failed (the role's CLI, or every reviewer);
- 2: refused -- the order, a gate, the cast, an argument; nothing was run;
- 3: a budget or a round cap is spent: report to the human instead of retrying;
- 4: ``jobs wait`` returned with a job still running past its deadline (``jobs.EXIT_STILL_RUNNING``);
- 5: the plan is not approved, or ``design delegate`` leaves it to the human
  (``approval.EXIT_APPROVAL_REQUIRED``); under ``gates.level: A`` also the
  cast changed since the approval, or the triage a ``fix`` needs confirmed;
- 6: questions are waiting for the human's answers;
- 7: merge conflicts, for the human to resolve (``units.EXIT_CONFLICTS``);
- 9, ``release check`` only: a step of it fails, named on stderr and in ``--json``;
- 10: a scope stop is recorded (``stage_gate.EXIT_SCOPE_STOP``): touch nothing;
- 11-15, ``drive`` only: triage the findings (11), the accept gate (12), a
  step for the host (13), a test-infrastructure file changed since the last
  test (14), a cast whose required seats do not fit the budget (15, under
  ``gates.level: A``). 8 is reserved.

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
from typing import TYPE_CHECKING, Any, List, Optional, Sequence, Tuple

from . import PROGRAM, WORKER_COMMAND, __version__, activity, approval, host, ledger, pipeline, stage_gate
from . import jobs as jobs_mod
from . import questions as questions_mod
from . import units as units_mod
from .console import emit_json, err, out

if TYPE_CHECKING:
    from .project_start import TaskStart
    from .stage_context import Context

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED
EXIT_BUDGET_EXHAUSTED = ledger.EXIT_BUDGET_EXHAUSTED
EXIT_STILL_RUNNING = jobs_mod.EXIT_STILL_RUNNING
EXIT_APPROVAL_REQUIRED = approval.EXIT_APPROVAL_REQUIRED
EXIT_QUESTIONS_PENDING = questions_mod.EXIT_QUESTIONS_PENDING
EXIT_CONFLICTS = units_mod.EXIT_CONFLICTS
EXIT_SCOPE_STOP = stage_gate.EXIT_SCOPE_STOP
EXIT_NOT_READY = pipeline.EXIT_NOT_READY
#: ``drive``'s own stops (``pipeline.EXIT_*``); 8 stays reserved.
EXIT_TRIAGE = pipeline.EXIT_TRIAGE
EXIT_ACCEPT_GATE = pipeline.EXIT_ACCEPT_GATE
EXIT_HOST_STEP = pipeline.EXIT_HOST_STEP
EXIT_TEST_INFRA = pipeline.EXIT_TEST_INFRA
EXIT_CAST_INFEASIBLE = pipeline.EXIT_CAST_INFEASIBLE

#: The commands a recorded scope stop does not refuse: they read, record a
#: hand action, or lift it. ``doctor`` skips its merged check under one.
STOP_EXEMPT = ("status", "jobs", "hooks", "stop", "intervene", "doctor")
#: The actions a stop does not refuse either, of a command it does: they only read, and ask git nothing.
STOP_EXEMPT_ACTIONS = ("drive status", "config show")


#: The commands, and the actions of one, that run where the home cannot be opened. Not all of them are
#: read-only: ``report`` and ``doctor`` write the home's merged cache when they have one (and say so when
#: they could not).
STORE_OPTIONAL = ("status", "jobs", "report", "doctor")
STORE_OPTIONAL_ACTIONS = ("drive status", "config show", "questions show")


class UsageError(Exception):
    """An argument argparse refused: said on stderr, exit 2."""


class _Parser(argparse.ArgumentParser):
    """Raises instead of printing usage and exiting; the subparsers it makes are of this class too."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        raise UsageError("%s: %s" % (self.prog, message))


def _cursor(text: str) -> Tuple[Optional[str], int]:
    """``N``, or ``ID=N`` naming the job the cursor is for."""
    job_id, sep, count = text.rpartition("=")
    if sep and not job_id:
        raise argparse.ArgumentTypeError("%r names no job before its =" % text)
    return (job_id if sep else None, _up_to(activity.SINCE_MAX)(count))


def _up_to(high: int) -> Any:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a whole number" % text) from None
        if not 0 <= value <= high:
            raise argparse.ArgumentTypeError("%d is not between 0 and %d" % (value, high))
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


def _add_start(commands: Any) -> None:
    start = _sub(commands, "start", "resolve the cast, freeze the tests and keep the request")
    start.add_argument(
        "--request",
        default=None,
        metavar="FILE",
        help="the task, as a file (- for stdin); optional for a Project's task",
    )
    start.add_argument(
        "--task",
        default=None,
        metavar="ID",
        help="the issue this workflow is for (#463 or 463), or the Project's task to start here "
        "(PROJECT.TASK)",
    )


def _add_questions(commands: Any) -> None:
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
    answer.add_argument("--text", default=None, help="the human's own words, verbatim, on one line")
    answer.add_argument(
        "--delegate",
        action="store_true",
        help="leave it to the architect; --text is then the words the human said it with",
    )
    answer.add_argument("--revise", action="store_true")
    show = _sub(q_sub, "show", "the recorded questions and answers")
    show.add_argument("--open", dest="open_only", action="store_true")


def _add_design(commands: Any) -> None:
    design = _sub(commands, "design", "run the architect seat; or review / approve the plan")
    design.add_argument("--detach", dest="design_detach", action="store_true", help="run as a job")
    design.add_argument(
        "--from",
        dest="design_from",
        default=None,
        metavar="FILE",
        help="a small change: take the plan in FILE (- for stdin), with no architect or design review",
    )
    d_sub = design.add_subparsers(dest="design_command", metavar="ACTION")
    review = _sub(d_sub, "review", "one design round over the plan, by the cast's design-review seats")
    review.add_argument("--detach", action="store_true", help="run as a job")
    delegate = _sub(d_sub, "delegate", "let the rules and the approver approve it; 5 when the human must")
    delegate.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")
    approve = _sub(d_sub, "approve", "record the human's yes to the plan, with their words")
    approve.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")


def _add_triage(commands: Any) -> None:
    triage = _sub(commands, "triage", "the conductor's decision on review findings")
    triage.add_argument("ids", nargs="*", metavar="ID")
    triage.add_argument("--design", action="store_true", help="findings of the design review")
    triage.add_argument(
        "--confirm",
        action="store_true",
        help="record the human's yes to the triage before a fix (gates.level: A), with their words as "
        "--note; takes nothing else",
    )
    triage.add_argument(
        "--status",
        default=None,
        help="accepted (with --note), rejected, duplicate or needs-investigation; "
        "on a range or a sweep also pre-existing (with --note)",
    )
    triage.add_argument("--note", default=None)
    triage.add_argument(
        "--note-file",
        default=None,
        metavar="FILE",
        help="the note from a file (- is stdin), as UTF-8, kept as is",
    )
    triage.add_argument(
        "--scope",
        action="append",
        default=None,
        metavar="PATTERN",
        help="accepted only: a file, dir/ or glob the fix may change (repeat); default: the cited file",
    )
    triage.add_argument(
        "--not",
        dest="not_",
        action="append",
        default=None,
        metavar="TEXT",
        help="accepted only: what not to change",
    )


def _add_implement(commands: Any) -> None:
    implement = _sub(commands, "implement", "run the implementer seat on the approved plan, guarded")
    implement.add_argument("--unit", default=None, metavar="NAME", help="run this one unit of ## Units again")
    implement.add_argument(
        "--continue",
        dest="continue_run",
        action="store_true",
        help="go on once the merge conflicts are resolved",
    )
    implement.add_argument(
        "--repair",
        action="store_true",
        help="the last `test` failed on this tree: give its log to the implementer, at most twice in a row",
    )
    implement.add_argument(
        "--keep",
        action="append",
        default=None,
        metavar="PATH",
        help="with --continue: a conflict without markers whose working version stays",
    )
    implement.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")


def _add_test(commands: Any) -> None:
    test = _sub(commands, "test", "run the frozen test commands, guarded")
    test.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")


def _add_review(commands: Any) -> None:
    code_review = _sub(commands, "review", "one code review round over the tested tree; or over a range")
    code_review.add_argument(
        "--detach", dest="review_detach", action="store_true", help="run as a job; follow it with `jobs wait`"
    )
    rv_sub = code_review.add_subparsers(dest="review_command", metavar="ACTION")
    rv_range = _sub(rv_sub, "range", "one round over the commits A..B; nothing of theirs is run")
    rv_range.add_argument("range", metavar="A..B")
    _sub(rv_sub, "changes", "one round over what is not committed; no workflow or test is needed first")


def _add_release(commands: Any) -> None:
    release = _sub(commands, "release", "is everything since the last tag fit to release?")
    rl_sub = release.add_subparsers(dest="release_command", metavar="ACTION", required=True)
    rl_sweep = _sub(rl_sub, "sweep", "review everything since a tag once more, on two vendors")
    rl_sweep.add_argument("--since", required=True, metavar="TAG")
    rl_sweep.add_argument("--name", default=None, metavar="NAME", help="default: after-<tag>")
    rl_check = _sub(rl_sub, "check", "whether the sweep holds for a commit: 9 and the first step that fails")
    rl_check.add_argument("candidate", nargs="?", default=None, metavar="COMMIT", help="default: HEAD")
    rl_check.add_argument("--since", default=None, metavar="TAG", help="default: the last tag before it")
    rl_defer = _sub(rl_sub, "defer", "release with a finding open, on the human's say-so")
    rl_defer.add_argument("ids", nargs="+", metavar="[SWEEP:]CHUNK/ID")
    rl_defer.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")
    rl_defer.add_argument("--since", default=None, metavar="TAG", help="the sweep since TAG, not the latest")
    rl_fix = _sub(rl_sub, "fix-check", "whether a merged commit fixes what the sweep found")
    rl_fix.add_argument("commit", metavar="COMMIT")
    rl_fix.add_argument(
        "--finding", dest="ids", nargs="+", action="extend", required=True, metavar="[SWEEP:]CHUNK/ID"
    )
    rl_fix.add_argument("--since", default=None, metavar="TAG", help="the sweep since TAG, not the latest")


def _add_fix(commands: Any) -> None:
    fix = _sub(commands, "fix", "run the fixer seat on the accepted findings, in a worktree of its own")
    fix.add_argument("--detach", action="store_true", help="run as a job; follow it with `jobs wait`")


def _add_accept(commands: Any) -> None:
    accept = _sub(commands, "accept", "record the human's acceptance of the working tree, with their words")
    accept.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")


def _add_cast(commands: Any) -> None:
    cast = _sub(commands, "cast", "the task's cast")
    c_sub = cast.add_subparsers(dest="cast_command", metavar="ACTION", required=True)
    c_set = _sub(c_sub, "set", "change one thing in the cast, for the stages still to run")
    c_set.add_argument("--stage", default=None, metavar="STAGE", help="as cast.json names it (design_review)")
    c_set.add_argument("--add", default=None, metavar="PERSPECTIVE", help="a reviewer from the bench")
    c_set.add_argument("--remove", default=None, metavar="PERSPECTIVE", help="a reviewer to leave out")
    c_set.add_argument("--force-required", action="store_true", help="remove one that is required; recorded")
    c_set.add_argument("--perspective", default=None, metavar="P", help="whose model, in a reviewing stage")
    c_set.add_argument("--model", default=None, metavar="FAMILY", help="on the provider the seat has")
    c_set.add_argument("--ceiling", type=float, default=None, metavar="USD", help="what the task may cost")
    c_set.add_argument("--proceed", action="store_true", help="go on with a cast that does not fit")
    c_set.add_argument("--reason", default=None, metavar="TEXT", help="why, on one line; required")


def _add_project(commands: Any) -> None:
    project = _sub(commands, "project", "several tasks as one Project")
    p_sub = project.add_subparsers(dest="project_command", metavar="ACTION", required=True)
    p_save = _sub(p_sub, "save", "create a Project, or replace its definition")
    p_save.add_argument("--file", required=True, metavar="F", help="the definition (- for stdin)")
    p_show = _sub(p_sub, "show", "its tasks: their states, what is ready, what waits and for what")
    p_show.add_argument("project_id", nargs="?", default=None, metavar="ID", help="default: the only one")


def _add_task(commands: Any) -> None:
    task = _sub(commands, "task", "the tasks of a Project")
    t_sub = task.add_subparsers(dest="task_command", metavar="ACTION", required=True)
    t_confirm = _sub(t_sub, "confirm", "record the human's yes to the tasks as defined, with their words")
    t_confirm.add_argument(
        "ids", nargs="*", metavar="ID", help="<project>.<task>; default: every draft of the Project"
    )
    t_confirm.add_argument("--project", default=None, metavar="P", help="default: the only one")
    t_confirm.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")
    t_accept = _sub(t_sub, "accept", "accept the task and its workflow together, with the human's words")
    t_accept.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")
    t_accept.add_argument(
        "--summary-file", default=None, metavar="F", help="what later tasks are told was done (- for stdin)"
    )
    t_update = _sub(t_sub, "update", "add pull requests and leftover work, or mark leftover work done")
    t_update.add_argument("--done", action="append", default=[], metavar="L1", help="leftover work now done")
    t_reject = _sub(t_sub, "reject", "end a task that is not accepted, with the human's words")
    t_reject.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")
    for each in (t_update, t_reject):
        each.add_argument(
            "id", nargs="?", default=None, metavar="ID", help="<project>.<task>; default: this worktree's"
        )
    for each in (t_accept, t_update):
        each.add_argument("--pr", action="append", default=[], metavar="URL", help="a pull request of it")
        each.add_argument("--left", action="append", default=[], metavar="TEXT", help="work left for later")


def _add_stop(commands: Any) -> None:
    stop = _sub(commands, "stop", "the recorded scope stop")
    s_sub = stop.add_subparsers(dest="stop_command", metavar="ACTION", required=True)
    s_clear = _sub(s_sub, "clear", "lift the scope stop, on the human's say-so")
    s_clear.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")


def _add_jobs(commands: Any) -> None:
    jobs = _sub(commands, "jobs", "detached stages")
    j_sub = jobs.add_subparsers(dest="jobs_command", metavar="ACTION", required=True)
    _sub(j_sub, "list", "every recorded job, newest first")
    j_show = _sub(j_sub, "show", "one job")
    j_show.add_argument("job_id")
    j_show.add_argument("--output", action="store_true", help="also print its output")
    j_show.add_argument("--since", type=_up_to(activity.SINCE_MAX), default=0)
    j_show.add_argument("--activity", type=_up_to(activity.LATEST_MAX), default=10)
    j_wait = _sub(j_sub, "wait", "wait for jobs, with a deadline of your own")
    j_wait.add_argument("job_ids", nargs="+", metavar="job_id")
    j_wait.add_argument("--any", action="store_true")
    j_wait.add_argument("--timeout", type=_seconds(allow_zero=True), default=None)
    j_wait.add_argument("--poll", type=_seconds(allow_zero=False), default=1.0)
    j_wait.add_argument("--since", type=_cursor, action="append", default=[], metavar="[ID=]N")
    j_wait.add_argument("--activity", type=_up_to(activity.LATEST_MAX), default=10)
    j_cancel = _sub(j_sub, "cancel", "stop a running job")
    j_cancel.add_argument("job_id")


def _add_intervene(commands: Any) -> None:
    intervene = _sub(commands, "intervene", "record a hand action taken outside the CLI")
    intervene.add_argument(
        "--kind", required=True, metavar="KIND", help="hand-git, hand-worktree, hand-edit-code or other"
    )
    intervene.add_argument("--reason", default=None, help="what was done by hand, on one line")


def _add_hooks(commands: Any) -> None:
    hooks = _sub(commands, "hooks", "the reply-language hooks of Claude Code")
    h_sub = hooks.add_subparsers(dest="hooks_command", metavar="ACTION", required=True)
    h_install = _sub(h_sub, "install", "add the hooks, or bring them up to date")
    h_install.add_argument("--dry-run", action="store_true")
    h_uninstall = _sub(h_sub, "uninstall", "take them out")
    h_uninstall.add_argument("--dry-run", action="store_true")
    _sub(h_sub, "status", "whether they are installed")


def _add_report(commands: Any) -> None:
    report = _sub(commands, "report", "what the records measure")
    r_sub = report.add_subparsers(dest="report_command", metavar="ACTION", required=True)
    r_metrics = _sub(r_sub, "metrics", "per task: merged, cost, interventions, the reviewer scorecard")
    r_metrics.add_argument("--task", default=None, metavar="ID", help="only this task (#463 or 463)")
    r_metrics.add_argument(
        "--main", default=None, metavar="REF", help="main's ref (else origin/HEAD, main, master)"
    )


def _add_config(commands: Any) -> None:
    config = _sub(commands, "config", "the settings in force, and changing one")
    cf_sub = config.add_subparsers(dest="config_command", metavar="ACTION", required=True)
    _sub(cf_sub, "show", "each setting in force and where it comes from")
    cf_set = _sub(cf_sub, "set", "write one setting to a configuration file, on the human's say-so")
    cf_set.add_argument("key", metavar="KEY", help="dotted, as `config show` prints it (gates.level)")
    cf_set.add_argument(
        "value", metavar="VALUE", help="as in the YAML file; a list of lists or a mapping as JSON"
    )
    cf_set.add_argument("--note", default=None, help="the human's own words, verbatim, on one line")
    cf_set.add_argument(
        "--scope", choices=("global", "project"), default="global", help="which file; default: global"
    )
    cf_set.add_argument(
        "--drop-comments", action="store_true", help="write the file even though its comments are lost"
    )


def _add_drive(commands: Any) -> None:
    drive = _sub(commands, "drive", "run the proposed steps as jobs until one needs the host or the human")
    dr_sub = drive.add_subparsers(dest="drive_command", metavar="ACTION")
    dr_status = _sub(dr_sub, "status", "the driver's state, its step and job, and its last stop")
    dr_status.add_argument(
        "--log", type=_up_to(1000), default=0, metavar="N", help="also the log's last N lines"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROGRAM, allow_abbrev=False, description="dev-orchestra 2.0")
    parser.add_argument("--workflow", default=None, metavar="ID", help="the workflow to act on")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    _add_start(commands)
    _sub(commands, "status", "where this workflow is")
    _add_questions(commands)
    _add_design(commands)
    _add_triage(commands)
    _add_implement(commands)
    _add_test(commands)
    _add_review(commands)
    _add_release(commands)
    _add_fix(commands)
    _add_accept(commands)
    _add_cast(commands)
    _add_project(commands)
    _add_task(commands)
    _add_stop(commands)
    _add_jobs(commands)
    _add_intervene(commands)
    _add_hooks(commands)
    _add_report(commands)
    _sub(commands, "doctor", "check the CLIs, the configuration, the home, the hooks and the records")
    _add_config(commands)
    _add_drive(commands)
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
    if args.command == "hooks":
        return dispatch(args, argv)
    # lazy: ``hooks`` and ``--version`` load no records
    from . import records
    from . import workspace as ws

    # Every tracked write of this command is journaled; taken off again after
    # it, so a process that runs several commands (a test) journals only
    # theirs.
    previous = ws.write_hook()
    records.install()
    try:
        return dispatch(args, argv)
    finally:
        ws.set_write_hook(previous)


def _workflow(args: argparse.Namespace) -> str:
    return getattr(args, "workflow_local", None) or args.workflow or ""


def _as_json(args: argparse.Namespace) -> bool:
    return bool(args.json or getattr(args, "json_local", False))


def command_name(args: argparse.Namespace) -> str:
    """The command as ``interventions.CLASSES`` names it (``design review``, ``triage --design``)."""
    command = str(args.command)
    action = getattr(args, command + "_command", None)
    if action:
        return "%s %s" % (command, action)
    if command == "triage" and getattr(args, "design", False):
        return "triage --design"
    if command == "triage" and getattr(args, "confirm", False):
        return "triage --confirm"
    return command


def _key_args(args: argparse.Namespace) -> dict:
    """The parsed arguments under the key names ``interventions.KEY_ARGS`` uses."""
    given = dict(vars(args))
    given["continue"] = given.pop("continue_run", None)
    return given


def _option_strings(argv: Optional[Sequence[str]], args: argparse.Namespace) -> List[str]:
    """The option strings given on the command line (``--detach`` whatever its dest)."""
    if argv is None:
        found = [name for name in ("detach", "design_detach", "review_detach") if getattr(args, name, False)]
        return ["--detach"] if found else []
    return [word.split("=", 1)[0] for word in argv if word.startswith("--")]


def dispatch(args: argparse.Namespace, argv: Optional[Sequence[str]] = None) -> int:
    """Send parsed ``args`` to their handler. Handlers are imported here, so ``--version`` loads none.

    Around the handler: the command is named for the records
    (``interventions.begin``), observed before its cast is loaded
    (``stage_context.cast_and_checked``), and concluded once it returns --
    or raises, from ``finally``.
    """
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
    from . import config_convert, interventions, stage_context

    # Before anything loads the configuration; it asks git nothing.
    unconverted = config_convert.before_load(cwd)
    if unconverted:
        if command == "doctor":
            # lazy: only ``doctor`` loads its checks
            from . import health

            return health.doctor_without_context(unconverted, as_json)
        return stage_context.refuse(stage_gate.Refusal(EXIT_REFUSED, unconverted))

    # Asked of every command, before open_context, which asks git for the
    # repository's top: after a scope stop no git call is made. A command the
    # stop does not refuse opens its context without git.
    stopped = stage_context.stop_before_git(cwd, _workflow(args))
    if stopped and command not in STOP_EXEMPT and command_name(args) not in STOP_EXEMPT_ACTIONS:
        return stage_context.refuse(stopped)

    project: Optional[TaskStart] = None
    if command == "start":
        # lazy: only ``start`` asks which Project's task a worktree has
        from . import project_start

        try:
            project = project_start.prepare(cwd, args.task, _workflow(args), args.request)
        except project_start.ProjectError as exc:
            return stage_context.refuse_with(exc)
        if project is None and args.request is None:
            err("start needs --request FILE: only a Project's task starts without one")
            return EXIT_REFUSED
    try:
        ctx = _open_context(cwd, args, stopped is not None, project)
    except stage_context.ContextError as exc:
        if command == "doctor":
            # lazy: only ``doctor`` loads its checks
            from . import health

            return health.doctor_without_context(str(exc), as_json, exc.check)
        err(str(exc))
        return EXIT_REFUSED
    invocation = interventions.invocation(command_name(args), _key_args(args), _option_strings(argv, args))
    interventions.begin(invocation)
    code: Optional[int] = None
    try:
        code = _handle(ctx, args, stopped is not None, project)
        return code
    finally:
        try:
            _conclude(ctx, invocation, code)
        finally:
            interventions.begin(None)


def _open_context(cwd: str, args: argparse.Namespace, stopped: bool, project: Optional[TaskStart]) -> Context:
    """The context ``args``' command runs in; without git under a scope stop (``stopped``)."""
    # lazy: ``hooks`` loads no workflow
    from . import stage_context

    as_json = _as_json(args)
    need_store = args.command not in STORE_OPTIONAL and command_name(args) not in STORE_OPTIONAL_ACTIONS
    if stopped:
        return stage_context.open_context_without_git(
            cwd, _workflow(args), as_json=as_json, need_store=need_store
        )
    return stage_context.open_context(
        cwd,
        project.workflow if project is not None else _workflow(args),
        as_json=as_json,
        # The registry, not the pointer file, says which workflow a Project's task has.
        create=args.command == "start" and project is None,
        need_store=need_store,
    )


def _conclude(ctx: Any, invocation: Any, code: Optional[int]) -> None:
    """``interventions.conclude`` for the command ``dispatch`` ran; ``code`` None for a crash.

    A detached command whose ``jobs.start`` refused or failed to spawn writes
    nothing; one whose job started concludes with ``exit: null`` and the job.
    The view ``next_steps.propose`` reads is built here, before the lock is
    taken. A records failure here (``RecordsError``, or an ``OSError``
    writing them) is said; the command's exit -- or its exception -- stands.
    A command that crashed after its job started keeps the job in
    ``issued_by``.
    """
    # lazy: ``hooks`` and ``--version`` load no records
    from . import interventions, records
    from . import proposal_view as view_mod  # lazy: only a concluding command reads the view

    try:
        if interventions.observed(ctx) is None and invocation.command != "start":
            interventions.discard(ctx)
            return
        job = interventions.detached_job(ctx)
        if invocation.detached and job == "":
            interventions.discard(ctx)
            return
        if invocation.detached and job and code == EXIT_OK:
            interventions.conclude(ctx, None, job=job)
            return
        view: dict = {}
        no_view = False
        writes_next = interventions.command_class(invocation.command) in interventions.WRITES_NEXT
        if code is not None and (writes_next or interventions.step_moved(ctx)):
            try:
                view = view_mod.proposal_view(ctx, invocation.command, code)
            except Exception as exc:  # a view that cannot be built proposes nothing
                err("warning: the next step could not be worked out: %s" % exc)
                no_view = True
        interventions.conclude(ctx, code, view=view, job=job or None, invocation=invocation, no_view=no_view)
    except (records.RecordsError, OSError) as exc:
        err("warning: this command's records were not written: %s" % exc)


def _handle(
    ctx: Any, args: argparse.Namespace, stopped: bool = False, project: Optional[TaskStart] = None
) -> int:
    """The handler of ``args``' command, once its context is open; ``stopped`` under a scope stop.

    ``project`` is the Project's task a ``start`` is of, or None.
    """
    command = args.command
    if command == "intervene":
        return _intervene(ctx, args)
    if command in ("report", "doctor"):
        return _report_or_doctor(ctx, args, stopped)
    if command in ("status", "jobs"):
        return _status_or_jobs(ctx, args)
    if command == "drive":
        # lazy: only ``drive`` loads the driver
        from . import drive as drive_mod

        if args.drive_command == "status":
            return drive_mod.drive_status(ctx, args.log)
        return drive_mod.drive(ctx)
    if command == "config":
        # lazy: only these commands print or edit the configuration files
        from . import config_cmd

        if args.config_command == "show":
            return config_cmd.show(ctx)
        return config_cmd.set_(ctx, args.key, args.value, args.note, args.scope, args.drop_comments)
    if command == "cast":
        # lazy: only ``cast set`` changes a cast by hand
        from . import cast_cmd

        return cast_cmd.cast_set(
            ctx,
            cast_cmd.Change(
                stage=args.stage,
                add=args.add,
                remove=args.remove,
                force_required=args.force_required,
                perspective=args.perspective,
                model=args.model,
                ceiling=args.ceiling,
                proceed=args.proceed,
                reason=args.reason,
            ),
        )
    if command in ("project", "task"):
        return _projects(ctx, args)
    if command in ("implement", "test", "fix", "stop"):
        return _build(ctx, args)
    if command == "release" or command_name(args) in ("review range", "review changes"):
        return _range_or_release(ctx, args)
    if command in ("review", "accept") or (command == "triage" and (args.confirm or not args.design)):
        return _review(ctx, args)
    return _design(ctx, args, project)


def _design(ctx: Any, args: argparse.Namespace, project: Optional[TaskStart]) -> int:
    """``start``, ``questions``, ``design`` and its actions, and ``triage --design``."""
    # lazy: ``status`` and ``jobs`` load no stage module
    from . import stages_design as stages

    command = args.command
    if command == "start":
        return stages.start(ctx, args.request, args.task, project)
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
        if args.design_from is not None:
            if action is not None or args.design_detach:
                err("design --from FILE takes no action and no --detach")
                return EXIT_REFUSED
            return stages.design_from(ctx, args.design_from)
        if action is None:
            return stages.design(ctx, args.design_detach)
        if args.design_detach:
            err("--detach goes after `design %s`" % action)
            return EXIT_REFUSED
        if action == "review":
            return stages.design_review(ctx, args.detach)
        if action == "delegate":
            # lazy: as ``stages_design`` above
            from . import stages_delegate

            return stages_delegate.design_delegate(ctx, args.detach)
        return stages.design_approve(ctx, args.note)
    if args.scope or args.not_:
        err("--scope and --not are for code findings: not with triage --design")
        return EXIT_REFUSED
    note = _triage_note(args)
    if note is _NO_NOTE:
        return EXIT_REFUSED
    return stages.triage_design(ctx, args.ids, args.status, note)


def _projects(ctx: Any, args: argparse.Namespace) -> int:
    """``project save|show`` and ``task confirm``; the other ``task`` commands are :func:`_end_task`'s."""
    # lazy: only these commands load their handlers (the guard loads ``project_store`` too)
    from . import project_commands

    if args.command == "task":
        if args.task_command != "confirm":
            return _end_task(ctx, args)
        return project_commands.confirm(ctx, args.ids, args.project, args.note)
    if args.project_command == "save":
        return project_commands.save(ctx, args.file)
    return project_commands.show(ctx, args.project_id)


def _end_task(ctx: Any, args: argparse.Namespace) -> int:
    """``task accept``, ``task update`` and ``task reject``."""
    # lazy: of the ``project`` and ``task`` commands only these load the review stages
    from . import project_accept

    if args.task_command == "accept":
        return project_accept.accept(ctx, args.note, args.summary_file, args.pr, args.left)
    if args.task_command == "update":
        return project_accept.update(ctx, args.id, args.pr, args.left, args.done)
    return project_accept.reject(ctx, args.id, args.note)


#: What :func:`_triage_note` returns after saying why the note is refused.
_NO_NOTE = object()


def _triage_note(args: argparse.Namespace) -> Any:
    """``triage``'s note: ``--note``, or ``--note-file`` read as strict UTF-8 (a BOM kept); :data:`_NO_NOTE`
    after saying why it is refused.

    A POSIX argument that was not UTF-8 reaches Python as lone surrogates
    (``\\udc80``-``\\udcff``), which no file can hold: it is refused, with a
    pointer to ``--note-file``.
    """
    if args.note is not None and args.note_file is not None:
        err("give the note once: --note or --note-file, not both")
        return _NO_NOTE
    if args.note_file is None:
        if isinstance(args.note, str) and any("\udc80" <= char <= "\udcff" for char in args.note):
            err("--note is not valid UTF-8 on the command line: write it to a file and use --note-file")
            return _NO_NOTE
        return args.note
    try:
        if args.note_file == "-":
            raw = sys.stdin.buffer.read()
        else:
            with open(args.note_file, "rb") as handle:
                raw = handle.read()
    except OSError as exc:
        err("--note-file cannot be read: %s" % exc)
        return _NO_NOTE
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        err("--note-file is not UTF-8: %s" % exc)
        return _NO_NOTE


def _build(ctx: Any, args: argparse.Namespace) -> int:
    """``implement``, ``test``, ``fix`` and ``stop clear``: the stages that run what a role wrote."""
    # lazy: only these commands run the build stages
    from . import stages_build

    if args.command == "implement":
        return stages_build.implement(
            ctx, args.detach, args.unit, args.continue_run, args.keep or (), args.repair
        )
    if args.command == "test":
        return stages_build.test(ctx, args.detach)
    if args.command == "fix":
        return stages_build.fix(ctx, args.detach)
    return stages_build.stop_clear(ctx, args.note)


def _review(ctx: Any, args: argparse.Namespace) -> int:
    """``review``, ``triage`` of code findings and its ``--confirm``, and ``accept``."""
    # lazy: only these commands run the code review stages
    from . import stages_review

    if args.command == "review":
        return stages_review.review_round(ctx, args.review_detach)
    if args.command == "accept":
        return stages_review.accept(ctx, args.note)
    given = (args.status, args.scope, args.not_, args.note_file)
    if args.confirm and (args.ids or args.design or any(value is not None for value in given)):
        err("triage --confirm takes --note alone: it confirms the triage as it is recorded")
        return EXIT_REFUSED
    note = _triage_note(args)
    if note is _NO_NOTE:
        return EXIT_REFUSED
    if args.confirm:
        return stages_review.triage_confirm(ctx, note)
    code = stages_review.triage(ctx, args.ids, args.status, note, args.scope or [], args.not_ or [])
    if code == EXIT_OK:
        # lazy: only a triage looks for a sweep that lists the workflow
        from . import sweep_file

        if sweep_file.sweep_of(ctx.workspace.container, ctx.workspace.workflow) is not None:
            # lazy: a triaged finding of a sweep changes its sweep.json
            from . import release

            release.after_triage(ctx)
    return code


def _range_or_release(ctx: Any, args: argparse.Namespace) -> int:
    """``review range|changes`` and ``release``: the records are of the workflows they make or act on."""
    # lazy: only these commands load the range engine
    from . import interventions, range_review, release

    invocation = interventions.current()

    def conclude(chunk: Any, code: int) -> None:
        _conclude(chunk, invocation, code)

    if args.command == "review":
        if args.review_detach:
            err("%s does not run detached" % command_name(args))
            return EXIT_REFUSED
        if args.review_command == "changes":
            return range_review.review_changes(ctx, conclude)
        return range_review.review_range(ctx, args.range, conclude)
    if args.release_command == "sweep":
        return release.sweep(ctx, args.since, args.name, conclude)
    if args.release_command == "check":
        return release.check(ctx, args.candidate, args.since)
    if args.release_command == "defer":
        return release.defer(ctx, args.ids, args.note, conclude, since=args.since)
    return release.fix_check_commit(ctx, args.commit, args.ids, conclude, args.since)


def _intervene(ctx: Any, args: argparse.Namespace) -> int:
    """``intervene --kind K --reason TEXT``: one ``outside-cli`` record of a hand action.

    The conductor's own report of what it, or the human, did outside the CLI:
    a git command, a worktree, code edited by hand. Refused (2) with no reason,
    a reason over one line, one holding a secret, or an unknown kind. A scope
    stop does not refuse it, and it makes no git call.
    """
    # lazy: ``hooks`` and ``--version`` load no records
    from . import interventions, records

    if not os.path.isdir(ctx.workspace.dir):
        err("no workflow here to record a hand action in: run `start --request FILE` first")
        return EXIT_REFUSED
    try:
        record = interventions.intervene(ctx, args.kind, args.reason)
    except interventions.InterventionError as exc:
        err(str(exc))
        return EXIT_REFUSED
    except records.RecordsError as exc:
        err(str(exc))
        return EXIT_REFUSED
    if ctx.as_json:
        emit_json(record)
    else:
        out("recorded outside-cli (%s) for workflow %s" % (args.kind, ctx.workspace.workflow))
    return EXIT_OK


def _report_or_doctor(ctx: Any, args: argparse.Namespace, stopped: bool) -> int:
    """``report metrics`` and ``doctor``: they read the records of every workflow here."""
    if args.command == "doctor":
        # lazy: only ``doctor`` loads its checks
        from . import health

        return health.doctor(ctx, stopped)
    # lazy: only ``report metrics`` loads the metrics and the scorecard
    from . import metrics

    return metrics.report_metrics(ctx, args.task, args.main, _workflow_given(args))


def _workflow_given(args: argparse.Namespace) -> Optional[str]:
    """``--workflow`` as given on the command line, None when it was not: ``report`` narrows only to that."""
    return getattr(args, "workflow_local", None) or args.workflow or None


def _status_or_jobs(ctx: Any, args: argparse.Namespace) -> int:
    """``status`` and ``jobs *``: read-only, so no stage module is loaded for them."""
    if args.command == "status":
        # lazy: no other command shows it
        from . import status as status_mod

        return status_mod.status(ctx)
    # lazy: only ``jobs`` runs them
    from . import jobs_cmd

    action = args.jobs_command
    if action == "list":
        return jobs_cmd.jobs_list(ctx)
    if action == "show":
        return jobs_cmd.jobs_show(ctx, args.job_id, args.since, args.activity, args.output)
    if action == "wait":
        return jobs_cmd.jobs_wait(
            ctx, args.job_ids, args.any, args.timeout, args.poll, args.since, args.activity
        )
    return jobs_cmd.jobs_cancel(ctx, args.job_id)
