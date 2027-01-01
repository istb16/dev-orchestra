"""Fallbacks: what a failed run of a seat does next, and what ``fallbacks.jsonl`` says of it.

The policy (``fallback.decide`` and ``Chain``) is checked on its own first.
Then the plan's "Expected ``fallbacks.jsonl`` sequences": each row runs a
stage as a user types it, with ``mock`` and ``othermock`` -- the mock under
another name, installed as a user adapter from ``tests/fixtures/fallback/`` --
failing as ``$DEV_ORCHESTRA2_MOCK_FAILURES`` scripts them. Each row checks the
exit, which provider each run of the seat was made on (the mock's trace), the
lines written, that the script was used up, and that no rerun was counted.
"""

from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from typing import Any, ClassVar, Dict, List, Optional, Sequence, Tuple
from unittest import mock

from helpers import CliCase, fixture_text, mock_writing, run_cli
from test_stages_build import ImplementCase
from test_stages_review import NOTE, ReviewCase

from orchestra import cast as cast_mod
from orchestra import (
    casting,
    home_state,
    review,
    stage_runner,
    stages_build,
    stages_design,
    stages_review,
    worktrees,
)
from orchestra import config as config_mod
from orchestra import fallback as fallback_mod
from orchestra import jobs as jobs_mod
from orchestra import ledger as ledger_mod
from orchestra import optimization as opt_mod
from orchestra import workspace as ws
from orchestra.providers import base as provider_base
from orchestra.providers import get_provider
from orchestra.providers import mock as mock_provider

OTHER = "othermock"
THIRD = "thirdmock"

#: A review reply with nothing to report.
CLEAN = "NO_FINDINGS\n"

#: A docs-only change: the ``tests`` seat sits it out.
DOCS = ("README.md", "# App\n\nMore words.\n")


def install_othermock(case: CliCase) -> None:
    """``othermock`` as a user adapter in the test's home, loaded in this process."""
    case.write_user_provider(OTHER, fixture_text("fallback", "othermock.py"))
    case.load_user_providers()
    provider_base.clear_discovery_cache()


def install_thirdmock(case: CliCase) -> None:
    """``thirdmock``, the same adapter under a third name: a vendor only a fallback reaches."""
    install_othermock(case)
    source = fixture_text("fallback", "othermock.py")
    case.write_user_provider(THIRD, source.replace(OTHER, THIRD).replace("OtherMock", "ThirdMock"))
    case.load_user_providers()
    provider_base.clear_discovery_cache()


