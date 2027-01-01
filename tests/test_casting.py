"""``casting``: the rules that add seats, the price of a cast, and the cuts that fit it to the ceiling (T6).

Pure: each case takes the cast the default configuration resolves to, with
claude and codex installed as the probe says, and no run logs -- so every
price is the built-in table's.
"""

from __future__ import annotations

import copy
import unittest
from typing import Any, ClassVar, Dict, List, Optional, Sequence, Tuple
from unittest import mock

from test_cast import CastCase, FakeProbe

from orchestra import cast as cast_mod
from orchestra import casting, cost_estimate, pipeline
from orchestra import config as config_mod
from orchestra.review_common import PERSPECTIVES as CATALOG

OPUS = {"family": "opus", "version": "latest"}
FABLE = {"family": "fable", "version": "latest"}

#: The three cuts an ordinary cast takes when its ceiling asks for them, with what each saves.
ORDINARY_CUTS = [
    (1, "remove", "design_review", "architecture", 0.40),
    (1, "remove", "review", "tests", 0.67),
    (2, "light", "review", "callers", 1.88),
]

#: Each preset's default cast on claude and codex: every seat's label and price, by stage.
PRESET_CASTS: Dict[str, Dict[str, List[Tuple[str, float]]]] = {
    "fast": {
        "questions": [("claude/opus", 0.83)],
        "design": [("claude/opus", 1.11)],
        "design_review": [
            ("codex/sol medium (correctness)", 0.21),
            ("claude/sonnet (architecture)", 0.40),
        ],
        "implement": [("claude/sonnet", 0.74)],
        "review": [
            ("codex/sol medium (correctness)", 0.22),
            ("codex/sol medium (callers)", 0.66),
            ("codex/sol low (tests)", 0.13),
        ],
        "fix": [("claude/sonnet", 0.42)],
        "fix_check": [("claude/sonnet", 0.26)],
    },
    "standard": {
        "questions": [("claude/opus", 0.83)],
        "design": [("claude/opus", 1.11)],
        "design_review": [
            ("codex/sol high (correctness)", 0.35),
            ("claude/sonnet (architecture)", 0.40),
        ],
        "implement": [("claude/opus", 1.83)],
        "review": [
            ("codex/sol high (correctness)", 0.36),
            ("claude/opus (callers)", 3.14),
            ("claude/sonnet (tests)", 0.67),
        ],
        "fix": [("claude/opus", 2.42)],
        "fix_check": [("claude/sonnet", 0.26)],
    },
    "quality": {
        "questions": [("claude/opus high", 0.83)],
        "design": [("claude/opus high", 1.11)],
        "design_review": [
            ("codex/sol high (correctness)", 0.35),
            ("claude/opus (architecture)", 1.00),
        ],
        "implement": [("claude/opus high", 1.83)],
        "review": [
            ("codex/sol high (correctness)", 0.36),
            ("claude/opus (callers)", 3.14),
            ("claude/opus (tests)", 0.64),
        ],
        "fix": [("claude/opus high", 2.42)],
        "fix_check": [("claude/opus", 0.64)],
    },
}


def plan(files: Sequence[str], units: Sequence[Tuple[str, Sequence[str]]] = ()) -> str:
    lines = ["# Plan", "", "## Investigation", "Read `src/login/session.py`.", "", "## Files to Modify"]
    lines += ["- `%s`" % path for path in files]
    if units:
        lines += ["", "## Units", "```yaml", "units:"]
        for name, owned in units:
            lines += [
                "  - name: %s" % name,
                "    kind: feature",
                "    files: [%s]" % ", ".join(owned),
                "    depends_on: []",
            ]
        lines += ["```", "", "## Implementation Steps"]
        lines += ["### Unit: %s\n1. Do it.\n" % name for name, _ in units]
    return "\n".join(lines) + "\n"


