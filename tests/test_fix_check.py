"""The fix check: what it is given, what each outcome records and stops, and what follows.

Every run is a ``fix`` or a ``test`` as a user types it, with the seats on ``mock``.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import types
import unittest
from typing import Any, ClassVar, Dict, Iterator, List, Optional, Sequence
from unittest import mock

from helpers import TEST_WORKFLOW, mock_writing, run_cli
from test_fallback import OTHER, THIRD, install_thirdmock, runs_of, script, script_left
from test_fix_handoff import SECRET, HandoffCase
from test_review_pipeline2 import FIXED, PipelineCase, recorded_prompts
from test_stages_review import FINDING, NOTE, ReviewCase

from orchestra import (
    drive,
    execution,
    fallback,
    fix_check,
    fix_states,
    handoffs,
    home_state,
    interventions,
    metrics,
    review_snapshot,
    stage_context,
    stages_build,
    stop_kinds,
)
from orchestra import ledger as ledger_mod
from orchestra import workspace as ws
from orchestra.providers.mock import MockProvider

CLEAR_NOTE = "I read the report: go on."


def answer(verdict: str = "fixed", problems: str = "NO_FINDINGS\n") -> str:
    """A checker's reply on F1 alone."""
    return "## Fix check\n- F1: %s -- because\n\n## New problems\n%s" % (verdict, problems)


class CheckCase(HandoffCase):
    """An accepted finding on ``lib.py``, its fix, and the record its check left."""

    def another_round(self, number: int, **fields: Any) -> None:
        """A later code round with the finding accepted again, so ``fix`` has something to do."""
        self.workspace().record_event(
            "review", "ok", {"iteration": number, "reviewers": [{"id": "seat", "invoked": True}]}
        )
        self.accepted(iteration=number, **fields)

    def record(self, number: int = 1) -> Optional[Dict[str, Any]]:
        return ws.read_json(os.path.join(handoffs.fix_dir(self.workspace(), number), fix_check.RECORD), None)

    def checks(self) -> List[Dict[str, Any]]:
        """The trace line of every run of the checker, in order."""
        return [line for line in self.traced() if line.get("role") == "fix_checker"]

    def retries(self, value: int) -> None:
        """The next fix sets ``RETRIES`` to ``value``."""
        self.edits("fixer", files={"lib.py": "RETRIES = %d\n" % value})

    def assert_fix_stop(self, kind: str, number: int = 1) -> Dict[str, Any]:
        """The workflow's stop, and no stop of the repository; ``drive`` stops too, naming the report."""
        stop = self.state().get("fix_stop") or {}
        self.assertEqual((stop.get("kind"), stop.get("round")), (kind, number))
        self.assertNotIn("scope_stop", self.state())
        self.assertIsNone(home_state.read_stop(self.store))
        self.assertTrue(os.path.isfile(os.path.join(self.project, *stop["report"].split("/"))))
        code, out, err = run_cli("drive")
        self.assertEqual(code, 10, out + err)
        self.assertIn(drive.FIX_STOP_NOTE % (kind, stop["report"]), err)
        return stop

    def lift(self) -> None:
        code, out, err = run_cli("stop", "clear", "--note", CLEAR_NOTE)
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("fix_stop", self.state())


class Budget(CheckCase):
    def test_exhausted_stops_unreviewed_fix(self):
        """The fourth fix has no check left; it is applied, and the human is asked."""
        for number in (1, 2, 3):
            self.another_round(number)
            self.retries(10 + number)
            code, out, err = self.fix()
            self.assertEqual(code, 0, out + err)
        self.another_round(4)
        self.retries(14)
        code, out, err = self.fix()
        self.assertEqual(code, 10, out + err)
        self.assertEqual(self.text("lib.py"), "RETRIES = 14\n")
        self.assertEqual(len(self.checks()), 3, "a check ran with its budget spent")
        found = self.record(4) or {}
        self.assertEqual((found["status"], found["stop"]), ("budget-spent", "unreviewed-fix"))
        self.assertEqual((found["budget"], found["attempts"]), ({"used": 3, "limit": 3}, []))
        self.assert_fix_stop("unreviewed-fix", 4)


