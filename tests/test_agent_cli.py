"""``agent list`` and ``agent show``, called directly (#439)."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from types import SimpleNamespace
from typing import Any, ClassVar, Dict, List, Optional, Tuple
from unittest import mock

from helpers import IsolatedCase

from orchestrator import cli_agent, doctor, instructions, providers, summary
from orchestrator import config as config_mod
from orchestrator import config_policy as policy_mod
from orchestrator.providers import (
    Detection,
    ModelCandidate,
    ModelResolutionError,
    Provider,
    ProviderOrigin,
    ResolvedModel,
)

SENTINEL = "SENTINEL-7f3a"
#: Credential-shaped once it follows ``api_key=``.
SECRET = "abcdefghijklmnop1234"
CREDENTIAL = "api_key=" + SECRET

COMMON = {
    "id",
    "name",
    "kind",
    "does",
    "specialty",
    "provider",
    "model",
    "resolved",
    "resolution",
    "candidates",
    "permission",
    "enforcement",
    "timeout",
    "budgets",
    "instructions",
    "options",
}
REVIEWER = {"when", "origin", "from_code_panel"}

#: The calls each fake adapter received, as ``(provider, method)``.
RECORDED: List[Tuple[str, str]] = []

WARN_REPORT = {"status": "unenforced", "detail": "D"}


class FakeProvider(Provider):
    """An adapter that records every query and raises where it is told to."""

    name = "fake"
    display_name = "Fake"
    executable = "fake"
    fallback_models = (ModelCandidate("", "default", "fake default", "builtin-fallback"),)
    fallback_updated = "2026-12-01"
    installed = True
    report: ClassVar[Dict[str, Any]] = {"status": "verified", "mechanism": "m", "detail": "d"}
    raises: Tuple[str, ...] = ()
    resolve_error: Optional[Exception] = None

    def _record(self, method: str) -> None:
        RECORDED.append((self.name, method))
        if method in self.raises:
            raise RuntimeError("boom")

    def detect(self) -> Detection:
        self._record("detect")
        return Detection(self.installed, path=self.executable if self.installed else None, version="1.0")

    def list_models(self) -> List[ModelCandidate]:
        self._record("list_models")
        return list(self.fallback_models)

    def resolve_model(self, spec: Optional[Dict[str, Any]]) -> ResolvedModel:
        self._record("resolve_model")
        if self.resolve_error is not None:
            raise self.resolve_error
        family = str((spec or {}).get("family") or "default")
        return ResolvedModel(self.name, family, "latest", family, "%s-%s" % (self.name, family), "cli")

    def read_only_enforcement(self) -> Dict[str, Any]:
        self._record("read_only_enforcement")
        return dict(self.report)


def fake(name: str, **attributes: Any) -> type:
    """A ``FakeProvider`` named ``name``; ``static=True`` makes its report static."""
    static = attributes.pop("static", False)
    return type("Fake_" + name, (FakeProvider,), {"name": name, "static_enforcement": static, **attributes})


def mock_role(**fields):
    role = {"provider": "mock", "model": {"family": "small", "version": "latest"}}
    role.update(fields)
    return role


def mock_reviewer(reviewer_id, **fields):
    seat = {"id": reviewer_id, "provider": "mock", "role": "general"}
    seat.update(fields)
    return seat


class AgentCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        del RECORDED[:]
        self.registry = mock.patch.dict(providers._REGISTRY)
        self.origins = mock.patch.dict(providers._ORIGINS)
        self.registry.start()
        self.origins.start()
        self.addCleanup(self.registry.stop)
        self.addCleanup(self.origins.stop)

    def install(self, name: str, **attributes: Any) -> type:
        cls = fake(name, **attributes)
        providers._REGISTRY[name] = cls
        providers._ORIGINS[name] = ProviderOrigin("builtin", None, "tests")
        return cls

    def install_failing_factory(self, name: str, exc: Exception) -> None:
        def factory(executable=None):
            raise exc

        providers._REGISTRY[name] = factory
        providers._ORIGINS[name] = ProviderOrigin("builtin", None, "tests")

    def config(self, **changes) -> Dict[str, Any]:
        """Every seat on mock, then ``changes``."""
        data = config_mod.default_config()
        for role in config_mod.KNOWN_ROLES:
            data[role] = mock_role()
        data["reviewers"] = [mock_reviewer("r1")]
        data.update(changes)
        return data

    def write_global(self, **changes):
        config_mod.write_config_file(config_mod.global_config_path(), self.config(**changes), "global")

    def write_project(self, data):
        config_mod.write_config_file(os.path.join(self.project, ".dev-orchestra.yaml"), data, "project")

    def loaded(self):
        return config_mod.load(validate_result=False)

    def call(self, func, **values) -> Tuple[int, str, str]:
        args = argparse.Namespace(cwd=None, fast=False, json=False)
        for key, value in values.items():
            setattr(args, key, value)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = func(args)
        return code, out.getvalue(), err.getvalue()

    def listing(self, fast=False) -> Dict[str, Any]:
        code, out, err = self.call(cli_agent.cmd_agent_list, fast=fast, json=True)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def agents(self, fast=False) -> Dict[str, Dict[str, Any]]:
        return {agent["id"]: agent for agent in self.listing(fast)["agents"]}

    def lines(self, fast=False) -> Dict[str, str]:
        code, out, err = self.call(cli_agent.cmd_agent_list, fast=fast)
        self.assertEqual(code, 0, err)
        return {line.split("  ")[0]: line for line in out.splitlines()}

    def show(self, agent_id, fast=False) -> str:
        code, out, err = self.call(cli_agent.cmd_agent_show, id=agent_id, fast=fast)
        self.assertEqual(code, 0, err)
        return out


class TestFast(AgentCase):
    def test_nothing_is_asked(self):
        self.install("dyn", raises=("detect", "list_models", "resolve_model", "read_only_enforcement"))
        self.write_global(architect=mock_role(provider="dyn"))
        loaded = self.loaded()
        self.assertTrue(loaded.root)
        refuse = mock.Mock(side_effect=AssertionError("a process was started"))
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(cli_agent, "_load_lenient", return_value=loaded))
            for target in (subprocess, "run"), (subprocess, "Popen"), (shutil, "which"):
                stack.enter_context(mock.patch.object(*target, refuse))
            payload = self.listing(fast=True)
            lines = self.lines(fast=True)
            show = self.show("role:architect", fast=True)
        self.assertIs(payload["fast"], True)
        architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
        self.assertEqual(architect["enforcement"]["status"], "not-checked")
        self.assertEqual(architect["enforcement"]["line"], "not checked (--fast)")
        self.assertEqual(architect["resolution"], "not-checked")
        self.assertIsNone(architect["resolved"])
        self.assertTrue(lines["role:architect"].endswith("read-only: not checked (--fast)"))
        self.assertIn("  Model: dyn/small/latest (not-checked)\n", show)
        self.assertEqual(RECORDED, [])
        refuse.assert_not_called()

    def test_an_unknown_provider(self):
        self.write_global(architect=mock_role(provider="nosuch"))
        architect = self.agents(fast=True)["role:architect"]
        self.assertEqual(architect["enforcement"]["status"], "unknown-provider")
        self.assertTrue(self.lines(fast=True)["role:architect"].endswith("read-only: unknown provider"))

    def test_a_factory_that_raises(self):
        exc = RuntimeError("factory down")
        self.install_failing_factory("broken", exc)
        self.write_global(architect=mock_role(provider="broken"))
        payload = self.listing(fast=True)
        architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
        self.assertEqual(architect["enforcement"]["status"], "error")
        self.assertIn(providers.adapter_failure("broken", exc), payload["notes"])

    def test_a_static_report_that_raises(self):
        self.install("staticboom", static=True, raises=("read_only_enforcement",))
        self.write_global(architect=mock_role(provider="staticboom"))
        payload = self.listing(fast=True)
        architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
        self.assertEqual(architect["enforcement"]["status"], "error")
        self.assertEqual(architect["enforcement"]["line"], "adapter error -- RuntimeError: boom")
        self.assertIn(doctor.enforcement_raised("staticboom", "RuntimeError: boom"), payload["notes"])
        code, _, err = self.call(cli_agent.cmd_agent_list, fast=True)
        self.assertEqual(code, 0)
        self.assertIn("note: " + doctor.enforcement_raised("staticboom", "RuntimeError: boom"), err)

    def test_a_static_report_is_read(self):
        self.install("fakewarn", static=True, report=WARN_REPORT)
        self.write_global(architect=mock_role(provider="fakewarn"))
        architect = self.agents(fast=True)["role:architect"]
        self.assertEqual(architect["enforcement"]["line"], doctor.enforcement_line(WARN_REPORT))
        self.assertEqual(architect["resolution"], "not-checked")
        self.assertNotIn(("fakewarn", "resolve_model"), RECORDED)

    def test_a_project_provider_on_a_dynamic_adapter_is_not_judged(self):
        self.install("dynwarn", report=WARN_REPORT)
        self.write_global()
        self.write_project({"architect": mock_role(provider="dynwarn")})
        architect = self.agents(fast=True)["role:architect"]
        self.assertEqual(architect["enforcement"]["status"], "not-checked")
        self.assertEqual(architect["enforcement"]["problems"], [])


class TestLive(AgentCase):
    def test_resolved(self):
        self.install("fakewarn", static=True, report=WARN_REPORT)
        self.write_global(architect=mock_role(provider="fakewarn"))
        payload = self.listing()
        self.assertIs(payload["fast"], False)
        found = {agent["id"]: agent for agent in payload["agents"]}
        self.assertEqual(found["role:architect"]["resolution"], "ok")
        self.assertEqual(found["role:architect"]["resolved"], "fakewarn-small")
        self.assertIn(("fakewarn", "resolve_model"), RECORDED)
        self.assertEqual(found["role:implementer"]["resolution"], "ok")
        self.assertTrue(found["role:implementer"]["resolved"])
        self.assertIn(
            "  Model: fakewarn/small/latest (resolved: fakewarn-small)\n", self.show("role:architect")
        )

    def test_an_unknown_provider(self):
        self.write_global(architect=mock_role(provider="nosuch"))
        payload = self.listing()
        architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
        self.assertEqual(architect["resolution"], "unknown-provider")
        self.assertIn("role:architect: unknown provider 'nosuch'", payload["notes"])

    def test_a_missing_cli(self):
        self.install("absent", installed=False)
        self.write_global(architect=mock_role(provider="absent"))
        payload = self.listing()
        architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
        self.assertEqual(architect["enforcement"]["status"], "cli-missing")
        self.assertEqual(architect["resolution"], "cli-missing")
        self.assertIn("role:architect: absent CLI is not installed", payload["notes"])
        self.assertTrue(self.lines()["role:architect"].endswith("read-only: CLI not installed"))

    def test_a_dynamic_report_that_raises(self):
        self.install("dynboom", raises=("read_only_enforcement",))
        self.write_global(architect=mock_role(provider="dynboom"))
        payload = self.listing()
        architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
        self.assertEqual(architect["enforcement"]["status"], "error")
        self.assertIn(doctor.enforcement_raised("dynboom", "RuntimeError: boom"), payload["notes"])

    def test_a_resolution_error_is_redacted(self):
        self.install("unres", resolve_error=ModelResolutionError(CREDENTIAL))
        self.write_global(architect=mock_role(provider="unres"))
        code, out, err = self.call(cli_agent.cmd_agent_list, json=True)
        self.assertEqual(code, 0, err)
        architect = {agent["id"]: agent for agent in json.loads(out)["agents"]}["role:architect"]
        self.assertEqual(architect["resolution"], "unresolvable-model")
        self.assertIn(("unres", "resolve_model"), RECORDED)
        self.assertNotIn(SECRET, out)
        self.assertIn("[redacted]", out)

    def test_a_project_provider_warned_live_is_refused(self):
        self.install("dynwarn", report=WARN_REPORT)
        self.write_global()
        self.write_project({"architect": mock_role(provider="dynwarn")})
        refusal = policy_mod.project_provider_refusals(self.loaded())["architect"]
        architect = self.agents()["role:architect"]
        self.assertIn(refusal, architect["enforcement"]["problems"])
        self.assertIn(refusal, self.lines()["role:architect"])

    def test_a_tier_and_a_judge_on_a_project_provider_warned_live(self):
        self.install("dynwarn", report=WARN_REPORT)
        self.write_global(risk_judge={"provider": "mock"}, units_judge={"provider": "mock"})
        self.write_project(
            {
                "architect": mock_role(model_tiers={"light": mock_role(provider="dynwarn")}),
                "risk_judge": {"provider": "dynwarn"},
                "units_judge": {"provider": "dynwarn"},
            }
        )
        refusals = policy_mod.project_provider_refusals(self.loaded())
        found = self.agents()
        for agent_id, label in (
            ("tier:architect.light", "architect.model_tiers.light"),
            ("judge:risk_judge", "risk_judge"),
            ("judge:units_judge", "units_judge"),
        ):
            with self.subTest(agent=agent_id):
                self.assertIn(refusals[label], found[agent_id]["enforcement"]["problems"])
        fast = self.agents(fast=True)
        self.assertEqual(fast["judge:risk_judge"]["enforcement"]["problems"], [])

    def test_a_factory_that_raises(self):
        exc = RuntimeError("factory down")
        self.install_failing_factory("broken", exc)
        self.write_global(architect=mock_role(provider="broken"))
        payload = self.listing()
        architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
        self.assertEqual(architect["resolution"], "adapter-error")
        self.assertIsNone(architect["resolved"])
        self.assertEqual(architect["enforcement"]["status"], "error")
        self.assertIn(providers.adapter_failure("broken", exc), payload["notes"])
        self.assertIn("(adapter-error)", self.show("role:architect"))

    def test_a_detect_that_raises(self):
        self.install("detectboom", raises=("detect",))
        self.write_global(architect=mock_role(provider="detectboom"))
        for fast in (True, False):
            with self.subTest(fast=fast):
                payload = self.listing(fast=fast)
                architect = {agent["id"]: agent for agent in payload["agents"]}["role:architect"]
                if fast:
                    # --fast never calls detect(), so a raising detect() is not reached.
                    self.assertEqual(architect["resolution"], "not-checked")
                    self.assertEqual(architect["enforcement"]["status"], "not-checked")
                    self.assertNotIn(("detectboom", "detect"), RECORDED)
                    self.assertEqual(payload["notes"], [])
                    continue
                self.assertEqual(architect["resolution"], "adapter-error")
                self.assertEqual(architect["enforcement"]["status"], "error")
                self.assertEqual(architect["enforcement"]["detail"], "RuntimeError: boom")
                self.assertIn(providers.adapter_failure("detectboom", RuntimeError("boom")), payload["notes"])
                self.assertNotIn(("detectboom", "read_only_enforcement"), RECORDED)

    def test_each_provider_is_asked_once(self):
        self.install("fakewarn", static=True, report=WARN_REPORT)
        self.write_global(
            architect=mock_role(provider="fakewarn"),
            implementer=mock_role(provider="fakewarn"),
            reviewers=[mock_reviewer(name, provider="fakewarn") for name in ("w1", "w2", "w3")],
        )
        payload = self.listing()
        self.assertEqual(RECORDED.count(("fakewarn", "detect")), 1)
        self.assertEqual(RECORDED.count(("fakewarn", "read_only_enforcement")), 1)
        self.assertEqual(len(payload["notes"]), len(set(payload["notes"])))

    def test_a_shared_failing_factory_is_noted_once(self):
        exc = RuntimeError("factory down")
        self.install_failing_factory("broken", exc)
        self.write_global(
            architect=mock_role(provider="broken"),
            implementer=mock_role(provider="broken"),
            review_fixer=mock_role(provider="broken"),
        )
        for fast in (True, False):
            with self.subTest(fast=fast):
                notes = self.listing(fast=fast)["notes"]
                self.assertEqual(notes.count(providers.adapter_failure("broken", exc)), 1)
                self.assertEqual(len(notes), len(set(notes)))


class TestRefusals(AgentCase):
    def setUp(self):
        super().setUp()
        tiers = {"light": mock_role()}
        self.write_global(
            architect=mock_role(model_tiers=tiers),
            review={"design": {"reviewers": [mock_reviewer("d1")]}},
        )
        args = {"options": {"args": ["--x"]}}
        self.write_project(
            {
                "architect": dict(args, model_tiers={"light": dict(args)}),
                "reviewers": [mock_reviewer("r1", **args)],
                "review": {"design": {"reviewers": [mock_reviewer("d1", **args)]}},
            }
        )

    def test_each_seat(self):
        loaded = self.loaded()
        expected = {
            "role:architect": policy_mod.project_raw_arg_refusals(loaded)["architect"],
            "tier:architect.light": policy_mod.project_raw_arg_refusals(loaded)[
                "architect.model_tiers.light"
            ],
            "code-reviewer:r1": policy_mod.reviewer_raw_arg_refusals(loaded)["r1"],
            "design-reviewer:d1": policy_mod.reviewer_raw_arg_refusals(loaded, "design")["d1"],
        }
        for fast in (True, False):
            found = self.agents(fast=fast)
            lines = self.lines(fast=fast)
            for agent_id, message in expected.items():
                with self.subTest(fast=fast, agent=agent_id):
                    self.assertIn(message, found[agent_id]["enforcement"]["problems"])
                    self.assertIn(message, lines[agent_id])

    def test_the_units_judge(self):
        self.write_global(units_judge={"provider": "mock"})
        self.write_project({"units_judge": {"provider": "mock", "options": {"args": ["--x"]}}})
        message = policy_mod.project_raw_arg_refusals(self.loaded())["units_judge"]
        for fast in (True, False):
            with self.subTest(fast=fast):
                self.assertIn(message, self.agents(fast=fast)["judge:units_judge"]["enforcement"]["problems"])
                self.assertIn(message, self.lines(fast=fast)["judge:units_judge"])


class TestSeatRefusals(AgentCase):
    """A reviewer's refusal belongs to its seat, not to its id."""

    def setUp(self):
        super().setUp()
        self.write_global()
        args = {"options": {"args": ["--x"]}}
        self.write_project(
            {
                "reviewers": [
                    mock_reviewer("dup", **args),
                    mock_reviewer("dup"),
                    {"provider": "mock", "role": "general", **args},
                    mock_reviewer({"token": SENTINEL}, **args),
                ]
            }
        )

    def test_each_seat_has_its_own(self):
        for fast in (True, False):
            found = self.agents(fast=fast)
            with self.subTest(fast=fast):
                first = found["code-reviewer:dup"]["enforcement"]["problems"]
                self.assertEqual(len(first), 1)
                self.assertTrue(first[0].startswith("reviewer dup: options.args is set"), first)
                self.assertEqual(found["code-reviewer:dup#2"]["enforcement"]["problems"], [])
                for agent_id, place in (("code-reviewer:#3", 3), ("code-reviewer:#4", 4)):
                    problems = found[agent_id]["enforcement"]["problems"]
                    self.assertEqual(len(problems), 1, agent_id)
                    self.assertTrue(problems[0].startswith("reviewer #%d: options.args is set" % place))
                (copied,) = found["design-reviewer:dup"]["enforcement"]["problems"]
                self.assertTrue(copied.startswith("design reviewer dup: options.args is set"), copied)
                self.assertEqual(found["design-reviewer:dup#2"]["enforcement"]["problems"], [])

    def test_a_hidden_id_is_not_echoed(self):
        for fast in (True, False):
            for as_json in (True, False):
                code, out, err = self.call(cli_agent.cmd_agent_list, fast=fast, json=as_json)
                self.assertEqual(code, 0, err)
                self.assertNotIn(SENTINEL, out + err)
                code, out, err = self.call(
                    cli_agent.cmd_agent_show, id="code-reviewer:#4", fast=fast, json=as_json
                )
                self.assertEqual(code, 0, err)
                self.assertNotIn(SENTINEL, out + err)
                self.assertIn("reviewer #4: options.args is set", out)


