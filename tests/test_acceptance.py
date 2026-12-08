"""The user's acceptance of a workflow's result, recorded by git tree.

The record module: the tree it takes, the note, how the accepted tree
compares with the reviewed and the tested ones, and that a malformed or
forged value is never an acceptance. Then the commands: `workflow accept`,
the exact gate `workflow check-accepted`, and `state record` refusing to
stand in for either.
"""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from unittest import mock

from helpers import IsolatedCase, has_git, present, run_cli

from orchestrator import acceptance, approval, review_snapshot
from orchestrator import workspace as ws

CONFIG = ".dev-orchestra.yaml"


class TestShown(unittest.TestCase):
    """Hand-built names, no file: runs everywhere, Windows included."""

    def test_control_characters_and_bad_bytes_are_escaped(self):
        names = ["a\nb.py", "\x1b[2Jc.py", "d\udcff.py", "plain.py"]
        self.assertEqual(
            acceptance.shown(names),
            ["a\\x0ab.py", "\\x1b[2Jc.py", "d�.py", "plain.py"],
        )


@unittest.skipUnless(has_git(), "git is required")
class AcceptanceCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.workspace = self.cli_workspace()
        self.root = self.workspace.root
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.commit_all("init")

    def tree(self) -> str:
        tree = acceptance.working_tree(self.root)
        self.assertTrue(acceptance.is_tree_id(tree), tree)
        return tree

    def names(self, tree: str):
        return self.git("ls-tree", "-r", "--name-only", tree).stdout.splitlines()

    def state(self):
        return self.workspace.read_state()

    def accept(self, note=None):
        tree = self.tree()
        unknown = acceptance.relation(self.workspace, tree, "")
        return acceptance.record(
            self.workspace, tree, acceptance.head_commit(self.root), note, unknown, unknown
        )

    def snapshot(self, *extra):
        code, out, err = run_cli("review", "snapshot", *extra)
        self.assertEqual(code, 0, out + err)
        return self.workspace.read_snapshot_meta()

    def record_test(self, tree=None):
        self.workspace.record_event("test", "passed", {"tree": tree} if tree else {})


class TestTree(AcceptanceCase):
    def test_untracked_files_are_in_and_ignored_ones_are_not(self):
        self.write(".gitignore", "ignored.txt\n")
        self.write("new.py", "x = 1\n")
        self.write("ignored.txt", "secret\n")
        names = self.names(self.tree())
        self.assertIn("new.py", names)
        self.assertIn("app.py", names)
        self.assertNotIn("ignored.txt", names)

    def test_the_workspace_is_left_out(self):
        self.workspace.record_event("implementer", "ok")
        names = self.names(self.tree())
        self.assertTrue(names)
        self.assertFalse([name for name in names if name == ".ai" or name.startswith(".ai/")], names)

    def test_the_tree_is_the_same_after_committing_everything(self):
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        self.write("new.py", "x = 1\n")
        before = self.tree()
        self.commit_all("accepted")
        self.assertEqual(acceptance.resolve_tree(self.root, "HEAD"), before)
        self.assertEqual(self.tree(), before)


class TestNote(AcceptanceCase):
    def test_a_line_break_is_refused_and_nothing_is_written(self):
        for note in ("yes\nship it", "yes\rship it"):
            with self.assertRaises(acceptance.AcceptanceError):
                self.accept(note)
        self.assertIsNone(acceptance.entry_of(self.state()))
        self.assertNotIn(acceptance.STAGE, [e.get("stage") for e in self.state().get("events", [])])

    def test_a_credential_shaped_note_is_redacted(self):
        secret = "sk-" + "a" * 24
        entry, _ = self.accept("ok, and the key is %s" % secret)
        self.assertNotIn(secret, entry["note"])
        self.assertIn("[redacted]", entry["note"])
        stored = self.state()
        self.assertNotIn(secret, str(stored[acceptance.STAGE]))
        self.assertNotIn(secret, str(stored["events"][-1]))

    def test_no_note_is_stored_as_none(self):
        entry, _ = self.accept()
        self.assertIsNone(entry["note"])


