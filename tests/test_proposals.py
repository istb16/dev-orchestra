"""What ``next.json`` lists in the states a workflow reaches: the gate lets every entry run."""

from __future__ import annotations

import os
import unittest
from typing import Any, Callable, Dict, List, Tuple
from unittest import mock

from test_cast_points import APPROVE, CLEAN, FINDING
from test_design_review import DESIGN_FINDING
from test_design_setting import SkipCase

from orchestra import pipeline, stage_gate

GATES = {row.command: row.gate for row in pipeline.TABLE if row.gate}

#: The arguments a command needs beside the ones its entry names.
GIVEN: Dict[str, Dict[str, Any]] = {
    "triage": {"status": "rejected"},
    "triage --design": {"status": "rejected"},
}


class ProposalCase(SkipCase):
    def capped(self, rounds: int = 2, **blocks: Any) -> Dict[str, Any]:
        return {"review": {"design": {"enabled": True, "max_iterations": rounds}}, **blocks}

    def step(self, *argv: str, expected: int = 0) -> Tuple[str, str]:
        """A command, and then every entry it left in ``next.json`` held against its gate."""
        found = super().step(*argv, expected=expected)
        for entry in self.allowed():
            refusal = self.refusal(entry)
            self.assertIsNone(refusal, "%s is listed after %s" % (entry, argv))
        return found

    def refusal(self, entry: Dict[str, Any]) -> Any:
        command = entry["command"]
        args = {"note": APPROVE, **GIVEN.get(command, {}), **entry.get("args", {})}
        ctx = self.context()
        assert ctx.store is not None
        return stage_gate.check(GATES[command], ctx.workspace, self.cast(), ctx.loaded, ctx.store, args, {})

    def revise(self) -> None:
        self.step("questions", "answer", "Q1", "--text", "Backfill them.", "--revise")

    def approved_plan(self) -> None:
        self.answered()
        self.plan("src/app.py", change="Print another thing.")
        self.design_round(CLEAN)
        self.approve()

    def coded(self) -> None:
        self.approved_plan()
        # An event's time is a whole second: one in the second the plan was written in counts as older.
        path = self.workspace().plan_path
        before = os.path.getmtime(path) - 5
        os.utime(path, (before, before))
        self.implemented_as({"src/app.py": "KEY = 1\n"})


class TestEveryEntryRuns(ProposalCase):
    def asked_first(self) -> List[str]:
        self.assertEqual(self.proposed(), ["questions ask", "questions record"])
        self.answered()
        first = self.proposed()
        self.reply("questioner", "No questions.\n")
        self.step("questions", "ask")
        self.assertEqual(self.proposed(), ["design"])
        return first

    def last_revision(self) -> List[str]:
        self.plan("src/app.py")
        self.design_round(DESIGN_FINDING)
        self.plan("src/app.py", change="Print it twice.")
        self.assertEqual(self.driven()[::2], (5, []))
        return self.proposed()

    def same_plan_again(self) -> List[str]:
        self.approved_plan()
        self.revise()
        self.plan("src/app.py", change="Print another thing.")
        self.assertEqual(self.driven()[::2], (5, []))
        return self.proposed()

    def same_plan_unchanged(self) -> List[str]:
        self.plan("src/app.py")
        self.design_round(CLEAN)
        self.plan("src/app.py")
        return self.proposed()

    def late_answer(self) -> List[str]:
        self.coded()
        self.revise()
        found = self.proposed()
        self.design_round(CLEAN)
        self.assertEqual(self.proposed(), ["design approve"])
        self.approve()
        self.assertEqual(self.proposed(), ["implement"])
        return found

    def late_answer_at_the_cap(self) -> List[str]:
        self.coded()
        self.revise()
        found = self.proposed()
        self.step("test")
        self.code_round(CLEAN)
        self.assertEqual(self.proposed(), ["accept"])
        with mock.patch.object(stage_gate, "units_left", return_value=["beta"]):
            self.assertIn("beta are not merged", self.refusal({"command": "accept"}).message)
        self.step("accept", "--note", APPROVE)
        return found

    def late_answer_over_findings(self) -> List[str]:
        self.coded()
        self.code_round(FINDING)
        self.revise()
        found = self.proposed()
        self.step("test")
        self.assertEqual(self.proposed(), ["triage"])
        return found

    def late_answer_after_a_failed_run(self) -> List[str]:
        self.approved_plan()
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
            self.step("implement", expected=1)
        self.revise()
        return self.proposed()

    def same_answer_again(self) -> List[str]:
        self.coded()
        self.step("questions", "answer", "Q1", "--text", "Leave them.", "--revise")
        return self.proposed()

    def last_fix(self) -> List[str]:
        self.coded()
        self.fixed_with(self.code_round(FINDING), {"src/app.py": "KEY = 2\n"})
        self.assertEqual(self.driven()[::2], (12, []))
        return self.proposed()

    def test_every_listed_entry_passes_its_gate(self):
        ask: Dict[str, Any] = {"design": {"max_question_rounds": 2, "ask_questions": True}}
        code: Dict[str, Any] = self.capped(1)
        code["review"].update(code={"max_iterations": 1}, whole_change_recheck=False)
        gate = ["design approve"]
        rows: Tuple[Tuple[Callable[[], List[str]], Dict[str, Any], List[str]], ...] = (
            (self.asked_first, self.capped(**ask), ["questions ask"]),
            (self.last_revision, self.capped(1), gate),
            (self.same_plan_again, self.capped(1), gate),
            (self.same_plan_unchanged, self.capped(2), [*gate, "design"]),
            (self.late_answer, self.capped(2), ["design review"]),
            (self.late_answer_at_the_cap, self.capped(1), ["test"]),
            (self.late_answer_over_findings, self.capped(1), ["test"]),
            (self.late_answer_after_a_failed_run, self.capped(1), gate),
            (self.same_answer_again, self.capped(1), ["test"]),
            (self.last_fix, code, ["accept"]),
        )
        for index, (reach, settings, expected) in enumerate(rows):
            with self.subTest(state=reach.__name__, settings=settings):
                self.fresh("row-%d" % index, **settings)
                self.assertEqual(reach(), expected)


del SkipCase

if __name__ == "__main__":
    unittest.main()