class View(CheckCase):
    """What the checker is shown, and where it runs."""

    def test_runs_after_clean_apply_in_user_tree(self):
        self.accepted()
        self.retries(5)
        # ``fixed`` only for a prompt that holds the applied line; any other gets the reply that stops.
        by_marker = os.path.join(self.mock_dir, "fix_checker.by-marker.json")
        with open(by_marker, "w", encoding="utf-8") as handle:
            json.dump({"+RETRIES = 5": answer()}, handle)
        self.reply("fix_checker", answer("not-fixed"))
        code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertIn("fix check ok: F1 fixed", out)
        (line,) = self.checks()
        self.assertEqual(os.path.realpath(line["cwd"]), os.path.realpath(self.project))
        found = self.record() or {}
        self.assertEqual(found["cwd"], os.path.realpath(self.project))
        self.assertEqual(found["prompt_sha256"], line["prompt_sha256"])
        self.assertEqual((found["status"], found["stop"], found["to_human"]), ("ok", None, []))
        self.assertEqual(found["verdicts"], [{"finding": "F1", "answer": "fixed", "why": "because"}])
        self.assertEqual(found["seat"]["source"], fix_check.FROM_CAST)

    def test_new_file_in_fix_reaches_checker(self):
        self.accepted(triage_scope=["lib.py", "helper.py"])
        unique = "ONLY_IN_THE_NEW_FILE = 41"
        self.edits("fixer", files={"lib.py": "RETRIES = 5\n", "helper.py": unique + "\n"})
        order: List[str] = []
        real_tree, real_run = ws.write_tree, MockProvider.run
        prompts: List[str] = []

        def write_tree(*args: Any, **kwargs: Any) -> str:
            found = real_tree(*args, **kwargs)
            order.append(found)
            return found

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("role") == "fix_checker":
                order.append("checker")
                prompts.append(prompt)
            return real_run(provider, prompt, *args, **kwargs)

        with mock.patch.object(ws, "write_tree", write_tree), mock.patch.object(MockProvider, "run", run):
            code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        (prompt,) = prompts
        self.assertIn("+" + unique, prompt)
        checked = str((self.record() or {})["checked_tree"])
        self.assertIn(checked, order[: order.index("checker")], "the tree was recorded after the run began")
        code, listed, _ = ws.git(["ls-tree", "-r", "--name-only", checked], self.project)
        self.assertEqual(code, 0)
        self.assertIn("helper.py", listed.splitlines())

    def test_user_edit_outside_applied_paths_not_sent(self):
        """An edit made to another file while the fixer ran is in the tree, and not in the diff."""
        self.accepted()
        mine = "print('typed by the user meanwhile')\n"
        with (
            self.by_place("fixer", {"fix-r1": {"files": {"lib.py": "RETRIES = 5\n"}}}, main={"app.py": mine}),
            recorded_prompts() as found,
        ):
            code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.text("app.py"), mine)
        (prompt,) = found.of("fix_checker")
        self.assertIn("+RETRIES = 5", prompt)
        self.assertNotIn("typed by the user meanwhile", prompt)
        self.assertEqual((self.record() or {})["inputs"]["applied"], ["lib.py"])

    def test_applied_secrets_not_sent(self):
        """The applied diff is redacted, and a secret-named file is a diffstat only."""
        self.accepted(triage_scope=["lib.py", "config.yml", "credentials.txt"])
        hidden = "no-pattern-knows-this-line"
        self.edits(
            "fixer",
            files={"lib.py": "RETRIES = 5\n", "config.yml": SECRET, "credentials.txt": hidden + "\n"},
        )
        with recorded_prompts() as found:
            code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.text("config.yml"), SECRET)
        (prompt,) = found.of("fix_checker")
        self.assertIn("+RETRIES = 5", prompt)
        self.assertIn("+api_key: [redacted]", prompt)
        self.assertIn("- `credentials.txt` (+1 -0)", prompt)
        for secret in ("abcdefghijklmnop1234", hidden):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, prompt)
        self.assertEqual((self.record() or {})["inputs"]["protected_diffstat_only"], ["credentials.txt"])

    def test_failing_input_and_wrong_result_reach_fixer_and_checker(self):
        asked: Dict[str, Any] = {
            "failing_input": "retry([]) with no items",
            "wrong_result": "it raises IndexError",
        }
        self.accepted(category="tests", **asked)
        self.retries(5)
        with recorded_prompts() as found:
            code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        for role in ("fixer", "fix_checker"):
            (prompt,) = found.of(role)
            for text in ("Failing input", "Wrong result", *asked.values()):
                with self.subTest(role=role, text=text):
                    self.assertIn(text, prompt)


class CheckerOptions(CheckCase):
    """The options of ``roles.fix_checker`` in the global file."""

    OPTIONS: ClassVar[Dict[str, Any]] = {"args": ["--add-dir", "../docs"]}

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        checker = {"provider": "mock", "options": self.OPTIONS}
        super().configure({"fix_checker": checker, **(roles or {})}, drop, **blocks)

    def test_they_reach_the_provider(self):
        self.accepted()
        self.retries(5)
        given: List[Any] = []
        real_run = MockProvider.run

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("role") == "fix_checker":
                given.append(kwargs.get("options"))
            return real_run(provider, prompt, *args, **kwargs)

        # The mock takes no raw argument of a reading run; Claude, say, takes this one.
        allowed = mock.patch.object(MockProvider, "refused_read_only_args", return_value=[])
        with allowed, mock.patch.object(MockProvider, "run", run):
            code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(given, [self.OPTIONS])
        (line,) = self.checks()
        self.assertEqual(line["command"][-2:], self.OPTIONS["args"])


