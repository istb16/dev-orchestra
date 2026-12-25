"""What a Project's linked workflows say, read strictly read-only (experimental, #435).

``read`` gives one ``WorkflowView`` per workflow: what is in flight, what
of it looks stalled, and whether the plan approval or the design questions
wait on the user. It never writes, and never creates a directory.

**The id guard.** A workflow is read only when ``workflow.normalise``
leaves its id as it is -- a ``<project>.<task>-<n>`` id, or one started by
hand and linked -- it is among the workflows listed in the workspace
(``project_drift.listed_workflows``), and its folder is not reached through
a link or junction. Anything else is ``exists: false``, and nothing of it
is read; a listed folder refused for a link says so in its notes. Only an
id that passed is put in ``status_command``.

``not_started`` is never set here: ``cli_project`` sets it on the view of a
workflow ``project task start`` linked that is not in the workspace yet
(``project_state.not_started_candidates``).

**Never called here**, since each of them can write: ``workflow.ensure``,
``workflow.resolve``, ``workflow.create_dir``, ``cli_common._workspace*``,
``Workspace.ensure``, ``Ledger.clear_stalls``, ``Ledger.load`` and
``Ledger.in_flight``. The in-flight entries are read from the raw
``state["ledger"]["in_flight"]`` -- ``Ledger.load`` hides them once the
ledger is idle past ``session_idle_reset_seconds`` -- and each is checked
(``valid_in_flight``) before ``ledger.stalls_of`` looks at it. The idle
reset is the one place this differs from ``Ledger.stalls``. A stall forged
in a local ``state.json`` can only make a task look stalled; nothing acts
on it.

**The reads**, none of which writes. The first is ``state.json`` through
``project_store.read_contained``: when that refuses it (over the size cap,
reached through a link, not readable), the others are skipped, since each
reads the same file with no such check.

* ``approval_auto.current``: ``state.json`` and ``plan.md`` (strictly);
  through its ``requirement``, the configuration (``without_project()``
  included), the environment (``unattended``, ``nobody_watching``), the
  design review's ``consolidated.json``, the design snapshot's meta, and,
  through ``round_progress.design_decision`` and
  ``findings_of_current_plan``, the design snapshot and its copy of the
  decisions; through ``approval.current``, the plan, ``state.json``, the
  snapshot meta and the plan's modification time.
* ``questions.current_for``: ``state.json``.

Whether a plan approval is pending depends on the environment, as it does
for ``status``. Any other exception becomes a view with a note.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Set, Tuple

from . import approval_auto, clocks
from . import ledger as ledger_mod
from . import project_store as store
from . import questions as questions_mod
from . import workflow as workflow_mod
from . import workspace as ws

if TYPE_CHECKING:  # pragma: no cover
    from .config import LoadedConfig

#: The bounds an in-flight entry's numbers are held to before use.
STARTED_MAX = 1e11
PID_MAX = 2**31 - 1
#: How often ``state.json`` is tried: on Windows a read in the instant a rename replaces it fails.
_READ_ATTEMPTS = 3


class WorkflowView(NamedTuple):
    id: str
    exists: bool
    #: The stages of the valid in-flight entries.
    in_flight: Tuple[str, ...] = ()
    #: The stages of those that look stalled.
    stalled_stages: Tuple[str, ...] = ()
    plan_pending: bool = False
    #: ``approval.current``'s ``state``, or None when it was not read.
    plan_approval: Optional[str] = None
    #: How many design questions are open.
    questions_open: int = 0
    #: ``status``'s verdict; never worked out here.
    verdict: Optional[str] = None
    #: ``dev-orchestra --workflow <id> status``, only for an id that passed the guard.
    status_command: Optional[str] = None
    notes: Tuple[str, ...] = ()
    #: ``state.json`` is there but could not be read: whether a stage runs is not known.
    activity_unknown: bool = False
    #: Linked by ``project task start`` and not in the workspace yet: set by ``cli_project``.
    not_started: bool = False

    def as_json(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "exists": self.exists,
            "not_started": self.not_started,
            "in_flight": list(self.in_flight),
            "stalled_stages": list(self.stalled_stages),
            "plan_approval": self.plan_approval,
            "plan_pending": self.plan_pending,
            "questions_open": self.questions_open,
            "verdict": self.verdict,
            "status_command": self.status_command,
        }


def _entry_problem(entry: Any) -> str:
    if not isinstance(entry, dict):
        return "not a mapping"
    if not isinstance(entry.get("stage"), str):
        return "stage is not text"
    started = entry.get("started_monotonic")
    if not (ws.is_number(started) and 0 <= started <= STARTED_MAX):
        return "started_monotonic is not a time"
    deadline = entry.get("deadline_seconds")
    if deadline is not None and not clocks.is_seconds(deadline):
        return "deadline_seconds is not a number of seconds"
    pid = entry.get("pid")
    if not ws.is_int(pid) or not 0 <= pid <= PID_MAX:
        return "pid is not a process id"
    return ""


def valid_in_flight(raw: Any) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """The in-flight entries fit to look at, by token, and a note for each left out."""
    if raw is None:
        return {}, []
    if not isinstance(raw, dict):
        return {}, ["the in-flight record is not a mapping; it is left out"]
    entries: Dict[str, Dict[str, Any]] = {}
    notes: List[str] = []
    for token in sorted(raw, key=str):
        entry = raw[token]
        problem = _entry_problem(entry)
        if problem:
            notes.append("an in-flight entry (%s) is left out: %s" % (store.shown(token), problem))
            continue
        entries[str(token)] = entry
    return entries, notes


def guarded(wf_id: Any, listed: Set[str]) -> bool:
    """Whether ``wf_id`` passes the id guard; the folder's links are ``linked_folder``'s."""
    if not isinstance(wf_id, str):
        return False
    try:
        if workflow_mod.normalise(wf_id) != wf_id:
            return False
    except workflow_mod.WorkflowError:
        return False
    return wf_id in listed


def linked_folder(paths: store.Paths, wf_id: str) -> bool:
    """Whether workflow ``wf_id``'s folder is reached through a link or junction."""
    return ws.linked_on_path(paths.workspace, [ws.WORKFLOWS, wf_id])


