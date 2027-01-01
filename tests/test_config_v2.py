"""Config v2 core (T1 plan section 9, N12): the per-file version rule,
``roles.<role>``, its seats and their provenance, and the
2.0 view of a configuration (``config_v2.seats``)."""

from __future__ import annotations

import os
from typing import Any, Dict

import smoke_live
from helpers import IsolatedCase

from orchestra import claude_hooks, config_paths, config_policy, config_v2, roles, verified
from orchestra import config as config_mod


class V2Case(IsolatedCase):
    def write_global(self, data: Dict[str, Any]) -> str:
        path = config_mod.global_config_path()
        config_mod.write_config_file(path, data, "global")
        return path

    def write_project(self, data: Dict[str, Any]) -> str:
        path = os.path.join(self.project, ".dev-orchestra.yaml")
        config_mod.write_config_file(path, data, "project")
        return path

    def load(self, validate: bool = True) -> config_mod.LoadedConfig:
        return config_mod.load(self.project, validate_result=validate)

    def refusal(self, validate: bool = True) -> str:
        with self.assertRaises(config_mod.ConfigError) as caught:
            self.load(validate)
        return str(caught.exception)


class TestTheVersions(V2Case):
    def test_the_format_is_2(self):
        self.assertEqual(config_mod.CONFIG_VERSION, 2)
        for layer in ({"version": 2}, {}):
            with self.subTest(layer=layer):
                self.write_global({**layer, "review": {"parallel": False}})
                self.assertFalse(self.load().review_settings()["parallel"])

    def test_a_writer_stamps_a_file_that_says_no_version(self):
        for layer in ({}, {"review": {"parallel": False}}, {"version": 2}):
            with self.subTest(layer=layer):
                self.assertEqual(config_mod.finish_layer(dict(layer)), {**layer, "version": 2})

    def test_finish_layer_keeps_a_version_it_does_not_own(self):
        roles_block = {"architect": {"provider": "mock"}}
        for version in (0, 3, True, "1"):
            with self.subTest(version=version):
                layer = config_mod.finish_layer({"version": version, "roles": dict(roles_block)})
                self.assertIs(layer["version"], version)

    def test_another_version_is_refused_when_the_file_is_read(self):
        for version in (1, 3, "2"):
            for name, write in (("global", self.write_global), ("project", self.write_project)):
                with self.subTest(version=version, file=name):
                    self.write_global({"version": 2})
                    self.write_project({"version": 2})
                    path = write({"version": version})
                    for validate in (True, False):
                        said = "version in the %s file (%s) must be 2 (got %r)" % (name, path, version)
                        self.assertIn(said, self.refusal(validate))

    def test_a_bool_is_no_version(self):
        self.assertTrue(config_mod.layer_version_problems({"version": True}, "x"))