class TestReviewedRelation(AcceptanceCase):
    def setUp(self):
        super().setUp()
        self.write("app.py", "def add(a, b):\n    return a - b\n")

    def reviewed(self):
        return acceptance.reviewed_relation(self.workspace, self.tree())

    def test_the_snapshot_of_the_same_tree_is_same(self):
        meta = self.snapshot()
        self.assertTrue(meta.get("tree"))
        info = self.reviewed()
        self.assertEqual(info, {"state": "same", "tree": meta["tree"], "files": [], "orchestrator_files": []})
        text = acceptance.relation_text(info, acceptance.REVIEWED_SUBJECT, acceptance.REVIEWED_UNKNOWN)
        self.assertEqual(text, "same as the last reviewed snapshot")

    def test_a_file_edited_since_is_changed_with_that_file(self):
        self.snapshot()
        self.write("app.py", "def add(a, b):\n    return a * b\n")
        info = self.reviewed()
        self.assertEqual(info["state"], "changed")
        self.assertEqual(info["files"], ["app.py"])
        self.assertEqual(info["orchestrator_files"], [])
        text = acceptance.relation_text(info, acceptance.REVIEWED_SUBJECT, acceptance.REVIEWED_UNKNOWN)
        self.assertEqual(text, "1 file(s) changed since the last reviewed snapshot: app.py")

    def test_the_tested_tree_stands_in_for_an_empty_tree(self):
        accepted = self.tree()
        meta = self.snapshot()
        meta["tree"] = ""
        meta["tested_tree"] = accepted
        ws.write_json(self.workspace.snapshot_meta_path, meta)
        self.assertEqual(acceptance.reviewed_tree(self.workspace), accepted)
        info = self.reviewed()
        self.assertEqual((info["state"], info["tree"]), ("same", accepted))

    def test_a_full_snapshot_is_unknown_and_says_why(self):
        meta = self.snapshot("--full")
        self.assertFalse(meta.get("tree"))
        self.assertFalse(meta.get("tested_tree"))
        info = self.reviewed()
        self.assertEqual(info, {"state": "unknown", "tree": None, "files": None, "orchestrator_files": None})
        text = acceptance.relation_text(info, acceptance.REVIEWED_SUBJECT, acceptance.REVIEWED_UNKNOWN)
        self.assertEqual(text, acceptance.REVIEWED_UNKNOWN)
        self.assertIn("--full", text)
        self.assertIn("review.incremental_rounds", text)

    def test_a_tree_that_is_not_a_hex_id_is_unknown_and_not_passed_to_git(self):
        meta = self.snapshot()
        target = os.path.join(self.tmp, "x")
        meta["tree"] = "--output=" + target
        ws.write_json(self.workspace.snapshot_meta_path, meta)
        self.assertEqual(acceptance.reviewed_tree(self.workspace), "")
        self.assertEqual(self.reviewed()["state"], "unknown")
        self.assertFalse(os.path.exists(target))

    def test_only_the_project_config_changed_is_orchestrator_only(self):
        self.snapshot()
        self.write(CONFIG, "version: 1\n")
        info = self.reviewed()
        self.assertEqual(info["state"], "orchestrator-only")
        self.assertEqual(info["files"], [])
        self.assertEqual(info["orchestrator_files"], [CONFIG])
        text = acceptance.relation_text(info, acceptance.REVIEWED_SUBJECT, acceptance.REVIEWED_UNKNOWN)
        self.assertEqual(text, "same except 1 orchestrator/config file(s): %s" % CONFIG)

    def test_a_config_file_and_a_real_file_is_changed_with_them_apart(self):
        self.snapshot()
        self.write(CONFIG, "version: 1\n")
        self.write("app.py", "def add(a, b):\n    return a * b\n")
        info = self.reviewed()
        self.assertEqual(info["state"], "changed")
        self.assertEqual(info["files"], ["app.py"])
        self.assertEqual(info["orchestrator_files"], [CONFIG])
        text = acceptance.relation_text(info, acceptance.REVIEWED_SUBJECT, acceptance.REVIEWED_UNKNOWN)
        self.assertIn("1 file(s) changed since the last reviewed snapshot: app.py", text)
        self.assertIn("; and 1 orchestrator/config file(s): %s" % CONFIG, text)


class TestTestedRelation(AcceptanceCase):
    def relation_to_tested(self, accepted):
        return acceptance.tested_relation(self.workspace, accepted)

    def test_a_result_with_no_tree_is_unknown_and_names_the_option(self):
        self.record_test()
        info = self.relation_to_tested(self.tree())
        self.assertEqual(info, {"state": "unknown", "tree": None, "files": None, "orchestrator_files": None})
        text = acceptance.relation_text(info, acceptance.TESTED_SUBJECT, acceptance.TESTED_UNKNOWN)
        self.assertEqual(text, acceptance.TESTED_UNKNOWN)
        self.assertIn("review.start_before_tests", text)

    def test_no_result_at_all_is_unknown(self):
        self.assertEqual(self.relation_to_tested(self.tree())["state"], "unknown")

    def test_the_same_tree_is_same(self):
        tree = self.tree()
        self.record_test(tree)
        info = self.relation_to_tested(tree)
        self.assertEqual(info, {"state": "same", "tree": tree, "files": [], "orchestrator_files": []})
        text = acceptance.relation_text(info, acceptance.TESTED_SUBJECT, acceptance.TESTED_UNKNOWN)
        self.assertEqual(text, "same as the tree the tests were last recorded on")

    def test_a_different_tree_is_changed_with_the_files(self):
        self.record_test(self.tree())
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        self.write("new.py", "x = 1\n")
        info = self.relation_to_tested(self.tree())
        self.assertEqual(info["state"], "changed")
        self.assertEqual(sorted(info["files"]), ["app.py", "new.py"])
        self.assertEqual(info["orchestrator_files"], [])

    def test_only_a_config_file_is_orchestrator_only(self):
        self.record_test(self.tree())
        self.write(CONFIG, "version: 1\n")
        info = self.relation_to_tested(self.tree())
        self.assertEqual(info["state"], "orchestrator-only")
        self.assertEqual((info["files"], info["orchestrator_files"]), ([], [CONFIG]))

    def test_an_artifact_and_a_real_file_is_changed_with_only_the_real_file(self):
        accepted = self.tree()
        # With the container's .gitignore gone, the workspace enters the tree.
        os.unlink(os.path.join(self.workspace.container, ".gitignore"))
        ws.write_text(os.path.join(self.workspace.dir, "note.md"), "artifact\n")
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        tested = self.tree()
        self.record_test(tested)
        info = self.relation_to_tested(accepted)
        self.assertEqual(info["state"], "changed")
        self.assertEqual(info["files"], ["app.py"])
        self.assertTrue(info["orchestrator_files"])
        self.assertTrue(all(path.startswith(".ai/") for path in info["orchestrator_files"]), info)

    def test_a_tree_that_is_not_a_hex_id_is_unknown(self):
        target = os.path.join(self.tmp, "x")
        self.record_test("--output=" + target)
        self.assertEqual(acceptance.tested_tree(self.workspace), "")
        self.assertEqual(self.relation_to_tested(self.tree())["state"], "unknown")
        self.assertFalse(os.path.exists(target))

    def test_only_the_newest_result_counts(self):
        tree = self.tree()
        self.record_test(tree)
        self.record_test()
        self.assertEqual(acceptance.tested_tree(self.workspace), "")
        self.assertEqual(self.relation_to_tested(tree)["state"], "unknown")