class CastingCase(CastCase):
    def default(
        self,
        architect: Optional[Dict[str, str]] = OPUS,
        level: str = "B",
        preset: str = "standard",
        vendors: Sequence[str] = ("claude", "codex"),
    ) -> Dict[str, Any]:
        """The default configuration's cast, its architect on ``architect`` (None: the preset's own).

        Under ``gates.level: B`` unless ``level`` says otherwise: C adds the approver's run to the price.
        ``vendors`` are the CLIs installed.
        """
        # What the default panels are fitted to.
        self.fake_clis(claude="claude" in vendors, codex="codex" in vendors)
        data: Dict[str, Any] = {"version": 2, "preset": preset, "gates": {"level": level}}
        if architect is not None:
            data["roles"] = {"architect": {"provider": "claude", "model": architect}}
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")
        self.loaded = config_mod.load(self.project, validate_result=False)
        found = self.resolve(self.loaded, FakeProbe(installed=tuple(vendors)))
        self.assertEqual(found.problems, [])
        return found.cast

    def endanger(self, cast: Dict[str, Any]) -> None:
        """What ``pre`` makes of ``cast`` on a request that names a high-risk path, but for the raise."""
        rules = casting.rules_at(casting.PRE, self.loaded.casting_patterns(), text="Change src/auth.py.")
        casting.compose(cast, rules, ())
        cast["judge_points"]["pre"] = {"rules": [dict(entry) for entry in rules.matched]}

    def fit(self, cast: Dict[str, Any], issue_usd: float = 21.0, units: int = 1, ran: Any = ()) -> None:
        limit = casting.limit_of(issue_usd)
        cast["ceiling"] = {"issue_usd": issue_usd, "limit_usd": limit, "source": "default"}
        casting.fit(cast, units, {}, ran)

    def seat(self, cast: Dict[str, Any], stage: str, name: Optional[str] = None) -> Dict[str, Any]:
        found = casting.seat_of(cast, stage, name)
        assert found is not None, "%s %s is not seated" % (stage, name)
        return found

    def family(self, cast: Dict[str, Any], stage: str, name: Optional[str] = None) -> str:
        return str((self.seat(cast, stage, name).get("model") or {}).get("family"))

    def small(self, cast: Dict[str, Any], **post: Any) -> None:
        """Record ``small-plan`` at ``post``, with ``post`` changing the point's other answers."""
        rules = [{"id": casting.SMALL_PLAN, "match": "1 code file(s)"}]
        cast["judge_points"]["post"] = dict({"risk": None, "rules": rules, "risky_units": []}, **post)

    def cuts(self, cast: Dict[str, Any]) -> List[Tuple[Any, ...]]:
        return [
            (cut["step"], cut["action"], cut["stage"], cut["perspective"], cut["saved_usd"])
            for cut in cast["cuts"]
        ]

    def on_opus(self, cast: Dict[str, Any], *seats: Tuple[str, Optional[str]]) -> None:
        for stage, name in seats:
            self.seat(cast, stage, name).update(provider="claude", model=dict(OPUS))


