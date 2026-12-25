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
  in the worktrees of other tasks (:func:`note_passed_over` names them).
* :func:`nested_problem`: a task is not started in a worktree nested with
  that of another task that runs.
* :func:`main_run_problem`: a guarded run in the main checkout walks its
  protected directories and records its working tree, so it is refused while a
  task works below one of those directories, or anywhere else inside the
  checkout that git does not ignore.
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
_UNREADABLE = (project_store.ProjectError, home_state.HomeStateError, OSError, ValueError)


class Peer(NamedTuple):
    """Another task that is running, with the branch checked out in its worktree."""

    #: ``<project>.<task>``.
    task: str
    root: str
    #: ``refs/heads/<branch>``.
    ref: str


#: One branch a peer moved: ``ref``, ``from``, ``to``, ``task`` and ``root``.
Move = Dict[str, str]


def _running(place: project_store.Place, store: home_state.Store, entry: Dict[str, str]) -> bool:
    """Whether the registry's ``entry`` is of a task that has not ended; raises when that cannot be told."""
    if not project_store.exists(place, entry["project"]):
        return False
    return not project_store.ended(project_store.load(place, store, entry["project"]), entry)


def _checkout_here(place: project_store.Place, store: home_state.Store, root: str) -> bool:
    """Whether the top of a worktree of this repository is at ``root``. Runs no git.

    A role can write the ``.git`` in ``root``, so nothing it names is opened
    unless ``project_store.may_look_at`` allows it.
    """

    def may_open(path: str) -> bool:
        return project_store.may_look_at(place, path)

    marker = os.path.join(root, ".git")
    if not may_open(root) or not os.path.lexists(marker) or os.path.islink(marker):
        return False
    return home_state.repo_id(root, may_open) == store.repo_id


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
        if ref not in before.refs or ref.casefold() in never or ws.same_path(entry["root"], root):
            continue
        try:
            here = _checkout_here(place, store, entry["root"])
            linked = here and os.path.isfile(os.path.join(entry["root"], ".git"))
            if not (linked and _running(place, store, entry)):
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

    A baseline lists the refs before it reads the reflogs, so a peer's commit
    in between shows as a grown reflog of a ref that looks unmoved. When that
    is all that is left, the state is captured once more and judged in place
    of ``after``; a ref still unmoved there stops.
    """
    allowed = list(ignore)
    moved, moves = _judged(before, after, allowed, peers)
    if moved and peers and _only_unmoved_reflogs(before, after, allowed, peers, moves):
        moved, moves = _judged(before, push_guard.RefState.capture(after.cwd), allowed, peers)
    return moved, () if moved else moves


def _judged(
    before: push_guard.RefState, after: push_guard.RefState, allowed: List[str], peers: Sequence[Peer]
) -> Tuple[Tuple[str, ...], Tuple[Move, ...]]:
    """What stops between the two states, and the peers' branches that moved forward."""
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
    return moved, tuple(moves)


def _only_unmoved_reflogs(
    before: push_guard.RefState,
    after: push_guard.RefState,
    allowed: List[str],
    peers: Sequence[Peer],
    moves: Sequence[Move],
) -> bool:
    """Whether all that stops is the reflog of a peer whose ref looks unmoved."""
    unmoved = [peer.ref for peer in peers if before.refs.get(peer.ref) == after.refs.get(peer.ref)]
    passed = [*(move["ref"] for move in moves), *unmoved]
    return bool(unmoved) and not before.compare(after, [*allowed, *map(_pattern, passed)])


def report(workspace: ws.Workspace, moves: Iterable[Move]) -> None:
    """Say each of ``moves`` on stderr and keep them as one ``peer_refs`` event; nothing for none.

    It is a note, so an event that cannot be written is a warning: it must
    not replace how the run or the batch ended.
    """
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
    try:
        workspace.record_event(PEER_REFS, "ok", {"refs": found})
    except OSError as exc:
        err("warning: the branches other tasks moved could not be recorded: %s" % exc)


