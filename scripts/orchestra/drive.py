"""``drive``: run the pipeline's next steps until one needs the host or the human.

Why. Without it the host runs each stage itself and waits on it by looping on
``jobs wait`` -- the wait loop lesson 9 of the Epic counts. ``drive`` takes
the steps ``next.json`` proposes, one after another, and returns only when a
step needs someone: its exit says who (:data:`EXITS`). The host runs it in
its background Bash and is told when it exits; it never polls.

**Each step is an existing detached job.** For each step the driver runs
``<python> dev_orchestra.py --workflow <wf> --json <command> [args] --detach``
as a short foreground subprocess (stdin closed, its output to ``drive.log``).
That foreground observes, concludes and starts the job exactly as a host's
``--detach`` would. The driver then waits for the job in-process
(``jobs.wait``, bounded by the job's deadline, ``jobs.job_deadline``), so no
``jobs wait`` command runs and no ``wait-loop`` is recorded. It takes the
stage's exit from the job (``stage_exit``), then the worker's ``next.json``.
``heartbeat.json`` names the job, so ``jobs cancel <job>`` stops a running
step; there is no ``drive stop``. A killed driver leaves its job running: the
job finishes and records as any detached job does.

``drive`` itself writes no record and no ``next.json``: it is never observed
or concluded (class ``driver``). Its own files are in the 2.0 home, under
``repos/<repo_id>/drive/<wf>/`` (``home_state.Store.drive_dir``):

==================  ======================================================
``lock.json``       the driver's ownership
``heartbeat.json``  rewritten every :data:`HEARTBEAT_SECONDS`: the step and its job
``status.json``     the driver's state, its steps and its last stop
``drive.log``       step headers, each foreground's output, each job's end
``announced.json``  the digest of the delegated approval the host was last told of
==================  ======================================================

The home is outside every sandboxed role's writable root; ``test`` code is
not sandboxed, so the lock is read again after every step (one that no
longer names this driver stops with 13), ``status.json`` and
``heartbeat.json`` are written from what the driver holds in memory, and a
``next.json`` changed during the guarded ``test`` is a stop of the records' chain.

**Choosing the next step**, from ``next.json``'s ``allowed[]``
(:func:`choose`): a ``triage`` entry stops with 11; a gate stops with its
row; a pick of ``test`` stops with 14 when a file changed since the last test
is one of ``protected.is_test_infra`` -- **the listed files only**: code reached any
other way (``tests/*.py``, ``sitecustomize.py``, helper scripts) runs with no
human look first; otherwise the first entry by
:data:`PRECEDENCE`. Arguments are held to :data:`ARGS`. Under ``gates.level:
A`` a cast whose required seats do not fit the ceiling stops with 15 before
any step, until the host answers with ``cast set``; ``next.json`` still
proposes the ordinary step. There too the stop for ``design approve`` prints
the cast the yes covers, and the human's ``triage --confirm`` before a ``fix``
stops with 11. After ``design delegate`` approved the plan the
driver stops with 13 and the approver's reason and scores, so the human is
told before ``implement``, which the next ``drive`` starts. An approval in
force that no driver told of (it was killed during the step, or the step was
run by hand) stops the next ``drive`` the same way, before it takes a step.

**Lock and takeover.** A lock is live while its pid is alive and started
when the lock says; where the start cannot be read (macOS), a live pid also
needs a heartbeat under :data:`STALE_HEARTBEAT_SECONDS` old. Anything else is
orphaned. A second ``drive`` is refused (2) while the lock is live, or while
the orphan's heartbeat job may still run. A takeover is claimed by creating
``takeover.<D>`` exclusively (:func:`takeover`).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from . import acceptance as acceptance_mod
from . import approval, execution_tree, home_state, ledger, pipeline, stage_gate, stop_kinds
from . import jobs as jobs_mod
from . import protected as protected_mod
from . import questions as questions_mod
from . import units as units_mod
from . import workspace as ws
from .console import emit_json, err, out, plain

SCHEMA = 1

#: The exits ``drive`` gives, each its owner's; 9 is ``release check``'s, and 8
#: stays reserved.
EXIT_END = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED
EXIT_BUDGET = ledger.EXIT_BUDGET_EXHAUSTED
EXIT_APPROVAL = approval.EXIT_APPROVAL_REQUIRED
EXIT_QUESTIONS = questions_mod.EXIT_QUESTIONS_PENDING
EXIT_CONFLICTS = units_mod.EXIT_CONFLICTS
EXIT_SCOPE_STOP = stage_gate.EXIT_SCOPE_STOP
EXIT_TRIAGE = pipeline.EXIT_TRIAGE
EXIT_ACCEPT_GATE = pipeline.EXIT_ACCEPT_GATE
EXIT_HOST_STEP = pipeline.EXIT_HOST_STEP
EXIT_TEST_INFRA = pipeline.EXIT_TEST_INFRA
EXIT_CAST_INFEASIBLE = pipeline.EXIT_CAST_INFEASIBLE

#: The name of each stop, by its exit.
EXITS: Mapping[int, str] = {
    EXIT_END: "end",
    EXIT_FAILED: "failed",
    EXIT_REFUSED: "refused",
    EXIT_BUDGET: "budget",
    EXIT_APPROVAL: "approval",
    EXIT_QUESTIONS: "questions",
    EXIT_CONFLICTS: "conflicts",
    EXIT_SCOPE_STOP: "scope-stop",
    EXIT_TRIAGE: "triage",
    EXIT_ACCEPT_GATE: "accept",
    EXIT_HOST_STEP: "host-step",
    EXIT_TEST_INFRA: "test-infra",
    EXIT_CAST_INFEASIBLE: "cast-infeasible",
}

#: What the host is told when the cast does not fit under ``gates.level: A``.
INFEASIBLE_NOTE = (
    "the seats that may not be cut are estimated at $%.2f, over the $%.2f limit: raise it with "
    "`cast set --ceiling USD --reason TEXT`, or go on with `cast set --proceed --reason TEXT`; then `drive`"
)

#: The step that approves in the human's place, and what the host is told once it did.
DELEGATE = "design delegate"
DELEGATED_NOTE = (
    "the approver approved the design, not the human; %s -- pass this on to the human, then run drive "
    "again at once"
)

#: The drivable commands, first wins. ``design delegate`` is before ``design review`` and ``design``:
#: where it is proposed beside them, the plan can be approved as it is.
PRECEDENCE: Tuple[str, ...] = (
    "questions ask",
    DELEGATE,
    "design review",
    "implement",
    "test",
    "review",
    "fix",
    "design",
)

#: The arguments each drivable command may carry; every other takes none.
ARGS: Mapping[str, Tuple[str, ...]] = {"implement": ("unit", "continue", "repair")}

#: The human's yes to the triage before a ``fix``, under ``gates.level: A``.
CONFIRM = "triage --confirm"

#: What the host is told where the human's yes to the plan covers the cast too; the cast follows.
CAST_NOTE = "the yes covers this cast too, so show the human the plan and the cast:"

#: The human gates, and the stop each one is.
GATES: Mapping[str, int] = {
    "design approve": EXIT_APPROVAL,
    CONFIRM: EXIT_TRIAGE,
    "questions answer": EXIT_QUESTIONS,
    "accept": EXIT_ACCEPT_GATE,
    "task accept": EXIT_ACCEPT_GATE,
    "stop clear": EXIT_SCOPE_STOP,
}

#: The triage commands: the conductor's decision, so the host's step.
TRIAGE: Tuple[str, ...] = ("triage", "triage --design")

#: The stage exits a step stops on, as they are (``review`` exit 3 is read through ``next.json``).
STAGE_STOPS: Mapping[int, int] = {
    1: EXIT_FAILED,
    2: EXIT_REFUSED,
    3: EXIT_BUDGET,
    5: EXIT_APPROVAL,
    6: EXIT_QUESTIONS,
    7: EXIT_CONFLICTS,
    10: EXIT_SCOPE_STOP,
}

#: The most steps one ``drive`` takes.
STEP_CAP = 50

#: How often ``heartbeat.json`` is rewritten.
HEARTBEAT_SECONDS = 5.0

#: How old a heartbeat may be for a lock whose pid start cannot be read to count as live.
STALE_HEARTBEAT_SECONDS = 30.0

#: How long the foreground that starts a step's job may take.
FOREGROUND_SECONDS = 600.0

#: How long, once a step's job has finished, the driver waits for the ``next.json`` its worker writes
#: after it (the job is marked finished first).
NEXT_WAIT_SECONDS = 30.0

LOCK = "lock.json"
HEARTBEAT = "heartbeat.json"
STATUS = "status.json"
LOG = "drive.log"
ANNOUNCED = "announced.json"

#: What a recorded scope stop is said with.
SCOPE_STOP_NOTE = "a scope stop is recorded (%s): show the human, then stop clear"

#: What a recorded fix stop is said with, here as in every other command.
FIX_STOP_NOTE = stop_kinds.FIX_STOP_NOTE

#: ``drive status``'s states.
RUNNING = "running"
ORPHANED = "orphaned"
STOPPED = "stopped"
IDLE = "idle"


class DriveRefused(Exception):
    """``drive`` may not run now; exit 2 with the text."""


class Stop(NamedTuple):
    """Where a ``drive`` ends: its name, its exit, and what the host is told."""

    name: str
    exit: int
    detail: str = ""


def stop(code: int, detail: str = "") -> Stop:
    return Stop(EXITS.get(code, "host-step"), code, detail)


def fix_stop(state: Mapping[str, Any]) -> Optional[Stop]:
    """The stop a workflow's ``fix_stop`` is, named by its kind (``stop_kinds.read_fix_stop``)."""
    found = stop_kinds.read_fix_stop(state)
    if found is None:
        return None
    name = found.kind if found.kind != stop_kinds.UNKNOWN else EXITS[EXIT_SCOPE_STOP]
    return Stop(name, EXIT_SCOPE_STOP, found.note)


