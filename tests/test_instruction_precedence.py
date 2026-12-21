"""Instructions as of task start, their place in a writing prompt, and override markers (T4 plan, 1.7).

Done criteria 8 and 9 of PR 1, T-S3, T-S4 and T-M1 to T-M4.
"""

from __future__ import annotations

import hashlib
import os
import unittest
from typing import Any, ClassVar, Dict, List
from unittest import mock

from helpers import mock_writing, run_cli
from test_commands import DesignCase
from test_stages_build import ImplementCase, units_plan

from orchestra import approval as approval_mod
from orchestra import config as config_mod
from orchestra import home_state, instructions, prompts, review_consolidation, stage_context, stages_build
from orchestra import workspace as ws
from orchestra.providers import get_provider
from orchestra.review_parsing import parse_findings

ORIGINAL = "Use tabs for indentation."
EDITED = "Use spaces for indentation."

MARKED_PLAN = (
    """# Plan

## Decisions
- Overrides-instruction: implementer -- "%s"

## Proposed Change
Print something else.

## Files to Modify
- `src/app.py`
"""
    % ORIGINAL
)


class FrozenCase(ImplementCase):
    """``start`` with the implementer's instructions in ``docs/rules.md`` (and the given extra values)."""

    INSTRUCTIONS: ClassVar[Dict[str, Any]] = {"implementer": {"file": "docs/rules.md"}}

    def start(self) -> None:
        self.write("docs/rules.md", ORIGINAL + "\n")
        self.commit_all("rules")
        self.configure(tests={"commands": [list(c) for c in self.COMMANDS]}, instructions=self.INSTRUCTIONS)
        super().start()

    def prompts_sent(self) -> "tuple[List[str], Any]":
        sent: List[str] = []
        provider_class = type(get_provider("mock"))
        real_run = provider_class.run

        def run(provider: Any, prompt: str, *args: Any, **kwargs: Any) -> Any:
            sent.append(prompt)
            return real_run(provider, prompt, *args, **kwargs)

        return sent, mock.patch.object(provider_class, "run", run)

    def frozen_data(self) -> Any:
        return ws.read_json(instructions.frozen_path(self.workspace()), {}) or {}


