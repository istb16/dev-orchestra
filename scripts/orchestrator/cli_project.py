"""``project``: a goal broken into tasks, and what each task is waiting for (experimental, #435).

``project init`` and ``project task new`` write a Project's definition;
``project list`` and ``project show`` only read. ``project task start``,
``link`` and ``report`` (#436) are in ``cli_project_task``, and the human
decisions (#437) in ``cli_project_decide``; ``cli.py`` registers both under
the ``task`` group this module returns. None of them writes a workflow's files, and the
global ``--workflow`` is not used: the Project is chosen with
``--project``, or is the only one there is.

A workflow ``project task start`` linked that has not run yet
(``project_state.not_started_candidates``) is not drift: ``list`` and
``show`` pass those to ``project_drift.check``, and ``show`` marks its view
``not_started``, from the same input and condition.
"""

from __future__ import annotations

import argparse
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from . import atomic_file, project_guide
from . import config as config_mod
from . import project_drift as drift_mod
from . import project_metrics as metrics_mod
from . import project_state as state_mod
from . import project_store as store
from . import project_workflows as workflows_mod
from . import workspace as ws
from .cli_args import _add_command_group, _add_json_flag
from .cli_common import _emit_json, _err, _load_lenient, _out

plain = state_mod.plain


# --------------------------------------------------------------------------- loading


def _start(args: argparse.Namespace) -> str:
    return getattr(args, "cwd", None) or os.getcwd()


def _paths_validated(args: argparse.Namespace) -> Optional[Tuple[config_mod.LoadedConfig, store.Paths]]:
    """The configuration, validated, and where its Projects are; None (reported) when it is refused.

    For the commands that write: nothing is written under a configuration
    ``config validate`` refuses.
    """
    try:
        loaded = config_mod.load(_start(args))
    except config_mod.ConfigError as exc:
        _err(str(exc))
        return None
    return loaded, store.locate(loaded)


def _paths_lenient(args: argparse.Namespace) -> Tuple[config_mod.LoadedConfig, store.Paths]:
    """The configuration as its files say, for the commands that only read."""
    loaded = _load_lenient(_start(args))
    return loaded, store.locate(loaded)


def _resolve_project(paths: store.Paths, requested: Optional[str]) -> Optional[str]:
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


# --------------------------------------------------------------------------- paths in the output


def _rel(path: Optional[str], root: str) -> Optional[str]:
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


def _relativise(text: str, root: str) -> str:
    """``text`` with each path under ``root`` written relative to it, with ``/``.

    The root counts only when it ends there (or a quote or punctuation follows)
    or a separator follows, so a sibling folder that starts with its name is left
    alone. A path quoted by ``repr`` (the root's backslashes doubled, as on
    Windows) is found too, and only that match is unescaped.
    """
    tail = r"(?:[\\/](?:[^\s'\")]*[^\s'\").,;:])?)?(?![^\\/\s'\").,;:])"
    escaped = root.replace("\\", "\\\\")
    pattern = re.compile(r"(?P<plain>%s)%s" % (re.escape(root), tail))
    if escaped != root:
        pattern = re.compile(
            r"(?P<plain>%s)%s|(?P<esc>%s)%s" % (re.escape(root), tail, re.escape(escaped), tail)
        )

    def relative(match: "re.Match[str]") -> str:
        found = match.group(0)
        if match.groupdict().get("esc") is not None:
            found_path = found.replace("\\\\", "\\")
        else:
            found_path = found
        return _rel(found_path, root) or found

    return pattern.sub(relative, text)


def _built(builder: Any, *ids: str) -> Optional[str]:
    """``builder(*ids)``, or None when a link on the way refuses it."""
    try:
        return builder(*ids)
    except store.ProjectError:
        return None


# --------------------------------------------------------------------------- init


_PROJECT_BODY = "\n## Goal\n\n## Roadmap\n"
_TASK_BODY = "\n## What and why\n\n## Done when\n"


