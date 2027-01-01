"""Git worktrees for the work units that run side by side.

A unit that could run beside another gets a worktree of its own, made from
the user's working tree as it is -- uncommitted edits and untracked files
included -- so the agent sees what the user sees, and nothing it does reaches
the user's tree until its merge (``units_merge``) brings it back.

The worktree is made without touching the user's index, HEAD or branches: the
tree is written through a throwaway index (``ws.write_tree``), wrapped in an
unreferenced commit, and checked out detached at
``<parent>/<repo>.units/<id8>-<name>``.

Removing one is careful about links. The environment directories linked into
it (``.venv`` and the like) point into the user's tree, and a removal that
followed one would delete the user's environment. Every link is unlinked
first, without following it, and any directory left after
``git worktree remove`` is deleted by a walker that never descends a link.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from typing import Any, Dict, List, NamedTuple, Optional, Sequence

from . import protected, push_guard
from . import workspace as ws
from .console import plain

#: The ignored environment directories a worktree borrows from the user's tree.
LINKED_NAMES = (".venv", "venv", "node_modules")

#: Who a commit the CLI makes for itself is by: fixed, so it never depends on the user's identity.
IDENTITY = {
    "GIT_AUTHOR_NAME": "dev-orchestra",
    "GIT_AUTHOR_EMAIL": "dev-orchestra@localhost",
    "GIT_COMMITTER_NAME": "dev-orchestra",
    "GIT_COMMITTER_EMAIL": "dev-orchestra@localhost",
}

#: ``git worktree remove`` is tried this many times, backing off between tries:
#: an editor indexer or a virus scanner can hold a file open for a moment.
_REMOVE_TRIES = 5
_REMOVE_BACKOFF = (0.2, 2.0)

_IS_WINDOWS = sys.platform.startswith("win")


class WorktreeError(RuntimeError):
    """A worktree that could not be made."""


def excludes(workspace: ws.Workspace, links: Sequence[str] = ()) -> List[str]:
    """What a unit's trees leave out: the workspace, and the names linked into its worktree."""
    found: List[str] = []
    container = workspace.relative(workspace.container)
    if container and container != "." and not container.startswith(".."):
        found.append(container)
    return found + [name for name in links if name not in found]


def units_dir(root: str) -> str:
    """``<parent>/<repo>.units``: where every unit worktree of ``root`` is made."""
    parent, repo = os.path.split(os.path.abspath(root))
    return os.path.join(parent, "%s.units" % repo)


def location(root: str, base_commit: str, name: str) -> str:
    """``<parent>/<repo>.units/<id8>-<name>``: beside the repository, never inside it."""
    return os.path.join(units_dir(root), "%s-%s" % (base_commit[:8], name))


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


def _ignored(root: str, name: str) -> bool:
    """Whether git ignores the directory ``name`` of ``root``, or everything in it.

    The second is an environment that holds a ``.gitignore`` of ``*``, as
    ``python -m venv`` makes one, or a pattern like ``.venv/*``. Git tells it
    when asked with a trailing slash, but says the same of any path when an
    ignore file has an empty line that ends in CRLF, though ``git add``
    ignores none: a name inside must be ignored too.
    """

    def ignores(path: str) -> bool:
        code, _, _ = ws.git(["check-ignore", "-q", "--", path], root)
        return code == 0

    return ignores(name) or (ignores(name + "/") and ignores(name + "/unit"))


def _link(target: str, link: str) -> None:
    """A directory link at ``link`` to ``target``: a junction on Windows, a symlink elsewhere.

    Raises ``OSError`` when neither can be made. No ``cmd /c mklink``
    fallback: the paths come from the repository, and ``cmd.exe`` would read
    a ``&`` in one as another command.
    """
    if not _IS_WINDOWS:
        os.symlink(target, link, target_is_directory=True)
        return
    try:
        # Windows only: _winapi exists nowhere else.
        import _winapi

        _winapi.CreateJunction(target, link)
    except (ImportError, AttributeError) as exc:
        raise OSError("could not link %s to %s: %s" % (link, target, exc)) from None


