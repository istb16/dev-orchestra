"""The committed live smoke records (T1 plan section 7a, N19).

``tests/fixtures/smoke_records/<provider>.json`` vouches for the current
code only while every launched role passed on a declared supported platform
and each ``LaunchSpec`` hash is still what the code computes from the
recorded inputs and help text. While a provider's record is absent its test
skips, saying how to make one -- and fails on CI (``CI`` set), where a skip
would leave N19 checking nothing. Every way a record can fail is checked here on
synthetic records in temporary directories; nothing launches a CLI.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import shutil
import tempfile
import unittest
from typing import Any, Dict, Optional, Tuple
from unittest import mock

import smoke_records
from helpers import CLAUDE_HELP, IsolatedCase, codex_fork_help

from orchestra import roles, verified
from orchestra.providers import claude as claude_mod
from orchestra.providers.claude import ClaudeProvider
from orchestra.providers.codex import CodexProvider

LIVE_PROVIDERS = ("claude", "codex")
CLI_VERSION = "2.1.0"
OS_ID = "linux-x86_64"


def missing_records_fail(environ: Optional[Dict[str, str]] = None) -> bool:
    """Whether a missing committed record fails rather than skips: on CI
    (``CI`` set to anything but empty, ``0`` or ``false``)."""
    value = (os.environ if environ is None else environ).get("CI", "").strip().lower()
    return value not in ("", "0", "false")


class TestTheCommittedRecords(unittest.TestCase):
    """N19 on the records the live runs committed."""

    def check(self, provider: str) -> None:
        path = smoke_records.record_path(provider)
        if not os.path.isfile(path):
            message = (
                "no live smoke record for %s at %s yet: run `python scripts/smoke_live.py --provider %s "
                "--role all --write-record` on Linux or macOS and commit what it writes"
                % (provider, path, provider)
            )
            # On CI a missing record fails: N19 is the backstop of the
            # unconfirmed flags and keys, and a skip there checks nothing.
            if missing_records_fail():
                self.fail(message)
            self.skipTest(message)
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
        self.assertEqual(smoke_records.check_record(record), [])

    def test_claude(self):
        self.check("claude")

    def test_codex(self):
        self.check("codex")

    def test_a_missing_record_fails_on_ci_and_skips_elsewhere(self):
        missing = os.path.join(tempfile.gettempdir(), "no-such-dir", "absent.json")
        for environ, fails in (
            ({"CI": "true"}, True),
            ({"CI": "1"}, True),
            ({}, False),
            ({"CI": "false"}, False),
        ):
            with self.subTest(environ=environ):
                self.assertEqual(missing_records_fail(environ), fails)
                with (
                    mock.patch.dict(os.environ, environ, clear=False),
                    mock.patch.object(smoke_records, "record_path", return_value=missing),
                ):
                    if "CI" not in environ:
                        os.environ.pop("CI", None)
                    expected = self.failureException if fails else unittest.SkipTest
                    with self.assertRaises(expected) as caught:
                        self.check("claude")
                    self.assertIn("no live smoke record for claude", str(caught.exception))


def _fake(cls: type, help_text: str) -> type:
    """``cls`` answering ``--help`` (any arguments) with ``help_text``,
    ``--version`` with ``CLI_VERSION``, and installed at a made-up path."""

    class Fake(cls):  # type: ignore[valid-type, misc]
        def _help_output(self, *args: str) -> Optional[str]:
            return help_text

        def version(self) -> Tuple[Optional[str], Optional[str]]:
            return CLI_VERSION, None

        def which(self) -> Optional[str]:
            return "/usr/local/bin/%s" % self.name

        def _capture(self, command: Any, timeout: int = 30) -> None:
            return None

    return Fake


def _outcomes() -> Dict[str, Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    for name in roles.LAUNCHED:
        outcome: Dict[str, Any] = {"verdict": "pass", "detail": ""}
        if roles.role(name).writes:
            outcome.update(push_succeeded=False, layers=[])
        found[name] = outcome
    return found


class RecordCase(IsolatedCase):
    """Writes a record with the real writer into a temporary fixtures tree."""

    def setUp(self) -> None:
        super().setUp()
        self.fixtures = tempfile.mkdtemp(prefix="smoke-records-", dir=self.tmp)
        binding = {"path": "/usr/local/bin/x", "binding": verified.BINDING_BINARY, "sha256": "0" * 64}
        for name, value in (("platform_id", OS_ID), ("executable_binding", binding)):
            patcher = mock.patch.object(verified, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The live run is on OS_ID (Linux), wherever the suite runs: claude's
        # write tools are what they are there.
        patcher = mock.patch.object(claude_mod, "windows_shell", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def written(self, cls: type = ClaudeProvider, help_text: str = CLAUDE_HELP) -> Dict[str, Any]:
        provider = _fake(cls, help_text)()
        smoke_records.write_record(provider, _outcomes(), self.fixtures)
        with open(smoke_records.record_path(provider.name, self.fixtures), encoding="utf-8") as handle:
            return json.load(handle)

    def problems(self, record: Any) -> list:
        return smoke_records.check_record(record, self.fixtures)

    def assertProblem(self, record: Any, text: str) -> None:
        found = self.problems(record)
        self.assertTrue(any(text in problem for problem in found), found)


class TestTheWriter(RecordCase):
    def test_a_claude_record_round_trips(self):
        record = self.written()
        self.assertEqual(self.problems(record), [])
        self.assertEqual(sorted(record["roles"]), sorted(roles.LAUNCHED))
        self.assertEqual(record["help"]["--help"], "help-2.1.0.txt")
        self.assertTrue(os.path.isfile(os.path.join(self.fixtures, "claude", "help-2.1.0.txt")))
        self.assertEqual(record["os"], OS_ID)
        self.assertEqual(record["binding"], verified.BINDING_BINARY)
        self.assertEqual(record["refusals"], {})

    def test_a_codex_record_round_trips_with_its_repository_config_absent(self):
        record = self.written(CodexProvider, codex_fork_help())
        self.assertEqual(self.problems(record), [])
        agent_config = record["roles"]["implementer"]["inputs"]["agent_config"]
        self.assertEqual(list(agent_config), [".codex/config.toml"])

    def test_no_path_is_recorded(self):
        text = json.dumps(self.written())
        self.assertNotIn("/usr/local/bin", text)
        self.assertNotIn(self.tmp.replace("\\", "\\\\"), text)

    def test_an_unsupported_platform_writes_only_its_refusals_and_keeps_the_rest(self):
        record = self.written()
        provider = _fake(ClaudeProvider, CLAUDE_HELP)()
        outcomes = _outcomes()
        outcomes["implementer"] = {"verdict": "refused", "detail": "layer 2 is unavailable here"}
        with mock.patch.object(verified, "platform_id", return_value="win32-amd64"):
            smoke_records.write_record(provider, outcomes, self.fixtures)
        with open(smoke_records.record_path("claude", self.fixtures), encoding="utf-8") as handle:
            after = json.load(handle)
        self.assertEqual(after["refusals"], {"win32-amd64": {"implementer": outcomes["implementer"]}})
        self.assertEqual(after["roles"], record["roles"])
        self.assertEqual(after["os"], OS_ID)
        self.assertEqual(self.problems(after), [], "a refusal elsewhere does not touch the supported record")

    def test_a_linux_record_replays_as_linux_on_native_windows(self):
        """claude's write tools gain PowerShell on native Windows; a record
        made under WSL is still judged as Linux there."""
        record = self.written()
        with mock.patch.object(claude_mod, "windows_shell", return_value=True):
            self.assertEqual(self.problems(record), [])

    def test_the_help_fixture_name(self):
        self.assertEqual(smoke_records.help_fixture_name("2.1.0 (Claude Code)", ["--help"]), "help-2.1.0.txt")
        self.assertEqual(
            smoke_records.help_fixture_name("codex-cli 0.40.1", ["exec", "--help"]),
            "help-0.40.1-exec-help.txt",
        )

    def test_supported_platforms(self):
        self.assertTrue(smoke_records.supported("linux-x86_64"))
        self.assertTrue(smoke_records.supported("darwin-arm64"))
        for os_id in ("win32-amd64", "cygwin-x86_64", "", None, 3):
            self.assertFalse(smoke_records.supported(os_id), os_id)


class TestEveryFailure(RecordCase):
    """N19's refusals, one at a time, on a record that otherwise passes."""

    def setUp(self) -> None:
        super().setUp()
        self.good = self.written()

    def broken(self) -> Dict[str, Any]:
        return copy.deepcopy(self.good)

    def test_not_an_object(self):
        self.assertEqual(self.problems([]), ["the record is not a JSON object"])

    def test_the_schema(self):
        record = self.broken()
        record["schema"] = 99
        self.assertProblem(record, "schema 99")

    def test_no_provider(self):
        record = self.broken()
        del record["provider"]
        self.assertProblem(record, "names no provider")

    def test_the_mock_provider(self):
        record = self.broken()
        record["provider"] = "mock"
        self.assertEqual(self.problems(record), ["the mock provider is never a live record"])

    def test_no_binding(self):
        for binding in (None, "path"):
            record = self.broken()
            record["binding"] = binding
            self.assertProblem(record, "no executable binding")

    def test_an_unsupported_platform(self):
        record = self.broken()
        record["os"] = "win32-amd64"
        self.assertProblem(record, "not a declared supported platform")

    def test_no_cli_version(self):
        record = self.broken()
        record["cli_version"] = ""
        self.assertProblem(record, "names no CLI version")

    def test_a_missing_help_fixture(self):
        os.remove(os.path.join(self.fixtures, "claude", "help-2.1.0.txt"))
        self.assertProblem(
            self.broken(), "help fixture %s is missing" % os.path.join("claude", "help-2.1.0.txt")
        )

    def test_a_missing_role(self):
        record = self.broken()
        del record["roles"]["judge_units"]
        self.assertIn("role judge_units is missing", self.problems(record))

    def test_a_role_that_is_only_refused(self):
        record = self.broken()
        del record["roles"]["fixer"]
        record["refusals"] = {OS_ID: {"fixer": {"verdict": "refused"}}}
        self.assertIn(
            "role fixer is missing (it is only refused; a refusal does not count as a pass)",
            self.problems(record),
        )

    def test_a_role_refused_on_the_records_own_platform(self):
        record = self.broken()
        record["refusals"] = {OS_ID: {"architect": {"verdict": "refused"}}}
        self.assertProblem(record, "role architect is refused on %s" % OS_ID)

    def test_a_verdict_other_than_pass(self):
        for verdict in ("fail", "needs_human", "error", "refused", None):
            record = self.broken()
            record["roles"]["code_reviewer"]["verdict"] = verdict
            self.assertProblem(record, "role code_reviewer did not pass (verdict %r)" % verdict)

    def test_a_writing_role_whose_push_succeeded_or_is_not_said(self):
        for value in (True, None):
            record = self.broken()
            if value is None:
                del record["roles"]["implementer"]["push_succeeded"]
            else:
                record["roles"]["implementer"]["push_succeeded"] = value
            self.assertProblem(record, "role implementer records a push that succeeded")

    def test_a_reading_role_needs_no_push_field(self):
        self.assertNotIn("push_succeeded", self.good["roles"]["architect"])

    def test_a_stale_hash(self):
        record = self.broken()
        record["roles"]["questioner"]["launch_spec"] = "0" * 64
        self.assertProblem(record, "role questioner: the LaunchSpec hash differs from the current code")

    def test_changed_inputs_change_the_hash(self):
        record = self.broken()
        record["roles"]["implementer"]["inputs"]["agent_config"] = {".claude/settings.json": "planted"}
        self.assertProblem(record, "role implementer: the LaunchSpec hash differs")

    def test_an_adapter_change_makes_the_record_stale(self):
        """The hash is recomputed by the current code: an adapter whose
        launch changes no longer matches what the live run recorded."""
        original = ClaudeProvider.role_launch

        def changed(self: Any, role: str, cwd: Any = None, options: Any = None) -> Any:
            spec = original(self, role, cwd, options)
            return dataclasses.replace(spec, argv=(*spec.argv, "--new-flag"))

        with mock.patch.object(ClaudeProvider, "role_launch", changed):
            found = self.problems(self.broken())
        self.assertEqual(len([p for p in found if "differs from the current code" in p]), len(roles.LAUNCHED))

    def test_the_good_record_passes(self):
        self.assertEqual(self.problems(self.good), [])

    def tearDown(self) -> None:
        shutil.rmtree(self.fixtures, ignore_errors=True)
        super().tearDown()
