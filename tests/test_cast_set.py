"""``cast set``: what it refuses, what it records first, and that later points keep the host's choice."""

from __future__ import annotations

import contextlib
import json
import os
import unittest
from typing import Any, ContextManager, Dict, Iterator, List, Tuple
from unittest import mock

from helpers import TEST_WORKFLOW
from test_cast_points import PointsCase

from orchestra import acceptance as acceptance_mod
from orchestra import cast as cast_mod
from orchestra import cast_cmd, casting, execution, home_state, stage_gate
from orchestra import jobs as jobs_mod
from orchestra import workspace as ws

WHY = "The change touches the login."
TOKEN = "ghp_" + "b" * 30


@contextlib.contextmanager
def unreadable_marker(store: home_state.Store) -> Iterator[None]:
    """A live marker of this process that cannot be read."""
    os.makedirs(store.live_dir, exist_ok=True)
    path = os.path.join(store.live_dir, "%d.json" % os.getpid())
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("not json")
    try:
        yield
    finally:
        os.remove(path)


class SetCase(PointsCase):
    def setUp(self) -> None:
        super().setUp()
        self.start()

    def set_(self, *argv: str, reason: str = WHY, expected: int = 0) -> Tuple[str, str]:
        return self.step("cast", "set", *argv, "--reason", reason, expected=expected)

    def log(self) -> List[Dict[str, Any]]:
        return ws.read_jsonl(self.workspace().cast_log_path)

    def counted(self) -> List[Dict[str, Any]]:
        """The interventions an override can leave; the tests' own edits of the files are not its."""
        found = ws.read_jsonl(self.workspace().interventions_path)
        return [record for record in found if record["kind"] in ("force", "required-removed")]

    def seat(self, stage: str, name: Any = None) -> Dict[str, Any]:
        found = casting.seat_of(self.cast(), stage, name)
        assert found is not None, "%s %s is not seated" % (stage, name)
        return found


