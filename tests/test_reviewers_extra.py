"""`reviewers_extra`: reviewers a file adds beside the panel it inherits.

The panel keeps following the preset's fit or the global file's list, and the
additions stay. Every refusal a project `reviewers` list meets applies to a
project extra too.
"""

from __future__ import annotations

import os
import unittest

from helpers import IsolatedCase

from orchestra import config as config_mod
from orchestra import config_layers, config_validation, presets
from orchestra import config_policy as policy_mod
from orchestra import optimization as opt_mod

FITTED = ["claude-general", "claude-general-2", "claude-security", "claude-test"]
FIT_LABELS = ["fit"] * len(FITTED)


def mock(reviewer_id, role="general", **fields):
    reviewer = config_mod.make_reviewer(reviewer_id, "mock", "small", role)
    reviewer.update(fields)
    return reviewer


def agy(reviewer_id):
    return config_mod.make_reviewer(reviewer_id, "agy", "default")


class ExtrasCase(IsolatedCase):
    """Claude alone installed: the fit is claude-general opus, claude-general-2 sonnet,
    claude-security on sonnet (opus on high-risk changes) and claude-test on sonnet."""

    def setUp(self):
        super().setUp()
        self.fake_clis(claude=True)

    def project_file(self):
        return os.path.join(self.project, ".dev-orchestra.yaml")

    def write_global(self, data):
        config_mod.write_config_file(config_mod.global_config_path(), dict({"version": 1}, **data), "global")

    def write_project(self, data):
        config_mod.write_config_file(self.project_file(), dict({"version": 1}, **data), "project")

    def global_layer(self):
        return config_mod.read_config_file(config_mod.global_config_path())

    def project_layer(self):
        return config_mod.read_config_file(self.project_file())

    def loaded(self):
        return config_mod.load(self.project, validate_result=False)

    def ids(self, reviewers=None):
        if reviewers is None:
            reviewers = self.loaded().reviewers()
        return [reviewer["id"] for reviewer in reviewers]

    def labels(self):
        return [origin.label() for origin in self.loaded().reviewer_origins]


class TestLayering(ExtrasCase):
    def test_the_fit_then_the_global_extras_then_the_project_extras(self):
        self.write_global({"reviewers_extra": [mock("g1")]})
        self.write_project({"reviewers_extra": [mock("p1")]})
        self.assertEqual(self.ids(), [*FITTED, "g1", "p1"])
        self.assertEqual(self.labels(), [*FIT_LABELS, "global extra", "project extra"])
        self.assertEqual(config_mod.load(self.project).reviewers()[len(FITTED)], mock("g1"))

    def test_a_global_list_keeps_both_files_extras(self):
        self.write_global({"reviewers": [mock("base")], "reviewers_extra": [mock("g1")]})
        self.write_project({"reviewers_extra": [mock("p1")]})
        self.assertEqual(self.ids(), ["base", "g1", "p1"])
        self.assertEqual(self.labels(), ["global", "global extra", "project extra"])

    def test_a_project_list_replaces_the_base_and_the_global_extras(self):
        self.write_global({"reviewers_extra": [mock("g1")]})
        self.write_project({"reviewers": [mock("own")], "reviewers_extra": [mock("p1")]})
        self.assertEqual(self.ids(), ["own", "p1"])
        self.assertEqual(self.labels(), ["project", "project extra"])

    def test_an_empty_project_list_keeps_the_projects_extras(self):
        self.write_project({"reviewers": [], "reviewers_extra": [mock("p1")]})
        self.assertEqual(self.ids(), ["p1"])

    def test_null_and_empty_extras_add_nothing(self):
        for extras in (None, []):
            with self.subTest(extras=extras):
                self.write_global({"reviewers_extra": extras})
                loaded = config_mod.load(self.project)
                self.assertEqual(self.ids(loaded.reviewers()), FITTED)
                self.assertNotIn("reviewers_extra", loaded.data)

    def test_with_no_extras_the_defaults_compose_unchanged(self):
        data = config_mod.compose({}, {}, ["claude", "codex"])[0]
        data["review"]["design"].pop("reviewers")
        self.assertEqual(data, config_mod.default_config())


