"""``stage_runner``, the reading half: seats from the cast, the preamble, ``role=``, the live marker.

Also two pieces under it: the mock's role-keyed response (``<role>.txt`` before
``<mode>.txt``) and ``review_fanout``'s ``preamble_for`` and ``seat_role``,
which leave the rest of a prompt -- the surrounding context, the instructions,
the decisions -- as it was.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from typing import Any, Dict, List
from unittest import mock

from helpers import IsolatedCase
from test_cast import WRITERS_AND_PLANNERS, FakeProbe
from test_stages_build import BuildCase

from orchestra import cast as cast_mod
from orchestra import config as config_mod
from orchestra import context as context_mod
from orchestra import home_state, prompts, review_fanout, round_state, stage_runner
from orchestra import jobs as jobs_mod
from orchestra import ledger as ledger_mod
from orchestra import workspace as ws
from orchestra.providers import RunResult
from orchestra.providers.base import MISSING_EXIT
from orchestra.providers.mock import MockProvider

DIFF = (
    "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n"
    " def f():\n-    return 1\n+    return 2\n"
)
META = {"sha256": "abc", "surrounding": {"mode": "enclosing"}}


class RunnerCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.init_git_repo()
        self.workspace = self.cli_workspace()
        self.store = home_state.open_store(self.project)
        self.trace = os.path.join(self.tmp, "trace.jsonl")
        self.mock_dir = os.path.join(self.tmp, "mock")
        os.makedirs(self.mock_dir)
        self.enterContext(
            mock.patch.dict(
                os.environ,
                {"DEV_ORCHESTRA2_MOCK_TRACE": self.trace, "DEV_ORCHESTRA2_MOCK_DIR": self.mock_dir},
            )
        )
        roles = dict(
            WRITERS_AND_PLANNERS,
            code_reviewer={"provider": "mock"},
            design_reviewer={"provider": "mock"},
        )
        config_mod.write_config_file(
            config_mod.global_config_path(), {"version": 2, "roles": roles}, "global"
        )
        self.loaded = config_mod.load(self.project, validate_result=False)
        found = cast_mod.resolve(self.loaded, self.workspace.workflow, FakeProbe())
        self.assertEqual(found.problems, [])
        self.cast = found.cast
        self.prompts: List[str] = []
        self.live_during: List[List[Dict[str, Any]]] = []
        original = MockProvider.run

        def recording(provider, prompt, *args, **kwargs):
            self.prompts.append(prompt)
            self.live_during.append(home_state.live_markers(self.store))
            return original(provider, prompt, *args, **kwargs)

        self.enterContext(mock.patch.object(MockProvider, "run", recording))

    def traced(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.trace):
            return []
        with open(self.trace, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def respond(self, name: str, text: str) -> None:
        ws.write_text(os.path.join(self.mock_dir, "%s.txt" % name), text)

    def seat(self, stage: str) -> Dict[str, Any]:
        return cast_mod.seats(self.cast, stage)[0]


class TestRunSeat(RunnerCase):
    def test_the_prompt_opens_with_the_preamble_and_the_run_is_launched_as_the_role(self):
        result = stage_runner.run_seat(
            self.workspace, self.store, "design", self.seat("design"), "Write a plan.", cast=self.cast
        )
        self.assertTrue(result.ok)
        self.assertEqual(self.prompts, [prompts.preamble("architect") + "\n\nWrite a plan."])
        (line,) = self.traced()
        self.assertEqual((line["mode"], line["role"]), ("plan", "architect"))

    def test_the_live_marker_is_held_during_the_run_only(self):
        stage_runner.run_seat(
            self.workspace, self.store, "questions", self.seat("questions"), "Ask.", cast=self.cast
        )
        (during,) = self.live_during
        self.assertEqual([(m["pid"], m["stage"]) for m in during], [(os.getpid(), "questions")])
        self.assertEqual(home_state.live_markers(self.store), [])

    def test_the_marker_goes_when_the_run_raises(self):
        with (
            mock.patch.object(MockProvider, "run", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            stage_runner.run_seat(
                self.workspace, self.store, "design", self.seat("design"), "x", cast=self.cast
            )
        self.assertEqual(home_state.live_markers(self.store), [])

    def test_a_writing_role_or_an_unknown_stage_is_refused_before_anything_runs(self):
        for stage in ("implement", "fix", "deploy"):
            with self.subTest(stage=stage), self.assertRaises(stage_runner.StageRunError):
                stage_runner.run_seat(
                    self.workspace, self.store, stage, {"provider": "mock"}, "x", cast=self.cast
                )
        self.assertEqual(self.prompts, [])
        self.assertFalse(os.path.exists(self.store.live_dir) and os.listdir(self.store.live_dir))


class TestLiveMarkerRoot(RunnerCase):
    """A marker says which worktree its run is in."""

    def test_live_marker_records_root(self):
        """A reading seat and a review round; a guarded run's is in ``TestProjectsDuringAMainRun``."""
        stage_runner.run_seat(self.workspace, self.store, "design", self.seat("design"), "x", cast=self.cast)
        design = self.workspace.design_review()
        ws.write_text(design.snapshot_path, "# Plan\n")
        ws.write_json(design.snapshot_meta_path, {"sha256": "abc", "round_id": "r1"})
        options = review_fanout.FanoutOptions(
            parallel=False, prompt_for=lambda r: review_fanout.BuiltPrompt("DESIGN", "inline", 6)
        )
        reviewers = stage_runner.reviewers_for(self.cast, "design_review")
        stage_runner.run_reviewers(design, self.store, "design_review", reviewers, options, cast=self.cast)
        self.assertEqual(len(self.live_during), 1 + len(reviewers))
        container = os.path.realpath(self.workspace.container)
        for during in self.live_during:
            self.assertEqual([m["root"] for m in during], [os.path.realpath(self.project)])
            self.assertEqual([m["container"] for m in during], [container])


