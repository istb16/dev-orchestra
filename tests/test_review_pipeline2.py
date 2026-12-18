"""1.x's review tests, rewritten for 2.0's commands (T2 PR 2, part D: plan section 7).

1.x drove a code round through ``review snapshot``, ``review run``,
``review show``, ``review consolidate``, ``review fix-brief``, ``config set``,
``reviewer add`` and ``state record``, none of which 2.0 has. Each class here
checks what a 1.x class checked -- the same behaviour -- through 2.0's
``review``, ``triage``, ``fix``, ``test``, ``accept``, ``status --json`` and
``design review``, with every seat on ``mock`` and the settings in the global
configuration (``CliCase.configure``). Each class names the 1.x class it
answers; ``tests/removed_from_main.txt`` names, for each 1.x test, the test
here (or elsewhere) that checks its behaviour now, or why 2.0 leaves it out.

What 2.0 deliberately does not have is not rewritten: the panel gate and
order, ``--only``, ``--force``, ``--iteration``, the scorecard, the risk
judge, the progress lines, ``review status``'s advice, ``config set`` and
``reviewer add``.
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import os
import threading
import time
import unittest
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest import mock

from helpers import mock_writing, run_cli, spend_the_runtime_budget
from test_design_review import PLAN, DesignReviewCase
from test_review_pre_existing import REPORT
from test_stages_review import FINDING, ReviewCase

from orchestra import (
    commands,
    instructions,
    interventions,
    next_steps,
    prompts,
    records,
    review,
    review_consolidation,
    review_fanout,
)
from orchestra import config as config_mod
from orchestra import ledger as ledger_mod
from orchestra import optimization as opt_mod
from orchestra import workspace as ws
from orchestra.config_common import KNOWN_ROLES
from orchestra.providers.mock import MockProvider
from orchestra.review_common import DESIGN_ROLE_GUIDANCE, ROLE_GUIDANCE

LOW_FINDING = FINDING.replace("Severity: high", "Severity: low")

#: A second finding at another place, so a round has two to triage.
OTHER_FINDING = """## Finding
- Severity: high
- File: src/other.py
- Line: 3
- Category: correctness
- Problem: the other file drops the last line
- Impact: the output is cut short
- Evidence: src/other.py:3
- Recommended fix: keep the last line
"""

#: The fix the mock fixer writes, each time a different text so each fix is a change.
FIXED = "print('fixed %d')\n"


def findings_reply(count: int) -> str:
    """``count`` high findings, each in its own file, as one reviewer's reply."""
    return "".join(
        FINDING.replace("src/app.py", "src/f%d.py" % index).replace(
            "it prints the wrong word", "problem number %d" % index
        )
        for index in range(count)
    )


class _Prompts:
    """Every prompt a mock run was given in this process, with the role it was launched as."""

    def __init__(self) -> None:
        self.runs: List[Tuple[str, Optional[str]]] = []

    def of(self, role: str) -> List[str]:
        return [prompt for prompt, launched in self.runs if launched == role]


@contextlib.contextmanager
def recorded_prompts() -> Iterator[_Prompts]:
    found = _Prompts()
    original = MockProvider.run

    def recording(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
        found.runs.append((prompt, kwargs.get("role")))
        return original(provider, prompt, *args, **kwargs)

    with mock.patch.object(MockProvider, "run", recording):
        yield found


@contextlib.contextmanager
def captured_fan_out(workspace: ws.Workspace) -> Iterator[Dict[str, Any]]:
    """Stop the round at the fan-out, keeping what it was called with (1.x ``capture_run_reviews``).

    The arguments are bound against ``review_fanout.run_reviews``'s own
    signature with its defaults applied, the options flattened beside the
    reviewers, so what is pinned is what the fan-out received. The ledger's
    in-flight entry is read at that moment: the round's deadline is on it.
    The fan-out then raises ``ReviewError``, which the handler records as a
    failed round and exits 2 on.
    """
    captured: Dict[str, Any] = {}
    signature = inspect.signature(review_fanout.run_reviews)

    def capture(*args: Any, **kwargs: Any) -> Any:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        arguments = dict(bound.arguments)
        options = arguments.pop("options") or review_fanout.FanoutOptions()
        arguments.update(options._asdict())
        captured["arguments"] = arguments
        (captured["in_flight"],) = workspace.read_state()["ledger"]["in_flight"].values()
        raise review.ReviewError("captured")

    with mock.patch.object(review_fanout, "run_reviews", side_effect=capture):
        yield captured


def ids(reviewers: List[Dict[str, Any]]) -> List[str]:
    return [str(r.get("id")) for r in reviewers]


class PipelineCase(ReviewCase):
    """``ReviewCase`` with the settings, triage, fix and status steps the rewritten tests share."""

    def settings(self, **review_block: Any) -> None:
        """The global configuration again, ``review_block`` merged into ``review``; ``_blocks`` beside it."""
        blocks = dict(review_block.pop("_blocks", {}))
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review=dict({"design": {"max_iterations": 2}}, **review_block),
            **blocks,
        )

    def finding_ids(self) -> List[str]:
        return [str(f["id"]) for f in self.report().get("findings") or []]

    def triage_all(self, status: str = "accepted") -> None:
        note = ("--note", "Fix it as it says.") if status == "accepted" else ()
        code, out, err = run_cli("triage", *self.finding_ids(), "--status", status, *note)
        self.assertEqual(code, 0, out + err)

    def fix(self, text: Optional[str] = None, expected: int = 0) -> "tuple[int, str, str]":
        """``fix`` with the mock fixer writing ``text`` to ``src/app.py`` (nothing when None)."""
        if text is not None:
            self.edits("fixer", files={"src/app.py": text})
        else:
            self.edits("fixer", files={})
        with mock_writing():
            code, out, err = run_cli("fix")
        self.assertEqual(code, expected, out + err)
        return code, out, err

    def round_ok(self, reply: str = FINDING, expected: int = 0) -> "tuple[int, str, str]":
        """The seats answer ``reply``; ``test`` then ``review`` on the current tree."""
        self.reply("code_reviewer", reply)
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, expected, out + err)
        return code, out, err

    def status(self) -> Dict[str, Any]:
        code, out, err = run_cli("status", "--json")
        self.assertEqual(code, 0, out + err)
        return json.loads(out)

    def final_pass(self) -> Any:
        return self.status()["code_review"]["final_pass"]

    def seat_ids(self) -> List[str]:
        return ["%s-%s" % (seat.get("provider"), seat.get("name")) for seat in self.review_seats()]

    def book(self) -> ledger_mod.Ledger:
        return ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))

    def implemented(self, stage: str = "implementer") -> None:
        """The writing run's event, as ``implement`` (or ``fix``) leaves it: journaled, ``test`` proposed.

        The fixture stands for a command the CLI ran, so the records see it as
        one (T3): its write goes through the journal's hook, and ``next.json``
        is the one that command's ``conclude`` would write.
        """
        records.install()
        try:
            super().implemented(stage)
        finally:
            records.uninstall()
        issued = {
            "command": "fix" if stage == "review_fixer" else "implement",
            "args": {},
            "exit": 0,
            "job": None,
            "session_id": None,
            "fallback": None,
        }
        workspace = self.workspace()
        with records.locked(workspace) as held:
            held.commit(
                next_record=interventions.next_record(workspace, issued, next_steps.propose({}, issued))
            )

    def assert_no_interventions(self) -> None:
        """The path followed every proposal (T3 P10): ``interventions.jsonl`` holds nothing."""
        path = self.workspace().interventions_path
        lines = ws.read_text(path).splitlines() if os.path.exists(path) else []
        self.assertEqual(lines, [])
        self.assertEqual(self.status()["records"]["interventions"]["total"], 0)


