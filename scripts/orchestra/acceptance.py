"""The user's acceptance of a workflow's result, by the git tree they saw.

Nothing else records that the user accepted what a workflow produced, so
nothing could check before a merge that the merged code is what they were
shown. ``workflow accept`` records the **git tree id** of the working tree: it
depends only on file contents, so it stays the same through a commit, and
``workflow check-accepted <rev>`` passes only when ``<rev>``'s tree is exactly
that one, apart from this workflow's folder (where the record itself is
written). A branch updated with main, rebased or changed in any other way
fails by design; the orchestrator presents the files and asks again.

The record is attribution, not authentication. Like ``design approve``
(``approval.py``, the model for this module), the CLI cannot tell who ran it:
it records that the orchestrator stated the user said yes, with the user's
words, and every acceptance stays in the run log. It is kept under its own key
in ``state.json``, written by :func:`record` alone, so an event that
``state record`` wrote can never stand in for it.

Every git call runs at the repository root given as ``root``, so ``--cwd`` and
a subdirectory work.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import review_snapshot, review_tests
from . import workspace as ws
from .approval import CONFIRMED_BY, GATE_BASIS

#: The state key the acceptance is kept under, and the stage of its run-log event.
STAGE = "workflow_acceptance"

#: ``workflow check-accepted`` found no acceptance: ask the user. Apart from 1
#: (the trees differ) and 2 (a usage or git error), in the style of 5 and 6.
EXIT_NOT_ACCEPTED = 8

#: Paths printed in text before ``and N more``; ``--json`` lists them all.
LIST_CAP = 20

#: Relation states, as :func:`relation` returns them.
SAME = "same"
ORCHESTRATOR_ONLY = "orchestrator-only"
CHANGED = "changed"
UNKNOWN = "unknown"

#: Why the reviewed tree is not known: the last snapshot kept none.
REVIEWED_UNKNOWN = "unknown (the last snapshot kept no tree: --full or review.incremental_rounds off)"

#: Why the tested tree is not known: the newest test result carries none.
TESTED_UNKNOWN = "unknown (test results carry their tree only with review.start_before_tests on)"

#: A tree to compare with, but git could not list the difference.
GIT_UNKNOWN = "unknown (git could not compare the trees)"

#: What each relation line compares the accepted tree with.
REVIEWED_SUBJECT = "the last reviewed snapshot"
TESTED_SUBJECT = "the tree the tests were last recorded on"


class AcceptanceError(ValueError):
    """A value the acceptance commands refuse (exit 2); nothing is recorded."""


#: Whether a value is a full hex object id (``workspace.is_tree_id``).
is_tree_id = ws.is_tree_id


def working_tree(root: str) -> str:
    """The working tree as a git tree id, or "" if git cannot write it.

    The same call the review snapshot makes, with no excludes: ``.ai/`` stays
    out through the container's own ``.gitignore``. Excluding it here would
    make this tree differ from the snapshot's, and from a PR head whenever the
    workspace is committed.
    """
    return ws.write_tree(root)


def dirty_submodules(root: str) -> Optional[List[str]]:
    """Paths of submodules with uncommitted or untracked changes, or None if git fails.

    The tree id records a submodule's commit and nothing inside it, so such an
    edit would be accepted without being part of any revision. git reports a
    nested submodule's changes on its parent, so this covers every depth.
    """
    # The index decides whether there is a submodule to look inside, not
    # .gitmodules: deleting that file leaves an initialized submodule (a
    # gitlink, mode 160000) in the index and on disk. Without one, the status
    # below -- a walk of the whole tree listing every untracked file -- is skipped.
    gitlinks = _has_gitlinks(root)
    if gitlinks is None:
        return None
    if not gitlinks:
        return []
    # Untracked files are asked for outright: status.showUntrackedFiles=no
    # would otherwise hide a submodule's untracked content.
    code, out, _ = ws.git_bytes(
        ["status", "--porcelain=v2", "-z", "--ignore-submodules=none", "--untracked-files=all"], root
    )
    if code != 0:
        return None
    dirty: List[str] = []
    fields = out.split(b"\0")
    index = 0
    while index < len(fields):
        raw = fields[index]
        index += 1
        if raw.startswith(b"2 "):
            parts = raw.split(b" ", 9)
            index += 1  # the original path of a rename
        elif raw.startswith(b"1 ") or raw.startswith(b"u "):
            parts = raw.split(b" ", 8 if raw.startswith(b"1 ") else 10)
        else:
            continue
        flag = parts[2].decode("ascii", errors="replace")
        if flag.startswith("S") and ("M" in flag[1:] or "U" in flag[1:]):
            dirty.append(parts[-1].decode("utf-8", errors="surrogateescape"))
    return shown(dirty)


def _has_gitlinks(root: str) -> Optional[bool]:
    """Whether the index holds a submodule (an entry of mode 160000); None if git fails."""
    code, out, _ = ws.git_bytes(["ls-files", "-s", "-z"], root)
    if code != 0:
        return None
    return any(entry.startswith(b"160000 ") for entry in out.split(b"\0"))


def _rev_parse(root: str, spec: str) -> str:
    code, out, _ = ws.git(["rev-parse", "--verify", "--quiet", spec], root)
    found = out.strip() if code == 0 else ""
    return found if is_tree_id(found) else ""


def resolve_tree(root: str, rev: str) -> str:
    """The tree id ``rev`` names, or "" when it names none.

    A ``rev`` that is empty or starts with ``-`` is refused
    (:class:`AcceptanceError`), so it is never read as a git option.
    """
    if not rev or rev.startswith("-"):
        raise AcceptanceError("not a revision: %r" % rev)
    return _rev_parse(root, rev + "^{tree}")


def head_commit(root: str) -> Optional[str]:
    """The commit HEAD names, or None in a repository with no commits."""
    return _rev_parse(root, "HEAD^{commit}") or None


#: One definition of the tree diff and of "orchestrator file", shared with the
#: review gate (``review_tests.same_tree``).
diff_paths = review_tests.tree_diff_paths
split_artifacts = review_tests.split_artifacts


def shown(paths: Sequence[str]) -> List[str]:
    """``paths`` as they may be recorded and printed (``review_snapshot.shown_name``)."""
    return [review_snapshot.shown_name(path) for path in paths]


def reviewed_tree(workspace: ws.Workspace) -> str:
    """The tree of the last review snapshot, or "" when it kept none (``review_snapshot.snapshot_tree``).

    A value that is not a full hex id is "" too: it is never passed to git.
    """
    tree = review_snapshot.snapshot_tree(workspace)
    return tree if is_tree_id(tree) else ""


def tested_tree(workspace: ws.Workspace) -> str:
    """The tree of the newest test result, or "" when it carries none.

    Only the newest: an older result with a tree says nothing about the tree
    the last tests ran on. Results carry a tree only with
    ``review.start_before_tests`` on, so "" is the default outcome. A value
    that is not a full hex id is "" too: it is never passed to git.
    """
    events = review_tests.test_events(workspace)
    if not events:
        return ""
    tree = str(events[-1].get("tree") or "")
    return tree if is_tree_id(tree) else ""


def relation(workspace: ws.Workspace, accepted: str, other: str) -> Dict[str, Any]:
    """How ``accepted`` compares with ``other``, from the exact diff.

    ``same``; ``orchestrator-only`` when only workspace or project config
    files differ (listed in ``orchestrator_files``, so a config change the
    reviewers never saw stays visible); ``changed`` when anything else does
    (``files``); ``unknown`` with no tree to compare with or when git fails,
    both lists then None.
    """
    if not other:
        return {"state": UNKNOWN, "tree": None, "files": None, "orchestrator_files": None}
    paths = diff_paths(workspace.root, accepted, other)
    if paths is None:
        return {"state": UNKNOWN, "tree": other, "files": None, "orchestrator_files": None}
    files, orchestrator = split_artifacts(workspace, paths)
    if files:
        state = CHANGED
    elif orchestrator:
        state = ORCHESTRATOR_ONLY
    else:
        state = SAME
    return {"state": state, "tree": other, "files": shown(files), "orchestrator_files": shown(orchestrator)}


def reviewed_relation(workspace: ws.Workspace, accepted: str) -> Dict[str, Any]:
    return relation(workspace, accepted, reviewed_tree(workspace))


def tested_relation(workspace: ws.Workspace, accepted: str) -> Dict[str, Any]:
    return relation(workspace, accepted, tested_tree(workspace))


def capped(paths: Sequence[str], limit: int = LIST_CAP) -> List[str]:
    """At most ``limit`` paths, then ``and N more`` for the rest."""
    if len(paths) <= limit:
        return list(paths)
    return [*paths[:limit], "and %d more" % (len(paths) - limit)]


def relation_text(info: Dict[str, Any], subject: str, unknown: str) -> str:
    """One relation as the ``Reviewed:`` and ``Tested:`` lines print it, label left out.

    ``unknown`` is the wording for no tree to compare with
    (:data:`REVIEWED_UNKNOWN`, :data:`TESTED_UNKNOWN`).
    """
    state = info.get("state")
    files = info.get("files") or []
    orchestrator = info.get("orchestrator_files") or []
    if state == SAME:
        return "same as %s" % subject
    if state == ORCHESTRATOR_ONLY:
        return "same except %d orchestrator/config file(s): %s" % (
            len(orchestrator),
            ", ".join(capped(orchestrator)),
        )
    if state == CHANGED:
        text = "%d file(s) changed since %s: %s" % (len(files), subject, ", ".join(capped(files)))
        if orchestrator:
            text += "; and %d orchestrator/config file(s): %s" % (
                len(orchestrator),
                ", ".join(capped(orchestrator)),
            )
        return text
    return GIT_UNKNOWN if info.get("tree") else unknown


def check_note(note: Optional[str]) -> Optional[str]:
    """The note as it is stored: one line, credentials redacted; None when there is none."""
    if note is None or note == "":
        return None
    if "\n" in note or "\r" in note:
        raise AcceptanceError("--note must be one line")
    return ws.redact(note)


def entry_of(state: Any) -> Optional[Dict[str, Any]]:
    """The recorded acceptance, or None.

    Only a dict whose ``tree`` is a full hex id counts: a hand-edited or
    malformed value is no acceptance, never a crash.
    """
    if not isinstance(state, dict):
        return None
    entry = state.get(STAGE)
    if not isinstance(entry, dict) or not is_tree_id(entry.get("tree")):
        return None
    return entry


def current(workspace: ws.Workspace, state: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The acceptance with how the working tree compares with it, or None.

    With no acceptance nothing is written: no tree, no git call. With one,
    ``matches_working_tree`` is True or False, or None when git could not
    write or compare the tree, and ``changed_since`` the shown paths or None.
    Paths under this workflow's folder are left out (``outside_workspace``):
    ``record`` itself rewrites ``state.json`` there, so a tracked workspace
    differs right after the acceptance. ``dirty_submodules`` lists the
    submodules with edits inside (None when git could not check): those edits
    are in no tree, so a match is then unknown (None), while a difference that
    is certain stays False with its files.
    """
    if state is None:
        state = workspace.read_state()
    entry = entry_of(state)
    if entry is None:
        return None
    accepted = str(entry["tree"])
    tree = working_tree(workspace.root)
    dirty = dirty_submodules(workspace.root)
    matches: Optional[bool] = None
    changed: Optional[List[str]] = None
    if tree == accepted:
        matches, changed = True, []
    elif tree:
        paths = diff_paths(workspace.root, accepted, tree)
        if paths is not None:
            outside = outside_workspace(workspace, paths)
            matches, changed = not outside, shown(outside)
    if matches is True and (dirty is None or dirty):
        matches, changed = None, None  # edits inside a submodule are in no tree
    return dict(entry, matches_working_tree=matches, changed_since=changed, dirty_submodules=dirty)


