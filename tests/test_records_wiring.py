"""The records wired into the commands (T3 plan, PR 1 part B; the plan's "Tests", PR 1 rows).

``records``, ``interventions`` and ``next_steps`` have their own tests at the
library level; here each row is run through the commands, as a user types
them (``run_cli``), with the stage worker run in this process on its job's
own argv where a row is detached:

* P1, P1b, P2, P2b, P2c: ``off-path-command`` and ``manual-rerun``, by the
  foreground, a detached job, a handler that raises, and ``jobs cancel``;
* P3b, P3d: an edit made by hand is one ``artifact-edit`` at the next verify,
  a refused command leaving ``next.json`` as it was;
* P5, P7, P7b: ``wait-loop``, ``scope-stop`` and the chain's own stop;
* P8, P8b: ``intervene``, and the stop-exempt commands with no git call;
* P10, P11: every command classified, and the approvals mirror;
* N1, N4, N6, N6b, N6c, N7, N8, N9: what writes nothing, or nothing counted.

A fixture that stands for a command the CLI ran is journaled as one
(:func:`journaled`, :func:`as_if`), so only what the test means to count is
counted. Paths are compared after ``realpath``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import types
import unittest
from typing import Any, Dict, Iterator, List, Optional
from unittest import mock

from helpers import SCRIPTS_DIR, IsolatedCase, git_shim, mock_writing, run_cli
from test_acceptance import CommandCase as AcceptCommandCase
from test_commands import DesignCase
from test_review_pipeline2 import PipelineCase
from test_skill2 import parser_commands
from test_stage_worker import StageWorkerCase, _Spawned
from test_stages_build import PLAN, ImplementCase, units_plan

from orchestra import commands, home_state, interventions, next_steps, records, stage_runner, worker
from orchestra import jobs as jobs_mod
from orchestra import workspace as ws
from orchestra.providers import mock as mock_provider

NOTE = "Cleared: the stop was mine to look at."
SECRET_NOTE = "Approved, token ghp_abcdefghijklmnopqrstuv"


# --------------------------------------------------------------------------- reading the records


def lines_of(workspace: ws.Workspace, name: str) -> List[Dict[str, Any]]:
    """Every JSON record of the JSONL file ``name`` (a line that is not one is skipped)."""
    path = os.path.join(workspace.dir, name)
    if not os.path.exists(path):
        return []
    found: List[Dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            with contextlib.suppress(ValueError):
                value = json.loads(line)
                if isinstance(value, dict):
                    found.append(value)
    return found


def kinds_of(workspace: ws.Workspace) -> List[str]:
    return [str(line.get("kind")) for line in lines_of(workspace, ws.INTERVENTIONS_FILE)]


def next_of(workspace: ws.Workspace) -> Dict[str, Any]:
    found = ws.read_json(workspace.next_path, None)
    return found if isinstance(found, dict) else {}


def raw(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def record_bytes(workspace: ws.Workspace) -> Dict[str, Optional[bytes]]:
    """Every record file, every rotated segment and the head, as bytes."""
    names = set(records.RECORD_FILES)
    names.update(n for n in os.listdir(workspace.dir) if records.is_record_file(n))
    found = {name: raw(os.path.join(workspace.dir, name)) for name in sorted(names)}
    found["<head>"] = raw(records.head_path(workspace))
    return found


@contextlib.contextmanager
def journaled() -> Iterator[None]:
    """The writes of a fixture that stands for a CLI command, journaled as the CLI's are."""
    previous = ws.write_hook()
    records.install()
    try:
        yield
    finally:
        ws.set_write_hook(previous)


def as_if(
    workspace: ws.Workspace, command: str, code: int = 0, view: Optional[Dict[str, Any]] = None
) -> None:
    """``next.json`` as ``command``'s ``conclude`` would have left it."""
    issued = {"command": command, "args": {}, "exit": code, "job": None, "session_id": None, "fallback": None}
    allowed = next_steps.propose(view or {}, issued)
    with records.locked(workspace) as held:
        held.commit(next_record=interventions.next_record(workspace, issued, allowed))


def detached(*argv: str) -> Dict[str, Any]:
    """``argv --detach`` with the worker's spawn replaced (it starts nothing); the job recorded."""
    stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
    with mock.patch.object(jobs_mod, "subprocess", stand_in):
        code, out, err = run_cli(*argv, "--detach")
    if code != 0:
        raise AssertionError("%s --detach exited %d: %s%s" % (argv, code, out, err))
    return json.loads(out) if out.startswith("{") else {"id": out.split("as job ", 1)[1].split()[0]}


def run_worker(project: str, job_id: str, workspace: ws.Workspace) -> int:
    """The worker of ``job_id`` on its own argv, in this process, with no SIGTERM handler installed."""
    job = jobs_mod.read_job(workspace, job_id) or {}
    with (
        contextlib.redirect_stderr(io.StringIO()),
        mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
        mock.patch.dict(os.environ),
    ):
        return worker.main(list(job["command"]), root=project)


