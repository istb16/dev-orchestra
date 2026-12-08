"""Project storage (#434): ids, definitions, local state, the active record, and containment."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import unittest
from functools import partial
from typing import Any, Dict, List, Tuple
from unittest import mock

from helpers import IsolatedCase, has_git, make_dir_link, remove_link

from orchestrator import atomic_file, config_trust, miniyaml
from orchestrator import config as config_mod
from orchestrator import project_store as store
from orchestrator import workflow as workflow_mod
from orchestrator import workspace as ws
from orchestrator.project_store import Paths, ProjectError

URL = "https://example.invalid/pr/1"


def project_text(front: str, body: str = "") -> str:
    return "---\n%s---\n%s" % (front, body)


class _Case(IsolatedCase):
    def paths(self, **changes: Any) -> Paths:
        fields: Dict[str, Any] = {
            "root": self.project,
            "workspace_value": ".ai",
            "workspace_origin": "default",
            "projects_value": None,
            "projects_origin": "",
        }
        fields.update(changes)
        return Paths(**fields)

    def put(self, path: str, content: Any) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    def read_bytes(self, path: str) -> bytes:
        with open(path, "rb") as handle:
            return handle.read()

    def tree(self) -> List[str]:
        found = []
        for directory, names, files in os.walk(self.tmp):
            for name in names + files:
                found.append(os.path.relpath(os.path.join(directory, name), self.tmp))
        return sorted(found)

    def definition(self, paths: Paths, project_id: str = "p") -> str:
        """Write a project ``p`` with a task ``t``, unless there is one; the task file's path."""
        if not os.path.exists(paths.project_file(project_id)):
            store.write_project(paths, project_id, "Project", "goal\n")
        if not os.path.exists(paths.task_file(project_id, "t")):
            store.write_task(paths, project_id, "t", "Task")
        return paths.task_file(project_id, "t")

    def link(self, link: str, target: str) -> None:
        os.makedirs(target, exist_ok=True)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))


# --------------------------------------------------------------------------- ids and format


class TestIds(unittest.TestCase):
    def test_project_ids(self):
        for value in ("a", "a-b_c", "0x", "p" * 58):
            with self.subTest(value=value):
                self.assertEqual(store.check_project_id(value), value)
        for value in (
            "",
            "A",
            "a.b",
            "-a",
            "_a",
            ".x",
            "a b",
            "a\n",
            "con",
            "nul",
            "com1",
            "lpt9",
            "p" * 59,
            5,
        ):
            with self.subTest(value=value):
                with self.assertRaises(ProjectError):
                    store.check_project_id(value)

    def test_task_ids(self):
        for value in ("a", "a.b", "a-b", "v1.2", "console"):
            with self.subTest(value=value):
                self.assertEqual(store.check_task_id(value), value)
        for value in ("", "a.", ".a", "A", "con", "con.x", "aux.md", "a/b", "a\\b", "a\n"):
            with self.subTest(value=value):
                with self.assertRaises(ProjectError):
                    store.check_task_id(value)

    def test_check_pair_at_59_and_60(self):
        self.assertEqual(store.PAIR_MAX, 59)
        store.check_pair("p" * 29, "t" * 30)
        with self.assertRaises(ProjectError):
            store.check_pair("p" * 29, "t" * 31)
        self.assertEqual(len(store.workflow_id("p" * 29, "t" * 30, 999)), 64)

    def test_a_dot_belongs_to_the_task(self):
        with self.assertRaises(ProjectError):
            store.check_project_id("a.b")
        workflow = store.workflow_id("a", "b.c", 1)
        self.assertEqual(workflow, "a.b.c-1")
        self.assertEqual(store.split_workflow_id(workflow), ("a", "b.c", 1))
        self.assertEqual(store.split_workflow_id("a.fix-x-2"), ("a", "fix-x", 2))

    def test_split_workflow_id_refuses(self):
        for value in ("abc-1", "a.b", "a.b-x", "a.b-1000", "a.b-01", "A.b-1", "a.b.-1", None, 5):
            with self.subTest(value=value):
                self.assertIsNone(store.split_workflow_id(value))
        self.assertEqual(store.split_workflow_id("a.b-999"), ("a", "b", 999))

    def test_a_long_number_is_not_a_workflow_id(self):
        """The length is checked before ``int``, which refuses a very long run of digits."""
        self.assertIsNone(store.split_workflow_id("a.b-" + "1" * 5000))
        self.assertIsNone(store.split_workflow_id("a.b-1" + "0" * 3))
        state = {"format": 0, "project": "p", "tasks": {"t": store.new_task_state()}}
        state["tasks"]["t"]["workflows"] = [{"id": "p.t-" + "1" * 5000, "started_at": "x", "current": True}]
        self.assertIn("is not a valid workflow id", store.validate_state(state, "p"))

    def test_ids_fit_what_workflow_accepts(self):
        longest = store.workflow_id("p" * 29, "t" * 30, 999)
        self.assertEqual(workflow_mod.normalise(longest), longest)
        self.assertEqual(len(longest), workflow_mod.ID_MAX)
        with self.assertRaises(workflow_mod.WorkflowError):
            workflow_mod.normalise("x" * (workflow_mod.ID_MAX + 1))

    def test_a_value_is_quoted_within_bounds(self):
        """A nested value that aliases itself would take ages, and gigabytes, to ``repr`` whole."""
        value: Any = "x" * 1000
        for _ in range(12):
            value = [value] * 12
        self.assertLessEqual(len(store.shown(value)), 60)
        # A list that holds itself, as a YAML anchor makes one.
        loop: List[Any] = []
        loop.append(loop)
        loop.append([loop, loop])
        self.assertLessEqual(len(store.shown(loop)), 60)
        self.assertEqual(store.shown("a\nb"), "'a\\nb'")
        self.assertEqual(len(store.shown("y" * 500)), 60)


class TestResultUrl(unittest.TestCase):
    def test_accepted(self):
        for url in ("https://h/x", "HTTPS://h", "http://h:8080/a?b=c#d"):
            with self.subTest(url=url):
                self.assertEqual(store.check_result_url(url), "")

    def test_refused(self):
        for url in (
            "https://u:p@h",
            "http://h@evil",
            "ftp://h",
            "https:///x",
            "javascript:alert(1)",
            "https://h/a b",
            "https://h/\x1b[31m",
            "https://h:bad",
            "",
            None,
        ):
            with self.subTest(url=url):
                problem = store.check_result_url(url)
                self.assertTrue(problem)
                self.assertIsNone(store.CONTROL.search(problem))


