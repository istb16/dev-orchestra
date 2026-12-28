"""The never-delegable paths: what no approver may approve, and no delegated run may change (T8 plan, 1).

:func:`match` is the one check: the plan's files before an approval is
delegated, and the diff after a delegated one (``stages_build``), are both
asked through it. It names classes of files by their names -- logins,
permissions, secrets, payments, database changes, deployment, configuration,
dependencies, the approval gate and the push guard themselves, adapters,
instruction files, hooks and CI -- so it cannot be complete; the high-risk
patterns in force are added to it. A project file can come with the branch
under review: it adds patterns (``extra_high_risk_paths``) and never takes
one out (``LoadedConfig.casting_patterns``), and replacing
``high_risk_paths`` in the global file leaves the built-in list in place.

What cannot be told is the human's to decide: :func:`plan_paths_problem`
says why a file list is not one to judge, and :func:`changed_since_head` is
None, never empty, when git cannot list the tree.

Nothing here writes.
"""

from __future__ import annotations

import os
import posixpath
from typing import Iterable, List, Optional, Sequence, Tuple

from . import casting, changeset, diffcheck, protected
from . import optimization as opt_mod
from . import units as units_mod
from . import workspace as ws
from .config import LoadedConfig

#: Logins, permissions, the database and deployment, beside ``optimization.DEFAULT_HIGH_RISK_PATHS``.
RISK_PATTERNS: Tuple[str, ...] = ("*role*", "*rbac*", "alembic/*", "*/alembic/*", "*deploy*")

#: Beside ``protected.is_secret``.
SECRET_PATTERNS: Tuple[str, ...] = ("*.env", "*.env.*")

#: The approval gate (the modules that hold or enforce its pinned records included), the push guard
#: and the adapters' flags.
GATE_PATTERNS: Tuple[str, ...] = (
    "*approv*",
    "*delegat*",
    "*recheck*",
    "*protected*",
    "*_gate*",
    "*gates*",
    "*diffcheck*",
    "*changeset*",
    "*optimization*",
    "*units_merge*",
    "*worktrees*",
    "*stage_runner*",
    "*stages_design*",
    "*stages_build*",
    "*stop_kinds*",
    "*home_state*",
    "*guard*",
    "*sandbox*",
    "*trust*",
    "*adapter*",
    "providers/*",
    "*/providers/*",
)

CONFIG_PATTERNS: Tuple[str, ...] = (
    "*config*",
    "*settings*",
    "*.conf",
    "*.toml",
    "*.ini",
    "*.cfg",
    "*.yaml",
    "*.yml",
    "*.properties",
    ".env*",
    ".*rc",
    ".*rc.*",
    ".flake8",
)

DEPENDENCY_PATTERNS: Tuple[str, ...] = (
    "requirements*.txt",
    "requirements/*",
    "*/requirements/*",
    "*.lock",
    "*-lock.*",
    "package.json",
    "npm-shrinkwrap.json",
    "composer.json",
    "go.mod",
    "go.sum",
    "Gemfile",
    "*.gemspec",
    "Pipfile*",
    "pom.xml",
    "*.gradle*",
    "*.csproj",
    "setup.py",
)

HOOK_PATTERNS: Tuple[str, ...] = ("*hook*",)

#: Instruction, agent and CI files at any depth; ``ProtectedSet.reason`` knows them at the top only.
AGENT_PATTERNS: Tuple[str, ...] = (
    *(posixpath.basename(path) for path in (*protected.PROTECTED_FILES, *protected.CI_FILES)),
    *(
        pattern
        for name in (*protected.PROTECTED_DIRS, *protected.CI_DIRS)
        for pattern in (name + "/*", "*/" + name + "/*")
    ),
)


