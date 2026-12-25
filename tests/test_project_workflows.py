"""The read-only view of a Project's linked workflows (#435)."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Dict, Optional, Tuple
from unittest import mock

from helpers import GONE_PID, IsolatedCase, make_dir_link, remove_link, run_cli

from orchestrator import config as config_mod
from orchestrator import execution_tree
from orchestrator import ledger as ledger_mod
from orchestrator import project_drift as drift
from orchestrator import project_store as store
from orchestrator import project_workflows as pw
from orchestrator import workspace as ws

WF = "p.t-1"
NOW = 1_800_000_000.0

QUESTION = """## Question
- Topic: Scope
- Question: Should the public API return the channel too?
"""


def in_flight_entry(stage: str, pid: int, started: float = NOW - 10, deadline: Optional[float] = 100.0):
    return {
        "stage": stage,
        "started_at": "2026-12-03T00:00:00Z",
        "started_monotonic": started,
        "pid": pid,
        "deadline_seconds": deadline,
        "epoch": "e",
    }


def snapshot(root: str) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Every file's bytes and every directory under ``root``, and each path's ``mtime_ns``."""
    found: Dict[str, Any] = {}
    times: Dict[str, int] = {}
    for directory, dirs, files in os.walk(root):
        for name in dirs:
            path = os.path.join(directory, name)
            found[os.path.relpath(path, root)] = None
        for name in files:
            path = os.path.join(directory, name)
            with open(path, "rb") as handle:
                found[os.path.relpath(path, root)] = handle.read()
            times[os.path.relpath(path, root)] = os.stat(path).st_mtime_ns
    return found, times


class _Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.loaded = config_mod.load(self.project, validate_result=False)
        self.paths = store.locate(self.loaded)
        self.workspace = ws.Workspace(self.project, self.paths.workspace, WF)

    def reload(self) -> None:
        self.loaded = config_mod.load(self.project, validate_result=False)

    def make(self, in_flight: Any = None, last_activity: float = NOW) -> None:
        """The workflow, with ``in_flight`` as its ledger's entries; what its state holds is kept."""
        state: Dict[str, Any] = self.workspace.read_state()
        state.pop("ledger", None)
        if in_flight is not None:
            state["ledger"] = {
                "epoch": "e",
                "started_at": "2026-12-03T00:00:00Z",
                "started_monotonic": last_activity,
                "last_activity_monotonic": last_activity,
                "in_flight": in_flight,
            }
        os.makedirs(self.workspace.dir, exist_ok=True)
        with open(self.workspace.state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)

    def read(self, wf_id: Any = WF, now: Optional[float] = NOW) -> pw.WorkflowView:
        return pw.read(self.loaded, self.paths, wf_id, drift.listed_workflows(self.paths), now)


