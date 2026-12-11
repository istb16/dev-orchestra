"""What a review round records for each reviewer, pinned.

The order of every key a caller can see in a reviewer's entry, and the error
it carries for every way its run can end. What `review run` and
`review run --design` printed around those entries stayed with the 1.x CLI
(#461).
"""

from __future__ import annotations

import unittest
from unittest import mock

from helpers import IsolatedCase, has_git
from test_review import reviewer

from orchestra import context as context_mod
from orchestra import review as review_mod
from orchestra import review_fanout
from orchestra import workspace as ws
from orchestra.providers import ModelResolutionError
from orchestra.providers.base import ResolvedModel, RunResult

# --------------------------------------------------------------------------- fan-out

#: Every reviewer entry starts with these, in this order.
ENTRY_KEYS = [
    "id",
    "provider",
    "role",
    "model",
    "status",
    "error",
    "duration_seconds",
    "findings",
    "report",
    "invoked",
    "delivery",
    "change_chars",
    "inline_chars",
    "snapshot",
    "over_budget",
    "budget_chars",
    "usage",
]


class _Answers:
    """A provider whose run returns one ``RunResult`` or raises one exception."""

    def __init__(self, outcome):
        self.outcome = outcome

    def run(self, *args, **kwargs):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def result(ok=True, stdout="NO_FINDINGS", stderr="", exit_code=0, duration=2.0, **kwargs):
    return RunResult(ok, exit_code, stdout, stderr, [], duration, **kwargs)


