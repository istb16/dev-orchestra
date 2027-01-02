"""Running one stage's seats from the cast, and recording what came back.

Every 2.0 stage that launches a role goes through here, so each run is built
the same way whichever command asked for it: the seat comes from
``cast.json`` (never the configuration), the prompt opens with the role's
preamble (``prompts``), the run is launched as its ``roles.ROLES`` row
(``provider.run(role=)``), and the process holds its live-run marker
(``home_state.holding_live``) for as long as a role runs, so no human gate
can be recorded meanwhile.

The reading runs (the questioner, the architect, the reviewers) go through
:func:`run_seat` and :func:`run_reviewers`, which refuse a writing role. Every
writing run and every ``test`` run goes through :func:`guarded` instead, which
takes what a run could change behind the CLI's back before it and again after
it:

1. for a writing role, ``launch_problems`` (the platform, layer 2, the
   clearance) once more against the run's own directory;
2. the live marker is held;
3. captured: the repository's refs, HEAD, reflogs, hooks and agent config
   (``push_guard.RefState``), the working tree as a tree object, the
   protected-path baseline (a filesystem walk, not git's ignore rules) and a
   digest of every file of the workflow directory;
4. the run;
5. checked, the checks that need no git first -- a process the run started
   that outlived it, the workflow directory, the protected paths -- then the
   refs, then the change set (``changeset.classify``: git directories, paths
   outside the repository, protected paths, new links, and the fix's allowed
   set or the approval's set);
6. any hit is a **scope stop**: written to ``state["scope_stop"]`` and the
   2.0 home, set on the batch, the batch's other jobs cancelled by signal,
   and from there on no git call is made anywhere in the repository: the
   command exits ``stage_gate.EXIT_SCOPE_STOP`` (10), and every later
   command but ``status``, ``jobs``, ``hooks`` and ``stop clear`` is refused
   with it before it asks git anything.

The CLI writes nothing to the workflow directory while a guarded run is
running: a caller records its event only once :func:`guarded` has returned
without a stop, so the digest taken before is the one expected after.

A unit of ``implement``'s batch runs ``guarded(kind="unit")`` in its own
worker and stops after its ref compare: its protected paths and its change
set are its coordinator's to check, under the batch's lock, once every unit
has ended with no stop flagged (:func:`check_units`). The coordinator charges
each unit from the outcome its worker left in the 2.0 home
(:func:`charge_writing`).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
import sys
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import cast as cast_mod
from . import (
    changeset,
    execution_tree,
    home_state,
    interventions,
    peers,
    pipeline,
    project_store,
    prompts,
    push_guard,
    records,
    review_fanout,
    stage_gate,
    units_merge,
    worktrees,
)
from . import fallback as fallback_mod
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import protected as protected_mod
from . import roles as roles_mod
from . import workspace as ws
from .config import LoadedConfig
from .console import plain
from .execution import ExecOutcome
from .providers import (
    MODE_IMPLEMENT,
    Provider,
    RunResult,
    UnknownProviderError,
    get_provider,
    launch_problems,
)
from .providers.base import MISSING_EXIT, ModelResolutionError

#: The event stage each cast stage records (``pipeline.TABLE``).
EVENT_STAGES: Mapping[str, str] = pipeline.CAST_EVENTS


class StageRunError(RuntimeError):
    """A stage this module cannot run: a writing role, or a stage without seats."""


def _reading_role(stage: str, cast: Mapping[str, Any]) -> roles_mod.Role:
    """The reading role of ``stage`` in ``cast``, by the stages of its kind."""
    role = cast_mod.stages_of(cast).get(stage)
    if role is None:
        raise StageRunError("unknown stage %r" % stage)
    row = roles_mod.role(role)
    if row.writes:
        raise StageRunError("%s is a writing role: it runs only through the guarded runner" % role)
    return row


def run_seat(
    workspace: ws.Workspace,
    store: home_state.Store,
    stage: str,
    seat: Dict[str, Any],
    prompt: str,
    timeout: int = 1800,
    idle_timeout: Optional[float] = None,
    *,
    cast: Mapping[str, Any],
    cwd: Optional[str] = None,
) -> RunResult:
    """Run one reading seat of ``stage`` (``questions`` or ``design``) on ``prompt``.

    The prompt sent is the role's preamble, a blank line, then ``prompt``.
    The role is the stage's in ``cast``. The live marker is held around the run.
    ``cwd`` is where it runs; None is the workspace's root.
    """
    row = _reading_role(stage, cast)
    provider = get_provider(str(seat.get("provider")))
    text = prompts.with_preamble(row.name, prompt)
    with home_state.holding_live(store, stage, workspace.workflow, workspace.root, workspace.container):
        return provider.run(
            text,
            row.mode,
            cwd or workspace.root,
            seat.get("model"),
            timeout=timeout,
            options=seat.get("options") or None,
            idle_timeout=idle_timeout,
            role=row.name,
        )


class SeatRun(NamedTuple):
    """What :func:`run_seat_falling_back` made of a seat: the run the stage reads, and the ones before it."""

    #: The seat the last run was made on: the cast's, or a fallback of it.
    seat: Dict[str, Any]
    result: RunResult
    #: The last run's failure class; "" when the stage can read it.
    failure_class: str
    chain: fallback_mod.Chain
    #: Every run before the last, with the seat each was made on.
    earlier: Tuple[Tuple[Dict[str, Any], RunResult], ...] = ()


def missing_run(error: str) -> RunResult:
    """The result of a run that could not be started: its provider or its model is not there."""
    return RunResult(False, MISSING_EXIT, "", error, [], 0.0, invoked=False)


def run_seat_falling_back(
    workspace: ws.Workspace,
    store: home_state.Store,
    stage: str,
    seat: Dict[str, Any],
    prompt: str,
    timeout: int = 1800,
    idle_timeout: Optional[float] = None,
    *,
    cast: Dict[str, Any],
    allow: Sequence[str],
    unreadable: Callable[[RunResult], bool],
    rule: str,
    job: str = "",
    history: bool = False,
    cwd: Optional[str] = None,
) -> SeatRun:
    """:func:`run_seat` under the fallback policy (``fallback.py``): retried, reminded or handed over.

    ``unreadable`` tells an ok run whose reply the stage cannot read
    (``unparsed``); ``rule`` is the role's output rule the reminder repeats.
    Each switch is written to ``fallbacks.jsonl`` before the next run;
    ``history`` says the prompt carries the repository's history (``sent``).
    """
    chain = fallback_mod.Chain(seat, allow)
    text = prompt
    earlier: List[Tuple[Dict[str, Any], RunResult]] = []
    while True:
        current = chain.seat
        try:
            result = run_seat(
                workspace, store, stage, current, text, timeout, idle_timeout, cast=cast, cwd=cwd
            )
        except (ModelResolutionError, UnknownProviderError) as exc:
            result = missing_run(str(exc))
        found = fallback_mod.classify(str(current.get("provider")), result, unreadable)
        if execution_tree.interrupted():
            # It was ended, it did not fail: no run follows it.
            return SeatRun(current, result, found, chain, tuple(earlier))
        error = fallback_mod.error_of(result.stderr, result.stdout, result.exit_code)
        action = chain.ran(found, error, ran_on=result.ran)
        if action in (fallback_mod.DONE, fallback_mod.FAIL, fallback_mod.BLOCKED_DIRTY):
            return SeatRun(current, result, found, chain, tuple(earlier))
        earlier.append((current, result))
        text = prompt
        if action == fallback_mod.REMIND:
            text = fallback_mod.with_reminder(prompt, rule)
        elif action == fallback_mod.SWITCH:
            fallback_mod.record(
                workspace,
                cast,
                stage,
                chain.switches[-1],
                sent=fallback_mod.sent(prompt, scope=True, history=history),
                job=job,
            )


def reviewers_for(cast: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    """The reviewer dicts of a reviewing stage, one per cast seat, in run order."""
    _reading_role(stage, cast)
    if stage not in cast_mod.perspectives_of(cast):
        raise StageRunError("%s is not a reviewing stage" % stage)
    kind = cast_mod.kind_of(cast)
    found = [cast_mod.reviewer_of(stage, seat, kind) for seat in cast_mod.seats(cast, stage)]
    if not found:
        raise StageRunError("the cast has no seat for %s" % stage)
    return found


def run_reviewers(
    workspace: ws.Workspace,
    store: home_state.Store,
    stage: str,
    reviewers: Sequence[Dict[str, Any]],
    options: Optional[review_fanout.FanoutOptions] = None,
    *,
    cast: Mapping[str, Any],
) -> List[review_fanout.ReviewerRun]:
    """Run the reviewing stage's seats through ``review_fanout.run_reviews``.

    Each prompt opens with its seat role's preamble (``preamble_for``) and
    each run is launched as that role (``seat_role``); the live marker is
    held around the whole fan-out. ``workspace`` is the review's own scope
    (``design_review()`` for the design stage).
    """
    _reading_role(stage, cast)
    options = (options or review_fanout.FanoutOptions())._replace(
        preamble_for=lambda reviewer: prompts.preamble(str(reviewer.get("seat_role")))
    )
    with home_state.holding_live(store, stage, workspace.workflow, workspace.root, workspace.container):
        return review_fanout.run_reviews(list(reviewers), workspace, options)


def _charge(
    workspace: ws.Workspace, loaded: LoadedConfig, event_stage: str, usage: Dict[str, Any], label: str
) -> None:
    ledger_mod.book_of(workspace, loaded).record_usage(event_stage, usage, label)


def begin(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    stage: str,
    detail: Optional[Dict[str, Any]] = None,
    deadline: Optional[float] = None,
    *,
    cast: Mapping[str, Any],
) -> str:
    """Open the ledger's in-flight entry for a reading stage's run; the token :func:`finish` closes.

    Written before the run, so a run that outlives its process is seen as a
    stall, and so its measured time is charged to the runtime budget when it
    ends.
    """
    _reading_role(stage, cast)
    return ledger_mod.book_of(workspace, loaded).begin(EVENT_STAGES[stage], detail, deadline=deadline)


def _record(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    event_stage: str,
    status: str,
    fields: Dict[str, Any],
    token: Optional[str],
    charged: float,
    suspended: float,
) -> Dict[str, Any]:
    """The event, through the ledger's ``end`` when a :func:`begin` token is given, else appended."""
    if token is None:
        return workspace.record_event(event_stage, status, fields)
    return ledger_mod.book_of(workspace, loaded).end(
        token, status, fields, charged_seconds=charged, suspended_seconds=suspended
    )


