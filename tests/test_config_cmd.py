"""``config show`` and ``config set``, and ``tests.repositories``: one repository's own test commands."""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, ClassVar, Dict, List, Optional
from unittest import mock

from helpers import TEST_WORKFLOW, CliCase, IsolatedCase, has_git, run_cli

from orchestra import config as config_mod
from orchestra import config_paths, home_state, miniyaml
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
        with mock.patch.object(config_mod, "write_config_file", side_effect=OSError("read-only")):
            code, _out, err = run_cli("config", "set", "gates.level", "B", "--note", NOTE)
        self.assertEqual(code, 2)
        self.assertIn("could not be written", err)
        self.assertEqual(self.files(), before)
        self.assertEqual([entry.get("failed") for entry in self.log()], [None, None, "read-only"])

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


if __name__ == "__main__":
    unittest.main()
