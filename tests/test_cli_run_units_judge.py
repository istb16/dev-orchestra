"""``run architect`` with a ``units_judge`` role: the plan is judged before the job ends (#428)."""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

import test_cli_run_units as unit_runs
from helpers import IsolatedCase, has_git, read_file, run_cli
from test_units_judge import ABC, KNOWN, PLAN_NONE, answer

from orchestrator import cli_run, units_judge
from orchestrator import jobs as jobs_mod
from orchestrator import ledger as ledger_mod
from orchestrator import units as units_mod
from orchestrator import workspace as ws
from orchestrator.providers.mock import MockProvider

PROJECT = """version: 1
architect:
  provider: mock
implementer:
  provider: mock
budgets:
  architect: 20
%s"""

ROLE = "units_judge:\n  provider: mock\n  model:\n    family: small\n"

PLAN_ARGV = ("run", "architect", "--prompt", "x", "--output", ".ai/plan.md")

#: The judge's prompt starts with this; the architect's never does.
JUDGE_PROMPT = "Units judge."


class JudgeCase(IsolatedCase):
    """A mock architect and a mock judge, each answering with what the test sets."""

    role = ROLE

    def setUp(self):
        super().setUp()
        run_cli("config", "setup", "--defaults")
        self.write(".dev-orchestra.yaml", PROJECT % self.role)
        self.workspace = self.cli_workspace()
        self.architect_text = PLAN_NONE
        self.judge_text = answer(*ABC)
        #: Raised from the judge's provider run, when set.
        self.judge_error: Optional[BaseException] = None
        #: Added to the environment of the architect's runs only.
        self.architect_env: Dict[str, str] = {}
        self.judge_prompts: List[str] = []
        self.architect_prompts: List[str] = []
        original = MockProvider.run

        def routed(provider, prompt, *args, **kwargs):
            judge = prompt.startswith(JUDGE_PROMPT)
            if judge:
                self.judge_prompts.append(prompt)
                if self.judge_error is not None:
                    raise self.judge_error
            else:
                self.architect_prompts.append(prompt)
            reply = self.judge_text if judge else self.architect_text
            extra = {} if judge else self.architect_env
            with mock.patch.dict(os.environ, {"DEV_ORCHESTRA_MOCK_RESPONSE": reply, **extra}):
                return original(provider, prompt, *args, **kwargs)

        self.enterContext(mock.patch.object(MockProvider, "run", routed))
        self.enterContext(mock.patch.object(units_mod, "known_files", return_value=KNOWN))

    def plan(self) -> str:
        return read_file(self.workspace.plan_path)

    def records(self) -> List[Dict[str, Any]]:
        return self.workspace.read_state().get(units_judge.STATE_KEY) or []

    def events(self, stage: str) -> List[Dict[str, Any]]:
        return [e for e in self.workspace.read_state().get("events") or [] if e.get("stage") == stage]

    def start_job(self, job_id: str = "w-1") -> str:
        jobs_mod.write_job(self.workspace, {"id": job_id, "stage": "architect", "status": "running"})
        return jobs_mod.job_path(self.workspace, job_id)

    def run_architect(self, *extra: str):
        return run_cli(*PLAN_ARGV, *extra)

    def next_step(self) -> Any:
        """``status``'s verdict and what it says comes next, and the report's revision count."""
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        step = {
            "verdict": data["verdict"],
            "reasons": data["reasons"],
            "design_review": data["design_review"],
            "design_approval": data["design_approval"]["state"],
        }
        code, out, err = run_cli("optimization", "report", "--json")
        self.assertEqual(code, 0, err)
        return step, json.loads(out)["architect_revisions"]["attempts"]


