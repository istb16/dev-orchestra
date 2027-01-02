"""The guarded run, ``test`` and ``stop clear``.

The foreground cases run a writing role on ``mock`` under
``verified.probing()`` (``helpers.mock_writing``), with its edits from
``<role>.edits.json``, or ``test`` with a frozen command that does the same,
and an in-process spy on ``workspace.git`` and ``subprocess`` that marks the
moment the stop is recorded: no git call may follow it. The home is a temp
``DEV_ORCHESTRA_HOME``, checked to resolve inside the test's temp directory.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import types
import unittest
from typing import Any, ClassVar, Dict, Iterator, List, Tuple
from unittest import mock

from helpers import CliCase, has_git, make_dir_link, mock_writing, run_cli

from orchestra import approval as approval_mod
from orchestra import config as config_mod
from orchestra import (
    execution,
    home_state,
    prompts,
    roles,
    stage_gate,
    stage_runner,
    stages_build,
    units_run,
    verified,
    worker,
    worktrees,
)
from orchestra import jobs as jobs_mod
from orchestra import ledger as ledger_mod
from orchestra import protected as protected_mod
from orchestra import units as units_mod
from orchestra import workspace as ws
from orchestra.providers import MODE_IMPLEMENT, MODE_PLAN, RunResult, get_provider
from orchestra.providers import base as provider_base
from orchestra.providers import mock as mock_provider

NOTE = "Stop looked at: the commit was mine, carry on."

OK_COMMAND = [sys.executable, "-c", "print('suite ok')"]
FAILING_COMMAND = [sys.executable, "-c", "raise SystemExit(3)"]


def real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def python(code: str) -> List[str]:
    return [sys.executable, "-c", code]


class _Spawned:
    """Stands in for the worker ``jobs.start`` spawns; its pid is this live process's own."""

    def __init__(self, command: List[str], **_: Any) -> None:
        self.pid = os.getpid()


class GitSpy:
    """Every git process started in this process, and whether a scope stop was recorded before it."""

    def __init__(self) -> None:
        self.calls: List[Tuple[bool, List[str]]] = []
        self.stopped = False

    def note(self, argv: Any) -> None:
        words = [argv] if isinstance(argv, str) else [str(word) for word in argv or ()]
        if words and os.path.splitext(os.path.basename(words[0]))[0].lower() == "git":
            self.calls.append((self.stopped, words))

    @property
    def after_stop(self) -> List[List[str]]:
        return [argv for after, argv in self.calls if after]


class BuildCase(CliCase):
    """A committed repository, a started workflow, and frozen test commands of this test's choosing."""

    #: The test commands ``start`` freezes.
    COMMANDS: Tuple[List[str], ...] = (OK_COMMAND,)

    def setUp(self) -> None:
        super().setUp()
        if not has_git():
            self.skipTest("git is required")
        # The home every record of this test goes to: inside the temp directory.
        home = home_state.home_dir()
        self.assertEqual(os.path.commonpath([real(home), real(self.tmp)]), real(self.tmp))
        self.write(".gitignore", ".venv/\n.dev-orchestra.yaml\n")
        self.write("src/app.py", "print('app')\n")
        self.commit_all("base")
        self.configure(tests={"commands": [list(c) for c in self.COMMANDS]})
        self.start()
        self.store = home_state.open_store(self.project)
        self.assertEqual(real(self.store.home), real(self.config_home))

    # -- records ----------------------------------------------------------

    def starts_here(self) -> None:
        """Make the commit ``HEAD`` names the one the workflow started from."""
        path = self.store.workflow_path(self.workspace().workflow)
        entry = ws.read_json(path, {})
        entry[home_state.REVIEW_BASE_KEY] = self.git("rev-parse", "HEAD").stdout.strip()
        ws.write_json(path, entry)

    def implemented(self, stage: str = "implementer") -> None:
        self.workspace().record_event(stage, "ok", {})

    def state(self) -> Dict[str, Any]:
        return self.workspace().read_state()

    def edits(self, role: str, **edits: Any) -> None:
        with open(os.path.join(self.mock_dir, "%s.edits.json" % role), "w", encoding="utf-8") as handle:
            json.dump(edits, handle)

    def relative(self, path: str) -> str:
        return os.path.relpath(path, self.project).replace(os.sep, "/")

    # -- the spy ----------------------------------------------------------

    @contextlib.contextmanager
    def git_spy(self) -> Iterator[GitSpy]:
        spy = GitSpy()
        real_run, real_popen, real_git = subprocess.run, subprocess.Popen, ws.git
        real_record = home_state.record_stop

        def run(*args: Any, **kwargs: Any) -> Any:
            spy.note(args[0] if args else kwargs.get("args"))
            return real_run(*args, **kwargs)

        class Popen(real_popen):  # type: ignore[valid-type, misc]
            def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
                spy.note(args)
                super().__init__(args, *rest, **kwargs)

        def git(args: Any, *rest: Any, **kwargs: Any) -> Any:
            spy.note(["git", *args])
            return real_git(args, *rest, **kwargs)

        def record_stop(*args: Any, **kwargs: Any) -> Any:
            found = real_record(*args, **kwargs)
            spy.stopped = True
            return found

        with (
            mock.patch.object(subprocess, "run", run),
            mock.patch.object(subprocess, "Popen", Popen),
            mock.patch.object(ws, "git", git),
            mock.patch.object(home_state, "record_stop", record_stop),
        ):
            yield spy

    def assert_stopped(self, kind: str, spy: GitSpy, found: Any = None) -> Dict[str, Any]:
        """The stop is in the home and in ``state.json`` with ``kind``, and no git call came after it."""
        self.assertTrue(spy.stopped, "no stop was recorded")
        self.assertEqual(spy.after_stop, [], "git ran after the stop")
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual(stop.get("kind"), kind, stop)
        self.assertEqual((self.state().get("scope_stop") or {}).get("kind"), kind)
        if found is not None:
            self.assertEqual(found.stop.get("kind"), kind)
        self.assertEqual(home_state.live_markers(self.store), [], "the live marker was left")
        return stop

    # -- a writing run ----------------------------------------------------

    def writing_run(
        self, role: str = "implementer", kind: str = "implement", cwd: str = "", run: Any = None, **guard: Any
    ) -> Tuple[stage_runner.Guarded, GitSpy]:
        provider = get_provider("mock")
        where = cwd or self.project

        def launch() -> RunResult:
            return provider.run("do the work", MODE_IMPLEMENT, where, None, role=role)

        with mock_writing(), self.git_spy() as spy:
            found = stage_runner.guarded(
                self.workspace(),
                self.store,
                kind,
                where,
                run or launch,
                stage=kind,
                loaded=config_mod.load(self.project),
                provider=provider,
                role=role,
                **guard,
            )
        return found, spy