def _run_fields(provider: Any, role: str, result: RunResult, cast: Mapping[str, Any]) -> Dict[str, Any]:
    """What the event of one reading run keeps of it, whether it is a stage's or a judge's."""
    fields: Dict[str, Any] = {
        "provider": provider,
        "model": result.resolved.display if result.resolved else "",
        "role": role,
        "duration_seconds": round(result.duration, 2),
        "invoked": result.invoked,
        "usage": result.usage.to_dict() if result.usage is not None else {},
        "cast_sha256": cast_mod.sha_of(cast),
    }
    if result.ran is not None:
        fields["ran"] = result.ran
    return fields


def finish(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    stage: str,
    seat: Dict[str, Any],
    result: RunResult,
    detail: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
    earlier: Sequence[Tuple[Dict[str, Any], RunResult]] = (),
    *,
    cast: Mapping[str, Any],
) -> Dict[str, Any]:
    """Record a reading seat's run: its cost in the ledger, then its event in the run log.

    The event is the stage's (:data:`EVENT_STAGES`), ``ok`` or
    ``failed``, with the provider, the model, the duration and whether a CLI
    started; ``detail`` adds the handler's own fields. With the ``token`` of
    :func:`begin` the in-flight entry is closed and the run's measured time,
    less its sleep, charged to the runtime budget. ``earlier`` are the runs a
    retry or a fallback made before this one (``SeatRun.earlier``): each is
    charged under its own provider, and its time with this one's. A run whose
    CLI never started is not charged. ``role`` is
    the stage's in ``cast``, whose sha the event keeps: the cast the stage
    loaded, whatever replaced it since. Returns the event.
    """
    row = _reading_role(stage, cast)
    event_stage = EVENT_STAGES[stage]
    for ran_seat, run in [*earlier, (seat, result)]:
        if run.invoked:  # a run whose CLI never started cost nothing, and is no run
            spent = run.usage.to_dict() if run.usage is not None else {}
            _charge(workspace, loaded, event_stage, spent, str(ran_seat.get("provider") or ""))
    fields = _run_fields(seat.get("provider"), row.name, result, cast)
    if not result.ok:
        fields["error"] = fallback_mod.error_of(result.stderr, result.stdout, result.exit_code)
    fields.update(detail or {})
    runs = [*(before for _seat, before in earlier), result]
    suspended = sum(float(run.suspended or 0.0) for run in runs)
    measured = sum(float(run.duration) for run in runs)
    return _record(
        workspace,
        loaded,
        event_stage,
        "ok" if result.ok else "failed",
        fields,
        token,
        max(measured - suspended, 0.0),
        suspended,
    )


class JudgeRun(NamedTuple):
    """What :func:`run_judge` made of the run: one of ``answer`` and ``error`` is set."""

    #: What ``read`` returned, or None.
    answer: Any
    #: Why there is no answer, or "".
    error: str
    #: The session the CLI reported, or "".
    session_id: str = ""
    #: The model as the CLI resolved it, or "".
    model: str = ""
    #: The usage the run reported; empty when it reported none.
    usage: Mapping[str, Any] = MappingProxyType({})


