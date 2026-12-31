"""``stage_gate``: the design half of T2-N13, one row at a time.

Every refusal is checked to leave ``state.json`` byte-identical and to start
no process at all -- no provider, no git -- since the gate only reads.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest import mock

from helpers import IsolatedCase, blocker_bootstrap

from orchestra import approval as approval_mod
from orchestra import cast as cast_mod
from orchestra import config as config_mod
from orchestra import (
    config_paths,
    config_policy,
    drive,
    execution,
    execution_tree,
    home_state,
    host,
    pipeline,
    push_guard,
    review_snapshot,
    roles,
    stage_gate,
    stage_runner,
    stage_worker,
    stages_design,
    stop_kinds,
)
from orchestra import jobs as jobs_mod
from orchestra import questions as questions_mod
from orchestra import workspace as ws

PLAN = "# Plan\n\n## Proposed Change\nAdd a channel column to orders.\n"
REVISED_PLAN = PLAN + "\n## Files to Modify\n- `src/orders.py`\n"
NOTE = "Approved: add the channel column."
SHA = "a" * 64

QUESTION = """## Question
- Topic: Existing orders
- Question: Should orders placed before this change get a channel?
- Why it matters: decides whether the migration needs a backfill step
- Option A: Leave them empty
- Option B: Backfill them as "web"
- Recommended: B -- almost every older order came from the web shop
"""

TEST_COMMAND = ["python", "-m", "unittest"]

#: A cast as far as ``check`` reads one: present.
CAST: Dict[str, Any] = {"schema": cast_mod.SCHEMA, "stages": {}}


def finding(fid: str, triage: str = "accepted", severity: str = "high") -> Dict[str, Any]:
    return {"id": fid, "severity": severity, "triage": triage, "title": "t"}


class GateCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.workspace = self.cli_workspace()
        self.store = home_state.open_store(self.project)
        self.loaded = self.configure()

    def configure(self, **blocks: Any) -> config_mod.LoadedConfig:
        data: Dict[str, Any] = {
            "version": 2,
            "roles": {"architect": {"provider": "mock"}},
            "design": {"max_question_rounds": 2},
            "review": {"design": {"max_iterations": 2}},
            "tests": {"commands": [TEST_COMMAND]},
        }
        data.update(blocks)
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")
        return config_mod.load(self.project, validate_result=False)

    # -- the records a stage leaves --------------------------------------

    def plan(self, text: str = PLAN) -> None:
        ws.write_text(self.workspace.plan_path, text)

    def design_round(
        self,
        reviewed: str = PLAN,
        findings: Optional[List[Dict[str, Any]]] = None,
        iteration: int = 1,
        statuses: tuple = ("ok",),
        sha: str = SHA,
        unreviewed: bool = False,
    ) -> None:
        """A finished design round over ``reviewed``, as ``review run --design`` leaves it.

        ``unreviewed``: the round ran to the end with no reviewer's review, so
        its report names it as ``unreviewed_round`` and keeps no round id.
        """
        review = self.workspace.design_review()
        round_id = "round-%d" % iteration
        meta = {"round_id": round_id, "sha256": sha}
        snapshot: Dict[str, Any] = {"sha256": sha}
        snapshot.update({"unreviewed_round": round_id} if unreviewed else {"round_id": round_id})
        ws.write_text(review.snapshot_path, reviewed)
        ws.write_text(
            review.snapshot_decisions_path, questions_mod.decisions_text(self.workspace.read_state())
        )
        ws.write_json(review.snapshot_meta_path, meta)
        ws.write_json(
            review.consolidated_json_path,
            {
                "iteration": iteration,
                "snapshot": snapshot,
                "reviewers": [
                    {"id": "r%d" % i, "status": s, "snapshot": sha[:12]} for i, s in enumerate(statuses)
                ],
                "findings": findings or [],
            },
        )

    def plan_sha(self) -> str:
        """The digest ``design review`` freezes the plan on disk with (no request, no decisions here)."""
        scope = self.workspace.design_review()
        return review_snapshot.design_digest(scope, scope.plan_path)[2]

    def ask(self, answer: bool = True) -> None:
        questions, _ = questions_mod.parse(QUESTION, "architect")
        questions_mod.record(self.workspace, questions, "architect")
        if answer:
            questions_mod.answer(self.workspace, ["Q1"], "option", option="A")

    def approve(self, pin: bool = True) -> Dict[str, Any]:
        _, digest = approval_mod.read_plan(self.workspace)
        entry = approval_mod.record(
            self.workspace, digest, [], None, approval_mod.design_round(self.workspace), True, note=NOTE
        )
        if pin:
            home_state.record_gate(self.store, self.workspace.workflow, approval_mod.STAGE, entry)
        return entry

    def add_event(self, event: Dict[str, Any]) -> None:
        state = self.workspace.read_state()
        state.setdefault("events", []).append(event)
        self.workspace.write_state(state)

    def design_view(self) -> Any:
        state = self.workspace.read_state()
        return stage_gate.design_view(self.workspace, state, level=self.loaded.gate_level())

    # -- asking the gate ---------------------------------------------------

    def state_bytes(self) -> Optional[bytes]:
        try:
            with open(self.workspace.state_path, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def check(self, stage: str, cast: Optional[Dict[str, Any]] = CAST, env=None, **args: Any):
        """``stage_gate.check`` with no process allowed, and ``state.json`` compared around it."""
        before = self.state_bytes()
        with self.no_launch():
            found = stage_gate.check(
                stage, self.workspace, cast, self.loaded, self.store, args, {} if env is None else env
            )
        self.assertEqual(self.state_bytes(), before, "state.json changed")
        return found

    @contextlib.contextmanager
    def no_launch(self) -> Iterator[None]:
        """No process (git or a CLI) may start, and the mock provider may not be run."""
        trace = os.path.join(self.tmp, "mock-trace.jsonl")
        with (
            mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_TRACE": trace}),
            mock.patch.object(subprocess, "Popen", side_effect=AssertionError("a process ran")),
        ):
            yield
        self.assertFalse(os.path.exists(trace), "a provider was run")

    def assertRefused(self, refusal, exit_code: int, *words: str) -> None:
        self.assertIsNotNone(refusal)
        assert refusal is not None
        self.assertEqual(refusal.exit, exit_code, refusal.message)
        for word in words:
            self.assertIn(word, refusal.message)


class TestSharedRows(GateCase):
    def test_a_scope_stop_in_state_or_in_the_home_refuses_every_stage_with_10(self):
        state = self.workspace.read_state()
        state["scope_stop"] = {"kind": "push"}
        self.workspace.write_state(state)
        stopped = [stage for stage in stage_gate.STAGES if stage != "stop_clear"]
        for stage in stopped:
            with self.subTest(where="state", stage=stage):
                self.assertRefused(self.check(stage), stage_gate.EXIT_SCOPE_STOP, "push", "stop clear")
        del state["scope_stop"]
        self.workspace.write_state(state)
        home_state.record_stop(self.store, home_state.STOP_KINDS[0], self.workspace.workflow, "x")
        for stage in stopped:
            with self.subTest(where="home", stage=stage):
                self.assertRefused(self.check(stage), stage_gate.EXIT_SCOPE_STOP)
        # The one row a stop does not refuse: the way out of it.
        self.assertIsNone(self.check("stop_clear", note=NOTE))

    def test_a_fix_stop_holds_the_stages_that_build_on_the_fix(self):
        """T5: exit 10 with the check's report for those stages of this workflow, and for no other."""
        self.fix_stop({"kind": "fix-check", "report": "x/fix-check.md"})
        self.assertEqual(stage_gate.FIX_STOPPED, ("implement", "test", "review", "fix", "accept"))
        for stage in stage_gate.FIX_STOPPED:
            with self.subTest(stage=stage):
                self.assertRefused(
                    self.check(stage), stage_gate.EXIT_SCOPE_STOP, "fix-check", "x/fix-check.md"
                )
        for stage in ("start", "questions_ask", "questions_record", "questions_answer"):
            with self.subTest(stage=stage):
                self.assertIsNone(self.check(stage))
        self.assertRefused(self.check("stop_clear"), stage_gate.EXIT_REFUSED, "a note")
        self.assertIsNone(self.check("stop_clear", note=NOTE))

    def fix_stop(self, value: Any) -> None:
        """A fix stop as the check records one: in ``state.json``, and pinned in the home."""
        self.workspace.write_state(dict(self.workspace.read_state(), fix_stop=value))
        home_state.record_gate(self.store, self.workspace.workflow, stop_kinds.FIX_STOP, value)

    def test_a_fix_stop_that_is_no_mapping_holds_as_well(self):
        """Read as every command reads it: an unknown stop, never no stop."""
        for value in ("edited", [], 0, {"kind": "other"}, {"kind": ["fix-check"], "report": 3}):
            with self.subTest(value=value):
                self.fix_stop(value)
                note = stop_kinds.FIX_STOP_NOTE % ("unknown", "its report")
                self.assertRefused(self.check("review"), stage_gate.EXIT_SCOPE_STOP, note)
                held = drive.fix_stop(self.workspace.read_state())
                assert held is not None
                self.assertEqual((held.name, held.exit, held.detail), ("scope-stop", 10, note))
                self.assertIsNone(self.check("stop_clear", note=NOTE))

    def test_a_fix_stop_removed_by_hand_is_refused(self):
        """The pin in the home still holds the workflow; only ``stop clear`` leads on."""
        self.fix_stop({"kind": "fix-check", "report": "x/fix-check.md"})
        state = self.workspace.read_state()
        del state["fix_stop"]
        self.workspace.write_state(state)
        for stage in (*stage_gate.FIX_STOPPED, "questions_ask"):
            with self.subTest(stage=stage):
                self.assertRefused(
                    self.check(stage), stage_gate.EXIT_REFUSED, "was removed", "stop clear --note"
                )
        self.assertIsNone(self.check("stop_clear", note=NOTE))
        home_state.clear_gate(self.store, self.workspace.workflow, stop_kinds.FIX_STOP)
        self.assertRefused(self.check("stop_clear", note=NOTE), stage_gate.EXIT_REFUSED, "nothing to clear")
        self.assertIsNone(gate_problem(self))

    def test_no_cast_refuses_every_stage_but_start(self):
        self.assertIsNone(self.check("start", cast=None))
        self.assertRefused(self.check("design", cast=None), stage_gate.EXIT_REFUSED, "run start first")

    def test_an_unknown_stage_is_an_error(self):
        with self.assertRaises(ValueError):
            self.check("deploy")

    def test_a_gate_record_not_written_by_its_handler_refuses_with_2(self):
        self.plan()
        self.design_round()
        self.approve(pin=False)
        self.assertRefused(
            self.check("design"), stage_gate.EXIT_REFUSED, "gate record edited", "not in the 2.0 home"
        )

    def test_an_edited_gate_record_refuses_with_2(self):
        self.plan()
        self.design_round()
        self.approve()
        self.assertIsNone(gate_problem(self))
        state = self.workspace.read_state()
        state[approval_mod.STAGE]["note"] = "Approved: something else."
        self.workspace.write_state(state)
        self.assertRefused(self.check("questions_ask"), stage_gate.EXIT_REFUSED, "differs from the digest")
        del state[approval_mod.STAGE]
        self.workspace.write_state(state)
        self.assertRefused(self.check("questions_ask"), stage_gate.EXIT_REFUSED, "was removed")

    def test_questions_record_and_answer_pass_the_gate(self):
        for stage in ("questions_record", "questions_answer"):
            with self.subTest(stage=stage):
                self.assertIsNone(self.check(stage))

    def test_an_approval_write_cut_short_refuses_every_stage_but_design_approve(self):
        """F8: a record with no pin, or a pin with no record, is what ``design approve`` repairs."""
        self.plan()
        self.design_round()
        # A record with no pin (a hand edit, or a write by something else).
        self.approve(pin=False)
        self.assertRefused(self.check("design"), stage_gate.EXIT_REFUSED, "not in the 2.0 home")
        self.assertIsNone(self.check("design_approve", note=NOTE))
        # A pin with no record: approval.record pins first, and died before writing state.json.
        state = self.workspace.read_state()
        entry = state.pop(approval_mod.STAGE)
        self.workspace.write_state(state)
        home_state.record_gate(self.store, self.workspace.workflow, approval_mod.STAGE, entry)
        self.assertRefused(self.check("questions_ask"), stage_gate.EXIT_REFUSED, "was removed")
        self.assertIsNone(self.check("design_approve", note=NOTE))
        # The other gate record is still checked for design approve.
        home_state.record_gate(self.store, self.workspace.workflow, "workflow_acceptance", {"x": 1})
        self.assertRefused(self.check("design_approve", note=NOTE), stage_gate.EXIT_REFUSED, "was removed")


