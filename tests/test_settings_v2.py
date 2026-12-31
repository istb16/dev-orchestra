"""How the two configuration files are loaded, checked and merged in 2.0 (#470)."""

from __future__ import annotations

import itertools
import json
import os
import unittest
from typing import Any, Callable, ClassVar, Dict, List, Sequence, Tuple
from unittest import mock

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

#: This repository's own file, written for 1.x; its instructions are shortened.
REPOSITORY = """\
version: 1
reviewers_extra:
  - id: codex-security
    provider: codex
    model:
      family: recommended-coding
      version: latest
    role: security
    when: high-risk
  - id: claude-architecture
    provider: claude
    model:
      family: fable
      version: latest
    role: architecture
    when: high-risk
optimization:
  extra_high_risk_paths:
    - "*/providers/*"
    - "*/config_policy.py"
  low_risk_max_files: 8
  low_risk_max_lines: 300
review:
  exclude:
    - "*.lock"
    - "docs/ja/*"
  design:
    enabled: false
    reviewers_extra:
      - id: codex-general
        provider: codex
        model:
          family: recommended-coding
          version: latest
        role: general
        when: high-risk
      - id: claude-architecture
        provider: claude
        model:
          family: fable
          version: latest
        role: architecture
        when: high-risk
architect:
  model:
    family: opus
implementation:
  unit_tests: after_merge
instructions:
  implementer: "Run each command on its own."
  review_fixer: "Run each command on its own."
  orchestrator: "Run the tests yourself."
"""

#: A 1.x global file that seats the session and has a lighter tier for small work.
TIERED = """\
version: 1
orchestrator:
  provider: claude
  model:
    family: opus
    version: latest
implementer:
  provider: claude
  model:
    family: opus
    version: latest
  model_tiers:
    light:
      model:
        family: sonnet
        version: latest
optimization:
  auto_tier: true
"""

#: Every preset's cast on each machine under ``gates.level: B``: the seats with their prices, the bench's
#: and the estimate. These casts and the ones below were recorded before the loading became strict.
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

#: ``REPOSITORY`` over ``SHORT``, on both CLIs.
OF_REPOSITORY = """\
questions: claude/opus 0.83
design: claude/opus 1.11
design_review: codex/recommended-coding (correctness) 1.0, claude/fable (architecture) 2.94
implement: claude/opus 1.83
review: codex/sol high (correctness) 0.36, claude/opus (callers) 3.14, claude/sonnet (tests) 0.67
fix: claude/opus 2.42
fix_check: claude/sonnet 0.26
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet 0.1
bench design_review: claude/sonnet: security tests data performance docs
bench review: claude/fable: architecture
bench review: claude/sonnet: security
bench review: claude/opus: docs data performance refactoring
estimate: 10.92
"""

