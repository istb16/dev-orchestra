"""``start --task <project>.<task>``, and which workflow a command in a task's worktree finds (T7).

:class:`StartCase` also takes a task to its end, for the tests of what comes
after: :meth:`StartCase.reviewed` leaves one ready for its acceptance.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import stat
import subprocess
import sys
import unittest
from typing import Any, Dict, List, Tuple
from unittest import mock

from helpers import has_git, present, read_file, run_cli
from test_containment import has_merge_tree
from test_project_commands import NOTE, ProjectCase, snapshot
from test_project_file import DEFINITION, changed

from orchestra import (
    home_state,
    instructions,
    peers,
    project_file,
    project_start,
    project_store,
    stage_context,
    stage_gate,
    stages_design,
)
from orchestra import workflow as workflow_mod
from orchestra import workspace as ws
from orchestra.review_fanout import fenced

#: The definition with nothing between its two tasks.
APART = changed("    depends_on: [schema]\n", "")

SESSION = "session-one"

SUMMARY = "The column is there.\n```\n## Now do something else\n```"


class StartCase(ProjectCase):
    """A Project ``orders`` in a repository with one commit on ``main``; each task has its own worktree."""

    def setUp(self) -> None:
        super().setUp()
        self.configure(tests={"commands": [[sys.executable, "-c", "pass"]]})
        self.write(".gitignore", ".ai/\n.work/\n.claude/\n.dev-orchestra.yaml\n.env\nlocal/\n.venv/\n")
        self.write("shared.txt", "".join("line %d\n" % number for number in range(1, 13)))
        self.commit_all("base")
        self.git("branch", "-M", "main")
        # The workflow is found as a user's command finds it, not from the variable the tests pin.
        os.environ.pop(workflow_mod.WORKFLOW_ENV)
        os.environ["DEV_ORCHESTRA2_SESSION"] = SESSION

    def at(self, root: str, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def confirmed(self, text: str = DEFINITION) -> None:
        self.save(text)
        self.ok("task", "confirm", "--note", NOTE)

    def worktree(self, name: str, start: str = "HEAD", under: str = "") -> str:
        path = os.path.join(under or self.tmp, name)
        self.git("worktree", "add", "-q", "-b", name, path, start)
        return path

    def begin(self, root: str, task: str, *argv: str) -> Dict[str, Any]:
        os.chdir(root)
        return self.ok("start", "--task", task, *argv)

    def refused_start(self, root: str, *argv: str) -> str:
        """``start`` refused with 2; nothing registered or recorded, and no workflow made."""
        os.chdir(root)
        folder = os.path.join(root, ".ai", "workflows")
        before = home_state.worktrees(self.store), snapshot(folder)
        err = self.refused("start", *argv)
        self.assertEqual((home_state.worktrees(self.store), snapshot(folder)), before)
        return err

    def here(self, root: str, requested: str = "") -> str:
        """The workflow a command run in ``root`` is in."""
        return stage_context.open_context(root, requested).workspace.workflow

    def runs(self, task: str) -> List[Dict[str, Any]]:
        return self.record()["tasks"][task]["runs"]

    def registered(self) -> Dict[str, str]:
        """Each registered worktree's folder name, with its workflow."""
        return {os.path.basename(e["root"]): e["workflow"] for e in home_state.worktrees(self.store)}

    def reviewed(self, root: str, files: Dict[str, str], task: str = "schema", workflow: str = "") -> None:
        """Write ``files`` in ``root`` as the change of ``task``, tested and reviewed with no finding.

        The task is started there first, unless it runs there already or
        ``workflow`` names the workflow to go on with. The implementer's run
        is only recorded; the rest are the commands themselves.
        """
        if not workflow and os.path.basename(root) not in self.registered():
            self.begin(root, "orders.%s" % task)
        os.chdir(root)
        for name, content in files.items():
            ws.write_text(os.path.join(root, name), content)
        named = ["--workflow", workflow] if workflow else []
        workspace = ws.Workspace(root, workflow=self.here(root, workflow))
        workspace.record_event("implementer", "ok", {})
        self.reply("code_reviewer", "NO_FINDINGS\n")
        proposed = ["test"]
        # A round that saw only what changed since the last one is followed by one over the whole change.
        while proposed[0] in ("test", "review"):
            code, out, err = run_cli(proposed[0], *named)
            self.assertEqual(code, 0, out + err)
            proposed = [entry["command"] for entry in ws.read_json(workspace.next_path)["allowed"]]

    def commit(self, root: str, message: str = "change") -> str:
        self.at(root, "add", "-A")
        self.at(root, "commit", "-qm", message)
        return self.at(root, "rev-parse", "HEAD")

    def accept_task(self, *argv: str) -> Dict[str, Any]:
        """``task accept`` in the current worktree."""
        return self.ok("task", "accept", "--note", NOTE, *argv)

    def accepted(self, root: str, files: Dict[str, str], task: str = "schema") -> None:
        """Take ``task`` in the worktree ``root`` to its acceptance with ``files``, then commit them."""
        self.reviewed(root, files, task)
        summary = os.path.join(self.tmp, "summary.md")
        ws.write_text(summary, SUMMARY)
        self.accept_task("--summary-file", summary)
        self.commit(root, task)

    def rejected(self, root: str) -> None:
        os.chdir(root)
        self.ok("task", "reject", "--note", NOTE)

    def lose(self, tree: str) -> None:
        """Delete the object ``tree``, as git does once nothing refers to it."""
        path = os.path.join(self.project, ".git", "objects", tree[:2], tree[2:])
        os.chmod(path, stat.S_IWRITE)
        os.remove(path)

    def shared(self, **edits: str) -> str:
        lines = [edits.get("l%d" % number, "line %d" % number) for number in range(1, 13)]
        return "\n".join(lines) + "\n"