class AppliedDiff(CheckCase):
    def test_a_long_list_of_paths_is_diffed_in_parts(self):
        """Each file's hunk once, however many calls it takes; in one call, the whole list as before."""
        names = ["a.py", "b.py", "c.py"]
        base = ws.write_tree(self.project)
        for name in names:
            self.write(name, "X = 1\n")
        checked = ws.write_tree(self.project)
        whole = fix_check.applied_diff(self.project, base, checked, names) or ""
        real = ws.git
        diffs: List[List[str]] = []

        def git(args: Sequence[str], *rest: Any, **kwargs: Any) -> Any:
            if "diff" in args:
                diffs.append(list(args))
            return real(args, *rest, **kwargs)

        with mock.patch.object(ws, "git", git), mock.patch.object(review_snapshot, "_PATHS_BUDGET", 1):
            parted = fix_check.applied_diff(self.project, base, checked, names) or ""
        self.assertEqual(len(diffs), 3)
        self.assertEqual(parted, whole)
        for name in names:
            self.assertEqual(parted.count("diff --git a/%s b/%s" % (name, name)), 1, name)

    def test_a_diff_git_cannot_give_whole_is_none(self):
        base = ws.write_tree(self.project)
        for name in ("one.py", "two.py"):
            self.write(name, "X = 1\n")
        checked = ws.write_tree(self.project)
        real = ws.git

        def git(args: Sequence[str], *rest: Any, **kwargs: Any) -> Any:
            if ":(literal)two.py" in args:
                return 128, "", "fatal"
            return real(args, *rest, **kwargs)

        failing = mock.patch.object(
            review_snapshot, "range_entries", side_effect=review_snapshot.ReviewError("no list")
        )
        for name, patched in (("the list", failing), ("the second batch", mock.patch.object(ws, "git", git))):
            with self.subTest(fails=name), patched, mock.patch.object(review_snapshot, "_PATHS_BUDGET", 1):
                self.assertIsNone(fix_check.applied_diff(self.project, base, checked, ["one.py", "two.py"]))

    def test_a_rename_is_not_split_between_calls(self):
        names = ["old.py", "new.py", "was.py", "now.py"]
        body = "".join("LINE_%d = %d\n" % (n, n) for n in range(20))
        self.write("old.py", body)
        self.write("was.py", body.replace("LINE", "ROW"))
        base = ws.write_tree(self.project)
        os.remove(os.path.join(self.project, "old.py"))
        os.remove(os.path.join(self.project, "was.py"))
        self.write("new.py", body + "MORE = 1\n")
        self.write("now.py", body.replace("LINE", "ROW") + "MORE = 2\n")
        self.write(".gitattributes", "now.py -diff\n")
        checked = ws.write_tree(self.project)
        for git, patched in (("leaves the attributes aside", None), ("reads them, as before 2.41", {})):
            with (
                self.subTest(git=git),
                contextlib.ExitStack() as stack,
                mock.patch.object(review_snapshot, "_PATHS_BUDGET", 1),
            ):
                if patched is not None:
                    stack.enter_context(mock.patch.object(ws, "no_attributes", return_value=patched))
                diff = fix_check.applied_diff(self.project, base, checked, names) or ""
                for line in ("rename from old.py", "rename from was.py", "+MORE = 1", "+MORE = 2"):
                    self.assertEqual(diff.count(line), 1, line)
                self.assertNotIn("deleted file", diff)

    def test_a_file_the_attributes_call_binary_has_its_line_counts(self):
        found = re.search(r"(\d+)\.(\d+)", self.git("--version").stdout)
        assert found is not None
        if (int(found.group(1)), int(found.group(2))) < (2, 41):
            self.skipTest("git before 2.41 ignores GIT_ATTR_SOURCE")
        self.write("lib.py", "RETRIES = 1\n")
        base = ws.write_tree(self.project)
        self.write(".gitattributes", "lib.py -diff\n")
        self.write("lib.py", "RETRIES = 7\n")
        result = ws.write_tree(self.project)
        self.assertEqual(handoffs.diffstats(self.project, base, result, ["lib.py"]), {"lib.py": "+1 -1"})

    def test_the_fix_cannot_hide_its_change_as_binary(self):
        base = ws.write_tree(self.project)
        self.write(".gitattributes", "lib.py -diff\n")
        self.write("lib.py", "RETRIES = 7\n")
        self.write("data.raw", "raw \0 one\n")
        checked = ws.write_tree(self.project)
        paths = ["lib.py", "data.raw"]
        with self.subTest(git="leaves the attributes aside"):
            aside: List[bool] = []
            real = ws.git

            def git(args: Sequence[str], *rest: Any, **kwargs: Any) -> Any:
                if "diff" in args:
                    aside.append("GIT_ATTR_SOURCE" in (kwargs.get("env") or {}))
                return real(args, *rest, **kwargs)

            with mock.patch.object(ws, "git", git):
                diff = fix_check.applied_diff(self.project, base, checked, paths) or ""
            self.assertIn("+RETRIES = 7", diff)
            self.assertIn("Binary files", diff)
            self.assertTrue(aside)
            self.assertNotIn(False, aside)
        with (
            self.subTest(git="reads them all the same, as before 2.41"),
            mock.patch.object(ws, "no_attributes", return_value={}),
        ):
            diff = fix_check.applied_diff(self.project, base, checked, paths) or ""
            self.assertIn("+RETRIES = 7", diff)
            self.assertEqual(diff.count("Binary files"), 1)


class Statuses(CheckCase):
    """Two vendors for the check: ``othermock`` sits it, ``thirdmock`` is its one fallback."""

    def configure(
        self, roles: Optional[Dict[str, Any]] = None, drop: Sequence[str] = (), **blocks: Any
    ) -> None:
        install_thirdmock(self)
        seats = {"fix_checker": {"provider": OTHER}, "design_reviewer": {"provider": THIRD}}
        super().configure(
            dict(seats, **(roles or {})), drop, providers={"fallback_allow": [OTHER, THIRD]}, **blocks
        )

    def assert_unreviewed(self, number: int, status: str, reason: str) -> Dict[str, Any]:
        """The fix of round ``number``: applied, not checked, and stopped for the human."""
        self.retries(20 + number)
        code, out, err = self.fix()
        self.assertEqual(code, 10, out + err)
        self.assertEqual(script_left(self), {}, "every scripted failure was used")
        self.assertEqual(self.text("lib.py"), "RETRIES = %d\n" % (20 + number))
        found = self.record(number) or {}
        self.assertEqual((found["status"], found["stop"]), (status, "unreviewed-fix"))
        self.assertIn(reason, found["reason"])
        self.assert_fix_stop("unreviewed-fix", number)
        self.lift()
        return found