def record(
    workspace: ws.Workspace,
    tree: str,
    head: Optional[str],
    note: Optional[str],
    reviewed: Dict[str, Any],
    tested: Dict[str, Any],
    *,
    confirmed_by: str = CONFIRMED_BY,
    session: str = "",
    pin: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Write state["workflow_acceptance"] and append the run-log event under one lock.

    Returns (entry, previous): the latest acceptance replaces the key, and the
    events keep the history, each naming the tree it replaced.

    The 6.0 fields, as ``approval.record`` writes them (2.0, T2 plan 4c):
    ``confirmed_by`` (``approval.CONFIRMED_BY`` -- nothing but the human
    confirms before T8), ``session_id`` (the host session, "" outside one)
    and ``gate_basis`` (``approval.GATE_BASIS``: what the CLI could check).
    The note is stored as :func:`check_note` stores it; that it is required
    and one line is the ``accept`` gate's to refuse before this is called.
    ``pin`` is given the finished entry under the state lock, before
    ``state.json`` is written (``accept`` pins its digest in the 2.0 home
    with it): if it raises, nothing is written, and a process that dies
    after it leaves a pin with no record, which the later stages refuse --
    never a record no pin vouches for.
    """
    if not is_tree_id(tree):
        raise AcceptanceError("not a tree id: %r" % tree)
    stored = check_note(note)
    entry = {
        "tree": tree,
        "head": head,
        "accepted_at": ws.utcnow(),
        "note": stored,
        "reviewed": reviewed,
        "tested": tested,
        "confirmed_by": confirmed_by,
        "session_id": session,
        "gate_basis": GATE_BASIS,
    }
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        previous = entry_of(state)
        event = ws.new_event(
            STAGE,
            "accepted",
            {
                "tree": tree,
                "head": head,
                "note": stored,
                "reviewed": reviewed.get("state"),
                "tested": tested.get("state"),
                "replaces": previous["tree"] if previous else None,
                "confirmed_by": confirmed_by,
            },
        )
        if pin is not None:
            pin(entry)
        state[STAGE] = entry
        ws.append_event(state, event)
        workspace.write_state(state)
    return entry, previous


def check(workspace: ws.Workspace, entry: Dict[str, Any], rev_tree: str) -> Dict[str, Any]:
    """Whether ``rev_tree`` is the accepted tree, and the paths that differ.

    ``matches`` is id equality, or a difference only under this workflow's
    folder (``outside_workspace``): committing the acceptance record changes
    the tree. Project config files and the rest of the workspace still count.
    ``files`` is ``[]`` on a match, the shown paths outside that folder otherwise, or None when git
    could not list them -- still not a match.
    """
    accepted = str(entry["tree"])
    if rev_tree == accepted:
        return {"matches": True, "files": []}
    paths = diff_paths(workspace.root, accepted, rev_tree)
    if paths is None:
        return {"matches": False, "files": None}
    outside = outside_workspace(workspace, paths)
    return {"matches": not outside, "files": shown(outside)}


def outside_workspace(workspace: ws.Workspace, paths: Sequence[str]) -> List[str]:
    """``paths`` without those under this workflow's folder (``review_snapshot.in_workspace``).

    Only the folder the acceptance record is written in is left out. Shared
    files (``current.json``, Project definitions and state) and other
    workflows still count, so the merge gate cannot wave them through.
    """
    return [path for path in paths if not review_snapshot.in_workspace(path, workspace)]
