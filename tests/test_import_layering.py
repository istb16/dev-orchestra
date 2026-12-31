"""Which module of the package may import which, and when.

From test_skill.py's TestImportLayering and TestImportCheckers, which left
with 1.x (#461): the rules hold for the modules that moved. The entry modules
1.x checked a user adapter against (``cli``, ``doctor``, ``wizard`` ...)
stayed with it; the 2.0 worker is the entry here.
"""

from __future__ import annotations

import ast
import os
import pkgutil
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor

from helpers import SCRIPTS_DIR, USER_ADAPTER_SOURCE, IsolatedCase, user_adapter_source

import orchestra

PACKAGE_DIR = os.path.join(SCRIPTS_DIR, "orchestra")

#: Modules that must import without loading the provider registry, whose
#: bootstrap runs the user's adapters.
_REGISTRY_FREE = (
    "activity",
    "atomic_file",
    "workspace",
    "optimization",
    "review_common",
    "config",
    "config_common",
    "config_paths",
    "config_keys",
    "config_reviewers",
    "config_seats",
    "config_validation",
    "execution",
    "execution_common",
    "execution_drain",
    "execution_launch",
    "execution_tree",
    "presets",
    "verified",
    "context",
    "review_snapshot",
    "review_plan",
    "plan_text",
    "review_round_context",
    "review_coverage",
)

