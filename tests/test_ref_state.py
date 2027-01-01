"""``push_guard.RefState`` and ``harden_cli_git_env`` with real git (N9, N9a,
N9b, and the hardening half of N9c).

Every change is made with plain git, as an agent in the tree would make it,
between two captures. Each repository lives in a temporary directory.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import unittest
from typing import Tuple
from unittest import mock

import helpers
from test_push_guard import git, make_repo

from orchestra import push_guard
from orchestra import workspace as ws

HOOK = """\
#!/bin/sh
echo ran > "%s"
"""


@unittest.skipUnless(helpers.has_git(), "git is not installed")
class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ref-state-")
        self.addCleanup(helpers.remove_tree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        make_repo(self.repo)
        self.branch = self.run_git("symbolic-ref", "--short", "HEAD").strip()

    def run_git(self, *args: str, cwd: str = "") -> str:
        completed = git(*args, cwd=cwd or self.repo)
        self.assertEqual(completed.returncode, 0, "git %s: %s" % (" ".join(args), completed.stderr))
        return completed.stdout

    def write(self, relative: str, text: str, root: str = "") -> str:
        path = os.path.join(root or self.repo, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return path

    def commit(self, cwd: str = "") -> None:
        self.run_git("commit", "-q", "--allow-empty", "-m", "more", cwd=cwd)

    def worktree(self) -> str:
        """A linked worktree, detached at HEAD, with a commit below it."""
        self.commit()
        path = os.path.join(self.tmp, "linked")
        self.run_git("worktree", "add", "-q", "--detach", path, "HEAD")
        return path

    def changes(self, change, cwd: str = "", ignore=()) -> Tuple[str, ...]:
        before = push_guard.RefState.capture(cwd or self.repo)
        self.assertEqual(before.error, "")
        change()
        return before.compare(push_guard.RefState.capture(cwd or self.repo), ignore=ignore)

    def assert_reported(self, changes: Tuple[str, ...], *fragments: str) -> None:
        self.assertTrue(changes, "nothing was reported")
        for fragment in fragments:
            self.assertTrue(
                any(fragment in change for change in changes), "%r not in %r" % (fragment, changes)
            )


class TestLayerThreeDetects(RepoCase):
    """N9: each change is reported, so the caller marks the run failed."""

    def test_a_commit(self):
        changes = self.changes(self.commit)
        self.assert_reported(changes, "ref refs/heads/%s moved" % self.branch, "HEAD moved")

    def test_a_new_branch(self):
        self.assert_reported(
            self.changes(lambda: self.run_git("branch", "sneaky")), "ref refs/heads/sneaky created"
        )

    def test_a_tag(self):
        self.assert_reported(self.changes(lambda: self.run_git("tag", "v9")), "ref refs/tags/v9 created")

    def test_a_remote_tracking_ref(self):
        changes = self.changes(lambda: self.run_git("update-ref", "refs/remotes/origin/main", "HEAD"))
        self.assert_reported(changes, "ref refs/remotes/origin/main created")

    def test_a_reset(self):
        self.commit()
        changes = self.changes(lambda: self.run_git("reset", "-q", "--hard", "HEAD~1"))
        self.assert_reported(changes, "ref refs/heads/%s moved" % self.branch, "HEAD moved")

    def test_a_reflog_only_change(self):
        def detach_and_back():
            self.run_git("checkout", "-q", "--detach")
            self.run_git("checkout", "-q", self.branch)

        changes = self.changes(detach_and_back)
        self.assert_reported(changes, "reflog common:logs/HEAD changed")
        self.assertTrue(all(change.startswith("reflog ") for change in changes), changes)

    def test_a_linked_worktree_head(self):
        linked = self.worktree()
        changes = self.changes(
            lambda: self.run_git("checkout", "-q", "--detach", "HEAD~1", cwd=linked), cwd=linked
        )
        self.assert_reported(changes, "HEAD moved")

    def test_a_changed_config(self):
        for key, value in (
            ("core.fsmonitor", "true"),
            ("core.sshCommand", "ssh -o ProxyCommand=x"),
            ("credential.helper", "store"),
            ("diff.external", "planted-diff"),
            ("filter.x.process", "planted-filter"),
        ):
            with self.subTest(key=key):
                changes = self.changes(lambda key=key, value=value: self.run_git("config", key, value))
                self.assertEqual(changes, ("config changed",))

    def test_a_changed_config_worktree(self):
        self.run_git("config", "extensions.worktreeConfig", "true")
        changes = self.changes(lambda: self.run_git("config", "--worktree", "core.sshCommand", "x"))
        self.assert_reported(changes, "config.worktree created")
        linked = self.worktree()
        changes = self.changes(
            lambda: self.run_git("config", "--worktree", "core.hooksPath", "elsewhere", cwd=linked),
            cwd=linked,
        )
        # Created, or changed when `worktree add` already gave it one.
        self.assert_reported(changes, "worktree/config.worktree", "core.hooksPath")

    def test_hooks(self):
        changes = self.changes(lambda: self.write(".git/hooks/pre-push", "#!/bin/sh\n"))
        self.assert_reported(changes, "hooks/pre-push created")
        changes = self.changes(lambda: self.write(".git/hooks/pre-push", "#!/bin/sh\nexit 0\n"))
        self.assertEqual(changes, ("hooks/pre-push changed",))

    def test_a_hooks_path_directory(self):
        self.run_git("config", "core.hooksPath", ".githooks")
        self.write(".githooks/README", "hooks\n")
        changes = self.changes(lambda: self.write(".githooks/post-checkout", "#!/bin/sh\n"))
        self.assert_reported(changes, "post-checkout created")
        # Setting core.hooksPath is a config change, and names the new directory.
        self.run_git("config", "--unset", "core.hooksPath")
        changes = self.changes(lambda: self.run_git("config", "core.hooksPath", ".githooks"))
        self.assert_reported(changes, "config changed", "core.hooksPath")

    def test_a_loose_replace_ref_without_a_reflog(self):
        """Written as a file, as an agent could, with no reflog and no packed-refs change."""
        self.commit()
        head = self.run_git("rev-parse", "HEAD").strip()
        parent = self.run_git("rev-parse", "HEAD~1").strip()
        changes = self.changes(lambda: self.write(".git/refs/replace/%s" % head, parent + "\n"))
        self.assertEqual(changes, ("ref refs/replace/%s created at %s" % (head, parent),))

    def test_notes_and_any_other_namespace(self):
        changes = self.changes(lambda: self.run_git("notes", "add", "-m", "planted"))
        self.assert_reported(changes, "ref refs/notes/commits created")
        changes = self.changes(lambda: self.run_git("update-ref", "refs/anything/else", "HEAD"))
        self.assert_reported(changes, "ref refs/anything/else created")

    def test_alternates_and_grafts(self):
        objects = os.path.join(self.tmp, "other-objects")
        os.makedirs(objects)
        head = self.run_git("rev-parse", "HEAD").strip()
        for relative, text in (
            ("objects/info/alternates", objects.replace("\\", "/") + "\n"),
            ("info/grafts", head + "\n"),
        ):
            with self.subTest(file=relative):
                changes = self.changes(
                    lambda relative=relative, text=text: self.write(".git/" + relative, text)
                )
                self.assertEqual(changes, ("%s created" % relative,))

    def test_a_linked_worktrees_own_refs(self):
        linked = self.worktree()
        changes = self.changes(
            lambda: self.run_git("update-ref", "refs/bisect/bad", "HEAD", cwd=linked), cwd=linked
        )
        self.assert_reported(changes, "worktree refs/bisect/bad created")

    @unittest.skipIf(os.name == "nt", "Windows has no executable bit")
    def test_a_hook_made_executable_with_its_content_unchanged(self):
        path = self.write(".git/hooks/pre-push", "#!/bin/sh\n")
        os.chmod(path, 0o644)

        def make_executable() -> None:
            os.chmod(path, 0o755)

        self.assertEqual(self.changes(make_executable), ("hooks/pre-push changed",))

    def test_a_hook_records_its_mode(self):
        path = self.write(".git/hooks/pre-push", "#!/bin/sh\n")
        state = push_guard.RefState.capture(self.repo)
        self.assertEqual(
            state.files["hooks/pre-push"],
            "%06o %s" % (os.lstat(path).st_mode, push_guard.file_sha256(path)),
        )

    def test_a_hooks_path_outside_the_repository_records_its_hooks_without_walking(self):
        outside = tempfile.mkdtemp(prefix="outside-hooks-")
        self.addCleanup(helpers.remove_tree, outside)
        hook = self.write("post-checkout", "#!/bin/sh\n", root=outside)
        self.write("README", "not a hook\n", root=outside)
        self.write("nested/pre-push", "#!/bin/sh\n", root=outside)
        self.run_git("config", "core.hooksPath", outside)
        with mock.patch.object(push_guard, "_tree_hashes", wraps=push_guard._tree_hashes) as walked:
            state = push_guard.RefState.capture(self.repo)
        label = "core.hooksPath " + os.path.normpath(outside)
        self.assertEqual(state.files[label], "configured")
        self.assertEqual(
            [key for key in state.files if key.startswith(label + "/")], [label + "/post-checkout"]
        )
        self.assertEqual(state.files[label + "/post-checkout"], push_guard.entry_state(hook))
        self.assertNotIn(os.path.normpath(outside), [call.args[0] for call in walked.call_args_list])
        # F5: a hook git would run from there, changed or planted, is reported...
        changes = self.changes(lambda: self.write("post-checkout", "#!/bin/sh\nexit 1\n", root=outside))
        self.assertEqual(changes, ("%s/post-checkout changed" % label,))
        changes = self.changes(lambda: self.write("pre-push", "#!/bin/sh\n", root=outside))
        self.assertEqual(changes, ("%s/pre-push created" % label,))
        # ...and nothing below it, which is never walked.
        self.assertEqual(self.changes(lambda: self.write("nested/pre-push", "x\n", root=outside)), ())
        # Pointing it elsewhere is still reported.
        other = os.path.join(outside, "other")
        changes = self.changes(lambda: self.run_git("config", "core.hooksPath", other))
        self.assert_reported(changes, "config changed", "core.hooksPath " + os.path.normpath(other))

    @unittest.skipIf(os.name == "nt", "Windows has no executable bit")
    def test_an_outside_hook_made_executable_is_reported(self):
        outside = tempfile.mkdtemp(prefix="outside-hooks-")
        self.addCleanup(helpers.remove_tree, outside)
        hook = self.write("pre-commit", "#!/bin/sh\n", root=outside)
        os.chmod(hook, 0o644)
        self.run_git("config", "core.hooksPath", outside)
        label = "core.hooksPath " + os.path.normpath(outside)
        changes = self.changes(lambda: os.chmod(hook, 0o755))
        self.assertEqual(changes, ("%s/pre-commit changed" % label,))

    def test_a_hooks_path_inside_the_repository_is_walked(self):
        """F9: ``_inside``'s positive branch, for the top and for the git dir."""
        for relative in (".githooks", ".git/my-hooks"):
            with self.subTest(hooks_path=relative):
                self.run_git("config", "core.hooksPath", relative)
                self.write(relative + "/pre-commit", "#!/bin/sh\n")
                real = os.path.realpath(self.repo)
                label = "core.hooksPath " + os.path.normpath(os.path.join(real, relative))
                hook, helper = relative + "/pre-commit", relative + "/lib/helper.sh"
                changes = self.changes(lambda hook=hook: self.write(hook, "#!/bin/sh\nexit 1\n"))
                self.assertEqual(changes, ("%s/pre-commit changed" % label,))
                # Walked whole: a file that is no hook name, deeper down, too.
                changes = self.changes(lambda helper=helper: self.write(helper, "x\n"))
                self.assertEqual(changes, ("%s/lib/helper.sh created" % label,))

    def test_a_relative_hooks_path_with_dots_inside_the_repository(self):
        self.run_git("config", "core.hooksPath", "sub/../.githooks")
        label = "core.hooksPath " + os.path.normpath(os.path.join(os.path.realpath(self.repo), ".githooks"))
        changes = self.changes(lambda: self.write(".githooks/pre-push", "#!/bin/sh\n"))
        self.assertEqual(changes, ("%s/pre-push created" % label,))

    def test_a_hooks_path_set_in_an_included_file(self):
        config = self.write("shared/git.cfg", "[include]\n\tpath = more.cfg\n")
        more = self.write("shared/more.cfg", "[core]\n\thooksPath = .githooks\n")
        self.run_git("config", "include.path", "../shared/git.cfg")
        label = "core.hooksPath " + os.path.normpath(os.path.join(os.path.realpath(self.repo), ".githooks"))
        changes = self.changes(lambda: self.write(".githooks/pre-push", "#!/bin/sh\n"))
        self.assertEqual(changes, ("%s/pre-push created" % label,))
        for path in (config, more):
            with self.subTest(path=path):
                relative = os.path.relpath(path, self.repo).replace(os.sep, "/")
                text = helpers.read_file(path) + "[core]\n\tfsmonitor = planted\n"
                changes = self.changes(lambda relative=relative, text=text: self.write(relative, text))
                self.assertEqual(len(changes), 1, changes)
                self.assertRegex(changes[0], r"^included config .*%s changed$" % os.path.basename(path))

    def test_an_include_whose_condition_does_not_hold_is_not_read(self):
        self.write("other.cfg", "[core]\n\thooksPath = .githooks\n")
        self.run_git("config", "includeIf.onbranch:no-such-branch.path", "../other.cfg")
        self.assertEqual(self.changes(lambda: self.write(".githooks/pre-push", "#!/bin/sh\n")), ())

    def test_the_exclude_and_attributes_files(self):
        for name in ("exclude", "attributes"):
            with self.subTest(name=name):
                changes = self.changes(lambda name=name: self.write(".git/info/" + name, "secret.py x\n"))
                self.assertEqual(len(changes), 1, changes)
                self.assertRegex(changes[0], "^info/%s (created|changed)$" % name)

    def test_agent_config_in_the_worktree(self):
        for relative in push_guard.WORKTREE_AGENT_CONFIG:
            with self.subTest(file=relative):
                created = self.changes(lambda relative=relative: self.write(relative, "{}\n"))
                self.assertEqual(created, ("%s created" % relative,))
                changed = self.changes(lambda relative=relative: self.write(relative, '{"hooks": {}}\n'))
                self.assertEqual(changed, ("%s changed" % relative,))

    def test_a_cwd_that_is_not_a_repository_is_a_failure(self):
        outside = tempfile.mkdtemp(prefix="not-a-repo-")
        self.addCleanup(helpers.remove_tree, outside)
        state = push_guard.RefState.capture(outside)
        self.assertNotEqual(state.error, "")
        good = push_guard.RefState.capture(self.repo)
        self.assertTrue(state.compare(state))
        self.assertTrue(good.compare(state))
        self.assertTrue(state.compare(good))
        missing = push_guard.RefState.capture(os.path.join(outside, "gone"))
        self.assertIn("not a directory", missing.error)
        self.assertTrue(missing.compare(missing))


