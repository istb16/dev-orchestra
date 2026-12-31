#!/usr/bin/env python3
"""Every test that left main with 1.x, accounted for against the release it came from.

Section 2a of the T1 plan. The 1.x tests are read from a git revision
(``--against v1.6.0``), the 2.0 tests from the working tree. A test id that
is in the revision and not on main must be covered by a line of
``tests/removed_from_main.txt``, and the line must hold for the 1.x body:

- rule ``a``: the body runs a CLI command (``run_cli``, ``self.run_cli``,
  ``cli.main``, ``build_parser().parse_args``) whose subject module, from
  ``tests/command_subjects.txt``, is not on main;
- rule ``b``: the body refers to a module that is not on main;
- rule ``ab``: either, for a file or a class that left whole, whose tests
  each run a deleted command or refer to a deleted module;
- rule ``f``: the body reads a repository file that is not on main (the
  skill, an installer, a manifest, a reference): the subject is that path,
  which a string of the body names (the string parts of an ``os.path.join``
  read as one ``/``-separated path);
- rule ``m``: the test moved; the retargeted id is where it went;
- rule ``n``: the body reaches a name of a module that moved, and the module
  no longer defines it: the subject is ``<module>.<name>``. Nothing on main
  does what the test checked, so it needs no retargeted id.

Whatever the other rules, a body that also imports or patches a module that moved
needs a retargeted id, and that id must be a test (or a class, or a file) on
main. A module of ``REUSED`` has only its name in common with the 1.x one, so
it counts as deleted. The body is the test, everything of its class and of the file it calls
(``setUp`` included), the module-level names it reads, and so on. Every id of ``tests/ported_regressions.txt``
must be on main.

    python tests/port_accounting.py --against v1.6.0
    python tests/port_accounting.py --against v1.6.0 --report   # kept / removed per moved module

Standard library only; ``git`` is needed for ``--against``.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from typing import Callable, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.join(REPO_ROOT, "tests")
PACKAGE_DIR = os.path.join(REPO_ROOT, "scripts", "orchestra")

OLD_PACKAGE = "orchestrator"
NEW_PACKAGE = "orchestra"
OLD_PACKAGE_PATH = "scripts/orchestrator"

COMMAND_SUBJECTS = os.path.join(TESTS_DIR, "command_subjects.txt")
REMOVED = os.path.join(TESTS_DIR, "removed_from_main.txt")
REGRESSIONS = os.path.join(TESTS_DIR, "ported_regressions.txt")

RULES = ("a", "b", "ab", "f", "m", "n")

#: The tests that are about the port itself, which never count as a module's kept test.
INFRASTRUCTURE_TESTS = (
    "test_orchestra_imports.py",
    "test_import_closure.py",
    "test_isolation.py",
    "test_port_accounting.py",
)

#: 1.x module names 2.0 gave to new modules (T7): the 1.x module did not come back.
REUSED = frozenset({"project_store", "project_view"})

#: Options the 1.x CLI takes before the command, each with a value.
GLOBAL_OPTIONS = ("--cwd", "--workflow")


class AccountingError(Exception):
    pass


# --------------------------------------------------------------------------- committed files


def _lines(text: str) -> List[Tuple[int, str]]:
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            found.append((number, line.rstrip("\n")))
    return found


def read_command_subjects(text: str) -> Dict[Tuple[str, ...], str]:
    """``<command words>\\t<module>`` per line -> {words: module}."""
    subjects: Dict[Tuple[str, ...], str] = {}
    for number, line in _lines(text):
        fields = line.split("\t")
        if len(fields) != 2 or not fields[0].strip() or not fields[1].strip():
            raise AccountingError("command_subjects.txt:%d: expected <command>\\t<module>" % number)
        words = tuple(fields[0].split())
        if words in subjects:
            raise AccountingError("command_subjects.txt:%d: %s is listed twice" % (number, fields[0]))
        subjects[words] = fields[1].strip()
    return subjects


class Removal(NamedTuple):
    id: str
    rule: str
    subject: str
    retarget: str
    line: int


def read_removed(text: str) -> List[Removal]:
    entries: List[Removal] = []
    seen: Set[str] = set()
    for number, line in _lines(text):
        fields = line.split("\t")
        if len(fields) != 4:
            raise AccountingError("removed_from_main.txt:%d: expected four tab-separated fields" % number)
        test_id, rule, subject, retarget = (field.strip() for field in fields)
        if not test_id.startswith("tests/") or ".py" not in test_id:
            raise AccountingError("removed_from_main.txt:%d: %r is not a test id" % (number, test_id))
        if rule not in RULES:
            raise AccountingError(
                "removed_from_main.txt:%d: rule %r is not one of %s" % (number, rule, RULES)
            )
        if not subject:
            raise AccountingError("removed_from_main.txt:%d: no subject" % number)
        if rule == "m" and retarget == "-":
            raise AccountingError("removed_from_main.txt:%d: a moved test names where it went" % number)
        if test_id in seen:
            raise AccountingError("removed_from_main.txt:%d: %s is listed twice" % (number, test_id))
        seen.add(test_id)
        entries.append(Removal(test_id, rule, subject, retarget or "-", number))
    return entries


def read_regressions(text: str) -> List[str]:
    found = []
    for number, line in _lines(text):
        test_id = line.split("\t")[0].strip()
        if not test_id.startswith("tests/"):
            raise AccountingError("ported_regressions.txt:%d: %r is not a test id" % (number, test_id))
        found.append(test_id)
    return found


def read_file(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


# --------------------------------------------------------------------------- modules


def package_modules(package_dir: str = PACKAGE_DIR) -> Set[str]:
    """Dotted module names of the package, relative to it (``providers`` for its ``__init__``)."""
    found: Set[str] = set()
    for directory, dirs, files in os.walk(package_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in files:
            if name.endswith(".py"):
                relative = os.path.relpath(os.path.join(directory, name), package_dir)
                dotted = relative[: -len(".py")].replace(os.sep, ".")
                found.add(dotted[: -len(".__init__")] if dotted.endswith(".__init__") else dotted)
    found.discard("__init__")
    return found


def modules_from_paths(paths: Iterable[str], prefix: str = OLD_PACKAGE_PATH) -> Set[str]:
    """The same names, from repository paths such as ``scripts/orchestrator/x.py``."""
    found: Set[str] = set()
    for path in paths:
        path = path.replace("\\", "/")
        if not path.startswith(prefix + "/") or not path.endswith(".py"):
            continue
        dotted = path[len(prefix) + 1 : -len(".py")].replace("/", ".")
        found.add(dotted[: -len(".__init__")] if dotted.endswith(".__init__") else dotted)
    found.discard("__init__")
    return found


# --------------------------------------------------------------------------- reading a test file


class TestFile:
    """One test file parsed: its tests, what each reaches, and the names of its imports."""

    def __init__(self, relative: str, source: str, package: str) -> None:
        self.relative = relative
        self.package = package
        self.tree = ast.parse(source, filename=relative)
        self.classes: Dict[str, ast.ClassDef] = {}
        self.functions: Dict[str, ast.FunctionDef] = {}
        #: Module-level names bound by an assignment, such as a fixture's path.
        self.constants: Dict[str, ast.stmt] = {}
        for node in self.tree.body:
            if isinstance(node, ast.ClassDef):
                self.classes[node.name] = node
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[node.name] = node  # type: ignore[assignment]
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        self.constants[target.id] = node
        #: Module-level names bound to a package module, or to a name inside one.
        self.aliases: Dict[str, str] = self._aliases(self.tree.body)
        #: The other test files of the same tree, by relative path, for a base
        #: class or a helper imported from one of them; filled by ids_of().
        self.siblings: Dict[str, TestFile] = {}

    def _aliases(self, body: Sequence[ast.stmt]) -> Dict[str, str]:
        aliases: Dict[str, str] = {}
        for node in body:
            aliases.update(import_aliases(node, self.package))
        return aliases

    def test_ids(self) -> Dict[str, Tuple[Optional[str], str]]:
        """``tests/f.py::Class::test`` (or ``tests/f.py::test``) -> (class, test)."""
        ids: Dict[str, Tuple[Optional[str], str]] = {}
        for class_name, node in self.classes.items():
            for name in self._methods(node, local=True):
                if name.startswith("test"):
                    ids["%s::%s::%s" % (self.relative, class_name, name)] = (class_name, name)
        for name in self.functions:
            if name.startswith("test_"):
                ids["%s::%s" % (self.relative, name)] = (None, name)
        return ids

    def imported_from_sibling(self, name: str) -> Optional[Tuple["TestFile", str]]:
        """``(file, its name for it)`` when ``name`` is ``from test_x import ...`` of a parsed sibling."""
        for node in self.tree.body:
            if isinstance(node, ast.ImportFrom) and node.module and not node.level:
                sibling = self.siblings.get("tests/%s.py" % node.module)
                if sibling is None:
                    continue
                for alias in node.names:
                    if (alias.asname or alias.name) == name:
                        return sibling, alias.name
        return None

    def _methods(self, node: ast.ClassDef, local: bool = False) -> Dict[str, Tuple[ast.AST, "TestFile"]]:
        """The class's methods with the file each is in, those of its bases first.

        A base imported from another test file counts unless ``local``: the
        test ids are this file's own, as before, but a helper a base class
        holds is part of what a test runs.
        """
        methods: Dict[str, Tuple[ast.AST, TestFile]] = {}
        for base in node.bases:
            if not isinstance(base, ast.Name) or base.id == node.name:
                continue
            if base.id in self.classes:
                methods.update(self._methods(self.classes[base.id], local))
            elif not local:
                found = self.imported_from_sibling(base.id)
                if found and found[1] in found[0].classes:
                    sibling, name = found
                    methods.update(sibling._methods(sibling.classes[name]))
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                methods[item.name] = (item, self)
        return methods

    def reachable(self, class_name: Optional[str], test: str) -> List[Tuple[ast.AST, "TestFile"]]:
        """The test's body and whatever of the test files it calls, transitively, each with its file."""
        methods = self._methods(self.classes[class_name]) if class_name else {}
        start: List[Tuple[ast.AST, TestFile]] = []
        for fixture in ("setUp", "setUpClass", "asyncSetUp"):
            if fixture in methods:
                start.append(methods[fixture])
        start.append(methods[test] if class_name else (self.functions[test], self))
        seen: Set[int] = set()
        bodies: List[Tuple[ast.AST, TestFile]] = []
        queue = list(start)
        while queue:
            node, owner = queue.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            bodies.append((node, owner))
            for inner in ast.walk(node):
                if isinstance(inner, ast.Attribute) and isinstance(inner.value, ast.Name):
                    if inner.value.id in ("self", "cls"):
                        if inner.attr in methods:
                            queue.append(methods[inner.attr])
                        continue
                if isinstance(inner, ast.Name):
                    queue += owner._named(inner.id, class_name)
        # Class-level attributes are part of what the test runs with.
        if class_name:
            for item in self.classes[class_name].body:
                if isinstance(item, (ast.Assign, ast.AnnAssign)):
                    bodies.append((item, self))
        return bodies

    def _named(self, name: str, class_name: Optional[str]) -> List[Tuple[ast.AST, "TestFile"]]:
        """What ``name`` in this file stands for, when it is something of a test file."""
        if name in self.functions:
            return [(self.functions[name], self)]
        if name in self.classes and name != class_name:
            return [(self.classes[name], self)]
        if name in self.constants:
            return [(self.constants[name], self)]
        found = self.imported_from_sibling(name)
        if found:
            sibling, original = found
            if original in sibling.functions or original in sibling.constants:
                return sibling._named(original, None)
        return []


