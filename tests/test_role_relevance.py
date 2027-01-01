"""What the relevance rules answer: does this change, or this plan, have anything for a specialist?

Only evidence of absence answers no. The cast (``casting``) asks about a
plan's architecture, the code review (``stages_review``) about a change's tests.
"""

from __future__ import annotations

import unittest

from orchestra import config as config_mod
from orchestra import optimization as opt
from orchestra import presets
from orchestra import review as review_mod


def settings():
    return config_mod.default_config()["optimization"]


def plan(files):
    lines = ["# Plan", "", "## Files to Modify"]
    lines += ["- `%s`" % path for path in files]
    return "\n".join(lines) + "\n"


def design(text):
    """``architecture_needed`` of the plan ``text``, whose Files to Modify can be judged."""
    files = opt.plan_files(review_mod.plan_tokens(text))
    if files.doubt:
        raise AssertionError(files.doubt)
    return opt.architecture_needed(files.code, files.shaped, settings())


def doubt(text):
    return opt.plan_files(review_mod.plan_tokens(text)).doubt


# --------------------------------------------------------------------------- security


class TestSecurityPatterns(unittest.TestCase):
    """What the cast seats an optional security reviewer for."""

    def test_the_defaults_cover_data_network_and_manifests(self):
        patterns = opt.security_patterns({})
        for path in ("src/db.py", "src/files.py", "src/client.py", "src/query.py", "requirements.txt"):
            with self.subTest(path=path):
                self.assertTrue(opt.token_matches([path], patterns))
        self.assertFalse(opt.token_matches(["src/calc.py"], patterns))

    def test_a_list_of_the_user_s_own_replaces_them(self):
        patterns = opt.security_patterns({"security_paths": ["*vault*"]})
        self.assertEqual(
            opt.token_matches(["src/api/routes.py", "Src/Vault.py"], patterns), [("Src/Vault.py", "*vault*")]
        )


# --------------------------------------------------------------------------- test


class TestTestRole(unittest.TestCase):
    def test_left_out_docs_only(self):
        self.assertEqual(
            opt.tests_needed(["README.md", "docs/guide.md", "references/cli.md"]),
            (False, "docs-only change: every reviewed file is documentation"),
        )

    def test_needed_tests_only_change(self):
        self.assertEqual(
            opt.tests_needed(["tests/test_calc.py"]), (True, "tests/test_calc.py is not documentation")
        )

    def test_needed_one_code_file_among_docs(self):
        self.assertEqual(
            opt.tests_needed(["README.md", "src/calc.py"]), (True, "src/calc.py is not documentation")
        )

    def test_paths_are_normalised_before_judging(self):
        """Backslashes and a leading ``./`` read as the POSIX path they name."""
        self.assertFalse(opt.tests_needed(["docs\\guide.md", "./README.md"])[0])


# --------------------------------------------------------------------------- what a plan names


class TestPlanFiles(unittest.TestCase):
    def test_what_cannot_be_judged_is_doubt(self):
        for text, why in (
            (plan(["docs/*.md"]), "names a glob: docs/*.md"),
            ("# Plan\n\n## Proposed Change\nTouch `src/calc.py`.\n", "no Files to Modify section"),
            (plan(["src/calc/"]), "names a directory: src/calc/"),
        ):
            with self.subTest(why=why):
                self.assertEqual(doubt(text), why)

    def test_root_rst_and_txt_are_documentation(self):
        files = opt.plan_files(review_mod.plan_tokens(plan(["NOTES.rst", "CHANGES.txt", "src/calc.py"])))
        self.assertEqual(files.code, ["src/calc.py"])


# --------------------------------------------------------------------------- architecture


class TestArchitecture(unittest.TestCase):
    def test_needed_many_code_files(self):
        found = design(plan(["src/m%d.py" % index for index in range(6)]))
        self.assertEqual(found, (True, "6 code files in Files to Modify"))

    def test_needed_two_dirs(self):
        self.assertEqual(
            design(plan(["src/calc.py", "lib/util.py"])), (True, "spans 2 directories (src, lib)")
        )
        self.assertTrue(design(plan(["calc.py", "src/util.py"]))[0])
        self.assertFalse(design(plan(["calc.py", "util.py"]))[0])

    def test_needed_contract_path(self):
        for path, pattern in (("src/schema.py", "*schema*"), ("src/cli.py", "*cli*")):
            with self.subTest(path=path):
                self.assertEqual(design(plan([path])), (True, "%s matches %s" % (path, pattern)))

    def test_left_out_single_module_plan(self):
        """A doc or a test beside one module does not make the plan cross a boundary."""
        self.assertEqual(
            design(plan(["src/calc.py", "tests/test_calc.py", "docs/calc.md"])),
            (
                False,
                "1 directory, 1 code file(s), no contract, schema, config or CLI path "
                "(optimization.architecture_paths)",
            ),
        )

    def test_a_doubtful_section_is_matched_by_name_alone(self):
        self.assertTrue(opt.architecture_needed((), ["src/schema/"], settings())[0])


# --------------------------------------------------------------------------- the presets' panels


class TestThePresetPanels(unittest.TestCase):
    def test_standard_seats_security_once(self):
        panel = presets.expand("standard", ["claude", "codex"]).values["reviewers"]
        security = [reviewer for reviewer in panel if reviewer["role"] == "security"]
        self.assertEqual([reviewer["id"] for reviewer in security], ["claude-security"])


if __name__ == "__main__":
    unittest.main()
