"""What ``gates.level: A`` asks besides: the cast with the plan, the triage before a fix (T8 plan, 7)."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import unittest
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

from helpers import mock_writing, run_cli, usage_dict
from test_cast_points import DESIGN_FINDING
from test_commands import QUESTION
from test_recheck import RecheckCase, plan_of
from test_stages_build import PLAN, units_plan
from test_stages_review import FINDING, ReviewCase

from orchestra import approval as approval_mod
from orchestra import cast as cast_mod
from orchestra import (
    cast_points,
    casting,
    drive,
    execution_tree,
    handoffs,
    home_state,
    push_guard,
    review,
    stage_gate,
)
from orchestra import ledger as ledger_mod
from orchestra import status as status_mod
from orchestra import workspace as ws

YES = "Yes to the plan, and to that cast."
FIX_THEM = "Go on, fix these."
FIX_NOTE = "Print the right word."
OTHER = "src/other.py"
FIXED = {"src/app.py": "print('fixed')\n"}


class LevelCase(RecheckCase, ReviewCase):
    """One workflow taken through its real commands, under a ``gates.level`` of the test's choosing."""

    def level(self, level: str, **blocks: Any) -> None:
        commands = {"commands": [list(command) for command in self.COMMANDS]}
        self.configure(tests=commands, gates={"level": level}, **blocks)

    def cast(self) -> Dict[str, Any]:
        return cast_mod.load(self.workspace(), self.store)

    def cast_set(self, *argv: str) -> None:
        self.ok("cast", "set", *argv, "--reason", "The human said so.")

    def recast(self, change: Callable[[Dict[str, Any]], None]) -> None:
        """Change the cast on disk, re-pinned as the CLI does it."""
        cast = self.cast()
        changed = copy.deepcopy(cast)
        change(changed)
        cast_mod.replace(self.workspace(), self.store, changed, cast_mod.sha_of(cast))

    def spend(self, usd: float) -> None:
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        book.record_usage("architect", usage_dict(cost_usd=usd), "seeded")

    def yes(self) -> str:
        return self.ok("design", "approve", "--note", YES)[0]

    def written(self) -> None:
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)

    def round_ids(self) -> List[str]:
        """The finding ids of one ``review`` that found something."""
        self.reply("code_reviewer", FINDING)
        self.ok("review")
        return [str(found["id"]) for found in self.report()["findings"]]

    def triaged(self, ids: List[str], *more: str, note: str = FIX_NOTE) -> None:
        self.ok("triage", *ids, "--status", "accepted", "--note", note, *more)

    def to_triage(self) -> List[str]:
        """The workflow up to its triaged code round; the accepted ids."""
        self.designed(PLAN)
        self.yes()
        self.written()
        self.ok("test")
        ids = self.round_ids()
        self.triaged(ids)
        return ids

    def fix(self) -> Tuple[int, str]:
        self.edits("fixer", files=FIXED)
        with mock_writing():
            code, out, err = run_cli("fix")
        return code, out + err

    def driven(self, step: Optional[int] = None, command: str = "") -> Tuple[int, str]:
        """``drive`` whose step, if it takes one, is refused with ``step`` in the foreground;
        ``command`` is the step expected, when the test says which."""
        said = io.StringIO()
        ran: List[str] = []

        def run_step(taken: str, _args: Dict[str, Any]) -> drive.StepResult:
            self.assertIsNotNone(step, "drive ran %s" % taken)
            ran.append(taken)
            return drive.StepResult("", step, 0.0)

        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = drive.drive(self.context(), run_step=run_step)
        if command:
            self.assertEqual(ran, [command], said.getvalue())
        return code, said.getvalue()

    def stale(self, *commands: str) -> None:
        """The cast was changed since the yes: each command exits 5 for it, and runs nothing."""
        for command in commands:
            with self.subTest(command=command):
                said = self.refused_untouched(5, command)
                self.assertIn("cast-changed", said)
                self.assertIn("design approve", said)
        self.assertIn("plan approval: stale (cast-changed)", self.ok("status")[0])

    def going_on(self, shown_usd: Optional[float] = None) -> None:
        """The human's word to go on over a $1 ceiling, approved; ``shown_usd``: the cost it was given at."""
        self.cast_set("--ceiling", "1")
        self.cast_set("--proceed")
        if shown_usd is not None:
            self.recast(lambda cast: cast["infeasible_ack"].update(mandatory_est=shown_usd))
        self.yes()

    def ran(self, role: str) -> int:
        return len([run for run in self.traced() if run.get("role") == role])

    def dropped_before(self, command: str, role: str) -> None:
        """``command`` drops the word to go on, and exits 5 before it runs or charges anything."""
        before = self.ran(role), self.spent()
        with mock_writing():
            code, out, err = run_cli(command)
        self.assertEqual(code, 5, out + err)
        self.assertIn("cast-changed", err)
        self.assertIsNone(self.cast()["infeasible_ack"])
        self.assertEqual((self.ran(role), self.spent()), before)
        self.assertEqual(self.worktree_dirs(), [])
        self.assertEqual(self.proposed(), ["design approve"])

    def last_revision(self) -> None:
        """The one revision after the last permitted design round, ready for its approval."""
        self.level("A", review={"design": {"max_iterations": 1}})
        self.reply("architect", PLAN)
        self.reply("design_reviewer", DESIGN_FINDING)
        self.ok("design")
        self.ok("design", "review")
        report = ws.read_json(self.workspace().design_review().consolidated_json_path, {}) or {}
        ids = [str(found["id"]) for found in report["findings"]]
        self.ok("triage", "--design", *ids, "--status", "accepted", "--note", "Do it.")
        self.reply("architect", PLAN + "\nRevised once.\n")
        self.ok("design")