class Status(Statuses):
    def test_non_ok_statuses_end_to_end(self):
        with self.subTest(status="failed", reason="unparsed"):
            self.another_round(1)
            script(self, {OTHER: ["unparsed"] * 2, THIRD: ["unparsed"] * 2})
            found = self.assert_unreviewed(1, "failed", "unparsed")
            self.assertEqual(runs_of(self, "fix_checker"), [OTHER, OTHER, THIRD, THIRD])
            tails = [line["prompt_tail"] for line in self.checks()]
            self.assertNotIn(fallback.FORMAT_REMINDER, tails[0])
            self.assertIn(fallback.FORMAT_REMINDER, tails[1])
            self.assertEqual(
                [(a["provider"], a["class"]) for a in found["attempts"]],
                [(OTHER, "unparsed"), (OTHER, "unparsed"), (THIRD, "unparsed"), (THIRD, "unparsed")],
            )
        with self.subTest(status="failed", reason="a vendor's error"):
            self.another_round(2)
            script(self, {OTHER: ["auth"], THIRD: ["quota"]})
            found = self.assert_unreviewed(2, "failed", "quota")
            self.assertEqual(
                [(a["provider"], a["class"]) for a in found["attempts"]], [(OTHER, "auth"), (THIRD, "quota")]
            )
        runs = len(self.checks())
        with self.subTest(status="budget-spent"):
            self.another_round(4)
            book = ledger_mod.Ledger(self.workspace(), ledger_mod.budget_settings({}))
            while book.remaining("fix_check"):
                book.consume("fix_check")
            self.assert_unreviewed(4, "budget-spent", "fix_check")
        self.assertEqual(len(self.checks()), runs, "a check with no budget ran")

    def test_apply_failed_no_stop(self):
        """Nothing was applied, so there is nothing to check; the fix can run again."""
        self.accepted()
        self.retries(5)
        with mock.patch.object(
            stages_build.units_merge, "apply", side_effect=stages_build.units_merge.MergeError("boom")
        ):
            code, out, err = self.fix()
        self.assertEqual(code, 1, out + err)
        self.assertIsNone(self.record())
        self.assertNotIn(fix_states.OWED, self.state())
        self.assertEqual((self.events("fix_check"), self.state().get("fix_stop")), ([], None))
        # The failed fix's worktree is kept for the human, who is done with it.
        kept = self.events("review_fixer")[-1]["worktree_kept"]
        self.assertEqual(ws.git(["worktree", "remove", "--force", kept], self.project)[0], 0)
        code, out, err = self.fix()
        self.assertEqual(code, 0, out + err)
        self.assertEqual((self.record() or {})["status"], "ok")

    def test_partial_apply_keeps_existing_stop(self):
        self.accepted()
        self.retries(5)
        failure = stages_build.units_merge.NotPutBack("could not put back: lib.py")
        with mock.patch.object(stages_build.units_merge, "apply", side_effect=failure):
            code, out, err = self.fix()
        self.assertEqual(code, 10, out + err)
        found = self.record() or {}
        self.assertEqual((found["status"], found["stop"]), ("partial-apply", None))
        self.assertNotIn("fix_stop", self.state())
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "partial-apply")
        self.assertEqual(self.checks(), [])
        self.assertEqual([event["status"] for event in self.events("fix_check")], ["skipped"])
        # Part of the fix may be in the tree: its check is owed once the human lifts the stop.
        self.assertEqual(self.state()[fix_states.OWED]["findings"], ["F1"])
        self.lift()
        proposed = ws.read_json(self.workspace().next_path, {}) or {}
        self.assertEqual([entry["command"] for entry in proposed["allowed"]], ["test"])

    def test_no_diff_stops_unreviewed_fix(self):
        """git cannot compare the trees: no run is made, and the human is asked."""
        self.accepted()
        with mock.patch.object(fix_check, "applied_diff", return_value=None):
            found = self.assert_unreviewed(1, "failed", fix_check.NO_DIFF)
        self.assertEqual((found["attempts"], self.checks()), ([], []))


class DeferredCase(CheckCase):
    """A check that is not made at once: what it leaves, and the ``test`` that makes it."""

    @contextlib.contextmanager
    def checks_at_each_command(self) -> Iterator[List[int]]:
        """How many checks had run when ``test`` ran each of its commands."""
        found: List[int] = []
        real = execution.execute

        def execute(*args: Any, **kwargs: Any) -> Any:
            found.append(len(self.checks()))
            return real(*args, **kwargs)

        with mock.patch.object(execution, "execute", execute):
            yield found

    @contextlib.contextmanager
    def conflicting(self, number: int, **outside: str) -> Iterator[None]:
        """The fixer of round ``number`` and the user both edit ``lib.py``; ``outside`` is left out."""
        self.another_round(number)
        files = {"lib.py": "RETRIES = %d5\n" % number, **outside}
        with self.by_place(
            "fixer", {"fix-r%d" % number: {"files": files}}, main={"lib.py": "RETRIES = %d2\n" % number}
        ):
            yield

    def conflicted(self, number: int, **outside: str) -> None:
        """A fix that conflicts with the user's edit (exit 7), then the user's resolution."""
        with self.conflicting(number, **outside):
            code, out, err = self.fix()
        self.assertEqual(code, 7, out + err)
        found = self.record(number) or {}
        self.assertEqual((found["status"], found["stop"]), ("conflicts", None))
        self.assertNotIn("fix_stop", self.state())
        self.write("lib.py", "RETRIES = %d9\n" % number)

    def count_test_runs(self) -> int:
        return len(self.events("test")) + len(self.events("re-test"))

    def counted(self) -> Dict[str, int]:
        """The task's fix checks, as ``report metrics`` counts them."""
        group: Any = [types.SimpleNamespace(state=self.state())]
        return metrics.fix_checks(group)


