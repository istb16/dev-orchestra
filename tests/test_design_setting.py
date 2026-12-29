"""``review.design.enabled: false``: what it skips, what brings the review back, and who approves (#470)."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import unittest
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest import mock

from helpers import TEST_WORKFLOW
from test_cast_points import APPROVE, CLEAN, BuildPointsCase, plan_of
from test_casting import CastingCase
from test_commands import QUESTION
from test_design_review import DESIGN_FINDING
from test_stages_review import NOTE

from orchestra import approval as approval_mod
from orchestra import cast as cast_mod
from orchestra import cast_points, casting, drive, presets, stage_gate, stages_design
from orchestra import config as config_mod
from orchestra import workspace as ws

#: The machines the casts are recorded for: which CLIs are installed.
MACHINES: Dict[str, Tuple[str, ...]] = {
    "both": ("claude", "codex"),
    "claude only": ("claude",),
    "codex only": ("codex",),
}

Seats = Dict[str, List[Tuple[str, float]]]

#: Every preset's cast and its estimate on each machine, recorded before ``fast``'s ``false`` had an effect.
RECORDED: Dict[str, Dict[str, Tuple[Seats, float]]] = {
    "quality": {
        "both": (
            {
                "questions": [("claude/opus high", 0.83)],
                "design": [("claude/opus high", 1.11)],
                "design_review": [
                    ("codex/sol high (correctness)", 0.35),
                    ("claude/opus (architecture)", 1.0),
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
            12.62,
        ),
        "claude only": (
            {
                "questions": [("claude/opus high", 0.83)],
                "design": [("claude/opus high", 1.11)],
                "design_review": [
                    ("claude/sonnet (correctness)", 0.4),
                    ("claude/opus (architecture)", 1.0),
                ],
                "implement": [("claude/opus high", 1.83)],
                "review": [
                    ("claude/opus (correctness)", 1.04),
                    ("claude/opus (callers)", 3.14),
                    ("claude/opus (tests)", 0.64),
                ],
                "fix": [("claude/opus high", 2.42)],
                "fix_check": [("claude/opus", 0.64)],
            },
            13.35,
        ),
        "codex only": (
            {
                "questions": [("codex/sol high", 0.83)],
                "design": [("codex/sol high", 1.11)],
                "design_review": [
                    ("codex/sol high (correctness)", 0.35),
                    ("codex/sol high (architecture)", 0.35),
                ],
                "implement": [("codex/sol high", 1.83)],
                "review": [
                    ("codex/sol high (correctness)", 0.36),
                    ("codex/sol high (callers)", 1.1),
                    ("codex/sol medium (tests)", 0.13),
                ],
                "fix": [("codex/sol high", 2.42)],
                "fix_check": [("codex/sol medium", 0.13)],
            },
            8.91,
        ),
    },
    "standard": {
        "both": (
            {
                "questions": [("claude/opus", 0.83)],
                "design": [("claude/opus", 1.11)],
                "design_review": [
                    ("codex/sol high (correctness)", 0.35),
                    ("claude/sonnet (architecture)", 0.4),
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
            11.67,
        ),
        "claude only": (
            {
                "questions": [("claude/opus", 0.83)],
                "design": [("claude/opus", 1.11)],
                "design_review": [
                    ("claude/sonnet (correctness)", 0.4),
                    ("claude/sonnet (architecture)", 0.4),
                ],
                "implement": [("claude/opus", 1.83)],
                "review": [
                    ("claude/opus (correctness)", 1.04),
                    ("claude/sonnet (callers)", 1.26),
                    ("claude/sonnet (tests)", 0.67),
                ],
                "fix": [("claude/opus", 2.42)],
                "fix_check": [("claude/sonnet", 0.26)],
            },
            10.52,
        ),
        "codex only": (
            {
                "questions": [("codex/sol high", 0.83)],
                "design": [("codex/sol high", 1.11)],
                "design_review": [
                    ("codex/sol high (correctness)", 0.35),
                    ("codex/sol high (architecture)", 0.35),
                ],
                "implement": [("codex/sol high", 1.83)],
                "review": [
                    ("codex/sol high (correctness)", 0.36),
                    ("codex/sol high (callers)", 1.1),
                    ("codex/sol high (tests)", 0.22),
                ],
                "fix": [("codex/sol high", 2.42)],
                "fix_check": [("codex/sol medium", 0.13)],
            },
            9.0,
        ),
    },
    "fast": {
        "both": (
            {
                "questions": [("claude/opus", 0.83)],
                "design": [("claude/opus", 1.11)],
                "design_review": [
                    ("codex/sol medium (correctness)", 0.21),
                    ("claude/sonnet (architecture)", 0.4),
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
            5.28,
        ),
        "claude only": (
            {
                "questions": [("claude/opus", 0.83)],
                "design": [("claude/opus", 1.11)],
                "design_review": [
                    ("claude/sonnet (correctness)", 0.4),
                    ("claude/sonnet (architecture)", 0.4),
                ],
                "implement": [("claude/sonnet", 0.74)],
                "review": [
                    ("claude/opus (correctness)", 1.04),
                    ("claude/opus (callers)", 3.14),
                    ("claude/opus (tests)", 0.64),
                ],
                "fix": [("claude/sonnet", 0.42)],
                "fix_check": [("claude/sonnet", 0.26)],
            },
            9.28,
        ),
        "codex only": (
            {
                "questions": [("codex/sol medium", 0.83)],
                "design": [("codex/sol medium", 1.11)],
                "design_review": [
                    ("codex/sol medium (correctness)", 0.21),
                    ("codex/sol medium (architecture)", 0.21),
                ],
                "implement": [("codex/sol medium", 1.83)],
                "review": [
                    ("codex/sol medium (correctness)", 0.22),
                    ("codex/sol medium (callers)", 0.66),
                    ("codex/sol low (tests)", 0.13),
                ],
                "fix": [("codex/sol medium", 2.42)],
                "fix_check": [("codex/sol low", 0.13)],
            },
            8.05,
        ),
    },
}


class TestTheEstimate(CastingCase):
    def shown(self, preset: str, machine: str) -> Tuple[Seats, float]:
        """Every seat's label and price by stage, as ``start`` proposes them, and the estimate."""
        cast = self.default(None, level="C", preset=preset, vendors=MACHINES[machine])
        casting.set_ceiling(cast, *self.loaded.issue_budget())
        casting.fit(cast, 1, {})
        self.assertEqual((cast["status"], cast["cuts"]), ("ok", []))
        return self.seats_of(cast), cast["est_total"]

    def seats_of(self, cast: Dict[str, Any]) -> Seats:
        return {
            stage: [(cast_mod.seat_label(seat), seat["est_cost"]) for seat in found["perspectives"]]
            for stage, found in cast["stages"].items()
        }

    def test_recorded_casts(self):
        found = {
            preset: {machine: self.shown(preset, machine) for machine in MACHINES}
            for preset in presets.PRESETS
        }
        self.assertEqual(found, RECORDED)

    def proposed(self, preset: str, machine: str) -> Dict[str, Any]:
        """The cast as ``start`` writes it, its skip recorded."""
        cast = self.default(None, level="C", preset=preset, vendors=MACHINES[machine])
        skip = self.loaded.design_skip()
        if skip is not None:
            cast[casting.DESIGN_SKIP] = skip
        self.fit(cast)
        self.assertEqual((cast["status"], cast["cuts"]), ("ok", []))
        return cast

    def test_fast_estimates_without_the_design_review(self):
        for machine, expected in (("both", 4.67), ("claude only", 8.48), ("codex only", 7.63)):
            with self.subTest(machine=machine):
                self.assertEqual(self.proposed("fast", machine)["est_total"], expected)

    def test_only_fasts_design_review_changes(self):
        for preset, machines in RECORDED.items():
            for machine, (seats, est_total) in machines.items():
                with self.subTest(preset=preset, machine=machine):
                    cast = self.proposed(preset, machine)
                    self.assertEqual(self.seats_of(cast), seats, "the seats stay in the cast")
                    left_out = sum(price for _, price in seats["design_review"]) if preset == "fast" else 0.0
                    self.assertAlmostEqual(cast["est_total"], est_total - left_out, places=2)
                    self.assertEqual(casting.DESIGN_SKIP in cast, preset == "fast")

    def test_danger_brings_the_stage_back(self):
        """The dangerous ``fast`` figures of ``test_casting.test_dangerous_estimates`` hold with the skip."""
        for machine, expected in (("both", 7.52), ("claude only", 12.12)):
            with self.subTest(machine=machine):
                cast = self.proposed("fast", machine)
                self.endanger(cast)
                casting.raise_seats(cast)
                self.fit(cast)
                self.assertEqual(cast["est_total"], expected)
                self.assertIsNone(casting.skip_of(cast))
        with self.subTest("cut afresh"):
            cast = self.proposed("fast", "both")
            self.fit(cast, issue_usd=0.1)
            cut = [entry["stage"] for entry in cast["cuts"]]
            self.assertNotIn("design_review", cut, "a stage that is left out saves nothing")
            casting.restore(cast, ())
            cast["judge_points"]["post"] = {"rules": [], casting.NO_FILES: True}
            self.fit(cast, issue_usd=0.1)
            self.assertIn("design_review", [entry["stage"] for entry in cast["cuts"]])