class TestCuts(CastingCase):
    def test_cuts_follow_the_listed_order(self):
        cast = self.default()
        for stage in casting.REVIEWING:
            for name in cast_mod.CASTABLE[stage]:
                self.assertTrue(casting.add_seat(cast, stage, name, "judge:post", False))
        self.small(cast)
        before = casting.price(cast, 1, {})
        self.fit(cast, issue_usd=7.90)
        self.assertEqual(
            [cut[:4] for cut in self.cuts(cast)],
            [
                (1, "remove", "design_review", "performance"),
                (1, "remove", "review", "performance"),
                (1, "remove", "review", "refactoring"),
                (1, "remove", "design_review", "docs"),
                (1, "remove", "review", "docs"),
                (1, "remove", "design_review", "architecture"),
                (1, "remove", "review", "architecture"),
                (1, "remove", "design_review", "data"),
                (1, "remove", "review", "data"),
                (1, "remove", "design_review", "tests"),
                (1, "remove", "review", "tests"),
                (1, "remove", "design_review", "security"),
                (1, "remove", "review", "security"),
                (2, "light", "review", "callers"),
                (2, "light", "implement", None),
                (2, "light", "fix", None),
            ],
        )
        self.assertEqual((cast["status"], cast["est_total"]), ("ok", 5.53))
        self.assertLessEqual(cast["est_total"], cast["ceiling"]["limit_usd"])
        saved = sum(cut["saved_usd"] for cut in cast["cuts"])
        self.assertEqual(cost_estimate.cents(before - saved), cast["est_total"])

    def test_cutting_stops_once_it_fits(self):
        cast = self.default(FABLE)
        cast["ceiling"] = {"issue_usd": 20.0, "limit_usd": 13.68, "source": "default"}
        casting.fit(cast, 1, {})
        self.assertEqual(self.cuts(cast), ORDINARY_CUTS[:1])
        self.assertEqual((cast["status"], cast["est_total"]), ("ok", 13.68))

    def test_mandatory_over_the_limit_is_infeasible(self):
        cast = self.default(FABLE)
        stages = list(cast["stages"])
        self.fit(cast, issue_usd=5.0)
        self.assertEqual((cast["status"], cast["mandatory_est"]), ("infeasible", 11.13))
        self.assertEqual(cast["est_total"], cast["mandatory_est"])
        self.assertEqual([stage for stage in stages if cast["stages"][stage]["perspectives"]], stages)
        for stage, name in (
            ("design_review", "correctness"),
            ("review", "correctness"),
            ("review", "callers"),
        ):
            self.assertTrue(self.seat(cast, stage, name)["required"])
        lines = casting.cost_lines(casting.cost_section(cast))
        self.assertTrue(any(line.startswith("INFEASIBLE") and "$11.13" in line for line in lines), lines)

    def test_one_stage_alone_still_gets_the_whole_casts_verdict(self):
        for case, issue_usd, status, mandatory in (
            ("the other cuts would fit it", 17.0, "ok", None),
            ("nothing would", 5.0, "infeasible", 11.13),
        ):
            with self.subTest(case=case):
                cast = self.default(FABLE)
                limit = casting.limit_of(issue_usd)
                cast["ceiling"] = {"issue_usd": issue_usd, "limit_usd": limit, "source": "default"}
                casting.fit(cast, 1, {}, only="design_review")
                self.assertEqual({cut["stage"] for cut in cast["cuts"]}, {"design_review"})
                self.assertGreater(cast["est_total"], limit)
                self.assertEqual((cast["status"], cast["mandatory_est"]), (status, mandatory))

    def test_the_printed_share_follows_the_limit_share(self):
        cast = self.default()
        self.fit(cast)
        with mock.patch.object(casting, "LIMIT_SHARE", 0.55):
            self.assertIn("(55% of $21.00", casting.cost_lines(casting.cost_section(cast))[0])

    def test_the_cut_lines(self):
        lines = casting.cost_lines(casting.cost_section(self.cut_to_the_light_model()))
        self.assertIn("cut: review tests left out (saves $0.67)", lines)
        self.assertIn("cut: review callers on the light model (saves $1.88)", lines)

    def test_the_review_order_holds_the_catalog_after_the_defaults(self):
        order = cast_mod.CASTABLE["review"]
        self.assertEqual(sorted(order), sorted(set(CATALOG) - {"cross-change"}))
        defaults = pipeline.KIND_STAGES[pipeline.TASK].perspectives["review"]
        self.assertEqual(order[: len(defaults)], defaults)

    def test_the_ordinary_default_cast(self):
        cast = self.default(FABLE)
        # The casting judge is priced at both points, $0.10 each.
        self.assertEqual(casting.price(cast, 1, {}), 14.08)
        judge = cast_mod.judge_seat(cast)
        self.assertEqual((judge["est_cost"], judge["model"]["family"]), (0.10, "sonnet"))
        without = copy.deepcopy(cast)
        without["bench"]["judge"] = {}
        self.assertEqual(casting.price(without, 1, {}), 13.88)
        self.fit(cast, issue_usd=17.0)
        self.assertEqual(cast["ceiling"]["limit_usd"], 11.9)
        self.assertEqual(self.cuts(cast), ORDINARY_CUTS)
        self.assertEqual((cast["status"], cast["est_total"], cast["mandatory_est"]), ("ok", 11.13, None))
        self.assertEqual(self.family(cast, "review", "callers"), "sonnet")
        cast = self.default()
        self.fit(cast)
        self.assertEqual((cast["cuts"], cast["est_total"], cast["status"]), ([], 11.57, "ok"))

    def test_the_default_cast_of_each_preset(self):
        """At the default level, which prices the approver, and held to the default limit."""
        for preset, expected in PRESET_CASTS.items():
            with self.subTest(preset=preset):
                cast = self.default(None, level="C", preset=preset)
                casting.price(cast, 1, {})
                shown = {
                    stage: [(cast_mod.seat_label(seat), seat["est_cost"]) for seat in found["perspectives"]]
                    for stage, found in cast["stages"].items()
                }
                self.assertEqual(shown, expected)
        for preset, total in (
            ("fast", 5.28),
            ("standard", 11.67),
            ("quality", 12.62),
        ):
            with self.subTest(preset=preset, total=total):
                cast = self.default(None, level="C", preset=preset)
                self.assertEqual(casting.price(cast, 1, {}), total)
                casting.set_ceiling(cast, *self.loaded.issue_budget())
                self.assertEqual(cast["ceiling"], {"issue_usd": 21.0, "limit_usd": 14.7, "source": "default"})
                casting.fit(cast, 1, {})
                self.assertEqual((cast["status"], cast["cuts"], cast["est_total"]), ("ok", [], total))

    def test_each_unit_adds_an_implement_run(self):
        for units, priced, est_total, mandatory, cuts in (
            (1, 11.57, 11.57, None, 0),
            (3, 15.23, 14.16, None, 2),
            (4, 17.06, 14.11, None, 3),
            (5, 18.89, 15.94, 15.94, 3),
        ):
            with self.subTest(units=units):
                cast = self.default()
                self.assertEqual(casting.price(cast, units, {}), priced)
                self.fit(cast, units=units)
                self.assertEqual((cast["est_total"], cast["mandatory_est"]), (est_total, mandatory))
                self.assertEqual(self.cuts(cast), ORDINARY_CUTS[:cuts])

    def test_the_approver_is_priced_at_the_level_that_has_one(self):
        self.assertEqual(casting.price(self.default(), 1, {}), 11.57)
        cast = self.default(level="C")
        self.assertEqual(casting.price(cast, 1, {}), 11.67)
        self.assertEqual(cast_mod.approver_seat(cast)["est_cost"], cost_estimate.OTHER_RUN_USD)

    def test_protected_seats_are_never_downgraded(self):
        reviewers = (("design_review", "correctness"), ("review", "correctness"), ("fix_check", None))
        for case, post, writers in (
            ("small", {}, "sonnet"),
            ("not small", {"rules": []}, "opus"),
            ("judged high", {"risk": "high"}, "opus"),
            ("a risky part", {"risky_units": ["a"]}, "opus"),
        ):
            with self.subTest(case=case):
                cast = self.default()
                self.on_opus(cast, *reviewers)
                self.small(cast, **post)
                self.fit(cast, issue_usd=0.01)
                for stage, name in (("design", None), ("review", "correctness"), ("fix_check", None)):
                    self.assertEqual(self.family(cast, stage, name), "opus", stage)
                self.assertEqual(self.family(cast, "review", "callers"), "sonnet")
                # Judged high, the change is dangerous: the design's correctness seat stays too.
                design = "opus" if case == "judged high" else "sonnet"
                self.assertEqual(self.family(cast, "design_review", "correctness"), design)
                for stage in casting.LIGHT_WRITERS:
                    self.assertEqual(self.family(cast, stage), writers, stage)

    def test_a_required_security_seat_takes_the_light_model_last(self):
        """Once no point records the match any more; while one does, it is not lightened."""
        security = [("design_review", "security"), ("review", "security")]
        for case, pre, light in (("the match is recorded", True, []), ("it is gone", False, security)):
            with self.subTest(case=case):
                cast = self.default()
                self.endanger(cast)
                if not pre:
                    cast["judge_points"]["pre"] = {"rules": []}
                self.on_opus(cast, *security)
                self.fit(cast, issue_usd=0.01)
                self.assertEqual(
                    [cut[2:4] for cut in self.cuts(cast) if cut[0] == 2], [("review", "callers"), *light]
                )
                self.assertTrue(self.seat(cast, "review", "security")["required"])

    def test_a_host_added_seat_outlives_every_cut(self):
        cast = self.default()
        self.assertTrue(casting.add_seat(cast, "review", "data", casting.HOST, False))
        self.on_opus(cast, ("review", "data"))
        cast["over_ceiling"] = {"stage": "review"}
        self.fit(cast, issue_usd=0.01)
        self.assertEqual(cast["status"], "infeasible")
        casting.cut(cast, 0.0, 1, {}, (), only="review")
        self.assertEqual(self.seat(cast, "review", "data")["source"], casting.HOST)
        self.assertEqual(self.family(cast, "review", "data"), "opus")
        self.assertNotIn("data", [cut["perspective"] for cut in cast["cuts"]])

    def test_the_last_seat_of_a_stage_is_not_cut(self):
        """The host may have removed the required ones: the stage must still have someone to run."""
        cast = self.default()
        seats = cast["stages"]["design_review"]["perspectives"]
        seats[:] = [seat for seat in seats if seat["name"] == "architecture"]
        self.fit(cast, issue_usd=0.01)
        self.assertEqual([seat["name"] for seat in seats], ["architecture"])

    def test_a_seat_with_no_lighter_model_is_not_cut(self):
        for case, seat in (
            ("codex names no light model", {"provider": "codex", "model": {"family": "recommended-coding"}}),
            ("already on it", {"provider": "claude", "model": {"family": "sonnet"}}),
            ("already below it", {"provider": "claude", "model": {"family": "haiku"}}),
        ):
            with self.subTest(case=case):
                cast = self.default()
                self.seat(cast, "review", "callers").update(seat)
                self.assertEqual(self.seat(cast, "design_review", "correctness")["provider"], "codex")
                self.fit(cast, issue_usd=0.01)
                self.assertEqual([cut for cut in self.cuts(cast) if cut[0] == 2], [])
                self.assertTrue(all(cut["saved_usd"] > 0 for cut in cast["cuts"]))
                self.assertEqual(self.seat(cast, "review", "callers")["model"], seat["model"])

    def test_a_haiku_writer_is_not_moved_up_on_a_small_plan(self):
        haiku = {"family": "haiku"}
        cast = self.default()
        for stage in casting.LIGHT_WRITERS:
            self.seat(cast, stage).update(provider="claude", model=dict(haiku))
        self.small(cast)
        self.fit(cast, issue_usd=0.01)
        for stage in casting.LIGHT_WRITERS:
            self.assertEqual(self.seat(cast, stage)["model"], haiku, stage)
            self.assertNotIn(stage, [cut["stage"] for cut in cast["cuts"]])

    def test_every_optional_perspective_has_a_place_in_the_cuts(self):
        castable = {name for names in cast_mod.CASTABLE.values() for name in names}
        self.assertEqual(castable - set(cast_mod.REQUIRED_PERSPECTIVES) - set(casting.OPTIONAL_CUTS), set())

    def cut_to_the_light_model(self) -> Dict[str, Any]:
        """The light cut of ``review`` callers, not yet required."""
        cast = self.default()
        self.on_opus(cast, ("review", "callers"))
        self.seat(cast, "review", "callers")["required"] = False
        self.fit(cast, issue_usd=0.01)
        self.assertEqual(self.family(cast, "review", "callers"), "sonnet")
        return cast

    def test_the_hosts_model_keeps_the_seats_effort_and_the_light_cut_drops_it(self):
        chosen = {
            "action": casting.MODEL,
            "stage": "review",
            "perspective": "callers",
            "provider": "claude",
            "family": "fable",
        }
        for effort in ({}, {"effort": "high"}):
            with self.subTest(**effort):
                cast = self.default()
                self.seat(cast, "review", "callers").update(provider="claude", model=dict(OPUS, **effort))
                light = copy.deepcopy(cast)
                self.fit(light, issue_usd=0.01)
                self.assertEqual(self.seat(light, "review", "callers")["model"], {"family": "sonnet"})
                cast["host"] = [chosen]
                casting.apply_host(cast, ())
                self.assertEqual(self.seat(cast, "review", "callers")["model"], dict(effort, family="fable"))

    def test_restore_undoes_the_light_cut(self):
        cast = self.cut_to_the_light_model()
        # Made of the seat after the cut: it stays.
        self.assertTrue(casting.add_seat(cast, "review", "callers", "rule:later", True))
        casting.restore(cast, ())
        seat = self.seat(cast, "review", "callers")
        self.assertEqual((seat["model"], seat["required"]), (OPUS, True))
        self.assertEqual(cast["cuts"], [])

    def test_restore_keeps_the_cuts_of_a_stage_that_ran(self):
        cast = self.cut_to_the_light_model()
        casting.restore(cast, ("review",))
        self.assertEqual(self.family(cast, "review", "callers"), "sonnet")
        self.assertEqual({cut["stage"] for cut in cast["cuts"]}, {"review"})


