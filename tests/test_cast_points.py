"""``cast_points``: when a task's cast changes after ``start``, run through the 2.0 commands (T6).

Every seat is on the mock, so its price is the claude opus one of the built-in
table: a default cast is $13.85, $0.20 of it the casting judge's two runs. The
judge answers nothing it can read (the mock's reply is a reviewer's), so the
rules decide alone here; ``test_cast_judge`` is about what it adds. The two
optional seats, the design
review's ``architecture`` and the review's ``tests``, are $1.00 and $0.64. The
mock has no light model, so those two are all a cut can take.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import unittest
from typing import Any, Callable, ClassVar, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest import mock

from helpers import CliCase, mock_writing, run_cli, usage_dict
from test_casting import plan as units_plan
from test_commands import QUESTION
from test_design_review import DESIGN_FINDING
from test_fallback import OTHER, install_othermock, script, script_left
from test_stages_review import FINDING, NOTE, ReviewCase

from orchestra import acceptance as acceptance_mod
from orchestra import approval as approval_mod
from orchestra import cast as cast_mod
from orchestra import cast_points, casting, home_state, stage_context, stage_gate
from orchestra import config as config_mod
from orchestra import ledger as ledger_mod
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws

CLEAN = "NO_FINDINGS\n"
APPROVE = "Approved: go ahead."


def plan_of(*paths: str, change: str = "Print something else.") -> str:
    listed = "".join("- `%s`\n" % path for path in paths)
    return "# Plan\n\n## Proposed Change\n%s\n\n## Files to Modify\n%s" % (change, listed)


class PointsCase(CliCase):
    """What both halves below share: the cast as it is on disk, and the commands.

    Under ``gates.level: B``, so no price here holds the approver's run (``test_casting`` prices it).
    """

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        super().configure(roles, drop, **{"gates": {"level": "B"}, **blocks})

    def cast(self) -> Dict[str, Any]:
        return cast_mod.load(self.workspace(), home_state.open_store(self.project))

    def known(self) -> Any:
        return cast_points._Known(self.workspace(), home_state.open_store(self.project))

    def cast_bytes(self) -> bytes:
        with open(cast_mod.cast_path(self.workspace()), "rb") as handle:
            return handle.read()

    def names(self, stage: str) -> List[Any]:
        return [seat["name"] for seat in cast_mod.seats(self.cast(), stage)]

    def security(self, stage: str) -> Dict[str, Any]:
        found = casting.seat_of(self.cast(), stage, "security")
        assert found is not None, "%s has no security seat" % stage
        return found

    def refuse_security(self, stage: str) -> None:
        """The bench can give ``stage`` no security seat."""
        refused = {"refused": "codex is unavailable"}
        self.recast(lambda cast: cast["bench"][stage].update(security=refused))

    def cuts(self) -> List[Tuple[Any, Any]]:
        return [(cut["stage"], cut["perspective"]) for cut in self.cast()["cuts"]]

    def gaps(self) -> List[Tuple[Any, Any, Any]]:
        return [(gap["stage"], gap["match"], gap["why"]) for gap in self.cast()["gaps"]]

    def recast(self, change: Callable[[Dict[str, Any]], None]) -> None:
        """Change the cast on disk, re-pinned as the CLI does it."""
        cast = self.cast()
        changed = copy.deepcopy(cast)
        change(changed)
        store = home_state.open_store(self.project)
        cast_mod.replace(self.workspace(), store, changed, cast_mod.sha_of(cast))

    def hold_to(self, issue_usd: float, limit_usd: Optional[float] = None) -> None:
        limit = casting.limit_of(issue_usd) if limit_usd is None else limit_usd
        self.recast(lambda cast: cast["ceiling"].update(issue_usd=issue_usd, limit_usd=limit))

    def spend(self, usd: Optional[float], stage: str = "architect") -> None:
        """One run on the ledger; ``usd`` None is a run with no price."""
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        book.record_usage(stage, usage_dict(cost_usd=usd), "seeded")

    def step(self, *argv: str, expected: int = 0) -> Tuple[str, str]:
        with mock_writing():
            code, out, err = run_cli(*argv)
        self.assertEqual(code, expected, "%s: %s%s" % (argv, out, err))
        return out, err

    def plan(self, *paths: str, change: str = "Print something else.") -> None:
        """``design``, the architect answering with a plan for ``paths``."""
        self.reply("architect", plan_of(*paths, change=change))
        self.step("design")

    def design_round(self, reply: str = DESIGN_FINDING) -> None:
        """``design review``, its findings accepted."""
        self.reply("design_reviewer", reply)
        self.step("design", "review")
        data = ws.read_json(self.workspace().design_review().consolidated_json_path, {}) or {}
        ids = [str(finding["id"]) for finding in data.get("findings") or []]
        if ids:
            self.step("triage", "--design", *ids, "--status", "accepted", "--note", "Do it.")

    def reviewers(self, stage: str) -> List[str]:
        """The seats of the last round of ``stage``, by id."""
        events = [e for e in self.workspace().read_state()["events"] if e.get("stage") == stage]
        return [str(run["id"]) for run in events[-1]["reviewers"]]

    def context(self) -> stage_context.Context:
        return stage_context.open_context(self.project, self.workspace().workflow)

    @contextlib.contextmanager
    def cast_locked(self) -> Iterator[None]:
        """Another command holds the cast lock for longer than a write waits."""
        path = home_state.open_store(self.project).cast_lock_path(self.workspace().workflow)
        with (
            mock.patch.object(cast_mod, "LOCK_TIMEOUT", 0.2),
            mock.patch.object(cast_mod, "LOCK_MAX_WAIT", 0.2),
            ws.owned_lock(path) as held,
        ):
            self.assertTrue(held.acquired)
            yield

    def refused_locked(self, *argv: str) -> None:
        """``argv`` cannot replace the cast: exit 2, no seat run, the cast as it was."""
        runs, before = len(self.traced()), self.cast_bytes()
        with self.cast_locked():
            _out, err = self.step(*argv, expected=2)
        self.assertIn(cast_mod.CAST_LOCKED, err)
        self.assertEqual(len(self.traced()), runs, "%s ran a seat" % (argv,))
        self.assertEqual(self.cast_bytes(), before)

    def apply_post(self, *paths: str, change: str = "Print something else.") -> Dict[str, Any]:
        """The ``post`` point on a plan written over the one on disk."""
        ws.write_text(self.workspace().plan_path, plan_of(*paths, change=change))
        return cast_points.apply_point(self.context(), self.cast(), casting.POST)


class TestDesignPoints(PointsCase):
    def setUp(self) -> None:
        super().setUp()
        self.start()

    def one_round(self) -> None:
        self.configure(review={"design": {"max_iterations": 1}})

    def test_a_stage_that_ran_is_not_cut(self):
        self.plan("src/app.py")
        self.design_round()
        self.hold_to(0.01)
        self.plan("src/app.py", change="Print another thing.")
        self.assertEqual(self.names("design_review"), ["correctness", "architecture"])
        self.assertEqual(self.names("review"), ["correctness", "callers"])
        self.assertEqual(self.cuts(), [("review", "tests")])
        cast = self.cast()
        self.assertEqual((cast["status"], cast["mandatory_est"]), ("infeasible", 13.21))

    def test_a_revision_adds_required_security_to_the_next_design_round(self):
        self.plan("src/app.py")
        self.design_round()
        self.assertEqual(self.reviewers("design_review"), ["mock-correctness", "mock-architecture"])
        self.plan("src/auth.py")
        seat = self.security("design_review")
        self.assertEqual((seat["required"], seat["source"]), (True, "rule:high-risk-path"))
        self.assertIs(self.security("review")["required"], True)
        self.assertEqual(self.gaps(), [], "a round is left for it")
        self.design_round()
        self.assertIn("mock-security", self.reviewers("design_review"))

    def test_a_risky_path_only_a_unit_names_is_reviewed(self):
        """The round records it as seen, so the approval leaves no gap."""
        text = units_plan(["src/app.py"], [("a", ["src/app.py"]), ("b", ["src/auth.py"])])
        self.reply("architect", text)
        self.step("design")
        for stage in casting.REVIEWING:
            self.assertIs(self.security(stage)["required"], True, stage)
        self.design_round(CLEAN)
        events = self.workspace().read_state()["events"]
        rounds = [event for event in events if event.get("stage") == "design_review"]
        self.assertEqual(rounds[-1]["high_risk"], ["src/auth.py"])
        self.step("design", "approve", "--note", APPROVE)
        self.assertEqual(self.gaps(), [])

    def test_the_same_inputs_reuse_the_point(self):
        def judged() -> List[Any]:
            events = self.workspace().read_state()["events"]
            return [event["point"] for event in events if event.get("stage") == "cast_judge"]

        self.plan("src/auth.py")
        self.design_round()
        before = self.cast_bytes()
        self.assertEqual(judged(), ["pre", "post"])
        with mock.patch.object(casting, "rules_at", wraps=casting.rules_at) as asked:
            self.plan("src/auth.py")
            self.assertEqual(asked.call_count, 0)
            self.assertEqual(judged(), ["pre", "post"], "the judge was asked again")
            self.assertEqual(self.cast_bytes(), before)
            # The control: another plan is asked about.
            self.plan("src/auth.py", change="Print another thing.")
            self.assertEqual([call.args[0] for call in asked.call_args_list], [casting.POST])
        self.assertNotEqual(self.cast_bytes(), before)

    def test_a_revised_plan_restores_then_recuts(self):
        self.hold_to(20, limit_usd=12.30)
        self.plan("src/app.py")
        both = [("design_review", "architecture"), ("review", "tests")]
        self.assertEqual(self.cuts(), both)
        self.hold_to(20, limit_usd=12.90)
        self.apply_post("src/app.py", change="Print another thing.")
        self.assertEqual(self.names("review"), ["correctness", "callers", "tests"])
        self.assertEqual(self.cuts(), both[:1])
        self.hold_to(20, limit_usd=12.30)
        self.apply_post("src/app.py", change="Print a third thing.")
        self.assertEqual(self.cuts(), both, "each cut is recorded once")
        self.assertEqual(self.names("review"), ["correctness", "callers"])
        self.assertEqual(self.cast()["est_total"], 12.21)

    def test_a_plan_edited_by_hand_reapplies_the_rules(self):
        self.one_round()
        self.reply("judge_cast", '{"risk": "low"}')
        self.plan("src/app.py")
        self.design_round()
        self.plan("src/app.py", change="Print another thing.")
        self.assertEqual(self.cast()["judge_points"]["post"]["status"], "ok")
        ws.write_text(self.workspace().plan_path, plan_of("src/auth.py"))
        _out, err = self.step("design", "approve", "--note", APPROVE)
        post = self.cast()["judge_points"]["post"]
        self.assertEqual(post["status"], "stale")
        self.assertEqual(post["plan_sha256"], approval_mod.read_plan(self.workspace())[1])
        self.assertIs(self.security("review")["required"], True)
        self.assertIn("review gap: design_review security (high-risk-path, src/auth.py)", err)

    def test_a_new_risky_file_after_the_last_design_round_is_a_gap(self):
        self.one_round()
        self.plan("src/auth.py")
        self.design_round()
        events = self.workspace().read_state()["events"]
        rounds = [e for e in events if e.get("stage") == "design_review"]
        self.assertEqual(rounds[-1]["high_risk"], ["src/auth.py"])
        self.plan("src/auth.py", "src/login.py")
        self.assertEqual(self.gaps(), [("design_review", "src/login.py", cast_points.NO_ROUND_LEFT)])
        ws.write_text(self.workspace().plan_path, plan_of("src/auth.py", "src/payment.py"))
        self.step("design", "approve", "--note", APPROVE)
        self.assertEqual(self.gaps(), [("design_review", "src/payment.py", cast_points.APPROVED_UNREVIEWED)])

    def test_no_design_gap_when_every_risky_file_was_reviewed(self):
        self.one_round()
        self.plan("src/auth.py")
        self.design_round()
        self.plan("src/auth.py", change="Print another thing.")
        self.step("design", "approve", "--note", APPROVE)
        self.assertEqual(self.gaps(), [])

    def test_a_point_that_fails_after_the_plan_is_applied_at_approve(self):
        self.one_round()
        real = cast_points.apply_point

        def post_fails(ctx: Any, cast: Dict[str, Any], point: str, stale: bool = False) -> Dict[str, Any]:
            if point == casting.POST:
                raise cast_mod.CastError("the cast is locked")
            return real(ctx, cast, point, stale)

        with mock.patch.object(cast_points, "apply_point", post_fails):
            self.reply("architect", plan_of("src/auth.py"))
            _out, err = self.step("design")
        self.assertIn("warning: the cast was not changed to fit the plan: the cast is locked", err)
        self.assertNotIn("security", self.names("review"))
        self.design_round(CLEAN)
        self.step("design", "approve", "--note", APPROVE)
        self.assertEqual(self.cast()["judge_points"]["post"]["status"], "stale")
        for stage in casting.REVIEWING:
            self.assertIs(self.security(stage)["required"], True, stage)

    def test_a_revised_plan_drops_the_optional_rule_seats(self):
        self.apply_post("src/config.py")
        self.assertIn("security", self.names("review"))
        self.assertIn("architecture", self.names("review"))
        self.apply_post("src/app.py")
        self.assertNotIn("security", self.names("review"))
        self.assertNotIn("architecture", self.names("review"))

    def test_a_revised_plan_keeps_a_required_security_seat(self):
        self.apply_post("src/auth.py")
        self.apply_post("src/app.py")
        for stage in casting.REVIEWING:
            self.assertIs(self.security(stage)["required"], True, stage)

    def test_a_revised_plan_keeps_a_broad_seat_the_diff_made_required(self):
        """The broad rule's source goes with its plan; the diff's rule keeps the seat."""
        self.apply_post("src/config.py")
        cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        seat = self.security("review")
        self.assertEqual(seat["sources"], ["rule:security-path", "rule:high-risk-path"])
        self.apply_post("src/app.py")
        seat = self.security("review")
        self.assertEqual((seat["required"], seat["source"]), (True, "rule:high-risk-path"))
        self.assertNotIn("sources", seat)

        # A cast with no ``sources``: required, while its one source is a rule whose seats are dropped.
        def one_source(cast: Dict[str, Any]) -> None:
            found = casting.seat_of(cast, "review", "security")
            assert found is not None
            found["source"] = "rule:security-path"

        self.recast(one_source)
        self.apply_post("src/app.py", change="Print another thing.")
        seat = self.security("review")
        self.assertEqual((seat["required"], seat["source"]), (True, "rule:security-path"))

    def moved(self, limit_usd: float) -> None:
        """Another command changing the cast on disk, as :meth:`recast` does, past any patch on ``load``."""
        store = home_state.open_store(self.project)
        cast = self.load(self.workspace(), store)
        changed = copy.deepcopy(cast)
        changed["ceiling"]["limit_usd"] = limit_usd
        cast_mod.replace(self.workspace(), store, changed, cast_mod.sha_of(cast))

    load = staticmethod(cast_mod.load)

    def test_a_cast_that_moved_is_changed_once_more(self):
        loaded = self.cast()
        self.moved(123.0)
        cast_points.add_required(self.context(), loaded, ["src/auth.py"])
        self.assertIs(self.security("review")["required"], True)
        self.assertEqual(self.cast()["ceiling"]["limit_usd"], 123.0)

    def test_a_cast_that_moves_twice_is_refused(self):
        loaded = self.cast()
        self.moved(123.0)

        def then_moved(workspace: ws.Workspace, store: home_state.Store) -> Dict[str, Any]:
            found = self.load(workspace, store)
            self.moved(124.0)
            return found

        context = self.context()
        with mock.patch.object(cast_mod, "load", then_moved), self.assertRaises(cast_mod.CastMoved):
            cast_points.add_required(context, loaded, ["src/auth.py"])
        self.assertEqual(self.cast()["ceiling"]["limit_usd"], 124.0)
        self.assertNotIn("security", self.names("review"))

    def test_a_cast_that_moved_and_lost_its_bench_is_left_as_it_is(self):
        loaded = self.cast()
        self.recast(lambda cast: cast.pop("bench"))
        before = self.cast_bytes()
        found = cast_points.add_required(self.context(), loaded, ["src/auth.py"])
        self.assertNotIn("bench", found)
        self.assertEqual(self.cast_bytes(), before)

    def test_every_unit_of_the_plan_is_priced(self):
        self.hold_to(20, limit_usd=16.0)
        self.plan("src/app.py")
        self.assertEqual((self.cast()["est_total"], self.cuts()), (13.85, []))
        units = [("a", ["src/a.py"]), ("b", ["src/b.py"]), ("c", ["src/c.py"])]
        self.reply("architect", units_plan(["src/a.py", "src/b.py", "src/c.py"], units))
        self.step("design")
        # Three implement runs are 17.51, over the limit the one run of a unit is under.
        self.assertEqual(self.cuts(), [("design_review", "architecture"), ("review", "tests")])
        self.assertEqual(self.cast()["est_total"], 15.87)
        cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        self.assertEqual(self.cast()["est_total"], 16.51)

    def test_the_cut_over_the_ceiling_prices_every_unit(self):
        units = [("a", ["src/a.py"]), ("b", ["src/b.py"]), ("c", ["src/c.py"])]
        self.reply("architect", units_plan(["src/a.py", "src/b.py", "src/c.py"], units))
        self.step("design")
        self.assertEqual(self.cast()["est_total"], 17.51)
        self.spend(2000.0)
        cast_points.check_spend(self.context(), self.cast(), "design_review")
        self.assertEqual(self.cast()["est_total"], 16.51)

    def test_an_added_seat_can_leave_the_cast_infeasible(self):
        self.hold_to(20, limit_usd=12.30)
        self.plan("src/app.py")
        cuts = self.cast()["cuts"]
        self.assertEqual(self.cast()["status"], "ok")
        cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        cast = self.cast()
        found = (cast["est_total"], cast["status"], cast["mandatory_est"])
        self.assertEqual(found, (12.85, "infeasible", 12.85))
        self.assertEqual(cast["cuts"], cuts)
        self.assertIn("INFEASIBLE", self.step("status")[0])

    def test_an_added_seat_cuts_nothing_that_a_cut_could_pay_for(self):
        self.hold_to(20, limit_usd=12.90)
        self.plan("src/app.py")
        cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        cast = self.cast()
        found = (cast["est_total"], cast["status"], cast["mandatory_est"])
        self.assertEqual(found, (13.49, "ok", None))
        self.assertEqual(self.cuts(), [("design_review", "architecture")])
        self.assertIn("tests", self.names("review"))

    def test_a_refused_security_seat_is_a_gap_of_both_stages(self):
        for stage in casting.REVIEWING:
            self.refuse_security(stage)
        self.plan("src/auth.py")
        why = "no seat can be added: codex is unavailable"
        expected = [("design_review", "src/auth.py", why), ("review", "src/auth.py", why)]
        self.assertEqual(self.gaps(), expected)
        shown = "review gap: design_review security (high-risk-path, src/auth.py): " + why
        self.assertIn(shown, self.step("status")[0])
        self.design_round(CLEAN)
        _out, err = self.step("design", "approve", "--note", APPROVE)
        self.assertIn(shown, err)
        # ``approve`` writes the design review's gap again, after the other one.
        self.assertEqual(sorted(self.gaps()), expected)

    def test_spent_between_limit_and_ceiling_cuts_nothing(self):
        self.hold_to(20)
        self.plan("src/app.py")
        self.spend(15.0)
        before = self.cast_bytes()
        self.design_round()
        self.assertEqual(self.cast_bytes(), before)
        self.assertIsNone(self.cast()["over_ceiling"])
        self.assertEqual(self.reviewers("design_review"), ["mock-correctness", "mock-architecture"])

    def spent(self) -> Tuple[float, int]:
        found = self.known().spent()
        return found.usd, found.estimated_runs

    def test_spent_charges_unpriced_and_judge_runs(self):
        self.spend(5.0)
        self.assertEqual(self.spent(), (5.0, 0))
        # No price: the implementer's, 1.83; a run of no cast stage, the judge's, 0.10.
        self.spend(None, "implementer")
        self.assertEqual(self.spent(), (6.83, 1))
        self.spend(None, "cast_judge")
        self.assertEqual(self.spent(), (6.93, 2))

    def test_a_project_file_cannot_narrow_the_patterns(self):
        project_file = os.path.join(self.project, ".dev-orchestra.yaml")
        block: Dict[str, Any] = {"high_risk_paths": [], "extra_high_risk_paths": ["src/greet.py"]}
        config_mod.write_config_file(project_file, {"optimization": block}, "project")
        self.apply_post("src/app.py")
        self.assertNotIn("security", self.names("review"))
        for path in ("src/auth.py", "src/greet.py"):
            with self.subTest(path=path):
                self.apply_post(path)
                for stage in casting.REVIEWING:
                    self.assertIs(self.security(stage)["required"], True, stage)
                self.assertEqual(self.cast()["judge_points"]["post"]["rules"][0]["match"], path)


class TestDangerRaises(PointsCase):
    """A dangerous change puts its judging seats on opus. The Claude seats are written into the cast;
    no stage here runs one."""

    SONNET: ClassVar[Dict[str, Any]] = {"family": "sonnet", "version": "latest", "effort": "high"}
    RAISED: ClassVar[Dict[str, Any]] = {"family": "opus", "effort": "high"}

    def setUp(self) -> None:
        super().setUp()
        self.start()

    def on_claude(self, model: Dict[str, Any]) -> None:
        """The design review's seats, and the bench's security seats, on Claude's ``model``."""

        def change(cast: Dict[str, Any]) -> None:
            seats = list(cast["stages"]["design_review"]["perspectives"])
            seats += [cast["bench"][stage]["security"] for stage in casting.REVIEWING]
            for seat in seats:
                seat.update(provider="claude", model=dict(model))

        self.recast(change)

    def model(self, stage: str, name: str) -> Any:
        found = casting.seat_of(self.cast(), stage, name)
        assert found is not None, "%s %s is not seated" % (stage, name)
        return found["model"]

    def test_danger_at_post_raises_design_review_and_review(self):
        self.on_claude(self.SONNET)
        callers = self.model("review", "callers")
        self.apply_post("src/auth.py")
        self.assertEqual(
            cast_points.stages_run(self.workspace().read_state()) & set(casting.REVIEWING), set()
        )
        for stage, name in casting.RAISED_SEATS:
            self.assertEqual(self.model(stage, name), self.RAISED, (stage, name))
        self.assertEqual(self.model("review", "callers"), callers)
        shown = "raised: review security to opus, high-risk-path (post): src/auth.py"
        self.assertIn(shown, self.step("status")[0])

    def test_judge_high_adds_no_security_seat(self):
        self.on_claude(self.SONNET)
        self.reply("judge_cast", '{"risk": "high"}')
        self.apply_post("src/app.py")
        self.assertEqual(self.names("design_review"), ["correctness", "architecture"])
        self.assertNotIn("security", self.names("review"))
        for name in self.names("design_review"):
            self.assertEqual(self.model("design_review", name), self.RAISED, name)

    def test_a_redesign_undoes_the_raise(self):
        self.on_claude(self.SONNET)
        self.apply_post("src/auth.py")
        self.apply_post("src/app.py")
        for stage, name in casting.RAISED_SEATS:
            seat = casting.seat_of(self.cast(), stage, name) or {}
            self.assertEqual(seat["model"], self.SONNET, (stage, name))
            self.assertNotIn("raised", seat)

    def test_a_redesign_raises_a_stage_that_ran(self):
        self.plan("src/app.py")
        self.design_round()
        self.on_claude(self.SONNET)
        self.apply_post("src/auth.py")
        self.assertIn("design_review", cast_points.stages_run(self.workspace().read_state()))
        for name in ("correctness", "architecture", "security"):
            self.assertEqual(self.model("design_review", name), self.RAISED, name)

    def test_diff_danger_raises_a_lightened_seat(self):
        """Required by an earlier plan and lightened under the present one, which is not dangerous."""
        self.on_claude({"family": "opus", "effort": "high"})
        self.apply_post("src/auth.py")
        self.hold_to(0.01)
        self.apply_post("src/app.py")
        self.assertEqual(self.model("review", "security"), {"family": "sonnet"})
        self.assertIn(("review", "security"), self.cuts())
        cast = cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        self.assertEqual(self.model("review", "security"), self.RAISED)
        self.assertNotIn(("review", "security"), self.cuts())
        casting.restore(cast, ())
        self.assertEqual((casting.seat_of(cast, "review", "security") or {})["model"], self.RAISED)
        self.apply_post("src/app.py", change="Print another thing.")
        self.assertEqual(self.model("review", "security"), self.RAISED)

    def test_diff_danger_reprices_a_seat_it_only_raised(self):
        self.on_claude(self.SONNET)
        self.apply_post("src/auth.py")
        self.apply_post("src/app.py")
        before = self.cast()["est_total"]
        cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        # The review's security seat: $0.29 on sonnet, $0.64 on opus.
        self.assertEqual(self.cast()["est_total"], round(before + 0.35, 2))

    def test_diff_danger_survives_a_redesign(self):
        self.on_claude(self.SONNET)
        self.apply_post("src/auth.py")
        cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        self.apply_post("src/app.py")
        self.assertEqual(self.model("review", "security"), self.RAISED)
        for name in self.names("design_review"):
            self.assertEqual(self.model("design_review", name), self.SONNET, name)

    def test_the_first_dangerous_path_of_a_diff_stays(self):
        self.on_claude(self.SONNET)
        for path in ("src/auth.py", "src/payment.py"):
            cast_points.add_required(self.context(), self.cast(), [path])
            matches = casting.rule_matches(self.cast(), casting.DIFF, casting.HIGH_RISK)
            self.assertEqual([entry["match"] for entry in matches], ["src/auth.py"], path)
            why = self.security("review")["raised"]["why"]
            self.assertEqual(why, "high-risk-path (diff): src/auth.py", path)

    def test_over_the_ceiling_keeps_required_seats_on_opus(self):
        self.on_claude({"family": "opus"})
        self.spend(2000.0)
        for path, family in (("src/auth.py", "opus"), ("src/app.py", "sonnet")):
            with self.subTest(path=path):
                self.apply_post(path)
                for stage in casting.REVIEWING:
                    cast_points.check_spend(self.context(), self.cast(), stage)
                self.assertIsNotNone(self.cast()["over_ceiling"])
                self.assertNotIn("architecture", self.names("design_review"))
                for stage, name in casting.RAISED_SEATS:
                    if name != "architecture":
                        self.assertEqual(self.model(stage, name)["family"], family, (stage, name))

    def test_a_bench_seat_brings_a_raised_fallback(self):
        def fall_back_to_claude(cast: Dict[str, Any]) -> None:
            for stage in casting.REVIEWING:
                entry = {"provider": "claude", "model": dict(self.SONNET), "from": "reviewers"}
                cast["bench"][stage]["security"]["fallback"] = [entry]

        self.recast(fall_back_to_claude)
        cast_points.add_required(self.context(), self.cast(), ["src/auth.py"])
        self.assertEqual(self.security("review")["fallback"][0]["model"], self.RAISED)
        self.assertNotIn("security", self.names("design_review"))
        self.apply_post("src/auth.py")
        self.assertEqual(self.security("design_review")["fallback"][0]["model"], self.RAISED)
        for stage in casting.REVIEWING:
            benched = cast_mod.bench_seat(self.cast(), stage, "security")
            self.assertEqual(benched["fallback"][0]["model"], self.SONNET, stage)

    def test_a_stale_post_keeps_a_judged_high(self):
        self.on_claude(self.SONNET)
        self.reply("judge_cast", '{"risk": "high"}')
        self.apply_post("src/app.py")
        ws.write_text(self.workspace().plan_path, plan_of("src/app.py", change="Print another thing."))
        cast_points.approve_point(self.context(), self.cast())
        post = self.cast()["judge_points"]["post"]
        self.assertEqual((post["status"], post["risk"]), ("stale", "high"))
        self.assertEqual(self.model("design_review", "correctness"), self.RAISED)

    def test_a_host_change_raises_again(self):
        self.on_claude(self.SONNET)
        self.apply_post("src/auth.py")
        chosen = {
            "action": casting.MODEL,
            "stage": "design_review",
            "perspective": "correctness",
            "provider": "claude",
            "family": "sonnet",
        }
        changed = cast_points.host_change(
            self.context(), self.cast(), "design_review", lambda cast: casting.choose(cast, chosen)
        )
        for stage, name in casting.RAISED_SEATS:
            family = "sonnet" if name == "correctness" else "opus"
            seat = casting.seat_of(changed, stage, name) or {}
            self.assertEqual(seat["model"], {"family": family, "effort": "high"}, (stage, name))


