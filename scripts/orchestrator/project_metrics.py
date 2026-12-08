"""What a Project's linked workflows cost, read strictly read-only (experimental, #440).

**The figures** of one workflow (``Figures``): the totals of its token
account (``ledger.token_report_of``) -- runs, measured runs, priced runs,
the cost in USD and the token counts -- and its run time. They come from
the workflow's ``state.json`` (``figures_of_state``), or from the copy
``project task report`` made of it (``figures_of_copy``) when the live one
cannot be read. A workflow with no runs counts as complete, which is not
``token_report``'s ``complete``: that reads no runs as incomplete.

**Run time** (``run_time_of``) is delegated execution time, summed per run
the way the runtime budget charges it and never reset. It covers every
event with a numeric ``charged_seconds`` -- one per ``Ledger.end``: agent
runs, review rounds summed over their panel, judges. The value counted is
``charged_seconds``, which leaves sleep out. When the event has
``charge_skipped``, it is ``duration_seconds`` less ``suspended_seconds``,
or else the sum of ``reviewers[].duration_seconds`` less
``suspended_seconds``, or else unknown. An ``abandoned`` event is unknown:
nothing was measured. Parallel reviewers add up, so this is agent time, not
wall-clock time. The ledger's ``runtime_seconds`` is not used: ``budget
reset`` sets it back to 0.

**Reviewer runs** (``reviewer_runs_of``) are counted per stage (``review``
or ``design_review``) and reviewer ``role`` from the ``reviewers[]`` of each
review round's event. An entry is a run unless its ``invoked`` is false:
a failed run that was invoked still ran, and an entry from before
``invoked`` existed counts. Each event counts on its own, so a re-run is a
run of its own -- these are runs, not the scorecard's rounds. A missing or
empty ``role`` reads as ``general``. The counts are a floor when a round
was ``abandoned`` (its panel is not recorded) or its ``reviewers`` is not
a list of mappings. An event with neither ``reviewers`` nor a numeric
``charged_seconds`` was not written by a round, and is passed over.

**The read** (``read_workflow``) applies the id guard of
``project_workflows`` (``guarded`` and ``linked_folder``) and reads
``state.json`` once with ``project_store.read_contained``, which refuses a
link or junction and caps the size, under a budget for the whole command
(``READ_BUDGET``). Anything else -- a refused id, a missing, unreadable or
oversized file, a spent budget, an account that raises -- gives no
figures, and the caller falls back to the copy.

**Never called here**, since each of them can write: ``workflow.ensure``,
``workflow.resolve``, ``workflow.create_dir``, ``cli_common._workspace*``,
``Workspace.ensure``, ``Ledger.clear_stalls``, ``Ledger.load`` and
``Ledger.in_flight``. Nor is ``Ledger.token_report``: it reads
``state.json`` again, with no cap.
"""

from __future__ import annotations

import json
import math
from typing import (
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    TypeGuard,
    Union,
)

from . import ledger as ledger_mod
from . import project_store as store
from . import project_workflows as workflows_mod
from . import workspace as ws

#: What one ``project show`` may read of workflow ``state.json`` files in all.
READ_BUDGET = 256 * 1024 * 1024

#: The token counts a workflow's figures carry.
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "total_tokens",
    "billed_tokens",
)