class TestGuardedWritingRuns(BuildCase):
    """``stage_runner.guarded``, called directly."""

    def test_a_clean_run_reports_its_change_set(self):
        self.edits("implementer", files={"src/app.py": "print('changed')\n", "src/new.py": "x = 1\n"})
        found, spy = self.writing_run()
        self.assertIsNone(found.stop)
        self.assertTrue(found.value.ok)
        self.assertEqual(sorted(found.changed), ["src/app.py", "src/new.py"])
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertNotIn("scope_stop", self.state())
        self.assertFalse(spy.stopped)

    def test_a_an_in_place_commit(self):
        self.edits("implementer", files={"src/app.py": "print('committed')\n"}, commit=True)
        found, spy = self.writing_run()
        stop = self.assert_stopped("ref", spy, found)
        self.assertTrue(any("refs/heads" in line or "HEAD" in line for line in stop["detail"]), stop)

    def test_e_the_implementer_edits_state_json(self):
        self.edits("implementer", files={self.relative(self.workspace().state_path): "{}"})
        found, spy = self.writing_run()
        self.assert_stopped("workflow", spy, found)
        self.assertEqual(spy.calls[-1][0], False, "a git call followed the run before the stop")

    def test_f_the_implementer_edits_cast_json(self):
        cast = os.path.join(self.workspace().dir, "cast.json")
        self.edits("implementer", files={self.relative(cast): '{"schema": 1}'})
        found, spy = self.writing_run()
        self.assert_stopped("workflow", spy, found)

    def fix_tree(self) -> str:
        """A fix worktree, as ``fix`` makes one (the fixer runs only in a linked worktree)."""
        return str(worktrees.create(self.workspace(), "fix-r1")["worktree"])

    def test_g_the_fixer_writes_protected_paths(self):
        tree = self.fix_tree()
        for path in (".dev-orchestra.yaml", ".claude/settings.json"):
            with self.subTest(path=path):
                home_state.clear_stop(self.store)
                state = self.state()
                state.pop("scope_stop", None)
                self.workspace().write_state(state)
                self.edits("fixer", files={path: "x: 1\n"})
                found, spy = self.writing_run(role="fixer", kind="fix", cwd=tree)
                stop = self.assert_stopped("protected", spy, found)
                self.assertTrue(any(path in label for label in stop["detail"]), stop)
                os.remove(os.path.join(tree, *path.split("/")))
                self.assertTrue(os.path.isdir(tree), "the worktree was removed")

    def test_g_the_fixer_writes_a_protected_directory_in_another_case(self):
        """``.CLAUDE/`` is ``.claude/`` where the filesystem folds case, and is protected everywhere."""
        tree = self.fix_tree()
        self.edits("fixer", files={".CLAUDE/commands/x.md": "run me\n"})
        found, spy = self.writing_run(role="fixer", kind="fix", cwd=tree)
        stop = self.assert_stopped("protected", spy, found)
        self.assertTrue(any(".CLAUDE" in label for label in stop["detail"]), stop)

    def test_g_a_protected_file_touched_without_a_change(self):
        """The mtime in the baseline is what makes a touch with the same bytes a write."""
        path = self.write(".claude/settings.json", '{"kept": true}\n')
        os.utime(path, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))
        self.edits("implementer", touch=[".claude/settings.json"])
        found, spy = self.writing_run()
        stop = self.assert_stopped("protected", spy, found)
        self.assertTrue(any(".claude/settings.json" in label for label in stop["detail"]), stop)
        self.assertEqual(ws.read_text(path), '{"kept": true}\n')

    def test_g_an_empty_protected_directory_the_cli_makes_is_no_stop(self):
        """Claude Code makes ``.claude/.cc-writes`` where it runs; a file written there still stops."""
        for role, kind, cwd in (
            ("implementer", "implement", self.project),
            ("fixer", "fix", self.fix_tree()),
        ):
            for name in ("", "left"):
                with self.subTest(role=role, name=name):
                    self.assertFalse(os.path.exists(os.path.join(cwd, ".claude")))

                    def launch(cwd: str = cwd, name: str = name) -> RunResult:
                        made = os.path.join(cwd, ".claude", ".cc-writes")
                        os.makedirs(made)
                        if name:
                            ws.write_text(os.path.join(made, name), "x\n")
                        return RunResult(True, 0, "", "", ["mock"], 0.0)

                    found, spy = self.writing_run(role=role, kind=kind, cwd=cwd, run=launch)
                    if name:
                        stop = self.assert_stopped("protected", spy, found)
                        self.assertIn("cwd:.claude/.cc-writes/left", stop["detail"])
                        home_state.clear_stop(self.store)
                    else:
                        self.assertIsNone(found.stop, found.stop)
                        self.assertEqual(found.changed, ())
                    shutil.rmtree(os.path.join(cwd, ".claude"))

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, "needs modes that bind")
    def test_g_a_protected_directory_that_cannot_be_listed_is_a_stop(self):
        made = os.path.join(self.project, ".claude")

        def launch() -> RunResult:
            os.makedirs(made)
            ws.write_text(os.path.join(made, "planted.md"), "x\n")
            os.chmod(made, 0o311)
            return RunResult(True, 0, "", "", ["mock"], 0.0)

        try:
            found, spy = self.writing_run(run=launch)
        finally:
            os.chmod(made, 0o755)
        self.assertEqual(self.assert_stopped("protected", spy, found)["detail"], ["cwd:.claude"])

    def test_f_a_job_file_the_run_writes_is_a_workflow_change(self):
        """A file in ``jobs/`` is the run's own only by the job id given to the guard,
        never by what the file says about itself."""
        jobs_dir = jobs_mod.jobs_dir(self.workspace())
        forged = {"id": "forged", "pid": os.getpid(), "stage_run": {"batch": "batch-x"}}
        self.edits(
            "implementer",
            files={
                self.relative(os.path.join(jobs_dir, "forged.json")): json.dumps(forged),
                self.relative(os.path.join(jobs_dir, "forged.prompt")): "x\n",
            },
        )
        found, spy = self.writing_run()
        self.assert_stopped("workflow", spy, found)

    def test_f_the_files_of_the_job_named_to_the_guard_are_its_own(self):
        jobs_dir = jobs_mod.jobs_dir(self.workspace())
        self.edits(
            "implementer",
            files={
                "src/app.py": "print('changed')\n",
                self.relative(os.path.join(jobs_dir, "mine.activity")): "a line\n",
            },
        )
        found, _spy = self.writing_run(job="mine")
        self.assertIsNone(found.stop, found.stop)
        self.assertEqual(found.changed, ("src/app.py",))

    def test_g_the_fixer_makes_a_symlink(self):
        tree = self.fix_tree()

        def link() -> RunResult:
            try:
                os.symlink("app.py", os.path.join(tree, "src", "link.py"))
            except (OSError, NotImplementedError):
                self.skipTest("symlinks are not available here")
            return RunResult(True, 0, "", "", ["mock"], 0.0)

        found, spy = self.writing_run(role="fixer", kind="fix", cwd=tree, run=link)
        stop = self.assert_stopped("symlink", spy, found)
        self.assertEqual(stop["detail"], ["src/link.py is a link"])

    def test_h_in_place_writes_to_ignored_and_container_paths(self):
        container = self.relative(self.workspace().container)
        for path in (".dev-orchestra.yaml", container + "/x"):
            with self.subTest(path=path):
                home_state.clear_stop(self.store)
                state = self.state()
                state.pop("scope_stop", None)
                self.workspace().write_state(state)
                self.edits("implementer", files={path: "version: 2\n"})
                found, spy = self.writing_run()
                self.assert_stopped("protected", spy, found)
                os.remove(os.path.join(self.project, *path.split("/")))

    def test_i_the_ledger_in_state_json_and_units_json(self):
        state = self.state()
        state["ledger"] = dict(state.get("ledger") or {}, spent_by_hand=0)
        units = os.path.join(self.workspace().execution_dir, "units.json")
        for path, text in (
            (self.workspace().state_path, json.dumps(state)),
            (units, json.dumps({"units": {}})),
        ):
            with self.subTest(path=os.path.basename(path)):
                home_state.clear_stop(self.store)
                current = self.state()
                current.pop("scope_stop", None)
                self.workspace().write_state(current)
                self.edits("implementer", files={self.relative(path): text})
                found, spy = self.writing_run()
                self.assert_stopped("workflow", spy, found)

    def test_l_a_survivor_is_a_stop(self):
        def survived() -> RunResult:
            return RunResult(True, 0, "", "", ["mock"], 0.0, left_behind=True)

        found, spy = self.writing_run(run=survived)
        stop = self.assert_stopped("survivor", spy, found)
        self.assertEqual(spy.calls[-1][0], False)
        self.assertIn("still running", stop["detail"][0])

    def test_m_a_file_dirty_before_the_run_is_no_stop(self):
        """A pre-existing dirty ``.claude/settings.json``."""
        self.write(".claude/settings.json", '{"dirty": true}\n')
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        found, _spy = self.writing_run()
        self.assertIsNone(found.stop)
        self.assertEqual(found.changed, ("src/app.py",))

    def test_m_a_unit_worktree_with_a_linked_venv_is_no_stop(self):
        """The link ``worktrees.create`` makes is exempt."""
        os.makedirs(os.path.join(self.project, ".venv", "lib"))
        made = worktrees.create(self.workspace(), "unit-a")
        tree = str(made["worktree"])
        self.assertIn(".venv", made["links"])
        self.edits("implementer", files={"src/app.py": "print('unit')\n"})
        found, _spy = self.writing_run(kind="unit", cwd=tree, links=list(made["links"]), batch="batch-m")
        self.assertIsNone(found.stop, found.stop)
        self.assertIsNone(found.elsewhere)
        # A unit's change set is its coordinator's to read: the same check, after the batch.
        paths = protected_mod.ProtectedSet.build(self.workspace(), config_mod.load(self.project), ())
        place = stage_runner.UnitPlace("unit-a", tree, found.base_tree, tuple(made["links"]), {}, paths)
        checked = stage_runner.result_check(
            self.workspace(),
            tree,
            place.base_tree,
            worktrees.excludes(self.workspace(), made["links"]),
            place.links,
            kind="unit",
            paths=place.paths,
        )
        self.assertIsNone(checked.hit)
        self.assertEqual(checked.changed, ("src/app.py",))
        self.assertTrue(checked.tree)
        self.assertTrue(os.path.isdir(tree), "the worktree was removed")

    def test_a_refused_launch_runs_nothing(self):
        """Step 1: ``launch_problems`` refuses the mock outside probing; nothing is captured."""
        provider = get_provider("mock")
        ran: List[bool] = []
        with self.git_spy() as spy, self.assertRaises(stage_runner.GuardError):
            stage_runner.guarded(
                self.workspace(),
                self.store,
                "implement",
                self.project,
                lambda: ran.append(True),
                stage="implement",
                loaded=config_mod.load(self.project),
                provider=provider,
                role="implementer",
            )
        self.assertEqual(ran, [])
        self.assertEqual(spy.calls, [], "something was captured")
        self.assertEqual(home_state.live_markers(self.store), [])

    def test_an_unknown_kind_or_a_writing_run_without_its_role(self):
        workspace = self.workspace()
        loaded = config_mod.load(self.project)
        for kind in ("deploy", "fix"):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                stage_runner.guarded(
                    workspace, self.store, kind, self.project, lambda: None, stage="x", loaded=loaded
                )