class TestJudgedWrite(JudgeCase):
    def test_judged_text_reaches_save_output(self):
        calls: List[Dict[str, Any]] = []
        real = cli_run._save_output

        def spying(role, path, result, text=None):
            calls.append({"path": path, "text": text, "stdout": result.stdout})
            return real(role, path, result, text=text)

        with mock.patch.object(cli_run, "_save_output", spying):
            code, _, err = self.run_architect()
        self.assertEqual(code, 0, err)
        # One write, carrying the judge's text: _report_outcome did not write again.
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0]["stdout"], PLAN_NONE)
        self.assertNotEqual(calls[0]["text"], PLAN_NONE)
        self.assertEqual(self.plan(), calls[0]["text"])
        self.assertEqual([u.name for u in units_mod.parse(self.plan())], ["u-a", "u-b", "u-c"])
        self.assertIn("note: units judge", err)
        self.assertEqual(read_file(units_judge.architect_copy_path(self.workspace)), PLAN_NONE)
        record = self.records()[-1]
        self.assertEqual((record["outcome"], record["plan_written"], record["used"]), ("applied", True, True))

    def test_detached_job_finishes_after_judged_plan(self):
        job_file = self.start_job()
        seen: List[Dict[str, Any]] = []
        finish = jobs_mod.finish

        def watching(path, status, *args, **kwargs):
            seen.append({"status": status, "plan": read_file(self.workspace.plan_path)})
            return finish(path, status, *args, **kwargs)

        with mock.patch.object(jobs_mod, "finish", watching):
            code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 0, err)
        self.assertEqual([item["status"] for item in seen], ["succeeded"])
        self.assertIn("units:", seen[0]["plan"])
        self.assertEqual([u.name for u in units_mod.parse(seen[0]["plan"])], ["u-a", "u-b", "u-c"])

    def test_job_detail_has_units_judge_summary(self):
        job_file = self.start_job()
        code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 0, err)
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        self.assertEqual(
            job["units_judge"], {"status": "ok", "used": True, "outcome": "applied", "plan_written": True}
        )
        code, out, err = run_cli("jobs", "wait", "w-1", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["units_judge"]["outcome"], "applied")
        code, out, err = run_cli("jobs", "show", "w-1", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "succeeded")

    def test_foreground_json_has_units_judge_summary(self):
        code, out, err = self.run_architect("--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(
            payload["units_judge"], {"status": "ok", "used": True, "outcome": "applied", "plan_written": True}
        )
        self.assertNotIn("output_written", payload)

    def test_resume_is_judged_with_previous_split(self):
        self.assertEqual(self.run_architect()[0], 0)
        self.assertEqual(len(self.judge_prompts), 1)
        self.write("resume.md", "Revise: findings only.\n")
        self.write("fresh.md", "Revise the plan.\n")
        self.architect_text = PLAN_NONE + "\nRevised.\n"
        code, _, err = run_cli(
            "run",
            "architect",
            "--prompt-file",
            "fresh.md",
            "--output",
            ".ai/plan.md",
            "--resume",
            "--resume-prompt-file",
            "resume.md",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.judge_prompts), 2)
        self.assertIn(
            "u-a", self.judge_prompts[1].split("Previous split", 1)[1].split("Files to Modify", 1)[0]
        )
        self.assertTrue(self.records()[-1]["resumed"])
        self.assertEqual(len(self.events("architect")), 2)

    def test_status_next_step_unchanged_by_judge(self):
        # The same architect run without a judge first, then with one.
        self.write(".dev-orchestra.yaml", PROJECT % "")
        self.assertEqual(self.run_architect()[0], 0)
        unjudged = self.next_step()
        os.remove(self.workspace.state_path)
        self.write(".dev-orchestra.yaml", PROJECT % self.role)
        self.assertEqual(self.run_architect()[0], 0)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.next_step(), unjudged)
        # One plan-writing architect run: the initial design, no revision.
        self.assertEqual(unjudged[1], 0)


