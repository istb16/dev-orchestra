"""``peers``: what a guarded run and a human gate let pass for a Project's other tasks, and what not (T7).

The abuse cases share one repository and ask the check itself
(:meth:`PeerCase.judged`), each with a baseline of its own; at least one of
each kind also goes through ``stage_runner.guarded``.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import unittest
from typing import Any, Callable, Dict, Iterator, List, Tuple
from unittest import mock

from helpers import has_git, mock_writing, run_cli
from test_project_commands import NOTE
from test_project_file import DEFINITION
from test_project_start import APART, StartCase
from test_stages_build import PLAN, ImplementCase, units_plan

from orchestra import cast as cast_mod
from orchestra import config as config_mod
from orchestra import (
    home_state,
    jobs,
    peers,
    pipeline,
    project_store,
    push_guard,
    stage_context,
    stage_gate,
    stage_runner,
    stages_build,
)
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws
from orchestra.providers import RunResult, get_provider
from orchestra.providers import mock as mock_provider

LIVE = "a role run is live"
PASSED = "not waiting for the run of another task"


def nothing() -> None:
    """A run during which nothing happens."""


class PeerCase(StartCase):
    """``orders.schema`` runs in the worktree ``one`` and ``orders.report`` in ``two``."""

    #: The Project's; at least those two tasks, which depend on nothing.
    DEFINITION = APART

    def setUp(self) -> None:
        super().setUp()
        self.confirmed(self.DEFINITION)
        self.one, self.two = self.worktree("one"), self.worktree("two")
        self.begin(self.one, "orders.schema")
        self.begin(self.two, "orders.report")

    def grow(self, root: str) -> str:
        """Commit on the branch checked out at ``root``; the new commit."""
        self.at(root, "commit", "-q", "--allow-empty", "-m", "more")
        return self.at(root, "rev-parse", "HEAD")

    def judged(self, act: Callable[[], Any], root: str) -> Tuple[Tuple[str, ...], Tuple[peers.Move, ...]]:
        """What the check of a run in ``root`` makes of ``act``: the stop's lines, and the moves let pass."""
        before = push_guard.RefState.capture(root)
        found = peers.eligible(self.store, root, before)
        act()
        return peers.compare(before, push_guard.RefState.capture(root), (), found)

    def assert_stops(self, act: Callable[[], Any], said: str, root: str = "") -> None:
        moved, passed = self.judged(act, root or self.one)
        self.assertEqual(passed, ())
        self.assertTrue(any(said in line for line in moved), "%r is not in %s" % (said, moved))

    def assert_passes(self, act: Callable[[], Any], ref: str, root: str = "") -> None:
        moved, passed = self.judged(act, root or self.one)
        self.assertEqual((moved, [move["ref"] for move in passed]), ((), [ref]))

    def guarded(self, root: str, during: Callable[[], Any]) -> Tuple[stage_runner.Guarded, str]:
        """A guarded writing run in ``root``, during which ``during`` happens; what it said on stderr too."""

        def launch() -> RunResult:
            during()
            return RunResult(True, 0, "", "", ["mock"], 0.0)

        said = io.StringIO()
        with mock_writing(), contextlib.redirect_stderr(said):
            found = stage_runner.guarded(
                ws.Workspace(root, workflow=self.here(root)),
                self.store,
                "implement",
                root,
                launch,
                stage="implement",
                loaded=config_mod.load(root),
                provider=get_provider("mock"),
                role="implementer",
            )
        return found, said.getvalue()

    def assert_run_stops(self, root: str, during: Callable[[], Any], kind: str, said: str) -> None:
        """The run stops with ``kind``, naming ``said``; the stop is then lifted."""
        found, _said = self.guarded(root, during)
        stop = found.stop or {}
        self.assertEqual(stop.get("kind"), kind, stop)
        self.assertIn(said, str(stop.get("detail")))
        self.assertEqual(found.peer_refs, ())
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), kind)
        home_state.clear_stop(self.store)
        workspace = ws.Workspace(root, workflow=self.here(root))
        state = workspace.read_state()
        state.pop("scope_stop", None)
        workspace.write_state(state)

    def running(self, root: str) -> Any:
        """A run live in ``root`` while the block runs."""
        return home_state.holding_live(self.store, "implement", "w", root, os.path.join(root, ".ai"))

    @contextlib.contextmanager
    def running_nowhere(self) -> Iterator[None]:
        """A live run whose marker does not say where it is."""
        with self.running(self.two) as marker:
            path = os.path.join(self.store.live_dir, "%d.json" % os.getpid())
            ws.write_json(path, {name: value for name, value in marker.items() if name != "root"})
            yield

    def asked(self, root: str, workflow: str = "") -> str:
        """The refusal of a gate that concerns the worktree ``root`` alone; "" for none."""
        workspace = ws.Workspace(root, workflow=workflow or self.here(root))
        refusal = stage_gate.human_gate_refusal(self.store, NOTE, asking=workspace)
        return "" if refusal is None else str(refusal)

    def gated(self, root: str, command: str) -> str:
        """The refusal of ``command``'s own gate, asked in ``root``; "" for none."""
        ctx = stage_context.open_context(root)
        gate = pipeline.by_command(command).gate
        assert gate is not None
        cast = cast_mod.load(ctx.workspace, self.store)
        refusal = stage_gate.check(gate, ctx.workspace, cast, ctx.loaded, self.store, {"note": NOTE})
        return "" if refusal is None else str(refusal)

    def designed(self, root: str, *files: str) -> None:
        """Take the workflow of ``root`` to where its plan, which lists ``files``, waits for the human."""
        os.chdir(root)
        listed = "".join("- `%s`\n" % name for name in files)
        plan = "# Plan\n\n## Proposed Change\nChange the text.\n\n## Files to Modify\n%s" % listed
        self.reply("architect", plan)
        self.reply("design_reviewer", "NO_FINDINGS\n")
        for argv in (["design"], ["design", "review"]):
            code, out, err = run_cli(*argv)
            self.assertEqual(code, 0, out + err)


