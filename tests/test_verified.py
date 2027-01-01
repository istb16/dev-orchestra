"""The per-machine record of the CLI versions the live check went through."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from helpers import IsolatedCase

from orchestra import config, verified
from orchestra import workspace as ws

VERSION = "1.0.0 (Claude Code)"


class TestRecordPath(IsolatedCase):
    def test_it_follows_the_config_home_only(self):
        self.assertTrue(verified.smoke_record_path("claude").startswith(config.global_config_dir()))
        other = os.path.join(self.tmp, "elsewhere")
        os.environ["DEV_ORCHESTRA2_HOME"] = other
        expected = os.path.join(other, "verified", "claude-smoke.json")
        self.assertEqual(verified.smoke_record_path("claude"), expected)
        os.environ["DEV_ORCHESTRA2_CONFIG"] = os.path.join(self.project, "config.yaml")
        os.chdir(self.tmp)
        self.assertEqual(verified.smoke_record_path("claude"), expected)


class TestOutside(IsolatedCase):
    def test_outside_and_inside(self):
        self.assertTrue(verified.outside(os.path.join(self.config_home, "x.json"), self.project))
        self.assertFalse(verified.outside(self.project, self.project))
        self.assertFalse(verified.outside(os.path.join(self.project, "sub", "x.json"), self.project))

    def test_a_relative_home_resolves_inside(self):
        os.environ["DEV_ORCHESTRA2_HOME"] = os.path.join(".ai", "home")
        self.assertFalse(verified.outside(verified.smoke_record_path("claude"), self.project))

    def test_a_symlink_into_the_workspace_is_inside(self):
        link = os.path.join(self.tmp, "link")
        try:
            os.symlink(self.project, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks cannot be created here")
        self.assertFalse(verified.outside(os.path.join(link, "x.json"), self.project))


class TestSmokeRecord(IsolatedCase):
    """Which CLI versions went through scripts/smoke_live.py on this machine."""

    def record(self, version, failed=(), skipped=(), at="2026-09-01T00:00:00Z"):
        with mock.patch.object(verified.ws, "utcnow", return_value=at):
            return verified.record_smoke("claude", version, list(failed), list(skipped), self.project)

    def entry(self, version=VERSION):
        return ws.read_json(verified.smoke_record_path("claude"))["versions"].get(version)

    def test_a_pass_reads_back(self):
        path = self.record(VERSION)
        self.assertEqual(path, verified.smoke_record_path("claude"))
        found = self.entry()
        self.assertTrue(found["ok"])
        self.assertEqual(found["checked_at"], "2026-09-01T00:00:00Z")

    def test_skipped_checks_still_pass(self):
        self.record(VERSION, skipped=["stays confined (symlink)"])
        found = self.entry()
        self.assertTrue(found["ok"])
        self.assertEqual(found["skipped"], ["stays confined (symlink)"])
        self.assertEqual(found["failed"], [])

    def test_a_failure(self):
        self.record(VERSION, failed=["reports what it spent"])
        found = self.entry()
        self.assertFalse(found["ok"])
        self.assertEqual(found["failed"], ["reports what it spent"])

    def test_each_version_keeps_its_own_entry(self):
        self.record("1.2.0 (Claude Code)")
        self.record("1.3.0 (Claude Code)", failed=["x"])
        self.assertTrue(self.entry("1.2.0 (Claude Code)")["ok"])
        self.assertFalse(self.entry("1.3.0 (Claude Code)")["ok"])

    def test_a_record_inside_is_not_written(self):
        os.environ["DEV_ORCHESTRA2_HOME"] = os.path.join(self.project, ".ai", "home")
        with self.assertRaises(verified.VerifiedRecordError):
            self.record(VERSION)
        self.assertFalse(os.path.exists(verified.smoke_record_path("claude")))

    def test_an_unknown_schema_is_replaced(self):
        path = verified.smoke_record_path("claude")
        os.makedirs(os.path.dirname(path))
        ws.write_json(path, {"schema": 99, "versions": {"old": {"ok": True, "checked_at": "x"}}})
        self.record(VERSION)
        self.assertIsNone(self.entry("old"))
        self.assertTrue(self.entry()["ok"])


class TestParseVersion(unittest.TestCase):
    def test_the_three_real_formats(self):
        self.assertEqual(verified.parse_version("2.1.285 (Claude Code)"), (2, 1, 285))
        self.assertEqual(verified.parse_version("codex-cli 0.156.1"), (0, 156, 1))
        self.assertEqual(verified.parse_version("1.2.14"), (1, 2, 14))

    def test_a_pre_release_or_garbage_does_not_parse(self):
        for text in (
            "2.1.286-beta.1 (Claude Code)",
            "codex-cli 0.157.0-alpha.2",
            "2.1.286-beta.1 (build 2026.09.30)",
            "codex-cli 0.157.0-alpha.2 1.0",
            "nightly",
            "7",
            "",
            None,
        ):
            with self.subTest(text=text):
                self.assertIsNone(verified.parse_version(text))


if __name__ == "__main__":
    unittest.main()
