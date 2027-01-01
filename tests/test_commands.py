"""The 2.0 commands through the entry: exits, refusals and the human gate.

Exits 0, 1 and 4, and a stage's 3 or 6 carried through ``jobs wait``; that
``design approve`` is the human's (no note, a multi-line note, a role
environment, a live run; and only its handler records an approval); that each
refusal of the design half runs no seat and leaves ``state.json``
byte-identical; ``triage --design``; the design round cap's exit 3; and
``start``'s refusals.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import unittest
from typing import Any, Dict, List, Optional, Set, Tuple
from unittest import mock

from helpers import CliCase, run_cli

from orchestra import approval as approval_mod
from orchestra import commands, config_paths, execution_tree, home_state, push_guard
from orchestra import config as config_mod
from orchestra import jobs as jobs_mod
from orchestra import questions as questions_mod
from orchestra import workspace as ws

PACKAGE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "orchestra"
)

QUESTION = """## Question
- Topic: Existing orders
- Question: Should orders placed before this change get a channel?
- Why it matters: decides whether the migration needs a backfill step
- Option A: Leave them empty
- Option B: Backfill them as "web"
- Recommended: B -- almost every older order came from the web shop
"""

PLAN = "# Plan\n\n## Goal\nRecord each order's channel.\n\n## Proposed Change\nAdd a column.\n"
REVISED = PLAN + "\n## Files to Modify\n- `orders.py`\n"

FINDING = """## Finding
- Severity: high
- File: plan.md
- Line: n/a
- Category: correctness
- Problem: the plan never says how the column is filled for old orders
- Impact: the migration may leave nulls
- Evidence: Proposed Change
- Recommended fix: name the backfill
"""

NOTE = "Approved: add the channel column."


class DesignCase(CliCase):
    """A started workflow whose seats answer: no questions, :data:`PLAN`, one finding."""

    def setUp(self) -> None:
        super().setUp()
        self.reply("questioner", "No questions.\n")
        self.reply("architect", PLAN)
        self.reply("design_reviewer", FINDING)

    def ok(self, *argv: str) -> str:
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 0, "%s: %s%s" % (argv, out, err))
        return out

    def finding_ids(self) -> List[str]:
        data = ws.read_json(self.workspace().design_review().consolidated_json_path, {}) or {}
        return [str(f["id"]) for f in data.get("findings") or []]

    def reviewed(self) -> List[str]:
        """``start``, ``design``, ``design review``: the plan reviewed once; the finding ids."""
        self.start()
        self.ok("design")
        self.ok("design", "review")
        ids = self.finding_ids()
        self.assertTrue(ids)
        return ids

    def accept_all(self) -> None:
        self.ok("triage", "--design", *self.finding_ids(), "--status", "accepted", "--note", "Name it.")

    def revised(self) -> None:
        """Triage the round and run the architect again on :data:`REVISED`."""
        self.accept_all()
        self.reply("architect", REVISED)
        self.ok("design")

    def design_data(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().design_review().consolidated_json_path, {}) or {}

    def assert_approval(self, reviewed: bool, unreviewed: Optional[str]) -> Dict[str, Any]:
        """``last_revision_reviewed`` and ``unreviewed_round`` in the record and its event; the pin."""
        state = self.workspace().read_state()
        entry = state[approval_mod.STAGE]
        event = [e for e in state["events"] if e.get("stage") == approval_mod.STAGE][-1]
        for where, found in (("entry", entry), ("event", event)):
            with self.subTest(where=where):
                self.assertIs(found["last_revision_reviewed"], reviewed)
                self.assertEqual(found["unreviewed_round"], unreviewed)
        pinned = home_state.gate_digests(home_state.open_store(self.project), self.workspace().workflow)
        self.assertEqual(pinned[approval_mod.STAGE], home_state.digest_of(entry))
        return entry


class TestExits(DesignCase):
    def test_0_and_1(self):
        self.start()
        self.assertEqual(run_cli("questions", "ask")[0], 0)
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "1")
        code, _, err = run_cli("design")
        self.assertEqual(code, 1, err)
        self.assertIn("the architect failed", err)
        self.assertFalse(os.path.exists(self.workspace().plan_path))

    def job(self, **fields) -> str:
        workspace = self.workspace().ensure()
        job = {
            "id": "design-1",
            "stage": "design",
            "started_at": ws.utcnow(),
            "container": workspace.container,
        }
        job.update(fields, workflow=workspace.workflow)
        jobs_mod.write_job(workspace, job)
        return str(job["id"])

    def test_4_while_a_job_runs(self):
        job_id = self.job(status="running", pid=os.getpid())
        code, out, err = run_cli("jobs", "wait", job_id, "--timeout", "0")
        self.assertEqual(code, jobs_mod.EXIT_STILL_RUNNING, out + err)
        self.assertIn("still running", out)

    def test_a_stage_exit_of_3_or_6_is_carried_through(self):
        for stage_exit in (3, 6, 2):
            with self.subTest(stage_exit=stage_exit):
                job_id = self.job(status="failed", finished_at=ws.utcnow(), stage_exit=stage_exit)
                self.assertEqual(run_cli("jobs", "wait", job_id, "--timeout", "0")[0], stage_exit)
        job_id = self.job(status="succeeded", finished_at=ws.utcnow())
        self.assertEqual(run_cli("jobs", "wait", job_id)[0], 0)
        job_id = self.job(status="failed", finished_at=ws.utcnow())
        self.assertEqual(run_cli("jobs", "wait", job_id)[0], 1)

    def test_1x_and_unknown_commands_exit_2(self):
        for argv in (
            ("summary",),
            ("run", "architect"),
            ("review", "run"),
            ("config", "setup"),
            ("units",),
            (),
        ):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.strip())

    def test_code_triage_before_a_code_round_is_refused(self):
        self.start()
        err = self.refused_untouched(2, "triage", "F1", "--status", "rejected")
        self.assertIn("no code round to triage", err)

    def test_json_before_or_after_the_command(self):
        self.start()
        for argv in (("--json", "status"), ("status", "--json")):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["workflow"], self.workspace().workflow)

    def test_the_workflow_option(self):
        self.start()
        code, _, err = run_cli("--workflow", "elsewhere", "status")
        self.assertEqual(code, 2)
        self.assertIn("no workflow", err)

    def test_the_options_of_a_command_survive_its_action(self):
        """An action's parser does not write its defaults over its command's options."""
        self.reviewed()
        self.accept_all()
        for argv in (
            ("design", "--workflow", "elsewhere", "approve", "--note", NOTE),
            ("design", "--workflow", "elsewhere", "review"),
        ):
            with self.subTest(argv=argv):
                err = self.refused_untouched(2, *argv)
                self.assertIn("no cast for workflow elsewhere", err)
        self.assertNotIn(approval_mod.STAGE, self.workspace().read_state())
        out = self.ok("questions", "--workflow", "elsewhere", "show", "--json")
        self.assertEqual(json.loads(out)["workflow"], "elsewhere")
        for argv in (
            ("questions", "--json", "show"),
            ("questions", "show", "--json"),
            ("--json", "questions", "show"),
        ):
            with self.subTest(argv=argv):
                out = self.ok(*argv)
                self.assertEqual(json.loads(out)["workflow"], self.workspace().workflow)
        # Given at both levels, the action's wins.
        code, _, err = run_cli(
            "design", "--workflow", "elsewhere", "approve", "--workflow", "test", "--note", NOTE
        )
        self.assertEqual(code, 0, err)

    def test_detach_before_the_action_is_refused(self):
        self.start()
        err = self.refused_untouched(2, "design", "--detach", "review")
        self.assertIn("--detach goes after `design review`", err)

    def test_jobs_wait_cursor_errors_and_the_next_line(self):
        """``--since`` that cannot be told apart, or names a job not waited for; the "next:" line."""
        first = self.job(id="design-1", status="running", pid=os.getpid())
        second = self.job(id="design-2", status="running", pid=os.getpid())
        code, _, err = run_cli("jobs", "wait", first, second, "--since", "3", "--timeout", "0")
        self.assertEqual(code, 2)
        self.assertIn("give each one's cursor as --since ID=N", err)
        code, _, err = run_cli("jobs", "wait", first, "--since", "%s=1" % second, "--timeout", "0")
        self.assertEqual(code, 2)
        self.assertIn("is not one of the jobs waited for", err)
        code, out, err = run_cli("jobs", "wait", first, second, "--timeout", "0")
        self.assertEqual(code, jobs_mod.EXIT_STILL_RUNNING, out + err)
        self.assertIn("next: jobs wait %s %s" % (first, second), out)

    def test_a_job_output_outside_the_jobs_directory_is_not_read(self):
        """``output_file`` comes from a file a role can write; only the job's own is read."""
        secret = os.path.join(self.tmp, "secret.txt")
        with open(secret, "w", encoding="utf-8") as handle:
            handle.write("TOKEN=hunter2\n")
        planted = self.job(status="succeeded", finished_at=ws.utcnow(), output_file=secret)
        code, out, err = run_cli("jobs", "wait", planted)
        self.assertNotIn("hunter2", out + err)
        self.assertIn("not the job's own output", err)
        self.assertEqual(code, 0)
        code, out, err = run_cli("jobs", "show", planted, "--output")
        self.assertEqual(code, 2)
        self.assertNotIn("hunter2", out + err)
        own = jobs_mod.output_path(self.workspace(), planted)
        ws.write_text(own, "the review\n")
        self.job(status="succeeded", finished_at=ws.utcnow(), output_file=own)
        code, out, _ = run_cli("jobs", "show", planted, "--output")
        self.assertEqual(code, 0)
        self.assertIn("the review", out)
        self.assertIn("the review", run_cli("jobs", "wait", planted)[1])


