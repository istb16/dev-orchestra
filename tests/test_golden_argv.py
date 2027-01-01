"""The adapters build the recorded commands for reading runs.

``tests/make_golden_argv.py`` builds them in a child process; here they are
compared with ``tests/fixtures/golden_argv/``. The argv must be equal; the
child's environment may differ from the one it was given only in the keys the
push guard's layer 1 sets or scrubs, and in the delegated-run marker.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from typing import Any, Dict

import helpers  # noqa: F401  (puts scripts/ on sys.path)
import make_golden_argv as golden

from orchestra import push_guard, roles


def _load(name: str) -> Dict[str, Any]:
    with open(os.path.join(golden.FIXTURE_DIR, name), encoding="utf-8") as handle:
        return json.load(handle)


class TestTheDriver(unittest.TestCase):
    """What the driver captures, and the files it writes."""

    found: Dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.found = golden.capture_in_child()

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
        expected = sorted("%s-%s.json" % (p, m) for p in golden.PROVIDERS for m in golden.MODES)
        self.assertEqual(names, expected)


class TestAgainstTheRecording(unittest.TestCase):
    """With no role, and with every reading role."""

    found: Dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.found = golden.capture_in_child()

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
        for key in ["env", *("env-%s" % provider for provider in golden.PROVIDERS)]:
            with self.subTest(env=key):
                self.assert_layer_one_only(self.found[key])

    def assert_layer_one_only(self, captured: Dict[str, Any]) -> None:
        given = {**golden.INPUT_ENV, **golden.OVERRIDES}
        built = dict(captured["env"])
        self.assertEqual(built.pop(captured["delegated_env"]), "1")
        differing = sorted(name for name in set(given) | set(built) if given.get(name) != built.get(name))
        outside = [
            name for name in differing if name not in push_guard.GUARD_SET and not push_guard.scrubbed(name)
        ]
        self.assertEqual(outside, [], "differs outside layer 1")

    # -- every reading role ----------------------------------------------
    #
    # ``command_line`` takes ``role`` (``run(role=)`` passes it through
    # ``command_kwargs``), and each reading role's argv must equal the same
    # recording as role=None: a reading role changes nothing about its command.
    # Its environment is layer 1 only.

    def test_every_reading_role_builds_the_fixtures(self):
        for name in roles.LAUNCHED:
            row = roles.role(name)
            if row.writes:
                continue
            found = golden.capture_in_child(role=name)
            for provider in golden.PROVIDERS:
                key = "%s-%s" % (provider, row.mode)
                with self.subTest(role=name, provider=provider):
                    self.assertEqual(found[key]["argv"], _load(key + ".json")["argv"])
                    self.assert_layer_one_only(found["env-%s" % provider])


if __name__ == "__main__":
    unittest.main()
