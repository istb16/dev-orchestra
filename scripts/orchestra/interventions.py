"""Which commands count as a manual intervention, found as each command runs (T3 plan, sections 3-5).

Why. The Epic measures manual interventions per accepted task (design 7.3).
Asking the conductor to report them would count only what it noticed, so
each kind is detected where it happens:

* ``observe`` (before a command's cast is loaded): the records lock is
  taken, the records verified (``records.Held.verify``) and what it found --
  ``artifact-edit``, a broken chain -- committed; ``next.json``'s ``seq`` is
  noted, the lock released, and the command classified in memory against
  ``next.json``'s ``allowed[]``.
* ``conclude(code)`` (after the handler): the lock again; if ``next.json``
  moved meanwhile the command is classified again against it; its kinds
  (``off-path-command``, ``manual-rerun``) and the new ``next.json``
  (``next_steps.propose``) are written. Exit 2 writes neither, so a refused
  command leaves ``next.json`` byte-identical. Once the lock is released, a
  Project's task has its cost and branch refreshed (``project_cost.refresh``).
* The recorders the other call sites use: ``note_wait_out`` (``jobs wait``
  exit 4), ``record_scope_stop`` (``stage_runner.record_scope_stop``),
  ``cast_override`` (``force``, ``required-removed``; T6 calls it),
  ``intervene`` (``outside-cli``, the self-report), and
  ``record_approval`` (``approvals.jsonl``, the mirror of the human gates).

No lock is held while a handler runs, and no function here that holds the
lock calls another that takes it.

The interface T3 PR 1, part B wires:

``invocation(command, given, option_strings) -> Invocation``
    the command and its key arguments, ``detached`` from ``--detach``.
``observe(ctx, invocation) -> Observation``
    ``records.RecordsBusy`` (exit 2) when the lock is held.
``conclude(ctx, code, *, view=None, job=None, worker=False, invocation=None,
issued_by=None, fallback=None) -> Optional[dict]``
    the ``next.json`` written, or None.
``note_wait_out(ctx, job, timeout)``, ``record_scope_stop(ctx, stop_kind,
detail, stop_at, stage=None)``, ``cast_override(ctx, stage, before, after,
reason, removed_required, forced)``, ``intervene(ctx, sub_kind, reason)``,
``record_approval(ctx, gate, text, ...)``.

``ctx`` is a ``stage_context.Context`` (or anything with a ``workspace``,
and a ``store`` for the approvals' pins); this module does not import it.

How the commands use it (T3 PR 1, part B): ``commands.dispatch`` names the
command (``begin``); ``stage_context.cast_and_checked`` -- or a handler that
never reaches it -- observes it (``observe_pending``); a refusal of the cast
or the gate lets the observation go (``discard``: no kinds, no
``next.json``); the detach helpers say what ``jobs.start`` did
(``note_detached``), so ``dispatch`` concludes a started job with ``exit:
null`` and writes nothing for one that never started.
"""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple, Union

from . import home_state, next_steps, project_file, records, stop_kinds
from . import jobs as jobs_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .console import err

SCHEMA = 1

# The command classes of section 3.
GENESIS = "genesis"
READ_ONLY = "read-only"
WAIT = "wait"
MUTATING = "mutating"
GATE = "gate"
SELF_REPORT = "self-report"
OUTSIDE = "outside"
OVERRIDE = "override"
#: ``drive`` (T4): never observed or concluded, so it writes no record and no
#: ``next.json``; each step it runs is the ``--detach`` foreground the host's own would be.
DRIVER = "driver"