# --------------------------------------------------------------------------- the tested tree


class TestReviewOnTheTestedTree(PipelineCase):
    """1.x ``test_review_tests.TestStartBeforeTests``: the round and the tree its tests ran on.

    1.x let a round start before the tests (``review.start_before_tests``) and
    waited for a result on its tree before its findings could be acted on.
    T2 makes that binding unconditional: ``review`` runs only on a tree whose
    last test passed, and records that tree as the one it reviewed.
    """

    def test_the_round_records_the_tree_its_test_passed_on(self):
        self.change()
        self.run_tests()
        tested = [e for e in self.state()["events"] if e.get("stage") == "test"][-1]["tree"]
        self.round_ok()
        tree = ws.write_tree(self.project)
        self.assertEqual(tested, tree)
        self.assertEqual(self.events("review")[-1]["tested_tree"], tree)
        self.assertEqual(self.report()["snapshot"]["tested_tree"], tree)

    def test_the_last_test_on_the_tree_decides(self):
        """A failure, then a pass on one tree (a flaky test), lets the round run; the reverse does not."""
        self.change()
        with self.failing_tests():
            self.assertEqual(run_cli("test")[0], 1)
        self.assertIn("failed", self.refused_untouched(2, "review"))
        self.round_ok()

        self.triage_all("rejected")
        self.change(text="print('changed twice')\n")
        self.run_tests()
        with self.failing_tests():
            self.assertEqual(run_cli("test")[0], 1)
        self.assertIn("failed", self.refused_untouched(2, "review"))

    def test_a_failure_on_an_earlier_tree_does_not_refuse_the_round(self):
        self.change()
        with self.failing_tests():
            self.assertEqual(run_cli("test")[0], 1)
        self.change(text="print('fixed the tests')\n")
        self.round_ok()

    def test_a_change_inside_the_workflow_dir_after_the_test_is_the_same_tree(self):
        self.change()
        self.run_tests()
        ws.write_text(os.path.join(self.workspace().dir, "notes.md"), "the orchestrator's notes\n")
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)

    def test_a_later_failure_on_another_tree_leaves_the_round_to_triage(self):
        self.change()
        self.round_ok()
        self.write("src/app.py", "print('edited after the round')\n")
        with self.failing_tests():
            self.assertEqual(run_cli("test")[0], 1)
        self.triage_all("rejected")


# --------------------------------------------------------------------------- review, triage, fix


