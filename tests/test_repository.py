"""The repository itself: the READMEs, CONTRIBUTING, and what a checkout holds."""

from __future__ import annotations

import json
import os
import re
import shutil
import unittest

from helpers import REPO_ROOT, IsolatedCase, is_link, make_dir_link, remove_link

from orchestra import PROGRAM, __version__

# Assembled at run time so this file does not trip its own check.
_LOCAL_PATH_RE = re.compile(r"[Cc]:[\\/]" + "Use" + r"rs[\\/]|/ho" + r"me/[a-z]")


def _has_local_path(content):
    return bool(_LOCAL_PATH_RE.search(content))


def read(relative):
    with open(os.path.join(REPO_ROOT, relative), encoding="utf-8") as handle:
        return handle.read()


_UNWALKED = (".git", "__pycache__", ".ai", ".tmpcfg", ".venv")


def _walked_dirs(dirpath, dirnames):
    """The subdirectories a walk of the repository goes into.

    Not a link: that is a project install made in the checkout, which leads
    back into it -- a junction on Windows, which Python 3.11 walks into.
    """
    return [d for d in dirnames if d not in _UNWALKED and not is_link(os.path.join(dirpath, d))]


_NOT_COPIED = shutil.ignore_patterns(".git", "__pycache__", ".ai", "tests")


def ignore_for_copy(directory, names):
    """What a copy of the tree leaves out, and every link in it."""
    ignored = set(_NOT_COPIED(directory, names))
    return ignored | {name for name in names if is_link(os.path.join(directory, name))}


