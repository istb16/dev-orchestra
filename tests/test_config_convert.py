"""Turning a 1.x configuration file into 2.0's: the mapping, the two files, and when it happens."""

from __future__ import annotations

import json
import os
import stat
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from helpers import IsolatedCase, run_cli

from orchestra import config as config_mod
from orchestra import config_convert, config_paths, home_state, instructions, review_snapshot, worker
from orchestra import workspace as ws

PROJECT = ".dev-orchestra.yaml"
KEPT = ".dev-orchestra.1x.yaml"
SEAT = {"provider": "claude", "model": {"family": "opus"}}


class TestConvert(IsolatedCase):
    def converted(self, data: Dict[str, Any], scope: str = "global") -> config_convert.Converted:
        before = json.dumps(data)
        found = config_convert.convert(data, scope)
        self.assertEqual(json.dumps(data), before)
        self.assertEqual(config_convert._problems(found.data, scope), [])
        return found

    def test_each_old_name(self):
        table: Tuple[Tuple[Dict[str, Any], Dict[str, Any], str], ...] = (
            (
                {"review": {"max_review_iterations": 4}},
                {"review": {"code": {"max_iterations": 4}}},
                "review.max_review_iterations -> review.code.max_iterations",
            ),
            (
                {"optimization": {"level": " Quality"}},
                {"review": {"max_findings": 10}},
                "optimization.level:  Quality -> review.max_findings: 10",
            ),
            (
                {"optimization": {"level": "thorough"}},
                {"review": {"max_findings": 6}},
                "optimization.level: thorough -> review.max_findings: 6",
            ),
            (
                {"progress": {"updates": False}},
                {"progress": {"wait_seconds": 540}},
                "progress.updates: false -> progress.wait_seconds: 540",
            ),
            (
                {"design": {"require_approval": True}},
                {"gates": {"level": "B"}},
                "design.require_approval: true -> gates.level: B",
            ),
            (
                {"progress": {"interval_seconds": 900}},
                {"progress": {"wait_seconds": 570}},
                "progress.interval_seconds: 900 -> progress.wait_seconds: 570",
            ),
            (
                {"review": {"design": {"enabled": "auto"}}},
                {"review": {"design": {"enabled": True}}},
                "review.design.enabled: auto -> true",
            ),
            *(
                (
                    {block: {**SEAT, "options": {"args": ["--add-dir", "x"]}}},
                    {"roles": {role: {**SEAT, "options": {"args": ["--add-dir", "x"]}}}},
                    "%s -> roles.%s" % (block, role),
                )
                for block, role in config_convert.ROLE_BLOCKS
            ),
        )
        for old, new, line in table:
            with self.subTest(line=line):
                self.assertTrue(config_convert.is_old(old))
                found = self.converted(old)
                self.assertEqual(found.data, {"version": 2, **new})
                self.assertEqual((found.changed, found.dropped), ([line], []))

    def test_each_removed_key_is_left_out_with_its_reason(self):
        for key, why in config_convert.REMOVED_KEYS:
            with self.subTest(key=key):
                value: Any = {"provider": "claude"}
                for part in reversed(key.split(".")):
                    entries = part.endswith("[]")
                    value = {part.removesuffix("[]"): [{"id": "a", **SEAT, **value}] if entries else value}
                self.assertTrue(config_convert.is_old(value))
                found = self.converted(value)
                self.assertEqual(found.dropped, [(key.replace("[]", "[0]"), why)])
                self.assertEqual(config_convert.convert(found.data, "global").dropped, [])

    def test_an_approval_that_was_not_always_the_users_is_left_out(self):
        for value in ("auto", False):
            with self.subTest(value=value):
                found = self.converted({"design": {"require_approval": value}})
                self.assertEqual(found.data, {"version": 2})
                [(key, why)] = found.dropped
                self.assertEqual(key, "design.require_approval")
                self.assertIn("gates.level is C unless set", why)

    def test_a_project_files_approval_is_left_to_the_global_file(self):
        old = {"version": 1, "design": {"require_approval": True}}
        found = config_convert.convert(old, "project", config_convert.Below({"version": 2}, {"version": 1}))
        self.assertEqual(found.data, {"version": 2})
        self.assertIn("only the global file sets it", found.dropped[0][1])

    def test_of_two_spellings_one_wins(self):
        wins = "%s is set too, and wins"
        table: Tuple[Tuple[Dict[str, Any], Dict[str, Any], List[Tuple[str, str]]], ...] = (
            (
                {"review": {"max_review_iterations": 4, "code": {"max_iterations": 1}}},
                {"review": {"code": {"max_iterations": 1}}},
                [("review.max_review_iterations", wins % "review.code.max_iterations")],
            ),
            (
                {"optimization": {"level": "quality"}, "review": {"max_findings": 3}},
                {"review": {"max_findings": 3}},
                [("optimization.level", wins % "review.max_findings")],
            ),
            (
                {"progress": {"updates": False, "interval_seconds": 60}},
                {"progress": {"wait_seconds": 540}},
                [("progress.interval_seconds", wins % "progress.wait_seconds")],
            ),
            (
                {"orchestrator": {**SEAT, "options": {"tools": "all"}}, "roles": {"fix_checker": SEAT}},
                {"roles": {"fix_checker": SEAT}},
                [("orchestrator", wins % "roles.fix_checker")],
            ),
            (
                {"architect": SEAT, "roles": {"architect": None}},
                {"roles": {"architect": SEAT}},
                [],
            ),
        )
        for old, new, dropped in table:
            with self.subTest(old=old):
                found = self.converted(old)
                self.assertEqual(found.data, {"version": 2, **new})
                self.assertEqual(found.dropped, dropped)

    def test_what_the_checks_refuse_is_left_out_alone(self):
        reviewers = [
            {"id": "a", **SEAT, "tone": "kind"},
            {"id": "b", "provider": "nobody"},
            {"id": "c", "provider": "claude", "model": {"family": "opus", "effort": "bogus"}},
            "d",
        ]
        table: Tuple[Tuple[Dict[str, Any], Dict[str, Any], List[str]], ...] = (
            ({"reveiw": {"parallel": True}}, {}, ["reveiw"]),
            (
                {"review": {"timeout_seconds": 0, "parallel": False}},
                {"review": {"parallel": False}},
                ["review.timeout_seconds"],
            ),
            ({"roles": "claude", "implementer": SEAT}, {}, ["roles", "implementer"]),
            ({"review": 3, "optimization": {"level": "quality"}}, {}, ["review", "optimization.level"]),
            ({"implementer": {}, "architect": "opus"}, {}, ["roles.architect", "implementer"]),
            (
                {"implementer": {**SEAT, "options": {"sandbx": 1, "idle_timeout": 60}}},
                {"roles": {"implementer": {**SEAT, "options": {"idle_timeout": 60}}}},
                ["roles.implementer.options.sandbx"],
            ),
            (
                {"reviewers": reviewers},
                {
                    "reviewers": [
                        {"id": "a", **SEAT},
                        {"id": "c", "provider": "claude", "model": {"family": "opus"}},
                    ]
                },
                ["reviewers[0].tone", "reviewers[1]", "reviewers[2].model.effort", "reviewers[3]"],
            ),
            (
                {"tests": {"repositories": {"relative": {"guard": True}}}},
                {},
                ["tests.repositories[relative]"],
            ),
            ({"instructions": {"architect": {"file": "../x"}}}, {}, ["instructions.architect"]),
            (
                {
                    "architect": {
                        "provider": "nobody",
                        "model": {"family": "big"},
                        "options": {"args": ["--x"]},
                    },
                    "implementer": SEAT,
                },
                {"roles": {"implementer": SEAT}},
                ["roles.architect"],
            ),
        )
        for old, new, dropped in table:
            with self.subTest(old=old):
                found = self.converted({"version": 1, **old})
                self.assertEqual(found.data, {"version": 2, **new})
                self.assertEqual(sorted(key for key, _why in found.dropped), sorted(dropped), found.dropped)
                self.assertTrue(all(why for _key, why in found.dropped))

    def test_a_project_file_keeps_what_only_the_global_one_may_set_to_be_ignored_as_before(self):
        found = self.converted({"preset": "fast", "tests": {"guard": False}}, "project")
        self.assertEqual(found.data, {"version": 2, "tests": {"guard": False}})
        self.assertEqual(found.dropped, [("preset", "only the global file can name a preset for now")])

    def test_the_keys_keep_their_order(self):
        found = self.converted(
            {"language": {"reply": "ja"}, "review_fixer": SEAT, "gates": {"level": "B"}, "architect": SEAT}
        )
        self.assertEqual(list(found.data), ["version", "language", "roles", "gates"])
        self.assertEqual(list(found.data["roles"]), ["fixer", "architect"])

    def test_which_file_is_1x(self):
        for data, old in (
            ({"version": 1}, True),
            ({"version": 1, "language": {"reply": "ja"}}, True),
            ({"architect": None}, True),
            ({}, False),
            ({"language": {"reply": "ja"}}, False),
            ({"version": 2, "architect": SEAT}, False),
            ({"version": 3, "architect": SEAT}, False),
            ({"version": True}, False),
        ):
            with self.subTest(data=data):
                self.assertEqual(config_convert.is_old(data), old)


