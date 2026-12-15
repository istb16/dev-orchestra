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

NOTE = "Approved: add the channel column."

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
            self.workspace, digest, [], None, approval.design_round(self.workspace), asking, note=NOTE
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
        approval.record(self.workspace, digest, [], None, None, True, note=NOTE)
        state = self.workspace.read_state()
        self.assertEqual(state[approval.STAGE]["sha256"], digest)
        self.assertIsNone(state[approval.STAGE]["design_round"])
        self.assertEqual(state["events"][-1]["stage"], approval.STAGE)

    def test_the_comparisons_do_not_depend_on_the_setting(self):
        ws.write_text(self.workspace.plan_path, PLAN)
        approval.record(self.workspace, approval.plan_digest(PLAN), [], None, None, True, note=NOTE)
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


class TestTheHumanRecord(IsolatedCase):
    """The 6.0 fields (T2 1.6): attribution, the note verbatim, the session and the basis."""

    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()
        ws.write_text(self.workspace.plan_path, PLAN)

    def record(self, **kwargs):
        return approval.record(self.workspace, approval.plan_digest(PLAN), [], None, None, True, **kwargs)

    def test_the_entry_and_the_event_carry_the_six_point_oh_fields(self):
        note = "Approved: keep  the  spacing -- and the dashes."
        entry = self.record(note=note, session="session-1", last_revision_reviewed=False)
        state = self.workspace.read_state()
        self.assertEqual(state[approval.STAGE], entry)
        self.assertEqual(entry["confirmed_by"], "human")
        self.assertEqual(entry["note"], note)
        self.assertEqual(entry["session_id"], "session-1")
        self.assertEqual(entry["gate_basis"], "attribution; live-run marker")
        self.assertIs(entry["last_revision_reviewed"], False)
        event = state["events"][-1]
        self.assertEqual((event["confirmed_by"], event["note"]), ("human", note))
        self.assertIs(event["last_revision_reviewed"], False)

    def test_the_defaults_are_no_session_and_a_reviewed_revision(self):
        entry = self.record(note=NOTE)
        self.assertEqual(entry["session_id"], "")
        self.assertIs(entry["last_revision_reviewed"], True)
        # F5, F7: no round went unreviewed, in the entry and its event alike.
        self.assertIsNone(entry["unreviewed_round"])
        self.assertIsNone(self.workspace.read_state()["events"][-1]["unreviewed_round"])

    def test_an_unreviewed_round_is_recorded_by_its_id(self):
        """F7: the same key as the report's ``snapshot["unreviewed_round"]``, with the same meaning."""
        entry = self.record(note=NOTE, last_revision_reviewed=False, unreviewed_round="round-7")
        self.assertEqual(entry["unreviewed_round"], "round-7")
        self.assertEqual(self.workspace.read_state()["events"][-1]["unreviewed_round"], "round-7")

    def test_a_missing_blank_or_multi_line_note_writes_nothing(self):
        before = self.workspace.read_state()
        for note in ("", "   ", "line one\nline two", "line one\r"):
            with self.subTest(note=note), self.assertRaises(ValueError):
                self.record(note=note)
        self.assertEqual(self.workspace.read_state(), before)
        with self.assertRaises(TypeError):
            approval.record(self.workspace, "x", [], None, None, True)  # type: ignore[call-arg]


class TestTheRequirement(unittest.TestCase):
    """``design.require_approval`` in T2: true and auto mean the human; false is refused."""

    def test_each_value(self):
        for value, expected, shown in (
            (True, "required", "true"),
            ("auto", "required", "auto (read as true)"),
            (" AUTO ", "required", "auto (read as true)"),
            (None, "required", "auto (read as true)"),
            (False, "refused", "false (refused)"),
        ):
            with self.subTest(value=value):
                self.assertEqual(approval.requirement(value), expected)
                self.assertEqual(approval.requirement_shown(value), shown)

    def test_the_refusal_names_t8(self):
        self.assertIn("approval cannot be turned off before T8", approval.APPROVAL_OFF_REFUSAL)


if __name__ == "__main__":
    unittest.main()
