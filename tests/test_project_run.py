"""What ``project task start``, ``link`` and ``report`` decide before they write (#436)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import GONE_PID, IsolatedCase, has_git, make_dir_link, remove_link

from orchestrator import acceptance, execution_tree, project_metrics, units_run
from orchestrator import config as config_mod
from orchestrator import project_drift as drift_mod
from orchestrator import project_run as run
from orchestrator import project_state as state_mod
from orchestrator import project_store as store
from orchestrator import workflow as workflow_mod
from orchestrator import workspace as ws

WF = "p.t-1"
NOW = 1_800_000_000.0
T1 = "2026-12-02T00:00:00Z"
T2 = "2026-12-03T00:00:00Z"
T3 = "2026-12-04T00:00:00Z"


def live_record(**extra: Any) -> Dict[str, Any]:
    """A record whose pid is this test's own process, with the start time that vouches for it."""
    record: Dict[str, Any] = {"status": "running", "pid": os.getpid(), "started_at": T2}
    started = execution_tree.process_started(os.getpid())
    if started:
        record["pid_started"] = started
    record.update(extra)
    return record


def in_flight_entry(stage: str, pid: Any, started: float = NOW - 10, deadline: Any = 100.0) -> Dict[str, Any]:
    return {
        "stage": stage,
        "started_at": T2,
        "started_monotonic": started,
        "pid": pid,
        "deadline_seconds": deadline,
    }


class _Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.paths = store.Paths(root=self.project)
        self.wf_dir = os.path.join(self.paths.workspace, "workflows", WF)

    def put(self, relative: str, content: Any) -> str:
        """A file under the workflow's folder: JSON for anything that is not bytes or text."""
        path = os.path.join(self.wf_dir, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if isinstance(content, str):
            content = content.encode("utf-8")
        elif not isinstance(content, bytes):
            content = json.dumps(content).encode("utf-8")
        with open(path, "wb") as handle:
            handle.write(content)
        return path

    def link_dir(self, link: str, target: str) -> None:
        os.makedirs(target, exist_ok=True)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))

    def link_file(self, link: str, target: str) -> None:
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("cannot make a file symlink here: %s" % exc)

    def runs(self) -> run.LiveRuns:
        return run.live_runs(self.paths, now=NOW)


# --------------------------------------------------------------------------- live runs


class TestJobs(_Case):
    def test_a_live_job(self):
        self.put("jobs/j1.json", live_record(id="j1", stage="implementer"))
        found = self.runs()
        [line] = found.live
        self.assertIn("job j1 (implementer) may still be running", line)
        self.assertIn("dev-orchestra --workflow p.t-1 jobs wait j1", line)
        self.assertEqual(found.unknown, ())

    def test_a_finished_job_and_a_dead_pid_are_not_live(self):
        self.put("jobs/done.json", live_record(status="succeeded"))
        self.put("jobs/dead.json", {"status": "running", "pid": GONE_PID, "started_at": T2})
        self.put("jobs/j.out", "not a record")
        self.assertEqual(self.runs(), run.LiveRuns((), ()))

    def test_a_job_file_that_is_a_link_is_unknown(self):
        target = os.path.join(self.tmp, "job.json")
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(live_record(), handle)
        self.link_file(os.path.join(self.wf_dir, "jobs", "j.json"), target)
        found = self.runs()
        self.assertEqual(found.live, ())
        [line] = found.unknown
        self.assertIn("whether it runs is not known", line)

    def test_a_jobs_folder_that_is_a_link_is_unknown(self):
        """A junction on Windows."""
        target = os.path.join(self.tmp, "jobs")
        os.makedirs(target)
        with open(os.path.join(target, "j.json"), "w", encoding="utf-8") as handle:
            json.dump(live_record(), handle)
        os.makedirs(self.wf_dir)
        self.link_dir(os.path.join(self.wf_dir, "jobs"), target)
        found = self.runs()
        self.assertEqual(found.live, ())
        self.assertTrue(any("jobs/" in line and "not known" in line for line in found.unknown))


