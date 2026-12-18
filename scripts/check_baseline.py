"""Check the 1.6.0 baseline's shas against the release tags.

``docs/v2/baseline-1.6.0-evidence.tsv`` names, per bug, the commit that wrote
the faulty lines, the merge that brought it to ``main`` and the merge that
fixed it. ``tests/test_baseline_doc.py`` holds the document to that file
without git; this script is the half that needs history and tags, so it runs
in CI's ``port-accounting`` job, which fetches both.

For every row it checks that:

- each sha names a commit in this repository;
- the evidence commit is an ancestor of the introducing merge;
- the introducing merge is in ``v1.6.0`` and not in ``v1.5.0``;
- the fix merge is in ``v1.6.0`` and not in ``v1.5.0``, and comes after the
  introducing merge.

Exit 0 when every row holds, 1 otherwise (each failure is printed), 2 when the
file or the tags cannot be read.
"""

from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
from typing import Dict, List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVIDENCE = os.path.join(REPO_ROOT, "docs", "v2", "baseline-1.6.0-evidence.tsv")
RELEASE = "v1.6.0"
PREVIOUS = "v1.5.0"


def read_rows(path: str) -> List[Dict[str, str]]:
    """The evidence file's rows, keyed by its header."""
    with open(path, encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True)


def _is_commit(sha: str) -> bool:
    return _git("rev-parse", "--verify", "--quiet", "--end-of-options", sha + "^{commit}").returncode == 0


def _is_ancestor(older: str, newer: str) -> bool:
    return _git("merge-base", "--is-ancestor", older, newer).returncode == 0


def problems(rows: List[Dict[str, str]]) -> List[str]:
    """Every way the rows disagree with the history; empty when they all hold."""
    found = []
    for row in rows:
        rid = row["id"]
        shas = {key: row[key] for key in ("evidence_sha", "introducing_merge", "fix_merge")}
        missing = [key for key, sha in shas.items() if not _is_commit(sha)]
        if missing:
            found.append("%s: not a commit here: %s" % (rid, ", ".join(missing)))
            continue
        evidence, introducing, fix = shas["evidence_sha"], shas["introducing_merge"], shas["fix_merge"]
        if not _is_ancestor(evidence, introducing):
            found.append("%s: the evidence commit is not in the introducing merge" % rid)
        for label, sha in (("introducing", introducing), ("fix", fix)):
            if not _is_ancestor(sha, RELEASE):
                found.append("%s: the %s merge is not in %s" % (rid, label, RELEASE))
            if _is_ancestor(sha, PREVIOUS):
                found.append("%s: the %s merge is already in %s" % (rid, label, PREVIOUS))
        if not _is_ancestor(introducing, fix):
            found.append("%s: the fix merge does not come after the introducing merge" % rid)
    return found


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="Check the 1.6.0 baseline's shas against the release tags.")
    parser.add_argument("--evidence", default=EVIDENCE, help="the evidence file (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        rows = read_rows(args.evidence)
    except OSError as exc:
        print("check_baseline: cannot read %s: %s" % (args.evidence, exc), file=sys.stderr)
        return 2
    for tag in (RELEASE, PREVIOUS):
        if not _is_commit(tag):
            print("check_baseline: tag %s is not here; fetch the tags first" % tag, file=sys.stderr)
            return 2
    found = problems(rows)
    for line in found:
        print(line)
    if found:
        return 1
    print("check_baseline: %d rows hold against %s and %s" % (len(rows), PREVIOUS, RELEASE))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
