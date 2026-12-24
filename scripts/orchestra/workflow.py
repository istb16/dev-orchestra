"""Which workflow a command belongs to, and where its artifacts live.

`.ai/` used to be one directory per project, so two sessions working in the
same checkout shared `plan.md`, the review reports, the budgets and the round
counter. Reported from real use: a second session does not announce itself, so
the first one's plan is simply overwritten and its budget spent by someone
else. Artifacts now live in `.ai/workflows/<id>/`, one directory per workflow.

**This separates the bookkeeping, not the work.** The implementer edits the
working tree and the reviewers read `git diff` of that same working tree, and
there is only one of those per checkout. Two workflows running *at the same
time* here still see each other's half-finished edits, whatever directory their
reports are written to. The unit that actually isolates is a worktree:

    git worktree add ../feature-x feature-x

which gives a different repository root, and therefore a different `.ai/`, for
free. `active_elsewhere` exists to say so out loud rather than let the
separated directories imply a safety they do not provide.

The identity is resolved, in order, from an explicit `--workflow`, the
`DEV_ORCHESTRA2_WORKFLOW` environment variable, the host's session id, the
pointer this directory last wrote, and finally a new id. A session id is
hashed rather than used as the name: it keeps another tool's internal
identifier out of our paths, it is short, and -- the reason it is preferred
over the pointer -- it is *deterministic*, so every command from one session
resolves to the same workflow without two sessions having to agree on a file.

Workflow directories are never pruned; when a new one is created,
`stale_elsewhere` names the others that have gone quiet so the first command
can say so.

A workflow belongs to one *task* (T3 plan, section 6): what the Epic measures
is per task -- an issue -- and a task can take several workflows, one after
another. `start --task ID` writes the link as `task.json` (`write_task`); a
workflow started without one is its own task, `workflow:<id>`. The id is the
issue's (`#463` is read as `463`), checked against `config_common`'s id
pattern, so it can never name a path; `read_task` refuses a link edited to
anything else and falls back to the workflow's own task.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple, Union

from . import stop_kinds
from . import workspace as ws
from .config_common import is_valid_id

#: Environment variable a caller sets to name the workflow itself. 2.0's own
#: name: 1.x's ``DEV_ORCHESTRA_WORKFLOW``, set for 1.x, must not steer 2.0.
WORKFLOW_ENV = "DEV_ORCHESTRA2_WORKFLOW"

#: Session identifiers the known hosts export. First one set wins. These are
#: other tools' internals, not an interface they promise us, so a missing one
#: is ordinary: resolution simply falls through to the pointer file. The first
#: is 2.0's own; 1.x's ``DEV_ORCHESTRA_SESSION`` is not read.
SESSION_ENV = (
    "DEV_ORCHESTRA2_SESSION",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_SESSION_ID",
)

#: Where the last resolved id is remembered, for hosts that export no session.
POINTER = "current.json"

#: What a workflow may be called. Explicit ids are allowed to be readable
#: (`--workflow auth-fix`); nothing that could escape the container is.
#: The longest workflow id; ``project_store`` builds its ids to fit it.
ID_MAX = 64
_VALID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,%d}$" % (ID_MAX - 1))


class WorkflowError(ValueError):
    """An id that cannot be used as a directory name, or a container that cannot be used."""


def normalise(value: str) -> str:
    """Validate an id supplied from outside, or raise."""
    value = (value or "").strip()
    if not value:
        raise WorkflowError("workflow id is empty")
    if not _VALID.match(value) or value in (".", ".."):
        raise WorkflowError("invalid workflow id %r: use letters, digits, dot, dash or underscore" % value)
    return value


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def from_session(session: str) -> str:
    """A stable short id for a host session, without exposing the session."""
    return hashlib.sha256(session.encode("utf-8")).hexdigest()[:12]


def session_id(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    for name in SESSION_ENV:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


def workflows_dir(container: str) -> str:
    return os.path.join(container, ws.WORKFLOWS)


def workflow_dir(container: str, workflow: str) -> str:
    return os.path.join(workflows_dir(container), normalise(workflow))


def pointer_path(container: str) -> str:
    return os.path.join(container, POINTER)


def read_pointer(container: str) -> str:
    data = ws.read_json(pointer_path(container), {}) or {}
    value = str(data.get("workflow") or "")
    try:
        return normalise(value)
    except WorkflowError:
        return ""


def write_pointer(container: str, workflow: str, origin: str = "") -> None:
    os.makedirs(container, exist_ok=True)
    ws.write_json(
        pointer_path(container),
        {"workflow": workflow, "origin": origin, "updated_at": ws.utcnow()},
    )


def resolve(
    container: str,
    requested: str = "",
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[str, str]:
    """Return ``(id, origin)`` for the workflow this command belongs to.

    ``origin`` names which rule answered, which is what `workflow show` and
    the status line report: "which workflow am I in, and why that one" is the
    question someone asks when two sessions disagree.
    """
    env = os.environ if env is None else env

    if requested:
        return normalise(requested), "requested"

    named = (env.get(WORKFLOW_ENV) or "").strip()
    if named:
        return normalise(named), "environment"

    session = session_id(env)
    if session:
        return from_session(session), "session"

    remembered = read_pointer(container)
    if remembered:
        return remembered, "pointer"

    return new_id(), "new"


def ensure(container: str, requested: str = "", env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve the workflow and record it as the one this directory is on."""
    workflow, origin = resolve(container, requested, env)
    if origin != "pointer" and read_pointer(container) != workflow:
        write_pointer(container, workflow, origin)
    return workflow


