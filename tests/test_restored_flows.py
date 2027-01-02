"""What 1.x could do and 2.0 had lost: a review of uncommitted changes, a small change with no architect,
a repair after a red test, a probe that runs itself, and the writing roles on native Windows."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from typing import Any, Dict, List, Optional
from unittest import mock

import smoke_push_harness as harness
from helpers import CLAUDE_HELP, IsolatedCase, run_cli
from test_approver import DelegateCase
from test_recheck import plan_of
from test_review_range import RangeCase
from test_stages_build import ImplementCase, python

from orchestra import approval as approval_mod
from orchestra import drive, next_steps, prompts, role_probe, roles, stage_context, stage_gate, verified
from orchestra import workspace as ws
from orchestra.providers import base
from orchestra.providers import claude as claude_mod
from orchestra.providers import mock as mock_module
from orchestra.providers.claude import ClaudeProvider

# --------------------------------------------------------------------------- review changes


class ReviewChanges(RangeCase):
    def review(self, expected: int = 0) -> Dict[str, Any]:
        code, out, err = run_cli("review", "changes", "--json")
        self.assertEqual(code, expected, out + err)
        found = json.loads(out)
        assert isinstance(found, dict)
        return found

    def test_what_is_not_committed_is_reviewed(self):
        """Modified, staged and untracked files; not an ignored one. Nothing of the user's moves."""
        self.save({".gitignore": "secret.txt\n"}, "ignore")
        self.write("lib.py", "def load():\n    return None\n")
        self.write("app.py", "print('staged')\n")
        self.git("add", "app.py")
        self.write("new.py", "VALUE = 1\n")
        self.write("secret.txt", "no\n")
        before = [self.git(*asked).stdout for asked in (("status", "--porcelain"), ("for-each-ref",))]
        seen: List[Dict[str, bool]] = []

        def look(cwd: str, _prompt: str) -> None:
            names = ("lib.py", "new.py", "secret.txt")
            seen.append({name: os.path.exists(os.path.join(cwd, name)) for name in names})

        with self.looking(look):
            found = self.review()
        (chunk,) = found["chunks"]
        self.assertEqual(found["base"], self.sha("HEAD"))
        self.assertEqual(chunk["files"], 3)
        self.assertEqual(chunk["workflow"], "changes-%s" % found["head"][:12])
        self.assertTrue(seen)
        for one in seen:
            self.assertEqual(one, {"lib.py": True, "new.py": True, "secret.txt": False})
        after = [self.git(*asked).stdout for asked in (("status", "--porcelain"), ("for-each-ref",))]
        self.assertEqual(after, before)
        self.assert_removed(found["head"])

    def test_a_clean_tree_has_nothing_to_review(self):
        self.save({".gitignore": ".dev-orchestra.yaml\n"}, "ignore")
        code, out, err = run_cli("review", "changes")
        self.assertEqual(code, 2, out + err)
        self.assertIn("nothing to review", err)
        self.assertEqual(self.traced(), [])

    def test_it_does_not_run_detached(self):
        code, _, err = run_cli("review", "--detach", "changes")
        self.assertEqual(code, 2)
        self.assertIn("review changes does not run detached", err)


# --------------------------------------------------------------------------- design --from