class TestTheBuildRows(GateCase):
    """The code-half rows of PR 2 part A: ``test`` and ``stop clear``, and the pinned test events."""

    def writer(self, stage: str = "implementer", status: str = "ok") -> None:
        self.add_event(ws.new_event(stage, status, {}))

    def test_test_is_refused_until_a_writing_run_is_recorded(self):
        self.assertRefused(self.check("test"), stage_gate.EXIT_REFUSED, "no implement or fix")
        self.writer(status="failed")
        self.assertRefused(self.check("test"), stage_gate.EXIT_REFUSED, "no implement or fix")
        self.writer("review_fixer")
        self.assertIsNone(self.check("test"))
        self.assertEqual((stage_gate.last_writer(self.workspace.read_state()) or {})["stage"], "review_fixer")

    def test_stop_clear_needs_a_stop_and_passes_the_human_gate_checks(self):
        self.assertRefused(self.check("stop_clear", note=NOTE), stage_gate.EXIT_REFUSED, "nothing to clear")
        home_state.record_stop(self.store, "ref", self.workspace.workflow, "x")
        self.assertRefused(self.check("stop_clear"), stage_gate.EXIT_REFUSED)
        self.assertRefused(self.check("stop_clear", note="one\ntwo"), stage_gate.EXIT_REFUSED)
        env = {"GIT_ALLOW_PROTOCOL": push_guard.NO_PROTOCOL}
        self.assertRefused(self.check("stop_clear", env=env, note=NOTE), stage_gate.EXIT_REFUSED, "launched")
        self.assertIsNone(self.check("stop_clear", note=NOTE))

    def test_a_stop_in_state_alone_can_be_cleared(self):
        state = self.workspace.read_state()
        state["scope_stop"] = {"kind": "workflow"}
        self.workspace.write_state(state)
        self.assertIsNone(self.check("stop_clear", note=NOTE))

    def pin_tests(self) -> None:
        state = self.workspace.read_state()
        home_state.record_gate(
            self.store,
            self.workspace.workflow,
            stage_gate.TEST_EVENTS,
            stage_gate.gate_value(state, stage_gate.TEST_EVENTS),
        )

    def test_an_edited_test_event_refuses_every_later_stage_but_test(self):
        """T2-N12j: a test event edited in ``state.json`` between stages."""
        self.writer()
        self.add_event(ws.new_event("test", "failed", {"tree": "a" * 40}))
        self.pin_tests()
        self.assertIsNone(self.check("test"))
        state = self.workspace.read_state()
        state["events"][-1]["status"] = "ok"
        self.workspace.write_state(state)
        for stage in ("design", "questions_ask", "design_approve"):
            with self.subTest(stage=stage):
                self.assertRefused(
                    self.check(stage, note=NOTE), stage_gate.EXIT_REFUSED, "gate record edited", "test_events"
                )
        # ``test`` writes the record again, so it is not refused for it (REWRITES).
        self.assertIsNone(self.check("test"))

    def test_a_test_event_added_by_hand_refuses(self):
        self.writer()
        self.add_event(ws.new_event("re-test", "ok", {"tree": "b" * 40}))
        self.assertRefused(self.check("design"), stage_gate.EXIT_REFUSED, "not in the 2.0 home")

    def test_an_edited_approval_refuses_test(self):
        """T2-N12j: ``design_approval`` edited between stages refuses ``test`` too."""
        self.plan()
        self.design_round()
        self.approve()
        self.writer()
        state = self.workspace.read_state()
        state[approval_mod.STAGE]["note"] = "Approved: something else."
        self.workspace.write_state(state)
        self.assertRefused(self.check("test"), stage_gate.EXIT_REFUSED, "gate record edited")