class TestTheCast(LevelCase):
    def test_cast_answered_with_plan(self):
        self.level("A")
        self.designed(PLAN)
        self.assertEqual(self.proposed(), ["design approve", "design"])
        seats = ", ".join(cast_mod.seat_label(seat) for seat in cast_mod.seats(self.cast(), "review"))
        code, stopped = self.driven()
        self.assertEqual(code, 5, stopped)
        shown = self.ok("status")[0]
        for where, text in (("drive", stopped), ("status", shown), ("design approve", self.yes())):
            with self.subTest(where=where):
                self.assertIn(seats, text)
                self.assertIn("estimate: ", text)
        self.assertIn("a human gate: design approve", stopped)
        self.assertIn("covers the cast above too", shown)
        entry = self.state()[approval_mod.STAGE]
        self.assertEqual(entry["cast_shown"], stage_gate.cast_shown(self.cast()))
        self.assertEqual(self.events(approval_mod.STAGE)[-1]["cast_shown"], entry["cast_shown"])

        for argv in (
            ("--stage", "review", "--add", "docs"),
            ("--ceiling", "1"),
            ("--proceed",),
            ("--ceiling", "900"),
        ):
            with self.subTest(argv=argv):
                self.cast_set(*argv)
                self.stale("implement")
                self.yes()
        self.written()
        self.assertEqual(self.proposed(), ["test"])
        self.ok("test")

        self.cast_set("--ceiling", "800")
        self.stale("implement", "review")
        self.yes()
        self.assertEqual(self.proposed(), ["test"], "the code is written")
        self.ok("test")
        ids = self.round_ids()
        self.triaged(ids)
        self.ok("triage", "--confirm", "--note", FIX_THEM)

        self.cast_set("--ceiling", "700")
        self.stale("fix")
        self.assertEqual(status_mod.proposal_view(self.context(), "fix", 5), {})
        code, said = self.driven(step=5)
        self.assertEqual(code, 5, said)
        self.assertIn(seats, said)

        # Back to the fix that was waiting, with no other round and, on the same findings, no other yes.
        self.yes()
        self.assertEqual(self.proposed(), ["fix"])
        self.driven(step=1, command="fix")
        self.triaged(ids, note="Print another word.")
        self.cast_set("--ceiling", "600")
        self.yes()
        self.assertEqual(self.proposed(), ["triage --confirm"])
        self.ok("triage", "--confirm", "--note", FIX_THEM)
        code, said = self.fix()
        self.assertEqual(code, 0, said)
        self.assertEqual(len(self.events("review")), 1)
        self.cast_set("--ceiling", "500")
        self.yes()
        self.assertEqual(self.proposed(), ["test"], "the fix is applied already")

    def test_an_approval_over_an_untriaged_round_goes_back_to_the_triage(self):
        self.level("A")
        self.designed(PLAN)
        self.yes()
        self.written()
        self.ok("test")
        ids = self.round_ids()
        for ceiling, status in (("900", ""), ("800", "needs-investigation")):
            with self.subTest(status=status or "untriaged"):
                if status:
                    self.ok("triage", *ids, "--status", status)
                self.cast_set("--ceiling", ceiling)
                self.yes()
                allowed = ws.read_json(self.workspace().next_path, {})["allowed"]
                self.assertEqual(allowed, [{"command": "triage", "args": {"ids": ids}}])

    def test_an_answer_revised_after_the_approval_needs_a_design_round(self):
        """Not the cast alone: no round saw the plan under the new answer, as at the other levels."""
        self.level("A")
        path = os.path.join(self.tmp, "blocks.md")
        ws.write_text(path, QUESTION)
        self.assertEqual(run_cli("questions", "record", "--file", path)[0], 6)
        self.ok("questions", "answer", "Q1", "--option", "A")
        self.designed(PLAN)
        self.yes()
        self.ok("questions", "answer", "Q1", "--option", "B", "--revise")
        said = self.refused_untouched(2, "design", "approve", "--note", YES)
        self.assertIn("run `design review`", said)
        self.ok("design", "review")
        self.yes()

    def test_a_cast_fitted_to_the_plan_at_the_approval_is_shown_first(self):
        """The plan was changed outside ``design``: the yes was to the cast before it was fitted."""
        self.last_revision()
        ws.write_text(self.workspace().plan_path, plan_of("src/auth.py"))
        code, out, err = run_cli("design", "approve", "--note", YES)
        self.assertEqual(code, 5, out + err)
        self.assertIn("(security)", err)
        self.assertIn("estimate: ", err)
        self.assertNotIn(approval_mod.STAGE, self.state())
        self.assertEqual(self.mirrored("design_approve"), [])
        self.assertEqual(self.proposed(), ["design approve"])
        shown = self.cast()
        self.yes()
        self.assertEqual(self.cast(), shown)
        self.assertEqual(self.state()[approval_mod.STAGE]["cast_shown"], stage_gate.cast_shown(shown))
        self.assertEqual(self.proposed(), ["implement"])

    def test_a_word_to_go_on_dropped_at_the_approval_is_shown_first(self):
        self.last_revision()
        self.going_on(shown_usd=0.01)
        before = self.state()[approval_mod.STAGE]
        seats = casting.seated_lines(self.cast())
        ws.write_text(self.workspace().plan_path, PLAN + "\nRevised by hand.\n")
        code, out, err = run_cli("design", "approve", "--note", YES)
        self.assertEqual(code, 5, out + err)
        self.assertIn("INFEASIBLE", err)
        self.assertIsNone(self.cast()["infeasible_ack"])
        self.assertEqual(casting.seated_lines(self.cast()), seats)
        self.assertEqual(self.state()[approval_mod.STAGE], before)
        self.assertEqual(self.proposed(), ["design approve"])
        self.yes()
        self.assertEqual(self.proposed(), ["implement"])

    def shown_first_then_recorded(self) -> None:
        """``design approve`` shows the cast it came to, and the next one records the yes to it."""
        before = self.state().get(approval_mod.STAGE)
        code, out, err = run_cli("design", "approve", "--note", YES)
        self.assertEqual(code, 5, out + err)
        self.assertIn("not recording an approval", err)
        self.assertEqual(self.state().get(approval_mod.STAGE), before)
        self.yes()

    def test_units_that_make_the_cast_infeasible_are_shown_first(self):
        """No seat changes: every cut was taken already."""
        self.last_revision()
        self.cast_set("--ceiling", "0.01")
        floor = float(self.cast()["mandatory_est"])
        self.cast_set("--ceiling", "%.2f" % (floor / casting.LIMIT_SHARE + 0.01))
        before = self.cast()
        self.assertEqual(before["status"], "ok")
        self.write(OTHER, "print('other')\n")
        self.commit_all("other")
        plan = units_plan(("alpha", ["src/app.py"], []), ("beta", [OTHER], []))
        ws.write_text(self.workspace().plan_path, plan)
        self.shown_first_then_recorded()
        self.assertEqual(self.cast()["status"], "infeasible")
        self.assertEqual(casting.seated_lines(self.cast()), casting.seated_lines(before))

    def test_a_gap_for_a_removed_security_seat_is_shown_first(self):
        self.last_revision()
        removed = {"action": "remove", "stage": "review", "perspective": "security", "forced": True}
        self.recast(lambda cast: casting.choose(cast, removed))
        # The design's security seat is another change: seated already, only the gap is new.
        self.recast(
            lambda cast: self.assertTrue(casting.add_seat(cast, "design_review", "security", "host", True))
        )
        ws.write_text(self.workspace().plan_path, plan_of("src/auth.py"))
        seats = casting.seated_lines(self.cast())
        self.shown_first_then_recorded()
        self.assertEqual(casting.seated_lines(self.cast()), seats)
        self.assertIn("removed by the host", str(self.cast()["gaps"]))

    def test_changed_options_are_shown_first(self):
        def options(cast: Dict[str, Any]) -> None:
            cast["stages"]["review"]["perspectives"][0]["options"] = {"reasoning_effort": "high"}

        self.last_revision()
        real = cast_points.approve_point

        def approve_point(ctx: Any, cast: Dict[str, Any]) -> Dict[str, Any]:
            real(ctx, cast)
            self.recast(options)
            return self.cast()

        with mock.patch.object(cast_points, "approve_point", approve_point):
            self.shown_first_then_recorded()

    def test_a_cast_that_still_holds_redundancy_is_approved(self):
        """An earlier version wrote the key in every stage: it is neither shown nor asked about."""
        self.level("A")
        self.designed(PLAN)
        old = {"n": 1, "wanted": 2, "reason": "pre judge: high", "pick": None, "units": []}

        def hold(cast: Dict[str, Any]) -> None:
            for stage in cast["stages"].values():
                stage["redundancy"] = dict(old)

        self.recast(hold)
        self.assertNotIn("redundancy", self.ok("status")[0])
        self.yes()
        self.assertEqual(self.proposed(), ["implement"])

    def test_an_approval_of_another_level_does_not_cover_the_cast(self):
        self.level("B")
        self.designed(PLAN)
        self.yes()
        self.level("A")
        self.assertIn("given without the cast being shown", self.refused_untouched(5, "implement"))
        self.yes()
        self.written()

    def test_own_cut_keeps_approval(self):
        """The check of the spending cuts the implement seat; the yes stands and the units run."""

        def light(_stage: str, seat: Dict[str, Any], _known: Any) -> Optional[Dict[str, Any]]:
            if (seat.get("model") or {}).get("family") == "small":
                return None
            return dict(copy.deepcopy(seat), model={"family": "small"})

        self.level("A")
        self.write(OTHER, "print('other')\n")
        self.commit_all("other")
        units = {
            "alpha": {"files": {"src/app.py": "print('alpha')\n"}},
            "beta": {"files": {OTHER: "print('beta')\n"}},
        }
        with mock.patch.object(casting, "light_seat", light):
            self.designed(units_plan(("alpha", ["src/app.py"], []), ("beta", [OTHER], [])))
            self.yes()
            before = self.cast()
            self.spend(2000.0)
            with self.by_place("implementer", units):
                code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        after = self.cast()
        self.assertNotEqual(cast_mod.sha_of(after), cast_mod.sha_of(before))
        self.assertEqual(cast_mod.seats(after, "implement")[0]["model"], {"family": "small"})
        self.assertEqual(self.statuses(), {"alpha": "merged", "beta": "merged"})
        self.assertIn("plan approval: approved", self.ok("status")[0])

    def test_a_word_to_go_on_the_cli_dropped_is_asked_again(self):
        """Before any writer starts, and before anything is charged."""
        self.level("A")
        self.designed(PLAN)
        self.cast_set("--ceiling", "1")
        self.cast_set("--proceed")
        # Said yes to at a lower cost than the next check finds.
        self.recast(lambda cast: cast["infeasible_ack"].update(mandatory_est=0.01))
        self.yes()
        self.spend(2000.0)
        charged = self.spent()
        code, out, err, _ = self.implement()
        self.assertEqual(code, 5, out + err)
        self.assertIn("cast-changed", err)
        self.assertIsNone(self.cast()["infeasible_ack"])
        self.assertEqual(self.spent(), charged)
        self.assertEqual([run for run in self.traced() if run.get("role") == "implementer"], [])
        self.assertEqual(self.events("implementer"), [])
        self.assertEqual(self.proposed(), ["design approve"])

    def test_a_word_to_go_on_dropped_by_review_is_asked_again(self):
        self.level("A")
        self.designed(PLAN)
        self.yes()
        self.written()
        self.ok("test")
        self.going_on(shown_usd=0.01)
        self.spend(2000.0)
        self.dropped_before("review", "code_reviewer")
        self.assertEqual(self.events("review"), [])

    def test_a_word_to_go_on_dropped_by_an_added_seat_is_asked_again(self):
        """The change has a high-risk file: the security seat ``review`` adds costs more than was shown."""
        self.level("A")
        self.designed(PLAN)
        self.yes()
        self.written()
        self.write("src/auth.py", "KEY = 1\n")
        self.ok("test")
        self.going_on()
        self.dropped_before("review", "code_reviewer")
        self.assertIsNotNone(casting.seat_of(self.cast(), "review", "security"))

    def test_a_refused_second_round_leaves_the_first_to_narrow_from(self):
        self.level("A")
        self.to_triage()
        self.ok("triage", "--confirm", "--note", FIX_THEM)
        code, said = self.fix()
        self.assertEqual(code, 0, said)
        self.write("src/auth.py", "KEY = 1\n")
        self.ok("test")
        self.going_on()
        workspace = self.workspace()
        paths = (workspace.snapshot_path, workspace.snapshot_meta_path, workspace.scope_path)
        before = [ws.read_text(path, None) for path in paths]
        with mock_writing():
            code, out, err = run_cli("review")
        self.assertEqual(code, 5, out + err)
        self.assertEqual([ws.read_text(path, None) for path in paths], before)
        self.yes()
        self.ok("test")
        self.reply("code_reviewer", FINDING)
        self.ok("review")
        self.assertTrue(workspace.read_snapshot_meta()["incremental_from"])

    def test_a_word_to_go_on_dropped_by_fix_is_asked_again(self):
        self.level("A")
        self.to_triage()
        self.ok("triage", "--confirm", "--note", FIX_THEM)
        self.going_on(shown_usd=0.01)
        self.spend(2000.0)
        self.dropped_before("fix", "fixer")
        self.assertEqual(self.events("review_fixer"), [])
        self.assertFalse(os.path.exists(handoffs.fix_brief_path(self.workspace())))

    def test_the_last_revision_can_be_approved_again_over_its_code(self):
        """No design round will review it any more: the cast changed must not leave it unapprovable."""
        self.last_revision()
        self.yes()
        self.written()
        self.cast_set("--ceiling", "900")
        self.stale("review")
        self.yes()
        self.assertEqual(self.proposed(), ["test"])


