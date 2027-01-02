"""``implement``'s units in processes of their own, on the fake writer.

Every process here is real: ``implement --detach`` starts the coordinator as
a stage worker, which starts one ``--stage unit`` worker per unit, each of
which starts the fake writer's CLI (``tests/fixtures/providers/fakewriter.py``,
cleared under ``verified.probing()`` in the test's temp home, which they all
inherit). No in-process spy can see their git calls, so the logging git shim
(``tests/fixtures/bin/git``, ``helpers.git_shim``) stands in front of git for
all of them.

* A stop, in both orders -- unit A completes before unit B commits, and
  B commits and stops before A completes -- and unit B writing the
  repository's common config from its worktree: exit 10 through ``jobs
  wait``; the shim logged no git call after the batch's stop flag was
  written; every worktree is still there; HEAD, the refs and the index are
  byte for byte as they were; nothing was merged.
* A clean detached batch of two units: exit 0, no scope stop anywhere,
  both merged.
* The ``LaunchSpec`` a detached unit on the fake writer is launched with
  hashes as a foreground run's does, and as its clearance's.
* The batch stop signals the batch's other jobs (``stage_runner``'s
  ``cancel_batch``), and no job of another batch.

Nothing waits on a fixed sleep alone: each wait polls a job record or a file
with a deadline, and the units are ordered by files the fake writer waits for.
"""

from __future__ import annotations

import glob
import json
import os
import subprocess
import sys
import time
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import FAKEWRITER, fakewriter_cleared, git_shim, run_cli
from test_stages_build import PLAN, ImplementCase, real, units_plan

from orchestra import execution_launch, execution_tree, home_state, stage_runner, stages_build, verified
from orchestra import jobs as jobs_mod
from orchestra import units as units_mod
from orchestra import workspace as ws

#: How long any one wait here may take before the test fails.
DEADLINE = 300.0

APP = "print('app')\n"
B = "b = 1\n"


