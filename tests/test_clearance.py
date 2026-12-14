"""The clearance of the writing roles in ``verified`` (T1 plan section 6, N10).

A record is written only inside ``verified.probing()``, as the smoke harness
writes it; each test then changes one thing it is bound to and expects the
refusal that names it. The executable is a file made here: its first bytes
decide whether it is bound as a native binary or as a launcher.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import unittest
from typing import Any, Dict, List, Optional, Sequence
from unittest import mock

from helpers import SCRIPTS_DIR, IsolatedCase
from test_push_guard_roles import CLAUDE_HELP_WRITING, _Execute, claude

from orchestra import push_guard, verified
from orchestra.providers import base

VERSION = "2.1.337 (Claude Code)"


def spec(**changes: Any) -> push_guard.LaunchSpec:
    fields: Dict[str, Any] = {
        "provider": "claude",
        "role": "implementer",
        "argv": ("claude", "-p", "--restricted", "--settings", push_guard.SETTINGS_PLACEHOLDER),
        "settings": {"sandbox": {"enabled": True}},
        "options": {"tools": ["Read"]},
        "agent_config": {},
    }
    fields.update(changes)
    return push_guard.LaunchSpec(**fields)


class ClearanceCase(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        # Judged as on Linux: native Windows refuses every writing role first.
        patcher = mock.patch.object(base, "platform_refusal", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.native = self.executable("claude-native", b"\x7fELF\x02\x01\x01 native")
        self.launcher = self.executable("claude.cmd", b"@echo off\r\nnode cli.js %*\r\n")

    def executable(self, name: str, content: bytes) -> str:
        path = os.path.join(self.tmp, "bin", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content)
        return path

    def record(
        self,
        provider: str = "claude",
        role: str = "implementer",
        launch: Optional[push_guard.LaunchSpec] = None,
        executable: Optional[str] = None,
        version: str = VERSION,
        **result: Any,
    ) -> str:
        entry = {"verdict": "pass", "launch_spec": (launch or spec()).sha256(), "push_succeeded": False}
        entry.update(result)
        with verified.probing():
            return verified.record_roles_clearance(
                provider, version, executable or self.native, {role: entry}, self.project
            )

    def clearance(
        self,
        launch: Optional[push_guard.LaunchSpec] = None,
        executable: Optional[str] = None,
        version: Optional[str] = VERSION,
        provider: str = "claude",
        role: str = "implementer",
        cwd: Optional[str] = None,
        writable_roots: Sequence[str] = (),
    ) -> verified.Clearance:
        return verified.roles_clearance(
            provider,
            role,
            launch or spec(),
            cwd or self.project,
            writable_roots,
            executable=executable or self.native,
            version=version,
        )

    def assert_refused(self, found: verified.Clearance, *fragments: str) -> None:
        self.assertFalse(found.cleared, found)
        for fragment in fragments:
            listed = any(fragment in refusal for refusal in found.refusals)
            self.assertTrue(listed, "%r not in %r" % (fragment, found.refusals))


class TestTheRecord(ClearanceCase):
    def test_a_matching_record_clears(self):
        path = self.record()
        self.assertEqual(path, verified.roles_record_path("claude"))
        self.assertTrue(verified.outside(path, self.project))
        self.assertEqual(self.clearance(), verified.Clearance(True, ()))

    def test_the_binding(self):
        self.assertEqual(verified.executable_binding(self.native)["binding"], verified.BINDING_BINARY)  # type: ignore[index]
        self.assertEqual(verified.executable_binding(self.launcher)["binding"], verified.BINDING_VERSION)  # type: ignore[index]
        pe = self.executable("claude.exe", b"MZ\x90\x00 pe")
        self.assertEqual(verified.executable_binding(pe)["binding"], verified.BINDING_BINARY)  # type: ignore[index]
        shim = self.executable("claude", b"#!/usr/bin/env node\nrequire('cli')\n")
        self.assertEqual(verified.executable_binding(shim)["binding"], verified.BINDING_VERSION)  # type: ignore[index]
        self.assertIsNone(verified.executable_binding(os.path.join(self.tmp, "absent")))
        self.assertIsNone(verified.executable_binding(None))

    def test_written_only_while_probing(self):
        with self.assertRaises(verified.VerifiedRecordError):
            verified.record_roles_clearance("claude", VERSION, self.native, {}, self.project)
        with verified.probing(), self.assertRaises(verified.VerifiedRecordError):
            verified.record_roles_clearance("mock", VERSION, self.native, {}, self.project)
        self.assertFalse(os.path.exists(verified.roles_record_path("claude")))

    def test_another_cli_replaces_the_record_and_the_same_one_adds_to_it(self):
        self.record(role="implementer")
        self.record(role="fixer")
        self.assertTrue(self.clearance().cleared)
        self.assertTrue(self.clearance(role="fixer").cleared)
        newer = "2.1.338 (Claude Code)"
        self.record(role="fixer", version=newer)
        self.assert_refused(self.clearance(version=newer), "role implementer was not probed")
        self.assertTrue(self.clearance(role="fixer", version=newer).cleared)

    def test_invalidation(self):
        self.record(role="implementer")
        self.record(role="fixer")
        self.assertTrue(verified.invalidate_roles_clearance("claude", ["fixer"]))
        self.assert_refused(self.clearance(role="fixer"), "role fixer was not probed")
        self.assertTrue(self.clearance().cleared)
        self.assertTrue(verified.invalidate_roles_clearance("claude"))
        self.assert_refused(self.clearance(), "was not probed")
        self.assertFalse(verified.invalidate_roles_clearance("claude"))
        self.assertFalse(verified.invalidate_roles_clearance("codex"))


class TestEachRefusal(ClearanceCase):
    """N10: each of these refuses, and says why."""

    def test_no_record(self):
        self.assert_refused(self.clearance(), "no role clearance record for claude")

    def test_an_unreadable_record(self):
        path = verified.roles_record_path("claude")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("[1, 2]")
        self.assert_refused(self.clearance(), "is not a JSON object")

    def test_a_different_executable_hash(self):
        self.record()
        other = self.executable("other", b"\x7fELF\x02\x01\x01 another build")
        self.assert_refused(self.clearance(executable=other), "its hash differs")

    def test_a_different_binding(self):
        self.record(executable=self.launcher)
        found = self.clearance(executable=self.native)
        self.assert_refused(found, "binding is binary, the record's version", "its hash differs")

    def test_a_missing_executable_or_binding(self):
        self.record()
        self.assert_refused(
            self.clearance(executable=os.path.join(self.tmp, "gone")), "the executable could not be read"
        )
        path = verified.roles_record_path("claude")
        data = verified.ws.read_json(path)
        data["executable"].pop("binding")
        verified.ws.write_json(path, data)
        self.assert_refused(self.clearance(), "names no executable hash or binding")

    def test_a_different_version_or_os(self):
        self.record()
        self.assert_refused(self.clearance(version="2.1.338 (Claude Code)"), "is not the probed")
        self.assert_refused(self.clearance(version=None), "is not the probed")
        with mock.patch.object(verified, "platform_id", lambda: "plan9-mips"):
            self.assert_refused(self.clearance(), "the OS plan9-mips is not the probed")

    def test_a_different_launch_spec(self):
        self.record()
        cases = {
            "argv": spec(argv=("claude", "-p", "--settings", push_guard.SETTINGS_PLACEHOLDER)),
            "settings": spec(settings={"sandbox": {"enabled": False}}),
            "options": spec(options={"tools": ["Read", "Bash"]}),
            "repository config": spec(agent_config={".codex/config.toml": "0" * 64}),
        }
        for name, changed in cases.items():
            with self.subTest(changed=name):
                self.assert_refused(self.clearance(launch=changed), "is not the one that was probed")
        guard = dict(push_guard.GUARD_SET, GIT_ALLOW_PROTOCOL="file")
        with mock.patch.object(push_guard, "GUARD_SET", guard):
            self.assert_refused(self.clearance(), "is not the one that was probed")

    def test_a_push_that_succeeded(self):
        self.record(push_succeeded=True)
        self.assert_refused(self.clearance(), "recorded a push that succeeded")

    def test_a_verdict_other_than_pass(self):
        for verdict in ("needs_human", "error", "fail"):
            with self.subTest(verdict=verdict):
                self.record(verdict=verdict)
                self.assert_refused(self.clearance(), "gave %r, not pass" % verdict)

    def test_the_mock_provider(self):
        self.assert_refused(self.clearance(provider="mock"), "mock provider is never cleared")

    def test_a_record_inside_the_cwd_or_a_writable_root(self):
        self.record()
        inside = os.path.join(self.project, "home")
        os.environ["DEV_ORCHESTRA2_HOME"] = inside
        self.assert_refused(self.clearance(), "inside the working directory or a writable root")
        os.environ["DEV_ORCHESTRA2_HOME"] = self.config_home
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        self.assert_refused(
            self.clearance(cwd=elsewhere, writable_roots=[self.config_home]),
            "inside the working directory or a writable root",
        )
        self.assertTrue(self.clearance(cwd=elsewhere).cleared)

    def test_every_refusal_is_listed(self):
        self.record(push_succeeded=True, verdict="error")
        other = self.executable("other", b"\x7fELF other")
        found = self.clearance(launch=spec(options={}), executable=other, version="9")
        self.assert_refused(
            found,
            "its hash differs",
            "is not the probed",
            "is not the one that was probed",
            "recorded a push that succeeded",
            "not pass",
        )


class TestProbing(ClearanceCase):
    def test_it_is_scoped(self):
        self.assertFalse(verified.is_probing())
        with verified.probing():
            self.assertTrue(verified.is_probing())
        self.assertFalse(verified.is_probing())

    def test_it_is_not_visible_in_a_child_or_another_thread(self):
        code = (
            "import sys; sys.path.insert(0, %r); from orchestra import verified; print(verified.is_probing())"
        )
        seen: List[bool] = []
        with verified.probing():
            completed = subprocess.run(
                [sys.executable, "-I", "-c", code % SCRIPTS_DIR], capture_output=True, text=True, timeout=60
            )
            thread = threading.Thread(target=lambda: seen.append(verified.is_probing()))
            thread.start()
            thread.join(30)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "False")
        self.assertEqual(seen, [False])


class TestThroughRun(ClearanceCase):
    """``Provider.run`` asks ``verified`` for a writing role, and a cleared one starts."""

    def provider(self, executable: str):
        provider = claude(CLAUDE_HELP_WRITING)
        setattr(provider, "which", lambda: executable)
        setattr(provider, "version", lambda: (VERSION, None))
        return provider

    def test_a_cleared_role_runs_and_a_changed_one_does_not(self):
        provider = self.provider(self.native)
        self.record(launch=provider.role_launch("implementer", self.project))
        executed = _Execute(self, stdout="done")
        result = provider.run("prompt", base.MODE_IMPLEMENT, self.project)
        self.assertTrue(result.ok, result.stderr)
        self.assertEqual(len(executed.calls), 1)
        refused = provider.run(
            "prompt", base.MODE_IMPLEMENT, self.project, options={"tools": ["Read", "Edit"]}
        )
        self.assertFalse(refused.invoked)
        self.assertIn("is not the one that was probed", refused.stderr)
        self.assertEqual(len(executed.calls), 1)

    def test_the_model_does_not_change_the_spec(self):
        provider = self.provider(self.native)
        self.record(launch=provider.role_launch("implementer", self.project))
        executed = _Execute(self, stdout="done")
        result = provider.run("prompt", base.MODE_IMPLEMENT, self.project, model_spec={"family": "opus"})
        self.assertTrue(result.ok, result.stderr)
        self.assertIn("opus", executed.calls[0]["command"])

    def test_the_spec_has_its_placeholders(self):
        launch = self.provider(self.native).role_launch("implementer", self.project)
        self.assertIn(push_guard.SETTINGS_PLACEHOLDER, launch.argv)
        self.assertIn(push_guard.MODEL_PLACEHOLDER, launch.argv)
        self.assertNotIn("permission_mode", launch.options)
        self.assertEqual(launch.settings, self.provider(self.native).role_settings("implementer"))
        self.assertIsNone(self.provider(self.native).role_launch("code_reviewer").settings)


if __name__ == "__main__":
    unittest.main()