class TestNotJudged(JudgeCase):
    def assert_not_judged(self, *argv: str) -> None:
        code, _, err = run_cli(*argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.judge_prompts, [], err)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.events("units_judge"), [])

    def test_non_plan_output_not_judged(self):
        self.assert_not_judged("run", "architect", "--prompt", "x", "--output", "elsewhere.md")
        self.assertEqual(read_file(os.path.join(self.project, "elsewhere.md")), PLAN_NONE)

    def test_no_output_not_judged(self):
        self.assert_not_judged("run", "architect", "--prompt", "x")

    def test_questions_not_judged(self):
        self.assert_not_judged(
            "run", "architect", "--questions", "--prompt", "x", "--output", ".ai/questions.md"
        )

    def test_unit_not_judged(self):
        # Written to the workflow's plan, so only the --unit guard keeps the judge out.
        self.assert_not_judged("run", "architect", "--unit", "u-a", *PLAN_ARGV[2:])
        self.assertEqual(self.plan(), PLAN_NONE)

    def assert_refused_unjudged(self, old: str) -> None:
        """The usual refusal (exit 1), the plan as it was, and nothing of the judge's."""
        ws.write_text(self.workspace.plan_path, old)
        code, _, err = self.run_architect()
        self.assertEqual(code, 1, err)
        self.assertEqual(self.plan(), old)
        self.assertEqual(self.judge_prompts, [], err)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.events("units_judge"), [])
        self.assertFalse(os.path.exists(units_judge.architect_copy_path(self.workspace)))
        self.assertFalse(os.path.exists(self.workspace.plan_path + ".rejected"))

    def test_failed_architect_not_judged(self):
        self.architect_env = {"DEV_ORCHESTRA_MOCK_FAIL": "1"}
        self.assert_refused_unjudged("# Old plan\n")

    def test_architect_with_empty_stdout_not_judged(self):
        self.architect_text = "\n"
        self.assert_refused_unjudged("# Old plan\n")

    def test_unassigned_no_event(self):
        self.write(".dev-orchestra.yaml", PROJECT % "")
        order: List[str] = []
        finish = jobs_mod.finish
        real = cli_run._save_output

        def finishing(*args, **kwargs):
            order.append("finish")
            return finish(*args, **kwargs)

        def saving(*args, **kwargs):
            order.append("save")
            return real(*args, **kwargs)

        job_file = self.start_job()
        with (
            mock.patch.object(jobs_mod, "finish", finishing),
            mock.patch.object(cli_run, "_save_output", saving),
        ):
            code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.plan(), PLAN_NONE)
        self.assertEqual(self.records(), [])
        self.assertEqual(self.events("units_judge"), [])
        self.assertEqual(self.judge_prompts, [])
        # One write for every run, judged or not, and before the job finishes.
        self.assertEqual(order, ["save", "finish"])
        self.assertFalse(os.path.exists(units_judge.architect_copy_path(self.workspace)))
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        self.assertNotIn("units_judge", job)


