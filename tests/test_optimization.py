"""Which paths make a change risky, and the lists of changed paths that is judged from.

A small and dangerous change is the shape most authorisation bugs arrive in,
so the patterns err towards matching, and a snapshot has to name every path a
change touches: the deleted ones, both names of a rename, the withheld ones.

What 1.x decided from them -- the gate, the reduced panel, the conditional and
the re-review seats -- is not in 2.0, where the cast says who reviews (#470).
"""

from __future__ import annotations

import ast
import os
import unittest

from helpers import IsolatedCase, has_git

from orchestra import config as config_mod
from orchestra import optimization as opt
from orchestra import review_snapshot
from orchestra import workspace as ws

# --------------------------------------------------------------------------- risk


class TestHighRiskPaths(unittest.TestCase):
    def test_the_usual_suspects_are_caught(self):
        for path in (
            "app/controllers/auth_controller.rb",
            "src/login.tsx",
            "lib/session_store.py",
            "app/policies/order_policy.rb",
            "config/secrets.yml",
            ".env.production",
            "billing/checkout.go",
            "db/migrate/003_drop_orders.rb",
            "db/schema.rb",
            "queries/report.sql",
            "Dockerfile",
            "infra/main.tf",
            ".github/workflows/release.yml",
        ):
            self.assertTrue(opt.high_risk_matches([path], opt.DEFAULT_HIGH_RISK_PATHS), path)

    def test_ordinary_code_is_not(self):
        for path in ("app/models/order.rb", "src/utils/format.ts", "tests/test_math.py"):
            self.assertFalse(opt.high_risk_matches([path], opt.DEFAULT_HIGH_RISK_PATHS), path)

    def test_it_over_matches_on_purpose(self):
        """`authors_controller.rb` is not an auth file, and matching it costs
        one extra reviewer. Missing `auth_controller.rb` costs an
        authorisation bug. The patterns err in the cheap direction."""
        self.assertTrue(opt.high_risk_matches(["app/authors_controller.rb"], ["*auth*"]))

    def test_the_match_names_the_file_and_the_pattern(self):
        hits = opt.high_risk_matches(["db/migrate/1.rb"], opt.DEFAULT_HIGH_RISK_PATHS)
        self.assertEqual(hits[0][0], "db/migrate/1.rb")
        self.assertTrue(hits[0][1])

    def test_one_file_is_reported_once_however_many_patterns_it_hits(self):
        hits = opt.high_risk_matches(["auth/session.sql"], opt.DEFAULT_HIGH_RISK_PATHS)
        self.assertEqual(len(hits), 1)

    def test_a_windows_path_is_matched_like_a_posix_one(self):
        """Snapshot metadata is written on whatever platform took it, and a
        review must not be careful on Linux and careless on Windows."""
        self.assertTrue(opt.high_risk_matches(["db\\migrate\\1.rb"], opt.DEFAULT_HIGH_RISK_PATHS))

    def test_junk_in_the_pattern_list_is_skipped(self):
        # Entries that are not patterns, on purpose: a hand-edited config can hold them.
        self.assertTrue(opt.high_risk_matches(["auth.py"], [None, "", 7, "*auth*"]))  # pyright: ignore[reportArgumentType]

    def test_an_empty_pattern_list_matches_nothing(self):
        self.assertFalse(opt.high_risk_matches(["db/migrate/1.rb"], []))

    def test_watched_paths_are_matched_literally_and_leave_the_settings_alone(self):
        settings = {"high_risk_paths": ["*auth*"], "extra_high_risk_paths": ["*.tf"]}
        patterns = opt.risk_patterns(settings, ["docs/ai/[review].md"])
        self.assertEqual(patterns, ["*auth*", "*.tf", "docs/ai/[[]review].md"])
        self.assertEqual(settings["extra_high_risk_paths"], ["*.tf"])
        self.assertTrue(opt.high_risk_matches(["docs/ai/[review].md"], patterns))
        self.assertFalse(opt.high_risk_matches(["docs/ai/r.md"], patterns))
        self.assertEqual(opt.risk_patterns(settings), ["*auth*", "*.tf"])


class TestPatternsNeedBothForms(unittest.TestCase):
    """``fnmatch`` has no ``**``, and a pattern containing a slash is matched
    against the whole path, so a nested-only pattern misses the root."""

    def test_deployment_directories_are_caught_at_the_repository_root(self):
        for path in ("k8s/service.yaml", "deploy/production.yaml", ".github/workflows/ci.yml"):
            self.assertTrue(opt.high_risk_matches([path], opt.DEFAULT_HIGH_RISK_PATHS), path)

    def test_and_still_caught_when_nested(self):
        for path in ("infra/k8s/svc.yaml", "ops/deploy/prod.yaml", "sub/.github/workflows/ci.yml"):
            self.assertTrue(opt.high_risk_matches([path], opt.DEFAULT_HIGH_RISK_PATHS), path)


