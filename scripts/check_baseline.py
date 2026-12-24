"""Check the 1.6.0 baseline's shas against the release tags.

``docs/v2/baseline-1.6.0-evidence.tsv`` names, per bug, the commit that wrote
the faulty lines, the merge that brought it to ``main``, the merge that fixed
it and where the faulty line was (``location``, at the fix merge's first
parent). ``tests/test_baseline_doc.py`` holds the document to that file
without git; this script is the half that needs history and tags, so it runs
in CI's ``port-accounting`` job, which fetches both.

For every row it checks that:

- each sha names a commit in this repository;
- the evidence commit is in the introducing merge and not before it: it is
  not in the merge's first parent and not in ``v1.5.0``;
- ``evidence_subject`` is git's subject of the evidence commit;
- the introducing merge is a merge commit on ``v1.6.0``'s first-parent line
  and not in ``v1.5.0``;
- the fix merge is a merge commit on ``v1.6.0``'s first-parent line and not
  in ``v1.5.0``, and comes after the introducing merge;
- ``method=blame``: ``git blame`` of ``location`` at the fix merge's first
  parent names the evidence commit;
- ``method=log -L``: the code moved since, so the evidence commit changed the
  file in ``followed_from``, where the code first lived.

Exit 0 when every row holds, 1 otherwise (each failure is printed), 2 when the
file or the tags cannot be read.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import subprocess
import sys
from typing import Dict, List, Mapping, Optional, Sequence

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVIDENCE = os.path.join(REPO_ROOT, "docs", "v2", "baseline-1.6.0-evidence.tsv")
RELEASE = "v1.6.0"
PREVIOUS = "v1.5.0"
SHA_KEYS = ("evidence_sha", "introducing_merge", "fix_merge")
LOCATION = re.compile(r"\A(?P<path>[^:\s-][^:\s]*):(?P<line>[1-9]\d*)\Z")


def read_rows(path: str) -> List[Dict[str, str]]:
    """The evidence file's rows, keyed by its header."""
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def _git(root: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )


def _is_commit(root: str, sha: str) -> bool:
    found = _git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", sha + "^{commit}")
    return found.returncode == 0


def _is_ancestor(root: str, older: str, newer: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", older, newer).returncode == 0


def _is_merge(root: str, sha: str) -> bool:
    """Whether ``sha`` has two parents or more."""
    found = _git(root, "rev-list", "--parents", "-n", "1", "--end-of-options", sha)
    return found.returncode == 0 and len(found.stdout.split()) > 2


def _first_parent_line(root: str, ref: str) -> frozenset:
    """The commits on ``ref``'s first-parent line; empty when git cannot list them."""
    found = _git(root, "rev-list", "--first-parent", "--end-of-options", ref)
    return frozenset(found.stdout.split()) if found.returncode == 0 else frozenset()


def _subject(root: str, sha: str) -> Optional[str]:
    found = _git(root, "show", "-s", "--format=%s", "--end-of-options", sha)
    return found.stdout.strip() if found.returncode == 0 else None


def _blamed(root: str, fix: str, location: str) -> Optional[str]:
    """The commit git blame names for ``location`` at ``fix``'s first parent."""
    found = LOCATION.match(location)
    if found is None:
        return None
    line = found.group("line")
    lines = "%s,%s" % (line, line)
    path = found.group("path")
    result = _git(root, "blame", "--no-textconv", "-L", lines, "--porcelain", fix + "^1", "--", path)
    words = result.stdout.split()
    return words[0] if result.returncode == 0 and words else None


def _changed(root: str, sha: str, path: str) -> bool:
    result = _git(root, "diff-tree", "-r", "--no-commit-id", "--name-only", sha, "--", path)
    return result.returncode == 0 and bool(result.stdout.strip())


def problems(rows: Sequence[Mapping[str, Optional[str]]], root: str = REPO_ROOT) -> List[str]:
    """Every way the rows disagree with the history; empty when they all hold."""
    found = []
    release_line = _first_parent_line(root, RELEASE)
    for row in rows:
        rid = row.get("id") or "?"
        shas = {key: row.get(key) for key in SHA_KEYS}
        broken = [key for key, sha in shas.items() if not isinstance(sha, str)]
        if broken:
            found.append("%s: no value for: %s" % (rid, ", ".join(broken)))
            continue
        missing = [key for key, sha in shas.items() if not _is_commit(root, str(sha))]
        if missing:
            found.append("%s: not a commit here: %s" % (rid, ", ".join(missing)))
            continue
        evidence = str(shas["evidence_sha"])
        introducing = str(shas["introducing_merge"])
        fix = str(shas["fix_merge"])
        if not _is_ancestor(root, evidence, introducing):
            found.append("%s: the evidence commit is not in the introducing merge" % rid)
        if _is_ancestor(root, evidence, introducing + "^1"):
            found.append("%s: the evidence commit is already in the introducing merge's first parent" % rid)
        if _is_ancestor(root, evidence, PREVIOUS):
            found.append("%s: the evidence commit is already in %s" % (rid, PREVIOUS))
        stored = (row.get("evidence_subject") or "").strip()
        if stored != _subject(root, evidence):
            found.append("%s: evidence_subject is not the subject of the evidence commit" % rid)
        for label, sha in (("introducing", introducing), ("fix", fix)):
            if not _is_merge(root, sha):
                found.append("%s: the %s merge is not a merge commit" % (rid, label))
            if not _is_ancestor(root, sha, RELEASE):
                found.append("%s: the %s merge is not in %s" % (rid, label, RELEASE))
            elif sha not in release_line:
                found.append("%s: the %s merge is not on %s's first-parent line" % (rid, label, RELEASE))
            if _is_ancestor(root, sha, PREVIOUS):
                found.append("%s: the %s merge is already in %s" % (rid, label, PREVIOUS))
        if not _is_ancestor(root, introducing, fix):
            found.append("%s: the fix merge does not come after the introducing merge" % rid)
        method = row.get("method")
        location = row.get("location") or ""
        if method == "blame":
            if _blamed(root, fix, location) != evidence:
                found.append(
                    "%s: blame of %s at the fix's parent is not the evidence commit" % (rid, location)
                )
        elif method == "log -L":
            origin = row.get("followed_from") or ""
            if not origin or not _changed(root, evidence, origin):
                found.append("%s: the evidence commit did not change followed_from (%s)" % (rid, origin))
        else:
            found.append("%s: method %r is not blame or log -L" % (rid, method))
    return found


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="Check the 1.6.0 baseline's shas against the release tags.")
    parser.add_argument("--evidence", default=EVIDENCE, help="the evidence file (default: %(default)s)")
    parser.add_argument("--root", default=REPO_ROOT, help="the repository to read (default: this one)")
    args = parser.parse_args(argv)
    try:
        rows = read_rows(args.evidence)
    except (OSError, UnicodeDecodeError) as exc:
        print("check_baseline: cannot read %s: %s" % (args.evidence, exc), file=sys.stderr)
        return 2
    for tag in (RELEASE, PREVIOUS):
        if not _is_commit(args.root, tag):
            print("check_baseline: tag %s is not here; fetch the tags first" % tag, file=sys.stderr)
            return 2
    found = problems(rows, args.root)
    for line in found:
        print(line)
    if found:
        return 1
    print("check_baseline: %d rows hold against %s and %s" % (len(rows), PREVIOUS, RELEASE))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
