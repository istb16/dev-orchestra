"""One directory per workflow, and which workflow a command belongs to.

`.ai/` used to be one directory per project. Two sessions working in the same
checkout therefore shared `plan.md`, the review reports, the budgets and the
round counter -- and neither announced itself, so the first session's plan was
simply overwritten and its budget spent by the other one.

Two halves to the fix, and both are tested here: artifacts move to
`.ai/workflows/<id>/`, and the id is resolved the same way from every command
in one session.
"""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from typing import Any
from unittest import mock

from helpers import IsolatedCase

from orchestra import workflow as wf
from orchestra import workspace as ws


class TestTheId(unittest.TestCase):
    def test_a_session_always_resolves_to_the_same_workflow(self):
        """The reason a session id is preferred over the pointer file: it needs
        no agreement between processes, so two sessions cannot race for it."""
        self.assertEqual(wf.from_session("session-a"), wf.from_session("session-a"))

    def test_different_sessions_are_different_workflows(self):
        self.assertNotEqual(wf.from_session("session-a"), wf.from_session("session-b"))

    def test_the_session_itself_is_not_the_directory_name(self):
        """Another tool's internal identifier does not belong in our paths."""
        self.assertNotIn("session-a", wf.from_session("session-a"))

    def test_an_id_that_could_escape_the_container_is_refused(self):
        for value in ("..", "../x", "a/b", "a\\b", "", "   ", ".hidden"):
            with self.assertRaises(wf.WorkflowError):
                wf.normalise(value)

    def test_a_readable_id_is_allowed(self):
        """`--workflow auth-fix` is the point of accepting names at all."""
        self.assertEqual(wf.normalise("auth-fix"), "auth-fix")

    def test_new_ids_differ(self):
        self.assertNotEqual(wf.new_id(), wf.new_id())


class TestMayStillRun(unittest.TestCase):
    """Whether a job may still have a process writing for it, with the clock given."""

    STARTED = "2026-10-01T00:00:00Z"

    def may_still_run(self, after=None, **job: Any) -> bool:
        from orchestra import jobs as jobs_mod

        begun = datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp()
        return jobs_mod.may_still_run(job, now=None if after is None else begun + after)

    def test_a_start_without_a_readable_time_does_not_block(self):
        """No pid and no time to measure the grace from: nothing says a worker
        is coming, so it is taken for a start that crashed."""
        self.assertFalse(self.may_still_run(0, status="starting"))
        self.assertFalse(self.may_still_run(0, status="starting", started_at=None))
        self.assertFalse(self.may_still_run(0, status="starting", started_at="yesterday"))
        self.assertFalse(self.may_still_run(0, status="starting", started_at="2026-10-01 00:00:00"))

    def test_a_start_blocks_for_exactly_the_grace(self):
        from orchestra import jobs as jobs_mod

        grace = jobs_mod.STARTING_GRACE_SECONDS
        for after, expected in ((0, True), (grace - 1, True), (grace, False), (grace + 1, False)):
            with self.subTest(after=after):
                self.assertIs(self.may_still_run(after, status="starting", started_at=self.STARTED), expected)

    def test_a_job_with_a_live_pid_blocks_however_old(self):
        from orchestra import execution_tree
        from orchestra import jobs as jobs_mod

        late = jobs_mod.STARTING_GRACE_SECONDS * 100
        with mock.patch.object(execution_tree, "pid_alive", return_value=True):
            self.assertTrue(self.may_still_run(late, status="running", pid=4242, started_at=self.STARTED))
            self.assertTrue(self.may_still_run(late, status="running", pid=4242))

    def test_a_job_whose_pid_is_dead_does_not_block(self):
        from orchestra import execution_tree

        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            self.assertFalse(self.may_still_run(0, status="running", pid=4242, started_at=self.STARTED))
            self.assertFalse(self.may_still_run(0, status="running", pid=4242))

    def test_a_live_pid_whose_owner_is_unknown_blocks(self):
        """``_worker_alive`` is None: the pid runs, and nothing says whose it is."""
        from orchestra import execution_tree
        from orchestra import jobs as jobs_mod

        late = jobs_mod.STARTING_GRACE_SECONDS * 100
        with (
            mock.patch.object(execution_tree, "pid_alive", return_value=True),
            mock.patch.object(execution_tree, "process_started", return_value=None),
        ):
            job = {"status": "running", "pid": 4242, "pid_started": "t0", "started_at": self.STARTED}
            self.assertIsNone(jobs_mod._worker_alive(4242, job))
            self.assertTrue(self.may_still_run(late, **job))

    def test_a_pid_that_is_not_one_is_judged_by_the_grace(self):
        from orchestra import execution_tree
        from orchestra import jobs as jobs_mod

        grace = jobs_mod.STARTING_GRACE_SECONDS
        with mock.patch.object(execution_tree, "pid_alive", return_value=True) as alive:
            for pid in (0, -1, True, "123"):
                with self.subTest(pid=pid):
                    job = {"status": "running", "pid": pid, "started_at": self.STARTED}
                    self.assertTrue(self.may_still_run(0, **job))
                    self.assertFalse(self.may_still_run(grace, **job))
        alive.assert_not_called()

    def test_a_finished_job_never_blocks(self):
        from orchestra import jobs as jobs_mod

        for status in sorted(jobs_mod.FINISHED):
            with self.subTest(status=status):
                self.assertFalse(self.may_still_run(0, status=status, pid=4242, started_at=self.STARTED))