class Pick(NamedTuple):
    """The step :func:`choose` takes: a command and its arguments."""

    command: str
    args: Dict[str, Any]


class StepResult(NamedTuple):
    """What one step came to: its job, the stage's exit (None past the job's deadline), its time."""

    job: str
    exit: Optional[int]
    seconds: float
    detail: str = ""


# --------------------------------------------------------------------------- choosing


def changed_since_test(state: Mapping[str, Any]) -> List[str]:
    """The paths the writing runs changed after the last test event, or since ``start`` when there is none.

    The union of the ``changed`` fields of every writing event
    (:data:`pipeline.WRITING_EVENTS`) after the last ``test`` or ``re-test`` event.
    """
    events = state.get("events")
    found: List[str] = []
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict):
            continue
        if event.get("stage") in pipeline.TEST_STAGES:
            found = []
            continue
        if event.get("stage") not in pipeline.WRITING_EVENTS:
            continue
        changed = event.get("changed")
        for path in changed if isinstance(changed, list) else []:
            if isinstance(path, str) and path and path not in found:
                found.append(path)
    return found


def test_infra(changed: Sequence[str], commands: Sequence[Sequence[str]]) -> List[str]:
    """The paths of ``changed`` that ``protected.is_test_infra`` names, given ``tests.commands``."""
    return [path for path in changed if protected_mod.is_test_infra(path, commands)]