#: Imports allowed inside a function, as ``(file, outermost function, module
#: as written)``. Each needs a reason comment.
_ALLOWED = {
    # Windows only.
    ("atomic_file.py", "_kernel32", "ctypes"),
    ("atomic_file.py", "_kernel32", "ctypes.wintypes"),
    ("atomic_file.py", "_rename_by_handle", "ctypes"),
    ("clocks.py", "_windows_awake_clock", "ctypes"),
    ("execution_tree.py", "pid_alive", "ctypes"),
    ("execution_tree.py", "process_started", "ctypes"),
    ("workspace.py", "_read_shared", "ctypes"),
    ("workspace.py", "_read_shared", "msvcrt"),
    ("workspace.py", "_try_os_lock", "msvcrt"),
    ("workspace.py", "_os_unlock", "msvcrt"),
    # POSIX only.
    ("workspace.py", "_try_os_lock", "fcntl"),
    ("workspace.py", "_os_unlock", "fcntl"),
    ("worktrees.py", "_link", "_winapi"),
    # Plugin loading.
    ("providers/__init__.py", "_bootstrap", ".agy"),
    ("providers/__init__.py", "_bootstrap", ".claude"),
    ("providers/__init__.py", "_bootstrap", ".codex"),
    ("providers/__init__.py", "_bootstrap", ".mock"),
    # The registry and presets both need config complete before they load.
    ("config_paths.py", "user_providers_hint", ".providers"),
    ("config.py", "_compose", ".presets"),
    ("config.py", "root", ".workspace"),
    ("config.py", "load", ".presets"),
    ("config.py", "without_project", ".presets"),
    # home_state reaches the registry; only a file with ``tests.repositories`` needs it.
    ("config.py", "tests_settings", ".home_state"),
    ("config_validation.py", "validate", ".presets"),
    ("config_validation.py", "validate", ".providers"),
    ("config_validation.py", "_validate_role_options", ".providers"),
    ("config_validation.py", "_validate_effort", ".providers"),
    ("config.py", "idle_timeout", ".providers"),
    # Initialisation order: the registry runs the user adapters.
    ("presets.py", "user_fit", ".providers"),
    ("presets.py", "_named_fit", ".providers"),
    ("presets.py", "installed_providers", ".providers"),
    ("presets.py", "suggestion_provider", ".providers"),
    # The 2.0 entry loads only what the command asked for: ``--version`` and
    # the worker load no stage, ``status`` and ``jobs`` no stage module.
    ("commands.py", "main", ".worker"),
    ("commands.py", "dispatch", ".stage_context"),
    ("commands.py", "_handle", ".stages_design"),
    ("commands.py", "_status_or_jobs", ".status"),
    # ``hooks`` and ``--version`` load no records (T3).
    ("commands.py", "main", ".records"),
    ("commands.py", "main", ".workspace"),
    ("commands.py", "dispatch", ".interventions"),
    ("commands.py", "_conclude", ".interventions"),
    ("commands.py", "_conclude", ".records"),
    ("commands.py", "_conclude", ".status"),
    ("commands.py", "_intervene", ".interventions"),
    ("commands.py", "_intervene", ".records"),
    ("commands.py", "_intervene", ".console"),
    ("stage_gate.py", "human_gate_refusal", ".peers"),
    # Only a worker that concludes reads the status view.
    ("stage_worker.py", "_view", ".status"),
    ("worker.py", "main", ".records"),
    # Only ``implement``, ``test``, ``fix`` and ``stop clear`` load the build stages,
    # and only ``review``, code ``triage`` and ``accept`` the review stages.
    ("commands.py", "_build", ".stages_build"),
    ("commands.py", "_review", ".stages_review"),
    # Only ``review range`` and ``release`` load the range engine, and only a
    # triaged finding of a sweep changes its ``sweep.json`` (T5).
    ("commands.py", "_review", ".sweep_file"),
    ("commands.py", "_review", ".release"),
    ("commands.py", "_range_or_release", ".interventions"),
    ("commands.py", "_range_or_release", ".range_review"),
    ("commands.py", "_range_or_release", ".release"),
    # Only ``doctor`` loads its checks, and only ``report metrics`` the
    # metrics and the scorecard; a ``doctor`` whose context does not open
    # still reports through them.
    ("commands.py", "dispatch", ".health"),
    ("commands.py", "_report_or_doctor", ".health"),
    ("commands.py", "_report_or_doctor", ".metrics"),
    # A single run never needs the stage handlers.
    ("worker.py", "_main", ".stage_worker"),
    # Cycle: stage_worker imports stages_design.
    ("stages_design.py", "detach_stage", ".stage_worker"),
    # Only ``drive`` loads the driver; it reads the frozen test commands only for a pick of ``test``.
    ("commands.py", "_handle", ".drive"),
    ("drive.py", "infra", ".cast"),
    # Only ``gates.level: A`` reads the cast before each step (T6), and shows it at the approval (T8).
    ("drive.py", "_cast", ".cast"),
    ("drive.py", "_infeasible", ".casting"),
    ("drive.py", "_with_cast", ".casting"),
    # Only ``cast set`` changes a cast by hand, and only a judge run loads the scorecard (T6).
    ("commands.py", "_handle", ".cast_cmd"),
    ("cast_judge.py", "_stats", ".perspective_stats"),
    # Only ``config`` loads what shows and writes the settings.
    ("commands.py", "_handle", ".config_cmd"),
    # Only ``project`` and ``task`` load their handlers (T7); the guard loads ``project_store`` too.
    ("commands.py", "_handle", ".project_commands"),
    ("commands.py", "_end_task", ".project_accept"),
    # Cycle: project_cost reaches status, which imports interventions.
    ("interventions.py", "_refresh_project", ".project_cost"),
    # Only ``start`` asks which Project's task a worktree has.
    ("commands.py", "dispatch", ".project_start"),
    # The stage table stays free of the package but for one read of the configuration.
    ("pipeline.py", "run_seconds", ".config"),
    # Cycle: stages_build imports stages_design.
    ("stages_design.py", "job_seconds", ".stages_build"),
}


def _sources():
    """``(path relative to the package, parsed tree, lines)`` for every module."""
    for dirpath, dirnames, filenames in os.walk(PACKAGE_DIR):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            relative = os.path.relpath(path, PACKAGE_DIR).replace(os.sep, "/")
            yield relative, ast.parse(text, path), text.splitlines()