def run_judge(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    store: home_state.Store,
    seat: Mapping[str, Any],
    prompt: str,
    cwd: str,
    timeout: int,
    detail: Dict[str, Any],
    read: Callable[[str], Any],
    *,
    cast: Mapping[str, Any],
    role: str = cast_mod.JUDGE_ROLE,
    event: str = pipeline.JUDGE_EVENT,
) -> JudgeRun:
    """Run a judge once in ``cwd`` and record it: no retry, no other vendor.

    The casting judge, or the ``role`` named (the approver). ``read`` turns
    its reply into a NamedTuple, whose fields the event keeps, or raises
    ``ValueError``: a reply nobody can read is a failed run. The run is
    charged as a stage's is (:func:`finish`), under the ``event`` account.
    """
    row = roles_mod.role(role)
    name = str(seat.get("provider") or "")
    token = ledger_mod.book_of(workspace, loaded).begin(event, dict(detail, provider=name), timeout)
    marker = (event, workspace.workflow, workspace.root, workspace.container)
    try:
        with home_state.holding_live(store, *marker):
            result = get_provider(name).run(
                prompts.with_preamble(row.name, prompt),
                row.mode,
                cwd,
                seat.get("model"),
                timeout=timeout,
                options=seat.get("options") or None,
                role=row.name,
            )
    except (ModelResolutionError, UnknownProviderError) as exc:
        result = missing_run(str(exc))
    answer, error = None, ""
    if result.ok:
        try:
            answer = read(result.stdout or "")
        except ValueError as exc:
            error = str(exc)
    else:
        # A CLI's own words, printed later from the cast and the event.
        error = plain(fallback_mod.error_of(result.stderr, result.stdout, result.exit_code))
    usage = result.usage.to_dict() if result.usage is not None else {}
    if result.invoked:
        _charge(workspace, loaded, event, usage, name)
    fields = _run_fields(name, row.name, result, cast)
    model = fields["model"]
    fields.update(detail)
    fields.update(answer._asdict() if answer is not None else {"error": error})
    suspended = float(result.suspended or 0.0)
    charged = max(float(result.duration) - suspended, 0.0)
    status = "ok" if answer is not None else "failed"
    _record(workspace, loaded, event, status, fields, token, charged, suspended)
    return JudgeRun(answer, error, str(result.session_id or ""), model, usage)


def finish_reviews(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    stage: str,
    runs: Sequence[review_fanout.ReviewerRun],
    detail: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
    *,
    cast: Mapping[str, Any],
) -> Dict[str, Any]:
    """Record a reviewing stage's round: each run's cost, then one event with every entry.

    ``ok`` when at least one seat came back ``ok``; ``failed`` when every
    seat failed or was partial (the stage then exits 1). The entries carry
    ``invoked``, which ``round_state.reviewed_something`` reads. With the
    ``token`` of :func:`begin` the round is charged the sum of its runs'
    time, less their sleep -- the panel is what was delegated, not the wall
    clock of a parallel batch.
    """
    _reading_role(stage, cast)
    event_stage = EVENT_STAGES[stage]
    entries = [run.to_dict() for run in runs]
    for run, entry in zip(runs, entries, strict=True):
        # The runs a retry, a reminder or a fallback made first, each under its own provider.
        for before in run.earlier:
            if before.ran:
                _charge(
                    workspace,
                    loaded,
                    event_stage,
                    before.usage.to_dict(),
                    str(before.reviewer.get("provider") or ""),
                )
        # Its own start, not the chain's: a last fallback whose CLI is missing ran nothing.
        if run.ran:
            _charge(workspace, loaded, event_stage, entry["usage"], str(entry.get("provider") or ""))
    status = "ok" if any(run.status == "ok" for run in runs) else "failed"
    fields: Dict[str, Any] = {"reviewers": entries, "cast_sha256": cast_mod.sha_of(cast)}
    fields.update(detail or {})
    suspended = sum(run.suspended for run in runs)
    charged = sum(run.duration - run.suspended for run in runs)
    return _record(workspace, loaded, event_stage, status, fields, token, charged, suspended)


# --------------------------------------------------------------------------- guarded runs

#: The exit a scope stop gives, here as well as in ``stage_gate``.
EXIT_SCOPE_STOP = stage_gate.EXIT_SCOPE_STOP

#: What :func:`guarded` wraps: the three writing runs, and ``test``.
GUARDED_KINDS = changeset.RUN_KINDS

#: Where ``push_guard.RefState`` names a ``core.hooksPath`` in its files.
_HOOKS_LABEL = "core.hooksPath "


class GuardError(RuntimeError):
    """A guarded run refused before it ran: nothing was launched (exit 2)."""


class Guarded(NamedTuple):
    """What :func:`guarded` returns: the run's own value, and the stop it ended in, if any."""

    #: What the run returned.
    value: Any
    #: The scope stop recorded (``home_state.record_stop``'s entry), or None.
    stop: Optional[Dict[str, Any]]
    #: The paths the run changed, base tree to result tree; () after a stop,
    #: and always () for a unit, whose change set is its coordinator's to read.
    changed: Tuple[str, ...] = ()
    #: A unit only: the batch's stop flag another unit set before this one's
    #: compare, which it then never made. None otherwise.
    elsewhere: Optional[Dict[str, Any]] = None
    #: The base tree captured before the run (step 3).
    base_tree: str = ""
    #: The result tree written after it (step 5); "" after a stop, and for a unit.
    result_tree: str = ""
    #: A fix only: the modify and add entries outside the brief's allowed set,
    #: which the caller records and does not apply (``changeset.classify``).
    rejected: Tuple[changeset.Change, ...] = ()
    #: ``implement`` and ``fix`` only: the run left the tree as it found it
    #: (``fallback``'s ``tree_clean``) -- no stop, the result tree is the base
    #: tree, and the ignored-file manifest is unchanged. False whenever any
    #: part could not be told.
    clean: bool = False
    #: The branches other tasks moved meanwhile (``peers.compare``). Recorded
    #: already, but for a unit: its coordinator does that (``peers.report``).
    peer_refs: Tuple[peers.Move, ...] = ()


#: The guarded kinds whose run may be handed to another vendor, and so take the ignored-file manifest.
FALLBACK_KINDS = ("implement", "fix")


def ignored_manifest(
    cwd: str, excludes: Sequence[str], skip: Sequence[str] = ()
) -> Optional[Dict[str, Tuple[int, int]]]:
    """Every ignored untracked file of ``cwd`` with its ``(size, mtime_ns)``; None when it cannot be read.

    ``git ls-files --others --ignored --exclude-standard`` less the guard's
    ``excludes`` and the files ``skip`` names (the run's own job files):
    what a run may have written that no tree records. ``lstat`` only.
    """
    args = ["ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", "."]
    args.extend(":(exclude)%s" % exclude for exclude in excludes)
    code, text, _ = ws.git(args, cwd)
    if code != 0:
        return None
    skipped = {os.path.normcase(os.path.abspath(path)) for path in skip}
    found: Dict[str, Tuple[int, int]] = {}
    for relative in text.split("\0"):
        if not relative:
            continue
        path = os.path.join(cwd, *relative.split("/"))
        if os.path.normcase(os.path.abspath(path)) in skipped:
            continue
        try:
            entry = os.lstat(path)
        except FileNotFoundError:
            found[relative] = (-1, -1)
            continue
        except OSError:
            return None
        found[relative] = (entry.st_size, entry.st_mtime_ns)
    return found


