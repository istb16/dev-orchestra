"""``orchestra.roles``: the frozen table of what each launched role may do (N4).

The checks on the table are written once, as :func:`table_problems`, and run
both against ``ROLES`` and against tables broken on purpose, so a pass is
never a check that cannot fail.
"""

from __future__ import annotations

import ast
import dataclasses
import os
import unittest
from types import MappingProxyType
from typing import Dict, List, Mapping

import helpers

from orchestra import roles
from orchestra.providers import base

#: Section 5 of the T1 plan: role -> (mode, writes, runs, sandbox, ref check, fresh session).
EXPECTED = {
    **{
        name: ("plan", "none", frozenset(), "read_only", False, False) for name in ("architect", "questioner")
    },
    **{
        name: ("review", "none", frozenset(), "read_only", False, False)
        for name in ("design_reviewer", "code_reviewer", "sweep_reviewer", "fix_checker")
    },
    **{
        name: ("review", "none", frozenset(), "read_only", False, True)
        for name in ("judge_cast", "judge_risk", "judge_units", "comparator", "approver")
    },
    "implementer": (
        "implement",
        "worktree",
        frozenset({"tests", "lint", "build"}),
        "write_no_network",
        True,
        False,
    ),
    "fixer": (
        "implement",
        "throwaway_worktree",
        frozenset({"related_tests", "lint"}),
        "write_no_network",
        True,
        False,
    ),
}

JUDGES = ("judge_cast", "judge_risk", "judge_units", "comparator", "approver")


def table_problems(table: Mapping[str, roles.Role]) -> List[str]:
    """Everything wrong with a roles table, as the rules of section 5 say."""
    problems: List[str] = []
    for name, row in table.items():
        caps = row.capabilities
        for flag in ("push", "merge", "network"):
            if getattr(caps, flag) is not False:
                problems.append("%s: %s is not False" % (name, flag))
        if not row.launched:
            continue
        writes = caps.writes != roles.WRITES_NONE
        if not writes and row.mode not in roles.READ_ONLY_MODES:
            problems.append("%s: a reading role is mapped to %s" % (name, row.mode))
        if not writes and row.sandbox != roles.SANDBOX_READ_ONLY:
            problems.append("%s: a reading role is not held to reading" % name)
        if writes and row.mode != roles.MODE_IMPLEMENT:
            problems.append("%s: a writing role is mapped to %s" % (name, row.mode))
        if writes and not row.ref_check:
            problems.append("%s: a writing role has no ref check" % name)
        if writes and row.sandbox != roles.SANDBOX_WRITE_NO_NETWORK:
            problems.append("%s: a writing role is not sandboxed without network" % name)
    return problems


def broken(name: str, **changes) -> Dict[str, roles.Role]:
    """``ROLES`` with ``name``'s row (or its capabilities) changed."""
    table = dict(roles.ROLES)
    row = table[name]
    caps = {
        key: value
        for key, value in changes.items()
        if key in {f.name for f in dataclasses.fields(row.capabilities)}
    }
    rest = {key: value for key, value in changes.items() if key not in caps}
    table[name] = dataclasses.replace(row, capabilities=dataclasses.replace(row.capabilities, **caps), **rest)
    return table


