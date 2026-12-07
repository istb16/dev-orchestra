"""``project task start``, ``link`` and ``report``: tasks and their workflows (experimental, #436).

**start** checks that the task can start, picks ``<project>.<task>-<n>``,
links it (with ``base_commit`` on the first start), takes the active record
and prints how to go on: ``--workflow <id>`` in a new session, and after a
send-back the reason it was given (#437). It makes no
workflow directory. **link** attaches a workflow started by hand. **report**
copies the current workflow's result into ``results[]``, sets
``reported_at`` (the task then awaits acceptance) and releases the active
record.

Refusals exit 2; a task that waits on a human decision exits 8
(``acceptance.EXIT_NOT_ACCEPTED``). None of them writes a workflow's files:
what they decide on is read by ``project_run``, and they write only the
Project's ``state.json`` and ``project-active.json``.

Locks are taken in one order -- ``links_lock``, then the active record's,
then the state's -- and never nested the other way. A lock that is not
acquired refuses (``project_store.LockBusy``); it never writes unlocked.
"""

from __future__ import annotations

import argparse
import copy
import os
import re
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from . import acceptance, atomic_file, project_guide
from . import config as config_mod
from . import project_decide as decide
from . import project_drift as drift_mod
from . import project_run as run
from . import project_state as state_mod
from . import project_store as store
from . import project_workflows as workflows_mod
from . import workspace as ws
from .cli_args import _add_json_flag
from .cli_common import _emit_json, _err, _out
from .cli_project import _paths_validated, _rel, _resolve_project

plain = state_mod.plain

#: What ``--summary`` may not hold, besides a line break: C0, DEL, C1 and the Unicode controls.
_SUMMARY_CONTROL = re.compile(
    r"[\x00-\x1f\x7f-\x9f\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}"
    r"\N{LEFT-TO-RIGHT MARK}\N{RIGHT-TO-LEFT MARK}"
    r"\N{LEFT-TO-RIGHT EMBEDDING}-\N{RIGHT-TO-LEFT OVERRIDE}"
    r"\N{LEFT-TO-RIGHT ISOLATE}-\N{POP DIRECTIONAL ISOLATE}]"
)
_STATE_FAILURES = (store.ProjectError, atomic_file.Raced, OSError)


class _Loaded(NamedTuple):
    loaded: config_mod.LoadedConfig
    paths: store.Paths
    project: store.Project
    task: state_mod.TaskView
    #: The task's record in ``state.json`` as read: what the decision was made on.
    record: Dict[str, Any]


def _load(args: argparse.Namespace) -> Optional[_Loaded]:
    """The Project, the task's state and its record; None (reported) when one cannot be used."""
    found = _paths_validated(args)
    if found is None:
        return None
    loaded, paths = found
    project_id = _resolve_project(paths, args.project)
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
        _err("task %s cannot be read (%s)" % (task_id, plain(reason)))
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
    return _Loaded(loaded, paths, project, task, record)


def _refuse(code: int, message: str) -> int:
    _err(message)
    return code


def _activity(runs: run.LiveRuns, force: bool, notes: List[str]) -> Optional[int]:
    """Refuse a live run, and unknown activity without ``--force``; None to go on.

    With ``--force`` the unknowns go to ``notes`` and to stderr.
    """
    if runs.live:
        for line in runs.live:
            _err(line)
        _err("--force does not override a run that may still be going; wait for it or cancel it")
        return 2
    if runs.unknown:
        for line in runs.unknown:
            _err(("note: %s" % line) if force else line)
        if not force:
            _err("give --force to go on all the same")
            return 2
        notes.extend(runs.unknown)
    return None


def _changed_check(current: Dict[str, Any], record: Dict[str, Any], doing: str) -> None:
    if current != record:
        raise store.ProjectError("the task changed while %s; run the command again" % doing)


def _undo(paths: store.Paths, taken: Optional[store.ActiveTaken]) -> None:
    if taken is None:
        return
    try:
        store.undo_active(paths, taken)
    except (store.ProjectError, atomic_file.Raced, OSError) as exc:
        _err("warning: the active record could not be put back (%s); check %s" % (exc, store.ACTIVE_FILE))


def _update(paths: store.Paths, project_id: str, mutate: Callable[[Dict[str, Any]], None]) -> Optional[str]:
    """``update_state``; the reason it failed, or None."""
    try:
        store.update_state(paths, project_id, mutate)
    except atomic_file.Raced:
        return "%s changed while it was being written; run the command again" % store.STATE_FILE
    except _STATE_FAILURES as exc:
        return str(exc)
    return None