class TestResolution(IsolatedCase):
    def container(self):
        return os.path.join(self.project, ".ai")

    def test_an_explicit_id_wins_over_everything(self):
        env = {wf.WORKFLOW_ENV: "from-env", "CLAUDE_CODE_SESSION_ID": "s"}
        self.assertEqual(wf.resolve(self.container(), "asked", env), ("asked", "requested"))

    def test_the_environment_wins_over_the_session(self):
        env = {wf.WORKFLOW_ENV: "from-env", "CLAUDE_CODE_SESSION_ID": "s"}
        self.assertEqual(wf.resolve(self.container(), "", env), ("from-env", "environment"))

    def test_the_session_wins_over_the_pointer(self):
        """Two sessions in one directory must not both answer "the pointer"."""
        wf.write_pointer(self.container(), "remembered")
        workflow, origin = wf.resolve(self.container(), "", {"CLAUDE_CODE_SESSION_ID": "s"})
        self.assertEqual(origin, "session")
        self.assertNotEqual(workflow, "remembered")

    def test_the_pointer_answers_when_the_host_exports_no_session(self):
        """Codex exports none, so this is the ordinary path there."""
        wf.write_pointer(self.container(), "remembered")
        self.assertEqual(wf.resolve(self.container(), "", {}), ("remembered", "pointer"))

    def test_a_first_run_with_nothing_to_go_on_gets_a_new_id(self):
        workflow, origin = wf.resolve(self.container(), "", {})
        self.assertEqual(origin, "new")
        self.assertTrue(workflow)

    def test_ensure_records_what_it_resolved(self):
        workflow = wf.ensure(self.container(), "", {"CLAUDE_CODE_SESSION_ID": "s"})
        self.assertEqual(wf.read_pointer(self.container()), workflow)

    def test_a_corrupt_pointer_is_ignored_rather_than_obeyed(self):
        ws.write_json(wf.pointer_path(self.container()), {"workflow": "../escape"})
        self.assertEqual(wf.read_pointer(self.container()), "")


class TestTheLayout(IsolatedCase):
    def test_a_workflow_gets_its_own_directory(self):
        workspace = ws.Workspace(self.project, workflow="w1").ensure()
        self.assertTrue(workspace.dir.endswith(os.path.join("workflows", "w1")))
        self.assertTrue(os.path.isdir(workspace.reviews_dir))

    def test_two_workflows_do_not_share_a_plan(self):
        one = ws.Workspace(self.project, workflow="w1").ensure()
        two = ws.Workspace(self.project, workflow="w2").ensure()
        self.assertNotEqual(one.plan_path, two.plan_path)

    def test_the_ignore_file_covers_the_whole_container(self):
        """One file the project has already seen, not one per workflow."""
        workspace = ws.Workspace(self.project, workflow="w1").ensure()
        self.assertTrue(os.path.isfile(os.path.join(workspace.container, ".gitignore")))
        self.assertFalse(os.path.isfile(os.path.join(workspace.dir, ".gitignore")))

    def test_no_workflow_uses_the_container_itself(self):
        """A caller with no workflow to name still gets a usable workspace."""
        workspace = ws.Workspace(self.project)
        self.assertEqual(workspace.dir, workspace.container)


if __name__ == "__main__":
    unittest.main()
