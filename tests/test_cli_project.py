"""``project init / list / show`` and ``project task new`` (#435)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from typing import Any, Dict, Iterable, List, Optional, Tuple
from unittest import mock

from helpers import IsolatedCase, has_git, make_dir_link, remove_link, run_cli
from test_project_metrics import account, copy_tokens
from test_project_workflows import dead_pid, in_flight_entry, snapshot

from orchestrator import activity, atomic_file, cli_project, project_guide
from orchestrator import config as config_mod
from orchestrator import ledger as ledger_mod
from orchestrator import project_metrics as pm
from orchestrator import project_state as state_mod
from orchestrator import project_store as store
from orchestrator import workflow as workflow_mod
from orchestrator import workspace as ws

T1 = "2026-12-01T00:00:00Z"
T2 = "2026-12-02T00:00:00Z"
T3 = "2026-12-03T00:00:00Z"

#: Control characters other than the line ends the output itself writes.
RAW_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def entry(project_id: str, task_id: str, n: int = 1, started: str = T2, **extra: Any) -> Dict[str, Any]:
    return dict(
        {"id": "%s.%s-%d" % (project_id, task_id, n), "started_at": started, "current": True}, **extra
    )


def task_state(decision: Optional[Dict[str, Any]] = None, *workflows: Dict[str, Any]) -> Dict[str, Any]:
    return {"workflows": list(workflows), "decision": decision, "decision_history": [], "results": []}


class _Case(IsolatedCase):
    def paths(self) -> store.Paths:
        return store.locate(config_mod.load(self.project, validate_result=False))

    def root(self) -> str:
        return config_mod.load(self.project, validate_result=False).root

    def ok(self, *argv: str) -> str:
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 0, err)
        return out

    def payload(self, *argv: str) -> Any:
        return json.loads(self.ok(*argv, "--json"))

    def refused(self, *argv: str, where: Optional[str] = None) -> str:
        """Exit 2, with nothing under ``where`` (the repository) changed."""
        before = snapshot(where or self.project)[0]
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 2, (argv, out, err))
        self.assertEqual(out, "")
        self.assertEqual(snapshot(where or self.project)[0], before, argv)
        return err

    def init(self, project_id: str = "demo", *extra: str) -> None:
        self.ok("project", "init", project_id, *extra)

    def new(self, task_id: str, *extra: str) -> None:
        self.ok("project", "task", "new", task_id, *extra)

    def write_state(self, project_id: str, tasks: Dict[str, Any], raw: Optional[str] = None) -> str:
        path = self.paths().state_path(project_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        text = raw if raw is not None else json.dumps({"format": 0, "project": project_id, "tasks": tasks})
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def write_task_file(self, project_id: str, name: str, text: str) -> str:
        path = os.path.join(self.paths().tasks_dir(project_id), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def make_workflow(self, wf_id: str, in_flight: Optional[Dict[str, Any]] = None) -> str:
        directory = os.path.join(self.paths().workspace, "workflows", wf_id)
        os.makedirs(directory, exist_ok=True)
        state: Dict[str, Any] = {"version": 1, "runs": []}
        if in_flight is not None:
            state["ledger"] = {"epoch": "e", "last_activity_monotonic": 0, "in_flight": in_flight}
        with open(os.path.join(directory, "state.json"), "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        return directory

    def project_config(self, text: str) -> None:
        self.write(".dev-orchestra.yaml", "version: 1\n" + text)

    def global_config(self, text: str) -> None:
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 1\n" + text)


class TestInit(_Case):
    def test_round_trip(self):
        self.init("demo", "--title", "The demo")
        self.new("a")
        self.new("t1", "--title", "First", "--depends-on", "a")
        project = store.load_project(self.paths(), "demo")
        self.assertEqual(project.status, "ok")
        self.assertEqual(project.title, "The demo")
        self.assertIn("## Goal", project.body)
        self.assertIn("## Roadmap", project.body)
        task = project.tasks["t1"]
        self.assertEqual((task.title, task.depends_on), ("First", ("a",)))
        self.assertIn("## What and why", task.body)
        self.assertIn("## Done when", task.body)
        self.assertEqual(project.tasks["a"].title, "a")

    def test_refusals(self):
        self.init("demo")
        self.assertIn("already exists", self.refused("project", "init", "demo"))
        os.makedirs(os.path.join(self.paths().local_root(), "local"))
        self.assertIn("already exists", self.refused("project", "init", "local"))
        self.assertIn("invalid project id", self.refused("project", "init", "Bad"))

    def test_the_default_title_is_the_id(self):
        self.init("demo")
        self.assertEqual(store.load_project(self.paths(), "demo").title, "demo")

    def test_a_write_that_loses_a_race_or_is_refused_changes_nothing(self):
        for name, error, text in (
            ("raced", atomic_file.Raced("x"), "appeared while it was being written"),
            ("refused", store.ProjectError("reached through a link: x"), "reached through a link"),
        ):
            with self.subTest(case=name):
                with mock.patch.object(store, "write_project", side_effect=error):
                    self.assertIn(text, self.refused("project", "init", "demo"))

    def test_a_config_validate_refuses_writes_nothing(self):
        self.init("demo")
        self.new("a", "--project", "demo")
        for text in ("projects:\n  dir: 5\n", 'workspace:\n  dir: ""\n'):
            with self.subTest(config=text):
                self.project_config(text)
                self.refused("project", "init", "other")
                self.refused("project", "task", "new", "b", "--project", "demo")
                self.assertEqual(
                    [entry["id"] for entry in self.payload("project", "list")["projects"]], ["demo"]
                )
                self.assertEqual(len(self.payload("project", "show")["tasks"]), 1)

    def test_the_notice(self):
        code, out, err = run_cli("project", "init", "demo", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["definitions_in_workspace"])
        self.assertEqual(len(err.splitlines()), 1)
        self.assertEqual(
            err.strip(),
            "note: the definition is in .ai/projects/demo/; deleting the workspace (.ai) deletes it. "
            "Set projects.dir to keep definitions elsewhere (config set projects.dir <dir>).",
        )
        code, out, err = run_cli("project", "init", "plain")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(err.splitlines()), 1)

    def test_no_notice_with_projects_dir(self):
        self.project_config("projects:\n  dir: defs\n")
        code, out, err = run_cli("project", "init", "demo", "--json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["project_file"], "defs/demo/project.md")
        self.assertFalse(payload["definitions_in_workspace"])


class TestTaskNew(_Case):
    def setUp(self):
        super().setUp()
        self.init("demo")

    def test_refusals(self):
        self.new("t")
        bad = self.write_task_file("demo", "u.md", "no front matter\n")
        with open(bad, "rb") as handle:
            bad_bytes = handle.read()
        self.assertIn("no Project nope", self.refused("project", "task", "new", "x", "--project", "nope"))
        self.assertIn("already exists", self.refused("project", "task", "new", "t"))
        self.assertIn("already exists", self.refused("project", "task", "new", "u"))
        with open(bad, "rb") as handle:
            self.assertEqual(handle.read(), bad_bytes)
        self.assertIn("itself", self.refused("project", "task", "new", "s", "--depends-on", "s"))
        self.assertIn("invalid task id", self.refused("project", "task", "new", "Bad"))
        self.assertIn("invalid task id", self.refused("project", "task", "new", "x", "--depends-on", "B"))
        with mock.patch.object(store, "write_task", side_effect=atomic_file.Raced("x")):
            self.assertIn("appeared", self.refused("project", "task", "new", "r"))

    def test_a_dependency_too_long_with_the_project_id_is_refused(self):
        dependency = "d" * (store.PAIR_MAX - len("demo") + 1)
        self.assertEqual(store.task_id_problem(dependency), "")
        err = self.refused("project", "task", "new", "t", "--depends-on", dependency)
        self.assertIn("--depends-on: ", err)
        self.assertIn("longer than %d characters together" % store.PAIR_MAX, err)

    def test_a_project_holding_the_most_tasks_takes_no_more(self):
        with mock.patch.object(store, "MAX_TASKS", 2):
            self.new("a")
            self.new("b")
            err = self.refused("project", "task", "new", "c")
        self.assertIn("Project demo already has 2 tasks, the most it can hold; nothing was written", err)
        self.assertFalse(os.path.lexists(self.paths().task_file("demo", "c")))

    def test_an_unreadable_task_counts_toward_the_most(self):
        self.new("a")
        self.write_task_file("demo", "u.md", "no front matter\n")
        with mock.patch.object(store, "MAX_TASKS", 2):
            err = self.refused("project", "task", "new", "c")
        self.assertIn("Project demo already has 2 tasks, the most it can hold; nothing was written", err)
        self.assertFalse(os.path.lexists(self.paths().task_file("demo", "c")))

    def test_a_project_one_below_the_most_takes_one_more(self):
        self.new("a")
        self.write_task_file("demo", "u.md", "no front matter\n")
        with mock.patch.object(store, "MAX_TASKS", 3):
            self.new("c")
        self.assertTrue(os.path.lexists(self.paths().task_file("demo", "c")))

    def test_a_project_that_cannot_take_a_task(self):
        paths = self.paths()
        project_file = paths.project_file("demo")
        with open(project_file, "w", encoding="utf-8") as handle:
            handle.write("---\nformat: 1\nid: demo\n---\n")
        self.assertIn("unsupported format", self.refused("project", "task", "new", "x"))
        os.remove(project_file)
        os.makedirs(project_file)
        self.assertIn("unreadable", self.refused("project", "task", "new", "x"))

    def test_a_project_file_that_does_not_parse_takes_no_task(self):
        project_file = self.paths().project_file("demo")
        for text in ("no front matter\n", "---\nformat: 0\nid: other\ntitle: T\n---\n"):
            with self.subTest(text=text):
                with open(project_file, "w", encoding="utf-8") as handle:
                    handle.write(text)
                self.assertIn("unreadable", self.refused("project", "task", "new", "x"))

    def test_an_omitted_task_already_exists(self):
        project = store.load_project(self.paths(), "demo")
        omitted = project._replace(omitted=frozenset({"om"}))
        with mock.patch.object(store, "load_project", return_value=omitted):
            self.assertIn("already exists", self.refused("project", "task", "new", "om"))

    def test_dependencies(self):
        payload = self.payload(
            "project", "task", "new", "t", "--depends-on", "a", "--depends-on", "b", "--depends-on", "a"
        )
        self.assertEqual(payload["depends_on"], ["a", "b"])
        self.assertEqual(payload["task_file"], ".ai/projects/demo/tasks/t.md")
        self.assertEqual(store.load_project(self.paths(), "demo").tasks["t"].depends_on, ("a", "b"))
        self.new("--depends-on", "t", "t1")
        self.assertEqual(store.load_project(self.paths(), "demo").tasks["t1"].depends_on, ("t",))

    def test_an_undefined_dependency(self):
        code, out, err = run_cli("project", "task", "new", "t", "--depends-on", "z", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("note:", err)
        self.assertEqual(json.loads(out)["undefined_dependencies"], ["z"])
        drift = self.payload("project", "show")["drift"]
        self.assertEqual([(d["kind"], d["subject"]) for d in drift], [("missing_dependency", "t")])
        self.assertIn("z, which is not defined yet", err)

    def test_two_undefined_dependencies_read_in_the_plural(self):
        code, out, err = run_cli(
            "project", "task", "new", "t", "--depends-on", "x", "--depends-on", "y", "--json"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("x, y, which are not defined yet", err)
        self.assertEqual(json.loads(out)["undefined_dependencies"], ["x", "y"])

    def test_a_dependency_that_is_unreadable_is_not_undefined(self):
        self.write_task_file("demo", "bad.md", "no front matter\n")
        code, out, err = run_cli("project", "task", "new", "t", "--depends-on", "bad", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["undefined_dependencies"], [])

    def test_an_omitted_dependency_is_not_undefined(self):
        fake = store.load_project(self.paths(), "demo")._replace(omitted=frozenset({"om"}))
        with mock.patch("orchestrator.project_store.load_project", return_value=fake):
            code, out, err = run_cli("project", "task", "new", "t2", "--depends-on", "om", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["undefined_dependencies"], [])


class TestChoosingTheProject(_Case):
    def test_none_one_and_two(self):
        self.assertIn("project init <id>", self.refused("project", "show"))
        self.init("demo")
        self.assertEqual(self.payload("project", "show")["project"], "demo")
        self.init("other")
        err = self.refused("project", "show")
        self.assertIn("demo", err)
        self.assertIn("other", err)
        self.assertEqual(self.payload("project", "show", "--project", "other")["project"], "other")
        self.assertIn("demo, other", self.refused("project", "show", "--project", "nope"))
        self.assertIn("invalid project id", self.refused("project", "show", "--project", "Bad"))

    def test_the_global_workflow_is_not_used(self):
        self.init("demo")
        self.assertEqual(self.payload("--workflow", "elsewhere", "project", "show")["project"], "demo")


class TestListAndShow(_Case):
    def test_nothing_here(self):
        payload = self.payload("project", "list")
        self.assertEqual(payload["projects"], [])
        self.assertEqual(payload["definitions_dir"], ".ai/projects")
        self.assertFalse(os.path.exists(os.path.join(self.project, ".ai")))
        self.assertIn("no Projects here", self.ok("project", "list"))
        self.refused("project", "show")

    def test_a_project_without_tasks(self):
        self.init("demo")
        payload = self.payload("project", "show")
        for key in ("tasks", "next", "waiting_on_human", "unreadable", "drift"):
            self.assertEqual(payload[key], [], key)
        self.assertEqual(payload["active"], {"record": None, "problem": ""})
        self.assertEqual(
            sorted(payload),
            sorted(
                [
                    "project",
                    "title",
                    "status",
                    "definition_dir",
                    "state_file",
                    "tasks",
                    "outcomes",
                    "next",
                    "waiting_on_human",
                    "unreadable",
                    "drift",
                    "active",
                ]
            ),
        )
        self.assertEqual(payload["outcomes"], {"accepted": 0, "rejected": 0, "success_rate": None})
        text = self.ok("project", "show")
        self.assertIn("(no tasks)\nOutcomes: 0 accepted, 0 rejected, no success rate yet\n", text)
        [entry] = self.payload("project", "list")["projects"]
        self.assertEqual(entry["tasks"], 0)
        self.assertEqual(sorted(entry["states"].values()), [0] * 7)

    def test_show_json(self):
        self.init("demo")
        for task_id in ("a", "b", "c"):
            self.new(task_id)
        self.make_workflow("demo.c-1")
        self.write_state(
            "demo",
            {
                "b": task_state({"kind": "confirmed", "at": T1}),
                "c": task_state({"kind": "confirmed", "at": T1}, entry("demo", "c")),
            },
        )
        payload = self.payload("project", "show")
        tasks = {task["id"]: task for task in payload["tasks"]}
        self.assertEqual(
            [(t["state"], t["shown"]) for t in tasks.values()],
            [("draft", "draft"), ("ready", "ready"), ("running", "running")],
        )
        self.assertIsNone(tasks["a"]["workflow"])
        self.assertEqual(
            sorted(tasks["c"]["workflow"]),
            sorted(
                [
                    "id",
                    "exists",
                    "not_started",
                    "in_flight",
                    "stalled_stages",
                    "plan_approval",
                    "plan_pending",
                    "questions_open",
                    "verdict",
                    "status_command",
                ]
            ),
        )
        self.assertEqual(tasks["c"]["workflow"]["status_command"], "dev-orchestra --workflow demo.c-1 status")
        self.assertEqual(payload["next"], [{"task": "b", "command": "project task start b --project demo"}])
        self.assertEqual(
            payload["waiting_on_human"], [{"task": "a", "shown": "draft", "action": "confirm the task"}]
        )
        self.assertEqual(payload["state_file"], ".ai/projects/demo/state.json")
        text = self.ok("project", "show")
        self.assertIn("Next:\n  b: project task start b --project demo", text)
        self.assertIn("Waiting on you:\n  a (draft): confirm the task", text)
        self.assertIn("dev-orchestra --workflow demo.c-1 status", text)

    def test_problems_still_exit_zero(self):
        self.init("demo")
        self.new("t", "--depends-on", "z")
        self.write_task_file("demo", "bad.md", "no front matter\n")
        self.write_state("demo", {}, raw="{not json")
        payload = self.payload("project", "show")
        subjects = sorted(entry["subject"] for entry in payload["unreadable"])
        self.assertEqual(subjects, ["state.json", "tasks/bad.md"])
        self.assertTrue(payload["drift"])
        lines = self.ok("project", "show").splitlines()
        start = lines.index("Unreadable:")
        self.assertEqual(
            lines[start : start + 7],
            [
                "Unreadable:",
                "  tasks/bad.md: no front matter: the first line must be ---",
                "  state.json: state.json is not valid JSON",
                "Drift:",
                "  missing_dependency t: task t depends on z, which is not defined",
                "    add tasks/z.md, or remove z from depends_on in tasks/t.md",
                project_guide.POINTER,
            ],
        )
        self.ok("project", "list")

    def test_list_agrees_with_show(self):
        self.init("demo")
        for task_id in ("a", "b", "c", "d"):
            self.new(task_id)
        self.new("e", "--depends-on", "missing")
        self.write_task_file("demo", "bad.md", "no front matter\n")
        self.write_state(
            "demo",
            {
                "a": task_state({"kind": "confirmed", "at": "yesterday"}),
                "b": task_state({"kind": "accepted", "at": T1}),
                "c": task_state({"kind": "held", "at": T1}),
                "d": task_state(
                    {"kind": "confirmed", "at": T1}, entry("demo", "d", started=T2, reported_at=T3)
                ),
            },
        )
        show = self.payload("project", "show")
        [listed] = self.payload("project", "list")["projects"]
        counts = dict.fromkeys(listed["states"], 0)
        for task in show["tasks"]:
            counts[task["state"]] += 1
        self.assertEqual(listed["states"], counts)
        self.assertEqual(listed["states"]["awaiting-acceptance"], 1)
        self.assertEqual(listed["unreadable"], len(show["unreadable"]))
        self.assertIn("task a", " ".join(entry["reason"] for entry in show["unreadable"]))
        self.assertEqual(listed["drift"], len(show["drift"]))
        self.assertEqual(listed["tasks"], len(show["tasks"]))
        self.assertGreater(listed["drift"], 0)
        self.assertGreater(listed["unreadable"], 0)
        self.assertEqual(
            self.ok("project", "list").splitlines(),
            [
                "demo  demo  [ok]  5 tasks: 2 draft, 1 awaiting-acceptance, 1 done, 1 on-hold"
                "; drift %d; unreadable %d" % (listed["drift"], listed["unreadable"])
            ],
        )

    def test_list_text_singular_and_no_title(self):
        self.ok("project", "init", "solo", "--title", "")
        self.new("only", "--project", "solo")
        self.assertEqual(self.ok("project", "list").splitlines(), ["solo  (no title)  [ok]  1 task: 1 draft"])

    def test_list_sorts_by_id_and_names_each_status(self):
        paths = self.paths()
        for project_id, text in (
            ("bad", "no front matter\n"),
            ("fmt", "---\nformat: 1\nid: fmt\n---\n"),
        ):
            path = paths.project_file(project_id)
            os.makedirs(os.path.dirname(path))
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        self.write_state("only", {})
        self.init("aaa")
        entries = self.payload("project", "list")["projects"]
        self.assertEqual(
            [(e["id"], e["status"]) for e in entries],
            [("aaa", "ok"), ("bad", "unreadable"), ("fmt", "unsupported_format"), ("only", "missing")],
        )

    def test_list_names_a_project_with_only_its_state(self):
        self.project_config("projects:\n  dir: defs\n")
        self.write_state("only", {})
        [entry] = self.payload("project", "list")["projects"]
        self.assertEqual((entry["id"], entry["status"]), ("only", "no_definition"))

    def test_show_passes_the_active_record_through(self):
        self.init("demo")
        self.new("t")
        paths = self.paths()
        store.write_active(paths, {"project": "demo", "task": "t", "workflow": None})
        active = self.payload("project", "show")["active"]
        self.assertEqual(active["problem"], "")
        self.assertEqual(
            {key: active["record"][key] for key in ("project", "task", "workflow")},
            {"project": "demo", "task": "t", "workflow": None},
        )
        with open(paths.active_path(), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        active = self.payload("project", "show")["active"]
        self.assertIsNone(active["record"])
        self.assertIn("project-active.json", active["problem"])
        # The text says so too, under Unreadable:, with no absolute path.
        lines = self.ok("project", "show").splitlines()
        start = lines.index("Unreadable:")
        self.assertEqual(lines[start + 1], "  project-active.json is not valid JSON")
        self.assertEqual(self.payload("project", "show")["unreadable"], [])


#: One code review round's panel, as ``Ledger.end`` records it.
PANEL = [
    {"id": "gen-1", "role": "general", "status": "ok", "invoked": True},
    {"id": "gen-2", "status": "failed", "invoked": True},
    {"id": "sec-1", "role": "security", "status": "ok", "invoked": True},
    {"id": "sec-2", "role": "security", "status": "failed", "invoked": False},
]
#: The reviewer runs a result copy holds.
COPIED_ROWS = [
    {"stage": "review", "role": "general", "runs": 1, "ids": ["gen-3"]},
    {"stage": "review", "role": "security", "runs": 1, "ids": ["sec-1"]},
    {"stage": "design_review", "role": "architecture", "runs": 1, "ids": ["arch-1"]},
]


class TestMetrics(_Case):
    """Each task's workflow costs and the Project's outcomes in ``project show`` (#440)."""

    def setUp(self):
        super().setUp()
        self.init("demo")
        for task_id in ("a", "b", "c"):
            self.new(task_id)
        live = account(runs=2, measured_runs=2, priced_runs=2, cost_usd=1.234, total_tokens=400000)
        directory = os.path.join(self.paths().workspace, "workflows", "demo.a-1")
        os.makedirs(directory)
        with open(os.path.join(directory, "state.json"), "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "version": 1,
                    "runs": [],
                    "ledger": {"tokens": {"by_stage": {"implementer": live}}},
                    "events": [
                        {"stage": "implementer", "status": "ok", "charged_seconds": 3600.0},
                        {"stage": "review", "status": "ok", "charged_seconds": 150.0, "reviewers": PANEL},
                        {"stage": "review", "status": "ok", "charged_seconds": 150.0, "reviewers": PANEL},
                        {
                            "stage": "design_review",
                            "status": "ok",
                            "charged_seconds": 0.0,
                            "reviewers": [{"id": "arch-1", "role": "architecture", "invoked": True}],
                        },
                    ],
                },
                handle,
            )
        a = task_state(
            {"kind": "confirmed", "at": T1},
            entry("demo", "a", 1, current=False),
            entry("demo", "a", 2, current=False),
            # Reported, so its missing folder is not "not started yet": its figures are unread.
            entry("demo", "a", 3, reported_at=T3),
        )
        a["decision_history"] = [{"kind": "confirmed", "at": T1}, {"kind": "sent-back", "at": T2}, "x"]
        a["results"] = [
            # The live figures of demo.a-1 come first: its copy is not added on top.
            {"workflow": "demo.a-1", "copied_at": T2, "tokens": copy_tokens(runs=9, total_tokens=9)},
            {
                "workflow": "demo.a-2",
                "copied_at": T2,
                "tokens": copy_tokens(runs=1, measured_runs=1, total_tokens=56789),
                "run_time": {"seconds": 0, "complete": True},
                "reviewer_runs": {"entries": COPIED_ROWS, "complete": True},
            },
        ]
        # b was rejected, resumed and then accepted: it counts once, as accepted.
        b = task_state({"kind": "accepted", "at": T3})
        b["decision_history"] = [
            {"kind": "rejected", "at": T1},
            {"kind": "resumed", "at": T2},
            {"kind": "accepted", "at": T3},
        ]
        # c links demo.a-1 too: a, first by id, counts it.
        c = task_state({"kind": "rejected", "at": T1}, entry("demo", "a", 1, current=False))
        self.write_state("demo", {"a": a, "b": b, "c": c})

    def test_show_metrics_json(self):
        payload = self.payload("project", "show")
        tasks = {task["id"]: task for task in payload["tasks"]}
        tokens = dict.fromkeys(pm.TOKEN_FIELDS, 0)
        tokens["total_tokens"] = 456789
        self.assertEqual(
            tasks["a"]["metrics"],
            {
                "workflows": 3,
                "send_backs": 1,
                "cost_usd": 1.234,
                "priced": False,
                "tokens": tokens,
                "tokens_complete": False,
                "run_time_seconds": 3900.0,
                "run_time_complete": False,
                "from_copy": ["demo.a-2"],
                "unread": ["demo.a-3"],
                "reviewers": [
                    {"stage": "review", "role": "general", "runs": 5, "ids": ["gen-1", "gen-2", "gen-3"]},
                    {"stage": "review", "role": "security", "runs": 3, "ids": ["sec-1"]},
                    {"stage": "design_review", "role": "architecture", "runs": 2, "ids": ["arch-1"]},
                ],
                "reviewers_complete": False,
            },
        )
        for task_id in ("b", "c"):
            self.assertEqual(tasks[task_id]["metrics"], pm.NO_METRICS.as_json(), task_id)
        note = "workflow demo.a-1 is counted under task a, which links it first"
        self.assertIn(note, tasks["c"]["notes"])
        self.assertEqual(sum(note in task["notes"] for task in payload["tasks"]), 1)
        self.assertEqual(payload["outcomes"], {"accepted": 1, "rejected": 1, "success_rate": 0.5})

    def test_show_metrics_text(self):
        text = self.ok("project", "show")
        self.assertIn(
            "\n      spent: $1.23+, 456,789+ tokens, run 1h05m00s+ over 3 workflows; 1 send-back"
            " (+ incomplete; from report: demo.a-2; not read: demo.a-3)\n",
            text,
        )
        self.assertEqual(text.count("spent:"), 1)
        counted = "note: workflow demo.a-1 is counted under task a, which links it first"
        self.assertEqual(text.count(counted), 1)
        self.assertGreater(text.index("note: workflow demo.a-1"), text.index("\n  c  "))
        self.assertIn("\nOutcomes: 1 accepted, 1 rejected, success rate 50%\n", text)
        self.assertGreater(text.index("Outcomes:"), text.index("\n  c  "))

    def test_show_reviewers_text(self):
        text = self.ok("project", "show")
        self.assertIn(
            "\n      spent: $1.23+, 456,789+ tokens, run 1h05m00s+ over 3 workflows; 1 send-back"
            " (+ incomplete; from report: demo.a-2; not read: demo.a-3)\n"
            "      reviewers: code general 5+, security 3+; design architecture 2+\n",
            text,
        )
        # b and c have no workflow: no line.
        self.assertEqual(text.count("reviewers:"), 1)
        self.write_state(
            "demo",
            {
                "a": dict(
                    task_state(
                        {"kind": "confirmed", "at": T1},
                        entry("demo", "a", 1, current=False),
                        entry("demo", "a", 2),
                    ),
                    results=[
                        {
                            "workflow": "demo.a-2",
                            "copied_at": T2,
                            "tokens": copy_tokens(runs=1, measured_runs=1, priced_runs=1, total_tokens=1),
                            "run_time": {"seconds": 0, "complete": True},
                            "reviewer_runs": {"entries": COPIED_ROWS, "complete": True},
                        }
                    ],
                ),
                "b": task_state({"kind": "confirmed", "at": T1}, entry("demo", "b", 1, reported_at=T3)),
            },
        )
        text = self.ok("project", "show")
        self.assertIn("\n      reviewers: code general 5, security 3; design architecture 2\n", text)
        # Nothing could be counted for b's workflow.
        self.assertIn("\n      reviewers: unknown\n", text)

    def test_show_reviewers_json(self):
        rows = self.payload("project", "show")["tasks"][0]["metrics"]["reviewers"]
        self.assertEqual(
            [(row["stage"], row["role"], row["runs"]) for row in rows],
            [("review", "general", 5), ("review", "security", 3), ("design_review", "architecture", 2)],
        )

    def test_the_reviewers_line(self):
        rows = [
            {"stage": "design_review", "role": "a\x1bb", "runs": 1, "ids": ["x"]},
        ]
        found = dict(pm.NO_METRICS.as_json(), workflows=1, reviewers=rows, reviewers_complete=True)
        self.assertEqual(
            cli_project._reviewers_line(found), "reviewers: design %s 1" % cli_project.plain("a\x1bb")
        )
        found["reviewers_complete"] = False
        self.assertEqual(
            cli_project._reviewers_line(found), "reviewers: design %s 1+" % cli_project.plain("a\x1bb")
        )

    def test_a_complete_task_has_no_parenthetical(self):
        self.write_state(
            "demo",
            {"a": task_state({"kind": "confirmed", "at": T1}, entry("demo", "a", 1))},
        )
        text = self.ok("project", "show")
        self.assertIn("\n      spent: $1.23, 400,000 tokens, run 1h05m00s over 1 workflow\n", text)

    def test_a_workflow_not_started_yet_is_complete_and_unread_is_not(self):
        self.write_state(
            "demo",
            {
                "b": task_state({"kind": "confirmed", "at": T1}, entry("demo", "b", 1, reserved=True)),
                "c": task_state({"kind": "confirmed", "at": T1}, entry("demo", "c", 1, reported_at=T3)),
            },
        )
        tasks = {task["id"]: task["metrics"] for task in self.payload("project", "show")["tasks"]}
        self.assertEqual(tasks["b"], dict(pm.NO_METRICS.as_json(), workflows=1, reviewers_complete=True))
        self.assertEqual(tasks["c"]["unread"], ["demo.c-1"])
        for key in ("priced", "tokens_complete", "run_time_complete", "reviewers_complete"):
            self.assertFalse(tasks["c"][key], key)
        text = self.ok("project", "show")
        self.assertIn("\n      spent: $0.00, 0 tokens, run 0m00s over 1 workflow\n", text)

    def test_a_second_link_without_a_folder_stays_unread(self):
        # Two links with no folder: only the current candidate counts as not run.
        self.write_state(
            "demo",
            {
                "c": task_state(
                    {"kind": "confirmed", "at": T1},
                    entry("demo", "c", 1, current=False, reserved=True),
                    entry("demo", "c", 2, reserved=True),
                )
            },
        )
        tasks = {task["id"]: task["metrics"] for task in self.payload("project", "show")["tasks"]}
        self.assertEqual(tasks["c"]["unread"], ["demo.c-1"])

    def test_the_outcomes_line(self):
        def line(accepted: int, rejected: int, rate: Optional[float]) -> str:
            outcomes = {"accepted": accepted, "rejected": rejected, "success_rate": rate}
            return cli_project._outcomes_line(outcomes)

        self.assertEqual(line(0, 0, None), "Outcomes: 0 accepted, 0 rejected, no success rate yet")
        self.assertTrue(line(0, 1, 0.0).endswith("success rate 0%"))
        self.assertTrue(line(1, 2, 0.3333).endswith("success rate 33%"))
        self.assertTrue(line(2, 1, 0.6667).endswith("success rate 67%"))
        self.assertTrue(line(1, 1, 0.5).endswith("success rate 50%"))
        self.assertTrue(line(1, 0, 1.0).endswith("success rate 100%"))

    def test_each_gap_marks_its_own_figure(self):
        base = dict(pm.NO_METRICS.as_json(), workflows=1)
        self.assertEqual(
            cli_project._metrics_line(dict(base, priced=False)),
            "spent: $0.00+, 0 tokens, run 0m00s over 1 workflow (+ incomplete)",
        )
        self.assertEqual(
            cli_project._metrics_line(dict(base, tokens_complete=False)),
            "spent: $0.00, 0+ tokens, run 0m00s over 1 workflow (+ incomplete)",
        )
        self.assertEqual(
            cli_project._metrics_line(dict(base, run_time_complete=False)),
            "spent: $0.00, 0 tokens, run 0m00s+ over 1 workflow (+ incomplete)",
        )
        self.assertEqual(
            cli_project._metrics_line(dict(base, from_copy=["w-1"])),
            "spent: $0.00, 0 tokens, run 0m00s over 1 workflow (from report: w-1)",
        )
        self.assertEqual(
            cli_project._metrics_line(dict(base, unread=["w-1"])),
            "spent: $0.00, 0 tokens, run 0m00s over 1 workflow (not read: w-1)",
        )

    def test_the_duration_and_the_line(self):
        def run_time(seconds: float) -> str:
            line = cli_project._metrics_line(
                dict(pm.NO_METRICS.as_json(), workflows=1, run_time_seconds=seconds)
            )
            return line.split(" run ")[1].split(" over ")[0]

        self.assertEqual(
            [run_time(seconds) for seconds in (0, 59.9, 60, 725, 3599.9, 3600, 3900)],
            ["0m00s", "0m59s", "1m00s", "12m05s", "59m59s", "1h00m00s", "1h05m00s"],
        )
        self.assertEqual([run_time(seconds) for seconds in (86400, 360000.5)], ["24h00m00s", "100h00m00s"])
        for seconds in (59.9, 3599.9, 86400, 360000.5):
            self.assertEqual(run_time(seconds), activity.duration(seconds))
        self.assertEqual(run_time(725), activity.duration(725))
        only_sent_back = dict(pm.NO_METRICS.as_json(), send_backs=2)
        self.assertEqual(cli_project._metrics_line(only_sent_back), "2 send-backs")
        costly = dict(pm.NO_METRICS.as_json(), workflows=1, cost_usd=1234.5)
        self.assertEqual(
            cli_project._metrics_line(costly), "spent: $1,234.50, 0 tokens, run 0m00s over 1 workflow"
        )