#: Every command, by class (section 3). A command not listed is unclassified.
CLASSES: Dict[str, str] = {
    "start": GENESIS,
    "status": READ_ONLY,
    "questions show": READ_ONLY,
    "jobs list": READ_ONLY,
    "jobs show": READ_ONLY,
    "report metrics": READ_ONLY,
    "doctor": READ_ONLY,
    "drive status": READ_ONLY,
    "drive": DRIVER,
    "jobs wait": WAIT,
    "questions ask": MUTATING,
    "questions record": MUTATING,
    "design": MUTATING,
    "design review": MUTATING,
    "design delegate": MUTATING,
    "implement": MUTATING,
    "test": MUTATING,
    "review": MUTATING,
    "fix": MUTATING,
    "triage --design": MUTATING,
    "triage": MUTATING,
    "jobs cancel": MUTATING,
    "questions answer": GATE,
    "design approve": GATE,
    "triage --confirm": GATE,
    "accept": GATE,
    "stop clear": GATE,
    "intervene": SELF_REPORT,
    "hooks install": OUTSIDE,
    "hooks uninstall": OUTSIDE,
    "hooks status": OUTSIDE,
    # Added now for the tiers that bring them: never off-path.
    "cast set": OVERRIDE,
    # A setting belongs to no workflow: neither is observed, and ``next.json`` stays as it is.
    "config show": READ_ONLY,
    "config set": OVERRIDE,
    # T5: a range and a release sweep make workflows of their own.
    "review range": GENESIS,
    "release sweep": GENESIS,
    "release check": READ_ONLY,
    "release fix-check": MUTATING,
    "release defer": GATE,
    # T7: these change a Project and no workflow. ``task accept`` is the gate of a task's own workflow.
    "project save": OUTSIDE,
    "project show": READ_ONLY,
    "task confirm": OUTSIDE,
    "task accept": GATE,
    "task update": OUTSIDE,
    "task reject": OUTSIDE,
}

#: The key arguments of each command: the only ones matching and re-runs compare.
KEY_ARGS: Dict[str, Tuple[str, ...]] = {
    "implement": ("unit", "continue"),
    "triage --design": ("ids",),
    "triage": ("ids",),
    "jobs cancel": ("job_id",),
    "questions answer": ("ids",),
    "cast set": ("stage",),
    "release fix-check": ("ids",),
    "release defer": ("ids",),
}

#: The classes that write ``next.json`` at ``conclude``. An override changes who runs, not what runs
#: next: the step proposed before it still is, unless it says otherwise (:func:`note_step_moved`).
WRITES_NEXT = (GENESIS, MUTATING, GATE)

# The kinds of design 7.3.
OFF_PATH = "off-path-command"
MANUAL_RERUN = "manual-rerun"
ARTIFACT_EDIT = records.ARTIFACT_EDIT
SCOPE_STOP = "scope-stop"
WAIT_LOOP = "wait-loop"
FORCE = "force"
REQUIRED_REMOVED = "required-removed"
OUTSIDE_CLI = "outside-cli"
KINDS = (OFF_PATH, ARTIFACT_EDIT, FORCE, MANUAL_RERUN, WAIT_LOOP, REQUIRED_REMOVED, SCOPE_STOP, OUTSIDE_CLI)

#: ``intervene --kind``.
SUB_KINDS = ("hand-git", "hand-worktree", "hand-edit-code", "other")

#: The human gates ``approvals.jsonl`` mirrors, and the ``state.json`` record each one's pin is of.
GATE_RECORDS: Dict[str, Optional[str]] = {
    "design_approve": "design_approval",
    "triage_confirm": "triage_confirmation",
    "accept": "workflow_acceptance",
    "stop_clear": None,
    "questions_answer": None,
    "release_defer": None,
}
PINNED_BASIS = "attribution; live-run marker"
UNPINNED_BASIS = "none (not a pinned gate)"


class InterventionError(ValueError):
    """A refused ``intervene`` or approval note; the CLI exits 2 with its text."""


def command_class(command: str) -> Optional[str]:
    """The class of ``command`` (section 3), or None for one the table does not list."""
    return CLASSES.get(command)


def _unset(value: Any) -> bool:
    return value is None or value is False or value == "" or value == [] or value == ()


class Invocation(NamedTuple):
    """One command as given: its name, its key arguments, and whether it was detached."""

    command: str
    #: The key arguments only (:data:`KEY_ARGS`), by name.
    args: Mapping[str, Any] = MappingProxyType({})
    detached: bool = False


