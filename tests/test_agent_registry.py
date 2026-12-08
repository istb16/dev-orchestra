"""``agent_registry``: every seat as an agent, and its id (#439)."""

from __future__ import annotations

import os
import unittest

from helpers import IsolatedCase, present

from orchestrator import agent_registry as registry
from orchestrator import config as config_mod


def mock_seat(reviewer_id=None, **fields):
    seat = {"provider": "mock", "model": {"family": "small", "version": "latest"}, "role": "general"}
    if reviewer_id is not None:
        seat["id"] = reviewer_id
    seat.update(fields)
    return seat


class RegistryCase(IsolatedCase):
    def write_global(self, **changes):
        data = config_mod.default_config()
        data.update(changes)
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")

    def write_project(self, data):
        config_mod.write_config_file(os.path.join(self.project, ".dev-orchestra.yaml"), data, "project")

    def agents(self):
        return registry.agents(config_mod.load(validate_result=False))

    def by_id(self):
        return {agent.id: agent for agent in self.agents()}

    def ids(self):
        return [agent.id for agent in self.agents()]


class TestSeats(RegistryCase):
    def test_the_defaults(self):
        self.write_global()
        found = self.agents()
        roles = [agent.id for agent in found if agent.kind == registry.ROLE]
        self.assertEqual(
            roles, ["role:orchestrator", "role:architect", "role:implementer", "role:review_fixer"]
        )
        code = [agent.id for agent in found if agent.kind == registry.CODE_REVIEWER]
        self.assertEqual(
            code,
            [
                "code-reviewer:claude-general",
                "code-reviewer:codex-general",
                "code-reviewer:claude-security",
                "code-reviewer:claude-test",
            ],
        )
        for agent in found:
            if agent.kind == registry.CODE_REVIEWER:
                self.assertIs(agent.from_code_panel, False)
        design = [agent for agent in found if agent.kind == registry.DESIGN_REVIEWER]
        self.assertEqual([agent.name for agent in design], [agent.split(":")[1] for agent in code])
        for agent in design:
            self.assertIs(agent.from_code_panel, True)
            self.assertEqual(agent.origin, "global")
        self.assertFalse([agent for agent in found if agent.kind in (registry.TIER, registry.JUDGE)])

    def test_a_tier(self):
        tiers = {"light": {"provider": "mock", "model": {"family": "large", "version": "latest"}}}
        self.write_global(implementer=dict(config_mod.default_config()["implementer"], model_tiers=tiers))
        found = self.by_id()
        tier = found["tier:implementer.light"]
        self.assertEqual(tier.of, "role:implementer")
        self.assertEqual(tier.kind, registry.TIER)
        self.assertEqual((tier.provider, tier.family), ("mock", "large"))
        self.assertEqual(tier.does, "implement")
        candidates = found["role:implementer"].candidates
        self.assertEqual(candidates, (registry.Candidate("tier:implementer.light", "mock", "large"),))
        self.assertIsNone(found["role:implementer"].of)

    def test_a_design_panel_of_its_own(self):
        self.write_global(
            reviewers=[mock_seat("r1")],
            review={"design": {"reviewers": [mock_seat("d1", role="architecture")]}},
        )
        design = [agent for agent in self.agents() if agent.kind == registry.DESIGN_REVIEWER]
        self.assertEqual([agent.id for agent in design], ["design-reviewer:d1"])
        self.assertIs(design[0].from_code_panel, False)
        self.assertEqual(design[0].origin, "global design")
        self.assertEqual(design[0].does, "design review")
        self.assertEqual(design[0].specialty, "architecture")

    def test_judges(self):
        self.write_global()
        self.assertNotIn("judge:risk_judge", self.ids())
        self.assertNotIn("judge:units_judge", self.ids())
        judge = {"provider": "mock", "model": {"family": "small", "version": "latest"}}
        self.write_global(risk_judge=judge, units_judge=judge)
        found = self.by_id()
        self.assertEqual(self.ids()[-2:], ["judge:risk_judge", "judge:units_judge"])
        for key in ("judge:risk_judge", "judge:units_judge"):
            self.assertEqual(found[key].permission, "read-only")
            self.assertEqual(found[key].does, "judge")
            self.assertEqual(found[key].candidates, ())
            self.assertFalse(found[key].instructions.present)

    def test_a_judge_tier_gives_nothing(self):
        tiers = {"light": {"provider": "mock"}}
        self.write_global(risk_judge={"provider": "mock", "model_tiers": tiers})
        found = self.by_id()
        self.assertIn("judge:risk_judge", found)
        self.assertFalse([key for key in found if key.startswith("tier:risk_judge")])
        self.assertEqual(found["judge:risk_judge"].candidates, ())


