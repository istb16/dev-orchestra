"""Work units: the ``## Units`` block of a plan, its checks and its schedule."""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, ClassVar, Dict, List, Optional
from unittest import mock

from helpers import IsolatedCase, has_git, run_cli

from orchestrator import config as config_mod
from orchestrator import units as units_mod
from orchestrator import units_run
from orchestrator import workspace as ws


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

    def check(self, text: str):
        self.write_plan(text)
        return run_cli("units", "check")


class TestParse(UnitsCase):
    def test_units_parse_no_units_section(self):
        text = "# Plan\n\n## Goal\nOne thing.\n\n## Implementation Steps\n1. Do it.\n"
        self.assertEqual(units_mod.parse(text), [])
        code, out, err = self.check(text)
        self.assertEqual(code, 0, err)
        self.assertIn("single run", out)

    def test_units_check_reads_the_plan_once(self):
        text = plan([{"name": "a", "files": ["scripts/a.py"]}, {"name": "b", "files": ["scripts/b.py"]}])
        with mock.patch.object(units_mod, "parse", wraps=units_mod.parse) as parsed:
            code, out, err = self.check(text)
        self.assertEqual(code, 0, err)
        self.assertIn("2 units in", out)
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
                code, _, err = self.check(plan([entry]))
                self.assertEqual(code, 2, err)

    def test_units_check_missing_section(self):
        code, _, err = self.check(plan([{"name": "a", "files": ["x"]}], sections=[]))
        self.assertEqual(code, 2)
        self.assertIn("### Unit: a", err)