def import_aliases(node: ast.AST, package: str) -> Dict[str, str]:
    """Names an import statement binds to a module of ``package`` (or a name in one)."""
    aliases: Dict[str, str] = {}
    if isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            if parts[0] != package:
                continue
            if alias.asname:
                aliases[alias.asname] = ".".join(parts[1:]) or "__init__"
            else:
                aliases[parts[0]] = "__init__"
    elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
        parts = node.module.split(".")
        if parts[0] != package:
            return aliases
        base = ".".join(parts[1:])
        for alias in node.names:
            name = alias.asname or alias.name
            aliases[name] = "%s.%s" % (base, alias.name) if base else alias.name
    return aliases


def _script_imports(node: ast.AST, package: str) -> Dict[str, str]:
    """Names a top-level import binds to a module outside ``package``: name -> module.

    Which of them are scripts of the repository is not known here; rule f only
    asks whether its own path is among what the test reads.
    """
    found: Dict[str, str] = {}
    if isinstance(node, ast.Import):
        for alias in node.names:
            if "." not in alias.name and alias.name != package:
                found[alias.asname or alias.name] = alias.name
    elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
        if "." not in node.module and node.module != package:
            for alias in node.names:
                found[alias.asname or alias.name] = node.module
    elif (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "import_module"
        and node.value.args
        and isinstance(node.value.args[0], ast.Constant)
        and isinstance(node.value.args[0].value, str)
        and "." not in node.value.args[0].value
    ):
        # validate_skill = importlib.import_module("validate_skill")
        found[node.targets[0].id] = node.value.args[0].value
    return found