class TestProjectsDuringAMainRun(BuildCase):
    """What the walk of the main checkout's run makes of a Project's files."""

    def setUp(self) -> None:
        super().setUp()
        self.projects = os.path.join(self.workspace().container, "projects", "orders")
        os.makedirs(self.projects)
        for name in ("project.json", "project.md"):
            ws.write_text(os.path.join(self.projects, name), "{}\n")

    def run_writing(self, *names: str) -> Any:
        """A guarded run in the main checkout, during which another command writes ``names``."""
        during: List[List[Dict[str, Any]]] = []

        def launch() -> RunResult:
            during.append(home_state.live_markers(self.store))
            for name in names:
                ws.write_text(os.path.join(self.projects, name), '{"seq": 2}\n')
            return RunResult(True, 0, "", "", ["mock"], 0.0)

        found, _spy = self.writing_run(run=launch)
        self.assertEqual([m["root"] for m in during[0]], [os.path.realpath(self.project)])
        container = os.path.realpath(self.workspace().container)
        self.assertEqual([m["container"] for m in during[0]], [container])
        return found

    def test_project_writes_during_detached_main_run_pass(self):
        found = self.run_writing("project.json", ".project.json.abc123.part")
        self.assertIsNone(found.stop, found.stop)
        self.assertEqual(tuple(found.changed), ())

    def test_another_temporary_file_beside_it_stops(self):
        found = self.run_writing(".tmp-abc123.part")
        self.assertEqual((found.stop or {}).get("kind"), "protected")

    def test_project_md_edit_stops(self):
        found = self.run_writing("project.md")
        self.assertEqual((found.stop or {}).get("kind"), "protected")
        self.assertTrue(any("project.md" in label for label in found.stop["detail"]), found.stop)

    def test_only_a_projects_own_record_is_left_out(self):
        """A ``project.json`` anywhere else in the container is walked."""
        elsewhere = os.path.join(self.workspace().container, "other")
        os.makedirs(elsewhere)

        def launch() -> RunResult:
            ws.write_text(os.path.join(elsewhere, "project.json"), "{}\n")
            return RunResult(True, 0, "", "", ["mock"], 0.0)

        found, _spy = self.writing_run(run=launch)
        self.assertEqual((found.stop or {}).get("kind"), "protected")


