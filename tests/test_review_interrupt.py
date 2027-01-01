"""Ctrl-C during a parallel review round: it ends the CLIs that run, and starts no other."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from typing import Any, Dict, List
from unittest import mock

from helpers import IsolatedCase

from orchestra import execution, execution_tree, review_fanout
from orchestra import workspace as ws

#: How long each stand-in for a CLI runs unless it is ended.
RUN_SECONDS = 60.0


class TestCtrlC(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.workspace = ws.Workspace(self.project)
        self.workspace.ensure()
        ws.write_text(self.workspace.snapshot_path, "diff --git a/x b/x\n+x = 1\n")
        self.outcomes: List[execution.ExecOutcome] = []
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)

    def attempt(self, *_args: Any) -> Any:
        """Stands for one reviewer's run."""
        command = [sys.executable, "-c", "import time; time.sleep(%d)" % RUN_SECONDS]
        self.outcomes.append(execution.execute(command, cwd=self.project, timeout=RUN_SECONDS))
        return mock.Mock(status="failed")

    def interrupted_round(self, reviewers: int) -> float:
        """Run a round and press Ctrl-C once two CLIs run; the seconds it then took to end."""
        pressed: List[float] = []

        def press() -> None:
            limit = time.monotonic() + RUN_SECONDS / 2
            while len(execution_tree.stop_state.active) < 2 and time.monotonic() < limit:
                time.sleep(0.05)
            pressed.append(time.monotonic())
            # On this thread, so that it wakes no wait of the main one.
            signal.raise_signal(signal.SIGINT)

        seats: List[Dict[str, Any]] = [{"id": "seat-%d" % number} for number in range(reviewers)]
        presser = threading.Thread(target=press, daemon=True)
        with mock.patch.object(review_fanout, "_attempt", self.attempt):
            presser.start()
            with self.assertRaises(KeyboardInterrupt):
                review_fanout.run_reviews(seats, self.workspace, review_fanout.FanoutOptions(parallel=True))
        took = time.monotonic() - pressed[0]
        presser.join(timeout=RUN_SECONDS)
        return took

    def test_the_running_clis_are_ended(self) -> None:
        self.assertLess(self.interrupted_round(2), RUN_SECONDS / 2)
        self.assertEqual(len(self.outcomes), 2)
        self.assertNotIn(0, [outcome.exit_code for outcome in self.outcomes])
        self.assertEqual(execution_tree.stop_state.active, [])

    def test_the_next_round_starts_its_clis(self) -> None:
        self.interrupted_round(2)
        self.assertIs(execution_tree.interrupted(), False)
        outcome = execution.execute([sys.executable, "-c", ""], cwd=os.getcwd(), timeout=RUN_SECONDS)
        self.assertEqual(outcome.exit_code, 0)

    def test_no_cli_starts_while_the_round_is_left(self) -> None:
        with mock.patch.object(execution_tree.stop_state, "interrupted", True):
            outcome = execution.execute([sys.executable, "-c", ""], cwd=self.project)
        self.assertFalse(outcome.started)
