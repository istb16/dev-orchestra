"""The preamble every launched role's prompt opens with (T2 1.2; P3, T2-N16).

The block is rendered from the role's row of ``roles.ROLES`` and nothing
else, so a run is never told it may do more than its role allows; outside
it, no template tells a role to commit, push, merge or write a file.
"""

from __future__ import annotations

import re
import unittest

from orchestra import prompts, review_common, roles


class TestTheRenderedPreamble(unittest.TestCase):
    """P3: each role's preamble equals its rendered capabilities."""

    def test_every_launched_role_is_rendered_from_its_row(self):
        for name in roles.LAUNCHED:
            with self.subTest(role=name):
                row = roles.role(name)
                expected = prompts.render(row.capabilities, prompts.OUTPUT_NOUNS.get(name, "answer"))
                self.assertEqual(prompts.preamble(name), expected)
                self.assertTrue(expected)

    def test_the_conductor_and_unknown_roles_have_none(self):
        for name in (roles.CONDUCTOR, "nobody"):
            with self.subTest(role=name), self.assertRaises(roles.RoleError):
                prompts.preamble(name)

    def test_the_architect(self):
        self.assertEqual(
            prompts.preamble("architect").splitlines(),
            ["Do not create, edit or delete any file.", "Print the whole plan to stdout; the CLI saves it."],
        )

    def test_the_writers(self):
        self.assertEqual(
            prompts.preamble("implementer").splitlines(),
            [
                "You may edit files in the working tree.",
                "You may run the project's tests, the linters and the build.",
                "Do not commit, push or merge.",
            ],
        )
        self.assertEqual(
            prompts.preamble("fixer").splitlines(),
            [
                "You may edit files in the working tree.",
                "You may run the tests related to your change and the linters.",
                "Do not commit, push or merge.",
            ],
        )

    def test_reviewers_and_judges(self):
        self.assertEqual(
            prompts.preamble("code_reviewer").splitlines(),
            [
                "Do not create, edit or delete any file.",
                "Print the whole review to stdout; the CLI saves it.",
            ],
        )
        self.assertEqual(
            prompts.preamble("judge_cast").splitlines(),
            [
                "Do not create, edit or delete any file.",
                "Print only the JSON verdict to stdout; the CLI reads it.",
            ],
        )

    def test_with_preamble_puts_a_blank_line_before_the_body(self):
        self.assertEqual(
            prompts.with_preamble("architect", "BODY"), prompts.preamble("architect") + "\n\nBODY"
        )


class TestTheRendererTable(unittest.TestCase):
    """T2-N16: the sentences are pinned, and nothing grants more than the row."""

    def test_the_pinned_sentences(self):
        self.assertEqual(prompts.NO_FILES, "Do not create, edit or delete any file.")
        self.assertEqual(prompts.MAY_EDIT, "You may edit files in the working tree.")
        self.assertEqual(prompts.NO_COMMIT, "Do not commit, push or merge.")
        for name in roles.LAUNCHED:
            lines = prompts.preamble(name).splitlines()
            with self.subTest(role=name):
                if roles.role(name).writes:
                    self.assertIn(prompts.MAY_EDIT, lines)
                    self.assertEqual(lines[-1], prompts.NO_COMMIT)
                    self.assertNotIn(prompts.NO_FILES, lines)
                else:
                    self.assertEqual(lines[0], prompts.NO_FILES)
                    self.assertNotIn(prompts.MAY_EDIT, lines)

    def test_a_row_that_allows_the_network_a_push_or_a_merge_is_refused(self):
        base = roles.role("implementer").capabilities
        for field in ("network", "push", "merge"):
            loosened = roles.Capabilities(**{**base.__dict__, field: True})
            with self.subTest(field=field), self.assertRaises(ValueError):
                prompts.render(loosened)

    def test_an_unknown_run_or_output_is_refused(self):
        base = roles.role("implementer").capabilities
        for change in ({"runs": frozenset({"deploy"})}, {"output": "email"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                prompts.render(roles.Capabilities(**{**base.__dict__, **change}))


#: A word a template outside the preamble may not use.
_FORBIDDEN = re.compile(r"\b(commit|push|merge|save to|write to)\b", re.IGNORECASE)


class TestTheTemplatesOutsideThePreamble(unittest.TestCase):
    """T2-N16: only the preamble speaks of committing, pushing, merging or writing a file."""

    def templates(self):
        found = {
            "REVIEW_PROMPT_TEMPLATE": review_common.REVIEW_PROMPT_TEMPLATE,
            "DESIGN_REVIEW_PROMPT_TEMPLATE": review_common.DESIGN_REVIEW_PROMPT_TEMPLATE,
            "DESIGN_DECISIONS_SECTION": review_common.DESIGN_DECISIONS_SECTION,
            "CODE_DECISIONS_SECTION": review_common.CODE_DECISIONS_SECTION,
        }
        for table in ("ROLE_GUIDANCE", "DESIGN_ROLE_GUIDANCE"):
            for key, text in getattr(review_common, table).items():
                found["%s[%s]" % (table, key)] = text
        return found

    def test_no_template_names_them(self):
        for name, text in self.templates().items():
            with self.subTest(template=name):
                self.assertIsNone(_FORBIDDEN.search(text), _FORBIDDEN.findall(text))

    def test_the_word_match_is_a_word_match(self):
        self.assertIsNotNone(_FORBIDDEN.search("then Commit the change"))
        self.assertIsNone(_FORBIDDEN.search("the committee pushed back on emergent mergers"))


if __name__ == "__main__":
    unittest.main()
