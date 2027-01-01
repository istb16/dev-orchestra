"""How the two configuration files are loaded, checked and merged in 2.0 (#470)."""

from __future__ import annotations

import json
import os
import unittest
from typing import Any, ClassVar, Dict, List, Sequence, Tuple

from helpers import CliCase, run_cli
from test_cast import FakeProbe
from test_casting import CastingCase

from orchestra import cast as cast_mod
from orchestra import casting, config_keys, config_policy, config_v2, ledger, presets
from orchestra import config as config_mod
from orchestra import workspace as ws

#: The machines the casts are recorded for: which CLIs are installed.
MACHINES: Dict[str, Sequence[str]] = {
    "both": ("claude", "codex"),
    "claude only": ("claude",),
    "codex only": ("codex",),
}

#: The global file 2.0 asks for: nothing but a preset and the language.
SHORT = "version: 2\npreset: standard\nlanguage:\n  reply: ja\n"

#: Every preset's cast on each machine under ``gates.level: B``: the seats with their prices, the bench's
#: and the estimate.
PRESETS: Dict[Tuple[str, str], str] = {
    ("quality", "both"): """\
questions: claude/opus high 0.83
design: claude/opus high 1.11
design_review: codex/sol high (correctness) 0.35, claude/opus (architecture) 1.0
implement: claude/opus high 1.83
review: codex/sol high (correctness) 0.36, claude/opus (callers) 3.14, claude/opus (tests) 0.64
fix: claude/opus high 2.42
fix_check: claude/opus 0.64
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet
bench design_review: claude/opus: security
bench design_review: claude/sonnet: tests data performance docs
bench review: claude/opus: architecture security docs data performance refactoring
estimate: 12.52
""",
    ("quality", "claude only"): """\
questions: claude/opus high 0.83
design: claude/opus high 1.11
design_review: claude/sonnet (correctness) 0.4, claude/opus (architecture) 1.0
implement: claude/opus high 1.83
review: claude/opus (correctness) 1.04, claude/opus (callers) 3.14, claude/opus (tests) 0.64
fix: claude/opus high 2.42
fix_check: claude/opus 0.64
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet
bench design_review: claude/opus: security
bench design_review: claude/sonnet: tests data performance docs
bench review: claude/opus: architecture security docs data performance refactoring
estimate: 13.25
""",
    ("quality", "codex only"): """\
questions: codex/sol high 0.83
design: codex/sol high 1.11
design_review: codex/sol high (correctness) 0.35, codex/sol high (architecture) 0.35
implement: codex/sol high 1.83
review: codex/sol high (correctness) 0.36, codex/sol high (callers) 1.1, codex/sol medium (tests) 0.13
fix: codex/sol high 2.42
fix_check: codex/sol medium 0.13
bench judge: codex/sol high 0.1
bench approver: codex/sol high
bench design_review: codex/sol high: security tests data performance docs
bench review: codex/sol high: architecture security docs data performance refactoring
estimate: 8.81
""",
    ("standard", "both"): """\
questions: claude/opus 0.83
design: claude/opus 1.11
design_review: codex/sol high (correctness) 0.35, claude/sonnet (architecture) 0.4
implement: claude/opus 1.83
review: codex/sol high (correctness) 0.36, claude/opus (callers) 3.14, claude/sonnet (tests) 0.67
fix: claude/opus 2.42
fix_check: claude/sonnet 0.26
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet
bench design_review: claude/sonnet: security tests data performance docs
bench review: claude/opus: architecture docs data performance refactoring
bench review: claude/sonnet: security
estimate: 11.57
""",
    ("standard", "claude only"): """\
questions: claude/opus 0.83
design: claude/opus 1.11
design_review: claude/sonnet (correctness) 0.4, claude/sonnet (architecture) 0.4
implement: claude/opus 1.83
review: claude/opus (correctness) 1.04, claude/sonnet (callers) 1.26, claude/sonnet (tests) 0.67
fix: claude/opus 2.42
fix_check: claude/sonnet 0.26
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet
bench design_review: claude/sonnet: security tests data performance docs
bench review: claude/opus: architecture docs data performance refactoring
bench review: claude/sonnet: security
estimate: 10.42
""",
    ("standard", "codex only"): """\
questions: codex/sol high 0.83
design: codex/sol high 1.11
design_review: codex/sol high (correctness) 0.35, codex/sol high (architecture) 0.35
implement: codex/sol high 1.83
review: codex/sol high (correctness) 0.36, codex/sol high (callers) 1.1, codex/sol high (tests) 0.22
fix: codex/sol high 2.42
fix_check: codex/sol medium 0.13
bench judge: codex/sol high 0.1
bench approver: codex/sol high
bench design_review: codex/sol high: security tests data performance docs
bench review: codex/sol high: architecture security docs data performance refactoring
estimate: 8.9
""",
    ("fast", "both"): """\
questions: claude/opus 0.83
design: claude/opus 1.11
design_review: codex/sol medium (correctness) 0.21, claude/sonnet (architecture) 0.4
implement: claude/sonnet 0.74
review: codex/sol medium (correctness) 0.22, codex/sol medium (callers) 0.66, codex/sol low (tests) 0.13
fix: claude/sonnet 0.42
fix_check: claude/sonnet 0.26
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet
bench design_review: claude/sonnet: security tests data performance docs
bench review: codex/sol medium: architecture docs data performance refactoring
bench review: claude/sonnet: security
estimate: 4.57
""",
    ("fast", "claude only"): """\
questions: claude/opus 0.83
design: claude/opus 1.11
design_review: claude/sonnet (correctness) 0.4, claude/sonnet (architecture) 0.4
implement: claude/sonnet 0.74
review: claude/opus (correctness) 1.04, claude/opus (callers) 3.14, claude/opus (tests) 0.64
fix: claude/sonnet 0.42
fix_check: claude/sonnet 0.26
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet
bench design_review: claude/sonnet: security tests data performance docs
bench review: claude/opus: architecture docs data performance refactoring
bench review: claude/sonnet: security
estimate: 8.38
""",
    ("fast", "codex only"): """\
questions: codex/sol medium 0.83
design: codex/sol medium 1.11
design_review: codex/sol medium (correctness) 0.21, codex/sol medium (architecture) 0.21
implement: codex/sol medium 1.83
review: codex/sol medium (correctness) 0.22, codex/sol medium (callers) 0.66, codex/sol low (tests) 0.13
fix: codex/sol medium 2.42
fix_check: codex/sol low 0.13
bench judge: codex/sol medium 0.1
bench approver: codex/sol medium
bench design_review: codex/sol medium: security tests data performance docs
bench review: codex/sol medium: architecture security docs data performance refactoring
estimate: 7.53
""",
}

