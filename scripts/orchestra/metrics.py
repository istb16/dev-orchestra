"""What the Epic measures, per task: ``report metrics`` (T3 plan, sections 6 and 7).

Why a module of its own. The Epic's targets are per *task* -- an issue --
and a task can take several workflows: one accepted, another started after
the acceptance to finish what it left. So the figures are not read off one
workflow's ``state.json`` but gathered over every workflow linked to the
task (``workflow.read_task``): whether its change reached main, what its
runs cost up to then, how often a human had to step in, and what the
reviewers found. ``report metrics`` prints them; ``health`` (``doctor``)
checks the ``merged`` finding it caches.

``merged`` is found from the accepted *content*, never a branch name: a
task is merged when a commit on main holds what a workflow of it accepted
at every path that change touched, whether it got there as a direct
commit, a fast-forward, a merge commit, a squash or a rebase.
``merged_at`` is the merge commit's date when the carrier is off main's
first-parent line, else the first reflog entry of main that holds it, else
-- labelled a lower bound -- the carrier's own date. The finding is kept in
the home (``home_state.Store.task_path``), sticky: once a tree is found
merged it is not searched again, until a later workflow of the task is
accepted. Only ``report metrics`` and ``doctor`` write it, and never under
a scope stop.

The cost of a task is summed per run from the run-end events, over the
window from its first design run to ``merged_at``: questioner runs before
the design are ``pre_design``, runs after the merge are listed apart, and
the difference from the ledger is ``unattributed``. A run with no price
(Codex prices none) makes the total a ``floor``.

The reviewer scorecard is ``scorecard.reviewer_scorecard`` over the same
inputs 1.x's ``cli_state._scorecard_inputs`` built, with each reviewer id
(``<provider>-<perspective>``) re-keyed by its perspective: a seat is a
perspective whichever vendor filled it, and the per-model rows the scorecard
already keeps say which model ran it.

Everything here is advisory (design 7.1): the records sit where the host
can write.
"""

from __future__ import annotations

import copy
import json
import os
import re
from datetime import timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import acceptance as acceptance_mod
from . import cast as cast_mod
from . import (
    home_state,
    interventions,
    ledger,
    pipeline,
    records,
    review_consolidation,
    review_tests,
    scorecard_render,
)
from . import scorecard as scorecard_mod
from . import status as status_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .tasks import Member, by_task, is_accepted, is_task, members

SCHEMA = 1

#: Said at the top of every report: the records are not out of the host's reach.
ADVISORY = "these records sit where the host can write (design 7.1)"

#: The Epic's targets: cost per issue through merge at most 1.5 times 1.6.0's
#: mean, and at most half of 1.6.0's 22 real bugs in a release sweep (design.md).
BASELINE_USD = 4.30
COST_FACTOR = 1.5
TARGET_USD = round(BASELINE_USD * COST_FACTOR, 2)
REAL_BUGS_TARGET = 11
BASELINE_DOC = "docs/v2/baseline-1.6.0.md"

#: A task's state.
MERGED = "merged"
ACCEPTED = "accepted"
RUNNING = "running"

#: Where ``merged_at`` was read from.
SOURCE_MERGE = "merge-commit"
SOURCE_REFLOG = "reflog"
SOURCE_COMMIT_DATE = "commit-date (no reflog; a lower bound)"

SOURCES = (SOURCE_MERGE, SOURCE_REFLOG, SOURCE_COMMIT_DATE)

#: Why an accepted task is not merged.
NO_TREE = "unmerged (no accepted tree)"
UNMERGED = "unmerged"
#: Said, not ``unmerged``, when the search stopped at the cap before it was through.
NOT_FOUND_WITHIN = "not found within %d commits"

#: A cap on the commits of ``base..main`` that touch the accepted paths, each one
#: checked with a git call of its own. Past it the search says so instead of
#: calling the task unmerged.
CARRIER_LIMIT = 200
#: The same with no paths to narrow the list (no base): a much smaller one.
CARRIER_LIMIT_NO_PATHS = 50

#: ``cost_label`` of a task with no design run recorded: left out of the comparison.
NO_DESIGN_RUN = "no-design-run"

#: A release's name as a sweep file may give it.
_RELEASE_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

#: The run-log stages a run of a seat ends with; the reviewing ones hold a round.
RUN_STAGES: Tuple[str, ...] = tuple(pipeline.CAST_EVENTS.values())
REVIEW_STAGES = (pipeline.CAST_EVENTS["design_review"], pipeline.CAST_EVENTS["review"])
DESIGN_STAGE = pipeline.CAST_EVENTS["design"]

#: The stamp every event's ``at`` is written in.
_STAMP = "%Y-%m-%dT%H:%M:%SZ"

#: The cached ``merged`` finding.
CACHE_SCHEMA = 1


class MetricsError(ValueError):
    """``report metrics`` refused: no workspace, a bad ref, an unknown task (exit 2)."""


# --------------------------------------------------------------------------- main


def _commit_of(root: str, ref: str) -> Optional[str]:
    """The commit ``ref`` names, through ``rev-parse --verify --end-of-options``; None when it names none."""
    if not ref or ref.startswith("-"):
        return None
    code, out, _ = ws.git(["rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}"], root)
    found = out.strip() if code == 0 else ""
    return found if ws.is_tree_id(found) else None


