"""The reviewer scorecard in words: ``scorecard_render``, copied from 1.x's ``optimization_render``.

The three scorecard tests of 1.x's ``test_value_helpers.TestOptimizationReportFigures``
moved here unchanged in what they check (rule ``m`` in ``removed_from_main.txt``);
the module's other renderers stayed with 1.x. Beside them: the copied lines
stand on their own, a stage with nothing to read prints nothing, and the
notes under a stage follow from its figures.
"""

from __future__ import annotations

import unittest

import helpers  # noqa: F401  (puts scripts/ on sys.path)

from orchestra import scorecard as opt_report
from orchestra import scorecard_render as optimization_render


class TestOptimizationReportFigures(unittest.TestCase):
    """The renderers behind ``optimization report``, called with figures over 1,000."""

    def test_scorecard_spend(self):
        group = {"runs": 2, "measured_runs": 2, "billed_tokens": 12345, "priced_runs": 1, "cost_usd": 0.5}
        expected = "2 run(s), 12,345 billed, $0.50 over 1 of 2 run(s)"
        self.assertEqual(optimization_render._scorecard_spend(group, True), expected)
        unpriced = dict(group, priced_runs=0)
        expected = "2 run(s), 12,345 billed, no cost reported"
        self.assertEqual(optimization_render._scorecard_spend(unpriced, False), expected)

    def test_scorecard_per_accepted_priced_and_unpriced(self):
        priced = {"billed_per_accepted": 12345, "cost_per_accepted": 0.25}
        expected = "12,345 billed / $0.25 per accepted"
        self.assertEqual(optimization_render._scorecard_per_accepted(priced), expected)
        unpriced = {"billed_per_accepted": 12345, "cost_per_accepted": None}
        expected = "12,345 billed per accepted, $ -"
        self.assertEqual(optimization_render._scorecard_per_accepted(unpriced), expected)

    def test_scorecard_effort_line(self):
        scorecard = {
            "code": {"rounds_read": 1, "rounds_recorded": 1, "reviewers": {}, "panel": {}},
            "total": {"accepted": 3, "rounds_read": 1, "rounds_recorded": 1, "billed_tokens": 12345},
        }
        expected = "Review effort, code and design together: 3 accepted over 1 of 1 recorded round(s); "
        self.assertIn(expected + "12,345 billed,", optimization_render._scorecard_rows(scorecard))


class TestTheRowsOfAScorecard(unittest.TestCase):
    """The rows over a scorecard ``scorecard.reviewer_scorecard`` worked out."""

    def test_nothing_read_prints_nothing(self):
        """A table of zeroes would read as a panel that found nothing."""
        self.assertEqual(optimization_render._scorecard_rows(opt_report.reviewer_scorecard([])), [])

    def test_a_stage_with_a_report_is_headed_and_noted(self):
        sha = "d" * 64
        usage = {"cost_usd": 0.1}
        run = {"id": "correctness", "status": "ok", "snapshot": sha[:12], "model": "m", "usage": usage}
        event = {"stage": "review", "status": "ok", "iteration": 1, "round_id": "r", "reviewers": [run]}
        finding = {"id": "F1", "key": "k", "reported_by": ["correctness"], "triage": "accepted"}
        report = {"iteration": 1, "snapshot": {"sha256": sha, "round_id": "r"}, "findings": [finding]}
        card = opt_report.reviewer_scorecard([{"stage": "code", "events": [event], "rounds": [report]}])
        lines = optimization_render._scorecard_rows(card)
        head = "Reviewer scorecard, code review: 1 of 1 recorded round(s) had a report to read."
        self.assertIn(head, lines)
        self.assertTrue(any(line.startswith("  correctness") for line in lines))
        self.assertTrue(any("Cost totals are floors" in line for line in lines))
        self.assertFalse(any("design review" in line for line in lines if line.startswith("Reviewer")))


if __name__ == "__main__":
    unittest.main()
