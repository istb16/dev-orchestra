"""The 2.0 skill, ``skills/dev-orchestra2/SKILL.md``, against the real CLI (T2 plan, section 6).

The skill is what a host follows, so a command, a flag or an exit code it
names that the parser does not have is a host told to do something that
cannot work. These checks read the stage table and the exit table out of the
skill and hold them to ``commands.build_parser()`` and the ``commands.EXIT_*``
constants, both ways; and they hold rule (c): ``git push`` and ``gh pr merge``
are named only by the rule that keeps them out of every allow rule.
"""

from __future__ import annotations

import argparse
import os
import re
import unittest
from typing import Dict, List, Optional, Set, Tuple

from helpers import REPO_ROOT

from orchestra import PROGRAM, commands, miniyaml

SKILL = os.path.join(REPO_ROOT, "skills", "dev-orchestra2", "SKILL.md")

#: Under the plan's 200 lines.
MAX_LINES = 200

#: Parser commands a host does not run as a stage, so the stage table leaves
#: them out on purpose: the reply-language hooks are the human's setup, and
#: change no workflow.
LEFT_OUT = frozenset({"hooks install", "hooks uninstall", "hooks status"})

#: Options the skill may name that no parser defines: ``--version`` is
#: answered by ``commands.main`` before the parser is built.
OUTSIDE_THE_PARSER = frozenset({"--version"})

#: A word each exit code's meaning in the skill must hold, by constant. A new
#: ``EXIT_*`` constant fails :meth:`TestExitTable.test_every_constant_has_a_meaning_here`
#: until it is added here and to the skill.
MEANINGS: Dict[str, str] = {
    "EXIT_OK": "done",
    "EXIT_FAILED": "failed",
    "EXIT_REFUSED": "refused",
    "EXIT_BUDGET_EXHAUSTED": "budget",
    "EXIT_STILL_RUNNING": "still running",
    "EXIT_APPROVAL_REQUIRED": "not approved",
    "EXIT_QUESTIONS_PENDING": "questions",
    "EXIT_CONFLICTS": "conflicts",
    "EXIT_SCOPE_STOP": "scope stop",
}

STAGE_HEADER = "| Command | Exits | Your next step |"
EXIT_HEADER = "| Exit | Constant | Meaning |"
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_OPTION = re.compile(r"(?<![\w-])--[a-z][a-z-]*")
_PUSH_OR_MERGE = re.compile(r"git push|gh pr merge")


def read_skill() -> str:
    with open(SKILL, encoding="utf-8") as handle:
        return handle.read()


def table_rows(text: str, header: str) -> List[List[str]]:
    """The body rows of the markdown table that opens with ``header``, each as its cells."""
    lines = text.splitlines()
    start = lines.index(header)
    rows = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        cells = [cell.strip().replace("\\|", "|") for cell in _CELL_SPLIT.split(line.strip())[1:-1]]
        rows.append(cells)
    return rows


def constants() -> Dict[str, int]:
    return {name: value for name, value in vars(commands).items() if name.startswith("EXIT_")}


def _subparsers(parser: argparse.ArgumentParser) -> Optional[argparse._SubParsersAction]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def parser_commands() -> Dict[str, argparse.ArgumentParser]:
    """Every command a host can type, ``name`` or ``name action``, with its parser.

    A command whose action is optional (``design``) is a command alone too;
    one whose action is required (``questions``, ``jobs``) is not.
    """
    top = _subparsers(commands.build_parser())
    assert top is not None
    found: Dict[str, argparse.ArgumentParser] = {}
    for name, parser in top.choices.items():
        actions = _subparsers(parser)
        if actions is None or not actions.required:
            found[name] = parser
        if actions is not None:
            for action, sub in actions.choices.items():
                found["%s %s" % (name, action)] = sub
    return found


def options_of(parser: argparse.ArgumentParser) -> Set[str]:
    return {option for action in parser._actions for option in action.option_strings}


def command_of(cell: str, known: Dict[str, argparse.ArgumentParser]) -> Tuple[str, str]:
    """The command a stage-table cell names, and the cell as written; ``("", text)`` when unknown."""
    text = cell.strip("`")
    words = text.split()
    if len(words) > 1 and re.fullmatch(r"[a-z][a-z-]*", words[1]):
        pair = "%s %s" % (words[0], words[1])
        return (pair if pair in known else "", text)
    return (words[0] if words and words[0] in known else "", text)


def exits_of(cell: str) -> Set[int]:
    return {int(number) for number in re.findall(r"\b\d+\b", cell)}


def paragraphs(text: str) -> List[str]:
    return [block for block in re.split(r"\n\s*\n", text) if block.strip()]


class TestFrontmatter(unittest.TestCase):
    def setUp(self):
        self.text = read_skill()

    def test_it_parses_and_keeps_the_model_from_invoking_it(self):
        self.assertTrue(self.text.startswith("---\n"))
        end = self.text.index("\n---\n", 4)
        meta = miniyaml.loads(self.text[4 : end + 1])
        self.assertIsInstance(meta, dict)
        self.assertEqual(meta.get("name"), "dev-orchestra2")
        self.assertIs(meta.get("disable-model-invocation"), True)
        description = meta.get("description")
        self.assertIsInstance(description, str)
        assert isinstance(description, str)
        self.assertTrue(description.strip())

    def test_it_is_under_the_length_limit(self):
        self.assertLess(len(self.text.splitlines()), MAX_LINES)

    def test_it_names_the_entry_bin_puts_on_path(self):
        self.assertEqual(PROGRAM, "dev-orchestra2")
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, "bin", PROGRAM)))
        self.assertIn("`%s --version`" % PROGRAM, self.text)