def _number(value: Any) -> TypeGuard[Union[int, float]]:
    """Whether a recorded value is a finite number. ``True`` is an ``int``, and is not."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _skipped_seconds(event: Mapping[str, Any]) -> Optional[float]:
    """What a run whose charge was skipped took, less its sleep; None when it is not known."""
    suspended = event.get("suspended_seconds", 0)
    if not _number(suspended):
        return None
    duration = event.get("duration_seconds")
    if _number(duration):
        return max(float(duration) - suspended, 0.0)
    reviewers = event.get("reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        return None
    total = 0.0
    for reviewer in reviewers:
        seconds = reviewer.get("duration_seconds") if isinstance(reviewer, dict) else None
        if not _number(seconds):
            return None
        total += float(seconds)
    return max(total - suspended, 0.0)


def run_time_of(events: Any) -> Tuple[float, bool]:
    """``(seconds, complete)``: the run time of a workflow's events; see the module's docstring.

    ``complete`` is False when any run's time is not known; the seconds are then a floor.
    """
    if events is None:
        return 0.0, True
    if not isinstance(events, list):
        return 0.0, False
    seconds, complete = 0.0, True
    for event in events:
        if not isinstance(event, dict) or not _number(event.get("charged_seconds")):
            continue
        if event.get("status") == "abandoned":
            complete = False
            continue
        if not event.get("charge_skipped"):
            seconds += max(float(event["charged_seconds"]), 0.0)
            continue
        measured = _skipped_seconds(event)
        if measured is None:
            complete = False
        else:
            seconds += measured
    return round(seconds, 2), complete


#: The stages whose events hold a review panel's runs, code review first.
REVIEW_STAGES = ("review", "design_review")

#: The role a reviewer entry without one has, as ``ReviewerRun.to_dict`` writes it.
DEFAULT_ROLE = "general"

#: ``{(stage, role): (runs, reviewer ids)}``.
Tally = Dict[Tuple[str, str], Tuple[int, FrozenSet[str]]]


def _add_run(tally: Tally, key: Tuple[str, str], runs: int, ids: Iterable[str]) -> None:
    before_runs, before_ids = tally.get(key, (0, frozenset()))
    tally[key] = (before_runs + runs, before_ids | frozenset(ids))


def reviewer_runs_of(events: Any) -> Tuple[Tally, bool]:
    """``(tally, complete)``: the reviewer runs of a workflow's events; see the module's docstring.

    ``complete`` is False when a round's panel is not known; the counts are then a floor.
    """
    tally: Tally = {}
    if events is None:
        return tally, True
    if not isinstance(events, list):
        return tally, False
    complete = True
    for event in events:
        if not isinstance(event, dict) or event.get("stage") not in REVIEW_STAGES:
            continue
        if "reviewers" not in event and not _number(event.get("charged_seconds")):
            continue
        if event.get("status") == "abandoned":
            complete = False
            continue
        reviewers = event.get("reviewers")
        if not isinstance(reviewers, list):
            complete = False
            continue
        for reviewer in reviewers:
            if not isinstance(reviewer, dict):
                complete = False
                continue
            if reviewer.get("invoked") is False:
                continue
            role = reviewer.get("role")
            role = role if isinstance(role, str) and role else DEFAULT_ROLE
            reviewer_id = reviewer.get("id")
            ids = [reviewer_id] if isinstance(reviewer_id, str) and reviewer_id else []
            _add_run(tally, (event["stage"], role), 1, ids)
    return tally, complete


def reviewer_rows(tally: Tally) -> List[Dict[str, Any]]:
    """The tally as ``[{stage, role, runs, ids}]``, code review first, then by role."""
    return [
        {"stage": stage, "role": role, "runs": runs, "ids": sorted(ids)}
        for (stage, role), (runs, ids) in sorted(
            tally.items(), key=lambda item: (REVIEW_STAGES.index(item[0][0]), item[0][1])
        )
    ]


def tally_of_rows(entries: Any) -> Tuple[Tally, bool]:
    """``(tally, complete)`` rebuilt from a copy's ``reviewer_runs.entries``; a malformed row is dropped."""
    tally: Tally = {}
    if not isinstance(entries, list):
        return tally, False
    complete = True
    for row in entries:
        ids = row.get("ids") if isinstance(row, dict) else None
        if not (
            isinstance(row, dict)
            and row.get("stage") in REVIEW_STAGES
            and isinstance(row.get("role"), str)
            and row["role"]
            and ws.is_int(row.get("runs"))
            and row["runs"] >= 1
            and isinstance(ids, list)
            and all(isinstance(reviewer_id, str) for reviewer_id in ids)
        ):
            complete = False
            continue
        _add_run(tally, (row["stage"], row["role"]), row["runs"], ids)
    return tally, complete


