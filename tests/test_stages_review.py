"""``review``, code ``triage`` and ``accept``.

Each case runs the commands as a user types them, in this process, with every
seat on ``mock``: a writing run is recorded as an event (``BuildCase``), the
frozen test command passes, and the review seats answer what the test asks.
The home is a temp ``DEV_ORCHESTRA2_HOME`` (``BuildCase`` checks it resolves
inside the test's temp directory).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import types
import unittest
from typing import Any, Dict, Iterator, List
from unittest import mock

from helpers import mock_writing, run_cli
from test_stages_build import BuildCase, _Spawned

from orchestra import acceptance as acceptance_mod
from orchestra import cast as cast_mod
from orchestra import config as config_mod
from orchestra import (
    execution_tree,
    home_state,
    review,
    review_base,
    review_scope,
    round_output,
    stage_gate,
    stages_review,
    worker,
)
from orchestra import jobs as jobs_mod
from orchestra import ledger as ledger_mod
from orchestra import review as review_mod
from orchestra import workspace as ws
from orchestra.providers.mock import MockProvider

FINDING = """## Finding
- Severity: high
- File: src/app.py
- Line: 1
- Category: correctness
- Problem: it prints the wrong word
- Impact: the user reads the wrong word
- Evidence: src/app.py:1
- Recommended fix: print the right word
"""

NOTE = "Accepted: the output reads right now."


class ReviewCase(BuildCase):
    """A change, tested, ready for its code review. The frozen test fails inside :meth:`failing_tests`."""

    COMMANDS = (
        [sys.executable, "-c", "import os, sys; sys.exit(1 if os.environ.get('REVIEW_TEST_FAIL') else 0)"],
    )

    @contextlib.contextmanager
    def failing_tests(self) -> Iterator[None]:
        with mock.patch.dict(os.environ, {"REVIEW_TEST_FAIL": "1"}):
            yield

    def change(self, path: str = "src/app.py", text: str = "print('changed')\n") -> None:
        """Edit the tree as a writing run would, and record the run."""
        self.write(path, text)
        self.implemented()

    def run_tests(self) -> None:
        code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)

    def review(self, *argv: str) -> "tuple[int, str, str]":
        return run_cli("review", *argv)

    def report(self) -> Dict[str, Any]:
        return ws.read_json(self.workspace().consolidated_json_path, {}) or {}

    def events(self, stage: str) -> List[Dict[str, Any]]:
        return [e for e in self.state().get("events") or [] if e.get("stage") == stage]

    def review_seats(self) -> List[Dict[str, Any]]:
        return cast_mod.seats(cast_mod.load(self.workspace(), self.store), "review")

    def reviewed(self, reply: str = FINDING) -> Dict[str, Any]:
        """A change, its test and a code round whose seats answer ``reply``; the report."""
        self.reply("code_reviewer", reply)
        self.change()
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        return self.report()


class TestReview(ReviewCase):
    def test_a_round_runs_exactly_the_cast_seats(self):
        """The panel is the cast's review seats, each launched as ``code_reviewer``."""
        data = self.reviewed()
        seats = self.review_seats()
        runs = [line for line in self.traced() if line.get("role") == "code_reviewer"]
        self.assertEqual(len(runs), len(seats))
        self.assertEqual(len(data["reviewers"]), len(seats))
        self.assertTrue(data["findings"])
        self.assertEqual({f["triage"] for f in data["findings"]}, {"needs-triage"})
        event = self.events("review")[-1]
        self.assertEqual(event["tested_tree"], ws.write_tree(self.project))
        self.assertEqual(event["skipped"], [])

    def test_the_whole_change_round_is_the_next_round_not_a_retry(self):
        """After a clean fix-only round 2, the whole-change round on the same tree is round 3 of 3."""
        data = self.reviewed()
        ids = [str(f["id"]) for f in data["findings"]]
        self.assertEqual(run_cli("triage", *ids, "--status", "accepted", "--note", "Fix it.")[0], 0)
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with mock_writing():
            code, out, err = run_cli("fix")
        self.assertEqual(code, 0, out + err)
        self.run_tests()
        self.reply("code_reviewer", "NO_FINDINGS\n")
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertEqual((self.report()["iteration"], self.report()["snapshot"]["scope"]), (2, "fix"))
        self.assertIn("round 2 of 2;", out)
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertEqual((self.report()["iteration"], self.report()["snapshot"]["scope"]), (3, "whole"))
        self.assertIn("round 3 of 3;", out)

    def test_no_passing_test_on_the_current_tree_is_refused(self):
        self.change()
        self.assertIn("no test passed", self.refused_untouched(2, "review"))
        self.run_tests()
        self.write("src/app.py", "print('changed again')\n")
        self.assertIn("no test passed", self.refused_untouched(2, "review"))

    def test_a_task_takes_no_pre_existing(self):
        before = self.reviewed()["findings"]
        code, out, err = run_cli("triage", str(before[0]["id"]), "--status", "pre-existing", "--note", "x")
        self.assertEqual(code, 2, out + err)
        self.assertIn("--status pre-existing is for a range or sweep workflow only", err)
        self.assertEqual(self.report()["findings"], before)

    def test_the_previous_round_untriaged_is_refused(self):
        self.reviewed()
        self.change(text="print('changed twice')\n")
        self.run_tests()
        self.assertIn("untriaged", self.refused_untouched(2, "review"))

    def test_the_round_cap_exits_3(self):
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={
                "design": {"max_iterations": 2},
                "code": {"max_iterations": 1},
                "whole_change_recheck": False,
            },
        )
        data = self.reviewed()
        ids = [str(f["id"]) for f in data["findings"]]
        self.assertEqual(run_cli("triage", *ids, "--status", "rejected")[0], 0)
        self.change(text="print('changed twice')\n")
        self.run_tests()
        self.assertIn("round cap", self.refused_untouched(3, "review"))

    def test_a_change_over_max_chars_exits_3(self):
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={"design": {"max_iterations": 2}, "context": {"max_chars": 10}},
        )
        self.reply("code_reviewer", FINDING)
        self.change(text="print('%s')\n" % ("x" * 200))
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 3, out + err)
        self.assertEqual([line for line in self.traced() if line.get("role") == "code_reviewer"], [])

    def test_a_detached_review_through_jobs_wait(self):
        self.reply("code_reviewer", "NO_FINDINGS\n")
        self.change()
        self.run_tests()
        stand_in = types.SimpleNamespace(Popen=_Spawned, DEVNULL=jobs_mod.subprocess.DEVNULL)
        with mock.patch.object(jobs_mod, "subprocess", stand_in):
            code, out, err = self.review("--detach")
        self.assertEqual(code, 0, out + err)
        job = jobs_mod.list_jobs(self.workspace())[0]
        self.assertEqual(job["stage_run"]["stage"], "review")
        with (
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(worker.execution_tree, "end_children_on_sigterm"),
            mock.patch.dict(os.environ),
        ):
            self.assertEqual(worker.main(list(job["command"]), root=self.project), 0)
        self.assertEqual(run_cli("jobs", "wait", str(job["id"]))[0], 0)
        self.assertTrue(self.events("review"))


