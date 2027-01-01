"""The stage worker: a detached stage runs only as the stage the foreground let start.

Each detached command is started through the CLI with the spawn replaced, and
the worker it would have started is run in this process on the job's own argv.
A refusal marks the job failed with ``stage_exit`` and runs no seat; a stage
that ran records its own exit, and ``jobs wait`` exits with it.
"""

from __future__ import annotations

import contextlib
import copy
import io
import os
import sys
import types
import unittest
from typing import Any, Dict, List, Tuple
from unittest import mock

from helpers import CliCase, run_cli

from orchestra import cast as cast_mod
from orchestra import (
    casting,
    home_state,
    pipeline,
    proposal_view,
    stage_context,
    stage_detach,
    stages_design,
    worker,
)
from orchestra import jobs as jobs_mod
from orchestra import workspace as ws

QUESTION = """## Question
- Topic: Existing orders
- Question: Should orders placed before this change get a channel?
- Why it matters: decides whether the migration needs a backfill step
- Option A: Leave them empty
- Option B: Backfill them as "web"
- Recommended: B -- almost every older order came from the web shop
"""

PLAN = "# Plan\n\n## Proposed Change\nAdd a column.\n"


class _Spawned:
    """Stands in for the worker process ``jobs.start`` spawns; starts nothing.

    Its pid is this process's own, which is alive and is where the worker then
    runs: a made-up pid is gone on most machines, and the job would be read
    back as abandoned before the worker ever saw it.
    """

    def __init__(self, command: List[str], **_: Any) -> None:
        self.pid = os.getpid()


class StageWorkerCase(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.reply("questioner", QUESTION)
        self.reply("architect", PLAN)
        self.reply("design_reviewer", "NO_FINDINGS\n")
        self.start()

    def detach(self, *argv: str) -> Dict[str, Any]:
        """Run ``argv --detach`` with the spawn replaced; the job it recorded."""
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        before = len(self.traced())
        known = {job["id"] for job in jobs_mod.list_jobs(self.workspace())}
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            code, out, err = run_cli(*argv, "--detach")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.traced()), before, "the foreground ran a seat")
        found = [job for job in jobs_mod.list_jobs(self.workspace()) if job["id"] not in known]
        self.assertEqual(len(found), 1)
        return found[0]

    def run_worker(self, job: Dict[str, Any]) -> Tuple[int, str]:
        """The worker on the job's own argv, in this process, with no SIGTERM handler installed."""
        err = io.StringIO()
        with (
            contextlib.redirect_stderr(err),
            mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
            mock.patch.dict(os.environ),
        ):
            code = worker.main(list(job["command"]), root=self.project)
        return code, err.getvalue()

    def job_file(self, job: Dict[str, Any]) -> str:
        return jobs_mod.job_path(self.workspace(), str(job["id"]))

    def edit_job(self, job: Dict[str, Any], **fields: Any) -> None:
        record = ws.read_json(self.job_file(job), {})
        record.update(fields)
        ws.write_json(self.job_file(job), record)

    def recorded(self, job: Dict[str, Any]) -> Dict[str, Any]:
        found = jobs_mod.read_job(self.workspace(), str(job["id"]))
        assert found is not None
        return found

    def assert_refused(self, job: Dict[str, Any], said: str, stage_exit: int = 2) -> None:
        before_state = self.state_bytes()
        before_trace = len(self.traced())
        code, err = self.run_worker(job)
        self.assertEqual(code, stage_exit, err)
        record = self.recorded(job)
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["stage_exit"], stage_exit)
        self.assertIn(said, record["error"])
        self.assertEqual(len(self.traced()), before_trace, "a seat ran")
        self.assertEqual(self.state_bytes(), before_state, "state.json changed")
        self.assertEqual(run_cli("jobs", "wait", str(job["id"]), "--timeout", "0")[0], stage_exit)


