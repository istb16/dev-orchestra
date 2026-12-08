"""``project task confirm / accept / reject / send-back / hold / resume`` (#437)."""

from __future__ import annotations

import json
import os
import subprocess
import time
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from helpers import IsolatedCase, has_git, run_cli
from test_cli_project_task import EARLIER, FUTURE, PAST, confirmed, files_under, linked, record
from test_project_run import in_flight_entry

from orchestrator import acceptance
from orchestrator import cli_project_decide as cli_decide
from orchestrator import config as config_mod
from orchestrator import project_decide as decide
from orchestrator import project_state as state_mod
from orchestrator import project_store as store
from orchestrator import workspace as ws

LATER = "2021-01-01T00:00:00Z"
DONE = {"kind": "accepted", "at": PAST}

#: A record of ``t1`` per stored state, built by hand.
STATES = {
    "draft": lambda: record(None),
    "ready": lambda: record(confirmed()),
    "running": lambda: record(confirmed(), linked("demo.t1-1")),
    "awaiting-acceptance": lambda: record(confirmed(), linked("demo.t1-1", reported_at=PAST)),
    "done": lambda: record(DONE),
    "rejected": lambda: record({"kind": "rejected", "at": PAST}),
    "on-hold": lambda: record({"kind": "held", "at": PAST}),
}


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@unittest.skipUnless(has_git(), "git is required")
class _Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "print('hi')\n")
        self.commit_all("first")
        self.cli("project", "init", "demo")
        self.cli("project", "task", "new", "t1")
        self.cli("project", "task", "new", "t2", "--depends-on", "t1")
        self.tasks: Dict[str, Any] = {}
        self.save()

    # -- the repository ------------------------------------------------------

    def loaded(self) -> config_mod.LoadedConfig:
        return config_mod.load(self.project, validate_result=False)

    def paths(self) -> store.Paths:
        return store.locate(self.loaded())

    def save(self, project_id: str = "demo") -> None:
        path = self.paths().state_path(project_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({"format": 0, "project": project_id, "tasks": self.tasks}, handle)

    def state_bytes(self) -> bytes:
        with open(self.paths().state_path("demo"), "rb") as handle:
            return handle.read()

    def task_record(self, task_id: str = "t1") -> Dict[str, Any]:
        read = store.read_state(self.paths(), "demo")
        self.assertEqual(read.problem, "")
        return read.data["tasks"][task_id]

    def active(self) -> Optional[Dict[str, Any]]:
        return store.read_active(self.paths()).record

    def task_hash(self, task_id: str = "t1") -> str:
        with open(self.paths().task_file("demo", task_id), "rb") as handle:
            return state_mod.task_file_hash(handle.read())

    def wf_dir(self, wf_id: str) -> str:
        return os.path.join(self.paths().workspace, "workflows", wf_id)

    def workflows(self) -> Dict[str, Any]:
        """Every file under ``.ai/workflows/`` with its bytes, and every folder's listing."""
        base = os.path.join(self.paths().workspace, "workflows")
        found: Dict[str, Any] = {}
        for directory, dirs, files in os.walk(base):
            relative = os.path.relpath(directory, base).replace(os.sep, "/")
            found[relative + "/"] = sorted(dirs + files)
            for name in files:
                with open(os.path.join(directory, name), "rb") as handle:
                    found["%s/%s" % (relative, name)] = handle.read()
        return found

    # -- running the commands -------------------------------------------------

    def cli(self, *argv: str) -> str:
        """A setup command: exit 0."""
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 0, (argv, out, err))
        return out

    def run_decision(self, *argv: str) -> Tuple[int, str, str]:
        """Run a command; no workflow file is written, whatever it exits with."""
        before = self.workflows()
        code, out, err = run_cli(*argv)
        self.assertEqual(self.workflows(), before, argv)
        return code, out, err

    def decide(self, command: str, task_id: str = "t1", *extra: str) -> Tuple[str, ...]:
        if command in decide.NOTE_REQUIRED and "--note" not in extra:
            extra = (*extra, "--note", "a reason")
        return ("project", "task", command, task_id, *extra)

    def ok(self, *argv: str) -> str:
        code, out, err = self.run_decision(*argv)
        self.assertEqual(code, 0, (argv, out, err))
        return out

    def payload(self, *argv: str) -> Dict[str, Any]:
        return json.loads(self.ok(*argv, "--json"))

    def refused(self, argv: Tuple[str, ...], code: int, fragment: str) -> str:
        """Exit ``code`` with ``fragment`` on stderr, and nothing in the repository changed."""
        before = files_under(self.project)
        found, out, err = self.run_decision(*argv)
        self.assertEqual(found, code, (argv, out, err))
        self.assertIn(fragment, err)
        self.assertEqual(out, "")
        self.assertEqual(files_under(self.project), before)
        return err

    def shown(self, task_id: str = "t1") -> Dict[str, Any]:
        [task] = [t for t in json.loads(self.cli("project", "show", "--json"))["tasks"] if t["id"] == task_id]
        return task

    def reported(self, task_id: str = "t1", accept: bool = True) -> str:
        """Confirm, start and report ``task_id`` for real; with ``accept``, run ``workflow accept`` too."""
        self.tasks[task_id] = record(confirmed())
        self.save()
        wf_id = json.loads(self.cli("project", "task", "start", task_id, "--json"))["workflow"]
        os.makedirs(self.wf_dir(wf_id), exist_ok=True)
        self.cli("project", "task", "report", task_id)
        if accept:
            self.cli("--workflow", wf_id, "workflow", "accept", "--note", "yes, ship it")
        return wf_id


