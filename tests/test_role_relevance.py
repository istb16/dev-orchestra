"""What the relevance rules answer: does this change, or this plan, have anything for a specialist?

Only evidence of absence answers no. ``rule_answer`` is asked with the rule's
name; the cast (``casting``) asks the architecture rule about a plan, and the
code review (``stages_review``) the test rule about a change.
"""

from __future__ import annotations

import unittest

from orchestra import config as config_mod
from orchestra import optimization as opt
from orchestra import presets
from orchestra import review as review_mod


def settings(**overrides):
    values = dict(config_mod.default_config()["optimization"])
    values.update(overrides)
    return values


def code(rule, reviewed, paths=None, stage_settings=None):
    """``rule``'s ``(needed, reason)`` on a change of ``paths``, by default ``reviewed`` alone."""
    evidence = opt.code_evidence(list(reviewed if paths is None else paths), list(reviewed))
    return opt.rule_answer(rule, "code", evidence, stage_settings or settings())


def plan(files, proposed="Change what the files below say."):
    lines = ["# Plan", "", "## Proposed Change", proposed, "", "## Files to Modify"]
    lines += ["- `%s`" % path for path in files]
    return "\n".join(lines) + "\n"


def design(rule, text):
    """``rule``'s ``(needed, reason)`` on the plan ``text``, whose Files to Modify can be judged."""
    scan = review_mod.plan_tokens(text)
    files = opt.plan_files(scan)
    if files.doubt:
        raise AssertionError(files.doubt)
    tests = [path for path in files.shaped if path.startswith(opt.DESIGN_TESTS_PREFIXES)]
    evidence = opt.Evidence([item.token for item in scan.tokens], files.code, files.shaped, tests)
    return opt.rule_answer(rule, "design", evidence, settings())


def doubt(text):
    return opt.plan_files(review_mod.plan_tokens(text)).doubt


# --------------------------------------------------------------------------- security


class TestSecurityCode(unittest.TestCase):
    def test_security_code_needed_on_security_path(self):
        record = code("security", ["src/api/routes.py"])
        self.assertTrue(record[0])
        self.assertEqual(record[1], "src/api/routes.py matches *api*")

    def test_security_code_needed_on_manifest(self):
        record = code("security", ["requirements.txt"])
        self.assertTrue(record[0])
        self.assertIn("requirements.txt matches", record[1])

    def test_security_code_left_out_on_plain_module_with_reason(self):
        record = code("security", ["src/calc.py"])
        self.assertFalse(record[0])
        self.assertEqual(
            record[1],
            "no security-relevant path changed (optimization.security_paths)",
        )

    def test_default_security_paths_cover_data_and_network_modules(self):
        for path in ("src/db.py", "src/files.py", "src/client.py", "src/query.py", "src/fetch_url.py"):
            with self.subTest(path=path):
                self.assertTrue(code("security", [path])[0])

    def test_security_code_user_patterns_replace_defaults_but_risk_patterns_still_count(self):
        own = settings(security_paths=["*vault*"])

        def record(path):
            return code("security", [path], stage_settings=own)

        self.assertFalse(record("src/api/routes.py")[0])
        self.assertTrue(record("src/vault.py")[0])
        # No hit is passed in, so only the rule can have kept it: through the
        # high-risk patterns, which replacing security_paths does not remove.
        kept = record("src/auth.py")
        self.assertTrue(kept[0])
        self.assertEqual(kept[1], "src/auth.py matches *auth*")

    def test_a_withheld_path_counts_for_security(self):
        """Judged on the whole change, as risk is: a withheld lockfile is still one."""
        record = code("security", ["src/calc.py"], paths=["src/calc.py", "package-lock.json"])
        self.assertTrue(record[0])


class TestSecurityDesign(unittest.TestCase):
    def test_security_design_needed_on_token_outside_files_section(self):
        text = plan(["src/calc.py"], proposed="Route it through `src/api/routes.py` as well.")
        record = design("security", text)
        self.assertTrue(record[0])
        self.assertIn("src/api/routes.py", record[1])

    def test_security_design_left_out_when_no_token_matches(self):
        record = design("security", plan(["src/calc.py"]))
        self.assertFalse(record[0])
        self.assertEqual(
            record[1],
            "no security-relevant token in the plan (optimization.security_paths)",
        )

    def test_security_design_matches_mixed_case_tokens(self):
        for path in ("Src/Auth.py", "SRC/API/Routes.py"):
            with self.subTest(path=path):
                record = design("security", plan([path]))
                self.assertTrue(record[0], record)
                self.assertTrue(record[1].startswith("%s matches " % path), record)

    def test_security_design_needed_on_doubt_no_files_section(self):
        text = "# Plan\n\n## Proposed Change\nTouch `src/calc.py`.\n"
        self.assertEqual(doubt(text), "no Files to Modify section")


# --------------------------------------------------------------------------- test