class Conflicts(DeferredCase):
    def test_conflicts_checked_at_test(self):
        self.conflicted(1)
        self.assertEqual(self.checks(), [])
        # Deferred, and shown so: never as a check that went well.
        self.assertEqual(self.events("fix_check")[-1]["status"], "pending")
        self.assertIn("fix_check (pending)", run_cli("status")[1])
        self.assertEqual(self.counted(), {"pending": 1})
        self.assertIn("has not been checked", self.refused_untouched(2, "accept", "--note", NOTE))
        with self.checks_at_each_command() as seen:
            code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seen, [1] * len(self.COMMANDS), "a command ran before the check")
        self.assertEqual(len(self.checks()), 1)
        self.assertEqual(((self.record(1) or {})["status"], self.count_test_runs()), ("ok", 1))
        self.assertEqual(self.counted(), {"ok": 1, "pending": 1})

        self.conflicted(2)
        self.reply("fix_checker", answer("not-fixed"))
        with self.checks_at_each_command() as seen:
            code, out, err = run_cli("test")
        self.assertEqual(code, 10, out + err)
        self.assertEqual(seen, [], "a command ran on a fix the check stopped")
        self.assertEqual((len(self.checks()), self.count_test_runs()), (2, 1))
        self.assert_fix_stop("fix-check", 2)

    def test_conflicts_with_rejected_files_stop_at_test(self):
        """What the fixer left out is still the human's to see once the conflicts are resolved."""
        self.conflicted(1, **{"app.py": "print('x')\n"})
        with self.checks_at_each_command() as seen:
            code, out, err = run_cli("test")
        self.assertEqual(code, 10, out + err)
        self.assertIn("SX1 changed files that were not applied: app.py", err)
        self.assertEqual((seen, self.count_test_runs()), ([], 0))
        self.assertEqual(self.text("app.py"), "print('app')\n")
        self.assert_fix_stop("fix-check", 1)


class Interrupted(DeferredCase):
    """A check cut short is owed until it is made."""

    def test_an_interrupted_check_runs_at_test(self):
        self.accepted()
        self.retries(5)
        with (
            mock.patch.object(fix_check, "_launch", side_effect=KeyboardInterrupt),
            contextlib.suppress(KeyboardInterrupt),
        ):
            self.fix()
        self.assertEqual(self.text("lib.py"), "RETRIES = 5\n")
        self.assertEqual((self.events("fix_check"), self.checks()), ([], []))
        owed = fix_check.pending(self.workspace()) or {}
        self.assertEqual((owed.get("stage"), owed.get("check_owed")), ("review_fixer", True))
        self.assertIn("has not been checked", self.refused_untouched(2, "accept", "--note", NOTE))
        with self.checks_at_each_command() as seen:
            code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seen, [1] * len(self.COMMANDS))
        self.assertEqual((self.record() or {})["status"], "ok")
        self.assertIsNone(fix_check.pending(self.workspace()))

    def test_a_fix_cut_short_before_its_event_is_checked_at_test(self):
        """The files are written and the run log says nothing yet: the check is owed all the same."""
        self.implemented()
        self.accepted()
        self.retries(5)
        with (
            mock.patch.object(stages_build.worktrees, "remove", side_effect=KeyboardInterrupt),
            contextlib.suppress(KeyboardInterrupt),
        ):
            self.fix()
        self.assertEqual(self.text("lib.py"), "RETRIES = 5\n")
        self.assertEqual([e for e in self.events("review_fixer") if e.get("status") == "ok"], [])
        self.assertEqual((self.events("fix_check"), self.checks()), ([], []))
        owed = self.state()[fix_states.OWED]
        self.assertEqual(
            (owed["iteration"], owed["findings"], owed["changed"], owed["scope_exceeded"]),
            (1, ["F1"], ["lib.py"], False),
        )
        self.assertTrue(ws.is_tree_id(owed["base_tree"]))
        self.assertIn("has not been checked", self.refused_untouched(2, "accept", "--note", NOTE))
        with mock_writing():
            self.assertIn("has not been checked", self.refused_untouched(2, "fix"))
        with self.checks_at_each_command() as seen, recorded_prompts() as found:
            code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(seen, [1] * len(self.COMMANDS), "a command ran before the check")
        (prompt,) = found.of("fix_checker")
        self.assertIn("+RETRIES = 5", prompt)
        self.assertEqual((self.record() or {})["status"], "ok")
        self.assertNotIn(fix_states.OWED, self.state())
        self.assertIsNone(fix_check.pending(self.workspace()))

    def test_a_fix_of_an_older_workflow_owes_none(self):
        """Its event has no ``check_owed``: only conflicts noted after it make it owe a check."""
        workspace = self.workspace()
        workspace.record_event("review_fixer", "ok", {"iteration": 1, "changed": ["lib.py"]})
        self.assertIsNone(fix_check.pending(workspace))
        workspace.record_event("fix_check", "ok", {"iteration": 1, "check": "conflicts"})
        self.assertIsNotNone(fix_check.pending(workspace))
        workspace.record_event("fix_check", "ok", {"iteration": 1, "check": "ok"})
        self.assertIsNone(fix_check.pending(workspace))


