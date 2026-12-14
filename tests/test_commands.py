"""The 2.0 commands through the entry: exits, refusals and the human gate.

P9 (exits 0, 1 and 4, and a stage's 3 or 6 carried through ``jobs wait``),
T2-N1 (``design approve`` is the human's: no note, a multi-line note, a role
environment, a live run; and only its handler records an approval), the
design half of T2-N13 (each refusal runs no seat and leaves ``state.json``
byte-identical), T2-N14 (``triage --design``), T2-N15 (the design round cap
exits 3) and T2-N17 (``start``'s refusals).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import unittest
from typing import List, Set, Tuple
from unittest import mock

from helpers import CliCase, run_cli

from orchestra import approval as approval_mod
from orchestra import config as config_mod
from orchestra import config_paths, execution_tree, home_state, push_guard
from orchestra import jobs as jobs_mod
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


class TestExits(DesignCase):
    """P9."""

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
            ("doctor",),
            ("run", "architect"),
            ("review", "run"),
            ("config", "show"),
            ("units",),
            (),
        ):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.strip())

    def test_triage_without_design_is_refused(self):
        self.start()
        err = self.refused_untouched(2, "triage", "F1", "--status", "rejected")
        self.assertIn("triage --design", err)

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


class TestTheHumanGate(DesignCase):
    """T2-N1: what ``design approve`` refuses before it reads anything else."""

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
    """T2-N1, statically: ``approval.record`` is called from ``stages_design.design_approve`` alone."""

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

    def test_approval_record_has_one_caller(self):
        self.assertEqual(self.callers(), {("stages_design", "design_approve")})


class TestDesignRefusals(DesignCase):
    """T2-N13, the design half: each refusal runs no seat and leaves ``state.json`` as it was."""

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
        entry = self.workspace().read_state()[approval_mod.STAGE]
        self.assertIs(entry["last_revision_reviewed"], False)
        self.assertIn("last_revision_reviewed: false", err)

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
    """T2-N14."""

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
    """T2-N15."""

    def test_the_cap_exits_3(self):
        self.configure(review={"design": {"max_iterations": 1}})
        self.reviewed()
        self.revised()
        err = self.refused_untouched(3, "design", "review")
        self.assertIn("round cap", err)


class TestStartRefusals(CliCase):
    """T2-N17: each exits 2 and writes no cast."""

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


if __name__ == "__main__":
    unittest.main()