# --------------------------------------------------------------------------- transitions


class TestTransitions(_Case):
    def test_each_allowed_transition(self):
        for state, make in STATES.items():
            for command in decide.allowed_from(state):
                if command == "accept":
                    continue  # TestAccept, with a real report
                with self.subTest(state=state, command=command):
                    self.tasks["t1"] = make()
                    self.save()
                    store.write_active(self.paths(), None)
                    payload = self.payload(*self.decide(command))
                    self.assertEqual(payload["previous_state"], state)
                    self.assertEqual(payload["state"], decide.TO[command])
                    self.assertEqual(self.shown()["state"], decide.TO[command])

    def test_each_refused_transition(self):
        for state, make in STATES.items():
            for command in decide.COMMANDS:
                if command in decide.allowed_from(state):
                    continue
                with self.subTest(state=state, command=command):
                    self.tasks["t1"] = make()
                    self.save()
                    self.refused(self.decide(command), 2, "task t1 is %s" % state)

    def test_hold_running_then_resume_then_start(self):
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1"))
        self.save()
        self.ok(*self.decide("hold"))
        self.ok(*self.decide("resume"))
        self.assertEqual(self.shown()["state"], "ready")
        self.assertEqual(json.loads(self.cli("project", "task", "start", "t1", "--json"))["n"], 2)

    def test_hold_awaiting_acceptance_then_resume(self):
        self.tasks["t1"] = STATES["awaiting-acceptance"]()
        self.save()
        self.ok(*self.decide("hold"))
        self.ok(*self.decide("resume"))
        self.assertEqual(self.shown()["state"], "ready")

    def test_resume_a_rejected_task_reported_earlier(self):
        self.tasks["t1"] = record(
            {"kind": "rejected", "at": PAST}, linked("demo.t1-1", EARLIER, reported_at=EARLIER)
        )
        self.save()
        self.ok(*self.decide("resume"))
        self.assertEqual(self.shown()["state"], "ready")
        self.assertEqual(json.loads(self.cli("project", "task", "start", "t1", "--json"))["n"], 2)

    def test_confirm_replaces_an_ignored_decision(self):
        self.tasks["t1"] = record({"kind": "approved", "at": PAST})
        self.save()
        payload = self.payload(*self.decide("confirm"))
        self.assertEqual(payload["state"], "ready")
        self.assertTrue(any("earlier decision was ignored" in note for note in payload["notes"]))

    def test_the_text(self):
        out = self.ok(*self.decide("confirm"))
        self.assertIn("Recorded confirmed for task t1 (Project demo): draft -> ready.", out)
        self.assertIn("Start it: dev-orchestra project task start t1 --project demo", out)
        self.assertIn("Dependents:\n  t2  draft", out)


# --------------------------------------------------------------------------- accept


