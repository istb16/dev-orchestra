"""The never-delegable paths and the bar: what fails, and what cannot be told."""

from __future__ import annotations

import ast
import copy
import os
import unittest
from typing import Any, Dict, FrozenSet, List, Set, Tuple
from unittest import mock

from helpers import IsolatedCase, read_file, run_cli
from test_approver import DelegateCase
from test_commands import QUESTION
from test_recheck import CONFIG, PLAN, plan_of

from orchestra import approval as approval_mod
from orchestra import (
    approver,
    casting,
    config_paths,
    delegation,
    diffcheck,
    instructions,
    protected,
    stage_gate,
    stage_runner,
)
from orchestra import cast as cast_mod
from orchestra import config as config_mod
from orchestra import workspace as ws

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
        "stages_delegate.py",
        "stage_detach.py",
        "stop_kinds.py",
        "home_state.py",
        "changeset.py",
        "optimization.py",
        "units_merge.py",
        "worktrees.py",
        "recheck.py",
        "design_recheck.py",
        "delegation.py",
        "approver.py",
        "push_guard.py",
        "git_pointers.py",
        "review_base.py",
        "stage_context.py",
        "stage_worker.py",
        "stages_review.py",
        "acceptance.py",
        "records.py",
        "fix_check.py",
        "fix_states.py",
        "round_state.py",
        "review_tests.py",
        "cast.py",
        "casting.py",
        "peers.py",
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

#: The modules the gate imports that hold none of its checks or records.
PLAIN = frozenset(
    "atomic_file console handoffs host interventions jobs ledger miniyaml next_steps pipeline questions "
    "review_common review_consolidation review_snapshot units workflow workspace".split()
)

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
        layers = (global_ or {"version": 2}, project or {"version": 2})  # an empty file cannot be read back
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

    def test_every_module_the_gate_imports_is_listed_or_plain(self) -> None:
        folder = os.path.dirname(delegation.__file__)
        imported: Set[str] = set()
        for name in ("stage_gate", "stage_context", "records"):
            for node in ast.walk(ast.parse(read_file(os.path.join(folder, name + ".py")))):
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    imported.update([node.module] if node.module else [alias.name for alias in node.names])
        paths = sorted(name + ".py" for name in imported - PLAIN)
        self.assertIn("home_state.py", paths)
        self.assertEqual(self.matched(paths), paths)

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


