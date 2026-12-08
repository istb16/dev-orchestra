"""The `run` command: delegating one stage to a configured CLI."""

from __future__ import annotations

import argparse
import math
import os
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, Union, cast

from . import (
    activity,
    approval_auto,
    auto_tier,
    clocks,
    execution_tree,
    instructions,
    tier_record,
    units_judge,
    units_run,
)
from . import approval as approval_mod
from . import config as config_mod
from . import config_policy as policy_mod
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import questions as questions_mod
from . import units as units_mod
from . import workspace as ws
from . import worktrees as worktrees_mod
from .cli_args import _seconds
from .cli_common import (
    DEFAULT_MODES,
    _emit_json,
    _err,
    _in_workflow,
    _ledger,
    _load_or_die,
    _out,
    _read_stdin,
    _refuse_if_exhausted,
    _workspace,
    _wrote_plan,
)
from .providers import (
    MODE_IMPLEMENT,
    MODE_PLAN,
    MODE_REVIEW,
    MODES,
    READ_ONLY_MODES,
    SESSION_ID_RE,
    ModelResolutionError,
    Provider,
    get_provider,
    redact,
)
from .summary import describe_spec

# --------------------------------------------------------------------------- run


def _require_prompt(text: str, source: str) -> str:
    """Refuse a prompt that arrived empty, whichever way it arrived.

    An empty prompt is delegated like any other, and the provider then refuses
    it in its own words -- about its stdin, naming neither the source the
    caller used nor the mistake they made. It also costs an attempt to hear it.
    """
    if not text.strip():
        raise SystemExit("empty prompt: %s; nothing was delegated" % source)
    return text


def _both_paths(written: str, resolved: Optional[str]) -> str:
    """Name a path both ways when ``_in_workflow`` rewrote it.

    The resolved path alone is one the caller never typed, and a caller looking
    for their own typo needs to see what they wrote.
    """
    if not resolved or resolved == written:
        return written
    return "%s (resolved to %s)" % (written, resolved)


def _written_outside(written: str, resolved: str) -> str:
    """A hint when the file was written where ``.ai/`` stands, not in the workflow.

    ``_in_workflow`` rewrites the argument, not the file: an orchestrator that
    wrote ``.ai/execution/request.md`` itself put it beside the workflow
    directories, where nothing reads it (#283).
    """
    if resolved == written or not os.path.isfile(written):
        return ""
    return (
        "; a file is there as written, but a .ai/ path in an argument means this"
        " workflow's directory: write the file at the resolved path"
    )


def _quoted(token: str) -> str:
    """``token`` as ``--print-command`` shows it: quoted when it has spaces,
    so an argument such as agy's ``-p`` value stays one argument."""
    if not re.search(r"\s", token):
        return token
    return subprocess.list2cmdline([token]) if os.name == "nt" else shlex.quote(token)


def _read_prompt(args: argparse.Namespace, workspace: Optional[ws.Workspace] = None) -> str:
    if args.prompt_file:
        return _read_prompt_file(args.prompt_file, workspace)
    if args.prompt is not None:
        # Tested against None, not truthiness: `--prompt ""` used to fall
        # through to the stdin branch, where a pipe made it someone else's
        # empty prompt and a terminal blamed a missing one.
        return _require_prompt(args.prompt, "--prompt was empty")
    if not sys.stdin.isatty():
        return _require_prompt(_read_stdin(), "the piped stdin was empty")
    raise SystemExit("no prompt supplied: use --prompt, --prompt-file, or pipe one in")


def _read_prompt_file(prompt_file: str, workspace: Optional[ws.Workspace] = None) -> str:
    """A prompt from a file (or ``-`` for stdin); SystemExit if there is none."""
    if prompt_file == "-":
        return _require_prompt(_read_stdin(), "stdin carried nothing")
    path = (_in_workflow(workspace, prompt_file) if workspace else prompt_file) or prompt_file
    named = _both_paths(prompt_file, path)
    # Deliberately not ws.read_text: its default is right for a report that
    # may legitimately be absent, and turns a mistyped --prompt-file into an
    # empty prompt that runs. Read it so the failure is the caller's to see,
    # and so "no such file" stays distinct from "there and empty" -- they
    # are different mistakes.
    if not os.path.isfile(path):
        trouble = "does not exist" if not os.path.exists(path) else "is not a file"
        raise SystemExit("prompt file %s: %s%s" % (trouble, named, _written_outside(prompt_file, path)))
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
            text = handle.read()
    except OSError as exc:
        raise SystemExit("prompt file cannot be read: %s (%s)" % (named, exc)) from exc
    return _require_prompt(text, "%s is empty" % named)


class _Refused(NamedTuple):
    """Why ``--output`` was not written, and what became of the stdout."""

    message: str
    rejected_file: Optional[str] = None
    #: Set only when the sidecar could not be written, so the caller can print
    #: what would otherwise be lost.
    unsaved_output: str = ""


def _remove_if_present(path: str) -> None:
    """Remove ``path``. Gone is the state being asked for, so gone already is not a failure."""
    try:
        os.remove(path)
    except OSError:
        pass


def _answered(result: Any) -> bool:
    """Whether a run produced a result: it ended ``ok`` and printed something.

    One function because ``--output`` and the bare print ask the same question,
    and which of them the caller used says nothing about whether the run
    answered. "Printed something" is ``strip()``-empty or not; see
    ``_save_output`` for why nothing finer.
    """
    return bool(result.ok and result.stdout.strip())


class _Saved(NamedTuple):
    """What writing ``--output`` came to, for the job record and ``_report_outcome`` to report."""

    #: Why ``_save_output`` declined to write; None when it wrote.
    refused: Optional[_Refused]
    #: False only when writing ``--output`` raised ``OSError``.
    written: bool
    write_error: str
    target: str = ""
    #: Where the text meant for ``--output`` was kept after a failed write; None when that failed too.
    rejected_file: Optional[str] = None
    #: The units judge record's ``summary()``: ``status``, ``used``, ``outcome``,
    #: ``plan_written``. None when no judge ran.
    summary: Optional[Dict[str, Any]] = None


def _save_output(role: str, path: str, result: Any, text: Optional[str] = None) -> Optional[_Refused]:
    """Save a run's stdout to ``path``; return the complaint if it was refused.

    ``text``, when given, is written instead of ``result.stdout``, and only
    inside the ``_answered`` branch: whether to write at all stays decided by
    ``result``, so a text the units judge produced never reaches a run that
    would be refused.

    The file named by ``--output`` is usually the one the run was asked to
    revise, so writing a bad result destroys the input: a stalled Architect
    replaced a 50,088-byte plan with the 150 bytes it had emitted before going
    quiet. Only an ``ok`` run that produced something may overwrite, and
    "produced something" is ``strip()``-empty or not. Nothing finer: a size
    threshold is a number wrong for some role, and a short-but-real result is
    the caller's to judge, not this function's.

    The refused stdout goes to a sidecar rather than nowhere. It used to
    survive by landing in the target, and it is often the only account of what
    the run did instead of the work. The same ``strip()`` decides there is
    anything to keep -- a sidecar holding two newlines is a file to delete.
    A failed run's ``partial_output``, which its adapter kept out of stdout,
    goes there too, and only there.
    """
    sidecar = path + ".rejected"
    # An earlier attempt's sidecar is not this run's account of itself, and the
    # operator is told to read one before spending the next attempt. Cleared
    # first so no branch below can leave one behind by forgetting to.
    _remove_if_present(sidecar)
    if _answered(result):
        ws.write_text(path, result.stdout if text is None else text)
        return None
    message = "%s produced nothing usable; %s is unchanged." % (role, path)
    kept = result.stdout if result.stdout.strip() else result.partial_output
    if not kept.strip():
        return _Refused(message)
    try:
        ws.write_text(sidecar, kept)
    except OSError as exc:
        # Keeping the output is the convenience; failing at it must cost only
        # the convenience, not the output and not the report of the run itself.
        return _Refused(
            message + " It could not be kept in %s (%s), so it follows here." % (sidecar, exc),
            unsaved_output=kept,
        )
    return _Refused(message + " Its partial output is in %s." % sidecar, rejected_file=sidecar)


class _Seat(NamedTuple):
    """The configured seat a `run` delegates to, before anything is opened."""

    role: str
    tier: Optional[str]
    reviewer_index: Optional[int]
    spec: Dict[str, Any]
    mode: str
    provider_name: str
    #: How the project-file checks name the seat: "reviewers[N]",
    #: "<role>.model_tiers.<tier>" or the role.
    label: str
    #: What the ledger, the budget, the job and the run log call the run: the
    #: role, or ``architect_questions`` under ``--questions``. The role still
    #: picks the provider, the model, the mode and the deadline.
    stage: str
    #: Which tier the run uses, who chose it and why; None when nothing was
    #: chosen (no ``--tier``, and no ``light`` tier for the CLI to choose).
    tier_choice: Optional[tier_record.TierChoice] = None


class _UnitRun(NamedTuple):
    """The work unit a ``run implementer --unit`` runs, once it is claimed."""

    name: str
    #: Run in the user's tree, with no worktree and no merge.
    in_place: bool
    #: Where the agent runs: the unit's worktree, or the user's tree.
    cwd: str
    #: Whether this run spent one of the implementer's attempts (the pass rule).
    attempt_spent: bool = True
    #: What goes in front of the prompt; "" in a worker, whose prompt has it.
    header: str = ""
    #: The unit's record before it was claimed, put back if the run is refused.
    previous: Optional[Dict[str, Any]] = None


class _Run(NamedTuple):
    """What every launch of one `run` shares, once the books are open."""

    args: argparse.Namespace
    seat: _Seat
    provider: Provider
    workspace: ws.Workspace
    book: ledger_mod.Ledger
    timeout: int
    idle_timeout: Optional[float]
    #: Where ``timeout`` came from, as the kill message names it.
    timeout_origin: str
    #: Where the idle deadline came from, as the stall message names it.
    idle_origin: str = ""
    #: Where the agent runs; "" is ``workspace.root``. The workflow's state
    #: stays in ``workspace`` wherever the agent runs.
    cwd: str = ""
    unit: Optional[_UnitRun] = None


