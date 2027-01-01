"""``drive``: the steps it takes, where it stops, its lock, and a full task with no wait loop (T4 PR 2).

Most rows run the driver in this process with a fake ``run_step`` that
writes the ``next.json`` a stage would (``DriverTable``), or ask ``choose``
directly. The rest are real: each step a foreground ``--detach`` and a stage
worker, the writing seats on the fake writer (``helpers.fakewriter_cleared``),
whose ``wait_for`` file holds a run in flight -- the reading seats stay on
the mock. Every wait here polls with a deadline.
"""

from __future__ import annotations

import contextlib
import glob
import io
import json
import math
import os
import subprocess
import sys
import time
import unittest
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from unittest import mock

from helpers import FAKEWRITER, TEST_WORKFLOW, CliCase, fakewriter_cleared, run_cli

from orchestra import acceptance as acceptance_mod
from orchestra import cast as cast_mod
from orchestra import commands, drive, execution_tree, home_state, interventions, pipeline, stage_context
from orchestra import jobs as jobs_mod
from orchestra import workspace as ws

#: How long any one wait on a process here may take before the test fails.
DEADLINE = 300.0

OK_COMMAND = [sys.executable, "-c", "print('suite ok')"]

QUESTION = """## Question
- Topic: Output
- Question: Should the app print a new word?
- Why it matters: decides what the change prints
- Option A: Keep the word
- Option B: Print a new word
- Recommended: B -- that is the request
"""

PLAN = (
    "# Plan\n\n## Goal\nChange what the app prints.\n\n## Proposed Change\nPrint something else.\n\n"
    "## Files to Modify\n- `src/app.py`\n- `conftest.py`\n"
)

DESIGN_FINDING = """## Finding
- Severity: medium
- File: plan.md
- Line: n/a
- Category: correctness
- Problem: the plan does not say which word
- Impact: the change may print the wrong word
- Evidence: Proposed Change
- Recommended fix: name the word
"""

NOTE = "Looked at it: go ahead."


def allowed_commands(found: Optional[Dict[str, Any]]) -> List[str]:
    entries = (found or {}).get("allowed") or []
    return [str(entry.get("command")) for entry in entries if isinstance(entry, dict)]


def wait_until(test: unittest.TestCase, done: Callable[[], Any], what: str, limit: float = DEADLINE) -> Any:
    """``done()`` once it is truthy, polling every 0.1 s; the test fails past ``limit`` seconds."""
    deadline = time.monotonic() + limit
    while True:
        found = done()
        if found:
            return found
        if time.monotonic() > deadline:
            test.fail("gave up waiting for %s" % what)
        time.sleep(0.1)


class DriveCase(CliCase):
    """A started workflow, and the driver's files in the home."""

    def setUp(self) -> None:
        super().setUp()
        self.start()
        self.store = home_state.open_store(self.project)
        self.paths = drive.paths_of(self.store, TEST_WORKFLOW)

    def ctx(self) -> Any:
        return stage_context.open_context(self.project, TEST_WORKFLOW)

    def next_json(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().next_path, {}) or {}

    def offer(self, *allowed: Dict[str, Any], command: str = "start", code: Optional[int] = 0) -> int:
        """Write ``next.json`` proposing ``allowed``, as the command ``command`` exiting ``code`` would."""
        seq = int(self.next_json().get("seq") or 0) + 1
        issued = {"command": command, "args": {}, "exit": code, "job": None}
        ws.write_json(self.workspace().next_path, {"seq": seq, "issued_by": issued, "allowed": list(allowed)})
        return seq

    def kinds(self) -> List[str]:
        return [str(r.get("kind")) for r in ws.read_jsonl(self.workspace().interventions_path)]