class Figures(NamedTuple):
    """What one workflow cost."""

    runs: int
    measured_runs: int
    priced_runs: int
    cost_usd: float
    #: By ``TOKEN_FIELDS``.
    tokens: Dict[str, int]
    run_time_seconds: float
    #: False when any run's time is not known.
    run_time_complete: bool
    #: The reviewer runs by stage and role.
    reviewers: Tally
    #: False when a round's panel is not known.
    reviewers_complete: bool

    @property
    def tokens_complete(self) -> bool:
        """Whether every run reported its tokens; no runs is complete."""
        return self.measured_runs >= self.runs

    @property
    def priced(self) -> bool:
        """Whether every run reported its cost; no runs is complete."""
        return self.priced_runs >= self.runs


def figures_of_state(state: Mapping[str, Any]) -> Figures:
    """The figures of a parsed ``state.json``. Raises what ``token_report_of`` raises."""
    stored = state.get("ledger")
    report = ledger_mod.token_report_of(stored if isinstance(stored, dict) else {})
    totals = report["totals"]
    seconds, complete = run_time_of(state.get("events"))
    tally, reviewers_complete = reviewer_runs_of(state.get("events"))
    return Figures(
        runs=int(totals["runs"]),
        measured_runs=int(totals["measured_runs"]),
        priced_runs=int(totals["priced_runs"]),
        cost_usd=float(totals["cost_usd"]),
        tokens={field: int(totals[field]) for field in TOKEN_FIELDS},
        run_time_seconds=seconds,
        run_time_complete=complete,
        reviewers=tally,
        reviewers_complete=reviewers_complete,
    )


def figures_of_copy(result: Mapping[str, Any]) -> Optional[Figures]:
    """The figures of a result copy, or None when it holds no token account to read.

    A token count or a cost the copy lacks makes the tokens, or the cost, a
    floor; a copy without ``run_time`` -- one made before it was recorded --
    has its run time unknown, and one without ``reviewer_runs`` its
    reviewer runs.
    """
    tokens = result.get("tokens")
    if not isinstance(tokens, dict):
        return None
    runs, measured, priced = (tokens.get(key) for key in ("runs", "measured_runs", "priced_runs"))
    if not (ws.is_int(runs) and ws.is_int(measured) and ws.is_int(priced)):
        return None
    counts = {field: tokens.get(field) for field in TOKEN_FIELDS}
    if not all(ws.is_int(value) for value in counts.values()):
        measured = 0
    cost = tokens.get("cost_usd")
    if not _number(cost):
        priced, cost = 0, 0.0
    run_time = result.get("run_time")
    seconds, complete = 0.0, False
    if isinstance(run_time, dict) and _number(run_time.get("seconds")) and run_time["seconds"] >= 0:
        if isinstance(run_time.get("complete"), bool):
            seconds, complete = float(run_time["seconds"]), run_time["complete"]
    reviewer_runs = result.get("reviewer_runs")
    tally: Tally = {}
    reviewers_complete = False
    if isinstance(reviewer_runs, dict):
        tally, rows_complete = tally_of_rows(reviewer_runs.get("entries"))
        reviewers_complete = rows_complete and reviewer_runs.get("complete") is True
    return Figures(
        runs=runs,
        measured_runs=measured,
        priced_runs=priced,
        cost_usd=float(cost),
        tokens={field: value if ws.is_int(value) else 0 for field, value in counts.items()},
        run_time_seconds=seconds,
        run_time_complete=complete,
        reviewers=tally,
        reviewers_complete=reviewers_complete,
    )


class _Budget:
    """What one ``project show`` may still read of workflow ``state.json`` files."""

    def __init__(self, total: Optional[int] = None) -> None:
        self.total = READ_BUDGET if total is None else total
        self.left = self.total

    def spent(self) -> bool:
        return self.left <= 0

    def charge(self, size: int) -> bool:
        """Take ``size`` bytes off; False when that went past the budget."""
        self.left -= size
        return self.left >= 0