class TestHistory(AcceptanceCase):
    def test_accepting_again_replaces_the_key_and_keeps_both_events(self):
        first, previous = self.accept("ok")
        self.assertIsNone(previous)
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        second, previous = self.accept("ok again")
        self.assertNotEqual(first["tree"], second["tree"])
        self.assertEqual(previous, first)
        state = self.state()
        self.assertEqual(state[acceptance.STAGE], second)
        events = [e for e in state["events"] if e.get("stage") == acceptance.STAGE]
        self.assertEqual([e["tree"] for e in events], [first["tree"], second["tree"]])
        self.assertEqual([e["status"] for e in events], ["accepted", "accepted"])
        self.assertIsNone(events[0]["replaces"])
        self.assertEqual(events[1]["replaces"], first["tree"])
        self.assertEqual(events[1]["note"], "ok again")
        self.assertEqual((events[1]["reviewed"], events[1]["tested"]), ("unknown", "unknown"))

    def test_the_entry_has_exactly_its_keys(self):
        entry, _ = self.accept("ok")
        self.assertEqual(set(entry), {"tree", "head", "accepted_at", "note", "reviewed", "tested"})
        self.assertEqual(entry["head"], self.git("rev-parse", "HEAD").stdout.strip())


class TestSurvival(AcceptanceCase):
    def test_other_state_writers_keep_the_key(self):
        entry, _ = self.accept("ok")
        self.workspace.record_event("implementer", "ok", {"provider": "mock"})
        self.assertEqual(acceptance.entry_of(self.state()), entry)
        approval.record(self.workspace, "0" * 64, [], None, None, False)
        state = self.state()
        self.assertEqual(acceptance.entry_of(state), entry)
        self.assertIn(approval.STAGE, state)