class TestThePrePoint(PointsCase):
    def assert_security_for_the_request(self) -> None:
        for stage in casting.REVIEWING:
            seat = self.security(stage)
            self.assertEqual((seat["required"], seat["source"]), (True, "rule:high-risk-path"), stage)
        (entry,) = casting.rule_matches(self.cast(), casting.PRE, casting.HIGH_RISK)
        self.assertEqual(entry["match"], "src/auth.py")
        self.assertEqual(casting.rule_matches(self.cast(), casting.POST, casting.HIGH_RISK), [])

    def test_a_request_naming_a_risky_path_adds_security(self):
        ws.write_text(self.request_file, "Make src/auth.py print something else.\n")
        self.start()
        self.plan("src/app.py")
        self.assert_security_for_the_request()

    def test_decisions_naming_a_risky_path_apply_pre_again(self):
        self.start()
        self.step("questions", "record", "--file", self.reply("questions-file", QUESTION), expected=6)
        self.step("questions", "answer", "Q1", "--text", "Leave them.")
        self.plan("src/app.py")
        self.assertNotIn("security", self.names("review"))
        before = self.cast()["judge_points"]["pre"]["inputs_sha256"]
        self.design_round()
        self.step("questions", "answer", "Q1", "--text", "Backfill them in src/auth.py.", "--revise")
        self.plan("src/app.py")
        self.assertNotEqual(self.cast()["judge_points"]["pre"]["inputs_sha256"], before)
        self.assert_security_for_the_request()