def read_workflow(
    paths: store.Paths, wf_id: Any, listed: Set[str], budget: _Budget
) -> Tuple[Optional[Figures], List[str]]:
    """``(figures, notes)`` of workflow ``wf_id`` as it is in the workspace. Read-only.

    The figures are None when it was not read; the notes say why, except
    for an id the guard refuses or a ``state.json`` that is not there.
    """
    if not workflows_mod.guarded(wf_id, listed):
        return None, []
    try:
        if workflows_mod.linked_folder(paths, wf_id):
            return None, ["workflow %s is reached through a link and is not read" % wf_id]
        if budget.spent():
            return None, [
                "workflow %s is not read: the read budget of %d bytes is spent" % (wf_id, budget.total)
            ]
        try:
            raw = store.read_contained(
                paths.workspace, [ws.WORKFLOWS, wf_id, "state.json"], store.WORKFLOW_STATE_CAP
            )
        except store.ProjectError as exc:
            return None, ["workflow %s: state.json cannot be read (%s)" % (wf_id, exc)]
        if raw is None:
            return None, []
        if not budget.charge(len(raw)):
            return None, [
                "workflow %s is not read: the read budget of %d bytes is spent" % (wf_id, budget.total)
            ]
        try:
            state = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            return None, ["workflow %s: state.json is not valid JSON" % wf_id]
        if not isinstance(state, dict):
            return None, ["workflow %s: state.json is not a mapping" % wf_id]
        return figures_of_state(state), []
    except Exception as exc:  # another workflow's files are not this command's failure
        return None, ["workflow %s: its figures could not be read (%s)" % (wf_id, type(exc).__name__)]


# --------------------------------------------------------------------------- per task, per Project


class TaskMetrics(NamedTuple):
    """What a task's linked workflows cost, added up; a figure whose flag is False is a floor."""

    #: How many workflows are counted under the task, read or not.
    workflows: int
    send_backs: int
    cost_usd: float
    priced: bool
    #: By ``TOKEN_FIELDS``.
    tokens: Dict[str, int]
    tokens_complete: bool
    run_time_seconds: float
    run_time_complete: bool
    #: The ids whose figures came from their result copy.
    from_copy: Tuple[str, ...]
    #: The ids neither read nor copied.
    unread: Tuple[str, ...]
    #: Why a workflow was not read, or is counted under another task; not in ``as_json``.
    notes: Tuple[str, ...] = ()
    #: The reviewer runs as ``reviewer_rows`` gives them.
    reviewers: Tuple[Dict[str, Any], ...] = ()
    reviewers_complete: bool = True

    def as_json(self) -> Dict[str, Any]:
        return {
            "workflows": self.workflows,
            "send_backs": self.send_backs,
            "cost_usd": self.cost_usd,
            "priced": self.priced,
            "tokens": dict(self.tokens),
            "tokens_complete": self.tokens_complete,
            "run_time_seconds": self.run_time_seconds,
            "run_time_complete": self.run_time_complete,
            "from_copy": list(self.from_copy),
            "unread": list(self.unread),
            "reviewers": [dict(row, ids=list(row["ids"])) for row in self.reviewers],
            "reviewers_complete": self.reviewers_complete,
        }


#: The metrics of a task with no workflow and no send-back.
NO_METRICS = TaskMetrics(
    0, 0, 0.0, True, dict.fromkeys(TOKEN_FIELDS, 0), True, 0.0, True, (), (), (), (), True
)


def latest_copy(results: Any, wf_id: str) -> Optional[Dict[str, Any]]:
    """The ``results[]`` entry of ``wf_id`` with the greatest ``copied_at``; the later one on a tie."""
    found: Optional[Dict[str, Any]] = None
    for result in results if isinstance(results, list) else []:
        if not isinstance(result, dict) or result.get("workflow") != wf_id:
            continue
        copied = result.get("copied_at")
        if not isinstance(copied, str):
            continue
        if found is None or copied >= found["copied_at"]:
            found = result
    return found


def send_backs(record: Mapping[str, Any]) -> int:
    """How many ``decision_history`` entries of a task's record are send-backs."""
    history = record.get("decision_history")
    if not isinstance(history, list):
        return 0
    return sum(1 for entry in history if isinstance(entry, dict) and entry.get("kind") == "sent-back")


def _distinct_ids(record: Mapping[str, Any]) -> List[str]:
    """The ids of a task's ``workflows[]`` entries, each once, oldest first."""
    entries = record.get("workflows")
    ids: List[str] = []
    for entry in entries if isinstance(entries, list) else []:
        wf_id = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(wf_id, str) and wf_id not in ids:
            ids.append(wf_id)
    return ids