class _Attempt(NamedTuple):
    """One launch: its in-flight token and result, and what it was asked to continue."""

    token: str
    result: Any
    #: The ``resume_session`` passed to ``_run_once``: None for a fresh run and
    #: for the retry. Never ``result.session_id`` -- this is what the retry
    #: condition and the ``:resumed`` usage label read.
    session_id: Optional[str]
    resume_detail: Optional[Dict[str, Any]]
    #: What the CLI reported for a resumed run, before the parent's share was
    #: taken off: the next resume subtracts it (``resume.session_cost_usd``).
    #: Kept only for an adapter whose resumed cost is the chain's total.
    session_cost_usd: Optional[float] = None
    #: Whether ``session_cost_usd`` was kept, so the end event carries it --
    #: None included, which says the chain's total is unknown.
    session_cost_kept: bool = False


def cmd_run(args: argparse.Namespace) -> int:
    loaded = _load_or_die(args.cwd)
    # Before the tier is chosen: `_tier_choice` trusts --tier-reason.
    problem = _tier_arg_refusal(args, args.role)
    if problem:
        return _refuse_run(args, [problem])
    seat = _resolve_seat(args, loaded, _tier_choice(args, loaded))
    if seat is None:
        return 2
    # Refused before anything is printed, spent or started, and into the job
    # record as well as onto stderr, for the reason `_read_prompts` gives.
    # None of these messages carries an argument's value.
    problem = _mode_refusal(args, seat)
    if problem:
        return _refuse_run(args, [problem])
    workspace = _workspace(args)
    # Before the provider is known: these depend on the arguments alone.
    problem = (
        _questions_refusal(args, seat.role, workspace)
        or _resume_refusal(args, seat.role, seat.mode, workspace)
        or _unit_arg_refusal(args, seat.role)
    )
    if problem:
        return _refuse_run(args, [problem])
    try:
        provider = get_provider(seat.provider_name)
    except ValueError as exc:
        _err(str(exc))
        return 2
    refused = _preflight_refusals(args, loaded, seat, provider)
    if refused:
        return _refuse_run(args, refused)
    if args.print_command:
        return _print_command(args, loaded, seat, provider, workspace)
    refused, warned_before = _enforcement_refusal(loaded, seat, provider)
    if refused:
        return _refuse_run(args, refused)
    if warned_before:
        _err("warning: %s: %s" % (seat.role, warned_before))
    prompt, resume_prompt = _read_prompts(args, workspace)
    # The approval gate. Before the ledger is opened and before the budget is
    # consumed: a refused run must cost nothing, and before --detach: a worker
    # must never be the process that finds out first. The worker checks again
    # all the same -- --job-file is a flag on a public parser, and a worker
    # that trusted its parent would be the way round the gate; its refusal
    # goes into the job record, for the reason `_read_prompts` gives about stderr. That
    # refusal costs the attempt the parent consumed before handing over: it
    # is not given back.
    # --force is deliberately not honoured here. It overrides a budget, which
    # is a resource; approval is the user's consent, and the human who would
    # force past it is the human who can say yes, which `design approve`
    # records.
    refusal, unattended = _role_gates(args, loaded, workspace, seat, prompt, resume_prompt)
    if refusal is not None:
        if args.unit and args.job_file and seat.role == "implementer":
            # The parent claimed the unit; refused here, it ran nothing.
            _finish_unit(workspace, args.unit, False)
        return refusal
    block = _instruction_prefix(args, loaded, seat)
    # After the gates, so an unapproved plan is refused as it always was,
    # before a worktree is made or anything is claimed. An architect's unit
    # claims nothing: it runs in the user's tree, in plan mode, and is only a
    # piece of its design pass in the ledger (`_spend_attempt`).
    unit: Optional[_UnitRun] = None
    if args.unit and seat.role == "implementer":
        claimed = (
            _worker_unit(args, workspace) if args.job_file else _claim_unit(args, loaded, provider, workspace)
        )
        if isinstance(claimed, int):
            return claimed
        unit = claimed
        prompt = unit.header + block + prompt
    else:
        prompt = block + prompt
    timeout, timeout_origin = _deadline(args, loaded, seat)
    idle_timeout, idle_origin = _idle_deadline(args, loaded, seat, provider)
    book = _ledger(args, workspace)
    refusal, attempt_spent = _spend_attempt(args, book, seat, workspace, unit)
    if refusal is not None:
        if unit is not None:
            _release_unit(args, workspace, unit)
        return refusal
    if unit is not None and not args.job_file:
        units_mod.update(workspace, unit.name, {"attempt_spent": attempt_spent})
        unit = unit._replace(attempt_spent=attempt_spent)
    if unattended:
        # Only once nothing refuses the run, and in the parent before it hands
        # over: a refused run leaves the questions open, and a worker finds
        # them answered.
        _leave_open_questions_to_the_architect(workspace)
    if args.detach:
        return _detach(args, workspace, seat, prompt, resume_prompt, timeout, unit)
    if args.job_file:
        # A detached worker: `jobs cancel` must reach the CLI it runs, which is
        # in a session of its own.
        execution_tree.end_children_on_sigterm(jobs_mod.stop_note_path(args.job_file))
    run = _Run(
        args,
        seat,
        provider,
        workspace,
        book,
        timeout,
        idle_timeout,
        timeout_origin,
        idle_origin,
        cwd=unit.cwd if unit is not None else workspace.root,
        unit=unit,
    )
    return _run_in_process(run, loaded, prompt, resume_prompt, warned_before)


def _run_in_process(
    run: _Run,
    loaded: config_mod.LoadedConfig,
    prompt: str,
    resume_prompt: Optional[str],
    warned_before: str,
) -> int:
    """Launch the run in this process, close its books and report it: what a run that is not detached does."""
    args, workspace, unit = run.args, run.workspace, run.unit
    session_id: Optional[str] = None
    resume_detail: Optional[Dict[str, Any]] = None
    parent_chain: Optional[float] = None
    if args.resume:
        session_id, resume_detail, parent_chain = _choose_resume(
            loaded, workspace, run.provider, run.seat.provider_name
        )
    # Written down before the call, so a stall is visible from outside this
    # process and survives it dying. The record is kept: whether the user
    # forced this run is in it, and the worker's own --force says nothing.
    job = jobs_mod.claim(args.job_file) if args.job_file else None
    # Every run a worker makes reports its tool uses beside the job, the fresh
    # retry after a rejected resume included, so `n` carries on. Installed for
    # this call only: a worker run in-process, as the tests do, must not leave
    # its sink on the thread.
    sink = activity.Sink(jobs_mod.activity_path(args.job_file)) if args.job_file else None
    # A unit is finished whatever ends the run, a refusal or Ctrl+C included,
    # so its worktree is never left behind by a run that is over.
    unit_open = unit is not None
    try:
        with activity.recording(sink):
            # `resume_prompt` is read whenever --resume is given, and a session id
            # is only ever found under --resume.
            attempt = _run_once(
                run, cast(str, resume_prompt) if session_id is not None else prompt, session_id, resume_detail
            )
            if attempt is None:
                return 2
            if (
                attempt.session_id is not None
                and attempt.resume_detail is not None
                and attempt.result.resume_rejected
            ):
                retried = _retry_fresh_after_rejection(run, job, attempt, prompt)
                if isinstance(retried, int):
                    return retried
                attempt = retried
            if attempt.session_id is not None and not attempt.result.resume_rejected:
                attempt = _resumed_own_cost(run, attempt, parent_chain)
        if unit is not None:
            # Before the outcome: `jobs wait` returns on the job's status, and
            # what it returns to must find the unit's tree and diff written
            # and its worktree gone.
            unit_open = False
            _finish_unit(workspace, unit.name, bool(attempt.result.ok))
        saved = _record_outcome(run, attempt, loaded)
    finally:
        if unit_open and unit is not None:
            _finish_unit(workspace, unit.name, False)
    # Printed last, and after the books are closed. Showing the output used to
    # come first, so a console that could not encode one character of it took
    # the accounting and the in-flight entry down with it: the tokens went
    # unrecorded and the next command reported this finished run as abandoned.
    # Nothing below this line is allowed to decide whether the run happened.
    return _report_outcome(run, attempt, warned_before, saved)


def _tier_choice(
    args: argparse.Namespace, loaded: config_mod.LoadedConfig
) -> Optional[tier_record.TierChoice]:
    """Which tier this run uses, who chose it and why; None when nothing is chosen.

    ``--tier`` is the caller's choice and ``--no-auto-tier`` the role's own
    model. A worker gets one of the two from its parent with ``--tier-reason``,
    and records the parent's decision rather than making its own. Otherwise
    the CLI chooses for the implementer and the review fixer, and only when
    the role has a ``light`` tier: without one, the run is what it always was.
    """
    reason = getattr(args, "tier_reason", None)
    # `_tier_arg_refusal` has already refused a reason outside a worker, and
    # one handed without its cause.
    cause = getattr(args, "tier_cause", None)
    if args.tier:
        if reason and cause:
            return tier_record.TierChoice(args.tier, tier_record.SOURCE_AUTO, reason, cause)
        return tier_record.TierChoice(
            args.tier, tier_record.SOURCE_EXPLICIT, "--tier %s" % args.tier, tier_record.CAUSE_CALLER
        )
    role = args.role
    if role not in tier_record.ROLES:
        return None
    if getattr(args, "no_auto_tier", False):
        if reason and cause:
            return tier_record.TierChoice(None, tier_record.SOURCE_AUTO, reason, cause)
        return tier_record.TierChoice(
            None, tier_record.SOURCE_OFF, "--no-auto-tier", tier_record.CAUSE_CALLER
        )
    tiers = loaded.tiers(role)
    settings = loaded.optimization_settings()
    if tier_record.LIGHT not in tiers or not auto_tier.enabled(settings):
        return None
    workspace = _workspace(args)
    unit = args.unit if role == "implementer" else None
    return auto_tier.choose(
        role,
        settings,
        tiers,
        ws.read_text_strict(workspace.plan_path) if role == "implementer" else None,
        unit,
        (ws.read_json(workspace.consolidated_json_path, {}) or {}) if role == "review_fixer" else {},
        list(workspace.read_state().get("events") or []),
        instructions.watched_paths(loaded),
    )


