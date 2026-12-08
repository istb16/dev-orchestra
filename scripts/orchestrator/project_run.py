"""What ``project task start``, ``link`` and ``report`` decide before they write (experimental, #436).

Read-only: nothing here writes a file. The only thing any of it makes is
the git tree objects ``ws.write_tree`` writes through a throwaway index, as
``workflow accept`` does; the user's index, HEAD and refs are untouched.

**Live runs.** ``live_runs`` looks at a workflow's detached jobs, the
stages its ledger has in flight, and its running units, and never through
a function that reconciles: ``jobs.list_jobs`` and ``jobs.read_job`` mark
a dead worker's job abandoned, ``units_run.reconcile`` and
``units_run.may_still_run`` (through ``read_job``) can write, and
``Ledger.clear_stalls`` drops in-flight entries. Every file is read with
``project_store.read_contained``, which refuses a link or junction and
caps the size. Anything that is there and cannot be read makes that
workflow's activity *unknown*: a run may hide behind it.

**The units check mirrors ``units_run.may_still_run``** read-only. A unit's
named job wins over the unit's own pid; a job file that is missing falls
back to the unit's record. It is stricter on a job id that is not a plain
file name, and on a job file that is a link, too large or not a mapping:
those are unknown, where ``units_run`` would follow the link or fall back.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import acceptance, project_metrics, review_tests
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import project_state as state_mod
from . import project_store as store
from . import project_workflows as workflows_mod
from . import units as units_mod
from . import workflow as workflow_mod
from . import workspace as ws

if TYPE_CHECKING:  # pragma: no cover
    from .config import LoadedConfig

#: What each workflow file read here may hold.
WORKFLOW_STATE_CAP = store.WORKFLOW_STATE_CAP
UNITS_CAP = 8 * 1024 * 1024
JOB_CAP = 1024 * 1024
CONSOLIDATED_CAP = 8 * 1024 * 1024

#: A job id a unit may name: a plain file name, as ``jobs.new_job_id`` makes one.
_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
#: What ``project_store`` refuses in a stored string: C0, DEL and C1.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

#: What the user is asked to do, by stored state, when a command waits on them.
_ACTIONS = {
    "draft": "confirm the task",
    "awaiting-acceptance": "accept, reject or send back",
    "on-hold": "resume or reject",
    "rejected": "resume, or leave it",
    "done": "it is accepted; nothing is left to do",
}
#: The states a human decision has to move, refused with ``acceptance.EXIT_NOT_ACCEPTED``.
WAITING_ON_HUMAN = ("on-hold", "rejected", "awaiting-acceptance", "done")

#: ``result_copy``'s ``base_commit`` for a task record that has none.
NOT_RECORDED = object()


class Verdict(NamedTuple):
    """Whether a command may go on: ``code`` 0, else its exit code and why."""

    ok: bool
    code: int
    message: str
    #: The task's current workflow, when it is the one the command works on.
    workflow: Optional[str] = None


def _go(workflow: Optional[str] = None) -> Verdict:
    return Verdict(True, 0, "", workflow)


def _refused(code: int, message: str) -> Verdict:
    return Verdict(False, code, message)


# --------------------------------------------------------------------------- the workflow number


def next_workflow_n(project_id: str, task_id: str, entries: Iterable[Any], workspace: str) -> int:
    """The ``n`` of the task's next ``<project>.<task>-<n>``.

    One more than the largest of this task's own ids (a hand-started one does
    not count), or 1; past any folder that is already there.
    ``ProjectError`` past ``WORKFLOW_N_MAX``.
    """
    used = []
    for entry in entries:
        split = store.split_workflow_id(entry.get("id")) if isinstance(entry, dict) else None
        if split is not None and split[:2] == (project_id, task_id):
            used.append(split[2])
    n = max(used) + 1 if used else 1
    while n <= store.WORKFLOW_N_MAX and os.path.lexists(
        workflow_mod.workflow_dir(workspace, store.workflow_id(project_id, task_id, n))
    ):
        n += 1
    if n > store.WORKFLOW_N_MAX:
        raise store.ProjectError(
            "no workflow number left for task %s (%d used)" % (task_id, store.WORKFLOW_N_MAX)
        )
    return n


# --------------------------------------------------------------------------- when a command may go on


def _waiting(task: state_mod.TaskView) -> Verdict:
    if task.state == "draft":
        return _refused(
            acceptance.EXIT_NOT_ACCEPTED, "task %s is a draft: it must be confirmed first" % task.id
        )
    return _refused(
        acceptance.EXIT_NOT_ACCEPTED, "task %s is %s: %s" % (task.id, task.state, _ACTIONS[task.state])
    )


def _clock(decision: Optional[Mapping[str, Any]], now: str) -> Optional[Verdict]:
    if decision is not None and now < decision["at"]:
        return _refused(
            2,
            "the decision is recorded at %s, later than now; check the clock and try again after %s"
            % (decision["at"], decision["at"]),
        )
    return None


def _fresh_send_back(decision: Optional[Mapping[str, Any]], current: Optional[Mapping[str, Any]]) -> bool:
    """A send-back with no workflow linked since: strictly before it."""
    return (
        decision is not None
        and decision["kind"] == "sent-back"
        and (current is None or current["started_at"] < decision["at"])
    )


def startability(task: state_mod.TaskView, record: Mapping[str, Any], now: str) -> Verdict:
    """Whether ``project task start`` may start ``task`` (its stored ``record``) at ``now``."""
    current, _ = state_mod.current_entry(record)
    refused = _clock(task.decision, now)
    if refused is not None:
        return refused
    if _fresh_send_back(task.decision, current):
        return _go()
    if task.state == "ready":
        if task.waiting_on:
            return _refused(
                acceptance.EXIT_NOT_ACCEPTED,
                "task %s waits on %s: accept those tasks first" % (task.id, ", ".join(task.waiting_on)),
            )
        return _go()
    if task.state == "draft" or task.state in WAITING_ON_HUMAN:
        return _waiting(task)
    workflow = current["id"] if current is not None else None
    return _refused(
        2,
        "task %s is already running workflow %s; continue it with --workflow %s, or report it"
        % (task.id, workflow, workflow),
    )


def link_verdict(task: state_mod.TaskView, now: str) -> Verdict:
    """Whether ``project task link`` may link a workflow to ``task`` at ``now``."""
    refused = _clock(task.decision, now)
    if refused is not None:
        return refused
    if task.state in WAITING_ON_HUMAN:
        return _waiting(task)
    if task.state == "ready" and task.waiting_on:
        return _refused(
            acceptance.EXIT_NOT_ACCEPTED,
            "task %s waits on %s: accept those tasks first" % (task.id, ", ".join(task.waiting_on)),
        )
    return _go()


def report_readiness(
    task: state_mod.TaskView,
    record: Mapping[str, Any],
    listed: Iterable[str],
    paths: store.Paths,
    now: str,
) -> Verdict:
    """Whether ``project task report`` may copy ``task``'s current workflow at ``now``.

    Exit 8 for a task a human decision has to move; then, in this order: not
    started since the decision, already reported, the clock, a workflow not
    in the workspace, a workflow folder reached through a link.
    """
    if task.state == "draft" or task.state in WAITING_ON_HUMAN:
        return _waiting(task)
    decision = task.decision
    current, _ = state_mod.current_entry(record)
    if task.state == "ready" or _fresh_send_back(decision, current) or current is None:
        kind = decision["kind"] if decision is not None else "decision"
        return _refused(
            2,
            "task %s is not started since the %s: start it first (project task start %s)"
            % (task.id, kind, task.id),
        )
    workflow = str(current["id"])
    if decision is not None and "reported_at" in current:
        return _refused(
            2,
            "workflow %s was already reported at %s, before the %s at %s; "
            "the task cannot move until a human decision is recorded"
            % (workflow, state_mod.plain(current["reported_at"]), decision["kind"], decision["at"]),
        )
    if decision is not None and (
        now < decision["at"] or (decision["kind"] == "sent-back" and now <= decision["at"])
    ):
        return _refused(
            2, "the decision is recorded at %s; report again after %s" % (decision["at"], decision["at"])
        )
    if workflow not in set(listed):
        return _refused(
            2, "workflow %s has not started yet; run it with --workflow %s first" % (workflow, workflow)
        )
    if workflows_mod.linked_folder(paths, workflow):
        return _refused(2, "workflow %s is reached through a link" % workflow)
    return _go(workflow)


# --------------------------------------------------------------------------- the working tree


def _tree_paths(root: str, tree: str) -> Optional[List[str]]:
    """Every file path of ``tree``; None when git fails."""
    code, out, _ = ws.git_bytes(["ls-tree", "-r", "--name-only", "-z", tree], root)
    if code != 0:
        return None
    return [raw.decode("utf-8", errors="surrogateescape") for raw in out.split(b"\0") if raw]


def _inside(root: str, folder: Optional[str]) -> Optional[str]:
    """``folder`` relative to ``root``, in ``normcase``; None when it is not inside the repository."""
    if not folder:
        return None
    try:
        relative = os.path.relpath(folder, root)
    except ValueError:  # another drive on Windows
        return None
    if os.path.isabs(relative) or relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return None
    if relative == os.curdir:
        return None
    return os.path.normcase(relative)


def _outside_folders(paths_in: Sequence[str], folders: Sequence[str]) -> List[str]:
    kept = []
    for path in paths_in:
        key = os.path.normcase(path.replace("/", os.sep))
        if any(key == folder or key.startswith(folder + os.sep) for folder in folders):
            continue
        kept.append(path)
    return kept


def tree_changes(root: str, paths: store.Paths) -> Tuple[str, Optional[List[str]]]:
    """The working tree's id, and the paths changed since HEAD outside the workspace and ``projects.dir``.

    Dirty submodules count as changed. With no commit, every path of the
    tree. ``("", None)`` when git cannot write the tree; the tree and None
    when it cannot compare.
    """
    tree = acceptance.working_tree(root)
    if not tree:
        return "", None
    head = acceptance.resolve_tree(root, "HEAD")
    changed = review_tests.tree_diff_paths(root, head, tree) if head else _tree_paths(root, tree)
    submodules = acceptance.dirty_submodules(root)
    if changed is None or submodules is None:
        return tree, None
    found = list(dict.fromkeys([*changed, *submodules]))
    folders = [
        folder for folder in (_inside(root, paths.workspace), _inside(root, paths.projects_dir)) if folder
    ]
    return tree, _outside_folders(found, folders)


def shown_paths(found: Sequence[str]) -> List[str]:
    """``found`` as they may be stored and printed (``acceptance.shown``); a control character as ``?``."""
    return [_CONTROL.sub("?", path) for path in acceptance.shown(found)]


# --------------------------------------------------------------------------- live runs


class LiveRuns(NamedTuple):
    """What may still run: each a sentence naming the workflow, with what to run about it."""

    live: Tuple[str, ...]
    #: What could not be read, so whether it runs is not known.
    unknown: Tuple[str, ...]


def _read_json(paths: store.Paths, parts: List[str], cap: int) -> Tuple[Any, str]:
    """``(data, problem)`` of a workflow file: ``(None, "")`` when it is not there."""
    try:
        raw = store.read_contained(paths.workspace, parts, cap)
    except store.ProjectError as exc:
        return None, str(exc)
    if raw is None:
        return None, ""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, "%s is not valid JSON" % "/".join(parts[2:])
    if not isinstance(data, dict):
        return None, "%s is not a mapping" % "/".join(parts[2:])
    return data, ""


def _unknown_note(wf_id: str, what: str, why: str) -> str:
    return "workflow %s: %s cannot be read (%s); whether it runs is not known" % (
        wf_id,
        what,
        state_mod.plain(why),
    )


def _job_live(wf_id: str, job: Mapping[str, Any], name: str) -> str:
    stage = state_mod.plain(job.get("stage") or "?")
    return (
        "workflow %s: job %s (%s) may still be running; "
        "dev-orchestra --workflow %s jobs wait %s, or jobs cancel %s"
        % (wf_id, name, stage, wf_id, name, name)
    )


def _jobs(paths: store.Paths, wf_id: str, now: float, live: List[str], unknown: List[str]) -> None:
    base = [ws.WORKFLOWS, wf_id, "jobs"]
    if ws.linked_on_path(paths.workspace, base):
        unknown.append(_unknown_note(wf_id, "jobs/", "reached through a link"))
        return
    folder = os.path.join(paths.workspace, *base)
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return
    except OSError as exc:
        unknown.append(_unknown_note(wf_id, "jobs/", exc.strerror or type(exc).__name__))
        return
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(folder, name)
        if not ws.is_link(path) and not os.path.isfile(path):
            continue  # not a job record
        job, problem = _read_json(paths, [*base, name], JOB_CAP)
        if problem:
            unknown.append(_unknown_note(wf_id, "jobs/" + state_mod.plain(name), problem))
        elif job is not None and jobs_mod.may_still_run(job, now):
            live.append(_job_live(wf_id, job, state_mod.plain(name[: -len(".json")])))


def _in_flight(
    paths: store.Paths, wf_id: str, state: Mapping[str, Any], now: float, live: List[str], unknown: List[str]
) -> None:
    ledger = state.get("ledger")
    raw = ledger.get("in_flight") if isinstance(ledger, dict) else None
    entries, notes = workflows_mod.valid_in_flight(raw)
    if notes:
        unknown.append(_unknown_note(wf_id, "an in-flight stage", "; ".join(notes)))
    stalled = {str(stall["token"]) for stall in ledger_mod.stalls_of(entries, now)}
    for token, entry in entries.items():
        if token not in stalled:
            live.append(
                "workflow %s: stage %s is in flight; dev-orchestra --workflow %s status shows it"
                % (wf_id, state_mod.plain(entry["stage"]), wf_id)
            )


def _unit_live(
    paths: store.Paths, wf_id: str, name: str, record: Mapping[str, Any], now: float
) -> Optional[bool]:
    """Whether a running unit's run may still be going; None when that cannot be told."""
    job_id = record.get("job")
    if not job_id:
        return jobs_mod.may_still_run(dict(record), now)
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id) or job_id in (".", ".."):
        return None
    job, problem = _read_json(paths, [ws.WORKFLOWS, wf_id, "jobs", job_id + ".json"], JOB_CAP)
    if problem:
        return None
    if job is None:
        return jobs_mod.may_still_run(dict(record), now)
    return jobs_mod.may_still_run(job, now)


