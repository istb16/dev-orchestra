"""The stage worker: a stage command handed to the background with ``--detach``, or one unit of ``implement``.

``questions ask``, ``design``, ``design review``, ``implement``, ``test``,
``review`` and ``fix``, each with ``--detach``, make every check the
foreground command makes, then start ``__worker --stage <name> --prompt-file
P --job-file J`` with a ``stage_run`` in the job record
(``stages_design.detach_stage``). ``implement`` starts one ``--stage unit``
worker per unit of a batch the same way, with the batch in its
``stage_run`` (``stages_build``). The worker is the same handler run again,
in-process, with the arguments the job recorded, once it has made sure
nothing moved under it (T2 plan, 4b):

1. its argv is the job's own (``worker.check_job``), and parses as exactly
   ``--stage``, ``--prompt-file`` and ``--job-file``;
2. the job carries a ``stage_run`` for the stage its argv names, and the
   prompt file holds that stage and its arguments;
3. the cast's digest in the 2.0 home is the one the foreground saw, and the
   cast loads;
4. ``stage_gate.check`` lets the stage run now;
5. the plan is the one the foreground saw (its sha256, or no plan).

A refusal at any of these marks the job failed with ``stage_exit: 2`` (the
scope stop's 10, or the gate's own exit) and runs nothing. Otherwise it claims
the job, runs the handler with stdout and stderr captured, and finishes the
job with the handler's exit code as ``stage_exit``: ``jobs wait`` exits with
it, so a detached stage reports 3, 5, 6, 7 or 10 as the foreground one would.

Whichever way it ends -- the handler's exit, 1 when the handler raised, or a
refusal above at that refusal's own exit -- the worker writes ``next.json``
for its stage (:func:`conclude`, T3 plan section 1), with no intervention
kinds: the foreground counted those. A unit's worker writes none.

A detached stage never reaches the single run's parser, its ``--mode`` or its
``--model``: the seat comes from the cast, as in the foreground.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from types import ModuleType
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from . import (
    PROGRAM,
    activity,
    approval,
    execution_tree,
    home_state,
    interventions,
    pipeline,
    records,
    stage_context,
    stage_gate,
    stages_build,
    stages_design,
    stages_review,
)
from . import cast as cast_mod
from . import jobs as jobs_mod
from . import workspace as ws
from .console import err
from .worker import COMMAND, STAGE_FLAG, Refusal, check_job

#: The job's record of a refused stage worker: the exit its stage would have given.
EXIT_REFUSED = stage_gate.EXIT_REFUSED

#: The stage modules, each with a ``DETACHABLE`` of its own ``pipeline.DETACHED`` rows.
STAGE_MODULES: Tuple[ModuleType, ...] = (stages_design, stages_build, stages_review)

#: A detached stage's handler: ``handler(ctx, detach, **args)``, ``args`` being the job's.
Handler = Callable[..., int]


def detachable() -> Dict[str, "tuple[str, Handler]"]:
    """Every stage module's ``DETACHABLE``, merged: command -> (``stage_gate`` row, handler).

    Read at each call, not once: a module's table is the one source. A
    command two modules both register is an error, not a silent choice, and
    so is a ``pipeline.DETACHED`` row no module registers (its handler
    missing, or its module not in :data:`STAGE_MODULES`) or a registered
    command that is no such row: ``RuntimeError``, which ``--detach``
    reports before it starts a job (``stages_design.detach_stage``).
    """
    merged: Dict[str, "tuple[str, Handler]"] = {}
    for module in STAGE_MODULES:
        for command, entry in module.DETACHABLE.items():
            if command in merged:
                raise RuntimeError("%r is registered as detachable by two stage modules" % command)
            merged[command] = entry
    if set(merged) != set(pipeline.DETACHED):
        missing = sorted(set(pipeline.DETACHED) - set(merged))
        extra = sorted(set(merged) - set(pipeline.DETACHED))
        raise RuntimeError(
            "the stage modules' detachable stages do not match pipeline.DETACHED (no handler: %s; "
            "not a detached row: %s)" % (", ".join(missing) or "none", ", ".join(extra) or "none")
        )
    return merged


class StageRefusal(Refusal):
    """A refusal that carries the exit code the foreground stage would have given."""

    def __init__(self, message: str, exit_code: int = EXIT_REFUSED) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class _Parser(argparse.ArgumentParser):
    """Raises instead of printing usage and exiting, so a bad argv marks the job."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        raise StageRefusal("bad stage worker arguments: %s" % message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="%s %s" % (PROGRAM, COMMAND), add_help=False, allow_abbrev=False)
    parser.add_argument(STAGE_FLAG, required=True, dest="stage")
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--job-file", required=True)
    return parser


