"""Spending less on a review, without spending less on the wrong review.

Three savings hang off ``optimization.level``: not reviewing a tree whose
tests are recorded as failing, giving a small change one reviewer instead of
the panel, and asking each reviewer for fewer findings.

All three are ways of doing less, so every test here is really about the
limits on doing less. The gate must tell "the tests failed" from "nobody said"
-- refusing on the second would break every workflow that never wrote the
result down. The reduced panel must not fire on a change that is small and
dangerous, which is the shape most authorisation bugs arrive in. And the
escalation that protects both has to be visible, or a review that quietly did
half the work reads exactly like one that did all of it.
"""

from __future__ import annotations

import ast
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Optional

from helpers import IsolatedCase, has_git, run_cli

from orchestrator import cli, optimization_render, review_snapshot, round_progress
from orchestrator import config as config_mod
from orchestrator import ledger as ledger_mod
from orchestrator import optimization as opt
from orchestrator import optimization_design as opt_design
from orchestrator import optimization_report as opt_report
from orchestrator import review as review_mod
from orchestrator import workspace as ws

FINDING = """## Finding
- Severity: high
- File: app.py
- Line: 2
- Category: correctness
- Problem: subtraction where addition was intended
- Impact: every caller gets the wrong total
- Evidence: return a - b
- Fix: restore the addition
"""


def decide(paths=("app.py",), lines=10, test_status="", reviewers=2, reviewed_files=None, **overrides):
    settings = dict(config_mod.default_config()["optimization"])
    review = dict(config_mod.default_config()["review"])
    for key, value in overrides.items():
        (review if key in review else settings)[key] = value
    return opt.decide(
        settings,
        review,
        list(paths),
        lines,
        test_status,
        reviewers,
        reviewed_files=reviewed_files,
    )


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

    def test_decide_counts_a_watched_path(self):
        settings = dict(config_mod.default_config()["optimization"])
        review = dict(config_mod.default_config()["review"])
        plain = opt.decide(settings, review, ["docs/ai/r.md"], 1, "ok", 2)
        self.assertFalse(plain.high_risk)
        plan = opt.decide(settings, review, ["docs/ai/r.md"], 1, "ok", 2, literal_paths=["docs/ai/r.md"])
        self.assertEqual(plan.high_risk, [("docs/ai/r.md", "docs/ai/r.md")])
        self.assertNotIn("docs/ai/r.md", settings.get("extra_high_risk_paths") or [])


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


class TestWhatIsJudgedAndWhatIsMeasured(unittest.TestCase):
    """Risk is judged from every path the change touches. Size is measured
    from the files a reviewer is actually shown. Using one list for both
    made a small change look big, or a dangerous one look safe."""

    def test_a_withheld_file_does_not_spend_the_file_budget(self):
        """A one-line fix beside a lockfile bump is a two-line review. The
        line count already excluded the lockfile; the file count did not."""
        plan = decide(
            paths=["app.py", "yarn.lock", "package-lock.json"],
            lines=4,
            level="aggressive",
            reviewed_files=1,
        )
        self.assertEqual(plan.reviewer_limit, 1)
        self.assertEqual(plan.files, 1)

    def test_a_withheld_file_is_still_judged_for_risk(self):
        """Withheld means its diff is not sent, not that it is harmless."""
        plan = decide(paths=["app.py", ".env"], lines=4, level="aggressive", reviewed_files=1)
        self.assertIsNone(plan.reviewer_limit)
        self.assertEqual(plan.level, "quality")

    def test_without_a_reviewed_count_the_path_list_is_used(self):
        paths = ["f%d.py" % index for index in range(9)]
        plan = decide(paths=paths, lines=4, level="aggressive")
        self.assertIsNone(plan.reviewer_limit)


class TestLevels(unittest.TestCase):
    def test_unknown_levels_fall_back_to_the_middle(self):
        for value in ("", None, "fast", 7, "QUALITY "):
            self.assertIn(opt.normalise_level(value), opt.LEVELS)
        self.assertEqual(opt.normalise_level("nonsense"), opt.DEFAULT_LEVEL)

    def test_a_level_is_read_case_insensitively(self):
        self.assertEqual(opt.normalise_level(" Quality "), "quality")

    def test_at_least_only_ever_raises(self):
        self.assertEqual(opt.at_least("aggressive", "quality"), "quality")
        self.assertEqual(opt.at_least("quality", "balanced"), "quality")


# --------------------------------------------------------------------------- the gate


class TestTheGate(unittest.TestCase):
    def test_nothing_recorded_warns_but_runs(self):
        """The whole reason the default can ship on: a workflow that never
        wrote a test result down keeps working, and is told how to opt in."""
        plan = decide(test_status="")
        self.assertEqual(plan.gate, opt.GATE_WARN)
        self.assertIn("state record test ok", plan.gate_note())

    def test_quality_never_gates(self):
        """`quality` means never skip a review to save money -- including the
        review of a red tree, where a reviewer may be how you find out why."""
        self.assertEqual(decide(test_status="failed", level="quality").gate, opt.GATE_ALLOW)
        self.assertEqual(decide(test_status="", level="quality").gate, opt.GATE_ALLOW)

    def test_the_words_for_failure_are_not_only_failed(self):
        for status in ("failed", "FAILED", "fail", "error", "red"):
            self.assertEqual(decide(test_status=status).gate, opt.GATE_REFUSE, status)

    def test_an_unrecognised_status_is_treated_as_recorded_not_as_failure(self):
        """A status this code has never heard of was still written by someone
        who ran something. Refusing on it would punish a vocabulary mismatch."""
        self.assertEqual(decide(test_status="partial").gate, opt.GATE_ALLOW)

    def test_the_refusal_says_how_to_get_past_it(self):
        note = decide(test_status="failed").gate_note()
        self.assertIn("--force", note)


# --------------------------------------------------------------------------- panel


class TestReducingThePanel(unittest.TestCase):
    def test_a_small_change_gets_one_reviewer_under_aggressive(self):
        self.assertEqual(decide(paths=["a.py"], lines=10, level="aggressive").reviewer_limit, 1)

    def test_balanced_reduces_a_small_low_risk_change_too(self):
        """Restricting this to `aggressive` made it unreachable exactly where
        it was needed: a high-risk hit escalates to `quality`, and `quality` is
        not `aggressive`, so in a repository where `*.tf` matches on most
        rounds the dial could not fire at all. Measured over eleven real rounds
        at `balanced`: reduced zero times."""
        self.assertEqual(decide(paths=["a.py"], lines=1, level="balanced").reviewer_limit, 1)

    def test_quality_never_reduces_the_panel(self):
        """`quality` is the level that means "spend what it takes"."""
        self.assertIsNone(decide(paths=["a.py"], lines=1, level="quality").reviewer_limit)

    def test_a_small_high_risk_change_keeps_the_panel(self):
        """What actually stops a reduction, and the reason it is safe to let
        `balanced` reduce at all: risk, not size."""
        plan = decide(paths=["app/auth.py"], lines=1, level="balanced")
        self.assertIsNone(plan.reviewer_limit)
        self.assertEqual(plan.level, "quality")

    def test_too_many_files_keeps_the_panel(self):
        paths = ["f%d.py" % index for index in range(9)]
        plan = decide(paths=paths, lines=9, level="aggressive")
        self.assertIsNone(plan.reviewer_limit)

    def test_too_many_lines_keeps_the_panel(self):
        self.assertIsNone(decide(paths=["a.py"], lines=500, level="aggressive").reviewer_limit)

    def test_a_small_dangerous_change_keeps_the_panel(self):
        """One line in an auth file is the shape an authorisation bug arrives
        in. Size is exactly the wrong test for it."""
        plan = decide(paths=["app/auth.py"], lines=1, level="aggressive")
        self.assertIsNone(plan.reviewer_limit)
        self.assertEqual(plan.level, "quality")
        self.assertTrue(plan.escalated)

    def test_a_single_reviewer_panel_is_left_alone(self):
        self.assertIsNone(decide(paths=["a.py"], lines=1, level="aggressive", reviewers=1).reviewer_limit)

    def test_the_thresholds_are_configurable(self):
        plan = decide(
            paths=["a.py", "b.py", "c.py"],
            lines=300,
            level="aggressive",
            low_risk_max_files=5,
            low_risk_max_lines=400,
        )
        self.assertEqual(plan.reviewer_limit, 1)

    def test_a_nonsense_threshold_falls_back_to_the_default(self):
        plan = decide(paths=["a.py"], lines=10, level="aggressive", low_risk_max_files="two")
        self.assertEqual(plan.reviewer_limit, 1)

    def test_the_note_says_what_it_measured(self):
        note = decide(paths=["a.py"], lines=10, level="aggressive").reviewer_note()
        self.assertIn("1 file(s)", note)
        self.assertIn("10 line(s)", note)


class TestChoosingWhoStays(unittest.TestCase):
    def panel(self, *roles):
        return [{"id": "r%d" % i, "role": role} for i, role in enumerate(roles)]

    def test_a_general_reviewer_is_kept_over_a_specialist(self):
        """A lone security reviewer reports no correctness bugs: it was told
        not to look for them."""
        kept = opt.choose_reviewers(self.panel("security", "general"), 1)
        self.assertEqual([r["role"] for r in kept], ["general"])

    def test_configuration_order_decides_among_equals(self):
        kept = opt.choose_reviewers(self.panel("general", "general"), 1)
        self.assertEqual([r["id"] for r in kept], ["r0"])

    def test_with_no_general_reviewer_the_first_configured_one_stays(self):
        kept = opt.choose_reviewers(self.panel("security", "performance"), 1)
        self.assertEqual([r["id"] for r in kept], ["r0"])

    def test_a_limit_at_or_above_the_panel_changes_nothing(self):
        panel = self.panel("security", "general")
        self.assertEqual(opt.choose_reviewers(panel, 2), panel)
        self.assertEqual(opt.choose_reviewers(panel, None), panel)

    def test_the_kept_reviewers_stay_in_configuration_order(self):
        kept = opt.choose_reviewers(self.panel("security", "general", "general"), 2)
        self.assertEqual([r["id"] for r in kept], ["r1", "r2"])


# --------------------------------------------------------------------------- cap


class TestTheFindingsCap(unittest.TestCase):
    def test_each_level_asks_for_a_different_number(self):
        for level in opt.LEVELS:
            self.assertEqual(decide(level=level).max_findings, opt.MAX_FINDINGS_BY_LEVEL[level])

    def test_an_explicit_cap_overrides_the_level(self):
        self.assertEqual(decide(level="aggressive", max_findings=9).max_findings, 9)

    def test_an_explicit_zero_is_honoured_as_no_cap(self):
        """`0` is a decision, not a missing value, and must not read as one."""
        self.assertEqual(decide(level="quality", max_findings=0).max_findings, 0)

    def test_an_escalated_change_gets_the_quality_cap(self):
        self.assertEqual(decide(paths=["auth.py"], level="aggressive").max_findings, 10)


# --------------------------------------------------------------------------- conditional reviewers


GEN = {"id": "gen", "role": "general"}
SEC = {"id": "sec", "role": "security", "when": "high-risk"}


def decide_panel(panel=(GEN, SEC), paths=("app.py",), lines=10, test_status="ok", **keywords):
    settings = dict(config_mod.default_config()["optimization"])
    review = dict(config_mod.default_config()["review"])
    count = len(panel)
    return opt.decide(settings, review, list(paths), lines, test_status, count, panel=list(panel), **keywords)


class TestConditionRecords(unittest.TestCase):
    """One record per conditional reviewer, with the first reason that applies."""

    def records(self, hits=(), **keywords):
        return opt.condition_reviewers([GEN, SEC], list(hits), **keywords)

    def test_nothing_matched_leaves_it_out(self):
        self.assertEqual(
            self.records(),
            [{"id": "sec", "when": "high-risk", "runs": False, "reason": "no high-risk path matched"}],
        )

    def test_a_hit_names_the_path_and_the_pattern(self):
        record = self.records([("auth.py", "*auth*"), ("db/1.sql", "*.sql")])[0]
        self.assertTrue(record["runs"])
        self.assertEqual(record["reason"], "auth.py matches *auth* (and 1 more)")

    def test_a_declaration_adds_it(self):
        self.assertEqual(self.records(declared=True)[0]["reason"], "declared with --high-risk")

    def test_its_own_carried_finding_adds_it_lowest_id_first(self):
        carried = [{"id": "F12", "reported_by": ["sec"]}, {"id": "F3", "reported_by": ["gen", "sec"]}]
        record = self.records(carried=carried)[0]
        self.assertTrue(record["runs"])
        self.assertEqual(record["reason"], "has open accepted finding F3 (and 1 more)")

    def test_another_reviewers_carried_finding_does_not(self):
        self.assertFalse(self.records(carried=[{"id": "F1", "reported_by": ["gen"]}])[0]["runs"])

    def test_only_naming_it_runs_it(self):
        self.assertEqual(self.records(only=True)[0]["reason"], "named by --only")

    def test_the_reasons_are_tried_in_order(self):
        carried = [{"id": "F1", "reported_by": ["sec"]}]

        def reason(**keywords):
            return self.records(**keywords)[0]["reason"]

        everything = {"declared": True, "carried": carried, "only": True}
        self.assertEqual(reason(hits=[("auth.py", "*auth*")], **everything), "auth.py matches *auth*")
        self.assertEqual(reason(**everything), "declared with --high-risk")
        self.assertEqual(reason(carried=carried, only=True), "has open accepted finding F1")

    def test_qualifies_reads_the_record(self):
        left_out = self.records()
        self.assertTrue(opt.qualifies(GEN, left_out))
        self.assertFalse(opt.qualifies(SEC, left_out))
        self.assertTrue(opt.qualifies(SEC, self.records(declared=True)))

    def test_an_unknown_condition_reads_as_always(self):
        self.assertEqual(opt.reviewer_condition({"when": "sometimes"}), "always")
        self.assertEqual(opt.reviewer_condition({"when": " High-Risk"}), "high-risk")


class TestDecidingTheConditionalPanel(unittest.TestCase):
    def test_the_count_is_of_the_reviewers_that_would_run(self):
        """Two configured, one of them left out: one reviewer runs, so there
        is no panel for the low-risk cut to reduce."""
        self.assertEqual(decide(reviewers=2).reviewer_limit, 1)
        plan = decide_panel()
        self.assertIsNone(plan.reviewer_limit)
        self.assertFalse(plan.conditional[0]["runs"])

    def test_the_cut_still_applies_among_the_unconditional_ones(self):
        plan = decide_panel(panel=(GEN, dict(GEN, id="gen2"), SEC))
        self.assertEqual(plan.reviewer_limit, 1)

    def test_a_declaration_moves_membership_and_nothing_else(self):
        """A flag is a claim, not evidence: it must not move the level, and
        with it the gate that lets a red tree through."""
        baseline = decide_panel(test_status="failed")
        declared = decide_panel(test_status="failed", declared=True)
        self.assertEqual(declared.level, baseline.level)
        self.assertEqual(declared.gate, opt.GATE_REFUSE)
        self.assertEqual(declared.max_findings, baseline.max_findings)
        self.assertEqual(declared.high_risk, [])
        self.assertFalse(declared.escalated)
        self.assertTrue(declared.declared)
        self.assertTrue(declared.conditional[0]["runs"])

    def test_a_declaration_keeps_the_panel_whole(self):
        self.assertEqual(decide(reviewers=2).reviewer_limit, 1)
        self.assertIsNone(decide_panel(panel=(GEN, dict(GEN, id="gen2")), declared=True).reviewer_limit)

    def test_a_carried_finding_keeps_the_panel_whole_on_a_small_change(self):
        """It does not move the level, so at `balanced` the cut would drop the
        very reviewer that just qualified."""
        plan = decide_panel(carried=[{"id": "F1", "reported_by": ["sec"]}])
        self.assertEqual(plan.level, "balanced")
        self.assertIsNone(plan.reviewer_limit)
        self.assertEqual(plan.conditional[0]["reason"], "has open accepted finding F1")

    def test_a_high_risk_path_adds_it_at_quality(self):
        plan = decide_panel(paths=["auth.py"])
        self.assertEqual(plan.level, "quality")
        self.assertTrue(plan.conditional[0]["runs"])

    def test_an_extra_pattern_escalates_like_any_other(self):
        settings = dict(config_mod.default_config()["optimization"], extra_high_risk_paths=["*/providers/*"])
        review = dict(config_mod.default_config()["review"])
        plan = opt.decide(settings, review, ["lib/providers/x.py"], 1, "failed", 2, panel=[GEN, SEC])
        self.assertEqual(plan.level, "quality")
        self.assertEqual(plan.gate, opt.GATE_ALLOW)
        self.assertEqual(plan.high_risk, [("lib/providers/x.py", "*/providers/*")])

    def test_the_decisions_are_recorded_and_worded(self):
        plan = decide_panel()
        self.assertEqual(plan.to_dict()["conditional"], plan.conditional)
        self.assertIs(plan.to_dict()["declared"], False)
        left_out = plan.conditional_notes()
        self.assertEqual(left_out, ["sec (when: high-risk) left out: no high-risk path matched"])
        added = decide_panel(paths=["auth.py"]).conditional_notes()
        self.assertEqual(added, ["sec (when: high-risk) added: auth.py matches *auth*"])

    def test_without_a_panel_nothing_changes(self):
        """Every caller that passes a count keeps the behaviour it had."""
        plan = decide(reviewers=2)
        self.assertEqual((plan.conditional, plan.declared), ([], False))
        self.assertEqual(plan.to_dict()["conditional"], [])

    def test_a_panel_with_no_conditional_reviewer_decides_as_before(self):
        plan = decide_panel(panel=(GEN, dict(GEN, id="gen2")))
        self.assertEqual(plan.reviewer_limit, 1)
        self.assertEqual(plan.conditional_notes(), [])


class TestTheDefaultPanelsRounds(unittest.TestCase):
    """Who of the built-in panel runs, as ``review run`` picks them."""

    def running(self, paths, lines):
        panel = config_mod.default_config()["reviewers"]
        plan = decide_panel(panel=panel, paths=paths, lines=lines)
        reviewers = [r for r in panel if opt.qualifies(r, plan.conditional)]
        return plan, [r["id"] for r in opt.choose_reviewers(reviewers, plan.reviewer_limit)]

    def test_a_high_risk_change_runs_the_security_seat_on_its_high_risk_model(self):
        plan, ids = self.running(["app/auth.py"], 10)
        self.assertIn(("app/auth.py", "*auth*"), plan.high_risk)
        self.assertIsNone(plan.reviewer_limit)
        security = [r for r in config_mod.default_config()["reviewers"] if r["role"] == "security"]
        self.assertEqual([r["id"] for r in security], ["claude-security"])
        self.assertIn("claude-security", ids)
        seat, switched = opt.risk_model(security[0], bool(plan.high_risk))
        self.assertTrue(switched)
        self.assertEqual(seat["model"], {"family": "opus", "version": "latest"})

    def test_an_ordinary_small_change_keeps_one_general_reviewer(self):
        plan, ids = self.running(["app.py"], 10)
        self.assertFalse(opt.qualifies({"id": "claude-security-2", "when": "high-risk"}, plan.conditional))
        self.assertEqual(ids, ["claude-general"])

    def test_an_ordinary_large_change_runs_the_four_that_always_run(self):
        _plan, ids = self.running(["app.py"], 500)
        self.assertEqual(ids, ["claude-general", "codex-general", "claude-security", "claude-test"])


# --------------------------------------------------------------------------- re-review rounds


SEC_ALWAYS = {"id": "sec2", "role": "security"}
#: A security seat that opted in to its role's relevance rule.
SEC_OPTED = dict(SEC_ALWAYS, relevance="security")
TST = {"id": "tst", "role": "test"}
CARRIED_BY_TST = [{"id": "F5", "reported_by": ["tst", "gen"]}, {"id": "F3", "reported_by": ["tst"]}]
RE_REVIEW_LEFT_OUT = "re-review round: reported no open accepted finding (optimization.narrow_re_reviews)"


def decide_re_review(panel=(GEN, SEC_OPTED, TST), paths=("app.py",), settings=None, **keywords):
    """``decide`` on a small, tested change whose reviewed files are ``paths``."""
    options = dict(config_mod.default_config()["optimization"], **(settings or {}))
    review = dict(config_mod.default_config()["review"])
    return opt.decide(
        options,
        review,
        list(paths),
        10,
        "ok",
        len(panel),
        panel=list(panel),
        reviewed=list(paths),
        **keywords,
    )


def running_ids(panel, plan):
    return [r["id"] for r in panel if opt.qualifies(r, plan.conditional)]


