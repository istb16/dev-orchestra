"""The implementer's approved set and the 4.7 check (T4 plan, 1.6; criteria 5 and 7, T-I1 to T-I10)."""

from __future__ import annotations

import os
import sys
import unittest
from typing import Any, Dict, cast
from unittest import mock

from helpers import mock_writing, run_cli
from test_commands import DesignCase
from test_stages_build import PLAN, ImplementCase, units_plan

from orchestra import approval as approval_mod
from orchestra import diffcheck, home_state, push_guard, stages_build
from orchestra import units as units_mod
from orchestra import workspace as ws

KNOWN = ["providers/base.py", "src/a.py", "docs/guide.md", "a/util.py", "b/util.py", "README.md"]


def plan_with(*tokens: str, extra: str = "") -> str:
    lines = ["# Plan", "", "## Proposed Change", "Change things.", "", "## Files to Modify"]
    lines += ["- `%s`" % token for token in tokens]
    return "\n".join(lines) + "\n" + extra


class TestApprovedSet(unittest.TestCase):
    def test_glob_dir_and_suffix_entries_pass(self):
        """T-I1: a glob, a ``dir/``, and ``base.py`` resolved to the one known ``providers/base.py``."""
        found = diffcheck.approved_set(plan_with("src/*.py", "docs/", "base.py"), KNOWN)
        self.assertEqual(found.problems, [])
        self.assertEqual(found.paths.literal, ("providers/base.py",))
        self.assertEqual((found.paths.dirs, found.paths.globs), (("docs/",), ("src/*.py",)))
        for path in ("providers/base.py", "src/new.py", "docs/new/page.md"):
            with self.subTest(path=path):
                self.assertTrue(found.paths.covers(path))
        self.assertFalse(found.paths.covers("base.py"))

    def test_a_known_file_a_short_name_resolves_to_is_no_pattern(self):
        found = diffcheck.approved_set(plan_with("page.tsx"), ["app/[id]/page.tsx"])
        self.assertEqual((found.paths.literal, found.paths.globs), (("app/[id]/page.tsx",), ()))
        self.assertTrue(found.paths.covers("app/[id]/page.tsx"))
        self.assertFalse(found.paths.covers("app/i/page.tsx"))
        with self.subTest(named="in full"):
            full = diffcheck.approved_set(plan_with("app/[id]/page.tsx"), ["app/[id]/page.tsx"])
            self.assertEqual(full, found)

    def test_fenced_tokens_ignored(self):
        """T-I6: a backticked path inside a code fence under the heading is not approved."""
        plan = plan_with("src/a.py") + "```\n- `secret/thing.py`\n```\n"
        found = diffcheck.approved_set(plan, KNOWN)
        self.assertFalse(found.paths.covers("secret/thing.py"))
        self.assertTrue(found.paths.covers("src/a.py"))

    def test_problems(self):
        """T-I7's problems, at library level: an ambiguous suffix, a glob with no prefix, a bad path."""
        found = diffcheck.approved_set(plan_with("util.py", "*.py", "../x.py"), KNOWN)
        self.assertEqual(len(found.problems), 3, found.problems)
        self.assertIn("names 2 files", found.problems[0])
        self.assertIn("no directory prefix", found.problems[1])
        self.assertIn("not a repository-relative path", found.problems[2])

    def test_a_broad_glob_is_a_problem(self):
        known = ["src/f%d.py" % n for n in range(diffcheck.BROAD_LIMIT + 1)]
        self.assertIn("more than", diffcheck.broad_problem("src/*.py", known))
        self.assertIn("more than", diffcheck.broad_problem("src/", known))
        self.assertEqual(diffcheck.broad_problem("src/f1.py", known), "")

    def test_new_file_by_suffix_not_approved(self):
        """T-I9, at library level: ``config.py`` names no file, so ``x/config.py`` is not covered."""
        found = diffcheck.approved_set(plan_with("config.py"), KNOWN)
        self.assertFalse(found.paths.covers("x/config.py"))
        self.assertTrue(found.problems)

    def test_no_tokens(self):
        self.assertTrue(diffcheck.approved_set("# Plan\n\nNothing listed.\n", KNOWN).no_tokens())

    def test_a_round_trip(self):
        found = diffcheck.approved_set(plan_with("src/*.py", "docs/", "base.py", "util.py"), KNOWN)
        again = diffcheck.from_dict(found.to_dict())
        self.assertEqual(again, found)
        self.assertIsNone(diffcheck.from_dict(None))

    def test_after_pass_is_noop(self):
        self.assertIsNone(diffcheck.after_pass(cast(Any, None), ["src/a.py"]))

    def test_one_token_reader_for_both(self):
        """F2: ``units.listed_files`` and the approved set read the same tokens; fenced ones are neither's."""
        plan = plan_with("src/a.py") + "```\n- `secret/thing.py`\n```\n"
        self.assertEqual(units_mod.file_tokens(plan), ["src/a.py"])
        self.assertEqual(units_mod.listed_files(plan), ["src/a.py"])
        self.assertEqual(diffcheck.tokens(plan), ["src/a.py"])

    def test_every_token_refused_leaves_an_empty_set(self):
        found = diffcheck.approved_set(plan_with("../x.py", "util.py"), KNOWN)
        self.assertTrue(found.paths.empty())
        self.assertFalse(found.no_tokens())
        self.assertEqual(len(found.problems), 2, found.problems)


