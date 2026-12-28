"""The mock end-to-end test: one task through every stage (T2 plan, section 8).

A temp repository with ``lib.py`` and ``test_lib.py``, a temp
``DEV_ORCHESTRA2_HOME`` whose global configuration puts every seat on
``mock`` and freezes ``[sys.executable, "-m", "unittest", "-q"]`` as the test
command, and sixteen commands run as a user types them. Each step points
``DEV_ORCHESTRA2_MOCK_DIR`` at its own ``tests/fixtures/pipeline/<step>/``,
so what each seat answers -- and what a writing seat edits, under
``verified.probing()`` -- is read from a file a reviewer can open. Paths are
compared after ``realpath`` (macOS's ``/private/var``, Windows' 8.3 names).

It is the clean side of the guarded runs: a whole pipeline must pass with no
scope stop, so a check that stops a clean run would fail here first.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import types
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from helpers import CliCase, fixture_path, has_git, mock_writing, refused_cli_launches, run_cli

from orchestra import acceptance as acceptance_mod
from orchestra import approval as approval_mod
from orchestra import cast as cast_mod
from orchestra import (
    casting,
    home_state,
    pipeline,
    prompts,
    stage_context,
    stage_gate,
    status,
    worker,
    worktrees,
)
from orchestra import jobs as jobs_mod
from orchestra import questions as questions_mod
from orchestra import workspace as ws
from orchestra.providers import get_provider

#: The test command ``start`` freezes: this interpreter, so it runs on every OS.
TEST_COMMAND = [sys.executable, "-m", "unittest", "-q"]

LIB = 'def greet(name):\n    return "Hello " + name\n'
TEST_LIB = (
    "import unittest\n\nfrom lib import greet\n\n\nclass GreetTest(unittest.TestCase):\n"
    "    def test_greet(self):\n"
    '        self.assertEqual(greet("Ada"), "Hello Ada")\n\n\n'
    'if __name__ == "__main__":\n    unittest.main()\n'
)

REQUEST = "greet() should end its greeting with an exclamation mark.\n"
APPROVE_NOTE = "Approved: greet ends with an exclamation mark."
ACCEPT_NOTE = "Accepted after the second review."


def real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def step_dir(step: str) -> str:
    """``tests/fixtures/pipeline/<step>/``: the replies and edits of one step's seats."""
    return fixture_path("pipeline", step)