@unittest.skipUnless(has_git(), "git is required")
class TestFanoutEntries(IsolatedCase):
    """What one reviewer's entry records, for every way its run can end."""

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.commit_all("init")
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        self.workspace = self.cli_workspace()
        review_mod.create_snapshot(self.workspace)
        self.stamp = review_mod.current_snapshot_stamp(self.workspace)

    def fan_out(self, **options):
        fan_out = review_mod.FanoutOptions(**options)
        (run,) = review_mod.run_reviews([reviewer("r1")], self.workspace, fan_out)
        return run.to_dict()

    def entry(self, outcome, **options):
        """The entry of a round of one reviewer whose provider answers ``outcome``."""
        with mock.patch.object(review_fanout, "get_provider", return_value=_Answers(outcome)):
            return self.fan_out(**options)

    def assert_entry(self, entry, status, error, tail=()):
        self.assertEqual(list(entry), [*ENTRY_KEYS, *tail])
        self.assertEqual(entry["status"], status)
        self.assertEqual(entry["error"], error)

    def test_a_provider_that_cannot_be_had(self):
        adoption = context_mod.Adoption(mode="enclosing", reason="not frozen")
        with mock.patch.object(review_fanout, "get_provider", side_effect=RuntimeError("no provider")):
            entry = self.fan_out(surrounding=adoption)
        self.assert_entry(entry, "failed", "no provider")
        self.assertEqual((entry["delivery"], entry["snapshot"], entry["change_chars"]), ("", "", 0))
        self.assertFalse(entry["invoked"])

    def test_a_refused_reviewer(self):
        entry = self.entry(result(), refusals={"r1": "reviewer r1: refused here"})
        self.assert_entry(entry, "failed", "reviewer r1: refused here")
        self.assertEqual((entry["delivery"], entry["snapshot"]), ("inline", self.stamp))
        self.assertFalse(entry["invoked"])

    def test_a_model_that_does_not_resolve(self):
        entry = self.entry(ModelResolutionError("mock: 'x' does not resolve"))
        self.assert_entry(entry, "failed", "mock: 'x' does not resolve")
        self.assertEqual(entry["snapshot"], self.stamp)

    def test_any_other_raise(self):
        self.assert_entry(self.entry(ValueError("boom")), "failed", "ValueError: boom")

    def test_a_stalled_run(self):
        outcome = result(False, "", "", 1, stalled=True, idle_for=30.0, suspended=1.5, warnings=["w"])
        entry = self.entry(outcome)
        tail = ["warnings", "suspended_seconds"]
        self.assert_entry(entry, "stalled", "no output for 30s; treated as wedged", tail)
        self.assertEqual((entry["warnings"], entry["suspended_seconds"]), (["w"], 1.5))

    def test_a_run_that_hit_its_deadline(self):
        entry = self.entry(result(False, "", "", 1, duration=5.0, timed_out=True))
        self.assert_entry(entry, "stalled", "hit its 5s deadline")

    def test_a_failed_run_says_its_last_line(self):
        cases = (
            ("", "first\nlast from stderr\n", "last from stderr"),
            ("first\nlast from stdout\n", "", "last from stdout"),
            ("from stdout", "from stderr", "from stderr"),
            ("", "", "exit code 3"),
        )
        for stdout, stderr, error in cases:
            with self.subTest(stdout=stdout, stderr=stderr):
                self.assert_entry(self.entry(result(False, stdout, stderr, 3)), "failed", error)

    def test_an_ok_run_with_the_context_off(self):
        entry = self.entry(result())
        self.assert_entry(entry, "ok", "")
        self.assertEqual(entry["report"], self.workspace.relative(self.workspace.reviewer_report_path("r1")))

    def test_an_ok_run_with_the_context_on(self):
        adoption = context_mod.Adoption(mode="enclosing", reason="not frozen")
        entry = self.entry(result(warnings=["w"]), surrounding=adoption)
        self.assert_entry(entry, "ok", "", ["surrounding", "warnings"])
        self.assertEqual(entry["surrounding"], adoption.record())

    def test_an_unparsed_report(self):
        entry = self.entry(result(stdout="Looks good to me.\n"))
        self.assert_entry(entry, "unparsed", review_mod.unparsed_report_warning("Looks good to me.", []))

    def test_a_partial_run(self):
        entry = self.entry(result(), inline_chars=10)
        chars = format(len(ws.read_text(self.workspace.snapshot_path)), ",")
        error = (
            "coverage unverified: the change body (%s chars) was handed over as a file, not inlined "
            "(over review.context.inline_chars, 10). Findings kept; not a clean review." % chars
        )
        self.assert_entry(entry, "partial", error)
        self.assertEqual((entry["delivery"], entry["inline_chars"]), ("file", 10))

    def test_an_unparsed_report_handed_over_as_a_file_is_unparsed(self):
        entry = self.entry(result(stdout="Looks good to me.\n"), inline_chars=10)
        self.assert_entry(entry, "unparsed", review_mod.unparsed_report_warning("Looks good to me.", []))
        self.assertEqual(entry["delivery"], "file")

    def test_an_unresolved_model_and_an_empty_answer(self):
        entry = self.entry(result(stdout=""))
        self.assert_entry(entry, "unparsed", review_mod.unparsed_report_warning("", []))
        self.assertEqual(entry["model"], "")
        expected = (
            "# Review\n\n- Reviewer: r1\n- Provider: mock\n- Model: unknown\n- Role: general\n"
            "- Snapshot: %s\n\n---\n\n\n" % self.stamp
        )
        self.assertEqual(ws.read_text(self.workspace.reviewer_report_path("r1")), expected)

    def test_the_report_header(self):
        resolved = ResolvedModel("mock", "small", "latest", None, "mock-small", "test")
        entry = self.entry(result(stdout="NO_FINDINGS\n", resolved=resolved))
        self.assertEqual(entry["model"], "mock-small")
        expected = (
            "# Review\n\n- Reviewer: r1\n- Provider: mock\n- Model: mock-small\n- Role: general\n"
            "- Snapshot: %s\n\n---\n\nNO_FINDINGS\n" % self.stamp
        )
        self.assertEqual(ws.read_text(self.workspace.reviewer_report_path("r1")), expected)


if __name__ == "__main__":
    unittest.main()