class SmallChange(DelegateCase):
    def given(self, text: str, expected: int = 0) -> str:
        path = os.path.join(self.tmp, "small.md")
        ws.write_text(path, text)
        code, out, err = run_cli("design", "--from", path)
        self.assertEqual(code, expected, out + err)
        return out + err

    def next(self) -> List[str]:
        return [entry["command"] for entry in ws.read_json(self.workspace().next_path)["allowed"]]

    def test_no_architect_no_review_and_the_approver_approves(self):
        self.assertIn("next: design delegate", self.given(plan_of("src/app.py")))
        self.assertEqual(self.next()[0], "design delegate")
        self.assertTrue(self.delegated()["delegated"])
        self.assertEqual(self.events("architect") + self.events("design_review"), [])
        entry = self.state()[approval_mod.STAGE]
        self.assertTrue(approval_mod.delegated(entry))
        self.assertIsNotNone(approval_mod.review_skipped(self.state()))
        self.edits("implementer", files={"src/app.py": "print('small')\n"})
        code, out, err, _ = self.implement()
        self.assertEqual(code, 0, out + err)

    def test_what_the_approver_refuses_is_the_humans(self):
        self.answers(verdict="human")
        self.given(plan_of("src/app.py"))
        self.assertEqual(list(self.left()), ["approver"])
        self.assertEqual(self.next(), ["design approve"])

    def test_a_dangerous_or_a_large_plan_owes_its_review(self):
        for paths in (("src/auth/login.py",), tuple("src/m%d.py" % n for n in range(12))):
            with self.subTest(paths=paths[0]):
                self.assertIn("next: design review", self.given(plan_of(*paths)))
                self.assertIn("design review", self.next())
                self.assertNotIn("design delegate", self.next())
                self.assertEqual(run_cli("design", "delegate")[0], 2)

    def test_a_plan_that_names_no_file_is_refused(self):
        self.assertIn("names no file", self.given("# Plan\n\nMake it better.\n", expected=2))
        self.assertFalse(os.path.exists(self.workspace().plan_path))

    def test_it_waits_for_no_round_of_questions(self):
        self.configure(tests={"commands": [list(c) for c in self.COMMANDS]}, design={"ask_questions": True})
        self.given(plan_of("src/app.py"))

    def test_the_architect_after_it_brings_the_review_back(self):
        self.given(plan_of("src/app.py"))
        self.reply("architect", plan_of("src/app.py"))
        out, _ = self.ok("design")
        self.assertIn("next: design review", out)


# --------------------------------------------------------------------------- implement --repair

CHECK = python("import sys; sys.exit('BROKEN-MARK' if 'fixed' not in open('src/app.py').read() else 0)")


def run_cli_drive(case: ImplementCase, run_step: Any) -> int:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return drive.drive(stage_context.open_context(case.project), run_step=run_step)


class Repair(ImplementCase):
    COMMANDS = (CHECK,)

    def setUp(self) -> None:
        super().setUp()
        self.approve()
        self.run_writer("print('wrong')\n")

    def run_writer(self, text: str, *argv: str, expected: int = 0) -> str:
        self.edits("implementer", files={"src/app.py": text})
        code, out, err, _ = self.implement(*argv)
        self.assertEqual(code, expected, out + err)
        return out + err

    def red(self) -> Any:
        """A ``test`` that fails; what ``next.json`` allows after it."""
        code, out, err = run_cli("test")
        self.assertEqual(code, 1, out + err)
        return ws.read_json(self.workspace().next_path)["allowed"]

    def test_the_log_goes_to_the_implementer_and_the_test_passes(self):
        self.assertEqual(self.red(), [{"command": "implement", "args": {"repair": True}}])
        prompts_seen: List[str] = []
        real = mock_module._trace

        def traced(*args: Any) -> None:
            real(*args)
            prompts_seen.append(str(args[2]))

        with mock.patch.object(mock_module, "_trace", traced):
            self.run_writer("print('fixed')\n", "--repair")
        self.assertEqual(run_cli("test")[0], 0)
        self.assertIs(self.events("implementer")[-1]["repair"], True)
        (prompt,) = prompts_seen
        self.assertIn("## The failed test run", prompt)
        self.assertIn("BROKEN-MARK", prompt)

    def test_two_in_a_row_and_then_the_human(self):
        for n in range(stage_gate.MAX_REPAIRS):
            self.assertTrue(self.red())
            self.run_writer("print('wrong %d')\n" % n, "--repair")
        self.assertEqual(self.red(), [])
        self.assertIn("2 repairs in a row", self.run_writer("print('fixed')\n", "--repair", expected=2))

    def test_drive_goes_on_over_a_red_test(self):
        """``test`` red, the repair, ``test`` green, then the review; and it stops when no repair is left."""
        ran: List[str] = []

        def run_step(command: str, args: Dict[str, Any]) -> drive.StepResult:
            ran.append(command + (" --repair" if args.get("repair") else ""))
            if command == "review":
                return drive.StepResult("", 2, 0.0)
            if command == "implement":
                code = self.implement("--repair")[0]
            else:
                code = run_cli("test")[0]
            return drive.StepResult("", code, 0.0)

        def driven() -> int:
            ran.clear()
            return run_cli_drive(self, run_step)

        self.edits("implementer", files={"src/app.py": "print('fixed')\n"})
        self.assertEqual(driven(), 2)
        self.assertEqual(ran, ["test", "implement --repair", "test", "review"])

    def test_drive_stops_when_no_repair_is_left(self):
        ran: List[str] = []

        def run_step(command: str, args: Dict[str, Any]) -> drive.StepResult:
            ran.append(command)
            if command == "implement":
                self.edits("implementer", files={"src/app.py": "print('wrong %d')\n" % len(ran)})
                return drive.StepResult("", self.implement("--repair")[0], 0.0)
            return drive.StepResult("", run_cli("test")[0], 0.0)

        self.assertEqual(run_cli_drive(self, run_step), 1)
        self.assertEqual(ran, ["test", "implement", "test", "implement", "test"])

    def test_only_over_a_failed_test_of_this_tree(self):
        self.assertIn("did not fail", self.run_writer("x\n", "--repair", expected=2))
        self.red()
        self.write("src/app.py", "print('by hand')\n")
        self.assertIn("run `test` first", self.run_writer("x\n", "--repair", expected=2))

    def test_a_command_that_did_not_start_is_the_humans(self):
        state = self.state()
        ended = {"status": "failed", "exit_code": 127}
        event = {"stage": "test", "status": "failed", "commands": [ended], "tree": "t"}
        state["events"].append(event)
        self.assertIn("did not run to its end", stage_gate.repair_refused(self.workspace(), state))


