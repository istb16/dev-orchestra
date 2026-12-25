"""Where a Project's definition and its local state disagree (experimental, #434).

Read-only. Each ``Drift`` says what disagrees and how to settle it; nothing
here settles it. A ``state.json`` that cannot be read is not drift: it is
reported as unreadable (``unreadable``), and the state-based checks are
skipped, since the defaults stand in for it.

A current workflow that is not in the workspace is ``MISSING_WORKFLOW``,
except for the exact ``(task, workflow)`` pairs the caller passes as
``exempt``: those ``project_state.not_started_candidates`` gives, a workflow
``project task start`` reserved (``reserved: true``) that has not run yet.
A workflow attached with ``project task link`` existed when it was linked,
so its folder going missing is drift. A ``done`` or ``rejected`` task needs
its workflow no more: a folder removed after that is not drift.
"""

from __future__ import annotations

import os
from typing import Dict, Iterable, List, Mapping, NamedTuple, Optional, Set, Tuple

from . import project_state as state_mod
from . import project_store as store
from . import workflow as workflow_mod

MISSING_WORKFLOW = "missing_workflow"
MISSING_DEPENDENCY = "missing_dependency"
CYCLE = "cycle"
DEFINITIONS_NOT_FOUND = "definitions_not_found"
DEFINED_TWICE = "defined_twice"
TASK_NOT_IN_DEFINITION = "task_not_in_definition"


class Drift(NamedTuple):
    kind: str
    #: The task, the workflow, or the Project, the drift is about.
    subject: str
    message: str
    #: What the user can do about it; never empty.
    hint: str


def listed_workflows(paths: store.Paths) -> Set[str]:
    """The workflow ids in the workspace, for ``check``. Read-only; nothing inside them is read."""
    return set(workflow_mod.names(paths.workspace))


def unreadable(project: store.Project, state_read: store.StateRead) -> List[store.Unreadable]:
    """What could not be read: the definition's files, then ``state.json``."""
    found = list(project.unreadable)
    if state_read.problem:
        found.append(store.Unreadable(store.STATE_FILE, state_read.problem))
    return found


def check(
    paths: store.Paths,
    project: store.Project,
    state_read: store.StateRead,
    workflow_ids: Iterable[str],
    *,
    exempt: Optional[Mapping[str, str]] = None,
) -> List[Drift]:
    """Every disagreement between ``project``'s definition, its local state and the workspace.

    ``exempt`` maps a task to the one workflow id whose absence is not drift.
    """
    found: List[Drift] = []
    found.extend(_definition_place(paths, project, state_read))
    unreadable_tasks = {entry.task for entry in project.unreadable if entry.task} | set(project.omitted)
    found.extend(_missing_dependencies(project, unreadable_tasks))
    found.extend(_cycles(project))
    if not state_read.problem:
        found.extend(_state_drift(project, state_read, set(workflow_ids), unreadable_tasks, exempt or {}))
    return found


def _definition_place(paths: store.Paths, project: store.Project, state_read: store.StateRead) -> List[Drift]:
    found: List[Drift] = []
    if project.status == "missing" and state_read.exists:
        where = "projects.dir (%s)" % paths.projects_dir if paths.projects_dir else "the workspace"
        found.append(
            Drift(
                DEFINITIONS_NOT_FOUND,
                project.id,
                "Project %s has local state but no project.md in %s" % (project.id, where),
                "restore the definition there, or delete %s if the Project is gone"
                % os.path.join(paths.workspace, store.PROJECTS, project.id),
            )
        )
    if paths.projects_dir is not None:
        try:
            copy = os.path.join(paths.state_dir(project.id), store.PROJECT_FILE)
            definition = paths.project_file(project.id)
        except store.ProjectError:
            return found
        # projects.dir naming the workspace's own folder: the copy is the definition.
        places = [os.path.normcase(os.path.realpath(path)) for path in (copy, definition)]
        if places[0] != places[1] and os.path.lexists(copy):
            found.append(
                Drift(
                    DEFINED_TWICE,
                    project.id,
                    "Project %s is defined in projects.dir and in the workspace too" % project.id,
                    "the definition in projects.dir is used; delete %s and its tasks/ folder" % copy,
                )
            )
    return found


