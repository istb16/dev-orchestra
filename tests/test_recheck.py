"""The re-check of a delegated approval on what the writers really changed.

:meth:`RecheckCase.delegate` writes a delegated approval through
``approval.record``, of plans the bar of ``design delegate`` would refuse too;
the command itself is ``test_approver``'s.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import unittest
from typing import Any, Callable, ContextManager, Dict, Iterator, List, Optional, Tuple
from unittest import mock

from helpers import mock_writing, run_cli
from test_commands import QUESTION
from test_stages_build import NOTE, PLAN, ImplementCase, units_plan

from orchestra import approval as approval_mod
from orchestra import (
    delegation,
    diffcheck,
    fix_states,
    home_state,
    instructions,
    stage_context,
    stage_gate,
    stage_runner,
    stages_build,
    stages_design,
    stop_kinds,
    units_merge,
    units_run,
)
from orchestra import ledger as ledger_mod
from orchestra import units as units_mod
from orchestra import workspace as ws

APPROVE_NOTE = "Approved: that setting may change."
CONFIG = "src/config.py"

#: The approver's words, which no record or prompt may give as the human's.
REASON = "Small, reviewed, and easy to undo."
ANSWER: Dict[str, Any] = {
    "verdict": "approve",
    "scores": {"scope": 5, "risk": 4},
    "unresolved": [],
    "reason": REASON,
}
DELEGATION: Dict[str, Any] = {
    "answer": ANSWER,
    "conditions": [{"name": "paths", "ok": True, "why": ""}],
    "approver": {"provider": "mock", "model": "mock-1", "session_id": "approver-session"},
}


def plan_of(*paths: str) -> str:
    listed = "".join("- `%s`\n" % path for path in paths)
    return "# Plan\n\n## Proposed Change\nPrint something else.\n\n## Files to Modify\n%s" % listed


TOUCHES_CONFIG = plan_of("src/app.py", CONFIG)
TWO_UNITS = units_plan(("alpha", ["src/app.py"], []), ("beta", [CONFIG], []))
UNIT_EDITS: Dict[str, Dict[str, Any]] = {
    "alpha": {"files": {"src/app.py": "print('alpha')\n"}},
    "beta": {"files": {CONFIG: "LIMIT = 2\n"}},
}


class RecheckCase(ImplementCase):
    """A delegated approval of a plan of the test's choosing."""

    def setUp(self) -> None:
        super().setUp()
        self.write(CONFIG, "LIMIT = 1\n")
        self.commit_all("config")
        self.starts_here()

    def ok(self, *argv: str) -> Tuple[str, str]:
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 0, "%s: %s%s" % (argv, out, err))
        return out, err

    def designed(self, text: str) -> None:
        """``design`` and ``design review``: a plan ``design approve`` accepts."""
        self.reply("architect", text)
        self.reply("design_reviewer", "NO_FINDINGS\n")
        self.ok("design")
        self.ok("design", "review")

    def delegate(self, text: str = PLAN, pinned: bool = True, designed: bool = False) -> Dict[str, Any]:
        workspace = self.workspace()
        if designed:
            self.designed(text)
        else:
            ws.write_text(workspace.plan_path, text)
        _, digest = approval_mod.read_plan(workspace)
        found = diffcheck.approved_set(text, units_mod.known_files(self.project))
        name = workspace.workflow

        def pin(entry: Dict[str, Any]) -> None:
            home_state.record_gate(self.store, name, approval_mod.STAGE, entry)

        return approval_mod.record(
            workspace,
            digest,
            [],
            None,
            approval_mod.design_round(workspace),
            True,
            note=None,
            pin=pin if pinned else None,
            extra={"approved_set": found.to_dict()},
            delegation=DELEGATION,
        )

    def context(self) -> stage_context.Context:
        return stage_context.open_context(self.project)

    def recheck(self) -> Any:
        return self.state().get(stop_kinds.RECHECK)

    def assert_recheck(self, status: Optional[str], *paths: str) -> None:
        """The record's status and matched paths, and that the home pinned that very record."""
        found = self.recheck()
        self.assertEqual((found or {}).get("status"), status, found)
        self.assertEqual([item["path"] for item in (found or {}).get("matched") or []], list(paths))
        name = self.workspace().workflow
        self.assertEqual(home_state.gate_problem(self.store, name, stop_kinds.RECHECK, found), "")

    def set_recheck(self, status: Optional[str]) -> Any:
        """Put the record there as a run before this one would have left it; the record."""
        value = stages_design.recheck_value("a" * 64, status, head=self.head()) if status else None
        stages_design.write_recheck(self.context(), value)
        return value

    def head(self) -> str:
        return ws.git(["rev-parse", "HEAD"], self.project)[1].strip()

    @contextlib.contextmanager
    def unpinnable(self, after: int = 0) -> Iterator[None]:
        """The home refuses to pin the re-check, once it has pinned it ``after`` times."""
        real = home_state.record_gate
        pinned: List[str] = []

        def record_gate(store: Any, workflow: str, name: str, value: Any) -> str:
            if name == stop_kinds.RECHECK:
                if len(pinned) >= after:
                    raise OSError("read-only home")
                pinned.append(name)
            return real(store, workflow, name, value)

        with mock.patch.object(home_state, "record_gate", record_gate):
            yield

    def spent(self) -> Tuple[Any, int]:
        """The implementer attempts left, and the runs charged."""
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        return book.remaining("implementer"), int(book.load().get("total_delegated_runs") or 0)

    def mirrored(self, gate: str) -> List[Dict[str, Any]]:
        lines = ws.read_jsonl(self.workspace().approvals_path)
        return [line for line in lines if line.get("gate") == gate]

    def proposed(self) -> List[str]:
        allowed = ws.read_json(self.workspace().next_path)["allowed"]
        return [entry["command"] for entry in allowed]

    def text_of(self, path: str) -> str:
        return ws.read_text(os.path.join(self.project, *path.split("/")))

    def writes_config(self) -> None:
        self.edits("implementer", files={CONFIG: "LIMIT = 2\n"})

    def failed_in_place(self, designed: bool = False) -> str:
        """A delegated run in place that changed a config file; what it said."""
        self.delegate(TOUCHES_CONFIG, designed=designed)
        self.writes_config()
        code, out, err, _ = self.implement()
        self.assertEqual(code, 5, out + err)
        self.assert_recheck("failed", CONFIG)
        return err

    def killed(self) -> None:
        """An in-place run that wrote and never came back to be checked."""
        real = stages_build._run_writing

        def run(*args: Any) -> Any:
            real(*args)
            raise RuntimeError("killed")

        with mock.patch.object(stages_build, "_run_writing", run), self.assertRaises(RuntimeError):
            self.implement()

    def stopped_outside_plan(self) -> None:
        self.edits("implementer", files={CONFIG: "LIMIT = 2\n", "other.py": "x\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        self.assert_recheck("pending")
        self.ok("stop", "clear", "--note", NOTE)
        self.assert_recheck("pending")


class TestInPlace(RecheckCase):
    def test_recheck_in_place(self):
        with self.subTest(change="delegable"):
            self.delegate()
            self.edits("implementer", files={"src/app.py": "print('changed')\n"})
            code, out, err, _ = self.implement()
            self.assertEqual(code, 0, out + err)
            self.assert_recheck("passed")
            self.assertEqual(
                self.recheck()["approval"], home_state.digest_of(self.state()[approval_mod.STAGE])
            )
            self.assertEqual([line["recheck"] for line in self.mirrored("design_recheck")], [self.recheck()])
            self.ok("test")
        with self.subTest(change="a config file"):
            said = self.failed_in_place()
            for words in (CONFIG, "plan.md", "design approve", "start a new run"):
                self.assertIn(words, said)
            self.assertEqual(self.text_of(CONFIG), "LIMIT = 2\n", "the edits stay")
            self.assertEqual(self.events("implementer")[-1]["status"], "ok")
            (pair,) = self.recheck()["trees"]
            self.assertIn("git diff %s %s" % tuple(pair), said)
            shown = ws.git(["diff", "--name-only", *pair], self.project)[1].split()
            self.assertEqual(shown, [CONFIG])
            self.assertIn(CONFIG, self.refused_untouched(5, "test"))

    def test_a_human_approval_has_no_recheck(self):
        self.approve(TOUCHES_CONFIG)
        self.writes_config()
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertIsNone(self.recheck())
        self.assertEqual(self.mirrored("design_recheck"), [])

    def test_recheck_rename_both_names(self):
        for old, new, matched in (
            ("src/app.py", "src/settings.py", "src/settings.py"),
            (CONFIG, "src/limits.py", CONFIG),
        ):
            with self.subTest(old=old, new=new):
                self.delegate(plan_of(old, new))
                self.edits("implementer", rename={old: new})
                code, out, err, _ = self.implement()
                self.assertEqual(code, 5, out + err)
                self.assert_recheck("failed", matched)
                self.set_recheck(None)

    def test_a_failed_run_is_checked_too(self):
        self.delegate(TOUCHES_CONFIG)
        self.writes_config()
        self.reply("implementer", "Done, with no last section.\n")
        code, out, err, _ = self.implement()
        self.assertEqual(code, 5, out + err)
        self.assertEqual(self.events("implementer")[-1]["status"], "failed")
        self.assert_recheck("failed", CONFIG)

    def test_a_result_the_home_cannot_pin_stays_pending(self):
        self.delegate()
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        with self.unpinnable(after=1):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 5, out + err)
        self.assertIn("stays pending", err)
        self.assert_recheck("pending")
        self.refused_untouched(5, "test")


class TestBatch(RecheckCase):
    def test_a_refused_unit_beside_one_that_ran(self):
        """Only a batch with every unit refused changed nothing: the other unit's edits are still judged."""
        self.delegate(TWO_UNITS)
        real_guarded = stage_runner.guarded

        def guarded(workspace: Any, store: Any, kind: str, cwd: str, *args: Any, **kwargs: Any) -> Any:
            if kind == "unit" and "alpha" in os.path.basename(cwd):
                raise stage_runner.GuardError("cannot guard")
            return real_guarded(workspace, store, kind, cwd, *args, **kwargs)

        with (
            mock.patch.object(stage_runner, "guarded", guarded),
            self.by_place("implementer", UNIT_EDITS),
        ):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 5, out + err)
        self.assert_recheck("failed", CONFIG)
        self.assertEqual(self.statuses(), {"alpha": "failed", "beta": "succeeded"})
        with mock_writing():
            self.refused_untouched(5, "implement")
        self.assertEqual(self.statuses(), {"alpha": "failed", "beta": "succeeded"})
        self.assertEqual(self.text_of(CONFIG), "LIMIT = 1\n")

    def test_recheck_batch_not_merged(self):
        self.delegate(TWO_UNITS, designed=True)
        with self.by_place("implementer", UNIT_EDITS):
            code, out, err, inline = self.implement()
        self.assertEqual(code, 5, out + err)
        self.assertEqual(inline.codes, [0, 0])
        self.assert_recheck("failed", CONFIG)
        self.assertEqual(self.statuses(), {"alpha": "succeeded", "beta": "succeeded"})
        self.assertEqual([e["unit"] for e in self.events("implementer")], ["alpha", "beta"])
        self.assertEqual(
            (self.text_of("src/app.py"), self.text_of(CONFIG)), ("print('app')\n", "LIMIT = 1\n")
        )
        ledger, runs = self.state()["ledger"], len(self.traced())
        self.ok("design", "approve", "--note", APPROVE_NOTE)
        self.assertEqual(self.proposed(), ["implement"], "units are left to merge")
        code, out, err, inline = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual((inline.codes, len(self.traced())), ([], runs), "a provider was called again")
        self.assertEqual(self.state()["ledger"], ledger)
        self.assertEqual(len(self.events("implementer")), 2)
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "merged"})
        self.assertEqual(self.text_of(CONFIG), "LIMIT = 2\n")
        self.assertEqual(self.proposed(), ["test"])
        self.ok("design", "approve", "--note", APPROVE_NOTE)
        self.assertEqual(self.proposed(), ["test"], "the units' code is this plan's")

    def test_what_changes_after_the_check_is_not_merged(self):
        """A process a unit left behind writes on: only the tree that was checked is merged."""
        self.approve(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        real_check = stage_runner.check_units

        def check(workspace: Any, store: Any, batch: Any, places: Any, *args: Any) -> Any:
            found = real_check(workspace, store, batch, places, *args)
            for place in places:
                ws.write_text(os.path.join(place.cwd, "src", "late.py"), "late = 1\n")
            return found

        edits = {
            "alpha": {"files": {"src/app.py": "print('changed')\n"}},
            "beta": {"files": {"src/b.py": "b = 2\n"}},
        }
        with mock.patch.object(stage_runner, "check_units", check), self.by_place("implementer", edits):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.text_of("src/b.py"), "b = 2\n")
        self.assertFalse(os.path.exists(os.path.join(self.project, "src", "late.py")))
        trees = {event["unit"]: event["result_tree"] for event in self.events("implementer")}
        self.assertEqual({name: record["result_tree"] for name, record in self.units().items()}, trees)

    def test_two_waves_that_pass_are_merged(self):
        self.delegate(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], ["alpha"])))
        self.edits("implementer", files={"src/b.py": "b = 2\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assert_recheck("passed")
        self.assertEqual(len(self.mirrored("design_recheck")), 2, "one line per batch")
        self.ok("test")

    def test_recheck_merge_only_continue(self):
        self.delegate(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        edits = {
            "alpha": {"files": {"src/app.py": "print('alpha')\n"}},
            "beta": {"files": {"src/app.py": "print('beta')\n", "src/b.py": "b = 2\n"}},
        }
        with self.by_place("implementer", edits):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 7, out + err)
        self.assert_recheck("passed")
        before = self.recheck()
        self.write("src/app.py", "print('alpha and beta')\n")
        code, out, err, _ = self.implement("--continue")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.recheck(), before)
        self.ok("test")


class TestTheHold(RecheckCase):
    """What a pending or failed re-check refuses, and that nothing but the human ends it."""

    def assert_nothing_runs(self, *argv: str) -> str:
        runs = len(self.traced())
        with mock_writing():
            said = self.refused_untouched(5, *argv)
        self.assertEqual(len(self.traced()), runs)
        return said

    def test_recheck_failed_is_sticky(self):
        self.failed_in_place()
        commands = (("implement",), ("implement", "--unit", "alpha"), ("implement", "--continue"))
        for argv in commands:
            with self.subTest(argv=argv):
                self.assertIn(CONFIG, self.assert_nothing_runs(*argv))
        self.assertIn("nothing to clear", self.refused_untouched(2, "stop", "clear", "--note", NOTE))
        ws.write_text(self.workspace().plan_path, PLAN)
        for argv in commands:
            with self.subTest(argv=argv, plan="edited by hand"):
                self.assertIn(CONFIG, self.assert_nothing_runs(*argv))
        for text in (TOUCHES_CONFIG, PLAN):
            with self.subTest(argv="design delegate", plan=text):
                ws.write_text(self.workspace().plan_path, text)
                runs, ledger = len(self.traced()), self.state().get("ledger")
                before = self.state()[approval_mod.STAGE]
                code, out, err = run_cli("design", "delegate")
                self.assertEqual(code, 5, out + err)
                self.assertIn("only a human", err)
                self.assertEqual((len(self.traced()), self.state().get("ledger")), (runs, ledger))
                self.assertEqual(self.state()[approval_mod.STAGE], before)
        self.assert_recheck("failed", CONFIG)

    def test_recheck_refuses_each_later_stage(self):
        self.delegate()
        self.implemented()
        for status in ("pending", "failed"):
            self.set_recheck(status)
            for argv in (("test",), ("review",), ("fix",), ("accept", "--note", NOTE)):
                with self.subTest(status=status, argv=argv):
                    why = "only a human" if status == "failed" else "ended before"
                    self.assertIn(why, self.assert_nothing_runs(*argv))
        # The same record under the human's own approval holds nothing.
        self.approve()
        self.ok("test")

    def test_pending_recheck_blocks(self):
        with self.subTest(after="a scope stop"):
            self.delegate()
            self.stopped_outside_plan()
            self.assertIn("ended before", self.assert_nothing_runs("implement"))
        with self.subTest(after="a kill"):
            self.set_recheck(None)
            self.git("checkout", "--", ".")
            os.remove(os.path.join(self.project, "other.py"))
            self.writes_config()
            self.delegate(TOUCHES_CONFIG)
            self.killed()
            self.assert_recheck("pending")
            self.assertIn("ended before", self.assert_nothing_runs("implement"))

    def test_a_record_that_cannot_be_read_is_pending(self):
        for value in ("x", [], {}, {"status": "fine"}, {"status": None, "matched": 3, "trees": [1, ["a"]]}):
            with self.subTest(value=value):
                found = stop_kinds.read_recheck({stop_kinds.RECHECK: value})
                assert found is not None
                self.assertEqual((found.status, found.holds, found.diffs), ("pending", True, ()))
        self.assertIsNone(stop_kinds.read_recheck({}))

    def test_design_refused_after_reapproval(self):
        self.failed_in_place(designed=True)
        self.assertIn("start a new run", self.refused_untouched(2, "design"))
        self.ok("design", "approve", "--note", APPROVE_NOTE)
        self.assertIn("start a new run", self.refused_untouched(2, "design"))
        with self.subTest(only="a re-check record"):
            state = self.state()
            state["events"] = [e for e in state["events"] if e.get("stage") != "implementer"]
            self.workspace().write_state(state)
            self.assertIn("start a new run", self.refused_untouched(2, "design"))


class TestEarlyExits(RecheckCase):
    """No writer changed anything: the status is what it was."""

    def assert_unchanged(self, text: str, expected: int, *patches: Callable[[], ContextManager[Any]]) -> None:
        for before in (None, "passed"):
            with self.subTest(before=before):
                self.delegate(text + "\n<!-- %s -->\n" % before)
                value = self.set_recheck(before)
                patched = [each() for each in patches]
                for each in patched:
                    each.__enter__()
                try:
                    code, out, err, _ = self.implement()
                finally:
                    for each in reversed(patched):
                        each.__exit__(None, None, None)
                self.assertEqual(code, expected, out + err)
                self.assertEqual(self.recheck(), value)
                self.assert_recheck(before)
                self.drop_units()

    def drop_units(self) -> None:
        """Forget the units a cancelled batch left, so the next case may claim its own."""
        for record in self.units().values():
            if os.path.isdir(str(record.get("worktree") or "")):
                self.git("worktree", "remove", "--force", str(record["worktree"]))
        path = os.path.join(self.workspace().execution_dir, "units.json")
        if os.path.isfile(path):
            os.remove(path)

    def test_recheck_early_exits(self):
        def patched(where: Any, name: str, **kwargs: Any) -> Callable[[], ContextManager[Any]]:
            return lambda: mock.patch.object(where, name, **kwargs)

        launch = patched(stages_build, "launch_problems", return_value=["no launching here"])
        no_text = patched(
            stages_build,
            "implementer_prompt",
            side_effect=instructions.InstructionsError("not the frozen one"),
        )
        spent = patched(stages_build._Spending, "spend", return_value=3)
        guard = patched(stage_runner, "guarded", side_effect=stage_runner.GuardError("cannot guard"))
        claim = patched(units_run, "claim", side_effect=units_run.Refused("not now"))
        no_worker = patched(stages_build._UnitsRun, "start", return_value={"alpha": "job-1"})
        late = patched(stages_build.jobs_mod, "wait_many", return_value=[{"id": "job-1", "waited_out": True}])
        units = units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], []))
        for name, text, expected, patches in (
            ("launch refusal", PLAN, 2, [launch]),
            ("instructions error", PLAN, 2, [no_text]),
            ("spent budget", PLAN, 3, [spent]),
            ("GuardError", PLAN, 2, [guard]),
            ("claim refusal", units, 2, [claim]),
            ("launch refusal of a unit", units, 2, [launch]),
            ("spent budget of a batch", units, 3, [spent]),
            ("GuardError of every unit", units, 1, [guard]),
            ("batch timeout", units, 1, [no_worker, late]),
        ):
            with self.subTest(exit=name):
                self.assert_unchanged("%s\n<!-- %s -->" % (text, name), expected, *patches)

    def test_a_timeout_with_a_unit_in_place_stays_pending(self):
        self.delegate(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], ["alpha"])))
        late = [{"id": "job-1", "waited_out": True}]
        with (
            mock.patch.object(stages_build._UnitsRun, "start", return_value={"alpha": "job-1"}),
            mock.patch.object(stages_build.jobs_mod, "wait_many", return_value=late),
        ):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 1, out + err)
        self.assert_recheck("pending")

    def test_a_record_the_home_cannot_pin_runs_nothing(self):
        for name, text in (("in place", PLAN), ("a batch", TWO_UNITS)):
            with self.subTest(run=name):
                self.delegate(text)
                before = self.spent()
                with self.unpinnable():
                    code, out, err, _ = self.implement()
                self.assertEqual(code, 2, out + err)
                self.assertIn("read-only home", err)
                self.assertEqual(self.traced(), [])
                self.assertIsNone(self.recheck())
                self.assertEqual(self.spent(), before)
                self.assertEqual((self.units(), self.worktree_dirs()), ({}, []))