class TestARequestAloneNamesTheRisk(PointsCase):
    """A high-risk path named by the request and not by the plan: any design security review answers it."""

    def setUp(self) -> None:
        super().setUp()
        ws.write_text(self.request_file, "Make src/auth.py print something else.\n")
        self.configure(review={"design": {"max_iterations": 1}})
        self.start()
        self.plan("src/app.py")

    def test_a_security_review_of_the_design_leaves_no_gap(self):
        self.design_round(CLEAN)
        self.assertIn("mock-security", self.reviewers("design_review"))
        self.step("design", "approve", "--note", APPROVE)
        self.assertEqual(self.gaps(), [])

    def test_a_failed_security_review_is_a_gap(self):
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "Reviewer: mock-security |")
        self.design_round(CLEAN)
        self.step("design", "approve", "--note", APPROVE)
        self.assertEqual(self.gaps(), [("design_review", "src/auth.py", cast_points.APPROVED_UNREVIEWED)])


class TestStartCuts(PointsCase):
    def test_start_cuts_to_the_global_budget(self):
        self.configure(budget={"issue_usd": 18})
        out, err = self.step("start", "--request", self.request_file)
        self.assertEqual(self.cuts(), [("design_review", "architecture"), ("review", "tests")])
        cast = self.cast()
        self.assertEqual((cast["status"], cast["est_total"]), ("ok", 12.21))
        shown = out + err
        self.assertIn("estimate: $12.21 of the $12.60 limit (70% of $18.00, budget.issue_usd)", shown)
        self.assertIn("cut: design_review architecture left out (saves $1.00)", shown)
        self.assertIn("cut: review tests left out (saves $0.64)", shown)


