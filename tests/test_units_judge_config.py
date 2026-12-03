"""The ``units_judge`` role block, its budget, deadline, doctor and summary rows (#428)."""

from __future__ import annotations

import unittest
from typing import Any, ClassVar, Dict

from helpers import IsolatedCase

from orchestrator import config as config_mod
from orchestrator import config_policy as policy_mod
from orchestrator import config_validation, doctor, summary
from orchestrator import ledger as ledger_mod

ROLE_YAML = "units_judge:\n  provider: claude\n  model:\n    family: haiku\n    version: latest\n"


class TestUnitsJudgeConfig(IsolatedCase):
    ROLE: ClassVar[Dict[str, Any]] = {"provider": "claude", "model": {"family": "haiku", "version": "latest"}}

    def problems(self, role: Any) -> list:
        data = config_mod.default_config()
        data["units_judge"] = role
        return config_mod.validate(data)

    def test_unset_role_no_spec(self):
        loaded = config_mod.load(self.project)
        self.assertIsNone(loaded.units_judge_spec())
        self.assertNotIn("units_judge", config_mod.default_config())
        self.assertEqual(config_mod.validate(config_mod.default_config()), [])
        # Nothing about the judge is shown when no file sets it.
        self.assertNotIn("Units judge", summary.render_summary(config_mod.default_config()))

    def test_valid_block_validates(self):
        self.assertEqual(self.problems(self.ROLE), [])
        self.write(".dev-orchestra.yaml", "version: 1\n" + ROLE_YAML)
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
            "version: 1\n" + ROLE_YAML + "run:\n  timeout_seconds:\n    units_judge: 90\n",
        )
        loaded = config_mod.load(self.project)
        self.assertEqual(config_mod.run_timeout(loaded, "units_judge"), (90, "project"))
        data = config_mod.default_config()
        data["run"]["timeout_seconds"]["units_judge"] = 0
        refused = ["run.timeout_seconds.units_judge: must be a positive integer"]
        self.assertEqual(config_mod.validate(data), refused)

    def test_summary_lists_role_and_deadline(self):
        data = config_mod.default_config()
        data["units_judge"] = dict(self.ROLE)
        text = summary.render_summary(data)
        self.assertIn("  Units judge\n", text)
        self.assertIn("Units judge: 300s  (run.timeout_seconds.units_judge)", text)

    def test_a_provider_only_the_judge_uses_is_referenced(self):
        data = {"units_judge": {"provider": "judge-cli", "model": {"family": "small"}}}
        self.assertEqual(config_mod.referenced_providers(data), ["judge-cli"])


class TestDoctorUnitsJudge(unittest.TestCase):
    @staticmethod
    def report(status: str) -> Dict[str, Any]:
        enforcement = {"status": status, "detail": "no sandbox", "mechanism": "none"}
        return {"providers": {"mock": {"read_only_enforcement": enforcement}}, "problems": [], "notes": []}

    def test_doctor_units_judge_readonly_line(self):
        key, label = doctor.UNITS_JUDGE_LABEL
        report = self.report("unenforced")
        seat: Dict[str, Any] = {}
        doctor._enforcement_report(label, {"provider": "mock"}, report, seat, False, key=key)
        self.assertEqual(
            report["problems"],
            ["Units judge: read-only is NOT enforced by mock -- no sandbox (refused for this seat)"],
        )
        self.assertTrue(report["problems"][0].endswith(policy_mod.STRICT_SEAT_SUFFIX))
        self.assertEqual(report["notes"], [])
        self.assertEqual(seat["read_only"], "unenforced")
        # Refused enforcement is a problem as for any read-only seat.
        report = self.report("unsupported")
        doctor._enforcement_report(label, {"provider": "mock"}, report, {}, False, key=key)
        self.assertEqual(report["problems"], ["Units judge: read-only runs are refused -- no sandbox"])
        # A seat already refused for coming with the project file is not reported twice.
        report = self.report("unenforced")
        doctor._enforcement_report(label, {"provider": "mock"}, report, {}, True, key=key)
        self.assertEqual(report["problems"], [])
        # Other seats keep warned as a note, the risk judge included.
        risk_key, risk_label = doctor.RISK_JUDGE_LABEL
        report = self.report("unenforced")
        doctor._enforcement_report(risk_label, {"provider": "mock"}, report, {}, False, key=risk_key)
        self.assertEqual(report["problems"], [])
        self.assertEqual(len(report["notes"]), 1)
        self.assertNotIn(policy_mod.STRICT_SEAT_SUFFIX, report["notes"][0])

    def test_doctor_roles_lines_list_the_seat_only_when_set(self):
        entry = {"label": "Units judge", "status": "ok", "provider": "claude", "family": "haiku"}
        report: Dict[str, Any] = {"roles": {"units_judge": entry}, "reviewers": []}
        lines = doctor._roles_lines(report)
        self.assertTrue(any(line.startswith("  Units judge:  claude / haiku") for line in lines), lines)
        lines = doctor._roles_lines({"roles": {}, "reviewers": []})
        self.assertFalse(any("Units judge" in line for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
