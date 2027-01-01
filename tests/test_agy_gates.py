"""The gates around agy: what a project file may not set, and what is said once.

agy cannot be held to reading, and its permission bypass is local-only. A
project file -- which a branch under review can change -- must not put it on
a read-only seat, nor enable its bypass or raw arguments on a write role.
"""

from __future__ import annotations

import os
import unittest

from helpers import IsolatedCase

from orchestra import config as config_mod
from orchestra import config_policy as policy_mod
from orchestra import presets
from orchestra.config import get_path

#: What a fit note on a read-only seat that went to agy ends with.
ROLE_OPT_OUT = "; agy cannot be held to reading -- set %s in the global file to keep it off agy"
SEAT_OPT_OUT = "; agy cannot be held to reading -- list reviewers in the global file to keep them off agy"
DESIGN_SEAT_OPT_OUT = (
    "; agy cannot be held to reading -- list review.design.reviewers in the global file to keep them off agy"
)


class _GateCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.fake_clis(agy=True)

    def write_global(self, text):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("version: 2\n" + text)

    def write_project(self, text):
        self.write(".dev-orchestra.yaml", "version: 2\n" + text)


AGY_ROLE = "    provider: agy\n    model:\n      family: default\n"
AGY_REVIEWER = "  - id: gem\n    provider: agy\n    role: general\n    model:\n      family: default\n"


class TestProjectSeatRefusals(_GateCase):
    """Roles and reviewers, from the project file and from the global one."""

    def test_a_role_on_agy_from_the_project_is_refused(self):
        self.write_project("roles:\n  architect:\n" + AGY_ROLE)
        loaded = config_mod.load(self.project)
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["roles.architect"])
        self.assertIn("taken only from the global config", refusals["roles.architect"])
        self.assertIn(
            "config set --scope global roles.architect.provider agy --note 'WORDS'`",
            refusals["roles.architect"],
        )

    def test_the_same_role_from_the_global_file_is_not_refused(self):
        self.write_global("roles:\n  architect:\n" + AGY_ROLE)
        loaded = config_mod.load(self.project)
        self.assertEqual(policy_mod.project_raw_arg_refusals(loaded), {})

    def test_a_project_panel_with_an_agy_reviewer_is_refused(self):
        self.write_project("reviewers:\n" + AGY_REVIEWER)
        loaded = config_mod.load(self.project)
        refusals = policy_mod.reviewer_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["gem"])
        self.assertIn("reviewers on agy are taken only from the global config", refusals["gem"])

    def test_a_global_panel_with_an_agy_reviewer_is_not_refused(self):
        self.write_global("reviewers:\n" + AGY_REVIEWER)
        loaded = config_mod.load(self.project)
        self.assertEqual(policy_mod.reviewer_raw_arg_refusals(loaded), {})


#: Every kind of read-only seat at once: a role of each file, reviewers with
#: and without options, and a broken entry that is skipped.
SEAT_WALK_GLOBAL = "roles:\n  architect:\n" + AGY_ROLE
SEAT_WALK_NOPE = "  - nope\n"
SEAT_WALK_PROJECT = (
    "roles:\n  fix_checker:\n    provider: mock\n"
    "reviewers:\n"
    "%s"
    "  - id: r-args\n    provider: mock\n    role: general\n"
    '    options:\n      args: ["--add-dir", "r"]\n'
    "  - id: r-agy\n    provider: agy\n    role: general\n    model:\n      family: default\n"
)
PROJECT_ARGS = (
    "%s: options.args is set in the project config (.dev-orchestra.yaml); read-only roles take raw "
    "arguments only from the global config or from --extra"
)
SEAT_WALK_REFUSALS = [
    ("reviewers[1]", PROJECT_ARGS % "reviewer r-args"),
    (
        "reviewers[2]",
        "reviewer r-agy: the reviewers list comes from the project config (.dev-orchestra.yaml) and "
        "this reviewer is on agy; reviewers on agy are taken only from the global config -- if this "
        "is intended, set reviewers_extra there, with this reviewer in the list, and remove it from "
        ".dev-orchestra.yaml",
    ),
]