def _units(paths: store.Paths, wf_id: str, now: float, live: List[str], unknown: List[str]) -> None:
    data, problem = _read_json(paths, [ws.WORKFLOWS, wf_id, "execution", "units.json"], UNITS_CAP)
    if problem:
        unknown.append(_unknown_note(wf_id, "execution/units.json", problem))
        return
    raw = (data or {}).get("units")
    if raw is not None and not isinstance(raw, dict):
        unknown.append(_unknown_note(wf_id, "execution/units.json", "units is not a mapping"))
        return
    entries: Dict[Any, Any] = raw or {}
    for name in sorted(entries, key=str):
        record = entries[name]
        if not isinstance(record, dict) or record.get("status") != units_mod.RUNNING:
            continue
        shown = state_mod.plain(str(name))
        verdict = _unit_live(paths, wf_id, str(name), record, now)
        if verdict is None:
            unknown.append(_unknown_note(wf_id, "the job of unit %s" % shown, "its job file cannot be used"))
        elif verdict:
            live.append(
                "workflow %s: unit %s is running; dev-orchestra --workflow %s units status"
                % (wf_id, shown, wf_id)
            )


def live_runs(
    paths: store.Paths, workflows: Optional[Iterable[str]] = None, now: Optional[float] = None
) -> LiveRuns:
    """What may still run in every workflow of the workspace, or only in ``workflows``. Read-only."""
    moment = time.time() if now is None else now
    ids = (
        [str(entry["workflow"]) for entry in workflow_mod.listing(paths.workspace)]
        if workflows is None
        else list(workflows)
    )
    live: List[str] = []
    unknown: List[str] = []
    for wf_id in ids:
        if store.workflow_ref_problem(wf_id):
            continue
        _jobs(paths, wf_id, moment, live, unknown)
        state, problem = _read_json(paths, [ws.WORKFLOWS, wf_id, "state.json"], WORKFLOW_STATE_CAP)
        if problem:
            unknown.append(_unknown_note(wf_id, "state.json", problem))
        elif state is not None:
            _in_flight(paths, wf_id, state, moment, live, unknown)
        _units(paths, wf_id, moment, live, unknown)
    return LiveRuns(tuple(live), tuple(unknown))