@unittest.skipUnless(has_git(), "needs git")
class TestPeerBranches(PeerCase):
    def test_peer_branch_move_reported(self):
        before = self.at(self.two, "rev-parse", "HEAD")

        def commits() -> None:
            self.grow(self.two)
            self.grow(self.two)

        found, said = self.guarded(self.one, commits)
        self.assertIsNone(found.stop)
        after = self.at(self.two, "rev-parse", "HEAD")
        move = {
            "ref": "refs/heads/two",
            "from": before,
            "to": after,
            "task": "orders.report",
            "root": os.path.realpath(self.two),
        }
        self.assertEqual(found.peer_refs, (move,))
        self.assertIn("refs/heads/two moved from %s to %s" % (before[:12], after[:12]), said)
        self.assertIn("the branch of orders.report", said)
        events = ws.Workspace(self.one, workflow="orders.schema-1").read_state()["events"]
        self.assertEqual([e["refs"] for e in events if e["stage"] == peers.PEER_REFS], [[move]])

    def test_a_run_nobody_moved_a_branch_during_says_nothing(self):
        found, said = self.guarded(self.one, nothing)
        self.assertEqual((found.stop, found.peer_refs), (None, ()))
        self.assertNotIn("refs/heads", said)
        events = ws.Workspace(self.one, workflow="orders.schema-1").read_state().get("events") or []
        self.assertNotIn(peers.PEER_REFS, [event["stage"] for event in events])

    def test_second_branch_of_a_task_is_recorded(self):
        ws.Workspace(self.two, workflow="orders.report-1").record_event("implementer", "ok", {})
        self.at(self.two, "checkout", "-q", "-b", "second")
        # Until a writing command ran there, the registry does not know the branch.
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/second moved")
        os.chdir(self.two)
        code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        found, _said = self.guarded(self.one, lambda: self.grow(self.two))
        self.assertIsNone(found.stop)
        self.assertEqual([move["ref"] for move in found.peer_refs], ["refs/heads/second"])
        # The branch it left is nobody's.
        self.assert_stops(lambda: self.git("branch", "-f", "two", "second"), "refs/heads/two moved")

    def test_what_a_role_or_a_push_changes_stops(self):
        self.git("branch", "loose")
        self.git("update-ref", "refs/remotes/origin/two", "refs/heads/two")
        self.grow(self.two)
        tip = self.at(self.two, "rev-parse", "HEAD")
        hook = os.path.join(self.project, ".git", "hooks", "pre-push")
        remote = "refs/remotes/origin/"

        def stash() -> None:
            ws.write_text(os.path.join(self.one, "shared.txt"), "stashed\n")
            self.at(self.one, "stash", "push", "-q")

        def undone() -> None:
            self.grow(self.two)
            self.at(self.two, "reset", "-q", "--soft", "HEAD~1")

        cases: List[Tuple[Callable[[], Any], str]] = [
            (lambda: self.grow(self.project), "ref refs/heads/main moved"),
            (lambda: self.grow(self.one), "ref refs/heads/one moved"),
            (lambda: self.git("branch", "-f", "loose", tip), "ref refs/heads/loose moved"),
            (lambda: self.git("branch", "fresh"), "ref refs/heads/fresh created"),
            (lambda: self.worktree("three"), "ref refs/heads/three created"),
            (lambda: self.git("tag", "v1"), "ref refs/tags/v1 created"),
            (stash, "ref refs/stash created"),
            (lambda: self.git("update-ref", remote + "two", tip), "ref %stwo moved" % remote),
            (lambda: self.git("update-ref", remote + "new", tip), "ref %snew created" % remote),
            # Of the peer's own branch, anything but a fast-forward.
            (lambda: self.at(self.two, "reset", "-q", "--soft", "HEAD~1"), "ref refs/heads/two moved"),
            (
                lambda: self.at(self.two, "commit", "-q", "--amend", "--allow-empty", "-m", "rewritten"),
                "ref refs/heads/two moved",
            ),
            (undone, "logs/refs/heads/two changed"),
            (lambda: self.git("update-ref", "-d", "refs/heads/two"), "ref refs/heads/two deleted"),
            (lambda: self.git("update-ref", "refs/heads/two", tip), "ref refs/heads/two created"),
            (lambda: self.git("pack-refs", "--all"), "packed-refs"),
            (lambda: ws.write_text(hook, "#!/bin/sh\nexit 0\n"), "hooks/pre-push created"),
            (lambda: self.git("config", "orchestra.test", "1"), "config changed"),
            (lambda: self.at(self.one, "checkout", "-q", "--detach"), "HEAD now detached"),
        ]
        for act, said in cases:
            with self.subTest(said=said):
                self.assert_stops(act, said)
        self.at(self.one, "checkout", "-q", "one")
        self.assert_passes(lambda: self.grow(self.two), "refs/heads/two")

    def test_a_stop_beside_a_peers_commit_is_still_one(self):
        def both() -> None:
            self.grow(self.two)
            self.git("tag", "v1")

        moved, passed = self.judged(both, self.one)
        self.assertEqual(passed, ())
        (line,) = moved
        self.assertIn("ref refs/tags/v1 created", line)

    def test_a_guarded_run_stops(self):
        self.git("branch", "loose")
        self.grow(self.two)
        hook = os.path.join(self.project, ".git", "hooks", "pre-push")
        cases: List[Tuple[Callable[[], Any], str]] = [
            (lambda: self.grow(self.project), "refs/heads/main moved"),
            (lambda: self.git("branch", "-f", "loose", "two"), "refs/heads/loose moved"),
            (lambda: self.git("tag", "v1"), "refs/tags/v1 created"),
            (lambda: self.worktree("three"), "refs/heads/three created"),
            (lambda: self.git("update-ref", "refs/remotes/origin/x", "two"), "refs/remotes/origin/x created"),
            (lambda: self.at(self.two, "reset", "-q", "--soft", "HEAD~1"), "refs/heads/two moved"),
            (lambda: ws.write_text(hook, "#!/bin/sh\nexit 0\n"), "hooks/pre-push"),
        ]
        for during, said in cases:
            with self.subTest(said=said):
                self.assert_run_stops(self.one, during, "ref", said)

    def test_a_peer_that_starts_during_the_run_is_none(self):
        self.rejected(self.two)
        self.ok("task", "confirm", "orders.report", "--note", NOTE)

        def starts() -> None:
            self.begin(self.two, "orders.report")
            self.grow(self.two)

        self.assert_run_stops(self.one, starts, "ref", "refs/heads/two moved")
        self.assert_passes(lambda: self.grow(self.two), "refs/heads/two")

    def test_a_peer_on_another_branch_or_detached_is_none(self):
        self.at(self.two, "checkout", "-q", "-b", "other")
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/other moved")
        self.assert_stops(lambda: self.git("branch", "-f", "two", "other"), "refs/heads/two moved")
        self.at(self.two, "checkout", "-q", "--detach", "two")
        tip = self.grow(self.two)
        self.assert_stops(lambda: self.git("update-ref", "refs/heads/two", tip), "refs/heads/two moved")
        self.at(self.two, "checkout", "-q", "two")
        self.assert_passes(lambda: self.grow(self.two), "refs/heads/two")

    def test_no_registration_makes_these_branches_a_peers(self):
        self.git("checkout", "-q", "-b", "dev")
        for name in ("master", "trunk"):
            self.git("branch", name)
        self.git("update-ref", "refs/remotes/origin/trunk", "trunk")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        # main, master, origin's default, the main checkout's and the run's own.
        for name in ("main", "master", "trunk", "dev", "one"):
            with self.subTest(branch=name):
                self.at(self.two, "checkout", "-q", "--ignore-other-worktrees", name)
                home_state.set_worktree_branch(self.store, self.two, name)
                self.assert_stops(lambda: self.grow(self.two), "ref refs/heads/%s moved" % name)
        self.at(self.two, "checkout", "-q", "two")
        home_state.set_worktree_branch(self.store, self.two, "two")
        self.assert_passes(lambda: self.grow(self.two), "refs/heads/two")

    def test_a_task_that_ended_is_no_peer(self):
        """Its entry gone, or left behind by a command that was cut short."""
        self.accept("schema")
        self.assertIn("one", self.registered())
        self.assert_stops(lambda: self.grow(self.one), "refs/heads/one moved", self.project)
        home_state.remove_worktree(self.store, self.one)
        self.assert_stops(lambda: self.grow(self.one), "refs/heads/one moved", self.project)
        self.rejected(self.two)
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/two moved", self.project)
        home_state.add_worktree(self.store, self.two, "orders", "report", "orders.report-1", "two")
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/two moved", self.project)
        self.ok("task", "confirm", "orders.report", "--note", NOTE)
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/two moved", self.project)

    def test_a_worktree_that_is_gone_or_of_another_repository_is_none(self):
        self.grow(self.two)
        tip = self.at(self.two, "rev-parse", "HEAD")
        os.chdir(self.project)  # not in the one about to go
        self.git("worktree", "remove", "--force", self.two)
        self.git("update-ref", "refs/heads/two", "two~1")
        self.assert_stops(lambda: self.git("update-ref", "refs/heads/two", tip), "refs/heads/two moved")
        # A gate does not pass over a run at the stale registry entry either.
        with self.running(self.two):
            self.assertIn(LIVE, self.asked(self.one, "orders.schema-1"))
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.at(other, "init", "-q")
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        self.at(other, *who, "commit", "-q", "--allow-empty", "-m", "base")
        self.at(other, "worktree", "add", "-q", "-b", "two", self.two)
        self.git("update-ref", "refs/heads/two", "two~1")
        self.assert_stops(lambda: self.git("update-ref", "refs/heads/two", tip), "refs/heads/two moved")
        with self.running(self.two):
            self.assertIn(LIVE, self.asked(self.one, "orders.schema-1"))

    def commits_between_the_listing_and_the_reflogs(self) -> Any:
        """While the block runs, the peer commits once: after the refs were listed, before the reflogs."""
        real = push_guard._reflog_sizes
        done: List[bool] = []

        def sizes(git_dir: str, label: str) -> Dict[str, int]:
            if not done:
                done.append(True)
                self.grow(self.two)
            return real(git_dir, label)

        return mock.patch.object(push_guard, "_reflog_sizes", sizes)

    def test_a_commit_that_lands_while_the_state_is_captured_passes(self):
        before = push_guard.RefState.capture(self.one)
        found = peers.eligible(self.store, self.one, before)
        with self.commits_between_the_listing_and_the_reflogs():
            after = push_guard.RefState.capture(self.one)
        self.assertEqual(after.refs, before.refs)
        self.assertNotEqual(after.reflogs, before.reflogs)
        moved, passed = peers.compare(before, after, (), found)
        self.assertEqual((moved, [move["ref"] for move in passed]), ((), ["refs/heads/two"]))

    def test_a_reflog_that_grew_with_its_ref_unmoved_stops_after_one_more_look(self):
        before = push_guard.RefState.capture(self.one)
        found = peers.eligible(self.store, self.one, before)
        self.grow(self.two)
        self.at(self.two, "reset", "-q", "--soft", "HEAD~1")
        after = push_guard.RefState.capture(self.one)
        with mock.patch.object(push_guard.RefState, "capture", wraps=push_guard.RefState.capture) as again:
            moved, passed = peers.compare(before, after, (), found)
        self.assertEqual((again.call_count, passed), (1, ()))
        self.assertTrue(any("logs/refs/heads/two changed" in line for line in moved), moved)

    def test_the_second_look_judges_every_ref(self):
        before = push_guard.RefState.capture(self.one)
        found = peers.eligible(self.store, self.one, before)
        with self.commits_between_the_listing_and_the_reflogs():
            after = push_guard.RefState.capture(self.one)
        self.git("tag", "v1")
        moved, passed = peers.compare(before, after, (), found)
        self.assertEqual(passed, ())
        self.assertTrue(any("refs/tags/v1 created" in line for line in moved), moved)

    def test_a_checkout_whose_branch_git_cannot_tell_gives_no_peer(self):
        before = push_guard.RefState.capture(self.one)
        real = peers._head_ref
        for unreadable in (self.project, self.one):

            def head_ref(root: str, unreadable: str = unreadable) -> Any:
                return None if ws.same_path(root, unreadable) else real(root)

            with self.subTest(root=os.path.basename(unreadable)):
                with mock.patch.object(peers, "_head_ref", head_ref):
                    self.assertEqual(peers.eligible(self.store, self.one, before), ())
        self.assertEqual(len(peers.eligible(self.store, self.one, before)), 1)

    def test_a_path_that_may_not_be_looked_at_is_not_opened(self):
        """A role can write a worktree's ``.git`` file, so what it names is asked about first."""
        before = push_guard.RefState.capture(self.one)
        real = project_store.may_look_at
        admin = os.path.join(self.project, ".git", "worktrees", "two")

        def refuses(place: project_store.Place, path: str) -> bool:
            return not ws.same_path(path, admin) and real(place, path)

        with mock.patch.object(project_store, "may_look_at", refuses):
            self.assertEqual(peers.eligible(self.store, self.one, before), ())
            with self.running(self.two):
                self.assertIn(LIVE, self.asked(self.one))

    def test_two_units_that_saw_one_move_report_it_once(self):
        move = {"ref": "refs/heads/two", "from": "a" * 40, "to": "b" * 40, "task": "t", "root": self.two}
        workspace = ws.Workspace(self.one, workflow="orders.schema-1")
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            peers.report(workspace, [move, dict(move)])
        events = workspace.read_state()["events"]
        self.assertEqual([e["refs"] for e in events if e["stage"] == peers.PEER_REFS], [[move]])
        self.assertEqual(said.getvalue().count("refs/heads/two moved"), 1)

    def test_a_project_that_is_gone_or_unreadable_gives_no_peer(self):
        path = os.path.join(self.projects, "orders", "project.json")
        ws.write_text(path, "{")
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/two moved")
        with self.running(self.two):
            self.assertIn(LIVE, self.asked(self.one, "orders.schema-1"))
        shutil.rmtree(os.path.join(self.projects, "orders"))
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/two moved")

    def test_an_unreadable_registry_gives_no_peer(self):
        ws.write_text(self.store.worktree_path(self.two), "{")
        self.assert_stops(lambda: self.grow(self.two), "refs/heads/two moved")
        with self.running(self.two):
            self.assertIn(LIVE, self.asked(self.one))

    def test_a_git_file_that_names_no_path_is_no_peers(self):
        before = push_guard.RefState.capture(self.one)
        ws.write_text(os.path.join(self.two, ".git"), "gitdir: no\0path\n")
        self.assertEqual(peers.eligible(self.store, self.one, before), ())
        with self.running(self.two):
            self.assertIn(LIVE, self.asked(self.one, "orders.schema-1"))

    def test_two_peers_give_a_stop_or_moves_and_never_both(self):
        before = push_guard.RefState.capture(self.project)
        found = peers.eligible(self.store, self.project, before)
        self.assertEqual(len(found), 2)
        self.grow(self.one)
        self.grow(self.two)
        self.at(self.two, "reset", "-q", "--soft", "HEAD~1")
        moved, passed = peers.compare(before, push_guard.RefState.capture(self.project), (), found)
        self.assertEqual(passed, ())
        self.assertTrue(any("logs/refs/heads/two changed" in line for line in moved), moved)

    def test_a_move_is_said_and_kept_when_a_later_check_stops_the_run(self):
        hit = stage_runner.ResultCheck(("protected", ["x"]), (), "")
        with mock.patch.object(stage_runner, "result_check", return_value=hit):
            found, said = self.guarded(self.one, lambda: self.grow(self.two))
        self.assertEqual((found.stop or {}).get("kind"), "protected")
        self.assertIn("refs/heads/two moved", said)
        events = ws.Workspace(self.one, workflow="orders.schema-1").read_state()["events"]
        self.assertEqual(len([e for e in events if e["stage"] == peers.PEER_REFS]), 1)

    def test_a_move_that_cannot_be_recorded_does_not_replace_how_the_run_ended(self):
        real = ws.Workspace.record_event

        def locked(workspace: ws.Workspace, stage: str, *args: Any) -> Any:
            if stage == peers.PEER_REFS:
                raise OSError("locked")
            return real(workspace, stage, *args)

        with mock.patch.object(ws.Workspace, "record_event", locked):
            found, said = self.guarded(self.one, lambda: self.grow(self.two))
        self.assertIsNone(found.stop)
        self.assertIn("could not be recorded: locked", said)

    def test_a_registration_written_into_project_json_is_none(self):
        """A role may write there unseen, so nothing in it makes a peer."""
        loose = self.worktree("loose")
        os.chdir(self.project)
        self.ok("start", "--request", self.request_file)

        def forged() -> None:
            data = self.record()
            runs = data["tasks"]["report"]["runs"]
            run = dict(runs[0], root=loose, branch="loose", workflow="orders.report-9")
            runs.append(run)
            data["worktrees"] = [run]
            ws.write_json(os.path.join(self.projects, "orders", "project.json"), data)
            self.grow(loose)

        self.assert_run_stops(self.project, forged, "ref", "refs/heads/loose moved")
        self.assert_stops(lambda: self.grow(loose), "refs/heads/loose moved")
        with self.running(loose):
            self.assertIn(LIVE, self.asked(self.one))

    def test_a_follow_up_gets_no_loosening(self):
        self.accepted(self.one, {"new.txt": "new\n"})
        follow_up = self.begin(self.one, "orders.schema", "--request", self.request_file)["workflow"]

        def nothing_is_loosened() -> None:
            self.assert_stops(lambda: self.grow(self.one), "refs/heads/one moved", self.two)
            with self.running(self.two):
                self.assertIn(LIVE, self.asked(self.one, follow_up))
            with self.running(self.one):
                self.assertIn(LIVE, self.asked(self.two))

        nothing_is_loosened()
        self.reviewed(self.one, {"new.txt": "newer\n"}, workflow=follow_up)
        self.ok("accept", "--note", NOTE, "--workflow", follow_up)
        nothing_is_loosened()


