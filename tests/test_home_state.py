"""``home_state``: the records 2.0 keeps outside the repository (T2 plan 4a, 4c; T2-N22).

Temp paths are never assumed resolved (macOS ``/private/var``, Windows 8.3
names): every comparison goes through ``os.path.realpath``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from typing import Any, List
from unittest import mock

from helpers import IsolatedCase, has_git

from orchestra import changeset, execution_tree, home_state, verified
from orchestra import workspace as ws


def real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


class HomeCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()


class TestTheRepoId(HomeCase):
    """T2-N22: one id per repository, the same from every worktree of it."""

    def test_the_common_dir_of_the_main_tree(self):
        self.assertEqual(real(home_state.common_dir(self.project)), real(os.path.join(self.project, ".git")))
        sub = os.path.join(self.project, "a", "b")
        os.makedirs(sub)
        self.assertEqual(home_state.repo_id(sub), home_state.repo_id(self.project))

    def test_the_id_is_sixteen_hex_digits_of_the_real_common_dir(self):
        found = home_state.repo_id(self.project)
        self.assertRegex(found, r"^[0-9a-f]{16}$")
        self.assertEqual(found, home_state.repo_id_of(os.path.realpath(os.path.join(self.project, ".git"))))

    @unittest.skipUnless(has_git(), "git is required")
    def test_a_linked_worktree_has_the_main_trees_id(self):
        self.write("a.txt", "x\n")
        self.commit_all("init")
        linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", linked)
        self.assertEqual(real(home_state.common_dir(linked)), real(os.path.join(self.project, ".git")))
        self.assertEqual(home_state.repo_id(linked), home_state.repo_id(self.project))

    def test_another_repository_has_another_id(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(os.path.join(other, ".git"))
        self.assertNotEqual(home_state.repo_id(other), home_state.repo_id(self.project))

    def test_no_git_process_is_started(self):
        with (
            mock.patch.object(ws, "git", side_effect=AssertionError("git ran")),
            mock.patch.object(subprocess, "run", side_effect=AssertionError("a process ran")),
            mock.patch.object(subprocess, "Popen", side_effect=AssertionError("a process ran")),
        ):
            home_state.open_store(self.project)

    def test_outside_a_repository_is_refused(self):
        with (
            mock.patch.object(home_state.os.path, "lexists", return_value=False),
            self.assertRaises(home_state.HomeStateError),
        ):
            home_state.common_dir(self.tmp)

    def test_a_gitdir_file_without_a_commondir_is_its_own_common_dir(self):
        """A submodule's ``.git`` file names a git dir that is not shared."""
        sub = os.path.join(self.tmp, "sub")
        own = os.path.join(self.tmp, "modules", "sub")
        os.makedirs(sub)
        os.makedirs(own)
        with open(os.path.join(sub, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: %s\n" % os.path.relpath(own, sub))
        self.assertEqual(real(home_state.common_dir(sub)), real(own))

    def test_a_directory_a_file_names_is_asked_about_first(self):
        """The git dir before its ``commondir`` is read, then the common directory."""
        sub, own, shared = (os.path.join(self.tmp, name) for name in ("sub", "own", "shared"))
        os.makedirs(sub)
        os.makedirs(own)
        ws.write_text(os.path.join(sub, ".git"), "gitdir: %s\n" % own)
        ws.write_text(os.path.join(own, "commondir"), "%s\n" % shared)
        asked: List[str] = []

        def refusing(refused: str) -> Any:
            asked.clear()
            return lambda path: bool(asked.append(path) or path != refused)

        self.assertEqual(home_state.common_dir(sub, refusing("")), shared)
        self.assertEqual(asked, [own, shared])
        for refused, expected in ((own, [own]), (shared, [own, shared])):
            with self.subTest(refused=refused):
                with self.assertRaises(home_state.HomeStateError):
                    home_state.repo_id(sub, refusing(refused))
                self.assertEqual(asked, expected)


@unittest.skipUnless(has_git(), "git is required")
class TestTheMainCheckout(HomeCase):
    """``main_checkout``: a linked worktree's main checkout, only when git's pointers agree both ways."""

    def setUp(self):
        super().setUp()
        self.write("a.txt", "x\n")
        self.commit_all("init")
        self.linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", self.linked)
        self.git_dir = os.path.join(self.project, ".git", "worktrees", "linked")

    def forged(self, name: str, pointer: str) -> str:
        """A directory whose ``.git`` file names ``pointer``."""
        path = os.path.join(self.tmp, name)
        os.makedirs(path)
        ws.write_text(os.path.join(path, ".git"), "gitdir: %s\n" % pointer)
        return path

    def test_a_linked_worktree_has_one_and_a_main_checkout_none(self):
        self.assertEqual(real(home_state.main_checkout(self.linked) or ""), real(self.project))
        self.assertIsNone(home_state.main_checkout(self.project))
        self.assertIsNone(home_state.main_checkout(self.tmp))

    def test_a_forged_pointer_borrows_nothing(self):
        made_up = os.path.join(self.tmp, "made-up", "worktrees", "x")
        inside = self.forged("inside", os.path.join("own", "worktrees", "x"))
        for git_dir, owner in (
            (made_up, os.path.join(self.tmp, "a-made-up-git-dir")),
            (os.path.join(inside, "own", "worktrees", "x"), inside),
        ):
            # It says the trusted repository's is its common directory, and points back to its owner.
            os.makedirs(git_dir)
            ws.write_text(os.path.join(git_dir, "commondir"), os.path.join(self.project, ".git") + "\n")
            ws.write_text(os.path.join(git_dir, "gitdir"), os.path.join(owner, ".git") + "\n")
        rows = {
            "the trusted .git": self.forged("the-git", os.path.join(self.project, ".git")),
            "one of its worktrees": self.forged("a-worktree", self.git_dir),
            "a git dir that is not there": self.forged("nothing", os.path.join(self.git_dir, "no")),
            "a made-up git dir": self.forged("a-made-up-git-dir", made_up),
            "a made-up git dir inside it": inside,
        }
        for what, path in rows.items():
            with self.subTest(what):
                self.assertIsNone(home_state.main_checkout(path))

    def test_a_link_to_a_worktrees_git_file_borrows_nothing(self):
        path = os.path.join(self.tmp, "link")
        os.makedirs(path)
        try:
            os.symlink(os.path.join(self.linked, ".git"), os.path.join(path, ".git"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.assertIsNone(home_state.main_checkout(path))

    def test_a_submodule_and_a_bare_repositorys_worktree_have_none(self):
        module = os.path.join(self.project, ".git", "modules", "sub")
        os.makedirs(module)
        self.assertIsNone(home_state.main_checkout(self.forged("sub", module)))
        bare = os.path.join(self.tmp, "bare.git")
        self.git("clone", "-q", "--bare", self.project, bare)
        tree = os.path.join(self.tmp, "bare-tree")
        self.git("--git-dir", bare, "worktree", "add", "-q", "--detach", tree)
        self.assertIsNone(home_state.main_checkout(tree))

    def test_a_relative_gitdir_still_works(self):
        """As ``worktree.useRelativePaths`` writes both files; not every git here has the setting."""
        # Of resolved paths: a link in the temp path would make `..` lead elsewhere.
        tree, git_dir = os.path.realpath(self.linked), os.path.realpath(self.git_dir)
        ws.write_text(os.path.join(tree, ".git"), "gitdir: %s\n" % os.path.relpath(git_dir, tree))
        back = os.path.relpath(os.path.join(tree, ".git"), git_dir)
        ws.write_text(os.path.join(git_dir, "gitdir"), back + "\n")
        self.assertEqual(real(home_state.main_checkout(tree) or ""), real(self.project))


class TestTheHomeIsOutsideTheRepository(HomeCase):
    """T2-N22: a home a role could write is refused."""

    def test_the_default_test_home_is_accepted(self):
        store = home_state.open_store(self.project)
        self.assertEqual(real(store.home), real(self.config_home))
        self.assertEqual(real(store.base), real(os.path.join(self.config_home, "repos", store.repo_id)))

    def test_a_home_inside_the_workspace_is_refused(self):
        for inside in (self.project, os.path.join(self.project, ".ai", "home")):
            with self.subTest(home=inside), self.assertRaises(home_state.HomeStateError) as caught:
                home_state.open_store(self.project, inside)
            self.assertIn("DEV_ORCHESTRA2_HOME", str(caught.exception))

    def test_the_environment_variable_is_what_is_read(self):
        self.set_env("DEV_ORCHESTRA2_HOME", os.path.join(self.project, "home"))
        with self.assertRaises(home_state.HomeStateError):
            home_state.open_store(self.project)

    @unittest.skipUnless(has_git(), "git is required")
    def test_a_home_inside_a_unit_worktree_or_the_main_tree_is_refused_from_the_worktree(self):
        self.write("a.txt", "x\n")
        self.commit_all("init")
        unit = os.path.join(self.tmp, "unit")
        self.git("worktree", "add", "-q", unit)
        for inside in (os.path.join(unit, "h"), os.path.join(self.project, "h")):
            with self.subTest(home=inside), self.assertRaises(home_state.HomeStateError):
                home_state.open_store(unit, inside)
        self.assertEqual(home_state.open_store(unit).repo_id, home_state.open_store(self.project).repo_id)

    def test_a_link_into_the_workspace_is_refused(self):
        target = os.path.join(self.project, "linked-home")
        os.makedirs(target)
        link = os.path.join(self.tmp, "home-link")
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        with self.assertRaises(home_state.HomeStateError):
            home_state.open_store(self.project, link)

    def test_the_check_is_verified_public_one(self):
        """F19: the refusal is ``verified.record_outside``'s, a public name, and nothing else's."""
        outside = os.path.join(self.tmp, "elsewhere")
        self.assertEqual(home_state.inside_refusal(outside, self.project), "")
        with mock.patch.object(verified, "record_outside", return_value=False) as asked:
            self.assertIn("DEV_ORCHESTRA2_HOME", home_state.inside_refusal(outside, self.project))
        asked.assert_called_once()


class TestTheRecords(HomeCase):
    def setUp(self):
        super().setUp()
        self.store = home_state.open_store(self.project)

    def test_the_layout(self):
        base = self.store.base
        self.assertEqual(self.store.workflow_path("w1"), os.path.join(base, "workflows", "w1.json"))
        self.assertEqual(self.store.gate_path("w1"), os.path.join(base, "gates", "w1.json"))
        self.assertEqual(self.store.stop_path, os.path.join(base, "stop.json"))
        self.assertEqual(self.store.live_dir, os.path.join(base, "live"))
        self.assertEqual(self.store.batch_dir("b1"), os.path.join(base, "batches", "b1"))
        for bad in ("", "..", "a/b", "a\\b", "c:x"):
            with self.subTest(name=bad), self.assertRaises(home_state.HomeStateError):
                self.store.workflow_path(bad)

    def test_a_workflow_is_recorded_once(self):
        self.assertIsNone(home_state.workflow_digests(self.store, "w1"))
        home_state.record_workflow(self.store, "w1", {"cast.json": "a" * 64})
        self.assertEqual(home_state.workflow_digests(self.store, "w1"), {"cast.json": "a" * 64})
        with self.assertRaises(home_state.HomeStateError):
            home_state.record_workflow(self.store, "w1", {"cast.json": "b" * 64})
        self.assertEqual(home_state.workflow_digests(self.store, "w1"), {"cast.json": "a" * 64})

    def test_file_digests(self):
        path = self.write("f.txt", "abc")
        self.assertEqual(
            home_state.file_sha256(path), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        )
        self.assertIsNone(home_state.file_sha256(os.path.join(self.project, "missing")))

    def test_a_gate_record_is_pinned(self):
        entry = {"sha256": "x", "note": "Approved."}
        self.assertEqual(home_state.gate_problem(self.store, "w1", "design_approval", None), "")
        self.assertIn(
            "not in the 2.0 home", home_state.gate_problem(self.store, "w1", "design_approval", entry)
        )
        home_state.record_gate(self.store, "w1", "design_approval", entry)
        self.assertEqual(home_state.gate_problem(self.store, "w1", "design_approval", dict(entry)), "")
        edited = dict(entry, note="Approved by nobody.")
        self.assertIn("differs", home_state.gate_problem(self.store, "w1", "design_approval", edited))
        self.assertIn("removed", home_state.gate_problem(self.store, "w1", "design_approval", None))
        # Another gate keeps the first.
        home_state.record_gate(self.store, "w1", "workflow_acceptance", {"a": 1})
        self.assertEqual(
            set(home_state.gate_digests(self.store, "w1")), {"design_approval", "workflow_acceptance"}
        )

    def test_a_stop_is_recorded_kept_and_cleared(self):
        self.assertIsNone(home_state.read_stop(self.store))
        home_state.record_stop(self.store, "ref", "w1", {"ref": "refs/heads/main"})
        home_state.record_stop(self.store, "protected", "w1", {"path": ".claude/settings.json"})
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual(stop["kind"], "ref")
        self.assertEqual([later["kind"] for later in stop["later"]], ["protected"])
        # The same stop again, the first or a later one, adds nothing; another workflow's does.
        home_state.record_stop(self.store, "ref", "w1", {"ref": "refs/heads/main"})
        home_state.record_stop(self.store, "protected", "w1", {"path": ".claude/settings.json"})
        home_state.record_stop(self.store, "ref", "w2", {"ref": "refs/heads/main"})
        stop = home_state.read_stop(self.store) or {}
        self.assertEqual([later["workflow"] for later in stop["later"]], ["w1", "w2"])
        self.assertTrue(home_state.clear_stop(self.store))
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertFalse(home_state.clear_stop(self.store))
        with self.assertRaises(ValueError):
            home_state.record_stop(self.store, "other", "w1", {})

    def test_t_p6_the_stop_kinds(self):
        """T-P6: every change-set kind is recorded; ``denied`` (T2's) is refused, and still read back."""
        self.assertEqual(
            home_state.STOP_KINDS, ("ref", "workflow", "survivor", *changeset.KINDS, home_state.PARTIAL_APPLY)
        )
        self.assertNotIn(home_state.PARTIAL_APPLY, changeset.KINDS)
        for kind in (*changeset.KINDS, home_state.PARTIAL_APPLY):
            with self.subTest(kind=kind):
                home_state.clear_stop(self.store)
                home_state.record_stop(self.store, kind, "w1", ["x"])
                self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), kind)
        home_state.clear_stop(self.store)
        with self.assertRaises(ValueError):
            home_state.record_stop(self.store, "denied", "w1", ["x"])
        # A stop recorded before T4 is read as it was written.
        os.makedirs(self.store.base, exist_ok=True)
        ws.write_json(self.store.stop_path, {"kind": "denied", "workflow": "w1", "detail": ["x"]})
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "denied")

    def test_an_unreadable_stop_is_a_stop(self):
        os.makedirs(self.store.base, exist_ok=True)
        with open(self.store.stop_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "unreadable")

    def test_a_batch_stop_flags_epoch_is_no_earlier_than_the_flag_was_visible(self):
        """F15: ``at_epoch`` is taken once the flag is on disk, so no git call before that is "after" it."""
        real_write = home_state.ws.write_json
        visible: List[float] = []

        def write_json(path: str, data: Any) -> None:
            real_write(path, data)
            if os.path.basename(path) == home_state.BATCH_STOP and not visible:
                time.sleep(0.05)  # wider than any clock's resolution
                visible.append(time.time())

        with mock.patch.object(home_state.ws, "write_json", write_json):
            entry = home_state.set_batch_stop(self.store, "b1", "ref", ["ref moved"])
        self.assertEqual(len(visible), 1)
        self.assertGreaterEqual(entry["at_epoch"], visible[0])
        self.assertEqual(
            (home_state.batch_stopped(self.store, "b1") or {}).get("at_epoch"), entry["at_epoch"]
        )

    def test_a_batch_stop_flag_is_set_once_under_its_lock(self):
        """4a: a stop sets its batch's flag, which the batch's other runs read before they apply anything."""
        self.assertIsNone(home_state.batch_stopped(self.store, "b1"))
        before = time.time()
        first = home_state.set_batch_stop(self.store, "b1", "ref", ["ref moved"])
        # The wall clock it was set by, which the batch's processes compare with.
        self.assertGreaterEqual(first["at_epoch"], before)
        self.assertLessEqual(first["at_epoch"], time.time())
        again = home_state.set_batch_stop(self.store, "b1", "denied", ["x"])
        self.assertEqual(again, first)
        self.assertEqual(home_state.batch_stopped(self.store, "b1"), first)
        self.assertEqual((home_state.batch_stopped(self.store, "b1") or {}).get("kind"), "ref")
        self.assertIsNone(home_state.batch_stopped(self.store, "b2"))
        with home_state.batch_lock(self.store, "b2") as directory:
            self.assertEqual(real(directory), real(self.store.batch_dir("b2")))
        flag = os.path.join(self.store.batch_dir("b2"), home_state.BATCH_STOP)
        with open(flag, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual((home_state.batch_stopped(self.store, "b2") or {}).get("kind"), "unreadable")


class TestLiveMarkers(HomeCase):
    """4c: a marker is live while its process is; dead ones are removed."""

    def setUp(self):
        super().setUp()
        self.store = home_state.open_store(self.project)
        self.container = os.path.join(self.project, ".ai")

    def write_marker(self, pid: int, started):
        os.makedirs(self.store.live_dir, exist_ok=True)
        ws.write_json(
            os.path.join(self.store.live_dir, "%d.json" % pid),
            {"pid": pid, "started": started, "stage": "design", "workflow": "w1"},
        )

    def test_a_hold_writes_the_marker_and_removes_it(self):
        path = os.path.join(self.store.live_dir, "%d.json" % os.getpid())
        with home_state.holding_live(self.store, "design", "w1", self.project, self.container) as marker:
            self.assertTrue(os.path.isfile(path))
            self.assertEqual(marker["root"], os.path.realpath(self.project))
            self.assertEqual(marker["container"], os.path.realpath(self.container))
            self.assertEqual(
                (marker["pid"], marker["stage"], marker["workflow"]), (os.getpid(), "design", "w1")
            )
            self.assertEqual([m["pid"] for m in home_state.live_markers(self.store)], [os.getpid()])
            with home_state.holding_live(self.store, "design_review", "w1", self.project, self.container):
                pass
            self.assertTrue(os.path.isfile(path), "a nested hold keeps the outer marker")
        self.assertFalse(os.path.exists(path))
        self.assertEqual(home_state.live_markers(self.store), [])

    def test_the_marker_goes_even_when_the_run_raises(self):
        held = home_state.holding_live(self.store, "design", "w1", self.project, self.container)
        with self.assertRaises(RuntimeError), held:
            raise RuntimeError("boom")
        self.assertEqual(home_state.live_markers(self.store), [])

    def test_a_dead_pid_is_skipped_by_a_reader_and_pruned_by_a_hold(self):
        """F23: ``live_markers`` reads only; a hold prunes the dead ones before it writes its own."""
        path = os.path.join(self.store.live_dir, "4242.json")
        self.write_marker(4242, "t0")
        with mock.patch.object(execution_tree, "pid_alive", side_effect=lambda pid: pid != 4242):
            self.assertEqual(home_state.live_markers(self.store), [])
            self.assertTrue(os.path.exists(path), "a reader removes nothing")
            with home_state.holding_live(self.store, "design", "w1", self.project, self.container):
                self.assertFalse(os.path.exists(path))
        self.write_marker(4242, "t0")
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            self.assertEqual(home_state.prune_dead_markers(self.store), [4242])
        self.assertFalse(os.path.exists(path))

    def test_a_garbled_marker_is_judged_by_its_file_name(self):
        """F20: a marker that cannot be read is the pid in its name: pruned once that pid is dead."""
        os.makedirs(self.store.live_dir, exist_ok=True)
        path = os.path.join(self.store.live_dir, "4243.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with mock.patch.object(execution_tree, "pid_alive", side_effect=lambda pid: pid != 4243):
            self.assertEqual(home_state.live_markers(self.store), [])
            self.assertEqual(home_state.prune_dead_markers(self.store), [4243])
        self.assertFalse(os.path.exists(path))

    def test_a_marker_that_cannot_be_removed_is_not_reported_removed(self):
        """F20: only the pids whose files are gone are returned."""
        path = os.path.join(self.store.live_dir, "4242.json")
        self.write_marker(4242, "t0")
        with (
            mock.patch.object(execution_tree, "pid_alive", return_value=False),
            mock.patch.object(home_state.os, "remove", side_effect=PermissionError("in use")),
        ):
            self.assertEqual(home_state.prune_dead_markers(self.store), [])
        self.assertTrue(os.path.exists(path))

    def test_a_reused_pid_is_dead(self):
        self.write_marker(4242, "t0")
        with (
            mock.patch.object(execution_tree, "pid_alive", return_value=True),
            mock.patch.object(execution_tree, "process_started", return_value="t1"),
        ):
            self.assertEqual(home_state.live_markers(self.store), [])

    def test_with_no_start_token_an_alive_pid_is_live(self):
        """macOS: ``process_started`` is None, and the marker fails closed."""
        self.write_marker(4242, "t0")
        with (
            mock.patch.object(execution_tree, "pid_alive", return_value=True),
            mock.patch.object(execution_tree, "process_started", return_value=None),
        ):
            self.assertEqual([m["pid"] for m in home_state.live_markers(self.store)], [4242])

    def test_a_live_child_process_holds_its_marker(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.write_marker(child.pid, execution_tree.process_started(child.pid))
        self.assertEqual([m["pid"] for m in home_state.live_markers(self.store)], [child.pid])
        child.kill()
        child.wait()
        self.assertEqual(home_state.live_markers(self.store), [])

    def test_an_unreadable_marker_is_judged_by_its_name(self):
        os.makedirs(self.store.live_dir, exist_ok=True)
        path = os.path.join(self.store.live_dir, "%d.json" % os.getpid())
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("garbage")
        self.assertEqual([m["pid"] for m in home_state.live_markers(self.store)], [os.getpid()])


class TestProjects(HomeCase):
    """T7: what the home keeps of a Project, and which worktree runs which task."""

    def setUp(self):
        super().setUp()
        self.store = home_state.open_store(self.project)

    def test_a_record_is_kept_per_project(self):
        self.assertEqual(home_state.project_record(self.store, "orders"), home_state.ProjectRecord())
        record = home_state.ProjectRecord(("a" * 64, "b" * 64), "c" * 64, "d" * 64)
        home_state.write_project_record(self.store, "orders", record)
        self.assertEqual(home_state.project_record(self.store, "orders"), record)
        self.assertEqual(home_state.project_record(self.store, "other"), home_state.ProjectRecord())

    def test_an_unreadable_record_is_not_an_empty_one(self):
        home_state.write_project_record(self.store, "orders", home_state.ProjectRecord())
        with open(self.store.project_path("orders"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(home_state.HomeStateError):
            home_state.project_record(self.store, "orders")

    def test_the_worktree_registry(self):
        root = os.path.join(self.tmp, "wt")
        os.makedirs(root)
        self.assertIsNone(home_state.worktree(self.store, root))
        self.assertFalse(home_state.set_worktree_branch(self.store, root, "x"), "none is added")
        home_state.add_worktree(self.store, root, "orders", "schema", "orders.schema-1", "feat/a")
        entry = home_state.worktree(self.store, os.path.join(root, ".")) or {}
        self.assertEqual(real(entry["root"]), real(root))
        self.assertEqual(
            (entry["project"], entry["task"], entry["workflow"], entry["branch"]),
            ("orders", "schema", "orders.schema-1", "feat/a"),
        )
        self.assertTrue(home_state.set_worktree_branch(self.store, root, "feat/b"))
        self.assertEqual([e["branch"] for e in home_state.worktrees(self.store)], ["feat/b"])
        self.assertTrue(home_state.remove_worktree(self.store, root))
        self.assertFalse(home_state.remove_worktree(self.store, root))
        self.assertEqual(home_state.worktrees(self.store), [])

    def test_an_entry_that_names_another_root_is_not_one(self):
        home_state.add_worktree(self.store, self.project, "orders", "schema", "w", "b")
        path = self.store.worktree_path(self.project)
        ws.write_json(path, dict(ws.read_json(path), root=os.path.join(self.tmp, "elsewhere")))
        self.assertIsNone(home_state.worktree(self.store, self.project))
        self.assertEqual(home_state.worktrees(self.store), [])


class TestRangeMarkers(HomeCase):
    """T5: the markers of the inert worktrees range reviews make."""

    HEAD = "a" * 40

    def setUp(self):
        super().setUp()
        self.store = home_state.open_store(self.project)

    def test_a_marker_is_live_while_its_process_is(self):
        self.assertEqual(home_state.range_markers(self.store), [])
        home_state.write_range_marker(self.store, "/somewhere", self.HEAD)
        ((marker, live),) = home_state.range_markers(self.store)
        self.assertEqual((marker["path"], marker["head"]), ("/somewhere", self.HEAD))
        self.assertEqual(marker["pid"], os.getpid())
        self.assertTrue(live)
        with mock.patch.object(execution_tree, "pid_alive", return_value=False):
            self.assertFalse(home_state.range_markers(self.store)[0][1])
        home_state.remove_range_marker(self.store, self.HEAD)
        self.assertEqual(home_state.range_markers(self.store), [])

    def test_one_that_cannot_be_trusted_names_no_path(self):
        home_state.write_range_marker(self.store, "/somewhere", self.HEAD)
        path = home_state.range_marker_path(self.store, self.HEAD)
        for content in ("garbage", '{"pid": 1, "path": "/x", "head": "%s"}' % ("b" * 40), '{"path": "/x"}'):
            with self.subTest(content=content):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                ((marker, live),) = home_state.range_markers(self.store)
                self.assertEqual((marker["path"], live), ("", False))


if __name__ == "__main__":
    unittest.main()
