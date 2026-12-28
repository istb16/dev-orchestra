"""``report metrics``: tasks, ``merged``, the cost window, interventions and the scorecard (T3 PR 2).

P12a-P12j build a real git repository in a temporary directory and the
workflows' records by hand, with the dates of commits and of the reflog set
through ``GIT_COMMITTER_DATE``, so ``merged_at`` and the cost window are
exact. P13 runs the command; N12 refuses a task id that could name a path.
``TestPerspectiveStats`` holds the 1.x ``TestTheScorecardThroughTheCli``
tests (rule ``m`` in ``removed_from_main.txt``), over 2.0's records: the
reviewer ids ``<provider>-<perspective>`` are scored by perspective.
"""

from __future__ import annotations

import contextlib
import json
import os
import types
import unittest
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional
from unittest import mock

from helpers import TEST_WORKFLOW, CliCase, IsolatedCase, has_git, run_cli

from orchestra import acceptance as acceptance_mod
from orchestra import cast as cast_mod
from orchestra import config_common, home_state, metrics, review_consolidation, run_log
from orchestra import scorecard as scorecard_mod
from orchestra import tasks as tasks_mod
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws


def stamp(hour: int, minute: int = 0) -> str:
    """A run-log stamp on the fixtures' day."""
    return "2026-09-01T%02d:%02d:00Z" % (hour, minute)


def run_event(stage: str, at: Optional[str], cost: Optional[float], invoked: bool = True) -> Dict[str, Any]:
    """A single run's run-end event; ``cost`` None is a run with no price."""
    usage: Dict[str, Any] = {} if cost is None else {"cost_usd": cost}
    return {"stage": stage, "status": "ok", "at": at, "invoked": invoked, "usage": usage}


def review_event(at: str, *costs: float, stage: str = "review") -> Dict[str, Any]:
    reviewers = [
        {"id": "mock-correctness", "status": "ok", "invoked": True, "usage": {"cost_usd": cost}}
        for cost in costs
    ]
    return {"stage": stage, "status": "ok", "at": at, "round_id": "r-" + at, "reviewers": reviewers}


@unittest.skipUnless(has_git(), "git is required")
class MetricsCase(IsolatedCase):
    """A repository on ``main`` with one commit, and helpers to add workflows of a task."""

    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.write("app.py", "one\n")
        self.write("lib.py", "one\n")
        ws.Workspace(self.project).ensure()  # .ai/ ignores itself
        self.commit_at(stamp(0), "init")
        self.base = self.head()
        self.linked = 0

    @contextlib.contextmanager
    def dated(self, at: str) -> Iterator[None]:
        """Commits and reflog entries made inside are dated ``at``."""
        when = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        value = "@%d +0000" % int(when.timestamp())
        saved = {key: os.environ.get(key) for key in ("GIT_COMMITTER_DATE", "GIT_AUTHOR_DATE")}
        os.environ["GIT_COMMITTER_DATE"] = value
        os.environ["GIT_AUTHOR_DATE"] = value
        try:
            yield
        finally:
            for key, old in saved.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

    def commit_at(self, at: str, message: str = "wip") -> str:
        with self.dated(at):
            self.commit_all(message)
        return self.head()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").stdout.strip()

    def workflow(
        self,
        name: str,
        task: Optional[str] = "1",
        kind: str = workflow_mod.TASK_INITIAL,
        events: Optional[List[Dict[str, Any]]] = None,
        ledger: Optional[Dict[str, Any]] = None,
    ) -> ws.Workspace:
        workspace = ws.Workspace(self.project, workflow=name).ensure()
        state: Dict[str, Any] = {"events": list(events or [])}
        if ledger is not None:
            state["ledger"] = ledger
        workspace.write_state(state)
        if task is not None:
            link = workflow_mod.write_task(workspace.dir, task, kind, self.base)
            self.linked += 1
            link["linked_at"] = stamp(0, self.linked)
            ws.write_json(workflow_mod.task_path(workspace.dir), link)
        return workspace

    def add_events(self, workspace: ws.Workspace, *events: Dict[str, Any]) -> None:
        state = workspace.read_state()
        state.setdefault("events", []).extend(events)
        workspace.write_state(state)

    def accept(self, workspace: ws.Workspace, tree: Any = "", at: str = "") -> Any:
        """Record the working tree (or ``tree``) as accepted; the tree recorded."""
        if tree == "":
            tree = acceptance_mod.working_tree(self.project)
        state = workspace.read_state()
        state[acceptance_mod.STAGE] = {"tree": tree, "accepted_at": at or ws.utcnow()}
        workspace.write_state(state)
        return tree

    def ctx(self) -> Any:
        store = home_state.open_store(self.project)
        workspace = ws.Workspace(self.project)
        return types.SimpleNamespace(root=self.project, workspace=workspace, store=store, as_json=False)

    def report(self, main: Optional[str] = None, task: Optional[str] = None) -> Dict[str, Any]:
        return metrics.build(self.ctx(), task, main)

    def task(self, name: str = "1", main: Optional[str] = None) -> Dict[str, Any]:
        found = [entry for entry in self.report(main)["tasks"] if entry["task"] == name]
        self.assertEqual(len(found), 1)
        return found[0]