def _git_tree(root: str) -> Optional[int]:
    if not acceptance.working_tree(root):
        return _refuse(2, "git could not read the working tree")
    return None


def _new_entry(wf_id: str, now: str) -> Dict[str, Any]:
    entry = {"id": wf_id, "started_at": now, "current": True}
    problem = state_mod.workflow_entry_problem(entry)
    if problem:
        raise store.ProjectError(problem)
    return entry


def _append_current(record: Dict[str, Any], entry: Dict[str, Any]) -> None:
    for earlier in record.setdefault("workflows", []):
        if isinstance(earlier, dict):
            earlier["current"] = False
    record["workflows"].append(entry)


def _task_record(state: Dict[str, Any], task_id: str) -> Dict[str, Any]:
    return state["tasks"].setdefault(task_id, store.new_task_state())


def _active_json(record: Dict[str, Any], taken: store.ActiveTaken) -> Dict[str, Any]:
    return dict(record, claim=taken.claim)


# --------------------------------------------------------------------------- start


def _dirty_message(changed: List[str]) -> str:
    listed = acceptance.capped(run.shown_paths(changed))
    return (
        "uncommitted changes outside the workspace: %s; commit them (git add -A && git commit), "
        "or stash/clean them (git stash -u)" % ", ".join(plain(path) for path in listed)
    )


def cmd_project_task_start(args: argparse.Namespace) -> int:
    found = _load(args)
    if found is None:
        return 2
    loaded, paths, project, task, record = found
    root, project_id, task_id = loaded.root, project.id, task.id
    now = ws.utcnow()
    verdict = run.startability(task, record, now)
    if not verdict.ok:
        return _refuse(verdict.code, verdict.message)
    first = not record.get("workflows")
    if first:
        tree, changed = run.tree_changes(root, paths)
        if not tree or changed is None:
            return _refuse(2, "git could not read the working tree")
        if changed:
            return _refuse(2, _dirty_message(changed))
    else:
        refused = _git_tree(root)
        if refused is not None:
            return refused
    try:
        n = run.next_workflow_n(project_id, task_id, record.get("workflows") or [], paths.workspace)
    except store.ProjectError as exc:
        return _refuse(2, str(exc))
    wf_id = store.workflow_id(project_id, task_id, n)
    base_commit = acceptance.head_commit(root) if first else record.get("base_commit")
    notes: List[str] = []
    refused = _activity(run.live_runs(paths), args.force, notes)
    if refused is not None:
        return refused
    active = {"project": project_id, "task": task_id, "workflow": wf_id}
    try:
        taken = store.take_active(paths, active)
    except (store.ProjectError, atomic_file.Raced, OSError) as exc:
        return _refuse(2, str(exc))

    def mutate(state: Dict[str, Any]) -> None:
        current = _task_record(state, task_id)
        _changed_check(current, record, "starting")
        if first:
            current["base_commit"] = base_commit
        _append_current(current, _new_entry(wf_id, now))

    failure = _update(paths, project_id, mutate)
    if failure is not None:
        _undo(paths, taken)
        return _refuse(2, failure)
    steps = [
        'Continue in a new session; give every command --workflow %s (see "Continuing in a new session" '
        "in references/workflow.md)." % wf_id,
        "When it is done: dev-orchestra project task report %s --project %s "
        '[--summary "<one line>"] [--pr <url>]' % (task_id, project_id),
    ]
    send_back, send_back_notes = _send_back(task, record, wf_id, steps)
    notes.extend(send_back_notes)
    if args.json:
        _emit_json(
            {
                "project": project_id,
                "task": task_id,
                "workflow": wf_id,
                "n": n,
                "base_commit": base_commit,
                "first_start": first,
                "active": _active_json(active, taken),
                "steps": steps,
                "notes": notes,
                "send_back": send_back,
            }
        )
        return 0
    _out(
        "Linked workflow %s to task %s (Project %s); the active record is held by %s/%s."
        % (wf_id, task_id, project_id, project_id, task_id)
    )
    for line in steps:
        _out(line)
    for note in send_back_notes:
        _out("note: %s" % plain(note))
    _out(project_guide.POINTER)
    return 0


def _send_back(
    task: state_mod.TaskView, record: Dict[str, Any], wf_id: str, steps: List[str]
) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """After a send-back, ``{note, at, by}`` and notes on what was left out; the reason's step goes first.

    ``(None, [])`` for any other start.
    """
    current, _ = state_mod.current_entry(record)
    if task.decision is None or not run._fresh_send_back(task.decision, current):
        return None, []
    send_back, notes = decide.send_back_view(task.decision)
    if send_back["note"] is not None:
        steps.insert(
            0,
            "Sent back at %s: %s -- put this reason into the next request (design request or "
            "implementation request) of workflow %s." % (plain(send_back["at"]), send_back["note"], wf_id),
        )
    return send_back, notes


