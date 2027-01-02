"""``doctor`` (``health``): the CLIs, the configuration, the home, the hooks and the records.

Exit 0 on a clean workflow, exit 1 on a broken chain, a gate with no
``approvals.jsonl`` line, or a home inside the workspace; a cached merge that
main no longer holds. Under a scope stop ``doctor`` still runs, skips
the merged check and makes no git call (the git shim counts them), while
``report metrics`` exits 10 and ``intervene`` records.

The CLIs are judged as ``start`` seats a task (``cast.resolve``): a CLI
missing is a problem only where ``start`` would refuse, and nothing is run
beyond ``--version`` and the look for a credential.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import random
import string
import sys
import tempfile
import types
import unittest
from typing import Any, Dict, List, Tuple
from unittest import mock

import test_fallback as fallback_tests
from helpers import CliCase, git_shim, journaled, run_cli, user_adapter_source

from orchestra import acceptance as acceptance_mod
from orchestra import (
    cast,
    claude_hooks,
    health,
    home_state,
    metrics,
    providers,
    records,
    stage_context,
    stage_runner,
)
from orchestra import config as config_mod
from orchestra import tasks as tasks_mod
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws
from orchestra.providers import base as provider_base
from orchestra.providers.agy import AgyProvider
from orchestra.providers.claude import ClaudeProvider


class DoctorCase(CliCase):
    def setUp(self) -> None:
        super().setUp()
        code, out, err = run_cli("start", "--request", self.request_file, "--task", "1")
        self.assertEqual(code, 0, out + err)

    def doctor(self, expected: int) -> str:
        code, out, err = run_cli("doctor")
        self.assertEqual(code, expected, out + err)
        return out

    def break_the_chain(self) -> None:
        """A line added to ``interventions.jsonl`` by hand: no node journals it."""
        ws.append_jsonl(self.workspace().interventions_path, '{"kind": "forged"}')

    def commit_on_main(self) -> str:
        """Two commits on ``main``; the base's id. ``main`` is then one commit past it."""
        self.write("app.py", "one\n")
        self.commit_all("init")
        self.git("branch", "-M", "main")
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.write("app.py", "two\n")
        self.commit_all("the task")
        return base

    def head_tree(self) -> str:
        return self.git("rev-parse", "HEAD^{tree}").stdout.strip()

    def accept(self, tree: str) -> None:
        """The workflow records ``tree`` as accepted, with the ``approvals.jsonl`` line ``accept`` writes."""
        workspace = self.workspace()
        with journaled():
            state = workspace.read_state()
            state[acceptance_mod.STAGE] = {"tree": tree, "accepted_at": ws.utcnow()}
            workspace.write_state(state)
            with records.locked(workspace) as held:
                held.append_record(ws.APPROVALS_FILE, records.linked({"gate": "accept", "at": ws.utcnow()}))

    def cache(self, sha: str, tree: str, ref: str) -> None:
        store = home_state.open_store(self.project)
        found = {"merged": True, "sha": sha, "at": ws.utcnow(), "source": metrics.SOURCE_REFLOG, "tree": tree}
        self.assertTrue(metrics.write_cache(store, "1", found, ref))


