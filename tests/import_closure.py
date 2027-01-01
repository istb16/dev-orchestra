#!/usr/bin/env python3
"""The import closure of the 2.0 import base, computed from the actual imports.

Section 1 of the T1 plan: starting from the seeds -- the "as is" rows of the
design's section 9, the provider adapters, ``config_layers``,
``config_policy`` and ``instructions`` -- every module they import is
followed, breadth first, until nothing new is found. Every ``Import`` and
``ImportFrom`` node counts, at any depth: top level, lazy (inside a function)
and under ``TYPE_CHECKING``. ``from .``, ``from ..`` and ``from . import a, b``
are resolved against the importing file's package.

    python tests/import_closure.py                  # the move list, one module per line
    python tests/import_closure.py --check          # and fail unless the package holds exactly it
    python tests/import_closure.py --package DIR --name NAME   # another package

``--check`` compares the closure, plus :data:`CARRIED` and the modules 2.0
added (:data:`ADDED`), with the ``.py`` files of the package, and reports any
import the closure could not resolve. Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import os
import sys
from collections import deque
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE_DIR = os.path.join(REPO_ROOT, "scripts", "orchestra")
PACKAGE_NAME = "orchestra"

#: The "as is" rows of design section 9, the provider adapters, and the three
#: modules the config v2 core and the instructions read; dotted, relative to
#: the package, with the package itself as "__init__".
SEEDS: Tuple[str, ...] = (
    "__init__",
    "providers.__init__",
    "providers.base",
    "providers.claude",
    "providers.codex",
    "providers.mock",
    "providers.agy",
    "review_snapshot",
    "worktrees",
    "units_merge",
    "execution",
    "execution_common",
    "execution_launch",
    "execution_drain",
    "execution_tree",
    "jobs",
    "activity",
    "ledger",
    "atomic_file",
    "clocks",
    "miniyaml",
    "verified",
    "review_parsing",
    "review_consolidation",
    "review_coverage",
    "plan_text",
    "claude_hooks",
    "reply_language",
    "config_layers",
    "config_policy",
    "instructions",
)

#: Moved although no seed imports it: the re-export facade T2 owns (open
#: question 1), and the 1.x modules T2 brings back byte-identical -- PR 1's
#: two, then PR 2's three (``acceptance`` with its one owned change).
CARRIED: Tuple[str, ...] = (
    "review",
    "review_tests",
    "review_loop",
    "review_decisions",
    "units_run",
    "acceptance",
)

#: The modules 2.0 added to the package in T1. ``roles`` is reached from
#: ``providers.base`` as well; ``push_guard`` is not imported by any seed until
#: the providers are wired to it (T1 PR 2, part B). ``config_v2`` is the 2.0
#: view of a configuration (part C), imported by no seed until T2's stages.
#: Then T2 PR 1's stage core: the home's records, the cast, the order, the
#: reading runner, the preamble and the design final pass; and its commands:
#: the host, the parser, the design stages, ``status`` and the stage worker,
#: with the stage table and the context the stage commands share. T2 PR 2
#: adds the build stages (``implement``, ``test``, ``fix``, ``stop clear``)
#: and the code review stages (``review``, ``triage``, ``accept``). T3 PR 1
#: adds the records of design 7 (``records``), the intervention detection
#: (``interventions``) and the proposals of ``next.json`` (``next_steps``);
#: T3 PR 2 the measures (``metrics``, ``scorecard``, ``scorecard_render``)
#: and ``doctor`` (``health``). T4 PR 1 adds the protected paths
#: (``protected``), the change-set classification (``changeset``), the fix
#: brief (``handoffs``) and the implementer's approved set (``diffcheck``).
#: T5 PR 1 adds the callers scope (``review_scope``) and the fix check
#: (``fix_check``), whose statuses are a leaf of their own (``fix_states``);
#: T5 PR 2 the review of a commit range (``range_review``) and ``release``.
#: T7 PR 1 adds the Projects: the definition (``project_file``), the records
#: and the states (``project_store``), and the commands over them. 1.x had a
#: ``project_store`` and a ``project_view`` too; these are not those. T7 PR 2
#: adds the start of a task (``project_start``), ``containment``, the end of a
#: task (``project_accept``), whether it is merged (``project_merged``) and its
#: cost (``project_cost``); T7 PR 3 the tasks that run beside it (``peers``).
#: T8 PR 1 adds the never-delegable paths (``delegation``).
ADDED: Tuple[str, ...] = (
    "console",
    "worker",
    "roles",
    "push_guard",
    "config_v2",
    "home_state",
    "cast",
    "pipeline",
    "stage_context",
    "stage_gate",
    "stage_runner",
    "prompts",
    "round_state",
    "host",
    "commands",
    "stages_design",
    "status",
    "stage_worker",
    "stages_build",
    "stages_review",
    # T3 PR 1: the records, their journal, and the intervention detection.
    "records",
    "interventions",
    "next_steps",
    # T3 PR 2: the measures per task, ``doctor``'s checks, and the reviewer
    # scorecard copied out of 1.x's ``optimization_report`` and its renderer.
    "tasks",
    "metrics",
    "health",
    "scorecard",
    "scorecard_render",
    "protected",
    "changeset",
    "handoffs",
    "diffcheck",
    "stop_kinds",
    # T4 PR 2: the fallback policy and the driver.
    "fallback",
    "drive",
    # T5 PR 1: the callers scope of a review round, and the check of a fix.
    "review_scope",
    "fix_check",
    "fix_states",
    # T5 PR 2: the review of a commit range, and the release sweep and its check.
    "range_review",
    "release",
    "sweep_file",
    # T6 PR 1: the casting rules and cuts, the estimates, when they apply, and the runs they read.
    "casting",
    "cost_estimate",
    "cast_points",
    "run_log",
    # T6 PR 2: the casting judge, the counts it is told, and the host's own changes.
    "cast_judge",
    "perspective_stats",
    "cast_cmd",
    # T7 PR 1: a Project's definition, its records and states, and its commands.
    "project_file",
    "project_store",
    "project_commands",
    "project_view",
    # T7 PR 2: whether a change is in a commit, and the start of a Project's task.
    "containment",
    "project_start",
    # The end of a Project's task, and what it cost against its budget.
    "project_accept",
    "project_merged",
    "project_cost",
    # T7 PR 3: what the guard and the gates let pass for a Project's other tasks.
    "peers",
    # T8 PR 1: the paths no approver may approve, matched against a plan and a diff.
    "delegation",
    # T8 PR 2: the approver's run, and every delegated approval of a task.
    "approver",
    "delegated_history",
    # #506: the runs by the model version and effort their CLI reported.
    "run_models",
    # #470: what shows and writes the settings.
    "config_cmd",
    # #470: what turns a 1.x configuration file into 2.0's.
    "config_convert",
)


class Unresolved(Exception):
    pass


def module_files(package_dir: str) -> Dict[str, str]:
    """Every module of the package: dotted name relative to it -> file."""
    found: Dict[str, str] = {}
    for directory, dirs, files in os.walk(package_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            relative = os.path.relpath(os.path.join(directory, name), package_dir)
            dotted = relative[: -len(".py")].replace(os.sep, ".")
            found[dotted] = os.path.join(directory, name)
    return found


def _package_of(dotted: str) -> List[str]:
    """The package parts a module's relative imports resolve against."""
    parts = dotted.split(".")
    if parts[-1] == "__init__":
        return parts[:-1]
    return parts[:-1]