class FakeSteps:
    """A ``run_step`` that runs nothing: each step exits as ``steps`` says, and proposes what it says.

    ``steps`` holds ``(exit, allowed)`` per step, the last one repeated;
    ``allowed`` None leaves ``next.json`` as it was. ``during(command)``, if
    given, runs inside each step.
    """

    def __init__(
        self,
        case: DriveCase,
        steps: Sequence[Tuple[Optional[int], Optional[List[Dict[str, Any]]]]],
        during: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.case = case
        self.steps = list(steps)
        self.during = during
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    def __call__(self, command: str, args: Dict[str, Any]) -> drive.StepResult:
        self.calls.append((command, dict(args)))
        code, allowed = self.steps[min(len(self.calls), len(self.steps)) - 1]
        if self.during is not None:
            self.during(command)
        if allowed is not None:
            self.case.offer(*allowed, command=command, code=code)
        return drive.StepResult("job-%d" % len(self.calls), code, 0.0)


class DriverTable(DriveCase):
    """T-D1 to T-D10, the driver in this process."""

    def driven(self, fake: FakeSteps) -> Tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = drive.drive(self.ctx(), run_step=fake)
        return code, out.getvalue() + err.getvalue()

    def test_exits_match_the_cli(self):
        """``drive``'s exits are the CLI's (``commands.EXIT_*``)."""
        for name in ("TRIAGE", "ACCEPT_GATE", "HOST_STEP", "TEST_INFRA", "CAST_INFEASIBLE"):
            with self.subTest(name=name):
                self.assertEqual(getattr(drive, "EXIT_" + name), getattr(commands, "EXIT_" + name))
        self.assertEqual(
            (drive.EXIT_TRIAGE, drive.EXIT_ACCEPT_GATE, drive.EXIT_HOST_STEP, drive.EXIT_TEST_INFRA),
            (11, 12, 13, 14),
        )
        self.assertEqual(drive.EXIT_CAST_INFEASIBLE, 15)

    def cast_set(self, *argv: str) -> None:
        code, out, err = run_cli("cast", "set", *argv, "--reason", "The human said so.")
        self.assertEqual(code, 0, out + err)

    def driven_once(self) -> Tuple[int, str, int]:
        """``drive`` with one ``test`` to run, which fails: its exit, what it said, and how many steps ran."""
        self.offer({"command": "test"})
        fake = FakeSteps(self, [(1, None)])
        code, said = self.driven(fake)
        return code, said, len(fake.calls)

    def test_level_a_stops_on_an_infeasible_cast(self):
        self.cast_set("--ceiling", "1")
        for level in ("B", "C"):
            with self.subTest(level=level):
                self.configure(gates={"level": level})
                code, said, steps = self.driven_once()
                self.assertEqual((code, steps), (1, 1), said)
        self.configure(gates={"level": "A"})
        code, said, steps = self.driven_once()
        self.assertEqual((code, steps), (15, 0), said)
        for shown in ("cast-infeasible", "over the $0.70 limit", "cast set --ceiling", "cast set --proceed"):
            self.assertIn(shown, said)
        stopped = ws.read_json(self.paths.status, {})["stop"]
        self.assertEqual((stopped["name"], stopped["exit"]), ("cast-infeasible", 15))
        self.assertEqual(allowed_commands(self.next_json()), ["test"], "the ordinary step stays proposed")
        for ceiling, answer in (("2", ("--ceiling", "1000")), ("3", ("--proceed",))):
            with self.subTest(answer=answer):
                self.cast_set("--ceiling", ceiling)
                self.assertEqual(self.driven_once()[0], 15)
                self.cast_set(*answer)
                code, said, steps = self.driven_once()
                self.assertEqual((code, steps), (1, 1), said)

    def test_a_higher_mandatory_est_voids_the_ack(self):
        self.configure(gates={"level": "A"})
        self.cast_set("--ceiling", "1")
        self.cast_set("--proceed")
        self.assertEqual(self.driven_once()[0], 1)
        # A plan on a high-risk path: two required seats more than the host said yes to.
        self.reply("architect", "# Plan\n\n## Files to Modify\n- `src/auth.py`\n")
        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)
        code, said, steps = self.driven_once()
        self.assertEqual((code, steps), (15, 0), said)
        self.cast_set("--proceed")
        self.assertEqual(self.driven_once()[0], 1)

    def test_a_cast_that_fitted_again_takes_its_ack_with_it(self):
        self.configure(gates={"level": "A"})
        self.cast_set("--ceiling", "1")
        self.cast_set("--proceed")
        self.cast_set("--ceiling", "1000")
        self.cast_set("--ceiling", "1")
        self.assertIsNone(cast_mod.load(self.workspace(), self.store)["infeasible_ack"])
        self.assertEqual(self.driven_once()[0], 15)

    def test_an_accepted_workflow_is_not_held_for_its_cast(self):
        self.configure(gates={"level": "A"})
        self.cast_set("--ceiling", "1")
        self.assertEqual(self.driven_once()[0], 15)
        state = self.workspace().read_state()
        state[acceptance_mod.STAGE] = {"tree": "a" * 40}
        ws.write_json(self.workspace().state_path, state)
        self.offer(command="accept")
        code, said = self.driven(FakeSteps(self, []))
        self.assertEqual(code, 0, said)
        self.assertIn("the workflow is accepted", said)

    def test_exit_rows(self):
        """T-D1: a stage's exit 1, 2, 3 (not review), 7, 10 and an unknown one."""
        for stage_exit, expected in ((1, 1), (2, 2), (3, 3), (7, 7), (10, 10), (42, 13)):
            with self.subTest(stage_exit=stage_exit):
                self.offer({"command": "test"})
                fake = FakeSteps(self, [(stage_exit, None)])
                code, said = self.driven(fake)
                self.assertEqual(code, expected, said)
                self.assertEqual(fake.calls, [("test", {})])
                status = ws.read_json(self.paths.status, {}) or {}
                self.assertEqual(status["stop"]["exit"], expected)
                self.assertFalse(os.path.exists(self.paths.lock), "the lock is released")

    def test_gate_and_triage_rows(self):
        """T-D2: 5, 6, 12, 11, and a gate stops before any step."""
        for allowed, expected in (
            ([{"command": "design approve", "gate": True}, {"command": "design"}], 5),
            ([{"command": "questions answer", "gate": True, "args": {"ids": ["Q1"]}}], 6),
            ([{"command": "accept", "gate": True}], 12),
            ([{"command": "task accept", "gate": True}], 12),
            ([{"command": "triage", "args": {"ids": ["F1"]}}], 11),
            ([{"command": "triage --design", "args": {"ids": ["F1"]}}], 11),
            ([{"command": "triage --confirm", "gate": True}], 11),
            ([{"command": "stop clear", "gate": True}], 10),
        ):
            with self.subTest(allowed=allowed):
                found = drive.choose({"seq": 1, "allowed": allowed}, lambda: [])
                self.assertIsInstance(found, drive.Stop)
                assert isinstance(found, drive.Stop)
                self.assertEqual(found.exit, expected)
        for command in ("accept", "task accept"):
            ended = drive.choose({"allowed": [], "issued_by": {"command": command, "exit": 0}}, lambda: [])
            assert isinstance(ended, drive.Stop)
            self.assertEqual(ended.exit, 0, command)
        self.offer({"command": "accept", "gate": True})
        fake = FakeSteps(self, [(0, None)])
        self.assertEqual(self.driven(fake)[0], 12)
        self.assertEqual(fake.calls, [])

    def test_seq_stall_stops(self):
        """T-D3: a step after which ``next.json`` did not move."""
        self.offer({"command": "test"})
        fake = FakeSteps(self, [(0, None)])
        code, said = self.driven(fake)
        self.assertEqual(code, 13, said)
        self.assertEqual(len(fake.calls), 1)

    def test_a_review_its_gate_refused_stops_with_its_exit_and_reason(self):
        why = "the round cap is reached"

        class Refused(FakeSteps):
            def __call__(self, command: str, args: Dict[str, Any]) -> drive.StepResult:
                return super().__call__(command, args)._replace(detail=why)

        self.offer({"command": "review"})
        code, said = self.driven(Refused(self, [(3, None)]))
        self.assertEqual(code, 3, said)
        self.assertIn(why, said)
        stop = (ws.read_json(self.paths.status, {}) or {})["stop"]
        self.assertEqual((stop["exit"], why in stop["detail"]), (3, True))

    def test_step_cap(self):
        """T-D4: 13 after 50 steps, and no 51st."""
        self.offer({"command": "review"})
        fake = FakeSteps(self, [(0, [{"command": "review"}])])
        code, said = self.driven(fake)
        self.assertEqual(code, 13, said)
        self.assertEqual(len(fake.calls), drive.STEP_CAP)
        self.assertIn("cap", said)

    def test_precedence_pick(self):
        """T-D5."""

        def pick(*names: str) -> Any:
            return drive.choose({"seq": 1, "allowed": [{"command": n} for n in names]}, lambda: [])

        self.assertEqual(pick("questions ask", "questions record", "design"), drive.Pick("questions ask", {}))
        self.assertEqual(pick("design review", "design"), drive.Pick("design review", {}))
        self.assertEqual(pick("fix", "review", "test", "implement"), drive.Pick("implement", {}))
        found = pick("questions record")
        self.assertIsInstance(found, drive.Stop)
        assert isinstance(found, drive.Stop)
        self.assertEqual(found.exit, 13)

    def test_review_round_cap(self):
        """T-D6: review's exit 3 is read through ``next.json``; another stage's 3 is ``budget``."""
        self.assertIsNone(drive.after_step("review", 3))
        for stage in ("test", "fix", "implement", "design"):
            with self.subTest(stage=stage):
                found = drive.after_step(stage, 3)
                self.assertEqual(found.exit if found is not None else None, 3)
        for proposed, calls, expected in (
            ([{"command": "test"}], ["review", "test"], 1),
            ([{"command": "fix"}], ["review", "fix"], 1),
            ([{"command": "accept", "gate": True}], ["review"], 12),
        ):
            with self.subTest(proposed=proposed):
                self.offer({"command": "review"})
                fake = FakeSteps(self, [(3, proposed), (1, None)])
                code, said = self.driven(fake)
                self.assertEqual(code, expected, said)
                self.assertEqual([command for command, _ in fake.calls], calls)

    def test_args_whitelist(self):
        """T-D7: an argument outside the whitelist stops with 13 and runs nothing."""
        for entry in (
            {"command": "test", "args": {"unit": "a"}},
            {"command": "implement", "args": {"unit": "not-a-unit"}},
            {"command": "implement", "args": {"continue": "yes"}},
        ):
            with self.subTest(entry=entry):
                self.offer(entry)
                fake = FakeSteps(self, [(0, None)])
                code, said = self.driven(fake)
                self.assertEqual(code, 13, said)
                self.assertEqual(fake.calls, [])

        def units() -> List[str]:
            return ["alpha"]

        self.assertEqual(drive.args_problem(drive.Pick("implement", {"continue": True}), units), "")
        self.assertEqual(drive.args_problem(drive.Pick("implement", {"unit": "alpha"}), units), "")

    def test_scope_stop_before_first_step(self):
        """T-D8: 10, and ``run_step`` is never called; ``drive status`` still answers."""
        home_state.record_stop(self.store, "protected", TEST_WORKFLOW, ["src/x"])
        self.offer({"command": "test"})
        fake = FakeSteps(self, [(0, None)])
        self.assertEqual(self.driven(fake)[0], 10)
        self.assertEqual(fake.calls, [])
        code, out, err = run_cli("drive")
        self.assertEqual(code, 10, out + err)
        code, out, err = run_cli("drive", "status")
        self.assertEqual(code, 0, out + err)

    def test_fix_stop_before_first_step(self):
        """T5: a fix stop of this workflow is 10 as well, said with its kind and its report."""
        workspace = self.workspace()
        for kind in ("fix-check", "unreviewed-fix"):
            with self.subTest(kind=kind):
                state = workspace.read_state()
                state["fix_stop"] = {"kind": kind, "report": "x/fix-check.md"}
                workspace.write_state(state)
                self.offer({"command": "test"})
                fake = FakeSteps(self, [(0, None)])
                code, said = self.driven(fake)
                self.assertEqual((code, fake.calls), (10, []), said)
                note = drive.FIX_STOP_NOTE % (kind, "x/fix-check.md")
                self.assertIn(note, said)
                code, out, err = run_cli("drive", "status", "--json")
                self.assertEqual(code, 0, out + err)
                self.assertEqual(json.loads(out)["fix_stop"], note)
                (listed,) = json.loads(out)["fix_stops"]
                self.assertEqual((listed["workflow"], kind in listed["detail"]), (workspace.workflow, True))
                self.assertIn(note, run_cli("drive", "status")[1])

    def test_a_step_that_records_a_fix_stop(self):
        """T5: ``fix`` exits 10 with its check's stop recorded: the drive ends on that, not a scope stop."""
        stop = {"kind": "fix-check", "report": "x/fix-check.md"}

        def during(_command: str) -> None:
            workspace = self.workspace()
            workspace.write_state(dict(workspace.read_state(), fix_stop=stop))

        self.offer({"command": "fix"})
        fake = FakeSteps(self, [(10, [{"command": "stop clear", "gate": True}])], during)
        code, said = self.driven(fake)
        self.assertEqual((code, fake.calls), (10, [("fix", {})]), said)
        note = drive.FIX_STOP_NOTE % ("fix-check", "x/fix-check.md")
        self.assertIn(note, said)
        ended = (ws.read_json(self.paths.status, {}) or {})["stop"]
        self.assertEqual((ended["name"], ended["exit"], ended["detail"]), ("fix-check", 10, note))

    def test_test_infra_table(self):
        """T-D9: the paths changed since the last test, against ``TEST_INFRA`` (the listed files only)."""

        def wrote(stage: str, *paths: str) -> Dict[str, Any]:
            return {"stage": stage, "status": "ok", "changed": list(paths)}

        tested = {"stage": "test", "status": "ok"}
        script = [[sys.executable, "scripts/check.py"]]
        for events, commands_, expected in (
            ([wrote("implementer", "conftest.py")], [], 14),
            ([wrote("implementer", "conftest.py"), wrote("review_fixer", "lib.py")], [], 14),
            ([wrote("implementer", "conftest.py"), tested, wrote("review_fixer", "lib.py")], [], "test"),
            ([wrote("implementer", "lib.py")], [], "test"),
            ([wrote("implementer", "tests/fixtures/x.json")], [], 14),
            ([wrote("implementer", "build.mk")], [], 14),
            ([wrote("implementer", "scripts/check.py")], script, 14),
            ([wrote("implementer", "tests/test_app.py")], [], "test"),
        ):
            with self.subTest(events=events):
                state = {"events": events}
                found = drive.choose(
                    {"seq": 1, "allowed": [{"command": "test"}]},
                    lambda s=state, c=commands_: drive.test_infra(drive.changed_since_test(s), c),
                )
                if expected == "test":
                    self.assertEqual(found, drive.Pick("test", {}))
                else:
                    self.assertIsInstance(found, drive.Stop)
                    assert isinstance(found, drive.Stop)
                    self.assertEqual(found.exit, expected)
        # After the host's own test, the driver goes on to review.
        state = {"events": [wrote("implementer", "conftest.py"), tested]}
        self.assertEqual(drive.changed_since_test(state), [])
        after = drive.choose({"seq": 1, "allowed": [{"command": "review"}]}, lambda: [])
        self.assertEqual(after, drive.Pick("review", {}))
        # And through the driver, reading the workflow's own events.
        self.workspace().record_event("implementer", "ok", {"changed": ["conftest.py"]})
        self.offer({"command": "test"})
        fake = FakeSteps(self, [(0, None)])
        code, said = self.driven(fake)
        self.assertEqual(code, 14, said)
        self.assertIn("conftest.py", said)
        self.assertEqual(fake.calls, [])

    def test_lock_rewritten_by_step_stops(self):
        """T-D10: a step that rewrites the lock: the driver stops with 13 and leaves that lock alone."""
        self.offer({"command": "test"})

        def rewrite(_command: str) -> None:
            ws.write_json(self.paths.lock, {"driver": "someone-else", "pid": 1})

        fake = FakeSteps(self, [(0, [{"command": "review"}])], during=rewrite)
        code, said = self.driven(fake)
        self.assertEqual(code, 13, said)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, {})), "someone-else")

    def test_drive_writes_no_record(self):
        """``drive`` is never observed or concluded: no record and no ``next.json`` of its own."""
        self.offer({"command": "accept", "gate": True})
        before = self.next_json()
        code, out, err = run_cli("drive")
        self.assertEqual(code, 12, out + err)
        self.assertEqual(self.next_json(), before)
        self.assertEqual(self.kinds(), [])


