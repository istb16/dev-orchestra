"""``run implementer --unit``: a work unit, in a worktree of its own or in place."""

from __future__ import annotations

import json
import os
import subprocess
import types
import unittest
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

from helpers import IsolatedCase, has_git, is_link, read_file, run_cli
from test_units import plan

from orchestrator import execution_tree, units_run
from orchestrator import jobs as jobs_mod
from orchestrator import units as units_mod
from orchestrator import workspace as ws
from orchestrator import worktrees as worktrees_mod
from orchestrator.providers.mock import MockProvider

PAIR = [{"name": "a", "files": ["a.py"]}, {"name": "b", "files": ["b.py"]}]
CHAIN = [{"name": "a", "files": ["a.py"]}, {"name": "b", "files": ["b.py"], "depends_on": ["a"]}]


@unittest.skipUnless(has_git(), "needs git")
class UnitRunCase(IsolatedCase):
    """A committed project, a mock implementer, and a record of every run it makes."""

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write(".gitignore", ".venv/\n")
        self.write("app.py", "print('hello')\n")
        self.commit_all("base")
        run_cli("config", "setup", "--defaults")
        run_cli("config", "set", "implementer.provider", "mock")
        self.workspace = self.cli_workspace()
        # The repository root as git and the runs see it: the temporary
        # directory may be a short name (Windows) or behind a link (macOS).
        self.root = os.path.realpath(self.project)
        self.units_parent = os.path.join(os.path.dirname(self.root), "project.units")
        #: What each run of the mock was given: its cwd and prompt.
        self.calls: List[Dict[str, Any]] = []
        #: Files the "agent" writes in its cwd, relative path -> text.
        self.edits: Dict[str, str] = {}
        #: Called with the run's cwd while the agent "runs".
        self.during: Optional[Callable[[str], None]] = None
        original = MockProvider.run

        def recording(provider, prompt, mode, cwd, *args, **kwargs):
            self.calls.append({"cwd": cwd, "prompt": prompt})
            for relative, text in self.edits.items():
                ws.write_text(os.path.join(cwd, relative), text)
            if self.during is not None:
                self.during(cwd)
            return original(provider, prompt, mode, cwd, *args, **kwargs)

        self.enterContext(mock.patch.object(MockProvider, "run", recording))

    def approve(self, entries: List[Dict[str, Any]], extra: str = "") -> None:
        ws.write_text(self.workspace.plan_path, plan(entries) + extra)
        code, _, err = run_cli("design", "approve")
        self.assertEqual(code, 0, err)

    def run_unit(self, name: str, *extra: str):
        return run_cli("run", "implementer", "--unit", name, "--prompt", "go", *extra)

    def record(self, name: str) -> Dict[str, Any]:
        return units_mod.load_state(self.workspace)["units"].get(name) or {}

    def set_records(self, entries: Dict[str, Dict[str, Any]]) -> None:
        key = units_mod.pass_key(self.workspace, "implementer")
        ws.write_json(self.workspace.units_path, {"plan_sha256": key, "units": entries})

    def live_job(self, job_id: str = "implementer-1") -> str:
        """A job whose worker is this process, so a unit naming it is still running."""
        me = os.getpid()
        jobs_mod.write_job(
            self.workspace,
            {
                "id": job_id,
                "status": "running",
                "started_at": ws.utcnow(),
                "pid": me,
                "pid_started": execution_tree.process_started(me),
            },
        )
        return job_id

    def used(self) -> int:
        return json.loads(run_cli("budget", "show", "--json")[1])["budgets"]["implementer"]["used"]

    def worktree_count(self) -> int:
        return self.git("worktree", "list", "--porcelain").stdout.count("worktree ")

    def assert_no_worktree(self) -> None:
        left = os.listdir(self.units_parent) if os.path.isdir(self.units_parent) else []
        self.assertEqual(left, [])
        self.assertEqual(self.worktree_count(), 1)

    def implementer_events(self) -> List[Dict[str, Any]]:
        events = self.workspace.read_state().get("events") or []
        return [event for event in events if event.get("stage") == "implementer"]