class TestScopeBlock(ReviewCase):
    """The callers scope goes to every seat alike, and the round is ``run_round``."""

    def setUp(self) -> None:
        super().setUp()
        self.write("src/lib.py", "def save(data):\n    return data\n")
        self.write("src/use.py", "from src.lib import save\n\n\ndef main():\n    return save(1)\n")
        self.commit_all("code")
        self.starts_here()
        self.reply("code_reviewer", "NO_FINDINGS\n")

    def prompts_of_a_round(self, expected: int) -> List[str]:
        """The prompt each seat was given, for a signature change of ``save``."""
        found: List[str] = []
        real_run = MockProvider.run

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            found.append(prompt)
            return real_run(provider, prompt, *args, **kwargs)

        self.change("src/lib.py", "def save(data, kind):\n    return data\n")
        self.run_tests()
        with mock.patch.object(MockProvider, "run", run):
            code, out, err = self.review()
        self.assertEqual(code, expected, out + err)
        self.assertEqual(len(found), len(self.review_seats()))
        self.assertGreaterEqual(len(found), 3)
        return found

    def test_every_reviewer_gets_scope_block(self):
        prompts = self.prompts_of_a_round(0)
        frozen = ws.read_json(self.workspace().scope_path, {})
        block = review_scope.render(frozen)
        self.assertIn("src/use.py:5", block)
        for prompt in prompts:
            self.assertEqual(prompt.count(block), 1)

    def test_a_change_handed_over_as_a_file_names_the_scope_file(self):
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={"design": {"max_iterations": 2}, "context": {"inline_chars": 1}},
        )
        # Coverage cannot be verified for a change that is not inlined: every seat is partial.
        prompts = self.prompts_of_a_round(1)
        path = os.path.realpath(self.workspace().scope_path)
        for prompt in prompts:
            self.assertIn(path, prompt)
            self.assertNotIn("src/use.py:5", prompt)

    def test_a_round_near_the_context_limit_cuts_the_scope_and_not_the_file(self):
        """What is left of ``review.context.max_chars`` is the block's budget; the event records the cut."""
        self.change("src/lib.py", "def save(data, kind):\n    return data\n")
        review.create_snapshot(self.workspace())
        change = review.snapshot_chars(self.workspace())
        left = 60
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={"design": {"max_iterations": 2}, "context": {"max_chars": change + left}},
        )
        frozen: List[str] = []
        real_round = stages_review.run_round

        def run_round(*args: Any, **kwargs: Any) -> Any:
            frozen.append(ws.read_text(self.workspace().scope_path))
            return real_round(*args, **kwargs)

        with mock.patch.object(stages_review, "run_round", run_round):
            prompts = self.prompts_of_a_round(0)
        self.assertEqual(frozen, [ws.read_text(self.workspace().scope_path)], "the round rewrote the file")
        held = ws.read_json(self.workspace().scope_path, {}) or {}
        self.assertTrue(held["entries"])
        path = os.path.realpath(self.workspace().scope_path)
        line = review_scope.POINTER_LINE % (path, len(held["changed"]), len(held["entries"]), "")
        for prompt in prompts:
            self.assertIn(line, prompt)
            named = prompt.split("no room here; read ", 1)[1].split(" (", 1)[0]
            self.assertTrue(os.path.isabs(named) and os.path.isfile(named), named)
            self.assertNotIn("### src/use.py", prompt)
        recorded = self.events("review")[-1]["callers_scope"]
        self.assertEqual(
            (recorded["status"], recorded["budget_chars"], recorded["used_chars"]), ("ok", left, len(line))
        )
        self.assertEqual(
            sorted(entry["site"] for entry in recorded["cut"]),
            sorted(entry["site"] for entry in held["entries"]),
        )
        # ``status`` says what the reviewers were given, not what the file holds.
        shown = json.loads(run_cli("status", "--json")[1])["scope"]
        self.assertEqual(
            (shown["source"], shown["entries"], shown["cut"], shown["used_chars"]),
            ("round", 0, len(held["entries"]), len(line)),
        )

    def test_a_scope_handed_over_as_a_file_is_recorded_whole(self):
        """The reviewers read the file itself: what is left of the context limit cuts nothing of it."""
        self.change("src/lib.py", "def save(data, kind):\n    return data\n")
        review.create_snapshot(self.workspace())
        change = review.snapshot_chars(self.workspace())
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={
                "design": {"max_iterations": 2},
                "context": {"inline_chars": 1, "max_chars": change + 60},
            },
        )
        self.prompts_of_a_round(1)
        held = ws.read_json(self.workspace().scope_path, {}) or {}
        self.assertTrue(held["entries"])
        recorded = self.events("review")[-1]["callers_scope"]
        self.assertEqual((recorded["entries"], recorded["cut"]), (len(held["entries"]), held["cut"]))
        self.assertEqual(recorded["used_chars"], held["used_chars"])
        shown = json.loads(run_cli("status", "--json")[1])["scope"]
        self.assertEqual((shown["source"], shown["entries"]), ("round", len(held["entries"])))

    def test_run_round_shared(self):
        """``review`` runs its round through ``run_round``, in the workspace's own tree."""
        with mock.patch.object(stages_review, "run_round", wraps=stages_review.run_round) as shared:
            prompts = self.prompts_of_a_round(0)
        shared.assert_called_once()
        self.assertIsNone(shared.call_args.kwargs.get("root"))
        self.assertEqual(shared.call_args.args[3].iteration, 1)
        self.assertEqual(len(self.report()["reviewers"]), len(prompts))