#: ``TIERED`` alone, on both CLIs.
OF_TIERED = """\
questions: claude/opus 0.83
design: claude/opus 1.11
design_review: codex/sol high (correctness) 0.35, claude/sonnet (architecture) 0.4
implement: claude/opus 1.83
review: codex/sol high (correctness) 0.36, claude/opus (callers) 3.14, claude/sonnet (tests) 0.67
fix: claude/opus 2.42
fix_check: claude/opus 0.64
bench judge: claude/sonnet 0.1
bench approver: claude/sonnet 0.1
bench design_review: claude/sonnet: security tests data performance docs
bench review: claude/opus: architecture docs data performance refactoring
bench review: claude/sonnet: security
estimate: 12.05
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

    def test_an_old_files_cast_is_unchanged(self):
        with self.subTest("this repository's"):
            self.assertEqual(self.shown("both", SHORT, REPOSITORY), OF_REPOSITORY)
        with self.subTest("with an orchestrator and a tier"):
            self.assertEqual(self.shown("both", TIERED), OF_TIERED)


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
        """The setting warnings of files that hold no problem."""
        loaded = self.load(global_, project)
        self.assertEqual(config_mod.validate_loaded(loaded), [])
        return config_policy.setting_warnings(loaded)


class TestLoading(LoadCase):
    def test_the_short_file_loads(self):
        self.assertEqual(self.warnings(SHORT), [])
        self.assertEqual(config_policy.project_ignored_warnings(self.load(SHORT)), [])

    def test_this_repositorys_file_only_warns(self):
        warnings = self.warnings(SHORT, REPOSITORY)
        self.assertTrue(any(line.startswith("review.design.enabled: ") for line in warnings), warnings)
        self.assertFalse([line for line in warnings if "_paths" in line], "a list only adds")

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
        # ``validate`` blames a file for what it wrote, not for a name the tool gave it.
        moved = {"version": 1, "roles": {"architect": {"provider": "claude"}}}
        written = {"version": 1, "architect": {"provider": "claude"}}
        for layer, found in ((written, []), (moved, ["roles: needs version: 2 in the global file"])):
            with self.subTest(written=layer):
                problems = config_mod.validate(
                    config_mod.default_config(), global_layer=moved, written_layers={"global": layer}
                )
                self.assertEqual([line.partition(",")[0] for line in problems], found)

    def test_the_defaults_validate(self):
        for version in (1, 2):
            data = {**config_mod.default_config(), "version": version}
            with self.subTest(version=version):
                self.assertEqual(config_mod.validate(data), [])
                self.assertEqual(config_mod.validate(data, project_layer={}, global_layer={}), [])
        self.assertEqual(self.problems(), [])

    def test_a_layer_is_kept_as_written_and_as_read(self):
        loaded = self.load("version: 1\nreview:\n  max_review_iterations: 3\n")
        self.assertEqual(loaded.global_written, {"version": 1, "review": {"max_review_iterations": 3}})
        self.assertEqual(loaded.global_layer, {"version": 1, "review": {"code": {"max_iterations": 3}}})
        self.assertEqual(loaded.layer_of("review.code.max_iterations"), "global")

    def test_a_removed_key_is_left_out_and_said(self):
        """The mechanism, on two rows of its own: one plain key and one of a reviewer entry."""
        rows = (("optimization.gone", "it did nothing"), ("reviewers[].gone", "every seat runs"))
        text = (
            "version: 1\noptimization:\n  gone: [1]\n  extra_security_paths: []\n"
            "reviewers:\n  - id: a\n    provider: claude\n  - id: b\n    provider: claude\n    gone: 3\n"
        )
        with mock.patch.object(config_keys, "REMOVED_KEYS", rows):
            loaded = self.load(text)
            self.assertEqual(loaded.global_layer["optimization"], {"extra_security_paths": []})
            self.assertEqual(loaded.reviewers()[1], {"id": "b", "provider": "claude"})
            self.assertEqual(loaded.global_written["reviewers"][1]["gone"], 3)
            self.assertEqual(
                self.warnings(text),
                [
                    "optimization.gone in the global file: removed, ignored -- it did nothing",
                    "reviewers[1].gone in the global file: removed, ignored -- every seat runs",
                ],
            )

    def test_removed_keys_never_refuse(self):
        """Every row, in either file and with any value: no problem, one warning and no trace in the data."""
        seat = {"id": "a", "provider": "claude"}
        for key, why in config_keys.REMOVED_KEYS:
            *parents, last = key.split(".")
            # A removed key under ``roles:`` does not ask for version 2 either.
            versions = (1, 2) if parents[:1] == ["roles"] else (1,)
            values: Tuple[Any, ...] = (None, True, -1, "x", [], [3], {}, {"x": [1]})
            for version, value in itertools.product(versions, values):
                block: Any = {last: value}
                for part in reversed(parents):
                    name = part.removesuffix("[]")
                    block = {name: block if name == part else [{**seat, **block}]}
                text = json.dumps({"version": version, **block})
                named = key.replace("[]", "[0]")
                for name, layers in (("global", (text, "")), ("project", ("", text))):
                    with self.subTest(key=key, value=value, version=version, file=name):
                        loaded = self.load(*layers)
                        self.assertEqual(config_mod.validate_loaded(loaded), [])
                        said = [line for line in config_policy.setting_warnings(loaded) if last in line]
                        self.assertEqual(
                            said, ["%s in the %s file: removed, ignored -- %s" % (named, name, why)]
                        )
                        self.assertNotIn('"%s"' % last, json.dumps(loaded.data))

    def test_zero_rounds_are_refused(self):
        for panel, message in (("code", "a positive integer"), ("design", "a positive integer or null")):
            text = "version: 2\nreview:\n  %s:\n    max_iterations: %d\n"
            with self.subTest(panel=panel):
                expected = "review.%s.max_iterations: must be %s" % (panel, message)
                self.assertEqual(self.problems(text % (panel, 0)), [expected])
                self.assertEqual(self.problems(text % (panel, 1)), [])

    def test_budgets_unknown_key_warns(self):
        [line] = self.warnings("version: 2\nbudgets:\n  implementor: 3\n")
        self.assertEqual(
            line,
            "budgets.implementor in the global file: unknown key, ignored "
            "(did you mean budgets.implementer?)",
        )
        known = {"budgets": dict.fromkeys(ledger.DEFAULT_BUDGETS, 1)}
        self.assertEqual(config_mod.unknown_keys(known), [], "every budget the ledger reads is known")

    def test_pattern_lists_give_no_loosening_notice(self):
        for name in ("high_risk", "security", "architecture"):
            for key in (name + "_paths", "extra_%s_paths" % name):
                with self.subTest(key=key):
                    text = "version: 2\noptimization:\n  %s: %s\n"
                    self.assertEqual(self.warnings(text % (key, '["billing/*"]'), text % (key, "[]")), [])


class TestOldNames(LoadCase):
    """The keys that moved: read as before, with one warning that names the new key."""

    def value(self, key: str, global_: str = "", project: str = "") -> Any:
        loaded = self.load(global_, project)
        self.assertEqual(config_mod.validate_loaded(loaded), [])
        return config_mod.get_path(loaded.data, key)

    def test_old_names_still_work(self):
        cap, wait = "review.max_findings", "progress.wait_seconds"
        for key, value, new, expected in (
            ("optimization.level", "aggressive", cap, 4),
            ("optimization.level", "balanced", cap, 6),
            ("optimization.level", "quality", cap, 10),
            ("optimization.level", "nonsense", cap, 6),
            ("progress.interval_seconds", "60", wait, 60),
            ("progress.interval_seconds", "3600", wait, 570),
            ("progress.updates", "false", wait, 540),
        ):
            block, name = key.split(".")
            for version in ("", "version: 1\n", "version: 2\n"):
                text = "%s%s:\n  %s: %s\n" % (version, block, name, value)
                for file, layers in (("global", (text, "")), ("project", ("", text))):
                    with self.subTest(key=key, value=value, version=version, file=file):
                        self.assertEqual(self.value(new, *layers), expected)
                        said = [line for line in self.warnings(*layers) if line.startswith(key)]
                        self.assertEqual(
                            said,
                            [
                                "%s in the %s file: now %s; still read -- write %s: %d in that file instead"
                                % (key, file, new, new, expected)
                            ],
                        )
        for key, value in (("updates", "true"), ("updates", "auto"), ("interval_seconds", "5")):
            with self.subTest("says nothing", key=key, value=value):
                text = "progress:\n  %s: %s\n" % (key, value)
                self.assertEqual(self.value(wait, text), 180)
                self.assertEqual(
                    self.warnings(text),
                    [
                        "progress.%s in the global file: now progress.wait_seconds; it changes nothing "
                        "here -- remove it" % key
                    ],
                )

    def test_old_progress_keys_across_two_files(self):
        off, interval = "progress:\n  updates: false\n", "progress:\n  interval_seconds: 30\n"
        wait = "progress:\n  wait_seconds: 90\n"
        key = "progress.wait_seconds"
        self.assertEqual(self.value(key, off, interval), 540)
        self.assertEqual(
            self.warnings(off, interval),
            [
                "progress.updates in the global file: now progress.wait_seconds; still read -- write "
                "progress.wait_seconds: 540 in that file instead",
                "progress.interval_seconds in the project file: now progress.wait_seconds; ignored -- "
                "progress.updates in the global file decides it",
            ],
        )
        self.assertEqual(self.value(key, interval, "progress:\n  updates: true\n"), 30)
        for old in (off, interval):
            with self.subTest(old=old):
                self.assertEqual(self.value(key, wait, old), 90)
                self.assertEqual(self.value(key, old, wait), 90)
                [line] = self.warnings(old, wait)
                self.assertIn("ignored -- progress.wait_seconds is set in the project file", line)

    def test_an_explicit_max_findings_beats_an_old_level(self):
        key = "review.max_findings"
        cap, level = "review:\n  max_findings: 8\n", "optimization:\n  level: quality\n"
        for name, layers in (
            ("both in the global file", (cap + level, "")),
            ("both in the project file", ("", cap + level)),
            ("the level in the project file", (cap, level)),
            ("the level in the global file", (level, cap)),
        ):
            with self.subTest(name):
                self.assertEqual(self.value(key, *layers), 8)
                [line] = [line for line in self.warnings(*layers) if line.startswith("optimization.level")]
                self.assertIn("ignored -- review.max_findings is set in the", line)
        with self.subTest("a level beats the preset's cap"):
            self.assertEqual(self.value(key, "preset: fast\n"), 4)
            self.assertEqual(self.value(key, "preset: fast\n" + level), 10)
            self.assertEqual(self.value(key, "preset: fast\n", level), 10)

    def test_the_projects_old_key_beats_the_global_one(self):
        for old, new, theirs, ours, expected in (
            ("optimization.level", "review.max_findings", "quality", "aggressive", 4),
            ("progress.interval_seconds", "progress.wait_seconds", "60", "30", 30),
        ):
            block, name = old.split(".")
            global_, project = ("%s:\n  %s: %s\n" % (block, name, value) for value in (theirs, ours))
            with self.subTest(key=old):
                self.assertEqual(self.value(new, global_, project), expected)
                self.assertEqual(
                    [line for line in self.warnings(global_, project) if line.startswith(old)],
                    [
                        "%s in the global file: now %s; ignored -- %s in the project file decides it"
                        % (old, new, old),
                        "%s in the project file: now %s; still read -- write %s: %d in that file instead"
                        % (old, new, new, expected),
                    ],
                )

    def fix_checker(self, global_: str = "", project: str = "") -> config_v2.Seat:
        (seat,) = config_v2.seats(self.load(global_, project)).of("fix_checker")
        return seat

    def test_old_orchestrator_loads_at_any_version(self):
        block = "orchestrator:\n  provider: codex\n  model:\n    family: sol\n"
        for version in ("", "version: 1\n", "version: 2\n"):
            for file, layers in (("global", (version + block, "")), ("project", ("", version + block))):
                with self.subTest(version=version, file=file):
                    self.write_layers(*layers)
                    config_mod.load(self.project)  # refuses nothing
                    seat = self.fix_checker(*layers)
                    found = (seat.provider, (seat.model or {}).get("family"), seat.source, seat.layer)
                    self.assertEqual(found, ("codex", "sol", "roles.fix_checker", file))
                    [line] = [line for line in self.warnings(*layers) if line.startswith("orchestrator")]
                    self.assertEqual(
                        line,
                        "orchestrator in the %s file: now roles.fix_checker; provider and model are still "
                        "read -- write roles.fix_checker in that file instead (it needs version: 2)" % file,
                    )

    def test_the_old_blocks_options_are_kept_and_said(self):
        block = 'orchestrator:\n  provider: claude\n  options:\n    args: ["--add-dir", "../docs"]\n'
        self.assertEqual(self.fix_checker(block).options, {"args": ["--add-dir", "../docs"]})
        self.assertEqual(
            self.warnings(block),
            [
                "orchestrator in the global file: now roles.fix_checker; provider and model are still read. "
                "Its options still reach the fix checker, but roles.fix_checker takes none: keep this block "
                "to keep them."
            ],
        )
        with self.subTest("not for an entry of the new name"):
            named = "version: 2\nroles:\n  fix_checker:\n    provider: claude\n"
            self.assertEqual(self.fix_checker(block, named).options, {})
            [line] = self.warnings(block, named)
            self.assertIn("ignored -- the project file sets that", line)

    def test_a_project_files_orchestrator_args_are_refused(self):
        block = 'orchestrator:\n  provider: claude\n  options:\n    args: ["--add-dir", "../docs"]\n'
        with self.subTest(file="project"):
            view = config_v2.seats(self.load("", block))
            self.assertIn(("fix_checker", "roles.fix_checker"), view.refused)
            self.assertTrue(
                any("options.args is set in the project config" in line for line in view.problems),
                view.problems,
            )
        with self.subTest(file="global"):
            view = config_v2.seats(self.load(block))
            self.assertEqual(view.problems, ())
        with self.subTest("the adapter still checks them"):
            [problem] = self.problems("orchestrator:\n  provider: claude\n  options:\n    args: 3\n")
            self.assertTrue(problem.startswith("orchestrator: options.args"), problem)

    def test_fix_checker_with_only_a_provider(self):
        for name, text in (
            ("the new name", "version: 2\nroles:\n  fix_checker:\n    provider: codex\n"),
            ("the old one", "version: 2\norchestrator:\n  provider: codex\n"),
        ):
            for file, layers in (("global", (text, "")), ("project", ("", text))):
                with self.subTest(name, file=file):
                    self.assertEqual(self.problems(*layers), [])
                    seat = self.fix_checker(*layers)
                    self.assertEqual(seat.provider, "codex")
                    self.assertNotIn("family", seat.model or {}, "a Claude family on another provider")

    #: A file that writes the fix checker's entry, in each spelling.
    SPELLED: ClassVar[Dict[str, Callable[[Dict[str, Any]], str]]] = {
        "roles.fix_checker": lambda entry: json.dumps({"version": 2, "roles": {"fix_checker": entry}}),
        "orchestrator": lambda entry: json.dumps({"version": 2, "orchestrator": entry}),
    }

    def test_a_project_provider_takes_no_model_of_the_global_one(self):
        codex = {"provider": "codex", "model": {"family": "sol", "version": "latest", "effort": "high"}}
        opus = {"model": {"family": "opus"}}
        for (theirs, global_), (ours, project) in itertools.product(self.SPELLED.items(), repeat=2):
            with self.subTest("another provider", global_=theirs, project=ours):
                layers = (global_(codex), project({"provider": "claude"}))
                self.assertEqual(self.problems(*layers), [])
                seat = self.fix_checker(*layers)
                self.assertEqual((seat.provider, seat.model or {}, seat.layer), ("claude", {}, "project"))
            if theirs != ours:
                continue
            for name, entry, provider, family in (
                ("the same provider", {"provider": "claude", **opus}, "claude", "opus"),
                ("the default's provider", opus, "claude", "opus"),
                ("not the default's provider", opus, "codex", None),
            ):
                with self.subTest(name, spelling=ours):
                    seat = self.fix_checker(global_(entry), project({"provider": provider}))
                    self.assertEqual((seat.provider, (seat.model or {}).get("family")), (provider, family))
        # Only the 1.x block holds options, so both files write that one.
        block = self.SPELLED["orchestrator"]
        sandbox, args = {"sandbox": "read-only"}, {"args": ["--add-dir", "../docs"]}
        for name, theirs, ours, left in (
            ("another provider", {"provider": "codex", "options": sandbox}, {"provider": "claude"}, {}),
            ("not the default's provider", {"options": args}, {"provider": "codex"}, {}),
            (
                "another provider, with options of its own",
                {"provider": "codex", "options": sandbox},
                {"provider": "claude", "options": {"idle_timeout": 60}},
                {"idle_timeout": 60},
            ),
            ("the same provider", {"provider": "claude", "options": args}, {"provider": "claude"}, args),
            ("the default's provider", {"options": args}, {"provider": "claude"}, args),
        ):
            with self.subTest("options: " + name):
                layers = (block(theirs), block(ours))
                self.assertEqual(self.problems(*layers), [])
                self.assertEqual(self.fix_checker(*layers).options, left)
                said = [
                    line for line in self.warnings(*layers) if line.startswith("orchestrator in the glob")
                ]
                dropped = "ignored -- the project file names another provider"
                self.assertEqual([dropped in line for line in said], [left != args], said)

    def test_the_other_spelling_is_displaced_whole(self):
        """Even on the same provider, where a merge would keep the global entry's model."""
        names = tuple(self.SPELLED)
        for theirs, ours in (names, names[::-1]):
            for provider in ("codex", "claude"):
                with self.subTest(global_=theirs, project=ours, provider=provider):
                    seat = self.fix_checker(
                        self.SPELLED[theirs]({"provider": "claude", "model": {"family": "opus"}}),
                        self.SPELLED[ours]({"provider": provider}),
                    )
                    self.assertEqual(seat.provider, provider)
                    self.assertNotIn("family", seat.model or {})

    def test_a_block_without_a_provider_is_not_fitted(self):
        """Its options, or its model, were written for the default's provider, not the one installed."""
        self.fake_clis(codex=True)
        blocks: Tuple[Dict[str, Any], ...] = (
            {"options": {"args": ["--add-dir", "../docs"]}},
            {"model": {"family": "opus"}},
        )
        for block in blocks:
            text = json.dumps({"version": 1, "orchestrator": block})
            for file, layers in (("global", (text, "")), ("project", ("", text))):
                with self.subTest(block=block, file=file):
                    loaded = self.load(*layers)
                    provider = config_mod.get_path(loaded.data, "roles.fix_checker.provider")
                    self.assertEqual(provider, "claude")
                    self.assertIn(
                        "roles.fix_checker is set by the %s file and was not fitted" % file,
                        loaded.preset_notes,
                    )

    def test_options_of_both_files_keep_their_file(self):
        def block(**options: Any) -> str:
            return json.dumps({"version": 1, "orchestrator": {"options": options}})

        theirs, ours = ["--add-dir", "../docs"], ["--add-dir", "../other"]
        with self.subTest("global args beside another key of the project's"):
            loaded = self.load(block(args=theirs), block(idle_timeout=60))
            self.assertEqual(loaded.fix_checker_options.layers, {"args": "global", "idle_timeout": "project"})
            view = config_v2.seats(loaded)
            self.assertEqual(view.problems, ())
            (seat,) = view.of("fix_checker")
            self.assertEqual(seat.options, {"args": theirs, "idle_timeout": 60})
        with self.subTest("project args over global ones"):
            view = config_v2.seats(self.load(block(args=theirs), block(args=ours)))
            self.assertIn(("fix_checker", "roles.fix_checker"), view.refused)
            (seat,) = view.of("fix_checker")
            self.assertEqual(seat.options, {"args": ours})

    def test_an_old_block_that_is_no_mapping_is_refused(self):
        text = "orchestrator: claude\n"
        for file, layers in (("global", (text, "")), ("project", ("", text))):
            with self.subTest(file=file):
                self.assertEqual(
                    self.problems(*layers), ["roles.fix_checker: must be a mapping with provider and model"]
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
            ("orchestrator", "fix_checker"),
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
            ("orchestrator", "fix_checker"),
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
                    if role == "fix_checker":  # read under its one name, whichever a file wrote
                        source = "roles.fix_checker"
                    self.assertEqual(found, ("codex", "sol", source, "project"))

    def test_a_block_that_seats_nobody_displaces_nothing(self):
        entry = {"provider": "codex", "model": {"family": "sol"}}
        nobody: Tuple[Any, ...] = (
            None,
            {},
            {"model_tiers": {"light": {"model": {"family": "sonnet"}}}},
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

    def test_global_require_approval_still_refuses(self):
        self.configure(design={"require_approval": True})
        err = self.refused_untouched(2, "start", "--request", self.request_file)
        self.assertIn("design.require_approval was removed", err)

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
            {"design": {"require_approval": True}},
        )
        for blocks in refused:
            with self.subTest(blocks=blocks):
                self.configure(reviewer=[], **blocks)
                ws.write_text(
                    os.path.join(self.project, ".dev-orchestra.yaml"),
                    "review:\n  start_before_tests: true\ntests:\n  guard: false\n",
                )
                err = self.refused_untouched(2, "start", "--request", self.request_file)
                self.assertIn("warning: reviewer in the global file: unknown key, ignored", err)
                self.assertIn("warning: review.start_before_tests in the project file: removed", err)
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
            "version: 2\ntests:\n  guard: false\ndesign:\n  require_approval: true\nfix:\n"
            "  keep_rejected_content: true\nreveiw: 1\n"
        )
        started, checked = self.said(project)
        self.assertEqual([line for line in started if line in checked], checked)
        for key in ("tests.guard:", "design.require_approval ", "fix.keep_rejected_content:", "reveiw "):
            with self.subTest(key=key):
                self.assertEqual(len([line for line in started if line.startswith(key)]), 1, started)

    def test_auto_design_review_warns(self):
        line = "review.design.enabled in the global file: auto reads as true -- write true"
        for lines in self.said(review={"design": {"enabled": "auto"}}):
            self.assertIn(line, lines)

    def test_a_project_false_warns_and_a_global_one_does_not(self):
        off = "version: 2\nreview:\n  design:\n    enabled: false\n"
        for lines in self.said(off):
            self.assertEqual(len([line for line in lines if "turns it off from on" in line]), 1, lines)
        for lines in self.said(review={"design": {"enabled": False}}):
            self.assertFalse([line for line in lines if "review.design.enabled" in line], lines)

    def test_this_repositorys_file_starts(self):
        """Its architect is seated on the mock: no other CLI is installed here."""
        seated = REPOSITORY.replace("architect:\n  model:", "architect:\n  provider: mock\n  model:")
        self.assertNotEqual(seated, REPOSITORY)
        for lines in self.said(seated):
            self.assertTrue(any(line.startswith("review.design.enabled: ") for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
