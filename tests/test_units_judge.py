"""The units judge: a cheap proposal for splitting a plan, checked before it is written (#428).

Every test uses the mock provider and a real ledger. Every outcome other
than ``applied`` must hand back the architect's text byte for byte.
"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from helpers import IsolatedCase, present

from orchestrator import approval as approval_mod
from orchestrator import config as config_mod
from orchestrator import ledger as ledger_mod
from orchestrator import units as units_mod
from orchestrator import units_judge
from orchestrator import workspace as ws
from orchestrator.providers.base import RunResult
from orchestrator.providers.mock import MockProvider

ROLE = "units_judge:\n  provider: mock\n  model:\n    family: small\n"

KNOWN = ["src/a.py", "src/b.py", "src/c.py", "src/config.py", "docs/x.md", ".github/workflows/ci.yml"]

HEAD = "# Plan\n\n## Goal\n\nDo it.\n\n## Files to Modify\n\n- `src/a.py`, `src/b.py`, `src/c.py`\n\n"
STEPS = "## Implementation Steps\n\n1. one\n2. two\n3. three\n4. four\n5. five\n"

#: No ``## Units`` at all.
PLAN_NONE = HEAD + STEPS


def yaml_block(*entries):
    """A ``## Units`` yaml block; each entry is ``(name, files, depends)``."""
    lines = ["```yaml", "units:"]
    for name, files, depends in entries:
        lines += [
            "  - name: %s" % name,
            "    kind: feature",
            "    files: [%s]" % ", ".join(files),
            "    depends_on: [%s]" % ", ".join(depends),
        ]
    lines.append("```")
    return "\n".join(lines) + "\n"


def sections(*names):
    return "".join("\n### Unit: %s\nSteps for %s.\n" % (name, name) for name in names)


#: The architect's own split of two units, with their sections.
PLAN_AB = (
    HEAD
    + "## Units\n\nTwo pieces.\n\n"
    + yaml_block(("u-a", ["src/a.py"], []), ("u-b", ["src/b.py"], []))
    + "\n"
    + STEPS
    + sections("u-a", "u-b")
)

#: The norythia shape: a ``## Units`` heading and ``### Unit:`` prose, no yaml.
PLAN_PROSE = (
    HEAD
    + "## Units\n\nTwo pieces, in prose.\n\n"
    + "### Unit: u-a\nDo the a part.\n\n### Unit: u-b\nDo the b part.\n\n"
    + STEPS
)


def entry(name, files, steps=None, depends=(), kind="feature"):
    found = {"name": name, "kind": kind, "files": list(files), "depends_on": list(depends)}
    if steps is not None:
        found["steps"] = steps
    return found


def answer(*entries, split="units", reason="a sensible split"):
    return json.dumps({"split": split, "units": list(entries), "reason": reason})


ABC = [
    entry("u-a", ["src/a.py"], "1-2"),
    entry("u-b", ["src/b.py"], "3"),
    entry("u-c", ["src/c.py"], "4-5"),
]


def failed_result(**fields):
    return RunResult(False, 1, "", "judge-cli: it broke", ["mock"], 1.0, **fields)


class _Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.cli_workspace()

    def load(self, role=ROLE, extra=""):
        self.write(".dev-orchestra.yaml", "version: 1\n%s%s" % (role, extra))
        return config_mod.load(self.project, validate_result=False)

    def book(self, loaded, **budgets):
        values = ledger_mod.budget_settings(loaded.data)
        values.update(budgets)
        return ledger_mod.Ledger(self.workspace, values)

    def run_judge(self, plan, response, loaded=None, book=None, resumed=False, known=KNOWN):
        self.set_env("DEV_ORCHESTRA_MOCK_RESPONSE", response)
        loaded = loaded or self.load()
        with mock.patch.object(units_mod, "known_files", return_value=known):
            return units_judge.judge_plan(loaded, self.workspace, book or self.book(loaded), plan, resumed)

    def judge(self, plan, response, **kwargs):
        text, record = self.run_judge(plan, response, **kwargs)
        return text, present(record)

    def settled(self, plan, response, **kwargs):
        """Judge, mark the plan written and store the record, as the run hook does."""
        text, record = self.judge(plan, response, **kwargs)
        assert record is not None
        record.written(True, text)
        units_judge.store(self.workspace, record, text)
        return text, record

    def expect(self, text, record, plan, status, outcome, used, applied=False):
        self.assertIsNotNone(record)
        self.assertEqual(record.status, status, record.problems)
        self.assertEqual(record.outcome, outcome, record.problems)
        self.assertEqual(record.used, used)
        if not applied:
            self.assertEqual(text, plan)
            self.assertEqual(record.plan_sha256, record.plan_sha256_before)

    def events(self):
        return [e for e in self.workspace.read_state().get("events") or [] if e.get("stage") == "units_judge"]

    def span(self):
        return ws.read_text(units_judge.span_path(self.workspace), None)