class TestDoctor(DoctorCase):
    def test_a_clean_workflow_exits_0(self):
        out = self.doctor(0)
        self.assertIn("ok      home:", out)
        self.assertIn("ok      workflow %s: the records verify (task 1)" % self.workspace().workflow, out)
        self.assertTrue(out.rstrip().endswith("doctor: ok"))
        code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["problems"]), (True, 0))

    def test_a_broken_chain_exits_1(self):
        self.break_the_chain()
        out = self.doctor(1)
        self.assertIn("problem workflow %s: the chain is broken" % self.workspace().workflow, out)
        self.assertIn("doctor: 1 problem", out)

    def test_a_gate_with_no_approvals_line_exits_1(self):
        workspace = self.workspace()
        with journaled():
            state = workspace.read_state()
            state["design_approval"] = {"state": "approved"}
            workspace.write_state(state)
        out = self.doctor(1)
        self.assertIn("design_approval is recorded with no design_approve line in approvals.jsonl", out)

    def test_a_home_inside_the_workspace_exits_1(self):
        os.environ["DEV_ORCHESTRA_HOME"] = os.path.join(self.project, ".home")
        out = self.doctor(1)
        self.assertIn("problem home:", out)

    def test_a_cached_merge_main_no_longer_holds_exits_1(self):
        base = self.commit_on_main()
        gone = self.git("rev-parse", "HEAD").stdout.strip()
        tree = self.head_tree()
        self.accept(tree)
        self.cache(gone, tree, "main")
        self.git("reset", "-q", "--hard", base)
        out = self.doctor(1)
        self.assertIn("task 1 is cached as merged at %s, which is no longer on main" % gone[:7], out)

    def test_a_cache_found_on_another_ref_is_no_problem(self):
        base = self.commit_on_main()
        gone = self.git("rev-parse", "HEAD").stdout.strip()
        tree = self.head_tree()
        self.accept(tree)
        self.cache(gone, tree, "other")
        self.git("reset", "-q", "--hard", base)
        out = self.doctor(0)
        self.assertNotIn("no longer on", out)

    def test_a_cache_for_a_tree_no_workflow_accepted_is_no_problem(self):
        base = self.commit_on_main()
        gone = self.git("rev-parse", "HEAD").stdout.strip()
        self.cache(gone, self.head_tree(), "main")  # the workflow accepted nothing
        self.git("reset", "-q", "--hard", base)
        out = self.doctor(0)
        self.assertNotIn("no longer on", out)

    def test_a_merged_task_is_said_and_its_finding_cached(self):
        self.commit_on_main()
        self.accept(self.head_tree())
        out = self.doctor(0)
        self.assertIn("ok      merged: task 1: merged", out)
        cached = ws.read_json(home_state.open_store(self.project).task_path("1"), {})
        self.assertEqual(cached.get("merged_sha"), self.git("rev-parse", "HEAD").stdout.strip())
        self.assertEqual(cached.get("main"), "main")

    def test_a_finding_that_could_not_be_cached_is_a_note(self):
        self.commit_on_main()
        self.accept(self.head_tree())
        with mock.patch.object(metrics, "write_cache", return_value=False):
            out = self.doctor(0)
        self.assertIn("note    merged: task 1: the merged finding could not be cached", out)

    def test_an_edit_not_yet_recorded_is_a_problem(self):
        every = {self.workspace().workflow: {"unrecorded_edits": ["app.py"], "verified": True}}
        with mock.patch.object(metrics, "records_of", return_value=every):
            out = self.doctor(1)
        self.assertIn("edited by hand, not yet recorded: app.py", out)

    def test_no_workflow_is_a_note(self):
        with mock.patch.object(tasks_mod, "members", return_value=[]):
            out = self.doctor(0)
        self.assertIn("note    workflows: no 2.0 workflow here yet", out)

    def test_doctor_lists_setting_warnings(self):
        """The same lines as ``start``'s, each a note: the exit stays 0."""
        self.configure()
        self.write(".dev-orchestra.yaml", "version: 2\nreview:\n  max_findings: 1\ntests:\n  guard: false\n")
        out = self.doctor(0)
        for said in (
            "tests.guard: false is set in the project config",
            "review.max_findings: the project config (.dev-orchestra.yaml)",
        ):
            with self.subTest(said=said):
                self.assertIn("note    config: " + said, out)
        self.assertIn("ok      config: the configuration is valid", out)
        started = run_cli("start", "--request", self.request_file, "--workflow", "other")
        self.assertEqual(started[0], 0, started)
        for line in out.splitlines():
            if line.startswith("note    config: "):
                self.assertIn("warning: " + line.partition("config: ")[2], started[2])

    def test_a_configuration_that_does_not_load_exits_1(self):
        self.write(".dev-orchestra.yaml", "[1]\n")
        out = self.doctor(1)
        self.assertIn("problem config:", out)

    def test_a_configuration_that_does_not_load_says_so_in_json(self):
        self.write(".dev-orchestra.yaml", "[1]\n")
        code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["problems"] >= 1), (False, True))
        self.assertEqual({line["check"] for line in data["checks"]}, {"config"})
        self.assertEqual({line["level"] for line in data["checks"]}, {"problem"})

    def test_a_refused_workflow_id_is_reported_under_workflow_not_config(self):
        code, out, err = run_cli("doctor", "--workflow", "../x", "--json")
        self.assertEqual(code, 1, err)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["problems"]), (False, 1))
        shown = [(line["check"], line["level"]) for line in data["checks"]]
        self.assertEqual(shown, [("workflow", "problem")])
        code, out, err = run_cli("doctor", "--workflow", "../x")
        self.assertEqual(code, 1, err)
        self.assertIn("problem workflow:", out)
        self.assertIn("doctor: 1 problem", out)

    def test_stale_hooks_are_a_problem(self):
        reported = {"status": claude_hooks.STATUS_STALE}
        with mock.patch.object(claude_hooks, "status", return_value=reported):
            out = self.doctor(1)
        self.assertIn("problem hooks: the reply-language hooks are stale: run `hooks install`", out)

    def test_unreadable_claude_settings_are_a_problem_with_the_reason(self):
        reported = {"status": claude_hooks.STATUS_UNREADABLE, "error": "settings.json is not valid JSON"}
        with mock.patch.object(claude_hooks, "status", return_value=reported):
            out = self.doctor(1)
        self.assertIn("the reply-language hooks cannot be checked: settings.json is not valid JSON", out)
        self.assertNotIn("run `hooks install`", out)

    def test_a_configuration_file_that_is_not_utf_8_or_cannot_be_opened_is_named(self):
        path = self.write(".dev-orchestra.yaml", "")
        for encoding in ("utf-16", "cp932"):
            with open(path, "wb") as handle:
                handle.write("instructions:\n  architect: \u65e5\u672c\u8a9e\n".encode(encoding))
            with self.subTest(encoding=encoding):
                code, out, _err = run_cli("doctor")
                self.assertEqual(code, 1)
                self.assertIn("problem config: %s: cannot be read: it is not UTF-8" % path, out)
                code, _out, err = run_cli("config", "show")
                self.assertEqual(code, 2)
                self.assertIn(path, err)
        with (
            mock.patch("builtins.open", side_effect=PermissionError(13, "denied")),
            self.assertRaisesRegex(config_mod.ConfigError, "cannot be read: denied"),
        ):
            config_mod.read_config_file(path)

    def test_a_reanchored_chain_is_a_note(self):
        every = {self.workspace().workflow: {"reanchored": True, "verified": True}}
        with mock.patch.object(metrics, "records_of", return_value=every):
            out = self.doctor(0)
        self.assertIn("note    workflow %s: the chain was re-anchored" % self.workspace().workflow, out)

    def test_a_task_link_that_was_refused_is_a_problem(self):
        directory = self.workspace().dir
        link = ws.read_json(workflow_mod.task_path(directory), {})
        ws.write_json(workflow_mod.task_path(directory), dict(link, task="A"))
        out = self.doctor(1)
        self.assertIn("names an invalid task", out)

    def test_no_main_is_a_note(self):
        out = self.doctor(0)
        self.assertIn("note    merged: no main found", out)

    def test_control_characters_of_a_record_are_not_sent_to_the_terminal(self):
        every = {self.workspace().workflow: {"error": "bad \x1b[2J line\nforged"}}
        with mock.patch.object(metrics, "records_of", return_value=every):
            out = self.doctor(1)
        self.assertNotIn("\x1b", out)
        self.assertIn("bad \\x1b[2J line\\x0aforged", out)


