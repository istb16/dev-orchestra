"""What a Project's tasks cost: the refresh after each command, the budget warnings, both figures (T7)."""

from __future__ import annotations

import os
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from unittest import mock

from helpers import has_git, remove_tree, run_cli
from test_drive import wait_until
from test_project_accept import AcceptCase
from test_project_commands import NOTE
from test_project_file import DEFINITION, changed, without_report
from test_project_start import APART
from test_stages_build import BuildCase

from orchestra import home_state, metrics, pipeline, project_cost, project_store
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws
from orchestra.providers import MODE_IMPLEMENT, RunResult, get_provider


def spend(workspace: ws.Workspace, usd: Optional[float], hours: int = 0) -> None:
    """Record a design run of ``usd`` (None: one nobody priced), ended ``hours`` from now."""
    at = datetime.now(timezone.utc) + timedelta(hours=hours)
    event: Dict[str, Any] = {
        "stage": pipeline.CAST_EVENTS["design"],
        "status": "ok",
        "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "invoked": True,
        "usage": {} if usd is None else {"cost_usd": usd},
    }
    state = workspace.read_state()
    state.setdefault("events", []).append(event)
    workspace.write_state(state)


class CostCase(AcceptCase):
    """``orders.report`` has a budget of $5, ``orders.schema`` the default."""

    def started(self, task: str = "report") -> ws.Workspace:
        """``task`` started in a worktree of its name, with an implementer's run on record."""
        root = self.worktree(task)
        self.begin(root, "orders.%s" % task)
        workspace = ws.Workspace(root, workflow="orders.%s-1" % task)
        workspace.record_event("implementer", "ok", {})
        return workspace

    def run_test_stage(self, *argv: str) -> str:
        """``test``, a cheap command that concludes; what it said on stderr."""
        code, out, err = run_cli("test", *argv)
        self.assertEqual(code, 0, out + err)
        return err

    def shown(self, task: str) -> Dict[str, Any]:
        found = self.ok("project", "show")
        return next(each for each in found["tasks"] if each["id"] == "orders.%s" % task)


@unittest.skipUnless(has_git(), "needs git")
class TestBudget(CostCase):
    def test_budget_warnings(self):
        self.confirmed(APART)
        workspace = self.started()
        for usd, said in (
            (4.0, ""),
            (2.0, "orders.report cost $6.0000, over its budget of $5.0000"),
            (0.5, ""),
            (5.0, "orders.report cost $11.5000, more than twice its budget of $5.0000: consider splitting"),
            (1.0, ""),
        ):
            with self.subTest(usd=usd):
                spend(workspace, usd)
                err = self.run_test_stage()
                if said:
                    self.assertIn(said, err)
                else:
                    self.assertNotIn("its budget", err)
        self.assertEqual(self.record()["tasks"]["report"]["warned"], {"over": True, "double": True})
        (warning,) = self.ok("project", "show")["warnings"]
        self.assertIn("orders.report cost $12.5000, more than twice", warning)

    def test_a_run_nobody_priced_makes_a_floor(self):
        self.confirmed(APART)
        workspace = self.started()
        self.assertIsNone(self.shown("report")["cost"], "nothing measured is no figure")
        self.assertIsNone(self.ok("project", "show")["cost"])
        spend(workspace, 6.0)
        spend(workspace, None)
        self.assertIn("orders.report cost at least $6.0000, over its budget", self.run_test_stage())
        cost = self.shown("report")["cost"]
        self.assertEqual((cost["total_usd"], cost["total_floor"]), (6.0, True))
        self.assertIsNone(cost["through_merge_usd"])
        out = run_cli("project", "show")[1]
        self.assertIn("cost: at least $6.0000 in all (budget $5.0000)", out)
        # A task that ran and has no figure makes the Project's sum a floor too.
        self.started("schema")
        total = self.ok("project", "show")["cost"]
        self.assertEqual((total["floor"], total["unmeasured"]), (True, ["orders.schema"]))

    def test_detached_run_crosses_budget(self):
        """The worker refreshes the Project itself: nothing runs after it, and its worktree goes."""
        self.confirmed(APART)
        workspace = self.started()
        spend(workspace, 7.0)
        self.assertFalse(self.record()["tasks"]["report"]["warned"]["over"])
        code, out, err = run_cli("test", "--detach")
        self.assertEqual(code, 0, out + err)

        def refreshed() -> bool:
            task = self.record()["tasks"]["report"]
            return task["warned"]["over"] and not home_state.live_markers(self.store)

        wait_until(self, refreshed, "the worker's refresh")
        os.chdir(self.project)
        wait_until(self, lambda: self.removed(workspace.root), "the worktree to go")
        found = self.ok("project", "show")
        self.assertIn("orders.report cost $7.0000, over its budget", "\n".join(found["warnings"]))
        self.assertEqual(found["cost"]["total_usd"], 7.0)
        self.assertFalse(self.shown("report")["worktree_exists"])

    def removed(self, root: str) -> bool:
        """Whether the worktree is deleted; Windows refuses while the worker still ends."""
        try:
            remove_tree(root)
        except OSError:
            return False
        return not os.path.exists(root)