class TestForgedCosts(PointsCase):
    def recorded(self, workflow: str, cost: float) -> None:
        """Three architect runs and a ledger account of ``cost`` in ``workflow``."""
        workspace = ws.Workspace(self.project, workflow=workflow).ensure()
        (seat,) = cast_mod.seats(self.cast(), "design")
        for _ in range(3):
            run = {
                "invoked": True,
                "provider": seat["provider"],
                "model": seat["model"],
                "usage": usage_dict(cost_usd=cost),
            }
            workspace.record_event("architect", "ok", run)
        book = ledger_mod.Ledger(workspace, ledger_mod.budget_settings({}))
        book.record_usage("architect", usage_dict(cost_usd=cost), "seeded")

    def test_a_workflow_this_home_did_not_start_counts_nothing(self):
        self.step("start", "--request", self.request_file, "--task", "7")
        self.recorded("forged", 500.0)
        forged = ws.Workspace(self.project, workflow="forged")
        workflow_mod.write_task(forged.dir, "7", workflow_mod.TASK_INITIAL, None)
        known = self.known()
        self.assertNotIn("forged", [member.workflow for member in known.members])
        self.assertEqual(known.medians, {})
        self.assertEqual(known.spent().usd, 0.0)

    def test_an_implausible_cost_does_not_stop_a_stage(self):
        self.start()
        self.recorded(self.workspace().workflow, 1e300)
        known = self.known()
        self.assertEqual((known.medians, known.spent().usd), ({}, 0.0))
        self.plan("src/app.py")
        self.assertEqual(self.cast()["est_total"], 13.85)