class TestNotStarted(_Case):
    """A workflow ``project task start`` linked that has not run yet is not drift (#436)."""

    def setUp(self):
        super().setUp()
        self.init("demo")
        self.new("t")

    def shown(self) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        """``project show``'s task ``t``, its whole payload, and ``project list``'s entry."""
        show = self.payload("project", "show")
        [task] = [task for task in show["tasks"] if task["id"] == "t"]
        [listed] = self.payload("project", "list")["projects"]
        return task, show, listed

    def kinds(self, show: Dict[str, Any]) -> List[str]:
        return [found["kind"] for found in show["drift"]]

    @unittest.skipUnless(has_git(), "git is required")
    def test_right_after_a_start(self):
        self.init_git_repo()
        self.write("app.py", "x\n")
        self.commit_all("first")
        self.write_state("demo", {"t": task_state({"kind": "confirmed", "at": T1})})
        self.ok("project", "task", "start", "t")
        task, show, listed = self.shown()
        self.assertEqual(task["state"], "running")
        self.assertTrue(task["workflow"]["not_started"])
        self.assertFalse(task["workflow"]["exists"])
        self.assertTrue(any("is not started yet" in note for note in task["notes"]))
        self.assertEqual(show["drift"], [])
        self.assertEqual(listed["drift"], 0)
        text = self.ok("project", "show")
        self.assertIn("not started yet", text)
        self.assertNotIn("Drift:", text)
        # Once the entry is reported, the missing workflow is drift again.
        state = store.read_state(self.paths(), "demo").data
        state["tasks"]["t"]["workflows"][-1]["reported_at"] = state["tasks"]["t"]["workflows"][-1][
            "started_at"
        ]
        self.write_state("demo", state["tasks"])
        task, show, listed = self.shown()
        self.assertFalse(task["workflow"]["not_started"])
        self.assertEqual(self.kinds(show), ["missing_workflow"])
        self.assertEqual(listed["drift"], 1)

    def test_a_workflow_folder_that_is_a_link(self):
        """A junction on Windows."""
        workflows = os.path.join(self.paths().workspace, "workflows")
        os.makedirs(workflows)
        target = os.path.join(self.tmp, "elsewhere")
        os.makedirs(target)
        link = os.path.join(workflows, "demo.t-1")
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        self.write_state(
            "demo", {"t": task_state({"kind": "confirmed", "at": T1}, entry("demo", "t", reserved=True))}
        )
        task, show, listed = self.shown()
        self.assertEqual(task["state"], "running")
        view = task["workflow"]
        self.assertEqual((view["exists"], view["not_started"]), (False, False))
        self.assertTrue(any("reached through a link" in note for note in task["notes"]))
        self.assertNotIn("missing_workflow", self.kinds(show))
        self.assertEqual(listed["drift"], len(show["drift"]))

    def test_a_linked_workflow_that_is_deleted_is_drift(self):
        """``link`` attaches a workflow that exists: its folder going missing is never "not started"."""
        self.write_state("demo", {"t": task_state({"kind": "confirmed", "at": T1}, entry("demo", "t"))})
        task, show, listed = self.shown()
        self.assertEqual(task["state"], "running")
        self.assertFalse(task["workflow"]["not_started"])
        self.assertEqual(self.kinds(show), ["missing_workflow"])
        self.assertEqual(listed["drift"], 1)

    def test_a_deleted_workflow_is_still_drift_when_not_a_candidate(self):
        cases = {
            "ready, from before the decision": (
                task_state({"kind": "confirmed", "at": T2}, entry("demo", "t", started=T1)),
                "stays linked",
            ),
            "on-hold": (task_state({"kind": "held", "at": T1}, entry("demo", "t", started=T2)), None),
        }
        for name, (record, note) in cases.items():
            with self.subTest(case=name):
                self.write_state("demo", {"t": record})
                task, show, listed = self.shown()
                self.assertFalse(task["workflow"]["not_started"])
                self.assertEqual(self.kinds(show), ["missing_workflow"])
                self.assertEqual(listed["drift"], 1)
                self.assertFalse(any("not started yet" in n for n in task["notes"]))
                if note is not None:
                    self.assertTrue(any(note in n for n in task["notes"]), task["notes"])


