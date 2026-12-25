"""``project save``, ``project show`` and ``task confirm`` (T7).

None of them belongs to a workflow: they are never observed, propose nothing
and leave the records of the workflow they are run from alone. Each exits 0,
or 2 for a refusal that wrote nothing.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import home_state, project_file, project_store, project_view, stage_gate
from . import workspace as ws
from .console import emit_json, out, plain
from .project_file import task_name
from .project_store import ProjectError
from .stage_context import Context, redaction_refused, refuse, store_of

EXIT_OK = 0
EXIT_REFUSED = stage_gate.EXIT_REFUSED


def _refused(message: Any) -> int:
    return refuse(stage_gate.Refusal(EXIT_REFUSED, str(message)))


def _plain(warnings: Sequence[str]) -> List[str]:
    """What loading a Project found wrong, to be said now: the write that follows records it anew."""
    return [plain(line) for line in warnings]


def _say_warnings(payload: Dict[str, Any]) -> None:
    for line in payload["warnings"]:
        out("warning: %s" % line)


# --------------------------------------------------------------------------- project save


def save(ctx: Context, file: str) -> int:
    """``project save --file F``: create the Project ``F`` defines, or replace its definition."""
    try:
        text = project_file.normalised(_read(file))
    except (OSError, UnicodeDecodeError) as exc:
        return _refused("--file cannot be read: %s" % exc)
    refused = redaction_refused(text)
    if refused is not None:
        return refused
    try:
        definition = project_file.parse(text)
    except project_file.ProjectFileError as exc:
        return _refused(exc)
    problems = project_file.validate(definition)
    if problems:
        return _refused("\n".join(problems))
    store = store_of(ctx)
    try:
        place = project_store.locate(ctx.root)
        with project_store.locked(place, definition.id):
            created = not project_store.exists(place, definition.id)
            if created:
                before = None
            else:
                before = project_store.load(place, store, definition.id, usable=False)
                _keep_started(before, definition, text)
            _no_live_run(place, store)
            project = before or project_store.create(place, store, definition.id)
            changed = _changed(before.definition if before else None, definition)
            saved = project_store.save_definition(project, store, definition, text)
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)
    found = project_store.states(saved, store)
    budgets = {
        task_name(saved.id, task.id): project_store.proposed_budget(place, task)
        for task in definition.tasks
        if found[task.id].state == project_store.DRAFT
    }
    payload: Dict[str, Any] = {
        "project": saved.id,
        "created": created,
        "changed": [task_name(saved.id, task) for task in changed],
        "drafts": list(budgets),
        # What `task confirm` would fix: the human is shown it first.
        "budgets": budgets,
        "max_parallel": definition.max_parallel,
        "warnings": _plain(project_store.save_warnings(before, text)) if before else [],
    }
    if ctx.as_json:
        emit_json(payload)
        return EXIT_OK
    out("project %s %s: %s" % (saved.id, "created" if created else "saved", definition.title))
    out("changed: %s" % (", ".join(payload["changed"]) or "nothing"))
    if budgets:
        out("to confirm (`task confirm`, on the human's words):")
        for name, budget in budgets.items():
            out("  %s, proposed budget %s" % (name, ws.fmt_usd(budget)))
        out("at most %d at a time" % definition.max_parallel)
    _say_warnings(payload)
    return EXIT_OK


def _read(file: str) -> str:
    if file == "-":
        return sys.stdin.buffer.read().decode("utf-8")
    with open(file, "rb") as handle:
        return handle.read().decode("utf-8")


def _no_live_run(place: project_store.Place, store: home_state.Store) -> None:
    """Refuse while a run is live whose guard watches ``project.md`` and would take the save for the role's.

    A guarded run watches its checkout and its workspace container
    (``stage_runner.protected_baseline``), and its live marker names both. A
    marker that lacks either, as an older version wrote it, may be such a run.
    """
    main, ours = os.path.realpath(place.root), os.path.realpath(place.container)
    for marker in home_state.live_markers(store):
        root, container = marker.get("root"), marker.get("container")
        if not (isinstance(root, str) and root and isinstance(container, str) and container):
            where = "in a checkout it does not name"
        elif os.path.normcase(root) == os.path.normcase(main):
            where = "in the main checkout"
        elif _overlap(container, ours):
            where = "in a checkout that shares this workspace"
        else:
            continue
        raise ProjectError(
            "a run is live %s (%s, pid %s), and may watch %s: wait for it, then save again"
            % (where, marker.get("stage"), marker.get("pid"), project_store.DEFINITION_FILE)
        )


def _overlap(one: str, other: str) -> bool:
    """Whether two resolved directories are the same, or one lies in the other."""
    same = os.path.normcase(one) == os.path.normcase(other)
    return same or bool(ws.inside_root(one, other) or ws.inside_root(other, one))


def _keep_started(project: project_store.Project, definition: project_file.Definition, text: str) -> None:
    """Refuse a definition, written as ``text``, that changes or drops a started task.

    A task is held to what the human last confirmed, never to ``project.md``
    on disk, which may be edited or gone. One this home has no confirmation
    of can be held to nothing, so it refuses every save but the one that only
    restores what ``project.json`` records: ``task confirm`` may need that first.
    """
    problems = []
    restores = project_store.restores(project, text)
    for task_id in project.record["tasks"]:
        if not project_store.started(project, task_id):
            continue
        name = plain(task_name(project.id, task_id))  # a key of a file anybody can edit
        after = definition.task(task_id)
        if after is None:
            problems.append("%s has started, so it cannot be removed" % name)
            continue
        confirmed = project_store.last_confirm(project, task_id)
        if confirmed is None:
            if not restores:
                first = "" if project.saved else ", once the definition last saved is saved here unchanged"
                problems.append(
                    "%s has started, and this 2.0 home has no confirmation of it to hold its section to: "
                    "use the home that confirmed it, or have the human confirm it again here with "
                    "`task confirm %s`%s" % (name, name, first)
                )
        elif confirmed.get("own_sha256") != project_file.own_sha(after):
            problems.append("%s has started, so its own section and settings cannot change" % name)
    if problems:
        raise ProjectError("\n".join(problems))


def _changed(before: Optional[project_file.Definition], after: project_file.Definition) -> List[str]:
    """The tasks whose confirmed content differs between the two, those added or dropped included."""
    old = {task.id: project_file.content_sha(before, task) for task in before.tasks} if before else {}
    new = {task.id: project_file.content_sha(after, task) for task in after.tasks}
    every = [*new, *(task_id for task_id in old if task_id not in new)]
    return [task_id for task_id in every if old.get(task_id) != new.get(task_id)]


# --------------------------------------------------------------------------- project show


def show(ctx: Context, project_id: Optional[str]) -> int:
    """``project show [ID]``: where each task is. Takes no lock and writes nothing."""
    store = store_of(ctx)
    try:
        place = project_store.locate(ctx.root)
        project = project_store.load(place, store, project_id or _only(ctx, place, store))
        data = project_view.overview(project, store)
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)
    if ctx.as_json:
        emit_json(data)
    else:
        for line in project_view.render(data):
            out(line)
    return EXIT_OK


def _only(ctx: Context, place: project_store.Place, store: home_state.Store) -> str:
    """The Project meant when none is named: the one of this worktree's task, else the only one."""
    found = project_store.names(place)
    registered = home_state.worktree(store, ctx.root)
    if registered is not None and registered["project"] in found:
        return registered["project"]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ProjectError("there is no Project here: `project save --file F` makes one")
    raise ProjectError("name the Project: %s" % ", ".join(found))


