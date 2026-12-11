"""Each reviewer's tool uses, handed to the sink the round gave it.

What `review run --progress` echoed from those sinks, and the stuck notice in
its log, stayed with the 1.x CLI (#461).
"""

from __future__ import annotations

import os
import unittest
from typing import List
from unittest import mock

from helpers import IsolatedCase, has_git

from orchestra import activity, review_fanout
from orchestra import config as config_mod
from orchestra import review as review_mod
from orchestra.providers.mock import MockProvider

PANEL = (
    # quality: a snapshot this small would otherwise cut the panel to one reviewer.
    "version: 1\noptimization:\n  level: quality\nreviewers:\n"
    "  - id: alpha\n    provider: mock\n    role: general\n"
    "  - id: beta\n    provider: mock\n    role: general\n"
)


class _Raising(MockProvider):
    def _launch(self, *args, **kwargs):
        raise RuntimeError("the adapter fell over")


@unittest.skipUnless(has_git(), "git is required")
class _SnapshotCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        # Committed with the code, so the reviewer ids are not in the diff
        # every prompt carries.
        self.write(".dev-orchestra.yaml", PANEL)
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.commit_all("init")
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        self.workspace = self.cli_workspace()
        review_mod.create_snapshot(self.workspace)


class TestFanOutSinks(_SnapshotCase):
    def setUp(self):
        super().setUp()
        self.seen: List[str] = []

    def sinks(self, reviewer_id: str) -> activity.Sink:
        return activity.Sink(echo=self.seen.append)

    def run_one(self) -> review_fanout.ReviewerRun:
        reviewer = config_mod.make_reviewer("solo", "mock", "small", "general")
        options = review_mod.FanoutOptions(parallel=False, activity_for=self.sinks)
        runs = review_mod.run_reviews([reviewer], self.workspace, options)
        return runs[0]

    def test_a_raising_provider_still_says_done_and_leaves_no_sink_behind(self):
        with mock.patch.object(review_fanout, "get_provider", lambda name: _Raising()):
            run = self.run_one()
        self.assertEqual(run.status, "failed")
        self.assertEqual(self.seen, ["done: failed"])
        self.assertIsNone(activity.current())

    def test_the_echo_is_capped_per_reviewer(self):
        os.environ["DEV_ORCHESTRA2_MOCK_ACTIVITY"] = "a|b|c|d"
        with mock.patch.object(activity, "ECHO_LIMIT", 2):
            self.run_one()
        self.assertEqual(self.seen, ["a", "b", activity.ECHO_CUT, "done: ok"])


if __name__ == "__main__":
    unittest.main()