class TestTheTriage(LevelCase):
    def confirmed(self) -> None:
        self.ok("triage", "--confirm", "--note", FIX_THEM)
        self.assertEqual(self.proposed(), ["fix"])

    def unconfirmed(self) -> None:
        self.assertEqual(self.proposed(), ["triage --confirm"])
        said = self.refused_untouched(5, "fix")
        self.assertIn("triage --confirm", said)
        self.assertNotIn("design approve", said)

    def test_fix_needs_confirmation(self):
        self.level("A")
        ids = self.to_triage()
        self.unconfirmed()
        code, said = self.driven()
        self.assertEqual(code, 11, said)
        self.assertIn("triage --confirm", said)
        self.confirmed()
        record = self.state()[stage_gate.TRIAGE_CONFIRMATION]
        self.assertEqual((record["findings"], record["note"]), (ids, FIX_THEM))
        self.assertEqual(record["round_id"], self.report()["snapshot"]["round_id"])
        self.assertEqual(self.events(stage_gate.TRIAGE_CONFIRMATION)[-1]["note"], FIX_THEM)
        name = self.workspace().workflow
        self.assertEqual(
            home_state.gate_problem(self.store, name, stage_gate.TRIAGE_CONFIRMATION, record), ""
        )

        for more in (("--scope", OTHER), ("--not", "Leave the rest alone."), ()):
            with self.subTest(changed=more or "the note"):
                self.triaged(ids, *more, note=FIX_NOTE if more else "Print another word.")
                self.unconfirmed()
                self.confirmed()
        # A fix that failed is run again on the same yes.
        self.workspace().record_event("review_fixer", "failed", {})
        code, said = self.fix()
        self.assertEqual(code, 0, said)
        self.ok("test")
        self.triaged(self.round_ids())
        self.unconfirmed()

    def test_a_finding_edited_after_the_confirmation_is_refused(self):
        """Each field the fixer is given, or its allowed files come from, is under the yes."""
        self.level("A")
        self.to_triage()
        self.confirmed()
        path = self.workspace().consolidated_json_path
        good = self.report()
        for field in (
            *("severity", "file", "line", "category", "failing_input", "wrong_result"),
            *("problem", "impact", "evidence", "recommended_fix", "triage_note"),
            *("triage_scope", "triage_not"),
        ):
            with self.subTest(field=field):
                edited = copy.deepcopy(good)
                changed = [OTHER] if field in ("triage_scope", "triage_not") else OTHER
                edited["findings"][0][field] = changed
                ws.write_json(path, edited)
                self.assertIn("triage --confirm", self.refused_untouched(5, "fix"))
        ws.write_json(path, good)
        code, said = self.fix()
        self.assertEqual(code, 0, said)

    def test_whatever_changes_the_fix_brief_changes_what_was_confirmed(self):
        """Every key of a finding, and every key the brief asks for that this one lacks."""
        self.level("A")
        self.to_triage()
        good = self.report()
        asked: List[str] = []

        class Asked(dict):
            def get(self, key: Any, default: Any = None) -> Any:
                asked.append(key)
                return super().get(key, default)

            def __getitem__(self, key: Any) -> Any:
                asked.append(key)
                return super().__getitem__(key)

        def told(data: Dict[str, Any]) -> Tuple[str, str]:
            brief = handoffs.fix_brief(self.workspace(), data, ["src/app.py", OTHER])
            return brief.text, repr(brief.allowed)

        spied = copy.deepcopy(good)
        spied["findings"] = [Asked(found) for found in spied["findings"]]
        told(spied)
        brief, digest = told(good), stage_gate.confirmed_triage(good)["triage_sha256"]
        changing = set()
        for key in sorted(set(asked) | set(good["findings"][0])):
            for value in (OTHER, [OTHER], "7"):
                edited = copy.deepcopy(good)
                edited["findings"][0][key] = value
                if told(edited) != brief:
                    changing.add(key)
                    with self.subTest(key=key, value=value):
                        self.assertNotEqual(stage_gate.confirmed_triage(edited)["triage_sha256"], digest)
        self.assertLessEqual({"file", "problem", "triage_note", "triage_scope"}, changing)

    def test_a_triage_that_lands_after_the_gate_is_not_carried_out(self):
        self.level("A")
        ids = self.to_triage()
        self.confirmed()
        real = cast_points.check_spend

        for status, note, expected in (("accepted", "Print another word.", 5), ("rejected", "", 2)):

            def land(data: Dict[str, Any], status: str = status, note: str = note) -> Dict[str, Any]:
                for finding_id in ids:
                    review.set_triage(data, finding_id, status, note, [OTHER], [])
                return data

            def check_spend(*args: Any, land: Any = land) -> Dict[str, Any]:
                review.update_consolidation(self.workspace(), land)
                return real(*args)

            with self.subTest(status=status):
                self.triaged(ids)
                before = self.spent()
                with mock.patch.object(cast_points, "check_spend", check_spend):
                    code, said = self.fix()
                self.assertEqual(code, expected, said)
                self.assertEqual(self.ran("fixer"), 0)
                self.assertEqual(self.spent(), before)
                self.assertEqual(self.worktree_dirs(), [])
                self.assertFalse(os.path.exists(handoffs.fix_brief_path(self.workspace())))
                if expected == 5:
                    self.assertEqual(self.proposed(), ["triage --confirm"])

    def test_a_fix_already_proposed_asks_for_the_confirmation(self):
        """The level was raised after the triage: ``next.json`` still says ``fix``."""
        self.level("B")
        self.to_triage()
        self.assertEqual(self.proposed(), ["fix"])
        self.level("A")
        self.yes()
        # As the triage left it: the approval alone moved it on.
        path = self.workspace().next_path
        ws.write_json(path, dict(ws.read_json(path, {}), allowed=[{"command": "fix"}]))
        code, said = self.driven(step=5)
        self.assertEqual(code, 11, said)
        self.assertIn("triage --confirm", said)
        self.assertEqual(status_mod.proposal_view(self.context(), "fix", 5), {"triage_unconfirmed": True})

    def kept(self) -> List[Optional[bytes]]:
        """``state.json``, the pins and ``approvals.jsonl`` as they are on disk."""
        workspace = self.workspace()
        found: List[Optional[bytes]] = []
        for path in (
            workspace.state_path,
            self.store.gate_path(workspace.workflow),
            workspace.approvals_path,
        ):
            with open(path, "rb") as handle:
                found.append(handle.read())
        return found

    def refused(self, said: str, *argv: str) -> None:
        before = self.kept()
        self.assertIn(said, self.refused_untouched(2, "triage", "--confirm", *argv))
        self.assertEqual(self.kept(), before)

    def test_triage_confirm_refused(self):
        self.level("A")
        ids = self.to_triage()
        note = ("--note", FIX_THEM)
        words = os.path.join(self.tmp, "words.md")
        ws.write_text(words, FIX_THEM)
        alone = "takes --note alone"
        cases: List[Tuple[str, Tuple[str, ...]]] = [
            ("--note", ()),
            ("--note", ("--note", " ")),
            ("one line", ("--note", "one\ntwo")),
            ("secret", ("--note", "the token is ghp_" + "b" * 30)),
            (alone, (*ids, *note)),
            (alone, ("--status", "accepted", *note)),
            (alone, ("--scope", "src/app.py", *note)),
            (alone, ("--not", "Leave it.", *note)),
            (alone, ("--note-file", words)),
            (alone, ("--note-file", words, *note)),
            (alone, ("--design", *note)),
        ]
        for said, argv in cases:
            with self.subTest(argv=argv):
                self.refused(said, *argv)

        with self.subTest(state="a launched role's environment"):
            with mock.patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": push_guard.NO_PROTOCOL}):
                self.refused("launched role", *note)
        with self.subTest(state="a live run"):
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
            os.makedirs(self.store.live_dir, exist_ok=True)
            marker = os.path.join(self.store.live_dir, "%d.json" % child.pid)
            live = {
                "pid": child.pid,
                "started": execution_tree.process_started(child.pid),
                "stage": "architect",
                "workflow": self.workspace().workflow,
            }
            ws.write_json(marker, live)
            self.refused("a role run is live", *note)
            os.remove(marker)
        with self.subTest(state="another level"):
            for level in ("B", "C"):
                self.level(level)
                self.refused("only level A", *note)
            self.level("A")
        with self.subTest(state="nothing accepted"):
            self.ok("triage", *ids, "--status", "rejected")
            self.assertEqual(self.proposed(), ["accept"])
            self.refused("no open accepted finding", *note)
            self.ok("triage", *ids, "--status", "needs-investigation")
            self.refused("needs-investigation", *note)
        self.triaged(ids)
        self.confirmed()

    def test_an_edited_confirmation_is_refused(self):
        self.level("A")
        self.to_triage()
        self.confirmed()
        good = self.state()
        edited = copy.deepcopy(good)
        edited[stage_gate.TRIAGE_CONFIRMATION]["note"] = "Something else."
        removed = {key: value for key, value in good.items() if key != stage_gate.TRIAGE_CONFIRMATION}
        for state in (edited, removed):
            self.workspace().write_state(state)
            self.assertIn("gate record edited: triage_confirmation", self.refused_untouched(2, "fix"))
        # The gate command itself writes it again.
        self.confirmed()
        with self.subTest(state="no pin"):
            home_state.clear_gate(self.store, self.workspace().workflow, stage_gate.TRIAGE_CONFIRMATION)
            self.assertIn("not in the 2.0 home", self.refused_untouched(2, "fix"))


