"""Reviewer ``instructions`` in the review prompts, and the round that changes them (#350).

A seat's instructions block follows its role guidance, on the code path and
the design path; with none set the prompt is the one it always was. A change
to a watched path -- the project file, or a ``file:`` the instructions read --
is recorded on the snapshot and makes the round high-risk.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from helpers import IsolatedCase, has_git

from orchestra import config as config_mod
from orchestra import instructions, review_fanout, review_snapshot
from orchestra import optimization as opt
from orchestra import review as review_mod
from orchestra import workspace as ws
from orchestra.review_common import DESIGN_ROLE_GUIDANCE, ROLE_GUIDANCE

BLOCK = "## Project instructions\n\nCheck the migrations."


def reviewer(reviewer_id, role="general"):
    return {"id": reviewer_id, "provider": "mock", "role": role}


class PromptTest(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()

    def test_code_prompt_appends_after_guidance(self):
        plain = review_mod.build_review_prompt(reviewer("r1"), self.workspace, "diff body").text
        text = review_mod.build_review_prompt(
            reviewer("r1"), self.workspace, "diff body", instructions=BLOCK
        ).text
        guidance = ROLE_GUIDANCE["general"]
        self.assertNotIn(BLOCK, plain)
        self.assertIn(guidance + "\n\n" + BLOCK, text)
        self.assertEqual(text.replace("\n\n" + BLOCK, "", 1), plain)

    def test_code_prompt_unchanged_without_instructions(self):
        plain = review_mod.build_review_prompt(reviewer("r1"), self.workspace, "diff body").text
        empty = review_mod.build_review_prompt(reviewer("r1"), self.workspace, "diff body", instructions="")
        self.assertEqual(empty.text, plain)

    def test_design_prompt_appends_after_guidance(self):
        built = review_mod.build_design_review_prompt(reviewer("r1"), self.workspace, "# Plan\n", "Do it.")
        plain = built.text
        text = review_mod.build_design_review_prompt(
            reviewer("r1"), self.workspace, "# Plan\n", "Do it.", instructions=BLOCK
        ).text
        guidance = DESIGN_ROLE_GUIDANCE["general"]
        self.assertIn(guidance + "\n\n" + BLOCK, text)
        self.assertEqual(text.replace("\n\n" + BLOCK, "", 1), plain)


@unittest.skipUnless(has_git(), "git is required")
class FanoutTest(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "x = 1\n")
        self.commit_all("init")
        self.write("app.py", "x = 2\n")
        self.workspace = self.cli_workspace()
        review_mod.create_snapshot(self.workspace)

    def _prompts(self, options):
        built = {}
        original = review_fanout.build_review_prompt

        def capture(seat, *args, **kwargs):
            result = original(seat, *args, **kwargs)
            built[seat["id"]] = result.text
            return result

        with mock.patch.object(review_fanout, "build_review_prompt", capture):
            review_mod.run_reviews([reviewer("r1"), reviewer("r2")], self.workspace, options)
        return built

    def test_instructions_for_each_seat(self):
        texts = {"r1": "## Project instructions\n\nfor r1", "r2": ""}
        built = self._prompts(
            review_mod.FanoutOptions(parallel=False, instructions_for=lambda seat: texts[seat["id"]])
        )
        self.assertIn(texts["r1"], built["r1"])
        self.assertNotIn("## Project instructions", built["r2"])

    def test_no_instructions_for_is_the_old_prompt(self):
        built = self._prompts(review_mod.FanoutOptions(parallel=False))
        expected = review_mod.build_review_prompt(
            reviewer("r1"), self.workspace, ws.read_text(self.workspace.snapshot_path)
        ).text
        self.assertEqual(built["r1"], expected)


@unittest.skipUnless(has_git(), "git is required")
class SnapshotTest(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.write("app.py", "x = 1\n")
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.write("docs/a[b].md", "one\n")
        self.write("docs/ab.md", "one\n")
        self.commit_all("init")
        self.workspace = self.cli_workspace()

    def test_without_watched_nothing_is_recorded(self):
        self.write(".dev-orchestra.yaml", "version: 1\nreview: {}\n")
        meta = review_mod.create_snapshot(self.workspace)
        self.assertNotIn("instruction_changes", meta)

    def test_unchanged_watched_is_empty(self):
        self.write("app.py", "x = 2\n")
        meta = review_mod.create_snapshot(self.workspace, watched=[".dev-orchestra.yaml"])
        self.assertEqual(meta["instruction_changes"], [])

    def test_changed_project_file(self):
        self.write(".dev-orchestra.yaml", "version: 1\nreview: {}\n")
        meta = review_mod.create_snapshot(self.workspace, watched=[".dev-orchestra.yaml"])
        self.assertEqual(meta["instruction_changes"], [".dev-orchestra.yaml"])

    def test_committed_change_against_base(self):
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.write(".dev-orchestra.yaml", "version: 1\nreview: {}\n")
        self.commit_all("edit")
        meta = review_mod.create_snapshot(self.workspace, base, watched=[".dev-orchestra.yaml"])
        self.assertEqual(meta["instruction_changes"], [".dev-orchestra.yaml"])

    def test_untracked_file(self):
        self.write("docs/review.md", "new\n")
        meta = review_mod.create_snapshot(self.workspace, watched=[".dev-orchestra.yaml", "docs/review.md"])
        self.assertEqual(meta["instruction_changes"], ["docs/review.md"])

    def test_pathspec_is_literal(self):
        self.write("docs/ab.md", "two\n")
        meta = review_mod.create_snapshot(self.workspace, watched=["docs/a[b].md"])
        self.assertEqual(meta["instruction_changes"], [])
        self.write("docs/a[b].md", "two\n")
        meta = review_mod.create_snapshot(self.workspace, watched=["docs/a[b].md"])
        self.assertEqual(meta["instruction_changes"], ["docs/a[b].md"])

    def test_git_error_gives_none(self):
        changes = review_snapshot._instruction_changes(self.project, "0" * 40, [".dev-orchestra.yaml"])
        self.assertEqual(changes, [])
        self.assertEqual(review_snapshot._instruction_changes(self.project, "", [".dev-orchestra.yaml"]), [])

    def test_untracked_listing_error_gives_none(self):
        """The diff succeeds and the listing of untracked files fails: none, not half."""
        self.write(".dev-orchestra.yaml", "version: 1\nreview: {}\n")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        real = ws.git_bytes

        def second_fails(args, *rest, **kwargs):
            if "ls-files" in args:
                return 1, b"", "fatal"
            return real(args, *rest, **kwargs)

        with mock.patch.object(ws, "git_bytes", side_effect=second_fails):
            changes = review_snapshot._instruction_changes(self.project, base, [".dev-orchestra.yaml"])
        self.assertEqual(changes, [])

    def test_deleted_watched_file(self):
        """Removing an instructions file changes what the reviewers are told."""
        self.write("app.py", "x = 2\n")
        os.remove(os.path.join(self.project, "docs", "ab.md"))
        meta = review_mod.create_snapshot(self.workspace, watched=[".dev-orchestra.yaml", "docs/ab.md"])
        self.assertEqual(meta["instruction_changes"], ["docs/ab.md"])

    def test_an_incremental_round_still_records_the_change(self):
        """Against the base, not the narrowed diff: the fix round stays high-risk."""
        watched = [".dev-orchestra.yaml"]
        self.write(".dev-orchestra.yaml", "version: 1\nreview: {}\n")
        self.write("app.py", "x = 2\n")
        first = review_mod.create_snapshot(self.workspace, watched=watched)
        # The first round reviewed, with a finding the fix answers: the next round narrows.
        ws.write_json(
            self.workspace.consolidated_json_path,
            {"snapshot": {"sha256": first["sha256"]}, "findings": [{"triage": "accepted"}]},
        )
        self.write("app.py", "x = 3\n")
        second = review_mod.create_snapshot(self.workspace, watched=watched)
        self.assertTrue(second["incremental_from"])
        self.assertEqual(second["instruction_changes"], [".dev-orchestra.yaml"])


@unittest.skipUnless(has_git(), "git is required")
class RiskTest(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.fake_clis()
        self.init_git_repo()
        self.write("app.py", "x = 1\n")
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.commit_all("init")
        self.workspace = self.cli_workspace()

    def loaded(self):
        return config_mod.load(self.project, validate_result=False)

    def test_watched_paths_are_high_risk_patterns(self):
        loaded = self.loaded()
        patterns = opt.risk_patterns(loaded.optimization_settings(), instructions.watched_paths(loaded))
        self.assertIn(".dev-orchestra.yaml", patterns)

    def test_deleting_the_project_file_in_force_is_recorded(self):
        """With it gone the next name is in force, and the deleted one is still watched."""
        self.write(".dev-orchestra.yml", "version: 1\n")
        self.commit_all("second name")
        os.remove(os.path.join(self.project, ".dev-orchestra.yaml"))
        loaded = self.loaded()
        self.assertTrue(str(loaded.project_path).endswith(".dev-orchestra.yml"))
        meta = review_mod.create_snapshot(self.workspace, watched=instructions.watched_paths(loaded))
        self.assertEqual(meta["instruction_changes"], [".dev-orchestra.yaml"])

    def test_backslash_file_path_in_a_subdirectory(self):
        self.write("docs/ai/r.md", "one\n")
        project = "version: 1\ninstructions:\n  reviewers:\n    file: 'docs\\ai\\r.md'\n"
        self.write(".dev-orchestra.yaml", project)
        self.commit_all("instructions")
        loaded = self.loaded()
        self.assertIn("docs/ai/r.md", instructions.watched_paths(loaded))
        self.write("docs/ai/r.md", "two\n")
        meta = review_mod.create_snapshot(self.workspace, watched=instructions.watched_paths(loaded))
        self.assertEqual(meta["instruction_changes"], ["docs/ai/r.md"])

    def test_snapshot_records_what_round_plan_reads(self):
        loaded = self.loaded()
        self.write(".dev-orchestra.yaml", "version: 1\nreview: {}\n")
        meta = review_mod.create_snapshot(self.workspace, watched=instructions.watched_paths(loaded))
        self.assertEqual(meta["instruction_changes"], [".dev-orchestra.yaml"])
        watched = instructions.watched_paths(loaded)
        patterns = opt.risk_patterns(loaded.optimization_settings(), watched)
        hits = opt.high_risk_matches(meta["instruction_changes"], patterns)
        self.assertIn(".dev-orchestra.yaml", [path for path, _ in hits])


if __name__ == "__main__":
    unittest.main()