class TestDuplicateSecondRefused(AgentCase):
    def test_a_refused_duplicate_placed_second(self):
        self.write_global()
        self.write_project(
            {"reviewers": [mock_reviewer("dup"), mock_reviewer("dup", options={"args": ["--x"]})]}
        )
        for fast in (True, False):
            found = self.agents(fast=fast)
            with self.subTest(fast=fast):
                self.assertEqual(found["code-reviewer:dup"]["enforcement"]["problems"], [])
                self.assertEqual(found["design-reviewer:dup"]["enforcement"]["problems"], [])
                (code,) = found["code-reviewer:dup#2"]["enforcement"]["problems"]
                self.assertTrue(code.startswith("reviewer dup#2: options.args is set"), code)
                (design,) = found["design-reviewer:dup#2"]["enforcement"]["problems"]
                self.assertTrue(design.startswith("design reviewer dup#2: options.args is set"), design)


class TestDesignSeatRefusals(AgentCase):
    def test_a_design_seat_of_its_own_with_a_hidden_id(self):
        self.write_global()
        self.write_project(
            {
                "review": {
                    "design": {"reviewers": [mock_reviewer({"token": SENTINEL}, options={"args": ["--x"]})]}
                }
            }
        )
        for fast in (True, False):
            with self.subTest(fast=fast):
                found = self.agents(fast=fast)
                problems = found["design-reviewer:#1"]["enforcement"]["problems"]
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith("design reviewer #1: options.args is set"), problems)
                code, out, err = self.call(cli_agent.cmd_agent_list, fast=fast, json=True)
                self.assertEqual(code, 0, err)
                self.assertNotIn(SENTINEL, out + err)