class TestCurrent(AcceptanceCase):
    def test_matching_and_changed(self):
        self.accept()
        info = acceptance.current(self.workspace)
        assert info is not None
        self.assertIs(info["matches_working_tree"], True)
        self.assertEqual(info["changed_since"], [])
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        info = acceptance.current(self.workspace)
        assert info is not None
        self.assertIs(info["matches_working_tree"], False)
        self.assertEqual(info["changed_since"], ["app.py"])

    def test_git_failing_is_none(self):
        self.accept()
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        with mock.patch.object(acceptance, "diff_paths", return_value=None):
            info = acceptance.current(self.workspace)
        assert info is not None
        self.assertIsNone(info["matches_working_tree"])
        self.assertIsNone(info["changed_since"])
        with mock.patch.object(acceptance, "working_tree", return_value=""):
            info = acceptance.current(self.workspace)
        assert info is not None
        self.assertIsNone(info["matches_working_tree"])

    def track_the_workspace(self):
        self.workspace.record_event("implementer", "ok")
        self.git("add", "-f", self.workspace.relative(self.workspace.dir))
        self.git("commit", "-qm", "track the workspace")

    def test_a_tracked_workspace_rewritten_by_the_acceptance_still_matches(self):
        self.track_the_workspace()
        entry, _ = self.accept()
        self.assertNotEqual(self.tree(), entry["tree"])  # record() rewrote the tracked state.json
        info = present(acceptance.current(self.workspace))
        self.assertIs(info["matches_working_tree"], True)
        self.assertEqual(info["changed_since"], [])
        # Committing the record makes the commit's tree differ too: still a match.
        self.commit_all("accepted")
        head = acceptance.resolve_tree(self.root, "HEAD")
        self.assertNotEqual(head, entry["tree"])
        self.assertEqual(acceptance.check(self.workspace, entry, head), {"matches": True, "files": []})

    def test_a_change_outside_the_workspace_is_listed_alone(self):
        self.track_the_workspace()
        entry, _ = self.accept()
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        info = present(acceptance.current(self.workspace))
        self.assertIs(info["matches_working_tree"], False)
        self.assertEqual(info["changed_since"], ["app.py"])
        self.commit_all("changed")
        head = acceptance.resolve_tree(self.root, "HEAD")
        self.assertEqual(
            acceptance.check(self.workspace, entry, head), {"matches": False, "files": ["app.py"]}
        )

    def test_a_project_config_change_is_not_a_match(self):
        self.track_the_workspace()
        entry, _ = self.accept()
        self.write(CONFIG, "version: 1\n")
        info = present(acceptance.current(self.workspace))
        self.assertIs(info["matches_working_tree"], False)
        self.assertEqual(info["changed_since"], [CONFIG])
        self.commit_all("config")
        head = acceptance.resolve_tree(self.root, "HEAD")
        self.assertEqual(acceptance.check(self.workspace, entry, head), {"matches": False, "files": [CONFIG]})

    def test_shared_workspace_files_and_other_workflows_still_count(self):
        self.track_the_workspace()
        entry, _ = self.accept()
        container = self.workspace.relative(self.workspace.container)
        shared = [
            container + "/current.json",
            container + "/projects/demo/state.json",
            container + "/workflows/other/state.json",
        ]
        for name in shared:
            self.write(name, "{}\n")
            self.git("add", "-f", name)
        self.git("commit", "-qm", "shared workspace files")
        # Once tracked they are in the working tree too, and status counts them.
        info = present(acceptance.current(self.workspace))
        self.assertIs(info["matches_working_tree"], False)
        self.assertEqual(info["changed_since"], sorted(shared))
        head = acceptance.resolve_tree(self.root, "HEAD")
        self.assertEqual(
            acceptance.check(self.workspace, entry, head), {"matches": False, "files": sorted(shared)}
        )
        self.assertEqual(acceptance.outside_workspace(self.workspace, shared), shared)

    def test_a_backslash_in_a_name_is_not_a_separator(self):
        dir_name = self.workspace.relative(self.workspace.dir)
        container = self.workspace.relative(self.workspace.container)
        sibling = dir_name + "\\outside.py"  # a file directly under workflows/, not in this workflow
        self.assertFalse(review_snapshot.in_workspace(sibling, self.workspace))
        self.assertTrue(review_snapshot.in_workspace(dir_name + "/state.json", self.workspace))
        name = container + "\\x"
        self.assertEqual(acceptance.outside_workspace(self.workspace, [name]), [name])
        inside = dir_name + "/state.json"
        self.assertEqual(acceptance.outside_workspace(self.workspace, [inside, "app.py"]), ["app.py"])

    def test_no_acceptance_writes_no_tree(self):
        with mock.patch.object(acceptance, "working_tree") as written:
            self.assertIsNone(acceptance.current(self.workspace))
        written.assert_not_called()


class TestMalformedKey(AcceptanceCase):
    def assert_no_acceptance(self, value):
        state = self.state()
        state[acceptance.STAGE] = value
        self.workspace.write_state(state)
        state = self.state()
        self.assertIsNone(acceptance.entry_of(state))
        with mock.patch.object(acceptance, "working_tree") as written:
            self.assertIsNone(acceptance.current(self.workspace, state))
            self.assertIsNone(acceptance.current(self.workspace))
        written.assert_not_called()

    def test_a_string_is_no_acceptance(self):
        self.assert_no_acceptance("x")

    def test_a_tree_that_is_not_hex_is_no_acceptance(self):
        self.assert_no_acceptance({"tree": "HEAD", "accepted_at": "2026-01-01T00:00:00Z"})
        self.assert_no_acceptance({"tree": "G" * 40})
        self.assert_no_acceptance({"tree": None})

    def test_a_forged_event_is_no_acceptance(self):
        self.workspace.record_event(acceptance.STAGE, "accepted", {"tree": self.tree()})
        self.assertIsNone(acceptance.entry_of(self.state()))
        self.assertIsNone(acceptance.current(self.workspace))


class TestResolveTree(AcceptanceCase):
    def test_an_option_is_refused(self):
        for rev in ("-x", "--output=x", ""):
            with self.assertRaises(acceptance.AcceptanceError):
                acceptance.resolve_tree(self.root, rev)

    def test_an_unknown_ref_is_empty(self):
        self.assertEqual(acceptance.resolve_tree(self.root, "nosuchref"), "")

    def test_output_that_is_not_a_hex_id_is_empty(self):
        with mock.patch.object(ws, "git", return_value=(0, "not-a-tree\n", "")) as git:
            self.assertEqual(acceptance.resolve_tree(self.root, "HEAD"), "")
        self.assertEqual(git.call_args[0][1], self.root)

    def test_head_and_a_tree_id_resolve(self):
        head_tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
        self.assertEqual(acceptance.resolve_tree(self.root, "HEAD"), head_tree)
        self.assertEqual(acceptance.resolve_tree(self.root, head_tree), head_tree)


