"""A work unit's run, from its claim to its clean: the state each step leaves in ``units.json``.

The library side of ``implement`` and its units. It returns facts and raises
refusals; the CLI prints them. A refusal's reason is a sentence all the same:
the CLI writes it into the job record too.

``ws.write_tree`` and ``worktrees_mod.create`` are called through their
modules, never imported by name, so a test can stand in for either.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import execution_tree, units_merge
from . import jobs as jobs_mod
from . import units as units_mod
from . import workspace as ws
from . import worktrees as worktrees_mod


class Refused(ValueError):
    """A unit that may not start; the message is what follows ``--unit NAME: ``."""


class Claimed(NamedTuple):
    """A unit ``claim`` recorded as running, with where it runs."""

    name: str
    #: Run in the user's tree, with no worktree and no merge.
    in_place: bool
    #: Where the agent runs: the unit's worktree, or the user's tree.
    cwd: str
    #: The unit's record before it was claimed, put back if the run is refused.
    previous: Optional[Dict[str, Any]]
    #: A link failed: the unit's own checks would run without its environment.
    checks_skipped: bool
    #: The ``implementation.worktree_files`` not copied in, each ``{"path", "reason"}``.
    copies_skipped: Tuple[Dict[str, str], ...] = ()


#: The key of a unit's record that says which answers it carried out (``questions.decisions_digest``).
DECISIONS = "decisions_sha256"

#: The key of an in-place unit's record that keeps what cleared stops showed of its earlier runs' edits.
SEEN = "check_seen"

#: The key of a unit's record that keeps :func:`review_files` of its merged runs under other answers.
EARLIER = "earlier"


# --------------------------------------------------------------------------- liveness


def may_still_run(workspace: ws.Workspace, record: Dict[str, Any]) -> bool:
    """Whether a running unit's run may still be going; False for a unit not running.

    By its job's worker, which outlives a coordinator that was killed, and by
    the record itself, as ``jobs.may_still_run`` reads one: the pid of the
    process that claimed it, which finishes the unit once the worker ended, or
    for a record with neither, its start.
    """
    if record.get("status") != units_mod.RUNNING:
        return False
    if record.get("job"):
        job = jobs_mod.read_job(workspace, str(record["job"]))
        if job is not None and (jobs_mod.may_still_run(job) or not record.get("pid")):
            return jobs_mod.may_still_run(job)
    return jobs_mod.may_still_run(record)


def _fail_gone_run(workspace: ws.Workspace, name: str, record: Dict[str, Any]) -> bool:
    """Record a unit whose run is gone as failed; False when its record has changed since it was read.

    Under the units lock, and only while the record is still that run's: a
    worker that finished in between has written how it ended.
    """
    with units_mod.locked(workspace):
        state = units_mod.load_state(workspace)
        current = state["units"].get(name)
        if not isinstance(current, dict) or current.get("status") != units_mod.RUNNING:
            return False
        if (current.get("job"), current.get("pid")) != (record.get("job"), record.get("pid")):
            return False
        current.update(status=units_mod.FAILED, finished_at=ws.utcnow())
        units_mod.save_state(workspace, state)
    return True


def reconcile(workspace: ws.Workspace) -> List[str]:
    """Record every running unit whose run is gone as failed, so it can be run again; their names.

    As ``jobs`` records a dead worker's job ``abandoned`` when it reads it.
    The job files are read outside the units lock, which is taken only to
    write.
    """
    entries = units_mod.load_state(workspace)["units"]
    failed: List[str] = []
    for name in sorted(entries):
        record = entries[name]
        if not isinstance(record, dict) or record.get("status") != units_mod.RUNNING:
            continue
        if may_still_run(workspace, record):
            continue
        if _fail_gone_run(workspace, name, record):
            failed.append(name)
    return failed


# --------------------------------------------------------------------------- claim


def refusal(
    found: Sequence[units_mod.Unit], entries: Dict[str, Dict[str, Any]], unit: units_mod.Unit, cap: int
) -> str:
    """Why ``unit`` cannot start now; "" when it can. Read under the units lock."""
    status = units_mod.status_of(entries, unit.name)
    if status == units_mod.RUNNING:
        return "it is already running"
    if status == units_mod.MERGED:
        return "it is already merged"
    if status == units_mod.CONFLICTED:
        return "it has conflicts to resolve: resolve them, then run: implement --continue"
    if status == units_mod.SUCCEEDED:
        return "its result is not merged yet: run implement without --unit, which merges it first"
    waiting = [dep for dep in unit.depends_on if units_mod.status_of(entries, dep) != units_mod.MERGED]
    if waiting:
        return "it depends on %s, not merged yet" % ", ".join(
            "%s (%s)" % (dep, units_mod.status_of(entries, dep)) for dep in waiting
        )
    running = [other.name for other in found if units_mod.status_of(entries, other.name) == units_mod.RUNNING]
    in_place = [name for name in running if (entries.get(name) or {}).get("in_place")]
    if in_place:
        return "%s is running in place, in the user's tree, and nothing may start beside it" % in_place[0]
    if len(running) >= cap:
        return "implementation.max_parallel is %d, and %s %s running" % (
            cap,
            ", ".join(running),
            "is" if len(running) == 1 else "are",
        )
    return ""


def _remove_left_worktrees(workspace: ws.Workspace, name: str, plan_sha256: str) -> None:
    """Remove the worktrees of ended runs that ``claim`` would refuse over: ``name``'s, or an earlier plan's.

    A cancelled, stopped or late run leaves its worktree, and so does one whose
    report had no ``## Conflicts``. Running the unit again is what lets it go.
    One that cannot be removed keeps its record, and ``claim`` refuses.
    """
    state = units_mod.load_state(workspace)
    same_plan = state.get("plan_sha256") == plan_sha256
    for each, record in sorted(state["units"].items()):
        if not isinstance(record, dict) or not record.get("worktree"):
            continue
        if record.get("status") == units_mod.RUNNING or (same_plan and each != name):
            continue
        if worktrees_mod.remove(workspace.root, record, each):
            with units_mod.locked(workspace):
                state = units_mod.load_state(workspace)
                current = state["units"].get(each)
                # Another run may have claimed the unit meanwhile: that worktree is its own.
                if isinstance(current, dict) and current.get("worktree") == record["worktree"]:
                    current["worktree"] = None
                    units_mod.save_state(workspace, state)


def _refuse_held(state: Dict[str, Any]) -> None:
    """``Refused`` while ``state``, an earlier plan's, still has a running unit or a worktree."""
    held = sorted(
        other
        for other, entry in state["units"].items()
        if isinstance(entry, dict) and (entry.get("worktree") or entry.get("status") == units_mod.RUNNING)
    )
    if held:
        raise Refused(
            "units of an earlier plan are still running, or their worktrees could not be "
            "removed (%s): cancel their jobs with `jobs cancel`, or delete the worktrees" % ", ".join(held)
        )