class TestTheStageTable(unittest.TestCase):
    """F22: every name of a stage is read off ``pipeline.TABLE``, and they agree."""

    def test_each_module_reads_the_one_table(self):
        self.assertEqual(stage_gate.STAGES, pipeline.GATES)
        self.assertEqual(dict(cast_mod.STAGES), dict(pipeline.CAST_ROLES))
        self.assertEqual(dict(stage_runner.EVENT_STAGES), dict(pipeline.CAST_EVENTS))
        self.assertEqual(list(cast_mod.STAGES), list(stage_runner.EVENT_STAGES))
        merged = stage_worker.detachable()
        self.assertEqual(set(merged), set(pipeline.DETACHED))
        for command, (gate, _handler) in merged.items():
            with self.subTest(command=command):
                self.assertEqual(gate, pipeline.by_command(command).gate)
                self.assertIn(gate, stage_gate.STAGES)

    def test_every_detached_row_has_exactly_one_handler(self):
        """F7: each stage module registers its own rows; a row no module handles, or two do, is caught."""
        for command in pipeline.DETACHED:
            owners = [m.__name__ for m in stage_worker.STAGE_MODULES if command in m.DETACHABLE]
            with self.subTest(command=command):
                self.assertEqual(len(owners), 1, owners)
        # A row the design module does not handle (another stage made detachable) is left to its own module.
        # In a child, so this process keeps its own stages_design.
        code = blocker_bootstrap() + (
            "from orchestra import pipeline\n"
            "row = pipeline.Stage('deploy', 'deploy', 'deploy', 'code_reviewer', 'deploy', True)\n"
            "pipeline.DETACHED = dict(pipeline.DETACHED, deploy=row)\n"
            "from orchestra import stages_design\n"
            "assert 'deploy' not in stages_design.DETACHABLE, stages_design.DETACHABLE\n"
            "assert 'design review' in stages_design.DETACHABLE\n"
        )
        env = {**os.environ, "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1"}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Two modules registering one command is an error, not a silent choice.
        twice = SimpleNamespace(DETACHABLE={"design": ("design", stages_design.design)})
        with mock.patch.object(stage_worker, "STAGE_MODULES", (stages_design, twice)):
            with self.assertRaises(RuntimeError):
                stage_worker.detachable()

    def test_a_detached_row_with_no_handler_is_an_error_not_an_omission(self):
        """F11: the registry must cover ``pipeline.DETACHED`` exactly, and ``--detach`` asks it first."""
        row = pipeline.Stage("deploy", "deploy", "deploy", "code_reviewer", "deploy", True)
        with mock.patch.object(pipeline, "DETACHED", dict(pipeline.DETACHED, deploy=row)):
            with self.assertRaisesRegex(RuntimeError, "no handler: deploy"):
                stage_worker.detachable()
        stray = SimpleNamespace(DETACHABLE={"stray": ("design", stages_design.design)})
        with mock.patch.object(stage_worker, "STAGE_MODULES", (stages_design, stray)):
            with self.assertRaisesRegex(RuntimeError, "not a detached row: stray"):
                stage_worker.detachable()
        # The foreground refuses before any job starts: no job record, no worker.
        ctx = SimpleNamespace(workspace=None, as_json=False)
        with (
            mock.patch.object(pipeline, "DETACHED", dict(pipeline.DETACHED, deploy=row)),
            mock.patch.object(stages_design.jobs_mod, "start", side_effect=AssertionError("a job started")),
            contextlib.redirect_stderr(io.StringIO()) as said,
        ):
            self.assertEqual(stages_design.detach_stage(ctx, "deploy", {}), stage_gate.EXIT_REFUSED)  # type: ignore[arg-type]
        self.assertIn("not detaching deploy", said.getvalue())
        with (
            mock.patch.object(stages_design.jobs_mod, "start", side_effect=AssertionError("a job started")),
            contextlib.redirect_stderr(io.StringIO()) as said,
        ):
            code = stages_design.detach_stage(ctx, "design approve", {})  # type: ignore[arg-type]
        self.assertEqual(code, stage_gate.EXIT_REFUSED)
        self.assertIn("not a stage a stage worker runs", said.getvalue())

    def test_the_rows_name_real_roles_and_records(self):
        for row in pipeline.TABLE:
            with self.subTest(command=row.command):
                self.assertEqual(row.cast is None, row.role is None)
                if row.role is not None:
                    self.assertTrue(roles.role(row.role).launched)
                self.assertNotIn(" ", row.job)
        self.assertEqual(pipeline.by_command("design approve").event, approval_mod.STAGE)
        self.assertEqual(pipeline.by_command("questions ask").job, "questions-ask")
        with self.assertRaises(KeyError):
            pipeline.by_command("doctor")