class TestTheTable(unittest.TestCase):
    def test_the_table_is_section_5(self):
        launched = {name: row for name, row in roles.ROLES.items() if row.launched}
        self.assertEqual(set(launched), set(EXPECTED))
        for name, (mode, writes, runs, sandbox, ref_check, fresh) in EXPECTED.items():
            row = roles.role(name)
            with self.subTest(role=name):
                self.assertEqual(row.name, name)
                self.assertEqual(row.mode, mode)
                self.assertEqual(row.capabilities.writes, writes)
                self.assertEqual(row.capabilities.runs, runs)
                self.assertEqual(row.sandbox, sandbox)
                self.assertEqual(row.ref_check, ref_check)
                self.assertEqual(row.capabilities.fresh_session, fresh)
        self.assertEqual(roles.LAUNCHED, tuple(launched))

    def test_the_judges_answer_in_json_and_the_writers_in_a_tree(self):
        for name in JUDGES:
            self.assertEqual(roles.role(name).capabilities.output, "stdout_json", name)
        for name in ("implementer", "fixer"):
            self.assertEqual(roles.role(name).capabilities.output, "tree", name)
            self.assertTrue(roles.role(name).writes, name)
        self.assertFalse(roles.role("architect").writes)

    def test_the_table_keeps_the_rules(self):
        self.assertEqual(table_problems(roles.ROLES), [])

    def test_the_rules_catch_a_broken_table(self):
        cases = [
            ("implementer", {"push": True}, "implementer: push is not False"),
            ("code_reviewer", {"merge": True}, "code_reviewer: merge is not False"),
            ("architect", {"network": True}, "architect: network is not False"),
            ("conductor", {"push": True}, "conductor: push is not False"),
            ("code_reviewer", {"mode": "implement"}, "code_reviewer: a reading role is mapped to implement"),
            ("judge_risk", {"mode": "implement"}, "judge_risk: a reading role is mapped to implement"),
            ("fixer", {"ref_check": False}, "fixer: a writing role has no ref check"),
            ("implementer", {"ref_check": False}, "implementer: a writing role has no ref check"),
            (
                "architect",
                {"sandbox": "write_no_network"},
                "architect: a reading role is not held to reading",
            ),
            ("fixer", {"mode": "review"}, "fixer: a writing role is mapped to review"),
        ]
        for name, changes, problem in cases:
            with self.subTest(role=name, changes=changes):
                self.assertIn(problem, table_problems(broken(name, **changes)))

    def test_the_conductor_and_unknown_names_raise(self):
        self.assertFalse(roles.ROLES["conductor"].launched)
        for name in ("conductor", "nobody", "", "Architect", None, 3):
            with self.subTest(name=name):
                with self.assertRaises(roles.RoleError):
                    roles.role(name)  # type: ignore[arg-type]
        self.assertTrue(issubclass(roles.RoleError, ValueError))

    def test_the_table_cannot_be_changed(self):
        self.assertIsInstance(roles.ROLES, MappingProxyType)
        with self.assertRaises(TypeError):
            roles.ROLES["implementer"] = roles.ROLES["architect"]  # type: ignore[index]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            roles.ROLES["implementer"].capabilities.push = True  # type: ignore[misc]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            roles.ROLES["implementer"].mode = "plan"  # type: ignore[misc]


class TestTheModes(unittest.TestCase):
    def test_the_modes_are_owned_here_and_re_exported_by_the_base(self):
        self.assertEqual(
            (roles.MODE_PLAN, roles.MODE_REVIEW, roles.MODE_IMPLEMENT), ("plan", "review", "implement")
        )
        self.assertEqual(roles.READ_ONLY_MODES, ("plan", "review"))
        self.assertIs(base.MODE_PLAN, roles.MODE_PLAN)
        self.assertIs(base.MODE_REVIEW, roles.MODE_REVIEW)
        self.assertIs(base.MODE_IMPLEMENT, roles.MODE_IMPLEMENT)
        self.assertIs(base.READ_ONLY_MODES, roles.READ_ONLY_MODES)
        self.assertEqual(base.MODES, ("plan", "implement", "review"))


class TestALeaf(unittest.TestCase):
    def test_roles_imports_nothing_from_the_package(self):
        path = os.path.join(helpers.SCRIPTS_DIR, "orchestra", "roles.py")
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read(), filename=path)
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (
                node.level or (node.module or "").split(".")[0] == "orchestra"
            ):
                found.append("from %s%s" % ("." * node.level, node.module or ""))
            elif isinstance(node, ast.Import):
                found += [alias.name for alias in node.names if alias.name.split(".")[0] == "orchestra"]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