class TestApplied(_Case):
    def test_ok_units_applied(self):
        text, record = self.judge(PLAN_NONE, answer(*ABC))
        self.expect(text, record, PLAN_NONE, "ok", "applied", True, applied=True)
        self.assertNotEqual(text, PLAN_NONE)
        self.assertEqual([u.name for u in units_mod.parse(text)], ["u-a", "u-b", "u-c"])
        self.assertTrue(units_mod.only_units_changed(PLAN_NONE, text))
        self.assertEqual(record.answer, "units")
        self.assertEqual(record.architect["split"], "single")
        self.assertEqual(record.provider, "mock")
        self.assertFalse(record.restored)
        self.assertEqual(len(self.events()), 1)

    def test_ok_units_into_norythia_plan(self):
        proposal = answer(entry("u-a", ["src/a.py", "src/c.py"]), entry("u-b", ["src/b.py"]))
        text, record = self.judge(PLAN_PROSE, proposal)
        self.expect(text, record, PLAN_PROSE, "ok", "applied", True, applied=True)
        self.assertEqual(record.architect["split"], "unreadable")
        self.assertIn("Do the a part.", text)
        self.assertIn("### Unit: u-b\nDo the b part.", text)
        loaded = self.load()
        checked = units_mod.check(text, loaded.implementation_settings(), KNOWN)
        self.assertEqual(checked.problems, [])
        self.assertEqual([u.name for u in checked.units], ["u-a", "u-b"])

    def test_ok_single_with_existing_units(self):
        text, record = self.judge(PLAN_AB, answer(split="single"))
        self.expect(text, record, PLAN_AB, "ok", "applied", True, applied=True)
        self.assertIn("## Parts (one run)", text)
        self.assertNotIn("```yaml", text)
        self.assertIn("Two pieces.", text)
        self.assertEqual(units_mod.parse(text), [])

    def test_single_without_units_is_same(self):
        text, record = self.judge(PLAN_NONE, answer(split="single"))
        self.expect(text, record, PLAN_NONE, "ok", "same", True)

    def test_same_split_no_rewrite(self):
        reordered = answer(entry("u-b", ["src/b.py"], "3"), entry("u-a", ["src/a.py"], "1-2"))
        text, record = self.judge(PLAN_AB, reordered)
        self.expect(text, record, PLAN_AB, "ok", "same", True)

    def test_depends_on_differs_not_same(self):
        proposal = answer(entry("u-a", ["src/a.py", "src/c.py"]), entry("u-b", ["src/b.py"], depends=["u-a"]))
        text, record = self.judge(PLAN_AB, proposal)
        self.expect(text, record, PLAN_AB, "ok", "applied", True, applied=True)
        self.assertEqual(units_mod.parse(text)[1].depends_on, ["u-a"])
        self.assertTrue(units_mod.only_units_changed(PLAN_AB, text))


class TestRefused(_Case):
    def test_invalid_proposal_left_unapplied(self):
        overlap = answer(
            entry("u-a", ["src/a.py", "src/b.py", "src/c.py"], "1-2"), entry("u-b", ["src/a.py"], "3-5")
        )
        text, record = self.judge(PLAN_NONE, overlap)
        self.expect(text, record, PLAN_NONE, "invalid", "not_applied", False)
        self.assertTrue(any("src/a.py" in problem for problem in record.problems))

    def test_kept_orphaned_unit_section(self):
        text, record = self.judge(PLAN_AB, answer(entry("u-a", ["src/a.py", "src/b.py", "src/c.py"])))
        self.expect(text, record, PLAN_AB, "ok", "kept", False)
        self.assertTrue(any("u-b" in problem for problem in record.problems))

    def test_kept_path_outside_scope(self):
        proposal = answer(entry("u-a", [".github/workflows/ci.yml"]), entry("u-b", ["src/b.py"]))
        text, record = self.judge(PLAN_AB, proposal)
        self.expect(text, record, PLAN_AB, "ok", "kept", False)

    def test_kept_when_a_planned_file_is_left_in_no_unit(self):
        # The plan lists a, b and c; the proposal covers a and b only.
        proposal = answer(entry("u-a", ["src/a.py"], "1-2"), entry("u-b", ["src/b.py"], "3-5"))
        text, record = self.judge(PLAN_NONE, proposal)
        self.expect(text, record, PLAN_NONE, "ok", "kept", False)
        self.assertTrue(any("src/c.py" in problem for problem in record.problems), record.problems)

    def test_kept_when_a_proposal_narrows_an_architect_directory(self):
        # The architect's unit holds src/, which holds a, b, c and config;
        # naming one file under it is not covering it.
        plan = (
            HEAD.replace("`src/a.py`, `src/b.py`, `src/c.py`", "`src/`, `src/a.py`")
            + "## Units\n\nOne.\n\n"
            + yaml_block(("u-a", ["src/"], []))
            + "\n"
            + STEPS
            + sections("u-a")
        )
        proposal = answer(entry("u-a", ["src/a.py"], "1-5"))
        text, record = self.judge(plan, proposal)
        self.expect(text, record, plan, "ok", "kept", False)
        self.assertEqual(record.problems, ["src/ is planned but no proposed unit lists it"])

    def test_invalid_absolute_or_parent_path(self):
        for bad in ("/etc/passwd", "C:\\x", "../x"):
            with self.subTest(path=bad):
                text, record = self.judge(PLAN_AB, answer(entry("u-a", [bad]), entry("u-b", ["src/b.py"])))
                self.expect(text, record, PLAN_AB, "invalid", "not_applied", False)

    def test_kept_glob_listed_file_not_authorised(self):
        plan = PLAN_NONE.replace("`src/a.py`, `src/b.py`, `src/c.py`", "`src/*.py`")
        text, record = self.judge(
            plan, answer(entry("u-a", ["src/a.py"], "1-2"), entry("u-b", ["src/b.py"], "3-5"))
        )
        self.expect(text, record, plan, "ok", "kept", False)

    def test_invalid_injected_strings(self):
        cases = {
            "newline in name": entry("u\nx", ["src/a.py"], "1"),
            "trailing newline in name": entry("u-a\n", ["src/a.py"], "1"),
            "trailing newline in steps": entry("u-a", ["src/a.py"], "1\n"),
            "trailing newline in depends_on": entry("u-a", ["src/a.py"], "1", depends=["u-b\n"]),
            "trailing newline in files": entry("u-a", ["src/a.py\n"], "1"),
            "control character in files": entry("u-a", ["src/a.py\x1b"], "1"),
            "backtick in files": entry("u-a", ["`src/a.py`"], "1"),
            "heading in steps": entry("u-a", ["src/a.py"], "## Steps"),
            "shell in steps": entry("u-a", ["src/a.py"], "1; rm"),
        }
        for label, bad in cases.items():
            with self.subTest(label):
                # Fresh budgets: the default 4 runs out over the cases.
                self.book(self.load()).reset()
                text, record = self.judge(PLAN_NONE, answer(bad, entry("u-b", ["src/b.py"], "2-5")))
                self.expect(text, record, PLAN_NONE, "invalid", "not_applied", False)

    def test_invalid_steps_left_out(self):
        partial = answer(entry("u-a", ["src/a.py"], "1-2"), entry("u-b", ["src/b.py"], "3"))
        text, record = self.judge(PLAN_NONE, partial)
        self.expect(text, record, PLAN_NONE, "invalid", "not_applied", False)
        self.assertIn("no unit holds step 4, 5 of the plan", record.problems)

    def test_steps_left_out_allowed_beside_a_unit_with_its_own_section(self):
        # u-a's own section may hold any step, so the rest need not cover them all.
        plan = PLAN_PROSE.replace("### Unit: u-b\nDo the b part.\n\n", "")
        proposal = answer(entry("u-a", ["src/a.py", "src/c.py"]), entry("u-b", ["src/b.py"], "5"))
        text, record = self.judge(plan, proposal)
        self.expect(text, record, plan, "ok", "applied", True, applied=True)
        self.assertIn("Implementation Steps 5; files: src/b.py", units_mod.section(text, "u-b"))

    def test_invalid_steps_out_of_range_or_overlapping(self):
        out_of_range = answer(entry("u-a", ["src/a.py"], "9"), entry("u-b", ["src/b.py"], "1"))
        text, record = self.judge(PLAN_NONE, out_of_range)
        self.expect(text, record, PLAN_NONE, "invalid", "not_applied", False)
        overlapping = answer(entry("u-a", ["src/a.py"], "1-2"), entry("u-b", ["src/b.py"], "2-3"))
        text, record = self.judge(PLAN_NONE, overlapping)
        self.expect(text, record, PLAN_NONE, "invalid", "not_applied", False)
        missing = answer(entry("u-a", ["src/a.py"]), entry("u-b", ["src/b.py"], "2"))
        text, record = self.judge(PLAN_NONE, missing)
        self.expect(text, record, PLAN_NONE, "invalid", "not_applied", False)

    def test_integrity_fallback(self):
        real = units_mod.with_units

        def sloppy(plan_text, units, steps):
            return real(plan_text, units, steps).replace("## Goal", "## Goal (edited)")

        with mock.patch.object(units_mod, "with_units", sloppy):
            text, record = self.judge(PLAN_NONE, answer(*ABC))
        self.expect(text, record, PLAN_NONE, "invalid", "not_applied", False)
        self.assertIn(units_judge.OUTSIDE_PROBLEM, record.problems)