def _resolve_seat(
    args: argparse.Namespace,
    loaded: config_mod.LoadedConfig,
    choice: Optional[tier_record.TierChoice] = None,
) -> Optional[_Seat]:
    """The seat ``args.role`` names; None, with the reason on stderr, if there is none.

    ``choice`` is ``_tier_choice``'s: its tier is the one the seat runs on.
    """
    role = args.role
    tier = choice.tier if choice is not None else args.tier
    reviewer_index = None
    try:
        if role in config_mod.KNOWN_ROLES:
            spec = loaded.role(role, tier)
        elif tier:
            # Reviewers are already one model each; the panel is the routing.
            _err("--tier applies to %s, not to a reviewer" % ", ".join(config_mod.KNOWN_ROLES))
            return None
        else:
            reviewer_index, spec = config_mod.find_reviewer(loaded.data, role)
    except config_mod.ConfigError as exc:
        _err(str(exc))
        return None

    mode = args.mode or DEFAULT_MODES.get(role, MODE_REVIEW)
    provider_name = str(spec.get("provider"))
    if reviewer_index is not None:
        label = "reviewers[%d]" % reviewer_index
    elif tier:
        label = "%s.model_tiers.%s" % (role, tier)
    else:
        label = role
    stage = questions_mod.RUN_STAGE if getattr(args, "questions", False) else role
    return _Seat(role, tier, reviewer_index, spec, mode, provider_name, label, stage, choice)


def _deadline(args: argparse.Namespace, loaded: config_mod.LoadedConfig, seat: _Seat) -> Tuple[int, str]:
    """The run's total deadline in seconds, and where it came from.

    ``--timeout`` first; then ``run.timeout_seconds.<role>`` for a role, or
    ``review.timeout_seconds`` for a reviewer, as ``review run`` reads it. A
    detached worker comes back here, so parent and worker agree.
    """
    if args.timeout:
        return args.timeout, "--timeout"
    if seat.reviewer_index is not None:
        review = config_mod.review_timeout(loaded)
        return review.seconds, "review.timeout_seconds, %s" % review.source
    deadline = config_mod.run_timeout(loaded, seat.role)
    return deadline.seconds, "run.timeout_seconds.%s, %s" % (seat.role, deadline.source)


def _idle_deadline(
    args: argparse.Namespace, loaded: config_mod.LoadedConfig, seat: _Seat, provider: Provider
) -> Tuple[Optional[float], str]:
    """The run's no-output deadline, before the provider has its say, and where it came from.

    ``--idle-timeout`` first, otherwise ``config.idle_timeout`` for the run's
    mode -- so a run that may change files (the implementer, the review
    fixer, or ``--mode implement``) gets the longer one. A role's
    ``options.idle_timeout`` still comes before all of it, in the provider;
    the origin names it then, but only when the provider takes that option
    and waits what it says.
    """
    options = seat.spec.get("options")
    configured = options.get("idle_timeout") if isinstance(options, dict) else None
    if (
        configured is not None
        and clocks.is_seconds(configured)
        and "idle_timeout" in provider.option_keys
        and provider.idle_timeout(options, None) == float(configured)
    ):
        origin = "%s options.idle_timeout" % seat.label
    elif args.idle_timeout is not None:
        origin = "--idle-timeout"
    else:
        origin = ""
    if args.idle_timeout is not None:
        return args.idle_timeout, origin
    idle = config_mod.idle_timeout(loaded, seat.mode)
    if not origin:
        if idle.source == config_mod.WRITE_RUN_MINIMUM:
            origin = "the minimum for a run that may change files"
        else:
            origin = "review.idle_timeout_seconds, %s" % idle.source
    return idle.seconds, origin


def _timeout_message(role: str, seconds: int, origin: str) -> str:
    """What stderr says about a run killed at its deadline: the number, and the key that raises it."""
    if origin == "--timeout":
        return "%s hit its %ss deadline (--timeout) and was killed." % (role, seconds)
    message = "%s hit its %ss deadline (%s) and was killed; --timeout raises it for one run."
    return message % (role, seconds, origin)


def _mode_refusal(args: argparse.Namespace, seat: _Seat) -> Optional[str]:
    """Why ``--mode`` cannot go on this seat, as a fixed sentence."""
    read_only_role = seat.role not in config_mod.KNOWN_ROLES or DEFAULT_MODES[seat.role] in READ_ONLY_MODES
    if read_only_role and args.mode == MODE_IMPLEMENT:
        return (
            "%s: refused -- %s runs are read-only (plan or review); --mode implement is not "
            "accepted for this role" % (seat.role, seat.role)
        )
    return None


def _preflight_refusals(
    args: argparse.Namespace, loaded: config_mod.LoadedConfig, seat: _Seat, provider: Provider
) -> List[str]:
    """The lines of the first check that refuses this seat its arguments; none if all pass."""
    if seat.mode == MODE_IMPLEMENT:
        # The same reasoning for a write role on a provider whose permission
        # bypass is local-only: nothing of it is taken from the project file.
        from_project = policy_mod.project_write_refusals(loaded).get(seat.label)
        if from_project:
            return ["refused -- %s" % from_project]
    if seat.mode in READ_ONLY_MODES:
        return _refusal_lines(
            seat,
            policy_mod.read_only_arg_refusals(
                loaded, seat.label, provider, seat.mode, args.extra or [], seat.spec.get("options")
            ),
        )
    return []


def _refusal_lines(seat: _Seat, refusals: List[policy_mod.Refusal]) -> List[str]:
    """``run``'s stderr lines of the gate's refusals: the role before a reason of its own provider."""
    return [
        "refused -- %s" % refusal.reason
        if refusal.from_project
        else "%s: refused -- %s" % (seat.role, refusal.reason)
        for refusal in refusals
    ]


def _print_command(
    args: argparse.Namespace,
    loaded: config_mod.LoadedConfig,
    seat: _Seat,
    provider: Provider,
    workspace: ws.Workspace,
) -> int:
    """``--print-command``: print the command the run would start, and start nothing."""
    try:
        resolved = provider.resolve_model(seat.spec.get("model"))
    except ModelResolutionError as exc:
        _err(str(exc))
        return 2
    # Looked up without opening the ledger, so printing spends nothing.
    session_id = None
    if args.resume:
        session_id, _, _ = _choose_resume(loaded, workspace, provider, seat.provider_name)
    # A unit's command runs in its worktree while it has one; printing makes none.
    cwd = workspace.root
    if args.unit and seat.role == "implementer":
        record = units_mod.load_state(workspace)["units"].get(args.unit)
        if isinstance(record, dict) and not record.get("in_place") and record.get("worktree"):
            cwd = str(record["worktree"])
    command = provider.command_line(
        seat.mode,
        resolved,
        cwd,
        args.extra or [],
        seat.spec.get("options"),
        resume_session=session_id,
    )
    _out(" ".join(_quoted(token) for token in command))
    return 0


def _enforcement_refusal(
    loaded: config_mod.LoadedConfig, seat: _Seat, provider: Provider
) -> Tuple[List[str], str]:
    """The provider's read-only enforcement, judged before anything is spent.

    Returns ``(refusal lines, warning)``: the lines when the seat is refused,
    otherwise the warning to print once, if any.
    """
    if seat.mode in READ_ONLY_MODES:
        refusals, warning = policy_mod.read_only_enforcement_gate(
            loaded, seat.label, provider, seat.provider_name
        )
        return _refusal_lines(seat, refusals), warning
    return [], ""


def _read_prompts(args: argparse.Namespace, workspace: ws.Workspace) -> Tuple[str, Optional[str]]:
    """The fresh prompt and, under ``--resume``, the resumed one; SystemExit if either is missing."""
    try:
        prompt = _read_prompt(args, workspace)
        # Both prompts are read before anything is spent: which one is sent
        # is only known once `cmd_run` has read the run log.
        resume_prompt = _read_prompt_file(args.resume_prompt_file, workspace) if args.resume else None
    except SystemExit as exc:
        # A worker's stderr is DEVNULL, so a reason left there reaches nobody:
        # every exit `run` can take before the outcome is written has
        # to put its message in the job record, or the run is reported only as
        # a worker that vanished having recorded no outcome -- which is also
        # what is said about one that was killed. The same goes for the
        # ModelResolutionError exit in `_run_once`. The foreground call keeps the
        # message on stderr, where its caller is watching.
        _fail_job(args, str(exc))
        raise
    return prompt, resume_prompt


def _spend_attempt(
    args: argparse.Namespace,
    book: ledger_mod.Ledger,
    seat: _Seat,
    workspace: ws.Workspace,
    unit: Optional[_UnitRun] = None,
) -> Tuple[Optional[int], bool]:
    """Take this run's attempt from the budget: the exit code if it is refused
    one, and whether an attempt was spent.

    A unit is a piece of its plan's pass (``units.pass_key``): only the first
    piece of a pass, and a rerun of one, spends an attempt. So is an
    architect's ``--unit``, which claims no unit record.
    """
    book.clear_stalls()
    choice = seat.tier_choice
    if choice is not None and choice.source == tier_record.SOURCE_AUTO:
        # The CLI chose: the note says so, and why, so the caller can overrule
        # it with --tier or --no-auto-tier next time.
        if seat.tier:
            _err("note: running %s on its %r tier (auto: %s)" % (seat.role, seat.tier, choice.reason))
        else:
            _err("note: running %s on its own model (auto: %s)" % (seat.role, choice.reason))
    elif seat.tier:
        _err("note: running %s on its %r tier (%s)" % (seat.role, seat.tier, describe_spec(seat.spec)))
    piece = unit.name if unit is not None else (args.unit or "")
    key = units_mod.pass_key(workspace, seat.stage) if piece else ""
    refusal = _refuse_if_exhausted(book, seat.stage, args.force, piece, key)
    if refusal is not None:
        return refusal, False
    spent = book.check(seat.stage, piece, key) if args.force and not args.job_file else []
    if seat.stage == questions_mod.RUN_STAGE and spent:
        # One flag, several limits: the user who asked for one more round past
        # the cap may not know a budget was spent as well. Each one is named as
        # the ledger names it, so a spent workflow-wide limit is not reported
        # as this run's own budget.
        _err(
            "note: --force also overrides a spent budget, and this round runs past it: %s" % "; ".join(spent)
        )
    try:
        if not args.job_file:
            return None, book.consume(seat.stage, force=args.force, piece=piece, key=key)
    except ledger_mod.BudgetExhausted as exc:
        _err(str(exc))
        return ledger_mod.EXIT_BUDGET_EXHAUSTED, False
    # A worker spends nothing: its parent did, and recorded whether.
    return None, unit.attempt_spent if unit is not None else True