class TestPipelineEndToEnd(CliCase):
    """Section 8's sixteen steps, in one test: each depends on the one before."""

    REQUEST = REQUEST

    def setUp(self) -> None:
        super().setUp()
        if not has_git():
            self.skipTest("git is required")
        self.assertEqual(os.path.commonpath([real(home_state.home_dir()), real(self.tmp)]), real(self.tmp))
        # ``fix`` brings its change back as a checkout would (``git cat-file
        # --filters``), so a machine's ``core.autocrlf`` would turn the fixer's
        # LF into CRLF. Pinned here, so "the fixed file's exact content" means
        # the same bytes on every OS and every developer's git.
        self.git("config", "core.autocrlf", "false")
        self.write(".gitignore", "__pycache__/\n")
        self.write("lib.py", LIB)
        self.write("test_lib.py", TEST_LIB)
        self.commit_all("base")
        self.configure(tests={"commands": [TEST_COMMAND]})
        self.prompts: List[Tuple[Optional[str], str, str]] = []
        provider_class = type(get_provider("mock"))
        real_run = provider_class.run
        sent = self.prompts

        def run(provider: Any, prompt: str, mode: str, cwd: str, *args: Any, **kwargs: Any) -> Any:
            sent.append((kwargs.get("role"), prompt, cwd))
            return real_run(provider, prompt, mode, cwd, *args, **kwargs)

        patcher = mock.patch.object(provider_class, "run", run)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- helpers ----------------------------------------------------------

    def step(self, name: str, *argv: str, expected: int = 0, writing: bool = False) -> Tuple[str, str]:
        """Run ``argv`` with the mock reading ``tests/fixtures/pipeline/<name>/``; assert its exit."""
        os.environ["DEV_ORCHESTRA2_MOCK_DIR"] = step_dir(name)
        if writing:
            with mock_writing():
                code, out, err = run_cli(*argv)
        else:
            code, out, err = run_cli(*argv)
        self.assertEqual(code, expected, "step %s %s: %s%s" % (name, argv, out, err))
        return out, err

    def state(self) -> Dict[str, Any]:
        return self.workspace().read_state()

    def events(self, stage: str) -> List[Dict[str, Any]]:
        return [e for e in self.state().get("events") or [] if e.get("stage") == stage]

    def roles_run(self, since: int = 0) -> List[str]:
        return [str(line.get("role")) for line in self.traced()[since:]]

    def file_text(self, relative: str) -> str:
        with open(os.path.join(self.project, relative), encoding="utf-8", newline="") as handle:
            return handle.read()

    def edits_text(self, step: str, role: str, relative: str) -> str:
        with open(os.path.join(step_dir(step), "%s.edits.json" % role), encoding="utf-8") as handle:
            return json.load(handle)["files"][relative]

    def current_tree(self) -> str:
        written = ws.write_tree_or_error(self.project)
        self.assertTrue(written.tree, written.error)
        return str(written.tree)

    def code_report(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().consolidated_json_path, {}) or {}

    def assert_next(self, command: str, code: int, allowed: List[Any]) -> None:
        """``next.json`` names ``command`` at ``code`` and proposes ``allowed`` (names, or (name, args))."""
        found = ws.read_json(self.workspace().next_path, None)
        self.assertIsInstance(found, dict, "no next.json after %s" % command)
        issued = found["issued_by"]
        self.assertEqual((issued["command"], issued["exit"], issued["job"]), (command, code, None))
        shown = [
            (entry["command"], entry["args"]) if "args" in entry else entry["command"]
            for entry in found["allowed"]
        ]
        self.assertEqual(shown, allowed, found)
        self.assert_proposals_allowed(found["allowed"])

    def assert_proposals_allowed(self, allowed: List[Dict[str, Any]]) -> None:
        """T3 P10's property: the gate lets every proposed command run now (``stage_gate.check``)."""
        ctx = stage_context.open_context(self.project)
        store = stage_context.store_of(ctx)
        cast = cast_mod.load(ctx.workspace, store)
        for entry in allowed:
            args: Dict[str, Any] = dict(entry.get("args") or {})
            if entry["command"] in ("triage", "triage --design"):
                args["status"] = "rejected"
            if entry.get("gate"):
                args["note"] = "Proposed, and checked against the gate."
            row = pipeline.by_command(entry["command"]).gate
            assert row is not None
            refusal = stage_gate.check(row, ctx.workspace, cast, ctx.loaded, store, args)
            self.assertIsNone(refusal, "%s was proposed but the gate refuses it" % entry["command"])

    def records_of(self, name: str) -> List[Dict[str, Any]]:
        path = os.path.join(self.workspace().dir, name)
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    # -- the pipeline -----------------------------------------------------

    def test_every_stage_in_order(self):
        # The guard's record is the process's: only what this test adds counts.
        refused_before = len(refused_cli_launches())
        workspace = self.workspace()
        store = home_state.open_store(self.project)
        self.assertEqual(real(store.home), real(self.config_home))

        # 1. start
        _out, err = self.step("01-start", "start", "--request", self.request_file, "--task", "1")
        link = ws.read_json(os.path.join(workspace.dir, "task.json"), {}) or {}
        self.assertEqual((link["task"], link["kind"]), ("1", "initial"))
        cast = cast_mod.load(workspace, store)
        self.assertEqual(sorted(cast["stages"]), sorted(cast_mod.STAGES))
        self.assertEqual(len(cast["stages"]), 7)
        seats = [seat for stage in cast_mod.STAGES for seat in cast_mod.seats(cast, stage)]
        self.assertTrue(seats)
        self.assertEqual({seat["source"] for seat in seats}, {"default"})
        # T5: every code round has a callers seat.
        self.assertEqual(
            [seat.get("name") for seat in cast_mod.seats(cast, "review")], ["correctness", "callers", "tests"]
        )
        for stage in ("design_review", "review"):
            vendor = cast_mod.seats(cast, stage)[0]["vendor"]
            self.assertEqual(vendor["diversity"], "lost")
            self.assertEqual(vendor["note"], "only mock is available")
        self.assertIn("diversity lost", err)
        digests = home_state.workflow_digests(store, workspace.workflow) or {}
        self.assertEqual(digests[cast_mod.FILE], home_state.file_sha256(cast_mod.cast_path(workspace)))
        self.assert_next("start", 0, ["questions ask", "questions record", "design"])

        # 2. questions ask: the questioner asks, and the stage waits for the human
        self.step("02-questions-ask", "questions", "ask", expected=6)
        self.assertEqual(self.roles_run(), ["questioner"])
        recorded = questions_mod.read(self.state())
        self.assertEqual([q["id"] for q in recorded["questions"]], ["Q1"])
        self.assert_next("questions ask", 6, [("questions answer", {"ids": ["Q1"]}), "questions record"])

        # 3. questions answer
        self.step("03-questions-answer", "questions", "answer", "Q1", "--text", "An exclamation mark.")
        self.assert_next("questions answer", 0, ["design"])

        # 4. design: the plan is the architect's reply, byte for byte
        self.step("04-design", "design")
        self.assert_next("design", 0, ["design review"])
        with open(os.path.join(step_dir("04-design"), "architect.txt"), "rb") as handle:
            architect = handle.read()
        with open(workspace.plan_path, "rb") as handle:
            self.assertEqual(handle.read(), architect)
        # T6: the casting judge is asked before the architect and on its plan, outside the repository.
        self.assertEqual(
            [role for role, _, _ in self.prompts[-3:]], ["judge_cast", "architect", "judge_cast"]
        )
        for _role, _prompt, where in (self.prompts[-3], self.prompts[-1]):
            self.assertNotEqual(real(where), real(self.project))
        points = cast_mod.load(workspace, store)["judge_points"]
        self.assertEqual(
            [(points[p]["status"], points[p]["risk"]) for p in casting.JUDGED], [("ok", "low")] * 2
        )
        _role, prompt, _cwd = self.prompts[-2]
        self.assertTrue(prompt.startswith(prompts.preamble("architect")), prompt[:300])

        # 5. design review: one run per design-review seat
        mark = len(self.traced())
        self.step("05-design-review", "design", "review")
        self.assertEqual(self.roles_run(mark), ["design_reviewer", "design_reviewer"])
        design = ws.read_json(workspace.design_review().consolidated_json_path, {}) or {}
        self.assertEqual([f["id"] for f in design["findings"]], ["F1"])
        self.assert_next("design review", 0, [("triage --design", {"ids": ["F1"]})])

        # 6. triage --design
        self.step(
            "06-triage-design", "triage", "--design", "F1", "--status", "rejected", "--note", "No callers."
        )
        self.assert_next("triage --design", 0, ["design delegate", "design"])

        # 7. design approve, which the human may give at level C too: the 6.0 fields,
        # the note verbatim, the pin in the home
        self.step("07-design-approve", "design", "approve", "--note", APPROVE_NOTE)
        self.assert_next("design approve", 0, ["implement"])
        approval = self.state()[approval_mod.STAGE]
        self.assertEqual(approval["note"], APPROVE_NOTE)
        self.assertEqual(approval["confirmed_by"], "human")
        self.assertEqual(approval["gate_basis"], approval_mod.GATE_BASIS)
        self.assertIn("session_id", approval)
        self.assertIs(approval["last_revision_reviewed"], True)
        self.assertIsNone(approval["unreviewed_round"])
        pinned = home_state.gate_digests(store, workspace.workflow) or {}
        self.assertEqual(pinned[approval_mod.STAGE], home_state.digest_of(approval))

        # 8. implement, in place: the exact text, no stop, no marker left
        self.step("08-implement", "implement", writing=True)
        self.assertEqual(self.file_text("lib.py"), self.edits_text("08-implement", "implementer", "lib.py"))
        self.assertIsNone(home_state.read_stop(store))
        self.assertNotIn("scope_stop", self.state())
        self.assertEqual(home_state.live_markers(store), [])
        implemented = self.events("implementer")[-1]
        self.assertEqual(implemented["status"], "ok")
        # T4: the report's ## Conflicts is kept with the event, and shown at accept.
        self.assertIn("Followed the plan.", implemented["report_conflicts"])
        self.assertNotIn("conflicts_reminded", implemented)
        self.assert_next("implement", 0, ["test"])

        # 9. test: guarded, on the tree as it is
        self.step("09-test", "test")
        tested = self.events("test")[-1]
        self.assertEqual(tested["status"], "ok")
        self.assertEqual(tested["tree"], self.current_tree())
        self.assertIs(tested["guarded"], True)
        self.assert_next("test", 0, ["review"])

        # 10. review: the tested tree kept, F1, each seat launched as code_reviewer
        mark = len(self.traced())
        self.step("10-review", "review")
        meta = ws.read_json(workspace.snapshot_meta_path, {}) or {}
        self.assertEqual(meta.get("tested_tree"), tested["tree"])
        self.assertEqual(set(self.roles_run(mark)), {"code_reviewer"})
        self.assertEqual(len(self.roles_run(mark)), len(cast_mod.seats(cast, "review")))
        self.assertEqual([f["id"] for f in self.code_report()["findings"]], ["F1"])
        # T5: the callers scope of this round was frozen beside its snapshot.
        scope = ws.read_json(workspace.scope_path, {}) or {}
        self.assertEqual((scope["status"], scope["sha256"]), ("ok", meta["sha256"]))
        self.assert_next("review", 0, [("triage", {"ids": ["F1"]})])

        # 11. triage
        # T4: the finding cites lib.py; its test is allowed by --scope.
        self.step(
            "11-triage",
            "triage",
            "F1",
            "--status",
            "accepted",
            "--note",
            "Add the comma.",
            "--scope",
            "lib.py",
            "--scope",
            "test_lib.py",
        )
        self.assert_next("triage", 0, ["fix"])

        # 12. fix, in its own worktree, brought back: the generated brief, then the fix check
        # (a fixer that leaves its allowed set is test_fix_handoff's: that needs the human).
        mark = len(self.traced())
        self.step("12-fix", "fix", writing=True)
        self.assertEqual(self.roles_run(mark), ["fixer", "fix_checker"])
        self.assert_next("fix", 0, ["test"])
        self.assertEqual(self.file_text("lib.py"), self.edits_text("12-fix", "fixer", "lib.py"))
        self.assertEqual(self.file_text("test_lib.py"), self.edits_text("12-fix", "fixer", "test_lib.py"))
        fixed = self.events("review_fixer")[-1]
        self.assertEqual((fixed["status"], fixed["findings"]), ("ok", ["F1"]))
        self.assertNotIn("scope_exceeded", fixed)
        # T5: the checker ran in the user's tree and found F1 fixed; no stop.
        check = ws.read_json(os.path.join(workspace.execution_dir, "fix", "r1", "fix-check.json"), {}) or {}
        self.assertEqual((check["status"], check["stop"]), ("ok", None))
        self.assertEqual([(v["finding"], v["answer"]) for v in check["verdicts"]], [("F1", "fixed")])
        self.assertEqual(real(check["cwd"]), real(self.project))
        self.assertNotIn("fix_stop", self.state())
        brief = ws.read_text(os.path.join(workspace.dir, "handoffs", "fix.md"))
        self.assertIn("```text\nAdd the comma.\n```", brief)
        self.assertIn("- `test_lib.py` (--scope)", brief)
        self.assertTrue(home_state.instructions_digest(store, workspace.workflow))
        container = worktrees.units_dir(self.project)
        self.assertEqual(os.listdir(container) if os.path.isdir(container) else [], [])

        # 13. test again: a re-test, on the new tree
        self.step("13-test", "test")
        retested = self.events("re-test")[-1]
        self.assertEqual(retested["status"], "ok")
        self.assertEqual(retested["tree"], self.current_tree())
        self.assertNotEqual(retested["tree"], tested["tree"])
        self.assert_next("test", 0, ["review"])

        # 14. review again: round 2, no findings
        self.step("14-review", "review")
        report = self.code_report()
        self.assertEqual(report["iteration"], 2)
        self.assertEqual(report["findings"], [])
        self.assertEqual(self.events("review")[-1]["tested_tree"], retested["tree"])
        # Round 2 reviewed the fix only: the whole change's round is what comes next.
        self.assert_next("review", 0, ["review"])
        # With review.whole_change_recheck on, accept is refused until the
        # whole change has its clean round; the refusal leaves next.json as it was.
        with open(workspace.next_path, "rb") as handle:
            next_before = handle.read()
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_DIR": step_dir("14-review")}):
            self.assertIn("whole_change_recheck", self.refused_untouched(2, "accept", "--note", ACCEPT_NOTE))
        with open(workspace.next_path, "rb") as handle:
            self.assertEqual(handle.read(), next_before)
        self.step("14-review", "review")
        report = self.code_report()
        self.assertEqual(report["snapshot"]["scope"], "whole")
        self.assertEqual(report["findings"], [])
        self.assert_next("review", 0, ["accept"])

        # 15. accept: the tree reviewed and tested; the lost diversity said
        _out, err = self.step("15-accept", "accept", "--note", ACCEPT_NOTE)
        self.assert_next("accept", 0, [])
        accepted = self.state()[acceptance_mod.STAGE]
        self.assertEqual(accepted["note"], ACCEPT_NOTE)
        self.assertEqual(accepted["tree"], retested["tree"])
        self.assertEqual(accepted["tree"], self.events("review")[-1]["tested_tree"])
        self.assertEqual(accepted["tree"], self.current_tree())
        self.assertIn("diversity lost", err)
        self.assertIn("note: the implementer named conflicts at", err)
        self.assertIn("note:   The request asked for a period", err)
        # The tests ran on the tree that was checked, so accept says nothing of it.
        self.assertNotIn("of another tree", err)
        shown_text, _err = self.step("15-accept", "status")
        self.assertIn("fix check: round 1, ok", shown_text)
        self.assertNotIn("of another tree", shown_text)

        # 16. status --json: every stage done, both correctness seats' lost diversity shown
        out, _err = self.step("16-status", "status", "--json")
        shown = json.loads(out)
        # Every stage ran and ended well; the two human gates record their own word.
        gates = {approval_mod.STAGE: "approved", acceptance_mod.STAGE: "accepted"}
        self.assertEqual(shown["done"], {stage: gates.get(stage, "ok") for stage in status.SHOWN_STAGES})
        self.assertEqual(
            shown["diversity_notes"],
            [
                "design_review correctness: diversity lost (only mock is available)",
                "review correctness: diversity lost (only mock is available)",
            ],
        )
        self.assertEqual((shown["fix_check"]["status"], shown["fix_check"]["tree_matches"]), ("ok", True))
        self.assertIsNone(shown["fix_stop"])
        self.assertEqual(shown["scope"]["status"], "ok")
        self.assertIsNone(shown["scope_stop"])
        self.assertEqual(shown["live_runs"], [])
        # The records (T3): every step followed the proposal, so nothing is counted; the
        # chain verifies; the three human gates that ran each left their approvals line.
        self.assertEqual(self.records_of("interventions.jsonl"), [])
        self.assertEqual(shown["records"]["interventions"]["total"], 0)
        self.assertIs(shown["records"]["verified"], True)
        self.assertEqual(shown["next"], {"issued_by": shown["next"]["issued_by"], "allowed": []})
        approvals = self.records_of("approvals.jsonl")
        self.assertEqual(
            [(line["gate"], line["note"]) for line in approvals],
            [
                ("questions_answer", "An exclamation mark."),
                ("design_approve", APPROVE_NOTE),
                ("accept", ACCEPT_NOTE),
            ],
        )
        self.assertEqual(approvals[0]["answer"], {"ids": ["Q1"], "kind": "text", "revise": False})
        self.assertIsNone(approvals[0]["pin"])
        self.assertEqual(approvals[1]["pin"], pinned[approval_mod.STAGE])
        self.assertEqual(approvals[2]["tree"], accepted["tree"])
        self.assertEqual(
            approvals[2]["pin"],
            (home_state.gate_digests(store, workspace.workflow) or {})[acceptance_mod.STAGE],
        )
        self.assertTrue(all(line["confirmed_by"] == "human" for line in approvals))
        # 17. doctor finds nothing wrong, and report metrics shows task 1 accepted
        # (its change is not committed, so not merged) with no intervention.
        code, out, err = run_cli("doctor")
        self.assertEqual(code, 0, out + err)
        code, out, err = run_cli("report", "metrics", "--json")
        self.assertEqual(code, 0, err)
        tasks = json.loads(out)["tasks"]
        self.assertEqual([(t["task"], t["state"]) for t in tasks], [("1", "accepted")])
        self.assertEqual(tasks[0]["interventions"]["total"], 0)
        self.assertIs(tasks[0]["interventions_verified"], True)
        self.assertEqual(self.records_of("interventions.jsonl"), [])
        # No real provider CLI was started (the guard refuses and records any attempt).
        self.assertEqual(refused_cli_launches()[refused_before:], [])

    def test_a_detached_design_recasts_and_the_review_runs_the_new_cast(self):
        """T6: the worker re-pins the cast to fit the plan, and the next stage takes it as its own."""
        store = home_state.open_store(self.project)
        self.reply("architect", "# Plan\n\n## Files to Modify\n- `auth.py`\n")
        self.reply("design_reviewer", "NO_FINDINGS\n")
        self.start()
        started = cast_mod.load(self.workspace(), store)
        self.assertIsNone(casting.seat_of(started, "design_review", "security"))

        spawned: List[List[str]] = []

        def spawn(command: List[str], **_: Any) -> Any:
            spawned.append(command)
            return types.SimpleNamespace(pid=os.getpid())

        stand_in = types.SimpleNamespace(Popen=spawn, DEVNULL=jobs_mod.subprocess.DEVNULL)
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            code, out, err = run_cli("design", "--detach")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(spawned), 1)
        (job,) = jobs_mod.list_jobs(self.workspace())
        said = io.StringIO()
        with (
            contextlib.redirect_stderr(said),
            mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
            mock.patch.dict(os.environ),
        ):
            self.assertEqual(worker.main(list(job["command"]), root=self.project), 0, said.getvalue())

        recast = cast_mod.load(self.workspace(), store)
        self.assertNotEqual(cast_mod.sha_of(recast), cast_mod.sha_of(started))
        seat = casting.seat_of(recast, "design_review", "security")
        assert seat is not None
        self.assertIs(seat["required"], True)
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 0, out + err)
        event = self.events("design_review")[-1]
        self.assertIn("mock-security", [run["id"] for run in event["reviewers"]])
        self.assertEqual(event["cast_sha256"], cast_mod.sha_of(recast))
        # The re-pinning is the CLI's own writing: no intervention.
        self.assertEqual(self.records_of("interventions.jsonl"), [])


if __name__ == "__main__":
    unittest.main()