class TestDocsOnly(ReviewCase):
    """A change to documentation alone leaves the ``tests`` seat out, and the round records it."""

    def setUp(self) -> None:
        super().setUp()
        self.write("README.md", "# App\n")
        self.write("docs/guide.md", "# Guide\n")
        self.commit_all("docs")
        self.starts_here()
        self.reply("code_reviewer", "NO_FINDINGS\n")

    def round_skipped(self) -> List[Dict[str, Any]]:
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        return self.events("review")[-1]["skipped"]

    def seats_named_tests(self) -> List[str]:
        return [
            str(s.get("name"))
            for s in self.review_seats()
            if s.get("name") == stages_review.TESTS_PERSPECTIVE
        ]

    def test_docs_only_skips_the_tests_seat(self):
        if not self.seats_named_tests():
            self.skipTest("the cast has no tests seat")
        self.change("README.md", "# App\n\nMore words.\n")
        skipped = self.round_skipped()
        self.assertEqual([entry["skipped"] for entry in skipped], ["docs-only"])
        runs = [line for line in self.traced() if line.get("role") == "code_reviewer"]
        self.assertEqual(len(runs), len(self.review_seats()) - 1)

    def test_a_mixed_change_keeps_it(self):
        self.change("README.md", "# App\n\nMore words.\n")
        self.write("src/app.py", "print('changed')\n")
        self.assertEqual(self.round_skipped(), [])

    def test_a_rename_keeps_it(self):
        """A rename git sees (here staged) names its source in ``changed_paths`` only: the seat stays."""
        code, _out, err = ws.git(["mv", "docs/guide.md", "docs/moved.md"], self.project)
        self.assertEqual(code, 0, err)
        self.implemented()
        self.assertEqual(self.round_skipped(), [])

    def test_the_rule_on_snapshot_meta(self):
        meta = {"files": ["README.md"], "changed_paths": ["README.md"]}
        self.assertTrue(stages_review.docs_only_reason(meta))
        self.assertEqual(stages_review.docs_only_reason({"files": ["README.md", "src/a.py"]}), "")
        renamed = {"files": ["docs/new.md"], "changed_paths": ["docs/new.md", "docs/old.md"]}
        self.assertEqual(stages_review.docs_only_reason(renamed), "")
        self.assertEqual(stages_review.docs_only_reason({"files": []}), "")