def cmd_project_init(args: argparse.Namespace) -> int:
    found = _paths_validated(args)
    if found is None:
        return 2
    loaded, paths = found
    project_id = args.id
    problem = store.project_id_problem(project_id)
    if problem:
        _err(problem)
        return 2
    if project_id in store.list_projects(paths):
        _err("Project %s already exists" % project_id)
        return 2
    title = args.title if args.title is not None else project_id
    created_at = ws.utcnow()
    try:
        store.write_project(paths, project_id, title, _PROJECT_BODY, created_at=created_at, expected=None)
        definition_dir = paths.definition_dir(project_id)
        project_file = paths.project_file(project_id)
        state_dir = paths.state_dir(project_id)
    except store.ProjectError as exc:
        _err(str(exc))
        return 2
    except atomic_file.Raced:
        _err("%s appeared while it was being written; nothing was changed" % store.PROJECT_FILE)
        return 2
    root = loaded.root
    if paths.definitions_in_workspace:
        _err(
            "note: the definition is in %s/; deleting the workspace (%s) deletes it. Set projects.dir "
            "to keep definitions elsewhere (config set projects.dir <dir>)."
            % (_rel(definition_dir, root), _rel(paths.workspace, root))
        )
    if args.json:
        _emit_json(
            {
                "project": project_id,
                "title": title,
                "created_at": created_at,
                "project_file": _rel(project_file, root),
                "definition_dir": _rel(definition_dir, root),
                "state_dir": _rel(state_dir, root),
                "definitions_in_workspace": paths.definitions_in_workspace,
            }
        )
        return 0
    _out("created Project %s in %s/" % (project_id, _rel(definition_dir, root)))
    _out("add a task with project task new <task-id> --project %s" % project_id)
    _out(project_guide.POINTER)
    return 0


# --------------------------------------------------------------------------- task new


def _unique(values: Optional[List[str]]) -> List[str]:
    seen: List[str] = []
    for value in values or []:
        if value not in seen:
            seen.append(value)
    return seen


def cmd_project_task_new(args: argparse.Namespace) -> int:
    found = _paths_validated(args)
    if found is None:
        return 2
    loaded, paths = found
    project_id = _resolve_project(paths, args.project)
    if project_id is None:
        return 2
    task_id = args.task_id
    problem = store.pair_problem(project_id, task_id)
    if problem:
        _err(problem)
        return 2
    depends = _unique(args.depends_on)
    for dependency in depends:
        problem = store.task_id_problem(dependency)
        if problem:
            _err("--depends-on: %s" % problem)
            return 2
    if task_id in depends:
        _err("task %s cannot depend on itself" % task_id)
        return 2
    project = store.load_project(paths, project_id)
    if project.status != "ok":
        _err(
            "Project %s cannot take a task: its definition is %s; see project show --project %s"
            % (project_id, project.status.replace("_", " "), project_id)
        )
        return 2
    unreadable_tasks = {entry.task for entry in project.unreadable if entry.task} | set(project.omitted)
    try:
        task_file = paths.task_file(project_id, task_id)
        present = os.path.lexists(task_file)
    except store.ProjectError as exc:
        _err(str(exc))
        return 2
    if task_id in project.tasks or task_id in unreadable_tasks or present:
        _err("task %s already exists in Project %s" % (task_id, project_id))
        return 2
    title = args.title if args.title is not None else task_id
    try:
        store.write_task(paths, project_id, task_id, title, _TASK_BODY, depends_on=depends, expected=None)
    except store.ProjectError as exc:
        _err(str(exc))
        return 2
    except atomic_file.Raced:
        _err("tasks/%s.md appeared while it was being written; nothing was changed" % task_id)
        return 2
    undefined = [dep for dep in depends if dep not in project.tasks and dep not in unreadable_tasks]
    if undefined:
        _err(
            "note: %s depends on %s, which %s not defined yet; add it with project task new <task-id>"
            % (task_id, ", ".join(undefined), "is" if len(undefined) == 1 else "are")
        )
    root = loaded.root
    if args.json:
        _emit_json(
            {
                "project": project_id,
                "task": task_id,
                "title": title,
                "depends_on": depends,
                "undefined_dependencies": undefined,
                "task_file": _rel(task_file, root),
            }
        )
        return 0
    _out("created task %s in Project %s (%s)" % (task_id, project_id, _rel(task_file, root)))
    return 0


