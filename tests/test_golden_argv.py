"""The 2.0 adapters build what 1.6.0 built for reading runs (N20).

``tests/fixtures/golden_argv/`` is written from the 1.x code by
``tests/make_golden_argv.py``; this test runs the same driver against
``scripts/orchestra`` in a child process and compares. The argv must be
equal; the environment may differ only in the keys the push guard's layer 1
sets or scrubs (and in the name of the delegated-run marker, which 2.0
renamed).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from typing import Any, Dict

import helpers
import make_golden_argv as golden

from orchestra import push_guard, roles

COMMAND = "python tests/make_golden_argv.py --source ../dev-orchestra-1.x/scripts"


def _fixtures_present() -> bool:
    return os.path.isfile(os.path.join(golden.FIXTURE_DIR, "env.json"))


def _load(name: str) -> Dict[str, Any]:
    with open(os.path.join(golden.FIXTURE_DIR, name), encoding="utf-8") as handle:
        return json.load(handle)


class TestTheDriver(unittest.TestCase):
    """The driver runs against 2.0 whether or not the fixtures are there yet."""

    found: Dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.found = golden.capture_in_child(helpers.SCRIPTS_DIR, "orchestra")

    def test_every_provider_and_mode_is_captured(self):
        for provider in golden.PROVIDERS:
            for mode in golden.MODES:
                entry = self.found["%s-%s" % (provider, mode)]
                with self.subTest(provider=provider, mode=mode):
                    for case in ("model", "cli-default"):
                        self.assertEqual(entry["argv"][case][0], provider)
                    self.assertIn(golden.MODEL, entry["argv"]["model"])
                    self.assertNotIn(golden.MODEL, entry["argv"]["cli-default"])

    def test_the_fixture_files_it_would_write(self):
        out = tempfile.mkdtemp(prefix="golden-argv-")
        self.addCleanup(shutil.rmtree, out, True)
        written = golden.write_fixtures(self.found, out)
        names = sorted(os.path.basename(path) for path in written)
        expected = sorted(
            ["env.json"] + ["%s-%s.json" % (p, m) for p in golden.PROVIDERS for m in golden.MODES]
        )
        self.assertEqual(names, expected)

    def test_a_missing_source_is_refused(self):
        missing = os.path.join(tempfile.gettempdir(), "no-such-1.x-scripts")
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
            golden.main(["--source", missing])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("has no orchestrator package", err.getvalue())


@unittest.skipUnless(
    _fixtures_present(),
    "tests/fixtures/golden_argv/ is not there yet; write it from 1.x with: %s" % COMMAND,
)
class TestAgainstOneSix(unittest.TestCase):
    """N20 for ``role=None``."""

    found: Dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.found = golden.capture_in_child(helpers.SCRIPTS_DIR, "orchestra")

    def test_the_argv_is_the_fixtures(self):
        for provider in golden.PROVIDERS:
            for mode in golden.MODES:
                key = "%s-%s" % (provider, mode)
                fixture = _load(key + ".json")
                with self.subTest(provider=provider, mode=mode):
                    # The same fixed inputs, or the comparison means nothing.
                    for name in ("provider", "mode", "cwd", "model", "version"):
                        self.assertEqual(fixture[name], self.found[key][name], name)
                    self.assertEqual(self.found[key]["argv"], fixture["argv"])

    def test_the_env_differs_only_where_layer_one_acts(self):
        fixture = _load("env.json")
        self.assertEqual(fixture["env"]["input_env"], golden.INPUT_ENV)
        self.assertEqual(fixture["env"]["overrides"], golden.OVERRIDES)
        for key in ["env", *("env-%s" % provider for provider in golden.PROVIDERS)]:
            with self.subTest(env=key):
                self.assert_layer_one_only(fixture[key], self.found[key])

    def assert_layer_one_only(self, old: Dict[str, Any], new: Dict[str, Any]) -> None:
        old_env, new_env = dict(old["env"]), dict(new["env"])
        # The delegated-run marker: renamed for 2.0, set to "1" by both.
        self.assertEqual(old_env.pop(old["delegated_env"]), "1")
        self.assertEqual(new_env.pop(new["delegated_env"]), "1")
        differing = sorted(
            name for name in set(old_env) | set(new_env) if old_env.get(name) != new_env.get(name)
        )
        outside = [
            name for name in differing if name not in push_guard.GUARD_SET and not push_guard.scrubbed(name)
        ]
        self.assertEqual(outside, [], "differs from 1.6.0 outside layer 1")

    # -- every reading role ----------------------------------------------
    #
    # ``command_line`` takes ``role`` (``run(role=)`` passes it through
    # ``command_kwargs``), and each reading role's argv must equal the same
    # 1.6.0 fixture as role=None: 1.x had no roles, and a reading role
    # changes nothing about its command. Its environment is layer 1 only.

    def test_every_reading_role_builds_the_fixtures(self):
        fixture = _load("env.json")
        for name in roles.LAUNCHED:
            row = roles.role(name)
            if row.writes:
                continue
            found = golden.capture_in_child(helpers.SCRIPTS_DIR, "orchestra", role=name)
            for provider in golden.PROVIDERS:
                key = "%s-%s" % (provider, row.mode)
                with self.subTest(role=name, provider=provider):
                    self.assertEqual(found[key]["argv"], _load(key + ".json")["argv"])
                    self.assert_layer_one_only(fixture["env-%s" % provider], found["env-%s" % provider])


if __name__ == "__main__":
    unittest.main()