class TestInFlight(_Case):
    def state(self, in_flight: Any) -> None:
        self.put("state.json", {"ledger": {"in_flight": in_flight}})

    def test_a_live_stage(self):
        self.state({"a": in_flight_entry("implementer", os.getpid())})
        [line] = self.runs().live
        self.assertIn("stage implementer is in flight", line)

    def test_a_stalled_stage_with_a_dead_pid(self):
        self.state({"a": in_flight_entry("implementer", GONE_PID)})
        self.assertEqual(self.runs(), run.LiveRuns((), ()))

    def test_a_live_pid_past_its_deadline(self):
        """Live until 1.5 times its deadline; then not known, which ``--force`` overrides."""
        self.state({"a": in_flight_entry("implementer", os.getpid(), NOW - 120)})
        self.assertEqual(len(self.runs().live), 1)
        self.state({"a": in_flight_entry("implementer", os.getpid(), NOW - 1000)})
        found = self.runs()
        self.assertEqual(found.live, ())
        [line] = found.unknown
        self.assertIn("stage implementer is well past its deadline", line)
        self.assertIn("process %d is still there; whether it runs is not known" % os.getpid(), line)

    def test_a_dead_pid_past_its_deadline_is_not_running(self):
        self.state({"a": in_flight_entry("implementer", GONE_PID, NOW - 1000)})
        self.assertEqual(self.runs(), run.LiveRuns((), ()))

    def test_the_stall_boundary_and_a_missing_deadline(self):
        """Just under 1.5 times the deadline is live, just over is not known; no deadline is live."""
        self.state({"a": in_flight_entry("implementer", os.getpid(), NOW - 149)})
        self.assertEqual(len(self.runs().live), 1)
        self.state({"a": in_flight_entry("implementer", os.getpid(), NOW - 151)})
        self.assertEqual((self.runs().live, len(self.runs().unknown)), ((), 1))
        # A zero deadline is not a valid entry at all; only None reaches the stall rule.
        self.state({"a": in_flight_entry("implementer", os.getpid(), NOW - 100000, None)})
        self.assertEqual(len(self.runs().live), 1)

    def test_an_unlistable_jobs_folder_is_unknown(self):
        self.put("jobs/j.json", live_record())
        with mock.patch.object(os, "listdir", side_effect=PermissionError(13, "denied")):
            found = run.live_runs(self.paths, [WF], now=NOW)
        self.assertEqual(found.live, ())
        self.assertTrue(any("jobs/" in line and "not known" in line for line in found.unknown))

    def test_a_malformed_entry_is_unknown(self):
        self.state({"a": in_flight_entry("implementer", "x")})
        found = self.runs()
        self.assertEqual(found.live, ())
        [line] = found.unknown
        self.assertIn("whether it runs is not known", line)

    def test_an_in_flight_list_is_unknown(self):
        self.state(["x"])
        self.assertEqual(len(self.runs().unknown), 1)

    def test_an_unreadable_state_is_unknown(self):
        self.put("state.json", "{")
        [line] = self.runs().unknown
        self.assertIn("state.json", line)

    def test_only_the_named_workflows(self):
        self.state({"a": in_flight_entry("implementer", os.getpid())})
        self.assertEqual(run.live_runs(self.paths, ["other"], now=NOW), run.LiveRuns((), ()))
        self.assertEqual(len(run.live_runs(self.paths, [WF], now=NOW).live), 1)

    def test_the_workflows_are_listed_without_reading_their_state(self):
        """Only the capped readers open a state.json; the listing reads none (``workflow.names``)."""
        self.state({"a": in_flight_entry("implementer", os.getpid())})
        with mock.patch.object(workflow_mod, "_meta", side_effect=AssertionError("read in full")):
            self.assertEqual(len(self.runs().live), 1)
            self.assertEqual(drift_mod.listed_workflows(self.paths), {WF})