def _checked(
    argv: Sequence[str], job: Dict[str, Any], workspace: ws.Workspace
) -> "tuple[str, stage_context.Context]":
    """The stage name and its context, once steps 1 to 5 of the module docstring pass."""
    check_job(argv, job, workspace)
    args = build_parser().parse_args(list(argv[1:]))
    try:
        stages = detachable()
    except RuntimeError as exc:
        raise StageRefusal(str(exc)) from None
    if args.stage not in stages:
        raise StageRefusal("%r is not a stage that runs detached" % args.stage)
    stage_run = job.get("stage_run")
    if not isinstance(stage_run, dict):
        raise StageRefusal("the job carries no stage_run: it was not started by a stage command")
    if stage_run.get("stage") != args.stage:
        raise StageRefusal("the job's stage_run is for %r, not %r" % (stage_run.get("stage"), args.stage))
    prompt = ws.read_text_strict(args.prompt_file)
    try:
        asked = json.loads(prompt) if prompt else None
    except ValueError:
        asked = None
    if asked != {"stage": args.stage, "args": stage_run.get("args")}:
        raise StageRefusal("the prompt file does not hold the stage and arguments the job recorded")
    # Before open_context, which asks git for the top: after a scope stop no git call may
    # follow (T2 plan, 4a), and a unit started after its batch stopped is refused here.
    stopped = stage_context.stop_before_git(workspace.root, workspace.workflow)
    if stopped:
        raise StageRefusal(stopped.message, stopped.exit)
    try:
        ctx = stage_context.open_context(workspace.root, workspace.workflow, container=workspace.container)
    except stage_context.ContextError as exc:
        raise StageRefusal(str(exc)) from None
    store = ctx.store
    if store is None:  # open_context(need_store=True) never leaves it so
        raise StageRefusal("the 2.0 home cannot be opened")
    digests = home_state.workflow_digests(store, workspace.workflow) or {}
    if not stage_run.get("cast_sha256") or digests.get(cast_mod.FILE) != stage_run.get("cast_sha256"):
        raise StageRefusal("the cast is not the one the stage was started with")
    stopped = stage_gate.scope_stop_refusal(ctx.workspace, store)
    if stopped:
        raise StageRefusal(stopped.message, stopped.exit)
    try:
        cast = cast_mod.load(ctx.workspace, store)
    except cast_mod.CastError as exc:
        raise StageRefusal(str(exc)) from None
    gate, _handler = stages[args.stage]
    refusal = stage_gate.check(gate, ctx.workspace, cast, ctx.loaded, store, stage_run.get("args") or {})
    if refusal:
        raise StageRefusal(refusal.message, refusal.exit)
    _, plan_sha = approval.read_plan(ctx.workspace)
    if (plan_sha or None) != stage_run.get("plan_sha256"):
        raise StageRefusal("the plan changed after the stage was started: start it again")
    return args.stage, ctx


def _invocation(job: Dict[str, Any]) -> Optional[interventions.Invocation]:
    """The command the job runs, as the records name it; None for a unit (its coordinator concludes)."""
    found = job.get("stage_run")
    stage_run: Dict[str, Any] = found if isinstance(found, dict) else {}
    stage = stage_run.get("stage")
    if not isinstance(stage, str) or interventions.command_class(stage) is None:
        return None
    given = stage_run.get("args") if isinstance(stage_run.get("args"), dict) else {}
    return interventions.invocation(stage, dict(given or {}))