def _detach(
    args: argparse.Namespace,
    workspace: ws.Workspace,
    seat: _Seat,
    prompt: str,
    resume_prompt: Optional[str],
    timeout: int,
    unit: Optional[_UnitRun] = None,
) -> int:
    """``--detach``: start a worker for the run and return at once."""
    # Hand the work to a detached worker so this call cannot block. The
    # budget was already consumed above, so the worker must not do it again.
    passthrough = _detached_argv(args, seat.role, workspace.workflow, seat.tier_choice)
    job = jobs_mod.start(
        workspace,
        seat.stage,
        passthrough,
        prompt=prompt,
        timeout=timeout,
        resume_prompt=resume_prompt,
        force=bool(args.force),
        unit=unit.name if unit is not None else "",
        worktree=unit.cwd if unit is not None and not unit.in_place else None,
    )
    if unit is not None:
        if job.get("status") == "failed":
            # No worker to finish it: its worktree goes now.
            _finish_unit(workspace, unit.name, False)
        else:
            units_mod.update(workspace, unit.name, {"job": job["id"]})
    if args.json:
        _emit_json(job)
    else:
        _out("started %s as job %s" % (seat.stage, job["id"]))
        _out("follow it with: dev-orchestra jobs wait %s" % job["id"])
    return 0 if job.get("status") != "failed" else 1


def _run_once(
    run: _Run, text: str, resume_session: Optional[str], resume_detail: Optional[Dict[str, Any]]
) -> Optional[_Attempt]:
    """Start one in-flight entry and run the provider on ``text``.

    None when the model cannot be resolved: that entry is ended, the job is
    failed and the reason is on stderr.
    """
    args, seat, book = run.args, run.seat, run.book
    begun: Dict[str, Any] = {
        "mode": seat.mode,
        "provider": seat.provider_name,
        "command": run.provider.executable,
        "job": args.job_file,
        "tier": seat.tier or None,
    }
    if seat.tier_choice is not None:
        begun["tier_choice"] = seat.tier_choice.to_dict()
    if resume_detail is not None:
        begun["resume"] = dict(resume_detail)
    token = book.begin(seat.stage, begun, deadline=run.timeout)
    # The keyword only when there is a session: an adapter that cannot
    # resume is called exactly as it was before resuming existed.
    resuming: Dict[str, Any] = {"resume_session": resume_session} if resume_session is not None else {}
    try:
        result = run.provider.run(
            text,
            seat.mode,
            run.cwd or run.workspace.root,
            seat.spec.get("model"),
            timeout=run.timeout,
            extra_args=args.extra or [],
            options=seat.spec.get("options"),
            idle_timeout=run.idle_timeout,
            **resuming,
        )
    except ModelResolutionError as exc:
        book.end(token, "failed", dict(_tier_detail(run), error=str(exc)))
        _fail_job(args, str(exc))
        _err(str(exc))
        return None
    except BaseException as exc:
        # Anything else raised before the provider had a result to hand
        # back, Ctrl+C included -- it still surfaces, but the in-flight entry
        # is closed and the job failed first, so the next command does not
        # report this run as abandoned or still running.
        error = redact("%s: %s" % (type(exc).__name__, exc))
        book.end(token, "failed", dict(_tier_detail(run), error=error))
        _fail_job(args, error)
        raise
    return _Attempt(token, result, resume_session, resume_detail)


def _tier_detail(run: _Run) -> Dict[str, Any]:
    """The part of every run end event that marks it as one (``tier_record.is_run_end``).

    The tier, the choice and the unit. ``_end_detail`` starts from it, and a
    run that failed before the provider answered records it alone, so a
    light run whose model cannot be resolved is still a failed light run
    (``tier_record.last_light_failure``) and the next one retries on the
    role's own model.
    """
    detail: Dict[str, Any] = {"tier": run.seat.tier or None}
    if run.seat.tier_choice is not None:
        # Only when a tier was chosen, so a run's event is what it always was.
        detail["tier_choice"] = run.seat.tier_choice.to_dict()
    if run.unit is not None:
        detail["unit"] = run.unit.name
        detail["in_place"] = run.unit.in_place
    return detail


def _end_detail(run: _Run, attempt: _Attempt) -> Dict[str, Any]:
    """The detail of a run's end event."""
    seat = run.seat
    result, resume_detail = attempt.result, attempt.resume_detail
    # The tier, the choice and the unit, recorded on the *end* event, not
    # only on the start: the start entry is dropped from the ledger when the
    # stage finishes, and the run log is what a report is written from.
    detail = _tier_detail(run)
    detail.update(
        {
            "mode": seat.mode,
            "provider": seat.provider_name,
            "model": result.resolved.display if result.resolved else None,
            "model_source": result.resolved.source if result.resolved else None,
            "duration_seconds": round(result.duration, 2),
            "timed_out": result.timed_out,
            "stalled": result.stalled,
            "output": run.args.output,
            "billed_tokens": result.usage.billed_tokens,
            # Whether the run left a usable result: an ``ok`` over silence
            # saved nothing, and `status` must not count it as the revision
            # or fix that was asked for. Pure, so the order below stands.
            "answered": _answered(result),
            # The session this run ended in is what the next --resume
            # continues; the rest is what comparing resumed and fresh
            # revisions needs.
            "session_id": result.session_id,
            "context_tokens": result.context_tokens,
            "cost_usd": result.usage.cost_usd,
            "cache_read_tokens": result.usage.cache_read_tokens,
        }
    )
    if resume_detail is not None:
        detail["resume"] = dict(resume_detail, outcome="ok" if result.ok else None)
        if attempt.session_cost_kept:
            # Only on a run that continued a session under an adapter whose
            # cost is the chain's total, for the next one to subtract: the
            # event's own ``cost_usd`` is this run's alone. A rejected resume
            # never got this far, so its ``resume`` block has no such key.
            detail["resume"]["session_cost_usd"] = attempt.session_cost_usd
    if run.unit is not None:
        # Only for a unit: under the pass rule not every run spends an attempt.
        detail["attempt_spent"] = run.unit.attempt_spent
    # Only when there are some, so a run's event is what it always was.
    if result.warnings:
        detail["warnings"] = list(result.warnings)
    return detail


def _retry_fresh_after_rejection(
    run: _Run, job: Optional[Dict[str, Any]], rejected: _Attempt, prompt: str
) -> Union[_Attempt, int]:
    """Record the rejected resumed run and run fresh once; the exit code if that cannot happen."""
    args, role, book = run.args, run.seat.stage, run.book
    result = rejected.result
    # The session is gone (the CLI said so, naming it). That run is
    # recorded as the failure it was, without its stderr, and not in the
    # job: the job's outcome is the fresh run's.
    if result.invoked:
        book.record_usage(role, result.usage.to_dict())
    rejected_detail = _end_detail(run, rejected)
    rejected_detail["context_tokens"] = None
    rejected_detail["resume"] = dict(cast(Dict[str, Any], rejected.resume_detail), outcome="rejected")
    book.end(
        rejected.token,
        "failed",
        rejected_detail,
        charged_seconds=result.duration - result.suspended,
        suspended_seconds=result.suspended,
    )
    _err("note: %s" % _RESUME_REJECTED)
    if not result.invoked:
        # The adapter refused to start it, so nothing came from the CLI:
        # its reason is said here, and still not recorded.
        refused = (result.stderr or "").strip().splitlines()
        if refused:
            _err("note: %s" % refused[-1])
    # Running fresh is another attempt, so it asks the budget as any run
    # does -- as the user asked it, not as the worker was started. A
    # refusal ran nothing, so the attempt already taken is the fresh one's.
    user_force = bool(job.get("force", False)) if job is not None else bool(args.force)
    if result.invoked and not user_force and book.check(role):
        _err(_RESUME_NO_BUDGET)
        _refuse_if_exhausted(book, role, user_force)
        _fail_job(args, _RESUME_NO_BUDGET)
        return ledger_mod.EXIT_BUDGET_EXHAUSTED
    try:
        if result.invoked:
            book.consume(role, force=user_force)
    except ledger_mod.BudgetExhausted as exc:
        _err(_RESUME_NO_BUDGET)
        _err(str(exc))
        _fail_job(args, _RESUME_NO_BUDGET)
        return ledger_mod.EXIT_BUDGET_EXHAUSTED
    retried = _run_once(run, prompt, None, _fresh_resume_detail(_RESUME_REJECTED))
    if retried is None:
        return 2
    return retried


def _resumed_own_cost(run: _Run, attempt: _Attempt, parent_chain: Optional[float]) -> _Attempt:
    """A resumed attempt with its usage costing this run alone (#381).

    An adapter whose resumed cost is not cumulative is left as it reported,
    with no chain total kept: its figure is this run's own. One whose is keeps
    the CLI's figure on the attempt and has the parent's chain taken off, or
    the cost made unknown when that cannot be worked out -- never the chain's
    total recorded as this run's.
    """
    if not getattr(run.provider, "resume_cost_cumulative", False):
        return attempt
    usage = attempt.result.usage
    reported = usage.cost_usd
    attempt = attempt._replace(session_cost_usd=reported, session_cost_kept=True)
    usage.cost_usd = _own_cost(reported, parent_chain)
    if usage.cost_usd is None and _is_number(reported):
        _err("note: this continued run's own cost is unknown; recorded without one")
    return attempt


def _own_cost(chain_after: Any, parent_chain: Any) -> Optional[float]:
    """What a resumed run cost itself: its chain total less its parent's, or None."""
    if not (_is_cost(chain_after) and _is_cost(parent_chain)):
        return None
    after = float(chain_after)
    own = round(after - float(parent_chain), 8)
    if not 0 <= own <= after:
        return None
    return own + 0.0  # a negative zero from float noise is recorded as 0.0


def _chain_cost(events: List[Dict[str, Any]], session_id: str) -> Optional[float]:
    """What the session chain ending in ``session_id`` had cost, from its architect event.

    A resumed event recorded since #381 keeps the CLI's chain total in
    ``resume.session_cost_usd``; any other event's ``cost_usd`` is that total
    -- a fresh run's own cost, or an older resumed event's cumulative figure.
    """
    for event in reversed(events):
        if not isinstance(event, dict) or event.get("stage") != "architect":
            continue
        if event.get("session_id") != session_id:
            continue
        resume = event.get("resume")
        figure: Any = event.get("cost_usd")
        if isinstance(resume, dict) and resume.get("mode") == "resumed" and "session_cost_usd" in resume:
            figure = cast(Dict[str, Any], resume).get("session_cost_usd")
        return float(figure) if _is_cost(figure) else None
    return None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_cost(value: Any) -> bool:
    """A number that can be a cost: finite and not negative (not NaN or ±Infinity)."""
    if not _is_number(value):
        return False
    try:
        figure = float(value)
    except OverflowError:  # an int too large for a float
        return False
    return math.isfinite(figure) and figure >= 0