class DriverFiles(DriveCase):
    """T-D12 and T-D13: the lock and its takeover."""

    def orphan(self, driver: str = "drive-orphan") -> Dict[str, Any]:
        os.makedirs(self.paths.dir, exist_ok=True)
        lock = {"driver": driver, "pid": 0, "pid_started": None}
        ws.write_json(self.paths.lock, lock)
        return lock

    def test_takeover_exclusive(self):
        """T-D12 (a): two takers at ``takeover.<D>``: one wins. (b): B read the orphan, A took it first."""
        self.orphan()
        self.assertEqual(drive.lock_state(self.paths, ws.read_json(self.paths.lock, None)), drive.ORPHANED)
        a, b = {"driver": "drive-a", "pid": os.getpid()}, {"driver": "drive-b", "pid": os.getpid()}
        # (a) A holds the claim while B tries.
        claim = self.paths.takeover("drive-orphan")
        with open(claim, "w", encoding="utf-8") as handle:
            handle.write("{}")
        with self.assertRaises(drive.DriveRefused):
            drive.takeover(self.paths, "drive-orphan", b)
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-orphan")
        os.remove(claim)
        drive.takeover(self.paths, "drive-orphan", a)
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-a")
        self.assertTrue(os.path.isfile(self.paths.stale("drive-orphan")))
        self.assertFalse(os.path.exists(claim))
        # (b) B read the orphan lock before A's takeover; it runs now and must not touch A's lock.
        with self.assertRaises(drive.DriveRefused) as caught:
            drive.takeover(self.paths, "drive-orphan", b)
        self.assertIn("drive-a", str(caught.exception))
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-a")
        self.assertFalse(os.path.exists(claim))

    def test_a_claim_left_by_a_gone_driver_is_cleared(self):
        """A takeover claim whose driver died (or that is old and names none) does not block drive."""
        self.orphan()
        claim = self.paths.takeover("drive-orphan")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait(timeout=60)
        ws.write_json(claim, {"driver": "drive-dead", "pid": gone.pid, "pid_started": None})
        drive.takeover(self.paths, "drive-orphan", {"driver": "drive-a", "pid": os.getpid()})
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-a")
        self.assertFalse(os.path.exists(claim))

    def test_an_old_claim_naming_nobody_is_cleared_and_a_fresh_one_is_not(self):
        self.orphan()
        claim = self.paths.takeover("drive-orphan")
        with open(claim, "w", encoding="utf-8") as handle:
            handle.write("{}")
        with self.assertRaises(drive.DriveRefused):
            drive.takeover(self.paths, "drive-orphan", {"driver": "drive-b", "pid": os.getpid()})
        old = time.time() - drive.CLAIM_GRACE_SECONDS - 5
        os.utime(claim, (old, old))
        drive.takeover(self.paths, "drive-orphan", {"driver": "drive-a", "pid": os.getpid()})
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-a")

    def test_a_live_drivers_claim_is_kept(self):
        self.orphan()
        claim = self.paths.takeover("drive-orphan")
        ws.write_json(claim, {"driver": "drive-live", "pid": os.getpid(), "pid_started": None})
        with self.assertRaises(drive.DriveRefused):
            drive.takeover(self.paths, "drive-orphan", {"driver": "drive-b", "pid": os.getpid()})
        self.assertEqual(ws.read_json(claim, None)["driver"], "drive-live")

    def test_acquire_takes_an_orphan_over(self):
        self.orphan()
        lock = drive.acquire(self.workspace(), self.paths, TEST_WORKFLOW)
        self.assertEqual(lock["took_over"], "drive-orphan")
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), lock["driver"])
        with self.assertRaises(drive.DriveRefused):
            drive.acquire(self.workspace(), self.paths, TEST_WORKFLOW)
        drive.release(self.paths, lock)
        self.assertFalse(os.path.exists(self.paths.lock))

    def test_macos_stale_heartbeat_orphan(self):
        """T-D13: where a process's start cannot be read, a live pid needs a fresh heartbeat."""
        lock = {"driver": "drive-mac", "pid": os.getpid(), "pid_started": None}
        os.makedirs(self.paths.dir, exist_ok=True)

        def beat(age: float) -> None:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
            ws.write_json(self.paths.heartbeat, {"driver": "drive-mac", "ts": stamp})

        with mock.patch.object(execution_tree, "process_started", return_value=None):
            beat(drive.STALE_HEARTBEAT_SECONDS + 30)
            self.assertEqual(drive.lock_state(self.paths, lock), drive.ORPHANED)
            beat(0)
            self.assertEqual(drive.lock_state(self.paths, lock), drive.RUNNING)
            ws.write_json(self.paths.heartbeat, {"driver": "another", "ts": ws.utcnow()})
            self.assertEqual(drive.lock_state(self.paths, lock), drive.ORPHANED)

    def test_status_states(self):
        self.assertEqual(drive.read_status(self.store, TEST_WORKFLOW)["state"], drive.IDLE)
        self.orphan()
        code, out, err = run_cli("drive", "status", "--json")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)["state"], drive.ORPHANED)

    def test_an_unreadable_lock_is_taken_over(self):
        """F8: a lock with no driver name (empty, half-written, garbage) is taken over as ``unreadable``."""
        for content in ("", '{"driv', "not json at all", "[]", '{"pid": 0}'):
            with self.subTest(content=content):
                os.makedirs(self.paths.dir, exist_ok=True)
                with open(self.paths.lock, "w", encoding="utf-8") as handle:
                    handle.write(content)
                found = ws.read_json(self.paths.lock, None)
                read = found if isinstance(found, dict) else None
                self.assertEqual(drive.lock_state(self.paths, read), drive.ORPHANED)
                lock = drive.acquire(self.workspace(), self.paths, TEST_WORKFLOW)
                self.assertEqual(lock["took_over"], drive.UNREADABLE)
                self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), lock["driver"])
                self.assertTrue(os.path.isfile(self.paths.stale(drive.UNREADABLE)))
                self.assertFalse(os.path.exists(self.paths.takeover(drive.UNREADABLE)))
                drive.release(self.paths, lock)
                os.remove(self.paths.stale(drive.UNREADABLE))

    def test_a_failed_move_aside_refuses_and_leaves_the_lock(self):
        """F28: ``os.replace`` failing at step 3: refused, the orphan's lock and no claim left."""
        self.orphan()
        with mock.patch.object(drive.os, "replace", side_effect=PermissionError("in use")):
            with self.assertRaises(drive.DriveRefused) as caught:
                drive.takeover(self.paths, "drive-orphan", {"driver": "drive-a", "pid": os.getpid()})
        self.assertIn("could not be moved aside", str(caught.exception))
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-orphan")
        self.assertFalse(os.path.exists(self.paths.takeover("drive-orphan")))

    def test_a_lock_made_after_the_move_aside_wins(self):
        """F28: another driver creates the lock between the rename and step 4: refused, its lock kept."""
        self.orphan()
        real_replace = os.replace

        def replace_then_race(src: str, dst: str) -> None:
            real_replace(src, dst)
            with open(self.paths.lock, "w", encoding="utf-8") as handle:
                json.dump({"driver": "drive-c", "pid": os.getpid()}, handle)

        with mock.patch.object(drive.os, "replace", side_effect=replace_then_race):
            with self.assertRaises(drive.DriveRefused) as caught:
                drive.takeover(self.paths, "drive-orphan", {"driver": "drive-a", "pid": os.getpid()})
        self.assertIn("took the lock during the takeover", str(caught.exception))
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-c")
        self.assertTrue(os.path.isfile(self.paths.stale("drive-orphan")))
        self.assertFalse(os.path.exists(self.paths.takeover("drive-orphan")))

    def test_a_lock_that_vanishes_after_the_reread_is_still_taken(self):
        """The orphan's lock is removed between step 2's read and step 3: nothing to move aside, and
        the takeover still creates its lock."""
        self.orphan()
        real_read = drive._read

        def read_then_vanish(path: str) -> Optional[Dict[str, Any]]:
            found = real_read(path)
            if path == self.paths.lock and drive.driver_of(found) == "drive-orphan":
                os.remove(path)
            return found

        with mock.patch.object(drive, "_read", side_effect=read_then_vanish):
            drive.takeover(self.paths, "drive-orphan", {"driver": "drive-a", "pid": os.getpid()})
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-a")
        self.assertFalse(os.path.exists(self.paths.stale("drive-orphan")))
        self.assertFalse(os.path.exists(self.paths.takeover("drive-orphan")))

    def test_a_lock_is_never_seen_before_its_content(self):
        """F4: the lock appears whole (linked from a written file), so no reader sees it empty; a lock
        already there is left alone, and no staged file is left either way."""
        os.makedirs(self.paths.dir, exist_ok=True)
        real_link = os.link
        seen: List[Any] = []

        def link(src: str, dst: str) -> None:
            seen.append((os.path.lexists(dst), ws.read_json(src, None)))
            real_link(src, dst)

        lock = {"driver": "drive-a", "pid": os.getpid()}
        with mock.patch.object(drive.os, "link", side_effect=link):
            self.assertTrue(drive._create(self.paths.lock, lock))
        self.assertEqual(seen, [(False, lock)])
        self.assertEqual(ws.read_json(self.paths.lock, None), lock)
        self.assertFalse(drive._create(self.paths.lock, {"driver": "drive-b"}))
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-a")
        self.assertEqual(glob.glob(os.path.join(self.paths.dir, "*.tmp")), [])

    def test_an_orphan_whose_job_may_run_is_not_taken_over(self):
        """F28: the orphan's heartbeat job may still run: refused, and the orphan's lock is left."""
        self.orphan()
        jobs_mod.write_job(self.workspace(), {"id": "implement-1", "stage": "implement", "status": "running"})
        ws.write_json(
            self.paths.heartbeat, {"driver": "drive-orphan", "ts": ws.utcnow(), "job": "implement-1"}
        )
        with mock.patch.object(jobs_mod, "may_still_run", return_value=True):
            with self.assertRaises(drive.DriveRefused) as caught:
                drive.acquire(self.workspace(), self.paths, TEST_WORKFLOW)
        self.assertIn("implement-1", str(caught.exception))
        self.assertEqual(drive.driver_of(ws.read_json(self.paths.lock, None)), "drive-orphan")
        self.assertFalse(os.path.exists(self.paths.takeover("drive-orphan")))


