"""A design review panel of its own, and a high-risk model per seat.

`review.design.reviewers` replaces the code panel for design rounds, and
`review.design.reviewers_extra` adds to whichever design panel is inherited.
With neither, a design round runs the preset's fitted design panel; a file
that lists its own code panel runs that panel with every `when` removed, as
it always has. A seat's `high_risk_model` is the model it runs on a round
with a high-risk hit or `--high-risk`, in either panel.
"""

from __future__ import annotations

import unittest

from test_reviewers_extra import FITTED, ExtrasCase, agy, mock

from orchestra import config as config_mod
from orchestra import config_policy as policy_mod
from orchestra import optimization as opt
from orchestra import review as review_mod


def design(**keys):
    """A file's ``review.design`` holding ``keys``."""
    return {"review": {"design": keys}}


def ids(reviewers):
    return [reviewer["id"] for reviewer in reviewers]


#: ``standard``'s design panel fitted to Claude alone, as ``ExtrasCase`` installs.
FIT_DESIGN = ["claude-general", "claude-security", "claude-test"]

#: A written code panel, with a seat that runs on high-risk changes only.
WRITTEN = {"reviewers": [mock("m1"), mock("m2", role="security", when="high-risk")]}


RISKY_PLAN = """# Plan

## Proposed Change
Check the session token in `src/auth.py` before trusting it.

## Files to Modify
- `src/auth.py`
"""

PLAIN_PLAN = """# Plan

## Proposed Change
Round the total in `src/calc.py`.

## Files to Modify
- `src/calc.py`
"""


# --------------------------------------------------------------------------- composing it


