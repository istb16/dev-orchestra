"""The reviewer scorecard: ``scorecard``.

Matching events to rounds, counting a finding once, found alone, the figures, and the models.
"""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional

from orchestra import scorecard as opt_report
from orchestra import scorecard_render

# --------------------------------------------------------------------------- scorecard

SHA = "a" * 64


def scored_run(reviewer_id, status="ok", billed=100, cost=None, snapshot=SHA[:12], model=None):
    """A reviewer entry as a review event records it."""
    usage = {"billed_tokens": billed, "cost_usd": cost, "measured": bool(billed)}
    run = {"id": reviewer_id, "status": status, "snapshot": snapshot, "usage": usage}
    if model:
        run["model"] = model
    return run


def scored_event(runs, round_id="r1", iteration=1, stage="review"):
    return {"stage": stage, "status": "ok", "iteration": iteration, "round_id": round_id, "reviewers": runs}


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


def scored_rounds(*findings):
    """One report per round, ``r1`` onwards, the last one live."""
    last = len(findings)
    return [
        scored_round(list(found), round_id="r%d" % number, live=number == last)
        for number, found in enumerate(findings, 1)
    ]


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

    def test_two_runs_of_a_round_with_no_report_are_one_hole(self):
        events = [scored_event([scored_run("a", billed=5)]), scored_event([scored_run("a", billed=7)])]
        card = scorecard(events, [])["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (1, 0))
        self.assertEqual(card["panel"]["billed_tokens"], 0)

    def test_two_runs_of_a_round_are_one_round_paid_twice(self):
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


SCORE_ROW = "  %-22s %s"


class TestScorecardModels(unittest.TestCase):
    """A seat's figures are split by the model each run ran on."""

    def two_models(self):
        events = [
            scored_event([scored_run("a", billed=100, cost=0.5, model="sonnet")], round_id="r1"),
            scored_event([scored_run("a", billed=300, cost=1.5, model="opus")], round_id="r2"),
        ]
        rounds = scored_rounds(
            [scored_finding("F1", "k1", ["a"], "accepted")],
            [scored_finding("F1", "k1", ["a"], "accepted"), scored_finding("F2", "k2", ["a"], "rejected")],
        )
        return scorecard(events, rounds)["code"]

    def rows(self, card):
        return scorecard_render._scorecard_rows({"code": card})

    def test_the_models_add_up_to_the_reviewer(self):
        group = self.two_models()["reviewers"]["a"]
        opus, sonnet = group["per_model"]["opus"], group["per_model"]["sonnet"]
        for field in (
            "runs",
            "measured_runs",
            "priced_runs",
            "billed_tokens",
            "reported",
            "accepted",
            "alone",
        ):
            self.assertEqual(opus[field] + sonnet[field], group[field], field)
        self.assertAlmostEqual(opus["cost_usd"] + sonnet["cost_usd"], group["cost_usd"])

    def test_one_model_has_the_reviewer_s_figures(self):
        events = [scored_event([scored_run("a", billed=100, cost=0.5)])]
        rounds = [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])]
        group = scorecard(events, rounds)["code"]["reviewers"]["a"]
        figures = {field: value for field, value in group.items() if field != "per_model"}
        self.assertEqual(group["per_model"], {"?": figures})

    def test_a_merged_finding_credits_each_reporter_s_own_model(self):
        events = [scored_event([scored_run("a", model="sonnet"), scored_run("b", model="opus")])]
        merged = scored_finding("F1", "k1", ["a", "b"], "accepted")
        reviewers = scorecard(events, [scored_round([merged])])["code"]["reviewers"]
        for name, model in (("a", "sonnet"), ("b", "opus")):
            self.assertEqual(list(reviewers[name]["per_model"]), [model])
            figures = reviewers[name]["per_model"][model]
            self.assertEqual((figures["accepted"], figures["alone"]), (1, 0))

    def test_a_reporter_with_no_run_in_the_round_has_no_known_model(self):
        """A stale report consolidated into a round its reviewer did not run in."""
        merged = scored_finding("F1", "k1", ["a", "z"], "accepted")
        card = scorecard([scored_event([scored_run("a", model="opus")])], [scored_round([merged])])["code"]
        models = card["reviewers"]["z"]["per_model"]
        self.assertEqual(list(models), ["?"])
        self.assertEqual((models["?"]["runs"], models["?"]["reported"]), (0, 1))

    def test_a_later_run_of_the_round_that_reviewed_takes_the_findings(self):
        """Whether the earlier one reviewed or failed; each run's spend stays with its own model."""
        for status in ("ok", "failed"):
            with self.subTest(status=status):
                events = [
                    scored_event([scored_run("a", status=status, billed=100, model="sonnet")]),
                    scored_event([scored_run("a", billed=300, model="opus")]),
                ]
                rounds = [scored_round([scored_finding("F1", "k1", ["a"], "accepted")])]
                models = scorecard(events, rounds)["code"]["reviewers"]["a"]["per_model"]
                sonnet, opus = models["sonnet"], models["opus"]
                self.assertEqual((sonnet["billed_tokens"], sonnet["reported"]), (100, 0))
                self.assertEqual((opus["billed_tokens"], opus["reported"]), (300, 1))

    def test_per_run_figures_are_none_without_a_divisor(self):
        unmeasured = scorecard([scored_event([scored_run("a", billed=0)])], [scored_round()])["code"]
        group = unmeasured["reviewers"]["a"]
        for figures in (group, group["per_model"]["?"]):
            self.assertEqual((figures["billed_per_run"], figures["cost_per_run"]), (None, None))
        events = [scored_event([scored_run("a", billed=100, cost=0.5), scored_run("a", billed=300)])]
        group = scorecard(events, [scored_round()])["code"]["reviewers"]["a"]
        self.assertEqual((group["billed_per_run"], group["cost_per_run"]), (200, 0.5))

    def test_per_run_figures_floor_the_tokens_and_round_the_cost(self):
        runs = [
            scored_run("a", billed=100, cost=0.1),
            scored_run("a", billed=301, cost=0.2),
            scored_run("a", billed=0, cost=0.4),
        ]
        group = scorecard([scored_event(runs)], [scored_round()])["code"]["reviewers"]["a"]
        for figures in (group, group["per_model"]["?"]):
            self.assertEqual(figures["billed_per_run"], 200)
            self.assertIsInstance(figures["billed_per_run"], int)
            self.assertEqual(figures["cost_per_run"], 0.2333)

    def test_panel_and_total_carry_no_models(self):
        card = scorecard([scored_event([scored_run("a", model="opus")])], [scored_round()])
        self.assertNotIn("per_model", card["code"]["panel"])
        self.assertNotIn("per_model", card["total"])
        self.assertIn("billed_per_run", card["code"]["panel"])

    def test_render_prints_no_model_row_for_a_seat_with_one_model(self):
        """It would repeat the seat's own two lines."""
        events = [scored_event([scored_run("a", billed=100, cost=0.5, model="sonnet")])]
        rows = self.rows(scorecard(events, [scored_round()])["code"])
        self.assertFalse(any("sonnet" in line or "per run" in line for line in rows))

    def test_render_prints_two_lines_per_model(self):
        rows = self.rows(self.two_models())
        withheld = "; rates withheld under 10 decided"
        counts = "%d reported: %d accepted, %d rejected, 0 duplicate, 0 open; %d found alone (%s)"
        # The fixture's findings carry no severity, so the accepted one is split as other.
        per_run = "1 run(s), %d billed, %d per run, $%.2f over 1 priced run(s), $%.2f per run" + withheld
        expected = [
            ("a", counts % (2, 1, 1, 2, "1 accepted: 1 other")),
            ("", "2 run(s), 400 billed, $2.00 over 2 priced run(s)" + withheld),
            ("  opus", counts % (1, 0, 1, 1, "0 accepted")),
            ("", per_run % (300, 300, 1.5, 1.5)),
            ("  sonnet", counts % (1, 1, 0, 1, "1 accepted: 1 other")),
            ("", per_run % (100, 100, 0.5, 0.5)),
        ]
        index = rows.index(SCORE_ROW % expected[0])
        self.assertEqual(rows[index : index + 6], [SCORE_ROW % row for row in expected])
        self.assertIn(scorecard_render._SCORECARD_MODELS.splitlines()[0], rows)

    def test_render_hides_an_unknown_model_of_failed_runs_alone(self):
        for status, shown in (("failed", False), ("ok", True)):
            with self.subTest(status=status):
                runs = [scored_run("a", model="opus"), scored_run("a", status=status)]
                rows = self.rows(scorecard([scored_event(runs)], [scored_round()])["code"])
                self.assertEqual(any(line.startswith("    ? ") for line in rows), shown)

    def test_render_puts_a_label_wider_than_the_column_on_its_own_line(self):
        wide = "claude-opus-5-1-20260901"
        events = [scored_event([scored_run("a", model=wide), scored_run("a", model="sonnet")])]
        rows = self.rows(scorecard(events, [scored_round()])["code"])
        index = rows.index("    " + wide)
        counts = "0 reported: 0 accepted, 0 rejected, 0 duplicate, 0 open; 0 found alone (0 accepted)"
        self.assertEqual(rows[index + 1], SCORE_ROW % ("", counts))


