"""``task accept``, ``task update`` and ``task reject``, and when an accepted task is merged."""

from __future__ import annotations

import os
import unittest
from typing import Any, Dict, List
from unittest import mock

from helpers import has_git, present, run_cli
from test_containment import has_merge_tree, old_git
from test_project_commands import NOTE
from test_project_file import changed
from test_project_start import APART, SUMMARY, StartCase

from orchestra import acceptance, approval, containment, drive, home_state, metrics, project_store
from orchestra import workspace as ws

URL = "https://example.com/orders/pull/7"


class AcceptCase(StartCase):
    def proposed(self, root: str, workflow: str = "orders.schema-1") -> List[Dict[str, Any]]:
        return ws.read_json(ws.Workspace(root, workflow=workflow).next_path)["allowed"]

    def decided(self, task: str = "schema") -> List[Dict[str, Any]]:
        return [d for d in self.record()["tasks"][task]["decisions"] if d["kind"] != "confirm"]

    def merge(self, branch: str, *argv: str) -> None:
        self.git("merge", "-q", "--no-ff", "--no-edit", *argv, branch)

    def on_main(self, files: Dict[str, str]) -> None:
        """Commit ``files`` on main, in the main checkout."""
        for name, content in files.items():
            self.write(name, content)
        self.commit_all("on main")

    def summary(self, text: str = SUMMARY) -> str:
        path = os.path.join(self.tmp, "summary.md")
        ws.write_text(path, text)
        return path

    def edited_lists(self) -> List[List[Any]]:
        """Put items of every wrong shape in ``orders.schema``'s ``prs`` and ``left`` by hand; both lists."""
        prs = [{"url": URL}, [URL], 7, None, URL]
        left = [
            {"id": ["L1"], "text": {"a": 1}, "done_at": [2]},
            {"id": 5, "text": 6, "done_at": 7},
            ["L3"],
            8,
            {"id": "L4", "text": "kept", "at": ws.utcnow(), "done_at": None},
        ]
        data = self.record()
        data["tasks"]["schema"].update(prs=prs, left=left)
        ws.write_json(os.path.join(self.projects, "orders", "project.json"), data)
        return [prs, left]


