"""Reviewer ``instructions`` in the review prompts, and the paths they are read from.

A seat's instructions block follows its role guidance, on the code path and
the design path; with none set the prompt is the one it always was.
"""

from __future__ import annotations

import unittest
from unittest import mock

from helpers import IsolatedCase, has_git

from orchestra import config as config_mod
from orchestra import instructions, review_fanout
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


class WatchedPathsTest(IsolatedCase):
    """What ``protected`` guards: the project files, and every ``file:`` the instructions read."""

    def watched(self):
        return instructions.watched_paths(config_mod.load(self.project, validate_result=False))

    def test_the_project_file_not_in_force_is_watched_too(self):
        """With the one in force deleted the next name is, so each is watched."""
        self.write(".dev-orchestra.yml", "version: 2\n")
        self.assertIn(".dev-orchestra.yaml", self.watched())
        self.assertIn(".dev-orchestra.yml", self.watched())

    def test_backslash_file_path_in_a_subdirectory(self):
        self.write("docs/ai/r.md", "one\n")
        self.write(
            ".dev-orchestra.yaml",
            "version: 2\ninstructions:\n  reviewers:\n    file: 'docs\\ai\\r.md'\n",
        )
        self.assertIn("docs/ai/r.md", self.watched())


if __name__ == "__main__":
    unittest.main()