class TestDiffPaths(AcceptanceCase):
    def test_an_unknown_tree_is_none(self):
        missing = "1234567890" * 4
        self.assertIsNone(acceptance.diff_paths(self.root, missing, self.tree()))

    def test_equal_ids_are_empty_without_git(self):
        tree = self.tree()
        with mock.patch.object(ws, "git_bytes") as git:
            self.assertEqual(acceptance.diff_paths(self.root, tree, tree), [])
        git.assert_not_called()

    def test_check_with_git_failing_is_not_a_match(self):
        entry = {"tree": self.tree()}
        self.write("app.py", "changed\n")
        other = self.tree()
        self.assertEqual(
            acceptance.check(self.workspace, entry, entry["tree"]), {"matches": True, "files": []}
        )
        self.assertEqual(
            acceptance.check(self.workspace, entry, other), {"matches": False, "files": ["app.py"]}
        )
        with mock.patch.object(acceptance, "diff_paths", return_value=None):
            self.assertEqual(
                acceptance.check(self.workspace, entry, other), {"matches": False, "files": None}
            )

    def test_every_helper_runs_at_the_repository_root(self):
        """Called from elsewhere, each git call is still made at ``root``."""
        accepted = self.tree()
        self.write("app.py", "changed\n")
        os.chdir(self.tmp)
        with (
            mock.patch.object(ws, "git", wraps=ws.git) as git,
            mock.patch.object(ws, "git_bytes", wraps=ws.git_bytes) as git_bytes,
        ):
            other = acceptance.working_tree(self.root)
            self.assertTrue(other)
            self.assertTrue(acceptance.resolve_tree(self.root, "HEAD"))
            self.assertTrue(acceptance.head_commit(self.root))
            self.assertEqual(acceptance.diff_paths(self.root, accepted, other), ["app.py"])
        calls = git.call_args_list + git_bytes.call_args_list
        self.assertTrue(git_bytes.call_args_list)
        for call in calls:
            cwd = call.kwargs.get("cwd", call.args[1] if len(call.args) > 1 else None)
            self.assertEqual(cwd, self.root, call)


# --------------------------------------------------------------------------- the commands

NO_ACCEPTANCE = "no acceptance recorded for workflow %s: ask the user, then workflow accept"


class CommandCase(AcceptanceCase):
    def cli_accept(self, *extra):
        code, out, err = run_cli("workflow", "accept", *extra)
        self.assertEqual(code, 0, err)
        return out

    def accept_json(self, *extra):
        return json.loads(self.cli_accept("--json", *extra))

    def check(self, rev="HEAD", *extra):
        return run_cli("workflow", "check-accepted", rev, *extra)

    def check_json(self, rev="HEAD"):
        code, out, err = self.check(rev, "--json")
        return code, json.loads(out), err

    def edit(self):
        self.write("app.py", "def add(a, b):\n    return a - b\n")