def gate_problem(case: GateCase) -> Optional[stage_gate.Refusal]:
    return stage_gate.gate_record_refusal(case.workspace, case.store, case.workspace.read_state())


class TestQuestionsAsk(GateCase):
    def test_allowed_before_the_cap(self):
        self.assertIsNone(self.check("questions_ask"))

    def test_refused_once_the_plan_is_approved(self):
        self.plan()
        self.design_round()
        self.approve()
        self.assertRefused(self.check("questions_ask"), stage_gate.EXIT_REFUSED, "approved")

    def test_refused_at_the_round_cap(self):
        self.loaded = self.configure(design={"max_question_rounds": 1})
        self.ask()
        self.assertRefused(self.check("questions_ask"), stage_gate.EXIT_REFUSED, "round cap reached (1 of 1")


class TestDesign(GateCase):
    def test_allowed_with_nothing_in_the_way(self):
        self.assertIsNone(self.check("design"))

    def test_open_questions_refuse_with_6(self):
        self.ask(answer=False)
        self.assertRefused(self.check("design"), questions_mod.EXIT_QUESTIONS_PENDING, "Q1")

    def test_unsettled_findings_refuse(self):
        self.plan()
        for triage in ("needs-triage", "needs-investigation"):
            with self.subTest(triage=triage):
                self.design_round(findings=[finding("F1", triage), finding("F2")])
                self.assertRefused(self.check("design"), stage_gate.EXIT_REFUSED, "F1", "triage --design")
        self.design_round(findings=[{"id": "F3", "severity": "high"}])  # no triage key: untriaged
        self.assertRefused(self.check("design"), stage_gate.EXIT_REFUSED, "F3")

    def test_an_implement_since_the_approval_refuses(self):
        self.plan()
        self.design_round()
        self.approve()
        self.assertIsNone(self.check("design"))
        self.add_event({"stage": "implementer", "status": "ok", "at": ws.utcnow()})
        self.assertRefused(self.check("design"), stage_gate.EXIT_REFUSED, "implement is recorded")

    def test_a_spent_architect_budget_refuses_with_3(self):
        self.loaded = self.configure(budgets={"architect": 0})
        self.assertRefused(self.check("design"), 3, "budget spent", "architect")

    def test_a_malformed_event_is_skipped(self):
        """F20: a run log entry that is not an object does not crash the gate."""
        self.plan()
        self.design_round()
        self.approve()
        state = self.workspace.read_state()
        state.setdefault("events", []).extend(["garbage", 7, None])
        self.workspace.write_state(state)
        self.assertIsNone(self.check("design"))


