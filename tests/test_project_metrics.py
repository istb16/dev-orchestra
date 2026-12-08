"""What a Project's linked workflows cost, read read-only (#440)."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from typing import Any, Dict, List
from unittest import mock

from helpers import IsolatedCase, make_dir_link, remove_link

from orchestrator import config as config_mod
from orchestrator import project_drift as drift
from orchestrator import project_metrics as pm
from orchestrator import project_store as store
from orchestrator import workspace as ws

WF = "p.t-1"


def account(**counts: Any) -> Dict[str, Any]:
    """A stage's token account: ``runs`` and the rest as given, everything else 0."""
    entry: Dict[str, Any] = {"runs": 0, "measured_runs": 0, "priced_runs": 0, "cost_usd": 0.0}
    entry.update(dict.fromkeys(pm.TOKEN_FIELDS, 0))
    entry.update(counts)
    return entry


def copy_tokens(**counts: Any) -> Dict[str, Any]:
    """``tokens`` as ``project task report`` copies it."""
    tokens = account(**counts)
    tokens.update({"tool_reported_runs": 0, "complete": True, "priced": True})
    return tokens


class TestRunTime(unittest.TestCase):
    def test_run_time_sums_charged_seconds(self):
        events = [
            {"stage": "implementer", "status": "ok", "charged_seconds": 100.0, "duration_seconds": 120.0},
            {
                "stage": "review",
                "status": "ok",
                "charged_seconds": 300.0,
                "reviewers": [{"duration_seconds": 150.0}, {"duration_seconds": 150.0}],
            },
            {"stage": "risk_judge", "status": "ok", "charged_seconds": 5.5, "duration_seconds": 5.5},
            {"stage": "workflow", "status": "created"},
        ]
        self.assertEqual(pm.run_time_of(events), (405.5, True))

    def test_run_time_skipped_charge_uses_durations(self):
        events = [
            {
                "status": "ok",
                "charged_seconds": 0,
                "charge_skipped": "no in-flight entry for this token",
                "duration_seconds": 100.0,
                "suspended_seconds": 30.0,
            },
            {
                "status": "ok",
                "charged_seconds": 0,
                "charge_skipped": "no in-flight entry for this token",
                "reviewers": [{"duration_seconds": 40.0}, {"duration_seconds": 60.0}],
                "suspended_seconds": 10.0,
            },
        ]
        self.assertEqual(pm.run_time_of(events), (160.0, True))

    def test_run_time_abandoned_is_unknown(self):
        abandoned = {"status": "abandoned", "charged_seconds": 0, "reason": "the process is gone"}
        unmeasured = {"status": "ok", "charged_seconds": 0, "charge_skipped": "no in-flight entry"}
        mangled = dict(unmeasured, reviewers=[{"duration_seconds": 10.0}, {"duration_seconds": "x"}])
        for event in (abandoned, unmeasured, mangled):
            with self.subTest(event=event):
                self.assertEqual(
                    pm.run_time_of([{"status": "ok", "charged_seconds": 7}, event]), (7.0, False)
                )

    def test_run_time_edges(self):
        skipped = {"status": "ok", "charged_seconds": 0, "charge_skipped": "no in-flight entry"}
        cases = [
            # More sleep than duration: clamped at zero, not subtracted from the total.
            ([dict(skipped, duration_seconds=10.0, suspended_seconds=30.0)], (7.0, True)),
            ([dict(skipped, reviewers=[{"duration_seconds": 5.0}], suspended_seconds=30.0)], (7.0, True)),
            # A sleep that is not a number: the run's time is not known.
            ([dict(skipped, duration_seconds=10.0, suspended_seconds="x")], (7.0, False)),
            ([dict(skipped, duration_seconds=10.0, suspended_seconds=True)], (7.0, False)),
            # A negative charge counts as nothing.
            ([{"status": "ok", "charged_seconds": -5.0}], (7.0, True)),
            # A reviewer entry that is not a mapping.
            ([dict(skipped, reviewers=[{"duration_seconds": 5.0}, "x"])], (7.0, False)),
            # The event's own duration wins over its reviewers'.
            ([dict(skipped, duration_seconds=50.0, reviewers=[{"duration_seconds": 10.0}])], (57.0, True)),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra):
                events = [{"status": "ok", "charged_seconds": 7}, *extra]
                self.assertEqual(pm.run_time_of(events), expected)

    def test_a_number_too_large_for_a_float_is_not_finite(self):
        huge = 10**400
        self.assertEqual(pm.run_time_of([{"status": "ok", "charged_seconds": huge}]), (0.0, True))
        skipped = {"status": "ok", "charged_seconds": 0, "charge_skipped": "x", "duration_seconds": 10.0}
        self.assertEqual(pm.run_time_of([dict(skipped, suspended_seconds=huge)]), (0.0, False))
        figures = pm.figures_of_copy(
            {
                "tokens": copy_tokens(runs=1, measured_runs=1, priced_runs=1, cost_usd=huge),
                "run_time": {"seconds": huge, "complete": True},
            }
        )
        assert figures is not None
        self.assertEqual(
            (figures.cost_usd, figures.run_time_seconds, figures.run_time_complete), (0.0, 0.0, False)
        )
        self.assertFalse(figures.priced)

    def test_run_time_survives_budget_reset(self):
        state = {
            "ledger": {"runtime_seconds": 0.0, "tokens": {"by_stage": {}}},
            "events": [{"status": "ok", "charged_seconds": 900.0}, {"status": "ok", "charged_seconds": 60.0}],
        }
        figures = pm.figures_of_state(state)
        self.assertEqual((figures.run_time_seconds, figures.run_time_complete), (960.0, True))

    def test_no_events_is_complete_and_a_mangled_log_is_not(self):
        self.assertEqual(pm.run_time_of(None), (0.0, True))
        self.assertEqual(pm.run_time_of([]), (0.0, True))
        self.assertEqual(pm.run_time_of({"a": 1}), (0.0, False))

    def test_a_charge_that_is_not_a_finite_number_is_not_counted(self):
        events = [{"status": "ok", "charged_seconds": value} for value in (True, "10", float("nan"))]
        self.assertEqual(pm.run_time_of(events), (0.0, True))