class TestFixes(RecheckCase):
    def setUp(self) -> None:
        super().setUp()
        self.delegate()
        self.code_report(
            [
                {
                    "id": "F1",
                    "severity": "high",
                    "triage": "accepted",
                    "title": "t",
                    "file": CONFIG,
                    "triage_note": "Raise it.",
                }
            ]
        )
        self.edits("fixer", files={CONFIG: "LIMIT = 2\n"})

    def fix(self) -> Tuple[int, str, str]:
        with mock_writing():
            return run_cli("fix")

    def test_recheck_fix_paths(self):
        code, out, err = self.fix()
        self.assertEqual(code, 5, out + err)
        self.assert_recheck("failed", CONFIG)
        self.assertEqual(self.text_of(CONFIG), "LIMIT = 2\n")
        self.assertIn(CONFIG, self.refused_untouched(5, "accept", "--note", NOTE))
        self.assertIsNotNone(fix_states.owed_check(self.state()))
        self.assertEqual(self.events("fix_check"), [])
        self.approve()
        self.ok("test")
        self.assertEqual(len(self.events("fix_check")), 1)
        self.assertIsNone(fix_states.owed_check(self.state()))

    def test_a_fix_of_a_delegable_file_passes(self):
        self.code_report([dict(self.report_finding(), file="src/app.py")])
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assert_recheck("passed")
        self.assertEqual(len(self.events("fix_check")), 1)

    def test_a_result_the_home_cannot_pin_stays_pending(self):
        self.code_report([dict(self.report_finding(), file="src/app.py")])
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with self.unpinnable(after=1):
            code, out, err = self.fix()
        self.assertEqual(code, 5, out + err)
        self.assertIn("stays pending", err)
        self.assert_recheck("pending")
        self.assertEqual(self.events("fix_check"), [])
        self.assertIsNotNone(fix_states.owed_check(self.state()))
        self.refused_untouched(5, "test")

    def test_a_record_the_home_cannot_pin_applies_nothing(self):
        with self.unpinnable():
            code, out, err = self.fix()
        self.assertEqual(code, 1, out + err)
        self.assertIn("nothing was applied", err)
        self.assertEqual(self.text_of(CONFIG), "LIMIT = 1\n")
        self.assertIsNone(self.recheck())
        self.assertIsNone(fix_states.owed_check(self.state()))
        event = self.events("review_fixer")[-1]
        self.assertEqual(event["status"], "failed")
        self.assertTrue(os.path.isdir(event["worktree_kept"]))

    def test_a_conflicting_fix_is_checked_too(self):
        edits = {"fix-r1": {"files": {CONFIG: "LIMIT = 2\n"}}}
        with self.by_place("fixer", edits, main={CONFIG: "LIMIT = 3\n"}):
            code, out, err = self.fix()
        self.assertEqual(code, 5, out + err)
        self.assertIn("conflicts with the working tree", err)
        self.assert_recheck("failed", CONFIG)

    def test_recheck_fix_killed_or_partial(self):
        real = stages_build._apply_fix

        def killed(*args: Any) -> Any:
            real(*args)
            raise RuntimeError("killed")

        with self.subTest(end="killed"):
            with mock.patch.object(stages_build, "_apply_fix", killed), self.assertRaises(RuntimeError):
                self.fix()
            self.assert_recheck("pending")
            self.implemented()
            self.refused_untouched(5, "test")
        with self.subTest(end="part applied"):
            self.set_recheck(None)
            self.git("checkout", "--", ".")
            self.code_report([dict(self.report_finding(), id="F2")], iteration=2)
            state = self.state()
            state.pop(fix_states.OWED, None)
            self.workspace().write_state(state)
            partial = units_merge.NotPutBack("src/config.py could not be put back")
            with mock.patch.object(units_merge, "apply", side_effect=partial):
                code, out, err = self.fix()
            self.assertEqual(code, 10, out + err)
            self.assert_recheck("failed", CONFIG)
            self.ok("stop", "clear", "--note", NOTE)
            self.assert_recheck("failed", CONFIG)
            self.refused_untouched(5, "test")

    def report_finding(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().consolidated_json_path)["findings"][0]

    def test_a_fix_put_back_leaves_the_status_as_it_was(self):
        for before in (None, "passed"):
            with self.subTest(before=before):
                value = self.set_recheck(before)
                with mock.patch.object(units_merge, "apply", side_effect=units_merge.MergeError("boom")):
                    code, out, err = self.fix()
                self.assertEqual(code, 1, out + err)
                self.assertEqual(self.recheck(), value)
                self.git("worktree", "remove", "--force", self.events("review_fixer")[-1]["worktree_kept"])


