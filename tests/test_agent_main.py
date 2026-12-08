"""``agent list`` and ``agent show`` through ``cli.main`` (#439)."""

from __future__ import annotations

import json
import unittest

from helpers import IsolatedCase, run_cli

from orchestrator import config as config_mod


class TestAgentMain(IsolatedCase):
    def write_global(self, **changes):
        data = config_mod.default_config()
        data.update(changes)
        config_mod.write_config_file(config_mod.global_config_path(), data, "global")

    def test_an_invalid_config_lists_the_rest(self):
        self.write_global(architect=5)
        code, out, err = run_cli("agent", "list", "--fast")
        self.assertEqual(code, 0, err)
        self.assertNotIn("role:architect", out)
        self.assertIn("role:implementer", out)
        self.assertIn("code-reviewer:claude-general", out)
        code, out, err = run_cli("agent", "show", "role:implementer", "--fast")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("role:implementer\n"), out)

    def test_json(self):
        self.write_global()
        code, out, err = run_cli("agent", "list", "--fast", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertIs(payload["fast"], True)
        self.assertIn("role:architect", [agent["id"] for agent in payload["agents"]])
        code, out, err = run_cli("agent", "show", "role:architect", "--fast", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["agent"]["id"], "role:architect")

    def test_an_unparsable_project_file(self):
        self.write_global()
        self.write(".dev-orchestra.yaml", "architect: [unclosed\n  - : :\n")
        code, out, err = run_cli("agent", "list", "--fast")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn(".dev-orchestra.yaml", err)

    def test_an_unknown_id(self):
        self.write_global()
        code, out, err = run_cli("agent", "show", "nope")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("unknown agent 'nope'", err)


if __name__ == "__main__":
    unittest.main()
