"""``stage_gate``: the design half of T2-N13, one row at a time.

Every refusal is checked to leave ``state.json`` byte-identical and to start
no process at all -- no provider, no git -- since the gate only reads.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import unittest
from typing import Any, Dict, Iterator, List, Optional
from unittest import mock

from helpers import IsolatedCase

from orchestra import approval as approval_mod
from orchestra import cast as cast_mod
from orchestra import config as config_mod
from orchestra import config_paths, execution_tree, home_state, push_guard, stage_gate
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
    ) -> None:
        """A finished design round over ``reviewed``, as ``review run --design`` leaves it."""
        review = self.workspace.design_review()
        snapshot = {"round_id": "round-%d" % iteration, "sha256": SHA}
        ws.write_text(review.snapshot_path, reviewed)
        ws.write_text(
            review.snapshot_decisions_path, questions_mod.decisions_text(self.workspace.read_state())
        )
        ws.write_json(review.snapshot_meta_path, snapshot)
        ws.write_json(
            review.consolidated_json_path,
            {
                "iteration": iteration,
                "snapshot": snapshot,
                "reviewers": [
                    {"id": "r%d" % i, "status": s, "snapshot": SHA[:12]} for i, s in enumerate(statuses)
                ],
                "findings": findings or [],
            },
        )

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
        for stage in stage_gate.STAGES:
            with self.subTest(where="state", stage=stage):
                self.assertRefused(self.check(stage), stage_gate.EXIT_SCOPE_STOP, "push", "stop clear")
        del state["scope_stop"]
        self.workspace.write_state(state)
        home_state.record_stop(self.store, home_state.STOP_KINDS[0], self.workspace.workflow, "x")
        for stage in stage_gate.STAGES:
            with self.subTest(where="home", stage=stage):
                self.assertRefused(self.check(stage), stage_gate.EXIT_SCOPE_STOP)

    def test_no_cast_refuses_every_stage_but_start(self):
        self.assertIsNone(self.check("start", cast=None))
        self.assertRefused(self.check("design", cast=None), stage_gate.EXIT_REFUSED, "run start first")

    def test_an_unknown_stage_is_an_error(self):
        with self.assertRaises(ValueError):
            self.check("review")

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
        self.assertRefused(self.check("design_review"), 3, "round cap reached (2 of 2")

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

    def test_a_live_marker_of_this_process_refuses(self):
        with home_state.holding_live(self.store, "architect", self.workspace.workflow):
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

    def test_approval_turned_off_refuses(self):
        self.loaded = self.configure(design={"require_approval": False})
        self.assertRefused(self.start(), stage_gate.EXIT_REFUSED, approval_mod.APPROVAL_OFF_REFUSAL)
        for value in (True, "auto"):
            with self.subTest(value=value):
                self.loaded = self.configure(design={"require_approval": value})
                self.assertIsNone(self.start())

    def test_a_resolution_problem_refuses(self):
        found = cast_mod.Resolution({}, [], ["review: no available seat"])
        self.assertRefused(self.start(resolution=found), stage_gate.EXIT_REFUSED, "no available seat")


if __name__ == "__main__":
    unittest.main()