class TestChangedSinceConfirmed(_Case):
    """#437: a task file edited after the task was confirmed is shown, and stays confirmed."""

    LINE = "changed since confirmed (the task file differs from the one confirmed)"

    def hashed(self, kind: str) -> Dict[str, Any]:
        with open(self.paths().task_file("demo", "t"), "rb") as handle:
            digest = state_mod.task_file_hash(handle.read())
        return {"kind": kind, "at": T1, "by": "human", "note": None, "task_hash": digest, "workflow": None}

    def recorded(self, kind: str) -> None:
        decision = self.hashed(kind)
        record = task_state(decision)
        record["decision_history"] = [decision]

        def mutate(state: Dict[str, Any]) -> None:
            state["tasks"]["t"] = record

        store.update_state(self.paths(), "demo", mutate)

    def shown(self) -> Tuple[Dict[str, Any], str]:
        [task] = self.payload("project", "show")["tasks"]
        return task, self.ok("project", "show")

    def test_an_edit_after_the_confirmation(self):
        self.init("demo")
        self.new("t")
        self.recorded("confirmed")
        task, text = self.shown()
        self.assertIs(task["changed_since_confirmed"], False)
        self.assertNotIn(self.LINE, text)
        path = self.paths().task_file("demo", "t")
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("more\n")
        task, text = self.shown()
        self.assertIs(task["changed_since_confirmed"], True)
        self.assertEqual(task["state"], "ready")
        self.assertIn("      " + self.LINE, text.splitlines())

    def test_a_rejection_after_an_edit_is_not_the_confirmed_file(self):
        self.init("demo")
        self.new("t")
        confirmed = self.hashed("confirmed")
        path = self.paths().task_file("demo", "t")
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("more\n")
        rejected = dict(self.hashed("rejected"), at=T2)
        record = task_state(rejected)
        record["decision_history"] = [confirmed, rejected]

        def mutate(state: Dict[str, Any]) -> None:
            state["tasks"]["t"] = record

        store.update_state(self.paths(), "demo", mutate)
        task, text = self.shown()
        self.assertEqual(task["state"], "rejected")
        self.assertIs(task["changed_since_confirmed"], True)
        self.assertIn("      " + self.LINE, text.splitlines())

    def test_rejected_from_draft(self):
        self.init("demo")
        self.new("t")
        self.recorded("rejected")
        path = self.paths().task_file("demo", "t")
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("more\n")
        task, text = self.shown()
        self.assertEqual(task["state"], "rejected")
        self.assertIsNone(task["changed_since_confirmed"])
        self.assertNotIn("changed since confirmed", text)


