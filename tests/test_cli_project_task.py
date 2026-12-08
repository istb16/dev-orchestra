"""``project task start``, ``link`` and ``report`` (#436)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import time
import unittest
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock

from helpers import IsolatedCase, has_git, make_dir_link, remove_link, remove_tree, run_cli
from test_project_run import dead_pid, in_flight_entry, live_record

from orchestrator import acceptance
from orchestrator import cli_project_common as common
from orchestrator import config as config_mod
from orchestrator import project_run as run
from orchestrator import project_store as store
from orchestrator import workspace as ws

PAST = "2020-01-01T00:00:00Z"
EARLIER = "2019-01-01T00:00:00Z"
FUTURE = "2099-01-01T00:00:00Z"
FIXTURE = "fixture-wf"
URL = "https://example.invalid/o/r/pull/1"


def confirmed(at: str = PAST) -> Dict[str, Any]:
    return {"kind": "confirmed", "at": at}


def linked(wf_id: str, started: str = PAST, current: bool = True, **extra: Any) -> Dict[str, Any]:
    return dict({"id": wf_id, "started_at": started, "current": current}, **extra)


def record(
    decision: Optional[Dict[str, Any]] = None, *workflows: Dict[str, Any], **extra: Any
) -> Dict[str, Any]:
    entry = {"workflows": list(workflows), "decision": decision, "decision_history": [], "results": []}
    entry.update(extra)
    return entry


def files_under(root: str, skip: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """Every directory, and every file's bytes and ``mtime_ns``, under ``root``; ``.git/objects`` left out."""
    found: Dict[str, Any] = {}
    for directory, dirs, files in os.walk(root):
        relative_dir = os.path.relpath(directory, root).replace(os.sep, "/")
        if relative_dir == ".git/objects" or relative_dir.startswith(".git/objects/"):
            dirs[:] = []
            continue
        for name in dirs:
            found[os.path.normpath(os.path.join(relative_dir, name)).replace(os.sep, "/")] = None
        for name in files:
            relative = os.path.normpath(os.path.join(relative_dir, name)).replace(os.sep, "/")
            if relative in skip:
                continue
            path = os.path.join(directory, name)
            with open(path, "rb") as handle:
                found[relative] = (handle.read(), os.stat(path).st_mtime_ns)
    return found


@unittest.skipUnless(has_git(), "git is required")
class _Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "print('hi')\n")
        self.commit_all("first")
        self.ok("project", "init", "demo")
        self.ok("project", "task", "new", "t1")
        self.ok("project", "task", "new", "t2")
        self.tasks: Dict[str, Any] = {"t1": record(confirmed())}
        self.save()
        self.fixture()

    # -- the repository ------------------------------------------------------

    def loaded(self) -> config_mod.LoadedConfig:
        return config_mod.load(self.project, validate_result=False)

    def paths(self) -> store.Paths:
        return store.locate(self.loaded())

    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.loaded().root).replace(os.sep, "/")

    def save(self, project_id: str = "demo", tasks: Optional[Dict[str, Any]] = None) -> None:
        path = self.paths().state_path(project_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = {"format": 0, "project": project_id, "tasks": self.tasks if tasks is None else tasks}
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle)

    def state(self, project_id: str = "demo") -> Dict[str, Any]:
        read = store.read_state(self.paths(), project_id)
        self.assertEqual(read.problem, "")
        return read.data

    def task_record(self, task_id: str = "t1") -> Dict[str, Any]:
        return self.state()["tasks"][task_id]

    def active(self) -> Optional[Dict[str, Any]]:
        read = store.read_active(self.paths())
        self.assertEqual(read.problem, "")
        return read.record

    def wf_dir(self, wf_id: str) -> str:
        return os.path.join(self.paths().workspace, "workflows", wf_id)

    def put(self, wf_id: str, relative: str, content: Any) -> str:
        path = os.path.join(self.wf_dir(wf_id), *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not isinstance(content, (str, bytes)):
            content = json.dumps(content)
        with open(path, "wb") as handle:
            handle.write(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    def make_workflow(self, wf_id: str) -> str:
        os.makedirs(self.wf_dir(wf_id), exist_ok=True)
        return self.wf_dir(wf_id)

    def fixture(self) -> None:
        """The records a reconciling read would rewrite: every command must leave them as they are."""
        dead = dead_pid()
        self.put(
            FIXTURE, "jobs/dead.json", {"id": "dead", "status": "running", "pid": dead, "started_at": PAST}
        )
        self.put(
            FIXTURE,
            "execution/units.json",
            {"plan_sha256": "x", "units": {"u": {"status": "running", "pid": dead}}},
        )
        self.put(
            FIXTURE, "state.json", {"ledger": {"in_flight": {"a": in_flight_entry("implementer", dead)}}}
        )

    def link_dir(self, link: str, target: str) -> None:
        os.makedirs(target, exist_ok=True)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))

    # -- running the commands -----------------------------------------------

    def mine(self) -> Tuple[str, ...]:
        """The files a successful command may change: the Project's state and the active record."""
        paths = self.paths()
        states = [self.rel(paths.state_path(project_id)) for project_id in store.list_projects(paths)]
        return (*states, self.rel(paths.active_path()))

    @contextlib.contextmanager
    def watched(self, skip: Tuple[str, ...]) -> Iterator[None]:
        before = files_under(self.project, skip)
        yield
        after = files_under(self.project, skip)
        self.assertEqual(sorted(after), sorted(before))
        for key in before:
            self.assertEqual(after[key], before[key], key)

    def ok(self, *argv: str) -> str:
        if argv[:2] == ("project", "task") and argv[2] in ("start", "link", "report"):
            with self.watched(self.mine()):
                code, out, err = run_cli(*argv)
        else:
            code, out, err = run_cli(*argv)
        self.assertEqual(code, 0, (argv, out, err))
        return out

    def payload(self, *argv: str) -> Dict[str, Any]:
        return json.loads(self.ok(*argv, "--json"))

    def refused(self, argv: Tuple[str, ...], code: int, fragment: str) -> str:
        """Exit ``code`` with ``fragment`` on stderr; nothing changed, state and active record included."""
        with self.watched(()):
            found, out, err = run_cli(*argv)
        self.assertEqual(found, code, (argv, out, err))
        self.assertIn(fragment, err)
        self.assertEqual(out, "")
        return err

    def start(self, *extra: str) -> Tuple[str, ...]:
        return ("project", "task", "start", "t1", *extra)

    def link(self, wf_id: str, task_id: str = "t1", *extra: str) -> Tuple[str, ...]:
        return ("project", "task", "link", task_id, wf_id, *extra)

    def report(self, *extra: str) -> Tuple[str, ...]:
        return ("project", "task", "report", "t1", *extra)


