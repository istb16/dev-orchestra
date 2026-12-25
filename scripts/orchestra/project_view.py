"""What ``project show`` says of a Project (T7).

:func:`overview` gathers it, :func:`render` words it. The state of a task that
is running is read from its worktree while that exists; its Project's record
is never written. What a task cost and whether it reached main are not
measured here yet: ``cost`` is null, never a figure that reads as one.

Every text of ``project.md`` or ``project.json`` is data somebody else wrote:
:func:`overview` puts each through ``console.plain`` before it can reach a
terminal, ``--json`` included.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from . import home_state, metrics, project_store
from . import workspace as ws
from .console import plain
from .project_file import task_name


def overview(project: project_store.Project, store: home_state.Store) -> Dict[str, Any]:
    """``project show``'s payload."""
    found = project_store.states(project, store)
    counts: Dict[str, int] = dict.fromkeys(project_store.STATES, 0)
    for state in found.values():
        counts[state.state] += 1
    warnings = [plain(line) for line in project.warnings]
    for task_id, state in found.items():
        if state.unverified:
            warnings.append("%s: %s" % (task_name(project.id, task_id), state.unverified))
    return {
        "project": project.id,
        "title": project.definition.title if project.definition else "",
        "max_parallel": project.definition.max_parallel if project.definition else None,
        "counts": counts,
        "ready": [task_name(project.id, t) for t, s in found.items() if s.state == project_store.READY],
        "tasks": [_task(project, task_id, state) for task_id, state in found.items()],
        "cost": None,
        "warnings": warnings,
        "target_usd": metrics.TARGET_USD,
    }


def _task(project: project_store.Project, task_id: str, state: project_store.TaskState) -> Dict[str, Any]:
    task = project.definition.task(task_id) if project.definition else None
    assert task is not None  # the states are those of the definition's tasks
    runs = project_store.items(project.record, task_id, "runs")
    run = runs[-1] if runs else {}
    proposed = state.state == project_store.DRAFT
    if proposed:
        budget: Any = project_store.proposed_budget(project.place, task)
    else:
        budget = (project_store.last_confirm(project, task_id) or {}).get("budget_usd")
    prs = project_store.entry(project.record, task_id).get("prs")
    return {
        "id": task_name(project.id, task_id),
        "title": task.title,
        "state": state.state,
        "reason": state.reason,
        "waiting_for": [task_name(project.id, needed) for needed in state.waiting_for],
        "depends_on": [task_name(project.id, needed) for needed in task.depends_on],
        "issue": task.issue or None,
        "budget_usd": budget if ws.is_number(budget) else None,
        # True for a draft's: what `task confirm` would fix, which nobody has agreed to yet.
        "budget_proposed": proposed,
        "cost": None,
        "workflow": _text(run.get("workflow")),
        "worktree": _text(run.get("root")),
        "worktree_exists": project_store.run_workspace(project.place, run) is not None if run else None,
        "prs": [plain(url) for url in prs if isinstance(url, str)] if isinstance(prs, list) else [],
        "left": [_left(item) for item in project_store.items(project.record, task_id, "left")],
    }


def _text(value: Any) -> Optional[str]:
    return plain(value) if isinstance(value, str) else None


def _left(item: Dict[str, Any]) -> Dict[str, Any]:
    return {name: _text(item.get(name)) for name in ("id", "text", "at", "done_at")}


def render(data: Dict[str, Any]) -> List[str]:
    """The payload in words, a line each."""
    shown = ", ".join("%d %s" % (count, state) for state, count in data["counts"].items() if count)
    tasks = ws.plural(len(data["tasks"]), "task")
    lines = [
        "project %s: %s" % (data["project"], data["title"]),
        "%s (%s); at most %d at a time" % (tasks, shown, data["max_parallel"]),
        "ready: %s" % (", ".join(data["ready"]) or "none"),
        "",
    ]
    for task in data["tasks"]:
        lines += _task_lines(task)
    lines += ["", "cost: not measured here yet; the target is %s a task" % ws.fmt_usd(data["target_usd"])]
    lines += ["warning: %s" % line for line in data["warnings"]]
    return lines


def _task_lines(task: Dict[str, Any]) -> List[str]:
    state = task["state"] + (" (%s)" % task["reason"] if task["reason"] else "")
    lines = ["%s  %s  %s" % (task["id"], state, task["title"])]
    about = []
    if task["issue"]:
        about.append("issue %s" % task["issue"])
    if task["budget_usd"] is not None:
        proposed = " (proposed)" if task["budget_proposed"] else ""
        about.append("budget %s%s" % (ws.fmt_usd(task["budget_usd"]), proposed))
    if task["workflow"]:
        about.append("workflow %s" % task["workflow"])
    if task["worktree"]:
        gone = "" if task["worktree_exists"] else " (gone)"
        about.append("worktree %s%s" % (task["worktree"].replace(os.sep, "/"), gone))
    if about:
        lines.append("    " + ", ".join(about))
    lines += ["    pull request: %s" % url for url in task["prs"]]
    lines += [
        "    left over %s%s: %s" % (item["id"], " (done)" if item["done_at"] else "", item["text"])
        for item in task["left"]
    ]
    return lines
