"""What a guarded run changed, sorted into the kinds a scope stop names.

:func:`classify` reads the run's result tree against its base tree twice --
``git diff --raw -z --no-abbrev -M`` for renames, and the ``--no-renames``
list ``units_merge`` merges from -- then looks at each path on disk: with
``lstat`` in the run's directory, and through ``realpath`` and
``workspace.linked_on_path`` in the user's tree, where a change is brought
back. The first kind found wins, in the order of :data:`KINDS`:

=================  ==============================================================
``unreadable``     the result tree or the change set could not be read
``git-dir``        a gitlink (``160000``) or a ``.git`` step in a path
``outside-repo``   a path that resolves outside the user's tree, or through a link
``protected``      a path ``protected.ProtectedSet`` names, even an allowed one
``symlink``        a new link (``120000``, or a link or junction on disk)
``rename``         a rename (``R``); the fixer's stop, the implementer's when a side
                   is outside the approved set
``delete``         a file deleted; as ``rename``
``mode``           ``100644`` <-> ``100755``; as ``rename``
``outside-plan``   a change outside the approved set (``implement`` and ``unit``)
=================  ==============================================================

(``partial-apply``, a fix whose rollback could not restore every file, is
``stages_build``'s stop, never one :func:`classify` returns.)

What each run kind stops on:

- ``fix``: every kind; a modify or an add outside the brief's allowed set is
  not a stop but a *rejected* entry, which the caller records and does not
  apply (``scope-exceeded``);
- ``implement`` and ``unit``: the first five always; ``rename``, ``delete``
  and ``mode`` only outside the approved set, where they are
  ``outside-plan``; any other change outside it is ``outside-plan`` too;
- ``test``: the first five; the tree having changed at all is the test's
  ``failed``.

This module records no stop: the caller does (``stage_runner``). The kinds
are ``stop_kinds``', the leaf that owns the whole stop vocabulary.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sys
from typing import Any, Iterable, List, NamedTuple, Optional, Protocol, Sequence, Tuple

from . import units_merge
from . import workspace as ws
from .stop_kinds import CHANGESET_KINDS

#: The kinds of a change-set stop, in the order they are looked for (``stop_kinds.CHANGESET_KINDS``).
KINDS: Tuple[str, ...] = CHANGESET_KINDS

#: The run kinds :func:`classify` takes.
RUN_KINDS = ("implement", "unit", "fix", "test")

ABSENT = "000000"
LINK = "120000"
GITLINK = "160000"
REGULAR = ("100644", "100755")


def case_folding() -> bool:
    """Whether the filesystem folds case: Windows and macOS (as their defaults do)."""
    return sys.platform.startswith("win") or sys.platform == "darwin"


class Protected(Protocol):
    """What :func:`classify` asks of the protected paths (``protected.ProtectedSet``)."""

    def reason(self, path: str) -> str: ...


class PathSet(NamedTuple):
    """A set of repository paths: literal paths, ``dir/`` prefixes and globs.

    A literal matches when equal (case-folded only on a case-folding
    filesystem), a directory by prefix, a glob by ``fnmatch.fnmatchcase``,
    whose ``*`` crosses ``/``.
    """

    literal: Tuple[str, ...] = ()
    dirs: Tuple[str, ...] = ()
    globs: Tuple[str, ...] = ()

    @classmethod
    def of(cls, entries: Iterable[str], files: Iterable[str] = ()) -> "PathSet":
        """Entries sorted by their shape: ``dir/``, a glob (``*?[``), or a literal path.

        ``files`` are paths git listed or a finding cites: each is literal,
        whatever it holds (``app/[id]/page.tsx``).
        """
        literal: List[str] = []
        dirs: List[str] = []
        globs: List[str] = []
        for entry, is_file in [*((e, False) for e in entries), *((f, True) for f in files)]:
            text = str(entry).replace("\\", "/")
            text = text[2:] if text.startswith("./") else text
            if not text:
                continue
            target = literal
            if not is_file:
                target = dirs if text.endswith("/") else (globs if any(c in text for c in "*?[") else literal)
            if text not in target:
                target.append(text)
        return cls(tuple(literal), tuple(dirs), tuple(globs))

    def entries(self) -> List[str]:
        return [*self.literal, *self.dirs, *self.globs]

    def empty(self) -> bool:
        return not (self.literal or self.dirs or self.globs)

    def covers(self, path: str) -> bool:
        text = path.replace("\\", "/")
        fold = case_folding()
        wanted = text.casefold() if fold else text
        for entry in self.literal:
            if (entry.casefold() if fold else entry) == wanted:
                return True
        for entry in self.dirs:
            if wanted.startswith(entry.casefold() if fold else entry):
                return True
        return any(fnmatch.fnmatchcase(text, entry) for entry in self.globs)

    def to_dict(self) -> "dict[str, List[str]]":
        return {"literal": list(self.literal), "dirs": list(self.dirs), "globs": list(self.globs)}


class Change(NamedTuple):
    """One entry of the ``-M`` diff: a rename names its source in ``old_path``."""

    path: str
    status: str
    old_mode: str
    new_mode: str
    old_blob: str
    new_blob: str
    old_path: str = ""

    @property
    def kind(self) -> str:
        """``add``, ``modify``, ``delete``, ``rename`` or ``type`` (a file became a link, say)."""
        if self.status.startswith("R"):
            return "rename"
        if self.new_mode == ABSENT:
            return "delete"
        if self.old_mode == ABSENT:
            return "add"
        if self.status.startswith("T"):
            return "type"
        return "modify"

    def paths(self) -> List[str]:
        return [self.old_path, self.path] if self.old_path else [self.path]


class Classified(NamedTuple):
    """What :func:`classify` found: the first stop, the changed paths, and what a fix leaves out."""

    #: ``(kind, detail)`` of the first stop, or None.
    hit: "Optional[tuple[str, Any]]"
    #: Every path changed, as ``units_merge`` lists them (no renames: a rename is a delete and an add).
    changed: Tuple[str, ...]
    #: ``fix`` only: the modify and add entries outside the allowed set, not applied.
    rejected: Tuple[Change, ...]


class Unreadable(RuntimeError):
    """A diff git could not give, or that could not be parsed."""


def renamed_changes(cwd: str, base: str, result: str, excludes: Sequence[str] = ()) -> List[Change]:
    """The ``-M`` diff of ``base`` to ``result``, one :class:`Change` per entry; ``Unreadable`` on failure."""
    pathspecs = [":(exclude)%s" % path for path in excludes]
    code, out, err = ws.git_bytes(
        [
            "diff",
            "--raw",
            "-z",
            "--no-abbrev",
            "-M",
            "--end-of-options",
            base,
            result,
            "--",
            ".",
            *pathspecs,
        ],
        cwd,
    )
    if code != 0:
        raise Unreadable("git diff -M %s %s failed: %s" % (base[:12], result[:12], err.strip()))
    fields = out.split(b"\0")
    found: List[Change] = []
    index = 0
    while index < len(fields) and fields[index].startswith(b":"):
        try:
            old_mode, new_mode, old_blob, new_blob, status = fields[index][1:].decode("ascii").split(" ")
        except ValueError as exc:
            raise Unreadable("git diff -M gave a line that cannot be read: %r" % fields[index][:80]) from exc
        two = status[:1] in ("R", "C")
        names = fields[index + 1 : index + (3 if two else 2)]
        if len(names) != (2 if two else 1):
            raise Unreadable("git diff -M ended inside an entry")
        paths = [ws.decode_name(name) for name in names]
        if two:
            found.append(Change(paths[1], status, old_mode, new_mode, old_blob, new_blob, paths[0]))
        else:
            found.append(Change(paths[0], status, old_mode, new_mode, old_blob, new_blob))
        index += 3 if two else 2
    return found


def _git_dir(change: Change) -> bool:
    if GITLINK in (change.old_mode, change.new_mode):
        return True
    return any(part.casefold() == ".git" for path in change.paths() for part in path.split("/"))


def _outside_repo(root: str, path: str) -> str:
    """Why ``path`` would not land inside the user's tree at ``root``; "" when it would."""
    parts = ws.repository_parts(path)
    if parts is None:
        return "%s is not a plain repository path" % path
    # The last part is the changed path itself: a link there is ``symlink``,
    # not a path through one, so only its directories are looked at.
    directories = list(parts[:-1])
    if ws.linked_on_path(root, directories):
        return "%s goes through a link in the working tree" % path
    real_root = ws.real_key(root)
    parent = ws.real_key(os.path.join(root, *directories))
    if parent != real_root and not parent.startswith(os.path.join(real_root, "")):
        return "%s resolves outside the working tree" % path
    return ""


def _symlink(cwd: str, change: Change, exempt: Sequence[str]) -> bool:
    """A new link: git's ``120000``, or a link or junction ``lstat`` finds in the run's directory."""
    if change.path in exempt or change.new_mode == ABSENT:
        return False
    return change.new_mode == LINK or ws.is_link(os.path.join(cwd, *change.path.split("/")))


def _mode_change(change: Change) -> bool:
    return (
        change.old_mode in REGULAR
        and change.new_mode in REGULAR
        and change.old_mode != change.new_mode
        and not change.status.startswith("R")
    )


def _shown(change: Change, lines: Sequence[str]) -> bool:
    """Whether the ``lines``, details of stops, are about every path of ``change``."""
    return all(any(_about(path, line) for line in lines) for path in change.paths())


#: What the stops of an ``implement`` or a unit write after a path; a fix's are never cleared this way.
_AFTER_PATH = re.compile(
    r" is a git directory or a gitlink| is a link"
    r"| is not a plain repository path| goes through a link in the working tree"
    r"| resolves outside the working tree| \(protected: .*\)"
    r"| \((?:add|modify|delete|type|mode change|renamed from .+)\): .*outside the approved set",
    re.DOTALL,
)


def _about(path: str, line: str) -> bool:
    """Whether ``line`` is one a stop writes of ``path``: a name elsewhere in its words does not count.

    The line is :func:`classify`'s, without the tag of its unit, or the label
    of a protected path (``stage_runner.protected_baseline``).
    """
    if line in ("cwd:" + path, "root:" + path):
        return True
    if line.startswith(path) and _AFTER_PATH.fullmatch(line, len(path)):
        return True
    old = re.escape(path)
    return (
        re.fullmatch(r".+ \(renamed from %s\): .+ outside the approved set" % old, line, re.DOTALL)
        is not None
    )


def classify(
    root: str,
    cwd: str,
    base: str,
    result: str,
    excludes: Sequence[str],
    links: Sequence[str],
    protected: Protected,
    kind: str,
    allowed: Optional[PathSet] = None,
    approved: Optional[PathSet] = None,
    *,
    shown: Sequence[str] = (),
) -> Classified:
    """The change set of ``cwd``'s ``result`` tree against ``base``, sorted (see the module docstring).

    ``root`` is the user's tree, ``cwd`` the run's directory (a worktree, or
    ``root`` itself); ``excludes`` what both trees leave out; ``links`` the
    names ``worktrees.create`` linked into ``cwd``, which are not new links.
    ``allowed`` is the fix brief's set (``kind="fix"``), ``approved`` the
    approval's (``implement``, ``unit``); without one no set is checked.
    ``shown`` are the lines of stops a human cleared: a change whose every
    path one of them names is let pass.
    """
    if kind not in RUN_KINDS:
        raise ValueError("unknown run kind %r" % kind)
    try:
        raw = units_merge.raw_changes(cwd, base, result, excludes)
        moved = renamed_changes(cwd, base, result, excludes)
    except Exception as exc:  # a change set that cannot be read is a stop, never a pass
        return Classified(("unreadable", "the change set could not be read: %s" % exc), (), ())
    changed = tuple(entry[0] for entry in raw)
    plain = [Change(path, "", old, new, ob, nb) for path, old, new, ob, nb in raw]
    if shown:
        plain = [change for change in plain if not _shown(change, shown)]
        moved = [change for change in moved if not _shown(change, shown)]

    def stop(name: str, detail: Any) -> Classified:
        return Classified((name, detail), changed, ())

    found = sorted({path for change in [*plain, *moved] if _git_dir(change) for path in change.paths()})
    if found:
        return stop("git-dir", ["%s is a git directory or a gitlink" % path for path in found])
    outside = []
    for path in sorted({path for change in moved for path in change.paths()}):
        why = _outside_repo(root, path)
        if why:
            outside.append(why)
    if outside:
        return stop("outside-repo", outside)
    named = []
    for path in sorted({path for change in moved for path in change.paths()}):
        why = protected.reason(path)
        if why:
            named.append("%s (protected: %s)" % (path, why))
    if named:
        return stop("protected", named)
    linked = [change.path for change in plain if _symlink(cwd, change, links)]
    if linked:
        return stop("symlink", ["%s is a link" % path for path in linked])
    within = approved if kind in ("implement", "unit") else None
    for name, picked in (
        ("rename", [c for c in moved if c.kind == "rename"]),
        ("delete", [c for c in moved if c.kind == "delete"]),
        ("mode", [c for c in moved if _mode_change(c)]),
    ):
        if kind == "fix" and picked:
            return stop(name, [_described(change) for change in picked])
    if within is not None:
        out = []
        for change in moved:
            sides = [path for path in change.paths() if not within.covers(path)]
            if sides:
                out.append(_outside_line(change, sides))
        if out:
            return stop("outside-plan", out)
    rejected: Tuple[Change, ...] = ()
    if kind == "fix" and allowed is not None:
        rejected = tuple(
            c for c in moved if c.kind in ("add", "modify", "type") and not allowed.covers(c.path)
        )
    return Classified(None, changed, rejected)


def _described(change: Change) -> str:
    if change.kind == "rename":
        return "%s renamed to %s" % (change.old_path, change.path)
    if change.kind == "delete":
        return "%s deleted" % change.path
    return "%s: mode %s -> %s" % (change.path, change.old_mode, change.new_mode)


def _outside_line(change: Change, sides: Sequence[str]) -> str:
    what = change.kind
    if what == "rename":
        return "%s (renamed from %s): %s outside the approved set" % (
            change.path,
            change.old_path,
            " and ".join(sides),
        )
    if _mode_change(change):
        what = "mode change"
    return "%s (%s): outside the approved set" % (change.path, what)
