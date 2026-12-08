"""``judge_common.run_seat``: one judge run, its ledger entry closed exactly once."""

from __future__ import annotations

import unittest
from unittest import mock

from test_risk_judge import _JudgeCase, answer

from orchestrator import judge_common, risk_judge
from orchestrator.config_common import RISK_JUDGE_ROLE
from orchestrator.providers import get_provider
from orchestrator.providers.base import RunResult
from orchestrator.providers.mock import MockProvider

HEAD = {"round_id": "round-1", "provider": "mock"}


class TestRunSeat(_JudgeCase):
    def seat(self, loaded, book, begin_detail=HEAD, head=HEAD):
        spec = loaded.risk_judge_spec()
        assert spec is not None
        return judge_common.run_seat(
            loaded,
            self.workspace.root,
            book,
            RISK_JUDGE_ROLE,
            get_provider("mock"),
            spec,
            "the prompt",
            begin_detail=begin_detail,
            head=head,
            parse=risk_judge.parse_verdict,
        )

    def test_an_ok_run_is_one_event_with_its_keys_in_order(self):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", answer("high"))
        loaded = self.load()
        book = self.book(loaded)
        seat = self.seat(loaded, book)
        self.assertEqual(seat.status, "ok")
        assert seat.parsed is not None
        self.assertEqual(seat.parsed.risk, "high")
        [event] = self.events()
        self.assertEqual(event["status"], "ok")
        self.assertEqual(
            list(event)[-6:],
            ["round_id", "provider", "model", "judge_status", "duration_seconds", "billed_tokens"],
        )
        self.assertEqual(
            (event["round_id"], event["provider"], event["judge_status"]), ("round-1", "mock", "ok")
        )
        self.assertEqual(event["duration_seconds"], seat.duration)
        self.assertEqual(book.in_flight(), {})

    def test_a_begin_that_raises_ends_nothing(self):
        loaded = self.load()
        book = self.book(loaded)
        with (
            mock.patch.object(book, "begin", side_effect=RuntimeError("ledger fell over")),
            mock.patch.object(book, "end") as ended,
        ):
            with self.assertRaises(judge_common.SeatFailed) as raised:
                self.seat(loaded, book)
        self.assertEqual(raised.exception.error, "RuntimeError: ledger fell over")
        ended.assert_not_called()

    def test_an_end_that_raises_once_is_retried_as_failed(self):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", answer())
        loaded = self.load()
        book = self.book(loaded)
        original = book.end
        calls = []

        def end_once_broken(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError("ledger fell over")
            return original(*args, **kwargs)

        with mock.patch.object(book, "end", side_effect=end_once_broken):
            with self.assertRaises(judge_common.SeatFailed) as raised:
                self.seat(loaded, book)
        self.assertEqual(raised.exception.error, "RuntimeError: ledger fell over")
        self.assertEqual([args[1] for args in calls], ["ok", "failed"])
        self.assertEqual(
            calls[1][2],
            dict(
                HEAD,
                judge_status="failed",
                duration_seconds=calls[0][2]["duration_seconds"],
                error="RuntimeError: ledger fell over",
            ),
        )
        [event] = self.events()
        self.assertEqual((event["status"], event["judge_status"]), ("failed", "failed"))
        self.assertEqual(book.in_flight(), {})

    def test_the_retry_keeps_the_measured_run_time(self):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", answer())
        loaded = self.load()
        book = self.book(loaded)
        original = book.end
        real_run = MockProvider.run
        calls = []

        def measured_run(*args, **kwargs):
            result = real_run(*args, **kwargs)
            result.duration = 12.5
            result.suspended = 2.0
            return result

        def end_once_broken(*args, **kwargs):
            calls.append((args, kwargs))
            if len(calls) == 1:
                raise RuntimeError("ledger fell over")
            return original(*args, **kwargs)

        with mock.patch.object(MockProvider, "run", measured_run):
            with mock.patch.object(book, "end", side_effect=end_once_broken):
                with self.assertRaises(judge_common.SeatFailed):
                    self.seat(loaded, book)
        self.assertEqual(len(calls), 2)
        (_, first), (args, retry) = calls
        self.assertEqual((first["charged_seconds"], first["suspended_seconds"]), (10.5, 2.0))
        self.assertEqual((retry["charged_seconds"], retry["suspended_seconds"]), (10.5, 2.0))
        self.assertEqual(args[1], "failed")
        self.assertEqual(args[2]["duration_seconds"], 12.5)

    def test_both_ends_raising_fail_with_the_first_error(self):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", answer())
        loaded = self.load()
        book = self.book(loaded)
        errors = [RuntimeError("first"), RuntimeError("second")]
        with mock.patch.object(book, "end", side_effect=errors) as ended:
            with self.assertRaises(judge_common.SeatFailed) as raised:
                self.seat(loaded, book)
        self.assertEqual(raised.exception.error, "RuntimeError: first")
        self.assertEqual(ended.call_count, 2)

    def test_an_interrupt_ends_the_entry_once_as_failed_and_goes_on(self):
        loaded = self.load()
        book = self.book(loaded)

        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt

        with mock.patch.object(MockProvider, "run", interrupted):
            with mock.patch.object(book, "end", wraps=book.end) as ended:
                with self.assertRaises(KeyboardInterrupt):
                    self.seat(loaded, book)
        self.assertEqual(ended.call_count, 1)
        self.assertEqual(ended.call_args.args[1:], ("failed", dict(HEAD, judge_status="failed")))
        self.assertNotIn("error", ended.call_args.args[2])
        [event] = self.events()
        self.assertEqual((event["status"], event["judge_status"]), ("failed", "failed"))
        self.assertEqual(book.in_flight(), {})

    def test_an_interrupt_is_not_replaced_by_an_end_that_raises(self):
        loaded = self.load()
        book = self.book(loaded)

        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt

        with mock.patch.object(MockProvider, "run", interrupted):
            with mock.patch.object(book, "end", side_effect=OSError("state.json is locked")) as ended:
                with self.assertRaises(KeyboardInterrupt):
                    self.seat(loaded, book)
        self.assertEqual(ended.call_count, 1)
        self.assertEqual(ended.call_args.args[1], "failed")

    def test_each_entry_gets_its_own_detail(self):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", answer())
        loaded = self.load()
        book = self.book(loaded)
        begin = {"provider": "mock", "resumed": True}
        head = {"provider": "mock"}
        with mock.patch.object(book, "begin", wraps=book.begin) as began:
            self.seat(loaded, book, begin_detail=begin, head=head)
        self.assertEqual(began.call_args.args[:2], (RISK_JUDGE_ROLE, begin))
        [event] = self.events()
        self.assertEqual(event["provider"], "mock")
        self.assertNotIn("resumed", event)

    def assert_one_failed_end(self, loaded, book, message):
        with self.assertRaises(judge_common.SeatFailed) as raised:
            self.seat(loaded, book)
        self.assertEqual(raised.exception.error, "RuntimeError: " + message)
        [event] = self.events()
        self.assertEqual((event["status"], event["judge_status"]), ("failed", "failed"))
        self.assertEqual(event["error"], "RuntimeError: " + message)
        self.assertEqual(book.in_flight(), {})

    def test_a_provider_that_raises_closes_the_entry_as_failed(self):
        loaded = self.load()
        book = self.book(loaded)
        with mock.patch.object(MockProvider, "run", side_effect=RuntimeError("provider broke")):
            self.assert_one_failed_end(loaded, book, "provider broke")

    def assert_run_time_kept(self):
        [event] = self.events()
        self.assertEqual(event["duration_seconds"], 12.5)
        self.assertEqual(event["charged_seconds"], 10.5)
        self.assertEqual(event["suspended_seconds"], 2.0)

    @staticmethod
    def timed_run():
        real_run = MockProvider.run

        def measured_run(*args, **kwargs):
            result = real_run(*args, **kwargs)
            result.duration = 12.5
            result.suspended = 2.0
            return result

        return mock.patch.object(MockProvider, "run", measured_run)

    def test_a_parse_that_raises_closes_the_entry_as_failed(self):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", answer())
        loaded = self.load()
        book = self.book(loaded)
        with self.timed_run():
            with mock.patch.object(risk_judge, "parse_verdict", side_effect=RuntimeError("parse broke")):
                self.assert_one_failed_end(loaded, book, "parse broke")
        self.assert_run_time_kept()

    def test_a_usage_record_that_raises_closes_the_entry_as_failed(self):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", answer())
        loaded = self.load()
        book = self.book(loaded)
        with self.timed_run():
            with mock.patch.object(book, "record_usage", side_effect=RuntimeError("usage broke")):
                self.assert_one_failed_end(loaded, book, "usage broke")
        self.assert_run_time_kept()


class TestRunStatus(unittest.TestCase):
    def test_each_status(self):
        ok = RunResult(True, 0, "{}", "", ["mock"], 1.0)
        self.assertEqual(judge_common.run_status(ok, {}), "ok")
        self.assertEqual(judge_common.run_status(ok, None), "unparsed")
        stalled = RunResult(False, 124, "", "", ["mock"], 1.0, stalled=True)
        self.assertEqual(judge_common.run_status(stalled, None), "stalled")
        timed_out = RunResult(False, 124, "", "", ["mock"], 1.0, timed_out=True)
        self.assertEqual(judge_common.run_status(timed_out, None), "timed_out")
        failed = RunResult(False, 1, "", "first\nlast", ["mock"], 1.0)
        self.assertEqual(judge_common.run_status(failed, None), "failed")
        self.assertEqual(judge_common.failure_detail(failed), "last")
        self.assertEqual(
            judge_common.failure_detail(RunResult(False, 3, "", "", ["mock"], 1.0)), "exit code 3"
        )

    def test_an_error_is_its_type_and_message_redacted(self):
        error = judge_common.error_text(ValueError("token sk-abcdefghijklmnop123"))
        self.assertEqual(error, "ValueError: token [redacted]")


if __name__ == "__main__":
    unittest.main()