@unittest.skipUnless(has_git(), "needs git")
class TestFigures(CostCase):
    def test_show_after_worktree_deleted(self):
        self.confirmed(APART)
        workspace = self.started("schema")
        spend(workspace, 3.0)
        self.accepted(workspace.root, {"new.txt": "new\n"})
        before = self.shown("schema")
        self.assertEqual((before["state"], before["worktree_exists"]), ("accepted", True))
        os.chdir(self.project)
        self.git("worktree", "remove", "--force", workspace.root)
        after = self.shown("schema")
        self.assertEqual(after, dict(before, worktree_exists=False))
        self.assertEqual(after["cost"]["total_usd"], 3.0)
        self.assertIn("(gone)", run_cli("project", "show")[1])

    def test_the_judge_and_the_approver_are_part_of_the_cost(self):
        self.confirmed(APART)
        workspace = self.started()
        spend(workspace, 3.0)
        state = workspace.read_state()
        for stage, usd in ((pipeline.JUDGE_EVENT, 2.0), (pipeline.APPROVER_EVENT, 1.0)):
            state["events"].append(dict(state["events"][-1], stage=stage, usage={"cost_usd": usd}))
        workspace.write_state(state)
        self.assertEqual(self.shown("report")["cost"]["total_usd"], 6.0)

    def test_a_task_taken_out_of_the_definition_still_counts(self):
        self.confirmed(APART)
        workspace = self.started()
        spend(workspace, 3.0)
        self.rejected(workspace.root)
        os.chdir(self.project)
        self.save(without_report())
        found = self.ok("project", "show")
        self.assertEqual([task["id"] for task in found["tasks"]], ["orders.schema"])
        self.assertEqual((found["cost"]["total_usd"], found["cost"]["removed"]), (3.0, ["orders.report"]))
        self.assertIn("orders.report, no longer in the definition", run_cli("project", "show")[1])

    def test_follow_up_fix_linked(self):
        """After the merge a follow-up raises the total and the warning, not the figure through merge."""
        self.confirmed(changed("    issue: 463\n", "    issue: 463\n    budget_usd: 6\n", APART))
        workspace = self.started("schema")
        spend(workspace, 5.0)
        self.accepted(workspace.root, {"new.txt": "new\n"})
        self.merge("schema")
        cost = self.shown("schema")["cost"]
        self.assertEqual((cost["through_merge_usd"], cost["total_usd"]), (5.0, 5.0))
        argv = ["--request", self.request_file]
        workflow = self.begin(workspace.root, "orders.schema", *argv)["workflow"]
        self.assertEqual((workflow, self.registered()), ("orders.schema-2", {}))
        follow_up = ws.Workspace(workspace.root, workflow=workflow)
        follow_up.record_event("implementer", "ok", {})
        spend(follow_up, 3.0, hours=1)
        self.assertIn(
            "orders.schema cost $8.0000, over its budget", self.run_test_stage("--workflow", workflow)
        )
        self.assertEqual(self.registered(), {}, "the refresh registers nothing")
        runs = self.runs("schema")
        self.assertEqual([run["kind"] for run in runs], ["initial", "post-acceptance"])
        self.assertEqual(sum(e["usage"]["cost_usd"] or 0 for e in runs[1]["snapshot"]["events"]), 3.0)
        task = self.shown("schema")
        self.assertEqual(task["state"], "merged")
        self.assertEqual((task["cost"]["through_merge_usd"], task["cost"]["total_usd"]), (5.0, 8.0))
        out = run_cli("project", "show")[1]
        self.assertIn("$5.0000 through merge (target %s)" % ws.fmt_usd(metrics.TARGET_USD), out)

    def test_what_cannot_be_read_or_attributed_makes_a_floor(self):
        self.confirmed(APART)
        workspace = self.started("schema")
        spend(workspace, 3.0)
        self.accepted(workspace.root, {"new.txt": "new\n"})

        def floors() -> Any:
            cost = self.shown("schema")["cost"]
            self.assertEqual(cost["total_usd"], 3.0)
            return cost["total_floor"], cost["through_merge_floor"]

        def unread(project: project_store.Project) -> None:
            """A second run, whose worktree went before anything was kept of it."""
            runs = project.record["tasks"]["schema"]["runs"]
            gone = os.path.join(self.tmp, "gone")
            run = dict(runs[0], workflow="orders.schema-2", root=gone, snapshot=None)
            runs.append(dict(run, container=os.path.join(gone, ".ai")))

        def read(project: project_store.Project) -> None:
            project.record["tasks"]["schema"]["runs"].pop()

        def ledger(usd: float) -> None:
            state = workspace.read_state()
            state["ledger"] = {"tokens": {"by_stage": {"implement": {"runs": 1, "cost_usd": usd}}}}
            workspace.write_state(state)

        ledger(3.0)
        self.assertEqual(floors(), (False, None))
        for merged in (False, True):
            if merged:
                self.merge("schema")
                self.assertEqual(floors(), (False, False))
            with self.subTest(merged=merged):
                self.update(unread)
                self.assertEqual(floors(), (True, merged or None))
                self.update(read)
                ledger(4.0)
                self.assertEqual(floors(), (True, merged or None))
                ledger(3.0)

    def test_a_worktree_of_another_repository_is_not_read(self):
        self.confirmed(APART)
        self.started()
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        subprocess.run(["git", "init", "-q"], cwd=other, check=True, capture_output=True)
        spend(ws.Workspace(other, workflow="orders.report-1"), 99.0)

        def lead_there(project: project_store.Project) -> None:
            run = project.record["tasks"]["report"]["runs"][0]
            run.update(root=other, container=os.path.join(other, ".ai"), snapshot={"events": [7, {}], "x": 1})

        self.update(lead_there)
        task = self.shown("report")
        self.assertIsNone(task["cost"])
        self.assertFalse(task["worktree_exists"])


