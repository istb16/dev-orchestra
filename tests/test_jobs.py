"""Detached jobs: a bounded wait beats an open-ended block.

The point is structural. While a delegated run is in progress the caller is
inside that call, so a blocked agent cannot even report that it is blocked.
These tests care most about the two ways that guarantee could be lost: a wait
that does not return, and a worker that dies leaving a job that claims forever
to be running.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import types
import unittest
from typing import Any, Dict
from unittest import mock

from helpers import IsolatedCase, make_dir_link, present, remove_link

from orchestra import jobs as jobs_mod
from orchestra import workspace as ws


class JobCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()

    def record(self, job_id="stage-1", **fields):
        job = {
            "id": job_id,
            "stage": "implementer",
            "status": "running",
            "started_at": ws.utcnow(),
            "output_file": jobs_mod.output_path(self.workspace, job_id),
        }
        job.update(fields)
        jobs_mod.write_job(self.workspace, job)
        return job


class TestJobRecords(JobCase):
    def test_a_job_round_trips(self):
        self.record("a-1", stage="architect")
        job = jobs_mod.read_job(self.workspace, "a-1")
        assert job is not None
        self.assertEqual(job["stage"], "architect")
        self.assertEqual(job["status"], "running")

    def test_an_unknown_job_is_none(self):
        self.assertIsNone(jobs_mod.read_job(self.workspace, "nope"))

    def test_jobs_are_listed_newest_first(self):
        self.record("a-1", started_at="2026-01-01T00:00:00Z", status="succeeded")
        self.record("a-2", started_at="2026-02-01T00:00:00Z", status="succeeded")
        self.assertEqual([job["id"] for job in jobs_mod.list_jobs(self.workspace)], ["a-2", "a-1"])

    def test_job_ids_are_unique_per_stage(self):
        self.assertNotEqual(jobs_mod.new_job_id("test"), jobs_mod.new_job_id("test"))


class TestReadingAJobsOutput(JobCase):
    """F10, F17, F18: a job's ``output_file`` is read only when it is its own, in its own jobs dir."""

    def own(self, job_id: str = "stage-1", text: str = "the review\n") -> Dict[str, Any]:
        job = self.record(job_id, status="succeeded")
        ws.write_text(jobs_mod.output_path(self.workspace, job_id), text)
        return job

    def test_the_jobs_own_output_is_read(self):
        self.assertEqual(jobs_mod.read_output(self.workspace, self.own()), "the review\n")

    def test_no_output_file_reads_as_nothing(self):
        for empty in ("", None):
            with self.subTest(output_file=empty):
                self.assertEqual(
                    jobs_mod.read_output(self.workspace, {"id": "stage-1", "output_file": empty}), ""
                )

    def test_an_id_that_is_not_one_path_step_is_refused(self):
        outside = os.path.join(self.tmp, "secret.out")
        ws.write_text(outside, "TOKEN=hunter2\n")
        for job_id in ("..", ".", "a/b", "a\\b", "c:secret", "", "../secret", "a\0b"):
            with self.subTest(job_id=job_id):
                job = {"id": job_id, "output_file": jobs_mod.output_path(self.workspace, job_id)}
                self.assertIsNone(jobs_mod.trusted_output(self.workspace, job))
                self.assertIsNone(jobs_mod.read_output(self.workspace, job))

    def test_a_nul_in_the_id_is_refused_by_the_id_check_itself(self):
        """F12: the NUL is ``_plain_id``'s to refuse, not left to a path call further on."""
        self.assertFalse(jobs_mod._plain_id("a\0b"))
        self.assertTrue(jobs_mod._plain_id("stage-1"))

    def test_the_recorded_path_is_compared_once_normalised(self):
        """F12: a ``..`` step that comes back to the jobs directory names the same file."""
        job = self.own()
        jobs = jobs_mod.jobs_dir(self.workspace)
        roundabout = os.path.join(jobs, "..", "jobs", "stage-1.out")
        self.assertEqual(
            jobs_mod.read_output(self.workspace, dict(job, output_file=roundabout)), "the review\n"
        )
        # A step that leaves the jobs directory does not.
        away = os.path.join(jobs, "..", "stage-1.out")
        ws.write_text(os.path.abspath(away), "TOKEN=hunter2\n")
        self.assertIsNone(jobs_mod.read_output(self.workspace, dict(job, output_file=away)))

    def test_an_output_file_hard_linked_to_a_file_elsewhere_is_refused(self):
        """F8: a hard link in the jobs directory passes every check of its path; the open refuses it."""
        outside = os.path.join(self.tmp, "secret.txt")
        ws.write_text(outside, "TOKEN=hunter2\n")
        job = self.record("stage-1", status="succeeded")
        try:
            os.link(outside, jobs_mod.output_path(self.workspace, "stage-1"))
        except (OSError, NotImplementedError) as exc:
            self.skipTest("hard links are not available here: %s" % exc)
        self.assertIsNotNone(jobs_mod.trusted_output(self.workspace, job))
        self.assertIsNone(jobs_mod.read_output(self.workspace, job))

    def test_an_output_file_swapped_after_the_check_is_refused(self):
        """F8: the file the check looked at is replaced before the read; the read is of the handle."""
        outside = os.path.join(self.tmp, "secret.txt")
        ws.write_text(outside, "TOKEN=hunter2\n")
        job = self.own()
        own = jobs_mod.output_path(self.workspace, "stage-1")
        checked = jobs_mod.trusted_output

        def swap(how):
            def check_then_swap(workspace, record):
                found = checked(workspace, record)
                os.remove(own)
                how(outside, own)
                return found

            return check_then_swap

        for name, how in (("hard link", os.link), ("symlink", os.symlink)):
            with self.subTest(swap=name):
                ws.write_text(own, "the review\n")
                try:
                    with mock.patch.object(jobs_mod, "trusted_output", swap(how)):
                        found = jobs_mod.read_output(self.workspace, job)
                except (OSError, NotImplementedError) as exc:
                    self.skipTest("%s is not available here: %s" % (name, exc))
                self.assertIsNone(found)
                os.remove(own)

    def test_a_path_other_than_the_jobs_own_is_refused(self):
        job = self.own()
        other = self.own("stage-2")
        self.assertIsNone(jobs_mod.read_output(self.workspace, dict(job, output_file=other["output_file"])))

    def test_an_output_file_linked_outside_is_refused(self):
        outside = os.path.join(self.tmp, "secret.txt")
        ws.write_text(outside, "TOKEN=hunter2\n")
        job = self.record("stage-1", status="succeeded")
        try:
            os.symlink(outside, jobs_mod.output_path(self.workspace, "stage-1"))
        except (OSError, NotImplementedError) as exc:
            self.skipTest("symlinks are not available here: %s" % exc)
        self.assertIsNone(jobs_mod.read_output(self.workspace, job))

    def test_a_jobs_directory_linked_elsewhere_is_refused(self):
        """F17: ``jobs`` replaced by a link to a directory holding a planted record and output."""
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        ws.write_text(os.path.join(elsewhere, "planted.out"), "TOKEN=hunter2\n")
        shutil.rmtree(jobs_mod.jobs_dir(self.workspace), ignore_errors=True)
        make_dir_link(jobs_mod.jobs_dir(self.workspace), elsewhere)
        try:
            job = {"id": "planted", "output_file": jobs_mod.output_path(self.workspace, "planted")}
            self.assertIsNone(jobs_mod.trusted_output(self.workspace, job))
            self.assertIsNone(jobs_mod.read_output(self.workspace, job))
        finally:
            remove_link(jobs_mod.jobs_dir(self.workspace))


