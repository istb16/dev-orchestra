"""What a Project's tasks cost, against the budget each was confirmed with (T7).

Two figures per task, both ``metrics.cost_window``'s over every workflow of
the task, its follow-ups included:

* *through merge*, once the task is on main: the one the target is about;
* the *total*, which the budget and the Project's own sum are about.

A run whose worktree is there is read from it, any other from the
``snapshot`` :func:`refresh` keeps in ``runs[]``. A figure that misses
something -- a run nobody priced, a workflow that can no longer be read -- is
a *floor*, and every text says "at least"; a task with no design run measured
has no figure at all.

:func:`refresh` is called at the end of ``interventions.conclude``, the one
place the foreground commands and the detached workers share. It only ever
warns: a budget stops nothing.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from . import home_state, metrics, project_store, tasks
from . import workflow as workflow_mod
from . import workspace as ws
from .console import err, plain
from .project_file import task_name

#: How long :func:`refresh` waits for a command that holds the Project's lock.
_TRIES = 20
_PAUSE = 0.1

#: What the ledger may hold beyond the run log before a figure counts as a floor: rounding only.
_ROUNDING_USD = 0.001


# --------------------------------------------------------------------------- the figures


def budget_for(project: project_store.Project, task_id: str) -> Optional[float]:
    """The budget the last confirmation of ``task_id`` fixed; None when there is none."""
    found = (project_store.last_confirm(project, task_id) or {}).get("budget_usd")
    return float(found) if ws.is_number(found) else None


def _member(project: project_store.Project, task_id: str, run: Dict[str, Any]) -> Optional[tasks.Member]:
    """``run``'s workflow with what its cost is read from; None when nothing is left to read."""
    workspace = project_store.run_workspace(project.place, run)
    state = workspace.read_state() if workspace is not None else None
    if not isinstance(state, dict) or not state.get("events"):
        state = run.get("snapshot")
    if not isinstance(state, dict):
        return None
    name = task_name(project.id, task_id)
    where = workspace or ws.Workspace(project.place.root, project.place.container)
    return tasks.Member(str(run.get("workflow")), where, project_store.costs_of(state), name, {}, "")


def figures(
    project: project_store.Project, task_id: str, merged: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, Any]]:
    """``{total_usd, total_floor, through_merge_usd, through_merge_floor}``; None when nothing is measured.

    ``merged`` is ``project_accept.merged``'s finding. The figure through
    merge is null until the task is merged.
    """
    runs = project_store.items(project.record, task_id, "runs")
    found = [_member(project, task_id, run) for run in runs]
    group = [member for member in found if member is not None]
    total = metrics.cost_window(group, None)
    if total["cost_label"] == metrics.NO_DESIGN_RUN:
        return None
    missing = len(group) < len(found) or total["unattributed"] > _ROUNDING_USD
    data: Dict[str, Any] = {
        "total_usd": total["cost_usd"],
        "total_floor": missing or total["cost_label"] != "complete",
        "through_merge_usd": None,
        "through_merge_floor": None,
    }
    if merged is not None and merged["merged"]:
        through = metrics.cost_window(group, merged["at"])
        data["through_merge_usd"] = through["cost_usd"]
        data["through_merge_floor"] = missing or through["cost_label"] != "complete"
    return data


def amount(usd: float, floor: bool) -> str:
    """A figure in words: ``at least`` when it is a floor."""
    return ("at least " if floor else "") + ws.fmt_usd(usd)


def describe(cost: Optional[Dict[str, Any]], budget: Optional[float]) -> str:
    """Both figures of a task and what each is held against, in words."""
    if cost is None:
        return "cost: not measured"
    parts = []
    if cost["through_merge_usd"] is not None:
        shown = amount(cost["through_merge_usd"], cost["through_merge_floor"])
        parts.append("%s through merge (target %s)" % (shown, ws.fmt_usd(metrics.TARGET_USD)))
    against = " (budget %s)" % ws.fmt_usd(budget) if budget is not None else ""
    parts.append("%s in all%s" % (amount(cost["total_usd"], cost["total_floor"]), against))
    return "cost: " + ", ".join(parts)