class TestDanger(CastingCase):
    """What a dangerous change does to the seats that judge it."""

    def on(self, cast: Dict[str, Any], stage: str, name: str, provider: str, **model: Any) -> Dict[str, Any]:
        seat = self.seat(cast, stage, name)
        seat.update(provider=provider, model=model)
        return seat

    def models(self, cast: Dict[str, Any]) -> Dict[Tuple[str, Any], Any]:
        """Each seat's provider and model, by stage and name."""
        return {
            (stage, seat["name"]): (seat["provider"], seat["model"])
            for stage, found in cast["stages"].items()
            for seat in found["perspectives"]
        }

    def test_danger_causes(self):
        match = [{"id": casting.HIGH_RISK, "match": "src/auth.py"}]
        other = [{"id": casting.SECURITY, "match": "src/config.py"}]
        path, judge = "high-risk-path (%s): src/auth.py", "judge (%s): risk high"
        cases: List[Tuple[str, str, Dict[str, Any], Optional[str], Optional[str]]] = [
            ("nothing asked yet", "pre", {}, None, None),
            ("a path of the request", "pre", {"rules": match}, path % "pre", path % "pre"),
            ("a path of the plan", "post", {"rules": match}, path % "post", path % "post"),
            ("the judge on the request", "pre", {"risk": "high"}, judge % "pre", judge % "pre"),
            ("the judge on the plan", "post", {"risk": "high"}, judge % "post", judge % "post"),
            ("a path of the diff", "diff", {"rules": match}, None, path % "diff"),
            ("another rule", "post", {"rules": other}, None, None),
            ("judged medium", "post", {"risk": "medium"}, None, None),
            ("a failed judge", "post", {"status": "failed", "risk": None, "error": "x"}, None, None),
        ]
        for case, point, entry, design, review in cases:
            with self.subTest(case=case):
                cast = self.default()
                cast["judge_points"][point] = entry
                self.assertEqual(casting.danger(cast, "design_review"), design)
                self.assertEqual(casting.danger(cast, "review"), review)

    def test_raise_only_claude_sonnet_and_haiku(self):
        opus, pinned = {"family": "opus"}, {"version": "pinned", "id": "claude-sonnet-4-6", "effort": "high"}
        unnamed, sol = {"family": "recommended-coding"}, {"family": "sol", "effort": "high"}
        cases: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = [
            ("claude", {"family": "sonnet", "version": "latest"}, opus),
            ("claude", {"family": "haiku", "effort": "low"}, dict(opus, effort="low")),
            ("claude", pinned, dict(opus, effort="high")),
            ("claude", OPUS, OPUS),
            ("claude", dict(FABLE, effort="high"), dict(FABLE, effort="high")),
            ("claude", unnamed, unnamed),
            ("codex", sol, sol),
        ]
        for provider, model, expected in cases:
            with self.subTest(provider=provider, model=model):
                cast = self.default()
                self.endanger(cast)
                for stage, name in casting.RAISED_SEATS:
                    self.on(cast, stage, name, provider, **model)
                before = self.models(cast)
                casting.raise_seats(cast)
                after = self.models(cast)
                for key in casting.RAISED_SEATS:
                    self.assertEqual(after.pop(key), (provider, expected), key)
                    del before[key]
                self.assertEqual(after, before, "a seat not listed keeps its model")

    def test_codex_only_raises_nothing(self):
        for preset in ("fast", "standard", "quality"):
            with self.subTest(preset=preset):
                cast = self.default(None, level="C", preset=preset, vendors=("codex",))
                self.endanger(cast)
                raised = copy.deepcopy(cast)
                casting.raise_seats(raised)
                self.assertEqual(raised, cast)
                self.assertEqual(casting.price(raised, 1, {}), casting.price(cast, 1, {}))

    def test_the_hosts_model_wins_over_the_raise(self):
        cast = self.default()
        self.endanger(cast)
        seat = self.on(cast, "design_review", "architecture", "claude", family="opus", effort="high")
        seat["fallback"] = [{"provider": "claude", "model": {"family": "haiku"}, "from": "x"}]
        chosen = {"action": casting.MODEL, "stage": "design_review", "perspective": "architecture"}
        cast["host"] = [dict(chosen, provider="claude", family="sonnet")]
        casting.apply_host(cast, ())
        casting.raise_seats(cast)
        self.assertEqual(seat["model"], {"family": "sonnet", "effort": "high"})
        self.assertNotIn("raised", seat)
        self.assertEqual(seat["fallback"][0]["model"], {"family": "opus"}, "the choice is for its provider")

    def test_a_seat_the_host_only_added_is_raised(self):
        cast = self.default()
        cast["judge_points"]["post"] = {"risk": "high"}
        self.assertTrue(casting.add_seat(cast, "design_review", "security", casting.HOST, False))
        self.on(cast, "design_review", "security", "claude", family="sonnet")
        casting.raise_seats(cast)
        self.assertEqual(self.family(cast, "design_review", "security"), "opus")

    def test_claude_fallbacks_are_raised_and_undone(self):
        entries = [
            {"provider": "claude", "model": {"family": "sonnet", "version": "latest", "effort": "low"}},
            {"provider": "claude", "model": None},
            {"provider": "codex", "model": {"family": "sol"}},
        ]
        cast = self.default()
        self.endanger(cast)
        for stage, name in casting.RAISED_SEATS:
            self.seat(cast, stage, name)["fallback"] = copy.deepcopy(entries)
        self.on(cast, "design_review", "correctness", "codex", family="sol", effort="high")
        self.on(cast, "design_review", "architecture", "claude", family="opus")
        self.on(cast, "design_review", "security", "claude", family="opus")
        self.on(cast, "review", "security", "claude", family="opus")
        before, priced = copy.deepcopy(cast["stages"]), casting.price(copy.deepcopy(cast), 1, {})
        casting.raise_seats(cast)
        for stage, name in casting.RAISED_SEATS:
            first, unnamed, codex = self.seat(cast, stage, name)["fallback"]
            self.assertEqual(first["model"], {"family": "opus", "effort": "low"}, (stage, name))
            self.assertEqual([unnamed, codex], entries[1:])
        self.assertEqual(casting.price(copy.deepcopy(cast), 1, {}), priced)
        casting.undo_raises(cast)
        self.assertEqual(cast["stages"], before)

    def test_required_seats_are_not_lightened_on_danger(self):
        required = [seat for seat in casting.RAISED_SEATS if seat[1] != "architecture"]
        for only in (None, "design_review", "review"):
            with self.subTest(only=only):
                cast = self.default(vendors=("claude",))
                self.endanger(cast)
                casting.raise_seats(cast)
                cast["ceiling"] = {"issue_usd": 0.01, "limit_usd": 0.01, "source": "default"}
                casting.fit(cast, 1, {}, only=only)
                for stage, name in required:
                    self.assertEqual(self.family(cast, stage, name), "opus", (stage, name))
                self.assertEqual(cast["status"], "infeasible")

    def test_a_required_fable_seat_is_not_lightened_on_danger(self):
        for dangerous, family in ((True, "fable"), (False, "sonnet")):
            with self.subTest(dangerous=dangerous):
                cast = self.default()
                if dangerous:
                    self.endanger(cast)
                self.on(cast, "design_review", "correctness", "claude", **FABLE)
                casting.raise_seats(cast)
                self.fit(cast, issue_usd=0.01)
                self.assertEqual(self.family(cast, "design_review", "correctness"), family)

    def test_an_optional_raised_seat_can_still_be_cut(self):
        cast = self.default()
        cast["judge_points"]["post"] = {"risk": "high"}
        self.assertTrue(casting.add_seat(cast, "review", "security", "judge:post", False))
        self.on(cast, "review", "security", "claude", family="sonnet")
        casting.raise_seats(cast)
        self.assertEqual(self.family(cast, "review", "security"), "opus")
        self.fit(cast, issue_usd=0.01)
        self.assertIsNone(casting.seat_of(cast, "review", "security"))
        # Undone, then raised no more: the seat comes back as it was configured.
        cast["judge_points"]["post"] = {"risk": "low"}
        casting.restore(cast, ())
        casting.undo_raises(cast)
        self.assertEqual(self.seat(cast, "review", "security")["model"], {"family": "sonnet"})

    def test_an_optional_raised_seat_on_the_light_model_is_undone(self):
        """The last seat of its stage is not removed, but lightened: the raise is still taken back."""
        cast = self.default()
        cast["judge_points"]["post"] = {"risk": "high"}
        self.assertTrue(casting.add_seat(cast, "design_review", "security", "judge:post", False))
        seat = self.on(cast, "design_review", "security", "claude", family="haiku", effort="low")
        cast["stages"]["design_review"]["perspectives"] = [seat]
        casting.raise_seats(cast)
        self.fit(cast, issue_usd=0.01)
        self.assertEqual(seat["model"], {"family": "sonnet"})
        self.assertNotIn("raised", seat, "it is not on opus")
        casting.restore(cast, ())
        self.assertEqual(seat["model"], {"family": "opus", "effort": "low"})
        casting.undo_raises(cast)
        self.assertEqual(seat["model"], {"family": "haiku", "effort": "low"})
        self.assertNotIn("raised", seat)

    def test_dangerous_estimates(self):
        both, claude = ("claude", "codex"), ("claude",)
        for vendors, preset, units, est_total, status in (
            (both, "fast", 1, 7.52, "ok"),
            (both, "standard", 1, 13.91, "ok"),
            (both, "standard", 3, 14.02, "ok"),
            (both, "quality", 1, 14.26, "ok"),
            (claude, "fast", 1, 12.12, "ok"),
            (claude, "standard", 1, 13.36, "ok"),
            (claude, "standard", 3, 15.35, "infeasible"),
            (claude, "quality", 1, 14.59, "ok"),
            (claude, "quality", 3, 15.73, "infeasible"),
        ):
            with self.subTest(vendors=vendors, preset=preset, units=units):
                cast = self.default(None, level="C", preset=preset, vendors=vendors)
                self.endanger(cast)
                casting.raise_seats(cast)
                self.fit(cast, units=units)
                self.assertEqual((cast["est_total"], cast["status"]), (est_total, status))

    def test_raised_seats_are_shown(self):
        cast = self.default()
        self.assertEqual((casting.cost_section(self.priced(cast)) or {})["raised"], [])
        self.endanger(cast)
        self.on(cast, "design_review", "correctness", "codex", family="sol")
        self.on(cast, "design_review", "architecture", "claude", family="sonnet")
        for stage, name in casting.RAISED_SEATS:
            self.seat(cast, stage, name)["fallback"] = []
        for stage in casting.REVIEWING:
            self.on(cast, stage, "security", "claude", family="opus")
        fallback = {"provider": "claude", "model": {"family": "sonnet"}}
        self.seat(cast, "design_review", "correctness")["fallback"] = [fallback]
        casting.raise_seats(cast)
        section = casting.cost_section(self.priced(cast)) or {}
        why = "high-risk-path (pre): src/auth.py"
        found = {"stage": "design_review", "from": {"family": "sonnet"}, "why": why}
        self.assertEqual(
            section["raised"],
            [
                dict(found, perspective="correctness", fallback=True),
                dict(found, perspective="architecture", fallback=False),
            ],
        )
        lines = casting.cost_lines(section)
        self.assertIn("raised: the Claude fallback of design_review correctness to opus, " + why, lines)
        self.assertIn("raised: design_review architecture to opus, " + why, lines)

    def priced(self, cast: Dict[str, Any]) -> Dict[str, Any]:
        self.fit(cast, issue_usd=1000.0)
        return cast