class TestTheMockReadsTheRoleFirst(RunnerCase):
    def test_role_file_then_mode_file(self):
        self.respond("plan", "PLAN-MODE\n")
        self.respond("architect", "ARCHITECT\n")
        design = stage_runner.run_seat(
            self.workspace, self.store, "design", self.seat("design"), "x", cast=self.cast
        )
        questions = stage_runner.run_seat(
            self.workspace, self.store, "questions", self.seat("questions"), "x", cast=self.cast
        )
        self.assertEqual(design.stdout, "ARCHITECT\n")
        self.assertEqual(questions.stdout, "PLAN-MODE\n")

    def test_a_roleless_run_reads_the_mode_file(self):
        self.respond("plan", "PLAN-MODE\n")
        self.respond("architect", "ARCHITECT\n")
        result = MockProvider().run("x", "plan", self.project)
        self.assertEqual(result.stdout, "PLAN-MODE\n")
        self.assertNotIn("role", self.traced()[-1])


class TestReviewers(RunnerCase):
    def test_one_reviewer_per_seat_launched_as_the_stage_role(self):
        for stage, role in (("design_review", "design_reviewer"), ("review", "code_reviewer")):
            found = stage_runner.reviewers_for(self.cast, stage)
            with self.subTest(stage=stage):
                self.assertEqual([r["perspective"] for r in found], list(cast_mod.PERSPECTIVES[stage]))
                self.assertEqual({r["seat_role"] for r in found}, {role})
                self.assertEqual(
                    [r["id"] for r in found], ["mock-%s" % p for p in cast_mod.PERSPECTIVES[stage]]
                )

    def test_a_stage_that_does_not_review_or_has_no_seat_is_refused(self):
        with self.assertRaises(stage_runner.StageRunError):
            stage_runner.reviewers_for(self.cast, "design")
        with self.assertRaises(stage_runner.StageRunError):
            stage_runner.reviewers_for(self.cast, "implement")
        empty = json.loads(json.dumps(self.cast))
        empty["stages"]["design_review"]["perspectives"] = []
        with self.assertRaises(stage_runner.StageRunError):
            stage_runner.reviewers_for(empty, "design_review")

    def test_the_stages_and_roles_are_those_of_the_casts_kind(self):
        """A range cast only reviews; a sweep's review sits its own role, on two vendors."""
        roles = dict(
            WRITERS_AND_PLANNERS,
            code_reviewer={"provider": "mock"},
        )
        panel = [{"id": "m", "provider": "mock"}, {"id": "c", "provider": "codex"}]
        config_mod.write_config_file(
            config_mod.global_config_path(), {"version": 2, "roles": roles, "reviewers": panel}, "global"
        )
        loaded = config_mod.load(self.project, validate_result=False)
        probe = FakeProbe(installed=("mock", "codex"))
        for kind, role, vendors in (("range", "code_reviewer", 1), ("sweep", "sweep_reviewer", 2)):
            with self.subTest(kind=kind):
                found = cast_mod.resolve(loaded, self.workspace.workflow, probe, kind)
                self.assertEqual(found.problems, [])
                reviewers = stage_runner.reviewers_for(found.cast, "review")
                names = cast_mod.perspectives_of(found.cast)["review"]
                self.assertEqual(
                    [r["perspective"] for r in reviewers], [n for n in names for _ in range(vendors)]
                )
                self.assertEqual({r["seat_role"] for r in reviewers}, {role})
                self.assertEqual(cast_mod.role_of(found.cast, "review"), role)
                # A stage of a task that this kind has not is refused, not looked up in the task's table.
                with self.assertRaises(stage_runner.StageRunError):
                    stage_runner.reviewers_for(found.cast, "design_review")
                with self.assertRaises(stage_runner.StageRunError):
                    stage_runner.run_seat(
                        self.workspace, self.store, "design", {"provider": "mock"}, "x", cast=found.cast
                    )
                with self.assertRaises(cast_mod.CastError):
                    cast_mod.role_of(found.cast, "design")
        self.assertEqual(self.prompts, [])

    def test_the_design_round_opens_each_prompt_with_the_preamble_and_holds_the_marker(self):
        design = self.workspace.design_review()
        ws.write_text(design.snapshot_path, "# Plan\n")
        ws.write_json(design.snapshot_meta_path, {"sha256": "abc", "round_id": "r1"})
        reviewers = stage_runner.reviewers_for(self.cast, "design_review")
        options = review_fanout.FanoutOptions(
            parallel=False,
            prompt_for=lambda r: review_fanout.BuiltPrompt("DESIGN for %s" % r["id"], "inline", 9),
        )
        runs = stage_runner.run_reviewers(
            design, self.store, "design_review", reviewers, options, cast=self.cast
        )
        self.assertEqual([run.status for run in runs], ["ok", "ok"])
        head = prompts.preamble("design_reviewer") + "\n\n"
        self.assertEqual(self.prompts, [head + "DESIGN for %s" % r["id"] for r in reviewers])
        self.assertEqual([line["role"] for line in self.traced()], ["design_reviewer"] * 2)
        self.assertTrue(all(during for during in self.live_during))
        self.assertEqual(home_state.live_markers(self.store), [])