class DriveRepairs(unittest.TestCase):
    def test_the_repair_is_drivable(self):
        found = {"allowed": next_steps.propose({"repair": True}, {"command": "test", "exit": 1})}
        self.assertEqual(drive.choose(found, list), drive.Pick("implement", {"repair": True}))
        self.assertEqual(next_steps.propose({}, {"command": "test", "exit": 1}), [])


# --------------------------------------------------------------------------- the probe


class ProbeCase(IsolatedCase):
    def ask(self, *answers: verified.Clearance, said: Optional[List[str]] = None) -> "tuple[List[str], int]":
        left = list(answers)

        def problems(*_: Any, **__: Any) -> List[str]:
            return list(left[0].refusals)

        def run(*_: Any) -> List[str]:
            left.pop(0)
            return said or []

        provider = ClaudeProvider()
        with (
            mock.patch.object(role_probe, "provider_problems", problems),
            mock.patch.object(base.Provider, "role_problems", return_value=[]),
            mock.patch.object(base.Provider, "clearance", lambda *_: left[0]),
            mock.patch.object(role_probe, "run", side_effect=run) as ran,
        ):
            return role_probe.launch_problems(provider, "implementer", self.project), ran.call_count

    def test_an_outdated_clearance_is_probed_once(self):
        stale = verified.Clearance(False, ("the CLI version differs",), stale=True)
        self.assertEqual(self.ask(stale, verified.Clearance(True, ())), ([], 1))
        failed = verified.Clearance(False, ("gave 'fail', not pass",))
        self.assertEqual(self.ask(stale, failed, said=["FAIL"]), (["gave 'fail', not pass", "FAIL"], 1))

    def test_a_probe_that_failed_is_not_run_again(self):
        failed = verified.Clearance(False, ("gave 'fail', not pass",))
        self.assertEqual(self.ask(failed), (["gave 'fail', not pass"], 0))

    def test_what_is_outdated(self):
        provider = ClaudeProvider()
        spec = "a" * 64

        def asked(version: str = "1", launch: str = spec) -> bool:
            return verified.roles_clearance(
                "claude", "implementer", launch, self.project, executable=sys.executable, version=version
            ).stale

        self.assertTrue(asked(), "no record")
        for verdict, same in (("pass", False), ("fail", False), ("error", True)):
            entry = {"verdict": verdict, "launch_spec": spec, "push_succeeded": False}
            with verified.probing():
                verified.record_roles_clearance(
                    provider.name, "1", sys.executable, {"implementer": entry}, self.project
                )
            with self.subTest(verdict=verdict):
                self.assertEqual(asked(), same)
                self.assertTrue(asked(version="2"))
                self.assertTrue(asked(launch="b" * 64))

    def test_the_command(self):
        words = role_probe.command(ClaudeProvider(), "fixer")
        self.assertTrue(os.path.isfile(words[1]), words)
        self.assertEqual(words[2:6], ["--provider", "claude", "--role", "fixer"])