# --------------------------------------------------------------------------- the human gates


def split_live(
    store: home_state.Store, markers: Sequence[Dict[str, Any]], asking: ws.Workspace
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``markers`` as (the runs a gate of ``asking`` waits for, those it passes over).

    It passes over a run only when ``asking`` is the workflow its worktree is
    registered with and the marker names the worktree of another registered
    task; neither task may have ended. It waits all the same for a run whose
    checkout holds that of ``asking``, or its workspace: that run may write
    them. A follow-up is never registered, so its gates wait for every run.
    Runs no git and takes no lock.
    """
    try:
        place = project_store.locate(asking.root)
    except _UNREADABLE:
        return list(markers), []

    def registered(root: str) -> Optional[Dict[str, str]]:
        try:
            entry = home_state.worktree(store, root)
            if entry is None or not _checkout_here(place, store, root) or not _running(place, store, entry):
                return None
        except _UNREADABLE:
            return None
        return entry

    def holds(top: str) -> bool:
        outer = os.path.realpath(top)
        return any(
            ws.same_path(path, outer) or ws.inside_root(os.path.realpath(path), outer)
            for path in (asking.root, asking.container)
        )

    own = registered(asking.root)
    if own is None or own["workflow"] != asking.workflow:
        return list(markers), []
    waiting: List[Dict[str, Any]] = []
    passed: List[Dict[str, Any]] = []
    for marker in markers:
        root = marker.get("root")
        named = isinstance(root, str) and os.path.isabs(root) and not holds(str(root))
        (passed if named and registered(str(root)) is not None else waiting).append(marker)
    return waiting, passed


def note_passed_over(store: home_state.Store, asking: ws.Workspace) -> None:
    """Name on stderr each live run a gate of ``asking`` did not wait for; asked once the gate passed."""
    live = home_state.live_markers(store)
    if not live:
        return
    for marker in split_live(store, live, asking)[1]:
        err(
            "note: not waiting for the run of another task: %s (pid %s) in %s"
            % (marker.get("stage"), marker.get("pid"), plain(str(marker.get("root"))))
        )


# --------------------------------------------------------------------------- the main checkout


def _ignored(top: str, inside: str) -> Optional[bool]:
    """Whether git ignores the directory ``inside`` of ``top``, there or not; None when git cannot say.

    Asked without a trailing slash: with one, an empty line that ends in CRLF
    in an ignore file matches every path, though ``git add`` ignores none. A
    directory that is not there is asked about by a name in it, as only its
    parents are then taken for directories.
    """
    asked = inside if os.path.isdir(os.path.join(top, inside)) else inside + "/unit"
    code, _out, _err = ws.git(["check-ignore", "-q", "--", asked], top)
    return code == 0 if code in (0, 1) else None


def in_the_way(place: project_store.Place, root: str) -> Tuple[str, str]:
    """Why the worktree at ``root`` is in the way of a run in the main checkout, and what to do instead.

    ``("", "")`` when it is not. A protected directory of the checkout that
    holds it or its units' is walked by the guard. Anywhere else inside the
    checkout, a worktree git does not ignore goes into the run's trees as a
    gitlink, which its commit changes.
    """
    if not os.path.lexists(root):
        return "", ""  # gone: nothing writes there
    both = (root, worktrees.units_dir(root))
    for path in both:
        where = project_store.protecting_dir(place, path)
        if where:
            return "below %s of the main checkout, which a guarded run there watches" % where, (
                "use a worktree outside %s" % where
            )
    top = os.path.realpath(place.root)
    for path in both:
        inside = ws.inside_root(os.path.realpath(path), top)
        ignored = _ignored(top, inside) if inside else True
        if ignored:
            continue
        what = "and git cannot say whether it ignores %s" if ignored is None else "and git does not ignore %s"
        return "inside the main checkout, %s" % (what % plain(inside)), (
            "have git ignore %s, or move that worktree out of the main checkout" % plain(inside)
        )
    return "", ""


def nested_problem(place: project_store.Place, store: home_state.Store, root: str) -> str:
    """Why a task may not start in the worktree at ``root`` beside the tasks that run; "" when it may.

    Refused when ``root`` lies inside, or holds, the worktree of another task
    that runs: a guarded run of the outer one would take what the inner one
    writes for the role's. Nesting in the main checkout is not judged here
    (:func:`in_the_way`). A task that cannot be read counts as running.
    """
    if home_state.has_worktree_files(store) is False or ws.same_path(root, place.root):
        return ""
    mine = os.path.realpath(root)

    def relation(other: str) -> str:
        if ws.same_path(other, root) or ws.same_path(other, place.root) or not os.path.lexists(other):
            return ""
        theirs = os.path.realpath(other)
        if ws.inside_root(mine, theirs):
            return "holds"
        return "lies inside" if ws.inside_root(theirs, mine) else ""

    def said(task: str, other: str, how: str) -> str:
        return (
            "%s runs in %s, which %s this worktree: what one task writes would be taken for the other's. "
            "Make this worktree beside that one, not inside it" % (plain(task), plain(other), how)
        )

    for entry in home_state.worktrees(store):
        how = relation(entry["root"])
        if not how:
            continue
        try:
            if not _running(place, store, entry):
                continue  # left by a command cut short
        except _UNREADABLE:
            pass
        return said(task_name(entry["project"], entry["task"]), entry["root"], how)
    for other in worktrees.linked_roots(place.common):
        # git's own files name it, and a role can write those: looked at by its text first.
        try:
            if project_store.may_look_at(place, other) and home_state.unreadable_worktree(store, other):
                how = relation(other)
                if how:
                    return said("a task whose registration cannot be read", other, how)
        except ValueError:
            continue  # no path at all
    return ""


def main_run_problem(store: home_state.Store, workspace: ws.Workspace) -> str:
    """Why a guarded run may not start in the main checkout beside the tasks that run; "" when it may.

    The run watches every protected directory of the main checkout
    (``.claude``), so what a task writes in a worktree below one would be taken
    for the role's; so would a task's commit in a worktree inside the checkout
    that git does not ignore. Said before the run, since a stop after it would
    hold the whole repository. A run in any other worktree is not refused here:
    no task is started in a worktree nested with another's
    (:func:`nested_problem`).

    What cannot be read refuses only when a worktree does lie there.
    """
    if home_state.has_worktree_files(store) is False:
        return ""
    common = home_state.common_dir(workspace.root)
    if os.path.basename(common) != ".git" or not ws.same_path(os.path.dirname(common), workspace.root):
        return ""
    try:
        place = project_store.locate(workspace.root)
    except project_store.ProjectError as exc:
        return "whether a Project's task runs below this checkout cannot be told: %s" % exc
    for entry in home_state.worktrees(store):
        why, remedy = in_the_way(place, entry["root"])
        if not why:
            continue
        doubt = ""
        try:
            if not _running(place, store, entry):
                continue  # left by a command cut short
        except _UNREADABLE as exc:
            doubt = " (whether it still does cannot be told: %s)" % exc
        return _beside(task_name(entry["project"], entry["task"]), entry["root"], why, remedy) + doubt
    for root in worktrees.linked_roots(common):
        # git's own files name it, and a role can write those: looked at by its text first.
        if project_store.may_look_at(place, root) and home_state.unreadable_worktree(store, root):
            why, remedy = in_the_way(place, root)
            if why:
                return _beside("a task whose registration cannot be read", root, why, remedy)
    return ""


def _beside(task: str, root: str, why: str, remedy: str) -> str:
    return (
        "%s runs in %s, %s: what the task writes would be taken for this run's. Wait until it is accepted, "
        "end it with `task reject`, or %s" % (plain(task), plain(root), why, remedy)
    )
