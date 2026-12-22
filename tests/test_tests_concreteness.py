"""The tests rule (T5 PR 1): a tests finding must name a failing input and the wrong result, or it is low."""

from __future__ import annotations

import unittest
from typing import Any, Dict, Optional

from orchestra import fix_check, review_consolidation
from orchestra.review_common import REVIEW_PROMPT_TEMPLATE
from orchestra.review_parsing import parse_findings

CODE: Dict[str, Any] = {"sha256": "abc", "files": [], "scope": "whole", "strategy": "git diff HEAD"}
DESIGN: Dict[str, Any] = {"sha256": "abc", "files": ["plan.md"], "strategy": "plan"}


def block(
    failing: Optional[str] = None,
    wrong: Optional[str] = None,
    category: str = "tests",
    problem: str = "the empty list is not tested",
) -> str:
    """One high finding as a reviewer writes it; a field that is None is left out."""
    lines = ["## Finding", "- Severity: high", "- File: src/app.py", "- Line: 1", "- Category: %s" % category]
    if failing is not None:
        lines.append("- Failing input: %s" % failing)
    if wrong is not None:
        lines.append("- Wrong result: %s" % wrong)
    lines += ["- Problem: %s" % problem, "- Impact: a bug ships", "- Evidence: src/app.py:1"]
    return "\n".join([*lines, "- Recommended fix: add the case"]) + "\n"


def ruled(text: str, meta: Dict[str, Any] = CODE, seat: str = "mock-tests") -> Dict[str, Any]:
    """The one finding of a round's report made from ``text``."""
    data = review_consolidation.consolidation_from(meta, {}, [], parse_findings(text, seat))
    (finding,) = data["findings"]
    return finding


class Concreteness(unittest.TestCase):
    def assert_forced(self, finding: Dict[str, Any]) -> None:
        self.assertEqual(
            (finding["severity"], finding.get("severity_reported"), finding.get("forced")),
            ("low", "high", review_consolidation.TESTS_FORCED),
        )

    def assert_kept(self, finding: Dict[str, Any]) -> None:
        self.assertEqual((finding["severity"], finding.get("forced")), ("high", None))

    def test_a_vague_tests_finding_is_low(self):
        wrong = "it returns None"
        for name, text in (
            ("both missing", block()),
            ("no wrong result", block("f([])")),
            ("no failing input", block(wrong=wrong)),
            ("too short", block("0", wrong)),
            ("a placeholder", block("N/A", wrong)),
            ("the template's own words", block("<x>", wrong)),
            ("a placeholder result", block("f([])", "unknown")),
            ("the labels only in Problem", block(problem="Failing input: f([]), Wrong result: %s" % wrong)),
            ("category test", block(category="test")),
        ):
            with self.subTest(name=name):
                self.assert_forced(ruled(text))

    def test_a_concrete_tests_finding_keeps_its_severity(self):
        self.assert_kept(ruled(block("f()", "it returns None")))

    def test_the_rule_reads_the_category_not_the_seat(self):
        self.assert_kept(ruled(block(category="correctness"), seat="mock-tests"))
        self.assert_forced(ruled(block(), seat="mock-correctness"))

    def test_a_design_round_is_left_alone(self):
        """A plan has no code yet to give a wrong result."""
        self.assert_kept(ruled(block(), DESIGN))

    def test_both_fields_survive_a_merge(self):
        """Two reviewers on one problem: the merged finding and each kept report hold what was written."""
        text = block("f([])", "it returns None")
        findings = [*parse_findings(block(), "a-tests"), *parse_findings(text, "b-tests")]
        merged = review_consolidation.consolidate_findings(findings)
        self.assertEqual(len(merged), 1)
        reports = {report["reviewer"]: report for report in merged[0]["merged_reports"]}
        for kept in (merged[0], reports["b-tests"]):
            self.assertEqual((kept["failing_input"], kept["wrong_result"]), ("f([])", "it returns None"))
        self.assertNotIn("failing_input", reports["a-tests"])

    def test_the_code_template_asks_for_both(self):
        for line in ("- Failing input: <", "- Wrong result: <", "With Category: tests, both of these too"):
            with self.subTest(line=line):
                self.assertIn(line, REVIEW_PROMPT_TEMPLATE)

    def test_a_new_problem_of_a_fix_check_is_ruled_too(self):
        found = fix_check.parse("- F1: fixed -- done\n\n## New problems\n" + block(), ["F1"])
        self.assertEqual(found.problem, "")
        (finding,) = found.new_findings
        self.assert_forced(finding)
        concrete = "- F1: fixed -- done\n\n## New problems\n" + block("f()", "it returns None")
        (finding,) = fix_check.parse(concrete, ["F1"]).new_findings
        self.assert_kept(finding)


if __name__ == "__main__":
    unittest.main()