class TestTheAdapters(DoctorCase):
    def test_one_that_was_not_loaded_is_named_with_its_reason(self):
        ran = os.path.join(self.tmp, "ran")
        source = "with open(%r, 'a') as handle:\n    handle.write('x')\n" % ran
        source += "raise RuntimeError('the\\x1b[31m reason')\n"
        path = self.write_user_provider("broken", source)
        self.load_user_providers()
        said = self.doctor(1)
        self.assertIn("problem adapters: %s was not loaded: RuntimeError: the" % path, said)
        self.assertNotIn("\x1b", said)
        self.assertNotIn("Traceback", said)
        with open(ran, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "x")  # doctor reads the report of the load, and loads nothing

    def test_one_that_loads_is_not_mentioned(self):
        self.write_user_provider("mycli")
        self.load_user_providers()
        self.assertNotIn("adapters", self.doctor(0))


#: The credential variables of the built-in CLIs: none is set unless a test sets it.
CREDENTIAL_ENV = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_HOME",
)

PRESENCE = "presence only, not checked with the CLI"
NOT_USED = "not used by the current configuration"
#: A fake Claude Code of a version, with its credential file.
CLAUDE_SIGNED_IN = (
    "Claude Code installed (%s, claude); credentials: present (CLI credential store found); " + PRESENCE
)
THIRD = fallback_tests.THIRD
#: The seats the reserve fixture moves off ``codex``: the design review's correctness seat, borrowed
#: from the code panel, and the review's correctness, callers and tests.
MOVED = 4
#: The reserve fixture's skips: the three ``codex`` seats of the code panel.
CODEX_SKIPS = [
    "code_reviewer (reviewers[%d]) skipped: codex is not installed: codex not found on PATH" % index
    for index in range(3)
]
#: The platform check as it is, for a test that runs it as on another platform.
REAL_PLATFORM_REFUSAL = provider_base.platform_refusal


def token(prefix: str, length: int, seed: int) -> str:
    """A credential-shaped value made at run time, so that none is written in the source.

    Seeded: the same value on every run, so that a failure can be repeated.
    """
    letters = string.ascii_letters + string.digits
    chooser = random.Random(seed)
    return prefix + "".join(chooser.choice(letters) for _ in range(length))


