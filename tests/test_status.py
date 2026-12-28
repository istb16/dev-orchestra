"""``status`` and ``jobs list|show|cancel``: reads that never write.

``jobs wait`` and its exits are P9's, in ``test_commands`` and ``test_stage_worker``.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from helpers import CliCase, run_cli

from orchestra import cast as cast_mod
from orchestra import config as config_mod
from orchestra import home_state, stop_kinds
from orchestra import jobs as jobs_mod
from orchestra import status as status_mod
from orchestra import workspace as ws

PLAN = "# Plan\n\n## Proposed Change\nAdd a column.\n"


class TestStatus(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.reply("questioner", "No questions.\n")
        self.reply("architect", PLAN)
        self.reply("design_reviewer", "NO_FINDINGS\n")

    def status(self) -> str:
        before = self.state_bytes()
        code, out, err = run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.state_bytes(), before, "status wrote state.json")
        return out

    def test_no_workflow_exits_2(self):
        code, out, err = run_cli("status")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("start --request", err)

    def test_it_follows_the_design_half(self):
        self.start()
        out = self.status()
        self.assertIn("workflow: %s" % self.workspace().workflow, out)
        self.assertIn("design_review", out)
        self.assertIn("mock/", out)
        self.assertIn("done: start (ok)", out)
        self.assertIn("design review: round 0 of 2", out)
        self.assertIn("plan approval: no-plan", out)
        self.assertEqual(run_cli("questions", "ask")[0], 0)
        self.assertEqual(run_cli("design")[0], 0)
        self.assertEqual(run_cli("design", "review")[0], 0)
        out = self.status()
        self.assertIn("architect (ok)", out)
        self.assertIn("design review: round 1 of 2", out)
        self.assertIn("plan approval: pending", out)
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["design_review"]["iteration"], 1)
        self.assertIs(data["design_review"]["reviewed_current_plan"], True)
        self.assertNotIn("require_approval", data["approval"])

    def test_a_cast_that_does_not_load_is_said(self):
        self.start()
        path = cast_mod.cast_path(self.workspace())
        ws.write_json(path, dict(ws.read_json(path, {}), tier="edited"))
        out = self.status()
        self.assertIn("cast: does not load", out)

    def test_a_scope_stop_and_a_live_run_are_said(self):
        self.start()
        store = home_state.open_store(self.project)
        home_state.record_stop(store, home_state.STOP_KINDS[0], self.workspace().workflow, "x")
        workspace = self.workspace()
        with home_state.holding_live(
            store, "architect", workspace.workflow, self.project, workspace.container
        ):
            out = self.status()
        self.assertIn("SCOPE STOP: %s" % home_state.STOP_KINDS[0], out)
        self.assertIn("live run: architect (pid %d)" % os.getpid(), out)

    def test_a_fix_stop_and_a_missing_callers_scope_are_said(self):
        """T5: the workflow's own stop with its report, and the scope the last round went without."""
        self.start()
        workspace = self.workspace()
        state = workspace.read_state()
        state["fix_stop"] = {"kind": "unreviewed-fix", "report": "x/fix-check.md", "round": 1}
        workspace.write_state(state)
        ws.write_json(workspace.scope_path, {"schema": 1, "status": "failed", "reason": "boom"})
        out = self.status()
        self.assertIn("FIX STOP: %s" % stop_kinds.FIX_STOP_NOTE % ("unreviewed-fix", "x/fix-check.md"), out)
        self.assertIn("callers scope: missing -- boom", out)
        data = json.loads(run_cli("status", "--json")[1])
        self.assertEqual(data["fix_stop"], state["fix_stop"])
        self.assertIsNone(data["fix_check"])
        self.assertEqual(
            data["scope"],
            {
                "status": "failed",
                "reason": "boom",
                "source": "frozen",
                "entries": 0,
                "cut": 0,
                "used_chars": None,
                "file": workspace.relative(workspace.scope_path),
            },
        )
        # A value that is no mapping is a stop all the same.
        workspace.write_state(dict(state, fix_stop="edited"))
        self.assertIn("FIX STOP: %s" % stop_kinds.FIX_STOP_NOTE % ("unknown", "its report"), self.status())

    def test_the_cast_shown_is_the_one_of_its_kind(self):
        """A range cast has a review alone: no other stage is asked for, and none is an error."""
        self.start()
        loaded = config_mod.load(self.project)
        found = cast_mod.resolve(loaded, self.workspace().workflow, cast_mod.Probe(), "range")
        self.assertEqual(found.problems, [])
        with mock.patch.object(cast_mod, "load", return_value=found.cast):
            data = json.loads(run_cli("status", "--json")[1])
            out = self.status()
        self.assertIsNone(data["cast_problem"])
        self.assertEqual(list(data["cast"]), ["review"])
        self.assertEqual(len(data["cast"]["review"]), 3)
        self.assertNotIn("implement", data["cast"])
        self.assertIn("review", out)


#: ``status --json``'s keys, in order: ``coverage`` sits after the code half (T3 PR 2).
STATUS_KEYS = [
    "workflow",
    "cast",
    "cast_problem",
    "casting",
    "diversity_notes",
    "fallback_allow",
    "done",
    "questions",
    "design_review",
    "approval",
    "code_review",
    "fix",
    "fix_check",
    "fix_stop",
    "scope",
    "coverage",
    "acceptance",
    "live_runs",
    "scope_stop",
    "running_jobs",
    "kept_fix_worktrees",
    "next",
    "records",
    "delegated_approvals",
]