class TestOutputSafety(_Case):
    def test_no_raw_control_character_and_no_forged_line(self):
        self.init("demo")
        self.new("ok")
        self.write_task_file(
            "demo", "m.md", '---\nid: m\ntitle: M\nmilestone: "x\\u001b[2J\\nNext: evil"\n---\n'
        )
        self.write_task_file(
            "demo", "i.md", '---\nid: i\ntitle: I\nissue: "\\u001b\\nWaiting on you: forged"\n---\n'
        )
        self.write_task_file("demo", "n.md", '---\nid: n\ntitle: "T\\u001b\\nNext: forged"\n---\n')
        self.write_task_file("demo", "d.md", '---\nid: d\ntitle: D\ndepends_on: ["\\u001bx"]\n---\n')
        if os.name != "nt":
            self.write_task_file("demo", "e\x1b\nNext: x.md", "\x1b\nNext: forged\n")
        for argv in (("project", "show"), ("project", "list")):
            with self.subTest(argv=argv):
                text = self.ok(*argv)
                self.assertIsNone(RAW_CONTROL.search(text), text)
                lines = text.splitlines()
                self.assertEqual([line for line in lines if line.startswith("Next:")], [])
                self.assertLessEqual(len([line for line in lines if line.startswith("Waiting on you:")]), 1)

    def test_a_control_character_in_the_state_is_unreadable(self):
        self.init("demo")
        self.new("t")
        raw = json.dumps(
            {
                "format": 0,
                "project": "demo",
                "tasks": {"t": task_state(None, entry("demo", "t", reported_at="\x1b"))},
            }
        )
        self.write_state("demo", {}, raw=raw)
        payload = self.payload("project", "show")
        self.assertEqual([entry["subject"] for entry in payload["unreadable"]], ["state.json"])
        self.assertIsNone(RAW_CONTROL.search(self.ok("project", "show")))

    def test_the_decision_is_cut(self):
        self.init("demo")
        self.new("t")
        decision = {"kind": "confirmed", "at": T1, "reason": "secret-reason", "by": "someone-private"}
        self.write_state("demo", {"t": task_state(decision)})
        [task] = self.payload("project", "show")["tasks"]
        self.assertEqual(task["decision"], {"kind": "confirmed", "at": T1})
        text = self.ok("project", "show")
        self.assertNotIn("secret-reason", text)
        self.assertNotIn("someone-private", text)