class TestTheClis(DoctorCase):
    """One line per CLI, and ``start``'s own seating (``cast.resolve``) for the exit code.

    No CLI is started: fake ones are found on PATH (``fake_clis``), each
    reports the version the stub gives, and the platform check passes, so
    the counts are the same on every platform.
    """

    def setUp(self) -> None:
        super().setUp()
        for key in CREDENTIAL_ENV:
            self.unset_env(key)
        os.makedirs(self.os_home)
        self.set_env("HOME", self.os_home)
        self.set_env("USERPROFILE", self.os_home)
        self.version = self.patch(
            provider_base.Provider, "version", autospec=True, return_value=("1.0.0", None)
        )
        self.patch(provider_base, "platform_refusal", return_value=None)

    # -- the harness -----------------------------------------------------------

    def patch(self, target: Any, name: str, **kwargs: Any) -> Any:
        patcher = mock.patch.object(target, name, **kwargs)
        found = patcher.start()
        self.addCleanup(patcher.stop)
        return found

    def unset_env(self, key: str) -> None:
        saved = os.environ.pop(key, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, key, saved)

    def claude_signed_in(self) -> None:
        """A Claude credential file in the test's home: ``present``."""
        ws.write_text(os.path.join(self.os_home, ".claude", ".credentials.json"), "{}\n")

    def claude_reads(self, status: str = "verified") -> None:
        """What ``claude --help`` would say of a read-only run, which a fake CLI cannot."""
        self.patch(ClaudeProvider, "read_only_enforcement", return_value={"status": status})

    def reserve(self, allow: List[str]) -> None:
        """The writing roles on ``othermock``; the code panel three ``codex`` seats, not installed, and a
        ``thirdmock`` one."""
        fallback_tests.install_thirdmock(self)
        self.configure(
            roles=fallback_tests.PreflightSequences.ON_OTHER,
            drop=("code_reviewer",),
            reviewers=[
                {"id": "c1", "provider": "codex"},
                {"id": "c2", "provider": "codex"},
                {"id": "c3", "provider": "codex"},
                {"id": "c4", "provider": THIRD},
            ],
            providers={"fallback_allow": allow},
        )

    def mycli(self, attributes: str = "") -> None:
        """The user adapter ``mycli``, holding reading, with ``attributes`` added to its class."""
        self.write_user_provider("mycli", user_adapter_source("mycli", attributes, enforcement="verified"))
        self.load_user_providers()
        provider_base.clear_discovery_cache()

    def run_doctor(self, expected: int) -> Tuple[List[Dict[str, str]], str]:
        """``doctor --json``'s lines and ``doctor``'s text, each asserted to exit ``expected``."""
        code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, expected, out + err)
        data = json.loads(out)
        self.assertEqual(data["ok"], expected == 0)
        return data["checks"], self.doctor(expected)

    def of(self, lines: List[Dict[str, str]], check: str) -> List[Tuple[str, str]]:
        """``(level, text)`` of each line of ``check``."""
        return [(line["level"], line["text"]) for line in lines if line["check"] == check]

    def problems(self, lines: List[Dict[str, str]]) -> List[Tuple[str, str]]:
        """``(check, text)`` of each problem."""
        return [(line["check"], line["text"]) for line in lines if line["level"] == "problem"]

    def last(self, text: str) -> str:
        return text.rstrip().splitlines()[-1]

    def real_blockers(self) -> List[str]:
        """What ``start`` would refuse a task for here, its skip lines left out."""
        loaded = config_mod.load(self.project, validate_result=False)
        real = cast.resolve(loaded, "", cast.Probe())
        return [line for line in dict.fromkeys(real.problems) if line not in set(real.skipped)]

    # -- the lines ---------------------------------------------------------------

    def test_nothing_used_and_nothing_installed_is_ok(self):
        lines, text = self.run_doctor(0)
        self.assertEqual(self.last(text), "doctor: ok")
        for name, display in (("claude", "Claude Code"), ("codex", "Codex CLI"), ("agy", "Antigravity CLI")):
            with self.subTest(name=name):
                said = "%s not installed (%s not found on PATH); %s" % (display, name, NOT_USED)
                self.assertEqual(self.of(lines, "cli %s" % name), [("ok", said)])
        self.assertEqual(self.of(lines, "cli mock"), [])
        self.assertEqual(self.of(lines, "seats"), [])
        self.assertIn("ok      cli claude: Claude Code not installed", text)

    def test_an_installed_cli_says_its_version_and_credential(self):
        self.fake_clis(claude=True)
        self.version.return_value = ("2.1.0", None)
        self.claude_signed_in()
        lines, _ = self.run_doctor(0)
        said = CLAUDE_SIGNED_IN % "2.1.0"
        self.assertEqual(self.of(lines, "cli claude"), [("ok", said)])

    # -- start's seating ---------------------------------------------------------

    def test_a_used_cli_missing_with_nothing_to_move_to_is_a_problem(self):
        self.configure(roles={"implementer": {"provider": "codex"}})
        lines, text = self.run_doctor(1)
        self.assertEqual(self.last(text), "doctor: 1 problem")
        skip = "implementer (roles.implementer) skipped: codex is not installed: codex not found on PATH"
        self.assertEqual(
            self.of(lines, "seats"), [("problem", "implement: no available implementer seat"), ("note", skip)]
        )
        said = "Codex CLI not installed (codex not found on PATH)"
        self.assertEqual(self.of(lines, "cli codex"), [("note", said)])
        self.assertEqual(self.real_blockers(), ["implement: no available implementer seat"])

    def test_a_move_the_allowlist_allows_is_a_note(self):
        self.reserve([THIRD])
        lines, text = self.run_doctor(0)
        self.assertEqual(self.last(text), "doctor: ok")
        seats = self.of(lines, "seats")
        self.assertEqual({level for level, _ in seats}, {"note"})
        moves = [said for _, said in seats if "; start seats it on " in said]
        self.assertEqual(len(moves), MOVED, seats)
        for said in moves:
            self.assertRegex(
                said,
                r"^(design_review|review) \w+: codex is unavailable \(codex is not installed: .*\); "
                r"start seats it on thirdmock$",
            )
        self.assertEqual([said for _, said in seats if " skipped: " in said], CODEX_SKIPS)
        self.assertEqual(self.real_blockers(), [])

    def test_a_move_the_allowlist_denies_is_a_problem_per_seat(self):
        self.reserve([])
        lines, text = self.run_doctor(1)
        blockers = self.real_blockers()
        self.assertEqual(len(blockers), MOVED, blockers)
        self.assertEqual(self.last(text), "doctor: %d problems" % MOVED)
        self.assertEqual(
            self.of(lines, "seats"),
            [("problem", line) for line in blockers] + [("note", line) for line in CODEX_SKIPS],
        )
        for line in blockers:
            self.assertTrue(line.endswith("which providers.fallback_allow does not allow"), line)
        self.assertNotIn("start seats it on", text)

    def test_a_move_to_a_configured_vendor_passes_an_empty_allowlist(self):
        fallback_tests.install_thirdmock(self)
        self.configure(
            roles=dict(fallback_tests.PreflightSequences.ON_OTHER, fixer={"provider": THIRD}),
            drop=("code_reviewer",),
            reviewers=[{"id": "c1", "provider": "codex"}, {"id": "c2", "provider": THIRD}],
            providers={"fallback_allow": []},
        )
        lines, text = self.run_doctor(0)
        self.assertEqual(self.last(text), "doctor: ok")
        moves = [(level, said) for level, said in self.of(lines, "seats") if "start seats it on" in said]
        self.assertTrue(moves)
        self.assertEqual({level for level, _ in moves}, {"note"})
        for _, said in moves:
            self.assertTrue(said.endswith("start seats it on %s" % THIRD), said)

    # -- credentials -------------------------------------------------------------

    def test_a_credential_not_found_is_a_note(self):
        self.fake_clis(codex=True)
        self.configure(roles={"implementer": {"provider": "codex"}})
        lines, text = self.run_doctor(0)
        self.assertEqual(self.last(text), "doctor: ok")
        said = (
            "Codex CLI installed (1.0.0, codex); credentials: unknown (no credential file found; "
            "run `codex login` if runs fail); " + PRESENCE
        )
        self.assertEqual(self.of(lines, "cli codex"), [("ok", said)])
        self.assertEqual(
            self.of(lines, "credentials"),
            [("note", "codex has no credential doctor can see; sign in once by running `codex login`")],
        )

    def test_a_credential_reported_missing_is_a_note(self):
        """``missing`` (the built-in adapters say ``unknown``; an adapter may say ``missing``): exit 0,
        ``not found`` in the cli line, one sign-in note, and ``start``'s own warning once under seats."""
        self.fake_clis(claude=True)
        self.patch(ClaudeProvider, "auth_status", return_value=("missing", "no credential file"))
        provider_base.clear_discovery_cache()
        self.configure(roles={"implementer": {"provider": "claude"}})
        lines, text = self.run_doctor(0)
        self.assertEqual(self.last(text), "doctor: ok")
        said = (
            "Claude Code installed (1.0.0, claude); credentials: not found (no credential file); " + PRESENCE
        )
        self.assertEqual(self.of(lines, "cli claude"), [("ok", said)])
        self.assertEqual(
            self.of(lines, "credentials"),
            [("note", "claude has no credential doctor can see; sign in once by running `claude`")],
        )
        warned = [
            (level, line) for level, line in self.of(lines, "seats") if "reports no credentials" in line
        ]
        self.assertEqual(
            warned,
            [
                (
                    "note",
                    "implement: claude reports no credentials (no credential file); "
                    "a run may fail to authenticate",
                )
            ],
        )
        self.assertEqual(self.problems(lines), [])

    def test_a_credential_state_that_is_not_a_state_is_unknown(self):
        """A user adapter's ``Detection`` with ``authenticated=[]``: unknown, in the line and the note."""
        self.mycli(
            "def detect(self):\n"
            "    from orchestra.providers.base import Detection\n"
            "    return Detection(True, path='mycli', version='1.2.0', authenticated=[], auth_detail='odd')\n"
        )
        self.configure(
            drop=("code_reviewer",),
            reviewers=[{"id": "m", "provider": "mycli"}, {"id": "k", "provider": "mock"}],
        )
        lines, text = self.run_doctor(0)
        said = "My CLI installed (1.2.0, mycli); credentials: unknown (odd); " + PRESENCE
        self.assertEqual(self.of(lines, "cli mycli"), [("ok", said)])
        self.assertEqual(
            self.of(lines, "credentials"),
            [("note", "mycli has no credential doctor can see; sign in with its own CLI (odd)")],
        )
        self.assertEqual(self.last(text), "doctor: ok")

    def test_agy_is_unknown_and_noted_only_when_used(self):
        self.fake_clis(agy=True)
        self.patch(AgyProvider, "read_only_enforcement", return_value={"status": "verified"})
        lines, _ = self.run_doctor(0)
        [(level, said)] = self.of(lines, "cli agy")
        self.assertEqual(level, "ok")
        self.assertIn("; credentials: unknown (", said)
        self.assertEqual(self.of(lines, "credentials"), [], "agy is not used")
        self.configure(drop=("code_reviewer",), reviewers=[{"id": "a", "provider": "agy"}])
        lines, text = self.run_doctor(0)
        self.assertEqual(
            self.of(lines, "credentials"),
            [("note", "agy has no credential doctor can see; sign in once by running `agy`")],
        )
        self.assertEqual(self.last(text), "doctor: ok")

    def test_a_credential_in_the_environment_is_no_note(self):
        self.fake_clis(codex=True)
        self.set_env("OPENAI_API_KEY", "set")
        self.configure(roles={"implementer": {"provider": "codex"}})
        lines, _ = self.run_doctor(0)
        self.assertEqual(self.of(lines, "credentials"), [])
        [(_, said)] = self.of(lines, "cli codex")
        self.assertIn("credentials: present (OPENAI_API_KEY is set in the environment)", said)

    def test_a_cli_used_only_where_start_moves_a_seat_is_noted(self):
        self.reserve([THIRD])
        third = type(providers.get_provider(THIRD))
        self.patch(third, "auth_status", return_value=("unknown", "no store"))
        provider_base.clear_discovery_cache()
        lines, _ = self.run_doctor(0)
        self.assertEqual(
            self.of(lines, "credentials"),
            [("note", "thirdmock has no credential doctor can see; sign in with its own CLI (no store)")],
        )

    def test_a_cli_used_but_not_installed_has_no_credential_note(self):
        self.configure(roles={"implementer": {"provider": "codex"}})
        lines, _ = self.run_doctor(1)
        self.assertEqual(self.of(lines, "credentials"), [])

    # -- user adapters -----------------------------------------------------------

    def test_a_user_adapter_in_use_gets_a_line(self):
        self.mycli()
        self.configure(drop=("code_reviewer",), reviewers=[{"id": "m", "provider": "mycli"}])
        blockers = self.real_blockers()
        lines, _text = self.run_doctor(1 if blockers else 0)
        said = "My CLI not installed (mycli not found on PATH)"
        self.assertEqual(self.of(lines, "cli mycli"), [("note", said)])
        self.assertEqual(self.problems(lines), [("seats", line) for line in blockers])
        self.assertIn("review: no available code_reviewer seat", blockers)

    def test_a_user_adapter_not_in_use_gets_none(self):
        self.mycli()
        lines, _ = self.run_doctor(0)
        self.assertEqual(self.of(lines, "cli mycli"), [])

    def test_a_user_adapter_whose_detect_raises_is_not_installed(self):
        self.mycli("def detect(self):\n    raise RuntimeError('boom')\n")
        self.configure(
            drop=("code_reviewer",),
            reviewers=[{"id": "m", "provider": "mycli"}, {"id": "k", "provider": "mock"}],
        )
        lines, _ = self.run_doctor(0)
        self.assertEqual(self.of(lines, "cli mycli"), [("note", "My CLI not installed (boom)")])

    def test_no_detection_in_a_required_seat_moves_it(self):
        self.mycli("def detect(self):\n    return None\n")
        fallback_tests.install_thirdmock(self)
        self.configure(
            roles=fallback_tests.PreflightSequences.ON_OTHER,
            drop=("code_reviewer",),
            reviewers=[{"id": "c1", "provider": "mycli"}, {"id": "c2", "provider": THIRD}],
            providers={"fallback_allow": [THIRD]},
        )
        lines, text = self.run_doctor(0)
        reason = "mycli is not installed: its adapter returned no detection (NoneType)"
        self.assertEqual(
            self.of(lines, "cli mycli"),
            [("note", "My CLI not installed (its adapter returned no detection (NoneType))")],
        )
        seats = self.of(lines, "seats")
        self.assertIn(("note", "code_reviewer (reviewers[0]) skipped: %s" % reason), seats)
        moved = "review correctness: mycli is unavailable (%s); start seats it on %s" % (reason, THIRD)
        self.assertIn(("note", moved), seats)
        self.assertEqual(self.problems(lines), [])
        self.assertTrue(self.of(lines, "home") and self.of(lines, "hooks"))
        self.assertEqual(self.last(text), "doctor: ok")

    def test_no_detection_in_a_judge_seat_is_no_problem(self):
        self.mycli("def detect(self):\n    return None\n")
        self.configure(roles={"judge_cast": {"provider": "mycli"}})
        lines, text = self.run_doctor(0)
        self.assertEqual(self.last(text), "doctor: ok")
        self.assertEqual(self.problems(lines), [])
        self.assertEqual(self.of(lines, "cli mycli"), [])

    # -- what start decides ------------------------------------------------------

    def test_an_installed_cli_with_a_detection_error(self):
        self.fake_clis(claude=True)
        self.claude_signed_in()
        self.version.return_value = (None, "exit 3")
        self.configure(roles={"implementer": {"provider": "claude"}})
        lines, text = self.run_doctor(1)
        said = (
            "Claude Code installed at claude, version unavailable (exit 3); "
            "credentials: present (CLI credential store found); " + PRESENCE
        )
        self.assertEqual(self.of(lines, "cli claude"), [("note", said)])
        self.assertEqual(self.problems(lines), [("seats", "implement: no available implementer seat")])
        self.assertEqual(self.last(text), "doctor: 1 problem")

    def test_a_configuration_error_is_not_said_again_under_seats(self):
        self.configure(roles={"architect": {"provider": "nosuch"}, "implementer": {"provider": "codex"}})
        loaded = config_mod.load(self.project, validate_result=False)
        errors = config_mod.validate_loaded(loaded)
        lines, text = self.run_doctor(1)
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(errors[0].startswith("roles.architect"), errors)
        self.assertIn("unknown provider", errors[0])
        self.assertEqual(
            self.problems(lines),
            [("config", errors[0]), ("seats", "implement: no available implementer seat")],
        )
        self.assertNotIn("design: no available architect seat", text)
        self.assertEqual(self.last(text), "doctor: 2 problems")
        wanted = cast.resolve(loaded, "", health._Present())
        real = cast.resolve(loaded, "", cast.Probe())
        self.assertIn("design: no available architect seat", wanted.problems)
        self.assertIn("design: no available architect seat", real.problems)

    def test_a_blocker_of_the_configuration_itself_is_said_under_seats(self):
        """An empty code panel: the configuration validates, and ``start`` refuses it with every CLI
        present. Only the seat check says so, once."""
        self.configure(drop=("code_reviewer",), reviewers=[])
        loaded = config_mod.load(self.project, validate_result=False)
        self.assertEqual(config_mod.validate_loaded(loaded), [])
        blocker = "review: no available code_reviewer seat"
        self.assertEqual(cast.resolve(loaded, "", health._Present()).problems, [blocker])
        lines, text = self.run_doctor(1)
        self.assertEqual(self.problems(lines), [("seats", blocker)])
        self.assertEqual(self.last(text), "doctor: 1 problem")

    def test_reviewers_that_are_not_a_list_are_a_config_problem_and_the_checks_go_on(self):
        self.configure(reviewers=1)
        said = "reviewers: must be a list (use [] for none)"
        code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, 1, out + err)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        checks = data["checks"]
        self.assertIn(("problem", said), self.of(checks, "config"))
        for check in ("cli claude", "cli codex", "cli agy", "home", "hooks"):
            with self.subTest(check=check):
                self.assertTrue(self.of(checks, check), checks)
        text = self.doctor(1)
        self.assertIn("problem config: %s" % said, text)
        for check in ("cli claude", "cli codex", "cli agy", "home", "hooks"):
            with self.subTest(check=check, form="text"):
                self.assertRegex(text, r"(?m)^\w+ +%s: " % check)

    def test_diversity_lost_for_want_of_a_cli_is_a_note(self):
        self.fake_clis(claude=True)
        self.claude_reads()
        self.configure(
            roles={"implementer": {"provider": "claude"}},
            drop=("code_reviewer",),
            reviewers=[{"id": "x", "provider": "codex"}, {"id": "c", "provider": "claude"}],
        )
        lines, text = self.run_doctor(0)
        lost = [(level, said) for level, said in self.of(lines, "seats") if "review diversity lost" in said]
        self.assertEqual(len(lost), 1, lost)
        self.assertEqual(lost[0][0], "note")
        said = "review: review diversity lost -- only claude is available"
        self.assertTrue(lost[0][1].startswith(said), lost)
        self.assertEqual(self.last(text), "doctor: ok")
        self.fake_clis(claude=True, codex=True)
        lines, _ = self.run_doctor(0)
        self.assertEqual([said for _, said in self.of(lines, "seats") if "diversity lost" in said], [])

    def test_a_reviewer_cli_that_does_not_hold_reading_is_skipped(self):
        self.fake_clis(claude=True)
        self.claude_signed_in()
        self.claude_reads("unsupported")
        self.configure(drop=("code_reviewer",), reviewers=[{"id": "c", "provider": "claude"}])
        lines, text = self.run_doctor(1)
        said = CLAUDE_SIGNED_IN % "1.0.0"
        self.assertEqual(self.of(lines, "cli claude"), [("ok", said)])
        self.assertEqual(self.problems(lines), [("seats", "review: no available code_reviewer seat")])
        skip = (
            "code_reviewer (reviewers[0]) skipped: claude does not hold a reading run read-only "
            "(enforcement: unsupported)"
        )
        self.assertIn(("note", skip), self.of(lines, "seats"))
        self.assertEqual(self.last(text), "doctor: 1 problem")

    def test_the_bench_is_not_read(self):
        self.configure(roles={"judge_cast": {"provider": "codex"}})
        lines, text = self.run_doctor(0)
        self.assertEqual(self.problems(lines), [])
        self.assertEqual(self.last(text), "doctor: ok")

    # -- the output, and what is run ---------------------------------------------

    def test_json(self):
        self.reserve([])
        code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, 1, out + err)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["problems"]), (False, MOVED))
        shown = [(line["check"], line["level"]) for line in data["checks"]]
        self.assertEqual(
            [pair for pair in shown if pair[0].startswith("cli ") or pair[0] == "seats"],
            [("cli claude", "ok"), ("cli codex", "note"), ("cli agy", "ok")]
            + [("cli othermock", "ok"), ("cli %s" % THIRD, "ok")]
            + [("seats", "problem")] * MOVED
            + [("seats", "note")] * len(CODEX_SKIPS),
        )
        self.configure()
        code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, 0, out + err)
        data = json.loads(out)
        self.assertEqual((data["ok"], data["problems"]), (True, 0))

    def test_what_looks_like_a_secret_is_redacted(self):
        first, second = token("ghp_", 36, seed=1), token("bearer ", 24, seed=2)
        attributes = (
            "def which(self):\n    return 'mycli'\n\n"
            "def version(self):\n    return None, %r\n\n"
            "def auth_status(self):\n    return 'unknown', %r\n" % (second, first)
        )
        self.mycli(attributes)
        self.configure(drop=("code_reviewer",), reviewers=[{"id": "m", "provider": "mycli"}])
        lines, text = self.run_doctor(1)
        raw = (first, second.split()[1])
        carried = {
            "cli mycli": self.of(lines, "cli mycli"),
            "credentials": self.of(lines, "credentials"),
            "seats": [(level, said) for level, said in self.of(lines, "seats") if " skipped: " in said],
        }
        for check, found in carried.items():
            with self.subTest(check=check):
                self.assertEqual(len(found), 1, found)
                level, said = found[0]
                self.assertIn("[redacted]", said)
                for value in raw:
                    self.assertNotIn(value, said)
                self.assertIn("%-7s %s: %s" % (level, check, said), text)
        for value in raw:
            self.assertNotIn(value, text)

    def test_a_platform_refusal_does_not_skew_the_count(self):
        """``doctor`` counts what ``resolve`` refuses, whatever the platform check says."""
        self.fake_clis(codex=True)
        self.configure(roles={"implementer": {"provider": "codex"}})
        with mock.patch.object(
            provider_base,
            "platform_refusal",
            side_effect=lambda provider, role, platform=None: REAL_PLATFORM_REFUSAL(provider, role, "win32"),
        ):
            blockers = self.real_blockers()
            code, out, err = run_cli("doctor", "--json")
        self.assertEqual(code, 1 if blockers else 0, out + err)
        self.assertEqual(json.loads(out)["problems"], len(blockers))
        self.assertEqual(blockers, [])

    def test_no_model_is_called(self):
        self.fake_clis(claude=True, codex=True)
        self.configure(
            roles={"implementer": {"provider": "claude"}},
            drop=("code_reviewer",),
            reviewers=[{"id": "x", "provider": "codex"}],
        )
        auth_probe = self.patch(provider_base.Provider, "auth_probe")
        ran = self.patch(provider_base.Provider, "run")
        self.run_doctor(0)
        asked = {call.args[0].name for call in self.version.call_args_list}
        self.assertTrue({"claude", "codex"} <= asked, asked)
        self.assertEqual((auth_probe.call_count, ran.call_count), (0, 0))


