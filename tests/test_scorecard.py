"""The reviewer scorecard: ``scorecard``, copied from 1.x's ``optimization_report``.

The scorecard classes of 1.x's ``test_optimization`` (matching events to
rounds, counting a finding once, found alone, the figures, the rounds a
conditional reviewer sat out, the model slots) and
``test_optimization_report.ScorecardSeverityAndModels`` moved here unchanged
in what they check (rule ``m`` in ``removed_from_main.txt``): they call the
functions, which moved with their bodies byte-identical. Only the imports
name the new modules, under the names the tests used.
"""

from __future__ import annotations

import ast
import os
import unittest
from typing import Any, Dict, List, Optional

from helpers import SCRIPTS_DIR

from orchestra import optimization as opt
from orchestra import scorecard as opt_report
from orchestra import scorecard_render as optimization_render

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


# --------------------------------------------------------------------------- severity and models (#404)

CARD_SHA = "c" * 64


def card_run(
    name: str,
    model: Optional[str] = None,
    status: str = "ok",
    billed: int = 100,
    cost: Optional[float] = None,
    slot: Optional[str] = None,
) -> Dict[str, Any]:
    """A reviewer entry as a review event records it, on the usual slot unless ``slot`` names one."""
    run: Dict[str, Any] = {
        "id": name,
        "status": status,
        "snapshot": CARD_SHA[:12],
        "usage": {"billed_tokens": billed, "cost_usd": cost, "measured": bool(billed)},
    }
    if model:
        run["model"] = model
    if slot:
        run["model_slot"] = slot
    return run


def card_event(runs: List[Dict[str, Any]], round_id: str) -> Dict[str, Any]:
    return {"stage": "review", "status": "ok", "iteration": 1, "round_id": round_id, "reviewers": runs}


def card_finding(
    key: str, reported_by: List[str], triage: str, severity: Optional[str] = "medium"
) -> Dict[str, Any]:
    found: Dict[str, Any] = {"id": key, "key": key, "reported_by": reported_by, "triage": triage}
    if severity is not None:
        found["severity"] = severity
    return found