class TestTheTasksOtherWorkflows(PointsCase):
    def test_an_earlier_workflow_of_the_task_counts(self):
        def start_as(workflow: str) -> None:
            self.set_env("DEV_ORCHESTRA2_WORKFLOW", workflow)
            self.step("start", "--request", self.request_file, "--task", "7")

        current = self.workspace().workflow
        start_as("earlier")
        earlier = ws.Workspace(self.project, workflow="earlier")
        (seat,) = cast_mod.seats(cast_mod.load(earlier, home_state.open_store(self.project)), "design")
        for _ in range(3):
            run = {
                "invoked": True,
                "provider": seat["provider"],
                "model": seat["model"],
                "usage": usage_dict(cost_usd=5.0),
            }
            earlier.record_event("architect", "ok", run)
        book = ledger_mod.Ledger(earlier, ledger_mod.budget_settings({}))
        book.record_usage("architect", usage_dict(cost_usd=15.0), "seeded")
        start_as(current)
        (priced,) = cast_mod.seats(self.cast(), "design")
        self.assertEqual((priced["est_basis"], priced["est_cost"]), ("median", 5.0))
        self.assertEqual(self.known().spent().usd, 15.0)


class TestStagesRun(unittest.TestCase):
    def test_a_stage_nothing_was_invoked_in_has_not_run(self):
        unrun: Dict[str, Any] = {
            "events": [
                {"stage": "architect", "status": "failed", "invoked": False},
                {"stage": "review", "reviewers": [{"id": "a", "invoked": False}, {"id": "b"}]},
            ]
        }
        self.assertEqual(cast_points.stages_run(unrun), set())
        unrun["events"].append({"stage": "review", "reviewers": [{"id": "a", "invoked": True}]})
        self.assertEqual(cast_points.stages_run(unrun), {"review"})