class TestMerged(MetricsCase):
    """P12a-P12f, P12h, P12i: ``merged`` is found from the accepted content."""

    def test_p12a_a_no_ff_merge_dates_the_task_and_bounds_its_cost(self):
        a = self.workflow(
            "wf-a",
            events=[
                run_event("architect", stamp(1), 1.0),
                run_event("implementer", stamp(2), 2.0),
                review_event(stamp(3), 0.5, 0.5),
            ],
        )
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.accept(a, at=stamp(3, 30))
        carrier = self.commit_at(stamp(4), "the task")
        b = self.workflow(
            "wf-b", kind=workflow_mod.TASK_POST_ACCEPTANCE, events=[run_event("implementer", stamp(5), 1.0)]
        )
        self.git("checkout", "-q", "main")
        with self.dated(stamp(6)):
            self.git("merge", "--no-ff", "-q", "-m", "merge feature", "feature")
        self.add_events(b, run_event("review_fixer", stamp(7), 3.0))

        task = self.task()
        self.assertEqual(task["state"], metrics.MERGED)
        self.assertEqual(task["merged_sha"], carrier)
        self.assertEqual((task["merged_at"], task["merged_at_source"]), (stamp(6), metrics.SOURCE_MERGE))
        self.assertEqual(task["runs"], 5)
        self.assertAlmostEqual(task["cost_usd"], 5.0)
        self.assertEqual([run["at"] for run in task["after_merge"]], [stamp(7)])
        self.assertTrue(task["in_comparison"])
        kinds = {entry["workflow"]: entry["kind"] for entry in task["workflows"]}
        self.assertEqual(kinds, {"wf-a": "initial", "wf-b": "post-acceptance"})

    def test_p12b_a_direct_commit_to_main_is_dated_by_the_reflog(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.write("app.py", "two\n")
        self.accept(a)
        carrier = self.commit_at(stamp(4), "the task")
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, carrier))
        self.assertEqual((task["merged_at"], task["merged_at_source"]), (stamp(4), metrics.SOURCE_REFLOG))

    def test_p12c_an_unrelated_commit_to_the_same_path_is_not_the_task(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.write("app.py", "two\n")
        self.accept(a)
        self.write("app.py", "three\n")
        self.commit_at(stamp(4), "someone else")
        task = self.task()
        self.assertEqual(task["state"], metrics.ACCEPTED)
        self.assertIsNone(task["merged_sha"])
        self.assertFalse(task["in_comparison"])

    def test_p12d_nothing_committed_is_unmerged(self):
        a = self.workflow("wf-a")
        self.write("app.py", "two\n")
        self.accept(a)
        task = self.task()
        self.assertEqual((task["state"], task["merged_at"]), (metrics.ACCEPTED, None))

    def test_p12e_a_fast_forward_counts_a_run_made_before_it(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.accept(a)
        carrier = self.commit_at(stamp(4), "the task")
        self.add_events(a, run_event("implementer", stamp(5), 2.0))
        self.git("checkout", "-q", "main")
        with self.dated(stamp(6)):
            self.git("merge", "--ff-only", "-q", "feature")
        task = self.task()
        self.assertEqual(task["merged_sha"], carrier)
        self.assertEqual((task["merged_at"], task["merged_at_source"]), (stamp(6), metrics.SOURCE_REFLOG))
        self.assertEqual(task["runs"], 2)
        self.assertAlmostEqual(task["cost_usd"], 3.0)
        self.assertEqual(task["after_merge"], [])

    def test_p12f_a_fast_forward_with_no_reflog_is_a_lower_bound(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.accept(a)
        self.commit_at(stamp(4), "the task")
        self.git("checkout", "-q", "main")
        with self.dated(stamp(6)):
            self.git("merge", "--ff-only", "-q", "feature")
        os.remove(os.path.join(self.project, ".git", "logs", "refs", "heads", "main"))
        task = self.task()
        self.assertEqual(task["state"], metrics.MERGED)
        self.assertEqual(task["merged_at"], stamp(4))
        self.assertEqual(task["merged_at_source"], metrics.SOURCE_COMMIT_DATE)

    def test_p12h_a_commit_that_leaves_out_an_accepted_path_is_unmerged(self):
        a = self.workflow("wf-a")
        self.write("app.py", "two\n")
        self.write("lib.py", "two\n")
        self.accept(a)
        self.git("add", "app.py")
        with self.dated(stamp(4)):
            self.git("commit", "-qm", "half of it")
        self.assertEqual(self.task()["state"], metrics.ACCEPTED)

    def test_p12i_no_tree_or_an_unreadable_one_is_said(self):
        for tree in (None, "f" * 40):
            with self.subTest(tree=tree):
                a = self.workflow("wf-a")
                self.accept(a, tree=tree)
                report = self.report()
                task = report["tasks"][0]
                self.assertEqual(task["state"], metrics.ACCEPTED)
                self.assertIn(metrics.NO_TREE, "\n".join(metrics.render(report)))
                self.assertNotIn("_reason", metrics.public(report)["tasks"][0])

    def test_the_finding_is_cached_and_sticky(self):
        a = self.workflow("wf-a")
        self.write("app.py", "two\n")
        tree = self.accept(a)
        carrier = self.commit_at(stamp(4), "the task")
        self.task()
        store = home_state.open_store(self.project)
        cached = ws.read_json(store.task_path("1"), None)
        self.assertEqual((cached["tree"], cached["merged_sha"], cached["main"]), (tree, carrier, "main"))
        # Main moves on and drops the commit: the finding stands (doctor says it no longer holds).
        self.git("reset", "-q", "--hard", self.base)
        self.assertEqual(self.task()["merged_sha"], carrier)


class TestTheWindowAndMain(MetricsCase):
    """P12g, P12j: what the cost counts, and which ref is main."""

    def test_p12g_pre_design_after_merge_and_the_merge_instant(self):
        a = self.workflow(
            "wf-a",
            events=[
                run_event("architect_questions", stamp(1), 0.4),
                run_event("architect", stamp(2), 1.0),
                run_event("implementer", stamp(4), 2.0),
                run_event("review_fixer", stamp(5), 3.0),
            ],
        )
        self.write("app.py", "two\n")
        self.accept(a)
        self.commit_at(stamp(4), "the task")
        task = self.task()
        self.assertEqual(task["merged_at"], stamp(4))
        self.assertAlmostEqual(task["pre_design_usd"], 0.4)
        self.assertAlmostEqual(task["cost_usd"], 3.0)
        self.assertEqual(task["runs"], 2)
        self.assertEqual([run["stage"] for run in task["after_merge"]], ["review_fixer"])

    def test_a_judge_run_before_the_plan_is_in_the_cost(self):
        """T6: the ``pre`` run opens the window, so it is the issue's cost and not the questions'."""
        self.workflow(
            "wf-a",
            events=[
                run_event("architect_questions", stamp(1), 0.4),
                dict(run_event("cast_judge", stamp(2), 0.1), point="pre"),
                run_event("architect", stamp(3), 1.0),
            ],
        )
        task = self.task()
        self.assertAlmostEqual(task["pre_design_usd"], 0.4)
        self.assertAlmostEqual(task["cost_usd"], 1.1)
        self.assertEqual(task["runs"], 2)

    def test_p12j_main_falls_back_in_order(self):
        root = self.project
        self.assertEqual(metrics.resolve_main(root, None), ("main", self.base))
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.assertEqual(metrics.resolve_main(root, None), ("origin/HEAD", self.base))
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.git("branch", "-m", "main", "master")
        self.assertEqual(metrics.resolve_main(root, None), ("master", self.base))
        self.git("branch", "-m", "master", "trunk")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual(metrics.resolve_main(root, None), (None, None))
        self.assertEqual(metrics.resolve_main(root, "trunk"), ("trunk", self.base))
        for bad in ("-x", "nope", ""):
            with self.subTest(ref=bad), self.assertRaises(metrics.MetricsError):
                metrics.resolve_main(root, bad)

    def test_p12j_an_accepted_unmerged_task_is_out_of_the_comparison(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.write("app.py", "two\n")
        self.accept(a)
        report = self.report()
        self.assertFalse(report["tasks"][0]["in_comparison"])
        self.assertEqual(report["cost_per_issue"]["merged_tasks"], 0)
        self.assertIn("excluded from the cost comparison", "\n".join(metrics.render(report)))

    def test_p12j_an_unpriced_run_is_a_floor_and_the_ledger_gap_is_unattributed(self):
        ledger = {"tokens": {"by_stage": {"architect": {"runs": 2, "cost_usd": 10.0}}}}
        self.workflow(
            "wf-a",
            events=[run_event("architect", stamp(1), 3.0), run_event("implementer", stamp(2), None)],
            ledger=ledger,
        )
        task = self.task()
        self.assertEqual((task["runs"], task["priced_runs"], task["cost_label"]), (2, 1, "floor"))
        self.assertAlmostEqual(task["unattributed"], 7.0)
        self.assertEqual(task["state"], metrics.RUNNING)

    def test_a_run_no_cli_was_invoked_for_is_no_run(self):
        events = [
            run_event("architect", stamp(1), 1.0),
            run_event("implementer", stamp(2), 5.0, invoked=False),
        ]
        self.workflow("wf-a", events=events)
        self.assertEqual(self.task()["runs"], 1)


class TestTheTaskLink(MetricsCase):
    """N12: a ``task.json`` edited to a task that could name a path is refused."""

    def test_n12_a_task_edited_to_a_path_is_refused(self):
        for edited in ("a:b", "../x", "A", ""):
            with self.subTest(task=edited):
                workspace = self.workflow("wf-a")
                link = ws.read_json(workflow_mod.task_path(workspace.dir), {})
                ws.write_json(workflow_mod.task_path(workspace.dir), dict(link, task=edited))
                task, _link, problem = workflow_mod.read_task(workspace.dir, "wf-a")
                self.assertEqual(task, "workflow:wf-a")
                self.assertIn("invalid task", problem)
                names = [entry["task"] for entry in self.report()["tasks"]]
                self.assertEqual(names, ["workflow:wf-a"])

    def test_n12_the_cache_file_name_is_hashed(self):
        store = home_state.open_store(self.project)
        for task in ("../x", "a:b", "workflow:wf-a", "463"):
            with self.subTest(task=task):
                path = store.task_path(task)
                expected = os.path.realpath(os.path.join(store.base, "tasks"))
                self.assertEqual(os.path.realpath(os.path.dirname(path)), expected)
                name = os.path.basename(path)
                self.assertRegex(name, r"^[0-9a-f]{16}\.json$")

    def test_n12_parse_task(self):
        self.assertEqual(workflow_mod.parse_task("#463"), "463")
        self.assertEqual(workflow_mod.parse_task(" 463 "), "463")
        for bad in ("a:b", "../x", "#", "", "-1", "A"):
            with self.subTest(task=bad), self.assertRaises(workflow_mod.WorkflowError):
                workflow_mod.parse_task(bad)

    def test_a_workflow_without_a_link_is_its_own_task(self):
        self.workflow("wf-a", task=None)
        self.assertEqual([entry["task"] for entry in self.report()["tasks"]], ["workflow:wf-a"])

    def test_an_unknown_task_is_refused(self):
        self.workflow("wf-a")
        with self.assertRaises(metrics.MetricsError):
            self.report(task="99")
        self.assertEqual([entry["task"] for entry in self.report(task="#1")["tasks"]], ["1"])


class TestTheFigures(MetricsCase):
    """The Epic's two target figures with real numbers: cost per issue, interventions per accepted task."""

    def merge_task(self, task: str, events: List[Dict[str, Any]], path: str, at: str) -> ws.Workspace:
        """A workflow of ``task`` whose accepted change (``path`` edited) is committed to main at ``at``."""
        workspace = self.workflow("wf-" + task, task=task, events=events)
        self.write(path, "two %s\n" % task)
        self.accept(workspace)
        self.commit_at(at, "task " + task)
        return workspace

    def test_the_mean_counts_merged_tasks_only_and_a_floor_is_said(self):
        self.merge_task(
            "1",
            [run_event("architect", stamp(1), 2.0), run_event("implementer", stamp(2), 4.0)],
            "app.py",
            stamp(3),
        )
        self.merge_task(
            "2",
            [run_event("architect", stamp(4), 3.0), run_event("implementer", stamp(5), None)],
            "lib.py",
            stamp(6),
        )
        # Accepted, not on main, and dear: it is not in the mean.
        unmerged = self.workflow("wf-3", task="3", events=[run_event("architect", stamp(7), 100.0)])
        self.write("c.py", "x\n")
        self.accept(unmerged)
        report = self.report()
        cost = report["cost_per_issue"]
        self.assertEqual(cost["merged_tasks"], 2)
        self.assertAlmostEqual(cost["mean_usd"], 4.5)
        self.assertEqual((cost["within_target"], cost["floor"], cost["target_usd"]), (True, True, 6.45))
        labels = {task["task"]: task["cost_label"] for task in report["tasks"]}
        self.assertEqual(labels, {"1": "complete", "2": "floor", "3": "complete"})
        text = "\n".join(metrics.render(report))
        self.assertIn("Cost per issue through merge: 2 merged tasks, mean $4.50, a floor", text)

    def within_target(self, cost: float) -> Any:
        self.merge_task("1", [run_event("architect", stamp(1), cost)], "app.py", stamp(2))
        found = self.report()["cost_per_issue"]
        self.assertAlmostEqual(found["mean_usd"], cost)
        return found["within_target"]

    def test_the_target_itself_is_within(self):
        self.assertIs(self.within_target(6.45), True)

    def test_a_mean_above_the_target_is_not_within(self):
        self.assertIs(self.within_target(6.46), False)

    def test_interventions_per_accepted_task_and_by_kind(self):
        self.merge_task("1", [run_event("architect", stamp(1), 1.0)], "app.py", stamp(2))
        self.workflow("wf-b", task="1", kind=workflow_mod.TASK_POST_ACCEPTANCE)
        unmerged = self.workflow("wf-c", task="2")
        self.write("lib.py", "two\n")
        self.accept(unmerged)
        self.workflow("wf-d", task="3")  # running: not accepted, so not in the divisor
        seen = {
            "wf-1": {"interventions": {"by_kind": {"hand-git": 2}}, "verified": True},
            "wf-b": {"interventions": {"by_kind": {"hand-git": 1, "other": 1}}, "verified": True},
            "wf-c": {"interventions": {"by_kind": {"hand-edit-code": 3}}, "verified": True},
            "wf-d": {"interventions": {"by_kind": {"other": 4}}, "verified": True},
        }
        with mock.patch.object(metrics, "records_of", return_value=seen):
            report = self.report()
        by_task = {task["task"]: task for task in report["tasks"]}
        self.assertEqual(by_task["1"]["interventions"], {"total": 4, "by_kind": {"hand-git": 3, "other": 1}})
        self.assertEqual(by_task["2"]["interventions"]["total"], 3)
        self.assertEqual(by_task["3"]["state"], metrics.RUNNING)
        per = report["interventions"]
        self.assertEqual((per["accepted_tasks"], per["total"], per["per_task"]), (2, 7, 3.5))
        self.assertEqual(per["by_kind"], {"hand-git": 1.5, "other": 0.5, "hand-edit-code": 1.5})
        text = "\n".join(metrics.render(report))
        self.assertIn("Manual interventions per accepted task: 3.50 (7 over 2)", text)

    def not_verified(self, seen: Dict[str, Any]) -> None:
        self.workflow("wf-a")
        with mock.patch.object(metrics, "records_of", return_value={"wf-a": seen}):
            report = self.report()
        self.assertIs(report["tasks"][0]["interventions_verified"], False)
        self.assertIn("(records not verified)", "\n".join(metrics.render(report)))

    def test_a_reanchored_chain_is_not_verified(self):
        self.not_verified({"verified": True, "reanchored": True})

    def test_a_broken_chain_is_not_verified(self):
        self.not_verified({"verified": False, "broken": {"reason": "x"}})


class TestTheEdges(MetricsCase):
    """The cache, the window and the search at their edges."""

    def commit_task(self, events: Optional[List[Dict[str, Any]]] = None, at: str = "") -> str:
        workspace = self.workflow("wf-a", events=events)
        self.write("app.py", "two\n")
        self.accept(workspace, at=at)
        return self.commit_at(stamp(4), "the task")

    def test_a_cached_finding_for_another_tree_is_not_trusted(self):
        workspace = self.workflow("wf-a")
        self.write("app.py", "two\n")
        self.accept(workspace)
        store = home_state.open_store(self.project)
        found = {"merged": True, "sha": self.base, "at": stamp(1), "tree": "f" * 40}
        found["source"] = metrics.SOURCE_REFLOG
        metrics.write_cache(store, "1", found, "main")
        self.assertEqual(self.task()["state"], metrics.ACCEPTED)

    def test_a_cached_finding_is_for_the_ref_it_was_found_on(self):
        workspace = self.workflow("wf-a")
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.accept(workspace)
        self.commit_at(stamp(4), "the task")
        self.git("checkout", "-q", "main")
        self.assertEqual(self.task(main="feature")["state"], metrics.MERGED)
        # main does not hold it: the finding about feature must not say it does.
        self.assertEqual(self.task()["state"], metrics.ACCEPTED)

    def test_a_cache_edited_to_a_source_this_module_never_writes_is_searched_again(self):
        self.commit_task()
        self.assertEqual(self.task()["state"], metrics.MERGED)
        store = home_state.open_store(self.project)
        path = store.task_path("1")
        cached = ws.read_json(path, {})
        ws.write_json(path, dict(cached, merged_at_source="\x1b[2Jfake"))
        self.assertIn(self.task()["merged_at_source"], metrics.SOURCES)

    def test_a_task_with_no_design_run_is_not_complete_at_zero(self):
        self.commit_task(events=[run_event("implementer", stamp(2), 2.0)])
        report = self.report()
        task = report["tasks"][0]
        self.assertEqual(task["state"], metrics.MERGED)
        shown = (task["cost_label"], task["runs"], task["in_comparison"])
        self.assertEqual(shown, ("no-design-run", 0, False))
        self.assertAlmostEqual(task["pre_design_usd"], 2.0)
        self.assertEqual(report["cost_per_issue"]["merged_tasks"], 0)
        text = "\n".join(metrics.render(report))
        self.assertIn("no design run recorded", text)
        self.assertIn("excluded from the cost comparison", text)

    def test_an_earlier_accepted_workflow_is_used_when_the_latest_has_no_carrier(self):
        first = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.write("app.py", "two\n")
        self.accept(first, at=stamp(2))
        carrier = self.commit_at(stamp(4), "the task")
        later = self.workflow("wf-b", kind=workflow_mod.TASK_POST_ACCEPTANCE)
        self.write("lib.py", "two\n")
        self.accept(later, at=stamp(5))
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, carrier))

    def test_a_later_acceptance_is_searched_past_the_cached_finding_of_an_earlier_one(self):
        first = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.write("app.py", "two\n")
        self.accept(first, at=stamp(2))
        carrier = self.commit_at(stamp(4), "the task")
        self.assertEqual(self.task()["merged_sha"], carrier)  # cached for the first tree
        later = self.workflow("wf-b", kind=workflow_mod.TASK_POST_ACCEPTANCE)
        self.write("lib.py", "two\n")
        tree = self.accept(later, at=stamp(5))
        # Not on main yet: the earlier change still counts.
        self.assertEqual(self.task()["merged_sha"], carrier)
        follow_up = self.commit_at(stamp(6), "the follow-up")
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, follow_up))
        cached = ws.read_json(home_state.open_store(self.project).task_path("1"), None)
        self.assertEqual((cached["tree"], cached["merged_sha"]), (tree, follow_up))

    def test_workflow_narrows_the_report_and_an_unknown_one_is_refused(self):
        self.workflow("wf-a", task="1")
        self.workflow("wf-b", task="2")
        shown = metrics.build(self.ctx(), None, None, "wf-b")
        self.assertEqual([task["task"] for task in shown["tasks"]], ["2"])
        with self.assertRaises(metrics.MetricsError):
            metrics.build(self.ctx(), None, None, "nope")

    def test_the_search_reaches_a_carrier_buried_under_later_commits(self):
        carrier = self.commit_task()
        for number in range(52):  # more than the 50 the search once stopped at
            self.write("app.py", "later %d\n" % number)
            self.commit_at(stamp(5), "someone else %d" % number)
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, carrier))

    def test_a_search_cut_at_the_cap_says_so_and_is_not_unmerged(self):
        self.commit_task()
        for number in range(4):
            self.write("app.py", "later %d\n" % number)
            self.commit_at(stamp(5), "someone else %d" % number)
        with mock.patch.object(metrics, "CARRIER_LIMIT", 2):
            report = self.report()
        task = report["tasks"][0]
        self.assertEqual((task["state"], task["in_comparison"]), (metrics.ACCEPTED, False))
        text = "\n".join(metrics.render(report))
        self.assertIn("not found within 2 commits", text)
        self.assertNotIn("unmerged (accepted)", text)

    def test_a_finding_that_could_not_be_cached_is_said(self):
        self.commit_task()
        ctx = self.ctx()
        ctx.store = None
        report = metrics.build(ctx)
        self.assertEqual(report["tasks"][0]["state"], metrics.MERGED)
        self.assertIn("Not cached", "\n".join(metrics.render(report)))
        self.assertNotIn("_uncached", metrics.public(report)["tasks"][0])

    def test_the_real_bugs_reason_names_the_container_that_was_read(self):
        found = metrics.real_bugs(os.path.join(self.project, "work"), self.project)
        self.assertEqual(found["status"], "not-measured")
        self.assertIn("no work/releases/*/sweep.json", found["reason"])

    def test_control_characters_of_a_record_are_not_printed(self):
        self.workflow("wf-a")
        seen = {"wf-a": {"verified": True, "error": "bad \x1b[2J line"}}
        with mock.patch.object(metrics, "records_of", return_value=seen):
            report = self.report()
        text = "\n".join(metrics.render(report))
        self.assertNotIn("\x1b", text)
        self.assertIn("bad \\x1b[2J line", text)

    def test_a_carrier_whose_merge_dropped_part_of_the_change_is_not_merged(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.write("lib.py", "feature\n")
        self.accept(a)
        self.commit_at(stamp(3), "the task")
        self.git("checkout", "-q", "main")
        self.write("lib.py", "main\n")
        self.commit_at(stamp(4), "someone else")
        with self.dated(stamp(5)):
            # The conflict in lib.py is resolved for main: the merge keeps only half of the task.
            self.git("merge", "--no-ff", "-q", "-X", "ours", "-m", "merge feature", "feature")
        self.assertEqual(self.git("show", "HEAD:app.py").stdout.strip(), "two")
        self.assertEqual(self.git("show", "HEAD:lib.py").stdout.strip(), "main")
        self.assertEqual(self.task()["state"], metrics.ACCEPTED)

    def test_a_merge_after_main_moved_on_elsewhere_is_merged(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.accept(a)
        carrier = self.commit_at(stamp(3), "the task")
        self.git("checkout", "-q", "main")
        self.write("other.py", "another change\n")
        self.commit_at(stamp(4), "another task")
        with self.dated(stamp(5)):
            self.git("merge", "--no-ff", "-q", "-m", "merge feature", "feature")
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, carrier))
        self.assertEqual((task["merged_at"], task["merged_at_source"]), (stamp(5), metrics.SOURCE_MERGE))

    def test_a_squash_after_main_moved_on_elsewhere_is_merged(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.accept(a)
        self.commit_at(stamp(3), "the task")
        self.git("checkout", "-q", "main")
        self.write("other.py", "another change\n")
        self.commit_at(stamp(4), "another task")
        self.git("merge", "--squash", "-q", "feature")
        squashed = self.commit_at(stamp(5), "the task, squashed")
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, squashed))

    def test_a_squash_that_carries_half_of_the_change_is_not_merged(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.write("lib.py", "feature\n")
        self.accept(a)
        self.commit_at(stamp(3), "the task")
        self.git("checkout", "-q", "main")
        self.write("other.py", "another change\n")
        self.commit_at(stamp(4), "another task")
        self.write("app.py", "two\n")
        self.commit_at(stamp(5), "half of the task")
        self.assertEqual(self.task()["state"], metrics.ACCEPTED)

    def merge_with_main_ahead(self, *, other: str = "lib.py") -> Any:
        """A workflow that accepts ``app.py`` and ``lib.py`` on a branch, merged after main changed ``other``.

        ``-X ours`` settles a conflict for main: with ``other`` the file the
        task also changed, the merge keeps only half of the task.
        """
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.write("lib.py", "feature\n")
        self.accept(a)
        self.commit_at(stamp(3), "the task")
        self.git("checkout", "-q", "main")
        self.write(other, "main\n")
        self.commit_at(stamp(4), "someone else")
        with self.dated(stamp(5)):
            self.git("merge", "--no-ff", "-q", "-X", "ours", "-m", "merge feature", "feature")
        return a

    def test_a_merge_that_drops_an_accepted_configuration_change_is_not_merged(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.write(".dev-orchestra.yaml", "# feature\nversion: 2\n")
        self.accept(a)
        self.commit_at(stamp(3), "the task")
        self.git("checkout", "-q", "main")
        self.write(".dev-orchestra.yaml", "# main\nversion: 2\n")
        self.commit_at(stamp(4), "someone else")
        with self.dated(stamp(5)):
            self.git("merge", "--no-ff", "-q", "-X", "ours", "-m", "merge feature", "feature")
        self.assertEqual(self.git("show", "HEAD:app.py").stdout.strip(), "two")
        self.assertIn("# main", self.git("show", "HEAD:.dev-orchestra.yaml").stdout)
        self.assertEqual(self.task()["state"], metrics.ACCEPTED)

    def test_with_no_base_the_whole_tree_must_match_after_a_merge_that_diverges(self):
        a = self.merge_with_main_ahead()
        link = ws.read_json(workflow_mod.task_path(a.dir), {})
        ws.write_json(workflow_mod.task_path(a.dir), dict(link, base_sha="e" * 40))
        group = tasks_mod.by_task(tasks_mod.members(self.project, self.ctx().workspace.container))["1"]
        self.assertIsNone(metrics._base_of(self.project, group))
        self.assertEqual(self.task()["state"], metrics.ACCEPTED)

    def test_a_tree_diff_that_fails_is_not_a_kept_change(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        self.accept(a)
        self.commit_at(stamp(3), "the task")
        self.git("checkout", "-q", "main")
        self.write("other.py", "another change\n")
        self.commit_at(stamp(4), "another task")
        with self.dated(stamp(5)):
            self.git("merge", "--no-ff", "-q", "-m", "merge feature", "feature")
        self.assertEqual(self.task()["state"], metrics.MERGED)  # as it is without the failure
        real = metrics.review_tests.tree_diff_paths
        calls: List[int] = []

        def fails_the_second(root: str, a_tree: str, b_tree: str) -> Optional[List[str]]:
            calls.append(1)
            return real(root, a_tree, b_tree) if len(calls) == 1 else None

        store = home_state.open_store(self.project)
        os.remove(store.task_path("1"))
        with mock.patch.object(metrics.review_tests, "tree_diff_paths", fails_the_second):
            task = self.task()
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(task["state"], metrics.ACCEPTED)

    def test_a_commit_off_the_line_with_no_merge_is_not_integrated(self):
        self.git("checkout", "-q", "-b", "feature")
        self.write("app.py", "two\n")
        side = self.commit_at(stamp(3), "never merged")
        self.assertIsNone(metrics._integrating(self.project, side, set(), "main"))
        self.assertEqual(metrics._integrating(self.project, side, {side}, "main"), side)

    def test_a_first_parent_line_that_cannot_be_listed_verifies_nothing(self):
        self.merge_with_main_ahead(other="other.py")  # the merge keeps the whole change
        self.assertEqual(self.task()["state"], metrics.MERGED)
        os.remove(home_state.open_store(self.project).task_path("1"))
        with mock.patch.object(metrics, "_first_parent_line", return_value=None):
            task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.ACCEPTED, None))

    def test_a_search_cut_with_no_base_is_cut_at_the_smaller_cap(self):
        a = self.workflow("wf-a")
        link = ws.read_json(workflow_mod.task_path(a.dir), {})
        ws.write_json(workflow_mod.task_path(a.dir), dict(link, base_sha="e" * 40))
        self.write("app.py", "two\n")
        self.accept(a)
        self.commit_at(stamp(4), "the task")
        for number in range(3):
            self.write("app.py", "later %d\n" % number)
            self.commit_at(stamp(5), "someone else %d" % number)
        self.assertLess(metrics.CARRIER_LIMIT_NO_PATHS, metrics.CARRIER_LIMIT)
        with mock.patch.object(metrics, "CARRIER_LIMIT_NO_PATHS", 2):
            task = self.task()
        self.assertEqual((task["state"], task["search_capped"]), (metrics.ACCEPTED, True))

    def test_a_search_with_paths_uses_the_larger_cap(self):
        carrier = self.commit_task()
        for number in range(3):
            self.write("app.py", "later %d\n" % number)
            self.commit_at(stamp(5), "someone else %d" % number)
        with mock.patch.object(metrics, "CARRIER_LIMIT_NO_PATHS", 1):
            task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, carrier))

    def commit_later(self, count: int) -> None:
        for number in range(count):
            self.write("app.py", "later %d\n" % number)
            self.commit_at(stamp(5), "someone else %d" % number)

    def test_exactly_the_cap_with_the_carrier_oldest_is_merged_and_not_capped(self):
        carrier = self.commit_task()
        self.commit_later(2)
        with mock.patch.object(metrics, "CARRIER_LIMIT", 3):
            task = self.task()
        shown = (task["state"], task["merged_sha"], task["search_capped"])
        self.assertEqual(shown, (metrics.MERGED, carrier, False))

    def test_exactly_the_cap_with_no_carrier_is_unmerged_not_capped(self):
        a = self.workflow("wf-a")
        self.write("app.py", "two\n")
        self.accept(a)
        self.commit_later(3)  # the accepted tree is never committed
        with mock.patch.object(metrics, "CARRIER_LIMIT", 3):
            report = self.report()
        task = report["tasks"][0]
        self.assertEqual((task["state"], task["search_capped"]), (metrics.ACCEPTED, False))
        text = "\n".join(metrics.render(report))
        self.assertIn("unmerged (accepted)", text)
        self.assertNotIn("not found within", text)
        self.commit_later(1)
        with mock.patch.object(metrics, "CARRIER_LIMIT", 3):
            self.assertTrue(self.task()["search_capped"])

    def test_a_capped_search_is_a_json_key_and_not_read_from_the_prose(self):
        self.commit_task()
        self.commit_later(4)
        with (
            mock.patch.object(metrics, "CARRIER_LIMIT", 2),
            mock.patch.object(metrics, "NOT_FOUND_WITHIN", "gave up after %d"),
        ):
            report = self.report()
        self.assertIs(metrics.public(report)["tasks"][0]["search_capped"], True)
        self.assertIn("accepted (gave up after 2)", "\n".join(metrics.render(report)))

    def test_a_cached_date_that_does_not_parse_is_searched_again(self):
        carrier = self.commit_task()
        self.assertEqual(self.task()["state"], metrics.MERGED)
        path = home_state.open_store(self.project).task_path("1")
        ws.write_json(path, dict(ws.read_json(path, {}), merged_at="garbage"))
        with mock.patch.object(metrics, "find_merged", wraps=metrics.find_merged) as searched:
            task = self.task()
        self.assertEqual(searched.call_count, 1)
        self.assertEqual((task["merged_sha"], task["merged_at"]), (carrier, stamp(4)))

    def test_the_cache_rule_is_one_predicate(self):
        self.commit_task()
        self.task()
        group = tasks_mod.by_task(tasks_mod.members(self.project, self.ctx().workspace.container))["1"]
        cached = metrics.read_cache(home_state.open_store(self.project), "1")
        assert cached is not None
        self.assertTrue(metrics.cache_applies(cached, group, "main"))
        self.assertFalse(metrics.cache_applies(cached, group, "other"))
        self.assertFalse(metrics.cache_applies(dict(cached, merged_at="garbage"), group, "main"))
        self.assertFalse(metrics.cache_applies(dict(cached, merged_at_source="x"), group, "main"))
        self.assertFalse(metrics.cache_applies(dict(cached, tree="f" * 40), group, "main"))
        self.assertFalse(metrics.cache_applies(None, group, "main"))

    def test_a_symbolic_main_is_read_through_its_target_reflog(self):
        a = self.workflow("wf-a", events=[run_event("architect", stamp(1), 1.0)])
        self.write("app.py", "two\n")
        self.accept(a)
        with self.dated(stamp(4)):
            self.commit_all("the task")
        carrier = self.head()
        # A remote-style main: refs/remotes/origin/main has a reflog, origin/HEAD (symbolic) has none.
        with self.dated(stamp(6)):
            self.git("update-ref", "--create-reflog", "-m", "fetch", "refs/remotes/origin/main", carrier)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("branch", "-m", "main", "trunk")
        self.git("symbolic-ref", "HEAD", "refs/heads/trunk")
        self.assertEqual(metrics.resolve_main(self.project, None), ("origin/HEAD", carrier))
        self.assertEqual(metrics._reflog_ref(self.project, "origin/HEAD"), "refs/remotes/origin/main")
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, carrier))
        self.assertEqual((task["merged_at"], task["merged_at_source"]), (stamp(6), metrics.SOURCE_REFLOG))

    def test_the_base_is_the_earliest_one_that_is_still_a_commit(self):
        a = self.workflow("wf-a")
        b = self.workflow("wf-b", kind=workflow_mod.TASK_POST_ACCEPTANCE)
        self.write("lib.py", "two\n")
        second = self.commit_at(stamp(1), "second")
        for workspace, sha in ((a, "f" * 40), (b, second)):
            link = ws.read_json(workflow_mod.task_path(workspace.dir), {})
            ws.write_json(workflow_mod.task_path(workspace.dir), dict(link, base_sha=sha))
        group = tasks_mod.by_task(tasks_mod.members(self.project, self.ctx().workspace.container))["1"]
        self.assertEqual(metrics._base_of(self.project, group), second)
        link = ws.read_json(workflow_mod.task_path(b.dir), {})
        ws.write_json(workflow_mod.task_path(b.dir), dict(link, base_sha="e" * 40))
        group = tasks_mod.by_task(tasks_mod.members(self.project, self.ctx().workspace.container))["1"]
        self.assertIsNone(metrics._base_of(self.project, group))
        # With no base the whole of main is searched: the task is still found.
        self.write("app.py", "two\n")
        self.accept(a)
        carrier = self.commit_at(stamp(4), "the task")
        task = self.task()
        self.assertEqual((task["state"], task["merged_sha"]), (metrics.MERGED, carrier))

    def test_a_run_with_no_readable_date_is_counted_and_a_reviewer_not_invoked_is_not(self):
        skipped = review_event(stamp(3), 1.0)
        skipped["reviewers"].append(
            {"id": "mock-tests", "status": "skipped", "invoked": False, "usage": {"cost_usd": 9.0}}
        )
        events = [
            run_event("architect", stamp(1), 1.0),
            run_event("implementer", "not a date", 2.0),
            run_event("implementer", None, 4.0),
            skipped,
        ]
        self.commit_task_with(events)
        task = self.task()
        self.assertEqual(task["state"], metrics.MERGED)
        self.assertEqual((task["runs"], task["after_merge"]), (4, []))
        self.assertAlmostEqual(task["cost_usd"], 8.0)

    def commit_task_with(self, events: List[Dict[str, Any]]) -> str:
        workspace = self.workflow("wf-a", events=events)
        self.write("app.py", "two\n")
        self.accept(workspace)
        return self.commit_at(stamp(4), "the task")

    def test_the_chain_section_says_each_way_a_journal_can_be_wrong(self):
        names = ("wf-ok", "wf-broken", "wf-edited", "wf-anchored", "wf-error")
        spaces = {name: self.workflow(name, task=None) for name in names}
        with open(spaces["wf-anchored"].chain_path, "w", encoding="utf-8") as handle:
            handle.write("not json\n")
            handle.write(json.dumps({"op": "reanchor", "ts": stamp(2)}) + "\n")
            handle.write(json.dumps({"op": "reanchor", "ts": stamp(5)}) + "\n")
        for name in ("chain.broken-1.jsonl", "chain.jsonl.bak", "other.jsonl"):
            with open(os.path.join(spaces["wf-broken"].dir, name), "w", encoding="utf-8") as handle:
                handle.write("")
        self.assertEqual(metrics._reanchored_at(spaces["wf-anchored"]), stamp(5))
        self.assertIsNone(metrics._reanchored_at(spaces["wf-ok"]))
        self.assertEqual(metrics._rotated(spaces["wf-broken"]), 1)
        self.assertEqual(metrics._rotated(spaces["wf-ok"]), 0)
        group = tasks_mod.members(self.project, self.ctx().workspace.container)
        seen = {
            "wf-ok": {"verified": True},
            "wf-broken": {"verified": False, "broken": {"reason": "a node changed"}},
            "wf-edited": {"verified": True, "unrecorded_edits": ["state.json"]},
            "wf-anchored": {"verified": True, "reanchored": True},
            "wf-error": {"error": "unreadable"},
        }
        section = metrics.chain_section(group, seen)
        self.assertEqual(
            section,
            {
                "workflows": 5,
                "verified": 3,
                "broken": ["wf-broken"],
                "unrecorded_edits": ["wf-edited"],
                "reanchored": [{"workflow": "wf-anchored", "unverified_before": stamp(5)}],
                "rotated": 1,
                "errors": [{"workflow": "wf-error", "error": "unreadable"}],
            },
        )
        text = metrics._chain_text(section)
        self.assertIn("Chain: 3 of 5 workflows verified", text)
        self.assertIn("; broken: wf-broken", text)
        self.assertIn("; edited by hand, not yet recorded: wf-edited", text)
        self.assertIn("; wf-anchored re-anchored (unverified before %s)" % stamp(5), text)
        self.assertIn("; 1 segment rotated", text)
        self.assertIn("; wf-error not verified: unreadable", text)

    def test_real_bugs_skips_a_sweep_it_cannot_read(self):
        container = os.path.join(self.project, "work")
        shapes = {
            "not-json": "{",
            "a-list": "[1]",
            "no-count": {"schema": 1, "release": "no-count"},
            "text-count": {"schema": 1, "release": "text-count", "real_bugs": "3"},
            "bool-count": {"schema": 1, "release": "bool-count", "real_bugs": True},
            "float-count": {"schema": 1, "release": "float-count", "real_bugs": 2.5},
            "no-schema": {"release": "no-schema", "real_bugs": 3},
            "renamed": {"schema": 1, "release": "v1", "real_bugs": 3},
        }
        for name, content in shapes.items():
            directory = os.path.join(container, "releases", name)
            os.makedirs(directory)
            path = os.path.join(directory, "sweep.json")
            if isinstance(content, str):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(content)
            else:
                ws.write_json(path, content)
        found = metrics.real_bugs(container, self.project)
        self.assertEqual(found["status"], "not-measured")
        self.assertEqual(found["releases"], [])
        self.assertIn("no sweep.json holds a real_bugs count", found["reason"])

    def test_real_bugs_lists_every_release_the_other_commands_read(self):
        container = os.path.join(self.project, "work")
        sweeps = {
            "v1": {"schema": 1, "release": "v1", "real_bugs": 5, "cost_usd": 18.42},
            "v2": {"schema": 1, "release": "v2", "real_bugs": 0},
            "bad": {"schema": 1, "release": "bad", "real_bugs": "x"},
            "unnamed": {"schema": 1, "real_bugs": 7},
        }
        for folder, content in sweeps.items():
            os.makedirs(os.path.join(container, "releases", folder))
            ws.write_json(os.path.join(container, "releases", folder, "sweep.json"), content)
        found = metrics.real_bugs(container, self.project)
        self.assertEqual(found["status"], "measured")
        self.assertEqual(
            found["releases"],
            [
                {"release": "v1", "real_bugs": 5, "cost_usd": 18.42},
                {"release": "v2", "real_bugs": 0, "cost_usd": None},
            ],
        )

    def test_read_task_refuses_a_file_that_is_not_an_object_and_reads_a_valid_other_id(self):
        workspace = self.workflow("wf-a", task=None)
        path = workflow_mod.task_path(workspace.dir)
        ws.write_json(path, ["463"])
        task, link, problem = workflow_mod.read_task(workspace.dir, "wf-a")
        self.assertEqual((task, link), ("workflow:wf-a", {}))
        self.assertIn("not a JSON object", problem)
        ws.write_json(path, {"task": "463"})
        self.assertEqual(workflow_mod.read_task(workspace.dir, "wf-a"), ("463", {"task": "463"}, ""))
        ws.write_json(path, {"task": "workflow:wf-b"})  # another workflow's own task: not an id
        task, _link, problem = workflow_mod.read_task(workspace.dir, "wf-a")
        self.assertEqual(task, "workflow:wf-a")
        self.assertIn("invalid task", problem)

    def test_one_id_rule_for_tasks_and_reviewers(self):
        for value in ("a.b-1", "463", "A", "-x", "", "a b"):
            with self.subTest(value=value):
                valid = config_common.is_valid_id(value)
                self.assertEqual(config_common.is_valid_reviewer_id(value), valid)
                if valid:
                    self.assertEqual(workflow_mod.parse_task(value), value)
                else:
                    with self.assertRaises(workflow_mod.WorkflowError):
                        workflow_mod.parse_task(value)