class FakeWriterCase(ImplementCase):
    """A workflow whose writing seats are the fake writer, cleared in the temp home; two units approved."""

    _fakewriter: Any = None

    def configure(self, roles: Optional[Dict[str, Any]] = None, drop: Any = (), **blocks: Any) -> None:
        if self._fakewriter is None:
            self._fakewriter = fakewriter_cleared(self)
        writers = {"implementer": {"provider": FAKEWRITER}, "fixer": {"provider": FAKEWRITER}}
        super().configure(dict(roles or {}, **writers), drop, **blocks)

    def setUp(self) -> None:
        super().setUp()
        self.write("src/b.py", B)
        self.commit_all("b")
        self.batch_plan = units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], []))

    def places(self, **edits: Dict[str, Any]) -> None:
        """The fake writer's edits for the implementer, by the unit whose worktree runs them."""
        self.edits("implementer", places=edits)

    # -- waiting ------------------------------------------------------------

    def wait_until(self, done: Any, what: str) -> Any:
        deadline = time.monotonic() + DEADLINE
        while True:
            found = done()
            if found:
                return found
            if time.monotonic() > deadline:
                self.fail("gave up waiting for %s" % what)
            time.sleep(0.1)

    def all_jobs_ended(self) -> List[Dict[str, Any]]:
        """Every job of the workflow, once each has finished and no role run is live."""

        def ended() -> Optional[List[Dict[str, Any]]]:
            found = jobs_mod.list_jobs(self.workspace())
            if found and all(job.get("status") in jobs_mod.FINISHED for job in found):
                if not home_state.live_markers(self.store):
                    return found
            return None

        return self.wait_until(ended, "every job to end")

    def detached_implement(self) -> Dict[str, Any]:
        """``implement --detach`` with every process real, under the shim; what came of it.

        The shim's log is read once every job has ended and before ``jobs
        wait`` runs: ``jobs wait`` reads the repository too, and is the
        conductor looking, after the fact.
        """
        before = self.git_bytes()
        with git_shim(self) as log:
            code, out, err = run_cli("implement", "--detach")
            self.assertEqual(code, 0, out + err)
            job_id = str(jobs_mod.list_jobs(self.workspace())[0]["id"])
            jobs = self.all_jobs_ended()
            calls = log.calls()
            waited, wait_out, wait_err = run_cli("jobs", "wait", job_id, "--timeout", "60")
        return {
            "job": jobs_mod.read_job(self.workspace(), job_id) or {},
            "jobs": jobs,
            "calls": calls,
            "waited": waited,
            "said": wait_out + wait_err,
            "before": before,
        }

    # -- what is compared -----------------------------------------------------

    def git_bytes(self) -> Dict[str, bytes]:
        """HEAD, the index, every ref file and ``packed-refs`` of the main repository, as bytes."""
        git_dir = os.path.join(self.project, ".git")
        paths = [os.path.join(git_dir, name) for name in ("HEAD", "index", "packed-refs")]
        for parent, _dirs, files in os.walk(os.path.join(git_dir, "refs")):
            paths += [os.path.join(parent, name) for name in files]
        found: Dict[str, bytes] = {}
        for path in paths:
            if os.path.isfile(path):
                with open(path, "rb") as handle:
                    found[os.path.relpath(path, git_dir).replace(os.sep, "/")] = handle.read()
        return found

    def flag_written_at(self) -> float:
        flags = glob.glob(os.path.join(self.store.base, "batches", "*", home_state.BATCH_STOP))
        self.assertEqual(len(flags), 1, flags)
        # The clock the shim's ``at`` is from, taken once the flag was visible
        # (``set_batch_stop_held``): the file's mtime can be coarser than it, or lag it.
        with open(flags[0], encoding="utf-8") as handle:
            return float(json.load(handle)["at_epoch"])

    def outcome(self, unit: str) -> Dict[str, Any]:
        batches = glob.glob(os.path.join(self.store.base, "batches", "*"))
        self.assertEqual(len(batches), 1, batches)
        return home_state.read_unit_outcome(self.store, os.path.basename(batches[0]), unit) or {}

    def assert_stopper_ended(self, ran: Dict[str, Any], unit: str) -> None:
        """``unit``, which wrote the flag, ended stopped, or was cancelled before it could say so.

        The coordinator cancels every job of the batch once the flag is set
        (``stopped`` -> ``cancel_batch``), the one that set it included: that
        one may be signalled before it writes its outcome.
        """
        outcome = self.outcome(unit).get("status")
        job = next(j for j in ran["jobs"] if j.get("unit") == unit)
        if outcome is None:
            self.assertEqual(job.get("status"), "cancelled", job)
        else:
            self.assertEqual(outcome, "stopped")

    def assert_workers_logged(self, ran: Dict[str, Any]) -> None:
        """The shim stood in front of the workers' git, not only this process's."""
        parents = {call.get("ppid") for call in ran["calls"]}
        self.assertTrue(parents - {os.getpid()}, "the shim logged no git call of a worker")

    def assert_batch_stopped(self, ran: Dict[str, Any], kind: str = "ref") -> None:
        """Exit 10 by ``jobs wait``; no git after the flag; worktrees, HEAD, refs, index kept; no merge."""
        self.assertEqual(ran["job"].get("stage_exit"), 10, ran["job"])
        self.assertEqual(ran["waited"], 10, ran["said"])
        flagged = self.flag_written_at()
        late = [call for call in ran["calls"] if float(call["at"]) > flagged]
        self.assertEqual(late, [], "git ran after the stop flag was written")
        self.assert_workers_logged(ran)
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual(stop.get("kind"), kind, stop)
        self.assertEqual((self.state().get("scope_stop") or {}).get("kind"), kind)
        records = self.units()
        self.assertEqual(
            {name: str(r.get("status")) for name, r in records.items()},
            {
                "alpha": units_mod.RUNNING,
                "beta": units_mod.RUNNING,
            },
        )
        for name, record in records.items():
            with self.subTest(worktree=name):
                self.assertTrue(record.get("worktree"))
                self.assertTrue(os.path.isdir(str(record["worktree"])), record)
        self.assertEqual(self.worktree_dirs(), ["alpha", "beta"])
        self.assertEqual(self.git_bytes(), ran["before"])
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), APP)
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "b.py")), B)
        # Each unit that said what it cost is charged, and no run of a stopped batch is one that wrote.
        costly = [name for name in ("alpha", "beta") if self.outcome(name).get("run")]
        charged = [(event["unit"], event["status"]) for event in self.events("implementer")]
        self.assertEqual(charged, [(name, "failed") for name in costly])


