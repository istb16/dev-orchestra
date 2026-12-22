"""The deadline of a ``fix`` holds the fix check it ends with (T5 PR 1, 1.6)."""

from __future__ import annotations

import time
import unittest
from typing import Any, Dict, Optional, Sequence

from helpers import TEST_WORKFLOW
from test_fallback import OTHER, install_othermock, runs_of, script, script_left
from test_fix_handoff import HandoffCase

from orchestra import cast as cast_mod
from orchestra import fallback, fix_check, pipeline, stage_context, stages_design
from orchestra import jobs as jobs_mod
from orchestra.pipeline import RUNS_PER_SEAT


class FixDeadline(HandoffCase):
    """The checker on ``othermock``, with ``mock``'s reviewers as its fallback."""

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        install_othermock(self)
        super().configure(dict({"fix_checker": {"provider": OTHER}}, **(roles or {})), drop, **blocks)

    def test_fix_deadline_covers_checker_chain(self):
        ctx = stage_context.open_context(self.project, TEST_WORKFLOW)
        cast = cast_mod.load(ctx.workspace, self.store)
        allow = cast_mod.fallback_allow(ctx.loaded)

        def chain(stage: str, command: str) -> float:
            """Every run ``stage``'s one seat may make, at its deadline."""
            (seat,) = cast_mod.seats(cast, stage)
            one = pipeline.run_seconds(ctx.loaded, command)
            assert one is not None
            return one * RUNS_PER_SEAT * (1 + len(fallback.candidates(seat, allow)))

        (checker,) = cast_mod.seats(cast, fix_check.STAGE)
        self.assertEqual([entry["provider"] for entry in fallback.candidates(checker, allow)], ["mock"])
        bound = stages_design.job_seconds(ctx, "fix", {})
        assert bound is not None
        self.assertGreaterEqual(bound, chain("fix", "fix") + chain(fix_check.STAGE, fix_check.COMMAND))
        self.assertEqual(
            bound,
            chain("fix", "fix") + chain(fix_check.STAGE, fix_check.COMMAND) + jobs_mod.DEADLINE_SLACK_SECONDS,
        )

        # The longest the checker's seat may take: a reminder, then the other vendor.
        self.accepted()
        self.edits("fixer", files={"lib.py": "RETRIES = 5\n"})
        script(self, {OTHER: ["unparsed", "unparsed"]})
        began = time.monotonic()
        code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertLess(time.monotonic() - began, bound)
        self.assertEqual(script_left(self), {})
        self.assertEqual(runs_of(self, "fix_checker"), [OTHER, OTHER, "mock"])


if __name__ == "__main__":
    unittest.main()