# --------------------------------------------------------------------------- links


def linked_elsewhere(paths: store.Paths, wf_id: str) -> Optional[Tuple[str, str]]:
    """``(project, task)`` of a task of any Project that links ``wf_id``, or None.

    ``ProjectError`` when a Project's state cannot be read: whether it links
    the workflow is then not known.
    """
    for project_id in store.list_projects(paths):
        read = store.read_state(paths, project_id)
        if read.problem:
            raise store.ProjectError(
                "Project %s's state cannot be read, so whether %s is linked there is not known (%s)"
                % (project_id, wf_id, read.problem)
            )
        for task_id, record in sorted((read.data.get("tasks") or {}).items()):
            for entry in record.get("workflows") or []:
                if isinstance(entry, dict) and entry.get("id") == wf_id:
                    return project_id, task_id
    return None


# --------------------------------------------------------------------------- the result


def _tokens(state: Mapping[str, Any], wf_id: str, notes: List[str]) -> Optional[Dict[str, Any]]:
    stored = state.get("ledger")
    try:
        report = ledger_mod.token_report_of(stored if isinstance(stored, dict) else {})
    except (ValueError, TypeError, AttributeError) as exc:  # a hand-edited account
        notes.append("the tokens of workflow %s are not copied: %s" % (wf_id, type(exc).__name__))
        return None
    totals = report.get("totals") or {}
    tokens: Dict[str, Any] = {
        str(key): value
        for key, value in totals.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }
    tokens["complete"] = bool(report.get("complete"))
    tokens["priced"] = bool(report.get("priced"))
    return tokens


