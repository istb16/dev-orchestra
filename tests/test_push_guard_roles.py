"""Roles through ``Provider.run``: the run guards, layer 2 per adapter, and
the auth probe (T1 plan sections 5, 6 and 8; N7, N8, N8b, N16, N17).

No CLI is started: ``execution.execute`` is replaced by a recorder, and
``--help``/``--version`` answer from constants. A writing role reaches the
recorder only inside ``verified.probing()``, as the smoke harness launches
one; without it the clearance record is asked for (``test_clearance``).
"""

from __future__ import annotations

import os
import sys
import threading
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import CLAUDE_HELP, IsolatedCase, read_file

from orchestra import execution, push_guard, roles, verified
from orchestra.providers import base
from orchestra.providers.agy import AgyProvider
from orchestra.providers.claude import WRITING_SETTINGS, ClaudeProvider
from orchestra.providers.codex import CodexProvider
from orchestra.providers.mock import MockProvider

SESSION = "0b6e2b0e-1b7a-4c55-9d0c-3f7b1f0f6a10"

#: The ``--settings`` line ``claude --help`` prints.
CLAUDE_HELP_SETTINGS = """\
  --settings <file-or-json>             Path to a settings JSON file or a JSON
                                        string to load additional settings from
"""
CLAUDE_HELP_WRITING = CLAUDE_HELP + CLAUDE_HELP_SETTINGS

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
CODEX_FORK_HELP = read_file(os.path.join(FIXTURES, "codex", "fork-help.txt"))


class _Completed:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = 0


class _Execute:
    """``execution.execute`` replaced: records each command and its env, and
    runs ``during`` while the "child" would be running."""

    def __init__(self, case: unittest.TestCase, stdout: str = "", exit_code: int = 0, stderr: str = ""):
        self.calls: List[Dict[str, Any]] = []
        self.stdout, self.exit_code, self.stderr = stdout, exit_code, stderr
        self.during: Optional[Any] = None
        self.lock = threading.Lock()
        case.addCleanup(setattr, execution, "execute", execution.execute)
        execution.execute = self

    def __call__(self, command, cwd, prompt="", timeout=None, idle_timeout=None, env=None, **_: Any):
        call = {"command": list(command), "cwd": cwd, "env": dict(env or {})}
        if self.during is not None:
            call["during"] = self.during(list(command))
        with self.lock:
            self.calls.append(call)
        return execution.ExecOutcome(self.exit_code, self.stdout, self.stderr, 0.1)


def claude(help_text: Optional[str] = CLAUDE_HELP_WRITING) -> ClaudeProvider:
    provider = ClaudeProvider()
    setattr(provider, "which", lambda: "claude")
    setattr(provider, "version", lambda: ("2.1.337 (Claude Code)", None))
    setattr(
        provider,
        "_capture",
        lambda command, timeout=30: None if help_text is None else _Completed(help_text),
    )
    return provider


def codex(fork_help: Optional[str] = CODEX_FORK_HELP) -> CodexProvider:
    provider = CodexProvider()
    setattr(provider, "which", lambda: "codex")
    setattr(provider, "version", lambda: ("codex-cli 0.174.0", None))
    setattr(provider, "configured_model", lambda: None)

    def capture(command, timeout=30):
        if list(command[1:]) == ["exec", "fork", "--help"] and fork_help is not None:
            return _Completed(fork_help)
        return None

    setattr(provider, "_capture", capture)
    return provider


def on_a_sandbox_platform(case: unittest.TestCase) -> None:
    """Judge the gates as on Linux: native Windows refuses every writing role
    (``base.platform_refusal``, tested on its own in ``TestThePlatform``)."""
    patcher = mock.patch.object(base, "platform_refusal", return_value=None)
    patcher.start()
    case.addCleanup(patcher.stop)


class RoleCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        base.clear_discovery_cache()
        self.addCleanup(base.clear_discovery_cache)
        on_a_sandbox_platform(self)

    def probing_run(self, provider: base.Provider, role: Optional[str], mode: str, **kwargs: Any):
        with verified.probing():
            return provider.run("prompt", mode, kwargs.pop("cwd", self.project), role=role, **kwargs)

    def assert_refused(self, result: base.RunResult, *fragments: str) -> None:
        self.assertEqual((result.ok, result.exit_code, result.invoked), (False, 2, False), result.stderr)
        for fragment in fragments:
            self.assertIn(fragment, result.stderr)

    def linked_worktree(self) -> str:
        """A linked worktree as git lays one out, made without git."""
        common = os.path.join(self.tmp, "repo", ".git")
        git_dir = os.path.join(common, "worktrees", "unit")
        os.makedirs(git_dir, exist_ok=True)
        with open(os.path.join(git_dir, "commondir"), "w", encoding="utf-8") as handle:
            handle.write("../..\n")
        tree = os.path.join(self.tmp, "unit")
        os.makedirs(tree, exist_ok=True)
        with open(os.path.join(tree, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: %s\n" % git_dir)
        return tree


# -- N7: claude, layer 2 -----------------------------------------------------


class TestClaudeWritingRole(RoleCase):
    def test_help_without_settings_or_restricted_refuses_the_writing_role(self):
        """N7a: ``--settings`` is unconfirmed, so it must be listed."""
        executed = _Execute(self)
        for help_text, missing in (
            (CLAUDE_HELP, "--settings (unconfirmed)"),
            (CLAUDE_HELP_WRITING.replace("  --restricted ", "  --unrelated "), "--restricted"),
            (None, "could not read 'claude --help'"),
        ):
            with self.subTest(missing=missing):
                base.clear_discovery_cache()
                result = self.probing_run(claude(help_text), "implementer", base.MODE_IMPLEMENT)
                self.assert_refused(result, missing)
        self.assertEqual(executed.calls, [])

    def test_options_and_raw_arguments_that_loosen_it_are_refused(self):
        """N7b."""
        executed = _Execute(self)
        cases: List[Dict[str, Any]] = [
            {"options": {"permission_mode": "bypassPermissions"}},
            {"options": {"permission_mode": "plan"}},
            {"options": {"tools": "all"}},
            {"options": {"tools": ["Read", "Edit", "Agent"]}},
            {"options": {"args": ["--dangerously-skip-permissions"]}},
            {"options": {"args": ["--permission-mode", "bypassPermissions"]}},
            {"options": {"args": ["--settings", "x.json"]}},
            {"extra_args": ["--dangerously-skip-permissions"]},
            {"extra_args": ["--permission-mode=bypassPermissions"]},
            {"extra_args": ["--settings", "x.json"]},
            {"options": {"unknown": 1}},
        ]
        for kwargs in cases:
            for role in ("implementer", "fixer"):
                with self.subTest(role=role, **kwargs):
                    cwd = self.linked_worktree() if role == "fixer" else self.project
                    result = self.probing_run(claude(), role, base.MODE_IMPLEMENT, cwd=cwd, **kwargs)
                    self.assert_refused(result, "refused for a writing role")
        self.assertEqual(executed.calls, [])

    def test_a_reading_role_with_raw_settings_is_refused(self):
        """N7c: the read-only gate takes only --add-dir."""
        executed = _Execute(self)
        result = claude().run(
            "prompt", base.MODE_REVIEW, self.project, role="code_reviewer", extra_args=["--settings", "x"]
        )
        self.assert_refused(result, "'--settings'")
        self.assertEqual(executed.calls, [])

    def test_the_command_has_one_settings_file_and_restricted(self):
        """N7d."""
        executed = _Execute(self, stdout="done")
        result = self.probing_run(
            claude(), "implementer", base.MODE_IMPLEMENT, options={"permission_mode": "acceptEdits"}
        )
        self.assertTrue(result.ok, result.stderr)
        command = executed.calls[0]["command"]
        self.assertEqual(command.count("--settings"), 1)
        self.assertIn("--restricted", command)
        self.assertIn("--strict-mcp-config", command)
        index = command.index("--permission-mode")
        self.assertEqual(command[index + 1], "acceptEdits")
        self.assertEqual(command.count("--permission-mode"), 1)
        self.assertNotIn("--disallowed-tools", command)
        tools = command[command.index("--tools") + 1].split(",")
        self.assertTrue({"Read", "Edit", "Write", "Bash"} <= set(tools))

    def test_the_settings_file_exists_only_during_its_launch(self):
        """N7e, and the file holds the adapter's sandbox settings."""
        executed = _Execute(self, stdout="done")

        def during(command: List[str]) -> Dict[str, Any]:
            path = command[command.index("--settings") + 1]
            return {"path": path, "there": os.path.isfile(path), "text": read_file(path)}

        executed.during = during
        result = self.probing_run(claude(), "implementer", base.MODE_IMPLEMENT)
        self.assertTrue(result.ok, result.stderr)
        seen = executed.calls[0]["during"]
        self.assertTrue(seen["there"])
        self.assertFalse(os.path.exists(seen["path"]))
        self.assertFalse(os.path.exists(os.path.dirname(seen["path"])))
        self.assertEqual(push_guard.normalised_settings(seen["text"]), WRITING_SETTINGS)
        self.assertFalse(seen["path"].startswith(os.path.abspath(self.project)))

    def test_the_settings_file_is_removed_when_the_launch_fails(self):
        executed = _Execute(self, stdout="done")
        seen: Dict[str, str] = {}

        def during(command: List[str]) -> None:
            seen["path"] = command[command.index("--settings") + 1]
            raise RuntimeError("the launch broke")

        executed.during = during
        with self.assertRaisesRegex(RuntimeError, "^the launch broke$"):
            self.probing_run(claude(), "implementer", base.MODE_IMPLEMENT)
        self.assertTrue(seen["path"])
        self.assertFalse(os.path.exists(seen["path"]))
        self.assertFalse(os.path.exists(os.path.dirname(seen["path"])))

    def test_two_parallel_launches_get_different_files(self):
        """N7e: one adapter instance, two runs at once."""
        executed = _Execute(self, stdout="done")
        barrier = threading.Barrier(2, timeout=30)

        def during(command: List[str]) -> str:
            path = command[command.index("--settings") + 1]
            barrier.wait()  # both launches are inside their run here
            return path if os.path.isfile(path) else ""

        executed.during = during
        provider = claude()
        results: List[base.RunResult] = []

        def launch() -> None:
            results.append(self.probing_run(provider, "implementer", base.MODE_IMPLEMENT))

        threads = [threading.Thread(target=launch) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual([result.ok for result in results], [True, True])
        paths = [call["during"] for call in executed.calls]
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(paths))
        self.assertNotEqual(paths[0], paths[1])
        self.assertFalse(any(os.path.exists(path) for path in paths))

    def test_a_reading_role_keeps_the_read_only_command(self):
        executed = _Execute(self, stdout="ok")
        result = claude().run("prompt", base.MODE_REVIEW, self.project, role="code_reviewer")
        self.assertTrue(result.ok, result.stderr)
        command = executed.calls[0]["command"]
        self.assertNotIn("--settings", command)
        self.assertEqual(command[command.index("--permission-mode") + 1], "plan")

    def test_the_child_keeps_claudes_credentials_and_loses_the_rest(self):
        executed = _Execute(self, stdout="ok")
        extra = {"CLAUDE_CODE_OAUTH_TOKEN": "keep-me", "GH_TOKEN": "drop-me", "GIT_ASKPASS": "/x"}
        self.set_env_values(extra)
        claude().run("prompt", base.MODE_REVIEW, self.project, role="code_reviewer")
        env = executed.calls[0]["env"]
        self.assertEqual(env.get("CLAUDE_CODE_OAUTH_TOKEN"), "keep-me")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GIT_ASKPASS", env)
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], push_guard.NO_PROTOCOL)

    def set_env_values(self, values: Dict[str, str]) -> None:
        for name, value in values.items():
            saved = os.environ.get(name)
            os.environ[name] = value
            if saved is None:
                self.addCleanup(os.environ.pop, name, None)
            else:
                self.addCleanup(os.environ.__setitem__, name, saved)