class TestSafeRefusal(unittest.TestCase):
    def test_only_the_leading_display_is_replaced(self):
        agent = SimpleNamespace(panel="code", name="is#2")
        message = "reviewer is: options.args is set; reviewer is: and this reviewer is on dynwarn"
        self.assertEqual(
            cli_agent._safe_refusal(message, agent, "reviewer is"),  # type: ignore[arg-type]
            "reviewer is#2: options.args is set; reviewer is#2: and this reviewer is on dynwarn",
        )


class TestStrictAndWarned(AgentCase):
    def test_judges_and_a_reviewer(self):
        self.install("fakewarn", static=True, report=WARN_REPORT)
        judge = {"provider": "fakewarn"}
        self.write_global(
            risk_judge=judge, units_judge=judge, reviewers=[mock_reviewer("fw", provider="fakewarn")]
        )
        payload = self.listing(fast=True)
        found = {agent["id"]: agent for agent in payload["agents"]}
        strict = "judge:units_judge: %s%s" % (
            providers.unenforced_warning("fakewarn", WARN_REPORT),
            policy_mod.STRICT_SEAT_SUFFIX,
        )
        self.assertEqual(found["judge:units_judge"]["enforcement"]["problems"], [strict])
        self.assertIn(strict, self.lines(fast=True)["judge:units_judge"])
        warned = "read-only runs are NOT enforced by fakewarn (allowed, warned) -- D"
        self.assertEqual(found["judge:risk_judge"]["enforcement"]["problems"], [])
        self.assertEqual(found["judge:risk_judge"]["enforcement"]["notes"], ["judge:risk_judge: " + warned])
        self.assertNotIn("judge:risk_judge: " + warned, payload["notes"])
        self.assertEqual(found["code-reviewer:fw"]["enforcement"]["problems"], [])
        self.assertEqual(found["code-reviewer:fw"]["enforcement"]["notes"], ["code-reviewer:fw: " + warned])