def _unit(name, files):
    return units_mod.Unit(name, "feature", list(files), [])


class TestDroppedFiles(unittest.TestCase):
    """``_dropped_files``: which planned entries a proposal leaves out."""

    PLAN = "# Plan\n\n## Files to Modify\n\n- `src/a.py`, `config.py`, `docs/`, `src/*.md`\n\n"

    def dropped(self, architect, proposed, known=KNOWN, plan=PLAN):
        return units_judge._dropped_files(
            plan,
            [_unit("arch-%d" % i, files) for i, files in enumerate(architect)],
            [_unit("p", proposed)],
            known,
        )

    def test_listed_literal_files_are_required(self):
        self.assertEqual(self.dropped([], ["src/config.py"]), ["src/a.py"])

    def test_a_short_name_is_covered_by_a_path_ending_with_it(self):
        self.assertEqual(self.dropped([], ["src/a.py", "src/config.py"]), [])

    def test_a_short_name_is_not_covered_by_a_lookalike(self):
        self.assertEqual(self.dropped([], ["src/a.py", "src/xconfig.py"]), ["config.py"])
        self.assertFalse(units_mod.ends_with_short_name("src/xconfig.py", "config.py"))
        self.assertTrue(units_mod.ends_with_short_name("src/config.py", "config.py"))
        self.assertFalse(units_mod.ends_with_short_name("src/config.py", "src/config.py"))

    def test_a_short_name_beside_a_longer_path_stands_for_the_root_file(self):
        plan = "# Plan\n\n## Files to Modify\n\n- `config.py`, `src/config.py`\n\n"
        for known in (KNOWN, [*KNOWN, "config.py"]):
            with self.subTest(known=known):
                self.assertEqual(self.dropped([], ["src/config.py"], known=known, plan=plan), ["config.py"])
                self.assertEqual(self.dropped([], ["src/config.py", "config.py"], known=known, plan=plan), [])

    def test_a_short_name_matching_several_known_files_needs_them_all(self):
        known = ["src/config.py", "lib/config.py"]
        plan = "# Plan\n\n## Files to Modify\n\n- `config.py`\n\n"
        self.assertEqual(self.dropped([], ["src/config.py"], known=known, plan=plan), ["config.py"])
        self.assertEqual(self.dropped([], ["src/config.py", "lib/config.py"], known=known, plan=plan), [])

    def test_listed_directories_and_globs_are_not_required(self):
        # docs/ and src/*.md are listed, but no one file of theirs is asked for.
        self.assertEqual(self.dropped([], ["src/a.py", "src/config.py"]), [])

    def test_names_that_are_not_files_are_not_required(self):
        plan = (
            "# Plan\n\n## Files to Modify\n\n- `src/a.py`: change `parse_answer`, `run()`,"
            " `units.with_units`, `--output` and `--config=src/x.yaml` for `1.6.0`\n\n"
        )
        self.assertEqual(self.dropped([], ["src/a.py"], plan=plan), [])

    def test_files_are_required_by_their_path_extension_or_being_known(self):
        plan = (
            "# Plan\n\n## Files to Modify\n\n- `new.py`, `.gitignore`, `src/new`, `Makefile`, `LICENSE`\n\n"
        )
        self.assertEqual(
            self.dropped([], ["src/a.py"], known=[*KNOWN, "Makefile", "sub/LICENSE"], plan=plan),
            ["new.py", ".gitignore", "src/new", "Makefile", "LICENSE"],
        )
        plan = "# Plan\n\n## Files to Modify\n\n- `docs`, `tool.1`, `main.c++`\n\n"
        self.assertEqual(self.dropped([], ["src/a.py"], plan=plan), ["docs", "tool.1", "main.c++"])

    def test_an_architect_unit_file_left_out_is_dropped(self):
        self.assertEqual(self.dropped([["src/b.py"]], ["src/a.py", "src/config.py"]), ["src/b.py"])

    def test_an_architect_glob_is_covered_only_by_every_known_file_it_matches(self):
        architect = [["src/*.py"]]
        self.assertEqual(self.dropped(architect, ["src/a.py", "src/config.py"]), ["src/*.py"])
        covered = ["src/a.py", "src/b.py", "src/c.py", "src/config.py"]
        self.assertEqual(self.dropped(architect, covered), [])
        # The same glob covers it outright.
        self.assertEqual(self.dropped(architect, ["src/a.py", "config.py", "src/*.py"]), [])

    def test_an_architect_directory_is_covered_only_by_every_known_file_under_it(self):
        architect = [["src/"]]
        self.assertEqual(self.dropped(architect, ["src/a.py", "src/config.py"]), ["src/"])
        self.assertEqual(self.dropped(architect, ["src/a.py", "src/b.py", "src/c.py", "src/config.py"]), [])
        self.assertEqual(self.dropped(architect, ["src/a.py", "src/config.py", "src/"]), [])

    def test_a_proposed_glob_or_directory_covers_the_literal_files_it_names(self):
        self.assertEqual(self.dropped([], ["src/*.py", "config.py"]), [])
        self.assertEqual(self.dropped([], ["src/", "config.py"]), [])
        # A literal under a proposed directory is covered even if no such file exists yet.
        self.assertEqual(self.dropped([["src/new.py"]], ["src/", "config.py"]), [])
        self.assertEqual(self.dropped([], ["docs/*.py", "config.py"]), ["src/a.py"])
        self.assertEqual(self.dropped([], ["other/", "config.py"]), ["src/a.py"])

    def test_dot_names_the_whole_tree(self):
        self.assertEqual(self.dropped([], ["."]), [])
        self.assertEqual(self.dropped([["src/"], ["."]], ["."]), [])
        # An architect unit of "." is covered only by every known file.
        self.assertEqual(self.dropped([["."]], ["src/a.py", "config.py"]), ["."])
        self.assertEqual(self.dropped([["."]], ["src/", "docs/", ".github/", "config.py"]), [])

    def test_a_short_glob_is_not_read_as_a_short_name(self):
        self.assertFalse(units_judge._covers("src/*", "*"))
        self.assertFalse(units_judge._covers("src/*.py", "*.py"))
        # "*" matches files outside src/: src/* alone does not cover it.
        self.assertEqual(self.dropped([["*", "src/*"]], ["src/*", "src/a.py", "config.py"]), ["*"])
        self.assertEqual(self.dropped([["*.py"]], ["src/*.py", "config.py", "src/a.py"]), [])

    def test_without_known_files_a_directory_or_glob_counts_as_dropped(self):
        covered = ["src/a.py", "src/b.py", "src/c.py", "src/config.py", "config.py"]
        for broad in ("src/", "src/*.py"):
            with self.subTest(broad=broad):
                self.assertEqual(self.dropped([[broad]], covered, known=None), [broad])
        # Nor does a directory that holds no known file count as covered.
        self.assertEqual(self.dropped([["new/"]], covered), ["new/"])


