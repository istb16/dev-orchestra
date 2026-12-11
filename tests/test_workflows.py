"""One directory per workflow, and which workflow a command belongs to.

`.ai/` used to be one directory per project. Two sessions working in the same
checkout therefore shared `plan.md`, the review reports, the budgets and the
round counter -- and neither announced itself, so the first session's plan was
simply overwritten and its budget spent by the other one.

Two halves to the fix, and both are tested here: artifacts move to
`.ai/workflows/<id>/`, and the id is resolved the same way from every command
in one session. The third thing this must not do is *imply* that parallel work
is now safe: the working tree is still shared, so `active_elsewhere` has to
keep saying so.
"""

from __future__ import annotations

import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict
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
    """Whether a job blocks ``workflow remove``, with the clock given."""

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


class TestSayingTheTreeIsStillShared(IsolatedCase):
    """Separate directories separate the reports, not the files under review.

    This is the one claim the new layout could be read as making and cannot
    keep, so it is stated out loud instead.
    """

    def setUp(self):
        super().setUp()
        self.container = os.path.join(self.project, ".ai")

    def active(self, workflow, in_flight=None):
        import time

        workspace = ws.Workspace(self.project, workflow=workflow).ensure()
        workspace.write_state(
            {
                "version": 1,
                "runs": [],
                "ledger": {
                    "last_activity_monotonic": time.time(),
                    "in_flight": in_flight or {},
                },
            }
        )

    def test_another_live_workflow_is_named(self):
        self.active("other", {"implementer": {"pid": 1}})
        self.assertEqual(wf.active_elsewhere(self.container, "mine"), ["other"])

    def test_our_own_workflow_is_not_a_warning(self):
        self.active("mine", {"implementer": {"pid": 1}})
        self.assertEqual(wf.active_elsewhere(self.container, "mine"), [])

    def test_a_workflow_that_went_quiet_is_not_a_warning(self):
        """Yesterday's workflow is not someone typing in the next window."""
        workspace = ws.Workspace(self.project, workflow="old").ensure()
        workspace.write_state({"version": 1, "runs": [], "ledger": {"last_activity_monotonic": 1.0}})
        self.assertEqual(wf.active_elsewhere(self.container, "mine"), [])


NOW = datetime(2026, 9, 29, 12, 0, 0, tzinfo=timezone.utc)