def copies_for(root: str, files: Sequence[str], project_path: Optional[str]) -> List[str]:
    """The files a unit's worktree is given a copy of: the CLI's own (``files``), and the project file.

    ``files`` is a provider's ``worktree_files``; a bare string, set by a user
    adapter, is one file, not its characters.
    """
    copies = [files] if isinstance(files, str) else list(files)
    if project_path:
        copies.append(os.path.relpath(project_path, root))
    return copies


class _Checked(NamedTuple):
    """A copy ``_check_copy`` looked at: why it is skipped ("" when it is not), and where it goes."""

    reason: str
    source: str = ""
    target: str = ""


#: Why a copy the CLI asked for may be skipped without a word: a provider file
#: the user does not have is the usual case, not a fault.
_UNTOLD_SKIPS = ("not in the main tree", "outside the repository")


def _within(base: str, path: str) -> bool:
    """Whether ``path``, every link resolved, is ``base`` or below it."""
    real_base = os.path.normcase(os.path.realpath(base))
    real = os.path.normcase(os.path.realpath(path))
    try:
        return os.path.commonpath([real_base, real]) == real_base
    except ValueError:
        return False  # another drive


def _check_copy(root: str, worktree: str, relative: str) -> _Checked:
    """A copy of ``relative`` from ``root`` to ``worktree``: its paths, or why it is skipped."""
    parts = ws.repository_parts(relative)
    if parts is None:
        return _Checked("outside the repository")
    if ws.linked_on_path(root, parts) or ws.linked_on_path(worktree, parts):
        return _Checked("a link")
    source = os.path.join(root, *parts)
    target = os.path.join(worktree, *parts)
    if not os.path.lexists(source):
        return _Checked("not in the main tree")
    if not os.path.isfile(source):
        return _Checked("not a file")
    # Checked again resolved, in case a step became a link after the walk above.
    if not _within(root, source) or not _within(worktree, target):
        return _Checked("a link")
    return _Checked("", source, target)


def _copy_missing(source: str, target: str) -> None:
    if os.path.isfile(source) and not os.path.lexists(target):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        # With the source's mode: settings.local.json can hold tokens.
        shutil.copy2(source, target)


def copy_ignored(root: str, worktree: str, files: Sequence[str]) -> List[Dict[str, str]]:
    """Copy each of ``files`` from ``root`` into ``worktree``, one the user made; those left out, with why.

    For a worktree whose tree is the user's own work, unlike a unit's copy:
    beside ``_check_copy``, a file git does not ignore *there* is left out,
    since it would read as part of the change. One already there is kept as
    it is, without a word. Raises ``OSError`` when a copy fails.
    """
    skipped: List[Dict[str, str]] = []
    for relative in files:
        checked = _check_copy(root, worktree, relative)
        reason = checked.reason
        if not reason:
            if os.path.lexists(checked.target):
                continue
            # "./" first, so that no name reads as an option or a pathspec's magic.
            name = "./" + "/".join(ws.repository_parts(relative) or [])
            code, _, _ = ws.git(["check-ignore", "-q", "--", name], worktree)
            if code == 0:
                _copy_missing(checked.source, checked.target)
                continue
            reason = "not ignored by git in this worktree"
        skipped.append({"path": relative, "reason": reason})
    return skipped


def _units_dir(path: str) -> None:
    """Make ``<repo>.units``, the parent of worktree ``path``, for this user alone.

    Raises ``WorktreeError`` when it is a link, or on POSIX another user's:
    what is copied into a worktree must not be readable by someone else. One
    that already exists open to others is closed to them.
    """
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    if ws.is_link(parent):
        raise WorktreeError("%s is a link; refusing to make a worktree in it" % parent)
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        info = os.stat(parent)
        if info.st_uid != getuid():
            raise WorktreeError("%s belongs to another user; refusing to make a worktree in it" % parent)
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.chmod(parent, 0o700)


