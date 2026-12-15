"""Reviewing the plan before it is implemented, through the 2.0 commands.

1.x ran the design review as ``review run --design`` over a panel the
configuration named, whenever the orchestrator chose to. 2.0 runs it as
``design review``, over the cast's design-review seats, when the order lets
it. What these tests keep from 1.x is the part that did not change: the round
keeps its own artifacts and its own counter, a failed seat does not fail the
round, the round that reaches the limit still gets its revision, and only the
re-review of that revision is refused.
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, Dict, List

from helpers import CliCase, run_cli, spend_the_runtime_budget

from orchestra import approval as approval_mod
from orchestra import round_state
from orchestra import workspace as ws

#: `File:` names a plan section, which is what a design finding has instead of
#: a code location.
DESIGN_FINDING = """## Finding
- Severity: high
- File: plan.md#Proposed Change
- Line: n/a
- Category: completeness
- Problem: the plan never says what happens to existing rows
- Impact: the migration would be written without a backfill
- Evidence: "add a NOT NULL column"
- Recommended fix: state the backfill and its ordering
"""

PLAN = """# Plan

## Proposed Change
Add a NOT NULL column to orders.
"""

REVISED_PLAN = """# Plan

## Proposed Change
Add a nullable column to orders, backfill it, then make it NOT NULL.
"""

NOTE = "Approved: go with the backfill."


class DesignReviewCase(CliCase):
    """A started workflow with a plan: two mock design-review seats, each with one finding."""

    def setUp(self):
        super().setUp()
        self.reply("questioner", "No questions.\n")
        self.reply("architect", PLAN)
        self.reply("design_reviewer", DESIGN_FINDING)

    def ready(self, **review_design: Any) -> None:
        """``start`` and ``design``, with ``review.design`` settings."""
        if review_design:
            self.configure(review={"design": dict({"max_iterations": 2}, **review_design)})
        self.start()
        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)

    def design_data(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().design_review().consolidated_json_path, {}) or {}

    def finding_ids(self) -> List[str]:
        return [str(f["id"]) for f in self.design_data().get("findings") or []]

    def accept(self) -> None:
        code, out, err = run_cli(
            "triage", "--design", *self.finding_ids(), "--status", "accepted", "--note", "Do it."
        )
        self.assertEqual(code, 0, out + err)

    def revise_plan(self, text: str = REVISED_PLAN):
        """Have the mock architect answer with ``text``, saved as the plan."""
        self.reply("architect", text)
        return run_cli("design")

    def status(self) -> Dict[str, Any]:
        return json.loads(run_cli("status", "--json")[1])

    def round_events(self) -> List[Dict[str, Any]]:
        return [
            e for e in self.workspace().read_state().get("events") or [] if e.get("stage") == "design_review"
        ]


class TestRunningIt(DesignReviewCase):
    def test_no_plan_names_the_stage_that_writes_one(self):
        self.start()
        err = self.refused_untouched(2, "design", "review")
        self.assertIn("run `design` first", err)

    def test_a_round_writes_its_artifacts_under_reviews_design(self):
        self.ready()
        self.assertEqual(run_cli("design", "review")[0], 0)
        design = self.workspace().design_review()
        self.assertTrue(os.path.isfile(design.consolidated_json_path))
        self.assertTrue(os.path.isfile(design.consolidated_md_path))
        self.assertEqual(os.path.basename(os.path.dirname(design.consolidated_json_path)), "design")

    def test_the_code_review_snapshot_is_never_taken(self):
        self.ready()
        run_cli("design", "review")
        self.assertFalse(os.path.exists(self.workspace().snapshot_path))

    def test_a_missing_request_is_noted_rather_than_fatal(self):
        self.ready()
        os.remove(os.path.join(self.workspace().execution_dir, "request.md"))
        self.assertEqual(run_cli("design", "review")[0], 0)

    def test_the_whole_panel_runs_on_a_small_plan(self):
        self.ready()
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 0, out + err)
        self.assertIn("2 successful, 0 failed", out)
        self.assertEqual([line.get("role") for line in self.traced()][-2:], ["design_reviewer"] * 2)
        reviewers = self.round_events()[-1]["reviewers"]
        self.assertEqual([r["id"] for r in reviewers], ["mock-correctness", "mock-architecture"])

    def test_one_reviewer_failing_does_not_fail_the_round(self):
        self.ready()
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "mock-architecture")
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 0, out + err)
        self.assertIn("1 successful, 1 failed", out)

    def test_every_reviewer_failing_returns_non_zero(self):
        self.ready()
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "1")
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 1, out + err)
        # Published as a round nobody reviewed, never as a completed one.
        latest = approval_mod.design_round(self.workspace())
        self.assertIsNotNone(latest)
        self.assertEqual(approval_mod.unreviewed_round(self.design_data()), latest)
        self.assertNotEqual(approval_mod.reported_round(self.design_data()), latest)


class TestRounds(DesignReviewCase):
    def test_the_same_plan_is_not_reviewed_twice(self):
        self.ready()
        self.assertEqual(run_cli("design", "review")[0], 0)
        self.accept()
        err = self.refused_untouched(2, "design", "review")
        self.assertIn("revise it with `design` first", err)

    def test_a_rewritten_plan_is_the_next_round(self):
        self.ready()
        run_cli("design", "review")
        self.assertEqual(self.design_data()["iteration"], 1)
        self.accept()
        self.assertEqual(self.revise_plan()[0], 0)
        self.assertEqual(run_cli("design", "review")[0], 0)
        self.assertEqual(self.design_data()["iteration"], 2)

    def test_a_round_charges_every_reviewer_it_ran(self):
        self.ready()
        run_cli("design", "review")
        reviewers = self.round_events()[-1]["reviewers"]
        self.assertEqual(len(reviewers), 2)
        self.assertTrue(all(r.get("invoked") for r in reviewers), reviewers)

    def test_a_round_is_refused_once_the_runtime_budget_is_spent(self):
        self.ready()
        spend_the_runtime_budget(self.workspace())
        code, _, err = run_cli("design", "review")
        self.assertEqual(code, 3, err)
        self.assertIn("runtime budget", err)
        self.assertEqual(self.round_events(), [])

    def test_a_refused_round_leaves_the_frozen_plan_where_it_was(self):
        self.ready()
        run_cli("design", "review")
        design = self.workspace().design_review()
        frozen = ws.read_text(design.snapshot_path)
        self.accept()
        self.revise_plan()
        spend_the_runtime_budget(self.workspace())
        self.assertEqual(run_cli("design", "review")[0], 3)
        self.assertEqual(ws.read_text(design.snapshot_path), frozen)
        self.assertEqual(
            [f.get("triage") for f in self.design_data()["findings"]], ["accepted"] * len(self.finding_ids())
        )


class TestTheFinalRevision(DesignReviewCase):
    """The round that reaches the limit still gets its revision; only the
    re-review of that revision is refused."""

    def last_round(self) -> None:
        self.ready(max_iterations=1)
        self.assertEqual(run_cli("design", "review")[0], 0)
        self.accept()

    def final_pass(self) -> Any:
        return self.status()["design_review"]["final_pass"]

    def test_a_revision_after_the_last_round_clears_the_pending_flag(self):
        self.last_round()
        self.assertEqual(self.final_pass(), "pending")
        code, _, err = self.revise_plan()
        self.assertEqual(code, 0)
        self.assertIn("not re-reviewed", err)
        self.assertEqual(self.final_pass(), "done")
        err = self.refused_untouched(3, "design", "review")
        self.assertIn("round cap", err)

    def test_an_empty_ok_revision_keeps_the_final_revision_pending(self):
        self.last_round()
        self.assertEqual(self.revise_plan("")[0], 1)
        self.assertEqual(ws.read_text(self.workspace().plan_path), PLAN)
        event = [e for e in self.workspace().read_state()["events"] if e.get("stage") == "architect"][-1]
        self.assertIs(event["answered"], False)
        self.assertEqual(self.final_pass(), "pending")

    def test_a_failed_revision_keeps_the_final_revision_pending(self):
        self.last_round()
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "1")
        self.assertEqual(self.revise_plan()[0], 1)
        os.environ.pop("DEV_ORCHESTRA2_MOCK_FAIL")
        self.assertEqual(ws.read_text(self.workspace().plan_path), PLAN)
        self.assertEqual(self.final_pass(), "pending")

    def test_max_iterations_one_is_one_round_one_revision_then_ask(self):
        self.last_round()
        self.assertEqual(self.final_pass(), "pending")
        self.assertEqual(self.revise_plan()[0], 0)
        self.assertEqual(self.final_pass(), "done")
        self.refused_untouched(3, "design", "review")

        code, _, err = run_cli("design", "approve", "--note", NOTE)
        self.assertEqual(code, 0, err)
        self.assertIn("earlier revision", err)
        entry = self.workspace().read_state()[approval_mod.STAGE]
        self.assertIs(entry["last_revision_reviewed"], False)
        self.assertIs(entry["open_findings_of_current_plan"], False)
        self.assertEqual(self.status()["approval"]["state"], "approved")
        self.assertEqual(self.final_pass(), "approved")


#: A round that put the change in front of a reviewer.
REVIEWED_ROUND = {"stage": "review", "status": "ok", "reviewers": [{"invoked": True}]}


class TestRanSinceLastRound(unittest.TestCase):
    """What ``status`` counts as the revision, fix or re-test after the last round."""

    ROUND = REVIEWED_ROUND

    def ran(self, *events):
        return round_state._ran_since_last_round(list(events), "review", "review_fixer", ("test", "re-test"))

    def test_a_run_after_the_round_counts(self):
        self.assertEqual(self.ran(self.ROUND, {"stage": "review_fixer", "status": "ok"}), (True, False))

    def test_a_run_before_the_round_does_not(self):
        self.assertEqual(self.ran({"stage": "review_fixer", "status": "ok"}, self.ROUND), (False, False))

    def test_a_round_that_reviewed_nothing_is_not_the_round(self):
        refused = {"stage": "review", "status": "refused", "reviewers": []}
        abandoned = {"stage": "review", "status": "abandoned"}
        fixed = {"stage": "review_fixer", "status": "ok"}
        self.assertEqual(self.ran(self.ROUND, fixed, refused, abandoned), (True, False))

    def test_an_ok_that_answered_nothing_does_not_count(self):
        silent = {"stage": "review_fixer", "status": "ok", "answered": False}
        self.assertEqual(self.ran(self.ROUND, silent), (False, False))
        failed = {"stage": "review_fixer", "status": "failed", "answered": False}
        self.assertEqual(self.ran(self.ROUND, failed), (False, False))

    def test_a_test_before_the_run_is_not_its_re_test(self):
        test = {"stage": "test", "status": "ok"}
        fixed = {"stage": "review_fixer", "status": "ok", "answered": True}
        self.assertEqual(self.ran(self.ROUND, test, fixed), (True, False))
        self.assertEqual(self.ran(self.ROUND, fixed, test), (True, True))

    def test_a_re_test_stage_is_accepted_too(self):
        fixed = {"stage": "review_fixer", "status": "ok"}
        self.assertEqual(self.ran(self.ROUND, fixed, {"stage": "re-test", "status": "failed"}), (True, True))


if __name__ == "__main__":
    unittest.main()