#: How a screen names the setting of :class:`SkipCase`.
FALSE = "review.design.enabled: false (config.yaml)"
SKIPPED = "design review: skipped by " + FALSE
PENDING = "design review: not required by %s unless the change turns out dangerous" % FALSE
ASKED = "design review: required although %s: it was asked for" % FALSE


class SkipCase(BuildPointsCase):
    """A workflow started under ``review.design.enabled: false``, its casting judge answering ``low``."""

    flow = TEST_WORKFLOW

    def setUp(self) -> None:
        super().setUp()
        self.reply("judge_cast", '{"risk": "low"}')

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        review = dict(blocks.pop("review", {}))
        review["design"] = {"max_iterations": 2, "enabled": False, **review.get("design", {})}
        blocks.setdefault("tests", {"commands": [list(command) for command in self.COMMANDS]})
        super().configure(roles, drop, review=review, **blocks)

    def workspace(self) -> ws.Workspace:
        return ws.Workspace(self.project, workflow=self.flow)

    def fresh(self, flow: str, **blocks: Any) -> None:
        """Another workflow, started under ``blocks``."""
        self.configure(**blocks)
        self.flow = flow
        os.environ["DEV_ORCHESTRA2_WORKFLOW"] = flow
        self.start()

    def write_plan(self, *paths: str, change: str = "Print another thing.") -> None:
        """Edit the plan by hand."""
        ws.write_text(self.workspace().plan_path, plan_of(*paths, change=change))

    def skip(self, cast: Optional[Dict[str, Any]] = None) -> stage_gate.DesignSkip:
        workspace = self.workspace()
        return stage_gate.design_review_skip(workspace, workspace.read_state(), cast or self.cast())

    def allowed(self) -> List[Dict[str, Any]]:
        return ws.read_json(self.workspace().next_path)["allowed"]

    def proposed(self) -> List[str]:
        return [entry["command"] for entry in self.allowed()]

    def approve(self, expected: int = 0) -> str:
        return self.step("design", "approve", "--note", APPROVE, expected=expected)[1]

    def refused(self, said: str) -> None:
        """``design approve`` exits 2 saying ``said``, and records nothing."""
        self.assertIn(said, self.approve(expected=2))
        self.assertIsNone(self.state().get(approval_mod.STAGE))

    def entry(self) -> Dict[str, Any]:
        return self.state()[approval_mod.STAGE]

    def driven(self) -> Tuple[int, str, List[str]]:
        """``drive``, any step it takes refused: its exit, what it said, the steps."""
        ran: List[str] = []

        def run_step(command: str, _args: Dict[str, Any]) -> drive.StepResult:
            ran.append(command)
            return drive.StepResult("", 2, 0.0)

        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = drive.drive(self.context(), run_step=run_step)
        return code, said.getvalue(), ran