def _from_state(
    paths: store.Paths, wf_id: str, notes: List[str]
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """``(tokens, run_time, reviewer_runs)`` from one read of a workflow's ``state.json``.

    Each is None when it cannot be made; a note says why, unless the file is not there.
    """
    state, problem = _read_json(paths, [ws.WORKFLOWS, wf_id, "state.json"], WORKFLOW_STATE_CAP)
    if problem:
        notes.append(
            "the tokens, run time and reviewer runs of workflow %s are not copied: %s" % (wf_id, problem)
        )
        return None, None, None
    if state is None:
        return _tokens({}, wf_id, notes), None, None
    events = state.get("events")
    seconds, complete = project_metrics.run_time_of(events)
    tally, reviewers_complete = project_metrics.reviewer_runs_of(events)
    return (
        _tokens(state, wf_id, notes),
        {"seconds": seconds, "complete": complete},
        {"entries": project_metrics.reviewer_rows(tally), "complete": reviewers_complete},
    )


def _findings(paths: store.Paths, wf_id: str, notes: List[str]) -> Optional[Dict[str, int]]:
    data, problem = _read_json(paths, [ws.WORKFLOWS, wf_id, "reviews", "consolidated.json"], CONSOLIDATED_CAP)
    if problem:
        notes.append("the findings of workflow %s are not copied: %s" % (wf_id, problem))
        return None
    if data is None:
        return None
    findings = data.get("findings")
    if not isinstance(findings, list):
        notes.append("the findings of workflow %s are not copied: findings is not a list" % wf_id)
        return None
    counts = {"accepted": 0, "rejected": 0, "other": 0}
    for finding in findings:
        triage = finding.get("triage") if isinstance(finding, dict) else None
        counts[triage if triage in ("accepted", "rejected") else "other"] += 1
    return counts


def _changed(root: str, base: Any, tree: str, notes: List[str]) -> Optional[List[str]]:
    if base is NOT_RECORDED:
        notes.append("the starting commit is not recorded; the changed files are not listed")
        return None
    if base is None:
        return _tree_paths(root, tree)
    base_tree = acceptance.resolve_tree(root, str(base))
    if not base_tree:
        notes.append(
            "the starting commit %s is not in this repository; the changed files are not listed" % base
        )
        return None
    found = review_tests.tree_diff_paths(root, base_tree, tree)
    if found is None:
        notes.append("git could not compare the starting commit with the working tree")
    return found


def result_copy(
    loaded: "LoadedConfig", paths: store.Paths, wf_id: str, base_commit: Any
) -> Tuple[Dict[str, Any], List[str]]:
    """What ``project task report`` copies from workflow ``wf_id``, and notes on what it could not.

    ``base_commit`` is the task's, or ``NOT_RECORDED``. The entry holds
    ``tree``, ``head``, ``base_commit``, ``changed_files``,
    ``changed_files_total``, ``tokens``, ``run_time`` (``seconds`` and
    ``complete``), ``reviewer_runs`` (``entries`` of ``stage``, ``role``,
    ``runs`` and ``ids``, and ``complete``) -- both null when ``state.json``
    cannot be read -- ``findings`` and ``dirty_submodules``; the command
    adds the rest. ``ProjectError``
    when git cannot write the working tree.
    """
    root = loaded.root
    tree = acceptance.working_tree(root)
    if not tree:
        raise store.ProjectError("git could not read the working tree")
    notes: List[str] = []
    changed = _changed(root, base_commit, tree, notes)
    listed = shown_paths(changed) if changed is not None else None
    submodules = acceptance.dirty_submodules(root)
    tokens, run_time, reviewer_runs = _from_state(paths, wf_id, notes)
    entry = {
        "tree": tree,
        "head": acceptance.head_commit(root),
        "base_commit": None if base_commit is NOT_RECORDED else base_commit,
        "changed_files": listed[: store.CHANGED_FILES_MAX] if listed is not None else None,
        "changed_files_total": len(listed) if listed is not None else None,
        "tokens": tokens,
        "run_time": run_time,
        "reviewer_runs": reviewer_runs,
        "findings": _findings(paths, wf_id, notes),
        "dirty_submodules": shown_paths(submodules) if submodules is not None else None,
    }
    return entry, notes