def create_dir(container: str, workflow: str) -> bool:
    """Create the workflow's directory; True only if this call created it.

    The filesystem picks exactly one creator when two commands race, which is
    what makes "a new workflow starts here" a fact rather than a guess. A
    directory made some other way (``Workspace.ensure()`` called directly) is
    simply not seen as a start.
    """
    os.makedirs(workflows_dir(container), exist_ok=True)
    directory = workflow_dir(container, workflow)
    try:
        os.mkdir(directory)
    except FileExistsError:
        ws.write_workflow_marker(directory)
        return False
    ws.write_workflow_marker(directory)
    return True


# --------------------------------------------------------------------------- the task link

#: The link from a workflow to its task, in the workflow's directory.
TASK_FILE = "task.json"
TASK_SCHEMA = 1

#: The task of a workflow started without ``--task``: ``workflow:<id>``.
OWN_TASK_PREFIX = "workflow:"

#: ``kind``: the first workflow of its task, or one started once another was accepted.
TASK_INITIAL = "initial"
TASK_POST_ACCEPTANCE = "post-acceptance"


def parse_task(value: str) -> str:
    """A task id given from outside (``--task``), normalised; :class:`WorkflowError` when it is none.

    ``#463`` is read as ``463``. What is left must match ``config_common``'s
    id pattern -- lower-case letters, digits, dot, dash and underscore, not
    starting with a sign -- so a task id never holds a separator or ``..``.
    """
    text = (value or "").strip()
    if text.startswith("#"):
        text = text[1:]
    if not is_valid_id(text):
        raise WorkflowError(
            "invalid task id %r: use the issue number, or lower-case letters, digits, dot, dash or underscore"
            % value
        )
    return text


def own_task(workflow: str) -> str:
    """The task a workflow started without ``--task`` belongs to."""
    return OWN_TASK_PREFIX + workflow


def task_path(directory: str) -> str:
    """``task.json`` of the workflow directory ``directory``."""
    return os.path.join(directory, TASK_FILE)


def write_task(directory: str, task: str, kind: str, base_sha: Optional[str]) -> Dict[str, Any]:
    """Write ``task.json`` (``{schema, task, kind, base_sha, linked_at}``); the link written."""
    link = {"schema": TASK_SCHEMA, "task": task, "kind": kind, "base_sha": base_sha, "linked_at": ws.utcnow()}
    ws.write_json(task_path(directory), link)
    return link


def read_task(directory: str, workflow: str) -> Tuple[str, Dict[str, Any], str]:
    """``(task, link, problem)`` of the workflow in ``directory``.

    ``link`` is ``task.json`` as read (``{}`` when there is none); ``problem``
    says why it was refused -- a task that is neither a valid id nor this
    workflow's own -- and the task is then the workflow's own. A file name is
    never built from the task: the home cache hashes it.
    """
    own = own_task(workflow)
    found = ws.read_json(task_path(directory), None)
    if found is None:
        return own, {}, ""
    if not isinstance(found, dict):
        return own, {}, "%s is not a JSON object" % TASK_FILE
    task = found.get("task")
    if task == own:
        return own, found, ""
    if not isinstance(task, str) or not is_valid_id(task):
        return own, found, "%s names an invalid task %r; read as %s" % (TASK_FILE, task, own)
    return task, found, ""