class TestFixChecks(MetricsCase):
    def test_a_deferred_or_skipped_check_is_not_counted_as_ok(self):
        events = [
            {"stage": "fix_check", "status": status, "at": stamp(1)}
            for status in ("pending", "ok", "skipped", "pending", "failed")
        ]
        self.workflow("w", events=events)
        self.assertEqual(self.task()["fix_checks"], {"failed": 1, "ok": 1, "pending": 2, "skipped": 1})
        lines = metrics.render(self.report())
        self.assertIn("    fix checks: failed 1, ok 1, pending 2, skipped 1", lines)

    def test_a_task_without_one_says_nothing(self):
        self.workflow("w", events=[])
        self.assertEqual(self.task()["fix_checks"], {})
        self.assertFalse([line for line in metrics.render(self.report()) if "fix checks" in line])


#: ``report metrics --json``'s keys (T3 plan, section 7).
TOP_KEYS = [
    "schema",
    "advisory",
    "main",
    "targets",
    "tasks",
    "interventions",
    "cost_per_issue",
    "real_bugs",
    "perspectives",
    "kept_rates",
    "ran_on",
    "overrides",
    "chain",
]
TASK_KEYS = [
    "task",
    "state",
    "merged_sha",
    "merged_at",
    "merged_at_source",
    "cost_usd",
    "pre_design_usd",
    "runs",
    "priced_runs",
    "cost_label",
    "in_comparison",
    "after_merge",
    "unattributed",
    "workflows",
    "interventions",
    "interventions_verified",
    "search_capped",
    "fix_checks",
]