class TestTheOtherLevels(LevelCase):
    def as_before(self, level: str, approves: str) -> None:
        """No stop, no refusal and no key of level A's, from the approval to the fix."""
        self.level(level)
        self.designed(PLAN)
        self.assertEqual(self.proposed(), [approves, "design"])
        self.yes()
        self.assertNotIn("cast_shown", self.state()[approval_mod.STAGE])
        self.assertNotIn("cast_shown", self.events(approval_mod.STAGE)[-1])
        self.cast_set("--ceiling", "900")
        approval = json.loads(self.ok("status", "--json")[0])["approval"]
        self.assertEqual(set(approval), {"state", "plan_sha256", "overrides_instruction"})
        self.assertEqual(approval["state"], "approved")
        self.written()
        self.ok("test")
        self.cast_set("--ceiling", "800")
        ids = self.round_ids()
        self.triaged(ids)
        self.assertEqual(ws.read_json(self.workspace().next_path)["allowed"], [{"command": "fix"}])
        self.cast_set("--ceiling", "700")
        self.assertNotIn("triage_unconfirmed", status_mod.proposal_view(self.context(), "triage", 0))
        self.refused_untouched(2, "triage", "--confirm", "--note", FIX_THEM)
        code, said = self.fix()
        self.assertEqual(code, 0, said)
        self.assertNotIn(stage_gate.TRIAGE_CONFIRMATION, self.state())

    def test_level_b_asks_as_before(self):
        self.as_before("B", "design approve")

    def test_level_c_asks_as_before(self):
        self.as_before("C", "design delegate")

    def test_the_approval_stop_of_level_b_shows_no_cast(self):
        self.level("B")
        self.designed(PLAN)
        code, said = self.driven()
        self.assertEqual(code, 5, said)
        self.assertNotIn("estimate: ", said)


if __name__ == "__main__":
    unittest.main()
