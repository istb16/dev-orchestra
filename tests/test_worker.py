"""The worker: it runs only the job it was started for, in reading modes only."""

from __future__ import annotations

import contextlib
import io
import json
import os
import types
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from helpers import IsolatedCase

from orchestra import activity, worker, worktrees
from orchestra import config as config_mod
from orchestra import jobs as jobs_mod
from orchestra import workspace as ws
from orchestra.providers.base import RunResult
from orchestra.providers.mock import MockProvider


class _Spawned:
    """Stands in for the worker process ``jobs.start`` spawns; starts nothing."""

    pid = 4242

    def __init__(self, command: List[str], **_: Any) -> None:
        pass


def result(ok: bool = True, exit_code: int = 0, stdout: str = "the answer", stderr: str = "", **kw: Any):
    return RunResult(ok, exit_code, stdout, stderr, ["mock"], 0.1, **kw)


class WorkerCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = ws.Workspace(self.project)
        os.makedirs(jobs_mod.jobs_dir(self.workspace), exist_ok=True)

    def job(
        self, mode: str = "plan", prompt: str = "go", provider: str = "mock", **fields: Any
    ) -> Tuple[Dict[str, Any], List[str]]:
        """A recorded job and the argv it was started with, as ``jobs.start`` writes them."""
        job_id = jobs_mod.new_job_id("architect")
        prompt_file = os.path.join(jobs_mod.jobs_dir(self.workspace), "%s.prompt" % job_id)
        ws.write_text(prompt_file, prompt)
        job_file = jobs_mod.job_path(self.workspace, job_id)
        argv = [
            worker.COMMAND,
            "--mode",
            mode,
            "--provider",
            provider,
            "--prompt-file",
            prompt_file,
            "--job-file",
            job_file,
        ]
        job = {
            "id": job_id,
            "stage": "architect",
            "status": "starting",
            "command": list(argv),
            "prompt_file": prompt_file,
            "output_file": jobs_mod.output_path(self.workspace, job_id),
            "cwd": self.workspace.root,
            "container": self.workspace.container,
            "workflow": self.workspace.workflow,
        }
        job.update(fields)
        jobs_mod.write_job(self.workspace, job)
        return job, argv

    def unit_tree(self, name: str = "abcd1234-unit") -> str:
        """A directory where this repository's unit worktrees are made."""
        tree = os.path.join(worktrees.units_dir(self.project), name)
        os.makedirs(tree, exist_ok=True)
        return tree

    def run_worker(self, argv: List[str], root: Optional[str] = None) -> Tuple[int, str]:
        """Run the worker in this process; the SIGTERM handler it installs is kept in ``self.sigterm``."""
        err = io.StringIO()
        # The worker hardens git through os.environ; that stays in this call.
        with (
            contextlib.redirect_stderr(err),
            mock.patch.object(worker.execution_tree, "end_children_on_sigterm") as installed,
            mock.patch.dict(os.environ),
        ):
            code = worker.main(argv, root=root or self.workspace.root)
        self.sigterm = installed
        return code, err.getvalue()

    def pid_alive_but(self, dead: Any = (), alive: Any = ()) -> Any:
        """``execution_tree.pid_alive`` as the jobs module sees it, with these pids decided."""
        real = jobs_mod.execution_tree.pid_alive

        def answer(pid: int) -> bool:
            if pid in dead:
                return False
            if pid in alive:
                return True
            return real(pid)

        return mock.patch.object(jobs_mod.execution_tree, "pid_alive", answer)

    def recorded(self, job: Dict[str, Any]) -> Dict[str, Any]:
        found = jobs_mod.read_job(self.workspace, job["id"])
        assert found is not None
        return found

    def raw(self, job: Dict[str, Any]) -> bytes:
        with open(jobs_mod.job_path(self.workspace, job["id"]), "rb") as handle:
            return handle.read()

    def assert_refused(self, job: Dict[str, Any], argv: List[str], said: str) -> None:
        code, err = self.run_worker(argv)
        self.assertEqual(code, 2, err)
        record = self.recorded(job)
        self.assertEqual(record["status"], "failed")
        self.assertIn(said, record["error"])

    def run_with(self, job_argv: Tuple[Dict[str, Any], List[str]], run: Any) -> Tuple[int, Dict[str, Any]]:
        """Run the job with ``MockProvider.run`` replaced by ``run``; the code and the record."""
        job, argv = job_argv
        with mock.patch.object(MockProvider, "run", run):
            code, _ = self.run_worker(argv)
        return code, self.recorded(job)