class Json(DeferredCase):
    """``--json``: one document on stdout, whatever the check found."""

    def fix_json(self, expected: int) -> "tuple[Dict[str, Any], str]":
        with mock_writing():
            code, out, err = run_cli("--json", "fix")
        self.assertEqual(code, expected, out + err)
        return json.loads(out), err

    def test_fix_json_ok_stop_and_conflicts(self):
        with self.subTest(outcome="ok"):
            self.another_round(1)
            self.retries(11)
            shown, _err = self.fix_json(0)
            self.assertEqual((shown["stage"], shown["fix_check"]["status"]), ("review_fixer", "ok"))
            self.assertIsNone(shown["fix_check"]["stop"])
        with self.subTest(outcome="stop"):
            self.another_round(2)
            self.retries(12)
            reply = self.reply("fix_checker", answer("not-fixed"))
            shown, err = self.fix_json(10)
            self.assertEqual((shown["fix_check"]["status"], shown["fix_check"]["stop"]), ("ok", "fix-check"))
            self.assertIn("F1 not-fixed", err)
            self.assert_fix_stop("fix-check", 2)
            self.lift()
            os.remove(reply)
        with self.subTest(outcome="conflicts"):
            with self.conflicting(3):
                shown, err = self.fix_json(7)
            self.assertEqual(shown["fix_check"]["status"], "conflicts")
            self.assertEqual(shown["conflicts"], ["lib.py"])
            self.assertIn("the fix check waits for them", err)
        self.assertEqual(len(self.checks()), 2)

    def test_test_json_with_a_pending_check(self):
        self.conflicted(1)
        code, out, err = run_cli("--json", "test")
        self.assertEqual(code, 0, out + err)
        shown = json.loads(out)
        self.assertEqual((shown["stage"], shown["status"]), ("re-test", "ok"))
        self.assertEqual(len(self.checks()), 1)


class RemovedByHand(CheckCase):
    def test_a_stop_removed_by_hand_still_holds(self):
        """The home pins the stop: taking its key out of ``state.json`` does not lift it."""
        self.accepted()
        self.retries(5)
        self.reply("fix_checker", answer("not-fixed"))
        self.assertEqual(self.fix()[0], 10)
        state = self.state()
        del state["fix_stop"]
        self.workspace().write_state(state)
        self.assertIn("stop clear --note", self.refused_untouched(2, "test"))
        self.lift()
        self.assertNotIn("fix_stop", home_state.gate_digests(self.store, TEST_WORKFLOW))
        self.assertIs(self.events("stop_clear")[-1]["fix_stop"]["removed_by_hand"], True)
        code, out, err = run_cli("test")
        self.assertEqual(code, 0, out + err)


class Unpinned(CheckCase):
    def test_a_stop_the_home_could_not_pin_holds_and_is_no_edit(self):
        """The home refuses the pin: said, and the stop is a fix stop still, not an edited record."""
        self.implemented()
        self.accepted()
        self.retries(5)
        self.reply("fix_checker", answer("not-fixed"))
        real = home_state.record_gate

        def record_gate(store: Any, workflow: str, gate: str, entry: Any) -> Any:
            if gate == stop_kinds.FIX_STOP:
                raise OSError("the home is read-only")
            return real(store, workflow, gate, entry)

        with mock.patch.object(home_state, "record_gate", record_gate):
            code, out, err = self.fix()
        self.assertEqual(code, 10, out + err)
        self.assertIn("warning: the fix stop could not be pinned in the 2.0 home", err)
        self.assertIs(self.state()["fix_stop"][stop_kinds.PINNED], False)
        self.assertNotIn(stop_kinds.FIX_STOP, home_state.gate_digests(self.store, TEST_WORKFLOW))
        self.assertIn("the fix check needs the human (fix-check)", self.refused_untouched(10, "test"))
        # ``design`` is no stage the stop holds: it is refused for its own reason alone.
        said = self.refused_untouched(2, "design")
        self.assertIn("implement is recorded for this workflow", said)
        self.assertNotIn("gate record edited", said)
        self.lift()