def _record_outcome(run: _Run, attempt: _Attempt, loaded: config_mod.LoadedConfig) -> Optional[_Saved]:
    """Close the books, write ``--output`` (judged first if asked), then say in the job how it finished.

    Returns what the write came to, or None without ``--output``. The units
    judge only supplies the text; ``_write_output`` is the one place that writes.
    """
    finished = _finished_fields(attempt)
    _close_books(run, attempt, finished)
    judged: Optional[Tuple[str, units_judge.Record]] = None
    interrupt: Optional[BaseException] = None
    if _judge_applies(run, loaded, attempt):
        judged, interrupt = _judge(run, attempt, loaded)
    saved = _write_output(run, attempt, judged[0] if judged else None)
    if judged is not None and saved is not None:
        summary = _keep_judged(run, judged[0], judged[1], saved, attempt.result.stdout)
        saved = saved._replace(summary=summary)
    _finish_job(run, attempt, finished, saved)
    if interrupt is not None:
        # The plan, the record and the job are written; a cancel still cancels
        # (Ctrl+C exits 130), but not before saying the plan was not written:
        # ``_report_outcome`` is not reached.
        _say_unwritten(saved)
        raise interrupt
    return saved


def _close_books(run: _Run, attempt: _Attempt, finished: Dict[str, Any]) -> None:
    """Record the run's usage and end its ledger entry."""
    # The books are closed before the job says it finished. `jobs wait`
    # returns on that status, and a caller that reads `tokens show` next used
    # to find the run's usage not yet written: the worker recorded "succeeded"
    # first and the account a moment later. A failure in the accounting still
    # finishes the job -- as failed, naming it -- rather than leaving a worker
    # that vanished, or a success whose usage is nowhere.
    args, seat, book = run.args, run.seat, run.book
    result = attempt.result

    try:
        # Recorded whatever the outcome -- a failed run still spent what it spent.
        # A run that never started one is a different thing, and counting it as
        # unreported would make the account call itself incomplete over a run with
        # nothing to report.
        if result.invoked:
            # Labelled by tier when there is one, so `tokens show` can answer the
            # question a tier exists to raise: did the cheaper one cost less. A
            # continued session is labelled too, to be read against fresh runs.
            label = ""
            if seat.tier:
                label = "%s:%s" % (seat.stage, seat.tier)
            elif attempt.session_id is not None:
                label = "%s:resumed" % seat.stage
            book.record_usage(seat.stage, result.usage.to_dict(), label=label)
        detail = _end_detail(run, attempt)
        book.end(
            attempt.token,
            "ok" if result.ok else ("stalled" if result.stalled else "failed"),
            detail,
            # What the child was measured to take, whatever it exited with. A run
            # killed at its deadline spent the time it spent; so did a failed one.
            # The time the machine slept through is not execution.
            charged_seconds=result.duration - result.suspended,
            suspended_seconds=result.suspended,
        )
    except BaseException as exc:
        if args.job_file:
            # Its own guard, so a job file that cannot be written does not
            # take the place of the failure that brought us here.
            try:
                _fail_job(
                    args,
                    output=result.stdout,
                    error=redact(
                        "the run finished (exit %s) but recording it failed: %s" % (result.exit_code, exc)
                    )[:2000],
                    detail=finished,
                )
            except Exception as finish_exc:
                _err("error: could not record the job's outcome: %s" % redact(str(finish_exc)))
        raise


def _finish_job(run: _Run, attempt: _Attempt, finished: Dict[str, Any], saved: Optional[_Saved]) -> None:
    """Say in the job how the run finished; a plan that could not be written fails it."""
    args, result = run.args, attempt.result
    if not args.job_file:
        return
    detail = dict(finished)
    if saved is not None:
        if saved.summary is not None:
            detail["units_judge"] = saved.summary
        if saved.refused is not None:
            detail.update(
                output_written=False, output_target=saved.target, rejected_file=saved.refused.rejected_file
            )
        if not saved.written:
            detail.update(output_written=False, output_target=saved.target, rejected_file=saved.rejected_file)
            jobs_mod.finish(
                args.job_file,
                "failed",
                output=result.stdout,
                error=redact(
                    "the %s run succeeded but writing %s failed: %s"
                    % (run.seat.role, saved.target, saved.write_error)
                )[:2000],
                detail=detail,
            )
            return
    jobs_mod.finish(
        args.job_file,
        "succeeded" if result.ok else "failed",
        output=result.stdout,
        error="" if result.ok else (result.stderr or "").strip()[:2000],
        detail=detail,
    )


def _judge_applies(run: _Run, loaded: config_mod.LoadedConfig, attempt: _Attempt) -> bool:
    """Whether the units judge sees this run: an answered architect plan written to the workflow's plan."""
    args = run.args
    return bool(
        run.seat.role == "architect"
        and run.seat.stage == "architect"
        # ``run.unit`` is set for an implementer's unit only: an architect's
        # ``--unit`` run designs one unit, and is read from ``args``.
        and run.unit is None
        and not getattr(args, "unit", None)
        and args.output
        and loaded.units_judge_spec() is not None
        and _answered(attempt.result)
        and _wrote_plan(run.workspace)({"output": str(args.output)})
    )


def _judge(
    run: _Run, attempt: _Attempt, loaded: config_mod.LoadedConfig
) -> Tuple[Optional[Tuple[str, units_judge.Record]], Optional[BaseException]]:
    """Judge the architect's plan: (the text to write and its record, an interrupt to re-raise).

    Never changes the run's outcome: a judge that fails or is interrupted
    leaves the architect's text. An interrupt (Ctrl+C: any ``BaseException``
    that is not an ``Exception``) is handed back, not swallowed, for the
    caller to raise once the plan and the job are written; an ordinary
    failure is not handed back. The first is None when no judge ran (no role
    after all).
    """
    original = attempt.result.stdout
    resumed = bool(run.args.resume)
    try:
        text, record = units_judge.judge_plan(loaded, run.workspace, run.book, original, resumed)
    except BaseException as exc:
        # Ctrl+C or anything else past judge_plan's own guard: its ledger entry
        # is closed already, and the architect's plan still has to be written.
        spec = loaded.units_judge_spec() or {}
        record = units_judge.Record(
            "failed",
            note="",
            plan_before=original,
            resumed=resumed,
            provider=str(spec.get("provider") or ""),
            attempted=True,
        )
        if isinstance(exc, Exception):
            record.interrupted(original, redact("%s: %s" % (type(exc).__name__, exc)))
            return (original, record), None
        record.interrupted(original)
        return (original, record), exc
    if record is None:
        return None, None
    return (text, record), None


def _keep_judged(
    run: _Run, text: str, record: units_judge.Record, saved: _Saved, original: str
) -> Dict[str, Any]:
    """Keep the architect's own plan, record what was written, store the record; its summary."""
    try:
        ws.write_text(units_judge.architect_copy_path(run.workspace), original)
    except OSError as exc:
        _err("warning: could not keep the architect's own plan: %s" % redact(str(exc)))
    written = saved.written and saved.refused is None
    on_disk = text if written else original
    record.written(written, on_disk)
    try:
        units_judge.store(run.workspace, record, on_disk)
    except Exception as exc:
        _err("warning: could not store the units judge's record: %s" % redact(str(exc)))
    if record.note:
        _err(record.note)
    return record.summary()


def _write_output(run: _Run, attempt: _Attempt, text: Optional[str] = None) -> Optional[_Saved]:
    """Write ``--output`` (``text`` in place of the stdout when the judge made one); None without it.

    The one place the run's output is written. A write that raises ``OSError``
    is reported in the result, with the text it would have written (the
    judged plan, when there is one) kept in a sidecar.
    """
    if not run.args.output:
        return None
    result = attempt.result
    target = _in_workflow(run.workspace, str(run.args.output))
    try:
        refused = _save_output(run.seat.role, target, result, text=text)
    except OSError as exc:
        rejected: Optional[str] = target + ".rejected"
        try:
            ws.write_text(target + ".rejected", result.stdout if text is None else text)
        except OSError:
            rejected = None
        return _Saved(None, False, redact(str(exc)), target, rejected)
    return _Saved(refused, True, "", target)


def _finished_fields(attempt: _Attempt) -> Dict[str, Any]:
    """How a run finished, in the keys a job record keeps it under.

    One builder for the job record and for ``run --json`` in the foreground,
    so a caller reads the same keys whichever way the run was started.
    """
    result = attempt.result
    finished: Dict[str, Any] = {
        "exit_code": result.exit_code,
        "stalled": result.stalled,
        "timed_out": result.timed_out,
        "duration_seconds": round(result.duration, 2),
        "model": result.resolved.display if result.resolved else None,
        "session_id": result.session_id,
    }
    if attempt.resume_detail is not None:
        finished["resume"] = dict(attempt.resume_detail, outcome="ok" if result.ok else None)
    if result.warnings:
        finished["warnings"] = list(result.warnings)
    if result.suspended:
        finished["suspended_seconds"] = round(result.suspended, 2)
    return finished


def _foreground_json(
    run: _Run,
    attempt: _Attempt,
    saved: Optional[_Saved],
) -> Dict[str, Any]:
    """``run --json`` without ``--detach``: the outcome as one object (#286).

    The outcome keys of a finished job record, set under the same conditions:
    ``stage``, ``status``, the ones :func:`_finished_fields` gives, ``error``
    on a failed run that said something, and ``output_written: false``,
    ``output_target`` and ``rejected_file`` only when ``--output`` was refused.
    Two keys a job does not have: ``output``, the answer inline when there was
    no ``--output`` (a job keeps it in its ``.out`` file), and ``answered``.
    ``status`` says how the run went, as a job's does; the exit code also
    counts a refused write and an ``ok`` run that printed nothing, which
    ``answered: false`` names.
    """
    result = attempt.result
    payload: Dict[str, Any] = {
        "stage": run.seat.stage,
        "status": "succeeded" if result.ok else "failed",
    }
    payload.update(_finished_fields(attempt))
    error = "" if result.ok else (result.stderr or "").strip()[:2000]
    if error:
        payload["error"] = error
    target = saved.target if saved is not None else ""
    if saved is not None:
        if saved.refused is not None:
            payload.update(
                output_written=False, output_target=target, rejected_file=saved.refused.rejected_file
            )
        if saved.summary is not None:
            payload["units_judge"] = saved.summary
        if not saved.written:
            payload.update(output_written=False, output_target=target, rejected_file=saved.rejected_file)
            payload["status"] = "failed"
    if saved is None:
        payload["output"] = result.stdout
    payload["answered"] = _answered(result)
    return payload