class TestSpentOnAFallback(PointsCase):
    def test_a_paid_run_before_a_fallback_is_charged(self):
        install_othermock(self)
        self.configure(roles={"questioner": {"provider": OTHER}})
        self.start()
        # A cast from before the judge, so the scripted failure is the architect's.
        self.recast(lambda cast: cast["bench"].update(judge={}))
        self.set_env("DEV_ORCHESTRA2_MOCK_COST_USD", "3")
        script(self, {"mock": ["quota"]})
        self.plan("src/app.py")
        self.assertEqual(script_left(self), {})
        self.assertEqual([line["provider"] for line in self.traced()], ["mock", OTHER])
        self.assertEqual(tuple(self.known().spent()), (6.0, 0))


class BuildPointsCase(PointsCase, ReviewCase):
    """A started workflow in a committed repository, taken as far as each test needs."""

    def settings(self, design: int = 2, code: int = 2) -> None:
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={
                "design": {"max_iterations": design},
                "code": {"max_iterations": code},
                "whole_change_recheck": False,
            },
        )

    def approved(self, *paths: str) -> None:
        self.plan(*paths)
        self.design_round(CLEAN)
        self.step("design", "approve", "--note", APPROVE)

    def implemented_as(self, files: Dict[str, str]) -> None:
        self.edits("implementer", files=files)
        self.step("implement")
        self.step("test")

    def code_round(self, reply: str = CLEAN) -> List[str]:
        """One ``review``; its finding ids."""
        self.reply("code_reviewer", reply)
        self.step("review")
        return [str(finding["id"]) for finding in self.report().get("findings") or []]

    def fixed_with(self, ids: Sequence[str], files: Dict[str, str]) -> None:
        scope = [word for path in files for word in ("--scope", path)]
        self.step("triage", *ids, "--status", "accepted", "--note", "Fix it.", *scope)
        self.edits("fixer", files=files)
        self.step("fix")
        self.step("test")


class TestAnOldCast(BuildPointsCase):
    def test_an_old_cast_is_never_touched(self):
        """Started before T6: over its ceiling and with a high-risk diff, it finishes as it was."""
        path = cast_mod.cast_path(self.workspace())
        data = ws.read_json(path, {})
        del data["bench"]
        data["ceiling"] = {"issue_usd": 1.0, "limit_usd": 0.7, "source": "default"}
        ws.write_json(path, data)
        pinned = self.store.workflow_path(self.workspace().workflow)
        record = ws.read_json(pinned, {})
        record["files"][cast_mod.FILE] = home_state.file_sha256(path)
        ws.write_json(pinned, record)
        self.settings(code=1)
        before = self.cast_bytes()
        self.spend(50.0)

        def untouched(after: str) -> None:
            self.assertEqual(self.cast_bytes(), before, "%s changed the cast" % after)

        self.plan("src/auth.py")
        untouched("design")
        self.design_round(CLEAN)
        untouched("design review")
        self.step("design", "approve", "--note", APPROVE)
        untouched("design approve")
        self.implemented_as({"src/auth.py": "KEY = 1\n"})
        untouched("implement")
        ids = self.code_round(FINDING.replace("src/app.py", "src/auth.py"))
        untouched("review")
        self.assertEqual(self.reviewers("review"), ["mock-correctness", "mock-callers", "mock-tests"])
        self.fixed_with(ids, {"src/auth.py": "KEY = 2\n"})
        untouched("fix")
        _out, err = self.step("accept", "--note", NOTE)
        untouched("accept")
        self.assertNotIn("review gap", err)
        self.assertIsNone(json.loads(self.step("status", "--json")[0])["casting"])