class ToTheHuman(CheckCase):
    def test_not_fixed_regressed_high_sx_go_to_human(self):
        minor = FINDING.replace("Severity: high", "Severity: medium")
        cases = (
            ("not-fixed", answer("not-fixed"), {}, "F1 not-fixed"),
            ("regressed", answer("regressed"), {}, "F1 regressed"),
            ("a new high", answer(problems=FINDING), {}, "new high: src/app.py:1"),
            # Named by its round, which is the fourth here.
            ("an SX", "", {"app.py": "print('x')\n"}, "SX4 changed files that were not applied: app.py"),
            ("a new medium", answer(problems=minor), {}, ""),
        )
        self.configure(
            tests={"commands": [list(c) for c in self.COMMANDS]},
            budgets={"fix_check": len(cases), "review_fixer": len(cases)},
        )
        for number, (name, reply, outside, said) in enumerate(cases, 1):
            with self.subTest(case=name):
                self.another_round(number)
                self.edits("fixer", files={"lib.py": "RETRIES = %d\n" % (10 + number), **outside})
                path = os.path.join(self.mock_dir, "fix_checker.txt")
                if reply:
                    self.reply("fix_checker", reply)
                elif os.path.exists(path):
                    os.remove(path)  # the built-in reply: every id fixed, the SX included
                code, out, err = self.fix()
                found = self.record(number) or {}
                self.assertEqual(found["status"], "ok")
                self.assertEqual(found["to_human"], [said] if said else [])
                if not said:
                    self.assertEqual((code, found["stop"]), (0, None), out + err)
                    self.assertNotIn("fix_stop", self.state())
                    self.assertIn("1 minor new problem(s)", out)
                    continue
                self.assertEqual((code, found["stop"]), (10, "fix-check"), out + err)
                self.assertIn(said, err)
                self.assert_fix_stop("fix-check", number)
                self.lift()

    def test_stop_clear_proposes_test_drive_resumes(self):
        self.accepted()
        self.retries(5)
        self.reply("fix_checker", answer("not-fixed"))
        self.assertEqual(self.fix()[0], 10)
        self.lift()
        proposed = ws.read_json(self.workspace().next_path, {}) or {}
        self.assertEqual([entry["command"] for entry in proposed["allowed"]], ["test"])
        self.assertIn("next: test", run_cli("status")[1])

        def off_path() -> int:
            records = ws.read_jsonl(self.workspace().interventions_path)
            return len([r for r in records if r.get("kind") == interventions.OFF_PATH])

        before = off_path()
        steps: List[str] = []

        def step(command: str, args: Dict[str, Any]) -> drive.StepResult:
            steps.append(command)
            # Only the test is run; whatever is proposed after it ends the drive.
            code = run_cli("test")[0] if command == "test" else 2
            return drive.StepResult("job-%d" % len(steps), code, 0.0)

        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            drive.drive(stage_context.open_context(self.project, TEST_WORKFLOW), run_step=step)
        self.assertEqual(steps[:1], ["test"], said.getvalue())
        tested = self.events("test") + self.events("re-test")
        self.assertEqual([event["status"] for event in tested], ["ok"])
        self.assertEqual(off_path(), before)


class StopsOneWorkflow(ReviewCase):
    def test_stop_does_not_block_other_commands(self):
        """Another workflow's fix stop refuses nothing here; this one's refuses ``review``."""
        stop = {"kind": "fix-check", "report": "x/fix-check.md", "round": 1, "checked_tree": None}
        other = ws.Workspace(self.project, workflow="another-task").ensure()
        other.write_state(dict(other.read_state(), fix_stop=stop))
        self.reply("code_reviewer", "NO_FINDINGS\n")
        self.change()
        self.run_tests()
        code, out, err = self.review()
        self.assertEqual(code, 0, out + err)
        self.workspace().write_state(dict(self.state(), fix_stop=stop))
        refused = self.refused_untouched(10, "review")
        self.assertIn("the fix check needs the human (fix-check): show them x/fix-check.md", refused)
        self.assertEqual(run_cli("status")[0], 0)


class AfterTheLastRound(PipelineCase):
    """The one round the configuration allows is spent; its accepted finding is fixed."""

    def reviewed_at_the_cap(self) -> None:
        self.settings(code={"max_iterations": 1}, whole_change_recheck=False)
        self.change()
        self.round_ok()
        self.triage_all()

    def said_of_the_tree(self) -> List[bool]:
        """Whether ``status``, then ``accept``, says the check was of another tree."""
        code, shown, err = run_cli("status")
        self.assertEqual(code, 0, shown + err)
        code, out, err = run_cli("accept", "--note", NOTE)
        self.assertEqual(code, 0, out + err)
        return [fix_check.ANOTHER_TREE in shown, fix_check.ANOTHER_TREE in err]

    def test_checked_tree_reader(self):
        self.reviewed_at_the_cap()
        self.fix(FIXED % 1)
        self.write("src/app.py", "print('edited after the check')\n")
        self.run_tests()
        self.assertEqual(self.said_of_the_tree(), [True, True])

    def test_the_check_runs_and_starts_no_round(self):
        """The budget of rounds is spent: still checked, and nothing said of the tree it checked."""
        self.reviewed_at_the_cap()

        def rounds() -> Any:
            workspace = self.workspace()
            return (
                sorted(os.listdir(workspace.rounds_dir)) if os.path.isdir(workspace.rounds_dir) else [],
                len(self.events("review")),
                self.report()["iteration"],
                runs_of(self, "code_reviewer"),
            )

        before = rounds()
        self.fix(FIXED % 1)
        self.assertEqual(rounds(), before)
        (event,) = self.events("fix_check")
        self.assertEqual((event["check"], event["iteration"]), ("ok", 1))
        self.assertEqual(runs_of(self, "fix_checker"), ["mock"])
        self.run_tests()
        self.assertEqual(self.said_of_the_tree(), [False, False])


