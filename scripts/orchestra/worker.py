"""The T1 worker: one read-only provider run for a job :func:`jobs.start` recorded.

Started as ``dev_orchestra2.py __worker --mode plan|review --provider P --model F
[--role R] --prompt-file <PROMPT_FILE> --job-file <JOB_FILE>`` in the workspace
root, the argv the caller handed to :func:`jobs.start`. It runs reading modes
and reading roles only: writing roles stay refused until the stage runner of
T2. A role must be a launched one whose mode is ``--mode``; the provider run
is launched as it (``Provider.run(role=)``).

What it checks before it runs anything:

1. The job file is a job of this workspace (:func:`jobs.workspace_of`: in
   the jobs directory of the container and workflow :func:`jobs.start`
   recorded). If it is not, the worker exits 2 and writes nothing at all: the
   file is not a job of this workspace, so it is not the worker's to mark.
2. Its own argv is the job's ``command``, its prompt file is the job's
   ``prompt_file``, the mode is a read-only one, the provider holds its CLI to
   reading (``HELD_ENFORCEMENT``), and the job's ``cwd`` is the workspace
   root or the job's ``worktree``, which must sit in this repository's units
   directory (:func:`jobs.placement_refusal`). Anything else exits 2 and
   marks the job failed -- under the job's lock, and only when the job has
   not finished and no other live worker holds it (:func:`jobs.refuse`).

Then it claims the job -- refused, and nothing run, when the job finished or
another live worker holds it -- makes SIGTERM end the CLI's tree (``jobs
cancel``), records the tool lines beside the job, runs the provider in the
job's ``cwd`` and records the outcome with the run's warnings. It makes no git
call.

The checks of step 2 are two functions (T2 plan, 4b): :func:`check_job`,
what binds the argv to its job record, and :func:`check_single_run`, what a
single provider run may be. A worker started as ``__worker --stage <name>
--prompt-file P --job-file J`` is a detached stage command: it goes to
``stage_worker``, which makes :func:`check_job` and then the stage's own
checks, and never reaches the single run's parser or its ``--model``.
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Dict, List, Optional, Sequence

from . import PROGRAM, WORKER_COMMAND, activity, execution_tree, push_guard, roles
from . import jobs as jobs_mod
from . import workspace as ws
from .console import err
from .providers import HELD_ENFORCEMENT, READ_ONLY_MODES, UnknownProviderError, get_provider

#: The first word of a worker's argv, which the entry routes here (``orchestra.WORKER_COMMAND``).
COMMAND = WORKER_COMMAND

# The read-only enforcement a provider must report for the worker to run it is
# ``HELD_ENFORCEMENT``. ``unenforced`` (agy: measured to write in plan mode) and
# ``unspecified`` (an adapter that says nothing) are refused here, where the
# seat policy of the configuration is not consulted: nothing would stop such a
# CLI writing.

#: The deadline of a job recorded without one, as ``Provider.run`` has it.
DEFAULT_TIMEOUT_SECONDS = 1800


class Refusal(Exception):
    """The worker will not run this job, and why."""


class _Parser(argparse.ArgumentParser):
    """Raises instead of printing usage and exiting, so a bad argv marks the job."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        raise Refusal("bad worker arguments: %s" % message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="%s %s" % (PROGRAM, COMMAND), add_help=False)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--role", default=None)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--job-file", required=True)
    return parser


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


#: The flag that routes a worker to ``stage_worker`` (T2 plan, 4b).
STAGE_FLAG = "--stage"


def _single_value(argv: Sequence[str], flag: str) -> Optional[str]:
    """The value of ``flag`` in ``argv``, read before anything else is trusted.

    None unless it is given exactly once: argparse would take the last of
    two, and the file locked, marked or read must be the one the arguments name.
    """
    found: List[str] = []
    for index, word in enumerate(argv):
        if word == flag and index + 1 < len(argv):
            found.append(argv[index + 1])
        elif word.startswith(flag + "="):
            found.append(word.split("=", 1)[1])
    return found[0] if len(found) == 1 else None


def _job_file_arg(argv: Sequence[str]) -> Optional[str]:
    """The value of ``--job-file``, read before anything else is trusted."""
    return _single_value(argv, "--job-file")


