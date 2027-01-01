"""``host`` and the ``hooks`` commands.

The hooks are installed, reported and removed through the CLI, in Claude
Code's settings under this test's own ``CLAUDE_CONFIG_DIR``. The relay is
repointed (``host.refresh``) before every command but ``hooks``, and only
inside a Claude Code session that is not a delegated run.
"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from helpers import IsolatedCase, run_cli

from orchestra import claude_hooks, host
from orchestra import config as config_mod
from orchestra.execution import DELEGATED_ENV


class TestTheHooksCommands(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        os.makedirs(self.claude_dir)
        self.settings = os.path.join(self.claude_dir, "settings.json")

    def test_install_status_and_uninstall(self):
        code, out, err = run_cli("hooks", "install", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Would install", out)
        self.assertFalse(os.path.exists(self.settings))

        code, out, err = run_cli("hooks", "install")
        self.assertEqual(code, 0, err)
        self.assertIn("Installed", out)
        self.assertIn(host.RESTART_NOTE, out)
        self.assertTrue(os.path.isfile(self.settings))

        code, out, err = run_cli("hooks", "install")
        self.assertEqual(code, 0, err)
        self.assertIn("already installed", out)

        code, out, err = run_cli("hooks", "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], claude_hooks.STATUS_INSTALLED)
        code, out, err = run_cli("hooks", "status")
        self.assertEqual(code, 0, err)
        self.assertIn("Status: installed", out)

        code, out, err = run_cli("hooks", "uninstall")
        self.assertEqual(code, 0, err)
        self.assertIn("Removed", out)
        code, out, _ = run_cli("--json", "hooks", "status")
        self.assertEqual(json.loads(out)["status"], claude_hooks.STATUS_NOT_INSTALLED)

    def test_a_configuration_that_cannot_be_read_is_said_and_found_before_anything_is_written(self):
        with open(config_mod.global_config_path(), "wb") as handle:
            handle.write("language:\n  reply: ja\n".encode("utf-16"))
        code, _, err = run_cli("hooks", "install")
        self.assertEqual(code, 0)
        self.assertIn(host.UNREADABLE_NOTE, err)
        self.assertEqual(run_cli("hooks", "status")[0], 0)
        os.remove(self.settings)
        failing = mock.patch.object(claude_hooks, "configured_reply", side_effect=RuntimeError("boom"))
        with failing, self.assertRaisesRegex(RuntimeError, "boom"):
            run_cli("hooks", "install")
        self.assertFalse(os.path.exists(self.settings))

    def test_settings_that_cannot_be_written_back_are_refused(self):
        raw = b'{"a": "\\ud800"}'
        with open(self.settings, "wb") as handle:
            handle.write(raw)
        code, _, err = run_cli("hooks", "install")
        self.assertEqual(code, 2)
        self.assertIn("is not valid Unicode", err)
        with open(self.settings, "rb") as handle:
            self.assertEqual(handle.read(), raw)
        self.assertEqual(os.listdir(self.claude_dir), ["settings.json"])

    def test_unreadable_settings_exit_2(self):
        with open(self.settings, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        code, _, err = run_cli("hooks", "install")
        self.assertEqual(code, 2)
        self.assertTrue(err.strip())
        with open(self.settings, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")


class TestRefresh(IsolatedCase):
    def test_in_claude_code(self):
        self.assertFalse(host.in_claude_code({}))
        self.assertTrue(host.in_claude_code({claude_hooks.SESSION_ENV: "abc"}))
        self.assertFalse(host.in_claude_code({claude_hooks.SESSION_ENV: "  "}))
        self.assertFalse(host.in_claude_code({claude_hooks.SESSION_ENV: "abc", DELEGATED_ENV: "1"}))

    def test_refresh_runs_only_inside_claude_code(self):
        with mock.patch.object(claude_hooks, "refresh") as refreshed:
            host.refresh({})
            host.refresh({claude_hooks.SESSION_ENV: "abc", DELEGATED_ENV: "1"})
            refreshed.assert_not_called()
            env = {claude_hooks.SESSION_ENV: "abc"}
            host.refresh(env)
            refreshed.assert_called_once_with(host.PLUGIN_ROOT, env)

    def test_every_command_but_hooks_refreshes(self):
        self.set_env(claude_hooks.SESSION_ENV, "abc")
        with mock.patch.object(claude_hooks, "refresh") as refreshed:
            run_cli("status")
            self.assertEqual(refreshed.call_count, 1)
            run_cli("hooks", "status")
            self.assertEqual(refreshed.call_count, 1)
            run_cli("--version")
            self.assertEqual(refreshed.call_count, 1)

    def test_no_refresh_outside_claude_code(self):
        with mock.patch.object(claude_hooks, "refresh") as refreshed:
            run_cli("status")
        refreshed.assert_not_called()

    def test_the_session_id_is_the_workflows(self):
        from orchestra import workflow

        env = {claude_hooks.SESSION_ENV: "abc"}
        self.assertEqual(host.session_id(env), workflow.session_id(env))
        self.assertEqual(host.session_id({}), "")


if __name__ == "__main__":
    unittest.main()
