"""The text every shared number, size, cost and config load produces.

Most of what is here pins output that was formatted in place at each call
site -- thousands separators, ``size unrecorded``, four-decimal dollars --
before it went through one helper, so that moving it there could change
nothing a reader sees. A figure under 1,000 has no separator to lose, so the
pins use figures over it.
"""

from __future__ import annotations

import os
import unittest
from typing import Any, Dict, List

from helpers import IsolatedCase

from orchestra import context as context_mod
from orchestra import review_consolidation, review_coverage, review_snapshot
from orchestra import workspace as ws


def candidate(chars: int, symbol: str = "add") -> Dict[str, Any]:
    """An adopted symbol as the surrounding context records it."""
    return {
        "path": "app.py",
        "symbol": symbol,
        "kind": "function",
        "relation": "enclosing",
        "start": 1,
        "end": 40,
        "chars": chars,
        "text": "def %s(a, b):\n    return a + b\n" % symbol,
    }


def trimmed(chars: int, reason: str = "budget") -> Dict[str, Any]:
    return dict(candidate(chars, "sub"), reason=reason)


# --------------------------------------------------------------------------- the helpers


class TestFormatHelpers(unittest.TestCase):
    def test_is_int(self):
        """A bool is an ``int`` to Python and not to a recorded figure; nothing is coerced."""
        for value in (True, False, 1.0, None, "1"):
            with self.subTest(value=value):
                self.assertFalse(ws.is_int(value))
        for value in (0, -1, 1234):
            with self.subTest(value=value):
                self.assertTrue(ws.is_int(value))

    def test_fmt_int(self):
        self.assertEqual(ws.fmt_int(0), "0")
        self.assertEqual(ws.fmt_int(1234), "1,234")
        self.assertEqual(ws.fmt_int(-1234), "-1,234")

    def test_fmt_int_coerces_nothing(self):
        """It raises where ``"{:,}".format`` raised, rather than guessing a number."""
        nothing: Any = None
        empty: Any = ""
        with self.assertRaises(TypeError):
            ws.fmt_int(nothing)
        with self.assertRaises(ValueError):
            ws.fmt_int(empty)

    def test_fmt_size(self):
        for unrecorded in (0, None, "", "1234", True):
            with self.subTest(chars=unrecorded):
                self.assertEqual(ws.fmt_size(unrecorded), "size unrecorded")
        self.assertEqual(ws.fmt_size(1234), "1,234")
        self.assertEqual(ws.fmt_size(-5), "-5")

    def test_fmt_usd(self):
        self.assertEqual(ws.fmt_usd(0.0123), "$0.0123")
        self.assertEqual(ws.fmt_usd(0.00004), "$0.0000")
        self.assertEqual(ws.fmt_usd(1234.5), "$1234.5000")


