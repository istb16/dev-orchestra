"""Nothing on main reaches the 1.x package (N1), and the blocker holds in this process (N2)."""

from __future__ import annotations

import ast
import os
import re
import sys
import unittest
from typing import Iterable, List, Set, Tuple

from helpers import REPO_ROOT, SCRIPTS_DIR

OLD = "orchestrator"

#: What N1 scans: the package, the tests, the hooks, the entry and the live smoke.
SCANNED = (
    os.path.join(SCRIPTS_DIR, "orchestra"),
    os.path.join(REPO_ROOT, "tests"),
    os.path.join(SCRIPTS_DIR, "hooks"),
    os.path.join(SCRIPTS_DIR, "dev_orchestra2.py"),
    os.path.join(SCRIPTS_DIR, "smoke_live.py"),
)

#: A dotted name under the old package, or its directory.
_DOTTED = re.compile(r"\b%s(\.\w+)+" % OLD)

#: What a configuration path may name after the bare role key, as
#: ``orchestrator.model_tiers.light.provider`` does: the keys of a role
#: (``config_validation``'s role schema). That is the role, not the package.
ROLE_SETTINGS = ("provider", "model", "options", "model_tiers")
_PATH = re.compile(r"scripts[/\\]%s\b" % OLD)

#: The strings N1 allows, by file. None yet: a file whose fixtures name 1.x
#: paths on purpose is listed in FIXTURE_PATHS instead.
ALLOWED: Set[Tuple[str, str]] = set()

#: Files whose fixture plans name ``scripts/orchestrator/...`` files on
#: purpose: as plan text (test_units' scope checks, test_review's plan
#: paths), or as where a 1.6.0 bug was (test_baseline_scope). Only the path
#: form is allowed there; an import or a dotted name is not.
FIXTURE_PATHS = ("tests/test_units.py", "tests/test_review.py", "tests/test_baseline_scope.py")

#: Files that are about the 1.x package itself: the accounting that reads the
#: 1.x tests, and these scans, which must name it to refuse it.
ALLOWED_FILES = (
    "tests/port_accounting.py",
    "tests/test_isolation.py",
    "tests/test_port_accounting.py",
    "tests/test_orchestra_imports.py",
)


def python_files(paths: Iterable[str]) -> List[str]:
    found = []
    for path in paths:
        if os.path.isfile(path):
            found.append(path)
            continue
        for directory, dirs, files in os.walk(path):
            dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "fixtures"))
            found.extend(os.path.join(directory, name) for name in sorted(files) if name.endswith(".py"))
    return found


def relative(path: str) -> str:
    return os.path.relpath(path, REPO_ROOT).replace(os.sep, "/")


#: Calls whose first argument is a module name: an import, a lookup of one, or a run of one.
_MODULE_CALLS = ("__import__", "import_module", "find_spec", "find_loader", "run_module")
#: The ``sys.modules`` methods that take a module name.
_MODULES_METHODS = ("get", "pop", "setdefault", "__getitem__", "__contains__")


def _names_old(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.split(".")[0] == OLD


def _is_sys_modules(node: ast.AST) -> bool:
    """``sys.modules``, or a bare ``modules`` imported from ``sys``."""
    if isinstance(node, ast.Attribute):
        return node.attr == "modules" and isinstance(node.value, ast.Name) and node.value.id == "sys"
    return isinstance(node, ast.Name) and node.id == "modules"


def _module_findings(node: ast.AST, where: str) -> List[str]:
    """Where ``node`` names the 1.x package as a module: imported, looked up or run.

    A bare ``"orchestrator"`` here is the module; the role key of the same
    name is a plain string anywhere else, and passes.
    """
    line = getattr(node, "lineno", 0)
    if isinstance(node, ast.Import):
        names = [alias.name for alias in node.names if alias.name.split(".")[0] == OLD]
        return ["%s:%d: import %s" % (where, line, name) for name in names]
    if isinstance(node, ast.ImportFrom):
        if (node.module or "").split(".")[0] == OLD and not node.level:
            return ["%s:%d: from %s import" % (where, line, node.module)]
        return []
    if isinstance(node, ast.Call):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        first = node.args[0] if node.args else None
        if first is None or not _names_old(first):
            return []
        value = first.value  # type: ignore[attr-defined]
        if name in _MODULE_CALLS:
            return ["%s:%d: %s(%r)" % (where, line, name, value)]
        if isinstance(func, ast.Attribute) and name in _MODULES_METHODS and _is_sys_modules(func.value):
            return ["%s:%d: sys.modules.%s(%r)" % (where, line, name, value)]
        return []
    if isinstance(node, ast.Subscript) and _is_sys_modules(node.value) and _names_old(node.slice):
        return ["%s:%d: sys.modules[%r]" % (where, line, node.slice.value)]  # type: ignore[attr-defined]
    if isinstance(node, ast.Compare) and _names_old(node.left):
        if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops) and any(
            _is_sys_modules(right) for right in node.comparators
        ):
            return ["%s:%d: %r in sys.modules" % (where, line, node.left.value)]  # type: ignore[attr-defined]
    return []


