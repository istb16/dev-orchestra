"""The records journal, its head and ``verify`` (T3 plan, sections 1-2; P3, P3c, P9a-P9e, N2, N2b, N9, N11).

Library level: the journal is driven through ``records`` and the write hook
on ``ws._atomic_write``, in a throwaway repository; the commands that wire
them (T3 PR 1, part B) are tested with the commands.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import SCRIPTS_DIR, IsolatedCase, has_git

from orchestra import records
from orchestra import workspace as ws

WORKFLOW = "t3-records"


class _Kill(BaseException):
    """A process killed at a commit step: nothing after it runs."""


def _short_wait() -> contextlib.ExitStack:
    """The records lock's wait, short enough for a test."""
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch.object(records, "LOCK_TIMEOUT", 0.1))
    stack.enter_context(mock.patch.object(records, "LOCK_MAX_WAIT", 0.2))
    return stack


#: Run in a child: hold the records lock of the head ``argv[2]`` until killed.
_HOLD = textwrap.dedent(
    """
    import sys, time
    sys.path.insert(0, sys.argv[1])
    from orchestra import workspace as ws
    with ws.owned_lock(sys.argv[2]) as lock:
        assert lock.acquired
        print("held", flush=True)
        time.sleep(600)
    """
)


class RecordsCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.workspace = ws.Workspace(self.project, workflow=WORKFLOW).ensure()
        records.install()
        self.addCleanup(records.uninstall)
        self.addCleanup(records._late.clear)
        self.addCleanup(setattr, records, "_fault", None)

    # -- helpers ---------------------------------------------------------

    def path(self, name: str) -> str:
        return os.path.join(self.workspace.dir, *name.split("/"))

    def read_bytes(self, path: str) -> Optional[bytes]:
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def hand_write(self, name: str, text: str) -> None:
        """An edit made by hand: not through ``ws``, so the hook never sees it."""
        with open(self.path(name), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def nodes(self) -> List[Dict[str, Any]]:
        data = self.read_bytes(self.workspace.chain_path) or b""
        return [json.loads(line) for line in data.decode("utf-8").splitlines() if line]

    def head(self) -> Dict[str, Any]:
        return json.loads(self.read_bytes(records.head_path(self.workspace)) or b"{}")

    def lines(self, name: str) -> List[Dict[str, Any]]:
        data = self.read_bytes(self.path(name)) or b""
        return [json.loads(line) for line in data.decode("utf-8").splitlines() if line]

    def interventions(self) -> List[Dict[str, Any]]:
        return self.lines(ws.INTERVENTIONS_FILE)

    def write_next(self, label: str) -> None:
        with records.locked(self.workspace) as held:
            held.commit(
                next_record=lambda seq, prev: {"schema": 1, "seq": seq, "prev_hash": prev, "label": label}
            )

    def approve(self, note: str) -> None:
        records.append(self.workspace, ws.APPROVALS_FILE, {"schema": 1, "gate": "accept", "note": note})


class TestJournalAdvances(RecordsCase):
    def test_next_json_and_tracked_writes_advance_the_journal(self):
        """P9a: ``next.json`` and tracked writes with no intervention advance the journal."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        self.workspace.record_event("architect", "ok")
        self.write_next("after design")
        nodes = self.nodes()
        self.assertEqual(nodes[0]["op"], "segment")
        self.assertEqual(
            [(n["op"], n["file"]) for n in nodes[1:]],
            [("replace", "plan.md"), ("replace", "state.json"), ("replace", "next.json")],
        )
        head = self.head()
        self.assertEqual(head["seq"], nodes[-1]["seq"])
        self.assertIsNone(head["open"])
        self.assertEqual(os.path.realpath(head["dir"]), os.path.realpath(self.workspace.dir))
        nxt = ws.read_json(self.workspace.next_path)
        self.assertEqual(nxt["seq"], nodes[-1]["seq"])
        self.assertEqual(nxt["prev_hash"], nodes[-1]["prev_hash"])
        artifacts = ws.read_json(self.workspace.artifacts_path)
        self.assertEqual(artifacts["seq"], nodes[-1]["seq"])
        self.assertEqual(artifacts["artifacts"]["plan.md"]["sha256"], records.sha256_text("# plan v1\n"))
        found = records.verify(self.workspace)
        self.assertTrue(found.clean)
        self.assertEqual(self.interventions(), [])

    def test_untracked_files_are_written_without_a_node(self):
        os.makedirs(self.path("jobs"), exist_ok=True)
        ws.write_json(self.path("jobs/j1.json"), {"id": "j1"})
        ws.write_text(self.path("execution/test.log"), "log")
        ws.write_text(self.path("x.activity"), "a")
        self.assertEqual(self.nodes(), [])
        self.assertFalse(os.path.lexists(records.head_path(self.workspace)))

    def test_the_cli_s_own_rewrites_are_no_edit(self):
        """N2: a plan revision, triage-like rewrites and events: 0 ``artifact-edit``."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        records.verify(self.workspace)
        ws.write_text(self.workspace.plan_path, "# plan v2\n")
        report = os.path.join(self.workspace.reviews_dir, "consolidated.json")
        ws.write_json(report, {"findings": [{"id": "F1", "triage": "needs-triage"}]})
        ws.write_json(report, {"findings": [{"id": "F1", "triage": "accepted"}]})
        for status in ("ok", "ok", "failed"):
            self.workspace.record_event("test", status)
        self.write_next("after triage")
        for _ in range(2):
            self.assertTrue(records.verify(self.workspace).clean)
        self.assertEqual(self.interventions(), [])

    def test_a_dry_run_writes_nothing(self):
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        self.hand_write("plan.md", "# edited\n")
        before = {name: self.read_bytes(self.path(name)) for name in records.RECORD_FILES}
        head = self.read_bytes(records.head_path(self.workspace))
        found = records.verify(self.workspace, dry_run=True)
        self.assertEqual([e["path"] for e in found.edits], ["plan.md"])
        self.assertEqual(len(found.records), 1)
        self.assertEqual({name: self.read_bytes(self.path(name)) for name in records.RECORD_FILES}, before)
        self.assertEqual(self.read_bytes(records.head_path(self.workspace)), head)


class TestEdits(RecordsCase):
    def test_an_edited_plan_is_one_edit_over_two_verifies(self):
        """P3: edit ``plan.md``, then two verifies: one ``artifact-edit``."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        self.hand_write("plan.md", "# plan, by hand\n")
        first = records.verify(self.workspace)
        second = records.verify(self.workspace)
        self.assertEqual(len(first.edits), 1)
        self.assertEqual(second.edits, [])
        found = self.interventions()
        self.assertEqual([r["kind"] for r in found], ["artifact-edit"])
        detail = found[0]["detail"]
        self.assertEqual(detail["path"], "plan.md")
        self.assertEqual(detail["expected"], records.sha256_text("# plan v1\n"))
        self.assertEqual(detail["found"], records.sha256_text("# plan, by hand\n"))
        node = [n for n in self.nodes() if n["op"] == "append"][-1]
        self.assertEqual((node["seq"], node["prev_hash"]), (found[0]["seq"], found[0]["prev_hash"]))

    def test_a_deleted_tracked_file_is_one_edit(self):
        """P3: a deleted tracked file: one."""
        self.workspace.record_event("start", "ok")
        os.remove(self.workspace.state_path)
        records.verify(self.workspace)
        records.verify(self.workspace)
        found = self.interventions()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["detail"]["path"], "state.json")
        self.assertIsNone(found[0]["detail"]["found"])

    def test_restoring_an_earlier_cli_version_is_an_edit(self):
        """P3c: the previous CLI version of ``plan.md`` put back after a revision: one record."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        ws.write_text(self.workspace.plan_path, "# plan v2\n")
        self.hand_write("plan.md", "# plan v1\n")
        records.verify(self.workspace)
        records.verify(self.workspace)
        self.assertEqual([r["detail"]["path"] for r in self.interventions()], ["plan.md"])

    def test_an_edited_next_json_is_an_edit(self):
        self.write_next("one")
        self.hand_write("next.json", '{"allowed": []}\n')
        records.verify(self.workspace)
        self.assertEqual([r["detail"]["path"] for r in self.interventions()], ["next.json"])

    def test_artifacts_json_lag_is_rebuilt_silently_and_an_edit_is_counted(self):
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        os.remove(self.workspace.artifacts_path)
        found = records.verify(self.workspace)
        self.assertTrue(found.rebuilt)
        self.assertEqual(self.interventions(), [])
        self.assertTrue(os.path.isfile(self.workspace.artifacts_path))
        data = ws.read_json(self.workspace.artifacts_path)
        data["artifacts"]["plan.md"]["sha256"] = "0" * 64
        self.hand_write("artifacts.json", json.dumps(data))
        records.verify(self.workspace)
        self.assertEqual([r["detail"]["path"] for r in self.interventions()], ["artifacts.json"])
        self.assertTrue(records.verify(self.workspace).clean)

    def test_a_forged_open_commit_over_an_edit_is_one_edit(self):
        """N2b: ``head.open`` forged onto the last commit, the file edited to neither sha: one edit."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        ws.write_text(self.workspace.plan_path, "# plan v2\n")
        self.hand_write("plan.md", "# neither\n")
        head = self.head()
        head["open"] = self.nodes()[-1]["commit"]
        with open(records.head_path(self.workspace), "w", encoding="utf-8") as handle:
            json.dump(head, handle)
        found = records.verify(self.workspace)
        self.assertTrue(found.settled)
        self.assertEqual(len(self.interventions()), 1)
        self.assertEqual(self.interventions()[0]["detail"]["path"], "plan.md")
        self.assertTrue(records.verify(self.workspace).clean)


class TestBreaks(RecordsCase):
    def seeded(self) -> None:
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        self.approve("ok")
        self.workspace.record_event("test", "ok")
        self.write_next("x")

    def assert_one_break(self) -> None:
        first = records.verify(self.workspace)
        self.assertIsNotNone(first.broken)
        self.assertTrue(os.path.isfile(self.path("chain.broken-1.jsonl")))
        for _ in range(2):
            self.assertTrue(records.verify(self.workspace).clean)
        found = self.interventions()
        broken = [r for r in found if r["kind"] == "artifact-edit" and r["detail"].get("chain") == "broken"]
        self.assertEqual(len(broken), 1, found)
        self.assertEqual(len(found), 1, found)
        segment = self.nodes()[0]
        self.assertEqual(segment["op"], "segment")
        self.assertEqual(segment["broken_file"], "chain.broken-1.jsonl")
        self.assertEqual(segment["prev_hash"], segment["broken_sha"])
        self.assertEqual(self.head()["segment"], 1)

    def test_an_altered_node(self):
        """P9b: an altered node."""
        self.seeded()
        data = (self.read_bytes(self.workspace.chain_path) or b"").decode("utf-8").splitlines()
        node = json.loads(data[1])
        node["by"] = "someone else"
        data[1] = records.canonical(node)
        self.hand_write("chain.jsonl", "\n".join(data) + "\n")
        self.assert_one_break()

    def test_a_removed_middle_node(self):
        """P9b: a removed middle node."""
        self.seeded()
        data = (self.read_bytes(self.workspace.chain_path) or b"").decode("utf-8").splitlines()
        del data[2]
        self.hand_write("chain.jsonl", "\n".join(data) + "\n")
        self.assert_one_break()

    def test_an_altered_record_line(self):
        """P9b: an altered record line."""
        self.seeded()
        text = (self.read_bytes(self.path(ws.APPROVALS_FILE)) or b"").decode("utf-8")
        self.hand_write(ws.APPROVALS_FILE, text.replace('"note":"ok"', '"note":"approved"'))
        self.assert_one_break()

    def test_a_truncated_journal_tail(self):
        self.seeded()
        data = (self.read_bytes(self.workspace.chain_path) or b"").decode("utf-8").splitlines()
        self.hand_write("chain.jsonl", "\n".join(data[:-1]) + "\n")
        self.assert_one_break()

    def test_an_edited_head(self):
        self.seeded()
        head = self.head()
        head["hash"] = "0" * 64
        with open(records.head_path(self.workspace), "w", encoding="utf-8") as handle:
            json.dump(head, handle)
        self.assert_one_break()

    def test_a_break_found_by_a_commit_is_counted_once_as_well(self):
        self.seeded()
        os.remove(self.workspace.chain_path)
        ws.write_text(self.workspace.plan_path, "# plan v2\n")  # the hook's commit finds it
        self.assertTrue(records.verify(self.workspace).clean)
        self.assertEqual(len(self.interventions()), 1)
        self.assertEqual(self.interventions()[0]["detail"]["chain"], "broken")


class TestSettle(RecordsCase):
    STEPS = ("journal", "head-open", "write", "before-close")

    def kill_at(self, step: str) -> None:
        def fault(name: str) -> None:
            if name == step:
                raise _Kill(step)

        records._fault = fault

    def test_a_kill_after_each_step_settles_to_no_intervention(self):
        """P9c: a kill after each commit step: 0 interventions, a verified chain after the settle."""
        for step in self.STEPS:
            with self.subTest(step=step):
                self.kill_at(step)
                with self.assertRaises(_Kill):
                    with records.locked(self.workspace) as held:
                        held.commit(
                            appends=[
                                (ws.APPROVALS_FILE, records.linked({"schema": 1, "gate": step})),
                                (ws.FALLBACKS_FILE, records.linked({"schema": 1, "seat": step})),
                            ],
                            next_record=lambda seq, prev, step=step: {
                                "seq": seq,
                                "prev_hash": prev,
                                "s": step,
                            },
                        )
                records._fault = None
                found = records.verify(self.workspace)
                self.assertIsNone(found.broken, found)
                self.assertEqual(found.edits, [])
                self.assertTrue(records.verify(self.workspace).clean)
                self.assertIsNone(self.head()["open"])
                self.assertEqual(self.interventions(), [])

    def test_a_kill_inside_the_hook_settles(self):
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        for step in ("journal", "head-open", "before-close"):
            with self.subTest(step=step):
                self.kill_at(step)
                with self.assertRaises(_Kill):
                    ws.write_text(self.workspace.plan_path, "# plan %s\n" % step)
                records._fault = None
                self.assertTrue(records.verify(self.workspace).clean)
                self.assertEqual(self.interventions(), [])
                expected = ws.read_json(self.workspace.artifacts_path)["artifacts"]["plan.md"]["sha256"]
                self.assertEqual(expected, records._file_sha(self.workspace.plan_path))

    def test_a_lost_line_is_put_back_from_its_node(self):
        self.approve("first")
        self.kill_at("head-open")
        with self.assertRaises(_Kill):
            self.approve("second")
        records._fault = None
        self.assertEqual([r["note"] for r in self.lines(ws.APPROVALS_FILE)], ["first"])
        found = records.verify(self.workspace, dry_run=True)
        self.assertTrue(found.clean)
        self.assertEqual([r["note"] for r in self.lines(ws.APPROVALS_FILE)], ["first"])
        found = records.verify(self.workspace)
        self.assertTrue(found.settled)
        self.assertEqual([r["note"] for r in self.lines(ws.APPROVALS_FILE)], ["first", "second"])
        settle = self.nodes()[-1]
        self.assertEqual(settle["op"], "settle")
        self.assertEqual(len(settle["restored"]), 1)


class TestReanchor(RecordsCase):
    def test_a_missing_head_is_reanchored_with_no_record(self):
        """P9d: head deleted with a consistent journal: a ``reanchor`` node, 0 records."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        self.write_next("x")
        os.remove(records.head_path(self.workspace))
        found = records.verify(self.workspace)
        self.assertTrue(found.reanchored)
        self.assertTrue(found.clean)
        reanchor = [n for n in self.nodes() if n["op"] == "reanchor"]
        self.assertEqual(len(reanchor), 1)
        self.assertEqual(found.reanchors, [reanchor[0]["seq"]])
        self.assertEqual(ws.read_json(self.workspace.artifacts_path)["reanchored"], [reanchor[0]["seq"]])
        self.assertEqual(self.interventions(), [])
        self.assertTrue(records.verify(self.workspace).clean)


class TestHeadAndLock(RecordsCase):
    def test_the_head_is_in_the_common_directory(self):
        path = records.head_path(self.workspace)
        common = os.path.join(self.project, ".git")
        self.assertEqual(
            os.path.realpath(os.path.dirname(path)),
            os.path.realpath(os.path.join(common, "dev-orchestra", "chain-head")),
        )
        self.assertEqual(
            os.path.basename(path), "%s.%s.json" % (WORKFLOW, records.dirkey(self.workspace.dir))
        )
        other = ws.Workspace(self.project, workflow="other")
        self.assertNotEqual(records.head_path(other), path)

    def test_a_bad_workflow_id_names_no_head(self):
        with self.assertRaises(records.RecordsError):
            records.head_path(ws.Workspace(self.project, workflow="../x"))
        with self.assertRaises(records.RecordsError):
            records.head_path(ws.Workspace(self.project))

    @unittest.skipUnless(has_git(), "needs git")
    def test_a_linked_worktree_resolves_the_same_head(self):
        """P9e: a linked worktree resolves the same head."""
        with open(os.path.join(self.project, "README"), "w", encoding="utf-8") as handle:
            handle.write("x\n")
        self.git("add", "README")
        self.git("commit", "-qm", "init")
        linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", linked)
        from_linked = ws.Workspace(linked, self.workspace.container, WORKFLOW)
        self.assertEqual(
            os.path.realpath(records.head_path(from_linked)),
            os.path.realpath(records.head_path(self.workspace)),
        )
        self.approve("from main")
        records.append(from_linked, ws.APPROVALS_FILE, {"schema": 1, "note": "from linked"})
        self.assertTrue(records.verify(self.workspace).clean)
        self.assertEqual(len(self.lines(ws.APPROVALS_FILE)), 2)

    def test_a_lock_file_a_dead_holder_left_is_no_lock(self):
        """P9e: only the OS holds the lock: a file left with any token, however old, stops nothing."""
        lock = records.head_path(self.workspace) + ".lock"
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        for token in ("999999:dead", "%d:this-process" % os.getpid(), ""):
            with self.subTest(token=token):
                with open(lock, "w", encoding="ascii") as handle:
                    handle.write(token)
                with _short_wait():
                    self.approve("after %r" % token)
        self.assertEqual(len(self.lines(ws.APPROVALS_FILE)), 3)
        head = records.head_path(self.workspace)
        self.assertEqual(
            set(os.listdir(os.path.dirname(lock))), {os.path.basename(head), os.path.basename(lock)}
        )

    def test_a_held_lock_waits_and_raises_with_the_holder(self):
        """F1/F4: a live holder is never broken, whatever its age; the wait ends in ``RecordsBusy``."""
        with records.locked(self.workspace) as held:
            lock = held.head + ".lock"
            old = time.time() - 600
            os.utime(lock, (old, old))
            with _short_wait(), self.assertRaises(records.RecordsBusy) as caught:
                records.verify(self.workspace)
            self.assertIn("records lock held by pid %d" % os.getpid(), str(caught.exception))
        self.assertTrue(records.verify(self.workspace).clean)

    def test_a_holder_in_another_thread_is_waited_for(self):
        """Threads of one process exclude each other: the second section starts after the first ends."""
        order: List[str] = []
        entered = threading.Event()

        def first() -> None:
            with records.locked(self.workspace):
                order.append("first in")
                entered.set()
                time.sleep(0.3)
                order.append("first out")

        thread = threading.Thread(target=first)
        thread.start()
        self.assertTrue(entered.wait(10))
        with records.locked(self.workspace):
            order.append("second in")
        thread.join()
        self.assertEqual(order, ["first in", "first out", "second in"])

    def test_a_holder_killed_hard_frees_the_lock(self):
        """F4: a holder killed inside its section, its pid perhaps reused: the next section goes ahead."""
        head = records.head_path(self.workspace)
        os.makedirs(os.path.dirname(head), exist_ok=True)
        child = subprocess.Popen(
            [sys.executable, "-c", _HOLD, SCRIPTS_DIR, head],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(child.wait)
        assert child.stdout is not None
        self.assertEqual(child.stdout.readline().strip(), b"held")
        with _short_wait(), self.assertRaises(records.RecordsBusy):
            records.verify(self.workspace)
        child.kill()
        child.communicate(timeout=60)
        self.approve("after a killed holder")
        self.assertEqual(len(self.lines(ws.APPROVALS_FILE)), 1)

    def test_the_token_is_the_one_written(self):
        """F11/F12: the holder keeps the token it wrote, not a read-back that may fail."""
        with mock.patch.object(ws, "_read_shared", side_effect=OSError("sharing violation")):
            with ws.owned_lock(os.path.join(self.tmp, "x")) as lock:
                self.assertTrue(lock.acquired)
                self.assertTrue(lock.stamp.startswith("%d:" % os.getpid()))
        with open(lock.path, encoding="ascii") as handle:
            self.assertEqual(handle.read(), lock.stamp)
        with ws.owned_lock(os.path.join(self.tmp, "x"), timeout=0.1, max_wait=0.2) as again:
            self.assertTrue(again.acquired)

    def test_a_busy_lock_in_the_hook_writes_late(self):
        """N9 (hook half): the file is written, a warning, and a ``late`` node at the next commit."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        stderr = io.StringIO()
        with (
            mock.patch.object(ws.owned_lock, "__enter__", lambda self: self),
            contextlib.redirect_stderr(stderr),
        ):
            ws.write_text(self.workspace.plan_path, "# plan v2\n")
        self.assertEqual(ws.read_text(self.workspace.plan_path), "# plan v2\n")
        self.assertIn("journaled later", stderr.getvalue())
        late = records.take_late(self.workspace)
        self.assertEqual(late, [("plan.md", records.sha256_text("# plan v2\n"))])
        with records.locked(self.workspace) as held:
            held.commit(late=late)
        node = self.nodes()[-1]
        self.assertTrue(node["late"])
        self.assertEqual(node["file"], "plan.md")
        self.assertTrue(records.verify(self.workspace).clean)
        self.assertEqual(self.interventions(), [])


class TestBadCommonDir(IsolatedCase):
    def test_a_git_pointer_without_head_and_objects_is_refused(self):
        """N11: a ``.git`` pointer to a directory without ``HEAD`` and ``objects``: refused, no head."""
        fake = os.path.join(self.tmp, "fakegit")
        os.makedirs(fake)
        with open(os.path.join(self.project, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: %s\n" % fake)
        workspace = ws.Workspace(self.project, workflow=WORKFLOW).ensure()
        with self.assertRaises(records.RecordsError) as caught:
            records.verify(workspace)
        self.assertIn("HEAD", str(caught.exception))
        self.assertEqual(os.listdir(fake), [])


class TestTrackedRule(unittest.TestCase):
    def test_the_rule(self):
        for name in ("state.json", "plan.md", "reviews/consolidated.json", "execution/request.md"):
            self.assertTrue(records.tracked(name), name)
        for name in (
            *records.RECORD_FILES,
            "chain.broken-3.jsonl",
            "jobs/x.json",
            "jobs/x.prompt",
            "a.activity",
            "execution/test.log",
        ):
            self.assertFalse(records.tracked(name), name)

    def test_redaction_helpers(self):
        """N10 (helpers): text ``ws.redact`` would mask is refused; ``args`` are stored redacted."""
        token = "ghp_" + "a" * 30
        self.assertEqual(records.redaction_refusal("token %s" % token), records.REDACTION_REFUSAL)
        self.assertEqual(records.redaction_refusal("Approved: wrap keeps long words whole."), "")
        self.assertEqual(records.redact_value({"ids": ["F1", token]}), {"ids": ["F1", "[redacted]"]})
        argv = ["x", "--api-key", "hunter2secret"]
        self.assertEqual(records.redact_value({"args": argv}), {"args": ["x", "--api-key", "[redacted]"]})


_CHILD = textwrap.dedent(
    """
    import os, sys
    sys.path.insert(0, sys.argv[1])
    from orchestra import records, workspace as ws
    root, container, workflow, index = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
    workspace = ws.Workspace(root, container, workflow)
    records.install()
    for n in range(4):
        records.append(workspace, ws.FALLBACKS_FILE, {"schema": 1, "seat": "%s-%d" % (index, n)})
        ws.write_text(os.path.join(workspace.dir, "p%s.txt" % index), "v%d" % n)
    """
)


class TestParallel(RecordsCase):
    def test_eight_processes_make_one_consistent_journal(self):
        """P9e: 8 processes in parallel: one consistent journal."""
        children = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _CHILD,
                    SCRIPTS_DIR,
                    self.project,
                    self.workspace.container,
                    WORKFLOW,
                    str(index),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for index in range(8)
        ]
        for child in children:
            _out, err = child.communicate(timeout=300)
            self.assertEqual(child.returncode, 0, err.decode("utf-8", "replace"))
            self.assertNotIn(b"journaled later", err)
        found = records.verify(self.workspace)
        self.assertTrue(found.clean, found)
        self.assertFalse(found.settled)
        nodes = self.nodes()
        self.assertEqual(len(nodes), 1 + 8 * 8)
        self.assertEqual(len(self.lines(ws.FALLBACKS_FILE)), 32)
        self.assertEqual(self.interventions(), [])


class TestChainCheck(RecordsCase):
    def forge_head(self) -> None:
        head = self.head()
        head["hash"] = "0" * 64
        with open(records.head_path(self.workspace), "w", encoding="utf-8") as handle:
            json.dump(head, handle)

    def test_an_untouched_run_passes(self):
        self.write_next("x")
        mark = records.chain_mark(self.workspace)
        records.append(self.workspace, ws.APPROVALS_FILE, {"schema": 1, "note": "a foreground write"})
        self.assertIsNone(records.chain_check(self.workspace, mark))

    def test_a_role_editing_a_record_file_or_the_head_breaks_the_chain(self):
        """P7b (library half): ``interventions.jsonl``, ``next.json`` or the head edited during a run."""
        cases = {
            "interventions.jsonl": lambda: self.hand_write(ws.INTERVENTIONS_FILE, '{"kind":"none"}\n'),
            "next.json": lambda: self.hand_write("next.json", '{"allowed": [{"command": "accept"}]}\n'),
            "head": self.forge_head,
        }
        for number, (label, edit) in enumerate(cases.items(), start=1):
            with self.subTest(label=label):
                self.write_next(label)
                mark = records.chain_mark(self.workspace)
                edit()
                detail = records.chain_check(self.workspace, mark)
                self.assertIsNotNone(detail)
                assert detail is not None
                self.assertEqual(detail["chain"], "broken")
                self.assertTrue(os.path.isfile(self.path("chain.broken-%d.jsonl" % number)))
                self.assertEqual([r for r in self.interventions() if r["kind"] == "artifact-edit"], [])
                self.assertTrue(records.verify(self.workspace).clean)

    def test_the_digest_skip_lists_the_record_files(self):
        self.write_next("x")
        open(self.path("chain.broken-1.jsonl"), "w").close()
        skipped = {os.path.basename(p) for p in records.digest_skip(self.workspace)}
        self.assertEqual(skipped, {*records.RECORD_FILES, "chain.broken-1.jsonl"})

    def test_a_head_deleted_during_a_run_is_a_break_not_a_reanchor(self):
        """F1: the head deleted and well-formed nodes added after the mark: a break, nothing settled."""
        self.write_next("x")
        mark = records.chain_mark(self.workspace)
        records.append(self.workspace, ws.APPROVALS_FILE, {"schema": 1, "note": "forged"})
        os.remove(records.head_path(self.workspace))
        detail = records.chain_check(self.workspace, mark)
        self.assertEqual(detail, {"chain": "broken", "files": ["head"]})
        self.assertEqual([n for n in self.nodes() if n["op"] == "reanchor"], [])
        self.assertTrue(os.path.isfile(self.path("chain.broken-1.jsonl")))

    def test_nodes_past_the_mark_the_head_does_not_cover_are_a_break(self):
        """F1: nodes after the mark that no holder of the lock covered with the head."""
        self.write_next("x")
        mark = records.chain_mark(self.workspace)
        head = self.read_bytes(records.head_path(self.workspace)) or b""
        self.write_next("written past the head")
        with open(records.head_path(self.workspace), "wb") as handle:
            handle.write(head)
        detail = records.chain_check(self.workspace, mark)
        self.assertEqual(detail, {"chain": "broken", "files": ["chain.jsonl"]})

    def test_a_head_missing_with_no_mark_is_still_made_again(self):
        """F1: with no journal at capture, a missing head is made again, as before."""
        self.write_next("x")
        os.remove(records.head_path(self.workspace))
        self.assertIsNone(records.chain_check(self.workspace, None))
        self.assertEqual(len([n for n in self.nodes() if n["op"] == "reanchor"]), 1)


class TestPreservedSegments(RecordsCase):
    """F4: the rotated segments are checked against the hashes the segment pinned."""

    def rotated(self) -> str:
        self.write_next("x")
        head = self.head()
        head["hash"] = "0" * 64
        with open(records.head_path(self.workspace), "w", encoding="utf-8") as handle:
            json.dump(head, handle)
        self.assertIsNotNone(records.verify(self.workspace).broken)
        self.assertTrue(records.verify(self.workspace).clean)
        return self.path("chain.broken-1.jsonl")

    def assert_one_break(self, kept: str) -> None:
        found = records.verify(self.workspace)
        self.assertIsNotNone(found.broken)
        assert found.broken is not None
        self.assertEqual(found.broken["files"], [os.path.basename(kept)])
        for _ in range(2):
            self.assertTrue(records.verify(self.workspace).clean)

    def test_an_altered_segment_is_one_break(self):
        kept = self.rotated()
        with open(kept, "ab") as handle:
            handle.write(b'{"seq": 1}\n')
        self.assert_one_break(kept)

    def test_a_removed_segment_is_one_break(self):
        kept = self.rotated()
        os.remove(kept)
        self.assert_one_break(kept)

    def test_a_segment_altered_during_a_run_is_a_scope_stop_break(self):
        kept = self.rotated()
        mark = records.chain_mark(self.workspace)
        with open(kept, "ab") as handle:
            handle.write(b"forged\n")
        detail = records.chain_check(self.workspace, mark)
        self.assertEqual(detail, {"chain": "broken", "files": ["chain.broken-1.jsonl"]})

    def test_each_segment_node_pins_every_kept_segment(self):
        self.rotated()
        first = records._file_sha(self.path("chain.broken-1.jsonl"))
        with open(self.workspace.chain_path, "ab") as handle:
            handle.write(b"not a node\n")
        records.verify(self.workspace)
        segment = self.nodes()[0]
        self.assertEqual(segment["broken_file"], "chain.broken-2.jsonl")
        self.assertEqual(segment["preserved"]["chain.broken-1.jsonl"], first)
        self.assertEqual(segment["preserved"]["chain.broken-2.jsonl"], segment["broken_sha"])


class TestRemovals(RecordsCase):
    def test_a_file_the_cli_removes_is_journaled_and_no_edit(self):
        """F5: ``ws.remove_file`` of a tracked file is a ``replace`` with no sha, not an edit."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        ws.remove_file(self.workspace.plan_path)
        self.assertFalse(os.path.exists(self.workspace.plan_path))
        node = self.nodes()[-1]
        self.assertEqual((node["op"], node["file"], node["sha256"]), ("replace", "plan.md", None))
        self.assertTrue(records.verify(self.workspace).clean)
        self.assertEqual(self.interventions(), [])
        ws.remove_file(self.workspace.plan_path)  # nothing there: nothing journaled
        self.assertEqual(self.nodes()[-1], node)

    def test_a_removal_that_fails_is_settled_not_an_edit(self):
        """F14: the unlink raises after the removal was journaled: the commit is settled, the file kept."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        with (
            mock.patch.object(ws.os, "unlink", side_effect=PermissionError("in use")),
            self.assertRaises(PermissionError),
        ):
            ws.remove_file(self.workspace.plan_path)
        self.assertEqual(ws.read_text(self.workspace.plan_path), "# plan v1\n")
        self.assertEqual((self.nodes()[-1]["op"], self.nodes()[-1]["sha256"]), ("replace", None))
        self.assertIsNotNone(self.head()["open"])
        found = records.verify(self.workspace)
        self.assertTrue(found.clean, found)
        self.assertTrue(found.settled)
        self.assertEqual(self.interventions(), [])
        self.assertTrue(records.verify(self.workspace).clean)


class TestOneReadPerSection(RecordsCase):
    def test_a_tracked_write_follows_on_from_the_last_artifacts(self):
        """F3: after the first, a tracked write replays nothing, and gives what a replay would."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        with (
            mock.patch.object(records, "derived_artifacts", wraps=records.derived_artifacts) as replayed,
            mock.patch.object(records, "_replay", wraps=records._replay) as replays,
        ):
            for number in range(3):
                self.workspace.record_event("test", "ok")
                ws.write_text(self.workspace.plan_path, "# plan v%d\n" % (number + 2))
        self.assertEqual(replayed.call_count, 0)
        self.assertEqual(replays.call_count, 0)  # F3: nor does the check before each commit
        self.assertEqual(
            ws.read_json(self.workspace.artifacts_path), records.derived_artifacts(WORKFLOW, self.nodes())
        )
        self.assertTrue(records.verify(self.workspace).clean)

    def test_instructions_sha_incremental_and_replay(self):
        """T-R1: ``instructions_sha`` is the latest ``instructions.json`` digest, through both paths."""
        path = os.path.join(self.workspace.dir, *records.INSTRUCTIONS_FILE.split("/"))
        ws.write_text(path, '{"schema": 1}\n')
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        with open(path, "rb") as handle:
            expected = hashlib.sha256(handle.read()).hexdigest()
        incremental = ws.read_json(self.workspace.artifacts_path)
        replayed = records.derived_artifacts(WORKFLOW, self.nodes())
        self.assertEqual(incremental["instructions_sha"], expected)
        self.assertEqual(replayed["instructions_sha"], expected)
        self.assertEqual(incremental, replayed)
        self.assertTrue(records.verify(self.workspace).clean)
        self.assertEqual([i for i in self.interventions() if i.get("kind") == "artifact-edit"], [])

    def write_plan(self, text: str) -> int:
        """``plan.md`` written through the hook; how often the segment was replayed for artifacts.json."""
        with mock.patch.object(records, "derived_artifacts", wraps=records.derived_artifacts) as replayed:
            ws.write_text(self.workspace.plan_path, text)
        self.assertEqual(
            ws.read_json(self.workspace.artifacts_path), records.derived_artifacts(WORKFLOW, self.nodes())
        )
        return replayed.call_count

    def test_artifacts_json_edited_between_commits_is_replayed(self):
        """F6: the file on disk is not the one last written: the segment is replayed."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        with open(self.workspace.artifacts_path, "a", encoding="utf-8") as handle:
            handle.write("\n")
        self.assertGreater(self.write_plan("# plan v2\n"), 0)

    def test_a_commit_by_another_process_is_replayed(self):
        """F6: the last artifacts this process wrote are older than the node before the commit."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        key = records._key(self.workspace.artifacts_path)
        older = records._artifacts_memo[key]
        with open(self.workspace.artifacts_path, "rb") as handle:
            older_bytes = handle.read()
        ws.write_text(self.workspace.plan_path, "# plan v2\n")
        # As another process would leave it: this one's memo and the file are of an older commit.
        records._artifacts_memo[key] = older
        with open(self.workspace.artifacts_path, "wb") as handle:
            handle.write(older_bytes)
        self.assertGreater(self.write_plan("# plan v3\n"), 0)
        self.assertEqual(self.write_plan("# plan v4\n"), 0)

    def test_a_settle_is_replayed(self):
        """F6: a commit that settles an interrupted one changes an earlier node: the segment is replayed."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")

        def fault(name: str) -> None:
            if name == "head-open":
                raise _Kill(name)

        records._fault = fault
        with self.assertRaises(_Kill):
            ws.write_text(self.workspace.plan_path, "# plan cut short\n")
        records._fault = None
        self.assertGreater(self.write_plan("# plan v2\n"), 0)
        self.assertIn("settle", [n["op"] for n in self.nodes()])
        self.assertTrue(records.verify(self.workspace).clean)

    def test_a_reanchor_and_an_append_follow_on(self):
        """F6: a ``reanchor`` and an ``append`` follow on from the last artifacts as a replay would."""
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        os.remove(records.head_path(self.workspace))
        self.write_plan("# plan v2\n")  # with the head gone the last commit is settled too: replayed
        nodes = self.nodes()
        at = [n["op"] for n in nodes].index("reanchor")
        before = records.derived_artifacts(WORKFLOW, nodes, nodes[at - 1]["seq"])
        self.assertEqual(
            records._advance_artifacts(before, nodes[at : at + 1]),
            records.derived_artifacts(WORKFLOW, nodes, nodes[at]["seq"]),
        )
        with mock.patch.object(records, "derived_artifacts", wraps=records.derived_artifacts) as replayed:
            self.approve("an append")
        self.assertEqual(replayed.call_count, 0)
        self.assertEqual(
            ws.read_json(self.workspace.artifacts_path), records.derived_artifacts(WORKFLOW, self.nodes())
        )
        self.assertTrue(records.verify(self.workspace).clean)

    def test_the_journal_is_parsed_from_where_the_last_parse_ended(self):
        ws.write_text(self.workspace.plan_path, "# plan v1\n")
        records._read_journal(self.workspace.chain_path)
        ws.write_text(self.workspace.plan_path, "# plan v2\n")
        raw = self.read_bytes(self.workspace.chain_path)
        found = records._read_journal(self.workspace.chain_path)
        self.assertEqual(found, records._parse_journal(raw))
        # An edit inside what was parsed is not hidden by the earlier parse.
        lines = (raw or b"").split(b"\n")
        lines[1] = lines[1].replace(b'"plan.md"', b'"plan.mx"')
        with open(self.workspace.chain_path, "wb") as handle:
            handle.write(b"\n".join(lines))
        self.assertTrue(records._read_journal(self.workspace.chain_path).problem)


class TestTheGuardedWalk(RecordsCase):
    def test_only_this_workflow_s_head_is_left_out(self):
        """F6: another workflow's head beside this one's is walked; this one's, its lock and temp are not."""
        from orchestra import protected, stage_runner

        self.write_next("x")
        head = records.head_path(self.workspace)
        directory = os.path.dirname(head)
        other = os.path.join(directory, "other.0123456789ab.json")
        for path in (
            other,
            head + ".lock",
            os.path.join(directory, "." + os.path.basename(head) + ".x.part"),
        ):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{}")
        paths = protected.ProtectedSet.build(self.workspace, None, [directory])
        found = stage_runner.protected_baseline(self.workspace, self.project, [directory], paths)
        names = {label.rsplit("/", 1)[-1] for label in found if label.startswith("hooks0")}
        self.assertEqual(names, {os.path.basename(other)})


if __name__ == "__main__":
    unittest.main()