class TestStalls(_Case):
    def test_a_dead_pid_is_stalled(self):
        self.make({"a": in_flight_entry("implementer", 4242)})
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            found = self.read()
        self.assertEqual(
            (found.exists, found.in_flight, found.stalled_stages), (True, ("implementer",), ("implementer",))
        )

    def test_a_live_pid_within_its_deadline_is_not(self):
        self.make({"a": in_flight_entry("implementer", os.getpid())})
        found = self.read()
        self.assertEqual((found.in_flight, found.stalled_stages), (("implementer",), ()))

    def test_a_live_pid_well_past_its_deadline_is(self):
        self.make({"a": in_flight_entry("implementer", os.getpid(), started=NOW - 200, deadline=100)})
        self.assertEqual(self.read().stalled_stages, ("implementer",))

    def test_the_threshold_is_one_and_a_half_deadlines(self):
        with mock.patch.object(execution_tree, "pid_alive", return_value=True):
            for elapsed, stalled in ((150, False), (151, True)):
                with self.subTest(elapsed=elapsed):
                    entries = {"a": in_flight_entry("implementer", 1, started=NOW - elapsed, deadline=100)}
                    self.assertEqual(bool(ledger_mod.stalls_of(entries, NOW)), stalled)

    def test_a_live_pid_without_a_deadline_is_not_stalled(self):
        with mock.patch.object(execution_tree, "pid_alive", return_value=True):
            entries = {"a": in_flight_entry("implementer", 1, started=NOW - 10**6, deadline=None)}
            self.assertEqual(ledger_mod.stalls_of(entries, NOW), [])

    def test_a_missing_start_time_reads_as_just_started(self):
        entry = in_flight_entry("implementer", 1, deadline=100)
        del entry["started_monotonic"]
        with mock.patch.object(execution_tree, "pid_alive", return_value=True):
            self.assertEqual(ledger_mod.stalls_of({"a": entry}, NOW), [])

    def test_nothing_in_flight(self):
        self.make({})
        found = self.read()
        self.assertEqual((found.in_flight, found.stalled_stages, found.notes), ((), (), ()))
        self.make()
        self.assertEqual(self.read().in_flight, ())

    def test_stalls_of_is_what_the_ledger_says(self):
        dead = GONE_PID
        entries = {
            "a": in_flight_entry("implementer", dead),
            "b": in_flight_entry("test", os.getpid()),
            "c": in_flight_entry("review", os.getpid(), started=NOW - 1000, deadline=100),
        }
        self.make(entries)
        alive = {dead: False, os.getpid(): True}
        with (
            mock.patch.object(ledger_mod.time, "time", return_value=NOW),
            mock.patch.object(execution_tree, "pid_alive", side_effect=lambda pid: alive.get(pid, False)),
        ):
            from_ledger = ledger_mod.Ledger(self.workspace).stalls()
            pure = ledger_mod.stalls_of(entries, NOW)
        self.assertEqual(pure, from_ledger)
        self.assertEqual(sorted(stall["stage"] for stall in pure), ["implementer", "review"])

    def test_an_idle_ledger_still_shows_its_stall(self):
        """The one difference from ``Ledger.stalls``: an idle reset hides the entries there, not here."""
        idle = NOW - ledger_mod.DEFAULT_BUDGETS["session_idle_reset_seconds"] - 100
        self.make({"a": in_flight_entry("implementer", 4242, started=idle)}, last_activity=idle)
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            self.assertEqual(self.read().stalled_stages, ("implementer",))
            with mock.patch.object(ledger_mod.time, "time", return_value=NOW):
                self.assertEqual(ledger_mod.Ledger(self.workspace).stalls(), [])


class TestBadEntries(_Case):
    def test_each_is_left_out_and_never_asked_about(self):
        run_cli("config", "set", "design.ask_questions", "true")
        self.reload()
        bad = {
            "a": in_flight_entry("x", 0) | {"pid": "x"},
            "b": in_flight_entry("x", 10**12),
            "c": in_flight_entry("x", 4242) | {"deadline_seconds": "nan"},
            "d": "not a mapping",
            "e": in_flight_entry("x", 4243) | {"pid": True},
            "f": in_flight_entry("x", 4244, started=float("inf")),
            "g": in_flight_entry("x", 4245) | {"stage": 5},
            "h": in_flight_entry("x", -1),
            "i": in_flight_entry("x", 4246, started=-1),
            "j": in_flight_entry("x", 4247) | {"started_monotonic": True},
        }
        self.write("q.md", QUESTION)
        self.assertEqual(
            run_cli(
                "--workflow", WF, "design", "questions", "record", "--by", "orchestrator", "--file", "q.md"
            )[0],
            0,
        )
        self.make(bad)
        ws.write_text(self.workspace.plan_path, "# Plan\n")
        with mock.patch.object(execution_tree, "pid_alive", return_value=False) as alive:
            found = self.read()
        alive.assert_not_called()
        self.assertEqual((found.in_flight, found.stalled_stages), ((), ()))
        self.assertEqual(len(found.notes), len(bad))
        for note in found.notes:
            self.assertIn("is left out", note)
        self.assertEqual(found.questions_open, 1)
        self.assertTrue(found.plan_pending)

    def test_entries_that_are_not_a_mapping(self):
        entries, notes = pw.valid_in_flight(["x"])
        self.assertEqual((entries, len(notes)), ({}, 1))
        self.assertEqual(pw.valid_in_flight(None), ({}, []))


