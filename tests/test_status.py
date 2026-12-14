"""``status`` and ``jobs list|show|cancel``: reads that never write.

``jobs wait`` and its exits are P9's, in ``test_commands`` and ``test_stage_worker``.
"""

from __future__ import annotations

import json
import os
import unittest

from helpers import CliCase, run_cli

from orchestra import cast as cast_mod
from orchestra import home_state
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
        self.assertEqual(data["approval"]["require_approval"], "auto (read as true)")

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
        with home_state.holding_live(store, "architect", self.workspace().workflow):
            out = self.status()
        self.assertIn("SCOPE STOP: %s" % home_state.STOP_KINDS[0], out)
        self.assertIn("live run: architect (pid %d)" % os.getpid(), out)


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


if __name__ == "__main__":
    unittest.main()