class TestDeadWorkerDetection(JobCase):
    def test_a_running_job_whose_worker_is_gone_becomes_abandoned(self):
        self.record("a-1", pid=999_999)
        job = jobs_mod.read_job(self.workspace, "a-1")
        assert job is not None
        self.assertEqual(job["status"], "abandoned")
        self.assertIn("is gone", job["error"])

    def test_the_abandoned_status_is_persisted_not_just_reported(self):
        self.record("a-1", pid=999_999)
        jobs_mod.read_job(self.workspace, "a-1")
        raw = ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))
        self.assertEqual(raw["status"], "abandoned")

    def test_a_live_worker_is_left_alone(self):
        self.record("a-1", pid=os.getpid())
        self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["status"], "running")

    def test_a_finished_job_is_never_reinterpreted(self):
        self.record("a-1", pid=999_999, status="succeeded")
        self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["status"], "succeeded")

    def test_a_job_with_no_pid_yet_is_left_alone(self):
        self.record("a-1", status="starting")
        self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["status"], "starting")


class TestBoundedWait(JobCase):
    def test_waiting_returns_immediately_for_a_finished_job(self):
        self.record("a-1", status="succeeded")
        started = time.monotonic()
        job = jobs_mod.wait(self.workspace, "a-1", timeout=30)
        self.assertEqual(job["status"], "succeeded")
        self.assertLess(time.monotonic() - started, 5)

    def test_waiting_on_a_running_job_returns_at_the_deadline(self):
        """The whole point: the wait ends even though the job does not."""
        self.record("a-1", pid=os.getpid())
        started = time.monotonic()
        job = jobs_mod.wait(self.workspace, "a-1", timeout=1, poll=0.1)
        elapsed = time.monotonic() - started
        self.assertTrue(job["waited_out"])
        self.assertEqual(job["status"], "running")
        # wait() stops at its own `start + 1`. On Windows the clock is coarse
        # enough for both starts to read the same, and `(t + 1) - t` then
        # rounds to a hair under 1 -- a float artefact, not an early return.
        self.assertGreaterEqual(elapsed, 1 - 1e-9)
        self.assertLess(elapsed, 10)

    def test_a_dead_worker_ends_the_wait_rather_than_timing_it_out(self):
        self.record("a-1", pid=999_999)
        job = jobs_mod.wait(self.workspace, "a-1", timeout=30, poll=0.1)
        self.assertEqual(job["status"], "abandoned")
        self.assertFalse(job.get("waited_out"))