class TestText(AgentCase):
    def setUp(self):
        super().setUp()
        tiers = {"light": mock_role(model={"family": "large", "version": "latest"})}
        self.write_global(
            implementer=mock_role(model_tiers=tiers),
            reviewers=[{"id": "m1", "provider": "mock", "role": "security", "when": "high-risk"}],
        )

    def test_list_lines(self):
        lines = self.lines(fast=True)
        self.assertEqual(
            lines["code-reviewer:m1"],
            "code-reviewer:m1  code review  mock/default/latest  security  "
            "read-only: not checked (--fast) (when: high-risk)",
        )
        self.assertEqual(
            lines["design-reviewer:m1"],
            "design-reviewer:m1  design review  mock/default/latest  security  "
            "read-only: not checked (--fast) (from the code panel; when conditions ignored)",
        )
        self.assertEqual(
            lines["tier:implementer.light"],
            "tier:implementer.light  implement  mock/large/latest  general  write",
        )

    def test_show_a_design_copy(self):
        expected = [
            "design-reviewer:m1",
            "  Name: m1",
            "  Kind: design-reviewer",
            "  Does: design review",
            "  Specialty: security",
            "  Model: mock/default/latest (not-checked)",
            "  Candidates: none",
            "  Permission: read-only",
            "  Read-only enforcement: not checked (--fast)",
            "  Timeout: 1800s (global)",
            "  Budgets: none",
            "  Instructions: none",
            "  Options: none",
            "  When: always",
            "  Origin: global (from the code panel; when conditions ignored)",
        ]
        self.assertEqual(self.show("design-reviewer:m1", fast=True), "\n".join(expected) + "\n")

    def test_show_a_tier(self):
        expected = [
            "tier:implementer.light",
            "  Name: implementer.light",
            "  Kind: tier",
            "  Does: implement",
            "  Specialty: general",
            "  Model: mock/large/latest (not-checked)",
            "  Candidates: none",
            "  Permission: write",
            "  Read-only enforcement: not needed (writes)",
            "  Timeout: 3600s (global)",
            "  Budgets: implementer=5",
            "  Instructions: none",
            "  Options: none",
            "  Of: role:implementer",
        ]
        self.assertEqual(self.show("tier:implementer.light", fast=True), "\n".join(expected) + "\n")
        self.assertIn(
            "  Candidates: tier:implementer.light (mock/large)\n", self.show("role:implementer", fast=True)
        )

    def test_control_characters_are_shown_as_question_marks(self):
        reviewer = {
            "id": "m1",
            "provider": "mock",
            "role": "sec\x1b[31m",
            "when": {"paths": ["a\x1b[31m/**"]},
        }
        self.write_project({"reviewers": [reviewer]})
        line = self.lines(fast=True)["code-reviewer:m1"]
        self.assertIn("sec?[31m", line)
        self.assertNotIn("\x1b", line)
        shown = self.show("code-reviewer:m1", fast=True)
        self.assertIn("  Specialty: sec?[31m\n", shown)
        self.assertIn("  When: paths a?[31m/**\n", shown)
        self.assertNotIn("\x1b", shown)

    def test_instructions_read_as_status_reads_them(self):
        self.write_global(instructions={"architect": "Plan carefully."})
        (row,) = instructions.describe(self.loaded())
        self.assertIn(
            "  Instructions: %s\n" % summary.describe_instruction(row), self.show("role:architect", fast=True)
        )