#: The figures of a workflow that has not run: nothing was spent, and nothing is missing.
NOT_RUN = Figures(0, 0, 0, 0.0, dict.fromkeys(TOKEN_FIELDS, 0), 0.0, True, {}, True)


def _task(
    paths: store.Paths,
    task_id: str,
    record: Mapping[str, Any],
    ids: List[str],
    listed: Set[str],
    budget: _Budget,
    notes: List[str],
    candidates: Mapping[str, str],
) -> TaskMetrics:
    counted: List[Figures] = []
    from_copy: List[str] = []
    unread: List[str] = []
    for wf_id in ids:
        figures, read_notes = read_workflow(paths, wf_id, listed, budget)
        notes.extend(read_notes)
        if figures is None:
            copy = latest_copy(record.get("results"), wf_id)
            figures = figures_of_copy(copy) if copy is not None else None
            if figures is not None:
                from_copy.append(wf_id)
        if (
            figures is None
            and not read_notes
            and candidates.get(task_id) == wf_id
            and wf_id not in listed
            and workflows_mod.guarded(wf_id, {wf_id})  # an id the guard would refuse is not "not run"
        ):
            figures = NOT_RUN  # linked by ``project task start`` and not run yet: no folder, no cost
        if figures is None:
            unread.append(wf_id)
        else:
            counted.append(figures)
    all_read = not unread
    tally: Tally = {}
    for figures in counted:
        for key, (runs, reviewer_ids) in figures.reviewers.items():
            _add_run(tally, key, runs, reviewer_ids)
    return TaskMetrics(
        workflows=len(ids),
        send_backs=send_backs(record),
        cost_usd=round(sum(figures.cost_usd for figures in counted), 6),
        priced=all_read and all(figures.priced for figures in counted),
        tokens={field: sum(figures.tokens[field] for figures in counted) for field in TOKEN_FIELDS},
        tokens_complete=all_read and all(figures.tokens_complete for figures in counted),
        run_time_seconds=round(sum(figures.run_time_seconds for figures in counted), 2),
        run_time_complete=all_read and all(figures.run_time_complete for figures in counted),
        from_copy=tuple(from_copy),
        unread=tuple(unread),
        notes=tuple(notes),
        reviewers=tuple(reviewer_rows(tally)),
        reviewers_complete=all_read and all(figures.reviewers_complete for figures in counted),
    )


def task_metrics(
    paths: store.Paths,
    project: store.Project,
    state_read: store.StateRead,
    listed: Set[str],
    candidates: Optional[Mapping[str, str]] = None,
) -> Dict[str, TaskMetrics]:
    """``{task_id: TaskMetrics}`` for every task of ``project``. Read-only.

    Tasks are taken in id order, and a workflow linked to more than one is
    counted under the first only; each later one gets a note. The live
    figures come first, the latest copy only in their place. A workflow
    that ``candidates`` (``not_started_candidates``) names for its task and
    that has no folder yet has not run: it counts as complete, at zero.
    """
    records = state_read.data.get("tasks")
    records = records if isinstance(records, dict) else {}
    budget = _Budget()
    seen: Dict[str, str] = {}
    found: Dict[str, TaskMetrics] = {}
    for task_id in sorted(project.tasks):
        record = records.get(task_id)
        record = record if isinstance(record, dict) else {}
        ids: List[str] = []
        notes: List[str] = []
        for wf_id in _distinct_ids(record):
            if wf_id in seen:
                first = seen[wf_id]
                notes.append("workflow %s is counted under task %s, which links it first" % (wf_id, first))
                continue
            seen[wf_id] = task_id
            ids.append(wf_id)
        found[task_id] = _task(paths, task_id, record, ids, listed, budget, notes, candidates or {})
    return found


def outcomes(tasks: Iterable[Any]) -> Dict[str, Any]:
    """``{accepted, rejected, success_rate}`` from each task's stored ``state``.

    The rate is ``done / (done + rejected)`` to 4 places, or None when no task was decided.
    """
    states = [task.state for task in tasks]
    accepted, rejected = states.count("done"), states.count("rejected")
    decided = accepted + rejected
    return {
        "accepted": accepted,
        "rejected": rejected,
        "success_rate": round(accepted / decided, 4) if decided else None,
    }