class TestTheReviewPipeline(PipelineCase):
    """1.x ``test_cli_review.TestReviewPipeline``: ``review``, ``triage`` and ``fix``, one round at a time."""

    def test_review_then_triage_then_fix_hands_the_fixer_the_accepted_finding(self):
        self.change()
        self.round_ok()
        data = self.report()
        self.assertEqual(data["counts"]["findings_total"], 1)
        self.assertEqual([f["triage"] for f in data["findings"]], ["needs-triage"])
        self.triage_all()
        with recorded_prompts() as found:
            self.fix(FIXED % 1)
        (prompt,) = found.of("fixer")
        self.assertIn(self.finding_ids()[0], prompt)
        self.assertIn("print the right word", prompt)
        self.assertIn("Fix it as it says.", prompt)
        self.assert_no_interventions()

    def test_an_ordinary_round_is_complete(self):
        self.change()
        _code, out, _err = self.round_ok()
        self.assertIn("%d successful, 0 failed" % len(self.seat_ids()), out)
        self.assertNotIn("partial", out)
        coverage = self.report()["coverage"]
        self.assertEqual((coverage["round"], coverage["change"]), ("complete", "complete"))
        self.assertIsNone(coverage["unverified_since"])
        self.assertGreater(coverage["change_chars"], 0)

    def test_one_seat_failing_still_produces_a_report(self):
        failing = self.seat_ids()[-1]
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "Reviewer: %s |" % failing)
        self.change()
        _code, out, _err = self.round_ok()
        self.assertIn("1 successful, 1 failed", out)
        counts = self.report()["counts"]
        self.assertEqual((counts["reviewers_failed"], counts["findings_total"]), (1, 1))

    def test_a_change_not_inlined_is_not_reported_clean(self):
        """Exit 1 as when every seat failed: the round made no claim the change is fine; its findings stay."""
        self.settings(context={"inline_chars": 10})
        self.change()
        _code, out, _err = self.round_ok(expected=1)
        self.assertIn("PARTIAL", out)
        self.assertIn("0 successful, 0 failed, %d partial (change handed over as a file)" % 2, out)
        data = self.report()
        counts = data["counts"]
        self.assertEqual(
            (counts["reviewers_partial"], counts["reviewers_failed"], counts["reviewers_ok"]), (2, 0, 0)
        )
        self.assertEqual(counts["findings_total"], 1)
        self.assertEqual((data["coverage"]["round"], data["coverage"]["unverified_since"]), ("unverified", 1))

    def test_the_json_output_separates_partial_from_failed(self):
        self.settings(context={"inline_chars": 10})
        self.change()
        self.reply("code_reviewer", FINDING)
        self.run_tests()
        code, out, err = run_cli("--json", "review")
        self.assertEqual(code, 1, out + err)
        payload = json.loads(out)
        self.assertEqual((payload["ok"], payload["failed"], payload["partial"]), (0, 0, 2))
        self.assertEqual([r["delivery"] for r in payload["reviewers"]], ["file", "file"])

    def test_every_seat_failing_says_so_in_the_json_too(self):
        self.change()
        self.reply("code_reviewer", FINDING)
        self.run_tests()
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "1")
        code, out, err = run_cli("--json", "review")
        self.assertEqual(code, 1, out + err)
        payload = json.loads(out)
        self.assertEqual((payload["ok"], payload["failed"], payload["partial"]), (0, 2, 0))

    def test_the_charge_is_the_panels_time_less_its_sleep(self):
        """Every seat's run is charged, not the batch's wall clock, and none of its sleep (1.x c6, d6)."""
        self.set_env("DEV_ORCHESTRA2_MOCK_DELAY", "0.2")
        self.set_env("DEV_ORCHESTRA2_MOCK_SUSPENDED", "90")
        self.change()
        self.round_ok()
        event = self.events("review")[-1]
        self.assertEqual(list(event)[:5], ["stage", "status", "at", "charged_seconds", "suspended_seconds"])
        self.assertEqual(len(event["reviewers"]), 2)
        suspended = sum(r["suspended_seconds"] for r in event["reviewers"])
        durations = sum(r["duration_seconds"] for r in event["reviewers"])
        self.assertEqual(suspended, 180)
        self.assertEqual(event["suspended_seconds"], suspended)
        self.assertGreater(event["charged_seconds"], 0)
        self.assertAlmostEqual(event["charged_seconds"], durations - suspended, places=1)
        ledger = self.book().load()
        self.assertAlmostEqual(ledger["runtime_seconds"], event["charged_seconds"], places=1)
        self.assertEqual(ledger["runtime_suspended_seconds"], 180)

    def test_the_report_and_the_event(self):
        """What a round prints with ``--json`` and records in its event (1.x c8 plain, d6)."""
        self.change()
        self.reply("code_reviewer", FINDING)
        self.run_tests()
        code, out, err = run_cli("--json", "review")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            list(json.loads(out))[:5], ["ok", "failed", "partial", "iteration", "max_iterations"]
        )
        event = self.events("review")[-1]
        self.assertEqual(list(event)[:4], ["stage", "status", "at", "charged_seconds"])
        for key in ("reviewers", "iteration", "round_id", "findings", "identical_rounds", "tested_tree"):
            self.assertIn(key, event)
        self.assertEqual(ids(event["reviewers"]), self.seat_ids())

    def test_a_round_refused_for_runtime_writes_nothing(self):
        self.change()
        self.reply("code_reviewer", FINDING)
        self.run_tests()
        spend_the_runtime_budget(self.workspace())
        self.assertIn("runtime budget", self.refused_untouched(3, "review"))
        self.assertEqual(self.workspace().read_state()["ledger"]["in_flight"], {})
        self.assertEqual(self.events("review"), [])
        for seat in self.seat_ids():
            self.assertFalse(os.path.exists(self.workspace().reviewer_report_path(seat)))

    def test_a_round_that_never_starts_is_charged_nothing(self):
        """The fan-out raising: a failed event with no charge, nothing in flight, no report (1.x c5)."""
        self.change()
        self.run_tests()
        with mock.patch.object(review_fanout, "run_reviews", side_effect=review.ReviewError("boom")):
            code, out, err = self.review()
        self.assertEqual(code, 2, out + err)
        self.assertIn("boom", err)
        event = self.events("review")[-1]
        self.assertEqual((event["status"], event["charged_seconds"]), ("failed", 0))
        self.assertEqual(self.workspace().read_state()["ledger"]["in_flight"], {})
        self.assertEqual(self.book().load()["runtime_seconds"], 0)
        self.assertFalse(os.path.isfile(self.workspace().consolidated_json_path))

    def test_an_identical_round_is_called_out(self):
        """The same tree reviewed again finds the same: the note says the last fix changed nothing.

        Accepted, not rejected: a rejected finding is no longer part of what
        a round found (``findings_signature``), so the second round would differ.
        """
        self.change()
        self.round_ok()
        self.triage_all()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertIn("changed nothing", err)
        self.assertEqual(self.events("review")[-1]["identical_rounds"], 2)

    def clean_twice(self, recheck: bool) -> "tuple[str, int]":
        self.settings(whole_change_recheck=recheck)
        self.change()
        self.round_ok("NO_FINDINGS\n")
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        return err, self.events("review")[-1]["identical_rounds"]

    def test_two_clean_rounds_are_not_a_repeat_with_the_recheck_on(self):
        err, repeats = self.clean_twice(True)
        self.assertNotIn("changed nothing", err)
        self.assertEqual(repeats, 1)

    def test_two_clean_rounds_are_a_repeat_with_the_recheck_off(self):
        err, repeats = self.clean_twice(False)
        self.assertIn("changed nothing", err)
        self.assertEqual(repeats, 2)

    def test_a_change_already_committed_leaves_nothing_to_review(self):
        self.write("src/app.py", "print('committed')\n")
        self.commit_all("the change")
        self.implemented()
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 2, out + err)
        self.assertIn("empty", (out + err).lower())
        self.assertEqual([line for line in self.traced() if line.get("role") == "code_reviewer"], [])

    def test_the_workspace_ignores_itself(self):
        self.change()
        self.round_ok()
        self.assertTrue(os.path.isfile(os.path.join(self.project, ".ai", ".gitignore")))
        code, listed, err = ws.git(["status", "--porcelain"], self.project)
        self.assertEqual(code, 0, err)
        self.assertNotIn(".ai/", listed)