def _written(node):
    """The modules an import names, as written: ``from . import x`` names ``.x``."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    prefix = "." * node.level
    if node.module:
        return [prefix + node.module]
    return [prefix + alias.name for alias in node.names]


def _local_imports(tree):
    """``(outermost function, import node)`` for each import inside a function."""
    found = []

    def visit(node, outer):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, outer or child.name)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                if outer:
                    found.append((outer, child))
            else:
                visit(child, outer)

    visit(tree, None)
    return found


def _has_reason(lines, lineno):
    """A comment on the import's line, or directly above it or above the run
    of imports it belongs to."""
    comment = lines[lineno - 1].partition("#")[2]
    if comment.strip():
        return True
    index = lineno - 2
    while index >= 0 and lines[index].strip().startswith(("import ", "from ")):
        index -= 1
    return index >= 0 and lines[index].strip().startswith("#")


def _import_problems(sources=None):
    """What breaks the rules for lazy and late imports, and every key seen.

    ``sources`` is what :func:`_sources` yields; the package by default.
    """
    problems = []
    seen = set()
    for relative, tree, lines in _sources() if sources is None else sources:
        for outer, node in _local_imports(tree):
            where = "%s:%d" % (relative, node.lineno)
            for module in _written(node):
                key = (relative, outer, module)
                seen.add(key)
                if key not in _ALLOWED:
                    problems.append("%s: %s imported inside %s" % (where, module, outer))
                elif not _has_reason(lines, node.lineno):
                    problems.append("%s: no reason given for importing %s here" % (where, module))
        for number, line in enumerate(lines, 1):
            if "noqa: E402" in line:
                problems.append("%s:%d: a late import" % (relative, number))
    return problems, seen


def _module_name(relative):
    """``providers/base.py`` -> ``orchestra.providers.base``; a package is its ``__init__``."""
    parts = relative[: -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(["orchestra", *parts])


def _is_type_checking(test):
    """``TYPE_CHECKING`` or ``typing.TYPE_CHECKING``."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _run_on_import(body):
    """The imports a module runs when it is imported: its top level and the
    ``if`` and ``try`` blocks there, not an ``if TYPE_CHECKING:`` block or a
    function."""
    found = []
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        elif isinstance(node, ast.If):
            if not _is_type_checking(node.test):
                found.extend(_run_on_import(node.body))
            found.extend(_run_on_import(node.orelse))
        elif isinstance(node, ast.Try):
            handlers = [handler.body for handler in node.handlers]
            for block in (node.body, *handlers, node.orelse, node.finalbody):
                found.extend(_run_on_import(block))
    return found


def _imported_modules(importer, is_package, node, modules):
    """The package's modules an import statement in ``importer`` names."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names if alias.name.split(".")[0] == "orchestra"]
    if not node.level:
        name = node.module or ""
        return [name] if name.split(".")[0] == "orchestra" else []
    base = importer if is_package else importer.rpartition(".")[0]
    for _ in range(node.level - 1):
        base = base.rpartition(".")[0]
    if node.module:
        return [base + "." + node.module]
    # ``from . import x`` names the module x when there is one, else the package.
    names = [base + "." + alias.name for alias in node.names]
    return [name if name in modules else base for name in names]


def _import_graph():
    """``{module: modules it imports when it is imported}`` over the package.

    Importing a submodule runs its package first, so an import also reaches
    each package above its target, other than the importer and those above it.
    """
    sources = []
    for relative, tree, _ in _sources():
        sources.append((_module_name(relative), relative.endswith("__init__.py"), tree))
    modules = {name for name, _, _ in sources}
    graph = {}
    for importer, is_package, tree in sources:
        parts = importer.split(".")
        own = {".".join(parts[:index]) for index in range(1, len(parts) + 1)}
        edges = set()
        for node in _run_on_import(tree.body):
            for target in _imported_modules(importer, is_package, node, modules):
                pieces = target.split(".")
                edges.update(".".join(pieces[:index]) for index in range(1, len(pieces) + 1))
        graph[importer] = sorted(edges - own)
    return graph


def _find_cycle(graph):
    """One cycle in ``graph`` as a path that ends where it starts, or None."""
    done = set()
    path = []

    def visit(node):
        path.append(node)
        for target in graph.get(node, ()):
            if target in path:
                return [*path[path.index(target) :], target]
            if target not in done:
                found = visit(target)
                if found:
                    return found
        path.pop()
        done.add(node)
        return None

    for node in sorted(graph):
        if node not in done:
            found = visit(node)
            if found:
                return found
    return None


def _python(code, env):
    return subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True, env=env)


#: Run in a child for each module; prints whether the registry got loaded.
_IMPORT_ALONE = "import sys; sys.path.insert(0, %r); import %s; print('orchestra.providers' in sys.modules)"

_IMPORTED_ALONE = {}


def _imported_alone():
    """Each module imported first in a fresh interpreter with no user adapters,
    as ``{module: completed process}``. Run once and shared by the tests."""
    if not _IMPORTED_ALONE:
        names = [info.name for info in pkgutil.walk_packages(orchestra.__path__, "orchestra.")]
        env = {**os.environ, "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1"}
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = pool.map(lambda name: _python(_IMPORT_ALONE % (SCRIPTS_DIR, name), env), names)
            _IMPORTED_ALONE.update(zip(names, results, strict=True))
    return _IMPORTED_ALONE


_FUTURE = "from __future__ import annotations\n"

#: Modules a user adapter may import at its top level, each used once. Goes
#: after the ``__future__`` import, which has to stay the first statement.
_ADAPTER_IMPORTS = """
from orchestra import config, optimization, presets, review_common