def _missing_dependencies(project: store.Project, unreadable_tasks: Set[str]) -> List[Drift]:
    found: List[Drift] = []
    for task_id, task in sorted(project.tasks.items()):
        for dependency in task.depends_on:
            if dependency in project.tasks or dependency in unreadable_tasks:
                continue
            found.append(
                Drift(
                    MISSING_DEPENDENCY,
                    task_id,
                    "task %s depends on %s, which is not defined" % (task_id, dependency),
                    "add tasks/%s.md, or remove %s from depends_on in tasks/%s.md"
                    % (dependency, dependency, task_id),
                )
            )
    return found


def _cycles(project: store.Project) -> List[Drift]:
    """At least one cycle in each tangle of defined tasks, starting at its smallest id.

    A task already searched is not entered again, so a second cycle through
    it shows up once the first is settled.
    """
    edges: Dict[str, List[str]] = {
        task_id: [dep for dep in task.depends_on if dep in project.tasks]
        for task_id, task in project.tasks.items()
    }
    seen: Set[Tuple[str, ...]] = set()
    cycles: List[Tuple[str, ...]] = []
    done: Set[str] = set()
    for start in sorted(edges):
        if start in done:
            continue
        # Iterative depth-first search: a branch can be hundreds of tasks deep.
        stack: List[Tuple[str, int]] = [(start, 0)]
        on_path: List[str] = [start]
        on_path_set: Set[str] = {start}
        while stack:
            node, index = stack[-1]
            if index < len(edges[node]):
                stack[-1] = (node, index + 1)
                nxt = edges[node][index]
                if nxt in on_path_set:
                    cycle = on_path[on_path.index(nxt) :]
                    smallest = cycle.index(min(cycle))
                    rotated = tuple(cycle[smallest:] + cycle[:smallest])
                    if rotated not in seen:
                        seen.add(rotated)
                        cycles.append(rotated)
                elif nxt not in done:
                    stack.append((nxt, 0))
                    on_path.append(nxt)
                    on_path_set.add(nxt)
            else:
                stack.pop()
                on_path.pop()
                on_path_set.discard(node)
                done.add(node)
    return [
        Drift(
            CYCLE,
            cycle[0],
            "tasks depend on each other in a cycle: %s" % " -> ".join((*cycle, cycle[0])),
            "remove one of these depends_on entries so the tasks can be put in order",
        )
        for cycle in cycles
    ]


def _state_drift(
    project: store.Project,
    state_read: store.StateRead,
    listed: Set[str],
    unreadable_tasks: Set[str],
    exempt: Mapping[str, str],
) -> List[Drift]:
    found: List[Drift] = []
    tasks = state_read.data.get("tasks") or {}
    for task_id in sorted(state_read.stored):
        # Only a definition known to be read in full can say a task is absent from it.
        if (
            project.status == "ok"
            and not any(entry.subject == store.MORE_TASKS for entry in project.unreadable)
            and task_id not in project.tasks
            and task_id not in unreadable_tasks
        ):
            found.append(
                Drift(
                    TASK_NOT_IN_DEFINITION,
                    task_id,
                    "task %s has local state but is not in the definition" % task_id,
                    "restore tasks/%s.md, or leave the state be if the task was removed on purpose" % task_id,
                )
            )
        record = tasks.get(task_id, {})
        if state_mod.finished(record):
            continue  # nothing runs in its workflow again, and ``project task start`` refuses it
        # Only the entry ``current_entry`` picks can be exempt; another marked current stays drift.
        candidate = state_mod.current_entry(record)[0] if task_id in exempt else None
        for entry in record.get("workflows", []):
            workflow = entry.get("id")
            # A superseded workflow may be removed on purpose; only the current one is expected.
            if entry.get("current") is True and workflow not in listed:
                if entry is candidate and exempt.get(task_id) == workflow:
                    continue  # linked by ``project task start`` and not started yet
                found.append(
                    Drift(
                        MISSING_WORKFLOW,
                        task_id,
                        "task %s links workflow %s, which is not in the workspace" % (task_id, workflow),
                        "the workflow's folder was removed; start the task again to make a new one",
                    )
                )
    return found
