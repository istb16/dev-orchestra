"""Every human gate keeps the human's words, and nothing else is recorded as theirs."""

from __future__ import annotations

import os
import unittest
from typing import Any, Dict, List

from helpers import has_git, run_cli
from test_commands import QUESTION
from test_project_accept import AcceptCase
from test_recheck import ANSWER, DELEGATION, REASON, RecheckCase
from test_release import ReleaseCase, finding
from test_stages_review import ReviewCase

from orchestra import acceptance as acceptance_mod
from orchestra import approval as approval_mod
from orchestra import home_state, interventions, stage_gate, stages_build
from orchestra import questions as questions_mod
from orchestra import workspace as ws

PLAN = "# Plan\n\n## Proposed Change\nPrint something else.\n\n## Files to Modify\n- `src/app.py`\n"

#: Exactly as typed: the spaces, the quotes and the other scripts are kept.
WORDS = 'Yes -- "go ahead", 進めて;  but tell me first.'

#: What an argument that is not UTF-8 arrives as on POSIX.
NOT_UTF8 = "Yes \udcff"

#: The gates of ``approvals.jsonl`` each test below goes through.
OF_A_WORKFLOW = {"questions_answer", "design_approve", "triage_confirm", "stop_clear", "accept"}
OF_A_SWEEP = {"release_defer"}


def lines_of(workspace: ws.Workspace, gate: str) -> List[Dict[str, Any]]:
    return [line for line in ws.read_jsonl(workspace.approvals_path) if line.get("gate") == gate]


class TestAnswers(ReviewCase):
    def ask(self, text: str = QUESTION) -> None:
        path = os.path.join(self.tmp, "blocks.md")
        ws.write_text(path, text)
        self.assertEqual(run_cli("questions", "record", "--file", path)[0], 6)

    def answered(self, *argv: str) -> Dict[str, Any]:
        """``questions answer Q1 *argv``; the answer ``state.json`` holds."""
        code, out, err = run_cli("questions", "answer", "Q1", *argv)
        self.assertEqual(code, 0, out + err)
        return questions_mod.read(self.state())["questions"][0]["answer"]

    def test_delegated_answer_keeps_its_kind(self):
        self.ask()
        words = "You choose; I have no view on old orders."
        answer = self.answered("--delegate", "--text", words)
        self.assertEqual(answer["kind"], "delegated")
        self.assertNotIn(words, ws.read_text(self.workspace().state_path))
        decisions = ws.read_text(self.workspace().decisions_path)
        self.assertNotIn(words, decisions)
        self.assertTrue(decisions.endswith("- Answer: left to the architect\n"), decisions)
        (line,) = lines_of(self.workspace(), "questions_answer")
        self.assertEqual((line["note"], line["confirmed_by"]), (words, "human"))
        self.assertEqual(line["answer"]["kind"], "delegated")

    def test_an_option_is_mirrored_with_its_text(self):
        self.ask()
        self.answered("--option", "B")
        (line,) = lines_of(self.workspace(), "questions_answer")
        self.assertEqual(line["note"], "B")
        self.assertIn("web", line["answer"]["option_text"])

    def test_delegate_answer_needs_words(self):
        self.ask()
        for argv, said in (
            (("--delegate",), "--delegate needs --text"),
            (("--delegate", "--text", " "), "--text"),
            (("--delegate", "--text", "one\ntwo"), "one line"),
            (("--option", "A", "--text", "Leave them."), "exactly one of"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused_untouched(2, "questions", "answer", "Q1", *argv))
                self.assertEqual(lines_of(self.workspace(), "questions_answer"), [])


class TestWorkflowGates(ReviewCase):
    def ok(self, *argv: str) -> None:
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 0, "%s: %s%s" % (argv, out, err))

    def test_every_gate_record_has_words(self):
        """The workflow's own gates, each asked once; :data:`OF_A_WORKFLOW`. Level A has them all."""
        self.configure(tests={"commands": [list(c) for c in self.COMMANDS]}, gates={"level": "A"})
        path = os.path.join(self.tmp, "blocks.md")
        ws.write_text(path, QUESTION)
        self.assertEqual(run_cli("questions", "record", "--file", path)[0], 6)
        self.ok("questions", "answer", "Q1", "--text", WORDS)
        self.reply("architect", PLAN)
        self.reply("design_reviewer", "NO_FINDINGS\n")
        self.ok("design")
        self.ok("design", "review")
        self.ok("design", "approve", "--note", WORDS)
        home_state.record_stop(self.store, "ref", self.workspace().workflow, "x")
        self.ok("stop", "clear", "--note", WORDS)
        ids = [str(found["id"]) for found in self.reviewed()["findings"]]
        self.ok("triage", *ids, "--status", "accepted", "--note", "Print the right word.")
        self.ok("triage", "--confirm", "--note", WORDS)
        self.ok("triage", *ids, "--status", "rejected")
        self.ok("accept", "--note", WORDS)
        state = self.state()
        cleared = [e for e in state["events"] if e.get("stage") == "stop_clear"][-1]
        recorded = {
            "questions_answer": questions_mod.read(state)["questions"][0]["answer"]["text"],
            "design_approve": state[approval_mod.STAGE]["note"],
            "triage_confirm": state[stage_gate.TRIAGE_CONFIRMATION]["note"],
            "stop_clear": cleared["note"],
            "accept": state[acceptance_mod.STAGE]["note"],
        }
        self.assertEqual(set(recorded), OF_A_WORKFLOW)
        for gate, words in recorded.items():
            with self.subTest(gate=gate):
                self.assertEqual(words, WORDS)
                (line,) = lines_of(self.workspace(), gate)
                self.assertEqual((line["note"], line["confirmed_by"]), (WORDS, "human"))

    def test_words_that_are_not_utf8_are_refused(self):
        """Lone surrogates, which a POSIX argument that is not UTF-8 arrives as, can be written nowhere."""
        path = os.path.join(self.tmp, "blocks.md")
        ws.write_text(path, QUESTION)
        self.assertEqual(run_cli("questions", "record", "--file", path)[0], 6)
        home_state.record_stop(self.store, "ref", self.workspace().workflow, "x")
        self.assertIn("not valid UTF-8", self.refused_untouched(2, "stop", "clear", "--note", NOT_UTF8))
        self.assertIsNotNone(home_state.read_stop(self.store))
        self.ok("stop", "clear", "--note", WORDS)
        for argv in (
            ("questions", "answer", "Q1", "--text", NOT_UTF8),
            ("questions", "answer", "Q1", "--delegate", "--text", NOT_UTF8),
            ("design", "approve", "--note", NOT_UTF8),
            ("accept", "--note", NOT_UTF8),
        ):
            with self.subTest(argv=argv):
                self.assertIn("not valid UTF-8", self.refused_untouched(2, *argv))

    def test_no_gate_is_left_out(self):
        self.assertEqual(OF_A_WORKFLOW | OF_A_SWEEP, set(interventions.GATE_RECORDS))


