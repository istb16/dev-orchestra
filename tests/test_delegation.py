"""The never-delegable paths (T8 plan, section 1): what matches, and what cannot be told."""

from __future__ import annotations

import os
import unittest
from typing import Any, Dict, List, Tuple

from helpers import IsolatedCase

from orchestra import config as config_mod
from orchestra import config_paths, delegation, diffcheck, protected

#: Real paths per class of condition 4, written apart from the module's constants.
NEVER: Dict[str, Tuple[str, ...]] = {
    "gate and adapters": (
        "scripts/orchestra/approval.py",
        "stage_gate.py",
        "protected.py",
        "diffcheck.py",
        "stage_runner.py",
        "stages_build.py",
        "stages_design.py",
        "stop_kinds.py",
        "home_state.py",
        "changeset.py",
        "optimization.py",
        "units_merge.py",
        "worktrees.py",
        "recheck.py",
        "delegation.py",
        "approver.py",
        "push_guard.py",
        "providers/codex.py",
    ),
    "logins, permissions, payments": ("login.py", "rbac.py", "user_role.py", "payment_form.py"),
    "database and deployment": (
        "alembic/versions/0001_add_users.py",
        "schema.sql",
        "scripts/deploy.sh",
    ),
    "configuration": (
        "config.py",
        "settings.py",
        ".eslintrc.json",
        ".babelrc",
        ".flake8",
        "app.conf",
        "prod.env",
        "app.yaml",
        "pyproject.toml",
    ),
    "dependencies": (
        "npm-shrinkwrap.json",
        "requirements/dev.txt",
        "requirements.txt",
        "composer.json",
        "Pipfile",
        "x.gemspec",
        "poetry.lock",
        "package.json",
        "setup.py",
    ),
    "secrets": (".npmrc", ".netrc", "id_rsa", "server.pem"),
    "instructions, hooks and CI": (
        "pkg/CLAUDE.md",
        "pkg/AGENTS.md",
        ".github/workflows/ci.yml",
        "Jenkinsfile",
        ".husky/pre-commit",
        "post_hook.py",
    ),
}

KNOWN = ["src/app.py", "src/upload.py", "README.md", "docs/guide.md"]


def plan_with(*files: str, investigation: str = "", tail: str = "") -> str:
    lines = ["# Plan", "", "## Investigation", investigation or "None.", "", "## Files to Modify"]
    return "\n".join([*lines, *("- `%s`" % path for path in files), tail]) + "\n"


class DelegationCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.workspace = self.cli_workspace()

    def loaded(self, global_: Any = None, project: Any = None) -> config_mod.LoadedConfig:
        layers = (global_ or {"version": 1}, project or {"version": 1})  # an empty file cannot be read back
        config_mod.write_config_file(config_mod.global_config_path(), layers[0], "global")
        config_mod.write_config_file(config_paths.project_config_path(self.project), layers[1], "project")
        return config_mod.load(self.project, validate_result=False)

    def matched(self, paths: List[str], loaded: Any = None) -> List[str]:
        loaded = loaded or self.loaded()
        found = protected.ProtectedSet.build(self.workspace, loaded)
        return [path for path, _why in delegation.match(paths, delegation.patterns(loaded), found)]


class TestMatch(DelegationCase):
    def test_never_delegable_patterns(self) -> None:
        loaded = self.loaded()
        for name, paths in NEVER.items():
            for path in paths:
                for asked in (path, "some/where/" + path, path.upper(), path.replace("/", "\\")):
                    with self.subTest(cls=name, path=asked):
                        self.assertEqual(self.matched([asked], loaded), [asked.replace("\\", "/")])

    def test_each_match_says_why_and_once(self) -> None:
        loaded = self.loaded()
        found = protected.ProtectedSet.build(self.workspace, loaded)
        pairs = delegation.match(
            ["src/app.py", "CLAUDE.md", "app/config.py", "app/config.py"], delegation.patterns(loaded), found
        )
        self.assertEqual([path for path, _ in pairs], ["CLAUDE.md", "app/config.py"])
        self.assertTrue(pairs[0][1].startswith("protected: "))
        self.assertEqual(pairs[1][1], "matches *config*")

    def test_broad_words_delegable(self) -> None:
        """``security_paths`` is not part of the list: a word only it holds stays delegable."""
        paths = ["src/upload.py", "src/api_client.py", "src/request_id.py", "src/app.py", "README.md"]
        self.assertEqual(self.matched(paths), [])

    def test_project_only_adds(self) -> None:
        added = self.loaded(project={"optimization": {"extra_high_risk_paths": ["src/ledger/*"]}})
        self.assertEqual(self.matched(["src/ledger/sum.py"], added), ["src/ledger/sum.py"])
        for global_, project in (
            ({}, {"optimization": {"high_risk_paths": []}}),
            ({"optimization": {"high_risk_paths": []}}, {}),
            ({"optimization": {"high_risk_paths": ["only/*"]}}, {"optimization": {"high_risk_paths": []}}),
        ):
            with self.subTest(global_=global_, project=project):
                loaded = self.loaded(global_, project)
                wanted = ["login.py", "schema.sql", "payment.py", "config.py"]
                self.assertEqual(self.matched(wanted, loaded), wanted)


