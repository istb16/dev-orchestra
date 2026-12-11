"""`progress.wait_seconds`, and a wait ending early on a job turning stuck (#394)."""

from __future__ import annotations

import time
from typing import Any, Dict, List
from unittest import mock

from helpers import IsolatedCase

from orchestra import config as config_mod
from orchestra import config_common
from orchestra import jobs as jobs_mod
from orchestra import workspace as ws


def settings(block: Dict[str, Any]) -> config_common.Progress:
    return config_common.progress_settings_of({"progress": block})


class TestDefaultWait(IsolatedCase):
    """The default wait a caller of ``jobs.wait`` reads from the ``progress`` block."""

    def test_off_defaults_to_540(self):
        self.assertEqual(config_common.PROGRESS_OFF_WAIT_SECONDS, 540)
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
        self.assertIsNone(config_mod.default_config()["progress"]["wait_seconds"])
        for value in (30, 540, 570, None):
            self.assertEqual(self.problems({"wait_seconds": value}), [], value)
        problem = "progress.wait_seconds: must be an integer from 30 to 570 or null"
        for value in (29, 571, 3600, 0, -1, True, "540", 540.0):
            self.assertEqual(self.problems({"wait_seconds": value}), [problem], value)

    def test_unusable_values_read_as_null(self):
        self.assertEqual(settings({}).wait_seconds, 180)
        self.assertEqual(settings({"wait_seconds": 29}).wait_seconds, 180)
        self.assertEqual(settings({"updates": False, "wait_seconds": "x"}).wait_seconds, 540)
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