class TestDefinitions(_Case):
    def write_project_md(self, paths: Paths, front: str, body: str = "", project_id: str = "p") -> str:
        return self.put(
            os.path.join(paths.definition_dir(project_id), "project.md"), project_text(front, body)
        )

    def write_task_md(self, paths: Paths, task_id: str, text: Any) -> str:
        return self.put(os.path.join(paths.tasks_dir("p"), task_id + ".md"), text)

    def test_format_cases(self):
        paths = self.paths()
        for value, status in (
            (None, "unsupported_format"),
            ("false", "unsupported_format"),
            ('"0"', "unsupported_format"),
            ("1", "unsupported_format"),
            ("true", "unsupported_format"),
            ("0", "ok"),
        ):
            with self.subTest(value=value):
                front = "id: p\ntitle: T\n" + ("format: %s\n" % value if value is not None else "")
                self.write_project_md(paths, front)
                project = store.load_project(paths, "p")
                self.assertEqual(project.status, status)

    def test_front_matter_cases(self):
        self.assertEqual(
            store.split_front_matter("\ufeff---\r\na: 1\r\n---\r\nbody\r\n"), ({"a": 1}, "body\n")
        )
        self.assertEqual(store.split_front_matter("---\na: 1\n---\nx\n---\ny\n"), ({"a": 1}, "x\n---\ny\n"))
        for text in ("---\na: 1\n", "--- x\na: 1\n---\n", "a: 1\n---\n", "---\n- a\n---\n", "---\n---\n"):
            with self.subTest(text=text):
                with self.assertRaises(ProjectError):
                    store.split_front_matter(text)

    def test_an_unreadable_task_leaves_the_others(self):
        paths = self.paths()
        self.definition(paths)
        self.write_task_md(paths, "u", "---\nid: u\ntitle: [unclosed\n---\n")
        self.write_task_md(paths, "w", "---\nid: other\ntitle: W\n---\n")
        self.write_task_md(paths, "Bad", "---\nid: Bad\n---\n")
        project = store.load_project(paths, "p")
        self.assertEqual(project.status, "ok")
        self.assertEqual(sorted(project.tasks), ["t"])
        subjects = sorted(entry.subject for entry in project.unreadable)
        self.assertEqual(subjects, ["tasks/Bad.md", "tasks/u.md", "tasks/w.md"])

    def test_a_task_that_cannot_be_opened_is_one_unreadable_entry(self):
        """A directory, a refused open and a FIFO each become one entry; the rest still load."""
        paths = self.paths()
        self.definition(paths)
        tasks = paths.tasks_dir("p")
        os.makedirs(os.path.join(tasks, "d.md"))
        self.write_task_md(paths, "v", project_text("id: v\ntitle: V\n"))
        cases = {"d": "not a regular file", "v": "could not be read"}
        if hasattr(os, "mkfifo"):
            os.mkfifo(os.path.join(tasks, "f.md"))
            cases["f"] = "not a regular file"
        real_open = os.open

        def refuse(path, *args, **kwargs):
            if os.path.basename(str(path)) == "v.md":
                raise PermissionError(13, "Permission denied")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(os, "open", refuse):
            project = store.load_project(paths, "p")
        self.assertEqual(sorted(project.tasks), ["t"])
        self.assertEqual(project.status, "ok")
        self.assertEqual(sorted(entry.task for entry in project.unreadable), sorted(cases))
        for entry in project.unreadable:
            self.assertIn(cases[entry.task], entry.reason)

    def test_a_project_file_that_cannot_be_read_is_unreadable(self):
        paths = self.paths()
        self.definition(paths)
        os.remove(paths.project_file("p"))
        os.makedirs(paths.project_file("p"))
        project = store.load_project(paths, "p")
        self.assertEqual(project.status, "unreadable")
        self.assertEqual([entry.subject for entry in project.unreadable], ["project.md"])
        self.assertEqual(sorted(project.tasks), ["t"])

    def test_a_project_file_that_does_not_parse_is_unreadable(self):
        paths = self.paths()
        self.definition(paths)
        cases = {
            "no front matter": "no front matter\n",
            "another id": "---\nformat: 0\nid: other\ntitle: T\n---\n",
            "bad title": "---\nformat: 0\nid: p\ntitle: [unclosed\n---\n",
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                self.put(paths.project_file("p"), text)
                project = store.load_project(paths, "p")
                self.assertEqual(project.status, "unreadable")
                self.assertEqual([entry.subject for entry in project.unreadable], ["project.md"])
                self.assertEqual(sorted(project.tasks), ["t"])

    def test_round_trip_with_and_without_pyyaml(self):
        backends: List[Tuple[str, Any]] = [("fallback", None)]
        if miniyaml._pyyaml is not None:
            backends.append(("pyyaml", miniyaml._pyyaml))
        titles = ("yes", "null", "1.0", "2026-01-01", "a: b", "# x", "'q'", "on", "~", "日本語")
        for name, backend in backends:
            for title in titles:
                with self.subTest(backend=name, title=title), mock.patch.object(miniyaml, "_pyyaml", backend):
                    paths = self.paths(workspace_value=os.path.join(self.tmp, name, title.encode().hex()))
                    store.write_project(
                        paths, "p", title, "goal\n---\nmore\n", created_at="2026-12-03T00:00:00Z"
                    )
                    store.write_task(
                        paths, "p", "t.1", title, "done when\n", ["a", "b.c"], milestone=title, issue="#12"
                    )
                    store.write_task(paths, "p", "a", "A", issue=12)
                    project = store.load_project(paths, "p")
                    self.assertEqual(project.unreadable, [])
                    self.assertEqual((project.title, project.body), (title, "goal\n---\nmore\n"))
                    self.assertEqual(project.created_at, "2026-12-03T00:00:00Z")
                    self.assertEqual(
                        project.tasks["t.1"],
                        store.Task("t.1", title, ("a", "b.c"), title, "#12", "done when\n"),
                    )
                    self.assertEqual(project.tasks["a"].issue, 12)

    def test_a_pyyaml_date_reads_as_text(self):
        paths = self.paths()
        self.write_project_md(paths, "format: 0\nid: p\ntitle: T\ncreated_at: 2026-12-03\n")
        self.assertEqual(store.load_project(paths, "p").created_at, "2026-12-03")

    def test_list_projects_skips_what_is_not_an_id(self):
        paths = self.paths()
        for name in ("good", "Bad", "a.b", ".x"):
            os.makedirs(os.path.join(self.project, ".ai", "projects", name))
        self.put(os.path.join(self.project, ".ai", "projects", "file"), "x")
        self.assertEqual(store.list_projects(paths), ["good"])

    def test_list_projects_reads_both_places(self):
        paths = self.paths(projects_origin="global", projects_value="defs")
        os.makedirs(os.path.join(self.project, "defs", "one"))
        os.makedirs(os.path.join(self.project, ".ai", "projects", "two"))
        self.assertEqual(store.list_projects(paths), ["one", "two"])

    def test_missing(self):
        self.assertEqual(store.load_project(self.paths(), "p").status, "missing")

    def test_writes_compare_with_what_was_loaded(self):
        """(g) A stale ``expected`` is a race; so is ``None`` over an existing file."""
        paths = self.paths()
        self.definition(paths)
        project = store.load_project(paths, "p")
        path = paths.task_file("p", "t")
        before = self.read_bytes(path)
        with self.assertRaises(atomic_file.Raced):
            store.write_task(paths, "p", "t", "Again")
        with self.assertRaises(atomic_file.Raced):
            store.write_task(paths, "p", "t", "Again", expected=b"stale")
        self.assertEqual(self.read_bytes(path), before)
        store.write_task(paths, "p", "t", "Again", expected=project.raw["tasks/t.md"])
        self.assertEqual(store.load_project(paths, "p").tasks["t"].title, "Again")
        store.write_project(paths, "p", "New", expected=project.raw["project.md"])
        self.assertFalse(os.path.exists(path + ".lock"))


class TestLimits(_Case):
    """Each limit at the limit and one past it."""

    def setUp(self):
        super().setUp()
        self.p = self.paths()
        store.write_project(self.p, "p", "Project")

    def task(self, task_id: str, front: str, body: str = "") -> None:
        self.put(os.path.join(self.p.tasks_dir("p"), task_id + ".md"), project_text(front, body))

    def readable(self, task_id: str) -> bool:
        project = store.load_project(self.p, "p")
        return task_id in project.tasks

    def test_front_matter_size(self):
        head = "id: t\ntitle: T\n# "
        for size, ok in ((store.FRONT_MATTER_CAP, True), (store.FRONT_MATTER_CAP + 1, False)):
            with self.subTest(size=size):
                # The front matter is the text between the fences, without the closing newline.
                self.task("t", head + "x" * (size - len(head)) + "\n")
                self.assertIs(self.readable("t"), ok)

    def test_file_size(self):
        front = "id: t\ntitle: T\n"
        fixed = len(project_text(front))
        for size, ok in ((store.DEFINITION_CAP, True), (store.DEFINITION_CAP + 1, False)):
            with self.subTest(size=size):
                self.task("t", front, "x" * (size - fixed))
                self.assertIs(self.readable("t"), ok)

    def test_task_count(self):
        for index in range(store.MAX_TASKS):
            self.task("t%03d" % index, "id: t%03d\ntitle: T\n" % index)
        project = store.load_project(self.p, "p")
        self.assertEqual((len(project.tasks), project.unreadable), (store.MAX_TASKS, []))
        self.task("u", "id: u\ntitle: T\n")
        project = store.load_project(self.p, "p")
        self.assertEqual(len(project.tasks), store.MAX_TASKS)
        [entry] = project.unreadable
        self.assertEqual(entry.subject, "tasks/u.md")
        self.assertIn("too many tasks", entry.reason)

    def test_load_budget(self):
        first = os.path.getsize(self.p.project_file("p"))
        front = "id: %s\ntitle: T\n"
        whole = store.DEFINITION_CAP
        count = store.LOAD_BUDGET // whole
        for index in range(count):
            task_id = "t%02d" % index
            fixed = len(project_text(front % task_id))
            size = whole - first if index == count - 1 else whole
            self.task(task_id, front % task_id, "x" * (size - fixed))
        project = store.load_project(self.p, "p")
        self.assertEqual((len(project.tasks), project.unreadable), (count, []))
        last = "t%02d" % (count - 1)
        self.task(last, front % last, "x" * (whole - first - len(project_text(front % last)) + 1))
        project = store.load_project(self.p, "p")
        [entry] = project.unreadable
        self.assertEqual(entry.subject, "tasks/%s.md" % last)
        self.assertIn("budget exceeded", entry.reason)

    def test_the_budget_can_be_used_up_by_project_md(self):
        original = store._Budget
        with mock.patch.object(store, "_Budget", lambda: original(10)):
            project = store.load_project(self.p, "p")
        self.assertEqual(project.status, "unreadable")
        [entry] = project.unreadable
        self.assertEqual(entry.subject, "project.md")
        self.assertIn("budget exceeded", entry.reason)

    def test_badly_named_files_do_not_push_tasks_out_and_are_not_all_listed(self):
        for index in range(store.MAX_TASKS):
            self.task("t%03d" % index, "id: t%03d\ntitle: T\n" % index)
        for index in range(store.MAX_UNREADABLE * 2):
            self.put(os.path.join(self.p.tasks_dir("p"), "Bad%03d.md" % index), "x")
        project = store.load_project(self.p, "p")
        self.assertEqual(len(project.tasks), store.MAX_TASKS)
        self.assertEqual(len(project.unreadable), store.MAX_UNREADABLE + 1)
        last = project.unreadable[-1]
        self.assertEqual(last.subject, store.MORE_TASKS)
        self.assertIn("%d more" % store.MAX_UNREADABLE, last.reason)
        self.assertEqual(project.status, "ok")

    def test_fields(self):
        cases = (
            ("title: %s\n", "a" * store.TITLE_MAX, "a" * (store.TITLE_MAX + 1)),
            ("title: T\nmilestone: %s\n", "m" * store.MILESTONE_MAX, "m" * (store.MILESTONE_MAX + 1)),
            ("title: T\nissue: %s\n", "i" * store.ISSUE_TEXT_MAX, "i" * (store.ISSUE_TEXT_MAX + 1)),
            ("title: T\nissue: %s\n", str(store.ISSUE_INT_MAX), str(store.ISSUE_INT_MAX + 1)),
            ("title: T\nissue: %s\n", "1", "0"),
            (
                "title: T\ndepends_on: [%s]\n",
                ", ".join("d%d" % i for i in range(store.DEPENDS_MAX)),
                ", ".join("d%d" % i for i in range(store.DEPENDS_MAX + 1)),
            ),
        )
        for template, at_limit, past in cases:
            for value, ok in ((at_limit, True), (past, False)):
                with self.subTest(template=template, ok=ok):
                    self.task("t", "id: t\n" + template % value)
                    self.assertIs(self.readable("t"), ok)

    def test_control_characters(self):
        for field in ("title", "milestone", "issue"):
            for escape in ("\\x1b", "\\n", "\\N"):
                with self.subTest(field=field, escape=escape):
                    front = "id: t\ntitle: T\n" if field != "title" else "id: t\n"
                    self.task("t", front + '%s: "a%sb"\n' % (field, escape))
                    project = store.load_project(self.p, "p")
                    self.assertNotIn("t", project.tasks)
                    [entry] = project.unreadable
                    self.assertIn("control character", entry.reason)
                    self.assertIsNone(store.CONTROL.search(entry.reason))

    def test_a_long_value_is_cut_in_the_reason(self):
        self.task("t", "id: t\ntitle: [%s]\n" % ", ".join(["x" * 50] * 4))
        [entry] = store.load_project(self.p, "p").unreadable
        self.assertLess(len(entry.reason), 120)

    def test_state_size(self):
        state = json.dumps(store.default_state("p"))
        path = self.p.state_path("p")
        for size, ok in ((store.STATE_CAP, True), (store.STATE_CAP + 1, False)):
            with self.subTest(size=size):
                self.put(path, state + " " * (size - len(state)))
                self.assertEqual(os.path.getsize(path), size)
                self.assertIs(store.read_state(self.p, "p").problem == "", ok)


# --------------------------------------------------------------------------- locations and containment


class TestLocate(_Case):
    def write_project_config(self, text: str) -> None:
        self.write(".dev-orchestra.yaml", "version: 1\n" + text)

    def write_global(self, text: str) -> None:
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 1\n" + text)

    def locate(self) -> Paths:
        return store.locate(config_mod.load(self.project, validate_result=False))

    def test_a_relative_projects_dir_is_under_the_repository(self):
        self.write_global("workspace:\n  dir: work\n")
        self.write_project_config("projects:\n  dir: docs/p\n")
        paths = self.locate()
        self.assertEqual(paths.projects_dir, os.path.join(self.project, "docs", "p"))
        self.assertEqual((paths.projects_origin, paths.workspace_origin), ("project", "global"))
        self.assertEqual(paths.project_file("x"), os.path.join(self.project, "docs", "p", "x", "project.md"))
        self.assertEqual(
            paths.state_path("x"), os.path.join(self.project, "work", "projects", "x", "state.json")
        )
        self.assertTrue(paths.definitions_committed)

    def test_without_projects_dir_everything_is_in_the_workspace(self):
        paths = self.locate()
        self.assertEqual((paths.projects_dir, paths.workspace_origin), (None, "default"))
        folder = os.path.join(self.project, ".ai", "projects", "x")
        self.assertEqual(paths.definition_dir("x"), folder)
        self.assertEqual(paths.state_path("x"), os.path.join(folder, "state.json"))
        self.assertEqual(paths.active_path(), os.path.join(self.project, ".ai", "project-active.json"))

    def test_a_global_projects_dir_outside_the_repository(self):
        self.write_global("projects:\n  dir: ../shared-defs\n")
        paths = self.locate()
        shared = os.path.normpath(os.path.join(self.project, "..", "shared-defs"))
        self.assertEqual((paths.projects_dir, paths.projects_origin), (shared, "global"))
        self.assertFalse(paths.definitions_committed)
        self.definition(paths)
        self.assertTrue(os.path.isfile(os.path.join(shared, "p", "tasks", "t.md")))
        self.assertEqual(sorted(store.load_project(paths, "p").tasks), ["t"])
        # A link under it is still refused.
        self.link(os.path.join(shared, "q"), os.path.join(self.tmp, "elsewhere"))
        project = store.load_project(paths, "q")
        self.assertIn("reached through a link", project.unreadable[0].reason)
        self.assertNotIn(self.tmp, project.unreadable[0].reason)
        with self.assertRaises(ProjectError):
            store.write_project(paths, "q", "Q")
        self.assertEqual(os.listdir(os.path.join(self.tmp, "elsewhere")), [])

    def test_a_real_path_that_escapes_names_no_absolute_path(self):
        base = os.path.join(self.tmp, "base")
        os.makedirs(base)
        self.link(os.path.join(base, "q"), os.path.join(self.tmp, "elsewhere"))
        with mock.patch.object(ws, "linked_on_path", return_value=False):
            with self.assertRaises(ProjectError) as raised:
                store._contained(base, ["q", "x"])
        self.assertIn("reached through a link", str(raised.exception))
        self.assertNotIn(self.tmp, str(raised.exception))

    def test_a_projects_dir_that_climbs_and_returns_is_inside(self):
        """``docs/../defs`` is ``defs``: it takes the in-repository row, links on it included."""
        paths = self.paths(projects_origin="global", projects_value="docs/../defs")
        self.assertTrue(paths.definitions_committed)
        self.assertEqual(paths.definition_dir("p"), os.path.join(self.project, "defs", "p"))
        self.link(os.path.join(self.project, "defs"), os.path.join(self.tmp, "elsewhere"))
        for call in (lambda: paths.definition_dir("p"), lambda: paths.task_file("p", "t")):
            with self.assertRaises(ProjectError):
                call()
        with self.assertRaises(ProjectError):
            store.write_project(paths, "p", "P")
        self.assertEqual(os.listdir(os.path.join(self.tmp, "elsewhere")), [])
        self.assertFalse(
            self.paths(projects_origin="global", projects_value="docs/../../x").definitions_committed
        )

    def test_a_workspace_that_climbs_and_returns_works(self):
        paths = self.paths(workspace_origin="project", workspace_value="a/../b")
        self.assertEqual(
            paths.state_path("x"), os.path.join(self.project, "b", "projects", "x", "state.json")
        )
        self.assertEqual(paths.active_path(), os.path.join(self.project, "b", "project-active.json"))
        self.definition(paths)
        store.update_state(paths, "p", lambda state: None)
        self.assertTrue(os.path.isfile(os.path.join(self.project, "b", "projects", "p", "state.json")))

    def test_a_climb_after_a_link_is_refused(self):
        if os.name == "nt":
            self.skipTest("Windows settles .. in the text before it follows a link")
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(outside, "x"))
        link = os.path.join(self.project, "a")
        try:
            make_dir_link(link, os.path.join(outside, "x"))
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        paths = self.paths(workspace_origin="project", workspace_value="a/../b")
        with self.assertRaisesRegex(ProjectError, "leads through a link"):
            paths.state_path("p")
        self.assertFalse(os.path.exists(os.path.join(self.project, "b")))
        self.assertFalse(os.path.exists(os.path.join(outside, "b")))

    def test_values_that_cannot_be_checked_are_refused(self):
        """The guards against a path a branch supplies."""
        for value in (".", "..", "a/../..", "x\0y", "/abs"):
            with self.subTest(workspace=value):
                paths = self.paths(workspace_origin="project", workspace_value=value)
                for call in (
                    partial(paths.state_path, "p"),
                    paths.local_root,
                    paths.active_path,
                    partial(paths.project_file, "p"),
                ):
                    with self.assertRaises(ProjectError) as caught:
                        call()
                    self.assertIn("cannot be checked", str(caught.exception))
        for value in ("../x", "..", "a/../../x", os.path.join(self.tmp, "abs")):
            with self.subTest(projects=value):
                paths = self.paths(projects_origin="project", projects_value=value)
                for call in (paths.definitions_root, partial(paths.task_file, "p", "t")):
                    with self.assertRaises(ProjectError) as caught:
                        call()
                    self.assertIn("projects.dir", str(caught.exception))

    def test_refused_ids_create_nothing(self):
        paths = self.locate()
        before = self.tree()
        calls = (
            lambda bad: store.load_project(paths, bad),
            lambda bad: store.read_state(paths, bad),
            lambda bad: store.update_state(paths, bad, lambda state: None),
            lambda bad: store.write_project(paths, bad, "T"),
            lambda bad: store.write_task(paths, bad, "t", "T"),
            lambda bad: store.write_task(paths, "p", bad, "T"),
            lambda bad: store.write_active(paths, {"project": bad, "task": "t", "workflow": None}),
            lambda bad: paths.definition_dir(bad),
        )
        for bad in ("../x", "/abs", "C:x", "..", "a/b"):
            for index, call in enumerate(calls):
                with self.subTest(bad=bad, call=index):
                    with self.assertRaises(ProjectError):
                        call(bad)
        self.assertEqual(self.tree(), before)