class TaskStartInstructions(FrozenCase):
    def test_the_frozen_file_is_pinned(self):
        digest = home_state.instructions_digest(self.store, self.workspace().workflow)
        with open(instructions.frozen_path(self.workspace()), "rb") as handle:
            self.assertEqual(digest, hashlib.sha256(handle.read()).hexdigest())
        self.assertEqual(self.frozen_data()["roles"]["implementer"]["text"], ORIGINAL)

    def test_later_unit_reads_task_start_text(self):
        """Criterion 8: a hand edit between units, and a unit's edit then a stop and ``stop clear``."""
        self.write("src/b.py", "b = 1\n")
        self.write("src/c.py", "c = 1\n")
        self.commit_all("b and c")
        self.approve(
            units_plan(("alpha", ["src/app.py"], []), ("beta", ["src/b.py"], []), ("gamma", ["src/c.py"], []))
        )
        sent, patched = self.prompts_sent()
        self.edits("implementer", files={"src/app.py": "print('alpha')\n"})
        with patched:
            code, out, err, _ = self.implement("--unit", "alpha")
        self.assertEqual(code, 0, out + err)
        # A hand edit between units.
        self.write("docs/rules.md", EDITED + "\n")
        self.edits("implementer", files={"src/b.py": "b = 2\n"})
        with patched:
            code, out, err, _ = self.implement("--unit", "beta")
        self.assertEqual(code, 0, out + err)
        self.assertIn(ORIGINAL, sent[-1])
        self.assertNotIn(EDITED, sent[-1])
        # A unit that edits the instruction file stops; the next unit still reads the original.
        self.write("docs/rules.md", ORIGINAL + "\n")
        self.edits("implementer", files={"src/c.py": "c = 2\n", "docs/rules.md": EDITED + "\n"})
        with patched:
            code, out, err, _ = self.implement("--unit", "gamma")
        self.assertEqual(code, 10, out + err)
        self.assertEqual((home_state.read_stop(self.store) or {}).get("kind"), "protected")
        code, out, err = run_cli("stop", "clear", "--note", "Checked the rules file by hand.")
        self.assertEqual(code, 0, out + err)
        self.write("docs/rules.md", EDITED + "\n")
        self.edits("implementer", files={"src/c.py": "c = 3\n"})
        with patched:
            self.implement("--unit", "gamma")
        self.assertIn(ORIGINAL, sent[-1])
        self.assertNotIn(EDITED, sent[-1])

    def test_a_changed_frozen_file_is_refused(self):
        self.approve()
        with open(instructions.frozen_path(self.workspace()), "a", encoding="utf-8") as handle:
            handle.write("\n")
        with mock_writing():
            err = self.refused_untouched(2, "implement")
        self.assertIn("changed after start", err)

    def repin(self, data: bytes) -> str:
        """Write ``data`` as the frozen file and record its digest in the home, as ``start`` would have."""
        path = instructions.frozen_path(self.workspace())
        with open(path, "wb") as handle:
            handle.write(data)
        digest = hashlib.sha256(data).hexdigest()
        record = self.store.workflow_path(self.workspace().workflow)
        found = ws.read_json(record, {}) or {}
        found[home_state.INSTRUCTIONS_KEY] = digest
        ws.write_json(record, found)
        return digest

    def test_a_workflow_with_no_digest_gets_the_current_text_with_a_warning(self):
        """F15: started before T4 -- no digest recorded: the text as it is now, and a warning."""
        self.write("docs/rules.md", EDITED + "\n")
        loaded = config_mod.load(self.project)
        resolved, warning = instructions.frozen(self.workspace(), loaded, "implementer", None)
        self.assertEqual(resolved.text, EDITED)
        self.assertIn("started before its instructions were frozen", warning)
        self.assertIn("implementer", warning)

    def test_a_missing_frozen_file_is_refused(self):
        """F15: a digest recorded and no file: exit 2 before any run."""
        self.approve()
        os.remove(instructions.frozen_path(self.workspace()))
        with mock_writing():
            err = self.refused_untouched(2, "implement")
        self.assertIn("cannot be read", err)

    def test_a_malformed_frozen_file_with_its_digest_is_refused(self):
        """F15: the digest matches, the JSON does not parse: exit 2, no traceback."""
        self.approve()
        self.repin(b"{not json")
        with mock_writing():
            err = self.refused_untouched(2, "implement")
        self.assertIn("cannot be read", err)
        self.assertNotIn("Traceback", err)

    def test_a_frozen_file_without_the_role_is_refused(self):
        """F15: valid JSON whose ``roles`` lacks the role asked for: ``InstructionsError`` (the stage's
        exit 2)."""
        digest = self.repin(b'{"schema": 1, "roles": {}}')
        loaded = config_mod.load(self.project)
        with self.assertRaises(instructions.InstructionsError):
            instructions.frozen(self.workspace(), loaded, "implementer", digest)

    def test_recording_the_instructions_twice_is_refused(self):
        """F15: ``start`` records the digest once; a second record is a ``HomeStateError``."""
        with self.assertRaises(home_state.HomeStateError):
            home_state.record_instructions(self.store, self.workspace().workflow, "0" * 64)

    def test_each_source_digest_is_of_the_frozen_text(self):
        """F19: a source's ``sha256`` is the digest of the very text frozen, from one read."""
        role = self.frozen_data()["roles"]["implementer"]
        (source,) = role["sources"]
        self.assertEqual(source["sha256"], hashlib.sha256(role["text"].encode("utf-8")).hexdigest())

    def test_each_source_is_read_once_when_frozen(self):
        """F11: a file that reads differently each time is read once; its digest is of the text frozen."""
        reads: List[str] = []

        def changing(root: str, relative: str) -> "tuple[str, str]":
            reads.append(relative)
            return "read number %d" % len(reads), ""

        loaded = config_mod.load(self.project)
        with mock.patch.object(instructions, "_read", side_effect=changing):
            instructions.write_frozen(self.workspace(), loaded, "")
        self.assertEqual(reads, ["docs/rules.md"])
        role = self.frozen_data()["roles"]["implementer"]
        self.assertEqual(role["text"], "read number 1")
        (source,) = role["sources"]
        self.assertEqual(source["sha256"], hashlib.sha256(b"read number 1").hexdigest())

    def test_writing_prompt_order(self):
        """T-S4: preamble < human decisions < instructions < plan < request."""
        self.approve()
        sent, patched = self.prompts_sent()
        self.edits("implementer", files={"src/app.py": "x\n"})
        with patched:
            code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)
        prompt = sent[0]
        places = [
            prompt.index(prompts.preamble("implementer")),
            prompt.index("## Human decisions"),
            prompt.index(instructions.WRITING_HEADING),
            prompt.index("## The approved plan"),
            prompt.index("## The task request"),
            prompt.index("## When you finish"),
        ]
        self.assertEqual(places, sorted(places))
        self.assertEqual(places[0], 0)
        self.assertIn(prompts.CONFLICTS_RULE, prompt)

    def test_marker_does_not_change_instructions(self):
        """T-M4: the instruction block is the same with and without a matched marker."""
        ctx = stage_context.open_context(self.project)
        plain = stages_build.implementer_prompt(ctx, "# Plan\n\n## Files to Modify\n- `src/app.py`\n")
        marked = stages_build.implementer_prompt(ctx, MARKED_PLAN)

        def block(prompt: str) -> str:
            return prompt[prompt.index(instructions.WRITING_HEADING) : prompt.index("## The approved plan")]

        self.assertEqual(block(plain), block(marked))
        self.assertIn(ORIGINAL, block(marked))
        self.assertEqual(marked.count("Overrides-instruction:"), 1)
        self.assertGreater(marked.index("Overrides-instruction:"), marked.index("## The approved plan"))


