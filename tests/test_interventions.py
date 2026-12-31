"""``observe``, ``conclude`` and the recorders (T3 plan, sections 3-5).

Library level (T3 PR 1, part A): P2d (the rule), P3b's library half, P4,
P6, P11 (the writer), N2b's partner N3, N5, N9 (observe and hook halves),
N10, and the detection rules of section 4. The commands that call these
are wired, and tested end to end, in part B.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence
from unittest import mock

from helpers import IsolatedCase

from orchestra import home_state, interventions, next_steps, records
from orchestra import jobs as jobs_mod
from orchestra import workspace as ws
from orchestra.interventions import Invocation

WORKFLOW = "t3-interventions"
TOKEN = "ghp_" + "b" * 30


class InterventionsCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.workspace = ws.Workspace(self.project, workflow=WORKFLOW).ensure()
        self.store = home_state.open_store(self.project)
        self.ctx = SimpleNamespace(workspace=self.workspace, store=self.store)
        records.install()
        self.addCleanup(records.uninstall)
        self.addCleanup(records._late.clear)
        self.addCleanup(interventions._observed.clear)

    # -- helpers ---------------------------------------------------------

    def seed(
        self,
        command: str,
        code: Optional[int],
        allowed: Optional[Sequence[Dict[str, Any]]] = None,
        **extra: Any,
    ) -> None:
        """``next.json`` as the CLI would have left it after ``command`` exited ``code``."""
        issued = {
            "command": command,
            "args": extra.pop("args", {}),
            "exit": code,
            "job": None,
            "session_id": None,
            "fallback": None,
            **extra,
        }
        found = list(allowed) if allowed is not None else next_steps.propose({}, issued)
        with records.locked(self.workspace) as held:
            held.commit(next_record=interventions.next_record(self.workspace, issued, found))

    def run_command(
        self, command: str, code: Optional[int], view: Optional[Dict[str, Any]] = None, **args: Any
    ) -> Optional[Dict[str, Any]]:
        inv = Invocation(command, args)
        interventions.observe(self.ctx, inv)
        return interventions.conclude(self.ctx, code, view=view)

    def found(self) -> List[Dict[str, Any]]:
        try:
            with open(self.workspace.interventions_path, encoding="utf-8") as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except FileNotFoundError:
            return []

    def kinds(self) -> List[str]:
        return [record["kind"] for record in self.found()]

    def next_bytes(self) -> Optional[bytes]:
        try:
            with open(self.workspace.next_path, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def next(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace.next_path)

    def write_job(self, job_id: str, **fields: Any) -> None:
        jobs_mod.write_job(self.workspace, {"id": job_id, **fields})


class TestTheClassTable(IsolatedCase):
    def test_every_class_is_one_of_the_known_ones(self):
        known = {
            interventions.GENESIS,
            interventions.READ_ONLY,
            interventions.WAIT,
            interventions.MUTATING,
            interventions.GATE,
            interventions.SELF_REPORT,
            interventions.OUTSIDE,
            interventions.OVERRIDE,
            interventions.DRIVER,
        }
        self.assertLessEqual(set(interventions.CLASSES.values()), known)
        self.assertEqual(interventions.command_class("jobs cancel"), interventions.MUTATING)
        # T4: the driver is never observed, and writes nothing; drive status only reads.
        self.assertEqual(interventions.command_class("drive"), interventions.DRIVER)
        self.assertEqual(interventions.command_class("drive status"), interventions.READ_ONLY)
        self.assertNotIn(interventions.DRIVER, interventions.WRITES_NEXT)
        # T6: a change of the cast is recorded, and leaves the proposed step as it is.
        self.assertEqual(interventions.command_class("cast set"), interventions.OVERRIDE)
        self.assertNotIn(interventions.OVERRIDE, interventions.WRITES_NEXT)
        self.assertEqual(interventions.command_class("task accept"), interventions.GATE)
        # A setting is no step of a workflow: neither command proposes one.
        self.assertEqual(interventions.command_class("config show"), interventions.READ_ONLY)
        self.assertEqual(interventions.command_class("config set"), interventions.OVERRIDE)
        # T5: a range and a sweep make workflows of their own; a deferral is the human's.
        for command, klass in (
            ("review range", interventions.GENESIS),
            ("release sweep", interventions.GENESIS),
            ("release check", interventions.READ_ONLY),
            ("release defer", interventions.GATE),
            ("release fix-check", interventions.MUTATING),
        ):
            self.assertEqual(interventions.command_class(command), klass, command)
        for command in ("release defer", "release fix-check"):
            self.assertEqual(interventions.KEY_ARGS[command], ("ids",))
        # T7: these change a Project and no workflow, so none is observed or proposed.
        for command, klass in (
            ("project save", interventions.OUTSIDE),
            ("project show", interventions.READ_ONLY),
            ("task confirm", interventions.OUTSIDE),
            ("task update", interventions.OUTSIDE),
            ("task reject", interventions.OUTSIDE),
        ):
            self.assertEqual(interventions.command_class(command), klass, command)
            self.assertNotIn(klass, interventions.WRITES_NEXT)
            self.assertNotIn(command, interventions.KEY_ARGS)
        self.assertNotIn("task accept", interventions.KEY_ARGS)
        self.assertIsNone(interventions.command_class("no such command"))
        for command in interventions.KEY_ARGS:
            self.assertIn(command, interventions.CLASSES)


class TestOffPathAndReruns(InterventionsCase):
    def test_a_proposed_command_records_nothing(self):
        self.seed("implement", 0)
        found = self.run_command("test", 0)
        self.assertEqual(self.kinds(), [])
        assert found is not None
        self.assertEqual(found["issued_by"]["command"], "test")
        self.assertEqual(found["issued_by"]["exit"], 0)
        self.assertEqual([a["command"] for a in found["allowed"]], ["review"])
        with open(self.workspace.chain_path, encoding="utf-8") as handle:
            last = json.loads(handle.read().splitlines()[-1])
        self.assertEqual((last["file"], last["seq"]), ("next.json", found["seq"]))

    def test_an_unproposed_command_is_off_path(self):
        self.seed("implement", 0)
        self.run_command("test", 0)
        self.run_command("test", 0)
        found = self.found()
        self.assertEqual([r["kind"] for r in found], ["off-path-command"])
        detail = found[0]["detail"]
        self.assertEqual(detail["command"], "test")
        self.assertEqual(detail["allowed"], [{"command": "review"}])
        self.assertEqual(detail["issued_by"]["command"], "test")
        self.assertEqual(found[0]["detected_by"], "interventions.conclude")
        self.assertEqual(found[0]["stage"], "test")

    def test_a_rerun_after_a_failure_is_a_manual_rerun(self):
        self.seed("review", 1)
        self.run_command("review", 0)
        found = self.found()
        self.assertEqual([r["kind"] for r in found], ["manual-rerun"])
        self.assertEqual(found[0]["detail"]["command"], "review")
        self.assertEqual(found[0]["detail"]["failed"]["exit"], 1)

    def test_after_a_failure_another_command_or_other_key_args_is_off_path(self):
        """P2c (rule level)."""
        self.seed("review", 1)
        self.run_command("test", 0)
        self.assertEqual(self.kinds(), ["off-path-command"])
        self.seed("implement", 1, args={"unit": "A"})
        self.run_command("implement", 0, unit="B")
        self.assertEqual(self.kinds(), ["off-path-command", "off-path-command"])

    def test_a_handled_fallback_is_no_rerun(self):
        """P2d: ``issued_by.fallback = "handled"``, exit 1, the same command: 0 records."""
        self.seed("review", 1, fallback="handled")
        self.run_command("review", 0)
        self.assertEqual(self.kinds(), [])

    def test_a_job_still_running_makes_a_rerun_off_path(self):
        """P2d: ``exit: null`` with the job still running, then a re-run: ``off-path-command``."""
        self.write_job("j-run", status="running")
        self.seed("review", None, allowed=[], job="j-run")
        self.run_command("review", 0)
        self.assertEqual(self.kinds(), ["off-path-command"])

    def test_a_finished_or_cancelled_job_gives_its_exit(self):
        for job_id, fields in (
            ("j-failed", {"status": "failed", "stage_exit": 1}),
            ("j-cancelled", {"status": "cancelled"}),
        ):
            with self.subTest(job=job_id):
                before = len(self.found())
                self.write_job(job_id, **fields)
                self.seed("review", None, allowed=[], job=job_id)
                self.run_command("review", 0)
                self.assertEqual(self.kinds()[before:], ["manual-rerun"])
                self.assertEqual(self.found()[-1]["detail"]["failed"]["job"], job_id)
        self.write_job("j-ok", status="succeeded", stage_exit=0)
        self.seed("review", None, allowed=[], job="j-ok")
        self.run_command("review", 0)
        self.assertEqual(self.kinds()[-1], "off-path-command")

    def test_gates_are_never_counted(self):
        self.seed("review", 1)
        for command in ("questions answer", "design approve", "accept", "stop clear"):
            self.run_command(command, 0)
        self.assertEqual(self.kinds(), [])

    def test_the_command_is_classified_again_when_next_json_moved(self):
        self.seed("implement", 0)
        interventions.observe(self.ctx, Invocation("test"))
        self.seed("test", 0)  # another process concluded meanwhile: now `review` is proposed
        interventions.conclude(self.ctx, 0)
        self.assertEqual(self.kinds(), ["off-path-command"])


class TestWhatConcludeWrites(InterventionsCase):
    def test_exit_2_leaves_next_byte_identical_but_keeps_the_integrity_records(self):
        """P3b (library half): an edit found at observe is kept; exit 2 writes no kinds, no ``next.json``."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        self.seed("design approve", 0)
        with open(self.workspace.plan_path, "w", encoding="utf-8") as handle:
            handle.write("# plan, edited\n")
        before = self.next_bytes()
        interventions.observe(self.ctx, Invocation("test"))  # off-path, but refused
        self.assertIsNone(interventions.conclude(self.ctx, 2))
        self.assertEqual(self.next_bytes(), before)
        self.assertEqual(self.kinds(), ["artifact-edit"])

    def test_only_a_moved_step_writes_next_at_exit_2(self):
        gate = {"command": "design approve", "gate": True}
        owed = {"design_review": {"skip": {"state": "owed", "reason": "required"}}}
        inv = Invocation("design approve")
        self.seed("design", 0, [gate])
        before = self.next_bytes()
        interventions.observe(self.ctx, inv)
        self.assertIsNone(interventions.conclude(self.ctx, 2, view=owed))
        self.assertEqual(self.next_bytes(), before)

        self.addCleanup(interventions.begin, None)
        interventions.observe(self.ctx, inv)
        interventions.note_step_moved(self.ctx)
        found = interventions.conclude(self.ctx, 2, view=owed)
        assert found is not None
        self.assertEqual((found["issued_by"]["exit"], found["allowed"]), (2, [{"command": "design review"}]))
        self.assertEqual(self.kinds(), [])

        interventions.begin(inv)  # the next command starts with nothing moved
        before = self.next_bytes()
        interventions.observe(self.ctx, inv)
        self.assertIsNone(interventions.conclude(self.ctx, 2, view=owed))
        self.assertEqual(self.next_bytes(), before)

    def test_a_refused_implement_that_moved_the_step_counts_as_nothing(self):
        self.addCleanup(interventions.begin, None)
        self.seed("design approve", 0, [{"command": "design review"}])
        interventions.observe(self.ctx, Invocation("implement"))  # off-path, but its gate refused it
        interventions.note_step_moved(self.ctx)
        found = interventions.conclude(self.ctx, 5, view={"review_owed": True})
        assert found is not None
        self.assertEqual((found["issued_by"]["exit"], found["allowed"]), (5, [{"command": "design review"}]))
        self.assertEqual(self.kinds(), [])

    def test_an_override_writes_next_only_when_it_moved_the_step(self):
        owed = {"design_review": {"skip": {"state": "owed", "reason": "it was asked for"}}}
        inv = Invocation("cast set", {"stage": "design_review"})
        self.addCleanup(interventions.begin, None)
        self.seed("design", 0, [{"command": "design approve", "gate": True}])
        before = self.next_bytes()
        interventions.observe(self.ctx, inv)
        self.assertIsNone(interventions.conclude(self.ctx, 0, view=owed))
        self.assertEqual(self.next_bytes(), before)
        interventions.observe(self.ctx, inv)
        interventions.note_step_moved(self.ctx)
        found = interventions.conclude(self.ctx, 0, view=owed)
        assert found is not None
        self.assertEqual(found["allowed"], [{"command": "design review"}])
        self.assertEqual(self.kinds(), [])

    def test_a_crash_writes_an_empty_allowed(self):
        self.seed("implement", 0)
        found = self.run_command("test", None)
        assert found is not None
        self.assertIsNone(found["issued_by"]["exit"])
        self.assertEqual(found["allowed"], [])

    def test_a_detached_foreground_writes_exit_null_and_its_job(self):
        self.seed("test", 0)
        interventions.observe(self.ctx, Invocation("review", {}, True))
        found = interventions.conclude(self.ctx, None, job="j1")
        assert found is not None
        self.assertEqual((found["issued_by"]["exit"], found["issued_by"]["job"]), (None, "j1"))
        self.assertEqual(found["allowed"], [])
        self.assertEqual(self.kinds(), [])

    def test_a_detached_foreground_leaves_the_worker_s_outcome(self):
        self.seed("test", 0)
        interventions.observe(self.ctx, Invocation("review", {}, True))
        worker = SimpleNamespace(workspace=self.workspace, store=self.store)
        interventions.conclude(
            worker,
            0,
            worker=True,
            job="j1",
            invocation=Invocation("review"),
            view={"whole_change_owed": True},
        )
        outcome = self.next_bytes()
        self.assertIsNone(interventions.conclude(self.ctx, None, job="j1"))
        self.assertEqual(self.next_bytes(), outcome)
        self.assertEqual(self.kinds(), [])

    def test_a_refused_worker_writes_next_json_and_no_kinds(self):
        """N6b (library half): exit 2, and exit 10 under a stop: ``next.json`` from ``propose``; no kinds."""
        self.seed("review", None, allowed=[], job="j2")
        for code, expected in (
            (2, [{"command": "implement"}]),
            (10, [{"command": "stop clear", "gate": True}]),
        ):
            with self.subTest(code=code):
                found = interventions.conclude(
                    self.ctx, code, worker=True, job="j2", invocation=Invocation("implement")
                )
                assert found is not None
                self.assertEqual(found["issued_by"]["exit"], code)
                self.assertEqual(found["allowed"], expected)
        self.assertEqual(self.kinds(), [])

    def test_jobs_cancel(self):
        """P1b and the re-run after a cancel (library half)."""
        self.seed("test", 0)
        interventions.observe(self.ctx, Invocation("jobs cancel", {"job_id": "j3"}))
        found = interventions.conclude(
            self.ctx,
            0,
            issued_by={
                "command": "review",
                "args": {},
                "exit": 1,
                "job": "j3",
                "cancelled_by": "jobs cancel",
            },
        )
        assert found is not None
        self.assertEqual(found["issued_by"]["command"], "review")
        self.assertEqual(found["issued_by"]["exit"], 1)
        self.assertEqual(found["issued_by"]["cancelled_by"], "jobs cancel")
        self.assertEqual(found["allowed"], [])
        self.assertEqual(self.kinds(), ["off-path-command"])
        self.run_command("review", 0)
        self.assertEqual(self.kinds(), ["off-path-command", "manual-rerun"])

    def test_commands_outside_the_flow_write_nothing(self):
        self.seed("test", 0)
        before = self.next_bytes()
        for command in ("status", "jobs list", "intervene", "hooks status"):
            self.assertIsNone(interventions.conclude(self.ctx, 0, invocation=Invocation(command)))
        self.assertEqual(self.next_bytes(), before)
        self.assertEqual(self.kinds(), [])

    def test_a_start_writes_the_first_next_json(self):
        found = self.run_command("start", 0)
        assert found is not None
        self.assertEqual(
            [a["command"] for a in found["allowed"]], ["questions ask", "questions record", "design"]
        )
        self.assertTrue(records.verify(self.workspace).clean)

    def test_a_fallback_during_a_stage_counts_nothing(self):
        """N5: ``records.fallback`` during a stage, then the proposed command: 0 interventions."""
        self.seed("implement", 0)
        line = records.fallback(
            self.workspace,
            stage="review",
            seat="correctness",
            from_={"provider": "codex", "model": "m1"},
            to={"provider": "claude", "model": "m2"},
            failure_class="quota",
            error="quota hit; token %s" % TOKEN,
            sent={"snapshot_sha": "x", "scope": False, "history": False, "bytes": 1},
            diversity="kept",
        )
        self.assertNotIn(TOKEN, line["error"])
        self.assertIn("[redacted]", line["error"])
        self.assertIn("seq", line)
        self.run_command("test", 0)
        self.assertEqual(self.kinds(), [])
        self.assertTrue(records.verify(self.workspace).clean)

    def test_args_are_stored_redacted(self):
        """N10: ``args`` holding a token: ``detail`` and ``issued_by`` stored redacted."""
        self.seed("test", 0)
        self.run_command("triage", 0, ids=["F1", TOKEN])
        record = self.found()[0]
        self.assertEqual(record["detail"]["args"]["ids"], ["F1", "[redacted]"])
        self.assertNotIn(TOKEN, json.dumps(self.next()))
        with open(self.workspace.chain_path, encoding="utf-8") as handle:
            self.assertNotIn(TOKEN, handle.read())

    def test_an_arg_named_by_the_word_before_it_is_redacted(self):
        self.seed("test", 0)
        self.run_command("triage", 0, ids=["--api-key", "hunter2secret"])
        self.assertEqual(self.found()[0]["detail"]["args"]["ids"], ["--api-key", "[redacted]"])
        self.assertNotIn("hunter2secret", json.dumps(self.next()))