class TestWithin(unittest.TestCase):
    def test_a_sibling_with_a_longer_name_is_outside(self):
        base = os.path.join(os.sep, "r", "repo")
        self.assertFalse(config_trust.within(base, os.path.join(os.sep, "r", "repo-evil")))
        self.assertTrue(config_trust.within(base, os.path.join(base, "x")))
        self.assertTrue(config_trust.within(base, base))

    def test_another_drive_is_outside(self):
        with mock.patch.object(os.path, "commonpath", side_effect=ValueError("drives")):
            self.assertFalse(config_trust.within("C:\\r", "D:\\r"))


class TestContainment(_Case):
    """Decision 6: every row of the table, with links reported by a patched ``is_link``."""

    def rows(self) -> Dict[str, Paths]:
        shared = os.path.join(self.tmp, "shared-absolute")
        return {
            "committed": self.paths(projects_origin="project", projects_value="docs/p"),
            "climbing": self.paths(projects_origin="global", projects_value="../shared"),
            "absolute": self.paths(projects_origin="global", projects_value=shared),
            "project workspace": self.paths(workspace_origin="project", workspace_value="inner"),
            "global workspace": self.paths(workspace_origin="global"),
        }

    def linked_at(self, target: str):
        original = ws.is_link
        wanted = os.path.normcase(target)

        def fake(path: str) -> bool:
            return os.path.normcase(path) == wanted or original(path)

        return mock.patch.object(ws, "is_link", fake)

    def test_a_link_on_a_definition_path(self):
        for row, paths in self.rows().items():
            for step in ("dir", "tasks", "file"):
                with self.subTest(row=row, step=step):
                    task_file = self.definition(paths, "p")
                    target = {
                        "dir": paths.definition_dir("p"),
                        "tasks": paths.tasks_dir("p"),
                        "file": task_file,
                    }[step]
                    before = self.read_bytes(task_file)
                    with self.linked_at(target):
                        project = store.load_project(paths, "p")
                        self.assertNotIn("t", project.tasks)
                        self.assertTrue(any("reached through a link" in u.reason for u in project.unreadable))
                        with self.assertRaises(ProjectError):
                            store.write_task(paths, "p", "t", "Changed", expected=before)
                        if step != "file":  # a link on t.md alone leaves the other names usable
                            with self.assertRaises(ProjectError):
                                store.write_task(paths, "p", "n", "New")
                    self.assertEqual(self.read_bytes(task_file), before)
                    self.assertFalse(os.path.exists(os.path.join(os.path.dirname(task_file), "n.md")))

    def test_a_link_on_a_workspace_path(self):
        for row, paths in self.rows().items():
            for step in ("dir", "file", "active"):
                with self.subTest(row=row, step=step):
                    self.definition(paths, "p")
                    store.update_state(paths, "p", lambda state: None)
                    state = paths.state_path("p")
                    before = self.read_bytes(state)
                    target = {"dir": paths.state_dir("p"), "file": state, "active": paths.active_path()}[step]
                    with self.linked_at(target):
                        if step == "active":
                            self.assertIn("reached through a link", store.read_active(paths).problem)
                            with self.assertRaises(ProjectError):
                                store.write_active(paths, {"project": "p", "task": "t", "workflow": None})
                        else:
                            self.assertIn("reached through a link", store.read_state(paths, "p").problem)
                            with self.assertRaises(ProjectError):
                                store.update_state(paths, "p", lambda data: None)
                    self.assertEqual(self.read_bytes(state), before)
                    self.assertFalse(os.path.exists(paths.active_path()))

    def test_a_real_path_outside_without_a_link(self):
        """The ``realpath`` half of ``_contained`` on its own."""
        paths = self.paths()
        task_file = self.definition(paths)
        before = self.read_bytes(task_file)
        original = os.path.realpath
        elsewhere = os.path.join(self.tmp, "elsewhere")
        marker = os.path.normcase(os.path.join(".ai", "projects", "p", "tasks"))

        def fake(path, *args, **kwargs):
            if marker in os.path.normcase(str(path)):
                return os.path.join(elsewhere, os.path.basename(str(path)))
            return original(path, *args, **kwargs)

        with mock.patch.object(os.path, "realpath", fake):
            self.assertNotIn("t", store.load_project(paths, "p").tasks)
            with self.assertRaises(ProjectError):
                store.write_task(paths, "p", "t", "Changed", expected=before)
        self.assertEqual(self.read_bytes(task_file), before)

    def armed_after_lock(self):
        """``is_link`` true for every path from the moment a lock is taken."""
        armed = threading.Event()
        original_enter = ws.file_lock.__enter__
        original_is_link = ws.is_link

        def enter(lock):
            armed.set()
            return original_enter(lock)

        def is_link(path):
            return armed.is_set() or original_is_link(path)

        return (
            armed,
            mock.patch.object(ws.file_lock, "__enter__", enter),
            mock.patch.object(ws, "is_link", is_link),
        )

    def test_the_check_is_made_again_inside_the_lock(self):
        paths = self.paths()
        self.definition(paths)
        store.update_state(paths, "p", lambda state: None)
        state = paths.state_path("p")
        before = self.read_bytes(state)
        calls = (
            ("write_task", lambda: store.write_task(paths, "p", "n", "N"), paths.task_file("p", "n")),
            ("update_state", lambda: store.update_state(paths, "p", lambda data: None), state),
            (
                "write_active",
                lambda: store.write_active(paths, {"project": "p", "task": "t", "workflow": None}),
                paths.active_path(),
            ),
        )
        for name, call, _target in calls:
            with self.subTest(call=name):
                armed, enter, is_link = self.armed_after_lock()
                with enter, is_link:
                    with self.assertRaises(ProjectError):
                        call()
                self.assertTrue(armed.is_set())
        self.assertFalse(os.path.exists(paths.task_file("p", "n")))
        self.assertEqual(self.read_bytes(state), before)
        self.assertFalse(os.path.exists(paths.active_path()))

    def test_a_real_link_under_the_project(self):
        paths = self.paths()
        self.definition(paths)
        elsewhere = os.path.join(self.tmp, "elsewhere")
        tasks = paths.tasks_dir("p")
        os.rename(tasks, tasks + "-moved")
        self.link(tasks, elsewhere)
        self.put(os.path.join(elsewhere, "x.md"), project_text("id: x\ntitle: X\n"))
        project = store.load_project(paths, "p")
        self.assertEqual(project.tasks, {})
        self.assertTrue(any("reached through a link" in u.reason for u in project.unreadable))
        with self.assertRaises(ProjectError):
            store.write_task(paths, "p", "n", "N")
        self.assertEqual(os.listdir(elsewhere), ["x.md"])
        # Nothing may be taken from what is absent: the folder could not be listed.
        self.assertEqual(project.status, "unreadable")

    def test_a_project_workspace_linked_out_after_loading(self):
        paths = self.paths(workspace_origin="project", workspace_value="inner")
        self.definition(paths)
        store.update_state(paths, "p", lambda state: None)
        before = self.read_bytes(paths.state_path("p"))
        with mock.patch.object(config_trust, "linked_outside", return_value=True):
            with self.assertRaises(ProjectError):
                store.update_state(paths, "p", lambda data: None)
            with self.assertRaises(ProjectError):
                store.write_active(paths, {"project": "p", "task": "t", "workflow": None})
        self.assertEqual(self.read_bytes(paths.state_path("p")), before)
        self.assertFalse(os.path.exists(paths.active_path()))

    def test_a_global_workspace_the_user_linked_still_works(self):
        elsewhere = os.path.join(self.tmp, "elsewhere-ai")
        self.link(os.path.join(self.project, ".ai"), elsewhere)
        paths = self.paths(workspace_origin="global")
        self.definition(paths)
        store.update_state(paths, "p", lambda state: None)
        store.write_active(paths, {"project": "p", "task": "t", "workflow": None})
        self.assertTrue(os.path.isfile(os.path.join(elsewhere, "projects", "p", "state.json")))
        self.assertTrue(os.path.isfile(os.path.join(elsewhere, "project-active.json")))

    def test_update_state_needs_a_definition_or_state(self):
        paths = self.paths()
        before = self.tree()
        with self.assertRaises(ProjectError):
            store.update_state(paths, "p", lambda state: None)
        self.assertEqual(self.tree(), before)


