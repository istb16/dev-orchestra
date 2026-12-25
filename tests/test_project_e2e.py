"""A Project of three tasks from its first save to ``merged``, on the mock provider (T7).

Real linked worktrees, and every command as a user types it. The two tasks
that depend on nothing run at once: what the second does while the first's
implementer works is done by processes of its own.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from typing import List, Tuple
from unittest import mock

from helpers import SCRIPTS_DIR, has_git, mock_writing, run_cli
from test_containment import has_merge_tree, old_git
from test_peers import PASSED, PeerCase
from test_project_commands import NOTE
from test_project_file import changed
from test_project_start import APART

from orchestra import home_state, peers
from orchestra import workspace as ws
from orchestra.providers import mock as mock_provider

ENTRY = os.path.join(SCRIPTS_DIR, "dev_orchestra2.py")

_BUDGET = "    budget_usd: 5\n"
_PAGE = "  - id: page\n    title: Show the report\n    depends_on: [schema, report]\n"
#: ``schema`` and ``report``, which depend on nothing, and ``page``, which depends on both.
THREE = changed(_BUDGET, _BUDGET + _PAGE, APART) + (
    "\n## Task: page\n\nShow the report on a page.\n\nDone when: the page lists the channels.\n"
)


@unittest.skipUnless(has_git() and has_merge_tree(), "needs git merge-tree --write-tree")
class TestProjectEndToEnd(PeerCase):
    DEFINITION = THREE

    def merge(self, branch: str) -> None:
        self.git("merge", "-q", "--no-ff", "--no-edit", branch)

    def test_three_task_project_to_merged(self):
        states = self.states()
        self.assertEqual(states.pop("orders.page"), "confirmed")
        self.assertEqual(states, {"orders.schema": "running", "orders.report": "running"})

        # Both designed; the second is approved, and commits, while the first's implementer works.
        self.designed(self.two, "shared.txt")
        self.designed(self.one, "shared.txt")
        self.assertEqual(run_cli("design", "approve", "--note", NOTE)[0], 0)
        edits = {"files": {"shared.txt": self.shared(l2="one")}}
        ws.write_json(os.path.join(self.mock_dir, "implementer.edits.json"), edits)
        meanwhile: List[Tuple[int, str]] = []
        real_apply = mock_provider._apply_edits

        def beside(role: str, cwd: str) -> None:
            argv = [sys.executable, ENTRY, "design", "approve", "--note", NOTE]
            done = subprocess.run(argv, cwd=self.two, capture_output=True, encoding="utf-8", timeout=120)
            meanwhile.append((done.returncode, done.stderr))
            ws.write_text(os.path.join(self.two, "shared.txt"), self.shared(l10="two"))
            self.commit(self.two)
            real_apply(role, cwd)

        with mock_writing(), mock.patch.object(mock_provider, "_apply_edits", beside):
            code, out, err = run_cli("implement")
        self.assertEqual(code, 0, out + err)
        ((approved, said),) = meanwhile
        self.assertEqual(approved, 0, said)
        self.assertIn(PASSED, said)
        self.assertIn("refs/heads/two moved", err)
        self.assertIsNone(home_state.read_stop(self.store))
        events = ws.Workspace(self.one, workflow="orders.schema-1").read_state()["events"]
        (moved,) = [event["refs"] for event in events if event["stage"] == peers.PEER_REFS]
        self.assertEqual([move["task"] for move in moved], ["orders.report"])

        # The third waits until both are accepted, and then until both are in its HEAD.
        self.accepted(self.one, {"one.txt": "one\n"}, "schema")
        three = self.worktree("three", "one")
        err = self.refused_start(three, "--task", "orders.page")
        self.assertIn("waits for what it depends on to be accepted: orders.report", err)
        self.accepted(self.two, {"two.txt": "two\n"}, "report")
        err = self.refused_start(three, "--task", "orders.page")
        self.assertIn("depends on orders.report", err)
        self.assertIn("not in HEAD here", err)
        self.at(three, "merge", "-q", "--no-edit", "two")
        self.begin(three, "orders.page")
        self.accepted(three, {"page.txt": "page\n"}, "page")
        self.assertEqual(set(self.states().values()), {"accepted"})

        os.chdir(self.project)
        for branch in ("one", "two", "three"):
            self.merge(branch)
        # The second's file was edited by both, so only the merge step finds it.
        found = {"orders.schema": "merged", "orders.report": "accepted", "orders.page": "merged"}
        with mock.patch.object(ws, "git", side_effect=old_git):
            self.assertEqual(self.states(), found)
        self.assertEqual(self.states(), dict(found, **{"orders.report": "merged"}))
        shown = self.ok("project", "show")
        self.assertEqual(shown["counts"]["merged"], 3)
        self.assertEqual(self.registered(), {})


if __name__ == "__main__":
    unittest.main()