def _say_unwritten(saved: Optional[_Saved]) -> None:
    """Tell the terminal that ``--output`` was refused or could not be written; nothing when it was.

    A detached worker's stderr goes to DEVNULL; its job record already says
    so (``_finish_job``), and this is for the terminal.
    """
    if saved is None:
        return
    if saved.refused is not None:
        _err(saved.refused.message)
        if saved.refused.unsaved_output:
            _err(saved.refused.unsaved_output)
    if not saved.written:
        where = (
            "the run's output is in %s" % saved.rejected_file
            if saved.rejected_file
            else "the run's output could not be kept"
        )
        _err("error: could not write %s: %s; %s" % (saved.target, saved.write_error, where))


def _report_outcome(run: _Run, attempt: _Attempt, warned_before: str, saved: Optional[_Saved]) -> int:
    """Print the run's output if nothing was saved, say how it went, and return the exit code.

    ``saved`` is what ``_write_output`` did with ``--output``; this only reports it.
    """
    args, role = run.args, run.seat.role
    result = attempt.result
    refused = saved.refused if saved is not None else None
    answered_nothing = False
    if saved is None and not args.job_file:  # no --output
        if not args.json:
            _out(result.stdout)
        # The same judgement `--output` refuses a write on. A run with nowhere
        # to write has no refusal to report, so an `ok` run that printed
        # nothing used to be reported as a success by printing that nothing.
        # The --job-file branch is left out: a worker's stdout is in the job,
        # and `jobs wait` reports the outcome.
        answered_nothing = result.ok and not _answered(result)
    # Whatever the outcome: on success nothing else shows stderr. The
    # enforcement warning was already printed before the run.
    for warning in result.warnings:
        if warning != warned_before:
            _err("warning: %s: %s" % (role, warning))
    if result.stalled:
        origin = "; its idle deadline is from %s" % run.idle_origin if run.idle_origin else ""
        _err(
            "%s produced no output for %.0fs and was treated as stalled (not merely slow)%s."
            % (role, result.idle_for, origin)
        )
    elif result.timed_out:
        _err(_timeout_message(role, run.timeout, run.timeout_origin))
    elif not result.ok:
        _err("%s failed (exit %s): %s" % (role, result.exit_code, result.stderr.strip()[:500]))
    elif answered_nothing:
        # Reported with the outcomes rather than beside the print: an exit 0
        # over silence is a diagnosis, the same one the other branches make.
        # The raw stderr comes along because a CLI that refused the prompt says
        # why there and nowhere else.
        complaint = "%s exited 0 but produced no output." % role
        first_words = result.stderr.strip()[:500]
        if first_words:
            complaint += " Its stderr began: %s" % first_words
        _err(complaint)
    # Said here rather than beside the write, so a refusal and the outcome that
    # caused it read as one report instead of two lines that look at odds.
    _say_unwritten(saved)
    write_failed = saved is not None and not saved.written
    if result.orphans_possible:
        _err("warning: %s's process group may have left orphans; check for stray processes." % role)
    if args.json and not args.job_file:
        # Last, after every diagnostic has gone to stderr: stdout carries the
        # one object and nothing else.
        _emit_json(_foreground_json(run, attempt, saved))
    # A refused write exits non-zero even when the run itself was fine: the
    # promise `--output` makes is that the named file holds this run's result,
    # and exiting 0 over an untouched one lets the next command in a chain read
    # the stale file as if it were new. A run with nothing to show exits the
    # same way for the same reason -- an empty answer is not a result.
    return 0 if result.ok and not refused and not write_failed and not answered_nothing else 1


def _role_gates(
    args: argparse.Namespace,
    loaded: config_mod.LoadedConfig,
    workspace: ws.Workspace,
    seat: _Seat,
    prompt: str,
    resume_prompt: Optional[str],
) -> Tuple[Optional[int], bool]:
    """The implementer's approval gate and the architect's question gate.

    A refusal's exit code, and whether open questions are left to the architect.
    """
    # An open design question refuses it first, whatever the approval says:
    # answering it is what to ask the user about before approving again.
    if seat.role == "implementer":
        refusal = _refuse_while_questions_open(loaded, workspace, args)
        if refusal is None:
            refusal = _refuse_unless_approved(loaded, workspace, args, seat.role)
        if refusal is not None:
            return refusal, False
    # The question gate, placed and checked again by the worker as the
    # approval gate is, for the same reasons. --force is not honoured for an
    # open question -- the answers are the user's -- but is for the round cap,
    # which is a resource limit like a budget.
    unattended = False
    if seat.role == "architect":
        if getattr(args, "questions", False):
            refusal = _refuse_questions_run_past_cap(loaded, workspace, args)
        else:
            refusal, unattended = _refuse_unless_questions_answered(
                loaded, workspace, args, prompt, resume_prompt
            )
        if refusal is not None:
            return refusal, unattended
    return None, unattended


def _refuse_unless_approved(
    loaded: config_mod.LoadedConfig, workspace: ws.Workspace, args: argparse.Namespace, role: str
) -> Optional[int]:
    """Refuse the implementer a plan the user has not approved as it is now."""
    info = approval_auto.current(loaded, workspace)
    if info["state"] not in approval_mod.REFUSED:
        return None
    lines = approval_auto.refusal_lines(info, workspace.relative(workspace.plan_path))
    ignored = policy_mod.approval_ignored_note(loaded)
    if ignored:
        lines.append(ignored)
    # The whole refusal, not its first line: the instruction to ask the user
    # is the part a worker's reader most needs, and the job is all it has.
    _fail_job(args, "\n".join(lines))
    for line in lines:
        _err(line)
    return approval_mod.EXIT_APPROVAL_REQUIRED


def _questions_refusal(args: argparse.Namespace, role: str, workspace: ws.Workspace) -> Optional[str]:
    """Why ``--questions`` cannot go on this command line, as a fixed sentence.

    Checked on every path, as ``_resume_refusal`` is, and before anything is
    spent: a questions run asks, it never writes or revises the plan.
    """
    if not getattr(args, "questions", False):
        return None
    if role != "architect":
        return "--questions applies to architect"
    if getattr(args, "resume", False):
        return "--questions does not combine with --resume: --resume revises the plan"
    if args.output and _wrote_plan(workspace)({"output": args.output}):
        return (
            "--questions does not write the plan: give --output another file "
            "(.ai/execution/design-questions.md)"
        )
    return None


def _refuse_questions_run_past_cap(
    loaded: config_mod.LoadedConfig, workspace: ws.Workspace, args: argparse.Namespace
) -> Optional[int]:
    """Refuse a ``--questions`` run at ``design.max_question_rounds`` unless the user forced it."""
    # A worker always carries --force; whether the user forced this run is in
    # its job record.
    force = jobs_mod.user_forced(args.job_file) if args.job_file else bool(args.force)
    info = questions_mod.current_for(loaded, workspace)
    if force or not questions_mod.cap_reached(info):
        return None
    return _refuse_for_questions(args, questions_mod.cap_refusal_lines(info))


def _refuse_unless_questions_answered(
    loaded: config_mod.LoadedConfig,
    workspace: ws.Workspace,
    args: argparse.Namespace,
    prompt: str,
    resume_prompt: Optional[str],
) -> Tuple[Optional[int], bool]:
    """Refuse the run that writes the plan while a design question is open.

    The flag is whether the open questions are to be left to the architect
    once the run is sure to go ahead: they are judged here as if answered,
    and written by ``_leave_open_questions_to_the_architect``.
    """
    if not args.output or not _wrote_plan(workspace)({"output": args.output}):
        # Only the run that writes the plan is gated: an investigation run
        # with no plan output is not.
        return None, False
    info = questions_mod.current_for(loaded, workspace)
    # Nobody watching -- approval off, or `auto` in CI -- and the questions
    # were asked and recorded, but waiting for an answer would stop the run
    # for good, so the open ones are left to the architect instead. Never by
    # a worker: its parent left them before handing over, so one open now was
    # recorded since, and is refused like any other.
    unattended = info["state"] == "open" and approval_auto.nobody_watching(loaded) and not args.job_file
    if unattended:
        info = questions_mod.as_if_answered(info)
    if questions_mod.refused(info, bool(getattr(args, "resume", False))):
        return _refuse_for_questions(args, questions_mod.refusal_lines(info)), False
    if info["mode"] != "off" and info["answered"] and not args.job_file:
        # The likeliest mistake once the user has answered: a request that
        # does not pass the answers on.
        if not questions_mod.prompt_carries_decisions(prompt + (resume_prompt or "")):
            _err(
                "note: %d design question(s) are answered in %s, and this prompt names neither it "
                "nor a ## Decisions section" % (info["answered"], info["decisions_file"])
            )
    return None, unattended


def _leave_open_questions_to_the_architect(workspace: ws.Workspace) -> None:
    """Record the open design questions as left to the architect by a run nobody is watching."""
    ids = questions_mod.delegate_unattended(workspace)
    if ids:
        _err(
            "note: nobody is watching (design.require_approval), so nobody is there to answer: %s "
            "left to the architect (recorded in %s)"
            % (", ".join(ids), workspace.relative(workspace.decisions_path))
        )


def _refuse_while_questions_open(
    loaded: config_mod.LoadedConfig, workspace: ws.Workspace, args: argparse.Namespace
) -> Optional[int]:
    """Refuse the implementer while a recorded design question is open.

    Whatever the approval says: one given before the answers were recorded
    with it, or while ``design.ask_questions`` was off, does not cover them.
    """
    info = questions_mod.current_for(loaded, workspace)
    if not info["pending"]:
        return None
    return _refuse_for_questions(args, questions_mod.implementer_refusal_lines(info))


def _refuse_for_questions(args: argparse.Namespace, lines: List[str]) -> int:
    _fail_job(args, "\n".join(lines))
    for line in lines:
        _err(line)
    return questions_mod.EXIT_QUESTIONS_PENDING


def _fail_job(args: argparse.Namespace, error: str, **fields: Any) -> None:
    """Record a worker's failure in its job record, the only place it can say so.

    ``error`` goes in as given: a caller whose message may carry a secret
    redacts it first.
    """
    if args.job_file:
        jobs_mod.finish(args.job_file, "failed", error=error, **fields)