class TestProseWords(DelegationCase):
    """The words that explain a change under Files to Modify, which only the bar skips."""

    def prose(self, plan: str, known: Any = KNOWN) -> FrozenSet[str]:
        loaded = self.loaded()
        found = protected.ProtectedSet.build(self.workspace, loaded)
        return delegation.prose_words(plan, known, delegation.patterns(loaded), found, self.project)

    def judged(self, plan: str) -> Tuple[List[str], str]:
        """The never-delegable files of ``plan`` and the problem of its list, as condition 4 asks."""
        approved, prose = diffcheck.approved_set(plan, KNOWN), self.prose(plan)
        files = delegation.plan_files(plan, approved, prose)
        return self.matched(files), delegation.plan_paths_problem(plan, approved, KNOWN, prose)

    def test_a_word_of_the_explanation_is_skipped(self) -> None:
        for word in (
            "load_config",
            "parse()",
            "is_authorized",
            "approve",
            "Handler",
            "drift_mod.check",
            "review.start_before_tests",
            "cli.load()",
        ):
            with self.subTest(word=word):
                plan = plan_with("src/app.py", tail="  - `%s` returns early" % word)
                self.assertEqual(self.judged(plan), ([], ""))

    def test_the_first_word_of_a_sentence_is_skipped(self) -> None:
        plan = plan_with("src/app.py", tail="  - the limits stay\n- Tests: `src/upload.py`")
        self.assertEqual(self.judged(plan), ([], ""))
        plan = plan_with("src/app.py", tail="- Dockerfile\n- config.py: the limit")
        self.assertCountEqual(self.judged(plan)[0], ["Dockerfile", "config.py"])

    def test_what_could_be_a_file_still_counts(self) -> None:
        for word, matched, said in (
            ("Dockerfile", ["Dockerfile"], ""),
            ("Makefile", [], "Makefile"),
            ("Gemfile", ["Gemfile"], ""),
            ("Pipfile", ["Pipfile"], ""),
            ("Jenkinsfile", ["Jenkinsfile"], ""),
            ("docs", [], "is a directory"),
            ("*_plan", [], "glob"),
            ("config.py", ["config.py"], ""),
            ("new.py", [], "names no file"),
            ("new.rb", [], "names no file"),
            ("New.SQL", ["New.SQL"], ""),
            ("config.load", ["config.load"], ""),
            ("login.check", ["login.check"], ""),
            (".babelrc", [".babelrc"], ""),
        ):
            with self.subTest(word=word):
                plan = plan_with("src/app.py", tail="- `%s`" % word)
                self.assertNotIn(word, self.prose(plan))
                found, problem = self.judged(plan)
                self.assertEqual(found, matched)
                if said:
                    self.assertIn(said, problem)

    def test_a_plain_name_that_is_a_file(self) -> None:
        """A secret's name, a bare file's with a suffix, one on disk, and what opens an item at column 0."""
        self.write(".gitignore", "local_token\n")
        self.write("local_token", "x\n")
        for tail in (
            "  - `id_rsa`",
            "  - `id_ed25519`",
            "  - `credentials`",
            "  - `Dockerfile.prod`",
            "  - `Procfile.dev`",
            "  - `local_token`",
            "- `flake.nix`",
            "- flake.nix: the inputs",
            "- deploy",
            "1. deploy",
            "- `pre_push_hook`",
            "- secrets: x",
        ):
            with self.subTest(tail=tail):
                self.assertNotEqual(self.judged(plan_with("src/app.py", tail=tail)), ([], ""))

    def test_a_function_named_like_a_secret_is_a_word(self) -> None:
        self.write("src/cost.py", "def token_report_of(run):\n    pass\n\n\ndef credentials():\n    pass\n")
        self.commit_all("code")
        for word in ("token_report_of", "token_report_of()", "new_token()"):
            with self.subTest(word=word):
                self.assertEqual(self.judged(plan_with("src/app.py", tail="  - `%s`" % word)), ([], ""))
        for tail in ("  - `client_secret`", "  - `token_report`", "  - `credentials`", "- `token_report_of`"):
            with self.subTest(tail=tail):
                self.assertNotEqual(self.judged(plan_with("src/app.py", tail=tail)), ([], ""))

    def test_a_mention_of_a_secret_defines_nothing(self) -> None:
        self.write("README.md", "Uses the function api_token and class client_secret.\ndef api_token():\n")
        self.write("src/vault.py", "# the function api_token\nx = 1  # class client_secret\n")
        self.commit_all("text")
        for word in ("api_token", "client_secret"):
            with self.subTest(word=word):
                self.assertNotEqual(self.judged(plan_with("src/app.py", tail="  - `%s`" % word)), ([], ""))

    def test_a_call_never_hides_a_name_listed_beside_it(self) -> None:
        for name in ("other_secret", "deploy"):
            for listed in ("- %s: new", "- `%s`"):
                with self.subTest(name=name, listed=listed):
                    tail = (listed % name) + "\n- `%s()`" % name
                    self.assertNotEqual(self.judged(plan_with("src/app.py", tail=tail)), ([], ""))

    def test_a_call_or_an_indented_word_stays_a_word(self) -> None:
        for tail in ("- `approve()`", "- approve() returns early", "  - deploy", "  - `flake.check`"):
            with self.subTest(tail=tail):
                self.assertEqual(self.judged(plan_with("src/app.py", tail=tail)), ([], ""))

    def test_a_file_with_a_suffix_is_no_word(self) -> None:
        """A line reference or an anchor hides no file, nor a separate entry of the same file."""
        for word, name in (
            ("package.json:12", "package.json"),
            ("setup.py:10-12", "setup.py"),
            ("CLAUDE.md:5", "CLAUDE.md"),
            ("ci.yml:3", "ci.yml"),
            ("package.json#scripts", "package.json"),
        ):
            with self.subTest(word=word):
                plan = plan_with("src/app.py", tail="- `%s`" % word)
                self.assertEqual(self.prose(plan), frozenset())
                matched, problem = self.judged(plan)
                self.assertTrue(matched or problem)
                if ":" in word:
                    self.assertEqual(matched, [name])
            with self.subTest(word=word, beside=name):
                plan = plan_with("src/app.py", name, tail="- `%s`" % word)
                self.assertIn(name, self.judged(plan)[0])

    def test_a_call_never_hides_the_file_of_its_name(self) -> None:
        for word in ("Makefile", "Gemfile", "docs"):
            with self.subTest(word=word):
                plan = plan_with("src/app.py", word, tail="- `%s()`" % word)
                self.assertEqual(self.prose(plan), frozenset())
                self.assertNotEqual(self.judged(plan), ([], ""))

    def test_a_reference_into_a_file_is_no_new_file(self) -> None:
        for word in ("web/package.json#scripts", "web/package.json:12:5"):
            with self.subTest(word=word):
                problem = self.judged(plan_with("src/app.py", tail="- `%s`" % word))[1]
                self.assertIn("is no plain path", problem)
        self.assertEqual(self.judged(plan_with("src/app.py", "src/new_part.py"))[1], "")

    def test_a_word_a_unit_lists_is_a_file(self) -> None:
        unit = "## Units\n```yaml\nunits:\n  - name: a\n    kind: feature\n    files: [runner]\n```"
        self.assertEqual(self.prose(plan_with("src/app.py", tail="- `runner`\n\n" + unit)), frozenset())
        self.assertEqual(self.prose(plan_with("src/app.py", tail="- `runner`")), {"runner"})

    def test_a_list_of_words_alone_names_no_file(self) -> None:
        self.assertIn("lists no file", self.judged(plan_with("load_limits"))[1])

    def test_nothing_is_skipped_when_git_lists_nothing(self) -> None:
        self.assertEqual(self.prose(plan_with("src/app.py", "load_config"), None), frozenset())

    def test_the_approved_set_of_implement_keeps_the_word(self) -> None:
        """The scope check of ``implement`` reads the plan as before: the word is still its problem."""
        found = diffcheck.approved_set(plan_with("src/app.py", "load_config"), KNOWN)
        self.assertEqual(list(found.problems), [diffcheck.unresolved_problem("load_config")])