def _resolve(name: str, modules: Dict[str, str]) -> Optional[str]:
    """``name`` (dotted, relative to the package; "" is the package) as a module key."""
    if name == "":
        return "__init__"
    if name in modules:
        return name
    if name + ".__init__" in modules:
        return name + ".__init__"
    return None


def imports_of(
    dotted: str, path: str, modules: Dict[str, str], package_name: str
) -> Tuple[Set[str], List[str]]:
    """The package modules ``dotted`` imports, at any depth, and what could not be resolved."""
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    found: Set[str] = set()
    unresolved: List[str] = []
    package = _package_of(dotted)

    def add(name: str, where: int) -> None:
        resolved = _resolve(name, modules)
        if resolved is None:
            unresolved.append("%s:%d imports %s" % (dotted, where, name or "<package>"))
        else:
            found.add(resolved)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] != package_name:
                    continue
                # `import pkg.a.b` imports pkg, pkg.a and pkg.a.b.
                for end in range(1, len(parts) + 1):
                    add(".".join(parts[1:end]), node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level - 1 <= len(package) else None
                if base is None:
                    unresolved.append("%s:%d goes above the package" % (dotted, node.lineno))
                    continue
                target = base + (node.module.split(".") if node.module else [])
            elif node.module and node.module.split(".")[0] == package_name:
                target = node.module.split(".")[1:]
            else:
                continue
            # The package path down to the target is imported too.
            for end in range(0, len(target) + 1):
                add(".".join(target[:end]), node.lineno)
            for alias in node.names:
                if alias.name == "*":
                    continue
                # `from . import a`: a submodule when there is one, else a name.
                candidate = ".".join([*target, alias.name])
                if _resolve(candidate, modules) is not None:
                    add(candidate, node.lineno)
    return found, unresolved


def closure(
    seeds: Iterable[str], modules: Dict[str, str], package_name: str = PACKAGE_NAME
) -> Tuple[List[str], List[str]]:
    """Breadth first from ``seeds``: (every module reached, sorted; unresolved imports)."""
    seen: Set[str] = set()
    unresolved: List[str] = []
    queue = deque()
    for seed in seeds:
        resolved = _resolve(seed, modules)
        if resolved is None:
            unresolved.append("seed %s is not in the package" % seed)
            continue
        if resolved not in seen:
            seen.add(resolved)
            queue.append(resolved)
    while queue:
        current = queue.popleft()
        found, missing = imports_of(current, modules[current], modules, package_name)
        unresolved += missing
        for name in sorted(found - seen):
            seen.add(name)
            queue.append(name)
    return sorted(seen), unresolved


def check(package_dir: str, package_name: str, seeds: Sequence[str] = SEEDS) -> List[str]:
    """What is wrong with the package as the move list: [] when it is exactly the closure."""
    modules = module_files(package_dir)
    reached, unresolved = closure(seeds, modules, package_name)
    problems = list(unresolved)
    expected = set(reached) | {_resolve(name, modules) or name for name in (*CARRIED, *ADDED)}
    for name in sorted(set(modules) - expected):
        problems.append("%s is in the package but outside the closure" % name)
    for name in sorted(expected - set(modules)):
        problems.append("%s is expected but missing" % name)
    # What the added and carried modules import must stay inside the package too.
    for name in (*CARRIED, *ADDED):
        resolved = _resolve(name, modules)
        if resolved is None:
            continue
        found, missing = imports_of(resolved, modules[resolved], modules, package_name)
        problems += missing
        for imported in sorted(found - expected):
            problems.append("%s imports %s, which is outside the closure" % (name, imported))
    return problems


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--package", default=PACKAGE_DIR, help="the package directory (default: scripts/orchestra)"
    )
    parser.add_argument("--name", default=PACKAGE_NAME, help="its import name (default: orchestra)")
    parser.add_argument(
        "--check", action="store_true", help="fail unless the package is exactly the move list"
    )
    args = parser.parse_args(argv)
    modules = module_files(args.package)
    reached, unresolved = closure(SEEDS, modules, args.name)
    for name in reached:
        sys.stdout.write("%s\n" % name)
    sys.stdout.write("# %d modules in the closure, %d carried\n" % (len(reached), len(CARRIED)))
    problems = check(args.package, args.name) if args.check else unresolved
    for problem in problems:
        sys.stderr.write("import_closure: %s\n" % problem)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
