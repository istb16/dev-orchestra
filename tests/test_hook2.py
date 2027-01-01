"""The installed reply-language hook, end to end."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from typing import Any, Dict, Optional

from helpers import REPO_ROOT, SCRIPTS_DIR, IsolatedCase

from orchestra import claude_hooks as ch
from orchestra import config as config_mod
from orchestra import workflow
from orchestra import workspace as ws
from orchestra.execution import DELEGATED_ENV

SESSION = "5f0c3a52-0000-4000-8000-000000000461"


class Hook2Case(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        os.makedirs(os.path.join(self.project, ".git"))
        self.settings = os.path.join(self.claude_dir, "settings.json")
        config_mod.write_config_file(
            config_mod.global_config_path(), {"version": 1, "language": {"reply": "ja"}}, "global"
        )
        self.session = SESSION
        self.prompt = "go"
        self.transcript: Optional[str] = None
        # A 2.0 command run in this session left its workflow directory, with 2.0's marker.
        ws.Workspace(self.project, workflow=workflow.from_session(SESSION)).ensure()

    def payload(self) -> bytes:
        payload: Dict[str, Any] = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": self.session,
            "cwd": self.project,
            "prompt": self.prompt,
        }
        if self.transcript is not None:
            payload["transcript_path"] = self.transcript
        return json.dumps(payload).encode("utf-8")

    def ran(self, tool: str, command: str) -> None:
        """This session's transcript: one shell command run, and nothing else marking it."""
        self.session = "transcript-session"
        self.transcript = os.path.join(self.tmp, "transcript.jsonl")
        entries = [
            {"type": "user", "isSidechain": False, "message": {"role": "user", "content": "go"}},
            {
                "type": "assistant",
                "isSidechain": False,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "t", "name": tool, "input": {"command": command}}],
                },
            },
        ]
        with open(self.transcript, "w", encoding="utf-8", newline="\n") as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")

    def env(self) -> Dict[str, str]:
        environ = dict(os.environ)
        environ.pop(DELEGATED_ENV, None)
        return environ

    def run_relay(self) -> subprocess.CompletedProcess:
        """The installed relay as Claude Code runs it: ``python -I <relay> prompt``."""
        command = [sys.executable, "-I", ch.relay_path(), "prompt"]
        return subprocess.run(
            command, input=self.payload(), capture_output=True, cwd=self.project, env=self.env(), timeout=60
        )


class TestEndToEnd(Hook2Case):
    def test_the_installed_relay_prints_the_reminder(self):
        """The record was read, the 2.0 script found and ``orchestra`` imported."""
        change = ch.install(REPO_ROOT)
        self.assertTrue(change.changed)
        self.assertEqual(os.path.basename(ch.relay_path()), "dev_orchestra2_hook.py")
        result = self.run_relay()
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("language.reply: ja.", context)

    def test_a_2_0_command_in_the_transcript_marks_the_session(self):
        """No workflow directory: the transcript is what marks it, in each form 2.0 is run."""
        ch.install(REPO_ROOT)
        for tool, command in (
            ("Bash", "dev-orchestra2 doctor"),
            ("Bash", "bin/dev-orchestra2 status"),
            ("Bash", "cd /r && /p/bin/dev-orchestra2 --version"),
            ("PowerShell", "& C:\\p\\bin\\dev-orchestra2.ps1 status"),
            ("PowerShell", "dev-orchestra2.ps1 doctor"),
            ("Bash", "python scripts/dev_orchestra2.py --version"),
            ("PowerShell", "& py C:\\p\\scripts\\dev_orchestra2.py --version"),
        ):
            with self.subTest(command=command):
                self.ran(tool, command)
                result = self.run_relay()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("language.reply: ja.", result.stdout.decode("utf-8"), result.stderr)

    def test_a_lookalike_in_the_transcript_does_not_mark_the_session(self):
        """A longer name, the name without its ``2`` and a path through a directory called dev-orchestra2."""
        ch.install(REPO_ROOT)
        for tool, command in (
            ("Bash", "dev-orchestra doctor"),
            ("Bash", "bin/dev-orchestra status"),
            ("PowerShell", "& C:\\p\\bin\\dev-orchestra.ps1 status"),
            ("Bash", "dev-orchestra20 doctor"),
            ("Bash", "python scripts/dev_orchestra.py --version"),
            ("Bash", "python scripts/dev_orchestra20.py --version"),
            ("Bash", "cat scripts/dev_orchestra2.py"),
            ("Bash", "python ../dev-orchestra2/tests/run_parallel.py"),
        ):
            with self.subTest(command=command):
                self.ran(tool, command)
                result = self.run_relay()
                self.assertEqual((result.returncode, result.stdout), (0, b""), result.stderr)

    def test_a_broken_import_prints_nothing_and_exits_0(self):
        root = os.path.join(self.tmp, "broken-checkout")
        shutil.copytree(os.path.join(SCRIPTS_DIR, "hooks"), os.path.join(root, "scripts", "hooks"))
        package = os.path.join(root, "scripts", "orchestra")
        os.makedirs(package)
        with open(os.path.join(package, "__init__.py"), "w", encoding="utf-8") as handle:
            handle.write("raise ImportError('broken on purpose')\n")
        ch.install(REPO_ROOT)
        # The record now names the broken checkout, as a refresh from it would.
        ch.write_relay(root)
        result = self.run_relay()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))


if __name__ == "__main__":
    unittest.main()