class TestAcceptCommand(CommandCase):
    def test_the_json_is_the_entry_with_the_workflow_and_what_it_replaced(self):
        payload = self.accept_json("--note", "ok")
        self.assertEqual(
            set(payload),
            {"tree", "head", "accepted_at", "note", "reviewed", "tested", "workflow", "replaced"},
        )
        self.assertEqual(payload["tree"], self.tree())
        self.assertEqual(payload["head"], self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual(payload["note"], "ok")
        self.assertEqual(payload["workflow"], self.workspace.workflow)
        self.assertIsNone(payload["replaced"])
        self.assertEqual(present(acceptance.entry_of(self.state()))["tree"], payload["tree"])

    def test_the_text_names_the_tree_and_both_relations(self):
        out = self.cli_accept()
        lines = out.splitlines()
        self.assertEqual(
            lines[0], "accepted tree %s for workflow %s" % (self.tree()[:12], self.workspace.workflow)
        )
        self.assertEqual(lines[1], "Reviewed: %s" % acceptance.REVIEWED_UNKNOWN)
        self.assertEqual(lines[2], "Tested: %s" % acceptance.TESTED_UNKNOWN)
        self.assertEqual(len(lines), 3)

    def test_a_difference_from_the_reviewed_snapshot_is_printed_not_refused(self):
        # A snapshot of no change is empty and refused, so review a change first.
        self.write("app.py", "def add(a, b):\n    return a * b\n")
        self.snapshot()
        self.edit()
        out = self.cli_accept()
        self.assertIn(
            "Reviewed: 1 file(s) changed since the last reviewed snapshot: app.py", out.splitlines()
        )
        self.assertIsNotNone(acceptance.entry_of(self.state()))

    def test_accepting_again_names_the_replaced_tree_and_time(self):
        first = self.accept_json()
        self.edit()
        out = self.cli_accept()
        self.assertIn(
            "replaces the acceptance of tree %s at %s" % (first["tree"][:12], first["accepted_at"]),
            out.splitlines(),
        )
        self.write("app.py", "third\n")
        payload = self.accept_json()
        self.assertEqual(set(payload["replaced"]), {"tree", "accepted_at"})
        self.assertNotEqual(payload["replaced"]["tree"], first["tree"])

    def test_a_note_with_a_line_break_records_nothing(self):
        code, out, err = run_cli("workflow", "accept", "--note", "yes\nship it")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("one line", err)
        self.assertIsNone(acceptance.entry_of(self.state()))

    def test_no_tree_written_records_nothing(self):
        with mock.patch.object(acceptance, "working_tree", return_value=""):
            code, out, err = run_cli("workflow", "accept")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("git could not write the working tree", err)
        self.assertIsNone(acceptance.entry_of(self.state()))


class TestCheckAccepted(CommandCase):
    def test_everything_committed_matches(self):
        self.edit()
        self.write("new.py", "x = 1\n")
        accepted = self.accept_json()["tree"]
        self.commit_all("accepted")
        code, out, err = self.check()
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "matches the accepted tree %s\n" % accepted[:12])
        code, payload, _ = self.check_json()
        self.assertEqual(code, 0)
        self.assertEqual(
            set(payload), {"matches", "rev", "rev_tree", "accepted_tree", "accepted_at", "files", "workflow"}
        )
        self.assertEqual(
            (
                payload["matches"],
                payload["rev"],
                payload["rev_tree"],
                payload["accepted_tree"],
                payload["files"],
            ),
            (True, "HEAD", accepted, accepted, []),
        )

    def track_the_workspace(self):
        self.workspace.record_event("implementer", "ok")
        self.git("add", "-f", self.workspace.relative(self.workspace.dir))
        self.git("commit", "-qm", "track the workspace")

    def test_a_tracked_workspace_committed_after_accepting_matches(self):
        self.track_the_workspace()
        accepted = self.accept_json()["tree"]
        self.commit_all("accepted")
        code, out, err = self.check()
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "matches the accepted tree %s\n" % accepted[:12])
        code, payload, _ = self.check_json()
        self.assertEqual(code, 0)
        self.assertIs(payload["matches"], True)
        self.assertEqual(payload["files"], [])
        self.assertNotEqual(payload["rev_tree"], payload["accepted_tree"])

    def test_a_tracked_workspace_with_a_changed_file_lists_only_that_file(self):
        self.track_the_workspace()
        self.cli_accept()
        self.edit()
        self.commit_all("changed")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["differs from the accepted tree in 1 file(s):", "  app.py"])
        code, payload, _ = self.check_json()
        self.assertEqual(code, 1)
        self.assertIs(payload["matches"], False)
        self.assertEqual(payload["files"], ["app.py"])

    def test_an_untracked_file_left_out_of_the_commit_is_listed(self):
        self.edit()
        self.write("new.py", "x = 1\n")
        self.cli_accept()
        self.git("commit", "-qam", "tracked only")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines(), ["differs from the accepted tree in 1 file(s):", "  new.py"])

    def test_an_added_and_a_deleted_file_are_listed(self):
        self.write("other.py", "y = 2\n")
        self.commit_all("other")
        self.cli_accept()
        self.write("added.py", "z = 3\n")
        os.unlink(os.path.join(self.project, "other.py"))
        self.commit_all("changed after")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("differs from the accepted tree in 2 file(s):", out.splitlines())
        code, payload, _ = self.check_json()
        self.assertEqual(code, 1)
        self.assertIs(payload["matches"], False)
        self.assertEqual(sorted(payload["files"]), ["added.py", "other.py"])

    def test_a_branch_updated_with_main_fails_until_accepted_again(self):
        self.git("branch", "base")
        self.git("checkout", "-q", "-b", "feature")
        self.edit()
        self.commit_all("feature")
        self.cli_accept()
        self.assertEqual(self.check()[0], 0)
        self.git("checkout", "-q", "base")
        self.write("b.py", "b = 1\n")
        self.commit_all("main moves")
        self.git("checkout", "-q", "feature")
        self.git("merge", "-q", "--no-edit", "base")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines()[1:], ["  b.py"])
        self.cli_accept()
        self.assertEqual(self.check()[0], 0)

    def test_a_revision_that_names_no_tree_is_a_usage_error(self):
        self.cli_accept()
        code, out, err = self.check("nosuchref")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("nosuchref", err)
        code, out, _ = run_cli("workflow", "check-accepted", "--", "-x")
        self.assertEqual((code, out), (2, ""))
        with self.assertRaises(SystemExit) as caught:
            run_cli("workflow", "check-accepted", "-x")
        self.assertEqual(caught.exception.code, 2)

    def test_an_unknown_accepted_tree_differs_and_lists_nothing(self):
        self.cli_accept()
        state = self.state()
        state[acceptance.STAGE]["tree"] = "1234567890" * 4
        self.workspace.write_state(state)
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(out, "differs from the accepted tree; could not list the files (git)\n")
        code, payload, _ = self.check_json()
        self.assertEqual(code, 1)
        self.assertIs(payload["matches"], False)
        self.assertIsNone(payload["files"])

    def test_git_failing_to_list_with_different_ids_is_still_exit_1(self):
        self.cli_accept()
        self.edit()
        self.commit_all("changed")
        with mock.patch.object(acceptance, "diff_paths", return_value=None):
            code, out, _ = self.check()
        self.assertEqual(code, 1)
        self.assertIn("could not list the files (git)", out)

    def assert_not_accepted(self):
        message = NO_ACCEPTANCE % self.workspace.workflow
        for extra in ((), ("--json",)):
            with self.subTest(extra=extra):
                code, out, err = self.check("HEAD", *extra)
                self.assertEqual(code, acceptance.EXIT_NOT_ACCEPTED)
                self.assertEqual(out, "")
                self.assertEqual(err.strip(), message)

    def test_no_acceptance_is_exit_8_with_nothing_on_stdout(self):
        self.assert_not_accepted()

    def test_a_malformed_key_is_exit_8_too(self):
        for value in ("x", {"tree": "HEAD"}):
            state = self.state()
            state[acceptance.STAGE] = value
            self.workspace.write_state(state)
            self.assert_not_accepted()

    def test_a_subdirectory_behaves_as_the_root(self):
        sub = os.path.join(self.project, "sub")
        self.write("sub/mod.py", "m = 1\n")
        code, out, err = run_cli("--cwd", sub, "workflow", "accept", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["tree"], self.tree())
        self.assertEqual(present(acceptance.entry_of(self.state()))["tree"], payload["tree"])
        self.commit_all("sub")
        code, out, err = run_cli("--cwd", sub, "workflow", "check-accepted", "HEAD")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "matches the accepted tree %s\n" % payload["tree"][:12])

    def hash_blob(self, content: bytes) -> str:
        done = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.project,
            input=content,
            capture_output=True,
            check=True,
        )
        return done.stdout.decode("ascii").strip()

    def test_untrusted_names_are_escaped_one_per_line(self):
        """Built with plumbing only, so no such file is ever made: runs on Windows."""
        self.cli_accept()
        blob = self.hash_blob(b"x = 1\n")
        listing = b"".join(
            b"100644 blob %s\t%s\0" % (blob.encode("ascii"), name) for name in (b"\x1b[2Jc.py", b"a\nb.py")
        )
        done = subprocess.run(
            ["git", "mktree", "-z"], cwd=self.project, input=listing, capture_output=True, check=True
        )
        tree = done.stdout.decode("ascii").strip()
        code, out, _ = self.check(tree)
        self.assertEqual(code, 1)
        lines = out.splitlines()
        self.assertIn("  a\\x0ab.py", lines)
        self.assertIn("  \\x1b[2Jc.py", lines)
        self.assertNotIn("\x1b", out)
        code, payload, _ = self.check_json(tree)
        self.assertEqual(code, 1)
        self.assertIn("a\\x0ab.py", payload["files"])
        self.assertIn("\\x1b[2Jc.py", payload["files"])
        self.assertFalse([name for name in payload["files"] if "\n" in name or "\x1b" in name])

    def test_the_text_lists_twenty_and_the_json_all(self):
        self.cli_accept()
        for index in range(25):
            self.write("many/f%02d.py" % index, "v = %d\n" % index)
        self.commit_all("many")
        code, out, _ = self.check()
        self.assertEqual(code, 1)
        lines = out.splitlines()
        self.assertEqual(lines[0], "differs from the accepted tree in 25 file(s):")
        self.assertEqual(len(lines), 1 + 20 + 1)
        self.assertEqual(lines[-1], "  and 5 more")
        code, payload, _ = self.check_json()
        self.assertEqual(len(payload["files"]), 25)