class TestReReviewPanel(unittest.TestCase):
    def test_seats_with_no_open_finding_sit_out_and_carriers_stay(self):
        panel = (GEN, SEC_OPTED, TST)
        plan = decide_re_review(panel, re_review=True, carried=CARRIED_BY_TST)
        self.assertEqual(
            plan.conditional,
            [
                {"id": "sec2", "when": "re-review", "runs": False, "reason": RE_REVIEW_LEFT_OUT},
                {
                    "id": "tst",
                    "when": "re-review",
                    "runs": True,
                    "reason": "has open accepted finding F3 (and 1 more)",
                },
            ],
        )
        self.assertEqual(running_ids(panel, plan), ["gen", "tst"])
        self.assertIsNone(plan.reviewer_limit, "a carried finding keeps the panel whole")

    def test_general_and_conditional_seats_are_not_judged(self):
        panel = (GEN, GEN2, SEC, TST)
        plan = decide_re_review(panel, re_review=True)
        self.assertEqual(
            [(r["id"], r["when"], r["runs"]) for r in plan.conditional],
            [("sec", "high-risk", False), ("tst", "re-review", False)],
        )
        self.assertEqual(running_ids(panel, plan), ["gen", "gen2"])
        self.assertEqual(plan.reviewer_limit, 1, "a seat left out does not keep the panel whole")

    def test_without_re_review_the_round_is_judged_as_before(self):
        plan = decide_re_review((GEN, SEC_ALWAYS, TST), carried=CARRIED_BY_TST)
        self.assertEqual([r["when"] for r in plan.conditional], ["relevance"])
        self.assertEqual(running_ids((GEN, SEC_ALWAYS, TST), plan), ["gen", "sec2", "tst"])

    def test_a_high_risk_hit_a_declaration_or_only_gives_todays_records(self):
        for paths, keywords in (
            (("auth.py",), {}),
            (("app.py",), {"declared": True}),
            (("app.py",), {"only": True}),
        ):
            with self.subTest(paths=paths, **keywords):
                today = decide_re_review(paths=paths, **keywords)
                plan = decide_re_review(paths=paths, re_review=True, **keywords)
                self.assertEqual(plan.conditional, today.conditional)
                self.assertNotIn("re-review", [r["when"] for r in plan.conditional])
                self.assertEqual(plan.reviewer_limit, today.reviewer_limit)

    def test_the_switch_off_gives_todays_records(self):
        off = {"narrow_re_reviews": False}
        today = decide_re_review(settings=off, carried=CARRIED_BY_TST)
        plan = decide_re_review(settings=off, re_review=True, carried=CARRIED_BY_TST)
        self.assertEqual(plan.conditional, today.conditional)
        self.assertEqual(plan.reviewer_limit, today.reviewer_limit)
        self.assertNotIn("re-review", [r["when"] for r in plan.conditional])
        self.assertFalse(opt.narrow_re_reviews(off))
        self.assertTrue(opt.narrow_re_reviews({}))

    def test_a_panel_with_no_general_seat_keeps_one(self):
        panel = (SEC_OPTED, TST)
        plan = decide_re_review(panel, re_review=True)
        self.assertEqual(
            plan.conditional,
            [
                {
                    "id": "sec2",
                    "when": "re-review",
                    "runs": True,
                    "reason": "kept: no other reviewer would run",
                },
                {"id": "tst", "when": "re-review", "runs": False, "reason": RE_REVIEW_LEFT_OUT},
            ],
        )
        self.assertEqual(running_ids(panel, plan), ["sec2"])

    def test_a_seat_left_out_is_told_how_to_include_it(self):
        plan = decide_re_review(re_review=True, carried=CARRIED_BY_TST)
        self.assertEqual(
            plan.conditional_notes(),
            [
                "sec2 (when: re-review) left out: %s; --only sec2 to include it" % RE_REVIEW_LEFT_OUT,
                "tst (when: re-review) added: has open accepted finding F3 (and 1 more)",
            ],
        )

    def test_an_unjudged_security_seat_and_relevance_always_are_not_narrowed(self):
        pinned = {"id": "tst2", "role": "test", "relevance": "always"}
        panel = (GEN, SEC_ALWAYS, pinned, TST)
        plan = decide_re_review(panel, re_review=True)
        self.assertEqual(
            [(r["id"], r["when"], r["runs"]) for r in plan.conditional], [("tst", "re-review", False)]
        )
        self.assertEqual(running_ids(panel, plan), ["gen", "sec2", "tst2"])

    def test_an_opted_in_security_seat_stays_when_the_fix_touches_a_security_path(self):
        panel = (GEN, SEC_OPTED, TST)
        plan = decide_re_review(panel, paths=("src/handler.py",), re_review=True)
        self.assertEqual(
            plan.conditional,
            [
                {
                    "id": "sec2",
                    "when": "re-review",
                    "runs": True,
                    "reason": "src/handler.py matches *handler*",
                },
                {"id": "tst", "when": "re-review", "runs": False, "reason": RE_REVIEW_LEFT_OUT},
            ],
        )
        self.assertEqual(running_ids(panel, plan), ["gen", "sec2"])

    def test_a_carried_finding_wins_over_a_security_path(self):
        panel = (GEN, SEC_OPTED, TST)
        carried = [{"id": "F2", "reported_by": ["sec2"]}]
        plan = decide_re_review(panel, paths=("src/handler.py",), re_review=True, carried=carried)
        kept = {"id": "sec2", "when": "re-review", "runs": True, "reason": "has open accepted finding F2"}
        self.assertEqual(plan.conditional[0], kept)

    def test_the_security_seat_reads_the_configured_security_paths(self):
        panel = (GEN, SEC_OPTED, TST)
        cases = (
            ({"security_paths": []}, "src/handler.py", False, RE_REVIEW_LEFT_OUT),
            ({"extra_security_paths": ["lib/*.py"]}, "lib/util.py", True, "lib/util.py matches lib/*.py"),
            ({}, "lib/util.py", False, RE_REVIEW_LEFT_OUT),
        )
        for settings, path, runs, reason in cases:
            with self.subTest(settings=settings, path=path):
                plan = decide_re_review(panel, paths=(path,), settings=settings, re_review=True)
                self.assertEqual(
                    plan.conditional[0], {"id": "sec2", "when": "re-review", "runs": runs, "reason": reason}
                )

    def test_skip_unneeded_roles_off_keeps_every_seat_on_a_re_review_round(self):
        panel = (GEN, SEC_OPTED, TST)
        off = {"skip_unneeded_roles": False}
        today = decide_re_review(panel, settings=off)
        plan = decide_re_review(panel, settings=off, re_review=True)
        self.assertEqual(plan.conditional, today.conditional)
        self.assertNotIn("re-review", [r["when"] for r in plan.conditional])
        self.assertEqual(running_ids(panel, plan), ["gen", "sec2", "tst"])

    def test_a_finding_carried_only_by_a_general_seat_keeps_no_other_seat(self):
        panel = (GEN, SEC_OPTED, TST)
        plan = decide_re_review(panel, re_review=True, carried=[{"id": "F1", "reported_by": ["gen"]}])
        self.assertEqual([(r["id"], r["runs"]) for r in plan.conditional], [("sec2", False), ("tst", False)])
        self.assertEqual(running_ids(panel, plan), ["gen"])
        self.assertIsNone(plan.reviewer_limit, "only one seat runs, so there is nothing to cut")

    def test_a_malformed_reported_by_is_read_safely(self):
        panel = (GEN, SEC_OPTED, TST)
        for reported_by, expected in (("tst", ["gen", "tst"]), (None, ["gen"]), ("t", ["gen"])):
            with self.subTest(reported_by=reported_by):
                carried = [{"id": "F1", "reported_by": reported_by}]
                plan = decide_re_review(panel, re_review=True, carried=carried)
                self.assertEqual(running_ids(panel, plan), expected)
                self.assertEqual([r["when"] for r in plan.conditional], ["re-review", "re-review"])

    def test_only_a_carried_finding_keeps_the_panel_whole(self):
        kept = {"id": "x", "when": "re-review", "runs": True, "reason": "kept: no other reviewer would run"}
        carried = dict(kept, reason="has open accepted finding F1")
        self.assertFalse(opt.keeps_whole([kept]))
        self.assertTrue(opt.keeps_whole([carried]))


@unittest.skipUnless(has_git(), "git is required")
class TestRoundPlanReReview(IsolatedCase):
    """``round_plan`` narrows the panel only on a snapshot with ``incremental_from``."""

    PANEL = (GEN, SEC_ALWAYS, TST)

    def setUp(self):
        super().setUp()
        self.fake_clis()
        self.init_git_repo()
        self.write("app.py", "x = 1\n")
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.commit_all("init")
        self.workspace = self.cli_workspace()
        path = self.workspace.consolidated_json_path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        ws.write_json(
            path,
            {
                "snapshot": {"sha256": "old"},
                "findings": [{"id": "F1", "triage": "accepted", "reported_by": ["tst"]}],
            },
        )

    def plan(self, **meta):
        loaded = config_mod.load(self.project, validate_result=False)
        snapshot = {
            "files": ["app.py"],
            "changed_paths": ["app.py"],
            "condition_paths": ["app.py"],
            "sha256": "new",
        }
        snapshot.update(meta)
        return round_progress.round_plan(loaded, self.workspace, snapshot, list(self.PANEL))

    def test_a_fix_only_round_is_narrowed(self):
        plan = self.plan(incremental_from="abc123")
        # The security seat has not opted in to relevance, so it is never narrowed.
        self.assertEqual(
            [(r["id"], r["when"], r["runs"]) for r in plan.conditional], [("tst", "re-review", True)]
        )
        self.assertEqual(running_ids(self.PANEL, plan), ["gen", "sec2", "tst"])

    def test_a_recheck_round_keeps_the_full_panel(self):
        for incremental_from in ("", "abc123"):
            with self.subTest(incremental_from=incremental_from):
                plan = self.plan(incremental_from=incremental_from, recheck=True)
                self.assertNotIn("re-review", [r["when"] for r in plan.conditional])
                self.assertEqual(running_ids(self.PANEL, plan), ["gen", "sec2", "tst"])

    def test_a_whole_round_keeps_the_full_panel(self):
        plan = self.plan()
        self.assertNotIn("re-review", [r["when"] for r in plan.conditional])
        self.assertEqual(running_ids(self.PANEL, plan), ["gen", "sec2", "tst"])


# --------------------------------------------------------------------------- path-scoped reviewers


DB_PATTERNS = ["*migration*/*", "*migrate*/*", "*.sql"]
DB = {"id": "db", "role": "database", "when": {"paths": list(DB_PATTERNS)}}
GEN2 = dict(GEN, id="gen2")
HIGH_RISK_SUFFIX = " (round is high-risk; when: paths ignores that; --only <ids> to include it)"
DECLARED_SUFFIX = " (declared with --high-risk; when: paths ignores that; --only <ids> to include it)"
NO_DB_MATCH = "no path matches *migration*/*, *migrate*/*, *.sql"

#: Credential-shaped, and built at run time so nothing scanning this file
#: takes it for a real one.
TOKEN = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0"


def narrow_settings():
    """The defaults less the high-risk list, which already holds `*.sql` and
    both migration directories: a reviewer scoped to those must be seen to
    join on its own patterns, not through an escalation."""
    settings = dict(config_mod.default_config()["optimization"])
    settings.update(high_risk_paths=["*auth*"], extra_high_risk_paths=[])
    return settings


def decide_scoped(panel=(GEN, DB), paths=("app.py",), lines=10, test_status="ok", settings=None, **keywords):
    settings = narrow_settings() if settings is None else settings
    review = dict(config_mod.default_config()["review"])
    return opt.decide(
        settings, review, list(paths), lines, test_status, len(panel), panel=list(panel), **keywords
    )


class TestPathConditionForms(unittest.TestCase):
    """Exactly the forms validation accepts read as `paths`; every other one
    reads as `always`, which is what an unvalidated caller must be handed."""

    MALFORMED = (
        {"paths": "*.sql"},
        {"paths": []},
        {"paths": [""]},
        {"paths": ["*.sql", 42]},
        {"paths": ["*.sql", ""]},
        {},
        {"path": ["*.sql"]},
        {"paths": ["*.sql"], "x": 1},
        "paths",
    )

    def test_a_well_formed_mapping_is_path_scoped(self):
        self.assertEqual(opt.reviewer_condition(DB), opt.WHEN_PATHS)

    def test_every_malformed_form_reads_as_always(self):
        for when in self.MALFORMED:
            self.assertEqual(opt.reviewer_condition({"id": "db", "when": when}), "always", when)

    def test_the_patterns_are_stripped(self):
        self.assertEqual(opt.reviewer_paths({"when": {"paths": [" *.sql ", "db/*"]}}), ["*.sql", "db/*"])

    def test_a_malformed_form_has_no_patterns(self):
        """Never a half-cleaned list, and never a string iterated by letter."""
        for when in self.MALFORMED:
            self.assertEqual(opt.reviewer_paths({"id": "db", "when": when}), [], when)
        self.assertEqual(opt.reviewer_paths(SEC), [])
        self.assertEqual(opt.reviewer_paths(GEN), [])

    def test_the_label_of_each_kind(self):
        self.assertEqual(opt.condition_label(GEN), "always")
        self.assertEqual(opt.condition_label(SEC), "high-risk")
        self.assertEqual(opt.condition_label(DB), "paths *migration*/*, *migrate*/*, *.sql")

    def test_the_string_enum_is_unchanged(self):
        self.assertEqual(opt.REVIEWER_CONDITIONS, ("always", "high-risk"))


class TestPathScopedRecords(unittest.TestCase):
    """`db` is judged by its own patterns; the global hits and a declaration
    never add it."""

    def records(self, paths=("app.py",), hits=(), **keywords):
        return opt.condition_reviewers([GEN, DB], list(hits), paths=list(paths), **keywords)

    def test_a_migrate_directory_matches(self):
        record = self.records(["db/migrate/003_drop_orders.rb"])[0]
        reason = "db/migrate/003_drop_orders.rb matches *migrate*/*"
        self.assertEqual(record, {"id": "db", "when": "paths", "runs": True, "reason": reason})

    def test_a_migrations_directory_matches(self):
        record = self.records(["db/migrations/004.rb"])[0]
        self.assertEqual(record["reason"], "db/migrations/004.rb matches *migration*/*")

    def test_several_matches_name_the_first_and_count_the_rest(self):
        record = self.records(["db/migrate/003_drop_orders.rb", "db/migrations/004.rb"])[0]
        self.assertEqual(record["reason"], "db/migrate/003_drop_orders.rb matches *migrate*/* (and 1 more)")

    def test_a_quiet_round_names_its_patterns_without_a_suffix(self):
        self.assertEqual(
            self.records(),
            [{"id": "db", "when": "paths", "runs": False, "reason": NO_DB_MATCH}],
        )

    def test_a_high_risk_hit_does_not_add_it(self):
        record = self.records(["auth.py"], hits=[("auth.py", "*auth*")])[0]
        self.assertFalse(record["runs"])
        self.assertEqual(record["reason"], NO_DB_MATCH + HIGH_RISK_SUFFIX)

    def test_a_declaration_does_not_add_it(self):
        record = self.records(declared=True)[0]
        self.assertFalse(record["runs"])
        self.assertEqual(record["reason"], NO_DB_MATCH + DECLARED_SUFFIX)

    def test_hits_and_a_declaration_give_the_hits_wording(self):
        """The hits are the evidence; the declaration is only a claim."""
        record = self.records(["auth.py"], hits=[("auth.py", "*auth*")], declared=True)[0]
        self.assertEqual(record["reason"], NO_DB_MATCH + HIGH_RISK_SUFFIX)

    def test_its_own_carried_finding_adds_it(self):
        record = self.records(carried=[{"id": "F2", "reported_by": ["db"]}])[0]
        self.assertEqual((record["runs"], record["reason"]), (True, "has open accepted finding F2"))

    def test_another_reviewers_carried_finding_does_not(self):
        self.assertFalse(self.records(carried=[{"id": "F1", "reported_by": ["gen"]}])[0]["runs"])

    def test_only_naming_it_runs_it(self):
        self.assertEqual(self.records(only=True)[0]["reason"], "named by --only")

    def test_the_reasons_are_tried_in_order(self):
        carried = [{"id": "F1", "reported_by": ["db"]}]

        def reason(paths=("app.py",), **keywords):
            return self.records(paths, **keywords)[0]["reason"]

        everything = {"declared": True, "carried": carried, "only": True, "hits": [("auth.py", "*auth*")]}
        self.assertEqual(reason(["q.sql"], **everything), "q.sql matches *.sql")
        self.assertEqual(reason(**everything), "has open accepted finding F1")
        self.assertEqual(reason(only=True, declared=True), "named by --only")

    def test_a_high_risk_reviewer_beside_it_decides_as_before(self):
        records = opt.condition_reviewers([GEN, SEC, DB], [("auth.py", "*auth*")], paths=["auth.py"])
        self.assertEqual([(r["id"], r["runs"]) for r in records], [("sec", True), ("db", False)])
        self.assertEqual(records[0]["reason"], "auth.py matches *auth*")


class TestRedactingConditionReasons(unittest.TestCase):
    """Filenames and patterns now reach notes, JSON and the event log, so a
    credential-shaped part of either never does."""

    SECRET_PATTERN = "*secret=%s*" % ("k" * 16)

    def test_a_path_is_redacted_in_the_reason(self):
        path = "config/%s.sql" % TOKEN
        plan = decide_scoped(paths=[path])
        record = plan.conditional[0]
        self.assertTrue(record["runs"])
        self.assertEqual(record["reason"], "config/[redacted].sql matches *.sql")
        self.assertNotIn(TOKEN, json.dumps(plan.to_dict()))
        self.assertNotIn(TOKEN, "\n".join(plan.conditional_notes()))

    def test_a_pattern_is_redacted_in_the_reason_and_the_label(self):
        reviewer = {"id": "db", "when": {"paths": [self.SECRET_PATTERN]}}
        plan = decide_scoped(panel=(GEN, reviewer))
        self.assertEqual(plan.conditional[0]["reason"], "no path matches *secret=[redacted]*")
        self.assertEqual(opt.condition_label(reviewer), "paths *secret=[redacted]*")
        for text in (json.dumps(plan.to_dict()), "\n".join(plan.conditional_notes())):
            self.assertNotIn("k" * 16, text)

    def test_a_high_risk_hit_is_redacted_too(self):
        path = "%s/auth.py" % TOKEN
        record = opt.condition_reviewers([SEC], [(path, "*auth*")])[0]
        self.assertEqual(record["reason"], "[redacted]/auth.py matches *auth*")

    def test_the_escalation_is_redacted_in_the_note_and_the_record(self):
        path = "queries/%s.sql" % TOKEN
        plan = decide_scoped(paths=[path], settings=dict(config_mod.default_config()["optimization"]))
        self.assertTrue(plan.escalated)
        note = plan.escalation_note()
        self.assertEqual(note, "balanced → quality: queries/[redacted].sql matches *.sql")
        hits = plan.to_dict()["high_risk"]
        self.assertEqual(hits, [{"path": "queries/[redacted].sql", "pattern": "*.sql"}])
        self.assertNotIn(TOKEN, json.dumps(plan.to_dict()))


class TestDecidingThePathScopedPanel(unittest.TestCase):
    def test_its_own_path_adds_it_without_escalating(self):
        plan = decide_scoped(paths=["queries/report.sql"])
        self.assertEqual(plan.level, "balanced")
        self.assertEqual(plan.high_risk, [])
        self.assertFalse(plan.escalated)
        self.assertIsNone(plan.reviewer_limit)
        self.assertTrue(plan.conditional[0]["runs"])

    def test_a_reviewer_that_joined_is_never_the_one_cut(self):
        self.assertEqual(decide_scoped(panel=(GEN, GEN2, DB)).reviewer_limit, 1)
        self.assertIsNone(decide_scoped(panel=(GEN, GEN2, DB), paths=["q.sql"]).reviewer_limit)

    def test_the_decisions_are_recorded_and_worded(self):
        added = decide_scoped(paths=["db/migrate/003_drop_orders.rb"])
        self.assertEqual(added.to_dict()["conditional"][0]["when"], "paths")
        self.assertEqual(
            added.conditional_notes(),
            ["db (when: paths) added: db/migrate/003_drop_orders.rb matches *migrate*/*"],
        )
        self.assertEqual(decide_scoped().conditional_notes(), ["db (when: paths) left out: " + NO_DB_MATCH])

    def test_a_high_risk_change_escalates_and_leaves_it_out(self):
        plan = decide_scoped(paths=["auth.py"])
        self.assertEqual(plan.level, "quality")
        self.assertFalse(plan.conditional[0]["runs"])
        self.assertEqual(plan.conditional[0]["reason"], NO_DB_MATCH + HIGH_RISK_SUFFIX)

    def test_membership_and_risk_are_judged_from_their_own_lists(self):
        suppressed = decide_scoped(paths=["app.py", "scratch.sql"], condition_paths=["app.py"])
        self.assertFalse(suppressed.conditional[0]["runs"])
        crossed = decide_scoped(paths=["auth.py"], condition_paths=["q.sql"])
        self.assertEqual(crossed.level, "quality")
        self.assertEqual(crossed.conditional[0]["reason"], "q.sql matches *.sql")

    def test_a_declared_round_is_never_cut_whether_or_not_it_added_anyone(self):
        plan = decide_scoped(panel=(GEN, GEN2, DB), declared=True)
        self.assertIsNone(plan.reviewer_limit)
        self.assertFalse(plan.conditional[0]["runs"])
        self.assertEqual(plan.conditional[0]["reason"], NO_DB_MATCH + DECLARED_SUFFIX)

    def test_with_the_defaults_sql_escalates_and_it_joins_on_its_own_pattern(self):
        plan = decide_scoped(paths=["q.sql"], settings=dict(config_mod.default_config()["optimization"]))
        self.assertEqual(plan.level, "quality")
        self.assertEqual(plan.high_risk, [("q.sql", "*.sql")])
        self.assertEqual(plan.conditional[0]["reason"], "q.sql matches *.sql")


# --------------------------------------------------------------------------- config


class TestConfiguration(IsolatedCase):
    def check(self, section):
        data = config_mod.default_config()
        # Only the always-running seats: the high-risk one has a test of its own.
        data["reviewers"] = [r for r in data["reviewers"] if "when" not in r]
        data["optimization"].update(section)
        return config_mod.validate(data)

    def test_the_default_level_is_balanced(self):
        self.assertEqual(config_mod.default_config()["optimization"]["level"], "balanced")

    def test_every_level_is_accepted(self):
        for level in opt.LEVELS:
            self.assertEqual(self.check({"level": level}), [], level)

    def test_an_unknown_level_is_rejected(self):
        self.assertTrue(any("optimization.level" in p for p in self.check({"level": "cheap"})))

    def test_high_risk_paths_must_be_a_list_of_strings(self):
        self.assertTrue(any("high_risk_paths" in p for p in self.check({"high_risk_paths": "*auth*"})))
        self.assertTrue(any("high_risk_paths[0]" in p for p in self.check({"high_risk_paths": [""]})))

    def test_an_empty_high_risk_list_is_allowed(self):
        """Someone whose paths this list cannot describe can replace it; the
        escalation itself is what they cannot switch off."""
        self.assertEqual(self.check({"high_risk_paths": []}), [])

    def test_thresholds_must_be_non_negative_integers(self):
        self.assertTrue(any("low_risk_max_files" in p for p in self.check({"low_risk_max_files": -1})))
        self.assertTrue(any("low_risk_max_lines" in p for p in self.check({"low_risk_max_lines": "50"})))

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


# --------------------------------------------------------------------------- pipeline


class TestRecordingATestResult(IsolatedCase):
    """What the gate reads has to be something it can read.

    It counts every status it does not know as a failure as a pass, so a
    result recorded as `failure` or `NG` sent red tests to review.
    """

    def events(self):
        return self.cli_workspace().read_state().get("events") or []

    def test_ok_and_failed_are_recorded(self):
        for stage in ("test", "re-test"):
            for status in ("ok", "failed"):
                with self.subTest(stage=stage, status=status):
                    code, out, _ = run_cli("state", "record", stage, status)
                    self.assertEqual(code, 0)
                    self.assertEqual(out.strip(), "recorded %s=%s" % (stage, status))
        self.assertEqual(len(self.events()), 4)

    def test_any_other_test_result_is_refused(self):
        for stage in ("test", "re-test"):
            for status in ("failure", "NG", "passed", "OK", ""):
                with self.subTest(stage=stage, status=status):
                    code, out, err = run_cli("state", "record", stage, status)
                    self.assertEqual(code, 2)
                    self.assertEqual(out, "")
                    self.assertIn("a test result is ok or failed", err)
        self.assertEqual(self.events(), [])

    def test_other_stages_keep_their_own_statuses(self):
        code, _, _ = run_cli("state", "record", "lint", "warnings")
        self.assertEqual(code, 0)
        self.assertEqual(self.events()[-1]["status"], "warnings")

    def test_a_detail_cannot_overwrite_the_event_itself(self):
        for key in ("stage", "status", "at"):
            with self.subTest(key=key):
                code, _, err = run_cli("state", "record", "test", "failed", "--detail", "%s=ok" % key)
                self.assertEqual(code, 2)
                self.assertIn("--detail %s=" % key, err)
        self.assertEqual(self.events(), [])

    def test_no_caller_can_overwrite_the_event_itself(self):
        """Refused where the entry is built, not only by `state record`."""
        for key in ws.RESERVED_EVENT_FIELDS:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    ws.new_event("test", "failed", {key: "ok"})
                with self.assertRaises(ValueError):
                    self.cli_workspace().record_event("test", "failed", {key: "ok"})
        self.assertEqual(self.events(), [])

    def test_every_recordable_result_is_one_the_gate_reads(self):
        """A recorded failure refuses the review; a recorded pass lets it run."""
        passed, failed = opt.TEST_STATUSES
        self.assertEqual(decide(test_status=failed, level="balanced").gate, opt.GATE_REFUSE)
        self.assertEqual(decide(test_status=passed, level="balanced").gate, opt.GATE_ALLOW)

    def test_a_detail_is_still_recorded_beside_the_result(self):
        code, _, _ = run_cli("state", "record", "test", "ok", "--detail", "phase=re-test", "passed=128")
        self.assertEqual(code, 0)
        event = self.events()[-1]
        self.assertEqual((event["stage"], event["status"]), ("test", "ok"))
        self.assertEqual((event["phase"], event["passed"]), ("re-test", 128))


