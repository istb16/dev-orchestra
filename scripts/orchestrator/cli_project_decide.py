"""``project task confirm / accept / reject / send-back / hold / resume`` (experimental, #437).

Each command records one decision in one locked ``update_state`` write: it
rewrites ``tasks.<id>.decision`` and appends the same entry to
``decision_history``, and the task moves to the state that decision gives
(``project_decide.TO``). Nothing else is written but the active record,
which accept, reject and hold release when this task holds it, after the
state lock is let go. No workflow file is ever written; ``workflow
accept`` is read, never run.

The checks come in one order: the arguments and ``--note``; the Project
and the task (``cli_project_task._load``); an unattended run, refused with
8 before any state check; the transition; the clock; for accept, its own
checks (``project_decide.accept_verdict``). Inside the lock the task must
be as read, accept checks again (``recheck_accept``), and the decision must
land in the state the table says. These commands keep records; they do not
authorize anyone.
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Dict, List, Optional, Tuple

from . import approval_auto
from . import project_decide as decide
from . import project_drift as drift_mod
from . import project_state as state_mod
from . import project_store as store
from . import workspace as ws
from .cli_args import _add_json_flag
from .cli_common import _emit_json, _err, _out
from .cli_project import _rel, _views
from .cli_project_task import _changed_check, _common, _load, _Loaded, _refuse, _task_record, _update

plain = state_mod.plain

#: The commands that release the active record when this task holds it.
_RELEASES = ("accept", "reject", "hold")


def _steps(command: str, task_id: str, project_id: str, wf_id: Optional[str]) -> List[str]:
    start = "dev-orchestra project task start %s --project %s" % (task_id, project_id)
    if command in ("confirm", "resume"):
        return ["Start it: %s" % start]
    if command == "send-back":
        return ["Start it again: %s; the reason given goes into the next request." % start]
    if command == "hold":
        return [
            "When it can go on: dev-orchestra project task resume %s --project %s" % (task_id, project_id)
        ]
    if command == "reject":
        return [
            "Resume it (dev-orchestra project task resume %s --project %s), or leave it."
            % (task_id, project_id)
        ]
    return [
        "Review the tasks that depend on it (dependents) before starting them.",
        "Before merging, check the merged revision: dev-orchestra --workflow %s workflow check-accepted <rev>"
        % wf_id,
    ]


def _record_value(
    command: str, found: _Loaded, current: Optional[Dict[str, Any]], tree: Optional[str], notes: List[str]
) -> Any:
    """What the entry records besides the decision: the task file's hash, or the reported tree.

    ``ProjectError`` when the task file's bytes were not read.
    """
    task_id = found.task.id
    if decide.RECORDS[command] == "task_hash":
        raw = found.project.raw.get("%s/%s.md" % (store.TASKS, task_id))
        if raw is None:
            raise store.ProjectError("task %s: the task file cannot be read" % task_id)
        return state_mod.task_file_hash(raw)
    if command == "accept":
        return tree
    wf_id = str(current["id"]) if current is not None else None
    report = decide.last_report(found.record, wf_id)
    reported = report.get("tree") if report is not None else None
    if isinstance(reported, str) and not store.commit_id_problem(reported):
        return reported
    notes.append("the report of workflow %s holds no valid tree; the send-back records none" % wf_id)
    return None


def _claimed(found: _Loaded) -> Tuple[Optional[Dict[str, Any]], str]:
    """The active record this task holds now, as read before the decision, and why it could not be read."""
    try:
        read = store.read_active(found.paths)
    except Exception as exc:  # reported with the release
        return None, str(exc)
    record = read.record
    if record is None or (record["project"], record["task"]) != (found.project.id, found.task.id):
        return None, read.problem
    return record, ""


def _release(found: _Loaded, claimed: Tuple[Optional[Dict[str, Any]], str], notes: List[str]) -> bool:
    """Release the claimed record only: a newer record of this task (another claim) is left as it is."""
    project_id, task_id = found.project.id, found.task.id
    record, unreadable = claimed
    if record is None and not unreadable:
        return False
    try:
        if record is None:
            raise store.ProjectError("%s; it is left as it is" % unreadable)
        return store.release_active(found.paths, project_id, task_id, expected=record) == "released"
    except Exception as exc:  # the decision is recorded either way
        active = _rel(os.path.join(found.paths.workspace, store.ACTIVE_FILE), found.loaded.root)
        warning = (
            "the decision is recorded; the active record could not be released (%s): "
            "delete %s if it still names %s/%s" % (exc, active, project_id, task_id)
        )
        _err("warning: %s" % warning)
        notes.append(warning)
        return False


def _after(found: _Loaded, written: Dict[str, Any]) -> List[state_mod.TaskView]:
    """Every task's view from the state written, the workflows read as ``project show`` reads them."""
    project = found.project
    state_read = store.StateRead(written, "", True, frozenset(written.get("tasks") or {}))
    listed = drift_mod.listed_workflows(found.paths)
    candidates = state_mod.not_started_candidates(project, state_read)
    views = _views(found.loaded, found.paths, project, state_read, listed, candidates)
    return state_mod.derive(project, state_read, views)


