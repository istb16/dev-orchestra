"""What `status` and `units status` say about the units judge and the plan's ``## Units``.

The judge's record is read from ``state["units_judge"]``; ``for_current_plan``
compares the hash of what the judge wrote with the plan on disk now.
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from helpers import IsolatedCase, run_cli
from test_units import plan

from orchestrator import approval as approval_mod
from orchestrator import units as units_mod
from orchestrator import units_judge
from orchestrator import workspace as ws

ARCHITECT_PLAN = """# Plan

## Goal
Something.

## Files to Modify
- `scripts/a.py`
- `docs/a.md`

## Implementation Steps
1. Change a.
2. Document a.
"""

JUDGED_PLAN = plan(
    [{"name": "code", "files": ["scripts/a.py"]}, {"name": "docs", "kind": "docs", "files": ["docs/a.md"]}]
)


class JudgeStatusCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        run_cli("config", "setup", "--defaults")
        self.workspace = self.cli_workspace()
        patcher = mock.patch.object(units_mod, "known_files", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_plan(self, text: str) -> None:
        ws.write_text(self.workspace.plan_path, text)

    def judged(self, before: str = ARCHITECT_PLAN, after: str = JUDGED_PLAN, restored: bool = False) -> None:
        """A judge run that wrote ``after`` over the architect's ``before``, as the run hook leaves it."""
        record = units_judge.Record(
            "ok",
            note="note: units judge applied",
            answer={"split": "units", "units": [], "reason": "two parts"},
            outcome=units_judge.OUTCOME_APPLIED,
            used=True,
            restored=restored,
            plan_before=before,
            plan_after=after,
            attempted=True,
        )
        self.write_plan(after)
        record.written(True, after)
        units_judge.store(self.workspace, record, after)

    def status(self):
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def status_text(self) -> str:
        code, out, err = run_cli("status")
        self.assertEqual(code, 0, err)
        return out

    def units_status(self):
        code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)


class TestPayload(JudgeStatusCase):
    def test_status_units_judge_null_without_record(self):
        self.assertIsNone(self.status()["units_judge"])
        self.write_plan(ARCHITECT_PLAN)
        self.assertIsNone(self.status()["units_judge"])

    def test_units_status_judge_null_without_record(self):
        self.write_plan(JUDGED_PLAN)
        self.assertIsNone(self.units_status()["units_judge"])

    def test_status_for_current_plan_true_then_false_after_hand_edit(self):
        self.judged()
        found = self.status()["units_judge"]
        # Compared with what was written, not with the architect's text.
        self.assertNotEqual(found["plan_sha256"], found["plan_sha256_before"])
        self.assertEqual(found["plan_sha256"], approval_mod.plan_digest(JUDGED_PLAN))
        self.assertTrue(found["for_current_plan"])
        self.assertEqual(found["status"], "ok")
        self.assertEqual(found["outcome"], "applied")
        self.assertTrue(self.units_status()["units_judge"]["for_current_plan"])

        self.write_plan(JUDGED_PLAN + "\nA note added by hand.\n")
        self.assertFalse(self.status()["units_judge"]["for_current_plan"])
        self.assertFalse(self.units_status()["units_judge"]["for_current_plan"])

    def test_for_current_plan_false_after_units_join(self):
        self.judged()
        parts = [
            "code=" + self.write("parts/code.md", plan([{"name": "code", "files": ["scripts/a.py"]}])),
            "docs="
            + self.write("parts/docs.md", plan([{"name": "docs", "kind": "docs", "files": ["docs/a.md"]}])),
        ]
        code, _, err = run_cli(
            "units", "join", "--part", parts[0], "--part", parts[1], "--output", self.workspace.plan_path
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(self.status()["units_judge"]["for_current_plan"])
        self.assertFalse(self.units_status()["units_judge"]["for_current_plan"])

    def test_the_latest_record_is_the_one_shown(self):
        self.judged()
        self.judged(before=JUDGED_PLAN, after=JUDGED_PLAN + "\nRevised.\n", restored=True)
        found = self.status()["units_judge"]
        self.assertTrue(found["restored"])
        self.assertTrue(found["for_current_plan"])


class TestText(JudgeStatusCase):
    def test_status_units_judge_text_line(self):
        self.write_plan(ARCHITECT_PLAN)
        self.assertNotIn("Units judge:", self.status_text())

        self.judged()
        self.assertIn("Units judge: ok, applied\n", self.status_text())

        self.judged(before=JUDGED_PLAN, after=JUDGED_PLAN + "\nRevised.\n", restored=True)
        self.assertIn("Units judge: ok, applied, restored\n", self.status_text())

        self.write_plan(ARCHITECT_PLAN)
        self.assertIn("Units judge: ok, applied, restored (for an older plan)\n", self.status_text())

    def test_status_unreadable_units_line(self):
        self.write_plan(ARCHITECT_PLAN)
        self.assertNotIn("Units:", self.status_text())
        self.write_plan(JUDGED_PLAN)
        self.assertNotIn("Units:", self.status_text())

        self.write_plan(ARCHITECT_PLAN + "\n## Units\n\n### Unit: code\nThe code.\n")
        text = self.status_text()
        self.assertIn(
            "Units: unreadable -- ## Units has no fenced yaml block; design approve will refuse", text
        )
        # Said whether or not a judge ran.
        self.assertNotIn("Units judge:", text)


if __name__ == "__main__":
    unittest.main()