def invocation(command: str, given: Mapping[str, Any], option_strings: Sequence[str] = ()) -> Invocation:
    """The :class:`Invocation` of ``command`` from its parsed arguments (``given``, by key name).

    Only the command's key arguments are kept, and only when set. Detach is
    read from the option strings given, not from a destination name, so
    ``design --detach`` (dest ``design_detach``) is detached too.
    """
    args: Dict[str, Any] = {}
    for key in KEY_ARGS.get(command, ()):
        value = given.get(key)
        if _unset(value):
            continue
        args[key] = [str(item) for item in value] if isinstance(value, (list, tuple)) else value
    return Invocation(command, args, "--detach" in list(option_strings))


def _stored_args(args: Mapping[str, Any]) -> Dict[str, Any]:
    found = records.redact_value(dict(args or {}))
    return found if isinstance(found, dict) else {}


def _same_args(left: Any, right: Any) -> bool:
    a = {k: v for k, v in _stored_args(left if isinstance(left, Mapping) else {}).items() if not _unset(v)}
    b = {k: v for k, v in _stored_args(right if isinstance(right, Mapping) else {}).items() if not _unset(v)}
    return a == b


def _workspace(ctx: Any) -> ws.Workspace:
    return ctx if isinstance(ctx, ws.Workspace) else ctx.workspace


def _session() -> Optional[str]:
    return workflow_mod.session_id() or None


