"""`progress.wait_seconds`, a wait ending early on a job turning stuck (#394), the job's deadline (T4)."""

from __future__ import annotations

import contextlib
import io
import time
import types
from typing import Any, Dict, List
from unittest import mock

from helpers import IsolatedCase

from orchestra import config as config_mod
from orchestra import config_common, pipeline
from orchestra import jobs as jobs_mod
from orchestra import status as status_mod
from orchestra import workspace as ws


def settings(block: Dict[str, Any]) -> config_common.Progress:
    """What ``block`` in a file comes to: its old keys are moved before anything reads it."""
    return config_common.progress_settings_of(config_mod.normalised({"progress": block}))


class TestDefaultWait(IsolatedCase):
    """The default wait a caller of ``jobs.wait`` reads from the ``progress`` block."""

    def test_off_defaults_to_540(self):
        self.assertEqual(settings({"updates": False}).wait_seconds, 540)

    def test_auto_keeps_interval(self):
        self.assertEqual(settings({}).wait_seconds, 180)
        self.assertEqual(settings({"interval_seconds": 60}).wait_seconds, 60)
        self.assertEqual(settings({"interval_seconds": 60, "updates": True}).wait_seconds, 60)

    def test_wait_seconds_wins_and_timeout_wins_over_it(self):
        self.assertEqual(settings({"wait_seconds": 300}).wait_seconds, 300)
        self.assertEqual(settings({"wait_seconds": 300, "updates": False}).wait_seconds, 300)

    def test_several_jobs_use_it_too(self):
        """One default for one job or several: the block has a single wait."""
        self.assertEqual(settings({"updates": False}).wait_seconds, 540)
        self.assertEqual(settings({"updates": False, "quiet_notice_seconds": 0}).wait_seconds, 540)

    def test_no_stuck_notice_hands_no_until(self):
        off = settings({"quiet_notice_seconds": 0})
        self.assertEqual((off.quiet_notice_seconds, off.wait_seconds), (0, 180))
        self.assertEqual(settings({}).quiet_notice_seconds, 600)


class TestSettings(IsolatedCase):
    def problems(self, progress: Dict[str, Any]) -> List[str]:
        data = config_mod.default_config()
        data["progress"] = progress
        return config_mod.validate(data)

    def test_validation_bounds(self):
        self.assertEqual(config_mod.default_config()["progress"]["wait_seconds"], 180)
        for value in (30, 540, 570, None):
            self.assertEqual(self.problems({"wait_seconds": value}), [], value)
        problem = "progress.wait_seconds: must be an integer from 30 to 570 or null"
        for value in (29, 571, 3600, 0, -1, True, "540", 540.0):
            self.assertEqual(self.problems({"wait_seconds": value}), [problem], value)

    def test_unusable_values_read_as_null(self):
        self.assertEqual(settings({}).wait_seconds, 180)
        self.assertEqual(settings({"wait_seconds": 29}).wait_seconds, 180)
        # Set, so no old key decides, and refused by ``validate``.
        self.assertEqual(settings({"updates": False, "wait_seconds": "x"}).wait_seconds, 180)
        self.assertEqual(settings({"updates": False, "wait_seconds": 60}).wait_seconds, 60)
        self.assertEqual(settings({"interval_seconds": 90, "wait_seconds": None}).wait_seconds, 90)


