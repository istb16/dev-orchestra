"""What the ``project`` commands share (experimental): loading, refusing and writing a task's state.

``cli_project``, ``cli_project_task`` and ``cli_project_decide`` call these;
none of them imports another's private names. Every message a command
prints that is its own stays in its module.
"""

from __future__ import annotations

import argparse
import copy
import os
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple

from . import atomic_file
from . import config as config_mod
from . import project_state as state_mod
from . import project_store as store
from .cli_common import _err

_STATE_FAILURES = (store.ProjectError, atomic_file.Raced, OSError)


# --------------------------------------------------------------------------- loading


def start(args: argparse.Namespace) -> str:
    return getattr(args, "cwd", None) or os.getcwd()


def paths_validated(args: argparse.Namespace) -> Optional[Tuple[config_mod.LoadedConfig, store.Paths]]:
    """The configuration, validated, and where its Projects are; None (reported) when it is refused.

    For the commands that write: nothing is written under a configuration
    ``config validate`` refuses.
    """
    try:
        loaded = config_mod.load(start(args))
    except config_mod.ConfigError as exc:
        _err(str(exc))
        return None
    return loaded, store.locate(loaded)


def resolve_project(paths: store.Paths, requested: Optional[str]) -> Optional[str]:
    """The Project to work on: ``requested``, or the only one there is; None (reported) otherwise."""
    known = store.list_projects(paths)
    if requested:
        problem = store.project_id_problem(requested)
        if problem:
            _err(problem)
            return None
        if requested not in known:
            listed = ", ".join(known) if known else "none; create one with project init <id>"
            _err("no Project %s here (known: %s)" % (requested, listed))
            return None
        return requested
    if not known:
        _err("no Project here: create one with project init <id>")
        return None
    if len(known) > 1:
        _err("several Projects here (%s): name one with --project <id>" % ", ".join(known))
        return None
    return known[0]


class Loaded(NamedTuple):
    loaded: config_mod.LoadedConfig
    paths: store.Paths
    project: store.Project
    task: state_mod.TaskView
    #: The task's record in ``state.json`` as read: what the decision was made on.
    record: Dict[str, Any]


def load_task(args: argparse.Namespace) -> Optional[Loaded]:
    """The Project, the task's state and its record; None (reported) when one cannot be used."""
    found = paths_validated(args)
    if found is None:
        return None
    loaded, paths = found
    project_id = resolve_project(paths, args.project)
    if project_id is None:
        return None
    task_id = args.task_id
    problem = store.pair_problem(project_id, task_id)
    if problem:
        _err(problem)
        return None
    project = store.load_project(paths, project_id)
    if project.status != "ok":
        _err(
            "Project %s cannot be worked on: its definition is %s; see project show --project %s"
            % (project_id, project.status.replace("_", " "), project_id)
        )
        return None
    unreadable = [entry for entry in project.unreadable if entry.task == task_id]
    if unreadable or task_id in project.omitted:
        reason = unreadable[0].reason if unreadable else "not read"
        _err("task %s cannot be read (%s)" % (task_id, state_mod.plain(reason)))
        return None
    if task_id not in project.tasks:
        _err("no task %s in Project %s" % (task_id, project_id))
        return None
    state_read = store.read_state(paths, project_id, project.tasks)
    if state_read.problem:
        _err("%s; it is left as it is" % state_read.problem)
        return None
    [task] = [view for view in state_mod.derive(project, state_read, {}) if view.id == task_id]
    record = copy.deepcopy(state_read.data["tasks"].get(task_id) or store.new_task_state())
    return Loaded(loaded, paths, project, task, record)


# --------------------------------------------------------------------------- refusing and writing


def refuse(code: int, message: str) -> int:
    _err(message)
    return code


def changed_check(current: Dict[str, Any], record: Dict[str, Any], doing: str) -> None:
    if current != record:
        raise store.ProjectError("the task changed while %s; run the command again" % doing)


def update(paths: store.Paths, project_id: str, mutate: Callable[[Dict[str, Any]], None]) -> Optional[str]:
    """``update_state``; the reason it failed, or None."""
    try:
        store.update_state(paths, project_id, mutate)
    except atomic_file.Raced:
        return "%s changed while it was being written; run the command again" % store.STATE_FILE
    except _STATE_FAILURES as exc:
        return str(exc)
    return None


def task_record(state: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    return state["tasks"].setdefault(task_id, store.new_task_state())


def claimed_active(found: Loaded) -> Tuple[Optional[Dict[str, Any]], str]:
    """The active record this task holds now, as read before the write, and why it could not be read."""
    try:
        read = store.read_active(found.paths)
    except Exception as exc:  # reported with the release
        return None, str(exc)
    record = read.record
    if record is None or (record["project"], record["task"]) != (found.project.id, found.task.id):
        return None, read.problem
    return record, ""


# --------------------------------------------------------------------------- paths in the output


def rel(path: Optional[str], root: str) -> Optional[str]:
    """``path`` relative to ``root`` with ``/``; as it is when it is outside the repository."""
    if path is None:
        return None
    try:
        relative = os.path.relpath(path, root)
    except ValueError:  # another drive on Windows
        return path
    if os.path.isabs(relative) or relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return path
    return relative.replace(os.sep, "/")


def active_file_shown(paths: store.Paths, root: str) -> Optional[str]:
    """``project-active.json`` as a warning names it: relative to ``root`` when it is inside."""
    return rel(os.path.join(paths.workspace, store.ACTIVE_FILE), root)


# --------------------------------------------------------------------------- parser


def add_task_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("task_id", help="the task id")
    parser.add_argument("--project", default=None, help="the project id (default: the only one)")