# --------------------------------------------------------------------------- listing


def _number(value: Any, cast: Callable[[Any], Union[int, float]]) -> Union[int, float]:
    """``cast(value)``, or 0 for a value someone else's file got wrong."""
    try:
        return cast(value or 0)
    except (ValueError, TypeError, OverflowError):
        return 0


def _meta(container: str, workflow: str) -> Dict[str, Any]:
    """What is known about one workflow, read from what it has written.

    A malformed ``state.json`` reads as nothing recorded: it belongs to another workflow,
    and it must not break a command that only lists it.
    """
    directory = workflow_dir(container, workflow)
    state = ws.read_json(os.path.join(directory, "state.json"), {})
    if not isinstance(state, dict):
        state = {}
    raw_ledger = state.get("ledger")
    ledger = raw_ledger if isinstance(raw_ledger, dict) else {}
    raw_events = state.get("events")
    events = raw_events if isinstance(raw_events, list) else []
    last = events[-1] if events else {}
    raw_in_flight = ledger.get("in_flight")
    in_flight = raw_in_flight if isinstance(raw_in_flight, dict) else {}
    return {
        "workflow": workflow,
        "dir": directory,
        "started_at": str(ledger.get("started_at") or ""),
        "updated_at": str(state.get("updated_at") or ""),
        "last_activity_monotonic": float(_number(ledger.get("last_activity_monotonic"), float)),
        "last_stage": str(last.get("stage") or "") if isinstance(last, dict) else "",
        "last_status": str(last.get("status") or "") if isinstance(last, dict) else "",
        "in_flight": sorted(str(key) for key in in_flight),
        "runs": int(_number(ledger.get("total_delegated_runs"), int)),
    }


def names(container: str) -> List[str]:
    """Every workflow id in this container, sorted, with nothing read from inside them."""
    root = workflows_dir(container)
    if not os.path.isdir(root):
        return []
    found = []
    for name in sorted(os.listdir(root)):
        if not os.path.isdir(os.path.join(root, name)):
            continue
        try:
            normalise(name)
        except WorkflowError:
            continue  # not ours; leave it alone rather than report it
        found.append(name)
    return found


def fix_stopped(workspace: ws.Workspace) -> Iterator[Tuple[ws.Workspace, stop_kinds.FixStop]]:
    """Each workflow of ``workspace``'s container that holds a fix stop, and the stop."""
    for name in names(workspace.container):
        other = ws.Workspace(workspace.root, workspace.container, name)
        stop = stop_kinds.read_fix_stop(other.read_state())
        if stop is not None:
            yield other, stop


def listing(container: str) -> List[Dict[str, Any]]:
    """Every workflow in this container, most recently active first."""
    entries = [_meta(container, name) for name in names(container)]
    entries.sort(key=lambda entry: entry["last_activity_monotonic"], reverse=True)
    return entries


def active_elsewhere(container: str, workflow: str, idle_seconds: float = 900.0) -> List[str]:
    """Other workflows here that look like they are still running.

    The working tree is shared whatever the directories say, so this is the
    warning that separated artifacts would otherwise suppress. "Looks like":
    a stage recorded as in flight, or activity within ``idle_seconds``.
    """
    now = time.time()
    names = []
    for entry in listing(container):
        if entry["workflow"] == workflow:
            continue
        last = entry["last_activity_monotonic"]
        if entry["in_flight"] or (last and now - last < idle_seconds):
            names.append(entry["workflow"])
    return names


def stale_elsewhere(container: str, workflow: str, days: int, now: Optional[datetime] = None) -> List[str]:
    """Other workflows here quiet for ``days`` days or more, oldest first.

    Last activity is ``updated_at``, else ``started_at``; a workflow with
    neither, or with a stage in flight, is not counted -- a date cannot tell a
    crashed stage from a running one. Seconds are compared rather than a
    ``timedelta`` built, so any ``days`` is safe.
    """
    if days <= 0:
        return []
    now = now or datetime.now(timezone.utc)
    found: List[Tuple[datetime, str]] = []
    for entry in listing(container):
        if entry["workflow"] == workflow or entry["in_flight"]:
            continue
        last = ws.parse_stamp(entry["updated_at"]) or ws.parse_stamp(entry["started_at"])
        if last is None:
            continue
        if (now - last).total_seconds() >= days * 86400:
            found.append((last, entry["workflow"]))
    found.sort()
    return [name for _, name in found]