# --------------------------------------------------------------------------- severity and models

CARD_SHA = "c" * 64


def card_run(
    name: str,
    model: Optional[str] = None,
    status: str = "ok",
    billed: int = 100,
    cost: Optional[float] = None,
) -> Dict[str, Any]:
    """A reviewer entry as a review event records it."""
    run: Dict[str, Any] = {
        "id": name,
        "status": status,
        "snapshot": CARD_SHA[:12],
        "usage": {"billed_tokens": billed, "cost_usd": cost, "measured": bool(billed)},
    }
    if model:
        run["model"] = model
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


def without_severities(value: Any) -> Any:
    """``value`` without the split by severity, at every depth."""
    if isinstance(value, dict):
        return {
            key: without_severities(item)
            for key, item in value.items()
            if key != "alone_accepted_by_severity"
        }
    return value


class ScorecardSeverityAndModels(unittest.TestCase):
    """Found-alone acceptances split by severity, and each seat's figures per model."""

    def test_alone_accepted_split_by_last_severity(self):
        events = [card_event([card_run("a", "m")], "r1"), card_event([card_run("a", "m")], "r2")]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted", "high")],
            [card_finding("k1", ["a"], "accepted", "medium")],
        )
        reviewer = card(events, rounds)["reviewers"]["a"]
        for figures in (reviewer, reviewer["per_model"]["m"]):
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
        for figures in (reviewer, reviewer["per_model"]["m"], reviewers["b"]):
            self.assertEqual(sum(figures["alone_accepted_by_severity"].values()), figures["alone_accepted"])
        self.assertEqual(reviewers["b"]["alone_accepted_by_severity"], severities())

    def test_per_model_rows_split_one_seat(self):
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
        seat = card(events, rounds)["reviewers"]["a"]
        per_model = seat["per_model"]
        self.assertEqual(list(per_model), ["m-b", "m-a"])
        first, second = per_model["m-a"], per_model["m-b"]
        self.assertEqual((first["runs"], first["billed_tokens"], first["cost_usd"]), (1, 100, 0.1))
        self.assertEqual((second["runs"], second["billed_tokens"], second["cost_usd"]), (2, 600, 0.6))
        self.assertEqual((second["billed_per_run"], second["cost_per_run"]), (300, 0.3))
        self.assertEqual((first["reported"], first["accepted"], first["rejected"]), (1, 1, 0))
        self.assertEqual((second["reported"], second["accepted"], second["rejected"]), (2, 1, 1))
        self.assertEqual(second["alone_accepted_by_severity"], severities(high=1))
        for field in opt_report._SCORE_SPEND + opt_report._SCORE_FINDINGS + ("alone", "alone_accepted"):
            self.assertAlmostEqual(first[field] + second[field], seat[field], msg=field)
        for entry in per_model.values():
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
        per_model = card(events, rounds)["reviewers"]["a"]["per_model"]
        self.assertEqual(list(per_model), ["m-y", "m-z", "?"])
        self.assertEqual((per_model["?"]["runs"], per_model["?"]["reported"]), (0, 1))

    def test_per_model_thresholds_apply_per_model(self):
        events = [card_event([card_run("a", "m-a")], "r1"), card_event([card_run("a", "m-b")], "r2")]
        rounds = card_rounds(
            [card_finding("k%d" % number, ["a"], "accepted") for number in range(10)],
            [card_finding("late", ["a"], "rejected")],
        )
        seat = card(events, rounds)["reviewers"]["a"]
        self.assertEqual(seat["rejection_rate"], 0.091)
        self.assertEqual(seat["per_model"]["m-a"]["rejection_rate"], 0.0)
        self.assertIsNotNone(seat["per_model"]["m-a"]["billed_per_accepted"])
        self.assertIsNone(seat["per_model"]["m-b"]["rejection_rate"])
        self.assertIsNone(seat["per_model"]["m-b"]["billed_per_accepted"])

    def test_finding_counts_for_first_reporting_model(self):
        events = [card_event([card_run("a", "m-a")], "r1"), card_event([card_run("a", "m-b")], "r2")]
        rounds = card_rounds(
            [card_finding("k1", ["a"], "accepted")],
            [card_finding("k1", ["a"], "accepted")],
        )
        per_model = card(events, rounds)["reviewers"]["a"]["per_model"]
        self.assertEqual((per_model["m-a"]["reported"], per_model["m-a"]["alone_accepted"]), (1, 1))
        self.assertEqual((per_model["m-b"]["reported"], per_model["m-b"]["runs"]), (0, 1))

    def test_first_round_without_model_is_unknown(self):
        later = card_event([card_run("a", "m-x")], "r2")
        rounds = card_rounds([card_finding("k1", ["a"], "accepted")], [card_finding("k1", ["a"], "accepted")])
        for first in (card_event([card_run("a")], "r1"), card_event([card_run("b", "m-b")], "r1")):
            with self.subTest(first=first["reviewers"][0]["id"]):
                per_model = card([first, later], rounds)["reviewers"]["a"]["per_model"]
                self.assertEqual(per_model["?"]["reported"], 1)
                self.assertEqual(per_model["m-x"]["reported"], 0)

    def test_per_model_failed_run_does_not_take_findings(self):
        events = [
            card_event([card_run("a", "m-a", billed=100)], "r1"),
            card_event([card_run("a", "m-b", status="failed", billed=50)], "r1"),
        ]
        rounds = card_rounds([card_finding("k1", ["a"], "accepted")])
        per_model = card(events, rounds)["reviewers"]["a"]["per_model"]
        model_a, model_b = per_model["m-a"], per_model["m-b"]
        self.assertEqual((model_a["reported"], model_a["runs"], model_a["billed_tokens"]), (1, 1, 100))
        self.assertEqual((model_b["reported"], model_b["runs"], model_b["failed_runs"]), (0, 1, 1))
        self.assertEqual(model_b["billed_tokens"], 50)

    def test_every_figure_of_a_round(self):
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
            without_severities(result["reviewers"]),
            {
                "a": dict(a_figures, per_model={"sonnet": a_figures}),
                "b": dict(b_figures, per_model={"opus": b_figures}),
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


if __name__ == "__main__":
    unittest.main()