class TestTheHumanGate(DesignCase):
    """What ``design approve`` refuses before it reads anything else."""

    def setUp(self) -> None:
        super().setUp()
        self.reviewed()
        self.accept_all()

    def test_no_note_and_a_multi_line_note(self):
        for argv in (
            ("design", "approve"),
            ("design", "approve", "--note", "yes\nand more"),
            ("design", "approve", "--note", " "),
        ):
            with self.subTest(argv=argv):
                self.refused_untouched(2, *argv)

    def test_a_role_environment(self):
        self.set_env("GIT_ALLOW_PROTOCOL", push_guard.NO_PROTOCOL)
        err = self.refused_untouched(2, "design", "approve", "--note", NOTE)
        self.assertIn("launched role", err)

    def test_a_live_marker_held_by_a_live_child(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        store = home_state.open_store(self.project)
        os.makedirs(store.live_dir, exist_ok=True)
        marker = {
            "pid": child.pid,
            "started": execution_tree.process_started(child.pid),
            "stage": "architect",
            "workflow": self.workspace().workflow,
        }
        ws.write_json(os.path.join(store.live_dir, "%d.json" % child.pid), marker)
        err = self.refused_untouched(2, "design", "approve", "--note", NOTE)
        self.assertIn("pid %d" % child.pid, err)
        with mock.patch.object(execution_tree, "process_started", return_value=None):
            err = self.refused_untouched(2, "design", "approve", "--note", NOTE)
        self.assertIn("a role run is live", err)
        child.kill()
        child.wait()
        self.ok("design", "approve", "--note", NOTE)


class TestOnlyTheHandlerRecordsAnApproval(unittest.TestCase):
    """Statically: ``approval.record`` is called from ``stages_design``'s two approvals alone: the
    human's ``design_approve``, and ``design_delegate``."""

    def callers(self) -> Set[Tuple[str, str]]:
        found: Set[Tuple[str, str]] = set()
        for name in sorted(os.listdir(PACKAGE_DIR)):
            if not name.endswith(".py"):
                continue
            path = os.path.join(PACKAGE_DIR, name)
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), path)
            aliases = {"approval"} if name == "approval.py" else set()
            direct: Set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name == "approval" and node.module in (None, ""):
                            aliases.add(alias.asname or alias.name)
                        if node.module == "approval" and alias.name == "record":
                            direct.add(alias.asname or alias.name)
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(function):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    by_module = (
                        isinstance(func, ast.Attribute)
                        and func.attr == "record"
                        and isinstance(func.value, ast.Name)
                        and func.value.id in aliases
                    )
                    by_name = isinstance(func, ast.Name) and func.id in direct
                    if by_module or by_name:
                        found.add((name[:-3], function.name))
        return found

    def test_approval_record_has_two_callers(self):
        self.assertEqual(
            self.callers(), {("stages_design", "design_approve"), ("stages_design", "design_delegate")}
        )


