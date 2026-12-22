"""Done criterion 8: the callers scope reaches the 1.6.0 bugs a changed contract caused.

``tests/fixtures/baseline_scope/<id>/`` holds, per bug, a reduced copy of the
files at the fix's parent (``base/``) and the change to the contract
(``change/``), each under its real path with ``.txt`` appended. A line
``@line N`` in a comment puts the next line at N, so every site keeps the line
it had (``docs/v2/baseline-1.6.0.md``, "Scope relation").

Each case is searched among more than fifty other sites of the same name: the
bug's site has to be kept by its rank, not by luck.
"""

from __future__ import annotations

import os
import re
import unittest
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from helpers import FIXTURES_DIR, IsolatedCase, has_git, read_file

from orchestra import context as context_mod
from orchestra import review_scope
from orchestra import workspace as ws

_LINE_RE = re.compile(r"\W*@line (\d+)\W*")

SCRIPTS = "scripts/orchestrator/"


class Bug(NamedTuple):
    id: str
    symbol: str
    term: str
    why: str
    #: The line that names the contract, and the function it is in.
    site: str
    enclosing: Optional[str]
    #: The baseline row's location, and whether the site's entry shows that very line.
    location: str
    shows_location: bool
    #: Where the other sites of the name are: ``code``, ``tests`` or ``docs``, and how many.
    decoys: Tuple[str, int]


BUGS = (
    Bug(
        "451-2",
        "Paths.projects_dir",
        "projects_dir",
        "caller",
        SCRIPTS + "project_drift.py:78",
        "_definition_place",
        SCRIPTS + "project_drift.py:93",
        True,
        ("code", 60),
    ),
    Bug(
        "451-8",
        "read_active",
        "read_active",
        "caller",
        SCRIPTS + "cli_project.py:328",
        "cmd_project_show",
        SCRIPTS + "cli_project.py:460",
        False,
        ("code", 60),
    ),
    Bug(
        "451-10",
        "release_active",
        "release_active",
        "caller",
        SCRIPTS + "cli_project_task.py:404",
        "cmd_project_task_report",
        SCRIPTS + "cli_project_task.py:404",
        True,
        ("code", 60),
    ),
    Bug(
        "451-14",
        "listing",
        "listing",
        "caller",
        SCRIPTS + "project_run.py:426",
        "live_runs",
        SCRIPTS + "project_run.py:425",
        True,
        ("code", 60),
    ),
    Bug(
        "454-2",
        "_untracked_gitlinks",
        "_untracked_gitlinks",
        "caller",
        SCRIPTS + "review_snapshot.py:288",
        "_tracked_diff",
        SCRIPTS + "review_snapshot.py:287",
        True,
        ("tests", 55),
    ),
    Bug(
        "451-18",
        "projects.dir",
        "projects.dir",
        "doc-mention",
        "references/configuration.md:726",
        None,
        "references/configuration.md:726",
        True,
        ("docs", 60),
    ),
)


def expanded(text: str) -> str:
    """``text`` with each ``@line N`` marker replaced by the blank lines that put the next line at N."""
    lines: List[str] = []
    for line in text.splitlines():
        marker = _LINE_RE.fullmatch(line)
        if marker is None:
            lines.append(line)
            continue
        wanted = int(marker.group(1)) - 1
        if len(lines) > wanted:
            raise AssertionError("line %d is already past" % (wanted + 1))
        lines += [""] * (wanted - len(lines))
    return "\n".join(lines) + "\n"


class BaselineCallers(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        if not has_git():
            self.skipTest("git is required")
        self.init_git_repo()

    def lay_down(self, bug: Bug, side: str) -> None:
        top = os.path.join(FIXTURES_DIR, "baseline_scope", bug.id, side)
        for directory, _, names in os.walk(top):
            for name in names:
                source = os.path.join(directory, name)
                relative = os.path.relpath(source, top).replace(os.sep, "/")
                self.assertTrue(relative.endswith(".txt"), relative)
                self.write(relative[: -len(".txt")], expanded(read_file(source)))

    def lay_decoys(self, bug: Bug) -> None:
        """Other sites of the name, their paths sorted before the bug's own."""
        where, count = bug.decoys
        if where == "docs":
            self.write("CHANGELOG.md", "".join("- `%s` line %d\n" % (bug.term, n) for n in range(count)))
            return
        for number in range(count):
            name = "a_decoy_%02d" % number
            path = "tests/test_%s.py" % name if where == "tests" else "%s%s.py" % (SCRIPTS, name)
            self.write(path, "def %s(other):\n    return other.%s(%d)\n" % (name, bug.term, number))

    def scope(self, bug: Bug) -> Tuple[Dict[str, Any], str]:
        """The scope of the bug's change, cut to the default budget, and the change's diff."""
        self.git("rm", "-rfq", "--ignore-unmatch", ".")
        self.lay_down(bug, "base")
        self.lay_decoys(bug)
        self.commit_all("base %s" % bug.id)
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.lay_down(bug, "change")
        diff = self.git("diff", "HEAD").stdout
        files = self.git("diff", "--name-only", "HEAD").stdout.split()
        found = review_scope.compute(self.project, base, ws.write_tree(self.project), diff, files, [])
        return review_scope.adopt(found, {"sha256": "x"}, 30_000, "review-scope.json"), diff

    def test_site_in_scope(self):
        for bug in BUGS:
            with self.subTest(bug=bug.id):
                found, diff = self.scope(bug)
                self.assertEqual(found["status"], "ok")
                entries = [e for e in found["entries"] if e["site"] == bug.site and e["term"] == bug.term]
                self.assertEqual(len(entries), 1, [e["site"] for e in found["entries"]][:5])
                (entry,) = entries
                self.assertEqual(
                    (entry["symbol"], entry["why"], entry["enclosing"]), (bug.symbol, bug.why, bug.enclosing)
                )
                self.assertNotIn(bug.site, [cut.get("site") for cut in found["cut"]])
                self.check_not_a_hunk(bug, diff)
                self.check_location(bug, entry)
                # The decoys did not fit: the site was kept ahead of them.
                more = [cut for cut in found["cut"] if cut.get("more_sites")]
                self.assertEqual([cut["term"] for cut in more], [bug.term], found["cut"])
                self.assertEqual(more[0]["more_sites"], 1 + bug.decoys[1] - review_scope.SITES_PER_TERM)

    def check_not_a_hunk(self, bug: Bug, diff: str) -> None:
        """The change itself does not show the site."""
        path, line = bug.site.rsplit(":", 1)
        sides = context_mod.changed_sides(diff, [path])
        ranges = sides[path].hunk_ranges if path in sides else []
        self.assertFalse(any(lo <= int(line) <= hi for lo, hi in ranges), ranges)

    def check_location(self, bug: Bug, entry: Dict[str, Any]) -> None:
        """Whether the entry's text covers the baseline row's own line."""
        path, line = bug.location.rsplit(":", 1)
        source = read_file(os.path.join(self.project, *path.split("/"))).split("\n")
        self.assertEqual(path, entry["site"].rsplit(":", 1)[0])
        start = "\n".join(source).index(entry["text"])
        first = "\n".join(source)[:start].count("\n") + 1
        last = first + entry["text"].count("\n")
        self.assertEqual(first <= int(line) <= last, bug.shows_location, (first, last))


if __name__ == "__main__":
    unittest.main()