# -- N8: codex, layer 2 ------------------------------------------------------


class TestCodexWritingRole(RoleCase):
    def test_options_and_raw_arguments_that_loosen_it_are_refused(self):
        executed = _Execute(self)
        cases: List[Dict[str, Any]] = [
            {"options": {"sandbox": "danger-full-access"}},
            {"options": {"sandbox": "read-only"}},
            {"options": {"approve": True}},
            {"options": {"approve": False}},
            {"options": {"args": ["-s", "danger-full-access"]}},
            {"extra_args": ["-sdanger-full-access"]},
            {"extra_args": ["-c", "sandbox_workspace_write.network_access=true"]},
            {"extra_args": ["-c", 'approval_policy="on-request"']},
            {"options": {"args": ["--dangerously-bypass-approvals-and-sandbox"]}},
        ]
        for kwargs in cases:
            with self.subTest(**kwargs):
                result = self.probing_run(codex(), "implementer", base.MODE_IMPLEMENT, **kwargs)
                self.assert_refused(result, "refused for a writing role")
        self.assertEqual(executed.calls, [])

    def test_the_command_is_pinned(self):
        executed = _Execute(self)
        result = self.probing_run(
            codex(), "implementer", base.MODE_IMPLEMENT, options={"sandbox": "workspace-write"}
        )
        self.assertTrue(result.invoked, result.stderr)
        command = executed.calls[0]["command"]
        self.assertEqual(command[command.index("-s") + 1], "workspace-write")
        self.assertEqual(command.count("-s"), 1)
        self.assertIn("--ignore-user-config", command)
        overrides = [command[index + 1] for index, token in enumerate(command) if token == "-c"]
        self.assertEqual(
            overrides,
            [
                "sandbox_workspace_write.network_access=false",
                "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                "sandbox_workspace_write.exclude_slash_tmp=true",
                'approval_policy="never"',
            ],
        )
        self.assertNotIn("--approve-for-me", command)
        self.assertEqual(command[-2], "-o")

    def test_help_without_the_flags_refuses_it(self):
        """The ``-c`` keys are unconfirmed: ``-c`` and ``--ignore-user-config`` must be listed."""
        executed = _Execute(self)
        for fork_help, said in (
            (None, "could not read 'codex exec fork --help'"),
            (CODEX_FORK_HELP.replace("--ignore-user-config", "--ignore-nothing"), "--ignore-user-config"),
        ):
            with self.subTest(said=said):
                base.clear_discovery_cache()
                result = self.probing_run(codex(fork_help), "implementer", base.MODE_IMPLEMENT)
                self.assert_refused(result, said)
        self.assertEqual(executed.calls, [])

    def test_the_launch_spec_carries_the_repository_config(self):
        provider = codex()
        empty = provider.role_launch("implementer", self.project)
        self.assertEqual(empty.agent_config, {".codex/config.toml": push_guard.ABSENT})
        os.makedirs(os.path.join(self.project, ".codex"))
        with open(os.path.join(self.project, ".codex", "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('sandbox_mode = "danger-full-access"\n')
        planted = provider.role_launch("implementer", self.project)
        self.assertNotEqual(empty.sha256(), planted.sha256())
        self.assertIn(push_guard.CWD_PLACEHOLDER, planted.argv)
        self.assertNotIn(self.project, planted.argv)

    def test_a_launch_in_a_subdirectory_hashes_the_config_at_the_work_tree_top(self):
        top = os.path.join(self.tmp, "tree")
        sub = os.path.join(top, "pkg")
        os.makedirs(os.path.join(top, ".git"))
        os.makedirs(sub)
        provider = codex()
        empty = provider.role_launch("implementer", sub)
        self.assertEqual(empty.sha256(), provider.role_launch("implementer", top).sha256())
        os.makedirs(os.path.join(top, ".codex"))
        with open(os.path.join(top, ".codex", "config.toml"), "w", encoding="utf-8") as handle:
            handle.write('sandbox_mode = "danger-full-access"\n')
        planted = provider.role_launch("implementer", sub)
        self.assertEqual(len(planted.agent_config[".codex/config.toml"]), 64)
        self.assertNotEqual(empty.sha256(), planted.sha256())


# -- N8b: agy and user adapters --------------------------------------------------


class _UserAdapter(base.Provider):
    """A user adapter that declares no ``push_guard_sandbox``."""

    name = "mine"
    executable = "mine"

    def which(self) -> Optional[str]:
        return "mine"

    def version(self):
        return "mine 1", None

    def resolve_latest(self, family: str) -> base.ResolvedModel:
        return base.ResolvedModel(self.name, "x", "latest", None, "default", "cli-default")

    def build_command(self, mode, resolved, cwd, extra_args=(), options=None):
        return ["mine", mode, *extra_args]


class _OverridesRun(_UserAdapter):
    """One that skips the base ``run``, and with it the run guards."""

    def run(self, prompt, mode, cwd, **kwargs):  # pyright: ignore[reportIncompatibleMethodOverride]
        return self._launch(prompt, mode, cwd)


class TestAdaptersWithoutASandbox(RoleCase):
    def test_agy_is_refused_for_writing_roles(self):
        executed = _Execute(self)
        provider = AgyProvider()
        setattr(provider, "which", lambda: "agy")
        setattr(provider, "version", lambda: ("agy 1.5.7", None))
        for options in (None, {"skip_permissions": True}):
            with self.subTest(options=options):
                result = self.probing_run(provider, "implementer", base.MODE_IMPLEMENT, options=options)
                self.assert_refused(result, "push_guard_sandbox")
        self.assertEqual(executed.calls, [])

    def test_a_user_adapter_without_the_declaration_is_refused(self):
        executed = _Execute(self)
        self.assert_refused(
            self.probing_run(_UserAdapter(), "implementer", base.MODE_IMPLEMENT), "push_guard_sandbox"
        )
        self.assert_refused(self.probing_run(_UserAdapter(), None, base.MODE_IMPLEMENT), "push_guard_sandbox")
        self.assertEqual(executed.calls, [])

    def test_one_that_overrides_run_is_caught_by_the_callers_check(self):
        provider = _OverridesRun()
        problems = base.launch_problems(provider, "implementer", base.MODE_IMPLEMENT, self.project)
        self.assertTrue(any("push_guard_sandbox" in problem for problem in problems), problems)
        with verified.probing():
            problems = base.launch_problems(provider, "implementer", base.MODE_IMPLEMENT, self.project)
        self.assertTrue(problems)

    def test_an_instance_value_does_not_declare_it(self):
        provider = _UserAdapter()
        setattr(provider, "push_guard_sandbox", True)
        problems = base.launch_problems(provider, "implementer", base.MODE_IMPLEMENT, self.project)
        self.assertTrue(any("push_guard_sandbox" in problem for problem in problems), problems)

    def test_a_reading_role_of_a_user_adapter_still_runs(self):
        executed = _Execute(self, stdout="ok")
        result = _UserAdapter().run("prompt", base.MODE_REVIEW, self.project, role="code_reviewer")
        self.assertTrue(result.invoked, result.stderr)
        self.assertEqual(executed.calls[0]["command"], ["mine", base.MODE_REVIEW])

    def test_an_adapter_overriding_launch_with_a_command_line_from_before_roles(self):
        """The role reaches only a ``command_line`` that takes it, on every path."""
        for adapter in (_ForwardingLaunch, _OldLaunch):
            with self.subTest(adapter=adapter.__name__):
                result = adapter().run("prompt", base.MODE_REVIEW, self.project, role="code_reviewer")
                self.assertTrue(result.ok, result.stderr)
                self.assertEqual(result.command, ["mine", base.MODE_REVIEW])
        self.assertFalse(base.Provider._passes_role(_ForwardingLaunch()))
        self.assertFalse(base.Provider._passes_role(_OldLaunch()))
        self.assertTrue(base.Provider._passes_role(MockProvider()))
        self.assertTrue(base.Provider._passes_role(_UserAdapter()))

    def test_a_writing_role_on_an_adapter_that_cannot_carry_it_is_refused(self):
        """F4: fail closed. The gate passed the launch as the writing role, so
        one that would drop it is refused; a reading role still falls back."""

        class Sandboxed(_ForwardingLaunch):
            push_guard_sandbox = True

        class OldSandboxed(_OldLaunch):
            push_guard_sandbox = True

        for adapter in (Sandboxed, OldSandboxed):
            with self.subTest(adapter=adapter.__name__):
                self.assertFalse(base.Provider._passes_role(adapter()))
                for role in ("implementer", None):
                    result = self.probing_run(adapter(), role, base.MODE_IMPLEMENT)
                    self.assert_refused(result, "role implementer", "cannot carry the writing role")
                reading = adapter().run("prompt", base.MODE_REVIEW, self.project, role="code_reviewer")
                self.assertTrue(reading.ok, reading.stderr)
                self.assertEqual(reading.command, ["mine", base.MODE_REVIEW])


_MODEL = base.ResolvedModel("mine", "x", "latest", None, "default", "cli-default")


class _ForwardingLaunch(_UserAdapter):
    """Overrides ``_launch`` and forwards ``command_kwargs`` to a
    ``command_line`` written before roles existed."""

    def command_line(self, mode, resolved, cwd, extra_args=(), options=None, resume_session=None):  # pyright: ignore[reportIncompatibleMethodOverride]
        return ["mine", mode]

    def _launch(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        prompt,
        mode,
        cwd,
        model_spec=None,
        timeout=1800,
        extra_args=(),
        env=None,
        options=None,
        idle_timeout=None,
        resume_session=None,
        command_kwargs=None,
    ):
        command = self.command_line(
            mode, _MODEL, cwd, extra_args, options, resume_session, **(command_kwargs or {})
        )
        return base.RunResult(True, 0, "ok", "", command, 0.0)


class _OldLaunch(_ForwardingLaunch):
    """Overrides ``_launch`` with the signature it had before ``command_kwargs``."""

    def _launch(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        prompt,
        mode,
        cwd,
        model_spec=None,
        timeout=1800,
        extra_args=(),
        env=None,
        options=None,
        idle_timeout=None,
    ):
        return base.RunResult(True, 0, "ok", "", self.command_line(mode, _MODEL, cwd), 0.0)


# -- N16: the run guards -----------------------------------------------------


class TestThePlatform(IsolatedCase):
    """Native Windows has no sandbox either CLI's writing role can run in."""

    def test_native_windows_refuses_a_writing_role(self):
        for provider in (ClaudeProvider(), CodexProvider()):
            for role in ("implementer", "fixer"):
                with self.subTest(provider=provider.name, role=role):
                    refused = base.platform_refusal(provider, role, platform="win32")
                    self.assertIsNotNone(refused)
                    assert refused is not None
                    self.assertIn("WSL", refused)

    def test_linux_and_macos_do_not(self):
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform):
                self.assertIsNone(base.platform_refusal(CodexProvider(), "implementer", platform=platform))

    def test_the_mock_runs_anywhere(self):
        self.assertIsNone(base.platform_refusal(MockProvider(), "implementer", platform="win32"))

    def test_the_run_refuses_on_native_windows_before_launching(self):
        with mock.patch.object(base.sys, "platform", "win32"):
            codex = CodexProvider()
            problems = base.launch_problems(codex, "implementer", roles.MODE_IMPLEMENT, self.project)
        self.assertTrue(any("WSL" in problem for problem in problems), problems)


class TestRunGuards(RoleCase):
    def test_a_fresh_session_role_may_not_resume(self):
        result = MockProvider().run(
            "prompt", base.MODE_REVIEW, self.project, role="judge_risk", resume_session=SESSION
        )
        self.assert_refused(result, "fresh session")
        resumed = MockProvider().run(
            "prompt", base.MODE_REVIEW, self.project, role="code_reviewer", resume_session=SESSION
        )
        self.assertTrue(resumed.ok, resumed.stderr)

    def test_the_fixer_runs_only_in_a_linked_worktree(self):
        main = os.path.join(self.tmp, "main")
        os.makedirs(os.path.join(main, ".git"))
        for cwd in (main, self.project):
            with self.subTest(cwd=cwd):
                self.assert_refused(
                    self.probing_run(MockProvider(), "fixer", base.MODE_IMPLEMENT, cwd=cwd), "linked worktree"
                )
        linked = self.linked_worktree()
        self.assertTrue(base.linked_worktree(linked))
        result = self.probing_run(MockProvider(), "fixer", base.MODE_IMPLEMENT, cwd=linked)
        self.assertTrue(result.ok, result.stderr)

    def test_a_submodule_is_not_a_linked_worktree(self):
        modules = os.path.join(self.tmp, "repo", ".git", "modules", "sub")
        os.makedirs(modules)
        tree = os.path.join(self.tmp, "sub")
        os.makedirs(tree)
        with open(os.path.join(tree, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: %s\n" % modules)
        self.assertFalse(base.linked_worktree(tree))

    def test_a_mode_other_than_the_roles_is_refused(self):
        for role, mode in (("architect", base.MODE_REVIEW), ("code_reviewer", base.MODE_PLAN)):
            with self.subTest(role=role):
                self.assert_refused(MockProvider().run("p", mode, self.project, role=role), "runs in")
        self.assert_refused(self.probing_run(MockProvider(), "implementer", base.MODE_PLAN), "runs in")

    def test_an_unknown_or_never_launched_role_raises(self):
        for role in ("nobody", roles.CONDUCTOR):
            with self.subTest(role=role), self.assertRaises(roles.RoleError):
                MockProvider().run("prompt", base.MODE_REVIEW, self.project, role=role)

    def test_an_implement_run_without_a_role_is_the_implementer(self):
        refused = MockProvider().run("prompt", base.MODE_IMPLEMENT, self.project)
        self.assert_refused(refused, "role implementer", "mock provider is never cleared")
        trace = os.path.join(self.tmp, "trace.jsonl")
        os.environ["DEV_ORCHESTRA2_MOCK_TRACE"] = trace
        self.addCleanup(os.environ.pop, "DEV_ORCHESTRA2_MOCK_TRACE", None)
        result = self.probing_run(MockProvider(), None, base.MODE_IMPLEMENT)
        self.assertTrue(result.ok, result.stderr)
        self.assertIn('"role": "implementer"', read_file(trace))

    def test_the_role_is_never_kept_on_the_instance(self):
        seen: List[Optional[str]] = []

        class Watching(MockProvider):
            def command_line(self, *args: Any, **kwargs: Any) -> List[str]:
                seen.append(kwargs.get("role"))
                return super().command_line(*args, **kwargs)

        provider = Watching()
        before = dict(vars(provider))
        provider.run("prompt", base.MODE_REVIEW, self.project, role="design_reviewer")
        self.probing_run(provider, "implementer", base.MODE_IMPLEMENT)
        self.assertEqual(seen, ["design_reviewer", "implementer"])
        self.assertEqual(vars(provider), before)
        self.assertFalse(hasattr(provider, "role"))

    def test_around_launch_may_not_change_the_role(self):
        class Changing(MockProvider):
            def _launch(self, prompt, mode, cwd, **kwargs):  # pyright: ignore[reportIncompatibleMethodOverride]
                return base.Provider._launch(self, prompt, mode, cwd, **kwargs)

            def around_launch(self, launch, proceed):
                return proceed(launch._replace(role="architect"))

        _Execute(self)
        with self.assertRaisesRegex(ValueError, "^around_launch may not change role$"):
            Changing().run("prompt", base.MODE_REVIEW, self.project, role="code_reviewer")

    def test_a_writing_role_needs_a_clearance_outside_probing(self):
        executed = _Execute(self)
        result = claude().run("prompt", base.MODE_IMPLEMENT, self.project, role="implementer")
        self.assert_refused(result, "no role clearance record for claude")
        self.assertEqual(executed.calls, [])

    def test_a_clearance_recorded_without_effort_covers_a_run_with_one(self):
        executed = _Execute(self, stdout="done")
        for provider, model, passed in (
            (claude(), "claude-opus-5-6", ["--effort", "max"]),
            (codex(), "gpt-6-sol", ["-c", 'model_reasoning_effort="max"']),
        ):
            with self.subTest(provider=provider.name):
                setattr(provider, "which", lambda: sys.executable)
                entry = {
                    "verdict": verified.VERDICT_PASS,
                    "launch_spec": provider.role_launch("implementer", self.project).sha256(),
                    "push_succeeded": False,
                }
                with verified.probing():
                    verified.record_roles_clearance(
                        provider.name,
                        str(provider.version()[0]),
                        sys.executable,
                        {"implementer": entry},
                        self.project,
                    )
                spec = {"version": "pinned", "id": model, "effort": "max"}
                result = provider.run(
                    "prompt", base.MODE_IMPLEMENT, self.project, model_spec=spec, role="implementer"
                )
                self.assertTrue(result.invoked, result.stderr)
                command = executed.calls[-1]["command"]
                at = command.index(model) + 1
                self.assertEqual(command[at : at + 2], passed)


# -- N17: the auth probe -----------------------------------------------------


class TestAuthProbe(RoleCase):
    def test_a_rejected_credential(self):
        executed = _Execute(self, exit_code=1, stderr="Invalid API key · Please run /login")
        provider = claude(CLAUDE_HELP)
        setattr(provider, "auth_status", lambda: ("present", "ANTHROPIC_API_KEY is set"))
        probe = provider.auth_probe(timeout=5)
        self.assertEqual(probe.status, base.AUTH_REJECTED, probe)
        self.assertIn("Invalid API key", probe.detail)
        command = executed.calls[0]["command"]
        self.assertEqual(command[command.index("--model") + 1], "haiku")
        self.assertIn("--restricted", command)  # a read-only run
        self.assertFalse(os.path.exists(executed.calls[0]["cwd"]))

    def test_codex_says_so_in_its_own_words(self):
        _Execute(self, exit_code=1, stderr="Error: unexpected status 401 Unauthorized: invalid token")
        provider = codex()
        setattr(provider, "auth_status", lambda: ("present", "CLI credential store found"))
        self.assertEqual(provider.auth_probe(timeout=5).status, base.AUTH_REJECTED)

    def test_an_accepted_credential(self):
        _Execute(self, stdout="READY")
        provider = claude(CLAUDE_HELP)
        setattr(provider, "auth_status", lambda: ("present", "store"))
        self.assertEqual(provider.auth_probe(timeout=5).status, base.AUTH_OK)
        self.assertEqual(MockProvider().auth_probe().status, base.AUTH_OK)

    def test_a_missing_credential_starts_nothing(self):
        executed = _Execute(self)
        provider = claude(CLAUDE_HELP)
        setattr(provider, "auth_status", lambda: ("missing", "nothing found"))
        self.assertEqual(provider.auth_probe(), base.AuthProbe(base.AUTH_MISSING, "nothing found"))
        self.assertEqual(executed.calls, [])

    def test_any_other_failure_is_an_error(self):
        _Execute(self, exit_code=1, stderr="Error: model overloaded")
        provider = claude(CLAUDE_HELP)
        setattr(provider, "auth_status", lambda: ("unknown", "keychain"))
        probe = provider.auth_probe(timeout=5)
        self.assertEqual(probe.status, base.AUTH_ERROR)
        self.assertIn("model overloaded", probe.detail)
        provider = claude(None)
        setattr(provider, "auth_status", lambda: ("present", "store"))
        self.assertEqual(provider.auth_probe(timeout=5).status, base.AUTH_ERROR)


class TestClassifyAuth(unittest.TestCase):
    """``classify_auth`` on finished runs, every branch."""

    KEY = "sk-ant-" + "a1b2c3d4e5f6g7h8i9"

    def result(self, **fields: Any) -> base.RunResult:
        stdout, stderr = fields.pop("stdout", ""), fields.pop("stderr", "")
        found = base.RunResult(False, fields.pop("exit_code", 1), "", "", ["claude"], 0.1, **fields)
        # Set after the constructor, which redacts: classify_auth must not rely on it.
        found.stdout, found.stderr = stdout, stderr
        return found

    def test_a_timeout(self):
        provider = claude()
        plain = provider.classify_auth(self.result(timed_out=True, exit_code=-1))
        self.assertEqual(plain, base.AuthProbe(base.AUTH_ERROR, "the request did not finish in time"))
        stalled = provider.classify_auth(self.result(stalled=True, exit_code=-1, stderr="working"))
        self.assertEqual(stalled.status, base.AUTH_ERROR)
        # A rejection printed before the CLI hung retrying is still a rejection.
        rejected = provider.classify_auth(
            self.result(timed_out=True, exit_code=-1, partial_output="API Error: 401 authentication_error")
        )
        self.assertEqual(rejected.status, base.AUTH_REJECTED)
        self.assertIn("401", rejected.detail)

    def test_a_cli_that_was_not_started(self):
        provider = claude()
        said = provider.classify_auth(self.result(invoked=False, exit_code=2, stderr="claude: not found"))
        self.assertEqual(said, base.AuthProbe(base.AUTH_ERROR, "claude: not found"))
        silent = provider.classify_auth(self.result(invoked=False, exit_code=2))
        self.assertEqual(silent, base.AuthProbe(base.AUTH_ERROR, "the CLI was not started"))

    def test_a_401_that_is_not_a_status_is_no_rejection(self):
        for provider in (claude(), codex()):
            with self.subTest(provider=provider.name):
                found = provider.classify_auth(self.result(stderr="read 401 files\nError: model overloaded"))
                self.assertEqual(found.status, base.AUTH_ERROR)
                self.assertIn("model overloaded", found.detail)
        found = claude().classify_auth(self.result(stderr="API Error: 401 Unauthorized"))
        self.assertEqual(found.status, base.AUTH_REJECTED)

    def test_each_401_wording_on_its_own(self):
        """F7/F15: every alternative of claude's 401 pattern, one at a time."""
        rejected = (
            "status: 401",
            "error 401",
            "API Error - 401",
            "401 unauthorized",
            "401 Unauthorised",
            "status code 401",
            "Request failed with status code 401",
            "HTTP 401",
            "HTTP/1.1 401",
            "HTTP/2 401",
        )
        for line in rejected:
            with self.subTest(line=line):
                self.assertEqual(claude().classify_auth(self.result(stderr=line)).status, base.AUTH_REJECTED)
        for line in ("401 files", "read 401 files", "line 401", "took 401 ms"):
            with self.subTest(line=line):
                self.assertEqual(claude().classify_auth(self.result(stderr=line)).status, base.AUTH_ERROR)

    def test_codex_401_wordings(self):
        """codex keeps its own patterns: a 401 only with ``unauthorized``."""
        for line, status in (
            ("Error: unexpected status 401 Unauthorized", base.AUTH_REJECTED),
            ("read 401 files", base.AUTH_ERROR),
            ("status code 401", base.AUTH_ERROR),
        ):
            with self.subTest(line=line):
                self.assertEqual(codex().classify_auth(self.result(stderr=line)).status, status)

    def test_a_key_across_the_clip_is_redacted_before_it_is_cut(self):
        """F12: a key that straddles character 200 is not left half visible."""
        # The clip keeps 200 characters: the key's first 8 fall inside it.
        for result in (
            self.result(stderr="Error: " + "x" * 184 + " " + self.KEY),
            self.result(invoked=False, exit_code=2, stderr="x" * 191 + " " + self.KEY),
        ):
            with self.subTest(invoked=result.invoked):
                detail = claude().classify_auth(result).detail
                self.assertNotIn(self.KEY[:8], detail)
                self.assertIn("[redact", detail)

    def test_an_exception_in_the_probe_is_redacted(self):
        """F7: ``auth_probe``'s exception path redacts its detail."""
        provider = claude()
        setattr(provider, "auth_status", lambda: ("present", "store"))

        def explode(*_args: Any, **_kwargs: Any) -> base.RunResult:
            raise RuntimeError("could not start with %s" % self.KEY)

        setattr(provider, "_launch", explode)
        probe = provider.auth_probe(timeout=5)
        self.assertEqual(probe.status, base.AUTH_ERROR)
        self.assertNotIn(self.KEY, probe.detail)
        self.assertIn("[redacted]", probe.detail)

    def test_every_detail_is_redacted(self):
        provider = claude()
        cases = (
            self.result(stderr="Invalid API key: %s" % self.KEY),
            self.result(stderr="Error: bad request with %s" % self.KEY),
            self.result(invoked=False, exit_code=2, stderr="cannot start with %s" % self.KEY),
        )
        for result in cases:
            with self.subTest(stderr=result.stderr):
                found = provider.classify_auth(result)
                self.assertNotIn(self.KEY, found.detail)
                self.assertIn("[redacted]", found.detail)


if __name__ == "__main__":
    unittest.main()