class TestTheLockBusy(InterventionsCase):
    def test_observe_raises_and_writes_nothing(self):
        """N9 (observe half): nothing written, the command exits 2 before anything runs."""
        self.seed("implement", 0)
        before = (self.next_bytes(), records._read_bytes(self.workspace.chain_path))
        with mock.patch.object(ws.owned_lock, "__enter__", lambda self: self):
            with self.assertRaises(records.RecordsBusy):
                interventions.observe(self.ctx, Invocation("test"))
        self.assertEqual((self.next_bytes(), records._read_bytes(self.workspace.chain_path)), before)
        self.assertIsNone(interventions.observed(self.ctx))

    def test_a_write_after_a_run_is_journaled_late_at_conclude(self):
        """N9 (hook half): the file written, a warning, a ``late`` node at ``conclude``, 0 records."""
        self.seed("implement", 0)
        interventions.observe(self.ctx, Invocation("test"))
        stderr = io.StringIO()
        with (
            mock.patch.object(ws.owned_lock, "__enter__", lambda self: self),
            contextlib.redirect_stderr(stderr),
        ):
            self.workspace.record_event("test", "ok")
        self.assertIn("records lock held", stderr.getvalue())
        interventions.conclude(self.ctx, 0)
        with open(self.workspace.chain_path, encoding="utf-8") as handle:
            nodes = [json.loads(line) for line in handle]
        late = [n for n in nodes if n.get("late")]
        self.assertEqual([n["file"] for n in late], ["state.json"])
        self.assertEqual(self.kinds(), [])
        self.assertTrue(records.verify(self.workspace).clean)


