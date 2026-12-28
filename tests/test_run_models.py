"""The model version and effort a run ran on: read from each CLI, recorded, and reported (#506)."""

from __future__ import annotations

import datetime
import json
import os
from types import SimpleNamespace
from typing import Any, Optional
from unittest import mock

from helpers import IsolatedCase
from test_push_guard_roles import RoleCase, _Execute, codex

from orchestra import fallback, pipeline, review_fanout, run_log, run_models, stage_runner
from orchestra.execution import ExecOutcome
from orchestra.providers import base
from orchestra.providers.claude import ClaudeProvider
from orchestra.providers.codex import CodexProvider

SESSION = "12345678-1234-4234-8234-123456789abc"

HEADER = (
    """WARNING: This thread is configured to ask a human for approval.
OpenAI Codex v0.179.0
--------
workdir: /work
model: gpt-6.1-sol
provider: openai
approval: on-request
sandbox: read-only
reasoning effort: medium
reasoning summaries: none
session id: %s
--------
user
Review this.
"""
    % SESSION
)


def lines(*events):
    return "\n".join(json.dumps(event) for event in events) + "\n"


def assistant(model, **extra):
    return {"type": "assistant", "message": {"model": model, "content": []}, **extra}


class TestRanOn(IsolatedCase):
    def test_nothing_read_is_none(self):
        self.assertIsNone(base.ran_on([]))
        self.assertIsNone(base.ran_on([None, "", 3], None))

    def test_what_is_missing_is_none(self):
        self.assertEqual(base.ran_on(["m-1"]), {"model": "m-1", "effort": None})
        self.assertEqual(base.ran_on([], "low"), {"model": None, "effort": "low"})

    def test_a_change_of_model_keeps_every_model(self):
        found = base.ran_on(["m-1", "m-1", "m-2"], "high")
        self.assertEqual(found, {"model": "m-2", "effort": "high", "models": ["m-1", "m-2"]})

    def test_text_that_is_no_model_id_is_dropped(self):
        self.assertIsNone(base.ran_on(["a model\x1b[31m", "x" * 200], "very high"))


class TestClaude(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "claude-home")
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def transcript(self, *events):
        directory = os.path.join(self.home, "projects", "C--work")
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, SESSION + ".jsonl"), "w", encoding="utf-8") as handle:
            handle.write(lines(*events))

    def ran(self, *events, session: Optional[str] = SESSION):
        return ClaudeProvider().parse_ran(ExecOutcome(0, lines(*events), "", 1.0), session)

    def test_the_version_from_the_stream_and_the_effort_from_the_transcript(self):
        self.transcript(
            assistant("claude-opus-5-6", effort="low"),
            assistant("claude-opus-5-6", effort="medium"),
            assistant("claude-haiku-5-5", effort="high", isSidechain=True),
        )
        self.assertEqual(
            self.ran(assistant("claude-opus-5-6")), {"model": "claude-opus-5-6", "effort": "medium"}
        )

    def test_without_a_transcript_the_effort_is_unknown(self):
        expected = {"model": "claude-opus-5-6", "effort": None}
        self.assertEqual(self.ran(assistant("claude-opus-5-6")), expected)
        self.assertEqual(self.ran(assistant("claude-opus-5-6"), session=None), expected)
        self.assertEqual(self.ran(assistant("claude-opus-5-6"), session="../*"), expected)

    def test_a_subagent_and_a_synthetic_message_are_not_the_run(self):
        found = self.ran(
            assistant("claude-opus-5-6"),
            assistant("claude-haiku-5-5", parent_tool_use_id="toolu_1"),
            assistant("<synthetic>"),
        )
        self.assertEqual(found, {"model": "claude-opus-5-6", "effort": None})


class TestCodex(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "codex-home")
        patcher = mock.patch.dict(os.environ, {"CODEX_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def ran(self, stderr="", session=None):
        return CodexProvider().parse_ran(ExecOutcome(0, "", stderr, 1.0), session)

    def rollout(self, *contexts):
        day = datetime.date.today()
        directory = os.path.join(
            self.home, "sessions", "%04d" % day.year, "%02d" % day.month, "%02d" % day.day
        )
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "rollout-x-%s.jsonl" % SESSION), "w", encoding="utf-8") as handle:
            handle.write(lines(*({"type": "turn_context", "payload": context} for context in contexts)))

    def test_the_header(self):
        expected = {"model": "gpt-6.1-sol", "effort": "medium"}
        self.assertEqual(self.ran(HEADER), expected)
        self.assertEqual(self.ran(HEADER.replace("\n", "\r\n")), expected)

    def test_text_after_the_header_is_not_read(self):
        fake = "model: made-up\nreasoning effort: max\n"
        self.assertEqual(self.ran(HEADER + fake + HEADER.replace("6.1-sol", "9")), self.ran(HEADER))
        self.assertIsNone(self.ran(fake))

    def test_a_run_without_a_header_is_read_from_its_rollout(self):
        self.assertIsNone(self.ran(session=SESSION))
        self.rollout({"model": "gpt-6-sol", "effort": "low"}, {"model": "gpt-6.2-sol", "effort": "high"})
        self.assertEqual(self.ran(session=SESSION), {"model": "gpt-6.2-sol", "effort": "high"})


