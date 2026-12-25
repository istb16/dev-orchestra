"""``containment``: whether an accepted change is in a commit, or was brought onto main (T7)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from typing import Any, Dict, Optional
from unittest import mock

from helpers import ensure_git_template, has_git, remove_tree

from orchestra import containment, metrics
from orchestra import workspace as ws


def has_merge_tree() -> bool:
    """Whether the installed git has ``merge-tree --write-tree`` (2.38)."""
    if not has_git():
        return False
    out = subprocess.run(["git", "version"], capture_output=True, text=True).stdout
    found = re.search(r"(\d+)\.(\d+)", out)
    return found is not None and (int(found[1]), int(found[2])) >= (2, 38)


def text(**edits: str) -> str:
    """Sixteen lines; ``l7="x"`` makes the seventh ``x``."""
    lines = [edits.get("l%d" % number, "line %d" % number) for number in range(1, 17)]
    return "\n".join(lines) + "\n"


#: What the accepted change made of the shared file: two edits, apart from each other.
TASK = {"l2": "task", "l7": "task too"}
PATHS = ["new.txt", "shared.txt"]


def old_git(args: Any, *rest: Any, **named: Any) -> Any:
    """``ws.git`` of a git that has no ``merge-tree --write-tree``."""
    return (129, "", "usage: git merge-tree") if args[0] == "merge-tree" else _GIT(args, *rest, **named)


_GIT = ws.git


@unittest.skipUnless(has_git(), "needs git")
class TestContainment(unittest.TestCase):
    """One repository; a test only adds commits to it."""

    tmp: str
    root: str
    base: str
    #: The accepted change, as a commit and as a tree.
    task: str
    tree: str
    #: Another task, which edited the same file elsewhere, and main once both are in.
    other: str
    both: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="devorchestra-test-")
        cls.addClassCleanup(remove_tree, cls.tmp)
        cls.root = os.path.join(cls.tmp, "project")
        shutil.copytree(
            os.path.join(ensure_git_template(), ".git"),
            os.path.join(cls.root, ".git"),
            ignore=shutil.ignore_patterns("hooks"),
        )
        cls.base = cls.commit(None, {"shared.txt": text(), "apart.txt": "apart\n"})
        cls.task = cls.commit(cls.base, {"shared.txt": text(**TASK), "new.txt": "new\n"})
        cls.tree = cls.git("rev-parse", cls.task + "^{tree}")
        cls.other = cls.commit(cls.base, {"shared.txt": text(l11="other")})
        cls.both = cls.commit(cls.other, {"shared.txt": text(l11="other", **TASK), "new.txt": "new\n"})

    @classmethod
    def git(cls, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=cls.root, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    @classmethod
    def commit(cls, parent: Optional[str], files: Dict[str, Optional[str]]) -> str:
        """A commit on ``parent`` with ``files`` written over its tree; None removes one."""
        if parent is not None:
            cls.git("checkout", "-q", "--detach", parent)
        for name, content in files.items():
            path = os.path.join(cls.root, *name.split("/"))
            if content is None:
                os.remove(path)
            else:
                ws.write_text(path, content)
        cls.git("add", "-A")
        cls.git("commit", "-qm", "change")
        return cls.git("rev-parse", "HEAD")

    def missing(self, head: str) -> Any:
        return containment.missing_in(self.root, self.base, self.tree, head)

    def carried(self, main: str) -> Any:
        return containment.carried_by(self.root, self.base, self.tree, main, PATHS)

    def dropped(self) -> str:
        """Main after a conflict on one of the task's lines was resolved by dropping the task's."""
        clash = self.commit(self.base, {"shared.txt": text(l2="theirs")})
        merged = self.commit(clash, {"shared.txt": text(l2="theirs", l7="task too"), "new.txt": "new\n"})
        tree = self.git("rev-parse", merged + "^{tree}")
        return self.git("commit-tree", tree, "-p", clash, "-p", self.task, "-m", "merge")

    def test_the_exact_content_needs_no_merge(self):
        moved_on = self.commit(self.task, {"apart.txt": "moved on\n"})
        with mock.patch.object(containment, "_merged_tree") as merged:
            self.assertEqual(self.missing(self.task), [])
            self.assertEqual(self.missing(moved_on), [])
        merged.assert_not_called()

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_a_parallel_edit_of_one_file_is_found_by_carried_by(self):
        self.assertEqual(self.missing(self.both), [])
        self.assertEqual(self.carried(self.both), (self.both, 0))
        self.assertEqual(self.carried(self.other), (None, 0))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_a_conflict_resolved_by_dropping_the_change_is_not_contained(self):
        main = self.dropped()
        with mock.patch.object(containment, "_merged_tree", wraps=containment._merged_tree) as merged:
            self.assertEqual(self.missing(main), ["shared.txt"])
            self.assertEqual(merged.call_count, 1)
            self.assertEqual(self.carried(main), (None, 0))
            self.assertEqual(merged.call_count, 3, "both commits of main were tried")

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_conflicting_merge_tree_is_not_contained(self):
        clash = self.commit(self.base, {"shared.txt": text(l2="theirs")})
        self.assertEqual(self.missing(clash), PATHS)
        self.assertEqual(self.carried(clash), (None, 0))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_half_present_change_in_edited_file_is_refused(self):
        half = self.commit(self.other, {"shared.txt": text(l2="task", l11="other"), "new.txt": "new\n"})
        self.assertEqual(self.missing(half), ["shared.txt"])
        self.assertEqual(self.carried(half), (None, 0))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_what_was_merged_and_reverted_is_missing_though_it_was_carried(self):
        reverted = self.commit(self.both, {"shared.txt": text(l11="other"), "new.txt": None})
        self.assertEqual(self.missing(reverted), PATHS)
        self.assertEqual(self.carried(reverted), (self.both, 0))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_a_search_that_was_cut_says_so(self):
        later = self.commit(self.both, {"shared.txt": text(l11="other", l15="later", **TASK)})
        with mock.patch.object(metrics, "CARRIER_LIMIT", 1):
            self.assertEqual(self.carried(later), (later, 1))
        self.assertEqual(self.carried(later), (self.both, 0))

    def test_a_search_that_was_cut_and_found_nothing_says_so(self):
        later = self.commit(self.other, {"shared.txt": text(l11="other", l15="later")})
        with mock.patch.object(metrics, "CARRIER_LIMIT", 1):
            self.assertEqual(self.carried(later), (None, 1))
        self.assertEqual(self.carried(later), (None, 0))

    def test_old_git_falls_back_to_carrier(self):
        """Without ``merge-tree --write-tree`` only the exact content counts."""
        with mock.patch.object(ws, "git", side_effect=old_git):
            self.assertEqual(self.missing(self.task), [])
            self.assertEqual(self.missing(self.both), ["shared.txt"])
            self.assertEqual(self.carried(self.both), (None, 0))

    def test_what_git_cannot_read_is_never_contained(self):
        gone = "0" * 40
        self.assertIsNone(containment.missing_in(self.root, self.base, gone, self.both))
        self.assertIsNone(containment.missing_in(self.root, gone, self.tree, self.both))
        self.assertIsNone(containment.missing_in(self.root, "", self.tree, self.both))
        self.assertIsNone(containment.missing_in(self.root, self.base, self.tree, ""))
        self.assertIsNone(containment.missing_in(self.root, self.base, "--output=x", self.both))
        self.assertEqual(containment.carried_by(self.root, "--all", self.tree, self.both, PATHS), (None, 0))

    def test_the_accepting_workflows_own_records_are_left_out(self):
        recorded = self.commit(self.task, {".ai/workflows/w/state.json": "{}\n"})
        tree = self.git("rev-parse", recorded + "^{tree}")
        found = containment.missing_in(self.root, self.base, tree, self.task, ".ai/workflows/w")
        self.assertEqual(found, [])
        found = containment.missing_in(self.root, self.base, tree, self.task)
        self.assertEqual(found, [".ai/workflows/w/state.json"])

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_no_merge_driver_of_the_configuration_runs(self):
        """One that leaves our side as it is would otherwise hide the change."""
        attributes = os.path.join(self.root, ".git", "info", "attributes")
        ws.write_text(attributes, "shared.txt merge=mine\n")
        self.addCleanup(os.remove, attributes)
        self.git("config", "merge.mine.driver", "touch driver-ran")
        self.addCleanup(self.git, "config", "--unset", "merge.mine.driver")
        self.assertEqual(self.missing(self.other), PATHS)
        self.assertFalse(os.path.exists(os.path.join(self.root, "driver-ran")))

    def test_no_ref_index_or_working_tree_moves(self):
        def state() -> Any:
            with open(os.path.join(self.root, ".git", "index"), "rb") as handle:
                index = handle.read()
            return self.git("for-each-ref"), self.git("rev-parse", "HEAD"), index, self.git("status", "-s")

        self.git("status")  # refreshes the index, which the compare below then finds as it is
        before = state()
        self.missing(self.both)
        self.carried(self.both)
        self.assertEqual(state(), before)


if __name__ == "__main__":
    unittest.main()