class TestTheHome(DoctorCase):
    """``health._home_problem``, which ``open_store`` does not do: can the home be made and written."""

    def found_for(self, home: str) -> health.Findings:
        """What the home check says of a store whose home is ``home``."""
        found = health.Findings()
        ctx = types.SimpleNamespace(store=home_state.Store(home, "0" * 16), root=self.project)
        health._home(ctx, found)
        return found

    def test_a_home_under_a_regular_file_is_a_problem(self):
        blocker = os.path.join(self.tmp, "blocker")
        ws.write_text(blocker, "a file\n")
        found = self.found_for(os.path.join(blocker, "home"))
        self.assertEqual(found.problems, 1)
        self.assertEqual(found.lines[0]["check"], "home")
        self.assertIn("is not a directory", found.lines[0]["text"])

    def test_a_home_not_made_yet_under_a_writable_directory_is_usable(self):
        later = os.path.join(self.tmp, "later", "home")
        found = self.found_for(later)
        self.assertEqual((found.problems, found.lines[0]["level"]), (0, "ok"))
        self.assertIn("best effort on Windows", found.lines[0]["text"])
        self.assertEqual(health._home_problem(later), "")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "later")), "the check made the home")

    def test_the_usable_home_is_said_by_the_command(self):
        self.assertIn("ok      home:", self.doctor(0))

    @unittest.skipIf(sys.platform == "win32", "os.access does not read ACLs on Windows")
    def test_a_home_under_a_directory_that_cannot_be_written_is_a_problem(self):
        locked = os.path.join(self.tmp, "locked")
        os.makedirs(locked)
        os.chmod(locked, 0o500)
        try:  # restored here: tearDown removes the temporary directory before any cleanup runs
            if os.access(locked, os.W_OK):
                self.skipTest("this user can write anywhere (root)")
            self.assertIn("is not writable", health._home_problem(os.path.join(locked, "home")))
        finally:
            os.chmod(locked, 0o700)