class TestDesignRefusals(DesignCase):
    """The design half: each refusal runs no seat and leaves ``state.json`` as it was."""

    def test_questions_record_with_a_malformed_block(self):
        self.start()
        bad = os.path.join(self.tmp, "bad.md")
        with open(bad, "w", encoding="utf-8") as handle:
            handle.write(QUESTION.replace('- Option B: Backfill them as "web"\n', ""))
        err = self.refused_untouched(2, "questions", "record", "--file", bad)
        self.assertIn("nothing recorded", err)

    def test_questions_ask_after_approval(self):
        self.reviewed()
        self.accept_all()
        self.ok("design", "approve", "--note", NOTE)
        err = self.refused_untouched(2, "questions", "ask")
        self.assertIn("approved", err)

    def test_design_with_untriaged_findings(self):
        self.reviewed()
        err = self.refused_untouched(2, "design")
        self.assertIn("triage --design", err)

    def test_approval_before_the_cap_is_refused(self):
        self.reviewed()
        self.revised()
        err = self.refused_untouched(2, "design", "approve", "--note", NOTE)
        self.assertIn("design review", err)

    def test_approval_at_the_final_revision_is_allowed(self):
        self.configure(review={"design": {"max_iterations": 1}})
        self.reviewed()
        self.revised()
        code, out, err = run_cli("design", "approve", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        # The capped revision went unreviewed, but no round of it ran to the end unreviewed.
        self.assert_approval(reviewed=False, unreviewed=None)
        self.assertIn("last_revision_reviewed: false", err)
        self.assertNotIn("no design findings at all", err)

    def test_start_twice(self):
        self.start()
        err = self.refused_untouched(2, "start", "--request", self.request_file)
        self.assertIn("already has", err)

    def test_every_stage_before_start(self):
        for argv in (
            ("questions", "ask"),
            ("design",),
            ("design", "review"),
            ("design", "approve", "--note", NOTE),
        ):
            with self.subTest(argv=argv):
                self.refused_untouched(2, *argv)


class TestTriageDesign(DesignCase):
    def test_the_refused_rows(self):
        ids = self.reviewed()
        rows = (
            (("--status", "accepted"), "needs --note"),
            (("--status", "deferred"), "--status"),
        )
        for extra, words in rows:
            with self.subTest(extra=extra):
                err = self.refused_untouched(2, "triage", "--design", ids[0], *extra)
                self.assertIn(words, err)
        err = self.refused_untouched(2, "triage", "--design", "P1", "--status", "rejected")
        self.assertIn("pre-existing note", err)


class TestTheDesignRoundCap(DesignCase):
    def test_the_cap_exits_3(self):
        self.configure(review={"design": {"max_iterations": 1}})
        self.reviewed()
        self.revised()
        err = self.refused_untouched(3, "design", "review")
        self.assertIn("round cap", err)

    def test_a_revision_answering_only_a_low_finding_is_approved_after_the_cap(self):
        """The last round had nothing blocking; its one revision still reaches an approval."""
        self.configure(review={"design": {"max_iterations": 1}})
        self.reply("design_reviewer", FINDING.replace("Severity: high", "Severity: low"))
        self.reviewed()
        self.revised()
        self.refused_untouched(3, "design", "review")
        code, out, err = run_cli("design", "approve", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIs(self.workspace().read_state()[approval_mod.STAGE]["last_revision_reviewed"], False)

    def repaired_after_the_cap(self, severity: str) -> None:
        """The capped revision's record loses its pin; ``design approve`` runs through and pins anew."""
        self.configure(review={"design": {"max_iterations": 1}})
        self.reply("design_reviewer", FINDING.replace("Severity: high", "Severity: %s" % severity))
        self.reviewed()
        self.revised()
        self.ok("design", "approve", "--note", NOTE)
        store = home_state.open_store(self.project)
        workflow = self.workspace().workflow
        ws.write_json(store.gate_path(workflow), {"schema": 1, "workflow": workflow, "gates": {}})
        self.assertIn("not in the 2.0 home", self.refused_untouched(2, "questions", "ask"))
        again = "Approved again: the %s finding is answered." % severity
        self.ok("design", "approve", "--note", again)
        entry = self.assert_approval(reviewed=False, unreviewed=None)
        self.assertEqual(entry["note"], again)
        self.assertEqual(home_state.gate_problem(store, workflow, approval_mod.STAGE, entry), "")

    def test_an_approved_capped_revision_with_a_blocking_finding_is_repaired(self):
        self.repaired_after_the_cap("high")

    def test_an_approved_capped_revision_with_only_a_low_finding_is_repaired(self):
        self.repaired_after_the_cap("low")


class TestARoundNoSeatReviewed(DesignCase):
    """Every seat failed -- a retry on the same plan, or an approval said to be unreviewed."""

    def failed_round(self) -> None:
        self.start()
        self.ok("design")
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "1")
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 1, out + err)
        os.environ.pop("DEV_ORCHESTRA2_MOCK_FAIL")

    def iteration(self) -> int:
        data = ws.read_json(self.workspace().design_review().consolidated_json_path, {}) or {}
        return int(data.get("iteration") or 0)

    def test_the_round_runs_again_on_the_same_plan_without_a_new_iteration(self):
        self.configure(review={"design": {"max_iterations": 1}})
        self.failed_round()
        self.assertEqual(self.iteration(), 1)
        self.ok("design", "review")
        self.assertEqual(self.iteration(), 1, "a retry is not a new round")
        self.assertTrue(self.finding_ids())
        err = self.refused_untouched(2, "design", "review")
        self.assertIn("already ran on this plan", err)

    def test_the_plan_is_approved_over_it_and_the_report_says_so(self):
        self.failed_round()
        code, out, err = run_cli("design", "approve", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIn("no design findings at all", err)
        entry = self.workspace().read_state()[approval_mod.STAGE]
        self.assertEqual(entry["design_round"], approval_mod.design_round(self.workspace()))
        self.assertEqual(entry["open_findings"], [])
        # The pinned record says no panel saw the plan, not that the last revision was reviewed.
        # And which round went unreviewed, by its id, as the report's own key holds it.
        unreviewed = approval_mod.unreviewed_round(self.design_data())
        self.assertTrue(unreviewed)
        self.assertEqual(entry["design_round"], unreviewed)
        self.assert_approval(reviewed=False, unreviewed=unreviewed)

    def test_a_second_review_while_a_retry_runs_is_refused(self):
        """The meta names the retry's round while the report is still the failed one's."""
        self.failed_round()
        meta_path = self.workspace().design_review().snapshot_meta_path
        ws.write_json(meta_path, dict(ws.read_json(meta_path, {}), round_id="a-retry-still-running"))
        store = home_state.open_store(self.project)
        workspace = self.workspace()
        with home_state.holding_live(
            store, "design_review", workspace.workflow, self.project, workspace.container
        ):
            err = self.refused_untouched(2, "design", "review")
        self.assertIn("no report yet", err)

    def test_a_retry_that_died_runs_again(self):
        """A retry whose reviewers raised wrote its meta and no report; it does not block the plan."""
        from orchestra import review as review_mod
        from orchestra import stage_runner

        self.failed_round()
        with mock.patch.object(stage_runner, "run_reviewers", side_effect=review_mod.ReviewError("no seat")):
            code, out, err = run_cli("design", "review")
        self.assertEqual(code, 2, out + err)
        self.assertNotEqual(
            approval_mod.design_round(self.workspace()), approval_mod.unreviewed_round(self.design_data())
        )
        err = self.refused_untouched(2, "design", "approve", "--note", NOTE)
        self.assertIn("did not finish", err)
        self.ok("design", "review")
        self.assertEqual(self.iteration(), 1, "the round that died cost no iteration")
        self.assertTrue(self.finding_ids())

    def test_a_round_with_one_seat_ok_and_one_failed_is_a_review(self):
        """A partly failed round that one seat reviewed: approved as reviewed, not as unreviewed."""
        self.reviewed()
        self.accept_all()
        data = self.design_data()
        runs = [r for r in data.get("reviewers") or [] if isinstance(r, dict)]
        self.assertTrue(runs)
        data["reviewers"] = [*runs, dict(runs[0], id="a-second-seat", status="failed")]
        ws.write_json(self.workspace().design_review().consolidated_json_path, data)
        self.ok("design", "approve", "--note", NOTE)
        self.assert_approval(reviewed=True, unreviewed=None)


class TestTheRoundTheHandlerRecords(DesignCase):
    """The handler freezes and counts what ``stage_gate.design_round`` read, with no lineage."""

    def test_one_read_for_the_digest_and_the_iteration_and_no_git_lineage(self):
        from orchestra import review as review_mod

        self.start()
        self.ok("design")
        with (
            mock.patch.object(review_mod, "review_lineage", side_effect=AssertionError("a lineage was read")),
            mock.patch.object(
                review_mod, "design_digest", side_effect=AssertionError("the handler hashed the plan itself")
            ),
        ):
            self.ok("design", "review")
        scope = self.workspace().design_review()
        data = ws.read_json(scope.consolidated_json_path, {})
        meta = scope.read_snapshot_meta()
        self.assertEqual(data["lineage"], "")
        self.assertEqual(data["iteration"], 1)
        _plan, _request, digest = review_mod.design_digest(
            scope, scope.plan_path, os.path.join(self.workspace().execution_dir, "request.md")
        )
        self.assertEqual(meta["sha256"], digest)

    def test_the_handler_runs_the_round_the_gate_checked(self):
        """A plan changed between the gate and the handler is not what gets frozen and reviewed."""
        from orchestra import review as review_mod
        from orchestra import stage_gate

        self.configure(review={"design": {"max_iterations": 2}, "context": {"max_chars": 2000}})
        self.start()
        self.ok("design")
        scope = self.workspace().design_review()
        request = os.path.join(self.workspace().execution_dir, "request.md")
        checked_digest = review_mod.design_digest(scope, scope.plan_path, request)[2]
        evaluate = stage_gate.evaluate
        larger = PLAN + "\n## Appendix\n" + "x" * 5000 + "\n"

        def then_the_plan_changes(stage, *args, **kwargs):
            found = evaluate(stage, *args, **kwargs)
            if stage == "design_review":
                ws.write_text(self.workspace().plan_path, larger)
            return found

        with mock.patch.object(stage_gate, "evaluate", then_the_plan_changes):
            self.ok("design", "review")
        meta = scope.read_snapshot_meta()
        self.assertEqual(meta["sha256"], checked_digest)
        self.assertEqual(ws.read_text(scope.snapshot_path), PLAN)
        self.assertEqual(ws.read_json(scope.consolidated_json_path, {})["iteration"], 1)
        # The larger plan is a revision of its own, and its round is refused over max_chars.
        err = self.refused_untouched(3, "design", "review")
        self.assertIn("max_chars", err)


class TestTheApprovalRecord(DesignCase):
    """What ``design approve`` records, over which round, and in which order."""

    def setUp(self) -> None:
        super().setUp()
        self.reviewed()
        self.accept_all()

    def test_a_round_still_running_refuses(self):
        meta_path = self.workspace().design_review().snapshot_meta_path
        meta = ws.read_json(meta_path, {})
        ws.write_json(meta_path, dict(meta, round_id="a-round-still-running"))
        err = self.refused_untouched(2, "design", "approve", "--note", NOTE)
        self.assertIn("has no report yet", err)

    def test_a_reviewed_round_is_recorded_as_reviewed(self):
        """The plain case -- the panel saw this plan, and its round ran with a review."""
        self.ok("design", "approve", "--note", NOTE)
        self.assert_approval(reviewed=True, unreviewed=None)

    def unpin(self) -> None:
        store = home_state.open_store(self.project)
        workflow = self.workspace().workflow
        ws.write_json(store.gate_path(workflow), {"schema": 1, "workflow": workflow, "gates": {}})
        self.assertIn("not in the 2.0 home", self.refused_untouched(2, "design"))

    def test_an_approval_with_open_blocking_findings_is_repaired_by_approving_again(self):
        """Not capped, a blocking finding still open (accepted): the rewrite runs to the end and pins."""
        self.ok("design", "approve", "--note", NOTE)
        entry = self.workspace().read_state()[approval_mod.STAGE]
        self.assertTrue(entry["open_findings"])
        self.unpin()
        self.ok("design", "approve", "--note", NOTE)
        repaired = self.assert_approval(reviewed=True, unreviewed=None)
        self.assertEqual(repaired["open_findings"], entry["open_findings"])

    def test_the_host_session_is_recorded(self):
        self.set_env("CLAUDE_CODE_SESSION_ID", "session-1234")
        self.ok("design", "approve", "--note", NOTE)
        self.assertEqual(self.workspace().read_state()[approval_mod.STAGE]["session_id"], "session-1234")

    def test_a_pin_that_cannot_be_written_records_nothing(self):
        with mock.patch.object(home_state, "record_gate", side_effect=OSError("read-only home")):
            err = self.refused_untouched(2, "design", "approve", "--note", NOTE)
        self.assertIn("could not be pinned", err)
        self.assertNotIn(approval_mod.STAGE, self.workspace().read_state())
        self.ok("design", "approve", "--note", NOTE)

    def test_a_write_cut_short_is_repaired_by_approving_again(self):
        """A pin with no record (died between the writes): later stages refuse, approving again repairs."""
        store = home_state.open_store(self.project)
        workflow = self.workspace().workflow
        with mock.patch.object(ws.Workspace, "write_state", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                run_cli("design", "approve", "--note", NOTE)
        self.assertNotIn(approval_mod.STAGE, self.workspace().read_state())
        self.assertIn(approval_mod.STAGE, home_state.gate_digests(store, workflow))
        err = self.refused_untouched(2, "questions", "ask")
        self.assertIn("gate record edited", err)
        self.ok("design", "approve", "--note", NOTE)
        state = self.workspace().read_state()
        self.assertEqual(
            home_state.gate_problem(store, workflow, approval_mod.STAGE, state[approval_mod.STAGE]), ""
        )
        # And a record with no pin (the home's file lost or edited) is repaired the same way.
        ws.write_json(store.gate_path(workflow), {"schema": 1, "workflow": workflow, "gates": {}})
        err = self.refused_untouched(2, "design")
        self.assertIn("not in the 2.0 home", err)
        self.ok("design", "approve", "--note", NOTE)
        state = self.workspace().read_state()
        self.assertEqual(
            home_state.gate_problem(store, workflow, approval_mod.STAGE, state[approval_mod.STAGE]), ""
        )


class TestQuestionsCommands(DesignCase):
    """``questions answer``, ``record`` and ``show`` through the CLI."""

    TWO = (
        QUESTION
        + "\n"
        + QUESTION.replace("Existing orders", "Refunds").replace(
            "Should orders placed before this change get a channel?", "Do refunds keep the channel?"
        )
    )

    def setUp(self) -> None:
        super().setUp()
        self.start()

    def record(self, text: str, *extra: str) -> Tuple[int, str, str]:
        path = os.path.join(self.tmp, "blocks.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return run_cli("questions", "record", "--file", path, *extra)

    def test_the_first_plan_waits_for_the_round_the_setting_asks_for(self):
        for mode in (True, "grill"):
            with self.subTest(mode=mode):
                self.configure(design={"ask_questions": mode, "max_question_rounds": 2})
                self.assertIn("run `questions ask` first", self.refused_untouched(2, "design"))
        self.assertEqual(run_cli("questions", "ask")[0], 0)
        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)

    def test_each_refused_answer(self):
        self.assertEqual(self.record(self.TWO)[0], 6)
        rows = (
            (("Q1",), "exactly one of"),
            (("Q1", "--option", "A", "--text", "Leave them."), "exactly one of"),
            (("Q1", "--option", "A", "--delegate"), "exactly one of"),
            (("Q1", "Q2", "--option", "A"), "several ids take --delegate only"),
            (("Q1", "--text", "  "), "--text is empty"),
            (("Q9", "--option", "A"), "no question Q9"),
            (("Q1", "--option", "Z"), "offers no option Z"),
        )
        for extra, words in rows:
            with self.subTest(extra=extra):
                err = self.refused_untouched(2, "questions", "answer", *extra)
                self.assertIn(words, err)

    def test_open_questions_exit_6_until_the_last_answer(self):
        self.assertEqual(self.record(self.TWO)[0], 6)
        code, out, _ = run_cli("questions", "answer", "Q1", "--option", "B")
        self.assertEqual(code, 6)
        self.assertIn("still open: Q2", out)
        self.assertEqual(run_cli("questions", "answer", "Q2", "--text", "Yes, keep it.")[0], 0)

    def test_a_given_answer_is_changed_only_with_revise(self):
        self.assertEqual(self.record(QUESTION)[0], 6)
        self.ok("questions", "answer", "Q1", "--option", "A")
        self.refused_untouched(2, "questions", "answer", "Q1", "--option", "B")
        self.ok("questions", "answer", "Q1", "--option", "B", "--revise")
        data = questions_mod.read(self.workspace().read_state())
        self.assertEqual(data["questions"][0]["answer"]["kind"], "option")
        self.assertIn("web", data["questions"][0]["answer"]["text"])

    def test_several_ids_are_delegated_together(self):
        self.assertEqual(self.record(self.TWO)[0], 6)
        self.ok("questions", "answer", "Q1", "Q2", "--delegate", "--text", "You decide both.")
        self.assertEqual(questions_mod.open_ids(questions_mod.read(self.workspace().read_state())), [])

    def test_show_open_as_json(self):
        self.assertEqual(self.record(self.TWO)[0], 6)
        self.assertEqual(run_cli("questions", "answer", "Q1", "--option", "A")[0], 6)
        shown = json.loads(self.ok("questions", "show", "--open", "--json"))
        self.assertEqual([q["id"] for q in shown["questions"]], ["Q2"])
        self.assertEqual(shown["workflow"], self.workspace().workflow)
        text = self.ok("questions", "show")
        self.assertIn("Q1 [answered]", text)
        self.assertIn("Q2 [open]", text)

    def test_an_architect_round_with_no_questions_and_stdin(self):
        code, out, err = self.record("No questions.\n", "--by", "architect")
        self.assertEqual(code, 0, out + err)
        self.assertIn("recorded architect round 1 with no questions", out)
        with mock.patch.object(sys, "stdin", io.StringIO(QUESTION)):
            code, out, err = run_cli("questions", "record", "--file", "-")
        self.assertEqual(code, 6, out + err)
        self.assertIn("recorded Q1", out)

    def test_a_stopped_workflow_exits_10_whatever_the_arguments(self):
        """The gate is asked before the arguments are."""
        store = home_state.open_store(self.project)
        home_state.record_stop(store, home_state.STOP_KINDS[0], self.workspace().workflow, "x")
        self.refused_untouched(10, "questions", "answer", "Q1")


class TestStageFailures(DesignCase):
    """The failure exits of ``questions ask`` and ``design``."""

    def setUp(self) -> None:
        super().setUp()
        self.start()

    def test_an_unreadable_questioner_reply_is_kept_and_nothing_recorded(self):
        self.reply("questioner", QUESTION.replace('- Option B: Backfill them as "web"\n', ""))
        code, out, err = run_cli("questions", "ask")
        self.assertEqual(code, 1, out + err)
        kept = os.path.join(self.workspace().execution_dir, "questions-reply.md")
        self.assertTrue(os.path.isfile(kept))
        self.assertIn("questions record --by architect --file", err)
        self.assertEqual(questions_mod.read(self.workspace().read_state())["questions"], [])
        self.assertEqual(questions_mod.architect_rounds(questions_mod.read(self.workspace().read_state())), 0)

    def test_a_spent_questions_budget_exits_3_and_runs_nothing(self):
        self.configure(budgets={"architect_questions": 0})
        err = self.refused_untouched(3, "questions", "ask")
        self.assertIn("budget spent", err)

    def test_a_spent_architect_budget_exits_3_and_runs_nothing(self):
        self.configure(budgets={"architect": 0})
        err = self.refused_untouched(3, "design")
        self.assertIn("budget spent", err)

    def test_the_round_cap_met_under_the_lock_exits_2(self):
        """Another ``questions record`` took the last round between the gate and the record."""
        self.configure(design={"max_question_rounds": 1})
        self.reply("questioner", QUESTION)
        with mock.patch.object(questions_mod, "record", side_effect=questions_mod.RoundCapReached(1)):
            code, out, err = run_cli("questions", "ask")
        self.assertEqual(code, 2, out + err)
        self.assertIn("round cap reached (1 of 1", err)
        self.assertEqual(questions_mod.read(self.workspace().read_state())["questions"], [])


class TestStartRefusals(CliCase):
    """Each exits 2 and writes no cast."""

    def refused(self, *words: str) -> None:
        err = self.refused_untouched(2, "start", "--request", self.request_file)
        for word in words:
            self.assertIn(word, err)
        self.assertFalse(os.path.exists(os.path.join(self.workspace().dir, "cast.json")))

    def test_no_global_test_command_names_the_ignored_project_one(self):
        self.configure(tests={"commands": []})
        project = config_paths.project_config_path(self.project)
        config_mod.write_config_file(project, {"tests": {"commands": [["make", "test"]]}}, "project")
        self.refused("no tests.commands in the global config", "is ignored")

    def test_a_codex_implementer_with_danger_full_access(self):
        loose = {"provider": "codex", "options": {"sandbox": "danger-full-access"}}
        self.configure(drop=("implementer",), implementer=loose)
        self.refused("options.sandbox 'danger-full-access' is refused for a writing role")

    def test_no_reviewer(self):
        self.configure(drop=("design_reviewer", "code_reviewer"))
        self.refused("cannot be resolved")

    def test_a_request_file_that_is_not_there(self):
        for missing in (os.path.join(self.tmp, "missing.md"), self.tmp):
            with self.subTest(missing=missing):
                err = self.refused_untouched(2, "start", "--request", missing)
                self.assertIn("request file does not exist", err)
                self.assertFalse(os.path.exists(os.path.join(self.workspace().dir, "cast.json")))


class TestStart(CliCase):
    """The request from stdin, and what ``start --json`` prints."""

    def test_the_request_from_stdin_as_json(self):
        with mock.patch.object(sys, "stdin", io.StringIO(self.REQUEST)):
            code, out, err = run_cli("start", "--request", "-", "--json")
        self.assertEqual(code, 0, out + err)
        data = json.loads(out)
        self.assertEqual(
            set(data),
            {
                "workflow",
                "cast",
                "casting",
                "bench_refused",
                "design_review",
                "digests",
                "warnings",
                "seats",
                "task",
                "fallback_allow",
                "replaced",
            },
        )
        # Every seat is on mock, so mock is the only vendor and no seat was replaced.
        self.assertEqual((data["fallback_allow"], data["replaced"]), (["mock"], []))
        self.assertEqual(data["task"]["task"], "workflow:" + self.workspace().workflow)
        self.assertEqual(data["workflow"], self.workspace().workflow)
        self.assertEqual(set(data["digests"]), {"cast.json", "test-commands.json"})
        self.assertEqual(
            list(data["seats"]),
            ["questions", "design", "design_review", "implement", "review", "fix", "fix_check"],
        )
        with open(os.path.join(self.workspace().execution_dir, "request.md"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), self.REQUEST)


# --------------------------------------------------------------------------- what the messages name

#: Programs a message may name between backticks besides this tool.
OTHER_PROGRAMS = ("codex", "agy")


def _literals(path: str) -> List[Tuple[int, str]]:
    """Every string literal of a module that is no docstring, with its line."""
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    bare = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in bare
    ]


def unknown_command(span: str) -> str:
    """Why ``span``, the text between two backticks, is a command 2.0 lacks; "" when it is not.

    Judged only when it reads as a command: two words or more, the first in
    lower case. One word alone may be a key or a file.
    """
    words = re.sub(r"^(%s|dev-orchestra2) ", "", span).split()
    if len(words) < 2 or not re.fullmatch(r"[a-z][a-z-]*", words[0]) or words[0] in OTHER_PROGRAMS:
        return ""
    parser: argparse.ArgumentParser = commands.build_parser()
    for place, word in enumerate(words):
        subs = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        if word.startswith("--"):
            if word.partition("=")[0] not in parser._option_string_actions:
                return "no option %s" % word
        elif subs and word in subs[0].choices:
            parser = subs[0].choices[word]
        elif subs and re.fullmatch(r"[a-z][a-z-]*", word) and not words[place - 1].startswith("--"):
            return "no command %s" % word
    return ""


class TestCommandsNamedInMessages(unittest.TestCase):
    """A message that names a command between backticks names one the parser has."""

    def test_every_named_command_exists(self):
        wrong = []
        for directory, _, names in os.walk(PACKAGE_DIR):
            for name in sorted(names):
                if name.endswith(".py"):
                    path = os.path.join(directory, name)
                    for line, text in _literals(path):
                        for span in re.findall(r"`([^`\n]+)`", text):
                            why = unknown_command(span)
                            if why:
                                where = os.path.relpath(path, PACKAGE_DIR)
                                wrong.append("%s:%d `%s`: %s" % (where, line, span, why))
        self.assertEqual(wrong, [])

    def test_what_it_catches(self):
        for span in (
            "review triage <id>",
            "units merge",
            "%s design questions answer",
            "design approve --force",
        ):
            with self.subTest(span=span):
                self.assertNotEqual(unknown_command(span), "")
        for span in (
            "triage <ID> --status duplicate",
            "jobs cancel %s",
            "%s questions answer",
            "codex login",
        ):
            with self.subTest(span=span):
                self.assertEqual(unknown_command(span), "")


if __name__ == "__main__":
    unittest.main()
