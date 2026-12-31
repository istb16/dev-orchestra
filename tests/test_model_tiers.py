"""A ``model_tiers`` block an older file still holds: ignored, and the role runs as its own."""

from __future__ import annotations

import os
import unittest

from helpers import IsolatedCase

from orchestra import config as config_mod


class TestALeftoverTier(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.fake_clis(claude=True, codex=True)

    def test_the_role_runs_on_its_own_model(self):
        path = config_mod.global_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(
                "version: 1\nimplementer:\n  provider: claude\n  model:\n    family: opus\n"
                "  model_tiers:\n    light:\n      provider: codex\n"
            )
        loaded = config_mod.load(self.project)
        spec = loaded.role("implementer")
        self.assertEqual((spec["provider"], spec["model"]["family"]), ("claude", "opus"))
        self.assertNotIn("model_tiers", spec)
        self.assertNotIn("model_tiers", loaded.global_layer["implementer"])


if __name__ == "__main__":
    unittest.main()