def stamp(days_ago, now=None):
    return ((now or NOW) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class StaleCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.container = os.path.join(self.project, ".ai")

    def seed(self, workflow, updated_at="", started_at="", in_flight=None):
        """A workflow whose ``state.json`` holds exactly these stamps."""
        ledger: Dict[str, Any] = {}
        if started_at:
            ledger["started_at"] = started_at
        if in_flight:
            ledger["in_flight"] = in_flight
        state: Dict[str, Any] = {"version": 1, "runs": [], "ledger": ledger}
        if updated_at:
            state["updated_at"] = updated_at
        ws.Workspace(self.project, workflow=workflow).ensure().write_state(state)

    def seed_raw(self, workflow, content):
        workspace = ws.Workspace(self.project, workflow=workflow).ensure()
        with open(workspace.state_path, "w", encoding="utf-8") as handle:
            handle.write(content)


class TestNotingWorkflowsThatWentQuiet(StaleCase):
    """Old workflows pile up by design; they are named, never removed."""

    def stale(self, days=30, workflow="mine"):
        return wf.stale_elsewhere(self.container, workflow, days, now=NOW)

    def test_nothing_is_named_when_everything_is_recent(self):
        self.seed("a", updated_at=stamp(1))
        self.seed("b", updated_at=stamp(1))
        self.assertEqual(self.stale(), [])

    def test_the_threshold_is_inclusive(self):
        self.seed("old", updated_at=stamp(31))
        self.seed("recent", updated_at=stamp(29))
        self.seed("exact", updated_at=stamp(30))
        self.assertEqual(self.stale(), ["old", "exact"])

    def test_the_current_workflow_is_left_out(self):
        self.seed("mine", updated_at=stamp(100))
        self.assertEqual(self.stale(), [])

    def test_a_workflow_with_a_stage_in_flight_is_left_out(self):
        """Accepted limitation: an abandoned stage is never cleared from the
        outside, so a workflow left mid-stage is never named here either. A
        date cannot tell it from one still running."""
        self.seed("busy", updated_at=stamp(100), in_flight={"implementer": {"pid": 1}})
        self.assertEqual(self.stale(), [])

    def test_no_evidence_is_not_staleness(self):
        ws.Workspace(self.project, workflow="bare").ensure()
        self.seed("empty")
        self.seed("vague", updated_at="yesterday")
        self.assertEqual(self.stale(), [])

    def test_started_at_answers_when_updated_at_is_missing(self):
        self.seed("started", started_at=stamp(40))
        self.assertEqual(self.stale(), ["started"])

    def test_a_malformed_sibling_is_skipped_not_raised(self):
        self.seed_raw("listed", "[1]")
        self.seed_raw(
            "garbled",
            json.dumps({"ledger": {"last_activity_monotonic": "soon", "total_delegated_runs": "many"}}),
        )
        self.seed("old", updated_at=stamp(40))
        self.assertEqual(self.stale(), ["old"])

    def test_the_oldest_comes_first(self):
        self.seed("b", updated_at=stamp(50))
        self.seed("a", updated_at=stamp(40))
        self.seed("c", updated_at=stamp(60))
        self.assertEqual(self.stale(), ["c", "b", "a"])

    def test_zero_turns_it_off(self):
        self.seed("old", updated_at=stamp(400))
        self.assertEqual(self.stale(days=0), [])

    def test_a_huge_threshold_does_not_raise(self):
        """Seconds are compared; no timedelta is built from the number."""
        self.seed("old", updated_at=stamp(400))
        self.assertEqual(self.stale(days=10**12), [])
        self.assertEqual(self.stale(days=1), ["old"])

    def test_create_dir_says_whether_this_call_created_it(self):
        self.assertTrue(wf.create_dir(self.container, "w1"))
        self.assertFalse(wf.create_dir(self.container, "w1"))

    def test_create_dir_leaves_the_marker_whether_or_not_it_created_the_directory(self):
        marker = os.path.join(wf.workflow_dir(self.container, "w1"), ws.WORKFLOW_MARKER)
        wf.create_dir(self.container, "w1")
        self.assertTrue(os.path.isfile(marker))
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("mine\n")
        wf.create_dir(self.container, "w1")
        with open(marker, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "mine\n")
        os.remove(marker)
        self.assertFalse(wf.create_dir(self.container, "w1"))
        self.assertTrue(os.path.isfile(marker))

    def test_the_listing_the_note_sends_the_user_to_names_the_quiet_ones(self):
        """`workflow list` printed no note of its own: it is where the note
        sends the user, and it lists every quiet workflow with its date. From
        test_workflow_list_says_nothing, whose CLI left with 1.x (#461)."""
        self.seed("old", updated_at=stamp(40))
        self.seed("older", updated_at=stamp(80))
        listed = {entry["workflow"]: entry["updated_at"] for entry in wf.listing(self.container)}
        self.assertEqual(listed, {"old": stamp(40), "older": stamp(80)})
        self.assertEqual(self.stale(), ["older", "old"])

    def test_listing_reads_a_malformed_state_as_nothing_recorded(self):
        """A behaviour change for `workflow list`: a row, not a traceback."""
        self.seed_raw("listed", "[1]")
        (entry,) = wf.listing(self.container)
        self.assertEqual(entry["workflow"], "listed")
        self.assertEqual((entry["updated_at"], entry["started_at"], entry["in_flight"]), ("", "", []))
        self.assertEqual(entry["runs"], 0)


if __name__ == "__main__":
    unittest.main()
