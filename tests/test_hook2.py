"""The 2.0 reply-language hook, end to end, and beside an installed 1.x hook (N14).

The 1.x relay is ``tests/fixtures/hooks/relay-1.x/dev_orchestra_hook.py``:
1.6.0's relay text, rebuilt from 2.0's by undoing the PR 1 identity changes
(header, version 1, ``dev-orchestra hooks install``, ``reply_language.py``,
``orchestrator``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import FIXTURES_DIR, REPO_ROOT, SCRIPTS_DIR, IsolatedCase, blocker_bootstrap

from orchestra import claude_hooks as ch
from orchestra import config as config_mod
from orchestra import reply_language as rl
from orchestra import workflow
from orchestra import workspace as ws
from orchestra.execution import DELEGATED_ENV

SESSION = "5f0c3a52-0000-4000-8000-000000000461"
ONE_X_RELAY = os.path.join(FIXTURES_DIR, "hooks", "relay-1.x", "dev_orchestra_hook.py")
ONE_X_BACKUP_SUFFIX = ".dev-orchestra-backup"

#: 1.6.0's ``claude_hooks`` constants that its ownership predicate reads.
ONE_X_RELAY_NAME = "dev_orchestra_hook.py"
ONE_X_RELAY_HEADER = "# dev-orchestra hook relay"
ONE_X_ARGUMENTS = frozenset(("prompt", "session-start", "stop"))


def slashes(path: str) -> str:
    return path.replace("\\", "/")


def one_x_is_ours(hook: Any, one_x_relay_path: str) -> bool:
    """A recorded copy of 1.6.0's ``claude_hooks.is_ours`` with its ``_names_relay``.

    What a 1.x ``hooks install``, ``uninstall`` or refresh takes for its own
    entry; ``one_x_relay_path`` stands in for 1.x's ``relay_path()``. Kept as
    1.6.0 has it, so a 2.0 entry it would match shows up here, not in a user's
    settings after a 1.x uninstall (R6).
    """

    def same_path(left: Any, right: Any) -> bool:
        if not isinstance(left, str) or not isinstance(right, str):
            return False
        left, right = slashes(os.path.normpath(left)), slashes(os.path.normpath(right))
        if sys.platform.startswith("win"):
            return left.lower() == right.lower()
        return left == right

    def names_relay(arg: Any) -> bool:
        if not isinstance(arg, str):
            return False
        parts = slashes(arg).lower().rsplit("/", 2)
        if len(parts) < 3 or parts[-1] != ONE_X_RELAY_NAME or parts[-2] != "hooks":
            return False
        if same_path(arg, one_x_relay_path):
            return True
        try:
            with open(arg, "rb") as handle:
                return handle.read(len(ONE_X_RELAY_HEADER)) == ONE_X_RELAY_HEADER.encode("utf-8")
        except FileNotFoundError:
            return True
        except OSError:
            return False

    if not isinstance(hook, dict) or hook.get("type") != "command":
        return False
    args = hook.get("args")
    return (
        isinstance(args, list)
        and len(args) == 3
        and args[0] == "-I"
        and isinstance(args[2], str)
        and args[2] in ONE_X_ARGUMENTS
        and names_relay(args[1])
    )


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

    def run_relay(self, prelude: str = "") -> subprocess.CompletedProcess:
        """The installed relay as Claude Code runs it: ``python -I <relay> prompt``."""
        if prelude:
            code = prelude + (
                "import runpy\nsys.argv = [%r, 'prompt']\nrunpy.run_path(%r, run_name='__main__')\n"
                % (ch.relay_path(), ch.relay_path())
            )
            command = [sys.executable, "-I", "-c", code]
        else:
            command = [sys.executable, "-I", ch.relay_path(), "prompt"]
        return subprocess.run(
            command, input=self.payload(), capture_output=True, cwd=self.project, env=self.env(), timeout=60
        )

    def read_bytes(self, path: str) -> bytes:
        with open(path, "rb") as handle:
            return handle.read()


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

    def test_a_1x_session_gets_nothing_from_the_2_0_relay(self):
        """The 1.x skill typed in a session that never ran 2.0 is 1.x's hook's to answer."""
        ch.install(REPO_ROOT)
        self.session = "another-session"
        self.prompt = "/dev-orchestra:dev-orchestra go"
        result = self.run_relay()
        self.assertEqual((result.returncode, result.stdout), (0, b""), result.stderr)

    def test_a_1x_session_with_its_workflow_directory_gets_nothing(self):
        """1.x made the workflow directory for this session, at the path 2.0 would (N14)."""
        ch.install(REPO_ROOT)
        self.session = "one-x-session"
        container = os.path.join(self.project, ".ai")
        directory = workflow.workflow_dir(container, workflow.from_session(self.session))
        os.makedirs(os.path.join(directory, "reviews"))
        with open(os.path.join(directory, "state.json"), "w", encoding="utf-8") as handle:
            handle.write('{"version": 1, "runs": []}\n')
        self.prompt = "/dev-orchestra:dev-orchestra go"
        result = self.run_relay()
        self.assertEqual((result.returncode, result.stdout), (0, b""), result.stderr)
        # The same session once 2.0 has run in it.
        ws.write_workflow_marker(directory)
        result = self.run_relay()
        self.assertIn("language.reply: ja.", result.stdout.decode("utf-8"), result.stderr)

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
        """1.x's names, a longer name and a path through a directory called dev-orchestra2."""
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

    def test_it_runs_with_the_1x_package_blocked(self):
        ch.install(REPO_ROOT)
        result = self.run_relay(prelude=blocker_bootstrap())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("language.reply: ja.", result.stdout.decode("utf-8"))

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