class TestItRunsTheStage(StageWorkerCase):
    def test_a_detached_question_round_exits_6_through_jobs_wait(self):
        job = self.detach("questions", "ask")
        self.assertEqual(job["stage_run"]["stage"], "questions ask")
        self.assertEqual(job["command"][:3], [worker.COMMAND, worker.STAGE_FLAG, "questions ask"])
        code, err = self.run_worker(job)
        self.assertEqual(code, 6, err)
        record = self.recorded(job)
        self.assertEqual((record["status"], record["stage_exit"]), ("failed", 6))
        self.assertIn("Q1", ws.read_text(str(record["output_file"])))
        code, out, _ = run_cli("jobs", "wait", str(job["id"]))
        self.assertEqual(code, 6)
        self.assertIn("Q1", out)

    def test_a_detached_design_and_review_succeed(self):
        run_cli("questions", "ask")
        run_cli("questions", "answer", "Q1", "--option", "A")
        job = self.detach("design")
        self.assertIsNone(job["stage_run"]["plan_sha256"])
        self.assertEqual(self.run_worker(job)[0], 0)
        self.assertEqual(self.recorded(job)["stage_exit"], 0)
        self.assertEqual(ws.read_text(self.workspace().plan_path), PLAN)
        job = self.detach("design", "review")
        self.assertTrue(job["stage_run"]["plan_sha256"])
        self.assertEqual(self.run_worker(job)[0], 0)
        code, out, err = run_cli("jobs", "wait", str(job["id"]))
        self.assertEqual(code, 0, out + err)
        self.assertEqual([line.get("role") for line in self.traced()][-2:], ["design_reviewer"] * 2, out)

    def test_review_deadline_counts_the_bench_security_seat(self):
        """With ``review.parallel: false``: the round may add the seat, so the job has time for it."""
        ctx = stage_context.open_context(self.project, self.workspace().workflow)
        store = home_state.open_store(self.project)
        self.assertIs(ctx.loaded.review_settings()["parallel"], False)

        def seats_timed() -> float:
            bound = stage_detach.job_seconds(ctx, "review", {})
            one = pipeline.run_seconds(ctx.loaded, "review")
            assert bound is not None and one is not None
            return (bound - jobs_mod.DEADLINE_SLACK_SECONDS) / (one * pipeline.RUNS_PER_SEAT)

        cast = cast_mod.load(ctx.workspace, store)
        self.assertEqual(len(cast_mod.seats(cast, "review")), 3)
        self.assertEqual(seats_timed(), 4)
        # Seated, it is counted once; with none to add, not at all.
        seated = copy.deepcopy(cast)
        self.assertTrue(casting.add_seat(seated, "review", "security", "rule:high-risk-path", True))
        sha = cast_mod.replace(ctx.workspace, store, seated, cast_mod.sha_of(cast))
        self.assertEqual(seats_timed(), 4)
        refused = copy.deepcopy(cast)
        refused["bench"]["review"]["security"] = {"refused": "no vendor for it"}
        cast_mod.replace(ctx.workspace, store, refused, sha)
        self.assertEqual(seats_timed(), 3)