class TestTheRolesBlock(V2Case):
    def problems_of(self, roles_block: Any) -> str:
        self.write_global({"version": 2, "roles": roles_block})
        return self.refusal()

    def test_an_unknown_role(self):
        for name in ("bogus", "comparator"):
            with self.subTest(name=name):
                said = self.problems_of({name: {"provider": "claude"}})
                self.assertIn("roles.%s in the global file (" % name, said)
                self.assertIn("): unknown role %r (known: architect, " % name, said)

    def test_the_conductor(self):
        message = self.problems_of({"conductor": {"provider": "claude"}})
        self.assertIn("): role 'conductor' is never launched as a provider run", message)

    def test_an_unknown_provider(self):
        self.assertIn(
            "roles.architect: unknown provider 'nope'", self.problems_of({"architect": {"provider": "nope"}})
        )

    def test_an_entry_holds_provider_model_and_options(self):
        options = {"args": ["--add-dir", "x"]}
        self.write_global({"version": 2, "roles": {"architect": {"provider": "claude", "options": options}}})
        (seat,) = config_v2.seats(self.load()).of("architect")
        self.assertEqual(seat.options, options)
        message = self.problems_of({"architect": {"provider": "claude", "tools": "all"}})
        self.assertIn("roles.architect.tools in the global file (", message)

    def test_a_role_moved_to_another_provider_keeps_nothing_written_for_the_old_one(self):
        below = {
            "provider": "claude",
            "model": {"family": "opus"},
            "options": {"permission_mode": "plan"},
        }
        self.write_global({"version": 2, "roles": {"implementer": below}})
        for entry, model, options in (
            ({"provider": "codex"}, None, {}),
            ({"provider": "claude"}, "opus", below["options"]),
            ({"model": {"family": "sonnet"}}, "sonnet", below["options"]),
        ):
            with self.subTest(**entry):
                self.write_project({"version": 2, "roles": {"implementer": entry}})
                (seat,) = config_v2.seats(self.load(validate=False)).of("implementer")
                self.assertEqual(((seat.model or {}).get("family"), seat.options), (model, options))

    def test_the_model_is_checked(self):
        message = self.problems_of({"architect": {"provider": "claude", "model": {"version": "newest"}}})
        self.assertIn("roles.architect: model.version must be 'latest' or 'pinned'", message)

    def test_effort_is_checked_and_reaches_the_seat(self):
        for provider, said in (
            ("claude", "roles.architect: model.effort 'huge' is not a level the claude provider takes"),
            ("agy", "roles.architect: model.effort 'huge' cannot be set: the agy provider takes none"),
        ):
            with self.subTest(provider=provider):
                entry = {"provider": provider, "model": {"family": "default", "effort": "huge"}}
                self.assertIn(said, self.problems_of({"architect": entry}))
        model = {"family": "opus", "effort": "high"}
        self.write_global(
            {
                "version": 2,
                "roles": {"architect": {"provider": "claude", "model": model}},
                "reviewers": [{"id": "c1", "provider": "claude", "model": model}],
            }
        )
        view = config_v2.seats(self.load())
        self.assertEqual(view.of("architect")[0].model, {**model, "version": "latest"})
        self.assertEqual(view.of("code_reviewer")[0].model, model)

    def test_a_project_can_leave_the_global_effort_behind(self):
        """By a null, or by moving the role to another provider."""
        high = {"family": "opus", "effort": "high"}
        written = {"version": 2, "roles": {"architect": {"provider": "claude", "model": high}}}
        self.write_global(written)
        for entry, effort in (
            ({"provider": "agy", "model": {"family": "default"}}, None),
            ({"provider": "agy"}, None),
            ({"provider": "codex", "model": {"family": "sol"}}, None),
            ({"provider": "codex", "model": {"family": "sol", "effort": "low"}}, "low"),
            ({"model": {"effort": None}}, None),
            ({"provider": "claude", "model": {"family": "fable"}}, "high"),
            ({"model": {"family": "fable"}}, "high"),
            ({"provider": None, "model": None}, "high"),
        ):
            with self.subTest(**entry):
                self.write_project({"version": 2, "roles": {"architect": entry}})
                loaded = self.load(validate=False)
                found = [p for p in config_mod.validate_loaded(loaded) if "effort" in p]
                self.assertEqual(found, [])
                (seat,) = config_v2.seats(loaded).of("architect")
                self.assertEqual((seat.model or {}).get("effort"), effort)
                self.assertEqual(loaded.global_layer, written)

    def test_a_block_that_is_not_a_mapping(self):
        self.assertIn(
            "roles: must be a mapping of role to {provider, model, options}", self.problems_of(["architect"])
        )

    def test_an_entry_that_is_not_a_mapping(self):
        self.assertIn(
            "roles.architect: must be a mapping with provider and model",
            self.problems_of({"architect": "claude"}),
        )

    def test_a_role_name_that_is_not_a_string(self):
        data = config_mod.default_config()
        data["roles"][1] = {"provider": "mock"}
        problems = [p for p in config_mod.validate(data) if p.startswith("roles")]
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith("roles.1: unknown role '1' (known: "), problems)

    def test_every_launched_role_is_a_known_key(self):
        block = {name: {"provider": "mock"} for name in roles.LAUNCHED}
        self.write_global({"version": 2, "roles": block})
        loaded = self.load()
        self.assertEqual(config_mod.unknown_keys(loaded.global_layer), [])