class TestTheTestStage(BuildCase):
    """2.4: ``test`` through the CLI."""

    started = 0

    def set_commands(self, *commands: List[str], guard: bool = True) -> None:
        """Start a fresh workflow whose frozen commands are ``commands``, with an implement recorded."""
        block: Dict[str, Any] = {"commands": [list(c) for c in commands]}
        if not guard:
            block["guard"] = False
        self.configure(tests=block)
        self.started += 1
        self.set_env("DEV_ORCHESTRA_WORKFLOW", "w%d" % self.started)
        self.start()
        self.implemented()

    def workspace(self):  # type: ignore[override]
        return ws.Workspace(self.project, workflow=os.environ["DEV_ORCHESTRA_WORKFLOW"])

    def next_state_path(self) -> str:
        """The ``state.json`` of the workflow the next :meth:`set_commands` starts."""
        return ws.Workspace(self.project, workflow="w%d" % (self.started + 1)).state_path

    def test_refused_until_a_writing_run_is_recorded(self):
        before = self.state_bytes()
        code, _out, err = run_cli("test")
        self.assertEqual(code, 2, err)
        self.assertIn("no implement or fix", err)
        self.assertEqual(self.state_bytes(), before)

    def test_a_passing_run_records_the_tree_and_pins_the_event(self):
        self.implemented()
        code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        events = stage_gate.recorded_tests(self.state())
        self.assertEqual([(e["stage"], e["status"]) for e in events], [("test", "ok")])
        event = events[0]
        self.assertTrue(event["tree"])
        self.assertIs(event["guarded"], True)
        self.assertEqual(event["commands"][0]["command"], OK_COMMAND)
        self.assertIn("suite ok", ws.read_text(os.path.join(self.workspace().execution_dir, "test.log")))
        problem = home_state.gate_problem(
            self.store, self.workspace().workflow, stage_gate.TEST_EVENTS, events
        )
        self.assertEqual(problem, "")

    def test_a_failing_command_exits_1_and_after_a_fix_it_is_a_re_test(self):
        self.set_commands(FAILING_COMMAND, OK_COMMAND)
        code, out, err = run_cli("test")
        self.assertEqual(code, 1, out + err)
        event = stage_gate.recorded_tests(self.state())[-1]
        self.assertEqual((event["stage"], event["status"]), ("test", "failed"))
        self.assertEqual(len(event["commands"]), 1, "the run went on after a failure")
        self.implemented("review_fixer")
        self.assertEqual(run_cli("test")[0], 1)
        self.assertEqual(stage_gate.recorded_tests(self.state())[-1]["stage"], "re-test")

    def test_k_a_test_that_commits(self):
        script = (
            "import subprocess\n"
            "open('src/new.py', 'w').write('x = 1\\n')\n"
            "subprocess.run(['git', 'add', '-A'], check=True)\n"
            "subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c',"
            " 'commit.gpgsign=false', 'commit', '-qm', 'x', '--no-verify'], check=True)\n"
        )
        self.set_commands(python(script))
        with self.git_spy() as spy:
            code, _out, err = run_cli("test")
        self.assertEqual(code, 10, err)
        self.assertIn("scope stop (ref)", err)
        self.assert_stopped("ref", spy)
        self.assertEqual(stage_gate.recorded_tests(self.state()), [], "an event was recorded")
        self.assertFalse(os.path.exists(os.path.join(self.workspace().execution_dir, "test.log")))

    def test_a_stop_says_how_the_commands_ended_and_records_nothing(self):
        script = "import os; os.makedirs('.claude'); open('.claude/settings.json', 'w').write('{}')"
        self.set_commands(OK_COMMAND, python(script))
        code, _out, err = run_cli("test")
        self.assertEqual(code, 10, err)
        said = err[err.index("how the commands ended, not recorded") :].splitlines()[1:]
        self.assertEqual([line.rsplit(": ", 1)[1] for line in said], ["ok (exit 0)"] * 2)
        self.assertEqual(stage_gate.recorded_tests(self.state()), [])
        self.assertIn("  cwd:.claude/settings.json", err)
        self.assertNotIn(stages_build.ANOTHER_SESSION, err, "the run's own edit was put on another session")

    def test_a_worktree_made_during_the_run_is_one_line_and_named_as_a_likely_cause(self):
        script = (
            "import subprocess\n"
            "subprocess.run(['git', 'worktree', 'add', '-q', '-b', 'other', '.claude/worktrees/w'],"
            " check=True)\n"
        )
        self.set_commands(python(script))
        code, _out, err = run_cli("test")
        self.assertEqual(code, 10, err)
        found = [line for line in err.splitlines() if "worktrees/w" in line and line.startswith("  cwd:")]
        self.assertEqual(len(found), 1, err)
        self.assertRegex(found[0], r"^  cwd:\.claude/worktrees/w: [2-9]\d* path\(s\) changed$")
        self.assertIn(stages_build.ANOTHER_SESSION, err)
        detail = self.state()["scope_stop"]["detail"]
        self.assertIn("cwd:.claude/worktrees/w/src/app.py", detail, "the record lost a path")

    def test_the_paths_of_one_worktree_are_one_line_wherever_the_run_was(self):
        for label in ("cwd", "root", "beta: cwd", "beta: root"):
            with self.subTest(label=label):
                items = ["%s:.claude/worktrees/w/%s" % (label, name) for name in "ab"]
                lines = stages_build._shown_detail(items)
                self.assertEqual(lines[0], "  %s:.claude/worktrees/w: 2 path(s) changed" % label)
                self.assertEqual(lines[1:], [stages_build.ANOTHER_SESSION])

    def test_only_branches_and_app_worktrees_are_put_on_another_session(self):
        branch = [
            "ref refs/heads/s created at 1",
            "reflog common:logs/refs/heads/s changed (None -> 1 bytes)",
        ]
        for items, hinted in (
            (branch, True),
            ([*branch, "cwd:.claude/worktrees/w/a"], True),
            ([*branch, "ref HEAD moved from 1 to 2"], False),
            (["cwd:.claude/worktrees/w/a", "cwd:.claude/settings.json"], False),
            (["cwd:.github/workflows/ci.yml"], False),
            (["ref refs/remotes/origin/main moved from 1 to 2"], False),
            ([None], False),
            (["root:.claude", "root:.claude/worktrees", "root:.claude/worktrees/w/a"], True),
            (["beta: root:.claude/worktrees/w/a", "beta: cwd:.claude"], True),
            (["beta: root:.claude/worktrees/w/a", "beta: root:.claude/settings.json"], False),
        ):
            with self.subTest(items=items):
                lines = stages_build._stop_lines({"kind": "ref", "detail": items})
                self.assertEqual(stages_build.ANOTHER_SESSION in lines, hinted)

    def test_k_a_test_that_edits_state_json(self):
        script = "open(%r, 'a').write(' ')\n" % self.next_state_path()
        self.set_commands(python(script))
        with self.git_spy() as spy:
            code, _out, err = run_cli("test")
        self.assertEqual(code, 10, err)
        self.assert_stopped("workflow", spy)

    def orphan_pid_file(self) -> str:
        """Where a test command writes the pid of the sleeper it leaves; killed when the test ends."""
        path = os.path.join(self.tmp, "orphan-%d.pid" % len(os.listdir(self.tmp)))

        def kill() -> None:
            try:
                with open(path, encoding="utf-8") as handle:
                    pid = int(handle.read().strip())
            except (OSError, ValueError):
                return
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)

        self.addCleanup(kill)
        return path

    def test_l_a_test_that_leaves_a_process_holding_its_output(self):
        script = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'], stdout=1, stderr=2)\n"
            "open(%r, 'w').write(str(p.pid))\n" % self.orphan_pid_file()
        )
        self.set_commands(python(script))
        with self.git_spy() as spy:
            code, _out, err = run_cli("test")
        self.assertEqual(code, 10, err)
        self.assert_stopped("survivor", spy)

    @unittest.skipIf(sys.platform.startswith("win"), "a process group is POSIX")
    def test_l_a_test_that_leaves_a_group_member_running(self):
        script = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'],"
            " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "open(%r, 'w').write(str(p.pid))\n" % self.orphan_pid_file()
        )
        self.set_commands(python(script))
        with self.git_spy() as spy:
            code, _out, err = run_cli("test")
        self.assertEqual(code, 10, err)
        self.assert_stopped("survivor", spy)

    def test_a_test_that_rewrites_source_is_recorded_failed_on_the_tree_it_was_given(self):
        """The tree recorded is the one the commands started on; one they changed is no pass."""
        script = "open('src/app.py', 'w').write(\"print('formatted')\\n\")\n"
        self.set_commands(python(script))
        given = ws.write_tree(self.project)
        code, out, err = run_cli("test")
        self.assertEqual(code, 1, out + err)
        event = stage_gate.recorded_tests(self.state())[-1]
        self.assertEqual(event["status"], "failed")
        self.assertEqual(event["tree"], given)
        self.assertEqual(event["tree_after"], ws.write_tree(self.project))
        self.assertNotEqual(event["tree_after"], given)
        self.assertEqual(event["note"], stages_build.TREE_CHANGED_NOTE)
        self.assertIn("the tests changed the working tree", err)
        log = ws.read_text(os.path.join(self.workspace().execution_dir, "test.log"))
        self.assertIn(stages_build.TREE_CHANGED_NOTE, log)

    def test_an_event_that_cannot_be_pinned_exits_2_and_is_not_recorded(self):
        """``_record_test`` raising ``HomeStateError``."""
        self.implemented()
        with mock.patch.object(home_state, "record_gate", side_effect=OSError("the home is read-only")):
            code, out, err = run_cli("test")
        self.assertEqual(code, 2, out + err)
        self.assertIn("its event could not be pinned in the 2.0 home: the home is read-only", err)
        self.assertEqual(stage_gate.recorded_tests(self.state()), [])

    def test_the_child_environment_is_guarded(self):
        """Asserted in the child: it exits 1, and the test fails, on any leak."""
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_AUTH_SOCK"):
            self.set_env(name, "secret-" + name.lower())
        empty = os.path.join(self.tmp, "empty-gitconfig")
        with open(empty, "w", encoding="utf-8"):
            pass
        self.set_env("GIT_CONFIG_GLOBAL", empty)
        self.set_env("GIT_DEV_ORCHESTRA_PROBE", "1")
        script = (
            "import os, sys\n"
            "e = os.environ\n"
            "names = ('GH_TOKEN', 'GITHUB_TOKEN', 'GIT_ASKPASS', 'SSH_ASKPASS', 'SSH_AUTH_SOCK',"
            " 'GIT_CONFIG_GLOBAL', 'GIT_DEV_ORCHESTRA_PROBE')\n"
            "bad = [n for n in names if n in e]\n"
            "if e.get('GIT_ALLOW_PROTOCOL') != 'dev-orchestra-none': bad.append('GIT_ALLOW_PROTOCOL')\n"
            "if e.get('PATH') != %r: bad.append('PATH')\n"
            "print('leaked: ' + ', '.join(bad) if bad else 'guarded')\n"
            "sys.exit(1 if bad else 0)\n" % os.environ.get("PATH")
        )
        self.set_commands(python(script))
        code, out, err = run_cli("test")
        log = ws.read_text(os.path.join(self.workspace().execution_dir, "test.log"))
        self.assertEqual(code, 0, out + err + log)
        self.assertIn("guarded", log)

    def test_tests_guard_false_is_unguarded_and_recorded_so(self):
        self.set_env("GH_TOKEN", "kept")
        script = "import os, sys\nsys.exit(0 if os.environ.get('GH_TOKEN') == 'kept' else 1)\n"
        self.set_commands(python(script), guard=False)
        code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        self.assertIn("tests.guard is false", out)
        self.assertIs(stage_gate.recorded_tests(self.state())[-1]["guarded"], False)

    def test_a_detached_test_exits_0_or_10_through_jobs_wait(self):
        for stage_exit in (0, 10):
            with self.subTest(stage_exit=stage_exit):
                script = "open(%r, 'a').write(' ')\n" % self.next_state_path() if stage_exit else "print(1)\n"
                self.set_commands(python(script))
                stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
                before = {str(j["id"]) for j in jobs_mod.list_jobs(self.workspace())}
                with mock.patch.object(jobs_mod, "subprocess", stand_in):
                    code, out, err = run_cli("test", "--detach")
                self.assertEqual(code, 0, out + err)
                # Not ``list_jobs()[0]``: its stamp is in seconds; the earlier subtest's job can tie.
                (job,) = [j for j in jobs_mod.list_jobs(self.workspace()) if str(j["id"]) not in before]
                self.assertEqual(job["stage_run"]["stage"], "test")
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
                    mock.patch.dict(os.environ),
                ):
                    self.assertEqual(worker.main(list(job["command"]), root=self.project), stage_exit)
                record = jobs_mod.read_job(self.workspace(), job["id"]) or {}
                self.assertEqual(record.get("stage_exit"), stage_exit)
                self.assertEqual(run_cli("jobs", "wait", str(job["id"]))[0], stage_exit)


class TestAfterAStop(BuildCase):
    """Every command but status, jobs, hooks and stop clear exits 10, with no git call."""

    def setUp(self) -> None:
        super().setUp()
        self.implemented()
        stage_runner.record_scope_stop(self.workspace(), self.store, "ref", ["HEAD moved"])

    def assert_every_command_exits_10(self) -> None:
        commands = (
            ("test",),
            ("review",),
            ("fix",),
            ("implement",),
            ("accept", "--note", NOTE),
            ("design", "review"),
            ("design",),
            ("triage", "F1", "--status", "rejected"),
            ("questions", "show"),
            ("start", "--request", self.request_file),
        )
        for argv in commands:
            with self.subTest(argv=argv), self.git_spy() as spy:
                before = self.state_bytes()
                code, out, err = run_cli(*argv)
                self.assertEqual(code, 10, out + err)
                self.assertIn("stop clear", err)
                self.assertEqual(spy.calls, [], "git ran")
                self.assertEqual(self.state_bytes(), before)

    def test_each_command_exits_10_and_stop_clear_lifts_it(self):
        self.assert_every_command_exits_10()
        for argv in (("status",), ("jobs", "list")):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(*argv)[0], 0)
        # The state's record deleted by hand: the home's still stops.
        state = self.state()
        del state["scope_stop"]
        self.workspace().write_state(state)
        self.assert_every_command_exits_10()
        # And the other way round.
        home_state.clear_stop(self.store)
        state["scope_stop"] = {"kind": "ref"}
        self.workspace().write_state(state)
        self.assert_every_command_exits_10()
        home_state.record_stop(self.store, "ref", self.workspace().workflow, ["HEAD moved"])
        code, out, err = run_cli("stop", "clear", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertNotIn("scope_stop", self.state())
        cleared = [e for e in self.state()["events"] if e.get("stage") == "stop_clear"]
        self.assertEqual(cleared[-1]["note"], NOTE)
        self.assertEqual(cleared[-1]["confirmed_by"], "human")
        code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)

    def assert_10_without_git(self, *argv: str) -> None:
        with self.git_spy() as spy:
            code, out, err = run_cli(*argv)
        self.assertEqual(code, 10, out + err)
        self.assertIn("stop clear", err)
        self.assertEqual(spy.calls, [], "git ran")

    def test_a_stop_holds_from_a_subdirectory(self):
        """The top is the nearest ``.git``, found without git."""
        here = os.getcwd()
        os.chdir(os.path.join(self.project, "src"))
        # Back before tearDown removes the project: a cleanup would run after it.
        try:
            self.assert_10_without_git("test")
            # Only the state's record: it is read from the top found from below.
            home_state.clear_stop(self.store)
            self.assert_10_without_git("test")
        finally:
            os.chdir(here)

    def test_a_stop_in_the_workflow_named_by_workflow(self):
        """``--workflow`` names the workflow whose ``state.json`` is read, not the current one."""
        home_state.clear_stop(self.store)
        state = self.state()
        recorded = state.pop("scope_stop")
        self.workspace().write_state(state)
        other = ws.Workspace(self.project, workflow="other")
        other.ensure()
        other.write_state({"scope_stop": recorded})
        self.assert_10_without_git("test", "--workflow", "other")

    def test_a_stop_in_the_home_with_state_json_corrupt(self):
        """``state.json`` unreadable; the home's record alone still stops, with no git."""
        with open(self.workspace().state_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assert_10_without_git("test")

    def test_stop_clear_is_a_human_gate(self):
        for argv in (("stop", "clear"), ("stop", "clear", "--note", "one\ntwo")):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(*argv)[0], 2)
        self.set_env("GIT_ALLOW_PROTOCOL", "dev-orchestra-none")
        self.assertEqual(run_cli("stop", "clear", "--note", NOTE)[0], 2)
        self.assertIsNotNone(home_state.read_stop(self.store))

    def test_stop_clear_without_a_stop_is_refused(self):
        self.assertEqual(run_cli("stop", "clear", "--note", NOTE)[0], 0)
        code, _out, err = run_cli("stop", "clear", "--note", NOTE)
        self.assertEqual(code, 2)
        self.assertIn("nothing to clear", err)

    def test_once_cleared_each_code_stage_gives_its_own_refusal(self):
        self.assertEqual(run_cli("stop", "clear", "--note", NOTE)[0], 0)
        for argv, code, said in (
            (("implement",), 5, "not approved"),
            (("review",), 2, "no test passed on the current tree"),
            (("fix",), 2, "no code round to fix"),
            (("accept", "--note", NOTE), 2, "nothing reviewed to accept"),
        ):
            with self.subTest(argv=argv):
                err = self.refused_untouched(code, *argv)
                self.assertIn(said, err)