def crossed(cost: Optional[Dict[str, Any]], budget: Optional[float]) -> Dict[str, bool]:
    """Whether the total is over the budget, and over twice the budget."""
    total = cost["total_usd"] if cost is not None else 0.0
    return {
        "over": budget is not None and total > budget,
        "double": budget is not None and total > 2 * budget,
    }


def warnings(name: str, cost: Optional[Dict[str, Any]], budget: Optional[float]) -> List[str]:
    """What to say of a task over its budget: one line, or none."""
    found = crossed(cost, budget)
    if cost is None or budget is None or not found["over"]:
        return []
    spent = amount(cost["total_usd"], cost["total_floor"])
    if found["double"]:
        text = "%s cost %s, more than twice its budget of %s: consider splitting what is left of it"
    else:
        text = "%s cost %s, over its budget of %s"
    return [text % (name, spent, ws.fmt_usd(budget))]


def total(costs: Dict[str, Optional[Dict[str, Any]]], ran: List[str]) -> Optional[Dict[str, Any]]:
    """The Project's sum over the tasks in ``ran``: ``{total_usd, floor, unmeasured}``; None for no figure.

    A task that ran and has no figure makes the sum a floor.
    """
    measured = [cost for cost in costs.values() if cost is not None]
    if not measured:
        return None
    unmeasured = [name for name in ran if costs.get(name) is None]
    return {
        "total_usd": round(sum(cost["total_usd"] for cost in measured), 6),
        "floor": bool(unmeasured) or any(cost["total_floor"] for cost in measured),
        "unmeasured": unmeasured,
    }


# --------------------------------------------------------------------------- the refresh


def refresh(workspace: ws.Workspace) -> None:
    """Bring what the Project keeps of ``workspace``'s workflow up to date, and warn of a budget just crossed.

    Its ``runs[].snapshot``, the branch in the registry when the worktree is
    registered for this workflow (a follow-up's never is), and ``warned``,
    which is what makes each warning come once. Nothing for a workflow of no
    Project, and nothing while a scope stop is recorded: no git may run then.
    The caller answers for whatever this raises.
    """
    name, _link, _problem = workflow_mod.read_task(workspace.dir, workspace.workflow)
    project_id, dot, task_id = name.partition(".")
    if not dot or not workspace.workflow.startswith(name + "-"):
        return
    store = home_state.open_store(workspace.root)
    if home_state.read_stop(store) is not None or workspace.read_state().get("scope_stop"):
        return
    place = project_store.locate(workspace.root)
    if not project_store.is_project(place, project_id):
        return
    entry = home_state.worktree(store, workspace.root)
    if entry is not None and entry["workflow"] == workspace.workflow:
        _code, out, _err = ws.git(["symbolic-ref", "-q", "--short", "HEAD"], workspace.root)
        home_state.set_worktree_branch(store, workspace.root, out.strip())  # "" on a detached HEAD

    def change(project: project_store.Project) -> List[str]:
        return [*project.warnings, *_refreshed(project, task_id, workspace)]

    said: List[str] = []
    for attempt in range(1, _TRIES + 1):
        try:
            said = project_store.update(place, store, project_id, change)
            break
        except project_store.ProjectBusy:
            if attempt == _TRIES:
                raise
            time.sleep(_PAUSE)
    for line in said:
        err("warning: %s" % plain(line))


def _refreshed(project: project_store.Project, task_id: str, workspace: ws.Workspace) -> List[str]:
    """Update ``task_id``'s entry in place; the warnings not given yet."""
    runs = project_store.items(project.record, task_id, "runs")
    own = next((run for run in runs if run.get("workflow") == workspace.workflow), None)
    name = task_name(project.id, task_id)
    if own is None:
        raise project_store.ProjectError("%s has no run %s on record" % (name, workspace.workflow))
    own["snapshot"] = project_store.snapshot(workspace)
    cost, budget = figures(project, task_id), budget_for(project, task_id)
    entry = project_store.entry(project.record, task_id)
    before = entry.get("warned")
    before = before if isinstance(before, dict) else {}
    now = crossed(cost, budget)
    entry["warned"] = now
    new = any(now[key] and not before.get(key) for key in now)
    return warnings(name, cost, budget) if new else []