def _view(
    workspace: ws.Workspace, ctx: Optional[stage_context.Context], command: str, code: int
) -> Dict[str, Any]:
    """The view ``next_steps.propose`` reads (``status.proposal_view``); empty when it cannot be built."""
    from . import status as status_mod  # lazy: only a worker that concludes reads it

    try:
        if ctx is None:
            if stage_context.stop_before_git(workspace.root, workspace.workflow):
                return {}
            ctx = stage_context.open_context(
                workspace.root, workspace.workflow, container=workspace.container
            )
        return status_mod.proposal_view(ctx, command, code)
    except Exception:  # a view that cannot be built proposes from nothing
        return {}


def conclude(
    workspace: ws.Workspace,
    job_file: str,
    job: Dict[str, Any],
    code: int,
    ctx: Optional[stage_context.Context],
) -> None:
    """Write ``next.json`` for the stage this worker ran (or was refused), at ``code``; no kinds.

    Every path of :func:`run` ends here (T3 plan, section 1): the handler's
    exit, 1 when it raised, and a refusal in :func:`_checked` at its own exit
    (2, 10, ...). The foreground counted the command's kinds already. A
    unit's worker writes nothing: its coordinator concludes after the batch.
    """
    invocation = _invocation(job)
    if invocation is None:
        return
    job_id = os.path.splitext(os.path.basename(job_file))[0]
    try:
        interventions.conclude(
            workspace,
            code,
            view=_view(workspace, ctx, invocation.command, code),
            job=job_id,
            worker=True,
            invocation=invocation,
        )
    except records.RecordsError as exc:
        err("worker: the stage's records were not written: %s" % exc)


def run(argv: Sequence[str], job_file: str, job: Dict[str, Any], workspace: ws.Workspace) -> int:
    """Run the detached stage ``argv`` names; the stage's exit code, or the refusal's."""
    try:
        stage, ctx = _checked(argv, job, workspace)
    except Refusal as exc:
        code = exc.exit_code if isinstance(exc, StageRefusal) else EXIT_REFUSED
        left = jobs_mod.refuse(job_file, str(exc), detail={"stage_exit": code})
        if left:
            err("worker: %s; the job was left as it is (%s)" % (exc, left))
        else:
            err("worker: %s" % exc)
            conclude(workspace, job_file, job, code, None)
        return code
    # The arguments _checked compared with the prompt file: the handler is run with them.
    found = job.get("stage_run")
    stage_run: Dict[str, Any] = found if isinstance(found, dict) else {}
    # The job this worker runs, by the file it was started with: what its guarded
    # runs leave out of the workflow digest (``stage_runner.guarded``'s ``job``).
    ctx = ctx._replace(job_id=os.path.splitext(os.path.basename(job_file))[0])
    try:
        jobs_mod.claim(job_file)
    except jobs_mod.ClaimRefused as exc:
        err("worker: %s; nothing was run" % exc)
        return EXIT_REFUSED
    execution_tree.end_children_on_sigterm(jobs_mod.stop_note_path(job_file))
    sink = activity.Sink(jobs_mod.activity_path(job_file))
    _gate, handler = detachable()[stage]
    captured_out, captured_err = io.StringIO(), io.StringIO()
    code: Optional[int] = None
    error = ""
    try:
        with contextlib.redirect_stdout(captured_out), contextlib.redirect_stderr(captured_err):
            with activity.recording(sink):
                code = handler(ctx, False, **dict(stage_run.get("args") or {}))
    except Exception as exc:  # the outcome is recorded whatever went wrong
        error = "%s: %s" % (type(exc).__name__, exc)
    said = captured_err.getvalue().strip()
    if code is None:
        jobs_mod.finish(
            job_file,
            "failed",
            output=captured_out.getvalue(),
            error=error or said,
            detail={"stage_exit": 1},
            workspace=workspace,
        )
        conclude(workspace, job_file, job, 1, ctx)
        return 1
    if code != 0 and said:
        error = said
    detail: Dict[str, Any] = {"stage_exit": code}
    if said:
        detail["stderr"] = said
    jobs_mod.finish(
        job_file,
        "succeeded" if code == 0 else "failed",
        output=captured_out.getvalue(),
        error=error,
        detail=detail,
        workspace=workspace,
    )
    conclude(workspace, job_file, job, code, ctx)
    return code