class TestTheRealDiff(BuildPointsCase):
    def test_a_risky_file_in_the_diff_adds_security_before_the_round(self):
        self.approved("src/")
        self.assertNotIn("security", self.names("review"), "the plan names the directory alone")
        self.implemented_as({"src/auth.py": "KEY = 1\n"})
        self.code_round()
        self.assertIn("mock-security", self.reviewers("review"))
        seat = self.security("review")
        self.assertEqual((seat["required"], seat["source"]), (True, "rule:high-risk-path"))
        self.assertEqual(self.events("review")[-1]["high_risk"], ["src/auth.py"])
        self.assertEqual(self.events("review")[-1]["cast_sha256"], cast_mod.sha_of(self.cast()))
        _out, err = self.step("accept", "--note", NOTE)
        self.assertNotIn("review gap", err)

    def changed_and_tested(self, *paths: str) -> None:
        for path in paths:
            self.change(path, "VALUE = 1\n")
        self.run_tests()

    def accepted_with(self, *gaps: Tuple[Any, Any, Any]) -> str:
        """``accept`` goes through, and leaves exactly ``gaps``; its stderr."""
        _out, err = self.step("accept", "--note", NOTE)
        self.assertEqual(self.gaps(), list(gaps))
        self.assertEqual(err.count("review gap:"), len(gaps), err)
        return err

    def test_a_last_fix_on_a_risky_file_is_a_gap_at_accept(self):
        self.settings(code=1)
        self.changed_and_tested("src/app.py")
        ids = self.code_round(FINDING)
        self.assertNotIn("mock-security", self.reviewers("review"))
        self.fixed_with(ids, {"src/app.py": "VALUE = 2\n", "src/auth.py": "KEY = 1\n"})
        err = self.accepted_with(("review", "src/auth.py", cast_points.CHANGED_SINCE))
        self.assertIn("review gap: review security (high-risk-path, src/auth.py)", err)

    def test_no_gap_when_a_security_seat_saw_the_file(self):
        self.settings(code=1)
        self.changed_and_tested("src/auth.py")
        self.code_round()
        self.accepted_with()

    def test_a_gap_when_the_security_seat_failed(self):
        self.settings(code=1)
        self.changed_and_tested("src/auth.py")
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "Reviewer: mock-security |")
        self.code_round()
        self.accepted_with(("review", "src/auth.py", cast_points.NOT_SEEN))

    def test_a_reviewed_file_changed_by_the_last_fix_is_a_gap(self):
        self.settings(code=1)
        self.changed_and_tested("src/auth.py")
        ids = self.code_round(FINDING.replace("src/app.py", "src/auth.py"))
        self.assertIn("mock-security", self.reviewers("review"))
        self.fixed_with(ids, {"src/auth.py": "KEY = 2\n"})
        self.accepted_with(("review", "src/auth.py", cast_points.CHANGED_SINCE))

    def test_a_later_round_without_security_undoes_an_earlier_one(self):
        self.settings()
        self.changed_and_tested("src/auth.py")
        ids = self.code_round(FINDING.replace("src/app.py", "src/auth.py"))
        self.fixed_with(ids, {"src/auth.py": "KEY = 2\n"})
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "Reviewer: mock-security |")
        self.code_round()
        self.assertEqual(self.events("review")[-1]["high_risk"], ["src/auth.py"])
        self.accepted_with(("review", "src/auth.py", cast_points.NOT_SEEN))

    def test_a_change_that_cannot_be_read_is_a_gap(self):
        self.settings(code=1)
        self.changed_and_tested("src/app.py")
        ids = self.code_round(FINDING)
        # A fix after the last round: ``accept`` then does not hold the reviewed tree to the accepted one.
        self.fixed_with(ids, {"src/app.py": "VALUE = 2\n"})
        unknown = {"state": acceptance_mod.UNKNOWN, "tree": None, "files": None, "orchestrator_files": None}
        with mock.patch.object(acceptance_mod, "reviewed_relation", return_value=unknown):
            err = self.accepted_with(("review", None, cast_points.UNREADABLE))
        self.assertIn("review gap: review security (high-risk-path): " + cast_points.UNREADABLE, err)

    def test_a_required_seat_with_no_round_left_is_a_shown_gap(self):
        self.settings(design=1)
        self.plan("src/app.py")
        self.design_round()
        self.plan("src/auth.py")
        self.assertEqual(self.gaps(), [("design_review", "src/auth.py", cast_points.NO_ROUND_LEFT)])
        shown = "review gap: design_review security (high-risk-path, src/auth.py): "
        self.assertIn(shown + cast_points.NO_ROUND_LEFT, self.step("status")[0])
        _out, err = self.step("design", "approve", "--note", APPROVE)
        self.assertIn(shown + cast_points.APPROVED_UNREVIEWED, err)
        self.implemented_as({"src/auth.py": "KEY = 1\n"})
        self.code_round()
        self.assertIn("mock-security", self.reviewers("review"))
        _out, err = self.step("accept", "--note", NOTE)
        self.assertIn(shown + cast_points.APPROVED_UNREVIEWED, err)
        self.assertEqual(
            self.gaps(), [("design_review", "src/auth.py", cast_points.APPROVED_UNREVIEWED)], "review saw it"
        )


class TestAWithheldFile(BuildPointsCase):
    def test_a_risky_file_whose_diff_was_withheld_is_a_gap(self):
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={"code": {"max_iterations": 1}, "exclude": ["src/auth.py"]},
        )
        self.change("src/app.py", "VALUE = 1\n")
        self.change("src/auth.py", "KEY = 1\n")
        self.run_tests()
        self.code_round()
        self.assertIn("mock-security", self.reviewers("review"))
        self.assertEqual(self.events("review")[-1]["high_risk_withheld"], ["src/auth.py"])
        _out, err = self.step("accept", "--note", NOTE)
        self.assertEqual(self.gaps(), [("review", "src/auth.py", cast_points.WITHHELD)])
        self.assertIn(cast_points.WITHHELD, err)