class TestComposition(ExtrasCase):
    def test_no_design_keys_design_uses_the_fit_design_panel(self):
        loaded = config_mod.load(self.project)
        self.assertTrue(loaded.has_design_panel())
        self.assertEqual(loaded.design_panel_source, "fit")
        self.assertEqual(ids(loaded.design_reviewers()), FIT_DESIGN)
        labels = [origin.label() for origin in loaded.design_reviewer_origins]
        self.assertEqual(labels, ["fit design"] * len(FIT_DESIGN))
        self.assertEqual(loaded.design_reviewers()[0]["high_risk_model"]["family"], "opus")

    def test_listed_code_panel_without_design_keys_uses_code_copy(self):
        self.write_global(WRITTEN)
        loaded = config_mod.load(self.project)
        self.assertFalse(loaded.has_design_panel())
        self.assertNotIn("reviewers", loaded.data["review"]["design"])
        self.assertEqual(loaded.design_panel_source, "code")
        self.assertEqual(ids(loaded.design_reviewers()), ["m1", "m2"])
        self.assertEqual(loaded.design_reviewers()[-1], config_mod.without_when(loaded.reviewers()[-1]))
        self.assertTrue([reviewer for reviewer in loaded.reviewers() if "when" in reviewer])
        self.assertFalse([reviewer for reviewer in loaded.design_reviewers() if "when" in reviewer])
        self.assertFalse([note for note in loaded.preset_notes if "design reviewer seat" in note])

    def test_design_reviewers_replace_code_panel_for_design_only(self):
        self.write_global(design(reviewers=[mock("d1"), mock("d2", role="security")]))
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), ["d1", "d2"])
        self.assertEqual(ids(loaded.reviewers()), FITTED)
        self.assertEqual(loaded.design_panel_source, "global")
        labels = [origin.label() for origin in loaded.design_reviewer_origins]
        self.assertEqual(labels, ["global design", "global design"])

    def test_design_extras_join_the_fit_design_panel_for_design_only(self):
        self.write_global(design(reviewers_extra=[mock("x1")]))
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), [*FIT_DESIGN, "x1"])
        self.assertEqual(ids(loaded.reviewers()), FITTED)
        self.assertEqual(loaded.design_panel_source, "fit")
        labels = [origin.label() for origin in loaded.design_reviewer_origins]
        self.assertEqual(labels, [*(["fit design"] * len(FIT_DESIGN)), "global design extra"])
        self.assertNotIn("reviewers_extra", loaded.data["review"]["design"])

    def test_design_extras_join_a_listed_code_panel_copy(self):
        self.write_global({**WRITTEN, **design(reviewers_extra=[mock("x1")])})
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), ["m1", "m2", "x1"])
        self.assertEqual(loaded.design_panel_source, "code")
        labels = [origin.label() for origin in loaded.design_reviewer_origins]
        # The copied seats keep the code panel's origins: the global file, here.
        self.assertEqual(labels, ["global", "global", "global design extra"])

    def test_design_origins_follow_code_extras(self):
        code = {"reviewers": [mock("base")], "reviewers_extra": [mock("cx")]}
        self.write_global({**code, **design(reviewers_extra=[mock("x1")])})
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), ["base", "cx", "x1"])
        labels = [origin.label() for origin in loaded.design_reviewer_origins]
        self.assertEqual(labels, ["global", "global extra", "global design extra"])
        self.assertEqual(len(loaded.design_reviewers()), len(loaded.design_reviewer_origins))

    def test_code_extras_do_not_join_the_fit_design_panel(self):
        self.write_global({"reviewers_extra": [mock("cx")], **design(reviewers_extra=[mock("x1")])})
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), [*FIT_DESIGN, "x1"])
        self.assertEqual(ids(loaded.reviewers()), [*FITTED, "cx"])

    def test_a_project_code_list_under_global_design_extras(self):
        self.write_global(design(reviewers_extra=[mock("x1")]))
        self.write_project({"reviewers": [mock("p1")]})
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), ["p1", "x1"])
        labels = [origin.label() for origin in loaded.design_reviewer_origins]
        self.assertEqual(labels, ["project", "global design extra"])

    def test_project_design_list_replaces_global_design_list_and_extras(self):
        self.write_global(design(reviewers=[mock("g1")], reviewers_extra=[mock("gx")]))
        self.write_project(design(reviewers=[mock("p1")]))
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), ["p1"])
        self.assertEqual(loaded.design_panel_source, "project")

    def test_a_global_design_list_keeps_both_files_design_extras(self):
        self.write_global(design(reviewers=[mock("g1")], reviewers_extra=[mock("gx")]))
        self.write_project(design(reviewers_extra=[mock("px")]))
        self.assertEqual(ids(config_mod.load(self.project).design_reviewers()), ["g1", "gx", "px"])

    def test_design_extra_id_collision_renamed_with_note(self):
        self.write_global(design(reviewers=[mock("d1")]))
        self.write_project(design(reviewers_extra=[mock("d1", role="security")]))
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), ["d1", "mock-security"])
        self.assertIn(
            "review.design.reviewers_extra[0] in the project file: id d1 is taken by the global "
            "file's design reviewers; it runs as mock-security (reviewer set mock-security --id <name> "
            "keeps a name)",
            loaded.preset_notes,
        )

    def test_inherited_code_seats_lose_when_in_design_panel(self):
        self.write_global({**WRITTEN, **design(reviewers_extra=[mock("x1")])})
        loaded = config_mod.load(self.project)
        code = {reviewer["id"]: reviewer for reviewer in loaded.reviewers()}
        copied = {reviewer["id"]: reviewer for reviewer in loaded.design_reviewers()}
        self.assertEqual(code["m2"]["when"], "high-risk")
        self.assertNotIn("when", copied["m2"])

    def test_the_same_id_may_sit_in_both_panels(self):
        self.write_global(design(reviewers=[mock("claude-general")]))
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(loaded.design_reviewers()), ["claude-general"])
        self.assertEqual(loaded.reviewers()[0]["provider"], "claude")
        self.assertEqual(loaded.design_reviewers()[0]["provider"], "mock")


# --------------------------------------------------------------------------- validating it


