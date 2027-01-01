"""``review_tests``: a test result tied to the tree it ran on, and a round to the tests on its tree."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from orchestra import review_tests
from orchestra import workspace as ws


class TestSameTree(unittest.TestCase):
    def setUp(self):
        self.workspace = mock.Mock(root="repo", dir=os.path.join("repo", ".ai"))
        self.workspace.relative.return_value = ".ai"

    def same(self, out, code=0):
        with mock.patch.object(ws, "git_bytes", return_value=(code, out.encode(), b"")) as git:
            result = review_tests.same_tree(self.workspace, "a" * 40, "b" * 40)
        git.assert_called_once()
        return result

    def test_git_failing_is_not_the_same_tree(self):
        self.assertFalse(self.same("", code=1))

    def test_workspace_and_config_changes_are_the_same_tree(self):
        self.assertTrue(self.same(".ai/state.json\0.ai/old.json\0.dev-orchestra.yaml\0"))

    def test_an_added_file_is_not(self):
        self.assertFalse(self.same("test-results.xml\0"))

    def test_an_ordinary_change_is_not(self):
        self.assertFalse(self.same(".ai/state.json\0app.py\0"))

    def test_identical_trees_ask_no_git(self):
        with mock.patch.object(ws, "git_bytes") as git:
            self.assertTrue(review_tests.same_tree(self.workspace, "a" * 40, "a" * 40))
        git.assert_not_called()

    def test_a_non_utf8_path_outside_the_workspace_is_not(self):
        with mock.patch.object(ws, "git_bytes", return_value=(0, b".ai/state.json\0caf\xe9.py\0", b"")):
            self.assertFalse(review_tests.same_tree(self.workspace, "a" * 40, "b" * 40))

    def test_no_tree_records_nothing_when_git_cannot_write_one(self):
        with mock.patch.object(ws, "write_tree", return_value=""):
            self.assertEqual(review_tests.tree_detail("repo"), {})


class TestTreeDiffPaths(unittest.TestCase):
    """``tree_diff_paths``: the one tree diff the review gate and acceptance share."""

    def paths(self, out, code=0):
        with mock.patch.object(ws, "git_bytes", return_value=(code, out, b"")) as git:
            result = review_tests.tree_diff_paths("repo", "a" * 40, "b" * 40)
        git.assert_called_once()
        args = git.call_args[0][0]
        self.assertEqual(
            args[:6], ["diff-tree", "-r", "--no-renames", ws.ALL_SUBMODULES, "--name-only", "-z"]
        )
        self.assertEqual(args[6:], ["--end-of-options", "a" * 40, "b" * 40])
        return result

    def test_an_id_that_is_not_hex_asks_no_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "x")
            for a, b in (
                ("--output=" + target, "b" * 40),
                ("a" * 40, "--output=" + target),
                ("a" * 40 + "\n",) * 2,
            ):
                with self.subTest(a=a, b=b), mock.patch.object(ws, "git_bytes") as git:
                    self.assertIsNone(review_tests.tree_diff_paths(tmp, a, b))
                git.assert_not_called()
            self.assertFalse(os.path.exists(target))

    def test_paths_are_split_on_nul(self):
        self.assertEqual(self.paths(b"app.py\0dir/b c.py\0"), ["app.py", "dir/b c.py"])

    def test_a_non_utf8_path_survives_as_surrogates(self):
        found = self.paths(b"caf\xe9.py\0")
        assert found is not None
        self.assertEqual(found, ["caf\udce9.py"])
        # Back to the bytes on disk, unchanged.
        self.assertEqual(found[0].encode("utf-8", errors="surrogateescape"), b"caf\xe9.py")

    def test_empty_output_is_no_path(self):
        self.assertEqual(self.paths(b""), [])

    def test_git_failing_is_none_not_no_difference(self):
        self.assertIsNone(self.paths(b"", code=128))

    def test_equal_ids_ask_no_git(self):
        with mock.patch.object(ws, "git_bytes") as git:
            self.assertEqual(review_tests.tree_diff_paths("repo", "a" * 40, "a" * 40), [])
        git.assert_not_called()

    def test_split_artifacts_sets_the_workspace_and_config_apart(self):
        workspace = mock.Mock(root="repo", dir=os.path.join("repo", ".ai"))
        workspace.relative.return_value = ".ai"
        files, orchestrator = review_tests.split_artifacts(
            workspace, [".ai/state.json", "app.py", ".dev-orchestra.yaml", "caf\udce9.py"]
        )
        self.assertEqual(files, ["app.py", "caf\udce9.py"])
        self.assertEqual(orchestrator, [".ai/state.json", ".dev-orchestra.yaml"])


class TestTestedStatus(unittest.TestCase):
    """Only the newest result that says its tree is looked at."""

    def status(self, *results, same=False):
        events = [{"stage": "test", "status": status, "tree": tree} for status, tree in results]
        workspace = mock.Mock()
        workspace.read_state.return_value = {"events": events}
        with mock.patch.object(review_tests, "same_tree", return_value=same) as asked:
            return review_tests.tested_status(workspace, "reviewed"), asked.call_count

    def test_an_exact_match_asks_no_git(self):
        self.assertEqual(self.status(("ok", "other"), ("failed", "reviewed")), ("failed", 0))

    def test_an_older_match_does_not_stand_in_for_the_newest_result(self):
        self.assertEqual(self.status(("ok", "reviewed"), ("ok", "other")), ("", 1))
        self.assertEqual(self.status(("ok", "reviewed"), ("failed", "artifacts"), same=True), ("failed", 1))

    def test_a_result_without_its_tree_is_passed_over(self):
        self.assertEqual(self.status(("ok", "reviewed"), ("failed", "")), ("ok", 0))


if __name__ == "__main__":
    unittest.main()
