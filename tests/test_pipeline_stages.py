"""The deadline of a ``fix``, and of a ``test``, holds the fix check it runs (T5 PR 1, 1.6)."""

from __future__ import annotations

import unittest
from typing import Any, Dict, Optional, Sequence

from helpers import TEST_WORKFLOW
from test_fallback import OTHER, install_othermock, runs_of, script, script_left
from test_fix_handoff import HandoffCase

from orchestra import cast as cast_mod
from orchestra import fallback, fix_check, pipeline, stage_context, stages_design
from orchestra import jobs as jobs_mod
from orchestra.pipeline import RUNS_PER_SEAT
from orchestra.stages_build import TEST_TIMEOUT


class FixDeadline(HandoffCase):
    """The checker on ``othermock``, with ``mock``'s reviewers as its fallback."""

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        install_othermock(self)
        super().configure(dict({"fix_checker": {"provider": OTHER}}, **(roles or {})), drop, **blocks)

    def setUp(self) -> None:
        super().setUp()
        self.ctx = stage_context.open_context(self.project, TEST_WORKFLOW)
        self.cast = cast_mod.load(self.ctx.workspace, self.store)
        self.allow = cast_mod.fallback_allow(self.ctx.loaded)

    def chain(self, stage: str, command: str) -> float:
        """Every run ``stage``'s one seat may make, at its deadline."""
        (seat,) = cast_mod.seats(self.cast, stage)
        one = pipeline.run_seconds(self.ctx.loaded, command)
        assert one is not None
        return one * RUNS_PER_SEAT * (1 + len(fallback.candidates(seat, self.allow)))

    def test_fix_deadline_covers_checker_chain(self):
        (checker,) = cast_mod.seats(self.cast, fix_check.STAGE)
        self.assertEqual([entry["provider"] for entry in fallback.candidates(checker, self.allow)], ["mock"])
        checking = self.chain(fix_check.STAGE, fix_check.COMMAND)
        self.assertEqual(
            stages_design.job_seconds(self.ctx, "fix", {}),
            self.chain("fix", "fix") + checking + jobs_mod.DEADLINE_SLACK_SECONDS,
        )

        # A reminder, then the other vendor.
        self.accepted()
        self.edits("fixer", files={"lib.py": "RETRIES = 5\n"})
        script(self, {OTHER: ["unparsed", "unparsed"]})
        code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(script_left(self), {})
        ran = runs_of(self, "fix_checker")
        self.assertEqual(ran, [OTHER, OTHER, "mock"])
        # Every one of them, at its whole deadline, is within what the bound allows the check.
        one = pipeline.run_seconds(self.ctx.loaded, fix_check.COMMAND)
        assert one is not None
        self.assertLessEqual(len(ran) * one, checking)

    def test_test_deadline_with_and_without_a_pending_check(self):
        """``test`` allows for the check only while one is owed."""
        alone = float(TEST_TIMEOUT) * len(self.COMMANDS) + jobs_mod.DEADLINE_SLACK_SECONDS
        checking = self.chain(fix_check.STAGE, fix_check.COMMAND)
        self.assertGreater(checking, 0)
        self.assertEqual(stages_design.job_seconds(self.ctx, "test", {}), alone)
        workspace = self.workspace()
        workspace.record_event("review_fixer", "ok", {"iteration": 1, "check_owed": True})
        self.assertEqual(stages_design.job_seconds(self.ctx, "test", {}), alone + checking)
        workspace.record_event("fix_check", "ok", {"iteration": 1, "check": "ok"})
        self.assertEqual(stages_design.job_seconds(self.ctx, "test", {}), alone)


if __name__ == "__main__":
    unittest.main()
