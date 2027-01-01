"""Withholding generated and vendored files from the review diff.

A reviewer reads a diff to judge code somebody wrote. A lockfile, a bundle and
a recorded snapshot were not written, cost the same tokens as real code, and
are sent once per reviewer and once per round -- so a routine dependency bump
regularly costs more than the change it accompanies.

The risk being tested against is the obvious one: an exclusion that hides real
work. Every test here is therefore about the *visibility* of what was withheld
as much as the saving. Withheld is not hidden -- the file is still named to the
reviewer, with how many lines changed, and one flag brings it back in full.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import unittest
from typing import Optional
from unittest import mock

from helpers import IsolatedCase, has_git, remove_tree

from orchestra import config as config_mod
from orchestra import release, review_snapshot, review_tests, worktrees
from orchestra import review as review_mod
from orchestra import workspace as ws

LOCKFILE = json.dumps({"packages": {"p%d" % i: {"version": "1.0.%d" % i} for i in range(200)}}, indent=2)
LOCKFILE_BUMPED = json.dumps(
    {"packages": {"p%d" % i: {"version": "2.0.%d" % i} for i in range(200)}}, indent=2
)


# --------------------------------------------------------------------------- matching


class TestPatternMatching(unittest.TestCase):
    def test_a_pattern_without_a_slash_matches_at_any_depth(self):
        """``*.lock`` has to catch a lockfile wherever it lives."""
        self.assertEqual(review_mod.withholds("Gemfile.lock", ["*.lock"]), "*.lock")
        self.assertEqual(review_mod.withholds("api/Gemfile.lock", ["*.lock"]), "*.lock")

    def test_a_pattern_with_a_slash_is_matched_against_the_whole_path(self):
        self.assertEqual(review_mod.withholds("dist/app.js", ["dist/*"]), "dist/*")
        self.assertFalse(review_mod.withholds("src/dist_helper.py", ["dist/*"]))

    def test_a_nested_directory_needs_its_own_pattern(self):
        """The defaults spell out both forms rather than implying a ``**``."""
        self.assertFalse(review_mod.withholds("packages/a/dist/x.js", ["dist/*"]))
        self.assertEqual(review_mod.withholds("packages/a/dist/x.js", ["*/dist/*"]), "*/dist/*")

    def test_matching_is_case_sensitive_on_every_platform(self):
        """A snapshot taken on Windows must contain what Linux would produce."""
        self.assertFalse(review_mod.withholds("APP.MIN.JS", ["*.min.js"]))

    def test_the_first_matching_pattern_is_the_one_reported(self):
        self.assertEqual(review_mod.withholds("x.lock", ["*.lock", "x.lock"]), "*.lock")

    def test_no_patterns_withholds_nothing(self):
        self.assertFalse(review_mod.withholds("package-lock.json", []))

    def test_junk_in_the_pattern_list_is_skipped_not_raised_on(self):
        # Entries that are not patterns, on purpose: a hand-edited config can hold them.
        self.assertEqual(review_mod.withholds("a.lock", [None, "", 7, "*.lock"]), "*.lock")  # pyright: ignore[reportArgumentType]

    def test_source_files_are_never_withheld_by_the_defaults(self):
        for path in ("app.py", "src/main.rs", "lib/dist_utils.go", "build_config.py", "app/vendor.ts"):
            self.assertFalse(review_mod.withholds(path, review_mod.DEFAULT_EXCLUDE), path)

    def test_the_defaults_leave_out_anything_ambiguous(self):
        """``build/`` is hand-written often enough that hiding it is worse than
        paying for it. Silently dropping real work is the failure to avoid."""
        self.assertFalse(review_mod.withholds("build/main.c", review_mod.DEFAULT_EXCLUDE))


class TestNumstatParsing(unittest.TestCase):
    def test_a_plain_change(self):
        self.assertEqual(review_snapshot._parse_numstat("3\t1\tapp.py\0"), [(3, 1, "app.py", "")])

    def test_a_binary_file_has_no_counts_and_is_not_counted_as_zero(self):
        self.assertEqual(review_snapshot._parse_numstat("-\t-\tlogo.png\0"), [(None, None, "logo.png", "")])

    def test_a_rename_reports_both_paths(self):
        """The readable form is ``src/{old => new}.py``, which cannot be
        unpicked for a path containing a brace. The NUL form can -- and the
        name a file was renamed *from* is what the risk check needs, since the
        diff itself only carries where it landed."""
        self.assertEqual(
            review_snapshot._parse_numstat("0\t0\t\0src/old.py\0src/new.py\0"),
            [(0, 0, "src/new.py", "src/old.py")],
        )

    def test_records_after_a_rename_are_still_read(self):
        parsed = review_snapshot._parse_numstat("0\t0\t\0a.py\0b.py\0" + "5\t2\tc.py\0")
        self.assertEqual(parsed, [(0, 0, "b.py", "a.py"), (5, 2, "c.py", "")])

    def test_empty_output_is_no_records_rather_than_an_error(self):
        self.assertEqual(review_snapshot._parse_numstat(""), [])


class TestWithheldRendering(unittest.TestCase):
    def test_the_note_names_the_file_and_its_size(self):
        note = review_mod.render_withheld(
            [{"path": "package-lock.json", "pattern": "*", "added": 400, "deleted": 12}]
        )
        self.assertIn("package-lock.json", note)
        self.assertIn("+400 -12", note)

    def test_a_binary_file_says_binary_rather_than_a_made_up_count(self):
        note = review_mod.render_withheld([{"path": "logo.png", "added": None, "deleted": None}])
        self.assertIn("binary", note)

    def test_nothing_withheld_produces_no_note(self):
        self.assertEqual(review_mod.render_withheld([]), "")


# --------------------------------------------------------------------------- snapshot


@unittest.skipUnless(has_git(), "git is required for review snapshots")
class TestSnapshotExclusions(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "def add(a, b):\n    return a + b\n")
        self.write("package-lock.json", LOCKFILE)
        self.write("dist/bundle.min.js", "var a=1;\n")
        self.commit_all("init")
        self.workspace = self.cli_workspace()

    def change_everything(self):
        self.write("app.py", "def add(a, b):\n    return a - b\n")
        self.write("package-lock.json", LOCKFILE_BUMPED)
        self.write("dist/bundle.min.js", "var a=2;var b=3;\n")

    def test_the_withheld_body_is_absent_but_the_source_diff_is_there(self):
        self.change_everything()
        review_mod.create_snapshot(self.workspace)
        diff = ws.read_text(self.workspace.snapshot_path)
        self.assertIn("return a - b", diff)
        self.assertNotIn("2.0.1", diff)
        self.assertNotIn("var b=3", diff)

    def test_the_withheld_file_is_still_named_with_its_line_counts(self):
        """Withheld is not hidden: a review that turns on a dependency version
        has to be able to go and read it."""
        self.change_everything()
        meta = review_mod.create_snapshot(self.workspace)
        withheld = {entry["path"]: entry for entry in meta["withheld"]}
        self.assertEqual(sorted(withheld), ["dist/bundle.min.js", "package-lock.json"])
        self.assertEqual(withheld["package-lock.json"]["added"], 200)
        self.assertEqual(withheld["package-lock.json"]["pattern"], "package-lock.json")

    def test_the_saving_is_the_point_of_the_exercise(self):
        self.change_everything()
        withheld = review_mod.create_snapshot(self.workspace)
        everything = review_mod.create_snapshot(self.workspace, exclude=())
        self.assertLess(withheld["bytes"] * 10, everything["bytes"])

    def test_passing_no_patterns_reviews_everything(self):
        self.change_everything()
        meta = review_mod.create_snapshot(self.workspace, exclude=())
        self.assertEqual(meta["withheld"], [])
        self.assertIn("package-lock.json", meta["files"])
        self.assertIn("2.0.1", ws.read_text(self.workspace.snapshot_path))

    def test_the_patterns_in_force_are_recorded_with_the_snapshot(self):
        """A snapshot has to be able to explain itself after the fact."""
        self.change_everything()
        meta = review_mod.create_snapshot(self.workspace, exclude=["*.json"])
        self.assertEqual(meta["exclude_patterns"], ["*.json"])

    def test_an_untracked_generated_file_is_withheld_too(self):
        self.write("yarn.lock", "# lots of resolved versions\n" * 50)
        meta = review_mod.create_snapshot(self.workspace)
        self.assertIn("yarn.lock", [entry["path"] for entry in meta["withheld"]])
        self.assertNotIn("yarn.lock", meta["untracked_included"])
        self.assertNotIn("resolved versions", ws.read_text(self.workspace.snapshot_path))

    def test_an_untracked_source_file_is_still_included(self):
        self.write("new_module.py", "print('hi')\n")
        meta = review_mod.create_snapshot(self.workspace)
        self.assertIn("new_module.py", meta["untracked_included"])
        self.assertEqual(meta["withheld"], [])

    def test_a_change_that_is_entirely_generated_is_empty_but_explains_itself(self):
        """An empty snapshot for this reason is not the same as no changes."""
        self.write("package-lock.json", LOCKFILE_BUMPED)
        meta = review_mod.create_snapshot(self.workspace)
        self.assertTrue(meta["empty"])
        self.assertTrue(meta["withheld"])
        prompt = review_mod.build_review_prompt({"id": "r"}, self.workspace, "").text
        self.assertIn("No diff to show: the contents of every changed file are withheld.", prompt)
        self.assertIn("- package-lock.json (+", prompt)
        self.assertIn("package-lock.json (+", review_mod.nothing_shown_note(meta))

    def test_a_binary_file_is_withheld_without_inventing_a_line_count(self):
        self.write("logo.min.js", "\x00\x01binary-ish\x00")
        self.commit_all("add binary")
        with open(os.path.join(self.project, "logo.min.js"), "wb") as handle:
            handle.write(b"\x00\x02changed\x00")
        meta = review_mod.create_snapshot(self.workspace)
        entry = next(e for e in meta["withheld"] if e["path"] == "logo.min.js")
        self.assertIsNone(entry["added"])

    def test_a_moved_file_is_a_rename_rather_than_a_delete_plus_an_add(self):
        """Rename detection is a saving in its own right: a moved file costs a
        header instead of twice its length.

        It needs the move to be staged. An unstaged ``mv`` leaves git with a
        deletion and an untracked file, which are two unrelated facts as far as
        ``git diff`` is concerned -- so that case still costs full price, and
        this asserts the case that can be improved rather than the one that
        cannot.
        """
        self.git("mv", "app.py", "renamed.py")
        review_mod.create_snapshot(self.workspace)
        diff = ws.read_text(self.workspace.snapshot_path)
        self.assertIn("rename from app.py", diff)
        self.assertNotIn("-def add(a, b):", diff)

    def test_the_reviewer_prompt_carries_the_withheld_list(self):
        self.change_everything()
        review_mod.create_snapshot(self.workspace)
        prompt = review_mod.build_review_prompt(
            {"id": "r1", "role": "general"},
            self.workspace,
            ws.read_text(self.workspace.snapshot_path),
        ).text
        self.assertIn("package-lock.json", prompt)
        self.assertIn("withheld", prompt)
        # The note is a list of names, not an essay: it rides along on every
        # reviewer prompt in every round.
        self.assertLess(len(review_mod.render_withheld([{"path": "a.lock", "added": 1, "deleted": 1}])), 200)

    def test_a_snapshot_with_nothing_withheld_says_nothing_about_it(self):
        self.write("app.py", "def add(a, b):\n    return a * b\n")
        review_mod.create_snapshot(self.workspace)
        prompt = review_mod.build_review_prompt(
            {"id": "r1", "role": "general"},
            self.workspace,
            ws.read_text(self.workspace.snapshot_path),
        ).text
        self.assertNotIn("withheld", prompt)


@unittest.skipUnless(has_git(), "git is required for review snapshots")
class TestUntrackedFileNames(IsolatedCase):
    """Untracked names reach the snapshot as they are on disk (#260).

    ``core.quotePath`` is on by default, and without ``-z`` git hands back a
    non-ASCII name C-quoted, which names no file -- so a new module with a
    Japanese name vanished from the diff, the withheld list and the paths the
    risk check reads, all at once.
    """

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        # Set here rather than relied on: a machine whose global config turns
        # it off would otherwise pass this test without exercising anything.
        self.git("config", "core.quotePath", "true")
        self.write("app.py", "A = 1\n")
        self.commit_all("init")
        self.workspace = self.cli_workspace()

    def test_japanese_names_and_spaces_are_diffed(self):
        names = ["日本語.py", "a b.py", "ディレクトリ 名/モジュール.py", " leading.py"]
        for index, name in enumerate(names):
            self.write(name, "VALUE_%d = 1\n" % index)
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(sorted(meta["untracked_included"]), sorted(names))
        for name in names:
            self.assertIn(name, meta["files"])
            self.assertIn(name, meta["changed_paths"])
        diff = ws.read_text(self.workspace.snapshot_path)
        for index in range(len(names)):
            self.assertIn("+VALUE_%d = 1" % index, diff)
        self.assertEqual(meta["withheld"], [])

    @unittest.skipIf(os.name == "nt", "Windows does not allow a newline in a file name")
    def test_a_newline_in_a_name_is_one_file_not_two(self):
        self.write("two\nlines.py", "X = 1\n")
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(meta["untracked_included"], ["two\\x0alines.py"])
        self.assertIn("+X = 1", ws.read_text(self.workspace.snapshot_path))

    def test_a_japanese_name_is_withheld_by_pattern(self):
        self.write("生成物/bundle.min.js", "var a=1;\n")
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual([entry["path"] for entry in meta["withheld"]], ["生成物/bundle.min.js"])
        self.assertEqual(meta["withheld"][0]["pattern"], "*.min.js")

    def test_an_oversize_untracked_file_is_withheld_with_a_reason(self):
        """Too large to read is still part of the change: named, never diffed."""
        self.write("大きい ファイル.py", "#" * (review_snapshot.MAX_UNTRACKED_BYTES + 1))
        self.write("small.py", "S = 1\n")
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(meta["untracked_included"], ["small.py"])
        self.assertEqual(
            meta["withheld"],
            [
                {
                    "path": "大きい ファイル.py",
                    "pattern": "",
                    "reason": "over 512,000 bytes, not read",
                    "added": None,
                    "deleted": None,
                }
            ],
        )
        self.assertIn("大きい ファイル.py", meta["changed_paths"])
        self.assertNotIn("大きい ファイル.py", meta["files"])
        self.assertNotIn("####", ws.read_text(self.workspace.snapshot_path))
        note = review_mod.render_withheld(meta["withheld"])
        self.assertIn("- 大きい ファイル.py (over 512,000 bytes, not read)", note)

    def test_a_file_at_the_limit_is_still_read(self):
        self.write("edge.py", "#" * (review_snapshot.MAX_UNTRACKED_BYTES - 1) + "\n")
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(meta["untracked_included"], ["edge.py"])
        self.assertEqual(meta["withheld"], [])

    def test_the_snapshot_command_names_the_reason(self):
        self.write("big.bin", "#" * (review_snapshot.MAX_UNTRACKED_BYTES + 1))
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertTrue(meta["empty"])  # nothing else changed, so nothing to review
        note = review_mod.render_withheld(meta["withheld"])
        self.assertIn("big.bin (over 512,000 bytes, not read)", note)
        self.assertNotIn("review.exclude", note)
        self.assertIn("big.bin (over 512,000 bytes, not read)", review_mod.nothing_shown_note(meta))

    def test_an_oversize_file_a_pattern_matches_is_withheld_for_its_size(self):
        """The same order as an incremental round: size first, then patterns."""
        self.write("yarn.lock", "#" * (review_snapshot.MAX_UNTRACKED_BYTES + 1))
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(
            [(entry["path"], entry["pattern"], entry.get("reason")) for entry in meta["withheld"]],
            [("yarn.lock", "", "over 512,000 bytes, not read")],
        )

    def test_a_nested_repository_is_not_part_of_the_change(self):
        """``git add -A`` makes a gitlink of it: never content, so not withheld and not a path
        that could make a round high-risk."""
        self.nested_repo()
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertTrue(meta["empty"])
        self.assertEqual(meta["withheld"], [])
        for key in ("files", "changed_paths"):
            self.assertEqual(meta[key], [], key)

    def test_only_a_gitlink_the_user_does_not_track_is_left_out_of_a_tree_diff(self):
        """What ``git add -A`` wrote into both trees of a re-review (#414): left
        out while nothing tracks it, kept once the index holds it as a submodule."""
        nested = os.path.join(self.project, "wt")
        os.makedirs(nested)
        subprocess.run(["git", "init", "-q"], cwd=nested, check=True, capture_output=True)

        def commit(text):
            with open(os.path.join(nested, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write(text)
            identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
            for args in (["add", "-A"], [*identity, "commit", "-qm", text]):
                subprocess.run(["git", *args], cwd=nested, check=True, capture_output=True)

        commit("one")
        before = ws.write_tree(self.project)
        commit("two")
        after = ws.write_tree(self.project)
        self.assertTrue(before and after and before != after)
        self.assertEqual(self.left_out([before, after], ""), {"wt"})
        self.git("add", "wt")
        self.assertEqual(self.left_out([before, after], ""), set())

    def left_out(self, revisions, seen):
        """The gitlinks between ``revisions`` that a change since the commit ``seen`` leaves out."""
        links = review_snapshot._gitlinks(self.project, revisions)
        return links - {entry["path"] for entry in self.change(revisions, seen).tracked}

    def nested_repo(self, text="one"):
        """An unignored nested repository ``wt`` whose one commit holds ``a.py``."""
        nested = os.path.join(self.project, "wt")
        os.makedirs(nested)
        subprocess.run(["git", "init", "-q"], cwd=nested, check=True, capture_output=True)
        self.nested_commit(nested, text)
        return nested

    def nested_commit(self, nested, text):
        with open(os.path.join(nested, "a.py"), "w", encoding="utf-8") as handle:
            handle.write("TEXT = %r\n" % text)
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        for args in (["add", "-A"], [*identity, "commit", "-qm", text]):
            subprocess.run(["git", *args], cwd=nested, check=True, capture_output=True)

    def deleted_submodule(self, commit_removal):
        """``wt`` committed as a submodule in round 1, then removed: both trees and round 1's head."""
        nested = self.nested_repo()
        self.git("add", "wt")
        self.git("commit", "-qm", "submodule")
        before = ws.write_tree(self.project)
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("rm", "-q", "--cached", "wt")
        if commit_removal:
            self.git("commit", "-qm", "drop the submodule")
        remove_tree(nested)
        after = ws.write_tree(self.project)
        self.assertTrue(before and after and before != after)
        return [before, after], head

    def test_a_submodule_deleted_since_the_previous_round_stays_in_the_change(self):
        """In neither ``HEAD`` nor the index any more, but in the head round 1 saw (#454)."""
        revisions, head = self.deleted_submodule(commit_removal=True)
        self.assertEqual(self.left_out(revisions, head), set())
        # Only the previous head keeps it: a round 1 with no commit would drop it.
        self.assertEqual(self.left_out(revisions, ""), {"wt"})

    def test_a_submodule_whose_removal_is_only_staged_stays_in_the_change(self):
        revisions, head = self.deleted_submodule(commit_removal=False)
        self.assertEqual(self.left_out(revisions, head), set())

    def test_a_previous_head_that_cannot_be_read_leaves_nothing_out(self):
        """A pruned commit, a value that is no id, or none recorded: noise, never a lost change."""
        revisions, _ = self.deleted_submodule(commit_removal=True)
        for previous_head in ("0" * 40, "HEAD", None):
            self.assertEqual(
                self.left_out(revisions, previous_head),
                set(),
                previous_head,
            )

    def test_a_previous_head_does_not_keep_a_nested_repository_it_never_tracked(self):
        """A real head is consulted, yet a repository in none of the three is still left out."""
        self.git("commit", "-q", "--allow-empty", "-m", "round 1")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        nested = self.nested_repo()
        before = ws.write_tree(self.project)
        self.nested_commit(nested, "two")
        after = ws.write_tree(self.project)
        self.assertEqual(self.left_out([before, after], head), {"wt"})

    def test_a_gitlink_only_in_head_is_kept(self):
        """Removed from the index but not committed: ``HEAD`` alone still tracks it."""
        nested = self.nested_repo()
        self.git("add", "wt")
        self.git("commit", "-qm", "submodule")
        self.git("rm", "-q", "--cached", "wt")
        before = ws.write_tree(self.project)
        self.nested_commit(nested, "two")
        after = ws.write_tree(self.project)
        self.assertEqual(self.left_out([before, after], ""), set())

    def test_a_nested_repository_added_or_deleted_between_rounds_is_left_out(self):
        """One side of the diff has no gitlink at all."""
        before = ws.write_tree(self.project)
        nested = self.nested_repo()
        after = ws.write_tree(self.project)
        self.assertEqual(self.left_out([before, after], ""), {"wt"})
        remove_tree(nested)
        gone = ws.write_tree(self.project)
        self.assertEqual(self.left_out([after, gone], ""), {"wt"})

    def change(self, revisions, seen: Optional[str] = ""):
        """``_change`` between two trees; by default no commit came before them."""
        between = review_snapshot._Range(revisions[0], revisions[1], seen, "tree diff")
        return review_snapshot._change(self.workspace, self.project, between, [])

    def test_an_attribute_hides_no_text_between_two_trees(self):
        self.write("plain.py", "X = 1\n")
        before = ws.write_tree(self.project)
        self.write(".gitattributes", "hidden.py -diff\n")
        self.write("hidden.py", "HIDDEN = 1\n")
        self.write("plain.py", "X = 2\n")
        self.write("data.raw", "raw \0 one\n")
        after = ws.write_tree(self.project)
        for name, patched in (("left aside", None), ("read, as git before 2.41 does", {})):
            with self.subTest(attributes=name), contextlib.ExitStack() as stack:
                if patched is not None:
                    stack.enter_context(mock.patch.object(ws, "no_attributes", return_value=patched))
                result = self.change([before, after])
                for line in ("+HIDDEN = 1", "+X = 2"):
                    self.assertEqual(result.diff.count(line), 1, line)
                self.assertEqual(result.diff.count("Binary files"), 1)
                self.assertEqual(result.withheld, [])

    def test_an_attribute_hides_no_text_on_the_first_round(self):
        self.write(".gitattributes", "*.py -diff\n")
        self.write("app.py", "A = 2\n")
        self.write("new.py", "N = 1\n")
        for name, patched in (("left aside", None), ("read, as git before 2.41 does", {})):
            with self.subTest(attributes=name), contextlib.ExitStack() as stack:
                if patched is not None:
                    stack.enter_context(mock.patch.object(ws, "no_attributes", return_value=patched))
                review_mod.create_snapshot(self.workspace)
                diff = ws.read_text(self.workspace.snapshot_path)
                self.assertIn("+A = 2", diff)
                self.assertIn("+N = 1", diff)
                self.assertNotIn("Binary files", diff)

    def test_a_submodule_that_became_a_directory_does_not_show_what_is_withheld(self):
        """``wt`` alone must not bring ``wt/go.sum`` along, nor ``wt/a.py`` a second time."""
        nested = self.nested_repo()
        before = ws.write_tree(self.project)
        remove_tree(os.path.join(nested, ".git"))
        self.write("wt/go.sum", "secretly h1:x\n")
        after = ws.write_tree(self.project)
        between = review_snapshot._Range(before, after, "", "tree diff")
        found = review_snapshot._change(self.workspace, self.project, between, ["*.sum"])
        self.assertEqual([entry["path"] for entry in found.withheld], ["wt/go.sum"])
        self.assertIn("-Subproject commit", found.diff)
        self.assertEqual(found.diff.count("+TEXT = 'one'"), 1)
        self.assertNotIn("h1:x", found.diff)

    def test_a_file_that_became_a_directory_is_named_alone_whatever_its_name(self):
        for name in ("---", "\u65e5\u672c", "a b"):
            with self.subTest(name=name):
                self.write(name, "was = 1\n")
                before = ws.write_tree(self.project)
                os.remove(os.path.join(self.project, name))
                self.write(name + "/go.sum", "secretly h1:x\n")
                after = ws.write_tree(self.project)
                between = review_snapshot._Range(before, after, "", "tree diff")
                found = review_snapshot._change(self.workspace, self.project, between, ["*.sum"])
                self.assertIn("-was = 1", found.diff)
                self.assertNotIn("h1:x", found.diff)

    def test_the_git_calls_do_not_grow_with_the_new_files(self):
        def calls() -> int:
            seen = []
            real = subprocess.run

            def run(args, *rest, **keywords):
                seen.append(args[0])
                return real(args, *rest, **keywords)

            scope = review_mod.ScopeRequest(30_000, ())
            with mock.patch.object(subprocess, "run", run):
                review_mod.create_snapshot(self.workspace, surrounding="enclosing", scope=scope)
            return seen.count("git")

        self.write("new0.py", "def f0():\n    return 0\n")
        calls()  # what git is asked once per process
        one = calls()
        for index in range(1, 12):
            self.write("new%d.py" % index, "def f%d():\n    return 0\n" % index)
        self.assertEqual(calls(), one)

    def test_a_blob_that_cannot_be_read_is_not_shown_as_text(self):
        before = ws.write_tree(self.project)
        self.write(".gitattributes", "hidden.py -diff\n")
        self.write("hidden.py", "HIDDEN = 1\n")
        after = ws.write_tree(self.project)
        real = ws.git_bytes

        def unreadable(args, *rest, **keywords):
            if args[0] == "cat-file":
                return 127, b"", "timed out"
            return real(args, *rest, **keywords)

        for name, git_bytes, marked in (("read", real, True), ("unreadable", unreadable, None)):
            with (
                self.subTest(blob=name),
                mock.patch.object(ws, "no_attributes", return_value={}),
                mock.patch.object(ws, "git_bytes", git_bytes),
            ):
                entries = review_snapshot.range_entries(self.project, before, after, ())
                (entry,) = [e for e in entries if e["path"] == "hidden.py"]
                self.assertEqual(entry.get("text"), marked)

    def test_a_file_in_the_place_of_a_directory_is_shown_as_text(self):
        self.write("place/a.py", "X = 1\n")
        before = ws.write_tree(self.project)
        remove_tree(os.path.join(self.project, "place"))
        self.write(".gitattributes", "place -diff\n")
        self.write("place", "HIDDEN = 1\n")
        after = ws.write_tree(self.project)
        self.assertFalse(ws.holds_nul(self.project, before, "place"))
        with mock.patch.object(ws, "no_attributes", return_value={}):
            for old, new, line in ((before, after, "+HIDDEN = 1"), (after, before, "-HIDDEN = 1")):
                with self.subTest(line=line):
                    entries = review_snapshot.range_entries(self.project, old, new, ())
                    self.assertIn(line, review_snapshot.range_diff(self.project, old, new, entries))

    def test_a_previous_head_that_is_not_recorded_leaves_nothing_out(self):
        """No head, or one that is no string, reaches ``_change`` as None (#454)."""
        self.assertIsNone(review_snapshot._recorded_head({}))
        self.assertIsNone(review_snapshot._recorded_head({"head": 5}))
        self.assertEqual(review_snapshot._recorded_head({"head": ""}), "")
        revisions, head = self.deleted_submodule(commit_removal=True)
        for previous_head in (None, head):
            result = self.change(revisions, previous_head)
            self.assertIn("wt", [entry["path"] for entry in result.tracked], previous_head)
        dropped = self.change(revisions, "")
        self.assertNotIn("wt", [entry["path"] for entry in dropped.tracked])

    def test_changed_below_looks_at_the_rename_source_and_whole_directory_names(self):
        below = review_snapshot._changed_below
        self.assertFalse(below("wt", [{"path": "wt2/x"}]))
        self.assertTrue(below("wt", [{"path": "other", "previous": "wt/a.py"}]))
        self.assertTrue(below("wt", [{"path": "wt/a.py"}]))

    def test_files_below_a_nested_repository_that_became_a_directory_are_reviewed(self):
        """Excluding ``wt`` would hide ``wt/a.py`` too, so ``wt`` is kept (#454)."""
        nested = self.nested_repo()
        before = ws.write_tree(self.project)
        remove_tree(os.path.join(nested, ".git"))
        after = ws.write_tree(self.project)
        result = self.change([before, after])
        self.assertIn("wt/a.py", [entry["path"] for entry in result.tracked])
        self.assertIn("+TEXT = 'one'", result.diff)

    def test_a_nested_repository_replaced_by_a_file_is_reviewed(self):
        """``160000 -> 100644``: the file side is content (#454)."""
        nested = self.nested_repo()
        before = ws.write_tree(self.project)
        remove_tree(nested)
        self.write("wt", "REPLACED = 1\n")
        after = ws.write_tree(self.project)
        self.assertEqual(self.left_out([before, after], ""), set())
        result = self.change([before, after])
        self.assertEqual([entry["path"] for entry in result.tracked].count("wt"), 1)
        self.assertIn("+REPLACED = 1", result.diff)
        self.assertIn("-Subproject commit", result.diff)

    def test_a_file_replaced_by_a_nested_repository_is_reviewed(self):
        """``100644 -> 160000``: the file's removal is content (#454)."""
        self.write("wt", "REPLACED = 1\n")
        before = ws.write_tree(self.project)
        os.remove(os.path.join(self.project, "wt"))
        self.nested_repo()
        after = ws.write_tree(self.project)
        self.assertEqual(self.left_out([before, after], ""), set())
        result = self.change([before, after])
        self.assertEqual([entry["path"] for entry in result.tracked].count("wt"), 1)
        self.assertIn("-REPLACED = 1", result.diff)
        self.assertIn("+Subproject commit", result.diff)

    @unittest.skipIf(os.name == "nt", "Windows does not allow these bytes in a file name")
    def test_a_carriage_return_or_a_byte_that_is_not_utf8_survives(self):
        names = [b"cr\rname.py", b"latin\xe9.py"]
        made = []
        for raw in names:
            try:
                with open(os.path.join(os.fsencode(self.project), raw), "wb") as handle:
                    handle.write(b"Z = 1\n")
            except OSError:
                continue  # a file system that insists on UTF-8 names
            made.append(raw)
        if not made:
            self.skipTest("this file system refuses these names")
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(meta["withheld"], [])
        self.assertEqual(len(meta["untracked_included"]), len(made))
        if b"cr\rname.py" in made:
            self.assertIn("cr\\x0dname.py", meta["untracked_included"])
        if b"latin\xe9.py" in made:
            self.assertIn("latin\ufffd.py", meta["untracked_included"])

    def symlink(self, target, name):
        try:
            os.symlink(target, os.path.join(self.project, name))
        except (OSError, NotImplementedError):
            self.skipTest("this machine cannot make a symbolic link")

    def test_a_symbolic_link_is_shown_as_where_it_points(self):
        """Broken, or to a directory: git keeps the target's name, and that is what is under review."""
        os.makedirs(os.path.join(self.project, "real"))
        for target, name in (("missing.py", "dangling.py"), ("real", "linked")):
            self.symlink(target, name)
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(meta["withheld"], [])
        diff = ws.read_text(self.workspace.snapshot_path)
        for line in ("+missing.py", "+real"):
            self.assertIn(line, diff)

    def test_an_empty_untracked_file_is_part_of_the_diff(self):
        """git still prints a header for it, so it is diffed, not withheld."""
        self.write("empty.py", "")
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(meta["untracked_included"], ["empty.py"])
        self.assertEqual(meta["withheld"], [])
        self.assertIn("empty.py", ws.read_text(self.workspace.snapshot_path))

    def test_a_control_character_in_a_name_is_escaped_wherever_it_is_shown(self):
        """A name may carry an escape sequence or a line break; neither reaches the
        operator's terminal or a reviewer's prompt as it is."""
        name = "evil\x1b]0;owned\x07\nfake.lock"
        listed = [review_snapshot._withheld_entry(name, "*.lock", 1)]
        with mock.patch.object(review_snapshot, "_numstat", return_value=(listed, 0, "")):
            meta = review_mod.create_snapshot(self.workspace, incremental=False)
        shown = "evil\\x1b]0;owned\\x07\\x0afake.lock"
        self.assertEqual([entry["path"] for entry in meta["withheld"]], [shown])
        self.assertIn(shown, meta["changed_paths"])
        note = review_mod.render_withheld(meta["withheld"])
        self.assertIn("%s (+1 -0)" % shown, note)
        for text in (note, json.dumps(meta)):
            self.assertNotIn("\x1b", text)
            self.assertNotIn("\x07", text)
        self.assertEqual(len(note.splitlines()), 3)

    @unittest.skipIf(os.name == "nt", "Windows does not allow these characters in a file name")
    def test_a_control_character_in_a_name_on_disk_is_escaped_but_the_file_is_read(self):
        name = "esc\x1b[31mred.py"
        try:
            self.write(name, "R = 1\n")
        except OSError:
            self.skipTest("this file system refuses this name")
        meta = review_mod.create_snapshot(self.workspace, incremental=False)
        self.assertEqual(meta["untracked_included"], ["esc\\x1b[31mred.py"])
        self.assertIn("+R = 1", ws.read_text(self.workspace.snapshot_path))


class TestControlCharactersInEveryName(IsolatedCase):
    """Every name a snapshot records or prints: a rename's old name too, C1
    controls and DEL as well as C0, and an incremental round's prompt."""

    CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

    def setUp(self):
        super().setUp()
        self.workspace = ws.Workspace(self.tmp).ensure()

    def meta(self):
        tracked = [
            {"path": "new\x85.py", "previous": "old\x1b[31m.py", "added": 1, "deleted": 1},
            {"path": "bundle\x7f.min.js", "previous": "old\x1b.min.js", "added": 3, "deleted": 0},
        ]
        withheld = [dict(tracked[1], pattern="*.min.js")]
        return review_snapshot._snapshot_meta(
            "",
            "tree",
            None,
            "h" * 40,
            "h" * 40,
            "t" * 40,
            "p" * 40,
            ".ai/full.diff",
            tracked,
            withheld,
            ["u\x9f.py"],
            ["*.min.js"],
        )

    def test_a_renamed_files_old_name_is_escaped(self):
        meta = self.meta()
        self.assertEqual(
            [(entry["path"], entry["previous"]) for entry in meta["withheld"]],
            [("bundle\\x7f.min.js", "old\\x1b.min.js")],
        )
        self.assertIn("old\\x1b[31m.py", meta["changed_paths"])
        self.assertIn("new\\x85.py", meta["files"])
        self.assertIsNone(self.CONTROLS.search(json.dumps(meta, ensure_ascii=False)))

    def test_an_incremental_rounds_prompt_holds_no_control_character(self):
        meta = self.meta()
        self.assertTrue(meta["incremental_from"])
        for text in (
            review_mod.render_withheld(meta["withheld"]),
            review_mod.render_round_context(self.workspace, meta),
        ):
            self.assertTrue(text)
            self.assertIsNone(self.CONTROLS.search(text), repr(text))


@unittest.skipUnless(has_git(), "git is required for review snapshots")
class TestGitListingsKeepNamesExact(IsolatedCase):
    """Path-bearing ``-z`` listings are read as bytes: text mode turns a carriage
    return in a name into a newline, and the name then matches no file."""

    NAME = "cr\rname.bin"

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "A = 1\n")
        self.commit_all("init")
        # Built as objects, not files: Windows allows no carriage return in a
        # file name, and git's listings are what is under test.
        small = self.blob(b"small\n")
        large = self.blob(b"#" * 4000)
        other = self.blob(b"other\n" * 50)
        self.old = self.tree([("other.txt", other), (self.NAME, small)])
        self.new = self.tree([("other.txt", other), (self.NAME, large)])

    def blob(self, data):
        done = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.project,
            input=data,
            capture_output=True,
            check=True,
        )
        return done.stdout.decode().strip()

    def tree(self, entries):
        listing = b"".join(b"100644 blob %s\t%s\0" % (sha.encode(), name.encode()) for name, sha in entries)
        done = subprocess.run(
            ["git", "mktree", "-z"], cwd=self.project, input=listing, capture_output=True, check=True
        )
        return done.stdout.decode().strip()

    def test_numstat_names_the_file_exactly(self):
        entries, code, _ = review_snapshot._numstat(self.project, [self.old, self.new], [])
        self.assertEqual(code, 0)
        self.assertEqual([entry["path"] for entry in entries], [self.NAME])

    def test_the_withheld_body_stays_out_of_the_diff(self):
        entries, _, _ = review_snapshot._numstat(self.project, [self.old, self.new], [])
        self.assertIn("####", review_snapshot.range_diff(self.project, self.old, self.new, entries))
        entries[0]["pattern"] = "*.bin"
        self.assertEqual(review_snapshot.range_diff(self.project, self.old, self.new, entries), "")

    def test_blob_sizes_reads_the_name_exactly(self):
        sizes = review_snapshot._blob_sizes(self.project, self.new, [self.NAME])
        self.assertEqual(sizes, {self.NAME: 4000})

    def test_blob_sizes_measures_only_the_paths_asked_for(self):
        self.assertEqual(
            review_snapshot._blob_sizes(self.project, self.old, ["other.txt"]), {"other.txt": 300}
        )
        self.assertEqual(review_snapshot._blob_sizes(self.project, self.old, []), {})

    def test_blob_sizes_measures_more_paths_than_a_command_line_holds(self):
        """Hundreds of new files: past Windows' 32K command line all at once."""
        missing = ["generated/%04d/%s.txt" % (index, "x" * 40) for index in range(1000)]
        sizes = review_snapshot._blob_sizes(self.project, self.new, [*missing, self.NAME, "other.txt"])
        self.assertEqual(sizes, {self.NAME: 4000, "other.txt": 300})

    def test_blob_sizes_goes_a_batch_at_a_time(self):
        calls = []
        original = ws.git_bytes

        def counted(args, cwd, **kwargs):
            calls.append(args)
            return original(args, cwd, **kwargs)

        with (
            mock.patch.object(review_snapshot, "_LS_TREE_BUDGET", 1),
            mock.patch.object(ws, "git_bytes", counted),
        ):
            sizes = review_snapshot._blob_sizes(self.project, self.new, [self.NAME, "other.txt"])
        self.assertEqual(sizes, {self.NAME: 4000, "other.txt": 300})
        self.assertEqual(len(calls), 2)

    def test_blob_sizes_lists_the_whole_tree_when_the_paths_cannot_be(self):
        original = ws.git_bytes

        def refuse_pathspecs(args, cwd, **kwargs):
            if args[-1] != "--":
                return 128, b"", "fatal: too long"
            return original(args, cwd, **kwargs)

        with mock.patch.object(ws, "git_bytes", refuse_pathspecs):
            sizes = review_snapshot._blob_sizes(self.project, self.new, [self.NAME])
        self.assertEqual(sizes, {self.NAME: 4000})

    def test_blob_sizes_lists_the_whole_tree_when_a_later_batch_fails(self):
        """The first batch's sizes are not mixed with a partial second: the
        whole tree is listed once, and every path asked for is measured."""
        calls = []
        original = ws.git_bytes

        def second_batch_fails(args, cwd, **kwargs):
            calls.append(list(args))
            if args[-1] != "--" and len(calls) == 2:
                return 128, b"", "fatal: too long"
            return original(args, cwd, **kwargs)

        with (
            mock.patch.object(review_snapshot, "_LS_TREE_BUDGET", 1),
            mock.patch.object(ws, "git_bytes", second_batch_fails),
        ):
            sizes = review_snapshot._blob_sizes(self.project, self.new, [self.NAME, "other.txt"])
        self.assertEqual(sizes, {self.NAME: 4000, "other.txt": 300})
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[-1][-1], "--")

    def test_blob_sizes_that_cannot_be_listed_at_all_is_an_error(self):
        """Not "no sizes", which would let an oversized file through whole."""
        with mock.patch.object(ws, "git_bytes", lambda args, cwd, **kwargs: (128, b"", "fatal")):
            with self.assertRaises(review_snapshot.ReviewError):
                review_snapshot._blob_sizes(self.project, self.new, [self.NAME])

    def test_a_listing_reads_the_name_exactly(self):
        listed = review_snapshot._listed_paths(self.project, ["ls-tree", "-r", "-z", "--name-only", self.new])
        self.assertEqual(listed, {"other.txt", self.NAME})


