"""Where the orchestrator reads how to run a Project: the pointer lines (experimental, #438).

``references/project.md`` is the orchestrator's guide to running a Project.
``project init``, ``project show`` and ``project task start`` end their text
with ``POINTER``; ``status`` adds one line, ``LINKED_LINE`` or
``COUNT_LINE``, only once the workspace has a Project. None of them is in any
``--json`` output.

``status_line`` only reads -- no workflow file, no Project file, no
``projects/`` folder -- and never fails ``status``: the line is only a hint,
so any error gives no line. ``linked_task`` skips a Project whose ``state.json`` cannot be read
instead of raising, so one unreadable Project never hides a link another
one holds. ``project_run.linked_elsewhere`` is strict on purpose: ``project
task link`` must refuse when whether a workflow is linked is not known, while
``status`` only names a guide.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Tuple

from . import project_store as store

if TYPE_CHECKING:  # pragma: no cover
    from .config import LoadedConfig

GUIDE = "references/project.md"
#: The last line of ``project init``, ``project show`` and ``project task start``.
POINTER = "How to run a Project: %s" % GUIDE
#: ``status`` for a workflow linked to a task: the Project and the task.
LINKED_LINE = "Project: %s, task %s -- how to run it: " + GUIDE
#: ``status`` for any other workflow, once the workspace has a Project.
COUNT_LINE = "Projects: %d (project show) -- how to run them: " + GUIDE


def linked_task(paths: store.Paths, workflow_id: str) -> Optional[Tuple[str, str]]:
    """``(project, task)`` of the first task that links ``workflow_id``, current or earlier; or None.

    A Project whose state cannot be read is skipped, and so is a task key
    that is not a task id. Read-only.
    """
    for project_id in store.list_projects(paths):
        try:
            read = store.read_state(paths, project_id)
        except (store.ProjectError, OSError, ValueError):
            continue
        if read.problem:
            continue
        for task_id, record in sorted((read.data.get("tasks") or {}).items()):
            if store.task_id_problem(task_id) or not isinstance(record, dict):
                continue
            for entry in record.get("workflows") or []:
                if isinstance(entry, dict) and entry.get("id") == workflow_id:
                    return project_id, task_id
    return None


def status_line(loaded: "LoadedConfig", workflow_id: str) -> Optional[str]:
    """The line ``status`` adds, or None when the workspace has no Project or it cannot be read."""
    try:
        paths = store.locate(loaded)
        projects = store.list_projects(paths)
        if not projects:
            return None
        if not store.workflow_ref_problem(workflow_id):
            found = linked_task(paths, workflow_id)
            if found is not None:
                return LINKED_LINE % found
        return COUNT_LINE % len(projects)
    except Exception:  # only a hint: status must not fail for it
        return None