class TestIds(RegistryCase):
    def code_ids(self, panel):
        self.write_global(reviewers=panel)
        return [agent.id for agent in self.agents() if agent.kind == registry.CODE_REVIEWER]

    def test_agent_id(self):
        self.assertEqual(registry.agent_id(registry.TIER, "implementer.light"), "tier:implementer.light")
        self.assertEqual(registry.agent_id(registry.JUDGE, "units_judge"), "judge:units_judge")

    def test_no_id(self):
        self.assertEqual(
            self.code_ids([mock_seat("a"), mock_seat()]), ["code-reviewer:a", "code-reviewer:#2"]
        )

    def test_a_mapping_id(self):
        self.assertEqual(
            self.code_ids([mock_seat({"token": "s3cr3t"}, instructions="x")]), ["code-reviewer:#1"]
        )
        found = self.agents()
        self.assertNotIn("s3cr3t", repr(found))
        reviewer = next(agent for agent in found if agent.kind == registry.CODE_REVIEWER)
        self.assertEqual([source.role for source in reviewer.instructions.sources], ["reviewers.#1"])

    def test_an_invalid_id(self):
        panel = [mock_seat("a"), mock_seat("b"), mock_seat("claude-general#3")]
        self.assertEqual(self.code_ids(panel), ["code-reviewer:a", "code-reviewer:b", "code-reviewer:#3"])

    def test_an_empty_or_non_string_id(self):
        panel = [mock_seat(""), mock_seat(5), mock_seat(True)]
        self.assertEqual(self.code_ids(panel), ["code-reviewer:#1", "code-reviewer:#2", "code-reviewer:#3"])

    def test_a_repeated_id(self):
        panel = [mock_seat("claude-general"), mock_seat("b"), mock_seat("claude-general")]
        self.assertEqual(
            self.code_ids(panel),
            ["code-reviewer:claude-general", "code-reviewer:b", "code-reviewer:claude-general#3"],
        )

    def test_the_same_id_on_both_panels(self):
        self.write_global(reviewers=[mock_seat("x")], review={"design": {"reviewers": [mock_seat("x")]}})
        reviewers = [agent.id for agent in self.agents() if agent.panel]
        self.assertEqual(reviewers, ["code-reviewer:x", "design-reviewer:x"])

    def test_find_and_close(self):
        self.write_global()
        found = self.agents()
        self.assertEqual(present(registry.find(found, "role:architect")).name, "architect")
        self.assertIsNone(registry.find(found, "architect"))
        self.assertIn("role:architect", registry.close(found, "architect"))
        self.assertIn("code-reviewer:claude-general", registry.close(found, "claude-generl"))