class StartAndWait(DriveCase):
    """F15: the real ``start_and_wait`` and ``await_next``, with the foreground and the wait patched."""

    def driver(self) -> drive.Driver:
        os.makedirs(self.paths.dir, exist_ok=True)
        lock = {"driver": "drive-test", "pid": os.getpid()}
        return drive.Driver(self.ctx(), self.paths, lock)

    def step(self, outcome: Any, waited: Optional[Dict[str, Any]] = None) -> Tuple[drive.StepResult, Any]:
        """``start_and_wait("implement")`` with ``subprocess.run`` giving ``outcome`` (or raising it)."""
        driver = self.driver()
        if isinstance(outcome, BaseException):
            run = mock.Mock(side_effect=outcome)
        else:
            run = mock.Mock(return_value=outcome)
        finished = waited or {"id": "implement-1", "status": "succeeded", "stage_exit": 0}
        with (
            mock.patch.object(drive.subprocess, "run", run),
            mock.patch.object(jobs_mod, "wait", return_value=finished) as wait,
            mock.patch.object(drive.Driver, "await_next", return_value=True) as awaited,
        ):
            result = driver.start_and_wait("implement", {})
        self.assertEqual(run.call_args.args[0], driver.argv("implement", {}))
        self.assertEqual(run.call_args.kwargs["timeout"], drive.FOREGROUND_SECONDS)
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        return result, (wait, awaited)

    @staticmethod
    def done(code: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], code, stdout.encode("utf-8"), stderr.encode("utf-8"))

    def test_a_refused_foreground_is_its_exit(self):
        result, (wait, _) = self.step(
            self.done(2, stderr="refusing to implement: the plan is not approved\n")
        )
        self.assertEqual((result.job, result.exit), ("", 2))
        self.assertIn("not approved", result.detail)
        wait.assert_not_called()
        self.assertEqual(
            drive.after_step("implement", result.exit), drive.stop(drive.EXIT_REFUSED, "implement exited 2")
        )

    def test_a_scope_stop_in_the_foreground_is_10(self):
        result, _ = self.step(self.done(10, stderr="scope stop\n"))
        found = drive.after_step("implement", result.exit)
        self.assertEqual(found.exit if found is not None else None, drive.EXIT_SCOPE_STOP)

    def test_a_foreground_that_does_not_return_is_13(self):
        result, (wait, _) = self.step(subprocess.TimeoutExpired(["x"], drive.FOREGROUND_SECONDS))
        self.assertEqual(
            (result.job, result.exit, result.detail), ("", None, "the foreground did not return")
        )
        wait.assert_not_called()
        found = drive.after_step("implement", result.exit)
        self.assertEqual(found.exit if found is not None else None, drive.EXIT_HOST_STEP)

    def test_a_foreground_that_cannot_start_is_refused(self):
        result, _ = self.step(OSError("no such file"))
        self.assertEqual((result.job, result.exit), ("", drive.EXIT_REFUSED))
        self.assertIn("could not start", result.detail)

    def test_a_foreground_that_prints_no_job_is_13(self):
        for stdout in ("not json", "{}", '{"id": ""}', "[1, 2]", ""):
            with self.subTest(stdout=stdout):
                result, (wait, _) = self.step(self.done(0, stdout=stdout))
                self.assertEqual((result.job, result.exit), ("", None))
                self.assertEqual(result.detail, "the foreground printed no job")
                wait.assert_not_called()
                found = drive.after_step("implement", result.exit)
                self.assertEqual(found.exit if found is not None else None, drive.EXIT_HOST_STEP)

    def test_a_job_still_running_at_its_deadline_is_13(self):
        waited = {"id": "implement-1", "status": "running", "waited_out": True}
        result, (wait, awaited) = self.step(self.done(0, stdout='{"id": "implement-1"}'), waited)
        self.assertEqual((result.job, result.exit), ("implement-1", None))
        self.assertEqual(result.detail, "still running at its deadline")
        waited_on, job = wait.call_args.args[:2]
        expected = self.workspace()
        same = os.path.normcase(os.path.realpath(waited_on.root)) == os.path.normcase(
            os.path.realpath(expected.root)
        )
        self.assertTrue(same, (waited_on.root, expected.root))
        self.assertEqual((waited_on.workflow, job), (expected.workflow, "implement-1"))
        awaited.assert_not_called()
        found = drive.after_step("implement", result.exit)
        self.assertEqual(found.exit if found is not None else None, drive.EXIT_HOST_STEP)

    def test_a_finished_job_gives_its_stage_exit(self):
        for finished, expected in (
            ({"id": "implement-1", "status": "failed", "stage_exit": 7}, 7),
            ({"id": "implement-1", "status": "succeeded", "stage_exit": 0}, 0),
            ({"id": "implement-1", "status": "failed"}, 1),
        ):
            with self.subTest(finished=finished):
                result, (_, awaited) = self.step(self.done(0, stdout='{"id": "implement-1"}'), finished)
                self.assertEqual((result.job, result.exit), ("implement-1", expected))
                awaited.assert_called_once_with("implement-1")

    def test_await_next_gives_up_at_its_limit(self):
        driver = self.driver()
        self.offer({"command": "review"}, command="implement")
        begun = time.monotonic()
        self.assertFalse(driver.await_next("implement-9", limit=0.3))
        self.assertLess(time.monotonic() - begun, 10)
        with open(self.paths.log, encoding="utf-8") as handle:
            self.assertIn("no next.json from job implement-9", handle.read())
        issued = {"command": "implement", "args": {}, "exit": 0, "job": "implement-9"}
        ws.write_json(self.workspace().next_path, {"seq": 99, "issued_by": issued, "allowed": []})
        self.assertTrue(driver.await_next("implement-9", limit=0.3))