class _PipelineCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.commit_all("init")
        self.write("app.py", "def add(a, b):\n    return a - b\n")

        mock_dir = os.path.join(self.tmp, "mock")
        os.makedirs(mock_dir)
        with open(os.path.join(mock_dir, "review.txt"), "w", encoding="utf-8") as handle:
            handle.write(FINDING)
        os.environ["DEV_ORCHESTRA_MOCK_DIR"] = mock_dir

        run_cli("config", "setup", "--defaults")
        run_cli("reviewer", "remove", "claude-general")
        run_cli("reviewer", "remove", "codex-general")
        run_cli("reviewer", "remove", "claude-security")
        run_cli("reviewer", "remove", "claude-test")
        run_cli("reviewer", "add", "--provider", "mock", "--id", "sec", "--role", "security")
        run_cli("reviewer", "add", "--provider", "mock", "--id", "gen", "--role", "general")

    def set_level(self, level):
        data = config_mod.load(self.project).data
        data.setdefault("optimization", {})["level"] = level
        config_mod.write_config_file(config_mod.global_config_path(), data)


@unittest.skipUnless(has_git(), "git is required")
class TestTheGateInThePipeline(_PipelineCase):
    def test_a_red_tree_is_refused(self):
        run_cli("state", "record", "test", "failed")
        run_cli("review", "snapshot")
        code, _, err = run_cli("review", "run")
        self.assertEqual(code, ledger_mod.EXIT_BUDGET_EXHAUSTED)
        self.assertIn("refusing to review", err)

    def test_force_gets_past_the_gate(self):
        run_cli("state", "record", "test", "failed")
        run_cli("review", "snapshot")
        code, out, _ = run_cli("review", "run", "--force")
        self.assertEqual(code, 0)
        self.assertIn("successful", out)

    def test_a_green_tree_runs_without_a_note(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        code, _, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertNotIn("no test result recorded", err)

    def test_an_unrecorded_tree_runs_with_a_note(self):
        run_cli("review", "snapshot")
        code, _, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn("no test result recorded", err)

    def test_a_refused_round_is_written_down(self):
        """Nothing ran, which is exactly why it has to be recorded: a skipped
        round is the largest thing the level ever saves, and a saving that
        leaves no trace cannot be counted."""
        run_cli("state", "record", "test", "failed")
        run_cli("review", "snapshot")
        run_cli("review", "run")
        report = json.loads(run_cli("optimization", "report", "--json")[1])
        self.assertEqual((report["rounds"], report["ran"], report["refused"]), (1, 0, 1))
        self.assertEqual(report["gates"], {"refuse": 1})

    def test_a_forced_round_is_recorded_as_having_run(self):
        run_cli("state", "record", "test", "failed")
        run_cli("review", "snapshot")
        run_cli("review", "run", "--force")
        report = json.loads(run_cli("optimization", "report", "--json")[1])
        self.assertEqual((report["ran"], report["refused"]), (1, 0))

    def test_a_refused_round_spends_no_review_budget(self):
        """It is not an attempt. Charging for one would make the gate cost the
        round it just declined to run."""
        run_cli("state", "record", "test", "failed")
        run_cli("review", "snapshot")
        run_cli("review", "run")
        tokens = json.loads(run_cli("tokens", "show", "--json")[1])
        self.assertEqual(tokens["totals"]["runs"], 0)

    def test_status_reports_the_refusal_before_the_review_is_attempted(self):
        run_cli("state", "record", "test", "failed")
        run_cli("review", "snapshot")
        _, out, _ = run_cli("status", "--json")
        status = json.loads(out)
        self.assertEqual(status["optimization"]["gate"], "refuse")
        self.assertEqual(status["verdict"], "stop-and-report")


@unittest.skipUnless(has_git(), "git is required")
class TestThePanelInThePipeline(_PipelineCase):
    def test_aggressive_runs_one_reviewer_on_a_small_change(self):
        self.set_level("aggressive")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        code, out, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn("1 successful, 0 failed", out)
        self.assertIn("low-risk change", err)

    def test_the_general_reviewer_is_the_one_that_runs(self):
        self.set_level("aggressive")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, out, _ = run_cli("review", "run", "--json")
        ran = [r["id"] for r in json.loads(out)["reviewers"]]
        self.assertEqual(ran, ["gen"])

    def test_a_high_risk_file_keeps_both_reviewers_and_says_why(self):
        self.set_level("aggressive")
        self.write("auth.py", "def check():\n    return True\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        code, out, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn("2 successful", out)
        self.assertIn("aggressive", err)
        self.assertIn("auth.py", err)

    def test_balanced_reduces_the_panel_for_a_small_low_risk_change(self):
        """The default level, which is the one almost every run uses."""
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, out, _ = run_cli("review", "run")
        self.assertIn("1 successful", out)

    def test_a_high_risk_change_still_gets_the_whole_panel(self):
        self.write("auth.py", "def login():\n    return True\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, out, _ = run_cli("review", "run")
        self.assertIn("2 successful", out)

    def test_only_overrides_the_reduced_panel(self):
        """`--only` is someone naming the reviewers by hand. A level that
        overruled it would make the flag lie."""
        self.set_level("aggressive")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, out, _ = run_cli("review", "run", "--only", "sec", "gen", "--json")
        ran = sorted(r["id"] for r in json.loads(out)["reviewers"])
        self.assertEqual(ran, ["gen", "sec"])

    def test_the_decision_is_recorded_in_the_run_state(self):
        self.set_level("aggressive")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        run_cli("review", "run")
        events = ws.read_json(self.cli_workspace().state_path, {}).get("events") or []
        reviews = [e for e in events if e.get("stage") == "review" and "optimization" in e]
        self.assertTrue(reviews)
        self.assertEqual(reviews[-1]["optimization"]["reviewer_limit"], 1)


@unittest.skipUnless(has_git(), "git is required")
class TestConditionalReviewersInThePipeline(IsolatedCase):
    """`gen` always runs; `sec` is `when: high-risk`. Every change here is
    under the low-risk thresholds, at `balanced`."""

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.commit_all("init")
        self.write("app.py", "def add(a, b):\n    return a - b\n")

        self.mock_dir = os.path.join(self.tmp, "mock")
        os.makedirs(self.mock_dir)
        self.answer(FINDING)
        os.environ["DEV_ORCHESTRA_MOCK_DIR"] = self.mock_dir

        run_cli("config", "setup", "--defaults")
        run_cli("reviewer", "remove", "claude-general")
        run_cli("reviewer", "remove", "codex-general")
        run_cli("reviewer", "remove", "claude-security")
        run_cli("reviewer", "remove", "claude-test")
        run_cli("reviewer", "add", "--provider", "mock", "--id", "gen", "--role", "general")
        conditional = ("--role", "security", "--when", "high-risk")
        run_cli("reviewer", "add", "--provider", "mock", "--id", "sec", *conditional)
        self.workspace = self.cli_workspace()

    def answer(self, text):
        with open(os.path.join(self.mock_dir, "review.txt"), "w", encoding="utf-8") as handle:
            handle.write(text)

    def run_json(self, *extra):
        code, out, err = run_cli("review", "run", "--json", *extra)
        return code, json.loads(out), err

    def last_review(self):
        events = ws.read_json(self.workspace.state_path, {}).get("events") or []
        return [e for e in events if e.get("stage") == "review" and "optimization" in e][-1]

    def consolidated(self):
        return json.loads(run_cli("review", "show", "--json")[1])

    def first_round_by_declaration(self):
        """Round 1 declared high-risk, so `sec` runs and reports F1."""
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        self.assertEqual(self.run_json("--high-risk")[0], 0)
        self.assertIn("sec", self.consolidated()["findings"][0]["reported_by"])

    def fix_and_resnapshot(self):
        self.write("app.py", "def add(a, b):\n    return b + a\n")
        run_cli("review", "snapshot")
        return ws.read_json(self.workspace.snapshot_meta_path, {})

    def test_a_quiet_change_leaves_it_out_and_says_so(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        code, out, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn("1 successful", out)
        self.assertIn("sec (when: high-risk) left out: no high-risk path matched", err)
        event = self.last_review()
        self.assertEqual([r["id"] for r in event["reviewers"]], ["gen"])
        self.assertEqual(
            event["optimization"]["conditional"],
            [{"id": "sec", "when": "high-risk", "runs": False, "reason": "no high-risk path matched"}],
        )

    def test_a_high_risk_path_adds_it(self):
        self.write("auth.py", "def check():\n    return True\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        code, out, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn("2 successful", out)
        self.assertIn("sec (when: high-risk) added: auth.py matches *auth*", err)
        self.assertEqual(self.last_review()["optimization"]["level"], "quality")

    def test_only_naming_it_runs_it(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, payload, _ = self.run_json("--only", "sec")
        self.assertEqual([r["id"] for r in payload["reviewers"]], ["sec"])
        record = payload["optimization"]["conditional"][0]
        self.assertEqual((record["runs"], record["reason"]), (True, "named by --only"))

    def test_a_declaration_adds_it_without_escalating(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, payload, _ = self.run_json("--high-risk")
        self.assertEqual(sorted(r["id"] for r in payload["reviewers"]), ["gen", "sec"])
        plan = payload["optimization"]
        self.assertEqual(plan["level"], "balanced")
        self.assertIsNone(plan["reviewer_limit"])
        self.assertIs(plan["declared"], True)
        self.assertEqual(plan["high_risk"], [])

    def test_a_declared_round_on_a_red_tree_is_still_refused(self):
        run_cli("state", "record", "test", "failed")
        run_cli("review", "snapshot")
        code, _, _ = run_cli("review", "run", "--high-risk")
        self.assertEqual(code, ledger_mod.EXIT_BUDGET_EXHAUSTED)
        event = self.last_review()
        self.assertEqual((event["status"], event["refused_by"]), (opt.REFUSED, "gate"))
        self.assertIs(event["optimization"]["declared"], True)

    def test_an_open_accepted_finding_brings_it_back(self):
        self.first_round_by_declaration()
        run_cli("review", "triage", "F1", "--status", "accepted")
        self.assertTrue(self.fix_and_resnapshot()["incremental_from"])
        _, payload, err = self.run_json()
        self.assertIn("sec", [r["id"] for r in payload["reviewers"]])
        self.assertIsNone(payload["optimization"]["reviewer_limit"])
        self.assertIn("sec (when: high-risk) added: has open accepted finding F1", err)

    def test_a_budget_reset_changes_nothing(self):
        """The set is the live report's accepted findings, not a lineage."""
        self.first_round_by_declaration()
        run_cli("review", "triage", "F1", "--status", "accepted")
        self.fix_and_resnapshot()
        run_cli("budget", "reset")
        _, payload, _ = self.run_json()
        self.assertIn("sec", [r["id"] for r in payload["reviewers"]])
        self.assertEqual(payload["optimization"]["conditional"][0]["reason"], "has open accepted finding F1")

    def test_a_rejected_finding_does_not(self):
        self.first_round_by_declaration()
        run_cli("review", "triage", "F1", "--status", "rejected")
        self.assertFalse(self.fix_and_resnapshot().get("incremental_from"))
        _, payload, _ = self.run_json()
        self.assertEqual([r["id"] for r in payload["reviewers"]], ["gen"])
        self.assertFalse(payload["optimization"]["conditional"][0]["runs"])

    def test_a_rerun_keeps_it_for_its_accepted_finding(self):
        """Nothing changed that could have fixed the finding, so a rerun of the
        same snapshot brings its reviewer back rather than dropping it."""
        self.first_round_by_declaration()
        run_cli("review", "triage", "F1", "--status", "accepted")
        code, _, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn("sec (when: high-risk) added: has open accepted finding F1", err)
        data = self.consolidated()
        self.assertEqual(sorted(entry["id"] for entry in data["reviewers"]), ["gen", "sec"])
        self.assertEqual([f["triage"] for f in data["findings"]], ["accepted"])
        self.assertIn("sec", data["findings"][0]["reported_by"])

        run_cli("review", "consolidate")
        self.assertEqual([f["triage"] for f in self.consolidated()["findings"]], ["accepted"])

    def test_a_rerun_that_leaves_it_out_leaves_its_report_out(self):
        """With its finding rejected it does not qualify, and its report of the
        same snapshot, still on disk, must not be rebuilt into a round its own
        event says it sat out."""
        self.first_round_by_declaration()
        run_cli("review", "triage", "F1", "--status", "rejected")
        self.answer("NO_FINDINGS\n")
        code, _, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn("sec (when: high-risk) left out", err)
        self.assertNotIn("sec has no report", err)
        data = self.consolidated()
        self.assertEqual(data["findings"], [])
        self.assertEqual([entry["id"] for entry in data["reviewers"]], ["gen"])

        code, _, err = run_cli("review", "consolidate")
        self.assertEqual(code, 0)
        self.assertNotIn("predates", err)
        self.assertEqual(self.consolidated()["findings"], [])

        self.answer(FINDING)
        run_cli("review", "run", "--only", "sec")
        data = self.consolidated()
        self.assertIn("sec", [entry["id"] for entry in data["reviewers"]])
        self.assertEqual([f["reported_by"] for f in data["findings"]], [["sec"]])

    def test_reconsolidating_leaves_it_out_of_the_reviewer_table(self):
        self.first_round_by_declaration()
        run_cli("review", "triage", "F1", "--status", "rejected")
        run_cli("review", "run")
        path = self.workspace.consolidated_json_path
        data = ws.read_json(path, {})
        data["reviewers"].append(dict(data["reviewers"][0], id="sec"))
        ws.write_json(path, data)

        self.assertEqual(run_cli("review", "consolidate")[0], 0)
        self.assertEqual([entry["id"] for entry in self.consolidated()["reviewers"]], ["gen"])

    def test_a_panel_of_conditional_reviewers_never_reaches_a_round(self):
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\nreviewers:\n"
            "  - id: sec\n    provider: mock\n    role: security\n    when: high-risk\n"
            "  - id: perf\n    provider: mock\n    role: performance\n    when: high-risk\n",
        )
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            cli.main(["review", "run"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("at least one reviewer must run always", err.getvalue())
        self.assertFalse(os.path.isfile(self.workspace.snapshot_path))

    def test_status_says_who_the_next_round_leaves_out(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, out, _ = run_cli("status")
        line = next(line for line in out.splitlines() if line.startswith("Optimization:"))
        self.assertIn("; sec left out (no high-risk path matched)", line)
        status = json.loads(run_cli("status", "--json")[1])
        self.assertFalse(status["optimization"]["conditional"][0]["runs"])

    def test_status_says_who_the_next_round_brings_back(self):
        self.first_round_by_declaration()
        run_cli("review", "triage", "F1", "--status", "accepted")
        self.fix_and_resnapshot()
        _, out, _ = run_cli("status")
        self.assertIn("; sec added (has open accepted finding F1)", out)

    def test_the_report_counts_the_decisions(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        run_cli("review", "run")
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("conditional reviewers", out)
        self.assertIn("added x0, left out x1", out)


@unittest.skipUnless(has_git(), "git is required")
class TestPathScopedReviewersInThePipeline(IsolatedCase):
    """`gen` always runs, `sec` is `when: high-risk`, and `db` is scoped to
    `*migrate*/*` and `*.sql`. The high-risk list is narrowed to `*auth*`, so
    a SQL change is not also an escalation. Every change is small, at
    `balanced`."""

    DB_LEFT_OUT = "db (when: paths) left out: no path matches *migrate*/*, *.sql"

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.commit_all("init")
        self.write("app.py", "def add(a, b):\n    return a - b\n")

        self.mock_dir = os.path.join(self.tmp, "mock")
        os.makedirs(self.mock_dir)
        self.answer(FINDING)
        os.environ["DEV_ORCHESTRA_MOCK_DIR"] = self.mock_dir

        run_cli("config", "setup", "--defaults")
        run_cli("reviewer", "remove", "claude-general")
        run_cli("reviewer", "remove", "codex-general")
        run_cli("reviewer", "remove", "claude-security")
        run_cli("reviewer", "remove", "claude-test")
        run_cli("reviewer", "add", "--provider", "mock", "--id", "gen", "--role", "general")
        high_risk = ("--role", "security", "--when", "high-risk")
        run_cli("reviewer", "add", "--provider", "mock", "--id", "sec", *high_risk)
        scoped = ("--role", "database", "--when-paths", "*migrate*/*", "*.sql")
        code, _, err = run_cli("reviewer", "add", "--provider", "mock", "--id", "db", *scoped)
        self.assertEqual(code, 0, err)
        self.set_global("optimization", high_risk_paths=["*auth*"], extra_high_risk_paths=[])
        self.workspace = self.cli_workspace()

    def set_global(self, section, **values):
        path = config_mod.global_config_path()
        layer = config_mod.read_config_file(path)
        layer.setdefault(section, {}).update(values)
        config_mod.write_config_file(path, layer)

    def answer(self, text):
        with open(os.path.join(self.mock_dir, "review.txt"), "w", encoding="utf-8") as handle:
            handle.write(text)

    def run_json(self, *extra):
        code, out, err = run_cli("review", "run", "--json", *extra)
        return code, json.loads(out), err

    def last_review(self):
        events = ws.read_json(self.workspace.state_path, {}).get("events") or []
        return [e for e in events if e.get("stage") == "review" and "optimization" in e][-1]

    def record(self, plan, reviewer_id="db"):
        return next(record for record in plan["conditional"] if record["id"] == reviewer_id)

    def ran(self, payload):
        return sorted(r["id"] for r in payload["reviewers"])

    def meta(self):
        return ws.read_json(self.workspace.snapshot_meta_path, {})

    def first_round_accepted(self):
        """Round 1 on `app.py` alone: `db` sits out, `gen` reports F1 and it is
        accepted, so the next snapshot narrows to the fix."""
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, payload, _ = self.run_json()
        self.assertNotIn("db", self.ran(payload))
        run_cli("review", "triage", "F1", "--status", "accepted")

    def test_the_reviewer_is_written_in_block_form(self):
        with open(config_mod.global_config_path(), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn('    when:\n      paths:\n        - "*migrate*/*"\n        - "*.sql"\n', text)

    def test_a_quiet_change_leaves_it_out_and_says_so(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        code, _, err = run_cli("review", "run")
        self.assertEqual(code, 0)
        self.assertIn(self.DB_LEFT_OUT, err)
        event = self.last_review()
        self.assertEqual([r["id"] for r in event["reviewers"]], ["gen"])
        self.assertEqual(
            self.record(event["optimization"]),
            {"id": "db", "when": "paths", "runs": False, "reason": "no path matches *migrate*/*, *.sql"},
        )

    def test_a_sql_change_adds_it_and_stays_balanced(self):
        self.write("queries/report.sql", "select 1;\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        code, payload, err = self.run_json()
        self.assertEqual(code, 0)
        self.assertEqual(self.ran(payload), ["db", "gen"])
        plan = payload["optimization"]
        self.assertEqual(plan["level"], "balanced")
        self.assertIsNone(plan["reviewer_limit"])
        self.assertIn("db (when: paths) added: queries/report.sql matches *.sql", err)

    def test_a_declaration_adds_the_high_risk_reviewer_only(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, payload, _ = self.run_json("--high-risk")
        self.assertEqual(self.ran(payload), ["gen", "sec"])
        self.assertEqual(
            self.record(payload["optimization"])["reason"],
            "no path matches *migrate*/*, *.sql (declared with --high-risk; when: paths ignores that; "
            "--only <ids> to include it)",
        )

    def test_only_brings_it_into_a_high_risk_round(self):
        self.write("auth.py", "def check():\n    return True\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, payload, _ = self.run_json()
        self.assertEqual(self.ran(payload), ["gen", "sec"])
        self.assertIn("round is high-risk", self.record(payload["optimization"])["reason"])
        _, payload, _ = self.run_json("--only", "gen", "sec", "db")
        self.assertEqual(self.ran(payload), ["db", "gen", "sec"])

    def test_an_open_accepted_finding_brings_it_back(self):
        self.write("queries/report.sql", "select 1;\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        self.run_json()
        data = json.loads(run_cli("review", "show", "--json")[1])
        self.assertIn("db", data["findings"][0]["reported_by"])
        run_cli("review", "triage", "F1", "--status", "accepted")
        self.write("app.py", "def add(a, b):\n    return b + a\n")
        run_cli("review", "snapshot")
        self.assertTrue(self.meta()["incremental_from"])
        self.assertEqual(self.meta()["condition_paths"], ["app.py"])
        _, payload, err = self.run_json()
        self.assertIn("db", self.ran(payload))
        self.assertIn("db (when: paths) added: has open accepted finding F1", err)

    def test_after_rejection_it_sits_out_and_its_report_is_left_out(self):
        self.write("queries/report.sql", "select 1;\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        self.run_json()
        run_cli("review", "triage", "F1", "--status", "rejected")
        os.remove(os.path.join(self.project, "queries", "report.sql"))
        self.answer("NO_FINDINGS\n")
        run_cli("review", "snapshot")
        _, payload, _ = self.run_json()
        self.assertEqual(self.ran(payload), ["gen"])
        self.assertEqual(run_cli("review", "consolidate")[0], 0)
        data = json.loads(run_cli("review", "show", "--json")[1])
        self.assertEqual([entry["id"] for entry in data["reviewers"]], ["gen"])

    def test_status_names_it_with_its_reason(self):
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, out, _ = run_cli("status")
        self.assertIn("db left out (no path matches *migrate*/*, *.sql)", out)
        self.write("queries/report.sql", "select 1;\n")
        run_cli("review", "snapshot")
        status = json.loads(run_cli("status", "--json")[1])
        self.assertTrue(self.record(status["optimization"])["runs"])

    def test_a_withheld_sql_file_still_adds_it(self):
        self.set_global("review", exclude=["*.sql"])
        self.write("queries/report.sql", "select 1;\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        self.assertIn("queries/report.sql", [entry["path"] for entry in self.meta()["withheld"]])
        _, payload, _ = self.run_json()
        self.assertIn("db", self.ran(payload))

    def test_with_the_defaults_sql_escalates_and_it_still_joins(self):
        path = config_mod.global_config_path()
        layer = config_mod.read_config_file(path)
        del layer["optimization"]["high_risk_paths"]
        config_mod.write_config_file(path, layer)
        self.assertIn("*.sql", opt.risk_patterns(config_mod.load(self.project).optimization_settings()))
        self.write("queries/report.sql", "select 1;\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, payload, err = self.run_json()
        self.assertEqual(payload["optimization"]["level"], "quality")
        self.assertIn("db (when: paths) added: queries/report.sql matches *.sql", err)

    def test_with_the_defaults_a_credential_shaped_sql_path_is_redacted_everywhere(self):
        """The escalation names the file that forced it, in the note, the JSON
        and the event, and each of those is redacted like the reasons are."""
        path = config_mod.global_config_path()
        layer = config_mod.read_config_file(path)
        del layer["optimization"]["high_risk_paths"]
        config_mod.write_config_file(path, layer)
        self.write("queries/%s.sql" % TOKEN, "select 1;\n")
        run_cli("state", "record", "test", "ok")
        run_cli("review", "snapshot")
        _, payload, err = self.run_json()
        plan = payload["optimization"]
        self.assertEqual(plan["level"], "quality")
        self.assertIn({"path": "queries/[redacted].sql", "pattern": "*.sql"}, plan["high_risk"])
        notes = [line for line in err.splitlines() if line.startswith("note:")]
        self.assertIn("note: balanced → quality: queries/[redacted].sql matches *.sql", notes)
        self.assertNotIn(TOKEN, "\n".join(notes))
        self.assertNotIn(TOKEN, json.dumps(plan))
        self.assertNotIn(TOKEN, json.dumps(self.last_review()["optimization"]))

    def test_a_first_round_matches_against_the_whole_change(self):
        run_cli("review", "snapshot")
        meta = self.meta()
        self.assertFalse(meta["incremental_from"])
        self.assertEqual(meta["condition_paths"], meta["changed_paths"])

    def test_an_untracked_file_left_out_of_an_incremental_round_does_not_add_it(self):
        """`scratch.sql` is in the tree the round narrows from, but with
        untracked files excluded it is in neither the diff nor the withheld
        notice: a reviewer added for it would have nothing to look at."""
        self.first_round_accepted()
        self.write("scratch.sql", "select 1;\n")
        self.write("app.py", "def add(a, b):\n    return b + a\n")
        run_cli("review", "snapshot", "--no-untracked")
        meta = self.meta()
        self.assertTrue(meta["incremental_from"])
        self.assertIn("scratch.sql", meta["changed_paths"])
        self.assertNotIn("scratch.sql", meta["condition_paths"])
        _, payload, err = self.run_json()
        self.assertEqual(self.ran(payload), ["gen"])
        self.assertIn(self.DB_LEFT_OUT, err)
        self.assertFalse(self.record(self.last_review()["optimization"])["runs"])

    def test_the_project_config_changing_on_an_incremental_round_does_not_add_it(self):
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.git("add", ".dev-orchestra.yaml")
        self.git("commit", "-qm", "config")
        patterns = ("--when-paths", "*.sql", "*.yaml")
        code, _, err = run_cli("reviewer", "set", "db", "--scope", "global", *patterns)
        self.assertEqual(code, 0, err)
        self.first_round_accepted()
        self.write(".dev-orchestra.yaml", "version: 1\n# touched\n")
        self.write("app.py", "def add(a, b):\n    return b + a\n")
        run_cli("review", "snapshot")
        meta = self.meta()
        self.assertTrue(meta["incremental_from"])
        self.assertIn(".dev-orchestra.yaml", meta["changed_paths"])
        self.assertNotIn(".dev-orchestra.yaml", meta["condition_paths"])
        _, payload, err = self.run_json()
        # A change to the project file is high-risk on its own, so `sec` joins.
        self.assertEqual(self.ran(payload), ["gen", "sec"])
        self.assertIn("db (when: paths) left out: no path matches *.sql, *.yaml", err)


# --------------------------------------------------------------------------- report


def as_detail(event):
    """``event`` without the entry's own fields, which ``record_event`` sets
    from its arguments and refuses to take from a detail."""
    return {key: value for key, value in event.items() if key not in ws.RESERVED_EVENT_FIELDS}


def round_event(status="ok", reviewers=1, billed=1000, **plan):
    settings = {
        "requested_level": "balanced",
        "level": "balanced",
        "escalated": False,
        "gate": "allow",
        "test_status": "ok",
        "reviewer_limit": None,
    }
    settings.update(plan)
    return {
        "stage": "review",
        "status": status,
        "optimization": settings,
        "reviewers": [{"usage": {"billed_tokens": billed}} for _ in range(reviewers)],
    }


def design_event(reviewers=1, billed=1000, status="ok"):
    """A design round as `_run_design_review` records it: no `optimization`
    block, because no level decided anything for a plan."""
    return {
        "stage": "design_review",
        "status": status,
        "reviewers": [{"usage": {"billed_tokens": billed}} for _ in range(reviewers)],
    }


class TestTheReport(unittest.TestCase):
    """A level's effect is a rate, not a number: how often it refused, how
    often it cut the panel. Counting that is the whole point of recording a
    round nobody ran."""

    def test_nothing_recorded_reports_nothing_rather_than_zeroes(self):
        report = opt_report.summarise_rounds([])
        self.assertEqual(report["rounds"], 0)
        self.assertEqual(report["billed_per_round"], None)

    def test_events_from_other_stages_are_not_rounds(self):
        events = [{"stage": "test", "status": "ok"}, {"stage": "implementer", "status": "ok"}]
        self.assertEqual(opt_report.summarise_rounds(events)["rounds"], 0)

    def test_a_review_without_a_plan_is_not_counted(self):
        """Rounds recorded before the level existed have nothing to say about
        it, and counting them would dilute every rate below."""
        self.assertEqual(opt_report.summarise_rounds([{"stage": "review", "status": "ok"}])["rounds"], 0)

    def test_a_refused_round_is_counted_but_spent_nothing(self):
        report = opt_report.summarise_rounds([round_event(status=opt.REFUSED, reviewers=0, gate="refuse")])
        self.assertEqual((report["rounds"], report["ran"], report["refused"]), (1, 0, 1))
        self.assertEqual(report["billed_tokens"], 0)

    def test_the_saving_is_the_mean_of_the_rounds_that_did_run(self):
        """What a round that did not happen would have cost is unknowable, so
        the estimate is the closest honest stand-in -- and is labelled one."""
        events = [
            round_event(reviewers=2, billed=1000),
            round_event(reviewers=2, billed=1000),
            round_event(status=opt.REFUSED, reviewers=0, gate="refuse"),
        ]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["billed_per_round"], 2000)
        self.assertEqual(report["estimated_saving"], 2000)

    def test_the_two_refusals_are_counted_apart_and_only_one_is_priced(self):
        """A round refused for the size of its change was never going to be an
        average round, so pricing it at the mean of the rounds that ran would
        understate what was not spent. It is counted and left unpriced."""
        gate = round_event(status=opt.REFUSED, reviewers=0, gate="refuse")
        gate["refused_by"] = "gate"
        context = round_event(status=opt.REFUSED, reviewers=0)
        context["refused_by"] = "context"
        report = opt_report.summarise_rounds([round_event(reviewers=2, billed=1000), gate, context])
        self.assertEqual(report["refused"], 2)
        self.assertEqual(report["refused_by"], {"gate": 1, "context": 1})
        self.assertEqual(report["billed_per_round"], 2000)
        self.assertEqual(report["estimated_saving"], 2000)

    def test_a_refusal_recorded_before_the_reason_existed_is_the_gates(self):
        """Nothing else refused a round then, so reading it as the gate's is
        reading it as what it was."""
        report = opt_report.summarise_rounds([round_event(status=opt.REFUSED, reviewers=0, gate="refuse")])
        self.assertEqual(report["refused_by"], {"gate": 1})

    def test_a_refused_design_round_is_counted_apart_from_the_ones_that_ran(self):
        """The design tally counts rounds that ran, so a refused one would
        otherwise be invisible in the one report that says what review cost."""
        report = opt_report.summarise_rounds([design_event(), design_event(status=opt.REFUSED, reviewers=0)])
        self.assertEqual(report["design_rounds"], 1)
        self.assertEqual(report["design_refused"], 1)

    def test_no_round_ever_ran_means_no_estimate_rather_than_zero(self):
        """Two refusals and nothing to compare them against is not a saving of
        zero; it is a saving nobody can size yet."""
        report = opt_report.summarise_rounds([round_event(status=opt.REFUSED, reviewers=0)] * 2)
        self.assertIsNone(report["billed_per_round"])
        self.assertEqual(report["estimated_saving"], 0)

    def test_levels_and_gates_are_counted_separately(self):
        events = [
            round_event(level="aggressive", gate="allow"),
            round_event(level="aggressive", gate="warn"),
            round_event(level="quality", gate="allow", escalated=True),
        ]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["levels"], {"aggressive": 2, "quality": 1})
        self.assertEqual(report["gates"], {"allow": 2, "warn": 1})
        self.assertEqual(report["escalated"], 1)

    def test_the_patterns_that_forced_an_escalation_are_named(self):
        """A dial escalated out of existence on every round looks identical in
        a count to one that never fires. Only the pattern says which -- and
        whether it is the one to replace."""
        event = round_event(escalated=True, level="quality")
        event["optimization"]["high_risk"] = [
            {"path": "infra/main.tf", "pattern": "*.tf"},
            {"path": "infra/dns.tf", "pattern": "*.tf"},
            {"path": ".github/workflows/ci.yml", "pattern": ".github/workflows/*"},
        ]
        report = opt_report.summarise_rounds([event])
        self.assertEqual(report["escalation_patterns"], {"*.tf": 2, ".github/workflows/*": 1})

    def test_every_round_escalating_is_reported_as_such(self):
        """Measured on a real repository: `aggressive` was configured and the
        level never once applied, because terraform is touched constantly."""
        report = opt_report.summarise_rounds([round_event(escalated=True)] * 3)
        self.assertTrue(report["always_escalated"])

    def test_one_round_escaping_escalation_is_not_always(self):
        report = opt_report.summarise_rounds([round_event(escalated=True), round_event()])
        self.assertFalse(report["always_escalated"])

    def test_no_rounds_at_all_is_not_always_escalated(self):
        self.assertFalse(opt_report.summarise_rounds([])["always_escalated"])

    def test_a_reduced_panel_is_counted(self):
        events = [round_event(reviewer_limit=1), round_event(reviewer_limit=None)]
        self.assertEqual(opt_report.summarise_rounds(events)["panel_reduced"], 1)

    def test_rounds_with_no_test_result_are_counted_apart(self):
        """The difference between "the level had no effect" and "the gate was
        never given anything to act on", which the totals alone hide."""
        events = [round_event(test_status=""), round_event(test_status="ok")]
        self.assertEqual(opt_report.summarise_rounds(events)["rounds_without_a_test_result"], 1)

    def test_a_reviewer_that_reported_no_usage_is_counted_but_not_summed(self):
        event = round_event(reviewers=0)
        event["reviewers"] = [{"usage": {}}, {"usage": {"billed_tokens": 500}}]
        report = opt_report.summarise_rounds([event])
        self.assertEqual((report["reviewer_runs"], report["measured_runs"]), (2, 1))
        self.assertEqual(report["billed_tokens"], 500)

    def test_junk_in_the_log_does_not_stop_the_report(self):
        """It is read from a file other processes append to; a report that
        crashes on one bad entry is a report nobody trusts."""
        events = ["not an event", None, {"stage": "review"}, round_event()]
        self.assertEqual(opt_report.summarise_rounds(events)["rounds"], 1)

    def test_a_design_round_is_counted_apart_from_a_code_round(self):
        """Measured on one workflow: two design rounds and 350,429 billed
        tokens existed in `tokens show` and nowhere in this report."""
        events = [
            design_event(reviewers=2, billed=1000),
            design_event(reviewers=2, billed=1000),
            round_event(reviewers=2, billed=500),
        ]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["design_rounds"], 2)
        self.assertEqual((report["design_reviewer_runs"], report["design_measured_runs"]), (4, 4))
        self.assertEqual(report["design_billed_tokens"], 4000)
        self.assertEqual(report["design_billed_per_round"], 2000)

    def test_the_code_figures_do_not_move_when_a_design_round_is_present(self):
        """`reviewer_runs` already means code review and `optimization report
        --json` is a public format, so the new cost arrives as new keys. A
        figure that silently grew would be a different bug, not a fix."""
        code = [round_event(reviewers=2, billed=500), round_event(reviewers=2, billed=500)]
        alone = opt_report.summarise_rounds(code)
        beside = opt_report.summarise_rounds([*code, design_event(reviewers=2, billed=9000)])
        for key in ("rounds", "ran", "reviewer_runs", "measured_runs", "billed_tokens"):
            self.assertEqual(beside[key], alone[key], key)
        self.assertEqual(beside["reviewer_runs"], 4)
        self.assertEqual(beside["billed_per_round"], 1000)

    def test_design_rounds_alone_leave_the_code_figures_at_zero(self):
        """Nothing was reviewed against a diff, so no level was asked anything
        -- and the levels tally has to stay empty rather than claim one."""
        report = opt_report.summarise_rounds([design_event(reviewers=2, billed=700)])
        self.assertEqual((report["rounds"], report["ran"], report["reviewer_runs"]), (0, 0, 0))
        self.assertEqual(report["billed_tokens"], 0)
        self.assertIsNone(report["billed_per_round"])
        self.assertEqual(report["levels"], {})
        self.assertEqual(report["design_billed_tokens"], 1400)

    def test_a_design_run_that_reported_no_usage_is_counted_but_not_summed(self):
        event = design_event(reviewers=0)
        event["reviewers"] = [{"usage": {}}, {"usage": {"billed_tokens": 500}}]
        report = opt_report.summarise_rounds([event])
        self.assertEqual((report["design_reviewer_runs"], report["design_measured_runs"]), (2, 1))
        self.assertEqual(report["design_billed_tokens"], 500)

    def test_no_design_round_reports_no_design_spend(self):
        report = opt_report.summarise_rounds([round_event(reviewers=2, billed=500)])
        self.assertEqual(report["design_rounds"], 0)
        self.assertEqual(report["design_reviewer_runs"], 0)
        self.assertEqual(report["design_billed_tokens"], 0)
        self.assertIsNone(report["design_billed_per_round"])

    def test_a_round_that_did_not_finish_is_not_a_round(self):
        """A round that raised or was abandoned after a kill billed nothing, so
        counting it in the divisor reports half of what the round that did run
        cost -- a per-round figure halved by a round that never ran."""
        events = [
            design_event(reviewers=2, billed=175_214),
            {"stage": "design_review", "status": "failed", "error": "boom"},
            {"stage": "design_review", "status": "abandoned", "reason": "killed"},
        ]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["design_rounds"], 1)
        self.assertEqual(report["design_billed_tokens"], 350_428)
        self.assertEqual(report["design_billed_per_round"], 350_428)

    def test_a_round_where_every_reviewer_failed_still_ran(self):
        """It cost its attempt: a round with zero runs, not a round that did
        not happen -- and the one worth printing, since it produced nothing."""
        report = opt_report.summarise_rounds([design_event(reviewers=0)])
        self.assertEqual((report["design_rounds"], report["design_reviewer_runs"]), (1, 0))
        self.assertIsNone(report["design_billed_per_round"])


def left_out(reviewer_id="sec"):
    return {"id": reviewer_id, "when": "high-risk", "runs": False, "reason": "no high-risk path matched"}


def added(reviewer_id="sec", reason="declared with --high-risk"):
    return {"id": reviewer_id, "when": "high-risk", "runs": True, "reason": reason}


class TestConditionalCounters(unittest.TestCase):
    def test_ok_and_refused_rounds_are_both_counted(self):
        """The decision was made and recorded either way."""
        refused = round_event(status=opt.REFUSED, reviewers=0, gate="refuse", conditional=[left_out()])
        refused["optimization"]["declared"] = True
        events = [
            round_event(conditional=[added()], declared=True),
            refused,
            round_event(conditional=[left_out()]),
        ]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["conditional"], {"added": 1, "left_out": 2, "declared_rounds": 2})

    def test_an_old_event_counts_as_no_conditional_reviewer(self):
        report = opt_report.summarise_rounds([round_event()])
        self.assertEqual(report["conditional"], {"added": 0, "left_out": 0, "declared_rounds": 0})

    def test_a_declaration_is_not_an_escalation(self):
        report = opt_report.summarise_rounds([round_event(conditional=[added()], declared=True)] * 2)
        self.assertEqual(report["escalated"], 0)
        self.assertEqual(report["escalation_patterns"], {})
        self.assertFalse(report["always_escalated"])

    def test_an_extra_pattern_hit_is_counted_like_any_other(self):
        hit = [{"path": "lib/providers/x.py", "pattern": "*/providers/*"}]
        report = opt_report.summarise_rounds([round_event(escalated=True, level="quality", high_risk=hit)])
        self.assertEqual(report["escalation_patterns"], {"*/providers/*": 1})
        self.assertTrue(report["always_escalated"])

    def test_a_path_scoped_record_counts_like_any_other(self):
        scoped = dict(added("db", "q.sql matches *.sql"), when="paths")
        report = opt_report.summarise_rounds(
            [round_event(conditional=[scoped, dict(left_out("db"), when="paths")])]
        )
        self.assertEqual(report["conditional"], {"added": 1, "left_out": 1, "declared_rounds": 0})


def round_with(usages, status="ok"):
    """A round whose reviewer usage is spelled out, rather than counted up."""
    event = round_event(status=status, reviewers=0)
    event["reviewers"] = [{"usage": dict(usage)} for usage in usages]
    return event


def design_with(usages):
    event = design_event(reviewers=0)
    event["reviewers"] = [{"usage": dict(usage)} for usage in usages]
    return event


class TestToolActivityInTheReport(unittest.TestCase):
    """Per run, over the runs that reported -- never over every reviewer run.

    Codex reports no tool activity, so a panel of one Claude and one Codex
    divided by `reviewer_runs` halves the figure for no reason but the panel's
    composition. The comparison this measurement exists for -- fewer tool calls
    once reviewers are handed the context they were re-reading -- would then
    move whenever a reviewer is added or dropped.
    """

    def test_a_silent_reviewer_stays_out_of_the_denominator(self):
        events = [round_with([{"tool_uses": 4, "tool_output_chars": 900}, {"billed_tokens": 100}])]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["reviewer_runs"], 2)
        self.assertEqual(report["tool_reported_runs"], 1)
        self.assertEqual(report["tool_uses"], 4)
        self.assertEqual(report["tool_uses_per_run"], 4.0)
        self.assertEqual(report["tool_output_chars_per_run"], 900.0)

    def test_a_reviewer_that_used_no_tools_is_in_it(self):
        """A measured zero is the result this counting exists to find."""
        events = [round_with([{"tool_uses": 6, "tool_output_chars": 600}, {"tool_uses": 0}])]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["tool_reported_runs"], 2)
        self.assertEqual(report["tool_uses_per_run"], 3.0)

    def test_nobody_reporting_gives_no_average_rather_than_zero(self):
        report = opt_report.summarise_rounds([round_event(reviewers=2, billed=500)])
        self.assertEqual(report["tool_reported_runs"], 0)
        self.assertIsNone(report["tool_uses_per_run"])
        self.assertIsNone(report["tool_output_chars_per_run"])

    def test_a_refused_round_contributes_nothing(self):
        events = [round_with([{"tool_uses": 4}], status=opt.REFUSED)]
        self.assertEqual(opt_report.summarise_rounds(events)["tool_reported_runs"], 0)

    def test_a_boolean_is_not_a_count(self):
        """``True`` is an ``int`` in Python, and would report one tool use."""
        report = opt_report.summarise_rounds([round_with([{"tool_uses": True}])])
        self.assertEqual(report["tool_reported_runs"], 0)

    def test_design_rounds_are_counted_under_their_own_keys(self):
        """The same split the billed figures already keep: a plan and a diff
        are not the same unit of work."""
        events = [
            round_with([{"tool_uses": 2, "tool_output_chars": 100}]),
            design_with([{"tool_uses": 10, "tool_output_chars": 5000}]),
        ]
        report = opt_report.summarise_rounds(events)
        self.assertEqual(report["tool_uses_per_run"], 2.0)
        self.assertEqual(report["design_tool_uses_per_run"], 10.0)
        self.assertEqual(report["design_tool_output_chars_per_run"], 5000.0)


#: A Claude reviewer counts tools and their output; an agy reviewer counts
#: tools only.
CLAUDE_TOOLS = {"tool_uses": 4, "tool_output_chars": 1000}
AGY_TOOLS = {"tool_uses": 2, "tool_output_chars": None}


def sized_round(*usages):
    """A code round of 2,000 changed chars whose reviewers reported ``usages``."""
    event = round_with(usages)
    for run in event["reviewers"]:
        run["change_chars"] = 2000
    return event


class TestOutputCharsPerRun(unittest.TestCase):
    """Output chars are divided by the runs that reported output, not by every
    run that reported tools: agy counts calls but not what they printed."""

    def test_output_chars_are_divided_by_the_runs_that_report_them(self):
        event = sized_round(CLAUDE_TOOLS, AGY_TOOLS)
        report = opt_report.summarise_rounds([event])
        self.assertEqual(report["tool_reported_runs"], 2)
        self.assertEqual(report["tool_uses_per_run"], 3.0)
        self.assertEqual(report["tool_output_reported_runs"], 1)
        self.assertEqual(report["tool_output_chars_per_run"], 1000.0)
        group = report["by_context"]["without"]
        self.assertEqual(group["tool_output_reported_runs"], 1)
        self.assertEqual(group["sized_output_runs"], 1)
        self.assertEqual(group["output_run_change_chars"], 2000)
        self.assertNotIn("sized_tool_runs", group)
        self.assertNotIn("tool_run_change_chars", group)
        self.assertEqual(group["tool_output_chars_per_run_per_1k_change_chars"], 500.0)
        self.assertEqual(group["tool_output_chars_per_run"], 1000.0)
        side = opt_report._pair_side_figures(event)
        self.assertEqual(side["tool_output_reported_runs"], 1)
        self.assertEqual(side["tool_uses_per_run"], 3.0)
        self.assertEqual(side["tool_output_chars_per_run"], 1000.0)

    def test_the_design_side_counts_output_runs(self):
        report = opt_report.summarise_rounds([design_with([CLAUDE_TOOLS, AGY_TOOLS])])
        self.assertEqual(report["design_tool_output_reported_runs"], 1)
        self.assertEqual(report["design_tool_output_chars_per_run"], 1000.0)

    def test_the_rows_say_how_many_runs_reported_output(self):
        report = dict(
            opt_report.summarise_rounds([sized_round(CLAUDE_TOOLS, AGY_TOOLS)]),
            scorecard=opt_report.reviewer_scorecard([]),
            architect_revisions=opt_report.architect_revisions([]),
        )
        text = "\n".join(optimization_render.report_lines(report, ".ai"))
        self.assertIn(", output chars over 1 run(s)", text)
        self.assertEqual(
            optimization_render._tools_row(report, "", report["reviewer_runs"]),
            "3.0 use(s)/run, 1,000.0 observed output chars/run "
            "(2 of 2 run(s) reported, output chars over 1 run(s))",
        )

    def test_a_round_of_claude_alone_has_no_output_suffix(self):
        event = sized_round(CLAUDE_TOOLS, dict(CLAUDE_TOOLS, tool_output_chars=3000))
        report = opt_report.summarise_rounds([event])
        self.assertEqual(report["tool_output_reported_runs"], report["tool_reported_runs"])
        group = report["by_context"]["without"]
        side = opt_report._pair_side_figures(event)
        rows = [
            optimization_render._tools_row(report, "", report["reviewer_runs"]),
            optimization_render._context_row(group, False),
        ]
        paired = {"pairs": [{"with": side, "without": side, "delta": {}}], "with": side, "without": side}
        rows.extend(optimization_render._paired_rows(paired))
        self.assertEqual(
            rows[0], "4.0 use(s)/run, 2,000.0 observed output chars/run (2 of 2 run(s) reported)"
        )
        for row in rows:
            self.assertNotIn("output chars over", row)

    def test_a_zero_output_count_is_a_report(self):
        """A Claude run that printed nothing has measured 0; agy has measured nothing."""
        report = opt_report.summarise_rounds(
            [sized_round(dict(CLAUDE_TOOLS, tool_output_chars=0), AGY_TOOLS)]
        )
        self.assertEqual(report["tool_output_reported_runs"], 1)
        self.assertEqual(report["tool_output_chars_per_run"], 0.0)
        self.assertEqual(report["by_context"]["without"]["tool_output_chars_per_run"], 0.0)
        self.assertIn(
            "0.0 observed output chars/run (2 of 2 run(s) reported, output chars over 1 run(s))",
            optimization_render._tools_row(report, "", report["reviewer_runs"]),
        )

    def test_pairs_sum_output_runs_over_a_mixed_panel(self):
        claude = dict(CLAUDE_TOOLS, billed_tokens=100)
        agy = dict(AGY_TOOLS, billed_tokens=100)
        events = []
        for snapshot, chars in (("a" * 64, 1000), ("b" * 64, 3000)):
            usages = [dict(claude, tool_output_chars=chars), agy]
            events.append(paired_round("none", usages, snapshot=snapshot))
            events.append(paired_round("enclosing", usages, snapshot=snapshot))
        report = opt_report.summarise_rounds(events)
        paired = report["paired"]
        self.assertEqual(paired["pairs_total"], 2)
        for name in ("with", "without"):
            side = paired[name]
            self.assertEqual(side["tool_reported_runs"], 4, name)
            self.assertEqual(side["tool_output_reported_runs"], 2, name)
            self.assertEqual(side["tool_output_chars_per_run"], 2000.0, name)
            self.assertEqual(side["tool_uses_per_run"], 3.0, name)
        text = "\n".join(optimization_render._paired_rows(paired))
        self.assertEqual(text.count("(2 of 2 run(s) reported, output chars over 1 run(s))"), 4)
        self.assertIn("3.0 use(s)/run, 2,000.0 observed output chars/run; without:", text)
        group = report["by_context"]["with"]
        self.assertEqual(group["tool_output_reported_runs"], 2)
        self.assertIn(
            "(4 of 4 run(s) reported, output chars over 2 run(s))",
            optimization_render._context_row(group, True),
        )

    def test_a_round_of_agy_alone_has_no_output_figure(self):
        event = sized_round(AGY_TOOLS)
        report = opt_report.summarise_rounds([event])
        self.assertIsNone(report["tool_output_chars_per_run"])
        group = report["by_context"]["without"]
        side = opt_report._pair_side_figures(event)
        rows = [
            optimization_render._tools_row(report, "", report["reviewer_runs"]),
            optimization_render._context_row(group, False),
            optimization_render._context_per_run_row(group),
        ]
        for row in rows:
            self.assertIn(" - observed output chars", row)
        paired = {"pairs": [{"with": side, "without": side, "delta": {}}], "with": side, "without": side}
        paired_text = "\n".join(optimization_render._paired_rows(paired))
        self.assertIn("- observed output chars/run", paired_text)


@unittest.skipUnless(has_git(), "git is required")
class TestTheReportCommand(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()
        self.workspace.ensure()

    def test_an_empty_log_says_so_instead_of_printing_a_table_of_zeroes(self):
        code, out, _ = run_cli("optimization", "report")
        self.assertEqual(code, 0)
        self.assertIn("No review rounds recorded", out)

    def test_it_reads_the_run_log_rather_than_the_ledger(self):
        """`budget reset` clears the ledger; the question spans workflows."""
        self.workspace.record_event("review", "ok", as_detail(round_event(reviewers=2, billed=700)))
        run_cli("budget", "reset")
        report = json.loads(run_cli("optimization", "report", "--json")[1])
        self.assertEqual(report["billed_tokens"], 1400)

    def test_it_reads_every_workflow_rather_than_only_this_one(self):
        """The reason it reads the run log at all is that a level's effect is a
        rate, and a rate needs rounds. 0.4.0 split the run log per workflow,
        which quietly narrowed this to a handful of rounds -- the very thing
        reading the log instead of the ledger was meant to avoid."""
        from orchestrator import workspace as ws_mod

        self.workspace.record_event("review", "ok", as_detail(round_event(reviewers=1, billed=500)))
        other = ws_mod.Workspace(self.project, workflow="elsewhere").ensure()
        other.record_event("review", "ok", as_detail(round_event(reviewers=1, billed=700)))
        report = json.loads(run_cli("optimization", "report", "--json")[1])
        self.assertEqual(report["rounds"], 2)
        self.assertEqual(report["billed_tokens"], 1200)

    def test_one_workflow_can_still_be_asked_about_on_its_own(self):
        """ "What did the level do in this piece of work" is a fair question
        too; it is just not the one the bare command answers."""
        from orchestrator import workspace as ws_mod

        self.workspace.record_event("review", "ok", as_detail(round_event(reviewers=1, billed=500)))
        other = ws_mod.Workspace(self.project, workflow="elsewhere").ensure()
        other.record_event("review", "ok", as_detail(round_event(reviewers=1, billed=700)))
        report = json.loads(run_cli("--workflow", "elsewhere", "optimization", "report", "--json")[1])
        self.assertEqual(report["rounds"], 1)
        self.assertEqual(report["billed_tokens"], 700)

    def test_the_empty_message_names_where_it_looked(self):
        _, out, _ = run_cli("optimization", "report")
        self.assertIn(".ai", out)

    def test_the_refusal_notice_names_the_command_that_fixes_it(self):
        self.workspace.record_event("review", "ok", as_detail(round_event(test_status="")))
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("state record test", out)

    def test_a_round_with_a_test_result_gets_no_notice(self):
        self.workspace.record_event("review", "ok", as_detail(round_event(test_status="ok")))
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("state record test", out)

    def test_the_report_says_the_level_never_applied(self):
        for _ in range(2):
            self.workspace.record_event(
                "review", "ok", as_detail(round_event(escalated=True, level="quality"))
            )
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("every round escalated", out)
        self.assertIn("never applied", out)

    def test_the_advice_names_both_pattern_lists(self):
        """An extra pattern escalates like any other, so narrowing only the
        built-in list would not bring the configured level back."""
        hit = [{"path": "lib/providers/x.py", "pattern": "*/providers/*"}]
        event = round_event(escalated=True, level="quality", high_risk=hit)
        for _ in range(2):
            self.workspace.record_event("review", "ok", as_detail(event))
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("*/providers/* x2", out)
        self.assertIn("optimization.high_risk_paths", out)
        self.assertIn("optimization.extra_high_risk_paths", out)

    def test_the_conditional_row_counts_added_left_out_and_declared(self):
        self.workspace.record_event(
            "review", "ok", as_detail(round_event(conditional=[added()], declared=True))
        )
        self.workspace.record_event("review", "ok", as_detail(round_event(conditional=[left_out()])))
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("conditional reviewers", out)
        self.assertIn("added x1, left out x1, declared with --high-risk x1", out)

    def test_a_log_without_conditional_reviewers_gets_no_row(self):
        self.workspace.record_event("review", "ok", as_detail(round_event()))
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("conditional reviewers", out)

    def test_a_refused_round_shows_up_in_the_summary(self):
        """It ran nothing, so it appears nowhere else in the final report --
        and what was skipped is exactly what that report has to name."""
        self.workspace.record_event(
            "review", opt.REFUSED, as_detail(round_event(status=opt.REFUSED, reviewers=0))
        )
        _, out, _ = run_cli("summary")
        self.assertIn("Optimization:", out)
        self.assertIn("1 round(s) not run", out)
        # Recorded with no refused_by, which reads as the gate's.
        self.assertIn("tests recorded as failing", out)

    def test_a_reduced_panel_shows_up_in_the_summary(self):
        """One reviewer is one opinion. A report that does not say so reads
        exactly like a report of two independent ones."""
        self.workspace.record_event("review", "ok", as_detail(round_event(reviewer_limit=1)))
        _, out, _ = run_cli("summary")
        self.assertIn("cut to one reviewer", out)

    def test_an_ordinary_run_gets_no_optimization_section(self):
        """Nothing was skipped or cut, so there is nothing to report."""
        self.workspace.record_event("review", "ok", as_detail(round_event()))
        _, out, _ = run_cli("summary")
        self.assertNotIn("Optimization:", out)

    def test_the_tool_row_prints_the_denominator_it_divided_by(self):
        """Uses per run over half a panel is a different claim from the same
        figure over all of it, and only the count beside it says which."""
        event = round_with([{"tool_uses": 4, "tool_output_chars": 900}, {"billed_tokens": 5}])
        self.workspace.record_event("review", "ok", as_detail(event))
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("Tool activity", out)
        self.assertIn("1 of 2 run(s) reported", out)
        self.assertIn("not source read", out)

    def test_a_log_with_no_tool_activity_gets_no_tool_row(self):
        """Nothing reported is not an average of zero, and a row of zeroes
        would read as one."""
        self.workspace.record_event("review", "ok", as_detail(round_event(reviewers=2, billed=700)))
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("Tool activity", out)

    def test_the_estimate_says_it_is_one(self):
        self.workspace.record_event("review", "ok", as_detail(round_event(reviewers=1, billed=900)))
        self.workspace.record_event(
            "review", opt.REFUSED, as_detail(round_event(status=opt.REFUSED, reviewers=0))
        )
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("Estimated saving", out)
        self.assertIn("unknowable", out)

    def test_both_stages_and_their_sum_are_shown(self):
        """One `Reviewer runs:` number that silently meant code review only is
        the bug: it answered 8 for a workflow that had run 12 reviewers."""
        self.workspace.record_event("review", "ok", as_detail(round_event(reviewers=2, billed=1000)))
        self.workspace.record_event("design_review", "ok", as_detail(design_event(reviewers=2, billed=3000)))
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("Reviewer runs: 4 (4 reported usage), 8,000 billed", out)
        self.assertIn("code review", out)
        self.assertIn("2 (2 reported usage), 2,000 billed over 1 round(s)", out)
        self.assertIn("design review", out)
        self.assertIn("6,000 billed over 1 round(s)", out)

    def test_a_project_with_design_review_off_sees_no_design_line(self):
        """A `0` row for a stage that never ran is noise pretending to be a
        measurement."""
        self.workspace.record_event("review", "ok", as_detail(round_event(reviewers=2, billed=1000)))
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("design", out)
        self.assertIn("Reviewer runs: 2 (2 reported usage), 2,000 billed", out)
        self.assertIn("2,000 billed per round that ran", out)

    def test_design_rounds_alone_are_reported_without_claiming_a_level(self):
        """No level decided anything for a plan, so there is no `levels in
        force` to print -- but 350,429 billed tokens still have to appear."""
        self.workspace.record_event("design_review", "ok", as_detail(design_event(reviewers=2, billed=3000)))
        code, out, _ = run_cli("optimization", "report")
        self.assertEqual(code, 0)
        self.assertNotIn("levels in force", out)
        self.assertNotIn("Review rounds recorded", out)
        self.assertIn("design review", out)
        self.assertIn("6,000 billed over 1 round(s)", out)

    def test_a_design_round_alone_is_not_an_empty_log(self):
        """It says what review cost, and a design round cost something."""
        self.workspace.record_event("design_review", "ok", as_detail(design_event(reviewers=1, billed=800)))
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("No review rounds recorded", out)

    def test_a_design_round_that_failed_prints_no_design_row(self):
        """`design review 0 (0 reported usage), 0 billed over 1 round(s)` is
        the zero pretending to be a measurement this report exists to avoid."""
        self.workspace.record_event("design_review", "failed", {"error": "boom"})
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("design review", out)
        self.assertIn("No review rounds recorded", out)

    def test_no_round_with_context_prints_no_context_block(self):
        self.workspace.record_event("review", "ok", as_detail(context_round(1000, [{"billed_tokens": 100}])))
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("Surrounding context", out)
        report = json.loads(run_cli("optimization", "report", "--json")[1])
        self.assertEqual(report["by_context"]["with"]["rounds"], 0)
        self.assertEqual(report["by_context"]["without"]["rounds"], 1)

    def test_a_round_with_context_prints_both_groups_and_the_per_run_lines(self):
        usage = {"billed_tokens": 1000, "tool_uses": 2, "tool_output_chars": 500}
        with_context = context_round(2000, [usage, usage], adopted=300, trimmed=40)
        self.workspace.record_event("review", "ok", as_detail(with_context))
        self.workspace.record_event("review", "ok", as_detail(context_round(2000, [usage])))
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("Surrounding context (review.context.surrounding), code review rounds only:", out)
        self.assertIn("with context", out)
        self.assertIn("without context", out)
        self.assertIn("300 context chars adopted, 40 left out", out)
        per_run = "per run and 1k chars of change (1 sized round(s), 2,000 chars): "
        self.assertIn(per_run + "500.0 billed over 2 billed run(s)", out)
        self.assertIn("250.0 observed output chars over 1 reporting run(s)", out)
        self.assertIn("compare the per-run lines", out)
        self.assertIn("Codex reports no tool activity", out)


def context_round(change_chars, usages, adopted=0, trimmed=0, summary=True, measurement=None, statuses=None):
    """A code round as `review run` records it with `review.context.surrounding` on.

    ``measurement`` is the block `review run --surrounding` adds, and with it
    each reviewer entry gets the id, provider, model, role and status a pair
    is compared on; ``statuses`` spells those out per entry.
    """
    event = round_with(usages)
    for index, run in enumerate(event["reviewers"]):
        if change_chars is not None:
            run["change_chars"] = change_chars
        if measurement is not None:
            run.update(
                {
                    "id": "r%d" % (index + 1),
                    "provider": "claude",
                    "model": "opus",
                    "role": "general",
                    "status": "ok",
                }
            )
        if statuses is not None:
            run["status"] = statuses[index]
    if measurement is not None:
        event["measurement"] = measurement
    if summary and (adopted or trimmed):
        event["surrounding"] = {
            "mode": "enclosing",
            "adopted_chars": adopted,
            "trimmed_chars": trimmed,
            "adopted": 1 if adopted else 0,
            "trimmed": 1 if trimmed else 0,
        }
    return event


class TestRoundsWithAndWithoutContext(unittest.TestCase):
    """The split `optimization report` compares, normalised by size and panel.

    The raw figures move with how big each change was and with how many
    reviewers ran it, and neither has anything to do with the context. So the
    comparison is per run and per 1k chars of change, over the rounds that
    recorded their size and the runs that reported each figure.
    """

    def test_a_round_is_split_on_its_own_summary(self):
        report = opt_report.summarise_rounds(
            [
                context_round(1000, [{"billed_tokens": 100}], adopted=50),
                context_round(1000, [{"billed_tokens": 100}]),
            ]
        )
        self.assertEqual(report["by_context"]["with"]["rounds"], 1)
        self.assertEqual(report["by_context"]["with"]["adopted_chars"], 50)
        self.assertEqual(report["by_context"]["without"]["rounds"], 1)

    def test_without_a_summary_the_reviewer_entries_decide(self):
        event = context_round(1000, [{"billed_tokens": 100}])
        event["reviewers"][0]["surrounding"] = {"mode": "enclosing", "adopted_chars": 70, "trimmed_chars": 0}
        report = opt_report.summarise_rounds([event])
        self.assertEqual(report["by_context"]["with"]["rounds"], 1)
        self.assertEqual(report["by_context"]["with"]["adopted_chars"], 70)

    def test_a_round_that_adopted_nothing_is_a_round_without(self):
        """File delivery, or a budget already spent: the setting was on and
        no reviewer was shown any context."""
        report = opt_report.summarise_rounds([context_round(1000, [{"billed_tokens": 100}], trimmed=900)])
        self.assertEqual(report["by_context"]["with"]["rounds"], 0)
        self.assertEqual(report["by_context"]["without"]["rounds"], 1)
        self.assertEqual(report["by_context"]["without"]["trimmed_chars"], 900)

    def test_refused_and_design_rounds_are_in_neither_group(self):
        refused = context_round(1000, [{"billed_tokens": 100}], adopted=50)
        refused["status"] = opt.REFUSED
        design = design_event()
        design["surrounding"] = {"adopted_chars": 50}
        report = opt_report.summarise_rounds([refused, design])
        for name in ("with", "without"):
            self.assertEqual(report["by_context"][name]["rounds"], 0)

    def test_nobody_reporting_tools_gives_no_tool_figures(self):
        report = opt_report.summarise_rounds([context_round(1000, [{"billed_tokens": 100}], adopted=5)])
        group = report["by_context"]["with"]
        self.assertIsNone(group["tool_uses_per_run"])
        self.assertIsNone(group["tool_output_chars_per_run"])
        self.assertIsNone(group["tool_output_chars_per_run_per_1k_change_chars"])
        self.assertEqual(group["billed_per_run_per_1k_change_chars"], 100.0)

    def test_a_round_with_no_recorded_size_is_left_out_of_the_normalised_figures(self):
        report = opt_report.summarise_rounds(
            [
                context_round(1000, [{"billed_tokens": 100}], adopted=5),
                context_round(None, [{"billed_tokens": 900}], adopted=5),
            ]
        )
        group = report["by_context"]["with"]
        self.assertEqual((group["rounds"], group["sized_rounds"]), (2, 1))
        self.assertEqual(group["billed_tokens"], 1000)
        self.assertEqual(group["sized_billed_tokens"], 100)
        self.assertEqual(group["change_chars"], 1000)
        self.assertEqual(group["billed_per_run_per_1k_change_chars"], 100.0)

    def test_the_per_run_figures_do_not_move_with_the_panel(self):
        """A panel cut to one reviewer is ordinary for a small change, and
        must not read as the context halving what a round costs."""
        usage = {"billed_tokens": 1000, "tool_uses": 3, "tool_output_chars": 600}
        report = opt_report.summarise_rounds(
            [
                context_round(2000, [usage, usage], adopted=100),
                context_round(2000, [usage]),
            ]
        )
        with_, without = report["by_context"]["with"], report["by_context"]["without"]
        self.assertNotEqual(with_["billed_tokens"], without["billed_tokens"])
        self.assertEqual(with_["billed_per_run_per_1k_change_chars"], 500.0)
        self.assertEqual(
            with_["billed_per_run_per_1k_change_chars"], without["billed_per_run_per_1k_change_chars"]
        )
        self.assertEqual(
            with_["tool_output_chars_per_run_per_1k_change_chars"],
            without["tool_output_chars_per_run_per_1k_change_chars"],
        )

    def test_a_run_that_billed_nothing_is_not_in_the_billed_weight(self):
        report = opt_report.summarise_rounds([context_round(1000, [{"billed_tokens": 400}, {}], adopted=5)])
        group = report["by_context"]["with"]
        self.assertEqual(group["billed_run_change_chars"], 1000)
        self.assertEqual(group["sized_billed_runs"], 1)
        self.assertEqual(group["billed_per_run_per_1k_change_chars"], 400.0)

    def test_a_run_reporting_no_tools_is_not_in_the_tool_weight(self):
        """Codex reports billed tokens and no tool activity at all."""
        claude = {"billed_tokens": 100, "tool_uses": 2, "tool_output_chars": 300}
        codex = {"billed_tokens": 100}
        report = opt_report.summarise_rounds([context_round(1000, [claude, codex], adopted=5)])
        group = report["by_context"]["with"]
        self.assertEqual(group["billed_run_change_chars"], 2000)
        self.assertEqual(group["output_run_change_chars"], 1000)
        self.assertEqual(group["tool_output_chars_per_run_per_1k_change_chars"], 300.0)


def measured(
    side, workflow="wf", snapshot="s" * 64, tree="t" * 40, head="h" * 40, base=None, epoch="e1", **inputs
):
    """The `measurement` block of a `review run --surrounding` event."""
    values = {
        "context_sha256": "",
        "max_findings": 12,
        "inline_chars": 60000,
        "max_chars": 200000,
        "force": False,
    }
    values.update(inputs)
    return {
        "surrounding": side,
        "snapshot": snapshot,
        "tree": tree,
        "head": head,
        "base": base,
        "workflow": workflow,
        "epoch": epoch,
        "rerun": False,
        "inputs": values,
    }


def paired_round(side, usages, at="2026-09-01T00:00:00Z", adopted=None, statuses=None, **block):
    """One side of a pair; the enclosing side adopts context unless told otherwise."""
    if adopted is None:
        adopted = 100 if side == "enclosing" else 0
    event = context_round(
        1000, usages, adopted=adopted, measurement=measured(side, **block), statuses=statuses
    )
    event["at"] = at
    return event


CLAUDE = {"billed_tokens": 1000, "tool_uses": 3, "tool_output_chars": 900}
CODEX = {"billed_tokens": 2000}


class TestPairedOnOneSnapshot(unittest.TestCase):
    """Two runs of one frozen snapshot, one with the context and one without.

    A pair is listed whatever it holds and counted only when nothing but the
    context differed: the panel, a delivered review from every run, the other
    prompt inputs -- and the context side adopted something.
    """

    def paired(self, *events):
        return opt_report.summarise_rounds(list(events))["paired"]

    def test_the_two_sides_of_one_snapshot_are_a_pair(self):
        paired = self.paired(
            paired_round("none", [dict(CLAUDE, billed_tokens=1200, tool_uses=5)]),
            paired_round("enclosing", [CLAUDE]),
        )
        self.assertEqual((paired["pairs_listed"], paired["pairs_total"]), (1, 1))
        (pair,) = paired["pairs"]
        self.assertTrue(pair["counted"])
        self.assertEqual(pair["workflow"], "wf")
        self.assertEqual(pair["snapshot"], "s" * 64)
        member = {"id": "r1", "provider": "claude", "model": "opus", "role": "general"}
        self.assertEqual(pair["panel"], [member])
        self.assertIsNone(pair["without_panel"])
        self.assertEqual(pair["adopted_chars"], 100)
        self.assertEqual(pair["change_chars"], 1000)
        expected = {"billed_per_run": -200.0, "tool_uses_per_run": -2.0, "tool_output_chars_per_run": 0.0}
        self.assertEqual(pair["delta"], expected)
        self.assertEqual(paired["with"]["billed_per_run"], 1000.0)
        self.assertEqual(paired["without"]["billed_per_run"], 1200.0)
        self.assertEqual(paired["delta"]["billed_per_run"], -200.0)
        self.assertEqual(paired["note"], opt_report.PAIRED_NOTE)

    def test_another_tree_or_workflow_is_not_the_same_snapshot(self):
        for other in ({"tree": "u" * 40}, {"workflow": "elsewhere"}, {"snapshot": "x" * 64}):
            paired = self.paired(paired_round("none", [CLAUDE]), paired_round("enclosing", [CLAUDE], **other))
            self.assertEqual(paired["pairs"], [], other)

    def test_another_epoch_is_still_a_pair_and_both_are_shown(self):
        paired = self.paired(
            paired_round("none", [CLAUDE], epoch="e1"), paired_round("enclosing", [CLAUDE], epoch="e2")
        )
        (pair,) = paired["pairs"]
        self.assertEqual(pair["epoch"], {"with": "e2", "without": "e1"})
        self.assertTrue(pair["counted"])

    def test_a_round_without_the_block_is_never_paired(self):
        plain = context_round(1000, [CLAUDE])
        paired = self.paired(plain, paired_round("enclosing", [CLAUDE]))
        self.assertEqual(paired["pairs_listed"], 0)
        self.assertEqual(paired["pairs_total"], 0)
        self.assertIsNone(paired["with"]["billed_per_run"])
        self.assertIsNone(paired["delta"]["billed_per_run"])

    def test_one_side_alone_is_not_a_pair(self):
        self.assertEqual(self.paired(paired_round("enclosing", [CLAUDE]))["pairs"], [])

    def test_the_latest_run_of_a_side_is_the_one_paired(self):
        paired = self.paired(
            paired_round("none", [dict(CLAUDE, billed_tokens=5000)], at="2026-09-01T00:00:00Z"),
            paired_round("none", [dict(CLAUDE, billed_tokens=1500)], at="2026-09-02T00:00:00Z"),
            paired_round("enclosing", [CLAUDE], at="2026-09-03T00:00:00Z"),
        )
        (pair,) = paired["pairs"]
        self.assertEqual(pair["without"]["billed_tokens"], 1500)
        self.assertEqual(pair["without"]["at"], "2026-09-02T00:00:00Z")

    def test_an_enclosing_run_that_adopted_nothing_is_listed_and_not_counted(self):
        paired = self.paired(paired_round("none", [CLAUDE]), paired_round("enclosing", [CLAUDE], adopted=0))
        (pair,) = paired["pairs"]
        self.assertTrue(pair["nothing_adopted"])
        self.assertFalse(pair["counted"])
        self.assertEqual(paired["pairs_total"], 0)
        self.assertEqual(paired["with"]["reviewer_runs"], 0)

    def test_the_same_id_on_another_model_is_another_panel(self):
        without = paired_round("none", [CLAUDE])
        without["reviewers"][0]["model"] = "sonnet"
        (pair,) = self.paired(without, paired_round("enclosing", [CLAUDE]))["pairs"]
        self.assertFalse(pair["same_panel"])
        self.assertFalse(pair["counted"])
        self.assertEqual(
            pair["without_panel"], [{"id": "r1", "provider": "claude", "model": "sonnet", "role": "general"}]
        )

    def test_the_same_reviewer_in_another_role_is_another_panel(self):
        """The role picks the prompt, so the two runs differed in more than the context."""
        without = paired_round("none", [CLAUDE])
        without["reviewers"][0]["role"] = "security"
        (pair,) = self.paired(without, paired_round("enclosing", [CLAUDE]))["pairs"]
        self.assertFalse(pair["same_panel"])
        self.assertFalse(pair["counted"])
        self.assertEqual(pair["without_panel"][0]["role"], "security")

    def test_a_run_that_did_not_deliver_leaves_the_pair_out(self):
        paired = self.paired(
            paired_round("none", [CLAUDE, CODEX]),
            paired_round("enclosing", [CLAUDE, CODEX], statuses=["ok", "failed"]),
        )
        (pair,) = paired["pairs"]
        self.assertTrue(pair["same_panel"])
        self.assertFalse(pair["delivered"])
        self.assertEqual(pair["undelivered"], [{"side": "with", "id": "r2", "status": "failed"}])
        self.assertFalse(pair["counted"])
        self.assertEqual(paired["pairs_total"], 0)

    def test_other_prompt_inputs_leave_the_pair_out(self):
        paired = self.paired(
            paired_round("none", [CLAUDE]),
            paired_round("enclosing", [CLAUDE], context_sha256="c" * 64, max_findings=8),
        )
        (pair,) = paired["pairs"]
        self.assertFalse(pair["same_inputs"])
        self.assertEqual(pair["inputs_differ"], ["context", "max_findings"])
        self.assertFalse(pair["counted"])

    def test_a_run_that_reported_no_usage_is_not_in_the_billed_divisor(self):
        (pair,) = self.paired(paired_round("none", [CLAUDE, {}]), paired_round("enclosing", [CLAUDE, {}]))[
            "pairs"
        ]
        self.assertEqual((pair["with"]["reviewer_runs"], pair["with"]["measured_runs"]), (2, 1))
        self.assertEqual(pair["with"]["billed_per_run"], 1000.0)

    def test_a_codex_run_is_not_in_the_tool_divisor(self):
        (pair,) = self.paired(
            paired_round("none", [CLAUDE, CODEX]), paired_round("enclosing", [CLAUDE, CODEX])
        )["pairs"]
        self.assertEqual(pair["with"]["tool_reported_runs"], 1)
        self.assertEqual(pair["with"]["tool_uses_per_run"], 3.0)
        self.assertEqual(pair["with"]["billed_per_run"], 1500.0)

    def test_a_side_with_nothing_to_divide_gives_no_delta(self):
        (pair,) = self.paired(paired_round("none", [CODEX]), paired_round("enclosing", [CODEX]))["pairs"]
        self.assertIsNone(pair["delta"]["tool_uses_per_run"])
        self.assertEqual(pair["delta"]["billed_per_run"], 0.0)

    def test_refused_and_design_rounds_are_not_paired(self):
        refused = paired_round("enclosing", [CLAUDE])
        refused["status"] = opt.REFUSED
        design = design_event()
        design["measurement"] = measured("enclosing")
        paired = self.paired(paired_round("none", [CLAUDE]), refused, design)
        self.assertEqual(paired["pairs"], [])

    def test_the_context_split_does_not_move(self):
        events = [paired_round("none", [CLAUDE]), paired_round("enclosing", [CLAUDE])]
        plain = [context_round(1000, [CLAUDE]), context_round(1000, [CLAUDE], adopted=100)]
        self.assertEqual(
            opt_report.summarise_rounds(events)["by_context"],
            opt_report.summarise_rounds(plain)["by_context"],
        )


@unittest.skipUnless(has_git(), "git is required")
class TestThePairedBlockInTheReport(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()
        self.workspace.ensure()

    def record(self, *events):
        for event in events:
            self.workspace.record_event("review", event["status"], as_detail(event))

    def test_a_counted_pair_is_printed_with_its_delta_and_its_limits(self):
        self.record(
            paired_round("none", [dict(CLAUDE, billed_tokens=1200)], workflow=self.workspace.workflow),
            paired_round("enclosing", [CLAUDE], workflow=self.workspace.workflow),
        )
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("Paired on one snapshot (--surrounding none vs enclosing", out)
        self.assertIn("  %s in %s   change 1,000 chars" % ("s" * 12, self.workspace.workflow), out)
        self.assertIn("      with:    1 run(s), 1,000 billed, 1,000.0 per run", out)
        self.assertIn("      delta:   -200.0 billed/run, 0.0 use(s)/run", out)
        self.assertIn("  total, 1 pair(s) counted", out)
        self.assertIn("small-sample observation, not a statistical result", out)
        report = json.loads(run_cli("optimization", "report", "--json")[1])
        self.assertEqual(report["paired"]["pairs_total"], 1)

    def test_each_reason_a_pair_is_left_out_is_named(self):
        without = paired_round("none", [CLAUDE, CODEX])
        without["reviewers"][1]["model"] = "gpt-4.1"
        self.record(
            without,
            paired_round(
                "enclosing", [CLAUDE, CODEX], adopted=0, statuses=["ok", "failed"], context_sha256="c"
            ),
        )
        _, out, _ = run_cli("optimization", "report")
        differ = "panels differ (without: r1 (claude, opus, general), r2 (claude, gpt-4.1, general))"
        self.assertIn(differ, out)
        self.assertIn("not delivered (with: r2 failed)", out)
        self.assertIn("inputs differ (context)", out)
        self.assertIn("nothing adopted", out)
        self.assertIn("  total, 0 pair(s) counted", out)

    def test_no_pair_prints_no_block(self):
        self.record(paired_round("enclosing", [CLAUDE]))
        _, out, _ = run_cli("optimization", "report")
        self.assertNotIn("Paired on one snapshot", out)

    def test_a_flat_workspace_names_no_workflow(self):
        self.record(
            paired_round("none", [CLAUDE], workflow=""), paired_round("enclosing", [CLAUDE], workflow="")
        )
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("  %s   change 1,000 chars" % ("s" * 12), out)
        self.assertNotIn("%s in " % ("s" * 12), out)


# --------------------------------------------------------------------------- scorecard

SHA = "a" * 64


def scored_run(reviewer_id, status="ok", billed=100, cost=None, snapshot=SHA[:12], slot=None, model=None):
    """A reviewer entry as a review event records it."""
    usage = {"billed_tokens": billed, "cost_usd": cost, "measured": bool(billed)}
    run = {"id": reviewer_id, "status": status, "snapshot": snapshot, "usage": usage}
    if slot:
        run["model_slot"] = slot
    if model:
        run["model"] = model
    return run


def scored_event(runs, round_id="r1", iteration=1, surrounding=None, rerun=False, stage="review"):
    event = {"stage": stage, "status": "ok", "iteration": iteration, "round_id": round_id, "reviewers": runs}
    if surrounding:
        event["measurement"] = {"surrounding": surrounding, "rerun": rerun}
    return event


def scored_finding(fid, key, reported_by, triage="needs-triage", set_at=None, duplicates=()):
    finding = {"id": fid, "key": key, "reported_by": list(reported_by), "triage": triage}
    if set_at:
        finding["triage_set_at"] = set_at
    if duplicates:
        finding["possible_duplicates"] = list(duplicates)
    return finding


def scored_round(findings=(), sha=SHA, round_id="r1", iteration=1, live=True, at="2026-09-01T00:00:00Z"):
    """A consolidated report in the shape ``review.recorded_rounds`` returns it."""
    snapshot = {"sha256": sha}
    if round_id:
        snapshot["round_id"] = round_id
    return {
        "generated_at": at,
        "iteration": iteration,
        "snapshot": snapshot,
        "findings": list(findings),
        "live": live,
    }


def scorecard(events, rounds, stage="code"):
    return opt_report.reviewer_scorecard(
        [{"workflow": "w", "stage": stage, "events": events, "rounds": rounds}]
    )


class TestMatchingEventsToRounds(unittest.TestCase):
    """Cost comes from the events and findings from the reports, so each
    figure is only honest if both describe the same rounds."""

    def test_a_round_id_matches_only_the_report_of_that_round(self):
        rounds = [scored_round(round_id="r1", live=False), scored_round(round_id="r2")]
        card = scorecard([scored_event([scored_run("a")], round_id="r1")], rounds)["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (1, 1))

    def test_an_event_without_a_round_id_matches_the_one_report_of_its_sha(self):
        """An event from before events carried the id, over a report that has one."""
        event = scored_event([scored_run("a")], round_id="")
        self.assertEqual(scorecard([event], [scored_round(round_id="rx")])["code"]["rounds_read"], 1)

    def test_an_unstamped_event_matches_the_live_report_of_its_iteration(self):
        event = scored_event([scored_run("a", snapshot="")], round_id="")
        self.assertEqual(scorecard([event], [scored_round()])["code"]["rounds_read"], 1)
        other = scored_event([scored_run("a", snapshot="")], round_id="", iteration=2)
        self.assertEqual(scorecard([other], [scored_round()])["code"]["rounds_read"], 0)

    def test_a_stamped_event_takes_the_live_report_before_an_unstamped_one(self):
        """Round 1 unstamped and round 2 stamped, and only round 2's report left."""
        first = scored_event([scored_run("a", snapshot="", billed=5)], round_id="")
        second = scored_event([scored_run("a", billed=7)], round_id="")
        card = scorecard([first, second], [scored_round()])["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (2, 1))
        self.assertEqual(card["panel"]["billed_tokens"], 7)

    def test_unstamped_events_of_one_iteration_are_one_round(self):
        events = [scored_event([scored_run("a", snapshot="")], round_id="") for _ in range(3)]
        card = scorecard(events, [scored_round()])["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (1, 1))
        self.assertEqual(card["panel"]["runs"], 3)

    def test_two_reports_of_one_sha_leave_an_event_without_a_round_id_unread(self):
        """Taking the newer would pin the old round's cost on the new round's findings."""
        rounds = [scored_round(round_id="", live=False), scored_round(round_id="r2")]
        old = scored_event([scored_run("a", billed=5)], round_id="")
        new = scored_event([scored_run("a", billed=7)], round_id="r2")
        card = scorecard([old, new], rounds)["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (2, 1))
        self.assertEqual(card["panel"]["billed_tokens"], 7)
        alone = scorecard([old], rounds)["code"]
        self.assertEqual(alone["rounds_read"], 0)
        self.assertEqual(alone["panel"]["billed_tokens"], 0)

    def test_one_sha_frozen_twice_is_two_rounds_with_their_own_cost(self):
        rounds = [
            scored_round([scored_finding("F1", "k1", ["a"], "accepted")], round_id="r1", live=False),
            scored_round([scored_finding("F1", "k2", ["a"], "accepted")], round_id="r2"),
        ]
        events = [
            scored_event([scored_run("a", billed=5)], round_id="r1"),
            scored_event([scored_run("a", billed=7)], round_id="r2"),
        ]
        card = scorecard(events, rounds)["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (2, 2))
        self.assertEqual(card["panel"]["billed_tokens"], 12)
        self.assertEqual(card["panel"]["accepted"], 2)

    def test_a_measured_pair_is_one_round_paid_twice(self):
        """The findings and triage are the second run's, the cost is both runs'."""
        first = [scored_run("a", billed=5), scored_run("b", billed=5)]
        second = [scored_run("a", billed=7), scored_run("b", billed=7)]
        events = [
            scored_event(first, surrounding="none"),
            scored_event(second, surrounding="enclosing", rerun=True),
        ]
        rounds = [scored_round([scored_finding("F1", "second", ["a"], "accepted")])]
        card = scorecard(events, rounds)["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (1, 1))
        self.assertEqual(card["rerun_rounds"], 1)
        self.assertEqual(card["panel"]["billed_tokens"], 24)
        self.assertEqual(card["panel"]["runs"], 4)
        self.assertEqual(card["findings"], 1)

    def test_a_measured_pair_with_no_report_is_one_hole(self):
        events = [
            scored_event([scored_run("a", billed=5)], surrounding="none"),
            scored_event([scored_run("a", billed=7)], surrounding="enclosing", rerun=True),
        ]
        card = scorecard(events, [])["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (1, 0))
        self.assertEqual(card["panel"]["billed_tokens"], 0)

    def test_a_rerun_with_only_is_the_same_round(self):
        events = [
            scored_event([scored_run("a", billed=5), scored_run("b", status="failed", billed=0)]),
            scored_event([scored_run("b", billed=7)]),
        ]
        card = scorecard(events, [scored_round()])["code"]
        self.assertEqual(card["rounds_recorded"], 1)
        self.assertEqual(card["panel"]["runs"], 3)
        self.assertEqual(card["panel"]["billed_tokens"], 12)
        self.assertEqual(card["reviewers"]["b"]["runs"], 2)

    def test_a_round_nobody_reviewed_is_counted_but_not_a_hole(self):
        """There was never a report to read, and its runs were still paid for."""
        event = scored_event([scored_run("a", status="failed", billed=0), scored_run("b", status="failed")])
        card = scorecard([event], [])["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"], card["rounds_unreviewed"]), (1, 0, 1))
        self.assertEqual(card["panel"]["runs"], 2)
        self.assertEqual(card["panel"]["failed_runs"], 2)
        self.assertEqual(card["panel"]["billed_tokens"], 100)

    def test_a_round_nobody_reviewed_is_not_read_even_with_a_report(self):
        """A code round keeps its id whether or not anyone returned, so it has one."""
        rounds = [scored_round([scored_finding("F1", "k", ["a"], "accepted")])]
        event = scored_event([scored_run("a", status="failed", billed=0)])
        card = scorecard([event], rounds)["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"], card["rounds_unreviewed"]), (1, 0, 1))
        self.assertEqual(card["findings"], 0)
        self.assertEqual(card["workflows_read"], 0)
        self.assertEqual((card["panel"]["runs"], card["panel"]["failed_runs"]), (1, 1))

    def test_a_round_with_no_report_leaves_its_cost_out_too(self):
        events = [
            scored_event([scored_run("a", billed=5)], round_id="r1"),
            scored_event([scored_run("a")], round_id="r2"),
        ]
        card = scorecard(events, [scored_round(round_id="r1")])["code"]
        self.assertEqual(card["rounds_recorded"] - card["rounds_read"] - card["rounds_unreviewed"], 1)
        self.assertEqual(card["panel"]["billed_tokens"], 5)

    def test_an_event_that_did_not_finish_is_not_a_round(self):
        event = dict(scored_event([scored_run("a")]), status="failed")
        self.assertEqual(scorecard([event], [scored_round()])["code"]["rounds_recorded"], 0)


class TestCountingFindingsOnce(unittest.TestCase):
    """A finding nobody fixed comes back every round, carrying its triage."""

    def outcome(self, first, second):
        rounds = [
            scored_round([first], round_id="r1", live=False, at="2026-09-01T00:00:00Z"),
            scored_round([second], round_id="r2", at="2026-09-02T00:00:00Z"),
        ]
        events = [
            scored_event([scored_run("a")], round_id="r1"),
            scored_event([scored_run("a")], round_id="r2"),
        ]
        panel = scorecard(events, rounds)["code"]["panel"]
        self.assertEqual(panel["reported"], 1)
        return {name for name in ("accepted", "rejected", "duplicate", "open") if panel[name]}

    def test_a_finding_in_two_rounds_is_one_finding(self):
        accepted = scored_finding("F1", "k", ["a"], "accepted", set_at="t1")
        self.assertEqual(self.outcome(accepted, accepted), {"accepted"})

    def test_a_rebuilt_default_does_not_undo_an_acceptance(self):
        self.assertEqual(
            self.outcome(scored_finding("F1", "k", ["a"], "accepted"), scored_finding("F2", "k", ["a"])),
            {"accepted"},
        )

    def test_putting_it_back_to_needs_triage_withdraws_the_acceptance(self):
        reopened = scored_finding("F1", "k", ["a"], "needs-triage", set_at="t2")
        self.assertEqual(self.outcome(scored_finding("F1", "k", ["a"], "accepted"), reopened), {"open"})

    def test_needs_investigation_is_a_decision_with_or_without_the_stamp(self):
        for set_at in (None, "t2"):
            later = scored_finding("F1", "k", ["a"], "needs-investigation", set_at=set_at)
            self.assertEqual(self.outcome(scored_finding("F1", "k", ["a"], "accepted"), later), {"open"})

    def test_a_later_decision_wins(self):
        accepted = scored_finding("F1", "k", ["a"], "accepted")
        rejected = scored_finding("F1", "k", ["a"], "rejected")
        self.assertEqual(self.outcome(accepted, rejected), {"rejected"})

    def test_rounds_written_in_one_second_are_ordered_by_their_events(self):
        """The archive lists rounds by file name, and ``generated_at`` ties."""
        rounds = [
            scored_round([scored_finding("F1", "k", ["a"], "rejected")], round_id="r2", live=False),
            scored_round([scored_finding("F1", "k", ["a"], "accepted")], round_id="r1", live=False),
        ]
        events = [
            scored_event([scored_run("a")], round_id="r1"),
            scored_event([scored_run("a")], round_id="r2"),
        ]
        panel = scorecard(events, rounds)["code"]["panel"]
        self.assertEqual((panel["accepted"], panel["rejected"]), (0, 1))

    def test_never_decided_is_open(self):
        undecided = scored_finding("F1", "k", ["a"])
        self.assertEqual(self.outcome(undecided, undecided), {"open"})

    def test_a_finding_reported_by_two_counts_once_for_each_and_once_for_the_panel(self):
        rounds = [scored_round([scored_finding("F1", "k", ["a", "b"], "accepted")])]
        card = scorecard([scored_event([scored_run("a"), scored_run("b")])], rounds)["code"]
        self.assertEqual(card["reviewers"]["a"]["reported"], 1)
        self.assertEqual(card["reviewers"]["b"]["reported"], 1)
        self.assertEqual(card["panel"]["reported"], 1)
        self.assertEqual(card["reviewers"]["a"]["alone"], 0)


class TestFoundAlone(unittest.TestCase):
    """An upper bound on what dropping a reviewer would lose."""

    def card(self, *findings):
        rounds = [scored_round(list(findings))]
        return scorecard([scored_event([scored_run("a"), scored_run("b")])], rounds)["code"]["reviewers"]

    def test_a_finding_nobody_linked_is_found_alone(self):
        card = self.card(scored_finding("F1", "k1", ["a"], "accepted"))
        self.assertEqual((card["a"]["alone"], card["a"]["alone_accepted"]), (1, 1))

    def test_the_other_reviewers_copy_triaged_duplicate_takes_it_out(self):
        card = self.card(
            scored_finding("F1", "k1", ["a"], "accepted", duplicates=["F2"]),
            scored_finding("F2", "k2", ["b"], "duplicate", duplicates=["F1"]),
        )
        self.assertEqual(card["a"]["alone"], 0)
        self.assertEqual(card["b"]["alone"], 0)

    def test_being_the_duplicate_of_an_accepted_one_takes_it_out_too(self):
        card = self.card(
            scored_finding("F1", "k1", ["a"], "duplicate", duplicates=["F2"]),
            scored_finding("F2", "k2", ["b"], "accepted", duplicates=["F1"]),
        )
        self.assertEqual(card["a"]["alone"], 0)

    def test_a_link_between_one_reviewers_own_findings_does_not(self):
        card = self.card(
            scored_finding("F1", "k1", ["a"], "accepted", duplicates=["F2"]),
            scored_finding("F2", "k2", ["a"], "duplicate", duplicates=["F1"]),
        )
        self.assertEqual(card["a"]["alone"], 2)

    def test_a_link_nobody_triaged_duplicate_does_not(self):
        card = self.card(
            scored_finding("F1", "k1", ["a"], "accepted", duplicates=["F2"]),
            scored_finding("F2", "k2", ["b"], "accepted", duplicates=["F1"]),
        )
        self.assertEqual(card["a"]["alone"], 1)

    def test_ids_are_resolved_inside_their_own_round(self):
        """F2 in the second round is a different finding from F2 in the first."""
        first = scored_round(
            [
                scored_finding("F1", "k1", ["a"], "accepted", duplicates=["F2"]),
                scored_finding("F2", "k2", ["a"], "accepted"),
            ],
            round_id="r1",
            live=False,
        )
        second = scored_round([scored_finding("F2", "k3", ["b"], "duplicate")], round_id="r2")
        events = [
            scored_event([scored_run("a")], round_id="r1"),
            scored_event([scored_run("b")], round_id="r2"),
        ]
        card = scorecard(events, [first, second])["code"]["reviewers"]
        self.assertEqual(card["a"]["alone"], 2)


class TestScorecardFigures(unittest.TestCase):
    def card(self, accepted=0, rejected=0, duplicate=0, runs=None):
        findings = []
        for status, count in (("accepted", accepted), ("rejected", rejected), ("duplicate", duplicate)):
            findings += [scored_finding("F", "%s%d" % (status, n), ["a"], status) for n in range(count)]
        event = scored_event(runs or [scored_run("a", billed=1000, cost=1.0)])
        return scorecard([event], [scored_round(findings)])["code"]

    def test_a_rate_needs_ten_decided_findings(self):
        self.assertIsNone(self.card(accepted=5, rejected=4)["reviewers"]["a"]["rejection_rate"])
        self.assertEqual(self.card(accepted=6, rejected=4)["reviewers"]["a"]["rejection_rate"], 0.4)

    def test_a_per_accepted_figure_needs_ten_accepted(self):
        few = self.card(accepted=9, rejected=5)["reviewers"]["a"]
        self.assertIsNone(few["billed_per_accepted"])
        self.assertIsNone(few["cost_per_accepted"])
        enough = self.card(accepted=10)["reviewers"]["a"]
        self.assertEqual(enough["billed_per_accepted"], 100)
        self.assertEqual(enough["cost_per_accepted"], 0.1)

    def test_a_reviewer_that_prices_nothing_has_no_cost_per_accepted(self):
        """Codex: zero dollars is not a price, and $0 per accepted would say it was."""
        card = self.card(accepted=10, runs=[scored_run("a", billed=1000, cost=None)])["reviewers"]["a"]
        self.assertEqual(card["billed_per_accepted"], 100)
        self.assertIsNone(card["cost_per_accepted"])
        self.assertEqual(card["priced_runs"], 0)

    def test_a_failed_run_is_a_run_that_cost_nothing(self):
        card = self.card(runs=[scored_run("a", billed=1000), scored_run("b", status="failed", billed=0)])
        self.assertEqual((card["reviewers"]["b"]["runs"], card["reviewers"]["b"]["failed_runs"]), (1, 1))
        self.assertEqual(card["reviewers"]["b"]["billed_tokens"], 0)
        self.assertEqual(card["panel"]["runs"], 2)

    def test_code_and_design_are_kept_apart_and_added_only_in_the_total(self):
        code = {
            "workflow": "w",
            "stage": "code",
            "events": [scored_event([scored_run("a", billed=10)])],
            "rounds": [scored_round([scored_finding("F1", "k", ["a"], "accepted")])],
        }
        design = {
            "workflow": "w",
            "stage": "design",
            "events": [scored_event([scored_run("a", billed=20)], stage="design_review")],
            "rounds": [scored_round([scored_finding("F1", "k", ["a"], "accepted")])],
        }
        card = opt_report.reviewer_scorecard([code, design])
        self.assertEqual(card["code"]["panel"]["billed_tokens"], 10)
        self.assertEqual(card["design"]["panel"]["billed_tokens"], 20)
        self.assertEqual(card["total"]["billed_tokens"], 30)
        self.assertEqual(card["total"]["accepted"], 2)
        self.assertEqual(card["total"]["rounds_read"], 2)

    def test_the_total_of_one_stage_is_that_stage(self):
        code = {
            "workflow": "w",
            "stage": "code",
            "events": [scored_event([scored_run("a", billed=10)])],
            "rounds": [scored_round([scored_finding("F1", "k", ["a"], "rejected")])],
        }
        card = opt_report.reviewer_scorecard([code])
        for field in ("billed_tokens", "runs", "reported", "rejected"):
            self.assertEqual(card["total"][field], card["code"]["panel"][field])
        self.assertEqual(card["total"]["rounds_recorded"], card["code"]["rounds_recorded"])


def conditional_event(runs, records, round_id="r1", at=None):
    """A code-review event whose round decided the given conditional reviewers."""
    event = scored_event(runs, round_id=round_id)
    event["optimization"] = {"conditional": [dict(record) for record in records]}
    if at:
        event["at"] = at
    return event


def condition(reviewer_id, runs, when="high-risk"):
    return {"id": reviewer_id, "when": when, "runs": runs, "reason": "test"}


class TestScorecardLeftOutRounds(unittest.TestCase):
    """A conditional reviewer's row says how many rounds it sat out."""

    def three_rounds(self, events):
        rounds = [
            scored_round(round_id="r1", live=False),
            scored_round(round_id="r2", live=False),
            scored_round(round_id="r3"),
        ]
        return scorecard(events, rounds)["code"]

    def test_a_reviewer_run_once_and_left_out_twice(self):
        events = [
            conditional_event([scored_run("a"), scored_run("s")], [condition("s", True)], "r1"),
            conditional_event([scored_run("a")], [condition("s", False)], "r2"),
            conditional_event([scored_run("a")], [condition("s", False)], "r3"),
        ]
        card = self.three_rounds(events)
        group = card["reviewers"]["s"]
        self.assertEqual((group["runs"], group["left_out_rounds"], group["when"]), (1, 2, "high-risk"))
        rows = "\n".join(optimization_render._scorecard_rows({"code": card}))
        self.assertIn("(when: high-risk; left out of 2 round(s))", rows)

    def test_a_reviewer_left_out_of_every_round_still_has_a_row(self):
        events = [
            conditional_event([scored_run("a")], [condition("s", False)], round_id)
            for round_id in ("r1", "r2", "r3")
        ]
        card = self.three_rounds(events)
        group = card["reviewers"]["s"]
        self.assertEqual((group["runs"], group["reported"], group["left_out_rounds"]), (0, 0, 3))
        rows = optimization_render._scorecard_rows({"code": card})
        self.assertTrue(any(line.lstrip().startswith("s ") for line in rows))
        self.assertIn("left out of 3 round(s)", "\n".join(rows))

    def test_a_reviewer_run_by_a_later_event_of_the_round_was_not_left_out(self):
        """Left out of the panel, then run on its own with ``--only``."""
        events = [
            conditional_event([scored_run("a")], [condition("s", False)]),
            conditional_event([scored_run("s")], []),
        ]
        group = scorecard(events, [scored_round()])["code"]["reviewers"]["s"]
        self.assertEqual((group["runs"], group["left_out_rounds"]), (1, 0))

    def test_a_round_is_sat_out_once_however_many_events_it_has(self):
        events = [
            conditional_event([scored_run("a")], [condition("s", False)]),
            conditional_event([scored_run("a")], [condition("s", False)]),
        ]
        group = scorecard(events, [scored_round()])["code"]["reviewers"]["s"]
        self.assertEqual(group["left_out_rounds"], 1)

    def test_a_paths_reviewer_says_so(self):
        events = [conditional_event([scored_run("a")], [condition("s", False, when="paths")])]
        group = scorecard(events, [scored_round()])["code"]["reviewers"]["s"]
        self.assertEqual(group["when"], "paths")

    def test_the_condition_is_the_one_of_the_latest_round(self):
        events = [
            conditional_event([scored_run("a")], [condition("s", False)], "r1", at="2026-09-01T00:00:00Z"),
            conditional_event([scored_run("a")], [condition("s", False)], "r2", at="2026-09-01T01:00:00Z"),
            conditional_event(
                [scored_run("a")], [condition("s", False, when="paths")], "r3", at="2026-09-01T02:00:00Z"
            ),
        ]
        group = self.three_rounds(events)["reviewers"]["s"]
        self.assertEqual((group["when"], group["left_out_rounds"]), ("paths", 3))
        self.assertNotIn("when_at", group)

    def test_the_newer_workflow_s_condition_wins_though_it_is_read_first(self):
        """Workflows arrive most recently active first."""
        newer = {
            "workflow": "new",
            "stage": "code",
            "events": [
                conditional_event(
                    [scored_run("a")], [condition("s", False, when="paths")], at="2026-09-02T00:00:00Z"
                )
            ],
            "rounds": [scored_round()],
        }
        older = {
            "workflow": "old",
            "stage": "code",
            "events": [
                conditional_event([scored_run("a")], [condition("s", False)], at="2026-09-01T00:00:00Z")
            ],
            "rounds": [scored_round()],
        }
        group = opt_report.reviewer_scorecard([newer, older])["code"]["reviewers"]["s"]
        self.assertEqual((group["when"], group["left_out_rounds"]), ("paths", 2))

    def test_an_event_with_no_time_loses_to_one_with(self):
        dated = {
            "workflow": "new",
            "stage": "code",
            "events": [
                conditional_event(
                    [scored_run("a")], [condition("s", False, when="paths")], at="2026-09-02T00:00:00Z"
                )
            ],
            "rounds": [scored_round()],
        }
        undated = {
            "workflow": "old",
            "stage": "code",
            "events": [conditional_event([scored_run("a")], [condition("s", False)])],
            "rounds": [scored_round()],
        }
        group = opt_report.reviewer_scorecard([dated, undated])["code"]["reviewers"]["s"]
        self.assertEqual(group["when"], "paths")

    def test_an_unconditional_reviewer_is_unchanged(self):
        events = [conditional_event([scored_run("a")], [condition("s", False)])]
        card = scorecard(events, [scored_round()])["code"]
        self.assertNotIn("when", card["reviewers"]["a"])
        self.assertNotIn("left_out_rounds", card["reviewers"]["a"])
        self.assertNotIn("when", card["panel"])
        rows = optimization_render._scorecard_rows({"code": card})
        index = next(i for i, line in enumerate(rows) if line.lstrip().startswith("a "))
        self.assertNotIn("when:", rows[index + 1])

    def test_an_event_without_a_record_changes_nothing(self):
        events = [scored_event([scored_run("a")])]
        plain = scorecard(events, [scored_round()])
        self.assertNotIn("when", plain["code"]["reviewers"]["a"])
        self.assertEqual(list(plain["code"]["reviewers"]), ["a"])

    def test_a_round_left_out_of_the_count_is_not_counted(self):
        """A hole: its events have no report, so neither its spend nor its sitting out is in."""
        events = [
            conditional_event([scored_run("a")], [condition("s", False)], "r1"),
            conditional_event([scored_run("a")], [condition("s", False)], "r9"),
        ]
        card = scorecard(events, [scored_round(round_id="r1")])["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (2, 1))
        self.assertEqual(card["reviewers"]["s"]["left_out_rounds"], 1)


HIGH = opt.HIGH_RISK_SLOT
SCORE_ROW = "  %-22s %s"


def slot_rounds(*findings):
    """One report per round, ``r1`` onwards, the last one live."""
    last = len(findings)
    return [
        scored_round(list(found), round_id="r%d" % number, live=number == last)
        for number, found in enumerate(findings, 1)
    ]


class TestScorecardModelSlots(unittest.TestCase):
    """A seat's usual and high-risk model are scored apart, so a cheap model on
    ordinary rounds can be read against an expensive one on risky ones."""

    def two_slots(self):
        events = [
            scored_event([scored_run("a", billed=100, cost=0.5, model="sonnet")], round_id="r1"),
            scored_event([scored_run("a", billed=300, cost=1.5, slot=HIGH, model="opus")], round_id="r2"),
        ]
        rounds = slot_rounds(
            [scored_finding("F1", "k1", ["a"], "accepted")],
            [scored_finding("F1", "k1", ["a"], "accepted"), scored_finding("F2", "k2", ["a"], "rejected")],
        )
        return scorecard(events, rounds)["code"]

    def test_runs_are_summed_per_slot_and_add_up_to_the_reviewer(self):
        group = self.two_slots()["reviewers"]["a"]
        usual, high = group["models"]["usual"], group["models"]["high-risk"]
        self.assertEqual(list(group["models"]), ["usual", "high-risk"])
        for field in ("runs", "measured_runs", "priced_runs", "billed_tokens", "reported", "accepted"):
            self.assertEqual(usual[field] + high[field], group[field], field)
        self.assertAlmostEqual(usual["cost_usd"] + high["cost_usd"], group["cost_usd"])
        self.assertEqual(usual["alone"] + high["alone"], group["alone"])
        self.assertEqual((usual["billed_tokens"], high["billed_tokens"]), (100, 300))

    def test_old_records_without_a_slot_count_as_usual(self):
        events = [scored_event([scored_run("a", billed=100, cost=0.5)])]
        group = scorecard(events, [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])])["code"]
        group = group["reviewers"]["a"]
        self.assertEqual(list(group["models"]), ["usual"])
        usual = group["models"]["usual"]
        for field, value in group.items():
            if field != "models":
                self.assertEqual(usual[field], value, field)
        self.assertEqual(usual["by_model"], {"?": 1})

    def test_a_finding_is_attributed_to_the_slot_of_the_run_that_first_reported_it(self):
        models = self.two_slots()["reviewers"]["a"]["models"]
        self.assertEqual((models["usual"]["reported"], models["usual"]["accepted"]), (1, 1))
        self.assertEqual((models["high-risk"]["reported"], models["high-risk"]["rejected"]), (1, 1))

    def test_a_seat_that_ran_on_both_slots_across_rounds(self):
        events = [
            scored_event([scored_run("a", billed=100, cost=0.5)], round_id="r1"),
            scored_event([scored_run("a", billed=300, cost=1.5, slot=HIGH)], round_id="r2"),
            scored_event([scored_run("a", billed=100, cost=0.5)], round_id="r3"),
        ]
        first = [scored_finding("F%d" % n, "u%d" % n, ["a"], "accepted") for n in range(10)]
        risky = [scored_finding("F%d" % n, "h%d" % n, ["a"], "accepted") for n in range(3)]
        risky.append(scored_finding("F3", "h3", ["a"], "rejected"))
        rounds = slot_rounds(first, risky, [scored_finding("F1", "u10", ["a"], "accepted")])
        group = scorecard(events, rounds)["code"]["reviewers"]["a"]
        usual, high = group["models"]["usual"], group["models"]["high-risk"]
        self.assertEqual((usual["runs"], usual["billed_tokens"], usual["cost_usd"]), (2, 200, 1.0))
        self.assertEqual((high["runs"], high["billed_tokens"], high["cost_usd"]), (1, 300, 1.5))
        self.assertEqual((usual["reported"], usual["accepted"]), (11, 11))
        self.assertEqual((usual["alone"], usual["alone_accepted"]), (11, 11))
        self.assertEqual((high["reported"], high["rejected"]), (4, 1))
        self.assertEqual((high["alone"], high["alone_accepted"]), (4, 3))
        # Eleven accepted on the usual slot are enough for its rates; four decided on the other are not.
        self.assertEqual((usual["rejection_rate"], usual["billed_per_accepted"]), (0.0, 18))
        self.assertEqual(usual["cost_per_accepted"], 0.0909)
        self.assertIsNone(high["rejection_rate"])
        self.assertIsNone(high["billed_per_accepted"])
        self.assertEqual((group["rejection_rate"], group["billed_per_accepted"]), (0.067, 35))

    def test_a_merged_finding_credits_each_reporter_s_own_slot(self):
        events = [scored_event([scored_run("a"), scored_run("b", slot=HIGH)])]
        merged = scored_finding("F1", "k1", ["a", "b"], "accepted")
        card = scorecard(events, [scored_round([merged])])["code"]
        a, b = card["reviewers"]["a"]["models"], card["reviewers"]["b"]["models"]
        self.assertEqual((list(a), list(b)), (["usual"], ["high-risk"]))
        self.assertEqual((a["usual"]["accepted"], a["usual"]["alone"]), (1, 0))
        self.assertEqual((b["high-risk"]["accepted"], b["high-risk"]["alone"]), (1, 0))

    def test_a_reporter_with_no_run_in_the_round_counts_as_usual(self):
        """A stale report consolidated into a round its reviewer did not run in."""
        events = [scored_event([scored_run("a", slot=HIGH)])]
        merged = scored_finding("F1", "k1", ["a", "z"], "accepted")
        card = scorecard(events, [scored_round([merged])])["code"]
        z = card["reviewers"]["z"]["models"]
        self.assertEqual(list(z), ["usual"])
        self.assertEqual((z["usual"]["runs"], z["usual"]["reported"], z["usual"]["by_model"]), (0, 1, {}))
        self.assertEqual(card["reviewers"]["a"]["models"]["high-risk"]["reported"], 1)

    def test_a_later_event_of_the_round_decides_the_slot(self):
        """``--high-risk`` on an ``--only`` re-run: each run's spend stays with its own slot."""
        events = [
            scored_event([scored_run("a", billed=100)]),
            scored_event([scored_run("a", billed=300, slot=HIGH)]),
        ]
        card = scorecard(events, [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])])["code"]
        models = card["reviewers"]["a"]["models"]
        self.assertEqual((models["usual"]["runs"], models["usual"]["billed_tokens"]), (1, 100))
        self.assertEqual((models["high-risk"]["runs"], models["high-risk"]["billed_tokens"]), (1, 300))
        self.assertEqual((models["usual"]["reported"], models["high-risk"]["reported"]), (0, 1))

    def test_a_later_run_that_did_not_review_does_not_take_the_findings(self):
        """A failed re-run returned nothing; what was reported came from the run that reviewed."""
        events = [
            scored_event([scored_run("a", billed=100)]),
            scored_event([scored_run("a", status="failed", billed=300, slot=HIGH)]),
        ]
        card = scorecard(events, [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])])["code"]
        models = card["reviewers"]["a"]["models"]
        self.assertEqual((models["usual"]["reported"], models["high-risk"]["reported"]), (1, 0))
        self.assertEqual((models["high-risk"]["runs"], models["high-risk"]["failed_runs"]), (1, 1))

    def test_a_later_run_that_reviewed_wins_over_an_earlier_failure(self):
        events = [
            scored_event([scored_run("a", status="failed")]),
            scored_event([scored_run("a", slot=HIGH)]),
        ]
        card = scorecard(events, [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])])["code"]
        models = card["reviewers"]["a"]["models"]
        self.assertEqual((models["usual"]["reported"], models["high-risk"]["reported"]), (0, 1))

    def test_a_finding_carried_into_a_risky_round_stays_with_its_first_slot(self):
        """Usual in r1, high-risk in r2: ``k1`` counts once, for the slot that found it."""
        events = [
            scored_event([scored_run("a")], round_id="r1"),
            scored_event([scored_run("a", slot=HIGH), scored_run("b", slot=HIGH)], round_id="r2"),
        ]
        rounds = slot_rounds(
            [scored_finding("F1", "k1", ["a"], "accepted")],
            [scored_finding("F1", "k1", ["a", "b"], "accepted")],
        )
        card = scorecard(events, rounds)["code"]
        a, b = card["reviewers"]["a"]["models"], card["reviewers"]["b"]["models"]
        self.assertEqual((a["usual"]["reported"], a["high-risk"]["reported"]), (1, 0))
        self.assertEqual(a["usual"]["accepted"], 1)
        self.assertEqual(list(b), ["high-risk"])
        self.assertEqual((b["high-risk"]["reported"], b["high-risk"]["accepted"]), (1, 1))

    def test_an_unknown_slot_value_counts_as_usual(self):
        bogus = scored_run("a")
        bogus["model_slot"] = "bogus"
        empty = scored_run("a")
        empty["model_slot"] = None
        card = scorecard([scored_event([bogus, empty])], [scored_round()])["code"]
        models = card["reviewers"]["a"]["models"]
        self.assertEqual(list(models), ["usual"])
        self.assertEqual(models["usual"]["runs"], 2)

    def test_by_model_counts_runs_per_model_display(self):
        """Before the presets changed, a usual slot could run opus; the count says so."""
        events = [
            scored_event([scored_run("a", model="opus")], round_id="r1"),
            scored_event([scored_run("a", model="sonnet")], round_id="r2"),
            scored_event([scored_run("a", model="sonnet")], round_id="r3"),
        ]
        card = scorecard(events, slot_rounds([], [], []))["code"]
        self.assertEqual(card["reviewers"]["a"]["models"]["usual"]["by_model"], {"opus": 1, "sonnet": 2})

    def test_per_run_figures_are_none_without_a_divisor(self):
        unmeasured = scorecard([scored_event([scored_run("a", billed=0)])], [scored_round()])["code"]
        group = unmeasured["reviewers"]["a"]
        usual = group["models"]["usual"]
        self.assertEqual((group["billed_per_run"], group["cost_per_run"]), (None, None))
        self.assertEqual((usual["billed_per_run"], usual["cost_per_run"]), (None, None))
        events = [scored_event([scored_run("a", billed=100, cost=0.5), scored_run("a", billed=300)])]
        group = scorecard(events, [scored_round()])["code"]["reviewers"]["a"]
        self.assertEqual((group["billed_per_run"], group["cost_per_run"]), (200, 0.5))

    def test_per_run_figures_floor_the_tokens_and_round_the_cost(self):
        events = [
            scored_event(
                [
                    scored_run("a", billed=100, cost=0.1),
                    scored_run("a", billed=301, cost=0.2),
                    scored_run("a", billed=0, cost=0.4),
                ]
            )
        ]
        group = scorecard(events, [scored_round()])["code"]["reviewers"]["a"]
        usual = group["models"]["usual"]
        for figures in (group, usual):
            self.assertEqual(figures["billed_per_run"], 200)
            self.assertIsInstance(figures["billed_per_run"], int)
            self.assertEqual(figures["cost_per_run"], 0.2333)

    def test_panel_and_total_carry_no_models(self):
        events = [conditional_event([scored_run("a", slot=HIGH)], [condition("s", False)])]
        card = scorecard(events, [scored_round()])
        self.assertNotIn("models", card["code"]["panel"])
        self.assertNotIn("models", card["total"])
        self.assertIn("billed_per_run", card["code"]["panel"])
        # A seat that sat every round out ran on no slot.
        self.assertEqual(card["code"]["reviewers"]["s"]["models"], {})

    def test_render_prints_no_slot_rows_for_a_usual_only_seat(self):
        events = [scored_event([scored_run("a", billed=100, cost=0.5, model="sonnet")])]
        card = scorecard(events, [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])])["code"]
        rows = optimization_render._scorecard_rows({"code": card})
        self.assertFalse(any("usual" in line for line in rows))
        self.assertFalse(any("per run" in line for line in rows))

    def test_render_prints_a_row_per_slot_with_model_label(self):
        rows = optimization_render._scorecard_rows({"code": self.two_slots()})
        withheld = "; rates withheld under 10 decided"
        counts = "%d reported: %d accepted, %d rejected, 0 duplicate, 0 open; %d found alone (%s)"
        # The fixture's findings carry no severity, so the accepted one is split as other.
        per_run = "1 run(s), %d billed, %d per run, $%.2f over 1 priced run(s), $%.2f per run" + withheld
        expected = [
            ("a", counts % (2, 1, 1, 2, "1 accepted: 1 other")),
            ("", "2 run(s), 400 billed, $2.00 over 2 priced run(s)" + withheld),
            ("  usual (sonnet)", counts % (1, 1, 0, 1, "1 accepted: 1 other")),
            ("", per_run % (100, 100, 0.5, 0.5)),
            ("  high-risk (opus)", counts % (1, 0, 1, 1, "0 accepted")),
            ("", per_run % (300, 300, 1.5, 1.5)),
        ]
        index = rows.index(SCORE_ROW % expected[0])
        self.assertEqual(rows[index : index + 6], [SCORE_ROW % row for row in expected])
        self.assertTrue(rows[index + 2].startswith("    usual (sonnet)       1 reported"))
        self.assertIn(optimization_render._SCORECARD_SLOTS.splitlines()[0], rows)

    def test_render_label_lists_several_models(self):
        label = optimization_render._slot_label
        self.assertEqual(label("usual", {"by_model": {"opus": 4, "sonnet": 6}}), "usual (sonnet x6, opus x4)")
        self.assertEqual(label("high-risk", {"by_model": {"opus": 3}}), "high-risk (opus)")
        self.assertEqual(label("usual", {"by_model": {}}), "usual")

    def test_render_label_breaks_a_tie_by_model_name(self):
        label = optimization_render._slot_label
        for by_model in ({"sonnet": 2, "opus": 2}, {"opus": 2, "sonnet": 2}):
            self.assertEqual(label("usual", {"by_model": by_model}), "usual (opus x2, sonnet x2)")

    def test_render_prints_slot_rows_for_a_high_risk_only_seat(self):
        """Every round was risky: the seat never ran its usual model, and its one slot is still shown."""
        events = [scored_event([scored_run("a", billed=100, slot=HIGH, model="opus")])]
        card = scorecard(events, [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])])["code"]
        self.assertEqual(list(card["reviewers"]["a"]["models"]), ["high-risk"])
        rows = optimization_render._scorecard_rows({"code": card})
        counts = (
            "1 reported: 1 accepted, 0 rejected, 0 duplicate, 0 open; 1 found alone (1 accepted: 1 other)"
        )
        index = rows.index(SCORE_ROW % ("  high-risk (opus)", counts))
        spend = "1 run(s), 100 billed, 100 per run, no cost reported; rates withheld under 10 decided"
        self.assertEqual(rows[index + 1], SCORE_ROW % ("", spend))
        self.assertIn(optimization_render._SCORECARD_SLOTS.splitlines()[0], rows)

    def test_render_a_slot_with_no_runs_and_only_reported_findings(self):
        """``z`` ran high-risk in r1 and was only named as a reporter in r2."""
        events = [
            scored_event([scored_run("z", slot=HIGH, model="opus")], round_id="r1"),
            scored_event([scored_run("a")], round_id="r2"),
        ]
        carried = scored_finding("F1", "k1", ["z"], "accepted")
        rounds = slot_rounds([carried], [carried, scored_finding("F2", "k2", ["a", "z"], "accepted")])
        card = scorecard(events, rounds)["code"]
        rows = optimization_render._scorecard_rows({"code": card})
        counts = "1 reported: 1 accepted, 0 rejected, 0 duplicate, 0 open; %d found alone (%s)"
        index = rows.index(SCORE_ROW % ("  usual", counts % (0, "0 accepted")))
        spend = "0 run(s), nothing reported; rates withheld under 10 decided"
        self.assertEqual(rows[index + 1], SCORE_ROW % ("", spend))
        high = counts % (1, "1 accepted: 1 other")
        self.assertEqual(rows[index + 2], SCORE_ROW % ("  high-risk (opus)", high))

    def test_render_puts_a_label_wider_than_the_column_on_its_own_line(self):
        events = [
            scored_event([scored_run("a", model="opus")], round_id="r1"),
            scored_event([scored_run("a", model="sonnet")], round_id="r2"),
            scored_event([scored_run("a", slot=HIGH, model="opus")], round_id="r3"),
        ]
        card = scorecard(events, slot_rounds([], [], []))["code"]
        rows = optimization_render._scorecard_rows({"code": card})
        index = rows.index("    usual (opus x1, sonnet x1)")
        counts = "0 reported: 0 accepted, 0 rejected, 0 duplicate, 0 open; 0 found alone (0 accepted)"
        self.assertEqual(rows[index + 1], SCORE_ROW % ("", counts))
        # The usual slot ran two models, so their rows sit between it and the
        # high-risk row: found by label, each after the one before.
        opus = rows.index(SCORE_ROW % ("    opus", counts), index)
        sonnet = rows.index(SCORE_ROW % ("    sonnet", counts), opus)
        high = rows.index(SCORE_ROW % ("  high-risk (opus)", counts), sonnet)
        self.assertEqual((opus, sonnet, high), (index + 3, index + 5, index + 7))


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
        from orchestrator import review as review_mod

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
        plan = decide(paths=meta["changed_paths"], lines=2, level="aggressive")
        self.assertEqual(plan.level, "quality")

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
        meta = __import__("orchestrator.review", fromlist=["x"]).create_snapshot(self.workspace)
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
        meta = __import__("orchestrator.review", fromlist=["x"]).create_snapshot(self.workspace)
        self.assertEqual(meta["lines_deleted"], 3)
        self.assertEqual(meta["lines_added"], 2)

    def test_a_withheld_file_contributes_no_lines(self):
        """A lockfile bump would otherwise make every dependency update look
        like a large change, when none of it is being reviewed."""
        self.write("yarn.lock", "\n".join("dep%d 1.0" % i for i in range(400)) + "\n")
        self.commit_all("lock")
        self.write("yarn.lock", "\n".join("dep%d 2.0" % i for i in range(400)) + "\n")
        self.write("app.py", "a = 1\nb = 2\nc = 4\n")
        meta = __import__("orchestrator.review", fromlist=["x"]).create_snapshot(self.workspace)
        self.assertTrue(meta["withheld"])
        self.assertLess(meta["lines_added"], 10)


def plan_run(status="ok", cost=None, resume=None, output=".ai/plan.md", **extra):
    event = {
        "stage": "architect",
        "status": status,
        "output": output,
        "answered": status == "ok",
        "billed_tokens": 1000,
        "duration_seconds": 10.0,
        "context_tokens": 5000,
        "cost_usd": cost,
    }
    if resume is not None:
        event["resume"] = resume
    event.update(extra)
    return event


def resumed(outcome: Optional[str] = "ok"):
    return {"requested": True, "mode": "resumed", "resumed_from": "x", "reason": None, "outcome": outcome}


def fell_back(reason):
    return {"requested": True, "mode": "fresh", "resumed_from": None, "reason": reason, "outcome": None}


def writes_plan(event):
    return event.get("output") == ".ai/plan.md"


class TestArchitectRevisions(unittest.TestCase):
    def test_groups_ratios_and_failed_attempts(self):
        events = [
            plan_run(cost=1.0, resume=fell_back("no earlier architect run in this workflow")),
            plan_run(cost=0.2, resume=resumed()),
            plan_run(status="stalled", cost=0.1, resume=resumed(outcome=None)),
            plan_run(status="failed", cost=0.0, resume=resumed(outcome="rejected")),
            plan_run(cost=0.3, resume=resumed()),
            plan_run(cost=0.5),
            plan_run(cost=9.0, output=".ai/execution/other.md"),
        ]
        report = opt_report.architect_revisions([(events, writes_plan)])
        self.assertEqual(report["attempts"], 5)
        group = report["resumed"]
        self.assertEqual(group["runs"], 2)
        self.assertEqual(group["ratio_runs"], 2)
        self.assertAlmostEqual(group["cost_ratio_mean"], 0.25)
        self.assertEqual(group["failed_attempts"]["stalled"], 1)
        self.assertEqual(group["failed_attempts"]["rejected"], 1)
        self.assertEqual(group["failed_attempts"]["failed"], 0)
        self.assertEqual(group["failed_attempts"]["priced"], 2)
        self.assertAlmostEqual(group["cost_per_completed_ratio"], 0.3)
        self.assertEqual(group["context_per_run"], 5000.0)
        fresh = report["fresh"]
        self.assertEqual(fresh["runs"], 1)
        self.assertAlmostEqual(fresh["cost_ratio_mean"], 0.5)
        self.assertEqual(report["fallbacks"]["reasons"], {"no earlier architect run in this workflow": 1})

    def test_an_unusable_initial_cost_gives_no_ratio(self):
        for cost in (0.0, None, -1.0, True):
            with self.subTest(cost=cost):
                events = [plan_run(cost=cost), plan_run(cost=0.2, resume=resumed())]
                group = opt_report.architect_revisions([(events, writes_plan)])["resumed"]
                self.assertEqual(group["runs"], 1)
                self.assertEqual(group["priced_runs"], 1)
                self.assertEqual(group["ratio_runs"], 0)
                self.assertIsNone(group["cost_ratio_mean"])
                self.assertIsNone(group["cost_per_completed_ratio"])

    def test_a_group_with_nothing_completed_has_no_ratio(self):
        events = [plan_run(cost=1.0), plan_run(status="stalled", cost=0.4, resume=resumed(outcome=None))]
        group = opt_report.architect_revisions([(events, writes_plan)])["resumed"]
        self.assertEqual(group["runs"], 0)
        self.assertIsNone(group["cost_per_completed_ratio"])
        self.assertEqual(group["failed_attempts"]["ratio_attempts"], 1)

    def test_no_initial_run_means_no_attempts(self):
        events = [plan_run(status="failed", cost=1.0)]
        self.assertEqual(opt_report.architect_revisions([(events, writes_plan)])["attempts"], 0)


class TestArchitectRevisionsReport(IsolatedCase):
    def record(self, *events):
        workspace = self.cli_workspace()
        state = workspace.read_state()
        state["events"] = list(state.get("events") or []) + list(events)
        workspace.write_state(state)

    def test_revisions_alone_are_reported(self):
        self.record(plan_run(cost=1.0), plan_run(cost=0.25, resume=resumed()))
        code, out, _ = run_cli("optimization", "report")
        self.assertEqual(code, 0)
        self.assertIn("Architect revisions", out)
        self.assertIn("resumed: 1 revisions (1 priced, 1 with ratio)", out)
        self.assertIn("cost ratio to initial 0.25 mean", out)
        self.assertNotIn("No review rounds recorded", out)

    def test_nothing_to_report_says_so(self):
        self.record(plan_run(cost=1.0))
        _, out, _ = run_cli("optimization", "report")
        self.assertIn("No review rounds recorded", out)
        self.assertNotIn("Architect revisions", out)


def plan_scan(files=(), elsewhere=(), has_section=True):
    """A plan scan: ``files`` under Files to Modify, ``elsewhere`` as (token, section)."""
    tokens = [review_mod.PlanToken(token, section, False) for token, section in elsewhere]
    tokens += [review_mod.PlanToken(token, "Files to Modify", True) for token in files]
    return review_mod.PlanScan(tokens, has_section)


def decide_design(scan=None, mode="auto", settings=None, plan_state="ok", round_ran=False):
    scan = plan_scan() if scan is None else scan
    return opt_design.decide_design(mode, settings or {}, scan, plan_state=plan_state, round_ran=round_ran)


MODULES = ("config.py", "cli.py", "review.py", "optimization.py", "hosts.py", "approval.py")


class TestDecideDesign(unittest.TestCase):
    """`review.design.enabled: auto`: every doubt answers run."""

    def assertRuns(self, decision, reason):
        self.assertTrue(decision.run)
        self.assertEqual(decision.reason, reason)

    def assertSkips(self, decision, reason):
        self.assertFalse(decision.run)
        self.assertEqual(decision.reason, reason)

    def test_on_and_off_ignore_the_plan(self):
        for scan in (plan_scan(), plan_scan(["db/migrate/1.sql"]), plan_scan(["a.py"])):
            on = decide_design(scan, mode="on")
            off = decide_design(scan, mode="off")
            self.assertEqual((on.run, on.reason, on.label()), (True, "", "on"))
            self.assertEqual((off.run, off.reason, off.label()), (False, "", "off"))

    def test_a_round_that_ran_comes_before_everything(self):
        self.assertRuns(
            decide_design(plan_scan(["a.py"]), plan_state="unreadable", round_ran=True),
            "a design round already ran",
        )
        self.assertRuns(decide_design(plan_scan(["a.py"]), round_ran=True), "a design round already ran")

    def test_a_missing_or_unreadable_plan_runs(self):
        self.assertRuns(decide_design(plan_state="missing"), "once a plan is written")
        self.assertRuns(decide_design(plan_state="unreadable"), "plan could not be read")

    def test_no_section_runs(self):
        self.assertRuns(decide_design(review_mod.PlanScan([], False)), "no Files to Modify section")

    def test_a_section_naming_only_symbols_runs(self):
        scan = plan_scan(["create_dir()", "--workflow"])
        self.assertRuns(decide_design(scan), "Files to Modify names no file")

    def test_bare_risky_names_run_whatever_their_shape(self):
        for token in (".env", "Dockerfile", "auth", "secrets"):
            with self.subTest(token=token):
                decision = decide_design(plan_scan([token]))
                self.assertRuns(decision, "touches %s (Files to Modify)" % token)
                self.assertEqual(decision.high_risk[0][0], token)

    def test_a_risky_directory_keeps_its_slash(self):
        for token in ("db/migrate/", ".github/workflows/"):
            with self.subTest(token=token):
                self.assertRuns(decide_design(plan_scan([token])), "touches %s (Files to Modify)" % token)

    def test_a_hit_outside_the_section_names_the_section(self):
        scan = plan_scan(["docs/a.md"], elsewhere=[("*.sql", "Decisions")])
        self.assertRuns(decide_design(scan), "touches *.sql (Decisions)")

    def test_several_hits_are_counted(self):
        scan = plan_scan(["auth.py", "billing.py", "Dockerfile", "a.py"])
        decision = decide_design(scan)
        self.assertRuns(decision, "touches auth.py (Files to Modify) and 2 more")
        self.assertEqual(len(decision.high_risk), 3)

    def test_a_glob_or_a_leftover_brace_runs(self):
        # `migrations/*.sql` would read as a hit on `*.sql` first: risk is judged before size.
        self.assertRuns(decide_design(plan_scan(["a.py", "src/*.py"])), "names a glob: src/*.py")
        scan = plan_scan(["migrations/*.sql"])
        self.assertRuns(decide_design(scan), "touches migrations/*.sql (Files to Modify)")
        self.assertRuns(decide_design(plan_scan(["a/{b}.py"])), "names a glob: a/{b}.py")

    def test_a_directory_with_no_hit_runs(self):
        self.assertRuns(decide_design(plan_scan(["a.py", "verified/"])), "names a directory: verified/")

    def test_a_risky_directory_without_its_slash_runs(self):
        scan = plan_scan(["db/migrate", "a.py", "b.py"])
        decision = decide_design(scan)
        self.assertRuns(decision, "touches db/migrate (Files to Modify)")
        self.assertEqual(decision.high_risk, [("db/migrate", "*migrate*/*")])

    def test_a_slashed_name_with_no_extension_may_be_a_directory(self):
        self.assertRuns(
            decide_design(plan_scan(["a.py", "src/handlers"])), "may name a directory: src/handlers"
        )

    def test_a_prose_word_with_no_extension_is_not_a_directory(self):
        scan = review_mod.PlanScan(
            [
                review_mod.PlanToken("a.py", "Files to Modify", True),
                review_mod.PlanToken("read/write", "Files to Modify", True, True),
            ],
            True,
        )
        self.assertSkips(decide_design(scan), "1 code file, none high-risk")

    def test_risk_is_matched_in_any_case(self):
        for token, pattern in (
            ("src/Auth.py", "*auth*"),
            ("DB/Migrate/1.SQL", "*.sql"),
            ("dockerfile", "Dockerfile"),
        ):
            with self.subTest(token=token):
                decision = decide_design(plan_scan([token, "a.py"]))
                self.assertRuns(decision, "touches %s (Files to Modify)" % token)
                self.assertEqual(decision.high_risk, [(token, pattern)])
        settings = {"extra_high_risk_paths": ["*/Providers/*"]}
        decision = decide_design(plan_scan(["scripts/providers/claude.py"]), settings=settings)
        self.assertEqual(decision.high_risk, [("scripts/providers/claude.py", "*/Providers/*")])

    def test_code_with_brackets_is_not_a_glob(self):
        for token in ('payload["mode"]', "Optional[str]", 'f"{x}"', "items[0]"):
            with self.subTest(token=token):
                self.assertSkips(
                    decide_design(plan_scan(["scripts/a.py", token])), "1 code file, none high-risk"
                )
        self.assertRuns(decide_design(plan_scan(["a.py", "test_[ab].py"])), "names a glob: test_[ab].py")

    def test_a_path_through_a_parent_directory_runs(self):
        listed = ["docs/../src/%s.py" % name for name in "abcdef"]
        self.assertRuns(decide_design(plan_scan(listed)), "names a path through ..: docs/../src/a.py")
        self.assertRuns(
            decide_design(plan_scan(["tests\\..\\a.py"])), "names a path through ..: tests\\..\\a.py"
        )

    def test_six_bare_modules_run_and_five_skip(self):
        self.assertRuns(decide_design(plan_scan(MODULES)), "6 code files")
        self.assertSkips(decide_design(plan_scan(MODULES[:5])), "5 code files, none high-risk")

    def test_config_keys_count_toward_the_size(self):
        """The measured `issue-112` shape: three modules and two config keys."""
        shape = [*MODULES[:3], "workspace.dir", "workspace.stale_notice_days"]
        self.assertSkips(decide_design(plan_scan(shape)), "5 code files, none high-risk")
        self.assertRuns(decide_design(plan_scan([*shape, "review.max_findings"])), "6 code files")

    def test_docs_and_tests_do_not_count(self):
        listed = [
            *MODULES[:3],
            "docs/a.md",
            "docs/ja/references/a.md",
            "references/b.md",
            "references/c.md",
            "tests/test_x.py",
            "tests/test_y.py",
            "CHANGELOG.md",
            "README.md",
        ]
        decision = decide_design(plan_scan(listed))
        self.assertSkips(decision, "3 code files, none high-risk")
        self.assertEqual(decision.files, 3)

    def test_docs_alone_skip(self):
        scan = plan_scan(["docs/a.md", "references/b.md", "tests/test_x.py"])
        self.assertSkips(decide_design(scan), "0 code files, none high-risk")

    def test_the_same_file_twice_counts_once(self):
        scan = plan_scan(["a.py", "./a.py", "a.py", "scripts\\b.py", "scripts/b.py"])
        self.assertSkips(decide_design(scan), "2 code files, none high-risk")

    def test_an_extra_high_risk_path_counts(self):
        settings = {"extra_high_risk_paths": ["*/providers/*"]}
        decision = decide_design(plan_scan(["scripts/providers/claude.py"]), settings=settings)
        self.assertRuns(decision, "touches scripts/providers/claude.py (Files to Modify)")

    def test_a_watched_path_counts(self):
        scan = plan_scan(["scripts/a.py", "docs/ai/review.md"])
        self.assertSkips(decide_design(scan), "1 code file, none high-risk")
        decision = opt_design.decide_design(
            "auto", {}, scan, plan_state="ok", round_ran=False, literal_paths=["docs/ai/review.md"]
        )
        self.assertRuns(decision, "touches docs/ai/review.md (Files to Modify)")
        self.assertEqual(decision.high_risk, [("docs/ai/review.md", "docs/ai/review.md")])
        design = opt_design.decide_design_round({}, scan, "ok", [], literal_paths=["docs/ai/review.md"])
        self.assertEqual(design.high_risk, [("docs/ai/review.md", "docs/ai/review.md")])

    def test_the_label_and_the_dict(self):
        decision = decide_design(plan_scan(["scripts/a.py"]))
        self.assertEqual(decision.label(), "auto -> skip (1 code file, none high-risk)")
        expected = {
            "mode": "auto",
            "run": False,
            "reason": "1 code file, none high-risk",
            "files": 1,
            "high_risk": [],
        }
        self.assertEqual(decision.to_dict(), expected)
        risky = decide_design(plan_scan(["db/migrate/1.sql"]))
        self.assertEqual(risky.label(), "auto -> run (touches db/migrate/1.sql (Files to Modify))")
        self.assertEqual(risky.to_dict()["high_risk"], [{"path": "db/migrate/1.sql", "pattern": "*.sql"}])
        self.assertIsNone(decide_design(mode="on").to_dict()["reason"])

    def test_the_reason_is_redacted(self):
        decision = decide_design(plan_scan(["config/%s.sql" % TOKEN]))
        self.assertEqual(decision.reason, "touches config/[redacted].sql (Files to Modify)")
        self.assertNotIn(TOKEN, decision.label())
        self.assertNotIn(TOKEN, json.dumps(decision.to_dict()))


#: What ``optimization`` defines: the decisions a review round is run under.
DECISION_NAMES = {
    # Constants.
    "LEVELS",
    "DEFAULT_LEVEL",
    "MAX_FINDINGS_BY_LEVEL",
    "DEFAULT_LOW_RISK_MAX_FILES",
    "DEFAULT_LOW_RISK_MAX_LINES",
    "DEFAULT_HIGH_RISK_PATHS",
    "TEST_STATUSES",
    "_FAILED_STATUSES",
    "GATE_REFUSE",
    "GATE_WARN",
    "GATE_ALLOW",
    "WHEN_ALWAYS",
    "WHEN_HIGH_RISK",
    "WHEN_PATHS",
    "REVIEWER_CONDITIONS",
    "WHEN_RELEVANCE",
    "WHEN_RE_REVIEW",
    "RELEVANCE_RULES",
    "RELEVANCE_ALWAYS",
    "OPT_IN_RELEVANCE",
    "HIGH_RISK_SLOT",
    "USUAL_SLOT",
    "DEFAULT_SECURITY_PATHS",
    "DEFAULT_ARCHITECTURE_PATHS",
    "DOC_SUFFIXES",
    "_CARRIED",
    "DESIGN_LARGE_PLAN_FILES",
    "DESIGN_DOCS_PREFIXES",
    "DESIGN_TESTS_PREFIXES",
    "_GLOB_CHARS",
    "_EXTENSION_RE",
    "REFUSED",
    # Functions and classes.
    "normalise_level",
    "at_least",
    "high_risk_matches",
    "is_paths_condition",
    "reviewer_condition",
    "reviewer_paths",
    "condition_label",
    "risk_patterns",
    "security_patterns",
    "architecture_patterns",
    "_patterns",
    "default_patterns_only",
    "_and_more",
    "_finding_order",
    "condition_reviewers",
    "_left_out",
    "qualifies",
    # The high-risk model and role relevance.
    "risk_model",
    "model_label",
    "risk_model_note",
    "Evidence",
    "relevance_rule",
    "skip_unneeded_roles",
    "narrow_re_reviews",
    "is_doc",
    "_top_dirs",
    "_matches",
    "_hit_reason",
    "_security_needed",
    "_test_needed",
    "_architecture_needed",
    "_rule_answer",
    "rule_answer",
    "relevance_records",
    "_reporters",
    "re_review_records",
    "join_relevance",
    "_keep_one",
    "keeps_whole",
    "code_evidence",
    "design_evidence",
    "conditional_notes",
    "risk_reason",
    "Plan",
    "decide",
    "_plan_path",
    "_has_extension",
    "_risk_candidates",
    "_folded_patterns",
    "token_matches",
    "design_risk",
    "PlanFiles",
    "plan_files",
    "judge_files",
    "_judge_entries",
    "findings_cap",
    "_positive",
    "choose_reviewers",
}

#: What ``optimization_design`` defines: whether a design round runs and who sits on it.
DESIGN_NAMES = {
    "DesignDecision",
    "decide_design",
    "DesignPlan",
    "decide_design_round",
}

#: What ``optimization_report`` defines: what the rounds cost and found.
REPORT_NAMES = {
    # Constants.
    "_INPUT_NAMES",
    "PAIRED_NOTE",
    "SCORECARD_MIN_DECIDED",
    "_REVIEWED",
    "_EXPLICIT_TRIAGE",
    "_SCORE_SPEND",
    "_SCORE_FINDINGS",
    "_SCORE_ROUNDS",
    "_SLOTS",
    "SEVERITY_BUCKETS",
    # Rounds and pairs.
    "summarise_rounds",
    "_tool_fields",
    "_CodeRounds",
    "_tally_code_rounds",
    "_tally_design_rounds",
    "_pair_rounds",
    "_pair_key",
    "_pair_side",
    "_panel",
    "_undelivered",
    "_inputs_differ",
    "_pair",
    "_spend_group",
    "_spend_figures",
    "_add_figures",
    "_finish_pair_group",
    "_pair_side_figures",
    "_pair_delta",
    # Context.
    "_with_context",
    "_round_change_chars",
    "_round_context_chars",
    "_int",
    "_context_group",
    "_add_to_context_group",
    "_finish_context_group",
    "_per_1k",
    "_per_run",
    "_reviewer_tools",
    "_reviewer_spend",
    "_bump",
    "_relevance_counts",
    "_relevance_saving",
    # Risk judge agreement.
    "JUDGED_KINDS",
    "_SERIOUS",
    "_AGREEMENT",
    "_agreement_group",
    "_add_agreement",
    "_judge_record",
    "_judge_records",
    "_record_rank",
    "_round_high_risk",
    "_judge_workflow",
    "risk_judge_summary",
    # Model tiers.
    "OWN_MODEL",
    "tier_choices",
    # Scorecard.
    "reviewer_scorecard",
    "_severity_bucket",
    "_round_key_of_event",
    "_match_rounds",
    "_explicit_triage",
    "_unique_findings",
    "_alone_pairs",
    "_score_group",
    "_score_reviewer",
    "_slot_of",
    "_model_of",
    "_round_runs",
    "_score_slot",
    "_score_model",
    "_add_spend",
    "_add_left_out",
    "_final_triage",
    "_score_finding",
    "_finish_score",
    # Architect revisions.
    "architect_revisions",
    "_completed",
    "_money",
    "_count_of",
    "_revision_group",
    "_add_revision",
    "_finish_revision_group",
    # Work units and the units judge.
    "UNIT_RUN_PLACES",
    "units_summary",
    "_unit_run_place",
    "_units_judge_records",
    "_units_judge_figures",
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
    """``optimization`` decides, ``optimization_design`` decides the design
    round on top of it and ``optimization_report`` reports; the deciding half
    must never need either of the others, nor the design half the report."""

    def test_the_split_partitions_the_old_module(self):
        self.assertEqual((len(DECISION_NAMES), len(REPORT_NAMES), len(DESIGN_NAMES)), (90, 86, 4))
        self.assertEqual(_top_level_names(opt), DECISION_NAMES)
        self.assertEqual(_top_level_names(opt_report), REPORT_NAMES)
        self.assertEqual(_top_level_names(opt_design), DESIGN_NAMES)
        imported = _imported_names(opt)
        self.assertFalse([name for name in imported if "optimization_report" in name], imported)
        self.assertFalse([name for name in imported if "optimization_design" in name], imported)
        imported = _imported_names(opt_design)
        self.assertFalse([name for name in imported if "optimization_report" in name], imported)


if __name__ == "__main__":
    unittest.main()