class TestFigures(unittest.TestCase):
    def test_zero_runs_complete(self):
        figures = pm.figures_of_state({"ledger": {}})
        self.assertEqual((figures.runs, figures.cost_usd, figures.run_time_seconds), (0, 0.0, 0.0))
        self.assertEqual(figures.tokens, dict.fromkeys(pm.TOKEN_FIELDS, 0))
        self.assertTrue(figures.tokens_complete and figures.priced and figures.run_time_complete)

    def test_figures_of_state_sums_the_stages(self):
        state = {
            "ledger": {
                "tokens": {
                    "by_stage": {
                        "implementer": account(
                            runs=2, measured_runs=2, priced_runs=1, cost_usd=1.5, total_tokens=900
                        ),
                        "review": account(runs=1, measured_runs=0, total_tokens=100),
                    },
                    "by_label": {"claude": account(runs=1, total_tokens=5000)},
                }
            }
        }
        figures = pm.figures_of_state(state)
        self.assertEqual((figures.runs, figures.measured_runs, figures.priced_runs), (3, 2, 1))
        self.assertEqual((figures.cost_usd, figures.tokens["total_tokens"]), (1.5, 1000))
        self.assertFalse(figures.tokens_complete)
        self.assertFalse(figures.priced)

    def test_figures_of_copy(self):
        result = {
            "tokens": copy_tokens(runs=2, measured_runs=2, priced_runs=2, cost_usd=0.75, billed_tokens=42),
            "run_time": {"seconds": 120.5, "complete": True},
        }
        figures = pm.figures_of_copy(result)
        assert figures is not None
        self.assertEqual((figures.runs, figures.cost_usd, figures.tokens["billed_tokens"]), (2, 0.75, 42))
        self.assertEqual((figures.run_time_seconds, figures.run_time_complete), (120.5, True))
        self.assertTrue(figures.tokens_complete and figures.priced)

    def test_old_copy_without_run_time(self):
        for run_time in (None, {"seconds": -1, "complete": True}, {"seconds": 5, "complete": "yes"}):
            with self.subTest(run_time=run_time):
                result: Dict[str, Any] = {"tokens": copy_tokens(runs=1, measured_runs=1, priced_runs=1)}
                if run_time is not None:
                    result["run_time"] = run_time
                figures = pm.figures_of_copy(result)
                assert figures is not None
                self.assertEqual((figures.run_time_seconds, figures.run_time_complete), (0.0, False))

    def test_a_copy_lacking_a_figure_is_a_floor(self):
        tokens = copy_tokens(runs=1, measured_runs=1, priced_runs=1)
        del tokens["cost_usd"], tokens["cache_read_tokens"]
        figures = pm.figures_of_copy({"tokens": tokens})
        assert figures is not None
        self.assertFalse(figures.priced)
        self.assertFalse(figures.tokens_complete)
        self.assertEqual(figures.tokens["cache_read_tokens"], 0)

    def test_a_copy_without_an_account_gives_none(self):
        for tokens in (None, "x", {"runs": "1", "measured_runs": 0, "priced_runs": 0}, {}):
            with self.subTest(tokens=tokens):
                self.assertIsNone(pm.figures_of_copy({"tokens": tokens}))


