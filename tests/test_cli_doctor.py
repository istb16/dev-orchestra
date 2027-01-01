"""User adapters as the provider registry loads them.

What the registry reports about a loaded module, and how resolving a model on
it fails.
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

    def build_command(self, mode, resolved, cwd, extra_args=(), options=None, role=None):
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

    def test_an_adapter_that_cannot_take_the_role_is_not_loaded(self):
        for method, keyword, old in (
            ("run", "role", "def run(self, prompt, mode, cwd, model_spec=None, timeout=1800):"),
            (
                "build_command",
                "role",
                "def build_command(self, mode, resolved, cwd, extra_args=(), options=None):",
            ),
            (
                "command_line",
                "role",
                "def command_line(self, mode, resolved, cwd, extra_args=(), options=None):",
            ),
            (
                "_launch",
                "command_kwargs",
                "def _launch(self, prompt, mode, cwd, model_spec=None, timeout=1800):",
            ),
        ):
            with self.subTest(method=method):
                body = "class FlakyProvider(Provider):\n    %s\n        return []\n" % old
                source = (FLAKY_ADAPTER % "none").replace("class FlakyProvider(Provider):\n", body)
                if method == "build_command":
                    source = source.replace("options=None, role=None", "options=None")
                self.write_user_provider("flaky", source)
                report = self.load_user_providers()
                self.assertEqual(
                    [item["error"] for item in report["errors"]],
                    ["TypeError: %s() must take the keyword %r" % (method, keyword)],
                )
                self.assertNotIn("flaky", providers.available_providers())

    def test_an_adapter_without_resolve_latest_says_it_must_define_one(self):
        source = FLAKY_ADAPTER.replace("def resolve_latest(", "def resolve_other(") % "none"
        self.write_user_provider("flaky", source)
        self.assertEqual(self.load_user_providers()["errors"], [])
        with self.assertRaises(providers.ModelResolutionError) as raised:
            providers.get_provider("flaky").resolve_model({"family": "default"})
        self.assertEqual(str(raised.exception), "flaky: the adapter must define resolve_latest(family)")


if __name__ == "__main__":
    unittest.main()