class TestRules(CastingCase):
    HIGH: ClassVar[List[Tuple[str, str, str, bool]]] = [
        ("design_review", "security", casting.HIGH_RISK, True),
        ("review", "security", casting.HIGH_RISK, True),
    ]
    BROAD = ("review", "security", casting.SECURITY, False)
    STRUCTURE = ("review", "architecture", casting.ARCHITECTURE, False)

    def setUp(self) -> None:
        super().setUp()
        self.cast = self.default()
        self.patterns = self.loaded.casting_patterns()

    def at(self, point: str, text: str = "", paths: Sequence[str] = ()) -> Tuple[List[Any], List[str]]:
        found = casting.rules_at(point, self.patterns, text=text, paths=paths)
        return [tuple(add) for add in found.adds], [str(entry["id"]) for entry in found.matched]

    def test_rule_table(self):
        six = ["src/m%d.py" % number for number in range(6)]
        units = [("a", ["src/m.py"]), ("b", ["src/auth.py"])]
        cases: List[Tuple[str, Any, List[Any], List[str]]] = [
            ("a risky path asked for", (casting.PRE, "Change src/auth.py."), self.HIGH, ["high-risk-path"]),
            ("a broad path asked for", (casting.PRE, "Change src/config.py."), [], []),
            (
                "a risky plan",
                (casting.POST, plan(["src/auth.py"])),
                [*self.HIGH, self.BROAD],
                ["high-risk-path", "security-path"],
            ),
            (
                "a broad path, and the pattern test of architecture",
                (casting.POST, plan(["src/config.py"])),
                [self.BROAD, self.STRUCTURE],
                ["security-path", "architecture-path", "small-plan"],
            ),
            (
                "two directories",
                (casting.POST, plan(["src/m.py", "lib/n.py"])),
                [self.STRUCTURE],
                ["architecture-path", "small-plan"],
            ),
            ("six files", (casting.POST, plan(six)), [self.STRUCTURE], ["architecture-path"]),
            ("five files", (casting.POST, plan(six[:5])), [], ["small-plan"]),
            (
                "a risky unit",
                (casting.POST, plan(["src/m.py", "src/auth.py"], units)),
                [*self.HIGH, self.BROAD],
                ["high-risk-path", "security-path"],
            ),
            (
                "a risky path only a unit names",
                (casting.POST, plan(["src/m.py"], units)),
                self.HIGH,
                ["high-risk-path"],
            ),
            (
                "a broad path only a unit names",
                (casting.POST, plan(["src/m.py"], [("a", ["src/m.py"]), ("b", ["src/config.py"])])),
                [],
                ["small-plan"],
            ),
            (
                "a risky diff",
                (casting.DIFF, "", ["src/m.py", "src/auth.py"]),
                self.HIGH[1:],
                ["high-risk-path"],
            ),
            ("a broad diff", (casting.DIFF, "", ["src/config.py"]), [], []),
            (
                "a risky root file with no extension",
                (casting.POST, plan(["src/m.py", "Dockerfile"])),
                [*self.HIGH, self.BROAD],
                ["high-risk-path", "security-path"],
            ),
        ]
        for case, given, adds, matched in cases:
            with self.subTest(case=case):
                self.assertEqual(self.at(*given), (adds, matched))

    def test_a_file_tree_fenced_in_a_subsection_is_read(self):
        text = plan(["src/m.py"]) + "\n### New files\n\n```\nsrc/auth.py\n```\n"
        self.assertIn("src/auth.py", casting.plan_paths(text))
        adds, matched = self.at(casting.POST, text)
        self.assertEqual(adds[:2], self.HIGH)
        self.assertNotIn("small-plan", matched)
        # Fenced outside the section, it is still not one the plan changes.
        self.assertEqual(casting.plan_paths("## Notes\n\n```\nsrc/auth.py\n```\n" + plan([])), [])

    def test_a_required_rule_promotes_and_restores(self):
        rules = casting.rules_at(casting.DIFF, self.patterns, paths=["src/auth.py"])
        optional = casting.Rules((casting.Add(*self.BROAD),), ())
        for case, source, is_cut in (
            ("judge-added", "judge:post", False),
            ("broad-rule-added", "rule:security-path", False),
            ("cut", "rule:security-path", True),
        ):
            with self.subTest(case=case):
                cast = copy.deepcopy(self.cast)
                self.assertTrue(casting.add_seat(cast, "review", "security", source, False))
                if is_cut:
                    casting.price(cast, 1, {})
                    casting.cut(cast, 0.0, 1, {}, ())
                    self.assertIsNone(casting.seat_of(cast, "review", "security"))
                    # An optional rule leaves it cut.
                    self.assertEqual(casting.compose(cast, optional, ()), [])
                    self.assertIsNone(casting.seat_of(cast, "review", "security"))
                self.assertEqual(casting.compose(cast, rules, ()), ["review:security"] if is_cut else [])
                seat = self.seat(cast, "review", "security")
                self.assertEqual((seat["required"], seat["source"]), (True, source))
                names = [s["name"] for s in cast["stages"]["review"]["perspectives"]]
                self.assertEqual(names.count("security"), 1)
                self.assertNotIn("security", [cut["perspective"] for cut in cast["cuts"]])
                self.fit(cast, issue_usd=0.01)
                self.assertTrue(self.seat(cast, "review", "security")["required"])

    def test_a_seat_parked_on_the_bench_records_no_source_of_its_own(self):
        cast = copy.deepcopy(self.cast)
        for source in ("judge:pre", "judge:post"):
            self.assertTrue(casting.add_seat(cast, "review", "docs", source, False))
        self.assertEqual(self.seat(cast, "review", "docs")["sources"], ["judge:pre", "judge:post"])
        del cast["bench"]["review"]["docs"]
        cast["host"] = [{"action": "remove", "stage": "review", "perspective": "docs", "forced": False}]
        casting.apply_host(cast, ())
        parked = cast["bench"]["review"]["docs"]
        self.assertEqual(parked["source"], "default")
        self.assertNotIn("sources", parked)

    def test_a_forced_removal_stands(self):
        """The seam for the host's own changes: no rule seats again what the host removed with force."""
        cast = copy.deepcopy(self.cast)
        cast["host"] = [{"action": "remove", "stage": "review", "perspective": "security", "forced": True}]
        rules = casting.rules_at(casting.DIFF, self.patterns, paths=["src/auth.py"])
        self.assertEqual(casting.compose(cast, rules, ()), [])
        self.assertIsNone(casting.seat_of(cast, "review", "security"))

    def test_prose_does_not_match_a_path_rule(self):
        prose = "The author wants a session login, and a new policy."
        self.assertEqual(self.at(casting.PRE, prose), ([], []))
        self.assertEqual(self.at(casting.PRE, "Change src/author.py.")[0], self.HIGH)
        # A path the plan only read is not one it changes: ``plan`` names one under Investigation.
        self.assertEqual(self.at(casting.POST, plan(["src/m.py"])), ([], ["small-plan"]))

    def test_a_doubtful_plan_is_not_small(self):
        for first in ("src/*.py", "src/"):
            with self.subTest(first=first):
                self.assertNotIn("small-plan", self.at(casting.POST, plan([first]))[1])
                adds, matched = self.at(casting.POST, plan([first, "src/auth.py"]))
                self.assertEqual(adds[:2], self.HIGH)
                self.assertIn("high-risk-path", matched)
                self.assertNotIn("small-plan", matched)


if __name__ == "__main__":
    unittest.main()
