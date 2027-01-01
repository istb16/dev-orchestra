"""What ``project show`` says of a Project (T7).

:func:`overview` gathers it, :func:`render` words it. The state of a task that
is running is read from its worktree while that exists; its Project's record
is never written. Whether an accepted task reached main is asked of git each
time (``project_merged.merged``, which may keep a finding in the 2.0 home). A
``cost`` nobody measured is null, and one that misses something says so.

Every text of ``project.md`` or ``project.json`` is data somebody else wrote:
:func:`overview` puts each through ``console.plain`` before it can reach a
terminal, ``--json`` included.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Sequence

from . import home_state, metrics, project_cost, project_merged, project_store
from . import workspace as ws
from .console import plain
from .project_file import task_name


def overview(project: project_store.Project, store: home_state.Store) -> Dict[str, Any]:
    """``project show``'s payload."""
    found = project_store.states(project, store)
    accepted = any(state.state == project_store.ACCEPTED for state in found.values())
    main = metrics.resolve_main(project.place.root, None) if accepted else (None, None)
    on_main = {task_id: project_merged.merged(project, store, task_id, main) for task_id in found}
    costs = {task_id: project_cost.figures(project, task_id, on_main[task_id]) for task_id in found}
    tasks = [_task(project, task_id, found[task_id], on_main[task_id], costs[task_id]) for task_id in found]
    counts: Dict[str, int] = dict.fromkeys(project_merged.STATES, 0)
    for task in tasks:
        counts[task["state"]] += 1
    warnings = [plain(line) for line in project.warnings]
    for task_id, state in found.items():
        if state.unverified:
            warnings.append("%s: %s" % (task_name(project.id, task_id), state.unverified))
    for task_id, cost in costs.items():
        budget = project_cost.budget_for(project, task_id)
        warnings += project_cost.warnings(task_name(project.id, task_id), cost, budget)
    # A task taken out of the definition once it was rejected cost what it cost.
    removed = [
        task_id
        for task_id in project.record["tasks"]
        if task_id not in found and project_store.items(project.record, task_id, "runs")
    ]
    costs.update({task_id: project_cost.figures(project, task_id) for task_id in removed})
    ran = [task_id for task_id in found if project_store.items(project.record, task_id, "runs")] + removed
    total = project_cost.total(costs, ran)
    if total is not None:
        total["unmeasured"] = [plain(task_name(project.id, task_id)) for task_id in total["unmeasured"]]
        total["removed"] = [plain(task_name(project.id, task_id)) for task_id in removed]
    return {
        "project": project.id,
        "title": project.definition.title if project.definition else "",
        "max_parallel": project.definition.max_parallel if project.definition else None,
        "counts": counts,
        "ready": [task_name(project.id, t) for t, s in found.items() if s.state == project_store.READY],
        "tasks": tasks,
        "cost": total,
        "warnings": warnings,
        "target_usd": metrics.TARGET_USD,
    }


def _task(
    project: project_store.Project,
    task_id: str,
    state: project_store.TaskState,
    on_main: Optional[Dict[str, Any]],
    cost: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    task = project.definition.task(task_id) if project.definition else None
    assert task is not None  # the states are those of the definition's tasks
    runs = project_store.items(project.record, task_id, "runs")
    run = runs[-1] if runs else {}
    proposed = state.state == project_store.DRAFT
    if proposed:
        budget: Any = project_store.proposed_budget(project.place, task)
    else:
        budget = project_cost.budget_for(project, task_id)
    prs = project_store.entry(project.record, task_id).get("prs")
    shown, reason, merged = project_merged.shown(state, on_main)
    return {
        "id": task_name(project.id, task_id),
        "title": task.title,
        "state": shown,
        "reason": reason,
        "merged": merged,
        "waiting_for": [task_name(project.id, needed) for needed in state.waiting_for],
        "depends_on": [task_name(project.id, needed) for needed in task.depends_on],
        "issue": task.issue or None,
        "budget_usd": budget,
        # True for a draft's: what `task confirm` would fix, which nobody has agreed to yet.
        "budget_proposed": proposed,
        "cost": cost,
        "workflow": _text(run.get("workflow")),
        "worktree": _text(run.get("root")),
        "worktree_exists": project_store.run_workspace(project.place, run) is not None if run else None,
        "prs": [plain(url) for url in prs if isinstance(url, str)] if isinstance(prs, list) else [],
        "left": left_items(project, task_id),
    }


def _text(value: Any) -> Optional[str]:
    return plain(value) if isinstance(value, str) else None


def left_items(project: project_store.Project, task_id: str) -> List[Dict[str, Optional[str]]]:
    """The leftover work of ``task_id`` as every command shows it; a field of another shape is null."""
    fields = ("id", "text", "at", "done_at")
    found = project_store.items(project.record, task_id, "left")
    return [{name: _text(item.get(name)) for name in fields} for item in found]


def left_lines(left: Sequence[Dict[str, Optional[str]]]) -> List[str]:
    """:func:`left_items` in words, a line each."""
    return [
        "left over %s%s: %s" % (item["id"], " (done)" if item["done_at"] else "", item["text"])
        for item in left
    ]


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
    lines += ["", _total_line(data["cost"], data["target_usd"])]
    lines += ["warning: %s" % line for line in data["warnings"]]
    return lines


def _total_line(cost: Optional[Dict[str, Any]], target: float) -> str:
    if cost is None:
        return "cost: nothing measured yet; the target is %s a task" % ws.fmt_usd(target)
    spent = project_cost.amount(cost["total_usd"], cost["floor"])
    missing = " (not measured: %s)" % ", ".join(cost["unmeasured"]) if cost["unmeasured"] else ""
    removed = (
        " (with %s, no longer in the definition)" % ", ".join(cost["removed"]) if cost["removed"] else ""
    )
    return "cost: %s in all%s%s; the target is %s a task through merge" % (
        spent,
        removed,
        missing,
        ws.fmt_usd(target),
    )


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
    if task["cost"] is not None:
        lines.append("    " + project_cost.describe(task["cost"], task["budget_usd"]))
    lines += ["    pull request: %s" % url for url in task["prs"]]
    lines += ["    " + line for line in left_lines(task["left"])]
    return lines