# --------------------------------------------------------------------------- the final pass


class TestTheLastRoundsFix(PipelineCase):
    """1.x ``TestReviewPipeline``'s final-fix tests and ``TestStatusFinalPassPinning``'s code half.

    The round that reaches the cap still gets its fix and re-test; only the
    re-review is refused. ``status --json`` shows where that stands
    (``code_review.final_pass``), the very value ``accept`` is refused or
    allowed by, worked out from the run log the commands wrote.
    """

    def setUp(self) -> None:
        super().setUp()
        self.settings(code={"max_iterations": 1}, whole_change_recheck=False)

    def last_round(self) -> None:
        self.change()
        self.round_ok()
        self.triage_all()

    def test_the_last_round_owes_its_fix_then_its_re_test_then_is_done(self):
        self.last_round()
        self.assertEqual(self.final_pass(), "pending")
        self.fix(FIXED % 1)
        self.assertEqual(self.final_pass(), "retest")
        self.assertIn("run `test` on the fix", self.refused_untouched(2, "accept", "--note", "Accepted."))
        self.run_tests()
        self.assertEqual(self.final_pass(), "done")
        self.assertIn("round cap", self.refused_untouched(3, "review"))
        code, out, err = run_cli("accept", "--note", "Accepted after the final fix.")
        self.assertEqual(code, 0, out + err)
        self.assertIn("re-tested, not re-reviewed", err)
        self.assert_no_interventions()

    def test_a_re_test_without_a_fix_is_still_owed_the_fix(self):
        self.last_round()
        self.run_tests()
        self.assertEqual(self.final_pass(), "pending")

    def test_a_failed_or_empty_fixer_run_does_not_count(self):
        self.last_round()
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "1")
        self.fix(FIXED % 1, expected=1)
        os.environ.pop("DEV_ORCHESTRA2_MOCK_FAIL")
        self.assertEqual(self.final_pass(), "pending")
        self.fix(None)
        event = self.events("review_fixer")[-1]
        self.assertEqual((event["status"], event["answered"]), ("ok", False))
        self.assertEqual(self.final_pass(), "pending")

    def test_no_fixer_attempt_left_blocks_it(self):
        self.settings(
            code={"max_iterations": 1}, whole_change_recheck=False, _blocks={"budgets": {"review_fixer": 0}}
        )
        self.last_round()
        self.assertEqual(self.final_pass(), "blocked")
        with mock_writing():
            self.assertIn("review_fixer", self.refused_untouched(3, "fix"))

    def test_the_last_fixer_attempt_does_not_stop_the_re_test(self):
        self.settings(
            code={"max_iterations": 1}, whole_change_recheck=False, _blocks={"budgets": {"review_fixer": 1}}
        )
        self.last_round()
        self.fix(FIXED % 1)
        self.assertEqual(self.final_pass(), "retest")
        self.run_tests()
        self.assertEqual(self.final_pass(), "done")

    def test_a_failed_re_test_still_ends_the_loop(self):
        self.last_round()
        self.fix(FIXED % 1)
        with self.failing_tests():
            self.assertEqual(run_cli("test")[0], 1)
        self.assertEqual(self.final_pass(), "done")
        self.assertIn("last test did not pass", self.refused_untouched(2, "accept", "--note", "Accepted."))

    def test_a_last_round_with_nothing_accepted_has_no_fix_to_wait_for(self):
        self.change()
        self.round_ok()
        self.assertEqual(self.final_pass(), "unaccepted")
        self.triage_all("needs-investigation")
        self.assertEqual(self.final_pass(), "unaccepted")

    def test_a_repeated_final_round_still_gets_its_fix(self):
        """Round 2 finds what round 1 found: the last round, it still gets its fix (1.x c1_force, c7)."""
        self.settings(code={"max_iterations": 2}, whole_change_recheck=False)
        self.set_env("DEV_ORCHESTRA2_MOCK_DELAY", "0.2")
        self.last_round()
        self.assertIsNone(self.final_pass())
        self.fix(FIXED % 1)
        _code, _out, err = self.round_ok()
        self.assertIn("changed nothing", err)
        event = self.events("review")[-1]
        self.assertEqual((event["status"], event["iteration"], event["identical_rounds"]), ("ok", 2, 2))
        self.assertGreater(event["charged_seconds"], 0)
        self.triage_all()
        self.assertEqual(self.final_pass(), "pending")
        self.fix(FIXED % 2)
        self.run_tests()
        self.assertEqual(self.final_pass(), "done")