# --------------------------------------------------------------------------- config


class TestExcludeConfiguration(IsolatedCase):
    def test_the_default_configuration_ships_the_patterns(self):
        data = config_mod.default_config()
        self.assertIn("package-lock.json", data["review"]["exclude"])
        self.assertEqual(config_mod.validate(data), [])

    def test_a_project_can_replace_the_list_wholesale(self):
        """Lists replace rather than merge, so a project can opt out with []."""
        merged = config_mod.deep_merge(config_mod.default_config(), {"review": {"exclude": []}})
        self.assertEqual(merged["review"]["exclude"], [])
        self.assertEqual(config_mod.validate(merged), [])

    def test_a_malformed_pattern_list_is_a_configuration_error(self):
        data = config_mod.default_config()
        data["review"]["exclude"] = "*.lock"
        self.assertTrue(any("review.exclude" in problem for problem in config_mod.validate(data)))

    def test_a_blank_pattern_is_refused_rather_than_matching_everything(self):
        data = config_mod.default_config()
        data["review"]["exclude"] = ["  "]
        self.assertTrue(any("review.exclude[0]" in problem for problem in config_mod.validate(data)))


@unittest.skipUnless(has_git(), "git is required")
class TestNothingHidesItself(IsolatedCase):
    """What the change itself could say to stay out of the listing."""

    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.workspace = self.cli_workspace()
        self.write("a.py", "A = 1\n")

    def git_in(self, where, *args):
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        subprocess.run(["git", *identity, *args], cwd=where, check=True, capture_output=True)

    def ignored_submodule(self):
        """``lib``, a committed submodule ``.gitmodules`` says to ignore, moved to another commit."""
        lib = os.path.join(self.project, "lib")
        os.makedirs(lib)
        self.git_in(lib, "init", "-q")
        self.git_in(lib, "commit", "-q", "--allow-empty", "-m", "one")
        self.write(".gitmodules", '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n')
        self.git("add", "-f", "-A")
        self.git("commit", "-qm", "submodule")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.git_in(lib, "commit", "-q", "--allow-empty", "-m", "two")
        return base

    def test_a_submodule_it_says_to_ignore_is_listed(self):
        base = self.ignored_submodule()
        meta = review_mod.create_snapshot(self.workspace, start=base, tested=True)
        self.assertEqual(meta["files"], ["lib"])
        self.assertIn("+Subproject commit", ws.read_text(self.workspace.snapshot_path))
        self.assertFalse(
            review_tests.same_tree(
                self.workspace, review_snapshot.tree_of(self.project, base), meta["tested_tree"]
            )
        )
        self.git("add", "-f", "lib")
        self.git("commit", "-qm", "bump")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(
            [e["path"] for e in review_snapshot.range_entries(self.project, base, head, [])], ["lib"]
        )
        self.assertEqual(release.changed_paths(self.project, head), ["lib"])

    def test_a_name_that_is_not_utf_8_is_shown_or_withheld_with_a_reason(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        blob = self.git("hash-object", "-w", "a.py").stdout.strip()
        subprocess.run(
            ["git", "update-index", "-z", "--index-info"],
            cwd=self.project,
            input=b"100644 " + blob.encode() + b"\tcaf\xe9.py\0",
            check=True,
        )
        self.git("commit", "-qm", "a name in latin-1")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertEqual(len(release.changed_paths(self.project, head) or []), 1)
        meta = review_snapshot.create_range_snapshot(self.workspace, self.project, base, head)
        if ws.misnamed(b"caf\xe9.py"):
            (entry,) = meta["withheld"]
            self.assertEqual(entry["reason"], "its name is not UTF-8, not read")
        else:
            self.assertIn("+A = 1", ws.read_text(self.workspace.snapshot_path))

    def test_a_steering_file_that_cannot_be_named_refuses_the_worktree(self):
        listing = b"100644 blob %s\tcaf\xe9/CLAUDE.md\0" % (b"a" * 40)
        with (
            mock.patch.object(ws, "git_bytes", return_value=(0, listing, "")),
            mock.patch.object(ws, "misnamed", return_value=True),
            self.assertRaisesRegex(worktrees.WorktreeError, "its name is not UTF-8"),
        ):
            worktrees._scrub(self.project, self.project, "a" * 40)


if __name__ == "__main__":
    unittest.main()