def round_event(stage: str, *reviewers: Any, status: str = "ok") -> Dict[str, Any]:
    """A review round's event as ``Ledger.end`` writes it."""
    return {"stage": stage, "status": status, "charged_seconds": 10.0, "reviewers": list(reviewers)}


def seat(reviewer_id: str, role: Any = None, **extra: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"id": reviewer_id, "status": "ok", "invoked": True}
    if role is not None:
        entry["role"] = role
    entry.update(extra)
    return entry


class TestReviewerRuns(unittest.TestCase):
    def test_reviewer_runs_by_stage_and_role(self):
        events = [
            round_event("design_review", seat("arch-1", "architecture")),
            round_event(
                "review", seat("sec-b", "security"), seat("gen-1", "general"), seat("sec-a", "security")
            ),
            round_event("review", seat("gen-2"), seat("gen-1", "")),
        ]
        tally, complete = pm.reviewer_runs_of(events)
        self.assertTrue(complete)
        self.assertEqual(
            pm.reviewer_rows(tally),
            [
                {"stage": "review", "role": "general", "runs": 3, "ids": ["gen-1", "gen-2"]},
                {"stage": "review", "role": "security", "runs": 2, "ids": ["sec-a", "sec-b"]},
                {"stage": "design_review", "role": "architecture", "runs": 1, "ids": ["arch-1"]},
            ],
        )

    def test_reviewer_runs_invoked_only(self):
        events = [
            round_event(
                "review",
                seat("a", "general", status="failed"),
                seat("b", "general", status="failed", invoked=False),
                {"id": "c", "role": "general", "status": "ok"},
            )
        ]
        tally, complete = pm.reviewer_runs_of(events)
        self.assertTrue(complete)
        self.assertEqual(tally, {("review", "general"): (2, frozenset({"a", "c"}))})

    def test_reviewer_runs_reruns_count_separately(self):
        first = round_event("review", seat("a", "general"), seat("b", "security"))
        rerun = dict(round_event("review", seat("b", "security")), iteration=1)
        tally, _ = pm.reviewer_runs_of([dict(first, iteration=1), rerun])
        self.assertEqual(
            pm.reviewer_rows(tally),
            [
                {"stage": "review", "role": "general", "runs": 1, "ids": ["a"]},
                {"stage": "review", "role": "security", "runs": 2, "ids": ["b"]},
            ],
        )

    def test_reviewer_runs_gaps(self):
        ran = round_event("review", seat("a", "general"))
        for gap in (
            {"stage": "review", "status": "abandoned", "charged_seconds": 0, "reason": "dead"},
            round_event("design_review", seat("b", "general"), "b"),
            {"stage": "review", "status": "failed", "charged_seconds": 3.0, "error": "boom"},
        ):
            with self.subTest(gap=gap):
                tally, complete = pm.reviewer_runs_of([ran, gap])
                self.assertFalse(complete)
                self.assertEqual(tally[("review", "general")], (1, frozenset({"a"})))
        ignored = [
            ran,
            {"stage": "review", "status": "refused", "refused_by": "context", "reviewers": []},
            round_event("implementer", seat("x", "general")),
            {"stage": "review", "status": "done"},
            "not an event",
        ]
        self.assertEqual(pm.reviewer_runs_of(ignored), ({("review", "general"): (1, frozenset({"a"}))}, True))
        self.assertEqual(pm.reviewer_runs_of(None), ({}, True))
        self.assertEqual(pm.reviewer_runs_of({}), ({}, False))

    def test_tally_of_rows_drops_a_malformed_row(self):
        rows = [
            {"stage": "review", "role": "general", "runs": 2, "ids": ["a"]},
            {"stage": "build", "role": "general", "runs": 1, "ids": []},
            {"stage": "review", "role": "general", "runs": True, "ids": []},
        ]
        self.assertEqual(pm.tally_of_rows(rows), ({("review", "general"): (2, frozenset({"a"}))}, False))
        self.assertEqual(pm.tally_of_rows(None), ({}, False))

    def test_figures_carry_reviewer_runs(self):
        state = {"events": [round_event("review", seat("a", "general"))]}
        figures = pm.figures_of_state(state)
        self.assertEqual(
            (figures.reviewers, figures.reviewers_complete),
            ({("review", "general"): (1, frozenset({"a"}))}, True),
        )
        copy = {
            "tokens": copy_tokens(),
            "reviewer_runs": {"entries": pm.reviewer_rows(figures.reviewers), "complete": True},
        }
        figures = pm.figures_of_copy(copy)
        assert figures is not None
        self.assertEqual(
            (figures.reviewers, figures.reviewers_complete),
            ({("review", "general"): (1, frozenset({"a"}))}, True),
        )
        for reviewer_runs in (None, {"entries": [], "complete": False}):
            figures = pm.figures_of_copy(dict(copy, reviewer_runs=reviewer_runs))
            assert figures is not None
            self.assertEqual((figures.reviewers, figures.reviewers_complete), ({}, False))