def intervention_record(
    workspace: ws.Workspace,
    kind: str,
    detail: Mapping[str, Any],
    detected_by: str,
    stage: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """One ``interventions.jsonl`` record, ``detail`` redacted.

    ``records.linked`` adds its node's ``seq`` and ``prev_hash``.
    """
    if kind not in KINDS:
        raise ValueError("unknown intervention kind %r" % kind)
    return {
        "schema": SCHEMA,
        "ts": ws.utcnow(),
        "workflow": workspace.workflow,
        "kind": kind,
        "stage": stage,
        "detected_by": detected_by,
        "detail": records.redact_value(dict(detail)),
        "reason": reason,
        "session_id": _session(),
    }


# --------------------------------------------------------------------------- classification


def effective_exit(workspace: ws.Workspace, issued_by: Mapping[str, Any]) -> Union[int, str, None]:
    """``issued_by.exit``; with ``exit`` null and a ``job``, that job's outcome.

    A finished job gives its ``stage_exit`` (else 0 for ``succeeded``, 1
    otherwise), a cancelled one 1, and one still running ``"running"``. None
    when nothing says.
    """
    code = issued_by.get("exit")
    if ws.is_int(code):
        return code
    job_id = issued_by.get("job")
    if code is not None or not isinstance(job_id, str) or not job_id:
        return None
    try:
        job = jobs_mod.read_job(workspace, job_id)
    except (OSError, ValueError):
        job = None
    if job is None:
        return None
    status = job.get("status")
    if status not in jobs_mod.FINISHED:
        return "running"
    if status == "cancelled":
        return 1
    stage_exit = job.get("stage_exit")
    if ws.is_int(stage_exit):
        return stage_exit
    return 0 if status == "succeeded" else 1


def classify(
    workspace: ws.Workspace, invocation: Invocation, current: Optional[Mapping[str, Any]]
) -> List[Tuple[str, Dict[str, Any]]]:
    """The kinds ``invocation`` counts as against ``next.json`` (``current``), as (kind, detail).

    Only a mutating command is ever counted. The same command with the same
    key arguments after an effective exit 1 is a ``manual-rerun`` -- or
    nothing when the failure was a handled fallback; any other mutating
    command that matches no ``allowed[]`` entry is an ``off-path-command``.
    """
    if command_class(invocation.command) != MUTATING or not isinstance(current, Mapping):
        return []
    found = current.get("issued_by")
    issued: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
    listed = current.get("allowed")
    allowed: List[Any] = list(listed) if isinstance(listed, list) else []
    same = issued.get("command") == invocation.command and _same_args(issued.get("args"), invocation.args)
    if same and effective_exit(workspace, issued) == 1:
        if issued.get("fallback") == "handled":
            return []
        failed = {"exit": 1, "ts": current.get("ts"), "job": issued.get("job")}
        return [(MANUAL_RERUN, {"command": invocation.command, "failed": failed})]
    if next_steps.matches(allowed, invocation):
        return []
    detail = {
        "command": invocation.command,
        "args": _stored_args(invocation.args),
        "allowed": allowed,
        "issued_by": dict(issued),
    }
    return [(OFF_PATH, detail)]


# --------------------------------------------------------------------------- observe / conclude


class Observation(NamedTuple):
    """What ``observe`` found, for ``conclude``."""

    invocation: Invocation
    klass: Optional[str]
    verification: records.Verification
    #: ``next.json``'s ``seq`` at observe (None: no next.json)
    next_seq: Optional[int]
    kinds: List[Tuple[str, Dict[str, Any]]]


#: This process's observation per workflow directory: one command per process.
_observed: Dict[str, Observation] = {}


def _key(workspace: ws.Workspace) -> str:
    return records._key(workspace.dir)


def observe(ctx: Any, invocation: Invocation) -> Observation:
    """Lock, verify, commit the integrity records, note ``next.json``'s seq, release; classify in memory.

    Called once per command, before ``cast.load`` and ``stage_gate.evaluate``.
    ``records.RecordsBusy`` when the lock is held: the command exits 2 before
    anything runs ("records lock held by <pid>").
    """
    workspace = _workspace(ctx)
    records.set_actor(invocation.command)
    with records.locked(workspace) as held:
        verification = held.verify()
        current = held.read_next()
    seq = current.get("seq") if isinstance(current, dict) else None
    observation = Observation(
        invocation,
        command_class(invocation.command),
        verification,
        seq if ws.is_int(seq) else None,
        classify(workspace, invocation, current),
    )
    _observed[_key(workspace)] = observation
    return observation


def observed(ctx: Any) -> Optional[Observation]:
    """This process's observation of ``ctx``'s workflow, if ``observe`` ran."""
    return _observed.get(_key(_workspace(ctx)))


# --------------------------------------------------------------------------- the command being run

#: The command this process runs, as ``commands.dispatch`` gave it (:func:`begin`).
_current: Optional[Invocation] = None

#: What the detach helpers did with ``jobs.start``, per workflow directory: the
#: job id once it started, "" once it refused or failed to spawn.
_detached: Dict[str, str] = {}

#: The workflow directories whose next step the running command moved although it is refused, or an
#: override (:func:`note_step_moved`).
_moved: Set[str] = set()


def begin(invocation: Optional[Invocation]) -> None:
    """Name the command this process is running; ``None`` forgets it (and every detach outcome)."""
    global _current
    _current = invocation
    _detached.clear()
    _moved.clear()
    if invocation is not None:
        records.set_actor(invocation.command)


def current() -> Optional[Invocation]:
    """The command :func:`begin` named, if any."""
    return _current


def observe_pending(ctx: Any) -> Optional[Observation]:
    """``observe`` the command :func:`begin` named, once per workflow; None when there is none.

    What ``stage_context.cast_and_checked`` calls before the cast is loaded,
    and a handler that never reaches it at its entry. A handler run outside
    ``commands.dispatch`` (a test's direct call, a stage worker) has no
    command named and records nothing here. ``records.RecordsError`` (and
    ``RecordsBusy``) as :func:`observe`.
    """
    if _current is None:
        return None
    found = observed(ctx)
    if found is not None:
        return found
    return observe(ctx, _current)


def note_detached(ctx: Any, job_id: str) -> None:
    """A detach helper's ``jobs.start`` succeeded with ``job_id``; "" when it refused or failed to spawn."""
    _detached[_key(_workspace(ctx))] = str(job_id or "")


def note_step_moved(ctx: Any) -> None:
    """The running command would leave ``next.json`` as it is -- it is refused, or it is an override --
    but what must run next is another command now: ``conclude`` writes it all the same."""
    _moved.add(_key(_workspace(ctx)))


def step_moved(ctx: Any) -> bool:
    """Whether :func:`note_step_moved` was called for ``ctx``'s workflow."""
    return _key(_workspace(ctx)) in _moved


def discard(ctx: Any) -> None:
    """Forget this process's observation of ``ctx``'s workflow, writing no kind and no ``next.json``.

    For a detached command whose ``jobs.start`` refused or failed to spawn:
    the foreground writes nothing (F12). Tracked writes the hook could not
    journal are still committed, as ``late`` nodes.
    """
    workspace = _workspace(ctx)
    _observed.pop(_key(workspace), None)
    late = records.take_late(workspace)
    if late:
        with records.locked(workspace) as held:
            held.commit(late=late)


def detached_job(ctx: Any) -> Optional[str]:
    """What :func:`note_detached` said for ``ctx``'s workflow: the job id, "" (none) or None (not asked)."""
    return _detached.get(_key(_workspace(ctx)))


def next_record(
    workspace: ws.Workspace, issued_by: Mapping[str, Any], allowed: Sequence[Mapping[str, Any]]
) -> Any:
    """A ``build(seq, prev_hash)`` for ``next.json`` (section 5's shape)."""

    def build(seq: int, prev_hash: str) -> Dict[str, Any]:
        return {
            "schema": SCHEMA,
            "workflow": workspace.workflow,
            "seq": seq,
            "prev_hash": prev_hash,
            "ts": ws.utcnow(),
            "issued_by": dict(issued_by),
            "allowed": [dict(item) for item in allowed],
        }

    return build


def conclude(
    ctx: Any,
    code: Optional[int],
    *,
    view: Optional[Mapping[str, Any]] = None,
    job: Optional[str] = None,
    worker: bool = False,
    invocation: Optional[Invocation] = None,
    issued_by: Optional[Mapping[str, Any]] = None,
    fallback: Optional[str] = None,
    no_view: bool = False,
) -> Optional[Dict[str, Any]]:
    """Write the command's kinds and the new ``next.json``, under the lock; the ``next.json`` written.

    ``code`` is the command's exit; None for a crash (from ``finally``) and
    for a detached foreground once ``jobs.start`` succeeded (with ``job``):
    ``allowed`` is then ``[]``. ``view`` is ``status.report``'s view for
    ``next_steps.propose``, built by the caller before this takes the lock;
    ``no_view`` when it could not be built: ``allowed`` is ``[]`` too, as a
    proposal from no view could name a step the workflow is not at.

    * Exit 2 writes no kinds and no ``next.json`` (byte-identical). After
      :func:`note_step_moved` it writes ``next.json``, and still no kinds;
      so does an override (``cast set``), which writes none without it, and
      the exit 5 of an ``implement`` the gate refused because the design
      review is owed.
    * ``worker``: a stage worker; ``next.json`` is written at every exit,
      its refusals' included, and no kinds (the foreground counted them).
    * A detached foreground writes no ``next.json`` when it already carries
      the worker's outcome for ``job``; its kinds are the ones ``observe``
      found, not reclassified against that outcome.
    * ``issued_by`` overrides keys of the ``issued_by`` written (``jobs
      cancel``: the cancelled job's command, ``exit: 1``, ``job``,
      ``cancelled_by``); ``fallback`` is ``"handled"`` when an automatic
      fallback absorbed a failure.

    Tracked writes the hook could not journal (lock busy) are committed here
    as ``late`` nodes, whatever the exit.
    """
    workspace = _workspace(ctx)
    observation = _observed.pop(_key(workspace), None)
    inv = invocation or (observation.invocation if observation else None)
    late = records.take_late(workspace)
    klass = command_class(inv.command) if inv is not None else None
    step_noted = step_moved(workspace)
    refused = not worker and (code == next_steps.EXIT_REFUSED or step_noted)
    moved_on = step_noted and not no_view
    writes_next = inv is not None and (moved_on or (klass in WRITES_NEXT and not refused))
    if not writes_next:
        if late:
            with records.locked(workspace) as held:
                held.commit(late=late)
        return None
    assert inv is not None
    issued: Dict[str, Any] = {
        "command": inv.command,
        "args": _stored_args(inv.args),
        "exit": code,
        "job": job,
        "session_id": _session(),
        "fallback": fallback,
    }
    if issued_by:
        issued.update(records.redact_value(dict(issued_by)))
    allowed = [] if issued.get("exit") is None or no_view else next_steps.propose(view or {}, issued)
    with records.locked(workspace) as held:
        current = held.read_next()
        kinds = list(observation.kinds) if observation is not None and not worker else []
        carried = (current or {}).get("issued_by") if isinstance(current, dict) else None
        worker_outcome = (
            bool(job)
            and isinstance(carried, Mapping)
            and carried.get("job") == job
            and carried.get("exit") is not None
        )
        # Classified again only against a ``next.json`` a later commit wrote (a
        # newer ``seq``): one a role forged during the run carries none, and the
        # chain check has made that a scope stop already.
        moved = held.next_seq()
        if not worker and observation is not None and moved is not None and moved != observation.next_seq:
            if not worker_outcome:
                kinds = classify(workspace, inv, current)
        if refused:
            kinds = []
        appends = [
            (
                ws.INTERVENTIONS_FILE,
                records.linked(
                    intervention_record(workspace, kind, detail, "interventions.conclude", inv.command)
                ),
            )
            for kind, detail in kinds
        ]
        skip_next = not worker and code is None and worker_outcome
        build = None if skip_next else next_record(workspace, issued, allowed)
        nodes = held.commit(appends, build, late=late)
    if build is None or not any(node.get("file") == ws.NEXT_FILE for node in nodes):
        return None
    if issued["exit"] is not None:
        _refresh_project(workspace)
    return ws.read_json(workspace.next_path, None)


def _refresh_project(workspace: ws.Workspace) -> None:
    """Let the Project whose task ``workspace``'s workflow is of, if any, take in what the command cost.

    The records lock is released by now. A failure is said and never changes
    the command's exit. Most workflows are of no Project: ``task.json`` alone
    tells that.
    """
    task, _link, _problem = workflow_mod.read_task(workspace.dir, workspace.workflow)
    if not project_file.is_workflow_of(task, workspace.workflow):
        return
    # lazy: a cycle through metrics and status; and only a Project's task needs it
    from . import project_cost

    try:
        project_cost.refresh(workspace)
    except Exception as exc:  # whatever it is, the command itself is done
        err("warning: what this cost was not recorded in the Project: %s" % exc)


# --------------------------------------------------------------------------- the recorders


def _append(workspace: ws.Workspace, name: str, record: Mapping[str, Any]) -> Dict[str, Any]:
    with records.locked(workspace) as held:
        return held.append_record(name, records.linked(record))


def note_wait_out(ctx: Any, job: str, timeout: Optional[float]) -> Dict[str, Any]:
    """``jobs wait`` ran out (exit 4): one ``wait-loop`` record, ``ts`` the time of the exit 4."""
    workspace = _workspace(ctx)
    record = intervention_record(
        workspace, WAIT_LOOP, {"job": job, "timeout": timeout}, "status.jobs_wait", "jobs wait"
    )
    return _append(workspace, ws.INTERVENTIONS_FILE, record)


def record_scope_stop(
    ctx: Any, stop_kind: str, detail: Any, stop_at: Optional[str], stage: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """One ``scope-stop`` record per stop, de-duplicated by its kind, detail and ``stop_at`` (its ``at``);
    the record, or None.

    ``stage_runner.record_scope_stop`` calls it, a unit worker as well as the
    run that found the stop; a second call for the same stop writes nothing.
    """
    workspace = _workspace(ctx)
    record = intervention_record(
        workspace,
        SCOPE_STOP,
        {"stop_kind": stop_kind, "detail": detail, "stop_at": stop_at},
        "stage_runner.record_scope_stop",
        stage,
    )
    same = json.loads(json.dumps(record["detail"]))  # as a line read back holds it
    with records.locked(workspace) as held:
        for line in held.record_lines(ws.INTERVENTIONS_FILE):
            if line.get("kind") == SCOPE_STOP and line.get("detail") == same:
                return None
        return held.append_record(ws.INTERVENTIONS_FILE, records.linked(record))


def _perspective(seat: Any) -> Optional[str]:
    if isinstance(seat, Mapping):
        found = seat.get("perspective")
        return str(found) if found else None
    return str(seat) if seat else None


def cast_override(
    ctx: Any,
    stage: str,
    before: Sequence[Any],
    after: Sequence[Any],
    reason: Optional[str],
    removed_required: bool,
    forced: bool,
) -> List[Dict[str, Any]]:
    """Record what a cast override counts as: ``required-removed`` and ``force``; the records written.

    ``before`` and ``after`` are the stage's seats (perspective names, or
    seats with a ``perspective``). A required perspective removed is one
    ``required-removed`` per removed perspective; ``forced`` (the
    ``--force-required`` flag T6 adds) is one ``force``. An override with a
    reason that removes nothing required records nothing.
    """
    workspace = _workspace(ctx)
    found: List[Dict[str, Any]] = []
    if removed_required:
        kept = {_perspective(seat) for seat in after}
        removed = [p for p in (_perspective(seat) for seat in before) if p not in kept] or [None]
        for perspective in removed:
            found.append(
                intervention_record(
                    workspace,
                    REQUIRED_REMOVED,
                    {"stage": stage, "perspective": perspective, "reason": reason},
                    "interventions.cast_override",
                    stage,
                    reason,
                )
            )
    if forced:
        found.append(
            intervention_record(
                workspace,
                FORCE,
                {"flag": "--force-required", "command": "cast set"},
                "interventions.cast_override",
                stage,
                reason,
            )
        )
    if not found:
        return []
    with records.locked(workspace) as held:
        nodes = held.commit([(ws.INTERVENTIONS_FILE, records.linked(record)) for record in found])
    return [json.loads(node["line"]) for node in nodes if node.get("op") == "append"]


def check_reason(text: Optional[str]) -> str:
    """``text`` as one stored line; :class:`InterventionError` when empty, multi-line or holding a secret."""
    value = (text or "").strip()
    if not value:
        raise InterventionError("a reason is required: say in one line what was done by hand")
    if "\n" in value or "\r" in value:
        raise InterventionError("the reason must be one line")
    refusal = records.redaction_refusal(value)
    if refusal:
        raise InterventionError(refusal)
    return value


def intervene(ctx: Any, sub_kind: str, reason: Optional[str]) -> Dict[str, Any]:
    """``intervene --kind K --reason TEXT``: one ``outside-cli`` record, or :class:`InterventionError`."""
    if sub_kind not in SUB_KINDS:
        raise InterventionError("unknown kind %r: use one of %s" % (sub_kind, ", ".join(SUB_KINDS)))
    text = check_reason(reason)
    workspace = _workspace(ctx)
    record = intervention_record(workspace, OUTSIDE_CLI, {"sub_kind": sub_kind}, "intervene", None, text)
    return _append(workspace, ws.INTERVENTIONS_FILE, record)


class Deferral(NamedTuple):
    """What a ``release_defer`` line names beside the note: these fields, and no other."""

    #: The finding, by its sweep key.
    finding: str
    severity: Any
    triage: Any
    release: str
    sweep_head: str


def approval_record(
    workspace: ws.Workspace,
    gate: str,
    text: Optional[str],
    *,
    store: Optional[home_state.Store] = None,
    plan_sha256: Optional[str] = None,
    decisions_sha256: Optional[str] = None,
    tree: Optional[str] = None,
    stop: Any = None,
    answer: Optional[Mapping[str, Any]] = None,
    deferral: Optional[Deferral] = None,
    by: str = "human",
    confirmed_by: str = "human",
    gate_basis: Optional[str] = None,
    approver: Optional[Mapping[str, Any]] = None,
    approver_answer: Optional[Mapping[str, Any]] = None,
    conditions: Optional[Sequence[Any]] = None,
    fallback_reason: Optional[str] = None,
    recheck: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """The ``approvals.jsonl`` line for ``gate`` (section 5), before its link.

    ``deferral`` is ``release_defer``'s alone; its fields are keys of the line.

    ``by``, ``confirmed_by`` and ``gate_basis`` are the record's own: a
    delegated approval's line says so in all three, with the ``approver``,
    its whole answer and the ``conditions`` beside them and ``text`` None.
    ``recheck`` is what a ``design approve`` found over a re-check.

    ``pin`` is the home digest of the gate's record in ``state.json`` for
    ``design_approve``, ``triage_confirm`` and ``accept``; null, with ``gate_basis`` saying so,
    for ``stop_clear`` and ``questions_answer``. ``text`` (the note, or the
    answer's text) is stored verbatim: the caller has refused one holding a
    secret (``records.redaction_refusal``).
    """
    if gate not in GATE_RECORDS:
        raise ValueError("unknown gate %r" % gate)
    record_name = GATE_RECORDS[gate]
    pin = None
    if record_name is not None and store is not None:
        pin = home_state.gate_digests(store, workspace.workflow).get(record_name)
    return {
        "schema": SCHEMA,
        "ts": ws.utcnow(),
        "workflow": workspace.workflow,
        "gate": gate,
        "by": by,
        "confirmed_by": confirmed_by,
        "note": text,
        "session_id": _session(),
        "turn": None,
        "turn_source": "not exposed",
        "gate_basis": gate_basis or (PINNED_BASIS if record_name is not None else UNPINNED_BASIS),
        "pin": pin,
        "plan_sha256": plan_sha256,
        "decisions_sha256": decisions_sha256,
        "tree": tree,
        "stop": records.redact_value(stop),
        "answer": dict(answer) if answer is not None else None,
        "approved_files": None,
        "approver": dict(approver) if approver is not None else None,
        "approver_answer": dict(approver_answer) if approver_answer is not None else None,
        "conditions": list(conditions) if conditions is not None else None,
        "fallback_reason": fallback_reason,
        "recheck": dict(recheck) if recheck is not None else None,
        **(deferral._asdict() if deferral is not None else {}),
    }


#: The ``gate_basis`` of a re-check's lines. Their ``gate`` is the record's own name
#: (``stop_kinds.RECHECK``): not a human gate, so not one of :data:`GATE_RECORDS`.
RECHECK_BASIS = "computed by the CLI"


def recheck_record(
    workspace: ws.Workspace, recheck: Mapping[str, Any], store: Optional[home_state.Store] = None
) -> Dict[str, Any]:
    """The ``approvals.jsonl`` line of a settled re-check of a delegated approval, before its link.

    ``recheck`` is the ``state.json`` record as written, whose digest is the
    ``pin``. Nobody confirmed it: the CLI computed it.
    """
    pin = None
    if store is not None:
        pin = home_state.gate_digests(store, workspace.workflow).get(stop_kinds.RECHECK)
    return {
        "schema": SCHEMA,
        "ts": ws.utcnow(),
        "workflow": workspace.workflow,
        "gate": stop_kinds.RECHECK,
        "by": "cli",
        "confirmed_by": None,
        "note": None,
        "session_id": _session(),
        "gate_basis": RECHECK_BASIS,
        "pin": pin,
        "recheck": records.redact_value(dict(recheck)),
    }


def record_recheck(ctx: Any, recheck: Mapping[str, Any]) -> Dict[str, Any]:
    """Append the line of a settled re-check (:func:`recheck_record`), after its record was written."""
    workspace = _workspace(ctx)
    line = recheck_record(workspace, recheck, getattr(ctx, "store", None))
    return _append(workspace, ws.APPROVALS_FILE, line)


def record_approval(ctx: Any, gate: str, text: Optional[str], **fields: Any) -> Dict[str, Any]:
    """Append ``gate``'s ``approvals.jsonl`` line (:func:`approval_record`); the line written.

    ``ctx``'s ``store`` gives the pins unless ``store`` is passed. Called by
    the gate's handler after it wrote its record in ``state.json``, which
    stays the source the gates are judged by.
    """
    workspace = _workspace(ctx)
    fields.setdefault("store", getattr(ctx, "store", None))
    return _append(workspace, ws.APPROVALS_FILE, approval_record(workspace, gate, text, **fields))