def args_problem(pick: Pick, units: Callable[[], Sequence[str]]) -> str:
    """Why ``pick``'s arguments are outside :data:`ARGS`; "" when they are not.

    ``implement`` takes ``unit``, a unit of the approved plan (``units()``),
    and ``continue``, a bool; every other command takes none.
    """
    allowed = ARGS.get(pick.command, ())
    for key, value in pick.args.items():
        if value is None or value is False:
            continue
        if key not in allowed:
            return "%s does not take %s" % (pick.command, key)
        if key in ("continue", "repair") and not isinstance(value, bool):
            return "implement --%s is not a flag here: %r" % (key, value)
        if key == "unit" and (not isinstance(value, str) or value not in units()):
            return "implement --unit %r is not a unit of the approved plan" % (value,)
    return ""


def choose(
    found: Optional[Mapping[str, Any]],
    infra: Callable[[], List[str]],
    units: Callable[[], Sequence[str]] = lambda: (),
) -> Union[Pick, Stop]:
    """The next step from ``next.json`` (``found``), or the stop it is.

    In order: no ``next.json`` (2); an empty ``allowed[]`` after ``accept``
    or ``task accept`` (0, the end); a ``triage`` entry (11); a gate (its
    row); then the first drivable entry by :data:`PRECEDENCE` -- a pick of ``test`` with
    ``infra()`` naming any file stops with 14 -- its arguments held to
    :data:`ARGS` (13 otherwise); nothing drivable is 13.
    """
    if not isinstance(found, Mapping):
        return stop(EXIT_REFUSED, "no next.json: run start, or the command status proposes")
    listed = found.get("allowed")
    allowed = [entry for entry in listed if isinstance(entry, Mapping)] if isinstance(listed, list) else []
    if not allowed:
        issued = found.get("issued_by")
        by: Mapping[str, Any] = issued if isinstance(issued, Mapping) else {}
        if by.get("command") in ("accept", "task accept") and by.get("exit") == 0:
            return stop(EXIT_END, "the workflow is accepted")
        return stop(EXIT_HOST_STEP, "next.json proposes nothing after `%s`" % (by.get("command") or "?"))
    commands = [str(entry.get("command") or "") for entry in allowed]
    for command in commands:
        if command in TRIAGE:
            return stop(EXIT_TRIAGE, "triage the findings: %s" % command)
    for entry in allowed:
        command = str(entry.get("command") or "")
        if entry.get("gate") or command in GATES:
            why = approval.failed_text(entry.get("failed")) or str(entry.get("skipped") or "")
            detail = "a human gate: %s%s" % (command, " (%s)" % why if why else "")
            return stop(GATES.get(command, EXIT_HOST_STEP), plain(detail))
    for name in PRECEDENCE:
        if name not in commands:
            continue
        entry = allowed[commands.index(name)]
        given = entry.get("args")
        pick = Pick(name, dict(given) if isinstance(given, Mapping) else {})
        problem = args_problem(pick, units)
        if problem:
            return stop(EXIT_HOST_STEP, "an argument outside the whitelist: %s" % problem)
        if name == "test":
            touched = infra()
            if touched:
                return stop(
                    EXIT_TEST_INFRA,
                    "changed since the last test: %s -- show the human the diff of these files, run test "
                    "yourself, then run drive" % ", ".join(touched),
                )
        return pick
    return stop(EXIT_HOST_STEP, "nothing drivable in next.json: %s" % ", ".join(commands))


def after_step(command: str, code: Optional[int]) -> Optional[Stop]:
    """The stop a step's stage exit is, or None to go on to the next step.

    None past the job's deadline is 13. 0 goes on; so does ``review``'s 3,
    which ``next.json`` reads (retest, pending or done). Every other exit is
    its row of :data:`STAGE_STOPS`, an unknown one 13.
    """
    if code is None:
        return stop(EXIT_HOST_STEP, "the %s job ran past its deadline" % command)
    if code == 0:
        return None
    if code == 3 and command == "review":
        return None
    if code in STAGE_STOPS:
        return stop(STAGE_STOPS[code], "%s exited %d" % (command, code))
    return stop(EXIT_HOST_STEP, "%s exited %d, which drive does not know" % (command, code))


def unmoved(step: Mapping[str, Any]) -> Stop:
    """The stop when ``next.json`` is as it was before the last ``step``, as ``Driver.steps`` holds it.

    A ``review`` its gate refused with 3 (the round cap, the runtime budget)
    writes none: its own exit and reason are the stop.
    """
    if step.get("exit") == EXIT_BUDGET and step.get("command") == "review":
        said = "review exited %d: %s" % (EXIT_BUDGET, plain(str(step.get("detail") or "?")))
        return stop(EXIT_BUDGET, said)
    return stop(EXIT_HOST_STEP, "next.json did not move after the last step")


# --------------------------------------------------------------------------- files


class Paths(NamedTuple):
    """The files of one workflow's driver, in the 2.0 home."""

    dir: str

    @property
    def lock(self) -> str:
        return os.path.join(self.dir, LOCK)

    @property
    def heartbeat(self) -> str:
        return os.path.join(self.dir, HEARTBEAT)

    @property
    def status(self) -> str:
        return os.path.join(self.dir, STATUS)

    @property
    def log(self) -> str:
        return os.path.join(self.dir, LOG)

    @property
    def announced(self) -> str:
        return os.path.join(self.dir, ANNOUNCED)

    def takeover(self, driver: str) -> str:
        return os.path.join(self.dir, "takeover.%s" % _step_name(driver))

    def stale(self, driver: str) -> str:
        return os.path.join(self.dir, "lock.%s.stale" % _step_name(driver))


def paths_of(store: home_state.Store, workflow: str) -> Paths:
    return Paths(store.drive_dir(workflow))