class TestTheSpareWholeChangeRound(PipelineCase):
    """1.x ``TestReviewPipeline``'s ``review.whole_change_recheck`` tests, through the commands.

    With the setting on, a fix-only round that leaves nothing above Low earns
    one more round over the whole change past the cap; with it off, or with
    ``review.incremental_rounds`` off (no round is fix-only), it does not.
    The loop's rule itself is ``review_loop``'s, ported with its tests.
    """

    def two_rounds(self, **review_block: Any) -> None:
        """Round 1 finds a High, its fix is reviewed in round 2, which finds a Low, which is fixed too."""
        self.settings(code={"max_iterations": 2}, **review_block)
        self.change()
        self.round_ok()
        self.triage_all()
        self.fix(FIXED % 1)
        self.round_ok(LOW_FINDING)
        # Round 2's Low is the finding round 1 accepted, kept with its triage:
        # `fix` is what comes next, and triaging it again would be off the path.
        self.assertEqual([f["triage"] for f in self.report()["findings"]], ["accepted"])
        self.fix(FIXED % 2)
        self.run_tests()

    def test_the_spare_round_reviews_the_whole_change(self):
        self.two_rounds(whole_change_recheck=True)
        self.assertEqual(self.events("review")[-1]["scope"], "fix")
        self.reply("code_reviewer", "NO_FINDINGS\n")
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertIn("whole change (review.whole_change_recheck)", err)
        event = self.events("review")[-1]
        self.assertEqual((event["iteration"], event["scope"]), (3, "whole"))
        self.assert_no_interventions()

    def test_no_spare_round_with_the_recheck_off(self):
        self.two_rounds(whole_change_recheck=False)
        self.assertIn("round 3 of 2", self.refused_untouched(3, "review"))

    def test_no_spare_round_without_incremental_rounds(self):
        self.two_rounds(whole_change_recheck=True, incremental_rounds=False)
        self.assertIn("round 3 of 2", self.refused_untouched(3, "review"))

    def test_accept_does_not_send_to_a_round_review_would_refuse(self):
        """F2: a fix-only report at the cap, ``incremental_rounds`` turned off since: no spare round,
        so ``accept`` does not answer "run `review`"."""
        self.two_rounds(whole_change_recheck=True)
        self.settings(code={"max_iterations": 2}, whole_change_recheck=True, incremental_rounds=False)
        self.assertIn("round 3 of 2", self.refused_untouched(3, "review"))
        refused = self.refused_untouched(2, "accept", "--note", "Accepted.")
        self.assertNotIn("is owed its round", refused)
        self.assertIn("not the reviewed one", refused)

    def test_a_clean_whole_change_round_finishes_with_its_fix(self):
        """The accepted Lows a finished review leaves get the final pass: fix, re-test, accept."""
        self.settings(code={"max_iterations": 1}, whole_change_recheck=True)
        self.change()
        self.round_ok(LOW_FINDING)
        self.triage_all()
        self.assertEqual(self.final_pass(), "pending")
        self.fix(FIXED % 1)
        self.assertEqual(self.final_pass(), "retest")
        self.run_tests()
        self.assertEqual(self.final_pass(), "done")
        code, out, err = run_cli("accept", "--note", "Accepted: only Lows were left, and they are fixed.")
        self.assertEqual(code, 0, out + err)
        self.assert_no_interventions()

    def test_a_clean_whole_change_round_with_nothing_accepted_owes_nothing(self):
        self.settings(code={"max_iterations": 1}, whole_change_recheck=True)
        self.change()
        self.round_ok("NO_FINDINGS\n")
        self.assertIsNone(self.final_pass())
        code, out, err = run_cli("accept", "--note", "Accepted: a clean review.")
        self.assertEqual(code, 0, out + err)


class TestDesignFinalPassInStatus(DesignReviewCase):
    """1.x ``TestStatusFinalPassPinning``'s design half: ``status --json``'s ``design_review.final_pass``.

    ``pending`` and ``done`` after a revision are ``test_design_review.TestTheFinalRevision``'s.
    """

    def last_round(self) -> None:
        self.ready(max_iterations=1)
        self.assertEqual(run_cli("design", "review")[0], 0)
        self.accept()

    def final_pass(self) -> Any:
        return self.status()["design_review"]["final_pass"]

    def test_an_architect_run_that_left_the_plan_unchanged_is_the_revision(self):
        self.last_round()
        self.assertEqual(self.final_pass(), "pending")
        code, out, err = self.revise_plan(PLAN)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.final_pass(), "done")

    def test_a_plan_already_implemented_is_not_asked_to_change(self):
        self.last_round()
        past = time.time() - 3600
        os.utime(self.workspace().plan_path, (past, past))
        self.workspace().record_event("implementer", "ok", {})
        self.assertEqual(self.final_pass(), "implemented")

    def test_no_architect_attempt_left_blocks_the_revision(self):
        self.last_round()
        used = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({})).load()["attempts"][
            "architect"
        ]
        self.configure(review={"design": {"max_iterations": 1}}, budgets={"architect": used})
        self.assertEqual(self.final_pass(), "blocked")


# --------------------------------------------------------------------------- what the panel is run with


class TestWhatTheCodeSeatsAreRunWith(PipelineCase):
    """1.x ``TestCodeRoundPinning`` c10, its idle timeout, and the batch deadline (#258)."""

    def captured(self) -> Dict[str, Any]:
        self.change()
        self.reply("code_reviewer", FINDING)
        self.run_tests()
        with captured_fan_out(self.workspace()) as captured:
            code, out, err = self.review()
        self.assertEqual(code, 2, out + err)
        return captured

    def test_the_round_runs_the_cast_seats_with_its_settings(self):
        self.settings(timeout_seconds=77, idle_timeout_seconds=5)
        captured = self.captured()
        arguments = captured["arguments"]
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(arguments["reviewers"]), self.seat_ids())
        self.assertEqual({r["seat_role"] for r in arguments["reviewers"]}, {"code_reviewer"})
        self.assertIsNone(arguments["prompt_for"])
        self.assertFalse(arguments["parallel"])
        self.assertEqual(arguments["timeout"], 77)
        self.assertEqual(arguments["idle_timeout"], 5)
        self.assertEqual(
            arguments["max_findings"],
            opt_mod.findings_cap(loaded.optimization_settings(), loaded.review_settings()),
        )
        self.assertFalse(arguments["over_budget"])
        self.assertEqual(arguments["budget_chars"], review.snapshot_chars(self.workspace()))
        self.assertEqual(arguments["inline_chars"], loaded.context_settings()["inline_chars"])
        self.assertEqual(arguments["surrounding"].mode, "none")
        self.assertFalse(arguments["refusals"])
        for reviewer in arguments["reviewers"]:
            self.assertEqual(arguments["preamble_for"](reviewer), prompts.preamble("code_reviewer"))
        self.assertEqual(captured["in_flight"]["deadline_seconds"], 77)

    def test_the_idle_timeout_is_the_setting(self):
        self.settings(idle_timeout_seconds=42)
        self.assertEqual(self.captured()["arguments"]["idle_timeout"], 42)

    def test_the_round_deadline_ignores_the_run_timeouts(self):
        """``run.timeout_seconds`` is a single run's deadline; a review round keeps its own (#258)."""
        self.settings(
            timeout_seconds=900, _blocks={"run": {"timeout_seconds": dict.fromkeys(KNOWN_ROLES, 60)}}
        )
        captured = self.captured()
        self.assertEqual(captured["arguments"]["timeout"], 900)
        self.assertEqual(captured["in_flight"]["deadline_seconds"], 900)