class TestFiles(IsolatedCase):
    OLD = (
        "# ours\nversion: 1\nreview:\n  max_review_iterations: 3\n"
        "design:\n  resume: true\nreveiw:\n  parallel: true\n"
    )
    SAID = (
        "  changed: review.max_review_iterations -> review.code.max_iterations\n"
        "  changed: version: 1 -> 2\n"
        "  not taken over: design.resume: each design run is a new session, given the plan and the findings\n"
        "  not taken over: reveiw: unknown key (did you mean review?)\n"
        "  not taken over: its comments\n"
    )

    def setUp(self) -> None:
        super().setUp()
        self.init_git_repo()
        self.global_file = config_mod.global_config_path()
        self.global_kept = os.path.join(os.path.dirname(self.global_file), "config.1x.yaml")
        self.path = os.path.join(self.project, PROJECT)
        self.kept = os.path.join(self.project, KEPT)

    def put(self, path: str, text: str) -> bytes:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(text.encode("utf-8"))
        return text.encode("utf-8")

    def read(self, path: str) -> Optional[bytes]:
        if not os.path.lexists(path):
            return None
        with open(path, "rb") as handle:
            return handle.read()

    def show(self, code: int = 0) -> str:
        found, out, err = run_cli("config", "show", "--json")
        self.assertEqual(found, code, out + err)
        if code == 0:
            json.loads(out)
        return err

    def untouched(self, original: bytes) -> None:
        self.assertEqual(self.read(self.path), original)
        self.assertEqual(config_paths.find_project_config(self.project), self.path)

    def test_the_project_file_is_rewritten_once(self):
        original = self.put(self.path, self.OLD)
        self.assertEqual(
            self.show(),
            "the project file was converted from 1.x's to 2.0's: %s\n"
            "  1.x cannot read it any more. The original is kept as .dev-orchestra.1x.yaml; "
            "put it back in its place to use 1.x\n%s" % (self.path, self.SAID),
        )
        self.assertEqual(self.read(self.kept), original)
        text = (self.read(self.path) or b"").decode("utf-8")
        for line in (
            "# Not taken over from 1.x: design.resume: each design run is a new session, given the plan",
            "# Not taken over from 1.x: reveiw: unknown key (did you mean review?)",
        ):
            self.assertIn(line, text)
        self.assertEqual(config_mod.strip_tool_header(text).splitlines()[0], "version: 2")
        self.assertEqual(
            config_mod.read_config_file(self.path), {"version": 2, "review": {"code": {"max_iterations": 3}}}
        )
        self.assertEqual(self.show(), "")
        self.assertEqual((self.read(self.path), self.read(self.kept)), (text.encode("utf-8"), original))
        # Its own notes do not stop `config set`, as a comment of the user's would.
        code, out, err = run_cli(
            "config", "set", "review.code.max_iterations", "2", "--scope", "project", "--note", "yes"
        )
        self.assertEqual(code, 0, out + err)
        kept = (self.read(self.path) or b"").decode("utf-8")
        self.assertEqual(config_mod.header_notes(kept), config_mod.header_notes(text))
        self.assertEqual(kept.count(config_mod.NOT_TAKEN_OVER), 2)

    def test_a_json_project_file_stays_json(self):
        path = os.path.join(self.project, ".dev-orchestra.json")
        original = self.put(path, '{"version": 1, "design": {"resume": true}}')
        self.show()
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"version": 2})
        self.assertEqual(self.read(os.path.join(self.project, ".dev-orchestra.1x.json")), original)

    def test_the_global_file_is_rewritten_where_it_is(self):
        original = self.put(self.global_file, self.OLD)
        err = self.show()
        self.assertTrue(
            err.startswith("the global file was converted from 1.x's to 2.0's: %s\n" % self.global_file), err
        )
        self.assertIn("The original is kept as config.1x.yaml", err)
        self.assertTrue(err.endswith(self.SAID), err)
        self.assertEqual(self.read(self.global_kept), original)
        written = self.read(self.global_file)
        self.assertEqual(config_mod.load(self.project).data["review"]["code"]["max_iterations"], 3)
        self.assertEqual(self.show(), "")
        self.assertEqual(self.read(self.global_file), written)

    def test_the_global_file_the_environment_names_is_rewritten(self):
        named = os.path.join(self.tmp, "mine.yaml")
        original = self.put(named, self.OLD)
        os.environ[config_paths.CONFIG_ENV] = named
        self.assertIn("the global file was converted", self.show())
        self.assertEqual(self.read(os.path.join(self.tmp, "mine.1x.yaml")), original)

    def test_a_global_file_outside_a_repository(self):
        self.put(self.global_file, self.OLD)
        outside = os.path.join(self.tmp, "outside")
        original = self.put(os.path.join(outside, PROJECT), self.OLD)
        os.chdir(outside)
        with mock.patch.object(config_convert, "err"):
            self.assertEqual(config_convert.before_load(outside), "")
        self.assertIsNotNone(self.read(self.global_kept))
        self.assertEqual(self.read(os.path.join(outside, PROJECT)), original)

    def test_a_2_0_global_file_is_left_as_it_is(self):
        written = self.put(self.global_file, "version: 2\n")
        self.assertEqual(self.show(), "")
        self.assertEqual(self.read(self.global_file), written)
        self.assertIsNone(self.read(self.global_kept))

    def test_a_global_original_already_kept_stops_the_command(self):
        original = self.put(self.global_file, self.OLD)
        self.put(self.global_kept, "version: 1\n")
        self.assertIn("which holds something else: move it away", self.show(code=2))
        self.assertEqual(self.read(self.global_file), original)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_linked_global_file_stays_a_link(self):
        target = os.path.join(self.tmp, "dotfiles.yaml")
        self.put(target, self.OLD)
        os.makedirs(os.path.dirname(self.global_file), exist_ok=True)
        os.symlink(target, self.global_file)
        self.assertIn("the global file was converted", self.show())
        self.assertTrue(os.path.islink(self.global_file))
        self.assertEqual(config_mod.read_config_file(target)["version"], 2)

    def test_an_empty_or_missing_file_triggers_nothing(self):
        for text in (None, "", "# nothing\n"):
            with self.subTest(text=text):
                if text is not None:
                    self.put(self.path, text)
                    self.put(self.global_file, text)
                self.assertEqual(self.show(), "")
                self.assertIsNone(self.read(self.kept))
                self.assertIsNone(self.read(self.global_kept))

    def test_an_original_already_kept(self):
        original = self.put(self.path, self.OLD)
        other = self.put(self.kept, "version: 1\n")
        err = self.show(code=2)
        self.assertIn("which holds something else: move it away", err)
        self.untouched(original)
        self.assertEqual(self.read(self.kept), other)
        self.put(self.kept, self.OLD)
        self.assertIn("was converted", self.show())

    def test_a_write_that_fails_leaves_the_original_alone(self):
        original = self.put(self.path, self.OLD)
        with mock.patch.object(config_mod, "write_config_text", side_effect=OSError("disk full")):
            self.assertIn("was not converted: disk full", self.show(code=2))
        self.untouched(original)
        self.assertIsNone(self.read(self.kept))

    def test_a_read_only_file_is_refused_with_nothing_left_beside_it(self):
        original = self.put(self.path, self.OLD)
        os.chmod(self.path, stat.S_IREAD)
        try:
            if os.access(self.path, os.W_OK):
                self.skipTest("this user writes to read-only files")
            before = sorted(os.listdir(self.project))
            self.assertIn("was not converted: it is read-only", self.show(code=2))
            self.untouched(original)
            self.assertEqual(sorted(os.listdir(self.project)), before)
        finally:
            os.chmod(self.path, stat.S_IREAD | stat.S_IWRITE)  # Windows removes no read-only file

    @unittest.skipIf(os.name == "nt", "a file has no such mode on Windows")
    def test_neither_global_file_is_more_open_than_the_original(self):
        self.put(self.global_file, self.OLD)
        os.chmod(self.global_file, 0o600)
        self.show()
        for path in (self.global_file, self.global_kept):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_a_project_file_is_converted_over_the_global_one(self):
        """What beat a project's old key in 1.x still does; what it beat there does not."""
        level, interval = "optimization:\n  level: quality\n", "progress:\n  interval_seconds: 60\n"
        for old, new, project, key, value in (
            ("review:\n  max_findings: 5\n", "", level, "review.max_findings", 5),
            ("optimization:\n  level: aggressive\n", "", level, "review.max_findings", 10),
            ("", "review:\n  max_findings: 5\n", level, "review.max_findings", 5),
            ("", "", level, "review.max_findings", 10),
            ("progress:\n  wait_seconds: 300\n", "", interval, "progress.wait_seconds", 300),
            ("progress:\n  updates: false\n", "", interval, "progress.wait_seconds", 540),
            (
                "progress:\n  updates: false\n",
                "",
                interval + "  updates: true\n",
                "progress.wait_seconds",
                60,
            ),
            ("progress:\n  interval_seconds: 90\n", "", interval, "progress.wait_seconds", 60),
            (
                "progress:\n  updates: false\n  interval_seconds: 90\n",
                "",
                "progress:\n  updates: true\n",
                "progress.wait_seconds",
                90,
            ),
            (
                "progress:\n  updates: false\n",
                "",
                "progress:\n  updates: true\n",
                "progress.wait_seconds",
                180,
            ),
        ):
            with self.subTest(old=old, new=new, project=project):
                for path in (self.global_file, self.global_kept, self.kept):
                    if os.path.exists(path):
                        os.remove(path)
                if old:
                    self.put(self.global_file, "version: 1\n" + old)
                if new:
                    self.put(self.global_file, "version: 2\n" + new)
                self.put(self.path, "version: 1\n" + project)
                err = self.show()
                self.assertEqual(config_mod.get_path(config_mod.load(self.project).data, key), value)
                lost = value in (5, 300, 540)
                self.assertEqual("in the global file, and wins" in err, lost, err)

    def test_a_roles_options_are_checked_with_the_provider_of_the_global_file(self):
        self.put(self.global_file, "version: 2\nroles:\n  architect:\n    provider: codex\n")
        self.put(self.path, "version: 1\narchitect:\n  options:\n    sandbox: read-only\n    tools: all\n")
        err = self.show()
        self.assertEqual(
            config_mod.read_config_file(self.path)["roles"],
            {"architect": {"options": {"sandbox": "read-only"}}},
        )
        self.assertIn("options.tools is not understood by the codex provider", err)

    def test_what_the_global_file_has_wrong_by_itself_drops_nothing_of_the_project_file(self):
        wrong = "review:\n  timeout_seconds: 0\n"
        self.put(self.global_file, "version: 2\n" + wrong)
        self.put(self.path, "version: 1\nlanguage:\n  reply: ja\n")
        self.show()
        self.assertEqual(config_mod.read_config_file(self.path), {"version": 2, "language": {"reply": "ja"}})
        os.remove(self.kept)
        self.put(self.path, "version: 1\n" + wrong)
        self.show()
        self.assertEqual(config_mod.read_config_file(self.path), {"version": 2})

    def test_a_global_file_that_cannot_be_read_stops_the_project_file(self):
        original = self.put(self.path, self.OLD)
        self.put(self.global_file, "version: [\n")
        self.assertIn("was not converted: %s: " % self.global_file, self.show(code=2))
        self.untouched(original)
        self.assertIsNone(self.read(self.kept))

    def test_a_link_is_not_followed(self):
        elsewhere = os.path.join(self.tmp, "elsewhere.yaml")
        original = self.put(elsewhere, self.OLD)
        try:
            os.symlink(elsewhere, self.path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("no link can be made here: %s" % exc)
        self.assertIn("is a link: make it a file", self.show(code=2))
        self.assertEqual(self.read(elsewhere), original)

    def test_nothing_changes_while_a_run_is_live(self):
        original = self.put(self.path, self.OLD)
        global_original = self.put(self.global_file, self.OLD)
        store = home_state.open_store(self.project)
        with home_state.holding_live(store, "implement", "w", self.project, self.project):
            err = self.show(code=2)
            self.assertIn("a run is live in this repository (implement, pid %d)" % os.getpid(), err)
            self.untouched(original)
            self.assertEqual(self.read(self.global_file), global_original)
        self.assertIn("the project file was converted", self.show())

    def test_nothing_changes_under_a_scope_stop(self):
        original = self.put(self.path, self.OLD)
        stop = mock.patch.object(home_state, "read_stop", return_value={"reason": "x"})
        with stop, mock.patch.object(config_convert, "err") as said:
            self.assertEqual(config_convert.before_load(self.project), "")
        self.assertIn("a scope stop is recorded", said.call_args[0][0])
        self.untouched(original)
        os.remove(self.path)
        original = self.put(self.global_file, self.OLD)
        with stop, mock.patch.object(config_convert, "err") as said:
            self.assertEqual(config_convert.before_load(self.project), "")
        self.assertIn("%s is a 1.x configuration file" % self.global_file, said.call_args[0][0])
        self.assertEqual(self.read(self.global_file), original)

    def test_the_lock_of_config_set_is_taken(self):
        original = self.put(self.path, self.OLD)
        lock = home_state.config_lock_path(home_state.open_store(self.project))
        with mock.patch.object(config_convert, "_LOCK_SECONDS", 0.1), ws.owned_lock(lock, timeout=5) as held:
            self.assertTrue(held.acquired)
            self.assertIn("another command is changing the configuration", self.show(code=2))
        self.untouched(original)

    def test_an_edit_saved_just_before_the_write_is_kept(self):
        self.put(self.path, self.OLD)
        edited = self.OLD + "# mine\n"
        write = config_mod.write_config_text

        def saved_first(path: str, text: str, **options: object) -> None:
            self.put(self.path, edited)
            write(path, text, **options)  # type: ignore[arg-type]

        with mock.patch.object(config_mod, "write_config_text", saved_first):
            self.assertIn("it changed meanwhile", self.show(code=2))
        self.assertIn(b"# mine", self.read(self.path) or b"")
        self.assertIsNone(self.read(self.kept))
        # Tried again, it converts what was saved.
        self.show()
        self.assertEqual(self.read(self.kept), edited.encode())

    def test_a_file_another_command_converted_meanwhile_is_left_as_it_is(self):
        self.put(self.path, self.OLD)
        taken = ws.owned_lock.__enter__

        def convert_first(lock: ws.owned_lock) -> ws.owned_lock:
            self.put(self.path, "version: 2\n")
            return taken(lock)

        with mock.patch.object(ws.owned_lock, "__enter__", convert_first):
            self.assertEqual(config_convert.before_load(self.project), "")
        self.assertEqual(self.read(self.path), b"version: 2\n")
        self.assertIsNone(self.read(self.kept))

    def test_workers_hooks_and_a_roles_own_process_convert_nothing(self):
        original = self.put(self.path, self.OLD)
        with mock.patch.object(worker, "main", return_value=0) as ran:
            run_cli("__worker", "x")
        ran.assert_called_once()
        for argv in (("hooks", "status"), ("--version",), ("--help",), ("config", "--help")):
            with self.subTest(argv=argv):
                run_cli(*argv)
                self.untouched(original)
        os.environ["DEV_ORCHESTRA_DELEGATED"] = "1"
        self.assertIn("version", self.show(code=2))
        self.untouched(original)

    def test_doctor_says_why_under_its_own_check(self):
        self.put(self.path, self.OLD)
        self.put(self.kept, "version: 1\n")
        code, out, _err = run_cli("doctor", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["checks"][0]["check"], "config")

    def test_a_committed_file_does_not_name_the_users_adapters(self):
        self.put(self.path, "version: 1\nimplementer:\n  provider: nobody\n")
        self.assertIn(self.config_home, self.show())
        self.assertNotIn(self.config_home.encode("utf-8"), self.read(self.path) or b"")

    def test_the_kept_original_counts_as_the_project_file_does(self):
        workspace = ws.Workspace(self.project, os.path.join(self.project, ".ai"), "w")
        watched = instructions.watched_paths(config_mod.load(self.project))
        for name in (PROJECT, KEPT, ".dev-orchestra.1x.json"):
            with self.subTest(name=name):
                self.assertTrue(review_snapshot.is_orchestrator_artifact(name, workspace))
                self.assertIn(name, watched)


if __name__ == "__main__":
    unittest.main()
