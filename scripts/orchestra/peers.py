"""What the guard and the human gates let pass for the other tasks of a Project (T7).

Tasks of one Project run at once, each in a worktree of its own. They share
the repository's refs and the 2.0 home, so without this module a commit by one
would stop another's guarded run, and an approval of one would wait for every
run of the others. The evidence is the registry in the 2.0 home
(``home_state.worktrees``), which no role can write; ``project.json`` is asked
only whether a registered task has ended, and an entry of one that has counts
for nothing. Whatever cannot be read, or is not clearly another task's, gives
nothing: the run stops and the gate waits, as they do without a Project.

* :func:`eligible` and :func:`compare`: a fast-forward of the branch of
  another task, registered before the run, is no stop. It is said, and kept as
  a ``peer_refs`` event (:func:`report`).
* :func:`split_live`: a gate of a task's own workflow passes over the runs live
  in the worktrees of other tasks.
* :func:`main_run_problem`: a guarded run in the main checkout walks its
  protected directories, so it is refused while a task works below one.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from . import home_state, project_store, push_guard, worktrees
from . import workspace as ws
from .console import err, plain
from .project_file import task_name

#: The event that keeps the branches other tasks moved during a guarded run.
PEER_REFS = "peer_refs"

_HEADS = "refs/heads/"
_ORIGIN = "refs/remotes/origin/"

#: What reading the registry, a Project or its configuration can raise.
_UNREADABLE = (project_store.ProjectError, home_state.HomeStateError, OSError)


class Peer(NamedTuple):
    """Another task that is running, with the branch checked out in its worktree."""

    #: ``<project>.<task>``.
    task: str
    root: str
    #: ``refs/heads/<branch>``.
    ref: str


#: One branch a peer moved: ``ref``, ``from``, ``to``, ``task`` and ``root``.
Move = Dict[str, str]


def _same_path(one: str, other: str) -> bool:
    return os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other))


def _running(place: project_store.Place, store: home_state.Store, entry: Dict[str, str]) -> bool:
    """Whether the registry's ``entry`` is of a task that has not ended; raises when that cannot be told."""
    if not project_store.exists(place, entry["project"]):
        return False
    return not project_store.ended(project_store.load(place, store, entry["project"]), entry)


def _checkout_here(store: home_state.Store, root: str) -> bool:
    """Whether the top of a worktree of this repository is at ``root``. Runs no git."""
    return os.path.lexists(os.path.join(root, ".git")) and home_state.repo_id(root) == store.repo_id


# --------------------------------------------------------------------------- the refs


def _head_ref(root: str) -> Optional[str]:
    """The full name of the branch checked out at ``root``; "" when detached, None when git cannot say."""
    code, out, _err = ws.git(["symbolic-ref", "-q", "HEAD"], root)
    if code not in (0, 1):
        return None
    return out.strip() if code == 0 else ""


def _never(main: str, root: str, before: push_guard.RefState) -> Optional[Set[str]]:
    """The branches no registration makes a peer's, case-folded; None when one of them cannot be told."""
    checked_out = [_head_ref(main), _head_ref(root)]
    if None in checked_out:
        return None
    default = before.refs.get(_ORIGIN + "HEAD", "").partition(" -> ")[2]
    if default.startswith(_ORIGIN):
        default = _HEADS + default[len(_ORIGIN) :]
    found = [_HEADS + "main", _HEADS + "master", default, before.head_ref, *checked_out]
    return {ref.casefold() for ref in found if ref}


def eligible(store: home_state.Store, root: str, before: push_guard.RefState) -> Tuple[Peer, ...]:
    """The peers of a guarded run of the worktree ``root``, whose baseline is ``before``.

    Read once, before the run: nothing registered or checked out after it adds
    one. A peer is a registered task that has not ended, in a linked worktree
    of this repository with the registered branch checked out. ``main``,
    ``master``, origin's default branch, the run's own branch and the main
    checkout's are nobody's, whatever the registry says.
    """
    entries = home_state.worktrees(store)
    if not entries:
        return ()
    try:
        place = project_store.locate(root)
    except _UNREADABLE:
        return ()
    never = _never(place.root, root, before)
    if never is None:
        return ()
    found: List[Peer] = []
    for entry in entries:
        ref = _HEADS + entry["branch"]
        if ref not in before.refs or ref.casefold() in never or _same_path(entry["root"], root):
            continue
        try:
            linked = os.path.isfile(os.path.join(entry["root"], ".git"))
            if not (linked and _checkout_here(store, entry["root"]) and _running(place, store, entry)):
                continue
        except _UNREADABLE:
            continue
        if _head_ref(entry["root"]) == ref:
            found.append(Peer(task_name(entry["project"], entry["task"]), entry["root"], ref))
    return tuple(found)


def _pattern(ref: str) -> str:
    """The ``fnmatch`` pattern that matches ``ref`` and nothing else."""
    return "".join("[%s]" % char if char in "*?[" else char for char in ref)


def _fast_forward(cwd: str, older: Optional[str], newer: Optional[str]) -> bool:
    if not ws.is_tree_id(older) or not ws.is_tree_id(newer):
        return False  # created, deleted, or a symbolic ref
    code, _, _ = ws.git(["merge-base", "--is-ancestor", str(older), str(newer)], cwd)
    return code == 0