@unittest.skipUnless(has_git(), "needs git")
class TestRefresh(CostCase):
    def test_it_keeps_the_branch_and_the_snapshot(self):
        self.confirmed(APART)
        workspace = self.started()
        self.at(workspace.root, "checkout", "-q", "-b", "renamed")
        spend(workspace, 1.0)
        self.run_test_stage()
        (entry,) = home_state.worktrees(self.store)
        self.assertEqual(entry["branch"], "renamed")
        snapshot = self.runs("report")[0]["snapshot"]
        self.assertEqual(snapshot["link"]["task"], "orders.report")
        self.assertIn(1.0, [event["usage"]["cost_usd"] for event in snapshot["events"]])

    def test_a_failure_is_said_and_changes_no_exit(self):
        self.confirmed(APART)
        workspace = self.started()
        with project_store.locked(project_store.locate(self.project), "orders"):
            with mock.patch.object(project_cost, "_PAUSE", 0.0):
                self.assertIn("was not recorded in the Project", self.run_test_stage())
        with mock.patch.object(project_cost, "refresh", side_effect=ValueError("boom")):
            self.assertIn("boom", self.run_test_stage())
        self.assertTrue(ws.read_json(workspace.next_path)["allowed"])

    def test_nothing_is_asked_for_a_workflow_of_no_project(self):
        self.save()
        self.ok("start", "--request", self.request_file, "--task", "463")
        workspace = ws.Workspace(self.project, workflow=self.here(self.project))
        workspace.record_event("implementer", "ok", {})
        with mock.patch.object(project_cost, "refresh") as refresh:
            self.run_test_stage()
        refresh.assert_not_called()

    def test_a_link_edited_to_what_is_no_tasks_name_is_of_no_project(self):
        self.save()
        workspace = ws.Workspace(self.project, workflow="orders.a.b-1")
        workspace.ensure()
        workflow_mod.write_task(workspace.dir, "orders.a.b", workflow_mod.TASK_INITIAL, None)
        before = self.record()
        self.assertIsNone(project_store.own_task(workspace, self.store))
        project_cost.refresh(workspace)
        self.assertEqual(self.record(), before)

    def test_nothing_is_written_while_a_scope_stop_is_recorded(self):
        self.confirmed(APART)
        workspace = self.started()
        home_state.record_stop(self.store, "ref", workspace.workflow, ["refs/heads/main"])
        before = self.record()
        with mock.patch.object(ws, "git") as git:
            project_cost.refresh(workspace)
        git.assert_not_called()
        self.assertEqual(self.record(), before)

    def test_stop_clear_catches_up(self):
        """Whether the stop is in the home, or in ``state.json`` alone."""
        self.confirmed(APART)
        workspace = self.started()
        for where, spent, crossed in (("home", 6.0, "over"), ("state", 12.0, "double")):
            with self.subTest(stop=where):
                spend(workspace, 6.0)
                if where == "home":
                    home_state.record_stop(self.store, "ref", workspace.workflow, ["refs/heads/main"])
                else:
                    state = workspace.read_state()
                    state["scope_stop"] = {"kind": "ref", "detail": ["refs/heads/main"], "at": ws.utcnow()}
                    workspace.write_state(state)
                before = self.record()
                project_cost.refresh(workspace)
                self.assertEqual(self.record(), before)
                code, out, err = run_cli("stop", "clear", "--note", NOTE)
                self.assertEqual(code, 0, out + err)
                self.assertIn("orders.report cost $%.4f" % spent, err)
                task = self.record()["tasks"]["report"]
                kept = [event["usage"]["cost_usd"] or 0 for event in task["runs"][0]["snapshot"]["events"]]
                self.assertEqual(sum(kept), spent)
                self.assertTrue(task["warned"][crossed])