class TestSweepGate(ReleaseCase):
    def test_every_gate_record_has_words(self):
        self.sweep(finding())
        self.triage("accepted", "F1")
        code, _out, err = run_cli("release", "defer", "c01/F1", "--note", NOT_UTF8)
        self.assertEqual(code, 2, err)
        self.assertIn("not valid UTF-8", err)
        code, out, err = run_cli("release", "defer", "c01/F1", "--note", WORDS)
        self.assertEqual(code, 0, out + err)
        (line,) = lines_of(self.chunk(), "release_defer")
        self.assertEqual((line["note"], line["confirmed_by"]), (WORDS, "human"))


@unittest.skipUnless(has_git(), "needs git")
class TestProjectGates(AcceptCase):
    def test_every_gate_record_has_words(self):
        """``project.json``: ``task confirm``, ``task accept`` and ``task reject``."""
        self.save()
        self.ok("task", "confirm", "--note", WORDS)
        self.reviewed(self.worktree("one"), {"new.txt": "new\n"})
        self.ok("task", "accept", "--note", WORDS)
        self.ok("task", "reject", "orders.report", "--note", WORDS)
        tasks = self.record()["tasks"]
        found = {d["kind"]: d for task in tasks.values() for d in task["decisions"]}
        self.assertEqual(set(found), {"confirm", "accept", "reject"})
        for kind, decision in found.items():
            with self.subTest(kind=kind):
                self.assertEqual((decision["note"], decision["confirmed_by"]), (WORDS, "human"))


class TestDelegatedRecords(RecheckCase):
    def test_delegated_records_never_name_the_human(self):
        entry = self.delegate("# Plan\n\n## Files to Modify\n- `src/config.py`\n")
        context = self.context()
        line = interventions.record_approval(
            context,
            "design_approve",
            None,
            by=entry["by"],
            confirmed_by=entry["confirmed_by"],
            gate_basis=entry["gate_basis"],
            approver=entry["approver"],
            approver_answer=entry["answer"],
            conditions=entry["conditions"],
        )
        event = self.events(approval_mod.STAGE)[-1]
        for where, found in (("entry", entry), ("event", event), ("line", line)):
            with self.subTest(where=where):
                self.assertEqual(
                    (found["by"], found["confirmed_by"], found["gate_basis"]),
                    ("delegated", "approver", "rules and approver"),
                )
                self.assertIsNone(found.get("note"))
        self.assertNotIn("note", entry)
        self.assertNotIn("note", event)
        self.assertEqual((entry["answer"], line["approver_answer"]), (ANSWER, ANSWER))
        self.assertEqual(line["approver"], DELEGATION["approver"])
        self.assertEqual(line["pin"], home_state.digest_of(entry))
        with self.subTest(where="the implementer's prompt"):
            self.assertNotIn(REASON, stages_build.implementer_prompt(context, "# Plan\n"))
        self.writes_config()
        self.assertEqual(self.implement()[0], 5)
        lines = self.mirrored("design_recheck")
        self.assertEqual(len(lines), 1)
        for found in lines:
            self.assertIsNone(found["confirmed_by"])
            self.assertIsNone(found["note"])
            self.assertEqual((found["by"], found["gate_basis"]), ("cli", "computed by the CLI"))
            self.assertEqual(found["pin"], home_state.digest_of(self.recheck()))


if __name__ == "__main__":
    unittest.main()