class TestTheState(SkipCase):
    def test_true_auto_and_null_require_the_round(self):
        for value in (True, "auto", None):
            with self.subTest(value=value):
                self.fresh("on-%s" % value, review={"design": {"enabled": value}})
                self.assertNotIn(casting.DESIGN_SKIP, self.cast())
                self.plan("src/app.py")
                self.assertEqual(self.proposed(), ["design review"])
                self.assertEqual(self.skip(), (stage_gate.OWED, stage_gate.REQUIRED))
                before = ws.read_text(self.workspace().next_path)
                self.refused("no finished, complete design round reviewed this plan")
                self.assertEqual(ws.read_text(self.workspace().next_path), before)

    def test_each_state_and_its_reason(self):
        def state(change: Callable[[Dict[str, Any]], Any]) -> stage_gate.DesignSkip:
            cast = copy.deepcopy(self.cast())
            change(cast)
            return self.skip(cast)

        owed = "required although %s: " % FALSE
        pending = (stage_gate.PENDING, PENDING[len("design review: ") :])
        self.assertEqual(self.skip(), pending, "nothing is judged yet")
        self.plan("src/app.py")
        self.assertEqual(self.skip(), (stage_gate.SKIPPED, "skipped by " + FALSE))
        self.assertEqual(state(lambda cast: cast.pop(casting.DESIGN_SKIP)), ("owed", "required"))
        self.assertEqual(state(casting.ask_round), ("owed", owed + "it was asked for"))
        for point in casting.JUDGED:
            self.assertEqual(
                state(lambda cast, at=point: cast["judge_points"][at].update(risk="high")),
                ("owed", owed + "the change is dangerous, judge (%s): risk high" % point),
            )
            self.assertEqual(state(lambda cast, at=point: cast["judge_points"].pop(at)), pending)
        self.assertEqual(
            state(lambda cast: cast["judge_points"]["post"].update({casting.NO_FILES: True})),
            ("owed", owed + "the plan names no file, so whether it is dangerous cannot be told"),
        )
        self.write_plan("src/app.py")
        self.assertEqual(self.skip(), pending, "post belongs to another plan")
        ws.write_text(stage_gate.request_path(self.workspace()), "Another request.\n")
        self.assertEqual(
            self.skip(), ("owed", owed + "the request or its answers changed after they were judged")
        )

    def readers(self, state: str, line: str) -> None:
        """``status``, ``next``, ``drive`` and the approval all give ``state``, and its ``line``."""
        found = json.loads(self.step("status", "--json")[0])["design_review"]["skip"]
        self.assertEqual((found["state"], "design review: " + found["reason"]), (state, line))
        self.assertEqual(self.skip(), (found["state"], found["reason"]))
        self.assertIn(line, self.step("status")[0])
        code, said, ran = self.driven()
        if state == stage_gate.OWED:
            self.assertEqual((code, ran, self.proposed()), (2, ["design review"], ["design review"]))
            return
        self.assertEqual((code, ran), (5, []))
        self.assertIn("a human gate: design approve (%s)" % line, said)
        first = self.allowed()[0]
        self.assertEqual((first["command"], first["gate"], first["skipped"]), ("design approve", True, line))

    def test_every_reader_agrees_on_the_state(self):
        def design(*paths: str) -> Tuple[str, Dict[str, Any]]:
            self.reply("architect", plan_of(*paths))
            out, _ = self.step("design")
            return out, json.loads(self.step("design", "--json")[0])["design_review"]["skip"]

        with self.subTest("skipped"):
            out, found = design("src/app.py")
            self.assertIn(SKIPPED, out)
            self.assertIn("then design approve", out)
            self.assertEqual(found["state"], "skipped")
            self.readers("skipped", SKIPPED)
            self.assertIn(SKIPPED, self.approve())
        with self.subTest("owed"):
            self.fresh("owed")
            out, found = design("src/auth.py")
            why = "the change is dangerous, high-risk-path (post): src/auth.py"
            line = "design review: required although %s: %s" % (FALSE, why)
            self.assertIn(line, out)
            self.assertIn("next: design review", out)
            self.assertEqual(found["state"], "owed")
            self.readers("owed", line)
            self.refused(line[len("design review: ") :])
        with self.subTest("pending"):
            self.fresh("pending")
            with self.post_fails():
                out, found = design("src/app.py")
            self.assertIn(PENDING, out)
            self.assertEqual(found["state"], "pending")
            self.readers("pending", PENDING)
            self.assertIn(SKIPPED, self.approve(), "the approval judges the plan first")

    @contextlib.contextmanager
    def post_fails(self) -> Iterator[None]:
        real = cast_points.apply_point

        def apply_point(ctx: Any, cast: Dict[str, Any], point: str, stale: bool = False) -> Dict[str, Any]:
            if point == casting.POST:
                raise cast_mod.CastError("the cast is locked")
            return real(ctx, cast, point, stale)

        with mock.patch.object(cast_points, "apply_point", apply_point):
            yield

    def test_pending_says_unless_dangerous(self):
        self.flow = "said"
        os.environ["DEV_ORCHESTRA2_WORKFLOW"] = self.flow
        started, _ = self.step("start", "--request", self.request_file)
        for screen in (started, self.step("status")[0]):
            self.assertIn(PENDING, screen)
            self.assertNotIn("skipped", screen)