class TestSeatWalks(_GateCase):
    """The order and the labels of every walk over the read-only seats."""

    def load_walk(self, nope=SEAT_WALK_NOPE):
        self.write_global(SEAT_WALK_GLOBAL)
        self.write_project(SEAT_WALK_PROJECT % nope)
        return config_mod.load(self.project, validate_result=False)

    def test_every_walk_in_order(self):
        loaded = self.load_walk()
        self.assertEqual(
            [tuple(entry)[:7] for entry in policy_mod.read_only_raw_args(loaded)],
            [
                (
                    "roles.fix_checker",
                    "role fix_checker",
                    "",
                    "mock",
                    [],
                    "default",
                    "project",
                ),
                ("roles.architect", "role architect", "", "agy", [], "default", "global"),
                (
                    "reviewers[1]",
                    "reviewer r-args",
                    "r-args",
                    "mock",
                    ["--add-dir", "r"],
                    "project",
                    "project",
                ),
                ("reviewers[2]", "reviewer r-agy", "r-agy", "agy", [], "default", "project"),
            ],
        )
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals.items()), SEAT_WALK_REFUSALS)
        self.assertEqual(list(policy_mod.reviewer_raw_arg_refusals(loaded)), ["r-args", "r-agy"])
        self.assertEqual(
            policy_mod.read_only_arg_warnings(loaded), [message for _, message in SEAT_WALK_REFUSALS]
        )

    def test_a_design_seat_is_sent_to_the_design_panels_extras(self):
        design = "".join("    " + line + "\n" for line in AGY_REVIEWER.splitlines())
        self.write_project("review:\n  design:\n    reviewers:\n" + design)
        loaded = config_mod.load(self.project, validate_result=False)
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["review.design.reviewers[0]"])
        self.assertIn("set review.design.reviewers_extra there", refusals["review.design.reviewers[0]"])

    def test_extras_take_the_layer_of_their_own_file(self):
        """An extra's layer is its file's, and its label is its place in the folded panel."""
        self.write_global(
            "reviewers:\n  - id: base\n    provider: mock\n    role: general\n"
            "reviewers_extra:\n"
            "  - id: g-args\n    provider: mock\n    role: general\n"
            '    options:\n      args: ["--add-dir", "g"]\n'
            "  - id: g-plain\n    provider: mock\n    role: general\n"
        )
        # The non-mapping entry is not folded, so p-args is reviewers[3] at position 1.
        self.write_project(
            "reviewers_extra:\n"
            "  - nope\n"
            "  - id: p-args\n    provider: mock\n    role: general\n"
            '    options:\n      args: ["--add-dir", "p"]\n'
            "  - id: p-plain\n    provider: mock\n    role: general\n"
        )
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(
            [tuple(entry)[:7] for entry in policy_mod.read_only_raw_args(loaded) if entry.reviewer_id],
            [
                ("reviewers[0]", "reviewer base", "base", "mock", [], "default", "global"),
                ("reviewers[1]", "reviewer g-args", "g-args", "mock", ["--add-dir", "g"], "global", "global"),
                ("reviewers[2]", "reviewer g-plain", "g-plain", "mock", [], "default", "global"),
                (
                    "reviewers[3]",
                    "reviewer p-args",
                    "p-args",
                    "mock",
                    ["--add-dir", "p"],
                    "project",
                    "project",
                ),
                ("reviewers[4]", "reviewer p-plain", "p-plain", "mock", [], "default", "project"),
            ],
        )
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals.items()), [("reviewers[3]", PROJECT_ARGS % "reviewer p-args")])


class TestProjectWriteRefusals(_GateCase):
    def test_the_bypass_from_the_project_is_refused(self):
        self.write_project(
            "roles:\n  implementer:\n" + AGY_ROLE + "    options:\n      skip_permissions: false\n"
        )
        refusals = policy_mod.project_write_refusals(config_mod.load(self.project))
        self.assertEqual(list(refusals), ["roles.implementer"])
        self.assertIn("taken only from the global config or from --extra", refusals["roles.implementer"])

    def test_raw_arguments_from_the_project_are_refused_on_agy(self):
        self.write_project("roles:\n  fixer:\n" + AGY_ROLE + '    options:\n      args: ["--x"]\n')
        refusals = policy_mod.project_write_refusals(config_mod.load(self.project))
        self.assertEqual(list(refusals), ["roles.fixer"])

    def test_agy_itself_and_the_global_bypass_are_allowed(self):
        self.write_global("roles:\n  implementer:\n    options:\n      skip_permissions: true\n")
        self.write_project("roles:\n  implementer:\n" + AGY_ROLE)
        self.assertEqual(policy_mod.project_write_refusals(config_mod.load(self.project)), {})


class TestTheFitOnAgyAlone(_GateCase):
    """No file at all: the read-only seats are fitted to agy."""

    def test_a_project_role_on_agy_is_still_refused_beside_the_fitted_fix_checker(self):
        self.write_project("roles:\n  architect:\n" + AGY_ROLE)
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.data["roles"]["fix_checker"]["provider"], "agy")
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["roles.architect"])
        self.assertIn(
            "role architect: provider agy is set in the project config", refusals["roles.architect"]
        )