def _step_name(text: str) -> str:
    """``text`` as one safe path step."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(text or "unknown"))[:80] or "unknown"


def new_driver_id() -> str:
    return "drive-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4])


def _create(path: str, data: Mapping[str, Any]) -> bool:
    """Create ``path`` holding ``data``, exclusively; False when it is already there.

    The content is written to a file of its own first and hard-linked into
    place, which fails when ``path`` exists: ``path`` is never seen empty or
    half-written, so a reader cannot take a lock still being made for an
    unreadable orphan's.
    """
    staged = "%s.%s.tmp" % (path, uuid.uuid4().hex)
    fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(data), indent=2) + "\n")
        os.link(staged, path)
    except FileExistsError:
        return False
    finally:
        try:
            os.remove(staged)
        except OSError:
            pass
    return True


def driver_of(lock: Optional[Mapping[str, Any]]) -> str:
    return str((lock or {}).get("driver") or "")


def lock_state(paths: Paths, lock: Optional[Mapping[str, Any]], now: Optional[float] = None) -> str:
    """:data:`RUNNING` for a live lock, :data:`ORPHANED` for any other.

    Live: its pid is alive and ``process_started`` gives the start the lock
    recorded. Where either start is unknown (macOS), a live pid needs a
    heartbeat under :data:`STALE_HEARTBEAT_SECONDS` old too.
    """
    pid = (lock or {}).get("pid")
    same = execution_tree.same_process(pid, (lock or {}).get("pid_started")) if ws.is_pid(pid) else False
    if same is not None:
        return RUNNING if same else ORPHANED
    beat = ws.read_object(paths.heartbeat) or {}
    at = ws.epoch_of(beat.get("ts"))
    if driver_of(beat) != driver_of(lock) or at is None:
        return ORPHANED
    age = (time.time() if now is None else now) - at
    return RUNNING if age < STALE_HEARTBEAT_SECONDS else ORPHANED


def _orphan_job_runs(workspace: ws.Workspace, paths: Paths) -> str:
    """The orphan's heartbeat job when it may still run; "" when none does."""
    beat = ws.read_object(paths.heartbeat) or {}
    job_id = str(beat.get("job") or "")
    if not job_id:
        return ""
    job = jobs_mod.read_job(workspace, job_id)
    return job_id if job is not None and jobs_mod.may_still_run(job) else ""


#: How a lock with no driver name (empty, half-written, garbage) is named in the takeover's file names.
UNREADABLE = "unreadable"


def orphan_label(orphan: str) -> str:
    """The name the takeover's files give the orphaned driver ``orphan``: :data:`UNREADABLE` for ""."""
    return orphan or UNREADABLE


#: How old a takeover claim that names no live process must be before another driver may clear it.
CLAIM_GRACE_SECONDS = 60.0


def _claim_stale(claim: str, seen: Optional[Mapping[str, Any]]) -> bool:
    """Whether the takeover claim ``claim`` (read as ``seen``) was left by a driver that is gone.

    A claim naming a pid is stale once that pid is dead, or is another
    process than the one that wrote it; one naming none (empty, garbage)
    once it is :data:`CLAIM_GRACE_SECONDS` old.
    """
    pid = (seen or {}).get("pid")
    if ws.is_pid(pid):
        return execution_tree.same_process(pid, (seen or {}).get("pid_started")) is False
    try:
        age = time.time() - os.path.getmtime(claim)
    except OSError:
        return False
    return age > CLAIM_GRACE_SECONDS


def _clear_stale_claim(claim: str) -> bool:
    """Move a stale takeover claim out of the way; whether it is gone.

    The claim is renamed aside and read again there: when it is not the one
    found stale (another driver's fresh claim, made in between), it is put
    back and nothing is cleared.
    """
    seen = ws.read_object(claim)
    if not os.path.lexists(claim) or not _claim_stale(claim, seen):
        return False
    moved = "%s.%s.stale" % (claim, uuid.uuid4().hex)
    try:
        os.replace(claim, moved)
    except OSError:
        return False
    if ws.read_object(moved) != seen:
        try:
            os.link(moved, claim)  # back, unless a newer claim is there already
        except OSError:
            pass
        cleared = False
    else:
        cleared = True
    try:
        os.remove(moved)
    except OSError:
        pass
    return cleared


def takeover(paths: Paths, orphan: str, lock: Mapping[str, Any]) -> None:
    """Take an orphaned lock that named driver ``orphan``; ``DriveRefused`` when another driver wins.

    ``orphan`` is the driver the lock named as it was read: "" for a lock
    with none (empty, half-written, garbage), compared as it is and named
    :data:`UNREADABLE` only in the file names (:func:`orphan_label`).

    1. ``takeover.<orphan>`` is created exclusively (a loser is refused; a
       claim left by a driver that is gone is cleared first, :func:`_claim_stale`);
    2. the lock is read again, and the takeover abandoned unless it still
       names ``orphan``;
    3. it is renamed to ``lock.<orphan>.stale`` (when it is still there);
    4. ``lock`` is created exclusively, read back and confirmed;
    5. ``takeover.<orphan>`` is removed, whatever happened.
    """
    label = orphan_label(orphan)
    claim = paths.takeover(label)
    mine = {
        "driver": lock.get("driver"),
        "pid": lock.get("pid"),
        "pid_started": lock.get("pid_started"),
        "ts": ws.utcnow(),
    }
    if not _create(claim, mine) and not (_clear_stale_claim(claim) and _create(claim, mine)):
        raise DriveRefused("another driver is taking over the orphaned driver %s" % label)
    try:
        again = ws.read_object(paths.lock)
        if driver_of(again) != orphan:
            raise DriveRefused(
                "the lock changed during the takeover: it names %s now" % (driver_of(again) or "nothing")
            )
        try:
            if os.path.lexists(paths.lock):
                os.replace(paths.lock, paths.stale(label))
        except OSError as exc:
            raise DriveRefused("the orphaned lock could not be moved aside: %s" % exc) from exc
        if not _create(paths.lock, lock) or driver_of(ws.read_object(paths.lock)) != lock.get("driver"):
            raise DriveRefused("another driver took the lock during the takeover")
    finally:
        try:
            os.remove(claim)
        except OSError:
            pass


