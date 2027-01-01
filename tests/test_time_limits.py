"""Deadlines and poll intervals are numbers of seconds above zero (#272).

Every one of them used to pass whatever it was given: ``0`` or a negative
stalled a run at once, ``true`` was one second, and a word ended a run on a
traceback with its in-flight entry left open. How the 1.x command line read
them stayed with it (#461); the check it read them with is here.
"""

from __future__ import annotations

import unittest

from helpers import IsolatedCase

from orchestra import clocks
from orchestra import config as config_mod
from orchestra.providers.base import Provider
from orchestra.providers.claude import ClaudeProvider


class TestTheSecondsCheck(unittest.TestCase):
    def test_only_a_finite_number_above_zero_and_under_the_cap_is_seconds(self):
        for value in (0, -5, "abc", True, False, None, float("nan"), float("inf"), 10**400, 1e22):
            with self.subTest(value=value):
                self.assertFalse(clocks.is_seconds(value))
        for value in (1, 90, 2.5, clocks.MAX_SECONDS):
            with self.subTest(value=value):
                self.assertTrue(clocks.is_seconds(value))
        self.assertFalse(clocks.is_seconds(clocks.MAX_SECONDS + 1))

    def test_zero_is_seconds_only_where_it_is_allowed(self):
        """A wait may look once; a deadline of nothing is a mistake."""
        self.assertFalse(clocks.is_seconds(0))
        self.assertTrue(clocks.is_seconds(0, allow_zero=True))
        self.assertTrue(clocks.is_seconds(0.0, allow_zero=True))
        self.assertFalse(clocks.is_seconds(-1, allow_zero=True))


class TestClaudeIdleTimeoutOption(IsolatedCase):
    def test_only_a_positive_number_or_null_is_valid(self):
        provider = ClaudeProvider()
        for value in ("abc", 0, -5, True, False, float("nan"), float("inf"), [1], 10**400, 1e22):
            with self.subTest(value=value):
                problems = provider.validate_options({"idle_timeout": value})
                self.assertTrue(any("options.idle_timeout" in p for p in problems), problems)
        for value in (None, 1, 120, 0.5):
            with self.subTest(value=value):
                self.assertEqual(provider.validate_options({"idle_timeout": value}), [])

    def test_config_validate_reports_it(self):
        data = config_mod.default_config()
        data["roles"]["implementer"] = {
            "provider": "claude",
            "model": {"family": "default"},
            "options": {"idle_timeout": "abc"},
        }
        problems = config_mod.validate(data)
        self.assertTrue(any("options.idle_timeout" in p for p in problems), problems)


class Streaming(Provider):
    """A user adapter that streams progress and takes ``idle_timeout``."""

    name = "streamer"
    executable = "streamer"
    streams_progress = True
    option_keys = ("args", "idle_timeout")


class TestAnyAdapterTakingIdleTimeout(IsolatedCase):
    """The check is the base adapter's, not Claude's alone."""

    def test_a_user_adapter_gets_the_same_check(self):
        provider = Streaming()
        for value in ("abc", 0, -1, True, 10**400):
            with self.subTest(value=value):
                problems = provider.validate_options({"idle_timeout": value})
                self.assertTrue(any("options.idle_timeout" in p for p in problems), problems)
        self.assertEqual(provider.validate_options({"idle_timeout": 30}), [])

    def test_an_unvalidated_value_is_ignored_rather_than_raised(self):
        provider = Streaming()
        for value in ("abc", 0, -1, True, 10**400):
            with self.subTest(value=value):
                self.assertEqual(provider.idle_timeout({"idle_timeout": value}, 300.0), 300.0)
        self.assertEqual(provider.idle_timeout({"idle_timeout": 12}, 300.0), 12.0)


class TestConfiguredDeadlinesAreChecked(IsolatedCase):
    def test_review_and_run_deadlines_must_be_positive_integers(self):
        cases = [
            (("review", "timeout_seconds"), "review.timeout_seconds"),
            (("review", "idle_timeout_seconds"), "review.idle_timeout_seconds"),
            (("run", "timeout_seconds", "architect"), "run.timeout_seconds.architect"),
        ]
        for path, key in cases:
            for value in (0, -1, True, "abc", 1.5, 10**9 + 1, 10**400):
                with self.subTest(key=key, value=value):
                    data = config_mod.default_config()
                    node = data
                    for part in path[:-1]:
                        node = node[part]
                    node[path[-1]] = value
                    problems = config_mod.validate(data)
                    self.assertTrue(any(p.startswith(key) for p in problems), problems)
                    if isinstance(value, int) and not isinstance(value, bool) and value > clocks.MAX_SECONDS:
                        self.assertIn("%s: must be 1000000000 or less" % key, problems)

    def test_a_deadline_over_the_cap_reads_as_the_default(self):
        """``config show`` loads unvalidated, and must not report a deadline no run would get."""
        self.write(
            ".dev-orchestra.yaml",
            "version: 2\nreview:\n  timeout_seconds: 1000000001\n  idle_timeout_seconds: 1000000001\n"
            "run:\n  timeout_seconds:\n    architect: 1000000001\n",
        )
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(config_mod.run_timeout(loaded, "architect"), (1800, "default"))
        self.assertEqual(config_mod.review_timeout(loaded), (1800, "default"))
        self.assertEqual(config_mod.idle_timeout(loaded, "review"), (300, "default"))
        self.write(".dev-orchestra.yaml", "version: 2\nrun:\n  timeout_seconds:\n    architect: 1000000000\n")
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(config_mod.run_timeout(loaded, "architect"), (10**9, "project"))


if __name__ == "__main__":
    unittest.main()
