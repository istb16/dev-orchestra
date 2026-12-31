"""``config show`` and ``config set``, and ``tests.repositories``: one repository's own test commands."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import unittest
from typing import Any, Callable, ClassVar, Dict, List, Optional
from unittest import mock

from helpers import (
    TEST_WORKFLOW,
    CliCase,
    IsolatedCase,
    has_git,
    make_dir_link,
    read_file,
    remove_link,
    run_cli,
)

from orchestra import atomic_file, config_cmd, config_common, config_paths, home_state, miniyaml
from orchestra import config as config_mod
from orchestra import config_policy as policy_mod
from orchestra import workspace as ws

GENERAL: List[str] = ["python", "-m", "pytest"]
OWN: List[str] = ["python", "tests/run_parallel.py"]
OTHER: List[str] = ["make", "test"]

NOTE = "Yes, change it."
SECRET = "ghp_" + "a1B2" * 9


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
        # `config set` takes the same mapping, as JSON.
        self.write_global(commands=[GENERAL])
        code, _out, err = run_cli("config", "set", "tests.repositories", json.dumps(entries), "--note", NOTE)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.commands(), [OWN])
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
        tests = self.printed(err)
        self.assertEqual(tests["commands"], [GENERAL])
        self.configure(tests={"repositories": tests["repositories"]})
        self.assertEqual(self.load_commands(), [GENERAL])

    @unittest.skipUnless(has_git(), "git is required")
    def test_a_linked_worktree_is_told_its_main_checkouts_path(self):
        self.write("a.txt", "x\n")
        self.commit_all("init")
        linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", linked)
        self.configure(tests={"commands": []})
        os.chdir(linked)
        code, _out, err = run_cli("start", "--request", self.request_file)
        self.assertEqual(code, 2, err)
        [path] = self.printed(err)["repositories"]
        self.assertEqual(config_common.repository_key(path), config_common.repository_key(self.project))

    def printed(self, err: str) -> Dict[str, Any]:
        """The ``tests`` block of the YAML a refused ``start`` prints."""
        lines = err.splitlines()
        first = next(index for index, line in enumerate(lines) if line.strip() == "tests:")
        block = [line for line in lines[first:] if line.startswith("  ")]
        with mock.patch.object(miniyaml, "_pyyaml", None):
            return miniyaml.loads("\n".join(block))["tests"]

    def load_commands(self) -> List[List[str]]:
        loaded = config_mod.load(self.project)
        return [list(command) for command in loaded.tests_settings().commands]


class ConfigCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.global_path = config_mod.global_config_path()
        self.project_path = config_paths.project_config_path(self.project)

    def write_file(self, scope: str, **data: Any) -> None:
        path = self.global_path if scope == "global" else self.project_path
        config_mod.write_config_file(path, {"version": 2, **data}, scope)

    def store(self) -> home_state.Store:
        return home_state.open_store(self.project)

    def log(self) -> List[Dict[str, Any]]:
        return ws.read_jsonl(self.store().config_log_path)

    def files(self) -> List[Optional[bytes]]:
        found: List[Optional[bytes]] = []
        for path in (self.global_path, self.project_path):
            if os.path.exists(path):
                with open(path, "rb") as handle:
                    found.append(handle.read())
            else:
                found.append(None)
        return found

    def set_(self, key: str, value: str, *more: str) -> Dict[str, Any]:
        """``config set`` with the note, asserted to succeed; what it says as JSON."""
        code, out, err = run_cli("config", "set", key, value, "--note", NOTE, *more, "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def refused(self, *argv: str, code: int = 2) -> str:
        """``config set`` with ``argv`` exits ``code``, and both files and the record stay as they were."""
        before, logged = self.files(), self.log()
        found, out, err = run_cli("config", "set", *argv)
        self.assertEqual(found, code, out + err)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.log(), logged)
        self.assertNotIn("Traceback", err)
        return err

    def symlink(self, target: str, link: str) -> None:
        """A link to a file, there or not; the test is skipped where none can be made."""
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("cannot make a file symlink here: %s" % exc)

    def shown(self) -> Dict[str, Any]:
        code, out, err = run_cli("config", "show", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)


class TestShow(ConfigCase):
    def rows(self) -> Dict[str, Any]:
        return {row["key"]: (row["value"], row["origin"]) for row in self.shown()["settings"]}

    def test_show_names_each_origin(self):
        self.write_file(
            "global",
            preset="fast",
            gates={"level": "B"},
            tests={"commands": [GENERAL], "repositories": {self.project: {"commands": [OWN]}}},
            optimization={"security_paths": ["auth/"], "extra_high_risk_paths": ["a/"]},
            review={"exclude": ["*.lock"]},
        )
        self.write_file(
            "project",
            gates={"level": "C"},
            budget={"issue_usd": 1},
            review={"max_findings": 3},
            language={"reply": None},
            optimization={"extra_high_risk_paths": ["b/"]},
            reviewers_extra=[{"id": "mine", "provider": "claude", "role": "docs"}],
        )
        rows = self.rows()
        self.assertEqual(rows["preset"], ("fast", "global"))
        self.assertEqual(rows["gates.level"], ("B", "global"), "the project's value is ignored")
        self.assertEqual(rows["budget.issue_usd"], (21.0, "default"), "ignored, and no global one")
        self.assertEqual(rows["review.max_findings"], (3, "project"))
        self.assertEqual(rows["review.exclude"], (["*.lock"], "global"))
        self.assertEqual(rows["review.timeout_seconds"], (1800, "default"))
        self.assertEqual(rows["architect.provider"][1], "preset fast")
        self.assertEqual(rows["reviewers[0]"][1], "preset fast")
        self.assertEqual(rows["review.design.enabled"], (False, "preset fast"))
        self.assertEqual(rows["optimization.security_paths"], (["auth/"], "global"))
        self.assertEqual(rows["optimization.extra_high_risk_paths"], (["a/", "b/"], "global, project"))
        self.assertEqual(rows["tests.commands"], ([OWN], "global"), "this repository's own entry")
        extra = [value for key, value in rows.items() if key.startswith("reviewers[")][-1]
        self.assertEqual((extra[0]["id"], extra[1]), ("mine", "project"))
        self.assertNotIn("version", rows)

        found = self.shown()
        self.assertEqual(len(found["ignored"]), 2)
        self.assertEqual(found["files"], {"global": self.global_path, "project": self.project_path})
        self.assertTrue(any("tests.repositories gives this repository" in note for note in found["notes"]))
        code, out, _err = run_cli("config", "show")
        self.assertEqual(code, 0)
        self.assertIn('gates.level: "B"  [global]\n', out)
        self.assertIn("ignored: gates.level: ", out)

    def test_show_says_what_is_wrong_and_hides_secrets(self):
        self.write_file(
            "global",
            architect={"provider": "claude", "options": {"args": ["--api-key", "hunter2secret", SECRET]}},
            review={"max_findings": "many", "reveiw": 1},
        )
        code, out, err = run_cli("config", "show")
        self.assertEqual(code, 0, err)
        self.assertIn("problem: review.max_findings: ", out)
        self.assertIn("warning: review.reveiw in the global file: unknown key", out)
        _code, as_json, _err = run_cli("config", "show", "--json")
        for text in (out, as_json):
            self.assertNotIn(SECRET, text)
            self.assertNotIn("hunter2secret", text)
        with open(self.global_path, "w", encoding="utf-8") as handle:
            handle.write("review: [\n")
        code, _out, err = run_cli("config", "show")
        self.assertEqual(code, 2)
        self.assertIn(self.global_path, err)

    def test_show_has_the_fix_checkers_old_options(self):
        """Only the 1.x block holds them, so the composed configuration does not."""
        self.write_file("global", orchestrator={"options": {"args": ["--api-key", "hunter2secret"]}})
        self.assertEqual(self.rows()["orchestrator.options.args"], (["--api-key", "[redacted]"], "global"))

    def test_a_secret_in_an_ignored_or_a_wrong_value_is_masked(self):
        """After ``--api-key`` nothing but its place in the list says that a word is a secret."""
        argv = ["x", "--api-key", "hunter2secret"]
        self.write_file("global", tests={"commands": [[*argv, 3]]})
        entry = {self.project: {"commands": [argv]}}
        self.write_file("project", tests={"commands": [argv], "repositories": entry})
        code, out, err = run_cli("config", "show")
        self.assertEqual(code, 0, err)
        self.assertIn("problem: tests.commands[0]: every word must be", out)
        self.assertIn('ignored: tests.commands: [["x", "--api-key", "[redacted]"]] is set', out)
        self.assertIn("ignored: tests.repositories: ", out)
        request = self.write("request.md", "Do it.\n")
        said = [out, err]
        for command in (("config", "show", "--json"), ("doctor",), ("start", "--request", request)):
            _code, out, err = run_cli(*command)
            self.assertIn("--api-key", out + err, command)
            said += [out, err]
        self.assertNotIn("hunter2secret", "".join(said))

    def test_show_is_free(self):
        self.write_file("global", gates={"level": "B"})
        before = self.files()

        def free(where: str) -> None:
            with self.subTest(where):
                self.assertEqual(self.rows()["gates.level"], ("B", "global"))
                self.assertEqual(self.files(), before)

        free("a repository, no note")
        self.assertFalse(os.path.exists(os.path.join(self.project, ".ai")))
        home_state.record_stop(self.store(), home_state.STOP_KINDS[0], TEST_WORKFLOW, "x")
        with mock.patch.object(ws, "repo_root", side_effect=AssertionError("git was asked")):
            free("a scope stop")
        with mock.patch.object(home_state, "open_store", side_effect=home_state.HomeStateError("no home")):
            free("no store")
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        os.chdir(outside)
        free("outside a repository")


class TestSet(ConfigCase):
    def test_set_writes_global_by_default(self):
        self.write_file("project", review={"max_findings": 3})
        project = self.files()[1]
        found = self.set_("review.max_findings", "5")
        self.assertEqual((found["scope"], found["file"]), ("global", self.global_path))
        self.assertEqual((found["old"], found["new"]), (None, 5))
        self.assertIn("has the last word here", "\n".join(found["warnings"]))
        self.assertEqual(self.files()[1], project)
        self.assertEqual(
            config_mod.read_config_file(self.global_path), {"version": 2, "review": {"max_findings": 5}}
        )
        self.set_("review.max_findings", "4", "--scope", "project")
        self.assertEqual(
            config_mod.read_config_file(self.project_path), {"version": 2, "review": {"max_findings": 4}}
        )

    def test_set_reads_json_where_yaml_has_no_form(self):
        self.set_("tests.commands", json.dumps([GENERAL, OTHER]))
        self.set_("review.exclude", "[a.lock, 'b c']")
        self.set_("language.reply", "null")
        self.assertEqual(
            config_mod.read_config_file(self.global_path),
            {
                "version": 2,
                "tests": {"commands": [GENERAL, OTHER]},
                "review": {"exclude": ["a.lock", "b c"]},
                "language": {"reply": None},
            },
        )

    def test_set_is_a_human_gate(self):
        self.write_file("global", gates={"level": "B"})
        change = ("gates.level", "C")
        self.refused(*change)
        self.refused(*change, "--note", "")
        self.refused(*change, "--note", "Yes.\nAnd more.")
        self.assertIn("secret", self.refused(*change, "--note", "Yes, with " + SECRET))
        container = os.path.join(self.project, ".ai")
        with home_state.holding_live(self.store(), "design", "w", self.project, container):
            self.assertIn("a role run is live", self.refused(*change, "--note", NOTE))
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_DELEGATED": "1"}):
            self.assertIn("launched role", self.refused(*change, "--note", NOTE))
        self.set_(*change)
        home_state.record_stop(self.store(), home_state.STOP_KINDS[0], TEST_WORKFLOW, "x")
        self.refused("gates.level", "A", "--note", NOTE, code=10)

    def test_set_is_recorded(self):
        self.write_file("global", instructions={"architect": "Use %s." % SECRET})
        os.environ["DEV_ORCHESTRA2_SESSION"] = "s-1"
        self.set_("instructions.architect", "Keep %s out." % SECRET)
        [entry] = self.log()
        self.assertNotIn(SECRET, json.dumps(entry))
        self.assertTrue(entry.pop("ts"))
        self.assertIn("Use ", entry.pop("old"))
        self.assertIn("Keep ", entry.pop("new"))
        self.assertEqual(
            entry,
            {
                "schema": home_state.SCHEMA,
                "session_id": "s-1",
                "scope": "global",
                "file": self.global_path,
                "key": "instructions.architect",
                "note": NOTE,
            },
        )
        # No change without its record, and a write that failed says so there.
        with mock.patch.object(home_state, "record_config_change", side_effect=OSError("full")):
            self.assertIn("nothing is changed", self.refused("gates.level", "B", "--note", NOTE))
        before = self.files()
        for failure in (OSError("read-only"), config_mod.ConfigError("no such value")):
            with mock.patch.object(config_mod, "write_config_text", side_effect=failure):
                code, _out, err = run_cli("config", "set", "gates.level", "B", "--note", NOTE)
            self.assertEqual(code, 2)
            self.assertIn("could not be written", err)
            self.assertEqual(self.files(), before)
        failed = [entry.get("failed") for entry in self.log()]
        self.assertEqual(failed, [None, None, "read-only", None, "no such value"])

    def test_a_secret_named_by_the_entry_before_it_is_masked(self):
        args = ["--api-key", "hunter2secret"]
        self.write_file("global", architect={"provider": "claude", "options": {"args": args}})
        key = "architect.options.args[1]"
        found = self.set_(key, "hunter3secret")
        self.assertEqual((found["old"], found["new"]), ("[redacted]", "[redacted]"))
        said = [json.dumps(found)]
        whole = ("architect.options.args", '["--api-key", "hunter5secret"]')
        for change in ((key, "hunter4secret"), whole):
            code, out, err = run_cli("config", "set", *change, "--note", NOTE)
            self.assertEqual(code, 0, err)
            self.assertIn("[redacted]", out)
            said += [out, err]
        said.append(json.dumps(self.log()))
        self.assertNotRegex("".join(said), r"hunter\dsecret")
        layer = config_mod.read_config_file(self.global_path)
        self.assertEqual(layer["architect"]["options"]["args"], ["--api-key", "hunter5secret"])

    def test_a_refusal_shows_no_secret(self):
        argv = '["x", "--api-key", "hunter2secret"'
        for value, scope in (
            ("[%s, 3]]" % argv, "global"),
            ("[%s]" % argv, "global"),  # neither YAML nor JSON
            ("[%s]]" % argv, "project"),
        ):
            with self.subTest(value=value, scope=scope):
                err = self.refused("tests.commands", value, "--scope", scope, "--note", NOTE)
                self.assertIn("tests.commands", err)
                self.assertNotIn("hunter2secret", err)

    def test_a_write_cut_short_leaves_the_old_file(self):
        self.set_("gates.level", "B")
        before, names = self.files(), sorted(os.listdir(self.config_home))
        held = PermissionError(13, "The file is in use")
        with (
            mock.patch.object(atomic_file, "rename_over", side_effect=held),
            mock.patch.object(atomic_file.time, "sleep"),
        ):
            code, _out, err = run_cli("config", "set", "gates.level", "C", "--note", NOTE)
        self.assertEqual(code, 2, err)
        self.assertIn("could not be written", err)
        self.assertEqual(self.files(), before)
        self.assertEqual(sorted(os.listdir(self.config_home)), names, "no temporary file is left")
        self.assertIn("The file is in use", self.log()[-1]["failed"])

    def store_python(self):
        """Act as a Microsoft Store Python: what it creates is redirected, the file already there is not."""
        made = "C:\\Users\\u\\AppData\\Local\\Packages\\X\\LocalCache\\Roaming\\"
        return mock.patch.object(
            config_mod,
            "package_redirected",
            lambda path: made + os.path.basename(path) if path.endswith(".tmp") else None,
        )

    def test_a_store_python_writes_into_the_real_file(self):
        """A rename would hide the file behind a copy no other Python reads."""
        self.set_("gates.level", "B")
        names = sorted(os.listdir(self.config_home))
        with self.store_python(), mock.patch.object(atomic_file, "rename_over") as rename:
            self.set_("gates.level", "C")
        rename.assert_not_called()
        self.assertEqual(config_mod.read_config_file(self.global_path)["gates"], {"level": "C"})
        self.assertEqual(sorted(os.listdir(self.config_home)), names, "no temporary file is left")

    def test_a_store_python_that_fails_puts_the_old_content_back(self):
        self.set_("gates.level", "B")
        before, names = self.files(), sorted(os.listdir(self.config_home))
        overwrite, calls = config_mod._overwrite, []

        def cut_short(path, content):
            calls.append(path)
            if len(calls) == 1:
                overwrite(path, content[:10])
                raise OSError(28, "No space left on device")
            overwrite(path, content)

        with self.store_python(), mock.patch.object(config_mod, "_overwrite", cut_short):
            code, _out, err = run_cli("config", "set", "gates.level", "C", "--note", NOTE)
        self.assertEqual(code, 2, err)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.files(), before)
        self.assertEqual(sorted(os.listdir(self.config_home)), names, "no temporary file is left")
        self.assertIn("No space left", self.log()[-1]["failed"])

    def test_a_linked_global_file_stays_a_link(self):
        dotfiles = os.path.join(self.tmp, "dotfiles")
        os.makedirs(dotfiles)
        real = os.path.join(dotfiles, "config.yaml")
        config_mod.write_config_file(real, {"version": 2, "gates": {"level": "B"}}, "global")
        self.symlink(real, self.global_path)
        self.set_("gates.level", "C")
        self.assertTrue(os.path.islink(self.global_path))
        self.assertEqual(config_mod.read_config_file(real)["gates"], {"level": "C"})
        self.assertEqual(os.listdir(dotfiles), ["config.yaml"])

    @unittest.skipUnless(os.name == "posix", "Windows has no such modes")
    def test_a_file_keeps_its_mode(self):
        self.write_file("project", review={"max_findings": 3})
        os.chmod(self.project_path, 0o644)
        self.set_("review.max_findings", "4", "--scope", "project")
        self.assertEqual(stat.S_IMODE(os.stat(self.project_path).st_mode), 0o644)

    @unittest.skipUnless(os.name == "posix", "Windows has no such modes")
    def test_a_new_file_follows_the_umask(self):
        for umask, mode in ((0o022, 0o644), (0o027, 0o640)):
            with self.subTest(umask=oct(umask)):
                before = os.umask(umask)
                try:
                    self.set_("review.max_findings", "4", "--scope", "project")
                finally:
                    os.umask(before)
                self.assertEqual(stat.S_IMODE(os.stat(self.project_path).st_mode), mode)
                os.remove(self.project_path)

    def test_one_change_at_a_time(self):
        self.write_file("global", gates={"level": "B"})
        path = home_state.config_lock_path(self.store())
        other = home_state.Store(self.store().home, "another-repository")
        self.assertEqual(home_state.config_lock_path(other), path)
        project = ("review.max_findings", "4", "--scope", "project")
        with ws.owned_lock(path) as lock, mock.patch.object(config_cmd, "_LOCK_SECONDS", 0.0):
            self.assertTrue(lock.acquired)
            os.utime(lock.path, (1, 1))  # however old, it is its holder's
            for change in (("gates.level", "C"), project):
                self.assertIn("another `config set`", self.refused(*change, "--note", NOTE))

        held: List[str] = []

        def spy(name: str, original: Callable[..., Any]) -> Callable[..., Any]:
            def call(*args: Any) -> Any:
                with ws.owned_lock(path, timeout=0.0) as lock:
                    if not lock.acquired:
                        held.append(name)
                return original(*args)

            return call

        with (
            mock.patch.object(config_cmd, "_text", spy("read", config_cmd._text)),
            mock.patch.object(
                home_state, "record_config_change", spy("record", home_state.record_config_change)
            ),
            mock.patch.object(config_mod, "write_config_text", spy("write", config_mod.write_config_text)),
        ):
            self.set_("gates.level", "C")
        self.assertEqual(held, ["read", "record", "write"])
        with ws.owned_lock(path, timeout=0.0) as lock:
            self.assertTrue(lock.acquired, "released after the write")
        self.assertEqual([name for name in os.listdir(self.project) if name.endswith(".lock")], [])

    def test_both_files_are_read_again_under_the_lock(self):
        """A ``config set`` that ends just before this one takes the lock is seen by the check."""
        self.write_file("global", architect={"provider": "claude"})
        before, original = self.files()[0], config_cmd._locked

        def late(store: home_state.Store) -> Any:
            self.write_file("project", architect={"model": {"effort": "high"}})
            return original(store)

        with mock.patch.object(config_cmd, "_locked", late):
            code, _out, err = run_cli("config", "set", "architect.provider", "agy", "--note", NOTE)
        self.assertEqual(code, 2, err)
        self.assertIn("effort", err)
        self.assertEqual((self.files()[0], self.log()), (before, []))

    def test_a_linked_project_file_is_refused(self):
        self.write_file("global", gates={"level": "B"})
        there = os.path.join(self.tmp, "there.yaml")
        config_mod.write_config_file(there, {"version": 2}, "project")
        inside = self.write("conf/orchestra.yaml", "version: 2\n")
        head = self.write(".git/HEAD", "ref: refs/heads/main\n")
        missing = [os.path.join(self.tmp, "missing.yaml"), os.path.join(self.project, ".git", "missing")]
        change = ("review.max_findings", "4", "--scope", "project", "--note", NOTE)
        for target in (there, self.global_path, inside, head, *missing):
            with self.subTest(target=target):
                self.symlink(target, self.project_path)
                self.assertIn("is a link, so it is not written", self.refused(*change))
                os.unlink(self.project_path)
        self.assertEqual([path for path in missing if os.path.exists(path)], [])
        self.assertEqual(read_file(head), "ref: refs/heads/main\n")
        for path in (there, inside):
            self.assertEqual(config_mod.read_config_file(path), {"version": 2})

    def test_a_project_file_below_a_link_out_of_the_repository_is_refused(self):
        outside, link = os.path.join(self.tmp, "outside"), os.path.join(self.project, "sub")
        os.makedirs(outside)
        try:
            make_dir_link(link, outside)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        path = os.path.join(link, os.path.basename(self.project_path))
        config_mod.write_config_file(path, {"version": 2}, "project")
        loaded = config_mod.LoadedConfig({}, None, path, False)
        with self.assertRaisesRegex(config_cmd._Refused, "out of the repository"):
            config_cmd._target(self.project, loaded, "project")

    def test_a_linked_workspace_is_refused_in_a_project_file(self):
        outside, link = os.path.join(self.tmp, "outside"), os.path.join(self.project, "out")
        os.makedirs(outside)
        try:
            make_dir_link(link, outside)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        err = self.refused("workspace.dir", "out", "--scope", "project", "--note", NOTE)
        self.assertIn("a link takes this directory out", err)

    def test_a_global_write_is_checked_with_the_project_file(self):
        self.write_file("global", architect={"provider": "claude"})
        effort = {"model": {"effort": "high"}}
        self.write_file("project", architect=effort)
        err = self.refused("architect.provider", "agy", "--note", NOTE)
        self.assertIn("effort", err)
        self.assertIn("(with this repository's project file, .dev-orchestra.yaml)", err)
        # What was wrong with the project file before stops nothing, on the same key either.
        self.write_file("project", architect=effort, review={"max_findings": "many"})
        self.set_("gates.level", "B")
        self.set_("review.max_findings", "4")
        self.refused("architect.provider", "agy", "--note", NOTE)

    def test_a_project_problem_the_write_rewords_counts_as_its_own(self):
        self.write_file("global", architect={"provider": "claude"})
        self.write_file("project", architect={"model": {"effort": "bogus"}})
        self.set_("gates.level", "B")
        err = self.refused("architect.provider", "codex", "--note", NOTE)
        self.assertIn("(with this repository's project file, .dev-orchestra.yaml)", err)

    def test_the_old_value_is_found_under_an_old_name(self):
        iterations = ({"max_iterations": 3}, '{"max_iterations": 4}')
        rows: Any = (
            ({"review": {"max_review_iterations": 3}}, "review.code", *iterations),
            ({"optimization": {"level": "quality"}}, "review.max_findings", "quality", "4"),
            ({"progress": {"interval_seconds": 60}}, "progress.wait_seconds", 60, "90"),
            ({"progress": {"updates": False}}, "progress.wait_seconds", False, "90"),
        )
        for written, key, old, value in rows:
            with self.subTest(written=written):
                self.write_file("global", **written)
                self.assertEqual(self.set_(key, value)["old"], old)
                self.assertEqual(self.log()[-1]["old"], old)

    def test_a_new_name_replaces_the_old_one(self):
        self.write_file("global", review={"max_review_iterations": 3})
        found = self.set_("review.code.max_iterations", "4")
        self.assertEqual((found["old"], found["new"]), (3, 4))
        self.assertEqual(
            config_mod.read_config_file(self.global_path),
            {"version": 2, "review": {"code": {"max_iterations": 4}}},
        )

    def test_the_version_a_write_leaves(self):
        config_mod.write_config_file(self.global_path, {"version": 1, "gates": {"level": "B"}}, "global")
        self.set_("roles.architect.provider", "claude")
        self.assertEqual(
            config_mod.read_config_file(self.global_path),
            {"version": 2, "gates": {"level": "B"}, "roles": {"architect": {"provider": "claude"}}},
        )
        self.assertFalse(os.path.exists(self.project_path))
        self.set_("review.max_findings", "4", "--scope", "project")
        self.assertEqual(
            read_file(self.project_path),
            config_mod.file_header("project")
            + "review:\n  max_findings: 4\nversion: %d\n" % config_mod.WRITE_VERSION,
        )

    def test_set_warns_of_what_the_write_brought(self):
        self.write_file("global", nope=1)
        self.assertTrue(any("nope in the global file" in line for line in self.shown()["warnings"]))
        code, _out, err = run_cli(
            "config", "set", "review.max_findings", "2", "--scope", "project", "--note", NOTE
        )
        self.assertEqual(code, 0, err)
        [line] = err.splitlines()
        self.assertTrue(line.startswith("warning: review.max_findings: the project config"), line)

    def test_set_says_when_this_repositorys_own_tests_win(self):
        entry = {self.project: {"guard": False}}
        self.write_file("global", tests={"commands": [GENERAL], "repositories": entry})
        said = "%s: this repository's entry in tests.repositories sets it too, which has the last word here"
        self.assertEqual(self.set_("tests.guard", "true")["warnings"], [said % "tests.guard"])
        self.assertEqual(self.set_("tests.commands", json.dumps([OTHER]))["warnings"], [])
        whole = {"commands": [GENERAL], "repositories": {self.project: {"commands": [OWN]}}}
        self.assertEqual(self.set_("tests", json.dumps(whole))["warnings"], [said % "tests.commands"])

    def test_the_command_a_refusal_names_works(self):
        project = ("--scope", "project", "--note", NOTE)
        commands = [["echo", "it's a b", 'say "x"'], OTHER]
        for key, value in (("tests.commands", commands), ("tests.guard", False), ("gates.level", "C")):
            text = value if isinstance(value, str) else json.dumps(value)
            with self.subTest(key=key):
                self.paste(self.refused(key, text, *project))
                self.assertEqual(
                    config_mod.get_path(config_mod.read_config_file(self.global_path), key), value
                )
        self.write_file("project", workspace={"dir": "../a b"})
        [line] = self.shown()["ignored"]
        self.paste(line)
        self.assertEqual(config_mod.read_config_file(self.global_path)["workspace"], {"dir": "../a b"})

    def paste(self, line: str) -> None:
        """Run the command ``line`` names between backquotes, with the human's words for the note."""
        argv = shlex.split(line.split("`")[1])
        self.assertEqual(argv[-2:], ["--note", "WORDS"])
        code, _out, err = run_cli(*argv[1:-1], NOTE)
        self.assertEqual(code, 0, err)

    def test_set_needs_a_repository_and_a_store(self):
        self.write_file("global", gates={"level": "B"})
        change = ("gates.level", "C", "--note", NOTE)
        broken = mock.patch.object(home_state, "open_store", side_effect=home_state.HomeStateError("no home"))
        before = self.files()
        with broken:
            code, _out, err = run_cli("config", "set", *change)
        self.assertEqual((code, self.files()), (2, before))
        self.assertIn("no home", err)
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        os.chdir(outside)
        code, _out, _err = run_cli("config", "set", *change)
        self.assertEqual((code, self.files()), (2, before))
        self.assertEqual(self.log(), [])

    def test_set_refuses_and_writes_nothing(self):
        self.write_file("global", review={"max_findings": 5})
        self.write_file("project", review={"exclude": ["*.lock"]})
        entry = "tests.repositories"
        project = ("--scope", "project")
        cases = [
            # A name to use instead.
            (("review.max_review_iterations", "3"), "is now review.code.max_iterations"),
            (("optimization.level", "quality"), "is now review.max_findings: set that instead (10 "),
            (("progress.interval_seconds", "60"), "is now progress.wait_seconds"),
            (("orchestrator.provider", "claude"), "is now roles.fix_checker.provider"),
            (("orchestrator.options.args", "[a]"), "is now roles.fix_checker, which takes no options"),
            (("optimization.auto_tier", "true"), "optimization.auto_tier was removed: "),
            (("reviewers[0].when", "always"), "reviewers[].when was removed: "),
            (("design.require_approval", "true"), "set gates.level to B"),
            (("review.max_finding", "3"), "unknown key (did you mean review.max_findings?)"),
            (("review", '{"max_review_iterations": 3}'), "is now review.code.max_iterations"),
            # Not a key, or not one a dotted path can name.
            (("", "3"), "empty configuration path"),
            (("review..max_findings", "3"), "is not a key"),
            (("review[x]", "3"), "malformed path segment"),
            (("%s.C:/x.guard" % entry, "false"), "set the whole of tests.repositories"),
            (("reviewers[0].role", "docs"), "set the whole list first"),
            # The value.
            (("review.max_findings", "many"), "review.max_findings: must be"),
            (("tests.commands", "[[a, b"), "tests.commands: must be"),
            (("review.exclude", "a: [\n"), "is given as JSON"),
            (("review.exclude", "[" * 20000 + "]" * 20000), "review.exclude"),
            # Shallow enough to read and too deep to copy, as 20000 is on some systems.
            (("review.exclude", "[" * 900 + "1" + "]" * 900), "nests more than 20 deep"),
            (("tests.commands", "make test"), "tests.commands: must be"),
            (("tests", "3"), "tests"),
            (("reviewers", '[{"id": "x"}]'), "reviewers[0]"),
            (("preset", "fastest"), "preset: unknown"),
            (("version", "7"), "version"),
            ((entry, '{"relative": {"guard": false}}'), "must be an absolute path"),
            # The project file.
            (("tests.commands", '[["make"]]', *project), "is taken only from the global config"),
            (("tests", '{"guard": false}', *project), "is taken only from the global config"),
            (("gates.level", "C", *project), "is taken only from the global config"),
            (("workspace.dir", "../out", *project), "outside the repository"),
            (("preset", "fast", *project), "only the global file can name a preset"),
        ]
        for argv, said in cases:
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused(*argv, "--note", NOTE))
        with self.subTest("a JSON file holds no NaN"):
            os.remove(self.project_path)
            with open(os.path.join(self.project, ".dev-orchestra.json"), "w", encoding="utf-8") as handle:
                handle.write('{"version": 2}\n')
            self.refused("budgets.test", ".nan", *project, "--note", NOTE)

    def test_a_problem_already_there_does_not_stop_another_key(self):
        self.write_file("global", review={"max_findings": "many"})
        self.set_("gates.level", "B")
        self.refused("review.max_findings", "lots", "--note", NOTE)
        self.set_("review.max_findings", "4")

    def test_a_bad_value_of_a_seat_is_not_replaced_by_another(self):
        seat = {"id": "mine", "provider": "claude", "role": "docs", "model": {"family": 3}}
        self.write_file(
            "global",
            architect={"provider": "agy", "options": {"skip_permissions": "yes"}},
            reviewers=[seat],
            reviewers_extra=[dict(seat, id="more")],
        )
        self.set_("gates.level", "B")
        for key, value in (
            ("architect.options.skip_permissions", "maybe"),
            ("reviewers[0].model.family", "4"),
            ("reviewers_extra[0].model.family", "4"),
        ):
            with self.subTest(key=key):
                self.assertIn("must be", self.refused(key, value, "--note", NOTE))

    def test_set_keeps_comments_unless_told(self):
        change = ("gates.level", "B")
        self.set_(*change)
        self.set_("gates.level", "C")  # the header it wrote itself does not count
        with open(self.global_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("# mine\n")
        err = self.refused(*change, "--note", NOTE)
        self.assertIn("--drop-comments", err)
        self.set_(*change, "--drop-comments")
        with open(self.global_path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("# mine", text)
        self.assertIn("level: B", text)

    def test_the_header_of_another_version_is_the_tools_too(self):
        body = "version: 2\n"
        for scope in ("global", "project", ""):
            with self.subTest(scope):
                self.assertEqual(config_mod.strip_tool_header(config_mod.file_header(scope) + body), body)
        old = config_mod.file_header("global").replace("the built-in defaults", "what an old version said")
        self.assertNotIn(old, [config_mod.file_header(scope) for scope in ("global", "project", "")])
        with open(self.global_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(old + body)
        self.set_("gates.level", "B")
        # A comment right below the header is the user's.
        with open(self.global_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(old + "# mine\n" + body)
        self.assertIn("--drop-comments", self.refused("gates.level", "C", "--note", NOTE))


if __name__ == "__main__":
    unittest.main()