def cancelled_by_request(workspace: ws.Workspace, job_id: str) -> Dict[str, Any]:
    """What ``jobs.cancel`` leaves of a job it stopped, without signalling anything (the pid is ours)."""

    def cancel(current: Dict[str, Any]) -> None:
        current["status"] = "cancelled"
        current["finished_at"] = ws.utcnow()
        current["error"] = "cancelled by request"

    return jobs_mod.update(jobs_mod.job_path(workspace, job_id), cancel)


def cancel_ending(workspace: ws.Workspace, job_id: str) -> Any:
    """``jobs.cancel_reporting`` for a job this call stopped (:func:`cancelled_by_request`)."""
    return cancelled_by_request(workspace, job_id), True


@contextlib.contextmanager
def failing_conclude(failure: BaseException) -> Iterator[None]:
    """``interventions.conclude`` run for real, its commit raising ``failure`` (a busy lock, a disk error)."""
    real = interventions.conclude

    def concluding(*args: Any, **kwargs: Any) -> Any:
        with mock.patch.object(records.Held, "commit", side_effect=failure):
            return real(*args, **kwargs)

    with mock.patch.object(interventions, "conclude", concluding):
        yield


class _NeverAcquired:
    """``ws.owned_lock`` that never gets its lock, as a holder stuck past the wait would leave it."""

    def __init__(self, path: str, **_: Any) -> None:
        self.path = os.path.abspath(path) + ".lock"
        self.acquired = False

    def __enter__(self) -> "_NeverAcquired":
        return self

    def __exit__(self, *_: Any) -> bool:
        return False


# --------------------------------------------------------------------------- the code half