def create(
    workspace: ws.Workspace, name: str, copies: Sequence[str] = (), checked_copies: Sequence[str] = ()
) -> Dict[str, Any]:
    """Make unit ``name``'s worktree; its fields for the unit's record.

    ``worktree``, ``base_tree``, ``base_commit``, ``links`` (the names linked
    in) and ``checks_skipped`` (a link failed, so the unit's own checks would
    run without its environment). Raises ``WorktreeError`` when git cannot
    make it; nothing is left behind then.

    ``copies`` are repository-relative files it is given a copy of when the
    user's tree has them, beside the plan and the decisions (``copies_for``).
    Each goes through ``_check_copy``: one the user's tree lacks, or one
    outside the repository (an absolute one, one with a drive), is skipped
    silently; one that is not a file, or one through a link in the user's tree
    or the worktree, is skipped and told.

    ``checked_copies`` are the project's ``implementation.worktree_files``,
    copied the same way but each skip told. ``copies_skipped`` lists the told
    skips, ``{"path", "reason"}``, and is set only when there is one.
    """
    root = workspace.root
    wanted = [
        entry for entry in LINKED_NAMES if os.path.isdir(os.path.join(root, entry)) and _ignored(root, entry)
    ]
    base_tree, tree_error = ws.write_tree_or_error(root, excludes(workspace, wanted))
    if not base_tree:
        raise WorktreeError("git could not record the working tree (%s)" % (tree_error or "no reason given"))
    code, head, _ = ws.git(["rev-parse", "--verify", "-q", "HEAD"], root)
    parents = ["-p", head.strip()] if code == 0 and head.strip() else []
    code, out, err = ws.git(
        ["commit-tree", "--no-gpg-sign", base_tree, *parents, "-m", _commit_message(name)],
        root,
        env=IDENTITY,
    )
    base_commit = out.strip()
    if code != 0 or not base_commit:
        raise WorktreeError("git commit-tree failed: %s" % err.strip())
    path = location(root, base_commit, name)
    _units_dir(path)
    code, _, err = ws.git(["worktree", "add", "--detach", path, base_commit], root, timeout=600)
    if code != 0:
        ws.git(["worktree", "prune"], root)
        raise WorktreeError("git worktree add failed: %s" % err.strip())

    links: List[str] = []
    checks_skipped = False
    for entry in wanted:
        try:
            _link(os.path.join(root, entry), os.path.join(path, entry))
            links.append(entry)
        except OSError:
            checks_skipped = True
    wanted_copies: List[str] = list(copies)
    for relative in (workspace.plan_path, workspace.decisions_path):
        wanted_copies.append(os.path.relpath(relative, root))
    record = {
        "worktree": path,
        "base_tree": base_tree,
        "base_commit": base_commit,
        "links": links,
        "checks_skipped": checks_skipped,
    }
    try:
        skipped: List[Dict[str, str]] = []
        for silent, entries in ((_UNTOLD_SKIPS, wanted_copies), ((), checked_copies)):
            for relative in entries:
                checked = _check_copy(root, path, relative)
                if not checked.reason:
                    _copy_missing(checked.source, checked.target)
                elif checked.reason not in silent:
                    skipped.append({"path": relative, "reason": checked.reason})
        if skipped:
            record["copies_skipped"] = skipped
    except OSError as exc:
        remove(root, record, name)
        raise WorktreeError("could not copy into the worktree: %s" % exc) from None
    return record


# --------------------------------------------------------------------------- removal