class TestFanoutPreamble(RunnerCase):
    """``preamble_for`` on the code path: before the prompt, and the prompt otherwise unchanged."""

    DECISIONS = "## Decisions already made\n\nDECISIONS-MARKER"
    INSTRUCTIONS = "## Project instructions\n\nINSTRUCTIONS-MARKER"

    def setUp(self):
        super().setUp()
        ws.write_text(self.workspace.snapshot_path, DIFF)
        ws.write_json(self.workspace.snapshot_meta_path, META)
        candidate = {
            "path": "a.py",
            "symbol": "f",
            "kind": "function",
            "relation": "encloses",
            "start": 1,
            "end": 2,
            "chars": 15,
            "text": "SURROUND-MARKER",
        }
        frozen = {"sha256": "abc", "mode": "enclosing", "candidates": [candidate], "skipped": []}
        ws.write_json(self.workspace.surrounding_path, frozen)

    def options(self, **extra: Any) -> review_fanout.FanoutOptions:
        adoption = context_mod.adopt(self.workspace, META, "enclosing", 1000, 0, 0, 0, "inline")
        return review_fanout.FanoutOptions(
            parallel=False,
            surrounding=adoption,
            decisions=self.DECISIONS,
            instructions_for=lambda r: self.INSTRUCTIONS,
            **extra,
        )

    def test_the_code_prompt_keeps_its_context_instructions_and_decisions(self):
        reviewer = {"id": "r1", "provider": "mock", "role": "general"}
        plain = review_fanout.run_reviews([reviewer], self.workspace, self.options())[0]
        with_role = dict(reviewer, seat_role="code_reviewer")
        head = prompts.preamble("code_reviewer")
        opened = review_fanout.run_reviews(
            [with_role], self.workspace, self.options(preamble_for=lambda r: head)
        )[0]
        before, after = self.prompts
        for marker in ("SURROUND-MARKER", "INSTRUCTIONS-MARKER", "DECISIONS-MARKER"):
            self.assertIn(marker, before)
        self.assertEqual(after, head + "\n\n" + before)
        # Nothing else about the round moves: the delivery and the size it is measured by.
        for key in ("delivery", "prompt_chars", "surrounding"):
            self.assertEqual(plain.to_dict().get(key), opened.to_dict().get(key), key)
        roleless, launched = self.traced()
        self.assertNotIn("role", roleless)
        self.assertEqual(launched["role"], "code_reviewer")

    def test_none_or_an_empty_preamble_leaves_the_prompt_as_it_was(self):
        reviewer = {"id": "r1", "provider": "mock", "role": "general"}
        review_fanout.run_reviews([reviewer], self.workspace, self.options())
        review_fanout.run_reviews([reviewer], self.workspace, self.options(preamble_for=lambda r: ""))
        self.assertEqual(self.prompts[0], self.prompts[1])