class TestStageTable(unittest.TestCase):
    def setUp(self):
        self.known = parser_commands()
        self.rows = table_rows(read_skill(), STAGE_HEADER)

    def test_every_row_is_a_real_command_with_real_flags(self):
        self.assertTrue(self.rows)
        for cells in self.rows:
            with self.subTest(row=cells[0]):
                self.assertEqual(len(cells), 3)
                command, text = command_of(cells[0], self.known)
                self.assertTrue(command, "%s is no command of the parser" % text)
                allowed = options_of(self.known[command])
                for option in _OPTION.findall(text):
                    self.assertIn(option, allowed, "%s takes no %s" % (command, option))

    def test_every_command_a_host_runs_is_in_the_table(self):
        listed = [command_of(cells[0], self.known)[0] for cells in self.rows]
        twice = {command: listed.count(command) for command in listed if listed.count(command) > 1}
        # `triage --design` and `triage` are one parser command and two steps.
        self.assertEqual(twice, {"triage": 2})
        self.assertEqual(set(listed), set(self.known) - LEFT_OUT)
        self.assertTrue(LEFT_OUT <= set(self.known), "LEFT_OUT names a command the parser lost")

    def test_every_exit_named_is_a_constant(self):
        values = set(constants().values())
        for cells in self.rows:
            with self.subTest(row=cells[0]):
                named = exits_of(cells[1])
                self.assertIn(commands.EXIT_OK, named)
                self.assertTrue(named <= values, "not an EXIT_* value: %s" % sorted(named - values))

    def test_a_scope_stop_refuses_every_command_but_the_exempt_ones(self):
        for cells in self.rows:
            command = command_of(cells[0], self.known)[0]
            with self.subTest(command=command):
                named = exits_of(cells[1])
                if command.split()[0] not in commands.STOP_EXEMPT:
                    self.assertIn(commands.EXIT_SCOPE_STOP, named)
                elif command != "jobs wait":
                    self.assertNotIn(commands.EXIT_SCOPE_STOP, named)

    def test_jobs_wait_gives_the_stage_its_own_exit(self):
        row = next(cells for cells in self.rows if command_of(cells[0], self.known)[0] == "jobs wait")
        self.assertIn("the stage's own", row[1])
        self.assertIn(commands.EXIT_STILL_RUNNING, exits_of(row[1]))

    def test_no_option_anywhere_in_the_skill_is_made_up(self):
        everything = {"--workflow", "--json"} | OUTSIDE_THE_PARSER
        for parser in self.known.values():
            everything |= options_of(parser)
        named = set(_OPTION.findall(read_skill()))
        self.assertEqual(named - everything, set())


class TestExitTable(unittest.TestCase):
    def setUp(self):
        self.rows = table_rows(read_skill(), EXIT_HEADER)

    def test_every_constant_has_a_meaning_here(self):
        self.assertEqual(set(MEANINGS), set(constants()))

    def test_each_code_is_its_constant_with_its_meaning(self):
        for code, constant, meaning in self.rows:
            name = constant.strip("`")
            with self.subTest(constant=name):
                self.assertEqual(getattr(commands, name), int(code))
                self.assertIn(MEANINGS[name], meaning.lower())

    def test_every_constant_is_named_once(self):
        named = [constant.strip("`") for _, constant, _ in self.rows]
        self.assertEqual(sorted(named), sorted(constants()))


class TestRules(unittest.TestCase):
    def setUp(self):
        self.text = read_skill()

    def test_rules_a_to_i_are_there_in_order(self):
        places = [self.text.find("**(%s)**" % letter) for letter in "abcdefghi"]
        self.assertNotIn(-1, places)
        self.assertEqual(places, sorted(places))

    def test_rule_c_keeps_push_and_merge_out_of_every_allow_rule(self):
        rule = [block for block in paragraphs(self.text) if block.startswith("**(c)**")]
        self.assertEqual(len(rule), 1)
        for phrase in ("`git push`", "`gh pr merge`", "allow rule"):
            self.assertIn(phrase, rule[0])

    def test_nothing_but_rule_c_names_push_or_merge(self):
        """No allow rule, suggested permission or example command names them."""
        for block in paragraphs(self.text):
            if block.startswith("**(c)**"):
                continue
            with self.subTest(block=block[:60]):
                self.assertIsNone(_PUSH_OR_MERGE.search(block))
        self.assertIsNone(re.search(r"Bash\([^)]*(git push|gh pr merge)", self.text))

    def test_the_gate_rule_states_the_residual_risk(self):
        rule = next(block for block in paragraphs(self.text) if block.startswith("**(b)**"))
        for gate in ("`design approve`", "`accept`", "`stop clear`"):
            self.assertIn(gate, rule)
        self.assertIn("verbatim", rule)
        risk = self.text[self.text.index("**(b)**") : self.text.index("**(c)**")]
        for item in ("1. ", "2. ", "3. ", "4. "):
            self.assertIn(item, risk)
        self.assertIn("unsandboxed", risk)


if __name__ == "__main__":
    unittest.main()