#: (id, role) of the panel each preset gets from agy alone.
AGY_PANELS = {
    "quality": [
        ("agy-general", "general"),
        ("agy-security", "security"),
        ("agy-architecture", "architecture"),
    ],
    "standard": [("agy-general", "general")],
    "fast": [("agy-general", "general"), ("agy-security", "security")],
}


class TestPresetsWithAgy(unittest.TestCase):
    def providers_of(self, fit):
        roles = {role: get_path(fit.values, role)["provider"] for role in presets.FITTED_ROLES}
        return roles, {reviewer["provider"] for reviewer in fit.values["reviewers"]}

    def test_agy_alone_takes_every_role_and_seat(self):
        for name in presets.NAMES:
            with self.subTest(preset=name):
                fit = presets.expand(name, ["agy"])
                for role in presets.FITTED_ROLES:
                    expected = {"provider": "agy", "model": {"family": "default", "version": "latest"}}
                    self.assertEqual(get_path(fit.values, role), expected)
                panel = [(r["id"], r["role"]) for r in fit.values["reviewers"]]
                self.assertEqual(panel, AGY_PANELS[name])
                self.assertEqual({r["provider"] for r in fit.values["reviewers"]}, {"agy"})
                self.assertEqual({r["model"]["family"] for r in fit.values["reviewers"]}, {"default"})

    def test_the_notes_name_what_is_missing_and_how_to_opt_out(self):
        for name in presets.NAMES:
            with self.subTest(preset=name):
                fit = presets.expand(name, ["agy"])
                for role in presets.FITTED_ROLES:
                    note = "claude, codex not found on PATH: %s went to agy (default)" % role
                    if role not in ("roles.implementer", "roles.fixer"):
                        note += ROLE_OPT_OUT % role
                    self.assertIn(note, fit.notes)
                for subject, word, opt_out in (
                    ("reviewers", "reviewer seat", SEAT_OPT_OUT),
                    ("review.design.reviewers", "design reviewer seat", DESIGN_SEAT_OPT_OUT),
                ):
                    seats = [n for n, s in zip(fit.notes, fit.subjects, strict=True) if s == subject]
                    self.assertTrue(seats)
                    for note in seats:
                        self.assertTrue(note.startswith("claude, codex not found on PATH: %s" % word), note)
                        if "was not added" in note:
                            self.assertNotIn(opt_out, note)
                        else:
                            self.assertTrue(note.endswith(opt_out), note)
                self.assertFalse([note for note in fit.notes if "NOT enforced" in note])
                self.assertEqual(len(fit.notes), len(fit.subjects))
        self.assertIn(
            "claude, codex not found on PATH: reviewer seat 2 (general) was not added; it would repeat "
            "agy-general",
            presets.expand("standard", ["agy"]).notes,
        )

    def test_the_seats_agy_does_not_take_are_named(self):
        """No cheap model is named offline on agy, and a held seat is never put there."""
        skip = "claude, codex not found on PATH: reviewer seat %d (%s) was not added; "
        cheap = skip + "agy has no cheap model named offline"
        held = skip + "agy cannot be held to reading"
        expected = {
            "standard": [held % (3, "security"), cheap % (4, "test")],
            "quality": [held % (6, "test")],
            "fast": [held % (3, "test")],
        }
        for name, skipped in expected.items():
            with self.subTest(preset=name):
                self.assertEqual(self.skipped(presets.expand(name, ["agy"]), "reviewers"), skipped)

    def skipped(self, fit, subject):
        """The notes of the seats not added to the panel at ``subject``, repeats aside."""
        return [
            note
            for note, about in zip(fit.notes, fit.subjects, strict=True)
            if about == subject and "was not added" in note and "would repeat" not in note
        ]

    def test_the_design_seats_agy_does_not_take_are_named(self):
        skip = "claude, codex not found on PATH: design reviewer seat %d (%s) was not added; "
        cheap = skip + "agy has no cheap model named offline"
        held = skip + "agy cannot be held to reading"
        expected = {
            "standard": [held % (2, "security"), cheap % (3, "test")],
            "quality": [held % (3, "security"), cheap % (4, "test"), held % (5, "architecture")],
            "fast": [],
        }
        for name, skipped in expected.items():
            with self.subTest(preset=name):
                fit = presets.expand(name, ["agy"])
                self.assertEqual(self.skipped(fit, "review.design.reviewers"), skipped)

    def test_with_claude_there_agy_takes_nothing(self):
        for name in presets.NAMES:
            with self.subTest(preset=name):
                roles, panel = self.providers_of(presets.expand(name, ["agy", "claude"]))
                self.assertEqual(set(roles.values()), {"claude"})
                self.assertEqual(panel, {"claude"})


if __name__ == "__main__":
    unittest.main()