class TestItRunsItsJob(WorkerCase):
    def test_a_reading_job_runs_and_records_its_outcome(self):
        for mode in ("plan", "review"):
            with self.subTest(mode=mode):
                job, argv = self.job(mode=mode)
                code, err = self.run_worker(argv)
                self.assertEqual(code, 0, err)
                record = self.recorded(job)
                self.assertEqual(record["status"], "succeeded")
                self.assertGreater(os.path.getsize(record["output_file"]), 0)

    def test_a_job_of_a_named_workflow_is_its_own(self):
        named = ws.Workspace(self.project, workflow="side")
        os.makedirs(jobs_mod.jobs_dir(named), exist_ok=True)
        self.workspace = named
        job, argv = self.job()
        code, err = self.run_worker(argv, root=self.project)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded(job)["status"], "succeeded")

    def test_the_job_file_given_with_an_equals_sign_is_read(self):
        job, argv = self.job()
        index = argv.index("--job-file")
        argv = [*argv[:index], "--job-file=%s" % argv[index + 1]]
        jobs_mod.write_job(self.workspace, dict(job, command=list(argv)))
        code, err = self.run_worker(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded(job)["status"], "succeeded")

    def test_a_second_job_file_writes_nothing(self):
        """Two ``--job-file``: argparse would take the last, the lock the first."""
        job, argv = self.job()
        job_file = jobs_mod.job_path(self.workspace, job["id"])
        argv = [*argv, "--job-file", job_file]
        jobs_mod.write_job(self.workspace, dict(job, command=list(argv)))
        with open(job_file, "rb") as handle:
            raw = handle.read()
        code, err = self.run_worker(argv)
        self.assertEqual(code, 2)
        self.assertIn("nothing was written", err)
        with open(job_file, "rb") as handle:
            self.assertEqual(handle.read(), raw)

    def test_the_runs_warnings_are_recorded_with_its_outcome(self):
        def run(*_a: Any, **_k: Any):
            sink = activity.current()
            assert sink is not None
            sink.add(activity.Activity(["Read a.py"], None))
            return result(warnings=["read-only is unenforced"])

        job, argv = self.job()
        code, record = self.run_with((job, argv), run)
        self.assertEqual(code, 0)
        self.assertEqual((record["status"], record["exit_code"]), ("succeeded", 0))
        self.assertEqual(record["warnings"], ["read-only is unenforced"])
        # The tool lines went beside the job, where `jobs show` reads them.
        path = jobs_mod.activity_path(jobs_mod.job_path(self.workspace, job["id"]))
        self.assertTrue(os.path.isfile(path))
        self.assertIn("Read a.py", ws.read_text(path))

    def test_the_sigterm_handler_is_given_the_jobs_stop_note(self):
        """`jobs cancel` ends the CLI through this handler, and reads what it could not end there."""
        job, argv = self.job()
        code, err = self.run_worker(argv)
        self.assertEqual(code, 0, err)
        job_file = jobs_mod.job_path(self.workspace, job["id"])
        self.sigterm.assert_called_once_with(jobs_mod.stop_note_path(job_file))

    def test_a_job_started_in_a_configured_workspace_directory_runs(self):
        """The container ``workspace.dir`` names, not the default ``.ai``."""
        configured = os.path.join(self.project, "work")
        config_mod.write_config_file(
            config_mod.global_config_path(), {"version": 2, "workspace": {"dir": configured}}, "global"
        )
        self.workspace = ws.Workspace(self.project, configured, "flow")
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            job = jobs_mod.start(self.workspace, "architect", list(TestAJobStartRecorded.ARGV), prompt="look")
        code, err = self.run_worker(job["command"], root=self.project)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded(job)["status"], "succeeded")

    def test_a_run_without_warnings_records_none(self):
        _, record = self.run_with(self.job(), lambda *a, **k: result())
        self.assertNotIn("warnings", record)