class JobBound(DriveCase):
    """F7: a detached stage's job carries the bound of every run it may make in series."""

    def test_the_bound_per_stage(self):
        from orchestra import config as config_mod
        from orchestra import stages_design
        from orchestra.stages_build import TEST_TIMEOUT

        ctx = self.ctx()
        slack = jobs_mod.DEADLINE_SLACK_SECONDS
        runs = pipeline.RUNS_PER_SEAT
        review = config_mod.review_timeout(ctx.loaded).seconds
        # The tests' configuration runs the reviewers one after another (helpers.CliCase.configure):
        # the three seats of the round and the security seat it may add (T6), each with no fallback
        # on one vendor, are in series.
        self.assertIs(ctx.loaded.review_settings().get("parallel"), False)
        self.assertEqual(stages_design.job_seconds(ctx, "review", {}), review * runs * 4 + slack)
        with mock.patch.object(ctx.loaded, "review_settings", return_value={"parallel": True}):
            self.assertEqual(stages_design.job_seconds(ctx, "review", {}), review * runs + slack)
        architect = config_mod.run_timeout(ctx.loaded, "architect").seconds
        # The casting judge's two runs, 300 s each, are inside ``design`` too (T6).
        self.assertEqual(stages_design.job_seconds(ctx, "design", {}), architect * runs + 600 + slack)
        with mock.patch.object(stages_design.cast_mod, "judge_seat", return_value={}):
            self.assertEqual(stages_design.job_seconds(ctx, "design", {}), architect * runs + slack)
        implementer = config_mod.run_timeout(ctx.loaded, "implementer").seconds
        with mock.patch.object(stages_design, "_waves", return_value=3):
            self.assertEqual(stages_design.job_seconds(ctx, "implement", {}), implementer * runs * 3 + slack)
        self.assertEqual(stages_design._waves(ctx, {"unit": "a"}), 1)
        commands = len(ctx.loaded.tests_settings().commands)
        self.assertEqual(stages_design.job_seconds(ctx, "test", {}), TEST_TIMEOUT * commands + slack)
        self.assertIsNone(stages_design.job_seconds(ctx, "accept", {}))
        with mock.patch.object(stages_design.cast_mod, "load", side_effect=OSError("gone")):
            self.assertIsNone(stages_design.job_seconds(ctx, "review", {}))

    def test_the_unit_batches_of_a_real_plan(self):
        """F7: ``units.check`` and ``units.schedule`` on a written plan of five independent units, at
        most two a batch: three batches, each every run of the implement seat; no units is one."""
        from test_stages_build import units_plan

        from orchestra import stages_design

        ctx = self.ctx()
        names = ["u%d" % n for n in range(1, 6)]
        plan = units_plan(*[(name, ["src/%s.py" % name], []) for name in names])
        ws.write_text(self.workspace().plan_path, plan)
        settings = ctx.loaded.implementation_settings()._replace(max_parallel=2)
        implementer = pipeline.run_seconds(ctx.loaded, "implement")
        assert implementer is not None
        with mock.patch.object(ctx.loaded, "implementation_settings", return_value=settings):
            self.assertEqual(stages_design._waves(ctx, {}), math.ceil(len(names) / 2))
            self.assertEqual(stages_design._waves(ctx, {"unit": "u1"}), 1)
            self.assertEqual(
                stages_design.job_seconds(ctx, "implement", {}),
                implementer * pipeline.RUNS_PER_SEAT * 3 + jobs_mod.DEADLINE_SLACK_SECONDS,
            )
        ws.write_text(self.workspace().plan_path, PLAN)
        self.assertEqual(stages_design._waves(ctx, {}), 1)
        self.assertEqual(
            stages_design.job_seconds(ctx, "implement", {}),
            implementer * pipeline.RUNS_PER_SEAT + jobs_mod.DEADLINE_SLACK_SECONDS,
        )

    def test_a_chain_of_fallbacks_lengthens_the_bound(self):
        from orchestra import stages_design

        ctx = self.ctx()
        seat = {"provider": "mock", "fallback": [{"provider": "a"}, {"provider": "b"}]}
        with (
            mock.patch.object(stages_design.cast_mod, "seats", return_value=[seat]),
            mock.patch.object(stages_design.cast_mod, "fallback_allow", return_value=["mock", "a", "b"]),
        ):
            three = stages_design.job_seconds(ctx, "design", {})
        with (
            mock.patch.object(stages_design.cast_mod, "seats", return_value=[seat]),
            mock.patch.object(stages_design.cast_mod, "fallback_allow", return_value=["mock", "a"]),
        ):
            two = stages_design.job_seconds(ctx, "design", {})
        assert three is not None and two is not None
        # What is the same for both: the slack, and the casting judge's two runs (T6).
        fixed = jobs_mod.DEADLINE_SLACK_SECONDS + 600
        self.assertEqual((three - fixed) / (two - fixed), 1.5)

    def test_the_detached_job_records_it_and_the_deadline_reads_it(self):
        from orchestra import stages_design

        self.reply("questioner", "No questions.\n")
        code, out, err = run_cli("--json", "questions", "ask", "--detach")
        self.assertEqual(code, 0, out + err)
        job_id = str(json.loads(out)["id"])

        def ended() -> Optional[Dict[str, Any]]:
            job = jobs_mod.read_job(self.workspace(), job_id)
            return job if job is not None and job.get("status") in jobs_mod.FINISHED else None

        job = wait_until(self, ended, "job %s to end" % job_id)
        expected = stages_design.job_seconds(self.ctx(), "questions ask", {})
        self.assertIsNotNone(expected)
        self.assertEqual(job.get(jobs_mod.DEADLINE_KEY), expected)
        self.assertIsNone(job.get("timeout_seconds"), "the run timeout is the worker's, not the bound")
        self.assertEqual(jobs_mod.job_deadline(self.ctx().loaded, job), expected)