def findings(source: str, where: str, imports_only: bool = False) -> List[str]:
    """What in ``source`` reaches the 1.x package: one line per finding.

    ``imports_only``: only where it is imported, looked up or run as a module,
    for a file that has to name the package in its strings.
    """
    found: List[str] = []
    for node in ast.walk(ast.parse(source, where)):
        line = getattr(node, "lineno", 0)
        found += _module_findings(node, where)
        if imports_only:
            continue
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name == "join" and any(
                isinstance(arg, ast.Constant) and arg.value == OLD for arg in node.args
            ):
                found.append("%s:%d: a path joined with %r" % (where, line, OLD))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if (where, node.value) in ALLOWED:
                continue
            dotted = [
                match
                for match in _DOTTED.finditer(node.value)
                if match.group(0).split(".")[1] not in ROLE_SETTINGS
            ]
            path = None if where in FIXTURE_PATHS else _PATH.search(node.value)
            for match in (*dotted[:1], path):
                if match:
                    found.append("%s:%d: the string names %s" % (where, line, match.group(0)))
                    break
    return found


class TestTheScan(unittest.TestCase):
    """The scan itself, on inputs with a known answer."""

    def test_each_way_of_reaching_the_old_package_is_found(self):
        source = "\n".join(
            (
                "import orchestrator",
                "import orchestrator.cli as cli",
                "from orchestrator import doctor",
                "from orchestrator.providers import base",
                "__import__('orchestrator.cli')",
                "importlib.import_module('orchestrator')",
                "X = 'orchestrator.providers.base'",
                "Y = 'see scripts/orchestrator/cli.py'",
                "Z = os.path.join(ROOT, 'scripts', 'orchestrator')",
                "importlib.util.find_spec('orchestrator')",
                "find_spec('orchestrator.cli')",
                "sys.modules['orchestrator']",
                "sys.modules.get('orchestrator')",
                "sys.modules.pop('orchestrator.cli', None)",
                "loaded = 'orchestrator' in sys.modules",
                "runpy.run_module('orchestrator')",
            )
        )
        lines = {int(finding.split(":")[1]) for finding in findings(source, "x.py")}
        self.assertEqual(lines, set(range(1, 17)))

    def test_imports_only_still_finds_every_import_and_lookup(self):
        source = "\n".join(
            (
                "import orchestrator",
                "from orchestrator import doctor",
                "importlib.util.find_spec('orchestrator')",
                "sys.modules['orchestrator']",
                "X = 'orchestrator.providers.base'",
                "Y = 'see scripts/orchestrator/cli.py'",
            )
        )
        lines = {int(finding.split(":")[1]) for finding in findings(source, "x.py", imports_only=True)}
        self.assertEqual(lines, {1, 2, 3, 4})

    def test_the_bare_role_key_and_the_new_package_pass(self):
        source = "\n".join(
            (
                "ROLE = 'orchestrator'",
                "KEY = 'orchestrator.model_tiers.light.provider'",
                "PATH = 'orchestrator.provider'",
                "ROLES = {'orchestrator': 'claude'}",
                "import orchestra.cli",
                "from orchestra import doctor",
                "NOTE = 'the orchestrator decides'",
                "from . import orchestrator_notes",
                "seat = config['roles'].get('orchestrator')",
                "if role == 'orchestrator': pass",
                "'orchestrator' in roles",
                "sys.modules['orchestra']",
                "importlib.util.find_spec('orchestra.workspace')",
            )
        )
        self.assertEqual(findings(source, "x.py"), [])


