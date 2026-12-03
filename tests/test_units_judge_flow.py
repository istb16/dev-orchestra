"""The units judge across a whole workflow: architect, design review, approval (#428).

The judge rewrites the plan inside ``run architect``, before any review round
freezes it, so nothing downstream may see the judge's work as a change.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import unittest
from typing import Any, Dict, List
from unittest import mock

from helpers import read_file, run_cli
from test_design_review import DesignReviewCase
from test_units_judge import ABC, HEAD, KNOWN, PLAN_NONE, STEPS, answer, sections, yaml_block

from orchestrator import approval as approval_mod
from orchestrator import units as units_mod
from orchestrator import units_judge
from orchestrator.providers.mock import MockProvider

ROLE = "units_judge:\n  provider: mock\n  model:\n    family: small\n"

#: The judge's prompt starts with this; the architect's and the reviewers' never do.
JUDGE_PROMPT = "Units judge."

#: The architect's own three-unit split, with sections, as a revision may write it.
PLAN_ABC = (
    HEAD
    + "## Units\n\nThree pieces.\n\n"
    + yaml_block(("u-a", ["src/a.py"], []), ("u-b", ["src/b.py"], []), ("u-c", ["src/c.py"], []))
    + "\n"
    + STEPS
    + sections("u-a", "u-b", "u-c")
    + "\nRevised.\n"
)

UNITS_SPAN = re.compile(r"^## Units\n.*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def units_span(text: str) -> str:
    match = UNITS_SPAN.search(text)
    assert match is not None, "no ## Units in the plan"
    return match.group(0)


class FlowCase(DesignReviewCase):
    """The design review's mock panel, a mock architect and a mock judge."""

    def setUp(self):
        super().setUp()
        project = os.path.join(self.project, ".dev-orchestra.yaml")
        existing = read_file(project) if os.path.isfile(project) else "version: 1\n"
        self.write(".dev-orchestra.yaml", existing.rstrip("\n") + "\n" + ROLE)
        self.judge_text = answer(*ABC)
        original = MockProvider.run

        def routed(provider, prompt, *args, **kwargs):
            if not prompt.startswith(JUDGE_PROMPT):
                return original(provider, prompt, *args, **kwargs)
            # The mock reads ``review.txt`` from the mock dir before the inline
            # response, and the judge runs in review mode: hide the reviewers' file.
            judged = {"DEV_ORCHESTRA_MOCK_RESPONSE": self.judge_text, "DEV_ORCHESTRA_MOCK_DIR": ""}
            with mock.patch.dict(os.environ, judged):
                return original(provider, prompt, *args, **kwargs)

        self.enterContext(mock.patch.object(MockProvider, "run", routed))
        self.enterContext(mock.patch.object(units_mod, "known_files", return_value=KNOWN))

    def architect(self, text: str, *extra: str):
        """Have the mock architect answer with ``text``, written to the plan."""
        self.write_mock("plan.txt", text)
        return run_cli("run", "architect", "--prompt", "x", "--output", ".ai/plan.md", *extra)

    def resume(self, text: str):
        self.write_mock("plan.txt", text)
        self.write("resume.md", "Revise: findings only.\n")
        self.write("fresh.md", "Revise the plan.\n")
        return run_cli(
            "run",
            "architect",
            "--prompt-file",
            "fresh.md",
            "--output",
            ".ai/plan.md",
            "--resume",
            "--resume-prompt-file",
            "resume.md",
        )

    def write_mock(self, name: str, text: str) -> None:
        with open(os.path.join(self.mock_dir, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def plan(self) -> str:
        return read_file(self.workspace.plan_path)

    def records(self) -> List[Dict[str, Any]]:
        return self.workspace.read_state().get(units_judge.STATE_KEY) or []

    def events(self, stage: str) -> List[Dict[str, Any]]:
        return [e for e in self.workspace.read_state().get("events") or [] if e.get("stage") == stage]

    def revisions(self) -> Any:
        """The report's revision attempts: plan-writing architect runs after the initial one."""
        code, out, err = run_cli("optimization", "report", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)["architect_revisions"]["attempts"]


class TestJudgedPlanFlow(FlowCase):
    def test_judged_plan_review_then_approve_not_stale(self):
        code, _, err = self.architect(PLAN_NONE)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.records()[-1]["outcome"], "applied", self.records()[-1])
        judged = self.plan()
        self.assertEqual([u.name for u in units_mod.parse(judged)], ["u-a", "u-b", "u-c"])

        code, _, err = run_cli("review", "run", "--design")
        self.assertEqual(code, 0, err)
        # The round froze the judged plan, not the architect's.
        self.assertEqual(read_file(self.design.snapshot_path), judged)

        code, out, err = run_cli("design", "approve", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["sha256"], approval_mod.plan_digest(judged))

        status = json.loads(run_cli("status", "--json")[1])
        approval = status["design_approval"]
        self.assertEqual(approval["state"], "approved")
        self.assertIs(approval["matches_current_plan"], True)
        self.assertEqual(approval["approved_sha256"], approval["plan_sha256"])
        self.assertIs(approval_mod.findings_of_current_plan(self.workspace, judged), True)
        # One architect run: the initial design, and no revision counted for the judge.
        self.assertEqual(self.revisions(), 0)
        self.assertIs(status["units_judge"]["for_current_plan"], True)


class TestJudgedRevisions(FlowCase):
    def test_resume_revision_same_split_other_order(self):
        self.assertEqual(self.architect(PLAN_NONE)[0], 0)
        self.judge_text = answer(*reversed(ABC))
        code, _, err = self.resume(PLAN_ABC)
        self.assertEqual(code, 0, err)

        # The architect's second text already had the split: nothing was rewritten.
        self.assertEqual(self.plan(), PLAN_ABC)
        records = self.records()
        self.assertEqual(len(records), 2)
        self.assertEqual((records[1]["outcome"], records[1]["used"]), ("same", True))
        self.assertEqual(records[1]["plan_sha256"], approval_mod.plan_digest(PLAN_ABC))
        self.assertEqual(len(self.events("architect")), 2)
        self.assertEqual(len(self.events("units_judge")), 2)
        # Two architect runs: the initial design and one revision.
        self.assertEqual(self.revisions(), 1)

    def test_resume_revision_keeps_previous_split(self):
        self.assertEqual(self.architect(PLAN_NONE)[0], 0)
        first = self.plan()
        self.assertEqual(run_cli("review", "run", "--design")[0], 0)
        frozen = read_file(self.design.snapshot_path)
        self.assertEqual(frozen, first)

        # The revision drops ## Units; the judge proposes the previous split again.
        revised = PLAN_NONE + "\nRevised.\n"
        code, _, err = self.resume(revised)
        self.assertEqual(code, 0, err)
        record = self.records()[-1]
        self.assertEqual((record["outcome"], record["restored"], record["used"]), ("applied", True, True))

        new = self.plan()
        self.assertNotEqual(new, revised)
        self.assertEqual(units_span(new), units_span(frozen))
        # The revision diff shows no line inside the span.
        inside = set(units_span(frozen).splitlines())
        changed = [
            line[1:]
            for line in difflib.unified_diff(frozen.splitlines(), new.splitlines(), lineterm="", n=0)
            if line[:1] in "+-" and line[:3] not in ("+++", "---")
        ]
        self.assertEqual([line for line in changed if line in inside and line.strip()], [])


if __name__ == "__main__":
    unittest.main()