class TestReviewBase(ReviewCase):
    """The whole change is taken from the commit ``start`` recorded, committed meanwhile or not."""

    def setUp(self) -> None:
        super().setUp()
        self.started = self.head()
        self.reply("code_reviewer", "NO_FINDINGS\n")

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").stdout.strip()

    def round(self) -> Dict[str, Any]:
        """One round over the tested tree, which must run; the snapshot's metadata, with its stderr."""
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        return dict(self.workspace().read_snapshot_meta(), err=err)

    def test_start_pins_the_commit_in_the_home(self):
        self.assertEqual(home_state.review_base(self.store, self.workspace().workflow), self.started)
        with self.assertRaises(home_state.HomeStateError):
            review_base.record(self.store, self.workspace())

    def test_what_was_committed_between_the_stages_is_reviewed(self):
        self.change("src/auth.py", "TOKEN = 1\n")
        self.commit_all("first step")
        self.change("src/b.py", "B = 1\n")
        meta = self.round()
        self.assertEqual(sorted(meta["changed_paths"]), ["src/auth.py", "src/b.py"])
        self.assertEqual(meta["base_commit"], self.started)
        diff = ws.read_text(self.workspace().snapshot_path)
        for line in ("+TOKEN = 1", "+B = 1"):
            self.assertEqual(diff.count(line), 1, line)
        self.assertEqual(self.events("review")[-1]["high_risk"], ["src/auth.py"])

    def test_a_change_committed_whole_is_reviewed_and_accepted(self):
        self.change()
        self.commit_all("all of it")
        self.assertEqual(self.round()["changed_paths"], ["src/app.py"])
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIn("note: the change is everything since commit %s" % self.started[:12], err)

    def test_what_a_merge_brought_in_is_said(self):
        branch = self.git("symbolic-ref", "--short", "HEAD").stdout.strip()
        self.git("checkout", "-q", "-b", "other")
        self.write("src/other.py", "OTHER = 1\n")
        self.commit_all("other")
        self.git("checkout", "-q", branch)
        self.change()
        self.commit_all("mine")
        self.git("merge", "-q", "--no-edit", "other")
        meta = self.round()
        self.assertEqual(sorted(meta["changed_paths"]), ["src/app.py", "src/other.py"])
        self.assertIn(
            "What a merge, a pull or a rebase brought in from elsewhere is part of it", meta["covers"]
        )
        self.assertIn(meta["covers"], meta["err"])
        self.assertIn(meta["covers"], review.render_round_context(self.workspace(), meta))

    def test_a_rebased_branch_is_compared_with_what_it_still_shares(self):
        self.write("src/old.py", "OLD = 1\n")
        self.commit_all("dropped by the rebase")
        self.starts_here()
        dropped = self.head()
        self.git("reset", "-q", "--soft", self.started)
        self.git("rm", "-q", "--cached", "src/old.py")
        os.remove(os.path.join(self.project, "src", "old.py"))
        self.write("src/new.py", "NEW = 1\n")
        self.commit_all("rebased")
        base = review_base.of_workflow(self.store, self.workspace())
        self.assertEqual(base.commit, self.started)
        self.assertIn(dropped[:12], base.covers)

    def test_a_head_with_no_shared_history_takes_the_recorded_commit(self):
        self.git("checkout", "-q", "--orphan", "fresh")
        for commit in (False, True):
            if commit:
                self.commit_all("orphan")
            base = review_base.of_workflow(self.store, self.workspace())
            self.assertEqual(base.commit, self.started)
            self.assertIn("shares no history", base.covers)

    def recorded(self, value: Any) -> None:
        path = self.store.workflow_path(self.workspace().workflow)
        entry = ws.read_json(path, {})
        entry.pop(home_state.REVIEW_BASE_KEY)
        if value is not None:
            entry[home_state.REVIEW_BASE_KEY] = value
        ws.write_json(path, entry)

    def test_a_workflow_from_before_the_record_takes_head_and_says_so(self):
        self.recorded(None)
        self.change("src/a.py", "A = 1\n")
        self.commit_all("first step")
        self.change("src/b.py", "B = 1\n")
        meta = self.round()
        self.assertEqual(meta["changed_paths"], ["src/b.py"])
        self.assertIn(review_base.NOT_RECORDED, meta["err"])

    def test_a_workflow_started_before_the_first_commit_takes_everything(self):
        self.recorded("")
        self.change()
        self.assertIn(".gitignore", self.round()["changed_paths"])

    def test_a_recorded_commit_that_is_gone_is_refused(self):
        self.recorded("0" * 40)
        self.change()
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 2, out + err)
        self.assertIn("fetch it from where it still is", err)

    def test_the_whole_change_recheck_takes_the_committed_part_too(self):
        self.change("src/a.py", "A = 1\n")
        self.commit_all("first step")
        self.change()
        self.run_tests()
        self.reply("code_reviewer", FINDING)
        self.assertEqual(self.review()[0], 0)
        ids = [str(f["id"]) for f in self.report()["findings"]]
        self.assertEqual(run_cli("triage", *ids, "--status", "accepted", "--note", "Fix it.")[0], 0)
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with mock_writing():
            self.assertEqual(run_cli("fix")[0], 0)
        self.reply("code_reviewer", "NO_FINDINGS\n")
        fix = self.round()
        self.assertEqual((fix["scope"], fix["changed_paths"]), ("fix", ["src/app.py"]))
        full = ws.read_text(self.workspace().full_snapshot_path)
        self.assertEqual(full.count("+A = 1"), 1)
        whole = self.round()
        self.assertEqual(whole["scope"], "whole")
        self.assertEqual(sorted(whole["changed_paths"]), ["src/a.py", "src/app.py"])