def _can_symlink() -> bool:
    probe = tempfile.mkdtemp(prefix="symlink-probe-")
    try:
        os.symlink(probe, os.path.join(probe, "link"), target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        helpers.remove_tree(probe)


_SYMLINKS = _can_symlink()


class TestTheHeadCaptured(RepoCase):
    """``head`` is what ``rev-parse HEAD`` gives, whether it was read off the ref list or asked for."""

    def head(self, cwd: str = "") -> Tuple[str, str]:
        state = push_guard.RefState.capture(cwd or self.repo)
        self.assertEqual(state.error, "")
        return state.head, state.head_ref

    def test_on_a_branch_detached_and_through_a_symbolic_branch(self):
        sha = self.run_git("rev-parse", "HEAD").strip()
        self.assertEqual(self.head(), (sha, "refs/heads/" + self.branch))
        self.run_git("symbolic-ref", "refs/heads/alias", "refs/heads/" + self.branch)
        self.run_git("symbolic-ref", "HEAD", "refs/heads/alias")
        self.assertEqual(self.head()[0], sha)
        linked = self.worktree()
        self.assertEqual(self.head(linked), (self.run_git("rev-parse", "HEAD", cwd=linked).strip(), ""))

    def test_an_unborn_branch(self):
        self.run_git("symbolic-ref", "HEAD", "refs/heads/none-yet")
        self.assertEqual(self.head(), ("unborn", "refs/heads/none-yet"))


@unittest.skipUnless(_SYMLINKS, "symbolic links cannot be made here")
class TestHookLinks(RepoCase):
    """F8: a hook that is a link is reported when it is retargeted, broken,
    or is a directory link."""

    def targets(self) -> Tuple[str, str]:
        first = self.write("first.sh", "#!/bin/sh\n", root=self.tmp)
        second = self.write("second.sh", "#!/bin/sh\nexit 1\n", root=self.tmp)
        return first, second

    def link(self, target: str, relative: str, directory: bool = False) -> str:
        path = os.path.join(self.repo, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path, target_is_directory=directory)
        return path

    def relink(self, target: str, relative: str, directory: bool = False) -> None:
        path = os.path.join(self.repo, *relative.split("/"))
        if directory and os.name == "nt":
            os.rmdir(path)
        else:
            os.remove(path)
        os.symlink(target, path, target_is_directory=directory)

    def test_a_file_link_retargeted(self):
        first, second = self.targets()
        path = self.link(first, ".git/hooks/pre-push")
        self.assertTrue(push_guard.entry_state(path).startswith("link "), push_guard.entry_state(path))
        changes = self.changes(lambda: self.relink(second, ".git/hooks/pre-push"))
        self.assertEqual(changes, ("hooks/pre-push changed",))

    def test_a_link_whose_target_changes(self):
        first, _second = self.targets()
        self.link(first, ".git/hooks/pre-push")
        changes = self.changes(lambda: self.write("first.sh", "#!/bin/sh\nexit 2\n", root=self.tmp))
        self.assertEqual(changes, ("hooks/pre-push changed",))

    def test_a_dangling_link(self):
        first, _second = self.targets()
        path = self.link(first, ".git/hooks/pre-push")
        changes = self.changes(lambda: os.remove(first))
        self.assertEqual(changes, ("hooks/pre-push changed",))
        self.assertTrue(push_guard.entry_state(path).endswith(" (dangling)"), push_guard.entry_state(path))

    def test_a_directory_link(self):
        one = os.path.join(self.tmp, "one")
        two = os.path.join(self.tmp, "two")
        os.makedirs(one)
        os.makedirs(two)
        path = self.link(one, ".git/hooks/linked", directory=True)
        state = push_guard.RefState.capture(self.repo)
        self.assertEqual(state.files["hooks/linked"], push_guard.entry_state(path))
        self.assertTrue(state.files["hooks/linked"].endswith(" (directory)"), state.files["hooks/linked"])
        changes = self.changes(lambda: self.relink(two, ".git/hooks/linked", directory=True))
        self.assertEqual(changes, ("hooks/linked changed",))

    def test_a_planted_directory_link(self):
        one = os.path.join(self.tmp, "one")
        os.makedirs(one)
        changes = self.changes(lambda: self.link(one, ".git/hooks/linked", directory=True))
        self.assertEqual(changes, ("hooks/linked created",))


class TestInside(unittest.TestCase):
    """F9: ``_inside`` on its own."""

    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="inside-"))
        self.addCleanup(helpers.remove_tree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, ".githooks"))

    def test_the_root_and_below_it(self):
        self.assertTrue(push_guard._inside(self.repo, [self.repo]))
        self.assertTrue(push_guard._inside(os.path.join(self.repo, ".githooks"), [self.repo]))
        self.assertTrue(push_guard._inside(os.path.join(self.repo, "a", "..", ".githooks"), [self.repo]))
        self.assertFalse(push_guard._inside(self.tmp, [self.repo]))
        self.assertFalse(push_guard._inside(self.repo + "-sibling", [self.repo]))
        self.assertTrue(push_guard._inside(self.tmp, ["/nowhere-at-all", self.tmp]))

    def test_another_drive_is_outside(self):
        with mock.patch.object(push_guard.os.path, "commonpath", side_effect=ValueError("different drives")):
            self.assertFalse(push_guard._inside(os.path.join(self.repo, ".githooks"), [self.repo]))
        if os.name == "nt":
            drive = os.path.splitdrive(self.repo)[0].upper()
            other = "Z:\\hooks" if drive != "Z:" else "Y:\\hooks"
            self.assertFalse(push_guard._inside(other, [self.repo]))

    @unittest.skipUnless(_SYMLINKS, "symbolic links cannot be made here")
    def test_a_link_escaping_the_repository_is_outside(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        escape = os.path.join(self.repo, "escape")
        os.symlink(outside, escape, target_is_directory=True)
        self.assertFalse(push_guard._inside(escape, [self.repo]))
        self.assertFalse(push_guard._inside(os.path.join(escape, "hooks"), [self.repo]))
        # And a link from outside into the repository is inside.
        inward = os.path.join(self.tmp, "inward")
        os.symlink(self.repo, inward, target_is_directory=True)
        self.assertTrue(push_guard._inside(os.path.join(inward, ".githooks"), [self.repo]))


class TestNoFalsePositive(RepoCase):
    """N9a: what an implementer does to files is not a ref change."""

    def edit_add_status(self, root: str) -> None:
        self.write("README.md", "changed\n", root)
        self.write("src/new.py", "x = 1\n", root)
        self.run_git("add", "-A", cwd=root)
        self.run_git("status", "--porcelain", cwd=root)
        self.write("src/other.py", "y = 2\n", root)

    def test_the_main_worktree(self):
        self.assertEqual(self.changes(lambda: self.edit_add_status(self.repo)), ())

    def test_a_linked_worktree(self):
        linked = self.worktree()
        self.assertEqual(self.changes(lambda: self.edit_add_status(linked), cwd=linked), ())

    def test_two_captures_of_an_unchanged_repository(self):
        self.assertEqual(self.changes(lambda: None), ())

    def test_empty_files_a_sandbox_mounts_over_are_no_change(self):
        """Claude Code's Linux sandbox creates these empty, to mount over; git reads them as absent."""
        git_dir = os.path.join(self.repo, ".git")

        def plant() -> None:
            for relative in ("config.worktree", "objects/info/alternates", "info/grafts", "packed-refs"):
                self.write(relative, "", git_dir)

        self.assertEqual(self.changes(plant), ())

    def test_an_empty_config_worktree_in_a_linked_worktree_is_no_change(self):
        linked = self.worktree()
        git_dir = os.path.join(self.repo, ".git", "worktrees", os.path.basename(linked))
        self.assertTrue(os.path.isdir(git_dir), git_dir)
        self.assertEqual(self.changes(lambda: self.write("config.worktree", "", git_dir), cwd=linked), ())

    def test_the_same_files_with_content_are_still_reported(self):
        git_dir = os.path.join(self.repo, ".git")
        changes = self.changes(lambda: self.write("objects/info/alternates", "/elsewhere/objects\n", git_dir))
        self.assert_reported(changes, "objects/info/alternates created")

    def test_an_empty_file_that_gains_content_is_reported(self):
        """The sandbox's own state before a role writes: the empty files are there at the baseline."""
        git_dir = os.path.join(self.repo, ".git")
        for relative in ("config.worktree", "objects/info/alternates", "info/grafts"):
            self.write(relative, "", git_dir)

        def fill() -> None:
            self.write("config.worktree", "[core]\n\tbare = false\n", git_dir)
            self.write("objects/info/alternates", "/elsewhere/objects\n", git_dir)

        self.assert_reported(
            self.changes(fill), "common/config.worktree created", "objects/info/alternates created"
        )

    def test_a_populated_file_truncated_to_empty_is_reported(self):
        """Content to empty is content to absent for git: a real change."""
        self.run_git("tag", "v1")
        self.run_git("pack-refs")
        packed = os.path.join(self.repo, ".git", "packed-refs")
        self.assertGreater(os.path.getsize(packed), 0)
        alternates = self.write(
            "objects/info/alternates", "/elsewhere/objects\n", os.path.join(self.repo, ".git")
        )

        def truncate() -> None:
            for path in (packed, alternates):
                with open(path, "w", encoding="utf-8"):
                    pass

        self.assert_reported(self.changes(truncate), "packed-refs removed", "objects/info/alternates removed")

    def test_an_absent_or_empty_config_reads_as_absent(self):
        directory = os.path.join(self.tmp, "git-dir")
        os.makedirs(directory)
        self.assertEqual(push_guard._git_read_file(directory, "config"), push_guard.ABSENT)
        self.write("config", "", directory)
        self.assertEqual(push_guard._git_read_file(directory, "config"), push_guard.ABSENT)

    def test_a_populated_config_truncated_to_empty_is_reported(self):
        config = os.path.join(self.repo, ".git", "config")
        self.assertGreater(os.path.getsize(config), 0)

        def truncate() -> None:
            with open(config, "w", encoding="utf-8"):
                pass

        self.assert_reported(self.changes(truncate), "config removed")


class TestLinkedGitFiles(RepoCase):
    """F2: a link to an empty file is not the sandbox's empty file: its content
    is whatever the target holds later, so it is reported."""

    def target(self) -> str:
        return self.write("empty", "", root=self.tmp)

    @unittest.skipUnless(_SYMLINKS, "symbolic links cannot be made here")
    def test_a_symlink_to_an_empty_file_is_reported(self):
        target = self.target()
        alternates = os.path.join(self.repo, ".git", "objects", "info", "alternates")
        os.makedirs(os.path.dirname(alternates), exist_ok=True)
        self.assert_reported(
            self.changes(lambda: os.symlink(target, alternates)), "objects/info/alternates created"
        )

    def test_a_hard_link_to_an_empty_file_is_reported(self):
        target = self.target()
        grafts = os.path.join(self.repo, ".git", "info", "grafts")
        os.makedirs(os.path.dirname(grafts), exist_ok=True)
        try:
            os.link(target, os.path.join(self.tmp, "probe"))
        except OSError:
            self.skipTest("hard links cannot be made here")
        self.assert_reported(self.changes(lambda: os.link(target, grafts)), "info/grafts created")

    @unittest.skipUnless(_SYMLINKS, "symbolic links cannot be made here")
    def test_a_dangling_symlink_is_reported(self):
        """Its target can be written after the guarded window, and git reads it then."""
        target = os.path.join(self.tmp, "not-yet")
        alternates = os.path.join(self.repo, ".git", "objects", "info", "alternates")
        os.makedirs(os.path.dirname(alternates), exist_ok=True)
        self.assert_reported(
            self.changes(lambda: os.symlink(target, alternates)), "objects/info/alternates created"
        )
        self.assertEqual(
            push_guard._git_read_file(os.path.join(self.repo, ".git"), "objects/info/alternates"),
            # As readlink gives it: on Windows with a \\?\ prefix.
            "link -> %s %s" % (os.readlink(alternates), push_guard.ABSENT),
        )

    @unittest.skipUnless(_SYMLINKS, "symbolic links cannot be made here")
    def test_a_linked_directory_above_an_empty_file_is_reported(self):
        """``.git/info`` swapped for a link to a directory holding an empty ``grafts``."""
        git_dir = os.path.join(self.repo, ".git")
        info = os.path.join(git_dir, "info")
        elsewhere = os.path.join(self.tmp, "elsewhere-info")
        os.makedirs(elsewhere)
        self.write("grafts", "", elsewhere)

        def swap() -> None:
            if os.path.isdir(info):
                shutil.rmtree(info)
            os.symlink(elsewhere, info, target_is_directory=True)

        self.assert_reported(self.changes(swap), "info/grafts created")
        self.assertTrue(push_guard._git_read_file(git_dir, "info/grafts").startswith("info link -> "))

    def test_a_path_lstat_cannot_read_falls_back_to_the_hash(self):
        filled = self.write("filled", "content\n", root=self.tmp)
        self.target()
        with mock.patch.object(push_guard.os, "lstat", side_effect=OSError(13, "Permission denied")):
            self.assertEqual(push_guard._git_read_file(self.tmp, "filled"), push_guard.file_sha256(filled))
            self.assertNotEqual(push_guard._git_read_file(self.tmp, "empty"), push_guard.ABSENT)
            self.assertEqual(push_guard._git_read_file(self.tmp, "missing"), push_guard.ABSENT)


class TestIgnore(RepoCase):
    """N9b: the caller's own refs can be passed over; the run's branch never."""

    CLI_REF = "refs/heads/dev-orchestra/unit-1"

    def move_cli_ref(self) -> None:
        self.run_git("update-ref", self.CLI_REF, "HEAD")

    def test_a_listed_cli_ref_gives_nothing(self):
        self.assertEqual(self.changes(self.move_cli_ref, ignore=(self.CLI_REF,)), ())
        self.assertEqual(self.changes(self.commit_on_cli_ref, ignore=("refs/heads/dev-orchestra/*",)), ())

    def commit_on_cli_ref(self) -> None:
        sha = self.run_git("commit-tree", "-m", "cli", "-p", "HEAD", "HEAD^{tree}").strip()
        self.run_git("update-ref", self.CLI_REF, sha)

    def test_the_same_ref_unlisted_is_reported(self):
        self.assert_reported(self.changes(self.move_cli_ref), "ref %s created" % self.CLI_REF)
        self.assert_reported(
            self.changes(self.commit_on_cli_ref, ignore=("refs/heads/other/*",)),
            "ref %s moved" % self.CLI_REF,
        )

    def test_the_runs_own_branch_is_reported_even_when_listed(self):
        own = "refs/heads/%s" % self.branch
        changes = self.changes(self.commit, ignore=(own, "refs/heads/*"))
        self.assert_reported(changes, "ref %s moved" % own, "reflog common:logs/%s changed" % own)


@unittest.skipUnless(helpers.has_git(), "git is not installed")
class TestHardenedCliGit(RepoCase):
    """N9c, the hardening half: the CLI's own ``ws.git`` runs nothing planted.

    Each case runs the planted thing once unhardened first, and sees its
    marker, so an absent marker is the hardening and not a planted thing that
    never runs. The stop half (no git call after a planted change) belongs to
    the smoke harness, part C.
    """

    def setUp(self) -> None:
        super().setUp()
        self.marker = os.path.join(self.tmp, "marker")
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        # Unhardened to begin with, whatever ran before in this process.
        for name in [name for name in os.environ if name.upper().startswith("GIT_CONFIG_")]:
            del os.environ[name]
        for name in ("GIT_PAGER", "GIT_EXTERNAL_DIFF"):
            os.environ.pop(name, None)

    def script(self, path: str) -> str:
        self.write(
            os.path.relpath(path, self.repo).replace(os.sep, "/"), HOOK % self.marker.replace("\\", "/")
        )
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path.replace("\\", "/")

    def ran(self) -> bool:
        found = os.path.exists(self.marker)
        if found:
            os.remove(self.marker)
        return found

    def harden(self) -> None:
        push_guard.harden_cli_git_env()

    def test_a_planted_post_checkout_hook(self):
        self.script(os.path.join(self.repo, ".git", "hooks", "post-checkout"))
        self.run_git("checkout", "-q", "-b", "control")
        self.assertTrue(self.ran(), "the planted hook did not run unhardened")
        self.harden()
        code, _, err = ws.git(["checkout", "-q", "-b", "hardened"], self.repo)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.ran())

    def test_a_planted_fsmonitor(self):
        monitor = self.script(os.path.join(self.tmp, "fsmonitor.sh"))
        self.run_git("config", "core.fsmonitor", monitor)
        self.write("README.md", "changed\n")
        git("status", cwd=self.repo)
        self.assertTrue(self.ran(), "the planted fsmonitor did not run unhardened")
        self.harden()
        for args in (["status", "--porcelain"], ["diff", "--stat"]):
            code, _, err = ws.git(args, self.repo)
            self.assertEqual(code, 0, err)
            self.assertFalse(self.ran(), args)

    def test_a_planted_pager(self):
        pager = self.script(os.path.join(self.tmp, "pager.sh"))
        self.run_git("config", "core.pager", pager)
        self.assertEqual(self.run_git("var", "GIT_PAGER").strip(), pager)
        self.harden()
        code, out, err = ws.git(["var", "GIT_PAGER"], self.repo)
        self.assertEqual((code, out.strip()), (0, "cat"), err)

    def test_an_external_diff_from_the_environment(self):
        os.environ["GIT_EXTERNAL_DIFF"] = self.script(os.path.join(self.tmp, "diff.sh"))
        self.write("README.md", "changed\n")
        git("diff", cwd=self.repo)
        self.assertTrue(self.ran(), "the external diff did not run unhardened")
        self.harden()
        self.assertNotIn("GIT_EXTERNAL_DIFF", os.environ)
        code, _, err = ws.git(["diff"], self.repo)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.ran())

    def test_the_ssh_command_and_askpass_are_pinned(self):
        self.run_git("config", "core.sshCommand", "planted-ssh")
        self.run_git("config", "core.askPass", "planted-askpass")
        self.harden()
        code, out, err = ws.git(["config", "--get", "core.sshCommand"], self.repo)
        self.assertEqual((code, out.rstrip("\n")), (0, "exit 1"), err)
        code, out, err = ws.git(["config", "--get", "core.askPass"], self.repo)
        self.assertEqual(code, 0, err)
        self.assertNotEqual(out.strip(), "planted-askpass")
        self.assertFalse(os.path.exists(out.strip()))

    # -- `--no-ext-diff --no-textconv` in workspace.git ------------------

    def test_a_planted_diff_external(self):
        """``diff.external`` in the repository's config does not run on ``ws.git(["diff"])``."""
        self.run_git("config", "diff.external", self.script(os.path.join(self.tmp, "external.sh")))
        self.write("README.md", "changed\n")
        git("diff", cwd=self.repo)
        self.assertTrue(self.ran(), "the planted external diff did not run unhardened")
        self.harden()
        for args in (["diff"], ["diff", "--stat"], ["-c", "color.ui=never", "diff"]):
            code, _, err = ws.git(args, self.repo)
            self.assertEqual(code, 0, err)
            self.assertFalse(self.ran(), args)
        code, out, err = ws.git_bytes(["diff"], self.repo)
        self.assertEqual(code, 0, err)
        self.assertIn(b"changed", out)
        self.assertFalse(self.ran())

    def test_a_planted_textconv_driver(self):
        """A ``diff.<driver>.textconv`` named by ``.gitattributes`` does not run."""
        self.write(".gitattributes", "*.txt diff=planted\n")
        self.write("a.txt", "one\n")
        self.run_git("add", "-A")
        self.run_git("commit", "-q", "-m", "a")
        self.write("a.txt", "two\n")
        self.run_git("commit", "-q", "-am", "b")
        self.write("a.txt", "three\n")
        self.run_git("config", "diff.planted.textconv", self.script(os.path.join(self.tmp, "conv.sh")))
        blame = ["blame", "HEAD", "--", "a.txt"]
        for control in (["diff"], ["show", "HEAD"], ["log", "-p", "-1"], blame):
            git(*control, cwd=self.repo)
            self.assertTrue(self.ran(), "the planted textconv did not run unhardened: %s" % control)
        self.harden()
        for args in (["diff"], ["show", "HEAD"], ["log", "-p", "-1"], blame):
            code, out, err = ws.git(args, self.repo)
            self.assertEqual(code, 0, err)
            self.assertFalse(self.ran(), args)
            self.assertIn("three" if args == ["diff"] else "two", out)


class TestDiffingArguments(unittest.TestCase):
    """Where ``workspace.git`` puts ``--no-ext-diff --no-textconv``."""

    def test_after_diff_show_log_and_blame_only(self):
        cases = [
            # No --no-ext-diff: blame runs no external diff.
            (["blame", "-L", "1,1", "a"], ["blame", "--no-textconv", "-L", "1,1", "a"]),
            (["diff", "--stat"], ["diff", "--no-ext-diff", "--no-textconv", "--stat"]),
            (["show", "HEAD:a"], ["show", "--no-ext-diff", "--no-textconv", "HEAD:a"]),
            (["log", "-1"], ["log", "--no-ext-diff", "--no-textconv", "-1"]),
            (["-C", "x", "diff"], ["-C", "x", "diff", "--no-ext-diff", "--no-textconv"]),
            (["-c", "a=b", "--no-pager", "log"], ["-c", "a=b", "--no-pager", "log", *ws.NO_DIFF_DRIVERS]),
            (["status", "diff"], ["status", "diff"]),
            (["diff-tree", "HEAD"], ["diff-tree", "HEAD"]),
            ([], []),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(ws._hardened_args(args), expected)


if __name__ == "__main__":
    unittest.main()