class TestTheSeats(V2Case):
    def test_each_role_is_seated_from_the_defaults(self):
        loaded = self.load()
        view = config_v2.seats(loaded)
        sources = {seat.role: seat.source for seat in view.seats if not seat.reviewer_id}
        self.assertEqual(
            sources,
            {
                "architect": "roles.architect",
                "questioner": "roles.architect",
                "fix_checker": "roles.fix_checker",
                "implementer": "roles.implementer",
                "fixer": "roles.fixer",
            },
        )
        ids = [seat.reviewer_id for seat in view.of("code_reviewer")]
        self.assertEqual(ids, [reviewer["id"] for reviewer in loaded.reviewers()])
        self.assertEqual([seat.reviewer_id for seat in view.of("sweep_reviewer")], ids)
        self.assertEqual(view.of("judge_cast"), [], "a judge nobody named derives from no other seat")
        self.assertEqual(view.of("approver"), [])

    def test_roles_takes_a_role_whole(self):
        self.write_global(
            {"version": 2, "roles": {"code_reviewer": {"provider": "mock", "model": {"family": "m"}}}}
        )
        view = config_v2.seats(self.load())
        seats = view.of("code_reviewer")
        self.assertEqual(len(seats), 1)
        self.assertEqual(
            (seats[0].provider, seats[0].source, seats[0].layer), ("mock", "roles.code_reviewer", "global")
        )
        self.assertGreater(
            len(view.of("sweep_reviewer")), 1, "the other reviewer roles still follow the panel"
        )

    def test_a_reviewer_seat_carries_its_perspective(self):
        """T2 1.1: a panel reviewer's ``role`` is its perspective, ``general`` when it has none."""
        self.write_global(
            {
                "version": 2,
                "reviewers": [
                    {"id": "c1", "provider": "mock", "role": "test"},
                    {"id": "c2", "provider": "mock"},
                ],
                "review": {
                    "design": {"reviewers": [{"id": "d1", "provider": "mock", "role": "architecture"}]}
                },
            }
        )
        view = config_v2.seats(self.load(validate=False))
        self.assertEqual(
            [(s.reviewer_id, s.perspective) for s in view.of("code_reviewer")],
            [("c1", "test"), ("c2", "general")],
        )
        self.assertEqual([s.perspective for s in view.of("design_reviewer")], ["architecture"])
        self.assertEqual({s.perspective for s in view.of("implementer")}, {""}, "only reviewers have one")

    def test_a_named_reviewer_role_is_one_general_seat(self):
        self.write_global(
            {
                "version": 2,
                "roles": {"code_reviewer": {"provider": "mock"}, "design_reviewer": {"provider": "mock"}},
            }
        )
        view = config_v2.seats(self.load())
        for role in ("code_reviewer", "design_reviewer"):
            with self.subTest(role=role):
                self.assertEqual([s.perspective for s in view.of(role)], [config_v2.GENERAL_PERSPECTIVE])

    def test_codex_danger_full_access_is_refused_for_the_writing_roles(self):
        loose = {"provider": "codex", "options": {"sandbox": "danger-full-access"}}
        self.write_global({"version": 2, "roles": {"implementer": loose, "fixer": loose}})
        problems = config_v2.seats(self.load()).problems
        for role in ("implementer", "fixer"):
            expected = (
                "%s (roles.%s): options.sandbox 'danger-full-access' is refused for a writing role "
                "(only workspace-write)" % (role, role)
            )
            self.assertIn(expected, problems)

    def test_a_writing_seat_on_an_adapter_without_a_sandbox_is_refused(self):
        self.write_global({"version": 2, "roles": {"implementer": {"provider": "agy"}}})
        problems = config_v2.seats(self.load()).problems
        self.assertIn(
            "implementer (roles.implementer): the agy adapter declares no push_guard_sandbox, so it is "
            "refused for the writing role implementer",
            problems,
        )

    def test_a_project_writing_seat_gets_the_project_refusal(self):
        """``write_refused``: a local-only option of a writing seat set in the project file."""
        loose = {"provider": "codex", "options": {"sandbox": "danger-full-access"}}
        self.write_project({"version": 2, "roles": {"implementer": loose}})
        problems = config_v2.seats(self.load(validate=False)).problems
        self.assertIn(
            "implementer (roles.implementer): options.sandbox 'danger-full-access' is refused for a "
            "writing role (only workspace-write)",
            problems,
        )
        project = [
            problem
            for problem in problems
            if problem.startswith("implementer (roles.implementer): role implementer: options.sandbox / ")
        ]
        self.assertEqual(len(project), 1, problems)
        self.assertIn("is set in the project config (.dev-orchestra.yaml); on codex", project[0])

    def test_each_writing_seat_gets_the_project_refusal_for_raw_args(self):
        """F16: the implementer and the fixer, ``options.args`` alone."""
        args = {"provider": "codex", "options": {"args": ["--x"]}}
        for role in ("implementer", "fixer"):
            block = "roles." + role
            with self.subTest(role=role):
                self.write_project({"version": 2, "roles": {role: args}})
                loaded = self.load(validate=False)
                refusal = config_policy.project_write_refusals(loaded).get(block)
                self.assertIsNotNone(refusal, config_policy.project_write_refusals(loaded))
                self.assertIn("options.args is set in the project config", str(refusal))
                expected = "%s (%s): %s" % (role, block, refusal)
                self.assertIn(expected, config_v2.seats(loaded).problems)

    def test_a_project_raw_argument_of_any_reading_role_is_refused(self):
        args = {"provider": "claude", "options": {"args": ["--add-dir", "../x"]}}
        for name in ("architect", "questioner", "code_reviewer", "fix_checker", "judge_cast", "approver"):
            with self.subTest(role=name):
                self.write_project({"version": 2, "roles": {name: args}})
                loaded = self.load()
                refusal = config_policy.project_raw_arg_refusals(loaded)["roles." + name]
                self.assertTrue(refusal.startswith("role %s: options.args is set in the project" % name))
                self.assertIn((name, "roles." + name), config_v2.seats(loaded).refused)

    def test_a_project_design_reviewer_on_a_refused_provider(self):
        """``by_id`` for the design panel."""
        self.fake_clis(claude=True, agy=True)
        reviewers = [
            config_mod.make_reviewer("d1", "mock", "small", "general"),
            config_mod.make_reviewer("gem", "agy", "default"),
        ]
        self.write_project({"version": 2, "review": {"design": {"reviewers": reviewers}}})
        loaded = self.load(validate=False)
        refusal = config_policy.reviewer_raw_arg_refusals(loaded, "design")["gem"]
        problems = [p for p in config_v2.seats(loaded).problems if p.startswith("design_reviewer (")]
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].endswith("): " + refusal), problems)
        self.assertIn("reviewers on agy are taken only from the global config", refusal)
        self.assertFalse([p for p in config_v2.seats(loaded).problems if p.startswith("code_reviewer (")])

    def test_the_allowlist_reads_no_help(self):
        self.write_global({"version": 2, "roles": {"implementer": {"provider": "claude"}}})
        self.assertEqual(config_v2.seats(self.load()).problems, ())