class TestValidation(ExtrasCase):
    def problems(self):
        loaded = config_mod.load(self.project, validate_result=False)
        return config_mod.validate(
            loaded.data,
            project_layer=loaded.project_layer,
            global_layer=loaded.global_layer,
            origins=loaded.reviewer_origins,
            design_origins=loaded.design_reviewer_origins,
        )

    def test_design_when_paths_refused(self):
        self.write_global(design(reviewers=[mock("d1"), mock("d2", when={"paths": ["*.sql"]})]))
        problems = self.problems()
        self.assertEqual(len(problems), 1, problems)
        expected = "review.design.reviewers[1].when: a design reviewer cannot be when: paths"
        self.assertTrue(problems[0].startswith(expected), problems)
        with self.assertRaises(config_mod.ConfigError):
            config_mod.load(self.project)

    def test_a_design_extra_when_paths_is_refused_too(self):
        self.write_project(design(reviewers_extra=[mock("x1", when={"paths": ["*.sql"]})]))
        problems = self.problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("review.design.reviewers_extra[0] in the project file", problems[0])
        self.assertIn("cannot be when: paths", problems[0])

    def test_design_panel_needs_an_always_seat(self):
        self.write_global(design(reviewers=[mock("d1", when="high-risk")]))
        problems = self.problems()
        self.assertIn(
            "review.design.reviewers: at least one reviewer must run always; every reviewer is conditional "
            "(when: high-risk or when: paths)",
            problems,
        )

    def test_a_design_block_that_is_not_a_mapping_is_reported(self):
        """Not replaced by an empty mapping, which would hide it and the global panel."""
        self.write_global(design(reviewers=[mock("d1")]))
        self.write_project({"review": {"design": "d1"}})
        self.assertIn("review.design: must be a mapping", self.problems())
        with self.assertRaises(config_mod.ConfigError):
            config_mod.load(self.project)

    def test_a_design_seat_equal_to_a_code_seat_is_still_checked_without_origins(self):
        data = config_mod.default_config()
        broken = mock("b1")
        broken["provider"] = "nope"
        data["reviewers"].append(broken)
        data["review"]["design"]["reviewers"] = [mock("d1"), config_mod.without_when(broken)]
        problems = config_mod.validate(data)
        self.assertTrue([p for p in problems if p.startswith("review.design.reviewers[1]")], problems)
        self.assertTrue([p for p in problems if p.startswith("reviewers[")], problems)

    def test_review_design_reviewers_must_be_list(self):
        data = config_mod.default_config()
        data["review"]["design"]["reviewers"] = "d1"
        self.assertIn(
            "review.design.reviewers: must be a list (use [] for none)",
            config_mod.validate(data),
        )

    def test_high_risk_model_validation(self):
        cases = (
            ("opus", "high_risk_model must be a mapping"),
            ({"family": " ", "version": "latest"}, "high_risk_model.family must be a non-empty string"),
            ({"family": "opus", "version": "pinned"}, "high_risk_model.version is 'pinned'"),
            ({"family": "opus", "provider": "codex"}, "high_risk_model.provider: not allowed"),
            ({"family": "opus", "options": {}}, "high_risk_model.options: not allowed"),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                data = config_mod.default_config()
                data["reviewers"].append(mock("h1", high_risk_model=value))
                found = [problem for problem in config_mod.validate(data) if expected in problem]
                self.assertTrue(found, config_mod.validate(data))
        data = config_mod.default_config()
        data["reviewers"].append(mock("h1", high_risk_model={"family": "opus", "version": "latest"}))
        self.assertEqual(config_mod.validate(data), [])

    def test_referenced_providers_include_design(self):
        data = config_mod.default_config()
        data["review"]["design"]["reviewers"] = [mock("d1")]
        self.assertIn("mock", config_mod.referenced_providers(data))

    def test_optimization_new_keys_validation(self):
        data = config_mod.default_config()
        data["optimization"]["skip_unneeded_roles"] = "yes"
        data["optimization"]["security_paths"] = "*api*"
        data["optimization"]["extra_architecture_paths"] = [""]
        problems = config_mod.validate(data)
        self.assertIn("optimization.skip_unneeded_roles: must be true or false, or null", problems)
        self.assertIn(
            "optimization.security_paths: must be a list of glob patterns or null (use [] for none)",
            problems,
        )
        blank = "optimization.extra_architecture_paths[0]: must be a non-empty string (got '')"
        self.assertIn(blank, problems)
        data = config_mod.default_config()
        data["optimization"]["security_paths"] = []
        self.assertEqual(config_mod.validate(data), [])


# --------------------------------------------------------------------------- policy per panel


class TestRefusalsPerPanel(ExtrasCase):
    def setUp(self):
        super().setUp()
        self.fake_clis(claude=True, agy=True)

    def test_project_design_seat_on_agy_refused(self):
        self.write_project(design(reviewers=[mock("d1"), agy("gem")]))
        loaded = self.loaded()
        refusals = policy_mod.reviewer_raw_arg_refusals(loaded, "design")
        self.assertEqual(list(refusals), ["gem"])
        self.assertIn("reviewers on agy are taken only from the global config", refusals["gem"])
        self.assertEqual(policy_mod.reviewer_raw_arg_refusals(loaded, "code"), {})
        self.assertEqual(policy_mod.reviewer_provider_refusals(loaded, "code"), {})

    def test_refusals_keyed_per_panel_same_id(self):
        self.write_global({"reviewers": [mock("r1")]})
        self.write_project(design(reviewers=[mock("d1"), agy("r1")]))
        loaded = self.loaded()
        refusals = policy_mod.reviewer_raw_arg_refusals(loaded, "design")
        self.assertEqual(list(refusals), ["r1"])
        self.assertIn("reviewers on agy are taken only from the global config", refusals["r1"])
        self.assertEqual(policy_mod.reviewer_raw_arg_refusals(loaded, "code"), {})

    def test_a_project_design_seat_copying_a_global_agy_seat_is_refused(self):
        """Same id, provider and options as the global code seat: still the project's own seat."""
        self.write_global({"reviewers": [mock("g1"), agy("r1")]})
        self.write_project(design(reviewers=[mock("d1"), agy("r1")]))
        loaded = self.loaded()
        refusals = policy_mod.reviewer_raw_arg_refusals(loaded, "design")
        self.assertEqual(list(refusals), ["r1"])
        self.assertIn("reviewers on agy are taken only from the global config", refusals["r1"])
        self.assertEqual(policy_mod.reviewer_raw_arg_refusals(loaded, "code"), {})
        raw = [entry for entry in policy_mod.read_only_raw_args(loaded) if entry.reviewer_id == "r1"]
        self.assertEqual([entry.panel for entry in raw], ["code", "design"])

    def test_a_project_design_seat_copying_global_options_args_is_refused(self):
        seat = mock("r2", options={"args": ["--x"]})
        self.write_global({"reviewers": [mock("g1"), seat]})
        self.write_project(design(reviewers=[mock("d1"), dict(seat)]))
        refusals = policy_mod.reviewer_raw_arg_refusals(self.loaded(), "design")
        self.assertEqual(list(refusals), ["r2"])
        self.assertIn("options.args is set in the project config", refusals["r2"])

    def test_a_global_design_seat_copying_a_refused_project_agy_seat_is_warned(self):
        """The project code seat is refused; the global design seat of the same run is not, so it warns."""
        self.write_global(design(reviewers=[mock("d1"), agy("r1")]))
        self.write_project({"reviewers": [mock("g1"), agy("r1")]})
        loaded = self.loaded()
        refused = list(policy_mod.project_raw_arg_refusals(loaded))
        self.assertEqual(refused, ["reviewers[1]"])
        origins = loaded.design_reviewer_origins
        warned = policy_mod.reviewer_enforcement_warnings(loaded.data, refused, "design", origins)
        self.assertEqual(list(warned), ["r1"])
        self.assertTrue(warned["r1"].startswith("design reviewer r1: "), warned)
        self.assertEqual(policy_mod.reviewer_enforcement_warnings(loaded.data, refused, "code", origins), {})
        lines = policy_mod.read_only_enforcement_warnings(loaded.data, refused, origins)
        self.assertEqual([line for line in lines if "r1" in line], [warned["r1"]])

    def test_a_copied_code_seat_meets_its_code_seats_refusal_only(self):
        """Design extras alone: the copied seats are the code panel's runs, listed once."""
        self.write_global({"reviewers": [mock("g1"), agy("r1")], **design(reviewers_extra=[mock("x1")])})
        loaded = self.loaded()
        design_seats = [entry for entry in policy_mod.read_only_raw_args(loaded) if entry.panel == "design"]
        self.assertEqual([entry.reviewer_id for entry in design_seats], ["x1"])
        self.assertEqual(policy_mod.reviewer_raw_arg_refusals(loaded, "design"), {})


# --------------------------------------------------------------------------- a design round's risk


class TestDesignRisk(unittest.TestCase):
    """What a plan's risk is read from; deciding the round itself stays on 1.x."""

    def test_the_risky_plan_hits_and_the_plain_one_does_not(self):
        settings = config_mod.default_config()["optimization"]
        hits = opt.design_risk(settings, review_mod.plan_tokens(RISKY_PLAN))
        self.assertIn("src/auth.py", [token for token, _section, _pattern in hits])
        self.assertEqual(opt.design_risk(settings, review_mod.plan_tokens(PLAIN_PLAN)), [])
        self.assertEqual(opt.design_risk(settings, None), [])

    def test_plan_files_lists_the_code_files(self):
        text = PLAIN_PLAN + "- `src/total.py`\n- `docs/calc.md`\n- `tests/test_calc.py`\n"
        files = opt.plan_files(review_mod.plan_tokens(text))
        self.assertEqual(files.code, ["src/calc.py", "src/total.py"])
        self.assertEqual(files.doubt, "")
        unjudged = opt.plan_files(review_mod.plan_tokens("# Plan\n"))
        self.assertEqual(unjudged.doubt, "no Files to Modify section")


class TestRiskModel(unittest.TestCase):
    def test_risk_model_swaps_only_when_set(self):
        plain = mock("m1")
        self.assertEqual(opt.risk_model(plain, True), (plain, False))
        seat = mock("m1", high_risk_model={"family": "opus", "version": "latest"})
        self.assertEqual(opt.risk_model(seat, False), (seat, False))
        switched, moved = opt.risk_model(seat, True)
        self.assertTrue(moved)
        self.assertEqual(switched["model"], {"family": "opus", "version": "latest"})
        self.assertEqual(seat["model"]["family"], "small")

    def test_risk_model_keeps_provider_and_options(self):
        seat = mock("m1", options={"args": ["--x"]}, high_risk_model={"family": "opus", "version": "latest"})
        switched, _ = opt.risk_model(seat, True)
        self.assertEqual((switched["provider"], switched["options"]), ("mock", {"args": ["--x"]}))
        switched["options"]["args"].append("--y")
        self.assertEqual(seat["options"], {"args": ["--x"]})

    def test_the_note_names_both_models(self):
        seat = mock("m1", high_risk_model={"family": "opus", "version": "latest"})
        switched, _ = opt.risk_model(seat, True)
        note = opt.risk_model_note(seat, switched, "src/auth.py matches *auth*")
        self.assertEqual(note, "high-risk round (src/auth.py matches *auth*): m1 runs opus instead of small")

    def test_a_pinned_model_is_named_by_its_id(self):
        pinned = {"family": "opus", "version": "pinned", "id": "opus-2026-01"}
        self.assertEqual(opt.model_label(pinned), "opus-2026-01")
        self.assertEqual(opt.model_label({"family": "opus", "version": "pinned"}), "opus")
        self.assertEqual(opt.model_label(None), "default")
        seat = mock("m1", high_risk_model=pinned)
        switched, _ = opt.risk_model(seat, True)
        note = opt.risk_model_note(seat, switched, "declared with --high-risk")
        expected = "high-risk round (declared with --high-risk): m1 runs opus-2026-01 instead of small"
        self.assertEqual(note, expected)


if __name__ == "__main__":
    unittest.main()
