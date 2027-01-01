"""Work units: the ``## Units`` block of a plan, its checks and its schedule."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import IsolatedCase, has_git

from orchestra import config as config_mod
from orchestra import config_common, units_run
from orchestra import units as units_mod
from orchestra import workspace as ws


def plan(entries: List[Dict[str, Any]], sections: Optional[List[str]] = None) -> str:
    """A plan with a ``## Units`` block of ``entries`` and a section per unit."""
    lines = ["# Plan", "", "## Goal", "Something.", "", "## Files to Modify", "- `scripts/a.py`"]
    lines += ["", "## Units", "```yaml", "units:"]
    for entry in entries:
        lines.append("  - name: %s" % entry["name"])
        lines.append("    kind: %s" % entry.get("kind", "feature"))
        lines.append("    files: [%s]" % ", ".join(entry["files"]))
        lines.append("    depends_on: [%s]" % ", ".join(entry.get("depends_on", [])))
    lines += ["```", "", "## Implementation Steps"]
    names = sections if sections is not None else [str(entry["name"]) for entry in entries]
    for name in names:
        lines += ["### Unit: %s" % name, "1. Do %s." % name, ""]
    return "\n".join(lines) + "\n"


class UnitsCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()

    def write_plan(self, text: str) -> None:
        ws.write_text(self.workspace.plan_path, text)

    def check(
        self,
        text: str,
        known: Optional[List[str]] = None,
        implementation: Optional[Dict[str, Any]] = None,
    ) -> units_mod.Checked:
        """The plan's units checked with the default ``implementation`` block, or ``implementation``."""
        self.write_plan(text)
        settings = config_common.implementation_settings_of({"implementation": implementation or {}})
        return units_mod.check(text, settings, known)

    def problems(self, text: str, known: Optional[List[str]] = None) -> str:
        """The problems ``check`` finds, one per line; it raises for a plan it cannot read."""
        return "\n".join(self.check(text, known).problems)


class TestParse(UnitsCase):
    def test_units_parse_no_units_section(self):
        text = "# Plan\n\n## Goal\nOne thing.\n\n## Implementation Steps\n1. Do it.\n"
        self.assertEqual(units_mod.parse(text), [])
        self.assertEqual(self.check(text), ([], [], []))

    def test_units_check_reads_the_plan_once(self):
        text = plan([{"name": "a", "files": ["scripts/a.py"]}, {"name": "b", "files": ["scripts/b.py"]}])
        with mock.patch.object(units_mod, "parse", wraps=units_mod.parse) as parsed:
            checked = self.check(text)
        self.assertEqual((len(checked.units), checked.problems), (2, []))
        self.assertEqual(parsed.call_count, 1)

    def test_units_parse_reads_entries(self):
        text = plan(
            [
                {"name": "a", "files": ["scripts/a.py"]},
                {"name": "b", "kind": "docs", "files": ["./docs/*.md"], "depends_on": ["a"]},
            ]
        )
        found = units_mod.parse(text)
        self.assertEqual([unit.name for unit in found], ["a", "b"])
        self.assertEqual(found[1].kind, "docs")
        self.assertEqual(found[1].files, ["docs/*.md"])
        self.assertEqual(found[1].depends_on, ["a"])
        self.assertIn("1. Do b.", units_mod.section(text, "b"))
        self.assertNotIn("Do a", units_mod.section(text, "b"))
        self.assertEqual(units_mod.section(text, "c"), "")

    def test_units_headings_read_as_the_plan_review_reads_them(self):
        text = plan([{"name": "a", "files": ["x"]}, {"name": "b", "files": ["y"]}])
        # Indented with closing hashes, still a heading; under a ~~~ fence, none.
        text = text.replace("### Unit: b\n", "   ### Unit: b ###\n~~~\n## Not a heading\n~~~\n")
        self.assertIn("Do a.", units_mod.section(text, "a"))
        self.assertNotIn("Do b.", units_mod.section(text, "a"))
        found = units_mod.section(text, "b")
        self.assertIn("## Not a heading", found)
        self.assertIn("Do b.", found)

    def test_units_parse_reads_the_block_in_any_fence(self):
        text = plan([{"name": "a", "files": ["x"]}])
        for opening, closing in (("~~~yaml", "~~~"), ("````yaml", "````"), ("``` yaml title", "```")):
            with self.subTest(opening=opening):
                fenced = text.replace("```yaml\n", opening + "\n").replace("```\n\n", closing + "\n\n")
                self.assertEqual([unit.name for unit in units_mod.parse(fenced)], ["a"])
        # A ```yaml inside another fence is not the block.
        nested = text.replace("```yaml\n", "~~~\n```yaml\nunits: []\n```\n~~~\n```yaml\n")
        self.assertEqual([unit.name for unit in units_mod.parse(nested)], ["a"])

    def test_units_parse_refuses_a_bad_entry(self):
        for entry in (
            {"name": "Bad Name", "files": ["x"]},
            {"name": "a", "kind": "chore", "files": ["x"]},
            {"name": "a", "files": []},
        ):
            with self.subTest(entry=entry):
                with self.assertRaises(units_mod.UnitsError):
                    units_mod.parse(plan([entry]))
                with self.assertRaises(units_mod.UnitsError):
                    self.check(plan([entry]))

    def test_units_check_missing_section(self):
        self.assertIn("### Unit: a", self.problems(plan([{"name": "a", "files": ["x"]}], sections=[])))