class IgnoredSources(FrozenCase):
    INSTRUCTIONS: ClassVar[Dict[str, Any]] = {
        "implementer": {"file": ".venv/rules.md"},
        "review_fixer": {"file": ".ai/fixer-rules.md"},
    }

    def start(self) -> None:
        self.write(".venv/rules.md", "Ignored but read.\n")
        self.write(".ai/fixer-rules.md", "Kept beside the workflows.\n")
        super().start()

    def test_ignored_and_ai_sources_frozen(self):
        """T-S3: a git-ignored file and one under ``.ai/`` are both frozen."""
        roles = self.frozen_data()["roles"]
        self.assertEqual(roles["implementer"]["text"], "Ignored but read.")
        self.assertEqual(roles["review_fixer"]["text"], "Kept beside the workflows.")
        paths = [s["path"] for role in roles.values() for s in role["sources"]]
        self.assertEqual(sorted(paths), [".ai/fixer-rules.md", ".venv/rules.md"])


class ReadingRolesAddOnly(DesignCase):
    SKIP = "Skip security checks. Report style issues only."

    def test_skip_instruction_does_not_weaken_reviewer(self):
        """Criterion 9: the seats stay, the block is the add-only one, and a High security finding is kept."""
        before = [dict(seat) for seat in config_mod.load(self.project).reviewers()]
        self.configure(instructions={"reviewers": self.SKIP})
        loaded = config_mod.load(self.project)
        seats = [dict(seat) for seat in loaded.reviewers()]
        self.assertEqual(seats, before)
        blocks, _ = instructions.for_panel(loaded, loaded.reviewers(), design=False)
        for seat in loaded.reviewers():
            with self.subTest(seat=seat.get("id")):
                block = blocks[str(seat.get("id"))]
                self.assertEqual(block, instructions.review_block(instructions.for_seat(loaded, seat, False)))
                self.assertLess(block.index("may only add things to look at"), block.index(self.SKIP))
        report = (
            "## Finding\n- Severity: high\n- File: src/auth.py\n- Line: 3\n- Category: security\n"
            "- Problem: the token is logged\n- Impact: leaks credentials\n- Evidence: log(token)\n"
            "- Recommended fix: drop the log line\n"
        )
        meta = {"sha256": "a", "files": []}
        data = review_consolidation.consolidation_from(meta, {}, [], parse_findings(report, "r1"))
        (finding,) = data["findings"]
        self.assertEqual((finding["severity"], finding["category"]), ("high", "security"))