class TestFinish(RunnerCase):
    def test_a_seat_run_is_charged_then_recorded_under_its_event_stage(self):
        seat = self.seat("design")
        result = stage_runner.run_seat(self.workspace, self.store, "design", seat, "x", cast=self.cast)
        event = stage_runner.finish(
            self.workspace, self.loaded, "design", seat, result, {"wrote_plan": True}, cast=self.cast
        )
        self.assertEqual((event["stage"], event["status"]), ("architect", "ok"))
        self.assertEqual((event["provider"], event["role"], event["wrote_plan"]), ("mock", "architect", True))
        self.assertTrue(event["invoked"])
        self.assertEqual(self.workspace.read_state()["events"][-1], event)
        by_stage = self.workspace.read_state()["ledger"]["tokens"]["by_stage"]
        self.assertIn("architect", by_stage)

    def test_the_event_names_the_cast_the_stage_loaded(self):
        """A cast replaced after the stage loaded its own is not the one its event names."""
        cast_mod.write(self.workspace, self.cast, [["x"]], self.store)
        loaded = cast_mod.load(self.workspace, self.store)
        old = cast_mod.sha_of(loaded)
        new = cast_mod.replace(self.workspace, self.store, dict(loaded, written_by="another"), old)
        self.assertEqual(home_state.file_sha256(cast_mod.cast_path(self.workspace)), new)
        self.assertNotEqual(new, old)
        seat = cast_mod.seats(loaded, "design")[0]
        result = stage_runner.run_seat(self.workspace, self.store, "design", seat, "x", cast=loaded)
        event = stage_runner.finish(self.workspace, self.loaded, "design", seat, result, cast=loaded)
        self.assertEqual(event["cast_sha256"], old)
        event = stage_runner.finish_reviews(self.workspace, self.loaded, "review", [], cast=loaded)
        self.assertEqual(event["cast_sha256"], old)

    def test_a_failed_run_is_recorded_with_its_error(self):
        seat = self.seat("questions")
        with mock.patch.object(MockProvider, "fail", True):
            result = stage_runner.run_seat(self.workspace, self.store, "questions", seat, "x", cast=self.cast)
        event = stage_runner.finish(self.workspace, self.loaded, "questions", seat, result, cast=self.cast)
        self.assertEqual(
            (event["stage"], event["status"], event["error"]),
            ("architect_questions", "failed", "mock failure"),
        )

    def test_a_run_whose_cli_never_started_is_recorded_and_not_charged(self):
        result = RunResult(False, MISSING_EXIT, "", "no such CLI", [], 0.0, invoked=False)
        seat = self.seat("design")
        event = stage_runner.finish(self.workspace, self.loaded, "design", seat, result, cast=self.cast)
        self.assertEqual((event["status"], event["invoked"]), ("failed", False))
        self.assertEqual(event["error"], "no such CLI")
        ledger = self.workspace.read_state().get("ledger") or {}
        self.assertEqual((ledger.get("tokens") or {}).get("by_stage") or {}, {})

    def test_a_review_round_is_one_event_with_every_entry(self):
        design = self.workspace.design_review()
        ws.write_text(design.snapshot_path, "# Plan\n")
        ws.write_json(design.snapshot_meta_path, {"sha256": "abc", "round_id": "r1"})
        reviewers = stage_runner.reviewers_for(self.cast, "design_review")
        options = review_fanout.FanoutOptions(
            parallel=False, prompt_for=lambda r: review_fanout.BuiltPrompt("DESIGN", "inline", 6)
        )
        runs = stage_runner.run_reviewers(
            design, self.store, "design_review", reviewers, options, cast=self.cast
        )
        event = stage_runner.finish_reviews(
            self.workspace, self.loaded, "design_review", runs, cast=self.cast
        )
        self.assertEqual((event["stage"], event["status"]), ("design_review", "ok"))
        self.assertEqual([e["id"] for e in event["reviewers"]], [r["id"] for r in reviewers])
        self.assertTrue(round_state.reviewed_something(event))
        with mock.patch.object(MockProvider, "fail", True):
            runs = stage_runner.run_reviewers(
                design, self.store, "design_review", reviewers, options, cast=self.cast
            )
        event = stage_runner.finish_reviews(
            self.workspace, self.loaded, "design_review", runs, cast=self.cast
        )
        self.assertEqual(event["status"], "failed")

    def test_with_a_token_the_event_returned_is_the_one_this_run_appended(self):
        """Not whatever another writer appended after it."""
        seat = self.seat("design")
        token = stage_runner.begin(
            self.workspace, self.loaded, "design", {"provider": "mock"}, cast=self.cast
        )
        result = stage_runner.run_seat(self.workspace, self.store, "design", seat, "x", cast=self.cast)
        real_end = ledger_mod.Ledger.end

        def end_then_another_writer(book, *args, **kwargs):
            appended = real_end(book, *args, **kwargs)
            self.workspace.record_event("design_review", "ok", {"from": "a detached stage"})
            return appended

        with mock.patch.object(ledger_mod.Ledger, "end", end_then_another_writer):
            event = stage_runner.finish(
                self.workspace,
                self.loaded,
                "design",
                seat,
                result,
                {"wrote_plan": True},
                token=token,
                cast=self.cast,
            )
        self.assertEqual((event["stage"], event["status"], event["wrote_plan"]), ("architect", "ok", True))
        events = self.workspace.read_state()["events"]
        self.assertEqual(events[-2], event)
        self.assertEqual(events[-1]["stage"], "design_review")

    def test_a_writing_stage_cannot_be_finished_here(self):
        with self.assertRaises(stage_runner.StageRunError):
            stage_runner.finish_reviews(self.workspace, self.loaded, "implement", [], cast=self.cast)