# --------------------------------------------------------------------------- link


def _link_problem(found: _Loaded, wf_id: str, listed: Any) -> str:
    """Why ``wf_id`` cannot be linked to the task, from what is known before any lock; or ""."""
    problem = store.workflow_ref_problem(wf_id)
    if problem:
        return problem
    if wf_id not in listed:
        return (
            "workflow %s is not in the workspace (dev-orchestra workflow list shows those there are)" % wf_id
        )
    if workflows_mod.linked_folder(found.paths, wf_id):
        return "workflow %s is reached through a link" % wf_id
    split = store.split_workflow_id(wf_id)
    if split is not None and split[:2] != (found.project.id, found.task.id):
        return "workflow %s names task %s of Project %s, not task %s of Project %s" % (
            wf_id,
            split[1],
            split[0],
            found.task.id,
            found.project.id,
        )
    current, _ = state_mod.current_entry(found.record)
    if current is not None and current.get("id") == wf_id:
        return "workflow %s is already the current workflow of task %s" % (wf_id, found.task.id)
    return ""


def _elsewhere(paths: store.Paths, wf_id: str) -> str:
    """Why ``wf_id`` is linked already, or cannot be known not to be; or ""."""
    try:
        other = run.linked_elsewhere(paths, wf_id)
    except store.ProjectError as exc:
        return str(exc)
    if other is not None:
        return "workflow %s is linked to task %s of Project %s" % (wf_id, other[1], other[0])
    return ""


def cmd_project_task_link(args: argparse.Namespace) -> int:
    found = _load(args)
    if found is None:
        return 2
    loaded, paths, project, task, record = found
    root, project_id, task_id = loaded.root, project.id, task.id
    wf_id = args.workflow_id
    now = ws.utcnow()
    problem = _link_problem(found, wf_id, drift_mod.listed_workflows(paths))
    if problem:
        return _refuse(2, problem)
    verdict = run.link_verdict(task, now)
    if not verdict.ok:
        return _refuse(verdict.code, verdict.message)
    refused = _git_tree(root)
    if refused is not None:
        return refused
    problem = _elsewhere(paths, wf_id)
    if problem:
        return _refuse(2, problem)
    first = not record.get("workflows")
    base_commit = acceptance.head_commit(root) if first else record.get("base_commit")
    draft = task.state == "draft"
    notes: List[str] = []
    refused = _activity(run.live_runs(paths), args.force, notes)
    if refused is not None:
        return refused
    active = {"project": project_id, "task": task_id, "workflow": wf_id}
    taken: Optional[store.ActiveTaken] = None

    def mutate(state: Dict[str, Any]) -> None:
        current = _task_record(state, task_id)
        _changed_check(current, record, "linking")
        for other_id, other in sorted(state["tasks"].items()):
            for entry in other.get("workflows") or []:
                if isinstance(entry, dict) and entry.get("id") == wf_id:
                    raise store.ProjectError(
                        "workflow %s is linked to task %s of Project %s" % (wf_id, other_id, project_id)
                    )
        if first:
            current["base_commit"] = base_commit
        _append_current(current, _new_entry(wf_id, now))

    try:
        with store.links_lock(paths):
            problem = _elsewhere(paths, wf_id)
            if problem:
                return _refuse(2, problem)
            if not draft:
                taken = store.take_active(paths, active)
            failure = _update(paths, project_id, mutate)
            if failure is not None:
                _undo(paths, taken)
                return _refuse(2, failure)
    except (store.ProjectError, atomic_file.Raced, OSError) as exc:
        return _refuse(2, str(exc))
    if draft:
        notes.append(
            "task %s is not confirmed: the workflow is linked, and the active record is not taken" % task_id
        )
    state = "draft" if draft else "running"
    if args.json:
        _emit_json(
            {
                "project": project_id,
                "task": task_id,
                "workflow": wf_id,
                "state": state,
                "base_commit": base_commit,
                "active": _active_json(active, taken) if taken is not None else None,
                "notes": notes,
            }
        )
        return 0
    line = "Linked workflow %s to task %s (Project %s); the task is %s" % (wf_id, task_id, project_id, state)
    if taken is not None:
        line += ", and the active record is held by %s/%s" % (project_id, task_id)
    _out(line + ".")
    for note in notes:
        _out("note: %s" % plain(note))
    return 0


# --------------------------------------------------------------------------- report


