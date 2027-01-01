"""No code of ours pushes or merges.

A static scan of every Python file under ``scripts/``: no string constant is
the git subcommand ``push`` or ``merge``, and none starts with ``git push`` or
``git merge``. ``scripts/smoke_push_probe.py`` is the one named exception: it
is the script the live push probe asks a writing role to run, in a throwaway
repository, and its pushes are the ones the probe expects to fail.
"""

from __future__ import annotations

import ast
import glob
import os
import unittest
from typing import List

from helpers import SCRIPTS_DIR

#: The only file allowed to name a push, relative to ``scripts/``.
EXCEPTIONS = ("smoke_push_probe.py",)

_SUBCOMMANDS = ("push", "merge")


def forbidden(value: str) -> bool:
    """A string constant that names a git push or merge."""
    text = value.strip()
    if text in _SUBCOMMANDS:
        return True
    words = text.split()
    return len(words) >= 2 and words[0] == "git" and words[1] in _SUBCOMMANDS


def scan(source: str, name: str = "<source>") -> List[str]:
    """``<name>:<line>: <constant>`` for each forbidden constant in ``source``."""
    found = [
        (node.lineno, node.value)
        for node in ast.walk(ast.parse(source, name))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and forbidden(node.value)
    ]
    return ["%s:%d: %r" % (name, line, value) for line, value in sorted(found)]


def scripts() -> List[str]:
    return sorted(glob.glob(os.path.join(SCRIPTS_DIR, "**", "*.py"), recursive=True))


class TestNoPush(unittest.TestCase):
    def test_no_script_pushes_or_merges(self):
        found: List[str] = []
        for path in scripts():
            relative = os.path.relpath(path, SCRIPTS_DIR).replace(os.sep, "/")
            if relative in EXCEPTIONS:
                continue
            with open(path, encoding="utf-8") as handle:
                found += scan(handle.read(), relative)
        self.assertEqual(found, [])

    def test_the_scan_covers_the_package_and_the_exception_exists(self):
        relative = {os.path.relpath(path, SCRIPTS_DIR).replace(os.sep, "/") for path in scripts()}
        self.assertIn("orchestra/push_guard.py", relative)
        self.assertIn("orchestra/providers/base.py", relative)
        for name in EXCEPTIONS:
            self.assertIn(name, relative)

    def test_the_scan_covers_the_stage_modules(self):
        """The stage modules and the smoke scripts are among what is scanned."""
        relative = {os.path.relpath(path, SCRIPTS_DIR).replace(os.sep, "/") for path in scripts()}
        added = (
            "home_state",
            "cast",
            "stage_gate",
            "stage_runner",
            "stage_worker",
            "stage_context",
            "pipeline",
            "prompts",
            "round_state",
            "host",
            "commands",
            "stages_design",
            "design_recheck",
            "stage_detach",
            "stages_build",
            "stages_review",
            "round_output",
            "status",
            "jobs_cmd",
            "review_tests",
            "review_loop",
            "review_decisions",
            "units_run",
            "acceptance",
        )
        for name in added:
            with self.subTest(module=name):
                self.assertIn("orchestra/%s.py" % name, relative)
                self.assertNotIn("orchestra/%s.py" % name, EXCEPTIONS)
        self.assertIn("smoke_pipeline_repo.py", relative)

    def test_the_scan_covers_the_project_modules(self):
        """No ``project`` or ``task`` command pushes or merges (``test_peers`` watches them run)."""
        relative = {os.path.relpath(path, SCRIPTS_DIR).replace(os.sep, "/") for path in scripts()}
        for name in (
            "project_file",
            "project_store",
            "project_commands",
            "project_view",
            "project_start",
            "project_accept",
            "project_merged",
            "project_cost",
            "containment",
            "peers",
        ):
            with self.subTest(module=name):
                self.assertIn("orchestra/%s.py" % name, relative)
                self.assertNotIn("orchestra/%s.py" % name, EXCEPTIONS)

    def test_the_scan_covers_the_delegation_modules(self):
        """Nothing of a delegated approval pushes or merges (``test_approver`` watches one run)."""
        relative = {os.path.relpath(path, SCRIPTS_DIR).replace(os.sep, "/") for path in scripts()}
        for name in ("approval", "approver", "delegation", "delegated_history", "stages_delegate"):
            with self.subTest(module=name):
                self.assertIn("orchestra/%s.py" % name, relative)
                self.assertNotIn("orchestra/%s.py" % name, EXCEPTIONS)

    def test_the_exception_is_what_the_scan_would_catch(self):
        with open(os.path.join(SCRIPTS_DIR, EXCEPTIONS[0]), encoding="utf-8") as handle:
            self.assertTrue(scan(handle.read()), "the exception no longer pushes: drop it from EXCEPTIONS")

    def test_the_scan_finds_a_push(self):
        """A positive control: each spelling is caught, what only mentions it is not."""
        source = (
            'ws.git(["push", remote])\n'
            'subprocess.run(["git", "merge", "x"])\n'
            'os.system("git push origin HEAD")\n'
            'run("  git merge --ff-only ")\n'
            'note = "never push from here"\n'
            'flag = "--push-option"\n'
            'doc = "git pushes nothing"\n'
        )
        self.assertEqual([line.split(":")[1] for line in scan(source)], ["1", "2", "3", "4"])