class TestTheApproval(SkipCase):
    def test_false_goes_from_design_to_approval(self):
        self.plan("src/app.py")
        self.assertEqual(self.proposed(), ["design approve", "design review", "design"])
        code, said, ran = self.driven()
        self.assertEqual((code, ran), (5, []), said)
        self.approve()
        self.assertEqual(
            self.entry()[stage_gate.REVIEW_SKIPPED],
            {"key": "review.design.enabled", "from": "global", "file": "config.yaml"},
        )
        self.assertIs(self.entry()["last_revision_reviewed"], False)
        self.assertEqual(self.proposed()[0], "implement")
        self.assertEqual(self.events("design_review"), [])

    def test_each_danger_requires_the_round(self):
        high, low = '{"risk": "high"}', '{"risk": "low"}'
        real = cast_points.cast_judge.judge
        for cause, request, path, risky in (
            ("path-pre", "Change src/auth.py.\n", "src/app.py", ""),
            ("path-post", self.REQUEST, "src/auth.py", ""),
            ("judge-pre", self.REQUEST, "src/app.py", casting.PRE),
            ("judge-post", self.REQUEST, "src/app.py", casting.POST),
        ):

            def judge(ctx: Any, cast: Any, point: str, *rest: Any, at: str = risky) -> Any:
                self.reply("judge_cast", high if point == at else low)
                return real(ctx, cast, point, *rest)

            with self.subTest(cause=cause):
                ws.write_text(self.request_file, request)
                self.fresh(cause)
                with mock.patch.object(cast_points.cast_judge, "judge", judge):
                    self.plan(path)
                self.assertEqual(self.proposed(), ["design review"])
                self.assertIn("the change is dangerous", self.skip().reason)
                self.assertIsNone(casting.skip_of(self.cast()), "the stage is priced")
                self.refused("the change is dangerous")

    def test_a_failed_judge_still_skips(self):
        self.reply("judge_cast", "I cannot say.")
        self.plan("src/app.py")
        self.assertEqual(self.cast()["judge_points"]["post"]["status"], "failed")
        self.approve()
        self.fresh("risky")
        self.plan("src/auth.py")
        self.refused("high-risk-path (post): src/auth.py")

    def test_a_plan_that_names_no_file_requires_the_round(self):
        for name, text in (
            ("missing", "# Plan\n\n## Proposed Change\nPrint something else.\n"),
            ("empty", plan_of()),
        ):
            with self.subTest(section=name):
                self.fresh(name)
                skipped = self.cast()["est_total"]
                self.reply("architect", text)
                self.step("design")
                cast = self.cast()
                self.assertIs(cast["judge_points"]["post"][casting.NO_FILES], True)
                seats = cast_mod.seats(cast, "design_review")
                self.assertGreater(len(seats), 0)
                priced = skipped + sum(seat["est_cost"] for seat in seats)
                self.assertAlmostEqual(cast["est_total"], priced, places=2)
                self.assertEqual(self.proposed(), ["design review"])
                self.refused("the plan names no file")

    def test_a_glob_or_directory_does_not_require_the_round(self):
        for name, path in (("glob", "src/*.py"), ("directory", "src/")):
            with self.subTest(path=path):
                self.fresh(name)
                self.plan(path)
                self.assertEqual(self.skip().state, stage_gate.SKIPPED)
                self.approve()
        self.fresh("risky-glob")
        self.plan("src/auth/*.py")
        self.refused("the change is dangerous, high-risk-path (post)")

    def test_an_edited_plan_is_judged_again(self):
        self.plan("src/app.py")
        self.write_plan("src/app.py")
        self.assertEqual(self.skip().state, stage_gate.PENDING)
        self.approve()
        self.assertEqual(self.cast()["judge_points"]["post"]["status"], "stale")
        self.assertIn(stage_gate.REVIEW_SKIPPED, self.entry())
        self.fresh("risky")
        self.plan("src/app.py")
        self.write_plan("src/auth.py")
        self.refused("high-risk-path (post): src/auth.py")

    def test_a_refused_edit_sends_next_and_drive_to_the_round(self):
        self.plan("src/app.py")
        self.write_plan("src/auth.py")
        self.assertIn("Run `design review`", self.approve(expected=2))
        found = ws.read_json(self.workspace().next_path)
        self.assertEqual((found["issued_by"]["command"], found["issued_by"]["exit"]), ("design approve", 2))
        self.assertEqual(found["allowed"], [{"command": "design review"}])
        self.assertEqual(self.driven()[2], ["design review"])
        self.design_round(CLEAN)
        self.approve()
        self.assertNotIn(stage_gate.REVIEW_SKIPPED, self.entry())

    def test_an_edit_does_not_erase_a_judged_high(self):
        self.reply("judge_cast", '{"risk": "high"}')
        self.plan("src/app.py")
        self.recast(lambda cast: cast["judge_points"]["pre"].update(risk="low"))
        self.write_plan("src/app.py")
        self.refused("judge (post): risk high")
        self.assertEqual(self.cast()["judge_points"]["post"]["status"], "stale")

    def test_changed_answers_require_the_round(self):
        self.plan("src/app.py")
        self.step("questions", "record", "--file", self.reply("questions-file", QUESTION), expected=6)
        self.step("questions", "answer", "Q1", "--text", "Leave them.")
        self.refused("the request or its answers changed after they were judged")
        self.assertEqual(self.proposed(), ["design review"])
        self.plan("src/app.py", change="Leave the old rows.")
        self.assertEqual(self.proposed()[0], "design approve")
        self.approve()

    def test_a_refused_approval_records_no_gap(self):
        self.plan("src/app.py")
        self.write_plan("src/auth.py")
        self.approve(expected=2)
        self.assertEqual(self.gaps(), [])

    def test_level_a_asks_again_after_a_cast_set(self):
        """A new yes for a changed cast rests on the skip too, and never on one that is over."""
        self.fresh("level-a", gates={"level": "A"})
        self.plan("src/app.py")
        self.approve()
        change = ("cast", "set", "--reason", "The human said so.", "--add")
        self.step(*change, "docs", "--stage", "review")
        self.step("implement", expected=5)
        self.approve()
        kept = self.entry()
        self.assertIn(stage_gate.REVIEW_SKIPPED, kept)
        self.step(*change, "security", "--stage", "design_review")
        self.assertIn("it was asked for", self.approve(expected=2))
        self.assertEqual(self.entry(), kept)
        self.assertEqual(self.proposed(), ["design review"])
        self.step("implement", expected=5)

    def test_a_round_run_anyway_counts(self):
        self.plan("src/app.py")
        skipped = self.cast()["est_total"]
        self.reply("design_reviewer", DESIGN_FINDING)
        self.step("design", "review")
        self.assertGreater(self.cast()["est_total"], skipped)
        self.assertIn(ASKED, self.step("status")[0])
        self.refused("untriaged")
        data = ws.read_json(self.workspace().design_review().consolidated_json_path)
        ids = [str(finding["id"]) for finding in data["findings"]]
        self.step("triage", "--design", *ids, "--status", "accepted", "--note", "Do it.")
        self.plan("src/app.py", change="Print a third thing.")
        self.assertEqual(self.proposed()[0], "design review")
        self.refused("no finished, complete design round reviewed this plan")
        self.design_round(CLEAN)
        self.approve()
        self.assertNotIn(stage_gate.REVIEW_SKIPPED, self.entry())
        self.assertIs(self.entry()["last_revision_reviewed"], True)

    def test_a_revision_after_a_skip_sees_the_plan(self):
        real, seen = stages_design.architect_prompt, []

        def prompt(ctx: Any, cast: Any) -> str:
            seen.append(real(ctx, cast))
            return seen[-1]

        with mock.patch.object(stages_design, "architect_prompt", prompt):
            self.plan("src/app.py", change="Print the first word.")
            self.plan("src/app.py", change="Print the second word.")
        self.assertNotIn("The plan under revision", seen[0])
        self.assertIn("This plan had no design review.", seen[1])
        self.assertIn("Print the first word.", seen[1])


