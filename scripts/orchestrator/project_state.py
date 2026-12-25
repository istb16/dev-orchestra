"""What state each task of a Project is in, worked out from what is recorded (experimental, #435).

Pure: nothing here reads or writes a file. ``derive`` takes the definition
(``project_store.Project``), the local state (``project_store.StateRead``)
and one view per linked workflow (``project_workflows.WorkflowView``, or
anything with its attributes), and gives each task two values:

* ``state``, the *stored* state -- ``draft``, ``ready``, ``running``,
  ``awaiting-acceptance``, ``done``, ``rejected`` or ``on-hold`` -- which
  depends only on the definition and ``state.json``;
* ``shown``, what the user should read: ``state``, or one of the
  display-only states ``waiting-for-answer``, ``awaiting-report``,
  ``no-activity`` (only over ``running``) and ``blocked`` (only over
  ``ready``).

The contract the writers of ``state.json`` (#436, #437) hold to, checked by
``decision_problem`` and ``workflow_entry_problem`` before they write:

* ``tasks.<id>.decision`` is null or ``{"kind": K, "at": "<time>", ...}``,
  K one of ``DECISION_KINDS``. Other keys are free and never output.
* ``tasks.<id>.decision_history`` is a list; the decision commands (#437)
  append ``{kind, at, by, note, task_hash | tree, workflow}`` to it, one
  entry each, and write the same entry as ``decision``. Only
  ``changed_since_confirmed`` reads it: the ``task_hash`` of the entries
  from the last ``confirmed`` one on. An entry of any other shape, or a
  ``task_hash`` that is not 64 hex digits, is passed over, never an error.
* ``started_at`` on a ``workflows[]`` entry is when the entry was *linked*
  to the task (``project task start`` or ``project task link``), not when
  the workflow itself began: a workflow started by hand and linked after
  the confirmation counts as started after it.
* A ``workflows[]`` entry's ``id`` is any id ``workflow`` accepts as it
  is: ``<project>.<task>-<n>`` from ``project task start``, or a workflow
  started by hand and attached with ``project task link``.
* ``tasks.<id>.base_commit`` is the commit HEAD named when the task's
  first workflow was linked (null with no commit yet), never set again.
* A report is ``reported_at: "<time>"`` on the current ``workflows[]``
  entry. ``results`` is the record of what ``project task report`` copied
  (``workflow``, ``copied_at``, ``pr_url``, ``summary``,
  ``summary_author``, ``tree``, ``head``, ``base_commit``,
  ``changed_files``, ``changed_files_total``, ``tokens``, ``findings``,
  ``dirty_submodules``) and is not read here.
* A time is ``YYYY-MM-DDTHH:MM:SSZ`` in ASCII digits (``_STAMP``, matched
  in full), and valid times are compared as strings.
* Ties in the same second: a workflow linked at the decision's second
  counts as started after it (``>=``), and so does a report after a
  confirmation or a resume; a report after a send-back must be strictly
  later (``>``), so one in the same second reads as still running.

A record that breaks the contract is not acted on: a bad decision makes
the task ``draft``, a bad ``started_at`` or ``reported_at`` counts as
absent, and either way the task's ``notes`` say why and ``extra_unreadable``
reports it.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Set, Tuple

from . import project_store as store

#: The states recorded through ``state.json``.
STORED = ("draft", "ready", "running", "awaiting-acceptance", "done", "rejected", "on-hold")
#: The states only shown: worked out from the workflow or the dependencies.
DISPLAY = ("awaiting-report", "no-activity", "blocked", "waiting-for-answer")
#: What ``tasks.<id>.decision.kind`` may be.
DECISION_KINDS = ("confirmed", "accepted", "rejected", "sent-back", "resumed", "held")

#: A time as ``utcnow`` writes it: ASCII digits only, matched in full.
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
#: C0, DEL, C1, the Unicode line separators and the bidirectional controls.
CONTROL = re.compile(
    r"[\x00-\x1f\x7f-\x9f\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}"
    r"\N{LEFT-TO-RIGHT MARK}\N{RIGHT-TO-LEFT MARK}"
    r"\N{LEFT-TO-RIGHT EMBEDDING}-\N{RIGHT-TO-LEFT OVERRIDE}"
    r"\N{LEFT-TO-RIGHT ISOLATE}-\N{POP DIRECTIONAL ISOLATE}]"
)
#: How much of a value the text output shows.
PLAIN_MAX = 200
#: A task file's hash, as ``task_file_hash`` writes it.
_TASK_HASH = re.compile(r"[0-9a-f]{64}")

#: What the user is asked to do, by ``shown``.
_ACTIONS = {
    "draft": "confirm the task",
    "awaiting-acceptance": "accept, reject or send back",
    "on-hold": "resume or reject",
    "rejected": "resume, or leave it",
}

#: The verdict of ``status`` that means the workflow waits for its report.
STOP_AND_REPORT = "stop-and-report"


# --------------------------------------------------------------------------- checks


def is_stamp(value: Any) -> bool:
    """Whether ``value`` is a time as the contract writes it."""
    return isinstance(value, str) and _STAMP.fullmatch(value) is not None


def decision_problem(value: Any) -> str:
    """Why ``value`` is not a task's ``decision``, or ""."""
    if value is None:
        return ""
    if not isinstance(value, dict):
        return "decision must be a mapping or null, not %s" % store.shown(value)
    kind = value.get("kind")
    if not isinstance(kind, str) or kind not in DECISION_KINDS:
        return "decision kind %s is not one of %s" % (store.shown(kind), ", ".join(DECISION_KINDS))
    if not is_stamp(value.get("at")):
        return "decision at %s is not a time YYYY-MM-DDTHH:MM:SSZ" % store.shown(value.get("at"))
    return ""


