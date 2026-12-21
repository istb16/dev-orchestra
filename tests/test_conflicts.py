"""The writing roles' ``## Conflicts`` section and its one reminder (T4 plan, 1.7; T-C1 to T-C4)."""

from __future__ import annotations

import os
import unittest
from typing import Any, Dict, List
from unittest import mock

from helpers import mock_writing, run_cli
from test_stages_build import ImplementCase, units_plan

from orchestra import handoffs, prompts, stages_build
from orchestra import workspace as ws
from orchestra.providers import get_provider

NO_SECTION = "Changed the file.\n"
WITH_SECTION = "Changed the file.\n\n## Conflicts\n\nNone.\n"
NAMED = (
    "Changed the file.\n\n## Conflicts\n\n"
    "The plan said tabs; the instruction says spaces. Followed the instruction.\n"
)


class ConflictsCase(ImplementCase):
    def setUp(self) -> None:
        super().setUp()
        self.calls: List[Dict[str, Any]] = []

    def recording(self) -> Any:
        provider_class = type(get_provider("mock"))
        real_run = provider_class.run
        calls = self.calls

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            calls.append(dict(kwargs, prompt=prompt))
            return real_run(provider, prompt, *args, **kwargs)

        return mock.patch.object(provider_class, "run", run)

    def fix_ready(self) -> None:
        self.code_report(
            [
                {
                    "id": "F1",
                    "severity": "high",
                    "triage": "accepted",
                    "title": "t",
                    "file": "src/app.py",
                    "triage_note": "Print the right thing.",
                }
            ]
        )


class TestConflicts(ConflictsCase):
    def test_missing_then_reminder_ok(self):
        """T-C1: two runs; the second prompt carries the reminder; exit 0."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        self.edits("implementer", files={"src/app.py": "x\n"})
        with self.recording():
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.calls), 2)
        second = self.calls[1]["prompt"]
        self.assertTrue(second.startswith(prompts.preamble("implementer")))
        self.assertEqual(second.index(prompts.CONFLICTS_REMINDER), len(prompts.preamble("implementer")) + 2)
        self.assertIn(NO_SECTION.strip(), second)
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event.get("conflicts_reminded")), ("ok", True))
        self.assertNotIn(handoffs.REPORT_CONFLICTS, event)

    def test_second_miss_fails_implementer(self):
        """T-C2 (implementer, in place): exit 1, the event failed."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.edits("implementer", files={"src/app.py": "x\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assertIn(stages_build.CONFLICTS_MISSING, err)
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event.get("conflicts_missing")), ("failed", True))

    def test_second_miss_fails_fixer(self):
        """T-C2 (fixer): exit 1, nothing applied, the worktree kept."""
        self.approve()
        self.fix_ready()
        self.reply("fixer", NO_SECTION)
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with mock_writing():
            code, out, err = run_cli("fix")
        self.assertEqual(code, 1, out + err)
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")
        self.assertEqual(self.worktree_dirs(), ["fix-r1"])
        self.assertIs(self.events("review_fixer")[-1].get("conflicts_missing"), True)

    def test_second_miss_fails_unit(self):
        """T-C2 (units): exit 1; no unit of the batch is merged, and the worktrees are kept."""
        self.write("src/b.py", "b = 1\n")
        self.commit_all("b")
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/app.py": "print('alpha')\n", "src/b.py": "b = 2\n"})
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_NO_CONFLICTS": "1"}):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("merged", self.statuses().values())
        self.assertEqual(len(self.worktree_dirs()), 2)
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "b.py")), "b = 1\n")

    def test_reminder_is_fresh_even_with_resume(self):
        """T-C3: neither run resumes a session; nothing is raised."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        with self.recording():
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.calls), 2)
        for call in self.calls:
            self.assertIsNone(call.get("resume_session"))

    def test_conflicts_text_kept_with_the_event(self):
        """T-C4 (the event half; ``accept`` printing it is in ``test_pipeline_e2e``)."""
        self.approve()
        self.reply("implementer", NAMED)
        self.edits("implementer", files={"src/app.py": "x\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        event = self.events("implementer")[-1]
        self.assertIn("Followed the instruction.", event[handoffs.REPORT_CONFLICTS])
        notes = handoffs.event_notes(self.state())
        self.assertTrue(notes[0].startswith("the implementer named conflicts at "), notes)
        self.assertIn("  The plan said tabs", notes[1])


class TestSection(unittest.TestCase):
    def test_the_last_heading_counts(self):
        self.assertEqual(prompts.conflicts_section(WITH_SECTION), "None.")
        self.assertIsNone(prompts.conflicts_section(NO_SECTION))
        self.assertIsNone(prompts.conflicts_section("## Conflicts\n\nNone.\n\n## Notes\n\nmore\n"))
        self.assertIsNone(prompts.conflicts_section("text\n```\n## Conflicts\nNone.\n```\n"))
        self.assertIsNone(prompts.conflicts_section("## Conflicts\n\n"))


if __name__ == "__main__":
    unittest.main()