class TestTheCommand(CliCase):
    """P13: ``report metrics`` as typed, its text and its ``--json``."""

    def metrics_json(self, *argv: str) -> Dict[str, Any]:
        code, out, err = run_cli("report", "metrics", "--json", *argv)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_p13_the_text_and_the_json(self):
        code, out, err = run_cli("start", "--request", self.request_file, "--task", "#1")
        self.assertEqual(code, 0, err)
        link = ws.read_json(workflow_mod.task_path(self.workspace().dir), {})
        self.assertEqual((link["task"], link["kind"], link["schema"]), ("1", "initial", 1))
        code, out, err = run_cli("report", "metrics")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("report metrics -- advisory: %s\n" % metrics.ADVISORY))
        self.assertIn("\nTasks\n  1 ", out)
        self.assertIn("running", out)
        self.assertIn(
            "Real bugs in the release sweep: not measured -- no .ai/releases/*/sweep.json (T5); "
            "target <= 11 (docs/v2/baseline-1.6.0.md)",
            out,
        )
        self.assertIn("Chain: 1 of 1 workflow verified", out)
        data = self.metrics_json()
        self.assertEqual(list(data), TOP_KEYS)
        self.assertEqual(list(data["tasks"][0]), TASK_KEYS)
        self.assertEqual(data["targets"]["cost_per_issue_usd"], 6.45)
        self.assertEqual(data["overrides"], {"cast_set": {"total": 0, "forced": 0, "by_action": {}}})
        self.assertEqual(data["real_bugs"]["status"], "not-measured")
        self.assertEqual(data["tasks"][0]["interventions"]["total"], 0)
        self.assertIs(data["tasks"][0]["interventions_verified"], True)

    def test_the_model_and_effort_each_run_ran_on(self):
        self.start()
        workspace = self.workspace()
        state = workspace.read_state()
        ran = {"model": "claude-opus-5-6", "effort": "medium"}
        event = dict(run_event("review", stamp(1), None), reviewers=[])
        event["reviewers"] = [
            {
                "id": "claude-correctness",
                "provider": "claude",
                "model": "opus",
                "ran": ran,
                "status": "ok",
                "invoked": True,
                "duration_seconds": 42.0,
                "usage": {"cost_usd": 1.25},
            }
        ]
        state.setdefault("events", []).append(event)
        workspace.write_state(state)
        code, out, err = run_cli("report", "metrics")
        self.assertEqual(code, 0, err)
        self.assertRegex(
            out,
            r"Runs by model and effort \(medians\)\n  review +claude-opus-5-6 +medium +1 run, \$1.25, 42s",
        )
        row = self.metrics_json()["ran_on"]["rows"][0]
        self.assertEqual(
            (row["model"], row["effort"], row["median_usd"]), ("claude-opus-5-6", "medium", 1.25)
        )

    def test_the_hosts_cast_changes_are_counted(self):
        self.start()
        for argv in (
            ("--stage", "review", "--add", "docs"),
            ("--stage", "review", "--add", "data"),
            ("--stage", "review", "--remove", "callers", "--force-required"),
        ):
            code, out, err = run_cli("cast", "set", *argv, "--reason", "This change needs it.")
            self.assertEqual(code, 0, out + err)
        expected = {"total": 3, "forced": 1, "by_action": {"add": 2, "remove": 1}}
        self.assertEqual(self.metrics_json()["overrides"], {"cast_set": expected})
        out = run_cli("report", "metrics")[1]
        self.assertIn("Casts changed by the host: 3 (add 2, remove 1); 1 forced", out)

    def test_p13_real_bugs_are_read_from_a_sweep(self):
        self.start()
        path = os.path.join(self.project, ".ai", "releases", "v2.0.0", "sweep.json")
        os.makedirs(os.path.dirname(path))
        ws.write_json(path, {"schema": 1, "release": "v2.0.0", "real_bugs": 3, "cost_usd": 18.42})
        bugs = self.metrics_json()["real_bugs"]
        releases = [{"release": "v2.0.0", "real_bugs": 3, "cost_usd": 18.42}]
        self.assertEqual(bugs, {"status": "measured", "reason": None, "releases": releases})
        out = run_cli("report", "metrics")[1]
        self.assertIn("Real bugs in the release sweep: 3 in v2.0.0 (sweep $18.42); target <= 11", out)

    def test_a_range_and_a_sweep_workflow_are_no_task(self):
        self.start()
        tasks = self.metrics_json()["tasks"]
        for kind in ("range", "sweep", "sweep-cross"):
            other = ws.Workspace(self.project, workflow="made-%s" % kind).ensure()
            ws.write_json(cast_mod.cast_path(other), {"schema": 1, "kind": kind})
            other.record_event("start", "ok", {})
        self.assertEqual(self.metrics_json()["tasks"], tasks)

    def test_p13_the_perspective_rekey_matches_the_scorecard(self):
        workspace = self.workspace().ensure()
        sha = "e" * 64
        usage = {"cost_usd": 1.0}
        runs = [
            {
                "id": "claude-correctness",
                "model": "opus",
                "status": "ok",
                "snapshot": sha[:12],
                "usage": usage,
            },
            {"id": "codex-tests", "model": "gpt", "status": "ok", "snapshot": sha[:12], "usage": {}},
        ]
        workspace.record_event("review", "ok", {"iteration": 1, "round_id": "r", "reviewers": runs})
        reporters = ["claude-correctness", "codex-tests"]
        finding = {"id": "F1", "key": "k", "reported_by": reporters, "triage": "accepted"}
        report = {"iteration": 1, "snapshot": {"sha256": sha, "round_id": "r"}, "findings": [finding]}
        ws.write_json(workspace.consolidated_json_path, report)
        card = self.metrics_json()["perspectives"]["code"]
        self.assertEqual(sorted(card["reviewers"]), ["correctness", "tests"])
        self.assertEqual(list(card["reviewers"]["correctness"]["models"]["usual"]["per_model"]), ["opus"])
        # The same figures as the scorecard over the records with the ids replaced by hand.
        rekeyed_runs = [dict(run, id=run["id"].split("-", 1)[1]) for run in runs]
        event = dict(workspace.read_state()["events"][-1], reviewers=rekeyed_runs)
        rekeyed_finding = dict(finding, reported_by=["correctness", "tests"])
        rounds = [dict(report, findings=[rekeyed_finding], live=True)]
        expected = scorecard_mod.reviewer_scorecard([{"stage": "code", "events": [event], "rounds": rounds}])[
            "code"
        ]
        self.assertEqual(card, json.loads(json.dumps(expected)))

    def test_p13_refusals_and_the_stop(self):
        self.start()
        self.assertEqual(run_cli("report", "metrics", "--main=-x")[0], 2)
        self.assertEqual(run_cli("report", "metrics", "--main", "nope")[0], 2)
        self.assertEqual(run_cli("report", "metrics", "--task", "99")[0], 2)
        self.assertEqual(run_cli("report", "metrics", "--task", "a:b")[0], 2)
        store = home_state.open_store(self.project)
        home_state.record_stop(store, home_state.STOP_KINDS[0], TEST_WORKFLOW, "x")
        self.assertEqual(run_cli("report", "metrics")[0], 10)

    def test_n12_start_refuses_a_task_that_could_name_a_path(self):
        for bad in ("a:b", "../x"):
            with self.subTest(task=bad):
                code, _out, err = run_cli("start", "--request", self.request_file, "--task", bad)
                self.assertEqual(code, 2)
                self.assertIn("invalid task id", err)
                self.assertFalse(os.path.exists(workflow_mod.task_path(self.workspace().dir)))

    def test_a_second_workflow_of_an_accepted_task_is_post_acceptance(self):
        first = ws.Workspace(self.project, workflow="first").ensure()
        workflow_mod.write_task(first.dir, "7", workflow_mod.TASK_INITIAL, None)
        first.write_state({acceptance_mod.STAGE: {"tree": "a" * 40}})
        code, _out, err = run_cli("start", "--request", self.request_file, "--task", "7")
        self.assertEqual(code, 0, err)
        link = ws.read_json(workflow_mod.task_path(self.workspace().dir), {})
        self.assertEqual(link["kind"], workflow_mod.TASK_POST_ACCEPTANCE)

    def test_an_acceptance_with_no_usable_tree_still_makes_the_next_workflow_post_acceptance(self):
        # The same meaning of "accepted" as ``report metrics`` has (``tasks.is_accepted``).
        first = ws.Workspace(self.project, workflow="first").ensure()
        workflow_mod.write_task(first.dir, "7", workflow_mod.TASK_INITIAL, None)
        first.write_state({acceptance_mod.STAGE: {"accepted_at": "2026-09-01T00:00:00Z"}})
        code, _out, err = run_cli("start", "--request", self.request_file, "--task", "7")
        self.assertEqual(code, 0, err)
        link = ws.read_json(workflow_mod.task_path(self.workspace().dir), {})
        self.assertEqual(link["kind"], workflow_mod.TASK_POST_ACCEPTANCE)

    def test_a_sweep_that_names_its_release_with_control_characters_is_not_echoed(self):
        self.start()
        path = os.path.join(self.project, ".ai", "releases", "v2.0.0", "sweep.json")
        os.makedirs(os.path.dirname(path))
        ws.write_json(path, {"schema": 1, "release": "v9\x1b[2J", "real_bugs": 3})
        out = run_cli("report", "metrics")[1]
        self.assertNotIn("\x1b", out)
        self.assertIn("no sweep.json holds a real_bugs count", out)
        self.assertEqual(self.metrics_json()["real_bugs"]["releases"], [])