class TestJudgeBreaks(JudgeCase):
    def test_judge_raises_keeps_architect_text_and_exit_code(self):
        with mock.patch.object(units_judge, "judge_plan", side_effect=RuntimeError("boom")):
            code, _, err = self.run_architect()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.plan(), PLAN_NONE)
        self.assertEqual(self.records()[-1]["status"], "failed")

    def test_keyboard_interrupt_in_judge_keeps_architect_text_and_still_cancels(self):
        # The architect's plan, the record and the job are written first; then
        # the interrupt goes on, so the command exits 130 as Ctrl+C always does.
        self.judge_error = KeyboardInterrupt()
        job_file = self.start_job()
        code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 130, err)
        self.assertEqual(self.plan(), PLAN_NONE)
        record = self.records()[-1]
        self.assertEqual(record["status"], "failed")
        self.assertIn("interrupted", record["problems"])
        self.assertFalse(record["used"])
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["units_judge"]["status"], "failed")

    def test_keyboard_interrupt_with_a_failed_write_still_reports_the_write(self):
        # The interrupt does not hide the failed write: the job fails naming
        # it, the sidecar holds the plan, the record is stored, then 130.
        self.judge_error = KeyboardInterrupt()
        job_file = self.start_job()
        with self.failing_writes(self.workspace.plan_path):
            code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 130, err)
        self.assertIn("error: could not write", err)
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        self.assertEqual(job["status"], "failed")
        self.assertIs(job["output_written"], False)
        self.assertIn("the architect run succeeded but writing", job["error"])
        self.assertEqual(read_file(job["rejected_file"]), PLAN_NONE)
        self.assertEqual(job["units_judge"]["outcome"], "not_written")
        record = self.records()[-1]
        self.assertEqual((record["status"], record["outcome"]), ("failed", "not_written"))
        self.assertIn("interrupted", record["problems"])
        self.assertEqual(ledger_mod.Ledger(self.workspace).in_flight(), {})

    def test_keyboard_interrupt_with_a_refused_write_still_reports_the_refusal(self):
        self.judge_error = KeyboardInterrupt()
        job_file = self.start_job()
        refusal = cli_run._Refused("error: refused for the test", rejected_file="kept.rejected")
        with mock.patch.object(cli_run, "_save_output", return_value=refusal):
            code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 130, err)
        self.assertIn("error: refused for the test", err)
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        # The run itself succeeded; the job says the write was refused.
        self.assertEqual(job["status"], "succeeded")
        self.assertIs(job["output_written"], False)
        self.assertEqual(job["rejected_file"], "kept.rejected")
        self.assertEqual(job["units_judge"]["outcome"], "not_written")
        record = self.records()[-1]
        self.assertEqual((record["status"], record["outcome"]), ("failed", "not_written"))
        self.assertFalse(record["plan_written"])

    def test_keyboard_interrupt_without_output_finishes_the_job_and_cancels(self):
        # No --output, so nothing is written and no record kept; the job is
        # still finished before the interrupt goes on.
        self.judge_error = KeyboardInterrupt()
        job_file = self.start_job()
        with mock.patch.object(cli_run, "_judge_applies", return_value=True):
            code, _, err = run_cli("run", "architect", "--prompt", "x", "--job-file", job_file)
        self.assertEqual(code, 130, err)
        self.assertEqual(len(self.judge_prompts), 1)
        self.assertEqual(self.records(), [])
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        self.assertEqual(job["status"], "succeeded")
        self.assertNotIn("units_judge", job)
        self.assertNotIn("output_written", job)
        self.assertEqual(ledger_mod.Ledger(self.workspace).in_flight(), {})

    def test_an_ordinary_judge_failure_is_not_handed_back_as_an_interrupt(self):
        loaded = mock.Mock()
        loaded.units_judge_spec.return_value = {"provider": "mock"}
        run = mock.Mock()
        run.args.resume = False
        attempt = mock.Mock()
        attempt.result.stdout = PLAN_NONE
        for raised, handed_back in ((RuntimeError("boom"), False), (KeyboardInterrupt(), True)):
            with self.subTest(raised=type(raised).__name__):
                with mock.patch.object(units_judge, "judge_plan", side_effect=raised):
                    judged, interrupt = cli_run._judge(run, attempt, loaded)
                assert judged is not None
                self.assertEqual(judged[0], PLAN_NONE)
                self.assertIs(interrupt, raised if handed_back else None)
                record = judged[1]
                self.assertEqual(record.status, "failed")
                # A crash says what failed; only Ctrl+C reads "interrupted".
                expected = "interrupted" if handed_back else "RuntimeError: boom"
                self.assertEqual(record.problems, [expected])
                self.assertIn("units judge failed: %s;" % expected, record.note)

    def test_failed_judge_leaves_plan_as_written(self):
        self.judge_text = "not json at all"
        code, _, err = self.run_architect()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.plan(), PLAN_NONE)
        self.assertEqual(self.records()[-1]["status"], "unparsed")
        self.assertEqual(read_file(units_judge.architect_copy_path(self.workspace)), PLAN_NONE)

    def test_write_failure_after_applied_not_recorded_applied(self):
        plan_path = os.path.normcase(os.path.realpath(self.workspace.plan_path))
        real = ws.write_text

        def failing(path, text):
            if os.path.normcase(os.path.realpath(path)) == plan_path:
                raise OSError("disk full")
            return real(path, text)

        job_file = self.start_job()
        with mock.patch.object(ws, "write_text", failing):
            code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 1, err)
        self.assertIn("error: could not write", err)
        self.assertIn("disk full", err)
        record = self.records()[-1]
        self.assertEqual(record["outcome"], "not_written")
        self.assertFalse(record["plan_written"])
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        self.assertEqual(job["status"], "failed")
        self.assertIs(job["output_written"], False)
        self.assertEqual(os.path.normcase(os.path.realpath(job["output_target"])), plan_path)
        shown = jobs_mod.render(job)
        self.assertIn("was not updated (writing it failed)", shown)
        self.assertNotIn("nothing usable", shown)
        # The sidecar holds what would have been written: the judged plan.
        sidecar = read_file(job["rejected_file"])
        self.assertNotEqual(sidecar, PLAN_NONE)
        self.assertEqual([u.name for u in units_mod.parse(sidecar)], ["u-a", "u-b", "u-c"])
        self.assertIn("the architect run succeeded but writing", job["error"])

    def test_write_failure_foreground_json(self):
        plan_path = os.path.normcase(os.path.realpath(self.workspace.plan_path))
        real = ws.write_text

        def failing(path, text):
            if os.path.normcase(os.path.realpath(path)) == plan_path:
                raise OSError("disk full")
            return real(path, text)

        with mock.patch.object(ws, "write_text", failing):
            code, out, _ = self.run_architect("--json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertIs(payload["output_written"], False)
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["units_judge"]["outcome"], "not_written")
        self.assertEqual(os.path.normcase(os.path.realpath(payload["output_target"])), plan_path)
        self.assertEqual(
            os.path.normcase(os.path.realpath(payload["rejected_file"])), plan_path + ".rejected"
        )
        sidecar = read_file(payload["rejected_file"])
        self.assertEqual([u.name for u in units_mod.parse(sidecar)], ["u-a", "u-b", "u-c"])

    def failing_writes(self, *paths: str):
        """``ws.write_text`` raising for each of ``paths``, and writing everything else."""
        refused = {os.path.normcase(os.path.realpath(path)) for path in paths}
        real = ws.write_text

        def failing(path, text):
            if os.path.normcase(os.path.realpath(path)) in refused:
                raise OSError("disk full")
            return real(path, text)

        return mock.patch.object(ws, "write_text", failing)

    def test_write_failure_with_no_sidecar_either(self):
        plan_path = self.workspace.plan_path
        job_file = self.start_job()
        with self.failing_writes(plan_path, plan_path + ".rejected"):
            code, _, err = self.run_architect("--job-file", job_file)
        self.assertEqual(code, 1, err)
        self.assertIn("error: could not write", err)
        self.assertIn("could not be kept", err)
        self.assertFalse(os.path.exists(plan_path + ".rejected"))
        self.assertEqual(self.records()[-1]["outcome"], "not_written")
        job = jobs_mod.read_job(self.workspace, "w-1")
        assert job is not None
        self.assertEqual(job["status"], "failed")
        self.assertIs(job["output_written"], False)
        self.assertIsNone(job["rejected_file"])

    def test_write_failure_with_no_sidecar_foreground_json(self):
        plan_path = self.workspace.plan_path
        with self.failing_writes(plan_path, plan_path + ".rejected"):
            code, out, _ = self.run_architect("--json")
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "failed")
        self.assertIs(payload["output_written"], False)
        self.assertIsNone(payload["rejected_file"])
        self.assertEqual(payload["units_judge"]["outcome"], "not_written")

    def test_store_failure_only_warns(self):
        with mock.patch.object(units_judge, "store", side_effect=RuntimeError("state locked")):
            code, _, err = self.run_architect()
        self.assertEqual(code, 0, err)
        self.assertIn("warning: could not store the units judge's record: state locked", err)
        self.assertEqual([u.name for u in units_mod.parse(self.plan())], ["u-a", "u-b", "u-c"])
        self.assertEqual(self.records(), [])

    def test_architect_copy_failure_only_warns(self):
        with self.failing_writes(units_judge.architect_copy_path(self.workspace)):
            code, _, err = self.run_architect()
        self.assertEqual(code, 0, err)
        self.assertIn("warning: could not keep the architect's own plan: disk full", err)
        self.assertEqual([u.name for u in units_mod.parse(self.plan())], ["u-a", "u-b", "u-c"])
        self.assertEqual(self.records()[-1]["outcome"], "applied")


@unittest.skipUnless(has_git(), "needs git")
class TestImplementerInPlace(unit_runs.UnitRunCase):
    def end_flags(self) -> List[Any]:
        return [event.get("in_place") for event in self.implementer_events() if event.get("unit")]

    def test_implementer_unit_end_event_has_in_place_false_in_a_worktree(self):
        self.approve(unit_runs.PAIR)
        self.edits = {"a.py": "A = 1\n"}
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.end_flags(), [False])

    def test_implementer_unit_end_event_has_in_place_true_for_a_chain(self):
        self.approve(unit_runs.CHAIN)
        self.edits = {"a.py": "A = 1\n"}
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.end_flags(), [True])


if __name__ == "__main__":
    unittest.main()
