"""``tests/import_closure.py``: the move list is the import closure of the 2.0 base (#461)."""

from __future__ import annotations

import os
import shutil
import tempfile
import textwrap
import unittest
from typing import Dict

import import_closure as ic


def make_package(files: Dict[str, str]) -> str:
    """A package in a temporary directory: relative path -> source."""
    root = tempfile.mkdtemp(prefix="closure-")
    package = os.path.join(root, "pkg")
    for relative, source in files.items():
        path = os.path.join(package, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(textwrap.dedent(source))
    return package


class TestTheClosure(unittest.TestCase):
    def package(self, files: Dict[str, str]) -> Dict[str, str]:
        directory = make_package(files)
        self.addCleanup(shutil.rmtree, os.path.dirname(directory), True)
        self.directory = directory
        return ic.module_files(directory)

    def test_every_kind_of_import_is_followed(self):
        """Top level, lazy, under TYPE_CHECKING, relative and absolute (N3)."""
        modules = self.package(
            {
                "__init__.py": "",
                "seed.py": """\
                    from typing import TYPE_CHECKING
                    from . import top

                    if TYPE_CHECKING:
                        from .typed import Thing


                    def later():
                        import pkg.lazy
                    """,
                "top.py": "from .sub import deep\n",
                "typed.py": "",
                "lazy.py": "",
                "sub/__init__.py": "",
                "sub/deep.py": "from .. import sibling\n",
                "sibling.py": "",
                "alone.py": "import json\n",
            }
        )
        reached, unresolved = ic.closure(["seed"], modules, "pkg")
        self.assertEqual(unresolved, [])
        self.assertEqual(
            reached,
            ["__init__", "lazy", "seed", "sibling", "sub.__init__", "sub.deep", "top", "typed"],
        )

    def test_from_dot_import_names_modules_and_not_attributes(self):
        modules = self.package(
            {
                "__init__.py": "VALUE = 1\n",
                "seed.py": "from . import a, b, VALUE\n",
                "a.py": "",
                "b.py": "",
                "c.py": "",
            }
        )
        reached, unresolved = ic.closure(["seed"], modules, "pkg")
        self.assertEqual(unresolved, [])
        self.assertEqual(reached, ["__init__", "a", "b", "seed"])

    def test_an_import_that_cannot_be_resolved_is_reported(self):
        modules = self.package({"__init__.py": "", "seed.py": "from .gone import x\nfrom ... import y\n"})
        _, unresolved = ic.closure(["seed", "missing"], modules, "pkg")
        self.assertIn("seed missing is not in the package", unresolved)
        self.assertIn("seed:1 imports gone", unresolved)
        self.assertIn("seed:2 goes above the package", unresolved)

    def test_another_package_name_is_not_followed(self):
        modules = self.package({"__init__.py": "", "seed.py": "import other.thing\nfrom other import x\n"})
        reached, unresolved = ic.closure(["seed"], modules, "pkg")
        self.assertEqual((reached, unresolved), (["seed"], []))

    def test_check_names_what_is_outside_and_what_is_missing(self):
        files = {name + ".py": "" for name in ic.SEEDS if "." not in name and name != "__init__"}
        files["__init__.py"] = ""
        files["providers/__init__.py"] = ""
        for name in ("base", "claude", "codex", "mock", "agy"):
            files["providers/%s.py" % name] = ""
        files["review.py"] = ""
        files["console.py"] = ""
        files["roles.py"] = ""
        files["push_guard.py"] = "from . import roles\n"
        files["worker.py"] = "from . import stray\n"
        files["stray.py"] = ""
        files["left_over.py"] = ""
        self.package(files)
        problems = ic.check(self.directory, "pkg")
        self.assertIn("left_over is in the package but outside the closure", problems)
        self.assertIn("stray is in the package but outside the closure", problems)
        self.assertIn("worker imports stray, which is outside the closure", problems)
        self.assertFalse([problem for problem in problems if "roles" in problem or "push_guard" in problem])
        os.remove(os.path.join(self.directory, "console.py"))
        self.assertIn("console is expected but missing", ic.check(self.directory, "pkg"))


class TestThePackage(unittest.TestCase):
    maxDiff = None

    def test_the_package_is_exactly_the_closure(self):
        """Every module PR 1 kept is reached from the base, and nothing else is left."""
        self.assertEqual(ic.check(ic.PACKAGE_DIR, ic.PACKAGE_NAME), [])

    def test_the_closure_resolves_every_import_of_the_package(self):
        modules = ic.module_files(ic.PACKAGE_DIR)
        reached, unresolved = ic.closure(ic.SEEDS, modules)
        self.assertEqual(unresolved, [])
        for name in (*ic.SEEDS, *ic.CARRIED, *ic.ADDED):
            resolved = name if name in modules else name + ".__init__"
            self.assertIn(resolved, modules, name)
        self.assertIn("review_snapshot", reached)


if __name__ == "__main__":
    unittest.main()