class TestALockedCast(BuildPointsCase):
    def test_review_is_refused(self):
        self.settings(code=1)
        self.change("src/auth.py", "KEY = 1\n")
        self.run_tests()
        self.refused_locked("review")
        self.assertEqual(self.events("review"), [])

    def test_implement_is_refused_over_the_ceiling(self):
        self.settings(code=1)
        self.approved("src/app.py")
        self.spend(2000.0)
        self.refused_locked("implement")
        self.assertEqual(self.events("implementer"), [])

    def test_fix_is_refused_over_the_ceiling(self):
        self.settings(code=1)
        self.change("src/app.py", "VALUE = 1\n")
        self.run_tests()
        ids = self.code_round(FINDING)
        self.step("triage", *ids, "--status", "accepted", "--note", "Fix it.", "--scope", "src/app.py")
        self.spend(2000.0)
        self.refused_locked("fix")
        self.assertEqual(self.events("review_fixer"), [])

    def test_design_review_is_refused_over_the_ceiling(self):
        self.settings(code=1)
        self.plan("src/app.py")
        self.spend(2000.0)

        def iteration() -> Any:
            state = self.workspace().read_state()
            return stage_gate.design_view(self.workspace(), state, level="C").data.get("iteration")

        before = iteration()
        self.refused_locked("design", "review")
        self.assertEqual(self.events("design_review"), [])
        self.assertEqual(iteration(), before)

    def test_a_refused_security_seat_is_a_gap_of_the_round(self):
        self.settings(code=1)
        self.refuse_security("review")
        self.change("src/auth.py", "KEY = 1\n")
        self.run_tests()
        self.code_round()
        why = "no seat can be added: codex is unavailable"
        self.assertEqual(self.gaps(), [("review", "src/auth.py", why)])
        self.assertIn(
            "review gap: review security (high-risk-path, src/auth.py): " + why, self.step("status")[0]
        )

    def test_design_approve_is_refused(self):
        self.settings(design=1)
        self.plan("src/app.py")
        self.design_round(CLEAN)
        ws.write_text(self.workspace().plan_path, plan_of("src/auth.py"))
        self.refused_locked("design", "approve", "--note", APPROVE)
        self.assertNotIn(approval_mod.STAGE, self.workspace().read_state())

    def test_accept_goes_on_and_shows_the_gaps(self):
        self.settings(code=1)
        self.change("src/app.py", "VALUE = 1\n")
        self.run_tests()
        ids = self.code_round(FINDING)
        self.fixed_with(ids, {"src/app.py": "VALUE = 2\n", "src/auth.py": "KEY = 1\n"})
        before = self.cast_bytes()
        with self.cast_locked():
            out, err = self.step("accept", "--note", NOTE, "--json")
        self.assertIn("could not be stored", err)
        self.assertIn("review gap: review security (high-risk-path, src/auth.py)", err)
        self.assertEqual([gap["match"] for gap in json.loads(out)["casting"]["gaps"]], ["src/auth.py"])
        self.assertIn(acceptance_mod.STAGE, self.workspace().read_state())
        self.assertEqual(self.cast_bytes(), before)


class TestOverTheCeiling(BuildPointsCase):
    #: What each command cuts in its own stage: (action, stage, perspective).
    CUTS: ClassVar[Dict[str, List[Tuple[str, str, Optional[str]]]]] = {
        "design_review": [
            ("remove", "design_review", "architecture"),
            ("light", "design_review", "correctness"),
        ],
        "implement": [("light", "implement", None)],
        "review": [("remove", "review", "tests"), ("light", "review", "callers")],
        "fix": [("light", "fix", None)],
    }

    def test_a_stage_that_ran_keeps_its_seats_over_the_ceiling(self):
        def light(_stage: str, seat: Dict[str, Any], _known: Any) -> Optional[Dict[str, Any]]:
            if (seat.get("model") or {}).get("family") == "small":
                return None
            return dict(copy.deepcopy(seat), model={"family": "small"})

        def seated() -> List[Tuple[Any, Any]]:
            seats = cast_mod.seats(self.cast(), "design_review")
            return [(seat["name"], seat.get("model")) for seat in seats]

        with mock.patch.object(casting, "light_seat", light):
            self.plan("src/app.py")
            self.design_round()
            before, reviewers = seated(), self.reviewers("design_review")
            self.assertIsNone(self.cast()["over_ceiling"])
            self.spend(2000.0)
            self.plan("src/app.py", change="Print another thing.")
            self.design_round(CLEAN)
        self.assertEqual(self.reviewers("design_review"), reviewers)
        self.assertEqual(seated(), before)
        self.assertEqual(self.cuts(), [])
        self.assertEqual(self.cast()["over_ceiling"]["stage"], "design_review")

    def test_over_ceiling_cuts_the_next_stage(self):
        """The mock is given a light model here, so a writer has something to be cut to."""

        def light(_stage: str, seat: Dict[str, Any], _known: Any) -> Optional[Dict[str, Any]]:
            if (seat.get("model") or {}).get("family") == "small":
                return None
            return dict(copy.deepcopy(seat), model={"family": "small"})

        ids: List[str] = []
        with mock.patch.object(casting, "light_seat", light):
            self.plan("src/app.py")
            self.assertIsNone(self.cast()["over_ceiling"])
            self.spend(2000.0)
            expected: List[Tuple[str, str, Optional[str]]] = []
            for stage in ("design_review", "implement", "review", "fix"):
                with self.subTest(stage=stage):
                    runs = len(self.traced())
                    if stage == "design_review":
                        self.design_round(CLEAN)
                        self.assertEqual(self.reviewers("design_review"), ["mock-correctness"])
                    elif stage == "implement":
                        self.step("design", "approve", "--note", APPROVE)
                        self.implemented_as({"src/app.py": "print('changed')\n"})
                    elif stage == "review":
                        ids = self.code_round(FINDING)
                        self.assertEqual(self.reviewers("review"), ["mock-correctness", "mock-callers"])
                    else:
                        self.fixed_with(ids, {"src/app.py": "print('fixed')\n"})
                    self.assertGreater(len(self.traced()), runs, "the run was stopped")
                    expected += self.CUTS[stage]
                    cast = self.cast()
                    cuts = [(cut["action"], cut["stage"], cut["perspective"]) for cut in cast["cuts"]]
                    self.assertEqual(cuts, expected)
                    over = cast["over_ceiling"]
                    self.assertEqual((over["stage"], over["issue_usd"]), ("design_review", 1000))
                    # The design run had no price: it is charged the architect's table price, and
                    # the judge's two runs $0.10 each.
                    self.assertEqual((over["spent_usd"], over["spent_estimated_runs"]), (2001.31, 3))
        self.assertIn("OVER THE CEILING", self.step("status")[0])


if __name__ == "__main__":
    unittest.main()
