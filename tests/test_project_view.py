"""``project_view``: every task's view as ``project show`` derives it."""

from __future__ import annotations

import unittest

from test_cli_project import T1, T3, _Case, entry, task_state

from orchestrator import config as config_mod
from orchestrator import project_store as store
from orchestrator import project_view as view_mod


class TestBoard(_Case):
    def setUp(self):
        super().setUp()
        self.init("demo")
        self.new("b")
        self.new("c")
        self.write_state(
            "demo",
            {
                "b": task_state({"kind": "confirmed", "at": T1}, entry("demo", "b", 1, reserved=True)),
                "c": task_state({"kind": "confirmed", "at": T1}, entry("demo", "c", 1, reported_at=T3)),
            },
        )

    def board(self) -> view_mod.Board:
        loaded = config_mod.load(self.project, validate_result=False)
        paths = store.locate(loaded)
        project = store.load_project(paths, "demo")
        return view_mod.board(loaded, paths, project, store.read_state(paths, "demo", project.tasks))

    def test_a_candidate_not_started_is_marked_and_a_reported_one_is_not(self):
        found = self.board()
        self.assertEqual(found.listed, set())
        self.assertEqual(found.candidates, {"b": "demo.b-1"})
        views = {task.id: task.workflow for task in found.tasks}
        self.assertTrue(views["b"] is not None and views["b"].not_started)
        self.assertTrue(views["c"] is not None and not views["c"].not_started)

    def test_a_candidate_whose_workflow_is_listed_is_not_marked(self):
        self.make_workflow("demo.b-1")
        found = self.board()
        self.assertEqual(found.listed, {"demo.b-1"})
        views = {task.id: task.workflow for task in found.tasks}
        self.assertTrue(views["b"] is not None and not views["b"].not_started)

    def test_two_tasks_naming_one_workflow_and_a_task_with_none(self):
        self.new("d")
        self.new("e")
        # Reported, so ``d`` is not a not-started candidate itself: only ``b``'s mark can show.
        shared = dict(entry("demo", "b", 1, reported_at=T3), id="demo.b-1")
        self.write_state(
            "demo",
            {
                "b": task_state({"kind": "confirmed", "at": T1}, entry("demo", "b", 1, reserved=True)),
                "c": task_state({"kind": "confirmed", "at": T1}, entry("demo", "c", 1, reported_at=T3)),
                "d": task_state({"kind": "confirmed", "at": T1}, shared),
                "e": task_state(None),
            },
        )
        views = {task.id: task.workflow for task in self.board().tasks}
        b, d = views["b"], views["d"]
        assert b is not None and d is not None
        self.assertEqual(b.id, "demo.b-1")
        self.assertTrue(b.not_started)
        self.assertIs(d, b)
        self.assertIsNone(views["e"])

    def test_the_tasks_are_those_project_show_prints(self):
        shown = self.payload("project", "show")["tasks"]
        self.assertEqual(
            [dict(task.as_json(), metrics=None, notes=None) for task in self.board().tasks],
            [dict(task, metrics=None, notes=None) for task in shown],
        )


if __name__ == "__main__":
    unittest.main()