# --------------------------------------------------------------------------- real processes


class ProcessCase(CliCase):
    """Every step a real job; the writing seats on the fake writer, cleared in the temp home."""

    _fakewriter: Any = None

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        if self._fakewriter is None:
            self._fakewriter = fakewriter_cleared(self)
        writers = {"implementer": {"provider": FAKEWRITER}, "fixer": {"provider": FAKEWRITER}}
        blocks.setdefault("tests", {"commands": [OK_COMMAND]})
        super().configure(dict(roles or {}, **writers), drop, **blocks)

    def setUp(self) -> None:
        super().setUp()
        self.write(".gitignore", ".venv/\n.dev-orchestra.yaml\n")
        self.write("src/app.py", "print('app')\n")
        self.write("conftest.py", "# shared test setup\n")
        self.commit_all("base")
        self.reply("architect", PLAN)
        self.reply("code_reviewer", "NO_FINDINGS\n")
        self.sentinel = os.path.join(self.tmp, "go-on")

    def tearDown(self) -> None:
        # Before ``CliCase.tearDown`` removes the temporary directory (cleanups run after it).
        self.release_runs()
        super().tearDown()

    def release_runs(self) -> None:
        """Let any held run finish, so no worker outlives the test holding its files."""
        if not os.path.isdir(self.tmp):
            return
        with open(self.sentinel, "w", encoding="utf-8") as handle:
            handle.write("go\n")

    def implementer_edits(self, **edits: Any) -> None:
        with open(os.path.join(self.mock_dir, "implementer.edits.json"), "w", encoding="utf-8") as handle:
            json.dump(edits, handle)

    def ran(self, *argv: str, expected: int = 0) -> str:
        code, out, err = run_cli(*argv)
        self.assertEqual(code, expected, "%s: %s%s" % (" ".join(argv), out, err))
        return out + err

    def next_json(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().next_path, {}) or {}

    def host(self, *argv: str) -> str:
        """Run ``argv`` as the host would, asserting first that ``next.json`` proposes it."""
        if argv[0] == "triage" and "--design" in argv:
            name = "triage --design"
        elif argv[0] in ("questions", "design", "stop", "jobs"):
            name = " ".join(argv[:2])
        else:
            name = argv[0]
        self.assertIn(name, allowed_commands(self.next_json()))
        return self.ran(*argv)

    def to_implement(self) -> None:
        """``start`` to ``design approve`` in this process, the reading seats answering plainly."""
        self.reply("questioner", "No questions.\n")
        self.reply("design_reviewer", "NO_FINDINGS\n")
        self.start()
        self.ran("questions", "ask")
        self.ran("design")
        self.ran("design", "review")
        self.ran("design", "approve", "--note", NOTE)
        self.assertEqual(allowed_commands(self.next_json()), ["implement"])

    def kinds(self) -> List[str]:
        return [str(r.get("kind")) for r in ws.read_jsonl(self.workspace().interventions_path)]

    def store(self) -> home_state.Store:
        return home_state.open_store(self.project)

    def paths(self) -> drive.Paths:
        return drive.paths_of(self.store(), TEST_WORKFLOW)

    def spawn_drive(self) -> subprocess.Popen:
        """``drive`` as a process of its own, as the host's background Bash runs it."""
        log = open(os.path.join(self.tmp, "drive-process.log"), "w", encoding="utf-8")
        self.addCleanup(log.close)
        process = subprocess.Popen(
            [sys.executable, jobs_mod.entry_point(), "drive"],
            cwd=self.project,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(self.reap, process)
        return process

    def reap(self, process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            pass

    def running_step(self) -> Tuple[str, Dict[str, Any]]:
        """The heartbeat's job, once it names one and that job is running."""

        def found() -> Optional[Tuple[str, Dict[str, Any]]]:
            beat = ws.read_json(self.paths().heartbeat, None)
            job_id = str((beat or {}).get("job") or "")
            job = jobs_mod.read_job(self.workspace(), job_id) if job_id else None
            if job is not None and job.get("status") == "running":
                return job_id, job
            return None

        return wait_until(self, found, "the driver's step to be running")

    def job_ended(self, job_id: str) -> Dict[str, Any]:
        def ended() -> Optional[Dict[str, Any]]:
            job = jobs_mod.read_job(self.workspace(), job_id)
            return job if job is not None and job.get("status") in jobs_mod.FINISHED else None

        return wait_until(self, ended, "job %s to end" % job_id)


class DriverLock(ProcessCase):
    """T-D11, T-D15, and a second ``drive`` while one is live."""

    def held_implement(self) -> Tuple[subprocess.Popen, str]:
        """A ``drive`` process whose ``implement`` step is running, held on the sentinel."""
        self.to_implement()
        self.implementer_edits(wait_for=self.sentinel, files={"src/app.py": "print('changed')\n"})
        process = self.spawn_drive()
        job_id, _job = self.running_step()
        return process, job_id

    def test_second_drive_refused_while_live(self):
        process, job_id = self.held_implement()
        code, out, err = run_cli("drive", "status", "--json")
        self.assertEqual(code, 0, out + err)
        found = json.loads(out)
        self.assertEqual((found["state"], found["heartbeat"]["job"]), (drive.RUNNING, job_id))
        code, out, err = run_cli("drive")
        self.assertEqual(code, 2, out + err)
        self.assertIn("another drive is running", err)
        self.assertIsNone(process.poll())

    def test_jobs_cancel_stops_a_step(self):
        """T-D15: ``jobs cancel <heartbeat job>``: the driver stops with 1."""
        process, job_id = self.held_implement()
        self.ran("jobs", "cancel", job_id)
        self.assertEqual(process.wait(timeout=DEADLINE), 1)
        status = ws.read_json(self.paths().status, {}) or {}
        self.assertEqual(status["stop"]["exit"], 1)
        self.assertFalse(os.path.exists(self.paths().lock))

    def test_killed_driver_is_orphaned(self):
        """T-D11: killed mid-step, the driver is ``orphaned``; its job finishes and records; then
        ``drive`` takes over."""
        process, job_id = self.held_implement()
        process.kill()
        process.wait(timeout=60)
        code, out, err = run_cli("drive", "status", "--json")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)["state"], drive.ORPHANED)
        code, out, err = run_cli("drive")
        self.assertEqual(code, 2, out + err)
        self.assertIn("may still be running", err)
        self.release_runs()
        job = self.job_ended(job_id)
        self.assertEqual(job.get("stage_exit"), 0, job)
        state = self.workspace().read_state()
        events = [e for e in state.get("events") or [] if e.get("stage") == "implementer"]
        self.assertEqual(events[-1]["status"], "ok")
        code, out, err = run_cli("drive")
        self.assertEqual(code, 12, out + err)
        self.assertTrue(glob.glob(os.path.join(self.paths().dir, "lock.*.stale")))
        self.assertNotIn(interventions.MANUAL_RERUN, self.kinds())