@unittest.skipUnless(has_git(), "git is required")
class TestNoCommits(IsolatedCase):
    def test_head_is_null_and_the_tree_id_itself_matches(self):
        self.init_git_repo()
        self.write("app.py", "x = 1\n")
        code, out, err = run_cli("workflow", "accept", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertIsNone(payload["head"])
        code, out, err = run_cli("workflow", "check-accepted", payload["tree"])
        self.assertEqual(code, 0, err)


class TestForgedEvent(CommandCase):
    def test_state_record_refuses_the_stage(self):
        code, out, err = run_cli("state", "record", acceptance.STAGE, "ok")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("the acceptance is recorded by workflow accept only", err)
        self.assertNotIn(acceptance.STAGE, [e.get("stage") for e in self.state().get("events", [])])

    def test_an_event_appended_by_hand_is_no_acceptance(self):
        self.workspace.record_event(acceptance.STAGE, "accepted", {"tree": self.tree()})
        self.assertIsNone(acceptance.current(self.workspace))
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)["acceptance"])
        code, out, err = run_cli("summary", "--json")
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertNotIn(acceptance.STAGE, summary["stages"])
        self.assertIsNone(summary["acceptance"])
        self.assertEqual(self.check()[0], acceptance.EXIT_NOT_ACCEPTED)


class TestNotAGitRepository(IsolatedCase):
    def test_accept_records_nothing_and_check_is_a_usage_error(self):
        code, out, err = run_cli("workflow", "accept")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("not a git repository", err)
        self.assertNotIn(acceptance.STAGE, self.cli_workspace().read_state())
        code, out, _ = run_cli("workflow", "check-accepted", "HEAD")
        self.assertEqual((code, out), (2, ""))


class TestRelationGitFailure(AcceptanceCase):
    PRUNED = "1234567890" * 4

    def test_a_tree_git_cannot_diff_against_is_unknown_with_the_tree(self):
        tree = self.tree()
        with mock.patch.object(acceptance, "diff_paths", return_value=None):
            info = acceptance.relation(self.workspace, tree, self.PRUNED)
        self.assertEqual(info["state"], acceptance.UNKNOWN)
        self.assertEqual(info["tree"], self.PRUNED)
        self.assertIsNone(info["files"])
        self.assertIsNone(info["orchestrator_files"])
        self.assertEqual(
            acceptance.relation_text(info, acceptance.REVIEWED_SUBJECT, acceptance.REVIEWED_UNKNOWN),
            acceptance.GIT_UNKNOWN,
        )

    def test_a_pruned_tested_tree_is_unknown_with_the_tree(self):
        self.record_test(self.PRUNED)
        info = acceptance.tested_relation(self.workspace, self.tree())
        self.assertEqual(info["state"], acceptance.UNKNOWN)
        self.assertEqual(info["tree"], self.PRUNED)
        self.assertIsNone(info["files"])

    def test_relation_text_caps_a_long_list(self):
        files = ["f%02d.py" % index for index in range(25)]
        info = {"state": acceptance.CHANGED, "tree": "x", "files": files, "orchestrator_files": []}
        text = acceptance.relation_text(info, acceptance.REVIEWED_SUBJECT, acceptance.REVIEWED_UNKNOWN)
        self.assertTrue(text.startswith("25 file(s) changed since"))
        self.assertTrue(text.endswith("and 5 more"))
        self.assertNotIn("f20.py", text)