class LeftOut(CheckCase):
    """The ``SX`` finding: the files the fixer changed outside its allowed set."""

    def test_protected_rejected_sends_diffstat_only(self):
        """A protected or a secret-named file is named with its diffstat; another one's content is sent."""
        code, raw, _ = ws.git_bytes(["hash-object", "-w", "--stdin"], self.project, input=b"content = 1\n")
        self.assertEqual(code, 0)
        blob = raw.decode("ascii").strip()
        paths = [".github/workflows/ci.yml", "credentials.txt", "app.py"]
        rejected = [{"path": p, "kind": "modify", "diffstat": "+1 -0", "result_blob": blob} for p in paths]
        exceeded = os.path.join(handoffs.fix_dir(self.workspace(), 1), handoffs.SCOPE_EXCEEDED)
        ws.write_json(exceeded, {"finding": {"id": "SX1"}, "rejected": rejected})
        ctx = stage_context.open_context(self.project, TEST_WORKFLOW)
        found = fix_check._left_out(ctx, exceeded)
        self.assertEqual((found.id, found.paths), ("SX1", tuple(paths)))
        self.assertEqual(found.diffstat_only, tuple(paths[:2]))
        for path in paths:
            self.assertIn("- `%s` (modify, +1 -0)" % path, found.text)
        self.assertEqual(found.text.count("content = 1"), 1)
        self.assertGreater(found.text.index("content = 1"), found.text.index("- `app.py`"))

    def test_blob_redacted(self):
        self.accepted()
        self.edits("fixer", files={"lib.py": "RETRIES = 5\n", "config.yml": SECRET})
        with recorded_prompts() as found:
            self.fix_leaving_out()
        (prompt,) = found.of("fix_checker")
        self.assertIn("api_key: [redacted]", prompt)
        for text in (prompt, self.text(self.state()["fix_stop"]["report"])):
            self.assertNotIn("abcdefghijklmnop1234", text)


class Parse(unittest.TestCase):
    def test_the_verdict_line(self):
        for form in ("- F1: fixed -- %s", "F1: fixed - %s", "* F1: fixed: %s", "- F1: fixed \u2014 %s"):
            line = form % "done"
            with self.subTest(line=line):
                found = fix_check.parse(line + "\n\n## New problems\nNO_FINDINGS\n", ["F1"])
                self.assertEqual(found.problem, "")
                self.assertEqual(found.verdicts, [{"finding": "F1", "answer": "fixed", "why": "done"}])

    def test_verdicts_come_in_the_order_asked(self):
        text = "- SX1: fixed -- b\n- F1: regressed -- a\n\n## New problems\nNO_FINDINGS\n"
        found = fix_check.parse(text, ["F1", "SX1"])
        self.assertEqual([v["finding"] for v in found.verdicts], ["F1", "SX1"])

    def test_the_new_problems_heading_in_other_forms(self):
        """Any level, or bold: the high finding under it is read, whichever it is."""
        for heading in (
            "# New problems",
            "### New problems",
            "## New Problems:",
            "**New problems**",
            "**New problems:**",
            "## **New problems**",
        ):
            with self.subTest(heading=heading):
                found = fix_check.parse("- F1: fixed -- a\n\n%s\n%s" % (heading, FINDING), ["F1"])
                self.assertEqual(found.problem, "")
                self.assertEqual([f["severity"] for f in found.new_findings], ["high"])
        for none in ("none", "- None.", "NO_FINDINGS"):
            with self.subTest(none=none):
                found = fix_check.parse("- F1: fixed -- a\n\n## New problems\n%s\n" % none, ["F1"])
                self.assertEqual((found.problem, found.new_findings), ("", []))

    def test_a_problem_beside_no_findings_is_read(self):
        for text in (FINDING + "\nNO_FINDINGS\n", "NO_FINDINGS\n\n" + FINDING):
            found = fix_check.parse("- F1: fixed -- a\n\n## New problems\n" + text, ["F1"])
            self.assertEqual((found.problem, [f["severity"] for f in found.new_findings]), ("", ["high"]))

    def test_what_cannot_be_read(self):
        prose = "The change looks mostly right, although the retry loop reads oddly now.\n"
        both = "- F1: fixed -- a\n- F2: fixed -- b\n"
        clean = "\n## New problems\nNO_FINDINGS\n"
        for name, text in (
            ("empty", ""),
            ("an id missing", "- F1: fixed -- a\n" + clean),
            ("an id twice", "- F1: fixed -- a\n- F1: regressed -- b\n- F2: fixed -- c\n" + clean),
            ("another id", both + "- F3: fixed -- c\n" + clean),
            ("another word", "- F1: fixed -- a\n- F2: probably -- b\n" + clean),
            ("prose for problems", both + "\n## New problems\n" + prose),
            ("no heading", both),
            ("no heading, and a high finding", both + "\n" + FINDING),
            ("a high finding above the heading", both + "\n" + FINDING + clean),
            ("... beside NO_FINDINGS", both + "\nNO_FINDINGS\n" + FINDING + clean),
            ("a problem with no text", both + "\n## New problems\n- Severity: high\nNO_FINDINGS\n"),
            ("a heading that runs on", both + "\n## New problems" + " " * 5000 + "x\nNO_FINDINGS\n"),
            ("another heading, and a high finding", both + "\n## Issues introduced\n" + FINDING),
            ("nothing under the heading", both + "\n## New problems\n"),
            ("blank lines under the heading", both + "\n## New problems\n\n  \n"),
        ):
            with self.subTest(name=name):
                found = fix_check.parse(text, ["F1", "F2"])
                self.assertTrue(found.problem)
                self.assertEqual((found.verdicts, found.new_findings), ([], []))


if __name__ == "__main__":
    unittest.main()