class TestBar(DelegateCase):
    """Conditions 1 to 6: each failure, and each thing that cannot be told, is the human's (exit 5)."""

    def cast(self) -> Dict[str, Any]:
        return cast_mod.load(self.workspace(), self.store)

    def why(self, name: str, cast: Any = None) -> str:
        """Why condition ``name`` fails now; "" when it holds. Runs nothing."""
        rows = {row.name: row for row in delegation.bar(self.context(), cast or self.cast())}
        self.assertEqual(rows[name].ok, not rows[name].why)
        return rows[name].why

    def refused(self, name: str, said: str) -> None:
        """``design delegate`` leaves the plan to the human for ``name``, having run and charged nothing."""
        before = len(self.traced()), self.charged()
        self.assertIn(said, self.left()[name])
        self.assertEqual((len(self.traced()), self.charged()), before)

    def report(self, **changes: Any) -> None:
        """Change the consolidated design report."""
        path = self.workspace().design_review().consolidated_json_path
        ws.write_json(path, dict(ws.read_json(path), **changes))

    def test_bar_reviewed(self) -> None:
        self.designed(PLAN)
        self.assertEqual(self.why("reviewed"), "")
        path = self.workspace().design_review().consolidated_json_path
        kept = ws.read_json(path)
        with self.subTest(case="one failed seat, the others ok"):
            self.assertGreater(len(kept["reviewers"]), 1)
            self.report(reviewers=[dict(kept["reviewers"][0], status="failed"), *kept["reviewers"][1:]])
            self.refused("reviewed", "1 of %d reviewers did not finish (failed)" % len(kept["reviewers"]))
        with self.subTest(case="no reviewer named"):
            self.report(reviewers=[])
            self.assertIn("names no reviewer", self.why("reviewed"))
        with self.subTest(case="an unreadable report"):
            ws.write_text(path, "{")
            self.assertIn("cannot be read", self.why("reviewed"))
        ws.write_json(path, kept)
        with self.subTest(case="another plan"):
            ws.write_text(self.workspace().plan_path, PLAN + "\nMore.\n")
            self.assertIn("another plan", self.why("reviewed"))
        with self.subTest(case="no round"):
            os.remove(path)
            self.assertTrue(self.why("reviewed"))

    def project_file(self, **blocks: Any) -> None:
        path = config_paths.project_config_path(self.project)
        config_mod.write_config_file(path, {"version": 2, **blocks}, "project")

    def test_bar_project_panel(self) -> None:
        self.designed(PLAN)
        first = {"id": "a", "provider": "mock", "role": "general"}
        second = {"id": "b", "provider": "mock", "role": "architecture"}
        # A panel of the human's own: `roles.design_reviewer` would leave the project's list unread.
        self.configure(
            drop=("design_reviewer",),
            review={"design": {"max_iterations": 2, "reviewers": [first, second]}},
        )
        self.assertEqual(self.why("reviewed"), "")
        lost = "replaces or removes a design reviewer"
        large = {"family": "mock-large"}

        def panel(*seats: Dict[str, Any]) -> Dict[str, Any]:
            return {"review": {"design": {"reviewers": list(seats)}}}

        cases = (
            ("replaces a seat", panel(first, dict(second, role="security")), lost),
            ("removes a seat", panel(first), lost),
            ("another model", panel(dict(first, model=large), second), lost),
            ("one seat for all", {"roles": {"design_reviewer": {"provider": "mock", "model": large}}}, lost),
            ("fewer rounds", {"review": {"design": {"max_iterations": 1}}}, "changes review.design"),
            ("instructions", {"instructions": {"reviewers": "Be kind."}}, "gives the reviewers instructions"),
        )
        for name, blocks, said in cases:
            with self.subTest(project=name):
                self.project_file(**blocks)
                self.refused("reviewed", said)
        with self.subTest(project="only adds a seat"):
            extra = {"id": "p", "provider": "mock", "role": "security"}
            self.project_file(review={"design": {"reviewers_extra": [extra]}})
            self.assertEqual(self.why("reviewed"), "")
        with self.subTest(project="the global file cannot be read alone"):
            with mock.patch.object(config_mod.LoadedConfig, "without_project", lambda _: None):
                self.assertIn("cannot be read without", self.why("reviewed"))

    def test_bar_findings(self) -> None:
        self.designed(PLAN)

        def finding(**fields: Any) -> Dict[str, Any]:
            return {"id": "F1", "severity": "low", "triage": "accepted", "category": "correctness", **fields}

        for name, fields, said in (
            ("medium", {"severity": "medium"}, "F1 (medium) is open"),
            ("critical", {"severity": "critical"}, "is open"),
            ("a decision", {"category": "decision"}, "asks for a decision"),
            ("a reporter's decision", {"merged_reports": [{"category": "Decision"}]}, "asks for a decision"),
            ("an unknown severity", {"severity": "huge"}, "unknown severity"),
            ("an unknown status", {"triage": "odd"}, "unknown status"),
        ):
            with self.subTest(name):
                self.report(findings=[finding(**fields)])
                self.refused("findings", said)
        with self.subTest("not a list"):
            self.report(findings={"F1": {}})
            self.assertIn("cannot be read", self.why("findings"))
        for name, fields in (("low", {}), ("a rejected one", {"severity": "critical", "triage": "rejected"})):
            with self.subTest(name):
                self.report(findings=[finding(**fields)])
                self.assertEqual(self.why("findings"), "")

    def test_bar_risk(self) -> None:
        self.designed(PLAN)
        self.assertEqual(self.why("risk"), "")
        request = stage_gate.request_path(self.workspace())
        kept = ws.read_text(request)
        with self.subTest("the request"):
            ws.write_text(request, "Change `src/auth.py`.\n")
            self.refused("risk", "the request names a high-risk path")
        with self.subTest("an unreadable request"):
            os.remove(request)
            self.assertIn("cannot be told", self.why("risk"))
        ws.write_text(request, kept)
        cast = self.cast()
        for name, changes, said in (
            ("another plan's point", {"plan_sha256": "0" * 64}, "not applied to this plan"),
            ("a judge that says high", {"risk": "high"}, "calls the plan's risk high"),
        ):
            with self.subTest(name):
                changed = copy.deepcopy(cast)
                changed["judge_points"][casting.POST].update(changes)
                self.assertIn(said, self.why("risk", changed))
        with self.subTest("the plan"):
            self.designed_anew(plan_of("src/app.py", "src/auth.py"))
            self.refused("risk", "the plan names a high-risk path")
        with self.subTest("a decision"):
            path = os.path.join(self.tmp, "blocks.md")
            ws.write_text(path, QUESTION)
            self.assertEqual(run_cli("questions", "record", "--file", path)[0], 6)
            self.ok("questions", "answer", "Q1", "--text", "Change `src/auth.py` too.")
            self.assertIn("the decisions names a high-risk path", self.why("risk"))

    def test_bar_paths(self) -> None:
        self.write("docs/guide.md", "guide\n")
        self.commit_all("docs")
        for name, plan, said in (
            ("an empty list", "# Plan\n\n## Proposed Change\nWords.\n", "lists no file"),
            ("a directory", plan_of("src/app.py", "docs/"), "is a directory"),
            ("a glob", plan_of("src/*.py"), "is a glob"),
            ("a problem", plan_of("src/app.py", "../x.py"), "not a repository-relative path"),
            ("a short name", plan_of("src/app.py", "helper.py"), "names no file"),
            ("a config file", plan_of("src/app.py", CONFIG), "the plan changes src/config.py"),
        ):
            with self.subTest(name):
                self.designed_anew(plan)
                self.refused("paths", said)

    def test_bar_paths_sources(self) -> None:
        fenced = PLAN + "```\n%s\n```\n" % CONFIG
        block = "```yaml\nunits:\n  - name: a\n    kind: feature\n    files: [%s]\n```\n" % CONFIG
        unit = PLAN + "\n## Units\n" + block + "\n## Implementation Steps\n### Unit: a\n1. Do it.\n"
        for name, plan in (("a fence", fenced), ("a unit", unit)):
            with self.subTest(name):
                self.designed_anew(plan)
                self.refused("paths", "the plan changes src/config.py")

    def test_bar_paths_working_tree(self) -> None:
        with self.subTest("an edit an earlier run left"):
            self.write(CONFIG, "LIMIT = 9\n")
            self.designed(PLAN)
            self.refused("paths", "the working tree already changes src/config.py")
            self.git("checkout", "--", ".")
            self.assertEqual(self.why("paths"), "")
        with self.subTest("an edit committed since `start`"):
            self.write(CONFIG, "LIMIT = 9\n")
            self.git("commit", "-qam", "committed meanwhile")
            self.refused("paths", "the working tree already changes src/config.py")
            self.git("revert", "--no-edit", "HEAD")
            self.assertEqual(self.why("paths"), "")
        with self.subTest("a tree git cannot list"):
            self.write("nested/b.py", "b\n")
            self.git("init", "-q", "nested")
            self.assertIn("could not list", self.why("paths"))

    def test_bar_paths_skips_prose(self) -> None:
        self.designed(PLAN + "  - `load_config` stays as it is\n")
        self.assertEqual(self.why("paths"), "")
        self.delegated()

    def test_bar_instructions(self) -> None:
        self.designed(PLAN)
        self.assertEqual(self.why("instructions"), "")

        def plan(tail: str) -> None:
            ws.write_text(self.workspace().plan_path, PLAN + "\n" + tail + "\n")

        marker = 'Overrides-instruction: implementer — "Use tabs"'
        for name, tail, said in (
            ("a marker", "## Decisions\n- " + marker, "overrides an instruction"),
            ("a fenced marker", "```\n%s\n```" % marker.upper(), "overrides an instruction"),
            ("a CLAUDE.md line", "## Decisions\n- Not what CLAUDE.md says: tabs.", "claude.md"),
            ("an AGENTS.md line", "## Decisions\n- Leave docs/AGENTS.md aside.", "agents.md"),
            ("a setting", "## Decisions\n- Set instructions.reviewers later.", "`instructions.` setting"),
            ("a fenced line", "## Decisions\n```\nCLAUDE.md is old\n```", "claude.md"),
            ("a second section", "## Decisions\n- None.\n\n## Decisions\n- claude.md", "claude.md"),
            ("a numbered title", "## 5. Decisions\n- claude.md", "claude.md"),
            ("a number of two parts", "### 5.1 Decisions\n- claude.md", "claude.md"),
            ("a lower-case title", "## decisions\n- claude.md", "claude.md"),
            ("a colon", "## Decisions:\n- claude.md", "claude.md"),
            ("level 3", "### Decisions\n- claude.md", "claude.md"),
            ("level 4", "#### Decisions\n- claude.md", "claude.md"),
            ("a fenced section", "```\n## Decisions\n- claude.md\n```", "claude.md"),
            ("after a fenced comment", "## Decisions\n```\n# x\n```\n- claude.md", "claude.md"),
            ("below a deeper one", "### Decisions\n- None.\n## Decisions\n### A\n- claude.md", "claude.md"),
        ):
            with self.subTest(name):
                plan(tail)
                self.assertIn(said, self.why("instructions"))
        with self.subTest("named outside Decisions"):
            plan("## Notes\nCLAUDE.md asks for tabs, and they are used.")
            self.assertEqual(self.why("instructions"), "")
            plan("### Decisions\n- None.\n\n### Notes on decisions\nCLAUDE.md asks for tabs.")
            self.assertEqual(self.why("instructions"), "")
        with self.subTest("through the command"):
            self.designed_anew(PLAN + "\n## Decisions\n- Not what CLAUDE.md says: tabs.\n")
            self.refused("instructions", "claude.md")
        with self.subTest("unreadable sources"):
            ws.write_text(instructions.frozen_path(self.workspace()), "{")
            self.assertIn("cannot be read", self.why("instructions"))

    def test_bar_approver(self) -> None:
        good = approver.Answer("approve", dict.fromkeys(approver.SCORES, 4), [], "Fine.")
        self.assertTrue(delegation.approver_condition(stage_runner.JudgeRun(good, "")).ok)
        for answer, error, said in (
            (None, "timed out", "gave no answer: timed out"),
            (good._replace(verdict="human"), "", "leaves it to the human: Fine."),
            (good._replace(scores=dict(good.scores, tests=3)), "", "tests 3"),
            (good._replace(unresolved=["Which?"]), "", "Which?"),
        ):
            with self.subTest(said=said):
                row = delegation.approver_condition(stage_runner.JudgeRun(answer, error))
                self.assertEqual((row.name, row.ok), ("approver", False))
                self.assertIn(said, row.why)

    def test_no_run_when_bar_fails(self) -> None:
        self.designed(PLAN)
        self.write(CONFIG, "LIMIT = 9\n")
        self.refused("paths", "src/config.py")
        self.assertEqual((self.asked(), self.charged(), self.events("approver")), (0, 0, []))
        attempt = approval_mod.attempt_of(self.state(), approval_mod.read_plan(self.workspace())[1])
        self.assertIs(attempt["launched"], False)
        # Nothing was spent, so the same plan may still be asked about.
        self.git("checkout", "--", ".")
        self.delegated()

    def test_a_skipped_review_is_never_delegated(self) -> None:
        def level(name: str) -> None:
            self.configure(
                tests={"commands": [list(command) for command in self.COMMANDS]},
                gates={"level": name},
                review={"design": {"enabled": False, "max_iterations": 2}},
            )

        # The setting is recorded at ``start``, so this needs a workflow of its own.
        own = ws.Workspace(self.project, workflow="skipped")
        os.environ["DEV_ORCHESTRA2_WORKFLOW"] = own.workflow
        with mock.patch.object(type(self), "workspace", lambda _self: own):
            level("C")
            self.start()
            self.reply("architect", PLAN)
            self.ok("design")
            self.assertEqual(self.proposed()[0], "design approve")
            for name in ("A", "B"):
                with self.subTest(level=name):
                    level(name)
                    self.refused_untouched(2, "design", "delegate")
            level("C")
            why = "the design review was skipped by review.design.enabled: false (config.yaml)"
            self.refused("reviewed", why)
            self.assertEqual(self.left(), {"reviewed": why}, "nothing else is wrong with the plan")
            self.assertEqual(self.proposed()[0], "design approve")
            self.assertEqual((self.asked(), self.charged()), (0, 0))

    def test_a_rule_that_raises_is_a_failed_condition(self) -> None:
        self.designed(PLAN)
        with mock.patch.object(delegation, "changed_since_head", mock.Mock(side_effect=OSError("gone"))):
            self.refused("paths", "cannot be told: gone")


if __name__ == "__main__":
    unittest.main()