class TestAccept(_Case):
    def test_an_accept(self):
        wf_id = self.reported()
        tree = self.task_record()["results"][-1]["tree"]
        payload = self.payload(*self.decide("accept"))
        self.assertEqual((payload["previous_state"], payload["state"]), ("awaiting-acceptance", "done"))
        entry = payload["decision"]
        self.assertEqual(
            entry,
            {
                "kind": "accepted",
                "at": entry["at"],
                "by": "human",
                "note": None,
                "tree": tree,
                "workflow": wf_id,
            },
        )
        self.assertNotIn("task_hash", entry)
        self.assertEqual(self.task_record()["decision"], entry)
        self.assertEqual(self.task_record()["decision_history"][-1], entry)
        self.assertEqual(payload["notes"], [])
        self.assertEqual(payload["dependents"], [{"task": "t2", "shown": "draft", "startable": False}])
        self.assertIn("workflow check-accepted", payload["steps"][-1])

    def test_without_workflow_accept_exits_8(self):
        self.reported(accept=False)
        self.refused(self.decide("accept"), 8, "workflow accept --note")

    def test_the_acceptance_is_of_another_tree(self):
        wf_id = self.reported(accept=False)
        self.write("app.py", "other\n")
        self.cli("--workflow", wf_id, "workflow", "accept", "--note", "yes")
        self.write("app.py", "print('hi')\n")
        self.refused(self.decide("accept"), 2, "not of the tree reported")

    def test_the_working_tree_changed_after_the_report(self):
        self.reported()
        self.write("app.py", "changed\n")
        self.refused(self.decide("accept"), 2, "differs from the tree reported in: app.py")

    def test_a_definition_edited_after_the_report(self):
        self.write(".dev-orchestra.yaml", "version: 1\nprojects:\n  dir: defs\n")
        self.cli("project", "init", "other")
        self.cli("project", "task", "new", "x", "--project", "other")
        self.commit_all("defs")
        self.tasks = {"x": record(confirmed())}
        self.save("other")
        wf_id = json.loads(self.cli("project", "task", "start", "x", "--project", "other", "--json"))[
            "workflow"
        ]
        os.makedirs(self.wf_dir(wf_id))
        self.cli("project", "task", "report", "x", "--project", "other")
        self.cli("--workflow", wf_id, "workflow", "accept", "--note", "yes")
        self.cli("project", "task", "new", "y", "--project", "other")
        err = self.refused(
            ("project", "task", "accept", "x", "--project", "other"),
            2,
            "Project definition files edited after the report: defs/other/tasks/y.md",
        )
        self.assertNotIn("differs from the tree reported in", err)

    def make_submodule(self) -> None:
        origin = os.path.join(self.tmp, "sub-origin")
        os.makedirs(origin)
        for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t")):
            subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True)
        with open(os.path.join(origin, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        for args in (("add", "-A"), ("commit", "-q", "-m", "lib")):
            subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True)
        done = subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", origin, "vendor"],
            cwd=self.project,
            capture_output=True,
        )
        if done.returncode != 0:
            self.skipTest("git submodule add unavailable")
        self.commit_all("add submodule")

    def test_dirty_submodules(self):
        self.make_submodule()
        self.reported()
        self.write("vendor/lib.py", "x = 2\n")
        before = self.state_bytes()
        # Not ``refused``: ``git status`` may refresh the index's stat data, which is git's own.
        code, out, err = self.run_decision(*self.decide("accept"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("uncommitted changes inside submodule(s): vendor; commit them first", err)
        self.assertEqual(self.state_bytes(), before)

    def test_submodules_git_cannot_check(self):
        self.reported()
        with mock.patch.object(acceptance, "dirty_submodules", return_value=None):
            self.refused(
                self.decide("accept"), 2, "not accepting task t1: git could not check the submodules"
            )

    def test_the_working_tree_changes_inside_the_lock(self):
        self.reported()
        state_path = self.paths().state_path("demo")
        calls: List[bool] = []

        def in_lock(root: str) -> str:
            calls.append(os.path.exists(state_path + ".lock"))
            return "e" * 40

        before = self.state_bytes()
        with mock.patch.object(decide, "_tree_in_lock", in_lock):
            code, out, err = self.run_decision(*self.decide("accept"))
        self.assertEqual((code, out), (2, ""))
        self.assertTrue(err.startswith("changed while accepting:"), err)
        self.assertNotIn("not accepting task", err)
        self.assertEqual(calls, [True])
        self.assertEqual(self.state_bytes(), before)

    def test_the_acceptance_is_removed_inside_the_lock(self):
        self.reported()
        original = decide.read_acceptance
        calls: List[int] = []

        def read(paths: store.Paths, wf_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
            calls.append(1)
            if len(calls) == 1:
                return original(paths, wf_id)
            return None, ""

        before = self.state_bytes()
        with mock.patch.object(decide, "read_acceptance", read):
            code, _, err = self.run_decision(*self.decide("accept"))
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("changed while accepting:"), err)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.state_bytes(), before)

    def test_a_task_file_edited_after_the_confirmation(self):
        self.tasks["t1"] = record(None)
        self.save()
        self.ok(*self.decide("confirm"))
        wf_id = json.loads(self.cli("project", "task", "start", "t1", "--json"))["workflow"]
        os.makedirs(self.wf_dir(wf_id))
        self.cli("project", "task", "report", "t1")
        self.cli("--workflow", wf_id, "workflow", "accept", "--note", "yes")
        with open(self.paths().task_file("demo", "t1"), "a", encoding="utf-8", newline="\n") as handle:
            handle.write("more\n")
        payload = self.payload(*self.decide("accept"))
        self.assertTrue(any("changed since task t1 was confirmed" in note for note in payload["notes"]))
        self.assertIn("tree", payload["decision"])
        self.assertNotIn("task_hash", payload["decision"])

    def test_model_and_no_note_are_noted(self):
        wf_id = self.reported(accept=False)
        self.cli("--workflow", wf_id, "workflow", "accept")
        os.environ["CLAUDE_CODE_SESSION_ID"] = "session"
        payload = self.payload(*self.decide("accept"))
        self.assertEqual(payload["decision"]["by"], "model")
        self.assertTrue(any("by: model" in note for note in payload["notes"]))
        self.assertTrue(any("has no note" in note for note in payload["notes"]))

    def test_a_note_is_not_taken(self):
        self.reported()
        with self.assertRaises(SystemExit) as caught:
            run_cli(*self.decide("accept", "t1", "--note", "x"))
        self.assertEqual(caught.exception.code, 2)


# --------------------------------------------------------------------------- unattended and who


class TestUnattended(_Case):
    def test_every_decision_waits_on_a_human(self):
        for variable, value in (("DEV_ORCHESTRA_UNATTENDED", "1"), ("CI", "true")):
            os.environ[variable] = value
            try:
                self.tasks["t1"] = STATES["awaiting-acceptance"]()
                self.save()
                for command in decide.COMMANDS:
                    with self.subTest(variable=variable, command=command):
                        self.refused(self.decide(command), 8, "the task stays waiting on a human")
                self.tasks["t1"] = record(DONE)
                self.save()
                self.refused(self.decide("confirm"), 8, "waiting on a human")
                self.refused(("project", "task", "reject", "t1"), 2, "a note is required")
                self.refused(self.decide("hold", "nope"), 2, "no task nope")
            finally:
                del os.environ[variable]

    def test_the_override_and_the_false_values(self):
        cases = (
            {"CI": "true", "DEV_ORCHESTRA_UNATTENDED": "0"},
            {"CI": "", "DEV_ORCHESTRA_UNATTENDED": ""},
            {"CI": "false", "DEV_ORCHESTRA_UNATTENDED": ""},
        )
        for env in cases:
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.tasks["t1"] = record(None)
                self.save()
                self.assertEqual(self.payload(*self.decide("confirm"))["state"], "ready")

    def test_by(self):
        self.assertEqual(self.payload(*self.decide("confirm"))["decision"]["by"], "human")
        os.environ["DEV_ORCHESTRA_SESSION"] = "abc"
        payload = self.payload(*self.decide("hold"))
        self.assertEqual(payload["decision"]["by"], "model")
        self.assertTrue(any("by: model" in note for note in payload["notes"]))


# --------------------------------------------------------------------------- the history


class TestHistory(_Case):
    def test_entries_accumulate(self):
        digest = self.task_hash()
        kinds = []
        for command in ("confirm", "hold", "resume", "reject"):
            payload = self.payload(*self.decide(command))
            entry = payload["decision"]
            kinds.append(entry["kind"])
            self.assertEqual(list(entry), ["kind", "at", "by", "note", "task_hash", "workflow"])
            self.assertEqual((entry["task_hash"], entry["workflow"]), (digest, None))
            self.assertEqual(entry["note"], "a reason" if command in decide.NOTE_REQUIRED else None)
            self.assertEqual(decide.history_problem(entry), "")
            rec = self.task_record()
            self.assertEqual(rec["decision"], entry)
            self.assertEqual([e["kind"] for e in rec["decision_history"]], kinds)
        self.assertEqual(kinds, ["confirmed", "held", "resumed", "rejected"])

    def test_an_optional_note(self):
        entry = self.payload(*self.decide("confirm", "t1", "--note", "looks right"))["decision"]
        self.assertEqual(entry["note"], "looks right")

    def test_a_send_back_without_a_reported_tree(self):
        rec = STATES["awaiting-acceptance"]()
        rec["results"] = [{"workflow": "demo.t1-1", "copied_at": PAST}]
        self.tasks["t1"] = rec
        self.save()
        payload = self.payload(*self.decide("send-back"))
        self.assertIsNone(payload["decision"]["tree"])
        self.assertEqual(payload["decision"]["workflow"], "demo.t1-1")
        self.assertTrue(any("holds no valid tree" in note for note in payload["notes"]))
        self.assertEqual(json.loads(self.cli("project", "task", "start", "t1", "--json"))["n"], 2)

    def test_a_send_back_records_the_reported_tree(self):
        wf_id = self.reported(accept=False)
        tree = self.task_record()["results"][-1]["tree"]
        # One second past the report, which is never before the start: a send-back
        # must come after the start and not before the report, however slow the run.
        reported = datetime.strptime(self.task_record()["workflows"][-1]["reported_at"], "%Y-%m-%dT%H:%M:%SZ")
        later = (reported + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(ws, "utcnow", return_value=later):
            entry = self.payload(*self.decide("send-back"))["decision"]
        self.assertEqual((entry["tree"], entry["workflow"]), (tree, wf_id))


class TestNotes(_Case):
    def test_lengths(self):
        self.tasks["t1"] = record(confirmed())
        self.save()
        self.refused(self.decide("hold", "t1", "--note", "x" * 2001), 2, "longer than 2000")
        secret = "sk-" + "a" * 40
        self.refused(
            self.decide("hold", "t1", "--note", secret + "x" * (2001 - len(secret))), 2, "longer than 2000"
        )
        self.refused(self.decide("hold", "t1", "--note", "a\nb"), 2, "one line")
        self.ok(*self.decide("hold", "t1", "--note", "x" * 2000))

    def test_a_blank_note_is_no_note(self):
        for command in decide.NOTE_REQUIRED:
            with self.subTest(command=command):
                self.refused(("project", "task", command, "t1", "--note", "   "), 2, "a note is required")

    def test_a_blank_optional_note_is_stored_as_none(self):
        self.tasks["t1"] = record(None)
        self.save()
        self.assertIsNone(self.payload(*self.decide("confirm", "t1", "--note", "  "))["decision"]["note"])
        self.assertIsNone(self.task_record()["decision"]["note"])
        self.refused(self.decide("send-back", "t1", "--note", "\t"), 2, "a note is required")

    def test_a_credential_is_redacted(self):
        secret = "sk-" + "a" * 40
        entry = self.payload(*self.decide("reject", "t1", "--note", "leaked " + secret))["decision"]
        self.assertIn("[redacted]", entry["note"])
        self.assertNotIn(secret, json.dumps(self.task_record()))


# --------------------------------------------------------------------------- the active record


class TestActiveRecord(_Case):
    def test_released_by_reject_and_hold(self):
        for command in ("reject", "hold"):
            with self.subTest(command=command):
                self.tasks["t1"] = record(confirmed(), linked("demo.t1-1"))
                if command == "reject":
                    self.tasks["t1"] = record(confirmed())
                self.save()
                store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": None})
                payload = self.payload(*self.decide(command))
                self.assertTrue(payload["active_released"])
                self.assertIsNone(self.active())

    def test_released_by_accept(self):
        self.reported()
        store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": None})
        self.assertTrue(self.payload(*self.decide("accept"))["active_released"])
        self.assertIsNone(self.active())

    def test_another_tasks_record_is_left_alone(self):
        self.tasks["t1"] = record(confirmed())
        self.save()
        store.write_active(self.paths(), {"project": "demo", "task": "t2", "workflow": None})
        held = self.active()
        self.assertFalse(self.payload(*self.decide("hold"))["active_released"])
        self.assertEqual(self.active(), held)

    def test_an_unreadable_active_file_is_reported(self):
        self.tasks["t1"] = record(confirmed())
        self.save()
        path = self.paths().active_path()
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        code, out, err = self.run_decision(*self.decide("hold", "t1", "--json"))
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertFalse(payload["active_released"])
        self.assertIn("warning: the decision is recorded", err)
        self.assertTrue(any("could not be released" in note for note in payload["notes"]))
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")

    def test_a_send_back_takes_nothing(self):
        self.tasks["t1"] = STATES["awaiting-acceptance"]()
        self.save()
        payload = self.payload(*self.decide("send-back"))
        self.assertFalse(payload["active_released"])
        self.assertIsNone(self.active())

    def test_a_release_that_fails(self):
        for command in ("accept", "reject", "hold"):
            with self.subTest(command=command):
                if command == "accept":
                    self.reported()
                else:
                    self.tasks["t1"] = record(confirmed())
                    self.save()
                store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": None})
                with mock.patch.object(
                    store, "release_active", side_effect=store.LockBusy("x/project-active.json")
                ):
                    code, out, err = self.run_decision(*self.decide(command, "t1", "--json"))
                self.assertEqual(code, 0, err)
                payload = json.loads(out)
                self.assertFalse(payload["active_released"])
                self.assertIn("warning: the decision is recorded", err)
                self.assertIn(".ai/project-active.json", err)
                self.assertTrue(any("could not be released" in note for note in payload["notes"]))
                self.assertEqual(self.task_record()["decision"], payload["decision"])
                self.assertIsNotNone(self.active())
                store.write_active(self.paths(), None)


# --------------------------------------------------------------------------- the clock


class TestClock(_Case):
    def test_a_decision_or_a_report_in_the_future(self):
        self.tasks["t1"] = record(confirmed(FUTURE))
        self.save()
        self.refused(self.decide("hold"), 2, "check the clock")
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1", reported_at=FUTURE))
        self.save()
        self.refused(self.decide("send-back"), 2, "check the clock")

    def test_equal_times_go(self):
        self.tasks["t1"] = record(confirmed(LATER))
        self.save()
        with mock.patch.object(ws, "utcnow", return_value=LATER):
            self.ok(*self.decide("hold"))
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1", reported_at=LATER))
        self.save()
        with mock.patch.object(ws, "utcnow", return_value=LATER):
            self.assertEqual(self.payload(*self.decide("send-back"))["state"], "running")

    def test_a_link_in_the_same_second(self):
        cases = {
            "confirm": record(None, linked("demo.t1-1", LATER)),
            "resume": record({"kind": "held", "at": PAST}, linked("demo.t1-1", LATER)),
        }
        for command, rec in cases.items():
            with self.subTest(command=command):
                self.tasks["t1"] = rec
                self.save()
                with mock.patch.object(ws, "utcnow", return_value=LATER):
                    self.refused(self.decide(command), 2, "run the command again in a second")


# --------------------------------------------------------------------------- the size cap


class TestCap(_Case):
    HEADROOM = 1500

    def padded(self) -> None:
        data = {
            "format": 0,
            "project": "demo",
            "tasks": {"t1": record(confirmed()), "t2": record(None)},
            "updated_at": PAST,
        }
        data["tasks"]["t2"]["decision_history"] = [{"pad": ""}]
        base = len(store._dump(data).encode("utf-8"))
        data["tasks"]["t2"]["decision_history"] = [{"pad": "x" * (store.STATE_CAP - self.HEADROOM - base)}]
        text = store._dump(data)
        self.assertEqual(len(text.encode("utf-8")), store.STATE_CAP - self.HEADROOM)
        with open(self.paths().state_path("demo"), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def test_a_short_note_fits(self):
        self.padded()
        self.ok(*self.decide("hold", "t1", "--note", "short"))

    def test_a_long_note_does_not(self):
        self.padded()
        self.refused(self.decide("hold", "t1", "--note", "x" * 2000), 2, "larger than")


# --------------------------------------------------------------------------- dependents and other tasks


class TestDependents(_Case):
    def test_after_an_accept(self):
        self.cli("project", "task", "new", "t3", "--depends-on", "t1", "--depends-on", "t4")
        self.cli("project", "task", "new", "t4")
        self.tasks.update({"t2": record(confirmed()), "t3": record(confirmed())})
        self.reported()
        dependents = self.payload(*self.decide("accept"))["dependents"]
        self.assertEqual(
            dependents,
            [
                {"task": "t2", "shown": "ready", "startable": True},
                {"task": "t3", "shown": "blocked", "startable": False},
            ],
        )
        show = json.loads(self.cli("project", "show", "--json"))
        self.assertEqual([entry["task"] for entry in show["next"]], ["t2"])

    def test_a_dependent_held_back_by_a_live_run(self):
        self.tasks["t2"] = record({"kind": "resumed", "at": PAST}, linked("demo.t2-1", EARLIER))
        self.reported()
        state = {"ledger": {"in_flight": {"a": in_flight_entry("review", os.getpid(), time.time())}}}
        os.makedirs(self.wf_dir("demo.t2-1"))
        with open(os.path.join(self.wf_dir("demo.t2-1"), "state.json"), "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        dependents = self.payload(*self.decide("accept"))["dependents"]
        self.assertEqual(dependents, [{"task": "t2", "shown": "ready", "startable": False}])
        show = json.loads(self.cli("project", "show", "--json"))
        self.assertNotIn("t2", [entry["task"] for entry in show["next"]])

    def test_after_a_reject_and_a_hold(self):
        self.tasks.update({"t1": record(confirmed()), "t2": record(confirmed())})
        self.save()
        other = json.dumps(self.task_record("t2"), sort_keys=True)
        payload = self.payload(*self.decide("reject"))
        self.assertEqual(payload["dependents"], [{"task": "t2", "shown": "blocked", "startable": False}])
        self.assertEqual(self.shown("t2")["shown"], "blocked")
        self.assertEqual(json.dumps(self.task_record("t2"), sort_keys=True), other)
        self.ok(*self.decide("resume"))
        payload = self.payload(*self.decide("hold"))
        self.assertEqual([entry["task"] for entry in payload["dependents"]], ["t2"])


class TestLocking(_Case):
    def test_the_task_changed_after_it_was_read(self):
        self.tasks["t1"] = record(confirmed())
        self.save()

        def other_decision(*args: Any) -> None:
            self.tasks["t1"] = record({"kind": "held", "at": PAST})
            self.save()
            return None

        with mock.patch.object(decide, "clock_verdict", side_effect=other_decision):
            code, out, err = self.run_decision(*self.decide("hold"))
        self.assertEqual(code, 2, err)
        self.assertIn("the task changed while deciding", err)
        self.assertEqual(out, "")
        self.assertEqual(self.task_record(), record({"kind": "held", "at": PAST}))

    def test_a_newer_claim_is_not_released(self):
        self.tasks["t1"] = record(confirmed())
        self.save()
        store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": None, "claim": "old"})

        def newer_claim(*args: Any) -> None:
            store.write_active(
                self.paths(), {"project": "demo", "task": "t1", "workflow": None, "claim": "new"}
            )
            return None

        real = decide.to_state_problem

        def swap(*args: Any) -> str:
            newer_claim()
            return real(*args)

        with mock.patch.object(decide, "to_state_problem", side_effect=swap):
            payload = self.payload(*self.decide("hold"))
        self.assertFalse(payload["active_released"])
        self.assertEqual((self.active() or {}).get("claim"), "new")

    def test_a_send_back_in_the_second_the_workflow_started(self):
        self.tasks["t1"] = record(confirmed(), linked("demo.t1-1", PAST, reported_at=PAST))
        self.save()
        before = self.task_record()
        with mock.patch.object(ws, "utcnow", return_value=PAST):
            self.refused(self.decide("send-back"), 2, "was started in this same second as the send-back")
        self.assertEqual(self.task_record(), before)

    def test_the_task_file_cannot_be_read(self):
        self.tasks["t1"] = record(None)
        self.save()
        real = cli_decide._load

        def without_raw(args: Any) -> Any:
            found = real(args)
            assert found is not None
            found.project.raw.pop("tasks/t1.md", None)
            return found

        with mock.patch.object(cli_decide, "_load", side_effect=without_raw):
            self.refused(self.decide("confirm"), 2, "the task file cannot be read")

    def test_an_entry_that_cannot_be_recorded(self):
        self.tasks["t1"] = record(None)
        self.save()
        with mock.patch.object(decide, "history_problem", return_value="bad entry"):
            self.refused(self.decide("confirm"), 2, "the decision cannot be recorded: bad entry")

    def test_the_text_of_a_release_and_a_startable_dependent(self):
        self.reported()
        self.tasks["t1"] = self.task_record()
        self.tasks["t2"] = record(confirmed())
        self.save()
        store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": None})
        out = self.ok(*self.decide("accept"))
        self.assertIn("The active record is released.", out)
        self.assertIn("  t2  ready  (can start)", out)

    def test_the_text_of_a_failed_release(self):
        self.tasks["t1"] = record(confirmed())
        self.save()
        store.write_active(self.paths(), {"project": "demo", "task": "t1", "workflow": None})
        with mock.patch.object(store, "release_active", side_effect=store.LockBusy("x/project-active.json")):
            code, out, err = self.run_decision(*self.decide("hold"))
        self.assertEqual(code, 0, err)
        self.assertIn("warning: the decision is recorded", err)
        self.assertIn("note: the decision is recorded", out)

    def test_a_busy_lock(self):
        with mock.patch.object(ws.file_lock, "__enter__", lambda lock: lock):
            self.refused(self.decide("confirm"), 2, "another project command holds")


# --------------------------------------------------------------------------- end to end


class TestEndToEnd(_Case):
    def test_confirm_to_accept(self):
        moment = [datetime.now(timezone.utc).replace(microsecond=0)]

        def now() -> str:
            return stamp(moment[0])

        def tick() -> None:
            moment[0] += timedelta(seconds=1)

        with mock.patch.object(ws, "utcnow", now):
            self.ok(*self.decide("confirm"))
            tick()
            self.ok(*self.decide("confirm", "t2"))
            tick()
            first = json.loads(self.cli("project", "task", "start", "t1", "--json"))["workflow"]
            os.makedirs(self.wf_dir(first))
            tick()
            self.cli("project", "task", "report", "t1")
            tick()
            self.ok(*self.decide("send-back", "t1", "--note", "add the tests"))
            tick()
            started = json.loads(self.cli("project", "task", "start", "t1", "--json"))
            self.assertEqual(started["n"], 2)
            self.assertEqual(started["send_back"]["note"], "add the tests")
            self.assertTrue(started["steps"][0].startswith("Sent back at"))
            os.makedirs(self.wf_dir(started["workflow"]))
            tick()
            self.cli("project", "task", "report", "t1")
            tick()
            self.cli("--workflow", started["workflow"], "workflow", "accept", "--note", "yes")
            tick()
            payload = self.payload(*self.decide("accept"))
        self.assertEqual(payload["state"], "done")
        self.assertEqual(payload["decision"]["workflow"], started["workflow"])
        self.assertEqual(payload["dependents"], [{"task": "t2", "shown": "ready", "startable": True}])
        kinds = [entry["kind"] for entry in self.task_record()["decision_history"]]
        self.assertEqual(kinds, ["confirmed", "sent-back", "accepted"])


class TestParsing(unittest.TestCase):
    def test_help_parses(self):
        for command in decide.COMMANDS:
            with self.subTest(command=command):
                with self.assertRaises(SystemExit) as caught:
                    run_cli("project", "task", command, "--help")
                self.assertEqual(caught.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