def card_rounds(*findings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One report per round, ``r1`` onwards, the last one live."""
    return [
        {
            "generated_at": "2026-09-01T00:00:00Z",
            "iteration": 1,
            "snapshot": {"sha256": CARD_SHA, "round_id": "r%d" % number},
            "findings": list(found),
            "live": number == len(findings),
        }
        for number, found in enumerate(findings, 1)
    ]


def card(events: List[Dict[str, Any]], rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
    return opt_report.reviewer_scorecard(
        [{"workflow": "w", "stage": "code", "events": events, "rounds": rounds}]
    )["code"]


def severities(**counts: int) -> Dict[str, int]:
    return dict(dict.fromkeys(("critical", "high", "medium", "low", "other"), 0), **counts)


def without_new_keys(value: Any) -> Any:
    """``value`` with the keys #404 added taken out, at every depth."""
    if isinstance(value, dict):
        return {
            key: without_new_keys(item)
            for key, item in value.items()
            if key not in ("alone_accepted_by_severity", "per_model")
        }
    return value


class ScorecardSeverityAndModels(unittest.TestCase):
    """Found-alone acceptances split by severity, and each slot's figures per model."""

    def test_alone_accepted_split_by_last_severity(self):
        events = [card_event([card_run("a", "m")], "r1"), card_event([card_run("a", "m")], "r2")]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted", "high")],
            [card_finding("k1", ["a"], "accepted", "medium")],
        )
        reviewer = card(events, rounds)["reviewers"]["a"]
        usual = reviewer["models"]["usual"]
        for figures in (reviewer, usual, usual["per_model"]["m"]):
            self.assertEqual(figures["alone_accepted"], 1)
            self.assertEqual(figures["alone_accepted_by_severity"], severities(medium=1))

    def test_later_round_without_severity_keeps_the_earlier_one(self):
        """A round that gives no severity leaves the last one given: an earlier ``high`` is kept."""
        events = [card_event([card_run("a", "m")], "r1"), card_event([card_run("a", "m")], "r2")]
        # Not a string at all is no severity either, and must not reach ``.strip()``.
        laters: List[Any] = [None, "", "   ", 5, ["high"]]
        for later in laters:
            with self.subTest(later=later):
                rounds = card_rounds(
                    [card_finding("k1", ["a"], "accepted", "high")],
                    [card_finding("k1", ["a"], "accepted", later)],
                )
                reviewer = card(events, rounds)["reviewers"]["a"]
                self.assertEqual(reviewer["alone_accepted_by_severity"], severities(high=1))

    def test_finding_never_given_a_severity_is_other(self):
        events = [card_event([card_run("a", "m")], "r1"), card_event([card_run("a", "m")], "r2")]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted", None)],
            [card_finding("k1", ["a"], "accepted", "")],
        )
        reviewer = card(events, rounds)["reviewers"]["a"]
        self.assertEqual(reviewer["alone_accepted_by_severity"], severities(other=1))

    def test_unknown_severity_counts_as_other(self):
        findings = [
            card_finding("k1", ["a"], "accepted", "info"),
            card_finding("k2", ["a"], "accepted", None),
            card_finding("k3", ["a"], "accepted", " HIGH "),
            card_finding("k4", ["a"], "rejected", "low"),
            card_finding("k5", ["a", "b"], "accepted", "critical"),
        ]
        events = [card_event([card_run("a", "m"), card_run("b", "m")], "r1")]
        reviewers = card(events, card_rounds(findings))["reviewers"]
        reviewer = reviewers["a"]
        self.assertEqual(reviewer["alone_accepted_by_severity"], severities(high=1, other=2))
        for figures in (reviewer, reviewer["models"]["usual"], reviewers["b"]):
            self.assertEqual(sum(figures["alone_accepted_by_severity"].values()), figures["alone_accepted"])
        self.assertEqual(reviewers["b"]["alone_accepted_by_severity"], severities())

    def test_per_model_rows_split_one_slot(self):
        events = [
            card_event([card_run("a", "m-a", billed=100, cost=0.1)], "r1"),
            card_event([card_run("a", "m-b", billed=300, cost=0.3)], "r2"),
            card_event([card_run("a", "m-b", billed=300, cost=0.3)], "r3"),
        ]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted")],
            [card_finding("k2", ["a"], "rejected"), card_finding("k3", ["a"], "accepted", "high")],
            [],
        )
        slot = card(events, rounds)["reviewers"]["a"]["models"]["usual"]
        per_model = slot["per_model"]
        self.assertEqual(list(per_model), ["m-b", "m-a"])
        first, second = per_model["m-a"], per_model["m-b"]
        self.assertEqual((first["runs"], first["billed_tokens"], first["cost_usd"]), (1, 100, 0.1))
        self.assertEqual((second["runs"], second["billed_tokens"], second["cost_usd"]), (2, 600, 0.6))
        self.assertEqual((second["billed_per_run"], second["cost_per_run"]), (300, 0.3))
        self.assertEqual((first["reported"], first["accepted"], first["rejected"]), (1, 1, 0))
        self.assertEqual((second["reported"], second["accepted"], second["rejected"]), (2, 1, 1))
        self.assertEqual(second["alone_accepted_by_severity"], severities(high=1))
        for field in opt_report._SCORE_SPEND + opt_report._SCORE_FINDINGS + ("alone", "alone_accepted"):
            self.assertAlmostEqual(first[field] + second[field], slot[field], msg=field)
        for entry in per_model.values():
            self.assertNotIn("by_model", entry)
            self.assertNotIn("per_model", entry)
            self.assertIn("rejection_rate", entry)

    def test_per_model_ties_go_by_name_and_unrun_model_last(self):
        events = [
            card_event([card_run("a", "m-z")], "r1"),
            card_event([card_run("a", "m-y")], "r2"),
            card_event([card_run("b", "m-b")], "r3"),
        ]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted")],
            [card_finding("k2", ["a"], "accepted")],
            [card_finding("k3", ["a"], "accepted")],
        )
        per_model = card(events, rounds)["reviewers"]["a"]["models"]["usual"]["per_model"]
        self.assertEqual(list(per_model), ["m-y", "m-z", "?"])
        self.assertEqual((per_model["?"]["runs"], per_model["?"]["reported"]), (0, 1))

    def test_per_model_stays_inside_its_slot(self):
        """A high-risk run gives a finding its slot and its model; a model on both slots is two rows."""
        high_slot = opt.HIGH_RISK_SLOT
        for high_model in ("m", "m-hr"):
            with self.subTest(high_model=high_model):
                events = [
                    card_event([card_run("a", "m", billed=100)], "r1"),
                    card_event([card_run("a", high_model, billed=300, slot=high_slot)], "r2"),
                ]
                rounds = card_rounds(
                    [card_finding("k1", ["a"], "accepted", "high")],
                    [card_finding("k1", ["a"], "accepted", "high"), card_finding("k2", ["a"], "rejected")],
                )
                models = card(events, rounds)["reviewers"]["a"]["models"]
                self.assertEqual(list(models), ["usual", high_slot])
                usual, high = models["usual"]["per_model"], models[high_slot]["per_model"]
                self.assertEqual(list(usual), ["m"])
                self.assertEqual(list(high), [high_model])
                usual_m, high_m = usual["m"], high[high_model]
                self.assertEqual((usual_m["runs"], usual_m["billed_tokens"]), (1, 100))
                self.assertEqual((usual_m["reported"], usual_m["accepted"], usual_m["rejected"]), (1, 1, 0))
                self.assertEqual(usual_m["alone_accepted_by_severity"], severities(high=1))
                self.assertEqual((high_m["runs"], high_m["billed_tokens"]), (1, 300))
                self.assertEqual((high_m["reported"], high_m["accepted"], high_m["rejected"]), (1, 0, 1))
                self.assertEqual(high_m["alone_accepted_by_severity"], severities())

    def test_per_model_thresholds_apply_per_model(self):
        events = [card_event([card_run("a", "m-a")], "r1"), card_event([card_run("a", "m-b")], "r2")]
        rounds = card_rounds(
            [card_finding("k%d" % number, ["a"], "accepted") for number in range(10)],
            [card_finding("late", ["a"], "rejected")],
        )
        slot = card(events, rounds)["reviewers"]["a"]["models"]["usual"]
        self.assertEqual(slot["rejection_rate"], 0.091)
        self.assertEqual(slot["per_model"]["m-a"]["rejection_rate"], 0.0)
        self.assertIsNotNone(slot["per_model"]["m-a"]["billed_per_accepted"])
        self.assertIsNone(slot["per_model"]["m-b"]["rejection_rate"])
        self.assertIsNone(slot["per_model"]["m-b"]["billed_per_accepted"])

    def test_finding_counts_for_first_reporting_model(self):
        events = [card_event([card_run("a", "m-a")], "r1"), card_event([card_run("a", "m-b")], "r2")]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted")],
            [card_finding("k1", ["a"], "accepted")],
        )
        per_model = card(events, rounds)["reviewers"]["a"]["models"]["usual"]["per_model"]
        self.assertEqual((per_model["m-a"]["reported"], per_model["m-a"]["alone_accepted"]), (1, 1))
        self.assertEqual((per_model["m-b"]["reported"], per_model["m-b"]["runs"]), (0, 1))

    def test_first_round_without_model_is_unknown(self):
        later = card_event([card_run("a", "m-x")], "r2")
        rounds = card_rounds([card_finding("k1", ["a"], "accepted")], [card_finding("k1", ["a"], "accepted")])
        for first in (card_event([card_run("a")], "r1"), card_event([card_run("b", "m-b")], "r1")):
            with self.subTest(first=first["reviewers"][0]["id"]):
                per_model = card([first, later], rounds)["reviewers"]["a"]["models"]["usual"]["per_model"]
                self.assertEqual(per_model["?"]["reported"], 1)
                self.assertEqual(per_model["m-x"]["reported"], 0)

    def test_per_model_failed_run_does_not_take_findings(self):
        events = [
            card_event([card_run("a", "m-a", billed=100)], "r1"),
            card_event([card_run("a", "m-b", status="failed", billed=50)], "r1"),
        ]
        rounds = card_rounds([card_finding("k1", ["a"], "accepted")])
        per_model = card(events, rounds)["reviewers"]["a"]["models"]["usual"]["per_model"]
        model_a, model_b = per_model["m-a"], per_model["m-b"]
        self.assertEqual((model_a["reported"], model_a["runs"], model_a["billed_tokens"]), (1, 1, 100))
        self.assertEqual((model_b["reported"], model_b["runs"], model_b["failed_runs"]), (0, 1, 1))
        self.assertEqual(model_b["billed_tokens"], 50)

    def test_existing_scorecard_values_unchanged(self):
        events = [
            card_event(
                [card_run("a", "sonnet", billed=100, cost=0.5), card_run("b", "opus", billed=200)], "r1"
            )
        ]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted", "high"), card_finding("k2", ["a", "b"], "rejected")]
        )
        result = card(events, rounds)
        rates = {"rejection_rate": None, "billed_per_accepted": None, "cost_per_accepted": None}
        a_figures = dict(
            rates,
            runs=1,
            failed_runs=0,
            measured_runs=1,
            priced_runs=1,
            billed_tokens=100,
            cost_usd=0.5,
            reported=2,
            accepted=1,
            rejected=1,
            duplicate=0,
            open=0,
            billed_per_run=100,
            cost_per_run=0.5,
            alone=1,
            alone_accepted=1,
        )
        b_figures = dict(
            a_figures,
            billed_tokens=200,
            cost_usd=0.0,
            priced_runs=0,
            reported=1,
            accepted=0,
            billed_per_run=200,
            cost_per_run=None,
            alone=0,
            alone_accepted=0,
        )
        self.assertEqual(
            without_new_keys(result["reviewers"]),
            {
                "a": dict(a_figures, models={"usual": dict(a_figures, by_model={"sonnet": 1})}),
                "b": dict(b_figures, models={"usual": dict(b_figures, by_model={"opus": 1})}),
            },
        )
        self.assertEqual(
            result["panel"],
            dict(
                rates,
                runs=2,
                failed_runs=0,
                measured_runs=2,
                priced_runs=1,
                billed_tokens=300,
                cost_usd=0.5,
                reported=2,
                accepted=1,
                rejected=1,
                duplicate=0,
                open=0,
                billed_per_run=150,
                cost_per_run=0.5,
            ),
        )
        self.assertEqual(result["findings"], 2)


# --------------------------------------------------------------------------- the copy (P15)


class TestTheCopy(unittest.TestCase):
    """``scorecard`` imports only what the plan names; nothing of 1.x's ``tier_record`` came along."""

    def test_the_imports(self):
        path = os.path.join(SCRIPTS_DIR, "orchestra", "scorecard.py")
        with open(path, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        imported = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module != "__future__":
                imported.update(alias.name for alias in node.names)
        expected = {"SEVERITIES", "round_key", "USUAL_SLOT", "HIGH_RISK_SLOT", "is_int"}
        expected |= {"Any", "Dict", "List", "Sequence", "Tuple", "cast"}
        self.assertEqual(imported, expected)


if __name__ == "__main__":
    unittest.main()