class TestNothingReachesTheOldPackage(unittest.TestCase):
    maxDiff = None

    def test_n1_scan(self):
        found: List[str] = []
        for path in python_files(SCANNED):
            where = relative(path)
            with open(path, encoding="utf-8") as handle:
                # A file allowed to name the package may still not import it.
                found += findings(handle.read(), where, imports_only=where in ALLOWED_FILES)
        if found:
            self.fail(_grouped(found))


def _grouped(found: List[str]) -> str:
    """A file that still imports the old package as one line; every other finding in full."""
    importing: dict = {}
    for finding in found:
        if ": import " in finding or ": from " in finding:
            where = finding.split(":")[0]
            importing[where] = importing.get(where, 0) + 1
    lines = [
        "%s: %d findings; it still imports %s"
        % (where, sum(1 for f in found if f.startswith(where + ":")), OLD)
        for where in sorted(importing)
    ]
    lines += [finding for finding in found if finding.split(":")[0] not in importing]
    return "\n" + "\n".join(lines)


#: Where 2.0's own text lives: what it prints names its own commands.
PACKAGE_SOURCES = (
    os.path.join(SCRIPTS_DIR, "orchestra"),
    os.path.join(SCRIPTS_DIR, "hooks"),
    os.path.join(SCRIPTS_DIR, "dev_orchestra2.py"),
)

#: A command of 1.x written out, as a message would tell the user to run it:
#: `` `dev-orchestra config set …` `` or "run dev-orchestra with …". 2.0's own
#: name (``dev-orchestra2``) and a mention of the project or of 1.x's name in
#: a docstring (````dev-orchestra````) pass.
_ONE_X_COMMAND = re.compile(r"(?:(?<!`)`|\b[Rr]un )dev-orchestra(?![\w.`-])")


def one_x_commands(source: str, where: str) -> List[str]:
    """Where ``source`` tells the user to run 1.x's binary rather than ``PROGRAM``."""
    return [
        "%s:%d: %s" % (where, number, line.strip())
        for number, line in enumerate(source.splitlines(), 1)
        if _ONE_X_COMMAND.search(line)
    ]


class TestNoOneXCommandInThePackage(unittest.TestCase):
    """A remedy that names ``dev-orchestra …`` would change 1.x beside an installed 2.0."""

    def test_the_scan_finds_a_literal_command_and_passes_the_new_name(self):
        source = "\n".join(
            (
                "A = 'run `dev-orchestra config set --scope global x y`'",
                "B = 'Run dev-orchestra with a python.org Python'",
                "C = 'run `%s config set` instead' % PROGRAM",
                "D = 'run `dev-orchestra2 model list`'",
                "E = 'dev-orchestra 2.0 is under development'",
                "F = 'run dev-orchestra2 with a Python'",
                "G = '1.x is ``dev-orchestra``, apart from 2.0'",
            )
        )
        lines = {int(finding.split(":")[1]) for finding in one_x_commands(source, "x.py")}
        self.assertEqual(lines, {1, 2})

    def test_no_message_names_the_one_x_binary(self):
        found: List[str] = []
        for path in python_files(PACKAGE_SOURCES):
            with open(path, encoding="utf-8") as handle:
                found += one_x_commands(handle.read(), relative(path))
        if found:
            self.fail("\n" + "\n".join(found))


class TestTheBlockerInThisProcess(unittest.TestCase):
    def test_importing_the_old_package_fails(self):
        for name in (OLD, OLD + ".cli", OLD + ".providers.base"):
            with self.subTest(name=name), self.assertRaises(ModuleNotFoundError):
                __import__(name)
        self.assertFalse([name for name in sys.modules if name.split(".")[0] == OLD])

    def test_the_new_package_still_imports(self):
        import orchestra.workspace

        self.assertTrue(orchestra.workspace.__file__.startswith(os.path.join(SCRIPTS_DIR, "orchestra")))


if __name__ == "__main__":
    unittest.main()