def script(case: CliCase, failures: Dict[str, List[str]]) -> str:
    """Make each provider's runs fail as ``failures`` lists, one class per run, in order."""
    path = os.path.join(case.tmp, "failures.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(failures, handle)
    case.set_env("DEV_ORCHESTRA2_MOCK_FAILURES", path)
    return path


def script_left(case: CliCase) -> Dict[str, List[str]]:
    """What the script still holds: every class a run has not taken yet."""
    path = os.environ.get("DEV_ORCHESTRA2_MOCK_FAILURES") or ""
    data = ws.read_json(path, {}) if path else {}
    return {name: list(queue) for name, queue in (data or {}).items() if queue}


def lines(case: CliCase) -> List[Dict[str, Any]]:
    return ws.read_jsonl(case.workspace().fallbacks_path)


def shape(line: Dict[str, Any]) -> Tuple[Any, ...]:
    """A line as the plan writes it: (from, to, failure_class, attempts, phase)."""
    return (
        (line.get("from") or {}).get("provider"),
        (line.get("to") or {}).get("provider"),
        line.get("failure_class"),
        line.get("attempts"),
        line.get("phase"),
    )


def runs_of(case: CliCase, role: str) -> List[str]:
    """The provider of each run launched as ``role``, in order (the mock's trace)."""
    return [str(line.get("provider")) for line in case.traced() if line.get("role") == role]


def kinds(case: CliCase) -> List[str]:
    """Every intervention recorded so far, by kind."""
    return [str(record.get("kind")) for record in ws.read_jsonl(case.workspace().interventions_path)]


def charged_runs(case: CliCase) -> Dict[str, int]:
    """How many runs the ledger has charged to each provider (``tokens.by_label``)."""
    loaded = config_mod.load(case.project)
    book = ledger_mod.Ledger(case.workspace(), ledger_mod.budget_settings(loaded.data))
    labels = (book.load().get("tokens") or {}).get("by_label") or {}
    return {str(name): int((account or {}).get("runs") or 0) for name, account in labels.items()}


def more_runs(before: Dict[str, int], after: Dict[str, int]) -> Dict[str, int]:
    """The runs charged between ``before`` and ``after``, per provider; the ones with none left out."""
    found = {name: after.get(name, 0) - before.get(name, 0) for name in set(before) | set(after)}
    return {name: count for name, count in found.items() if count}


# --------------------------------------------------------------------------- the policy


class TestPolicy(unittest.TestCase):
    """``fallback.decide``: the plan's table, at most one retry per seat."""

    def test_reading_roles(self):
        for classes, expected in (
            (["auth"], fallback_mod.SWITCH),
            (["missing"], fallback_mod.SWITCH),
            (["quota"], fallback_mod.SWITCH),
            (["timeout"], fallback_mod.RETRY),
            (["stall"], fallback_mod.RETRY),
            (["crash"], fallback_mod.RETRY),
            (["unparsed"], fallback_mod.REMIND),
            (["timeout", "timeout"], fallback_mod.SWITCH),
            (["unparsed", "crash"], fallback_mod.SWITCH),
            (["timeout", "quota"], fallback_mod.SWITCH),
        ):
            with self.subTest(classes=classes):
                self.assertEqual(fallback_mod.decide(False, classes), expected)

    def test_writing_roles(self):
        for classes, clean, expected in (
            (["auth"], True, fallback_mod.SWITCH),
            (["missing"], True, fallback_mod.SWITCH),
            (["quota"], True, fallback_mod.SWITCH),
            (["quota"], False, fallback_mod.BLOCKED_DIRTY),
            (["timeout"], True, fallback_mod.FAIL),
            (["stall"], True, fallback_mod.FAIL),
            (["crash"], True, fallback_mod.FAIL),
            (["unparsed"], True, fallback_mod.FAIL),
        ):
            with self.subTest(classes=classes, clean=clean):
                self.assertEqual(fallback_mod.decide(True, classes, clean), expected)

    def test_chain_records_the_last_class_and_the_runs_on_the_seat(self):
        seat = {"provider": "mock", "model": None, "fallback": [{"provider": OTHER, "model": None}]}
        chain = fallback_mod.Chain(seat, ["mock", OTHER])
        self.assertEqual(chain.ran("timeout", "slow"), fallback_mod.RETRY)
        self.assertEqual(chain.ran("quota", "limit"), fallback_mod.SWITCH)
        switch = chain.switches[-1]
        self.assertEqual((switch.failure_class, switch.attempts, switch.error), ("quota", 2, "limit"))
        self.assertEqual(chain.seat["provider"], OTHER)
        self.assertEqual(chain.seat["options"], {}, "a fallback run carries no options")
        self.assertEqual(chain.ran("quota"), fallback_mod.FAIL)
        self.assertTrue(chain.exhausted)
        fields = chain.fields()
        self.assertIs(fields["fallbacks_exhausted"], True)
        self.assertEqual([a["class"] for a in fields["attempts"]], ["timeout", "quota", "quota"])

    def test_the_replacement_seat_carries_the_entrys_effort(self):
        # No help can be read here, so Codex gets the form every version takes.
        for provider, version, passed in (
            ("codex", "gpt-6-sol", ["-c", 'model_reasoning_effort="high"']),
            ("claude", "claude-opus-5-6", ["--effort", "high"]),
        ):
            with self.subTest(provider=provider):
                provider_base.clear_discovery_cache()
                self.addCleanup(provider_base.clear_discovery_cache)
                model = {"version": "pinned", "id": version, "effort": "high"}
                seat = {"provider": "mock", "fallback": [{"provider": provider, "model": model}]}
                chain = fallback_mod.Chain(seat, ["mock", provider])
                self.assertEqual(chain.ran("quota"), fallback_mod.SWITCH)
                self.assertEqual(chain.seat["model"], model)
                adapter = get_provider(provider)
                with mock.patch.object(adapter, "_capture", return_value=None):
                    resolved = adapter.resolve_model(chain.seat["model"])
                    command = adapter.command_line(provider_base.MODE_REVIEW, resolved, ".")
                at = command.index(version)
                self.assertEqual(command[at : at + 3], [version, *passed])

    def test_a_vendor_left_out_of_the_allowlist_is_no_fallback(self):
        seat = {"provider": "mock", "fallback": [{"provider": OTHER, "model": None}]}
        chain = fallback_mod.Chain(seat, ["mock"])
        self.assertEqual(chain.ran("auth"), fallback_mod.FAIL)
        self.assertTrue(chain.exhausted)
        self.assertEqual(chain.switches, [])

    def test_a_refused_switch_ends_the_chain_exhausted(self):
        seat = {"provider": "mock", "fallback": [{"provider": OTHER, "model": None}]}
        chain = fallback_mod.Chain(seat, ["mock", OTHER], writes=True)
        self.assertEqual(chain.ran("quota", clean=True), fallback_mod.SWITCH)
        chain.refuse_switch()
        self.assertEqual((chain.seat["provider"], chain.switches, chain.exhausted), ("mock", [], True))

    def test_the_reminder_is_the_sentence_then_the_rule(self):
        self.assertEqual(
            fallback_mod.with_reminder("prompt\n", "RULE\n"),
            "prompt\n\n%s\n\nRULE" % fallback_mod.FORMAT_REMINDER,
        )


def failed(
    stderr: str = "",
    stdout: str = "",
    partial: str = "",
    timed_out: bool = False,
    stalled: bool = False,
    code: int = 1,
    invoked: bool = True,
) -> provider_base.RunResult:
    return provider_base.RunResult(
        False,
        code,
        stdout,
        stderr,
        ["cli"],
        1.0,
        timed_out=timed_out,
        stalled=stalled,
        partial_output=partial,
        invoked=invoked,
    )


class TestClassify(unittest.TestCase):
    """``fallback.classify``, the one classifier of every seat's runs."""

    def test_an_answered_run(self):
        ok = provider_base.RunResult(True, 0, "reply", "", ["cli"], 1.0)
        self.assertEqual(fallback_mod.classify("mock", ok), "")
        self.assertEqual(
            fallback_mod.classify("mock", ok, lambda result: True), provider_base.FAILURE_UNPARSED
        )
        self.assertEqual(fallback_mod.classify("mock", ok, lambda result: False), "")

    def test_an_adapter_that_cannot_be_loaded_is_missing(self):
        self.assertEqual(
            fallback_mod.classify("no-such-provider", failed("x")), provider_base.FAILURE_MISSING
        )

    def test_an_adapter_that_cannot_classify_leaves_a_crash(self):
        provider = get_provider("mock")
        with mock.patch.object(type(provider), "classify_failure", side_effect=RuntimeError("broken")):
            self.assertEqual(fallback_mod.classify(provider, failed("x")), provider_base.FAILURE_CRASH)
            self.assertEqual(fallback_mod.classify("mock", failed("x")), provider_base.FAILURE_CRASH)

    def test_by_name_or_by_adapter_alike(self):
        limit = failed("mock: usage limit reached")
        self.assertEqual(fallback_mod.classify("mock", limit), provider_base.FAILURE_QUOTA)
        self.assertEqual(fallback_mod.classify(get_provider("mock"), limit), provider_base.FAILURE_QUOTA)


class TestProviderClassification(unittest.TestCase):
    """``Provider.classify_failure`` per adapter, on its CLI's error lines only."""

    def classes(self, name: str) -> Dict[str, str]:
        provider = get_provider(name)
        missing = provider_base.MISSING_EXIT
        return {
            "missing": provider.classify_failure(failed("not found", code=missing, invoked=False)),
            "started 127": provider.classify_failure(failed("", code=missing)),
            "timeout": provider.classify_failure(failed("", timed_out=True)),
            "stall": provider.classify_failure(failed("", stalled=True)),
            "stall and timeout": provider.classify_failure(failed("", timed_out=True, stalled=True)),
            "crash": provider.classify_failure(failed("Traceback: boom")),
            "ok": provider.classify_failure(provider_base.RunResult(True, 0, "x", "", ["cli"], 1.0)),
        }

    def test_the_classes_that_are_no_wording(self):
        for name in ("claude", "codex", "mock"):
            with self.subTest(provider=name):
                self.assertEqual(
                    self.classes(name),
                    {
                        "missing": "missing",
                        "started 127": "crash",
                        "timeout": "timeout",
                        "stall": "stall",
                        "stall and timeout": "stall",
                        "crash": "crash",
                        "ok": "",
                    },
                )

    def test_real_wording_on_stderr(self):
        for name, stderr, expected in (
            ("claude", "Claude AI usage limit reached|1767225600", "quota"),
            ("claude", "API Error: 429 rate_limit_error", "quota"),
            ("claude", "API Error: 529 overloaded_error", "quota"),
            ("claude", "Invalid API key · Please run /login", "auth"),
            ("claude", "API Error: 401 authentication_error", "auth"),
            (
                "claude",
                "Failed to authenticate: OAuth session expired and could not be refreshed. Run "
                "`claude auth login` in a terminal on the machine where this ran to sign in again.",
                "auth",
            ),
            ("codex", "ERROR: You've hit your usage limit. Try again later.", "quota"),
            ("codex", "stream error: unexpected status 429 Too Many Requests", "quota"),
            ("codex", "ERROR: exceeded retry limit, last status: 429 Too Many Requests", "quota"),
            ("codex", "You exceeded your current quota, please check your plan", "quota"),
            ("codex", "error: insufficient_quota", "quota"),
            ("codex", "ERROR: unexpected status 401 Unauthorized", "auth"),
            ("codex", "Not logged in. Please run `codex login`", "auth"),
        ):
            with self.subTest(provider=name, stderr=stderr):
                self.assertEqual(get_provider(name).classify_failure(failed(stderr)), expected)

    def test_a_limit_line_beats_a_deadline(self):
        """A CLI that printed a limit and hung retrying was refused, not slow."""
        for name, stderr in (("claude", "usage limit reached"), ("codex", "usage limit reached")):
            with self.subTest(provider=name):
                provider = get_provider(name)
                self.assertEqual(provider.classify_failure(failed(stderr, timed_out=True)), "quota")
                self.assertEqual(provider.classify_failure(failed(stderr, stalled=True)), "quota")

    def test_codex_transcript_on_stderr_is_no_limit(self):
        """Without ``--json`` stderr holds the prompt, the model's text and its commands' output."""
        transcript = (
            "OpenAI Codex v0.140.0\n--------\nmodel: gpt-x\n--------\nuser\nwhy a rate limit?\n"
            "codex\nThe client raises 401 Unauthorized after too many requests.\n"
        )
        provider = get_provider("codex")
        self.assertEqual(provider.classify_failure(failed(transcript, timed_out=True)), "timeout")
        self.assertEqual(provider.classify_failure(failed(transcript)), "crash")
        for line in ("ERROR: You've hit your usage limit.", "2026-12-01T00:00:00Z ERROR codex: usage limit"):
            with self.subTest(line=line):
                self.assertEqual(provider.classify_failure(failed(transcript + line + "\n")), "quota")

    def test_the_models_own_text_is_no_limit(self):
        """A timeout or crash whose reply mentions 429, quota or a rate limit stays what it was."""
        text = (
            "The handler returns 429 when the rate limit is hit; see line 429.\n"
            "It also tracks the per-user quota and the usage limit in quota.py.\n"
            "Not logged in users get a 401 Unauthorized.\n"
        )

        def made(where: str, timed_out: bool = False, stalled: bool = False) -> provider_base.RunResult:
            if where == "stdout":
                return failed(stdout=text, timed_out=timed_out, stalled=stalled)
            return failed(partial=text, timed_out=timed_out, stalled=stalled)

        for name in ("claude", "codex", "mock"):
            provider = get_provider(name)
            for where in ("stdout", "partial"):
                with self.subTest(provider=name, where=where):
                    self.assertEqual(provider.classify_failure(made(where, timed_out=True)), "timeout")
                    self.assertEqual(provider.classify_failure(made(where, stalled=True)), "stall")
                    self.assertEqual(provider.classify_failure(made(where)), "crash")

    def test_a_bare_number_or_word_on_stderr_is_no_limit(self):
        """Anchored: "429" only as a status, "quota" only as exceeded or insufficient."""
        for name, stderr in (
            ("claude", "error in src/app.py line 429: NameError"),
            ("claude", "read 429 files"),
            ("codex", "warning: the quota module could not be imported"),
            ("codex", "processed 429 records"),
        ):
            with self.subTest(provider=name, stderr=stderr):
                self.assertEqual(get_provider(name).classify_failure(failed(stderr)), "crash")

    def test_claudes_error_result_reaches_stderr(self):
        """Claude reports a limit as its ``is_error`` result: ``postprocess`` puts that line on stderr."""
        from orchestra.providers.claude import _answer_from_events

        limit = "Claude AI usage limit reached|1"
        event = {"type": "result", "subtype": "success", "is_error": True, "result": limit}
        text, note = _answer_from_events([event])
        self.assertEqual(text, "Claude AI usage limit reached|1")
        self.assertIn("Claude AI usage limit reached", note)
        self.assertEqual(get_provider("claude").classify_failure(failed(note, stdout=str(text))), "quota")
        plain = {"type": "result", "subtype": "success", "is_error": False, "result": "Done: 429 rate limit"}
        _, quiet = _answer_from_events([plain])
        self.assertEqual(quiet, "")


class TestIgnoredManifest(CliCase):
    """``stage_runner.ignored_manifest`` in each direction, and when it cannot be read."""

    def setUp(self) -> None:
        super().setUp()
        self.write(".gitignore", ".venv/\n.dev-orchestra.yaml\nbuild/\n")
        self.write("build/a.txt", "a\n")
        self.write("build/b.txt", "b\n")

    def manifest(self, skip: Sequence[str] = ()) -> Optional[Dict[str, Any]]:
        """The manifest of ``build/`` (other ignored files of the test's project are not this test's)."""
        found = stage_runner.ignored_manifest(self.project, [], skip)
        return None if found is None else {k: v for k, v in found.items() if k.startswith("build/")}

    def test_each_change_is_seen(self):
        before = self.manifest()
        assert before is not None
        self.assertEqual(set(before), {"build/a.txt", "build/b.txt"})
        self.write("build/a.txt", "a, rewritten longer\n")
        changed = self.manifest()
        assert changed is not None
        self.assertNotEqual(changed["build/a.txt"], before["build/a.txt"])
        self.assertEqual(changed["build/b.txt"], before["build/b.txt"])
        os.remove(os.path.join(self.project, "build", "b.txt"))
        self.assertNotIn("build/b.txt", self.manifest() or {})
        self.write("build/c.txt", "c\n")
        self.assertIn("build/c.txt", self.manifest() or {})

    def test_a_same_size_rewrite_is_seen_by_its_mtime(self):
        """The same number of bytes, only the mtime moved: still a change."""
        path = os.path.join(self.project, "build", "a.txt")
        before = self.manifest()
        assert before is not None
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            old = handle.read()
        with open(path, "wb") as handle:
            handle.write(bytes(b ^ 1 for b in old[:1]) + old[1:])
        stat = os.stat(path)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        self.assertEqual(os.path.getsize(path), size)
        changed = self.manifest()
        assert changed is not None
        self.assertNotEqual(changed["build/a.txt"], before["build/a.txt"])
        self.assertEqual(changed["build/b.txt"], before["build/b.txt"])

    def test_the_runs_own_files_are_skipped(self):
        own = os.path.join(self.project, "build", "a.txt")
        self.assertEqual(set(self.manifest([own]) or {}), {"build/b.txt"})

    def test_a_file_gone_between_the_listing_and_its_lstat(self):
        with mock.patch.object(stage_runner.ws, "git", return_value=(0, "build/gone.txt\0build/a.txt\0", "")):
            found = self.manifest()
        assert found is not None
        self.assertEqual(found["build/gone.txt"], (-1, -1))
        self.assertGreater(found["build/a.txt"][0], 0)

    def test_none_when_it_cannot_be_read(self):
        with mock.patch.object(stage_runner.ws, "git", return_value=(128, "", "fatal: not a git repository")):
            self.assertIsNone(self.manifest())
        with mock.patch.object(stage_runner.os, "lstat", side_effect=PermissionError("denied")):
            self.assertIsNone(self.manifest())


# --------------------------------------------------------------------------- review rows


class FallbackReviewCase(ReviewCase):
    """A code round whose ``correctness`` seat is on ``mock``, with ``fallback: [othermock]``.

    ``othermock`` sits the design review, so it is an allowed vendor of the
    reviewing mode and the code seat's fallback.
    """

    ROLES: ClassVar[Dict[str, Any]] = {"design_reviewer": {"provider": OTHER}}

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        install_othermock(self)
        super().configure(dict(self.ROLES, **(roles or {})), drop, **blocks)

    def round(self, failures: Dict[str, List[str]], change: Tuple[str, str] = DOCS) -> Tuple[int, str]:
        """A change, its test, then ``review`` with ``failures`` scripted: its exit, and its output."""
        self.reply("code_reviewer", CLEAN)
        self.change(*change)
        self.run_tests()
        script(self, failures)
        before = kinds(self)
        code, out, err = self.review()
        self.assertEqual(kinds(self), before, "a fallback is no intervention")
        self.assertEqual(script_left(self), {}, "every scripted failure was used")
        return code, out + err

    def assert_sequence(
        self, code: int, said: str, exit_code: int, providers: List[str], expected: List[Tuple[Any, ...]]
    ) -> List[Dict[str, Any]]:
        self.assertEqual(code, exit_code, said)
        self.assertEqual(runs_of(self, "code_reviewer"), providers)
        found = lines(self)
        self.assertEqual([shape(line) for line in found], expected)
        for line in found:
            self.assertEqual((line["stage"], line["seat"]), ("review", "correctness"))
        return found


class MockSequences(FallbackReviewCase):
    """Rows 1-10, 21 and 22: one ``correctness`` seat, each failure class.

    The ``callers`` seat, which a docs-only change keeps, is left out: each row is one seat's chain.
    """

    def setUp(self) -> None:
        super().setUp()
        real = stages_review.panel

        def without_callers(cast: Dict[str, Any], meta: Dict[str, Any]) -> Any:
            running, skipped = real(cast, meta)
            return [r for r in running if r.get("perspective") != "callers"], skipped

        patcher = mock.patch.object(stages_review, "panel", without_callers)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sequence_per_failure_class(self):
        """Row 1: auth switches at once (rows 2 and 3, missing and quota, below)."""
        code, said = self.round({"mock": ["auth"]})
        found = self.assert_sequence(code, said, 0, ["mock", OTHER], [("mock", OTHER, "auth", 1, "run")])
        self.assertEqual(found[0]["sent"]["scope"], True)
        self.assertEqual(found[0]["diversity"], fallback_mod.DIVERSITY_KEPT)

    def test_row_2_missing(self):
        before = charged_runs(self)
        code, said = self.round({"mock": ["missing"]})
        self.assert_sequence(code, said, 0, ["mock", OTHER], [("mock", OTHER, "missing", 1, "run")])
        # The earlier run started no CLI, so it is not charged (the reviewers run in series here).
        self.assertEqual(more_runs(before, charged_runs(self)), {OTHER: 1})

    def test_a_last_fallback_that_started_nothing_is_not_charged(self):
        """The chain's last run is a missing CLI: the round still saw the change (the first run
        started), but only that first run is charged."""
        before = charged_runs(self)
        code, said = self.round({"mock": ["quota"], OTHER: ["missing"]})
        self.assert_sequence(code, said, 1, ["mock", OTHER], [("mock", OTHER, "quota", 1, "run")])
        self.assertEqual(more_runs(before, charged_runs(self)), {"mock": 1})
        entry = self.events("review")[-1]["reviewers"][0]
        self.assertIs(entry["invoked"], True, "an earlier run of the chain put the change in front of it")

    def test_row_3_quota(self):
        before = charged_runs(self)
        code, said = self.round({"mock": ["quota"]})
        self.assert_sequence(code, said, 0, ["mock", OTHER], [("mock", OTHER, "quota", 1, "run")])
        # The run handed over from is charged too, under its own provider.
        self.assertEqual(more_runs(before, charged_runs(self)), {"mock": 1, OTHER: 1})

    def test_row_4_one_timeout_is_retried_on_the_same_seat(self):
        """Both runs are charged."""
        before = charged_runs(self)
        code, said = self.round({"mock": ["timeout"]})
        self.assert_sequence(code, said, 0, ["mock", "mock"], [])
        models = [line.get("command") for line in self.traced() if line.get("role") == "code_reviewer"]
        self.assertEqual(models[0], models[1], "the retry is the same seat and model")
        self.assertEqual(more_runs(before, charged_runs(self)), {"mock": 2})

    def test_row_5_timeout_twice(self):
        code, said = self.round({"mock": ["timeout", "timeout"]})
        self.assert_sequence(code, said, 0, ["mock", "mock", OTHER], [("mock", OTHER, "timeout", 2, "run")])

    def test_row_6_stall(self):
        code, said = self.round({"mock": ["stall", "stall"]})
        self.assert_sequence(code, said, 0, ["mock", "mock", OTHER], [("mock", OTHER, "stall", 2, "run")])

    def test_row_9_crash(self):
        code, said = self.round({"mock": ["crash", "crash"]})
        self.assert_sequence(code, said, 0, ["mock", "mock", OTHER], [("mock", OTHER, "crash", 2, "run")])

    def reminder(self) -> str:
        loaded = config_mod.load(self.project)
        cap = opt_mod.findings_cap(loaded.review_settings())
        return fallback_mod.reminder(review.render_limits(cap))

    def prompts(self) -> List[str]:
        return [str(line.get("prompt_tail")) for line in self.traced() if line.get("role") == "code_reviewer"]

    def test_row_7_unparsed_is_reminded_once(self):
        code, said = self.round({"mock": ["unparsed"]})
        self.assert_sequence(code, said, 0, ["mock", "mock"], [])
        first, second = self.prompts()
        self.assertNotIn(fallback_mod.FORMAT_REMINDER, first)
        self.assertTrue(second.rstrip("\n").endswith(self.reminder()), second[-400:])

    def test_row_8_unparsed_twice_switches_with_no_reminder(self):
        code, said = self.round({"mock": ["unparsed", "unparsed"]})
        self.assert_sequence(code, said, 0, ["mock", "mock", OTHER], [("mock", OTHER, "unparsed", 2, "run")])
        self.assertNotIn(fallback_mod.FORMAT_REMINDER, self.prompts()[-1])

    def test_row_10_every_fallback_used(self):
        code, said = self.round({"mock": ["quota"], OTHER: ["quota"]})
        self.assert_sequence(code, said, 1, ["mock", OTHER], [("mock", OTHER, "quota", 1, "run")])
        event = self.events("review")[-1]
        self.assertIs(event.get("fallbacks_exhausted"), True)
        before = kinds(self)
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(kinds(self)[len(before) :], ["manual-rerun"])

    def test_row_21_the_last_class_is_recorded(self):
        code, said = self.round({"mock": ["timeout", "quota"]})
        self.assert_sequence(code, said, 0, ["mock", "mock", OTHER], [("mock", OTHER, "quota", 2, "run")])

    def test_row_22_unparsed_then_crash(self):
        code, said = self.round({"mock": ["unparsed", "crash"]})
        self.assert_sequence(code, said, 0, ["mock", "mock", OTHER], [("mock", OTHER, "crash", 2, "run")])
        self.assertTrue(self.prompts()[1].rstrip("\n").endswith(self.reminder()))


class SeveralSeats(FallbackReviewCase):
    """Row 19: one of the seats handed over; the report stays where the round reads it."""

    def test_row_19_one_seat_replaced(self):
        """Whichever seat takes the scripted ``quota`` (the script is one queue for all), it alone is
        handed over: the checks are keyed by the seat the line names, not by run order."""
        code, said = self.round({"mock": ["quota"]}, change=("src/app.py", "print('changed')\n"))
        self.assertEqual(code, 0, said)
        self.assertEqual(sorted(runs_of(self, "code_reviewer")), sorted(["mock", "mock", "mock", OTHER]))
        found = lines(self)
        self.assertEqual([shape(line) for line in found], [("mock", OTHER, "quota", 1, "run")])
        seat = str(found[0]["seat"])
        entries = {str(e.get("id")): e for e in self.events("review")[-1]["reviewers"]}
        self.assertEqual(set(entries), {"mock-correctness", "mock-callers", "mock-tests"})
        replaced = entries["mock-%s" % seat]
        self.assertEqual(replaced["provider"], OTHER)
        self.assertEqual(
            [(a["provider"], a["class"]) for a in replaced["attempts"]], [("mock", "quota"), (OTHER, "ok")]
        )
        for kept in set(entries) - {"mock-%s" % seat}:
            self.assertNotIn("attempts", entries[kept])
            self.assertEqual(entries[kept]["provider"], "mock")
        self.assertTrue(os.path.isfile(self.workspace().reviewer_report_path("mock-%s" % seat)))


class DangerousSeat(CliCase):
    """A dangerous change: the run after a failed Codex one is on opus. No CLI is started."""

    def test_a_dangerous_seat_falls_back_to_opus(self):
        self.start()
        self.fake_clis(claude=True, codex=True)
        cast = cast_mod.load(self.workspace(), home_state.open_store(self.project))
        for stage, name in casting.RAISED_SEATS:
            with self.subTest(stage=stage, name=name):
                casting.add_seat(cast, stage, name, "judge:post", False)
                seat = casting.seat_of(cast, stage, name)
                assert seat is not None
                fallback = {"provider": "claude", "model": {"family": "sonnet", "effort": "high"}}
                seat.update(provider="codex", model={"family": "sol"}, fallback=[fallback])
                cast["judge_points"]["post"] = {"risk": "high"}
                casting.raise_seats(cast)
                fallbacks = fallback_mod.ReviewerFallbacks(
                    self.workspace(), cast, stage, ["codex", "claude"], "RULE"
                )
                step = fallbacks(cast_mod.reviewer_of(stage, seat))
                run = SimpleNamespace(
                    failure_class="quota", error="limit", ran_on=None, snapshot="", change_chars=0
                )
                following = step(run)
                assert following is not None
                reviewer, _reminder = following
                self.assertEqual(reviewer["provider"], "claude")
                adapter = get_provider("claude")
                resolved = adapter.resolve_model(reviewer["model"])
                command = adapter.command_line(provider_base.MODE_REVIEW, resolved, ".")
                self.assertIn("opus", command)
                self.assertNotIn("sonnet", command)
                self.assertEqual(command[command.index("--effort") + 1], "high")
                self.assertEqual(lines(self)[-1]["to"]["model"], {"family": "opus", "effort": "high"})


class DiversityLost(FallbackReviewCase):
    """Row 15: the implementer sits on ``othermock``; once every code seat is handed to it,
    diversity is lost."""

    ROLES: ClassVar[Dict[str, Any]] = {
        "design_reviewer": {"provider": OTHER},
        "implementer": {"provider": OTHER},
    }

    def test_row_15_lost_and_shown_at_accept(self):
        code, said = self.round({"mock": ["quota"] * 3}, change=("src/app.py", "print('changed')\n"))
        self.assertEqual(code, 0, said)
        found = lines(self)
        # Seat-keyed, not by order: the first two handed over keep diversity (one is still on
        # mock), the last loses it, whichever of them that is.
        self.assertEqual(sorted(line["seat"] for line in found), ["callers", "correctness", "tests"])
        self.assertEqual(
            [line["diversity"] for line in found],
            [fallback_mod.DIVERSITY_KEPT, fallback_mod.DIVERSITY_KEPT, fallback_mod.DIVERSITY_LOST],
        )
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIn("diversity lost after a fallback to %s" % OTHER, err)


# --------------------------------------------------------------------------- writing rows


def unresolvable(*names: str) -> Any:
    """The providers ``names`` resolve no model."""
    real = mock_provider.MockProvider.resolve_latest

    def resolve(provider: Any, family: str) -> Any:
        if provider.name in names:
            raise provider_base.ModelResolutionError("no such model")
        return real(provider, family)

    return mock.patch.object(mock_provider.MockProvider, "resolve_latest", resolve)


def guarded_once() -> Any:
    """The guard lets one writing run through, and refuses the next."""
    real = stage_runner.guarded
    calls: List[int] = []

    def guarded(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) > 1:
            raise stage_runner.GuardError("cannot guard")
        return real(*args, **kwargs)

    return mock.patch.object(stage_runner, "guarded", side_effect=guarded)


class FallbackImplementCase(ImplementCase):
    """The implementer on ``mock``; ``othermock`` sits the fixer, so it is the implementer's fallback."""

    ROLES: ClassVar[Dict[str, Any]] = {"fixer": {"provider": OTHER}}

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        install_othermock(self)
        super().configure(dict(self.ROLES, **(roles or {})), drop, **blocks)

    def ran(self, failures: Dict[str, List[str]], *argv: str) -> Tuple[int, str]:
        script(self, failures)
        code, out, err, _ = self.implement(*argv)
        self.assertEqual(script_left(self), {}, "every scripted failure was used")
        self.assertNotIn("manual-rerun", kinds(self))
        return code, out + err

    def app(self) -> str:
        return ws.read_text(os.path.join(self.project, "src", "app.py"))


class WritingSequences(FallbackImplementCase):
    """Rows 11-13b: the implementer in place."""

    def test_row_11_a_clean_quota_switches(self):
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        code, said = self.ran({"mock": ["quota"]})
        self.assertEqual(code, 0, said)
        self.assertEqual(runs_of(self, "implementer"), ["mock", OTHER])
        found = lines(self)
        self.assertEqual([shape(line) for line in found], [("mock", OTHER, "quota", 1, "run")])
        self.assertEqual((found[0]["stage"], found[0]["seat"]), ("implement", "implementer"))
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event["changed"]), ("ok", ["src/app.py"]))
        self.assertEqual([a["class"] for a in event["attempts"]], ["quota", "ok"])
        self.assertEqual(self.app(), "print('changed')\n")

    def test_row_12_a_timeout_fails(self):
        self.approve()
        code, said = self.ran({"mock": ["timeout"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(runs_of(self, "implementer"), ["mock"])
        self.assertEqual(lines(self), [])
        event = self.events("implementer")[-1]
        self.assertEqual(event["status"], "failed")
        self.assertNotIn("fallbacks_exhausted", event)

    def test_row_13_quota_after_an_edit_is_blocked_dirty(self):
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('half')\n"})
        code, said = self.ran({"mock": ["quota-after-edit"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(runs_of(self, "implementer"), ["mock"])
        self.assertEqual(lines(self), [])
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event.get("fallback")), ("failed", fallback_mod.BLOCKED_DIRTY))
        self.assertEqual(self.app(), "print('half')\n", "the tree is left as the run left it")

    def test_row_13b_an_ignored_file_written_is_blocked_dirty(self):
        self.write(".gitignore", ".venv/\n.dev-orchestra.yaml\nbuild/\n")
        self.commit_all("ignore build")
        self.approve()
        self.edits("implementer", files={"build/out.txt": "made\n"})
        code, said = self.ran({"mock": ["quota-after-edit"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(lines(self), [])
        self.assertEqual(self.events("implementer")[-1].get("fallback"), fallback_mod.BLOCKED_DIRTY)

    def ignored_build(self) -> str:
        """``build/`` ignored and committed so, with ``build/out.txt`` already there before the run."""
        self.write(".gitignore", ".venv/\n.dev-orchestra.yaml\nbuild/\n")
        self.commit_all("ignore build")
        self.write("build/out.txt", "made before the run\n")
        return os.path.join(self.project, "build", "out.txt")

    def test_row_13c_an_ignored_file_rewritten_is_blocked_dirty(self):
        """A pre-existing ignored file changed (size and mtime) is no clean tree."""
        path = self.ignored_build()
        self.approve()
        self.edits("implementer", files={"build/out.txt": "rewritten by the run, longer than before\n"})
        code, said = self.ran({"mock": ["quota-after-edit"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(runs_of(self, "implementer"), ["mock"])
        self.assertEqual(lines(self), [])
        self.assertEqual(self.events("implementer")[-1].get("fallback"), fallback_mod.BLOCKED_DIRTY)
        self.assertEqual(ws.read_text(path), "rewritten by the run, longer than before\n")

    def test_row_13d_an_ignored_file_deleted_is_blocked_dirty(self):
        """A pre-existing ignored file removed by the run is no clean tree either."""
        path = self.ignored_build()
        self.approve()
        self.edits("implementer", delete=["build/out.txt"])
        code, said = self.ran({"mock": ["quota-after-edit"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(lines(self), [])
        self.assertEqual(self.events("implementer")[-1].get("fallback"), fallback_mod.BLOCKED_DIRTY)
        self.assertFalse(os.path.exists(path))

    def test_a_fallback_that_cannot_launch_ends_the_chain(self):
        """The fallback's ``launch_problems`` refuses it: exhausted, no line, the tree as it was."""
        self.approve()
        real = stages_build.launch_problems

        def refuse_other(provider: Any, *args: Any, **kwargs: Any) -> List[str]:
            if getattr(provider, "name", "") == OTHER:
                return ["no sandbox here"]
            return real(provider, *args, **kwargs)

        with mock.patch.object(stages_build, "launch_problems", side_effect=refuse_other):
            code, said = self.ran({"mock": ["quota"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(runs_of(self, "implementer"), ["mock"])
        self.assertEqual(lines(self), [])
        self.assertIn("the implementer's fallback to %s cannot run: no sandbox here" % OTHER, said)
        event = self.events("implementer")[-1]
        self.assertEqual(event["status"], "failed")
        self.assertIs(event.get("fallbacks_exhausted"), True)
        self.assertNotIn("attempts", event, "one run was made")
        self.assertEqual(self.app(), "print('app')\n")

    def test_a_model_that_cannot_be_resolved_switches(self):
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        with unresolvable("mock"):
            code, said = self.ran({})
        self.assertEqual(code, 0, said)
        self.assertEqual(runs_of(self, "implementer"), [OTHER])
        self.assertEqual([shape(line) for line in lines(self)], [("mock", OTHER, "missing", 1, "run")])
        self.assertEqual([a["class"] for a in self.events("implementer")[-1]["attempts"]], ["missing", "ok"])
        self.assertEqual(self.app(), "print('changed')\n")

    def spent(self) -> Tuple[int, int]:
        """The implementer's attempts and the delegated runs the ledger holds."""
        found = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({})).load()
        return (found.get("attempts") or {}).get("implementer", 0), found.get("total_delegated_runs") or 0

    def test_a_guard_error_on_the_fallback_records_the_run_before_it(self):
        self.approve()
        before = charged_runs(self)
        with guarded_once():
            code, said = self.ran({"mock": ["quota"]})
        self.assertEqual(code, 1, said)
        self.assertIn("the implementer's fallback to %s cannot run: cannot guard" % OTHER, said)
        event = self.events("implementer")[-1]
        self.assertEqual((event["status"], event["provider"]), ("failed", "mock"))
        self.assertIs(event.get("fallbacks_exhausted"), True)
        self.assertEqual(self.spent(), (1, 1))
        self.assertEqual(more_runs(before, charged_runs(self)), {"mock": 1})

    def test_a_guard_error_after_no_launch_gives_the_attempt_back(self):
        self.approve()
        with unresolvable("mock"), guarded_once():
            code, said = self.ran({})
        self.assertEqual(code, 2, said)
        self.assertEqual(self.spent(), (0, 0))
        self.assertEqual(self.events("implementer"), [])

    def test_every_fallback_used_by_a_writing_seat(self):
        self.approve()
        code, said = self.ran({"mock": ["quota"], OTHER: ["quota"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(runs_of(self, "implementer"), ["mock", OTHER])
        self.assertEqual([shape(line) for line in lines(self)], [("mock", OTHER, "quota", 1, "run")])
        self.assertIs(self.events("implementer")[-1].get("fallbacks_exhausted"), True)

    def test_row_11d_a_detached_job_with_its_workspace_ignored(self):
        """Row 11d: the job's own files under an ignored ``.ai/`` do not dirty the manifest."""
        self.write(".gitignore", ".venv/\n.dev-orchestra.yaml\n.ai/\n")
        self.commit_all("ignore .ai")
        self.approve()
        self.edits("implementer", files={"src/app.py": "print('changed')\n"})
        code, said = self.ran({"mock": ["quota"]}, "--detach")
        self.assertEqual(code, 0, said)
        job = jobs_mod.list_jobs(self.workspace())[-1]
        self.assertEqual(job.get("stage_exit"), 0, job)
        found = lines(self)
        self.assertEqual([shape(line) for line in found], [("mock", OTHER, "quota", 1, "run")])
        self.assertEqual(found[0]["job"], job["id"])
        self.assertEqual(self.app(), "print('changed')\n")


class FixSequences(FallbackImplementCase):
    """Rows 16 and 17: the fixer on ``mock``, ``othermock`` sitting the implementer."""

    ROLES: ClassVar[Dict[str, Any]] = {"implementer": {"provider": OTHER}}

    def fix_ready(self) -> None:
        self.approve()
        self.code_report(
            [
                {
                    "id": "F1",
                    "severity": "high",
                    "triage": "accepted",
                    "title": "t",
                    "file": "src/app.py",
                    "triage_note": "Print the right thing.",
                }
            ]
        )
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})

    def fix(self, failures: Dict[str, List[str]]) -> Tuple[int, str]:
        script(self, failures)
        with mock_writing():
            code, out, err = run_cli("fix")
        self.assertEqual(script_left(self), {})
        self.assertNotIn("manual-rerun", kinds(self))
        return code, out + err

    def test_row_16_a_fresh_worktree_for_the_fallback(self):
        self.fix_ready()
        code, said = self.fix({"mock": ["quota"]})
        self.assertEqual(code, 0, said)
        self.assertEqual(runs_of(self, "fixer"), ["mock", OTHER])
        found = lines(self)
        self.assertEqual([shape(line) for line in found], [("mock", OTHER, "quota", 1, "run")])
        self.assertEqual((found[0]["stage"], found[0]["seat"]), ("fix", "fixer"))
        self.assertEqual(self.app(), "print('fixed')\n")
        self.assertEqual(self.worktree_dirs(), [])

    def test_a_fallback_worktree_that_cannot_be_made(self):
        """The fresh worktree for the fallback fails: the chain ends exhausted, nothing is left."""
        self.fix_ready()
        real = worktrees.create
        made: List[str] = []

        def create(*args: Any, **kwargs: Any) -> Any:
            made.append("x")
            if len(made) > 1:
                raise worktrees.WorktreeError("no room for another worktree")
            return real(*args, **kwargs)

        with mock.patch.object(worktrees, "create", side_effect=create):
            code, said = self.fix({"mock": ["quota"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(len(made), 2)
        self.assertEqual(runs_of(self, "fixer"), ["mock"])
        self.assertEqual(lines(self), [])
        self.assertIn("no worktree could be made for the fallback: no room for another worktree", said)
        event = self.events("review_fixer")[-1]
        self.assertEqual(event["status"], "failed")
        self.assertIs(event.get("fallbacks_exhausted"), True)
        self.assertNotIn("worktree_kept", event)
        self.assertEqual(self.app(), "print('app')\n", "nothing was applied")
        self.assertEqual(self.worktree_dirs(), [], "the first worktree went before the second was tried")

    def test_a_guard_error_on_the_fallback_leaves_no_worktree(self):
        """The fallback's run cannot be guarded after ``prepare`` made it a fresh worktree: the fix
        failed on the run before it, and that fresh worktree is removed as well."""
        self.fix_ready()
        with guarded_once() as guarded:
            code, said = self.fix({"mock": ["quota"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(guarded.call_count, 2)
        self.assertEqual(runs_of(self, "fixer"), ["mock"])
        self.assertIn("the fixer's fallback to %s cannot run: cannot guard" % OTHER, said)
        event = self.events("review_fixer")[-1]
        self.assertEqual((event["status"], event["provider"]), ("failed", "mock"))
        self.assertEqual(self.app(), "print('app')\n", "nothing was applied")
        self.assertEqual(self.worktree_dirs(), [], "the fresh worktree went too")

    def test_a_model_no_seat_can_resolve_fails_the_fix_and_leaves_no_worktree(self):
        self.fix_ready()
        with unresolvable("mock", OTHER):
            code, said = self.fix({})
        self.assertEqual(code, 1, said)
        self.assertIn("the fixer failed: no such model", said)
        event = self.events("review_fixer")[-1]
        self.assertEqual(
            (event["status"], [a["class"] for a in event["attempts"]]), ("failed", ["missing"] * 2)
        )
        self.assertEqual(self.worktree_dirs(), [])

    def test_row_17_quota_after_an_edit_keeps_the_worktree(self):
        self.fix_ready()
        code, said = self.fix({"mock": ["quota-after-edit"]})
        self.assertEqual(code, 1, said)
        self.assertEqual(runs_of(self, "fixer"), ["mock"])
        self.assertEqual(lines(self), [])
        self.assertEqual(self.app(), "print('app')\n", "nothing was applied")
        self.assertEqual(self.worktree_dirs(), ["fix-r1"])
        event = self.events("review_fixer")[-1]
        self.assertEqual((event["status"], event.get("fallback")), ("failed", fallback_mod.BLOCKED_DIRTY))


# --------------------------------------------------------------------------- design and preflight


class DesignSequence(CliCase):
    """Row 18: the architect through ``run_seat``; ``othermock`` sits the questioner."""

    ROLES: ClassVar[Dict[str, Any]] = {"questioner": {"provider": OTHER}}

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        install_othermock(self)
        super().configure(dict(self.ROLES, **(roles or {})), drop, **blocks)

    def start(self) -> None:
        """A cast without the casting judge, so the scripted failures are the architect's."""
        super().start()
        store = home_state.open_store(self.project)
        cast = cast_mod.load(self.workspace(), store)
        changed = dict(cast, bench=dict(cast["bench"], judge={}))
        cast_mod.replace(self.workspace(), store, changed, cast_mod.sha_of(cast))

    def test_row_18_the_plan_is_the_fallbacks_reply(self):
        self.start()
        plan = "# Plan\n\nWritten after the fallback.\n"
        self.reply("architect", plan)
        script(self, {"mock": ["auth"]})
        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(script_left(self), {})
        self.assertEqual(runs_of(self, "architect"), ["mock", OTHER])
        found = lines(self)
        self.assertEqual([shape(line) for line in found], [("mock", OTHER, "auth", 1, "run")])
        self.assertEqual((found[0]["stage"], found[0]["seat"]), ("design", "architect"))
        self.assertEqual(ws.read_text(self.workspace().plan_path), plan)
        state = self.workspace().read_state()
        # The design stage records its event under its role's name (pipeline.CAST_EVENTS).
        events = [e for e in state.get("events") or [] if e.get("stage") == "architect"]
        self.assertEqual(events[-1]["status"], "ok")
        self.assertNotIn("fallbacks_exhausted", events[-1])

    def test_a_missing_architect_is_not_charged(self):
        """An earlier run that started no CLI is no run in the ledger; the fallback's is."""
        self.start()
        self.reply("architect", "# Plan\n\nWritten after the fallback.\n")
        before = charged_runs(self)
        script(self, {"mock": ["missing"]})
        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(script_left(self), {})
        self.assertEqual([shape(line) for line in lines(self)], [("mock", OTHER, "missing", 1, "run")])
        self.assertEqual(more_runs(before, charged_runs(self)), {OTHER: 1})

    def prompts(self, role: str) -> List[str]:
        return [str(line.get("prompt_tail")) for line in self.traced() if line.get("role") == role]

    def test_an_unparsed_plan_is_reminded_once_on_the_same_seat(self):
        """A reply with no Markdown heading: the same seat again, its prompt ending with the reminder."""
        self.start()
        plan = "# Plan\n\nThe second answer has a heading.\n"
        self.reply("architect", plan)
        before = charged_runs(self)
        script(self, {"mock": ["unparsed"]})
        code, out, err = run_cli("design")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(script_left(self), {})
        self.assertEqual(runs_of(self, "architect"), ["mock", "mock"])
        self.assertEqual(lines(self), [])
        first, second = self.prompts("architect")
        self.assertNotIn(fallback_mod.FORMAT_REMINDER, first)
        reminder = fallback_mod.reminder(stages_design.ARCHITECT_RULE)
        self.assertTrue(second.rstrip("\n").endswith(reminder), second[-400:])
        self.assertEqual(ws.read_text(self.workspace().plan_path), plan)
        self.assertEqual(more_runs(before, charged_runs(self)), {"mock": 2})

    def test_an_unparsed_plan_everywhere_fails_and_says_so(self):
        """Every seat's two replies unreadable: exhausted, the plan left alone, and why on stderr."""
        self.start()
        before = charged_runs(self)
        script(self, {"mock": ["unparsed", "unparsed"], OTHER: ["unparsed", "unparsed"]})
        code, out, err = run_cli("design")
        self.assertEqual(code, 1, out + err)
        self.assertEqual(script_left(self), {})
        self.assertEqual(runs_of(self, "architect"), ["mock", "mock", OTHER, OTHER])
        self.assertEqual([shape(line) for line in lines(self)], [("mock", OTHER, "unparsed", 2, "run")])
        self.assertIn("printed no plan (no Markdown heading)", err)
        self.assertFalse(os.path.exists(self.workspace().plan_path))
        events = [
            e for e in self.workspace().read_state().get("events") or [] if e.get("stage") == "architect"
        ]
        self.assertIs(events[-1].get("fallbacks_exhausted"), True)
        self.assertEqual(
            [a["class"] for a in events[-1]["attempts"]], ["unparsed", "unparsed", "unparsed", "unparsed"]
        )
        # Every run charged, each under the provider it was made on.
        self.assertEqual(more_runs(before, charged_runs(self)), {"mock": 2, OTHER: 2})

    def test_the_questioner_falls_back_on_quota(self):
        """``questions ask`` through ``run_seat_falling_back``: the questioner on ``othermock`` hands over."""
        self.start()
        self.reply("questioner", "No questions.\n")
        before = charged_runs(self)
        script(self, {OTHER: ["quota"]})
        code, out, err = run_cli("questions", "ask")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(script_left(self), {})
        self.assertEqual(runs_of(self, "questioner"), [OTHER, "mock"])
        found = lines(self)
        self.assertEqual([shape(line) for line in found], [(OTHER, "mock", "quota", 1, "run")])
        self.assertEqual((found[0]["stage"], found[0]["seat"]), ("questions", "questioner"))
        self.assertEqual(more_runs(before, charged_runs(self)), {OTHER: 1, "mock": 1})

    def test_an_unreadable_question_reply_is_reminded_then_switched(self):
        """``questions_unreadable`` refuses a reply with no ``## Question`` block: the same seat
        again with the questioner's rule as a reminder; a second unreadable reply moves the seat."""
        self.start()
        self.reply("questioner", "No questions.\n")
        script(self, {OTHER: ["unparsed"]})
        code, out, err = run_cli("questions", "ask")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(script_left(self), {})
        self.assertEqual(runs_of(self, "questioner"), [OTHER, OTHER])
        self.assertEqual(lines(self), [])
        first, second = self.prompts("questioner")
        self.assertNotIn(fallback_mod.FORMAT_REMINDER, first)
        reminder = fallback_mod.reminder(stages_design.QUESTIONER_RULE)
        self.assertTrue(second.rstrip("\n").endswith(reminder), second[-400:])

    def test_two_unreadable_question_replies_switch_the_seat(self):
        self.start()
        self.reply("questioner", "No questions.\n")
        script(self, {OTHER: ["unparsed", "unparsed"]})
        code, out, err = run_cli("questions", "ask")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(script_left(self), {})
        self.assertEqual(runs_of(self, "questioner"), [OTHER, OTHER, "mock"])
        found = lines(self)
        self.assertEqual([shape(line) for line in found], [(OTHER, "mock", "unparsed", 2, "run")])
        self.assertEqual((found[0]["stage"], found[0]["seat"]), ("questions", "questioner"))


class PreflightSequences(CliCase):
    """Rows 14 and 20: seats ``start`` gave another vendor, one ``preflight`` line each."""

    #: The roles rows 14 and 14b seat on ``othermock``: every one but the code reviewer.
    ON_OTHER: ClassVar[Dict[str, Any]] = {
        role: {"provider": OTHER}
        for role in ("architect", "questioner", "implementer", "fixer", "design_reviewer", "fix_checker")
    }

    def setUp(self) -> None:
        super().setUp()
        install_othermock(self)

    def cast(self) -> Dict[str, Any]:
        return cast_mod.load(self.workspace(), home_state.open_store(self.project))

    def test_row_14_a_rejected_credential(self):
        self.configure(
            roles=self.ON_OTHER,
            drop=("code_reviewer",),
            reviewers=[{"id": "c1", "provider": "mock"}, {"id": "c2", "provider": OTHER}],
        )
        self.set_env("DEV_ORCHESTRA2_MOCK_AUTH", json.dumps({"mock": "rejected"}))
        self.start()
        found = lines(self)
        # One line per replaced seat: the design review borrows its correctness seat from the code
        # panel (cast.BORROWS_FROM), so mock's refusal replaces that seat too. The code panel's two
        # seats fill three perspectives: tests sat on the correctness seat, callers on c2.
        self.assertEqual([shape(line) for line in found], [("mock", OTHER, "auth", 0, "preflight")] * 3)
        self.assertEqual(
            [(line["stage"], line["seat"]) for line in found],
            [("design_review", "correctness"), ("review", "correctness"), ("review", "tests")],
        )
        correctness = cast_mod.seats(self.cast(), "review")[0]
        self.assertEqual(correctness["provider"], OTHER)
        self.assertEqual(correctness["vendor"]["diversity"], "lost", "computed on the final seats")
        self.assertEqual(self.traced(), [], "a probe is no run")

    def test_row_14b_a_move_to_a_seated_vendor_passes_an_allowlist_without_it(self):
        """``othermock`` already holds every writing role and the ``c2`` seat: moving the ``c1`` seat
        to it sends code nowhere the configured cast does not, so ``fallback_allow: [mock]`` does
        not refuse ``start``; the move is recorded."""
        self.configure(
            roles=self.ON_OTHER,
            drop=("code_reviewer",),
            reviewers=[{"id": "c1", "provider": "mock"}, {"id": "c2", "provider": OTHER}],
            providers={"fallback_allow": ["mock"]},
        )
        self.set_env("DEV_ORCHESTRA2_MOCK_AUTH", json.dumps({"mock": "rejected"}))
        code, out, err = run_cli("start", "--request", self.request_file)
        self.assertEqual(code, 0, out + err)
        moved = [("mock", OTHER, "auth", 0, "preflight")] * 3
        self.assertEqual([shape(line) for line in lines(self)], moved)
        self.assertEqual(cast_mod.seats(self.cast(), "review")[0]["provider"], OTHER)

    def configure_third(self, allow: List[str]) -> None:
        """The writing roles on ``othermock``; the code panel three ``mock`` seats and a ``thirdmock`` one
        no seat of the configured cast takes (three perspectives, all on ``mock``)."""
        install_thirdmock(self)
        self.configure(
            roles=self.ON_OTHER,
            drop=("code_reviewer",),
            reviewers=[
                {"id": "c1", "provider": "mock"},
                {"id": "c2", "provider": "mock"},
                {"id": "c3", "provider": "mock"},
                {"id": "c4", "provider": THIRD},
            ],
            providers={"fallback_allow": allow},
        )

    def assert_refused(self, code: int, out: str, err: str) -> None:
        self.assertEqual(code, 2, out + err)
        self.assertIn("review correctness: mock is unavailable (", err)
        said = "the seat would move to %s, which providers.fallback_allow does not allow" % THIRD
        self.assertIn(said, err)
        self.assertEqual(lines(self), [])
        self.assertFalse(os.path.exists(cast_mod.cast_path(self.workspace())))
        self.assertEqual(self.traced(), [])

    def test_row_14b_a_rejected_login_the_allowlist_refuses(self):
        """A seat the preflight would move to a vendor ``providers.fallback_allow`` leaves out and no
        configured seat uses refuses ``start``: no cast, no line, nothing sent anywhere."""
        self.configure_third(["mock", OTHER])
        self.set_env("DEV_ORCHESTRA2_MOCK_AUTH", json.dumps({"mock": "rejected"}))
        code, out, err = run_cli("start", "--request", self.request_file)
        self.assert_refused(code, out, err)
        self.assertIn("(mock: preflight: rejected)", err)

    def test_row_14b_a_missing_executable_the_allowlist_refuses(self):
        """The same move for a ``mock`` CLI that is not installed: refused whatever the class."""
        self.configure_third(["mock", OTHER])
        mock_type = type(get_provider("mock"))
        which = mock_type.which

        def only_mock_missing(provider: Any) -> Any:
            return None if provider.name == "mock" else which(provider)

        with mock.patch.object(mock_type, "which", only_mock_missing):
            provider_base.clear_discovery_cache()
            code, out, err = run_cli("start", "--request", self.request_file)
        provider_base.clear_discovery_cache()
        self.assert_refused(code, out, err)

    def test_row_14b_a_move_the_allowlist_names_is_recorded(self):
        """With ``thirdmock`` allowed the same rejected login moves the seats and ``start`` succeeds."""
        self.configure_third(["mock", OTHER, THIRD])
        self.set_env("DEV_ORCHESTRA2_MOCK_AUTH", json.dumps({"mock": "rejected"}))
        code, out, err = run_cli("start", "--request", self.request_file)
        self.assertEqual(code, 0, out + err)
        found = lines(self)
        self.assertTrue(found)
        self.assertEqual({shape(line) for line in found}, {("mock", THIRD, "auth", 0, "preflight")})
        self.assertEqual(cast_mod.seats(self.cast(), "review")[0]["provider"], THIRD)

    def test_row_14b_a_single_seat_role_on_the_refused_vendor(self):
        """The architect has no second seat to move to: ``start`` refuses, whatever the allowlist."""
        install_thirdmock(self)
        self.configure(
            roles={"questioner": {"provider": OTHER}},
            providers={"fallback_allow": ["mock", OTHER, THIRD]},
        )
        self.set_env("DEV_ORCHESTRA2_MOCK_AUTH", json.dumps({"mock": "rejected"}))
        code, out, err = run_cli("start", "--request", self.request_file)
        self.assertEqual(code, 2, out + err)
        self.assertIn("design: no available architect seat", err)
        self.assertEqual(lines(self), [])
        self.assertFalse(os.path.exists(cast_mod.cast_path(self.workspace())))

    def test_row_20_a_missing_executable(self):
        """The vendors are swapped, and the seat is a reviewer's: only a reviewing stage has a second
        seat to take a missing one's place."""
        self.configure(
            drop=("code_reviewer",),
            reviewers=[{"id": "c1", "provider": OTHER}, {"id": "c2", "provider": "mock"}],
        )
        other = type(get_provider(OTHER))
        with mock.patch.object(other, "which", lambda self: None):
            provider_base.clear_discovery_cache()
            self.start()
        found = lines(self)
        # As in row 14, the design review's correctness seat is borrowed from the code panel.
        self.assertEqual([shape(line) for line in found], [(OTHER, "mock", "missing", 0, "preflight")] * 3)
        self.assertEqual(
            [(line["stage"], line["seat"]) for line in found],
            [("design_review", "correctness"), ("review", "correctness"), ("review", "tests")],
        )
        self.assertEqual(cast_mod.seats(self.cast(), "review")[0]["provider"], "mock")

    def test_start_and_status_print_where_code_may_go(self):
        """The default allowlist is every vendor the configuration seats in a role of the cast, in the
        order first named; a role no stage runs (a judge's built-in default) adds none."""
        self.configure(roles={"questioner": {"provider": OTHER}})
        self.assertEqual(cast_mod.fallback_allow(config_mod.load(self.project)), ["mock", OTHER])
        said = cast_mod.allowlist_text(["mock", OTHER])
        code, out, err = run_cli("start", "--request", self.request_file)
        self.assertEqual(code, 0, out + err)
        self.assertIn(said, out)
        code, out, err = run_cli("status")
        self.assertEqual(code, 0, out + err)
        self.assertIn(said, out)


if __name__ == "__main__":
    unittest.main()