class _WorkspaceCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.loaded = config_mod.load(self.project, validate_result=False)
        self.paths = store.locate(self.loaded)
        self.workspace = ws.Workspace(self.project, self.paths.workspace, WF)

    def make(self, state: Any, wf_id: str = WF) -> str:
        folder = os.path.join(self.paths.workspace, ws.WORKFLOWS, wf_id)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "state.json"), "w", encoding="utf-8") as handle:
            handle.write(state if isinstance(state, str) else json.dumps(state))
        return folder

    def read(self, wf_id: Any = WF, budget: Any = None):
        return pm.read_workflow(self.paths, wf_id, drift.listed_workflows(self.paths), budget or pm._Budget())

    def live_state(self) -> Dict[str, Any]:
        return {
            "ledger": {
                "tokens": {"by_stage": {"implementer": account(runs=1, measured_runs=1, total_tokens=10)}}
            },
            "events": [{"status": "ok", "charged_seconds": 12.0}],
        }


class TestReadWorkflow(_WorkspaceCase):
    def test_a_listed_workflow_is_read(self):
        self.make(self.live_state())
        figures, notes = self.read()
        assert figures is not None
        self.assertEqual(
            (figures.runs, figures.tokens["total_tokens"], figures.run_time_seconds), (1, 10, 12.0)
        )
        self.assertEqual(notes, [])

    def test_a_workflow_without_state_is_not_read(self):
        os.makedirs(os.path.join(self.paths.workspace, ws.WORKFLOWS, WF))
        self.assertEqual(self.read(), (None, []))

    def test_guard_refuses_link_and_unlisted(self):
        self.make(self.live_state())
        for wf_id in ("p.t-2", " p.t-1", "../p.t-1", 7, None):
            with self.subTest(wf_id=wf_id):
                self.assertEqual(self.read(wf_id), (None, []))

    def test_a_linked_folder_is_not_read(self):
        """A junction on Windows, a symlink elsewhere: listed, and refused."""
        target = os.path.join(self.tmp, "elsewhere")
        os.makedirs(target)
        with open(os.path.join(target, "state.json"), "w", encoding="utf-8") as handle:
            json.dump(self.live_state(), handle)
        link = self.workspace.dir
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        self.assertIn(WF, drift.listed_workflows(self.paths))
        self.assertEqual(self.read(), (None, ["workflow p.t-1 is reached through a link and is not read"]))

    def test_unreadable_state_is_a_note(self):
        for text, why in (("{", "not valid JSON"), ("[]", "not a mapping")):
            with self.subTest(text=text):
                self.make(text)
                figures, notes = self.read()
                self.assertIsNone(figures)
                self.assertEqual(notes, ["workflow p.t-1: state.json is %s" % why])

    def test_state_over_the_cap_is_a_note(self):
        self.make(self.live_state())
        with mock.patch.object(store, "WORKFLOW_STATE_CAP", 10):
            figures, notes = self.read()
        self.assertIsNone(figures)
        self.assertEqual(len(notes), 1)
        self.assertIn("state.json cannot be read", notes[0])

    def test_an_account_that_raises_is_a_note(self):
        self.make({"ledger": {"tokens": {"by_stage": {"implementer": {"runs": "many"}}}}})
        figures, notes = self.read()
        self.assertIsNone(figures)
        self.assertEqual(notes, ["workflow p.t-1: its figures could not be read (ValueError)"])

    def test_read_budget(self):
        self.make(self.live_state())
        self.make(self.live_state(), "p.t-2")
        size = len(json.dumps(self.live_state()))
        budget = pm._Budget(size + 1)
        first, _ = self.read(WF, budget)
        self.assertIsNotNone(first)
        second, notes = self.read("p.t-2", budget)
        self.assertIsNone(second)
        self.assertEqual(
            notes, ["workflow p.t-2 is not read: the read budget of %d bytes is spent" % (size + 1)]
        )
        third, notes = self.read(WF, budget)
        self.assertIsNone(third)
        self.assertEqual(len(notes), 1)

    def test_the_default_budget(self):
        self.assertEqual(pm._Budget().left, pm.READ_BUDGET)
        self.assertEqual(pm.READ_BUDGET, 256 * 1024 * 1024)