class TestPaths(_Case):
    def path_values(self, payload: Dict[str, Any], keys: Iterable[str]) -> List[str]:
        return [payload[key] for key in keys if payload[key] is not None]

    def test_relative_with_slashes(self):
        init = self.payload("project", "init", "demo")
        self.assertEqual(init["project_file"], ".ai/projects/demo/project.md")
        self.assertEqual(init["definition_dir"], ".ai/projects/demo")
        self.assertEqual(init["state_dir"], ".ai/projects/demo")
        show = self.payload("project", "show")
        for value in self.path_values(
            init, ("project_file", "definition_dir", "state_dir")
        ) + self.path_values(show, ("definition_dir", "state_file")):
            self.assertNotIn("\\", value)
            self.assertFalse(os.path.isabs(value), value)

    def test_a_global_projects_dir_outside_is_as_configured(self):
        self.global_config("projects:\n  dir: ../shared-defs\n")
        init = self.payload("project", "init", "demo")
        shared = os.path.normpath(os.path.join(self.root(), "..", "shared-defs"))
        # Compared as real paths: on macOS the temporary folder is reached
        # through the /var -> /private/var link, and the CLI sees the real one.
        self.assertEqual(
            os.path.realpath(init["definition_dir"]), os.path.realpath(os.path.join(shared, "demo"))
        )
        self.assertEqual(init["state_dir"], ".ai/projects/demo")

    def test_a_drift_hint_is_relative(self):
        os.makedirs(os.path.join(self.project, ".ai", "projects", "ghost"))
        self.write_state("ghost", {})
        payload = self.payload("project", "show", "--project", "ghost")
        [found] = payload["drift"]
        self.assertEqual(found["kind"], "definitions_not_found")
        self.assertIn("delete .ai/projects/ghost if", found["hint"])
        root = self.root()
        for text in (json.dumps(payload), self.ok("project", "show", "--project", "ghost")):
            self.assertNotIn(root, text)
            self.assertNotIn(root.replace("\\", "\\\\"), text)
        self.assertIn("delete .ai/projects/ghost if", self.ok("project", "show", "--project", "ghost"))

    def test_relativise_leaves_a_sibling_folder_alone(self):
        from orchestrator import cli_project

        root = os.path.join(os.sep, "x", "repo")
        sibling = root + "-ws" + os.sep + "projects"
        self.assertEqual(cli_project._relativise("at %s now" % sibling, root), "at %s now" % sibling)
        inside = os.path.join(root, "a", "b")
        self.assertEqual(cli_project._relativise("at %s." % inside, root), "at a/b.")
        self.assertEqual(cli_project._relativise("quoted %r" % inside, root), "quoted 'a/b'")
        self.assertEqual(cli_project._relativise("in %s" % root, root), "in .")
        self.assertEqual(cli_project._relativise("in %s." % root, root), "in ..")
        self.assertEqual(cli_project._relativise("in %r" % root, root), "in '.'")
        self.assertEqual(cli_project._relativise("(%s)" % (root + os.sep + "a"), root), "(a)")
        self.assertEqual(cli_project._relativise("%s, x" % inside, root), "a/b, x")

    @unittest.skipUnless(os.name == "nt", "UNC paths and backslash separators are Windows only")
    def test_relativise_keeps_a_unc_root_intact(self):
        from orchestrator import cli_project

        root = "\\\\server\\share\\repo"
        self.assertEqual(cli_project._relativise(root + "\\a\\b", root), "a/b")
        self.assertEqual(cli_project._relativise(repr(root + "\\a"), root), "'a'")

    def test_a_sibling_workspace_stays_absolute(self):
        root = self.root()
        sibling = root + "-ws"
        self.addCleanup(shutil.rmtree, sibling, True)
        self.global_config("workspace:\n  dir: %s\n" % sibling.replace("\\", "/"))
        os.makedirs(os.path.join(sibling, "projects", "ghost"))
        self.write_state("ghost", {})
        payload = self.payload("project", "show", "--project", "ghost")
        shown = self.ok("project", "show", "--project", "ghost")
        self.assertIn(sibling.replace("\\", "/"), shown.replace("\\", "/"))
        self.assertIn(sibling.replace("\\", "/"), payload["definition_dir"].replace("\\", "/"))

    def test_an_unreadable_reason_has_no_absolute_path(self):
        self.init("demo")
        # The root the CLI sees, read from the working directory as the CLI
        # reads it: on macOS that is /private/var, not the /var link the
        # temporary folder was made under; on Windows it keeps short names.
        root = config_mod.load(os.getcwd(), validate_result=False).root
        reason = "reached through a link: %s" % repr(os.path.join(root, ".ai", "projects", "demo"))
        bad = store.Unreadable("project.md", reason)
        with mock.patch("orchestrator.cli_project._unreadable", return_value=[bad]):
            payload = self.payload("project", "show")
            text = self.ok("project", "show")
        self.assertEqual(payload["unreadable"][0]["reason"], "reached through a link: '.ai/projects/demo'")
        self.assertNotIn(root, text)
        self.assertNotIn(root.replace("\\", "\\\\"), text)

    def test_no_pid_is_shown(self):
        self.init("demo")
        self.new("t")
        self.make_workflow("demo.t-1", {"a": in_flight_entry("implementer", dead_pid())})
        self.write_state("demo", {"t": task_state({"kind": "confirmed", "at": T1}, entry("demo", "t"))})
        payload = self.payload("project", "show")
        self.assertEqual(payload["tasks"][0]["shown"], "no-activity")
        self.assertNotIn("pid", json.dumps(payload))
        self.assertNotIn("pid", self.ok("project", "show"))