#: ``SHORT`` on both CLIs under ``gates.level: C``, which adds the approver's run.
AT_LEVEL_C = """\
questions: claude/opus 0.83
design: claude/opus 1.11
design_review: codex/sol high (correctness) 0.35, claude/sonnet (architecture) 0.4
implement: claude/opus 1.83
review: codex/sol high (correctness) 0.36, claude/opus (callers) 3.14, claude/sonnet (tests) 0.67
fix: claude/opus 2.42
fix_check: claude/sonnet 0.26
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet 0.1
bench design_review: claude/sonnet: security tests data performance docs
bench review: claude/opus: architecture docs data performance refactoring
bench review: claude/sonnet: security
estimate: 11.67
"""


class SettingsCase(CastingCase):
    maxDiff = None

    def write_layers(self, global_: str = "", project: str = "") -> None:
        """The two files as text; an empty one is not there."""
        for path, text in (
            (config_mod.global_config_path(), global_),
            (os.path.join(self.project, ".dev-orchestra.yaml"), project),
        ):
            if text:
                ws.write_text(path, text)
            elif os.path.exists(path):
                os.remove(path)


class TestTheCasts(SettingsCase):
    def shown(self, machine: str, global_: str, project: str = "") -> str:
        """What ``start`` would propose for these files."""

        def line(seat: Dict[str, Any]) -> str:
            if not seat.get("provider"):
                return "refused: %s" % seat.get("refused")
            price = seat.get("est_cost")
            return cast_mod.seat_label(seat) + (" %s" % price if price is not None else "")

        vendors = MACHINES[machine]
        self.fake_clis(claude="claude" in vendors, codex="codex" in vendors)
        self.write_layers(global_, project)
        loaded = config_mod.load(self.project, validate_result=False)
        found = self.resolve(loaded, FakeProbe(installed=tuple(vendors)))
        self.assertEqual(found.problems, [])
        cast = found.cast
        skip = loaded.design_skip()
        if skip is not None:
            cast[casting.DESIGN_SKIP] = skip
        casting.set_ceiling(cast, *loaded.issue_budget())
        casting.fit(cast, 1, {})
        self.assertEqual((cast["status"], cast["cuts"]), ("ok", []))
        shown = [
            "%s: %s" % (stage, ", ".join(line(seat) for seat in found["perspectives"]))
            for stage, found in cast["stages"].items()
        ]
        for name, held in cast["bench"].items():
            if "provider" in held or "refused" in held:  # a judge's or the approver's: the seat itself
                shown.append("bench %s: %s" % (name, line(held)))
                continue
            shared: Dict[str, List[str]] = {}
            for perspective, seat in held.items():
                shared.setdefault(line(dict(seat, name="")), []).append(perspective)
            shown += ["bench %s: %s: %s" % (name, seat, " ".join(who)) for seat, who in shared.items()]
        return "\n".join([*shown, "estimate: %s" % cast["est_total"], ""])

    def test_casts_are_unchanged(self):
        self.assertEqual(sorted({preset for preset, _ in PRESETS}), sorted(presets.PRESETS))
        for (preset, machine), recorded in PRESETS.items():
            with self.subTest(preset=preset, machine=machine):
                text = "version: 2\npreset: %s\ngates:\n  level: B\n" % preset
                self.assertEqual(self.shown(machine, text), recorded)
        with self.subTest("gates.level: C"):
            self.assertEqual(self.shown("both", SHORT + "gates:\n  level: C\n"), AT_LEVEL_C)