def _refuse_run(args: argparse.Namespace, lines: List[str]) -> int:
    """Refuse a run before it starts: exit 2, said on stderr and in the job."""
    _fail_job(args, "\n".join(lines))
    for line in lines:
        _err(line)
    return 2


# --------------------------------------------------------------------------- work units


def _tier_arg_refusal(args: argparse.Namespace, role: str) -> Optional[str]:
    """Why the tier flags cannot go on this command line, as a fixed sentence."""
    no_auto = getattr(args, "no_auto_tier", False)
    if args.tier and no_auto:
        return "--tier and --no-auto-tier do not combine: --tier already names the tier"
    if no_auto and role not in tier_record.ROLES:
        return "--no-auto-tier applies to implementer and review_fixer"
    reason = getattr(args, "tier_reason", None)
    cause = getattr(args, "tier_cause", None)
    handed = reason is not None or cause is not None
    if handed and not args.job_file:
        # Only a detached worker records its parent's choice as the CLI's own.
        return "--tier-reason and --tier-cause are for a detached worker only"
    if handed and not (args.tier or no_auto):
        return "--tier-reason and --tier-cause need --tier or --no-auto-tier"
    if handed and (reason is None or cause is None):
        return "--tier-reason and --tier-cause go together"
    if cause is not None and cause not in tier_record.CAUSES:
        return "--tier-cause must be one of %s" % ", ".join(tier_record.CAUSES)
    return None


def _unit_arg_refusal(args: argparse.Namespace, role: str) -> Optional[str]:
    """Why ``--unit`` cannot go on this command line, as a fixed sentence."""
    if getattr(args, "unit", None) and role not in ("implementer", "architect"):
        return "--unit applies to implementer and architect"
    if getattr(args, "unit", None) and not units_mod.valid_name(args.unit):
        # The architect's names reach no plan, and each new one is a piece of the pass.
        return "--unit must be a unit name, [a-z0-9][a-z0-9_-]*"
    if getattr(args, "unit", None) and getattr(args, "questions", False):
        # A round of questions is not a piece of a design pass.
        return "--unit does not apply to --questions"
    return None


def _claim_unit(
    args: argparse.Namespace, loaded: config_mod.LoadedConfig, provider: Provider, workspace: ws.Workspace
) -> Union[int, _UnitRun]:
    """Claim the unit ``--unit`` names and make its worktree; the exit code if it may not start.

    The plan is checked here (``units.check``); the claim is
    ``units_run.claim``'s.
    """
    name = args.unit
    plan_relative = workspace.relative(workspace.plan_path)
    plan_text = ws.read_text(workspace.plan_path)
    settings = loaded.implementation_settings()
    try:
        found, problems, warnings = units_mod.check(
            plan_text, settings, units_mod.known_files(workspace.root)
        )
    except units_mod.UnitsError as exc:
        return _refuse_run(args, ["--unit %s: %s: %s" % (name, plan_relative, exc)])
    unit = next((entry for entry in found if entry.name == name), None)
    if unit is None:
        return _refuse_run(args, ["--unit %s: %s has no such unit under ## Units" % (name, plan_relative)])
    if problems:
        return _refuse_run(
            args,
            ["--unit %s: the units cannot be run (units check):" % name, *["  - %s" % p for p in problems]],
        )
    # Only said, never refused, and by the parent alone: a worker does not check again.
    # This unit's own: the others' are said when they run (or by units check).
    own = "%s: " % name
    for warning in warnings:
        if warning.startswith(own):
            _err("warning: --unit %s: %s" % (name, warning[len(own) :]))
    try:
        claimed = units_run.claim(
            workspace,
            found,
            unit,
            approval_mod.plan_digest(plan_text),
            settings.max_parallel,
            worktrees_mod.copies_for(workspace.root, provider.worktree_files, loaded.project_path),
            checked_copies=settings.worktree_files,
        )
    except units_run.Refused as exc:
        return _refuse_run(args, ["--unit %s: %s" % (name, exc)])
    if claimed.checks_skipped:
        _err(
            "note: %s: the environment could not be linked into its worktree; "
            "its checks run after the merge" % name
        )
    for skipped in claimed.copies_skipped:
        _err(
            "note: %s: %s not copied into its worktree (%s)"
            % (name, skipped.get("path"), skipped.get("reason"))
        )
    return _UnitRun(
        name,
        claimed.in_place,
        claimed.cwd,
        header=units_mod.header(unit, plan_text, claimed.checks_skipped, settings.unit_tests),
        previous=claimed.previous,
    )


def _instruction_prefix(args: argparse.Namespace, loaded: config_mod.LoadedConfig, seat: _Seat) -> str:
    """The ``## Project instructions`` block a run's prompt starts with; "" when there is none.

    A worker's is "": its parent put the block in the prompt it handed over.
    A reviewer run by name has its instructions put in by ``review run``, and
    the orchestrator's are followed by the session from ``status``, never
    put in a prompt.
    """
    if args.job_file or seat.role not in config_mod.PROMPTED_ROLES:
        return ""
    resolved = instructions.resolve(loaded, seat.role)
    for line in instructions.problem_notes([resolved], "running"):
        _err(line)
    return instructions.run_block(resolved)


def _worker_unit(args: argparse.Namespace, workspace: ws.Workspace) -> Union[int, _UnitRun]:
    """The unit a worker runs, as its parent claimed it; the exit code if it was not."""
    record = units_mod.load_state(workspace)["units"].get(args.unit)
    if not isinstance(record, dict) or record.get("status") != units_mod.RUNNING:
        return _refuse_run(
            args, ["--unit %s: the unit is not running; its parent did not start it" % args.unit]
        )
    in_place = bool(record.get("in_place"))
    cwd = workspace.root if in_place else str(record.get("worktree") or "")
    if not os.path.isdir(cwd):
        _finish_unit(workspace, args.unit, False)
        return _refuse_run(args, ["--unit %s: its worktree is gone" % args.unit])
    return _UnitRun(args.unit, in_place, cwd, attempt_spent=bool(record.get("attempt_spent", True)))


def _release_unit(args: argparse.Namespace, workspace: ws.Workspace, unit: _UnitRun) -> None:
    """Undo a claim whose run was refused its attempt: the worktree goes, the record is put back."""
    if args.job_file:
        _finish_unit(workspace, unit.name, False)
        return
    units_run.release(workspace, unit.name, unit.previous)


def _finish_unit(workspace: ws.Workspace, name: str, ok: bool) -> None:
    """Close a unit's run (``units_run.finish``), and say so when its worktree had to be kept."""
    finished = units_run.finish(workspace, name, ok)
    if finished.kept_worktree is not None:
        reason = " (%s)" % finished.tree_error if finished.tree_error else ""
        kept = finished.kept_worktree or "-"
        _err(
            "note: %s: its result tree could not be written%s; it is recorded as failed, and its "
            "worktree with its edits is kept until units clean: %s" % (name, reason, kept)
        )


#: Why a ``--resume`` run ran fresh. Fixed phrases only: every value they could
#: name (a mode, a provider, a path, a session id, an age, a CLI version) is
#: already in the event's own keys or came from ``state.json`` or the CLI, and
#: `optimization report` counts these strings as they are.
_RESUME_NOT_SUPPORTED = "the provider cannot resume a session"
_RESUME_REJECTED = "the CLI rejected the session it was asked to resume"
_RESUME_REASONS = (
    _RESUME_NOT_SUPPORTED,
    _RESUME_NOT_SUPPORTED + " (unsupported)",
    _RESUME_NOT_SUPPORTED + " (unverified)",
    _RESUME_NOT_SUPPORTED + " (unspecified)",
    "no earlier architect run in this workflow",
    "the last architect run is not resumable: it did not succeed",
    "the last architect run is not resumable: it did not answer",
    "the last architect run is not resumable: it has no session id",
    "the last architect run is not resumable: its session id is not a UUID",
    "the last architect run is not resumable: its recorded mode is not plan",
    "the last architect run is not resumable: its output is not this workflow's plan",
    "the last architect run is not resumable: its recorded provider differs",
    "the last architect run is older than design.resume.max_age_seconds",
    "the last architect run's context exceeds design.resume.max_context_tokens",
    "the last architect run's context is unknown and design.resume.max_context_tokens is set",
    _RESUME_REJECTED,
)
_RESUME_NO_BUDGET = _RESUME_REJECTED + "; running fresh would spend an attempt"


def _resume_refusal(args: argparse.Namespace, role: str, mode: str, workspace: ws.Workspace) -> Optional[str]:
    """Why ``--resume`` cannot go on this command line, as a fixed sentence.

    Decided by the arguments alone, so it is checked on every path: the
    foreground run, ``--print-command``, the parent of ``--detach`` and the
    worker, which must not trust its parent -- ``--job-file`` is a public flag.
    """
    if not getattr(args, "resume", False):
        return "--resume-prompt-file needs --resume" if getattr(args, "resume_prompt_file", None) else None
    if role != "architect":
        return "--resume applies to architect"
    if mode != MODE_PLAN:
        return (
            "--resume applies to architect in plan mode: the session it would continue was "
            "read-only and must stay so"
        )
    if not args.resume_prompt_file:
        return "--resume needs --resume-prompt-file"
    # Both prompts are read before the run: stdin would give the second one
    # nothing, and the run would blame a prompt the user did pipe.
    fresh_from_stdin = args.prompt_file == "-" or (not args.prompt_file and args.prompt is None)
    if args.resume_prompt_file == "-" and fresh_from_stdin:
        return "--resume-prompt-file - needs the fresh prompt from --prompt or a file: stdin is read once"
    # The session continued is one that wrote the plan, so the run continuing
    # it must write the plan too, or an earlier design's context would carry
    # into an unrelated answer.
    if not args.output:
        return "--resume revises this workflow's plan: --output is missing"
    if not _wrote_plan(workspace)({"output": args.output}):
        return "--resume revises this workflow's plan: --output must be .ai/plan.md"
    return None