class ResultCheck(NamedTuple):
    """What :func:`result_check` found."""

    #: ``(kind, detail)`` of the first stop, or None.
    hit: "Optional[tuple[str, Any]]"
    #: The change set; () after a stop.
    changed: Tuple[str, ...]
    #: The result tree; "" after a stop.
    tree: str
    #: A fix only: the entries outside its allowed set.
    rejected: Tuple[changeset.Change, ...] = ()
    #: A whole guarded run's only: the branches other tasks moved meanwhile.
    peer_refs: Tuple[peers.Move, ...] = ()


class _Before(NamedTuple):
    refs: push_guard.RefState
    tree: str
    excludes: Tuple[str, ...]
    hooks: Tuple[str, ...]
    protected: Dict[str, str]
    digest: str
    #: The protected paths the baseline was taken of, and the change set is checked against.
    paths: protected_mod.ProtectedSet
    #: The other tasks whose branches may move forward (``peers.eligible``).
    beside: Tuple[peers.Peer, ...] = ()


#: :func:`_entry` of a path that is not there.
ABSENT = "absent"


def _entry(path: str) -> Optional[str]:
    """One protected entry as a comparable string: its type, and a file's mode, size, mtime and sha256.

    None for a plain directory, which is walked rather than recorded. The
    mtime is there so a file touched without a change still reads as written.
    """
    try:
        own = os.lstat(path)
    except FileNotFoundError:
        return ABSENT
    except OSError as exc:
        return "unreadable: %s" % exc.strerror
    if ws.is_link(path):
        try:
            return "link %s" % os.readlink(path)
        except OSError as exc:
            return "link (unreadable: %s)" % exc.strerror
    if stat.S_ISDIR(own.st_mode):
        return None
    if not stat.S_ISREG(own.st_mode):
        return "special %06o" % own.st_mode
    return "%06o %d %d %s" % (own.st_mode, own.st_size, own.st_mtime_ns, home_state.file_sha256(path))


def _walk(
    top: str, label: str, skip: Sequence[str] = (), leave_out: Optional[Callable[[str], bool]] = None
) -> Dict[str, str]:
    """``label/<relative>`` -> :func:`_entry` for ``top`` and everything below it, links not followed.

    ``skip`` are absolute directories left out with all they hold;
    ``leave_out(path)`` says which files (or links) are left out. Nothing is
    said of a directory, wherever it is: a ``top`` that is not there reads as
    an empty one, so a CLI that makes an empty ``.claude`` has changed nothing.
    One that cannot be listed is recorded, since what it holds is not known.
    """
    own = _entry(top)
    if own == ABSENT:
        return {}
    if own is not None:
        if leave_out is not None and leave_out(top):
            return {}
        return {label: own}
    found: Dict[str, str] = {}
    skipped = {os.path.normcase(os.path.abspath(path)) for path in skip}

    def relative_of(path: str) -> str:
        return os.path.relpath(path, top).replace(os.sep, "/")

    def unlisted(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):  # one removed meanwhile holds nothing
            inside = relative_of(str(exc.filename or top))
            found[label if inside == "." else "%s/%s" % (label, inside)] = "unreadable: %s" % exc.strerror

    for parent, dirs, files in os.walk(top, onerror=unlisted):
        kept = []
        for name in sorted(dirs):
            path = os.path.join(parent, name)
            if os.path.normcase(os.path.abspath(path)) in skipped:
                continue
            if _entry(path) is not None:
                files.append(name)  # a link (or a junction) is recorded, never entered
                continue
            kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            path = os.path.join(parent, name)
            if leave_out is not None and leave_out(path):
                continue
            found["%s/%s" % (label, relative_of(path))] = _entry(path) or "directory"
    return found


def protected_baseline(
    workspace: ws.Workspace,
    cwd: str,
    hooks: Sequence[str],
    paths: protected_mod.ProtectedSet,
) -> Dict[str, str]:
    """The protected paths as they are now, by a walk of the filesystem.

    ``paths`` is the protected set (``protected.ProtectedSet``, built once by
    :func:`_capture` or the units coordinator with the configuration in
    force): the baseline before a run and the one after it are taken of that
    same object, which is why it is required. For the run's directory
    and the repository's top (once when they are one): every name at the top
    the set protects with all it holds (a ``.git`` directory is the ref
    check's) and each path of its ``walk_roots``; each ``core.hooksPath``
    directory in ``hooks``; and the workspace container. This workflow's
    directory -- and its place under the run's directory -- is never walked,
    even where the container is a protected name at the top: the workflow
    digest covers it, and the orchestrator writes the run's job files there
    while the run runs. Git's ignore
    rules play no part: an ignored file
    is protected as much as a tracked one, and a file dirty before the run
    is recorded as it is, so only a change during the run counts. This
    workflow's records head (``records.head_path``, under git's common
    directory), its lock and its temporary files are never walked: the
    foreground writes them while a run runs, and the chain check after the
    run is what finds a role's edit to the head. Other workflows' heads
    beside it are walked like any other protected file. Nor is a Project's
    ``project.json`` walked (``project_store.is_record_file``): commands in
    other worktrees write it while a run runs, and it is checked against the
    home each time it is read. Its ``project.md`` is walked.
    """
    found: Dict[str, str] = {}
    left_out = _left_out(workspace)
    tops: List[str] = []
    for top in (os.path.abspath(cwd), os.path.abspath(workspace.root)):
        if os.path.normcase(top) not in [os.path.normcase(t) for t in tops]:
            tops.append(top)
    own_dir = ws.inside_root(workspace.dir, workspace.root)
    for index, top in enumerate(tops):
        label = "cwd" if index == 0 else "root"
        # This workflow's directory -- and its place in a worktree -- is the
        # workflow digest's, never the protected walk's: the orchestrator
        # writes its job files there while the run runs.
        skip = [workspace.dir]
        if own_dir:
            skip.append(os.path.join(top, *own_dir.split("/")))
        try:
            names = sorted(os.listdir(top))
        except OSError as exc:
            found[label] = "unreadable: %s" % exc.strerror
            continue
        for name in names:
            path = os.path.join(top, name)
            if name.casefold() == ".git" and _entry(path) is None:
                continue
            if paths.top_name(name):
                found.update(_walk(path, "%s:%s" % (label, name), skip=skip, leave_out=left_out))
        for relative in paths.walk_roots():
            found.update(
                _walk(
                    os.path.join(top, *relative.split("/")),
                    "%s:%s" % (label, relative),
                    skip=skip,
                    leave_out=left_out,
                )
            )
    for index, directory in enumerate(hooks):
        found.update(_walk(directory, "hooks%d" % index, leave_out=left_out))
    found.update(_walk(workspace.container, "container", skip=[workspace.dir], leave_out=left_out))
    return found


def _left_out(workspace: ws.Workspace) -> Callable[[str], bool]:
    """Which files a walk leaves out: this workflow's head, when it has one, and the Projects' records.

    Each with what is written beside it for it.
    """
    try:
        head = records.head_path(workspace)
    except records.RecordsError:
        head = ""
    return lambda path: (
        (bool(head) and records.is_head_file(head, path))
        or project_store.is_record_file(workspace.container, path)
    )