def is_stage_run(argv: Sequence[str]) -> bool:
    """Whether ``argv`` asks for the stage route: ``--stage`` among the worker's own words."""
    return any(word == STAGE_FLAG or word.startswith(STAGE_FLAG + "=") for word in list(argv)[1:])


def check_job(argv: Sequence[str], job: Dict[str, Any], workspace: ws.Workspace) -> None:
    """:class:`Refusal` unless ``argv`` is the job's own: what every route checks first.

    The argv is the job's ``command``, and a worker command line; the prompt
    file is the one the job recorded (read from the argv here, so the check
    does not depend on which parser a route uses); the output file is in the
    job's own jobs directory; the job runs in the workspace root or its own
    worktree. Nothing about the mode, the role or the provider: those are
    the single run's (:func:`check_single_run`), and a stage worker takes its
    seat from the cast instead.
    """
    if list(argv) != list(job.get("command") or ()):
        raise Refusal("the worker's arguments are not the command its job recorded")
    if not argv or argv[0] != COMMAND:
        raise Refusal("not a worker command line")
    prompt_file = _single_value(argv, "--prompt-file")
    recorded_prompt = job.get("prompt_file")
    if (
        prompt_file is None
        or not isinstance(recorded_prompt, str)
        or not _same_path(prompt_file, recorded_prompt)
    ):
        raise Refusal("the prompt file is not the one the job recorded")
    recorded_output = job.get("output_file")
    if recorded_output is not None and (
        not isinstance(recorded_output, str)
        or not _same_path(recorded_output, jobs_mod.output_path(workspace, str(job.get("id"))))
    ):
        raise Refusal("the output file is not in the job's own jobs directory")
    refused = jobs_mod.placement_refusal(workspace.root, job.get("cwd"), job.get("worktree"))
    if refused:
        raise Refusal(refused)


def check_single_run(args: argparse.Namespace) -> None:
    """:class:`Refusal` unless the single run ``args`` names is a reading run a held provider makes.

    The mode is a read-only one, the role (when given) a launched reading role
    of that mode, and the provider holds its CLI to reading. A writing role
    stays refused here: it runs only through the stage runner's guard.
    """
    if args.mode not in READ_ONLY_MODES:
        raise Refusal(
            "mode %r is refused: the worker runs only %s until the stage runner"
            % (args.mode, " and ".join(READ_ONLY_MODES))
        )
    _check_role(args.role, args.mode)
    _check_enforcement(args.provider)


def check(argv: Sequence[str], job: Dict[str, Any], workspace: ws.Workspace) -> argparse.Namespace:
    """The single run's parsed arguments, or :class:`Refusal` naming the first thing that does not match.

    :func:`check_job`, then the parser, then :func:`check_single_run`.
    """
    check_job(argv, job, workspace)
    args = build_parser().parse_args(list(argv[1:]))
    check_single_run(args)
    return args


def _check_role(name: Optional[str], mode: str) -> None:
    """:class:`Refusal` unless ``name`` is None or a launched reading role of ``mode``."""
    if name is None:
        return
    try:
        row = roles.role(name)
    except roles.RoleError as exc:
        raise Refusal(str(exc)) from None
    if row.writes:
        raise Refusal("role %r writes; writing roles are refused until the stage runner" % name)
    if row.mode != mode:
        raise Refusal("role %r runs in %s mode, not %s" % (name, row.mode, mode))


def _check_enforcement(name: str) -> None:
    """:class:`Refusal` unless provider ``name`` holds a read-only run to reading."""
    try:
        provider = get_provider(name)
    except UnknownProviderError as exc:
        raise Refusal(str(exc)) from None
    enforcement = provider.read_only_enforcement()
    status = enforcement.get("status")
    if status not in HELD_ENFORCEMENT:
        detail = enforcement.get("detail") or "read-only enforcement is %s" % status
        raise Refusal(
            "provider %r is refused: its read-only enforcement is %s, and the worker runs only %s (%s)"
            % (name, status, " or ".join(HELD_ENFORCEMENT), detail)
        )