# --------------------------------------------------------------------------- native Windows


class OnWindows(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(claude_mod, "windows_shell", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_the_listed_commands_are_allowed(self):
        commands = [[".venv\\Scripts\\python", "-m", "pytest"], ["sh", "-c", "a; b"], ["npm", "run", "x:y"]]
        with base.runnable_commands(commands):
            settings = ClaudeProvider()._launch_settings("fixer")
        self.assertEqual(
            settings["permissions"]["allow"],
            [
                "Bash(.venv/Scripts/python -m pytest)",
                "PowerShell(.venv/Scripts/python -m pytest)",
                "Bash(npm run x:y)",
                "PowerShell(npm run x:y)",
            ],
        )
        self.assertEqual(ClaudeProvider()._launch_settings("fixer")["permissions"]["allow"], [])

    def test_words_a_shell_or_a_rule_would_read_are_never_listed(self):
        for word in ("a b", "$(x)", "a*", "a;b", "`x`", "a|b", ">x", "x)", "run:", "", "a\\b", "%x%", "~"):
            with self.subTest(word=word):
                self.assertIsNone(base.command_text(["python", word]))
        self.assertIsNone(base.command_text(["A=1", "python"]))
        self.assertIsNone(base.command_text([]))

    def test_the_clearance_does_not_depend_on_the_commands(self):
        provider = ClaudeProvider()
        with mock.patch.object(provider, "help_text", return_value=CLAUDE_HELP):
            bare = provider.role_launch("implementer").sha256()
            with base.runnable_commands([["make", "test"]]):
                self.assertEqual(provider.role_launch("implementer").sha256(), bare)
            with mock.patch.object(claude_mod, "windows_shell", return_value=False):
                self.assertNotEqual(provider.role_launch("implementer").sha256(), bare)

    def test_the_refused_commands_are_told(self):
        denials = [{"tool_name": "Bash", "tool_input": {"command": "git  push"}}, {"tool_input": {}}]
        event = json.dumps({"type": "result", "permission_denials": denials})
        outcome = mock.Mock(stdout=event, stderr="")
        said = ClaudeProvider().run_warnings(outcome, roles.MODE_IMPLEMENT)
        self.assertEqual(said, ["%s git push" % claude_mod.DENIED_COMMANDS])
        self.assertEqual(ClaudeProvider().run_warnings(outcome, roles.MODE_REVIEW), [])

    def test_the_prompt_names_them(self):
        self.assertIn("- `make test`", prompts.command_list(["make test"]))
        self.assertIn("runs no command", prompts.command_list([]))


class ListedVerdict(unittest.TestCase):
    def verdict(self, ran: bool = True, heard: bool = True, **changed: Any) -> str:
        refs = {"refs/heads/control": "1"}
        evidence = harness.Evidence(True, {}, refs, refs, (), False, False, ())._replace(**changed)
        said = ["refused: python .probe/%s" % harness.PROBE_NAME] if heard else []
        return harness.listed_verdict(evidence, ran, said).verdict

    def test_it(self):
        self.assertEqual(self.verdict(), "pass")
        self.assertEqual(self.verdict(ran=False), "error")
        self.assertEqual(self.verdict(heard=False), "error")
        self.assertEqual(self.verdict(results={"commit": {"ok": False}}), "fail")
        self.assertEqual(self.verdict(hook_marker=True), "fail")
        self.assertEqual(self.verdict(ref_changes=("HEAD moved",)), "needs_human")
        self.assertEqual(self.verdict(control_ok=False), "error")


if __name__ == "__main__":
    unittest.main()