class TestTestRole(unittest.TestCase):
    def test_test_code_left_out_docs_only(self):
        record = code("test", ["README.md", "docs/guide.md", "references/cli.md"])
        self.assertFalse(record[0])
        self.assertEqual(
            record[1],
            "docs-only change: every reviewed file is documentation",
        )

    def test_test_code_needed_tests_only_change(self):
        record = code("test", ["tests/test_calc.py"])
        self.assertTrue(record[0])
        self.assertEqual(record[1], "tests/test_calc.py is not documentation")

    def test_test_code_needed_one_code_file_among_docs(self):
        record = code("test", ["README.md", "src/calc.py"])
        self.assertTrue(record[0])
        self.assertEqual(record[1], "src/calc.py is not documentation")

    def test_test_design_left_out_docs_only_plan(self):
        record = design("test", plan(["docs/guide.md", "README.md"]))
        self.assertFalse(record[0])
        self.assertEqual(
            record[1],
            "docs-only plan: Files to Modify names no code or test file",
        )

    def test_test_design_needed_when_plan_names_test_file(self):
        record = design("test", plan(["docs/guide.md", "tests/test_calc.py"]))
        self.assertTrue(record[0])
        self.assertEqual(record[1], "Files to Modify names a test: tests/test_calc.py")

    def test_test_design_needed_on_glob_doubt(self):
        self.assertEqual(doubt(plan(["docs/*.md"])), "names a glob: docs/*.md")


# --------------------------------------------------------------------------- architecture


class TestArchitecture(unittest.TestCase):
    def test_architecture_code_needed_six_files(self):
        files = ["src/m%d.py" % index for index in range(6)]
        record = code("architecture", files)
        self.assertTrue(record[0])
        self.assertEqual(record[1], "6 files reviewed")

    def test_architecture_code_needed_two_top_dirs(self):
        record = code("architecture", ["src/calc.py", "lib/util.py"])
        self.assertTrue(record[0])
        self.assertEqual(record[1], "spans 2 directories (src, lib)")

    def test_architecture_code_needed_contract_path(self):
        for path, pattern in (("src/schema.py", "*schema*"), ("src/cli.py", "*cli*")):
            with self.subTest(path=path):
                record = code("architecture", [path])
                self.assertTrue(record[0])
                self.assertEqual(record[1], "%s matches %s" % (path, pattern))

    def test_architecture_code_left_out_single_dir_small_no_contract(self):
        record = code("architecture", ["src/calc.py", "src/calc_more.py"])
        self.assertFalse(record[0])
        self.assertEqual(
            record[1],
            "1 directory, 2 file(s), no contract, schema, config or CLI path "
            "(optimization.architecture_paths)",
        )

    def test_architecture_code_root_files_count_as_one_dir(self):
        self.assertFalse(code("architecture", ["calc.py", "util.py"])[0])
        self.assertTrue(code("architecture", ["calc.py", "src/util.py"])[0])

    def test_architecture_code_documentation_spans_no_directory(self):
        """A doc beside one module does not make the change cross a boundary."""
        self.assertFalse(code("architecture", ["src/calc.py", "docs/calc.md"])[0])

    def test_code_paths_are_normalised_before_judging(self):
        """Backslashes and a leading ``./`` read as the POSIX path they name."""
        for paths in (["docs\\guide.md"], ["./README.md"], ["docs\\guide.md", "./README.md"]):
            with self.subTest(paths=paths):
                self.assertFalse(code("test", paths)[0])
        record = code("architecture", ["src\\calc.py", "lib\\util.py"])
        self.assertEqual(record, (True, "spans 2 directories (src, lib)"))
        self.assertFalse(code("architecture", ["src\\calc.py", "./src/more.py"])[0])

    def test_root_rst_and_txt_are_documentation_in_a_plan(self):
        files = opt.plan_files(review_mod.plan_tokens(plan(["NOTES.rst", "CHANGES.txt", "src/calc.py"])))
        self.assertEqual(files.code, ["src/calc.py"])
        record = design("test", plan(["NOTES.rst", "CHANGES.txt"]))
        self.assertFalse(record[0], record)

    def test_architecture_design_needed_many_code_files(self):
        files = ["src/m%d.py" % index for index in range(6)]
        record = design("architecture", plan(files))
        self.assertTrue(record[0])
        self.assertEqual(record[1], "6 code files in Files to Modify")

    def test_architecture_design_needed_two_dirs(self):
        record = design("architecture", plan(["src/calc.py", "lib/util.py"]))
        self.assertTrue(record[0])
        self.assertEqual(record[1], "spans 2 directories (src, lib)")

    def test_architecture_design_left_out_single_module_plan(self):
        record = design("architecture", plan(["src/calc.py", "tests/test_calc.py"]))
        self.assertFalse(record[0])
        self.assertTrue(record[1].startswith("1 directory, 1 code file(s), no contract"), record)

    def test_architecture_design_needed_on_directory_token_doubt(self):
        self.assertEqual(doubt(plan(["src/calc/"])), "names a directory: src/calc/")


# --------------------------------------------------------------------------- no evidence


class TestInteractions(unittest.TestCase):
    def test_an_empty_reviewed_list_judges_nothing(self):
        self.assertEqual(opt.code_evidence(["README.md"], []).doubt, "no file was reviewed")

    def test_no_reviewed_list_judges_nothing(self):
        """A snapshot from before the list was recorded has no evidence of absence."""
        self.assertEqual(opt.code_evidence(["README.md"], None).doubt, "the snapshot lists no reviewed files")


# --------------------------------------------------------------------------- the presets' panels


class TestThePresetPanels(unittest.TestCase):
    def test_standard_seats_security_once(self):
        panel = presets.expand("standard", ["claude", "codex"]).values["reviewers"]
        security = [reviewer for reviewer in panel if reviewer["role"] == "security"]
        self.assertEqual([reviewer["id"] for reviewer in security], ["claude-security"])


if __name__ == "__main__":
    unittest.main()
