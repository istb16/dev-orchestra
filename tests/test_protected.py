"""``protected``: the one list of protected paths (T4 plan, 1.1; T-P1, T-P2)."""

from __future__ import annotations

import os
import unittest

from helpers import CliCase, has_git

from orchestra import config as config_mod
from orchestra import instructions, protected, stage_runner
from orchestra import workspace as ws


class TestProtectedSet(CliCase):
    def setUp(self) -> None:
        super().setUp()
        if not has_git():
            self.skipTest("git is required")
        self.start()

    def relative(self, path: str) -> str:
        return os.path.relpath(path, self.project).replace(os.sep, "/")

    def test_matches(self):
        """T-P1: T2's 18 deny-list paths, CI and the instruction files; test infrastructure is not."""
        workspace = self.workspace()
        paths = protected.ProtectedSet.build(workspace, None, [os.path.join(self.project, "hooks-dir")])
        hit = [
            ".dev-orchestra.yaml",
            ".gitattributes",
            ".claude/commands/x.md",
            ".codex/config.toml",
            ".mcp.json",
            "CLAUDE.md",
            "AGENTS.md",
            ".husky/pre-commit",
            ".githooks/pre-push",
            self.relative(workspace.container) + "/workflows/x/state.json",
            "hooks-dir/post-commit",
            # A-F4: the same names in another case.
            ".CLAUDE/commands/x.md",
            ".Husky/pre-commit",
            ".GITHOOKS/pre-push",
            ".Dev-Orchestra.yaml",
            "claude.md",
            ".Codex/Config.toml",
            "Hooks-Dir/post-commit",
            # T4: CI.
            ".github/workflows/ci.yml",
            ".gitlab-ci.yml",
            ".circleci/config.yml",
            "azure-pipelines.yml",
            "Jenkinsfile",
            ".travis.yml",
            ".buildkite/pipeline.yml",
        ]
        missed = ["src/app.py", "docs/CLAUDE.md", "conftest.py", "Makefile", "tests/fixtures/x.json"]
        for path in hit:
            with self.subTest(path=path):
                self.assertTrue(paths.reason(path), path)
        for path in missed:
            with self.subTest(path=path):
                self.assertEqual(paths.reason(path), "")

    def test_instruction_files_are_protected(self):
        self.write("docs/agent-rules.md", "Keep it short.\n")
        self.configure(instructions={"implementer": {"file": "docs/agent-rules.md"}})
        loaded = config_mod.load(self.project)
        paths = protected.ProtectedSet.build(self.workspace(), loaded)
        self.assertIn("docs/agent-rules.md", instructions.watched_paths(loaded))
        self.assertTrue(paths.reason("docs/agent-rules.md"))
        self.assertTrue(paths.reason("DOCS/Agent-Rules.md"))

    def test_frozen_sources_are_protected_without_the_config(self):
        """A source ``start`` froze stays protected when the config no longer names it."""
        path = instructions.frozen_path(self.workspace())
        data = ws.read_json(path, {}) or {}
        data.setdefault("roles", {})["implementer"] = {
            "text": "x",
            "sources": [{"path": "docs/frozen.md", "layer": "project", "kind": "file"}],
        }
        ws.write_json(path, data)
        paths = protected.ProtectedSet.build(self.workspace(), None)
        self.assertTrue(paths.reason("docs/frozen.md"))

    def test_baseline_sees_ci_and_instruction_file(self):
        """T-P2: the filesystem baseline differs after a change to ``ci.yml``, and to the instruction file."""
        self.write("docs/agent-rules.md", "Keep it short.\n")
        self.configure(instructions={"implementer": {"file": "docs/agent-rules.md"}})
        loaded = config_mod.load(self.project)
        workspace = self.workspace()
        paths = protected.ProtectedSet.build(workspace, loaded)
        for path in (".github/workflows/ci.yml", "docs/agent-rules.md"):
            with self.subTest(path=path):
                before = stage_runner.protected_baseline(workspace, self.project, (), paths)
                self.write(path, "changed: %s\n" % path)
                after = stage_runner.protected_baseline(workspace, self.project, (), paths)
                self.assertNotEqual(before, after)


class TestTestInfra(unittest.TestCase):
    def test_the_list(self):
        commands = [["python", "scripts/run_tests.py"], ["make", "check"], ["./ci.sh"]]
        for path in (
            "conftest.py",
            "tests/conftest.py",
            "Makefile",
            "build/rules.mk",
            "package.json",
            "pyproject.toml",
            "setup.cfg",
            "setup.py",
            "tox.ini",
            "noxfile.py",
            "pytest.ini",
            "tests/fixtures/x.json",
            "scripts/run_tests.py",
            "ci.sh",
        ):
            with self.subTest(path=path):
                self.assertTrue(protected.is_test_infra(path, commands))
        for path in ("src/app.py", "fixtures", "docs/make.md", "check"):
            with self.subTest(path=path):
                self.assertFalse(protected.is_test_infra(path, commands))

    def test_none_of_it_is_protected(self):
        """T2's decision: a file a test runs is ordinary code."""
        paths = protected.ProtectedSet({}, {}, ())
        for path in ("conftest.py", "Makefile", "package.json"):
            with self.subTest(path=path):
                self.assertEqual(paths.reason(path), "")


if __name__ == "__main__":
    unittest.main()