class TestRefusals(SetCase):
    def refused(self, said: str, *argv: str, expected: int = 2) -> None:
        """``cast set`` with ``argv`` exits ``expected`` saying ``said``, and writes nothing."""
        before = self.cast_bytes()
        _out, err = self.step("cast", "set", *argv, expected=expected)
        self.assertIn(said, err)
        self.assertEqual(self.cast_bytes(), before)
        self.assertEqual((self.log(), self.counted()), ([], []))

    def test_refusals(self):
        self.refuse_security("design_review")
        reason = ("--reason", WHY)
        add = ("--stage", "review", "--add", "docs")
        cases: List[Tuple[str, Tuple[str, ...]]] = [
            ("a reason is required", add),
            ("must be one line", (*add, "--reason", "one\ntwo")),
            ("secret", (*add, "--reason", "the token is " + TOKEN)),
            ("not valid UTF-8", (*add, "--reason", "ok \udcff")),
            ("give one of", reason),
            ("give one of", (*add, "--proceed", *reason)),
            ("--add needs --stage", ("--add", "docs", *reason)),
            ("it takes no --stage", ("--stage", "review", "--ceiling", "30", *reason)),
            ("goes with --model", (*add, "--perspective", "docs", *reason)),
            ("goes with --remove", (*add, "--force-required", *reason)),
            ("above 0", ("--ceiling", "0", *reason)),
            ("above 0", ("--ceiling", "nan", *reason)),
            ("nothing to go on in spite of", ("--proceed", *reason)),
            ("unknown stage", ("--stage", "design-review", "--add", "docs", *reason)),
            ("takes no perspective 'nonsense'", ("--stage", "review", "--add", "nonsense", *reason)),
            ("takes no perspective 'callers'", ("--stage", "design_review", "--add", "callers", *reason)),
            ("it has one seat", ("--stage", "implement", "--add", "docs", *reason)),
            ("already in the cast", ("--stage", "review", "--add", "tests", *reason)),
            ("is not in the cast", ("--stage", "review", "--remove", "docs", *reason)),
            ("codex is unavailable", ("--stage", "design_review", "--add", "security", *reason)),
            ("is required", ("--stage", "review", "--remove", "correctness", *reason)),
            ("is required", ("--stage", "review", "--remove", "callers", *reason)),
            ("name the seat with --perspective", ("--stage", "review", "--model", "mock-large", *reason)),
            (
                "is not in the cast",
                ("--stage", "review", "--perspective", "docs", "--model", "mock-large", *reason),
            ),
            ("cannot be resolved", ("--stage", "implement", "--model", "unresolvable", *reason)),
        ]
        for said, argv in cases:
            with self.subTest(argv=argv):
                self.refused(said, *argv)

        store = home_state.open_store(self.project)
        workspace = self.workspace()
        cast = self.cast()
        accepted = dict(workspace.read_state(), **{acceptance_mod.STAGE: {"tree": "a" * 40}})
        live = (store, "implement", TEST_WORKFLOW, workspace.root, workspace.container)
        job = {"id": "j-1", "status": "running", "pid": os.getpid()}
        states: List[Tuple[str, List[ContextManager[Any]]]] = [
            ("a launched role's environment", [mock.patch.dict(os.environ, {execution.DELEGATED_ENV: "1"})]),
            (
                "the workflow is accepted",
                [
                    mock.patch.object(ws.Workspace, "read_state", return_value=accepted),
                    mock.patch.object(stage_gate, "gate_record_refusal", return_value=None),
                ],
            ),
            ("not a task", [mock.patch.object(cast_mod, "load", return_value=dict(cast, kind="range"))]),
            (
                "no bench",
                [mock.patch.object(cast_mod, "load", return_value={**cast, "bench": None})],
            ),
            (
                "a job of this workflow is running (j-1)",
                [mock.patch.object(jobs_mod, "list_jobs", return_value=[job])],
            ),
            ("a stage of this workflow is running (implement", [home_state.holding_live(*live)]),
            ("a stage of this workflow is running (unknown", [unreadable_marker(store)]),
            (cast_mod.CAST_LOCKED, [self.cast_locked()]),
        ]
        for said, held in states:
            with self.subTest(state=said), contextlib.ExitStack() as stack:
                for manager in held:
                    stack.enter_context(manager)
                self.refused(said, *add, *reason)

        with self.subTest(state="a stage started while the change was worked out"):
            asked = mock.Mock(side_effect=["", "design is running"])
            with mock.patch.object(cast_cmd, "_busy", asked):
                self.refused("design is running", *add, *reason)

        with self.subTest(state="the last seat"):

            def one_left(changed: Dict[str, Any]) -> None:
                del changed["stages"]["design_review"]["perspectives"][1:]

            self.recast(one_left)
            last = ("--stage", "design_review", "--remove", "correctness", "--force-required")
            self.refused("the last seat of design_review", *last, *reason)

        with self.subTest(state="a stage that ran"):
            workspace.record_event("review", "ok", {"reviewers": [{"id": "mock-tests", "invoked": True}]})
            self.refused("review has run", *add, *reason)

        with self.subTest(state="a scope stop"):
            home_state.record_stop(store, home_state.STOP_KINDS[0], TEST_WORKFLOW, "x")
            self.refused("", *add, *reason, expected=10)


class TestTheDesignReview(PointsCase):
    def test_a_host_seat_asks_for_the_round(self):
        """Under ``review.design.enabled: false``: the seat brings the review back, priced."""
        self.configure(review={"design": {"enabled": False, "max_iterations": 2}})
        self.start()
        self.plan("src/app.py")
        before = self.cast()["est_total"]
        change = ("cast", "set", "--reason", WHY, "--stage", "design_review")
        self.step(*change, "--model", "mock-large", "--perspective", "correctness")
        self.assertEqual(self.cast()["est_total"], before, "another model asks for nothing")
        self.step(*change, "--add", "security")
        cast = self.cast()
        self.assertIs(cast[casting.DESIGN_SKIP]["asked"], True)
        seats = cast_mod.seats(cast, "design_review")
        self.assertIn("security", [seat["name"] for seat in seats])
        self.assertAlmostEqual(cast["est_total"], before + sum(seat["est_cost"] for seat in seats), places=2)
        approve = ("design", "approve", "--note", "Approved: go ahead.")
        _out, err = self.step(*approve, expected=2)
        self.assertIn("it was asked for", err)
        self.design_round("NO_FINDINGS\n")
        self.step(*approve)


