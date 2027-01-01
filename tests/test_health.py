"""``doctor`` (``health``): the configuration, the home, the hooks and the records.

Exit 0 on a clean workflow, exit 1 on a broken chain, a gate with no
``approvals.jsonl`` line, or a home inside the workspace; a cached merge that
main no longer holds. Under a scope stop ``doctor`` still runs, skips
the merged check and makes no git call (the git shim counts them), while
``report metrics`` exits 10 and ``intervene`` records.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from typing import Any, Dict, Iterator
from unittest import mock

from helpers import CliCase, git_shim, run_cli

from orchestra import acceptance as acceptance_mod
from orchestra import claude_hooks, health, home_state, metrics, records, stage_context, stage_runner
from orchestra import config as config_mod
from orchestra import tasks as tasks_mod
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws


@contextlib.contextmanager
def journaled() -> Iterator[None]:
    """The writes of a fixture that stands for a CLI command, journaled as the CLI's are."""
    previous = ws.write_hook()
    records.install()
    try:
        yield
    finally:
        ws.set_write_hook(previous)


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
        os.environ["DEV_ORCHESTRA2_HOME"] = os.path.join(self.project, ".home")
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
        os.environ["DEV_ORCHESTRA2_HOME"] = os.path.join(self.project, ".home")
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