class ImplementChecks(ImplementCase):
    def setUp(self) -> None:
        super().setUp()
        self.write("src/b.py", "b = 1\n")
        self.write("run.sh", "echo hi\n")
        self.commit_all("b")

    def approve_with_set(self, text: str) -> Dict[str, Any]:
        """``approve`` as ``design approve`` records it: the set resolved now, stored in the entry."""
        workspace = self.workspace()
        ws.write_text(workspace.plan_path, text)
        _, digest = approval_mod.read_plan(workspace)
        found = diffcheck.approved_set(text, stages_build.units_mod.known_files(self.project))
        approval_mod.record(
            workspace,
            digest,
            [],
            None,
            approval_mod.design_round(workspace),
            True,
            note="Approved: go ahead.",
            pin=lambda entry: home_state.record_gate(
                self.store, workspace.workflow, approval_mod.STAGE, entry
            ),
            extra={"approved_set": found.to_dict()},
        )
        return found.to_dict()

    def stopped(self, kind: str) -> "tuple[str, str]":
        with self.git_spy() as spy:
            code, out, err, _ = self.implement()
        self.assertEqual(code, 10, out + err)
        stop = self.assert_stopped(kind, spy)
        return out + err, repr(stop.get("detail"))

    def test_outside_approved_set_stops(self):
        """Criterion 7: a change outside the plan's files is an ``outside-plan`` stop."""
        self.approve_with_set(PLAN)
        self.edits("implementer", files={"src/app.py": "x\n", "other.py": "y\n"})
        _, detail = self.stopped("outside-plan")
        self.assertIn("other.py", detail)

    def test_commit_stops(self):
        self.approve_with_set(PLAN)
        self.edits("implementer", files={"src/app.py": "x\n"}, commit=True)
        self.stopped("ref")

    def test_protected_path_stops(self):
        """Criterion 5 for ``implement``: six protected paths listed in the plan still stop."""
        paths = [
            ".github/workflows/ci.yml",
            "CLAUDE.md",
            ".claude/settings.json",
            ".gitattributes",
            ".husky/x",
            "Jenkinsfile",
        ]
        self.approve_with_set(plan_with(*paths))
        self.edits("implementer", files=dict.fromkeys(paths, "x\n"))
        self.stopped("protected")

    def test_glob_dir_and_suffix_entries_pass(self):
        """T-I1 through ``implement``: a glob, a directory and a suffix entry all pass."""
        self.write("providers/base.py", "x = 1\n")
        self.commit_all("providers")
        self.approve_with_set(plan_with("src/*.py", "docs/", "base.py"))
        self.edits(
            "implementer", files={"src/new.py": "n\n", "docs/x/y.md": "d\n", "providers/base.py": "x = 2\n"}
        )
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)

    def test_plan_without_files_refused(self):
        """T-I2: exit 2 before any run."""
        self.approve_with_set("# Plan\n\n## Proposed Change\nSomething.\n")
        with mock_writing():
            err = self.refused_untouched(2, "implement")
        self.assertIn(diffcheck.NO_TOKENS, err)

    def test_plan_whose_every_file_is_refused_is_refused(self):
        """F27: tokens, but none usable: exit 2 before any run, each problem printed."""
        self.write("a/util.py", "a = 1\n")
        self.write("b/util.py", "b = 1\n")
        self.commit_all("two util.py")
        self.approve_with_set(plan_with("../x.py", "util.py"))
        with mock_writing():
            err = self.refused_untouched(2, "implement")
        self.assertIn("approved set is empty", err)
        self.assertIn("not a repository-relative path", err)
        self.assertEqual(self.traced(), [])

    def test_rename_one_side_outside_stops(self):
        """T-I3: a rename whose target is outside the set; in place, and in a two-unit batch (tagged)."""
        with self.subTest(place="in place"):
            self.approve_with_set(plan_with("src/b.py"))
            self.edits("implementer", rename={"src/b.py": "src/c.py"})
            _, detail = self.stopped("outside-plan")
            self.assertIn("src/c.py", detail)
        self.clear()
        self.git("checkout", "--", ".")
        self.git("clean", "-fdq", "--", "src")
        with self.subTest(place="batch"):
            self.approve_with_set(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
            edits = {"alpha": {"files": {"src/app.py": "a\n"}}, "beta": {"rename": {"src/b.py": "src/c.py"}}}
            with self.by_place("implementer", edits):
                _, detail = self.stopped("outside-plan")
            self.assertIn("beta: ", detail)
            self.assertIn("src/c.py", detail)

    def test_delete_and_mode_outside_set_stop(self):
        """T-I4: a delete outside the set stops; inside it passes."""
        self.approve_with_set(PLAN)
        self.edits("implementer", delete=["src/b.py"])
        self.stopped("outside-plan")
        self.clear()
        self.git("checkout", "--", ".")
        self.approve_with_set(plan_with("src/b.py"))
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertFalse(os.path.exists(os.path.join(self.project, "src", "b.py")))

    @unittest.skipUnless(sys.platform != "win32", "POSIX modes")
    def test_mode_outside_set_stops(self):
        self.approve_with_set(PLAN)
        self.edits("implementer", chmod={"run.sh": "755"})
        self.stopped("outside-plan")

    def test_single_capture_per_run(self):
        """T-I5: the refs are captured twice in an in-place run: before, and after."""
        self.approve_with_set(PLAN)
        self.edits("implementer", files={"src/app.py": "x\n"})
        real = push_guard.RefState.capture
        with mock.patch.object(push_guard.RefState, "capture", side_effect=real) as captured:
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(captured.call_count, 2)

    def test_after_pass_is_noop(self):
        """T-I8: called once after a passing run; it changes nothing."""
        self.approve_with_set(PLAN)
        self.edits("implementer", files={"src/app.py": "x\n"})
        with mock.patch.object(stages_build.diffcheck, "after_pass", wraps=diffcheck.after_pass) as hook:
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(hook.call_count, 1)
        self.assertEqual(list(hook.call_args[0][1]), ["src/app.py"])

    def test_after_pass_runs_for_a_batch_too(self):
        """F29: the units path calls the hook once its batch's check passed, with the batch's changes."""
        self.approve_with_set(units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], [])))
        edits = {"alpha": {"files": {"src/app.py": "a\n"}}, "beta": {"files": {"src/b.py": "b = 2\n"}}}
        with (
            self.by_place("implementer", edits),
            mock.patch.object(stages_build.diffcheck, "after_pass", wraps=diffcheck.after_pass) as hook,
        ):
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertGreaterEqual(hook.call_count, 1)
        called = sorted({path for call in hook.call_args_list for path in call[0][1]})
        self.assertEqual(called, ["src/app.py", "src/b.py"])

    def test_new_file_by_suffix_not_approved(self):
        """T-I9: ``config.py`` names no file at approval; ``x/config.py`` is ``outside-plan``."""
        self.approve_with_set(plan_with("config.py"))
        self.edits("implementer", files={"x/config.py": "c\n"})
        _, detail = self.stopped("outside-plan")
        self.assertIn("x/config.py", detail)

    def test_set_frozen_at_approval(self):
        """T-I10: a file added after approval does not widen a suffix entry; the stored set is read."""
        self.write("lib/util.py", "u\n")
        self.commit_all("util")
        stored = self.approve_with_set(plan_with("util.py"))
        self.assertEqual(stored["literal"], ["lib/util.py"])
        self.write("other/util.py", "o\n")
        self.commit_all("another util")
        self.edits("implementer", files={"other/util.py": "changed\n"})
        _, detail = self.stopped("outside-plan")
        self.assertIn("other/util.py", detail)

    def test_an_approval_without_a_set_is_resolved_with_a_warning(self):
        self.approve(PLAN)
        self.edits("implementer", files={"src/app.py": "x\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        self.assertIn("no approved set is recorded", err)


AMBIGUOUS_PLAN = """# Plan: names

## Goal
Name things.

## Files to Modify
- `util.py`
- `*.py`

## Implementation Steps
1. Rename.
"""


class TestDesignApprove(DesignCase):
    def test_problems_reported_at_design_approve(self):
        """T-I7: printed by ``design approve`` and stored in ``approved_set.problems``."""
        self.write("a/util.py", "a\n")
        self.write("b/util.py", "b\n")
        self.reply("architect", AMBIGUOUS_PLAN)
        self.reviewed()
        self.accept_all()
        code, out, err = run_cli("design", "approve", "--note", "Approved: go ahead.")
        self.assertEqual(code, 0, out + err)
        said = out + err
        self.assertIn("names 2 files", said)
        self.assertIn("no directory prefix", said)
        entry = self.workspace().read_state()[approval_mod.STAGE]
        problems = entry["approved_set"]["problems"]
        self.assertEqual(len(problems), 2, problems)
        events = self.workspace().read_state()["events"]
        event = [e for e in events if e.get("stage") == approval_mod.STAGE][-1]
        self.assertEqual(event["approved_set"], entry["approved_set"])


if __name__ == "__main__":
    unittest.main()