def acquire(workspace: ws.Workspace, paths: Paths, workflow: str) -> Dict[str, Any]:
    """This process's lock on ``workflow``'s driver; ``DriveRefused`` while another driver holds it.

    Refused while the lock is live, or while the orphan's heartbeat job may
    still run; an orphaned lock is otherwise taken over (:func:`takeover`).
    """
    os.makedirs(paths.dir, exist_ok=True)
    pid = os.getpid()
    lock = {
        "schema": SCHEMA,
        "driver": new_driver_id(),
        "pid": pid,
        "pid_started": execution_tree.process_started(pid),
        "started_at": ws.utcnow(),
        "workflow": workflow,
    }
    if _create(paths.lock, lock):
        if driver_of(ws.read_object(paths.lock)) != lock["driver"]:
            raise DriveRefused("another driver took the lock")
        _first_beat(paths, lock)
        return lock
    current = ws.read_object(paths.lock)
    if lock_state(paths, current) == RUNNING:
        raise DriveRefused(
            "another drive is running for %s (driver %s, pid %s): wait for it, or stop its step with "
            "`jobs cancel` on the job `drive status` names"
            % (workflow, driver_of(current), (current or {}).get("pid"))
        )
    running = _orphan_job_runs(workspace, paths)
    if running:
        raise DriveRefused(
            "the orphaned driver's job %s may still be running: let it finish (or `jobs cancel %s`), "
            "then run drive" % (running, running)
        )
    orphan = driver_of(current)
    takeover(paths, orphan, lock)
    _first_beat(paths, lock)
    return dict(lock, took_over=orphan_label(orphan))


def _first_beat(paths: Paths, lock: Mapping[str, Any]) -> None:
    """The heartbeat of a lock just taken, so a lock whose pid start cannot be read is live at once."""
    beat = {"driver": lock.get("driver"), "pid": lock.get("pid"), "ts": ws.utcnow(), "step": 0}
    ws.write_json(paths.heartbeat, dict(beat, command="", job=None))


def release(paths: Paths, lock: Mapping[str, Any]) -> None:
    """Remove the lock if it still names this driver."""
    if driver_of(ws.read_object(paths.lock)) == lock.get("driver"):
        try:
            os.remove(paths.lock)
        except OSError:
            pass


def log_line(paths: Paths, text: str) -> None:
    """Append one line (or several) to ``drive.log``, each with the time."""
    stamp = ws.utcnow()
    with open(paths.log, "a", encoding="utf-8", newline="\n") as handle:
        for line in str(text).splitlines() or [""]:
            handle.write("%s %s\n" % (stamp, line))


# --------------------------------------------------------------------------- the driver