class TestTheReadOnlyPolicy(V2Case):
    """A reading role under ``roles:`` is held to the rules of the file that seats it."""

    def test_a_project_reviewer_role_on_a_warned_provider_gets_the_project_refusal(self):
        project = self.write_project({"version": 2, "roles": {"code_reviewer": {"provider": "agy"}}})
        loaded = self.load()
        refusal = config_policy.project_raw_arg_refusals(loaded)["roles.code_reviewer"]
        self.assertIn("provider agy is set in the project config (%s)" % os.path.basename(project), refusal)
        self.assertIn("--scope global roles.code_reviewer.provider agy", refusal)
        self.assertIn("code_reviewer (roles.code_reviewer): " + refusal, config_v2.seats(loaded).problems)

    def test_the_same_seat_in_the_global_file_is_not_refused(self):
        self.write_global({"version": 2, "roles": {"code_reviewer": {"provider": "agy"}}})
        loaded = self.load()
        self.assertNotIn("roles.code_reviewer", config_policy.project_raw_arg_refusals(loaded))
        self.assertEqual(config_v2.seats(loaded).problems, ())

    def test_writing_roles_are_no_read_only_seats(self):
        self.write_global(
            {"version": 2, "roles": {"implementer": {"provider": "mock"}, "architect": {"provider": "mock"}}}
        )
        labels = [seat.label for seat in config_mod.read_only_seats(self.load().data)]
        self.assertIn("roles.architect", labels)
        self.assertNotIn("roles.implementer", labels)


class TestOneHome(IsolatedCase):
    """The entry, the worker, the hook, ``smoke_live`` and ``verified`` all
    resolve the 2.0 home through ``config_paths``."""

    def test_every_surface_uses_the_same_home(self):
        home = config_paths.global_config_dir()
        self.assertEqual(home, self.config_home)
        os.environ.pop(config_paths.HOME_ENV)
        default = config_paths.global_config_dir()
        self.assertEqual(os.path.basename(default), "dev-orchestra2")
        os.environ[config_paths.HOME_ENV] = self.config_home
        for path in (
            verified.roles_record_path("claude"),
            verified.smoke_record_path("claude"),
            smoke_live.verified.roles_record_path("codex"),
            claude_hooks.hooks_dir(),
            config_mod.global_config_path(),
        ):
            self.assertTrue(path.startswith(home + os.sep), path)
        self.assertIs(smoke_live.verified, verified)
        self.assertIs(smoke_live.config_mod, config_mod)