class TestCancelBatch(RunnerCase):
    """``cancel_batch`` signals the jobs the coordinator recorded in the home, not a job file's claim."""

    def _running_job(self, job_id: str, batch: str, status: str = "running") -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        jobs_mod.write_job(
            self.workspace,
            {
                "id": job_id,
                "stage": "implementer",
                "status": status,
                "pid": child.pid,
                "stage_run": {"batch": batch},
            },
        )

    def test_a_job_file_that_names_the_batch_itself_is_not_signalled(self):
        self._running_job("unit-recorded", "b1")
        self._running_job("unit-forged", "b1")
        home_state.record_batch(self.store, "b1", self.workspace.workflow, ["a"], ["unit-recorded"])
        with mock.patch.object(jobs_mod, "cancel") as cancel:
            signalled = stage_runner.cancel_batch(self.workspace, self.store, "b1")
        self.assertEqual(signalled, ["unit-recorded"])
        self.assertEqual([c.args[1] for c in cancel.call_args_list], ["unit-recorded"])

    def test_the_coordinators_own_recorded_job_is_not_signalled(self):
        """The coordinator is the record's ``coordinator_job``, whatever its file says."""
        self._running_job("unit-recorded", "b3")
        self._running_job("coordinator", "b3")
        home_state.record_batch(
            self.store, "b3", self.workspace.workflow, ["a"], ["unit-recorded"], coordinator_job="coordinator"
        )
        with mock.patch.object(jobs_mod, "cancel"):
            self.assertEqual(stage_runner.cancel_batch(self.workspace, self.store, "b3"), ["unit-recorded"])

    def test_a_recorded_unit_whose_file_names_another_batch_is_still_signalled(self):
        """A unit that rewrote its own ``stage_run`` is signalled all the same."""
        self._running_job("unit-rewritten", "another-batch")
        self._running_job("unit-blanked", "")
        home_state.record_batch(
            self.store, "b4", self.workspace.workflow, ["a", "b"], ["unit-rewritten", "unit-blanked"]
        )
        with mock.patch.object(jobs_mod, "cancel"):
            signalled = stage_runner.cancel_batch(self.workspace, self.store, "b4")
        self.assertEqual(signalled, ["unit-rewritten", "unit-blanked"])

    def test_a_finished_recorded_job_is_not_signalled(self):
        self._running_job("unit-done", "b5", status="succeeded")
        self._running_job("unit-running", "b5")
        home_state.record_batch(
            self.store, "b5", self.workspace.workflow, ["a", "b"], ["unit-done", "unit-running"]
        )
        with mock.patch.object(jobs_mod, "cancel"):
            self.assertEqual(stage_runner.cancel_batch(self.workspace, self.store, "b5"), ["unit-running"])

    def test_a_batch_with_no_record_signals_nothing(self):
        self._running_job("unit-forged", "b2")
        with mock.patch.object(jobs_mod, "cancel") as cancel:
            self.assertEqual(stage_runner.cancel_batch(self.workspace, self.store, "b2"), [])
        cancel.assert_not_called()


if __name__ == "__main__":
    unittest.main()
