"""Tying a code review round to the tests of the tree it reads.

The snapshot of a code round always keeps the working tree as ``tested_tree``
(whatever ``review.incremental_rounds`` says), the report keeps it with the
round's findings, and a test result keeps the tree the tests ran on.
A round counts only when the last result recorded on its tree passed. A lint
fix made while the tests ran changes the tree, so its round no longer counts:
it has to be taken again, rather than triaged as though the reviewers had
seen the fix.

"Its tree" allows for one difference: anything under the workspace
(``.ai/``, where the review itself writes) and the project config files. Any
other difference, a file added included, is one the reviewers did not see, so
a test run that leaves an unignored file behind (a report it wrote) makes
every round ``changed``: its outputs have to be in ``.gitignore``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import pipeline, review_snapshot
from . import workspace as ws


def tree_detail(root: str) -> Dict[str, Any]:
    """What ``test`` adds to its event: the tree the tests ran on."""
    tree = ws.write_tree(root)
    return {"tree": tree} if tree else {}


def test_events(workspace: ws.Workspace) -> List[Dict[str, Any]]:
    """Every test result in the run log, oldest first."""
    events = workspace.read_state().get("events") or []
    if not isinstance(events, list):
        return []
    return [
        event for event in events if isinstance(event, dict) and event.get("stage") in pipeline.TEST_STAGES
    ]


def same_tree(workspace: ws.Workspace, reviewed: str, tested: str) -> bool:
    """Whether the tests ran on ``reviewed``, give or take the orchestrator's own files.

    Anything under the workspace or in a project config file, whatever
    happened to it; every other difference -- a file added, changed or
    removed -- is a change the reviewers did not see. Git failing is not the
    same tree.
    """
    if not reviewed or not tested:
        return False
    paths = tree_diff_paths(workspace.root, reviewed, tested)
    return paths is not None and not split_artifacts(workspace, paths)[0]


def tree_diff_paths(root: str, a: str, b: str) -> Optional[List[str]]:
    """Every path that differs between trees ``a`` and ``b``, as on disk.

    ``[]`` when the ids are equal. None when git fails, a missing object (a
    tree pruned by ``gc``) included: callers never read None as "no difference".
    None too, with no git call, when either is not a full hex id.
    """
    if not ws.is_tree_id(a) or not ws.is_tree_id(b):
        return None
    if a == b:
        return []
    code, out, _ = ws.git_bytes(
        ["diff-tree", "-r", "--no-renames", ws.ALL_SUBMODULES, "--name-only", "-z", "--end-of-options", a, b],
        root,
    )
    if code != 0:
        return None
    return [raw.decode("utf-8", errors="surrogateescape") for raw in out.split(b"\0") if raw]


def split_artifacts(workspace: ws.Workspace, paths: Sequence[str]) -> Tuple[List[str], List[str]]:
    """(files, orchestrator_files): the workspace and project config files apart."""
    files: List[str] = []
    orchestrator: List[str] = []
    for path in paths:
        (orchestrator if review_snapshot.is_orchestrator_artifact(path, workspace) else files).append(path)
    return files, orchestrator


def tested_status(workspace: ws.Workspace, tree: str) -> str:
    """The status of the newest test result that says its tree, when that is ``tree``; "" otherwise.

    The same tree exactly or by :func:`same_tree`. Nothing older is looked at, even an exact match: an
    older result must not stand in for the newest one, and git is asked about one tree at most.
    """
    if not tree:
        return ""
    for event in reversed(test_events(workspace)):
        recorded = str(event.get("tree") or "")
        if recorded:
            on_tree = recorded == tree or same_tree(workspace, tree, recorded)
            return str(event.get("status") or "") if on_tree else ""
    return ""