class TestRefusals(StageWorkerCase):
    def test_a_writing_mode_and_role_on_the_single_run_route_is_still_refused(self):
        workspace = self.workspace()
        argv = [
            worker.COMMAND,
            "--mode",
            "implement",
            "--provider",
            "mock",
            "--role",
            "implementer",
            "--prompt-file",
            jobs_mod.PROMPT_FILE,
            "--job-file",
            jobs_mod.JOB_FILE,
        ]
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            job = jobs_mod.start(workspace, "implement", argv, prompt="go")
        code, err = self.run_worker(job)
        self.assertEqual(code, 2, err)
        record = self.recorded(job)
        self.assertEqual(record["status"], "failed")
        self.assertIn("mode 'implement' is refused", record["error"])
        self.assertEqual(self.traced(), [])

    def test_a_stage_with_no_stage_run(self):
        job = self.detach("questions", "ask")
        record = ws.read_json(self.job_file(job), {})
        record.pop("stage_run")
        ws.write_json(self.job_file(job), record)
        self.assert_refused(job, "no stage_run")

    def test_a_stage_run_for_another_stage(self):
        job = self.detach("questions", "ask")
        self.edit_job(job, stage_run=dict(job["stage_run"], stage="design"))
        self.assert_refused(job, "is for 'design'")

    def test_a_cast_sha_that_differs(self):
        job = self.detach("questions", "ask")
        self.edit_job(job, stage_run=dict(job["stage_run"], cast_sha256="0" * 64))
        self.assert_refused(job, "the cast is not the one")

    def test_a_cast_edited_after_the_detach(self):
        job = self.detach("questions", "ask")
        path = cast_mod.cast_path(self.workspace())
        ws.write_json(path, dict(ws.read_json(path, {}), written_by="edited"))
        self.assert_refused(job, "cast.json")

    def test_the_plan_edited_between_the_detach_and_the_worker(self):
        run_cli("questions", "ask")
        run_cli("questions", "answer", "Q1", "--option", "A")
        self.assertEqual(run_cli("design")[0], 0)
        job = self.detach("design", "review")
        ws.write_text(self.workspace().plan_path, PLAN + "\nOne more line.\n")
        self.assert_refused(job, "the plan changed")

    def test_a_gate_that_now_refuses(self):
        job = self.detach("questions", "ask")
        store = home_state.open_store(self.project)
        home_state.record_stop(store, home_state.STOP_KINDS[0], self.workspace().workflow, "x")
        self.assert_refused(job, "scope stop", stage_exit=10)

    def test_a_prompt_that_is_not_the_stage(self):
        job = self.detach("questions", "ask")
        ws.write_text(str(job["prompt_file"]), '{"stage": "design", "args": {}}')
        self.assert_refused(job, "the prompt file does not hold")

    def test_an_extra_argument(self):
        job = self.detach("questions", "ask")
        argv = [*job["command"], "--model", "x"]
        self.edit_job(job, command=argv)
        job = dict(job, command=argv)
        self.assert_refused(job, "bad stage worker arguments")

    def test_a_stage_that_does_not_run_detached(self):
        """``--stage accept``, though the job's own argv says so, is refused."""
        job = self.detach("questions", "ask")
        argv = [worker.COMMAND, worker.STAGE_FLAG, "accept", *job["command"][3:]]
        self.edit_job(job, command=argv)
        self.assert_refused(dict(job, command=argv), "'accept' is not a stage that runs detached")


class TestForgedRecordsOnBothRoutes(StageWorkerCase):
    """The same forged job records are refused by the stage route and the single-run route.

    ``worker.check_job`` is what both routes check first: a record whose
    command is not the worker's argv, whose prompt file is not the one its argv
    names, whose output file is outside its own jobs directory, or whose cwd is
    neither the root nor its worktree runs nothing on either route.
    """

    FORGERIES = (
        ("argv", "the worker's arguments are not the command its job recorded"),
        ("prompt", "the prompt file is not the one the job recorded"),
        ("output", "the output file is not in the job's own jobs directory"),
        ("placement", "neither the workspace root nor the job's worktree"),
    )

    def single_run(self) -> Dict[str, Any]:
        """A reading single run's job, as ``jobs.start`` records one, with the spawn replaced."""
        argv = [
            worker.COMMAND,
            "--mode",
            "plan",
            "--provider",
            "mock",
            "--prompt-file",
            jobs_mod.PROMPT_FILE,
            "--job-file",
            jobs_mod.JOB_FILE,
        ]
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            return jobs_mod.start(self.workspace(), "plan", argv, prompt="plan it")

    def forge(self, job: Dict[str, Any], kind: str) -> None:
        elsewhere = os.path.join(self.tmp, "elsewhere")
        if kind == "argv":
            self.edit_job(job, command=[*job["command"][:-1], os.path.join(elsewhere, "job.json")])
        elif kind == "prompt":
            self.edit_job(job, prompt_file=os.path.join(elsewhere, "prompt.txt"))
        elif kind == "output":
            self.edit_job(job, output_file=os.path.join(elsewhere, "output.txt"))
        else:
            self.edit_job(job, cwd=elsewhere)

    def test_each_forgery_is_refused_by_both_routes(self):
        for kind, said in self.FORGERIES:
            for route in ("stage", "single run"):
                with self.subTest(forgery=kind, route=route):
                    job = self.detach("questions", "ask") if route == "stage" else self.single_run()
                    self.forge(job, kind)
                    if route == "stage":
                        self.assert_refused(job, said)
                        continue
                    before = len(self.traced())
                    code, err = self.run_worker(job)
                    self.assertEqual(code, 2, err)
                    record = self.recorded(job)
                    self.assertEqual(record["status"], "failed")
                    self.assertIn(said, record["error"])
                    self.assertEqual(len(self.traced()), before, "a seat ran")

    def test_the_unforged_single_run_still_runs(self):
        """The control: the single-run job above is refused for its forgery, not for being a single run."""
        job = self.single_run()
        code, err = self.run_worker(job)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded(job)["status"], "succeeded")