class TestCollisions(ExtrasCase):
    def test_an_extra_with_a_fitted_id_is_renamed_and_the_fitted_seat_keeps_it(self):
        self.write_global({"reviewers_extra": [mock("claude-general")]})
        loaded = config_mod.load(self.project)
        self.assertEqual(self.ids(loaded.reviewers()), [*FITTED, "mock-general"])
        self.assertIn(
            "reviewers_extra[0] in the global file: id claude-general is taken by the fitted panel; it runs "
            "as mock-general (reviewer set mock-general --id <name> keeps a name)",
            loaded.preset_notes,
        )
        # What `--only claude-general` selects: the fitted seat, and only it.
        named = [reviewer for reviewer in loaded.reviewers() if reviewer["id"] == "claude-general"]
        self.assertEqual([reviewer["provider"] for reviewer in named], ["claude"])

    def test_a_project_extra_colliding_with_a_global_extra_is_renamed(self):
        self.write_global({"reviewers_extra": [mock("dup")]})
        self.write_project({"reviewers_extra": [mock("dup", role="security")]})
        self.assertEqual(self.ids(), [*FITTED, "dup", "mock-security"])
        self.assertIn(
            "reviewers_extra[0] in the project file: id dup is taken by reviewers_extra[0] in the global "
            "file; it runs as mock-security (reviewer set mock-security --id <name> keeps a name)",
            self.loaded().preset_notes,
        )

    def test_a_new_name_never_takes_an_id_a_later_extra_wrote(self):
        self.write_global({"reviewers_extra": [mock("claude-general"), mock("mock-general")]})
        loaded = self.loaded()
        self.assertEqual(self.ids(loaded.reviewers()), [*FITTED, "mock-general-2", "mock-general"])
        renamed = [note for note in loaded.preset_notes if "is taken by" in note]
        self.assertEqual(len(renamed), 1, loaded.preset_notes)

    def test_two_extras_alike_but_for_their_ids_both_run(self):
        self.write_global({"reviewers_extra": [mock("a"), mock("b")]})
        self.write_project({"reviewers_extra": [mock("c")]})
        self.assertEqual(self.ids(), [*FITTED, "a", "b", "c"])

    def test_a_project_extra_never_takes_a_base_seat(self):
        self.write_project({"reviewers_extra": [mock("claude-general"), mock("claude-general-2")]})
        reviewers = config_mod.load(self.project).reviewers()
        self.assertEqual(reviewers[: len(FITTED)], presets.expand("standard", ["claude"]).values["reviewers"])
        self.assertEqual(self.ids(reviewers), [*FITTED, "mock-general", "mock-general-2"])


class TestAnIdANewSeatTook(ExtrasCase):
    """An extra written as claude-security before the fit held a seat by that id."""

    def extra(self):
        return config_mod.make_reviewer("claude-security", "claude", "opus", "security")

    def test_it_runs_renamed_and_the_fitted_seat_keeps_the_id(self):
        self.write_project({"reviewers_extra": [self.extra()]})
        reviewers = self.loaded().reviewers()
        self.assertEqual(self.ids(reviewers), [*FITTED, "claude-security-2"])
        self.assertEqual(reviewers[FITTED.index("claude-security")]["model"]["family"], "sonnet")

    def test_a_reduced_round_still_keeps_the_fitted_general_seat(self):
        self.write_project({"reviewers_extra": [self.extra(), mock("x")]})
        self.assertEqual(self.ids(opt_mod.choose_reviewers(self.loaded().reviewers(), 1)), ["claude-general"])


class TestValidation(ExtrasCase):
    INVALID = (
        ("a scalar", "oops", "reviewers_extra in the global file: must be a list"),
        ("a non-mapping entry", ["oops"], "reviewers_extra[0] in the global file: must be a mapping"),
        (
            "a bad when",
            [mock("g1", when="sometimes")],
            "reviewers_extra[0] in the global file: when: must be one of",
        ),
    )
    PROJECTS = (
        ("project extras", {"reviewers_extra": [mock("p1")]}),
        ("a project list", {"reviewers": [mock("own")]}),
    )

    def problems(self):
        loaded = config_mod.load(self.project, validate_result=False)
        return config_mod.validate(
            loaded.data,
            project_layer=loaded.project_layer,
            global_layer=loaded.global_layer,
            origins=loaded.reviewer_origins,
            design_origins=loaded.design_reviewer_origins,
        )

    def test_an_invalid_global_extra_is_reported_once(self):
        for name, extras, expected in self.INVALID:
            for project_name, project in self.PROJECTS:
                with self.subTest(extras=name, project=project_name):
                    self.write_global({"reviewers_extra": extras})
                    self.write_project(project)
                    problems = self.problems()
                    self.assertEqual(len(problems), 1, problems)
                    self.assertTrue(problems[0].startswith(expected), problems)
                    with self.assertRaises(config_mod.ConfigError) as raised:
                        config_mod.load(self.project)
                    self.assertEqual(str(raised.exception).count("reviewers_extra"), 1)

    def test_duplicate_ids_in_one_files_extras_are_reported(self):
        self.write_project({"reviewers_extra": [mock("a"), mock("a")]})
        self.assertEqual(
            self.problems(),
            ["reviewers_extra[1] in the project file: duplicate reviewer id 'a'"],
        )