def patterns(loaded: LoadedConfig) -> Tuple[str, ...]:
    """What :func:`match` is given, case-folded: the built-in patterns and the high-risk ones in force."""
    found = (
        *opt_mod.DEFAULT_HIGH_RISK_PATHS,
        *opt_mod.risk_patterns(loaded.casting_patterns()),
        *RISK_PATTERNS,
        *SECRET_PATTERNS,
        *GATE_PATTERNS,
        *CONFIG_PATTERNS,
        *DEPENDENCY_PATTERNS,
        *HOOK_PATTERNS,
        *AGENT_PATTERNS,
    )
    return tuple(dict.fromkeys(pattern.replace("\\", "/").casefold() for pattern in found))


def match(
    paths: Iterable[str], found_patterns: Sequence[str], protected_set: changeset.Protected
) -> List[Tuple[str, str]]:
    """``(path, why)`` for each of ``paths`` that is never delegable, once each, in their order.

    ``found_patterns`` are :func:`patterns`'; names are compared case-folded,
    with ``/`` separators. A pattern with a ``/`` is read against the whole
    path, any other against the path or its base name.
    """
    matched: List[Tuple[str, str]] = []
    for path in dict.fromkeys(str(p).replace("\\", "/") for p in paths):
        why = protected_set.reason(path)
        if why:
            matched.append((path, "protected: %s" % why))
            continue
        hits = opt_mod.high_risk_matches([path.casefold()], found_patterns)
        if hits:
            matched.append((path, "matches %s" % hits[0][1]))
        elif protected.is_secret(path):
            matched.append((path, "looks like a secret"))
    return matched


def plan_files(plan: str, approved_set: Optional[diffcheck.ApprovedSet]) -> List[str]:
    """Every file a plan says it changes: Files to Modify (fenced lines included), its units' files and
    the resolved approved set. A path the plan only cites elsewhere is not one."""
    units = [entry for unit in casting.units_of(plan) for entry in unit.files]
    resolved = approved_set.paths.entries() if approved_set is not None else []
    return list(dict.fromkeys(units_mod.normalise(p) for p in [*casting.plan_paths(plan), *units, *resolved]))


def plan_paths_problem(
    plan: str, approved_set: Optional[diffcheck.ApprovedSet], known: Optional[Sequence[str]]
) -> str:
    """Why the plan's file list cannot be judged by :func:`match`; "" when it can.

    ``known`` are the repository's files (``units.known_files``), None when
    git could not list them. A directory, a glob, an unresolved name or an
    empty list could stand for any file.
    """
    if known is None:
        return "git could not list the repository's files"
    if approved_set is None or approved_set.paths.empty():
        return "the plan lists no file"
    if approved_set.problems:
        return approved_set.problems[0]
    files = set(known)
    for entry in plan_files(plan, approved_set):
        if entry in files:
            continue
        if units_mod.is_glob(entry):
            return "`%s` is a glob" % entry
        directory = entry.rstrip("/") + "/"
        if entry.endswith("/") or any(path.startswith(directory) for path in known):
            return "`%s` is a directory" % entry
        if "/" not in entry:
            return "`%s` is no file of the repository" % entry
    return ""


def changed_since_head(workspace: ws.Workspace, base: str = "HEAD") -> Optional[List[str]]:
    """The uncommitted changes of the working tree, untracked files included, without the workspace's own.

    With ``base``, a commit, what changed from it to the working tree, so
    what was committed since is listed too. Both names of a rename. None
    when git cannot list them all: no repository, no ``base``, or a nested
    repository git lists as one entry. Files git ignores are not in the list.
    """
    root = workspace.root
    found: List[str] = []
    for args in (
        ["diff", "--name-only", "--no-renames", "-z", base, "--"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    ):
        code, raw, _ = ws.git_bytes(args, root)
        if code != 0:
            return None
        found += [os.fsdecode(name) for name in raw.split(b"\0") if name]
    container = ws.inside_root(workspace.container, root)
    own = container.rstrip("/") + "/" if container else ""
    kept = [path for path in dict.fromkeys(found) if not (own and path.startswith(own))]
    return None if any(path.endswith("/") for path in kept) else sorted(kept)