class TestCheck(UnitsCase):
    def test_units_check_unknown_dependency(self):
        self.assertIn("ghost", self.problems(plan([{"name": "a", "files": ["x"], "depends_on": ["ghost"]}])))

    def test_units_check_cycle(self):
        found = self.problems(
            plan(
                [
                    {"name": "a", "files": ["x"], "depends_on": ["c"]},
                    {"name": "b", "files": ["y"], "depends_on": ["a"]},
                    {"name": "c", "files": ["z"], "depends_on": ["b"]},
                ]
            )
        )
        self.assertIn("cycle", found)
        self.assertIn("a -> c -> b -> a", found)

    def test_units_check_duplicate_name(self):
        found = self.problems(plan([{"name": "a", "files": ["x"]}, {"name": "a", "files": ["y"]}]))
        self.assertIn("duplicate", found)

    def test_units_check_parallel_overlap(self):
        pair = [{"name": "a", "files": ["scripts/a.py"]}, {"name": "b", "files": ["scripts/a.py"]}]
        self.assertIn("a and b may run in parallel", self.problems(plan(pair)))
        chained = [pair[0], dict(pair[1], depends_on=["a"])]
        checked = self.check(plan(chained))
        self.assertEqual(checked.problems, [])
        self.assertEqual(units_mod.schedule(checked.units, 2), [["a"], ["b"]])

    def test_units_check_glob_overlap(self):
        for first, second in (
            ("scripts/*.py", "scripts/a.py"),
            ("scripts/orchestrator/*.py", "scripts/**"),
        ):
            with self.subTest(first=first, second=second):
                found = self.problems(
                    plan([{"name": "a", "files": [first]}, {"name": "b", "files": [second]}])
                )
                self.assertIn("may run in parallel", found)
        self.assertFalse(units_mod.overlaps("scripts/*.py", "tests/test_a.py"))
        self.assertFalse(units_mod.overlaps("scripts/*.py", "tests/*.py"))

    def test_a_directory_overlaps_what_is_under_it(self):
        for first, second in (
            ("tests", "tests/a.py"),
            ("tests/", "tests/a.py"),
            ("scripts/orchestrator", "scripts/orchestrator/units.py"),
            ("tests/", "tests"),
            ("tests", "tests/unit/*.py"),
            ("tests/", "tests/unit/*.py"),
        ):
            with self.subTest(first=first, second=second):
                self.assertTrue(units_mod.overlaps(first, second))
                self.assertTrue(units_mod.overlaps(second, first))
        found = self.problems(
            plan(
                [
                    {"name": "a", "files": ["scripts/orchestrator"]},
                    {"name": "b", "files": ["scripts/orchestrator/units.py"]},
                ]
            )
        )
        self.assertIn("may run in parallel", found)
        for first, second in (
            ("tests/a.py", "tests2/b.py"),
            ("tests", "tests2/b.py"),
            ("tests", "tests2/*.py"),
            ("tests/a.py", "tests/b.py"),
        ):
            with self.subTest(first=first, second=second):
                self.assertFalse(units_mod.overlaps(first, second))
                self.assertFalse(units_mod.overlaps(second, first))

    def test_units_check_integration_must_be_last(self):
        entries = [
            {"name": "a", "files": ["x"]},
            {"name": "b", "files": ["y"]},
            {"name": "glue", "kind": "integration", "files": ["z"], "depends_on": ["a"]},
        ]
        self.assertIn(
            "glue: an integration unit must depend on every other unit", self.problems(plan(entries))
        )
        entries[2]["depends_on"] = ["a", "b"]
        self.assertEqual(self.problems(plan(entries)), "")

    def test_units_check_one_integration_unit(self):
        entries = [
            {"name": "a", "files": ["x"]},
            {"name": "i1", "kind": "integration", "files": ["y"], "depends_on": ["a"]},
            {"name": "i2", "kind": "integration", "files": ["z"], "depends_on": ["a", "i1"]},
        ]
        self.assertIn("more than one integration unit", self.problems(plan(entries)))

    def test_units_check_hub_path_in_parallel_unit(self):
        entries = [
            {"name": "a", "files": ["scripts/a.py", "CHANGELOG.md"]},
            {"name": "b", "files": ["scripts/b.py"]},
        ]
        self.assertIn("a: CHANGELOG.md is a hub file", self.problems(plan(entries)))
        entries[0]["files"] = ["scripts/a.py"]
        entries.append(
            {"name": "glue", "kind": "integration", "files": ["CHANGELOG.md"], "depends_on": ["a", "b"]}
        )
        self.assertEqual(self.problems(plan(entries)), "")
        # One unit alone may list a hub file: nothing runs beside it.
        self.assertEqual(self.problems(plan([{"name": "solo", "files": ["CHANGELOG.md"]}])), "")

    def test_units_check_project_hub_paths(self):
        problems = units_mod.validate(
            units_mod.parse(plan([{"name": "a", "files": ["docs/ja/x.md"]}, {"name": "b", "files": ["y"]}])),
            ["docs/ja/**"],
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("hub file", problems[0])

    def test_units_validate_reads_directories_from_the_known_files(self):
        found = units_mod.parse(
            plan([{"name": "a", "files": ["docs/*.md"]}, {"name": "b", "files": ["docs/guides"]}])
        )
        # By text alone they look apart, as they did before.
        self.assertEqual(units_mod.validate(found, []), [])
        self.assertEqual(
            units_mod.validate(found, [], known_files=["docs/guides/intro.txt", "docs/x.md"]), []
        )
        problems = units_mod.validate(found, [], known_files=["docs/guides/intro.md"])
        self.assertEqual(len(problems), 1)
        self.assertIn("a and b may run in parallel", problems[0])

    def test_units_validate_refuses_a_directory_holding_a_hub_file(self):
        known = ["CHANGELOG.md", "packages/core/CHANGELOG.md", "packages/core/x.py", "y.py"]
        hubs = ["CHANGELOG.md", "**/CHANGELOG.md"]
        for listed, held in ((".", "CHANGELOG.md"), ("packages/core", "packages/core/CHANGELOG.md")):
            with self.subTest(listed=listed):
                found = units_mod.parse(
                    plan([{"name": "a", "files": [listed]}, {"name": "b", "files": ["other/z.py"]}])
                )
                self.assertEqual(units_mod.validate(found, hubs), [])
                problems = units_mod.validate(found, hubs, known_files=known)
                self.assertEqual(len(problems), 1)
                self.assertIn("a: %s holds hub file %s" % (listed, held), problems[0])
        found = units_mod.parse(
            plan([{"name": "a", "files": ["y.py"]}, {"name": "b", "files": ["other/z.py"]}])
        )
        self.assertEqual(units_mod.validate(found, hubs, known_files=known), [])

    @unittest.skipUnless(has_git(), "needs git")
    def test_units_check_lists_the_repository_files(self):
        self.init_git_repo()
        self.write("docs/guides/intro.md", "intro\n")
        self.git("add", "docs/guides/intro.md")
        self.write("pkg/CHANGELOG.md", "untracked\n")
        known = units_mod.known_files(self.project) or []
        self.assertIn("docs/guides/intro.md", known)
        self.assertIn("pkg/CHANGELOG.md", known)
        found = self.problems(
            plan([{"name": "a", "files": ["docs/*.md"]}, {"name": "b", "files": ["docs/guides"]}]), known
        )
        self.assertIn("a and b may run in parallel", found)
        found = self.problems(
            plan([{"name": "a", "files": ["pkg"]}, {"name": "b", "files": ["y.py"]}]), known
        )
        self.assertIn("a: pkg holds hub file pkg/CHANGELOG.md", found)

    def test_units_check_warns_on_unlisted_file(self):
        checked = self.check(plan([{"name": "a", "files": ["scripts/other.py"]}]))
        self.assertEqual(checked.problems, [])
        self.assertIn("a: scripts/other.py is not in Files to Modify", checked.warnings)

    def test_units_check_returns_the_warnings_only_without_problems(self):
        settings = config_mod.Implementation(2, [])
        text = plan([{"name": "a", "files": ["scripts/other.py"]}])
        found, problems, warnings = units_mod.check(text, settings, None)
        self.assertEqual([unit.name for unit in found], ["a"])
        self.assertEqual(problems, [])
        self.assertEqual(warnings, ["a: scripts/other.py is not in Files to Modify"])
        clash = plan(
            [{"name": "a", "files": ["scripts/other.py"]}, {"name": "b", "files": ["scripts/other.py"]}]
        )
        checked = units_mod.check(clash, settings, None)
        self.assertNotEqual(checked.problems, [])
        self.assertEqual(checked.warnings, [])
        with self.assertRaises(units_mod.UnitsError):
            units_mod.check("## Units\n\nno block\n", settings, None)


class TestSchedule(UnitsCase):
    def test_units_schedule_waves(self):
        found = units_mod.parse(
            plan(
                [
                    {"name": "a", "files": ["x"]},
                    {"name": "b", "files": ["y"]},
                    {"name": "c", "files": ["z"]},
                    {"name": "d", "files": ["w"], "depends_on": ["a"]},
                    {"name": "e", "kind": "integration", "files": ["v"], "depends_on": ["b", "c", "d"]},
                ]
            )
        )
        self.assertEqual(units_mod.schedule(found, 2), [["a", "b"], ["c", "d"], ["e"]])
        self.assertEqual(units_mod.schedule(found, 1), [["a"], ["b"], ["c"], ["d"], ["e"]])
        self.assertEqual(units_mod.schedule(found, 8), [["a", "b", "c"], ["d"], ["e"]])

    def test_units_check_prints_the_waves_by_max_parallel(self):
        block = {"max_parallel": 1}
        checked = self.check(
            plan([{"name": "a", "files": ["x"]}, {"name": "b", "files": ["y"]}]), None, block
        )
        settings = config_common.implementation_settings_of({"implementation": block})
        self.assertEqual(units_mod.schedule(checked.units, settings.max_parallel), [["a"], ["b"]])


class TestInPlace(UnitsCase):
    def units(self):
        return units_mod.parse(
            plan(
                [
                    {"name": "a", "files": ["x"]},
                    {"name": "b", "files": ["y"], "depends_on": ["a"]},
                    {"name": "c", "files": ["z"]},
                ]
            )
        )

    def test_units_in_place_only_when_nothing_could_run_beside(self):
        found = self.units()
        state: Dict[str, Any] = {"units": {}}
        # c does not depend on a, so a could run beside it.
        self.assertFalse(units_mod.runs_in_place(found, state, "a"))
        state = {"units": {"c": {"status": "merged"}}}
        self.assertTrue(units_mod.runs_in_place(found, state, "a"))
        state = {"units": {"c": {"status": "running"}}}
        self.assertFalse(units_mod.runs_in_place(found, state, "a"))
        state = {"units": {"a": {"status": "merged"}, "c": {"status": "merged"}}}
        self.assertTrue(units_mod.runs_in_place(found, state, "b"))

    # What the implementer's unit end event recorded as ``in_place`` (#428),
    # from test_cli_run_units_judge.py, which left with 1.x (#461).

    def test_the_first_of_two_independent_units_runs_in_a_worktree(self):
        pair = units_mod.parse(plan([{"name": "a", "files": ["a.py"]}, {"name": "b", "files": ["b.py"]}]))
        self.assertFalse(units_mod.runs_in_place(pair, {"units": {}}, "a"))

    def test_the_first_of_a_chain_runs_in_place(self):
        chain = units_mod.parse(
            plan([{"name": "a", "files": ["a.py"]}, {"name": "b", "files": ["b.py"], "depends_on": ["a"]}])
        )
        self.assertTrue(units_mod.runs_in_place(chain, {"units": {}}, "a"))


class TestStatus(UnitsCase):
    def test_units_status_reports_ready_and_records(self):
        text = plan([{"name": "a", "files": ["x"]}, {"name": "b", "files": ["y"], "depends_on": ["a"]}])
        self.write_plan(text)
        with units_mod.locked(self.workspace):
            state = units_mod.load_state(self.workspace)
            state["plan_sha256"] = units_mod.pass_key(self.workspace, "implementer")
            state["units"]["a"] = {"status": "failed", "job": "job-1"}
            units_mod.save_state(self.workspace, state)
        entries = self.entries()
        found = units_mod.parse(text)
        self.assertEqual([units_mod.status_of(entries, unit.name) for unit in found], ["failed", "pending"])
        self.assertEqual(units_mod.ready(found, entries), [])

    def test_units_status_ignores_records_of_another_plan(self):
        text = plan([{"name": "a", "files": ["x"]}])
        self.write_plan(text)
        ws.write_json(self.workspace.units_path, {"plan_sha256": "old", "units": {"a": {"status": "merged"}}})
        self.assertEqual(self.entries(), {})
        self.assertEqual(units_mod.ready(units_mod.parse(text), self.entries()), ["a"])

    def entries(self) -> Dict[str, Dict[str, Any]]:
        """The records of the plan as it is now, as a status reads them."""
        return units_mod.records(
            units_mod.load_state(self.workspace), units_mod.pass_key(self.workspace, "implementer")
        )


class TestPassKey(UnitsCase):
    def test_units_pass_key(self):
        self.assertEqual(units_mod.pass_key(self.workspace, "architect"), "")
        self.write_plan("# Plan\n")
        key = units_mod.pass_key(self.workspace, "implementer")
        self.assertEqual(len(key), 64)
        state = self.workspace.read_state()
        state["design_approval"] = {"sha256": key}
        self.workspace.write_state(state)
        self.assertEqual(units_mod.pass_key(self.workspace, "architect"), key)


class TestClean(UnitsCase):
    def test_units_clean_names_an_unknown_unit_by_its_own_error(self):
        """Not ``KeyError``: one raised by a bug in the loop is not taken for a unit with no record."""
        with self.assertRaises(units_run.NoSuchUnit) as raised:
            units_run.clean(self.workspace, "ghost")
        self.assertNotIsInstance(raised.exception, KeyError)
        self.assertEqual(str(raised.exception), "no unit named ghost has a record")


class TestScope(unittest.TestCase):
    def test_safe_path_rejects_absolute_drive_parent_home(self):
        for bad in (
            "",
            "  ",
            "/etc/passwd",
            "\\x",
            "C:\\x",
            "c:/x",
            "../x",
            "a/../b",
            "a\\..\\b",
            "~/x",
            "a/~b",
        ):
            with self.subTest(path=bad):
                self.assertFalse(units_mod.safe_path(bad))
        for good in ("a.py", "./a.py", "scripts/a.py", "src/**", "a\\b.py"):
            with self.subTest(path=good):
                self.assertTrue(units_mod.safe_path(good))

    def test_a_name_with_a_trailing_newline_is_refused(self):
        text = plan([{"name": "a", "files": ["x.py"]}]).replace("name: a", 'name: "a\\n"')
        with self.assertRaises(units_mod.UnitsError):
            units_mod.parse(text)


if __name__ == "__main__":
    unittest.main()