class TestBesideAGuardedRun(BuildCase):
    def test_project_writes_during_detached_main_run_pass(self):
        """What other worktrees write to the Project during a run in the main checkout is not the role's."""
        path = os.path.join(self.tmp, "project.md")
        ws.write_text(path, DEFINITION)
        root = os.path.join(self.tmp, "one")
        own = os.environ.pop(workflow_mod.WORKFLOW_ENV)
        for argv in (["project", "save", "--file", path], ["task", "confirm", "--note", NOTE]):
            self.assertEqual(run_cli(*argv)[0], 0)
        self.git("worktree", "add", "-q", "-b", "one", root)
        os.chdir(root)
        code, out, err = run_cli("start", "--task", "orders.schema")
        self.assertEqual(code, 0, out + err)
        os.chdir(self.project)
        os.environ[workflow_mod.WORKFLOW_ENV] = own
        workspace = ws.Workspace(root, workflow="orders.schema-1")
        spend(workspace, 2.0)
        record = os.path.join(self.project, ".ai", "projects", "orders", "project.json")
        before = ws.read_json(record)["seq"]
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})

        def run() -> RunResult:
            project_cost.refresh(workspace)
            code, out, err = run_cli("task", "update", "orders.schema", "--left", "later")
            self.assertEqual(code, 0, out + err)
            provider = get_provider("mock")
            return provider.run("do the work", MODE_IMPLEMENT, self.project, None, role="implementer")

        found, _spy = self.writing_run(run=run)
        self.assertIsNone(found.stop)
        self.assertEqual(sorted(found.changed), ["src/app.py"])
        after = ws.read_json(record)
        self.assertEqual(after["seq"], before + 2)
        self.assertEqual(after["tasks"]["schema"]["left"][0]["text"], "later")


if __name__ == "__main__":
    unittest.main()