class TestRefusals(UnitRunCase):
    def test_run_unit_refused_unapproved_exit_5(self):
        ws.write_text(self.workspace.plan_path, plan(PAIR))
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 5, err)
        self.assertEqual(self.record("a"), {})
        self.assertFalse(os.path.exists(self.units_parent))
        self.assertEqual(self.worktree_count(), 1)
        self.assertEqual(self.calls, [])

    def test_run_unit_refused_dependency_not_merged(self):
        self.approve(CHAIN)
        code, _, err = self.run_unit("b")
        self.assertEqual(code, 2)
        self.assertIn("depends on a (pending), not merged yet", err)
        self.assertEqual(self.used(), 0)
        self.assertEqual(self.record("b"), {})
        self.assertEqual(self.calls, [])

    def test_run_unit_refused_parallel_cap(self):
        run_cli("config", "set", "implementation.max_parallel", "1")
        self.approve(PAIR)
        self.set_records({"a": {"status": "running", "job": self.live_job(), "in_place": False}})
        code, _, err = self.run_unit("b")
        self.assertEqual(code, 2)
        self.assertIn("implementation.max_parallel is 1, and a is running", err)
        self.assertEqual(self.used(), 0)
        self.assertEqual(self.calls, [])

    def test_run_unit_in_place_blocks_others(self):
        self.approve(PAIR)
        self.set_records({"a": {"status": "running", "job": self.live_job(), "in_place": True}})
        code, _, err = self.run_unit("b")
        self.assertEqual(code, 2)
        self.assertIn("a is running in place", err)
        self.assertEqual(self.calls, [])

    def test_run_unit_after_a_dead_in_place_run_starts_without_units_clean(self):
        self.approve(PAIR)
        self.set_records(
            {"a": {"status": "running", "job": None, "in_place": True, "pid": 4242, "pid_started": "t0"}}
        )
        with mock.patch.object(execution_tree, "pid_alive", lambda pid: pid != 4242):
            code, _, err = self.run_unit("b")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("a")["status"], "failed")
        self.assertEqual(self.record("b")["status"], "succeeded")

    def test_run_unit_prints_the_warnings_and_runs(self):
        self.approve([{"name": "a", "files": ["scripts/other.py"]}, {"name": "b", "files": ["b.py"]}])
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.assertIn("warning: --unit a: scripts/other.py is not in Files to Modify", err)
        # b's own warning waits for b's run.
        self.assertNotIn("b.py", err)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.record("a")["status"], "succeeded")

    def test_run_unit_refused_for_another_role(self):
        self.approve(PAIR)
        code, _, err = run_cli("run", "review_fixer", "--unit", "a", "--prompt", "go")
        self.assertEqual(code, 2)
        self.assertIn("--unit applies to implementer", err)

    def test_run_architect_unit_refused_with_questions_or_a_name_that_is_not_a_slug(self):
        for argv, said in (
            (["--unit", "a", "--questions"], "--unit does not apply to --questions"),
            (["--unit", "A b"], "--unit must be a unit name"),
            (["--unit", "../a"], "--unit must be a unit name"),
        ):
            with self.subTest(argv=argv):
                code, _, err = run_cli("run", "architect", *argv, "--prompt", "go")
                self.assertEqual(code, 2)
                self.assertIn(said, err)
        self.assertEqual(
            json.loads(run_cli("budget", "show", "--json")[1])["budgets"]["architect"]["used"], 0
        )

    def test_run_unit_refused_until_its_result_is_merged(self):
        self.approve(PAIR)
        for status, said in (
            ("succeeded", "run units merge a first"),
            ("conflicted", "units merge a --resolved"),
        ):
            with self.subTest(status=status):
                self.set_records({"a": {"status": status, "in_place": False, "conflicts": ["a.py"]}})
                code, _, err = self.run_unit("a")
                self.assertEqual(code, 2)
                self.assertIn(said, err)
                self.assertEqual(self.record("a")["status"], status)
                self.assertEqual(self.record("a")["conflicts"], ["a.py"])
        self.assertEqual(self.used(), 0)
        self.assertEqual(self.calls, [])

    def test_run_unit_refused_unknown_unit(self):
        self.approve(PAIR)
        code, _, err = self.run_unit("ghost")
        self.assertEqual(code, 2)
        self.assertIn("has no such unit", err)
        self.assertEqual(self.record("ghost"), {})

    def test_run_unit_refused_while_an_earlier_plan_holds_a_worktree(self):
        self.approve(PAIR)
        self.set_records({"a": {"status": "failed", "in_place": False, "worktree": self.units_parent}})
        self.approve(PAIR, extra="\nRevised.\n")
        code, _, err = self.run_unit("b")
        self.assertEqual(code, 2)
        self.assertIn("units of an earlier plan are running or hold a worktree (a)", err)
        self.assertEqual(self.record("a")["worktree"], self.units_parent)
        self.assertEqual(self.calls, [])

    def test_run_unit_worktree_failure_puts_the_record_back(self):
        self.approve(PAIR)
        before = {"status": "failed", "in_place": False, "worktree": None, "finished_at": "t"}
        self.set_records({"a": dict(before)})
        failing = mock.patch.object(worktrees_mod, "create", side_effect=worktrees_mod.WorktreeError("no"))
        with failing:
            code, _, err = self.run_unit("a")
        self.assertEqual(code, 2)
        self.assertIn("no worktree could be made: no", err)
        self.assertEqual(self.record("a"), before)
        self.assertEqual(self.used(), 0)
        self.assertEqual(self.calls, [])