def resolve_main(root: str, given: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """``(ref, commit)`` of main: ``given``, else ``origin/HEAD``, ``main``, ``master``.

    A ``given`` ref that names no commit is :class:`MetricsError`; with none
    given and none found, ``(None, None)`` -- every task is then unmerged.
    """
    if given is not None:
        commit = _commit_of(root, given)
        if commit is None:
            raise MetricsError("--main %r names no commit" % given)
        return given, commit
    for ref in ("origin/HEAD", "main", "master"):
        commit = _commit_of(root, ref)
        if commit is not None:
            return ref, commit
    return None, None


# --------------------------------------------------------------------------- merged


def _utc(value: Any) -> Optional[str]:
    """An ISO stamp git printed, as the run log writes one (UTC, to the second); None if unreadable."""
    stamp = ws.parse_stamp(value)
    return stamp.astimezone(timezone.utc).strftime(_STAMP) if stamp is not None else None


def _lines(root: str, args: Sequence[str]) -> Optional[List[str]]:
    code, out, _ = ws.git(list(args), root)
    if code != 0:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def _committer_date(root: str, commit: str) -> Optional[str]:
    found = _lines(root, ["show", "-s", "--format=%cI", "--end-of-options", commit])
    return _utc(found[0]) if found else None


def _tree_readable(root: str, tree: str) -> bool:
    code, _, _ = ws.git(["cat-file", "-e", "--end-of-options", tree + "^{tree}"], root)
    return code == 0


def _base_of(root: str, group: Sequence[Member]) -> Optional[str]:
    """The earliest ``base_sha`` of the task's workflows that is still a commit."""
    linked = sorted(
        (str(member.link.get("linked_at") or ""), str(member.link.get("base_sha") or "")) for member in group
    )
    for _at, sha in linked:
        if ws.is_tree_id(sha) and _commit_of(root, sha) == sha:
            return sha
    return None


def _paths_of(member: Member, entry: Dict[str, Any], base: Optional[str]) -> List[str]:
    """The paths the accepted change touched, as acceptance counts them; [] when unknown.

    Only this workflow's own folder is left out (``acceptance.outside_workspace``):
    project configuration files are accepted content, and a merge that drops
    one does not hold the change.
    """
    if base is None:
        return []
    root = member.workspace.root
    base_tree = acceptance_mod.resolve_tree(root, base)
    if not base_tree:
        return []
    paths = review_tests.tree_diff_paths(root, base_tree, str(entry["tree"]))
    if not paths:
        return []
    return acceptance_mod.outside_workspace(member.workspace, paths)


def _first_parent_line(root: str, base: Optional[str], main: str) -> Optional[set]:
    """The commits of main's first-parent line after ``base``; None when git could not list them."""
    found = _lines(
        root, ["rev-list", "--first-parent", "--end-of-options", "%s..%s" % (base, main) if base else main]
    )
    return None if found is None else set(found)


def _integrating(root: str, commit: str, line: Optional[set], main: str) -> Optional[str]:
    """The commit that first brings ``commit`` onto main's first-parent line: itself, or the merge.

    None when ``commit`` is off the line and no merge of it can be found, and
    when the line itself could not be listed: nothing can be verified then.
    """
    if line is None:
        return None
    if commit in line:
        return commit
    merges = _lines(
        root,
        [
            "rev-list",
            "--first-parent",
            "--reverse",
            "--ancestry-path",
            "--end-of-options",
            "%s..%s" % (commit, main),
        ],
    )
    return merges[0] if merges else None


def _tree_of(root: str, commit: str) -> Optional[str]:
    found = _lines(root, ["show", "-s", "--format=%T", "--end-of-options", commit])
    return found[0] if found and ws.is_tree_id(found[0]) else None


def carrier(
    member: Member, entry: Dict[str, Any], base: Optional[str], main: str
) -> Tuple[Optional[str], int]:
    """``(commit, cut)``: the oldest commit of ``base..main`` that carries the accepted change.

    The range is searched, ``base`` bounding it. Past the cap -- at most
    :data:`CARRIER_LIMIT` commits touching the accepted paths, or
    :data:`CARRIER_LIMIT_NO_PATHS` when there are no paths to narrow the list
    -- the search is cut, to the newest commits, and ``cut`` is that cap
    (0 when it was not cut): with no carrier found then, the task is not
    known to be unmerged. The cap bounds the git calls, one per candidate.

    A candidate carries the change when it holds the accepted content at
    every path the change touched (:func:`_keeps_change`), so a squash or a
    rebase onto a main that moved on elsewhere is found too.

    Oldest first: with a ``--no-ff`` merge both the task's commit and the
    merge carry the tree, and the commit is the carrier. A carrier found on a
    side branch counts only when the commit that first brings it onto main's
    first-parent line (the merge) holds the accepted content too: a conflict
    resolved by dropping one of the changes does not make the task merged.
    """
    root = member.workspace.root
    paths = _paths_of(member, entry, base)
    limit = CARRIER_LIMIT if paths else CARRIER_LIMIT_NO_PATHS
    args = ["log", "--format=%H %T", "-n", str(limit + 1), "--end-of-options"]
    args.append("%s..%s" % (base, main) if base else main)
    if paths:
        args.append("--")
        args.extend(":(literal)" + path for path in paths)
    found = _lines(root, args) or []
    cut = limit if len(found) > limit else 0
    line = _first_parent_line(root, base, main)
    for item in reversed(found[:limit]):
        commit, _sep, commit_tree = item.partition(" ")
        if not ws.is_tree_id(commit) or not ws.is_tree_id(commit_tree):
            continue
        if not _keeps_change(member, entry, commit_tree, paths):
            continue
        joined = _integrating(root, commit, line, main)
        if joined is None:
            continue
        if joined != commit and not _keeps_change(member, entry, _tree_of(root, joined), paths):
            continue
        return commit, cut
    return None, cut


def _keeps_change(
    member: Member, entry: Dict[str, Any], joined_tree: Optional[str], paths: List[str]
) -> bool:
    """Whether a commit's tree holds the accepted content at every path the accepted change touched.

    Only those paths: main may have moved on elsewhere between the
    acceptance and the merge, and that does not undo the task. Without the
    paths (no base), the whole accepted tree must match.
    """
    if joined_tree is None:
        return False
    tree = str(entry["tree"])
    if joined_tree == tree:
        return True
    if not paths:
        return bool(acceptance_mod.check(member.workspace, entry, joined_tree)["matches"])
    differing = review_tests.tree_diff_paths(member.workspace.root, tree, joined_tree)
    return differing is not None and not set(differing) & set(paths)


def _reflog_ref(root: str, ref: str) -> str:
    """The ref whose reflog git keeps for ``ref``.

    A symbolic one (``origin/HEAD``) is followed to its target: git keeps no
    reflog for it.
    """
    # ``--end-of-options`` is echoed back by ``rev-parse``: the name is the
    # last line. Only a full ``refs/`` name is followed further, so nothing
    # that could read as an option reaches ``symbolic-ref``.
    code, out, _ = ws.git(["rev-parse", "--symbolic-full-name", "--end-of-options", ref], root)
    names = [line for line in out.strip().splitlines() if line != "--end-of-options"] if code == 0 else []
    full = names[-1] if names else ""
    if not full.startswith("refs/"):
        return ref
    for _hop in range(5):
        code, out, _ = ws.git(["symbolic-ref", "-q", full], root)
        target = out.strip()
        if code != 0 or not target.startswith("refs/"):
            break
        full = target
    return full


def _reflog_time(root: str, ref: str, commit: str, main: str) -> Optional[str]:
    """When ``ref`` first held ``commit``, from its reflog; None without such an entry."""
    descendants = _lines(root, ["rev-list", "--ancestry-path", "--end-of-options", "%s..%s" % (commit, main)])
    holding = set(descendants or [])
    holding.add(commit)
    entries = _lines(
        root,
        [
            "reflog",
            "show",
            "--date=iso-strict",
            "--format=%H%x09%gd",
            "--end-of-options",
            _reflog_ref(root, ref),
        ],
    )
    for line in reversed(entries or []):
        sha, _sep, selector = line.partition("\t")
        if sha not in holding:
            continue
        start, end = selector.find("@{"), selector.rfind("}")
        if start < 0 or end <= start:
            continue
        found = _utc(selector[start + 2 : end])
        if found is not None:
            return found
    return None


def merged_at(
    root: str, commit: str, ref: Optional[str], main: str, base: Optional[str]
) -> Tuple[Optional[str], str]:
    """``(merged_at, merged_at_source)`` of the carrier ``commit`` on ``main``."""
    line = _first_parent_line(root, base, main)
    if line is not None and commit not in line:
        merge = _integrating(root, commit, line, main)
        if merge is not None:
            return _committer_date(root, merge), SOURCE_MERGE
    if ref:
        found = _reflog_time(root, ref, commit, main)
        if found is not None:
            return found, SOURCE_REFLOG
    return _committer_date(root, commit), SOURCE_COMMIT_DATE


def _accepted_at(member: Member) -> str:
    return str(member.state[acceptance_mod.STAGE].get("accepted_at") or "")


def _accepted_newest_first(group: Sequence[Member]) -> List[Member]:
    found = [member for member in group if is_accepted(member)]
    found.sort(key=_accepted_at, reverse=True)
    return found


def _newest_tree(group: Sequence[Member]) -> Optional[str]:
    """The tree of the task's latest accepted workflow that recorded one; None when none did."""
    for member in _accepted_newest_first(group):
        entry = acceptance_mod.entry_of(member.state)
        if entry is not None:
            return str(entry["tree"])
    return None


def _no_merge(reason: str, capped: bool = False) -> Dict[str, Any]:
    """An unmerged finding; ``capped`` when the search was cut before it was through."""
    return {
        "merged": False,
        "reason": reason,
        "capped": capped,
        "sha": None,
        "at": None,
        "source": None,
        "tree": None,
    }


def find_merged(
    root: str, group: Sequence[Member], ref: Optional[str], main: Optional[str]
) -> Dict[str, Any]:
    """Whether the task's accepted change is on ``main``: ``{merged, reason, sha, at, source, tree}``.

    The latest accepted workflow is tried first, then the earlier ones.
    """
    accepted = _accepted_newest_first(group)
    if not accepted:
        return _no_merge("")
    usable = False
    cut_at = 0
    base = _base_of(root, group) if main else None
    for member in accepted:
        entry = acceptance_mod.entry_of(member.state)
        if entry is None or not _tree_readable(root, str(entry["tree"])):
            continue
        usable = True
        if main is None:
            continue
        found, cut = carrier(member, entry, base, main)
        cut_at = cut_at or cut
        if found is None:
            continue
        at, source = merged_at(root, found, ref, main, base)
        return {"merged": True, "reason": "", "sha": found, "at": at, "source": source, "tree": entry["tree"]}
    if cut_at:
        return _no_merge(NOT_FOUND_WITHIN % cut_at, capped=True)
    return _no_merge(UNMERGED if usable else NO_TREE)


# --------------------------------------------------------------------------- the cache


def read_cache(store: Optional[home_state.Store], task: str) -> Optional[Dict[str, Any]]:
    """The cached ``merged`` finding of ``task``, or None."""
    if store is None:
        return None
    found = ws.read_json(store.task_path(task), None)
    if not isinstance(found, dict) or found.get("task") != task or not ws.is_tree_id(found.get("merged_sha")):
        return None
    return found


def cache_holds(root: str, cached: Dict[str, Any], main: str) -> bool:
    """Whether a cached finding's commit is still on ``main``.

    ``report metrics`` never rechecks a cached finding; ``doctor`` does.
    """
    code, _, _ = ws.git(["merge-base", "--is-ancestor", str(cached["merged_sha"]), main], root)
    return code == 0


def write_cache(store: home_state.Store, task: str, merged: Dict[str, Any], ref: Optional[str]) -> bool:
    """Keep a ``merged`` finding; False when it could not be written (nothing is kept for one not merged)."""
    if not merged.get("merged"):
        return True
    path = store.task_path(task)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ws.write_json(
            path,
            {
                "schema": CACHE_SCHEMA,
                "task": task,
                "tree": merged["tree"],
                "merged_sha": merged["sha"],
                "merged_at": merged["at"],
                "merged_at_source": merged["source"],
                "main": ref,
                "found_at": ws.utcnow(),
            },
        )
    except OSError:
        return False
    return True


def cache_applies(cached: Optional[Dict[str, Any]], group: Sequence[Member], ref: Optional[str]) -> bool:
    """Whether a cached finding is one to use for ``group`` on ``ref``: the one rule, for ``doctor`` too.

    A finding is only as good as the main it was found on: one cached against
    another ref does not apply. Nor does one for a tree no workflow of the
    task accepted, or whose date or source is not what this module writes.
    """
    if cached is None or cached.get("main") != ref:
        return False
    trees = {str((acceptance_mod.entry_of(member.state) or {}).get("tree") or "") for member in group}
    if cached.get("tree") not in trees:
        return False
    at = cached.get("merged_at")
    return cached.get("merged_at_source") in SOURCES and (at is None or ws.parse_stamp(at) is not None)


def _from_cache(
    cached: Optional[Dict[str, Any]], group: Sequence[Member], ref: Optional[str]
) -> Optional[Dict[str, Any]]:
    """The cached finding when it applies (:func:`cache_applies`), as a ``merged`` finding."""
    if cached is None or not cache_applies(cached, group, ref):
        return None
    return {
        "merged": True,
        "reason": "",
        "sha": cached["merged_sha"],
        "at": cached.get("merged_at"),
        "source": cached.get("merged_at_source"),
        "tree": cached.get("tree"),
        "cached": True,
    }


def merged_of(
    root: str,
    store: Optional[home_state.Store],
    task: str,
    group: Sequence[Member],
    ref: Optional[str],
    main: Optional[str],
    write: bool,
) -> Dict[str, Any]:
    """The task's ``merged`` finding: the sticky cache, else searched (and kept when ``write``).

    The cache is used only while it is for the newest accepted tree: once a
    later workflow of the task is accepted, the search runs again, newest
    first, so that change is found when it reaches main (an earlier one
    still counts until then).
    """
    cached = _from_cache(read_cache(store, task), group, ref)
    if cached is not None and cached["tree"] == _newest_tree(group):
        return cached
    found = find_merged(root, group, ref, main)
    if write and found["merged"] and (store is None or not write_cache(store, task, found, ref)):
        found["uncached"] = True  # said in the output: the finding is searched again next time
    return found


# --------------------------------------------------------------------------- cost


def _cost(usage: Any) -> Optional[float]:
    found = usage.get("cost_usd") if isinstance(usage, dict) else None
    return float(found) if ws.is_number(found) else None


def runs_of(member: Member) -> List[Dict[str, Any]]:
    """Each run of a seat the workflow's run log ended: ``{workflow, stage, at, cost_usd}``.

    A reviewing stage's event holds a round: each reviewer that was
    ``invoked`` is a run. Any other run-end event is one run when a CLI was
    invoked.
    """
    found: List[Dict[str, Any]] = []
    for event in member.state.get("events") or []:
        if not isinstance(event, dict) or event.get("stage") not in RUN_STAGES:
            continue
        stage, at = str(event["stage"]), event.get("at")
        if stage in REVIEW_STAGES:
            usages = [run.get("usage") for run in event.get("reviewers") or [] if _invoked(run)]
        else:
            usages = [event.get("usage")] if event.get("invoked") else []
        for usage in usages:
            found.append({"workflow": member.workflow, "stage": stage, "at": at, "cost_usd": _cost(usage)})
    return found


def _invoked(run: Any) -> bool:
    return isinstance(run, dict) and bool(run.get("invoked"))


def _ledger_cost(member: Member) -> float:
    try:
        return float(ledger.token_report_of(member.state.get("ledger") or {})["totals"]["cost_usd"] or 0.0)
    except (ValueError, TypeError, AttributeError, KeyError):
        return 0.0


def cost_window(group: Sequence[Member], merged_at_stamp: Optional[str]) -> Dict[str, Any]:
    """What the task's runs cost from its first design run to ``merged_at``, both ends counted.

    Runs before the first design run are ``pre_design``; runs after
    ``merged_at`` are listed in ``after_merge``. A task not merged counts
    every run from its first design run on. A task with no design run to start
    from (none invoked, or none with a readable ``at``) has no window: it is
    labelled :data:`NO_DESIGN_RUN`, never ``complete`` at $0.
    """
    runs = [run for member in group for run in runs_of(member)]
    designs = [ws.epoch_of(run["at"]) for run in runs if run["stage"] == DESIGN_STAGE]
    first = min((at for at in designs if at is not None), default=None)
    end = ws.epoch_of(merged_at_stamp) if merged_at_stamp else None
    counted: List[Dict[str, Any]] = []
    pre: List[Dict[str, Any]] = []
    after: List[Dict[str, Any]] = []
    for run in runs:
        at = ws.epoch_of(run["at"])
        if first is None or (at is not None and at < first):
            pre.append(run)
        elif end is not None and at is not None and at > end:
            after.append(run)
        else:
            counted.append(run)
    priced = [run for run in counted if run["cost_usd"] is not None]
    every = sum(run["cost_usd"] or 0.0 for run in runs)
    label = NO_DESIGN_RUN if first is None else "floor" if len(priced) < len(counted) else "complete"
    return {
        "cost_usd": round(sum(run["cost_usd"] or 0.0 for run in counted), 6),
        "pre_design_usd": round(sum(run["cost_usd"] or 0.0 for run in pre), 6),
        "runs": len(counted),
        "priced_runs": len(priced),
        "cost_label": label,
        "after_merge": after,
        "unattributed": round(sum(_ledger_cost(member) for member in group) - every, 6),
    }


# --------------------------------------------------------------------------- interventions and the chain


def _reanchored_at(workspace: ws.Workspace) -> Optional[str]:
    """The ``ts`` of the newest ``reanchor`` node of the journal: nothing before it is verified."""
    found: Optional[str] = None
    text = ws.read_text(workspace.chain_path, "")
    for line in text.splitlines():
        try:
            node = json.loads(line)
        except ValueError:
            continue
        if isinstance(node, dict) and node.get("op") == "reanchor" and isinstance(node.get("ts"), str):
            found = node["ts"]
    return found


def _rotated(workspace: ws.Workspace) -> int:
    try:
        names = os.listdir(workspace.dir)
    except OSError:
        return 0
    return sum(1 for name in names if records.is_record_file(name) and name.startswith("chain.broken-"))


def records_of(group: Sequence[Member]) -> Dict[str, Dict[str, Any]]:
    """Each workflow's records as ``status`` shows them (``status.records_section``): a dry-run verify."""
    return {member.workflow: status_mod.records_section(member.workspace) for member in group}


def task_interventions(
    group: Sequence[Member], found: Dict[str, Dict[str, Any]]
) -> Tuple[Dict[str, Any], bool]:
    """``({total, by_kind}, verified)`` over the task's workflows."""
    by_kind: Dict[str, int] = {}
    for member in group:
        counts = ((found[member.workflow].get("interventions") or {}).get("by_kind")) or {}
        for kind, count in counts.items():
            by_kind[kind] = by_kind.get(kind, 0) + int(count or 0)
    verified = all(
        found[member.workflow].get("verified") is True and not found[member.workflow].get("reanchored")
        for member in group
    )
    return {"total": sum(by_kind.values()), "by_kind": by_kind}, verified


def chain_section(group: Sequence[Member], found: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """The journal of every workflow read: verified, broken, edited, re-anchored, rotated."""
    section: Dict[str, Any] = {
        "workflows": len(group),
        "verified": 0,
        "broken": [],
        "unrecorded_edits": [],
        "reanchored": [],
        "rotated": 0,
        "errors": [],
    }
    for member in group:
        seen = found[member.workflow]
        section["rotated"] += _rotated(member.workspace)
        if seen.get("error"):
            section["errors"].append({"workflow": member.workflow, "error": seen["error"]})
            continue
        if seen.get("verified"):
            section["verified"] += 1
        if seen.get("broken"):
            section["broken"].append(member.workflow)
        if seen.get("unrecorded_edits"):
            section["unrecorded_edits"].append(member.workflow)
        if seen.get("reanchored"):
            section["reanchored"].append(
                {"workflow": member.workflow, "unverified_before": _reanchored_at(member.workspace)}
            )
    return section


# --------------------------------------------------------------------------- the scorecard, by perspective


def _every_perspective() -> List[str]:
    names = {name for stage in cast_mod.PERSPECTIVES.values() for name in stage}
    return sorted(names, key=len, reverse=True)


def perspective_of(reviewer_id: Any) -> str:
    """``<provider>-<perspective>`` read as its perspective; any other id as it is."""
    text = str(reviewer_id or "?")
    for name in _every_perspective():
        if text.endswith("-" + name):
            return name
    return text


def rekeyed(item: Dict[str, Any]) -> Dict[str, Any]:
    """A scorecard input with every reviewer id re-keyed by :func:`perspective_of`: a copy."""
    item = copy.deepcopy(item)
    for event in item.get("events") or []:
        if not isinstance(event, dict):
            continue
        for run in event.get("reviewers") or []:
            if isinstance(run, dict) and "id" in run:
                run["id"] = perspective_of(run["id"])
        plan = event.get("optimization")
        if isinstance(plan, dict):
            for record in plan.get("conditional") or []:
                if isinstance(record, dict) and record.get("id"):
                    record["id"] = perspective_of(record["id"])
    for report in item.get("rounds") or []:
        if not isinstance(report, dict):
            continue
        for finding in report.get("findings") or []:
            if isinstance(finding, dict) and isinstance(finding.get("reported_by"), list):
                names: List[str] = []
                for name in finding["reported_by"]:
                    key = perspective_of(name)
                    if key not in names:
                        names.append(key)
                finding["reported_by"] = names
    return item


def _finished(event: Dict[str, Any]) -> Dict[str, Any]:
    """A review round's event as the scorecard reads it: a round whose seats all ran is finished.

    2.0 records a round where every seat failed as ``failed``
    (``stage_runner.finish_reviews``); 1.x recorded it ``ok``, and the
    scorecard counts such a round as one no reviewer reviewed -- paid for,
    with nothing to read. Its seats' entries say it ran.
    """
    if event.get("status") == "failed" and any(isinstance(run, dict) for run in event.get("reviewers") or []):
        return dict(event, status="ok")
    return event


def scorecard_inputs(group: Sequence[Member]) -> List[Dict[str, Any]]:
    """One input per workflow and stage, as 1.x's ``cli_state._scorecard_inputs`` built them, re-keyed."""
    inputs: List[Dict[str, Any]] = []
    for member in group:
        events = [_finished(event) for event in member.state.get("events") or [] if isinstance(event, dict)]
        for stage, scope, event_stage in (
            ("code", member.workspace, pipeline.CAST_EVENTS["review"]),
            ("design", member.workspace.design_review(), pipeline.CAST_EVENTS["design_review"]),
        ):
            item = {
                "workflow": member.workflow,
                "stage": stage,
                "events": [event for event in events if event.get("stage") == event_stage],
                "rounds": review_consolidation.recorded_rounds(scope),
            }
            inputs.append(rekeyed(item))
    return inputs


def perspectives(group: Sequence[Member]) -> Dict[str, Any]:
    """The reviewer scorecard over ``group``, by perspective (and, within it, by model)."""
    return scorecard_mod.reviewer_scorecard(scorecard_inputs(group))


# --------------------------------------------------------------------------- real bugs


def real_bugs(container: str, root: str) -> Dict[str, Any]:
    """The real bugs each release sweep found, from ``<container>/releases/*/sweep.json`` (T5).

    ``root`` is the repository's, which the reason names the container
    relative to.
    """
    directory = os.path.join(container, "releases")
    paths: List[str] = []
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name, "sweep.json")
            if os.path.isfile(path):
                paths.append(path)
    if not paths:
        try:
            shown_container = os.path.relpath(container, root)
        except ValueError:  # another drive
            shown_container = container
        where = os.path.join(shown_container, "releases", "*", "sweep.json")
        return {"status": "not-measured", "reason": "no %s (T5)" % where.replace(os.sep, "/"), "releases": []}
    releases: List[Dict[str, Any]] = []
    for path in paths:
        data = ws.read_json(path, None)
        if isinstance(data, dict) and ws.is_int(data.get("real_bugs")):
            name, cost = data.get("release"), data.get("cost_usd")
            releases.append(
                {
                    "release": name
                    if isinstance(name, str) and _RELEASE_NAME.match(name)
                    else os.path.basename(os.path.dirname(path)),
                    "real_bugs": data["real_bugs"],
                    "cost_usd": cost if ws.is_number(cost) else None,
                }
            )
    if not releases:
        return {"status": "not-measured", "reason": "no sweep.json holds a real_bugs count", "releases": []}
    return {"status": "measured", "reason": None, "releases": releases}


# --------------------------------------------------------------------------- the report


def _selected(
    grouped: Dict[str, List[Member]], task: Optional[str], workflow: Optional[str]
) -> Dict[str, List[Member]]:
    if task is not None:
        try:
            wanted = workflow_mod.parse_task(task)
        except workflow_mod.WorkflowError as exc:
            raise MetricsError(str(exc)) from None
        if wanted not in grouped:
            raise MetricsError("no workflow here is linked to task %r" % wanted)
        grouped = {wanted: grouped[wanted]}
    if workflow:
        owning = [name for name, group in grouped.items() if any(m.workflow == workflow for m in group)]
        if not owning:
            raise MetricsError("no workflow %r here" % workflow)
        grouped = {name: grouped[name] for name in owning}
    return grouped


def task_entry(
    root: str,
    store: Optional[home_state.Store],
    task: str,
    group: Sequence[Member],
    ref: Optional[str],
    main: Optional[str],
    write: bool,
    found: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """One ``tasks[]`` entry of the report."""
    merged = merged_of(root, store, task, group, ref, main, write)
    accepted = any(is_accepted(member) for member in group)
    state = MERGED if merged["merged"] else ACCEPTED if accepted else RUNNING
    window = cost_window(group, merged["at"] if merged["merged"] else None)
    counts, verified = task_interventions(group, found)
    entry: Dict[str, Any] = {
        "task": task,
        "state": state,
        "merged_sha": merged["sha"],
        "merged_at": merged["at"],
        "merged_at_source": merged["source"],
    }
    entry.update(
        {
            "cost_usd": window["cost_usd"],
            "pre_design_usd": window["pre_design_usd"],
            "runs": window["runs"],
            "priced_runs": window["priced_runs"],
            "cost_label": window["cost_label"],
            "in_comparison": state == MERGED and window["cost_label"] != NO_DESIGN_RUN,
            "after_merge": window["after_merge"],
            "unattributed": window["unattributed"],
            "workflows": [
                {
                    "workflow": member.workflow,
                    "kind": member.link.get("kind") if not member.problem else None,
                    "accepted": is_accepted(member),
                    "task_problem": member.problem or None,
                }
                for member in group
            ],
            "interventions": counts,
            "interventions_verified": verified,
        }
    )
    # Said in the text, beside the state; not a key of tasks[] (section 7).
    entry["_reason"] = merged["reason"]
    entry["_uncached"] = bool(merged.get("uncached"))
    # A key of tasks[], not prose: the search stopped at its cap, so "unmerged" is not known.
    entry["search_capped"] = bool(merged.get("capped"))
    entry["fix_checks"] = fix_checks(group)
    return entry


def fix_checks(group: Sequence[Member]) -> Dict[str, int]:
    """How many fix checks ended in each event status: a deferred one is ``pending``, never ``ok``."""
    counts: Dict[str, int] = {}
    for member in group:
        for event in member.state.get("events") or []:
            if isinstance(event, dict) and event.get("stage") == pipeline.CAST_EVENTS["fix_check"]:
                status = str(event.get("status") or "")
                counts[status] = counts.get(status, 0) + 1
    return dict(sorted(counts.items()))


def _per_accepted(tasks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    accepted = [task for task in tasks if task["state"] in (MERGED, ACCEPTED)]
    by_kind: Dict[str, int] = {}
    for task in accepted:
        for kind, count in task["interventions"]["by_kind"].items():
            by_kind[kind] = by_kind.get(kind, 0) + int(count)
    total = sum(by_kind.values())
    n = len(accepted)
    return {
        "accepted_tasks": n,
        "total": total,
        "per_task": round(total / n, 4) if n else None,
        "by_kind": {kind: (round(count / n, 4) if n else None) for kind, count in by_kind.items()},
    }


def _cost_per_issue(tasks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    compared = [task for task in tasks if task["in_comparison"]]
    mean = round(sum(task["cost_usd"] for task in compared) / len(compared), 6) if compared else None
    return {
        "merged_tasks": len(compared),
        "mean_usd": mean,
        "target_usd": TARGET_USD,
        "within_target": None if mean is None else mean <= TARGET_USD,
        "floor": any(task["cost_label"] == "floor" for task in compared),
    }


def build(
    ctx: Any,
    task: Optional[str] = None,
    main_given: Optional[str] = None,
    workflow: Optional[str] = None,
    write: bool = True,
) -> Dict[str, Any]:
    """The report ``report metrics`` prints; :class:`MetricsError` for what it refuses."""
    root, container = ctx.root, ctx.workspace.container
    found_members = members(root, container)
    if not found_members:
        raise MetricsError("no workflow here to report on: run `start --request FILE` first")
    # A range review and a sweep's chunks are no task; what a sweep cost is in ``real_bugs``.
    grouped = _selected(by_task([member for member in found_members if is_task(member)]), task, workflow)
    ref, main = resolve_main(root, main_given)
    every = [member for group in grouped.values() for member in group]
    found = records_of(every)
    tasks = [
        task_entry(root, ctx.store, name, group, ref, main, write, found) for name, group in grouped.items()
    ]
    return {
        "schema": SCHEMA,
        "advisory": ADVISORY,
        "main": {"ref": ref, "sha": main},
        "targets": {
            "cost_per_issue_usd": TARGET_USD,
            "baseline_usd": BASELINE_USD,
            "factor": COST_FACTOR,
            "real_bugs": REAL_BUGS_TARGET,
            "baseline": BASELINE_DOC,
        },
        "tasks": tasks,
        "interventions": _per_accepted(tasks),
        "cost_per_issue": _cost_per_issue(tasks),
        "real_bugs": real_bugs(container, root),
        "perspectives": perspectives(every),
        "overrides": {"cast_set": None},
        "chain": chain_section(every, found),
    }


def public(report: Dict[str, Any]) -> Dict[str, Any]:
    """``report`` as ``--json`` prints it: without the keys only the text reads."""
    shown = dict(report)
    shown["tasks"] = [
        {key: value for key, value in task.items() if not key.startswith("_")} for task in report["tasks"]
    ]
    return shown


# --------------------------------------------------------------------------- the text


def _usd(value: Any) -> str:
    return "$%.2f" % float(value or 0.0)


def _state_text(task: Dict[str, Any]) -> str:
    if task["state"] == MERGED:
        day = str(task["merged_at"] or "")[:10] or "?"
        return "merged %s (%s, %s)" % (day, str(task["merged_sha"])[:7], task["merged_at_source"])
    if task["state"] == ACCEPTED:
        reason = str(task.get("_reason") or "")
        if reason == NO_TREE:
            return NO_TREE
        return "accepted (%s)" % reason if task.get("search_capped") else "unmerged (accepted)"
    return RUNNING


def _cost_text(task: Dict[str, Any]) -> str:
    text = _usd(task["cost_usd"])
    notes: List[str] = []
    if task["cost_label"] == NO_DESIGN_RUN:
        notes.append("no design run recorded, so no window to count")
    if task["cost_label"] == "floor":
        notes.append("a floor: %d of %d runs priced" % (task["priced_runs"], task["runs"]))
    if task["pre_design_usd"]:
        notes.append("pre-design %s" % _usd(task["pre_design_usd"]))
    if task["after_merge"]:
        notes.append("%d run(s) after the merge, not counted" % len(task["after_merge"]))
    if abs(task["unattributed"]) >= 0.005:
        notes.append("%s unattributed" % _usd(task["unattributed"]))
    if notes:
        text += " (%s)" % "; ".join(notes)
    if not task["in_comparison"]:
        text += "  excluded from the cost comparison"
    return text


def render(report: Dict[str, Any]) -> List[str]:
    """``report`` as the text ``report metrics`` prints, a control character shown as ``\\xNN``."""
    lines = ["report metrics -- advisory: %s" % report["advisory"]]
    main = report["main"]
    lines.append(
        "main: %s @ %s" % (main["ref"], str(main["sha"])[:7])
        if main["ref"]
        else "main: none found (origin/HEAD, main, master): every task is unmerged"
    )
    lines.append("Tasks")
    for task in report["tasks"]:
        count = task["interventions"]["total"]
        lines.append(
            "  %-12s %-36s %s  %s%s"
            % (
                task["task"],
                _state_text(task),
                _cost_text(task),
                ws.plural(count, "intervention"),
                "" if task["interventions_verified"] else " (records not verified)",
            )
        )
        if task["fix_checks"]:
            shown = ", ".join("%s %d" % (status, n) for status, n in task["fix_checks"].items())
            lines.append("    fix checks: %s" % shown)
    uncached = [str(task["task"]) for task in report["tasks"] if task.get("_uncached")]
    if uncached:
        lines.append(
            "Not cached (the home cannot be written): the merged finding of %s; searched again next time"
            % ", ".join(uncached)
        )
    per = report["interventions"]
    if per["accepted_tasks"]:
        lines.append(
            "Manual interventions per accepted task: %.2f (%d over %d)"
            % (per["per_task"], per["total"], per["accepted_tasks"])
        )
        lines.append(
            "  "
            + "  ".join("%s %s" % (kind, _rate(per["by_kind"].get(kind))) for kind in _kinds(per["by_kind"]))
        )
    else:
        lines.append("Manual interventions per accepted task: no task accepted yet")
    cost = report["cost_per_issue"]
    target = "target <= $%.2f = %s x $%.2f" % (TARGET_USD, COST_FACTOR, BASELINE_USD)
    if cost["merged_tasks"]:
        lines.append(
            "Cost per issue through merge: %s, mean %s%s (%s)"
            % (
                ws.plural(cost["merged_tasks"], "merged task"),
                _usd(cost["mean_usd"]),
                ", a floor" if cost["floor"] else "",
                target,
            )
        )
    else:
        lines.append("Cost per issue through merge: no merged task yet (%s)" % target)
    bugs = report["real_bugs"]
    if bugs["status"] == "measured":
        shown = ", ".join(
            "%d in %s%s"
            % (
                entry["real_bugs"],
                entry["release"],
                "" if entry["cost_usd"] is None else " (sweep %s)" % _usd(entry["cost_usd"]),
            )
            for entry in bugs["releases"]
        )
        lines.append(
            "Real bugs in the release sweep: %s; target <= %d (%s)" % (shown, REAL_BUGS_TARGET, BASELINE_DOC)
        )
    else:
        lines.append(
            "Real bugs in the release sweep: not measured -- %s; target <= %d (%s)"
            % (bugs["reason"], REAL_BUGS_TARGET, BASELINE_DOC)
        )
    lines.extend(scorecard_render.rows(report["perspectives"]))
    lines.append(_chain_text(report["chain"]))
    # Every string here may come from a file the host can edit: a release name,
    # a cached date, a reviewer id or model name, a journal's words.
    return [plain(line) for line in lines]


def _kinds(by_kind: Dict[str, Any]) -> List[str]:
    return list(interventions.KINDS) + sorted(kind for kind in by_kind if kind not in interventions.KINDS)


def _rate(value: Any) -> str:
    return "0" if not value else "%.2f" % value


def _chain_text(chain: Dict[str, Any]) -> str:
    text = "Chain: %d of %s verified" % (chain["verified"], ws.plural(chain["workflows"], "workflow"))
    if chain["broken"]:
        text += "; broken: %s" % ", ".join(chain["broken"])
    if chain["unrecorded_edits"]:
        text += "; edited by hand, not yet recorded: %s" % ", ".join(chain["unrecorded_edits"])
    for entry in chain["reanchored"]:
        before = entry["unverified_before"] or "?"
        text += "; %s re-anchored (unverified before %s)" % (entry["workflow"], before)
    if chain["rotated"]:
        text += "; %s rotated" % ws.plural(chain["rotated"], "segment")
    for entry in chain["errors"]:
        text += "; %s not verified: %s" % (entry["workflow"], entry["error"])
    return text


def report_metrics(ctx: Any, task: Optional[str], main: Optional[str], workflow: Optional[str]) -> int:
    """``report metrics``: 0, or 2 for no workspace, a bad ref or an unknown task."""
    try:
        report = build(ctx, task, main, workflow, write=True)
    except MetricsError as exc:
        err(str(exc))
        return 2
    if ctx.as_json:
        emit_json(public(report))
        return 0
    for line in render(report):
        out(line)
    return 0