class TestHowTheStageEnded(StageWorkerCase):
    """The outcomes that are not a refusal are recorded on the job, never left running."""

    def run_with(self, handler) -> Tuple[int, Dict[str, Any]]:
        job = self.detach("questions", "ask")
        with mock.patch.dict(stages_design.DETACHABLE, {"questions ask": ("questions_ask", handler)}):
            code, _said = self.run_worker(job)
        return code, self.recorded(job)

    def test_a_handler_that_raises(self):
        def boom(ctx, detach):
            print("half an answer")
            raise RuntimeError("boom")

        code, record = self.run_with(boom)
        self.assertEqual(code, 1)
        self.assertEqual((record["status"], record["stage_exit"]), ("failed", 1))
        self.assertEqual(record["error"], "RuntimeError: boom")
        self.assertEqual(run_cli("jobs", "wait", str(record["id"]))[0], 1)

    def test_a_view_that_cannot_be_built_proposes_nothing(self):
        for broken in (False, True):
            with self.subTest(broken=broken):
                run_cli("design")
                job = self.detach("design", "review")
                failing = mock.patch.object(proposal_view, "proposal_view", side_effect=OSError("locked"))
                with failing if broken else contextlib.nullcontext():
                    code, said = self.run_worker(job)
                self.assertEqual((code, "locked" in said), (0, broken))
                allowed = ws.read_json(self.workspace().next_path, {})["allowed"]
                self.assertEqual(bool(allowed), not broken)
                self.reply("architect", PLAN + "More.\n")

    def test_a_non_zero_exit_carries_its_stderr(self):
        def spent(ctx, detach):
            print("budget spent: architect_questions", file=sys.stderr)
            return 3

        code, record = self.run_with(spent)
        self.assertEqual(code, 3)
        self.assertEqual((record["status"], record["stage_exit"]), ("failed", 3))
        self.assertEqual(record["stderr"], "budget spent: architect_questions")
        self.assertEqual(record["error"], "budget spent: architect_questions")

    def test_a_job_another_worker_claimed_runs_nothing(self):
        job = self.detach("questions", "ask")
        called: List[str] = []
        with (
            mock.patch.object(jobs_mod, "claim", side_effect=jobs_mod.ClaimRefused("held by pid 1")),
            mock.patch.dict(
                stages_design.DETACHABLE,
                {"questions ask": ("questions_ask", lambda c, d: called.append("x"))},
            ),
        ):
            code, err = self.run_worker(job)
        self.assertEqual(code, 2, err)
        self.assertIn("nothing was run", err)
        self.assertEqual(called, [])
        self.assertEqual(self.traced(), [])


if __name__ == "__main__":
    unittest.main()
