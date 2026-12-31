"""``tests.repositories``: the test commands and the guard of one repository, by its checkout's path."""

from __future__ import annotations

import os
import unittest
from typing import Any, ClassVar, Dict, List
from unittest import mock

from helpers import CliCase, IsolatedCase, has_git, run_cli

from orchestra import config as config_mod
from orchestra import config_paths, home_state, miniyaml
from orchestra import config_policy as policy_mod
from orchestra import workspace as ws

GENERAL: List[str] = ["python", "-m", "pytest"]
OWN: List[str] = ["python", "tests/run_parallel.py"]
OTHER: List[str] = ["make", "test"]


class RepositoriesCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()

    def write_global(self, **tests: Any) -> None:
        config_mod.write_config_file(
            config_mod.global_config_path(), {"version": 2, "tests": tests}, "global"
        )

    def load(self, start: str = "") -> config_mod.LoadedConfig:
        return config_mod.load(start or self.project, validate_result=False)

    def commands(self, start: str = "") -> List[List[str]]:
        return [list(command) for command in self.load(start).tests_settings().commands]


class TestWhichEntryIsUsed(RepositoriesCase):
    def test_repository_commands_match_the_root(self):
        spellings = [self.project, self.project + os.sep, os.path.join(self.project, "x", "..")]
        if os.name == "nt":
            spellings += [self.project.replace("\\", "/"), self.project.upper(), self.project.lower()]
        for spelling in spellings:
            with self.subTest(spelling):
                self.write_global(commands=[GENERAL], repositories={spelling: {"commands": [OWN]}})
                self.assertEqual(self.commands(), [OWN])
        below = os.path.join(self.project, "a", "b")
        os.makedirs(below)
        self.assertEqual(self.commands(below), [OWN], "a command run below the root")
        for other in (self.project + "-2", self.tmp, below):
            with self.subTest(other=other):
                self.write_global(commands=[GENERAL], repositories={other: {"commands": [OWN]}})
                self.assertEqual(self.commands(), [GENERAL])

    def test_a_path_below_the_home_directory_matches(self):
        for name in ("HOME", "USERPROFILE"):
            self.set_env(name, self.tmp)
        self.write_global(commands=[GENERAL], repositories={"~/project": {"commands": [OWN]}})
        self.assertEqual(self.commands(), [OWN])

    @unittest.skipUnless(has_git(), "git is required")
    def test_a_linked_worktree_uses_the_main_checkouts_entry(self):
        self.write("a.txt", "x\n")
        self.commit_all("init")
        linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", linked)
        entries: Dict[str, Any] = {self.project: {"commands": [OWN], "guard": False}}
        self.write_global(commands=[GENERAL], repositories=entries)
        self.assertEqual(self.commands(linked), [OWN])
        self.assertIs(self.load(linked).tests_settings().guard, False)
        # Its own entry wins whole: what that leaves out is the general one's.
        entries[linked] = {"commands": [OTHER]}
        self.write_global(commands=[GENERAL], repositories=entries)
        self.assertEqual(self.commands(linked), [OTHER])
        self.assertIs(self.load(linked).tests_settings().guard, True)
        self.assertEqual(self.commands(), [OWN])

    @unittest.skipUnless(has_git(), "git is required")
    def test_a_copied_git_file_gets_the_general_commands(self):
        self.write("a.txt", "x\n")
        self.commit_all("init")
        self.git("worktree", "add", "-q", os.path.join(self.tmp, "linked"))
        copied = os.path.join(self.tmp, "copied")
        os.makedirs(copied)
        ws.write_text(
            os.path.join(copied, ".git"),
            "gitdir: %s\n" % os.path.join(self.project, ".git", "worktrees", "linked"),
        )
        self.write_global(commands=[GENERAL], repositories={self.project: {"commands": [OWN]}})
        self.assertEqual(self.commands(copied), [GENERAL])

    def test_repository_entry_falls_back(self):
        rows = (
            ({"commands": [OWN]}, [OWN], False),
            ({"guard": True}, [GENERAL], True),
            ({"commands": None, "guard": None}, [GENERAL], False),
            (None, [GENERAL], False),
            # Given, so not left out: an unusable value is no command, never the general one.
            ({"commands": []}, [], False),
            ({"commands": "make test"}, [], False),
            ("make test", [], True),
        )
        for entry, commands, guard in rows:
            with self.subTest(entry=entry):
                self.write_global(commands=[GENERAL], guard=False, repositories={self.project: entry})
                self.assertEqual(self.commands(), commands)
                self.assertIs(self.load().tests_settings().guard, guard)

    def test_without_the_key_nothing_is_looked_up(self):
        self.write_global(commands=[GENERAL], guard=False)
        with (
            mock.patch.object(ws, "repo_root", side_effect=AssertionError("git was asked")),
            mock.patch.object(home_state, "main_checkout", side_effect=AssertionError("looked up")),
        ):
            settings = self.load().tests_settings()
        self.assertEqual(settings, config_mod.TestsSettings((tuple(GENERAL),), False))


class TestWhoMaySetIt(RepositoriesCase):
    def test_a_project_file_supplies_no_commands(self):
        self.write_global(commands=[GENERAL])
        tests = {
            "commands": [OTHER],
            "guard": False,
            "repositories": {self.project: {"commands": [OTHER], "guard": False}},
        }
        path = config_paths.project_config_path(self.project)
        config_mod.write_config_file(path, {"version": 2, "tests": tests}, "project")
        loaded = self.load()
        self.assertEqual(loaded.tests_settings(), config_mod.TestsSettings((tuple(GENERAL),), True))
        entries = {entry.key: entry for entry in policy_mod.project_ignored(loaded)}
        self.assertEqual(set(entries), {"tests.commands", "tests.guard", "tests.repositories"})
        entry = entries["tests.repositories"]
        self.assertTrue(entry.loosens)
        self.assertIn("a repository cannot give itself test commands", entry.line)
        self.assertIn("1 command(s) from the global config are used", entry.line)
        self.assertNotIn("config set", entry.line)


