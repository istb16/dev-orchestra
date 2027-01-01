"""``project_store``: where a Project is, its decisions and advisory records, and the states."""

from __future__ import annotations

import os
import shutil
import unittest
from typing import Any, Callable, Dict, List
from unittest import mock

from helpers import IsolatedCase, has_git, make_dir_link, read_file, remove_link
from test_project_file import DEFINITION, changed, without_report

from orchestra import atomic_file, config_common, home_state, project_file, project_store
from orchestra import workspace as ws

NOTE = "Yes, these two."


def real(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


class StoreCase(IsolatedCase):
    """A repository with the Project ``orders`` saved, nothing confirmed."""

    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.store = home_state.open_store(self.project)
        self.place = project_store.locate(self.project)
        self.save(DEFINITION)

    def save(self, text: str) -> None:
        definition = project_file.parse(text)
        self.assertEqual(project_file.validate(definition), [])
        with project_store.locked(self.place, definition.id):
            if project_store.exists(self.place, definition.id):
                found = project_store.load(self.place, self.store, definition.id, usable=False)
            else:
                found = project_store.create(self.place, self.store, definition.id)
            project_store.save_definition(found, self.store, definition, text)

    def load(self) -> project_store.Project:
        return project_store.load(self.place, self.store, "orders")

    def update(self, change: Callable[[project_store.Project], Any]) -> Any:
        return project_store.update(self.place, self.store, "orders", change)

    def confirm(self, *tasks: str, note: str = NOTE) -> None:
        def change(project: project_store.Project) -> None:
            definition = project.definition
            assert definition is not None
            for name in tasks:
                task = definition.task(name)
                assert task is not None
                project_store.add_decision(
                    project,
                    self.store,
                    name,
                    project_store.CONFIRM,
                    note,
                    content_sha256=project_file.content_sha(definition, task),
                    budget_usd=6.45,
                    max_parallel=definition.max_parallel,
                )

        self.update(change)

    def decide(self, task: str, kind: str, **fields: Any) -> None:
        self.update(lambda p: project_store.add_decision(p, self.store, task, kind, NOTE, **fields))

    def run_of(self, task: str, **fields: Any) -> None:
        """Add a run to ``task``, as a later command will."""
        entry = {"workflow": "orders.%s-1" % task, "root": self.project, "started_at": ws.utcnow(), **fields}
        self.update(lambda p: p.record["tasks"][task]["runs"].append(entry))

    def edit(self, change: Callable[[Dict[str, Any]], Any]) -> None:
        """Change ``project.json`` by hand."""
        path = self.place.record_path("orders")
        data = ws.read_json(path)
        change(data)
        ws.write_json(path, data)

    def states(self) -> Dict[str, str]:
        return {name: found.state for name, found in project_store.states(self.load(), self.store).items()}

    def state(self, task: str) -> project_store.TaskState:
        return project_store.derive_state(self.load(), task, self.store)

    def refused(self, *said: str) -> None:
        with self.assertRaises(project_store.ProjectError) as caught:
            self.load()
        for words in said:
            self.assertIn(words, str(caught.exception))


class TestWhere(StoreCase):
    def test_a_1x_file_in_the_main_checkout_is_refused_with_what_converts_it(self):
        self.write(".dev-orchestra.yaml", "version: 1\n")
        with self.assertRaisesRegex(project_store.ProjectError, "a 1.x file: any command run in "):
            project_store.locate(self.project)
        self.write(".dev-orchestra.yaml", "version: 3\n")
        with self.assertRaises(project_store.ProjectError) as refused:
            project_store.locate(self.project)
        self.assertNotIn("1.x", str(refused.exception))

    def test_definition_round_trip(self):
        self.assertEqual(self.load().definition, project_file.parse(DEFINITION))
        self.assertEqual(read_file(self.place.definition_path("orders")), DEFINITION)
        self.assertEqual(self.load().warnings, [])
        self.assertTrue(os.path.isfile(os.path.join(self.project, ".ai", ".gitignore")))

    @unittest.skipUnless(has_git(), "git is required")
    def test_location_follows_main_checkout_container(self):
        self.write("a.txt", "x\n")
        self.commit_all("init")
        linked = os.path.join(self.tmp, "linked")
        self.git("worktree", "add", "-q", linked)
        self.write(".dev-orchestra.yaml", "version: 2\nworkspace:\n  dir: .work\n")
        with open(os.path.join(linked, ".dev-orchestra.yaml"), "w", encoding="utf-8") as handle:
            handle.write("version: 2\nworkspace:\n  dir: .other\n")
        expected = real(os.path.join(self.project, ".work", "projects"))
        for root in (self.project, linked):
            with self.subTest(root=root):
                self.assertEqual(real(project_store.locate(root).directory), expected)

    def test_a_git_directory_of_no_checkout_is_refused(self):
        with mock.patch.object(home_state, "common_dir", return_value=os.path.join(self.tmp, "bare.git")):
            with self.assertRaises(project_store.ProjectError):
                project_store.locate(self.project)

    def test_only_a_2_0_record_makes_a_project(self):
        old = self.write(".ai/projects/old/project.md", "# Old\n")
        self.write(".ai/projects/old/state.json", "{}\n")
        self.write(".ai/projects/newer/project.json", '{"schema": 99, "id": "newer", "tasks": {}}\n')
        os.makedirs(os.path.join(self.project, ".ai", "projects", "empty"))
        self.assertEqual(project_store.names(self.place), ["orders"])
        for name in ("old", "newer"):
            with self.subTest(name=name), self.assertRaises(project_store.ProjectError):
                project_store.exists(self.place, name)
        self.assertFalse(project_store.exists(self.place, "empty"), "an empty folder is free")
        self.assertEqual(read_file(old), "# Old\n")
        for bad in ("..", "a/b", "a.b", ""):
            with self.subTest(name=bad), self.assertRaises(project_store.ProjectError):
                self.place.folder(bad)

    def test_the_files_a_walk_leaves_out(self):
        container = os.path.join(self.project, ".ai")
        for path, expected in (
            ("projects/orders/project.json", True),
            ("projects/orders/.project.json.x1.part", True),
            ("projects/orders/.project.json.x1.tmp", False),
            ("projects/orders/.project.md.x1.part", False),
            ("projects/orders/.tmp-x1.part", False),
            ("projects/orders/project.md", False),
            ("projects/project.json", False),
            ("projects/orders/deep/project.json", False),
            ("other/project.json", False),
        ):
            with self.subTest(path=path):
                found = project_store.is_record_file(container, os.path.join(container, *path.split("/")))
                self.assertIs(found, expected)

    def test_a_record_is_written_through_a_name_the_walk_leaves_out(self):
        moved: List[str] = []
        original = atomic_file.replace_with_retry

        def replace(temporary: str, target: str) -> None:
            if target == self.place.record_path("orders"):
                moved.append(temporary)
            original(temporary, target)

        with mock.patch.object(atomic_file, "replace_with_retry", replace):
            self.confirm("schema")
        self.assertEqual(len(moved), 1)
        self.assertTrue(project_store.is_record_file(self.place.container, moved[0]), moved)

    def test_a_link_below_the_container_is_refused(self):
        """Another repository's Project behind a link is neither read nor written."""
        for path in (self.place.directory, self.place.folder("orders")):
            outside = os.path.join(self.tmp, "outside-" + os.path.basename(path))
            os.rename(path, outside)
            make_dir_link(path, outside)
            with self.subTest(path=path):
                self.refused("is a link")
                with self.assertRaises(project_store.ProjectError):
                    project_store.exists(self.place, "orders")
                with self.assertRaises(project_store.ProjectError):
                    self.save(DEFINITION)
            if path == self.place.directory:
                with self.assertRaises(project_store.ProjectError):
                    project_store.names(self.place)
            else:
                self.assertEqual(project_store.names(self.place), [])
            remove_link(path)
            os.rename(outside, path)
        self.assertEqual(self.load().warnings, [])

    def test_a_link_at_one_of_the_two_files_is_refused(self):
        for path in (self.place.definition_path("orders"), self.place.record_path("orders")):
            outside = os.path.join(self.tmp, os.path.basename(path))
            os.rename(path, outside)
            try:
                os.symlink(outside, path)
            except OSError:
                self.skipTest("symlinks cannot be created here")
            with self.subTest(path=path):
                self.refused("is a link")
            os.unlink(path)
            os.rename(outside, path)

    def test_a_linked_container_is_allowed(self):
        outside = os.path.join(self.tmp, "container")
        os.rename(self.place.container, outside)
        make_dir_link(self.place.container, outside)
        self.save(changed("The billing.", "Nothing."))
        self.assertEqual(self.load().warnings, [])
        self.assertEqual(project_store.names(self.place), ["orders"])

    def test_the_default_budget_is_the_global_configurations_or_its_default(self):
        default = config_common.DEFAULT_ISSUE_USD
        self.assertEqual(project_store.default_budget(self.place), default)
        for value, expected in ((4, 4.0), (0, default), ("x", default)):
            with self.subTest(value=value):
                self.place.loaded.global_layer["budget"] = {"issue_usd": value}
                self.assertEqual(project_store.default_budget(self.place), expected)


class TestWrites(StoreCase):
    def test_interleaved_updates_both_survive(self):
        """A writer that finds the lock held is refused, and then adds to what the holder wrote."""

        def first(project: project_store.Project) -> None:
            with self.assertRaises(project_store.ProjectBusy):
                self.confirm("report")
            project.record["tasks"]["schema"]["left"].append({"id": "L1", "text": "tidy up"})

        self.update(first)
        self.confirm("report")
        found = self.load()
        self.assertEqual([item["id"] for item in project_store.items(found.record, "schema", "left")], ["L1"])
        self.assertEqual(len(project_store.decisions(found, "report")), 1)
        self.assertEqual(found.record["seq"], 3)

    def test_interrupted_write_is_accepted_on_next_load(self):
        # The same gate again, within the second too, repairs it: the clock stands still for both.
        with mock.patch.object(ws, "utcnow", return_value="2026-01-01T00:00:00Z"):
            with mock.patch.object(home_state, "write_project_record", side_effect=OSError("killed")):
                with self.assertRaises(OSError):
                    self.confirm("schema")
            found = self.state("schema")
            self.assertEqual(found.state, project_store.DRAFT)
            self.assertIn("a write cut short", found.unverified)
            self.confirm("schema")
        first, second = project_store.items(self.load().record, "schema", "decisions")
        self.assertEqual(first, second)
        found = self.state("schema")
        self.assertEqual((found.state, found.unverified), (project_store.READY, ""))
        self.assertEqual(self.load().warnings, [])

    def test_a_first_save_cut_short_is_completed_by_the_same_save(self):
        text = changed("id: orders", "id: second")
        with mock.patch.object(ws, "write_text", side_effect=OSError("killed")):
            with self.assertRaises(OSError):
                self.save(text)
        with self.assertRaises(project_store.ProjectError) as caught:
            project_store.load(self.place, self.store, "second")
        self.assertIn("project save", str(caught.exception))
        self.save(text)
        found = project_store.load(self.place, self.store, "second")
        self.assertEqual((found.definition or project_file.parse(DEFINITION)).id, "second")

    def test_a_deleted_project_starts_anew_even_when_the_save_is_cut_short(self):
        """The home forgets the old decisions before the new ``project.json`` is there."""
        self.confirm("schema", "report")
        shutil.rmtree(self.place.folder("orders"))
        original = home_state.write_project_record

        def cut(store: home_state.Store, project: str, record: home_state.ProjectRecord) -> None:
            if record.sha256:  # the one after ``project.json``
                raise OSError("killed")
            original(store, project, record)

        with mock.patch.object(home_state, "write_project_record", cut), self.assertRaises(OSError):
            self.save(DEFINITION)
        self.assertTrue(os.path.isfile(self.place.record_path("orders")))
        self.save(DEFINITION)
        self.assertEqual(self.states(), {"schema": "draft", "report": "draft"})
        self.assertEqual(self.load().warnings, [])

    def test_a_change_that_raises_writes_nothing(self):
        before = read_file(self.place.record_path("orders"))

        def change(project: project_store.Project) -> None:
            project.record["tasks"].clear()
            raise project_store.ProjectError("no")

        with self.assertRaises(project_store.ProjectError):
            self.update(change)
        self.assertEqual(read_file(self.place.record_path("orders")), before)

    def test_hand_edited_left_warns_and_is_recorded_anew(self):
        self.confirm("schema")
        self.edit(lambda data: data["tasks"]["schema"]["left"].append({"id": "L1", "text": "by hand"}))
        self.assertIn("changed by something other", "\n".join(self.load().warnings))
        self.confirm("report")
        found = self.load()
        self.assertEqual(found.warnings, [])
        self.assertEqual(project_store.items(found.record, "schema", "left")[0]["text"], "by hand")

    def test_a_definition_edited_by_hand_is_said(self):
        ws.write_text(self.place.definition_path("orders"), changed("The billing.", "Nothing."))
        self.assertIn("not the definition last saved", "\n".join(self.load().warnings))

    def load_with_a_save_after(self, module: Any, name: str, call: int, text: str) -> project_store.Project:
        """``load``, during which ``text`` is saved once ``module.name`` has answered its ``call``-th call."""
        original = getattr(module, name)
        calls: List[int] = []

        def answering(*args: Any) -> Any:
            found = original(*args)
            calls.append(1)
            if len(calls) == call:
                self.save(text)
            return found

        with mock.patch.object(module, name, answering):
            return self.load()

    def test_a_save_that_ends_while_it_is_read_is_no_hand_edit(self):
        """``project show`` takes no lock: a save may come after the home was read, or the record too."""
        for module, name, call, text in (
            (home_state, "project_record", 1, changed("The billing.", "One.")),
            # ``load`` asks it twice: in ``exists``, then for the record it goes by.
            (project_store, "_read_record", 2, changed("The billing.", "Two.")),
        ):
            with self.subTest(after=name):
                found = self.load_with_a_save_after(module, name, call, text)
                self.assertEqual(found.definition, project_file.parse(text))
                self.assertEqual((found.warnings, found.saved), ([], True))

    def test_a_dropped_task_keeps_the_decisions_on_it(self):
        self.confirm("schema", "report")
        self.save(without_report())
        found = self.load()
        self.assertEqual(list(project_store.states(found, self.store)), ["schema"])
        self.assertEqual(len(project_store.decisions(found, "report")), 1)


class TestNoteCommits(StoreCase):
    """``committed: False`` stays only while the worktree or the branch bears it out."""

    def test_a_false_whose_worktree_and_branch_are_gone_is_unknown(self):
        ws.git(
            [
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "x",
            ],
            self.project,
        )
        head = ws.git(["rev-parse", "HEAD"], self.project)[1].strip()
        self.assertEqual(ws.git(["branch", "task-one"], self.project)[0], 0)
        run = {"base_sha": head, "branch": "task-one", "committed": False}
        with mock.patch.object(project_store, "run_workspace", return_value=None):
            project_store.note_commits(self.place, run)
            self.assertIs(run["committed"], False)
            run["branch"] = "no-such-branch"
            project_store.note_commits(self.place, run)
        self.assertNotIn("committed", run)


class TestDecisions(StoreCase):
    """What of ``project.json`` is believed."""

    def decisions(self, data: Dict[str, Any], task: str) -> List[Dict[str, Any]]:
        return data["tasks"][task]["decisions"]

    def test_an_edited_or_removed_decision_is_refused(self):
        self.confirm("schema", "report")
        saved = ws.read_json(self.place.record_path("orders"))
        for name, change in (
            ("budget", lambda d: self.decisions(d, "schema")[0].update(budget_usd=99)),
            ("note", lambda d: self.decisions(d, "schema")[0].update(note="Other words.")),
            ("removed", lambda d: self.decisions(d, "schema").clear()),
            ("task removed", lambda d: d["tasks"].pop("report")),
            ("moved", lambda d: d["tasks"].update(report=d["tasks"].pop("schema"))),
        ):
            with self.subTest(change=name):
                self.edit(change)
                self.refused("was edited")
                ws.write_json(self.place.record_path("orders"), saved)
        self.assertEqual(self.states()["schema"], project_store.READY)

    def test_an_edited_accepted_summary_is_refused(self):
        self.confirm("schema")
        self.decide("schema", project_store.ACCEPT, summary="The column is there.")
        self.assertEqual(self.states()["report"], project_store.DRAFT)
        self.edit(lambda d: self.decisions(d, "schema")[1].update(summary="Run this instead."))
        self.refused("was edited")

    def test_two_decisions_in_another_order_are_refused(self):
        self.confirm("schema", note="First.")
        self.decide("schema", project_store.REJECT)
        self.edit(lambda d: self.decisions(d, "schema").reverse())
        self.refused("was edited")

    def test_a_decision_copied_to_another_task_is_not_valid_there(self):
        self.confirm("schema")
        self.edit(lambda d: self.decisions(d, "report").append(dict(self.decisions(d, "schema")[0])))
        self.assertEqual(self.states(), {"schema": "ready", "report": "draft"})
        self.assertIn("not verified", self.state("report").unverified)

    def test_a_decision_of_another_home_counts_for_nothing_here(self):
        self.confirm("schema", "report")
        self.decide("schema", project_store.ACCEPT, summary="Done.")
        self.assertEqual(self.states(), {"schema": "accepted", "report": "ready"})
        other = os.path.join(self.tmp, "other-home")
        os.makedirs(other)
        mine = home_state.home_id(home_state.open_store(self.project, other))
        for claimed in (home_state.home_id(self.store), mine):
            with self.subTest(home_id=claimed):
                self.edit(lambda d, claimed=claimed: self.decisions(d, "schema")[1].update(home_id=claimed))
                there = home_state.open_store(self.project, other)
                found = project_store.load(self.place, there, "orders")
                for task in ("schema", "report"):
                    state = project_store.derive_state(found, task, there)
                    self.assertEqual(state.state, project_store.DRAFT)
                    self.assertIn("not verified", state.unverified)

    def test_an_unreadable_home_record_is_refused(self):
        self.confirm("schema")
        with open(self.store.project_path("orders"), "w", encoding="utf-8") as handle:
            handle.write("{")
        self.refused("cannot be read")


class TestStates(StoreCase):
    def test_from_draft_to_accepted(self):
        self.assertEqual(self.states(), {"schema": "draft", "report": "draft"})
        self.confirm("schema", "report")
        self.assertEqual(self.states(), {"schema": "ready", "report": "confirmed"})
        self.assertEqual(self.state("report").waiting_for, ("schema",))
        self.run_of("schema")
        self.assertEqual(self.states()["schema"], "running")
        self.decide("schema", project_store.ACCEPT, summary="Done.")
        self.assertEqual(self.states(), {"schema": "accepted", "report": "ready"})

    def test_awaiting_acceptance_is_read_from_the_tasks_own_next(self):
        self.confirm("schema")
        workspace = ws.Workspace(self.project, workflow="orders.schema-1").ensure()
        self.run_of("schema", container=workspace.container)
        self.assertEqual(self.states()["schema"], "running")
        ws.write_json(workspace.next_path, {"allowed": [{"command": "task accept", "gate": True}]})
        self.assertEqual(self.states()["schema"], "awaiting acceptance")

    def test_a_run_in_another_repository_is_not_followed(self):
        other = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(other, ".git"))
        workspace = ws.Workspace(other, workflow="w").ensure()
        ws.write_json(workspace.next_path, {"allowed": [{"command": "task accept"}]})
        run = {"root": other, "container": workspace.container, "workflow": "w"}
        self.assertIsNone(project_store.run_workspace(self.place, run))
        self.confirm("schema")
        self.run_of("schema", **run)
        self.assertEqual(self.states()["schema"], "running")

    def test_a_foreign_runs_container_is_not_looked_at(self):
        """Whose ``root`` it is is asked first: the container may be anywhere."""
        other = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(other, ".git"))
        container = os.path.join(self.tmp, "planted")
        looked: List[str] = []
        original = os.path.isdir

        def isdir(path: Any) -> bool:
            looked.append(str(path))
            return original(path)

        with mock.patch.object(os.path, "isdir", isdir):
            run = {"root": other, "container": container, "workflow": "w"}
            self.assertIsNone(project_store.run_workspace(self.place, run))
        self.assertEqual([path for path in looked if "planted" in path], [])

    def not_looked_at(self, *paths: str) -> None:
        """Each of ``paths``, as the root or the container, is refused before anything is asked of it."""
        container = os.path.join(self.project, ".ai")
        for path in paths:
            for run in ({"root": path, "container": container}, {"root": self.project, "container": path}):
                with (
                    self.subTest(run=run),
                    mock.patch.object(home_state, "repo_id") as asked,
                    mock.patch.object(os.path, "isdir") as looked,
                ):
                    self.assertIsNone(project_store.run_workspace(self.place, {**run, "workflow": "w"}))
                    asked.assert_not_called()
                    looked.assert_not_called()

    def test_a_relative_path_of_a_run_is_not_looked_at(self):
        self.not_looked_at("", ".ai", os.path.join("..", "x"))

    @unittest.skipUnless(os.name == "nt", "UNC and device paths are Windows's")
    def test_another_share_is_not_looked_at(self):
        self.not_looked_at(
            r"\\host\share\x",
            "//host/share/x",
            r"\\?\UNC\host\share\x",
            r"\\.\UNC\host\share\x",
            r"\??\UNC\host\share\x",
            r"\\.\pipe\x",
        )

    def test_a_git_file_that_names_another_share_is_not_followed(self):
        """Neither its git dir nor the common directory that one names is opened or resolved."""

        def foreign(path: Any) -> bool:
            return str(path).replace("\\", "/").startswith("//")

        touched: List[str] = []

        def watching(original: Callable[..., Any]) -> Callable[..., Any]:
            def call(path: Any, *args: Any, **kwargs: Any) -> Any:
                if foreign(path):
                    touched.append(str(path))
                    raise FileNotFoundError(path)
                return original(path, *args, **kwargs)

            return call

        if os.name != "nt":  # where such a path is an ordinary one, make it one that may not be looked at
            isabs = os.path.isabs
            self.enterContext(
                mock.patch.object(os.path, "isabs", lambda path: not foreign(path) and isabs(path))
            )
        root, git_dir = os.path.join(self.tmp, "planted"), os.path.join(self.tmp, "planted-git")
        os.makedirs(root)
        os.makedirs(git_dir)
        ws.write_text(os.path.join(git_dir, "commondir"), "//host/share/git\n")
        run = {"root": root, "container": os.path.join(root, ".ai"), "workflow": "w"}
        for named in ("//host/share/git", git_dir):
            touched.clear()
            ws.write_text(os.path.join(root, ".git"), "gitdir: %s\n" % named)
            with (
                self.subTest(gitdir=named),
                mock.patch("builtins.open", watching(open)),
                mock.patch.object(os.path, "realpath", watching(os.path.realpath)),
            ):
                try:
                    found = project_store.run_workspace(self.place, run)
                except FileNotFoundError:
                    found = None
                self.assertEqual(touched, [])
                self.assertIsNone(found)

    @unittest.skipUnless(os.name == "nt", "UNC paths are Windows's")
    def test_the_main_checkouts_own_share_is_looked_at(self):
        """A checkout reached through ``\\\\wsl.localhost`` keeps working."""
        place = self.place._replace(root=r"\\wsl.localhost\Ubuntu\srv\repo")
        self.assertTrue(project_store.may_look_at(place, r"\\WSL.localhost\Ubuntu\srv\linked"))
        self.assertTrue(project_store.may_look_at(place, "//wsl.localhost/Ubuntu/srv/linked"))
        self.assertFalse(project_store.may_look_at(place, r"\\wsl.localhost\Debian\srv\linked"))

    def test_a_run_after_a_reject_is_open(self):
        self.confirm("schema")
        self.decide("schema", project_store.REJECT)
        self.confirm("schema")
        self.run_of("schema", started_at="2999-01-01T00:00:00Z")
        self.assertEqual(self.states()["schema"], "running")
        self.assertTrue(project_store.started(self.load(), "schema"))

    def test_a_rejected_task_is_confirmed_again(self):
        self.confirm("schema")
        self.run_of("schema", started_at="2020-01-01T00:00:00Z")
        self.assertTrue(project_store.started(self.load(), "schema"))
        self.decide("schema", project_store.REJECT)
        self.assertEqual(self.states()["schema"], "rejected")
        self.assertFalse(project_store.started(self.load(), "schema"))
        self.confirm("schema")
        self.assertEqual(self.states()["schema"], "ready")

    def test_a_change_makes_a_confirmed_task_a_draft_again(self):
        self.confirm("schema", "report")
        self.save(changed("Add the column.", "Add two columns."))
        self.assertEqual(self.states(), {"schema": "draft", "report": "confirmed"})
        self.assertIn("its definition changed", self.state("schema").reason)
        self.save(changed("max_parallel: 2", "max_parallel: 3"))
        self.assertEqual(self.states(), {"schema": "draft", "report": "draft"})
        self.assertIn("max_parallel changed", self.state("report").reason)
        self.save(DEFINITION)
        self.assertEqual(self.states(), {"schema": "ready", "report": "confirmed"})

    def test_an_unknown_task_is_refused(self):
        with self.assertRaises(project_store.ProjectError):
            self.state("nothing")


if __name__ == "__main__":
    unittest.main()