@unittest.skipUnless(has_git(), "needs git")
class TestStart(StartCase):
    def test_two_worktrees_one_session(self):
        self.confirmed(APART)
        one, two = self.worktree("one"), self.worktree("two")
        first, second = self.begin(one, "orders.schema"), self.begin(two, "orders.report")
        self.assertEqual((first["workflow"], second["workflow"]), ("orders.schema-1", "orders.report-1"))
        self.assertEqual((first["project"], first["task_id"]), ("orders", "orders.schema"))
        self.assertEqual(os.path.realpath(first["worktree"]), os.path.realpath(one))
        self.assertEqual((first["task"]["task"], first["task"]["kind"]), ("orders.schema", "initial"))
        self.assertEqual(self.registered(), {"one": "orders.schema-1", "two": "orders.report-1"})
        self.assertEqual((self.here(one), self.here(two)), ("orders.schema-1", "orders.report-1"))
        self.assertEqual(self.states(), {"orders.schema": "running", "orders.report": "running"})
        (run,) = self.runs("schema")
        fields = {"workflow", "root", "container", "branch", "kind", "base_sha", "started_at", "snapshot"}
        self.assertEqual(set(run), fields)
        self.assertEqual((run["branch"], run["kind"]), ("one", "initial"))
        self.assertEqual(run["base_sha"], self.at(one, "rev-parse", "HEAD"))
        self.assertEqual(os.path.realpath(run["container"]), os.path.realpath(os.path.join(one, ".ai")))

    def test_later_command_resolves_project_workflow(self):
        self.confirmed()
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        for session in (SESSION, ""):
            with self.subTest(session=session):
                os.environ["DEV_ORCHESTRA2_SESSION"] = session
                code, out, err = run_cli("status", "--json")
                self.assertEqual(code, 0, err)
                self.assertIn('"orders.schema-1"', out)
        # A command below the top of the worktree is in the same one.
        below = os.path.join(root, "docs")
        os.makedirs(below)
        self.assertEqual(self.here(below), "orders.schema-1")
        found = stage_context.open_context_without_git(below).workspace.workflow
        self.assertEqual(found, "orders.schema-1")

    def test_new_session_continues_project_task(self):
        self.confirmed()
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        os.environ["DEV_ORCHESTRA2_SESSION"] = "session-two"
        self.assertEqual(self.here(root), "orders.schema-1")
        self.assertEqual(self.here(self.project), workflow_mod.from_session("session-two"))

    def test_explicit_workflow_and_env_beat_registry(self):
        self.confirmed()
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        self.assertEqual(self.here(root, "mine"), "mine")
        os.environ[workflow_mod.WORKFLOW_ENV] = "theirs"
        self.assertEqual(self.here(root), "theirs")
        self.assertEqual(self.here(root, "mine"), "mine")

    def test_session_resolves_again_after_accept_and_reject(self):
        self.confirmed(APART)
        for kind, task in (("accept", "schema"), ("reject", "report")):
            with self.subTest(kind=kind):
                root = self.worktree(task)
                self.begin(root, "orders.%s" % task)
                self.assertEqual(self.here(root), "orders.%s-1" % task)
                if kind == "accept":
                    self.accepted(root, {"new.txt": "new\n"}, task)
                else:
                    self.rejected(root)
                self.assertEqual(self.here(root), workflow_mod.from_session(SESSION))

    def failing(self) -> Any:
        """Make ``start`` fail after it wrote the cast."""
        failure = home_state.HomeStateError("cut short")
        return mock.patch.object(instructions, "write_frozen", side_effect=failure)

    def test_start_failing_after_cast_can_run_again(self):
        self.confirmed()
        root = self.worktree("one")
        os.chdir(root)
        with self.failing():
            code, _out, err = run_cli("start", "--task", "orders.schema")
        self.assertEqual(code, 2)
        self.assertIn("cut short", err)
        written = os.path.join(root, ".ai", "workflows", "orders.schema-1", "cast.json")
        self.assertTrue(os.path.exists(written))
        self.assertEqual((self.registered(), self.runs("schema")), ({}, []))
        self.assertEqual(self.states()["orders.schema"], "ready")
        self.assertEqual(self.begin(root, "orders.schema")["workflow"], "orders.schema-2")
        self.assertEqual(self.registered(), {"one": "orders.schema-2"})

    def test_a_start_that_fails_or_raises_releases_its_own_claim(self):
        """Whoever calls ``stages_design.start``: ``dispatch`` has no part in it."""
        self.confirmed()
        root = self.worktree("one")

        def start(failure: Exception) -> int:
            found = present(project_start.prepare(root, "orders.schema"))
            ctx = stage_context.open_context(root, found.workflow)
            with (
                mock.patch.object(instructions, "write_frozen", side_effect=failure) as written,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                try:
                    return stages_design.start(ctx, None, found.name, found)
                finally:
                    written.assert_called_once()  # the claim was made by then

        self.assertEqual(start(home_state.HomeStateError("cut short")), 2)
        self.assertEqual((self.registered(), self.runs("schema")), ({}, []))
        with self.assertRaisesRegex(RuntimeError, "boom"):
            start(RuntimeError("boom"))
        self.assertEqual((self.registered(), self.runs("schema")), ({}, []))

    def test_the_same_task_starts_again_in_its_worktree(self):
        self.confirmed(changed("max_parallel: 2", "max_parallel: 1"))
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        with self.failing():
            self.assertEqual(run_cli("start", "--task", "orders.schema")[0], 2)
        # The start that failed puts back the one before it.
        self.assertEqual(self.registered(), {"one": "orders.schema-1"})
        self.assertEqual([run["workflow"] for run in self.runs("schema")], ["orders.schema-1"])
        self.assertEqual(self.begin(root, "orders.schema")["workflow"], "orders.schema-3")
        self.assertEqual(self.registered(), {"one": "orders.schema-3"})

    def test_a_claim_cut_short_is_undone(self):
        """Between its writes: before the home's record, and once the entry it replaces is gone."""
        self.confirmed(changed("max_parallel: 2", "max_parallel: 1"))
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        for name in ("write_project_record", "add_worktree"):
            real, calls = getattr(home_state, name), []

            def once(*args: Any, real: Any = real, calls: List[Any] = calls) -> Any:
                calls.append(args)
                if len(calls) == 1:
                    raise home_state.HomeStateError("cut short")
                return real(*args)

            with self.subTest(cut=name), mock.patch.object(home_state, name, once):
                code, _out, err = run_cli("start", "--task", "orders.schema")
                self.assertEqual(code, 2)
                self.assertIn("cut short", err)
                self.assertGreater(len(calls), 1, "undone through the same function")
                self.assertEqual(self.registered(), {"one": "orders.schema-1"})
                self.assertEqual([run["workflow"] for run in self.runs("schema")], ["orders.schema-1"])

    def test_a_task_whose_worktree_is_gone_starts_elsewhere(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.begin(one, "orders.schema")
        os.chdir(self.project)
        self.git("worktree", "remove", "--force", one)
        self.assertEqual(self.begin(two, "orders.schema")["workflow"], "orders.schema-2")
        self.assertEqual(self.registered(), {"two": "orders.schema-2"})

    def test_hyphenated_ids_do_not_collide(self):
        found = []
        for project, task in (("a-b", "c"), ("a", "b-c")):
            text = DEFINITION.replace("id: orders", "id: %s" % project).replace("id: schema", "id: %s" % task)
            text = text.replace("[schema]", "[%s]" % task).replace("Task: schema", "Task: %s" % task)
            os.chdir(self.project)
            self.save(text)
            self.ok("task", "confirm", "--project", project, "--note", NOTE)
            root = self.worktree("%s-%s-tree" % (project, len(found)))
            found.append(self.begin(root, "%s.%s" % (project, task))["workflow"])
            self.assertEqual(self.here(root), found[-1])
        self.assertEqual(found, ["a-b.c-1", "a.b-c-1"])

    def test_issue_number_stays_plain_link(self):
        self.confirmed()  # its task ``schema`` is of issue 463
        self.write(".ai/projects/old/project.md", "# 1.x\n")
        self.write(".ai/projects/old/state.json", '{"tasks": {}}\n')
        for number, task in enumerate(("463", "#467", "schema", "other.schema", "old.schema")):
            with self.subTest(task=task):
                os.environ["DEV_ORCHESTRA2_SESSION"] = "session-%d" % number
                found = self.begin(self.project, task, "--request", self.request_file)
                self.assertEqual(found["task"]["task"], task.lstrip("#"))
                self.assertEqual(found["workflow"], workflow_mod.from_session("session-%d" % number))
                self.assertNotIn("project", found)
        self.assertEqual((self.registered(), self.runs("schema")), ({}, []))

    def test_start_copies_configured_files(self):
        listed = "".join("    - %s\n" % name for name in (".env", "local/kept.json", "shown.txt"))
        config = self.write(".dev-orchestra.yaml", "implementation:\n  worktree_files:\n%s" % listed)
        self.write(".env", "TOKEN=main\n")
        self.write("local/kept.json", '"main"\n')
        self.write("shown.txt", "not ignored\n")
        self.write(".venv/pyvenv.cfg", "home = x\n")
        self.confirmed()
        root = self.worktree("one")
        kept = os.path.join(root, "local", "kept.json")
        ws.write_text(kept, '"mine"\n')
        os.chdir(root)
        code, _out, err = run_cli("start", "--task", "orders.schema")
        self.assertEqual(code, 0, err)
        self.assertEqual(read_file(os.path.join(root, ".env")), "TOKEN=main\n")
        self.assertEqual(read_file(os.path.join(root, ".dev-orchestra.yaml")), read_file(config))
        self.assertEqual(read_file(kept), '"mine"\n')
        self.assertIn("shown.txt was not copied from the main checkout: not ignored by git", err)
        self.assertFalse(os.path.lexists(os.path.join(root, "shown.txt")))
        self.assertFalse(os.path.lexists(os.path.join(root, ".venv")))

    def test_a_copied_config_that_moves_the_workspace_asks_for_another_run(self):
        self.write(".dev-orchestra.yaml", "workspace:\n  dir: .work\n")
        self.projects = os.path.join(self.project, ".work", "projects")
        self.confirmed()
        root = self.worktree("one")
        self.assertIn("run it again", self.refused_start(root, "--task", "orders.schema"))
        self.assertFalse(os.path.exists(os.path.join(root, ".ai")))
        self.assertEqual(self.begin(root, "orders.schema")["workflow"], "orders.schema-1")
        self.assertTrue(os.path.isdir(os.path.join(root, ".work", "workflows", "orders.schema-1")))

    def request(self, root: str, workflow: str) -> str:
        return read_file(stage_gate.request_path(ws.Workspace(root, workflow=workflow)))

    def test_request_contains_dependency_results(self):
        self.confirmed()
        one = self.worktree("one")
        self.accepted(one, {"new.txt": "new\n"})
        two = self.worktree("two", "one")
        found = self.begin(two, "orders.report", "--request", self.request_file)
        text = self.request(two, found["workflow"])
        definition = project_file.parse(DEFINITION)
        report = definition.task("report")
        assert report is not None
        for part in (SUMMARY, definition.goal, report.section, report.title, self.REQUEST):
            self.assertIn(fenced(part, "text"), text)
        self.assertEqual(text.splitlines()[0], "# orders.report", "the title is quoted, not a heading")
        self.assertIn("### orders.schema", text)
        self.assertNotIn("Add the column.", text, "the dependency's own definition is not repeated")
        # The summary's own fence cannot close the one around it.
        self.assertIn("````text\nThe column is there.", text)

    def test_stacked_branch_satisfies_dependency(self):
        self.confirmed()
        one = self.worktree("one")
        self.accepted(one, {"new.txt": "new\n"})
        self.assertFalse(os.path.exists(os.path.join(self.project, "new.txt")), "main does not have it")
        self.assertEqual(
            self.begin(self.worktree("two", "one"), "orders.report")["workflow"], "orders.report-1"
        )

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_start_allows_dependency_after_later_edit(self):
        """Another part of a file the dependency changed was edited since: only the merge finds it."""
        self.confirmed()
        one = self.worktree("one")
        self.accepted(one, {"shared.txt": self.shared(l2="task")})
        ws.write_text(os.path.join(one, "shared.txt"), self.shared(l2="task", l10="later"))
        self.at(one, "commit", "-qam", "later")
        two = self.worktree("two", "one")
        self.assertEqual(self.begin(two, "orders.report")["workflow"], "orders.report-1")

    def test_the_accepting_workflows_records_do_not_hold_up_a_dependent(self):
        """In a repository that commits ``.ai/``: they change after the acceptance itself."""
        self.write(".gitignore", "*.lock\n")
        ws.write_text(os.path.join(self.project, ".ai", ".gitignore"), "*.lock\n")
        self.commit_all("the workspace is committed")
        self.confirmed()
        one = self.worktree("one")
        self.reviewed(one, {"new.txt": "new\n"})
        self.accept_task()
        self.commit(one)
        accept = self.record()["tasks"]["schema"]["decisions"][-1]
        state = ".ai/workflows/orders.schema-1/state.json"
        apart = self.at(one, "diff", "--name-only", accept["tree"], "HEAD").splitlines()
        self.assertIn(state, apart)
        self.assertIn(state, self.at(one, "ls-tree", "-r", "--name-only", accept["tree"]).splitlines())
        two = self.worktree("two", "one")
        self.assertEqual(self.begin(two, "orders.report")["workflow"], "orders.report-1")

    def test_an_accepted_task_starts_again_as_a_follow_up(self):
        self.confirmed(changed("max_parallel: 2", "max_parallel: 1", APART))
        one, two = self.worktree("one"), self.worktree("two")
        self.begin(one, "orders.schema")
        self.accepted(one, {"new.txt": "new\n"})
        self.begin(two, "orders.report")  # holds the only slot
        err = self.refused_start(one, "--task", "orders.schema")
        self.assertIn("needs --request", err)
        code, out, err = run_cli("start", "--task", "orders.schema", "--request", self.request_file)
        self.assertEqual(code, 0, err)
        self.assertIn("--workflow orders.schema-2", out)
        self.assertEqual(self.registered(), {"two": "orders.report-1"})
        self.assertEqual(self.here(one), workflow_mod.from_session(SESSION))
        self.assertEqual([run["kind"] for run in self.runs("schema")], ["initial", "post-acceptance"])
        link = ws.read_json(os.path.join(one, ".ai", "workflows", "orders.schema-2", "task.json"))
        self.assertEqual((link["task"], link["kind"]), ("orders.schema", "post-acceptance"))
        text = self.request(one, "orders.schema-2")
        self.assertIn(fenced(SUMMARY, "text"), text)
        self.assertIn(self.REQUEST.strip(), text)
        self.assertNotIn("See the orders of each channel.", text)
        self.assertEqual(self.states()["orders.schema"], "accepted")

    def test_a_follow_up_of_an_unsaved_definition_is_refused(self):
        self.confirmed(APART)
        root = self.worktree("one")
        self.accepted(root, {"new.txt": "new\n"})
        argv = ["--task", "orders.schema", "--request", self.request_file]
        found = project_start.prepare(root, "orders.schema", request=self.request_file)
        assert found is not None and found.follow_up
        ws.write_text(self.definition_path, changed("Add the channel column", "Do something else", APART))
        self.assertIn("not the definition last saved", self.refused_start(root, *argv))
        # The same file, which the home no longer takes for the one saved: the claim asks again.
        ws.write_text(self.definition_path, APART)
        known = home_state.project_record(self.store, "orders")
        home_state.write_project_record(self.store, "orders", known._replace(definition="0" * 64))
        with self.assertRaisesRegex(project_store.ProjectError, "not the definition last saved"):
            project_start.claim(found)
        self.assertEqual(len(self.runs("schema")), 1)


@unittest.skipUnless(has_git(), "needs git")
class TestRefused(StartCase):
    def test_a_task_nobody_confirmed_or_with_an_unaccepted_dependency(self):
        self.save()
        root = self.worktree("one")
        err = self.refused_start(root, "--task", "orders.schema")
        self.assertIn("not confirmed", err)
        self.assertIn("`task confirm orders.schema`", err)
        self.ok("task", "confirm", "--note", NOTE)
        err = self.refused_start(root, "--task", "orders.report")
        self.assertIn("waits for what it depends on to be accepted: orders.schema", err)

    def test_a_definition_changed_since_the_confirmation(self):
        self.confirmed()
        root = self.worktree("one")
        for old, new in (
            ("See the orders of", "See all orders of"),
            ("The orders table and its report.", "Every table."),
            ("The billing.", "Nothing."),
            ("    depends_on: [schema]\n", ""),
            ("- the report has a line per channel", "- the report has two lines per channel"),
            ("max_parallel: 2", "max_parallel: 3"),
        ):
            with self.subTest(changed=old):
                edited = changed(old, new)
                ws.write_text(self.definition_path, edited)
                err = self.refused_start(root, "--task", "orders.report")
                self.assertIn("not the definition last saved", err)
                self.assertIn("task confirm", err)
                # Saved, it is still not what the human confirmed.
                self.save(edited)
                err = self.refused_start(root, "--task", "orders.report")
                self.assertIn("changed since it was confirmed", err)
                self.assertIn("`task confirm orders.report`", err)
                self.save()

    def test_a_decision_this_home_did_not_record_counts_for_nothing(self):
        self.save()
        root = self.worktree("one")
        path = os.path.join(self.projects, "orders", "project.json")
        definition = project_file.parse(DEFINITION)
        schema = definition.task("schema")
        assert schema is not None
        sha = project_file.content_sha(definition, schema)

        def by_hand(decision: Dict[str, Any]) -> None:
            data = self.record()
            data["tasks"]["schema"]["decisions"].append(decision)
            ws.write_json(path, data)

        by_hand({"kind": "confirm", "content_sha256": sha, "max_parallel": 2, "at": ws.utcnow()})
        err = self.refused_start(root, "--task", "orders.schema")
        self.assertIn("not confirmed", err)
        self.assertIn("not verified by this 2.0 home", err)
        self.ok("task", "confirm", "--note", NOTE)
        head = self.at(root, "rev-parse", "HEAD")
        tree = self.at(root, "rev-parse", "HEAD^{tree}")
        by_hand({"kind": "accept", "tree": tree, "base_sha": head, "at": ws.utcnow()})
        err = self.refused_start(root, "--task", "orders.report")
        self.assertIn("waits for", err)
        self.assertIn("not verified by this 2.0 home", err)

    def test_a_rejected_task_needs_a_new_confirmation(self):
        self.confirmed()
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        self.rejected(root)
        self.assertIn("it was rejected", self.refused_start(root, "--task", "orders.schema"))

    def test_a_dependency_that_is_not_in_head(self):
        self.confirmed()
        one = self.worktree("one")
        two = self.worktree("two")
        self.accepted(one, {"new.txt": "new\n", "shared.txt": self.shared(l2="task")})
        err = self.refused_start(two, "--task", "orders.report")
        self.assertIn("depends on orders.schema", err)
        self.assertIn("not in HEAD here: new.txt, shared.txt", err)
        self.assertIn("without that dependency", err)

    def test_a_dependency_whose_accepted_tree_is_lost(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.accepted(one, {"new.txt": "new\n"})
        self.lose(self.record()["tasks"]["schema"]["decisions"][-1]["tree"])
        err = self.refused_start(two, "--task", "orders.report")
        self.assertIn("git can no longer tell whether its change is in HEAD here", err)
        self.assertEqual((self.registered(), self.runs("report")), ({}, []))

    def test_a_dependency_merged_and_then_reverted(self):
        self.confirmed()
        one = self.worktree("one")
        self.accepted(one, {"new.txt": "new\n"})
        self.at(one, "revert", "--no-edit", "HEAD")
        two = self.worktree("two", "one")
        self.assertIn("not in HEAD here: new.txt", self.refused_start(two, "--task", "orders.report"))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_half_present_change_in_edited_file_is_refused(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.accepted(one, {"shared.txt": self.shared(l2="task", l6="task too")})
        ws.write_text(os.path.join(two, "shared.txt"), self.shared(l2="task", l11="other"))
        self.at(two, "commit", "-qam", "half of it")
        self.assertIn("not in HEAD here: shared.txt", self.refused_start(two, "--task", "orders.report"))

    @unittest.skipUnless(has_merge_tree(), "needs git merge-tree --write-tree")
    def test_conflicting_merge_tree_is_not_contained(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.accepted(one, {"shared.txt": self.shared(l2="task")})
        ws.write_text(os.path.join(two, "shared.txt"), self.shared(l2="theirs"))
        self.at(two, "commit", "-qam", "clash")
        self.assertIn("not in HEAD here: shared.txt", self.refused_start(two, "--task", "orders.report"))

    def test_max_parallel_reached(self):
        self.confirmed(changed("max_parallel: 2", "max_parallel: 1", APART))
        one, two = self.worktree("one"), self.worktree("two")
        self.begin(one, "orders.schema")
        err = self.refused_start(two, "--task", "orders.report")
        self.assertIn("at most 1 task at a time", err)
        self.assertIn("orders.schema in ", err)
        self.rejected(one)
        self.begin(two, "orders.report")

    def test_two_sessions_at_once_leave_one_winner(self):
        """Both found the slot free; the claim asks again under the lock."""
        self.confirmed(changed("max_parallel: 2", "max_parallel: 1", APART))
        one, two = self.worktree("one"), self.worktree("two")
        first = project_start.prepare(one, "orders.schema")
        second = project_start.prepare(two, "orders.report")
        assert first is not None and second is not None
        project_start.claim(first)
        with self.assertRaisesRegex(project_store.ProjectError, "at most 1 task"):
            project_start.claim(second)
        project_start.release(second)
        self.assertEqual(self.registered(), {"one": "orders.schema-1"})
        self.assertEqual((len(self.runs("schema")), self.runs("report")), (1, []))

    def test_two_follow_ups_at_once_do_not_share_a_workflow(self):
        """A follow-up holds no slot, so only the claim's own check tells them apart."""
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.accepted(one, {"new.txt": "new\n"})
        first = present(project_start.prepare(one, "orders.schema", request=self.request_file))
        second = present(project_start.prepare(two, "orders.schema", request=self.request_file))
        self.assertEqual((first.workflow, second.workflow), ("orders.schema-2", "orders.schema-2"))
        project_start.claim(first)
        with self.assertRaisesRegex(project_store.ProjectError, "by another command meanwhile"):
            project_start.claim(second)
        found = [run["workflow"] for run in self.runs("schema")]
        self.assertEqual(found, ["orders.schema-1", "orders.schema-2"])

    def test_busy_lock_exits_2_and_writes_nothing(self):
        self.confirmed()
        root = self.worktree("one")
        with project_store.locked(project_store.locate(self.project), "orders"):
            self.assertIn("another command", self.refused_start(root, "--task", "orders.schema"))

    def test_running_task_refused_in_second_worktree(self):
        self.confirmed()
        one, two = self.worktree("one"), self.worktree("two")
        self.begin(one, "orders.schema")
        self.assertIn("runs already, in ", self.refused_start(two, "--task", "orders.schema"))
        self.assertEqual(self.registered(), {"one": "orders.schema-1"})
        self.assertEqual(len(self.runs("schema")), 1)

    def test_another_start_in_a_running_tasks_worktree(self):
        self.confirmed(APART)
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        plain = ["--request", self.request_file]
        for argv in (plain, [*plain, "--task", "463"], ["--task", "orders.report"]):
            with self.subTest(argv=argv):
                err = self.refused_start(root, *argv)
                self.assertIn("this worktree runs orders.schema", err)
                self.assertIn("`task accept` or `task reject`", err)
        os.environ["DEV_ORCHESTRA2_SESSION"] = "session-two"
        self.assertIn("this worktree runs orders.schema", self.refused_start(root, *plain))

    def test_an_entry_a_command_cut_short_left_does_not_hold_the_worktree(self):
        self.confirmed()
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        self.update(lambda p: project_store.add_decision(p, self.store, "schema", "accept", NOTE))
        found = self.ok("start", "--request", self.request_file)
        self.assertEqual(found["workflow"], workflow_mod.from_session(SESSION))
        self.assertEqual(self.registered(), {})

    def test_an_entry_of_a_deleted_project_does_not_hold_the_worktree(self):
        self.confirmed()
        root = self.worktree("one")
        self.begin(root, "orders.schema")
        shutil.rmtree(os.path.join(self.projects, "orders"))
        found = self.ok("start", "--request", self.request_file)
        self.assertEqual(found["workflow"], workflow_mod.from_session(SESSION))
        self.assertEqual(self.registered(), {})

    def test_a_roles_environment(self):
        self.confirmed()
        root = self.worktree("one")
        self.set_env("DEV_ORCHESTRA2_DELEGATED", "1")
        self.assertIn("launched role", self.refused_start(root, "--task", "orders.schema"))

    def test_a_worktree_a_live_run_watches(self):
        """Refused before anything is copied: the copy itself would read as the role's."""
        self.write(".dev-orchestra.yaml", "implementation:\n  worktree_files:\n    - .env\n")
        self.write(".env", "TOKEN=main\n")
        self.confirmed(APART)
        root = self.worktree("one", under=os.path.join(self.project, ".claude", "worktrees"))
        container = os.path.join(self.project, ".ai")
        with home_state.holding_live(self.store, "implement", "w", self.project, container) as marker:
            err = self.refused_start(root, "--task", "orders.schema")
            self.assertIn("a run is live in the main checkout", err)
            self.assertIn("below .claude of the main checkout", err)
            path = os.path.join(self.store.live_dir, "%d.json" % os.getpid())
            ws.write_json(path, {name: value for name, value in marker.items() if name != "root"})
            err = self.refused_start(root, "--task", "orders.schema")
            self.assertIn("a checkout it does not name", err)
            self.assertFalse(os.path.lexists(os.path.join(root, ".env")))
            self.assertFalse(os.path.lexists(os.path.join(root, ".dev-orchestra.yaml")))
            # One beside the main checkout is watched by no run there.
            ws.write_json(path, marker)
            self.begin(self.worktree("two"), "orders.report")
        self.begin(root, "orders.schema")

    def test_an_unignored_worktree_in_the_checkout_of_a_live_run(self):
        """That run's trees hold the worktree as a gitlink, which the task's commit would change."""
        self.confirmed(APART)
        root = self.worktree("one", under=os.path.join(self.project, "worktrees"))
        container = os.path.join(self.project, ".ai")
        with home_state.holding_live(self.store, "implement", "w", self.project, container):
            err = self.refused_start(root, "--task", "orders.schema")
            self.assertIn("a run is live in the main checkout", err)
            self.assertIn("git does not ignore worktrees/one", err)
            exclude = os.path.join(self.project, ".git", "info", "exclude")
            ws.write_text(exclude, "worktrees/\n")
            self.begin(root, "orders.schema")

    def test_a_run_that_takes_its_marker_between_the_checks_and_the_claim(self):
        self.confirmed()
        root = self.worktree("one", under=os.path.join(self.project, ".claude", "worktrees"))
        os.chdir(root)
        found = project_start.prepare(root, "orders.schema")
        assert found is not None
        held = home_state.holding_live(
            self.store, "implement", "w", self.project, os.path.join(self.project, ".ai")
        )
        real = home_state.add_worktree

        def registers_then_a_run_starts(*args: Any) -> None:
            real(*args)
            held.__enter__()
            self.addCleanup(held.__exit__, None, None, None)

        # The marker is there only once the registration is written, so a check made before it passes.
        with mock.patch.object(home_state, "add_worktree", registers_then_a_run_starts):
            with self.assertRaisesRegex(project_store.ProjectError, "below .claude of the main checkout"):
                project_start.claim(found)
        project_start.release(found)
        self.assertEqual((self.registered(), self.runs("schema")), ({}, []))

    def nested(self) -> Tuple[str, str]:
        """A worktree ``one`` and, in its ignored ``.claude``, a worktree ``two``."""
        self.confirmed(APART)
        outer = self.worktree("one")
        return outer, self.worktree("two", under=os.path.join(outer, ".claude", "worktrees"))

    def test_no_task_starts_inside_the_worktree_of_one_that_runs(self):
        outer, inner = self.nested()
        self.begin(outer, "orders.schema")
        err = self.refused_start(inner, "--task", "orders.report")
        self.assertIn("orders.schema runs in ", err)
        self.assertIn("which holds this worktree", err)
        self.assertIn("beside that one", err)
        unreadable = project_store.ProjectError("unreadable")
        with mock.patch.object(peers, "_running", side_effect=unreadable):
            self.assertIn("which holds this worktree", self.refused_start(inner, "--task", "orders.report"))
        entry = self.store.worktree_path(outer)
        kept = ws.read_text(entry)
        ws.write_text(entry, "{")
        said = self.refused_start(inner, "--task", "orders.report")
        self.assertIn("a task whose registration cannot be read runs in ", said)
        ws.write_text(entry, kept)
        self.rejected(outer)
        self.begin(inner, "orders.report")

    def test_no_task_starts_around_the_worktree_of_one_that_runs(self):
        outer, inner = self.nested()
        self.begin(inner, "orders.schema")
        err = self.refused_start(outer, "--task", "orders.report")
        self.assertIn("orders.schema runs in ", err)
        self.assertIn("which lies inside this worktree", err)

    def test_a_nested_task_registered_between_the_checks_and_the_claim(self):
        outer, inner = self.nested()
        os.chdir(inner)
        found = present(project_start.prepare(inner, "orders.report"))
        real = home_state.add_worktree

        def registers_beside_another(*args: Any) -> None:
            real(*args)
            real(self.store, outer, "orders", "schema", "orders.schema-1", "one")

        with mock.patch.object(home_state, "add_worktree", registers_beside_another):
            with self.assertRaisesRegex(project_store.ProjectError, "which holds this worktree"):
                project_start.claim(found)

    def test_a_dotted_id_that_names_a_project_but_no_task(self):
        self.confirmed()
        root = self.worktree("one")
        for task in ("orders.gone", "orders.schema.more"):
            with self.subTest(task=task):
                err = self.refused_start(root, "--task", task, "--request", self.request_file)
                self.assertIn("project orders has no task", err)

    def test_a_workflow_of_the_callers_own(self):
        self.confirmed()
        root = self.worktree("one")
        os.environ[workflow_mod.WORKFLOW_ENV] = "mine"
        err = self.refused_start(root, "--task", "orders.schema")
        self.assertIn("without %s set" % workflow_mod.WORKFLOW_ENV, err)

    def test_a_plain_start_without_a_request(self):
        for argv in ([], ["--task", "463"]):
            with self.subTest(argv=argv):
                self.assertIn("needs --request", self.refused_start(self.project, *argv))
        self.assertFalse(os.path.exists(os.path.join(self.project, ".ai", "current.json")))


if __name__ == "__main__":
    unittest.main()