class TestTheReviewedFileList(unittest.TestCase):
    """Built from git's own listing rather than from the diff text.

    A mode-only change is the clearest case and the one that cannot be
    tested end to end: `git update-index --chmod` stages a mode, while
    `git diff HEAD` reads the working tree, and whether the two disagree
    depends on `core.filemode` -- which is false on Windows and true
    elsewhere. So the rule is tested against the record git produces.
    """

    def reviewed(self, tracked, withheld=(), suppressed=(), untracked=()):
        return review_snapshot._reviewed_files(tracked, withheld, suppressed, untracked)

    def test_a_mode_only_change_is_counted(self):
        """`0\t0\trun.sh`: git reports it, and the diff for it is `old mode` /
        `new mode` with no `+++` header to find."""
        self.assertEqual(self.reviewed([{"path": "run.sh", "added": 0, "deleted": 0}]), ["run.sh"])

    def test_a_binary_change_is_counted(self):
        """`-\t-\tlogo.png`: no counts, and "Binary files ... differ" for a body."""
        entry = {"path": "logo.png", "added": None, "deleted": None}
        self.assertEqual(self.reviewed([entry]), ["logo.png"])

    def test_a_withheld_file_is_left_out(self):
        tracked = [{"path": "app.py"}, {"path": "yarn.lock", "pattern": "*.lock"}]
        self.assertEqual(self.reviewed(tracked, withheld=[{"path": "yarn.lock"}]), ["app.py"])

    def test_something_not_under_review_is_left_out(self):
        tracked = [{"path": "app.py"}, {"path": ".dev-orchestra.yaml"}]
        self.assertEqual(self.reviewed(tracked, suppressed=[".dev-orchestra.yaml"]), ["app.py"])

    def test_untracked_files_are_added_back(self):
        """They are diffed separately, by name; git's listing of tracked
        changes cannot know about them."""
        self.assertEqual(self.reviewed([{"path": "app.py"}], untracked=["new.py"]), ["app.py", "new.py"])

    def test_a_path_is_listed_once(self):
        tracked = [{"path": "app.py"}, {"path": "app.py"}]
        self.assertEqual(self.reviewed(tracked, untracked=["app.py"]), ["app.py"])


class TestLevels(unittest.TestCase):
    def test_unknown_levels_fall_back_to_the_middle(self):
        for value in ("", None, "fast", 7, "QUALITY "):
            self.assertIn(opt.normalise_level(value), opt.LEVELS)
        self.assertEqual(opt.normalise_level("nonsense"), opt.DEFAULT_LEVEL)

    def test_a_level_is_read_case_insensitively(self):
        self.assertEqual(opt.normalise_level(" Quality "), "quality")


# --------------------------------------------------------------------------- cap


class TestTheFindingsCap(unittest.TestCase):
    def test_the_cap_is_the_setting_or_its_default(self):
        self.assertEqual(config_mod.default_config()["review"]["max_findings"], 6)
        for value, cap in ((3, 3), (0, 0), (None, 6), ("3", 6), (-1, 6)):
            with self.subTest(value=value):
                self.assertEqual(opt.findings_cap({"max_findings": value}), cap)
        self.assertEqual(opt.findings_cap({}), 6)


# --------------------------------------------------------------------------- config


class TestConfiguration(IsolatedCase):
    def check(self, section):
        data = config_mod.default_config()
        data["optimization"].update(section)
        return config_mod.validate(data)

    def test_high_risk_paths_must_be_a_list_of_strings(self):
        self.assertTrue(any("high_risk_paths" in p for p in self.check({"high_risk_paths": "*auth*"})))
        self.assertTrue(any("high_risk_paths[0]" in p for p in self.check({"high_risk_paths": [""]})))

    def test_an_empty_high_risk_list_is_allowed(self):
        """Someone whose paths this list cannot describe can replace it; the
        escalation itself is what they cannot switch off."""
        self.assertEqual(self.check({"high_risk_paths": []}), [])

    def test_a_non_mapping_section_is_rejected(self):
        data = config_mod.default_config()
        data["optimization"] = []
        self.assertTrue(any("optimization" in p for p in config_mod.validate(data)))