def _started_problem(entry: Any) -> str:
    if not isinstance(entry, dict):
        return "a workflow entry is not a mapping"
    if not is_stamp(entry.get("started_at")):
        return "workflow %s: started_at %s is not a time YYYY-MM-DDTHH:MM:SSZ" % (
            store.shown(entry.get("id")),
            store.shown(entry.get("started_at")),
        )
    return ""


def _reported_problem(entry: Any) -> str:
    if not isinstance(entry, dict) or "reported_at" not in entry:
        return ""
    if not is_stamp(entry.get("reported_at")):
        return "workflow %s: reported_at %s is not a time YYYY-MM-DDTHH:MM:SSZ" % (
            store.shown(entry.get("id")),
            store.shown(entry.get("reported_at")),
        )
    return ""


def workflow_entry_problem(entry: Any) -> str:
    """Why ``entry`` is not a ``workflows[]`` entry to write, or "".

    ``started_at`` is checked, and ``reported_at`` when it is there.
    """
    return _started_problem(entry) or _reported_problem(entry)


def plain(value: Any) -> str:
    """``value`` for the text output: control characters as ``?``, cut to 200 characters.

    A value that is not a string is shown as ``project_store.shown`` quotes it.
    """
    text = value if isinstance(value, str) else store.shown(value)
    return CONTROL.sub("?", text[:PLAIN_MAX])


