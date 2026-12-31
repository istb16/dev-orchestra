"""``review_tests``: a test result tied to the tree it ran on, and a round to the tests on its tree.

Ported from 1.6.0 with ``review_tests`` (T2 PR 1): the module's own classes.
``TestReviewedTree`` stays where it moved (``test_incremental_rounds.py``),
and ``TestStartBeforeTests``, which drives the 1.x CLI, comes back retargeted
to 2.0's ``review`` with the code stages (PR 2).
"""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any, ClassVar, Dict, List
from unittest import mock

from orchestra import review_tests
from orchestra import workspace as ws


class TestRoundVerdictWithoutATree(unittest.TestCase):
    def test_a_snapshot_without_a_tree_holds_nothing_back(self):
        verdict = review_tests.round_verdict(None, {})  # type: ignore[arg-type]
        self.assertEqual(verdict["state"], review_tests.UNCHECKED)
        self.assertEqual(review_tests.refusal(verdict, "accept"), "")
        self.assertEqual(review_tests.next_step(verdict), "")

    def test_an_empty_tree_is_held_back(self):
        snapshot = {"tested_tree": "", "taken_at": "x"}
        verdict = review_tests.round_verdict(None, snapshot)  # type: ignore[arg-type]
        self.assertEqual(verdict["state"], review_tests.CHANGED)
        self.assertIn("git could not record the reviewed tree", verdict["detail"])
        self.assertTrue(review_tests.refusal(verdict, "accept"))
        self.assertTrue(review_tests.needs_new_round(verdict))

    def test_an_unreadable_snapshot_block_is_held_back(self):
        verdict = review_tests.report_verdict(None, {"snapshot": "garbage"})  # type: ignore[arg-type]
        self.assertEqual((verdict or {}).get("state"), review_tests.CHANGED)

    def test_a_report_without_a_snapshot_block_is_unchecked(self):
        verdict = review_tests.report_verdict(None, {"findings": []})  # type: ignore[arg-type]
        self.assertEqual((verdict or {}).get("state"), review_tests.UNCHECKED)


class TestTheRemovedSetting(unittest.TestCase):
    def test_nothing_but_the_table_of_removed_keys_names_it(self):
        """A message naming ``review.start_before_tests`` would point at a key that is ignored."""
        naming = []
        for folder, _dirs, files in os.walk(os.path.dirname(review_tests.__file__)):
            for name in files:
                if name.endswith(".py"):
                    with open(os.path.join(folder, name), encoding="utf-8") as handle:
                        if "start_before_tests" in handle.read():
                            naming.append(name)
        self.assertEqual(naming, ["config_keys.py"])


class TestRereview(unittest.TestCase):
    def test_each_combination(self):
        thrown = {"state": review_tests.FAILED, "detail": "x"}
        kept = {"state": review_tests.USABLE, "detail": "x"}
        cases = [
            # verdict, budget left, recheck on, expected
            (thrown, True, True, (True, "whole")),
            (thrown, True, False, (True, "fix")),
            (thrown, False, True, (False, "fix")),
            (thrown, False, False, (False, "fix")),
            (kept, True, True, (False, "fix")),
            (kept, True, False, (False, "fix")),
            (kept, False, True, (False, "fix")),
            (None, True, True, (False, "fix")),
        ]
        for verdict, budget_left, recheck, expected in cases:
            with self.subTest(verdict=verdict, budget_left=budget_left, recheck=recheck):
                self.assertEqual(review_tests.rereview(verdict, budget_left, "fix", recheck), expected)

    def test_a_next_review_of_none_stays_none_with_the_recheck_off(self):
        changed = {"state": review_tests.CHANGED, "detail": "x"}
        self.assertEqual(review_tests.rereview(changed, True, None, False), (True, None))
        self.assertEqual(review_tests.rereview(changed, True, None, True), (True, "whole"))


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
        self.assertEqual(args[:5], ["diff-tree", "-r", "--no-renames", "--name-only", "-z"])
        self.assertEqual(args[5:], ["--end-of-options", "a" * 40, "b" * 40])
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


TAKEN = "2026-01-01T00:00:04Z"


class TestLastOn(unittest.TestCase):
    def test_only_results_since_the_snapshot_and_the_newest_before_are_diffed(self):
        events = [
            {"stage": "test", "status": "ok", "tree": "old1", "at": "2026-01-01T00:00:01Z"},
            {"stage": "test", "status": "ok", "tree": "old2", "at": "2026-01-01T00:00:02Z"},
            {"stage": "test", "status": "ok", "tree": "new1", "at": "2026-01-01T00:00:05Z"},
        ]
        with mock.patch.object(review_tests, "same_tree", return_value=False) as same:
            found = review_tests._last_on(None, events, "reviewed", TAKEN)  # type: ignore[arg-type]
        self.assertIsNone(found)
        self.assertEqual([call.args[2] for call in same.call_args_list], ["new1", "old2"])

    def test_an_exact_match_asks_no_git(self):
        events = [{"stage": "test", "status": "failed", "tree": "reviewed", "at": "2026-01-01T00:00:01Z"}]
        with mock.patch.object(review_tests, "same_tree") as same:
            found = review_tests._last_on(None, events, "reviewed", TAKEN)  # type: ignore[arg-type]
        self.assertIs(found, events[0])
        same.assert_not_called()

    def test_an_older_exact_pass_does_not_outrank_a_newer_failure_on_the_same_tree(self):
        events = [
            {"stage": "test", "status": "ok", "tree": "reviewed", "at": "2026-01-01T00:00:01Z"},
            {"stage": "test", "status": "failed", "tree": "artifacts", "at": "2026-01-01T00:00:02Z"},
        ]
        workspace = mock.Mock()
        workspace.read_state.return_value = {"events": events}
        snapshot = {"tested_tree": "reviewed", "taken_at": TAKEN}
        with mock.patch.object(review_tests, "same_tree", return_value=True):
            verdict = review_tests.round_verdict(workspace, snapshot)
        self.assertEqual(verdict["state"], review_tests.FAILED)

    def test_an_exact_match_older_than_the_window_is_not_returned(self):
        events = [
            {"stage": "test", "status": "ok", "tree": "reviewed", "at": "2026-01-01T00:00:01Z"},
            {"stage": "test", "status": "ok", "tree": "other", "at": "2026-01-01T00:00:02Z"},
        ]
        with mock.patch.object(review_tests, "same_tree", return_value=False):
            found = review_tests._last_on(None, events, "reviewed", TAKEN)  # type: ignore[arg-type]
        self.assertIsNone(found)


class TestTestedStatus(unittest.TestCase):
    EVENTS: ClassVar[List[Dict[str, Any]]] = [
        {"stage": "test", "status": "failed", "tree": "reviewed", "at": "2026-01-01T00:00:01Z"},
        {"stage": "test", "status": "ok", "tree": "other", "at": "2026-01-01T00:00:05Z"},
    ]

    def status(self, since):
        workspace = mock.Mock()
        workspace.read_state.return_value = {"events": self.EVENTS}
        with mock.patch.object(review_tests, "same_tree", return_value=False):
            return review_tests.tested_status(workspace, "reviewed", since)

    def test_since_widens_the_window_to_every_result_after_it(self):
        self.assertEqual(self.status("2026-01-01T00:00:00Z"), "failed")

    def test_without_since_only_the_newest_result_is_looked_at(self):
        self.assertEqual(self.status(""), "")

    def test_a_result_before_the_newest_one_before_since_is_not_looked_at(self):
        self.assertEqual(self.status("2026-01-01T00:00:09Z"), "")


if __name__ == "__main__":
    unittest.main()