class TestWorktreeRuns(UnitRunCase):
    def test_run_unit_mock_runs_in_worktree(self):
        self.approve(PAIR)
        self.edits = {"a.py": "A = 1\n"}
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        cwd = self.calls[0]["cwd"]
        self.assertEqual(os.path.dirname(cwd), self.units_parent)
        self.assertTrue(self.calls[0]["prompt"].startswith("# Work unit: a (feature)\n"))
        self.assertIn("### Unit: a", self.calls[0]["prompt"])
        self.assertTrue(self.calls[0]["prompt"].endswith("go"))
        # The books stay in the main .ai/.
        self.assertEqual(self.used(), 1)
        events = self.implementer_events()
        self.assertEqual(events[-1]["unit"], "a")
        self.assertTrue(events[-1]["attempt_spent"])
        record = self.record("a")
        self.assertEqual(record["status"], "succeeded")
        self.assertFalse(record["in_place"])
        self.assertIsNone(record["worktree"])
        self.assertRegex(record["result_tree"], r"^[0-9a-f]{40}$")
        self.assertIn("a.py", read_file(os.path.join(self.workspace.units_dir, "a.diff")))
        # Not merged: the user's tree does not have it yet.
        self.assertFalse(os.path.exists(os.path.join(self.project, "a.py")))

    def test_run_unit_worktree_gets_only_its_cli_s_files(self):
        self.write(".claude/settings.local.json", '{"permissions": {}}\n')
        self.write(".gitignore", ".venv/\n.claude/settings.local.json\n")
        self.approve(PAIR)
        seen: List[Optional[str]] = []

        def look(cwd: str) -> None:
            settings = os.path.join(cwd, ".claude", "settings.local.json")
            seen.append(read_file(settings) if os.path.lexists(settings) else None)

        self.during = look
        self.assertEqual(self.run_unit("a")[0], 0)
        # The mock names no file, so the ignored settings stay behind.
        self.assertEqual(seen, [None])
        with mock.patch.object(MockProvider, "worktree_files", (".claude/settings.local.json",)):
            self.assertEqual(self.run_unit("b")[0], 0)
        self.assertNotEqual(self.calls[1]["cwd"], self.root)
        self.assertEqual(seen, [None, '{"permissions": {}}\n'])

    def test_run_unit_base_includes_uncommitted_and_untracked(self):
        self.approve(PAIR)
        self.write("app.py", "print('edited')\n")
        self.write("notes/new.txt", "untracked\n")
        seen: Dict[str, str] = {}

        def look(cwd: str) -> None:
            seen["app"] = read_file(os.path.join(cwd, "app.py"))
            seen["new"] = read_file(os.path.join(cwd, "notes", "new.txt"))

        self.during = look
        self.assertEqual(self.run_unit("a")[0], 0)
        self.assertEqual(seen, {"app": "print('edited')\n", "new": "untracked\n"})

    def test_run_unit_leaves_user_index_and_head(self):
        self.approve(PAIR)
        self.write("app.py", "print('edited')\n")
        before = (
            self.git("status", "--porcelain").stdout,
            self.git("rev-parse", "HEAD").stdout,
            self.git("branch", "--list").stdout,
        )
        self.edits = {"a.py": "A = 1\n"}
        self.assertEqual(self.run_unit("a")[0], 0)
        after = (
            self.git("status", "--porcelain").stdout,
            self.git("rev-parse", "HEAD").stdout,
            self.git("branch", "--list").stdout,
        )
        self.assertEqual(after, before)

    def test_run_unit_result_tree_excludes_links_and_workspace(self):
        kept = self.write(".venv/lib/kept.txt", "env\n")
        self.approve(PAIR)
        seen: Dict[str, bool] = {}

        def look(cwd: str) -> None:
            seen["linked"] = is_link(os.path.join(cwd, ".venv"))
            seen["plan"] = os.path.isfile(
                os.path.join(cwd, os.path.relpath(self.workspace.plan_path, self.project))
            )

        self.during = look
        self.edits = {"a.py": "A = 1\n"}
        self.assertEqual(self.run_unit("a")[0], 0)
        self.assertEqual(seen, {"linked": True, "plan": True})
        names = self.git("ls-tree", "-r", "--name-only", self.record("a")["result_tree"]).stdout.split()
        self.assertIn("a.py", names)
        self.assertFalse([name for name in names if name.startswith((".venv", ".ai"))], names)
        self.assertEqual(read_file(kept), "env\n")

    def test_run_unit_worktree_removed_on_success_and_failure(self):
        self.approve(PAIR)
        self.assertEqual(self.run_unit("a")[0], 0)
        self.assertEqual(self.record("a")["status"], "succeeded")
        self.assert_no_worktree()
        os.environ["DEV_ORCHESTRA_MOCK_FAIL"] = "1"
        code, _, _ = self.run_unit("b")
        self.assertEqual(code, 1)
        self.assertEqual(self.record("b")["status"], "failed")
        self.assertIsNone(self.record("b")["worktree"])
        self.assert_no_worktree()
        self.assertTrue(os.path.isfile(os.path.join(self.workspace.units_dir, "b.diff")))

    def test_run_unit_whose_result_tree_could_not_be_written_is_failed(self):
        self.approve(PAIR)
        original = ws.write_tree_or_error
        worktrees = os.path.normcase(os.path.join(self.units_parent, ""))

        def failing(root: str, *args: Any, **kwargs: Any) -> ws.WrittenTree:
            if os.path.normcase(os.path.abspath(root)).startswith(worktrees):
                return ws.WrittenTree("", "git add -A did not finish within 600 seconds")
            return original(root, *args, **kwargs)

        self.edits = {"a.py": "A = 1\n"}
        with mock.patch.object(ws, "write_tree_or_error", failing):
            _, _, err = self.run_unit("a")
        # With git's reason, so a timeout is not mistaken for a broken repository (#443).
        self.assertIn(
            "its result tree could not be written (git add -A did not finish within 600 seconds)", err
        )
        record = self.record("a")
        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record["result_tree"])
        self.assertIn("result tree", record["error"])
        self.assertIn("did not finish within 600 seconds", record["error"])
        # Its edits are nowhere else: the worktree is kept, and named.
        self.assertIn(record["worktree"], err)
        self.assertEqual(read_file(os.path.join(record["worktree"], "a.py")), "A = 1\n")
        # Claimed again, the record would lose the worktree: units clean comes first.
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 2)
        self.assertIn("run units clean a first", err)
        self.assertEqual(self.record("a")["worktree"], record["worktree"])
        self.assertEqual(run_cli("units", "clean", "a")[0], 0)
        self.assert_no_worktree()
        # Failed, it can be run again.
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("a")["status"], "succeeded")
        self.assertIsNone(self.record("a").get("error"))

    def test_run_unit_interrupted_is_failed_and_its_worktree_removed(self):
        self.approve(PAIR)

        def interrupt(cwd: str) -> None:
            raise KeyboardInterrupt

        self.during = interrupt
        code, _, _ = self.run_unit("a")
        self.assertNotEqual(code, 0)
        self.assertEqual(len(self.calls), 1)
        record = self.record("a")
        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record["worktree"])
        self.assert_no_worktree()