class TestRecordedStages(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()
        self.workspace.ensure()

    def test_nothing_recorded_reads_as_the_empty_string(self):
        self.assertEqual(self.workspace.last_status("test"), "")

    def test_the_most_recent_record_wins(self):
        self.workspace.record_event("test", "failed")
        self.workspace.record_event("test", "ok")
        self.assertEqual(self.workspace.last_status("test"), "ok")

    def test_another_stage_does_not_answer_for_test(self):
        self.workspace.record_event("implementer", "failed")
        self.assertEqual(self.workspace.last_status("test"), "")


class TestRecordingATestResult(IsolatedCase):
    """A test result is recorded as it happened, whoever records it."""

    def events(self):
        return self.cli_workspace().read_state().get("events") or []

    def test_no_caller_can_overwrite_the_event_itself(self):
        """Refused where the entry is built, not only by `state record`."""
        for key in ws.RESERVED_EVENT_FIELDS:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    ws.new_event("test", "failed", {key: "ok"})
                with self.assertRaises(ValueError):
                    self.cli_workspace().record_event("test", "failed", {key: "ok"})
        self.assertEqual(self.events(), [])


# --------------------------------------------------------------------------- the snapshot


@unittest.skipUnless(has_git(), "git is required")
class TestWhatTheSnapshotReportsAsChanged(IsolatedCase):
    """The lists the risk check and the size threshold are computed from."""

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app/auth.py", "def check():\n    return True\n")
        self.write("app/main.py", "x = 1\n")
        self.commit_all("init")
        self.workspace = self.cli_workspace()

    def snapshot(self):
        from orchestra import review as review_mod

        return review_mod.create_snapshot(self.workspace)

    def test_a_deleted_file_is_reported_as_changed(self):
        """Its `+++` side is /dev/null, so reading only that side lost it --
        and deleting an auth file is not a smaller change than editing one."""
        os.unlink(os.path.join(self.project, "app/auth.py"))
        meta = self.snapshot()
        self.assertIn("app/auth.py", meta["files"])
        self.assertIn("app/auth.py", meta["changed_paths"])

    def test_deleting_a_high_risk_file_still_escalates(self):
        os.unlink(os.path.join(self.project, "app/auth.py"))
        meta = self.snapshot()
        hits = opt.high_risk_matches(meta["changed_paths"], opt.DEFAULT_HIGH_RISK_PATHS)
        self.assertEqual([path for path, _pattern in hits], ["app/auth.py"])

    def test_a_rename_reports_both_names(self):
        """The diff only carries where the file landed. A file renamed away
        from `auth.py` was an auth file until this commit."""
        self.git("mv", "app/auth.py", "app/helper.py")
        meta = self.snapshot()
        self.assertIn("app/helper.py", meta["changed_paths"])
        self.assertIn("app/auth.py", meta["changed_paths"])

    def test_a_binary_file_is_counted(self):
        """Git prints "Binary files a/x and b/x differ" and no `+++` header,
        so reading the list out of the diff text missed it -- and a change to
        three images and one source file counted as one file, small enough for
        a reduced panel."""
        with open(os.path.join(self.project, "logo.png"), "wb") as handle:
            handle.write(b"\x00\x01original")
        self.commit_all("image")
        with open(os.path.join(self.project, "logo.png"), "wb") as handle:
            handle.write(b"\x00\x09changed")
        meta = self.snapshot()
        self.assertIn("logo.png", meta["files"])
        self.assertIn("logo.png", meta["changed_paths"])

    def test_an_untracked_file_is_still_counted(self):
        """It is diffed separately, by name; git's listing of tracked changes
        cannot know about it."""
        self.write("brand_new.py", "x = 1\n")
        meta = self.snapshot()
        self.assertIn("brand_new.py", meta["files"])

    def test_the_orchestrators_own_files_are_not_counted(self):
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.write("app/main.py", "x = 2\n")
        meta = self.snapshot()
        self.assertNotIn(".dev-orchestra.yaml", meta["files"])
        self.assertIn("app/main.py", meta["files"])

    def test_a_withheld_file_is_in_the_paths_but_not_in_the_files(self):
        self.write("yarn.lock", "dep 1.0\n")
        self.commit_all("lock")
        self.write("yarn.lock", "dep 2.0\n")
        self.write("app/main.py", "x = 2\n")
        meta = self.snapshot()
        self.assertIn("yarn.lock", meta["changed_paths"])
        self.assertNotIn("yarn.lock", meta["files"])

    def test_the_membership_list_holds_reviewed_withheld_and_renamed_paths(self):
        self.write("yarn.lock", "dep 1.0\n")
        self.commit_all("lock")
        self.write("yarn.lock", "dep 2.0\n")
        self.git("mv", "app/auth.py", "app/helper.py")
        self.write("app/main.py", "x = 2\n")
        meta = self.snapshot()
        for name in ("app/main.py", "yarn.lock", "app/helper.py", "app/auth.py"):
            self.assertIn(name, meta["condition_paths"], name)

    def test_on_a_first_round_the_membership_list_is_the_whole_change(self):
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.git("add", ".dev-orchestra.yaml")
        self.git("commit", "-qm", "config")
        self.write(".dev-orchestra.yaml", "version: 1\n# touched\n")
        self.write("app/main.py", "x = 2\n")
        meta = self.snapshot()
        self.assertEqual(meta["condition_paths"], meta["changed_paths"])


@unittest.skipUnless(has_git(), "git is required")
class TestSnapshotLineCounts(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "a = 1\nb = 2\nc = 3\n")
        self.commit_all("init")
        self.workspace = self.cli_workspace()

    def test_the_snapshot_counts_what_the_reviewer_will_see(self):
        self.write("app.py", "a = 1\nb = 9\nc = 3\nd = 4\n")
        meta = __import__("orchestra.review", fromlist=["x"]).create_snapshot(self.workspace)
        self.assertEqual(meta["lines_added"], 2)
        self.assertEqual(meta["lines_deleted"], 1)

    def test_content_that_looks_like_a_header_is_still_counted(self):
        """A deleted `---` arrives as `----` and an added `++x` as `+++x`.
        Matching on those undercounts the change, and the count decides
        whether it is small enough for a single reviewer."""
        self.write("doc.md", "---\ntitle: x\n---\nbody\n")
        self.commit_all("doc")
        self.write("doc.md", "body\n")
        self.write("counter.c", "++i;\n+++j;\n")
        meta = __import__("orchestra.review", fromlist=["x"]).create_snapshot(self.workspace)
        self.assertEqual(meta["lines_deleted"], 3)
        self.assertEqual(meta["lines_added"], 2)

    def test_a_withheld_file_contributes_no_lines(self):
        """A lockfile bump would otherwise make every dependency update look
        like a large change, when none of it is being reviewed."""
        self.write("yarn.lock", "\n".join("dep%d 1.0" % i for i in range(400)) + "\n")
        self.commit_all("lock")
        self.write("yarn.lock", "\n".join("dep%d 2.0" % i for i in range(400)) + "\n")
        self.write("app.py", "a = 1\nb = 2\nc = 4\n")
        meta = __import__("orchestra.review", fromlist=["x"]).create_snapshot(self.workspace)
        self.assertTrue(meta["withheld"])
        self.assertLess(meta["lines_added"], 10)


# --------------------------------------------------------------------------- what the module holds


#: What ``optimization`` defines, so what nothing uses is not added back unseen.
DECISION_NAMES = {
    # Constants.
    "LEVELS",
    "DEFAULT_LEVEL",
    "MAX_FINDINGS_BY_LEVEL",
    "DEFAULT_HIGH_RISK_PATHS",
    "HIGH_RISK_SLOT",
    "USUAL_SLOT",
    "DEFAULT_SECURITY_PATHS",
    "DEFAULT_ARCHITECTURE_PATHS",
    "DOC_SUFFIXES",
    "DESIGN_LARGE_PLAN_FILES",
    "DESIGN_DOCS_PREFIXES",
    "DESIGN_TESTS_PREFIXES",
    "_GLOB_CHARS",
    "_EXTENSION_RE",
    # Functions and classes.
    "normalise_level",
    "high_risk_matches",
    "risk_patterns",
    "security_patterns",
    "architecture_patterns",
    "_patterns",
    "_and_more",
    # Role relevance.
    "Evidence",
    "is_doc",
    "_top_dirs",
    "_matches",
    "_hit_reason",
    "_security_needed",
    "_test_needed",
    "_architecture_needed",
    "rule_answer",
    "code_evidence",
    "_plan_path",
    "_has_extension",
    "_risk_candidates",
    "_folded_patterns",
    "token_matches",
    "PlanFiles",
    "plan_files",
    "_judge_entries",
    "findings_cap",
    "_positive",
}


def _parsed(module):
    with open(module.__file__, encoding="utf-8") as handle:
        return ast.parse(handle.read())


def _top_level_names(module):
    """Every name a module's own top level defines, its imports aside."""
    names = set()
    for node in _parsed(module).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _imported_names(module):
    """Every module and name a module imports, at any depth."""
    imported = set()
    for node in ast.walk(_parsed(module)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(alias.name for alias in node.names)
    return imported


class TestTheSplit(unittest.TestCase):
    """``optimization`` decides. The report and the design round, which were
    built on it, stayed on 1.x (#461); the deciding half never needed them."""

    def test_the_deciding_half_stands_alone(self):
        self.assertEqual(len(DECISION_NAMES), 41)
        self.assertEqual(_top_level_names(opt), DECISION_NAMES)
        imported = _imported_names(opt)
        self.assertFalse([name for name in imported if "optimization_report" in name], imported)
        self.assertFalse([name for name in imported if "optimization_design" in name], imported)


if __name__ == "__main__":
    unittest.main()