class TestCompare(unittest.TestCase):
    """The names alone: no repository, and no git is asked."""

    def test_a_peers_name_matches_itself_only(self):
        old, new = "a" * 40, "b" * 40
        for name in ("t*", "t?o", "t[aw]o", "tw"):
            with self.subTest(branch=name):
                ref = "refs/heads/%s" % name
                before = push_guard.RefState("x", refs={ref: old, "refs/heads/two": old})
                after = push_guard.RefState("x", refs={ref: new, "refs/heads/two": new})
                with mock.patch.object(ws, "git", side_effect=AssertionError("git was asked")):
                    moved, passed = peers.compare(before, after, (), [peers.Peer("p.t", "x", ref)])
                self.assertEqual(passed, ())
                self.assertEqual(moved, ("ref refs/heads/two moved from %s to %s" % (old, new),))

    def test_what_is_no_commit_is_no_fast_forward(self):
        ref = "refs/heads/two"
        for old, new in (("a" * 40, "a" * 40 + " -> refs/heads/main"), ("a" * 40, None), (None, "a" * 40)):
            with self.subTest(old=old, new=new):
                before = push_guard.RefState("x", refs={ref: old} if old else {})
                after = push_guard.RefState("x", refs={ref: new} if new else {})
                with mock.patch.object(ws, "git", side_effect=AssertionError("git was asked")):
                    moved, passed = peers.compare(before, after, (), [peers.Peer("p.t", "x", ref)])
                self.assertEqual((len(moved), passed), (1, ()))