class UnitAutoTier(UnitRunCase):
    """A ``--unit`` run is judged on its unit's files, not on the whole plan's."""

    def test_a_one_file_unit_runs_light_in_a_six_file_plan(self):
        run_cli("config", "set", "implementer.model_tiers.light.model.family", "small")
        six = "\n".join("- `scripts/f%d.py`" % index for index in range(6))
        ws.write_text(self.workspace.plan_path, plan(PAIR).replace("- `scripts/a.py`", six))
        code, _, err = run_cli("design", "approve")
        self.assertEqual(code, 0, err)
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        reason = "light: 1 file in unit a, none high-risk"
        self.assertIn("note: running implementer on its 'light' tier (auto: %s)" % reason, err)
        event = self.implementer_events()[-1]
        self.assertEqual(event["unit"], "a")
        self.assertEqual(event["tier"], "light")
        self.assertEqual(
            event["tier_choice"], {"tier": "light", "source": "auto", "reason": reason, "cause": "light"}
        )

    def assert_failed_light_unit_run(self) -> None:
        failed = self.implementer_events()[-1]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["unit"], "a")
        self.assertEqual(failed["tier"], "light")
        self.assertEqual(failed["tier_choice"]["cause"], "light")

    def test_a_unit_run_whose_light_model_cannot_be_resolved_is_retried(self):
        run_cli("config", "set", "implementer.model_tiers.light.model.family", "unresolvable")
        self.approve(PAIR)
        code, _, err = self.run_unit("a")
        self.assertNotEqual(code, 0, err)
        self.assert_failed_light_unit_run()
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.implementer_events()[-1]["tier_choice"]["cause"], "retry")

    def test_a_unit_run_that_raises_before_the_provider_answers_is_a_failed_light_run(self):
        run_cli("config", "set", "implementer.model_tiers.light.model.family", "small")
        self.approve(PAIR)

        def crash(cwd: str) -> None:
            raise RuntimeError("provider crashed")

        self.during = crash
        with self.assertRaises(RuntimeError):
            self.run_unit("a")
        self.assert_failed_light_unit_run()
        self.assertIn("provider crashed", self.implementer_events()[-1]["error"])

    def test_without_a_light_tier_a_unit_run_records_no_choice(self):
        self.approve(PAIR)
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.assertNotIn("note: running implementer", err)
        event = self.implementer_events()[-1]
        self.assertIsNone(event["tier"])
        self.assertNotIn("tier_choice", event)


class TestPrintCommand(UnitRunCase):
    """``--print-command --unit``: where the unit's command would run, starting nothing."""

    def print_command(self, name: str) -> str:
        """The cwd the printed command was built for."""
        seen: List[str] = []
        original = MockProvider.command_line

        def recording(provider, mode, resolved, cwd, *args, **kwargs):
            seen.append(cwd)
            return original(provider, mode, resolved, cwd, *args, **kwargs)

        with mock.patch.object(MockProvider, "command_line", recording):
            code, out, err = self.run_unit(name, "--print-command")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip())
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_print_command_unit_names_the_worktree_it_runs_in(self):
        self.approve(PAIR)
        tree = os.path.join(self.units_parent, "deadbeef-a")
        self.set_records({"a": {"status": "running", "in_place": False, "worktree": tree}})
        self.assertEqual(self.print_command("a"), tree)

    def test_print_command_unit_without_a_worktree_names_the_repository(self):
        self.approve(PAIR)
        self.set_records({"b": {"status": "running", "in_place": True, "worktree": None}})
        for name in ("a", "b"):
            with self.subTest(name=name):
                self.assertEqual(self.print_command(name), self.root)
        # Printing claims nothing and makes no worktree.
        self.assertEqual(self.record("a"), {})
        self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(self.units_parent))