class TestWhatTheDesignSeatsAreRunWith(DesignReviewCase):
    """1.x ``TestDesignRoundPinning`` d9, its idle timeout, d4 and d6's partial and suspended rounds."""

    def captured(self) -> Dict[str, Any]:
        with captured_fan_out(self.workspace()) as captured:
            code, out, err = run_cli("design", "review")
        self.assertEqual(code, 2, out + err)
        return captured

    def ready_with(self, **review_block: Any) -> None:
        """``start`` and ``design`` with ``review_block`` beside ``review.design``."""
        self.configure(review=dict({"design": {"max_iterations": 2}}, **review_block))
        self.ready()

    def test_the_round_runs_the_cast_seats_with_its_settings(self):
        self.ready_with(timeout_seconds=77, idle_timeout_seconds=5)
        captured = self.captured()
        arguments = captured["arguments"]
        loaded = config_mod.load(self.project)
        self.assertEqual(ids(arguments["reviewers"]), ["mock-correctness", "mock-architecture"])
        self.assertEqual({r["seat_role"] for r in arguments["reviewers"]}, {"design_reviewer"})
        self.assertFalse(arguments["parallel"])
        self.assertEqual(arguments["timeout"], 77)
        self.assertEqual(arguments["idle_timeout"], 5)
        self.assertEqual(
            arguments["max_findings"],
            opt_mod.findings_cap(loaded.optimization_settings(), loaded.review_settings()),
        )
        self.assertFalse(arguments["over_budget"])
        self.assertIsNone(arguments["surrounding"])
        request = ws.read_text(os.path.join(self.workspace().execution_dir, "request.md"))
        self.assertEqual(arguments["budget_chars"], len(PLAN) + len(request))
        self.assertIn(PLAN.strip(), arguments["prompt_for"](arguments["reviewers"][0]).text)
        for reviewer in arguments["reviewers"]:
            self.assertEqual(arguments["preamble_for"](reviewer), prompts.preamble("design_reviewer"))
        self.assertEqual(captured["in_flight"]["deadline_seconds"], 77)

    def test_the_idle_timeout_is_the_setting(self):
        self.ready_with(idle_timeout_seconds=42)
        self.assertEqual(self.captured()["arguments"]["idle_timeout"], 42)

    def test_a_review_error_is_a_failed_round_charged_nothing(self):
        self.ready()
        with mock.patch.object(review_fanout, "run_reviews", side_effect=review.ReviewError("boom")):
            code, out, err = run_cli("design", "review")
        self.assertEqual(code, 2, out + err)
        self.assertIn("boom", err)
        event = self.round_events()[-1]
        self.assertEqual((event["status"], event["charged_seconds"]), ("failed", 0))
        self.assertEqual(self.workspace().read_state()["ledger"]["in_flight"], {})
        self.assertFalse(os.path.isfile(self.workspace().design_review().consolidated_json_path))

    def test_every_seat_partial_ends_with_1(self):
        self.configure(review={"design": {"max_iterations": 2}, "context": {"inline_chars": 10}})
        self.ready()
        code, out, err = run_cli("--json", "design", "review")
        self.assertEqual(code, 1, out + err)
        payload = json.loads(out)
        self.assertEqual((payload["ok"], payload["failed"], payload["partial"]), (0, 0, 2))

    def test_every_seat_partial_says_so(self):
        self.configure(review={"design": {"max_iterations": 2}, "context": {"inline_chars": 10}})
        self.ready()
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 1, out + err)
        self.assertIn("0 successful, 0 failed, 2 partial (change handed over as a file)", out)

    def test_every_seat_failed_says_so_in_the_json(self):
        self.ready()
        self.set_env("DEV_ORCHESTRA2_MOCK_FAIL", "1")
        code, out, err = run_cli("--json", "design", "review")
        self.assertEqual(code, 1, out + err)
        payload = json.loads(out)
        self.assertEqual((payload["ok"], payload["failed"], payload["partial"]), (0, 2, 0))

    def test_suspended_time_sits_after_the_charge(self):
        self.set_env("DEV_ORCHESTRA2_MOCK_SUSPENDED", "90")
        self.ready()
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 0, out + err)
        event = self.round_events()[-1]
        self.assertEqual(list(event)[:5], ["stage", "status", "at", "charged_seconds", "suspended_seconds"])
        self.assertEqual(event["suspended_seconds"], 180)

    def test_a_revision_the_reviewers_find_the_same_in_is_called_out(self):
        self.ready()
        self.assertEqual(run_cli("design", "review")[0], 0)
        self.accept()
        self.assertEqual(self.revise_plan()[0], 0)
        code, out, err = run_cli("design", "review")
        self.assertEqual(code, 0, out + err)
        self.assertIn("note: design round 2 produced the same findings as the previous round", err)

    def test_the_report_and_the_event(self):
        self.ready()
        code, out, err = run_cli("--json", "design", "review")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            list(json.loads(out))[:5], ["ok", "failed", "partial", "iteration", "max_iterations"]
        )
        event = self.round_events()[-1]
        for key in ("reviewers", "iteration", "round_id", "findings", "identical_rounds"):
            self.assertIn(key, event)