class TestReadSnapshotMeta(IsolatedCase):
    def test_a_missing_file_reads_as_empty(self):
        self.assertEqual(ws.Workspace(self.tmp).ensure().read_snapshot_meta(), {})

    def test_what_a_file_holds(self):
        """Empty or unreadable is ``{}``; anything else comes back as read, a list included."""
        workspace = ws.Workspace(self.tmp).ensure()
        os.makedirs(os.path.dirname(workspace.snapshot_meta_path), exist_ok=True)
        cases = (
            ("{not json", {}),
            ("null", {}),
            ("[]", {}),
            ("[1]", [1]),
            ('{"a": 1}', {"a": 1}),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                ws.write_text(workspace.snapshot_meta_path, text)
                self.assertEqual(workspace.read_snapshot_meta(), expected)


class TestSnapshotStamp(IsolatedCase):
    """The stamp every report is compared against, so its form decides what is stale."""

    def test_no_sha_is_unknown(self):
        for meta in ({}, {"sha256": ""}):
            with self.subTest(meta=meta):
                self.assertEqual(review_snapshot.snapshot_stamp(meta), "unknown")

    def test_the_first_twelve_characters_of_the_sha(self):
        sha = "0123456789ab" + "f" * 52
        self.assertEqual(review_snapshot.snapshot_stamp({"sha256": sha}), "0123456789ab")

    def test_the_current_stamp_reads_the_meta_on_disk(self):
        workspace = ws.Workspace(self.tmp).ensure()
        self.assertEqual(review_snapshot.current_snapshot_stamp(workspace), "unknown")
        ws.write_json(workspace.snapshot_meta_path, {"sha256": "a" * 64})
        self.assertEqual(review_snapshot.current_snapshot_stamp(workspace), "a" * 12)


class TestSurroundingRecordWalk(unittest.TestCase):
    """How a surrounding block is walked, and which entries of its lists are read."""

    def test_listed_keeps_only_mappings(self):
        self.assertEqual(review_consolidation.listed({"k": [1, {}, None, {"a": 1}]}, "k"), [{}, {"a": 1}])

    def test_listed_with_nothing_under_the_key(self):
        for record in ({}, {"k": None}, {"k": []}):
            with self.subTest(record=record):
                self.assertEqual(review_consolidation.listed(record, "k"), [])

    def test_a_block_split_by_reviewer_without_records(self):
        for block in ({"shared": False}, {"shared": False, "by_reviewer": None}):
            with self.subTest(block=block):
                self.assertEqual(review_consolidation.surrounding_records(block), [])

    def test_a_block_split_by_reviewer(self):
        block = {"shared": False, "by_reviewer": {"r1": {"mode": "enclosing"}, "r2": None}}
        expected = [("r1", {"mode": "enclosing"}), ("r2", None)]
        self.assertEqual(review_consolidation.surrounding_records(block), expected)

    def test_a_shared_block_is_its_own_record(self):
        for block in ({"shared": True}, {"mode": "enclosing"}):
            with self.subTest(block=block):
                self.assertEqual(review_consolidation.surrounding_records(block), [("", block)])


class TestCoverageAdvice(unittest.TestCase):
    """The size in ``review status``'s advice: 0 and missing read as unrecorded."""

    def advice(self, coverage: Dict[str, Any]) -> List[str]:
        unverified = {"round": "unverified", "change": "unverified", **coverage}
        return review_coverage.coverage_advice(unverified, {"snapshot_reviewers_partial": 1}, False, 400_000)

    def test_a_size_over_the_limit(self):
        expected = (
            "not a clean review: 1 reviewer(s) partial, the change body (500,000 chars) was handed "
            "over as a file. Re-running the same snapshot gives the same answer: split the "
            "change and review the parts, so each part fits inline (<= 400,000 chars), or raise "
            "review.context.inline_chars, then snapshot again."
        )
        self.assertEqual(self.advice({"change_chars": 500_000}), [expected])

    def test_a_size_under_a_raised_limit(self):
        expected = (
            "not a clean review: 1 reviewer(s) partial, the change body (130,412 chars) was handed "
            "over as a file under a lower review.context.inline_chars. The limit is 400,000 chars now, "
            "so this snapshot fits inline: run review run against it again."
        )
        self.assertEqual(self.advice({"change_chars": 130_412}), [expected])

    def test_zero_and_missing_sizes(self):
        expected = (
            "not a clean review: 1 reviewer(s) partial, the change body (size unrecorded chars) was handed "
            "over as a file. Re-running the same snapshot gives the same answer: split the "
            "change and review the parts, so each part fits inline (<= 400,000 chars), or raise "
            "review.context.inline_chars, then snapshot again."
        )
        for coverage in ({"change_chars": 0}, {}):
            with self.subTest(coverage=coverage):
                self.assertEqual(self.advice(coverage), [expected])


#: A carried mark with the round it started at, in every unclean state but
#: the round's own handover.
SINCE = "change unverified since round 2"


def unclean(state: str) -> Dict[str, Any]:
    """``{"coverage", "counts"}`` in one of ``coverage_state``'s four states."""
    coverage: Dict[str, Any] = {"change": "unverified", "unverified_since": 2}
    if state == "round_unverified":
        coverage.update(round="unverified", change_chars=130_412)
        return {"coverage": coverage, "counts": {"snapshot_reviewers_partial": 2}}
    if state == "no_reviewer":
        return {"coverage": dict(coverage, round="none"), "counts": {}}
    ok = 0 if state == "none_ok" else 1
    return {"coverage": dict(coverage, round="complete"), "counts": {"snapshot_reviewers_ok": ok}}


class TestEveryCoverageAdvice(unittest.TestCase):
    """``review status``'s advice, verbatim, for every state on both paths."""

    def advice(self, state: str, design: bool, limit: int = 100_000, spent: bool = False) -> List[str]:
        case = unclean(state)
        return review_coverage.coverage_advice(case["coverage"], case["counts"], spent, limit, design)

    def test_a_round_handed_over_as_a_file(self):
        expected = {
            (False, False): (
                "not a clean review: 2 reviewer(s) partial, the change body (130,412 chars) was handed "
                "over as a file. Re-running the same snapshot gives the same answer: split the change "
                "and review the parts, so each part fits inline (<= 100,000 chars), or raise "
                "review.context.inline_chars, then snapshot again."
            ),
            (True, False): (
                "not a clean review: 2 reviewer(s) partial, the plan (130,412 chars) was handed over as "
                "a file. Re-running the same plan gives the same answer: shorten .ai/plan.md to fit "
                "inline (<= 100,000 chars), or raise review.context.inline_chars, then run the design "
                "round again."
            ),
            (False, True): (
                "not a clean review: 2 reviewer(s) partial, the change body (130,412 chars) was handed "
                "over as a file under a lower review.context.inline_chars. The limit is 400,000 chars "
                "now, so this snapshot fits inline: run review run against it again."
            ),
            (True, True): (
                "not a clean review: 2 reviewer(s) partial, the plan (130,412 chars) was handed over as "
                "a file under a lower review.context.inline_chars. The limit is 400,000 chars now, so "
                "the plan fits inline: run the design round again."
            ),
        }
        for (design, raised), line in expected.items():
            with self.subTest(design=design, raised=raised):
                limit = 400_000 if raised else 100_000
                self.assertEqual(self.advice("round_unverified", design, limit), [line])

    def test_where_a_raised_limit_begins(self):
        raised = "was handed over as a file under a lower review.context.inline_chars"
        same = "Re-running the same snapshot gives the same answer"
        cases = (
            ("equal to the limit", 130_412, 130_412, raised),
            ("one over the limit", 130_413, 130_412, same),
            ("no size recorded", None, 400_000, same),
            ("a size of 0", 0, 400_000, same),
            ("a bool", True, 400_000, same),
            ("a string", "130412", 400_000, same),
            ("a limit of 0", 130_412, 0, same),
        )
        for name, chars, limit, wording in cases:
            with self.subTest(name):
                case = unclean("round_unverified")
                coverage = dict(case["coverage"], change_chars=chars)
                (line,) = review_coverage.coverage_advice(coverage, case["counts"], False, limit)
                self.assertIn(wording, line)

    def test_the_carried_states(self):
        expected = {
            ("no_reviewer", False): (
                "%s -- no reviewer has run against this snapshot; run the reviewers against it with "
                "review run." % SINCE
            ),
            ("no_reviewer", True): (
                "%s -- no reviewer has run against this plan; run the design round." % SINCE
            ),
            ("none_ok", False): (
                "%s -- no reviewer came back ok for this snapshot; re-run the reviewers that did not." % SINCE
            ),
            ("none_ok", True): (
                "%s -- no reviewer came back ok for this plan; re-run the reviewers that did not." % SINCE
            ),
            ("fix_only", False): (
                "%s -- re-snapshot with --full once the whole change fits inline, then run again." % SINCE
            ),
            ("fix_only", True): (
                "%s -- no round has shown a reviewer the whole plan; shorten .ai/plan.md until it fits "
                "inline, then run the design round again." % SINCE
            ),
        }
        for (state, design), line in expected.items():
            with self.subTest(state=state, design=design):
                self.assertEqual(self.advice(state, design), [line])

    def test_the_budget_line_follows_an_unverified_change(self):
        exhausted = "iteration budget exhausted -- report the change as not reviewed in full"
        for state in ("round_unverified", "no_reviewer", "none_ok", "fix_only"):
            for design in (False, True):
                with self.subTest(state=state, design=design):
                    lines = self.advice(state, design, spent=True)
                    self.assertEqual(lines[1:], [exhausted])
                    self.assertEqual(lines[:1], self.advice(state, design))

    def test_no_state_is_no_advice(self):
        clean = {"round": "complete", "change": "complete"}
        for coverage in ({}, clean, {"round": "none", "change": "none"}):
            for spent in (False, True):
                with self.subTest(coverage=coverage, spent=spent):
                    self.assertEqual(review_coverage.coverage_advice(coverage, {}, spent, 100_000), [])


class TestEveryCoverageHeadline(unittest.TestCase):
    """``consolidated.md``'s ``- Coverage:`` line, verbatim, for every state."""

    def line(self, state: str, **coverage: Any) -> str:
        case = unclean(state)
        return review_coverage.coverage_headline({**case["coverage"], **coverage}, case["counts"])

    def test_every_state(self):
        expected = {
            "round_unverified": (
                "- Coverage: round unverified -- the change body (130,412 chars) was handed over as a "
                "file; not a clean review"
            ),
            "no_reviewer": (
                "- Coverage: %s -- no reviewer has run against this snapshot; run the reviewers against "
                "it with review run" % SINCE
            ),
            "none_ok": (
                "- Coverage: %s -- no reviewer came back ok for this snapshot; re-run the reviewers that "
                "did not" % SINCE
            ),
            "fix_only": (
                "- Coverage: %s -- this round inlined the fix only; snapshot --full once the whole change "
                "fits inline" % SINCE
            ),
        }
        for state, line in expected.items():
            with self.subTest(state=state):
                self.assertEqual(self.line(state), line)

    def test_the_recorded_limit_rides_along(self):
        expected = (
            "- Coverage: round unverified -- the change body (130,412 chars) was handed over as a file "
            "(review.context.inline_chars 100,000); not a clean review"
        )
        self.assertEqual(self.line("round_unverified", inline_chars=100_000), expected)

    def test_a_mark_with_no_round_number(self):
        for since in (None, True, "2"):
            with self.subTest(since=since):
                expected = (
                    "- Coverage: change unverified -- no reviewer has run against this snapshot; run the "
                    "reviewers against it with review run"
                )
                self.assertEqual(self.line("no_reviewer", unverified_since=since), expected)

    def test_the_default_line(self):
        cases = (
            ({}, "- Coverage: round none, change none"),
            ({"round": "complete", "change": "complete"}, "- Coverage: round complete, change complete"),
            ({"round": "complete", "change": "none"}, "- Coverage: round complete, change none"),
        )
        for coverage, expected in cases:
            with self.subTest(coverage=coverage):
                self.assertEqual(review_coverage.coverage_headline(coverage, {}), expected)


class TestTheWordingTable(unittest.TestCase):
    def test_every_state_is_worded_on_both_paths(self):
        """An advice line for each, and a headline for the code states only."""
        states = ("round_unverified", "no_reviewer", "none_ok", "fix_only", "round_raised")
        for state in states:
            for design in (False, True):
                with self.subTest(state=state, design=design):
                    wording = review_coverage._WORDING[(state, design)]
                    self.assertTrue(wording.advice)
                    headline = not design and state != "round_raised"
                    self.assertEqual(wording.headline is not None, headline)
        self.assertEqual(len(review_coverage._WORDING), len(states) * 2)


# --------------------------------------------------------------------------- context


def context_record() -> Dict[str, Any]:
    """One reviewer's surrounding context: a symbol adopted, one left out for the budget."""
    return {
        "adopted": [candidate(12345)],
        "adopted_chars": 12345,
        "trimmed": [trimmed(5678)],
        "trimmed_chars": 5678,
    }


class TestContextWords(unittest.TestCase):
    def test_summary(self):
        expected = "1 symbol(s), 12,345 chars adopted; 1 left out (5,678 chars, budget)"
        self.assertEqual(context_mod.summary(context_record()), expected)

    def test_brief(self):
        self.assertEqual(context_mod.brief(context_record()), "1 symbol(s), 12,345 chars adopted, 1 left out")

    def test_status_line(self):
        expected = "enclosing, 12,345 chars adopted, 1 symbol(s) left out (budget)"
        self.assertEqual(context_mod.status_line(context_record()), expected)
        nothing = {"adopted_chars": 0, "reason": "no budget"}
        self.assertEqual(context_mod.status_line(nothing), "enclosing, 0 chars adopted -- no budget")


# --------------------------------------------------------------------------- review_consolidation


class TestConsolidationLines(unittest.TestCase):
    def test_coverage_line_with_zero_and_missing_sizes(self):
        expected = (
            "- Coverage: round unverified -- the change body (size unrecorded chars) was handed over "
            "as a file; not a clean review"
        )
        for coverage in ({"round": "unverified", "change_chars": 0}, {"round": "unverified"}):
            with self.subTest(coverage=coverage):
                self.assertEqual(review_coverage.coverage_headline(coverage, {}), expected)

    def test_coverage_line_with_a_size_and_a_limit(self):
        coverage = {"round": "unverified", "change_chars": 130_412, "inline_chars": 400_000}
        expected = (
            "- Coverage: round unverified -- the change body (130,412 chars) was handed over as a file "
            "(review.context.inline_chars 400,000); not a clean review"
        )
        self.assertEqual(review_coverage.coverage_headline(coverage, {}), expected)

    def test_over_budget_line(self):
        tail = " chars, over review.context.max_chars -- reviewed only because --force was given"
        for snapshot in ({"budget_chars": 0}, {}):
            with self.subTest(snapshot=snapshot):
                line = review_consolidation._over_budget_line(snapshot)
                self.assertEqual(line, "- Change: size unrecorded" + tail)
        line = review_consolidation._over_budget_line({"budget_chars": 4001})
        self.assertEqual(line, "- Change: 4,001" + tail)

    def test_surrounding_names(self):
        record = {"adopted": [candidate(1234)], "adopted_chars": 12345}
        expected = ["Shown (1 symbol(s), 12,345 chars):", "- app.py:1-40 add (function, 1,234 chars)"]
        self.assertEqual(review_consolidation._surrounding_names(record, "Shown")[:2], expected)


def crowded_record() -> Dict[str, Any]:
    """A record with six symbols left out and six files not extracted: one over each cut."""
    return {
        "adopted": [candidate(12345)],
        "adopted_chars": 12345,
        "trimmed": [dict(candidate(100, "s%d" % index), reason="budget") for index in range(6)],
        "trimmed_chars": 600,
        "skipped": [{"path": "f%d.py" % index, "reason": "syntax error"} for index in range(6)],
    }


#: ``context_record()``'s headline in ``consolidated.md``.
SHARED_LINE = (
    "- Surrounding context: enclosing -- 1 symbol(s), 12,345 chars adopted; 1 left out (5,678 chars, budget)"
)

SHOWN = [
    "Shown to every reviewer (1 symbol(s), 12,345 chars):",
    "- app.py:1-40 add (function, 12,345 chars)",
    "",
    "Left out (budget):",
    "- app.py:1-40 sub (function, 5,678 chars)",
]


class TestSurroundingWords(unittest.TestCase):
    """Both renderings of the surrounding context, verbatim."""

    def by_reviewer(self) -> Dict[str, Any]:
        return {"shared": False, "by_reviewer": {"m1": context_record(), "m2": None}}

    def test_headline(self):
        block = {"shared": True, **context_record()}
        self.assertEqual(review_consolidation._surrounding_line(block), SHARED_LINE)
        split = (
            "- Surrounding context: differs by reviewer -- m1: 1 symbol(s), 12,345 chars adopted, "
            "1 left out; m2: none"
        )
        self.assertEqual(review_consolidation._surrounding_line(self.by_reviewer()), split)

    def test_section_shared(self):
        expected = ["", "## Surrounding context", "", *SHOWN]
        block = {"shared": True, **context_record()}
        self.assertEqual(review_consolidation._surrounding_section(block), expected)

    def test_section_by_reviewer(self):
        expected = [
            "",
            "## Surrounding context",
            "",
            "### m1",
            "",
            "Shown (1 symbol(s), 12,345 chars):",
            *SHOWN[1:],
            "",
            "### m2",
            "",
            "None (ran with review.context.surrounding none).",
        ]
        self.assertEqual(review_consolidation._surrounding_section(self.by_reviewer()), expected)

    def test_section_with_nothing_adopted_and_a_file_not_extracted(self):
        skipped = [{"path": "bad.py", "reason": "syntax error"}]
        record = {"adopted": [], "reason": "not frozen", "skipped": skipped}
        expected = [
            "",
            "## Surrounding context",
            "",
            "Nothing adopted (not frozen).",
            "",
            "Not extracted (1 file(s)):",
            "- `bad.py` -- syntax error",
        ]
        self.assertEqual(review_consolidation._surrounding_section({"shared": True, **record}), expected)

    def test_section_with_no_name_to_give(self):
        for block in (
            {"shared": True, "adopted": [], "reason": "no budget"},
            {"shared": False, "by_reviewer": {"m1": None, "m2": {"adopted": []}}},
        ):
            with self.subTest(block=block):
                self.assertEqual(review_consolidation._surrounding_section(block), [])


#: A report holding one of everything ``render_consolidation`` prints.
FULL_REPORT: Dict[str, Any] = {
    "generated_at": "2026-01-02T03:04:05Z",
    "iteration": 2,
    "snapshot": {"sha256": "abcdef0123456789", "over_budget": True, "budget_chars": 4001},
    "coverage": {"round": "complete", "change": "complete"},
    "surrounding": {"shared": True, **context_record()},
    "reviewers": [
        {"id": "r1", "role": "general", "provider": "mock", "model": "m-1", "status": "ok", "findings": 2},
        {"id": "r2", "role": "security", "provider": "mock", "model": "", "status": "partial", "error": "x"},
        {"id": "r3", "role": "general", "provider": "codex", "model": "y", "status": "failed", "error": "z"},
    ],
    "counts": {
        "findings_total": 2,
        "duplicates_merged": 1,
        "reviewers_ok": 1,
        "reviewers_total": 3,
        "reviewers_partial": 1,
        "snapshot_reviewers_ok": 1,
        "snapshot_reviewers_total": 2,
        "snapshot_reviewers_partial": 0,
    },
    "duplicate_candidates": [{"ids": ["F1", "F2"], "file": "a.py", "shared_code": ["foo.bar", "baz_qux"]}],
    "findings": [
        {
            "id": "F1",
            "severity": "high",
            "category": "correctness",
            "file": "a.py",
            "line": "2",
            "reported_by": ["r1", "r2"],
            "possible_duplicates": ["F2", "F2"],
            "triage": "accepted",
            "triage_note": "real",
            "problem": "p1",
            "impact": "i1",
            "evidence": "e1",
            "recommended_fix": "f1",
        },
        {"id": "F2", "severity": "low", "file": "a.py", "reported_by": ["r3"], "problem": "p2"},
    ],
}


class TestTheConsolidatedReport(IsolatedCase):
    """``render_consolidation`` whole, and the order of what ``build_consolidation`` returns."""

    def test_every_section_verbatim(self):
        expected = [
            "# Consolidated review",
            "",
            "- Generated: 2026-01-02T03:04:05Z",
            "- Iteration: 2",
            "- Snapshot: abcdef012345",
            "- Reviewers: 1 ok / 3 total, 1 partial",
            "- Reviewers of this snapshot: 1 ok / 2 total",
            "- Coverage: round complete, change complete",
            SHARED_LINE,
            "- Change: 4,001 chars, over review.context.max_chars -- reviewed only because --force was given",
            "- Findings: 2 (1 duplicate report(s) merged)",
            "",
            "## Reviewers",
            "",
            "- ok [general] r1 / mock / m-1 -- 2 finding(s)",
            "- PARTIAL [security] r2 / mock / unknown model -- x",
            "- FAILED [general] r3 / codex / y -- z",
            "",
            "## Surrounding context",
            "",
            *SHOWN,
            "",
            "## Possible duplicates (confirm during triage)",
            "",
            "Different reviewers quoting the same code. Auto-merge stays conservative on",
            "purpose -- collapsing two distinct bugs hides one -- so these are suggestions.",
            "Mark a confirmed one with `review triage <id> --status duplicate`.",
            "",
            "- F1 ~ F2  (`a.py`, shared: `foo.bar`, `baz_qux`)",
            "",
            "## Findings",
            "",
            "### F1 [HIGH] correctness",
            "",
            "- Location: `a.py`:2",
            "- Reported by: r1, r2",
            "- Possible duplicate of: F2",
            "- Triage: accepted (real)",
            "- Problem: p1",
            "- Impact: i1",
            "- Evidence: e1",
            "- Recommended fix: f1",
            "",
            "### F2 [LOW] general",
            "",
            "- Location: `a.py`:n/a",
            "- Reported by: r3",
            "- Possible duplicate of: none",
            "- Triage: needs-triage",
            "- Problem: p2",
            "- Impact: ",
            "- Evidence: ",
            # The document is right-stripped, so the last label loses its space.
            "- Recommended fix:",
        ]
        self.assertEqual(review_consolidation.render_consolidation(FULL_REPORT), "\n".join(expected) + "\n")

    def test_an_empty_report_verbatim(self):
        expected = (
            "# Consolidated review\n\n- Generated: None\n- Iteration: None\n- Snapshot: \n"
            "- Reviewers: None ok / None total\n- Findings: None (None duplicate report(s) merged)\n\n"
            "## Reviewers\n\n\n## Findings\n\nNo findings were reported.\n"
        )
        empty = {"counts": {}, "reviewers": []}
        self.assertEqual(review_consolidation.render_consolidation(empty), expected)

    def build(self, runs: List[Dict[str, Any]], **kwargs: Any) -> Dict[str, Any]:
        workspace = ws.Workspace(self.tmp).ensure()
        meta = {"sha256": "abcdef0123456789", "files": ["a.py"], "round_id": "round-1"}
        ws.write_json(workspace.snapshot_meta_path, meta)
        return review_consolidation.build_consolidation(workspace, runs, [], 1, "", **kwargs)

    def test_the_order_of_a_built_report(self):
        run: Dict[str, Any] = {"id": "r1", "status": "ok", "delivery": "inline", "snapshot": "abcdef012345"}
        data = self.build([dict(run, surrounding=context_record())], completed_round="round-1")
        head = ["generated_at", "iteration", "lineage", "snapshot", "coverage"]
        tail = ["reviewers", "counts", "duplicate_candidates", "findings", "pre_existing"]
        self.assertEqual(list(data), [*head, "surrounding", *tail])
        snapshot = ["sha256", "files", "over_budget", "budget_chars"]
        self.assertEqual(list(data["snapshot"]), [*snapshot, "round_id"])
        coverage = ["round", "change", "unverified_since", "change_chars", "inline_chars"]
        self.assertEqual(list(data["coverage"]), coverage)
        reviewers = ["reviewers_total", "reviewers_ok", "reviewers_partial", "reviewers_failed"]
        counts = [
            "findings_total",
            "by_severity",
            "duplicates_merged",
            *reviewers,
            *["snapshot_" + key for key in reviewers],
            "duplicate_candidates",
        ]
        self.assertEqual(list(data["counts"]), counts)

        data = self.build([run], unreviewed_round="round-1")
        self.assertEqual(list(data), [*head, *tail])
        self.assertEqual(list(data["snapshot"]), [*snapshot, "unreviewed_round"])


# --------------------------------------------------------------------------- review_snapshot


class TestWithheldLines(unittest.TestCase):
    def test_exact_and_inexact_counts(self):
        self.assertEqual(review_snapshot.withheld_lines([{"added": 1200, "deleted": 34}]), "1,234")
        withheld = [{"added": 1200, "deleted": 34}, {"added": None, "deleted": None}]
        self.assertEqual(review_snapshot.withheld_lines(withheld), "1,234+")


if __name__ == "__main__":
    unittest.main()
