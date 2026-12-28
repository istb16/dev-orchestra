"""``cost_estimate``: what one run of a seat is expected to cost, from run logs or the built-in table (T6)."""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional, Tuple

from helpers import usage_dict

from orchestra import cost_estimate, run_log
from orchestra import workspace as ws
from orchestra.tasks import Member

OPUS = {"family": "opus"}
SONNET = {"family": "sonnet"}


def member(events: List[Dict[str, Any]], root: str = "root") -> Member:
    return Member("w", ws.Workspace(root, workflow="w"), {"events": events}, "w", {}, "")


def run(cost: Optional[float], model: str, provider: str = "claude", **fields: Any) -> Dict[str, Any]:
    """One run as a run-end event, or a round's ``reviewers`` entry, holds it."""
    return dict(
        {
            "provider": provider,
            "model": model,
            "invoked": True,
            "status": "ok",
            "usage": usage_dict(cost_usd=cost),
        },
        **fields,
    )


def event(stage: str, at: int, cost: Optional[float], model: str, **fields: Any) -> Dict[str, Any]:
    return dict(run(cost, model, **fields), stage=stage, at="2026-12-01T00:%02d:00Z" % at)


def review(at: int, *runs: Dict[str, Any]) -> Dict[str, Any]:
    return {"stage": "review", "at": "2026-12-01T00:%02d:00Z" % at, "reviewers": list(runs)}


#: A workflow's run log: what each case below is read from.
EVENTS: List[Dict[str, Any]] = [
    # The implementer under its alias, its display string and its full id: three samples only together.
    event("implementer", 1, 1.0, "opus"),
    event("implementer", 2, 3.0, "claude-opus-4-8"),
    event("implementer", 3, 2.0, "Opus (latest)"),
    # Neither a failed run nor an unpriced one is a sample, and one never started is no run at all.
    event("implementer", 4, 90.0, "opus", status="failed"),
    event("implementer", 5, None, "opus"),
    event("implementer", 6, 80.0, "opus", invoked=False),
    # Two of three: not enough.
    event("review_fixer", 7, 9.0, "opus"),
    event("review_fixer", 8, 9.0, "opus"),
    # A perspective short of its three samples, in a stage that has them.
    review(
        9,
        run(0.5, "opus", id="claude-correctness"),
        run(4.0, "opus", id="claude-callers"),
        run(None, "gpt-5", "codex", id="codex-correctness"),
    ),
    review(10, run(0.7, "opus", id="claude-correctness"), run(5.0, "opus", id="claude-callers")),
    review(11, run(0.6, "opus", id="claude-correctness")),
]


class TestMedians(unittest.TestCase):
    def setUp(self) -> None:
        self.runs = run_log.runs_of(member(EVENTS))
        self.known = cost_estimate.medians(self.runs)

    def estimate(self, stage: str, perspective: Optional[str], provider: str, model: Any) -> Any:
        return tuple(cost_estimate.estimate(stage, perspective, provider, model, self.known))

    def test_matches_the_ledger_fixture(self):
        self.assertEqual(len(self.runs), 13, "the run never started is not one")
        cases: List[Tuple[str, Any, Any]] = [
            ("alias, display and id share a key", ("implementer", None, "claude", OPUS), (2.0, "median")),
            ("three samples", ("review", "correctness", "claude", OPUS), (0.6, "median")),
            # callers has two: the five opus runs of the stage, 0.5, 0.6, 0.7, 4 and 5.
            ("the stage's", ("review", "callers", "claude", OPUS), (0.7, "stage-median")),
            ("two samples are not enough", ("review_fixer", None, "claude", OPUS), (2.42, "table")),
            ("another family", ("implementer", None, "claude", SONNET), (0.74, "table")),
            ("no run at all", ("architect", None, "claude", OPUS), (1.11, "table")),
        ]
        for case, args, expected in cases:
            with self.subTest(case=case):
                self.assertEqual(self.estimate(*args), expected)

    def test_an_unpriced_run_is_never_zero(self):
        """Codex reports no cost: it is charged the claude price of the seat, and marked so."""
        self.assertEqual(
            self.estimate("review", "correctness", "codex", {"family": "gpt-5"}), (0.6, "claude-median")
        )
        self.assertEqual(self.estimate("review", "security", "codex", None), (0.7, "claude-median"))
        # With no claude run either: the table's opus price.
        self.assertEqual(self.estimate("architect", None, "codex", None), (1.11, "claude-median"))
        spent = cost_estimate.spent([], self.known)
        self.assertEqual(tuple(spent), (0.0, 0))
        account = {"runs": 3, "priced_runs": 1, "cost_usd": 5.0}
        ledger = {"tokens": {"by_stage": {"implementer": account}}}
        self.assertEqual(tuple(cost_estimate.spent([ledger, None, "x"], self.known)), (9.0, 2))
        for stage, seats in cost_estimate.TABLE.items():
            with self.subTest(stage=stage):
                self.assertTrue(all(price > 0 for price in seats.values()))

    def test_an_implausible_record_is_ignored(self):
        def stored(**account: Any) -> Dict[str, Any]:
            return {"tokens": {"by_stage": {"architect": account}}}

        for cost in (1e300, float("nan"), float("inf"), -5.0, 10001.0, 10**400):
            with self.subTest(cost=cost):
                run = {"stage": "architect", "cost_usd": cost, "provider": "claude", "model": "opus"}
                self.assertEqual(cost_estimate.medians([run] * 3), {})
                ledger = stored(runs=1, priced_runs=1, cost_usd=cost)
                self.assertEqual(tuple(cost_estimate.spent([ledger], {})), (0.0, 0))
        for runs in (10**30, float("inf"), -1):
            with self.subTest(runs=runs):
                ledger = stored(runs=runs, priced_runs=0, cost_usd=1.0)
                self.assertEqual(tuple(cost_estimate.spent([ledger], {})), (0.0, 0))

    def test_only_the_newest_samples_count(self):
        newest = cost_estimate.MAX_SAMPLES
        events = [event("architect", 0, 100.0, "opus") for _ in range(newest)]
        events += [event("architect", 1, 1.0, "opus") for _ in range(newest)]
        known = cost_estimate.medians(run_log.runs_of(member(events)))
        self.assertEqual(cost_estimate.estimate("architect", None, "claude", OPUS, known).usd, 1.0)