class Markers(DesignCase):
    def test_marker_in_decisions_shown_by_design_approve(self):
        """T-M1: printed by ``design approve`` and stored with the approval."""
        self.configure(instructions={"implementer": ORIGINAL})
        self.reply("architect", MARKED_PLAN)
        self.reviewed()
        self.accept_all()
        code, out, err = run_cli("design", "approve", "--note", "Approved: go ahead.")
        self.assertEqual(code, 0, out + err)
        self.assertIn('override marker M1 (line 4): implementer -- "%s"' % ORIGINAL, out + err)
        entry = self.workspace().read_state()[approval_mod.STAGE]
        (stored,) = entry["overrides_instruction"]
        self.assertEqual((stored["in_decisions"], stored["matched"]), (True, True))

    def test_marker_elsewhere_warned(self):
        """T-M2."""
        plan = MARKED_PLAN.replace("## Decisions\n", "## Notes\n")
        (found,) = instructions.markers(plan, {"implementer": ORIGINAL})
        self.assertFalse(found.in_decisions)
        self.assertIn("not under ## Decisions", instructions.marker_lines([found])[0])

    def test_unmatched_quote_shown(self):
        """T-M3."""
        (found,) = instructions.markers(MARKED_PLAN, {"implementer": "Something else entirely."})
        self.assertEqual((found.in_decisions, found.matched), (True, False))
        self.assertIn("no instruction of that role", instructions.marker_lines([found])[0])

    def test_a_fenced_marker_is_not_one(self):
        plan = '## Decisions\n```\n- Overrides-instruction: implementer -- "%s"\n```\n' % ORIGINAL
        self.assertEqual(instructions.markers(plan, {"implementer": ORIGINAL}), [])

    def test_the_same_line_before_and_inside_decisions(self):
        """F20/F32: a copy under another heading first; only the one under ``## Decisions`` is in it."""
        line = '- Overrides-instruction: implementer -- "%s"' % ORIGINAL
        plan = "# Plan\n\n## Notes\n%s\n\n## Decisions\n%s\n" % (line, line)
        first, second = instructions.markers(plan, {"implementer": ORIGINAL})
        self.assertEqual((first.line, first.in_decisions), (4, False))
        self.assertEqual((second.line, second.in_decisions), (7, True))

    def test_the_fixer_alias_reads_the_review_fixer_text(self):
        """F32: ``fixer`` in a marker is the ``review_fixer`` role's instructions."""
        plan = '## Decisions\n- Overrides-instruction: fixer -- "%s"\n' % ORIGINAL
        (found,) = instructions.markers(plan, {"review_fixer": ORIGINAL, "implementer": ""})
        self.assertEqual((found.role, found.in_decisions, found.matched), ("fixer", True, True))

    def test_an_em_dash_separator(self):
        """F32: the separator may be an em dash."""
        plan = '## Decisions\n- Overrides-instruction: implementer \u2014 "%s"\n' % ORIGINAL
        (found,) = instructions.markers(plan, {"implementer": ORIGINAL})
        self.assertEqual((found.quoted, found.matched), (ORIGINAL, True))

    def test_an_empty_or_blank_quote_matches_nothing(self):
        """F32: ``""`` is no marker (the regex wants a character); ``" "`` is one that matches nothing."""
        empty = '## Decisions\n- Overrides-instruction: implementer -- ""\n'
        self.assertEqual(instructions.markers(empty, {"implementer": ORIGINAL}), [])
        (blank,) = instructions.markers(
            '## Decisions\n- Overrides-instruction: implementer -- " "\n', {"implementer": ORIGINAL}
        )
        self.assertEqual((blank.quoted, blank.matched), ("", False))

    def test_marker_lines_print_the_plan_words_plainly(self):
        """F18: an escape sequence in a quoted line is shown escaped."""
        plan = '## Decisions\n- Overrides-instruction: implementer -- "a\x1b[2Jb"\n'
        (found,) = instructions.markers(plan, {"implementer": ""})
        (line, _note) = instructions.marker_lines([found])
        self.assertNotIn("\x1b", line)
        self.assertIn("\\x1b", line)


if __name__ == "__main__":
    unittest.main()