class Body(NamedTuple):
    commands: List[Tuple[Optional[str], ...]]
    #: Every package module the test refers to, imports included.
    modules: Set[str]
    #: Those it uses: an attribute of, or a name imported from, the module.
    used: Set[str]
    #: Every string constant it holds, for rule f.
    strings: FrozenSet[str] = frozenset()
    #: Every name and attribute it reads, for rule n.
    names: FrozenSet[str] = frozenset()


def _words(nodes: Iterable[ast.AST]) -> List[Optional[str]]:
    """Each argument as its constant string, or None where it is computed."""
    words: List[Optional[str]] = []
    for node in nodes:
        if isinstance(node, ast.Starred):
            break
        words.append(node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None)
    return words


def _argv_words(call: ast.Call) -> List[Optional[str]]:
    """The words a CLI call is given, as a list literal or as arguments."""
    if len(call.args) == 1 and isinstance(call.args[0], (ast.List, ast.Tuple)):
        return _words(call.args[0].elts)
    return _words(call.args)


def _literal_rows(node: ast.AST, assigned: Dict[str, ast.AST]) -> List[ast.AST]:
    """The rows of a literal list or tuple, or of a name assigned one."""
    if isinstance(node, ast.Name) and node.id in assigned:
        node = assigned[node.id]
    elif (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in ("self", "cls")
        and node.attr in assigned
    ):
        node = assigned[node.attr]  # a class attribute
    if isinstance(node, (ast.List, ast.Tuple)):
        return list(node.elts)
    return []