class TestCancel(JobCase):
    def cancel_a_stopped_worker(self, note=None):
        """Cancel a job whose worker the kill confirmed gone, after its
        SIGTERM handler wrote ``note`` (None: nothing) beside the record."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242, pid_started="t0", status="running")
        if note is not None:
            with open(jobs_mod.stop_note_path(jobs_mod.job_path(self.workspace, "a-1")), "w") as handle:
                handle.write(note)
        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: True),
            mock.patch.object(execution_tree, "process_started", lambda pid: "t0"),
            mock.patch.object(execution_tree, "kill_tree", lambda pid, grace, verified: True),
        ):
            return jobs_mod.cancel(self.workspace, "a-1")

    def test_a_cli_group_the_worker_could_not_end_is_recorded(self):
        job = self.cancel_a_stopped_worker(
            "warning: the CLI's process group (pid 77) may still be running\n"
            "warning: the CLI's process group (pid 78) may still be running\n"
        )
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(
            job["error"],
            "cancelled by request; the CLI's process group (pid 77) may still be running; "
            "the CLI's process group (pid 78) may still be running",
        )
        recorded = jobs_mod.read_job(self.workspace, "a-1")
        assert recorded is not None
        self.assertEqual(recorded["error"], job["error"])

    def test_a_worker_that_ended_its_cli_leaves_the_plain_message(self):
        self.assertEqual(self.cancel_a_stopped_worker()["error"], "cancelled by request")
        self.assertEqual(self.cancel_a_stopped_worker("")["error"], "cancelled by request")

    def test_cancelling_a_live_worker_stops_it(self):
        import subprocess
        import sys

        from orchestra import execution_launch, execution_tree

        child = subprocess.Popen(
            [sys.executable, "-c", "import time\nwhile True: time.sleep(0.05)"],
            **execution_launch._spawn_kwargs(),
        )
        try:
            self.record(
                "a-1", pid=child.pid, pid_started=execution_tree.process_started(child.pid), status="running"
            )
            job = jobs_mod.cancel(self.workspace, "a-1")
            self.assertEqual(job["status"], "cancelled")
            child.wait(timeout=30)
        finally:
            if child.poll() is None:  # pragma: no cover - safety net
                child.kill()

    def test_a_worker_still_there_after_the_kill_is_not_reported_stopped(self):
        """The kill is confirmed, not assumed: every signal is sent and lands
        nowhere, and the job says the worker may still be running. Its own
        start time vouches for it, so it may still write into the workflow:
        the job is left unfinished, for `workflow remove` to see."""
        import signal

        from orchestra import execution_tree

        self.record("a-1", pid=4242, pid_started="t0", status="running")
        sent = []
        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: True),
            mock.patch.object(execution_tree, "process_started", lambda pid: "t0"),
            mock.patch.object(execution_tree, "KILL_GRACE_SECONDS", 0.2),
            mock.patch.object(
                execution_tree.subprocess, "run", lambda args, **kwargs: sent.append(("run", args[0]))
            ),
            mock.patch.object(execution_tree.os, "kill", lambda pid, sig: sent.append(("kill", sig))),
            mock.patch.object(execution_tree.os, "getpgid", lambda pid: pid, create=True),
            mock.patch.object(
                execution_tree.os, "killpg", lambda pgid, sig: sent.append(("killpg", sig)), create=True
            ),
        ):
            job = jobs_mod.cancel(self.workspace, "a-1")
        self.assertEqual(job["status"], "running")
        self.assertEqual(
            job["not_stopped"], "pid 4242, the worker, was not confirmed stopped and may still be running"
        )
        self.assertEqual(ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))["status"], "running")
        # It escalates like a timed-out run: the whole tree, then the pid alone.
        if execution_tree.IS_WINDOWS:
            self.assertEqual(sent, [("run", "taskkill"), ("kill", signal.SIGTERM)])
        else:
            self.assertEqual(
                sent, [("killpg", signal.SIGTERM), ("killpg", signal.SIGKILL), ("kill", signal.SIGKILL)]
            )

    def test_a_worker_that_exits_on_the_first_signal_is_reported_plainly(self):
        import signal

        from orchestra import execution_tree

        self.record("a-1", pid=4242, pid_started="t0", status="running")
        sent = []
        alive = [True]

        def stop(*args, **kwargs):
            sent.append(args)
            alive[0] = False

        def killpg(pgid, sig):
            # The group went with its leader.
            if sig == 0 and not alive[0]:
                raise ProcessLookupError
            stop(pgid, sig)

        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: alive[0]),
            mock.patch.object(execution_tree, "process_started", lambda pid: "t0"),
            mock.patch.object(execution_tree, "KILL_GRACE_SECONDS", 0.2),
            mock.patch.object(execution_tree.subprocess, "run", stop),
            mock.patch.object(execution_tree.os, "kill", stop),
            mock.patch.object(execution_tree.os, "getpgid", lambda pid: pid, create=True),
            mock.patch.object(execution_tree.os, "killpg", killpg, create=True),
        ):
            job = jobs_mod.cancel(self.workspace, "a-1")
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["error"], "cancelled by request")
        if execution_tree.IS_WINDOWS:
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0][0], "taskkill")
        else:
            self.assertEqual(sent, [(4242, signal.SIGTERM)])

    def test_a_group_that_outlives_the_kill_is_reported_may_still_be_running(self):
        """The worker exits on SIGTERM, but its group never reads gone: the
        kill is not confirmed. Driven as POSIX on every OS."""
        import signal

        from orchestra import execution_tree

        self.record("a-1", pid=4242, status="running")
        sent = []
        alive = [True]

        def killpg(pgid, sig):
            if sig == 0:
                return
            sent.append(("killpg", sig))
            alive[0] = False

        with (
            mock.patch.object(execution_tree, "IS_WINDOWS", False),
            mock.patch.object(execution_tree, "_reap", lambda pid: None),
            mock.patch.object(execution_tree, "pid_alive", lambda pid: alive[0]),
            mock.patch.object(execution_tree, "KILL_GRACE_SECONDS", 0.2),
            mock.patch.object(execution_tree.signal, "SIGKILL", 9, create=True),
            mock.patch.object(execution_tree.os, "kill", lambda pid, sig: sent.append(("kill", sig))),
            mock.patch.object(execution_tree.os, "getpgid", lambda pid: pid, create=True),
            mock.patch.object(execution_tree.os, "killpg", killpg, create=True),
        ):
            job = jobs_mod.cancel(self.workspace, "a-1")
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["error"], "cancelled by request (the worker may still be running)")
        self.assertEqual(sent, [("killpg", signal.SIGTERM), ("killpg", 9)])

    def test_cancelling_a_job_whose_worker_is_already_gone_says_abandoned(self):
        """Reporting "cancelled" would claim credit for something that already happened."""
        self.record("a-1", pid=999_999, status="running")
        self.assertEqual(jobs_mod.cancel(self.workspace, "a-1")["status"], "abandoned")

    def test_cancelling_a_finished_job_changes_nothing(self):
        self.record("a-1", status="succeeded")
        self.assertEqual(jobs_mod.cancel(self.workspace, "a-1")["status"], "succeeded")

    def test_cancelling_an_unknown_job_raises(self):
        with self.assertRaises(KeyError):
            jobs_mod.cancel(self.workspace, "nope")


class TestReusedPid(JobCase):
    """A worker that vanished without a word, with a reboot say, leaves a pid
    the system may hand to anyone. It is told apart by its start time (#268)."""

    def bystander(self):
        """A process that has nothing to do with any job, ended after the test."""
        import sys

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

        def end():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=30)

        self.addCleanup(end)
        return child

    def require_start_times(self):
        """Without a start time to read now, a recorded one cannot be compared
        and the pid is unverified, not someone else's."""
        from orchestra import execution_tree

        if execution_tree.process_started(os.getpid()) is None:
            self.skipTest("no start time to read on this platform")

    def test_a_pid_another_process_now_has_is_not_stopped(self):
        self.require_start_times()
        child = self.bystander()
        self.record("a-1", pid=child.pid, pid_started="the worker's", status="running")
        job = jobs_mod.cancel(self.workspace, "a-1")
        self.assertEqual(job["status"], "abandoned")
        self.assertIn("is gone", job["error"])
        time.sleep(0.5)
        self.assertIsNone(child.poll())

    def test_a_pid_another_process_now_has_marks_the_job_abandoned(self):
        self.require_start_times()
        self.record("a-1", pid=os.getpid(), pid_started="the worker's")
        job = present(jobs_mod.read_job(self.workspace, "a-1"))
        self.assertEqual(job["status"], "abandoned")
        self.assertEqual(ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))["status"], "abandoned")

    def test_the_worker_it_was_recorded_for_is_left_running(self):
        from orchestra import execution_tree

        started = execution_tree.process_started(os.getpid())
        if started is None:
            self.skipTest("no start time to read on this platform")
        self.record("a-1", pid=os.getpid(), pid_started=started)
        self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["status"], "running")

    def cancel_an_unverified_worker(self, stopped, **fields):
        """Cancel a job whose live pid nothing vouches for; the kill answers
        ``stopped``. Returns the job and the ``verified`` each kill was given."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242, status="running", **fields)
        alive = [True]
        asked = []

        def kill_tree(pid, grace, verified):
            asked.append(verified)
            alive[0] = not stopped
            return stopped

        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: alive[0]),
            mock.patch.object(execution_tree, "process_started", lambda pid: None),
            mock.patch.object(execution_tree, "kill_tree", kill_tree),
        ):
            return jobs_mod.cancel(self.workspace, "a-1"), asked

    def test_an_older_record_is_killed_only_as_unverified(self):
        job, asked = self.cancel_an_unverified_worker(stopped=True)
        self.assertEqual(asked, [False])
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["error"], "cancelled by request")

    def test_an_older_record_that_was_not_stopped_stays_unfinished(self):
        """Marking it cancelled would let `workflow remove` delete the
        workflow under a worker that may still be writing to it."""
        job, _ = self.cancel_an_unverified_worker(stopped=False)
        self.assertEqual(job["status"], "running")
        self.assertIn("pid 4242 was not stopped", job["not_stopped"])
        raw = ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))
        self.assertEqual(raw["status"], "running")
        self.assertNotIn("not_stopped", raw)
        self.assertIn("not cancelled", jobs_mod.render(job))

    def cancel_with(self, alive, stopped, pid_alive):
        """Cancel a running job as ``_worker_alive`` answers ``alive``, the kill
        answers ``stopped`` and the pid then reads ``pid_alive``. Returns the
        job and the ``verified`` each kill was given."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242, pid_started="t0", status="running")
        asked = []

        def kill_tree(pid, grace, verified):
            asked.append(verified)
            return stopped

        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: alive),
            mock.patch.object(execution_tree, "kill_tree", kill_tree),
            mock.patch.object(execution_tree, "pid_alive", lambda pid: pid_alive),
        ):
            return jobs_mod.cancel(self.workspace, "a-1"), asked

    def test_a_worker_gone_after_an_unconfirmed_kill_is_cancelled_with_a_caveat(self):
        job, asked = self.cancel_with(alive=True, stopped=False, pid_alive=False)
        self.assertEqual(asked, [True])
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["error"], "cancelled by request (the worker may still be running)")
        self.assertNotIn("not_stopped", job)
        self.assertEqual(ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))["status"], "cancelled")

    def test_an_unvouched_pid_still_there_after_the_kill_keeps_its_old_answer(self):
        job, asked = self.cancel_with(alive=None, stopped=False, pid_alive=True)
        self.assertEqual(asked, [False])
        self.assertEqual(job["status"], "running")
        self.assertEqual(
            job["not_stopped"],
            "pid 4242 was not stopped: it may no longer be the worker, which may still be running",
        )
        self.assertEqual(ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))["status"], "running")

    def test_a_pid_that_is_not_the_worker_is_never_killed(self):
        job, asked = self.cancel_with(alive=False, stopped=False, pid_alive=True)
        self.assertEqual(asked, [])
        self.assertEqual(job["status"], "abandoned")
        self.assertNotIn("not_stopped", job)

    def test_a_start_time_that_cannot_be_read_now_is_unverified_not_gone(self):
        """A recorded start and a live pid whose start is unreadable (an
        OpenProcess denied on Windows) is not taken for a reused pid."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242, pid_started="t0")
        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: True),
            mock.patch.object(execution_tree, "process_started", lambda pid: None),
        ):
            self.assertIsNone(jobs_mod._worker_alive(4242, {"pid_started": "t0"}))
            self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["status"], "running")
        job, asked = self.cancel_an_unverified_worker(stopped=True, pid_started="t0")
        self.assertEqual(asked, [False])
        self.assertEqual(job["status"], "cancelled")

    def test_a_unit_shaped_record_with_a_dead_pid_may_not_still_run(self):
        """``may_still_run`` reads any record that keeps a pid, such as a unit run in the foreground."""
        from orchestra import execution_tree

        record = {"status": "running", "in_place": True, "job": None, "pid": 4242, "pid_started": "t0"}
        with mock.patch.object(execution_tree, "pid_alive", lambda pid: False):
            self.assertFalse(jobs_mod.may_still_run(dict(record, started_at=ws.utcnow())))
            self.assertFalse(jobs_mod.may_still_run(record))
        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: True),
            mock.patch.object(execution_tree, "process_started", lambda pid: "t0"),
        ):
            self.assertTrue(jobs_mod.may_still_run(record))

    @unittest.skipUnless(os.name == "nt", "the case the issue measured")
    def test_an_older_record_leaves_a_live_bystander_running_on_windows(self):
        child = self.bystander()
        self.record("a-1", pid=child.pid, status="running")
        job = jobs_mod.cancel(self.workspace, "a-1")
        self.assertEqual(job["status"], "running")
        self.assertTrue(job["not_stopped"])
        time.sleep(0.5)
        self.assertIsNone(child.poll())


class TestWriteBackUnderTheLock(JobCase):
    """A worker that finishes between the parent's read and its write keeps
    its outcome (#271): the parent re-reads the record under the lock."""

    def finish_then(self, answer):
        """A stand-in that lets the worker record success, then answers."""
        job_file = jobs_mod.job_path(self.workspace, "a-1")

        def stand_in(*args, **kwargs):
            jobs_mod.finish(job_file, "succeeded", detail={"output_written": True}, workspace=self.workspace)
            return answer

        return stand_in

    def assert_succeeded_on_disk(self, job):
        raw = ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))
        self.assertEqual(raw["status"], "succeeded")
        self.assertTrue(raw["output_written"])
        self.assertNotIn("error", raw)
        self.assertEqual(job["status"], "succeeded")

    def test_a_worker_that_finishes_during_the_check_is_not_marked_abandoned(self):
        from orchestra import execution_tree

        self.record("a-1", pid=999_999)
        with mock.patch.object(execution_tree, "pid_alive", self.finish_then(False)):
            job = present(jobs_mod.read_job(self.workspace, "a-1"))
        self.assert_succeeded_on_disk(job)

    def test_a_worker_that_finishes_as_it_is_cancelled_keeps_its_outcome(self):
        from orchestra import execution_tree

        self.record("a-1", pid=4242)
        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: True),
            mock.patch.object(execution_tree, "kill_tree", self.finish_then(True)),
        ):
            job = jobs_mod.cancel(self.workspace, "a-1")
        self.assert_succeeded_on_disk(job)

    def test_a_reader_between_the_kill_and_the_write_does_not_turn_a_cancel_into_abandoned(self):
        """The kill leaves the pid gone with no outcome until cancel writes
        its own; a reader in that gap reads the request written before the
        signal, and neither it nor cancel records the job as abandoned."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242)

        def killed_then_read(*args, **kwargs):
            with mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: False):
                self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["status"], "cancelled")
            return True

        with open(jobs_mod.stop_note_path(jobs_mod.job_path(self.workspace, "a-1")), "w") as handle:
            handle.write("warning: the CLI's process group may still be running\n")
        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: True),
            mock.patch.object(execution_tree, "kill_tree", killed_then_read),
        ):
            job = jobs_mod.cancel(self.workspace, "a-1")
        self.assertEqual(job["status"], "cancelled")
        raw = ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))
        self.assertEqual(raw["status"], "cancelled")
        # The canceller's own end, with the worker's stop note, not the
        # reader's generic one.
        self.assertEqual(raw["error"], "cancelled by request; the CLI's process group may still be running")

    def cancel_reporting(self, kill_tree, pid_alive=False):
        """The real ``cancel_reporting`` of a running ``a-1``, its kill answered by ``kill_tree``."""
        from orchestra import execution_tree

        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: True),
            mock.patch.object(execution_tree, "kill_tree", kill_tree),
            mock.patch.object(execution_tree, "pid_alive", lambda pid: pid_alive),
        ):
            return jobs_mod.cancel_reporting(self.workspace, "a-1")

    def test_cancel_reporting_says_whether_this_call_ended_the_job(self):
        """F7: True for a live worker this call killed; False for every cancel that did not end the job."""
        self.record("a-1", pid=4242)
        job, ended = self.cancel_reporting(lambda *args, **kwargs: True)
        self.assertEqual((job["status"], ended), ("cancelled", True))
        self.assertTrue(job[jobs_mod.CANCEL_ENDED_BY])
        with self.subTest("already finished"):
            job, ended = self.cancel_reporting(lambda *args, **kwargs: True)
            self.assertEqual((job["status"], ended), ("cancelled", False))
        with self.subTest("not confirmed stopped"):
            self.record("a-1", pid=4242)
            job, ended = self.cancel_reporting(lambda *args, **kwargs: False, pid_alive=True)
            self.assertEqual((job["status"], ended), ("running", False))
            self.assertIn("not_stopped", job)
        with self.subTest("finished on its own first"):
            self.record("a-1", pid=4242)
            job, ended = self.cancel_reporting(self.finish_then(True))
            self.assertEqual((job["status"], ended), ("succeeded", False))

    def test_of_two_overlapping_cancels_one_reports_the_end(self):
        """F2: both reach the write; the one whose token is written first reports it, the other does not."""
        self.record("a-1", pid=4242)
        inner = []

        def kill_tree(*args, **kwargs):
            if not inner:
                inner.append(None)  # the second cancel's own kill does not start a third
                inner[0] = jobs_mod.cancel_reporting(self.workspace, "a-1")
            return True

        job, ended = self.cancel_reporting(kill_tree)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(sorted([ended, inner[0][1]]), [False, True])
        raw = ws.read_json(jobs_mod.job_path(self.workspace, "a-1"))
        self.assertEqual(raw[jobs_mod.CANCEL_ENDED_BY], inner[0][0][jobs_mod.CANCEL_ENDED_BY])

    def test_a_worker_lost_before_the_request_is_written_stays_abandoned(self):
        """The worker dies on its own between cancel's read and its request,
        and a reader records that: the crash is not relabelled a cancel."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242)
        job_file = jobs_mod.job_path(self.workspace, "a-1")
        real_update = jobs_mod.update
        lost = []

        def update(path, change, default=None):
            if not lost:
                lost.append(True)
                with mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: False):
                    self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["status"], "abandoned")
            return real_update(path, change, default)

        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: True),
            mock.patch.object(jobs_mod, "update", update),
            mock.patch.object(execution_tree, "kill_tree", lambda *args, **kwargs: True),
        ):
            jobs_mod.cancel(self.workspace, "a-1")
        raw = ws.read_json(job_file)
        self.assertEqual(raw["status"], "abandoned")
        self.assertIn("recorded no outcome", raw["error"])

    def test_a_failed_kill_withdraws_its_request(self):
        """A kill that did not stop the worker leaves no request behind, so a
        later death of the worker's own reads ``abandoned``."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242)
        job_file = jobs_mod.job_path(self.workspace, "a-1")
        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: True),
            mock.patch.object(execution_tree, "kill_tree", lambda *args, **kwargs: False),
            mock.patch.object(execution_tree, "pid_alive", lambda pid: True),
        ):
            job = jobs_mod.cancel(self.workspace, "a-1")
        self.assertIn("not_stopped", job)
        raw = ws.read_json(job_file)
        self.assertEqual(raw["status"], "running")
        self.assertNotIn(jobs_mod.CANCEL_REQUESTED, raw)
        with mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: False):
            job = present(jobs_mod.read_job(self.workspace, "a-1"))
        self.assertEqual(job["status"], "abandoned")
        self.assertIn("recorded no outcome", job["error"])

    def test_a_request_for_an_earlier_pid_does_not_make_a_cancel(self):
        self.record("a-1", pid=4242, **{jobs_mod.CANCEL_REQUESTED: 4141})
        with mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: False):
            job = present(jobs_mod.read_job(self.workspace, "a-1"))
        self.assertEqual(job["status"], "abandoned")

    def test_a_canceller_stopped_after_its_signal_still_leaves_a_cancelled_job(self):
        """Two cancellers in a batch stop each other: the one that signalled
        this worker may die before it writes ``cancelled``. The request it
        wrote before the signal says what ended the job."""
        from orchestra import execution_tree

        self.record("a-1", pid=4242)

        class CancellerStopped(BaseException):
            pass

        def signalled_then_gone(*args, **kwargs):
            raise CancellerStopped()

        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: True),
            mock.patch.object(execution_tree, "kill_tree", signalled_then_gone),
            self.assertRaises(CancellerStopped),
        ):
            jobs_mod.cancel(self.workspace, "a-1")
        with mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: False):
            job = present(jobs_mod.read_job(self.workspace, "a-1"))
        self.assertEqual(job["status"], "cancelled")
        self.assertIn("cancelled by request", job["error"])

    def test_a_worker_gone_with_no_cancel_requested_is_still_abandoned(self):
        self.record("a-1", pid=4242)
        with mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: False):
            job = present(jobs_mod.read_job(self.workspace, "a-1"))
        self.assertEqual(job["status"], "abandoned")

    def test_an_abandoned_record_of_another_pid_is_left_alone_by_cancel(self):
        from orchestra import execution_tree

        self.record("a-1", pid=4242)
        job_file = jobs_mod.job_path(self.workspace, "a-1")

        def another_worker_lost(*args, **kwargs):
            jobs_mod.update(job_file, lambda job: job.update(pid=4343, status="abandoned"))
            return True

        with (
            mock.patch.object(jobs_mod, "_worker_alive", lambda pid, job: True),
            mock.patch.object(execution_tree, "kill_tree", another_worker_lost),
        ):
            jobs_mod.cancel(self.workspace, "a-1")
        self.assertEqual(ws.read_json(job_file)["status"], "abandoned")

    def test_a_record_claimed_by_another_pid_meanwhile_is_left_alone(self):
        from orchestra import execution_tree

        self.record("a-1", pid=999_999)
        job_file = jobs_mod.job_path(self.workspace, "a-1")

        def reclaimed(pid):
            jobs_mod.update(job_file, lambda job: job.update(pid=os.getpid()))
            return False

        with mock.patch.object(execution_tree, "pid_alive", reclaimed):
            jobs_mod.read_job(self.workspace, "a-1")
        self.assertEqual(ws.read_json(job_file)["status"], "running")


class TestProcessStarted(unittest.TestCase):
    def setUp(self):
        from orchestra import execution_tree

        self.execution = execution_tree
        if execution_tree.process_started(os.getpid()) is None:
            self.skipTest("no start time to read on this platform")

    def test_it_is_the_same_each_time_it_is_read(self):
        self.assertEqual(
            self.execution.process_started(os.getpid()), self.execution.process_started(os.getpid())
        )

    def test_another_process_reads_differently(self):
        import sys

        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self.assertNotEqual(
                self.execution.process_started(child.pid), self.execution.process_started(os.getpid())
            )
        finally:
            child.kill()
            child.wait(timeout=30)

    def test_no_process_reads_as_none(self):
        self.assertIsNone(self.execution.process_started(0))
        self.assertIsNone(self.execution.process_started(999_999))


class TestWorkerSide(JobCase):
    def test_claim_records_the_worker_pid(self):
        self.record("a-1", status="starting")
        path = jobs_mod.job_path(self.workspace, "a-1")
        jobs_mod.claim(path)
        job = jobs_mod.read_job(self.workspace, "a-1")
        assert job is not None
        self.assertEqual(job["pid"], os.getpid())
        self.assertEqual(job["status"], "running")

    def test_claim_records_when_the_worker_started_in_place_of_the_launchers(self):
        """The parent recorded the process it spawned, which on Windows can be
        a launcher in front of the worker; nothing of it may vouch for the
        worker's pid."""
        from orchestra import execution_tree

        self.record("a-1", status="running", pid=4242, pid_started="the launcher's")
        path = jobs_mod.job_path(self.workspace, "a-1")
        with mock.patch.object(
            execution_tree, "process_started", lambda pid: "w" if pid == os.getpid() else None
        ):
            self.assertEqual(jobs_mod.claim(path)["pid_started"], "w")
        with mock.patch.object(execution_tree, "process_started", lambda pid: None):
            self.assertNotIn("pid_started", jobs_mod.claim(path))

    def test_a_finished_job_is_not_claimed_and_not_written(self):
        for status in jobs_mod.FINISHED:
            with self.subTest(status=status):
                self.record("a-1", status=status)
                path = jobs_mod.job_path(self.workspace, "a-1")
                with open(path, "rb") as handle:
                    before = handle.read()
                with self.assertRaises(jobs_mod.ClaimRefused):
                    jobs_mod.claim(path)
                with open(path, "rb") as handle:
                    self.assertEqual(handle.read(), before)

    def test_a_job_another_live_worker_claimed_is_not_claimed(self):
        holder = os.getppid()
        self.record("a-1", status="running", pid=holder, claimed_at="2026-12-10T00:00:00Z")
        with self.assertRaisesRegex(jobs_mod.ClaimRefused, "worker pid %d" % holder):
            jobs_mod.claim(jobs_mod.job_path(self.workspace, "a-1"))
        self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["pid"], holder)

    def test_a_claim_left_by_a_dead_worker_is_taken_over(self):
        from orchestra import execution_tree

        self.record("a-1", status="running", pid=999_999, claimed_at="2026-12-10T00:00:00Z")
        with mock.patch.object(execution_tree, "pid_alive", lambda pid: False):
            job = jobs_mod.claim(jobs_mod.job_path(self.workspace, "a-1"))
        self.assertEqual(job["pid"], os.getpid())

    def test_finish_writes_the_outcome_and_the_output(self):
        self.record("a-1")
        path = jobs_mod.job_path(self.workspace, "a-1")
        jobs_mod.finish(
            path, "succeeded", output="the answer", detail={"exit_code": 0}, workspace=self.workspace
        )
        job = jobs_mod.read_job(self.workspace, "a-1")
        assert job is not None
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(job["exit_code"], 0)
        self.assertNotIn("error", job)
        self.assertEqual(ws.read_text(str(job["output_file"])).strip(), "the answer")

    def test_finish_records_a_failure_reason(self):
        self.record("a-1")
        jobs_mod.finish(
            jobs_mod.job_path(self.workspace, "a-1"), "failed", error="it broke", workspace=self.workspace
        )
        self.assertEqual(present(jobs_mod.read_job(self.workspace, "a-1"))["error"], "it broke")

    def test_finish_writes_only_to_the_jobs_own_output_as_the_record_is_at_the_end(self):
        """F1: a role can rewrite the record while the job runs; ``output_file`` is judged at the end."""
        target = os.path.join(self.tmp, "victim.txt")
        ws.write_text(target, "kept\n")
        others = (
            target,
            jobs_mod.output_path(self.workspace, "a-2"),  # another job's output, in the jobs directory
        )
        for planted in others:
            with self.subTest(output_file=planted):
                self.record("a-1")
                path = jobs_mod.job_path(self.workspace, "a-1")
                # What a role running during the job leaves in its record.
                jobs_mod.update(path, lambda job, planted=planted: job.update(output_file=planted))
                jobs_mod.finish(path, "succeeded", output="the answer", error="", workspace=self.workspace)
                job = present(jobs_mod.read_job(self.workspace, "a-1"))
                self.assertEqual(job["status"], "succeeded")
                self.assertEqual(job["error"], jobs_mod.OUTPUT_REFUSED)
                self.assertFalse(os.path.exists(jobs_mod.output_path(self.workspace, "a-1")))
                self.assertFalse(os.path.exists(jobs_mod.output_path(self.workspace, "a-2")))
                self.assertEqual(ws.read_text(target), "kept\n")
        # A failure keeps its own reason, with the refusal after it.
        self.record("a-1", output_file=target)
        jobs_mod.finish(
            jobs_mod.job_path(self.workspace, "a-1"),
            "failed",
            output="half",
            error="it broke",
            workspace=self.workspace,
        )
        self.assertEqual(
            present(jobs_mod.read_job(self.workspace, "a-1"))["error"],
            "it broke; %s" % jobs_mod.OUTPUT_REFUSED,
        )
        self.assertEqual(ws.read_text(target), "kept\n")


