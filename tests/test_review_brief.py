"""The brief view of a review: the report's head and one line per finding.

It reads the same consolidated.json the full report does, so these tests hand
it one directly instead of running a round. How `review show --brief` and
`review show <ids>` printed it stayed with the 1.x CLI (#461).
"""

from __future__ import annotations

import copy
import unittest

from orchestra import review as review_mod
from orchestra import review_consolidation

LONG_PROBLEM = "a" * 200

REPORT = {
    "generated_at": "2026-01-01T00:00:00Z",
    "iteration": 1,
    "snapshot": {"sha256": "abcdef0123456789"},
    "counts": {
        "reviewers_ok": 2,
        "reviewers_total": 2,
        "findings_total": 2,
        "duplicates_merged": 0,
        "duplicate_candidates": 1,
    },
    "reviewers": [
        {"id": "m1", "role": "general", "provider": "mock", "model": "", "status": "ok", "findings": 1},
        {"id": "m2", "role": "security", "provider": "mock", "model": "", "status": "ok", "findings": 1},
    ],
    "duplicate_candidates": [{"ids": ["F1", "F2"], "file": "app.py", "shared_code": ["count += 1"]}],
    "findings": [
        {
            "id": "F1",
            "severity": "high",
            "category": "correctness",
            "file": "app.py",
            "line": 10,
            "reported_by": ["m1"],
            "possible_duplicates": ["F2"],
            "triage": "needs-triage",
            "problem": "the counter is never reset\nso the second run starts where the first stopped",
            "impact": "wrong totals",
            "evidence": "count += 1",
            "recommended_fix": "reset it in start()",
        },
        {
            "id": "F2",
            "severity": "medium",
            "category": "security",
            "file": "app.py",
            "line": 12,
            "reported_by": ["m2"],
            "possible_duplicates": ["F1"],
            "triage": "accepted",
            "problem": LONG_PROBLEM,
            "impact": "a leak",
            "evidence": "log(count)",
            "recommended_fix": "drop the log line",
        },
    ],
    "pre_existing": [
        {
            "id": "P1",
            "severity": "low",
            "file": "old.py",
            "line": 1,
            "reported_by": ["m1"],
            "problem": "an old problem",
            "impact": "none new",
            "recommended_fix": "later",
        }
    ],
}

BRIEF_FINDING_KEYS = {
    "id",
    "severity",
    "category",
    "file",
    "line",
    "reported_by",
    "triage",
    "problem",
    "possible_duplicates",
}


class TestTheBrief(unittest.TestCase):
    def test_each_entry_keeps_the_brief_keys_and_one_line_of_problem(self):
        entries = review_mod.brief_findings(copy.deepcopy(REPORT))
        self.assertEqual([entry["id"] for entry in entries], ["F1", "F2"])
        for entry in entries:
            self.assertEqual(set(entry), BRIEF_FINDING_KEYS)
        self.assertEqual(entries[0]["problem"], "the counter is never reset...")
        self.assertEqual(len(entries[1]["problem"]), 140)

    def test_the_text_has_one_line_per_finding_and_no_fix(self):
        out = review_mod.render_brief(copy.deepcopy(REPORT))
        self.assertIn("F1  HIGH  app.py:10  [m1]  needs-triage  the counter is never reset...\n", out)
        self.assertIn("F2  MEDIUM  app.py:12  [m2]  accepted  %s...\n" % ("a" * 137), out)
        self.assertNotIn("reset it in start()", out)


class OneLineTest(unittest.TestCase):
    def test_cases(self):
        cases = [
            ("a" * 140, "a" * 140),
            ("a" * 141, "a" * 137 + "..."),
            ("short\nmore", "short..."),
            ("  short  \n", "short"),
            ("", ""),
            (None, ""),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(review_consolidation._one_line(text), expected)

    def test_brief_entries(self):
        data = {"findings": [{"id": "F1", "file": "a.py", "line": None, "reported_by": ["m1"]}]}
        self.assertEqual(review_mod.brief_findings(data)[0]["problem"], "")
        out = review_mod.render_brief(data)
        self.assertIn("F1  MEDIUM  a.py:n/a  [m1]  needs-triage  \n", out)
        data["findings"][0]["line"] = ""
        self.assertIn("a.py:n/a", review_mod.render_brief(data))

        out = review_mod.render_brief({"findings": []})
        self.assertTrue(out.endswith("## Findings\n\nNo findings were reported.\n"), out)
        self.assertNotIn("Full finding:", out)


if __name__ == "__main__":
    unittest.main()
