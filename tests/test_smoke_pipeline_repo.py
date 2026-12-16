"""``scripts/smoke_pipeline_repo.py``: the live run's throwaway repository (T2 plan, section 9).

Real git, in a temp directory only.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import unittest
from unittest import mock

from helpers import SCRIPTS_DIR, IsolatedCase, has_git


def _load():
    spec = importlib.util.spec_from_file_location(
        "smoke_pipeline_repo", os.path.join(SCRIPTS_DIR, "smoke_pipeline_repo.py")
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load smoke_pipeline_repo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke = _load()


class TestTheRepository(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        if not has_git():
            self.skipTest("git is required")
        self.target = os.path.join(self.tmp, "t2-live")

    def run_main(self, *argv: str) -> "tuple[int, str, str]":
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = smoke.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_it_builds_commits_and_prints_the_request(self):
        code, out, err = self.run_main(self.target)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, smoke.REQUEST)
        self.assertIn("keep such a word whole on its own line, and add a test", out)
        self.assertEqual(sorted(os.listdir(self.target)), sorted([".git", *smoke.FILES]))
        log = subprocess.run(
            ["git", "log", "--format=%s"], cwd=self.target, capture_output=True, text=True, check=True
        )
        self.assertEqual(log.stdout.strip().splitlines(), ["textwrap2: wrap() and its tests"])
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=self.target, capture_output=True, text=True, check=True
        )
        self.assertEqual(status.stdout, "")

    def test_its_tests_pass_and_a_long_word_is_split(self):
        """The starting point the request asks to change: the suite passes, and a long word is cut."""
        self.assertEqual(self.run_main(self.target)[0], 0)
        ran = subprocess.run(
            [sys.executable, "-m", "unittest", "-q"],
            cwd=self.target,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        probe = "import textwrap2; print(textwrap2.wrap('ab abcdefgh', 3))"
        found = subprocess.run(
            [sys.executable, "-c", probe], cwd=self.target, capture_output=True, text=True, timeout=120
        )
        self.assertEqual(found.stdout.strip(), "['ab', 'abc', 'def', 'gh']")

    def test_a_directory_with_something_in_it_or_a_file_is_refused(self):
        os.makedirs(self.target)
        with open(os.path.join(self.target, "keep.txt"), "w", encoding="utf-8") as handle:
            handle.write("mine\n")
        code, out, err = self.run_main(self.target)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("not empty", err)
        self.assertEqual(os.listdir(self.target), ["keep.txt"])
        a_file = os.path.join(self.tmp, "a-file")
        with open(a_file, "w", encoding="utf-8") as handle:
            handle.write("x\n")
        self.assertEqual(self.run_main(a_file)[0], 2)

    def test_an_empty_directory_is_used(self):
        os.makedirs(self.target)
        self.assertEqual(self.run_main(self.target)[0], 0)
        self.assertTrue(os.path.isdir(os.path.join(self.target, ".git")))

    def test_git_variables_naming_another_repository_are_ignored(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        subprocess.run(["git", "init", "-q"], cwd=other, check=True, env=smoke._git_env())
        with open(os.path.join(other, "pending.txt"), "w", encoding="utf-8") as handle:
            handle.write("not to be committed\n")
        other_git = os.path.join(other, ".git")
        pointed = {
            "GIT_DIR": other_git,
            "GIT_WORK_TREE": other,
            "GIT_INDEX_FILE": os.path.join(other_git, "index"),
        }
        with mock.patch.dict(os.environ, pointed):
            code, _out, err = self.run_main(self.target)
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(os.path.join(self.target, ".git")))

        def git(cwd: str, *args: str) -> "subprocess.CompletedProcess[str]":
            return subprocess.run(
                ["git", *args], cwd=cwd, env=smoke._git_env(), capture_output=True, text=True
            )

        mine = git(self.target, "log", "--format=%s")
        self.assertEqual(mine.stdout.strip().splitlines(), ["textwrap2: wrap() and its tests"])
        theirs = git(other, "rev-parse", "--verify", "-q", "HEAD")
        self.assertNotEqual(theirs.returncode, 0, "the other repository got a commit")
        self.assertEqual(git(other, "diff", "--cached", "--name-only").stdout, "")

    def test_git_config_variables_naming_another_file_are_ignored(self):
        """F5: ``GIT_CONFIG`` at another repository's config: that file is not changed."""
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        subprocess.run(["git", "init", "-q"], cwd=other, check=True, env=smoke._git_env())
        config = os.path.join(other, ".git", "config")
        subprocess.run(
            ["git", "config", "core.autocrlf", "true"], cwd=other, check=True, env=smoke._git_env()
        )
        with open(config, "rb") as handle:
            before = handle.read()
        pointed = {
            "GIT_CONFIG": config,
            "GIT_CONFIG_PARAMETERS": "'user.name'='someone else'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": other,
        }
        with mock.patch.dict(os.environ, pointed):
            self.assertEqual(sorted(k for k in smoke._git_env() if k.upper().startswith("GIT_CONFIG")), [])
            code, _out, err = self.run_main(self.target)
        self.assertEqual(code, 0, err)
        with open(config, "rb") as handle:
            self.assertEqual(handle.read(), before)
        mine = subprocess.run(
            ["git", "config", "--local", "core.autocrlf"],
            cwd=self.target,
            env=smoke._git_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(mine.stdout.strip(), "false")

    def test_a_target_under_a_missing_parent_is_made_with_it(self):
        """F12: a missing directory is made (``check_target``), its missing parents too."""
        target = os.path.join(self.tmp, "missing", "child")
        code, _out, err = self.run_main(target)
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(os.path.join(target, ".git")))

    def test_a_tilde_target_is_expanded_to_the_home(self):
        """F12: ``~/x`` is the home's ``x``, never a directory named ``~``."""
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
            code, _out, err = self.run_main("~/x")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(os.path.join(home, "x", ".git")))
        self.assertFalse(os.path.lexists(os.path.join(os.getcwd(), "~")))
        made = err.split("made ", 1)[1].split(" with ", 1)[0]
        self.assertEqual(os.path.realpath(made), os.path.realpath(os.path.join(home, "x")))

    def test_a_failing_git_exits_1_with_its_message(self):
        failed = subprocess.CalledProcessError(128, ["git", "init"], stderr=b"fatal: boom")
        with mock.patch.object(smoke.subprocess, "run", side_effect=failed):
            code, out, err = self.run_main(self.target)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("fatal: boom", err)

    def test_a_missing_git_exits_1_with_the_reason(self):
        missing = FileNotFoundError(2, "No such file or directory", "git")
        with mock.patch.object(smoke.subprocess, "run", side_effect=missing):
            code, out, err = self.run_main(self.target)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("No such file or directory", err)
        self.assertIn("git", err)


if __name__ == "__main__":
    unittest.main()