def spawning(popen):
    """Stand ``popen`` in for ``Popen`` as the jobs module sees it, and nowhere else."""
    stand_in = types.SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL)
    return mock.patch.object(jobs_mod, "subprocess", stand_in)


class TestStartAgainstAFastWorker(JobCase):
    def test_the_parent_does_not_overwrite_what_the_worker_already_wrote(self):
        """A worker that finishes before the parent records its pid keeps its outcome."""
        workspace = self.workspace

        class FinishedAtOnce:
            pid = 999_999

            def __init__(self, command, **_):
                path = command[command.index("--job-file") + 1]
                jobs_mod.finish(path, "failed", error="refused", workspace=workspace)

        with spawning(FinishedAtOnce):
            job = jobs_mod.start(
                workspace,
                "implementer",
                [
                    "run",
                    "implementer",
                    "--prompt-file",
                    jobs_mod.PROMPT_FILE,
                    "--job-file",
                    jobs_mod.JOB_FILE,
                ],
            )
        on_disk = ws.read_json(jobs_mod.job_path(workspace, job["id"]))
        for record in (job, on_disk):
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["error"], "refused")
        self.assertEqual(on_disk["pid"], 999_999)

    def test_a_worker_not_yet_heard_from_is_recorded_as_running(self):
        class Spawned:
            pid = 4242

            def __init__(self, command, **_):
                pass

        with spawning(Spawned):
            job = jobs_mod.start(
                self.workspace,
                "implementer",
                [
                    "run",
                    "implementer",
                    "--prompt-file",
                    jobs_mod.PROMPT_FILE,
                    "--job-file",
                    jobs_mod.JOB_FILE,
                ],
            )
        on_disk = ws.read_json(jobs_mod.job_path(self.workspace, job["id"]))
        self.assertEqual((on_disk["status"], on_disk["pid"]), ("running", 4242))

    def test_the_spawned_process_is_recorded_with_when_it_started(self):
        from orchestra import execution_tree

        with (
            spawning(_Spawned),
            mock.patch.object(execution_tree, "process_started", lambda pid: "s%d" % pid),
        ):
            job = jobs_mod.start(self.workspace, "implementer", WORKER_ARGV)
        self.assertEqual(ws.read_json(jobs_mod.job_path(self.workspace, job["id"]))["pid_started"], "s4242")

    def test_a_given_job_id_that_already_exists_is_refused_before_its_prompt_is_written(self):
        """F11: a pre-recorded id colliding with a job on disk overwrites neither its job nor its prompt."""
        self.workspace.ensure()
        os.makedirs(jobs_mod.jobs_dir(self.workspace), exist_ok=True)
        existing = {"id": "x-1", "stage": "implementer", "status": "running"}
        ws.write_json(jobs_mod.job_path(self.workspace, "x-1"), existing)
        popen = mock.Mock()
        with spawning(popen), self.assertRaises(ValueError) as caught:
            jobs_mod.start(
                self.workspace, "implementer", WORKER_ARGV, prompt="the unit's prompt", job_id="x-1"
            )
        self.assertIn("job x-1 already exists", str(caught.exception))
        self.assertFalse(os.path.lexists(os.path.join(jobs_mod.jobs_dir(self.workspace), "x-1.prompt")))
        self.assertEqual(ws.read_json(jobs_mod.job_path(self.workspace, "x-1")), existing)
        popen.assert_not_called()