# --------------------------------------------------------------------------- list


def _unreadable(project: store.Project, state_read: store.StateRead) -> List[store.Unreadable]:
    return drift_mod.unreadable(project, state_read) + state_mod.extra_unreadable(project, state_read)


def cmd_project_list(args: argparse.Namespace) -> int:
    loaded, paths = _paths_lenient(args)
    ids = store.list_projects(paths)
    listed = drift_mod.listed_workflows(paths) if ids else set()
    entries: List[Dict[str, Any]] = []
    for project_id in ids:
        project = store.load_project(paths, project_id)
        state_read = store.read_state(paths, project_id, project.tasks)
        tasks = state_mod.derive(project, state_read, {})
        states: Dict[str, int] = dict.fromkeys(state_mod.STORED, 0)
        for task in tasks:
            states[task.state] += 1
        entries.append(
            {
                "id": project_id,
                "title": project.title,
                "status": project.status,
                "tasks": len(tasks),
                "states": states,
                "drift": len(
                    drift_mod.check(
                        paths,
                        project,
                        state_read,
                        listed,
                        exempt=state_mod.not_started_candidates(project, state_read),
                    )
                ),
                "unreadable": len(_unreadable(project, state_read)),
            }
        )
    root = loaded.root
    if args.json:
        _emit_json(
            {
                "projects": entries,
                "definitions_dir": _rel(_built(paths.definitions_root), root),
                "definitions_in_workspace": paths.definitions_in_workspace,
            }
        )
        return 0
    if not entries:
        _out("no Projects here; create one with project init <id>")
        return 0
    for entry in entries:
        counts = ", ".join("%d %s" % (count, name) for name, count in entry["states"].items() if count)
        line = "%s  %s  [%s]  %d task%s" % (
            entry["id"],
            plain(entry["title"]) or "(no title)",
            entry["status"],
            entry["tasks"],
            "" if entry["tasks"] == 1 else "s",
        )
        if counts:
            line += ": " + counts
        if entry["drift"]:
            line += "; drift %d" % entry["drift"]
        if entry["unreadable"]:
            line += "; unreadable %d" % entry["unreadable"]
        _out(line)
    return 0


# --------------------------------------------------------------------------- show