class TestAJobStartRecorded(WorkerCase):
    """What ``jobs.start`` writes is what the worker accepts."""

    ARGV = (
        worker.COMMAND,
        "--mode",
        "plan",
        "--provider",
        "mock",
        "--prompt-file",
        jobs_mod.PROMPT_FILE,
        "--job-file",
        jobs_mod.JOB_FILE,
    )

    def start(self, **kwargs: Any) -> Dict[str, Any]:
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            return jobs_mod.start(self.workspace, "architect", list(self.ARGV), prompt="look", **kwargs)

    def test_a_job_with_the_default_cwd_runs(self):
        job = self.start()
        code, err = self.run_worker(job["command"])
        self.assertEqual(code, 0, err)
        record = self.recorded(job)
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["pid"], os.getpid())

    def test_a_job_in_its_units_worktree_runs_there(self):
        tree = self.unit_tree()
        job = self.start(unit="unit", worktree=tree, cwd=tree)
        seen: List[Optional[str]] = []

        def run(_self, prompt, mode, cwd=None, **_):
            seen.append(cwd)
            return result()

        with mock.patch.object(MockProvider, "run", run):
            code, err = self.run_worker(job["command"])
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, [os.path.abspath(tree)])
        self.assertEqual(self.recorded(job)["status"], "succeeded")