class LoadCase(SettingsCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake_clis(claude=True, codex=True)

    def load(self, global_: str = "", project: str = "") -> config_mod.LoadedConfig:
        self.write_layers(global_, project)
        return config_mod.load(self.project, validate_result=False)

    def problems(self, global_: str = "", project: str = "") -> List[str]:
        return config_mod.validate_loaded(self.load(global_, project))

    def warnings(self, global_: str = "", project: str = "") -> List[str]:
        """What the project file loosens, of files that hold no problem."""
        loaded = self.load(global_, project)
        self.assertEqual(config_mod.validate_loaded(loaded), [])
        return config_policy.project_loosening_notices(loaded)


class TestLoading(LoadCase):
    def test_the_short_file_loads(self):
        self.assertEqual(self.warnings(SHORT), [])
        self.assertEqual(config_policy.project_ignored_warnings(self.load(SHORT)), [])

    def test_a_files_own_roles_still_need_version_2(self):
        roles = "roles:\n  architect:\n    provider: claude\n"
        for global_, project, name in (
            ("version: 1\n" + roles, "", "global"),
            (SHORT, "version: 1\n" + roles, "project"),
            (SHORT, roles, "project"),
        ):
            with self.subTest(file=name, project=project):
                with self.assertRaises(config_mod.ConfigError) as caught:
                    self.load(global_, project)
                self.assertIn("roles: needs version: 2 in the %s file" % name, str(caught.exception))

    def test_the_defaults_validate(self):
        for version in (1, 2):
            data = {**config_mod.default_config(), "version": version}
            with self.subTest(version=version):
                self.assertEqual(config_mod.validate(data), [])
                self.assertEqual(config_mod.validate(data, project_layer={}, global_layer={}), [])
        self.assertEqual(self.problems(), [])

    def test_zero_rounds_are_refused(self):
        for panel, message in (("code", "a positive integer"), ("design", "a positive integer or null")):
            text = "version: 2\nreview:\n  %s:\n    max_iterations: %d\n"
            with self.subTest(panel=panel):
                expected = "review.%s.max_iterations: must be %s" % (panel, message)
                self.assertEqual(self.problems(text % (panel, 0)), [expected])
                self.assertEqual(self.problems(text % (panel, 1)), [])

    def test_an_unknown_budget_is_refused(self):
        [line] = self.problems("version: 2\nbudgets:\n  implementor: 3\n")
        self.assertTrue(line.startswith("budgets.implementor in the global file ("), line)
        self.assertTrue(line.endswith("): unknown key (did you mean budgets.implementer?)"), line)
        known = {"budgets": dict.fromkeys(ledger.DEFAULT_BUDGETS, 1)}
        self.assertEqual(config_mod.unknown_keys(known), [], "every budget the ledger reads is known")

    def test_pattern_lists_give_no_loosening_notice(self):
        for name in ("high_risk", "security", "architecture"):
            for key in (name + "_paths", "extra_%s_paths" % name):
                with self.subTest(key=key):
                    text = "version: 2\noptimization:\n  %s: %s\n"
                    self.assertEqual(self.warnings(text % (key, '["billing/*"]'), text % (key, "[]")), [])


class TestUnknownKeys(LoadCase):
    """A key nothing reads is refused, with the file and the key named."""

    #: ``(a file's blocks, the key a problem names)``, at every level a key can appear.
    REFUSED: ClassVar[Tuple[Tuple[Dict[str, Any], str], ...]] = (
        ({"orchestrator": {"provider": "claude"}}, "orchestrator"),
        ({"review": {"max_review_iterations": 3}}, "review.max_review_iterations"),
        ({"optimization": {"level": "quality"}}, "optimization.level"),
        ({"progress": {"updates": False}}, "progress.updates"),
        ({"design": {"require_approval": None}}, "design.require_approval"),
        ({"implementer": {"provider": "claude", "model_tiers": {}}}, "implementer.model_tiers"),
        ({"roles": {"judge_risk": {"provider": "claude"}}}, "roles.judge_risk"),
        ({"roles": {"architect": {"provider": "claude", "effort": "low"}}}, "roles.architect.effort"),
        ({"run": {"timeout_seconds": {"orchestrator": 60}}}, "run.timeout_seconds.orchestrator"),
        ({"instructions": {"orchestrator": "x"}}, "instructions.orchestrator"),
        ({"reviewers": [{"id": "a", "provider": "claude", "when": "always"}]}, "reviewers[0].when"),
        (
            {"reviewers_extra": [{"id": "a", "provider": "claude", "relevance": 1}]},
            "reviewers_extra[0].relevance",
        ),
        (
            {"review": {"design": {"reviewers": [{"id": "a", "provider": "claude", "when": "x"}]}}},
            "review.design.reviewers[0].when",
        ),
    )

    def test_each_is_refused_in_either_file(self):
        for blocks, key in self.REFUSED:
            text = json.dumps({"version": 2, **blocks})
            for file, layers in (("global", (text, "")), ("project", ("", text))):
                with self.subTest(key=key, file=file):
                    [problem] = self.problems(*layers)
                    self.assertTrue(problem.startswith("%s in the %s file (" % (key, file)), problem)
                    self.assertIn(": unknown ", problem)
                    with self.assertRaises(config_mod.ConfigError):
                        config_mod.load(self.project)


class TestTheFixChecker(LoadCase):
    def fix_checker(self, global_: str = "", project: str = "") -> config_v2.Seat:
        (seat,) = config_v2.seats(self.load(global_, project)).of("fix_checker")
        return seat

    def test_fix_checker_with_only_a_provider(self):
        text = "version: 2\nroles:\n  fix_checker:\n    provider: codex\n"
        for file, layers in (("global", (text, "")), ("project", ("", text))):
            with self.subTest(file=file):
                self.assertEqual(self.problems(*layers), [])
                seat = self.fix_checker(*layers)
                self.assertEqual(seat.provider, "codex")
                self.assertNotIn("family", seat.model or {}, "a Claude family on another provider")

    @staticmethod
    def entry(entry: Dict[str, Any]) -> str:
        """A file that seats the fix checker by ``entry``."""
        return json.dumps({"version": 2, "roles": {"fix_checker": entry}})

    def test_a_project_provider_takes_no_model_of_the_global_one(self):
        codex = {"provider": "codex", "model": {"family": "sol", "version": "latest", "effort": "high"}}
        opus = {"model": {"family": "opus"}}
        layers = (self.entry(codex), self.entry({"provider": "claude"}))
        self.assertEqual(self.problems(*layers), [])
        seat = self.fix_checker(*layers)
        self.assertEqual((seat.provider, seat.model or {}, seat.layer), ("claude", {}, "project"))
        for name, entry, provider, family in (
            ("the same provider", {"provider": "claude", **opus}, "claude", "opus"),
            ("the default's provider", opus, "claude", "opus"),
            ("not the default's provider", opus, "codex", None),
        ):
            with self.subTest(name):
                seat = self.fix_checker(self.entry(entry), self.entry({"provider": provider}))
                self.assertEqual((seat.provider, (seat.model or {}).get("family")), (provider, family))

    def test_an_entry_without_a_provider_is_not_fitted(self):
        """Its model was written for the default's provider, not the one installed."""
        self.fake_clis(codex=True)
        text = self.entry({"model": {"family": "opus"}})
        for file, layers in (("global", (text, "")), ("project", ("", text))):
            with self.subTest(file=file):
                loaded = self.load(*layers)
                self.assertEqual(config_mod.get_path(loaded.data, "roles.fix_checker.provider"), "claude")
                self.assertIn(
                    "roles.fix_checker is set by the %s file and was not fitted" % file, loaded.preset_notes
                )


class TestMerging(LoadCase):
    def architect(self, global_: str, project: str) -> config_v2.Seat:
        (seat,) = config_v2.seats(self.load("version: 2\n" + global_, "version: 2\n" + project)).of(
            "architect"
        )
        return seat

    def test_project_effort_null_clears(self):
        block = "architect:\n  provider: claude\n  model:\n    family: opus\n    effort: high\n"
        cleared = "architect:\n  model:\n    effort: null\n"

        def under_roles(text: str) -> str:
            return "roles:\n" + "".join("  %s\n" % line for line in text.splitlines())

        for name, global_, project, left in (
            # The block has the default's version below it; an entry of ``roles:`` has nothing.
            ("block", block, cleared, {"family": "opus", "version": "latest"}),
            ("roles", under_roles(block), under_roles(cleared), {"family": "opus"}),
        ):
            with self.subTest(spelling=name):
                self.assertEqual((self.architect(global_, "").model or {}).get("effort"), "high")
                self.assertEqual(self.architect(global_, project).model, left)

    def test_both_spellings_in_one_file_is_an_error(self):
        for block, role in (
            ("architect", "architect"),
            ("implementer", "implementer"),
            ("review_fixer", "fixer"),
        ):
            both = "version: 2\n%s:\n  provider: claude\nroles:\n  %s:\n    provider: claude\n" % (
                block,
                role,
            )
            for name, layers in (("global", (both, "")), ("project", (SHORT, both))):
                with self.subTest(role=role, file=name):
                    [problem] = self.problems(*layers)
                    self.assertTrue(
                        problem.startswith("%s and roles.%s in the %s file (" % (block, role, name)), problem
                    )
        # The questioner follows the ``architect`` block, but has only the one name.
        own = "version: 2\narchitect:\n  provider: claude\nroles:\n  questioner:\n    provider: claude\n"
        self.assertEqual(self.problems(own), [])

    def test_the_projects_spelling_wins(self):
        model = "%sprovider: %s\n%smodel:\n%s  family: %s\n"

        def block(name: str, provider: str, family: str) -> str:
            return name + ":\n" + model % ("  ", provider, "  ", "  ", family)

        def entry(name: str, provider: str, family: str) -> str:
            return "roles:\n  " + name + ":\n" + model % ("    ", provider, "    ", "    ", family)

        for old, role in (
            ("architect", "architect"),
            ("implementer", "implementer"),
            ("review_fixer", "fixer"),
        ):
            for name, global_, project, source in (
                ("block", entry(role, "claude", "opus"), block(old, "codex", "sol"), old),
                ("roles", block(old, "claude", "opus"), entry(role, "codex", "sol"), "roles." + role),
            ):
                with self.subTest(role=role, project=name):
                    loaded = self.load("version: 2\n" + global_, "version: 2\n" + project)
                    self.assertEqual(config_mod.validate_loaded(loaded), [])
                    (seat,) = config_v2.seats(loaded).of(role)
                    found = (seat.provider, (seat.model or {}).get("family"), seat.source, seat.layer)
                    self.assertEqual(found, ("codex", "sol", source, "project"))

    def test_a_block_that_seats_nobody_displaces_nothing(self):
        entry = {"provider": "codex", "model": {"family": "sol"}}
        nobody: Tuple[Any, ...] = (
            None,
            {},
            {"provider": None},
            {"model": None},
            {"provider": None, "model": {"family": None, "version": None}, "options": {}},
        )
        for old, role in config_keys.ROLE_SPELLINGS:
            named = {"version": 2, "roles": {role: entry}}
            for block in nobody:
                with self.subTest(role=role, block=block):
                    loaded = self.load(json.dumps(named), json.dumps({"version": 2, old: block}))
                    self.assertEqual(config_mod.validate_loaded(loaded), [])
                    (seat,) = config_v2.seats(loaded).of(role)
                    found = (seat.provider, (seat.model or {}).get("family"), seat.source, seat.layer)
                    self.assertEqual(found, ("codex", "sol", "roles." + role, "global"))
                    self.assertEqual(self.problems(json.dumps({**named, old: block})), [], "in one file")
            # A null effort undoes a value, so this block does name the role.
            cleared = {"model": {"effort": None}}
            with self.subTest(role=role, block=cleared):
                loaded = self.load(json.dumps(named), json.dumps({"version": 2, old: cleared}))
                (seat,) = config_v2.seats(loaded).of(role)
                self.assertNotEqual((seat.model or {}).get("family"), "sol")
                [problem] = self.problems(json.dumps({**named, old: cleared}))
                self.assertIn("name the same role", problem)

    #: Blocks of nothing but nulls, which name nobody.
    NULLS: ClassVar[Tuple[Any, ...]] = (
        None,
        {},
        {"provider": None},
        {"model": None},
        {"provider": None, "model": {"family": None, "version": None}},
    )

    def test_an_entry_that_seats_nobody_leaves_the_old_block(self):
        entry = {"provider": "codex", "model": {"family": "sol"}}
        for old, role in config_keys.ROLE_SPELLINGS:
            global_ = json.dumps({"version": 2, old: entry})
            for nobody in self.NULLS:
                with self.subTest(role=role, entry=nobody):
                    loaded = self.load(global_, json.dumps({"version": 2, "roles": {role: nobody}}))
                    self.assertEqual(config_mod.validate_loaded(loaded), [])
                    (seat,) = config_v2.seats(loaded).of(role)
                    found = (seat.provider, (seat.model or {}).get("family"), seat.layer)
                    self.assertEqual(found, ("codex", "sol", "global"))
            with self.subTest("a null effort stays", role=role):
                cleared = {"model": {"effort": None}}
                loaded = self.load(global_, json.dumps({"version": 2, "roles": {role: cleared}}))
                self.assertEqual(loaded.project_layer["roles"], {role: cleared})
        with self.subTest("a role with no block of its own"):
            self.assertEqual(self.problems('{"version": 2, "roles": {"questioner": {"provider": null}}}'), [])
        with self.subTest("an unknown role is still refused"):
            [problem] = self.problems('{"version": 2, "roles": {"archtect": {"provider": null}}}')
            self.assertIn("unknown role 'archtect'", problem)

    def test_a_block_that_seats_nobody_keeps_the_fit(self):
        self.fake_clis(codex=True)
        fitted = self.load("version: 2\n")
        for role in config_mod.KNOWN_ROLES:
            self.assertEqual(fitted.data[role]["provider"], "codex")
            for nobody in self.NULLS:
                text = json.dumps({"version": 2, role: nobody})
                for file, layers in (("global", (text, "")), ("project", ("version: 2\n", text))):
                    with self.subTest(role=role, block=nobody, file=file):
                        loaded = self.load(*layers)
                        self.assertEqual(loaded.data, fitted.data)
                        self.assertEqual(loaded.preset_notes, fitted.preset_notes)

    def test_the_projects_spelling_meets_the_rules_for_a_project_file(self):
        """It is refused, not passed over for the global entry it displaced."""
        named = "version: 2\nroles:\n  implementer:\n    provider: codex\n"
        loose = "version: 2\nimplementer:\n  provider: codex\n  options:\n    args: [--x]\n"
        view = config_v2.seats(self.load(named, loose))
        self.assertEqual([seat.source for seat in view.of("implementer")], ["implementer"])
        self.assertIn(("implementer", "implementer"), view.refused)
        self.assertTrue(any("is set in the project config" in line for line in view.problems), view.problems)


class TestTheCommands(CliCase):
    """What ``start`` and ``doctor`` make of the files."""

    def said(self, project: str = "", **blocks: Any) -> Tuple[List[str], List[str]]:
        """The setting lines of ``start --json`` and of ``doctor`` under these files."""
        self.configure(**blocks)
        path = os.path.join(self.project, ".dev-orchestra.yaml")
        if project:
            ws.write_text(path, project)
        elif os.path.exists(path):
            os.remove(path)
        self.runs = getattr(self, "runs", 0) + 1
        started = run_cli(
            "start", "--request", self.request_file, "--workflow", "run-%d" % self.runs, "--json"
        )
        self.assertEqual(started[0], 0, started)
        warnings = json.loads(started[1])["warnings"]
        for line in warnings:
            self.assertIn("warning: " + line, started[2])
        return warnings, self.doctors_notes(0)

    def test_an_invalid_file_is_refused_with_every_problem(self):
        self.configure(review={"max_findings": -1})
        ws.write_text(
            os.path.join(self.project, ".dev-orchestra.yaml"), "review:\n  code:\n    max_iterations: 0\n"
        )
        err = self.refused_untouched(2, "start", "--request", self.request_file)
        for key in ("review.code.max_iterations", "review.max_findings"):
            self.assertIn("  - %s: must be" % key, err)

    def test_a_refused_configuration_still_gives_its_warnings(self):
        refused: Tuple[Dict[str, Any], ...] = (
            {"review": {"max_findings": -1}},
            {"nope": 1},
        )
        for blocks in refused:
            with self.subTest(blocks=blocks):
                self.configure(**blocks)
                ws.write_text(
                    os.path.join(self.project, ".dev-orchestra.yaml"),
                    "review:\n  design:\n    max_iterations: 1\ntests:\n  guard: false\n",
                )
                err = self.refused_untouched(2, "start", "--request", self.request_file)
                self.assertIn("warning: review.design.max_iterations", err)
                self.assertIn("warning: tests.guard", err)
                self.assertEqual(
                    [line for line in err.splitlines() if line.startswith("warning: ")],
                    ["warning: " + line for line in self.doctors_notes(1)],
                )

    def doctors_notes(self, code: int) -> List[str]:
        """The notes ``doctor --json``, which exits ``code``, gives of the configuration."""
        checked = run_cli("doctor", "--json")
        self.assertEqual(checked[0], code, checked)
        lines = json.loads(checked[1])["checks"]
        return [line["text"] for line in lines if (line["check"], line["level"]) == ("config", "note")]

    def test_start_gives_every_warning_doctor_does(self):
        """A setting only the global file may make included, whichever key it is."""
        project = (
            "version: 2\ntests:\n  guard: false\nfix:\n"
            "  keep_rejected_content: true\nreview:\n  max_findings: 1\n"
        )
        started, checked = self.said(project)
        self.assertEqual([line for line in started if line in checked], checked)
        for key in ("tests.guard:", "fix.keep_rejected_content:", "review.max_findings:"):
            with self.subTest(key=key):
                self.assertEqual(len([line for line in started if line.startswith(key)]), 1, started)

    def test_a_project_false_warns_and_a_global_one_does_not(self):
        off = "version: 2\nreview:\n  design:\n    enabled: false\n"
        for lines in self.said(off):
            self.assertEqual(len([line for line in lines if "turns it off from on" in line]), 1, lines)
        for lines in self.said(review={"design": {"enabled": False}}):
            self.assertFalse([line for line in lines if "review.design.enabled" in line], lines)


if __name__ == "__main__":
    unittest.main()