def _safe_rmtree(path: str) -> None:
    """Delete ``path`` without ever descending a link: each link met is unlinked.

    ``shutil.rmtree`` is not used: before Python 3.12 it follows a junction.
    """
    if ws.is_link(path):
        ws.unlink_link(path)
        return
    with os.scandir(path) as entries:
        children = [entry.path for entry in entries]
    for child in children:
        if ws.is_link(child):
            ws.unlink_link(child)
        elif os.path.isdir(child):
            _safe_rmtree(child)
        else:
            try:
                os.unlink(child)
            except PermissionError:
                os.chmod(child, stat.S_IWRITE)
                os.unlink(child)
    os.rmdir(path)


def _git_remove(root: str, path: str) -> None:
    """One ``git worktree remove --force``; ``PermissionError`` when the directory stays."""
    code, _, err = ws.git(["worktree", "remove", "--force", path], root, timeout=600)
    if code != 0 and os.path.exists(path):
        raise PermissionError("git worktree remove failed: %s" % err.strip())


def _same_path(one: str, other: str) -> bool:
    return os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other))


def _commit_message(name: str) -> str:
    return "dev-orchestra unit %s" % name


def _unit_commit(root: str, base_commit: Any, name: str) -> bool:
    """Whether ``base_commit`` is the full id of a commit ``create`` made for unit ``name``."""
    if not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base_commit):
        return False
    code, out, _ = ws.git(["cat-file", "commit", base_commit], root)
    if code != 0:
        return False
    _, _, message = out.partition("\n\n")
    return message.strip() == _commit_message(name)


def _is_unit_worktree(root: str, path: str, base_commit: Any, name: str) -> bool:
    """Whether ``path`` is unit ``name``'s worktree, made from ``base_commit``.

    Not a link, in a ``<repo>.units`` that is not one, and exactly where
    ``location`` puts it, for a ``base_commit`` that is this repository's
    commit for that unit. Listed by ``git worktree list`` or not: a removal
    that failed part way can leave it unlisted. The path and the commit come
    from ``units.json``, which an agent could have rewritten, and whatever
    they name is deleted -- so neither another unit's worktree nor any other
    directory passes.
    """
    if ws.is_link(path) or not _unit_commit(root, base_commit, name):
        return False
    expected = location(root, str(base_commit), name)
    if ws.is_link(os.path.dirname(expected)):
        return False
    return _same_path(path, expected)


def remove(root: str, record: Dict[str, Any], name: str) -> bool:
    """Remove the worktree unit ``name``'s ``record`` names; whether it is gone.

    Nothing is touched unless the path is that unit's worktree
    (``_is_unit_worktree``); a path already gone has only ``git
    worktree prune`` run. The ``LINKED_NAMES`` links first, each checked
    with ``lstat`` and unlinked without being followed; then ``git worktree
    remove``, retried while something holds a file; then whatever is left,
    by ``_safe_rmtree``; then ``git worktree prune``.
    """
    path = record.get("worktree")
    if not isinstance(path, str) or not path:
        return True
    if not os.path.lexists(path):
        ws.git(["worktree", "prune"], root)
        return True
    if not _is_unit_worktree(root, path, record.get("base_commit"), name):
        return False
    # Only these names, never the record's own list: units.json could name any path.
    for linked in LINKED_NAMES:
        link = os.path.join(path, linked)
        if ws.is_link(link):
            try:
                ws.unlink_link(link)
            except OSError:
                pass
    return _remove_directory(root, path)


def _remove_directory(root: str, path: str) -> bool:
    """Remove a worktree its caller has checked is one of ours; whether it is gone."""
    if os.path.lexists(path):
        delay, cap = _REMOVE_BACKOFF
        for attempt in range(_REMOVE_TRIES):
            try:
                _git_remove(root, path)
                break
            except OSError:
                if attempt + 1 < _REMOVE_TRIES:
                    time.sleep(delay)
                    delay = min(delay * 2, cap)
    if os.path.lexists(path):
        try:
            _safe_rmtree(path)
        except OSError:
            pass
    ws.git(["worktree", "prune"], root)
    return not os.path.lexists(path)