class TestEntryIdentity(unittest.TestCase):
    """``_entry_identity``: an own entry is held to its shape and id, a copied one to its id only."""

    def test_an_own_entry(self):
        seen = {"a"}
        self.assertEqual(
            config_validation._entry_identity("oops", "x[0]", seen), (False, ["x[0]: must be a mapping"])
        )
        mapping, problems = config_validation._entry_identity({"id": "Bad Id"}, "x[1]", seen)
        self.assertTrue(mapping)
        self.assertEqual(problems, ["x[1]: id must match [a-z0-9][a-z0-9._-]* (got 'Bad Id')"])
        self.assertEqual(
            config_validation._entry_identity({"id": "a"}, "x[2]", seen),
            (True, ["x[2]: duplicate reviewer id 'a'"]),
        )
        self.assertEqual(config_validation._entry_identity({"id": "b"}, "x[3]", seen), (True, []))
        self.assertEqual(seen, {"a", "b"})

    def test_a_copied_entry(self):
        seen = {"a"}
        self.assertEqual(config_validation._entry_identity("oops", "x[0]", seen, own=False), (False, []))
        self.assertEqual(
            config_validation._entry_identity({"id": "Bad Id"}, "x[1]", seen, own=False), (True, [])
        )
        self.assertEqual(
            config_validation._entry_identity({"id": "a"}, "x[2]", seen, own=False),
            (True, ["x[2]: duplicate reviewer id 'a'"]),
        )
        self.assertEqual(config_validation._entry_identity({"id": "b"}, "x[3]", seen, own=False), (True, []))
        self.assertEqual(seen, {"a", "b"})


class TestValidateDraft(ExtrasCase):
    """``config_layers.validate_draft``: a layer validated beside the other file as it is on disk."""

    def test_a_project_layer_kept_valid_by_the_global_panel(self):
        layer = {"version": 1, "reviewers_extra": [mock("p2", when="high-risk")]}
        self.write_global({"reviewers": [mock("base")]})
        draft = config_layers.validate_draft("project", layer)
        self.assertEqual(draft.problems, [])
        self.assertEqual(self.ids(draft.data["reviewers"]), ["base", "p2"])
        self.write_global({"reviewers": []})
        draft = config_layers.validate_draft("project", layer)
        expected = (
            "reviewers: at least one reviewer must run always; every reviewer is conditional "
            "(when: high-risk or when: paths)"
        )
        self.assertEqual(draft.problems, [expected])

    def test_each_file_is_named_as_itself(self):
        self.write_global({"reviewers_extra": ["oops"]})
        draft = config_layers.validate_draft("project", {"version": 1, "reviewers_extra": [7]})
        self.assertEqual(
            draft.problems,
            [
                "reviewers_extra[0] in the global file: must be a mapping",
                "reviewers_extra[0] in the project file: must be a mapping",
            ],
        )

    def test_an_invalid_global_layer(self):
        draft = config_layers.validate_draft("global", {"version": 1, "reviewers_extra": ["oops"]})
        self.assertEqual(draft.problems, ["reviewers_extra[0] in the global file: must be a mapping"])


class TestProjectRefusals(ExtrasCase):
    """A project extra is held to what a project `reviewers` list is."""

    def setUp(self):
        super().setUp()
        self.fake_clis(claude=True, agy=True)

    def test_a_project_extra_on_agy_is_refused(self):
        self.write_project({"reviewers_extra": [agy("gem")]})
        loaded = self.loaded()
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        position = "reviewers[%d]" % len(FITTED)
        self.assertEqual(list(refusals), [position])
        self.assertIn("reviewers on agy are taken only from the global config", refusals[position])
        self.assertEqual(list(policy_mod.reviewer_raw_arg_refusals(loaded)), ["gem"])
        self.assertEqual(list(policy_mod.reviewer_provider_refusals(loaded)), ["gem"])

    def test_a_project_extra_with_raw_arguments_is_refused(self):
        self.write_project({"reviewers_extra": [mock("p1", options={"args": ["--add-dir", "x"]})]})
        refusals = policy_mod.reviewer_raw_arg_refusals(self.loaded())
        self.assertEqual(list(refusals), ["p1"])
        self.assertIn("options.args is set in the project config", refusals["p1"])

    def test_a_global_extra_on_agy_is_warned_and_runs(self):
        self.write_global({"reviewers_extra": [agy("gem")]})
        loaded = self.loaded()
        self.assertEqual(policy_mod.reviewer_raw_arg_refusals(loaded), {})
        self.assertEqual(policy_mod.reviewer_provider_refusals(loaded), {})
        self.assertEqual(list(policy_mod.reviewer_enforcement_warnings(loaded.data)), ["gem"])


class TestReducedRound(ExtrasCase):
    def test_the_base_general_seat_is_kept(self):
        self.write_global({"reviewers": [mock("gen"), mock("sec", role="security")]})
        self.write_project({"reviewers_extra": [mock("extra")]})
        self.assertEqual(self.ids(opt_mod.choose_reviewers(self.loaded().reviewers(), 1)), ["gen"])

    def test_without_a_general_base_seat_the_first_general_extra_is_kept(self):
        self.write_global({"reviewers": [mock("sec", role="security")]})
        self.write_project({"reviewers_extra": [mock("x"), mock("y")]})
        self.assertEqual(self.ids(opt_mod.choose_reviewers(self.loaded().reviewers(), 1)), ["x"])


if __name__ == "__main__":
    unittest.main()