def task_file_hash(raw: bytes) -> str:
    """The sha256 of a task file's bytes, with CRLF and CR read as LF."""
    return hashlib.sha256(raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")).hexdigest()


def is_task_hash(value: Any) -> bool:
    """Whether ``value`` is a hash as ``task_file_hash`` writes it."""
    return isinstance(value, str) and _TASK_HASH.fullmatch(value) is not None


def _hash_since_confirmed(record: Mapping[str, Any]) -> Optional[str]:
    """The last valid ``task_hash`` from the last ``confirmed`` or ``resumed`` entry on, or None.

    Only a ``confirmed``, ``resumed`` or ``held`` entry's hash counts: a
    rejection, a send-back or an acceptance made after an edit does not make
    the edited file the confirmed one.
    """
    history = record.get("decision_history")
    if not isinstance(history, list):
        return None
    confirmed = [
        i
        for i, entry in enumerate(history)
        if isinstance(entry, dict) and entry.get("kind") in ("confirmed", "resumed")
    ]
    if not confirmed:
        return None
    found = None
    for entry in history[confirmed[-1] :]:
        if (
            isinstance(entry, dict)
            and entry.get("kind") in ("confirmed", "resumed", "held")
            and is_task_hash(entry.get("task_hash"))
        ):
            found = entry["task_hash"]
    return found


def changed_since_confirmed(record: Mapping[str, Any], raw: Optional[bytes]) -> Optional[bool]:
    """Whether the task file ``raw`` differs from the one hashed since the last confirmation.

    None when nothing confirmed it with a hash, or its bytes were not read.
    """
    if raw is None:
        return None
    confirmed = _hash_since_confirmed(record)
    if confirmed is None:
        return None
    return confirmed != task_file_hash(raw)


# --------------------------------------------------------------------------- reading a task's record


def _entries(record: Mapping[str, Any]) -> List[Any]:
    workflows = record.get("workflows")
    return workflows if isinstance(workflows, list) else []


def current_entry(record: Mapping[str, Any]) -> Tuple[Optional[Dict[str, Any]], int]:
    """The task's current workflow entry and how many entries are marked current.

    The current one is the last marked ``current: true`` whose ``started_at``
    is a time; one whose ``started_at`` is not counts as not linked.
    """
    marked = [entry for entry in _entries(record) if isinstance(entry, dict) and entry.get("current") is True]
    usable = [entry for entry in marked if not _started_problem(entry)]
    return (usable[-1] if usable else None), len(marked)


def _record_problems(record: Mapping[str, Any]) -> List[str]:
    """Each broken contract record of one task, as a reason."""
    found = []
    problem = decision_problem(record.get("decision"))
    if problem:
        found.append(problem)
    for entry in _entries(record):
        problem = workflow_entry_problem(entry)
        if problem:
            found.append(problem)
    return found


def extra_unreadable(project: store.Project, state_read: store.StateRead) -> List[store.Unreadable]:
    """The records of ``state.json`` that break the contract, as unreadable entries.

    ``project_drift.unreadable`` holds the files; this adds what is wrong
    inside a ``state.json`` that ``project_store`` itself accepts.
    """
    del project  # the same signature as ``project_drift.unreadable``
    if state_read.problem:
        return []
    tasks = state_read.data.get("tasks") or {}
    found = []
    for task_id in sorted(state_read.stored):
        for reason in _record_problems(tasks.get(task_id) or {}):
            found.append(store.Unreadable(store.STATE_FILE, "task %s: %s" % (task_id, reason), task_id))
    return found


# --------------------------------------------------------------------------- the derivation


class TaskView(NamedTuple):
    id: str
    title: str
    state: str
    shown: str
    depends_on: Tuple[str, ...]
    waiting_on: Tuple[str, ...]
    milestone: Optional[str]
    issue: Any
    #: The decision as recorded, or None; ``as_json`` keeps only ``kind`` and ``at``.
    decision: Optional[Dict[str, Any]]
    #: The view of the current workflow, or None.
    workflow: Any
    #: Every linked workflow's id, oldest first.
    workflows: Tuple[str, ...]
    #: What the user is asked to do, or None.
    human: Optional[str]
    next_command: Optional[str]
    hint: Optional[str]
    notes: Tuple[str, ...]
    #: Whether a live run of an older workflow holds the task out of ``next``.
    held_back: bool = False
    #: Whether the task file changed since it was confirmed; None when that cannot be told.
    changed_since_confirmed: Optional[bool] = None

    def as_json(self) -> Dict[str, Any]:
        decision = None
        if self.decision is not None:
            decision = {"kind": self.decision.get("kind"), "at": self.decision.get("at")}
        workflow = self.workflow.as_json() if self.workflow is not None else None
        return {
            "id": self.id,
            "title": self.title,
            "state": self.state,
            "shown": self.shown,
            "depends_on": list(self.depends_on),
            "waiting_on": list(self.waiting_on),
            "milestone": self.milestone,
            "issue": self.issue,
            "decision": decision,
            "workflow": workflow,
            "workflows": list(self.workflows),
            "human": self.human,
            "next_command": self.next_command,
            "hint": self.hint,
            "notes": list(self.notes),
            "changed_since_confirmed": self.changed_since_confirmed,
        }


def _stored_state(decision: Optional[Dict[str, Any]], current: Optional[Dict[str, Any]]) -> str:
    if decision is None:
        return "draft"
    kind, at = decision["kind"], decision["at"]
    if kind == "accepted":
        return "done"
    if kind == "rejected":
        return "rejected"
    if kind == "held":
        return "on-hold"
    reported = None
    if current is not None and not _reported_problem(current):
        reported = current.get("reported_at")
    if kind == "sent-back":
        return "awaiting-acceptance" if reported is not None and reported > at else "running"
    # confirmed or resumed
    if current is None or current["started_at"] < at:
        return "ready"
    return "awaiting-acceptance" if reported is not None and reported >= at else "running"


def finished(record: Mapping[str, Any]) -> bool:
    """Whether the task is ``done`` or ``rejected`` by a decision that can be used."""
    decision = record.get("decision")
    return (
        isinstance(decision, dict)
        and not decision_problem(decision)
        and decision["kind"] in ("accepted", "rejected")
    )


def fresh_send_back(decision: Optional[Mapping[str, Any]], current: Optional[Mapping[str, Any]]) -> bool:
    """A send-back with no workflow linked since: strictly before it."""
    return (
        decision is not None
        and decision["kind"] == "sent-back"
        and (current is None or current["started_at"] < decision["at"])
    )


def not_started_candidates(project: store.Project, state_read: store.StateRead) -> Dict[str, str]:
    """The defined tasks whose current workflow may simply not have run yet: task id -> workflow id.

    The entry ``current_entry`` picks, when ``project task start`` reserved
    it (``reserved: true``; a ``link`` never does), it has no
    ``reported_at`` and the task is ``draft``, or ``running`` with a valid decision and the
    entry linked at or after it. A ``ready``, ``on-hold``, ``rejected``,
    ``done`` or ``awaiting-acceptance`` task, and a sent-back task whose
    entry predates the send-back, is never one: its missing workflow is
    drift, unless the task is ``finished``. ``project_drift.check`` exempts
    these pairs, and ``cli_project`` marks their views ``not_started``.
    """
    tasks_state = state_read.data.get("tasks") or {}
    found: Dict[str, str] = {}
    for task_id in sorted(project.tasks):
        record = tasks_state.get(task_id) or {}
        current, _ = current_entry(record)
        if (
            current is None
            or current.get("reserved") is not True
            or "reported_at" in current
            or not isinstance(current.get("id"), str)
        ):
            continue
        raw_decision = record.get("decision")
        decision = raw_decision if not decision_problem(raw_decision) else None
        state = _stored_state(decision, current)
        if state == "draft" or (
            state == "running" and decision is not None and current["started_at"] >= decision["at"]
        ):
            found[task_id] = current["id"]
    return found


def _cyclic(project: store.Project) -> Set[str]:
    """The defined tasks that are in a cycle of ``depends_on`` (Tarjan, iterative)."""
    edges = {
        task_id: [dep for dep in task.depends_on if dep in project.tasks]
        for task_id, task in project.tasks.items()
    }
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()
    found: Set[str] = set()
    counter = 0
    for start in sorted(edges):
        if start in index:
            continue
        work: List[Tuple[str, int]] = [(start, 0)]
        index[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        while work:
            node, position = work[-1]
            if position < len(edges[node]):
                work[-1] = (node, position + 1)
                nxt = edges[node][position]
                if nxt not in index:
                    index[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, 0))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                if len(component) > 1 or node in edges[node]:
                    found.update(component)
    return found


def _stages(names: Iterable[str]) -> str:
    return ", ".join(plain(name) for name in names)


def derive(
    project: store.Project,
    state_read: store.StateRead,
    views: Mapping[str, Any],
    verdicts: Optional[Mapping[str, str]] = None,
) -> List[TaskView]:
    """Every defined task's state, in id order.

    ``views`` maps a workflow id to its view (``exists``, ``in_flight``,
    ``stalled_stages``, ``plan_pending``, ``questions_open``, ``notes``);
    with none, only the stored states are right. ``verdicts`` maps a
    workflow id to the verdict ``status`` gives it; nothing passes one yet.
    """
    verdicts = verdicts or {}
    tasks_state = state_read.data.get("tasks") or {}
    stored: Dict[str, str] = {}
    prepared: Dict[str, Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], List[str]]] = {}
    for task_id in sorted(project.tasks):
        record = tasks_state.get(task_id) or {}
        notes: List[str] = []
        raw_decision = record.get("decision")
        problem = decision_problem(raw_decision)
        decision = raw_decision if not problem else None
        if problem:
            notes.append("the decision is ignored and the task reads as draft: %s" % problem)
        for entry in _entries(record):
            started = _started_problem(entry)
            if started:
                notes.append("%s; the entry counts as not linked" % started)
            reported = _reported_problem(entry)
            if reported:
                notes.append("%s; the report is ignored" % reported)
        current, marked = current_entry(record)
        if marked > 1:
            notes.append("%d workflows are marked current; the last one is used" % marked)
        stored[task_id] = _stored_state(decision, current)
        prepared[task_id] = (decision, current, notes)

    cyclic = _cyclic(project)
    views_out: List[TaskView] = []
    for task_id in sorted(project.tasks):
        task = project.tasks[task_id]
        record = tasks_state.get(task_id) or {}
        decision, current, notes = prepared[task_id]
        state = stored[task_id]
        workflow_id = str(current["id"]) if current is not None else None
        view = views.get(workflow_id) if workflow_id is not None else None
        if view is not None:
            notes.extend(view.notes)
        # Set by ``cli_project`` only for a candidate of ``not_started_candidates``.
        not_started = view is not None and bool(getattr(view, "not_started", False))
        step = "run its commands with --workflow %s, in a new session" % workflow_id
        if not_started:
            notes.append("workflow %s is not started yet: %s" % (workflow_id, step))
        unmet = tuple(dep for dep in task.depends_on if stored.get(dep) != "done" or dep in cyclic)
        waiting_on: Tuple[str, ...] = ()
        shown = state
        hint: Optional[str] = None
        held_back = False
        # The view of a workflow that is there to read; None otherwise.
        seen: Any = view if view is not None and view.exists else None
        # ``project task start`` takes such a task even with a dependency not done. What its older
        # workflow waited for is over; only a live run of it holds the task back.
        sent_back = state == "running" and fresh_send_back(decision, current)

        if sent_back:
            notes.append("sent back; no workflow linked since")
        elif state == "running":
            if seen is not None and (seen.plan_pending or seen.questions_open):
                shown = "waiting-for-answer"
            elif workflow_id is not None and verdicts.get(workflow_id) == STOP_AND_REPORT:
                shown = "awaiting-report"
            elif seen is not None and seen.stalled_stages:
                shown = "no-activity"
            if seen is not None:
                hint = "check with %s whether it waits for its report" % seen.status_command
            elif not_started:
                hint = step
        elif state == "ready":
            waiting_on = unmet
            if unmet:
                shown = "blocked"
        elif state == "draft":
            waiting_on = unmet
            if workflow_id is not None:
                notes.append("workflow %s is linked but the task is not confirmed" % workflow_id)

        if state == "ready" or sent_back:
            if current is not None and decision is not None:
                live = len(seen.in_flight) - len(seen.stalled_stages) if seen is not None else 0
                if seen is not None and seen.activity_unknown:
                    held_back = True
                elif seen is not None and live > 0:
                    held_back = True
                    notes.append(
                        "workflow %s still has %s running; wait for it or report it"
                        % (workflow_id, _stages(seen.in_flight))
                    )
                elif seen is not None and seen.stalled_stages:
                    notes.append(
                        "workflow %s has %s in flight with no recent activity (a stopped run, or one "
                        "far past its deadline); dev-orchestra --workflow %s status clears those whose "
                        "process is gone" % (workflow_id, _stages(seen.stalled_stages), workflow_id)
                    )
                else:
                    notes.append(
                        "workflow %s (from before the %s) stays linked; starting makes a new one"
                        % (workflow_id, decision["kind"])
                    )

        human = _ACTIONS.get(shown)
        if shown == "waiting-for-answer":
            human = "answer the plan approval or design questions in workflow %s" % workflow_id
        next_command = None
        if (shown == "ready" or sent_back) and not held_back:
            next_command = "project task start %s --project %s" % (task_id, project.id)
        changed = None
        if state != "draft":
            changed = changed_since_confirmed(record, project.raw.get("%s/%s.md" % (store.TASKS, task_id)))
        views_out.append(
            TaskView(
                id=task_id,
                title=task.title,
                state=state,
                shown=shown,
                depends_on=tuple(task.depends_on),
                waiting_on=waiting_on,
                milestone=task.milestone,
                issue=task.issue,
                decision=decision,
                workflow=view,
                workflows=tuple(
                    str(entry.get("id")) for entry in _entries(record) if isinstance(entry, dict)
                ),
                human=human,
                next_command=next_command,
                hint=hint,
                notes=tuple(notes),
                held_back=held_back,
                changed_since_confirmed=changed,
            )
        )
    return views_out


def next_tasks(tasks: Iterable[TaskView]) -> List[Dict[str, str]]:
    """The tasks that can start now, in id order: ``{task, command}``."""
    return [
        {"task": task.id, "command": task.next_command}
        for task in sorted(tasks, key=lambda task: task.id)
        if task.next_command
    ]


def waiting_on_human(tasks: Iterable[TaskView]) -> List[Dict[str, str]]:
    """The tasks waiting on the user, in id order: ``{task, shown, action}``."""
    return [
        {"task": task.id, "shown": task.shown, "action": task.human}
        for task in sorted(tasks, key=lambda task: task.id)
        if task.human
    ]