_USED = (config.KNOWN_ROLES, presets.DEFAULT, optimization.DEFAULT_LEVEL, review_common.SEVERITIES)
"""

#: Run in a child for each entry module, with user adapters enabled.
_LOAD_USER_ADAPTER = """\
import sys; sys.path.insert(0, %r)
import orchestra.%s
from orchestra import providers
assert "mycli" in providers.available_providers(), providers.user_provider_report()
assert not providers.user_provider_report()["errors"]
"""

#: Run in a child with user adapters enabled: ``presets`` imports without the
#: registry, and ``suggestion_provider`` reaches it only when asked about a user
#: adapter -- never for no candidate or a fitted one.
_PRESETS_ALONE = """\
import sys; sys.path.insert(0, %r)
from orchestra import presets
assert "orchestra.providers" not in sys.modules
assert presets.suggestion_provider(["claude"]) == "claude"
assert presets.suggestion_provider([]) is None
assert presets.suggestion_provider(["agy"]) is None
assert "orchestra.providers" not in sys.modules
assert presets.suggestion_provider(["seated"]) == "seated"
assert "orchestra.providers" in sys.modules
assert "orchestra.config_policy" not in sys.modules
"""


class TestImportLayering(IsolatedCase):
    """Which module may import which, and when."""

    def test_the_registry_stays_unloaded(self):
        """Importing the registry runs the user's adapters; these must not."""
        alone = _imported_alone()
        for name in _REGISTRY_FREE:
            result = alone["orchestra." + name]
            self.assertEqual(result.returncode, 0, "%s: %s" % (name, result.stderr))
            self.assertEqual(result.stdout.strip(), "False", name)

    def test_a_user_adapter_loads_on_every_entry_path(self):
        """The registry first loads while an entry module is half-built; an
        adapter importing the modules below it must still find them complete."""
        source = USER_ADAPTER_SOURCE.replace(_FUTURE, _FUTURE + _ADAPTER_IMPORTS, 1)
        self.assertIn("_USED", source)
        self.write_user_provider("layering", source)
        env = self.user_adapter_env()
        for entry in ("worker", "config_policy", "review"):
            result = _python(_LOAD_USER_ADAPTER % (SCRIPTS_DIR, entry), env)
            self.assertEqual(result.returncode, 0, "%s: %s" % (entry, result.stderr))

    def user_adapter_env(self):
        """The environment of a child that loads the user adapters in the config home."""
        env = {key: value for key, value in os.environ.items() if key != "DEV_ORCHESTRA2_NO_USER_PROVIDERS"}
        env["DEV_ORCHESTRA2_HOME"] = self.config_home
        return env

    def test_presets_reaches_the_policy_only_for_a_user_adapter(self):
        source = user_adapter_source("seated", 'preset_family = "big"', "verified")
        self.write_user_provider("seated", source)
        result = _python(_PRESETS_ALONE % SCRIPTS_DIR, self.user_adapter_env())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_cycle_at_module_level(self):
        graph = _import_graph()
        self.assertIn("orchestra.providers.base", graph["orchestra.providers"])
        cycle = _find_cycle(graph)
        self.assertIsNone(cycle, " -> ".join(cycle or ()))

    def test_lazy_and_late_imports_are_accounted_for(self):
        problems, seen = _import_problems()
        self.assertEqual(problems, [])
        self.assertEqual(sorted(_ALLOWED - seen), [], "listed, but no longer there")