def section(text: str, heading: str) -> str:
    """From ``heading`` to the next heading of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    start = text.index(heading + "\n")
    following = re.compile(r"^#{1,%d} " % level, re.MULTILINE)
    found = following.search(text, start + len(heading))
    return text[start : found.start() if found else len(text)]


class TestPluginManifest(unittest.TestCase):
    """What ``/plugin marketplace add`` and ``/plugin install`` read."""

    def setUp(self):
        self.plugin = json.loads(read(".claude-plugin/plugin.json"))
        self.marketplace = json.loads(read(".claude-plugin/marketplace.json"))
        self.codex = json.loads(read(".codex-plugin/plugin.json"))
        self.antigravity = json.loads(read("plugin.json"))

    def test_the_version_is_the_one_the_command_prints(self):
        """A host updates an installed plugin only when this string changes."""
        self.assertEqual(self.plugin["version"], __version__)
        self.assertEqual(self.codex["version"], __version__)

    def test_every_host_is_told_of_the_same_plugin(self):
        for manifest in (self.codex, self.antigravity):
            for key in ("name", "description"):
                self.assertEqual(manifest[key], self.plugin[key])

    def test_the_codex_marketplace_lists_this_checkout(self):
        (entry,) = json.loads(read(".agents/plugins/marketplace.json"))["plugins"]
        self.assertEqual(entry["name"], self.codex["name"])
        self.assertEqual(entry["source"], {"source": "local", "path": "./"})
        self.assertEqual(self.codex["skills"], "./skills/", "Codex takes one path, not a list")

    def test_antigravity_finds_only_what_its_schema_has_and_loads_nothing_but_the_skill(self):
        """Its manifest has no version, and it loads these by itself from a linked checkout."""
        self.assertLessEqual(set(self.antigravity), {"$schema", "name", "description"})
        for entry in ("hooks.json", "hooks", "mcp_config.json", "plugins.json", "rules", "agents"):
            self.assertFalse(os.path.lexists(os.path.join(REPO_ROOT, entry)), entry)

    def test_the_marketplace_lists_this_checkout_and_gives_no_version_of_its_own(self):
        (entry,) = self.marketplace["plugins"]
        self.assertEqual((entry["name"], entry["source"]), (self.plugin["name"], "./"))
        self.assertNotIn("version", entry)
        self.assertTrue(self.marketplace["owner"]["name"])

    def test_the_skill_and_the_command_are_where_a_plugin_has_them(self):
        name = self.plugin["name"]
        self.assertEqual(name, PROGRAM)
        for relative in ("skills/%s/SKILL.md" % name, "bin/%s" % name, "bin/%s.ps1" % name):
            self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, relative)), relative)


class TestReadme(IsolatedCase):
    def test_readme_covers_every_required_section(self):
        readme = read("README.md")
        for heading in (
            "Quick start",
            "Why",
            "How it works",
            "Requirements",
            "Installation",
            "Learn more",
            "Upgrading",
            "Uninstalling",
            "Compatibility",
            "Contributing",
            "License",
        ):
            self.assertIn("\n## %s\n" % heading, readme, heading)

    def test_both_readmes_document_the_recommended_lineup(self):
        """The point of the tool is several models with different jobs."""
        for relative in ("README.md", "README.ja.md"):
            text = read(relative)
            for token in (
                "orchestrator",
                "architect",
                "implementer",
                "review_fixer",
                "dev-orchestra model list",
            ):
                self.assertIn(token, text, "%s: %s" % (relative, token))

    def test_readme_has_an_architecture_diagram(self):
        self.assertIn("```mermaid", read("README.md"))

    def test_both_readmes_document_every_plugin_install(self):
        for relative, untrusted in (
            ("README.md", "untrusted branch"),
            ("README.ja.md", "信頼できないブランチ"),
        ):
            text = read(relative)
            self.assertIn("/plugin marketplace add istb16/dev-orchestra", text, relative)
            self.assertIn("codex plugin marketplace add istb16/dev-orchestra", text, relative)
            self.assertIn("install.sh --antigravity", text, relative)
            self.assertIn("install.ps1 -Antigravity", text, relative)
            self.assertIn(untrusted, text, relative)

    def test_the_promise_names_what_it_leaves_out(self):
        named = (
            "`state record`",
            "`budget consume`",
            "`progress record`",
            "`run --job-file`",
            "`DEV_ORCHESTRA_MOCK_*`",
            "`DEV_ORCHESTRA_TEST_*`",
            "`DEV_ORCHESTRA_DELEGATED`",
            "`jobs/<id>.stop`",
            "`.ai/agy-prompt-*`",
            "`.tmp-*.part`",
            "`*.lock`",
            "`.ai/.gitignore`",
            "`review-run.log`",
            "`notes`",
            "`warnings`",
            "`projects.dir`",
            "`project-active.json`",
        )
        for readme, heading in (("README.md", "## Compatibility"), ("README.ja.md", "## 互換性")):
            text = section(read(readme), heading)
            for phrase in named:
                with self.subTest(document=readme, phrase=phrase):
                    self.assertIn(phrase, text)


class TestLinksInTheTree(IsolatedCase):
    """A project install made in the checkout puts a link to it inside it."""

    def setUp(self):
        super().setUp()
        self.link = ""

    def tearDown(self):
        # Before the temp tree goes, so that removing it cannot follow the link.
        if self.link and os.path.lexists(self.link):
            remove_link(self.link)
        super().tearDown()

    def make_tree(self):
        tree = os.path.join(self.tmp, "tree")
        os.makedirs(os.path.join(tree, "real"))
        self.link = os.path.join(tree, "loop")
        make_dir_link(self.link, tree)
        return tree, self.link

    def test_is_link_sees_the_link_and_not_the_directory(self):
        tree, link = self.make_tree()
        self.assertTrue(is_link(link))
        self.assertFalse(is_link(os.path.join(tree, "real")))

    def test_the_walks_do_not_follow_it(self):
        tree, _ = self.make_tree()
        seen = []
        for dirpath, dirnames, _ in os.walk(tree):
            dirnames[:] = _walked_dirs(dirpath, dirnames)
            seen.append(os.path.relpath(dirpath, tree))
        self.assertEqual(sorted(seen), [".", "real"])

    def test_the_copy_does_not_follow_a_link_in_the_tree(self):
        tree, _ = self.make_tree()
        copy = os.path.join(self.tmp, "copy")
        shutil.copytree(tree, copy, ignore=ignore_for_copy)
        self.assertEqual(os.listdir(copy), ["real"])

    def test_gitignore_keeps_local_config_and_artifacts_out(self):
        ignore = read(".gitignore")
        for pattern in (".ai/", ".dev-orchestra.yaml", "__pycache__/"):
            self.assertIn(pattern, ignore)

    def test_repository_contains_no_absolute_local_paths(self):
        """Nothing machine-specific should be committable."""
        offenders = []
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            # `.venv` is the development environment CONTRIBUTING sets up: ignored by
            # git, and full of the machine it was made on.
            dirnames[:] = _walked_dirs(dirpath, dirnames)
            for name in filenames:
                if not name.endswith((".py", ".md", ".yaml", ".yml", ".sh", ".ps1", ".json")):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8", errors="replace") as handle:
                    content = handle.read()
                if _has_local_path(content):
                    offenders.append(os.path.relpath(path, REPO_ROOT))
        self.assertEqual(offenders, [])


_MARKDOWN_LINK = re.compile(r"\]\(([^)#\s]+)")


class TestReadmeLinks(unittest.TestCase):
    """Moved from test_docs.py (#461): a relative link in a README must resolve on main."""

    READMES = ("README.md", "README.ja.md")

    def test_every_relative_link_in_the_readmes_resolves(self):
        for readme in self.READMES:
            for target in _MARKDOWN_LINK.findall(read(readme)):
                if "://" in target or target.startswith("mailto:"):
                    continue
                with self.subTest(readme=readme, target=target):
                    self.assertTrue(os.path.exists(os.path.join(REPO_ROOT, target)), target)


class TestEnvNames(unittest.TestCase):
    """``config_paths.ENV_NAMES`` is the one list of 2.0's own variables."""

    def test_the_package_names_exactly_the_listed_variables(self):
        from orchestra import config_paths

        found = set()
        package = os.path.join(REPO_ROOT, "scripts", "orchestra")
        for dirpath, dirnames, filenames in os.walk(package):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(dirpath, name), encoding="utf-8") as handle:
                    found.update(re.findall(r"DEV_ORCHESTRA2_[A-Z0-9_]*[A-Z0-9]", handle.read()))
        # ``DEV_ORCHESTRA2_MOCK_*`` in prose is the family, not a variable.
        found.discard("DEV_ORCHESTRA2_MOCK")
        self.assertEqual(found, set(config_paths.ENV_NAMES))

    def test_the_list_has_no_repeats(self):
        from orchestra import config_paths

        self.assertEqual(len(config_paths.ENV_NAMES), len(set(config_paths.ENV_NAMES)))


if __name__ == "__main__":
    unittest.main()