class TestUnits(_Case):
    def units(self, record: Dict[str, Any]) -> Dict[str, Any]:
        self.put("execution/units.json", {"plan_sha256": "x", "units": {"u": record}})
        return record

    def unit_live(self) -> bool:
        found = self.runs()
        self.assertEqual(found.unknown, ())
        return any("unit u is running" in line for line in found.live)

    def parity(self, record: Dict[str, Any]) -> bool:
        """``units_run.may_still_run`` on a copy of the workflow: it can write."""
        copy = os.path.join(self.tmp, "copy")
        shutil.copytree(self.paths.workspace, copy)
        self.addCleanup(shutil.rmtree, copy, True)
        return units_run.may_still_run(ws.Workspace(self.project, copy, WF), record)

    def check(self, record: Dict[str, Any], job: Optional[Dict[str, Any]], expected: bool) -> None:
        self.units(record)
        if job is not None:
            self.put("jobs/%s.json" % record["job"], job)
        self.assertEqual(self.unit_live(), expected)
        self.assertEqual(self.parity(record), expected)

    def test_a_live_pid(self):
        self.check(live_record(), None, True)

    def test_a_dead_pid(self):
        self.check({"status": "running", "pid": GONE_PID, "started_at": T2}, None, False)

    def test_a_named_job_that_is_live(self):
        self.check({"status": "running", "pid": GONE_PID, "job": "j1"}, live_record(id="j1"), True)

    def test_a_named_job_that_is_missing_falls_back(self):
        self.check(live_record(job="gone"), None, True)

    def test_a_named_job_that_is_missing_with_a_dead_pid(self):
        self.check({"status": "running", "pid": GONE_PID, "started_at": T2, "job": "gone"}, None, False)

    def test_a_finished_job_wins_over_a_live_pid(self):
        self.check(live_record(job="j1"), {"id": "j1", "status": "succeeded"}, False)

    def test_a_unit_that_is_not_running(self):
        self.check(live_record(status="merged"), None, False)

    def test_job_files_units_run_would_use_are_unknown(self):
        cases = {
            "not a mapping": b"[]",
            "not JSON": b"{",
            "oversize": json.dumps(live_record(note="n" * 64)).encode(),
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                self.units(live_record(job="j1"))
                self.put("jobs/j1.json", content)
                with mock.patch.object(run, "JOB_CAP", 32):
                    found = run.live_runs(self.paths, [WF], now=NOW)
                self.assertEqual(found.live, ())
                [line] = [line for line in found.unknown if "unit u" in line]
                self.assertIn("whether it runs is not known", line)

    def test_a_job_file_that_is_a_link_is_unknown(self):
        target = os.path.join(self.tmp, "j1.json")
        with open(target, "w", encoding="utf-8") as handle:
            json.dump({"id": "j1", "status": "succeeded"}, handle)
        self.units(live_record(job="j1"))
        self.link_file(os.path.join(self.wf_dir, "jobs", "j1.json"), target)
        found = run.live_runs(self.paths, [WF], now=NOW)
        self.assertEqual(found.live, ())
        self.assertTrue(any("unit u" in line for line in found.unknown))

    def test_a_job_id_that_is_not_a_file_name(self):
        opened: List[str] = []
        original = os.open

        def recording(path, *args, **kwargs):
            opened.append(os.path.abspath(path))
            return original(path, *args, **kwargs)

        os.makedirs(self.wf_dir)
        # What ``../../x`` would name from ``jobs/``: a live job, never to be read.
        with open(os.path.join(self.paths.workspace, "workflows", "x.json"), "w", encoding="utf-8") as handle:
            json.dump(live_record(), handle)
        for job in ("../../x", "a/b", "..", "a\\b", 5):
            with self.subTest(job=job):
                self.units(live_record(job=job))
                opened.clear()
                with mock.patch.object(os, "open", recording):
                    found = run.live_runs(self.paths, [WF], now=NOW)
                self.assertEqual(found.live, ())
                [line] = found.unknown
                self.assertIn("whether it runs is not known", line)
                self.assertEqual([path for path in opened if not path.startswith(self.wf_dir + os.sep)], [])
                self.assertFalse(any(os.sep + "jobs" + os.sep in path for path in opened))

    def test_a_units_file_of_another_shape(self):
        for content, reason in (("[]", "not a mapping"), ({"units": ["u"]}, "units is not a mapping")):
            with self.subTest(content=content):
                self.put("execution/units.json", content)
                found = self.runs()
                self.assertEqual(found.live, ())
                [line] = found.unknown
                self.assertIn("execution/units.json", line)
                self.assertIn(reason, line)

    def test_an_unreadable_units_file(self):
        self.put("execution/units.json", "{")
        [line] = self.runs().unknown
        self.assertIn("execution/units.json", line)


# --------------------------------------------------------------------------- the workflow number


class TestNextWorkflowN(_Case):
    def test_boundaries(self):
        workspace = self.paths.workspace
        self.assertEqual(run.next_workflow_n("p", "t", [], workspace), 1)
        entries = [{"id": "p.t-1"}, {"id": "p.t-3"}, {"id": "issue-436"}, {"id": "p.u-9"}, "x"]
        self.assertEqual(run.next_workflow_n("p", "t", entries, workspace), 4)
        os.makedirs(os.path.join(workspace, "workflows", "p.t-4"))
        self.assertEqual(run.next_workflow_n("p", "t", entries, workspace), 5)
        with self.assertRaises(store.ProjectError) as caught:
            run.next_workflow_n("p", "t", [{"id": "p.t-999"}], workspace)
        self.assertIn("no workflow number left for task t (999 used)", str(caught.exception))
        os.makedirs(os.path.join(workspace, "workflows", "p.t-999"))
        with self.assertRaises(store.ProjectError):
            run.next_workflow_n("p", "t", [{"id": "p.t-998"}], workspace)

    def test_the_longest_pair_fits(self):
        project, task = "p" * 29, "t" * 30
        n = run.next_workflow_n(
            project, task, [{"id": store.workflow_id(project, task, 998)}], self.paths.workspace
        )
        self.assertEqual(n, 999)
        self.assertEqual(len(store.workflow_id(project, task, n)), 64)


# --------------------------------------------------------------------------- when a command may go on


def derived(record: Dict[str, Any], *others: str) -> state_mod.TaskView:
    tasks = {name: store.Task(name, name, (), None, None, "") for name in ("t", *others)}
    project = store.Project("p", "P", T1, "", tasks, [], "ok", {})
    data = {"format": 0, "project": "p", "tasks": {"t": record}}
    [found] = [
        task
        for task in state_mod.derive(project, store.StateRead(data, "", True, frozenset(["t"])), {})
        if task.id == "t"
    ]
    return found


def a_record(decision: Optional[Dict[str, Any]] = None, *workflows: Dict[str, Any]) -> Dict[str, Any]:
    return {"workflows": list(workflows), "decision": decision, "decision_history": [], "results": []}


def entry(started: str = T2, wf_id: str = WF, **extra: Any) -> Dict[str, Any]:
    return dict({"id": wf_id, "started_at": started, "current": True}, **extra)


class TestStartability(unittest.TestCase):
    def verdict(self, record: Dict[str, Any], now: str = T3) -> run.Verdict:
        return run.startability(derived(record), record, now)

    def test_each_case(self):
        cases = [
            ("ready", a_record({"kind": "confirmed", "at": T1}), (True, 0, "")),
            ("draft", a_record(), (False, 8, "must be confirmed first")),
            ("on-hold", a_record({"kind": "held", "at": T1}), (False, 8, "is on-hold: resume or reject")),
            ("rejected", a_record({"kind": "rejected", "at": T1}), (False, 8, "is rejected:")),
            ("done", a_record({"kind": "accepted", "at": T1}), (False, 8, "is done:")),
            (
                "awaiting-acceptance",
                a_record({"kind": "confirmed", "at": T1}, entry(reported_at=T2)),
                (False, 8, "is awaiting-acceptance: accept, reject or send back"),
            ),
            (
                "running",
                a_record({"kind": "confirmed", "at": T1}, entry()),
                (False, 2, "already running workflow"),
            ),
            ("a fresh send-back", a_record({"kind": "sent-back", "at": T2}, entry(T1)), (True, 0, "")),
            ("a send-back with no entry", a_record({"kind": "sent-back", "at": T2}), (True, 0, "")),
            (
                "a send-back in the entry's second",
                a_record({"kind": "sent-back", "at": T2}, entry(T2)),
                (False, 2, "already running workflow"),
            ),
            (
                "a send-back with a workflow since",
                a_record({"kind": "sent-back", "at": T1}, entry(T2)),
                (False, 2, "already running workflow"),
            ),
        ]
        for name, record, (ok, code, fragment) in cases:
            with self.subTest(case=name):
                found = self.verdict(record)
                self.assertEqual((found.ok, found.code), (ok, code))
                self.assertIn(fragment, found.message)

    def test_the_clock(self):
        found = self.verdict(a_record({"kind": "confirmed", "at": T3}), now=T2)
        self.assertEqual((found.ok, found.code), (False, 2))
        self.assertIn("later than now", found.message)

    def test_an_unmet_dependency(self):
        tasks = {
            "t": store.Task("t", "t", ("u",), None, None, ""),
            "u": store.Task("u", "u", (), None, None, ""),
        }
        project = store.Project("p", "P", T1, "", tasks, [], "ok", {})
        record = a_record({"kind": "confirmed", "at": T1})
        data = {"format": 0, "project": "p", "tasks": {"t": record}}
        task = state_mod.derive(project, store.StateRead(data, "", True, frozenset(["t"])), {})[0]
        found = run.startability(task, record, T3)
        self.assertEqual((found.ok, found.code), (False, 8))
        self.assertIn("waits on u", found.message)


class TestLinkVerdict(unittest.TestCase):
    def view(self, deps: Any, record: Dict[str, Any]) -> state_mod.TaskView:
        names = ("u1", "u2", "u3")
        tasks = {"t": store.Task("t", "t", tuple(deps), None, None, "")}
        for name in names:
            tasks[name] = store.Task(name, name, (), None, None, "")
        project = store.Project("p", "P", T1, "", tasks, [], "ok", {})
        data = {"format": 0, "project": "p", "tasks": {"t": record}}
        return state_mod.derive(project, store.StateRead(data, "", True, frozenset(["t"])), {})[0]

    def test_several_unmet_dependencies_are_all_named(self):
        record = a_record({"kind": "confirmed", "at": T1})
        found = run.link_verdict(self.view(("u1", "u2"), record), T3)
        self.assertEqual((found.ok, found.code), (False, 8))
        self.assertIn("waits on u1, u2", found.message)

    def test_a_ready_task_with_nothing_to_wait_on_may_link(self):
        record = a_record({"kind": "confirmed", "at": T1})
        found = run.link_verdict(self.view((), record), T3)
        self.assertEqual((found.ok, found.code), (True, 0))


class TestReportReadiness(_Case):
    def verdict(self, record: Dict[str, Any], listed=(WF,), now: str = T3) -> run.Verdict:
        return run.report_readiness(derived(record), record, set(listed), self.paths, now)

    def test_in_order(self):
        confirmed = {"kind": "confirmed", "at": T1}
        cases = [
            ("draft", a_record(None, entry()), (8, "is a draft")),
            (
                "awaiting-acceptance",
                a_record(confirmed, entry(reported_at=T2)),
                (8, "is awaiting-acceptance"),
            ),
            ("on-hold", a_record({"kind": "held", "at": T1}, entry()), (8, "is on-hold")),
            ("ready", a_record({"kind": "confirmed", "at": T2}, entry(T1)), (2, "start it first")),
            (
                "a fresh send-back",
                a_record({"kind": "sent-back", "at": T2}, entry(T1)),
                (2, "start it first"),
            ),
            (
                "already reported",
                a_record({"kind": "confirmed", "at": T2}, entry(T2, reported_at="2026-12-02T23:59:59Z")),
                (2, "was already reported"),
            ),
        ]
        for name, record, (code, fragment) in cases:
            with self.subTest(case=name):
                found = self.verdict(record)
                self.assertEqual((found.ok, found.code), (False, code))
                self.assertIn(fragment, found.message)

    def test_the_clock(self):
        cases = [
            ("a send-back in the same second", {"kind": "sent-back", "at": T2}, T2),
            ("before a send-back", {"kind": "sent-back", "at": T2}, "2026-12-02T23:59:00Z"),
            ("before a confirmation", {"kind": "confirmed", "at": T2}, "2026-12-02T23:59:00Z"),
        ]
        for name, decision, now in cases:
            with self.subTest(case=name):
                found = self.verdict(a_record(decision, entry(T2)), now=now)
                self.assertEqual((found.ok, found.code), (False, 2))
                self.assertIn("report again after", found.message)

    def test_a_workflow_not_in_the_workspace(self):
        found = self.verdict(a_record({"kind": "confirmed", "at": T1}, entry()), listed=())
        self.assertEqual((found.ok, found.code), (False, 2))
        self.assertIn("has not started yet", found.message)

    def test_a_workflow_folder_that_is_a_link(self):
        os.makedirs(os.path.dirname(self.wf_dir))
        self.link_dir(self.wf_dir, os.path.join(self.tmp, "elsewhere"))
        found = self.verdict(a_record({"kind": "confirmed", "at": T1}, entry()))
        self.assertEqual((found.ok, found.code), (False, 2))
        self.assertIn("reached through a link", found.message)

    def test_ready_to_report(self):
        found = self.verdict(a_record({"kind": "confirmed", "at": T1}, entry()))
        self.assertEqual(found, run.Verdict(True, 0, "", WF))
        hand = a_record({"kind": "sent-back", "at": T1}, entry(T2, wf_id="issue-436"))
        self.assertEqual(self.verdict(hand, listed=("issue-436",)).workflow, "issue-436")


# --------------------------------------------------------------------------- links


class TestLinkedElsewhere(_Case):
    def test_found_and_unreadable(self):
        for project in ("p", "q"):
            store.write_project(self.paths, project, project.upper())

        def link(state):
            state["tasks"]["u"] = dict(store.new_task_state(), workflows=[entry(wf_id="issue-436")])

        store.update_state(self.paths, "q", link)
        self.assertEqual(run.linked_elsewhere(self.paths, "issue-436"), ("q", "u"))
        self.assertIsNone(run.linked_elsewhere(self.paths, "other"))
        with open(self.paths.state_path("p"), "w", encoding="utf-8") as handle:
            handle.write("{")
        with self.assertRaises(store.ProjectError) as caught:
            run.linked_elsewhere(self.paths, "other")
        self.assertIn(
            "Project p's state cannot be read, so whether other is linked there", str(caught.exception)
        )


# --------------------------------------------------------------------------- the working tree and the result


@unittest.skipUnless(has_git(), "git is required")
class TestTreeChanges(_Case):
    def setUp(self):
        super().setUp()
        self.init_git_repo()

    def test_with_no_commit_every_path_counts(self):
        self.write("a.py", "a\n")
        tree, found = run.tree_changes(self.project, self.paths)
        self.assertTrue(acceptance.is_tree_id(tree))
        self.assertEqual(found, ["a.py"])

    def test_changes_under_the_workspace_and_projects_dir_are_dropped(self):
        self.write("a.py", "a\n")
        self.commit_all()
        paths = store.Paths(root=self.project, projects_value="defs", projects_origin="project")
        self.write("defs/p/project.md", "x\n")
        self.write(".ai/projects/p/state.json", "{}\n")
        self.assertEqual(run.tree_changes(self.project, paths)[1], [])
        self.write("b.py", "b\n")
        self.assertEqual(run.tree_changes(self.project, paths)[1], ["b.py"])

    def test_dirty_submodules_count_once_and_unknown_ones_make_it_unknown(self):
        self.write("a.py", "a\n")
        with mock.patch.object(acceptance, "dirty_submodules", return_value=["sub", "a.py"]):
            self.assertEqual(run.tree_changes(self.project, self.paths)[1], ["a.py", "sub"])
        with mock.patch.object(acceptance, "dirty_submodules", return_value=None):
            tree, found = run.tree_changes(self.project, self.paths)
        self.assertTrue(tree)
        self.assertIsNone(found)

    def test_outside_a_repository(self):
        shutil.rmtree(os.path.join(self.project, ".git"))
        self.assertEqual(run.tree_changes(self.project, self.paths), ("", None))


@unittest.skipUnless(has_git(), "git is required")
class TestResultCopy(_Case):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("a.py", "a\n")
        self.commit_all()
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.loaded = config_mod.load(self.project, validate_result=False)
        # Through the root the CLI reads: a short name on Windows, /private/var on macOS.
        self.paths = store.locate(self.loaded)
        self.wf_dir = os.path.join(self.paths.workspace, "workflows", WF)
        ws.ensure_ignore(self.paths.workspace)
        os.makedirs(self.wf_dir, exist_ok=True)

    def copy(self, base: Any = None) -> Any:
        return run.result_copy(self.loaded, self.paths, WF, self.base if base is None else base)

    def test_the_entry(self):
        self.write("a.py", "changed\n")
        self.write("b.py", "new\n")
        self.put(
            "reviews/consolidated.json", {"findings": [{"triage": "accepted"}, {"triage": "rejected"}, {}]}
        )
        account = {"runs": 2, "measured_runs": 1, "priced_runs": 1, "input_tokens": 10, "cost_usd": 0.5}
        self.put("state.json", {"ledger": {"tokens": {"by_stage": {"implementer": account}}}})
        entry, notes = self.copy()
        self.assertEqual(notes, [])
        self.assertEqual(entry["tree"], acceptance.working_tree(self.project))
        self.assertEqual((entry["head"], entry["base_commit"]), (self.base, self.base))
        self.assertEqual((entry["changed_files"], entry["changed_files_total"]), (["a.py", "b.py"], 2))
        self.assertEqual(entry["findings"], {"accepted": 1, "rejected": 1, "other": 1})
        self.assertEqual(entry["tokens"]["input_tokens"], 10)
        self.assertEqual((entry["tokens"]["complete"], entry["tokens"]["priced"]), (False, False))
        self.assertEqual(entry["dirty_submodules"], [])

    def test_no_consolidated_report(self):
        entry, notes = self.copy()
        self.assertIsNone(entry["findings"])
        self.assertEqual(notes, [])

    def test_a_consolidated_report_that_cannot_be_used(self):
        for name, content in (("malformed", "{"), ("not a list", {"findings": {}})):
            with self.subTest(case=name):
                self.put("reviews/consolidated.json", content)
                entry, notes = self.copy()
                self.assertIsNone(entry["findings"])
                self.assertTrue(any("findings" in note for note in notes))
        with self.subTest(case="oversize"):
            self.put("reviews/consolidated.json", {"findings": []})
            with mock.patch.object(run, "CONSOLIDATED_CAP", 4):
                entry, notes = self.copy()
            self.assertIsNone(entry["findings"])
            self.assertTrue(any("larger than" in note for note in notes))

    def test_a_reviews_folder_that_is_a_link(self):
        target = os.path.join(self.tmp, "reviews")
        os.makedirs(target)
        with open(os.path.join(target, "consolidated.json"), "w", encoding="utf-8") as handle:
            json.dump({"findings": [{"triage": "accepted"}]}, handle)
        self.link_dir(os.path.join(self.wf_dir, "reviews"), target)
        entry, notes = self.copy()
        self.assertIsNone(entry["findings"])
        self.assertTrue(any("reached through a link" in note for note in notes))

    def test_result_copy_records_run_time(self):
        events = [
            {"stage": "implementer", "charged_seconds": 12.5},
            {"stage": "review", "charged_seconds": 3},
            {"stage": "implementer", "charged_seconds": 4, "status": "abandoned"},
        ]
        self.put("state.json", {"events": events})
        entry, notes = self.copy()
        self.assertEqual(notes, [])
        seconds, complete = project_metrics.run_time_of(events)
        self.assertEqual(entry["run_time"], {"seconds": seconds, "complete": complete})
        self.assertEqual(entry["run_time"], {"seconds": 15.5, "complete": False})
        self.assertEqual(store._result_fields_problem(entry), "")
        with self.subTest(case="oversize"):
            with mock.patch.object(run, "WORKFLOW_STATE_CAP", 4):
                entry, notes = self.copy()
            self.assertIsNone(entry["run_time"])
            self.assertTrue(any("run time" in note and "larger than" in note for note in notes))

    def test_a_state_that_cannot_be_used_copies_nothing_from_it(self):
        for label, content in (("invalid json", "{bad"), ("not a mapping", "[]")):
            with self.subTest(case=label):
                self.put("state.json", content)
                entry, notes = self.copy()
                self.assertIsNone(entry["tokens"])
                self.assertIsNone(entry["run_time"])
                self.assertIsNone(entry["reviewer_runs"])
                [note] = [n for n in notes if "not copied" in n and "run time" in n]
                self.assertIn("tokens, run time and reviewer runs", note)
                self.assertNotIn("state.json state.json", note)

    def test_a_ledger_that_raises_loses_only_the_tokens(self):
        self.put("state.json", {"events": [{"stage": "implementer", "charged_seconds": 2}], "ledger": {}})
        with mock.patch.object(run.ledger_mod, "token_report_of", side_effect=ValueError("bad")):
            entry, notes = self.copy()
        self.assertIsNone(entry["tokens"])
        self.assertEqual(entry["run_time"], {"seconds": 2.0, "complete": True})
        self.assertIsNotNone(entry["reviewer_runs"])
        self.assertTrue(any("tokens of workflow" in n and "ValueError" in n for n in notes))

    def test_no_state_records_no_run_time(self):
        entry, _ = self.copy()
        self.assertIsNone(entry["run_time"])
        self.assertIsNone(entry["reviewer_runs"])

    def test_result_copy_records_reviewer_runs(self):
        events = [
            {
                "stage": "review",
                "status": "ok",
                "charged_seconds": 3,
                "reviewers": [
                    {"id": "sec-1", "role": "security", "status": "failed", "invoked": True},
                    {"id": "gen-1", "status": "ok", "invoked": True},
                    {"id": "gen-2", "role": "general", "status": "failed", "invoked": False},
                ],
            },
            {"stage": "design_review", "status": "abandoned", "charged_seconds": 0},
        ]
        self.put("state.json", {"events": events})
        reads = []
        real = run._read_json

        def counted(paths, parts, cap):
            reads.append(parts[-1])
            return real(paths, parts, cap)

        with mock.patch.object(run, "_read_json", counted):
            entry, notes = self.copy()
        self.assertEqual(notes, [])
        self.assertEqual(reads.count("state.json"), 1)
        tally, complete = project_metrics.reviewer_runs_of(events)
        self.assertEqual(
            entry["reviewer_runs"], {"entries": project_metrics.reviewer_rows(tally), "complete": complete}
        )
        self.assertEqual(
            entry["reviewer_runs"],
            {
                "entries": [
                    {"stage": "review", "role": "general", "runs": 1, "ids": ["gen-1"]},
                    {"stage": "review", "role": "security", "runs": 1, "ids": ["sec-1"]},
                ],
                "complete": False,
            },
        )
        self.assertEqual(store._result_fields_problem(entry), "")
        with self.subTest(case="oversize"):
            with mock.patch.object(run, "WORKFLOW_STATE_CAP", 4):
                entry, notes = self.copy()
            self.assertIsNone(entry["reviewer_runs"])
            self.assertTrue(any("reviewer runs" in note and "larger than" in note for note in notes))

    def test_the_starting_commit(self):
        entry, notes = self.copy(run.NOT_RECORDED)
        self.assertEqual(
            (entry["changed_files"], entry["changed_files_total"], entry["base_commit"]), (None, None, None)
        )
        self.assertTrue(any("not recorded" in note for note in notes))
        entry, notes = self.copy("f" * 40)
        self.assertIsNone(entry["changed_files"])
        self.assertTrue(any("is not in this repository" in note for note in notes))
        with mock.patch.object(run.review_tests, "tree_diff_paths", return_value=None):
            entry, notes = self.copy(self.base)
        self.assertEqual((entry["changed_files"], entry["changed_files_total"]), (None, None))
        self.assertTrue(any("could not compare the starting commit" in note for note in notes))

    def test_a_null_base_lists_the_whole_tree(self):
        self.write("b.py", "b\n")
        entry, _ = run.result_copy(self.loaded, self.paths, WF, None)
        self.assertEqual(entry["changed_files"], ["a.py", "b.py"])
        self.assertIsNone(entry["base_commit"])

    def test_250_changed_files(self):
        for index in range(250):
            self.write("f/%03d.txt" % index, "x\n")
        entry, _ = self.copy()
        self.assertEqual(len(entry["changed_files"]), store.CHANGED_FILES_MAX)
        self.assertEqual(entry["changed_files_total"], 250)

    def test_a_dirty_submodule(self):
        with mock.patch.object(acceptance, "dirty_submodules", return_value=["sub"]):
            entry, _ = self.copy()
        self.assertEqual(entry["dirty_submodules"], ["sub"])

    @unittest.skipIf(os.name == "nt", "a newline cannot be in a file name on Windows")
    def test_a_control_character_in_a_file_name(self):
        self.write("a\nb.py", "x\n")
        entry, _ = self.copy()
        self.assertEqual(entry["changed_files"], ["a\\x0ab.py"])
        self.assertEqual(store.CONTROL.search("".join(entry["changed_files"])), None)

    def test_git_cannot_write_the_tree(self):
        with mock.patch.object(acceptance, "working_tree", return_value=""):
            with self.assertRaises(store.ProjectError) as caught:
                self.copy()
        self.assertIn("git could not read the working tree", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