class RerunAfterStop(ProcessCase):
    def test_rerun_after_scope_stop(self):
        """T-D14: a scope stop, ``stop clear``, ``drive``: one ``scope-stop`` record, no rerun,
        no off-path command."""
        self.to_implement()
        self.implementer_edits(files={"src/app.py": "print('committed')\n"}, commit=True)
        self.ran("drive", expected=10)
        self.host("stop", "clear", "--note", NOTE)
        self.assertEqual(allowed_commands(self.next_json()), ["implement"])
        self.implementer_edits(files={"src/app.py": "print('again')\n"})
        self.ran("drive", expected=12)
        kinds = self.kinds()
        self.assertEqual(kinds.count(interventions.SCOPE_STOP), 1, kinds)
        self.assertNotIn(interventions.MANUAL_RERUN, kinds)
        self.assertNotIn(interventions.OFF_PATH, kinds)


class DriveEndToEnd(ProcessCase):
    def test_full_task_with_zero_wait_loop(self):
        """Stops 6, 11, 5, 14 and 12, each answered with what ``next.json`` proposes; 0 interventions."""
        self.reply("questioner", QUESTION)
        self.reply("design_reviewer", DESIGN_FINDING)
        self.implementer_edits(
            files={"src/app.py": "print('changed')\n", "conftest.py": "# shared test setup, changed\n"}
        )
        self.start()
        exits: List[int] = []

        def drive_once(expected: int) -> None:
            code, out, err = run_cli("drive")
            exits.append(code)
            self.assertEqual(code, expected, out + err)
            self.assertNotEqual((self.next_json().get("issued_by") or {}).get("command"), "drive")

        drive_once(6)
        self.host("questions", "answer", "Q1", "--option", "B")
        drive_once(11)
        found = self.next_json()["allowed"][0]
        self.assertEqual(found["command"], "triage --design")
        self.host("triage", "--design", *found["args"]["ids"], "--status", "rejected", "--note", NOTE)
        drive_once(5)
        self.host("design", "approve", "--note", NOTE)
        drive_once(14)
        self.host("test")
        drive_once(12)
        self.host("accept", "--note", NOTE)
        drive_once(0)
        self.assertEqual(exits, [6, 11, 5, 14, 12, 0])
        self.assertEqual(self.kinds(), [])
        self.assertNotIn(interventions.WAIT_LOOP, self.kinds())


if __name__ == "__main__":
    unittest.main()