def _decide(args: argparse.Namespace, command: str) -> int:
    note = getattr(args, "note", None)
    problem = decide.note_problem(note, command in decide.NOTE_REQUIRED)
    if problem:
        return _refuse(2, "--note: %s" % problem)
    found = _load(args)
    if found is None:
        return 2
    project_id, task, record = found.project.id, found.task, found.record
    task_id = task.id
    if approval_auto.unattended():
        return _refuse(
            8,
            "not recording %s for task %s: this run is unattended (CI or DEV_ORCHESTRA_UNATTENDED); "
            "the task stays waiting on a human" % (command, task_id),
        )
    verdict = decide.transition_verdict(command, task, record)
    if not verdict.ok:
        return _refuse(verdict.code, verdict.message)
    current, _ = state_mod.current_entry(record)
    now = ws.utcnow()
    refused = decide.clock_verdict(task.decision, current, now)
    if refused is not None:
        return _refuse(refused.code, refused.message)
    notes: List[str] = []
    tree: Optional[str] = None
    root = found.loaded.root
    if command == "accept":
        verdict, tree, _, accept_notes = decide.accept_verdict(
            found.paths, root, drift_mod.listed_workflows(found.paths), task, record, project_id
        )
        if not verdict.ok:
            return _refuse(verdict.code, verdict.message)
        if task.changed_since_confirmed:
            notes.append("the task file has changed since task %s was confirmed" % task_id)
        notes.extend(accept_notes)
    ignored = state_mod.decision_problem(record.get("decision"))
    if ignored:
        notes.append("the earlier decision was ignored (%s) and is replaced" % ignored)
    try:
        recorded = _record_value(command, found, current, tree, notes)
    except store.ProjectError as exc:
        return _refuse(2, str(exc))
    by = decide.decided_by()
    if by == "model":
        notes.append(
            "recorded as by: model, since a host session variable is set; by is a label, not an authorization"
        )
    wf_id = str(current["id"]) if current is not None else None
    entry = decide.history_entry(command, now, by, note, recorded, wf_id)
    problem = decide.history_problem(entry)
    if problem:
        return _refuse(2, "the decision cannot be recorded: %s" % problem)
    written: List[Dict[str, Any]] = []
    claimed = _claimed(found) if command in _RELEASES else (None, "")

    def mutate(state: Dict[str, Any]) -> None:
        stored = _task_record(state, task_id)
        _changed_check(stored, record, "deciding")
        if command == "accept" and wf_id is not None and tree is not None:
            reason = decide.recheck_accept(root, found.paths, wf_id, tree)
            if reason:
                raise store.ProjectError(reason)
        stored_current, _ = state_mod.current_entry(stored)
        problem = decide.to_state_problem(command, entry, stored_current, task_id)
        if problem:
            raise store.ProjectError(problem)
        stored["decision"] = dict(entry)
        history = stored.get("decision_history")
        if not isinstance(history, list):
            raise store.ProjectError("task %s: decision_history is not a list" % task_id)
        history.append(dict(entry))
        written.append(state)

    failure = _update(found.paths, project_id, mutate)
    if failure is not None:
        return _refuse(2, failure)
    released = _release(found, claimed, notes) if command in _RELEASES else False
    views = _after(found, written[0])
    [after] = [view for view in views if view.id == task_id]
    dependents = decide.dependents(views, task_id)
    steps = _steps(command, task_id, project_id, wf_id)
    if args.json:
        _emit_json(
            {
                "project": project_id,
                "task": task_id,
                "decision": entry,
                "previous_state": task.state,
                "state": after.state,
                "active_released": released,
                "dependents": dependents,
                "steps": steps,
                "notes": notes,
            }
        )
        return 0
    _out(
        "Recorded %s for task %s (Project %s): %s -> %s."
        % (entry["kind"], task_id, project_id, task.state, after.state)
    )
    if released:
        _out("The active record is released.")
    for line in steps:
        _out(plain(line))
    if dependents:
        _out("Dependents:")
        for dependent in dependents:
            _out(
                "  %s  %s%s"
                % (
                    plain(dependent["task"]),
                    dependent["shown"],
                    "  (can start)" if dependent["startable"] else "",
                )
            )
    for line in notes:
        _out("note: %s" % plain(line))
    return 0


def cmd_project_task_confirm(args: argparse.Namespace) -> int:
    return _decide(args, "confirm")


def cmd_project_task_accept(args: argparse.Namespace) -> int:
    return _decide(args, "accept")


def cmd_project_task_reject(args: argparse.Namespace) -> int:
    return _decide(args, "reject")


def cmd_project_task_send_back(args: argparse.Namespace) -> int:
    return _decide(args, "send-back")


def cmd_project_task_hold(args: argparse.Namespace) -> int:
    return _decide(args, "hold")


def cmd_project_task_resume(args: argparse.Namespace) -> int:
    return _decide(args, "resume")


# --------------------------------------------------------------------------- parser

_COMMANDS = (
    ("confirm", cmd_project_task_confirm, "confirm a draft task: it becomes ready"),
    ("accept", cmd_project_task_accept, "accept a reported task, as its workflow's acceptance records"),
    ("reject", cmd_project_task_reject, "reject a task"),
    (
        "send-back",
        cmd_project_task_send_back,
        "send a reported task back; the next start takes a new workflow",
    ),
    ("hold", cmd_project_task_hold, "put a task on hold"),
    ("resume", cmd_project_task_resume, "resume a task on hold or rejected: it becomes ready"),
)


def add_decision_parsers(task_sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """The six decision commands, under ``project task``."""
    for name, func, help_text in _COMMANDS:
        parser = task_sub.add_parser(name, help=help_text)
        _common(parser)
        if name != "accept":
            required = name in decide.NOTE_REQUIRED
            parser.add_argument(
                "--note",
                default=None,
                help="the reason, one line (required)" if required else "a note, one line",
            )
        _add_json_flag(parser)
        parser.set_defaults(func=func)