class TestOtherViews(_Case):
    def test_a_pending_plan(self):
        self.make({})
        ws.write_text(self.workspace.plan_path, "# Plan\n")
        found = self.read()
        self.assertTrue(found.plan_pending)
        self.assertEqual(found.plan_approval, "pending")
        self.assertEqual(found.status_command, "dev-orchestra --workflow p.t-1 status")

    def test_a_missing_workflow(self):
        found = self.read("p.t-2")
        self.assertEqual((found.exists, found.status_command), (False, None))
        self.assertFalse(os.path.exists(os.path.join(self.paths.workspace, "workflows", "p.t-2")))

    def test_the_id_guard(self):
        self.make({})
        before = snapshot(self.project)[0]
        for wf_id in ("../x", "demo.t1-0/..", "p.t-01", "P.t-1", 5):
            with self.subTest(wf_id=wf_id):
                found = self.read(wf_id)
                self.assertFalse(found.exists)
                self.assertIsNone(found.status_command)
        self.assertEqual(snapshot(self.project)[0], before)

    def test_a_hand_started_workflow_is_read_when_listed(self):
        self.assertFalse(self.read("issue-436").exists)
        hand = ws.Workspace(self.project, self.paths.workspace, "issue-436")
        os.makedirs(hand.dir)
        ws.write_text(hand.plan_path, "# Plan\n")
        found = self.read("issue-436")
        self.assertTrue(found.exists)
        self.assertEqual(found.status_command, "dev-orchestra --workflow issue-436 status")
        self.assertTrue(found.plan_pending)
        self.assertFalse(found.not_started)
        self.assertFalse(found.as_json()["not_started"])

    def test_a_linked_workflow_folder_is_not_read(self):
        """A junction on Windows, a symlink elsewhere: listed, and refused."""
        target = os.path.join(self.tmp, "elsewhere")
        os.makedirs(target)
        with open(os.path.join(target, "state.json"), "w", encoding="utf-8") as handle:
            json.dump({"ledger": {"in_flight": {"a": in_flight_entry("implementer", os.getpid())}}}, handle)
        link = self.workspace.dir
        os.makedirs(os.path.dirname(link))
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        self.assertIn(WF, drift.listed_workflows(self.paths))
        found = self.read()
        self.assertEqual((found.exists, found.in_flight, found.status_command), (False, (), None))
        self.assertEqual(found.notes, ("workflow p.t-1 is reached through a link and is not read",))
        self.assertFalse(found.not_started)

    def test_an_unexpected_error_is_a_note(self):
        self.make({})
        with mock.patch.object(pw, "valid_in_flight", side_effect=RuntimeError("boom")):
            found = self.read()
        self.assertTrue(found.exists)
        self.assertIn("could not be read (RuntimeError)", found.notes[0])
        self.assertTrue(found.activity_unknown)

    def test_a_state_that_cannot_be_parsed_is_not_idle(self):
        self.make({})
        with open(self.workspace.state_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        found = self.read()
        self.assertTrue(found.exists)
        self.assertTrue(found.activity_unknown)
        self.assertEqual(found.in_flight, ())
        self.assertEqual(len(found.notes), 1)
        self.assertIn("state.json could not be read", found.notes[0])

    def test_a_readable_state_is_known(self):
        self.make({})
        self.assertFalse(self.read().activity_unknown)

    def test_a_state_that_is_not_a_mapping_is_not_idle(self):
        self.make({})
        with open(self.workspace.state_path, "w", encoding="utf-8") as handle:
            handle.write("[]")
        self.assertTrue(self.read().activity_unknown)

    def test_a_state_path_that_cannot_be_read_is_not_idle(self):
        self.make({})
        os.remove(self.workspace.state_path)
        os.mkdir(self.workspace.state_path)
        self.assertTrue(self.read().activity_unknown)

    def unread_state(self) -> pw.WorkflowView:
        """The view, which must not have read ``state.json`` in full by any way."""
        ws.write_text(self.workspace.plan_path, "# Plan\n")
        with mock.patch.object(ws, "_read_shared", side_effect=AssertionError("read in full")):
            found = self.read()
        self.assertEqual((found.exists, found.activity_unknown, found.in_flight), (True, True, ()))
        self.assertEqual((found.plan_pending, found.questions_open), (False, 0))
        [note] = found.notes
        self.assertIn("state.json could not be read", note)
        return found

    def test_a_state_over_the_cap_is_not_read(self):
        self.make({"a": in_flight_entry("implementer", os.getpid())})
        with mock.patch.object(store, "WORKFLOW_STATE_CAP", 32):
            [note] = self.unread_state().notes
        self.assertIn("larger than 32 bytes", note)

    def test_a_read_that_fails_once_is_tried_again(self):
        self.make({"a": in_flight_entry("implementer", os.getpid())})
        real, calls = store.read_contained, []

        def once_broken(*args: Any) -> Any:
            calls.append(args)
            if len(calls) == 1:
                raise store.ProjectError("could not be read (busy)")
            return real(*args)

        with mock.patch.object(store, "read_contained", once_broken):
            found = self.read()
        self.assertEqual((found.in_flight, found.activity_unknown), (("implementer",), False))

    def test_a_state_that_is_a_link_is_not_read(self):
        target = os.path.join(self.tmp, "outside.json")
        with open(target, "w", encoding="utf-8") as handle:
            json.dump({"ledger": {"in_flight": {"a": in_flight_entry("implementer", os.getpid())}}}, handle)
        os.makedirs(self.workspace.dir)
        try:
            os.symlink(target, self.workspace.state_path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.unread_state()

    def test_an_absent_state_is_known_and_idle(self):
        self.make({})
        os.remove(self.workspace.state_path)
        found = self.read()
        self.assertFalse(found.activity_unknown)
        self.assertEqual(found.notes, ())


class TestReadOnly(_Case):
    def setUp(self):
        super().setUp()
        global_path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(global_path), exist_ok=True)
        with open(global_path, "w", encoding="utf-8") as handle:
            handle.write("version: 1\ndesign:\n  require_approval: auto\n  ask_questions: true\n")
        self.reload()
        self.write("q.md", QUESTION)
        code, _, err = run_cli(
            "--workflow", WF, "design", "questions", "record", "--by", "orchestrator", "--file", "q.md"
        )
        self.assertEqual(code, 0, err)
        self.make({"a": in_flight_entry("implementer", GONE_PID)})
        ws.write_text(self.workspace.plan_path, "# Plan\n\n## Files to Modify\n\n- app.py\n")
        design = self.workspace.design_review()
        os.makedirs(design.reviews_dir, exist_ok=True)
        ws.write_text(design.snapshot_meta_path, json.dumps({"round_id": "r1"}))
        ws.write_text(design.consolidated_json_path, json.dumps({"findings": [], "iteration": 1}))
        ws.write_text(os.path.join(self.paths.workspace, "current.json"), json.dumps({"workflow": "other"}))

    def test_three_reads_change_nothing(self):
        for unattended in (False, True):
            with self.subTest(unattended=unattended):
                if unattended:
                    os.environ["DEV_ORCHESTRA_UNATTENDED"] = "1"
                before, times = snapshot(self.project)
                for _ in range(3):
                    found = self.read(now=None)
                    self.assertEqual(found.stalled_stages, ("implementer",))
                    self.assertEqual(found.questions_open, 1)
                after, after_times = snapshot(self.project)
                self.assertEqual(sorted(after), sorted(before))
                self.assertEqual(after, before)
                self.assertEqual(after_times, times)