def linked(*ids: str) -> List[Dict[str, Any]]:
    return [{"id": wf_id, "started_at": "2026-12-01T00:00:00Z", "current": False} for wf_id in ids]


def result(wf_id: str, copied_at: str, total: int, **extra: Any) -> Dict[str, Any]:
    entry = {
        "workflow": wf_id,
        "copied_at": copied_at,
        "tokens": copy_tokens(runs=1, measured_runs=1, priced_runs=1, cost_usd=0.5, total_tokens=total),
        "run_time": {"seconds": 30.0, "complete": True},
    }
    entry.update(extra)
    return entry


class TestTaskMetrics(_WorkspaceCase):
    def metrics(self, records: Dict[str, Any]) -> Dict[str, pm.TaskMetrics]:
        project = mock.Mock(tasks=dict.fromkeys(records))
        state_read = store.StateRead({"tasks": records}, "")
        return pm.task_metrics(self.paths, project, state_read, drift.listed_workflows(self.paths))

    def candidate_metrics(self, records: Dict[str, Any], candidates: Dict[str, str]):
        project = mock.Mock(tasks=dict.fromkeys(records))
        state_read = store.StateRead({"tasks": records}, "")
        return pm.task_metrics(
            self.paths, project, state_read, drift.listed_workflows(self.paths), candidates
        )

    def test_a_candidate_with_no_folder_is_not_run_but_others_are_unread(self):
        found = self.candidate_metrics({"a": {"workflows": linked("p.t-1")}}, {"a": "p.t-1"})
        self.assertEqual(found["a"].unread, ())
        # An id the guard refuses is never "not run", even as the candidate.
        found = self.candidate_metrics({"a": {"workflows": linked("p t 1")}}, {"a": "p t 1"})
        self.assertEqual(found["a"].unread, ("p t 1",))
        # Two links with no folder: only the task's current candidate counts as not run.
        found = self.candidate_metrics({"a": {"workflows": linked("p.t-1", "p.t-2")}}, {"a": "p.t-2"})
        self.assertEqual(found["a"].unread, ("p.t-1",))

    def test_workflow_counted_once(self):
        self.make(self.live_state())
        found = self.metrics({"a": {"workflows": linked(WF, WF)}, "b": {"workflows": linked(WF)}})
        self.assertEqual((found["a"].workflows, found["a"].tokens["total_tokens"]), (1, 10))
        self.assertEqual((found["b"].workflows, found["b"].tokens["total_tokens"]), (0, 0))
        self.assertEqual(found["b"].notes, ("workflow p.t-1 is counted under task a, which links it first",))
        self.assertEqual(found["a"].notes, ())

    def test_live_preferred_over_copy(self):
        self.make(self.live_state())
        found = self.metrics(
            {"a": {"workflows": linked(WF), "results": [result(WF, "2026-12-02T00:00:00Z", 999)]}}
        )
        metrics = found["a"]
        self.assertEqual((metrics.tokens["total_tokens"], metrics.run_time_seconds), (10, 12.0))
        self.assertEqual((metrics.from_copy, metrics.unread), ((), ()))
        self.assertEqual(metrics.cost_usd, 0.0)

    def test_copy_substitutes_when_gone(self):
        results = [
            result(WF, "2026-12-03T00:00:00Z", 300),
            result(WF, "2026-12-01T00:00:00Z", 100),
            result(WF, "2026-12-03T00:00:00Z", 333),
            result("p.t-2", "2026-12-09T00:00:00Z", 900),
        ]
        metrics = self.metrics({"a": {"workflows": linked(WF), "results": results}})["a"]
        self.assertEqual(metrics.tokens["total_tokens"], 333)
        self.assertEqual((metrics.from_copy, metrics.unread), ((WF,), ()))
        self.assertEqual((metrics.cost_usd, metrics.run_time_seconds), (0.5, 30.0))
        self.assertTrue(metrics.priced and metrics.tokens_complete and metrics.run_time_complete)

    def test_latest_copy(self):
        self.assertIsNone(pm.latest_copy(None, WF))
        self.assertIsNone(pm.latest_copy(["x", {"workflow": WF}], WF))
        later = {"workflow": WF, "copied_at": "2026-12-02T00:00:00Z", "n": 2}
        tied = dict(later, n=3)
        self.assertIs(
            pm.latest_copy([later, {"workflow": WF, "copied_at": "2026-12-01T00:00:00Z"}, tied], WF), tied
        )

    def test_unread_marks_incomplete(self):
        metrics = self.metrics({"a": {"workflows": linked(WF)}})["a"]
        self.assertEqual((metrics.workflows, metrics.unread, metrics.from_copy), (1, (WF,), ()))
        self.assertFalse(metrics.priced or metrics.tokens_complete or metrics.run_time_complete)

    def test_old_copy_without_run_time(self):
        old = result(WF, "2026-12-02T00:00:00Z", 5)
        del old["run_time"]
        metrics = self.metrics({"a": {"workflows": linked(WF), "results": [old]}})["a"]
        self.assertEqual(metrics.from_copy, (WF,))
        self.assertFalse(metrics.run_time_complete)
        self.assertTrue(metrics.priced and metrics.tokens_complete)

    def test_guard_refuses_unlisted_and_falls_back_to_the_copy(self):
        self.make(self.live_state(), "p.t-9")
        records = {
            "a": {"workflows": linked("p.t-2"), "results": [result("p.t-2", "2026-12-02T00:00:00Z", 7)]}
        }
        metrics = self.metrics(records)["a"]
        self.assertEqual((metrics.from_copy, metrics.tokens["total_tokens"]), (("p.t-2",), 7))

    def test_read_budget(self):
        self.make(self.live_state())
        self.make(self.live_state(), "p.t-2")
        size = len(json.dumps(self.live_state()))
        records = {
            "a": {"workflows": linked(WF)},
            "b": {"workflows": linked("p.t-2"), "results": [result("p.t-2", "2026-12-02T00:00:00Z", 7)]},
            "c": {"workflows": linked("p.t-3")},
        }
        self.make(self.live_state(), "p.t-3")
        with mock.patch.object(pm, "READ_BUDGET", size + 1):
            found = self.metrics(records)
        self.assertEqual(found["a"].tokens["total_tokens"], 10)
        self.assertEqual(found["b"].from_copy, ("p.t-2",))
        self.assertEqual(found["c"].unread, ("p.t-3",))
        for task_id in ("b", "c"):
            self.assertEqual(len(found[task_id].notes), 1, task_id)
            self.assertIn("read budget", found[task_id].notes[0])

    def test_zero_runs_complete(self):
        self.make({"version": 1, "runs": []})
        metrics = self.metrics({"a": {"workflows": linked(WF)}})["a"]
        self.assertEqual(metrics.as_json(), dict(pm.NO_METRICS.as_json(), workflows=1))

    def test_send_backs_counted(self):
        history = [
            {"kind": "sent-back", "at": "2026-12-01T00:00:00Z"},
            {"kind": "confirmed"},
            "sent-back",
            ["sent-back"],
            {"kind": "sent-back"},
        ]
        self.assertEqual(pm.send_backs({"decision_history": history}), 2)
        self.assertEqual(pm.send_backs({"decision_history": None}), 0)
        self.assertEqual(self.metrics({"a": {"decision_history": history}})["a"].send_backs, 2)

    def test_a_task_with_no_record(self):
        self.assertEqual(self.metrics({"a": None})["a"], pm.NO_METRICS)

    def reviewed_state(self, *reviewers: Any) -> Dict[str, Any]:
        return dict(self.live_state(), events=[round_event("review", *reviewers)])

    def test_reviewers_from_copy_and_old_copy(self):
        self.make(self.reviewed_state(seat("live", "general")))
        rows = [{"stage": "design_review", "role": "architecture", "runs": 2, "ids": ["arch-1"]}]
        results = [
            result("p.t-2", "2026-12-01T00:00:00Z", 1, reviewer_runs={"entries": [], "complete": True}),
            result("p.t-2", "2026-12-02T00:00:00Z", 1, reviewer_runs={"entries": rows, "complete": True}),
            result(WF, "2026-12-02T00:00:00Z", 1, reviewer_runs={"entries": rows, "complete": True}),
        ]
        metrics = self.metrics({"a": {"workflows": linked(WF, "p.t-2"), "results": results}})["a"]
        self.assertEqual(metrics.from_copy, ("p.t-2",))
        self.assertEqual(
            metrics.as_json()["reviewers"],
            [
                {"stage": "review", "role": "general", "runs": 1, "ids": ["live"]},
                {"stage": "design_review", "role": "architecture", "runs": 2, "ids": ["arch-1"]},
            ],
        )
        self.assertTrue(metrics.reviewers_complete)
        old = result("p.t-2", "2026-12-03T00:00:00Z", 1)
        metrics = self.metrics({"a": {"workflows": linked("p.t-2"), "results": [old]}})["a"]
        self.assertEqual((metrics.reviewers, metrics.reviewers_complete), ((), False))
        unread = self.metrics({"a": {"workflows": linked("p.t-3")}})["a"]
        self.assertFalse(unread.reviewers_complete)

    def test_reviewers_counted_once(self):
        self.make(self.reviewed_state(seat("a", "general"), seat("b", "security")))
        found = self.metrics({"a": {"workflows": linked(WF, WF)}, "b": {"workflows": linked(WF)}})
        self.assertEqual(
            [(row["role"], row["runs"]) for row in found["a"].reviewers], [("general", 1), ("security", 1)]
        )
        self.assertTrue(found["a"].reviewers_complete)
        self.assertEqual((found["b"].reviewers, found["b"].reviewers_complete), ((), True))


class TestOutcomes(unittest.TestCase):
    def tasks(self, *states: str) -> List[Any]:
        return [mock.Mock(state=state) for state in states]

    def test_outcomes(self):
        self.assertEqual(
            pm.outcomes(self.tasks("done", "done", "done", "rejected", "draft", "running")),
            {"accepted": 3, "rejected": 1, "success_rate": 0.75},
        )
        self.assertEqual(
            pm.outcomes(self.tasks("draft", "on-hold")), {"accepted": 0, "rejected": 0, "success_rate": None}
        )
        self.assertEqual(pm.outcomes(self.tasks("done", "rejected", "rejected"))["success_rate"], 0.3333)


if __name__ == "__main__":
    unittest.main()