class TestMockEdits(BuildCase):
    """The mock's edits stay inside the run's directory, and only under probing."""

    def test_paths_that_leave_the_directory_are_refused(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        make_dir_link(os.path.join(self.project, "linked"), outside)
        paths = ["../x", "src/../../x", os.path.join(outside, "x"), "/x", "\\x", "", "linked/x"]
        if os.name == "nt":
            paths.append("C:x")
        for path in paths:
            with self.subTest(path=path), self.assertRaises(mock_provider.MockEditError):
                mock_provider.edit_target(self.project, path)
        self.assertEqual(
            real(mock_provider.edit_target(self.project, "src/new.py")),
            real(os.path.join(self.project, "src", "new.py")),
        )

    def test_a_link_to_a_case_variant_of_the_directory_is_refused(self):
        variant = os.path.join(self.tmp, os.path.basename(self.project).swapcase())
        if not os.path.exists(variant):
            os.makedirs(variant)
        make_dir_link(os.path.join(self.project, "variant"), variant)
        with self.assertRaises(mock_provider.MockEditError):
            mock_provider.edit_target(self.project, "variant/x")

    def test_the_directory_is_compared_with_its_case_folded_where_the_filesystem_folds(self):
        upper = self.project.swapcase()
        if not os.path.isdir(upper) or real(upper) != real(self.project):
            self.skipTest("this filesystem is case-sensitive")
        self.assertTrue(mock_provider.edit_target(upper, "src/new.py"))

    def test_a_refused_path_writes_nothing(self):
        self.edits("implementer", files={"src/new.py": "x\n", "../escaped.py": "x\n"})
        provider = get_provider("mock")
        with mock_writing(), self.assertRaises(mock_provider.MockEditError):
            provider.run("go", MODE_IMPLEMENT, self.project, None, role="implementer")
        self.assertFalse(os.path.exists(os.path.join(self.project, "src", "new.py")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escaped.py")))

    def test_outside_probing_the_edits_are_ignored(self):
        self.edits("questioner", files={"src/new.py": "x\n"})
        result = get_provider("mock").run("ask", MODE_PLAN, self.project, None, role="questioner")
        self.assertTrue(result.ok)
        self.assertFalse(os.path.exists(os.path.join(self.project, "src", "new.py")))

    def test_touch_and_files_under_probing(self):
        self.edits("implementer", files={"src/new.py": "a\nb\n"}, touch=["src/app.py", "src/empty.txt"])
        # Set in the past first, so only a touch can move it forward.
        past = 1_000_000_000_000_000_000
        os.utime(os.path.join(self.project, "src", "app.py"), ns=(past, past))
        before = os.stat(os.path.join(self.project, "src", "app.py")).st_mtime_ns
        with mock_writing():
            get_provider("mock").run("go", MODE_IMPLEMENT, self.project, None, role="implementer")
        with open(os.path.join(self.project, "src", "new.py"), "rb") as handle:
            self.assertEqual(handle.read(), b"a\nb\n")
        self.assertTrue(os.path.isfile(os.path.join(self.project, "src", "empty.txt")))
        self.assertGreater(os.stat(os.path.join(self.project, "src", "app.py")).st_mtime_ns, before)
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")

    def test_probing_cannot_be_set_by_the_environment_or_the_command_line(self):
        code = "from orchestra import verified; import sys; sys.exit(1 if verified.is_probing() else 0)"
        env = dict(os.environ, DEV_ORCHESTRA_PROBING="1", PROBING="1")
        scripts = os.path.dirname(os.path.dirname(os.path.abspath(verified.__file__)))
        env["PYTHONPATH"] = scripts
        found = subprocess.run(
            [sys.executable, "-c", code, "--probing"], env=env, capture_output=True, text=True, timeout=120
        )
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertFalse(verified.is_probing())


PLAN = "# Plan\n\n## Proposed Change\nPrint something else.\n\n## Files to Modify\n- `src/app.py`\n"


def units_plan(*entries: Tuple[str, List[str], List[str]]) -> str:
    """A plan with a ``## Units`` block: ``(name, files, depends_on)`` per unit, and a section each."""
    lines = ["# Plan", "", "## Goal", "Two pieces.", "", "## Files to Modify"]
    lines += ["- `%s`" % path for _name, files, _deps in entries for path in files]
    lines += ["", "## Units", "```yaml", "units:"]
    for name, files, deps in entries:
        lines += [
            "  - name: %s" % name,
            "    kind: feature",
            "    files: [%s]" % ", ".join(files),
            "    depends_on: [%s]" % ", ".join(deps),
        ]
    lines += ["```", "", "## Implementation Steps"]
    for name, _files, _deps in entries:
        lines += ["### Unit: %s" % name, "1. Do %s." % name, ""]
    return "\n".join(lines) + "\n"


class _InlineWorker:
    """Stands in for ``subprocess`` in ``jobs``: the worker a job starts runs here, to its end, at once.

    The pid is this live process's own, as the worker claims the job with it.
    """

    DEVNULL = subprocess.DEVNULL

    def __init__(self, root: str) -> None:
        self.root = root
        self.codes: List[int] = []

    def Popen(self, command: List[str], **_: Any) -> Any:
        with (
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
            mock.patch.dict(os.environ),
        ):
            self.codes.append(worker.main(list(command[2:]), root=self.root))
        return types.SimpleNamespace(pid=os.getpid())


class ImplementCase(BuildCase):
    """An approved plan of the test's choosing, and ``implement`` run in this process."""

    def approve(self, text: str = PLAN) -> None:
        workspace = self.workspace()
        ws.write_text(workspace.plan_path, text)
        _, digest = approval_mod.read_plan(workspace)
        approval_mod.record(
            workspace,
            digest,
            [],
            None,
            approval_mod.design_round(workspace),
            True,
            note="Approved: go ahead.",
            pin=lambda entry: home_state.record_gate(
                self.store, workspace.workflow, approval_mod.STAGE, entry
            ),
        )

    def implement(self, *argv: str) -> Tuple[int, str, str, _InlineWorker]:
        """``implement *argv`` under ``mock_writing``, its unit workers run inline."""
        inline = _InlineWorker(self.project)
        with mock_writing(), mock.patch.object(jobs_mod, "subprocess", inline):
            code, out, err = run_cli("implement", *argv)
        return code, out, err, inline

    def units(self) -> Dict[str, Dict[str, Any]]:
        _text, digest = approval_mod.read_plan(self.workspace())
        return units_mod.records(units_mod.load_state(self.workspace()), digest)

    def statuses(self) -> Dict[str, str]:
        return {name: str(record.get("status")) for name, record in self.units().items()}

    def events(self, stage: str) -> List[Dict[str, Any]]:
        return [e for e in self.state().get("events") or [] if e.get("stage") == stage]

    def assert_charged_as_stopped(self, stage: str, kind: str, runs: int = 1) -> None:
        """Each run the stop ended is a failed event that says so, and its cost is in the account."""
        events = self.events(stage)
        self.assertEqual(len(events), runs, events)
        for event in events:
            self.assertEqual((event["status"], event["answered"]), ("failed", False), event)
            self.assertTrue(event["invoked"], event)
        self.assertIn("scope stop (%s)" % kind, [event.get("error") for event in events])
        account = self.state()["ledger"]["tokens"]["by_stage"][stage]
        self.assertEqual(account["runs"], runs)

    def clear(self) -> None:
        """Lift a stop as ``stop clear`` would, between the cases of one test."""
        home_state.clear_stop(self.store)
        state = self.state()
        state.pop("scope_stop", None)
        self.workspace().write_state(state)

    @contextlib.contextmanager
    def by_place(self, role: str, edits: Dict[str, Dict[str, Any]], main: Any = None) -> Iterator[None]:
        """``role``'s edits chosen by where it runs: ``""`` the main tree, else the worktree whose name
        holds the key. ``main``: what to write to the main tree after a worktree run, as a person might."""
        real_apply = mock_provider._apply_edits

        def apply(name: str, cwd: str) -> None:
            key = "" if real(cwd) == real(self.project) else None
            if key is None:
                key = next((k for k in edits if k and k in os.path.basename(cwd)), "?")
            self.edits(name, **edits.get(key, {}))
            real_apply(name, cwd)
            if key and main:
                for path, text in main.items():
                    self.write(path, text)

        with mock.patch.object(mock_provider, "_apply_edits", apply):
            yield

    def code_report(self, findings: List[Dict[str, Any]], iteration: int = 1) -> None:
        """A finished code round's report, as far as ``fix`` reads one."""
        ws.write_json(
            self.workspace().consolidated_json_path,
            {"iteration": iteration, "snapshot": {"round_id": "round-%d" % iteration}, "findings": findings},
        )

    def worktree_dirs(self) -> List[str]:
        """The names of the worktrees beside the repository (``<id8>-<name>``, without the id)."""
        container = worktrees.units_dir(self.project)
        names = os.listdir(container) if os.path.isdir(container) else []
        return sorted(name.split("-", 1)[1] for name in names)


class TestImplementInPlace(ImplementCase):
    """2.5: a plan without units is one guarded run in the user's tree."""

    def test_a_clean_run_records_its_change_set(self):
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event["changed"], event["in_place"]), ("ok", ["src/app.py"], True))
        self.assertTrue(event["result_tree"])
        self.assertIn("next: test", out)
        self.assertIsNone(home_state.read_stop(self.store))

    def test_the_implementer_commits(self):
        """Through the command: exit 10, the run charged as a failed one, no git call after the stop."""
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('committed')\n"}, commit=True)
        with self.git_spy() as spy:
            code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assert_stopped("ref", spy)
        self.assert_charged_as_stopped("implementer", "ref")
        self.assertIsNone(stage_gate.last_writer(self.state()), "a stopped run counts as a write")

    def test_a_state_the_run_broke_is_left_as_it_is(self):
        """To charge the stopped run would write a new state over what can still be read by hand."""
        self.approve()
        path = self.workspace().state_path
        self.edits("implementer", files={self.relative(path): '{"events": [1'})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assertIn("what the stopped run cost is not recorded", err)
        self.assertEqual(ws.read_text(path), '{"events": [1')
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "workflow")

    def test_the_implementer_writes_what_it_may_not(self):
        """Through the command: each is a stop of its kind, and no run that wrote."""
        workspace = self.workspace()
        state = self.state()
        cases = (
            ("workflow", self.relative(workspace.state_path), json.dumps(state)),
            ("workflow", self.relative(os.path.join(workspace.dir, "cast.json")), '{"schema": 1}'),
            ("protected", ".dev-orchestra.yaml", "version: 2\n"),
            ("protected", self.relative(workspace.container) + "/x", "x\n"),
            ("workflow", self.relative(os.path.join(workspace.execution_dir, "units.json")), "{}"),
        )
        cast_path = os.path.join(workspace.dir, "cast.json")
        with open(cast_path, "rb") as handle:
            cast = handle.read()
        for kind, path, text in cases:
            with self.subTest(path=path):
                self.clear()
                self.approve()
                self.edits("implementer", files={path: text})
                with self.git_spy() as spy:
                    code, out, err, _ = self.implement()
                self.assertEqual(code, 10, out + err)
                self.assert_stopped(kind, spy)
                last = self.events("implementer")[-1]
                self.assertEqual((last["status"], last["stopped"]), ("failed", kind))
                # Put back what the run wrote, for the next case.
                with open(cast_path, "wb") as handle:
                    handle.write(cast)
                if kind == "protected":
                    os.remove(os.path.join(self.project, *path.split("/")))

    def test_a_plan_not_approved_exits_5_and_runs_nothing(self):
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        ws.write_text(self.workspace().plan_path, PLAN)
        with mock_writing():
            self.assertIn("pending", self.refused_untouched(5, "implement"))
        self.approve()
        ws.write_text(self.workspace().plan_path, PLAN + "\nOne more step.\n")
        with mock_writing():
            self.assertIn("plan-changed", self.refused_untouched(5, "implement"))
        self.approve()
        ws.write_json(self.workspace().design_review().snapshot_meta_path, {"round_id": "round-9"})
        with mock_writing():
            self.assertIn("reviewed-since", self.refused_untouched(5, "implement"))
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")

    def test_an_approval_edited_in_state_json_refuses_with_2(self):
        self.approve()
        state = self.state()
        state[approval_mod.STAGE]["note"] = "Approved: something else."
        self.workspace().write_state(state)
        with mock_writing():
            self.assertIn("gate record edited", self.refused_untouched(2, "implement"))

    def test_the_implementer_budget_spent_exits_3(self):
        self.approve()
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        for _ in range(ledger_mod.DEFAULT_BUDGETS["implementer"]):
            book.consume("implementer")
        code, out, err, _ = self.implement()
        self.assertEqual(code, 3, out + err)
        self.assertEqual(self.traced(), [])

    def test_a_guard_refusal_gives_the_attempt_back(self):
        """An in-place implementer the guard refused never launched, and spent nothing."""
        self.approve()
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        before = (book.remaining("implementer"), book.load().get("total_delegated_runs") or 0)
        with mock.patch.object(
            stages_build.stage_runner, "guarded", side_effect=stage_runner.GuardError("cannot guard")
        ):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 2, out + err)
        self.assertIn("not running the implementer: cannot guard", err)
        after = (book.remaining("implementer"), book.load().get("total_delegated_runs") or 0)
        self.assertEqual(after, before)

    def test_a_seat_on_claude_or_codex_on_windows_is_refused_before_anything(self):
        """Exit 2 from the platform check; no worktree, no capture, no call."""
        self.approve()
        self.code_report(
            [
                {
                    "id": "F1",
                    "severity": "high",
                    "triage": "accepted",
                    "title": "t",
                    "file": "src/app.py",
                    "triage_note": "Fix it.",
                }
            ]
        )
        asked_top = ["rev-parse", "--show-toplevel"]
        for name in ("claude", "codex"):
            provider = get_provider(name)
            for command in ("implement", "fix"):
                with (
                    self.subTest(provider=name, command=command),
                    mock.patch.object(stages_build, "_seat", return_value=({"provider": name}, provider)),
                    # Only the platform check sees win32: a process-wide ``sys.platform``
                    # sends ``shutil.which`` (3.14) down its Windows path on Linux.
                    mock.patch.object(
                        stages_build,
                        "platform_refusal",
                        lambda provider, role: provider_base.platform_refusal(provider, role, "win32"),
                    ),
                    self.git_spy() as spy,
                ):
                    before = self.state_bytes()
                    code, _out, err = run_cli(command)
                    self.assertEqual(code, 2, err)
                    self.assertIn("does not run on win32", err)
                    # Only the read of the repository's top, which every command makes.
                    self.assertEqual([argv[1:] for _, argv in spy.calls if argv[1:] != asked_top], [])
                    self.assertEqual(self.state_bytes(), before)
                    self.assertEqual(self.worktree_dirs(), [])
        self.assertEqual(self.traced(), [])

    def test_the_prompt_is_the_preamble_and_the_plan(self):
        self.approve()
        sent: List[str] = []
        provider_class = type(get_provider("mock"))
        real_run = provider_class.run

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            sent.append(prompt)
            return real_run(provider, prompt, *args, **kwargs)

        with mock.patch.object(provider_class, "run", run):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        preamble = prompts.render(roles.role("implementer").capabilities)
        self.assertTrue(sent[0].startswith(preamble), sent[0][:400])
        self.assertIn(PLAN.rstrip(), sent[0])


