"""Saved configuration holds what the user decided, and nothing else.

A writer that seeds a file with `default_config()` freezes every default beside
the one value it was asked to change, so improving a default never reaches an
installation that ran setup before it -- the file goes on answering with the
number that was current the day it was written. That is what happened to the
low-risk thresholds raised in 0.4.2.

The test that matters most here is that an improved default actually reaches
a file written today. It is checked by replacing the `default_config`
*function*, because it builds a fresh dict on every call and mutating a
returned one proves nothing at all.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import unittest
from unittest import mock

from helpers import IsolatedCase

from orchestra import config as config_mod


def write_raw(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


class TestSparseWriters(IsolatedCase):
    def test_a_default_improved_later_reaches_a_config_written_today(self):
        """The reason this change exists.

        `default_config` is replaced as a *function*: it returns a new dict
        every call, so patching a returned value would pass whether or not the
        writer is sparse.
        """
        config_mod.write_config_file(config_mod.global_config_path(), {"version": 1})
        moved = config_mod.default_config()
        moved["optimization"]["low_risk_max_files"] = 99
        with mock.patch.object(config_mod, "default_config", lambda: copy.deepcopy(moved)):
            loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(loaded.data["optimization"]["low_risk_max_files"], 99)

    def test_a_file_written_in_the_old_full_format_pins_the_old_value(self):
        """The contrast that makes the test above mean something."""
        config_mod.write_config_file(config_mod.global_config_path(), config_mod.default_config())
        moved = config_mod.default_config()
        moved["optimization"]["low_risk_max_files"] = 99
        with mock.patch.object(config_mod, "default_config", lambda: copy.deepcopy(moved)):
            loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(loaded.data["optimization"]["low_risk_max_files"], 5)

    def test_a_json_file_refuses_an_infinite_or_nan_number(self):
        """`Infinity` and `NaN` are not JSON: refused, and no file is left behind."""
        path = os.path.join(self.tmp, "c.json")
        for value in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(value=value):
                with self.assertRaises(config_mod.ConfigError) as caught:
                    config_mod.write_config_file(path, {"x": value})
                self.assertIn("JSON has no infinite or not-a-number value", str(caught.exception))
                self.assertFalse(os.path.exists(path))

    def test_a_json_file_is_written_over_in_place(self):
        """Editors, jq and CI read it too, and none of them take YAML or a comment (#280)."""
        path = os.path.join(self.project, ".dev-orchestra.json")
        write_raw(path, '{"version": 1, "review": {"max_review_iterations": 3}}\n')
        data = config_mod.read_config_file(path)
        data["review"]["max_findings"] = 5
        config_mod.write_config_file(path, data)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("#", text)
        self.assertEqual(json.loads(text)["review"], {"max_review_iterations": 3, "max_findings": 5})
        self.assertFalse(os.path.exists(os.path.join(self.project, ".dev-orchestra.yaml")))

    def test_a_json_file_refuses_a_value_json_has_no_type_for(self):
        """PyYAML reads `2026-10-06` in a block value as a date: refused naming it, not a traceback."""
        path = os.path.join(self.tmp, "c.json")
        date = datetime.date(2026, 10, 6)
        for data in ({"x": {"when": date}}, {"x": [{1, 2}]}, {"x": {date: 1}}):
            with self.subTest(data=data):
                with self.assertRaises(config_mod.ConfigError) as caught:
                    config_mod.write_config_file(path, data)
                self.assertIn("c.json", str(caught.exception))
                self.assertIn("keep the setting in a YAML file", str(caught.exception))
                self.assertFalse(os.path.exists(path))
        with self.assertRaisesRegex(config_mod.ConfigError, r"datetime\.date\(2026, 10, 6\)"):
            config_mod.write_config_file(path, {"x": date})
        # The YAML writer quotes the same value, and it reads back as text.
        yaml_path = os.path.join(self.tmp, "c.yaml")
        config_mod.write_config_file(yaml_path, {"x": date})
        self.assertEqual(config_mod.read_config_file(yaml_path), {"x": "2026-10-06"})

    def test_a_json_file_keeps_text_that_is_not_ascii(self):
        path = os.path.join(self.tmp, "config.json")
        config_mod.write_config_file(path, {"version": 1, "review": {"exclude": ["文書/*.md"]}})
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("文書/*.md", text)
        self.assertEqual(json.loads(text)["review"]["exclude"], ["文書/*.md"])


if __name__ == "__main__":
    unittest.main()