class TestRunStatuses(_Case):
    def test_unparsed(self):
        text, record = self.judge(PLAN_NONE, "Looks fine to me.")
        self.expect(text, record, PLAN_NONE, "unparsed", "not_applied", False)
        self.assertTrue(record.attempted)

    def test_failed(self):
        with mock.patch.object(MockProvider, "run", lambda *args, **kwargs: failed_result()):
            text, record = self.judge(PLAN_NONE, "")
        self.expect(text, record, PLAN_NONE, "failed", "not_applied", False)
        self.assertIn("it broke", record.note)

    def test_timed_out(self):
        result = RunResult(False, 124, "", "", ["mock"], 5.0, timed_out=True)
        with mock.patch.object(MockProvider, "run", lambda *args, **kwargs: result):
            text, record = self.judge(PLAN_NONE, "")
        self.expect(text, record, PLAN_NONE, "timed_out", "not_applied", False)

    def test_stalled(self):
        result = RunResult(False, 124, "", "", ["mock"], 5.0, stalled=True, idle_for=60.0)
        with mock.patch.object(MockProvider, "run", lambda *args, **kwargs: result):
            text, record = self.judge(PLAN_NONE, "")
        self.expect(text, record, PLAN_NONE, "stalled", "not_applied", False)

    def test_budget_spent(self):
        loaded = self.load()
        book = self.book(loaded, units_judge=0)
        text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
        self.expect(text, record, PLAN_NONE, "budget_spent", "not_applied", False)
        self.assertFalse(record.attempted)
        self.assertEqual(self.events(), [])

    def test_budget_spent_by_the_runtime_refusal(self):
        loaded = self.load()
        book = self.book(loaded)
        spent = "max_runtime_seconds spent"
        with (
            mock.patch.object(book, "runtime_refusal", return_value=spent),
            mock.patch.object(book, "consume", wraps=book.consume) as consumed,
            mock.patch.object(book, "begin", wraps=book.begin) as begun,
        ):
            text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
        self.expect(text, record, PLAN_NONE, "budget_spent", "not_applied", False)
        self.assertIn(spent, record.note)
        self.assertFalse(record.attempted)
        consumed.assert_not_called()
        begun.assert_not_called()
        self.assertEqual(self.events(), [])
        self.assertEqual(int((book.load().get("attempts") or {}).get("units_judge", 0)), 0)

    def test_refused(self):
        loaded = self.load(role=ROLE + '  options:\n    args: ["--add-dir", "/"]\n')
        text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded)
        self.expect(text, record, PLAN_NONE, "refused", "not_applied", False)
        self.assertEqual(self.events(), [])

    def test_warned_enforcement_refused_and_recorded(self):
        loaded = self.load()
        book = self.book(loaded)
        warned = {"status": "unenforced", "detail": "no sandbox"}
        with mock.patch.object(MockProvider, "read_only_enforcement", lambda self: warned):
            with mock.patch.object(book, "begin", wraps=book.begin) as begin:
                text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
        self.expect(text, record, PLAN_NONE, "refused", "not_applied", False)
        # The seat comes with the project file, so the refusal is the project
        # file's, and it is still the record's warning.
        self.assertEqual(len(record.warnings), 1, record.warnings)
        self.assertIn("units_judge: provider mock is set in the project config", record.warnings[0])
        self.assertIn(record.warnings[0], record.note)
        self.assertIn("refused", record.note)
        self.assertIn("the plan is as the architect wrote it", record.note)
        begin.assert_not_called()

    def test_warned_enforcement_from_the_global_file_refused_for_this_seat(self):
        path = config_mod.global_config_path()
        ws.write_text(path, "version: 1\n" + ROLE)
        loaded = self.load(role="")
        self.assertIsNotNone(loaded.units_judge_spec())
        book = self.book(loaded)
        warned = {"status": "unenforced", "detail": "no sandbox"}
        with mock.patch.object(MockProvider, "read_only_enforcement", lambda self: warned):
            with mock.patch.object(book, "begin", wraps=book.begin) as begin:
                text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
        self.expect(text, record, PLAN_NONE, "refused", "not_applied", False)
        reason = "read-only is NOT enforced by mock -- no sandbox (refused for this seat)"
        self.assertEqual(record.warnings, [reason])
        self.assertEqual(
            record.note, "note: units judge refused: %s; the plan is as the architect wrote it" % reason
        )
        begin.assert_not_called()

    def test_unassigned_returns_no_record(self):
        loaded = self.load(role="")
        text, record = self.run_judge(PLAN_NONE, answer(*ABC), loaded=loaded)
        self.assertEqual(text, PLAN_NONE)
        self.assertIsNone(record)
        self.assertEqual(self.events(), [])

    def test_exception_inside_judge_returns_original(self):
        loaded = self.load()
        book = self.book(loaded)
        with mock.patch.object(units_judge, "_apply", side_effect=RuntimeError("apply fell over")):
            text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
        self.expect(text, record, PLAN_NONE, "failed", "not_applied", False)
        self.assertIn("apply fell over", record.note)
        self.assertEqual(book.in_flight(), {})

    def test_ledger_closed_once_per_status(self):
        def boom(*args, **kwargs):
            raise RuntimeError("adapter fell over")

        timed_out = RunResult(False, 124, "", "", ["mock"], 5.0, timed_out=True)
        stalled = RunResult(False, 124, "", "", ["mock"], 5.0, stalled=True, idle_for=60.0)
        cases = [
            # label, response, run override, budgets, extra role text, (consume, begin, end)
            ("ok", answer(*ABC), None, {}, "", (1, 1, 1)),
            ("unparsed", "prose", None, {}, "", (1, 1, 1)),
            ("failed", "", lambda *a, **k: failed_result(), {}, "", (1, 1, 1)),
            ("timed_out", "", lambda *a, **k: timed_out, {}, "", (1, 1, 1)),
            ("stalled", "", lambda *a, **k: stalled, {}, "", (1, 1, 1)),
            ("exception", "", boom, {}, "", (1, 1, 1)),
            ("budget_spent", answer(*ABC), None, {"units_judge": 0}, "", (1, 0, 0)),
            ("refused", answer(*ABC), None, {}, '  options:\n    args: ["--add-dir", "/"]\n', (0, 0, 0)),
        ]
        for label, response, run, budgets, extra, (consume, begin, end) in cases:
            with self.subTest(label):
                loaded = self.load(role=ROLE + extra)
                book = self.book(loaded, **budgets)
                # Each case on fresh budgets: the attempts of the cases before
                # would otherwise spend the default budget of 4.
                book.reset()
                with (
                    mock.patch.object(book, "consume", wraps=book.consume) as consumed,
                    mock.patch.object(book, "begin", wraps=book.begin) as begun,
                    mock.patch.object(book, "end", wraps=book.end) as ended,
                ):
                    if run is None:
                        self.judge(PLAN_NONE, response, loaded=loaded, book=book)
                    else:
                        with mock.patch.object(MockProvider, "run", run):
                            self.judge(PLAN_NONE, response, loaded=loaded, book=book)
                self.assertEqual(
                    (consumed.call_count, begun.call_count, ended.call_count), (consume, begin, end)
                )
                self.assertEqual(book.in_flight(), {})
                if label == "budget_spent":
                    self.assertEqual(int((book.load().get("attempts") or {}).get("units_judge", 0)), 0)

    def test_ledger_failures_after_the_attempt_is_spent(self):
        def boom(*args, **kwargs):
            raise RuntimeError("ledger fell over")

        for name in ("begin", "record_usage"):
            with self.subTest(name):
                loaded = self.load()
                book = self.book(loaded)
                book.reset()
                with mock.patch.object(book, name, boom):
                    text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
                self.expect(text, record, PLAN_NONE, "failed", "not_applied", False)
                self.assertTrue(record.attempted)
                self.assertIn("ledger fell over", record.note)
                self.assertEqual(book.in_flight(), {})

    def test_interrupt_closes_the_entry_once_and_is_raised(self):
        loaded = self.load()
        book = self.book(loaded)

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        with mock.patch.object(book, "end", wraps=book.end) as ended:
            with mock.patch.object(MockProvider, "run", interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.judge(PLAN_NONE, "", loaded=loaded, book=book)
        self.assertEqual(ended.call_count, 1)
        self.assertEqual(book.in_flight(), {})
        self.assertEqual([e["status"] for e in self.events()], ["failed"])

    def test_an_interrupt_is_not_replaced_by_an_end_that_raises(self):
        loaded = self.load()
        book = self.book(loaded)

        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        with mock.patch.object(MockProvider, "run", interrupt):
            with mock.patch.object(book, "end", side_effect=OSError("state.json is locked")) as ended:
                with self.assertRaises(KeyboardInterrupt):
                    self.judge(PLAN_NONE, "", loaded=loaded, book=book)
        self.assertEqual(ended.call_count, 1)

    def test_the_in_flight_entry_says_whether_the_session_was_resumed(self):
        loaded = self.load()
        book = self.book(loaded)
        with mock.patch.object(book, "begin", wraps=book.begin) as began:
            self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
        detail = began.call_args.args[1]
        self.assertIn("resumed", detail)
        self.assertIn("provider", detail)

    def test_an_end_that_raises_is_retried_once_as_failed(self):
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
            text, record = self.judge(PLAN_NONE, answer(*ABC), loaded=loaded, book=book)
        self.expect(text, record, PLAN_NONE, "failed", "not_applied", False)
        self.assertTrue(record.attempted)
        self.assertIn("ledger fell over", record.note)
        self.assertEqual([args[1] for args in calls], ["ok", "failed"])
        self.assertEqual(book.in_flight(), {})
        self.assertEqual([(e["status"], e["judge_status"]) for e in self.events()], [("failed", "failed")])


class TestPreviousSplit(_Case):
    #: The architect's revision: the same Files to Modify, but no ``## Units``.
    REVISED = PLAN_NONE.replace("one\n", "one (revised)\n")

    def first(self):
        """A first judged plan, written and stored; the sidecar holds its ``## Units``."""
        text, record = self.settled(PLAN_NONE, answer(*ABC))
        self.assertEqual(record.outcome, "applied")
        return text

    def captured_previous(self, plan, response, **kwargs):
        with mock.patch.object(units_judge, "build_prompt", wraps=units_judge.build_prompt) as built:
            text, record = self.judge(plan, response, **kwargs)
        return text, record, built.call_args[0][2]

    def test_previous_split_restored(self):
        self.first()
        sidecar = self.span()
        self.assertIsNotNone(sidecar)
        # The same steps written otherwise: a normal application would write "1, 2".
        again = answer(
            entry("u-a", ["src/a.py"], "1, 2"),
            entry("u-b", ["src/b.py"], "3"),
            entry("u-c", ["src/c.py"], "4-5"),
        )
        text, record, previous = self.captured_previous(self.REVISED, again, resumed=True)
        self.expect(text, record, self.REVISED, "ok", "applied", True, applied=True)
        self.assertTrue(record.restored)
        self.assertTrue(record.resumed)
        self.assertEqual(units_mod.units_text(text), sidecar)
        self.assertIsNotNone(previous)
        self.assertEqual([u.name for u in present(previous)[0]], ["u-a", "u-b", "u-c"])

    def test_the_same_split_with_other_steps_takes_the_new_steps(self):
        self.first()  # u-a 1-2, u-b 3, u-c 4-5
        again = answer(
            entry("u-a", ["src/a.py"], "1"),
            entry("u-b", ["src/b.py"], "2-3"),
            entry("u-c", ["src/c.py"], "4-5"),
        )
        text, record = self.judge(self.REVISED, again, resumed=True)
        self.expect(text, record, self.REVISED, "ok", "applied", True, applied=True)
        self.assertFalse(record.restored)
        self.assertIn("Implementation Steps 1; files: src/a.py", units_mod.section(text, "u-a"))
        self.assertIn("Implementation Steps 2-3; files: src/b.py", units_mod.section(text, "u-b"))

    def test_previous_split_ignored_when_last_record_not_applied(self):
        later = {
            "kept": answer(
                entry("u-a", [".github/workflows/ci.yml"], "1"), entry("u-b", ["src/b.py"], "2-5")
            ),
            "invalid": answer(entry("u\nx", ["src/a.py"], "1")),
            "failed": None,
        }
        for label, response in later.items():
            with self.subTest(label):
                state = self.workspace.read_state()
                state.pop("units_judge", None)
                self.workspace.write_state(state)
                # Three judge runs per case: fresh budgets, or the default 4 runs out.
                self.book(self.load()).reset()
                self.first()
                if response is None:
                    with mock.patch.object(MockProvider, "run", lambda *a, **k: failed_result()):
                        self.settled(self.REVISED, "")
                else:
                    self.settled(self.REVISED, response)
                last = present(units_judge.latest(self.workspace.read_state()))
                self.assertNotEqual(last["outcome"], "applied")
                self.assertIsNone(units_judge.previous_split(self.workspace.read_state(), self.workspace))
                _text, record, previous = self.captured_previous(self.REVISED, answer(*ABC))
                self.assertIsNone(previous)
                self.assertEqual(record.outcome, "applied")
                self.assertFalse(record.restored)

    def test_previous_split_no_longer_valid_stays_kept(self):
        self.first()
        revised = self.REVISED.replace("`src/a.py`, `src/b.py`, `src/c.py`", "`src/a.py`, `src/b.py`")
        text, record = self.judge(revised, answer(*ABC))
        self.expect(text, record, revised, "ok", "kept", False)
        self.assertFalse(record.restored)

    def test_previous_split_fails_check_invalid(self):
        self.first()
        loaded = self.load(extra="implementation:\n  hub_paths: [src/c.py]\n")
        text, record = self.judge(self.REVISED, answer(*ABC), loaded=loaded)
        self.expect(text, record, self.REVISED, "invalid", "not_applied", False)
        self.assertTrue(any("hub" in problem for problem in record.problems))

    def test_restore_sidecar_sha_mismatch_falls_back(self):
        self.first()
        ws.write_text(units_judge.span_path(self.workspace), "## Units\n\nhand edited\n")
        text, record, previous = self.captured_previous(self.REVISED, answer(*ABC))
        self.assertIsNone(previous)
        self.expect(text, record, self.REVISED, "ok", "applied", True, applied=True)
        self.assertFalse(record.restored)

    def revised_with_span(self, span):
        """The revision, holding ``span`` as its own ``## Units``."""
        return units_mod.restore_span(self.REVISED, span)

    def test_revised_unit_prose_is_not_replaced_by_the_saved_span(self):
        self.first()
        sidecar = present(self.span())
        # The prose shape, with u-a's section reworded to answer a finding.
        prose = "## Units\n\nThree pieces.\n\n" + "".join(
            units_mod.section(sidecar, name) + "\n" for name in ("u-a", "u-b", "u-c")
        )
        prose = prose.replace("files: src/a.py\n", "files: src/a.py\nAlso handle the error path.\n")
        revised = self.revised_with_span(prose)
        text, record = self.judge(revised, answer(*ABC), resumed=True)
        self.expect(text, record, revised, "ok", "applied", True, applied=True)
        self.assertFalse(record.restored)
        self.assertIn("Also handle the error path.", units_mod.section(text, "u-a"))
        self.assertEqual([u.name for u in units_mod.parse(text)], ["u-a", "u-b", "u-c"])

    def test_revised_span_with_a_new_section_is_kept(self):
        self.first()
        sidecar = present(self.span())
        prose = sidecar.split("```yaml", 1)[0] + "".join(
            units_mod.section(sidecar, name) + "\n" for name in ("u-a", "u-b", "u-c")
        )
        revised = self.revised_with_span(prose + "### Unit: u-d\nA new part.\n")
        text, record = self.judge(revised, answer(*ABC), resumed=True)
        self.expect(text, record, revised, "ok", "kept", False)
        self.assertFalse(record.restored)
        self.assertIn("A new part.", text)

    def test_unchanged_sections_are_restored(self):
        self.first()
        sidecar = present(self.span())
        # The yaml block lost, every section word for word: nothing of the revision's is lost.
        span = units_mod.units_span(sidecar)
        assert span is not None and span.yaml_start is not None and span.yaml_end is not None
        lines = sidecar.splitlines(keepends=True)
        revised = self.revised_with_span("".join(lines[: span.yaml_start] + lines[span.yaml_end :]))
        text, record = self.judge(revised, answer(*ABC), resumed=True)
        self.expect(text, record, revised, "ok", "applied", True, applied=True)
        self.assertTrue(record.restored)
        self.assertEqual(units_mod.units_text(text), sidecar)

    def test_restored_steps_checked_against_the_revision(self):
        self.first()  # u-a 1-2, u-b 3, u-c 4-5
        revised = PLAN_NONE.replace("4. four\n5. five\n", "")
        again = answer(
            entry("u-a", ["src/a.py"], "1"),
            entry("u-b", ["src/b.py"], "2"),
            entry("u-c", ["src/c.py"], "3"),
        )
        text, record = self.judge(revised, again, resumed=True)
        self.expect(text, record, revised, "ok", "applied", True, applied=True)
        self.assertFalse(record.restored)
        self.assertIn("Implementation Steps 3; files: src/c.py", units_mod.section(text, "u-c"))
        self.assertNotIn("4-5", text)

    def test_restored_steps_must_cover_the_revision(self):
        self.first()
        revised = PLAN_NONE.replace("5. five\n", "5. five\n6. six\n")
        again = answer(
            entry("u-a", ["src/a.py"], "1-2"),
            entry("u-b", ["src/b.py"], "3"),
            entry("u-c", ["src/c.py"], "4-6"),
        )
        text, record = self.judge(revised, again, resumed=True)
        self.expect(text, record, revised, "ok", "applied", True, applied=True)
        self.assertFalse(record.restored)
        self.assertIn("Implementation Steps 4-6;", units_mod.section(text, "u-c"))

    def test_kept_generated_sections_must_cover_added_steps(self):
        text = self.first()
        revised = text.replace("5. five\n", "5. five\n6. six\n")
        self.assertNotEqual(revised, text)
        for label, proposal in {
            "same split": answer(*ABC),
            "other split": answer(
                entry("u-a", ["src/a.py"], "1-2"),
                entry("u-b", ["src/b.py"], "3"),
                entry("u-c", ["src/c.py"], "4-6"),
            ),
        }.items():
            with self.subTest(label):
                self.book(self.load()).reset()
                out, record = self.judge(revised, proposal, resumed=True)
                self.assertEqual(record.status, "invalid")
                self.assertEqual(record.outcome, "not_applied")
                self.assertEqual(out, revised)

    def test_a_revision_that_moved_files_gets_its_generated_sections_refreshed(self):
        text = self.first()
        # The architect swapped the files in the yaml only; the judge agrees with it.
        head, tail = text.split("### Unit: u-a", 1)
        block = head.split("```yaml", 1)
        swapped = (
            block[1].replace("src/a.py", "TMP").replace("src/b.py", "src/a.py").replace("TMP", "src/b.py")
        )
        revised = block[0] + "```yaml" + swapped + "### Unit: u-a" + tail
        self.assertNotEqual(revised, text)
        proposal = answer(
            entry("u-a", ["src/b.py"], "1-2"),
            entry("u-b", ["src/a.py"], "3"),
            entry("u-c", ["src/c.py"], "4-5"),
        )
        out, record = self.judge(revised, proposal, resumed=True)
        self.expect(out, record, revised, "ok", "applied", True, applied=True)
        self.assertIn("Implementation Steps 1-2; files: src/b.py", units_mod.section(out, "u-a"))
        self.assertIn("Implementation Steps 3; files: src/a.py", units_mod.section(out, "u-b"))

    def test_rewritten_units_intro_is_not_restored_over(self):
        text = self.first()
        revised = text.replace("## Units\n", "## Units\n\nThree pieces, as the review asked.\n", 1)
        self.assertNotEqual(revised, text)
        out, record = self.judge(revised, answer(*ABC), resumed=True)
        self.assertFalse(record.restored)
        self.assertIn("Three pieces, as the review asked.", out)

    def test_conflicting_section_outside_units_is_not_restored(self):
        self.first()
        revised = self.REVISED + "\n### Unit: u-a\nThe a part, written outside ## Units.\n"
        text, record = self.judge(revised, answer(*ABC), resumed=True)
        self.expect(text, record, revised, "ok", "applied", True, applied=True)
        self.assertFalse(record.restored)
        self.assertEqual(text.count("### Unit: u-a"), 1)
        self.assertIn("written outside ## Units", units_mod.section(text, "u-a"))
        self.assertTrue(units_mod.only_units_changed(revised, text))

    def sidecar_on_record(self, content):
        """Put ``content`` in the sidecar, with the last record's hash made to match it."""
        ws.write_text(units_judge.span_path(self.workspace), content)
        state = self.workspace.read_state()
        state["units_judge"][-1]["units_span_sha256"] = units_judge.sha256(content)
        self.workspace.write_state(state)

    def test_previous_split_unreadable_or_empty_sidecar(self):
        for label, content in {"no yaml": "## Units\n\nno block here\n", "empty": ""}.items():
            with self.subTest(label):
                self.book(self.load()).reset()
                self.first()
                self.sidecar_on_record(content)
                self.assertIsNone(units_judge.previous_split(self.workspace.read_state(), self.workspace))
                text, record, previous = self.captured_previous(self.REVISED, answer(*ABC))
                self.assertIsNone(previous)
                self.expect(text, record, self.REVISED, "ok", "applied", True, applied=True)
                self.assertFalse(record.restored)

    def test_crlf_plan_hashes_as_it_reads_back(self):
        for label, ending in {"crlf": "\r\n", "lone cr": "\r"}.items():
            with self.subTest(label):
                self.book(self.load()).reset()
                crlf = PLAN_NONE.replace("\n", ending)
                text, record = self.settled(crlf, answer(*ABC))
                self.assertEqual(record.outcome, "applied")
                ws.write_text(self.workspace.plan_path, text)
                self.assertEqual(record.plan_sha256, approval_mod.read_plan(self.workspace)[1])
                self.assertEqual(record.plan_sha256_before, approval_mod.plan_digest(PLAN_NONE))
                previous = units_judge.previous_split(self.workspace.read_state(), self.workspace)
                self.assertIsNotNone(previous)
                revised = self.REVISED.replace("\n", ending)
                _text, again = self.judge(revised, answer(*ABC), resumed=True)
                self.assertEqual((again.outcome, again.restored), ("applied", True))

    def test_previous_split_reads_a_sidecar_written_with_crlf(self):
        self.first()
        span = self.span()
        assert span is not None
        for label, ending in {"crlf": "\r\n", "lone cr": "\r"}.items():
            with self.subTest(label):
                self.sidecar_on_record(span.replace("\n", ending))
                previous = units_judge.previous_split(self.workspace.read_state(), self.workspace)
                self.assertIsNotNone(previous)

    def test_a_single_run_leaves_no_previous_split(self):
        self.first()
        _text, record = self.settled(PLAN_NONE, answer(split="single"))
        self.assertEqual(record.outcome, "same")
        self.assertIsNone(self.span())
        self.assertIsNone(units_judge.previous_split(self.workspace.read_state(), self.workspace))


class TestRecord(_Case):
    def test_record_redacted_no_raw_stdout(self):
        secret = "abcdefghijklmnop1234"
        stray = "note: api_key=%s\n" % secret
        response = stray + answer(*ABC, reason="uses api_key=%s here" % secret)
        _text, record = self.judge(PLAN_NONE, response)
        record.problems.append("api_key=%s" % secret)
        data = record.to_dict()
        dumped = json.dumps(data) + record.note
        self.assertNotIn(secret, dumped)
        self.assertIn("[redacted]", data["reason"])
        self.assertNotIn("stdout", data)
        self.assertNotIn("note: api_key", dumped)

    def test_a_record_caps_what_it_keeps(self):
        many = [entry("u-%d" % i, ["f%d.py" % i, "x" * 500]) for i in range(80)]
        record = units_judge.Record(
            "invalid",
            note="n",
            answer={"split": "units", "units": many, "reason": "r" * 500},
            problems=["p" * 500] * 30,
        )
        data = record.to_dict()
        self.assertEqual(len(data["proposed"]), units_judge.MAX_UNITS)
        self.assertTrue(all(len(path) <= 200 for item in data["proposed"] for path in item["files"]))
        self.assertEqual(len(data["problems"]), units_judge.MAX_PROBLEMS)
        self.assertTrue(all(len(problem) <= 200 for problem in data["problems"]))
        self.assertLessEqual(len(data["reason"]), 200)

    def test_store_keeps_last_20_and_not_an_event(self):
        for index in range(25):
            record = units_judge.Record("failed", note="n", problems=["run %d" % index])
            record.written(True, PLAN_NONE)
            units_judge.store(self.workspace, record, PLAN_NONE)
        state = self.workspace.read_state()
        self.assertEqual(len(state["units_judge"]), 20)
        self.assertEqual(state["units_judge"][-1]["problems"], ["run 24"])
        self.assertEqual(units_judge.latest(state), state["units_judge"][-1])
        self.assertEqual(
            [e for e in state.get("events") or [] if str(e.get("stage")).startswith("units_judge")], []
        )

    def test_latest_without_records(self):
        self.assertIsNone(units_judge.latest({}))
        self.assertIsNone(units_judge.latest({"units_judge": []}))

    def test_not_written_is_never_applied(self):
        _text, record = self.judge(PLAN_NONE, answer(*ABC))
        record.written(False, PLAN_NONE)
        self.assertEqual((record.outcome, record.used, record.plan_written), ("not_written", False, False))
        self.assertEqual(record.plan_sha256, record.plan_sha256_before)

    def test_interrupted_record(self):
        record = units_judge.Record("ok", note="n", outcome="applied", used=True)
        record.interrupted(PLAN_NONE)
        self.assertEqual((record.status, record.outcome, record.used), ("failed", "not_applied", False))
        self.assertIn("interrupted", record.problems)

    def test_parse_answer(self):
        good = answer(*ABC)
        self.assertEqual(present(units_judge.parse_answer("prose " + good + " tail"))["split"], "units")
        self.assertEqual(present(units_judge.parse_answer(answer(split="single")))["units"], [])
        self.assertIsNone(units_judge.parse_answer("no object"))
        self.assertIsNone(units_judge.parse_answer(json.dumps({"split": "many"})))
        self.assertIsNone(units_judge.parse_answer(json.dumps({"split": "units", "units": []})))
        self.assertIsNone(units_judge.parse_answer(json.dumps({"split": "units", "units": ["a"]})))

    def test_prompt_names_the_plan_the_rules_and_the_patterns(self):
        loaded = self.load()
        prompt = units_judge.build_prompt(
            PLAN_AB,
            units_mod.parse(PLAN_AB),
            None,
            loaded.implementation_settings(),
            ["vendor/**"],
            ["src/a.py"],
        )
        for wanted in ("u-a", "vendor/**", "src/a.py", "hub", "max_parallel", "integration", "```markdown"):
            self.assertIn(wanted, prompt)


if __name__ == "__main__":
    unittest.main()