class TestChanges(SetCase):
    def test_model_changes_only_the_family(self):
        before = self.seat("review", "correctness")
        self.set_("--stage", "review", "--perspective", "correctness", "--model", "mock-large")
        after = self.seat("review", "correctness")
        self.assertEqual(after["model"], {"family": "mock-large"})
        same = {"provider", "options", "source", "required", "fallback", "name"}
        self.assertEqual({key: after[key] for key in same}, {key: before[key] for key in same})
        (line,) = self.log()
        self.assertEqual((line["action"], line["perspective"]), ("model", "correctness"))
        self.assertEqual(line["after"], ["mock/mock-large (correctness)"])
        self.set_("--stage", "implement", "--model", "mock-large")
        self.plan("src/auth.py")
        for stage, name in (("review", "correctness"), ("implement", None)):
            self.assertEqual(self.seat(stage, name)["model"], {"family": "mock-large"}, stage)
        self.assertEqual(self.counted(), [])

    def test_a_chosen_model_is_not_cut_and_comes_back_with_its_seat(self):
        def light(_stage: str, seat: Dict[str, Any], _known: Any) -> Any:
            if (seat.get("model") or {}).get("family") == "small":
                return None
            return dict(seat, model={"family": "small"}, est_cost=0.0)

        chosen = ("--stage", "review", "--perspective", "callers", "--model", "mock-large")
        with mock.patch.object(casting, "light_seat", light):
            self.set_(*chosen)
            self.set_("--ceiling", "1")
            self.assertEqual(self.seat("design_review", "correctness")["model"], {"family": "small"})
            self.assertEqual(self.seat("review", "callers")["model"], {"family": "mock-large"})
            self.set_("--stage", "review", "--remove", "callers", "--force-required")
            self.assertNotIn("callers", self.names("review"))
            self.set_("--stage", "review", "--add", "callers")
            self.assertEqual(self.seat("review", "callers")["model"], {"family": "mock-large"})

    def test_an_override_is_logged_and_survives_a_recast(self):
        with open(self.workspace().next_path, "rb") as handle:
            proposed = handle.read()
        old_sha = cast_mod.sha_of(self.cast())
        out, _err = self.set_("--stage", "review", "--add", "docs")
        self.assertIn("(docs)", out)
        (line,) = self.log()
        names = ["correctness", "callers", "tests"]
        expected = {
            "by": "host",
            "action": "add",
            "stage": "review",
            "perspective": "docs",
            "reason": WHY,
            "forced": False,
            "before": names,
            "after": self.names("review"),
            "cast_sha256": {"before": old_sha, "after": cast_mod.sha_of(self.cast())},
        }
        self.assertEqual({key: line[key] for key in expected}, expected)
        self.assertEqual(sorted(line["after"]), sorted([*names, "docs"]))
        self.assertIn("session_id", line)
        with open(self.workspace().next_path, "rb") as handle:
            self.assertEqual(handle.read(), proposed)
        self.assertEqual(ws.read_jsonl(self.workspace().interventions_path), [])

        # Over any limit, a later point cuts the optional seats it may and leaves the host's.
        self.hold_to(0.01)
        self.plan("src/app.py")
        self.assertEqual(self.names("review"), ["correctness", "callers", "docs"])
        self.assertEqual(self.seat("review", "docs")["source"], casting.HOST)
        self.assertIn("host: review docs added", self.step("status")[0])

    def test_a_cut_seat_the_host_adds_is_its_own(self):
        self.set_("--ceiling", "1")
        self.assertIn(("review", "tests"), self.cuts())
        self.set_("--stage", "review", "--add", "tests")
        self.assertEqual(self.seat("review", "tests")["source"], casting.HOST)
        self.assertNotIn(("review", "tests"), self.cuts())

    def test_a_plain_removal_stands_until_a_rule_requires_the_seat(self):
        self.reply("judge_cast", json.dumps({"risk": "low", "perspectives": {"review": [{"name": "tests"}]}}))
        self.set_("--stage", "review", "--remove", "tests")
        self.plan("src/app.py")
        self.assertEqual(self.cast()["judge_points"]["pre"]["status"], "ok")
        self.assertNotIn("tests", self.names("review"), "the judge asked for it, the host said no")
        self.assertEqual(self.counted(), [])

        # An optional security seat goes the same way, until a rule requires it.
        self.set_("--stage", "review", "--add", "security")
        self.set_("--stage", "review", "--remove", "security")
        self.assertNotIn("security", self.names("review"))
        self.plan("src/auth.py")
        self.assertIs(self.seat("review", "security")["required"], True)

    def test_a_security_seat_added_back_on_a_high_risk_change_stays_required(self):
        self.plan("src/auth.py")
        remove = ("--stage", "review", "--remove", "security")
        self.set_(*remove, "--force-required")
        self.set_("--stage", "review", "--add", "security")
        self.assertIs(self.seat("review", "security")["required"], True)
        _out, err = self.set_(*remove, expected=2)
        self.assertIn("is required", err)
        self.assertIn("security", self.names("review"))

    def test_a_replan_reads_its_own_matches_for_a_seat_the_host_added(self):
        self.plan("src/auth.py")

        def unseated(cast: Dict[str, Any]) -> None:
            seats = cast["stages"]["review"]["perspectives"]
            seats[:] = [seat for seat in seats if seat["name"] != "security"]
            cast["host"] = [{"action": "add", "stage": "review", "perspective": "security"}]

        self.recast(unseated)
        self.plan("src/app.py", change="Print another thing.")
        seat = self.seat("review", "security")
        self.assertEqual((seat["source"], seat["required"]), (casting.HOST, False))

    def test_another_workflow_s_running_stage_holds_nothing(self):
        workspace = self.workspace()
        store = home_state.open_store(self.project)
        with home_state.holding_live(store, "implement", "another", workspace.root, workspace.container):
            self.set_("--stage", "review", "--add", "docs")
        self.assertIn("docs", self.names("review"))

    def test_a_forced_removal_leaves_its_gap_at_once(self):
        self.plan("src/auth.py")
        for stage in casting.REVIEWING:
            with self.subTest(stage=stage):
                self.set_("--stage", stage, "--remove", "security", "--force-required")
                self.assertIn((stage, "src/auth.py", "the seat was removed by the host"), self.gaps())

    def test_a_job_that_can_no_longer_run_holds_nothing(self):
        # Neither a pid nor a start: nothing will ever run for it.
        lost = [{"id": "j-1", "status": "running"}]
        with mock.patch.object(jobs_mod, "list_jobs", return_value=lost):
            self.set_("--stage", "review", "--add", "docs")
        self.assertIn("docs", self.names("review"))

    def test_a_forced_removal_is_recorded(self):
        before = self.names("review")
        self.set_("--stage", "review", "--remove", "correctness", "--force-required")
        kinds = [record["kind"] for record in self.counted()]
        self.assertEqual(sorted(kinds), ["force", "required-removed"])
        (removed,) = [record for record in self.counted() if record["kind"] == "required-removed"]
        self.assertEqual(removed["detail"]["perspective"], "correctness")
        (line,) = self.log()
        after = [name for name in before if name != "correctness"]
        self.assertEqual((line["before"], line["after"], line["forced"]), (before, after, True))
        self.plan("src/auth.py")
        self.assertNotIn("correctness", self.names("review"))

        # Nor does a rule put back a seat it required and the host removed: the gap says who did.
        self.assertIn("security", self.names("review"))
        self.set_("--stage", "review", "--remove", "security", "--force-required")
        self.plan("src/auth.py", change="Print another thing.")
        self.assertNotIn("security", self.names("review"))
        self.assertIn(("review", "src/auth.py", "the seat was removed by the host"), self.gaps())
        # Until the host adds it back.
        self.set_("--stage", "review", "--add", "security")
        self.assertIn("security", self.names("review"))
        self.assertEqual(self.gaps(), [])

    def test_a_ceiling_answers_an_overspent_task(self):
        self.recast(lambda cast: cast.update(over_ceiling={"stage": "review", "spent_usd": 40.0}))
        self.set_("--ceiling", "30")
        self.assertIsInstance(self.cast()["over_ceiling"], dict, "40 is still over 30")
        out, _err = self.set_("--ceiling", "50", "--json")
        found = json.loads(out)
        expected = {"issue_usd": 50.0, "limit_usd": 35.0, "source": "host"}
        self.assertEqual((found["action"], found["casting"]["ceiling"]), ("ceiling", expected))
        self.assertIsNone(self.cast()["over_ceiling"])
        self.assertEqual([line["after"] for line in self.log()], [["$30.00"], ["$50.00"]])

    def test_records_come_before_the_cast(self):
        before = self.cast_bytes()
        path = cast_mod.cast_path(self.workspace())
        real = ws.write_json

        def fails(target: str, data: Any) -> None:
            if os.path.realpath(target) == os.path.realpath(path):
                raise OSError("the disk is full")
            real(target, data)

        with mock.patch.object(ws, "write_json", fails):
            _out, err = self.set_("--stage", "review", "--remove", "callers", "--force-required", expected=2)
        self.assertIn("the disk is full", err)
        self.assertEqual(self.cast_bytes(), before)
        self.assertEqual([line["perspective"] for line in self.log()], ["callers"])
        self.assertEqual(len(self.counted()), 2)
        # The old cast still loads, and the change can be made again.
        self.assertIn("callers", self.names("review"))
        self.set_("--stage", "review", "--remove", "callers", "--force-required")
        self.assertNotIn("callers", self.names("review"))


if __name__ == "__main__":
    unittest.main()