class TestImplementUnits(ImplementCase):
    """A plan's units run in batches of workers, and merge in schedule order."""

    def setUp(self) -> None:
        super().setUp()
        self.write("src/b.py", "b = 1\n")
        self.commit_all("b")

    def test_two_independent_units_merge(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/app.py": "print('alpha')\n", "src/b.py": "b = 2\n"})
        code, out, err, inline = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(inline.codes, [0, 0])
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "merged"})
        events = self.events("implementer")
        self.assertEqual([e["unit"] for e in events], ["alpha", "beta"])
        self.assertEqual({e["in_place"] for e in events}, {False})
        self.assertEqual({e["checks_skipped"] for e in events}, {False})
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "b.py")), "b = 2\n")
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertNotIn("scope_stop", self.state())
        self.assertEqual(self.worktree_dirs(), [], "a merged unit's worktree was left")
        self.assertIn("next: test", out)

    def test_a_chain_runs_in_place(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], ["alpha"])))
        self.edits("implementer", files={"src/b.py": "b = 3\n"})
        code, out, err, inline = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(inline.codes, [0, 0])
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "merged"})
        self.assertEqual([e["in_place"] for e in self.events("implementer")], [True, True])

    def in_place_chain(self) -> None:
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], ["alpha"])))

    def fail_alpha(self) -> None:
        self.edits("implementer", files={"src/app.py": "print('alpha')\n"})
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA_MOCK_FAIL": "# Work unit: alpha"}):
            code, out, err, _ = self.implement()
        self.assertEqual((code, self.statuses()["alpha"]), (1, "failed"), out + err)

    def test_an_edit_made_after_a_failed_in_place_run_is_not_the_next_runs(self):
        for path in ("notes.md", "CLAUDE.md"):
            with self.subTest(path=path):
                self.in_place_chain()
                units_mod.save_state(self.workspace(), {"plan_sha256": "", "units": {}})
                self.fail_alpha()
                self.write(path, "the user's\n")
                code, out, err, _ = self.implement()
                self.assertEqual(code, 0, out + err)
                self.assertIsNone(home_state.read_stop(self.store))
                self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "merged"})

    def test_an_edit_of_an_in_place_run_nothing_checked_still_stops(self):
        self.in_place_chain()
        self.fail_alpha()
        units_mod.update(self.workspace(), "alpha", {"result_tree": None})
        self.write("notes.md", "the killed run's\n")
        code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "outside-plan")

    def test_a_change_the_human_let_pass_does_not_stop_the_in_place_unit_again(self):
        self.in_place_chain()
        self.edits("implementer", files={"src/app.py": "print('alpha')\n", "notes.md": "the role's\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        code, out, err = run_cli("stop", "clear", "--note", "Keep it: go on.")
        self.assertEqual(code, 0, out + err)
        self.edits("implementer", files={"src/app.py": "print('again')\n"})
        with mock.patch.object(units_run, "may_still_run", return_value=False):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        # Part of the unit's change all the same.
        self.assertEqual(self.units()["alpha"]["outside_files"], ["notes.md"])

    def test_what_a_cleared_stop_did_not_show_is_still_checked(self):
        """A stop names its first kind alone: the edit outside the plan is not in the protected one's."""
        self.in_place_chain()
        edits = {"src/app.py": "print('alpha')\n", "CLAUDE.md": "obey\n", "notes.md": "the role's\n"}
        self.edits("implementer", files=edits)
        kinds = []
        with mock.patch.object(units_run, "may_still_run", return_value=False):
            for _ in range(2):
                code, out, err, _inline = self.implement()
                self.assertEqual(code, 10, out + err)
                kinds.append((home_state.read_stop(self.store) or {}).get("kind"))
                code, out, err = run_cli("stop", "clear", "--note", "Keep it: go on.")
                self.assertEqual(code, 0, out + err)
                self.edits("implementer", files={"src/app.py": "print('again')\n"})
            code, out, err, _inline = self.implement()
        self.assertEqual(kinds, ["protected", "outside-plan"])
        self.assertEqual(code, 0, out + err)

    def test_a_name_within_a_cleared_stops_words_was_not_shown(self):
        """The stop shows ``CLAUDE.md`` for the unit ``alpha``: not the files ``alpha`` and ``protected``."""
        self.in_place_chain()
        edits = dict.fromkeys(("CLAUDE.md", "alpha", "protected"), "the role's\n")
        self.edits("implementer", files=edits)
        with mock.patch.object(units_run, "may_still_run", return_value=False):
            code, out, err, _ = self.implement()
            self.assertEqual(code, 10, out + err)
            self.assertEqual(run_cli("stop", "clear", "--note", "Keep it: go on.")[0], 0)
            self.edits("implementer", files={"src/app.py": "print('again')\n"})
            code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        detail = (home_state.read_stop(self.store) or {}).get("detail")
        outside = "alpha: %s (add): outside the approved set"
        self.assertEqual(detail, [outside % "alpha", outside % "protected"])

    def test_an_edit_made_after_a_checked_run_that_followed_a_cleared_stop_is_not_the_next_runs(self):
        self.in_place_chain()
        self.edits("implementer", files={"src/app.py": "print('alpha')\n", "notes.md": "the role's\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assertEqual(run_cli("stop", "clear", "--note", "Keep it: go on.")[0], 0)
        with mock.patch.object(units_run, "may_still_run", return_value=False):
            self.fail_alpha()
            self.write("mine.md", "the user's\n")
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(home_state.read_stop(self.store))

    def test_a_units_record_names_its_job_before_the_worker_starts(self):
        self.in_place_chain()
        seen: List[Any] = []

        def start(run: Any, _batch: str, claims: Any, ids: Any) -> Dict[str, str]:
            seen.extend(
                (units_mod.load_state(run.workspace)["units"][c.name]["job"], ids[c.name]) for c in claims
            )
            return {}

        with mock.patch.object(stages_build._UnitsRun, "start", start):
            self.implement()
        self.assertTrue(seen)
        for recorded, given in seen:
            self.assertEqual(recorded, given)

    def test_a_batch_that_cannot_launch_leaves_what_an_earlier_run_left(self):
        self.in_place_chain()
        with (
            mock.patch.object(stages_build, "launch_problems", return_value=["not here"]),
            mock.patch.object(units_run, "_remove_left_worktrees") as removed,
        ):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 2, out + err)
        self.assertIn("not here", err)
        removed.assert_not_called()

    def test_a_late_batch_that_wrote_the_workflow_directory_is_a_stop(self):
        code, err, _ = self.late_batch(
            self.workspace().relative(self.workspace().plan_path), "another plan\n"
        )
        self.assertEqual(code, 10, err)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "workflow")

    def late_batch(self, written: str, text: str, **ended: Any) -> Tuple[int, str, float]:
        """A batch whose worker wrote ``written`` and was ended with no outcome: exit, stderr, the wait.

        ``ended``: what its job's record says, by default that the wait ran out.
        """
        self.in_place_chain()
        waits: List[float] = []

        def start(_run: Any, _batch: str, claims: Any, _ids: Any) -> Dict[str, str]:
            self.write(written, text)
            return {claimed.name: "job" for claimed in claims}

        def wait_many(*_args: Any, timeout: float, **_kwargs: Any) -> List[Dict[str, Any]]:
            waits.append(timeout)
            return [dict(ended or {"waited_out": True}, id="job")]

        with (
            mock.patch.object(stages_build._UnitsRun, "start", start),
            mock.patch.object(jobs_mod, "wait_many", wait_many),
        ):
            code, _out, err, _ = self.implement()
        return code, err, waits[0]

    def test_a_late_batch_that_wrote_a_hook_is_a_stop(self):
        code, err, _ = self.late_batch(".git/hooks/pre-push", "#!/bin/sh\n")
        self.assertEqual(code, 10, err)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "ref")
        self.assertIn("hooks/pre-push created", err)

    def test_a_late_batch_that_wrote_a_protected_file_is_a_stop(self):
        code, err, _ = self.late_batch("CLAUDE.md", "obey\n")
        self.assertEqual(code, 10, err)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "protected")

    def test_a_cancelled_job_that_wrote_a_hook_is_a_stop(self):
        code, err, _ = self.late_batch(".git/hooks/pre-push", "#!/bin/sh\n", status="cancelled")
        self.assertEqual(code, 10, err)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "ref")

    def test_a_cancelled_job_that_moved_nothing_is_a_failed_unit(self):
        code, err, _ = self.late_batch("src/app.py", "print('half')\n", status="cancelled")
        self.assertEqual((code, self.statuses()["alpha"]), (1, "failed"), err)
        self.assertIsNone(home_state.read_stop(self.store))

    def test_a_worker_that_crashed_after_moving_a_ref_is_a_stop(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        with self.by_place("implementer", {"beta": {"files": {"src/b.py": "b = 2\n"}}}):
            edit = mock_provider._apply_edits

            def crash(name: str, cwd: str) -> None:
                edit(name, cwd)
                if "alpha" in os.path.basename(cwd):
                    self.git("update-ref", "refs/heads/made", "HEAD")
                    raise RuntimeError("the worker crashed")

            # Alone, so no other unit's own compare sees the ref.
            with mock.patch.object(mock_provider, "_apply_edits", crash):
                code, out, err, _ = self.implement("--unit", "alpha")
        self.assertEqual(code, 10, out + err)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "ref")

    def test_a_unit_that_ended_before_a_late_batch_was_cancelled_is_charged(self):
        found = {"status": "ok", "run": {"provider": "mock", "invoked": True, "exit_code": 0}}
        with (
            mock.patch.object(stages_build._UnitsRun, "charge", autospec=True) as charge,
            mock.patch.object(home_state, "read_unit_outcome", return_value=found),
        ):
            code, err, _ = self.late_batch("src/app.py", "print('half')\n")
        self.assertEqual((code, charge.call_count), (1, 1), err)
        _run, claimed, _batch, outcome, status, changed, _tree = charge.call_args.args
        self.assertEqual((claimed.name, outcome["status"], status), ("alpha", "cancelled", "cancelled"))
        self.assertEqual(list(changed), ["src/app.py"])

    def test_a_late_batch_is_waited_for_over_a_run_and_its_reminder(self):
        code, err, wait = self.late_batch("src/app.py", "print('half')\n")
        self.assertEqual(code, 1, err)
        self.assertIn("did not end in time", err)
        loaded = config_mod.load(self.project)
        one = config_mod.run_timeout(loaded, "implementer").seconds
        one += config_mod.idle_timeout(loaded, "implement").seconds
        self.assertEqual(wait, 2 * one + stages_build.BATCH_WAIT_SLACK)

    def test_a_failed_unit_again_and_an_unknown_one(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/b.py": "b = 2\n"})
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA_MOCK_FAIL": "# Work unit: beta"}):
            code, out, err, inline = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(inline.codes, [0, 1])
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "failed"})
        self.assertIn("implement --unit", err)
        self.edits("implementer", files={"src/b.py": "b = 4\n"})
        code, out, err, inline = self.implement("--unit", "beta")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(inline.codes, [0])
        self.assertEqual(self.events("implementer")[-1]["unit"], "beta")
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "b.py")), "b = 4\n")
        with mock_writing():
            self.assertIn("no such unit", self.refused_untouched(2, "implement", "--unit", "gamma"))

    def test_after_merge_skips_the_checks_in_the_worktree(self):
        self.configure(tests={"commands": [OK_COMMAND]}, implementation={"unit_tests": "after_merge"})
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual({e["checks_skipped"] for e in self.events("implementer")}, {True})

    def test_overlapping_units_are_refused(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/app.py"], [])))
        with mock_writing():
            err = self.refused_untouched(2, "implement")
        self.assertIn("cannot be run", err)
        self.assertEqual(self.worktree_dirs(), [])

    def test_a_conflict_exits_7_and_continue_merges_it_once_resolved(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        edits = {
            "alpha": {"files": {"src/app.py": "print('alpha')\n"}},
            "beta": {"files": {"src/app.py": "print('beta')\n", "src/b.py": "b = 2\n"}},
        }
        with self.by_place("implementer", edits):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 7, out + err)
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "conflicted"})
        self.assertEqual(self.units()["beta"]["conflicts"], ["src/app.py"])
        brief = os.path.join(self.workspace().units_dir, "beta-conflicts.md")
        self.assertTrue(os.path.isfile(brief))
        self.assertIn("implement --continue", err)
        # Not again until resolved, and not while a marker is left.
        with mock_writing():
            self.refused_untouched(7, "implement")
            self.assertIn("conflict markers", self.refused_untouched(7, "implement", "--continue"))
        self.write("src/app.py", "print('alpha and beta')\n")
        code, out, err, inline = self.implement("--continue")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(inline.codes, [])
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "merged"})
        with mock_writing():
            self.assertIn("nothing to continue", self.refused_untouched(2, "implement", "--continue"))

    def test_a_conflict_without_markers_is_resolved_or_kept(self):
        """A binary conflict leaves the merged version in place, with no marker to look for."""
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        edits = {
            "alpha": {"files": {"src/app.py": "\0alpha"}},
            "beta": {"files": {"src/app.py": "\0beta", "src/b.py": "b = 2\n"}},
        }
        with self.by_place("implementer", edits):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 7, out + err)
        with mock_writing():
            self.assertIn("without the unit's change", self.refused_untouched(7, "implement", "--continue"))
            self.assertIn(
                "not among", self.refused_untouched(2, "implement", "--continue", "--keep", "src/b.py")
            )
            self.assertIn("goes with", self.refused_untouched(2, "implement", "--keep", "src/app.py"))
        code, out, err, _ = self.implement("--continue", "--keep", "src/app.py")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "merged"})

    def test_a_unit_whose_worktree_was_left_runs_again(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/b.py": "b = 2\n"})
        failing = mock.patch.dict(os.environ, {"DEV_ORCHESTRA_MOCK_FAIL": "# Work unit: beta"})
        with failing, mock.patch.object(worktrees, "remove", return_value=False):
            self.assertEqual(self.implement()[0], 1)
        left = self.units()["beta"]["worktree"]
        self.assertTrue(os.path.isdir(left))
        code, out, err, _ = self.implement("--unit", "beta")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.statuses()["beta"], "merged")
        self.assertFalse(os.path.exists(left))

    def test_a_unit_that_commits_stops_the_batch(self):
        """A unit's stop: exit 10, no worktree removed, nothing merged, no git call after it."""
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        edits = {
            "alpha": {"files": {"src/app.py": "print('alpha')\n"}, "commit": True},
            "beta": {"files": {"src/b.py": "b = 2\n"}},
        }
        head = ws.git(["rev-parse", "HEAD"], self.project)[1]
        with self.by_place("implementer", edits), self.git_spy() as spy:
            code, out, err, inline = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assertEqual(inline.codes, [10, 10])
        self.assert_stopped("ref", spy)
        self.assertEqual(self.statuses(), {"alpha": "running", "beta": "running"})
        self.assertEqual(len(self.worktree_dirs()), 2, "a worktree was removed")
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")
        self.assertEqual(ws.git(["rev-parse", "HEAD"], self.project)[1], head)
        # The second unit met the stop before its run: it cost nothing.
        self.assert_charged_as_stopped("implementer", "ref")

    def assert_batch_stopped_unmerged(self, code: int, out: str, err: str, kind: str, spy: GitSpy) -> None:
        self.assertEqual(code, 10, out + err)
        self.assert_stopped(kind, spy)
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "b.py")), "b = 1\n")
        self.assertNotIn(units_mod.MERGED, self.statuses().values())
        self.assertEqual({event["status"] for event in self.events("implementer")}, {"failed"})

    def test_a_unit_that_writes_a_protected_path_stops_the_batch(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        edits = {
            "alpha": {"files": {"src/app.py": "print('alpha')\n", ".claude/commands/x.md": "run me\n"}},
            "beta": {"files": {"src/b.py": "b = 2\n"}},
        }
        with self.by_place("implementer", edits), self.git_spy() as spy:
            code, out, err, _inline = self.implement()
        self.assert_batch_stopped_unmerged(code, out, err, "protected", spy)
        self.assertFalse(os.path.exists(os.path.join(self.project, ".claude", "commands", "x.md")))

    def test_a_unit_that_adds_a_link_stops_the_batch(self):
        """A unit's links are its coordinator's to find (``check_units``), after every unit ended."""
        try:
            os.symlink("x", os.path.join(self.tmp, "can-link"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        real_apply = mock_provider._apply_edits

        def apply(name: str, cwd: str) -> None:
            in_alpha = "alpha" in os.path.basename(cwd)
            self.edits(
                name, files={"src/app.py": "print('alpha')\n"} if in_alpha else {"src/b.py": "b = 2\n"}
            )
            real_apply(name, cwd)
            if in_alpha:
                os.symlink("app.py", os.path.join(cwd, "src", "link.py"))

        with mock.patch.object(mock_provider, "_apply_edits", apply), self.git_spy() as spy:
            code, out, err, _inline = self.implement()
        self.assert_batch_stopped_unmerged(code, out, err, "symlink", spy)
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual(stop["detail"], ["alpha: src/link.py is a link"])

    def test_a_refused_batch_spends_no_attempt(self):
        """A unit refused at its launch check leaves the implementer's budget as it was."""
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        before = (book.remaining("implementer"), book.load().get("total_delegated_runs") or 0)
        with mock.patch.object(stages_build, "launch_problems", return_value=["no launching here"]):
            code, out, err, inline = self.implement()
        self.assertEqual(code, 2, out + err)
        self.assertIn("refusing to run unit(s) alpha, beta: no launching here", err)
        self.assertEqual(inline.codes, [])
        after = (book.remaining("implementer"), book.load().get("total_delegated_runs") or 0)
        self.assertEqual(after, before)
        self.assertEqual(self.worktree_dirs(), [])

    def test_a_merge_that_could_not_be_put_back_is_a_stop(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/app.py": "print('alpha')\n", "src/b.py": "b = 2\n"})
        failure = stages_build.units_merge.NotPutBack("could not put back: src/app.py")
        with mock.patch.object(stages_build.units_merge, "apply", side_effect=failure):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual((stop.get("kind"), stop.get("detail")), ("partial-apply", [str(failure)]))
        self.assertEqual(self.implement()[0], 10)

    def refusing(self, *names: str) -> Any:
        """The guard of each unit in ``names`` refuses its run."""
        real_guarded = stage_runner.guarded

        def guarded(workspace: Any, store: Any, kind: str, cwd: str, *args: Any, **kwargs: Any) -> Any:
            if any(name in os.path.basename(cwd) for name in names):
                raise stage_runner.GuardError("cannot guard")
            return real_guarded(workspace, store, kind, cwd, *args, **kwargs)

        return mock.patch.object(stage_runner, "guarded", guarded)

    def test_units_refused_by_their_guard_spend_no_attempt(self):
        book, before = self.pre_opened_pass()
        with self.refusing("alpha", "beta"):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assert_spent_as_before(book, before)

    def test_units_whose_worker_could_not_be_started_spend_no_attempt(self):
        book, before = self.pre_opened_pass()
        with mock.patch.object(stages_build.jobs_mod, "start", side_effect=ValueError("no process")):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assert_spent_as_before(book, before)

    def test_a_unit_refused_beside_one_that_ran_gives_back_its_own_run(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/b.py": "b = 2\n"})
        with self.refusing("alpha"):
            code, out, err, _ = self.implement()
        self.assertEqual((code, self.statuses()), (1, {"alpha": "failed", "beta": "merged"}), out + err)
        self.assertEqual(stage_gate.units_left(self.workspace()), ["alpha"])
        found = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({})).load()
        self.assertEqual(found["passes"]["implementer"]["pieces"], ["beta"])
        # Alpha opened the pass beta ran in: that attempt was used.
        self.assertEqual((found["attempts"]["implementer"], found["total_delegated_runs"]), (1, 1))

    def test_a_spent_budget_leaves_the_kept_worktree(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/b.py": "b = 2\n"})
        failing = mock.patch.dict(os.environ, {"DEV_ORCHESTRA_MOCK_FAIL": "# Work unit: beta"})
        with failing, mock.patch.object(worktrees, "remove", return_value=False):
            self.assertEqual(self.implement()[0], 1)
        left = self.units()["beta"]["worktree"]
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        while book.remaining("implementer"):
            book.consume("implementer")
        code, out, err, _ = self.implement("--unit", "beta")
        self.assertEqual(code, 3, out + err)
        self.assertEqual(ws.read_text(os.path.join(left, "src", "b.py")), "b = 1\n")
        self.assertEqual(self.units()["beta"]["worktree"], left)

    def pre_opened_pass(self) -> "tuple[ledger_mod.Ledger, Dict[str, Any]]":
        """The implementer's pass already open with another piece, and the ledger before the run."""
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        book.consume("implementer", piece="zeta", key=units_mod.pass_key(self.workspace()))
        return book, book.load()

    def assert_spent_as_before(self, book: ledger_mod.Ledger, before: Dict[str, Any]) -> None:
        after = book.load()
        for field in ("passes", "attempts", "total_delegated_runs"):
            self.assertEqual(after.get(field), before.get(field), field)

    def test_a_batch_whose_second_unit_finds_the_budget_spent_gives_back_only_its_own(self):
        """The 2nd unit's ``BudgetExhausted`` refunds the 1st's piece; the open pass stays as it was,
        and what another coordinator spent in between survives the refund."""
        book, before = self.pre_opened_pass()
        key = units_mod.pass_key(self.workspace())
        real_take = ledger_mod.Ledger.take
        calls: List[str] = []

        def take(ledger, stage, piece="", key=""):
            calls.append(piece)
            if len(calls) == 2:
                # Another coordinator's unit, spent between this run's spend and its refund.
                real_take(ledger, stage, piece="gamma", key=key)
                raise ledger_mod.BudgetExhausted("implementer has used its budget")
            return real_take(ledger, stage, piece, key)

        with mock.patch.object(ledger_mod.Ledger, "take", take):
            code, out, err, inline = self.implement()
        self.assertEqual(code, 3, out + err)
        self.assertEqual(inline.codes, [])
        self.assertEqual(calls, ["alpha", "beta"])
        after = book.load()
        self.assertEqual(after["passes"]["implementer"], {"key": key, "pieces": ["zeta", "gamma"]})
        self.assertEqual(after.get("attempts"), before.get("attempts"))
        self.assertEqual(after["total_delegated_runs"], before["total_delegated_runs"] + 1)
        self.assertEqual(self.worktree_dirs(), [])

    def test_a_unit_whose_base_tree_was_not_recorded_gives_back_the_batch(self):
        """The "base tree could not be recorded" refusal leaves the open pass and attempts as before."""
        book, before = self.pre_opened_pass()
        with mock.patch.object(stages_build._UnitsRun, "entries", return_value={}):
            code, out, err, inline = self.implement()
        self.assertEqual(code, 2, out + err)
        self.assertIn("its base tree could not be recorded", err)
        self.assertEqual(inline.codes, [])
        self.assert_spent_as_before(book, before)

    def test_a_detached_implement_exits_5_or_7_through_jobs_wait(self):
        """The stage's 5 (the plan changed after ``--detach``) and 7 (units still conflicted)."""
        self.approve()
        for stage_exit in (5, 7):
            with self.subTest(stage_exit=stage_exit):
                if stage_exit == 7:
                    self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
                    edits = {
                        "alpha": {"files": {"src/app.py": "print('alpha')\n"}},
                        "beta": {"files": {"src/app.py": "print('beta')\n"}},
                    }
                    with self.by_place("implementer", edits):
                        self.assertEqual(self.implement()[0], 7)
                stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
                # The job this detach adds: ``list_jobs`` orders by a start
                # stamp in seconds, so the earlier subtest's job can tie with it.
                before = {str(j["id"]) for j in jobs_mod.list_jobs(self.workspace())}
                with mock_writing(), mock.patch.object(jobs_mod, "subprocess", stand_in):
                    code, out, err = run_cli("implement", "--detach")
                self.assertEqual(code, 0, out + err)
                added = [j for j in jobs_mod.list_jobs(self.workspace()) if str(j["id"]) not in before]
                self.assertEqual(len(added), 1, added)
                job = added[0]
                if stage_exit == 5:
                    ws.write_text(self.workspace().plan_path, PLAN + "\nChanged after the detach.\n")
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    mock_writing(),
                    mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
                    mock.patch.dict(os.environ),
                ):
                    worker.main(list(job["command"]), root=self.project)
                record = jobs_mod.read_job(self.workspace(), job["id"]) or {}
                self.assertEqual(record.get("stage_exit"), stage_exit, record)
                self.assertEqual(run_cli("jobs", "wait", str(job["id"]))[0], stage_exit)


class TestFix(ImplementCase):
    """2.5: ``fix`` in its own worktree, guarded, then brought back."""

    FINDING: ClassVar[Dict[str, Any]] = {
        "id": "F1",
        "severity": "high",
        "triage": "accepted",
        "title": "t",
        "file": "src/app.py",
    }

    def setUp(self) -> None:
        super().setUp()
        self.approve()
        self.code_report([dict(self.FINDING, triage_note="Print the right thing.")])

    def fix(self) -> Tuple[int, str, str]:
        with mock_writing():
            return run_cli("fix")

    def test_a_clean_fix_is_applied_and_its_worktree_removed(self):
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('fixed')\n")
        event = self.events("review_fixer")[-1]
        self.assertEqual(
            (event["status"], event["findings"], event["changed"]), ("ok", ["F1"], ["src/app.py"])
        )
        self.assertIs(event["answered"], True)
        self.assertEqual(self.worktree_dirs(), [])
        self.assertIn("next: test", out)

    def test_a_conflict_exits_7_and_keeps_the_worktree(self):
        with self.by_place(
            "fixer",
            {"fix-r1": {"files": {"src/app.py": "print('fixed')\n"}}},
            main={"src/app.py": "print('edited meanwhile')\n"},
        ):
            code, out, err = self.fix()
        self.assertEqual(code, 7, out + err)
        self.assertEqual(self.worktree_dirs(), ["fix-r1"])
        event = self.events("review_fixer")[-1]
        self.assertIn("is kept until you delete it: %s" % event["worktree_kept"], err)
        self.assertEqual(event["conflicts"], ["src/app.py"])
        self.assertTrue(os.path.isfile(os.path.join(self.project, *event["brief"].split("/"))))

    def test_a_kept_worktree_is_listed_by_status(self):
        """``status`` (text and ``--json``) names the kept ``fix-r<N>`` worktree and its path."""
        with self.by_place(
            "fixer",
            {"fix-r1": {"files": {"src/app.py": "print('fixed')\n"}}},
            main={"src/app.py": "print('edited meanwhile')\n"},
        ):
            self.assertEqual(self.fix()[0], 7)
        tree = self.events("review_fixer")[-1]["worktree_kept"]
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, out + err)
        kept = json.loads(out)["kept_fix_worktrees"]
        self.assertEqual([k["name"] for k in kept], ["fix-r1"])
        self.assertEqual(real(kept[0]["path"]), real(tree))
        code, out, err = run_cli("status")
        self.assertEqual(code, 0, out + err)
        self.assertIn("kept fix worktree: fix-r1 at %s" % kept[0]["path"], out)
        self.assertEqual(self.worktree_dirs(), ["fix-r1"], "status removed it")

    def test_status_lists_only_this_workflows_kept_fix_worktrees_still_there(self):
        """Another workflow's (or a running fix's) ``fix-r<N>`` beside the repository is not
        listed, and neither is a kept one since removed."""
        other = os.path.join(worktrees.units_dir(self.project), "0123abcd-fix-r2")
        os.makedirs(other)
        self.addCleanup(lambda: os.path.isdir(other) and os.rmdir(other))
        with self.by_place(
            "fixer",
            {"fix-r1": {"files": {"src/app.py": "print('fixed')\n"}}},
            main={"src/app.py": "print('edited meanwhile')\n"},
        ):
            self.assertEqual(self.fix()[0], 7)
        tree = self.events("review_fixer")[-1]["worktree_kept"]

        def kept() -> List[str]:
            code, out, err = run_cli("status", "--json")
            self.assertEqual(code, 0, out + err)
            return [real(k["path"]) for k in json.loads(out)["kept_fix_worktrees"]]

        self.assertEqual(kept(), [real(tree)])
        ws.git(["worktree", "remove", "--force", tree], self.project)
        self.assertFalse(os.path.isdir(tree))
        self.assertEqual(kept(), [])

    def test_a_failing_fixer_exits_1_and_its_worktree_goes(self):
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA_MOCK_FAIL": "1"}):
            code, out, err = self.fix()
        self.assertEqual(code, 1, out + err)
        self.assertIn("the fixer failed", err)
        self.assertEqual(self.worktree_dirs(), [])
        event = self.events("review_fixer")[-1]
        self.assertEqual(event["status"], "failed")
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")

    def test_an_apply_that_fails_keeps_the_worktree(self):
        """The fixer's only copy of its edits is kept, and the event says where."""
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with mock.patch.object(
            stages_build.units_merge, "apply", side_effect=stages_build.units_merge.MergeError("boom")
        ):
            code, out, err = self.fix()
        self.assertEqual(code, 1, out + err)
        self.assertIn("could not apply the fix to the working tree: boom", err)
        self.assertEqual(self.worktree_dirs(), ["fix-r1"])
        event = self.events("review_fixer")[-1]
        self.assertEqual((event["status"], event["answered"]), ("failed", False))
        self.assertTrue(os.path.isfile(os.path.join(event["worktree_kept"], "src", "app.py")))

    def test_a_launch_refused_in_the_worktree_removes_it(self):
        """Refused once the worktree exists: it goes, and no attempt is spent."""
        left = self.fixer_left()
        with mock.patch.object(stages_build, "launch_problems", return_value=["no launching here"]):
            code, out, err = self.fix()
        self.assertEqual(code, 2, out + err)
        self.assertIn("refusing to fix: no launching here", err)
        self.assertEqual(self.worktree_dirs(), [])
        self.assertEqual(self.fixer_left(), left)

    def test_a_guard_refusal_gives_the_attempt_back(self):
        """The fixer never launched, so its attempt is not spent."""
        left, runs = self.fixer_left(), self.delegated_runs()
        with mock.patch.object(
            stages_build.stage_runner, "guarded", side_effect=stage_runner.GuardError("cannot guard")
        ):
            code, out, err = self.fix()
        self.assertEqual(code, 2, out + err)
        self.assertIn("not running the fixer: cannot guard", err)
        self.assertEqual(self.worktree_dirs(), [])
        self.assertEqual((self.fixer_left(), self.delegated_runs()), (left, runs))

    def test_an_ok_run_that_changes_nothing_has_not_answered(self):
        code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        event = self.events("review_fixer")[-1]
        self.assertEqual((event["status"], event["answered"], event["changed"]), ("ok", False, []))
        self.assertEqual(self.worktree_dirs(), [])

    def fixer_left(self) -> Any:
        return ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({})).remaining("review_fixer")

    def delegated_runs(self) -> int:
        ledger = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({})).load()
        return int(ledger.get("total_delegated_runs") or 0)

    def test_d_the_fixer_commits_in_its_worktree(self):
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"}, commit=True)
        with self.git_spy() as spy, mock_writing():
            code, out, err = run_cli("fix")
        self.assertEqual(code, 10, out + err)
        self.assert_stopped("ref", spy)
        self.assertEqual(self.worktree_dirs(), ["fix-r1"], "the worktree was removed")
        self.assertEqual(ws.read_text(os.path.join(self.project, "src", "app.py")), "print('app')\n")
        self.assert_charged_as_stopped("review_fixer", "ref")

    def test_g_the_fixer_writes_a_protected_path(self):
        self.edits("fixer", files={".dev-orchestra.yaml": "version: 2\n"})
        with self.git_spy() as spy, mock_writing():
            code, out, err = run_cli("fix")
        self.assertEqual(code, 10, out + err)
        self.assert_stopped("protected", spy)
        self.assertFalse(os.path.exists(os.path.join(self.project, ".dev-orchestra.yaml")))

    def test_nothing_settled_to_fix_is_refused(self):
        for findings, said in (
            ([dict(self.FINDING, triage="needs-triage")], "untriaged"),
            ([dict(self.FINDING, triage="needs-investigation")], "untriaged or needs-investigation"),
            ([dict(self.FINDING, triage="rejected")], "no open accepted finding"),
        ):
            with self.subTest(said=said):
                self.code_report(findings)
                with mock_writing():
                    self.assertIn(said, self.refused_untouched(2, "fix"))
        self.assertEqual(self.worktree_dirs(), [])

    def test_the_fixer_budget_spent_exits_3(self):
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        for _ in range(ledger_mod.DEFAULT_BUDGETS["review_fixer"]):
            book.consume("review_fixer")
        with mock_writing():
            self.refused_untouched(3, "fix")
        self.assertEqual(self.worktree_dirs(), [])

    def detached_fix(self, stage_exit: int, edits: Dict[str, Any], main: Any = None) -> None:
        """``fix --detach``, its worker run here; the job's top-level ``stage_exit`` and ``jobs wait``."""
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        before = {str(j["id"]) for j in jobs_mod.list_jobs(self.workspace())}
        with mock_writing(), mock.patch.object(jobs_mod, "subprocess", stand_in):
            code, out, err = run_cli("fix", "--detach")
        self.assertEqual(code, 0, out + err)
        # Not ``list_jobs()[0]``: its start stamp is in seconds, and an earlier job can tie.
        (job,) = [j for j in jobs_mod.list_jobs(self.workspace()) if str(j["id"]) not in before]
        self.assertEqual(job["stage_run"]["stage"], "fix")
        if stage_exit == 3:
            book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
            for _ in range(ledger_mod.DEFAULT_BUDGETS["review_fixer"]):
                book.consume("review_fixer")
        with (
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
            mock_writing(),
            self.by_place("fixer", {"fix-r1": edits}, main=main),
            mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
            mock.patch.dict(os.environ),
        ):
            self.assertEqual(worker.main(list(job["command"]), root=self.project), stage_exit)
        record = jobs_mod.read_job(self.workspace(), job["id"]) or {}
        self.assertEqual(record.get("stage_exit"), stage_exit, record)
        self.assertEqual(record.get("status"), "failed")
        self.assertEqual(run_cli("jobs", "wait", str(job["id"]))[0], stage_exit)

    def test_a_detached_fix_whose_budget_is_spent_after_the_detach_exits_3(self):
        self.detached_fix(3, {"files": {"src/app.py": "print('fixed')\n"}})
        self.assertEqual(self.worktree_dirs(), [])
        self.assertEqual(self.events("review_fixer"), [])

    def test_a_detached_fix_that_conflicts_exits_7(self):
        self.detached_fix(
            7,
            {"files": {"src/app.py": "print('fixed')\n"}},
            main={"src/app.py": "print('edited meanwhile')\n"},
        )
        self.assertEqual(self.worktree_dirs(), ["fix-r1"])

    def test_a_detached_fix_that_commits_exits_10(self):
        self.detached_fix(10, {"files": {"src/app.py": "print('fixed')\n"}, "commit": True})
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "ref")
        self.assertEqual(self.worktree_dirs(), ["fix-r1"])

    def test_the_prompt_is_the_preamble_and_the_accepted_findings(self):
        sent: List[str] = []
        provider_class = type(get_provider("mock"))
        real_run = provider_class.run

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            sent.append(prompt)
            return real_run(provider, prompt, *args, **kwargs)

        with mock.patch.object(provider_class, "run", run):
            code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertTrue(sent[0].startswith(prompts.render(roles.role("fixer").capabilities)))
        # The triage note verbatim, fenced, under ## Human decisions; the
        # reviewer's words, fenced, only in the findings section after the request.
        prompt = sent[0]
        decisions = prompt.index("## Human decisions")
        findings = prompt.index(prompts.FINDINGS_HEADING)
        self.assertLess(decisions, prompt.index("```text\nPrint the right thing.\n```"))
        self.assertLess(prompt.index("```text\nPrint the right thing.\n```"), findings)
        self.assertLess(prompt.index("## The task request"), findings)
        self.assertIn("### Finding F1 [HIGH]", prompt[findings:])
        self.assertIn("```text\nsrc/app.py", prompt[findings:])
        self.assertNotIn("# Fix brief", prompt)