def _own_job_files(
    workspace: ws.Workspace, batch: Optional[str], store: Optional[home_state.Store] = None, job: str = ""
) -> List[str]:
    """The files written while the run runs: those of ``job``, this process's own job, and of every
    job ``batch``'s record in the home names (``home_state.record_batch``: its units' ``jobs`` and
    its ``coordinator_job``).

    Decided by job id, from records no role can write -- never from a job
    file's content, which a role writing the workflow directory could forge.
    """
    directory = jobs_mod.jobs_dir(workspace)
    stems = {job} if job else set()
    if batch and store is not None:
        record = home_state.read_batch(store, batch) or {}
        stems.update(str(each) for each in record.get("jobs") or [] if isinstance(each, str) and each)
        coordinator = record.get("coordinator_job")
        if isinstance(coordinator, str) and coordinator:
            stems.add(coordinator)
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [os.path.join(directory, n) for n in names if any(n.startswith(s + ".") for s in stems)]


def workflow_digest(workspace: ws.Workspace, skip: Sequence[str] = ()) -> str:
    """sha256 over every file of the workflow directory -- ``state.json`` and ``execution/`` included.

    By content and type, not times. ``skip`` are absolute files left out:
    the files of the run's own job (and its batch's) and the test log,
    which are written while the run runs. The record files
    (``records.digest_skip``: ``next.json``, ``chain*.jsonl``,
    ``interventions.jsonl``...) are always left out: the foreground writes
    them while a run runs (``intervene``, ``jobs cancel``, ``jobs wait``), and
    the chain guards them instead (:func:`guarded`'s check after the run).
    """
    skipped = {os.path.normcase(os.path.abspath(path)) for path in [*skip, *records.digest_skip(workspace)]}
    entries = _walk(workspace.dir, "workflow")
    digest = hashlib.sha256()
    for label in sorted(entries):
        relative = label.partition("/")[2]
        path = os.path.join(workspace.dir, *relative.split("/")) if relative else workspace.dir
        if os.path.normcase(os.path.abspath(path)) in skipped:
            continue
        state = entries[label]
        if state[:1].isdigit():  # a regular file: its mode and content
            state = "%s %s" % (state.split(" ")[0], state.rsplit(" ", 1)[-1])
        digest.update(("%s\0%s\n" % (label, state)).encode("utf-8", errors="surrogateescape"))
    return digest.hexdigest()


def _hooks_of(refs: push_guard.RefState) -> Tuple[str, ...]:
    return tuple(
        label[len(_HOOKS_LABEL) :]
        for label, value in refs.files.items()
        if label.startswith(_HOOKS_LABEL) and value == "configured"
    )


def _survivors(value: Any) -> List[str]:
    """What outlived the run, from its ``RunResult`` or ``ExecOutcome`` (or a list of them)."""
    items = value if isinstance(value, (list, tuple)) else [value]
    found: List[str] = []
    for item in items:
        if not isinstance(item, (RunResult, ExecOutcome)):
            continue
        if item.lingering:
            found.append("something the run started still held its output after it exited")
        if item.left_behind:
            found.append("a process of the run's group was still running after it exited")
    return found


def run_excludes(workspace: ws.Workspace, links: Sequence[str]) -> Tuple[str, ...]:
    """What a guarded run's tree leaves out: the workspace container and the run's ``links``."""
    return tuple(worktrees.excludes(workspace, links))


def run_tree(workspace: ws.Workspace, cwd: str, links: Sequence[str]) -> ws.WrittenTree:
    """The tree of ``cwd`` as the guard takes it (:func:`run_excludes`); ``tree`` "" when unreadable.

    Whatever else takes a tree inside a guarded window (the conflicts
    reminder) uses this, so it and the guard agree on what the tree is.
    """
    return ws.write_tree_or_error(cwd, run_excludes(workspace, links))


def _capture(
    workspace: ws.Workspace,
    cwd: str,
    links: Sequence[str],
    skip: Sequence[str],
    loaded: LoadedConfig,
) -> _Before:
    """Step 3: the refs, the base tree, the protected baseline, the workflow digest.

    The protected set is built here, once, with ``loaded``'s instruction and
    project-config files; the check after the run reads the same object.
    """
    refs = push_guard.RefState.capture(cwd)
    if refs.error:
        raise GuardError("the run's directory cannot be guarded: %s" % refs.error)
    excludes = run_excludes(workspace, links)
    written = ws.write_tree_or_error(cwd, excludes)
    if not written.tree:
        raise GuardError("the working tree could not be recorded before the run: %s" % written.error)
    hooks = _hooks_of(refs)
    paths = protected_mod.ProtectedSet.build(workspace, loaded, hooks)
    protected = protected_baseline(workspace, cwd, hooks, paths)
    return _Before(refs, written.tree, excludes, hooks, protected, workflow_digest(workspace, skip), paths)


class _Sets(NamedTuple):
    """The sets a guarded run's change set is checked against (``changeset.classify``)."""

    kind: str
    allowed: Optional[changeset.PathSet] = None
    approved: Optional[changeset.PathSet] = None


def _differences(before: Mapping[str, str], after: Mapping[str, str]) -> List[str]:
    return [label for label in sorted(set(before) | set(after)) if before.get(label) != after.get(label)]


def _check(
    workspace: ws.Workspace,
    cwd: str,
    before: _Before,
    value: Any,
    links: Sequence[str],
    skip: Sequence[str],
    sets: _Sets,
) -> ResultCheck:
    """Step 5: the first hit as ``(kind, detail)``, or None, the change set and the result tree.

    The checks that need no git come first, so a run that wrote where it must
    not is stopped before git reads the repository it wrote to; each git
    check runs only when every check before it passed.
    """
    hit = _check_without_git(workspace, cwd, before, value, skip)
    if hit is not None:
        return ResultCheck(hit, (), "")
    moved, peer_refs = peers.compare(before.refs, push_guard.RefState.capture(cwd), before.beside)
    if moved:
        return ResultCheck(("ref", list(moved)), (), "")
    checked = result_check(
        workspace,
        cwd,
        before.tree,
        before.excludes,
        links,
        kind=sets.kind,
        allowed=sets.allowed,
        approved=sets.approved,
        paths=before.paths,
    )
    return checked._replace(peer_refs=peer_refs)


def _check_without_git(
    workspace: ws.Workspace, cwd: str, before: _Before, value: Any, skip: Sequence[str]
) -> "Optional[tuple[str, Any]]":
    """Step 5's checks that need no git, in order: survivors, the workflow digest, the protected paths."""
    survivors = _survivors(value)
    if survivors:
        return ("survivor", survivors)
    if workflow_digest(workspace, skip) != before.digest:
        return ("workflow", "the workflow directory changed during the run")
    changed = _differences(before.protected, protected_baseline(workspace, cwd, before.hooks, before.paths))
    if changed:
        return ("protected", changed)
    return None