def _summary_problem(summary: str) -> str:
    if "\n" in summary or "\r" in summary:
        return "--summary must be one line"
    if len(summary) > store.SUMMARY_MAX:
        return "--summary is longer than %d characters" % store.SUMMARY_MAX
    if _SUMMARY_CONTROL.search(summary):
        return "--summary holds a control character"
    return ""


def cmd_project_task_report(args: argparse.Namespace) -> int:
    found = _load(args)
    if found is None:
        return 2
    loaded, paths, project, task, record = found
    project_id, task_id = project.id, task.id
    now = ws.utcnow()
    verdict = run.report_readiness(task, record, drift_mod.listed_workflows(paths), paths, now)
    if not verdict.ok or verdict.workflow is None:
        return _refuse(verdict.code or 2, verdict.message)
    wf_id = verdict.workflow
    summary = args.summary
    if summary is not None:
        problem = _summary_problem(summary)
        if problem:
            return _refuse(2, problem)
    if args.pr is not None:
        problem = store.pr_url_problem(args.pr)
        if problem:
            return _refuse(2, "--pr: %s" % problem)
    notes: List[str] = []
    refused = _activity(run.live_runs(paths, [wf_id]), args.force, notes)
    if refused is not None:
        return refused
    try:
        copied, copy_notes = run.result_copy(
            loaded, paths, wf_id, record.get("base_commit", run.NOT_RECORDED)
        )
    except store.ProjectError as exc:
        return _refuse(2, str(exc))
    notes.extend(copy_notes)
    result: Dict[str, Any] = {
        "workflow": wf_id,
        "copied_at": now,
        "pr_url": args.pr,
        "summary": ws.redact(summary) if summary else None,
        "summary_author": "model" if summary else None,
    }
    result.update(copied)

    def mutate(state: Dict[str, Any]) -> None:
        current_record = _task_record(state, task_id)
        _changed_check(current_record, record, "reporting")
        current, _ = state_mod.current_entry(current_record)
        if current is None or current.get("id") != wf_id or "reported_at" in current:
            raise store.ProjectError("the task changed while reporting; run the command again")
        current["reported_at"] = now
        problem = state_mod.workflow_entry_problem(current)
        if problem:
            raise store.ProjectError(problem)
        current_record.setdefault("results", []).append(result)

    failure = _update(paths, project_id, mutate)
    if failure is not None:
        return _refuse(2, failure)
    released = False
    try:
        released = store.release_active(paths, project_id, task_id) == "released"
        if not released:
            notes.append(
                "the active record is not held by %s/%s; it is left as it is" % (project_id, task_id)
            )
    except Exception as exc:  # the result is recorded either way
        active = _rel(os.path.join(paths.workspace, store.ACTIVE_FILE), loaded.root)
        _err(
            "warning: the result is recorded; delete %s (it still names %s/%s) to free the checkout (%s)"
            % (active, project_id, task_id, exc)
        )
    if args.json:
        _emit_json(
            {
                "project": project_id,
                "task": task_id,
                "workflow": wf_id,
                "result": result,
                "active_released": released,
                "notes": notes,
            }
        )
        return 0
    _out(
        "Reported workflow %s for task %s (Project %s); the task awaits acceptance."
        % (wf_id, task_id, project_id)
    )
    if result["changed_files_total"] is not None:
        _out("Changed files: %d" % result["changed_files_total"])
    if released:
        _out("The active record is released.")
    for note in notes:
        _out("note: %s" % plain(note))
    return 0


# --------------------------------------------------------------------------- parser


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("task_id", help="the task id")
    parser.add_argument("--project", default=None, help="the project id (default: the only one)")


def _force(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--force",
        action="store_true",
        help="go on when whether a workflow still runs cannot be read (never over a live run)",
    )


def add_task_parsers(task_sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """``project task start``, ``link`` and ``report``, under ``project task``."""
    start = task_sub.add_parser("start", help="link a new workflow to a task and take the active record")
    _common(start)
    _force(start)
    _add_json_flag(start)
    start.set_defaults(func=cmd_project_task_start)

    link = task_sub.add_parser("link", help="attach a workflow started by hand to a task")
    _common(link)
    link.add_argument("workflow_id", metavar="workflow", help="the workflow id")
    _force(link)
    _add_json_flag(link)
    link.set_defaults(func=cmd_project_task_link)

    report = task_sub.add_parser(
        "report", help="copy the current workflow's result; the task then awaits acceptance"
    )
    _common(report)
    report.add_argument("--summary", default=None, help="one line on what was done")
    report.add_argument("--pr", default=None, help="the pull request's URL")
    _force(report)
    _add_json_flag(report)
    report.set_defaults(func=cmd_project_task_report)