class TestTheWritingRoleRunsOnTheModelItShows(RoleCase):
    def command(self, configured, family="recommended-coding"):
        provider = codex()
        setattr(provider, "configured_model", lambda: configured)
        executed = _Execute(self)
        result = self.probing_run(
            provider, "implementer", base.MODE_IMPLEMENT, model_spec={"family": family, "version": "latest"}
        )
        self.assertTrue(result.invoked, result.stderr)
        assert result.resolved is not None
        return executed.calls[0]["command"], result.resolved.display

    def test_the_configured_model_is_passed(self):
        command, shown = self.command("gpt-6.1-sol")
        self.assertEqual(command[command.index("-m") + 1], "gpt-6.1-sol")
        self.assertEqual(shown, "gpt-6.1-sol")

    def test_with_none_configured_the_cli_chooses(self):
        command, shown = self.command(None)
        self.assertNotIn("-m", command)
        self.assertEqual(shown, "codex default")


class TestTheRun(RoleCase):
    def test_what_the_header_says_reaches_the_result(self):
        executed = _Execute(self)
        executed.stderr = HEADER
        result = self.probing_run(codex(), "implementer", base.MODE_IMPLEMENT)
        self.assertEqual(result.ran, {"model": "gpt-6.1-sol", "effort": "medium"})
        self.assertEqual(result.to_dict()["ran"], result.ran)

    def test_a_reader_that_raises_does_not_change_the_outcome(self):
        def broken(outcome, session_id):
            raise RuntimeError("format changed")

        for reads in (True, False):
            with self.subTest(reads=reads):
                provider = codex()
                if not reads:
                    setattr(provider, "parse_ran", broken)
                _Execute(self)
                result = self.probing_run(provider, "implementer", base.MODE_IMPLEMENT)
                self.assertEqual((result.ok, result.exit_code, result.ran), (True, 0, None))


RAN = {"model": "claude-opus-5-6", "effort": "medium"}


class TestTheRecords(IsolatedCase):
    def result(self, ran):
        return base.RunResult(True, 0, "ok", "", [], 1.0, ran=ran)

    def test_a_writing_run(self):
        seat = {"provider": "claude"}
        self.assertEqual(stage_runner.run_summary(seat, self.result(RAN))["ran"], RAN)
        self.assertNotIn("ran", stage_runner.run_summary(seat, self.result(None)))
        self.assertNotIn("ran", stage_runner.run_summary(seat, None))

    def test_a_reviewer(self):
        reviewer = {"id": "claude-correctness", "provider": "claude"}
        entry = review_fanout.ReviewerRun(reviewer, "ok", ran_on=RAN, invoked=True).to_dict()
        self.assertEqual(entry["ran"], RAN)
        self.assertNotIn("ran", review_fanout.ReviewerRun(reviewer, "ok", invoked=True).to_dict())

    def test_the_attempts_of_a_retried_seat(self):
        chain = fallback.Chain({"provider": "claude", "model": {"family": "opus"}}, [])
        chain.ran(base.FAILURE_CRASH, "boom", ran_on=RAN)
        chain.ran("")
        first, second = chain.fields()["attempts"]
        self.assertEqual(first["ran"], RAN)
        self.assertNotIn("ran", second)


class TestTheTable(IsolatedCase):
    def run_of(self, cost, seconds, ran=RAN, **fields):
        run = {"stage": "review", "provider": "claude", "status": "ok", "ran": ran}
        return {**run, "cost_usd": cost, "duration_seconds": seconds, **fields}

    def test_versions_and_efforts_are_apart(self):
        older = {"model": "claude-opus-5-5", "effort": "medium"}
        found = run_models.build(
            [
                self.run_of(1.0, 10),
                self.run_of(3.0, 30),
                self.run_of(None, 50),
                self.run_of(9.0, 90, status="failed"),
                self.run_of(0.5, 5, ran=older),
                self.run_of(0.7, 7, ran=dict(RAN, effort=None)),
                self.run_of(0.1, 1, ran=None),
            ]
        )
        rows = {(row["model"], row["effort"]): row for row in found["rows"]}
        self.assertEqual(
            set(rows),
            {("claude-opus-5-5", "medium"), ("claude-opus-5-6", "medium"), ("claude-opus-5-6", "?")},
        )
        row = rows["claude-opus-5-6", "medium"]
        shown = (row["runs"], row["priced_runs"], row["median_usd"], row["median_seconds"])
        self.assertEqual(shown, (3, 2, 2.0, 30.0))
        self.assertEqual(found["unknown_runs"], 1)
        text = "\n".join(run_models.table(found))
        self.assertIn("3 runs, $2.00, 30s", text)
        self.assertIn("1 run did not say which model", text)

    def test_a_run_that_changed_model_has_a_row_of_its_own(self):
        ran = dict(RAN, models=["claude-fable-5-2", "claude-opus-5-6"])
        rows = run_models.build([self.run_of(1.0, 1, ran=ran)])["rows"]
        self.assertEqual(rows[0]["model"], "claude-fable-5-2+claude-opus-5-6")

    def test_a_run_made_again_has_a_price_but_no_time(self):
        run = {"provider": "claude", "invoked": True, "ran": RAN, "usage": {"cost_usd": 1.0}}
        again = [{"provider": "codex", "class": "crash"}, {"provider": "claude", "class": "ok", "ran": RAN}]
        events = [
            {**run, "stage": pipeline.CAST_EVENTS["design"], "duration_seconds": 10.0},
            {**run, "stage": pipeline.CAST_EVENTS["design"], "duration_seconds": 500.0, "attempts": again},
        ]
        member: Any = SimpleNamespace(workflow="w", state={"events": events})
        row = run_models.build(run_log.runs_of(member))["rows"][0]
        self.assertEqual((row["runs"], row["priced_runs"], row["median_seconds"]), (2, 2, 10.0))

    def test_records_from_before_print_nothing(self):
        found = run_models.build([self.run_of(1.0, 1, ran=None)])
        self.assertEqual(run_models.table(found), [])