def read(
    loaded: "LoadedConfig",
    paths: store.Paths,
    wf_id: Any,
    listed: Set[str],
    now: Optional[float] = None,
) -> WorkflowView:
    """The view of workflow ``wf_id``. Read-only; see the module's docstring."""
    shown_id = wf_id if isinstance(wf_id, str) else store.shown(wf_id)
    if not guarded(wf_id, listed):
        return WorkflowView(shown_id, False)
    if linked_folder(paths, wf_id):
        return WorkflowView(
            wf_id, False, notes=("workflow %s is reached through a link and is not read" % wf_id,)
        )
    command = "dev-orchestra --workflow %s status" % wf_id
    try:
        return _read(loaded, paths, wf_id, command, time.time() if now is None else now)
    except Exception as exc:  # another workflow's files are not this command's failure
        note = "workflow %s could not be read (%s)" % (wf_id, type(exc).__name__)
        return WorkflowView(wf_id, True, status_command=command, notes=(note,), activity_unknown=True)


def _read(loaded: "LoadedConfig", paths: store.Paths, wf_id: str, command: str, now: float) -> WorkflowView:
    workspace = ws.Workspace(loaded.root, paths.workspace, wf_id)
    # ``Workspace.read_state`` turns a file it cannot read into an empty state; here
    # that must stay apart from a file that is not there. It also reads a file of any
    # size, and through a link: ``refused`` keeps the readers below off such a file.
    state: Dict[str, Any] = {}
    problem, refused = "", False
    data = None
    for attempt in range(_READ_ATTEMPTS):
        try:
            data = store.read_contained(
                paths.workspace, [ws.WORKFLOWS, wf_id, "state.json"], store.WORKFLOW_STATE_CAP
            )
            problem, refused = "", False
            break
        except store.ProjectError as exc:
            problem, refused = str(exc), True
            time.sleep(0.02 * (attempt + 1))
    if not refused:
        if data is not None:
            parsed, problem = store.json_of(data)
            state = parsed or {}
    activity_unknown = bool(problem)
    ledger = state.get("ledger")
    raw = ledger.get("in_flight") if isinstance(ledger, dict) else None
    entries, notes = valid_in_flight(raw)
    notes = ["workflow %s: %s" % (wf_id, note) for note in notes]
    if activity_unknown:
        notes.append(
            "workflow %s: state.json could not be read (%s); whether it has a stage running is not known"
            % (wf_id, problem)
        )
    stalls = ledger_mod.stalls_of(entries, now)
    in_flight = tuple(str(entry["stage"]) for entry in entries.values())
    stalled = tuple(str(stall["stage"]) for stall in stalls)

    if refused:
        return WorkflowView(
            wf_id, True, status_command=command, notes=tuple(notes), activity_unknown=activity_unknown
        )
    plan_pending, plan_approval = False, None
    try:
        info = approval_auto.current(loaded, workspace)
        plan_pending = bool(info.get("pending"))
        state_name = info.get("state")
        plan_approval = state_name if isinstance(state_name, str) else None
    except Exception as exc:
        notes.append("workflow %s: the plan approval could not be read (%s)" % (wf_id, type(exc).__name__))
    questions_open = 0
    try:
        asked = questions_mod.current_for(loaded, workspace)
        if asked.get("state") == "open":
            questions_open = len(asked.get("open") or [])
    except Exception as exc:
        notes.append("workflow %s: the design questions could not be read (%s)" % (wf_id, type(exc).__name__))
    return WorkflowView(
        id=wf_id,
        exists=True,
        in_flight=in_flight,
        stalled_stages=stalled,
        plan_pending=plan_pending,
        plan_approval=plan_approval,
        questions_open=questions_open,
        verdict=None,
        status_command=command,
        notes=tuple(notes),
        activity_unknown=activity_unknown,
    )
