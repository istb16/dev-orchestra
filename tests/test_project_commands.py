"""``project save``, ``project show`` and ``task confirm`` through the CLI (T7)."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

from helpers import CliCase, has_git, make_dir_link, present, read_file, run_cli
from test_project_file import DEFINITION, changed, without_report

from orchestra import home_state, metrics, project_store
from orchestra import workspace as ws

NOTE = "Yes, go ahead with both."
#: ``budget.issue_usd`` of the config every CLI test runs with (``helpers``).
ISSUE_USD = 1000.0


def snapshot(directory: str) -> Dict[str, bytes]:
    """Every file under ``directory``, by its path in it."""
    found: Dict[str, bytes] = {}
    for parent, _dirs, files in os.walk(directory):
        for name in files:
            path = os.path.join(parent, name)
            with open(path, "rb") as handle:
                found[os.path.relpath(path, directory)] = handle.read()
    return found


class ProjectCase(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = home_state.open_store(self.project)
        self.projects = os.path.join(self.project, ".ai", "projects")

    def definition(self, text: str = DEFINITION) -> str:
        path = os.path.join(self.tmp, "project.md")
        ws.write_text(path, text)
        return path

    def ok(self, *argv: str) -> Dict[str, Any]:
        code, out, err = run_cli(*argv, "--json")
        self.assertEqual(code, 0, out + err)
        return json.loads(out)

    def save(self, text: str = DEFINITION) -> Dict[str, Any]:
        return self.ok("project", "save", "--file", self.definition(text))

    def refused(self, *argv: str) -> str:
        """Run ``argv``, refused with 2; no file of the Projects and none of the home's changed."""
        base = os.path.join(self.store.base, "projects")
        before = snapshot(self.projects), snapshot(base)
        code, out, err = run_cli(*argv)
        self.assertEqual(code, 2, out + err)
        self.assertEqual((snapshot(self.projects), snapshot(base)), before)
        return err

    def refused_save(self, text: str) -> str:
        return self.refused("project", "save", "--file", self.definition(text))

    def update(self, change: Any) -> None:
        project_store.update(project_store.locate(self.project), self.store, "orders", change)

    def start_task(self, task: str = "schema", root: Optional[str] = None) -> None:
        run = {"workflow": "orders.%s-1" % task, "root": root or self.project, "started_at": ws.utcnow()}
        self.update(lambda p: p.record["tasks"][task]["runs"].append(run))

    def accept(self, task: str) -> None:
        self.update(lambda p: project_store.add_decision(p, self.store, task, "accept", NOTE))

    def states(self) -> Dict[str, str]:
        return {task["id"]: task["state"] for task in self.ok("project", "show")["tasks"]}

    @property
    def definition_path(self) -> str:
        return os.path.join(self.projects, "orders", "project.md")

    def record(self) -> Dict[str, Any]:
        return ws.read_json(os.path.join(self.projects, "orders", "project.json"))

    def edit_left(self) -> None:
        """Add leftover work to ``project.json`` by hand."""
        data = self.record()
        data["tasks"]["schema"]["left"].append({"id": "L1", "text": "by hand"})
        ws.write_json(os.path.join(self.projects, "orders", "project.json"), data)


