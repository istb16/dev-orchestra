"""The approval of a plan, as the approval module records and judges it.

The 1.x gate on ``run implementer`` and the ``design approve`` command stay on
1.x; what is kept here is the module they delegate to: the plan's digest, the
record and its event, and the state the gate is decided on (#461).
"""

from __future__ import annotations

import unittest

from helpers import IsolatedCase

from orchestra import approval
from orchestra import questions as questions_mod
from orchestra import workspace as ws

PLAN = """# Plan

## Proposed Change
Add a channel column to orders.

## Files to Modify
- `src/orders.py`
"""

REVISED_PLAN = PLAN + "- `src/report.py`\n"

QUESTION = """## Question
- Topic: Existing orders
- Question: Should orders placed before this change get a channel?
- Why it matters: decides whether the migration needs a backfill step
- Option A: Leave them empty
- Option B: Backfill them as "web"
- Recommended: B -- almost every older order came from the web shop
"""


class TestTheModule(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()

    def approve(self, asking=True):
        _, digest = approval.read_plan(self.workspace)
        return approval.record(
            self.workspace, digest, [], None, approval.design_round(self.workspace), asking
        )

    def test_the_digest_is_of_the_plan_alone(self):
        self.assertEqual(approval.plan_digest(PLAN), approval.plan_digest(PLAN))
        self.assertNotEqual(approval.plan_digest(PLAN), approval.plan_digest(REVISED_PLAN))

    def test_a_blank_plan_is_no_plan(self):
        ws.write_text(self.workspace.plan_path, "  \n")
        self.assertEqual(approval.read_plan(self.workspace), ("", ""))
        self.assertEqual(approval.current(self.workspace, True)["state"], "no-plan")

    def test_the_record_and_its_event_are_written_together(self):
        ws.write_text(self.workspace.plan_path, PLAN)
        digest = approval.plan_digest(PLAN)
        approval.record(self.workspace, digest, [], None, None, True)
        state = self.workspace.read_state()
        self.assertEqual(state[approval.STAGE]["sha256"], digest)
        self.assertIsNone(state[approval.STAGE]["design_round"])
        self.assertEqual(state["events"][-1]["stage"], approval.STAGE)

    def test_the_comparisons_do_not_depend_on_the_setting(self):
        ws.write_text(self.workspace.plan_path, PLAN)
        approval.record(self.workspace, approval.plan_digest(PLAN), [], None, None, True)
        ws.write_text(self.workspace.plan_path, REVISED_PLAN)
        info = approval.current(self.workspace, False)
        self.assertEqual(info["state"], "not-required")
        self.assertIs(info["matches_current_plan"], False)
        self.assertIs(info["reviewed_since_approval"], False)

    def test_pending_then_approved_then_stale_when_the_plan_changes(self):
        """What 1.x's TestTheGate checked through `design approve` and `run implementer`."""
        ws.write_text(self.workspace.plan_path, PLAN)
        info = approval.current(self.workspace, True)
        self.assertEqual((info["state"], info["pending"]), ("pending", True))
        self.approve()
        info = approval.current(self.workspace, True)
        self.assertEqual((info["state"], info["pending"]), ("approved", False))
        self.assertIs(info["matches_current_plan"], True)
        ws.write_text(self.workspace.plan_path, REVISED_PLAN)
        info = approval.current(self.workspace, True)
        self.assertEqual((info["state"], info["stale_reason"]), ("stale", "plan-changed"))
        self.assertTrue(info["pending"])

    def test_an_open_question_refuses_the_record_and_writes_nothing(self):
        ws.write_text(self.workspace.plan_path, PLAN)
        questions, _ = questions_mod.parse(QUESTION, "architect")
        questions_mod.record(self.workspace, questions, "architect")
        before = self.workspace.read_state()
        with self.assertRaises(questions_mod.QuestionsOpen):
            self.approve()
        self.assertEqual(self.workspace.read_state(), before)
        # With the questions off, an open one is not enforced.
        self.approve(asking=False)
        self.assertEqual(approval.current(self.workspace, True, asking=False)["state"], "approved")

    def test_a_revised_answer_makes_it_stale_only_while_asking(self):
        ws.write_text(self.workspace.plan_path, PLAN)
        questions, _ = questions_mod.parse(QUESTION, "architect")
        questions_mod.record(self.workspace, questions, "architect")
        questions_mod.answer(self.workspace, ["Q1"], "option", option="A")
        self.approve()
        self.assertEqual(approval.current(self.workspace, True)["state"], "approved")
        questions_mod.answer(self.workspace, ["Q1"], "option", option="B", revise=True)
        info = approval.current(self.workspace, True)
        self.assertEqual((info["state"], info["stale_reason"]), ("stale", "decisions-changed"))
        self.assertEqual(approval.current(self.workspace, True, asking=False)["state"], "approved")


if __name__ == "__main__":
    unittest.main()