class TestDesignReview(GateCase):
    def test_allowed_on_a_new_plan(self):
        self.plan()
        self.assertIsNone(self.check("design_review"))

    def test_no_plan_refuses(self):
        self.assertRefused(self.check("design_review"), stage_gate.EXIT_REFUSED, "no plan to review")

    def test_a_plan_already_reviewed_refuses(self):
        self.plan()
        self.design_round()
        self.assertRefused(self.check("design_review"), stage_gate.EXIT_REFUSED, "already ran on this plan")
        self.plan(REVISED_PLAN)
        self.assertIsNone(self.check("design_review"))

    def test_the_round_cap_refuses_with_3(self):
        self.plan(REVISED_PLAN)
        self.design_round(iteration=2)
        self.assertRefused(self.check("design_review"), 3, "round cap reached: round 3 of 2")

    def test_a_round_no_seat_reviewed_may_run_again_on_the_same_plan(self):
        """F1: every seat failed (or was partial): a retry, in the same iteration, even at the cap."""
        self.plan()
        rounds: List[Tuple[tuple, bool]] = [(("failed",), True), (("partial", "failed"), False)]
        for statuses, unreviewed in rounds:
            with self.subTest(statuses=statuses, unreviewed=unreviewed):
                self.design_round(iteration=2, sha=self.plan_sha(), statuses=statuses, unreviewed=unreviewed)
                self.assertIsNone(self.check("design_review"))
                planned = self.planned()
                self.assertEqual((planned.iteration, planned.retry), (2, True))
        # One seat came back ok: that is a review, and a re-run of it is refused as before.
        self.design_round(iteration=1, sha=self.plan_sha(), statuses=("ok", "failed"))
        self.assertRefused(self.check("design_review"), stage_gate.EXIT_REFUSED, "already ran on this plan")

    def planned(self) -> stage_gate.DesignRound:
        state = self.workspace.read_state()
        return stage_gate.design_round(self.workspace, state, self.store, self.design_view())

    def start_a_retry(self) -> None:
        """The retry has started: the meta names its round, the report is still the failed one."""
        review = self.workspace.design_review()
        ws.write_json(review.snapshot_meta_path, {"round_id": "round-retry", "sha256": self.plan_sha()})

    def a_design_review_job(self, **fields: Any) -> Dict[str, Any]:
        job = {
            "id": "design-review-1",
            "stage": pipeline.by_command("design review").job,
            "status": "running",
            "started_at": ws.utcnow(),
            "claimed_at": ws.utcnow(),
            "container": self.workspace.container,
            "workflow": self.workspace.workflow,
        }
        job.update(fields)
        jobs_mod.write_job(self.workspace, job)
        return job

    def test_a_retry_still_running_refuses_a_second_one(self):
        """F3: a retry is only of the latest round; the report of an earlier one does not allow another."""
        self.plan()
        for unreviewed in (True, False):
            with self.subTest(unreviewed=unreviewed):
                self.design_round(sha=self.plan_sha(), statuses=("failed",), unreviewed=unreviewed)
                self.assertIsNone(self.check("design_review"))
                self.start_a_retry()
                # Running in the foreground: its reviewers hold the live marker.
                with home_state.holding_live(
                    self.store,
                    "design_review",
                    self.workspace.workflow,
                    self.project,
                    self.workspace.container,
                ):
                    self.assertRefused(self.check("design_review"), stage_gate.EXIT_REFUSED, "no report yet")
                    planned = self.planned()
                self.assertEqual((planned.retry, planned.reported, planned.running), (False, False, True))

    def test_a_retry_running_in_a_detached_worker_refuses_a_second_one(self):
        """F2: between its meta and its reviewers' marker, a claimed job is what says the round runs."""
        self.plan()
        self.design_round(sha=self.plan_sha(), statuses=("failed",))
        self.start_a_retry()
        other_worker = os.getppid()  # alive, and not this process
        self.a_design_review_job(pid=other_worker)
        self.assertRefused(self.check("design_review"), stage_gate.EXIT_REFUSED, "no report yet")
        # Not claimed yet: it has run nothing, so the round without a report is not its.
        self.a_design_review_job(pid=other_worker, claimed_at=None)
        self.assertIsNone(self.check("design_review"))
        # This process's own job (a worker asking the gate about the round it runs) is not another round.
        self.a_design_review_job(pid=os.getpid())
        self.assertIsNone(self.check("design_review"))
        # A finished one, or another stage's job, is not running either.
        self.a_design_review_job(pid=other_worker, status="failed", finished_at=ws.utcnow())
        self.assertIsNone(self.check("design_review"))
        self.a_design_review_job(pid=other_worker, stage="design")
        self.assertIsNone(self.check("design_review"))

    def test_a_retry_that_died_may_run_again(self):
        """F2: no report, and nothing running for it: its reviewers raised, or its worker was killed."""
        self.plan()
        cases: List[Tuple[str, Dict[str, Any]]] = [
            ("a failed round, then a retry that died", {"statuses": ("failed",)}),
            ("an unreviewed round, then a retry that died", {"statuses": ("failed",), "unreviewed": True}),
        ]
        for name, round_fields in cases:
            with self.subTest(name):
                self.design_round(iteration=2, sha=self.plan_sha(), **round_fields)
                self.start_a_retry()
                # A worker that was killed: its pid is gone.
                self.a_design_review_job(pid=999_999)
                with mock.patch.object(execution_tree, "pid_alive", return_value=False):
                    self.assertIsNone(self.check("design_review"), "a dead retry blocks the round for good")
                    planned = self.planned()
                # Retried in the iteration it had, even at the cap: it cost no revision.
                self.assertEqual(
                    (planned.iteration, planned.retry, planned.reported, planned.running),
                    (2, True, False, False),
                )
        # The first round on a plan, dead before any report: it runs again too.
        os.remove(self.workspace.design_review().consolidated_json_path)
        self.plan(REVISED_PLAN)
        ws.write_text(self.workspace.design_review().snapshot_path, REVISED_PLAN)
        self.start_a_retry()
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            self.assertIsNone(self.check("design_review"))
        # And design approve says so, rather than waiting for a round that will never report.
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            refusal = self.check("design_approve", note=NOTE)
        self.assertRefused(refusal, stage_gate.EXIT_REFUSED, "did not finish", "Run `design review` again")

    def test_the_round_is_read_once_with_the_texts_it_was_counted_on(self):
        """F5: the gate's view is handed in, and the texts come with the digest they were hashed into."""
        self.plan()
        with mock.patch.object(
            approval_mod, "findings_of_current_plan", wraps=approval_mod.findings_of_current_plan
        ) as asked:
            self.assertIsNone(self.check("design_review"))
        self.assertEqual(asked.call_count, 1)
        planned = self.planned()
        self.assertEqual((planned.plan_text, planned.request_text, planned.request_path), (PLAN, "", ""))
        self.assertEqual(planned.digest, self.plan_sha())
        self.assertEqual(planned.iteration, 1)

    def test_a_spent_runtime_budget_refuses_with_3(self):
        """F9: the runtime row is the gate's, not the handler's alone."""
        self.plan()
        with mock.patch.object(stage_gate.ledger_mod.Ledger, "runtime_refusal", return_value="spent"):
            self.assertRefused(self.check("design_review"), 3, "refusing to run the design review: spent")

    def test_over_max_chars_refuses_with_3(self):
        self.loaded = self.configure(review={"design": {"max_iterations": 2}, "context": {"max_chars": 20}})
        self.plan()
        self.assertRefused(self.check("design_review"), 3, "max_chars")