def result_check(
    workspace: ws.Workspace,
    cwd: str,
    base_tree: str,
    excludes: Sequence[str],
    links: Sequence[str],
    *,
    paths: protected_mod.ProtectedSet,
    kind: str = "implement",
    allowed: Optional[changeset.PathSet] = None,
    approved: Optional[changeset.PathSet] = None,
) -> ResultCheck:
    """The result tree of ``cwd`` against ``base_tree``, classified by ``changeset.classify``.

    Returns the hit, or None, the change set, the result tree and, for a fix,
    the entries outside ``allowed`` it leaves out. ``kind`` is the run kind;
    ``allowed`` the fix brief's set, ``approved`` the approval's (``implement``
    and ``unit``); ``paths`` the protected set the baseline was taken of
    (required: never a weaker one built here). The guarded run's own last step,
    and what ``implement``'s coordinator runs for each unit once every unit has
    ended: a unit worker writes no tree after its run.
    """
    written = ws.write_tree_or_error(cwd, excludes)
    if not written.tree:
        return ResultCheck(
            ("unreadable", "the working tree could not be recorded after the run: %s" % written.error), (), ""
        )
    found = changeset.classify(
        workspace.root, cwd, base_tree, written.tree, excludes, links, paths, kind, allowed, approved
    )
    if found.hit is not None:
        return ResultCheck(found.hit, (), "")
    return ResultCheck(None, found.changed, written.tree, found.rejected)


