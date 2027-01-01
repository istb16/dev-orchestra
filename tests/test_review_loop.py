"""The code review loop's next step, with and without ``review.whole_change_recheck``.

Off, the decision is another round while blocking findings remain and the
budget lasts. On, a clean fix-only round is followed by one whole-change round
-- the spare one past the cap if need be -- and a clean whole-change round
finishes the review.
"""

from __future__ import annotations

import unittest
from itertools import product
from typing import Any, Dict, List

from orchestra import review_consolidation, review_loop

BLOCKING = ("critical", "high")


def finding(severity: str, triage: str = "accepted") -> Dict[str, Any]:
    return {"id": "F-%s-%s" % (severity, triage), "severity": severity, "triage": triage}


def report(scope: str, *findings: Dict[str, Any], **snapshot: Any) -> Dict[str, Any]:
    return {"iteration": 1, "snapshot": dict(snapshot, sha256="abc", scope=scope), "findings": list(findings)}


def decide(data: Dict[str, Any], iteration: int, max_iterations: int = 2, enabled: bool = True):
    return review_loop.decide(enabled, data, BLOCKING, iteration, max_iterations)


class TestAboveLowSeverities(unittest.TestCase):
    def test_medium_and_up(self):
        self.assertEqual(review_loop.above_low_severities(BLOCKING), ["critical", "high", "medium"])

    def test_a_blocking_low_stays_blocking(self):
        self.assertEqual(
            review_loop.above_low_severities(("critical", "low")), ["critical", "high", "medium", "low"]
        )


class TestOffParity(unittest.TestCase):
    """Off: another round while blocking findings remain and the budget lasts."""

    def test_the_grid(self):
        reports: List[Dict[str, Any]] = [
            {},
            report("whole"),
            report("fix", finding("low")),
            report("fix", finding("medium")),
            report("whole", finding("high")),
            report("fix", finding("critical", "rejected")),
            report("whole", finding("high", "needs-triage")),
        ]
        for data, iteration, max_iterations in product(reports, range(5), range(4)):
            with self.subTest(data=data, iteration=iteration, max_iterations=max_iterations):
                blocking = review_consolidation.unresolved_blocking(data, BLOCKING)
                decision = decide(data, iteration, max_iterations, enabled=False)
                self.assertEqual(decision.wanted, blocking)
                self.assertEqual(decision.budget_left, iteration < max_iterations)
                self.assertFalse(decision.recheck_next)
                self.assertFalse(decision.finish)

    def test_no_report_is_off_whatever_the_setting(self):
        self.assertEqual(decide({}, 0), decide({}, 0, enabled=False))


class TestFixCleanGoesWhole(unittest.TestCase):
    def test_only_low_or_nothing(self):
        for data in (
            report("fix"),
            report("fix", finding("low")),
            report("fix", finding("medium", "rejected"), finding("high", "duplicate")),
        ):
            for iteration in (1, 2):
                with self.subTest(data=data, iteration=iteration):
                    decision = decide(data, iteration)
                    self.assertTrue(decision.recheck_next)
                    self.assertFalse(decision.finish)

    def test_a_report_without_a_scope_is_fix_only(self):
        data = {"iteration": 1, "snapshot": {"sha256": "abc"}, "findings": []}
        self.assertTrue(decide(data, 1).recheck_next)

    def test_not_past_the_spare_round(self):
        decision = decide(report("fix"), 3)
        self.assertFalse(decision.recheck_next)


class TestWholeCleanFinishes(unittest.TestCase):
    def test_only_low_none_or_all_rejected(self):
        for data in (
            report("whole"),
            report("whole", finding("low")),
            report("whole", finding("critical", "rejected"), finding("medium", "duplicate")),
        ):
            for iteration in (1, 2, 3):
                with self.subTest(data=data, iteration=iteration):
                    decision = decide(data, iteration)
                    self.assertTrue(decision.finish)
                    self.assertFalse(decision.recheck_next)
                    self.assertEqual(decision.wanted, [])


class TestAboveLowLoops(unittest.TestCase):
    def test_a_medium_loops_on_the_fix(self):
        for scope in ("fix", "whole"):
            with self.subTest(scope=scope):
                decision = decide(report(scope, finding("medium")), 1)
                self.assertFalse(decision.recheck_next)
                self.assertFalse(decision.finish)
                self.assertEqual([f["severity"] for f in decision.wanted], ["medium"])

    def test_at_the_cap_no_budget_is_left(self):
        for scope in ("fix", "whole"):
            with self.subTest(scope=scope):
                decision = decide(report(scope, finding("medium")), 2)
                self.assertFalse(decision.budget_left)
                self.assertFalse(decision.finish)


class TestSpareRoundOnlyOnce(unittest.TestCase):
    def test_a_medium_in_the_recheck_round_leaves_no_budget(self):
        decision = decide(report("whole", finding("medium"), recheck=True), 3)
        # What makes ``final_fix`` pending: something wanted and no budget left.
        self.assertTrue(decision.wanted)
        self.assertFalse(decision.budget_left)


if __name__ == "__main__":
    unittest.main()
