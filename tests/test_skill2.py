"""The 2.0 skill, ``skills/dev-orchestra/SKILL.md``, against the real CLI.

The skill is what a host follows, so a command, a flag or an exit code it
names that the parser does not have is a host told to do something that
cannot work. These checks read the stage table and the exit table out of the
skill and hold them to ``commands.build_parser()`` and the ``commands.EXIT_*``
constants, both ways; and they hold rule (c): ``git push`` and ``gh pr merge``
are named only by the rule that keeps them out of every allow rule.
"""

from __future__ import annotations

import argparse
import inspect
import os
import re
import unittest
from typing import Dict, List, Optional, Set, Tuple

from helpers import REPO_ROOT

from orchestra import PROGRAM, commands, config, home_state, miniyaml, push_guard, stages_build
from orchestra.review_common import TRIAGE_STATUSES

SKILL = os.path.join(REPO_ROOT, "skills", "dev-orchestra", "SKILL.md")

#: What a host is asked to read at once; raise it only for something a host must know.
MAX_LINES = 232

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
    "EXIT_NOT_READY": "a step of it fails",
    "EXIT_SCOPE_STOP": "scope stop",
    # Drive's own stops.
    "EXIT_TRIAGE": "triage",
    "EXIT_ACCEPT_GATE": "accept gate",
    "EXIT_HOST_STEP": "host step",
    "EXIT_TEST_INFRA": "test infrastructure",
    # Under ``gates.level: A``.
    "EXIT_CAST_INFEASIBLE": "do not fit",
}

STAGE_HEADER = "| Command | Exits | Your next step |"
EXIT_HEADER = "| Exit | Constant | Meaning |"
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_OPTION = re.compile(r"(?<![\w-])--[a-z][a-z-]*")
_PUSH_OR_MERGE = re.compile(r"git\b[^\n]*?\bpush\b|gh\s+pr\s+merge", re.I)
_ALLOW_RULE = re.compile(r"Bash\(")

#: Each command's exits, written out by hand from its handler and the gates
#: it passes through (``stages_*``, ``stage_gate``, ``status``); nothing here
#: is derived from the code, so a handler that gains or loses an exit must be
#: changed here and in the skill together. The pattern: 10 for every command a
#: scope stop refuses, 3 where a budget or round cap can refuse, 5 for
#: ``implement``, ``design delegate``, ``review`` and ``fix`` (the human must approve, or under
#: ``gates.level: A`` confirm) and for ``design approve`` (a cast they were not shown), 6 where
#: questions can be open, 7 where merging can conflict. ``jobs wait`` returns the stage's own exit;
#: the table lists the ones it can add itself.
EXPECTED_EXITS: Dict[str, Set[int]] = {
    "start": {0, 2, 10},
    "status": {0, 2},
    "questions ask": {0, 1, 2, 3, 6, 10},
    "questions record": {0, 2, 6, 10},
    "questions answer": {0, 2, 6, 10},
    "questions show": {0, 2, 10},
    "design": {0, 1, 2, 3, 6, 10},
    "design review": {0, 1, 2, 3, 10},
    "triage": {0, 2, 10},
    # Never 1, whatever becomes of the approver's run.
    "design delegate": {0, 2, 5, 6, 10},
    "design approve": {0, 2, 5, 6, 10},
    "implement": {0, 1, 2, 3, 5, 7, 10},
    "test": {0, 1, 2, 10},
    "review": {0, 1, 2, 3, 5, 10},
    "fix": {0, 1, 2, 3, 5, 7, 10},
    "accept": {0, 2, 10},
    "stop clear": {0, 2},
    "jobs wait": {0, 1, 2, 4},
    "jobs list": {0, 2},
    "jobs show": {0, 2},
    "jobs cancel": {0, 1, 2},
    "intervene": {0, 2},
    "report metrics": {0, 2, 10},
    "doctor": {0, 1},
    # The host's change of the cast; nothing of it runs a seat.
    "cast set": {0, 2, 10},
    # A stage's stop as the stage gives it, and drive's own 11-15.
    "drive": {0, 1, 2, 3, 5, 6, 7, 10, 11, 12, 13, 14, 15},
    "drive status": {0, 2},
    # A range and a sweep end as a review does; only ``release check`` gives 9.
    "review range": {0, 1, 2, 3, 10},
    "review changes": {0, 1, 2, 3, 10},
    "release sweep": {0, 1, 2, 3, 10},
    "release check": {0, 2, 9, 10},
    "release fix-check": {0, 1, 2, 3, 10},
    "release defer": {0, 2, 10},
    # The Projects.
    "project save": {0, 2, 10},
    "project show": {0, 2, 10},
    "task confirm": {0, 2, 10},
    "task accept": {0, 2, 10},
    "task update": {0, 2, 10},
    "task reject": {0, 2, 10},
    "config show": {0, 2},
    "config set": {0, 2, 10},
}