def record_scope_stop(
    workspace: ws.Workspace,
    store: home_state.Store,
    kind: str,
    detail: Any,
    batch: Optional[str] = None,
    stage: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a scope stop everywhere it is read, and stop the batch; makes no git call.

    The 2.0 home's ``stop.json`` first (a run can write ``state.json``, not
    the home), then the records' ``scope-stop`` (``interventions
    .record_scope_stop``, once for each stop; ``stage`` is
    its stage), then ``state["scope_stop"]`` -- left as it is when the run
    made ``state.json`` unreadable, which the home's record outlasts -- then,
    for a batch, its stop flag under its lock and a signal to each of its
    other jobs (``jobs.cancel``: no worktree is removed, nothing is merged).
    """
    entry = home_state.record_stop(store, kind, workspace.workflow, detail)
    at = home_state.recorded_at(entry, workspace.workflow, kind, detail)
    # The records' ``scope-stop``, next to the home's record (and to the
    # segment rotation of a broken chain, which the check just made); one per
    # stop, whichever process of a batch records it first.
    try:
        interventions.record_scope_stop(workspace, kind, detail, at, stage)
    except records.RecordsError as exc:
        with contextlib.suppress(Exception):
            sys.stderr.write("dev-orchestra: the scope-stop record was not written: %s\n" % exc)
    recorded = {"kind": kind, "detail": detail, "at": at, "pid": os.getpid()}
    with contextlib.suppress(OSError), ws.file_lock(workspace.state_path):
        data = ws.read_json(workspace.state_path, None)
        if isinstance(data, dict) or not os.path.lexists(workspace.state_path):
            state = data if isinstance(data, dict) else workspace.read_state()
            state.setdefault("scope_stop", recorded)
            workspace.write_state(state)
    if batch:
        home_state.set_batch_stop(store, batch, kind, detail)
        cancel_batch(workspace, store, batch)
    return entry


def cancel_batch(workspace: ws.Workspace, store: home_state.Store, batch: str) -> List[str]:
    """Signal every other unfinished job of ``batch`` to stop; the ids signalled.

    The batch's jobs are the ids its coordinator recorded in the 2.0 home
    (``home_state.record_batch``), where no role can write: a job file in the
    workflow directory never names itself a member of the batch. Its
    ``jobs`` are the units' alone (the coordinator's is ``coordinator_job``),
    so which to signal is never read from a job file's ``stage_run``.
    """
    record = home_state.read_batch(store, batch) or {}
    listed = record.get("jobs")
    coordinator = record.get("coordinator_job")
    me = os.getpid()
    cancelled: List[str] = []
    for job_id in [str(j) for j in listed] if isinstance(listed, list) else []:
        if job_id == coordinator:
            continue
        job = jobs_mod.read_job(workspace, job_id)
        if not isinstance(job, dict) or job.get("pid") == me or job.get("status") in jobs_mod.FINISHED:
            continue
        with contextlib.suppress(Exception):  # one job that cannot be signalled leaves the others to try
            jobs_mod.cancel(workspace, job_id)
            cancelled.append(job_id)
    return cancelled


def guarded(
    workspace: ws.Workspace,
    store: home_state.Store,
    kind: str,
    cwd: str,
    run: Callable[[], Any],
    *,
    stage: str,
    loaded: LoadedConfig,
    batch: Optional[str] = None,
    links: Sequence[str] = (),
    provider: Optional[Provider] = None,
    role: Optional[str] = None,
    options: Optional[Dict[str, Any]] = None,
    skip: Sequence[str] = (),
    job: str = "",
    allowed: Optional[changeset.PathSet] = None,
    approved: Optional[changeset.PathSet] = None,
) -> Guarded:
    """Run ``run()`` in ``cwd`` under the steps of the module docstring; its value and any stop.

    ``kind`` is one of :data:`GUARDED_KINDS`; a writing kind names the
    ``provider`` and ``role`` it launches (and the seat's ``options``), which
    ``launch_problems`` is asked about against ``cwd`` first. ``stage`` is
    the live marker's. ``links`` are the names ``worktrees.create`` linked
    into ``cwd``, ``skip`` files of the workflow directory the caller writes
    while the run runs (the test log), ``job`` the id of the detached job
    this process runs ("" in the foreground), whose files are written while
    the run runs. ``loaded`` (required, for every kind ``test`` included)
    adds the instruction files and the project config in force to the
    protected paths; ``allowed`` (a fix) and
    ``approved`` (``implement``) are the sets ``changeset.classify`` checks
    the change set against. ``GuardError`` when the run is
    refused before it starts; after a stop the caller makes no git call and
    exits :data:`EXIT_SCOPE_STOP`.

    A ``unit`` names its ``batch``, and after its run uses git for one thing at
    most: its own ref compare, under the batch's lock and only while no other
    unit has set the batch's stop flag. When nothing but other tasks' branches
    changed, the compare also asks git once per branch that moved
    (``peers.compare``), and captures the refs once more when a reflog of one
    grew with its ref unmoved. A unit that finds the flag set makes none, and
    returns it as ``elsewhere``; one whose refs moved sets the flag before it
    lets the lock go. Its result tree, the deny-list and the links are its
    coordinator's to check, once every unit has ended.

    Beside a Project's other tasks (``peers``): a run in the main checkout is
    refused while one works below a directory it watches, or elsewhere inside
    the checkout where git does not ignore it, and a commit of theirs on their
    own branch is reported, not a stop.
    """
    if kind not in GUARDED_KINDS:
        raise ValueError("unknown guarded kind %r" % kind)
    if kind == "unit" and not batch:
        raise ValueError("a unit runs in a batch")
    if kind != "test":
        if provider is None or role is None:
            raise ValueError("a writing run names its provider and role")
        problems = launch_problems(provider, role, MODE_IMPLEMENT, cwd, options)
        if problems:
            raise GuardError("; ".join(problems))
    with home_state.holding_live(store, stage, workspace.workflow, workspace.root, workspace.container):
        # Asked with the marker held: a task registered after this sees the run
        # (``project_start.claim`` asks once its registration is written).
        problem = peers.main_run_problem(store, workspace)
        if problem:
            raise GuardError(problem)
        own = [*_own_job_files(workspace, batch, store, job), *skip]
        existed = set(_job_dir_names(workspace))
        before = _capture(workspace, cwd, links, own, loaded)
        before = before._replace(beside=peers.eligible(store, workspace.root, before.refs))
        manifest = ignored_manifest(cwd, before.excludes, own) if kind in FALLBACK_KINDS else None
        mark = records.chain_mark(workspace)
        value = run()
        # First, and with no git: the records, which the workflow digest leaves out.
        broken = chain_hit(workspace, mark)
        if broken is not None:
            entry = record_scope_stop(workspace, store, broken[0], broken[1], batch, stage)
            return Guarded(value, entry, base_tree=before.tree)
        # A batch's other jobs are started, claimed and finished while this one
        # runs: the files of theirs that were not there before are theirs, not a change.
        late = [p for p in _own_job_files(workspace, batch, store, job) if os.path.basename(p) not in existed]
        own = [*own, *late]
        if kind == "unit":
            hit, elsewhere, peer_refs = _check_unit(workspace, store, str(batch), cwd, before, value, own)
            if elsewhere is not None:
                return Guarded(value, None, elsewhere=elsewhere, base_tree=before.tree)
            if hit is None:
                return Guarded(value, None, base_tree=before.tree, peer_refs=peer_refs)
        else:
            sets = _Sets(kind, allowed, approved)
            checked = _check(workspace, cwd, before, value, links, own, sets)
            hit = checked.hit
            clean = (
                hit is None
                and manifest is not None
                and checked.tree == before.tree
                and ignored_manifest(cwd, before.excludes, own) == manifest
            )
            # What the ref check let pass is said even when a later check stops the run.
            peers.report(workspace, checked.peer_refs)
            if hit is None:
                return Guarded(
                    value,
                    None,
                    changed=checked.changed,
                    base_tree=before.tree,
                    result_tree=checked.tree,
                    rejected=checked.rejected,
                    clean=clean,
                    peer_refs=checked.peer_refs,
                )
        entry = record_scope_stop(workspace, store, hit[0], hit[1], batch, stage)
    return Guarded(value, entry, base_tree=before.tree)


def chain_hit(workspace: ws.Workspace, mark: Optional[records.Mark]) -> "Optional[tuple[str, Any]]":
    """The records after a guarded run, under their lock and with no git: a ``protected`` hit, or None.

    ``mark`` is the journal's last node as the run's capture noted it
    (``records.chain_mark``). A record file, ``next.json`` or the head that
    does not match the journal, or a journal that lost that node, is a scope
    stop of kind ``protected`` with ``{chain: "broken", files}``; the segment
    has been rotated by then (``records.chain_check``), so the next verify
    records nothing more. A records lock still held past its wait is a stop
    too: the records could not be checked. Without a usable head (no git
    directory for it) there is nothing to check.
    """
    try:
        found = records.chain_check(workspace, mark)
    except records.RecordsBusy as exc:
        return ("protected", {"chain": "unverified", "reason": str(exc)})
    except records.RecordsError:
        return None
    return None if found is None else ("protected", found)


def _job_dir_names(workspace: ws.Workspace) -> List[str]:
    try:
        return os.listdir(jobs_mod.jobs_dir(workspace))
    except OSError:
        return []


def _check_unit(
    workspace: ws.Workspace,
    store: home_state.Store,
    batch: str,
    cwd: str,
    before: _Before,
    value: Any,
    skip: Sequence[str],
) -> "tuple[Optional[tuple[str, Any]], Optional[Dict[str, Any]], Tuple[peers.Move, ...]]":
    """A unit's step 5: the checks without git, then its compare under the batch lock.

    Returns ``(hit, elsewhere, peer_refs)``: the first hit, or the flag another
    unit set first (and then no compare was made), and what other tasks moved.
    """
    hit = _check_without_git(workspace, cwd, before, value, skip)
    if hit is not None:
        return hit, None, ()
    with home_state.batch_lock(store, batch) as directory:
        flag = home_state.batch_stopped(store, batch)
        if flag is not None:
            return None, flag, ()
        after = push_guard.RefState.capture(cwd)
        moved, peer_refs = peers.compare(before.refs, after, before.beside)
        if moved:
            home_state.set_batch_stop_held(directory, batch, "ref", list(moved))
            return ("ref", list(moved)), None, ()
    return None, None, peer_refs


class UnitPlace(NamedTuple):
    """Where a unit of a batch runs, as its coordinator took it before any unit started."""

    name: str
    cwd: str
    #: The tree the unit started from (``units_run.claim``'s record).
    base_tree: str
    #: The names ``worktrees.create`` linked into its worktree.
    links: Tuple[str, ...]
    #: :func:`protected_baseline` of ``cwd``, before the batch started.
    protected: Dict[str, str]
    #: The protected set that baseline was taken of.
    paths: protected_mod.ProtectedSet
    #: The tree its changes are checked against, when that is not ``base_tree``
    #: (``units_run.claim``'s record); "" when it is.
    check_tree: str = ""
    #: What cleared stops showed of the changes before ``check_tree``; None when those were checked.
    seen: Optional[Tuple[str, ...]] = None


def unit_place(
    workspace: ws.Workspace,
    name: str,
    cwd: str,
    base_tree: str,
    links: Sequence[str],
    hooks: Sequence[str],
    paths: protected_mod.ProtectedSet,
    check_tree: str = "",
    seen: Optional[Sequence[str]] = None,
) -> UnitPlace:
    """A unit's place, with its protected baseline taken now (before its worker starts).

    ``paths`` is the batch's protected set, built once by the coordinator
    (``protected.ProtectedSet.build`` with the configuration in force).
    """
    baseline = protected_baseline(workspace, cwd, hooks, paths)
    shown = None if seen is None else tuple(seen)
    return UnitPlace(name, cwd, base_tree, tuple(links), baseline, paths, check_tree, shown)


class BatchMark(NamedTuple):
    """The workflow directory and the records, as they were before a batch's first worker started."""

    digest: str
    chain: Optional[records.Mark]


def batch_mark(workspace: ws.Workspace, store: home_state.Store, batch: str) -> BatchMark:
    return BatchMark(
        workflow_digest(workspace, _own_job_files(workspace, batch, store)), records.chain_mark(workspace)
    )


def batch_hit(
    workspace: ws.Workspace, store: home_state.Store, batch: str, before: BatchMark
) -> "Optional[tuple[str, Any]]":
    """What a worker that left no outcome did not check itself, with no git: the records and the workflow."""
    broken = chain_hit(workspace, before.chain)
    if broken is not None:
        return broken
    if workflow_digest(workspace, _own_job_files(workspace, batch, store)) != before.digest:
        return ("workflow", "the workflow directory changed during the run")
    return None


def repository_hooks(cwd: str, refs: Optional[push_guard.RefState] = None) -> Tuple[str, ...]:
    """The ``core.hooksPath`` directories configured for the repository of ``cwd`` (``refs``, if captured)."""
    return _hooks_of(refs if refs is not None else push_guard.RefState.capture(cwd))


def check_refs(
    workspace: ws.Workspace,
    store: home_state.Store,
    batch: str,
    before: push_guard.RefState,
    beside: Sequence[peers.Peer],
) -> Optional[Dict[str, Any]]:
    """The stop recorded when the refs or git's files moved since ``before``, or None.

    For a batch one of whose workers left no outcome: it was ended, and made no compare.
    The branches of ``beside`` (``peers.eligible``, asked before the batch) may
    move forward, as in :func:`_check_unit`.
    """
    after = push_guard.RefState.capture(workspace.root)
    moved, _moves = peers.compare(before, after, beside)
    if not moved:
        return None
    return record_scope_stop(workspace, store, "ref", list(moved), batch)


def _tagged(name: str, detail: Any) -> Any:
    if isinstance(detail, list):
        return ["%s: %s" % (name, item) for item in detail]
    return "%s: %s" % (name, detail)


def _untagged(name: str, lines: Sequence[str]) -> List[str]:
    """:func:`_tagged`'s ``lines`` of the unit ``name`` without its tag; any other line is kept as it is."""
    return [line.removeprefix(name + ": ") for line in lines]


def check_units(
    workspace: ws.Workspace,
    store: home_state.Store,
    batch: str,
    places: Sequence[UnitPlace],
    hooks: Sequence[str],
    approved: Optional[changeset.PathSet] = None,
) -> "tuple[Optional[Dict[str, Any]], Dict[str, tuple[Tuple[str, ...], str]]]":
    """The coordinator's check of a batch whose every unit has ended.

    Under the batch's lock, and only while its stop flag is clear: each
    unit's protected paths against the baseline taken before the batch (no
    git, so first, for every unit), then each one's result tree, classified
    by ``changeset.classify`` against the protected paths and ``approved``
    (the approval's set), from the place's ``check_tree`` when it has one.
    Returns the stop recorded -- or the one already flagged -- and nothing
    else; or None and each unit's change set (from its ``base_tree``) and
    result tree. After a stop no git call is made.
    """
    with home_state.batch_lock(store, batch) as directory:
        flag = home_state.batch_stopped(store, batch)
        if flag is not None:
            return flag, {}
        hit, results = _first_hit(workspace, places, hooks, approved)
        if hit is not None:
            home_state.set_batch_stop_held(directory, batch, hit[0], hit[1])
    if hit is not None:
        return record_scope_stop(workspace, store, hit[0], hit[1]), {}
    return None, results


def _first_hit(
    workspace: ws.Workspace,
    places: Sequence[UnitPlace],
    hooks: Sequence[str],
    approved: Optional[changeset.PathSet],
) -> "tuple[Optional[tuple[str, Any]], Dict[str, tuple[Tuple[str, ...], str]]]":
    """:func:`check_units`'s checks, in order: the first hit, or None and each unit's results."""
    for place in places:
        now = protected_baseline(workspace, place.cwd, hooks, place.paths)
        changed = _differences(place.protected, now)
        if changed:
            return ("protected", _tagged(place.name, changed)), {}
    results: Dict[str, "tuple[Tuple[str, ...], str]"] = {}
    for place in places:
        excludes = worktrees.excludes(workspace, list(place.links))
        found = result_check(
            workspace,
            place.cwd,
            place.check_tree or place.base_tree,
            excludes,
            place.links,
            kind="unit",
            approved=approved,
            paths=place.paths,
        )
        if found.hit is not None:
            return (found.hit[0], _tagged(place.name, found.hit[1])), {}
        changed_paths = found.changed
        if place.check_tree and place.seen is not None:
            left = changeset.classify(
                workspace.root,
                place.cwd,
                place.base_tree,
                place.check_tree,
                excludes,
                place.links,
                place.paths,
                "unit",
                approved=approved,
                shown=_untagged(place.name, place.seen),
            )
            if left.hit is not None:
                return (left.hit[0], _tagged(place.name, left.hit[1])), {}
        if place.check_tree:
            # What an earlier run left is part of the unit's change all the same.
            try:
                changed_paths = tuple(
                    units_merge.changed_paths(place.cwd, place.base_tree, found.tree, excludes)
                )
            except units_merge.MergeError as exc:
                return ("unreadable", _tagged(place.name, str(exc))), {}
        results[place.name] = (changed_paths, found.tree)
    return None, results


def run_summary(seat: Dict[str, Any], result: Optional[RunResult]) -> Dict[str, Any]:
    """What a writing run's event and charge are made of, as plain JSON.

    A unit worker writes it into its outcome in the home, since it may not
    write the workflow directory; its coordinator charges it from there
    (:func:`charge_writing`) once the batch has passed its checks.
    """
    usage = result.usage.to_dict() if result is not None and result.usage is not None else {}
    summary: Dict[str, Any] = {
        "provider": seat.get("provider"),
        "model": result.resolved.display if result is not None and result.resolved else "",
        "duration_seconds": round(result.duration, 2) if result is not None else 0.0,
        "suspended_seconds": float(result.suspended or 0.0) if result is not None else 0.0,
        "invoked": bool(result.invoked) if result is not None else False,
        "usage": usage,
    }
    if result is not None and result.ran is not None:
        summary["ran"] = result.ran
    if result is not None and not result.ok:
        summary["error"] = fallback_mod.error_of(result.stderr, result.stdout, result.exit_code)
    return summary


def charge_writing(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    event_stage: str,
    summary: Dict[str, Any],
    status: str,
    fields: Dict[str, Any],
    *,
    cast: Mapping[str, Any],
) -> Dict[str, Any]:
    """Record a writing run whose guard has ended: its cost, its runtime, then its event.

    ``summary`` is :func:`run_summary`'s, ``cast`` the one the stage loaded
    (the event keeps its sha, as :func:`finish`'s). Written only now, after
    :func:`guarded` returned: the ledger lives in ``state.json``, which the
    CLI does not write while a guarded run runs. A run a scope stop ended is
    charged too, as a failed one; no git call is made here.
    The in-flight entry is opened and closed here at once, so the run's
    measured time, less its sleep, is charged as any run's is.
    """
    book = ledger_mod.book_of(workspace, loaded)
    usage = summary.get("usage") if isinstance(summary.get("usage"), dict) else {}
    if summary.get("invoked"):
        book.record_usage(event_stage, dict(usage or {}), str(summary.get("provider") or ""))
    detail = {key: value for key, value in summary.items() if key != "suspended_seconds"}
    detail["cast_sha256"] = cast_mod.sha_of(cast)
    detail.update(fields)
    suspended = float(summary.get("suspended_seconds") or 0.0)
    charged = max(float(summary.get("duration_seconds") or 0.0) - suspended, 0.0)
    token = book.begin(event_stage, {"provider": summary.get("provider")})
    return book.end(token, status, detail, charged_seconds=charged, suspended_seconds=suspended)