FINDING = {"id": "F1", "key": "k", "severity": "medium", "title": "subtracts"}
SNAP = "b" * 64


class TestPerspectiveStats(CliCase):
    """What each round found and what the owner kept of it, read back by
    ``report metrics`` from the archived report of every round, by perspective."""

    def setUp(self) -> None:
        super().setUp()
        self.workflow = self.workspace().ensure()

    def scorecard(self, *before: str) -> Dict[str, Any]:
        code, out, err = run_cli(*before, "report", "metrics", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)["perspectives"]

    def text(self) -> str:
        code, out, err = run_cli("report", "metrics")
        self.assertEqual(code, 0, err)
        return out

    def round(self, round_id: str, triage: str = "accepted", set_at: str = "t1", workspace=None) -> None:
        """One round of both seats, its report archived and live."""
        workspace = workspace or self.workflow
        runs = [
            {"id": "mock-correctness", "model": "mock", "status": "ok", "snapshot": SNAP[:12], "usage": {}},
            {"id": "mock-tests", "model": "mock", "status": "ok", "snapshot": SNAP[:12], "usage": {}},
        ]
        workspace.record_event("review", "ok", {"iteration": 1, "round_id": round_id, "reviewers": runs})
        finding = dict(FINDING, reported_by=["mock-correctness"], triage=triage, triage_set_at=set_at)
        self.report_of(workspace, round_id, [finding])

    def report_of(self, workspace, round_id: str, findings: List[Dict[str, Any]]) -> None:
        report = {"iteration": 1, "snapshot": {"sha256": SNAP, "round_id": round_id}, "findings": findings}
        os.makedirs(workspace.rounds_dir, exist_ok=True)
        ws.write_json(workspace.round_report_path(review_consolidation.round_key(report)), report)
        ws.write_json(workspace.consolidated_json_path, report)

    def reviewed_and_accepted(self) -> None:
        self.round("r1")

    def archived(self) -> List[str]:
        return ws.list_files(self.workflow.rounds_dir, ".json")

    def test_a_triaged_round_is_scored_from_its_archive(self):
        self.reviewed_and_accepted()
        card = self.scorecard()["code"]
        self.assertEqual(card["reviewers"]["correctness"]["accepted"], 1)
        self.assertEqual(card["panel"]["accepted"], 1)
        self.assertEqual((card["rounds_read"], card["rounds_recorded"]), (1, 1))
        self.assertEqual(len(self.archived()), 1)

    def test_putting_a_finding_back_withdraws_its_acceptance(self):
        self.reviewed_and_accepted()
        finding = dict(FINDING, reported_by=["mock-correctness"], triage="needs-triage", triage_set_at="t2")
        self.report_of(self.workflow, "r1", [finding])
        panel = self.scorecard()["code"]["panel"]
        self.assertEqual((panel["accepted"], panel["open"]), (0, 1))

    def test_the_same_tree_frozen_again_is_a_second_round_not_a_second_finding(self):
        self.reviewed_and_accepted()
        self.round("r2")
        self.assertEqual(len(self.archived()), 2)
        card = self.scorecard()["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"]), (2, 2))
        self.assertEqual(card["panel"]["accepted"], 1)

    def test_a_round_every_reviewer_failed_is_declared_unreviewed(self):
        """2.0 records such a round ``failed``; it is still a round its seats were paid for."""
        self.reviewed_and_accepted()
        runs = [{"id": "mock-correctness", "status": "failed", "snapshot": SNAP[:12], "usage": {}}]
        self.workflow.record_event("review", "failed", {"iteration": 2, "round_id": "r2", "reviewers": runs})
        card = self.scorecard()["code"]
        self.assertEqual((card["rounds_recorded"], card["rounds_read"], card["rounds_unreviewed"]), (2, 1, 1))
        self.assertEqual(card["panel"]["accepted"], 1)
        self.assertEqual(card["reviewers"]["correctness"]["failed_runs"], 1)
        said = "1 of 2 recorded round(s) had a report to read; 1 round(s) no reviewer reviewed."
        self.assertIn(said, self.text())

    def test_every_workflow_is_read_and_workflow_narrows_it_to_one(self):
        self.reviewed_and_accepted()
        other = ws.Workspace(self.project, workflow="elsewhere").ensure()
        run = {"id": "x", "status": "ok", "snapshot": "b" * 12, "usage": {"billed_tokens": 10}}
        other.record_event("review", "ok", {"iteration": 1, "round_id": "r", "reviewers": [run]})
        finding = {"id": "F1", "key": "k", "reported_by": ["x"], "triage": "accepted"}
        report = {"iteration": 1, "snapshot": {"sha256": "b" * 64, "round_id": "r"}, "findings": [finding]}
        ws.write_json(other.consolidated_json_path, report)

        both = self.scorecard()["code"]
        self.assertEqual((both["rounds_read"], both["workflows_read"]), (2, 2))
        one = self.scorecard("--workflow", "elsewhere")["code"]
        self.assertEqual((one["rounds_read"], one["workflows_read"]), (1, 1))
        self.assertEqual(sorted(one["reviewers"]), ["x"])

    def test_a_workflow_with_no_report_prints_no_scorecard(self):
        """A table of zeroes would read as a panel that found nothing."""
        run = {"id": "mock-correctness", "status": "ok", "snapshot": "c" * 12, "usage": {"billed_tokens": 10}}
        self.workflow.record_event("review", "ok", {"iteration": 1, "reviewers": [run]})
        out = self.text()
        self.assertNotIn("Reviewer scorecard", out)
        self.assertNotIn("Review effort", out)
        self.assertEqual(self.scorecard()["code"]["rounds_read"], 0)

    def test_the_text_says_what_the_figures_can_and_cannot_claim(self):
        self.reviewed_and_accepted()
        out = self.text()
        self.assertIn("Reviewer scorecard, code review: 1 of 1 recorded round(s) had a report to read.", out)
        self.assertIn("Review effort, code and design together:", out)
        self.assertIn("rates withheld under 10 decided", out)
        self.assertIn("upper bound", out)
        self.assertNotIn("biased", out)
        self.assertNotIn("either way", out)
        self.assertNotIn("understates", out)
        for line in out.splitlines():
            if "floor" in line and "Cost totals" not in line:
                self.assertTrue(line.startswith("  1 ") or line.startswith("Cost per issue"), line)

    def test_a_round_with_no_report_to_read_is_declared(self):
        self.reviewed_and_accepted()
        run = {"id": "mock-correctness", "status": "ok", "snapshot": "c" * 12, "usage": {"billed_tokens": 10}}
        self.workflow.record_event("review", "ok", {"iteration": 2, "round_id": "gone", "reviewers": [run]})
        out = self.text()
        self.assertIn("1 of 2 recorded round(s) had a report to read.", out)
        self.assertIn("biased", out)
        self.assertIn("either way", out)
        self.assertNotIn("understates", out)


class TestRekeying(unittest.TestCase):
    def test_a_perspective_id_is_its_perspective(self):
        self.assertEqual(run_log.perspective_of("claude-correctness"), "correctness")
        self.assertEqual(run_log.perspective_of("my-provider-architecture"), "architecture")
        self.assertEqual(run_log.perspective_of("codex-tests"), "tests")
        self.assertEqual(run_log.perspective_of("x"), "x")
        self.assertEqual(run_log.perspective_of(None), "?")

    def test_a_finding_reported_by_two_seats_of_one_perspective_is_reported_once(self):
        both = ["claude-correctness", "codex-correctness"]
        item = {"rounds": [{"findings": [{"reported_by": list(both)}]}]}
        self.assertEqual(run_log.rekeyed(item)["rounds"][0]["findings"][0]["reported_by"], ["correctness"])
        self.assertEqual(item["rounds"][0]["findings"][0]["reported_by"], both)


if __name__ == "__main__":
    unittest.main()