#: Options a command's row may leave out on purpose: the ones that only tune
#: how a human or script reads or paces it, or are rarely needed.
UNLISTED: Dict[str, Set[str]] = {
    "questions record": {"--by"},
    "jobs show": {"--since", "--activity"},
    "jobs wait": {"--any", "--poll", "--since", "--activity"},
}

#: Options a row's "next step" names that belong to another command, by the
#: row that may name them.
CROSS_REFERENCES: Dict[str, Set[str]] = {
    "design review": {"--design"},
    "fix": {"--confirm"},
    "drive": {"--confirm"},
}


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

    def test_it_parses_and_the_model_may_invoke_it(self):
        self.assertTrue(self.text.startswith("---\n"))
        end = self.text.index("\n---\n", 4)
        meta = miniyaml.loads(self.text[4 : end + 1])
        self.assertIsInstance(meta, dict)
        self.assertEqual(meta.get("name"), "dev-orchestra")
        self.assertNotIn("disable-model-invocation", meta)
        description = meta.get("description")
        self.assertIsInstance(description, str)
        assert isinstance(description, str)
        self.assertTrue(0 < len(description.strip()) <= 1024)

    def test_it_is_under_the_length_limit(self):
        self.assertLess(len(self.text.splitlines()), MAX_LINES)

    def test_antigravity_loads_all_of_it(self):
        """``agy plugin validate``: of a skill's body only the first 24000 bytes are loaded."""
        body = self.text[self.text.index("\n---\n", 4) + 5 :]
        self.assertLess(len(body.encode("utf-8")), 24000)

    def test_it_names_the_entry_bin_puts_on_path(self):
        self.assertEqual(PROGRAM, "dev-orchestra")
        for parts in (
            ("bin", PROGRAM),
            ("bin", PROGRAM + ".ps1"),
            ("scripts", "dev_orchestra.py"),
            ("scripts", "orchestra", "commands.py"),
        ):
            with self.subTest(path="/".join(parts)):
                self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, *parts)))
        self.assertIn("`%s --version`" % PROGRAM, self.text)
        for name in ("bin/dev-orchestra.ps1", "scripts/dev_orchestra.py", "orchestra/commands.py"):
            self.assertIn(name, self.text)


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
                own = options_of(self.known[command])
                for option in _OPTION.findall(text):
                    self.assertIn(option, own, "%s takes no %s" % (command, option))
                elsewhere = CROSS_REFERENCES.get(command, set())
                for option in _OPTION.findall(cells[2]):
                    self.assertIn(option, own | elsewhere, "%s takes no %s" % (command, option))
                    if option in elsewhere:
                        self.assertIn("triage %s" % option, cells[2])
                        self.assertIn(option, options_of(self.known["triage"]))

    def test_every_option_a_command_takes_is_in_its_rows(self):
        written: Dict[str, str] = {}
        for cells in self.rows:
            command = command_of(cells[0], self.known)[0]
            written[command] = written.get(command, "") + " " + cells[0] + " " + cells[2]
        for command, text in written.items():
            with self.subTest(command=command):
                named = set(_OPTION.findall(text))
                taken = options_of(self.known[command]) - {"-h", "--help", "--workflow", "--json"}
                self.assertEqual(taken - named - UNLISTED.get(command, set()), set())

    def test_every_command_a_host_runs_is_in_the_table(self):
        listed = [command_of(cells[0], self.known)[0] for cells in self.rows]
        twice = {command: listed.count(command) for command in listed if listed.count(command) > 1}
        # `triage --design`, `triage` and `triage --confirm` are one parser command and three steps.
        self.assertEqual(twice, {"triage": 3})
        self.assertEqual(set(listed), set(self.known) - LEFT_OUT)
        self.assertTrue(LEFT_OUT <= set(self.known), "LEFT_OUT names a command the parser lost")

    def test_every_exit_named_is_a_constant(self):
        values = set(constants().values())
        for cells in self.rows:
            with self.subTest(row=cells[0]):
                named = exits_of(cells[1])
                self.assertIn(commands.EXIT_OK, named)
                self.assertTrue(named <= values, "not an EXIT_* value: %s" % sorted(named - values))
                command = command_of(cells[0], self.known)[0]
                self.assertEqual(named, EXPECTED_EXITS[command])

    def test_every_command_has_its_expected_exits(self):
        self.assertEqual(set(EXPECTED_EXITS), set(self.known) - LEFT_OUT)

    def test_a_scope_stop_refuses_every_command_but_the_exempt_ones(self):
        for cells in self.rows:
            command = command_of(cells[0], self.known)[0]
            with self.subTest(command=command):
                named = exits_of(cells[1])
                exempt = command.split()[0] in commands.STOP_EXEMPT
                if not (exempt or command in commands.STOP_EXEMPT_ACTIONS):
                    self.assertIn(commands.EXIT_SCOPE_STOP, named)
                elif command != "jobs wait":
                    self.assertNotIn(commands.EXIT_SCOPE_STOP, named)

    def test_the_exempt_sentence_and_jobs_wait_match_the_code(self):
        text = read_skill()
        exempt = re.search(r"every command except (.+?) exits 10", " ".join(text.split()))
        self.assertIsNotNone(exempt)
        assert exempt is not None
        listed = set(re.findall(r"`([a-z ]+)`", exempt.group(1)))
        actions = set(commands.STOP_EXEMPT_ACTIONS)
        self.assertLessEqual(actions, listed)
        self.assertEqual({word.split()[0] for word in listed - actions}, set(commands.STOP_EXEMPT))
        rule = next(block for block in paragraphs(text) if block.startswith("**(d)**"))
        self.assertIn("`jobs wait`", rule)

    def test_the_status_list_is_the_triage_choices(self):
        match = re.search(r"`S` is (.+?)\.", " ".join(read_skill().split()))
        self.assertIsNotNone(match)
        assert match is not None
        listed = re.findall(r"`([a-z-]+)`", match.group(1))
        self.assertEqual(listed, [s for s in TRIAGE_STATUSES if s != "needs-triage"])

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

    def test_rules_a_to_n_are_there_in_order(self):
        places = [self.text.find("**(%s)**" % letter) for letter in "abcdefghijklmn"]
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
        self.assertIsNone(_ALLOW_RULE.search(self.text))

    def test_the_gate_rule_states_the_residual_risk(self):
        rule = next(block for block in paragraphs(self.text) if block.startswith("**(b)**"))
        tasks = ("`task confirm`", "`task accept`", "`task reject`")
        others = ("`stop clear`", "`config set`")
        for gate in ("`design approve`", "`triage --confirm`", "`accept`", *others, *tasks):
            self.assertIn(gate, rule)
        self.assertIn("verbatim", rule)
        risk = self.text[self.text.index("**(b)**") : self.text.index("**(c)**")]
        self.assertEqual(re.findall(r"^(\d)\. ", risk, re.M), ["1", "2", "3", "4"])
        self.assertIn("unsandboxed", risk)

    def test_the_humans_words_go_in_as_one_single_quoted_argument(self):
        rule = next(block for block in paragraphs(self.text) if block.startswith("**(b)**"))
        flat = " ".join(rule.split())
        for phrase in (
            "ONE single-quoted shell argument",
            "never inside double quotes",
            "In POSIX sh write each `'` in them as `'\\''`",
            "in PowerShell write each `'` as `''`",
            "--text",
        ):
            self.assertIn(phrase, flat)
        for cells in table_rows(self.text, STAGE_HEADER):
            self.assertNotIn('"', cells[0])

    def test_each_rule_says_what_it_is_for(self):
        phrases = {
            "d": ("touch nothing", "`stop clear`", "start no other session in this repository"),
            "e": ("Do not resolve the conflicts",),
            "f": ("native\nWindows", "DEV_ORCHESTRA_HOME"),
            "g": (
                "unsandboxed",
                "scrubbed environment",
                "full environment",
                "`tests.guard: false`",
                # The drive stop covers the listed files only, and says so.
                "`drive` stops with 14 before `test` for the listed files only",
                "`tests/*.py`, `sitecustomize.py`, helper scripts",
            ),
            "h": (
                "needs-investigation",
                "`accepted` needs `--note`",
                "never\naccept or reject in bulk",
                # Under level A the human confirms what the fix will be told.
                "Before `triage --confirm`, show the human every accepted finding with its note",
            ),
            "i": (
                "Run `drive` in background Bash",
                "Never loop on `jobs wait`",
                "`jobs cancel` the job `drive status` names",
                "stage's own exit",
                # The human is told of a delegated approval before the code, and holds nothing up.
                "ends with 13 after a delegated approval",
                "run `drive` again at once, without waiting for an answer",
            ),
            # What the CLI cannot see is reported; what it proposes is followed.
            "j": ("with `intervene` before the next stage", "caused a scope stop"),
            "k": ("Follow `status`'s `next`", "manual re-run", "`jobs cancel`", "human gates never are"),
            # The Overrides-instruction marker changes no prompt, and keeps the plan the human's.
            "l": (
                "Overrides-instruction:",
                "changes nothing in any prompt, and only the human may approve such a plan",
                "`design approve`",
            ),
            # The deferral is the human's, and a pre-existing triage has a reason.
            "m": ("`release defer` is a human gate", "only on the human's words", "it needs `--note`"),
            # The tasks of a Project run at once; what the guard does not let pass waits.
            "n": (
                "Make the worktree first",
                "outside the main checkout's `.claude`",
                "while a guarded run is live anywhere",
                "a fetch or a push",
                "Commit before `task accept`",
                "a commit in the main checkout",
                "until one writing command has run there",
                "pass a follow-up's id as `--workflow`",
                "by absolute path in `tests.commands`",
                "one 2.0 home",
            ),
        }
        for letter, needles in phrases.items():
            rule = next(block for block in paragraphs(self.text) if block.startswith("**(%s)**" % letter))
            flat = " ".join(rule.split())
            for needle in needles:
                with self.subTest(rule=letter, phrase=needle):
                    self.assertIn(" ".join(needle.split()), flat)

    def test_the_final_pass_is_for_the_human_to_accept(self):
        flat = " ".join(self.text.split())
        self.assertIn("read `status`: when the code final pass is `done`", flat)
        self.assertIn("ask whether to accept; else `review`", flat)
        self.assertIn("3 at the round cap: read `status`; `retest` -> `test`; `pending` -> `fix`", flat)
        self.assertIn("`done` -> ask the human whether to accept; anything else -> report to the human", flat)
        self.assertIn("Never run `review` again there", flat)
        self.assertIn("unless the round cap is reached", flat)

    def test_the_reply_language_is_the_configs_global_or_project(self):
        self.assertIn("(global or project)", " ".join(self.text.split()))
        merged = config.deep_merge({"language": {"reply": "ja"}}, {"language": {"reply": "en"}})
        self.assertEqual(config.language_settings_of(merged)["reply"], "en")
        undone = config.deep_merge({"language": {"reply": "ja"}}, {"language": {"reply": None}})
        self.assertIsNone(config.language_settings_of(undone)["reply"])

    def test_no_retired_stop_kind(self):
        """``denied`` is gone from the skill and the docs; rule (d) lists every kind recorded."""
        rule = next(block for block in paragraphs(self.text) if block.startswith("**(d)**"))
        listed = re.findall(r"`([a-z-]+)`", rule)
        for kind in home_state.STOP_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(kind, listed)
        folder = os.path.join(REPO_ROOT, "docs", "v2")
        names = sorted(name for name in os.listdir(folder) if name.endswith(".md"))
        docs = [SKILL, *(os.path.join(folder, name) for name in names)]
        for path in docs:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            with self.subTest(path=os.path.relpath(path, REPO_ROOT)):
                self.assertIsNone(re.search(r"`denied`|stop kind denied|\bdenied\b stop", text))

    def test_the_guarded_environment_is_scrubbed_and_the_unguarded_one_is_full(self):
        flat = " ".join(self.text.split())
        self.assertIn("scrubbed environment, or the full environment under `tests.guard: false`", flat)
        guarded = push_guard.guard_env({"GITHUB_TOKEN": "y", "PLAIN": "z"})
        self.assertNotIn("GITHUB_TOKEN", guarded)
        self.assertEqual(guarded["PLAIN"], "z")
        source = inspect.getsource(stages_build)
        self.assertIn("push_guard.guard_env(os.environ) if guard else dict(os.environ)", source)


if __name__ == "__main__":
    unittest.main()
