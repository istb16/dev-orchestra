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
from orchestra.providers import get_provider, unenforced_warning

UNENFORCED = "read-only is NOT enforced by agy"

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
            handle.write("version: 1\n" + text)

    def write_project(self, text):
        self.write(".dev-orchestra.yaml", "version: 1\n" + text)


AGY_ROLE = "  provider: agy\n  model:\n    family: default\n"
AGY_TIER = "  model_tiers:\n    light:\n      provider: agy\n      model:\n        family: default\n"
AGY_REVIEWER = "  - id: gem\n    provider: agy\n    role: general\n    model:\n      family: default\n"


class TestProjectSeatRefusals(_GateCase):
    """Roles, tiers and reviewers, from the project file and from the global one."""

    def test_a_role_on_agy_from_the_project_is_refused(self):
        self.write_project("architect:\n" + AGY_ROLE)
        loaded = config_mod.load(self.project)
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["architect"])
        self.assertIn("taken only from the global config", refusals["architect"])
        self.assertIn("config set --scope global architect.provider agy", refusals["architect"])
        warnings = policy_mod.read_only_enforcement_warnings(loaded.data, list(refusals))
        self.assertEqual([line for line in warnings if line.startswith("architect:")], [])

    def test_the_same_role_from_the_global_file_is_warned_not_refused(self):
        self.write_global("architect:\n" + AGY_ROLE)
        loaded = config_mod.load(self.project)
        self.assertEqual(policy_mod.project_raw_arg_refusals(loaded), {})
        warnings = policy_mod.read_only_enforcement_warnings(loaded.data)
        architect = [line for line in warnings if line.startswith("architect:")]
        self.assertEqual(len(architect), 1, warnings)
        self.assertTrue(architect[0].startswith("architect: %s" % UNENFORCED))

    def test_a_tier_that_names_agy_in_the_project_is_refused_alone(self):
        self.write_project("architect:\n" + AGY_TIER)
        loaded = config_mod.load(self.project, validate_result=False)
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["architect.model_tiers.light"])
        self.assertIn("architect.model_tiers.light.provider", refusals["architect.model_tiers.light"])

    def test_a_tier_inherits_the_layer_of_the_role_provider(self):
        """No provider of its own: the project file that set the role's chose it."""
        self.write_project(
            "architect:\n" + AGY_ROLE + "  model_tiers:\n    light:\n      model:\n        family: default\n"
        )
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(
            sorted(policy_mod.project_raw_arg_refusals(loaded)), ["architect", "architect.model_tiers.light"]
        )

    def test_a_global_tier_on_agy_is_not_refused(self):
        self.write_global("architect:\n" + AGY_TIER)
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(policy_mod.project_raw_arg_refusals(loaded), {})

    def test_a_project_panel_with_an_agy_reviewer_is_refused(self):
        self.write_project("reviewers:\n" + AGY_REVIEWER)
        loaded = config_mod.load(self.project)
        refusals = policy_mod.reviewer_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["gem"])
        self.assertIn("reviewers on agy are taken only from the global config", refusals["gem"])

    def test_a_global_panel_with_an_agy_reviewer_is_warned(self):
        self.write_global("reviewers:\n" + AGY_REVIEWER)
        loaded = config_mod.load(self.project)
        self.assertEqual(policy_mod.reviewer_raw_arg_refusals(loaded), {})
        warned = policy_mod.reviewer_enforcement_warnings(loaded.data)
        self.assertEqual(list(warned), ["gem"])


#: Every kind of read-only seat at once: roles, tiers with and without options,
#: tier keys that are not plain names, and broken entries that are skipped.
SEAT_WALK_GLOBAL = (
    "architect:\n" + AGY_ROLE + "  model_tiers:\n    keep:\n      model:\n        family: other\n"
    "orchestrator:\n  model_tiers:\n    g:\n      provider: agy\n      model:\n        family: default\n"
)
SEAT_WALK_NOPE = "  - nope\n"
SEAT_WALK_PROJECT = (
    "orchestrator:\n"
    "  provider: mock\n"
    '  options:\n    args: ["--add-dir", "o"]\n'
    "  model_tiers:\n"
    '    own:\n      options:\n        args: ["--add-dir", "t"]\n'
    "    0:\n      model:\n        family: other\n"
    "    a.b:\n      provider: agy\n      model:\n        family: default\n"
    "    broken: 3\n"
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
    ("orchestrator", PROJECT_ARGS % "orchestrator"),
    ("orchestrator.model_tiers.own", PROJECT_ARGS % "orchestrator (tier own)"),
    ("orchestrator.model_tiers.0", PROJECT_ARGS % "orchestrator (tier 0)"),
    ("reviewers[1]", PROJECT_ARGS % "reviewer r-args"),
    (
        "orchestrator.model_tiers.a.b",
        "orchestrator (tier a.b): provider agy is set in the project config (.dev-orchestra.yaml); "
        "a read-only seat on agy is taken only from the global config -- if this is intended, run "
        "`dev-orchestra2 config set --scope global orchestrator.model_tiers.a.b.provider agy` and "
        "remove it from .dev-orchestra.yaml",
    ),
    (
        "reviewers[2]",
        "reviewer r-agy: the reviewers list comes from the project config (.dev-orchestra.yaml) and "
        "this reviewer is on agy; reviewers on agy are taken only from the global config -- if this "
        "is intended, add it there with `dev-orchestra2 reviewer add --scope global --provider agy` "
        "and remove it from .dev-orchestra.yaml",
    ),
]


