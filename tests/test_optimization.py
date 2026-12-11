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

The report on what rounds cost and found, the design round's decision and the
pipeline as the 1.x CLI runs it stayed on 1.x (#461); the decisions are here.
"""

from __future__ import annotations

import ast
import json
import os
import unittest

from helpers import IsolatedCase, has_git

from orchestra import config as config_mod
from orchestra import optimization as opt
from orchestra import review_snapshot
from orchestra import workspace as ws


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


class TestRecordingATestResult(IsolatedCase):
    """What the gate reads has to be something it can read.

    How `state record` refused anything else stayed with the 1.x CLI (#461);
    these two never went through it.
    """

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

    def test_every_recordable_result_is_one_the_gate_reads(self):
        """A recorded failure refuses the review; a recorded pass lets it run."""
        passed, failed = opt.TEST_STATUSES
        self.assertEqual(decide(test_status=failed, level="balanced").gate, opt.GATE_REFUSE)
        self.assertEqual(decide(test_status=passed, level="balanced").gate, opt.GATE_ALLOW)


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
        self.assertEqual(len(DECISION_NAMES), 90)
        self.assertEqual(_top_level_names(opt), DECISION_NAMES)
        imported = _imported_names(opt)
        self.assertFalse([name for name in imported if "optimization_report" in name], imported)
        self.assertFalse([name for name in imported if "optimization_design" in name], imported)


if __name__ == "__main__":
    unittest.main()
