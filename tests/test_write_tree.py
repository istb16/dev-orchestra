"""``workspace.write_tree``: the index it starts from, and why it gives no tree (#443).

The throwaway index starts as a copy of the repository's own, so ``git add``
reads only the files whose stat data changed. The tree has to be the one an
empty index reset to ``HEAD`` gives, which is how every tree was written
before; each case here compares the two.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from unittest import mock

from helpers import IsolatedCase, has_git

from orchestra import workspace as ws


def tree_from_empty_index(root: str, excludes=()) -> str:
    """The tree as ``write_tree`` wrote it before #443: an index with no stat data."""
    handle, index = tempfile.mkstemp(prefix="test-index-")
    os.close(handle)
    os.unlink(index)
    env = {**os.environ, "GIT_INDEX_FILE": index}
    try:

        def git(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True)

        if git("read-tree", "HEAD").returncode != 0:
            git("read-tree", "--empty")
        git("add", "-A", "--", ".", *[":(exclude)%s" % path for path in excludes])
        return git("write-tree").stdout.strip()
    finally:
        if os.path.exists(index):
            os.unlink(index)


@unittest.skipUnless(has_git(), "git is required to write trees")
class TestWriteTree(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write(".gitignore", "ignored/\n*.log\n")
        for i in range(4):
            self.write("a/f%d.txt" % i, "x%d\n" % i)
        self.write("b/keep.txt", "k\n")
        self.commit_all("init")

    def index_path(self) -> str:
        return os.path.join(self.project, ".git", "index")

    def seeded(self):
        """Patch ``_seed_index`` to record what it returned."""
        returned = []
        original = ws._seed_index

        def recording(*args, **kwargs):
            returned.append(original(*args, **kwargs))
            return returned[-1]

        return mock.patch.object(ws, "_seed_index", recording), returned

    def assert_same_tree(self, excludes=()):
        written = ws.write_tree_or_error(self.project, list(excludes))
        self.assertEqual(written.error, "")
        self.assertRegex(written.tree, r"^[0-9a-f]{40}$")
        self.assertEqual(written.tree, tree_from_empty_index(self.project, excludes))
        return written.tree

    def test_it_starts_from_a_copy_of_the_repository_index(self):
        patch, returned = self.seeded()
        with patch:
            self.assert_same_tree()
        self.assertEqual(returned, [[]])

    def test_what_is_staged_makes_no_difference_to_the_tree(self):
        self.write("a/f0.txt", "unstaged edit\n")
        self.write("a/f1.txt", "staged\n")
        self.git("add", "a/f1.txt")
        self.write("a/f1.txt", "staged, then edited\n")
        os.unlink(os.path.join(self.project, "a", "f2.txt"))
        self.git("rm", "-q", "a/f3.txt")
        self.write("new/module.py", "x = 1\n")
        self.write("ignored/x.txt", "i\n")
        self.write("z.log", "l\n")
        self.write("c/added.txt", "a\n")
        self.git("add", "c/added.txt")
        os.unlink(os.path.join(self.project, "c", "added.txt"))
        self.write("d/intent.txt", "n\n")
        self.git("add", "-N", "d/intent.txt")
        self.write("forced.log", "f\n")
        self.git("add", "-f", "forced.log")
        self.git("rm", "-q", "--cached", "b/keep.txt")
        self.assert_same_tree()

    def test_the_user_index_is_left_as_it_was(self):
        self.write("a/f0.txt", "edit\n")
        self.git("add", "a/f0.txt")
        self.write("new.txt", "n\n")
        with open(self.index_path(), "rb") as handle:
            before = handle.read()
        self.assert_same_tree()
        with open(self.index_path(), "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_excludes_are_left_out(self):
        self.write("left_out/x.txt", "w\n")
        self.write("new.txt", "n\n")
        tree = self.assert_same_tree(["left_out", "ignored"])
        listed = self.git("ls-tree", "--name-only", tree).stdout.split()
        self.assertNotIn("left_out", listed)
        self.assertIn("new.txt", listed)

    def test_a_file_marked_skip_worktree_or_assume_unchanged_is_taken_as_it_is_on_disk(self):
        """The copied index keeps both bits; an empty index never had them."""
        self.git("update-index", "--skip-worktree", "a/f0.txt")
        self.write("a/f0.txt", "edited behind skip-worktree\n")
        self.git("update-index", "--assume-unchanged", "a/f1.txt")
        self.write("a/f1.txt", "edited behind assume-unchanged\n")
        tree = self.assert_same_tree()
        self.assertEqual(self.git("show", "%s:a/f0.txt" % tree).stdout, "edited behind skip-worktree\n")
        self.assertEqual(self.git("show", "%s:a/f1.txt" % tree).stdout, "edited behind assume-unchanged\n")

    def test_a_file_behind_skip_worktree_that_was_deleted_is_gone(self):
        self.git("update-index", "--skip-worktree", "a/f0.txt")
        os.unlink(os.path.join(self.project, "a", "f0.txt"))
        self.assert_same_tree()

    def listed(self, tree):
        return self.git("ls-tree", "-r", "--name-only", tree).stdout.split()

    def sparse(self):
        """A sparse checkout of ``b``, with a file outside it edited and one added."""
        if self.git("sparse-checkout", "set", "b").returncode != 0:
            self.skipTest("git sparse-checkout unavailable")
        self.assertFalse(os.path.exists(os.path.join(self.project, "a", "f1.txt")))
        self.write("a/f0.txt", "edited outside the cone\n")
        self.write("a/new.txt", "n\n")

    def assert_sparse_tree(self, tree):
        self.assertEqual(self.git("show", "%s:a/f0.txt" % tree).stdout, "edited outside the cone\n")
        self.assertIn("a/new.txt", self.listed(tree))
        # Left off the disk by the checkout, not deleted.
        self.assertIn("a/f1.txt", self.listed(tree))

    def test_what_is_outside_a_sparse_checkout_is_taken_as_it_is_on_disk(self):
        self.sparse()
        written = ws.write_tree_or_error(self.project)
        self.assertEqual(written.error, "")
        self.assert_sparse_tree(written.tree)

    def test_a_sparse_checkout_with_no_readable_index_is_refused(self):
        self.sparse()
        os.unlink(self.index_path())
        written = ws.write_tree_or_error(self.project)
        self.assertEqual(written, ws.WrittenTree("", "the index of this sparse checkout cannot be read"))

    def test_what_is_staged_outside_a_sparse_checkout_is_taken_from_the_index(self):
        """A soft reset leaves changes that only the index holds; git's own tree of it is the measure."""
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.write("a/f0.txt", "committed later\n")
        self.write("a/n.txt", "n\n")
        os.unlink(os.path.join(self.project, "a", "f1.txt"))
        self.commit_all("later")
        for option in ("--no-sparse-index", "--sparse-index"):
            with self.subTest(option=option):
                if self.git("sparse-checkout", "set", "--cone", option, "b").returncode != 0:
                    self.skipTest("git sparse-checkout unavailable")
                self.git("reset", "-q", "--soft", base)
                expected = self.git("write-tree").stdout.strip()
                self.assertEqual(ws.write_tree_or_error(self.project), ws.WrittenTree(expected, ""))
                self.git("reset", "-q", "--soft", "ORIG_HEAD")

    def test_a_sparse_checkout_on_a_branch_with_no_commit(self):
        self.sparse()
        self.git("checkout", "-q", "--orphan", "fresh")
        written = ws.write_tree_or_error(self.project)
        self.assertEqual(written.error, "")
        self.assert_sparse_tree(written.tree)

    def test_git_without_the_sparse_option_is_asked_again_without_it(self):
        self.write("new.txt", "n\n")
        original, asked = ws.git, []

        def old_git(args, *rest, **options):
            if args[0] == "add":
                asked.append(args[1])
                if "--sparse" in args:
                    return 129, "", "error: unknown option `sparse'"
            return original(args, *rest, **options)

        with mock.patch.object(ws, "git", old_git):
            self.assert_same_tree()
        self.assertEqual(asked, ["--sparse", "-A"])

    def test_an_ordinary_repository_costs_no_more_git(self):
        calls = []
        text, raw = ws.git, ws.git_bytes
        ws.write_tree(self.project)  # what is asked once per process
        with (
            mock.patch.object(ws, "git", lambda args, *a, **k: calls.append(args[0]) or text(args, *a, **k)),
            mock.patch.object(
                ws, "git_bytes", lambda args, *a, **k: calls.append(args[0]) or raw(args, *a, **k)
            ),
        ):
            ws.write_tree(self.project)
        self.assertEqual(calls, ["read-tree", "ls-files", "add", "write-tree"])

    def test_a_merge_in_conflict_gives_the_tree_of_the_files_on_disk(self):
        self.git("checkout", "-qb", "other")
        self.write("a/f0.txt", "theirs\n")
        self.commit_all("theirs")
        self.git("checkout", "-q", "-")
        self.write("a/f0.txt", "ours\n")
        self.commit_all("ours")
        subprocess.run(["git", "merge", "other"], cwd=self.project, capture_output=True)
        self.assert_same_tree()

    def test_a_missing_index_starts_from_an_empty_one(self):
        os.unlink(self.index_path())
        self.write("new.txt", "n\n")
        patch, returned = self.seeded()
        with patch:
            self.assert_same_tree()
        self.assertEqual(returned, [None])

    def test_an_index_git_cannot_read_starts_from_an_empty_one(self):
        with open(self.index_path(), "wb") as handle:
            handle.write(b"not an index")
        self.write("new.txt", "n\n")
        written = ws.write_tree_or_error(self.project)
        self.assertEqual(written.error, "")
        self.assertIn("new.txt", self.git("ls-tree", "--name-only", written.tree).stdout.split())

    def test_a_linked_worktree_is_written_from_its_own_index(self):
        worktree = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", worktree, "-b", "side")
        with open(os.path.join(worktree, "a", "f0.txt"), "w", encoding="utf-8") as handle:
            handle.write("in the worktree\n")
        written = ws.write_tree_or_error(worktree)
        self.assertEqual(written.tree, tree_from_empty_index(worktree))
        shown = self.git("show", "%s:a/f0.txt" % written.tree).stdout
        self.assertEqual(shown, "in the worktree\n")


@unittest.skipUnless(has_git(), "git is required to write trees")
class TestNoCommits(IsolatedCase):
    def test_a_repository_with_no_commits_gets_the_tree_of_its_files(self):
        self.init_git_repo()
        self.write("a.txt", "a\n")
        self.git("add", "a.txt")
        self.write("b.txt", "b\n")
        written = ws.write_tree_or_error(self.project)
        self.assertEqual(written.error, "")
        self.assertEqual(written.tree, tree_from_empty_index(self.project))


class TestWhyNoTree(unittest.TestCase):
    def test_a_timeout_says_how_long_git_had(self):
        err = "Command '['git', 'add', '-A', '--', '.']' timed out after 600 seconds"
        self.assertEqual(
            ws._git_failure("git add -A", err),
            "git add -A did not finish within %d seconds" % ws.TREE_TIMEOUT,
        )

    def test_a_git_error_gives_its_last_line(self):
        err = "warning: something\nfatal: Unable to create '.git/index.lock': File exists.\n"
        self.assertEqual(
            ws._git_failure("git add -A", err),
            "git add -A failed: fatal: Unable to create '.git/index.lock': File exists.",
        )

    def test_add_is_given_the_tree_timeout_and_its_failure_is_said(self):
        calls = []

        def fake_git(args, cwd, timeout=60, env=None):
            calls.append((args[0], timeout))
            if args[0] == "add":
                return 127, "", "Command 'git add' timed out after %d seconds" % timeout
            return 0, "", ""

        with mock.patch.object(ws, "_seed_index", return_value=[]), mock.patch.object(ws, "git", fake_git):
            written = ws.write_tree_or_error("repo")
        self.assertEqual(written, ws.WrittenTree("", "git add -A did not finish within 600 seconds"))
        self.assertIn(("add", ws.TREE_TIMEOUT), calls)


if __name__ == "__main__":
    unittest.main()