class TestASecondRoundOnOneTree(ReviewCase):
    """A round that was reviewed stands: a second one over the same tree would drop its findings."""

    def proposed(self) -> List[str]:
        found = ws.read_json(os.path.join(self.workspace().dir, "next.json"), {}) or {}
        return [str(item["command"]) for item in found.get("allowed") or []]

    def accept_all(self) -> None:
        ids = [str(f["id"]) for f in self.report()["findings"]]
        self.assertEqual(run_cli("triage", *ids, "--status", "accepted", "--note", "Fix it.")[0], 0)

    def test_it_is_refused_and_the_accepted_finding_stays(self):
        self.reviewed()
        self.accept_all()
        before = self.report()["findings"]
        self.reply("code_reviewer", "NO_FINDINGS\n")
        said = self.refused_untouched(2, "review")
        self.assertIn("this tree already had its review (round 1)", said)
        self.assertIn("Run `fix` next", said)
        self.assertEqual(self.report()["findings"], before)
        self.assertIn("accepted findings are not fixed", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_a_clean_round_goes_on_to_accept(self):
        self.reviewed("NO_FINDINGS\n")
        self.assertIn("Run `accept` next", self.refused_untouched(2, "review"))

    def test_next_json_never_names_the_refused_round(self):
        """``test`` run again over the reviewed tree: the steps after the round come next."""
        self.reviewed()
        self.run_tests()
        self.assertEqual(self.proposed(), ["triage"])
        self.accept_all()
        self.run_tests()
        self.assertEqual(self.proposed(), ["fix"])
        self.reply("code_reviewer", "NO_FINDINGS\n")
        ids = [str(f["id"]) for f in self.report()["findings"]]
        self.assertEqual(run_cli("triage", *ids, "--status", "rejected")[0], 0)
        self.run_tests()
        self.assertEqual(self.proposed(), ["accept"])
        self.change(text="print('another')\n")
        self.run_tests()
        self.assertEqual(self.proposed(), ["review"])
        self.assertEqual(self.review()[0], 0)

    def test_a_round_no_seat_came_back_from_runs_again(self):
        self.reply("code_reviewer", "NO_FINDINGS\n")
        self.change()
        self.run_tests()
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
            self.assertEqual(self.review()[0], 1)
        self.run_tests()
        self.assertEqual(self.proposed(), ["review"])
        self.assertEqual(self.review()[0], 0)

    def test_a_seat_that_failed_may_run_again_while_nothing_is_accepted(self):
        self.reviewed()
        path = self.workspace().consolidated_json_path
        report = ws.read_json(path, {})
        report["reviewers"][0]["status"] = "failed"
        for status, step in (("accepted", "fix"), ("rejected", "")):
            for finding in report["findings"]:
                finding["triage"] = status
            ws.write_json(path, report)
            cast = cast_mod.load(self.workspace(), self.store)
            loaded = config_mod.load(self.project)
            self.assertEqual(stage_gate.round_done(self.workspace(), loaded, cast), step)

    def test_other_review_seats_get_their_round(self):
        self.reviewed("NO_FINDINGS\n")
        with mock.patch.object(stage_gate, "review_seats", return_value="of another cast"):
            self.assertEqual(self.review()[0], 0)
        self.assertEqual(self.report()["iteration"], 1)

    def test_seats_priced_again_are_the_same_seats(self):
        self.reviewed()
        self.accept_all()
        cast = cast_mod.load(self.workspace(), self.store)
        for seat in cast_mod.seats(cast, "review"):
            seat["est_cost"] = 9.87
        loaded = config_mod.load(self.project)
        self.assertEqual(stage_gate.round_done(self.workspace(), loaded, cast), "fix")

    def test_other_answers_get_a_round_while_no_finding_would_be_lost(self):
        self.reviewed()
        cast, loaded = cast_mod.load(self.workspace(), self.store), config_mod.load(self.project)
        with mock.patch.object(stage_gate.questions_mod, "decisions_digest", return_value="f" * 64):
            self.accept_all()
            self.assertEqual(stage_gate.round_done(self.workspace(), loaded, cast), "fix")
            ids = [str(f["id"]) for f in self.report()["findings"]]
            self.assertEqual(run_cli("triage", *ids, "--status", "rejected")[0], 0)
            self.assertEqual(stage_gate.round_done(self.workspace(), loaded, cast), "")
        self.assertEqual(stage_gate.round_done(self.workspace(), loaded, cast), "accept")

    def test_a_fix_put_back_by_hand_is_reviewed_again(self):
        self.reviewed()
        self.accept_all()
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with mock_writing():
            self.assertEqual(run_cli("fix")[0], 0)
        self.write("src/app.py", "print('changed')\n")
        self.run_tests()
        self.assertEqual(self.proposed(), ["review"])
        self.assertEqual(self.review()[0], 0)


class TestEveryFileWithheld(ReviewCase):
    """A change whose every file is withheld is reviewed by name and size, and said to be."""

    def setUp(self) -> None:
        super().setUp()
        self.reply("code_reviewer", "NO_FINDINGS\n")
        self.change("go.sum", "a v1 h1:x\nb v1 h1:y\n")
        self.run_tests()

    def test_the_round_runs_and_accept_says_so(self):
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertIn("names and line counts only, for go.sum (+2 -0)", err)
        coverage = self.report()["coverage"]
        self.assertEqual((coverage["round"], coverage["change"]), ("withheld", "withheld"))
        self.assertIn("contents withheld", ws.read_text(self.workspace().consolidated_md_path))
        self.assertIn("code review coverage: round withheld, change withheld", run_cli("status")[1])
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIn("names and line counts only, for go.sum (+2 -0) -- say so in the report", err)

    def test_a_snapshot_of_other_withheld_contents_is_not_the_reviewed_one(self):
        """Both diffs are empty, so only the tree tells the two apart."""
        self.assertEqual(self.review()[0], 0)
        reviewed = self.workspace().read_snapshot_meta()
        self.change("go.sum", "a v1 h1:x\nb v1 h1:z\n")
        self.run_tests()
        review_mod.create_snapshot(self.workspace())
        self.assertEqual(self.workspace().read_snapshot_meta()["sha256"], reviewed["sha256"])
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 2, out + err)
        self.assertIn("was not reviewed", err)

    def test_the_report_of_a_seat_that_failed_since_is_not_read(self):
        workspace = self.workspace()
        self.assertEqual(self.review()[0], 0)
        (run, *_others) = self.report()["reviewers"]
        path = workspace.reviewer_report_path(run["id"])
        self.assertTrue(ws.read_text(path))
        failed = mock.Mock(reviewer={"id": run["id"]}, report_path=None)
        failed.to_dict.return_value = dict(run, status="failed")
        with mock.patch.object(round_output.review, "read_reports", return_value=([], [])) as read:
            _, stale = round_output.consolidate(workspace, [{"id": run["id"]}], [failed], 1, "", None)
        self.assertEqual((read.call_args[0][1], stale), ([], [run["id"]]))

    def test_the_reviewers_are_given_no_contents(self):
        with mock.patch.object(MockProvider, "run", autospec=True, side_effect=MockProvider.run) as run:
            self.assertEqual(self.review()[0], 0)
        self.assertTrue(run.call_args_list)
        for call in run.call_args_list:
            self.assertIn("- go.sum (+2 -0)", call.args[1])
            self.assertNotIn("h1:x", call.args[1])

    def test_a_round_with_contents_is_not_marked(self):
        self.change()
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("names and line counts only", err)
        self.assertEqual(self.report()["coverage"]["change"], "complete")