class TestSave(ProjectCase):
    def test_a_project_is_created_and_changed(self):
        both = ["orders.schema", "orders.report"]
        expected = {
            "project": "orders",
            "created": True,
            "changed": both,
            "drafts": both,
            "budgets": {"orders.schema": ISSUE_USD, "orders.report": 5.0},
            "max_parallel": 2,
            "warnings": [],
        }
        self.assertEqual(self.save(), expected)
        self.assertEqual(read_file(self.definition_path), DEFINITION)
        self.assertEqual(self.save(), dict(expected, created=False, changed=[]))
        code, out, _err = run_cli("project", "save", "--file", self.definition())
        self.assertEqual(code, 0)
        self.assertIn("orders.report, proposed budget %s" % ws.fmt_usd(5.0), out)
        self.assertIn("at most 2 at a time", out)
        self.ok("task", "confirm", "--note", NOTE)
        found = self.save(changed("Add the column.", "Add two columns."))
        self.assertEqual((found["changed"], found["drafts"]), (["orders.schema"], ["orders.schema"]))
        self.assertEqual(list(found["budgets"]), ["orders.schema"])

    def test_the_definition_from_stdin(self):
        with mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(DEFINITION.encode("utf-8")))):
            self.assertTrue(self.ok("project", "save", "--file", "-")["created"])
        self.assertEqual(read_file(self.definition_path), DEFINITION)

    def test_a_file_that_is_not_utf_8_is_refused(self):
        path = os.path.join(self.tmp, "utf16.md")
        with open(path, "wb") as handle:
            handle.write(b"\xff\xfe" + DEFINITION.encode("utf-16-le"))
        self.assertIn("--file cannot be read", self.refused("project", "save", "--file", path))

    def test_a_task_that_goes_is_changed_and_leaves_no_empty_entry(self):
        self.save()
        self.assertEqual(self.save(without_report())["changed"], ["orders.report"])
        self.assertEqual(list(self.record()["tasks"]), ["schema"])
        self.assertEqual(self.save()["changed"], ["orders.report"])

    def test_a_deleted_project_starts_with_every_task_a_draft(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        shutil.rmtree(os.path.join(self.projects, "orders"))
        self.assertTrue(self.save()["created"])
        self.assertEqual(self.states(), {"orders.schema": "draft", "orders.report": "draft"})

    def test_a_definition_of_another_id_is_refused_and_repaired(self):
        self.save()
        ws.write_text(self.definition_path, changed("id: orders", "id: other"))
        self.assertIn("its id is other", self.refused("project", "show"))
        self.assertIn("its id is other", self.refused("task", "confirm", "--note", NOTE))
        ws.write_text(self.definition_path, "# Orders\n")
        self.assertIn("front matter", self.refused("project", "show"))
        with open(self.definition_path, "wb") as handle:
            handle.write(b"\xff\xfe")
        self.assertIn("cannot be read", self.refused("project", "show"))
        self.save()
        self.assertEqual(self.states()["orders.schema"], "draft")

    def test_what_was_edited_by_hand_is_said_before_it_is_recorded(self):
        self.save()
        self.edit_left()
        self.assertIn("changed by something other", "\n".join(self.save()["warnings"]))
        self.assertEqual(self.save()["warnings"], [])
        self.edit_left()
        code, out, err = run_cli("project", "save", "--file", self.definition())
        self.assertEqual(code, 0, err)
        self.assertIn("warning: ", out)

    def test_a_link_out_of_the_workspace_is_refused(self):
        self.save()
        outside = os.path.join(self.tmp, "outside")
        os.rename(self.projects, outside)
        make_dir_link(self.projects, outside)
        for argv in (
            ["project", "save", "--file", self.definition()],
            ["project", "show"],
            ["project", "show", "orders"],
            ["task", "confirm", "--note", NOTE],
        ):
            with self.subTest(argv=argv):
                self.assertIn("is a link", self.refused(*argv))

    def test_a_bad_definition_is_refused(self):
        for name, text, said in (
            ("cycle", changed("    issue: 463\n", "    depends_on: [report]\n"), "in a circle"),
            ("unknown dependency", changed("[schema]", "[gone]"), "no task here"),
            ("dotted project", changed("id: orders", "id: my.orders"), "holds a dot"),
            ("dotted task", changed("- id: schema", "- id: a.b"), "holds a dot"),
            ("no front matter", "# Orders\n", "front matter"),
        ):
            with self.subTest(case=name):
                self.assertIn(said, self.refused_save(text))
        self.assertFalse(os.path.exists(self.projects), "a refused save made a folder")
        self.assertIn("--file cannot be read", self.refused("project", "save", "--file", "missing.md"))

    def test_a_secret_in_the_text_is_refused(self):
        secret = "ghp_" + "a1B2" * 9
        err = self.refused_save(changed("Add the column.", "Use %s." % secret))
        self.assertNotIn(secret, err)

    def test_a_started_task_cannot_change_or_go(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        self.start_task()
        self.assertIn("cannot change", self.refused_save(changed("Add the column.", "Add two.")))
        self.assertIn("cannot change", self.refused_save(changed("issue: 463", "issue: 9")))
        without = changed("- id: schema", "- id: other", changed("[schema]", "[other]"))
        without = changed("## Task: schema", "## Task: other", without)
        self.assertIn("orders.schema has started, so it cannot be removed", self.refused_save(without))
        # The text around it, and the other task, still can.
        self.save(changed("The billing.", "Billing and refunds."))
        self.save(changed("a line per channel", "two lines per channel"))
        self.assertEqual(self.states()["orders.schema"], "running")

    def test_a_started_task_is_kept_when_project_md_is_gone(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        self.start_task()
        os.remove(os.path.join(self.projects, "orders", "project.md"))
        self.assertIn("project save", self.refused("project", "show"))
        self.assertIn("cannot change", self.refused_save(changed("Add the column.", "Add two.")))
        self.save()
        self.assertEqual(self.states()["orders.schema"], "running")

    def test_a_started_task_is_held_to_its_confirmation_when_the_text_around_it_changed(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        self.start_task()
        wider = changed("The orders table and its report.", "The orders table, its report and its export.")
        self.save(wider)
        os.remove(self.definition_path)
        self.assertIn("cannot change", self.refused_save(changed("Add the column.", "Add two.", wider)))
        self.save(wider)
        self.assertEqual(self.states()["orders.schema"], "running")

    def test_a_started_section_edited_by_hand_does_not_become_the_one_kept(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        self.start_task()
        edited = changed("Add the column.", "Add two.")
        ws.write_text(self.definition_path, edited)
        self.assertIn("cannot change", self.refused_save(edited))
        self.assertIn("not the definition last saved", "\n".join(self.save()["warnings"]))
        self.assertEqual(read_file(self.definition_path), DEFINITION)
        self.assertEqual(self.ok("project", "show")["warnings"], [])

    def test_confirm_is_refused_when_both_files_were_edited_to_agree(self):
        """The digest in ``project.json`` is not enough: the home's own is asked too."""
        self.save()
        edited = changed("Add the column.", "Add two.")
        ws.write_text(self.definition_path, edited)
        path = os.path.join(self.projects, "orders", "project.json")
        record = json.loads(read_file(path))
        record["definition_sha256"] = home_state.file_sha256(self.definition_path)
        ws.write_json(path, record)
        self.assertIn("not the definition last saved", self.refused("task", "confirm", "--note", NOTE))
        self.save(edited)
        self.ok("task", "confirm", "--note", NOTE)

    def test_the_homes_digest_of_the_definition_outlives_a_confirm(self):
        self.save()
        self.ok("task", "confirm", "orders.schema", "--note", NOTE)
        ws.write_text(self.definition_path, changed("a line per channel", "two lines per channel"))
        path = os.path.join(self.projects, "orders", "project.json")
        record = dict(self.record(), definition_sha256=home_state.file_sha256(self.definition_path))
        ws.write_json(path, record)
        err = self.refused("task", "confirm", "orders.report", "--note", NOTE)
        self.assertIn("not the definition last saved", err)

    def test_a_save_says_what_it_replaced(self):
        self.save()
        ws.write_text(self.definition_path, changed("The billing.", "By hand."))
        (line,) = self.save(changed("The billing.", "Refunds."))["warnings"]
        self.assertIn("was not the definition last saved", line)
        self.assertIn("this save replaced it", line)
        self.assertNotIn("records it", line)
        # The text on disk is the one saved: nothing of it is lost.
        edited = changed("The billing.", "By hand again.")
        ws.write_text(self.definition_path, edited)
        self.assertEqual(self.save(edited)["warnings"], [])

    def test_a_started_task_this_home_did_not_confirm_is_kept(self):
        self.save()
        self.start_task()
        err = self.refused_save(DEFINITION)
        self.assertIn("no confirmation of it", err)
        self.assertIn("use the home that confirmed it", err)
        self.assertIn("`task confirm orders.schema`", err)
        # The second way out works.
        self.ok("task", "confirm", "orders.schema", "--note", NOTE)
        self.save(changed("The billing.", "Refunds."))
        self.assertIn("cannot change", self.refused_save(changed("Add the column.", "Add two.")))
        self.assertEqual(self.states()["orders.schema"], "running")

    def test_a_project_saved_under_another_home_is_taken_over(self):
        self.save()
        theirs = changed("Add the column.", "Add two columns.")
        mine = os.environ["DEV_ORCHESTRA2_HOME"]
        other = os.path.join(self.tmp, "other-home")
        shutil.copytree(mine, other)
        store = self.store
        os.environ["DEV_ORCHESTRA2_HOME"] = other
        self.store = home_state.open_store(self.project)
        self.save(theirs)
        self.ok("task", "confirm", "orders.schema", "--note", NOTE)
        self.start_task()
        os.environ["DEV_ORCHESTRA2_HOME"], self.store = mine, store

        said = "\n".join(self.ok("project", "show")["warnings"])
        self.assertIn("saved under another 2.0 home, or edited by hand", said)
        self.assertIn("`project save` here takes it over", said)
        self.assertNotIn("a save was cut short", said)
        self.assertIn("project save", self.refused("task", "confirm", "orders.schema", "--note", NOTE))
        # Another text is refused: there is no confirmation here to hold the started task to.
        self.assertIn("is saved here unchanged", self.refused_save(DEFINITION))
        self.save(theirs)
        self.assertEqual(self.ok("task", "confirm", "orders.schema", "--note", NOTE)["warnings"], [])
        self.save(changed("The billing.", "Refunds.", theirs))
        self.assertEqual(self.ok("project", "show")["warnings"], [])

    def test_a_started_tasks_id_cannot_reach_the_terminal_raw(self):
        self.save()
        run = {"workflow": "w", "root": self.project, "started_at": ws.utcnow()}
        entry = dict(project_store.new_entry(), runs=[run])
        self.update(lambda p: p.record["tasks"].update({"x\x1b[31m": entry}))
        err = self.refused_save(DEFINITION)
        self.assertIn("[31m has started, so it cannot be removed", err)
        self.assertNotIn("\x1b", err)

    def test_an_accepted_task_with_no_run_cannot_change_or_go(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        self.accept("report")
        text = changed("a line per channel", "two lines per channel")
        self.assertIn("orders.report has started, so its own section", self.refused_save(text))
        err = self.refused_save(without_report())
        self.assertIn("orders.report has started, so it cannot be removed", err)

    def live(self, root: str, container: str) -> Any:
        return home_state.holding_live(self.store, "implement", "w", root, container)

    def test_a_live_run_in_the_main_checkout_refuses_it(self):
        self.save()
        text = changed("The billing.", "Nothing.")
        # Wherever its container is: the run watches its checkout too.
        with self.live(self.project, os.path.join(self.tmp, "apart")):
            self.assertIn("a run is live in the main checkout", self.refused_save(text))
        elsewhere = os.path.join(self.tmp, "elsewhere")
        with self.live(elsewhere, os.path.join(elsewhere, ".ai")) as marker:
            # One an older version wrote does not say what its run watches.
            path = os.path.join(self.store.live_dir, "%d.json" % os.getpid())
            for missing in ("root", "container"):
                with self.subTest(missing=missing):
                    ws.write_json(path, {name: value for name, value in marker.items() if name != missing})
                    self.assertIn("a checkout it does not name", self.refused_save(text))
            ws.write_json(path, marker)
            self.save(text)

    def test_a_live_run_that_shares_the_container_refuses_it(self):
        """Told from the run's own container, however its checkout came to have it."""
        self.save()
        elsewhere, container = os.path.join(self.tmp, "elsewhere"), os.path.join(self.project, ".ai")
        os.makedirs(elsewhere)
        linked = os.path.join(elsewhere, ".ai")
        make_dir_link(linked, container)
        for name, shared in (
            ("the same", container),
            ("a link to it", linked),
            ("one that holds it", self.project),
            ("one inside it", os.path.join(container, "projects")),
        ):
            with self.subTest(container=name), self.live(elsewhere, shared):
                self.assertIn("shares this workspace", self.refused_save(DEFINITION))
        with self.live(elsewhere, container + "-other"):
            self.save()

    def test_a_main_container_outside_the_checkout_is_compared_where_it_is(self):
        elsewhere, shared = os.path.join(self.tmp, "elsewhere"), os.path.join(self.tmp, "shared")
        os.makedirs(shared)
        make_dir_link(os.path.join(self.project, ".linked"), shared)
        for setting in (os.path.relpath(shared, self.project), shared, ".linked"):
            with self.subTest(setting=setting):
                self.configure(workspace={"dir": setting})
                self.projects = os.path.join(shared, "projects")
                self.save()
                with self.live(elsewhere, shared):
                    self.assertIn("shares this workspace", self.refused_save(DEFINITION))
                with self.live(elsewhere, os.path.join(elsewhere, ".ai")):
                    self.save()

    def test_a_1x_folder_is_neither_shown_nor_changed(self):
        self.write(".ai/projects/orders/project.md", "# 1.x\n")
        self.write(".ai/projects/orders/state.json", '{"tasks": {}}\n')
        self.assertIn("there is no Project here", self.refused("project", "show"))
        self.assertIn("not a 2.0 Project", self.refused("project", "show", "orders"))
        self.assertIn("not a 2.0 Project", self.refused_save(DEFINITION))
        self.assertIn("not a 2.0 Project", self.refused("task", "confirm", "orders.schema", "--note", NOTE))


class TestConfirm(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.save()

    def test_a_definition_nobody_saved_is_not_confirmed(self):
        ws.write_text(self.definition_path, changed("Add the column.", "Drop the table."))
        self.assertIn("project save", self.refused("task", "confirm", "--note", NOTE))
        self.save()
        self.ok("task", "confirm", "--note", NOTE)

    def test_what_was_edited_by_hand_is_said_before_it_is_recorded(self):
        self.edit_left()
        found = self.ok("task", "confirm", "orders.schema", "--note", NOTE)
        self.assertIn("changed by something other", "\n".join(found["warnings"]))
        self.edit_left()
        code, out, err = run_cli("task", "confirm", "orders.report", "--note", NOTE)
        self.assertEqual(code, 0, err)
        self.assertIn("warning: ", out)
        self.assertEqual(self.ok("project", "show")["warnings"], [])

    def test_the_project_named_is_the_one_confirmed(self):
        self.save(changed("id: orders", "id: second"))
        found = self.ok("task", "confirm", "--project", "second", "--note", NOTE)
        self.assertEqual(found["confirmed"], ["second.schema", "second.report"])
        given: List[int] = []
        for name in ("orders", "second"):
            tasks = ws.read_json(os.path.join(self.projects, name, "project.json"))["tasks"]
            given.append(sum(len(task["decisions"]) for task in tasks.values()))
        self.assertEqual(given, [0, 2])

    def test_confirm_all_drafts_once(self):
        found = self.ok("task", "confirm", "--note", NOTE)
        self.assertEqual(found["project"], "orders")
        self.assertEqual(found["confirmed"], ["orders.schema", "orders.report"])
        self.assertEqual(found["budgets"], {"orders.schema": ISSUE_USD, "orders.report": 5.0})
        self.assertEqual(found["max_parallel"], 2)
        for task, budget in (("schema", ISSUE_USD), ("report", 5.0)):
            (decision,) = self.record()["tasks"][task]["decisions"]
            self.assertEqual((decision["kind"], decision["confirmed_by"]), ("confirm", "human"))
            self.assertEqual((decision["note"], decision["budget_usd"]), (NOTE, budget))
            self.assertEqual(decision["max_parallel"], 2)
        self.assertEqual(self.states(), {"orders.schema": "ready", "orders.report": "confirmed"})
        self.assertIn("no draft", self.refused("task", "confirm", "--note", NOTE))

    def test_the_tasks_named_are_confirmed_or_none_is(self):
        self.assertIn(
            "no such task: orders.gone",
            self.refused("task", "confirm", "orders.schema", "orders.gone", "--note", NOTE),
        )
        found = self.ok("task", "confirm", "orders.report", "--note", NOTE)
        self.assertEqual(found["confirmed"], ["orders.report"])
        self.assertEqual(self.states()["orders.schema"], "draft")
        for argv in (
            ["schema"],
            ["orders.schema", "other.x"],
            ["orders.a.b"],
            ["orders.schema", "--project", "x"],
        ):
            with self.subTest(argv=argv):
                self.refused("task", "confirm", *argv, "--note", NOTE)

    def test_an_accepted_task_is_not_confirmed_again(self):
        self.accept("schema")
        self.assertIn("accepted already", self.refused("task", "confirm", "orders.schema", "--note", NOTE))

    def test_the_note_is_one_line_with_no_secret(self):
        self.refused("task", "confirm")
        self.refused("task", "confirm", "--note", "")
        self.refused("task", "confirm", "--note", "Yes.\nAnd more.")
        self.refused("task", "confirm", "--note", "Yes, with ghp_" + "a1B2" * 9)

    def test_a_live_run_or_a_roles_environment_refuses_it(self):
        container = os.path.join(self.project, ".ai")
        with home_state.holding_live(self.store, "design", "w", self.project, container):
            self.assertIn("a role run is live", self.refused("task", "confirm", "--note", NOTE))
        self.set_env("DEV_ORCHESTRA2_DELEGATED", "1")
        self.assertIn("launched role", self.refused("task", "confirm", "--note", NOTE))

    def test_busy_lock_exits_2_and_writes_nothing(self):
        with project_store.locked(project_store.locate(self.project), "orders"):
            self.assertIn("another command", self.refused("task", "confirm", "--note", NOTE))
            self.assertIn("another command", self.refused_save(changed("The billing.", "Nothing.")))

    def test_an_edited_decision_refuses_every_command(self):
        self.ok("task", "confirm", "--note", NOTE)
        path = os.path.join(self.projects, "orders", "project.json")
        data = self.record()
        data["tasks"]["schema"]["decisions"][0]["budget_usd"] = 99
        ws.write_json(path, data)
        self.assertIn("was edited", self.refused("project", "show"))
        self.assertIn("was edited", self.refused("task", "confirm", "orders.schema", "--note", NOTE))
        self.assertIn("was edited", self.refused_save(DEFINITION))


class TestShow(ProjectCase):
    def test_what_it_says(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        found = self.ok("project", "show", "orders")
        self.assertEqual((found["project"], found["ready"]), ("orders", ["orders.schema"]))
        self.assertEqual((found["counts"]["ready"], found["counts"]["confirmed"]), (1, 1))
        self.assertEqual(found["target_usd"], metrics.TARGET_USD)
        self.assertEqual(found["tasks"][1]["waiting_for"], ["orders.schema"])
        code, out, _err = run_cli("project", "show")
        self.assertEqual(code, 0)
        self.assertIn("ready: orders.schema", out)
        self.assertIn("waits for orders.schema", out)

    def budgets(self) -> List[Any]:
        tasks = self.ok("project", "show")["tasks"]
        return [(task["budget_usd"], task["budget_proposed"]) for task in tasks]

    def test_a_drafts_budget_is_the_one_confirming_would_fix(self):
        self.save()
        self.assertEqual(self.budgets(), [(ISSUE_USD, True), (5.0, True)])
        self.assertIn("budget %s (proposed)" % ws.fmt_usd(5.0), run_cli("project", "show")[1])
        self.ok("task", "confirm", "--note", NOTE)
        self.assertEqual(self.budgets(), [(ISSUE_USD, False), (5.0, False)])
        self.assertNotIn("(proposed)", run_cli("project", "show")[1])

    def test_an_accepted_or_rejected_task_keeps_its_confirmed_budget(self):
        self.save()
        self.ok("task", "confirm", "--note", NOTE)
        self.accept("schema")
        self.update(lambda p: project_store.add_decision(p, self.store, "report", "reject", NOTE))
        self.assertEqual(self.states(), {"orders.schema": "accepted", "orders.report": "rejected"})
        self.assertEqual(self.budgets(), [(ISSUE_USD, False), (5.0, False)])

    def test_nothing_reads_as_measured(self):
        self.save()
        found = self.ok("project", "show")
        self.assertIsNone(found["cost"])
        self.assertEqual([task["cost"] for task in found["tasks"]], [None, None])
        self.assertEqual(found["counts"]["merged"], 0)
        self.assertIn("cost: nothing measured yet", run_cli("project", "show")[1])

    @unittest.skipUnless(has_git(), "git is required")
    def test_show_from_any_worktree(self):
        self.write("a.txt", "x\n")
        self.git("add", "a.txt")
        self.git("commit", "-qm", "init")
        linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", linked)
        self.save()
        here = self.ok("project", "show")
        os.chdir(linked)
        self.assertEqual(self.ok("project", "show"), here)
        self.ok("task", "confirm", "--note", NOTE)
        self.assertFalse(os.path.exists(os.path.join(linked, ".ai", "projects")))
        os.chdir(self.project)
        self.assertEqual(self.ok("project", "show")["ready"], ["orders.schema"])

    def test_show_writes_no_project_record(self):
        self.save()
        self.start_task()
        before = snapshot(self.projects)
        with project_store.locked(project_store.locate(self.project), "orders"):
            self.assertEqual(self.states()["orders.schema"], "running")
        self.assertEqual(snapshot(self.projects), before)

    def test_which_project_is_meant(self):
        self.assertIn("there is no Project here", self.refused("project", "show"))
        self.save()
        self.save(changed("id: orders", "id: second"))
        self.assertIn("orders, second", self.refused("project", "show"))
        self.assertIn("there is no project third", self.refused("project", "show", "third"))
        home_state.add_worktree(self.store, self.project, "second", "schema", "w", "b")
        self.assertEqual(self.ok("project", "show")["project"], "second")

    def test_recorded_text_cannot_reach_the_terminal_raw(self):
        self.save()
        self.start_task(root="/x\x1b[31m")
        left = {"id": "L1", "text": "red \x1b[31m text", "at": None, "done_at": None}
        self.update(lambda p: p.record["tasks"]["schema"]["left"].append(left))
        self.update(lambda p: p.record["tasks"]["schema"]["prs"].append("https://x/\x1b[31m1"))
        code, out, err = run_cli("project", "show")
        self.assertEqual(code, 0, err)
        self.assertIn("L1", out)
        self.assertNotIn("\x1b", out + err)
        # The values as a reader of the JSON gets them: the text itself always escapes a control.
        task = self.ok("project", "show")["tasks"][0]
        for value in (task["worktree"], task["left"][0]["text"], task["prs"][0]):
            self.assertIn("[31m", value)
            self.assertNotIn("\x1b", value)


class TestBesideAWorkflow(ProjectCase):
    def test_project_scope_commands_leave_next_json_alone(self):
        """Run from a task that has nothing to do with the Project, they change none of its records."""
        self.start()
        directory = self.workspace().dir
        before = snapshot(directory)
        self.assertIn("next.json", before)
        self.save()
        self.ok("project", "show")
        self.ok("task", "confirm", "--note", NOTE)
        self.save(changed("The billing.", "Nothing."))
        self.refused("task", "confirm", "orders.gone", "--note", NOTE)
        self.ok("task", "update", "orders.schema", "--left", "later")
        self.refused("task", "update", "orders.schema")
        self.ok("task", "reject", "orders.schema", "--note", NOTE)
        self.refused("task", "reject", "orders.schema", "--note", NOTE)
        self.assertEqual(snapshot(directory), before)

    def test_a_scope_stop_refuses_them_all(self):
        self.save()
        home_state.record_stop(self.store, "ref", "w", ["refs/heads/main"])
        before = snapshot(self.projects)
        path = self.definition()
        for argv in (
            ["project", "save", "--file", path],
            ["project", "show"],
            ["task", "confirm", "--note", NOTE],
            ["task", "accept", "--note", NOTE],
            ["task", "update", "orders.schema", "--left", "later"],
            ["task", "reject", "orders.schema", "--note", NOTE],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(run_cli(*argv)[0], 10)
        self.assertEqual(snapshot(self.projects), before)
        self.assertEqual(present(home_state.read_stop(self.store))["kind"], "ref")


if __name__ == "__main__":
    unittest.main()