class TestWhatIsCounted(PipelineCase):
    """P1, P1b, P2, P2b, P2c, P5, N1, N6, N6c, N9, P8b: the code half, through the commands."""

    def setUp(self) -> None:
        super().setUp()
        self.reply("code_reviewer", "NO_FINDINGS\n")

    def kinds(self) -> List[str]:
        return kinds_of(self.workspace())

    def detail(self, kind: str) -> Dict[str, Any]:
        (found,) = [
            line for line in lines_of(self.workspace(), ws.INTERVENTIONS_FILE) if line["kind"] == kind
        ]
        return found["detail"]

    def tested(self) -> None:
        self.change()
        self.run_tests()
        self.assertEqual(self.kinds(), [])

    def test_p1_test_twice_is_one_off_path_command(self):
        self.tested()
        self.run_tests()
        self.assertEqual(self.kinds(), [interventions.OFF_PATH])
        detail = self.detail(interventions.OFF_PATH)
        self.assertEqual((detail["command"], detail["allowed"]), ("test", [{"command": "review"}]))
        self.assertEqual(detail["issued_by"]["command"], "test")

    def test_p2_every_reviewer_failing_then_review_again_is_a_manual_rerun(self):
        self.tested()
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
            self.assertEqual(self.review()[0], 1)
        found = next_of(self.workspace())
        self.assertEqual((found["issued_by"]["exit"], found["allowed"]), (1, []))
        self.assertEqual(self.review()[0], 0)
        self.assertEqual(self.kinds(), [interventions.MANUAL_RERUN])
        detail = self.detail(interventions.MANUAL_RERUN)
        self.assertEqual(
            (detail["command"], detail["failed"]["exit"], detail["failed"]["job"]), ("review", 1, None)
        )

    def test_p2c_after_a_failure_another_command_is_off_path(self):
        self.tested()
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
            self.assertEqual(self.review()[0], 1)
        self.run_tests()
        self.assertEqual(self.kinds(), [interventions.OFF_PATH])
        self.assertEqual(self.detail(interventions.OFF_PATH)["allowed"], [])

    def test_p2c_the_same_command_with_other_key_arguments_is_off_path(self):
        """``implement --unit B`` after ``implement --unit A`` failed: the key arguments, as parsed."""

        def given(*argv: str) -> interventions.Invocation:
            args = commands.build_parser().parse_args(list(argv))
            return interventions.invocation(
                commands.command_name(args), commands._key_args(args), [w for w in argv if w.startswith("--")]
            )

        failed = given("implement", "--unit", "A")
        current = {
            "ts": ws.utcnow(),
            "issued_by": {"command": "implement", "args": dict(failed.args), "exit": 1, "job": None},
            "allowed": [],
        }
        workspace = self.workspace()
        self.assertEqual(
            [k for k, _ in interventions.classify(workspace, given("implement", "--unit", "B"), current)],
            [interventions.OFF_PATH],
        )
        self.assertEqual(
            [k for k, _ in interventions.classify(workspace, given("implement", "--unit", "A"), current)],
            [interventions.MANUAL_RERUN],
        )
        self.assertTrue(given("design", "--detach").detached)

    def test_p1b_p2b_jobs_cancel_is_off_path_and_the_rerun_is_a_manual_rerun(self):
        self.tested()
        job = detached("review")
        workspace = self.workspace()
        found = next_of(workspace)
        self.assertEqual((found["issued_by"]["exit"], found["issued_by"]["job"]), (None, job["id"]))
        self.assertEqual(found["allowed"], [])
        with mock.patch.object(jobs_mod, "cancel_reporting", cancel_ending):
            code, out, err = run_cli("jobs", "cancel", str(job["id"]))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.kinds(), [interventions.OFF_PATH])
        self.assertEqual(self.detail(interventions.OFF_PATH)["command"], "jobs cancel")
        issued = next_of(workspace)["issued_by"]
        self.assertEqual(
            (issued["command"], issued["exit"], issued["job"], issued["cancelled_by"]),
            ("review", 1, job["id"], "jobs cancel"),
        )
        self.assertEqual(next_of(workspace)["allowed"], [])
        self.assertEqual(self.review()[0], 0)
        self.assertEqual(self.kinds(), [interventions.OFF_PATH, interventions.MANUAL_RERUN])
        self.assertEqual(self.detail(interventions.MANUAL_RERUN)["failed"]["job"], job["id"])

    def test_f9_jobs_cancel_whose_records_fail_to_write_keeps_its_result(self):
        """An ``OSError`` writing the cancel's records is a warning; the cancel's output and exit stand."""
        self.tested()
        job = detached("review")
        with (
            mock.patch.object(jobs_mod, "cancel_reporting", cancel_ending),
            failing_conclude(OSError("disk full")),
        ):
            code, out, err = run_cli("jobs", "cancel", str(job["id"]))
        self.assertEqual(code, 0, out + err)
        self.assertIn("the job was cancelled, but its records were not written: disk full", err)
        self.assertIn(str(job["id"]), out)
        self.assertEqual(interventions._observed, {})

    def test_p2b_a_detached_review_whose_worker_exits_1_then_review_again(self):
        self.tested()
        job = detached("review")
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
            self.assertEqual(run_worker(self.project, str(job["id"]), self.workspace()), 1)
        found = next_of(self.workspace())
        self.assertEqual((found["issued_by"]["exit"], found["issued_by"]["job"]), (1, job["id"]))
        self.assertEqual(found["allowed"], [])
        self.assertEqual(self.review()[0], 0)
        self.assertEqual(self.kinds(), [interventions.MANUAL_RERUN])
        self.assertEqual(self.detail(interventions.MANUAL_RERUN)["failed"]["job"], job["id"])

    def test_p2b_a_handler_that_raises_in_the_worker_then_review_again(self):
        from orchestra import stages_review

        def boom(ctx: Any, detach: bool) -> int:
            raise RuntimeError("boom")

        self.tested()
        job = detached("review")
        with mock.patch.dict(stages_review.DETACHABLE, {"review": ("review", boom)}):
            self.assertEqual(run_worker(self.project, str(job["id"]), self.workspace()), 1)
        self.assertEqual(next_of(self.workspace())["issued_by"]["exit"], 1)
        self.assertEqual(self.review()[0], 0)
        self.assertEqual(self.kinds(), [interventions.MANUAL_RERUN])

    def test_p5_jobs_wait_that_runs_out_twice_is_two_wait_loops(self):
        self.tested()
        job = detached("review")
        for _ in range(2):
            self.assertEqual(run_cli("jobs", "wait", str(job["id"]), "--timeout", "0")[0], 4)
        self.assertEqual(self.kinds(), [interventions.WAIT_LOOP] * 2)
        self.assertEqual(
            [line["detail"] for line in lines_of(self.workspace(), ws.INTERVENTIONS_FILE)],
            [{"job": job["id"], "timeout": 0.0}] * 2,
        )
        self.assertNotIn(
            (jobs_mod.read_job(self.workspace(), str(job["id"])) or {}).get("status"), jobs_mod.FINISHED
        )

    def test_n1_read_only_commands_off_the_path_touch_no_record(self):
        self.tested()
        job = detached("review")
        before = record_bytes(self.workspace())
        for argv in (
            ("status",),
            ("status", "--json"),
            ("questions", "show"),
            ("jobs", "list"),
            ("jobs", "show", str(job["id"])),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(*argv)[0], 0)
                self.assertEqual(record_bytes(self.workspace()), before)

    def test_n6_a_gate_refusal_and_a_refusal_after_the_gate_write_no_kind(self):
        self.change()
        workspace = self.workspace()
        before = raw(workspace.next_path)
        # Off the path (``test`` is proposed), and refused by the gate: nothing counted.
        self.assertIn("test", self.refused_untouched(2, "review"))
        self.assertEqual((raw(workspace.next_path), self.kinds()), (before, []))
        # Refused after the gate: the frozen commands edited by hand (``stages_build.test``).
        path = os.path.join(workspace.execution_dir, "test-commands.json")
        ws.write_json(path, {"commands": [["python", "-c", "pass"]]})
        code, out, err = run_cli("test")
        self.assertEqual(code, 2, out + err)
        self.assertEqual(raw(workspace.next_path), before)
        # The edit itself is a fact verify found, kept; no kind of the command's own.
        self.assertEqual(self.kinds(), [interventions.ARTIFACT_EDIT])

    def test_n6c_jobs_start_refusing_or_failing_to_spawn_writes_nothing(self):
        self.tested()
        workspace = self.workspace()

        class _Unspawnable:
            DEVNULL = subprocess.DEVNULL

            @staticmethod
            def Popen(*_args: Any, **_kwargs: Any) -> Any:
                raise OSError("no such interpreter")

        cases = (
            (2, mock.patch.object(jobs_mod, "start", side_effect=ValueError("the job is refused"))),
            (1, mock.patch.object(jobs_mod, "subprocess", _Unspawnable)),
        )
        for expected, patch in cases:
            with self.subTest(expected=expected):
                before = record_bytes(workspace)
                with patch:  # ``test --detach`` is off the path: counted, had its job started
                    code, out, err = run_cli("test", "--detach")
                self.assertEqual(code, expected, out + err)
                self.assertEqual(record_bytes(workspace), before)

    def test_n9_the_records_lock_held_refuses_before_anything_runs(self):
        self.tested()
        before = record_bytes(self.workspace())
        with mock.patch.object(records.ws, "owned_lock", _NeverAcquired):
            code, out, err = run_cli("review")
        self.assertEqual(code, 2, out + err)
        self.assertIn("records lock held", err)
        self.assertEqual(record_bytes(self.workspace()), before)

    def test_n9_a_tracked_write_with_the_lock_busy_is_journaled_late(self):
        self.change()
        real_locked = records.locked

        def busy_in_the_hook(workspace: ws.Workspace) -> Any:
            if getattr(records._local, "in_hook", False):
                raise records.RecordsBusy("pid 1")
            return real_locked(workspace)

        with mock.patch.object(records, "locked", busy_in_the_hook):
            code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        self.assertIn("journaled later", err)
        workspace = self.workspace()
        late = [n for n in lines_of(workspace, ws.CHAIN_FILE) if n.get("late")]
        self.assertEqual([n["file"] for n in late], ["state.json"])
        self.assertEqual(self.kinds(), [])
        self.assertTrue(records.verify(workspace, dry_run=True).clean)

    def test_f8_a_foreground_handler_that_raises(self):
        """The exception reaches the caller; ``next.json`` says the crash; nothing is left over."""
        from orchestra import stages_build

        def boom(ctx: Any, detach: bool) -> int:
            interventions.observe_pending(ctx)
            raise RuntimeError("boom")

        self.tested()
        with mock.patch.object(stages_build, "test", boom):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                run_cli("test")
        found = next_of(self.workspace())
        self.assertEqual(
            (found["issued_by"]["command"], found["issued_by"]["exit"], found["allowed"]), ("test", None, [])
        )
        self.assertIsNone(interventions.current())
        self.assertEqual(interventions._detached, {})
        self.assertEqual(interventions._observed, {})
        # A records failure while concluding does not hide the handler's exception.
        with mock.patch.object(stages_build, "test", boom), failing_conclude(OSError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                run_cli("test")
        self.assertIsNone(interventions.current())
        self.assertEqual(interventions._observed, {})

    def test_f8_a_detached_handler_that_raises_after_its_job_started_keeps_the_job(self):
        from orchestra import stages_build

        def started_then_boom(ctx: Any, detach: bool) -> int:
            self.assertTrue(detach)
            interventions.observe_pending(ctx)
            interventions.note_detached(ctx, "test-started")
            raise RuntimeError("boom")

        self.tested()
        with mock.patch.object(stages_build, "test", started_then_boom):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                run_cli("test", "--detach")
        issued_by = next_of(self.workspace())["issued_by"]
        self.assertEqual(
            (issued_by["command"], issued_by["exit"], issued_by["job"]), ("test", None, "test-started")
        )
        self.assertEqual(interventions._detached, {})

    def test_f10_f12_a_records_failure_at_conclude_leaves_the_exit(self):
        """``RecordsError``, a busy lock or an ``OSError`` at ``conclude``: a warning, exit 0 kept."""
        self.tested()
        for failure in (records.RecordsError("broken"), records.RecordsBusy("pid 1"), OSError("disk full")):
            with self.subTest(failure=type(failure).__name__):
                with failing_conclude(failure):
                    code, out, err = run_cli("test")
                self.assertEqual(code, 0, out + err)
                self.assertIn("this command's records were not written", err)
                self.assertEqual(interventions._observed, {})

    def test_f10_a_view_that_cannot_be_built_proposes_nothing(self):
        from orchestra import status as status_mod

        self.tested()
        with mock.patch.object(status_mod, "proposal_view", side_effect=ValueError("no view")):
            code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        self.assertIn("the next step could not be worked out", err)
        found = next_of(self.workspace())
        self.assertEqual((found["issued_by"]["command"], found["issued_by"]["exit"]), ("test", 0))
        self.assertEqual(found["allowed"], [])

    def test_f7_f9_jobs_cancel_of_a_finished_or_unknown_job_records_nothing(self):
        self.tested()
        job = detached("review")
        workspace = self.workspace()

        def succeeded(current: Dict[str, Any]) -> None:
            current.update(status="succeeded", finished_at=ws.utcnow())

        jobs_mod.update(jobs_mod.job_path(workspace, str(job["id"])), succeeded)
        cases = (
            ("succeeded", lambda: None, str(job["id"]), 0),
            # Cancelled before this call: cancelling it again is no new cancel.
            ("cancelled", lambda: cancelled_by_request(workspace, str(job["id"])), str(job["id"]), 0),
            ("unknown", lambda: None, "no-such-job", 2),
        )
        for label, prepare, job_id, expected in cases:
            with self.subTest(label=label):
                prepare()
                before = record_bytes(workspace)
                code, out, err = run_cli("jobs", "cancel", job_id)
                self.assertEqual(code, expected, out + err)
                self.assertEqual(record_bytes(workspace), before)
                self.assertEqual(interventions._observed, {})
        self.assertEqual(self.kinds(), [])

    def test_p8b_under_a_stop_the_exempt_commands_record_with_no_git_call(self):
        self.tested()
        job = detached("review")
        workspace = self.workspace()
        with journaled():
            stage_runner.record_scope_stop(workspace, self.store, "ref", ["HEAD moved"])
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])
        with (
            git_shim(self) as log,
            mock.patch.object(jobs_mod, "cancel_reporting", cancel_ending),
        ):
            said = run_cli("intervene", "--kind", "hand-git", "--reason", "Reset the branch by hand.")
            self.assertEqual(said[0], 0, said)
            self.assertEqual(run_cli("jobs", "wait", str(job["id"]), "--timeout", "0")[0], 4)
            said = run_cli("jobs", "cancel", str(job["id"]))
            self.assertEqual(said[0], 0, said)
            said = run_cli("stop", "clear", "--note", NOTE)
            self.assertEqual(said[0], 0, said)
            calls = log.calls()
        self.assertEqual(calls, [], "git ran under the stop")
        self.assertEqual(
            self.kinds(),
            [
                interventions.SCOPE_STOP,
                interventions.OUTSIDE_CLI,
                interventions.WAIT_LOOP,
                interventions.OFF_PATH,
            ],
        )
        (line,) = lines_of(workspace, ws.APPROVALS_FILE)
        self.assertEqual((line["gate"], line["note"], line["pin"]), ("stop_clear", NOTE, None))
        self.assertEqual(line["stop"]["kind"], "ref")
        self.assertIsNone(home_state.read_stop(self.store))