class TestRecorders(InterventionsCase):
    def test_force(self):
        """P4: ``cast_override(forced=True)``: one ``force``."""
        interventions.cast_override(self.ctx, "review", ["correctness"], ["correctness"], "why", False, True)
        found = self.found()
        self.assertEqual([r["kind"] for r in found], ["force"])
        self.assertEqual(found[0]["detail"], {"flag": "--force-required", "command": "cast set"})

    def test_force_and_required_removed(self):
        """P4: with ``removed_required=True`` as well: one ``required-removed`` and one ``force``."""
        interventions.cast_override(
            self.ctx, "review", ["correctness", "security"], ["correctness"], "too slow", True, True
        )
        self.assertEqual(sorted(self.kinds()), ["force", "required-removed"])

    def test_required_removed_alone(self):
        """P6."""
        written = interventions.cast_override(
            self.ctx,
            "review",
            [{"perspective": "security"}, {"perspective": "tests"}],
            [{"perspective": "tests"}],
            "not needed",
            True,
            False,
        )
        self.assertEqual(len(written), 1)
        found = self.found()
        self.assertEqual([r["kind"] for r in found], ["required-removed"])
        self.assertEqual(
            found[0]["detail"], {"stage": "review", "perspective": "security", "reason": "not needed"}
        )

    def test_an_override_with_a_reason_and_no_removal_records_nothing(self):
        """N3: then a proposed command: 0 records."""
        self.seed("implement", 0)
        self.assertEqual(
            interventions.cast_override(self.ctx, "review", ["a"], ["a", "b"], "added one", False, False), []
        )
        self.run_command("test", 0)
        self.assertEqual(self.kinds(), [])

    def test_wait_loop_at_each_exit_4(self):
        interventions.note_wait_out(self.ctx, "j1", 0)
        interventions.note_wait_out(self.ctx, "j1", 0)
        found = self.found()
        self.assertEqual([r["kind"] for r in found], ["wait-loop", "wait-loop"])
        self.assertEqual(found[0]["detail"], {"job": "j1", "timeout": 0})

    def test_scope_stop_is_recorded_once_per_stop(self):
        first = interventions.record_scope_stop(
            self.ctx, "protected", {"chain": "broken"}, "2026-12-17T00:00:00Z"
        )
        again = interventions.record_scope_stop(
            self.ctx, "protected", {"chain": "broken"}, "2026-12-17T00:00:00Z"
        )
        other = interventions.record_scope_stop(
            self.ctx, "workflow", "changed", "2026-12-17T00:00:05Z", "implement"
        )
        self.assertIsNotNone(first)
        self.assertIsNone(again)
        self.assertIsNotNone(other)
        self.assertEqual(self.kinds(), ["scope-stop", "scope-stop"])
        self.assertEqual(self.found()[0]["detail"]["stop_kind"], "protected")

    def test_intervene_each_sub_kind(self):
        """P8 (library half)."""
        for sub_kind in interventions.SUB_KINDS:
            interventions.intervene(self.ctx, sub_kind, "did %s by hand" % sub_kind)
        found = self.found()
        self.assertEqual([r["kind"] for r in found], ["outside-cli"] * 4)
        self.assertEqual([r["detail"]["sub_kind"] for r in found], list(interventions.SUB_KINDS))
        self.assertEqual(found[0]["reason"], "did hand-git by hand")

    def test_intervene_refusals(self):
        """P8 refusals and N10: no reason, a multi-line one, an unknown kind, a secret."""
        for sub_kind, reason in (
            ("other", ""),
            ("other", "   "),
            ("other", "line one\nline two"),
            ("hand-magic", "a reason"),
            ("other", "pasted %s" % TOKEN),
        ):
            with self.subTest(sub_kind=sub_kind, reason=reason):
                with self.assertRaises(interventions.InterventionError):
                    interventions.intervene(self.ctx, sub_kind, reason)
        with self.assertRaises(interventions.InterventionError) as caught:
            interventions.intervene(self.ctx, "other", "pasted %s" % TOKEN)
        self.assertEqual(str(caught.exception), records.REDACTION_REFUSAL)
        self.assertEqual(self.found(), [])


