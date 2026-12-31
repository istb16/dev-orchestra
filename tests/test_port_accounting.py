"""``tests/port_accounting.py`` and the three files it reads (#461, section 2a of the T1 plan)."""

from __future__ import annotations

import ast
import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from typing import Dict, List, Set, Tuple
from unittest import mock

import import_closure
import port_accounting as pa
from helpers import REPO_ROOT

#: The 1.x release the tests came from.
AGAINST = "v1.6.0"


def main_modules() -> Set[str]:
    """The package's modules once PR 1 has deleted what is outside the closure.

    The closure, the carried facade and the modules 2.0 added: test_import_closure
    holds the package to exactly this.
    """
    modules = import_closure.module_files(import_closure.PACKAGE_DIR)
    reached, _ = import_closure.closure(import_closure.SEEDS, modules)
    names = set(reached) | set(import_closure.CARRIED) | set(import_closure.ADDED)
    found = set()
    for name in names:
        dotted = name[: -len(".__init__")] if name.endswith(".__init__") else name
        if dotted != "__init__":
            found.add(dotted)
    return found


def imports_the_old_package(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(
            alias.name.split(".")[0] == pa.OLD_PACKAGE for alias in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == pa.OLD_PACKAGE:
            return True
    return False


def main_test_files() -> Dict[str, str]:
    """The test files of main.

    A file still on the 1.x package is not ported, and a file
    removed_from_main.txt lists whole leaves with PR 1: neither is on main,
    whether or not it is deleted yet.
    """
    whole = {removal.id for removal in pa.read_removed(pa.read_file(pa.REMOVED)) if "::" not in removal.id}
    return {
        path: source
        for path, source in pa.working_files().items()
        if path not in whole and not imports_the_old_package(source)
    }


def committed():
    subjects = pa.read_command_subjects(pa.read_file(pa.COMMAND_SUBJECTS))
    removals = pa.read_removed(pa.read_file(pa.REMOVED))
    regressions = pa.read_regressions(pa.read_file(pa.REGRESSIONS))
    return subjects, removals, regressions


def has_revision(revision: str) -> bool:
    if shutil.which("git") is None:
        return False
    found = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", revision + "^{commit}"],
        cwd=REPO_ROOT,
        capture_output=True,
    )
    return found.returncode == 0


class TestTheCommittedFiles(unittest.TestCase):
    def test_they_are_well_formed(self):
        subjects, removals, regressions = committed()
        self.assertTrue(subjects)
        self.assertTrue(removals)
        self.assertTrue(regressions)

    def test_every_subject_they_remove_for_is_absent_from_main(self):
        subjects, removals, _ = committed()
        modules = main_modules()
        present = []
        for removal in removals:
            if removal.rule == "b" and removal.subject != "any":
                if removal.subject in modules:
                    present.append("%s: module %s" % (removal.id, removal.subject))
            elif removal.rule == "a" and removal.subject != "any":
                words = tuple(removal.subject.split())
                if subjects.get(words, "") in modules or words not in subjects:
                    present.append("%s: command %s" % (removal.id, removal.subject))
            elif removal.rule == "f" and pa.repository_has(removal.subject.rstrip("/")):
                present.append("%s: file %s" % (removal.id, removal.subject))
            elif removal.rule == "n" and pa.module_defines(*removal.subject.rsplit(".", 1)):
                present.append("%s: name %s" % (removal.id, removal.subject))
        self.assertEqual(present, [])

    def test_every_ported_regression_is_on_main(self):
        _, _, regressions = committed()
        files = main_test_files()
        _, ids = pa.ids_of(files, pa.NEW_PACKAGE)
        for regression in regressions:
            self.assertTrue(pa.exists_on_main(regression, ids, files), regression)

    def test_every_moved_module_has_a_kept_test_that_uses_it(self):
        files = main_test_files()
        modules = main_modules()
        parsed, ids = pa.ids_of(files, pa.NEW_PACKAGE)
        used: Set[str] = set()
        for relative, class_name, test in ids.values():
            if os.path.basename(relative) in pa.INFRASTRUCTURE_TESTS:
                continue
            used |= pa.analyse(parsed[relative], class_name, test, modules).used
        moved = modules - set(import_closure.ADDED)
        self.assertEqual(sorted(moved - used), [])


def under_ci() -> bool:
    """Whether this is a CI run, where a missing release fails rather than skips."""
    return os.environ.get("CI", "").strip().lower() not in ("", "0", "false")


class TestUnderCi(unittest.TestCase):
    """A missing release fails under CI and skips elsewhere, and CI must fetch it."""

    def test_only_a_set_non_false_value_is_a_ci_run(self):
        for value, expected in (
            ("", False),
            ("0", False),
            ("false", False),
            ("False", False),
            ("true", True),
            ("1", True),
        ):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"CI": value}):
                    self.assertIs(under_ci(), expected)

    def test_an_unset_ci_is_not_a_ci_run(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CI", None)
            self.assertFalse(under_ci())

    def test_every_ci_job_that_runs_the_suite_fetches_the_release(self):
        with open(os.path.join(REPO_ROOT, ".github", "workflows", "ci.yml"), encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        jobs: Dict[str, List[str]] = {}
        current = None
        in_jobs = False
        for line in lines:
            if line == "jobs:":
                in_jobs = True
            elif in_jobs and re.match(r"  [\w-]+:\s*$", line):
                current = line.strip().rstrip(":")
                jobs[current] = []
            elif in_jobs and current:
                jobs[current].append(line)
        running = {
            name: "\n".join(body) for name, body in jobs.items() if "tests/run_parallel.py" in "\n".join(body)
        }
        self.assertTrue(running)
        for name, text in running.items():
            with self.subTest(job=name):
                self.assertRegex(text, r"git fetch[^\n]*refs/tags/%s" % re.escape(AGAINST))


class TestAgainstTheRelease(unittest.TestCase):
    def setUp(self) -> None:
        if has_revision(AGAINST):
            return
        if under_ci():
            self.fail("%s is not in this clone; CI must fetch it, or this test checks nothing" % AGAINST)
        self.skipTest("%s is not in this clone" % AGAINST)

    def test_every_removed_test_is_accounted_for(self):
        subjects, removals, regressions = committed()
        old_files, old_modules = pa.revision_files(AGAINST)
        accounting = pa.account(
            old_files, old_modules, main_test_files(), main_modules(), subjects, removals, regressions
        )
        if accounting.problems:
            self.fail(summary(accounting.problems))


#: A problem with one line of removed_from_main.txt.
_PROBLEM = re.compile(r"(tests/test_\w+\.py)(\S*) \((removed_from_main\.txt:\d+)\): (.*?)(?: \((.*)\))?$")


def summary(problems: List[str]) -> str:
    """The problems grouped: per file not ported yet, and per line of removed_from_main.txt."""
    unported = {path for path, source in pa.working_files().items() if imports_the_old_package(source)}
    counts: Dict[str, int] = {}
    groups: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    other: List[str] = []
    for problem in problems:
        found = re.match(r"(tests/test_\w+\.py)", problem)
        line = _PROBLEM.match(problem)
        if found and found.group(1) in unported and problem.endswith("is not in removed_from_main.txt"):
            counts[found.group(1)] = counts.get(found.group(1), 0) + 1
        elif line:
            key = ("%s %s" % (line.group(1), line.group(3)), line.group(4))
            groups.setdefault(key, []).append((line.group(2), line.group(5) or ""))
        else:
            other.append(problem)
    lines = []
    if counts:
        listed = " ".join("%s(%d)" % (path[len("tests/") :], count) for path, count in sorted(counts.items()))
        lines.append("tests not ported and not listed, per file: " + listed)
    for (where, message), items in sorted(groups.items()):
        lines.append("%s: %s: %d tests" % (where, message, len(items)))
        for detail in sorted({detail for _, detail in items}):
            tests = [test for test, said in items if said == detail]
            lines.append("    %s x%d: %s" % ((detail or "-")[:120], len(tests), " ".join(tests[:2])))
    return "\n" + "\n".join(lines + other)


# --------------------------------------------------------------------------- the rules, on fixtures

OLD_TESTS = """\
import os
from helpers import REPO_ROOT, run_cli
from orchestrator import doctor, jobs, units_run

SKILL = os.path.join(REPO_ROOT, "skills", "x", "SKILL.md")


class TestOld:
    def test_runs_a_deleted_command(self):
        run_cli("doctor", "--fast")

    def test_runs_a_kept_command(self):
        run_cli("jobs", "wait")

    def test_refers_to_a_deleted_module(self):
        doctor.check()

    def test_deleted_and_moved(self):
        units_run.go(jobs.read)

    def test_reads_the_skill(self):
        open(SKILL).read()

    def test_moved_away(self):
        jobs.read()

    def test_kept(self):
        jobs.read()
"""

NEW_TESTS = """\
from orchestra import jobs


class TestOld:
    def test_kept(self):
        jobs.read()


class TestElsewhere:
    def test_moved_here(self):
        jobs.read()
"""

SUBJECTS = {("doctor",): "doctor", ("jobs", "wait"): "jobs"}
OLD_MODULES = {"doctor", "jobs", "units_run"}
NEW_MODULES = {"jobs"}
OLD = "tests/test_old.py::TestOld::"


def removal(test: str, rule: str, subject: str, retarget: str = "-", line: int = 1) -> pa.Removal:
    return pa.Removal(OLD + test, rule, subject, retarget, line)


class TestTheRules(unittest.TestCase):
    def problems(
        self,
        removals: List[pa.Removal],
        on_main=lambda path: False,
        regressions=(),
        defines=lambda module, name: False,
    ) -> List[str]:
        accounting = pa.account(
            {"tests/test_old.py": OLD_TESTS},
            OLD_MODULES,
            {"tests/test_old.py": NEW_TESTS},
            NEW_MODULES,
            SUBJECTS,
            removals,
            list(regressions),
            on_main,
            defines,
        )
        return accounting.problems

    def full(self, **replace: pa.Removal) -> List[pa.Removal]:
        entries = {
            "test_runs_a_deleted_command": removal("test_runs_a_deleted_command", "a", "doctor"),
            "test_runs_a_kept_command": removal("test_runs_a_kept_command", "b", "any"),
            "test_refers_to_a_deleted_module": removal("test_refers_to_a_deleted_module", "b", "doctor"),
            "test_deleted_and_moved": removal(
                "test_deleted_and_moved", "b", "units_run", "tests/test_old.py::TestElsewhere"
            ),
            "test_reads_the_skill": removal("test_reads_the_skill", "f", "skills/x/SKILL.md"),
            "test_moved_away": removal(
                "test_moved_away", "m", "jobs", "tests/test_old.py::TestElsewhere::test_moved_here"
            ),
        }
        entries.update(replace)
        return list(entries.values())

    def only(self, problems: List[str], test: str) -> str:
        """The first problem naming ``test``; "" when there is none."""
        found = [problem for problem in problems if test in problem]
        return found[0] if found else ""

    def test_rule_a_holds_only_for_a_command_whose_subject_is_deleted(self):
        problems = self.problems(self.full())
        self.assertFalse(self.only(problems, "test_runs_a_deleted_command"))
        kept = removal("test_runs_a_kept_command", "a", "jobs wait")
        problems = self.problems(self.full(test_runs_a_kept_command=kept))
        self.assertIn(
            "runs no command whose subject is deleted", self.only(problems, "test_runs_a_kept_command")
        )

    def test_a_reused_name_counts_as_a_deleted_module(self):
        """T7: a new module with a 1.x name is not the 1.x module, so a command of that one is gone."""
        entry = removal("test_runs_a_kept_command", "a", "jobs wait")
        with mock.patch.object(pa, "REUSED", frozenset({"jobs"})):
            problems = self.problems(self.full(test_runs_a_kept_command=entry))
        self.assertEqual(self.only(problems, "test_runs_a_kept_command"), "")

    def test_rule_b_holds_only_for_a_deleted_module(self):
        problems = self.problems(self.full())
        self.assertFalse(self.only(problems, "test_refers_to_a_deleted_module"))
        # test_runs_a_kept_command refers to doctor only through the file's imports.
        self.assertIn("refers to no deleted module", self.only(problems, "test_runs_a_kept_command"))

    def test_rule_a_with_subject_any_takes_any_deleted_command(self):
        anything = removal("test_runs_a_deleted_command", "a", "any")
        problems = self.problems(self.full(test_runs_a_deleted_command=anything))
        self.assertFalse(self.only(problems, "deleted_command"))
        other = removal("test_runs_a_deleted_command", "a", "status")
        problems = self.problems(self.full(test_runs_a_deleted_command=other))
        self.assertIn("rule a names 'status', which it does not run", self.only(problems, "deleted_command"))

    def test_rule_ab_holds_for_a_deleted_command_or_a_deleted_module(self):
        for test, subject in (
            ("test_runs_a_deleted_command", "any"),
            ("test_refers_to_a_deleted_module", "any"),
        ):
            with self.subTest(test=test):
                entry = removal(test, "ab", subject)
                self.assertFalse(self.only(self.problems(self.full(**{test: entry})), test))

    def test_rule_ab_fails_for_neither(self):
        entry = removal("test_runs_a_kept_command", "ab", "any")
        problems = self.problems(self.full(test_runs_a_kept_command=entry))
        self.assertIn(
            "rule ab, but it neither runs a deleted command nor refers to a deleted module",
            self.only(problems, "test_runs_a_kept_command"),
        )

    def test_an_entry_for_no_1x_test_is_reported(self):
        problems = self.problems([*self.full(), removal("test_never_was", "b", "any", line=7)])
        self.assertIn("removed_from_main.txt:7: %stest_never_was is not a 1.x test" % OLD, problems)

    def test_a_moved_module_needs_a_retarget_on_main(self):
        untargeted = removal("test_deleted_and_moved", "b", "units_run")
        problems = self.problems(self.full(test_deleted_and_moved=untargeted))
        self.assertIn("uses jobs, which moved", self.only(problems, "test_deleted_and_moved"))
        absent = removal("test_deleted_and_moved", "b", "units_run", "tests/test_old.py::TestGone")
        problems = self.problems(self.full(test_deleted_and_moved=absent))
        self.assertIn("is not on main", self.only(problems, "test_deleted_and_moved"))

    def test_rule_f_holds_for_a_path_the_body_reads_that_left_main(self):
        self.assertFalse(self.only(self.problems(self.full()), "test_reads_the_skill"))
        still = self.problems(self.full(), on_main=lambda path: path == "skills/x/SKILL.md")
        self.assertIn("which is still on main", self.only(still, "test_reads_the_skill"))
        other = removal("test_reads_the_skill", "f", "install/install.sh")
        problems = self.problems(self.full(test_reads_the_skill=other))
        self.assertIn("which it does not read", self.only(problems, "test_reads_the_skill"))

    def test_rule_m_names_where_the_test_went(self):
        self.assertFalse(self.only(self.problems(self.full()), "test_moved_away"))
        with self.assertRaises(pa.AccountingError):
            pa.read_removed("tests/test_old.py::TestOld::test_moved_away\tm\tjobs\t-\n")

    def test_rule_n_holds_for_a_name_the_body_reaches_that_its_module_lost(self):
        test = "test_moved_away"
        for subject, defined, said in (
            ("jobs.read", False, ""),
            ("jobs.read", True, "which is still on main"),
            ("jobs.write", False, "which it does not reach"),
            ("doctor.read", False, "which it does not reach"),
        ):
            with self.subTest(subject=subject, defined=defined):
                entries = self.full(**{test: removal(test, "n", subject)})
                found = self.only(
                    self.problems(entries, defines=lambda module, name, defined=defined: defined), test
                )
                self.assertEqual(bool(found), bool(said))
                self.assertIn(said, found)

    def test_a_name_is_defined_by_a_function_or_an_assignment(self):
        self.assertTrue(pa.module_defines("optimization", "findings_cap"))
        self.assertTrue(pa.module_defines("optimization", "DEFAULT_LEVEL"))
        self.assertFalse(pa.module_defines("optimization", "not_there"))

    def test_a_test_that_disappears_unlisted_is_reported(self):
        entries = [entry for entry in self.full() if not entry.id.endswith("test_moved_away")]
        problems = self.problems(entries)
        self.assertIn(OLD + "test_moved_away disappeared and is not in removed_from_main.txt", problems)

    def test_an_entry_for_a_test_still_on_main_is_reported(self):
        problems = self.problems([*self.full(), removal("test_kept", "b", "any", line=9)])
        self.assertIn("removed_from_main.txt:9: %stest_kept is still on main" % OLD, problems)

    def test_n18_each_mistake_a_returning_port_can_make_is_reported(self):
        """T2-N18: what T2's returning tests could get wrong in the accounting, each reported.

        ``jobs`` plays a module that came back to main, ``TestOld::test_kept``
        a returned test, and ``jobs wait`` a command whose subject is on main.
        """
        cases = (
            (
                "a staying-out test that touches a returned module, with no retarget",
                "test_deleted_and_moved",
                removal("test_deleted_and_moved", "b", "units_run"),
                "uses jobs, which moved",
            ),
            (
                "a returned test still listed",
                "test_kept",
                removal("test_kept", "b", "any", line=9),
                "is still on main",
            ),
            (
                "a moved class duplicated: listed as moved, yet back where it was",
                "test_kept",
                removal(
                    "test_kept", "m", "jobs", "tests/test_old.py::TestElsewhere::test_moved_here", line=9
                ),
                "is still on main",
            ),
            (
                "a command subject that is now on main",
                "test_runs_a_kept_command",
                removal("test_runs_a_kept_command", "a", "jobs wait"),
                "runs no command whose subject is deleted",
            ),
        )
        for name, test, entry, said in cases:
            with self.subTest(case=name):
                replaced = self.full(**{test: entry}) if test != "test_kept" else [*self.full(), entry]
                self.assertIn(said, self.only(self.problems(replaced), test))

    def test_a_class_entry_covers_its_tests_and_the_most_specific_wins(self):
        whole = pa.Removal("tests/test_old.py::TestOld", "b", "any", "tests/test_old.py::TestElsewhere", 1)
        specific = removal("test_runs_a_deleted_command", "a", "doctor")
        self.assertEqual(pa.covering(OLD + "test_runs_a_deleted_command", [whole, specific]), specific)
        self.assertEqual(pa.covering(OLD + "test_moved_away", [whole, specific]), whole)

    def test_a_regression_must_be_on_main(self):
        problems = self.problems(self.full(), regressions=["tests/test_old.py::TestOld::test_gone"])
        self.assertIn(
            "ported_regressions.txt: tests/test_old.py::TestOld::test_gone is not on main", problems
        )

    def test_the_committed_formats_are_refused_when_broken(self):
        for text in (
            "tests/test_a.py::T::t\ta\tdoctor\n",  # three fields
            "tests/test_a.py::T::t\tz\tdoctor\t-\n",  # no such rule
            "test_a.py::T::t\ta\tdoctor\t-\n",  # not under tests/
            "tests/test_a.py::T::t\ta\t\t-\n",  # no subject
            "tests/test_a.py::T::t\ta\tdoctor\t-\ntests/test_a.py::T::t\tb\tany\t-\n",  # twice
        ):
            with self.assertRaises(pa.AccountingError, msg=text):
                pa.read_removed(text)
        with self.assertRaises(pa.AccountingError):
            pa.read_command_subjects("doctor\n")
        with self.assertRaises(pa.AccountingError):
            pa.read_command_subjects("doctor\tdoctor\ndoctor\tdoctor\n")
        with self.assertRaises(pa.AccountingError):
            pa.read_regressions("test_a.py::T::t\t#1\n")

    def test_a_command_is_read_past_the_global_options(self):
        subjects = {("review", "run"): "cli_review", ("review",): "review"}
        self.assertEqual(
            pa.command_of(["--cwd", None, "review", "run", "--json"], subjects), ("review", "run")
        )
        self.assertEqual(pa.command_of(["--json", "review", "x"], subjects), ("review",))
        self.assertIsNone(pa.command_of([None, "review"], subjects))

    def test_the_old_paths_name_the_old_modules(self):
        paths = ["scripts/orchestrator/a.py", "scripts/orchestrator/providers/__init__.py", "README.md"]
        self.assertEqual(pa.modules_from_paths(paths), {"a", "providers"})

    def test_a_command_run_from_a_loop_over_a_literal_is_read(self):
        source = textwrap.dedent(
            """\
            from helpers import run_cli

            COMMANDS = (["config", "show"], ["doctor", "--fast"])


            def test_each():
                for argv in COMMANDS:
                    run_cli(*argv)
                for label, argv in (("x", ["status"]),):
                    run_cli(*argv)
            """
        )
        test_file = pa.TestFile("tests/test_x.py", source, pa.OLD_PACKAGE)
        commands = pa.analyse(test_file, None, "test_each", set()).commands
        self.assertEqual(sorted(set(commands)), [("config", "show"), ("doctor", "--fast"), ("status",)])
        source = textwrap.dedent(
            """\
            class TestOutput:
                COMMANDS = ((["config", "show"], "show.txt"),)

                def test_each(self):
                    for argv, name in self.COMMANDS:
                        run_cli(*argv)
            """
        )
        test_file = pa.TestFile("tests/test_x.py", source, pa.OLD_PACKAGE)
        commands = pa.analyse(test_file, "TestOutput", "test_each", set()).commands
        self.assertEqual(commands, [("config", "show")])

    def test_a_path_join_reads_as_one_path(self):
        source = textwrap.dedent(
            """\
            import os
            ROOT = "x"
            WHERE = os.path.join(ROOT, "agents", "openai.yaml")


            def test_reads():
                open(WHERE)
            """
        )
        test_file = pa.TestFile("tests/test_x.py", source, pa.OLD_PACKAGE)
        body = pa.analyse(test_file, None, "test_reads", set())
        self.assertIn("agents/openai.yaml", body.strings)

    def test_a_script_beside_the_package_is_read_as_its_file(self):
        source = textwrap.dedent(
            """\
            import importlib
            import validate_skill
            from orchestrator import jobs

            smoke = importlib.import_module("smoke_live")


            def test_uses_it():
                validate_skill.check(jobs.read())
                smoke.run()


            def test_does_not():
                jobs.read()
            """
        )
        test_file = pa.TestFile("tests/test_x.py", source, pa.OLD_PACKAGE)
        strings = pa.analyse(test_file, None, "test_uses_it", {"jobs"}).strings
        self.assertLessEqual({"scripts/validate_skill.py", "scripts/smoke_live.py"}, strings)
        self.assertNotIn(
            "scripts/validate_skill.py", pa.analyse(test_file, None, "test_does_not", {"jobs"}).strings
        )
        self.assertNotIn(
            "scripts/orchestrator.py", pa.analyse(test_file, None, "test_uses_it", {"jobs"}).strings
        )

    def test_a_helper_of_a_base_class_from_another_test_file_is_followed(self):
        base = textwrap.dedent(
            """\
            from helpers import run_cli
            from orchestrator import config as config_mod

            def start():
                return run_cli("status")


            class BaseCase:
                def implement(self):
                    return run_cli("run", "implementer")

                def settings(self):
                    return config_mod.load(".")
            """
        )
        user = textwrap.dedent(
            """\
            from test_base import BaseCase, start


            class TestIt(BaseCase):
                def test_gate(self):
                    self.implement()
                    self.settings()
                    start()

                def test_own(self):
                    pass
            """
        )
        parsed, ids = pa.ids_of({"tests/test_base.py": base, "tests/test_it.py": user}, pa.OLD_PACKAGE)
        # The ids are each file's own: a base's methods are not counted twice.
        self.assertEqual(
            sorted(ids), ["tests/test_it.py::TestIt::test_gate", "tests/test_it.py::TestIt::test_own"]
        )
        body = pa.analyse(parsed["tests/test_it.py"], "TestIt", "test_gate", {"config"})
        self.assertEqual(sorted(body.commands), [("run", "implementer"), ("status",)])
        self.assertEqual(body.used, {"config"})

    def test_a_command_handed_through_helpers_that_forward_argv_is_read(self):
        source = textwrap.dedent(
            """\
            from helpers import run_cli


            class TestIt:
                def ok(self, *argv):
                    return run_cli(*argv)[1]

                def payload(self, *argv):
                    return self.ok(*argv, "--json")

                def init(self, project_id):
                    self.ok("project", "init", project_id)

                def other(self, *words):
                    return list(words)

                def test_show(self):
                    self.init("demo")
                    self.payload("project", "show")
                    self.other("not", "a", "command")
            """
        )
        test_file = pa.TestFile("tests/test_x.py", source, pa.OLD_PACKAGE)
        commands = pa.analyse(test_file, "TestIt", "test_show", set()).commands
        self.assertEqual(sorted(commands), [("project", "init", None), ("project", "show")])


#: The fixture's removals with every line holding: test_runs_a_kept_command moved.
CLEAN_REMOVALS = (
    ("test_runs_a_deleted_command", "a", "doctor", "-"),
    ("test_runs_a_kept_command", "m", "jobs", "tests/test_old.py::TestElsewhere::test_moved_here"),
    ("test_refers_to_a_deleted_module", "b", "doctor", "-"),
    ("test_deleted_and_moved", "b", "units_run", "tests/test_old.py::TestElsewhere"),
    ("test_reads_the_skill", "f", "skills/x/SKILL.md", "-"),
    ("test_moved_away", "m", "jobs", "tests/test_old.py::TestElsewhere::test_moved_here"),
)


class TestTheCommandLine(unittest.TestCase):
    """``main()``: 0 when everything is accounted for, 1 for a problem, 2 when it cannot check."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="port-accounting-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.subjects = self.write("subjects.txt", "doctor\tdoctor\njobs wait\tjobs\n")
        self.regressions = self.write("regressions.txt", "")
        self.removed = self.write("removed.txt", self.removals(CLEAN_REMOVALS))
        self.revision_files = mock.Mock(return_value=({"tests/test_old.py": OLD_TESTS}, set(OLD_MODULES)))
        for name, value in (
            ("COMMAND_SUBJECTS", self.subjects),
            ("REMOVED", self.removed),
            ("REGRESSIONS", self.regressions),
            ("revision_files", self.revision_files),
            ("working_files", lambda: {"tests/test_old.py": NEW_TESTS}),
            ("package_modules", lambda: set(NEW_MODULES)),
            ("repository_has", lambda path: False),
        ):
            patcher = mock.patch.object(pa, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name: str, text: str) -> str:
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def removals(self, rows) -> str:
        return "".join("%s%s\t%s\t%s\t%s\n" % (OLD, *row) for row in rows)

    def run_main(self, *argv: str) -> Tuple[int, str, str]:
        written: List[str] = []
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = pa.main(["--against", "v1.6.0", *argv], out=written.append)
        return code, "".join(written), err.getvalue()

    def test_everything_accounted_for_exits_0(self):
        code, out, err = self.run_main()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("every removed test is accounted for", out)
        self.revision_files.assert_called_once_with("v1.6.0")

    def test_a_problem_exits_1_and_says_what(self):
        rows = [row for row in CLEAN_REMOVALS if row[0] != "test_moved_away"]
        self.write("removed.txt", self.removals(rows))
        code, out, err = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("test_moved_away disappeared and is not in removed_from_main.txt", err)
        self.assertNotIn("accounted for", out)

    def test_a_broken_file_or_revision_exits_2(self):
        self.write("subjects.txt", "doctor\n")
        self.assertEqual(self.run_main()[0], 2)
        self.write("subjects.txt", "doctor\tdoctor\n")
        self.revision_files.side_effect = pa.AccountingError("git show: no such revision")
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("no such revision", err)

    def test_the_report_counts_kept_and_removed_tests_per_moved_module(self):
        code, out, _ = self.run_main("--report")
        self.assertEqual(code, 0)
        rows = [line.split() for line in out.splitlines()]
        self.assertEqual(rows[0], ["moved", "module", "kept", "removed"])
        # Kept: test_kept and test_moved_here use jobs; removed: test_deleted_and_moved and test_moved_away.
        self.assertIn(["jobs", "2", "2"], rows)

    def test_render_report_prints_each_module_once_in_order(self):
        report = pa.render_report(pa.Accounting([], {"b": 0, "a": 3}, {"b": 4, "a": 1}))
        rows = [line.split() for line in report.splitlines()[1:]]
        self.assertEqual(rows, [["a", "3", "1"], ["b", "0", "4"]])


if __name__ == "__main__":
    unittest.main()