def _timeout(job: Dict[str, Any]) -> int:
    value = job.get("timeout_seconds")
    if ws.is_number(value) and value > 0:
        return max(int(value), 1)
    return DEFAULT_TIMEOUT_SECONDS


def main(argv: Sequence[str], root: Optional[str] = None) -> int:
    """Run the job ``argv`` names; ``argv`` starts with :data:`COMMAND`.

    Every tracked write the job makes is journaled (``records.install``, T3
    plan section 2), and taken off again when it returns, so a process that
    runs a worker in-process (a test) journals only the worker's writes.
    """
    from . import records  # lazy: the T1 entry's import closure stays as it was

    previous = ws.write_hook()  # a worker run in-process (a test's) puts back the caller's
    records.install()
    try:
        return _main(argv, root)
    finally:
        ws.set_write_hook(previous)


def _main(argv: Sequence[str], root: Optional[str]) -> int:
    argv = list(argv)
    # Already done by the entry; again here, so no way into the worker skips it.
    push_guard.harden_cli_git_env()
    root = os.path.abspath(root or os.getcwd())
    job_file = _job_file_arg(argv)
    outside = "worker: the job file is not in this workspace's jobs directory; nothing was written"
    if job_file is None or not job_file.endswith(".json") or not os.path.isfile(job_file):
        err(outside)
        return 2
    job = ws.read_json(job_file, None)
    if not isinstance(job, dict):
        err("worker: the job file holds no job; nothing was written")
        return 2
    workspace = jobs_mod.workspace_of(job_file, job, root)
    if workspace is None:
        err(outside)
        return 2
    # Read without the lock: an early answer only. What is written is decided
    # again under the lock, by refuse() and claim().
    if job.get("status") in jobs_mod.FINISHED:
        err("worker: the job has already finished")
        return 2
    if is_stage_run(argv):
        # lazy: the stage handlers, which a single run never needs
        from . import stage_worker

        return stage_worker.run(argv, job_file, job, workspace)
    try:
        args = check(argv, job, workspace)
    except Refusal as exc:
        left = jobs_mod.refuse(job_file, str(exc))
        if left:
            err("worker: %s; the job was left as it is (%s)" % (exc, left))
        else:
            err("worker: %s" % exc)
        return 2
    return _run(args, job_file, job, workspace)


def _run(args: argparse.Namespace, job_file: str, job: Dict[str, Any], workspace: ws.Workspace) -> int:
    # Under the job's lock: a job cancelled or finished since it was read, or
    # one a second worker already holds, is left as it is and not run.
    try:
        jobs_mod.claim(job_file)
    except jobs_mod.ClaimRefused as exc:
        err("worker: %s; nothing was run" % exc)
        return 2
    execution_tree.end_children_on_sigterm(jobs_mod.stop_note_path(job_file))
    sink = activity.Sink(jobs_mod.activity_path(job_file))
    try:
        prompt = ws.read_text_strict(args.prompt_file)
        if prompt is None:
            raise Refusal("the prompt file %s cannot be read" % args.prompt_file)
        # Absent reads as "", which must not run as an empty prompt.
        if not prompt and not os.path.exists(args.prompt_file):
            raise Refusal("the prompt file %s does not exist" % args.prompt_file)
        provider = get_provider(args.provider)
        with activity.recording(sink):
            result = provider.run(
                prompt,
                args.mode,
                cwd=str(job["cwd"]),
                model_spec={"family": args.model} if args.model else None,
                timeout=_timeout(job),
                **({"role": args.role} if args.role is not None else {}),
            )
    except Exception as exc:  # the outcome is recorded whatever went wrong
        jobs_mod.finish(job_file, "failed", error="%s: %s" % (type(exc).__name__, exc), workspace=workspace)
        return 1
    error = ""
    if not result.ok:
        error = (result.stderr or "").strip() or "the provider exited %d" % result.exit_code
    detail: Dict[str, Any] = {"exit_code": result.exit_code}
    if result.warnings:
        detail["warnings"] = list(result.warnings)
    jobs_mod.finish(
        job_file,
        "succeeded" if result.ok else "failed",
        output=result.stdout,
        error=error,
        detail=detail,
        workspace=workspace,
    )
    return 0 if result.ok else 1