class TestDesignApprove(GateCase):
    def setUp(self):
        super().setUp()
        self.plan()
        self.design_round()

    def approve_check(self, env=None, **args: Any):
        given: Dict[str, Any] = {"note": NOTE, **args}
        return self.check("design_approve", CAST, env, **given)

    def test_allowed_after_a_finished_round_on_this_plan(self):
        self.assertIsNone(self.approve_check())

    def test_the_note_is_required_and_one_line(self):
        for note in (None, "", "  ", "one\ntwo"):
            with self.subTest(note=note):
                self.assertRefused(self.approve_check(note=note), stage_gate.EXIT_REFUSED)

    def test_a_launched_roles_environment_is_refused(self):
        env = {"GIT_ALLOW_PROTOCOL": push_guard.NO_PROTOCOL}
        self.assertRefused(self.approve_check(env=env), stage_gate.EXIT_REFUSED, "launched role")

    def test_any_one_mark_of_a_role_environment_is_enough(self):
        """F21: clearing GIT_ALLOW_PROTOCOL alone does not get past the check."""
        for env in (
            {execution.DELEGATED_ENV: "1"},
            {"GIT_SSH_COMMAND": push_guard.GUARD_SET["GIT_SSH_COMMAND"]},
        ):
            with self.subTest(env=env):
                self.assertRefused(self.approve_check(env=env), stage_gate.EXIT_REFUSED, "launched role")
        # What many a user's own shell sets is not a mark.
        self.assertIsNone(self.approve_check(env={"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh"}))

    def test_what_marks_a_role_environment_is_the_hosts_to_say(self):
        """F14: the gate formats the refusal; ``host.role_marks`` decides what a mark is."""
        self.assertEqual(
            host.role_marks({execution.DELEGATED_ENV: "1", "GIT_ALLOW_PROTOCOL": push_guard.NO_PROTOCOL}),
            ["%s=1" % execution.DELEGATED_ENV, "GIT_ALLOW_PROTOCOL=%s" % push_guard.NO_PROTOCOL],
        )
        self.assertEqual(host.role_marks({"GIT_SSH_COMMAND": "ssh"}), [])
        # F13: each mark on its own is one, named with the guard's value.
        guarded = push_guard.GUARD_SET["GIT_SSH_COMMAND"]
        self.assertEqual(host.role_marks({"GIT_SSH_COMMAND": guarded}), ["GIT_SSH_COMMAND=%s" % guarded])
        # Clearing GIT_ALLOW_PROTOCOL leaves the guard-set GIT_SSH_COMMAND to say it.
        self.assertEqual(
            host.role_marks({"GIT_ALLOW_PROTOCOL": "", "GIT_SSH_COMMAND": guarded}),
            ["GIT_SSH_COMMAND=%s" % guarded],
        )
        self.assertEqual(
            host.role_marks({"GIT_ALLOW_PROTOCOL": push_guard.NO_PROTOCOL}),
            ["GIT_ALLOW_PROTOCOL=%s" % push_guard.NO_PROTOCOL],
        )
        self.assertEqual(host.role_marks({execution.DELEGATED_ENV: "1"}), ["%s=1" % execution.DELEGATED_ENV])
        with mock.patch.object(host, "role_marks", return_value=["A_NEW_MARK=1"]) as marks:
            self.assertRefused(self.approve_check(env={}), stage_gate.EXIT_REFUSED, "A_NEW_MARK=1")
        marks.assert_called_once_with({})

    def test_a_dead_marker_is_left_where_it_is(self):
        """F23: the gate reads the markers; it removes none."""
        path = os.path.join(self.store.live_dir, "4242.json")
        os.makedirs(self.store.live_dir, exist_ok=True)
        ws.write_json(path, {"pid": 4242, "started": "t0", "stage": "design", "workflow": "w"})
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            self.assertIsNone(self.approve_check())
        self.assertTrue(os.path.exists(path))

    def test_a_round_no_seat_reviewed_is_approved_over(self):
        """F1: a round that ran to the end unreviewed leaves something to approve, as the handler says."""
        self.design_round(iteration=2, statuses=("failed",), unreviewed=True)
        self.assertIsNone(self.approve_check())
        bound = stage_gate.approval_round(self.workspace, self.consolidated())
        self.assertEqual(bound, stage_gate.ApprovalRound("round-2", True, True))
        # Not over a revision of it: that one is not the plan the round was run on.
        self.loaded = self.configure(review={"design": {"max_iterations": 3}})
        self.plan(REVISED_PLAN)
        self.assertRefused(
            self.approve_check(), stage_gate.EXIT_REFUSED, "no finished, complete design round"
        )

    def test_a_round_with_no_report_yet_refuses(self):
        """F9: the "no report yet" row is the gate's."""
        review = self.workspace.design_review()
        ws.write_json(review.snapshot_meta_path, {"round_id": "round-running", "sha256": SHA})
        self.assertRefused(self.approve_check(), stage_gate.EXIT_REFUSED, "has no report yet")

    def test_the_revision_after_a_capped_round_without_blocking_findings(self):
        """F7: only an accepted low finding at the cap: its one revision is approved without re-review."""
        self.design_round(findings=[finding("F1", severity="low")], iteration=2)
        self.plan(REVISED_PLAN)
        self.assertIsNone(self.approve_check())
        design = self.design_view()
        final = stage_gate.design_final_pass(self.workspace, self.loaded, self.workspace.read_state(), design)
        self.assertEqual(final, {"state": "done", "pending": False, "plan_changed": True})
        # And with no finding at all.
        self.design_round(iteration=2)
        self.assertIsNone(self.approve_check())
        # Before the cap it is not one: that revision needs its review.
        self.design_round(findings=[finding("F1", severity="low")], iteration=1)
        self.assertRefused(
            self.approve_check(), stage_gate.EXIT_REFUSED, "no finished, complete design round"
        )
        # A plan the capped round reviewed itself keeps no final pass: it is approved as reviewed.
        self.plan()
        self.design_round(findings=[finding("F1", severity="low")], iteration=2)
        design = self.design_view()
        final = stage_gate.design_final_pass(self.workspace, self.loaded, self.workspace.read_state(), design)
        self.assertIsNone(final["state"])

    def final_pass(self) -> Dict[str, Any]:
        state = self.workspace.read_state()
        design = self.design_view()
        return stage_gate.design_final_pass(self.workspace, self.loaded, state, design)

    def drop_approval(self) -> None:
        state = self.workspace.read_state()
        state.pop(approval_mod.STAGE, None)
        self.workspace.write_state(state)

    def implement_after_the_plan(self) -> None:
        back = os.path.getmtime(self.workspace.plan_path) - 10
        os.utime(self.workspace.plan_path, (back, back))
        self.add_event({"stage": "implementer", "status": "ok", "at": ws.utcnow()})

    def test_each_exit_of_the_capped_revision(self):
        """F12: approved, built on, and no findings view at all."""
        self.design_round(iteration=2)
        self.plan(REVISED_PLAN)
        self.assertEqual(self.final_pass(), {"state": "done", "pending": False, "plan_changed": True})
        # Already approved: no final pass to offer it again.
        self.approve()
        self.assertIsNone(self.final_pass()["state"])
        # F10: but for design approve rewriting that approval, which skips that exit alone.
        state = self.workspace.read_state()
        design = self.design_view()
        rewriting = stage_gate.design_final_pass(self.workspace, self.loaded, state, design, rewriting=True)
        self.assertEqual(rewriting["state"], "done")
        self.drop_approval()
        # Implement ran since the plan: a built plan is not offered one either.
        self.implement_after_the_plan()
        self.assertIsNone(self.final_pass()["state"])
        state = self.workspace.read_state()
        state["events"] = [e for e in state["events"] if e.get("stage") != "implementer"]
        self.workspace.write_state(state)
        # No frozen plan to compare with: done, and whether the plan changed is not known.
        os.remove(self.workspace.design_review().snapshot_path)
        self.assertEqual(self.final_pass(), {"state": "done", "pending": False, "plan_changed": None})

    def test_an_approved_capped_revision_may_be_approved_again_to_repair_its_pin(self):
        """F2: with or without blocking findings in the capped round, the approval it has is no refusal."""
        for findings in ([finding("F1", severity="low")], [finding("F1")]):
            with self.subTest(severity=findings[0]["severity"]):
                self.plan()
                self.design_round(findings=findings, iteration=2)
                self.plan(REVISED_PLAN)
                # A record with no pin: the write that pinned it was not this record's.
                self.approve(pin=False)
                self.assertIsNone(self.approve_check())
                # F10: the exception is design approve's own argument, not a blanked record:
                # every other reader still sees the plan as approved.
                state = self.workspace.read_state()
                design = self.design_view()
                self.assertTrue(design.approval["matches_current_plan"])
                self.assertNotEqual(self.final_pass()["state"], "done")
                self.assertEqual(
                    stage_gate.design_final_pass(self.workspace, self.loaded, state, design, rewriting=True),
                    {"state": "done", "pending": False, "plan_changed": True},
                )
                # A record whose pin is right: approving it again is allowed too.
                home_state.record_gate(
                    self.store,
                    self.workspace.workflow,
                    approval_mod.STAGE,
                    self.workspace.read_state()[approval_mod.STAGE],
                )
                self.assertIsNone(self.approve_check())
                # The rest of the final pass still holds: built on since the plan, it is refused.
                self.implement_after_the_plan()
                self.assertRefused(
                    self.approve_check(), stage_gate.EXIT_REFUSED, "no finished, complete design round"
                )
                self.drop_approval()
                state = self.workspace.read_state()
                state["events"] = []
                self.workspace.write_state(state)

    def consolidated(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace.design_review().consolidated_json_path, {})

    def test_a_live_marker_of_this_process_refuses(self):
        with home_state.holding_live(
            self.store, "architect", self.workspace.workflow, self.project, self.workspace.container
        ):
            self.assertRefused(
                self.approve_check(), stage_gate.EXIT_REFUSED, "a role run is live", "architect"
            )
        self.assertIsNone(self.approve_check())

    def test_a_live_child_process_refuses_until_it_ends(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        os.makedirs(self.store.live_dir, exist_ok=True)
        marker = {
            "pid": child.pid,
            "started": execution_tree.process_started(child.pid),
            "stage": "architect",
            "workflow": self.workspace.workflow,
        }
        ws.write_json(os.path.join(self.store.live_dir, "%d.json" % child.pid), marker)
        self.assertRefused(self.approve_check(), stage_gate.EXIT_REFUSED, "pid %d" % child.pid)
        # Where no start token can be read (macOS), an alive pid still counts as live.
        with mock.patch.object(execution_tree, "process_started", return_value=None):
            self.assertRefused(self.approve_check(), stage_gate.EXIT_REFUSED, "a role run is live")
        child.kill()
        child.wait()
        self.assertIsNone(self.approve_check())

    def test_no_plan_refuses(self):
        os.remove(self.workspace.plan_path)
        self.assertRefused(self.approve_check(), stage_gate.EXIT_REFUSED, "no plan to approve")

    def test_a_partial_or_older_round_refuses(self):
        self.design_round(statuses=("ok", "partial"))
        self.assertRefused(
            self.approve_check(), stage_gate.EXIT_REFUSED, "no finished, complete design round"
        )
        self.design_round()
        self.plan(REVISED_PLAN)
        self.assertRefused(
            self.approve_check(), stage_gate.EXIT_REFUSED, "no finished, complete design round"
        )

    def test_the_final_pass_allows_an_unreviewed_revision_only_after_the_last_round(self):
        # The round that reached the limit, with an accepted finding, then the one revision it is owed.
        self.design_round(findings=[finding("F1")], iteration=2)
        self.plan(REVISED_PLAN)
        self.assertIsNone(self.approve_check())
        # The same revision before the limit is not a final pass: it needs its review.
        self.design_round(findings=[finding("F1")], iteration=1)
        self.assertRefused(
            self.approve_check(), stage_gate.EXIT_REFUSED, "no finished, complete design round"
        )

    def test_unsettled_findings_refuse(self):
        self.design_round(findings=[finding("F1", "needs-investigation")])
        self.assertRefused(self.approve_check(), stage_gate.EXIT_REFUSED, "F1", "triage them first")

    def test_open_questions_refuse_with_6(self):
        self.ask(answer=False)
        self.design_round()  # the round froze the decisions as they are now
        self.assertRefused(self.approve_check(), questions_mod.EXIT_QUESTIONS_PENDING, "Q1")


class TestTriageDesign(GateCase):
    def setUp(self):
        super().setUp()
        self.plan()
        self.design_round(findings=[finding("F1", "needs-triage"), finding("F2", "needs-triage")])

    def triage(self, **args: Any):
        return self.check("triage_design", **args)

    def test_allowed(self):
        self.assertIsNone(self.triage(ids=["F1"], status="rejected"))
        self.assertIsNone(self.triage(ids=["F1", "F2"], status="accepted", note="Split the migration."))

    def test_no_round_refuses(self):
        os.remove(self.workspace.design_review().consolidated_json_path)
        self.assertRefused(
            self.triage(ids=["F1"], status="rejected"), stage_gate.EXIT_REFUSED, "no design round"
        )

    def test_each_argument_row(self):
        rows = (
            ({"ids": ["F1"], "status": "needs-triage"}, "--status"),
            ({"ids": ["F1"], "status": "maybe"}, "--status"),
            ({"ids": ["F1"], "status": "accepted"}, "needs --note"),
            ({"ids": ["F1"], "status": "accepted", "note": "  "}, "needs --note"),
            ({"ids": [], "status": "rejected"}, "name the finding"),
            ({"ids": ["P1"], "status": "rejected"}, "pre-existing note"),
            ({"ids": ["F1", "F9"], "status": "rejected"}, "F9 is not a finding"),
        )
        for args, words in rows:
            with self.subTest(args=args):
                self.assertRefused(self.triage(**args), stage_gate.EXIT_REFUSED, words)


class TestStart(GateCase):
    def start(self, request: str = "Add a channel column.", resolution=None):
        # The config finds its repository root with one git call the first time it is
        # asked, and caches it; `start` has asked by then (it made the workspace).
        self.assertTrue(self.loaded.root)
        before = self.state_bytes()
        with self.no_launch():
            found = stage_gate.start_refusal(self.workspace, self.loaded, self.store, request, resolution)
        self.assertEqual(self.state_bytes(), before, "state.json changed")
        return found

    def test_allowed(self):
        self.assertIsNone(self.start(resolution=cast_mod.Resolution({}, [], [])))

    def test_a_workflow_with_a_cast_refuses(self):
        ws.write_json(cast_mod.cast_path(self.workspace), CAST)
        self.assertRefused(self.start(), stage_gate.EXIT_REFUSED, "already has %s" % cast_mod.FILE)

    def test_no_request_refuses(self):
        self.assertRefused(self.start(request=" \n"), stage_gate.EXIT_REFUSED, "no request")

    def test_a_scope_stop_refuses_with_10(self):
        home_state.record_stop(self.store, home_state.STOP_KINDS[0], self.workspace.workflow, "x")
        self.assertRefused(self.start(), stage_gate.EXIT_SCOPE_STOP)

    def test_no_global_test_command_refuses_and_names_an_ignored_project_one(self):
        self.loaded = self.configure(tests={"commands": []})
        self.assertRefused(self.start(), stage_gate.EXIT_REFUSED, "no tests.commands in the global config")
        project = config_paths.project_config_path(self.project)
        config_mod.write_config_file(project, {"tests": {"commands": [["make", "test"]]}}, "project")
        self.loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(self.loaded.tests_settings().commands, ())
        self.assertRefused(
            self.start(), stage_gate.EXIT_REFUSED, "tests.commands: ", '[["make", "test"]]', "is ignored"
        )

    def test_require_approval_refused(self):
        """T8: the removed key is refused in the global file, and only warned about in a project's."""
        text = (
            "design.require_approval was removed: set gates.level to B (you approve every design) "
            "or C (an approver may, when the bar clears)"
        )
        for value in (True, False, "auto"):
            with self.subTest(value=value):
                self.loaded = self.configure(design={"require_approval": value})
                self.assertRefused(self.start(), stage_gate.EXIT_REFUSED, text)
                self.assertIn(text, config_mod.validate_loaded(self.loaded))
        self.loaded = self.configure(design={"require_approval": None})
        self.assertIsNone(self.start())
        project = config_paths.project_config_path(self.project)
        for value in (True, False, "auto"):
            with self.subTest(project=value):
                config_mod.write_config_file(project, {"design": {"require_approval": value}}, "project")
                self.loaded = config_mod.load(self.project, validate_result=False)
                self.assertNotIn("require_approval", self.loaded.design_settings())
                self.assertNotIn(text, config_mod.validate_loaded(self.loaded))
                [line] = config_policy.project_ignored_warnings(self.loaded)
                self.assertIn(text, line)
                self.assertIn("ignored", line)
                self.assertIsNone(self.start())

    def test_default_config_starts(self):
        """T8: the default configuration holds no removed key: it validates, and ``start`` runs with it."""
        self.assertEqual(config_mod.validate(config_mod.default_config()), [])
        self.assertNotIn("require_approval", config_mod.default_config()["design"])
        # Only what `start` cannot do without: the test commands.
        data = {"version": 2, "tests": {"commands": [TEST_COMMAND]}}
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")
        self.loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.validate_loaded(self.loaded), [])
        self.assertIsNone(self.start())

    def test_start_names_every_problem(self):
        self.loaded = self.configure(
            review={"code": {"max_iterations": 0}, "max_findings": -1}, gates={"level": "D"}
        )
        self.assertRefused(
            self.start(),
            stage_gate.EXIT_REFUSED,
            "the configuration is not valid:",
            "  - review.code.max_iterations: must be a positive integer\n",
            "  - review.max_findings: ",
            "  - gates.level: must be one of",
        )
        # The removed key is said first, alone.
        self.loaded = self.configure(design={"require_approval": True}, gates={"level": "D"})
        refusal = self.start()
        self.assertRefused(refusal, stage_gate.EXIT_REFUSED, "design.require_approval was removed")
        self.assertNotIn("gates.level: must be", str(refusal))

    def test_a_refused_configuration_carries_its_warnings_apart(self):
        self.loaded = self.configure(review={"max_findings": -1}, reveiw=1)
        refusal = self.start()
        self.assertRefused(refusal, stage_gate.EXIT_REFUSED, "  - review.max_findings: ")
        assert refusal is not None
        self.assertEqual(refusal.warnings, tuple(config_policy.file_warnings(self.loaded)))
        self.assertTrue(any(line.startswith("reveiw in the global file") for line in refusal.warnings))
        self.assertNotIn("reveiw", refusal.message)

    def test_missing_test_commands_hide_no_configuration_problem(self):
        cases: Tuple[Tuple[Dict[str, Any], str], ...] = (
            ({"gates": {"level": "D"}}, "gates.level: must be one of"),
            ({"design": {"require_approval": True}}, "design.require_approval was removed"),
        )
        for blocks, words in cases:
            with self.subTest(words):
                self.loaded = self.configure(tests={"commands": []}, **blocks)
                refusal = self.start()
                self.assertRefused(refusal, stage_gate.EXIT_REFUSED, words)
                self.assertNotIn("no tests.commands", str(refusal))

    def test_a_resolution_problem_refuses(self):
        found = cast_mod.Resolution({}, [], ["review: no available seat"])
        self.assertRefused(self.start(resolution=found), stage_gate.EXIT_REFUSED, "no available seat")


if __name__ == "__main__":
    unittest.main()
