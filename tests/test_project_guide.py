"""The pointers to ``references/project.md`` (#438).

The ``status`` line, and the last line of three ``project`` commands.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import TEST_WORKFLOW, has_git, make_dir_link, run_cli
from test_cli_project import _Case, entry, task_state
from test_project_workflows import snapshot

from orchestrator import config as config_mod
from orchestrator import project_guide
from orchestrator import project_store as store

T1 = "2020-01-01T00:00:00Z"
GARBAGE = "{not json"


def confirmed() -> Dict[str, Any]:
    return {"kind": "confirmed", "at": T1}


class _GuideCase(_Case):
    def loaded(self) -> config_mod.LoadedConfig:
        return config_mod.load(self.project, validate_result=False)

    def status(self, *workflow: str) -> List[str]:
        argv = ["--workflow", workflow[0]] if workflow else []
        code, out, err = run_cli(*argv, "status")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Traceback", err)
        return out.splitlines()

    def guide_lines(self, lines: List[str]) -> List[str]:
        return [line for line in lines if project_guide.GUIDE in line]

    def line_for(self, workflow_id: str = "demo.t1-1") -> Optional[str]:
        """``status_line`` for ``workflow_id``, with nothing anywhere under the test's folder changed."""
        before = snapshot(self.tmp)[0]
        line = project_guide.status_line(self.loaded(), workflow_id)
        self.assertEqual(snapshot(self.tmp)[0], before)
        return line

    def last_line(self, *argv: str) -> List[str]:
        """The lines of a command that exits 0, whose last stdout line is the pointer and only there."""
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[-1], project_guide.POINTER)
        self.assertEqual(lines.count(project_guide.POINTER), 1)
        self.assertNotIn(project_guide.GUIDE, err)
        return lines


# --------------------------------------------------------------------------- no Project


