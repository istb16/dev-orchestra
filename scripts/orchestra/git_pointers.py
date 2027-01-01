"""Where git's own pointer files lead: the common directory, the main checkout, the linked worktrees.

Read from the files and never by running git, so a check that may run no
command can ask. A ``.git`` file is anyone's to write: each reader says what
it takes on trust.
"""

from __future__ import annotations

import os
from typing import Callable, List, Optional

from . import workspace as ws


class PointerError(RuntimeError):
    """A pointer that leads to no git directory, and why."""


def common_dir(root: str, may_open: Optional[Callable[[str], bool]] = None) -> str:
    """git's common directory for ``root``, absolute; ``PointerError`` outside a repository.

    Read from the filesystem, as git itself finds it -- the nearest ``.git``
    up from ``root``: a directory is the common directory, and a linked
    worktree's ``gitdir:`` file names its own git dir, whose ``commondir``
    names the shared one -- and never by running git: a recorded scope stop
    is read through the store, and that check makes no git call.

    ``may_open`` is for a ``root`` nobody vouches for: it is asked of each
    directory a file names, before anything there is opened, and one it says
    no to is a ``PointerError``.
    """
    current = os.path.abspath(root)
    while not os.path.lexists(os.path.join(current, ".git")):
        parent = os.path.dirname(current)
        if parent == current:
            raise PointerError("%s is not inside a git repository" % root)
        current = parent
    marker = os.path.join(current, ".git")
    if os.path.isdir(marker):
        return marker
    git_dir = _pointed_git_dir(marker, may_open)
    try:
        with open(os.path.join(git_dir, "commondir"), encoding="utf-8", errors="surrogateescape") as handle:
            shared = handle.readline().strip()
    except OSError:
        return git_dir  # a submodule's git dir, or a worktree git dir without one: its own
    return _named_dir(git_dir, shared, os.path.join(git_dir, "commondir"), may_open)


def is_linked(top: str) -> bool:
    """Whether the work tree at ``top`` is a linked one: its ``.git`` names a git dir with a ``commondir``.

    A submodule's names one without, and a main checkout has a ``.git``
    directory. Nothing is checked beyond that (:func:`main_checkout` does).
    """
    marker = os.path.join(top, ".git")
    if not os.path.isfile(marker):
        return False
    try:
        return os.path.isfile(os.path.join(_pointed_git_dir(marker, None), "commondir"))
    except PointerError:
        return False


def main_of(common: str) -> Optional[str]:
    """The main checkout whose ``.git`` directory ``common`` is; None when it is in none, as a bare one is."""
    return os.path.dirname(common) if os.path.basename(common) == ".git" else None


def main_checkout(root: str) -> Optional[str]:
    """The main checkout ``root`` is a linked worktree of; None unless git's pointers say so both ways.

    ``root``'s ``.git`` file is no proof of belonging: anyone can write one
    that names a trusted repository. So its git dir must lie directly under
    the common directory's ``worktrees/``, where only that repository's owner
    writes, and the ``gitdir`` file there must point back to ``root``. A
    relative path in it, as ``worktree.useRelativePaths`` writes, is read
    from the git dir. A ``.git`` that is a link is refused: resolved, it would
    be the worktree it was linked to. None too for a main checkout, a
    submodule, and a worktree of a repository whose git dir is not a ``.git``.
    """
    marker = os.path.join(root, ".git")
    if os.path.islink(marker) or not os.path.isfile(marker):
        return None
    try:
        git_dir = os.path.realpath(_pointed_git_dir(marker, None))
        common = os.path.realpath(common_dir(root))
        with open(os.path.join(git_dir, "gitdir"), encoding="utf-8", errors="surrogateescape") as handle:
            back = os.path.normpath(os.path.join(git_dir, handle.readline().strip()))
        agree = (
            os.path.normcase(os.path.basename(common)) == ".git"
            and ws.same_path(os.path.dirname(git_dir), os.path.join(common, "worktrees"))
            and os.path.normcase(os.path.basename(back)) == ".git"
            and ws.same_path(os.path.dirname(back), root)
        )
    except (PointerError, OSError, ValueError):  # ValueError: a path with a NUL in it
        return None
    return os.path.dirname(common) if agree else None


def _pointed_git_dir(marker: str, may_open: Optional[Callable[[str], bool]]) -> str:
    """The git dir the ``gitdir:`` file ``marker`` names; ``PointerError`` when it is no such file."""
    try:
        with open(marker, encoding="utf-8", errors="surrogateescape") as handle:
            first = handle.readline().strip()
    except OSError as exc:
        raise PointerError("%s cannot be read: %s" % (marker, exc)) from exc
    if not first.startswith("gitdir:"):
        raise PointerError("%s is neither a git directory nor a gitdir file" % marker)
    return _named_dir(os.path.dirname(marker), first[len("gitdir:") :].strip(), marker, may_open)


def _named_dir(base: str, name: str, file: str, may_open: Optional[Callable[[str], bool]]) -> str:
    """The directory ``file`` names as ``name``, seen from ``base``; refused when ``may_open`` says no."""
    found = os.path.normpath(os.path.join(base, name))
    if may_open is not None and not may_open(found):
        raise PointerError("%s names %s, which is not opened" % (file, found))
    return found


def linked_roots(common: str) -> List[str]:
    """The tops of the linked worktrees of the git directory ``common``, as its own files name them.

    Runs no git. A role can write those files, so each path is normalised as
    text only: a caller vouches for it before anything there is opened.
    """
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