# --------------------------------------------------------------------------- the design half


class TestTheDesignHalf(StageWorkerCase):
    """P8, N4, P11, N6b and the redaction refusals, on the design half."""

    def kinds(self) -> List[str]:
        return kinds_of(self.workspace())

    def test_p8_intervene_records_each_kind_and_refuses_what_it_cannot_store(self):
        for kind in interventions.SUB_KINDS:
            code, out, err = run_cli("intervene", "--kind", kind, "--reason", "Did %s by hand." % kind)
            self.assertEqual(code, 0, out + err)
        found = lines_of(self.workspace(), ws.INTERVENTIONS_FILE)
        self.assertEqual([line["kind"] for line in found], [interventions.OUTSIDE_CLI] * 4)
        self.assertEqual([line["detail"]["sub_kind"] for line in found], list(interventions.SUB_KINDS))
        self.assertEqual(found[0]["reason"], "Did hand-git by hand.")
        before = record_bytes(self.workspace())
        for argv in (
            ("intervene", "--kind", "other"),
            ("intervene", "--kind", "other", "--reason", "one line\nand another"),
            ("intervene", "--kind", "hand-everything", "--reason", "Did it."),
            ("intervene", "--kind", "other", "--reason", "token ghp_abcdefghijklmnopqrstuv"),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(*argv)[0], 2)
                self.assertEqual(record_bytes(self.workspace()), before)

    def test_n4_p11_gates_are_never_counted_and_each_leaves_its_approvals_line(self):
        self.assertEqual(run_cli("questions", "ask")[0], 6)
        code, out, err = run_cli("questions", "answer", "Q1", "--text", "Leave them empty.")
        self.assertEqual(code, 0, out + err)
        # Not proposed (``design`` is): a gate, so never counted.
        code, out, err = run_cli("questions", "answer", "Q1", "--revise", "--text", "Backfill them.")
        self.assertEqual(code, 0, out + err)
        workspace = self.workspace()
        with journaled():
            stage_runner.record_scope_stop(workspace, home_state.open_store(self.project), "ref", ["x"])
        code, out, err = run_cli("stop", "clear", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])
        found = lines_of(workspace, ws.APPROVALS_FILE)
        self.assertEqual(
            [(line["gate"], line["note"]) for line in found],
            [
                ("questions_answer", "Leave them empty."),
                ("questions_answer", "Backfill them."),
                ("stop_clear", NOTE),
            ],
        )
        self.assertEqual([line["answer"]["revise"] for line in found[:2]], [False, True])
        for line in found:
            self.assertEqual((line["pin"], line["gate_basis"]), (None, interventions.UNPINNED_BASIS))
            self.assertEqual(
                (line["confirmed_by"], line["turn"], line["turn_source"]), ("human", None, "not exposed")
            )

    def test_n10_a_note_or_text_holding_a_secret_is_refused(self):
        self.assertEqual(run_cli("questions", "ask")[0], 6)
        before = (self.state_bytes(), record_bytes(self.workspace()))
        code, _out, err = run_cli("questions", "answer", "Q1", "--text", "use ghp_abcdefghijklmnopqrstuv")
        self.assertEqual(code, 2, err)
        self.assertIn("holds a secret", err)
        self.assertEqual((self.state_bytes(), record_bytes(self.workspace())), before)

    def test_f11_stop_clear_with_a_secret_in_the_note_is_refused(self):
        self.assertEqual(run_cli("questions", "ask")[0], 6)
        store = home_state.open_store(self.project)
        with journaled():
            stage_runner.record_scope_stop(self.workspace(), store, "ref", ["x"])
        before = (self.state_bytes(), record_bytes(self.workspace()))
        code, _out, err = run_cli("stop", "clear", "--note", SECRET_NOTE)
        self.assertEqual(code, 2, err)
        self.assertIn("holds a secret", err)
        self.assertEqual((self.state_bytes(), record_bytes(self.workspace())), before)
        self.assertIsNotNone(home_state.read_stop(store))

    def test_a_second_different_stop_is_recorded_too(self):
        store = home_state.open_store(self.project)
        with journaled(), mock.patch.object(ws, "utcnow", return_value="2027-01-01T00:00:00Z"):
            stage_runner.record_scope_stop(self.workspace(), store, "ref", ["x"])
            stage_runner.record_scope_stop(self.workspace(), store, "protected", ["y"])
        with journaled():
            stage_runner.record_scope_stop(self.workspace(), store, "workflow", ["z"])
            for kind, detail in (("ref", ["x"]), ("protected", ["y"]), ("workflow", ["z"])):
                stage_runner.record_scope_stop(self.workspace(), store, kind, detail)
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP] * 3)

    def test_n6b_a_worker_refused_in_checked_writes_next_json_at_that_exit(self):
        job = self.detach("questions", "ask")
        ws.write_text(str(job["prompt_file"]), '{"stage": "design", "args": {}}')
        self.assertEqual(self.run_worker(job)[0], 2)
        found = next_of(self.workspace())
        self.assertEqual(
            (found["issued_by"]["command"], found["issued_by"]["exit"], found["issued_by"]["job"]),
            ("questions ask", 2, job["id"]),
        )
        self.assertEqual(found["allowed"], [{"command": "questions ask"}])
        self.assertEqual(self.kinds(), [])

        job = self.detach("questions", "ask")
        with journaled():
            stage_runner.record_scope_stop(
                self.workspace(), home_state.open_store(self.project), "ref", ["x"]
            )
        self.assertEqual(self.run_worker(job)[0], 10)
        found = next_of(self.workspace())
        self.assertEqual((found["issued_by"]["exit"], found["issued_by"]["job"]), (10, job["id"]))
        self.assertEqual(found["allowed"], [{"command": "stop clear", "gate": True}])
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])