class TestNoProject(_GuideCase):
    def assert_unchanged(self) -> None:
        self.assertIsNone(self.line_for())
        self.assertIsNone(self.line_for(TEST_WORKFLOW))
        lines = self.status()
        with mock.patch.object(project_guide, "status_line", return_value=None):
            plain = self.status()
        self.assertEqual(lines, plain)
        self.assertEqual(self.guide_lines(lines), [])

    def test_no_workspace_projects_folder(self):
        self.assert_unchanged()
        self.assertFalse(os.path.lexists(self.paths().local_root()))

    def test_an_empty_projects_folder(self):
        os.makedirs(self.paths().local_root())
        self.assert_unchanged()

    def test_a_projects_folder_with_only_an_invalid_name(self):
        os.makedirs(os.path.join(self.paths().local_root(), "Not-An-Id"))
        self.assert_unchanged()

    def test_projects_is_a_file(self):
        root = self.paths().local_root()
        os.makedirs(os.path.dirname(root), exist_ok=True)
        with open(root, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.assert_unchanged()


# --------------------------------------------------------------------------- the two forms


class TestStatusLine(_GuideCase):
    def test_the_count_form_comes_right_before_progress(self):
        self.init("demo")
        lines = self.status()
        expected = project_guide.COUNT_LINE % 1
        self.assertEqual(self.guide_lines(lines), [expected])
        self.assertTrue(lines[lines.index(expected) + 1].startswith("Progress:"), lines)

    def test_the_count_counts_every_project(self):
        self.init("demo")
        self.init("other")
        self.assertEqual(self.line_for(), project_guide.COUNT_LINE % 2)

    def test_the_linked_form_for_the_current_and_an_earlier_workflow(self):
        self.init("demo")
        self.new("t1")
        earlier = entry("demo", "t1", 1, current=False, reported_at=T1)
        current = entry("demo", "t1", 2)
        self.write_state("demo", {"t1": task_state(confirmed(), earlier, current)})
        expected = project_guide.LINKED_LINE % ("demo", "t1")
        self.assertTrue(expected.startswith("Project: demo, task t1 -- "))
        for wf_id in ("demo.t1-1", "demo.t1-2"):
            with self.subTest(workflow=wf_id):
                self.assertEqual(self.guide_lines(self.status(wf_id)), [expected])
                self.assertEqual(self.line_for(wf_id), expected)
        self.assertEqual(self.line_for("demo.t1-3"), project_guide.COUNT_LINE % 1)

    def test_a_workflow_started_by_hand_and_linked(self):
        self.init("demo")
        self.new("t1")
        linked = {"id": "by-hand", "started_at": T1, "current": True}
        self.write_state("demo", {"t1": task_state(confirmed(), linked)})
        self.assertEqual(self.line_for("by-hand"), project_guide.LINKED_LINE % ("demo", "t1"))

    def test_the_text_differs_by_that_line_only(self):
        lines = self.status()
        self.init("demo")
        with_project = self.status()
        self.assertEqual([line for line in with_project if line not in lines], [project_guide.COUNT_LINE % 1])
        self.assertEqual(len(with_project), len(lines) + 1)

    def test_json_has_no_project_line(self):
        self.init("demo")
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn(project_guide.GUIDE, out)
        json.loads(out)


# --------------------------------------------------------------------------- degradation


class TestDegradation(_GuideCase):
    def test_garbage_state_gives_the_count_form(self):
        self.init("demo")
        self.write_state("demo", {}, raw=GARBAGE)
        self.assertEqual(self.line_for(), project_guide.COUNT_LINE % 1)
        self.assertEqual(self.guide_lines(self.status("demo.t1-1")), [project_guide.COUNT_LINE % 1])

    def test_an_unreadable_project_does_not_hide_a_link(self):
        for linking, broken in (("a", "b"), ("b", "a")):
            with self.subTest(linking=linking, broken=broken):
                self.init(linking)
                self.init(broken)
                self.write_state(linking, {"t1": task_state(confirmed(), entry(linking, "t1"))})
                self.write_state(broken, {}, raw=GARBAGE)
                wf_id = "%s.t1-1" % linking
                expected = project_guide.LINKED_LINE % (linking, "t1")
                self.assertEqual(self.line_for(wf_id), expected)
                self.assertEqual(self.guide_lines(self.status(wf_id)), [expected])
                for project_id in ("a", "b"):
                    self.remove_project(project_id)

    def remove_project(self, project_id: str) -> None:
        shutil.rmtree(self.paths().state_dir(project_id), ignore_errors=True)

    def test_an_invalid_workflow_id_is_not_looked_up(self):
        self.init("demo")
        long_id = "w" * 70
        self.assertTrue(store.workflow_ref_problem(long_id))
        with mock.patch.object(store, "read_state", side_effect=AssertionError("read")):
            self.assertEqual(self.line_for(long_id), project_guide.COUNT_LINE % 1)

    def test_a_linked_state_file(self):
        self.init("demo")
        target = os.path.join(self.tmp, "elsewhere.json")
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(
                {"format": 0, "project": "demo", "tasks": {"t1": task_state(None, entry("demo", "t1"))}},
                handle,
            )
        path = self.paths().state_path("demo")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            os.symlink(target, path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.assertEqual(self.line_for(), project_guide.COUNT_LINE % 1)
        self.status("demo.t1-1")

    def test_a_state_file_over_the_cap(self):
        self.init("demo")
        self.new("t1")
        self.write_state("demo", {"t1": task_state(confirmed(), entry("demo", "t1"))})
        with mock.patch.object(store, "STATE_CAP", 16):
            self.assertEqual(self.line_for(), project_guide.COUNT_LINE % 1)
        self.assertEqual(self.line_for(), project_guide.LINKED_LINE % ("demo", "t1"))

    def test_a_linked_projects_folder(self):
        target = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(target, "demo"))
        link = self.paths().local_root()
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.assertIsNone(self.line_for())
        self.assertEqual(self.guide_lines(self.status()), [])

    def test_an_invalid_projects_dir(self):
        for value in ("5", '""', "../outside", "/abs/path"):
            with self.subTest(value=value):
                self.project_config("projects:\n  dir: %s\n" % value)
                self.assertIsNone(self.line_for())
                self.assertEqual(self.guide_lines(self.status()), [])

    def test_a_failing_locate_gives_no_line(self):
        self.init("demo")
        for error in (store.ProjectError("x"), OSError("x"), ValueError("x")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(store, "locate", side_effect=error):
                    self.assertIsNone(self.line_for())
                    self.assertEqual(self.guide_lines(self.status()), [])

    def test_a_failing_read_is_skipped(self):
        self.init("demo")
        for error in (store.ProjectError("x"), OSError("x"), ValueError("x")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(store, "read_state", side_effect=error):
                    self.assertEqual(self.line_for(), project_guide.COUNT_LINE % 1)

    def test_an_unexpected_error_gives_no_line(self):
        self.init("demo")
        with mock.patch.object(store, "locate", side_effect=RuntimeError("x")):
            self.assertIsNone(project_guide.status_line(self.loaded(), "demo.t1-1"))

    def test_status_creates_no_projects_folder(self):
        self.status()
        self.status("demo.t1-1")
        self.assertFalse(os.path.lexists(self.paths().local_root()))


# --------------------------------------------------------------------------- the three pointers


class TestPointers(_GuideCase):
    def test_init(self):
        lines = self.last_line("project", "init", "demo")
        self.assertTrue(lines[-2].startswith("add a task with"))

    def test_show_after_every_section(self):
        self.init("demo")
        self.new("ready")
        self.new("draft")
        self.new("t2", "--depends-on", "t3")
        self.new("t3", "--depends-on", "t2")
        self.write_state(
            "demo",
            {
                "ready": task_state(confirmed()),
                "t2": task_state(confirmed()),
                "t3": task_state(confirmed()),
                "ghost": task_state(confirmed()),
            },
        )
        lines = self.last_line("project", "show")
        for heading in ("Next:", "Waiting on you:", "Drift:"):
            self.assertIn(heading, lines)
        self.assertGreater(lines.index(project_guide.POINTER), lines.index("Drift:"))

    def test_no_pointer_on_a_refusal(self):
        self.init("demo")
        code, out, err = run_cli("project", "init", "demo")
        self.assertEqual(code, 2)
        self.assertNotIn(project_guide.GUIDE, out + err)


@unittest.skipUnless(has_git(), "git is required")
class TestStartPointer(_GuideCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "print('hi')\n")
        self.commit_all("first")
        self.init("demo")
        self.new("t1")

    def start(self, code: int = 0) -> str:
        argv = ("project", "task", "start", "t1")
        if code == 0:
            return "\n".join(self.last_line(*argv))
        got, out, err = run_cli(*argv)
        self.assertEqual(got, code, err)
        self.assertNotIn(project_guide.GUIDE, out + err)
        return out

    def test_a_first_start_and_its_status_line(self):
        self.ok("project", "task", "confirm", "t1", "--note", "agreed")
        self.start()
        lines = self.status("demo.t1-1")
        self.assertEqual(self.guide_lines(lines), [project_guide.LINKED_LINE % ("demo", "t1")])

    def test_after_a_send_back(self):
        # A line break is refused by ``state.json`` itself; a note too long to show
        # is stored, and ``start`` prints a ``note:`` line about it instead.
        for note, shown in (("add the tests", "Sent back at"), ("x" * 5000, "note: ")):
            with self.subTest(note=note[:20]):
                sent_back = {"kind": "sent-back", "at": T1, "by": "human", "note": note}
                reported = entry(
                    "demo", "t1", 1, started="2019-01-01T00:00:00Z", reported_at="2019-01-01T00:00:00Z"
                )
                self.write_state("demo", {"t1": task_state(sent_back, reported)})
                store.write_active(self.paths(), None)
                text = self.start()
                lines = text.splitlines()
                marked = [index for index, line in enumerate(lines) if line.startswith(shown)]
                self.assertTrue(marked, text)
                self.assertLess(marked[-1], len(lines) - 1)

    def test_no_pointer_on_a_draft_or_a_dirty_tree(self):
        self.start(code=8)
        self.ok("project", "task", "confirm", "t1", "--note", "agreed")
        self.write("dirty.py", "x\n")
        self.start(code=2)


if __name__ == "__main__":
    unittest.main()
