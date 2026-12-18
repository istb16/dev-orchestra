"""``doctor`` (``health``): the configuration, the home, the hooks and the records (T3 PR 2).

P14: exit 0 on a clean workflow, exit 1 on a broken chain, a gate with no
``approvals.jsonl`` line, or a home inside the workspace; a cached merge that
main no longer holds. P14b: under a scope stop ``doctor`` still runs, skips
the merged check and makes no git call (the T2 git shim counts them), while
``report metrics`` exits 10 and ``intervene`` records.
"""

from __future__ import annotations

import contextlib
import json
import os
from typing import Iterator

from helpers import CliCase, git_shim, run_cli

from orchestra import health, home_state, metrics, records, stage_runner
from orchestra import workspace as ws


@contextlib.contextmanager
def journaled() -> Iterator[None]:
    """The writes of a fixture that stands for a CLI command, journaled as the CLI's are."""
    previous = ws.write_hook()
    records.install()
    try:
        yield
    finally:
        ws.set_write_hook(previous)


class DoctorCase(CliCase):
    def setUp(self) -> None:
        super().setUp()
        code, out, err = run_cli("start", "--request", self.request_file, "--task", "1")
        self.assertEqual(code, 0, out + err)

    def doctor(self, expected: int) -> str:
        code, out, err = run_cli("doctor")
        self.assertEqual(code, expected, out + err)
        return out

    def break_the_chain(self) -> None:
        """A line added to ``interventions.jsonl`` by hand: no node journals it."""
        ws.append_jsonl(self.workspace().interventions_path, '{"kind": "forged"}')


class TestDoctor(DoctorCase):
    """P14."""

    def test_p14_a_clean_workflow_exits_0(self):
        out = self.doctor(0)
        self.assertIn("ok      home:", out)
        self.assertIn("ok      workflow %s: the records verify (task 1)" % self.workspace().workflow, out)
        self.assertTrue(out.rstrip().endswith("doctor: ok"))
        code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["problems"]), (True, 0))

    def test_p14_a_broken_chain_exits_1(self):
        self.break_the_chain()
        out = self.doctor(1)
        self.assertIn("problem workflow %s: the chain is broken" % self.workspace().workflow, out)
        self.assertIn("doctor: 1 problem", out)

    def test_p14_a_gate_with_no_approvals_line_exits_1(self):
        workspace = self.workspace()
        with journaled():
            state = workspace.read_state()
            state["design_approval"] = {"state": "approved"}
            workspace.write_state(state)
        out = self.doctor(1)
        self.assertIn("design_approval is recorded with no design_approve line in approvals.jsonl", out)

    def test_p14_a_home_inside_the_workspace_exits_1(self):
        os.environ["DEV_ORCHESTRA2_HOME"] = os.path.join(self.project, ".home")
        out = self.doctor(1)
        self.assertIn("problem home:", out)

    def test_p14_a_cached_merge_main_no_longer_holds_exits_1(self):
        self.write("app.py", "one\n")
        self.commit_all("init")
        self.git("branch", "-M", "main")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.write("app.py", "two\n")
        self.commit_all("the task")
        gone = self.git("rev-parse", "HEAD").stdout.strip()
        tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
        store = home_state.open_store(self.project)
        found = {"merged": True, "sha": gone, "at": ws.utcnow(), "source": metrics.SOURCE_REFLOG}
        found["tree"] = tree
        metrics.write_cache(store, "1", found, "main")
        self.git("reset", "-q", "--hard", base)
        out = self.doctor(1)
        self.assertIn("task 1 is cached as merged at %s, which is no longer on main" % gone[:7], out)

    def test_a_configuration_that_does_not_load_exits_1(self):
        self.write(".dev-orchestra.yaml", "[1]\n")
        out = self.doctor(1)
        self.assertIn("problem config:", out)


class TestDoctorUnderAStop(DoctorCase):
    """P14b."""

    def stop(self) -> None:
        store = home_state.open_store(self.project)
        with journaled():
            stage_runner.record_scope_stop(self.workspace(), store, "ref", ["x"])

    def test_p14b_doctor_runs_with_no_git_call(self):
        self.stop()
        with git_shim(self) as log:
            clean = run_cli("doctor")
            self.break_the_chain()
            broken = run_cli("doctor")
            calls = log.calls()
        self.assertEqual(clean[0], 0, clean)
        self.assertIn(health.MERGED_SKIPPED, clean[1])
        self.assertEqual(broken[0], 1, broken)
        self.assertIn(health.MERGED_SKIPPED, broken[1])
        self.assertEqual(calls, [], "git ran under the stop")

    def test_p14b_report_metrics_exits_10_and_intervene_records(self):
        self.stop()
        with git_shim(self) as log:
            self.assertEqual(run_cli("report", "metrics")[0], 10)
            said = run_cli("intervene", "--kind", "hand-git", "--reason", "Reset the branch by hand.")
            calls = log.calls()
        self.assertEqual(said[0], 0, said)
        self.assertEqual(calls, [], "git ran under the stop")