class TestValidation(RepositoriesCase):
    def problems(self) -> List[str]:
        return config_mod.validate_loaded(self.load())

    def test_bad_repository_keys_are_errors(self):
        relative = ["project", "./project", "../project"]
        if os.name == "nt":
            relative += ["C:project", "/project"]
        for key in relative:
            with self.subTest(key):
                self.write_global(repositories={key: {"commands": [OWN]}})
                [problem] = self.problems()
                self.assertTrue(problem.startswith("tests.repositories[%s]: " % key), problem)
                self.assertIn("must be an absolute path", problem)
        twice = self.project + os.sep
        self.write_global(repositories={self.project: {"guard": True}, twice: {"guard": False}})
        [problem] = self.problems()
        self.assertIn("names the same directory as tests.repositories[%s]" % self.project, problem)

    def test_bad_repository_entries_are_errors(self):
        at = "tests.repositories[%s]" % self.project
        rows: Any = (
            ({self.project: [OWN]}, at + ": must be a mapping"),
            ({self.project: {"commands": "make test"}}, at + ".commands: must be a list of argv lists"),
            ({self.project: {"commands": ["make test"]}}, at + ".commands[0]: must be a non-empty list"),
            ({self.project: {"guard": "yes, please"}}, at + ".guard: must be true or false"),
            ([OWN], "tests.repositories: must be a mapping"),
        )
        for repositories, expected in rows:
            with self.subTest(expected):
                self.write_global(repositories=repositories)
                [problem] = self.problems()
                self.assertTrue(problem.startswith(expected), problem)

    def test_a_valid_repository_entry_gives_no_warning(self):
        entries: Dict[str, Any] = {
            self.project: {"commands": [OWN], "guard": None},
            "~/other.repo": {"guard": False},
            os.path.join(self.tmp, "third"): None,
        }
        self.write_global(commands=[GENERAL], repositories=entries)
        self.assertEqual(self.problems(), [])
        self.assertEqual(policy_mod.file_warnings(self.load()), [])
        # Another key in an entry is a warning, as an unknown key is anywhere.
        entries[self.project] = {"comands": [OWN]}
        self.write_global(repositories=entries)
        self.assertEqual(self.problems(), [])
        [warning] = policy_mod.file_warnings(self.load())
        at = "tests.repositories[%s]" % self.project
        self.assertTrue(warning.startswith(at + ".comands in the global file: unknown key"), warning)
        self.assertIn("did you mean %s.commands?" % at, warning)

    def test_path_keys_survive_a_round_trip(self):
        keys = ("C:/Projects/x", "C:\\Projects\\new", "~/x", "/srv/a b#c", "//server/share/x")
        data = {"tests": {"repositories": {key: {"commands": [OWN], "guard": None} for key in keys}}}
        # This parser, not PyYAML, which `loads` prefers where it is installed.
        with mock.patch.object(miniyaml, "_pyyaml", None):
            self.assertEqual(miniyaml.loads(miniyaml.dumps(data)), data)
            for key in ("C:/Projects/x", "~/x"):
                with self.subTest(key):
                    text = (
                        "tests:\n  repositories:\n    %s:\n      commands:\n"
                        "        - [python, tests/run_parallel.py]\n      guard: null\n" % key
                    )
                    entry = {"commands": [OWN], "guard": None}
                    self.assertEqual(miniyaml.loads(text), {"tests": {"repositories": {key: entry}}})


class TestStart(CliCase):
    COMMANDS: ClassVar[List[List[str]]] = [OWN]

    def test_an_entry_alone_is_enough(self):
        self.configure(tests={"repositories": {self.project: {"commands": self.COMMANDS}}})
        self.start()
        frozen = ws.read_json(os.path.join(self.workspace().dir, "execution", "test-commands.json"), None)
        self.assertEqual(frozen["commands"], self.COMMANDS)

    def test_neither_key_refuses_and_names_both(self):
        self.configure(tests={"repositories": {self.project + "-2": {"commands": self.COMMANDS}}})
        path = config_paths.project_config_path(self.project)
        tests = {"repositories": {self.project: {"commands": [OTHER]}}}
        config_mod.write_config_file(path, {"tests": tests}, "project")
        err = self.refused_untouched(2, "start", "--request", self.request_file)
        self.assertIn("no tests.commands in the global config", err)
        self.assertIn("tests.repositories", err)
        self.assertIn(config_mod.global_config_path(), err)
        self.assertIn("tests.repositories: {", err)
        self.assertIn("is ignored", err)

    def test_the_yaml_it_prints_works_as_it_is(self):
        self.configure(tests={"commands": []})
        code, _out, err = run_cli("start", "--request", self.request_file)
        self.assertEqual(code, 2, err)
        lines = err.splitlines()
        first = next(index for index, line in enumerate(lines) if line.strip() == "tests:")
        block = [line for line in lines[first:] if line.startswith("  ")]
        with mock.patch.object(miniyaml, "_pyyaml", None):
            tests = miniyaml.loads("\n".join(block))["tests"]
        self.assertEqual(tests["commands"], [GENERAL])
        self.configure(tests={"repositories": tests["repositories"]})
        self.assertEqual(self.load_commands(), [GENERAL])

    def load_commands(self) -> List[List[str]]:
        loaded = config_mod.load(self.project)
        return [list(command) for command in loaded.tests_settings().commands]


if __name__ == "__main__":
    unittest.main()