class TestAfterTheSkip(SkipCase):
    def finished(self, path: str) -> None:
        """An approved plan for ``src/``, written as ``path``, tested and reviewed."""
        self.plan("src/")
        self.approve()
        self.implemented_as({path: "KEY = 1\n"})
        self.code_round()

    def test_danger_on_the_diff_runs_no_design_review(self):
        self.finished("src/auth.py")
        self.assertIs(self.security("review")["required"], True)
        self.assertEqual(casting.danger(self.cast(), "review"), "high-risk-path (diff): src/auth.py")
        self.assertEqual(self.skip().state, stage_gate.SKIPPED)
        _, err = self.step("accept", "--note", NOTE)
        self.assertIn(SKIPPED, err)
        self.assertIn("the change turned out dangerous (src/auth.py), and its design had no review", err)
        self.assertEqual(self.events("design_review"), [])

    def test_every_screen_names_setting_and_file(self):
        project = os.path.join(self.project, ".dev-orchestra.yaml")
        for origin, file in (("global", "config.yaml"), ("project", ".dev-orchestra.yaml"), ("fast", "")):
            with self.subTest(origin=origin):
                blocks: Dict[str, Any] = {"review": {"design": {"enabled": False}}}
                if origin == "project":
                    blocks["review"]["design"]["enabled"] = True
                    own = {"version": 2, "review": {"design": {"enabled": False}}}
                    config_mod.write_config_file(project, own, "project")
                elif origin == "fast":
                    os.remove(project)
                    # A null leaves the preset's value.
                    blocks = {"preset": "fast", "review": {"design": {"enabled": None}}}
                self.configure(**blocks)
                self.flow = "from-" + origin
                os.environ["DEV_ORCHESTRA2_WORKFLOW"] = self.flow
                named = "review.design.enabled: false (%s)" % (file or "preset fast")
                line = "design review: skipped by " + named
                pending = "design review: not required by %s unless" % named
                started = json.loads(self.step("start", "--request", self.request_file, "--json")[0])
                self.assertIn(pending, "design review: " + started["design_review"]["skip"]["reason"])
                self.assertIn(pending, self.step("status")[0])
                self.reply("architect", plan_of("src/"))
                self.assertIn(line, self.step("design")[0])
                shown = self.step("status")[0]
                self.assertIn(line, shown)
                self.assertIn("not in the estimate: design_review, " + named, shown)
                self.assertIn(line, self.driven()[1])
                self.assertIn(line, self.approve())
                self.implemented_as({"src/app.py": "print('%s')\n" % origin})
                self.code_round()
                out, err = self.step("accept", "--note", NOTE, "--json")
                self.assertIn(line, err)
                skip = json.loads(out)["design_review"]["skip"]
                self.assertEqual("design review: " + skip["reason"], line)

    def test_reports_without_a_design_round(self):
        self.finished("src/app.py")
        self.step("accept", "--note", NOTE)
        self.assertIn("Tasks", self.step("report", "metrics")[0])
        found = json.loads(self.step("report", "metrics", "--json")[0])
        self.assertEqual([task["workflows"] for task in found["tasks"]].count([]), 0)
        self.assertNotIn("design_review", json.dumps(found["ran_on"]))


if __name__ == "__main__":
    unittest.main()