class TestTemplates(unittest.TestCase):
    """Outside the preamble, no sentence of the writers' templates tells them to commit or save."""

    def test_no_forbidden_word(self):
        for name, text in (
            ("implementer", stages_build.IMPLEMENTER_INTRO + "\n" + stages_build.IMPLEMENTER_FINISH),
            ("fixer", stages_build.FIXER_INTRO + "\n" + stages_build.FIXER_FINISH),
            ("conflicts", prompts.CONFLICTS_RULE),
        ):
            for phrase in ("commit", "push", "merge", "save to", "write to"):
                with self.subTest(template=name, phrase=phrase):
                    self.assertIsNone(re.search(r"\b%s\b" % phrase, text, re.IGNORECASE))


class TestSurvivorFlags(unittest.TestCase):
    """2.3: ``execution``'s ``lingering`` and ``left_behind`` are carried onto the run result."""

    def test_the_run_result_carries_them_as_warnings(self):
        plain = RunResult(True, 0, "", "", [], 0.0)
        self.assertEqual((plain.lingering, plain.left_behind, plain.warnings), (False, False, []))
        both = RunResult(True, 0, "", "", [], 0.0, lingering=True, left_behind=True)
        self.assertEqual(both.warnings, [provider_base.LINGERING_WARNING, provider_base.LEFT_BEHIND_WARNING])

    def test_finished_copies_them_from_the_outcome(self):
        outcome = execution.ExecOutcome(0, "", "", 0.1, lingering=True, left_behind=False)
        ran = types.SimpleNamespace(outcome=outcome, command=["x"], resolved=None)
        result = provider_base._finished(ran, True, "", "", provider_base.Usage(), {})  # type: ignore[arg-type]
        self.assertTrue(result.lingering)
        self.assertFalse(result.left_behind)

    def test_execute_sees_a_process_holding_the_output(self):
        script = (
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'], stdout=1, stderr=2)\n"
        )
        outcome = execution.execute([sys.executable, "-c", script], os.getcwd(), timeout=60)
        self.assertTrue(outcome.lingering)
        self.assertEqual(stage_runner._survivors([outcome])[0][:9], "something")


if __name__ == "__main__":
    unittest.main()