class TestWhenNoContextOpens(DoctorCase):
    """The check ``doctor`` names, from ``ContextError.check``, whichever raise site it came from."""

    def said(self, check: str, message: str = "the message") -> Dict[str, Any]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(health.doctor_without_context(message, True, check), 1)
        data = json.loads(out.getvalue())
        self.assertEqual((data["ok"], data["problems"]), (False, 1))
        return data

    def test_the_check_is_the_one_given(self):
        for check in ("config", "workflow", "home", "repository"):
            with self.subTest(check=check):
                line = self.said(check)["checks"][0]
                shown = (line["check"], line["level"], line["text"])
                self.assertEqual(shown, (check, "problem", "the message"))

    def test_the_text_form_names_the_check(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            health.doctor_without_context("no \x1b[2J home", False, "home")
        self.assertIn("problem home: no \\x1b[2J home", out.getvalue())
        self.assertNotIn("\x1b", out.getvalue())

    def test_no_repository_names_the_repository_on_the_stopped_path(self):
        bare = tempfile.mkdtemp(prefix="devorchestra-bare-")
        self.addCleanup(os.rmdir, bare)
        with self.assertRaises(stage_context.ContextError) as caught:
            stage_context.open_context_without_git(bare)
        self.assertEqual(caught.exception.check, "repository")

    def test_a_home_that_cannot_be_opened_names_the_home_on_both_paths(self):
        os.environ["DEV_ORCHESTRA_HOME"] = os.path.join(self.project, ".home")
        for name, opener in (
            ("open_context", stage_context.open_context),
            ("open_context_without_git", stage_context.open_context_without_git),
        ):
            with self.subTest(opener=name), self.assertRaises(stage_context.ContextError) as caught:
                opener(self.project)
            self.assertEqual(caught.exception.check, "home")


class TestDoctorUnderAStop(DoctorCase):
    def stop(self) -> None:
        store = home_state.open_store(self.project)
        with journaled():
            stage_runner.record_scope_stop(self.workspace(), store, "ref", ["x"])

    def test_doctor_runs_with_no_git_call(self):
        self.stop()
        with git_shim(self) as log:
            clean = run_cli("doctor")
            self.break_the_chain()
            broken = run_cli("doctor")
            calls = log.calls()
        self.assertEqual(clean[0], 0, clean)
        self.assertIn(health.MERGED_SKIPPED, clean[1])
        for name in health.BUILT_IN_CLIS:
            self.assertIn(" cli %s: " % name, clean[1])
        self.assertEqual(broken[0], 1, broken)
        self.assertIn(health.MERGED_SKIPPED, broken[1])
        self.assertEqual(calls, [], "git ran under the stop")

    def test_report_metrics_exits_10_and_intervene_records(self):
        self.stop()
        with git_shim(self) as log:
            self.assertEqual(run_cli("report", "metrics")[0], 10)
            said = run_cli("intervene", "--kind", "hand-git", "--reason", "Reset the branch by hand.")
            calls = log.calls()
        self.assertEqual(said[0], 0, said)
        self.assertEqual(calls, [], "git ran under the stop")
