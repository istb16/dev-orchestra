"""The design half end to end on mock, through the CLI as a user types it.

``start`` -> ``questions ask`` -> ``questions answer`` -> ``design`` ->
``design review`` -> ``triage --design`` -> ``design approve``, in a temporary
repository with a temporary 2.0 home. Also T2-N16: the questioner's and the
architect's prompt bodies ask for no writing.
"""

from __future__ import annotations

import json
import os
import re
import unittest

from helpers import CliCase, run_cli

from orchestra import approval as approval_mod
from orchestra import cast as cast_mod
from orchestra import home_state, prompts
from orchestra import stages_design as stages

QUESTION = """## Question
- Topic: Existing orders
- Question: Should orders placed before this change get a channel?
- Why it matters: decides whether the migration needs a backfill step
- Option A: Leave them empty
- Option B: Backfill them as "web"
- Recommended: B -- almost every older order came from the web shop
"""

#: With a trailing blank line and a non-ASCII character, so "byte-identical"
#: means it. LF only: the mock reads its reply in text mode.
PLAN = (
    "# Plan\n\n## Goal\nRecord each order's channel — web or shop.\n\n## Proposed Change\nAdd a column.\n\n"
)

FINDING = """## Finding
- Severity: high
- File: plan.md
- Line: n/a
- Category: correctness
- Problem: the plan never says how the column is filled for old orders
- Impact: the migration may leave nulls the report cannot group
- Evidence: Proposed Change
- Recommended fix: name the backfill
"""

NOTE = "Approved: add the channel column and backfill old orders as web."


class TestTheDesignHalf(CliCase):
    def test_the_whole_design_half_on_mock(self):
        home = home_state.home_dir()
        self.assertEqual(os.path.realpath(home), os.path.realpath(self.config_home))
        self.assertTrue(
            os.path.realpath(home).startswith(os.path.realpath(self.tmp) + os.sep),
            "the home is not the temp one",
        )
        self.reply("questioner", QUESTION)
        architect = os.path.join(self.mock_dir, "architect.txt")
        with open(architect, "w", encoding="utf-8", newline="") as handle:
            handle.write(PLAN)
        self.reply("design_reviewer", FINDING)
        workspace = self.workspace()

        self.start()
        with open(cast_mod.cast_path(workspace), encoding="utf-8") as handle:
            cast = json.load(handle)
        sources = [
            seat["source"] for stage in cast_mod.STAGES for seat in cast["stages"][stage]["perspectives"]
        ]
        self.assertTrue(sources)
        self.assertEqual(set(sources), {"default"})

        code, out, err = run_cli("questions", "ask")
        self.assertEqual(code, 6, out + err)
        self.assertIn("Q1", out)

        code, out, err = run_cli("questions", "answer", "Q1", "--option", "B")
        self.assertEqual(code, 0, out + err)

        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)
        with open(workspace.plan_path, "rb") as handle, open(architect, "rb") as canned:
            self.assertEqual(handle.read(), canned.read())

        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 0, out + err)
        with open(workspace.design_review().consolidated_json_path, encoding="utf-8") as handle:
            data = json.load(handle)
        ids = [str(f["id"]) for f in data["findings"]]
        self.assertTrue(ids, data)

        code, out, err = run_cli(
            "triage", "--design", *ids, "--status", "accepted", "--note", "Name the backfill."
        )
        self.assertEqual(code, 0, out + err)

        code, out, err = run_cli("design", "approve", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        entry = workspace.read_state()[approval_mod.STAGE]
        _, digest = approval_mod.read_plan(workspace)
        self.assertEqual(entry["sha256"], digest)
        self.assertEqual(entry["note"], NOTE)
        self.assertEqual(entry["confirmed_by"], approval_mod.CONFIRMED_BY)
        self.assertEqual(entry["gate_basis"], approval_mod.GATE_BASIS)
        self.assertEqual(entry["session_id"], "")
        self.assertIs(entry["last_revision_reviewed"], True)
        self.assertEqual(entry["design_round"], data["snapshot"]["round_id"])
        self.assertEqual(entry["open_findings"], ids)
        self.assertIs(entry["open_findings_of_current_plan"], True)
        store = home_state.open_store(self.project)
        self.assertEqual(home_state.gate_problem(store, workspace.workflow, approval_mod.STAGE, entry), "")

        roles = [line.get("role") for line in self.traced()]
        # T6: ``design`` asks the casting judge before the architect and again on its plan.
        designed = ["judge_cast", "architect", "judge_cast"]
        self.assertEqual(roles, ["questioner", *designed, "design_reviewer", "design_reviewer"])

        code, out, err = run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn("plan approval: approved", out)


class TestTemplates(unittest.TestCase):
    """T2-N16: outside the preamble, neither prompt body asks the seat to write anything."""

    FORBIDDEN = re.compile(r"\b(commit|push|merge|save to|write to)\b", re.IGNORECASE)

    def test_the_architect_and_questioner_templates(self):
        for name, body in (
            ("questioner", stages.QUESTIONER_TEMPLATE),
            ("architect", stages.ARCHITECT_TEMPLATE),
            ("revision", stages.REVISION_TEMPLATE),
        ):
            with self.subTest(template=name):
                self.assertIsNone(self.FORBIDDEN.search(body), body)
                self.assertNotIn(prompts.preamble("architect").strip().splitlines()[0], body)


if __name__ == "__main__":
    unittest.main()
