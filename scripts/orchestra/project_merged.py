"""Whether an accepted task of a Project is merged (T7).

Derived each time from the task's latest accept decision, in the main
checkout: it does not need the worktree. A finding is kept in the 2.0 home
(``metrics.write_cache``) and nowhere in the Project.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from . import acceptance as acceptance_mod
from . import containment, home_state, metrics, project_store, tasks
from . import workflow as workflow_mod
from . import workspace as ws
from .project_file import task_name

#: Every state a task is shown in: the records' own, and the one git tells (:func:`shown`).
STATES = (*project_store.STATES, metrics.MERGED)


def merged(
    project: project_store.Project,
    store: home_state.Store,
    task_id: str,
    main: Optional[Tuple[Optional[str], Optional[str]]] = None,
) -> Optional[Dict[str, Any]]:
    """Whether the change last accepted for ``task_id`` was brought onto main; None while it is not accepted.

    ``metrics``' finding (``merged, reason, sha, at, source, tree``), kept in
    the home's cache. The exact content is looked for first, then a merge of
    the change that would do nothing (``containment.carried_by``). An older
    acceptance never counts. ``main`` is ``metrics.resolve_main``'s answer
    when the caller has it already.
    """
    decision = project_store.last_accept(project, task_id)
    if decision is None:
        return None
    root, name = project.place.root, task_name(project.id, task_id)
    ref, commit = main if main is not None else metrics.resolve_main(root, None)
    try:
        workflow = workflow_mod.normalise(str(decision.get("workflow") or ""))
    except workflow_mod.WorkflowError:
        workflow = name  # it only says which folder's records are no part of the change
    workspace = ws.Workspace(root, project.place.container, workflow)
    base, tree, at = decision.get("base_sha"), decision.get("tree"), decision.get("at")
    state = {acceptance_mod.STAGE: {"tree": tree, "accepted_at": at}}
    link = {"task": name, "kind": workflow_mod.TASK_INITIAL, "base_sha": base, "linked_at": at}
    member = tasks.Member(workflow, workspace, state, name, link, "")
    found = metrics.merged_of(root, store, name, [member], ref, commit, True)
    if found["merged"] or commit is None or not isinstance(base, str) or not isinstance(tree, str):
        return found
    if not ws.is_tree_id(base) or not ws.is_tree_id(tree):
        return found
    base_tree = acceptance_mod.resolve_tree(root, base)
    touched = acceptance_mod.diff_paths(root, base_tree, tree) if base_tree else None
    if not touched:
        return found
    paths = acceptance_mod.outside_workspace(workspace, touched)
    carrier, cut = containment.carried_by(root, base, tree, commit, paths)
    if carrier is None:
        return dict(found, reason=metrics.NOT_FOUND_WITHIN % cut, capped=True) if cut else found
    when, source = metrics.merged_at(root, carrier, ref, commit, base)
    found = {"merged": True, "reason": "", "sha": carrier, "at": when, "source": source, "tree": tree}
    metrics.write_cache(store, name, found, ref)
    return found


def shown(
    state: project_store.TaskState, on_main: Optional[Dict[str, Any]]
) -> Tuple[str, str, Optional[Dict[str, Any]]]:
    """``(state, reason, merged)`` of a task as every command shows it: one of :data:`STATES`.

    ``on_main`` is :func:`merged`'s finding. ``merged`` is the commit that
    brought the change onto main, and when; None while the task is not merged.
    """
    if on_main is None:
        return state.state, state.reason, None
    if on_main["merged"]:
        return metrics.MERGED, state.reason, {"sha": on_main["sha"], "at": on_main["at"]}
    # Any reason but the plain one: main could not be searched through.
    reason = state.reason if on_main["reason"] == metrics.UNMERGED else on_main["reason"]
    return state.state, reason, None