class TestTable(unittest.TestCase):
    def test_a_family_with_no_price_takes_its_factor(self):
        for stage, perspective, family, expected in (
            ("architect", "", "fable", 2.55),  # 1.11 x 2.3
            ("design_review", "architecture", "sonnet", 0.40),  # the general opus price x 0.4
            ("review", "callers", "sonnet", 1.26),
            ("fix_check", "", "sonnet", 0.26),
            ("review", "data", "opus", 0.64),
            ("architect", "", "", 1.11),  # a family nobody can name is charged as opus
        ):
            with self.subTest(stage=stage, perspective=perspective, family=family):
                price = cost_estimate.table_price(stage, perspective, family)
                self.assertEqual(cost_estimate.cents(price), expected)


class TestCodexShares(unittest.TestCase):
    """A Codex seat whose family and effort were measured is charged its share of the opus price."""

    def usd(self, model: Any, known: Any, perspective: str = "correctness", provider: str = "codex") -> float:
        found = cost_estimate.estimate("review", perspective, provider, model, known)
        self.assertEqual(found.basis, "claude-median")
        return found.usd

    def test_each_share_of_the_table_price(self):
        for family, effort, expected in (  # of 1.04
            ("sol", "low", 0.22),  # not measured: as at medium
            ("sol", "medium", 0.22),
            ("sol", "high", 0.36),
            ("astra", "low", 0.38),
            ("astra", "medium", 0.60),
            # No share: the claude price.
            ("sol", None, 1.04),
            ("sol", "max", 1.04),
            ("astra", "high", 1.04),
            ("recommended-coding", "medium", 1.04),
        ):
            with self.subTest(family=family, effort=effort):
                self.assertEqual(self.usd({"family": family, "effort": effort}, {}), expected)
        self.assertEqual(self.usd({"family": "sol", "effort": "high"}, {}, provider="other"), 1.04)

    def test_the_projects_own_opus_median_is_shared(self):
        high = {"family": "sol", "effort": "high"}
        known = cost_estimate.medians(run_log.runs_of(member(EVENTS)))
        self.assertEqual(self.usd(high, known), 0.21)  # 0.35 x 0.6, correctness's own
        self.assertEqual(self.usd(high, known, "callers"), 0.25)  # 0.35 x 0.7, the stage's
        # A median of any other family is no opus price.
        sonnet = [event("review", at, 9.0, "sonnet") for at in range(3)]
        known = cost_estimate.medians(run_log.runs_of(member(sonnet)))
        self.assertEqual(self.usd(high, known), 0.36)

    def test_only_a_reviewer_is_charged_a_share(self):
        """The shares were measured in review: any other stage keeps the claude price."""
        for stage, expected in (
            ("design_review", 0.35),
            ("fix_check", 0.22),
            ("architect", 1.11),
            ("implementer", 1.83),
            ("review_fixer", 2.42),
            ("cast_judge", 0.10),
            ("approver", 0.10),
        ):
            with self.subTest(stage=stage):
                found = cost_estimate.estimate(stage, None, "codex", {"family": "sol", "effort": "high"}, {})
                self.assertEqual(found.usd, expected)

    def test_a_codex_median_of_its_own_wins(self):
        known = {cost_estimate.Key("review", "correctness", "codex", "sol"): 0.5}
        found = cost_estimate.estimate(
            "review", "correctness", "codex", {"family": "sol", "effort": "high"}, known
        )
        self.assertEqual(tuple(found), (0.5, "median"))


class TestRunLog(unittest.TestCase):
    def test_each_run_names_its_seat(self):
        runs = run_log.runs_of(member(EVENTS))
        self.assertEqual(
            {key: runs[0][key] for key in ("provider", "model", "perspective", "status")},
            {"provider": "claude", "model": "opus", "perspective": None, "status": "ok"},
        )
        self.assertEqual(
            [r["perspective"] for r in runs if r["stage"] == "review"],
            ["correctness", "callers", "correctness", "correctness", "callers", "correctness"],
        )

    def test_every_perspective_of_the_catalog_is_read(self):
        for name in ("security", "data", "performance", "refactoring", "docs"):
            with self.subTest(name=name):
                self.assertEqual(run_log.perspective_of("claude-%s" % name), name)
        self.assertEqual(run_log.perspective_of("my-seat"), "my-seat")


if __name__ == "__main__":
    unittest.main()