NO_COVERAGE = {
    "round": "none",
    "change": "none",
    "unverified_since": None,
    "change_chars": None,
    "inline_chars": None,
}


class TestCoverage(CliCase):
    """What ``status`` says of the coverage each review's last report recorded (1.x ``review status``)."""

    def setUp(self) -> None:
        super().setUp()
        self.start()

    def report(self, data, design=False):
        workspace = self.workspace().design_review().ensure() if design else self.workspace()
        os.makedirs(os.path.dirname(workspace.consolidated_json_path), exist_ok=True)
        ws.write_json(workspace.consolidated_json_path, data)

    def status(self, *argv):
        code, out, err = run_cli("status", *argv)
        self.assertEqual(code, 0, err)
        return out

    def payload(self):
        return json.loads(self.status("--json"))

    def test_the_keys_of_each_payload(self):
        data = {"iteration": 1, "coverage": {"round": "complete", "change": "complete"}, "counts": {}}
        self.report(data)
        self.report(data, design=True)
        payload = self.payload()
        self.assertEqual(list(payload), STATUS_KEYS)
        self.assertEqual(list(payload["coverage"]), ["code", "design"])
        for stage in ("code", "design"):
            self.assertEqual(payload["coverage"][stage], data["coverage"])
        out = self.status()
        self.assertIn("code review coverage: round complete, change complete\n", out)
        self.assertIn("design review coverage: round complete, change complete\n", out)

    def test_no_report_is_the_one_real_none(self):
        coverage = self.payload()["coverage"]
        for stage in ("code", "design"):
            self.assertEqual(coverage[stage], NO_COVERAGE)
            self.assertEqual(list(coverage[stage]), list(NO_COVERAGE))
        self.assertIn("coverage: round none, change none\n", self.status())

    def test_a_report_from_before_coverage(self):
        self.report({"iteration": 1, "counts": {}, "coverage": "complete"})
        self.assertIsNone(self.payload()["coverage"]["code"])
        self.assertIn("coverage: not recorded -- this report predates it\n", self.status())


class TestJobs(CliCase):
    def job(self, **fields) -> str:
        workspace = self.workspace().ensure()
        job = {
            "id": jobs_mod.new_job_id("design"),
            "stage": "design",
            "started_at": ws.utcnow(),
            "container": workspace.container,
            "workflow": workspace.workflow,
        }
        job.update(fields)
        jobs_mod.write_job(workspace, job)
        return str(job["id"])

    def test_list_and_show(self):
        code, out, _ = run_cli("jobs", "list")
        self.assertEqual((code, out.strip()), (0, "No jobs recorded."))
        job_id = self.job(status="succeeded", finished_at=ws.utcnow(), stage_exit=0)
        code, out, _ = run_cli("jobs", "list")
        self.assertEqual(code, 0)
        self.assertIn(job_id, out)
        code, out, _ = run_cli("jobs", "show", job_id, "--json")
        self.assertEqual(json.loads(out)["stage_exit"], 0)
        self.assertEqual(run_cli("jobs", "show", "nope")[0], 2)

    def test_cancel(self):
        job_id = self.job(status="succeeded", finished_at=ws.utcnow())
        code, out, _ = run_cli("jobs", "cancel", job_id)
        self.assertEqual(code, 0)
        self.assertIn("SUCCEEDED", out)
        self.assertEqual(run_cli("jobs", "cancel", "nope")[0], 2)

    def test_job_exit(self):
        rows = (
            ({"status": "running"}, jobs_mod.EXIT_STILL_RUNNING),
            ({"status": "failed", "waited_out": True}, jobs_mod.EXIT_STILL_RUNNING),
            ({"status": "failed", "stage_exit": 3}, 3),
            ({"status": "succeeded", "stage_exit": 0}, 0),
            ({"status": "succeeded"}, 0),
            ({"status": "failed"}, 1),
            ({"status": "succeeded", "output_written": False}, 1),
        )
        for job, expected in rows:
            with self.subTest(job=job):
                self.assertEqual(status_mod.job_exit(job), expected)


class TestCoverageValues(unittest.TestCase):
    """``_coverage_line``: a coverage value the report may hold is shown, any other one is shown escaped."""

    def test_the_allowed_values_are_shown_as_they_are(self):
        line = status_mod._coverage_line("code review", {"round": "complete", "change": "none"})
        self.assertEqual(line, "code review coverage: round complete, change none")

    def test_an_escape_sequence_is_not_sent_to_the_terminal(self):
        line = status_mod._coverage_line("code review", {"round": "\x1b[2J", "change": "complete"})
        self.assertNotIn("\x1b", line)
        self.assertEqual(line, "code review coverage: round invalid (\\x1b[2J), change complete")

    def test_a_value_that_is_not_text_is_invalid(self):
        line = status_mod._coverage_line("code review", {"round": 5, "change": None})
        self.assertEqual(line, "code review coverage: round invalid (5), change invalid (None)")


if __name__ == "__main__":
    unittest.main()
