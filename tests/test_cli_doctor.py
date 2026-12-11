"""User adapters as the provider registry loads them.

What 1.x checked through ``doctor`` and the config commands stays on 1.x;
what the registry itself reports about a loaded module, and how resolving a
model on it fails, is kept here.
"""

from __future__ import annotations

import unittest

from helpers import IsolatedCase

from orchestra import providers

#: A user adapter that raises from whichever method ``RAISE_IN`` names. Its
#: ``which`` and ``version`` are answered in-process, so nothing is spawned.
FLAKY_ADAPTER = """\
import sys

from orchestra.providers.base import Provider, ResolvedModel

RAISE_IN = %r
_CALLS = 0


class FlakyProvider(Provider):
    name = "flaky"
    display_name = "Flaky"
    executable = "flaky"

    def which(self):
        return sys.executable

    def version(self):
        return "flaky 1", None

    def detect(self):
        if RAISE_IN == "detect":
            raise RuntimeError("detect exploded")
        return super().detect()

    def list_models(self):
        if RAISE_IN == "list_models":
            raise RuntimeError("list_models exploded")
        return super().list_models()

    def resolve_latest(self, family):
        if RAISE_IN == "resolve":
            raise RuntimeError("resolve exploded")
        if RAISE_IN == "resolve-value":
            raise ValueError("resolve exploded")
        if RAISE_IN == "resolve-type":
            return "not a resolved model"
        return ResolvedModel(self.name, family, "latest", None, "default", "cli-default")

    def build_command(self, mode, resolved, cwd, extra_args=(), options=None):
        return [self.executable]


def build_provider(executable=None):
    global _CALLS
    _CALLS += 1
    if RAISE_IN == "factory" and _CALLS > 1:
        raise RuntimeError("factory exploded")
    return FlakyProvider(executable)
"""


class TestUserProviders(IsolatedCase):
    """User adapters as the registry loads them. Nothing here may start a real
    CLI, so the built-in adapters are told theirs are not installed."""

    def setUp(self):
        super().setUp()
        from orchestra.providers.claude import ClaudeProvider
        from orchestra.providers.codex import CodexProvider

        for cls in (ClaudeProvider, CodexProvider):
            self.addCleanup(setattr, cls, "which", cls.which)
            setattr(cls, "which", lambda self: None)

    def test_an_adapter_still_defining_the_old_resolve_latest_is_a_problem(self):
        """0.24.0 renamed ``_resolve_latest`` with no alias: such an adapter
        still loads, and the load report says what to rename."""
        source = FLAKY_ADAPTER.replace("def resolve_latest(", "def _resolve_latest(") % "none"
        path = self.write_user_provider("flaky", source)
        report = self.load_user_providers()
        self.assertEqual(report["errors"], [])
        self.assertEqual([item["name"] for item in report["loaded"]], ["flaky"])
        self.assertEqual([item["path"] for item in report["problems"]], [path])
        self.assertIn("rename the method to resolve_latest", report["problems"][0]["problem"])

        # Resolving a model on it says the same, as a message.
        with self.assertRaises(providers.ModelResolutionError) as raised:
            providers.get_provider("flaky").resolve_model({"family": "default"})
        self.assertIsInstance(raised.exception, NotImplementedError)
        self.assertEqual(
            str(raised.exception),
            "flaky: the adapter defines _resolve_latest, which 0.24.0 renamed to resolve_latest; "
            "rename the method to resolve_latest",
        )

    def test_the_old_name_is_a_problem_below_a_built_in_adapter_too(self):
        """A subclass of a built-in adapter inherits its ``resolve_latest``,
        so its own ``_resolve_latest`` would go uncalled without a word."""
        source = (
            "from orchestra.providers.mock import MockProvider\n"
            "\n"
            "class Mine(MockProvider):\n"
            "    name = 'mine'\n"
            "\n"
            "    def _resolve_latest(self, family):\n"
            "        raise AssertionError('never called')\n"
            "\n"
            "def build_provider(executable=None):\n"
            "    return Mine(executable)\n"
        )
        path = self.write_user_provider("mine", source)
        report = self.load_user_providers()
        self.assertEqual(report["errors"], [])
        self.assertEqual([item["path"] for item in report["problems"]], [path])
        self.assertIn("never called; rename the method to resolve_latest", report["problems"][0]["problem"])

    def test_defining_both_names_is_not_a_problem(self):
        source = (
            FLAKY_ADAPTER.replace(
                "def resolve_latest(",
                "def _resolve_latest(self, family):\n        return None\n\n    def resolve_latest(",
            )
            % "none"
        )
        self.write_user_provider("flaky", source)
        self.assertEqual(self.load_user_providers()["problems"], [])

    def test_an_adapter_without_resolve_latest_says_it_must_define_one(self):
        source = FLAKY_ADAPTER.replace("def resolve_latest(", "def resolve_other(") % "none"
        self.write_user_provider("flaky", source)
        report = self.load_user_providers()
        self.assertEqual(report["problems"], [])
        with self.assertRaises(providers.ModelResolutionError) as raised:
            providers.get_provider("flaky").resolve_model({"family": "default"})
        self.assertEqual(str(raised.exception), "flaky: the adapter must define resolve_latest(family)")


if __name__ == "__main__":
    unittest.main()