class TestTriage(ReviewCase):
    def test_the_refused_triages(self):
        data = self.reviewed()
        first = str(data["findings"][0]["id"])
        for argv, said in (
            (("triage", first, "--status", "accepted"), "needs --note"),
            (("triage", "P1", "--status", "rejected"), "pre-existing note"),
            (("triage", first, "--status", "deferred"), "--status must be"),
            (("triage", "F99", "--status", "rejected"), "not a finding"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused_untouched(2, *argv))

    def test_accepted_with_a_note(self):
        data = self.reviewed()
        first = str(data["findings"][0]["id"])
        code, out, err = run_cli("triage", first, "--status", "accepted", "--note", "Print the right word.")
        self.assertEqual(code, 0, out + err)
        finding = next(f for f in self.report()["findings"] if str(f["id"]) == first)
        self.assertEqual((finding["triage"], finding["triage_note"]), ("accepted", "Print the right word."))


class TestAccept(ReviewCase):
    def settled(self) -> None:
        """A clean round on the tested tree: nothing to triage, nothing to fix."""
        self.reviewed("NO_FINDINGS\n")

    def test_a_clean_round_is_accepted_and_pinned(self):
        self.settled()
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        entry = self.state()[acceptance_mod.STAGE]
        self.assertEqual((entry["note"], entry["confirmed_by"]), (NOTE, "human"))
        self.assertEqual(entry["tree"], ws.write_tree(self.project))
        problem = home_state.gate_problem(self.store, self.workspace().workflow, acceptance_mod.STAGE, entry)
        self.assertEqual(problem, "")
        self.assertIn("Reviewed:", out)
        # Every seat is on mock: one vendor, said on stderr.
        self.assertIn("warning: ", err)

    def test_the_human_gate(self):
        self.settled()
        for argv, said in (
            (("accept",), "a note in the human's own words is required"),
            (("accept", "--note", "one\ntwo"), "the note must be one line"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused_untouched(2, *argv))
        self.set_env("GIT_ALLOW_PROTOCOL", "dev-orchestra-none")
        self.assertIn("launched role's environment", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_a_live_marker_refuses_accept(self):
        """Live marker: a role run held by a live child, and a live pid
        whose start cannot be read, both refuse ``accept`` until it ends."""
        self.settled()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        os.makedirs(self.store.live_dir, exist_ok=True)
        marker = {
            "pid": child.pid,
            "started": execution_tree.process_started(child.pid),
            "stage": "implementer",
            "workflow": self.workspace().workflow,
        }
        ws.write_json(os.path.join(self.store.live_dir, "%d.json" % child.pid), marker)
        self.assertIn("pid %d" % child.pid, self.refused_untouched(2, "accept", "--note", NOTE))
        with mock.patch.object(execution_tree, "process_started", return_value=None):
            self.assertIn("a role run is live", self.refused_untouched(2, "accept", "--note", NOTE))
        child.kill()
        child.wait()
        self.assertEqual(run_cli("accept", "--note", NOTE)[0], 0)

    def test_untriaged(self):
        self.reviewed()
        self.assertIn("untriaged", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_accepted_not_fixed(self):
        data = self.reviewed()
        ids = [str(f["id"]) for f in data["findings"]]
        self.assertEqual(run_cli("triage", *ids, "--status", "accepted", "--note", "Fix it.")[0], 0)
        self.assertIn("accepted findings are not fixed", self.refused_untouched(2, "accept", "--note", NOTE))

    # -- the last permitted round: its fix is re-tested, not re-reviewed ----

    def at_the_cap_with_an_accepted_finding(self) -> None:
        """A one-round review whose one high finding is accepted: the final pass is owed."""
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={
                "design": {"max_iterations": 2},
                "code": {"max_iterations": 1},
                "whole_change_recheck": False,
            },
        )
        data = self.reviewed()
        ids = [str(f["id"]) for f in data["findings"]]
        self.assertEqual(run_cli("triage", *ids, "--status", "accepted", "--note", "Fix it.")[0], 0)

    def fixed(self) -> None:
        self.edits("fixer", files={"src/app.py": "print('fixed')\n"})
        with mock_writing():
            code, out, err = run_cli("fix")
        self.assertEqual(code, 0, out + err)

    def test_the_final_pass_pending_is_refused(self):
        self.at_the_cap_with_an_accepted_finding()
        said = self.refused_untouched(2, "accept", "--note", NOTE)
        self.assertIn("the code final pass is pending: fix them", said)

    def test_the_final_pass_retest_is_refused(self):
        self.at_the_cap_with_an_accepted_finding()
        self.fixed()
        said = self.refused_untouched(2, "accept", "--note", NOTE)
        self.assertIn("the code final pass is retest: run `test` on the fix", said)

    def test_the_final_pass_blocked_is_refused(self):
        """Accepted findings left unfixed with the fixer's budget spent are not accepted."""
        self.at_the_cap_with_an_accepted_finding()
        book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
        for _ in range(ledger_mod.DEFAULT_BUDGETS["review_fixer"]):
            book.consume("review_fixer")
        said = self.refused_untouched(2, "accept", "--note", NOTE)
        self.assertIn("the code final pass is blocked", said)
        self.assertIn("fixer's budget (review_fixer) is spent", said)

    def test_the_final_pass_done_accepts_a_differing_reviewed_tree(self):
        """The fix re-tested and not re-reviewed is accepted, and the note gives no reason."""
        self.at_the_cap_with_an_accepted_finding()
        self.fixed()
        self.run_tests()
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertIn("note: the last fix was re-tested, not re-reviewed -- say so in the report", err)
        self.assertNotIn("round cap", err)
        entry = self.state()[acceptance_mod.STAGE]
        self.assertEqual(entry["reviewed"]["state"], acceptance_mod.CHANGED)
        self.assertEqual(entry["tested"]["state"], acceptance_mod.SAME)

    def test_a_tested_tree_that_differs_is_refused_after_the_final_pass(self):
        self.at_the_cap_with_an_accepted_finding()
        self.fixed()
        self.run_tests()
        self.write("src/app.py", "print('after the re-test')\n")
        self.assertIn("not the tested one", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_an_orchestrator_only_change_is_accepted(self):
        self.settled()
        self.write("sub/.dev-orchestra.json", "{}\n")
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        entry = self.state()[acceptance_mod.STAGE]
        self.assertEqual(entry["reviewed"]["state"], acceptance_mod.ORCHESTRATOR_ONLY)
        self.assertEqual(entry["reviewed"]["orchestrator_files"], ["sub/.dev-orchestra.json"])

    def test_a_dirty_submodule_is_refused(self):
        self.settled()
        for dirty, said in ((["vendor/lib"], "vendor/lib"), (None, "git could not check them")):
            with (
                self.subTest(dirty=dirty),
                mock.patch.object(acceptance_mod, "dirty_submodules", return_value=dirty),
            ):
                refused = self.refused_untouched(2, "accept", "--note", NOTE)
                self.assertIn("submodules have edits no tree records", refused)
                self.assertIn(said, refused)

    def test_a_snapshot_no_seat_reviewed_is_refused(self):
        """A review refused over ``max_chars`` after its snapshot was taken leaves one
        no seat saw; the clean report of the tree before is not taken for it."""
        self.settled()
        self.change(text="print('%s')\n" % ("x" * 200))
        self.run_tests()
        self.configure(
            tests={"commands": list(self.COMMANDS)},
            review={"design": {"max_iterations": 2}, "context": {"max_chars": 10}},
        )
        self.assertEqual(self.review()[0], 3)
        said = self.refused_untouched(2, "accept", "--note", NOTE)
        self.assertIn("the review snapshot on disk was not reviewed", said)
        self.assertIn("run `review`", said)

    def test_a_round_no_seat_came_back_from_is_refused(self):
        """A round whose every seat failed reviewed nothing."""
        self.reply("code_reviewer", FINDING)
        self.change()
        self.run_tests()
        with mock.patch.dict(os.environ, {"DEV_ORCHESTRA2_MOCK_FAIL": "1"}):
            code, out, err = self.review()
        self.assertEqual(code, 1, out + err)
        self.assertIn("0 successful", out)
        said = self.refused_untouched(2, "accept", "--note", NOTE)
        self.assertIn("no reviewer came back ok on the reviewed snapshot", said)

    def test_a_file_edited_after_the_review(self):
        self.settled()
        self.write("src/app.py", "print('after the review')\n")
        self.assertIn("not the reviewed one", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_a_file_edited_and_tested_after_the_review(self):
        self.settled()
        self.change(text="print('after the review')\n")
        self.run_tests()
        self.assertIn("not the reviewed one", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_the_last_test_failed(self):
        self.settled()
        with self.failing_tests():
            self.assertEqual(run_cli("test")[0], 1)
        self.assertIn("last test did not pass", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_a_test_event_edited_in_state_json_refuses_with_2(self):
        self.settled()
        state = self.state()
        tested = [e for e in state["events"] if e.get("stage") == "test"]
        tested[-1]["tree"] = "0" * 40
        self.workspace().write_state(state)
        self.assertIn("gate record edited", self.refused_untouched(2, "accept", "--note", NOTE))

    def test_a_change_inside_the_workflow_dir_only(self):
        self.settled()
        ws.write_text(os.path.join(self.workspace().dir, "notes.md"), "the orchestrator's notes\n")
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)


class TestCodeRefusalTable(ReviewCase):
    """The code half: the command-table refusals no other case here walks with the whole check.

    Each row exits as the table says, runs no seat and leaves ``state.json`` byte-identical
    (``refused_untouched``). The rows the classes above already walk that way are not repeated.
    """

    #: The code commands, each of which loads the cast before anything else.
    CAST_READERS = (
        ("implement",),
        ("implement", "--detach"),
        ("test",),
        ("test", "--detach"),
        ("review",),
        ("review", "--detach"),
        ("fix",),
        ("fix", "--detach"),
        ("triage", "F1", "--status", "rejected"),
        ("accept", "--note", NOTE),
    )

    def test_before_any_writing_run(self):
        for argv, code, said in (
            (("test",), 2, "no implement or fix"),
            (("test", "--detach"), 2, "no implement or fix"),
            (("triage", "F1", "--status", "rejected"), 2, "no code round to triage"),
            (("stop", "clear", "--note", NOTE), 2, "nothing to clear"),
            (("stop", "clear"), 2, "nothing to clear"),
            (("stop", "clear", "--note", "one\ntwo"), 2, "nothing to clear"),
            (("jobs", "wait", "no-such-job"), 2, "no such job: no-such-job"),
            (("jobs", "show", "no-such-job"), 2, "no such job: no-such-job"),
            (("jobs", "cancel", "no-such-job"), 2, "no such job: no-such-job"),
        ):
            self.assertTrue(said, argv)
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused_untouched(code, *argv))
        self.assertEqual(jobs_mod.list_jobs(self.workspace()), [], "a job was started")

    def test_a_cast_digest_that_differs(self):
        self.reviewed()
        path = cast_mod.cast_path(self.workspace())
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n")
        jobs_before = jobs_mod.list_jobs(self.workspace())
        for argv in self.CAST_READERS:
            with self.subTest(argv=argv):
                self.assertIn("digest differs", self.refused_untouched(2, *argv))
        self.assertEqual(jobs_mod.list_jobs(self.workspace()), jobs_before, "a job was started")

    def test_stop_clear_without_a_note_while_a_stop_is_recorded(self):
        self.change()
        home_state.record_stop(self.store, "ref", self.workspace().workflow, ["HEAD moved"])
        for argv, said in (
            (("stop", "clear"), "a note in the human's own words is required"),
            (("stop", "clear", "--note", "one\ntwo"), "the note must be one line"),
        ):
            with self.subTest(argv=argv):
                self.assertIn(said, self.refused_untouched(2, *argv))
        self.assertIsNotNone(home_state.read_stop(self.store))


if __name__ == "__main__":
    unittest.main()
