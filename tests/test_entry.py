"""The 2.0 entry: ``--version``, the worker, and the commands of ``orchestra.commands`` (N13)."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from unittest import mock

from helpers import SCRIPTS_DIR, IsolatedCase, blocker_bootstrap, load_entry, run_entry

from orchestra import __version__, commands

ENTRY = os.path.join(SCRIPTS_DIR, "dev_orchestra2.py")

#: What a 1.x user may still type, and argv no command takes; each exits 2 from the parser.
ONE_X_COMMANDS = (
    ("summary",),
    ("doctor", "--fast", "--json"),
    ("run", "architect", "--prompt-file", "p.md"),
    ("review", "run"),
    ("review", "snapshot"),
    ("config", "show"),
    ("config", "set", "language.reply", "ja"),
    ("jobs", "wait"),
    ("units", "merge", "a"),
    ("project", "list"),
    ("--version", "extra"),
    ("design", "--d"),
    (),
)


class TestTheEntry(IsolatedCase):
    def test_version(self):
        self.assertEqual(__version__, "2.0.0.dev0")
        code, out, err = run_entry("--version")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.strip(), "dev-orchestra2 2.0.0.dev0")

    def test_every_1x_command_exits_2_and_writes_nothing(self):
        before = sorted(os.listdir(self.project))
        for argv in ONE_X_COMMANDS:
            with self.subTest(argv=argv):
                code, out, err = run_entry(*argv)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn(commands.PROGRAM, err)
        self.assertEqual(sorted(os.listdir(self.project)), before)

    def test_the_under_development_note_is_gone(self):
        self.assertFalse(hasattr(load_entry(), "UNDER_DEVELOPMENT"))

    def test_help_exits_0(self):
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                code, out, _ = run_entry(flag)
                self.assertEqual(code, 0)
                for name in ("start", "questions", "design", "triage", "jobs", "hooks", "status"):
                    self.assertIn(name, out)

    def test_the_entry_dispatches_to_the_commands(self):
        with mock.patch.object(commands, "main", return_value=7) as main:
            self.assertEqual(run_entry("status", "--json")[0], 7)
        main.assert_called_once_with(["status", "--json"])

    def test_git_is_hardened_before_anything_else(self):
        """F5: the entry hardens the CLI's git before the worker (or anything) runs one."""
        from orchestra import push_guard, worker

        order = mock.Mock()
        order.worker.return_value = 0
        with (
            mock.patch.object(push_guard, "harden_cli_git_env", order.harden),
            mock.patch.object(worker, "main", order.worker),
        ):
            code, _, err = run_entry("__worker", "--job-file", os.path.join(self.tmp, "job.json"))
        self.assertEqual(code, 0, err)
        self.assertEqual([call[0] for call in order.mock_calls], ["harden", "worker"])
        order.harden.assert_called_once_with()
        with mock.patch.object(push_guard, "harden_cli_git_env") as harden:
            self.assertEqual(run_entry("--version")[0], 0)
        harden.assert_called_once_with()

    def test_the_worker_is_routed_to_the_worker(self):
        code, _, err = run_entry("__worker", "--job-file", os.path.join(self.tmp, "absent.json"))
        self.assertEqual(code, 2)
        self.assertIn("worker:", err)


class TestAsAProcess(IsolatedCase):
    def run_script(self, *argv: str, prelude: str = "") -> subprocess.CompletedProcess:
        code = (
            blocker_bootstrap()
            + prelude
            + (
                "import runpy, sys\nsys.argv = [%r, *%r]\nrunpy.run_path(%r, run_name='__main__')\n"
                % (ENTRY, list(argv), ENTRY)
            )
        )
        return subprocess.run(
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd=self.project, timeout=60
        )

    def test_version_from_a_fresh_interpreter_with_the_old_package_blocked(self):
        result = self.run_script("--version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "dev-orchestra2 2.0.0.dev0")

    def test_a_1x_command_exits_2(self):
        result = self.run_script("summary")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid choice: 'summary'", result.stderr)

    def test_python_below_3_11_is_refused_before_the_package_is_read(self):
        result = self.run_script(
            "--version", prelude="import sys\nsys.version_info = (3, 10, 14, 'final', 0)\n"
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("needs Python 3.11 or later; this is Python 3.10", result.stderr)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