# --------------------------------------------------------------------------- inert worktrees

#: Agent directories scrubbed beside the protected and the CI ones. ``.agents`` holds Codex's skills
#: and Antigravity's plugins (``.agents/plugins/``, ``.agents/plugins.json``).
_INERT_DIRS = (".agents", ".cursor", ".gemini")

#: Agent instruction files scrubbed beside the protected ones. Codex reads ``AGENTS.override.md``
#: in place of the ``AGENTS.md`` beside it.
_INERT_FILES = ("AGENTS.override.md", "GEMINI.md", "CLAUDE.local.md")


#: The directory name :func:`inert_location` gives.
INERT_NAME = re.compile(r"^[0-9a-f]{8}-range-[0-9a-f]{12}$")


class Inert(NamedTuple):
    """An inert worktree: where it is, the commit it holds, and what was scrubbed from it."""

    path: str
    head: str
    scrubbed: List[str]


def inert_location(root: str, head: str) -> str:
    """Where the inert worktree of commit ``head`` is made."""
    return location(root, head, "range-%s" % head[:12])


def _inert_env(root: str, hooks: str) -> Dict[str, str]:
    """The environment ``git worktree add`` checks a commit out with, so nothing it names is run.

    No hook, no fsmonitor, no submodule, no external diff, and every filter
    driver of any config layer, the user's global one included, emptied: a
    commit's ``.gitattributes`` chooses which driver runs. Added after the
    ``GIT_CONFIG_*`` the process has: git takes the last value of a key.
    """
    pairs = [
        ("core.hooksPath", hooks),
        ("core.fsmonitor", "false"),
        ("submodule.recurse", "false"),
        ("diff.external", ""),
    ]
    code, out, err = ws.git_bytes(["config", "-z", "--name-only", "--get-regexp", r"^filter\."], root)
    # 1 is git's "none found"; anything else leaves the drivers unknown.
    if code not in (0, 1):
        raise WorktreeError("could not list git's filter drivers: %s" % err.strip())
    drivers: List[str] = []
    for key in out.decode("utf-8", "surrogateescape").split("\0"):
        driver = key[len("filter.") :].rpartition(".")[0]
        if driver and driver not in drivers:
            drivers.append(driver)
    for driver in drivers:
        for name, value in (("smudge", ""), ("clean", ""), ("process", ""), ("required", "false")):
            pairs.append(("filter.%s.%s" % (driver, name), value))
    return {"GIT_LFS_SKIP_SMUDGE": "1", "GIT_TERMINAL_PROMPT": "0", **config_env(pairs)}


def config_env(pairs: Sequence["tuple[str, str]"]) -> Dict[str, str]:
    """The environment that sets each ``(key, value)`` of git's configuration, after what the process has."""
    try:
        count = max(int(os.environ.get("GIT_CONFIG_COUNT", "0") or "0"), 0)
    except ValueError:
        count = 0
    env = {"GIT_CONFIG_COUNT": str(count + len(pairs))}
    for index, (key, value) in enumerate(pairs, count):
        env["GIT_CONFIG_KEY_%d" % index] = key
        env["GIT_CONFIG_VALUE_%d" % index] = value
    return env


