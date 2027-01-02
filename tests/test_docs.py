"""The guides say what the program does, and their translations keep up with them."""

from __future__ import annotations

import pathlib
import re
import sys
import unittest
from typing import Any, Dict, Iterator, List

from helpers import REPO_ROOT, USER_ADAPTER_SOURCE, IsolatedCase

from orchestra import config as config_mod
from orchestra import config_convert, config_trust, miniyaml, presets
from orchestra import config_validation as validation
from orchestra.config_paths import ENV_NAMES

sys.path.insert(0, str(pathlib.Path(REPO_ROOT) / "scripts"))

import stamp_translation

ROOT = pathlib.Path(REPO_ROOT)
GUIDES = ("configuration.md", "upgrading-to-2.0.md")
ENGLISH = tuple(ROOT / "docs" / name for name in GUIDES)
JAPANESE = tuple(ROOT / "docs" / "ja" / name for name in GUIDES)
PAIRS = ((ROOT / "README.md", ROOT / "README.ja.md"), *zip(ENGLISH, JAPANESE, strict=True))
DOCUMENTS = tuple(path for pair in PAIRS for path in pair)

_YAML = re.compile(r"^```yaml\n(.*?)^```$", re.MULTILINE | re.DOTALL)
_PYTHON = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)
_FENCED = re.compile(r"^```.*?^```$", re.MULTILINE | re.DOTALL)
_LINK = re.compile(r"\]\(([^)\s]+)\)")
_HEADING = re.compile(r"^#{1,4} (.+)$", re.MULTILINE)
_ANCHOR = re.compile(r'<a id="([^"]+)"></a>')
_ROW = re.compile(r"^\| (`[^|]*) \|", re.MULTILINE)
_KEY = re.compile(r"`([a-z_.]+)`( \*\*G\*\*)?")


def read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def name_of(path: pathlib.Path) -> str:
    return path.relative_to(ROOT).as_posix()


def anchors(text: str) -> List[str]:
    """Each place a link into ``text`` may name: its headings as GitHub slugs them, and its own anchors."""
    slugs = [
        re.sub(r"[^\w\- ]", "", heading.lower()).strip().replace(" ", "-")
        for heading in _HEADING.findall(_FENCED.sub("", text))
    ]
    return slugs + _ANCHOR.findall(text)


def documented_keys(path: pathlib.Path) -> Dict[str, bool]:
    """Each key of the table of every key, and whether it is marked global only."""
    table = read(path).split("## Every key" if "ja" not in path.parts else "## すべてのキー", 1)[1]
    table = table.split("\n## ", 1)[0]
    return {key: bool(mark) for row in _ROW.findall(table) for key, mark in _KEY.findall(row)}


def schema_keys(schema: Dict[str, Any], path: str = "") -> Iterator[str]:
    """The dotted keys of the schema; a list of entries, and a map of the user's names, as one."""
    for key, value in schema.items():
        dotted = "%s.%s" % (path, key) if path else key
        if dotted in ("roles", "run.timeout_seconds") or not isinstance(value, dict):
            yield dotted
        else:
            yield from schema_keys(value, dotted)