class TestDesignApproveWithASecret(DesignCase):
    """F11: ``design approve --note`` holding a secret, past the gate: refused, nothing stored."""

    def test_refused_and_nothing_written(self):
        self.reviewed()
        self.accept_all()
        workspace = self.workspace()
        before = (self.state_bytes(), record_bytes(workspace))
        code, _out, err = run_cli("design", "approve", "--note", SECRET_NOTE)
        self.assertEqual(code, 2, err)
        self.assertIn("holds a secret", err)
        self.assertEqual((self.state_bytes(), record_bytes(workspace)), before)
        self.ok("design", "approve", "--note", NOTE)  # the gate itself let it through


class TestAcceptWithASecret(AcceptCommandCase):
    """F11: ``accept --note`` holding a secret, past the gate: refused, nothing stored."""

    def test_refused_and_nothing_written(self):
        workspace = self.workspace()
        before = (self.state_bytes(), record_bytes(workspace))
        code, _out, err = run_cli("accept", "--note", SECRET_NOTE)
        self.assertEqual(code, 2, err)
        self.assertIn("holds a secret", err)
        self.assertEqual((self.state_bytes(), record_bytes(workspace)), before)
        self.assertEqual(run_cli("accept", "--note", "ok")[0], 0)  # the gate itself let it through


