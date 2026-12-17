"""``round_state``, the design half: the final-pass rules copied from 1.6.0's ``round_progress``."""

from __future__ import annotations

import unittest
from typing import Any, Dict

from helpers import IsolatedCase

from orchestra import review_loop, round_state
from orchestra import workspace as ws

BLOCKING = [{"id": "F1", "severity": "high", "triage": "accepted"}]


def review(invoked: bool = True):
    return {"stage": "design_review", "reviewers": [{"id": "r1", "invoked": invoked}]}


def architect(status: str = "ok", **extra):
    return dict({"stage": "architect", "status": status}, **extra)


class TestReviewedSomething(unittest.TestCase):
    def test_only_a_started_reviewer_counts(self):
        self.assertTrue(round_state.reviewed_something(review()))
        self.assertFalse(round_state.reviewed_something(review(invoked=False)))
        self.assertFalse(round_state.reviewed_something({"stage": "design_review", "reviewers": []}))
        self.assertFalse(round_state.reviewed_something({"stage": "design_review", "reviewers": "x"}))


class TestRanSinceLastRound(unittest.TestCase):
    def ran(self, events, **kwargs):
        return round_state._ran_since_last_round(events, "design_review", "architect", **kwargs)

    def test_a_revision_after_the_round(self):
        self.assertEqual(self.ran([review(), architect()]), (True, False))
        self.assertEqual(self.ran([architect(), review()]), (False, False))

    def test_a_round_that_reviewed_nothing_is_not_the_round(self):
        self.assertEqual(self.ran([review(), architect(), review(invoked=False)]), (True, False))

    def test_a_failed_or_silent_run_does_not_count(self):
        self.assertEqual(self.ran([review(), architect("failed")]), (False, False))
        self.assertEqual(self.ran([review(), architect(answered=False)]), (False, False))

    def test_counts_and_then_stages(self):
        events = [review(), architect(wrote_plan=False)]
        self.assertEqual(self.ran(events, counts=lambda e: e.get("wrote_plan", True)), (False, False))
        events = [review(), architect(), {"stage": "implementer"}]
        self.assertEqual(self.ran(events, then_stages=("implementer",)), (True, True))


class TestDesignFinalPass(unittest.TestCase):
    def state(self, **overrides):
        kwargs: Dict[str, Any] = {
            "iteration": 2,
            "max_iterations": 2,
            "of_current_plan": True,
            "ran_since": False,
            "architect_left": 1,
            "approved": False,
            "implemented": False,
            "accepted": True,
        }
        kwargs.update(overrides)
        blocking = kwargs.pop("blocking", BLOCKING)
        return round_state._design_final_pass(blocking, **kwargs)

    def test_each_state(self):
        rows = (
            ({"blocking": []}, None),
            ({"iteration": 1}, None),
            ({"approved": True}, "approved"),
            ({"implemented": True}, "implemented"),
            ({"of_current_plan": False}, "done"),
            ({"ran_since": True}, "done"),
            ({"of_current_plan": None}, "done"),
            ({"accepted": False}, "unaccepted"),
            ({"architect_left": 0}, "blocked"),
            ({}, "pending"),
        )
        for overrides, expected in rows:
            with self.subTest(overrides=overrides):
                found = self.state(**overrides)
                self.assertEqual(found["state"], expected)
                self.assertEqual(found["pending"], expected == "pending")

    def test_plan_changed_says_how_the_pass_was_done(self):
        self.assertIs(self.state(of_current_plan=False)["plan_changed"], True)
        self.assertIs(self.state(ran_since=True)["plan_changed"], False)
        self.assertIsNone(self.state(of_current_plan=None)["plan_changed"])

    def test_approved_as_recorded(self):
        self.assertTrue(
            round_state.approved_as_recorded({"matches_current_plan": True, "reviewed_since_approval": False})
        )
        for info in (
            {"matches_current_plan": True},
            {"matches_current_plan": False, "reviewed_since_approval": False},
        ):
            with self.subTest(info=info):
                self.assertFalse(round_state.approved_as_recorded(info))


class TestFromTheRecords(IsolatedCase):
    def test_design_final_pass_from_reads_the_run_log(self):
        workspace = self.cli_workspace()
        ws.write_text(workspace.plan_path, "# Plan\n")
        common: Dict[str, Any] = {
            "iteration": 2,
            "max_iterations": 2,
            "of_current_plan": True,
            "approval": {},
            "architect_left": 1,
            "accepted": True,
            "wrote_plan": lambda e: e.get("wrote_plan", True) is not False,
        }
        pending = round_state.design_final_pass_from(workspace, [review()], BLOCKING, **common)
        self.assertEqual(pending["state"], "pending")
        done = round_state.design_final_pass_from(workspace, [review(), architect()], BLOCKING, **common)
        self.assertEqual(done["state"], "done")
        unwritten = [review(), architect(wrote_plan=False)]
        self.assertEqual(
            round_state.design_final_pass_from(workspace, unwritten, BLOCKING, **common)["state"], "pending"
        )