def _bound_argvs(bodies: Sequence[ast.AST]) -> Dict[str, List[List[ast.expr]]]:
    """Names a loop binds to each row of a literal: ``for argv in (["a"], ["b"])``.

    Also ``for label, argv in (("x", ["a"]), ...)``, and a literal the loop
    reads through a name assigned it, so ``run_cli(*argv)`` can be read.
    """
    assigned: Dict[str, ast.AST] = {}
    for body in bodies:
        for node in ast.walk(body):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                assigned[node.targets[0].id] = node.value
    bound: Dict[str, List[List[ast.expr]]] = {}
    for body in bodies:
        for node in ast.walk(body):
            if not isinstance(node, ast.For):
                continue
            for row in _literal_rows(node.iter, assigned):
                if isinstance(node.target, ast.Name) and isinstance(row, (ast.List, ast.Tuple)):
                    bound.setdefault(node.target.id, []).append(list(row.elts))
                elif isinstance(node.target, ast.Tuple) and isinstance(row, ast.Tuple):
                    for target, value in zip(node.target.elts, row.elts, strict=False):
                        if isinstance(target, ast.Name) and isinstance(value, (ast.List, ast.Tuple)):
                            bound.setdefault(target.id, []).append(list(value.elts))
    return bound


def _is_cli_call(call: ast.Call, cli_names: Set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id == "run_cli":
        return True
    if isinstance(func, ast.Attribute):
        if func.attr == "run_cli":
            return True
        if func.attr == "main" and isinstance(func.value, ast.Name) and func.value.id in cli_names:
            return True
        if func.attr == "parse_args" and isinstance(func.value, ast.Call):
            inner = func.value.func
            return isinstance(inner, ast.Attribute) and inner.attr == "build_parser"
    return False


def _callee(call: ast.Call) -> Optional[str]:
    """``f`` of ``f(...)``, ``self.f(...)`` or ``cls.f(...)``."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id in ("self", "cls")
    ):
        return func.attr
    return None


def _forwarders(bodies: Sequence[ast.AST], cli_names: Set[str]) -> Set[str]:
    """The reached helpers that hand their ``*argv`` on to the CLI as its words.

    ``def ok(self, *argv): run_cli(*argv)``, and ``def payload(self, *argv):
    self.ok(*argv, "--json")`` through it, so ``self.payload("project", "show")``
    runs ``project show``.
    """
    functions = [
        body
        for body in bodies
        if isinstance(body, (ast.FunctionDef, ast.AsyncFunctionDef)) and body.args.vararg is not None
    ]
    found: Set[str] = set()
    changed = True
    while changed:
        changed = False
        for function in functions:
            if function.name in found:
                continue
            vararg = function.args.vararg.arg  # type: ignore[union-attr]
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call) and node.args):
                    continue
                first = node.args[0]
                forwards = (
                    isinstance(first, ast.Starred)
                    and isinstance(first.value, ast.Name)
                    and first.value.id == vararg
                )
                if forwards and (_is_cli_call(node, cli_names) or _callee(node) in found):
                    found.add(function.name)
                    changed = True
                    break
    return found


def _is_path_join(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute) and func.attr == "join" and not isinstance(func.value, ast.Constant)
    )


def _trailing_constants(nodes: Sequence[ast.AST]) -> List[str]:
    """The string constants at the end of ``nodes``, in order."""
    found: List[str] = []
    for node in reversed(nodes):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            break
        found.insert(0, node.value)
    return found


def command_text(words: Sequence[Optional[str]], subjects: Dict[Tuple[str, ...], str]) -> str:
    """The command ``words`` run, for a message: its listed words, else its first."""
    command = command_of(words, subjects)
    return " ".join(command) if command else "?"


def command_of(
    words: Sequence[Optional[str]], subjects: Dict[Tuple[str, ...], str]
) -> Optional[Tuple[str, ...]]:
    """The command ``words`` run, without the global options; the longest listed match."""
    rest = list(words)
    while rest:
        first = rest[0]
        if first in GLOBAL_OPTIONS:
            rest = rest[2:]
        elif first is not None and first.startswith("--"):
            rest = rest[1:]
        else:
            break
    head: List[str] = []
    for word in rest[:4]:
        if word is None:
            break
        head.append(word)
    for length in range(len(head), 0, -1):
        if tuple(head[:length]) in subjects:
            return tuple(head[:length])
    return tuple(head[:1]) if head else None


def module_of(reference: str, modules: Set[str]) -> Optional[str]:
    """The longest dotted prefix of ``reference`` that is a module of ``modules``."""
    parts = reference.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in modules:
            return candidate
    return None


def analyse(test_file: TestFile, class_name: Optional[str], test: str, all_modules: Set[str]) -> Body:
    """The CLI commands and the package modules the test reaches."""
    reached = test_file.reachable(class_name, test)
    bodies = [body for body, _owner in reached]
    # One table for all the files reached: two test files that call a module
    # different names would need one per file, and these do not.
    aliases: Dict[str, str] = {}
    for owner in dict.fromkeys(owner for _body, owner in reached):
        if owner is not test_file:
            aliases.update(owner.aliases)
    aliases.update(test_file.aliases)
    for body in bodies:
        for node in ast.walk(body):
            aliases.update(import_aliases(node, test_file.package))
    cli_names = {name for name, target in aliases.items() if target == "cli"} | {"cli"}
    argvs = _bound_argvs(bodies)
    forwarders = _forwarders(bodies, cli_names)
    # A script beside the package, imported by its own name (validate_skill),
    # is read as its file: a test that uses it reads scripts/<name>.py.
    scripts: Dict[str, str] = {}
    for owner in dict.fromkeys(owner for _body, owner in reached):
        for node in owner.tree.body:
            scripts.update(_script_imports(node, test_file.package))
    commands: List[Tuple[Optional[str], ...]] = []
    imported: Set[str] = set()
    used: Set[str] = set()
    strings: Set[str] = set()
    names: Set[str] = set()
    dotted = re.compile(r"\b%s((?:\.\w+)+)" % re.escape(test_file.package))
    path_form = re.compile(r"scripts/%s/(\w+)\.py" % re.escape(test_file.package))

    def target_of(name: str, attribute: Optional[str] = None) -> Optional[str]:
        target = aliases[name]
        if target == "__init__":  # `import orchestrator`: the attribute is the module
            return module_of(attribute, all_modules) if attribute else None
        if attribute is not None:
            return module_of("%s.%s" % (target, attribute), all_modules) or module_of(target, all_modules)
        return module_of(target, all_modules)

    for body in bodies:
        for node in ast.walk(body):
            if isinstance(node, ast.Call) and _is_cli_call(node, cli_names):
                words = _argv_words(node)
                if any(word is not None for word in words):
                    commands.append(tuple(words))
                elif node.args:
                    first = node.args[0]
                    name = first.value if isinstance(first, ast.Starred) else first
                    if isinstance(name, ast.Name):
                        for row in argvs.get(name.id, ()):
                            commands.append(tuple(_words(row)))
            elif isinstance(node, ast.Call) and _callee(node) in forwarders:
                words = _words(node.args)
                if any(word is not None for word in words):
                    commands.append(tuple(words))
            if isinstance(node, ast.Call) and _is_path_join(node):
                # os.path.join(ROOT, "skills", "x", "SKILL.md") reads skills/x/SKILL.md.
                parts = _trailing_constants(node.args)
                if len(parts) > 1:
                    strings.add("/".join(parts))
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in import_aliases(node, test_file.package).values():
                    found = module_of(target, all_modules)
                    if found:
                        imported.add(found)
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in aliases
            ):
                found = target_of(node.value.id, node.attr)
                if found:
                    used.add(found)
            elif isinstance(node, ast.Name) and node.id in scripts and node.id not in aliases:
                strings.add("scripts/%s.py" % scripts[node.id])
            elif isinstance(node, ast.Name) and node.id in aliases:
                target = aliases[node.id]
                found = target_of(node.id)
                # A module bound to a name is used through its attributes,
                # counted above; a name imported from a module is a use itself.
                if found and module_of(target, all_modules) != target:
                    used.add(found)
                elif found:
                    imported.add(found)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.add(node.value)
                for match in dotted.finditer(node.value):
                    found = module_of(match.group(1)[1:], all_modules)
                    if found:
                        used.add(found)
                for match in path_form.finditer(node.value):
                    if match.group(1) in all_modules:
                        used.add(match.group(1))
    return Body(commands, imported | used, used, frozenset(strings), frozenset(names))


# --------------------------------------------------------------------------- reading the two trees


def git(args: Sequence[str]) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if completed.returncode != 0:
        raise AccountingError("git %s: %s" % (" ".join(args), completed.stderr.strip()))
    return completed.stdout


def revision_files(revision: str) -> Tuple[Dict[str, str], Set[str]]:
    """The test files of ``revision`` (relative path -> source) and its package modules."""
    listing = git(["ls-tree", "-r", "--name-only", revision]).splitlines()
    tests = {
        path: git(["show", "%s:%s" % (revision, path)])
        for path in listing
        if re.fullmatch(r"tests/test_\w+\.py", path)
    }
    return tests, modules_from_paths(listing)


def working_files(tests_dir: str = TESTS_DIR) -> Dict[str, str]:
    found = {}
    for name in sorted(os.listdir(tests_dir)):
        if re.fullmatch(r"test_\w+\.py", name):
            found["tests/%s" % name] = read_file(os.path.join(tests_dir, name))
    return found


def ids_of(
    files: Dict[str, str], package: str
) -> Tuple[Dict[str, TestFile], Dict[str, Tuple[str, Optional[str], str]]]:
    parsed: Dict[str, TestFile] = {}
    ids: Dict[str, Tuple[str, Optional[str], str]] = {}
    for relative, source in files.items():
        test_file = TestFile(relative, source, package)
        parsed[relative] = test_file
        test_file.siblings = parsed
        for test_id, (class_name, test) in test_file.test_ids().items():
            ids[test_id] = (relative, class_name, test)
    return parsed, ids


def repository_has(path: str) -> bool:
    """Whether ``path``, relative to the repository and ``/``-separated, is in the working tree."""
    return os.path.lexists(os.path.join(REPO_ROOT, *path.split("/")))


def module_defines(module: str, name: str) -> bool:
    """Whether the package module ``module`` defines ``name`` at its top level."""
    tree = ast.parse(read_file(os.path.join(PACKAGE_DIR, *module.split(".")) + ".py"))
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return True
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            return True
    return False


def exists_on_main(test_id: str, main_ids: Iterable[str], main_files: Iterable[str]) -> bool:
    """A test, a class or a file on main."""
    if test_id in main_files:
        return True
    return any(found == test_id or found.startswith(test_id + "::") for found in main_ids)


def covering(test_id: str, removals: Sequence[Removal]) -> Optional[Removal]:
    """The most specific line of ``removals`` that covers ``test_id``."""
    best: Optional[Removal] = None
    for removal in removals:
        if test_id == removal.id or test_id.startswith(removal.id + "::"):
            if best is None or len(removal.id) > len(best.id):
                best = removal
    return best


class Accounting(NamedTuple):
    problems: List[str]
    kept: Dict[str, int]
    removed: Dict[str, int]


def account(
    old_files: Dict[str, str],
    old_modules: Set[str],
    new_files: Dict[str, str],
    new_modules: Set[str],
    subjects: Dict[Tuple[str, ...], str],
    removals: Sequence[Removal],
    regressions: Sequence[str],
    on_main: Optional[Callable[[str], bool]] = None,
    defines: Optional[Callable[[str, str], bool]] = None,
) -> Accounting:
    """Check ``removals`` against the 1.x tests; count kept and removed tests per moved module.

    ``on_main`` says whether a repository path is on main, for rule f: the
    working tree by default. ``defines`` says whether a module on main defines
    a name, for rule n: its file by default.
    """
    on_main = on_main or repository_has
    defines = defines or module_defines
    problems: List[str] = []
    moved = (old_modules & new_modules) - REUSED
    deleted = old_modules - moved
    old_parsed, old_ids = ids_of(old_files, OLD_PACKAGE)
    new_parsed, new_ids = ids_of(new_files, NEW_PACKAGE)
    kept = dict.fromkeys(sorted(moved), 0)
    removed = dict.fromkeys(sorted(moved), 0)
    used: Set[str] = set()

    for test_id in sorted(set(old_ids) - set(new_ids)):
        relative, class_name, test = old_ids[test_id]
        removal = covering(test_id, removals)
        if removal is None:
            problems.append("%s disappeared and is not in removed_from_main.txt" % test_id)
            continue
        used.add(removal.id)
        body = analyse(old_parsed[relative], class_name, test, old_modules)
        for module in body.modules & moved:
            removed[module] += 1
        problems += _judge(
            test_id, removal, body, subjects, deleted, moved, new_ids, new_files, on_main, defines
        )

    for removal in removals:
        if removal.id not in used:
            if exists_on_main(removal.id, new_ids, new_files):
                problems.append("removed_from_main.txt:%d: %s is still on main" % (removal.line, removal.id))
            elif not any(found == removal.id or found.startswith(removal.id + "::") for found in old_ids):
                problems.append("removed_from_main.txt:%d: %s is not a 1.x test" % (removal.line, removal.id))

    for regression in regressions:
        if not exists_on_main(regression, new_ids, new_files):
            problems.append("ported_regressions.txt: %s is not on main" % regression)

    for _test_id, (relative, class_name, test) in sorted(new_ids.items()):
        if os.path.basename(relative) in INFRASTRUCTURE_TESTS:
            continue
        for module in analyse(new_parsed[relative], class_name, test, new_modules).used:
            if module in kept:
                kept[module] += 1
    return Accounting(problems, kept, removed)


def _judge(
    test_id: str,
    removal: Removal,
    body: Body,
    subjects: Dict[Tuple[str, ...], str],
    deleted: Set[str],
    moved: Set[str],
    new_ids: Dict[str, Tuple[str, Optional[str], str]],
    new_files: Dict[str, str],
    on_main: Callable[[str], bool],
    defines: Callable[[str, str], bool],
) -> List[str]:
    where = "%s (removed_from_main.txt:%d)" % (test_id, removal.line)
    problems: List[str] = []
    if removal.rule == "f":
        path = removal.subject.rstrip("/")
        if not any(path in text for text in body.strings):
            problems.append("%s: rule f names %r, which it does not read" % (where, removal.subject))
        elif on_main(path):
            problems.append("%s: rule f names %r, which is still on main" % (where, removal.subject))
    if removal.rule == "n":
        module, _, name = removal.subject.rpartition(".")
        if module not in body.modules & moved or name not in body.names:
            problems.append("%s: rule n names %r, which it does not reach" % (where, removal.subject))
        elif defines(module, name):
            problems.append("%s: rule n names %r, which is still on main" % (where, removal.subject))
        return problems
    found_commands = []
    for words in body.commands:
        command = command_of(words, subjects)
        if command is not None and subjects.get(command) in deleted:
            found_commands.append(" ".join(command))
    found_modules = sorted(body.modules & deleted)
    shown = "it refers to: %s; it runs: %s" % (
        ", ".join(sorted(body.modules)) or "nothing",
        "; ".join(sorted({command_text(words, subjects) for words in body.commands})) or "nothing",
    )
    if removal.rule == "a":
        if not found_commands:
            problems.append(
                "%s: rule a, but it runs no command whose subject is deleted (%s)" % (where, shown)
            )
        elif removal.subject != "any" and removal.subject not in found_commands:
            problems.append("%s: rule a names %r, which it does not run" % (where, removal.subject))
    elif removal.rule == "b":
        if not found_modules:
            problems.append("%s: rule b, but it refers to no deleted module (%s)" % (where, shown))
        elif removal.subject != "any" and removal.subject not in found_modules:
            problems.append("%s: rule b names %r, which it does not refer to" % (where, removal.subject))
    elif removal.rule == "ab" and not found_commands and not found_modules:
        problems.append(
            "%s: rule ab, but it neither runs a deleted command nor refers to a deleted module (%s)"
            % (where, shown)
        )
    needs_target = removal.rule == "m" or bool(body.modules & moved)
    if needs_target:
        if removal.retarget == "-":
            problems.append(
                "%s: it uses %s, which moved, so it needs a retargeted id"
                % (where, ", ".join(sorted(body.modules & moved)) or "moved code")
            )
        elif not exists_on_main(removal.retarget, new_ids, new_files):
            problems.append("%s: the retargeted id %s is not on main" % (where, removal.retarget))
    return problems


def render_report(accounting: Accounting) -> str:
    lines = ["%-28s %6s %8s" % ("moved module", "kept", "removed")]
    for module in sorted(accounting.kept):
        lines.append("%-28s %6d %8d" % (module, accounting.kept[module], accounting.removed[module]))
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None, out: Callable[[str], object] = sys.stdout.write) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--against", required=True, help="the 1.x revision the tests came from, e.g. v1.6.0")
    parser.add_argument("--report", action="store_true", help="print kept and removed tests per moved module")
    args = parser.parse_args(argv)
    try:
        subjects = read_command_subjects(read_file(COMMAND_SUBJECTS))
        removals = read_removed(read_file(REMOVED))
        regressions = read_regressions(read_file(REGRESSIONS))
        old_files, old_modules = revision_files(args.against)
    except (AccountingError, OSError) as exc:
        sys.stderr.write("port_accounting: %s\n" % exc)
        return 2
    accounting = account(
        old_files, old_modules, working_files(), package_modules(), subjects, removals, regressions
    )
    if args.report:
        out(render_report(accounting))
    for problem in accounting.problems:
        sys.stderr.write("port_accounting: %s\n" % problem)
    if not accounting.problems:
        out("port_accounting: every removed test is accounted for\n")
    return 1 if accounting.problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