# --------------------------------------------------------------------------- state, locks and races


def record_workflow(task_id: str, n: int = 1):
    def mutate(state):
        entry = state["tasks"].setdefault(task_id, store.new_task_state())
        workflow = store.workflow_id("p", task_id, n)
        entry["workflows"].append({"id": workflow, "started_at": "2026-12-03T00:00:00Z", "current": True})

    return mutate


class TestState(_Case):
    def setUp(self):
        super().setUp()
        self.p = self.paths()
        self.definition(self.p)
        self.state = self.p.state_path("p")

    def test_round_trip_and_defaults(self):
        self.assertEqual(store.read_state(self.p, "p"), store.StateRead(store.default_state("p"), "", False))
        written = store.update_state(self.p, "p", record_workflow("t"))
        read = store.read_state(self.p, "p", ["t", "u"])
        self.assertEqual(read.problem, "")
        self.assertEqual(read.stored, frozenset(["t"]))
        self.assertEqual(read.data["tasks"]["t"], written["tasks"]["t"])
        self.assertEqual(read.data["tasks"]["u"], store.new_task_state())
        self.assertFalse(os.path.exists(self.state + ".lock"))

    def test_a_bad_result_url_is_not_written(self):
        store.update_state(self.p, "p", record_workflow("t"))
        before = self.read_bytes(self.state)

        def mutate(state):
            result = {"workflow": "p.t-1", "pr_url": "javascript:x", "copied_at": "2026-12-03T00:00:00Z"}
            state["tasks"]["t"]["results"].append(result)

        with self.assertRaises(ProjectError):
            store.update_state(self.p, "p", mutate)
        self.assertEqual(self.read_bytes(self.state), before)

        def good(state):
            result = {"workflow": "p.t-1", "pr_url": URL, "copied_at": "2026-12-03T00:00:00Z"}
            state["tasks"]["t"]["results"].append(result)

        store.update_state(self.p, "p", good)

    def test_broken_shapes(self):
        """(e) Read as the defaults and the problem; never rewritten."""
        valid = {"format": 0, "project": "p", "tasks": {}}
        task = store.new_task_state()
        cases = {
            "invalid JSON": "{",
            "a list": "[]",
            "no format": json.dumps({"project": "p", "tasks": {}}),
            "format 1": json.dumps(dict(valid, format=1)),
            "format true": json.dumps(dict(valid, format=True)),
            "another project": json.dumps(dict(valid, project="q")),
            "tasks a list": json.dumps(dict(valid, tasks=[])),
            "workflows not a list": json.dumps(dict(valid, tasks={"t": dict(task, workflows={})})),
            **{
                "a bad workflow id %s" % name: json.dumps(
                    dict(
                        valid,
                        tasks={"t": dict(task, workflows=[{"id": bad, "started_at": "", "current": True}])},
                    )
                )
                for name, bad in (("../x", "../x"), (".x", ".x"), ("of 65 characters", "w" * 65))
            },
            "a control character": json.dumps(dict(valid, note="\x1b")),
            "oversize": json.dumps(valid) + " " * store.STATE_CAP,
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                self.put(self.state, text)
                before = self.read_bytes(self.state)
                read = store.read_state(self.p, "p")
                self.assertEqual(read.data, store.default_state("p"))
                self.assertTrue(read.problem)
                self.assertIsNone(store.CONTROL.search(read.problem))
                with self.assertRaises(ProjectError):
                    store.update_state(self.p, "p", record_workflow("t"))
                self.assertEqual(self.read_bytes(self.state), before)

    def test_a_failing_mutate_changes_nothing(self):
        """(f)"""
        store.update_state(self.p, "p", record_workflow("t"))
        before = self.read_bytes(self.state)

        def mutate(state):
            state["tasks"].clear()
            raise RuntimeError("no")

        with self.assertRaises(RuntimeError):
            store.update_state(self.p, "p", mutate)
        self.assertEqual(self.read_bytes(self.state), before)
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.state)) if n.endswith(".part")], [])

    def interloper(self, path: str, content: bytes):
        """``current_bytes`` that writes ``content`` to ``path`` first: a writer landing before the move."""
        original = atomic_file.current_bytes

        def current(target):
            if os.path.normcase(target) == os.path.normcase(path):
                with open(path, "wb") as handle:
                    handle.write(content)
            return original(target)

        return mock.patch.object(atomic_file, "current_bytes", current)

    def test_a_write_between_the_read_and_the_move(self):
        """(a) and (c): a write landing under the lock is caught at the move."""
        store.update_state(self.p, "p", record_workflow("t"))
        other = b'{"format": 0, "project": "p", "tasks": {}, "updated_at": "1"}\n'
        with self.interloper(self.state, other):
            with self.assertRaises(atomic_file.Raced):
                store.update_state(self.p, "p", record_workflow("t", 2))
        self.assertEqual(self.read_bytes(self.state), other)
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.state)) if n.endswith(".part")], [])

    def test_a_lock_not_acquired_refuses_before_reading(self):
        store.update_state(self.p, "p", record_workflow("t"))
        before = self.read_bytes(self.state)
        with mock.patch.object(ws.file_lock, "__enter__", lambda lock: lock):
            with self.assertRaises(store.LockBusy):
                store.update_state(self.p, "p", record_workflow("t", 2))
        self.assertEqual(self.read_bytes(self.state), before)

    def test_a_write_between_the_read_and_the_move_of_the_active_record(self):
        """(b)"""
        store.write_active(self.p, {"project": "p", "task": "t", "workflow": None})
        path = self.p.active_path()
        other = json.dumps(
            {"format": 0, "project": "p", "task": "t", "workflow": None, "taken_at": "x"}
        ).encode()
        with self.interloper(path, other):
            with self.assertRaises(atomic_file.Raced):
                store.write_active(self.p, {"project": "p", "task": "t", "workflow": "p.t-1"})
        self.assertEqual(self.read_bytes(path), other)

    def test_two_threads(self):
        """(d) Both changes are kept: the second waits on the real lock."""
        store.write_task(self.p, "p", "u", "U")
        entered, b_asked = threading.Event(), threading.Event()
        errors: List[BaseException] = []
        b_saw: List[bool] = []
        original_enter = ws.file_lock.__enter__

        def enter(lock):
            # B is seen asking for the lock before it gets, or does not get, it.
            if threading.current_thread().name == "b":
                b_asked.set()
            return original_enter(lock)

        def mutate_a(state):
            record_workflow("t")(state)
            entered.set()
            # Hold the lock until B has asked for it, then a while longer: B
            # reads the state at once if nothing makes it wait.
            b_asked.wait(5)
            time.sleep(0.3)

        def mutate_b(state):
            b_saw.append("t" in state["tasks"])  # A's change, read from the file A wrote
            record_workflow("u")(state)

        def run(mutate):
            try:
                store.update_state(self.p, "p", mutate)
            except BaseException as exc:  # reported below
                errors.append(exc)

        with mock.patch.object(ws.file_lock, "__enter__", enter):
            a = threading.Thread(target=run, args=(mutate_a,), name="a")
            a.start()
            self.assertTrue(entered.wait(5))
            b = threading.Thread(target=run, args=(mutate_b,), name="b")
            b.start()
            a.join(10)
            b.join(10)
        self.assertTrue(b_asked.is_set())
        self.assertEqual(errors, [])
        self.assertEqual(b_saw, [True])  # B ran after A had written
        read = store.read_state(self.p, "p")
        self.assertEqual(read.problem, "")
        self.assertEqual(sorted(read.stored), ["t", "u"])

    def test_mutate_can_return_a_new_state(self):
        def fresh(state):
            new = store.default_state("p")
            new["tasks"]["t"] = store.new_task_state()
            return new

        written = store.update_state(self.p, "p", fresh)
        self.assertEqual(sorted(written["tasks"]), ["t"])
        self.assertIn("updated_at", written)
        self.assertEqual(sorted(store.read_state(self.p, "p").stored), ["t"])
        before = self.read_bytes(self.state)
        with self.assertRaises(ProjectError):
            store.update_state(self.p, "p", lambda state: {"format": 0, "project": "q", "tasks": {}})
        self.assertEqual(self.read_bytes(self.state), before)

    def test_a_write_larger_than_the_cap_is_refused(self):
        """What is written must be readable again."""
        store.update_state(self.p, "p", record_workflow("t"))
        before = self.read_bytes(self.state)

        def note(state):
            state["note"] = "n" * store.STATE_CAP

        with self.assertRaises(ProjectError) as caught:
            store.update_state(self.p, "p", note)
        self.assertIn("larger than", str(caught.exception))
        self.assertEqual(self.read_bytes(self.state), before)
        self.assertEqual(store.read_state(self.p, "p").problem, "")
        store.write_active(self.p, {"project": "p", "task": "t", "workflow": None})
        before = self.read_bytes(self.p.active_path())
        with self.assertRaises(ProjectError):
            store.write_active(
                self.p, {"project": "p", "task": "t", "workflow": None, "note": "n" * store.STATE_CAP}
            )
        self.assertEqual(self.read_bytes(self.p.active_path()), before)

    def test_the_active_record(self):
        self.assertEqual(store.read_active(self.p), store.ActiveRead(None, ""))
        store.write_active(self.p, {"project": "p", "task": "t", "workflow": "p.t-1"})
        record = store.read_active(self.p).record
        self.assertEqual((record or {}).get("workflow"), "p.t-1")
        for bad in ("a b", ".x", "w" * 65):
            with self.subTest(workflow=bad):
                with self.assertRaises(ProjectError):
                    store.write_active(self.p, {"project": "p", "task": "t", "workflow": bad})
        store.write_active(self.p, None)
        self.assertFalse(os.path.exists(self.p.active_path()))
        self.put(self.p.active_path(), "[]")
        self.assertTrue(store.read_active(self.p).problem)
        with self.assertRaises(ProjectError):
            store.write_active(self.p, None)
        self.assertEqual(self.read_bytes(self.p.active_path()), b"[]")


