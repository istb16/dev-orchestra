"""Drift between a Project's definition and its local state (#434)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Optional

from helpers import IsolatedCase, make_dir_link, remove_link

from orchestrator import project_drift as drift
from orchestrator import project_state as state_mod
from orchestrator import project_store as store
from orchestrator.project_store import Paths

STAMP = "2026-12-03T00:00:00Z"
EARLIER = "2026-12-02T00:00:00Z"
LATER = "2026-12-04T00:00:00Z"


class _Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.p = self.paths()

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

    def tasks(self, paths: Paths, **depends: Iterable[str]) -> None:
        if not os.path.exists(paths.project_file("p")):
            store.write_project(paths, "p", "P")
        for task_id, deps in depends.items():
            store.write_task(paths, "p", task_id.replace("_", "."), task_id, depends_on=deps)

    def link_workflow(
        self,
        paths: Paths,
        task_id: str,
        n: int = 1,
        current: bool = True,
        reported_at: str = "",
        reserved: bool = False,
    ) -> str:
        """Link a workflow entry: ``reserved`` as ``project task start`` writes it, else as ``link`` does."""
        workflow = store.workflow_id("p", task_id, n)

        def mutate(state):
            entry = state["tasks"].setdefault(task_id, store.new_task_state())
            linked: Dict[str, Any] = {"id": workflow, "started_at": STAMP, "current": current}
            if reserved:
                linked["reserved"] = True
            if reported_at:
                linked["reported_at"] = reported_at
            entry["workflows"].append(linked)

        store.update_state(paths, "p", mutate)
        return workflow

    def decide(self, task_id: str, kind: str, at: str, paths: Optional[Paths] = None) -> None:
        def mutate(state):
            entry = state["tasks"].setdefault(task_id, store.new_task_state())
            entry["decision"] = {"kind": kind, "at": at}

        store.update_state(paths or self.p, "p", mutate)

    def candidates(self, paths: Optional[Paths] = None) -> Dict[str, str]:
        paths = paths or self.p
        project = store.load_project(paths, "p")
        return state_mod.not_started_candidates(project, store.read_state(paths, "p", project.tasks))

    def check_exempt(self, paths: Paths) -> List[drift.Drift]:
        """``check`` with the candidates passed, as ``project list`` and ``project show`` do."""
        project = store.load_project(paths, "p")
        state = store.read_state(paths, "p", project.tasks)
        exempt = state_mod.not_started_candidates(project, state)
        return drift.check(paths, project, state, drift.listed_workflows(paths), exempt=exempt)

    def make_workflow(self, paths: Paths, workflow: str) -> None:
        os.makedirs(os.path.join(paths.workspace, "workflows", workflow))

    def check(self, paths: Paths, project_id: str = "p", tasks: Iterable[str] = ()) -> List[drift.Drift]:
        project = store.load_project(paths, project_id)
        state = store.read_state(paths, project_id, tasks)
        return drift.check(paths, project, state, drift.listed_workflows(paths))

    def kinds(self, found: List[drift.Drift]) -> List[str]:
        for entry in found:
            self.assertTrue(entry.hint)
        return sorted(entry.kind for entry in found)


class TestDrift(_Case):
    def test_an_empty_project_has_none(self):
        store.write_project(self.p, "p", "P")
        self.assertEqual(self.check(self.p), [])

    def test_missing_workflow(self):
        """A running task's unreported entry, linked after the decision, is exempt only when passed."""
        self.tasks(self.p, t=[])
        self.decide("t", "confirmed", EARLIER)
        workflow = self.link_workflow(self.p, "t", reserved=True)
        self.assertEqual(self.candidates(), {"t": workflow})
        self.assertEqual(self.check_exempt(self.p), [])
        [found] = self.check(self.p)
        self.assertEqual((found.kind, found.subject), (drift.MISSING_WORKFLOW, "t"))
        self.assertIn(workflow, found.message)
        self.make_workflow(self.p, workflow)
        self.assertEqual(self.check(self.p), [])

    def test_a_reported_entry_is_never_exempt(self):
        self.tasks(self.p, t=[])
        self.decide("t", "confirmed", EARLIER)
        self.link_workflow(self.p, "t", reported_at=STAMP, reserved=True)
        self.assertEqual(self.candidates(), {})
        self.assertEqual(self.kinds(self.check_exempt(self.p)), [drift.MISSING_WORKFLOW])

    def test_a_workflow_attached_by_link_is_never_exempt(self):
        """Not reserved by ``start``: the workflow existed, so its folder going missing is drift."""
        self.tasks(self.p, t=[])
        self.decide("t", "confirmed", EARLIER)
        self.link_workflow(self.p, "t")
        self.assertEqual(self.candidates(), {})
        self.assertEqual(self.kinds(self.check_exempt(self.p)), [drift.MISSING_WORKFLOW])

    def test_a_missing_entry_that_is_not_current_beside_a_listed_current_one(self):
        self.tasks(self.p, t=[])
        self.decide("t", "confirmed", EARLIER)
        self.link_workflow(self.p, "t", 1, current=False)
        self.make_workflow(self.p, self.link_workflow(self.p, "t", 2))
        self.assertEqual(self.check_exempt(self.p), [])

    def test_two_entries_marked_current_both_missing(self):
        self.tasks(self.p, t=[])
        self.decide("t", "confirmed", EARLIER)
        first = self.link_workflow(self.p, "t", 1, reserved=True)
        last = self.link_workflow(self.p, "t", 2, reserved=True)
        self.assertEqual(self.candidates(), {"t": last})
        [found] = self.check_exempt(self.p)
        self.assertEqual(found.kind, drift.MISSING_WORKFLOW)
        self.assertIn(first, found.message)

    def test_a_current_entry_followed_by_one_not_current(self):
        self.tasks(self.p, t=[])
        self.decide("t", "confirmed", EARLIER)
        current = self.link_workflow(self.p, "t", 1, reserved=True)
        self.make_workflow(self.p, self.link_workflow(self.p, "t", 2, current=False))
        self.assertEqual(self.candidates(), {"t": current})
        self.assertEqual(self.check_exempt(self.p), [])

    def test_states_whose_missing_entry_stays_drift(self):
        cases = {
            "ready (entry before the decision)": ("confirmed", LATER, {}),
            "on-hold": ("held", EARLIER, {}),
            "sent back after the entry was linked": ("sent-back", LATER, {}),
        }
        for index, (name, (kind, at, extra)) in enumerate(cases.items()):
            with self.subTest(case=name):
                paths = self.paths(workspace_value="ws%d" % index)
                self.tasks(paths, t=[])
                self.decide("t", kind, at, paths=paths)
                self.link_workflow(paths, "t", reserved=True, **extra)
                self.assertEqual(self.candidates(paths), {})
                self.assertEqual(self.kinds(self.check_exempt(paths)), [drift.MISSING_WORKFLOW])

    def test_a_finished_task_does_not_need_its_workflow(self):
        """``project task start`` refuses a done or a rejected task, so no hint may send the user there."""
        for index, kind in enumerate(("accepted", "rejected")):
            with self.subTest(kind=kind):
                paths = self.paths(workspace_value="ws%d" % index)
                self.tasks(paths, t=[])
                self.link_workflow(paths, "t", reported_at=STAMP)
                self.assertEqual(self.kinds(self.check(paths)), [drift.MISSING_WORKFLOW])
                self.decide("t", kind, LATER, paths=paths)
                self.assertEqual(self.check(paths), [])

    def test_a_draft_entry_is_exempt(self):
        self.tasks(self.p, t=[])
        workflow = self.link_workflow(self.p, "t", reserved=True)
        self.assertEqual(self.candidates(), {"t": workflow})
        self.assertEqual(self.check_exempt(self.p), [])

    def test_a_listed_workflow_that_is_not_current_is_not_drift(self):
        self.tasks(self.p, t=[])
        self.make_workflow(self.p, self.link_workflow(self.p, "t", current=False))
        self.assertEqual(self.check(self.p), [])

    def test_a_removed_workflow_that_is_not_current_is_not_drift(self):
        """``workflow remove`` of a superseded workflow is the supported clean-up."""
        self.tasks(self.p, t=[])
        old = self.link_workflow(self.p, "t", 1, current=False)
        new = self.link_workflow(self.p, "t", 2, current=True)
        self.make_workflow(self.p, new)
        self.assertNotIn(old, "".join(entry.message for entry in self.check(self.p)))
        self.assertEqual(self.check(self.p), [])

    def test_missing_dependency(self):
        self.tasks(self.p, a=["b", "gone"], b=[])
        [found] = self.check(self.p)
        self.assertEqual((found.kind, found.subject), (drift.MISSING_DEPENDENCY, "a"))
        self.assertIn("gone", found.message)

    def test_an_unreadable_dependency_is_not_missing(self):
        self.tasks(self.p, a=["b"])
        with open(os.path.join(self.p.tasks_dir("p"), "b.md"), "w", encoding="utf-8") as handle:
            handle.write("not front matter\n")
        project = store.load_project(self.p, "p")
        self.assertEqual([entry.task for entry in project.unreadable], ["b"])
        self.assertEqual(self.check(self.p), [])

    def test_cycles(self):
        cases = (
            ({"a": ["a"]}, [("a",)]),
            ({"a": ["b"], "b": ["a"]}, [("a", "b")]),
            ({"c": ["a"], "a": ["b"], "b": ["c"], "d": ["a"]}, [("a", "b", "c")]),
        )
        for index, (depends, expected) in enumerate(cases):
            with self.subTest(depends=depends):
                paths = self.paths(workspace_value="ws%d" % index)
                self.tasks(paths, **depends)
                found = self.check(paths)
                self.assertEqual(self.kinds(found), [drift.CYCLE] * len(expected))
                for entry, cycle in zip(found, expected, strict=False):
                    self.assertEqual(entry.subject, cycle[0])
                    self.assertIn(" -> ".join((*cycle, cycle[0])), entry.message)

    def test_cycles_that_share_tasks(self):
        # A diamond is no cycle, however many paths reach d.
        self.tasks(self.p, a=["b", "c"], b=["d"], c=["d"], d=[])
        self.assertEqual(self.check(self.p), [])
        # Two separate cycles are both reported.
        paths = self.paths(workspace_value="two")
        self.tasks(paths, a=["b"], b=["a"], c=["d"], d=["c"])
        found = self.check(paths)
        self.assertEqual(self.kinds(found), [drift.CYCLE] * 2)
        self.assertEqual([entry.subject for entry in found], ["a", "c"])
        # A cycle that a shared task leads into is reported once.
        paths = self.paths(workspace_value="three")
        self.tasks(paths, a=["b", "c"], b=["d"], c=["d"], d=["a"])
        found = self.check(paths)
        self.assertEqual(self.kinds(found), [drift.CYCLE])
        self.assertRegex(found[0].message, r"a -> (b|c) -> d -> a")

    def test_a_long_chain_is_searched_without_recursion(self):
        """``MAX_TASKS`` deep, with a cycle at the far end; a recursive search would pass 1000 frames."""
        depth = store.MAX_TASKS
        names = ["t%03d" % index for index in range(depth)]
        store.write_project(self.p, "p", "P")

        def write(index: int, following: List[str]) -> None:
            path = self.p.task_file("p", names[index])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(store.render_task(names[index], names[index], depends_on=following))

        for index in range(depth):
            write(index, [names[index + 1]] if index + 1 < depth else [names[depth - 2]])
        state = store.StateRead(store.default_state("p"), "")

        def check() -> List[drift.Drift]:
            project = store.load_project(self.p, "p")
            self.assertEqual(len(project.tasks), depth)
            previous = sys.getrecursionlimit()
            sys.setrecursionlimit(300)  # well below the chain's depth
            try:
                return drift.check(self.p, project, state, set())
            finally:
                sys.setrecursionlimit(previous)

        found = check()
        self.assertEqual([entry.kind for entry in found], [drift.CYCLE])
        self.assertIn("%s -> %s -> %s" % (names[-2], names[-1], names[-2]), found[0].message)
        # The same chain without the cycle at its end is no drift.
        write(depth - 1, [])
        self.assertEqual(check(), [])

    def test_a_tasks_folder_that_cannot_be_listed_is_not_a_missing_task(self):
        """The tasks stored in the state are not "not in the definition" when it was never read."""
        self.tasks(self.p, t=[])
        self.make_workflow(self.p, self.link_workflow(self.p, "t"))
        tasks = self.p.tasks_dir("p")
        shutil.rmtree(tasks)
        with open(tasks, "w", encoding="utf-8") as handle:  # a file where the folder was: not listable
            handle.write("x")
        project = store.load_project(self.p, "p")
        self.assertEqual(project.status, "unreadable")
        self.assertEqual(self.check(self.p), [])

    def test_a_tasks_folder_that_is_a_link_is_not_a_missing_task(self):
        self.tasks(self.p, t=[])
        self.make_workflow(self.p, self.link_workflow(self.p, "t"))
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        tasks = self.p.tasks_dir("p")
        os.rename(tasks, tasks + "-moved")
        try:
            make_dir_link(tasks, elsewhere)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(tasks) and remove_link(tasks))
        self.assertEqual(store.load_project(self.p, "p").status, "unreadable")
        self.assertEqual(self.check(self.p), [])

    def test_a_project_file_that_cannot_be_read_is_not_a_missing_task(self):
        self.tasks(self.p, t=[])
        self.make_workflow(self.p, self.link_workflow(self.p, "t"))
        os.remove(self.p.project_file("p"))
        os.makedirs(self.p.project_file("p"))
        self.assertEqual(store.load_project(self.p, "p").status, "unreadable")
        self.assertEqual(self.check(self.p), [])

    def test_past_the_reporting_cap_a_stored_task_is_not_missing(self):
        """Files left out of the report are not proof that a task is absent."""
        self.tasks(self.p, a=["z"])
        for index in range(store.MAX_UNREADABLE + 5):
            path = os.path.join(self.p.tasks_dir("p"), "Bad%03d.md" % index)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
        self.link_workflow(self.p, "stored")  # in the state, with no definition
        project = store.load_project(self.p, "p")
        self.assertEqual(project.status, "ok")
        self.assertTrue(any(entry.subject == store.MORE_TASKS for entry in project.unreadable))
        found = self.check(self.p)
        self.assertNotIn(drift.TASK_NOT_IN_DEFINITION, self.kinds(found))

    def test_a_dependency_left_out_of_the_report_is_not_missing(self):
        """A valid ``z.md`` past both caps still exists."""
        store.write_project(self.p, "p", "P")
        folder = self.p.tasks_dir("p")
        names = ["a"] + ["t%03d" % index for index in range(store.MAX_TASKS - 1)] + ["z"]
        os.makedirs(folder)
        for name in names:
            text = store.render_task(name, name, depends_on=["z"] if name == "a" else [])
            with open(os.path.join(folder, name + ".md"), "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        for index in range(store.MAX_UNREADABLE + 1):
            with open(os.path.join(folder, "Bad%03d.md" % index), "w", encoding="utf-8") as handle:
                handle.write("x")
        project = store.load_project(self.p, "p")
        self.assertNotIn("z", [entry.task for entry in project.unreadable])
        self.assertIn("z", project.omitted)
        self.assertNotIn(drift.MISSING_DEPENDENCY, self.kinds(self.check(self.p)))

    def test_definitions_not_found_in_the_workspace(self):
        """projects.dir unset, and the workspace definition deleted."""
        self.tasks(self.p, t=[])
        self.link_workflow(self.p, "t")
        os.remove(self.p.project_file("p"))
        project = store.load_project(self.p, "p")
        self.assertEqual(project.status, "missing")
        self.assertIn(drift.DEFINITIONS_NOT_FOUND, self.kinds(self.check(self.p)))

    def test_a_committed_projects_dir_that_is_missing_is_no_definition(self):
        paths = self.paths(projects_origin="project", projects_value="docs/p")
        os.makedirs(paths.state_dir("p"))
        store.update_state(paths, "p", lambda state: None)
        self.assertEqual(store.load_project(paths, "p").status, "no_definition")
        self.assertEqual(self.check(paths), [])

    def test_a_projects_dir_outside_that_is_missing(self):
        absolute = os.path.join(self.tmp, "defs")
        for value, directory in (("../x", os.path.join(self.tmp, "x")), (absolute, absolute)):
            with self.subTest(value=value):
                paths = self.paths(projects_origin="global", projects_value=value)
                self.assertEqual(paths.projects_dir, directory)
                os.makedirs(paths.state_dir("p"), exist_ok=True)
                store.update_state(paths, "p", lambda state: None)
                project = store.load_project(paths, "p")
                self.assertEqual(project.status, "missing")
                self.assertEqual(self.kinds(self.check(paths)), [drift.DEFINITIONS_NOT_FOUND])

    def test_defined_twice(self):
        paths = self.paths(projects_origin="project", projects_value="docs/p")
        store.write_project(paths, "p", "P")
        store.update_state(paths, "p", lambda state: None)
        # A state-only folder in the workspace is not drift.
        self.assertEqual(self.check(paths), [])
        store.write_project(self.p, "p", "Copy")
        [found] = self.check(paths)
        self.assertEqual(found.kind, drift.DEFINED_TWICE)

    def test_a_projects_dir_naming_the_workspace_folder_is_one_definition(self):
        paths = self.paths(projects_origin="project", projects_value=".ai/projects")
        self.assertEqual(paths.project_file("p"), os.path.join(paths.state_dir("p"), store.PROJECT_FILE))
        store.write_project(paths, "p", "P")
        store.update_state(paths, "p", lambda state: None)
        self.assertEqual(self.check(paths), [])

    def test_only_tasks_stored_in_the_state_are_compared(self):
        self.tasks(self.p, t=[])
        store.update_state(self.p, "p", lambda state: None)
        # Defaults read_state fills in for a task no file holds are not drift.
        self.assertEqual(self.check(self.p, tasks=["ghost"]), [])

        def add(state):
            state["tasks"]["gone"] = store.new_task_state()

        store.update_state(self.p, "p", add)
        [found] = self.check(self.p)
        self.assertEqual((found.kind, found.subject), (drift.TASK_NOT_IN_DEFINITION, "gone"))

    def test_a_task_only_in_the_state_with_a_missing_workflow(self):
        self.tasks(self.p, t=[])
        self.link_workflow(self.p, "gone")
        expected = sorted([drift.TASK_NOT_IN_DEFINITION, drift.MISSING_WORKFLOW])
        self.assertEqual(self.kinds(self.check(self.p)), expected)
        # Never a candidate: it is not in the definition.
        self.assertEqual(self.kinds(self.check_exempt(self.p)), expected)
        reported = self.paths(workspace_value="reported")
        self.tasks(reported, t=[])
        self.link_workflow(reported, "gone", reported_at=STAMP)
        self.assertEqual(self.kinds(self.check_exempt(reported)), expected)

    def test_a_broken_state_is_unreadable_and_not_drift(self):
        self.tasks(self.p, t=[])
        os.makedirs(self.p.state_dir("p"), exist_ok=True)
        with open(self.p.state_path("p"), "w", encoding="utf-8") as handle:
            handle.write("{broken")
        project = store.load_project(self.p, "p")
        state = store.read_state(self.p, "p")
        self.assertEqual(drift.check(self.p, project, state, set()), [])
        [entry] = drift.unreadable(project, state)
        self.assertEqual(entry.subject, "state.json")