class TestInterveneWithoutAWorkflow(IsolatedCase):
    """F15: ``intervene`` with no workflow to record in: refused, and nothing made."""

    def files(self) -> List[str]:
        found = []
        for parent, dirs, names in os.walk(self.project):
            dirs[:] = [d for d in dirs if d != "objects"]
            found += [os.path.relpath(os.path.join(parent, n), self.project) for n in names]
        return sorted(found)

    def test_in_a_repository_with_no_workflow(self):
        self.init_git_repo()
        before = self.files()
        code, out, err = run_cli("intervene", "--kind", "other", "--reason", "x")
        self.assertEqual(code, 2, out + err)
        self.assertEqual(self.files(), before)
        self.assertFalse(os.path.exists(os.path.join(self.project, ".git", "dev-orchestra")))

    def test_outside_any_repository(self):
        before = self.files()
        code, out, err = run_cli("intervene", "--kind", "other", "--reason", "x")
        self.assertEqual(code, 2, out + err)
        self.assertEqual(self.files(), before)


def command_names() -> List[str]:
    """Every command the parser takes, as ``commands.command_name`` names it."""
    return [*parser_commands(), "triage --design", "triage --confirm"]


class TestEveryCommandIsClassified(unittest.TestCase):
    """P10: the parser walked; no command it takes is missing from the class table."""

    def test_the_parser_walk_finds_no_unclassified_command(self):
        found = command_names()
        for name in ("start", "design approve", "triage --design", "triage", "jobs cancel", "intervene"):
            self.assertIn(name, found)
        self.assertEqual([name for name in found if interventions.command_class(name) is None], [])
        self.assertIn("intervene", commands.STOP_EXEMPT)