class TestBesideThe1xHook(Hook2Case):
    """One settings.json holds the 1.x entries and the 2.0 ones; neither touches the other's."""

    def setUp(self) -> None:
        super().setUp()
        self.one_x_hooks = os.path.join(self.tmp, "one-x-home", "hooks")
        os.makedirs(self.one_x_hooks)
        self.one_x_relay = os.path.join(self.one_x_hooks, "dev_orchestra_hook.py")
        shutil.copyfile(ONE_X_RELAY, self.one_x_relay)
        self.one_x_record = os.path.join(self.one_x_hooks, "plugin.json")
        record = {
            "version": 1,
            "plugin_root": slashes(os.path.join(self.tmp, "one-x-checkout")),
            "home": slashes(os.path.dirname(self.one_x_hooks)),
            "config": slashes(os.path.join(os.path.dirname(self.one_x_hooks), "config.yaml")),
        }
        with open(self.one_x_record, "w", encoding="utf-8") as handle:
            json.dump(record, handle, indent=2)
        self.one_x_entries = self.entries_for(slashes(self.one_x_relay))
        os.makedirs(self.claude_dir)
        with open(self.settings, "w", encoding="utf-8") as handle:
            json.dump({"theme": "dark", "hooks": self.one_x_entries}, handle, indent=2)
        self.one_x_backup = self.settings + ONE_X_BACKUP_SUFFIX
        shutil.copyfile(self.settings, self.one_x_backup)
        self.before = {
            path: self.read_bytes(path) for path in (self.one_x_relay, self.one_x_record, self.one_x_backup)
        }

    def entries_for(self, relay: str) -> Dict[str, List[Dict[str, Any]]]:
        python = ch.python_command()
        return {
            event: [
                {
                    **({"matcher": matcher} if matcher is not None else {}),
                    "hooks": [
                        {"type": "command", "command": python, "args": ["-I", relay, argument], "timeout": 10}
                    ],
                }
            ]
            for event, matcher, argument in ch.HOOK_EVENTS
        }

    def settings_data(self) -> Dict[str, Any]:
        with open(self.settings, encoding="utf-8") as handle:
            return json.load(handle)

    def one_x_groups(self, data: Dict[str, Any]) -> Dict[str, Optional[Dict[str, Any]]]:
        found: Dict[str, Optional[Dict[str, Any]]] = {}
        for event, groups in data.get("hooks", {}).items():
            for group in groups:
                if any(slashes(self.one_x_relay) in hook.get("args", []) for hook in group["hooks"]):
                    found[event] = group
        return found

    def test_the_1x_entries_are_not_2_0_s(self):
        self.assertFalse(
            any(
                ch.is_ours(hook)
                for groups in self.one_x_entries.values()
                for g in groups
                for hook in g["hooks"]
            )
        )

    def test_a_2_0_install_leaves_every_1x_byte_alone(self):
        change = ch.install(REPO_ROOT)
        self.assertEqual(change.backup, self.settings + ".dev-orchestra2-backup")
        self.assertTrue(os.path.isfile(self.settings + ".dev-orchestra2-backup"))
        self.assertEqual({path: self.read_bytes(path) for path in self.before}, self.before)
        data = self.settings_data()
        expected = {event: groups[0] for event, groups in self.one_x_entries.items()}
        self.assertEqual(self.one_x_groups(data), expected)
        for event, _matcher, _argument in ch.HOOK_EVENTS:
            self.assertEqual(len(data["hooks"][event]), 2, event)
        self.assertEqual(ch.status(REPO_ROOT)["status"], "installed")
        self.assertNotEqual(os.path.dirname(ch.relay_path()), self.one_x_hooks)

    def test_a_2_0_uninstall_removes_only_the_2_0_entries(self):
        ch.install(REPO_ROOT)
        ch.uninstall()
        data = self.settings_data()
        self.assertEqual(data["hooks"], self.one_x_entries)
        self.assertEqual(data["theme"], "dark")
        self.assertEqual({path: self.read_bytes(path) for path in self.before}, self.before)
        self.assertFalse(os.path.lexists(ch.relay_path()))

    def test_1x_takes_none_of_the_2_0_entries_for_its_own(self):
        """1.x's install, uninstall and refresh change only what its ``is_ours`` matches."""
        ch.install(REPO_ROOT)
        data = self.settings_data()
        two = [
            hook
            for groups in data["hooks"].values()
            for group in groups
            for hook in group["hooks"]
            if ch.is_ours(hook)
        ]
        self.assertEqual(len(two), len(ch.HOOK_EVENTS))
        self.assertFalse([hook for hook in two if one_x_is_ours(hook, self.one_x_relay)])
        # Still none once the 2.0 relay is gone: 1.x takes a missing relay of its name for its own.
        os.remove(ch.relay_path())
        self.assertFalse([hook for hook in two if one_x_is_ours(hook, self.one_x_relay)])
        ones = [hook for groups in self.one_x_entries.values() for group in groups for hook in group["hooks"]]
        self.assertTrue(all(one_x_is_ours(hook, self.one_x_relay) for hook in ones))

    def test_a_1x_uninstall_leaves_the_2_0_entries(self):
        ch.install(REPO_ROOT)
        data = self.settings_data()
        for event in list(data["hooks"]):
            groups = []
            for group in data["hooks"][event]:
                kept = [hook for hook in group["hooks"] if not one_x_is_ours(hook, self.one_x_relay)]
                if kept:
                    groups.append(dict(group, hooks=kept))
            data["hooks"][event] = groups
        with open(self.settings, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
        os.remove(self.one_x_relay)
        os.remove(self.one_x_record)
        self.assertEqual(ch.status(REPO_ROOT)["status"], "installed")
        self.assertTrue(os.path.isfile(ch.relay_path()))

    def test_the_1x_home_variable_does_not_move_2_0(self):
        """A user who set DEV_ORCHESTRA_HOME for 1.x: 2.0 keeps its own home and record (R6)."""
        one_x_home = os.path.dirname(self.one_x_hooks)
        os.environ["DEV_ORCHESTRA_HOME"] = one_x_home
        os.environ["DEV_ORCHESTRA_CONFIG"] = os.path.join(one_x_home, "config.yaml")
        self.assertEqual(config_mod.global_config_dir(), self.config_home)
        self.assertEqual(config_mod.global_config_path(), os.path.join(self.config_home, "config.yaml"))
        ch.install(REPO_ROOT)
        self.assertNotEqual(os.path.dirname(ch.record_path()), self.one_x_hooks)
        self.assertEqual({path: self.read_bytes(path) for path in self.before}, self.before)
        with open(ch.record_path(), encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual(record["home"], slashes(self.config_home))
        self.assertEqual(ch.status(REPO_ROOT)["status"], "installed")
        result = self.run_relay()
        self.assertIn("language.reply: ja.", result.stdout.decode("utf-8"), result.stderr)

    def test_the_2_0_config_variable_names_the_file(self):
        """``DEV_ORCHESTRA2_CONFIG`` is read where 1.x's ``DEV_ORCHESTRA_CONFIG`` is not."""
        named = os.path.join(self.tmp, "elsewhere", "two.yaml")
        os.environ["DEV_ORCHESTRA_CONFIG"] = os.path.join(os.path.dirname(self.one_x_hooks), "config.yaml")
        os.environ["DEV_ORCHESTRA2_CONFIG"] = named
        self.assertEqual(config_mod.global_config_path(), named)
        self.assertEqual(config_mod.global_config_dir(), self.config_home)

    def test_the_1x_workflow_variable_does_not_name_the_workflow(self):
        container = os.path.join(self.project, ".ai")
        env = {"DEV_ORCHESTRA_WORKFLOW": "from-1x"}
        found, origin = workflow.resolve(container, "", env)
        self.assertNotEqual((found, origin), ("from-1x", "environment"))
        self.assertNotEqual(found, "from-1x")
        named, origin = workflow.resolve(container, "", {workflow.WORKFLOW_ENV: "from-2x"})
        self.assertEqual((named, origin), ("from-2x", "environment"))

    def test_the_1x_session_variable_is_not_a_session_id(self):
        self.assertEqual(workflow.session_id({"DEV_ORCHESTRA_SESSION": "from-1x"}), "")
        self.assertEqual(workflow.session_id({"DEV_ORCHESTRA2_SESSION": "from-2x"}), "from-2x")

    def test_the_1x_delegated_variable_does_not_make_a_run_delegated(self):
        raw = json.dumps(
            {"hook_event_name": "UserPromptSubmit", "session_id": SESSION, "cwd": self.project}
        ).encode()
        reply = {"decision": "block", "reason": "x"}
        with mock.patch.object(rl, "handle", return_value=reply) as handled:
            self.assertNotEqual(rl.run("prompt", raw, {"DEV_ORCHESTRA_DELEGATED": "1"}), "")
            self.assertEqual(handled.call_count, 1)
            self.assertEqual(rl.run("prompt", raw, {DELEGATED_ENV: "1"}), "")
            self.assertEqual(handled.call_count, 1)


if __name__ == "__main__":
    unittest.main()