def _source(relative, text):
    """One entry shaped like what :func:`_sources` yields."""
    return relative, ast.parse(text), text.splitlines()


class TestImportCheckers(unittest.TestCase):
    """The helpers behind :class:`TestImportLayering`, on inputs with a known answer."""

    def test_an_unlisted_local_import_is_reported(self):
        text = "def helper():\n    # Lazy for speed.\n    import json\n"
        problems, seen = _import_problems([_source("clocks.py", text)])
        self.assertEqual(problems, ["clocks.py:3: json imported inside helper"])
        self.assertEqual(seen, {("clocks.py", "helper", "json")})

    def test_a_listed_import_without_a_reason_is_reported(self):
        text = "def _windows_awake_clock():\n    import ctypes\n"
        problems, _ = _import_problems([_source("clocks.py", text)])
        self.assertEqual(problems, ["clocks.py:2: no reason given for importing ctypes here"])

    def test_a_listed_import_with_a_reason_passes(self):
        text = "def _windows_awake_clock():\n    # Windows only.\n    import ctypes\n"
        problems, _ = _import_problems([_source("clocks.py", text)])
        self.assertEqual(problems, [])

    def test_imports_under_a_module_level_if_run_on_import(self):
        text = (
            "import a\n"
            "if sys.platform == 'win32':\n"
            "    import b\n"
            "elif x:\n"
            "    import c\n"
            "else:\n"
            "    import d\n"
            "if TYPE_CHECKING:\n"
            "    import e\n"
            "else:\n"
            "    import f\n"
            "if typing.TYPE_CHECKING:\n"
            "    import g\n"
            "try:\n"
            "    import h\n"
            "except ImportError:\n"
            "    import i\n"
            "def later():\n"
            "    import j\n"
        )
        found = _run_on_import(ast.parse(text).body)
        self.assertEqual([name for node in found for name in _written(node)], list("abcdfhi"))

    def _resolve(self, importer, statement, modules, is_package=False):
        node = ast.parse(statement).body[0]
        return _imported_modules(importer, is_package, node, modules)

    def test_relative_imports_resolve(self):
        modules = {"orchestra", "orchestra.x", "orchestra.y", "orchestra.providers.x"}
        self.assertEqual(self._resolve("orchestra.a", "from . import x", modules), ["orchestra.x"])
        # A name rather than a module is the package itself.
        self.assertEqual(self._resolve("orchestra.a", "from . import name", modules), ["orchestra"])
        self.assertEqual(
            self._resolve("orchestra.providers.base", "from .. import y", modules), ["orchestra.y"]
        )
        self.assertEqual(self._resolve("orchestra.a", "from .x import y", modules), ["orchestra.x"])
        self.assertEqual(
            self._resolve("orchestra.providers", "from .x import y", modules, is_package=True),
            ["orchestra.providers.x"],
        )
        self.assertEqual(self._resolve("orchestra.a", "import json", modules), [])

    def test_find_cycle(self):
        self.assertEqual(_find_cycle({"a": ["b"], "b": ["a"]}), ["a", "b", "a"])
        self.assertEqual(_find_cycle({"a": ["b"], "b": ["c"], "c": ["b"]}), ["b", "c", "b"])
        self.assertIsNone(_find_cycle({"a": ["b", "c"], "b": ["c"], "c": []}))


if __name__ == "__main__":
    unittest.main()