class TestUnknownId(AgentCase):
    def test_close_ids(self):
        config_mod.write_config_file(config_mod.global_config_path(), config_mod.default_config(), "global")
        code, out, err = self.call(cli_agent.cmd_agent_show, id="architect", fast=True)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("unknown agent 'architect'; close: ", err)
        self.assertIn("role:architect", err)
        code, _, err = self.call(cli_agent.cmd_agent_show, id="claude-generl", fast=True)
        self.assertEqual(code, 2)
        self.assertIn("code-reviewer:claude-general", err)

    def test_control_characters_in_the_id_are_not_echoed(self):
        config_mod.write_config_file(config_mod.global_config_path(), config_mod.default_config(), "global")
        code, out, err = self.call(cli_agent.cmd_agent_show, id="a\x1b[31m", fast=True)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("unknown agent", err)
        self.assertNotIn("\x1b", err)

    def test_a_secret_in_the_id_is_redacted(self):
        config_mod.write_config_file(config_mod.global_config_path(), config_mod.default_config(), "global")
        for as_json in (False, True):
            code, out, err = self.call(cli_agent.cmd_agent_show, id=CREDENTIAL, fast=True, json=as_json)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("[redacted]", err)
            self.assertNotIn(SECRET, err)


class TestKeys(AgentCase):
    def test_exact_key_sets(self):
        tiers = {"light": mock_role()}
        self.write_global(implementer=mock_role(model_tiers=tiers), risk_judge={"provider": "mock"})
        for fast in (True, False):
            payload = self.listing(fast=fast)
            self.assertEqual(set(payload), {"fast", "agents", "notes"})
            found = {agent["id"]: agent for agent in payload["agents"]}
            for agent_id in ("role:architect", "tier:implementer.light", "judge:risk_judge"):
                self.assertTrue(COMMON <= set(found[agent_id]), agent_id)
            self.assertEqual(set(found["role:architect"]), COMMON)
            self.assertEqual(set(found["judge:risk_judge"]), COMMON)
            self.assertEqual(set(found["tier:implementer.light"]), COMMON | {"of"})
            self.assertEqual(set(found["code-reviewer:r1"]), COMMON | REVIEWER)
            self.assertEqual(set(found["design-reviewer:r1"]), COMMON | REVIEWER)
            self.assertIs(found["design-reviewer:r1"]["from_code_panel"], True)
            for agent_id in ("role:architect", "tier:implementer.light", "judge:risk_judge"):
                self.assertFalse(REVIEWER & set(found[agent_id]), agent_id)
            for agent_id, agent in found.items():
                if agent["kind"] != "tier":
                    self.assertNotIn("of", agent, agent_id)
            code, out, err = self.call(cli_agent.cmd_agent_show, id="role:architect", fast=fast, json=True)
            self.assertEqual(code, 0, err)
            shown = json.loads(out)
            self.assertEqual(set(shown), {"fast", "agent", "notes"})
            self.assertEqual(shown["agent"], found["role:architect"])