class TestApproveOverARecheck(RecheckCase):
    def approved(self) -> str:
        return self.ok("design", "approve", "--note", APPROVE_NOTE)[1]

    def test_approve_over_pending(self):
        first = self.delegate(designed=True)
        self.stopped_outside_plan()
        self.assertEqual(self.mirrored("design_recheck"), [], "nothing was settled")
        said = self.approved()
        self.assertIn("%s (matches" % CONFIG, said)
        self.assert_recheck("failed", CONFIG)
        self.assertEqual(self.recheck()["approval"], home_state.digest_of(first))
        entry = self.state()[approval_mod.STAGE]
        self.assertEqual((entry["confirmed_by"], entry["note"]), ("human", APPROVE_NOTE))
        self.assertEqual(entry["replaces"], first)
        self.assertEqual([line["recheck"] for line in self.mirrored("design_recheck")], [self.recheck()])
        self.assertEqual(self.mirrored("design_approve")[-1]["recheck"], self.recheck())
        self.assertEqual(self.proposed(), ["implement"])
        with self.subTest(tree="unreadable"):
            self.set_recheck("pending")
            with mock.patch.object(delegation, "changed_since_head", return_value=None):
                said = self.approved()
            self.assertIn("could not be checked", said)
            self.assert_recheck("pending")
            self.assertTrue(self.recheck()["unchecked"])
            # The entry replaced now is the human's, which replaced a delegated one.
            self.assertEqual(self.state()[approval_mod.STAGE]["replaces"], entry)
        with self.subTest(then="the human's approval lets the run go on"):
            self.edits("implementer", files={"src/app.py": "print('changed')\n"})
            code, out, err, _ = self.implement()
            self.assertEqual(code, 0, out + err)

    def test_edits_in_unit_worktrees_are_not_checked(self):
        self.delegate(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])), designed=True)
        edits = {"alpha": {"files": {CONFIG: "LIMIT = 2\n"}}, "beta": {}}
        with self.by_place("implementer", edits):
            self.assertEqual(self.implement()[0], 10)
        self.ok("stop", "clear", "--note", NOTE)
        said = self.approved()
        self.assertIn("could not be checked", said)
        self.assertIn("alpha", said)
        self.assert_recheck("pending")

    def test_finished_units_not_merged_are_checked(self):
        """Killed once the units are finished: their worktrees are gone, their edits only in their trees."""
        self.delegate(TWO_UNITS, designed=True)
        with (
            self.by_place("implementer", UNIT_EDITS),
            mock.patch.object(stages_build._Recheck, "settle", side_effect=RuntimeError("killed")),
            self.assertRaises(RuntimeError),
        ):
            self.implement()
        self.assertEqual(self.statuses(), {"alpha": "succeeded", "beta": "succeeded"})
        self.assertEqual(self.worktree_dirs(), [])
        self.assert_recheck("pending")
        self.assertIn("%s (matches" % CONFIG, self.approved())
        self.assert_recheck("failed", CONFIG)
        for name, tree in (("missing", None), ("unreadable", "0" * 40)):
            with self.subTest(result_tree=name):
                units_mod.update(self.workspace(), "beta", {"result_tree": tree})
                self.set_recheck("pending")
                said = self.approved()
                self.assertIn("could not be checked", said)
                self.assertIn("beta", said)
                self.assert_recheck("pending")
        with self.subTest(unit="still recorded running"):
            units_mod.update(self.workspace(), "beta", {"status": "running", "result_tree": None})
            self.set_recheck("pending")
            self.assertIn("beta", self.approved())
            self.assert_recheck("pending")
        for status in ("failed", "cancelled"):
            with self.subTest(ended=status):
                units_mod.update(self.workspace(), "beta", {"status": status, "result_tree": None})
                self.set_recheck("pending")
                lines = len(self.mirrored("design_recheck"))
                self.assertNotIn("could not", self.approved())
                self.assert_recheck("passed")
                self.assertEqual(len(self.mirrored("design_recheck")), lines + 1)

    def test_a_unit_in_place_with_no_result_tree_is_in_the_working_tree(self):
        self.delegate(TWO_UNITS, designed=True)
        _, digest = approval_mod.read_plan(self.workspace())
        units = {"beta": {"status": "running", "in_place": True, "result_tree": None}}
        units_mod.save_state(self.workspace(), {"plan_sha256": digest, "units": units})
        self.set_recheck("pending")
        self.write(CONFIG, "LIMIT = 2\n")
        self.approved()
        self.assert_recheck("failed", CONFIG)
        self.assertIsNone(self.recheck()["unchecked"])

    def test_what_the_run_committed_is_checked(self):
        self.delegate(designed=True)
        start = self.head()
        self.writes_config()
        self.killed()
        self.assertEqual(self.recheck()["head"], start)
        self.commit_all("by the run")
        # The commit is a scope stop, which the human clears, keeping the commit.
        self.assertEqual(run_cli("design", "approve", "--note", APPROVE_NOTE)[0], 10)
        self.ok("stop", "clear", "--note", NOTE)
        self.assertIn("%s (matches" % CONFIG, self.approved())
        self.assert_recheck("failed", CONFIG)

    def test_no_starting_commit_is_never_passed(self):
        self.delegate(designed=True)
        for name, head in (("missing", None), ("unreadable", "0" * 40)):
            with self.subTest(head=name):
                value = stages_design.recheck_value("a" * 64, "pending", head=head)
                stages_design.write_recheck(self.context(), value)
                self.assertIn("committed since the run started", self.approved())
                self.assert_recheck("pending")
                self.assertEqual(self.recheck()["head"], head)

    def test_a_recheck_the_home_cannot_pin_is_settled_by_approving_again(self):
        self.delegate(designed=True)
        self.set_recheck("pending")
        with self.unpinnable():
            code, out, err = run_cli("design", "approve", "--note", APPROVE_NOTE)
        self.assertEqual(code, 1, out + err)
        self.assertIn("run `design approve` again", err)
        self.assertEqual(self.state()[approval_mod.STAGE]["note"], APPROVE_NOTE)
        self.assert_recheck("pending")
        self.approved()
        self.assert_recheck("passed")

    def test_a_pattern_cannot_write_to_the_terminal(self):
        value = stages_design.recheck_value("a" * 64, "failed", [("src/app.py", "matches src/[a\x1b]pp.py")])
        lines = stages_design._recheck_lines(value)
        self.assertIn("  src/app.py (matches src/[a\\x1b]pp.py)", lines)

    def test_a_settled_recheck_is_left_as_it_is(self):
        self.failed_in_place(designed=True)
        before = self.recheck()
        self.approved()
        self.assertEqual(self.recheck(), before)
        self.assertEqual(len(self.mirrored("design_recheck")), 1)
        counted = json.loads(self.ok("status", "--json")[0])["records"]["approvals"]
        self.assertEqual(counted, 1, "the re-check's line is no approval")
        self.assertEqual(self.proposed(), ["test"])
        self.ok("test")

    def test_recheck_crash_between_pin_and_record(self):
        self.delegate(designed=True)
        value = stages_design.recheck_value("a" * 64, "pending")
        name = self.workspace().workflow
        home_state.record_gate(self.store, name, stop_kinds.RECHECK, value)
        for argv in (("implement",), ("test",), ("questions", "ask")):
            with self.subTest(argv=argv), mock_writing():
                said = self.refused_untouched(2, *argv)
                self.assertIn("design_recheck", said)
                self.assertIn("design approve", said)
        self.approved()
        # The state never got the record, so no starting commit is known.
        self.assert_recheck("pending")
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        with self.subTest(record="edited by hand"):
            state = self.state()
            state[stop_kinds.RECHECK]["status"] = "failed"
            self.workspace().write_state(state)
            self.assertIn("design approve", self.refused_untouched(2, "test"))
            self.approved()
            self.ok("test")

    def test_next_after_design_approve(self):
        def after(expected: str) -> None:
            self.approved()
            self.assertEqual(self.proposed(), [expected])

        self.delegate(designed=True)
        with self.subTest(after="the human's own, before any run"):
            after("implement")
        with self.subTest(after="a level change"):
            self.delegate()
            self.configure(gates={"level": "B"})
            after("implement")
            self.configure(gates={"level": "C"})
        with self.subTest(after="a killed run"):
            self.delegate()
            self.killed()
            after("implement")
        with self.subTest(after="an in-place scope stop"):
            self.delegate()
            self.stopped_outside_plan()
            after("implement")
        self.set_recheck(None)
        with self.subTest(after="a failed run"):
            self.edits("implementer")
            self.delegate()
            with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
                self.assertEqual(self.implement()[0], 1)
            after("implement")
        with self.subTest(after="a finished run"):
            self.delegate()
            self.edits("implementer", files={"src/app.py": "print('changed')\n"})
            self.assertEqual(self.implement()[0], 0)
            after("test")
        with self.subTest(after="a finished run, then a level change"):
            self.delegate()
            self.configure(gates={"level": "B"})
            after("test")

    def test_next_after_the_plan_changed_since_implement(self):
        """The human's own approvals: code of an earlier plan is not this plan's."""
        self.designed(PLAN)
        self.approved()
        self.assertEqual(self.implement()[0], 0)
        self.approved()
        self.assertEqual(self.proposed(), ["test"])
        ws.write_text(self.workspace().plan_path, PLAN + "\nOne more step.\n")
        self.ok("design", "review")
        self.approved()
        self.assertEqual(self.proposed(), ["implement"])
        self.assertEqual(self.implement()[0], 0)
        self.approved()
        self.assertEqual(self.proposed(), ["test"])

    def test_next_after_an_answer_changed_since_implement(self):
        path = os.path.join(self.tmp, "blocks.md")
        ws.write_text(path, QUESTION)
        self.assertEqual(run_cli("questions", "record", "--file", path)[0], 6)
        self.ok("questions", "answer", "Q1", "--option", "A")
        self.designed(PLAN)
        self.approved()
        self.assertEqual(self.implement()[0], 0)
        self.approved()
        self.assertEqual(self.proposed(), ["test"])
        self.ok("questions", "answer", "Q1", "--option", "B", "--revise")
        self.ok("design", "review")
        self.approved()
        self.assertEqual(self.proposed(), ["implement"])

    def test_merged_units_run_again_under_a_changed_answer(self):
        path = os.path.join(self.tmp, "blocks.md")
        ws.write_text(path, QUESTION)
        self.assertEqual(run_cli("questions", "record", "--file", path)[0], 6)
        self.ok("questions", "answer", "Q1", "--option", "A")
        self.designed(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        self.approved()
        edits = {
            "alpha": {"files": {"src/app.py": "print('changed')\n"}},
            "beta": {"files": {"src/b.py": "b = 2\n"}},
        }
        with self.by_place("implementer", edits):
            self.assertEqual(self.implement()[0], 0)
        self.approved()
        self.assertEqual(self.proposed(), ["test"])
        runs = len(self.events("implementer"))
        self.assertEqual(self.implement()[0], 0)
        self.assertEqual(len(self.events("implementer")), runs, "the same answers: nothing to run")
        self.ok("questions", "answer", "Q1", "--option", "B", "--revise")
        self.ok("design", "review")
        self.approved()
        self.assertEqual(self.proposed(), ["implement"])
        edits["beta"] = {"files": {"src/b.py": "b = 3\n"}}
        with self.by_place("implementer", edits):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertIn("alpha, beta ran", err)
        self.assertEqual(len(self.events("implementer")), runs + 2)
        self.assertEqual(self.state()["ledger"]["attempts"]["implementer"], 2, "one attempt per pass")
        self.assertEqual(self.text_of("src/b.py"), "b = 3\n")
        self.approved()
        self.assertEqual(self.proposed(), ["test"])

    def test_a_unit_forgotten_keeps_what_its_record_alone_names(self):
        """The files a reviewer is told of stay named, and a worktree left behind is not lost."""
        self.designed(PLAN)
        digest = approval_mod.read_plan(self.workspace())[1]
        record = {"status": "merged", units_run.DECISIONS: "old", "outside_files": ["src/x.py"]}
        gone = os.path.join(self.tmp, "gone")
        units = {
            "alpha": dict(record, worktree=gone),
            "beta": dict(record, resolved_files=["src/b.py"]),
            "gamma": dict(record, **{units_run.DECISIONS: "new"}),
            "delta": {"status": "merged"},
        }
        workspace = self.workspace()
        units_mod.save_state(workspace, {"plan_sha256": digest, "units": units})
        with mock.patch.object(units_run.worktrees_mod, "remove", return_value=False):
            self.assertEqual(units_run.forget_other_answers(workspace, digest, "new"), ["alpha", "beta"])
        self.assertEqual(self.units()["alpha"]["worktree"], gone, "nothing would name it")
        self.assertEqual(stages_design._unmerged_changes(workspace), ([], [], []), "nothing is to merge")
        self.assertEqual(units_run.forget_other_answers(workspace, digest, "new"), [])
        self.assertIsNone(self.units()["alpha"]["worktree"], "removed on the next try")
        self.assertEqual(
            self.statuses(), {"alpha": "pending", "beta": "pending", "gamma": "merged", "delta": "merged"}
        )
        again = {
            "status": "merged",
            "outside_files": ["src/y.py"],
            "earlier": self.units()["beta"]["earlier"],
        }
        self.assertEqual(
            units_run.review_files(again),
            {"resolved_files": ["src/b.py"], "outside_files": ["src/x.py", "src/y.py"]},
        )


class TestTheEntry(RecheckCase):
    def test_every_reader_says_the_level(self):
        """One left out would read a delegated approval in force as stale."""
        for reader in (approval_mod.current, stage_gate.design_view):
            with self.subTest(reader=reader.__name__):
                self.assertIs(inspect.signature(reader).parameters["level"].default, inspect.Parameter.empty)

    def test_level_lowered_after_delegation(self):
        self.delegate()
        for level in ("A", "B"):
            with self.subTest(level=level), mock_writing():
                self.configure(gates={"level": level})
                self.assertIn("stale, level-changed", self.refused_untouched(5, "implement"))
                approval = json.loads(self.ok("status", "--json")[0])["approval"]
                self.assertEqual(approval["state"], "stale")
        self.configure(gates={"level": "C"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        with self.subTest(approval="the human's"):
            self.approve(PLAN + "\n")
            self.configure(gates={"level": "B"})
            found = approval_mod.current(self.workspace(), True, level="B")
            self.assertEqual(found["state"], "approved")

    def test_forged_delegated_entry(self):
        self.approve()
        state = self.state()
        state[approval_mod.STAGE].update(by="delegated", confirmed_by="approver")
        self.workspace().write_state(state)
        with self.subTest(entry="the human's, edited"), mock_writing():
            self.assertIn("gate record edited", self.refused_untouched(2, "implement"))
        with self.subTest(entry="written with no pin"), mock_writing():
            home_state.clear_gate(self.store, self.workspace().workflow, approval_mod.STAGE)
            self.delegate(pinned=False)
            self.assertIn("gate record edited", self.refused_untouched(2, "implement"))

    def test_a_replaced_entry_whose_pin_does_not_hold_is_not_kept(self):
        self.delegate(designed=True)
        state = self.state()
        state[approval_mod.STAGE]["answer"]["scores"]["scope"] = 1
        self.workspace().write_state(state)
        self.ok("design", "approve", "--note", APPROVE_NOTE)
        self.assertNotIn("replaces", self.state()[approval_mod.STAGE])

    def test_a_delegated_entry_takes_no_note(self):
        ws.write_text(self.workspace().plan_path, PLAN)
        with self.assertRaises(ValueError):
            approval_mod.record(
                self.workspace(), "x", [], None, None, True, note=REASON, delegation=DELEGATION
            )
        self.assertNotIn(approval_mod.STAGE, self.state())


if __name__ == "__main__":
    unittest.main()