def _views(
    loaded: config_mod.LoadedConfig,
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


def _drift_json(found: drift_mod.Drift, root: str) -> Dict[str, str]:
    return {
        "kind": found.kind,
        "subject": found.subject,
        "message": _relativise(found.message, root),
        "hint": _relativise(found.hint, root),
    }


def cmd_project_show(args: argparse.Namespace) -> int:
    loaded, paths = _paths_lenient(args)
    project_id = _resolve_project(paths, args.project)
    if project_id is None:
        return 2
    root = loaded.root
    project = store.load_project(paths, project_id)
    state_read = store.read_state(paths, project_id, project.tasks)
    listed = drift_mod.listed_workflows(paths)
    candidates = state_mod.not_started_candidates(project, state_read)
    views = _views(loaded, paths, project, state_read, listed, candidates)
    tasks = state_mod.derive(project, state_read, views)
    metrics = metrics_mod.task_metrics(paths, project, state_read, listed, candidates)
    entries = []
    for task in tasks:
        found = metrics.get(task.id, metrics_mod.NO_METRICS)
        entry = task.as_json()
        entry["metrics"] = found.as_json()
        entry["notes"].extend(found.notes)
        entries.append(entry)
    found_drift = drift_mod.check(paths, project, state_read, listed, exempt=candidates)
    unreadable = _unreadable(project, state_read)
    active = store.read_active(paths)
    payload = {
        "project": project_id,
        "title": project.title,
        "status": project.status,
        "definition_dir": _rel(_built(paths.definition_dir, project_id), root),
        "state_file": _rel(_built(paths.state_path, project_id), root),
        "tasks": entries,
        "outcomes": metrics_mod.outcomes(tasks),
        "next": state_mod.next_tasks(tasks),
        "waiting_on_human": state_mod.waiting_on_human(tasks),
        "unreadable": [
            {"subject": e.subject, "reason": _relativise(e.reason, root), "task": e.task} for e in unreadable
        ],
        "drift": [_drift_json(entry, root) for entry in found_drift],
        "active": {"record": active.record, "problem": active.problem},
    }
    if args.json:
        _emit_json(payload)
        return 0
    for line in _show_lines(payload):
        _out(line)
    _out(project_guide.POINTER)
    return 0


def _task_line(task: Dict[str, Any]) -> List[str]:
    line = "  %s  %s" % (plain(task["id"]), task["shown"])
    if task["title"] and task["title"] != task["id"]:
        line += "  %s" % plain(task["title"])
    workflow = task["workflow"]
    if workflow is not None:
        line += "  workflow %s" % plain(workflow["id"])
    if task["waiting_on"]:
        line += "  waits on: %s" % ", ".join(plain(dep) for dep in task["waiting_on"])
    elif task["hint"]:
        line += "  (%s)" % plain(task["hint"])
    lines = [line]
    for key in ("milestone", "issue"):
        value = task[key]
        if value is not None:
            lines.append("      %s: %s" % (key, plain(value if isinstance(value, str) else str(value))))
    if task["changed_since_confirmed"] is True:
        lines.append("      changed since confirmed (the task file differs from the one confirmed)")
    metrics = task["metrics"]
    if metrics["workflows"] > 0 or metrics["send_backs"] > 0:
        lines.append("      %s" % _metrics_line(metrics))
    if metrics["workflows"] > 0 and (metrics["reviewers"] or not metrics["reviewers_complete"]):
        lines.append("      %s" % _reviewers_line(metrics))
    lines.extend("      note: %s" % plain(note) for note in task["notes"])
    return lines


def _duration(seconds: float) -> str:
    """``45s``, ``12m05s`` or ``1h05m``."""
    whole = int(seconds)
    if whole < 60:
        return "%ds" % whole
    if whole < 3600:
        return "%dm%02ds" % divmod(whole, 60)
    return "%dh%02dm" % (whole // 3600, whole % 3600 // 60)


def _plural(count: int, noun: str) -> str:
    return "%d %s%s" % (count, noun, "" if count == 1 else "s")


def _metrics_line(metrics: Dict[str, Any]) -> str:
    """What a task's workflows cost; a figure that is only a floor ends in ``+``."""
    parts = []
    if metrics["workflows"] > 0:
        parts.append(
            "spent: $%s%s, %s%s tokens, run %s%s over %s"
            % (
                format(metrics["cost_usd"], ",.2f"),
                "" if metrics["priced"] else "+",
                format(metrics["tokens"]["total_tokens"], ","),
                "" if metrics["tokens_complete"] else "+",
                _duration(metrics["run_time_seconds"]),
                "" if metrics["run_time_complete"] else "+",
                _plural(metrics["workflows"], "workflow"),
            )
        )
    if metrics["send_backs"] > 0:
        parts.append(_plural(metrics["send_backs"], "send-back"))
    gaps = []
    if not (metrics["priced"] and metrics["tokens_complete"] and metrics["run_time_complete"]):
        gaps.append("+ incomplete")
    if metrics["from_copy"]:
        gaps.append("from report: %s" % ", ".join(plain(wf_id) for wf_id in metrics["from_copy"]))
    if metrics["unread"]:
        gaps.append("not read: %s" % ", ".join(plain(wf_id) for wf_id in metrics["unread"]))
    line = "; ".join(parts)
    if gaps:
        line += " (%s)" % "; ".join(gaps)
    return line


#: How the reviewers line names each review stage.
_STAGE_LABELS = {"review": "code", "design_review": "design"}


def _reviewers_line(metrics: Dict[str, Any]) -> str:
    """The reviewer runs by stage and role; a count that is only a floor ends in ``+``."""
    rows = metrics["reviewers"]
    if not rows:
        return "reviewers: unknown"
    floor = "" if metrics["reviewers_complete"] else "+"
    stages = []
    for stage, label in _STAGE_LABELS.items():
        counts = [
            "%s %d%s" % (plain(row["role"]), row["runs"], floor) for row in rows if row["stage"] == stage
        ]
        if counts:
            stages.append("%s %s" % (label, ", ".join(counts)))
    return "reviewers: %s" % "; ".join(stages)


def _outcomes_line(outcomes: Dict[str, Any]) -> str:
    line = "Outcomes: %d accepted, %d rejected, " % (outcomes["accepted"], outcomes["rejected"])
    rate = outcomes["success_rate"]
    if rate is None:
        return line + "no success rate yet"
    return line + "success rate %s%%" % format(rate * 100, ".0f")


def _show_lines(payload: Dict[str, Any]) -> List[str]:
    title = plain(payload["title"]) or "(no title)"
    lines = ["Project %s: %s [%s]" % (payload["project"], title, payload["status"])]
    if payload["tasks"]:
        for task in payload["tasks"]:
            lines.extend(_task_line(task))
    else:
        lines.append("  (no tasks)")
    lines.append(_outcomes_line(payload["outcomes"]))
    if payload["next"]:
        lines.append("Next:")
        lines.extend(
            "  %s: %s" % (plain(entry["task"]), plain(entry["command"])) for entry in payload["next"]
        )
    if payload["waiting_on_human"]:
        lines.append("Waiting on you:")
        lines.extend(
            "  %s (%s): %s" % (plain(entry["task"]), entry["shown"], plain(entry["action"]))
            for entry in payload["waiting_on_human"]
        )
    if payload["unreadable"]:
        lines.append("Unreadable:")
        lines.extend(
            "  %s: %s" % (plain(entry["subject"]), plain(entry["reason"])) for entry in payload["unreadable"]
        )
    if payload["drift"]:
        lines.append("Drift:")
        for entry in payload["drift"]:
            lines.append("  %s %s: %s" % (entry["kind"], plain(entry["subject"]), plain(entry["message"])))
            lines.append("    %s" % plain(entry["hint"]))
    return lines


# --------------------------------------------------------------------------- parser


def _add_project_parsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse._SubParsersAction[argparse.ArgumentParser]:
    project_sub = _add_command_group(
        subparsers, "project", "a goal broken into tasks, and what each waits for (experimental)"
    )
    init = project_sub.add_parser("init", help="create a Project's definition")
    init.add_argument("id", help="the project id")
    init.add_argument("--title", default=None, help="its title (default: the id)")
    _add_json_flag(init)
    init.set_defaults(func=cmd_project_init)

    listing = project_sub.add_parser("list", help="every Project here, with its tasks counted by state")
    _add_json_flag(listing)
    listing.set_defaults(func=cmd_project_list)

    show = project_sub.add_parser("show", help="each task's state, what can start next and what waits on you")
    show.add_argument("--project", default=None, help="the project id (default: the only one)")
    _add_json_flag(show)
    show.set_defaults(func=cmd_project_show)

    task_group = project_sub.add_parser("task", help="the tasks of a Project")
    task_sub = task_group.add_subparsers(dest="task_command", required=True)
    new = task_sub.add_parser("new", help="add a task to a Project's definition")
    new.add_argument("task_id", help="the task id")
    new.add_argument("--project", default=None, help="the project id (default: the only one)")
    new.add_argument("--title", default=None, help="its title (default: the id)")
    new.add_argument(
        "--depends-on",
        action="append",
        default=None,
        metavar="TASK",
        help="a task this one waits for; repeat for each",
    )
    _add_json_flag(new)
    new.set_defaults(func=cmd_project_task_new)

    # ``cli.py`` adds start, link and report, and the decisions (``cli_project_decide``),
    # to it: both modules import this one.
    return task_sub