class TestSecrets(AgentCase):
    def setUp(self):
        super().setUp()
        self.write("docs/i.md", "Text %s here.\n" % SENTINEL)
        self.write_global(
            orchestrator=mock_role(model={"family": {"token": SENTINEL}}, options={"api_key": SENTINEL}),
            architect=mock_role(provider=CREDENTIAL),
            implementer=mock_role(
                model={"family": CREDENTIAL, "version": "latest"}, model_tiers={CREDENTIAL: mock_role()}
            ),
            instructions={"architect": {"file": "docs/i.md"}},
            reviewers=[
                {"id": {"token": SENTINEL}, "provider": "mock", "instructions": "x"},
                mock_reviewer(
                    "r2", role=CREDENTIAL, relevance=CREDENTIAL, when={"paths": [CREDENTIAL + "/**"]}
                ),
                mock_reviewer("r3", relevance={"token": SENTINEL}),
            ],
        )

    def outputs(self) -> List[str]:
        found: List[str] = []
        for fast in (True, False):
            for as_json in (True, False):
                code, out, err = self.call(cli_agent.cmd_agent_list, fast=fast, json=as_json)
                self.assertEqual(code, 0, err)
                found.append(out + err)
                ids = [agent["id"] for agent in self.listing(fast)["agents"]]
                for agent_id in ids:
                    code, out, err = self.call(cli_agent.cmd_agent_show, id=agent_id, fast=fast, json=as_json)
                    self.assertEqual(code, 0, err)
                    found.append(out + err)
        return found

    def test_never_echoed(self):
        text = "\n".join(self.outputs())
        self.assertNotIn(SENTINEL, text)
        self.assertNotIn(SECRET, text)
        self.assertIn("[redacted]", text)
        self.assertIn("[invalid]", text)
        self.assertIn("api_key", text)

    def test_each_field(self):
        found = self.agents()
        self.assertEqual(found["role:orchestrator"]["model"]["family"], "[invalid]")
        self.assertEqual(found["role:orchestrator"]["options"], ["api_key"])
        self.assertEqual(found["role:architect"]["provider"], "api_key=[redacted]")
        self.assertEqual(found["role:implementer"]["model"]["family"], "api_key=[redacted]")
        self.assertEqual(found["code-reviewer:r2"]["specialty"], "api_key=[redacted]")
        self.assertEqual(found["code-reviewer:r2"]["when"], "paths api_key=[redacted]/**")
        rows = found["code-reviewer:#1"]["instructions"]["sources"]
        self.assertEqual([row["role"] for row in rows], ["reviewers.#1"])
        self.assertEqual(found["role:architect"]["instructions"]["chars"], len("Text %s here." % SENTINEL))
        lines = self.lines()
        self.assertIn("(relevance: api_key=[redacted])", lines["code-reviewer:r2"])
        self.assertIn("(relevance: [invalid])", lines["code-reviewer:r3"])
        notes = self.listing()["notes"]
        self.assertIn("role:architect: unknown provider 'api_key=[redacted]'", notes)

    def test_a_tier_key_is_redacted_on_its_role_too(self):
        found = self.agents()
        tier_id = "tier:implementer.api_key=[redacted]"
        self.assertIn(tier_id, found)
        self.assertEqual(found["role:implementer"]["candidates"][0]["id"], tier_id)
        self.assertIn("Candidates: %s (mock/small)" % tier_id, self.show("role:implementer"))
        self.assertIn("  Of: role:implementer\n", self.show(tier_id))

    def test_two_tiers_that_display_the_same_id_are_ambiguous(self):
        tiers = {CREDENTIAL: mock_role(), "api_key=" + SECRET[::-1]: mock_role()}
        self.write_global(implementer=mock_role(model_tiers=tiers))
        tier_id = "tier:implementer.api_key=[redacted]"
        ids = [agent["id"] for agent in self.listing(fast=True)["agents"]]
        self.assertEqual(ids.count(tier_id), 2)
        code, out, err = self.call(cli_agent.cmd_agent_show, id=tier_id, fast=True)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("ambiguous agent", err)
        self.assertIn("2 seats", err)
        self.assertNotIn(SECRET, err)
        self.assertNotIn(SECRET[::-1], err)

    def test_a_budget_that_is_not_a_number_is_invalid(self):
        self.write_global(budgets={"architect": CREDENTIAL})
        self.assertEqual(self.agents(fast=True)["role:architect"]["budgets"]["architect"], "[invalid]")
        text = "\n".join(self.outputs())
        self.assertNotIn(SECRET, text)
        self.assertIn("architect=[invalid]", self.show("role:architect", fast=True))

    def test_a_bool_and_a_non_finite_budget_are_invalid(self):
        for value in (True, float("nan"), float("inf")):
            with self.subTest(value=value):
                self.write_global(budgets={"architect": value})
                budgets = self.agents(fast=True)["role:architect"]["budgets"]
                self.assertEqual(budgets["architect"], "[invalid]")

    def test_a_model_that_is_not_a_mapping_is_not_resolved(self):
        self.write_global(architect=mock_role(model="foo"))
        architect = self.agents()["role:architect"]
        self.assertEqual(architect["resolution"], "unresolvable-model")
        self.assertIsNone(architect["resolved"])
        self.assertEqual(self.agents(fast=True)["role:architect"]["resolution"], "not-checked")