class TestConfigurationGuide(unittest.TestCase):
    def test_every_key_is_documented_and_no_other(self):
        known = sorted({"version", *schema_keys(validation._key_schema())})
        for path in (ENGLISH[0], JAPANESE[0]):
            with self.subTest(document=name_of(path)):
                self.assertEqual(sorted(documented_keys(path)), known)

    def test_the_global_only_marks_are_the_trust_rules(self):
        expected = {*config_trust.GLOBAL_ONLY_KEYS, *config_trust.TESTS_KEYS, "preset"}
        for path in (ENGLISH[0], JAPANESE[0]):
            with self.subTest(document=name_of(path)):
                marked = {key for key, mark in documented_keys(path).items() if mark}
                self.assertEqual(marked, expected)

    def test_a_scalar_default_is_the_programs(self):
        """A row of one key whose default is written as code, against ``default_config``."""
        row = re.compile(r"^\| `([a-z_.]+)`(?: \*\*G\*\*)? \| `([^`]+)` \|", re.MULTILINE)
        defaults = config_mod.default_config()
        defaults["preset"] = presets.DEFAULT
        checked = 0
        for path in (ENGLISH[0], JAPANESE[0]):
            for key, shown in row.findall(read(path)):
                value = config_mod.get_path(defaults, key)
                if value is None or key == "implementation.hub_paths":
                    continue
                checked += 1
                with self.subTest(document=name_of(path), key=key):
                    self.assertEqual(miniyaml.loads("value: %s\n" % shown)["value"], value)
        self.assertGreater(checked, 50)

    def test_every_variable_of_the_users_is_documented(self):
        internal = ("DEV_ORCHESTRA_MOCK_", "DEV_ORCHESTRA_DELEGATED")
        for path in (ENGLISH[0], JAPANESE[0]):
            for name in ENV_NAMES:
                if not name.startswith(internal):
                    with self.subTest(document=name_of(path), name=name):
                        self.assertIn("| `%s` |" % name, read(path))

    def test_the_minimal_adapter_is_the_one_the_tests_load(self):
        for path in (ENGLISH[0], JAPANESE[0]):
            with self.subTest(document=name_of(path)):
                self.assertEqual(_PYTHON.findall(read(path)), [USER_ADAPTER_SOURCE])


class TestDocumentedYaml(IsolatedCase):
    def test_every_block_is_a_valid_configuration(self):
        """Parsed by the bundled parser, which is all an installation has."""
        seen = 0
        for path in DOCUMENTS:
            for block in _YAML.findall(read(path)):
                seen += 1
                with self.subTest(document=name_of(path), block=block):
                    layer = miniyaml.loads(block)
                    merged = config_mod.deep_merge(config_mod.default_config(), layer)
                    self.assertEqual(validation.validate(merged, global_layer=layer), [])
        self.assertGreaterEqual(seen, 4)


class TestUpgradeGuide(unittest.TestCase):
    def test_it_names_every_key_that_is_gone_or_moved(self):
        for path in (ENGLISH[1], JAPANESE[1]):
            text = read(path)
            for key, _why in config_convert.REMOVED_KEYS:
                if key.startswith(("budgets.", "run.", "roles.")):
                    continue  # said of both judges at once: "with their budgets and deadlines"
                last = key.rpartition(".")[2]
                with self.subTest(document=name_of(path), key=key):
                    self.assertRegex(text, r"`(?:[a-z_.]+\.)?%s`" % re.escape(last))
            for old, _role in config_convert.ROLE_BLOCKS:
                with self.subTest(document=name_of(path), key=old):
                    self.assertIn("`%s`" % old, text)


class TestLinksAndTranslations(unittest.TestCase):
    def test_every_relative_link_and_its_anchor_resolves(self):
        for path in DOCUMENTS:
            for target in _LINK.findall(_FENCED.sub("", read(path))):
                if "://" in target:
                    continue
                file, _, anchor = target.partition("#")
                found = (path.parent / file).resolve() if file else path
                with self.subTest(document=name_of(path), target=target):
                    self.assertTrue(found.exists())
                    if anchor:
                        self.assertIn(anchor, anchors(read(found)))

    def test_a_translation_is_of_the_english_as_it_is_now(self):
        for path in JAPANESE:
            with self.subTest(document=name_of(path)):
                self.assertTrue(
                    read(path).startswith(stamp_translation.header_for(path)),
                    "bring it up to date, then run python scripts/stamp_translation.py %s" % name_of(path),
                )

    def test_both_languages_have_the_same_sections_and_rows(self):
        for english, japanese in PAIRS:
            with self.subTest(document=name_of(japanese)):
                ours, theirs = (_FENCED.sub("", read(path)) for path in (english, japanese))
                self.assertEqual(len(_HEADING.findall(ours)), len(_HEADING.findall(theirs)))
                self.assertEqual(len(re.findall(r"^\|", ours, re.M)), len(re.findall(r"^\|", theirs, re.M)))


if __name__ == "__main__":
    unittest.main()