class TestUntil(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = self.cli_workspace()
        self.job = {"id": "a-1", "stage": "implementer", "status": "running", "started_at": ws.utcnow()}
        jobs_mod.write_job(self.workspace, self.job)

    def test_returns_early_when_job_turns_stuck(self):
        calls: List[str] = []

        def until(job: Dict[str, Any]) -> bool:
            calls.append(str(job.get("id")))
            return len(calls) >= 3

        begun = time.monotonic()
        job = jobs_mod.wait(self.workspace, "a-1", timeout=60, poll=0.01, until=until)
        self.assertLess(time.monotonic() - begun, 30)
        self.assertTrue(job.get("waited_out"))
        self.assertEqual(job.get("status"), "running")
        self.assertEqual(calls, ["a-1"] * 3)

        jobs_mod.write_job(self.workspace, dict(self.job, id="b-2"))
        found = jobs_mod.wait_many(
            self.workspace, ["a-1", "b-2"], timeout=60, poll=0.01, until=lambda job: job.get("id") == "b-2"
        )
        self.assertLess(time.monotonic() - begun, 30)
        self.assertEqual([job.get("waited_out") for job in found], [True, True])

    def test_a_long_poll_is_capped_while_until_watches(self):
        """``--poll 120`` still asks ``until`` every ``UNTIL_POLL_SECONDS``, in both waits."""
        slept: List[float] = []
        answers = iter([False, True])

        def until(job: Dict[str, Any]) -> bool:
            return next(answers)

        with mock.patch.object(jobs_mod.time, "sleep", side_effect=slept.append):
            job = jobs_mod.wait(self.workspace, "a-1", timeout=600, poll=120, until=until)
        self.assertTrue(job.get("waited_out"))
        self.assertEqual(slept, [jobs_mod.UNTIL_POLL_SECONDS])

        slept.clear()
        answers = iter([False, True])
        with mock.patch.object(jobs_mod.time, "sleep", side_effect=slept.append):
            jobs_mod.wait_many(self.workspace, ["a-1"], timeout=600, poll=120, until=until)
        self.assertEqual(slept, [jobs_mod.UNTIL_POLL_SECONDS])

    def test_without_until_the_poll_is_kept(self):
        clock = [1000.0]
        slept: List[float] = []

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            clock[0] += seconds

        with (
            mock.patch.object(jobs_mod.time, "sleep", side_effect=sleep),
            mock.patch.object(jobs_mod.time, "monotonic", side_effect=lambda: clock[0]),
        ):
            job = jobs_mod.wait(self.workspace, "a-1", timeout=300, poll=120)
        self.assertTrue(job.get("waited_out"))
        # Two full polls, then only what is left before the deadline.
        self.assertEqual(slept, [120, 120, 60])

    def test_a_finished_job_is_not_asked(self):
        jobs_mod.write_job(self.workspace, dict(self.job, status="succeeded", finished_at=ws.utcnow()))
        until = mock.Mock(return_value=True)
        job = jobs_mod.wait(self.workspace, "a-1", timeout=5, poll=0.01, until=until)
        self.assertNotIn("waited_out", job)
        until.assert_not_called()


class TestJobDeadline(IsolatedCase):
    """T4 2.7: with no ``--timeout``, ``jobs wait`` waits to the job's own deadline, not ``wait_seconds``."""

    def setUp(self) -> None:
        super().setUp()
        self.workspace = self.cli_workspace()
        self.loaded = config_mod.load(self.project)
        # What ``_wait_to_deadline`` reads of a context: the workspace and the configuration.
        self.ctx: Any = types.SimpleNamespace(workspace=self.workspace, loaded=self.loaded)

    def bound(self, run: float) -> float:
        """The bound of a job that records none, for one run deadline ``run``."""
        runs = pipeline.RUNS_PER_SEAT * jobs_mod.SEATS_ASSUMED
        return run * runs + jobs_mod.DEADLINE_SLACK_SECONDS

    def test_the_deadline_is_the_stage_runs_and_the_slack(self):
        """A job that records no bound (before T4) takes its stage's, from ``pipeline.run_seconds``."""
        for stage, role in (
            ("implement", "implementer"),
            ("unit", "implementer"),
            ("fix", "review_fixer"),
            ("design", "architect"),
            ("questions ask", "architect"),
        ):
            with self.subTest(stage=stage):
                base = config_mod.run_timeout(self.loaded, role).seconds
                self.assertEqual(pipeline.run_seconds(self.loaded, stage), base)
                self.assertEqual(
                    jobs_mod.job_deadline(self.loaded, {"stage_run": {"stage": stage}}), self.bound(base)
                )
        review = config_mod.review_timeout(self.loaded).seconds
        for stage in ("review", "design review"):
            with self.subTest(stage=stage):
                self.assertEqual(jobs_mod.job_deadline(self.loaded, {"stage": stage}), self.bound(review))
        for stage in ("test", "accept", "implementer", ""):
            with self.subTest(stage=stage):
                self.assertIsNone(pipeline.run_seconds(self.loaded, stage))
                self.assertEqual(
                    jobs_mod.job_deadline(self.loaded, {"stage": stage}),
                    self.bound(jobs_mod.FALLBACK_RUN_SECONDS),
                )
        with mock.patch.object(config_mod, "review_timeout", side_effect=ValueError("broken")):
            self.assertEqual(
                jobs_mod.job_deadline(self.loaded, {"stage": "review"}),
                self.bound(jobs_mod.FALLBACK_RUN_SECONDS),
            )
        self.assertGreater(
            jobs_mod.job_deadline(self.loaded, {"stage": "implement"}), settings({}).wait_seconds
        )

    def test_a_recorded_bound_and_a_run_timeout_are_kept_apart(self):
        """F10: ``deadline_seconds`` is the whole job's bound; ``timeout_seconds`` the run's, which the
        wait outlasts by the slack; a recorded bound wins over both."""
        review = config_mod.review_timeout(self.loaded).seconds
        self.assertEqual(jobs_mod.job_deadline(self.loaded, {jobs_mod.DEADLINE_KEY: 42}), 42.0)
        self.assertEqual(
            jobs_mod.job_deadline(self.loaded, {"timeout_seconds": 42}),
            42.0 + jobs_mod.DEADLINE_SLACK_SECONDS,
        )
        self.assertEqual(
            jobs_mod.job_deadline(self.loaded, {jobs_mod.DEADLINE_KEY: 7, "timeout_seconds": 42}), 7.0
        )
        for unusable in (0, -5, True, "60", None):
            with self.subTest(value=unusable):
                job = {"stage": "review", jobs_mod.DEADLINE_KEY: unusable, "timeout_seconds": unusable}
                self.assertEqual(jobs_mod.job_deadline(self.loaded, job), self.bound(review))

    def test_remaining_counts_from_the_jobs_start(self):
        job = {"id": "a-1", "stage": "implement", "status": "running", "started_at": ws.utcnow()}
        left = jobs_mod.remaining_seconds(self.loaded, job)
        self.assertLessEqual(left, jobs_mod.job_deadline(self.loaded, job))
        self.assertGreater(left, jobs_mod.job_deadline(self.loaded, job) - 60)
        old = dict(job, started_at="2000-01-01T00:00:00Z")
        self.assertEqual(jobs_mod.remaining_seconds(self.loaded, old), 0.0)

    def running(self, job_id: str, **fields: Any) -> Dict[str, Any]:
        job = {"id": job_id, "stage": "implement", "status": "running", "started_at": ws.utcnow()}
        job.update(fields)
        jobs_mod.write_job(self.workspace, job)
        return job

    def test_the_wait_goes_on_past_a_piece_and_ends_at_the_deadline(self):
        """Notes after each piece of ``wait_seconds``; the jobs as they stood at the deadline."""
        self.running("a-1")
        err = io.StringIO()
        begun = time.monotonic()
        with (
            mock.patch.object(jobs_mod, "remaining_seconds", return_value=1.2),
            contextlib.redirect_stderr(err),
        ):
            found, total = status_mod._wait_to_deadline(self.ctx, ["a-1"], False, 0.05, None, 1.0)
        self.assertLess(time.monotonic() - begun, 30)
        self.assertEqual(total, 1.2)
        self.assertTrue(found[0].get("waited_out"))
        self.assertGreaterEqual(err.getvalue().count("note: job a-1 is still running"), 1)

    def test_the_latest_deadline_of_several_jobs_is_waited_for(self):
        self.running("a-1")
        self.running("b-2")
        with mock.patch.object(jobs_mod, "remaining_seconds", side_effect=[0.1, 0.4]) as left:
            found, total = status_mod._wait_to_deadline(self.ctx, ["a-1", "b-2"], False, 0.05, None, 1.0)
        self.assertEqual(left.call_count, 2)
        self.assertEqual(total, 0.4)
        self.assertEqual([job.get("waited_out") for job in found], [True, True])

    def test_any_ends_at_the_first_job_and_all_waits_for_every_one(self):
        self.running("a-1")
        self.running("b-2", status="succeeded", stage_exit=0)
        # A clock of its own, moved only by the waits' sleeps: no bound here depends on the runner's load.
        clock = [1000.0]

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        with (
            mock.patch.object(jobs_mod, "remaining_seconds", return_value=1.5),
            mock.patch.object(time, "sleep", side_effect=sleep),
            mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
        ):
            found, _ = status_mod._wait_to_deadline(self.ctx, ["a-1", "b-2"], True, 0.05, None, 30.0)
            self.assertLess(clock[0] - 1000.0, 1.5 / 2, "--any returns once one job has ended")
            self.assertEqual([job.get("status") for job in found], ["running", "succeeded"])
            self.assertEqual([job.get("waited_out") for job in found], [None, None])
            clock[0] = 1000.0
            found, _ = status_mod._wait_to_deadline(self.ctx, ["a-1", "b-2"], False, 0.05, None, 30.0)
            waited = clock[0] - 1000.0
        self.assertGreaterEqual(waited, 1.5, "without --any it waits to the deadline")
        self.assertEqual([job.get("waited_out") for job in found], [True, None])

    def wait(self, *job_ids: str, timeout: Any = None) -> Any:
        ctx: Any = types.SimpleNamespace(workspace=self.workspace, loaded=self.loaded, as_json=True)
        with (
            mock.patch.object(status_mod, "_note_wait_out") as noted,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = status_mod.jobs_wait(ctx, list(job_ids), timeout=timeout, poll=0.05)
        return code, noted

    def test_jobs_wait_exits_4_only_past_the_deadline_with_the_total_recorded(self):
        self.running("a-1")
        with mock.patch.object(jobs_mod, "remaining_seconds", return_value=0.3):
            code, noted = self.wait("a-1")
        self.assertEqual(code, jobs_mod.EXIT_STILL_RUNNING)
        noted.assert_called_once()
        self.assertEqual(list(noted.call_args.args[1:]), [["a-1"], 0.3])

    def test_jobs_wait_with_a_timeout_waits_that_long(self):
        self.running("a-1")
        with mock.patch.object(jobs_mod, "remaining_seconds") as left:
            code, noted = self.wait("a-1", timeout=0.2)
        left.assert_not_called()
        self.assertEqual(code, jobs_mod.EXIT_STILL_RUNNING)
        self.assertEqual(list(noted.call_args.args[1:]), [["a-1"], 0.2])

    def test_jobs_wait_gives_a_finished_jobs_exit(self):
        jobs_mod.write_job(
            self.workspace,
            {"id": "a-1", "stage": "review", "status": "failed", "started_at": ws.utcnow(), "stage_exit": 3},
        )
        code, noted = self.wait("a-1")
        self.assertEqual(code, 3)
        noted.assert_not_called()

    def test_jobs_wait_refuses_a_job_with_no_record(self):
        code, noted = self.wait("nope-1")
        self.assertEqual(code, 2)
        noted.assert_not_called()

    def test_a_job_with_no_record_mid_wait_is_read_by_its_id(self):
        """A record gone by the time the deadline is read is waited for as ``{"id": job_id}``."""
        with mock.patch.object(jobs_mod, "remaining_seconds", return_value=0.1) as left:
            found, _ = status_mod._wait_to_deadline(self.ctx, ["gone-1"], False, 0.05, None, 1.0)
        self.assertEqual(left.call_args.args[1], {"id": "gone-1"})
        self.assertEqual(found[0].get("id"), "gone-1")

    def test_a_job_that_ends_ends_the_wait(self):
        job = {"id": "a-1", "stage": "implement", "status": "succeeded", "started_at": ws.utcnow()}
        jobs_mod.write_job(self.workspace, dict(job, stage_exit=0))
        begun = time.monotonic()
        found, _ = status_mod._wait_to_deadline(self.ctx, ["a-1"], False, 0.05, None, 30.0)
        self.assertLess(time.monotonic() - begun, 10)
        self.assertNotIn("waited_out", found[0])

    def test_a_stuck_job_ends_the_wait_early(self):
        jobs_mod.write_job(
            self.workspace,
            {"id": "a-1", "stage": "implement", "status": "running", "started_at": ws.utcnow()},
        )
        begun = time.monotonic()
        found, _ = status_mod._wait_to_deadline(self.ctx, ["a-1"], False, 0.05, lambda job: True, 30.0)
        self.assertLess(time.monotonic() - begun, 10)
        self.assertTrue(found[0].get("waited_out"))