# --------------------------------------------------------------------------- #436: results, active record


def state_with(task: Dict[str, Any]) -> Dict[str, Any]:
    entry = store.new_task_state()
    entry.update(task)
    return {"format": 0, "project": "p", "tasks": {"t": entry}}


def a_result(**changes: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {"workflow": "p.t-1", "pr_url": None, "copied_at": "2026-12-03T00:00:00Z"}
    result.update(changes)
    return result


class TestWorkflowRef(unittest.TestCase):
    def test_every_id_valid_before_still_is(self):
        for value in ("p.t-1", "a.b.c-0", "a.fix-x-2", store.workflow_id("p" * 29, "t" * 30, 999)):
            with self.subTest(value=value):
                self.assertEqual(store.workflow_ref_problem(value), "")

    def test_a_hand_started_id_is_kept_everywhere(self):
        entry = {"id": "issue-436", "started_at": "2026-12-03T00:00:00Z", "current": True}
        self.assertEqual(store.validate_state(state_with({"workflows": [entry]}), "p"), "")
        self.assertEqual(
            store.validate_state(state_with({"results": [a_result(workflow="issue-436")]}), "p"), ""
        )
        active = {"format": 0, "project": "p", "task": "t", "workflow": "issue-436", "taken_at": "x"}
        self.assertEqual(store.validate_active(active), "")

    def test_refused(self):
        for value in ("../x", ".x", "a b", "w" * 65, " x", "x\n", "", None, 5):
            with self.subTest(value=value):
                self.assertIn("is not a valid workflow id", store.workflow_ref_problem(value))
                entry = {"id": value, "started_at": "x", "current": True}
                self.assertTrue(store.validate_state(state_with({"workflows": [entry]}), "p"))
                self.assertTrue(
                    store.validate_state(state_with({"results": [a_result(workflow=value)]}), "p")
                )

    def test_a_claim_must_be_text(self):
        active = {"format": 0, "project": "p", "task": "t", "workflow": None, "taken_at": "x", "claim": 5}
        self.assertEqual(store.validate_active(active), "claim must be text")
        active["claim"] = "abc"
        self.assertEqual(store.validate_active(active), "")


class TestResultFields(unittest.TestCase):
    def test_every_key_null_is_accepted(self):
        result = a_result(
            summary=None,
            summary_author=None,
            changed_files=None,
            changed_files_total=None,
            tokens=None,
            findings=None,
        )
        self.assertEqual(store.validate_state(state_with({"results": [result]}), "p"), "")

    def test_every_key_filled_is_accepted(self):
        result = a_result(
            pr_url=URL,
            tree="a" * 40,
            summary="done",
            summary_author="model",
            changed_files=["a.py"],
            changed_files_total=1,
            tokens={"input": 3, "cost_usd": 0.5, "complete": True},
            findings={"accepted": 1, "rejected": 0, "other": 2},
        )
        self.assertEqual(store.validate_state(state_with({"results": [result]}), "p"), "")

    def test_each_key_wrong_is_refused(self):
        cases = {
            "pr_url": "javascript:x",
            "tree": "xyz",
            "summary_author": "human",
            "summary": "s" * (store.SUMMARY_MAX + 1),
            "changed_files": ["a"] * (store.CHANGED_FILES_MAX + 1),
            "changed_files_total": "3",
            "tokens": {"input": "3"},
            "findings": {"accepted": 1.5},
        }
        for key, value in cases.items():
            with self.subTest(key=key):
                problem = store.validate_state(state_with({"results": [a_result(**{key: value})]}), "p")
                self.assertTrue(problem)
        for value in (5, ["a", 5]):
            with self.subTest(changed_files=value):
                self.assertTrue(
                    store.validate_state(state_with({"results": [a_result(changed_files=value)]}), "p")
                )

    def test_result_run_time_validated(self):
        def problem_of(**extra: Any) -> str:
            return store.validate_state(state_with({"results": [a_result(**extra)]}), "p")

        self.assertEqual(problem_of(), "")
        for value in (None, {"seconds": 0, "complete": True}, {"seconds": 12.5, "complete": False}):
            with self.subTest(value=value):
                self.assertEqual(problem_of(run_time=value), "")
        wrong = (
            5,
            [],
            {"seconds": -1, "complete": True},
            {"seconds": "3", "complete": True},
            {"seconds": True, "complete": True},
            {"seconds": float("inf"), "complete": True},
            {"seconds": float("nan"), "complete": True},
            {"seconds": 3, "complete": "yes"},
            {"seconds": 3},
            {"complete": True},
        )
        for value in wrong:
            with self.subTest(value=value):
                self.assertIn("run_time", problem_of(run_time=value))

    def test_result_reviewer_runs_validated(self):
        def problem_of(**extra: Any) -> str:
            return store.validate_state(state_with({"results": [a_result(**extra)]}), "p")

        row = {"stage": "review", "role": "general", "runs": 2, "ids": ["a", "b"]}
        for value in (
            None,
            {"entries": [], "complete": True},
            {"entries": [row, dict(row, stage="design_review", ids=[])], "complete": False},
        ):
            with self.subTest(value=value):
                self.assertEqual(problem_of(reviewer_runs=value), "")
        wrong = (
            5,
            [],
            {"entries": [row]},
            {"entries": [row], "complete": "yes"},
            {"entries": {}, "complete": True},
            {"entries": ["row"], "complete": True},
            {"entries": [dict(row, stage="build")], "complete": True},
            {"entries": [dict(row, role="")], "complete": True},
            {"entries": [dict(row, role=3)], "complete": True},
            {"entries": [dict(row, runs=0)], "complete": True},
            {"entries": [dict(row, runs=True)], "complete": True},
            {"entries": [dict(row, ids=["a", 5])], "complete": True},
            {"entries": [dict(row, ids="a")], "complete": True},
        )
        for value in wrong:
            with self.subTest(value=value):
                self.assertIn("reviewer_runs", problem_of(reviewer_runs=value))

    def test_base_commit(self):
        for value in (None, "a" * 40, "b" * 64):
            with self.subTest(value=value):
                self.assertEqual(store.validate_state(state_with({"base_commit": value}), "p"), "")
        self.assertEqual(store.validate_state(state_with({}), "p"), "")
        for value in ("HEAD", "A" * 40, "a" * 39, 5):
            with self.subTest(value=value):
                self.assertIn("base_commit", store.validate_state(state_with({"base_commit": value}), "p"))


_ROW = {"stage": "review", "role": "general", "runs": 2, "ids": ["a", "b"]}


class TestReviewerRowOk(unittest.TestCase):
    def test_a_row_as_reviewer_rows_writes_it(self):
        self.assertTrue(store.reviewer_row_ok(_ROW))
        self.assertTrue(store.reviewer_row_ok(dict(_ROW, stage="design_review", ids=[])))

    def test_a_malformed_row_is_not(self):
        for row in (
            "row",
            None,
            dict(_ROW, stage="build"),
            dict(_ROW, role=""),
            dict(_ROW, role=3),
            dict(_ROW, runs=0),
            dict(_ROW, runs=True),
            dict(_ROW, ids="a"),
            dict(_ROW, ids=["a", 5]),
        ):
            with self.subTest(row=row):
                self.assertFalse(store.reviewer_row_ok(row))


class TestJsonOf(unittest.TestCase):
    def test_a_mapping_is_read(self):
        self.assertEqual(store.json_of(b'{"a": 1}'), ({"a": 1}, ""))

    def test_bytes_that_are_not_utf_8_are_not_json(self):
        self.assertEqual(store.json_of(b'{"a": "\xff"}'), (None, store.NOT_JSON))

    def test_nesting_too_deep_to_parse_is_not_json(self):
        self.assertEqual(store.json_of(b"[" * 200000 + b"]" * 200000), (None, store.NOT_JSON))

    def test_a_list_is_not_a_mapping_unless_any_shape_is_asked_for(self):
        self.assertEqual(store.json_of(b"[1]"), (None, store.NOT_MAPPING))
        self.assertEqual(store.json_of(b"[1]", mapping=False), ([1], ""))

    def test_the_problems_read_after_the_callers_name(self):
        self.assertEqual(store.NOT_JSON, "is not valid JSON")
        self.assertEqual(store.NOT_MAPPING, "is not a mapping")


class TestPrUrl(unittest.TestCase):
    def test_each_refusal_has_its_own_message(self):
        cases = {
            "https://u:p@host/x": "carries user info",
            "ftp://host/x": "is not http or https",
            "https://host/pull/1?token=abc": "has a query",
            "https://host/pull/1?": "has a query",
            "https://host/pull/1#frag": "has a fragment",
            "https://host/ghp_" + "a" * 36: "looks like it holds a credential",
        }
        for url, fragment in cases.items():
            with self.subTest(url=url):
                self.assertIn(fragment, store.pr_url_problem(url))
        self.assertNotIn("a" * 36, store.pr_url_problem("https://host/ghp_" + "a" * 36))

    def test_a_refusal_never_quotes_a_secret(self):
        secret = "s3cr3t" + "x" * 30
        for url in (
            "https://h/p?access_token=%s" % secret,
            "https://h/p#access_token=%s" % secret,
            "https://user:%s@h/p" % secret,
            "https://%s@h/p" % secret,
            "https://h/p?x=1&token=%s#frag" % secret,
        ):
            with self.subTest(url=url):
                self.assertNotIn(secret, store.pr_url_problem(url))

    def test_a_refusal_never_quotes_a_secret_from_any_check(self):
        secret = "s3cr3t" + "x" * 30
        for url in (
            "https://user:%s@h/p " % secret,
            "ftp://user:%s@h/p" % secret,
            "ftp://h/p?token=%s" % secret,
            "https://h/p?access_token=%s x" % secret,
            "https://user:%s@[broken/p" % secret,
            "https://user:%s@[::1/p" % secret,
            "http://[::1/p?token=%s" % secret,
            "https:///p?token=%s" % secret,
            "https://u:%s@h/" % secret,
        ):
            with self.subTest(url=url):
                for check in (store.check_result_url, store.pr_url_problem):
                    problem = check(url)
                    self.assertTrue(problem)
                    self.assertNotIn(secret, problem)

    def test_a_plain_url_passes(self):
        self.assertEqual(store.pr_url_problem("https://host/o/r/pull/1"), "")
        # ``check_result_url`` itself still takes a query.
        self.assertEqual(store.check_result_url("https://host/pull/1?token=abc"), "")


class TestReadContained(_Case):
    def test_a_file_within_the_cap(self):
        self.put(os.path.join(self.project, "d", "f.json"), b"12345")
        self.assertEqual(store.read_contained(self.project, ["d", "f.json"], 5), b"12345")
        self.assertIsNone(store.read_contained(self.project, ["d", "missing.json"], 5))

    def test_a_file_over_the_cap(self):
        self.put(os.path.join(self.project, "d", "f.json"), b"123456")
        with self.assertRaises(ProjectError) as caught:
            store.read_contained(self.project, ["d", "f.json"], 5)
        self.assertIn("larger than 5 bytes", str(caught.exception))

    def test_a_directory_is_not_a_regular_file(self):
        os.makedirs(os.path.join(self.project, "d", "f.json"))
        with self.assertRaises(ProjectError):
            store.read_contained(self.project, ["d", "f.json"], 5)

    def test_a_linked_folder_is_refused(self):
        """A junction on Windows, a symlink elsewhere."""
        target = os.path.join(self.tmp, "elsewhere")
        self.put(os.path.join(target, "f.json"), b"{}")
        self.link(os.path.join(self.project, "d"), target)
        with self.assertRaises(ProjectError) as caught:
            store.read_contained(self.project, ["d", "f.json"], 100)
        self.assertIn("reached through a link", str(caught.exception))

    def test_a_linked_file_is_refused(self):
        target = self.put(os.path.join(self.tmp, "elsewhere.json"), b"{}")
        link = os.path.join(self.project, "d", "f.json")
        os.makedirs(os.path.dirname(link))
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("cannot make a file symlink here: %s" % exc)
        with self.assertRaises(ProjectError):
            store.read_contained(self.project, ["d", "f.json"], 100)


def link_state(paths: Paths, workflow: str) -> None:
    """``state.json`` linking ``workflow`` as task ``t``'s only current workflow."""

    def mutate(state):
        entry = state["tasks"].setdefault("t", store.new_task_state())
        entry["workflows"] = [{"id": workflow, "started_at": "2026-12-03T00:00:00Z", "current": True}]

    store.update_state(paths, "p", mutate)


class TestTakingTheActiveRecord(_Case):
    def setUp(self):
        super().setUp()
        self.p = self.paths()
        self.definition(self.p)
        store.write_task(self.p, "p", "u", "U")
        self.active = self.p.active_path()

    def take(self, workflow: str = "p.t-1", task: str = "t") -> store.ActiveTaken:
        return store.take_active(self.p, {"project": "p", "task": task, "workflow": workflow})

    def record(self) -> Dict[str, Any]:
        record = store.read_active(self.p).record
        if record is None:
            raise AssertionError("no active record")
        return record

    def test_take_when_empty(self):
        taken = self.take()
        self.assertIsNone(taken.previous)
        record = self.record()
        self.assertEqual((record["workflow"], record["claim"]), ("p.t-1", taken.claim))
        self.assertFalse(os.path.exists(self.active + ".lock"))

    def test_take_when_the_same_task_holds_it(self):
        first = self.take()
        second = self.take("p.t-2")
        self.assertNotEqual(first.claim, second.claim)
        self.assertEqual((second.previous or {}).get("claim"), first.claim)
        self.assertEqual(self.record()["workflow"], "p.t-2")

    def test_another_task_holds_it(self):
        self.take()
        before = self.read_bytes(self.active)
        with self.assertRaises(store.ActiveHeld) as caught:
            self.take("p.u-1", task="u")
        self.assertIn("p/t", str(caught.exception))
        self.assertEqual(caught.exception.record["task"], "t")
        self.assertEqual(self.read_bytes(self.active), before)

    def test_an_unreadable_file_is_left_as_it_is(self):
        self.put(self.active, "[]")
        with self.assertRaises(ProjectError) as caught:
            self.take()
        self.assertIn("left as it is", str(caught.exception))
        self.assertEqual(self.read_bytes(self.active), b"[]")
        with self.assertRaises(ProjectError):
            store.release_active(self.p, "p", "t")
        self.assertEqual(self.read_bytes(self.active), b"[]")

    def test_release(self):
        self.assertEqual(store.release_active(self.p, "p", "t"), "not-held")
        self.take()
        before = self.read_bytes(self.active)
        self.assertEqual(store.release_active(self.p, "p", "u"), "not-held")
        self.assertEqual(self.read_bytes(self.active), before)
        self.assertEqual(store.release_active(self.p, "p", "t"), "released")
        self.assertFalse(os.path.exists(self.active))

    def test_two_takes_in_the_same_second_differ(self):
        with mock.patch.object(ws, "utcnow", lambda: "2026-12-03T00:00:00Z"):
            first = self.take()
            first_bytes = self.read_bytes(self.active)
            second = self.take()
        self.assertNotEqual(first.claim, second.claim)
        self.assertNotEqual(first_bytes, self.read_bytes(self.active))

    def test_undo_after_another_holder_rewrote_it(self):
        taken = self.take()
        store.write_active(self.p, {"project": "p", "task": "u", "workflow": "p.u-1"})
        before = self.read_bytes(self.active)
        self.assertFalse(store.undo_active(self.p, taken))
        self.assertEqual(self.read_bytes(self.active), before)

    def test_undo_of_the_only_take_removes_it(self):
        taken = self.take()
        self.assertTrue(store.undo_active(self.p, taken))
        self.assertFalse(os.path.exists(self.active))
        self.assertFalse(store.undo_active(self.p, taken))

    def test_s1_b_undoes_and_a_is_restored(self):
        a = self.take("p.t-1")
        b = self.take("p.t-2")
        link_state(self.p, "p.t-1")
        self.assertTrue(store.undo_active(self.p, b))
        record = self.record()
        self.assertEqual((record["workflow"], record["claim"]), ("p.t-1", a.claim))

    def test_s2_a_undoes_after_b_took(self):
        a = self.take("p.t-1")
        self.take("p.t-2")
        self.assertFalse(store.undo_active(self.p, a))
        self.assertEqual(self.record()["workflow"], "p.t-2")

    def test_s3_both_fail(self):
        a = self.take("p.t-1")
        b = self.take("p.t-2")
        self.assertFalse(store.undo_active(self.p, a))
        self.assertTrue(store.undo_active(self.p, b))
        self.assertFalse(os.path.exists(self.active))

    def test_a_lock_not_acquired_refuses(self):
        taken = self.take()
        before = self.read_bytes(self.active)
        calls = {
            "take_active": lambda: self.take("p.t-2"),
            "undo_active": lambda: store.undo_active(self.p, taken),
            "release_active": lambda: store.release_active(self.p, "p", "t"),
        }
        with mock.patch.object(ws.file_lock, "__enter__", lambda lock: lock):
            for name, call in calls.items():
                with self.subTest(call=name):
                    with self.assertRaises(store.LockBusy) as caught:
                        call()
                    self.assertIn("project-active.json.lock", str(caught.exception))
                    self.assertEqual(self.read_bytes(self.active), before)
            with self.subTest(call="links_lock"):
                with self.assertRaises(store.LockBusy) as caught:
                    with store.links_lock(self.p):
                        self.fail("entered without the lock")
                self.assertIn("links.lock", str(caught.exception))

    def test_links_lock(self):
        lock = os.path.join(self.p.local_root(), "links.lock")
        with store.links_lock(self.p):
            self.assertTrue(os.path.exists(lock))
        self.assertFalse(os.path.exists(lock))


# --------------------------------------------------------------------------- nothing created, git-ignored


class TestNothingCreated(_Case):
    def test_reading_with_no_projects_creates_nothing(self):
        paths = self.paths()
        before = self.tree()
        self.assertEqual(store.list_projects(paths), [])
        self.assertEqual(store.load_project(paths, "p").status, "missing")
        self.assertEqual(store.read_state(paths, "p").problem, "")
        self.assertEqual(store.read_active(paths), store.ActiveRead(None, ""))
        self.assertEqual(self.tree(), before)


@unittest.skipUnless(has_git(), "git is required")
class TestGitIgnored(_Case):
    def porcelain(self) -> str:
        return self.git("status", "--porcelain").stdout

    def test_without_the_ignore_file_the_test_would_fail(self):
        self.init_git_repo()
        paths = self.paths()
        os.makedirs(os.path.join(self.project, ".ai", "projects", "p"))
        with mock.patch.object(ws, "ensure_ignore", lambda container: None):
            store.update_state(paths, "p", lambda state: None)
        self.assertIn(".ai/", self.porcelain())

    def test_local_files_are_ignored(self):
        self.init_git_repo()
        paths = self.paths()
        store.write_task(paths, "p", "t", "T")
        store.update_state(paths, "p", record_workflow("t"))
        store.write_active(paths, {"project": "p", "task": "t", "workflow": "p.t-1"})
        self.assertEqual(self.porcelain(), "")

    def test_committed_definitions_show_and_the_state_does_not(self):
        self.init_git_repo()
        paths = self.paths(projects_origin="project", projects_value="docs/p")
        store.write_project(paths, "p", "P")
        store.write_task(paths, "p", "t", "T")
        store.update_state(paths, "p", record_workflow("t"))
        store.write_active(paths, {"project": "p", "task": "t", "workflow": "p.t-1"})
        status = self.porcelain()
        self.assertIn("docs/", status)
        self.assertNotIn(".ai", status)
        self.assertTrue(os.path.isfile(os.path.join(self.project, "docs", "p", "p", "project.md")))
        self.assertTrue(os.path.isfile(paths.state_path("p")))

    def test_an_existing_ignore_file_is_left_alone(self):
        self.init_git_repo()
        paths = self.paths()
        mine = b"# mine\n!keep\n"
        self.put(os.path.join(self.project, ".ai", ".gitignore"), mine)
        store.write_task(paths, "p", "t", "T")
        store.update_state(paths, "p", record_workflow("t"))
        self.assertEqual(self.read_bytes(os.path.join(self.project, ".ai", ".gitignore")), mine)


if __name__ == "__main__":
    unittest.main()