class TestApprovals(InterventionsCase):
    """P11 (writer level)."""

    def test_the_four_gates(self):
        approval = {"state": "approved", "plan_sha256": "p" * 64}
        acceptance = {"tree": "a" * 40}
        approval_pin = home_state.record_gate(self.store, WORKFLOW, "design_approval", approval)
        accept_pin = home_state.record_gate(self.store, WORKFLOW, "workflow_acceptance", acceptance)
        notes = {
            "design_approve": "Approved: wrap keeps long words whole.",
            "accept": "Accepted after the review.",
            "stop_clear": "Cleared: I edited the plan myself.",
            "questions_answer": "Use the shorter name.",
        }
        interventions.record_approval(
            self.ctx, "design_approve", notes["design_approve"], plan_sha256="p" * 64
        )
        interventions.record_approval(self.ctx, "accept", notes["accept"], tree="a" * 40)
        interventions.record_approval(self.ctx, "stop_clear", notes["stop_clear"], stop={"kind": "workflow"})
        interventions.record_approval(
            self.ctx,
            "questions_answer",
            notes["questions_answer"],
            answer={"ids": ["Q1"], "kind": "text", "revise": False},
        )
        with open(self.workspace.approvals_path, encoding="utf-8") as handle:
            lines = [json.loads(line) for line in handle]
        by_gate = {line["gate"]: line for line in lines}
        self.assertEqual(set(by_gate), set(notes))
        for gate, note in notes.items():
            line = by_gate[gate]
            self.assertEqual(line["note"], note)
            self.assertEqual((line["by"], line["confirmed_by"]), ("human", "human"))
            self.assertEqual((line["turn"], line["turn_source"]), (None, "not exposed"))
            for key in ("approved_files", "approver", "conditions", "fallback_reason", "recheck"):
                self.assertIn(key, line)
                self.assertIsNone(line[key])
            self.assertIn("seq", line)
            self.assertIn("prev_hash", line)
        self.assertEqual(by_gate["design_approve"]["pin"], approval_pin)
        self.assertEqual(by_gate["accept"]["pin"], accept_pin)
        self.assertEqual(by_gate["accept"]["tree"], "a" * 40)
        for gate in ("stop_clear", "questions_answer"):
            self.assertIsNone(by_gate[gate]["pin"])
            self.assertEqual(by_gate[gate]["gate_basis"], "none (not a pinned gate)")
        self.assertEqual(
            by_gate["questions_answer"]["answer"], {"ids": ["Q1"], "kind": "text", "revise": False}
        )
        self.assertEqual(by_gate["stop_clear"]["stop"], {"kind": "workflow"})
        self.assertTrue(records.verify(self.workspace).clean)
        self.assertEqual(self.found(), [])

    def test_an_unknown_gate_is_refused(self):
        with self.assertRaises(ValueError):
            interventions.record_approval(self.ctx, "merge", "x")
        self.assertFalse(os.path.lexists(self.workspace.approvals_path))