def compare(
    before: push_guard.RefState, after: push_guard.RefState, ignore: Iterable[str], peers: Sequence[Peer]
) -> Tuple[Tuple[str, ...], Tuple[Move, ...]]:
    """``RefState.compare``, less the fast-forwards of the branches of ``peers``; those are the second part.

    Each is judged by the ids the two baselines hold, and git is asked only
    once nothing but the peers' branches changed. A branch that was rewound,
    rewritten or deleted is reported as any other is.
    """
    allowed = list(ignore)
    moved = before.compare(after, [*allowed, *(_pattern(peer.ref) for peer in peers)])
    if moved or not peers:
        return moved, ()
    moves: List[Move] = []
    for peer in peers:
        older, newer = before.refs.get(peer.ref), after.refs.get(peer.ref)
        if older != newer and _fast_forward(before.cwd, older, newer):
            moves.append(
                {
                    "ref": peer.ref,
                    "from": str(older),
                    "to": str(newer),
                    "task": peer.task,
                    "root": peer.root,
                }
            )
    moved = before.compare(after, [*allowed, *(_pattern(move["ref"]) for move in moves)])
    return moved, () if moved else tuple(moves)


def report(workspace: ws.Workspace, moves: Iterable[Move]) -> None:
    """Say each of ``moves`` on stderr and keep them as one ``peer_refs`` event; nothing for none."""
    found: List[Move] = []
    for move in moves:
        if move not in found:  # two units of a batch see the same commit
            found.append(move)
    if not found:
        return
    for move in found:
        err(
            "note: %s moved from %s to %s during the run: that is the branch of %s, which runs in %s"
            % (plain(move["ref"]), move["from"][:12], move["to"][:12], move["task"], plain(move["root"]))
        )
    workspace.record_event(PEER_REFS, "ok", {"refs": found})


# --------------------------------------------------------------------------- the human gates


def split_live(
    store: home_state.Store, markers: Sequence[Dict[str, Any]], asking: ws.Workspace
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``markers`` as (the runs a gate of ``asking`` waits for, those it passes over).

    It passes over a run only when ``asking`` is the workflow its worktree is
    registered with and the marker names the worktree of another registered
    task; neither task may have ended. A follow-up is never registered, so its
    gates wait for every run. Runs no git and takes no lock.
    """
    try:
        place = project_store.locate(asking.root)
    except _UNREADABLE:
        return list(markers), []

    def registered(root: str) -> Optional[Dict[str, str]]:
        try:
            entry = home_state.worktree(store, root)
            if entry is None or not _checkout_here(store, root) or not _running(place, store, entry):
                return None
        except _UNREADABLE:
            return None
        return entry

    own = registered(asking.root)
    if own is None or own["workflow"] != asking.workflow:
        return list(markers), []
    waiting: List[Dict[str, Any]] = []
    passed: List[Dict[str, Any]] = []
    for marker in markers:
        root = marker.get("root")
        named = isinstance(root, str) and os.path.isabs(root) and not _same_path(root, asking.root)
        (passed if named and registered(str(root)) is not None else waiting).append(marker)
    return waiting, passed


# --------------------------------------------------------------------------- the main checkout


def _registry_files(store: home_state.Store) -> Optional[bool]:
    """Whether the registry has any entry, readable or not; None when its directory cannot be listed."""
    try:
        return any(name.endswith(".json") for name in os.listdir(os.path.join(store.base, "worktrees")))
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _linked_roots(common: str) -> List[str]:
    """The tops of the repository's linked worktrees, as git's own files name them. Runs no git."""
    directory = os.path.join(common, "worktrees")
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    found = []
    for name in names:
        own = os.path.join(directory, name)
        marker = ws.read_text(os.path.join(own, "gitdir")).strip()
        if marker:
            found.append(os.path.dirname(os.path.normpath(os.path.join(own, marker))))
    return found


def _protecting(place: project_store.Place, root: str) -> str:
    """The protected directory of the main checkout that holds the worktree at ``root`` or its units'."""
    if not os.path.lexists(root):
        return ""  # gone: nothing writes there
    return project_store.protecting_dir(place, root) or project_store.protecting_dir(
        place, worktrees.units_dir(root)
    )


def main_run_problem(store: home_state.Store, workspace: ws.Workspace) -> str:
    """Why a guarded run may not start in the main checkout beside the tasks that run; "" when it may.

    The run watches every protected directory of the main checkout
    (``.claude``), so what a task writes in a worktree below one would be taken
    for the role's. Said before the run, since a stop after it would hold the
    whole repository. A run in any other worktree has no such problem.

    What cannot be read refuses only when a worktree does lie there.
    """
    listed = _registry_files(store)
    if listed is False:
        return ""
    common = home_state.common_dir(workspace.root)
    if os.path.basename(common) != ".git" or not _same_path(os.path.dirname(common), workspace.root):
        return ""
    try:
        place = project_store.locate(workspace.root)
    except project_store.ProjectError as exc:
        return "whether a Project's task runs below this checkout cannot be told: %s" % exc
    for entry in home_state.worktrees(store):
        where = _protecting(place, entry["root"])
        if not where:
            continue
        doubt = ""
        try:
            if not _running(place, store, entry):
                continue  # left by a command cut short
        except _UNREADABLE as exc:
            doubt = " (whether it still does cannot be told: %s)" % exc
        return _beside(task_name(entry["project"], entry["task"]), entry["root"], where) + doubt
    for root in _linked_roots(common):
        unreadable = listed is None or os.path.lexists(store.worktree_path(root))
        if unreadable and home_state.worktree(store, root) is None:
            where = _protecting(place, root)
            if where:
                return _beside("a task whose registration cannot be read", root, where)
    return ""


def _beside(task: str, root: str, where: str) -> str:
    return (
        "%s runs in %s, below %s of this checkout, which a guarded run here watches: what the task writes "
        "would be taken for this run's. Wait until it is accepted, end it with `task reject`, or run this in "
        "a worktree outside %s" % (plain(task), plain(root), where, where)
    )
