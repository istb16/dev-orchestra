"""The workflows of a container, grouped by the task they are linked to (T3 plan, section 6).

One place enumerates them, so ``start`` (is this workflow initial or post-
acceptance?), ``report metrics`` and ``doctor`` agree on what a task's
workflows are and on when one counts as accepted.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, NamedTuple, Sequence

from . import acceptance as acceptance_mod
from . import cast as cast_mod
from . import pipeline
from . import workflow as workflow_mod
from . import workspace as ws


class Member(NamedTuple):
    """One workflow of a task, as read from its directory."""

    workflow: str
    workspace: ws.Workspace
    state: Dict[str, Any]
    task: str
    link: Dict[str, Any]
    #: Why ``task.json`` was refused, "" when it was not.
    problem: str


def members(root: str, container: str) -> List[Member]:
    """Every 2.0 workflow in ``container``, with its task.

    Only directories with 2.0's marker: 1.x puts its workflows at the same
    path, and they are no task's.
    """
    found: List[Member] = []
    for name in workflow_mod.names(container):
        directory = workflow_mod.workflow_dir(container, name)
        if not os.path.isfile(os.path.join(directory, ws.WORKFLOW_MARKER)):
            continue
        workspace = ws.Workspace(root, container, name)
        state = workspace.read_state()
        if not isinstance(state, dict):
            state = {}
        task, link, problem = workflow_mod.read_task(directory, name)
        found.append(Member(name, workspace, state, task, link, problem))
    return found


def by_task(found: Sequence[Member]) -> Dict[str, List[Member]]:
    """``found`` grouped by task, the tasks sorted by name."""
    grouped: Dict[str, List[Member]] = {}
    for member in found:
        grouped.setdefault(member.task, []).append(member)
    return {task: grouped[task] for task in sorted(grouped)}


def is_task(member: Member) -> bool:
    """Whether the workflow is a task's; a range review's or a release sweep's is not."""
    cast = ws.read_json(cast_mod.cast_path(member.workspace), {})
    return not isinstance(cast, dict) or cast_mod.kind_of(cast) == pipeline.TASK


def is_accepted(member: Member) -> bool:
    """Whether the workflow recorded an acceptance, with a usable tree or not."""
    return isinstance(member.state.get(acceptance_mod.STAGE), dict)