class TestABatchThatStops(FakeWriterCase):
    """A stop in both orders, and one for the common config."""

    def test_b_unit_a_completes_before_unit_b_commits(self):
        self.approve(self.batch_plan)
        self.places(
            alpha={"files": {"src/app.py": "print('alpha')\n"}},
            beta={
                "files": {"src/b.py": "b = 2\n"},
                "commit": True,
                "wait_for": "{home}/repos/*/batches/*/units/alpha.json",
            },
        )
        ran = self.detached_implement()
        self.assert_batch_stopped(ran)
        self.assertEqual(self.outcome("alpha").get("status"), "ok")
        self.assertIn("alpha", [event["unit"] for event in self.events("implementer")], "its cost is lost")
        self.assert_stopper_ended(ran, "beta")

    def test_b_unit_b_stops_before_unit_a_completes(self):
        self.approve(self.batch_plan)
        self.places(
            alpha={
                "files": {"src/app.py": "print('alpha')\n"},
                "wait_for": "{home}/repos/*/batches/*/" + home_state.BATCH_STOP,
            },
            beta={"files": {"src/b.py": "b = 2\n"}, "commit": True},
        )
        ran = self.detached_implement()
        self.assert_batch_stopped(ran)
        self.assertNotEqual(self.outcome("alpha").get("status"), "ok", "unit A completed")
        self.assert_stopper_ended(ran, "beta")

    def test_c_unit_b_writes_the_common_config_from_its_worktree(self):
        self.approve(self.batch_plan)
        config = os.path.join(self.project, ".git", "config")
        with open(config, "rb") as handle:
            before = handle.read()
        self.places(
            alpha={"files": {"src/app.py": "print('alpha')\n"}},
            beta={"files": {"src/b.py": "b = 2\n"}, "config": {"devorchestra.test": "touched"}},
        )
        ran = self.detached_implement()
        self.assert_batch_stopped(ran)
        with open(config, "rb") as handle:
            self.assertNotEqual(handle.read(), before, "the common config was not written")


class TestACleanDetachedBatch(FakeWriterCase):
    """A clean batch, and the ``LaunchSpec`` a detached unit is launched with."""

    def test_two_units_merge_with_no_stop_anywhere(self):
        self.approve(self.batch_plan)
        self.places(
            alpha={"files": {"src/app.py": "print('alpha')\n"}},
            beta={"files": {"src/b.py": "b = 2\n"}},
        )
        ran = self.detached_implement()
        self.assertEqual(ran["job"].get("stage_exit"), 0, ran["job"])
        self.assertEqual(ran["waited"], 0, ran["said"])
        self.assert_workers_logged(ran)
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertNotIn("scope_stop", self.state())
        self.assertEqual(glob.glob(os.path.join(self.store.base, "batches", "*", home_state.BATCH_STOP)), [])
        self.assertEqual(self.statuses(), {"alpha": units_mod.MERGED, "beta": units_mod.MERGED})
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('alpha')\n")
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "b.py")), "b = 2\n")
        self.assertEqual([e["unit"] for e in self.events("implementer")], ["alpha", "beta"])
        self.assertEqual(self.worktree_dirs(), [])
        units = [job for job in ran["jobs"] if (job.get("stage_run") or {}).get("stage") == "unit"]
        self.assertEqual(sorted(job.get("stage_exit") for job in units), [0, 0])

    def test_a_detached_unit_launches_as_a_foreground_run_does(self):
        log = os.path.join(self.tmp, "specs")
        self.set_env("FAKEWRITER_SPEC_LOG", log)
        self.approve(PLAN)
        self.edits("implementer", files={"src/app.py": "print('in place')\n"})
        code, out, err = run_cli("implement")
        self.assertEqual(code, 0, out + err)
        foreground = self.specs(log)
        self.assertEqual([entry["pid"] for entry in foreground], [os.getpid()])
        self.approve(self.batch_plan)
        self.places(
            alpha={"files": {"src/app.py": "print('alpha')\n"}}, beta={"files": {"src/b.py": "b = 2\n"}}
        )
        ran = self.detached_implement()
        self.assertEqual(ran["waited"], 0, ran["said"])
        detached = self.specs(log)[1:]
        self.assertEqual(len(detached), 2)
        self.assertNotIn(os.getpid(), [entry["pid"] for entry in detached])
        self.assertEqual({real(entry["cwd"]) for entry in detached} & {real(self.project)}, set())
        cleared = ws.read_json(verified.roles_record_path(FAKEWRITER), {}) or {}
        expected = cleared["roles"]["implementer"]["launch_spec"]
        self.assertEqual({entry["spec"] for entry in foreground + detached}, {expected})

    def specs(self, directory: str) -> List[Dict[str, Any]]:
        found = []
        for name in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                found.append(json.load(handle))
        return found