class TestInPlace(UnitRunCase):
    def test_run_unit_in_place_for_serial_chain(self):
        self.approve(CHAIN)
        self.edits = {"a.py": "A = 1\n"}
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.edits = {"b.py": "B = 2\n"}
        code, _, err = self.run_unit("b")
        self.assertEqual(code, 0, err)
        self.assertEqual([call["cwd"] for call in self.calls], [self.root, self.root])
        for name, path in (("a", "a.py"), ("b", "b.py")):
            record = self.record(name)
            self.assertEqual(record["status"], "merged")
            self.assertTrue(record["in_place"])
            self.assertIsNone(record["worktree"])
            self.assertTrue(record["merged_at"])
            self.assertIn(path, read_file(os.path.join(self.workspace.units_dir, "%s.diff" % name)))
        self.assertEqual(read_file(os.path.join(self.project, "b.py")), "B = 2\n")
        self.assertFalse(os.path.exists(self.units_parent))
        # Both pieces of one pass: one attempt.
        self.assertEqual(self.used(), 1)
        self.assertEqual([event["attempt_spent"] for event in self.implementer_events()], [True, False])

    def in_place_base(self) -> str:
        base = ws.write_tree(self.project, worktrees_mod.excludes(self.workspace))
        self.assertTrue(base)
        return base

    def test_cancel_in_place_unit_names_the_edits_left_in_the_tree(self):
        self.approve(CHAIN)
        base = self.in_place_base()
        self.set_records(
            {"a": {"status": "running", "job": "implementer-1", "in_place": True, "base_tree": base}}
        )
        self.write("a.py", "A = 1\n")
        cancelled = units_run.cancel(self.workspace, "a", "implementer-1")
        self.assertEqual(cancelled, units_run.Cancelled(False, ["a.py"]))
        self.assertEqual(self.record("a")["status"], "cancelled")
        self.assertEqual(read_file(os.path.join(self.project, "a.py")), "A = 1\n")

    def test_jobs_cancel_of_an_in_place_unit_says_its_edits_stay(self):
        self.approve(CHAIN)
        base = self.in_place_base()
        self.set_records(
            {"a": {"status": "running", "job": "implementer-1", "in_place": True, "base_tree": base}}
        )
        jobs_mod.write_job(
            self.workspace,
            {
                "id": "implementer-1",
                "status": "running",
                "started_at": ws.utcnow(),
                "pid": 4242,
                "pid_started": "t0",
                "unit": "a",
            },
        )
        self.write("a.py", "A = 1\n")
        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: True),
            mock.patch.object(execution_tree, "process_started", lambda pid: "t0"),
            mock.patch.object(execution_tree, "kill_tree", lambda pid, grace, verified: True),
        ):
            code, _, err = run_cli("jobs", "cancel", "implementer-1")
        self.assertEqual(code, 0, err)
        self.assertIn("warning: a ran in place; its edits stay in the working tree: a.py", err)
        self.assertEqual(self.record("a")["status"], "cancelled")

    def test_jobs_cancel_of_a_unit_whose_worktree_stays_says_so(self):
        self.approve(PAIR)
        tree = os.path.join(self.units_parent, "deadbeef-a")
        self.set_records(
            {"a": {"status": "running", "job": "implementer-1", "in_place": False, "worktree": tree}}
        )
        jobs_mod.write_job(
            self.workspace,
            {
                "id": "implementer-1",
                "status": "running",
                "started_at": ws.utcnow(),
                "pid": 4242,
                "pid_started": "t0",
                "unit": "a",
            },
        )
        with (
            mock.patch.object(execution_tree, "pid_alive", lambda pid: True),
            mock.patch.object(execution_tree, "process_started", lambda pid: "t0"),
            mock.patch.object(execution_tree, "kill_tree", lambda pid, grace, verified: True),
            mock.patch.object(worktrees_mod, "remove", return_value=False) as removed,
        ):
            code, _, err = run_cli("jobs", "cancel", "implementer-1")
        self.assertEqual(code, 0, err)
        removed.assert_called_once()
        self.assertIn("warning: a's worktree could not be removed; units clean tries again", err)
        record = self.record("a")
        self.assertEqual((record["status"], record["worktree"]), ("cancelled", tree))

    def test_run_unit_in_place_failure_keeps_its_base_and_blocks_nothing(self):
        self.approve(CHAIN)
        base = self.in_place_base()
        self.edits = {"a.py": "A = 1\n"}
        os.environ["DEV_ORCHESTRA_MOCK_FAIL"] = "1"
        self.assertEqual(self.run_unit("a")[0], 1)
        del os.environ["DEV_ORCHESTRA_MOCK_FAIL"]
        record = self.record("a")
        self.assertEqual((record["status"], record["in_place"], record["base_tree"]), ("failed", True, base))
        self.assertIsNone(record["worktree"])
        # Not left running in place: it runs again, from the same base, and then b starts.
        self.edits = {"a.py": "A = 2\n"}
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.record("a")["status"], self.record("a")["base_tree"]), ("merged", base))
        self.edits = {"b.py": "B = 1\n"}
        code, _, err = self.run_unit("b")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("b")["status"], "merged")
        self.assertFalse(os.path.exists(self.units_parent))

    def test_rerun_in_place_after_a_cancelled_run_keeps_its_base(self):
        self.approve(CHAIN)
        base = self.in_place_base()
        # The cancelled run's edit, still in the tree.
        self.write("a.py", "A = 1\n")
        self.set_records(
            {"a": {"status": "cancelled", "job": "implementer-1", "in_place": True, "base_tree": base}}
        )
        self.edits = {"a.py": "A = 1\nA2 = 2\n"}
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 0, err)
        record = self.record("a")
        self.assertEqual((record["status"], record["base_tree"]), ("merged", base))
        diff = read_file(os.path.join(self.workspace.units_dir, "a.diff"))
        self.assertIn("+A = 1", diff)
        self.assertIn("+A2 = 2", diff)
        self.assertEqual(record["outside_files"], [])


class TestPassBudget(UnitRunCase):
    def test_ledger_pass_exhausted_exit_3(self):
        three = [*PAIR, {"name": "c", "files": ["c.py"]}]
        run_cli("config", "set", "budgets.implementer", "1")
        self.approve(three)
        os.environ["DEV_ORCHESTRA_MOCK_FAIL"] = "1"
        self.assertEqual(self.run_unit("a")[0], 1)
        # A rerun in the same pass spends an attempt, and there is none left.
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 3, err)
        self.assert_no_worktree()
        self.assertEqual(self.record("a")["status"], "failed")
        del os.environ["DEV_ORCHESTRA_MOCK_FAIL"]
        # A piece of the open pass that has not run yet still runs.
        self.assertEqual(self.run_unit("b")[0], 0)
        self.assertEqual(self.used(), 1)
        # A new pass spends an attempt.
        self.approve(three, extra="\nRevised.\n")
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 3, err)
        self.assert_no_worktree()
        self.assertEqual(self.record("a"), {})
        # A spent total_delegated_runs refuses a rerun of a failed unit and the
        # pass's later pieces alike.
        run_cli("config", "set", "budgets.implementer", "10")
        os.environ["DEV_ORCHESTRA_MOCK_FAIL"] = "1"
        self.assertEqual(self.run_unit("a")[0], 1)
        del os.environ["DEV_ORCHESTRA_MOCK_FAIL"]
        run_cli("config", "set", "budgets.total_delegated_runs", "3")
        for name in ("a", "b", "c"):
            with self.subTest(name=name):
                code, _, err = self.run_unit(name)
                self.assertEqual(code, 3, err)
                self.assertIn("its budget of 3 delegated runs", err)
                self.assert_no_worktree()
        self.approve(three, extra="\nRevised again.\n")
        code, _, err = self.run_unit("a")
        self.assertEqual(code, 3, err)
        self.assert_no_worktree()