@unittest.skipUnless(has_git(), "needs git")
class TestAccept(AcceptCase):
    def test_accept_writes_both_records(self):
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        found = self.accept_task(
            "--summary-file", self.summary(), "--pr", URL, "--pr", URL, "--left", "drop the old column"
        )
        self.assertEqual((found["project"], found["task_id"]), ("orders", "orders.schema"))
        self.assertEqual((found["workflow"], found["state"]), ("orders.schema-1", "accepted"))
        self.assertEqual([item["text"] for item in found["left"]], ["drop the old column"])
        state = ws.Workspace(root, workflow="orders.schema-1").read_state()
        entry = state[acceptance.STAGE]
        (decision,) = self.decided()
        self.assertEqual((entry["note"], decision["note"]), (NOTE, NOTE))
        self.assertEqual((decision["kind"], decision["confirmed_by"]), ("accept", "human"))
        self.assertEqual((decision["workflow"], decision["summary"]), ("orders.schema-1", SUMMARY))
        self.assertEqual(decision["tree"], entry["tree"])
        self.assertEqual(decision["base_sha"], self.at(root, "rev-parse", "HEAD"))
        self.assertEqual(os.path.realpath(decision["root"]), os.path.realpath(root))
        self.assertEqual(self.commit(root) and self.at(root, "rev-parse", "HEAD^{tree}"), entry["tree"])
        task = self.record()["tasks"]["schema"]
        self.assertEqual(task["prs"], [URL])
        self.assertEqual(task["runs"][0]["snapshot"]["acceptance"]["tree"], entry["tree"])
        self.assertEqual(self.registered(), {})
        self.assertEqual(self.states(), {"orders.schema": "accepted", "orders.report": "ready"})

    def test_task_accept_json_shows_delegation(self):
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        workspace = ws.Workspace(root, workflow="orders.schema-1")
        answer = {"verdict": "approve", "scores": {"scope": 5}, "unresolved": [], "reason": "Small."}
        entry = {"sha256": "a" * 64, "by": "delegated", "confirmed_by": "approver", "answer": answer}
        state = workspace.read_state()
        state[approval.STAGE] = entry
        workspace.write_state(state)
        home_state.record_gate(self.store, workspace.workflow, approval.STAGE, entry)
        found = self.accept_task()
        (row,) = found["delegated_approvals"]
        self.assertEqual((row["workflow"], row["answer"]), ("orders.schema-1", answer))
        self.assertEqual((found["task_id"], found["state"]), ("orders.schema", "accepted"))

    def test_no_summary_is_said(self):
        self.confirmed()
        self.reviewed(self.worktree("one"), {"new.txt": "new\n"})
        code, out, err = run_cli("task", "accept", "--note", NOTE)
        self.assertEqual(code, 0, err)
        self.assertIn("no summary was given", err)
        self.assertIn("orders.schema: accepted", out)
        self.assertIsNone(self.decided()[0]["summary"])

    def test_accepting_again_with_no_summary_keeps_the_earlier_one_and_says_so(self):
        self.confirmed()
        root = self.worktree("one")
        self.accepted(root, {"new.txt": "new\n"})
        self.reviewed(root, {"new.txt": "newer\n"}, workflow="orders.schema-1")
        code, out, err = run_cli("task", "accept", "--note", NOTE, "--workflow", "orders.schema-1")
        self.assertEqual(code, 0, out + err)
        self.assertIn("orders.schema keeps the one of its earlier acceptance", err)
        first, second = self.decided()
        self.assertTrue(first["summary"])
        self.assertEqual(second["summary"], first["summary"])

    def test_accept_repairs_partial_write(self):
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        argv = ["task", "accept", "--note", NOTE, "--left", "later"]
        cut = home_state.HomeStateError("cut short")
        # Before ``project.json`` is written, and between it and the home's record.
        for module, name, kept in ((project_store, "write", 0), (home_state, "write_project_record", 1)):
            with self.subTest(cut=name), mock.patch.object(module, name, side_effect=cut):
                code, _out, err = run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn("run `task accept` again", err)
            state = ws.Workspace(root, workflow="orders.schema-1").read_state()
            self.assertIn(acceptance.STAGE, state, "the workflow's acceptance comes first")
            self.assertEqual(len(self.decided()), kept)
            self.assertEqual(self.states()["orders.schema"], "awaiting acceptance")
            self.assertEqual(self.registered(), {"one": "orders.schema-1"})
        self.assertEqual(self.ok(*argv)["state"], "accepted")
        self.assertEqual(self.states()["orders.schema"], "accepted")
        self.assertEqual(self.registered(), {})
        self.assertEqual([item["id"] for item in self.record()["tasks"]["schema"]["left"]], ["L1"])

    def test_next_proposes_task_accept(self):
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        self.assertEqual(self.proposed(root), [{"command": "task accept", "gate": True}])
        self.assertEqual(self.states()["orders.schema"], "awaiting acceptance")
        workspace = ws.Workspace(root, workflow="orders.schema-1")

        def stopped() -> int:
            found = drive.choose(ws.read_json(workspace.next_path), lambda: [])
            assert isinstance(found, drive.Stop)
            return found.exit

        def counted() -> int:
            return len(ws.read_jsonl(workspace.interventions_path))

        self.assertEqual(stopped(), drive.EXIT_ACCEPT_GATE)
        before = counted()
        self.accept_task()
        self.assertEqual(counted(), before, "the proposed gate is no intervention")
        self.assertEqual((self.proposed(root), stopped()), ([], drive.EXIT_END))
        self.commit(root)
        # A follow-up ends with plain ``accept``, and with nothing else.
        follow_up = self.begin(root, "orders.schema", "--request", self.request_file)["workflow"]
        self.reviewed(root, {"new.txt": "newer\n"}, workflow=follow_up)
        self.assertEqual(self.proposed(root, follow_up), [{"command": "accept", "gate": True}])
        err = self.refused("task", "accept", "--note", NOTE, "--workflow", follow_up)
        self.assertIn("a follow-up is none either", err)
        self.ok("accept", "--note", NOTE, "--workflow", follow_up)
        self.assertEqual(len(self.decided()), 1)

    def test_reaccept_keeps_both_decisions_and_uses_new_tree(self):
        """An older acceptance that is on main does not make the task merged."""
        self.confirmed()
        root = self.worktree("one")
        self.accepted(root, {"new.txt": "new\n"})
        self.git("branch", "first", "one")
        self.reviewed(root, {"new.txt": "newer\n"}, workflow="orders.schema-1")
        self.accept_task("--workflow", "orders.schema-1")
        self.commit(root)
        first, second = self.decided()
        self.assertNotEqual(first["tree"], second["tree"])
        self.assertEqual(second["tree"], self.at(root, "rev-parse", "HEAD^{tree}"))
        self.merge("first")
        self.assertEqual(self.states()["orders.schema"], "accepted")
        self.merge("one")
        self.assertEqual(self.states()["orders.schema"], "merged")
        os.chdir(root)
        err = self.refused("task", "accept", "--note", NOTE, "--workflow", "orders.schema-1")
        self.assertIn("accepted and merged already", err)
        self.assertEqual(len(self.decided()), 2)

    def test_a_follow_up_does_not_stand_in_the_way_of_accepting_again(self):
        self.confirmed()
        root = self.worktree("one")
        self.accepted(root, {"new.txt": "new\n"})
        follow_up = self.begin(root, "orders.schema", "--request", self.request_file)["workflow"]
        self.assertEqual([run["workflow"] for run in self.runs("schema")], ["orders.schema-1", follow_up])
        self.reviewed(root, {"new.txt": "newer\n"}, workflow="orders.schema-1")
        self.assertEqual(self.accept_task("--workflow", "orders.schema-1")["state"], "accepted")
        self.assertEqual([item["workflow"] for item in self.decided()], ["orders.schema-1"] * 2)

    def test_what_is_no_projects_task_or_no_humans_word_is_refused(self):
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        code, _out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 2)
        self.assertIn("use `task accept`", err)
        self.assertNotIn(acceptance.STAGE, ws.Workspace(root, workflow="orders.schema-1").read_state())
        secret = "ghp_" + "a1B2" * 9
        for argv, said in (
            ([], "a note in the human's own words"),
            (["--note", "one\ntwo"], "one line"),
            (["--note", NOTE, "--left", " "], "--left"),
            (["--note", NOTE, "--left", secret], "secret"),
            (["--note", NOTE, "--pr", "file:///etc/passwd"], "http or https"),
            (["--note", NOTE, "--pr", "https://me:word@example.com/1"], "without a user name"),
            (["--note", NOTE, "--summary-file", self.summary(" \n")], "is empty"),
            (["--note", NOTE, "--summary-file", os.path.join(self.tmp, "gone")], "cannot be read"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused("task", "accept", *argv))
        err = self.refused("task", "accept", "--note", NOTE, "--summary-file", self.summary(secret))
        self.assertNotIn(secret, err)
        self.set_env("DEV_ORCHESTRA2_DELEGATED", "1")
        self.assertIn("launched role", self.refused("task", "accept", "--note", NOTE))

    def test_outside_a_project_it_is_refused(self):
        self.confirmed()
        self.ok("start", "--request", self.request_file)
        self.assertIn("end it with `accept`", self.refused("task", "accept", "--note", NOTE))

    def test_the_gate_of_accept_holds(self):
        """What is on disk was not tested: refused as plain ``accept`` refuses it, with nothing recorded."""
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        ws.write_text(os.path.join(root, "new.txt"), "changed since\n")
        self.assertIn("the working tree is not the", self.refused("task", "accept", "--note", NOTE))
        self.assertEqual(self.registered(), {"one": "orders.schema-1"})

    def test_what_refuses_before_the_workflows_half_is_written(self):
        """The Project held by another command, then its task rejected: ``state.json`` stays as it was."""
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        workspace = ws.Workspace(root, workflow="orders.schema-1")
        before = workspace.read_state()
        self.assertNotIn(acceptance.STAGE, before)
        argv = ["task", "accept", "--note", NOTE, "--workflow", workspace.workflow]
        with project_store.locked(project_store.locate(self.project), "orders"):
            self.assertIn("another command; nothing was written", self.refused(*argv))
        self.assertEqual(workspace.read_state(), before)
        self.rejected(root)
        self.assertIn("orders.schema is rejected", self.refused(*argv))
        self.assertEqual(workspace.read_state(), before)

    def test_lists_edited_by_hand_are_kept(self):
        self.confirmed()
        self.reviewed(self.worktree("one"), {"new.txt": "new\n"})
        prs, left = self.edited_lists()
        found = self.accept_task("--pr", URL, "--pr", URL + "1", "--left", "kept", "--left", "new")
        self.assertEqual([item["id"] for item in found["left"]], [None, None, "L4", "L5"])
        task = self.record()["tasks"]["schema"]
        self.assertEqual(task["prs"], [*prs, URL + "1"])
        self.assertEqual(task["left"][:-1], left)
        self.assertEqual((task["left"][-1]["id"], task["left"][-1]["text"]), ("L5", "new"))


@unittest.skipUnless(has_git(), "needs git")
class TestStartedAgain(AcceptCase):
    """The accepted change of a task whose earlier run was committed and never accepted."""

    def again(self, root: str) -> str:
        """Start ``orders.schema``, commit ``first.txt``, start it again; the commit it first started from."""
        self.begin(root, "orders.schema")
        base = self.at(root, "rev-parse", "HEAD")
        ws.write_text(os.path.join(root, "first.txt"), "first\n")
        self.commit(root, "the first run")
        self.assertEqual(self.begin(root, "orders.schema")["workflow"], "orders.schema-2")
        return base

    def test_what_an_earlier_run_committed_is_part_of_the_change(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        base = self.again(one)
        self.accepted(one, {"second.txt": "second\n"})
        self.assertEqual(self.decided()[0]["base_sha"], base)
        # What the last run changed alone is neither what a dependent needs nor the task merged.
        ws.write_text(os.path.join(two, "second.txt"), "second\n")
        self.commit(two)
        self.assertIn("not in HEAD here: first.txt", self.refused_start(two, "--task", "orders.report"))
        os.chdir(self.project)
        self.on_main({"second.txt": "second\n"})
        self.assertEqual(self.states()["orders.schema"], "accepted")
        self.merge("one")
        self.assertEqual(self.states()["orders.schema"], "merged")

    def test_an_earlier_run_that_committed_nothing_adds_no_other_work(self):
        """What came to main between the two starts is not the task's: changing it later undoes nothing."""
        self.assertEqual(self.after_an_empty_run(gone=False), "merged")

    def test_it_was_empty_though_its_worktree_is_gone_by_the_next_start(self):
        self.assertEqual(self.after_an_empty_run(gone=True), "merged")

    def after_an_empty_run(self, gone: bool) -> str:
        self.confirmed()
        one = self.worktree("one")
        self.begin(one, "orders.schema")
        self.rejected(one)
        os.chdir(self.project)
        if gone:
            self.git("worktree", "remove", "--force", one)
        self.on_main({"other.txt": "v1\n"})
        self.ok("task", "confirm", "orders.schema", "--note", NOTE)
        two = self.worktree("two")
        self.accepted(two, {"new.txt": "new\n"})
        os.chdir(self.project)
        self.on_main({"other.txt": "v2\n"})
        self.merge("two")
        return self.states()["orders.schema"]

    def test_a_last_run_that_undoes_the_one_before(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.again(one)
        first = self.at(one, "rev-parse", "HEAD^{tree}")
        ws.write_text(os.path.join(one, "shared.txt"), self.shared(l2="tried"))
        self.commit(one, "tried")
        self.assertEqual(self.begin(one, "orders.schema")["workflow"], "orders.schema-3")
        self.accepted(one, {"shared.txt": self.shared()})
        self.assertEqual(self.decided()[0]["tree"], first)
        self.assertIn("not in HEAD here: first.txt", self.refused_start(two, "--task", "orders.report"))

    def test_a_base_on_another_line_or_that_git_cannot_resolve_is_passed_over(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        ws.write_text(os.path.join(one, "other.txt"), "other\n")
        elsewhere = self.commit(one, "another line")
        self.begin(one, "orders.schema")
        self.assertEqual(self.runs("schema")[0]["base_sha"], elsewhere)
        os.chdir(self.project)
        self.git("worktree", "remove", "--force", one)
        self.reviewed(two, {"new.txt": "new\n"})
        data = self.record()
        by_hand = [{"workflow": "gone", "base_sha": base} for base in ("0" * 40, "--all", 7, None)]
        data["tasks"]["schema"]["runs"][:0] = by_hand
        ws.write_json(os.path.join(self.projects, "orders", "project.json"), data)
        self.accept_task()
        self.assertEqual(self.decided()[0]["base_sha"], self.at(two, "rev-parse", "HEAD"))


@unittest.skipUnless(has_git(), "needs git")
class TestUpdateAndReject(AcceptCase):
    def test_update_adds_pr_and_left_and_marks_done(self):
        self.confirmed()
        name = "orders.schema"
        found = self.ok("task", "update", name, "--pr", URL, "--left", "one", "--left", "two")
        self.assertEqual((found["project"], found["task_id"], found["prs"]), ("orders", name, [URL]))
        shown = [(item["id"], item["text"], item["done_at"]) for item in found["left"]]
        self.assertEqual(shown, [("L1", "one", None), ("L2", "two", None)])
        found = self.ok("task", "update", name, "--done", "L1", "--left", "three", "--pr", URL)
        self.assertEqual([item["id"] for item in found["left"]], ["L1", "L2", "L3"])
        self.assertEqual([bool(item["done_at"]) for item in found["left"]], [True, False, False])
        self.assertEqual(found["prs"], [URL])
        shown_task = self.ok("project", "show")["tasks"][0]
        self.assertEqual((shown_task["prs"], shown_task["left"]), (found["prs"], found["left"]))
        for argv, said in (
            ([name], "nothing to change"),
            ([name, "--done", "L9"], "no such leftover work: L9"),
            ([name, "--pr", "example.com/1"], "http or https"),
            ([name, "--pr", "https://example.com/a b"], "http or https"),
            ([name, "--left", "one\ntwo"], "one line"),
            (["orders.gone", "--left", "x"], "no task"),
            (["--left", "x"], "runs no Project's task"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused("task", "update", *argv))
        root = self.worktree("one")
        self.begin(root, name)
        self.assertEqual(len(self.ok("task", "update", "--left", "four")["left"]), 4)

    def test_reject_frees_slot_then_reconfirm_starts(self):
        self.confirmed(changed("max_parallel: 2", "max_parallel: 1", APART))
        one, two = self.worktree("one"), self.worktree("two")
        self.begin(one, "orders.schema")
        self.assertIn("a note in the human's own words", self.refused("task", "reject"))
        found = self.ok("task", "reject", "--note", NOTE)
        self.assertEqual((found["task_id"], found["state"]), ("orders.schema", "rejected"))
        self.assertEqual((self.registered(), self.states()["orders.schema"]), ({}, "rejected"))
        self.assertIn("rejected already", self.refused("task", "reject", "orders.schema", "--note", NOTE))
        self.begin(two, "orders.report")
        self.rejected(two)
        self.ok("task", "confirm", "orders.schema", "--note", NOTE)
        # Within the second of the reject, or not: the decision names the run it ended.
        self.assertEqual(self.states()["orders.schema"], "ready")
        self.assertEqual(self.begin(one, "orders.schema")["workflow"], "orders.schema-2")
        self.assertEqual(self.states()["orders.schema"], "running")
        err = self.refused("task", "accept", "--note", NOTE, "--workflow", "orders.schema-1")
        self.assertIn("is not the one orders.schema runs in now", err)
        self.accepted(one, {"new.txt": "new\n"})
        self.assertIn("accepted already", self.refused("task", "reject", "orders.schema", "--note", NOTE))

    def test_reject_removes_the_entry_of_the_run_it_ended_under_the_lock(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.begin(one, "orders.schema")
        home_state.add_worktree(self.store, two, "orders", "schema", "orders.schema-9", "two")
        place, real, held = project_store.locate(self.project), home_state.remove_worktree, []

        def remove(store: home_state.Store, root: str) -> bool:
            try:
                with project_store.locked(place, "orders"):
                    held.append(False)
            except project_store.ProjectBusy:
                held.append(True)
            return real(store, root)

        with mock.patch.object(home_state, "remove_worktree", remove):
            self.rejected(one)
        self.assertEqual(held, [True], "nobody can start the task again before its entry is gone")
        self.assertEqual(self.registered(), {"two": "orders.schema-9"})

    def test_update_and_show_keep_lists_edited_by_hand(self):
        self.confirmed()
        prs, left = self.edited_lists()
        shown = self.ok("project", "show")["tasks"][0]
        self.assertEqual((shown["prs"], len(shown["left"])), ([URL], 3))
        argv = ["--pr", URL + "1", "--done", "L4", "--left", "new"]
        found = self.ok("task", "update", "orders.schema", *argv)
        self.assertEqual(found["prs"], [URL, URL + "1"])
        task = self.record()["tasks"]["schema"]
        self.assertEqual(task["prs"], [*prs, URL + "1"])
        self.assertEqual(task["left"][:4], left[:4])
        self.assertTrue(task["left"][4]["done_at"])
        self.assertEqual([item["text"] for item in task["left"][4:]], ["kept", "new"])
        self.assertEqual(run_cli("project", "show")[0], 0)
        # A value where the list itself belongs is kept as its item.
        data = self.record()
        data["tasks"]["schema"].update(prs=URL, left=left[4])
        ws.write_json(os.path.join(self.projects, "orders", "project.json"), data)
        self.ok("task", "update", "orders.schema", "--pr", URL + "1", "--done", "L4")
        task = self.record()["tasks"]["schema"]
        self.assertEqual((task["prs"], len(task["left"])), ([URL, URL + "1"], 1))
        self.assertTrue(task["left"][0]["done_at"])

    def test_reject_is_a_human_gate(self):
        self.confirmed()
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        argv = ["task", "reject", "--note"]
        secret = "ghp_" + "a1B2" * 9
        err = self.refused(*argv, secret)
        self.assertIn("secret", err)
        self.assertNotIn(secret, err)
        self.assertIn("one line", self.refused(*argv, "one\ntwo"))
        with home_state.holding_live(self.store, "implement", "w", root, os.path.join(root, ".ai")):
            self.assertIn("a role run is live", self.refused(*argv, NOTE))
        self.set_env("DEV_ORCHESTRA2_DELEGATED", "1")
        self.assertIn("launched role", self.refused(*argv, NOTE))
        self.assertEqual((self.registered(), self.decided()), ({"one": "orders.schema-1"}, []))

    def test_an_entry_that_could_not_be_removed_is_a_warning_and_holds_no_slot(self):
        self.confirmed(changed("max_parallel: 2", "max_parallel: 1", APART))
        one, two, three = self.worktree("one"), self.worktree("two"), self.worktree("three")

        def ended(command: str) -> None:
            with mock.patch.object(home_state, "remove_worktree", side_effect=OSError("held open")):
                code, out, err = run_cli("task", command, "--note", NOTE)
            self.assertEqual(code, 0, out + err)
            self.assertIn("still registered for it (held open)", err)

        self.reviewed(one, {"new.txt": "new\n"})
        ended("accept")
        self.assertEqual([item["kind"] for item in self.decided()], ["accept"])
        self.begin(two, "orders.report")
        ended("reject")
        self.assertEqual(self.registered(), {"one": "orders.schema-1", "two": "orders.report-1"})
        # Confirming the task again does not bring back the run that was rejected.
        self.ok("task", "confirm", "orders.report", "--note", NOTE)
        self.assertEqual(self.begin(three, "orders.report")["workflow"], "orders.report-2")
        self.assertEqual(self.registered(), {"one": "orders.schema-1", "three": "orders.report-2"})
        os.chdir(one)
        self.ok("start", "--request", self.request_file)
        self.assertEqual(self.registered(), {"three": "orders.report-2"})


@unittest.skipUnless(has_git(), "needs git")
class TestMerged(AcceptCase):
    def cached(self, task: str = "orders.schema") -> Any:
        return metrics.read_cache(self.store, task)

    def test_merged_before_accept(self):
        self.confirmed()
        root = self.worktree("one")
        self.reviewed(root, {"new.txt": "new\n"})
        self.commit(root)
        self.merge("one")
        self.assertEqual(self.accept_task()["state"], "merged")
        found = self.ok("project", "show")
        self.assertEqual((found["counts"]["merged"], found["counts"]["accepted"]), (1, 0))

    def test_merged_after_worktree_deleted(self):
        self.confirmed()
        root = self.worktree("one")
        self.accepted(root, {"new.txt": "new\n"})
        os.chdir(self.project)
        self.git("worktree", "remove", "--force", root)
        self.assertEqual(self.states()["orders.schema"], "accepted")
        self.merge("one")
        task = self.ok("project", "show")["tasks"][0]
        self.assertEqual((task["state"], task["worktree_exists"]), ("merged", False))
        self.assertEqual(task["merged"]["sha"], self.at(self.project, "rev-parse", "one"))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_merged_after_parallel_edit(self):
        self.confirmed(APART)
        one, two = self.worktree("one"), self.worktree("two")
        self.accepted(one, {"shared.txt": self.shared(l2="one")})
        self.accepted(two, {"shared.txt": self.shared(l10="two")}, "report")
        os.chdir(self.project)
        self.merge("one")
        self.merge("two")
        both = {"orders.schema": "merged", "orders.report": "merged"}
        self.assertEqual(self.states(), both)
        self.assertEqual(present(self.cached("orders.report"))["tree"], self.decided("report")[0]["tree"])
        with mock.patch.object(containment, "carried_by") as searched:
            self.assertEqual(self.states(), both)
        searched.assert_not_called()

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_old_git_falls_back_to_carrier(self):
        self.confirmed(APART)
        one, two = self.worktree("one"), self.worktree("two")
        self.accepted(one, {"shared.txt": self.shared(l2="one")})
        self.accepted(two, {"shared.txt": self.shared(l10="two")}, "report")
        os.chdir(self.project)
        self.merge("one")
        self.merge("two")
        with mock.patch.object(ws, "git", side_effect=old_git):
            self.assertEqual(self.states(), {"orders.schema": "merged", "orders.report": "accepted"})
        self.assertEqual(self.states()["orders.report"], "merged")

    def test_merged_survives_lost_tree(self):
        self.confirmed()
        root = self.worktree("one")
        self.accepted(root, {"new.txt": "new\n"})
        os.chdir(self.project)
        self.merge("one")
        # Main moves on, so that no commit asked about needs the tree that is lost.
        self.on_main({"later.txt": "later\n"})
        self.assertEqual(self.states()["orders.schema"], "merged")
        self.lose(self.decided()[0]["tree"])
        self.assertEqual(self.states()["orders.schema"], "merged")
        # Without the finding it is not known any more, and the command still answers.
        os.remove(self.store.task_path("orders.schema"))
        task = self.ok("project", "show")["tasks"][0]
        self.assertEqual((task["state"], task["reason"]), ("accepted", metrics.NO_TREE))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_what_main_lacks_or_dropped_is_not_merged(self):
        self.confirmed()
        root = self.worktree("one")
        edits = {"l2": "task", "l7": "task too"}
        self.accepted(root, {"new.txt": "new\n", "shared.txt": self.shared(**edits)})
        os.chdir(self.project)
        base = self.at(self.project, "rev-parse", "HEAD")

        def clash() -> None:
            self.on_main({"shared.txt": self.shared(l2="theirs")})

        def dropped() -> None:
            clash()
            self.merge("one", "-X", "ours")

        def one_pull_request_of_two() -> None:
            self.on_main({"new.txt": "new\n"})

        def half_of_a_file() -> None:
            self.on_main({"new.txt": "new\n", "shared.txt": self.shared(l2="task", l11="other")})

        for change in (clash, dropped, one_pull_request_of_two, half_of_a_file):
            with self.subTest(main=change.__name__):
                self.git("reset", "-q", "--hard", base)
                change()
                with mock.patch.object(
                    containment, "_merged_tree", wraps=containment._merged_tree
                ) as merged_tree:
                    self.assertEqual(self.states()["orders.schema"], "accepted")
                merged_tree.assert_called()
                self.assertIsNone(self.cached())
        self.git("reset", "-q", "--hard", base)
        half_of_a_file()
        self.on_main({"shared.txt": self.shared(l11="other", **edits)})
        self.assertEqual(self.states()["orders.schema"], "merged")

    def test_a_search_cut_before_it_found_anything_is_said(self):
        self.confirmed()
        self.accepted(self.worktree("one"), {"shared.txt": self.shared(l2="task")})
        os.chdir(self.project)
        for text in ("one", "two"):
            self.on_main({"shared.txt": self.shared(l10=text)})

        def shown() -> Any:
            task = self.ok("project", "show")["tasks"][0]
            return task["state"], task["reason"], task["merged"]

        self.assertEqual(shown(), ("accepted", "", None))
        # The search for the exact content says nothing here, so that the reason is the second one's.
        with (
            mock.patch.object(metrics, "CARRIER_LIMIT", 1),
            mock.patch.object(metrics, "carrier", return_value=(None, 0)),
        ):
            self.assertEqual(shown(), ("accepted", metrics.NOT_FOUND_WITHIN % 1, None))

    def test_an_edited_accept_decision_is_refused(self):
        self.confirmed()
        self.accepted(self.worktree("one"), {"new.txt": "new\n"})
        data = self.record()
        data["tasks"]["schema"]["decisions"][-1]["summary"] = "Something else."
        ws.write_json(os.path.join(self.projects, "orders", "project.json"), data)
        self.assertIn("was edited", self.refused("project", "show"))


if __name__ == "__main__":
    unittest.main()
