"""Whether an accepted change is in a commit, though other work changed the same files since.

``metrics.carrier`` finds the accepted *content*: every path the change
touched, byte for byte. Two tasks that edit one file defeat it, since no
commit then holds either one's version of that file. So a second test follows
the exact one: the accepted tree is made a commit on the task's base, and that
commit is merged into the one asked about. When nothing conflicts and nothing
changes, the change is in there already.

:func:`carried_by`
    was the change ever brought onto main? Searches main's history.
:func:`missing_in`
    is it there *now*? Looks at one commit, so a change that was merged and
    then reverted is missing.

The commit made is unreferenced and the merge is ``git merge-tree
--write-tree``: no ref, index or working tree is touched. A conflict, a git
without that command (before 2.38) and a git that fails all count as not
contained. ``root`` is the main checkout, whose objects every worktree shares,
so a deleted worktree does not matter.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from . import acceptance as acceptance_mod
from . import metrics, review_tests, worktrees
from . import workspace as ws

_MESSAGE = "dev-orchestra accepted change"


def _accepted_commit(root: str, base: str, tree: str) -> Optional[str]:
    """An unreferenced commit of ``tree`` on ``base``; None when git cannot make one."""
    code, out, _ = ws.git(
        ["commit-tree", "--no-gpg-sign", tree, "-p", base, "-m", _MESSAGE], root, env=worktrees.IDENTITY
    )
    commit = out.strip()
    return commit if code == 0 and ws.is_tree_id(commit) else None


def _no_merge_drivers(root: str) -> Optional[Dict[str, str]]:
    """The environment in which a merge runs no program of the configuration's; None when it is not known.

    A custom merge driver is replaced by one that fails, which git takes for
    a conflict: an empty one would leave our side as it is and hide the
    change. Without ``merge.renormalize`` no filter runs either.
    """
    pattern = r"^merge\..*\.driver$"
    code, out, _ = ws.git_bytes(["config", "-z", "--name-only", "--get-regexp", pattern], root)
    if code not in (0, 1):  # 1 is git's "none found"
        return None
    found = [key for key in out.split(b"\0") if key]
    if any(map(ws.misnamed, found)):
        return None  # a driver that cannot be named cannot be replaced
    keys = set(map(ws.decode_name, found))
    pairs = [("merge.renormalize", "false"), *((key, "exit 1") for key in sorted(keys))]
    return worktrees.config_env(pairs)


def _merged_tree(root: str, onto: str, commit: str, env: Dict[str, str]) -> Optional[str]:
    """The tree of ``commit`` merged into ``onto``; None for a conflict, or when git cannot say."""
    code, out, _ = ws.git(["merge-tree", "--write-tree", onto, commit], root, env=env)
    tree = out.split("\n", 1)[0].strip()
    return tree if code == 0 and ws.is_tree_id(tree) else None


def carried_by(root: str, base: str, tree: str, main: str, paths: Sequence[str]) -> Tuple[Optional[str], int]:
    """``(commit, cut)``: the oldest first-parent commit of ``base..main`` the change merges into unchanged.

    ``paths`` are the ones the accepted change touched: only commits that
    touch one are asked. ``cut`` is as ``metrics.carrier`` gives it, with its
    cap: not 0 when the search stopped there, to the newest commits. The
    exact content is ``carrier``'s to look for, and asked first.
    """
    if not all(ws.is_tree_id(each) for each in (base, tree, main)) or not paths:
        return None, 0
    limit = metrics.CARRIER_LIMIT
    args = ["log", "--first-parent", "--format=%H %T", "-n", str(limit + 1), "--end-of-options"]
    args += ["%s..%s" % (base, main), "--", *(":(literal)" + path for path in paths)]
    code, out, _ = ws.git(args, root)
    found = out.split("\n") if code == 0 else []
    found = [line.strip() for line in found if line.strip()]
    cut = limit if len(found) > limit else 0
    commit = _accepted_commit(root, base, tree) if found else None
    env = _no_merge_drivers(root) if commit else None
    if commit is None or env is None:
        return None, cut
    for line in reversed(found[:limit]):
        candidate, _sep, own_tree = line.partition(" ")
        if ws.is_tree_id(candidate) and _merged_tree(root, candidate, commit, env) == own_tree:
            return candidate, cut
    return None, cut


def missing_in(root: str, base: str, tree: str, head: str, skip: str = "") -> Optional[List[str]]:
    """The paths of the accepted change that commit ``head`` lacks: ``[]`` when it has all of it.

    None when git cannot tell what the change was (its tree or its base is
    gone): never read as "nothing is missing". ``skip`` is a directory of the
    repository left out, the accepting workflow's own: its records change
    after the acceptance.
    """
    if not all(ws.is_tree_id(each) for each in (tree, head)):
        return None
    head_tree = acceptance_mod.resolve_tree(root, head)
    if head_tree == tree:
        return []
    base_tree = acceptance_mod.resolve_tree(root, base) if ws.is_tree_id(base) else ""

    def differing(one: str, other: str) -> Optional[List[str]]:
        found = review_tests.tree_diff_paths(root, one, other)
        inside = skip.rstrip("/") + "/"
        return found if found is None or not skip else [path for path in found if not path.startswith(inside)]

    touched, apart = differing(base_tree, tree), differing(tree, head_tree)
    if touched is None or apart is None:
        return None
    missing = sorted(set(touched) & set(apart))
    if not missing:
        return []
    commit = _accepted_commit(root, base, tree)
    env = _no_merge_drivers(root) if commit else None
    merged = _merged_tree(root, head, commit, env) if commit and env is not None else None
    if merged is None:
        return missing
    # What the merge would still change is what is missing.
    left = differing(head_tree, merged)
    return missing if left is None else left
