"""A Project's tasks as ``project show`` sees them, with each current workflow read (experimental).

``project_state`` derives a task's state and reads no files; this reads
the workflow folders that derivation is given. Read-only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Set

from . import project_drift as drift_mod
from . import project_state as state_mod
from . import project_store as store
from . import project_workflows as workflows_mod

if TYPE_CHECKING:  # pragma: no cover
    from .config import LoadedConfig


def workflow_views(
    loaded: LoadedConfig,
    paths: store.Paths,
    project: store.Project,
    state_read: store.StateRead,
    listed: Any,
    candidates: Dict[str, str],
) -> Dict[str, workflows_mod.WorkflowView]:
    views: Dict[str, workflows_mod.WorkflowView] = {}
    tasks = state_read.data.get("tasks") or {}
    for task_id in sorted(project.tasks):
        current, _ = state_mod.current_entry(tasks.get(task_id) or {})
        if current is None:
            continue
        wf_id = current.get("id")
        if isinstance(wf_id, str) and wf_id not in views:
            view = workflows_mod.read(loaded, paths, wf_id, listed)
            # The drift exemption's own input and condition, so the two always agree.
            if candidates.get(task_id) == wf_id and wf_id not in listed:
                view = view._replace(not_started=True)
            views[wf_id] = view
    return views


class Board(NamedTuple):
    """Every task's view, and what it was derived from."""

    #: The workflows in the workspace.
    listed: Set[str]
    #: ``project_state.not_started_candidates``.
    candidates: Dict[str, str]
    tasks: List[state_mod.TaskView]


def board(
    loaded: LoadedConfig, paths: store.Paths, project: store.Project, state_read: store.StateRead
) -> Board:
    """Every task's view, each current workflow read as ``project show`` reads it."""
    listed = drift_mod.listed_workflows(paths)
    candidates = state_mod.not_started_candidates(project, state_read)
    views = workflow_views(loaded, paths, project, state_read, listed, candidates)
    return Board(listed, candidates, state_mod.derive(project, state_read, views))