class TestFields(RegistryCase):
    def test_permissions(self):
        tiers = {"light": {"provider": "mock"}}
        data = config_mod.default_config()
        for role in config_mod.KNOWN_ROLES:
            data[role] = dict(data[role], model_tiers=tiers)
        judge = {"provider": "mock"}
        self.write_global(
            **{role: data[role] for role in config_mod.KNOWN_ROLES}, risk_judge=judge, units_judge=judge
        )
        for agent in self.agents():
            writes = agent.block in ("implementer", "review_fixer")
            self.assertEqual(agent.permission, "write" if writes else "read-only", agent.id)
        self.assertIn("tier:implementer.light", self.ids())
        self.assertIn("tier:review_fixer.light", self.ids())

    def test_budgets(self):
        judge = {"provider": "mock"}
        self.write_global(risk_judge=judge, units_judge=judge)
        found = self.by_id()
        self.assertEqual(found["role:architect"].budgets, {"architect": 3, "architect_questions": 3})
        self.assertEqual(found["role:implementer"].budgets, {"implementer": 5})
        self.assertEqual(found["role:review_fixer"].budgets, {"review_fixer": 4})
        self.assertEqual(found["judge:risk_judge"].budgets, {"risk_judge": 4})
        self.assertEqual(found["judge:units_judge"].budgets, {"units_judge": 4})
        self.assertEqual(found["role:orchestrator"].budgets, {})
        self.assertEqual(found["code-reviewer:claude-general"].budgets, {})
        budgets = dict(config_mod.default_config()["budgets"], risk_judge=7)
        self.write_global(risk_judge=judge, budgets=budgets)
        self.assertEqual(self.by_id()["judge:risk_judge"].budgets, {"risk_judge": 7})

    def test_a_tier_shows_its_roles_budgets(self):
        tiers = {"light": {"provider": "mock"}}
        self.write_global(architect=dict(config_mod.default_config()["architect"], model_tiers=tiers))
        self.assertEqual(
            self.by_id()["tier:architect.light"].budgets, {"architect": 3, "architect_questions": 3}
        )

    def test_instructions(self):
        self.write("docs/rules.md", "Follow the rules.\n")
        self.write_global(
            instructions={"implementer": "Inline text.", "reviewers": {"file": "docs/rules.md"}},
            reviewers=[mock_seat("r1", instructions="Seat text.")],
        )
        found = self.by_id()
        implementer = found["role:implementer"].instructions
        self.assertEqual((implementer.present, implementer.chars), (True, len("Inline text.")))
        self.assertEqual(
            [(s.role, s.layer, s.kind) for s in implementer.sources], [("implementer", "global", "inline")]
        )
        reviewer = found["code-reviewer:r1"].instructions
        self.assertTrue(reviewer.present)
        self.assertEqual(reviewer.chars, len("Follow the rules.\n\nSeat text."))
        rows = [(s.role, s.kind, s.path, s.chars) for s in reviewer.sources]
        self.assertEqual(
            rows,
            [
                ("reviewers", "file", "docs/rules.md", len("Follow the rules.")),
                ("reviewers.r1", "inline", "", 10),
            ],
        )
        self.assertFalse(found["role:architect"].instructions.present)
        for agent in found.values():
            self.assertNotIn("Inline text", repr(agent))
            self.assertNotIn("Follow the rules", repr(agent))
            self.assertNotIn("Seat text", repr(agent))

    def test_an_instructions_file_outside_the_repository(self):
        outside = os.path.join(self.tmp, "outside.md")
        text = "x" * 4321
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write(text)
        self.write_global(instructions={"architect": {"file": "../outside.md"}})
        agent = self.by_id()["role:architect"]
        self.assertFalse(agent.instructions.present)
        self.assertEqual(agent.instructions.chars, 0)
        (source,) = agent.instructions.sources
        self.assertEqual((source.chars, source.problem), (0, "outside the repository"))
        self.assertNotIn("4321", repr(agent))

    def test_other_fields(self):
        secret = "k" * 16
        self.write_global(
            reviewers=[
                mock_seat("r1"),
                mock_seat("r2", role="security", when={"paths": ["*secret=%s*" % secret]}),
            ]
        )
        found = self.by_id()
        self.assertEqual(found["role:orchestrator"].does, "orchestrate")
        self.assertEqual(found["role:architect"].does, "design")
        self.assertEqual(found["role:review_fixer"].does, "fix")
        self.assertEqual(found["code-reviewer:r1"].does, "code review")
        self.assertEqual(found["code-reviewer:r1"].specialty, "general")
        self.assertEqual(found["code-reviewer:r2"].specialty, "security")
        self.assertIsNone(found["code-reviewer:r1"].when)
        self.assertEqual(found["code-reviewer:r2"].when, "paths *secret=[redacted]*")
        self.assertIsNone(found["design-reviewer:r2"].when)
        self.assertEqual(tuple(found["role:architect"].timeout), (1800, "global"))
        self.assertEqual(tuple(found["code-reviewer:r1"].timeout), (1800, "global"))
        self.write_global(run={"timeout_seconds": {"architect": 600}})
        self.write_project({"run": {"timeout_seconds": {"implementer": 900}}})
        found = self.by_id()
        self.assertEqual(tuple(found["role:architect"].timeout), (600, "global"))
        self.assertEqual(tuple(found["role:implementer"].timeout), (900, "project"))
        self.assertEqual(tuple(found["role:orchestrator"].timeout), (1800, "default"))

    def test_options_are_names_only(self):
        self.write_global(
            reviewers=[mock_seat("r1", options={"model_reasoning": "SENTINEL-7f3a", "api_key": "v"})]
        )
        agent = self.by_id()["code-reviewer:r1"]
        self.assertEqual(agent.options, ("api_key", "model_reasoning"))
        self.assertNotIn("SENTINEL-7f3a", repr(agent))


class TestBrokenConfig(RegistryCase):
    def test_a_seat_after_a_broken_entry_keeps_its_place(self):
        self.write_global(reviewers=[mock_seat("a"), "x", mock_seat(None, role="security")])
        self.write_project({"reviewers_extra": [mock_seat("p1")]})
        loaded = config_mod.load(validate_result=False)
        found = {agent.id: agent for agent in registry.agents(loaded)}
        third = found["code-reviewer:#3"]
        self.assertEqual((third.position, third.specialty, third.name), (2, "security", "#3"))
        self.assertIs(registry.seat_spec(loaded, third), registry.code_panel(loaded)[2])
        self.assertEqual(registry.seat_spec(loaded, third)["role"], "security")
        self.assertEqual(third.origin, loaded.reviewer_origin(2).label())
        extra = found["code-reviewer:p1"]
        self.assertEqual(extra.position, 3)
        self.assertEqual(extra.origin, "project extra")
        self.assertEqual(extra.origin, loaded.reviewer_origin(3).label())
        self.assertEqual(registry.seat_spec(loaded, extra)["id"], "p1")

    def test_the_rest_are_listed(self):
        tiers = {"light": 3, "heavy": {"provider": "mock"}}
        self.write_global(
            architect=5,
            implementer=dict(config_mod.default_config()["implementer"], model_tiers=tiers),
            reviewers=[mock_seat("r1"), "not a seat", mock_seat("r3")],
            review={"design": {"reviewers": "x"}},
        )
        ids = self.ids()
        self.assertNotIn("role:architect", ids)
        self.assertNotIn("tier:implementer.light", ids)
        self.assertIn("tier:implementer.heavy", ids)
        self.assertIn("role:orchestrator", ids)
        self.assertIn("code-reviewer:r1", ids)
        self.assertIn("code-reviewer:r3", ids)
        self.assertFalse([agent_id for agent_id in ids if agent_id.startswith("design-reviewer:")])


if __name__ == "__main__":
    unittest.main()