class _Spawned:
    pid = 4242

    def __init__(self, command, **_):
        pass


WORKER_ARGV = ["run", "architect", "--prompt-file", jobs_mod.PROMPT_FILE, "--job-file", jobs_mod.JOB_FILE]


class TestStartRecordsWhatTheWorkerCannotKnow(JobCase):
    def start(self, argv=WORKER_ARGV, **kwargs):
        with spawning(_Spawned):
            return jobs_mod.start(self.workspace, "architect", list(argv), prompt="F", **kwargs)

    def test_force_is_recorded(self):
        self.assertIs(self.start(force=True)["force"], True)
        self.assertIs(self.start()["force"], False)
        job = self.start(force=True)
        claimed = jobs_mod.claim(jobs_mod.job_path(self.workspace, job["id"]))
        self.assertIs(claimed["force"], True)

    def test_the_resume_prompt_is_copied_like_the_fresh_one(self):
        argv = [*WORKER_ARGV, "--resume-prompt-file", jobs_mod.RESUME_PROMPT_FILE]
        job = self.start(argv, resume_prompt="R")
        path = job["resume_prompt_file"]
        self.assertEqual(ws.read_text(path), "R")
        self.assertTrue(path.endswith("%s.resume-prompt" % job["id"]))
        self.assertIn(path, job["command"])
        self.assertNotIn(jobs_mod.RESUME_PROMPT_FILE, job["command"])

    def test_no_resume_prompt_leaves_nothing_behind(self):
        job = self.start()
        self.assertNotIn("resume_prompt_file", job)
        leftover = os.path.join(jobs_mod.jobs_dir(self.workspace), "%s.resume-prompt" % job["id"])
        self.assertFalse(os.path.exists(leftover))

    def test_the_placeholder_and_the_prompt_go_together(self):
        with self.assertRaises(ValueError):
            self.start(resume_prompt="R")
        with self.assertRaises(ValueError):
            self.start([*WORKER_ARGV, "--resume-prompt-file", jobs_mod.RESUME_PROMPT_FILE])

    def test_the_deadline_is_recorded_for_the_worker(self):
        """The worker reads its deadline from the record, not from a flag (#258)."""
        job = self.start(timeout=120)
        self.assertEqual(job["timeout_seconds"], 120)
        self.assertEqual(ws.read_json(jobs_mod.job_path(self.workspace, job["id"]))["timeout_seconds"], 120)
        self.assertNotIn("--timeout", job["command"])
        self.assertIsNone(self.start()["timeout_seconds"])

    def test_the_cwd_is_recorded_absolute_and_defaults_to_the_root(self):
        # Recorded resolved: on macOS the temporary root is reached through /private.
        root = os.path.realpath(self.workspace.root)
        self.assertEqual(os.path.realpath(self.start()["cwd"]), root)
        self.assertTrue(os.path.isabs(self.start()["cwd"]))
        os.chdir(self.workspace.root)
        recorded = self.start(cwd=".")["cwd"]
        self.assertTrue(os.path.isabs(recorded))
        self.assertEqual(os.path.realpath(recorded), root)

    def test_a_cwd_the_worker_would_refuse_is_refused_before_the_spawn(self):
        """The same rule the worker applies, raised here, where the caller still is (F12)."""
        jobs = jobs_mod.jobs_dir(self.workspace)
        before = sorted(os.listdir(jobs)) if os.path.isdir(jobs) else []
        os.makedirs(os.path.join(self.workspace.root, "pkg"), exist_ok=True)
        outside = os.path.join(self.tmp, "elsewhere")
        os.makedirs(outside, exist_ok=True)
        for kwargs, said in (
            ({"cwd": os.path.join(self.workspace.root, "pkg")}, "neither the workspace root"),
            ({"cwd": outside}, "neither the workspace root"),
            ({"unit": "u", "worktree": outside, "cwd": outside}, "is not under"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError) as caught:
                    self.start(**kwargs)
                self.assertIn(said, str(caught.exception))
        after = sorted(os.listdir(jobs)) if os.path.isdir(jobs) else []
        self.assertEqual(after, before)

    def test_the_container_and_workflow_are_recorded(self):
        job = self.start()
        expected = (self.workspace.container, self.workspace.workflow)
        self.assertEqual((job["container"], job["workflow"]), expected)
        job_file = jobs_mod.job_path(self.workspace, job["id"])
        found = jobs_mod.workspace_of(job_file, job, self.workspace.root)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(jobs_mod.jobs_dir(found), jobs_mod.jobs_dir(self.workspace))

    def test_workspace_of_refuses_what_is_not_a_job_of_the_root(self):
        job = self.start()
        root = self.workspace.root
        job_file = jobs_mod.job_path(self.workspace, job["id"])
        elsewhere = ws.Workspace(os.path.join(self.tmp, "other-repo"), workflow=self.workspace.workflow)
        other_flow = ws.Workspace(root, workflow="other-flow")
        in_other_flow = os.path.join(jobs_mod.jobs_dir(other_flow), "%s.json" % job["id"])
        cases = (
            ("id differs from the file name", job_file, dict(job, id="another-id")),
            ("relative container", job_file, dict(job, container="relative")),
            (
                "container of another repository",
                jobs_mod.job_path(elsewhere, job["id"]),
                dict(job, container=elsewhere.container),
            ),
            ("workflow ..", job_file, dict(job, workflow="..")),
            ("workflow with a separator", job_file, dict(job, workflow="a/b")),
            ("file in another workflow's jobs directory", in_other_flow, dict(job)),
            ("not a .json file", job_file[: -len(".json")], dict(job)),
        )
        for label, path, record in cases:
            with self.subTest(label):
                self.assertIsNone(jobs_mod.workspace_of(path, record, root))

    def test_workspace_of_reads_a_record_written_before_the_container_was_kept(self):
        root = self.workspace.root
        legacy = {"id": "architect-old", "stage": "architect"}
        in_flow = ws.Workspace(root, workflow="old-flow")
        found = jobs_mod.workspace_of(jobs_mod.job_path(in_flow, "architect-old"), dict(legacy), root)
        assert found is not None
        self.assertEqual((found.container, found.workflow), (in_flow.container, "old-flow"))
        plain = ws.Workspace(root)
        found = jobs_mod.workspace_of(jobs_mod.job_path(plain, "architect-old"), dict(legacy), root)
        assert found is not None
        self.assertEqual((found.container, found.workflow), (plain.container, ""))

    def test_a_record_without_a_container_is_found_in_the_configured_one(self):
        root = self.workspace.root
        configured = os.path.join(root, "work")
        legacy = {"id": "architect-old", "stage": "architect"}
        in_configured = ws.Workspace(root, configured, "old-flow")
        containers = [ws.Workspace(root).container, configured]
        job_file = jobs_mod.job_path(in_configured, "architect-old")
        with mock.patch.object(jobs_mod, "_containers_of", return_value=containers):
            found = jobs_mod.workspace_of(job_file, dict(legacy), root)
        assert found is not None
        self.assertEqual((found.container, found.workflow), (configured, "old-flow"))

    def test_the_workflow_directory_a_job_makes_first_carries_the_marker(self):
        fresh = ws.Workspace(self.workspace.root, workflow="made-by-a-job")
        with spawning(_Spawned):
            jobs_mod.start(fresh, "architect", list(WORKER_ARGV), prompt="F")
        self.assertTrue(os.path.isfile(os.path.join(fresh.dir, ws.WORKFLOW_MARKER)))


class TestRendering(JobCase):
    def test_render_mentions_the_status_and_stage(self):
        job = self.record("a-1", status="succeeded")
        rendered = jobs_mod.render(job)
        self.assertIn("SUCCEEDED", rendered)
        self.assertIn("implementer", rendered)

    def test_render_calls_out_a_wait_that_timed_out(self):
        job = dict(self.record("a-1"), waited_out=True)
        self.assertIn("still running", jobs_mod.render(job))


def worker_argv(mode="plan", provider="mock"):
    """What a caller hands :func:`jobs.start` for a read-only run of the T1 worker."""
    return [
        "__worker",
        "--mode",
        mode,
        "--provider",
        provider,
        "--prompt-file",
        jobs_mod.PROMPT_FILE,
        "--job-file",
        jobs_mod.JOB_FILE,
    ]


class TestDetachedRun(IsolatedCase):
    """The real thing: a worker process, started by ``jobs.start`` and waited for."""

    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()

    def start(self, prompt="go", workspace=None, **kwargs):
        return jobs_mod.start(
            workspace or self.workspace, "architect", worker_argv(), prompt=prompt, **kwargs
        )

    def _wait_for(self, job, workspace=None, timeout=60):
        return jobs_mod.wait(workspace or self.workspace, job["id"], timeout=timeout, poll=0.1)

    def run_in_process(self, job, workspace=None):
        """Run ``job``'s worker in this process: (exit code, the SIGTERM handler mock)."""
        from orchestra import execution_tree, worker

        # A worker run in this process would otherwise install its SIGTERM
        # handler into the test runner, and leave git hardened in os.environ.
        with (
            mock.patch.object(execution_tree, "end_children_on_sigterm") as installed,
            mock.patch.dict(os.environ),
        ):
            code = worker.main(job["command"], root=(workspace or self.workspace).root)
        return code, installed

    def test_a_detached_run_returns_a_job_immediately_and_completes(self):
        job = self.start()
        self.assertIn(job["status"], ("running", "starting", "succeeded"))
        finished = self._wait_for(job)
        self.assertEqual(finished["status"], "succeeded", finished)
        self.assertEqual(finished["exit_code"], 0)
        self.assertIn("claimed_at", finished)
        self.assertIn("mock plan response", ws.read_text(str(finished["output_file"])))

    def test_the_worker_is_given_the_prompt_it_was_started_with(self):
        """The one thing the mock cannot tell us by answering.

        It ignores the prompt, so a worker that delegated an empty prompt would
        pass every other test here. These two ask the provider what it was
        handed: the mock fails a run whose prompt contains
        `$DEV_ORCHESTRA2_MOCK_FAIL`, and traces the prompt's length.
        """
        os.environ["DEV_ORCHESTRA2_MOCK_FAIL"] = "needle"
        self.assertEqual(self._wait_for(self.start("a prompt with a needle in it"))["status"], "failed")

        del os.environ["DEV_ORCHESTRA2_MOCK_FAIL"]
        trace = os.path.join(self.tmp, "trace.jsonl")
        self.set_env("DEV_ORCHESTRA2_MOCK_TRACE", trace)
        prompt = "counted to the character"
        self.assertEqual(self._wait_for(self.start(prompt))["status"], "succeeded")
        runs = [json.loads(line) for line in ws.read_text(trace).splitlines()]
        self.assertEqual([(run["mode"], run["prompt_chars"]) for run in runs], [("plan", len(prompt))])

    def test_a_worker_records_why_it_could_not_read_its_prompt(self):
        """Its stderr is DEVNULL, so a complaint left there is a lost cause."""
        with spawning(_Spawned):
            job = self.start()
        os.remove(job["prompt_file"])
        code, _ = self.run_in_process(job)
        self.assertEqual(code, 1)
        record = present(jobs_mod.read_job(self.workspace, job["id"]))
        self.assertEqual(record["status"], "failed")
        self.assertIn(job["prompt_file"], record["error"])
        self.assertIn("does not exist", record["error"])

    def test_only_a_worker_makes_sigterm_end_its_cli(self):
        """`jobs cancel` reaches a worker's CLI only through this handler; the
        parent that started it keeps the default action."""
        from orchestra import execution_tree

        with spawning(_Spawned), mock.patch.object(execution_tree, "end_children_on_sigterm") as installed:
            job = self.start()
        installed.assert_not_called()
        code, installed = self.run_in_process(job)
        self.assertEqual(code, 0)
        job_file = jobs_mod.job_path(self.workspace, job["id"])
        installed.assert_called_once_with(jobs_mod.stop_note_path(job_file))

    def test_the_worker_records_into_the_workflow_it_was_started_in(self):
        """The worker finds its workflow from its job file, not from the
        environment or the session."""
        self.assertNotEqual(os.environ.get("DEV_ORCHESTRA2_WORKFLOW"), "named")
        named = ws.Workspace(self.workspace.root, self.workspace.container, "named").ensure()
        job = self.start(workspace=named)
        self.assertEqual(self._wait_for(job, named)["status"], "succeeded")
        self.assertEqual([found["id"] for found in jobs_mod.list_jobs(named)], [job["id"]])
        self.assertEqual(jobs_mod.list_jobs(self.workspace), [])

    def test_a_worker_leaves_the_current_workflow_alone(self):
        """The pointer may have moved on since the parent returned."""
        from orchestra import workflow as workflow_mod

        container = self.workspace.container
        workflow_mod.write_pointer(container, "elsewhere", "requested")
        named = ws.Workspace(self.workspace.root, container, "named").ensure()
        job = self.start(workspace=named)
        self.assertEqual(self._wait_for(job, named)["status"], "succeeded")
        self.assertEqual(workflow_mod.read_pointer(container), "elsewhere")

    def test_cancelling_a_running_worker_stops_it(self):
        os.environ["DEV_ORCHESTRA2_MOCK_DELAY"] = "30"
        job = self.start()
        deadline = time.monotonic() + 30
        while "claimed_at" not in present(jobs_mod.read_job(self.workspace, job["id"])):
            if time.monotonic() >= deadline:
                self.fail("the worker never claimed its job")
            time.sleep(0.1)
        cancelled = jobs_mod.cancel(self.workspace, job["id"])
        self.assertEqual(cancelled["status"], "cancelled", cancelled)
        self.assertEqual(present(jobs_mod.read_job(self.workspace, job["id"]))["status"], "cancelled")


class TestWaitForSeveral(JobCase):
    """``jobs.wait_many``; with one id, exactly what ``jobs.wait`` answers."""

    def test_jobs_wait_single_id_unchanged(self):
        job = self.record("a-1", status="succeeded", finished_at=ws.utcnow())
        self.assertEqual(jobs_mod.wait(self.workspace, "a-1"), job)
        self.assertEqual(jobs_mod.wait_many(self.workspace, ["a-1"]), [job])
        self.assertNotIn("unit:", jobs_mod.render(job))
        self.record("c-1", pid=os.getpid())
        found = jobs_mod.wait(self.workspace, "c-1", timeout=0.1, poll=0.1)
        self.assertTrue(found["waited_out"])
        self.assertEqual(jobs_mod.wait_many(self.workspace, ["c-1"], timeout=0.1, poll=0.1), [found])

    def test_jobs_wait_many_all_and_any(self):
        self.record("done-1", status="succeeded", finished_at=ws.utcnow())
        self.record("done-2", status="succeeded", finished_at=ws.utcnow())
        self.record("failed-1", status="failed", finished_at=ws.utcnow())
        self.record("running-1", pid=os.getpid())
        short: Dict[str, Any] = {"timeout": 0.3, "poll": 0.1}
        # All of them: the running one keeps the wait to its deadline.
        found = jobs_mod.wait_many(self.workspace, ["done-1", "running-1"], **short)
        self.assertEqual([job["id"] for job in found], ["done-1", "running-1"])
        self.assertFalse(found[0].get("waited_out"))
        self.assertTrue(found[1]["waited_out"])
        # any_: the first to finish ends the wait at once.
        started = time.monotonic()
        found = jobs_mod.wait_many(self.workspace, ["running-1", "done-1"], any_=True, timeout=30, poll=0.1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(any(job.get("waited_out") for job in found))
        # A finished job that failed is returned as it finished.
        found = jobs_mod.wait_many(self.workspace, ["done-1", "failed-1"], **short)
        self.assertEqual([job["status"] for job in found], ["succeeded", "failed"])
        found = jobs_mod.wait_many(self.workspace, ["running-1", "failed-1"], any_=True, **short)
        self.assertEqual([job["status"] for job in found], ["running", "failed"])
        # Every one succeeded.
        found = jobs_mod.wait_many(self.workspace, ["done-1", "done-2"])
        self.assertIn("done-1  SUCCEEDED", jobs_mod.render(found[0], several=True))
        self.assertIn("done-2  SUCCEEDED", jobs_mod.render(found[1], several=True))
        # An unknown id is never taken for finished.
        found = jobs_mod.wait_many(self.workspace, ["done-1", "nope"], **short)
        self.assertEqual((found[1]["status"], found[1]["waited_out"]), ("unknown", True))

    def running_with_activity(self, job_id: str, count: int) -> None:
        self.record(job_id, pid=os.getpid())
        path = jobs_mod.activity_path(jobs_mod.job_path(self.workspace, job_id))
        lines = [
            json.dumps({"n": n, "s": float(n), "line": "Read x%d.py" % n, "tokens": None})
            for n in range(1, count + 1)
        ]
        ws.write_text(path, "\n".join(lines) + "\n")

    def test_jobs_wait_any_with_every_job_running_waits_out(self):
        self.running_with_activity("r1", 2)
        self.running_with_activity("r2", 1)
        found = jobs_mod.wait_many(self.workspace, ["r1", "r2"], any_=True, timeout=0.2, poll=0.1)
        self.assertEqual([(job["id"], job.get("waited_out")) for job in found], [("r1", True), ("r2", True)])
        for job, cursor in zip(found, ("r1=2", "r2=1"), strict=True):
            act = present(jobs_mod.read_activity(self.workspace, job))
            self.assertTrue(jobs_mod.render(job, act, several=True).endswith("--since %s" % cursor))

    def test_jobs_wait_several_prints_a_finished_job_s_output_beside_a_running_one(self):
        done = self.record("ok-1", status="succeeded", finished_at=ws.utcnow())
        ws.write_text(done["output_file"], "the answer\n")
        self.running_with_activity("r1", 2)
        found = jobs_mod.wait_many(self.workspace, ["ok-1", "r1"], timeout=0.2, poll=0.1)
        self.assertEqual(
            [(job["id"], job["status"]) for job in found], [("ok-1", "succeeded"), ("r1", "running")]
        )
        self.assertIn("  output:   %s" % done["output_file"], jobs_mod.render(found[0], several=True))
        self.assertEqual(ws.read_text(found[0]["output_file"]), "the answer\n")
        act = present(jobs_mod.read_activity(self.workspace, found[1]))
        self.assertIn("activity: 2 tool uses", jobs_mod.render(found[1], act, several=True))


if __name__ == "__main__":
    unittest.main()