class TestRefusals(WorkerCase):
    def test_a_writing_mode_is_refused(self):
        job, argv = self.job(mode="implement")
        self.assert_refused(job, argv, "mode 'implement' is refused")

    def test_an_unknown_mode_is_refused(self):
        job, argv = self.job(mode="push")
        self.assert_refused(job, argv, "mode 'push' is refused")

    def with_role(self, role: str, mode: str = "plan") -> Tuple[Dict[str, Any], List[str]]:
        job, argv = self.job(mode=mode)
        argv = [*argv, "--role", role]
        jobs_mod.write_job(self.workspace, dict(job, command=list(argv)))
        return job, argv

    def test_a_writing_role_is_refused(self):
        """Writing roles are the stage worker's, never this one's."""
        for role in ("implementer", "fixer"):
            for mode in ("plan", "implement"):
                with self.subTest(role=role, mode=mode):
                    job, argv = self.with_role(role, mode)
                    said = (
                        "writes: a writing role runs only through a stage" if mode == "plan" else "is refused"
                    )
                    self.assert_refused(job, argv, said)

    def test_the_conductor_and_an_unknown_role_are_refused(self):
        for role, said in (("conductor", "never launched"), ("nobody", "unknown role 'nobody'")):
            with self.subTest(role=role):
                job, argv = self.with_role(role)
                self.assert_refused(job, argv, said)

    def test_a_role_of_another_mode_is_refused(self):
        job, argv = self.with_role("code_reviewer", "plan")
        self.assert_refused(job, argv, "role 'code_reviewer' runs in review mode, not plan")

    def test_a_reading_role_runs_as_that_role(self):
        seen: List[Any] = []

        def run(*_a: Any, **kwargs: Any):
            seen.append(kwargs.get("role"))
            return result()

        for role, mode in (("architect", "plan"), ("code_reviewer", "review"), ("judge_cast", "review")):
            with self.subTest(role=role):
                seen.clear()
                code, record = self.run_with(self.with_role(role, mode), run)
                self.assertEqual(code, 0)
                self.assertEqual(record["status"], "succeeded")
                self.assertEqual(seen, [role])

    def test_a_reading_role_reaches_the_mock_run(self):
        """Through ``Provider.run`` itself: the role's gates pass and the mock records it."""
        trace = os.path.join(self.tmp, "trace.jsonl")
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_TRACE": trace}):
            job, argv = self.with_role("design_reviewer", "review")
            code, err = self.run_worker(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded(job)["status"], "succeeded")
        line = json.loads(ws.read_text(trace).splitlines()[-1])
        self.assertEqual(line["role"], "design_reviewer")
        self.assertEqual(line["env_guard"]["GIT_ALLOW_PROTOCOL"], "dev-orchestra-none")

    def test_the_worker_hardens_git_first(self):
        _, argv = self.job()
        with mock.patch.object(worker.push_guard, "harden_cli_git_env") as harden:
            code, err = self.run_worker(argv)
        self.assertEqual(code, 0, err)
        harden.assert_called_once_with()

    def test_argv_other_than_the_recorded_command_is_refused(self):
        job, argv = self.job()
        changed = list(argv)
        changed[changed.index("--provider") + 1] = "claude"
        self.assert_refused(job, changed, "not the command its job recorded")

    def test_a_prompt_file_other_than_the_recorded_one_is_refused(self):
        job, argv = self.job()
        elsewhere = os.path.join(self.tmp, "other.prompt")
        ws.write_text(elsewhere, "do something else")
        jobs_mod.write_job(self.workspace, dict(job, prompt_file=elsewhere))
        self.assert_refused(job, argv, "not the one the job recorded")

    def test_a_cwd_that_is_neither_the_root_nor_the_worktree_is_refused(self):
        job, argv = self.job(cwd=self.tmp)
        self.assert_refused(job, argv, "neither the workspace root nor the job's worktree")

    def test_a_relative_cwd_is_refused(self):
        """Even one naming the root from where the worker stands: jobs.start records it absolute."""
        os.chdir(self.project)
        for cwd in (".", os.path.join("..", os.path.basename(self.project))):
            with self.subTest(cwd=cwd):
                job, argv = self.job(cwd=cwd)
                self.assert_refused(job, argv, "neither the workspace root nor the job's worktree")

    def test_the_jobs_worktree_is_an_allowed_cwd(self):
        tree = self.unit_tree()
        job, argv = self.job(cwd=tree, worktree=tree)
        code, err = self.run_worker(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.recorded(job)["status"], "succeeded")

    def test_a_worktree_outside_the_units_directory_is_refused(self):
        """The job file names both its cwd and its worktree, so the worktree is checked on its own."""
        outside = os.path.join(self.tmp, "home-of-someone")
        os.makedirs(outside)
        for tree in (outside, worktrees.units_dir(self.project), os.path.join(self.tmp, "project.units-x")):
            with self.subTest(tree=tree):
                os.makedirs(tree, exist_ok=True)
                job, argv = self.job(cwd=tree, worktree=tree, unit="unit")
                self.assert_refused(job, argv, "is not under")

    def test_a_link_in_the_units_directory_to_elsewhere_is_refused(self):
        outside = os.path.join(self.tmp, "elsewhere")
        os.makedirs(outside)
        link = os.path.join(worktrees.units_dir(self.project), "abcd1234-link")
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks cannot be created here")
        job, argv = self.job(cwd=link, worktree=link, unit="unit")
        self.assert_refused(job, argv, "is not under")

    def test_a_provider_that_does_not_hold_its_cli_to_reading_is_refused(self):
        """agy has no read-only mode: a plan job naming it would run a CLI that writes."""
        for mode in ("plan", "review"):
            with self.subTest(mode=mode):
                job, argv = self.job(mode=mode, provider="agy")
                said = "provider 'agy' is refused: its read-only enforcement is unenforced"
                self.assert_refused(job, argv, said)

    def test_only_verified_and_partial_enforcement_run(self):
        for status, runs in (
            ("verified", True),
            ("partial", True),
            ("unenforced", False),
            ("unspecified", False),
            ("unsupported", False),
            ("unverified", False),
        ):
            with self.subTest(status=status):
                job, argv = self.job()
                report = {"status": status, "detail": "as reported"}
                with mock.patch.object(MockProvider, "read_only_enforcement", lambda self, r=report: dict(r)):
                    code, err = self.run_worker(argv)
                record = self.recorded(job)
                if runs:
                    self.assertEqual((code, record["status"]), (0, "succeeded"), err)
                else:
                    self.assertEqual((code, record["status"]), (2, "failed"))
                    self.assertIn("read-only enforcement is %s" % status, record["error"])

    def test_an_unknown_provider_is_refused(self):
        job, argv = self.job(provider="nosuch")
        self.assert_refused(job, argv, "unknown provider 'nosuch'")