def _in_place_start(workspace: ws.Workspace, previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The record fields of a unit run in the user's tree, whose record before this run was ``previous``."""
    # An earlier in-place run that was cancelled or failed left its edits in
    # the tree: keep its base, so this run's diff covers both.
    earlier = previous or {}
    kept = earlier.get("in_place") and earlier.get("status") in (units_mod.CANCELLED, units_mod.FAILED)
    base_tree = earlier.get("base_tree") if kept else None
    check_tree = ""
    # Once a run was checked, so was all an earlier stop did not show.
    seen = [str(line) for line in earlier.get(SEEN) or []] if kept and not earlier.get("result_tree") else []
    cleared = _stop_cleared_since(workspace, earlier) if base_tree else []
    if not base_tree:
        base_tree = ws.write_tree(workspace.root, worktrees_mod.excludes(workspace)) or None
    elif earlier.get("result_tree") or cleared:
        # Its edits were checked, or shown to the human as a stop: what was changed
        # since is not this run's, so this run is checked from the tree it starts in.
        check_tree = ws.write_tree(workspace.root, worktrees_mod.excludes(workspace))
    else:
        check_tree = str(earlier.get("check_tree") or "")
    if cleared and not earlier.get("result_tree"):
        # A stop names its first kind only: what it did not show is still to be checked.
        seen = list(dict.fromkeys([*seen, *cleared]))
    return {
        "base_tree": base_tree,
        "base_commit": None,
        "worktree": None,
        "links": [],
        "checks_skipped": False,
        **({"check_tree": check_tree} if check_tree else {}),
        **({SEEN: seen} if check_tree and seen else {}),
    }


def claim(
    workspace: ws.Workspace,
    found: Sequence[units_mod.Unit],
    unit: units_mod.Unit,
    plan_sha256: str,
    max_parallel: int,
    copies: Sequence[str] = (),
    checked_copies: Sequence[str] = (),
    decisions: Optional[str] = None,
) -> Claimed:
    """Claim ``unit`` and make its worktree, given ``copies`` and ``checked_copies`` (``worktrees.create``).

    Raises ``Refused`` when it may not start. The checks and the claim are made
    under the units lock, so two units starting together cannot both pass the
    parallelism cap. Runs that are gone are recorded failed first
    (``reconcile``), so the checks see them as such. The git work is done after
    the lock is let go, with the unit already recorded as running.
    ``decisions`` is the digest of the answers it carries out
    (:func:`forget_other_answers` reads it).
    """
    name = unit.name
    reconcile(workspace)
    # Before an earlier run's worktree goes: a refused unit keeps it.
    reason = refusal(
        found, units_mod.records(units_mod.load_state(workspace), plan_sha256), unit, max_parallel
    )
    if reason:
        raise Refused("refused -- %s" % reason)
    _remove_left_worktrees(workspace, name, plan_sha256)
    with units_mod.locked(workspace):
        state = units_mod.load_state(workspace)
        if state.get("plan_sha256") != plan_sha256:
            _refuse_held(state)
            state = {"plan_sha256": plan_sha256, "units": {}}
        entries = {key: value for key, value in state["units"].items() if isinstance(value, dict)}
        reason = refusal(found, entries, unit, max_parallel)
        if reason:
            raise Refused("refused -- %s" % reason)
        in_place = units_mod.runs_in_place(found, state, name)
        previous = entries.get(name)
        if previous is not None and previous.get("worktree"):
            # Claimed again, the record would no longer name it, and nothing would remove it.
            raise Refused(
                "refused -- an earlier run's worktree could not be removed (%s): delete it first"
                % previous["worktree"]
            )
        # This process, until its coordinator names the worker's job
        # (:func:`name_jobs`): one killed before that is found gone by the pid.
        state["units"][name] = {
            "status": units_mod.RUNNING,
            "in_place": in_place,
            "job": None,
            "pid": os.getpid(),
            "pid_started": execution_tree.process_started(os.getpid()),
            "started_at": ws.utcnow(),
            DECISIONS: decisions,
        }
        if previous is not None and previous.get(EARLIER):
            state["units"][name][EARLIER] = previous[EARLIER]
        units_mod.save_state(workspace, state)
    if in_place:
        fields = _in_place_start(workspace, previous)
    else:
        try:
            fields = worktrees_mod.create(workspace, name, copies, checked_copies)
        except (worktrees_mod.WorktreeError, OSError) as exc:
            restore(workspace, name, previous)
            raise Refused("no worktree could be made: %s" % exc) from None
    units_mod.update(workspace, name, fields)
    return Claimed(
        name,
        in_place,
        workspace.root if in_place else str(fields["worktree"]),
        previous,
        bool(fields["checks_skipped"]),
        tuple(fields.get("copies_skipped") or ()),
    )


def name_jobs(workspace: ws.Workspace, job_ids: Mapping[str, str]) -> None:
    """Record the job each claimed unit's worker is to run as, before any starts: each digests the file."""
    with units_mod.locked(workspace):
        state = units_mod.load_state(workspace)
        for name, job in job_ids.items():
            state["units"][name]["job"] = job
        units_mod.save_state(workspace, state)


#: The stops that show the human the paths a run changed in its tree.
_TREE_STOPS = ("git-dir", "outside-repo", "protected", "symlink", "outside-plan")


def _stop_cleared_since(workspace: ws.Workspace, record: Dict[str, Any]) -> List[str]:
    """What the stops on the paths of this workflow's tree showed the human, of those recorded since
    ``record``'s run started and lifted by ``stop clear``; [] for none."""
    shown: List[str] = []
    started = str(record.get("started_at") or "")
    for event in workspace.read_state().get("events") or []:
        if not isinstance(event, dict) or event.get("stage") != "stop_clear":
            continue
        cleared = event.get("cleared")
        if not started or not isinstance(cleared, dict):
            continue
        later = cleared.get("later")
        for stop in [cleared, *(later if isinstance(later, list) else [])]:
            if (
                isinstance(stop, dict)
                and stop.get("kind") in _TREE_STOPS
                and isinstance(stop.get("detail"), list)
                and stop.get("workflow", workspace.workflow) == workspace.workflow
                and str(stop.get("at") or "") >= started
            ):
                shown += [str(line) for line in stop["detail"]]
    return shown


def forget_other_answers(workspace: ws.Workspace, plan_sha256: str, decisions: Optional[str]) -> List[str]:
    """Make each finished unit that carried out other answers than ``decisions`` pending; their names.

    It runs again: the plan is the same, so its record alone would say there
    is nothing left to run. What it merged stays in the tree, where the new
    run starts, so the files it changed outside the plan and those a person
    resolved stay named (:data:`EARLIER`); a result not merged yet is left
    out. A record that does not say what it carried out is kept as it is. A
    worktree that could not be removed when the unit ended is tried again,
    or ``claim`` would refuse the unit.
    """
    names: List[str] = []
    left: Dict[str, Dict[str, Any]] = {}
    with units_mod.locked(workspace):
        state = units_mod.load_state(workspace)
        for name, record in sorted(units_mod.records(state, plan_sha256).items()):
            status = record.get("status")
            if (
                status in (units_mod.MERGED, units_mod.SUCCEEDED)
                and DECISIONS in record
                and record[DECISIONS] != decisions
            ):
                record.update({"status": units_mod.PENDING, EARLIER: review_files(record)})
                names.append(name)
            if record.get("status") == units_mod.PENDING and record.get("worktree"):
                left[name] = record
        if names:
            units_mod.save_state(workspace, state)
    for name, record in left.items():
        if worktrees_mod.remove(workspace.root, record, name):
            units_mod.update(workspace, name, {"worktree": None})
    return names


def review_files(record: Mapping[str, Any]) -> Dict[str, List[str]]:
    """The files a reviewer is told of from a unit's record, those of its :data:`EARLIER` runs included."""
    earlier = record.get(EARLIER)
    earlier = earlier if isinstance(earlier, dict) else {}
    found = {
        key: list(dict.fromkeys(str(path) for path in [*(earlier.get(key) or []), *(record.get(key) or [])]))
        for key in ("resolved_files", "outside_files")
    }
    return {key: paths for key, paths in found.items() if paths}


def restore(workspace: ws.Workspace, name: str, previous: Optional[Dict[str, Any]]) -> None:
    """Put back the record a unit had before it was claimed."""
    with units_mod.locked(workspace):
        state = units_mod.load_state(workspace)
        if previous is None:
            state["units"].pop(name, None)
        else:
            state["units"][name] = previous
        units_mod.save_state(workspace, state)


def release(workspace: ws.Workspace, name: str, previous: Optional[Dict[str, Any]]) -> None:
    """Undo a claim whose run was refused its attempt: the worktree goes, the record is put back."""
    record = units_mod.load_state(workspace)["units"].get(name)
    if isinstance(record, dict):
        worktrees_mod.remove(workspace.root, record, name)
    restore(workspace, name, previous)


# --------------------------------------------------------------------------- the end of a run


def finish(workspace: ws.Workspace, name: str, ok: bool, result_tree: str) -> str:
    """Close a unit's run: write its diff, record how it ended, remove its worktree.

    ``result_tree`` is the tree ``stage_runner.check_units`` checked, and the
    one merged: written again here, it could hold what a process left behind
    changed after the check. A unit that ran in place and succeeded is
    ``merged``: its changes are already in the user's tree. Returns the status
    written; "", with nothing done, for a unit not running.
    """
    record = units_mod.load_state(workspace)["units"].get(name)
    if not isinstance(record, dict) or record.get("status") != units_mod.RUNNING:
        return ""
    in_place = bool(record.get("in_place"))
    worktree = None if in_place else record.get("worktree")
    links = worktrees_mod.links_of(record)
    fields: Dict[str, Any] = {"result_tree": result_tree, "finished_at": ws.utcnow()}
    if record.get("error"):
        fields["error"] = None  # an earlier run's
    base_tree = record.get("base_tree")
    if base_tree:
        code, diff, _ = ws.git(
            ["diff", "--binary", "--no-color", str(base_tree), result_tree], workspace.root
        )
        if code == 0:
            ws.write_text(os.path.join(workspace.units_dir, "%s.diff" % name), diff)
    if not ok:
        fields["status"] = units_mod.FAILED
    elif in_place:
        fields.update(status=units_mod.MERGED, merged_at=ws.utcnow())
        if base_tree:
            fields["outside_files"] = _outside_files(workspace, name, str(base_tree), result_tree, links)
    else:
        fields["status"] = units_mod.SUCCEEDED
    if worktree:
        fields["worktree"] = None if worktrees_mod.remove(workspace.root, record, name) else worktree
    units_mod.update(workspace, name, fields)
    return str(fields["status"])


def _outside_files(workspace: ws.Workspace, name: str, base: str, result: str, links: List[str]) -> List[str]:
    """The files unit ``name`` changed outside its ``files``, as its merge records them."""
    try:
        found = units_mod.parse(ws.read_text(workspace.plan_path))
        changed = units_merge.changed_paths(
            workspace.root, base, result, worktrees_mod.excludes(workspace, links)
        )
    except (units_mod.UnitsError, units_merge.MergeError):
        return []
    unit = next((entry for entry in found if entry.name == name), None)
    return units_merge.outside_files(unit.files, changed) if unit else []