def _scrub(root: str, path: str, head: str) -> List[str]:
    """Remove from worktree ``path`` what could steer an agent run in it; the paths removed.

    Agent and CI directories and files at any depth, by the commit's own
    listing, and any symlink that leads out of the worktree. A file named
    with its directory (``.claude/settings.json``) matches with it only: an
    ordinary ``src/settings.json`` stays. Raises ``WorktreeError`` when one
    cannot be removed.
    """
    code, listing, err = ws.git_bytes(["ls-tree", "-r", "-z", head], root, timeout=600)
    if code != 0:
        raise WorktreeError("git ls-tree failed: %s" % err.strip())
    directories = {name.casefold() for name in (*protected.PROTECTED_DIRS, *protected.CI_DIRS, *_INERT_DIRS)}
    named = (
        *protected.PROTECTED_FILES,
        *protected.CI_FILES,
        *push_guard.WORKTREE_AGENT_CONFIG,
        *_INERT_FILES,
    )
    # Each with a slash before it, so it matches at any depth and never in the middle of a name.
    files = tuple({"/" + name.casefold() for name in named})
    scrubbed: List[str] = []
    for entry in listing.split(b"\0"):
        header, tab, raw = entry.partition(b"\t")
        if not tab:
            continue
        name = os.fsdecode(raw)
        parts = name.split("/")
        target = os.path.join(path, *parts)
        steers = ("/" + name.casefold()).endswith(files) or any(p.casefold() in directories for p in parts)
        leaves = header.startswith(b"120000") and not _within(path, target)
        if not steers and not leaves:
            continue
        if ws.linked_on_path(path, parts[:-1]):
            raise WorktreeError("%s is reached through a link in the worktree" % plain(name))
        try:
            if ws.is_link(target):
                ws.unlink_link(target)
            elif os.path.isdir(target):
                os.rmdir(target)  # a submodule's directory, never filled
            elif os.path.lexists(target):
                os.unlink(target)
        except OSError as exc:
            raise WorktreeError(
                "could not remove %s from the worktree: %s" % (plain(name), plain(str(exc)))
            ) from None
        scrubbed.append(name)
        for depth in range(len(parts) - 1, 0, -1):
            try:
                os.rmdir(os.path.join(path, *parts[:depth]))
            except OSError:
                break  # not empty yet
    return scrubbed


def create_inert(root: str, head: str) -> Inert:
    """Check commit ``head`` (a full id) out, detached, with nothing of it run and nothing of it trusted.

    Raises ``WorktreeError`` when it cannot be made or scrubbed; what was
    made is removed then.
    """
    if not ws.is_tree_id(head):
        raise WorktreeError("%r is not a commit id" % head)
    path = inert_location(root, head)
    if os.path.lexists(path):
        raise WorktreeError("%s already exists" % path)
    _units_dir(path)
    hooks = tempfile.mkdtemp(prefix="dev-orchestra2-no-hooks-")
    try:
        code, _, err = ws.git(
            ["worktree", "add", "--detach", path, head], root, timeout=600, env=_inert_env(root, hooks)
        )
        if code != 0:
            raise WorktreeError("git worktree add failed: %s" % err.strip())
        return Inert(path, head, _scrub(root, path, head))
    except BaseException:
        remove_inert(root, path, head)
        raise
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(hooks)


def _listed_at(root: str, path: str, head: str) -> bool:
    """Whether ``git worktree list`` has a worktree at ``path`` whose HEAD is ``head``."""
    code, out, _ = ws.git(["worktree", "list", "--porcelain"], root)
    if code != 0:
        return False
    for block in out.split("\n\n"):
        lines = block.strip().split("\n")
        where = lines[0]
        if where.startswith("worktree ") and _same_path(where[len("worktree ") :], path):
            return "HEAD %s" % head in lines
    return False


def remove_inert(root: str, path: str, head: str) -> bool:
    """Remove the inert worktree of ``head`` at ``path``; whether it is gone.

    ``path`` may come from a marker file, and what it names is deleted. So
    nothing is touched unless it is exactly where ``inert_location`` puts it,
    neither it nor its parent is a link, and git lists it as a worktree of
    this repository at ``head``.
    """
    if not isinstance(path, str) or not path or not ws.is_tree_id(head):
        return False
    expected = inert_location(root, head)
    if not _same_path(path, expected) or ws.is_link(os.path.dirname(expected)):
        return False
    if not os.path.lexists(expected):
        ws.git(["worktree", "prune"], root)
        return True
    if ws.is_link(expected) or not _listed_at(root, expected, head):
        return False
    return _remove_directory(root, expected)
