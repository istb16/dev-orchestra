"""The writing roles' ``## Conflicts`` section and its one reminder (T4 plan, 1.7; T-C1 to T-C4)."""

from __future__ import annotations

import inspect
import os
import tempfile
import unittest
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

from helpers import mock_writing, run_cli
from test_stages_build import ImplementCase, units_plan

from orchestra import handoffs, prompts, stage_runner, stages_build
from orchestra import workspace as ws
from orchestra.providers import base as provider_base
from orchestra.providers import get_provider
from orchestra.providers import mock as mock_provider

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

    def recording(self, on_reminder: Optional[Callable[[str], None]] = None) -> Any:
        """Record each run's arguments, bound to ``Provider.run``'s own signature (defaults applied),
        and the result it gave; ``on_reminder(cwd)`` runs inside the reminder run."""
        provider_class = type(get_provider("mock"))
        real_run = provider_class.run
        signature = inspect.signature(provider_base.Provider.run)
        calls = self.calls

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            bound = signature.bind(provider, prompt, *args, **kwargs)
            bound.apply_defaults()
            call = dict(bound.arguments)
            call.pop("self", None)
            calls.append(call)
            if on_reminder is not None and prompts.CONFLICTS_REMINDER in prompt:
                on_reminder(str(call["cwd"]))
            result = real_run(provider, prompt, *args, **kwargs)
            call["result"] = result
            return result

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
        """T-C3: the first run leaves a session it could resume; the reminder does not resume it."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        session = "11111111-2222-3333-4444-555555555555"
        with self.recording(), mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_SESSION": session}):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0]["result"].session_id, session)
        for call in self.calls:
            self.assertIn("resume_session", call)
            self.assertIsNone(call["resume_session"])

    def test_reminder_carries_the_whole_first_prompt(self):
        """F7: the reminder holds the decisions, instructions, plan and request it must compare, fenced."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        with self.recording():
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        first, second = (str(call["prompt"]) for call in self.calls)
        context = second[second.index(prompts.REMINDER_CONTEXT_HEADING) :]
        self.assertIn(first.rstrip("\n"), context)
        for heading in ("## Human decisions", "## The approved plan", "## The task request"):
            with self.subTest(heading=heading):
                self.assertIn(heading, context)
        self.assertLess(
            second.index(prompts.REMINDER_CONTEXT_HEADING), second.index(prompts.REMINDER_REPORT_HEADING)
        )

    def test_a_reminder_that_changes_the_tree_fails(self):
        """F7: the reminder may only print; one that edits a file fails the run (exit 1)."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        self.edits("implementer", files={"src/app.py": "x\n"})

        def edit(cwd: str) -> None:
            with open(os.path.join(cwd, "src", "app.py"), "w", encoding="utf-8") as handle:
                handle.write("changed by the reminder\n")

        with self.recording(on_reminder=edit):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assertIn(stages_build.REMINDER_CHANGED_TREE, err)
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event.get("conflicts_reminded")), ("failed", True))

    def test_a_reminder_whose_tree_cannot_be_read_fails(self):
        """F9: a tree that cannot be read around the reminder fails it: nothing tells it only printed."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        self.edits("implementer", files={"src/app.py": "x\n"})
        unreadable = ws.WrittenTree("", "git could not write the tree")
        with self.recording(), mock.patch.object(stage_runner, "run_tree", return_value=unreadable) as taken:
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(taken.call_count, 2)
        self.assertIn(stages_build.REMINDER_CHANGED_TREE, err)
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event.get("conflicts_reminded")), ("failed", True))

    def test_the_reminder_takes_its_trees_through_the_guards_helper(self):
        """F3: both reminder trees come from ``stage_runner.run_tree`` on the run's directory, so they leave
        out what the guard's leave out."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        real = stage_runner.run_tree
        seen: List[Any] = []

        def run_tree(workspace: Any, cwd: str, links: Any) -> ws.WrittenTree:
            seen.append((cwd, tuple(links)))
            return real(workspace, cwd, links)

        with self.recording(), mock.patch.object(stage_runner, "run_tree", side_effect=run_tree):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(seen), 2)
        self.assertEqual({cwd for cwd, _ in seen}, {str(self.calls[1]["cwd"])})

    def test_a_failing_reminder_fails_the_run(self):
        """F13: the reminder run itself fails: exit 1, two runs, the event failed (not
        ``conflicts_missing``)."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        marker = prompts.REMINDER_REPORT_HEADING
        with self.recording(), mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": marker}):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(len(self.calls), 2)
        event = self.events("implementer")[-1]
        self.assertEqual(event["status"], "failed")
        self.assertTrue(event.get("conflicts_reminded"))
        self.assertNotIn("conflicts_missing", event)

    def test_a_failed_first_run_gets_no_reminder(self):
        """F13: a first run that failed is not reminded: one run, exit 1."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        with self.recording(), mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("conflicts_reminded", self.events("implementer")[-1])

    def test_two_runs_are_charged_as_their_sum(self):
        """F8/F13: the event's usage and duration are the two runs' totals."""
        self.approve()
        self.reply("implementer", NO_SECTION)
        self.reply("implementer.reminder", WITH_SECTION)
        with self.recording():
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        results = [call["result"] for call in self.calls]
        event = self.events("implementer")[-1]
        for key in ("input_tokens", "output_tokens", "prompt_chars"):
            with self.subTest(key=key):
                self.assertEqual(event["usage"][key], sum(getattr(r.usage, key) for r in results))
        self.assertAlmostEqual(
            float(event["duration_seconds"]), sum(round(r.duration, 2) for r in results), places=1
        )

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


class TestMockHold(unittest.TestCase):
    def test_a_hold_whose_file_never_appears_times_out(self):
        """F9: ``_hold(limit)`` raises ``HoldTimeout`` once ``limit`` passes with no file."""
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "never-made")
            with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_HOLD": missing}):
                with self.assertRaises(mock_provider.HoldTimeout):
                    mock_provider._hold(0.1)

    def test_a_hold_whose_file_is_there_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_HOLD": tmp}):
                mock_provider._hold(0.1)


class TestSection(unittest.TestCase):
    def test_the_last_heading_counts(self):
        self.assertEqual(prompts.conflicts_section(WITH_SECTION), "None.")
        self.assertIsNone(prompts.conflicts_section(NO_SECTION))
        self.assertIsNone(prompts.conflicts_section("## Conflicts\n\nNone.\n\n## Notes\n\nmore\n"))
        self.assertIsNone(prompts.conflicts_section("text\n```\n## Conflicts\nNone.\n```\n"))
        self.assertIsNone(prompts.conflicts_section("## Conflicts\n\n"))

    def test_formats(self):
        """F13: CRLF, a closed heading, a tilde fence, a lowercase heading, a later ``## `` heading."""
        for report, expected in (
            ("Done.\r\n\r\n## Conflicts\r\n\r\nNone.\r\n", "None."),
            ("Done.\n\n## Conflicts ##\n\nNone.\n", "None."),
            ("Done.\n~~~\n## Conflicts\nNone.\n~~~\n", None),
            ("Done.\n\n## Conflicts\n\n~~~\n## Notes\n~~~\n", "~~~\n## Notes\n~~~"),
            ("Done.\n\n## conflicts\n\nNone.\n", None),
            ("Done.\n\n## Conflicts\n\nNone.\n\n## Checks\n\nAll green.\n", None),
            ("## Conflicts\n\nTabs against spaces.\n", "Tabs against spaces."),
        ):
            with self.subTest(report=report):
                self.assertEqual(prompts.conflicts_section(report), expected)

    def test_usage_sum_keeps_the_first_run_when_the_last_reports_none(self):
        """F8: the union of the runs' keys; a later run with no usage keeps the earlier measures."""
        self.assertEqual(
            stages_build._usage_sum([{"cost_usd": 1.25, "input_tokens": 100}, {}]),
            {"cost_usd": 1.25, "input_tokens": 100},
        )
        first = {"input_tokens": 100, "source": "a"}
        second = {"input_tokens": 5, "output_tokens": 7, "source": "b"}
        self.assertEqual(
            stages_build._usage_sum([first, second]), {"input_tokens": 105, "output_tokens": 7, "source": "b"}
        )
        self.assertEqual(stages_build._usage_sum([{"cost_usd": 1.0}, {"cost_usd": None}]), {"cost_usd": 1.0})


if __name__ == "__main__":
    unittest.main()
