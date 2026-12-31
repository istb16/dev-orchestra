"""Config v2 core (T1 plan section 9, N12): the per-file version rule,
``roles.<role>``, the ``v2_role`` seats and their provenance, and the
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
    def test_the_format_is_2_and_both_versions_load(self):
        self.assertEqual(config_mod.CONFIG_VERSION, 2)
        self.assertEqual(config_mod.ACCEPTED_VERSIONS, (1, 2))
        for version in (1, 2):
            with self.subTest(version=version):
                self.write_global({"version": version, "review": {"parallel": False}})
                self.assertFalse(self.load().review_settings()["parallel"])

    def test_writers_stamp_1_unless_the_file_sets_roles(self):
        """R6: 1.x reads the same project file and requires version 1."""
        from orchestra import config_layers

        self.assertEqual(config_mod.WRITE_VERSION, 1)
        path, layer = config_layers.read_layer("project", self.project)
        self.assertEqual(path, config_mod.project_config_path(self.project))
        self.assertEqual(layer, {}, "no stamp on read")

        def finished() -> int:
            return config_layers.finish_layer(config_layers.read_layer("project", self.project)[1])["version"]

        self.assertEqual(finished(), 1)
        self.write_project({"review": {"parallel": False}})
        self.assertEqual(finished(), 1)
        roles_block = {"architect": {"provider": "mock"}}
        self.write_project({"roles": roles_block})
        self.assertEqual(finished(), 2)
        self.write_project({"version": 2, "review": {"parallel": False}})
        self.assertEqual(finished(), 2, "kept")

    def test_a_writer_adding_roles_to_a_file_without_a_version_saves_version_2(self):
        """F2/F3: the version is decided on the edited layer, not on the file as read."""
        from orchestra import config_layers

        review = {"parallel": False}
        for existing in (None, {"review": review}, {"version": 1, "review": review}):
            with self.subTest(existing=existing):
                project_file = config_mod.project_config_path(self.project)
                if os.path.exists(project_file):
                    os.remove(project_file)
                if existing is not None:
                    self.write_project(existing)
                # What ``config set roles.implementer.provider mock`` does.
                path, layer = config_layers.read_layer("project", self.project)
                config_mod.set_path(layer, "roles.implementer.provider", "mock")
                config_mod.write_config_file(path, config_layers.finish_layer(layer), "project")
                loaded = self.load()
                self.assertEqual(loaded.project_layer["version"], 2)
                self.assertEqual(config_v2.seats(loaded).of("implementer")[0].source, "roles.implementer")

    def test_finish_layer_keeps_a_version_it_does_not_own(self):
        roles_block = {"architect": {"provider": "mock"}}
        for version in (0, 3, True, "1"):
            with self.subTest(version=version):
                layer = config_mod.finish_layer({"version": version, "roles": dict(roles_block)})
                self.assertIs(layer["version"], version)

    def test_stamp_version_follows_the_validation_rule(self):
        """F16: any ``roles:`` that is not null needs version 2, as validation says."""
        for roles_value, expected in (({}, 2), ([], 2), (None, 1)):
            with self.subTest(roles=roles_value):
                self.assertEqual(config_mod.stamp_version({"roles": roles_value}), expected)
                layer = {"version": expected, "roles": roles_value}
                self.assertEqual(config_mod.layer_version_problems(layer, "x"), [])
        self.assertTrue(config_mod.layer_version_problems({"version": 1, "roles": {}}, "x"))

    def test_version_3_is_refused_when_the_file_is_read(self):
        path = self.write_global({"version": 3})
        for validate in (True, False):
            with self.subTest(validate=validate):
                message = self.refusal(validate)
                self.assertIn("version in the global file (%s) must be 1 or 2 (got 3)" % path, message)

    def test_a_v1_project_file_with_roles_over_a_v2_global_is_refused_and_named(self):
        self.write_global({"version": 2, "roles": {"architect": {"provider": "claude"}}})
        project = self.write_project({"version": 1, "roles": {"questioner": {"provider": "claude"}}})
        message = self.refusal()
        self.assertIn("roles: needs version: 2 in the project file (%s)" % project, message)
        self.assertNotIn("global file", message)

    def test_a_v1_project_file_without_roles_over_a_v2_global_with_roles_is_accepted(self):
        self.write_global({"version": 2, "roles": {"architect": {"provider": "mock"}}})
        self.write_project({"version": 1, "review": {"parallel": False}})
        loaded = self.load()
        self.assertEqual(config_v2.seats(loaded).of("architect")[0].source, "roles.architect")

    def test_roles_in_a_file_that_says_no_version_is_refused(self):
        self.write_global({"roles": {"architect": {"provider": "claude"}}})
        self.assertIn("(it says none)", self.refusal())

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
                self.assertIn("roles.%s: unknown role %r" % (name, name), said)

    def test_the_conductor(self):
        message = self.problems_of({"conductor": {"provider": "claude"}})
        self.assertIn("roles.conductor: role 'conductor' is never launched", message)

    def test_an_unknown_provider(self):
        self.assertIn(
            "roles.architect: unknown provider 'nope'", self.problems_of({"architect": {"provider": "nope"}})
        )

    def test_only_provider_and_model(self):
        message = self.problems_of({"architect": {"provider": "claude", "options": {"args": ["--x"]}}})
        self.assertIn("roles.architect: only provider and model can be set (got options)", message)

    def test_the_model_is_the_1x_shape(self):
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
        self.assertEqual(view.of("architect")[0].model, model)
        self.assertEqual(view.of("code_reviewer")[0].model, model)

    def test_a_project_can_leave_the_global_effort_behind(self):
        """In a 1.x block and in ``roles.<name>``: by a null, or by moving the role to another provider."""
        high = {"family": "opus", "effort": "high"}
        for layered in (lambda entry: {"architect": entry}, lambda entry: {"roles": {"architect": entry}}):
            self.write_global({"version": 2, **layered({"provider": "claude", "model": high})})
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
                with self.subTest(source=list(layered(entry)), **entry):
                    self.write_project({"version": 2, **layered(entry)})
                    loaded = self.load(validate=False)
                    found = [p for p in config_mod.validate_loaded(loaded) if "effort" in p]
                    self.assertEqual(found, [])
                    (seat,) = config_v2.seats(loaded).of("architect")
                    self.assertEqual((seat.model or {}).get("effort"), effort)
                    self.assertEqual(
                        loaded.global_layer, {"version": 2, **layered({"provider": "claude", "model": high})}
                    )

    def test_a_tier_moved_to_another_provider_leaves_the_effort_behind(self):
        """Whether the tier or its role is moved, and whether or not the global tier names a provider."""
        high = {"model": {"family": "opus", "effort": "high"}}
        to_codex = {"provider": "codex", "model": {"family": "sol"}}
        for tier in (high, {"provider": "claude", **high}):
            self.write_global({"architect": {"provider": "claude", "model_tiers": {"deep": tier}}})
            for project, effort in (
                ({"model_tiers": {"deep": to_codex}}, None),
                ({"model_tiers": {"deep": {**to_codex, "model": {"effort": "low"}}}}, "low"),
                ({"model_tiers": {"deep": {"model": {"family": "fable"}}}}, "high"),
                (to_codex, "high" if "provider" in tier else None),
                ({**to_codex, "model_tiers": {"deep": to_codex}}, None),
            ):
                with self.subTest(tier=tier, project=project):
                    self.write_project({"architect": project})
                    model = self.load(validate=False).role("architect", "deep")["model"]
                    self.assertEqual(model.get("effort"), effort)

    def test_a_block_that_is_not_a_mapping(self):
        self.assertIn(
            "roles: must be a mapping of role to {provider, model}", self.problems_of(["architect"])
        )

    def test_an_entry_that_is_not_a_mapping(self):
        self.assertIn(
            "roles.architect: must be a mapping with provider and model",
            self.problems_of({"architect": "claude"}),
        )

    def test_a_role_name_that_is_not_a_string(self):
        data = config_mod.default_config()
        data.update(version=2, roles={1: {"provider": "mock"}})
        problems = [p for p in config_mod.validate(data) if p.startswith("roles")]
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith("roles.1: unknown role 1 (known: "), problems)

    def test_every_launched_role_is_a_known_key(self):
        block = {name: {"provider": "mock"} for name in roles.LAUNCHED}
        self.write_global({"version": 2, "roles": block})
        loaded = self.load()
        self.assertEqual(config_mod.unknown_keys(loaded.global_layer), [])


class TestTheSeats(V2Case):
    def test_without_roles_each_role_is_seated_from_its_1x_block(self):
        loaded = self.load()
        view = config_v2.seats(loaded)
        sources = {seat.role: seat.source for seat in view.seats if not seat.reviewer_id}
        self.assertEqual(
            sources,
            {
                "architect": "architect",
                "questioner": "architect",
                "fix_checker": "orchestrator",
                "judge_cast": "orchestrator",
                "approver": "orchestrator",
                "implementer": "implementer",
                "fixer": "review_fixer",
            },
        )
        ids = [seat.reviewer_id for seat in view.of("code_reviewer")]
        self.assertEqual(ids, [reviewer["id"] for reviewer in loaded.reviewers()])
        self.assertEqual([seat.reviewer_id for seat in view.of("sweep_reviewer")], ids)
        self.assertEqual(view.of("judge_risk"), [])
        self.assertEqual(view.of("judge_units"), [])

    def test_the_judges_follow_their_blocks(self):
        spec = {"provider": "mock", "model": {"family": "m", "version": "latest"}}
        self.write_global({"version": 2, "risk_judge": spec, "units_judge": spec})
        view = config_v2.seats(self.load())
        self.assertEqual(view.of("judge_risk")[0].source, "risk_judge")
        units = view.of("judge_units")[0]
        self.assertEqual((units.source, units.strict), ("units_judge", True))
        self.assertEqual(view.problems, ())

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
        self.write_global({"version": 2, "implementer": loose, "review_fixer": loose})
        problems = config_v2.seats(self.load()).problems
        for role, source in (("implementer", "implementer"), ("fixer", "review_fixer")):
            expected = (
                "%s (%s): options.sandbox 'danger-full-access' is refused for a writing role "
                "(only workspace-write)" % (role, source)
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

    def test_a_project_writing_seat_gets_the_1x_project_refusal(self):
        """``write_refused``: a local-only option of a writing seat set in the project file."""
        loose = {"provider": "codex", "options": {"sandbox": "danger-full-access"}}
        self.write_project({"version": 1, "implementer": loose})
        problems = config_v2.seats(self.load(validate=False)).problems
        self.assertIn(
            "implementer (implementer): options.sandbox 'danger-full-access' is refused for a writing role "
            "(only workspace-write)",
            problems,
        )
        project = [
            problem
            for problem in problems
            if problem.startswith("implementer (implementer): implementer: options.sandbox / options.approve")
        ]
        self.assertEqual(len(project), 1, problems)
        self.assertIn("is set in the project config (.dev-orchestra.yaml); on codex", project[0])

    def test_each_1x_writing_seat_gets_the_project_refusal_for_raw_args(self):
        """F16: the implementer and the fixer, the role and a tier, ``options.args`` alone."""
        args = {"provider": "codex", "options": {"args": ["--x"]}}
        for role, block in (("implementer", "implementer"), ("fixer", "review_fixer")):
            for label, spec in (
                (block, args),
                ("%s.model_tiers.light" % block, {"provider": "codex", "model_tiers": {"light": args}}),
            ):
                with self.subTest(role=role, label=label):
                    self.write_project({"version": 1, block: spec})
                    loaded = self.load(validate=False)
                    refusal = config_policy.project_write_refusals(loaded).get(label)
                    self.assertIsNotNone(refusal, config_policy.project_write_refusals(loaded))
                    self.assertIn("options.args is set in the project config", str(refusal))
                    if label == block:
                        expected = "%s (%s): %s" % (role, block, refusal)
                        self.assertIn(expected, config_v2.seats(loaded).problems)

    def test_a_roles_entry_carries_no_options_and_gets_no_project_refusal(self):
        """F10: ``roles.<role>`` is ``{provider, model}``; validate refuses the rest, nothing reads it."""
        named = {"provider": "codex", "options": {"sandbox": "danger-full-access", "args": ["--x"]}}
        self.write_project(
            {"version": 2, "roles": {"implementer": named, "fixer": named, "architect": {"provider": "mock"}}}
        )
        loaded = self.load(validate=False)
        refusals = config_policy.project_write_refusals(loaded)
        for label in ("roles.implementer", "roles.fixer", "roles.architect"):
            self.assertNotIn(label, refusals)
        view = config_v2.seats(loaded)
        for role in ("implementer", "fixer"):
            self.assertEqual(view.of(role)[0].options, {})
        self.assertFalse([p for p in view.problems if "danger-full-access" in p], view.problems)
        self.assertIn("roles.implementer: only provider and model can be set (got options)", self.refusal())

    def test_a_project_design_reviewer_on_a_refused_provider(self):
        """``by_id`` for the design panel."""
        self.fake_clis(claude=True, agy=True)
        reviewers = [
            config_mod.make_reviewer("d1", "mock", "small", "general"),
            config_mod.make_reviewer("gem", "agy", "default"),
        ]
        self.write_project({"version": 1, "review": {"design": {"reviewers": reviewers}}})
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
    """A ``v2_role`` seat gets the 1.x outcome of its layer."""

    def test_a_project_reviewer_role_on_a_warned_provider_gets_the_project_refusal(self):
        project = self.write_project({"version": 2, "roles": {"code_reviewer": {"provider": "agy"}}})
        loaded = self.load()
        refusal = config_policy.project_raw_arg_refusals(loaded)["roles.code_reviewer"]
        self.assertIn("provider agy is set in the project config (%s)" % os.path.basename(project), refusal)
        self.assertIn("--scope global roles.code_reviewer.provider agy", refusal)
        self.assertIn("code_reviewer (roles.code_reviewer): " + refusal, config_v2.seats(loaded).problems)

    def test_the_same_seat_in_the_global_file_runs_warned(self):
        self.write_global({"version": 2, "roles": {"code_reviewer": {"provider": "agy"}}})
        loaded = self.load()
        self.assertNotIn("roles.code_reviewer", config_policy.project_raw_arg_refusals(loaded))
        warnings = config_policy.read_only_enforcement_warnings(loaded.data)
        line = [warning for warning in warnings if warning.startswith("role code_reviewer: ")]
        self.assertEqual(len(line), 1)
        self.assertIn("read-only is NOT enforced by agy", line[0])
        self.assertFalse(line[0].endswith(config_policy.STRICT_SEAT_SUFFIX))
        self.assertEqual(config_v2.seats(loaded).problems, ())

    def test_judge_units_refuses_a_warned_provider_strictly(self):
        self.write_global({"version": 2, "roles": {"judge_units": {"provider": "agy"}}})
        loaded = self.load()
        self.assertIn("roles.judge_units", config_mod.STRICT_READ_ONLY_BLOCKS)
        warnings = config_policy.read_only_enforcement_warnings(loaded.data)
        self.assertTrue(
            any(
                w.startswith("role judge_units: ") and w.endswith(config_policy.STRICT_SEAT_SUFFIX)
                for w in warnings
            )
        )
        problems = config_v2.seats(loaded).problems
        self.assertEqual(len(problems), 1)
        self.assertTrue(
            problems[0].startswith("judge_units (roles.judge_units): read-only is NOT enforced by agy")
        )
        self.assertTrue(problems[0].endswith(config_policy.STRICT_SEAT_SUFFIX))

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
            verified.record_path("claude"),
            smoke_live.verified.roles_record_path("codex"),
            claude_hooks.hooks_dir(),
            config_mod.global_config_path(),
        ):
            self.assertTrue(path.startswith(home + os.sep), path)
        self.assertIs(smoke_live.verified, verified)
        self.assertIs(smoke_live.config_mod, config_mod)