class Driver:
    """One ``drive``: the steps it takes, what it writes, and where it stops.

    ``run_step(command, args)`` runs one step; the default starts the step's
    job and waits for it (:meth:`start_and_wait`). A test hands its own.
    """

    def __init__(
        self,
        ctx: Any,
        paths: Paths,
        lock: Mapping[str, Any],
        run_step: Optional[Callable[[str, Dict[str, Any]], StepResult]] = None,
    ) -> None:
        self.ctx = ctx
        self.workspace: ws.Workspace = ctx.workspace
        self.store: home_state.Store = ctx.store
        self.paths = paths
        self.lock = dict(lock)
        self.driver = str(lock.get("driver"))
        self.run_step = run_step or self.start_and_wait
        self.started_at = ws.utcnow()
        self.steps: List[Dict[str, Any]] = []
        self.step = 0
        self.command = ""
        self.job = ""
        #: The digest of the delegated approval this drive's stop tells of; "" for any other stop.
        self.announcing = ""
        self._beat = threading.Event()
        self._beating: Optional[threading.Thread] = None

    # -- files -------------------------------------------------------------

    def heartbeat(self) -> None:
        ws.write_json(
            self.paths.heartbeat,
            {
                "driver": self.driver,
                "pid": os.getpid(),
                "ts": ws.utcnow(),
                "step": self.step,
                "command": self.command,
                "job": self.job or None,
            },
        )

    def _beat_loop(self) -> None:
        while not self._beat.wait(HEARTBEAT_SECONDS):
            try:
                self.heartbeat()
            except OSError:
                pass

    def write_status(self, state: str, ended: Optional[Stop] = None, next_seq: Optional[int] = None) -> None:
        data: Dict[str, Any] = {
            "schema": SCHEMA,
            "driver": self.driver,
            "workflow": self.workspace.workflow,
            "state": state,
            "started_at": self.started_at,
            "ended_at": ws.utcnow() if ended is not None else None,
            "steps": [dict(step) for step in self.steps],
            "stop": None,
        }
        if ended is not None:
            data["stop"] = {
                "name": ended.name,
                "exit": ended.exit,
                "detail": ended.detail,
                "next_seq": next_seq,
            }
        ws.write_json(self.paths.status, data)

    def log(self, text: str) -> None:
        try:
            log_line(self.paths, text)
        except OSError:
            pass

    # -- reading -----------------------------------------------------------

    def read_next(self) -> Optional[Dict[str, Any]]:
        return ws.read_object(self.workspace.next_path)

    def infra(self) -> List[str]:
        state = self.workspace.read_state()
        try:
            from . import cast as cast_mod  # lazy: only a pick of test reads the frozen commands

            commands: Sequence[Sequence[str]] = cast_mod.load_test_commands(self.workspace, self.store)
        except Exception:  # the commands cannot be told: the configured ones
            commands = [list(c) for c in self.ctx.loaded.tests_settings().commands]
        return test_infra(changed_since_test(state), commands)

    def units(self) -> List[str]:
        try:
            plan_text, _ = approval.read_plan(self.workspace)
            known = units_mod.known_files(self.workspace.root)
            checked = units_mod.check(plan_text, self.ctx.loaded.implementation_settings(), known)
        except Exception:
            return []
        return [unit.name for unit in checked.units]

    # -- the loop ----------------------------------------------------------

    def run(self) -> int:
        """Take steps until one stops; the exit."""
        self.log("drive %s start pid=%d workflow=%s" % (self.driver, os.getpid(), self.workspace.workflow))
        if self.lock.get("took_over"):
            self.log("took over the orphaned driver %s" % self.lock["took_over"])
        self.heartbeat()
        self.write_status(RUNNING)
        self._beating = threading.Thread(target=self._beat_loop, name="drive-heartbeat", daemon=True)
        self._beating.start()
        seq: Optional[int] = None
        try:
            last_seq: Optional[int] = None
            while True:
                found = self._check()
                if found is not None:
                    return self._end(found, seq)
                current = self.read_next()
                seq = current.get("seq") if current is not None and ws.is_int(current.get("seq")) else None
                if last_seq is not None and seq == last_seq:
                    return self._end(unmoved(self.steps[-1]), seq)
                # Before the pick: a step killed after it approved may leave nothing proposed.
                untold = self._unannounced()
                if untold is not None:
                    return self._end(untold, seq)
                picked = choose(current, self.infra, self.units)
                if isinstance(picked, Stop):
                    return self._end(picked, seq)
                if self.step >= STEP_CAP:
                    return self._end(stop(EXIT_HOST_STEP, "the %d-step cap was reached" % STEP_CAP), seq)
                self.step += 1
                self.command, self.job = picked.command, ""
                self.heartbeat()
                self.log("step %d: %s (next.json seq %s)" % (self.step, _shown(picked), seq))
                result = self.run_step(picked.command, dict(picked.args))
                last_seq = seq
                self.steps.append(
                    {
                        "command": picked.command,
                        "args": dict(picked.args),
                        "job": result.job or None,
                        "exit": result.exit,
                        "detail": result.detail,
                        "seconds": round(result.seconds, 1),
                    }
                )
                note = " -- %s" % result.detail if result.detail else ""
                self.log(
                    "step %d: job %s stage_exit %s (%.1f s)%s"
                    % (self.step, result.job or "-", result.exit, result.seconds, note)
                )
                self.job = ""
                self.write_status(RUNNING)
                ended = after_step(picked.command, result.exit)
                if picked.command == "test" and result.exit == EXIT_FAILED and self._repairs(seq):
                    ended = None
                if ended is not None and ended.exit == EXIT_SCOPE_STOP:
                    # A fix stop is said with its kind and its report; a scope stop as it was.
                    ended = fix_stop(self.workspace.read_state()) or ended
                if picked.command == DELEGATE:
                    ended = self._delegated(result.exit) or ended
                if picked.command == "fix" and result.exit == EXIT_APPROVAL:
                    ended = self._unconfirmed() or ended
                if ended is not None:
                    return self._end(ended, seq)
        finally:
            self._beat.set()

    def _repairs(self, seq: Optional[int]) -> bool:
        """Whether the red test just run left a repair to run (``next_steps``)."""
        found = self.read_next()
        if found is None or found.get("seq") == seq:
            return False
        picked = choose(found, self.infra, self.units)
        return (
            isinstance(picked, Pick) and picked.command == "implement" and picked.args.get("repair") is True
        )

    def _delegated(self, code: Optional[int]) -> Optional[Stop]:
        """The stop after ``design delegate``: an approval the human is told of before code is written
        (13), or what sent the plan to them (5); None for any other exit, and for an approval already
        told of."""
        state = self.workspace.read_state()
        if code == 0:
            entry = state.get(approval.STAGE)
            if not approval.delegated(entry):
                return stop(EXIT_HOST_STEP, "the approval in force is not the approver's")
            return None if self._told(entry) else self._announce(entry)
        if code != EXIT_APPROVAL:
            return None
        why = approval.failed_text(approval.failed_conditions(state, approval.read_plan(self.workspace)[1]))
        return stop(
            EXIT_APPROVAL, plain("the human must approve the design (%s)" % (why or "no reason kept"))
        )

    def _announce(self, entry: Any) -> Stop:
        """The stop that tells of the delegated approval ``entry``; :meth:`_end` records that it did."""
        answer, self.announcing = entry.get("answer"), home_state.digest_of(entry)
        return stop(EXIT_HOST_STEP, plain(DELEGATED_NOTE % approval.answer_line(answer)))

    def _told(self, entry: Any) -> bool:
        """Whether a driver told of ``entry``; :data:`ANNOUNCED` missing or unreadable means none did."""
        return (ws.read_object(self.paths.announced) or {}).get("approval") == home_state.digest_of(entry)

    def _unannounced(self) -> Optional[Stop]:
        """Before a step: the stop for a delegated approval in force that no driver told of."""
        state = self.workspace.read_state()
        entry = state.get(approval.STAGE)
        if not approval.delegated(entry):
            return None
        loaded = self.ctx.loaded
        asking, level = questions_mod.asking(loaded), loaded.gate_level()
        if approval.current(self.workspace, True, asking, state, level=level)["state"] != "approved":
            return None
        return None if self._told(entry) else self._announce(entry)

    def _check(self) -> Optional[Stop]:
        """Before each step: a recorded stop (10), a lock that is no longer this driver's (13), and
        under ``gates.level: A`` an infeasible cast the host has not answered (15)."""
        recorded = home_state.read_stop(self.store)
        if recorded is not None:
            return stop(EXIT_SCOPE_STOP, SCOPE_STOP_NOTE % recorded.get("kind"))
        held = fix_stop(self.workspace.read_state())
        if held is not None:
            return held
        if driver_of(ws.read_object(self.paths.lock)) != self.driver:
            return stop(EXIT_HOST_STEP, "the drive lock no longer names this driver (%s)" % self.driver)
        return self._infeasible() if self.ctx.loaded.gate_level() == "A" else None

    def _cast(self) -> Optional[Dict[str, Any]]:
        """The cast in force; None when it does not load, which the step itself says."""
        from . import cast as cast_mod  # lazy: only level A reads the cast here

        try:
            return cast_mod.load(self.workspace, self.store)
        except (cast_mod.CastError, home_state.HomeStateError):
            return None

    def _unconfirmed(self) -> Optional[Stop]:
        """The stop of a ``fix`` that exited 5 because the human has not confirmed the triage: the gate
        ``next.json`` may not name, since a step refused in the foreground leaves it as it was."""
        state = self.workspace.read_state()
        if not stage_gate.confirmation_refused(self.workspace, self.ctx.loaded, state, self._cast()):
            return None
        return stop(GATES[CONFIRM], "a human gate: %s" % CONFIRM)

    def _with_cast(self, ended: Stop) -> Stop:
        """``ended`` with the cast in its detail, where under ``gates.level: A`` it asks for the approval."""
        if ended.exit != EXIT_APPROVAL or self.ctx.loaded.gate_level() != approval.CAST_LEVEL:
            return ended
        cast = self._cast()
        if cast is None:
            return ended
        from . import casting  # lazy: only level A shows the cast

        shown = ["  %s" % plain(line) for line in casting.shown_lines(cast)]
        return ended._replace(detail="\n".join(["%s; %s" % (ended.detail, CAST_NOTE), *shown]))

    def _infeasible(self) -> Optional[Stop]:
        from . import casting  # lazy: only level A reads the cast before a step

        # Nothing is left to spend on an accepted workflow, and ``cast set`` refuses it.
        if self.workspace.read_state().get(acceptance_mod.STAGE) is not None:
            return None
        cast = self._cast()
        if cast is None or not casting.awaits_host(cast):
            return None
        limit = float(cast["ceiling"]["limit_usd"])
        return stop(EXIT_CAST_INFEASIBLE, INFEASIBLE_NOTE % (float(cast["mandatory_est"] or 0.0), limit))

    def _end(self, ended: Stop, seq: Optional[int]) -> int:
        self.command, self.job = "", ""
        ended = self._with_cast(ended)
        self.write_status(STOPPED, ended, seq)
        self.log("stop: %s (exit %d) -- %s" % (ended.name, ended.exit, ended.detail))
        say = out if ended.exit in (EXIT_END,) else err
        say("drive: %s (exit %d): %s" % (ended.name, ended.exit, ended.detail))
        if self.announcing:  # last: after a driver killed before this, the next one tells of it again
            try:
                ws.write_json(self.paths.announced, {"approval": self.announcing, "at": ws.utcnow()})
            except OSError as exc:
                self.log("the announcement could not be recorded: %s" % exc)
        return ended.exit

    # -- one step ----------------------------------------------------------

    def argv(self, command: str, args: Mapping[str, Any]) -> List[str]:
        """The foreground that starts ``command``'s job: the CLI, the workflow, ``--json``, ``--detach``."""
        words = [sys.executable, jobs_mod.entry_point(), "--workflow", self.workspace.workflow, "--json"]
        words.extend(command.split(" "))
        if args.get("unit"):
            words.extend(["--unit", str(args["unit"])])
        if args.get("continue"):
            words.append("--continue")
        if args.get("repair"):
            words.append("--repair")
        words.append("--detach")
        return words

    def start_and_wait(self, command: str, args: Dict[str, Any]) -> StepResult:
        """Start the step's job through the foreground, then wait for it in-process, to its deadline."""
        began = time.monotonic()
        argv = self.argv(command, args)
        try:
            done = subprocess.run(
                argv,
                cwd=self.workspace.root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=FOREGROUND_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return StepResult("", None, time.monotonic() - began, "the foreground did not return")
        except OSError as exc:
            why = "the foreground could not start: %s" % exc
            return StepResult("", EXIT_REFUSED, time.monotonic() - began, why)
        stdout = done.stdout.decode("utf-8", errors="replace")
        stderr = done.stderr.decode("utf-8", errors="replace")
        self.log(stdout.strip() + ("\n" + stderr.strip() if stderr.strip() else ""))
        if done.returncode != 0:
            return StepResult("", done.returncode, time.monotonic() - began, _last(stderr))
        try:
            started = json.loads(stdout)
        except ValueError:
            started = None
        job_id = str(started.get("id") or "") if isinstance(started, dict) else ""
        if not job_id:
            return StepResult("", None, time.monotonic() - began, "the foreground printed no job")
        self.job = job_id
        self.heartbeat()
        self.log("step %d: %s --detach -> job %s" % (self.step, command, job_id))
        job = jobs_mod.read_job(self.workspace, job_id) or {"id": job_id}
        left = jobs_mod.remaining_seconds(self.ctx.loaded, job)
        finished = jobs_mod.wait(self.workspace, job_id, timeout=left, poll=1.0)
        seconds = time.monotonic() - began
        if finished.get("waited_out"):
            return StepResult(job_id, None, seconds, "still running at its deadline")
        self.await_next(job_id)
        seconds = time.monotonic() - began
        return StepResult(job_id, jobs_mod.job_exit(finished), seconds, str(finished.get("status") or ""))

    def await_next(self, job_id: str, limit: float = NEXT_WAIT_SECONDS) -> bool:
        """Wait, within ``limit`` seconds, for the ``next.json`` the job's worker writes once it has
        finished the job (``stage_worker.conclude``); whether it came."""
        deadline = time.monotonic() + limit
        while True:
            found = self.read_next() or {}
            issued = found.get("issued_by")
            by: Mapping[str, Any] = issued if isinstance(issued, Mapping) else {}
            if by.get("job") == job_id and by.get("exit") is not None:
                return True
            if time.monotonic() >= deadline:
                self.log("step %d: no next.json from job %s within %.0f s" % (self.step, job_id, limit))
                return False
            time.sleep(0.1)


def _shown(pick: Pick) -> str:
    words = [pick.command]
    if pick.args.get("unit"):
        words.append("--unit %s" % pick.args["unit"])
    if pick.args.get("continue"):
        words.append("--continue")
    return " ".join(words)


def _last(text: str) -> str:
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return lines[-1] if lines else ""


# --------------------------------------------------------------------------- the commands


def drive(ctx: Any, run_step: Optional[Callable[[str, Dict[str, Any]], StepResult]] = None) -> int:
    """``drive``: take the steps ``next.json`` proposes until one needs the host or the human.

    Its exit is the stop's (:data:`EXITS`). Refused (2) with no workflow, no
    ``next.json``, a live driver, or an orphan's job that may still run. A
    recorded scope stop, or this workflow's fix stop, is 10, before any step.
    """
    workspace = ctx.workspace
    if not os.path.isdir(workspace.dir):
        err("no workflow here to drive: run `start --request FILE` first")
        return EXIT_REFUSED
    if not os.path.isfile(workspace.next_path):
        err("no next.json for workflow %s: run what `status` proposes, then drive" % workspace.workflow)
        return EXIT_REFUSED
    store = ctx.store
    if store is None:
        err("the 2.0 home cannot be opened")
        return EXIT_REFUSED
    recorded = home_state.read_stop(store)
    if recorded is not None:
        err(SCOPE_STOP_NOTE % recorded.get("kind"))
        return stage_gate.EXIT_SCOPE_STOP
    held = fix_stop(workspace.read_state())
    if held is not None:
        err(held.detail)
        return held.exit
    paths = paths_of(store, workspace.workflow)
    try:
        lock = acquire(workspace, paths, workspace.workflow)
    except (DriveRefused, OSError) as exc:
        err("refusing to drive: %s" % exc)
        return EXIT_REFUSED
    driver = Driver(ctx, paths, lock, run_step)
    try:
        return driver.run()
    finally:
        release(paths, lock)


def read_status(store: home_state.Store, workflow: str, log_lines: int = 0) -> Dict[str, Any]:
    """What ``drive status`` shows: the state, the lock, the heartbeat, ``status.json`` and the log's tail.

    ``running`` while the lock is live, ``orphaned`` while a lock is left by
    a driver that is gone, ``stopped`` after a driver ended, ``idle`` when no
    driver ever ran.
    """
    paths = paths_of(store, workflow)
    lock = ws.read_object(paths.lock)
    status = ws.read_object(paths.status)
    beat = ws.read_object(paths.heartbeat)
    if lock is not None or os.path.lexists(paths.lock):
        state = lock_state(paths, lock)
    elif status is not None:
        state = STOPPED
    else:
        state = IDLE
    found: Dict[str, Any] = {
        "workflow": workflow,
        "state": state,
        "lock": lock,
        "heartbeat": beat,
        "status": status,
        "dir": paths.dir,
    }
    if log_lines > 0:
        try:
            with open(paths.log, encoding="utf-8", errors="replace") as handle:
                found["log"] = handle.read().splitlines()[-log_lines:]
        except OSError:
            found["log"] = []
    return found


def fix_stops(workspace: ws.Workspace, store: home_state.Store) -> List[Dict[str, str]]:
    """The workflows of this container stopped at their fix check, as ``{workflow, detail}``."""
    return [
        {"workflow": other.workflow, "detail": stopped.note}
        for other, stopped in stage_gate.fix_stopped(workspace, store)
    ]


def drive_status(ctx: Any, log_lines: int = 0) -> int:
    """``drive status [--json] [--log N]``: read-only; exit 0, or 2 with no home."""
    store = ctx.store
    if store is None:
        err("the 2.0 home cannot be opened")
        return EXIT_REFUSED
    found = read_status(store, ctx.workspace.workflow, log_lines)
    held = stage_gate.recorded_fix_stop(ctx.workspace, store)
    found["fix_stop"] = held.note if held is not None else None
    # Every workflow's, this one's included: ``release check`` fails on one left open in the range.
    found["fix_stops"] = fix_stops(ctx.workspace, store)
    if ctx.as_json:
        emit_json(found)
        return 0
    out("drive: %s (workflow %s)" % (found["state"], found["workflow"]))
    beat = found.get("heartbeat") or {}
    if found["state"] in (RUNNING, ORPHANED) and beat:
        out(
            "  step %s: %s, job %s (heartbeat %s)"
            % (beat.get("step"), beat.get("command") or "-", beat.get("job") or "-", beat.get("ts"))
        )
        if beat.get("job"):
            out("  stop the step with: jobs cancel %s" % beat["job"])
    if found["state"] == ORPHANED:
        out("  the driver is gone; `drive` takes over once its job has ended")
    status = found.get("status") or {}
    ended = status.get("stop") if isinstance(status, dict) else None
    if isinstance(ended, dict) and found["state"] == STOPPED:
        out("  stopped: %s (exit %s) -- %s" % (ended.get("name"), ended.get("exit"), ended.get("detail")))
    if found["fix_stop"]:
        out("  %s" % found["fix_stop"])
    for entry in found["fix_stops"]:
        if entry["workflow"] != found["workflow"]:
            out("  workflow %s: %s" % (entry["workflow"], entry["detail"]))
    for line in found.get("log") or []:
        out("  | %s" % line)
    return 0
