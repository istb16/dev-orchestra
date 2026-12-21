"""``scripts/check_baseline.py`` against a small repository built here.

The real file is checked in CI against the real tags; this feeds the same
code one bad row per failure branch, so a check that cannot fail shows.
"""

from __future__ import annotations

import contextlib
import csv
import io
import os
import subprocess
import tempfile
import unittest
from typing import Any, Dict, List, Optional

import check_baseline
from helpers import has_git, remove_tree  # puts scripts/ on the path

COLUMNS = (
    "id",
    "method",
    "evidence_sha",
    "evidence_subject",
    "introduced_by",
    "introducing_merge",
    "fix_pr",
    "fix_merge",
    "location",
    "followed_from",
)
IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")


def git(root: str, *args: str) -> str:
    result = subprocess.run(["git", *IDENTITY, *args], cwd=root, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def write(root: str, name: str, text: str) -> None:
    with open(os.path.join(root, name), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def commit(root: str, message: str) -> str:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)
    return git(root, "rev-parse", "HEAD")


def merge_branch(root: str, name: str, files: Dict[str, str]) -> Dict[str, str]:
    """Branch from main, commit ``files`` on it, merge it with a merge commit."""
    git(root, "checkout", "-q", "-b", name, "main")
    for path, text in files.items():
        write(root, path, text)
    own = commit(root, "work on " + name)
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", "-m", "merge " + name, name)
    return {"commit": own, "merge": git(root, "rev-parse", "HEAD")}


@unittest.skipUnless(has_git(), "git is not installed")
class TestCheckBaseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.mkdtemp(prefix="devorchestra-baseline-")
        cls.addClassCleanup(remove_tree, cls.root)
        git(cls.root, "init", "-q")
        git(cls.root, "checkout", "-q", "-b", "main")
        write(cls.root, "a.txt", "base\n")
        cls.base = commit(cls.root, "base")
        git(cls.root, "tag", "v1.5.0")
        cls.intro = merge_branch(cls.root, "t1", {"b.txt": "bug\n", "old.txt": "moved\n"})
        cls.fix = merge_branch(cls.root, "t2", {"b.txt": "fixed\n"})
        # A merge inside a side branch: it is in v1.6.0, but not on its first-parent line.
        git(cls.root, "checkout", "-q", "-b", "side", "main")
        git(cls.root, "checkout", "-q", "-b", "sub", "side")
        write(cls.root, "s1.txt", "sub\n")
        commit(cls.root, "work on sub")
        git(cls.root, "checkout", "-q", "side")
        write(cls.root, "s2.txt", "side\n")
        commit(cls.root, "work on side")
        git(cls.root, "merge", "-q", "--no-ff", "-m", "merge sub", "sub")
        cls.inner = git(cls.root, "rev-parse", "HEAD")
        git(cls.root, "checkout", "-q", "main")
        git(cls.root, "merge", "-q", "--no-ff", "-m", "merge side", "side")
        git(cls.root, "tag", "v1.6.0")
        cls.late = merge_branch(cls.root, "t3", {"c.txt": "later\n"})

    def row(self, **changes: Optional[str]) -> Dict[str, Optional[str]]:
        row: Dict[str, Optional[str]] = {
            "id": "r1",
            "method": "blame",
            "evidence_sha": self.intro["commit"],
            "evidence_subject": "work on t1",
            "introduced_by": "#1",
            "introducing_merge": self.intro["merge"],
            "fix_pr": "#2",
            "fix_merge": self.fix["merge"],
            "location": "b.txt:1",
            "followed_from": "",
        }
        row.update(changes)
        return row

    def found(self, **changes: Optional[str]) -> List[str]:
        return check_baseline.problems([self.row(**changes)], self.root)

    def assertProblem(self, text: str, **changes: Optional[str]) -> None:
        found = self.found(**changes)
        self.assertTrue(any(text in line for line in found), (text, found))

    def test_a_blame_row_that_holds(self):
        self.assertEqual(self.found(), [])

    def test_a_log_row_that_holds(self):
        self.assertEqual(self.found(method="log -L", location="gone.txt:1", followed_from="old.txt"), [])

    def test_a_sha_that_is_not_a_commit(self):
        self.assertProblem("not a commit here: evidence_sha", evidence_sha="0" * 40)

    def test_a_missing_value_is_a_problem_not_a_traceback(self):
        self.assertProblem("no value for: introducing_merge", introducing_merge=None)

    def test_evidence_outside_the_introducing_merge(self):
        self.assertProblem("not in the introducing merge", evidence_sha=self.fix["commit"])

    def test_evidence_that_came_before_the_introducing_merge(self):
        self.assertProblem("introducing merge's first parent", evidence_sha=self.base)
        self.assertProblem("already in v1.5.0", evidence_sha=self.base)

    def test_an_introducing_merge_already_in_the_previous_release(self):
        self.assertProblem("introducing merge is already in v1.5.0", introducing_merge=self.base)

    def test_an_introducing_merge_not_in_the_release(self):
        self.assertProblem("introducing merge is not in v1.6.0", introducing_merge=self.late["merge"])

    def test_a_fix_merge_not_in_the_release(self):
        self.assertProblem("fix merge is not in v1.6.0", fix_merge=self.late["merge"])

    def test_a_fix_that_comes_before_the_introduction(self):
        self.assertProblem(
            "does not come after", introducing_merge=self.fix["merge"], fix_merge=self.intro["merge"]
        )

    def test_a_merge_that_is_an_ordinary_commit(self):
        self.assertProblem("introducing merge is not a merge commit", introducing_merge=self.intro["commit"])
        self.assertProblem("fix merge is not a merge commit", fix_merge=self.fix["commit"])

    def test_a_merge_off_the_release_first_parent_line(self):
        self.assertProblem("fix merge is not on v1.6.0's first-parent line", fix_merge=self.inner)
        self.assertProblem(
            "introducing merge is not on v1.6.0's first-parent line", introducing_merge=self.inner
        )

    def test_a_stored_subject_that_is_not_gits(self):
        self.assertProblem("evidence_subject is not the subject", evidence_subject="another subject")

    def test_blame_that_names_another_commit(self):
        self.assertProblem("blame of a.txt:1", location="a.txt:1")

    def test_a_location_that_is_not_a_path_and_line(self):
        self.assertProblem("blame of nowhere", location="nowhere")

    def test_a_log_row_whose_file_the_evidence_did_not_change(self):
        self.assertProblem("did not change followed_from", method="log -L", followed_from="a.txt")
        self.assertProblem("did not change followed_from", method="log -L", followed_from="")

    def test_an_unknown_method(self):
        self.assertProblem("is not blame or log -L", method="guess")

    def evidence_file(self, rows: List[Dict[str, Optional[str]]]) -> str:
        path = os.path.join(self.root, "evidence-%d.tsv" % len(os.listdir(self.root)))
        with open(path, "w", encoding="utf-8", newline="") as handle:
            writer: Any = csv.DictWriter(handle, COLUMNS, delimiter="\t", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
        return path

    def run_main(self, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = check_baseline.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_main_exits_0_when_every_row_holds(self):
        path = self.evidence_file([self.row()])
        code, out, _ = self.run_main("--evidence", path, "--root", self.root)
        self.assertEqual(code, 0, out)
        self.assertIn("1 rows hold", out)

    def test_main_exits_1_and_names_the_row(self):
        path = self.evidence_file([self.row(id="bad-1", location="a.txt:1")])
        code, out, _ = self.run_main("--evidence", path, "--root", self.root)
        self.assertEqual(code, 1)
        self.assertIn("bad-1: blame of a.txt:1", out)

    def test_a_short_row_is_a_problem_not_a_traceback(self):
        path = os.path.join(self.root, "short.tsv")
        write(self.root, "short.tsv", "\t".join(COLUMNS) + "\nshort-1\tblame\t%s\n" % self.intro["commit"])
        code, out, _ = self.run_main("--evidence", path, "--root", self.root)
        self.assertEqual(code, 1)
        self.assertIn("short-1: no value for", out)

    def test_main_exits_2_for_an_unreadable_file(self):
        missing = os.path.join(self.root, "no-such.tsv")
        code, _, err = self.run_main("--evidence", missing, "--root", self.root)
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)

    def test_main_exits_2_without_the_tags(self):
        bare = tempfile.mkdtemp(prefix="devorchestra-baseline-bare-")
        self.addCleanup(remove_tree, bare)
        git(bare, "init", "-q")
        write(bare, "a.txt", "x\n")
        commit(bare, "only")
        path = self.evidence_file([self.row()])
        code, _, err = self.run_main("--evidence", path, "--root", bare)
        self.assertEqual(code, 2)
        self.assertIn("tag v1.6.0 is not here", err)


if __name__ == "__main__":
    unittest.main()