class TestBrokenAndNoWrites(AgentCase):
    def snapshot(self) -> Dict[str, bytes]:
        files: Dict[str, bytes] = {}
        for directory, _dirs, names in os.walk(self.tmp):
            for name in names:
                path = os.path.join(directory, name)
                with open(path, "rb") as handle:
                    files[path] = handle.read()
        return files

    def test_an_invalid_config_still_lists(self):
        self.write_global(architect=5)
        for fast in (True, False):
            code, out, err = self.call(cli_agent.cmd_agent_list, fast=fast)
            self.assertEqual(code, 0, err)
            self.assertNotIn("role:architect", out)
            self.assertIn("role:implementer", out)
            self.assertEqual(self.call(cli_agent.cmd_agent_show, id="role:implementer", fast=fast)[0], 0)

    def test_nothing_is_written(self):
        self.write_global(risk_judge={"provider": "mock"})
        self.write_project({"architect": {"options": {"args": ["--x"]}}})
        before = self.snapshot()
        for fast in (True, False):
            for as_json in (True, False):
                self.call(cli_agent.cmd_agent_list, fast=fast, json=as_json)
                self.call(cli_agent.cmd_agent_show, id="role:architect", fast=fast, json=as_json)
                self.call(cli_agent.cmd_agent_show, id="nope", fast=fast, json=as_json)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists(os.path.join(self.project, ".ai")))


if __name__ == "__main__":
    unittest.main()