class TestCheck(UnitsCase):
    def test_units_check_unknown_dependency(self):
        code, _, err = self.check(plan([{"name": "a", "files": ["x"], "depends_on": ["ghost"]}]))
        self.assertEqual(code, 2)
        self.assertIn("ghost", err)

    def test_units_check_cycle(self):
        code, _, err = self.check(
            plan(
                [
                    {"name": "a", "files": ["x"], "depends_on": ["c"]},
                    {"name": "b", "files": ["y"], "depends_on": ["a"]},
                    {"name": "c", "files": ["z"], "depends_on": ["b"]},
                ]
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("cycle", err)
        self.assertIn("a -> c -> b -> a", err)

    def test_units_check_duplicate_name(self):
        code, _, err = self.check(plan([{"name": "a", "files": ["x"]}, {"name": "a", "files": ["y"]}]))
        self.assertEqual(code, 2)
        self.assertIn("duplicate", err)

    def test_units_check_parallel_overlap(self):
        pair = [{"name": "a", "files": ["scripts/a.py"]}, {"name": "b", "files": ["scripts/a.py"]}]
        code, _, err = self.check(plan(pair))
        self.assertEqual(code, 2)
        self.assertIn("a and b may run in parallel", err)
        chained = [pair[0], dict(pair[1], depends_on=["a"])]
        code, out, err = self.check(plan(chained))
        self.assertEqual(code, 0, err)
        self.assertIn("wave 2: b", out)

    def test_units_check_glob_overlap(self):
        for first, second in (
            ("scripts/*.py", "scripts/a.py"),
            ("scripts/orchestrator/*.py", "scripts/**"),
        ):
            with self.subTest(first=first, second=second):
                code, _, err = self.check(
                    plan([{"name": "a", "files": [first]}, {"name": "b", "files": [second]}])
                )
                self.assertEqual(code, 2)
                self.assertIn("may run in parallel", err)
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
        code, _, err = self.check(
            plan(
                [
                    {"name": "a", "files": ["scripts/orchestrator"]},
                    {"name": "b", "files": ["scripts/orchestrator/units.py"]},
                ]
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("may run in parallel", err)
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
        code, _, err = self.check(plan(entries))
        self.assertEqual(code, 2)
        self.assertIn("glue: an integration unit must depend on every other unit", err)
        entries[2]["depends_on"] = ["a", "b"]
        code, _, err = self.check(plan(entries))
        self.assertEqual(code, 0, err)

    def test_units_check_one_integration_unit(self):
        entries = [
            {"name": "a", "files": ["x"]},
            {"name": "i1", "kind": "integration", "files": ["y"], "depends_on": ["a"]},
            {"name": "i2", "kind": "integration", "files": ["z"], "depends_on": ["a", "i1"]},
        ]
        code, _, err = self.check(plan(entries))
        self.assertEqual(code, 2)
        self.assertIn("more than one integration unit", err)

    def test_units_check_hub_path_in_parallel_unit(self):
        entries = [
            {"name": "a", "files": ["scripts/a.py", "CHANGELOG.md"]},
            {"name": "b", "files": ["scripts/b.py"]},
        ]
        code, _, err = self.check(plan(entries))
        self.assertEqual(code, 2)
        self.assertIn("a: CHANGELOG.md is a hub file", err)
        entries[0]["files"] = ["scripts/a.py"]
        entries.append(
            {"name": "glue", "kind": "integration", "files": ["CHANGELOG.md"], "depends_on": ["a", "b"]}
        )
        code, _, err = self.check(plan(entries))
        self.assertEqual(code, 0, err)
        # One unit alone may list a hub file: nothing runs beside it.
        code, _, err = self.check(plan([{"name": "solo", "files": ["CHANGELOG.md"]}]))
        self.assertEqual(code, 0, err)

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
        code, _, err = self.check(
            plan([{"name": "a", "files": ["docs/*.md"]}, {"name": "b", "files": ["docs/guides"]}])
        )
        self.assertEqual(code, 2)
        self.assertIn("a and b may run in parallel", err)
        code, _, err = self.check(plan([{"name": "a", "files": ["pkg"]}, {"name": "b", "files": ["y.py"]}]))
        self.assertEqual(code, 2)
        self.assertIn("a: pkg holds hub file pkg/CHANGELOG.md", err)
        known = units_mod.known_files(self.project) or []
        self.assertIn("docs/guides/intro.md", known)
        self.assertIn("pkg/CHANGELOG.md", known)

    def test_units_check_warns_on_unlisted_file(self):
        code, _, err = self.check(plan([{"name": "a", "files": ["scripts/other.py"]}]))
        self.assertEqual(code, 0, err)
        self.assertIn("warning: a: scripts/other.py is not in Files to Modify", err)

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
        self.write(".dev-orchestra.yaml", "version: 1\nimplementation:\n  max_parallel: 1\n")
        code, out, err = self.check(plan([{"name": "a", "files": ["x"]}, {"name": "b", "files": ["y"]}]))
        self.assertEqual(code, 0, err)
        self.assertIn("wave 1: a", out)
        self.assertIn("wave 2: b", out)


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


class TestStatus(UnitsCase):
    def test_units_status_reports_ready_and_records(self):
        text = plan([{"name": "a", "files": ["x"]}, {"name": "b", "files": ["y"], "depends_on": ["a"]}])
        self.write_plan(text)
        with units_mod.locked(self.workspace):
            state = units_mod.load_state(self.workspace)
            state["plan_sha256"] = units_mod.pass_key(self.workspace, "implementer")
            state["units"]["a"] = {"status": "failed", "job": "job-1"}
            units_mod.save_state(self.workspace, state)
        code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual([row["status"] for row in data["units"]], ["failed", "pending"])
        self.assertEqual(data["ready"], [])
        self.assertTrue(data["failed"])
        code, out, _ = run_cli("units", "status")
        self.assertIn("The implement stage failed", out)

    def test_units_status_ignores_records_of_another_plan(self):
        self.write_plan(plan([{"name": "a", "files": ["x"]}]))
        ws.write_json(self.workspace.units_path, {"plan_sha256": "old", "units": {"a": {"status": "merged"}}})
        code, out, err = run_cli("units", "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["ready"], ["a"])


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


class TestJoin(UnitsCase):
    def architect_used(self) -> int:
        return json.loads(run_cli("budget", "show", "--json")[1])["budgets"]["architect"]["used"]

    def test_units_join_moves_headings_down_as_the_plan_review_reads_them(self):
        part = plan([{"name": "parser", "files": ["scripts/a.py"]}])
        part += "\n   ## Notes ##\nText.\n~~~\n## x\n~~~\n"
        joined = units_mod.join([("parser", part)])
        # "# Plan" goes to level 4, so every heading moves down three.
        self.assertIn("\n   ##### Notes ##\n", joined)
        self.assertIn("\n~~~\n## x\n~~~\n", joined)
        self.assertIn("Text.", units_mod.section(joined, "parser"))

    def test_units_join_builds_plan(self):
        run_cli("config", "setup", "--defaults")
        run_cli("config", "set", "architect.provider", "mock")
        run_cli("config", "set", "budgets.architect", "5")
        # One design pass: the units' architects take one attempt between them, a rerun another.
        for name in ("parser", "docs", "parser"):
            code, _, err = run_cli("run", "architect", "--unit", name, "--prompt", "go")
            self.assertEqual(code, 0, err)
        self.assertEqual(self.architect_used(), 2)

        parts = [
            "parser=" + self.write("parts/parser.md", plan([{"name": "parser", "files": ["scripts/a.py"]}])),
            "docs="
            + self.write("parts/docs.md", plan([{"name": "docs", "kind": "docs", "files": ["docs/a.md"]}])),
        ]
        code, out, err = run_cli(
            "units", "join", "--part", parts[0], "--part", parts[1], "--output", self.workspace.plan_path
        )
        self.assertEqual(code, 0, err)
        self.assertIn("joined 2 unit plans", out)
        joined = ws.read_text(self.workspace.plan_path)
        self.assertEqual([unit.name for unit in units_mod.parse(joined)], ["parser", "docs"])
        self.assertIn("Do parser.", units_mod.section(joined, "parser"))
        self.assertIn("Do docs.", units_mod.section(joined, "docs"))
        self.assertNotIn("Do docs.", units_mod.section(joined, "parser"))
        code, out, err = run_cli("units", "check")
        self.assertEqual(code, 0, err)
        self.assertIn("2 units in 1 waves", out)

        # An approval is a new design pass: its first piece spends an attempt.
        code, _, err = run_cli("design", "approve")
        self.assertEqual(code, 0, err)
        code, _, err = run_cli("run", "architect", "--unit", "parser", "--prompt", "go")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.architect_used(), 3)

        # Parts whose units cannot run side by side are refused, and nothing is written.
        clash = "clash=" + self.write("parts/clash.md", plan([{"name": "clash", "files": ["scripts/a.py"]}]))
        output = os.path.join(self.project, "clash-plan.md")
        code, _, err = run_cli("units", "join", "--part", parts[0], "--part", clash, "--output", output)
        self.assertEqual(code, 2)
        self.assertIn("may run in parallel", err)
        self.assertFalse(os.path.exists(output))

    def test_units_join_gathers_each_part_s_goal_and_files(self):
        parser = plan([{"name": "parser", "files": ["scripts/a.py"]}])
        parser = parser.replace("Something.", "Parse it.\n\n### Unit: docs\nNot the docs section.")
        docs = plan([{"name": "docs", "kind": "docs", "files": ["docs/a.md"]}])
        docs = docs.replace("Something.", "Document it.").replace("`scripts/a.py`", "`docs/a.md`")
        joined = units_mod.join([("parser", parser), ("docs", docs)])
        goal = units_mod.goal(joined)
        self.assertLess(goal.index("### parser"), goal.index("Parse it."))
        self.assertLess(goal.index("Parse it."), goal.index("### docs"))
        self.assertLess(goal.index("### docs"), goal.index("Document it."))
        found = units_mod.parse(joined)
        self.assertEqual(units_mod.warnings(found, joined), [])
        self.assertEqual(units_mod.validate(found, [], joined), [])
        # A part's own headings, moved down, are never taken for a unit's section.
        self.assertIn("Do docs.", units_mod.section(joined, "docs"))
        self.assertNotIn("Not the docs section.", units_mod.section(joined, "docs"))

    def test_units_join_prints_the_warnings_units_check_gives(self):
        part = self.write("parts/parser.md", plan([{"name": "parser", "files": ["scripts/other.py"]}]))
        output = os.path.join(self.project, "joined.md")
        code, out, err = run_cli("units", "join", "--part", "parser=" + part, "--output", output)
        self.assertEqual(code, 0, err)
        self.assertIn("joined 1 unit plans", out)
        self.assertIn("warning: parser: scripts/other.py is not in Files to Modify", err)
        self.write_plan(ws.read_text(output))
        code, _, checked = run_cli("units", "check")
        self.assertEqual(code, 0, checked)
        self.assertEqual(
            [line for line in err.splitlines() if line.startswith("warning: ")],
            [line for line in checked.splitlines() if line.startswith("warning: ")],
        )

    def test_units_join_refusals_write_nothing(self):
        parser = self.write("parts/parser.md", plan([{"name": "parser", "files": ["scripts/a.py"]}]))
        two = self.write(
            "parts/two.md", plan([{"name": "a", "files": ["a.py"]}, {"name": "b", "files": ["b.py"]}])
        )
        empty = self.write("parts/empty.md", "\n")
        output = os.path.join(self.project, "joined.md")
        for parts, said in (
            (["parser"], "expected NAME=PATH"),
            (["=" + parser], "expected NAME=PATH"),
            (["parser="], "expected NAME=PATH"),
            (["parser=" + empty], "no plan at"),
            (["parser=" + os.path.join(self.project, "parts", "missing.md")], "no plan at"),
            (["docs=" + parser], "must hold the one unit docs, not parser"),
            (["a=" + two], "must hold the one unit a, not a, b"),
            (["parser=" + parser, "parser=" + parser], "duplicate unit name"),
        ):
            with self.subTest(parts=parts):
                argv = [arg for part in parts for arg in ("--part", part)]
                code, _, err = run_cli("units", "join", *argv, "--output", output)
                self.assertEqual(code, 2)
                self.assertIn(said, err)
                self.assertFalse(os.path.exists(output))

    def test_units_clean_unknown_unit_exit_2(self):
        code, _, err = run_cli("units", "clean", "ghost")
        self.assertEqual(code, 2)
        self.assertIn("no unit named ghost has a record", err)

    def test_units_clean_names_an_unknown_unit_by_its_own_error(self):
        """Not ``KeyError``: one raised by a bug in the loop is not taken for a unit with no record."""
        with self.assertRaises(units_run.NoSuchUnit) as raised:
            units_run.clean(self.workspace, "ghost")
        self.assertNotIsInstance(raised.exception, KeyError)
        self.assertEqual(str(raised.exception), "no unit named ghost has a record")


NORYTHIA = """# Plan

## Goal
Something.

## Files to Modify
- `a.py`, `b.py`

## Units
Two parts, described below.

### Unit: first
Do the first part.

### Unit: second
Do the second part.

## Implementation Steps
1. One.
2. Two.
"""

U = units_mod.Unit


class TestRewrite(unittest.TestCase):
    def two(self):
        return [U("first", "feature", ["a.py"], []), U("second", "feature", ["b.py"], ["first"])]

    def test_units_span_and_none(self):
        text = plan([{"name": "a", "files": ["x.py"]}])
        span = units_mod.units_span(text)
        assert span is not None and span.yaml_start is not None and span.yaml_end is not None
        lines = text.splitlines()
        self.assertEqual(lines[span.start], "## Units")
        self.assertEqual(lines[span.yaml_start], "```yaml")
        self.assertEqual(lines[span.yaml_end - 1], "```")
        self.assertEqual(lines[span.end], "## Implementation Steps")
        self.assertIsNone(units_mod.units_span("# Plan\n\n## Goal\nx\n"))
        bare = units_mod.units_span(NORYTHIA)
        assert bare is not None
        self.assertIsNone(bare.yaml_start)

    def test_with_units_keeps_prose(self):
        text = plan([{"name": "a", "files": ["scripts/a.py"]}]).replace(
            "```\n\n## Impl", "```\n\nSome prose.\n\n## Impl"
        )
        new = units_mod.with_units(text, self.two(), {})
        self.assertIn("Some prose.", new)
        self.assertEqual([u.name for u in units_mod.parse(new)], ["first", "second"])
        self.assertTrue(units_mod.only_units_changed(text, new))

    def test_with_units_norythia_shape(self):
        new = units_mod.with_units(NORYTHIA, self.two(), {})
        lines = new.splitlines()
        self.assertEqual(lines[lines.index("## Units") + 1], "```yaml")
        old_prose = "".join((units_mod.units_text(NORYTHIA) or "").splitlines(keepends=True)[1:])
        self.assertIn("```\n\n" + old_prose, new)
        self.assertTrue(units_mod.same_split(units_mod.parse(new), self.two()))
        self.assertTrue(units_mod.only_units_changed(NORYTHIA, new))
        self.assertEqual(units_mod.section(new, "first"), units_mod.section(NORYTHIA, "first"))

    def test_with_units_new_section_before_steps_and_at_end(self):
        base = "# Plan\n\n## Goal\nx\n\n## Implementation Steps\n1. One.\n"
        new = units_mod.with_units(base, self.two(), {"first": "1", "second": "2"})
        self.assertLess(new.index("## Units"), new.index("## Implementation Steps"))
        self.assertTrue(units_mod.only_units_changed(base, new))
        tail = "# Plan\n\n## Goal\nx"
        new = units_mod.with_units(tail, self.two(), {"first": "1", "second": "2"})
        self.assertTrue(units_mod.only_units_changed(tail, new))
        self.assertEqual(len(units_mod.parse(new)), 2)

    def test_new_unit_section_generated_and_parses(self):
        base = "# Plan\n\n## Goal\nx\n\n## Implementation Steps\n1. One.\n2. Two.\n"
        units = [U("a", "feature", ["a.py", "b.py"], [])]
        new = units_mod.with_units(base, units, {"a": "1-2"})
        self.assertEqual(units_mod.parse(new), units)
        self.assertEqual(
            units_mod.section(new, "a"), "### Unit: a\nImplementation Steps 1-2; files: a.py, b.py\n"
        )
        span = units_mod.units_text(new)
        assert span is not None
        self.assertIn("Implementation Steps 1-2; files: a.py, b.py", span)
        self.assertEqual(units_mod.section_names(new, outside_units=True), [])
        self.assertEqual(units_mod.section_names(new, outside_units=False), ["a"])

    def test_generated_section_appended_to_norythia_span(self):
        units = [*self.two(), U("third", "docs", ["c.md"], ["second"])]
        new = units_mod.with_units(NORYTHIA, units, {"third": "2"})
        self.assertEqual(units_mod.parse(new), units)
        self.assertTrue(units_mod.only_units_changed(NORYTHIA, new))
        self.assertEqual(units_mod.section(new, "first"), units_mod.section(NORYTHIA, "first"))
        self.assertIn("Implementation Steps 2; files: c.md", units_mod.section(new, "third"))

    def test_a_generated_section_follows_its_unit_and_a_written_one_stays(self):
        base = "# Plan\n\n## Implementation Steps\n1. One.\n2. Two.\n"
        first = units_mod.with_units(
            base, [U("a", "feature", ["a.py"], []), U("b", "feature", ["b.py"], [])], {"a": "1", "b": "2"}
        )
        written = "### Unit: b\nMind b.py; files: b.py\n"
        first = first.replace(units_mod.section(first, "b"), written)
        first = first.replace("files: a.py\n", "files: a.py\nA note added by hand.\n")
        moved = [U("a", "feature", ["a.py", "c.py"], []), U("b", "feature", ["d.py"], [])]
        edited = first.replace("files: a.py\n", "files: a.py. Keep its API.\n")
        self.assertEqual(
            units_mod.section(units_mod.with_units(edited, moved, {}), "a"), units_mod.section(edited, "a")
        )
        for text in (first, first.replace("\n", "\r\n")):
            with self.subTest(crlf="\r\n" in text):
                new = units_mod.with_units(text, moved, {})
                self.assertEqual(
                    units_mod.section(new, "a"),
                    "### Unit: a\nImplementation Steps 1; files: a.py, c.py\nA note added by hand.\n",
                )
                self.assertEqual(units_mod.section(new, "b"), written)
                self.assertTrue(units_mod.only_units_changed(text, new))
                self.assertEqual("files: a.py, c.py\r\n" in new, "\r\n" in text)

    def test_without_units_renames_and_keeps_prose(self):
        text = plan([{"name": "a", "files": ["x.py"]}])
        new = units_mod.without_units(text)
        self.assertIn("## Parts (one run)", new)
        self.assertNotIn("```yaml", new)
        self.assertEqual(units_mod.parse(new), [])
        self.assertIn("### Unit: a", new)
        self.assertTrue(units_mod.only_units_changed(text, new))
        self.assertEqual(units_mod.without_units("# Plan\n"), "# Plan\n")
        renamed = units_mod.without_units(NORYTHIA)
        self.assertEqual(units_mod.parse(renamed), [])
        self.assertTrue(units_mod.only_units_changed(NORYTHIA, renamed))

    def test_restore_span_verbatim(self):
        old = plan([{"name": "a", "files": ["x.py"]}])
        span = units_mod.units_text(old)
        assert span is not None
        revised = plan([{"name": "b", "files": ["y.py"]}])
        restored = units_mod.restore_span(revised, span)
        self.assertEqual(units_mod.units_text(restored), span)
        self.assertTrue(units_mod.only_units_changed(revised, restored))
        bare = "# Plan\n\n## Goal\nx\n\n## Implementation Steps\n1. One.\n"
        restored = units_mod.restore_span(bare, span)
        self.assertEqual(units_mod.units_text(restored), span)
        self.assertLess(restored.index("## Units"), restored.index("## Implementation Steps"))
        self.assertTrue(units_mod.only_units_changed(bare, restored))
        at_end = units_mod.restore_span("# Plan\n\n## Goal\nx\n", span)
        self.assertEqual(units_mod.units_text(at_end), span)

    def test_same_split_ignores_order(self):
        units = self.two()
        self.assertTrue(units_mod.same_split(units, list(reversed(units))))
        self.assertTrue(units_mod.same_split(units, [U("first", "feature", ["./a.py"], []), units[1]]))

    def test_same_split_differs_on_depends_on(self):
        units = self.two()
        other = [units[0], U("second", "feature", ["b.py"], [])]
        self.assertFalse(units_mod.same_split(units, other))
        self.assertFalse(units_mod.same_split(units, units[:1]))
        self.assertFalse(units_mod.same_split(units, [units[0], U("second", "fix", ["b.py"], ["first"])]))


class TestScope(unittest.TestCase):
    TEXT = (
        "# Plan\n\n## Files to Modify\n"
        "- `scripts/orchestrator/config_common.py`, `config.py`\n- `src/`, `lib/**`\n"
    )
    KNOWN = ("scripts/orchestrator/config_common.py", "scripts/orchestrator/config.py", "src/new.py")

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

    def test_in_scope_files_to_modify_or_architect_units(self):
        mine = [U("a", "feature", ["tests/*.py", "extra.py"], [])]
        self.assertTrue(units_mod.in_scope("scripts/orchestrator/config_common.py", self.TEXT, [], None))
        self.assertTrue(units_mod.in_scope("extra.py", self.TEXT, mine, None))
        self.assertTrue(units_mod.in_scope("tests/*.py", self.TEXT, mine, None))
        self.assertFalse(units_mod.in_scope(".github/workflows/ci.yml", self.TEXT, mine, self.KNOWN))
        self.assertFalse(units_mod.in_scope("/extra.py", self.TEXT, mine, None))

    def test_in_scope_abbreviated_list(self):
        path = "scripts/orchestrator/config.py"
        self.assertTrue(units_mod.in_scope(path, self.TEXT, [], self.KNOWN))
        self.assertFalse(units_mod.in_scope(path, self.TEXT, [], None))
        self.assertFalse(units_mod.in_scope(path, self.TEXT, [], ["other.py"]))
        self.assertFalse(units_mod.in_scope("scripts/orchestrator/other.py", self.TEXT, [], self.KNOWN))

    def test_in_scope_short_entry_only_when_one_file_has_the_name(self):
        path = "scripts/orchestrator/config.py"
        for other in ("secrets/config.py", ".github/config.py", "config.py"):
            with self.subTest(other=other):
                known = (*self.KNOWN, other)
                self.assertFalse(units_mod.in_scope(path, self.TEXT, [], known))
                # The listed entry itself is authorised as it is written, and only it.
                self.assertEqual(units_mod.in_scope(other, self.TEXT, [], known), other == "config.py")
        # A full entry is still authorised, however many files share its name.
        known = (*self.KNOWN, "secrets/config.py")
        self.assertTrue(units_mod.in_scope("scripts/orchestrator/config_common.py", self.TEXT, [], known))

    def test_in_scope_glob_or_directory_authorises_nothing(self):
        for path in ("src/new.py", "lib/x.py", "src/", "src/**"):
            with self.subTest(path=path):
                self.assertFalse(units_mod.in_scope(path, self.TEXT, [], self.KNOWN))

    def test_clean_string_rejects_newline_backtick_heading(self):
        bad_values = (
            "a\nb",
            "a\rb",
            "a`b",
            "## Steps",
            "  # x",
            "x" * 201,
            5,
            None,
            "u-a\n",
            "1\r\n",
            "a\tb",
            "a\x00b",
            "a\x1bb",
            "a\x85b",
            "a" + chr(0x2028) + "b",
        )
        for bad in bad_values:
            with self.subTest(value=bad):
                self.assertFalse(units_mod.clean_string(bad))
        for good in ("scripts/a.py", "1-3, 5", "x" * 200, "a # b"):
            with self.subTest(value=good):
                self.assertTrue(units_mod.clean_string(good))

    def test_valid_name_refuses_a_trailing_newline(self):
        self.assertTrue(units_mod.valid_name("u-a"))
        for bad in ("u-a\n", "u-a\r\n", "\nu-a", "U-a", "-a", ""):
            with self.subTest(name=bad):
                self.assertFalse(units_mod.valid_name(bad))
        text = plan([{"name": "a", "files": ["x.py"]}]).replace("name: a", 'name: "a\\n"')
        with self.assertRaises(units_mod.UnitsError):
            units_mod.parse(text)

    def test_generated_steps(self):
        self.assertEqual(
            units_mod.generated_steps("### Unit: a\nImplementation Steps 1-2, 4; files: a.py\n"), "1-2, 4"
        )
        for text in (
            "### Unit: a\nDo it.\n",
            "### Unit: a\n",
            "",
            "### Unit: a\n\nImplementation Steps 1; files: a\n",
        ):
            with self.subTest(text=text):
                self.assertIsNone(units_mod.generated_steps(text))

    def test_parse_steps_and_plan_step_numbers(self):
        self.assertEqual(units_mod.parse_steps("1-3, 5"), [1, 2, 3, 5])
        self.assertEqual(units_mod.parse_steps("2,2, 1"), [2, 1])
        for bad in ("", "a", "3-1", "1;2", "1-", "1-99999", "1,,2"):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    units_mod.parse_steps(bad)
        text = (
            "# Plan\n\n## Implementation Steps\n1. One.\n   2. nested\n```\n7. in a fence\n```\n"
            "2. Two.\n10. Ten.\n\n### Unit: a\n3. Three.\n\n## Risks\n4. Four.\n"
        )
        self.assertEqual(units_mod.plan_step_numbers(text), {1, 2, 10})
        self.assertEqual(units_mod.plan_step_numbers("# Plan\n"), set())
        grouped = "# Plan\n\n## Implementation Steps\n### Unit: a\n1. One.\n"
        self.assertEqual(units_mod.plan_step_numbers(grouped), set())

    def test_only_units_changed_detects_outside_edit(self):
        # replace
        text = plan([{"name": "a", "files": ["x.py"]}])
        good = units_mod.with_units(text, [U("a", "feature", ["y.py"], [])], {})
        self.assertTrue(units_mod.only_units_changed(text, good))
        self.assertFalse(units_mod.only_units_changed(text, good.replace("Something.", "Other.")))
        self.assertFalse(units_mod.only_units_changed(text, good.replace("1. Do a.", "1. Do b.")))
        self.assertFalse(units_mod.only_units_changed(text, text.replace("```yaml", "```text")))
        # insertion into a yaml-less span
        added = units_mod.with_units(NORYTHIA, [U("first", "feature", ["a.py"], [])], {})
        self.assertFalse(units_mod.only_units_changed(NORYTHIA, added.replace("Something.", "Other.")))
        self.assertFalse(units_mod.only_units_changed(NORYTHIA, added.replace("1. One.", "1. Uno.")))
        # new section
        base = "# Plan\n\n## Goal\nx\n\n## Implementation Steps\n1. One.\n"
        made = units_mod.with_units(base, [U("a", "feature", ["a.py"], [])], {"a": "1"})
        self.assertTrue(units_mod.only_units_changed(base, made))
        self.assertFalse(units_mod.only_units_changed(base, made.replace("1. One.", "1. Uno.")))
        self.assertFalse(units_mod.only_units_changed(base, base + "extra\n"))
        # single
        single = units_mod.without_units(text)
        self.assertTrue(units_mod.only_units_changed(text, single))
        self.assertFalse(units_mod.only_units_changed(text, single.replace("Something.", "Other.")))
        self.assertFalse(units_mod.only_units_changed(text, single.replace("Parts (one run)", "Parts")))
        self.assertFalse(units_mod.only_units_changed(text, single.replace("1. Do a.", "1. Do b.")))
        # no units either way
        self.assertTrue(units_mod.only_units_changed(base, base))
        self.assertFalse(units_mod.only_units_changed(base, base + "x\n"))


class TestLineEndings(unittest.TestCase):
    """The rewrites on a plan written with ``\\r\\n``, as an architect's stdout on Windows may be."""

    BARE = "# Plan\n\n## Goal\nx\n\n## Implementation Steps\n1. One.\n2. Two.\n"
    BASES: ClassVar[Dict[str, str]] = {
        "yaml": plan([{"name": "a", "files": ["x.py"]}]),
        "norythia": NORYTHIA,
        "none": BARE,
        "none at the end": "# Plan\n\n## Goal\nx",
    }

    def endings(self, text: str) -> Dict[str, str]:
        return {"lf": text, "crlf": text.replace("\n", "\r\n")}

    def two(self) -> List[units_mod.Unit]:
        return [U("first", "feature", ["a.py"], []), U("second", "feature", ["b.py"], ["first"])]

    def test_with_units_any_line_ending(self):
        for label, base in self.BASES.items():
            for ending, text in self.endings(base).items():
                with self.subTest(label, ending=ending):
                    new = units_mod.with_units(text, self.two(), {"first": "1", "second": "2"})
                    self.assertTrue(units_mod.same_split(units_mod.parse(new), self.two()))
                    self.assertTrue(units_mod.only_units_changed(text, new))
                    self.assertIn("Implementation Steps", new)

    def test_without_units_any_line_ending(self):
        for label in ("yaml", "norythia"):
            for ending, text in self.endings(self.BASES[label]).items():
                with self.subTest(label, ending=ending):
                    new = units_mod.without_units(text)
                    self.assertEqual(units_mod.parse(new), [])
                    self.assertTrue(units_mod.only_units_changed(text, new))
                    newline = "\r\n" if ending == "crlf" else "\n"
                    self.assertIn("## Parts (one run)" + newline, new)

    def test_restore_span_any_line_ending(self):
        for ending, old in self.endings(plan([{"name": "a", "files": ["x.py"]}])).items():
            span = units_mod.units_text(old)
            assert span is not None
            revisions = {
                "other units": self.endings(plan([{"name": "b", "files": ["y.py"]}]))[ending],
                "none": self.endings(self.BARE)[ending],
                "none at the end": self.endings("# Plan\n\n## Goal\nx")[ending],
            }
            for label, revised in revisions.items():
                with self.subTest(label, ending=ending):
                    restored = units_mod.restore_span(revised, span)
                    self.assertEqual(units_mod.units_text(restored), span)
                    self.assertEqual([u.name for u in units_mod.parse(restored)], ["a"])
                    self.assertTrue(units_mod.only_units_changed(revised, restored))

    def test_only_units_changed_any_line_ending_still_sees_an_outside_edit(self):
        for ending, text in self.endings(self.BASES["yaml"]).items():
            with self.subTest(ending=ending):
                good = units_mod.with_units(text, [U("a", "feature", ["y.py"], [])], {})
                self.assertTrue(units_mod.only_units_changed(text, good))
                self.assertFalse(units_mod.only_units_changed(text, good.replace("Something.", "Other.")))
                single = units_mod.without_units(text)
                self.assertTrue(units_mod.only_units_changed(text, single))
                self.assertFalse(units_mod.only_units_changed(text, single.replace("1. Do a.", "1. Do b.")))


if __name__ == "__main__":
    unittest.main()