class TestAcceptCliEdges(CommandCase):
    def test_a_credential_note_is_redacted_in_the_output_and_the_state(self):
        secret = "sk-" + "a1b2c3d4e5f6a7b8c9d0e1f2"
        payload = self.accept_json("--note", "yes " + secret)
        self.assertNotIn(secret, payload["note"])
        self.assertNotIn(secret, json.dumps(self.state()))

    def test_an_empty_note_is_none(self):
        payload = self.accept_json("--note", "")
        self.assertIsNone(payload["note"])
        self.assertIsNone(present(acceptance.entry_of(self.state()))["note"])

    def test_a_bad_revision_with_no_acceptance_is_exit_2(self):
        code, out, err = self.check("nosuchref")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("nosuchref", err)


class TestDirtySubmodule(AcceptanceCase):
    def make_submodule(self):
        origin = os.path.join(self.tmp, "sub-origin")
        os.makedirs(origin)
        steps = (
            ("init", "-q"),
            ("config", "user.email", "t@example.com"),
            ("config", "user.name", "t"),
        )
        for args in steps:
            subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True)
        with open(os.path.join(origin, "lib.py"), "w", encoding="utf-8") as handle:
            handle.write("x = 1\n")
        for args in (("add", "-A"), ("commit", "-q", "-m", "lib")):
            subprocess.run(["git", *args], cwd=origin, check=True, capture_output=True)
        done = subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", origin, "vendor"],
            cwd=self.project,
            capture_output=True,
        )
        if done.returncode != 0:
            self.skipTest("git submodule add unavailable")
        self.commit_all("add submodule")

    def test_uncommitted_submodule_edits_refuse_acceptance(self):
        self.make_submodule()
        self.assertEqual(acceptance.dirty_submodules(self.root), [])
        self.write("vendor/lib.py", "x = 2\n")
        self.assertEqual(acceptance.dirty_submodules(self.root), ["vendor"])
        code, out, err = run_cli("workflow", "accept")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("vendor", err)
        self.assertIsNone(acceptance.entry_of(self.state()))

    def test_untracked_submodule_files_refuse_acceptance(self):
        self.make_submodule()
        self.write("vendor/new.py", "y = 1\n")
        self.assertEqual(acceptance.dirty_submodules(self.root), ["vendor"])

    def test_without_a_gitlink_in_the_index_no_status_is_run(self):
        # No submodule: the index answers, and the whole-tree status is skipped.
        self.write("untracked.py", "z = 1\n")
        calls = []
        real = ws.git_bytes

        def recording(args, root, *rest, **kwargs):
            calls.append(args[0])
            return real(args, root, *rest, **kwargs)

        with mock.patch.object(ws, "git_bytes", recording):
            self.assertEqual(acceptance.dirty_submodules(self.root), [])
        self.assertEqual(calls, ["ls-files"])

    def test_an_index_git_cannot_read_is_not_clean(self):
        with mock.patch.object(ws, "git_bytes", return_value=(128, b"", b"fatal")):
            self.assertIsNone(acceptance.dirty_submodules(self.root))

    def test_a_deleted_gitmodules_does_not_hide_the_edits(self):
        self.make_submodule()
        os.remove(os.path.join(self.project, ".gitmodules"))
        self.write("vendor/lib.py", "x = 2\n")
        self.assertEqual(acceptance.dirty_submodules(self.root), ["vendor"])

    def test_current_does_not_say_the_tree_matches_over_submodule_edits(self):
        self.make_submodule()
        self.accept()
        before = acceptance.current(self.workspace)
        assert before is not None
        self.assertIs(before["matches_working_tree"], True)
        self.assertEqual(before["dirty_submodules"], [])
        self.write("vendor/lib.py", "x = 2\n")
        after = acceptance.current(self.workspace)
        assert after is not None
        self.assertIsNone(after["matches_working_tree"])
        self.assertIsNone(after["changed_since"])
        self.assertEqual(after["dirty_submodules"], ["vendor"])

    def test_current_with_submodules_git_cannot_check_is_not_a_match(self):
        self.accept()
        with mock.patch.object(acceptance, "dirty_submodules", return_value=None):
            info = acceptance.current(self.workspace)
        assert info is not None
        self.assertIsNone(info["matches_working_tree"])
        self.assertIsNone(info["changed_since"])
        self.assertIsNone(info["dirty_submodules"])

    def test_accept_refuses_when_git_cannot_check_the_submodules(self):
        with mock.patch.object(acceptance, "dirty_submodules", return_value=None):
            code, out, err = run_cli("workflow", "accept")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("could not check the submodules", err)
        self.assertIsNone(acceptance.entry_of(self.state()))


if __name__ == "__main__":
    unittest.main()