def _resume_candidate(
    workspace: ws.Workspace,
    events: List[Dict[str, Any]],
    provider: Any,
    provider_name: str,
    design_settings: Dict[str, Any],
) -> Tuple[Optional[str], Dict[str, Any], str]:
    """The session ``--resume`` continues, or why the run goes fresh.

    Returns ``(session_id, resume_detail, provider_note)``. ``provider_note``
    is the adapter's own explanation, for stderr only: it names the CLI
    version and never goes into an event or a job record.

    ``state.json`` is trusted to name the session, as it is trusted with the
    approval and the budget; its values are checked, never repeated.
    """

    def fresh(reason: str, note: str = "") -> Tuple[None, Dict[str, Any], str]:
        return None, _fresh_resume_detail(reason), note

    if not getattr(provider, "supports_resume", False):
        return fresh(_RESUME_NOT_SUPPORTED)
    support = provider.resume_support(workspace.root) or {}
    status = support.get("status")
    if status not in ("verified", "trusted"):
        suffix = status if status in ("unsupported", "unverified") else "unspecified"
        return fresh("%s (%s)" % (_RESUME_NOT_SUPPORTED, suffix), str(support.get("detail") or ""))

    runs = [event for event in events if isinstance(event, dict) and event.get("stage") == "architect"]
    last = runs[-1] if runs else None
    if last is None:
        return fresh("no earlier architect run in this workflow")
    if last.get("status") != "ok":
        return fresh("the last architect run is not resumable: it did not succeed")
    if last.get("answered") is False:
        return fresh("the last architect run is not resumable: it did not answer")
    session_id = last.get("session_id")
    if not session_id:
        return fresh("the last architect run is not resumable: it has no session id")
    # A session id goes on a command line; only a UUID may.
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        return fresh("the last architect run is not resumable: its session id is not a UUID")
    if last.get("mode") != MODE_PLAN:
        return fresh("the last architect run is not resumable: its recorded mode is not plan")
    if not _wrote_plan(workspace)(last):
        return fresh("the last architect run is not resumable: its output is not this workflow's plan")
    if last.get("provider") != provider_name:
        return fresh("the last architect run is not resumable: its recorded provider differs")

    limits = design_settings.get("resume") or {}
    max_age = limits.get("max_age_seconds")
    if not ws.is_int(max_age):
        max_age = config_mod.default_config()["design"]["resume"]["max_age_seconds"]
    ended = approval_mod.epoch_of(last.get("at"))
    if ended is None or time.time() - ended >= max_age:
        return fresh("the last architect run is older than design.resume.max_age_seconds")
    cap = limits.get("max_context_tokens")
    context = last.get("context_tokens")
    if ws.is_int(cap):
        # A run that reported no usable size could be over the cap: only a
        # size shown to be within it resumes.
        if not ws.is_int(context):
            return fresh(
                "the last architect run's context is unknown and design.resume.max_context_tokens is set"
            )
        if context > cap:
            return fresh("the last architect run's context exceeds design.resume.max_context_tokens")
    detail = {
        "requested": True,
        "mode": "resumed",
        "resumed_from": session_id,
        "reason": None,
        "outcome": None,
    }
    if status == "trusted":
        # Trusted as newer than a version that passed, not checked itself:
        # the adapter's sentence says so on stderr, and only the word goes
        # into the record, never the versions.
        detail["trust"] = "newer"
        return session_id, detail, str(support.get("detail") or "")
    return session_id, detail, ""


def _fresh_resume_detail(reason: str) -> Dict[str, Any]:
    """The ``resume`` detail of a ``--resume`` run that runs fresh, and why."""
    return {"requested": True, "mode": "fresh", "resumed_from": None, "reason": reason, "outcome": None}


def _choose_resume(
    loaded: config_mod.LoadedConfig, workspace: ws.Workspace, provider: Any, provider_name: str
) -> Tuple[Optional[str], Dict[str, Any], Optional[float]]:
    """Look up the session ``--resume`` continues and say which it is on stderr.

    The third value is what that session's chain had already cost
    (:func:`_chain_cost`); None when running fresh or when it is unknown.
    """
    events = list(workspace.read_state().get("events") or [])
    session_id, detail, note = _resume_candidate(
        workspace,
        events,
        provider,
        provider_name,
        loaded.design_settings(),
    )
    _announce_resume(session_id, detail, note)
    parent_chain = _chain_cost(events, session_id) if session_id is not None else None
    return session_id, detail, parent_chain


def _announce_resume(session_id: Optional[str], detail: Dict[str, Any], note: str) -> None:
    if session_id is not None:
        _err("note: resuming the last architect session")
        if note:
            _err("note: %s" % note)
        return
    _err("note: --resume requested, running fresh: %s" % detail["reason"])
    if note:
        _err("note: %s" % note)


def _detached_argv(
    args: argparse.Namespace,
    role: str,
    workflow: str,
    tier_choice: Optional[tier_record.TierChoice] = None,
) -> List[str]:
    """Rebuild this invocation for the worker, prompt now coming from a file.

    The prompt's text is deliberately absent: ``jobs.start`` writes it to a
    file of its own, because only it knows the job id the path is built from.
    What goes here is the placeholder it substitutes -- placed, not appended,
    so it lands where this command line has room for it. This used to say
    ``--prompt-file -`` while the worker's stdin was ``DEVNULL``, so every
    detached run delegated an empty prompt -- invisible under the mock
    provider, which does not read one.

    ``workflow`` is the one the parent resolved. The worker resolves its own
    otherwise, from the environment or the session, and its ledger, its run
    log and its own approval check then belong to a workflow the parent was
    never in.

    ``--cwd`` is this process's directory. The worker starts in the
    repository root, and the project file it found from there could be
    another than the one this run found from a subdirectory: the detached
    run then used a model the foreground one would not have.

    ``tier_choice`` is the parent's. One the CLI made goes on as ``--tier``
    or ``--no-auto-tier`` with ``--tier-reason``, so the worker records the
    parent's decision, the one its note printed, instead of making its own.
    """
    start = getattr(args, "cwd", None) or os.getcwd()
    argv = ["--cwd", start, "--workflow", workflow, "run", role, "--force"]
    if tier_choice is not None and tier_choice.source == tier_record.SOURCE_AUTO:
        argv += ["--tier", tier_choice.tier] if tier_choice.tier else ["--no-auto-tier"]
        argv += ["--tier-reason", tier_choice.reason, "--tier-cause", tier_choice.cause]
    elif getattr(args, "no_auto_tier", False):
        argv.append("--no-auto-tier")
    elif args.tier:
        # Left out, the worker ran the role's default model: a more expensive
        # run than the one asked for, recorded without the label a tier exists
        # to be read by.
        argv += ["--tier", args.tier]
    if args.mode:
        argv += ["--mode", args.mode]
    if args.output:
        argv += ["--output", os.path.abspath(args.output)]
    if args.timeout:
        argv += ["--timeout", str(args.timeout)]
    if args.idle_timeout is not None:
        argv += ["--idle-timeout", str(args.idle_timeout)]
    # Ahead of --extra, which is nargs=REMAINDER and takes everything after it.
    # Both used to be appended by `jobs.start`, past the end of a command whose
    # shape only this function knows, and a detached run carrying --extra
    # reached the provider with the two paths as provider arguments.
    argv += ["--prompt-file", jobs_mod.PROMPT_FILE, "--job-file", jobs_mod.JOB_FILE]
    if getattr(args, "resume", False):
        # The worker reads the copy `jobs.start` makes, as it does the fresh
        # prompt, so an edit to the file after this parent checked it does not
        # reach the continued session.
        argv += ["--resume", "--resume-prompt-file", jobs_mod.RESUME_PROMPT_FILE]
    if getattr(args, "questions", False):
        # Left out, the worker would run the plan-writing kind of run: another
        # budget, another gate, and the plan as its output.
        argv.append("--questions")
    if getattr(args, "unit", None):
        # Left out, the worker would run in the user's tree, not the unit's.
        argv += ["--unit", args.unit]
    if args.extra:
        argv += ["--extra", *args.extra]
    return argv


# --------------------------------------------------------------------------- parser


def _add_run_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    run_parser = subparsers.add_parser("run", help="run one configured role against a prompt")
    run_parser.add_argument(
        "role", help="orchestrator | architect | implementer | review_fixer | <reviewer id>"
    )
    run_parser.add_argument(
        "--tier",
        default=None,
        help="run this role on one of its configured model_tiers (e.g. light); without it the "
        "implementer and the review fixer go to their light tier when the work is small",
    )
    run_parser.add_argument(
        "--no-auto-tier",
        action="store_true",
        help="implementer, review_fixer: run on the role's own model, not a tier the CLI would choose",
    )
    run_parser.add_argument("--tier-reason", default=None, help=argparse.SUPPRESS)
    run_parser.add_argument("--tier-cause", default=None, help=argparse.SUPPRESS)
    run_parser.add_argument("--prompt", default=None)
    run_parser.add_argument("--prompt-file", default=None, help="path, or - for stdin")
    run_parser.add_argument("--mode", choices=list(MODES), default=None)
    run_parser.add_argument(
        "--output",
        default=None,
        help="write the response here instead of stdout; kept as it is when the run produced none",
    )
    run_parser.add_argument(
        "--timeout",
        type=_seconds(whole=True),
        default=None,
        help="total deadline in seconds (default: run.timeout_seconds.<role>; "
        "review.timeout_seconds for a reviewer)",
    )
    run_parser.add_argument(
        "--idle-timeout",
        type=_seconds(),
        default=None,
        help="treat as stalled after this long with no output (streaming providers only)",
    )
    run_parser.add_argument("--force", action="store_true", help="run even though a budget is spent")
    run_parser.add_argument(
        "--detach",
        action="store_true",
        help="start the run in its own process and return a job id immediately",
    )
    run_parser.add_argument(
        "--resume",
        action="store_true",
        help="architect only: revise this workflow's plan by continuing the last architect session",
    )
    run_parser.add_argument(
        "--questions",
        action="store_true",
        help="architect only: ask the design questions instead of writing the plan "
        "(budget architect_questions)",
    )
    run_parser.add_argument(
        "--resume-prompt-file",
        default=None,
        help="with --resume: the prompt for a continued session (a fresh run gets --prompt-file)",
    )
    run_parser.add_argument(
        "--json",
        action="store_true",
        help="print the outcome as one JSON object, the output inline (with --detach: the started job)",
    )
    run_parser.add_argument(
        "--unit",
        default=None,
        metavar="NAME",
        help="implementer: run one work unit of the plan's ## Units, in a worktree of its own "
        "when another unit could run beside it; architect: design one unit, its attempt spent once a pass",
    )
    run_parser.add_argument("--job-file", default=None, help=argparse.SUPPRESS)
    run_parser.add_argument("--print-command", action="store_true", help="print the CLI invocation and exit")
    run_parser.add_argument("--extra", nargs=argparse.REMAINDER, help="extra args passed to the provider CLI")
    run_parser.set_defaults(func=cmd_run)