# --------------------------------------------------------------------------- start


class TestStartRefusals(_Case):
    def test_waiting_on_a_human_exits_8(self):
        cases = {
            "draft": (record(None), "must be confirmed first"),
            "on-hold": (record({"kind": "held", "at": PAST}), "is on-hold: resume or reject"),
            "rejected": (record({"kind": "rejected", "at": PAST}), "is rejected: resume, or leave it"),
            "awaiting-acceptance": (
                record(confirmed(), linked("demo.t1-1", reported_at=PAST)),
                "is awaiting-acceptance: accept, reject or send back",
            ),
            "done": (record({"kind": "accepted", "at": PAST}), "is done:"),
        }
        for name, (rec, fragment) in cases.items():
            with self.subTest(case=name):
                self.tasks["t1"] = rec
                self.save()
                self.refused(self.start(), 8, fragment)

    def test_an_unmet_dependency_exits_8(self):
        self.ok("project", "task", "new", "t3", "--depends-on", "t2")
        self.tasks["t3"] = record(confirmed())
        self.save()
        self.refused(("project", "task", "start", "t3"), 8, "waits on t2")

    def test_exit_2(self):
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1"))
        self.save()
        self.refused(self.start(), 2, "already running workflow demo.t1-1")
        self.refused(("project", "task", "start", "nope"), 2, "no task nope in Project demo")

    def test_an_unreadable_task(self):
        path = os.path.join(self.paths().tasks_dir("demo"), "bad.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("no front matter\n")
        self.refused(("project", "task", "start", "bad"), 2, "task bad cannot be read")

    def test_a_project_that_is_not_ok(self):
        with open(self.paths().project_file("demo"), "w", encoding="utf-8") as handle:
            handle.write("no front matter\n")
        self.refused(self.start(), 2, "its definition is unreadable")

    def test_an_unreadable_state(self):
        with open(self.paths().state_path("demo"), "w", encoding="utf-8") as handle:
            handle.write("{")
        self.refused(self.start(), 2, "left as it is")

    def test_no_workflow_number_left(self):
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-999", started=EARLIER))
        self.save()
        self.refused(self.start(), 2, "no workflow number left")

    def test_the_clock(self):
        self.tasks["t1"] = record(confirmed(FUTURE))
        self.save()
        self.refused(self.start(), 2, "later than now")

    def test_the_active_lock_not_acquired(self):
        with mock.patch.object(ws.file_lock, "__enter__", lambda lock: lock):
            self.refused(self.start(), 2, "another project command holds")


class TestStart(_Case):
    def test_a_first_start(self):
        head = self.git("rev-parse", "HEAD").stdout.strip()
        payload = self.payload(*self.start())
        self.assertEqual(
            sorted(payload),
            sorted(
                [
                    "project",
                    "task",
                    "workflow",
                    "n",
                    "base_commit",
                    "first_start",
                    "active",
                    "steps",
                    "notes",
                    "send_back",
                ]
            ),
        )
        self.assertIsNone(payload["send_back"])
        self.assertEqual((payload["workflow"], payload["n"], payload["first_start"]), ("demo.t1-1", 1, True))
        self.assertEqual(payload["base_commit"], head)
        rec = self.task_record()
        self.assertEqual(rec["base_commit"], head)
        self.assertEqual([(e["id"], e["current"]) for e in rec["workflows"]], [("demo.t1-1", True)])
        active = self.active() or {}
        self.assertEqual((active["workflow"], active["claim"]), ("demo.t1-1", payload["active"]["claim"]))
        self.assertFalse(os.path.lexists(self.wf_dir("demo.t1-1")))
        self.assertIn("--workflow demo.t1-1", payload["steps"][0])

    def test_the_text(self):
        out = self.ok(*self.start())
        self.assertIn(
            "Linked workflow demo.t1-1 to task t1 (Project demo); the active record is held by demo/t1.", out
        )
        self.assertIn("give every command --workflow demo.t1-1", out)
        self.assertIn("When it is done: dev-orchestra project task report t1 --project demo", out)

    def test_n_ignores_hand_started_ids_and_skips_a_folder(self):
        self.tasks["t1"] = record(
            {"kind": "sent-back", "at": PAST},
            linked("demo.t1-1", EARLIER, current=False),
            linked("issue-436", EARLIER),
            base_commit=None,
        )
        self.save()
        self.make_workflow("demo.t1-2")
        payload = self.payload(*self.start())
        self.assertEqual((payload["workflow"], payload["first_start"]), ("demo.t1-3", False))
        rec = self.task_record()
        self.assertEqual([e["current"] for e in rec["workflows"]], [False, False, True])
        self.assertIsNone(rec["base_commit"])

    def test_with_no_commit_the_base_is_null(self):
        remove_tree(os.path.join(self.project, ".git"))
        os.remove(os.path.join(self.project, "app.py"))
        self.init_git_repo()
        payload = self.payload(*self.start())
        self.assertIsNone(payload["base_commit"])
        self.assertIn("base_commit", self.task_record())
        self.assertIsNone(self.task_record()["base_commit"])

    def test_the_same_task_holding_the_record_is_allowed(self):
        store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": None})
        self.ok(*self.start())

    def test_another_task_holding_the_record(self):
        store.write_active(self.paths(), {"project": "demo", "task": "t2", "workflow": None})
        self.refused(self.start(), 2, "demo/t2")


class TestWorkingTree(_Case):
    def test_a_dirty_first_start(self):
        self.write("app.py", "changed\n")
        self.refused(self.start(), 2, "uncommitted changes outside the workspace: app.py")

    def test_outside_a_repository(self):
        remove_tree(os.path.join(self.project, ".git"))
        self.refused(self.start(), 2, "git could not read the working tree")

    def test_changes_under_projects_dir_are_allowed(self):
        self.write(".dev-orchestra.yaml", "version: 1\nprojects:\n  dir: defs\n")
        self.commit_all("config")
        self.ok("project", "init", "other")
        self.ok("project", "task", "new", "x", "--project", "other")
        self.save("other", {"x": record(confirmed())})
        self.assertTrue(os.path.isdir(os.path.join(self.project, "defs", "other")))
        self.ok("project", "task", "start", "x", "--project", "other")

    def test_a_retry_after_a_resume_may_be_dirty(self):
        self.tasks["t1"] = record({"kind": "resumed", "at": PAST}, linked("demo.t1-1", EARLIER))
        self.save()
        self.write("app.py", "changed\n")
        self.assertEqual(self.payload(*self.start())["workflow"], "demo.t1-2")


class TestLiveRuns(_Case):
    def test_live_runs_refuse_even_with_force(self):
        cases = {
            "a job": ("jobs/j.json", live_record(id="j", stage="implementer"), "may still be running"),
            "a stage": (
                "state.json",
                {"ledger": {"in_flight": {"a": in_flight_entry("review", os.getpid(), time.time())}}},
                "is in flight",
            ),
            "a unit": ("execution/units.json", {"units": {"u1": live_record()}}, "unit u1 is running"),
        }
        for name, (relative, content, fragment) in cases.items():
            with self.subTest(case=name):
                path = self.put("live", relative, content)
                self.refused(self.start(), 2, fragment)
                self.refused(self.start("--force"), 2, fragment)
                os.remove(path)

    def test_unknown_activity_needs_force(self):
        cases = {
            "state.json": ("state.json", "{"),
            "units.json": ("execution/units.json", "{"),
            "a malformed in-flight entry": (
                "state.json",
                {"ledger": {"in_flight": {"a": in_flight_entry("x", "x")}}},
            ),
            "a unit's job id": ("execution/units.json", {"units": {"u": live_record(job="../../x")}}),
        }
        for index, (name, (relative, content)) in enumerate(cases.items()):
            with self.subTest(case=name):
                wf_id = "unknown-%d" % index
                self.put(wf_id, relative, content)
                self.refused(self.start(), 2, "whether it runs is not known")
                code, out, err = run_cli(*self.start("--force", "--json"))
                self.assertEqual(code, 0, err)
                payload = json.loads(out)
                self.assertTrue(any(wf_id in note for note in payload["notes"]))
                self.assertIn("whether it runs is not known", err)
                # Back to where it was, for the next case.
                store.write_active(self.paths(), None)
                self.save()
                shutil.rmtree(self.wf_dir(wf_id))

    def test_what_has_stopped_is_allowed(self):
        self.put("stopped", "jobs/done.json", live_record(status="succeeded"))
        self.put(
            "stopped", "execution/units.json", {"units": {"u": {"status": "running", "pid": dead_pid()}}}
        )
        self.ok(*self.start())


class TestConcurrency(_Case):
    def test_a_failed_state_write_undoes_the_take(self):
        before = files_under(self.project)
        with mock.patch.object(store, "update_state", side_effect=store.ProjectError("boom")):
            code, _, err = run_cli(*self.start())
        self.assertEqual(code, 2)
        self.assertIn("boom", err)
        self.assertEqual(files_under(self.project), before)
        self.assertIsNone(self.active())

    def test_the_task_changed_between_the_read_and_the_write(self):
        paths = self.paths()
        stale = store.read_state(paths, "demo", ["t1", "t2"])
        self.tasks["t1"] = dict(self.tasks["t1"], decision_history=[{"kind": "confirmed", "at": EARLIER}])
        self.save()
        injected = files_under(self.project)
        with mock.patch.object(store, "read_state", return_value=stale):
            code, _, err = run_cli(*self.start())
        self.assertEqual(code, 2)
        self.assertIn("the task changed while starting", err)
        self.assertEqual(files_under(self.project), injected)
        self.assertIsNone(self.active())

    def test_another_task_takes_the_record_after_the_checks(self):
        original = run.live_runs

        def live_runs(*args: Any, **kwargs: Any) -> run.LiveRuns:
            store.write_active(self.paths(), {"project": "demo", "task": "t2", "workflow": None})
            return original(*args, **kwargs)

        state_before = self.state()
        with mock.patch.object(run, "live_runs", live_runs):
            code, _, err = run_cli(*self.start())
        self.assertEqual(code, 2)
        self.assertIn("demo/t2", err)
        self.assertEqual(self.state(), state_before)

    def interleaved(self, inside: Callable[[], None], a_fails: bool) -> Tuple[int, str, str]:
        """Start A, with ``inside`` run where A's state write would begin."""
        original = store.update_state
        calls: List[int] = []

        def update(paths: store.Paths, project_id: str, mutate: Any) -> Any:
            if calls:
                return original(paths, project_id, mutate)
            calls.append(1)
            inside()
            if a_fails:
                raise store.ProjectError("A fails")
            return original(paths, project_id, mutate)

        with mock.patch.object(store, "update_state", update):
            return run_cli(*self.start("--json"))

    def test_reverse_interleaving(self):
        b_out: List[str] = []

        def b() -> None:
            with mock.patch.object(run, "next_workflow_n", return_value=2):
                code, out, err = run_cli(*self.start("--json"))
            self.assertEqual(code, 0, err)
            b_out.append(out)

        code, _, err = self.interleaved(b, a_fails=False)
        self.assertEqual(code, 2)
        self.assertIn("the task changed while starting", err)
        b_payload = json.loads(b_out[0])
        active = self.active() or {}
        self.assertEqual((active["workflow"], active["claim"]), ("demo.t1-2", b_payload["active"]["claim"]))
        current = [e["id"] for e in self.task_record()["workflows"] if e["current"]]
        self.assertEqual(current, ["demo.t1-2"])

    def test_forward_interleaving(self):
        """B takes inside A's window, A's write lands, then B's fails: B puts A's record back."""
        original = store.update_state
        a_mutate: List[Any] = []

        def b() -> None:
            def b_update(paths: store.Paths, project_id: str, mutate: Any) -> Any:
                original(paths, project_id, a_mutate[0])  # A's write lands first
                raise store.ProjectError("B fails")

            with (
                mock.patch.object(store, "update_state", b_update),
                mock.patch.object(run, "next_workflow_n", return_value=2),
            ):
                code, _, err = run_cli(*self.start())
            self.assertEqual(code, 2, err)

        calls: List[int] = []

        def a_update(paths: store.Paths, project_id: str, mutate: Any) -> Any:
            calls.append(1)
            a_mutate.append(mutate)
            b()
            return self.state()

        with mock.patch.object(store, "update_state", a_update):
            code, out, err = run_cli(*self.start("--json"))
        self.assertEqual(code, 0, err)
        a_payload = json.loads(out)
        active = self.active() or {}
        self.assertEqual((active["workflow"], active["claim"]), ("demo.t1-1", a_payload["active"]["claim"]))
        current = [e["id"] for e in self.task_record()["workflows"] if e["current"]]
        self.assertEqual(current, ["demo.t1-1"])

    def test_both_fail(self):
        state_before = self.state()

        def b() -> None:
            with mock.patch.object(store, "update_state", side_effect=store.ProjectError("B fails")):
                code, _, _ = run_cli(*self.start())
            self.assertEqual(code, 2)

        code, _, _ = self.interleaved(b, a_fails=True)
        self.assertEqual(code, 2)
        self.assertIsNone(self.active())
        self.assertEqual(self.state(), state_before)


# --------------------------------------------------------------------------- the sent-back boundaries


class TestSentBack(_Case):
    def test_start(self):
        self.tasks["t1"] = record({"kind": "sent-back", "at": PAST}, linked("demo.t1-1", EARLIER))
        self.save()
        self.write("app.py", "dirty\n")
        self.assertEqual(self.payload(*self.start())["workflow"], "demo.t1-2")

    def test_start_refused_once_a_workflow_is_linked(self):
        for name, started in (("in the same second", PAST), ("since", "2021-01-01T00:00:00Z")):
            with self.subTest(case=name):
                self.tasks["t1"] = record({"kind": "sent-back", "at": PAST}, linked("demo.t1-1", started))
                self.save()
                self.refused(self.start(), 2, "already running workflow")

    def test_link(self):
        for name, started in (("fresh", EARLIER), ("stale", "2021-01-01T00:00:00Z")):
            with self.subTest(case=name):
                self.tasks["t1"] = record({"kind": "sent-back", "at": PAST}, linked("demo.t1-1", started))
                self.save()
                store.write_active(self.paths(), None)
                self.make_workflow("hand-%s" % name)
                payload = self.payload(*self.link("hand-%s" % name))
                self.assertEqual(payload["state"], "running")
                self.assertEqual((self.active() or {})["workflow"], "hand-%s" % name)
                workflows = self.task_record()["workflows"]
                self.assertEqual([(e["id"], e["current"]) for e in workflows][-1], ("hand-%s" % name, True))
                self.assertFalse(workflows[0]["current"])

    def test_report(self):
        self.tasks["t1"] = record({"kind": "sent-back", "at": PAST}, linked("demo.t1-1", EARLIER))
        self.save()
        self.make_workflow("demo.t1-1")
        self.refused(self.report(), 2, "start it first")
        self.tasks["t1"] = record(
            {"kind": "sent-back", "at": PAST}, linked("demo.t1-2", "2021-01-01T00:00:00Z")
        )
        self.save()
        self.make_workflow("demo.t1-2")
        self.ok(*self.report())
        [task] = [t for t in self.payload("project", "show")["tasks"] if t["id"] == "t1"]
        self.assertEqual(task["state"], "awaiting-acceptance")

    def test_report_and_the_clock(self):
        cases = [
            (
                "now is the send-back",
                {"kind": "sent-back", "at": "2021-01-01T00:00:00Z"},
                "2021-01-01T00:00:00Z",
            ),
            (
                "a minute before the send-back",
                {"kind": "sent-back", "at": "2021-01-01T00:00:00Z"},
                "2020-12-31T23:59:00Z",
            ),
            ("before a confirmation", confirmed("2021-01-01T00:00:00Z"), "2020-12-31T23:59:00Z"),
        ]
        self.make_workflow("demo.t1-1")
        for name, decision, now in cases:
            with self.subTest(case=name):
                self.tasks["t1"] = record(decision, linked("demo.t1-1", "2021-01-01T00:00:00Z"))
                self.save()
                with mock.patch.object(ws, "utcnow", return_value=now):
                    self.refused(self.report(), 2, "report again after")

    def test_report_already_reported(self):
        self.tasks["t1"] = record(
            confirmed(PAST), linked("demo.t1-1", PAST, reported_at="2019-12-31T23:59:59Z")
        )
        self.save()
        self.make_workflow("demo.t1-1")
        self.refused(self.report(), 2, "was already reported")


# --------------------------------------------------------------------------- the send-back reason (#437)

LATER = "2021-01-01T00:00:00Z"
#: Control characters, the Unicode line separators and the bidirectional controls.
RAW = re.compile(
    "[\x00-\x09\x0b-\x1f\x7f-\x9f%s]"
    % "".join(chr(code) for code in (0x2028, 0x2029, 0x200E, 0x200F, 0x202E))
)


def sent_back(**extra: Any) -> Dict[str, Any]:
    return dict({"kind": "sent-back", "at": PAST, "by": "human"}, **extra)


class TestSendBackReason(_Case):
    def set_decision(self, decision: Dict[str, Any]) -> None:
        self.tasks["t1"] = record(decision, linked("demo.t1-1", EARLIER, reported_at=EARLIER))
        self.save()

    def test_the_reason_goes_first(self):
        self.set_decision(sent_back(note="the tests are missing"))
        payload = self.payload(*self.start())
        self.assertEqual(payload["send_back"], {"note": "the tests are missing", "at": PAST, "by": "human"})
        self.assertTrue(payload["steps"][0].startswith("Sent back at %s: the tests are missing" % PAST))
        self.assertIn("of workflow demo.t1-2", payload["steps"][0])
        self.assertIn("--workflow demo.t1-2", payload["steps"][1])

    def test_a_long_reason_is_shown_whole(self):
        note = "w" * 1500
        self.set_decision(sent_back(note=note))
        payload = self.payload(*self.start())
        self.assertIn(note, payload["steps"][0])
        self.assertEqual(payload["send_back"]["note"], note)

    def test_a_credential_in_the_note_is_redacted(self):
        secret = "sk-" + "a" * 40
        self.set_decision(sent_back(note="leaked " + secret, by="model"))
        payload = self.payload(*self.start())
        self.assertIn("[redacted]", payload["send_back"]["note"])
        self.assertEqual(payload["send_back"]["by"], "model")
        self.assertNotIn(secret, json.dumps(payload))
        self.assertIn("[redacted]", payload["steps"][0])

    def test_the_text(self):
        self.set_decision(sent_back(note="the tests are missing"))
        out = self.ok(*self.start())
        self.assertIn(
            "Sent back at %s: the tests are missing -- put this reason into the next request" % PAST, out
        )

    def test_an_old_send_back_without_a_note(self):
        self.set_decision({"kind": "sent-back", "at": PAST})
        payload = self.payload(*self.start())
        self.assertEqual(payload["send_back"], {"note": None, "at": PAST, "by": None})
        self.assertFalse(any(step.startswith("Sent back") for step in payload["steps"]))
        self.assertEqual(payload["notes"], [])

    def test_an_old_send_back_without_a_note_in_text(self):
        self.set_decision({"kind": "sent-back", "at": PAST})
        out = self.ok(*self.start())
        self.assertNotIn("Sent back", out)
        self.assertNotIn("not shown", out)
        self.assertIn("--workflow demo.t1-2", out)

    def test_hostile_values_are_left_out(self):
        cases = {
            "a bidi character": "fix %s it" % chr(0x202E),
            "5000 characters": "x" * 5000,
            "a number": 5,
            "a list": ["fix it"],
        }
        # Eight starts in a row: on Windows the fixture's "dead" pid can be
        # reused by another process meanwhile, which reads as a live run.
        shutil.rmtree(self.wf_dir(FIXTURE))
        for name, note in cases.items():
            with self.subTest(case=name):
                self.set_decision(sent_back(note=note))
                store.write_active(self.paths(), None)
                code, out, err = run_cli(*self.start("--json"))
                self.assertEqual(code, 0, err)
                self.assertIsNone(RAW.search(out.replace("\n", "")), name)
                payload = json.loads(out)
                self.assertIsNone(payload["send_back"]["note"])
                self.assertTrue(any("the send-back note is not shown" in line for line in payload["notes"]))
                self.assertFalse(any(step.startswith("Sent back") for step in payload["steps"]))
                self.assertNotIn("x" * 300, out)
                self.set_decision(sent_back(note=note))
                store.write_active(self.paths(), None)
                code, out, err = run_cli(*self.start())
                self.assertEqual(code, 0, err)
                self.assertIsNone(RAW.search(out.replace("\n", "")), name)
                self.assertIn("note: the send-back note is not shown", out)

    def test_a_by_that_is_not_human_or_model(self):
        self.set_decision(sent_back(note="ok", by="root"))
        self.assertIsNone(self.payload(*self.start())["send_back"]["by"])

    def test_a_raw_control_character_leaves_the_state_as_it_is(self):
        self.set_decision(sent_back(note="a\x1bb"))
        self.refused(self.start(), 2, "it is left as it is")

    def test_a_send_back_in_the_second_of_the_report(self):
        self.tasks["t1"] = record(sent_back(at=LATER), linked("demo.t1-1", PAST, reported_at=LATER))
        self.save()
        [task] = [t for t in self.payload("project", "show")["tasks"] if t["id"] == "t1"]
        self.assertEqual(task["state"], "running")
        with mock.patch.object(ws, "utcnow", return_value=LATER):
            payload = self.payload(*self.start())
        self.assertEqual((payload["workflow"], payload["n"]), ("demo.t1-2", 2))
        self.make_workflow("demo.t1-2")
        with mock.patch.object(ws, "utcnow", return_value=LATER):
            self.refused(self.report(), 2, "report again after")
        with mock.patch.object(ws, "utcnow", return_value="2021-01-01T00:00:01Z"):
            self.ok(*self.report())


# --------------------------------------------------------------------------- link


class TestLink(_Case):
    def test_a_hand_started_workflow_on_a_ready_task(self):
        self.make_workflow("issue-436")
        payload = self.payload(*self.link("issue-436"))
        self.assertEqual(
            sorted(payload),
            sorted(["project", "task", "workflow", "state", "base_commit", "active", "notes"]),
        )
        self.assertEqual((payload["workflow"], payload["state"]), ("issue-436", "running"))
        self.assertEqual(payload["base_commit"], self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual((self.active() or {})["workflow"], "issue-436")
        [task] = [t for t in self.payload("project", "show")["tasks"] if t["id"] == "t1"]
        self.assertEqual((task["state"], task["workflow"]["exists"]), ("running", True))

    def test_a_dirty_tree_is_allowed(self):
        self.make_workflow("issue-436")
        self.write("app.py", "dirty\n")
        self.ok(*self.link("issue-436"))

    def test_a_draft_stays_a_draft(self):
        self.make_workflow("demo.t2-1")
        payload = self.payload(*self.link("demo.t2-1", "t2"))
        self.assertEqual((payload["state"], payload["active"]), ("draft", None))
        self.assertTrue(any("not confirmed" in note for note in payload["notes"]))
        self.assertIsNone(self.active())

    def test_waiting_on_a_human_exits_8(self):
        self.make_workflow("issue-436")
        for kind, state in (("accepted", "done"), ("rejected", "rejected"), ("held", "on-hold")):
            with self.subTest(state=state):
                self.tasks["t1"] = record({"kind": kind, "at": PAST})
                self.save()
                self.refused(self.link("issue-436"), 8, "is %s:" % state)
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1", reported_at=PAST))
        self.save()
        self.refused(self.link("issue-436"), 8, "is awaiting-acceptance:")

    def test_refusals(self):
        self.refused(self.link("issue-436"), 2, "not in the workspace")
        self.refused(self.link("../x"), 2, "is not a valid workflow id")
        self.make_workflow("demo.t2-1")
        self.refused(self.link("demo.t2-1"), 2, "names task t2")
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1"))
        self.save()
        self.make_workflow("demo.t1-1")
        self.refused(self.link("demo.t1-1"), 2, "already the current workflow")

    def test_a_folder_that_is_a_link(self):
        self.link_dir(self.wf_dir("linked"), os.path.join(self.tmp, "elsewhere"))
        self.refused(self.link("linked"), 2, "reached through a link")

    def test_linked_in_another_project(self):
        self.ok("project", "init", "other")
        self.ok("project", "task", "new", "x", "--project", "other")
        self.save("other", {"x": record(confirmed(), linked("issue-436"))})
        self.make_workflow("issue-436")
        self.refused(
            self.link("issue-436", "t1", "--project", "demo"), 2, "is linked to task x of Project other"
        )
        with open(self.paths().state_path("other"), "w", encoding="utf-8") as handle:
            handle.write("{")
        self.refused(self.link("issue-436", "t1", "--project", "demo"), 2, "cannot be read, so whether")

    def test_another_project_links_it_inside_the_window(self):
        self.ok("project", "init", "other")
        self.ok("project", "task", "new", "x", "--project", "other")
        self.make_workflow("issue-436")
        original = run.linked_elsewhere
        calls: List[int] = []

        def linked_elsewhere(paths: store.Paths, wf_id: str) -> Any:
            found = original(paths, wf_id)
            if not calls:
                calls.append(1)
                self.save("other", {"x": record(confirmed(), linked(wf_id))})
            return found

        state_before = self.state()
        with mock.patch.object(run, "linked_elsewhere", linked_elsewhere):
            code, _, err = run_cli(*self.link("issue-436", "t1", "--project", "demo"))
        self.assertEqual(code, 2)
        self.assertIn("is linked to task x of Project other", err)
        self.assertEqual(self.state(), state_before)
        self.assertIsNone(self.active())

    def test_the_links_lock_not_acquired(self):
        self.make_workflow("issue-436")
        with mock.patch.object(ws.file_lock, "__enter__", lambda lock: lock):
            self.refused(self.link("issue-436"), 2, "another project command holds links.lock")

    def test_an_unmet_dependency_exits_8(self):
        self.ok("project", "task", "new", "t3", "--depends-on", "t2")
        self.tasks["t3"] = record(confirmed())
        self.save()
        self.make_workflow("issue-436")
        before = files_under(self.project)
        self.refused(self.link("issue-436", "t3"), 8, "waits on t2")
        self.assertEqual(files_under(self.project), before)
        self.assertIsNone(self.active())

    def test_another_task_holds_the_record(self):
        self.make_workflow("issue-436")
        store.write_active(self.paths(), {"project": "demo", "task": "t2", "workflow": None})
        self.refused(self.link("issue-436"), 2, "demo/t2")

    def test_a_failed_state_write_puts_the_record_back(self):
        self.make_workflow("issue-436")
        before = files_under(self.project)
        with mock.patch.object(store, "update_state", side_effect=store.ProjectError("boom")):
            code, _, err = run_cli(*self.link("issue-436"))
        self.assertEqual(code, 2)
        self.assertIn("boom", err)
        self.assertEqual(files_under(self.project), before)
        self.assertIsNone(self.active())

    def test_a_failed_state_write_restores_the_earlier_record(self):
        self.make_workflow("issue-436")
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1"))
        self.save()
        store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": "demo.t1-1"})
        held = self.active()
        with mock.patch.object(store, "update_state", side_effect=store.ProjectError("boom")):
            code, _, _ = run_cli(*self.link("issue-436"))
        self.assertEqual(code, 2)
        self.assertEqual(self.active(), held)
        self.assertEqual([e["id"] for e in self.task_record()["workflows"]], ["demo.t1-1"])

    def test_unknown_activity_needs_force(self):
        self.make_workflow("issue-436")
        self.put("unknown", "execution/units.json", "{")
        self.refused(self.link("issue-436"), 2, "whether it runs is not known")
        code, out, err = run_cli(*self.link("issue-436", "t1", "--force", "--json"))
        self.assertEqual(code, 0, err)
        self.assertTrue(any("units.json" in note for note in json.loads(out)["notes"]))
        self.assertEqual((self.active() or {})["workflow"], "issue-436")

    def test_live_runs_are_looked_at_before_the_lock(self):
        self.make_workflow("issue-436")
        order: List[str] = []
        original_lock, original_runs = store.links_lock, run.live_runs

        @contextlib.contextmanager
        def lock(paths: store.Paths) -> Iterator[None]:
            order.append("lock")
            with original_lock(paths):
                yield
            order.append("unlock")

        def live_runs(*args: Any, **kwargs: Any) -> run.LiveRuns:
            order.append("live_runs")
            return original_runs(*args, **kwargs)

        with mock.patch.object(store, "links_lock", lock), mock.patch.object(run, "live_runs", live_runs):
            self.ok(*self.link("issue-436"))
        self.assertEqual(order, ["live_runs", "lock", "unlock"])


# --------------------------------------------------------------------------- report


class TestReport(_Case):
    def started(self) -> str:
        """Start t1, and make its workflow as a run would: a review, an account, a change."""
        wf_id = self.payload(*self.start())["workflow"]
        self.put(
            wf_id,
            "reviews/consolidated.json",
            {"findings": [{"triage": "accepted"}, {"triage": "rejected"}, {"triage": "needs-triage"}]},
        )
        account = {"runs": 1, "measured_runs": 1, "priced_runs": 0, "input_tokens": 7, "cost_usd": 0.0}
        self.put(wf_id, "state.json", {"ledger": {"tokens": {"by_stage": {"implementer": account}}}})
        self.write("app.py", "print('done')\n")
        return wf_id

    def test_a_report(self):
        wf_id = self.started()
        payload = self.payload(*self.report("--summary", "done it", "--pr", URL))
        self.assertEqual(
            sorted(payload), sorted(["project", "task", "workflow", "result", "active_released", "notes"])
        )
        result = payload["result"]
        self.assertEqual(
            list(result),
            [
                "workflow",
                "copied_at",
                "pr_url",
                "summary",
                "summary_author",
                "tree",
                "head",
                "base_commit",
                "changed_files",
                "changed_files_total",
                "tokens",
                "run_time",
                "reviewer_runs",
                "findings",
                "dirty_submodules",
            ],
        )
        self.assertEqual((result["workflow"], result["pr_url"]), (wf_id, URL))
        self.assertEqual((result["summary"], result["summary_author"]), ("done it", "model"))
        self.assertEqual(result["tree"], acceptance.working_tree(self.loaded().root))
        self.assertEqual(result["changed_files"], ["app.py"])
        self.assertEqual(result["findings"], {"accepted": 1, "rejected": 1, "other": 1})
        self.assertEqual((result["tokens"]["input_tokens"], result["tokens"]["priced"]), (7, False))
        self.assertTrue(payload["active_released"])
        self.assertIsNone(self.active())
        rec = self.task_record()
        self.assertEqual(rec["results"], [result])
        self.assertEqual(rec["workflows"][-1]["reported_at"], result["copied_at"])
        [task] = [t for t in self.payload("project", "show")["tasks"] if t["id"] == "t1"]
        self.assertEqual(task["state"], "awaiting-acceptance")
        self.refused(self.report(), 8, "is awaiting-acceptance")

    def test_without_options(self):
        self.started()
        result = self.payload(*self.report())["result"]
        self.assertEqual((result["pr_url"], result["summary"], result["summary_author"]), (None, None, None))

    def test_a_summary_holding_a_credential_is_redacted(self):
        self.started()
        token = "ghp_" + "a" * 36
        result = self.payload(*self.report("--summary", "used " + token))["result"]
        self.assertNotIn(token, result["summary"])

    def test_result_copy_branches(self):
        wf_id = self.started()
        os.remove(os.path.join(self.wf_dir(wf_id), "reviews", "consolidated.json"))
        rec = self.task_record()
        del rec["base_commit"]
        self.tasks["t1"] = rec
        self.save()
        payload = self.payload(*self.report())
        self.assertIsNone(payload["result"]["findings"])
        self.assertIsNone(payload["result"]["changed_files"])
        self.assertTrue(any("not recorded" in note for note in payload["notes"]))

    def test_more_result_copy_branches(self):
        wf_id = self.started()
        self.put(wf_id, "reviews/consolidated.json", "{")
        account = {"runs": 2, "measured_runs": 1, "priced_runs": 0, "input_tokens": 7, "cost_usd": 0.0}
        self.put(wf_id, "state.json", {"ledger": {"tokens": {"by_stage": {"implementer": account}}}})
        rec = self.task_record()
        rec["base_commit"] = "f" * 40
        self.tasks["t1"] = rec
        self.save()
        payload = self.payload(*self.report())
        result = payload["result"]
        self.assertIsNone(result["findings"])
        self.assertTrue(any("findings" in note for note in payload["notes"]))
        self.assertEqual((result["changed_files"], result["changed_files_total"]), (None, None))
        self.assertTrue(any("is not in this repository" in note for note in payload["notes"]))
        self.assertEqual((result["tokens"]["complete"], result["tokens"]["priced"]), (False, False))
        self.assertEqual(self.task_record()["results"], [result])

    def test_option_refusals(self):
        self.started()
        cases = {
            "https://u:p@host/x": "carries user info",
            "ftp://host/x": "is not http or https",
            "https://host/pull/1?token=abc": "has a query",
            "https://host/pull/1#frag": "has a fragment",
            "https://host/ghp_" + "a" * 36: "looks like it holds a credential",
        }
        for url, fragment in cases.items():
            with self.subTest(pr=url):
                self.refused(self.report("--pr", url), 2, fragment)
        for summary, fragment in (
            ("a\nb", "must be one line"),
            ("s" * 2001, "longer than 2000"),
            ("a\x1bb", "control character"),
        ):
            with self.subTest(summary=summary[:10]):
                self.refused(self.report("--summary", summary), 2, fragment)

    def test_the_workflow_must_be_there_to_read(self):
        self.payload(*self.start())
        self.refused(self.report(), 2, "has not started yet")
        self.link_dir(self.wf_dir("demo.t1-1"), os.path.join(self.tmp, "elsewhere"))
        self.refused(self.report(), 2, "reached through a link")

    def test_a_ready_task(self):
        self.refused(self.report(), 2, "start it first")

    def test_activity_in_the_current_workflow(self):
        wf_id = self.started()
        cases = {
            "a job": ("jobs/j.json", live_record(id="j"), "may still be running"),
            "a stage": (
                "state.json",
                {"ledger": {"in_flight": {"a": in_flight_entry("review", os.getpid(), time.time())}}},
                "is in flight",
            ),
            "a unit": ("execution/units.json", {"units": {"u": live_record()}}, "is running"),
        }
        state = os.path.join(self.wf_dir(wf_id), "state.json")
        with open(state, "rb") as handle:
            kept = handle.read()
        for name, (relative, content, fragment) in cases.items():
            with self.subTest(case=name):
                path = self.put(wf_id, relative, content)
                self.refused(self.report(), 2, fragment)
                if relative == "state.json":
                    with open(state, "wb") as handle:
                        handle.write(kept)
                else:
                    os.remove(path)
        self.put(wf_id, "execution/units.json", "{")
        self.refused(self.report(), 2, "whether it runs is not known")
        payload = self.payload(*self.report("--force"))
        self.assertTrue(any("units.json" in note for note in payload["notes"]))

    def test_another_task_holds_the_record(self):
        self.started()
        store.write_active(self.paths(), {"project": "demo", "task": "t2", "workflow": None})
        before = (self.active() or {}).get("taken_at")
        payload = self.payload(*self.report())
        self.assertFalse(payload["active_released"])
        self.assertTrue(any("not held by demo/t1" in note for note in payload["notes"]))
        self.assertEqual(((self.active() or {})["task"], (self.active() or {})["taken_at"]), ("t2", before))

    def test_a_newer_claim_of_the_same_task_is_left_as_it_is(self):
        wf_id = self.started()
        held = self.active() or {}
        update = common.update

        def then_claimed_again(*args: Any, **kwargs: Any) -> Optional[str]:
            failure = update(*args, **kwargs)
            store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": wf_id})
            return failure

        with mock.patch.object(common, "update", side_effect=then_claimed_again):
            payload = self.payload(*self.report())
        self.assertFalse(payload["active_released"])
        self.assertTrue(any("not held by demo/t1" in note for note in payload["notes"]))
        newer = self.active()
        assert newer is not None
        self.assertEqual(newer["task"], "t1")
        self.assertNotEqual(newer.get("claim"), held.get("claim"))

    def test_the_task_changed_between_the_read_and_the_write(self):
        self.started()
        stale = store.read_state(self.paths(), "demo", ["t1", "t2"])
        rec = self.task_record()
        rec["decision_history"] = [{"kind": "confirmed", "at": EARLIER}]
        self.tasks["t1"] = rec
        self.save()
        injected = files_under(self.project)
        with mock.patch.object(store, "read_state", return_value=stale):
            code, _, err = run_cli(*self.report())
        self.assertEqual(code, 2)
        self.assertIn("the task changed while reporting", err)
        self.assertEqual(files_under(self.project), injected)
        self.assertEqual((self.active() or {})["task"], "t1")
        self.assertEqual(self.task_record()["results"], [])

    def test_the_current_workflow_changed(self):
        self.started()
        self.make_workflow("other-wf")
        before = files_under(self.project)
        verdict = run.Verdict(True, 0, "", "other-wf")
        with mock.patch.object(run, "report_readiness", return_value=verdict):
            code, _, err = run_cli(*self.report())
        self.assertEqual(code, 2)
        self.assertIn("the task changed while reporting", err)
        self.assertEqual(files_under(self.project), before)
        self.assertEqual((self.active() or {})["task"], "t1")

    def test_a_failed_state_write_keeps_the_record(self):
        self.started()
        before = files_under(self.project)
        with mock.patch.object(store, "update_state", side_effect=store.ProjectError("boom")):
            code, out, err = run_cli(*self.report())
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("boom", err)
        self.assertEqual(files_under(self.project), before)
        self.assertEqual((self.active() or {})["task"], "t1")
        self.assertEqual(self.task_record()["results"], [])

    def test_the_state_lock_not_acquired(self):
        self.started()
        before = files_under(self.project)
        with mock.patch.object(ws.file_lock, "__enter__", lambda lock: lock):
            code, _, err = run_cli(*self.report())
        self.assertEqual(code, 2)
        self.assertIn("another project command holds", err)
        self.assertEqual(files_under(self.project), before)

    def test_an_unreadable_active_record_still_reports_with_a_warning(self):
        self.started()
        with open(self.paths().active_path(), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        code, out, err = run_cli(*self.report("--json"))
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["active_released"])
        self.assertIn("warning", err)
        self.assertIn("delete", err)
        self.assertIn(".ai/project-active.json", err)
        self.assertEqual(len(self.task_record()["results"]), 1)

    def test_a_release_that_fails(self):
        self.started()
        with mock.patch.object(store, "release_active", side_effect=store.LockBusy("x/project-active.json")):
            code, out, err = run_cli(*self.report("--json"))
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["active_released"])
        self.assertIn("delete", err)
        self.assertIn(".ai/project-active.json", err)
        self.assertIsNotNone(self.active())


# --------------------------------------------------------------------------- parsing


class TestParsing(unittest.TestCase):
    def test_help_parses(self):
        for command in ("start", "link", "report"):
            with self.subTest(command=command):
                with self.assertRaises(SystemExit) as caught:
                    run_cli("project", "task", command, "--help")
                self.assertEqual(caught.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