class TestTheBatchStopCancelsTheOtherJobs(FakeWriterCase):
    """A scope stop in a batch signals that batch's other running jobs, by ``jobs.cancel`` only."""

    def sleeper(self) -> subprocess.Popen:
        # Started as a detached worker is: leading its own group, which is the
        # only kind of pid ``kill_tree`` signals on POSIX.
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"], **execution_launch.spawn_kwargs()
        )
        self.addCleanup(self.reap, child)
        return child

    def reap(self, child: subprocess.Popen) -> None:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=60)

    def job(self, child: subprocess.Popen, batch: str, unit: str) -> str:
        workspace = self.workspace()
        job_id = jobs_mod.new_job_id("unit")
        jobs_mod.write_job(
            workspace,
            {
                "id": job_id,
                "stage": "unit",
                "status": "running",
                "started_at": ws.utcnow(),
                "claimed_at": ws.utcnow(),
                "command": [],
                "pid": child.pid,
                "pid_started": execution_tree.process_started(child.pid),
                "container": workspace.container,
                "workflow": workspace.workflow,
                "stage_run": {"stage": "unit", "args": {"unit": unit, "batch": batch}, "batch": batch},
            },
        )
        return job_id

    def test_the_other_jobs_of_the_batch_are_cancelled_and_no_other(self):
        mine, other = self.sleeper(), self.sleeper()
        stopped = self.job(mine, "batch-1", "alpha")
        elsewhere = self.job(other, "batch-2", "gamma")
        # The coordinators' records, where cancel_batch finds each batch's jobs.
        home_state.record_batch(self.store, "batch-1", self.workspace().workflow, ["alpha"], [stopped])
        home_state.record_batch(self.store, "batch-2", self.workspace().workflow, ["gamma"], [elsewhere])
        stage_runner.record_scope_stop(self.workspace(), self.store, "ref", ["HEAD moved"], batch="batch-1")
        self.assertEqual(mine.wait(timeout=DEADLINE), mine.returncode)
        self.assertIsNotNone(mine.returncode)
        self.assertEqual((jobs_mod.read_job(self.workspace(), stopped) or {}).get("status"), "cancelled")
        self.assertIsNone(other.poll(), "a job of another batch was signalled")
        self.assertEqual((jobs_mod.read_job(self.workspace(), elsewhere) or {}).get("status"), "running")
        self.assertEqual((home_state.batch_stopped(self.store, "batch-1") or {}).get("kind"), "ref")
        self.assertIsNone(home_state.batch_stopped(self.store, "batch-2"))

    def coordinator_stopped(self, batch: str) -> Optional[Dict[str, Any]]:
        """``_UnitsRun.stopped`` for ``batch``, as the coordinator calls it once the flag is up."""
        run = mock.Mock(store=self.store, workspace=self.workspace(), _outcomes=lambda *_: {})
        return stages_build._UnitsRun.stopped(run, batch, [])

    def test_a_flag_alone_is_recorded_before_its_worker_is_signalled(self):
        """The unit may not have recorded the stop yet: the coordinator does, then cancels."""
        worker = self.sleeper()
        job = self.job(worker, "batch-1", "beta")
        home_state.record_batch(self.store, "batch-1", self.workspace().workflow, ["beta"], [job])
        home_state.set_batch_stop(self.store, "batch-1", "ref", ["HEAD moved"])
        seen: List[Any] = []
        cancel = jobs_mod.cancel

        def signalled(workspace: Any, job_id: str) -> Any:
            stop, state = home_state.read_stop(self.store), self.state().get("scope_stop")
            seen.append([(found or {}).get("kind") for found in (stop, state)])
            return cancel(workspace, job_id)

        with mock.patch.object(jobs_mod, "cancel", signalled):
            found = self.coordinator_stopped("batch-1")
        self.assertEqual((found or {}).get("kind"), "ref")
        self.assertEqual(seen[:1], [["ref", "ref"]], "the worker was signalled before the stop was recorded")
        self.assertEqual((jobs_mod.read_job(self.workspace(), job) or {}).get("status"), "cancelled")

    def test_the_unit_and_the_coordinator_record_one_stop(self):
        home_state.record_batch(self.store, "batch-1", self.workspace().workflow, ["beta"], [])
        stage_runner.record_scope_stop(self.workspace(), self.store, "ref", ["HEAD moved"], batch="batch-1")
        self.coordinator_stopped("batch-1")
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual((stop.get("kind"), stop.get("later")), ("ref", None), stop)

    def test_a_batch_with_no_stop_records_none(self):
        home_state.record_batch(self.store, "batch-1", self.workspace().workflow, ["beta"], [])
        self.assertIsNone(self.coordinator_stopped("batch-1"))
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertNotIn("scope_stop", self.state())


if __name__ == "__main__":
    unittest.main()