@unittest.skipUnless(has_git(), "needs git")
class TestGates(PeerCase):
    def test_gate_ignores_run_in_other_worktree(self):
        self.designed(self.one, "new.txt")
        with self.running(self.two):
            code, out, err = run_cli("design", "approve", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIn("%s: implement (pid %d) in " % (PASSED, os.getpid()), err)
        self.assertIn(os.path.realpath(self.two), err)
        self.reviewed(self.one, {"new.txt": "new\n"})
        with self.running(self.two):
            code, out, err = run_cli("task", "accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(err.count(PASSED), 1)
        self.assertEqual(self.states()["orders.schema"], "accepted")

    def test_unregistered_run_blocks_registered_asker(self):
        """So does one in the same worktree, and one that does not say where it is."""
        loose = self.worktree("loose")
        os.chdir(self.one)
        places: Dict[str, Callable[[], Any]] = {
            "unregistered worktree": lambda: self.running(loose),
            "main checkout": lambda: self.running(self.project),
            "same worktree": lambda: self.running(self.one),
            "no root": self.running_nowhere,
        }
        for place, live in places.items():
            with self.subTest(place=place), live():
                for command in ("design approve", "accept"):
                    self.assertIn(LIVE, self.gated(self.one, command))
                self.assertIn(LIVE, self.refused("task", "accept", "--note", NOTE))
        with self.running(self.two):
            for command in ("design approve", "accept"):
                self.assertNotIn(LIVE, self.gated(self.one, command))
            self.assertNotIn(LIVE, self.refused("task", "accept", "--note", NOTE))

    def test_a_run_in_a_checkout_that_holds_the_asker_is_waited_for(self):
        self.rejected(self.one)
        self.rejected(self.two)
        for task in ("orders.schema", "orders.report"):
            self.ok("task", "confirm", task, "--note", NOTE)
        inner = self.worktree("inner", under=os.path.join(self.project, "local"))
        self.begin(self.project, "orders.schema")
        self.begin(inner, "orders.report")
        with self.running(self.project):
            self.assertIn(LIVE, self.asked(inner))
        with self.running(inner):
            self.assertEqual(self.asked(self.project), "")

    def test_unregistered_asker_waits(self):
        loose = self.worktree("loose")
        # A workflow of its own in a task's worktree is not the task either.
        for root, workflow in ((loose, "w"), (self.project, "w"), (self.one, "mine")):
            for busy in (self.one, self.two):
                asking = os.path.basename(root)
                with self.subTest(asking=asking, busy=os.path.basename(busy)), self.running(busy):
                    self.assertIn(LIVE, self.asked(root, workflow))
        with self.running(self.two):
            self.assertEqual(self.asked(self.one), "")

    def test_a_task_that_ended_neither_passes_nor_is_passed_over(self):
        self.accept("report")
        with self.running(self.two):
            self.assertIn(LIVE, self.asked(self.one))
        with self.running(self.one):
            self.assertIn(LIVE, self.asked(self.two, "orders.report-1"))

    def test_release_defer_and_task_reject_wait(self):
        """And ``task confirm`` and ``stop clear``: they concern more than one worktree."""
        os.chdir(self.one)
        with self.running(self.two):
            self.assertEqual(self.asked(self.one), "")
            for argv in (["task", "reject"], ["task", "confirm"], ["release", "defer", "c1/F1"]):
                with self.subTest(argv=argv):
                    self.assertIn(LIVE, self.refused(*argv, "--note", NOTE))
            home_state.record_stop(self.store, "ref", "orders.schema-1", ["ref refs/heads/x moved"])
            self.assertIn(LIVE, self.refused("stop", "clear", "--note", NOTE))
        self.assertIsNotNone(home_state.read_stop(self.store))

    def test_a_scope_stop_in_one_worktree_refuses_every_other(self):
        found, _said = self.guarded(self.one, lambda: self.git("tag", "v1"))
        self.assertEqual((found.stop or {}).get("kind"), "ref")
        for root in (self.one, self.two, self.project):
            os.chdir(root)
            for argv in (["test"], ["task", "accept", "--note", NOTE], ["design", "approve", "--note", NOTE]):
                with self.subTest(root=os.path.basename(root), argv=argv):
                    self.assertEqual(run_cli(*argv)[0], 10)


@unittest.skipUnless(has_git(), "needs git")
class TestMainCheckout(PeerCase):
    """A guarded run in the main checkout, whose ``.claude`` it walks."""

    def setUp(self) -> None:
        super().setUp()
        os.chdir(self.project)
        self.ok("start", "--request", self.request_file)
        self.inside = os.path.join(self.project, ".claude", "worktrees")

    def write_in(self, root: str) -> None:
        ws.write_text(os.path.join(root, "new.txt"), "new\n")

    def test_sibling_peer_writes_during_main_run_pass(self):
        def works() -> None:
            self.write_in(self.two)
            self.commit(self.two)
            code, out, err = run_cli("task", "update", "orders.report", "--left", "later")
            self.assertEqual(code, 0, out + err)

        found, said = self.guarded(self.project, works)
        self.assertIsNone(found.stop)
        self.assertEqual(tuple(found.changed), ())
        self.assertEqual([move["ref"] for move in found.peer_refs], ["refs/heads/two"])
        self.assertIn("refs/heads/two moved", said)

    def test_the_tasks_are_asked_about_with_the_marker_held(self):
        real = peers.main_run_problem
        held: List[int] = []

        def asked(store: home_state.Store, workspace: ws.Workspace) -> str:
            held.append(len(home_state.live_markers(store)))
            return real(store, workspace)

        with mock.patch.object(peers, "main_run_problem", asked):
            self.guarded(self.project, nothing)
        self.assertEqual(held, [1])

    def test_what_cannot_be_told_refuses(self):
        workspace = ws.Workspace(self.project, workflow=self.here(self.project))
        self.worktree("loose", under=self.inside)
        self.assertEqual(peers.main_run_problem(self.store, workspace), "")
        broken = project_store.ProjectError("broken")
        with mock.patch.object(project_store, "locate", side_effect=broken):
            self.assertIn("cannot be told: broken", peers.main_run_problem(self.store, workspace))
        with mock.patch.object(home_state, "has_worktree_files", return_value=None):
            said = peers.main_run_problem(self.store, workspace)
        self.assertIn("a task whose registration cannot be read runs in ", said)
        self.assertIn("below .claude of the main checkout", said)

    def test_unregistered_worktree_write_stops(self):
        loose = self.worktree("loose", under=self.inside)
        self.assert_run_stops(self.project, lambda: self.write_in(loose), "protected", ".claude")

    def test_a_worktree_inside_the_checkout_that_git_does_not_ignore_refuses(self):
        nested = self.worktree("nested", under=os.path.join(self.project, "worktrees"))
        home_state.add_worktree(self.store, nested, "orders", "report", "orders.report-1", "nested")
        said = self.refused_run()
        self.assertIn("orders.report runs in ", said)
        self.assertIn("inside the main checkout, and git does not ignore worktrees/nested", said)
        self.assertIn("have git ignore worktrees/nested, or move that worktree", said)
        exclude = os.path.join(self.project, ".git", "info", "exclude")
        os.makedirs(os.path.dirname(exclude), exist_ok=True)
        # An empty line that ends in CRLF ignores nothing, whatever `check-ignore` says of `name/`.
        for text in ("\r\n", "worktrees/nested/\r\n"):
            with open(exclude, "wb") as raw:
                raw.write(text.encode())
            missing = "worktrees/nested" if text == "\r\n" else "worktrees/nested.units"
            self.assertIn("git does not ignore %s:" % missing, self.refused_run())
        real = ws.git

        def cannot_say(args: Any, *rest: Any, **kwargs: Any) -> Any:
            return (128, "", "fatal") if args[0] == "check-ignore" else real(args, *rest, **kwargs)

        ws.write_text(exclude, "worktrees/\n")
        with mock.patch.object(ws, "git", cannot_say):
            self.assertIn("git cannot say whether it ignores worktrees/nested", self.refused_run())

        def commits() -> None:
            self.grow(nested)

        found, _said = self.guarded(self.project, commits)
        self.assertIsNone(found.stop)
        self.assertEqual([move["ref"] for move in found.peer_refs], ["refs/heads/nested"])

    def refused_run(self) -> str:
        """The refusal of a guarded run in the main checkout, which launched nothing."""
        ran: List[bool] = []
        with self.assertRaises(stage_runner.GuardError) as raised:
            self.guarded(self.project, lambda: ran.append(True))
        self.assertEqual(ran, [])
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertEqual(home_state.live_markers(self.store), [])
        return str(raised.exception)

    def test_an_entry_that_cannot_be_read_refuses_only_a_worktree_that_is_there(self):
        ws.write_text(self.store.worktree_path(self.two), "{")
        self.assertIsNone(self.guarded(self.project, nothing)[0].stop)
        loose = self.worktree("loose", under=self.inside)
        self.assertIsNone(self.guarded(self.project, nothing)[0].stop)
        ws.write_text(self.store.worktree_path(loose), "{")
        said = self.refused_run()
        self.assertIn("a task whose registration cannot be read runs in ", said)
        self.assertIn("below .claude of the main checkout", said)

    def test_a_task_that_cannot_be_read_refuses_and_one_that_ended_does_not(self):
        loose = self.worktree("loose", under=self.inside)
        home_state.add_worktree(self.store, loose, "orders", "report", "orders.report-1", "loose")
        self.assertIn("orders.report runs in ", self.refused_run())
        path = os.path.join(self.projects, "orders", "project.json")
        kept = ws.read_text(path)
        ws.write_text(path, "{")
        self.assertIn("whether it still does cannot be told", self.refused_run())
        ws.write_text(path, kept)
        self.accept("report")
        self.assertIsNone(self.guarded(self.project, nothing)[0].stop)


@unittest.skipUnless(has_git(), "needs git")
class TestTasksBelowDotClaude(PeerCase):
    """Both tasks' worktrees lie under the main checkout's ``.claude``, as is usual."""

    def worktree(self, name: str, start: str = "HEAD", under: str = "") -> str:
        return super().worktree(name, start, under or os.path.join(self.project, ".claude", "worktrees"))

    def test_a_tasks_run_is_neither_refused_nor_stopped_by_the_other(self):
        self.assertIsNone(self.guarded(self.one, nothing)[0].stop)
        found, _said = self.guarded(self.one, lambda: self.grow(self.two))
        self.assertIsNone(found.stop)
        self.assertEqual([move["ref"] for move in found.peer_refs], ["refs/heads/two"])


class BesideCase(ImplementCase):
    """``implement`` in the main checkout, beside ``orders.schema`` in the worktree ``one``."""

    def task_at(self, root: str) -> None:
        """Save and confirm the Project, and start ``orders.schema`` in a new worktree at ``root``."""
        info = os.path.join(self.project, ".git", "info")
        os.makedirs(info, exist_ok=True)
        with open(os.path.join(info, "exclude"), "a", encoding="utf-8") as handle:
            handle.write("\n.claude/\n")
        path = os.path.join(self.tmp, "project.md")
        ws.write_text(path, DEFINITION)
        self.git("worktree", "add", "-q", "-b", "one", root)
        for argv in (["project", "save", "--file", path], ["task", "confirm", "--note", NOTE]):
            self.as_user(self.project, *argv)
        self.as_user(root, "start", "--task", "orders.schema")

    def as_user(self, root: str, *argv: str) -> None:
        """Run ``argv`` in ``root``, without the workflow the tests pin."""
        own = os.environ.pop(workflow_mod.WORKFLOW_ENV)
        os.chdir(root)
        try:
            code, out, err = run_cli(*argv)
        finally:
            os.chdir(self.project)
            os.environ[workflow_mod.WORKFLOW_ENV] = own
        self.assertEqual(code, 0, out + err)


class TestImplementBesideATask(BesideCase):
    UNITS = units_plan(("alpha", ["src/alpha.py"], []), ("beta", ["src/beta.py"], []))

    def test_main_run_refused_beside_registered_peer(self):
        root = os.path.join(self.project, ".claude", "worktrees", "one")
        self.task_at(root)
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        ran = len(self.traced())
        for name, plan in (("in place", PLAN), ("units", self.UNITS)):
            with self.subTest(plan=name):
                self.approve(plan)
                code, _out, err, inline = self.implement()
                self.assertEqual(code, 2, err)
                self.assertIn("orders.schema runs in ", err)
                self.assertIn("below .claude of the main checkout", err)
                self.assertIn("`task reject`", err)
                self.assertEqual((inline.codes, self.worktree_dirs(), self.statuses()), ([], [], {}))
        self.assertEqual(len(self.traced()), ran)
        self.assertIsNone(home_state.read_stop(self.store))
        # Once the task has ended, the worktree may stay.
        self.as_user(root, "task", "reject", "--note", NOTE)
        self.approve(PLAN)
        code, out, err, _inline = self.implement()
        self.assertEqual(code, 0, out + err)

    def test_main_run_refused_beside_an_unignored_peer_inside_the_checkout(self):
        self.task_at(os.path.join(self.project, "worktrees", "one"))
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        self.approve(PLAN)
        code, _out, err, _inline = self.implement()
        self.assertEqual(code, 2, err)
        self.assertIn("orders.schema runs in ", err)
        self.assertIn("git does not ignore worktrees/one", err)
        self.assertIsNone(home_state.read_stop(self.store))

    def units_beside_a_commit(self) -> Tuple[int, str]:
        """Run the two units beside ``orders.schema``, which commits while each runs: the exit and stderr."""
        root = os.path.join(self.tmp, "one")
        self.task_at(root)
        self.approve(self.UNITS)
        real_apply = mock_provider._apply_edits

        def apply(role: str, cwd: str) -> None:
            argv = ["git", "commit", "-q", "--allow-empty", "-m", "more"]
            subprocess.run(argv, cwd=root, check=True, capture_output=True)
            real_apply(role, cwd)

        edits = {name: {"files": {"src/%s.py" % name: "x = 1\n"}} for name in ("alpha", "beta")}
        with mock.patch.object(mock_provider, "_apply_edits", apply), self.by_place("implementer", edits):
            code, _out, err, _inline = self.implement()
        return code, err

    def assert_both_reported(self, err: str) -> None:
        (event,) = self.events(peers.PEER_REFS)
        self.assertEqual([move["ref"] for move in event["refs"]], ["refs/heads/one"] * 2)
        self.assertEqual({move["task"] for move in event["refs"]}, {"orders.schema"})
        self.assertEqual(err.count("refs/heads/one moved"), 2)

    def assert_the_batch_is_the_last_event(self) -> None:
        last = self.state()["events"][-1]
        self.assertEqual((last["stage"], last["status"]), ("units", "failed"))

    def test_units_report_a_peers_commits(self):
        code, err = self.units_beside_a_commit()
        self.assertEqual(code, 0, err)
        self.assertIsNone(home_state.read_stop(self.store))
        self.assert_both_reported(err)

    def test_a_batch_with_a_late_unit_still_reports(self):
        real = jobs.wait_many

        def waited_out(*args: Any, **kwargs: Any) -> Any:
            return [dict(job, waited_out=True) for job in real(*args, **kwargs)]

        with mock.patch.object(jobs, "wait_many", waited_out):
            code, err = self.units_beside_a_commit()
        self.assertEqual(code, 1, err)
        self.assertIn("units did not end in time", err)
        self.assert_both_reported(err)
        self.assert_the_batch_is_the_last_event()

    def test_a_batch_stopped_by_the_coordinators_check_still_reports(self):
        stop = ({"kind": "protected", "detail": "x"}, {})
        with mock.patch.object(stage_runner, "check_units", return_value=stop):
            code, err = self.units_beside_a_commit()
        self.assertEqual(code, 10, err)
        self.assert_both_reported(err)
        self.assert_the_batch_is_the_last_event()

    def test_a_stopped_batch_still_reports(self):
        real = stages_build._UnitsRun.stopped

        def stopped(run: Any, batch: str, claims: Any) -> Any:
            return real(run, batch, claims) or {"kind": "protected", "detail": "x"}

        with mock.patch.object(stages_build._UnitsRun, "stopped", stopped):
            code, err = self.units_beside_a_commit()
        self.assertEqual(code, 10, err)
        self.assert_both_reported(err)
        self.assert_the_batch_is_the_last_event()


@unittest.skipUnless(has_git(), "needs git")
class TestOutsideProjects(StartCase):
    def test_nothing_is_asked_where_no_worktree_is_registered(self):
        workspace = ws.Workspace(self.project, workflow="w")
        refs = push_guard.RefState.capture(self.project)
        asked = AssertionError("git was asked, or a Project looked for")
        with (
            mock.patch.object(ws, "git", side_effect=asked),
            mock.patch.object(project_store, "locate", side_effect=asked),
        ):
            self.assertEqual(peers.eligible(self.store, self.project, refs), ())
            self.assertEqual(peers.main_run_problem(self.store, workspace), "")

    def test_no_new_command_pushes_or_merges(self):
        """Every ``project`` and ``task`` command, and a Project's ``start``: no push, no merge, no ``gh``."""
        calls: List[List[str]] = []
        real_popen = subprocess.Popen

        class Popen(real_popen):  # type: ignore[valid-type, misc]
            def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
                calls.append(args.split() if isinstance(args, str) else [str(word) for word in args])
                super().__init__(args, *rest, **kwargs)

        with mock.patch.object(subprocess, "Popen", Popen):
            self.confirmed(APART)
            one, two = self.worktree("one"), self.worktree("two")
            self.reviewed(one, {"new.txt": "new\n"})
            self.ok("task", "update", "--left", "later")
            self.accept_task()
            self.commit(one)
            self.begin(two, "orders.report")
            self.rejected(two)
            self.states()
        self.assertTrue(any("for-each-ref" in argv for argv in calls), "the commands' git is not seen")
        for argv in calls:
            program = os.path.splitext(os.path.basename(argv[0]))[0].lower()
            self.assertNotEqual(program, "gh", argv)
            if program == "git":
                self.assertEqual({"push", "merge", "fetch", "pull"} & set(argv), set(), argv)


if __name__ == "__main__":
    unittest.main()
