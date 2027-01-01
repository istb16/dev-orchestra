"""A write role's permission options come only from the global config (#195).

The project file can come with the branch under review. On agy that already
kept ``options.skip_permissions`` and raw arguments out of the project file
(#182); Claude's ``permission_mode`` and Codex's ``sandbox`` / ``approve`` can
loosen a write role just as far, so they are taken the same way.
"""

from __future__ import annotations

import os
import unittest

from helpers import IsolatedCase

from orchestra import config as config_mod
from orchestra import config_policy as policy_mod

CLAUDE_ROLE = "    provider: claude\n    model:\n      family: opus\n"
CODEX_ROLE = "    provider: codex\n    model:\n      family: recommended-coding\n"

REFUSED = "permission bypass and raw arguments"


class _Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.fake_clis(claude=True, codex=True)

    def write_global(self, text):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 2\n" + text)

    def write_project(self, text):
        self.write(".dev-orchestra.yaml", "version: 2\n" + text)

    def refusals(self):
        return policy_mod.project_write_refusals(config_mod.load(self.project))


class TestClaude(_Case):
    def test_a_project_permission_mode_is_refused_whatever_its_value(self):
        for mode in ("bypassPermissions", "acceptEdits"):
            with self.subTest(mode=mode):
                self.write_project(
                    "roles:\n  implementer:\n"
                    + CLAUDE_ROLE
                    + "    options:\n      permission_mode: %s\n" % mode
                )
                refusals = self.refusals()
                self.assertEqual(list(refusals), ["roles.implementer"])
                self.assertIn("options.permission_mode", refusals["roles.implementer"])
                self.assertIn(
                    "taken only from the global config or from --extra", refusals["roles.implementer"]
                )

    def test_project_raw_arguments_on_a_claude_write_role_are_refused(self):
        for role in ("implementer", "fixer"):
            with self.subTest(role=role):
                args = '    options:\n      args: ["--permission-mode", "x"]\n'
                self.write_project("roles:\n  %s:\n" % role + CLAUDE_ROLE + args)
                self.assertEqual(list(self.refusals()), ["roles." + role])

    def test_project_tools_on_a_claude_write_role_are_refused_whatever_they_hold(self):
        for tools in ("all", '["Read", "Edit"]'):
            with self.subTest(tools=tools):
                self.write_project(
                    "roles:\n  implementer:\n" + CLAUDE_ROLE + "    options:\n      tools: %s\n" % tools
                )
                refusals = self.refusals()
                self.assertEqual(list(refusals), ["roles.implementer"])
                self.assertIn("options.tools", refusals["roles.implementer"])

    def test_the_global_tools_option_is_allowed(self):
        self.write_global("roles:\n  implementer:\n    options:\n      tools: all\n")
        self.write_project("roles:\n  implementer:\n" + CLAUDE_ROLE)
        self.assertEqual(self.refusals(), {})

    def test_the_global_permission_mode_is_allowed(self):
        self.write_global("roles:\n  implementer:\n    options:\n      permission_mode: bypassPermissions\n")
        self.write_project("roles:\n  implementer:\n" + CLAUDE_ROLE)
        self.assertEqual(self.refusals(), {})

    def test_a_project_permission_mode_over_a_global_one_is_refused(self):
        self.write_global(
            "roles:\n  implementer:\n" + CLAUDE_ROLE + "    options:\n      permission_mode: acceptEdits\n"
        )
        self.write_project("roles:\n  implementer:\n    options:\n      permission_mode: bypassPermissions\n")
        self.assertEqual(list(self.refusals()), ["roles.implementer"])

    def test_the_write_walk_in_order(self):
        self.write_project(
            "roles:\n  fixer:\n" + CODEX_ROLE + "    options:\n      sandbox: read-only\n"
            "  implementer:\n" + CLAUDE_ROLE + "    options:\n      permission_mode: acceptEdits\n"
        )
        refusal = (
            "%s is set in the project config (.dev-orchestra.yaml); on %s the permission bypass and raw "
            "arguments are taken only from the global config or from --extra"
        )
        claude = "role implementer: options.permission_mode / options.tools / options.args"
        codex = "role fixer: options.sandbox / options.approve / options.args"
        self.assertEqual(
            list(self.refusals().items()),
            [
                ("roles.implementer", refusal % (claude, "claude")),
                ("roles.fixer", refusal % (codex, "codex")),
            ],
        )

    def test_a_read_only_role_is_not_refused_over_a_project_permission_mode(self):
        self.write_project(
            "roles:\n  architect:\n"
            + CLAUDE_ROLE
            + "    options:\n      permission_mode: bypassPermissions\n"
        )
        self.assertEqual(self.refusals(), {})

    def test_the_warnings_before_a_run_carry_the_refusal(self):
        self.write_project(
            "roles:\n  implementer:\n"
            + CLAUDE_ROLE
            + "    options:\n      permission_mode: bypassPermissions\n"
        )
        warnings = policy_mod.read_only_arg_warnings(config_mod.load(self.project))
        self.assertTrue([w for w in warnings if w.startswith("role implementer:") and REFUSED in w], warnings)
        self.assertIn("implementer: options.permission_mode", " ".join(warnings))


class TestCodex(_Case):
    def test_a_project_sandbox_or_approve_is_refused(self):
        for option in ("sandbox: danger-full-access", "approve: false"):
            with self.subTest(option=option):
                self.write_project(
                    "roles:\n  implementer:\n" + CODEX_ROLE + "    options:\n      %s\n" % option
                )
                refusals = self.refusals()
                self.assertEqual(list(refusals), ["roles.implementer"])
                self.assertIn("options.sandbox / options.approve", refusals["roles.implementer"])

    def test_project_raw_arguments_on_a_codex_write_role_are_refused(self):
        for role in ("implementer", "fixer"):
            with self.subTest(role=role):
                args = '    options:\n      args: ["-s", "danger-full-access"]\n'
                self.write_project("roles:\n  %s:\n" % role + CODEX_ROLE + args)
                self.assertEqual(list(self.refusals()), ["roles." + role])

    def test_empty_project_raw_arguments_are_not_refused(self):
        self.write_project("roles:\n  implementer:\n" + CODEX_ROLE + "    options:\n      args: []\n")
        self.assertEqual(self.refusals(), {})

    def test_the_global_sandbox_is_allowed(self):
        self.write_global(
            "roles:\n  implementer:\n    provider: codex\n    options:\n      sandbox: danger-full-access\n"
        )
        self.write_project("roles:\n  implementer:\n" + CODEX_ROLE)
        self.assertEqual(self.refusals(), {})

    def test_a_project_sandbox_over_a_global_one_is_refused(self):
        self.write_global(
            "roles:\n  implementer:\n" + CODEX_ROLE + "    options:\n      sandbox: workspace-write\n"
        )
        self.write_project("roles:\n  implementer:\n    options:\n      sandbox: danger-full-access\n")
        self.assertEqual(list(self.refusals()), ["roles.implementer"])


if __name__ == "__main__":
    unittest.main()
