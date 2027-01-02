"""The implementer's approved set: the files an approved plan lets ``implement`` change.

:func:`approved_set` is resolved once, at ``design approve``, against the
repository's files as they are then (``units.known_files``), so the run being
checked never widens its own set. It is stored in the approval entry and its
event as ``approved_set: {literal, dirs, globs, problems}``; ``implement``
reads it back with :func:`from_dict` and hands its paths to
``stage_runner.result_check``, which stops ``outside-plan`` on any change it
does not cover.

The tokens are the backticked words on the lines under ``## Files to Modify``,
fenced lines skipped (``units.file_tokens``, which ``units.listed_files`` reads too), plus each unit's
``files``. Each becomes one entry:

- ``dir/``: covers the files under it, new ones included;
- a glob: covers what it matches, new files included;
- a path that is a known file, or one with a ``/`` that is not: itself (a new
  file is listed by its path);
- a short name or suffix that exactly one known file ends with: that file. A
  suffix never names a new file.

What makes a set doubtful is kept beside it as ``problems`` and printed by
``design`` and ``design approve``; only having no token at all stops
``implement``.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any, Dict, List, NamedTuple, Optional, Sequence

from . import changeset
from . import units as units_mod

#: A glob or directory matching more of the repository's files than this is a problem.
BROAD_LIMIT = 50

#: The problem of a plan that names no file at all; ``implement`` refuses on it.
NO_TOKENS = "the plan lists no file under ## Files to Modify and no unit names files"


class ApprovedSet(NamedTuple):
    """The approved set and what is doubtful about it."""

    paths: changeset.PathSet
    problems: List[str]

    def to_dict(self) -> Dict[str, List[str]]:
        return {**self.paths.to_dict(), "problems": list(self.problems)}

    def no_tokens(self) -> bool:
        return NO_TOKENS in self.problems


def from_dict(value: Any) -> Optional[ApprovedSet]:
    """The set an approval stored; None for an approval recorded without one."""
    if not isinstance(value, dict):
        return None

    def strings(key: str) -> List[str]:
        found = value.get(key)
        return [str(item) for item in found if isinstance(item, str)] if isinstance(found, list) else []

    paths = changeset.PathSet(tuple(strings("literal")), tuple(strings("dirs")), tuple(strings("globs")))
    return ApprovedSet(paths, strings("problems"))


def tokens(plan: str) -> List[str]:
    """The backticked tokens under ``## Files to Modify`` outside fences, then each unit's files."""
    found: List[str] = list(units_mod.file_tokens(plan))
    try:
        found += [entry for unit in units_mod.parse(plan) for entry in unit.files]
    except units_mod.UnitsError:
        pass
    ordered: List[str] = []
    for token in found:
        if token not in ordered:
            ordered.append(token)
    return ordered


def broad_problem(pattern: str, known: Optional[Sequence[str]]) -> str:
    """Why a ``--scope`` or plan glob or directory is too broad; "" when it is not.

    A glob whose literal prefix holds no ``/`` (``*``, ``*.py``, ``src*``), or
    a glob or directory matching more than :data:`BROAD_LIMIT` known files.
    """
    glob = units_mod.is_glob(pattern)
    if glob and "/" not in re.split(r"[*?\[]", pattern, maxsplit=1)[0]:
        return "glob `%s` has no directory prefix" % pattern
    if known is not None and (glob or pattern.endswith("/")):
        if glob:
            count = sum(1 for path in known if fnmatch.fnmatchcase(path, pattern))
        else:
            count = sum(1 for path in known if path.startswith(pattern))
        if count > BROAD_LIMIT:
            return "`%s` matches %d files (more than %d)" % (pattern, count, BROAD_LIMIT)
    return ""


def unresolved_problem(entry: str) -> str:
    """The problem of a bare name no file of the repository has."""
    return "`%s` names no file of the repository; a new file is listed by its path" % entry


def unlisted_tests(plan: str, found: ApprovedSet) -> List[str]:
    """The test files ``## Tests`` names that ``## Files to Modify`` does not.

    Said by ``design`` and ``design approve``, and no problem of the set: the
    section may name a test only to run it. A word is a test file when it is a
    path whose name holds ``test``; one with a line number is a reference.
    """
    named: List[str] = []
    for token in units_mod.test_tokens(plan):
        path = units_mod.normalise(token)
        name = path.rsplit("/", 1)[-1]
        if "/" not in path or "." not in name or "test" not in name.casefold() or ":" in path:
            continue
        if units_mod.safe_path(path) and not units_mod.is_glob(path) and not found.paths.covers(path):
            if path not in named:
                named.append(path)
    return named


def approved_set(plan: str, known: Optional[Sequence[str]]) -> ApprovedSet:
    """The plan's approved set, resolved against ``known`` (``units.known_files``; None when git failed)."""
    files = list(known or [])
    entries: List[str] = []
    #: The known files named, in full or by a short name: paths git listed, never patterns.
    resolved: List[str] = []
    problems: List[str] = []
    found = tokens(plan)
    if not found:
        return ApprovedSet(changeset.PathSet(), [NO_TOKENS])
    for token in found:
        if not units_mod.safe_path(token):
            problems.append("`%s` is not a repository-relative path" % token)
            continue
        entry = units_mod.normalise(token)
        if entry in files:
            # A file git listed is literal, whatever characters its name holds.
            resolved.append(entry)
            continue
        if units_mod.is_glob(entry) or entry.endswith("/"):
            problem = broad_problem(entry, known)
            if problem:
                problems.append(problem)
            entries.append(entry)
            continue
        if known is None:
            entries.append(entry)
            continue
        suffixed = [path for path in files if path.endswith("/" + entry)]
        if len(suffixed) == 1:
            resolved.append(suffixed[0])
        elif suffixed:
            problems.append("`%s` names %d files: %s" % (entry, len(suffixed), ", ".join(suffixed[:5])))
        elif any(path.startswith(entry + "/") for path in files):
            directory = entry + "/"
            problem = broad_problem(directory, known)
            if problem:
                problems.append(problem)
            entries.append(directory)
        else:
            entries.append(entry)
            if "/" not in entry:
                problems.append(unresolved_problem(entry))
    return ApprovedSet(changeset.PathSet.of(entries, files=resolved), problems)
