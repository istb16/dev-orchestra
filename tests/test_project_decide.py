"""What the human-decision commands decide before they write (#437)."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from typing import Any, Dict, Optional
from unittest import mock

from helpers import IsolatedCase, has_git, make_dir_link, remove_link
from test_project_state import T1, T2, T3, decision, entry, one, project, record, state, task, view

from orchestrator import acceptance
from orchestrator import config as config_mod
from orchestrator import project_decide as decide
from orchestrator import project_state as ps
from orchestrator import project_store as store
from orchestrator import workflow as workflow_mod
from orchestrator import workspace as ws

#: A day before ``T1``.
T0 = "2026-11-30T00:00:00Z"
#: Leaves a key out of an entry.
_DROP = object()

#: A record per stored state, as ``test_project_state`` builds them.
RECORDS = {
    "draft": record(),
    "ready": record(decision("confirmed")),
    "running": record(decision("confirmed"), entry()),
    "awaiting-acceptance": record(decision("confirmed"), entry(reported_at=T3)),
    "done": record(decision("accepted")),
    "rejected": record(decision("rejected")),
    "on-hold": record(decision("held")),
}

#: Which commands each stored state takes, as #437 lays them out.
TABLE = {
    "draft": {"confirm", "reject"},
    "ready": {"reject", "hold"},
    "running": {"hold"},
    "awaiting-acceptance": {"accept", "reject", "send-back", "hold"},
    "done": set(),
    "rejected": {"resume"},
    "on-hold": {"reject", "resume"},
}


def derived(rec: Dict[str, Any], views: Optional[Dict[str, Any]] = None, verdicts=None) -> ps.TaskView:
    return one(ps.derive(project(task("t")), state(t=rec), views or {}, verdicts))


class TestTransitions(unittest.TestCase):
    def test_every_pair(self):
        for stored, rec in RECORDS.items():
            the_task = derived(rec)
            self.assertEqual(the_task.state, stored)
            for command in decide.COMMANDS:
                with self.subTest(state=stored, command=command):
                    verdict = decide.transition_verdict(command, the_task, rec)
                    self.assertEqual(verdict.ok, command in TABLE[stored])
                    if verdict.ok:
                        continue
                    self.assertEqual(verdict.code, 2)
                    self.assertIn("task t is %s" % stored, verdict.message)
                    if command == "reject" and stored == "running":
                        continue
                    allowed = decide.allowed_from(stored)
                    self.assertEqual(set(allowed), TABLE[stored])
                    for name in allowed:
                        self.assertIn(name, verdict.message)
                    if not allowed:
                        self.assertIn("no decision moves it", verdict.message)

    def test_the_table_matches(self):
        for command in decide.COMMANDS:
            with self.subTest(command=command):
                self.assertEqual(
                    {stored for stored, commands in TABLE.items() if command in commands},
                    set(decide.FROM[command]),
                )

    def test_reject_from_running(self):
        rec = RECORDS["running"]
        message = decide.transition_verdict("reject", derived(rec), rec).message
        self.assertIn("report it (project task report t)", message)
        self.assertIn("hold it", message)
        fresh = record(decision("sent-back", T3), entry(started=T1, reported_at=T2))
        the_task = derived(fresh)
        self.assertEqual(the_task.state, "running")
        message = decide.transition_verdict("reject", the_task, fresh).message
        self.assertIn("start it (project task start t)", message)
        self.assertIn("hold it", message)
        self.assertNotIn("report it", message)

    def test_derived_states_count_as_their_stored_state(self):
        running = RECORDS["running"]
        busy = view(in_flight=["x"], stalled=["x"])
        cases = {
            "waiting-for-answer": ({"p.t-1": view(pending=True)}, None),
            "awaiting-report": ({"p.t-1": view()}, {"p.t-1": ps.STOP_AND_REPORT}),
            "no-activity": ({"p.t-1": busy}, None),
        }
        for shown, (views, verdicts) in cases.items():
            the_task = derived(running, views, verdicts)
            self.assertEqual((the_task.state, the_task.shown), ("running", shown))
            for command in decide.COMMANDS:
                with self.subTest(shown=shown, command=command):
                    self.assertEqual(
                        decide.transition_verdict(command, the_task, running).ok, command in TABLE["running"]
                    )
        blocked = one(ps.derive(project(task("t", ["d"]), task("d")), state(t=RECORDS["ready"]), {}))
        self.assertEqual((blocked.state, blocked.shown), ("ready", "blocked"))
        for command in decide.COMMANDS:
            with self.subTest(shown="blocked", command=command):
                self.assertEqual(
                    decide.transition_verdict(command, blocked, RECORDS["ready"]).ok,
                    command in TABLE["ready"],
                )

    def test_an_ignored_decision_reads_as_draft(self):
        rec = record(decision("approved"))
        the_task = derived(rec)
        self.assertEqual(the_task.state, "draft")
        self.assertTrue(decide.transition_verdict("confirm", the_task, rec).ok)


class TestToState(unittest.TestCase):
    def test_a_link_in_the_same_second(self):
        current = entry(started=T2)
        for command in ("confirm", "resume"):
            with self.subTest(command=command):
                same = {"kind": decide.COMMANDS[command], "at": T2}
                self.assertIn(
                    "run the command again in a second", decide.to_state_problem(command, same, current, "t")
                )
                later = {"kind": decide.COMMANDS[command], "at": T3}
                self.assertEqual(decide.to_state_problem(command, later, current, "t"), "")

    def test_a_send_back_in_the_second_of_the_report(self):
        current = entry(started=T1, reported_at=T2)
        self.assertEqual(
            decide.to_state_problem("send-back", {"kind": "sent-back", "at": T2}, current, "t"), ""
        )

    def test_the_others_always_land(self):
        current = entry(started=T2, reported_at=T2)
        for command in ("accept", "reject", "hold"):
            with self.subTest(command=command):
                self.assertEqual(
                    decide.to_state_problem(
                        command, {"kind": decide.COMMANDS[command], "at": T2}, current, "t"
                    ),
                    "",
                )


class TestClock(unittest.TestCase):
    def test_equal_times_go(self):
        self.assertIsNone(decide.clock_verdict(decision("confirmed", T2), None, T2))
        self.assertIsNone(decide.clock_verdict(decision("confirmed", T1), entry(reported_at=T2), T2))

    def test_earlier_is_refused(self):
        earlier = "2026-12-01T23:59:59Z"
        verdict = decide.clock_verdict(decision("confirmed", T2), None, earlier)
        self.assertIsNotNone(verdict)
        assert verdict is not None
        self.assertEqual(verdict.code, 2)
        self.assertIn("check the clock", verdict.message)
        verdict = decide.clock_verdict(decision("confirmed", T0), entry(started=T0, reported_at=T2), earlier)
        assert verdict is not None
        self.assertEqual(verdict.code, 2)
        self.assertIn("is reported at %s" % T2, verdict.message)

    def test_a_link_later_than_now_is_a_clock_problem(self):
        """Not "the same second": the clock went back after the workflow was linked."""
        earlier = "2026-12-01T23:59:59Z"
        verdict = decide.clock_verdict(decision("confirmed", T0), entry(started=T2), earlier)
        assert verdict is not None
        self.assertEqual(verdict.code, 2)
        self.assertEqual(
            verdict.message,
            "workflow p.t-1 is linked at %s, later than now; check the clock and try again after %s"
            % (T2, T2),
        )
        self.assertNotIn("same second", verdict.message)
        self.assertIsNone(decide.clock_verdict(decision("confirmed", T0), entry(started="later"), earlier))

    def test_a_link_in_the_same_second_as_now_is_allowed(self):
        self.assertIsNone(decide.clock_verdict(decision("confirmed", T0), entry(started=T2), T2))

    def test_a_malformed_report_time_is_passed_over(self):
        self.assertIsNone(decide.clock_verdict(None, entry(started=T0, reported_at="later"), T1))


class TestNotes(unittest.TestCase):
    def test_required(self):
        for note in (None, ""):
            with self.subTest(note=note):
                self.assertIn("a note is required", decide.note_problem(note, required=True))
                self.assertEqual(decide.note_problem(note, required=False), "")

    def test_refusals(self):
        cases = {
            "a\nb": "one line",
            "a\rb": "one line",
            "a\x1bb": "control character",
            "a\x85b": "control character",
        }
        for code in (0x202E, 0x2066, 0x2028, 0x200F):
            cases["a%sb" % chr(code)] = "control character"
        for note, fragment in cases.items():
            with self.subTest(note=repr(note)):
                self.assertIn(fragment, decide.note_problem(note, required=False))
        self.assertIn("not text", decide.note_problem(5, required=False))

    def test_length(self):
        self.assertEqual(decide.note_problem("x" * 2000, required=True), "")
        self.assertIn("longer than 2000", decide.note_problem("x" * 2001, required=True))
        secret = "sk-" + "a" * 40
        shortened = secret + "x" * (2001 - len(secret))
        self.assertLess(len(ws.redact(shortened)), 2001)
        self.assertIn("longer than 2000", decide.note_problem(shortened, required=True))

    def test_stored_redacted(self):
        secret = "sk-" + "a" * 40
        stored = decide.stored_note("used " + secret)
        assert stored is not None
        self.assertIn("[redacted]", stored)
        self.assertNotIn(secret, stored)
        self.assertLess(len(stored), len("used " + secret))
        self.assertIsNone(decide.stored_note(""))
        self.assertIsNone(decide.stored_note(None))


class TestBy(unittest.TestCase):
    def test_each_session_variable(self):
        for name in workflow_mod.SESSION_ENV:
            with self.subTest(name=name):
                self.assertEqual(decide.decided_by({name: "abc"}), "model")
                self.assertEqual(decide.decided_by({name: ""}), "human")
        self.assertEqual(decide.decided_by({}), "human")
        self.assertEqual(decide.decided_by({"OTHER": "x"}), "human")


class TestHistory(unittest.TestCase):
    HASH = "a" * 64
    TREE = "b" * 40

    def good(self, **change: Any) -> Dict[str, Any]:
        base = {
            "kind": "confirmed",
            "at": T1,
            "by": "human",
            "note": None,
            "task_hash": self.HASH,
            "workflow": None,
        }
        base.update(change)
        return {key: value for key, value in base.items() if value is not _DROP}

    def test_entries(self):
        made = decide.history_entry("accept", T1, "human", None, self.TREE, "p.t-1")
        self.assertEqual(
            made,
            {
                "kind": "accepted",
                "at": T1,
                "by": "human",
                "note": None,
                "tree": self.TREE,
                "workflow": "p.t-1",
            },
        )
        self.assertEqual(decide.history_problem(made), "")
        made = decide.history_entry("hold", T1, "model", "wait", self.HASH, None)
        self.assertEqual(made["task_hash"], self.HASH)
        self.assertNotIn("tree", made)
        self.assertEqual(decide.history_problem(made), "")

    def test_accepts(self):
        for entry_ in (
            self.good(),
            self.good(note="why", by="model", workflow="issue-436"),
            self.good(kind="sent-back", task_hash=_DROP, tree=None),
            self.good(kind="accepted", task_hash=_DROP, tree=self.TREE),
        ):
            with self.subTest(entry=entry_):
                self.assertEqual(decide.history_problem(entry_), "")

    def test_refuses(self):
        for entry_ in (
            "x",
            self.good(kind="approved"),
            self.good(at="yesterday"),
            self.good(by="someone"),
            self.good(by=_DROP),
            self.good(note="a\nb"),
            self.good(note="x" * 2001),
            self.good(note=5),
            self.good(task_hash=_DROP),
            self.good(tree=self.TREE),
            self.good(task_hash="A" * 64),
            self.good(task_hash="a" * 63),
            self.good(kind="accepted", task_hash=_DROP, tree=None),
            self.good(kind="accepted", task_hash=_DROP, tree="xyz"),
            self.good(workflow="../x"),
        ):
            with self.subTest(entry=entry_):
                self.assertTrue(decide.history_problem(entry_))


class TestLastReport(unittest.TestCase):
    def test_the_current_workflows(self):
        rec = record(
            decision("sent-back"),
            entry(1, current=False, reported_at=T2),
            entry(2, started=T3, reported_at=T3),
        )
        rec["results"] = [
            {"workflow": "p.t-1", "tree": "1" * 40},
            {"workflow": "p.t-2", "tree": "2" * 40},
            {"workflow": "p.t-1", "tree": "3" * 40},
        ]
        found = decide.last_report(rec, "p.t-2")
        assert found is not None
        self.assertEqual(found["tree"], "2" * 40)
        self.assertIsNone(decide.last_report(rec, "p.t-9"))
        self.assertIsNone(decide.last_report({"results": "x"}, "p.t-1"))


class TestSendBackView(unittest.TestCase):
    def test_values(self):
        shown, notes = decide.send_back_view({"kind": "sent-back", "at": T1, "by": "human", "note": "fix it"})
        self.assertEqual((shown, notes), ({"note": "fix it", "at": T1, "by": "human"}, []))
        for bad in ("a%sb" % chr(0x202E), "x" * 5000, 5, ["x"]):
            with self.subTest(note=repr(bad)[:20]):
                shown, notes = decide.send_back_view({"kind": "sent-back", "at": T1, "note": bad})
                self.assertIsNone(shown["note"])
                self.assertEqual(len(notes), 1)
        shown, notes = decide.send_back_view({"kind": "sent-back", "at": T1, "by": "root"})
        self.assertEqual((shown["note"], shown["by"], notes), (None, None, []))


class TestDependents(unittest.TestCase):
    def test_listed_by_id(self):
        the_project = project(task("t"), task("b", ["t"]), task("a", ["t", "z"]), task("c"))
        views = ps.derive(
            the_project,
            state(
                t=record(decision("accepted")),
                a=record(decision("confirmed")),
                b=record(decision("confirmed")),
            ),
            {},
        )
        self.assertEqual(
            decide.dependents(views, "t"),
            [
                {"task": "a", "shown": "blocked", "startable": False},
                {"task": "b", "shown": "ready", "startable": True},
            ],
        )
        self.assertEqual(decide.dependents(views, "c"), [])


# --------------------------------------------------------------------------- accept, in a git repository


@unittest.skipUnless(has_git(), "git is required")
class _GitCase(IsolatedCase):
    WF = "p.t-1"

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "print('hi')\n")
        self.commit_all("first")

    def loaded(self) -> config_mod.LoadedConfig:
        return config_mod.load(self.project, validate_result=False)

    def paths(self) -> store.Paths:
        return store.locate(self.loaded())

    def root(self) -> str:
        return self.loaded().root

    def tree(self) -> str:
        ws.ensure_ignore(self.paths().workspace)
        found = acceptance.working_tree(self.root())
        self.assertTrue(found)
        return found

    def put_state(self, content: Any, wf_id: str = WF) -> str:
        path = os.path.join(self.paths().workspace, "workflows", wf_id, "state.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content if isinstance(content, str) else json.dumps(content))
        return path

    def accepted(self, tree: str, note: Optional[str] = "ok") -> None:
        self.put_state({acceptance.STAGE: {"tree": tree, "note": note}})

    def reported(self, tree: Any = None, **result: Any) -> Dict[str, Any]:
        rec = record(decision("confirmed"), entry(reported_at=T3))
        if tree is not _DROP:
            result["tree"] = tree
        rec["results"] = [dict({"workflow": self.WF}, **result)]
        return rec

    def verdict(self, rec: Dict[str, Any], listed=(WF,)):
        return decide.accept_verdict(self.paths(), self.root(), set(listed), derived(rec), rec, "p")


class TestAcceptVerdict(_GitCase):
    def test_all_equal(self):
        tree = self.tree()
        self.accepted(tree)
        verdict, found, wf_id, notes = self.verdict(self.reported(tree))
        self.assertTrue(verdict.ok, verdict.message)
        self.assertEqual((found, wf_id, notes), (tree, self.WF, []))

    def test_no_note_is_a_note(self):
        tree = self.tree()
        self.accepted(tree, note=None)
        verdict, _, _, notes = self.verdict(self.reported(tree))
        self.assertTrue(verdict.ok)
        self.assertTrue(any("has no note" in note for note in notes))

    def test_no_record_exits_8(self):
        tree = self.tree()
        for name, content in (
            ("no state.json", None),
            ("no record", {"runs": []}),
            ("a bad tree", {acceptance.STAGE: {"tree": "xyz"}}),
        ):
            with self.subTest(case=name):
                if content is not None:
                    self.put_state(content)
                verdict = self.verdict(self.reported(tree))[0]
                self.assertEqual(verdict.code, 8)
                self.assertIn(
                    'run dev-orchestra --workflow p.t-1 workflow accept --note "...", '
                    "then project task accept t --project p",
                    verdict.message,
                )

    def test_a_workflow_not_there_to_read_exits_2(self):
        tree = self.tree()
        verdict = self.verdict(self.reported(tree), listed=())[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("is not in the workspace", verdict.message)
        for name, content in (("unreadable", "{"), ("not a mapping", "[]")):
            with self.subTest(case=name):
                self.put_state(content)
                verdict = self.verdict(self.reported(tree))[0]
                self.assertEqual(verdict.code, 2)
                self.assertIn("state.json of workflow p.t-1", verdict.message)

    def test_a_linked_workflow_exits_2(self):
        tree = self.tree()
        link = os.path.join(self.paths().workspace, "workflows", self.WF)
        target = os.path.join(self.tmp, "elsewhere")
        os.makedirs(target)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        verdict = self.verdict(self.reported(tree))[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("reached through a link", verdict.message)

    def test_a_report_without_a_valid_tree_asks_for_a_send_back(self):
        self.accepted(self.tree())
        for name, rec in (("missing", self.reported(_DROP)), ("malformed", self.reported("xyz"))):
            with self.subTest(case=name):
                verdict = self.verdict(rec)[0]
                self.assertEqual(verdict.code, 2)
                self.assertIn("project task send-back t --project p", verdict.message)
        no_result = record(decision("confirmed"), entry(reported_at=T3))
        self.assertEqual(self.verdict(no_result)[0].code, 2)

    def test_git_failures(self):
        tree = self.tree()
        self.accepted(tree)
        with mock.patch.object(acceptance, "working_tree", return_value=""):
            verdict = self.verdict(self.reported(tree))[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("git could not read the working tree", verdict.message)
        with mock.patch.object(acceptance, "dirty_submodules", return_value=None):
            verdict = self.verdict(self.reported(tree))[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("not accepting task t: git could not check the submodules", verdict.message)
        with mock.patch.object(acceptance, "dirty_submodules", return_value=["sub"]):
            verdict = self.verdict(self.reported(tree))[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("uncommitted changes inside submodule(s): sub; commit them first", verdict.message)

    def test_the_record_is_of_another_tree(self):
        tree = self.tree()
        self.accepted("c" * 40)
        verdict = self.verdict(self.reported(tree))[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("workflow accept", verdict.message)
        self.assertIn("is of tree " + "c" * 40, verdict.message)

    def test_the_working_tree_changed_after_the_report(self):
        tree = self.tree()
        self.accepted(tree)
        self.write("app.py", "changed\n")
        verdict = self.verdict(self.reported(tree))[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("differs from the tree reported in: app.py", verdict.message)
        self.assertNotIn("git stash", verdict.message)
        self.assertNotIn("definition files", verdict.message)

    def test_the_restore_it_names_keeps_what_was_reported_uncommitted(self):
        self.write("app.py", "reported\n")
        self.write("new.py", "reported, never added\n")
        tree = self.tree()
        self.accepted(tree)
        rec = self.reported(tree)
        self.write("app.py", "changed since\n")
        self.write("new.py", "changed since\n")
        verdict = self.verdict(rec)[0]
        self.assertEqual(verdict.code, 2)
        named = "git restore --source=%s --worktree -- <path>" % tree
        self.assertIn(named, verdict.message)
        # What the command does for each file: the content that tree holds.
        for name in ("app.py", "new.py"):
            held = subprocess.run(
                ["git", "show", "%s:%s" % (tree, name)], cwd=self.root(), check=True, capture_output=True
            )
            self.write(name, held.stdout.decode("utf-8"))
        self.assertTrue(self.verdict(rec)[0].ok)

    def test_a_definition_file_edited_after_the_report(self):
        self.write(".dev-orchestra.yaml", "version: 1\nprojects:\n  dir: defs\n")
        self.write("defs/p/project.md", "x\n")
        self.commit_all("defs")
        tree = self.tree()
        self.accepted(tree)
        self.write("defs/p/tasks/x.md", "new\n")
        verdict = self.verdict(self.reported(tree))[0]
        self.assertEqual(verdict.code, 2)
        self.assertIn("Project definition files edited after the report: defs/p/tasks/x.md", verdict.message)
        self.assertNotIn("differs from the tree reported in", verdict.message)


class TestRecheck(_GitCase):
    def test_nothing_changed(self):
        tree = self.tree()
        self.accepted(tree)
        self.assertEqual(decide.recheck_accept(self.root(), self.paths(), self.WF, tree), "")

    def test_each_change(self):
        tree = self.tree()
        self.accepted(tree)
        with mock.patch.object(decide, "_tree_in_lock", return_value="d" * 40):
            reason = decide.recheck_accept(self.root(), self.paths(), self.WF, tree)
        self.assertTrue(reason.startswith("changed while accepting:"))
        self.assertIn("working tree", reason)
        with mock.patch.object(acceptance, "dirty_submodules", return_value=["sub"]):
            reason = decide.recheck_accept(self.root(), self.paths(), self.WF, tree)
        self.assertTrue(reason.startswith("changed while accepting:"))
        self.assertIn("submodule(s): sub", reason)
        with mock.patch.object(acceptance, "dirty_submodules", return_value=None):
            reason = decide.recheck_accept(self.root(), self.paths(), self.WF, tree)
        self.assertIn("could not check the submodules", reason)
        self.put_state({"runs": []})
        reason = decide.recheck_accept(self.root(), self.paths(), self.WF, tree)
        self.assertTrue(reason.startswith("changed while accepting:"))
        self.assertIn("acceptance of workflow p.t-1", reason)


if __name__ == "__main__":
    unittest.main()