# --------------------------------------------------------------------------- instructions


INSTRUCTIONS_HEADING = "## Project instructions"


class TestCodeReviewerInstructions(PipelineCase):
    """1.x ``test_review_instructions.ReviewRunTest``: what each code seat is launched with.

    A cast seat carries no instructions of its own, so the seat-own cases of
    1.x are not here; the panel-wide ``instructions.reviewers`` is.
    """

    MARKER = "Look hard at the migration ordering."

    def prompts_of(self, **instructions_block: Any) -> "tuple[List[str], str]":
        if instructions_block:
            self.settings(_blocks={"instructions": instructions_block})
        self.change()
        with recorded_prompts() as found:
            _code, out, err = self.round_ok()
        self.assertIn("%d successful, 0 failed" % len(self.seat_ids()), out)
        launched = found.of("code_reviewer")
        self.assertEqual(len(launched), len(self.seat_ids()))
        return launched, err

    def test_the_reviewers_text_reaches_every_seat_after_its_preamble(self):
        launched, _err = self.prompts_of(reviewers=self.MARKER)
        for prompt in launched:
            self.assertTrue(prompt.startswith(prompts.preamble("code_reviewer")), prompt[:200])
            self.assertEqual(prompt.count(INSTRUCTIONS_HEADING), 1)
            self.assertIn("Sources: global inline.\n\n" + self.MARKER, prompt)
        self.assertEqual(sum(ROLE_GUIDANCE["test"] in prompt for prompt in launched), 1)

    def test_none_set_leaves_the_prompt_without_the_block(self):
        launched, _err = self.prompts_of()
        for prompt in launched:
            self.assertNotIn(INSTRUCTIONS_HEADING, prompt)

    def test_an_unread_file_is_noted_once_and_the_round_goes_on(self):
        launched, err = self.prompts_of(reviewers={"file": "docs/missing.md"})
        note = "note: instructions.reviewers: docs/missing.md: not found; reviewing without it"
        self.assertEqual(err.count(note), 1, err)
        for prompt in launched:
            self.assertNotIn(INSTRUCTIONS_HEADING, prompt)

    def test_the_round_reads_each_seat_once(self):
        """The notes and the prompts share one reading of each seat's instructions."""
        with mock.patch.object(instructions, "for_seat", wraps=instructions.for_seat) as for_seat:
            launched, _err = self.prompts_of(reviewers=self.MARKER)
        self.assertEqual(
            sorted(call.args[1]["id"] for call in for_seat.call_args_list), sorted(self.seat_ids())
        )
        self.assertTrue(all(call.kwargs.get("design") is False for call in for_seat.call_args_list))
        for prompt in launched:
            self.assertIn(self.MARKER, prompt)


class TestDesignReviewerInstructions(DesignReviewCase):
    """1.x ``test_review_instructions.DesignRunTest``: the design seats' text, never the code seats'."""

    def prompts_of(self, **instructions_block: Any) -> "tuple[List[str], str]":
        self.configure(instructions=instructions_block)
        self.ready()
        with recorded_prompts() as found:
            code, out, err = run_cli("design", "review")
        self.assertEqual(code, 0, out + err)
        self.assertIn("2 successful, 0 failed", out)
        launched = found.of("design_reviewer")
        self.assertEqual(len(launched), 2)
        return launched, err

    def test_the_design_text_reaches_the_design_seats_and_never_the_code_text(self):
        launched, _err = self.prompts_of(reviewers="CODE-ROLE-TEXT", design_reviewers="DESIGN-ROLE-TEXT")
        for prompt in launched:
            self.assertTrue(prompt.startswith(prompts.preamble("design_reviewer")), prompt[:200])
            self.assertEqual(prompt.count(INSTRUCTIONS_HEADING), 1)
            self.assertIn("DESIGN-ROLE-TEXT", prompt)
            self.assertNotIn("CODE-ROLE-TEXT", prompt)
        self.assertEqual(sum(DESIGN_ROLE_GUIDANCE["architecture"] in prompt for prompt in launched), 1)

    def test_an_unread_design_file_is_noted_once(self):
        launched, err = self.prompts_of(
            reviewers="CODE-ROLE-TEXT", design_reviewers={"file": "docs/design.md"}
        )
        note = "note: instructions.design_reviewers: docs/design.md: not found; reviewing without it"
        self.assertEqual(err.count(note), 1, err)
        self.assertNotIn("note: instructions.reviewers", err)
        for prompt in launched:
            self.assertNotIn("CODE-ROLE-TEXT", prompt)

    def test_the_round_reads_each_design_seat_once(self):
        with mock.patch.object(instructions, "for_seat", wraps=instructions.for_seat) as for_seat:
            launched, _err = self.prompts_of(design_reviewers="DESIGN-ROLE-TEXT")
        seats = sorted(call.args[1]["id"] for call in for_seat.call_args_list)
        self.assertEqual(seats, ["mock-architecture", "mock-correctness"])
        self.assertTrue(all(call.kwargs.get("design") is True for call in for_seat.call_args_list))
        for prompt in launched:
            self.assertIn("DESIGN-ROLE-TEXT", prompt)


# --------------------------------------------------------------------------- pre-existing notes