class TestWhatIsAlreadyDecided(WorkerCase):
    def test_a_finished_job_is_not_run_again(self):
        for status in jobs_mod.FINISHED:
            with self.subTest(status=status):
                job, argv = self.job(status=status, output="done")
                before = self.raw(job)
                code, err = self.run_worker(argv)
                self.assertEqual(code, 2)
                self.assertIn("already finished", err)
                self.assertEqual(self.raw(job), before)

    def test_a_job_finished_after_it_was_read_is_not_claimed(self):
        """Cancelled between the worker's read and its claim: it stays cancelled."""
        job, argv = self.job()
        job_file = jobs_mod.job_path(self.workspace, job["id"])
        original = worker.check

        def check_then_cancelled(*args: Any):
            parsed = original(*args)
            jobs_mod.finish(job_file, "cancelled", error="cancelled by request", workspace=self.workspace)
            return parsed

        ran: List[str] = []
        with (
            mock.patch.object(worker, "check", check_then_cancelled),
            mock.patch.object(MockProvider, "run", lambda *a, **k: ran.append("run") or result()),
        ):
            code, err = self.run_worker(argv)
        self.assertEqual(code, 2)
        self.assertIn("nothing was run", err)
        self.assertEqual(ran, [])
        record = self.recorded(job)
        self.assertEqual(record["status"], "cancelled")
        self.assertNotIn("claimed_at", record)

    #: A pid standing for another worker; whether it is alive is patched, not found.
    HOLDER = 987_654

    def test_a_job_another_live_worker_claimed_is_not_run_twice(self):
        holder = self.HOLDER
        job, argv = self.job(status="running", pid=holder, claimed_at="2026-12-10T00:00:00Z")
        before = self.raw(job)
        ran: List[str] = []
        with (
            self.pid_alive_but(alive=(holder,)),
            mock.patch.object(MockProvider, "run", lambda *a, **k: ran.append("run") or result()),
        ):
            code, err = self.run_worker(argv)
        self.assertEqual(code, 2)
        self.assertIn("worker pid %d already holds the job" % holder, err)
        self.assertEqual(ran, [])
        self.assertEqual(self.raw(job), before)

    def test_a_job_whose_worker_died_is_claimed_and_run(self):
        """A crashed worker's claim does not keep the job from running."""
        holder = self.HOLDER
        job, argv = self.job(status="running", pid=holder, claimed_at="2026-12-10T00:00:00Z")
        ran: List[str] = []
        with (
            self.pid_alive_but(dead=(holder,)),
            mock.patch.object(MockProvider, "run", lambda *a, **k: ran.append("run") or result()),
        ):
            code, err = self.run_worker(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(ran, ["run"])
        record = self.recorded(job)
        self.assertEqual((record["status"], record["pid"]), ("succeeded", os.getpid()))
        self.assertNotEqual(record["claimed_at"], "2026-12-10T00:00:00Z")

    def test_a_job_this_worker_already_claimed_is_run(self):
        """Its own pid on the record is no other worker's hold."""
        job, argv = self.job(status="running", pid=os.getpid(), claimed_at="2026-12-10T00:00:00Z")
        ran: List[str] = []
        with mock.patch.object(MockProvider, "run", lambda *a, **k: ran.append("run") or result()):
            code, err = self.run_worker(argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(ran, ["run"])
        self.assertEqual(self.recorded(job)["status"], "succeeded")


class TestARefusalUnderTheLock(WorkerCase):
    """A refused worker marks its job failed only when the job is still its to mark."""

    HOLDER = TestWhatIsAlreadyDecided.HOLDER

    def test_a_job_cancelled_before_the_refusal_stays_cancelled(self):
        job, argv = self.job(mode="implement")
        job_file = jobs_mod.job_path(self.workspace, job["id"])
        original = worker.check

        def cancelled_then_checked(*args: Any):
            jobs_mod.finish(job_file, "cancelled", error="cancelled by request", workspace=self.workspace)
            return original(*args)

        with mock.patch.object(worker, "check", cancelled_then_checked):
            code, err = self.run_worker(argv)
        self.assertEqual(code, 2)
        self.assertIn("mode 'implement' is refused", err)
        self.assertIn("left as it is", err)
        record = self.recorded(job)
        self.assertEqual((record["status"], record["error"]), ("cancelled", "cancelled by request"))

    def test_a_mismatched_worker_leaves_a_job_a_live_worker_holds(self):
        """A second worker with another ``--provider`` must not end the job the first one runs."""
        holder = self.HOLDER
        job, argv = self.job(status="running", pid=holder, claimed_at="2026-12-10T00:00:00Z")
        changed = list(argv)
        changed[changed.index("--provider") + 1] = "claude"
        before = self.raw(job)
        with self.pid_alive_but(alive=(holder,)):
            code, err = self.run_worker(changed)
        self.assertEqual(code, 2)
        self.assertIn("not the command its job recorded", err)
        self.assertIn("worker pid %d already holds the job" % holder, err)
        self.assertEqual(self.raw(job), before)

    def test_a_job_a_dead_worker_held_is_marked_failed(self):
        holder = self.HOLDER
        job, argv = self.job(status="running", pid=holder, claimed_at="2026-12-10T00:00:00Z")
        changed = list(argv)
        changed[changed.index("--provider") + 1] = "claude"
        with self.pid_alive_but(dead=(holder,)):
            code, _ = self.run_worker(changed)
        self.assertEqual(code, 2)
        record = self.recorded(job)
        self.assertEqual(record["status"], "failed")
        self.assertIn("not the command its job recorded", record["error"])


class TestWhenTheRunGoesWrong(WorkerCase):
    """Every way the run can fail ends the job failed, never left running."""

    def test_a_failed_run_records_its_stderr(self):
        code, record = self.run_with(self.job(), lambda *a, **k: result(False, 3, "", "the CLI broke\n"))
        self.assertEqual(code, 1)
        outcome = (record["status"], record["error"], record["exit_code"])
        self.assertEqual(outcome, ("failed", "the CLI broke", 3))

    def test_a_failed_run_with_nothing_on_stderr_names_its_exit_code(self):
        code, record = self.run_with(self.job(), lambda *a, **k: result(False, 7, "", "  "))
        self.assertEqual(code, 1)
        self.assertEqual(record["error"], "the provider exited 7")

    def test_a_run_that_raises_is_recorded_failed(self):
        def boom(*_a: Any, **_k: Any):
            raise RuntimeError("boom")

        code, record = self.run_with(self.job(), boom)
        self.assertEqual(code, 1)
        self.assertEqual((record["status"], record["error"]), ("failed", "RuntimeError: boom"))

    def test_a_prompt_file_gone_before_the_run_fails_the_job(self):
        job, argv = self.job()
        os.remove(job["prompt_file"])
        ran: List[str] = []
        code, record = self.run_with((job, argv), lambda *a, **k: ran.append("run") or result())
        self.assertEqual(code, 1)
        self.assertEqual(record["status"], "failed")
        self.assertIn("does not exist", record["error"])
        self.assertEqual(ran, [])

    def test_a_prompt_file_that_cannot_be_read_fails_the_job(self):
        """There, but not UTF-8: failed with why, never left running."""
        job, argv = self.job()
        with open(job["prompt_file"], "wb") as handle:
            handle.write(b"\xff\xfe not \x80 text")
        ran: List[str] = []
        code, record = self.run_with((job, argv), lambda *a, **k: ran.append("run") or result())
        self.assertEqual(code, 1)
        self.assertEqual(record["status"], "failed")
        self.assertIn("cannot be read", record["error"])
        self.assertEqual(ran, [])

    def test_a_deadline_that_is_not_a_positive_number_is_the_default(self):
        for value, expected in (
            (None, worker.DEFAULT_TIMEOUT_SECONDS),
            (0, worker.DEFAULT_TIMEOUT_SECONDS),
            (-5, worker.DEFAULT_TIMEOUT_SECONDS),
            ("30", worker.DEFAULT_TIMEOUT_SECONDS),
            (True, worker.DEFAULT_TIMEOUT_SECONDS),
            (12.7, 12),
            (0.2, 1),
        ):
            with self.subTest(value=value):
                seen: List[Any] = []

                def run(_self, prompt, mode, timeout=None, seen=seen, **_):
                    seen.append(timeout)
                    return result()

                code, _ = self.run_with(self.job(timeout_seconds=value), run)
                self.assertEqual((code, seen), (0, [expected]))


class TestAJobFileOutsideTheJobsDirectory(WorkerCase):
    def test_it_exits_2_and_leaves_the_file_byte_for_byte(self):
        job, argv = self.job()
        outside = os.path.join(self.tmp, "%s.json" % job["id"])
        raw = self.raw(job)
        with open(outside, "wb") as handle:
            handle.write(raw)
        moved = [outside if word == jobs_mod.job_path(self.workspace, job["id"]) else word for word in argv]
        code, err = self.run_worker(moved)
        self.assertEqual(code, 2)
        self.assertIn("nothing was written", err)
        with open(outside, "rb") as handle:
            self.assertEqual(handle.read(), raw)

    def test_a_missing_or_foreign_job_file_writes_nothing(self):
        for job_file in (None, os.path.join(self.tmp, "absent.json"), os.path.join(self.tmp, "notes.txt")):
            with self.subTest(job_file=job_file):
                argv = [worker.COMMAND, "--mode", "plan", "--provider", "mock", "--prompt-file", "p"]
                if job_file:
                    argv += ["--job-file", job_file]
                code, _ = self.run_worker(argv)
                self.assertEqual(code, 2)
                self.assertFalse(job_file and os.path.exists(job_file))

    def test_the_jobs_directory_of_another_workspace_is_outside(self):
        other = os.path.join(self.tmp, "other-project")
        os.makedirs(os.path.join(other, ".git"))
        theirs = ws.Workspace(other)
        os.makedirs(jobs_mod.jobs_dir(theirs))
        job_file = os.path.join(jobs_mod.jobs_dir(theirs), "architect-x.json")
        ws.write_text(job_file, '{"id": "architect-x", "status": "starting"}\n')
        with open(job_file, "rb") as handle:
            raw = handle.read()
        code, _ = self.run_worker([worker.COMMAND, "--job-file", job_file])
        self.assertEqual(code, 2)
        with open(job_file, "rb") as handle:
            self.assertEqual(handle.read(), raw)

    def test_a_job_started_in_another_repository_is_left_byte_for_byte(self):
        """The record's own container and workflow do not make it this workspace's."""
        other = os.path.join(self.tmp, "other-project")
        os.makedirs(os.path.join(other, ".git"))
        theirs = ws.Workspace(other, workflow="flow")
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            job = jobs_mod.start(theirs, "architect", list(TestAJobStartRecorded.ARGV), prompt="look")
        job_file = jobs_mod.job_path(theirs, job["id"])
        with open(job_file, "rb") as handle:
            raw = handle.read()
        code, err = self.run_worker(job["command"])
        self.assertEqual(code, 2)
        self.assertIn("nothing was written", err)
        with open(job_file, "rb") as handle:
            self.assertEqual(handle.read(), raw)

    def test_a_job_whose_output_file_is_elsewhere_is_refused(self):
        elsewhere = os.path.join(self.tmp, "stolen.txt")
        job, argv = self.job(output_file=elsewhere)
        self.assert_refused(job, argv, "output file")
        self.assertFalse(os.path.exists(elsewhere))

    def test_a_job_file_that_holds_no_job_writes_nothing(self):
        for content in ("[]\n", "{not json\n", '"a string"\n'):
            with self.subTest(content=content):
                job_file = jobs_mod.job_path(self.workspace, jobs_mod.new_job_id("architect"))
                ws.write_text(job_file, content)
                code, err = self.run_worker([worker.COMMAND, "--job-file", job_file])
                self.assertEqual(code, 2)
                self.assertIn("nothing was written", err)
                with open(job_file, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), content)


if __name__ == "__main__":
    unittest.main()