class TestDetached(UnitRunCase):
    """``--detach``: the parent claims the unit and starts a worker, run here in-process."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(execution_tree, "end_children_on_sigterm"))
        #: Each worker's argv, as `jobs.start` would have spawned it.
        self.workers: List[List[str]] = []
        entry = jobs_mod._entry_point()

        def popen(command: List[str], *args: Any, **kwargs: Any) -> Any:
            self.assertEqual(command[1], entry)
            self.workers.append(list(command[2:]))
            return types.SimpleNamespace(pid=os.getpid())

        fake = types.SimpleNamespace(Popen=popen, DEVNULL=subprocess.DEVNULL)
        self.enterContext(mock.patch.object(jobs_mod, "subprocess", fake))

    def start(self, name: str) -> Dict[str, Any]:
        code, out, err = self.run_unit(name, "--detach", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.workers), 1)
        return json.loads(out)

    def job(self, job_id: str) -> Dict[str, Any]:
        found = jobs_mod.read_job(self.workspace, job_id)
        assert found is not None
        return found

    def test_run_unit_detached_worker_runs_in_the_worktree(self):
        self.approve(PAIR)
        self.edits = {"a.py": "A = 1\n"}
        job = self.start("a")
        record = self.record("a")
        self.assertEqual(record["status"], "running")
        self.assertEqual(record["job"], job["id"])
        self.assertEqual((job["unit"], job["worktree"]), ("a", record["worktree"]))
        argv = self.workers[0]
        self.assertEqual(argv[argv.index("--unit") + 1], "a")
        self.assertEqual(self.calls, [])

        code, _, err = run_cli(*argv)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls[0]["cwd"], record["worktree"])
        self.assertTrue(self.calls[0]["prompt"].startswith("# Work unit: a (feature)\n"))
        code, out, err = run_cli("jobs", "wait", job["id"], "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "succeeded")
        record = self.record("a")
        self.assertEqual(record["status"], "succeeded")
        self.assertEqual(record["job"], job["id"])
        self.assertIsNone(record["worktree"])
        self.assert_no_worktree()
        # One attempt, spent by the parent.
        self.assertEqual(self.used(), 1)

    def test_run_unit_detached_warns_once_by_the_parent(self):
        self.approve([{"name": "a", "files": ["scripts/other.py"]}, {"name": "b", "files": ["b.py"]}])
        code, _, parent_err = self.run_unit("a", "--detach", "--json")
        self.assertEqual(code, 0, parent_err)
        warned = [line for line in parent_err.splitlines() if line.startswith("warning: --unit a:")]
        self.assertEqual(len(warned), 1, parent_err)
        self.assertIn("scripts/other.py is not in Files to Modify", warned[0])
        code, _, worker_err = run_cli(*self.workers[0])
        self.assertEqual(code, 0, worker_err)
        self.assertNotIn("warning: --unit a:", worker_err)

    def test_run_unit_detach_whose_worker_could_not_start_fails_the_unit(self):
        self.approve(PAIR)
        failed = {"id": "implementer-x", "status": "failed", "error": "could not start"}
        with mock.patch.object(jobs_mod, "start", return_value=failed):
            code, _, _ = self.run_unit("a", "--detach", "--json")
        self.assertEqual(code, 1)
        record = self.record("a")
        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record["worktree"])
        self.assertIsNone(record["job"])
        self.assert_no_worktree()

    def test_run_unit_detached_worker_refused_when_its_worktree_is_gone(self):
        self.approve(PAIR)
        job = self.start("a")
        self.assertTrue(worktrees_mod.remove(self.project, self.record("a"), "a"))
        code, _, err = run_cli(*self.workers[0])
        self.assertEqual(code, 2)
        self.assertIn("its worktree is gone", err)
        finished = self.job(job["id"])
        self.assertEqual(finished["status"], "failed")
        self.assertIn("its worktree is gone", finished["error"])
        self.assertEqual(self.record("a")["status"], "failed")
        self.assertEqual(self.calls, [])
        self.assert_no_worktree()

    def test_run_unit_detached_worker_refused_by_a_gate_releases_the_unit(self):
        """The parent spends the attempt before handing over, so the worker
        never meets the budget; what it can meet is a gate, such as an
        approval gone stale."""
        self.approve(PAIR)
        job = self.start("a")
        ws.write_text(self.workspace.plan_path, plan(PAIR) + "\nChanged after the approval.\n")
        code, _, err = run_cli(*self.workers[0])
        self.assertEqual(code, 5, err)
        self.assertEqual(self.job(job["id"])["status"], "failed")
        record = self.record("a")
        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record["worktree"])
        self.assertEqual(self.calls, [])
        self.assert_no_worktree()


class TestClean(UnitRunCase):
    """``units clean``: worktrees left behind, and runs that are gone."""

    def running(self, **fields: Any) -> Dict[str, Any]:
        return {"status": "running", "in_place": False, "job": None, "started_at": ws.utcnow(), **fields}

    def test_run_unit_records_the_foreground_process(self):
        self.approve(PAIR)
        seen: Dict[str, Any] = {}
        self.during = lambda cwd: seen.update(self.record("a"))
        self.assertEqual(self.run_unit("a")[0], 0)
        self.assertEqual(seen["pid"], os.getpid())
        self.assertIsNone(seen["job"])

    def test_units_clean_fails_a_foreground_run_that_is_gone(self):
        self.approve(PAIR)
        self.set_records({"a": self.running(in_place=True, pid=4242, pid_started="t0")})
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            code, _, err = run_cli("units", "clean")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("a")["status"], "failed")
        # Nothing runs in place any more, so the other unit may start.
        self.assertEqual(self.run_unit("b")[0], 0)

    def test_units_clean_keeps_a_live_foreground_run(self):
        self.approve(PAIR)
        me = os.getpid()
        self.set_records({"a": self.running(pid=me, pid_started=execution_tree.process_started(me))})
        code, _, err = run_cli("units", "clean")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("a")["status"], "running")

    def test_units_clean_fails_a_record_with_neither_job_nor_pid_after_the_grace(self):
        self.approve(PAIR)
        self.set_records({"a": self.running(started_at="2020-01-01T00:00:00Z")})
        self.assertEqual(run_cli("units", "clean")[0], 0)
        self.assertEqual(self.record("a")["status"], "failed")

    def test_units_clean_keeps_a_record_with_neither_job_nor_pid_in_the_grace(self):
        self.approve(PAIR)
        for pid in (None, True, 0):
            with self.subTest(pid=pid):
                self.set_records({"a": self.running(pid=pid)})
                self.assertEqual(run_cli("units", "clean")[0], 0)
                self.assertEqual(self.record("a")["status"], "running")

    def test_units_clean_fails_a_foreground_run_whose_pid_was_reused(self):
        self.approve(PAIR)
        self.set_records({"a": self.running(pid=os.getpid(), pid_started="t0")})
        with (
            mock.patch.object(execution_tree, "pid_alive", return_value=True),
            mock.patch.object(execution_tree, "process_started", return_value="t1"),
        ):
            self.assertEqual(run_cli("units", "clean")[0], 0)
        self.assertEqual(self.record("a")["status"], "failed")

    def test_units_clean_fails_a_unit_whose_job_is_gone(self):
        self.approve(PAIR)
        jobs_mod.write_job(self.workspace, {"id": "implementer-gone", "status": "abandoned"})
        self.set_records({"a": self.running(job="implementer-gone")})
        code, _, err = run_cli("units", "clean")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("a")["status"], "failed")

    def test_units_clean_judges_a_unit_whose_job_record_is_missing_by_its_pid(self):
        self.approve(PAIR)
        self.set_records({"a": self.running(job="implementer-missing", started_at="2020-01-01T00:00:00Z")})
        self.assertEqual(run_cli("units", "clean")[0], 0)
        self.assertEqual(self.record("a")["status"], "failed")
        me = os.getpid()
        self.set_records(
            {
                "a": self.running(
                    job="implementer-missing", pid=me, pid_started=execution_tree.process_started(me)
                )
            }
        )
        self.assertEqual(run_cli("units", "clean")[0], 0)
        self.assertEqual(self.record("a")["status"], "running")

    def test_units_clean_leaves_a_unit_that_finished_meanwhile(self):
        """Its worker wrote how it ended after clean read the record: that is not overwritten."""
        self.approve(PAIR)
        self.set_records({"a": self.running(job="implementer-1")})

        def finished_meanwhile(workspace: ws.Workspace, record: Dict[str, Any]) -> bool:
            units_mod.update(workspace, "a", {"status": "succeeded", "result_tree": "f" * 40})
            return False

        with mock.patch.object(units_run, "may_still_run", finished_meanwhile):
            self.assertEqual(run_cli("units", "clean")[0], 0)
        record = self.record("a")
        self.assertEqual((record["status"], record["result_tree"]), ("succeeded", "f" * 40))
        self.assertNotIn("finished_at", record)

    def test_units_status_records_a_run_that_is_gone_as_failed(self):
        self.approve(CHAIN)
        self.set_records({"a": self.running(in_place=True, pid=4242, pid_started="t0")})
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual([row["status"] for row in data["units"]], ["failed", "pending"])
        self.assertTrue(data["failed"])
        self.assertEqual(data["ready"], [])
        record = self.record("a")
        self.assertEqual(record["status"], "failed")
        self.assertTrue(record["finished_at"])

    def gone_runs(self) -> Dict[str, Dict[str, Any]]:
        """Records of a running unit whose run is gone, each in another way; 4242 is dead."""
        me = os.getpid()
        jobs_mod.write_job(
            self.workspace,
            {
                "id": "implementer-dead",
                "status": "running",
                "started_at": ws.utcnow(),
                "pid": 4242,
                "pid_started": "t0",
            },
        )
        return {
            # The job is read, not the record: the record's own pid is alive.
            "a job whose worker is dead": self.running(
                in_place=True, job="implementer-dead", pid=me, pid_started=execution_tree.process_started(me)
            ),
            "a job whose file is missing": self.running(
                in_place=True, job="implementer-missing", pid=4242, pid_started="t0"
            ),
            "no pid and no job, past the grace": self.running(
                in_place=True, started_at="2020-01-01T00:00:00Z"
            ),
        }

    def dead_4242(self) -> Any:
        return mock.patch.object(execution_tree, "pid_alive", lambda pid: pid != 4242)

    def test_units_status_records_each_kind_of_gone_run_as_failed(self):
        self.approve(CHAIN)
        for kind, record in self.gone_runs().items():
            with self.subTest(kind=kind):
                self.set_records({"a": record})
                with self.dead_4242():
                    code, out, err = run_cli("units", "status", "--json")
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["units"][0]["status"], "failed")
                self.assertEqual(self.record("a")["status"], "failed")

    def test_units_status_keeps_a_record_with_neither_job_nor_pid_in_the_grace(self):
        self.approve(CHAIN)
        self.set_records({"a": self.running(in_place=True)})
        code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["units"][0]["status"], "running")
        self.assertEqual(self.record("a")["status"], "running")

    def run_b_after(self, kind: str) -> None:
        self.approve(PAIR)
        self.set_records({"a": self.gone_runs()[kind]})
        with self.dead_4242():
            code, _, err = self.run_unit("b")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.record("a")["status"], "failed")
        self.assertEqual(self.record("b")["status"], "succeeded")

    def test_run_unit_after_a_unit_whose_job_worker_is_dead(self):
        self.run_b_after("a job whose worker is dead")

    def test_run_unit_after_a_unit_whose_job_file_is_missing(self):
        self.run_b_after("a job whose file is missing")

    def test_run_unit_after_a_unit_with_neither_job_nor_pid_past_the_grace(self):
        self.run_b_after("no pid and no job, past the grace")

    def test_run_unit_refused_beside_a_unit_with_neither_job_nor_pid_in_the_grace(self):
        self.approve(PAIR)
        self.set_records({"a": self.running(in_place=True)})
        code, _, err = self.run_unit("b")
        self.assertEqual(code, 2)
        self.assertIn("a is running in place", err)
        self.assertEqual(self.record("a")["status"], "running")
        self.assertEqual(self.calls, [])

    def test_units_status_leaves_a_unit_claimed_again_meanwhile(self):
        """Another run took the unit after the read: its record is not failed."""
        self.approve(PAIR)
        self.set_records({"a": self.running(pid=4242, pid_started="t0")})
        me = os.getpid()

        def claimed_meanwhile(workspace: ws.Workspace, record: Dict[str, Any]) -> bool:
            units_mod.update(workspace, "a", {"pid": me, "pid_started": "t1"})
            return False

        with mock.patch.object(units_run, "may_still_run", claimed_meanwhile):
            code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["units"][0]["status"], "running")
        record = self.record("a")
        self.assertEqual((record["status"], record["pid"]), ("running", me))
        self.assertNotIn("finished_at", record)

    def test_units_status_keeps_a_live_run(self):
        self.approve(PAIR)
        me = os.getpid()
        self.set_records({"a": self.running(pid=me, pid_started=execution_tree.process_started(me))})
        code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["units"][0]["status"], "running")
        self.assertFalse(data["failed"])
        self.assertEqual(data["ready"], ["b"])
        self.assertEqual(self.record("a")["status"], "running")

    def test_units_status_leaves_a_unit_that_finished_meanwhile(self):
        self.approve(PAIR)
        self.set_records({"a": self.running(job="implementer-1")})

        def finished_meanwhile(workspace: ws.Workspace, record: Dict[str, Any]) -> bool:
            units_mod.update(workspace, "a", {"status": "succeeded", "result_tree": "f" * 40})
            return False

        with mock.patch.object(units_run, "may_still_run", finished_meanwhile):
            code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["units"][0]["status"], "succeeded")
        record = self.record("a")
        self.assertEqual((record["status"], record["result_tree"]), ("succeeded", "f" * 40))
        self.assertNotIn("finished_at", record)

    def test_units_clean_keeps_a_running_unit_worktree(self):
        self.approve(PAIR)
        me = os.getpid()
        job = {"id": "implementer-live", "status": "running", "started_at": ws.utcnow()}
        jobs_mod.write_job(
            self.workspace, {**job, "pid": me, "pid_started": execution_tree.process_started(me)}
        )
        tree = os.path.join(self.units_parent, "deadbeef-a")
        kept = os.path.join(tree, "a.py")
        ws.write_text(kept, "A = 1\n")
        self.set_records({"a": self.running(job="implementer-live", worktree=tree)})
        code, out, err = run_cli("units", "clean")
        self.assertEqual(code, 0, err)
        self.assertIn("a is running; its worktree stays", out)
        self.assertEqual(read_file(kept), "A = 1\n")
        self.assertEqual(self.record("a")["status"], "running")

    def test_units_clean_never_removes_what_is_not_a_unit_worktree(self):
        self.approve(PAIR)
        victims = [
            os.path.join(self.tmp, "victim"),
            os.path.join(self.units_parent, "deadbeef-b"),
            self.project,
        ]
        for victim in victims[:2]:
            ws.write_text(os.path.join(victim, "keep.txt"), "kept\n")
        for victim in victims:
            with self.subTest(victim=victim):
                self.set_records({"a": {"status": "failed", "in_place": False, "worktree": victim}})
                code, _, err = run_cli("units", "clean")
                self.assertEqual(code, 1)
                self.assertIn("could not remove a's worktree", err)
                self.assertEqual(self.record("a")["worktree"], victim)
        for victim in victims[:2]:
            self.assertEqual(read_file(os.path.join(victim, "keep.txt")), "kept\n")
        self.assertEqual(read_file(os.path.join(self.project, "app.py")), "print('hello')\n")


if __name__ == "__main__":
    unittest.main()