class TestThePlansFiles(DelegationCase):
    def problem(self, plan: str, known: Any = KNOWN) -> str:
        return delegation.plan_paths_problem(plan, diffcheck.approved_set(plan, known), known)

    def files(self, plan: str) -> List[str]:
        return delegation.plan_files(plan, diffcheck.approved_set(plan, KNOWN))

    def test_cited_path_does_not_count(self) -> None:
        plan = plan_with("src/app.py", investigation="See `config.py:58` and `scripts/deploy.sh`.")
        self.assertEqual(self.files(plan), ["src/app.py"])
        self.assertEqual(self.problem(plan), "")
        self.assertEqual(self.matched(self.files(plan)), [])

    def test_a_fenced_file_and_a_units_file_count(self) -> None:
        fenced = plan_with("src/app.py", tail="```\nsrc/config.py\n```")
        unit = "## Units\n```yaml\nunits:\n  - name: a\n    kind: feature\n    files: [src/config.py]\n```"
        for name, plan in (("fence", fenced), ("unit", plan_with("src/app.py", tail=unit))):
            with self.subTest(where=name):
                self.assertIn("src/config.py", self.files(plan))
                self.assertEqual(self.matched(self.files(plan)), ["src/config.py"])

    def test_what_cannot_be_told_is_a_problem(self) -> None:
        for name, plan, said in (
            ("nothing listed", "# Plan\n\nWords.\n", "lists no file"),
            ("a directory", plan_with("src/app.py", "docs/"), "is a directory"),
            ("a directory without its slash", plan_with("src/app.py", "docs"), "is a directory"),
            ("a glob", plan_with("src/*.py"), "is a glob"),
            ("a problem of the set", plan_with("src/app.py", "../x.py"), "not a repository-relative path"),
            ("a short name", plan_with("src/app.py", "guide.md"), "is no file of the repository"),
            ("a name nobody knows", plan_with("src/app.py", "new.py"), "names no file"),
        ):
            with self.subTest(name):
                self.assertIn(said, self.problem(plan))
        self.assertIn("could not list", self.problem(plan_with("src/app.py"), None))
        self.assertEqual(self.problem(plan_with("src/app.py", "src/new.py", "README.md")), "")


class TestChangedSinceHead(DelegationCase):
    def test_no_head_cannot_be_told(self) -> None:
        self.write("a.py", "a\n")
        self.assertIsNone(delegation.changed_since_head(self.workspace))

    def test_the_uncommitted_changes_without_the_workspace(self) -> None:
        for path in ("kept.py", "edited.py", "old name.py", "gone.py"):
            self.write(path, "%s\n" % path)
        self.commit_all("base")
        self.assertEqual(delegation.changed_since_head(self.workspace), [])
        self.write("edited.py", "changed\n")
        self.write("added/config.py", "x\n")
        self.git("mv", "old name.py", "new name.py")
        os.remove(os.path.join(self.project, "gone.py"))
        self.workspace.write_state({})
        self.assertEqual(
            delegation.changed_since_head(self.workspace),
            ["added/config.py", "edited.py", "gone.py", "new name.py", "old name.py"],
        )

    def test_a_nested_repository_cannot_be_told(self) -> None:
        self.write("a.py", "a\n")
        self.commit_all("base")
        self.write("nested/b.py", "b\n")
        self.git("init", "-q", "nested")
        self.assertIsNone(delegation.changed_since_head(self.workspace))


if __name__ == "__main__":
    unittest.main()