class TestReadOnly(_Case):
    def setUp(self):
        super().setUp()
        self.init("demo")
        self.new("e")
        self.new("m")
        self.make_workflow("demo.e-1", {"a": in_flight_entry("implementer", dead_pid())})
        self.make_workflow("other")
        with open(os.path.join(self.paths().workspace, "current.json"), "w", encoding="utf-8") as handle:
            json.dump({"workflow": "other"}, handle)
        self.write_state(
            "demo",
            {
                "e": task_state({"kind": "confirmed", "at": T1}, entry("demo", "e")),
                "m": task_state({"kind": "confirmed", "at": T1}, entry("demo", "m", reserved=True)),
            },
        )

    def watched(self) -> Tuple[Any, Any]:
        workspace = self.paths().workspace
        files, times = snapshot(os.path.join(workspace, "workflows"))
        for name in ("current.json", os.path.join("projects", "demo", "state.json")):
            with open(os.path.join(workspace, name), "rb") as handle:
                files[name] = handle.read()
        return files, times

    def test_show_changes_nothing(self):
        before, times = self.watched()
        runs: List[Tuple[str, ...]] = []
        for _ in range(3):
            runs += [("project", "show"), ("project", "show", "--json")]
        runs += [
            ("--workflow", "other", "project", "show"),
            ("--workflow", "nothere", "project", "show"),
        ]
        for argv in runs:
            with self.subTest(argv=argv):
                self.ok(*argv)
                after, after_times = self.watched()
                self.assertEqual(after, before)
                self.assertEqual(after_times, times)
        self.set_env("DEV_ORCHESTRA_WORKFLOW", "fromenv")
        self.ok("project", "show")
        self.assertEqual(self.watched(), (before, times))
        workflows = os.path.join(self.paths().workspace, "workflows")
        for name in ("nothere", "fromenv", "demo.m-1"):
            self.assertFalse(os.path.exists(os.path.join(workflows, name)), name)
        payload = self.payload("project", "show")
        shown = {task["id"]: (task["shown"], task["workflow"]["exists"]) for task in payload["tasks"]}
        self.assertEqual(shown, {"e": ("no-activity", True), "m": ("running", False)})

    def test_show_writes_nothing(self):
        """Every writer ``project show`` could reach raises, and the metrics are still read (#440)."""
        before = self.watched()
        refused = mock.Mock(side_effect=AssertionError("project show wrote"))
        with (
            mock.patch.object(ws.Workspace, "write_state", refused),
            mock.patch.object(ws, "_atomic_write", refused),
            mock.patch.object(ledger_mod.Ledger, "load", refused),
            mock.patch.object(workflow_mod, "ensure", refused),
            mock.patch.object(ws.Workspace, "ensure", refused),
        ):
            payload = self.payload("project", "show")
            self.ok("project", "show")
        refused.assert_not_called()
        self.assertEqual(self.watched(), before)
        self.assertEqual(
            {task["id"]: task["metrics"]["workflows"] for task in payload["tasks"]}, {"e": 1, "m": 1}
        )
        self.assertEqual(
            {task["id"]: task["metrics"]["unread"] for task in payload["tasks"]}, {"e": [], "m": []}
        )

    def test_a_workflow_id_that_climbs_is_unreadable(self):
        self.write_state(
            "demo",
            {
                "e": task_state(
                    {"kind": "confirmed", "at": T1}, {"id": "../x", "started_at": T2, "current": True}
                )
            },
        )
        before = snapshot(self.tmp)[0]
        payload = self.payload("project", "show")
        self.assertEqual([entry["subject"] for entry in payload["unreadable"]], ["state.json"])
        self.assertEqual(snapshot(self.tmp)[0], before)


if __name__ == "__main__":
    unittest.main()