class TestPreExistingThroughTheCommands(PipelineCase):
    """1.x ``test_review_pre_existing.TestCli`` and ``TestConsolidateCli``, through ``review``, ``triage``."""

    def test_a_round_sets_the_mild_pre_existing_notes_apart(self):
        self.change()
        self.round_ok(REPORT)
        data = self.report()
        self.assertEqual({f["file"] for f in data["findings"]}, {"app.py", "db.py", "auth.py"})
        self.assertEqual(
            [(f["id"], f["file"]) for f in data["pre_existing"]], [("P1", "util.py"), ("P2", "names.py")]
        )
        self.assertEqual(data["counts"]["findings_total"], 3)

    def test_the_configured_blocking_severities_reach_the_round(self):
        """``review.re_review_severities`` naming medium keeps a medium pre-existing finding in triage."""
        self.settings(re_review_severities=["critical", "high", "medium"])
        self.change()
        self.round_ok(REPORT)
        data = self.report()
        self.assertIn("util.py", {f["file"] for f in data["findings"]})
        self.assertEqual([f["file"] for f in data["pre_existing"]], ["names.py"])

    def test_a_p_id_is_refused_and_left_as_it_was(self):
        self.change()
        self.round_ok(REPORT)
        before = self.report()["pre_existing"]
        self.assertIn("pre-existing note", self.refused_untouched(2, "triage", "P1", "--status", "rejected"))
        after = self.report()["pre_existing"]
        self.assertEqual(after, before)
        self.assertNotIn("triage", after[0])

    def test_triaging_the_findings_leaves_the_pre_existing_notes(self):
        self.change()
        self.round_ok(REPORT)
        before = self.report()["pre_existing"]
        self.triage_all("rejected")
        self.assertEqual(self.report()["pre_existing"], before)

    def test_a_report_without_pre_existing_notes_is_triaged_as_before(self):
        self.change()
        self.round_ok()
        data = self.report()
        del data["pre_existing"]
        ws.write_json(self.workspace().consolidated_json_path, data)
        self.triage_all("rejected")
        stored = self.report()
        self.assertEqual({f["triage"] for f in stored["findings"]}, {"rejected"})
        self.assertNotIn("pre_existing", stored)


# --------------------------------------------------------------------------- concurrent triage


class TestTriageUnderTheReportsLock(PipelineCase):
    """1.x ``test_concurrency.TestConcurrentTriage``: triages run side by side all land (#262).

    The commands run through ``commands.main`` in threads of this process,
    under one redirect of the console, so each thread's output is kept and
    none swaps the streams under another.
    """

    def run_threads(self, calls: Dict[str, List[str]]) -> Dict[str, Any]:
        results: Dict[str, Any] = {}

        def run(name: str, argv: List[str]) -> None:
            try:
                results[name] = commands.main(argv)
            except Exception as exc:  # reported after the join
                results[name] = exc

        threads = [threading.Thread(target=run, args=(name, argv)) for name, argv in calls.items()]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        return results

    def test_concurrent_triage_commands_all_land(self):
        self.change()
        self.round_ok(findings_reply(6))
        found = self.finding_ids()
        self.assertEqual(len(found), 6)
        real = review.set_triage

        def slow(*args: Any, **kwargs: Any) -> Any:
            # Widens the window between the read and the write, so the race
            # the lock closes is not left to the scheduler.
            time.sleep(0.05)
            return real(*args, **kwargs)

        with mock.patch.object(review, "set_triage", slow):
            results = self.run_threads({f: ["triage", f, "--status", "rejected"] for f in found})
        self.assertEqual(results, dict.fromkeys(found, 0))
        self.assertEqual(
            {f["id"]: f["triage"] for f in self.report()["findings"]}, dict.fromkeys(found, "rejected")
        )

    def test_review_and_triage_save_the_report_only_under_its_lock(self):
        """Every save is made inside ``update_consolidation``, never a bare save made unlocked."""
        inside = threading.local()
        saves: List[bool] = []
        real_update = review_consolidation.update_consolidation
        real_save = review_consolidation.save_consolidation

        def update(*args: Any, **kwargs: Any) -> Any:
            outer = getattr(inside, "held", False)
            inside.held = True
            try:
                return real_update(*args, **kwargs)
            finally:
                inside.held = outer

        def save(*args: Any, **kwargs: Any) -> Any:
            saves.append(getattr(inside, "held", False))
            return real_save(*args, **kwargs)

        self.change()
        self.reply("code_reviewer", FINDING)
        self.run_tests()
        with (
            mock.patch.object(review_consolidation, "update_consolidation", update),
            mock.patch.object(review, "update_consolidation", update),
            mock.patch.object(review_consolidation, "save_consolidation", save),
            mock.patch.object(review, "save_consolidation", save),
        ):
            for argv in (["review"], ["triage", "F1", "--status", "accepted", "--note", "Do it."]):
                before = len(saves)
                code, out, err = run_cli(*argv)
                self.assertEqual(code, 0, out + err)
                self.assertGreater(len(saves), before, argv)
        self.assertTrue(all(saves), saves)
        self.assertEqual([str(f["id"]) for f in review.accepted_findings(self.report())], ["F1"])

    def test_a_triage_made_while_a_round_is_built_survives_it(self):
        """A round holds after building its report and before saving it; a triage started then lands on it."""
        self.change()
        self.round_ok(FINDING + OTHER_FINDING)
        self.triage_all("rejected")
        second = self.finding_ids()[1]
        real_build = review.build_consolidation
        built = threading.Event()
        triage_started = threading.Event()

        def build(*args: Any, **kwargs: Any) -> Any:
            data = real_build(*args, **kwargs)
            built.set()
            self.assertTrue(triage_started.wait(timeout=30))
            # Long enough for an unlocked triage to read, decide and save.
            time.sleep(0.5)
            return data

        results: Dict[str, Any] = {}

        def run(name: str, argv: List[str]) -> None:
            try:
                results[name] = commands.main(argv)
            except Exception as exc:  # reported after the join
                results[name] = exc

        round_thread = threading.Thread(target=run, args=("review", ["review"]))
        triage_thread = threading.Thread(
            target=run, args=("triage", ["triage", second, "--status", "accepted", "--note", "Do it."])
        )
        with (
            mock.patch.object(review, "build_consolidation", build),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            round_thread.start()
            self.assertTrue(built.wait(timeout=30))
            triage_thread.start()
            triage_started.set()
            round_thread.join(timeout=60)
            triage_thread.join(timeout=60)
        self.assertFalse(round_thread.is_alive() or triage_thread.is_alive())
        self.assertEqual(results, {"review": 0, "triage": 0})
        self.assertEqual([str(f["id"]) for f in review.accepted_findings(self.report())], [second])


if __name__ == "__main__":
    unittest.main()