class TestSeatWalks(_GateCase):
    """The order and the labels of every walk over the read-only seats."""

    def unenforced(self):
        report = get_provider("agy").read_only_enforcement()
        return unenforced_warning("agy", report), report["detail"]

    def load_walk(self, nope=SEAT_WALK_NOPE):
        self.write_global(SEAT_WALK_GLOBAL)
        self.write_project(SEAT_WALK_PROJECT % nope)
        return config_mod.load(self.project, validate_result=False)

    def test_every_walk_in_order(self):
        loaded = self.load_walk()
        self.assertEqual(
            [tuple(entry)[:7] for entry in policy_mod.read_only_raw_args(loaded)],
            [
                ("orchestrator", "orchestrator", "", "mock", ["--add-dir", "o"], "project", "project"),
                ("orchestrator.model_tiers.g", "orchestrator (tier g)", "", "agy", [], "project", "global"),
                (
                    "orchestrator.model_tiers.own",
                    "orchestrator (tier own)",
                    "",
                    "mock",
                    ["--add-dir", "t"],
                    "project",
                    "project",
                ),
                (
                    "orchestrator.model_tiers.0",
                    "orchestrator (tier 0)",
                    "",
                    "mock",
                    ["--add-dir", "o"],
                    "project",
                    "project",
                ),
                (
                    "orchestrator.model_tiers.a.b",
                    "orchestrator (tier a.b)",
                    "",
                    "agy",
                    [],
                    "project",
                    "project",
                ),
                ("architect", "architect", "", "agy", [], "default", "global"),
                ("architect.model_tiers.keep", "architect (tier keep)", "", "agy", [], "default", "global"),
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
        self.assertEqual(
            list(policy_mod.project_provider_refusals(loaded)),
            [
                "orchestrator",
                "orchestrator.model_tiers.own",
                "orchestrator.model_tiers.0",
                "orchestrator.model_tiers.a.b",
                "reviewers[1]",
                "reviewers[2]",
            ],
        )
        self.assertEqual(list(policy_mod.reviewer_raw_arg_refusals(loaded)), ["r-args", "r-agy"])
        self.assertEqual(
            policy_mod.read_only_arg_warnings(loaded), [message for _, message in SEAT_WALK_REFUSALS]
        )
        self.assertEqual(
            [label for label, _, _ in policy_mod._enforcement_warned_seats(loaded.data)],
            ["orchestrator.model_tiers.g", "orchestrator.model_tiers.a.b", "architect", "reviewers[2]"],
        )
        unenforced, _ = self.unenforced()
        self.assertEqual(
            policy_mod._enforcement_warned_seats(loaded.data, list(refusals)),
            [
                ("orchestrator.model_tiers.g", "", "orchestrator (tier g): " + unenforced),
                ("architect", "", "architect: " + unenforced),
            ],
        )

    def test_an_int_tier_key_and_a_broken_role_in_scratch_data(self):
        architect = {"provider": "mock", "model_tiers": {0: {"provider": "agy"}}}
        data = {"orchestrator": 3, "architect": architect}
        unenforced, _ = self.unenforced()
        self.assertEqual(
            policy_mod._enforcement_warned_seats(data),
            [("architect.model_tiers.0", "", "architect (tier 0): " + unenforced)],
        )
        self.assertEqual(policy_mod.read_only_enforcement_warnings(data, ["architect.model_tiers.0"]), [])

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
        self.assertEqual(list(policy_mod.project_provider_refusals(loaded)), ["reviewers[3]", "reviewers[4]"])


class TestProjectWriteRefusals(_GateCase):
    def test_the_bypass_from_the_project_is_refused(self):
        self.write_project("implementer:\n" + AGY_ROLE + "  options:\n    skip_permissions: false\n")
        refusals = policy_mod.project_write_refusals(config_mod.load(self.project))
        self.assertEqual(list(refusals), ["implementer"])
        self.assertIn("taken only from the global config or from --extra", refusals["implementer"])

    def test_raw_arguments_from_the_project_are_refused_on_agy(self):
        self.write_project("review_fixer:\n" + AGY_ROLE + '  options:\n    args: ["--x"]\n')
        refusals = policy_mod.project_write_refusals(config_mod.load(self.project))
        self.assertEqual(list(refusals), ["review_fixer"])

    def test_agy_itself_and_the_global_bypass_are_allowed(self):
        self.write_global("implementer:\n  options:\n    skip_permissions: true\n")
        self.write_project("implementer:\n" + AGY_ROLE)
        self.assertEqual(policy_mod.project_write_refusals(config_mod.load(self.project)), {})


class TestStrictUnitsJudgeSeat(_GateCase):
    """A warned provider is refused for the units judge, and only warned for the risk judge."""

    JUDGES = "risk_judge:\n" + AGY_ROLE + "units_judge:\n" + AGY_ROLE

    def setUp(self):
        super().setUp()
        self.write_global(self.JUDGES)
        report = get_provider("agy").read_only_enforcement()
        self.unenforced = unenforced_warning("agy", report)

    def test_the_gate_refuses_the_units_judge_and_warns_the_risk_judge(self):
        loaded = config_mod.load(self.project)
        provider = get_provider("agy")
        refusals, warning = policy_mod.read_only_enforcement_gate(loaded, "units_judge", provider, "agy")
        self.assertEqual(
            [(r.reason, r.from_project) for r in refusals],
            [(self.unenforced + policy_mod.STRICT_SEAT_SUFFIX, False)],
        )
        self.assertEqual(warning, "")
        refusals, warning = policy_mod.read_only_enforcement_gate(loaded, "risk_judge", provider, "agy")
        self.assertEqual(refusals, [])
        self.assertEqual(warning, self.unenforced)

    def test_the_suffix_is_carried_for_the_units_judge_only(self):
        lines = policy_mod.read_only_enforcement_warnings(config_mod.load(self.project).data)
        strict = [line for line in lines if line.endswith(policy_mod.STRICT_SEAT_SUFFIX)]
        self.assertEqual(len(strict), 1, lines)
        self.assertIn("units", strict[0].lower())
        self.assertTrue(
            any("risk" in line.lower() and line.endswith(self.unenforced) for line in lines), lines
        )


class TestTheFitOnAgyAlone(_GateCase):
    """No file at all: the read-only seats are fitted to agy, and warned
    wherever a global-file agy seat is."""

    FITTED = ("orchestrator", "architect", "reviewer agy-general")

    def test_every_fitted_seat_is_warned(self):
        loaded = config_mod.load(self.project)
        warnings = policy_mod.read_only_enforcement_warnings(loaded.data)
        for seat in self.FITTED:
            self.assertTrue([w for w in warnings if w.startswith("%s: %s" % (seat, UNENFORCED))], warnings)
        self.assertEqual(list(policy_mod.reviewer_enforcement_warnings(loaded.data)), ["agy-general"])

    def test_a_project_role_on_agy_is_still_refused_beside_the_fitted_orchestrator(self):
        self.write_project("architect:\n" + AGY_ROLE)
        loaded = config_mod.load(self.project)
        self.assertEqual(loaded.data["orchestrator"]["provider"], "agy")
        refusals = policy_mod.project_raw_arg_refusals(loaded)
        self.assertEqual(list(refusals), ["architect"])
        self.assertIn("architect: provider agy is set in the project config", refusals["architect"])
        warnings = policy_mod.read_only_enforcement_warnings(loaded.data, list(refusals))
        self.assertTrue([w for w in warnings if w.startswith("orchestrator: %s" % UNENFORCED)], warnings)
        self.assertFalse([w for w in warnings if w.startswith("architect:")], warnings)


#: (id, role, when) of the panel each preset gets from agy alone.
AGY_PANELS = {
    "quality": [
        ("agy-general", "general", None),
        ("agy-security", "security", None),
        ("agy-architecture", "architecture", None),
    ],
    "standard": [("agy-general", "general", None)],
    "fast": [("agy-general", "general", None), ("agy-security", "security", "high-risk")],
}


class TestPresetsWithAgy(unittest.TestCase):
    def providers_of(self, fit):
        roles = {role: fit.values[role]["provider"] for role in config_mod.KNOWN_ROLES}
        return roles, {reviewer["provider"] for reviewer in fit.values["reviewers"]}

    def test_agy_alone_takes_every_role_and_seat(self):
        for name in presets.NAMES:
            with self.subTest(preset=name):
                fit = presets.expand(name, ["agy"])
                for role in config_mod.KNOWN_ROLES:
                    expected = {"provider": "agy", "model": {"family": "default", "version": "latest"}}
                    self.assertEqual(fit.values[role], expected)
                panel = [(r["id"], r["role"], r.get("when")) for r in fit.values["reviewers"]]
                self.assertEqual(panel, AGY_PANELS[name])
                self.assertEqual({r["provider"] for r in fit.values["reviewers"]}, {"agy"})
                self.assertEqual({r["model"]["family"] for r in fit.values["reviewers"]}, {"default"})

    def test_the_notes_name_what_is_missing_and_how_to_opt_out(self):
        for name in presets.NAMES:
            with self.subTest(preset=name):
                fit = presets.expand(name, ["agy"])
                for role in config_mod.KNOWN_ROLES:
                    note = "claude, codex not found on PATH: %s went to agy (default)" % role
                    if role in config_mod.READ_ONLY_ROLES:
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
                self.assertFalse([note for note in fit.notes if UNENFORCED in note])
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