# --------------------------------------------------------------------------- the guarded runs


class GuardedCase(ImplementCase):
    """An approved plan, as ``design approve`` would leave it: journaled, ``implement`` proposed."""

    def approve(self, text: str = PLAN) -> None:
        with journaled():
            super().approve(text)
        as_if(self.workspace(), "design approve")

    def kinds(self) -> List[str]:
        return kinds_of(self.workspace())

    def stops(self) -> List[Dict[str, Any]]:
        return [
            line["detail"]
            for line in lines_of(self.workspace(), ws.INTERVENTIONS_FILE)
            if line["kind"] == interventions.SCOPE_STOP
        ]


class TestScopeStops(GuardedCase):
    """P7, P7b, P3b, P3d, N7, N8."""

    def setUp(self) -> None:
        super().setUp()
        self.write("src/b.py", "b = 1\n")
        self.commit_all("b")

    def test_p7_n12a_a_role_that_commits_is_one_scope_stop(self):
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('committed')\n"}, commit=True)
        code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])
        self.assertEqual(self.stops()[0]["stop_kind"], "ref")
        self.assertEqual(next_of(self.workspace())["allowed"], [{"command": "stop clear", "gate": True}])

    def test_p7_n12b_a_unit_that_commits_is_one_scope_stop(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        edits = {
            "alpha": {"files": {"src/app.py": "print('alpha')\n"}, "commit": True},
            "beta": {"files": {"src/b.py": "b = 2\n"}},
        }
        with self.by_place("implementer", edits):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])

    def test_n7_a_clean_two_unit_batch_stops_nothing_and_counts_nothing(self):
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.edits("implementer", files={"src/app.py": "print('alpha')\n", "src/b.py": "b = 2\n"})
        code, out, err, inline = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(inline.codes, [0, 0])
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertEqual(self.kinds(), [])
        self.assertEqual(next_of(self.workspace())["allowed"], [{"command": "test"}])
        self.assertTrue(records.verify(self.workspace(), dry_run=True).clean)

    def chain_broken_by(self, relative: str, text: str) -> Dict[str, Any]:
        """``implement`` whose role writes ``text`` to ``relative``: the stop, checked to be the chain's."""
        self.approve()
        self.edits("implementer", files={relative: text})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual(stop.get("kind"), "protected", stop)
        self.assertEqual(stop["detail"]["chain"], "broken", stop)
        workspace = self.workspace()
        self.assertTrue(os.path.exists(os.path.join(workspace.dir, "chain.broken-1.jsonl")))
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])
        self.assertEqual(self.stops()[0]["stop_kind"], "protected")
        # Nothing more at the next verify: the segment was rotated with the stop.
        self.assertTrue(records.verify(workspace, dry_run=True).clean)
        self.assertEqual(run_cli("stop", "clear", "--note", NOTE)[0], 0)
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])
        return stop

    def test_p7b_a_role_that_edits_interventions_jsonl(self):
        workspace = self.workspace()
        stop = self.chain_broken_by(self.relative(workspace.interventions_path), "forged\n")
        self.assertEqual(stop["detail"]["files"], [ws.INTERVENTIONS_FILE])

    def test_p7b_a_role_that_edits_next_json(self):
        stop = self.chain_broken_by(self.relative(self.workspace().next_path), "{}\n")
        self.assertEqual(stop["detail"]["files"], [ws.NEXT_FILE])

    def test_p7b_a_role_that_edits_the_head(self):
        head = os.path.realpath(records.head_path(self.workspace()))
        relative = os.path.relpath(head, os.path.realpath(self.project)).replace(os.sep, "/")
        stop = self.chain_broken_by(relative, "{}\n")
        self.assertEqual(stop["detail"]["files"], ["head"])

    def test_p3b_the_approved_plan_edited_then_implement_is_one_artifact_edit(self):
        self.approve()
        workspace = self.workspace()
        before = raw(workspace.next_path)
        ws.write_text(workspace.plan_path, PLAN + "\nOne more step.\n")
        with mock_writing():
            self.assertIn("plan-changed", self.refused_untouched(5, "implement"))
        self.assertEqual(self.kinds(), [interventions.ARTIFACT_EDIT])
        found = lines_of(workspace, ws.INTERVENTIONS_FILE)[0]["detail"]
        self.assertEqual(found["path"], "plan.md")
        self.assertEqual(raw(workspace.next_path), before)

    def test_p3b_a_pinned_gate_record_edited_then_a_refusal_is_one_artifact_edit(self):
        self.approve()
        workspace = self.workspace()
        before = raw(workspace.next_path)
        state = self.state()
        state["design_approval"]["note"] = "Approved: something else."
        workspace.write_state(state)
        with mock_writing():
            self.assertIn("gate record edited", self.refused_untouched(2, "implement"))
        self.assertEqual(self.kinds(), [interventions.ARTIFACT_EDIT])
        self.assertEqual(lines_of(workspace, ws.INTERVENTIONS_FILE)[0]["detail"]["path"], "state.json")
        self.assertEqual(raw(workspace.next_path), before)

    def test_p3d_the_plan_edited_during_a_detached_implement(self):
        self.approve()
        workspace = self.workspace()
        self.edits("implementer", files={self.relative(workspace.plan_path): "# Edited by the role\n"})
        job = detached("implement")
        with mock_writing():
            self.assertEqual(run_worker(self.project, str(job["id"]), workspace), 10)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "workflow")
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP])
        found = next_of(workspace)
        self.assertEqual((found["issued_by"]["exit"], found["issued_by"]["job"]), (10, job["id"]))
        code, out, err = run_cli("stop", "clear", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.kinds(), [interventions.SCOPE_STOP, interventions.ARTIFACT_EDIT])
        self.assertEqual(lines_of(workspace, ws.INTERVENTIONS_FILE)[1]["detail"]["path"], "plan.md")
        # ``stop clear`` proposes the command the stop interrupted.
        self.assertEqual(next_of(workspace)["allowed"], [{"command": "implement"}])
        self.assertTrue(records.verify(workspace, dry_run=True).clean)

    def test_n8_record_writes_during_a_guarded_run_stop_nothing(self):
        """``intervene`` (its own process) and a ``jobs cancel``-shaped commit while the role runs."""
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        workspace = self.workspace()
        real_apply = mock_provider._apply_edits
        entry = os.path.join(SCRIPTS_DIR, "dev_orchestra2.py")

        def apply(name: str, cwd: str) -> None:
            real_apply(name, cwd)
            done = subprocess.run(
                [
                    sys.executable,
                    entry,
                    "intervene",
                    "--kind",
                    "hand-worktree",
                    "--reason",
                    "Made one by hand.",
                ],
                cwd=self.project,
                capture_output=True,
                text=True,
                check=False,
            )
            assert done.returncode == 0, done.stdout + done.stderr
            issued = {"command": "review", "args": {}, "exit": 1, "job": "j1", "cancelled_by": "jobs cancel"}
            with records.locked(workspace) as held:
                held.commit(next_record=interventions.next_record(workspace, issued, []))

        with mock.patch.object(mock_provider, "_apply_edits", apply):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertIn(interventions.OUTSIDE_CLI, self.kinds())
        self.assertNotIn(interventions.SCOPE_STOP, self.kinds())


if __name__ == "__main__":
    unittest.main()