# --------------------------------------------------------------------------- task confirm


def confirm(ctx: Context, ids: Sequence[str], project_id: Optional[str], note: Any) -> int:
    """``task confirm [ID…] [--project P] --note W``: the human's yes to tasks as they are defined.

    Every draft, or the tasks named that are not accepted yet, all or none.
    It fixes each one's budget, and the Project's ``max_parallel``.
    """
    store = store_of(ctx)
    refusal = stage_gate.human_gate_refusal(store, note)
    if refusal:
        return refuse(refusal)
    refused = redaction_refused(note)
    if refused is not None:
        return refused
    if any("\ud800" <= char <= "\udfff" for char in note):
        return _refused("--note is not valid UTF-8 on the command line")
    try:
        project_id, tasks = _named(ids, project_id)
        place = project_store.locate(ctx.root)
        found = project_id or _only(ctx, place, store)
        payload = project_store.update(
            place, store, found, lambda project: _confirm(project, store, tasks, str(note))
        )
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)
    if ctx.as_json:
        emit_json(payload)
        return EXIT_OK
    out("project %s: %s confirmed" % (payload["project"], ws.plural(len(payload["confirmed"]), "task")))
    for name in payload["confirmed"]:
        out("  %s, budget %s" % (name, ws.fmt_usd(payload["budgets"][name])))
    out("at most %d at a time" % payload["max_parallel"])
    _say_warnings(payload)
    return EXIT_OK


def _named(ids: Sequence[str], project_id: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """The one Project ``ids`` and ``--project`` name, and the task ids in it."""
    projects = [project_id] if project_id else []
    tasks: List[str] = []
    for name in ids:
        try:
            project, task = project_file.split_task_name(name)
        except project_file.ProjectFileError as exc:
            raise ProjectError(str(exc)) from None
        projects.append(project)
        if task not in tasks:
            tasks.append(task)
    if len(set(projects)) > 1:
        raise ProjectError("one command confirms tasks of one Project: %s" % ", ".join(sorted(set(projects))))
    return (projects[0] if projects else None), tasks


def _confirm(
    project: project_store.Project, store: home_state.Store, tasks: Sequence[str], note: str
) -> Dict[str, Any]:
    definition = project.definition
    assert definition is not None  # ``project_store.load`` refuses a Project without one
    if not project.saved:
        raise ProjectError(
            "%s is not the definition last saved under this 2.0 home, so the human may not have seen what it "
            "says: run `project save` with the definition they agreed to, then confirm"
            % project.place.definition_path(project.id)
        )
    found = project_store.states(project, store)
    unknown = [task_name(project.id, task) for task in tasks if task not in found]
    if unknown:
        raise ProjectError("no such task: %s" % ", ".join(unknown))
    accepted = [task_name(project.id, task) for task in tasks if found[task].state == project_store.ACCEPTED]
    if accepted:
        raise ProjectError("accepted already: %s" % ", ".join(accepted))
    chosen = list(tasks) or [task for task, state in found.items() if state.state == project_store.DRAFT]
    if not chosen:
        raise ProjectError("project %s has no draft to confirm" % project.id)
    budgets: Dict[str, float] = {}
    for task_id in chosen:
        task = definition.task(task_id)
        assert task is not None  # it has a state, so it is in the definition
        budget = project_store.proposed_budget(project.place, task)
        budgets[task_name(project.id, task_id)] = budget
        project_store.add_decision(
            project,
            store,
            task_id,
            project_store.CONFIRM,
            note,
            content_sha256=project_file.content_sha(definition, task),
            own_sha256=project_file.own_sha(task),
            budget_usd=budget,
            max_parallel=definition.max_parallel,
        )
    return {
        "project": project.id,
        "confirmed": list(budgets),
        "budgets": budgets,
        "max_parallel": definition.max_parallel,
        "warnings": _plain(project.warnings),
    }
