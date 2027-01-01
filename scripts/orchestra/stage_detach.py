"""``--detach``: a stage command handed to a stage worker (``stage_worker``), and what its job records.

:func:`detach_stage` starts the job. Its record carries the stage, its
arguments and the digests the worker checks again (:func:`stage_run_record`),
and how long the whole job may take (:func:`job_seconds`).
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import WORKER_COMMAND, approver, cast_judge, casting, fix_check, interventions, pipeline, stage_gate
from . import approval as approval_mod
from . import cast as cast_mod
from . import fallback as fallback_mod
from . import jobs as jobs_mod
from . import units as units_mod
from .console import emit_json, err, out
from .stage_context import Context
from .stage_context import store_of as _store
from .worker import STAGE_FLAG

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED


def stage_run_record(
    ctx: Context, stage: str, args: Dict[str, Any], cast: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """The ``stage_run`` a detached stage's job carries.

    ``cast`` is the one the command loaded; read now when it is not given.
    One that no longer loads is recorded as None, which the worker refuses.
    """
    if cast is None:
        try:
            cast = cast_mod.load(ctx.workspace, _store(ctx))
        except cast_mod.CastError:
            pass
    _, plan_sha = approval_mod.read_plan(ctx.workspace)
    return {
        "stage": stage,
        "args": dict(args),
        "cast_sha256": cast_mod.sha_of(cast) if cast is not None else None,
        "plan_sha256": plan_sha or None,
        "round": None,
        "batch": None,
    }


def _waves(ctx: Context, args: Dict[str, Any]) -> int:
    """How many unit batches ``implement`` runs one after another: 1 in place or for one ``--unit``."""
    if args.get("unit"):
        return 1
    plan_text, _ = approval_mod.read_plan(ctx.workspace)
    settings = ctx.loaded.implementation_settings()
    checked = units_mod.check(plan_text, settings, units_mod.known_files(ctx.workspace.root))
    if not checked.units:
        return 1
    return max(len(units_mod.schedule(checked.units, settings.max_parallel)), 1)


def job_seconds(ctx: Context, stage: str, args: Dict[str, Any]) -> Optional[float]:
    """The deadline a detached ``stage`` job records as ``jobs.DEADLINE_KEY`` (``jobs.job_deadline``).

    Every run the stage may make one after another: per seat, its fallback
    chain (the seat and each allowed ``fallback[]`` entry) times
    ``pipeline.RUNS_PER_SEAT`` times one run's deadline
    (``pipeline.run_seconds``); times the reviewer
    seats of a review that is not parallel (``review.parallel: false``; the
    code review's counts the security seat it may still add), or
    the unit batches of an ``implement``; plus ``jobs.DEADLINE_SLACK_SECONDS``.
    ``test`` is every frozen command's deadline, and ``design delegate`` the
    approver's one run. ``design`` adds the casting
    judge's two runs (``cast_judge.seconds``), and ``fix`` the fix check it
    ends with (``fix_check.chain_seconds``), and so does a ``test`` that has a
    pending one to run first. None when it cannot be told: the job then takes
    ``jobs.job_deadline``'s bound from its stage.
    """
    slack = jobs_mod.DEADLINE_SLACK_SECONDS
    try:
        if stage == "test":
            commands = cast_mod.load_test_commands(ctx.workspace, _store(ctx))
            checking = 0.0
            if fix_check.pending(ctx.workspace) is not None:
                checking = fix_check.chain_seconds(ctx.loaded, cast_mod.load(ctx.workspace, _store(ctx)))
            return pipeline.TEST_TIMEOUT * max(len(commands), 1) + checking + slack
        row = pipeline.by_command(stage)
        if row.gate == "design_delegate":
            return float(approver.APPROVER_SECONDS) + slack
        if row.cast is None:
            return None
        cast = cast_mod.load(ctx.workspace, _store(ctx))
        allow = cast_mod.fallback_allow(ctx.loaded, cast_mod.kind_of(cast))
        seats = cast_mod.seats(cast, row.cast)
        if stage == "review" and casting.seat_of(cast, stage, casting.SECURITY_SEAT) is None:
            # The round may add it once it has read the real diff (``cast_points.add_required``).
            bench = cast_mod.bench_seat(cast, stage, casting.SECURITY_SEAT)
            seats = [*seats, bench] if bench.get("provider") else seats
        chains = [1 + len(fallback_mod.candidates(seat, allow)) for seat in seats] or [1]
        reviewing = row.cast in cast_mod.perspectives_of(cast)
        if reviewing and not ctx.loaded.review_settings().get("parallel", True):
            runs = sum(chains)
        else:
            runs = max(chains)
        if stage == "implement":
            runs *= _waves(ctx, args)
        one = pipeline.run_seconds(ctx.loaded, stage)
        if one is None:
            return None
        checking = fix_check.chain_seconds(ctx.loaded, cast) if stage == "fix" else 0.0
        if stage == "design":
            checking = cast_judge.seconds(cast)
        return one * pipeline.RUNS_PER_SEAT * runs + checking + slack
    except Exception:  # the bound is advice: a job without one takes jobs.job_deadline's
        return None


def detachable(handlers: Mapping[str, Callable[..., int]]) -> Dict[str, Tuple[str, Callable[..., int]]]:
    """A stage module's ``DETACHABLE``: command -> (``stage_gate`` row, handler).

    The ``pipeline.DETACHED`` rows ``handlers`` has a handler of, by the row's
    gate. ``stage_worker.detachable`` merges the modules', and raises when a
    detached row is left with no handler.
    """
    return {
        command: (str(row.gate), handlers[str(row.gate)])
        for command, row in pipeline.DETACHED.items()
        if row.gate in handlers
    }


def worker_call(stage: str, args: Mapping[str, Any]) -> Tuple[List[str], str]:
    """The argv and the prompt of a job that runs ``stage`` with ``args`` in a stage worker."""
    argv = [
        WORKER_COMMAND,
        STAGE_FLAG,
        stage,
        "--prompt-file",
        jobs_mod.PROMPT_FILE,
        "--job-file",
        jobs_mod.JOB_FILE,
    ]
    return argv, json.dumps({"stage": stage, "args": dict(args)}, sort_keys=True)


def detach_stage(ctx: Context, stage: str, args: Dict[str, Any]) -> int:
    """Start ``stage`` in a stage worker, once the foreground has let it run; print the job.

    The worker checks everything again before it claims the job: its argv
    against the job record, the cast's digest, ``stage_gate.check``, and that
    the plan is still the one this command saw. A stage the worker's
    registry does not hold (``stage_worker.detachable``) is refused here,
    before any job is started, not left to fail in the worker.
    """
    from . import stage_worker  # lazy: stage_worker imports the stage modules, which import this one

    try:
        registered = stage_worker.detachable()
    except RuntimeError as exc:
        err("not detaching %s: %s" % (stage, exc))
        return EXIT_REFUSED
    if stage not in registered:
        err("not detaching %s: it is not a stage a stage worker runs" % stage)
        return EXIT_REFUSED
    record: Dict[str, Any] = {"stage_run": stage_run_record(ctx, stage, args)}
    bound = job_seconds(ctx, stage, args)
    if bound is not None:
        record[jobs_mod.DEADLINE_KEY] = bound
    argv, prompt = worker_call(stage, args)
    # The job id is made first, so the foreground's ``next.json`` can name it
    # once the job has started -- and only then.
    interventions.note_detached(ctx, "")
    try:
        job_stage = pipeline.by_command(stage).job
        job_id = jobs_mod.new_job_id(job_stage)
        job = jobs_mod.start(
            ctx.workspace,
            job_stage,
            argv,
            prompt=prompt,
            record=record,
            job_id=job_id,
        )
    except ValueError as exc:
        err(str(exc))
        return EXIT_REFUSED
    if job.get("status") == "failed":
        err("the stage worker could not be started: %s" % job.get("error"))
        return EXIT_FAILED
    interventions.note_detached(ctx, job_id)
    if ctx.as_json:
        emit_json(job)
    else:
        out("started %s as job %s" % (stage, job.get("id")))
        out("next: jobs wait %s" % job.get("id"))
    return EXIT_OK