def code_review(invoked: bool = True):
    return {"stage": "review", "reviewers": [{"id": "r1", "invoked": invoked}]}


def run(stage: str, status: str = "ok"):
    return {"stage": stage, "status": status}


class TestCodeFinalPass(unittest.TestCase):
    """The code half (T2 PR 2): ``_code_final_pass`` and ``code_final_pass_from``, as 1.6.0 had them."""

    def state(self, **overrides):
        kwargs: Dict[str, Any] = {
            "budget_left": False,
            "finish": False,
            "fixed_since": False,
            "retested_since": False,
            "fixer_left": 1,
            "accepted": True,
        }
        kwargs.update(overrides)
        wanted = kwargs.pop("wanted", BLOCKING)
        return round_state._code_final_pass(wanted, **kwargs)

    def test_each_state(self):
        rows = (
            ({"wanted": []}, None),
            ({"budget_left": True}, None),
            ({"fixed_since": True}, "retest"),
            ({"fixed_since": True, "retested_since": True}, "done"),
            ({"accepted": False}, "unaccepted"),
            ({"fixer_left": 0}, "blocked"),
            ({}, "pending"),
            # A clean whole-change finish owes the fix of what was accepted, and nothing else.
            ({"finish": True, "wanted": [], "budget_left": True}, "pending"),
            ({"finish": True, "accepted": False}, None),
        )
        for overrides, expected in rows:
            with self.subTest(overrides=overrides):
                found = self.state(**overrides)
                self.assertEqual(found["state"], expected)
                self.assertEqual(found["pending"], expected == "pending")

    def test_from_the_run_log(self):
        common: Dict[str, Any] = {"budget_left": False, "fixer_left": 1, "accepted": True}
        rows = (
            ([code_review()], "pending"),
            ([code_review(), run("review_fixer")], "retest"),
            ([code_review(), run("review_fixer"), run("re-test")], "done"),
            ([code_review(), run("review_fixer"), run("test")], "done"),
            # A round that reviewed nothing is not the round the fix answers.
            ([code_review(), run("review_fixer"), code_review(invoked=False)], "retest"),
            ([code_review(), run("review_fixer", "failed")], "pending"),
        )
        for events, expected in rows:
            with self.subTest(events=[e["stage"] for e in events]):
                found = round_state.code_final_pass_from(events, BLOCKING, **common)
                self.assertEqual(found["state"], expected)


class TestCodeLoop(IsolatedCase):
    """``code_loop_decision``, ``code_round_cap`` and ``recheck_next`` read the configuration's loop."""

    def loaded(self, **review: Any):
        from orchestra import config as config_mod

        data: Dict[str, Any] = {"version": 2, "review": dict({"max_iterations": 3}, **review)}
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")
        return config_mod.load(self.project, validate_result=False)

    def test_the_round_cap_is_the_configured_one(self):
        loaded = self.loaded()
        self.assertEqual(round_state.code_round_cap(loaded, {}), loaded.code_max_iterations())
        self.assertEqual(round_state.code_round_cap(loaded, "not a dict"), loaded.code_max_iterations())

    def test_the_loop_decision_is_review_loops_on_the_configured_settings(self):
        loaded = self.loaded()
        data = {"findings": [{"id": "F1", "severity": "high", "triage": "accepted"}]}
        for meta in ({}, {"scope": "full"}, "not a dict"):
            with self.subTest(meta=meta):
                expected = review_loop.decide(
                    loaded.whole_change_recheck(),
                    data,
                    meta if isinstance(meta, dict) else {},
                    loaded.blocking_severities(),
                    1,
                    3,
                )
                self.assertEqual(round_state.code_loop_decision(loaded, meta, data, 1, 3), expected)
        clean = round_state.code_loop_decision(loaded, {}, {"findings": []}, 1, 3)
        self.assertEqual(list(clean.wanted), [])

    def test_recheck_next_needs_a_report_of_the_same_lineage(self):
        loaded = self.loaded()
        workspace = self.cli_workspace()
        self.assertFalse(round_state.recheck_next(loaded, workspace, None, "lineage-a"))
        report = {"lineage": "lineage-b", "iteration": 1, "findings": []}
        ws.write_json(workspace.consolidated_json_path, report)
        self.assertFalse(round_state.recheck_next(loaded, workspace, None, "lineage-a"))


if __name__ == "__main__":
    unittest.main()
