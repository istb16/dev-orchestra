"""``next_steps.propose`` row by row, and ``matches``.

That the gate lets every proposed command run is ``test_pipeline_e2e``'s.
"""

from __future__ import annotations

import unittest
from typing import Any, Dict, List, Optional

import helpers  # noqa: F401 -- puts scripts/ on the path

from orchestra import interventions, next_steps
from orchestra.next_steps import entry, matches, propose


def issued(command: str, code: Optional[int], **args: Any) -> Dict[str, Any]:
    return {"command": command, "args": args, "exit": code, "job": None}


def view(**sections: Any) -> Dict[str, Any]:
    found: Dict[str, Any] = {
        "questions": {"open": []},
        "design_review": {"final_pass": None, "unsettled": [], "accepted": []},
        "code_review": {"final_pass": None, "unsettled": [], "accepted": []},
        "whole_change_owed": False,
    }
    for key, value in sections.items():
        if isinstance(value, dict) and isinstance(found.get(key), dict):
            found[key] = {**found[key], **value}
        else:
            found[key] = value
    return found


def names(allowed: List[Dict[str, Any]]) -> List[str]:
    return [item["command"] for item in allowed]


class TestTheTable(unittest.TestCase):
    """One test per row of the table."""

    def test_a_round_the_tree_already_had_is_not_proposed(self):
        """The steps after that round stand in its place, whatever would have asked for another."""
        interrupted = {"command": "review", "args": {}}
        for command, code in (("test", 0), ("review", 2), ("stop clear", 0)):
            with self.subTest(command=command):
                found = view(round_done=True, interrupted=interrupted)
                self.assertEqual(propose(found, issued(command, code)), [entry("accept", gate=True)])
                found = view(round_done=True, interrupted=interrupted, code_review={"accepted": ["F1"]})
                self.assertEqual(propose(found, issued(command, code)), [entry("fix")])
                found = view(interrupted=interrupted)
                self.assertEqual(propose(found, issued(command, code)), [entry("review")])

    def test_findings_not_triaged_come_before_the_next_round(self):
        found = view(code_review={"unsettled": ["F1"]})
        self.assertEqual(propose(found, issued("test", 0)), [entry("triage", ids=["F1"])])

    def test_after_start(self):
        self.assertEqual(
            names(propose(view(), issued("start", 0))), ["questions ask", "questions record", "design"]
        )
        owed = view(questions={"round_owed": True})
        self.assertEqual(names(propose(owed, issued("start", 0))), ["questions ask", "questions record"])

    def test_questions_asked_something(self):
        for command in ("questions ask", "questions record", "questions answer"):
            found = propose(view(questions={"open": ["Q1", "Q2"]}), issued(command, 6))
            self.assertEqual(
                found,
                [entry("questions answer", gate=True, ids=["Q1", "Q2"]), entry("questions record")],
            )

    def test_questions_done(self):
        for command in ("questions ask", "questions record", "questions answer"):
            self.assertEqual(propose(view(), issued(command, 0)), [entry("design")])
            owed = view(questions={"round_owed": True})
            self.assertEqual(propose(owed, issued(command, 0)), [entry("questions ask")])

    def test_after_design(self):
        self.assertEqual(propose(view(), issued("design", 0)), [entry("design review")])
        done = view(design_review={"final_pass": "done"})
        gate = entry("design approve", gate=True)
        self.assertEqual(propose(done, issued("design", 0)), [entry("design review"), gate])
        closed = view(design_review={"final_pass": "done", "no_round": True})
        self.assertEqual(propose(closed, issued("design", 0)), [gate])
        closed["delegation"] = {"offer": True}
        self.assertEqual(propose(closed, issued("design", 0)), [entry("design delegate")])
        closed = view(design_review={"no_round": True, "round_stands": True})
        self.assertEqual(propose(closed, issued("design", 0)), [gate, entry("design")])
        closed = view(design_review={"no_round": True})
        self.assertEqual(propose(closed, issued("design", 0)), [entry("design")])
        skip = {"state": "skipped", "reason": "why"}
        found = propose(view(design_review={"no_round": True, "skip": skip}), issued("design", 0))
        self.assertEqual(names(found), ["design approve", "design"])

    def test_after_design_review_and_its_triage(self):
        for command in ("design review", "triage --design"):
            unsettled = view(design_review={"unsettled": ["F1"]})
            self.assertEqual(propose(unsettled, issued(command, 0)), [entry("triage --design", ids=["F1"])])
            accepted = view(design_review={"accepted": ["F2"]})
            self.assertEqual(propose(accepted, issued(command, 0)), [entry("design")])
            self.assertEqual(
                propose(view(), issued(command, 0)), [entry("design approve", gate=True), entry("design")]
            )

    def test_after_design_approve(self):
        self.assertEqual(propose(view(), issued("design approve", 0)), [entry("implement")])
        self.assertEqual(propose(view(written=True), issued("design approve", 0)), [entry("test")])
        # ``gates.level: A``: the fix that was waiting, or the human's yes it still wants.
        due = view(written=True, fix_due=True)
        self.assertEqual(propose(due, issued("design approve", 0)), [entry("fix")])
        unconfirmed = view(written=True, fix_due=True, triage_unconfirmed=True)
        gate = [entry("triage --confirm", gate=True)]
        self.assertEqual(propose(unconfirmed, issued("design approve", 0)), gate)

    def test_any_exit_5(self):
        for command in ("implement", "test", "review"):
            self.assertEqual(propose(view(), issued(command, 5)), [entry("design approve", gate=True)])

    def test_a_review_owed_comes_before_the_approval(self):
        self.assertEqual(propose({"review_owed": True}, issued("implement", 5)), [entry("design review")])
        for state, expected in (("owed", [entry("design review")]), ("skipped", [])):
            skip = {"skip": {"state": state, "reason": "why"}}
            self.assertEqual(propose({"design_review": skip}, issued("cast set", 0)), expected, state)

    def test_a_plan_that_is_fixed_is_not_designed_again(self):
        gate = [entry("design approve", gate=True)]
        owed = {"skip": {"state": "owed", "reason": "why"}}
        for command in ("design review", "triage --design"):
            for ids in ([], ["F2"]):
                found = view(plan_fixed=True, design_review={"accepted": ids, **owed})
                self.assertEqual(propose(found, issued(command, 0)), gate)
        found = view(plan_fixed=True, design_review=owed)
        self.assertEqual(propose(found, issued("questions answer", 0)), [entry("design review")])
        found = view(plan_fixed=True, design_review={"skip": {"state": "skipped", "reason": "why"}})
        self.assertEqual(names(propose(found, issued("questions answer", 0))), ["design approve"])

    def test_an_answer_given_once_code_is_written(self):
        gate = entry("design approve", gate=True)
        closed = {"no_round": True}
        for sections, expected in (
            ({}, entry("design review")),
            ({"design_review": closed}, entry("test")),
            ({"design_review": closed, "units_left": ["beta"]}, None),
            ({"design_review": {**closed, "final_pass": "done"}}, gate),
            ({"design_review": {**closed, "round_stands": True}}, gate),
            ({"approval": {"state": "approved"}}, entry("implement")),
            ({"approval": {"state": "approved"}, "written": True}, entry("test")),
        ):
            with self.subTest(sections=sections):
                found = view(plan_fixed=True, **sections)
                wanted = [] if expected is None else [expected]
                self.assertEqual(propose(found, issued("questions answer", 0)), wanted)

    def test_implement(self):
        self.assertEqual(propose(view(), issued("implement", 0)), [entry("test")])
        self.assertEqual(propose(view(), issued("implement", 7)), [entry("implement", **{"continue": True})])

    def test_fix(self):
        self.assertEqual(propose(view(), issued("fix", 0)), [entry("test")])

    def test_after_test(self):
        self.assertEqual(propose(view(), issued("test", 0)), [entry("review")])
        done = view(code_review={"final_pass": "done"})
        self.assertEqual(propose(done, issued("test", 0)), [entry("review"), entry("accept", gate=True)])
        capped = view(code_review={"final_pass": "done", "no_round": True})
        self.assertEqual(propose(capped, issued("test", 0)), [entry("accept", gate=True)])

    def test_after_review_and_triage(self):
        for command in ("review", "triage"):
            unsettled = view(code_review={"unsettled": ["F1", "F2"]})
            self.assertEqual(propose(unsettled, issued(command, 0)), [entry("triage", ids=["F1", "F2"])])
            accepted = view(code_review={"accepted": ["F3"]})
            self.assertEqual(propose(accepted, issued(command, 0)), [entry("fix")])
            owed = view(whole_change_owed=True)
            self.assertEqual(propose(owed, issued(command, 0)), [entry("review")])
            self.assertEqual(propose(view(), issued(command, 0)), [entry("accept", gate=True)])

    def test_review_at_its_round_cap(self):
        for final, expected in (
            ("retest", [entry("test")]),
            ("pending", [entry("fix")]),
            ("done", [entry("accept", gate=True)]),
        ):
            found = propose(view(code_review={"final_pass": final}), issued("review", 3))
            self.assertEqual(found, expected, final)

    def test_a_fix_waits_for_the_triage_to_be_confirmed(self):
        """``gates.level: A``: the human's yes stands where the ``fix`` would."""
        gate = [entry("triage --confirm", gate=True)]
        wanted = view(triage_unconfirmed=True, code_review={"accepted": ["F3"], "final_pass": "pending"})
        for command, code in (("review", 0), ("triage", 0), ("review", 3), ("fix", 5)):
            with self.subTest(command=command, code=code):
                self.assertEqual(propose(wanted, issued(command, code)), gate)
        unsettled = view(triage_unconfirmed=True, code_review={"accepted": ["F3"], "unsettled": ["F4"]})
        self.assertEqual(propose(unsettled, issued("triage", 0)), [entry("triage", ids=["F4"])])
        self.assertEqual(propose(view(), issued("triage --confirm", 0)), [entry("fix")])
        # An exit 5 for another reason asks for the approval, as it did.
        self.assertEqual(propose({}, issued("fix", 5)), [entry("design approve", gate=True)])
        self.assertEqual(propose(wanted, issued("implement", 5)), [entry("design approve", gate=True)])

    def test_review_at_its_round_cap_with_no_known_final_pass(self):
        for final in (None, "unheard-of"):
            found = propose(view(code_review={"final_pass": final}), issued("review", 3))
            self.assertEqual(found, [], final)

    def test_exit_6_and_7_outside_their_rows(self):
        for command in ("design", "implement", "test", "review"):
            self.assertEqual(propose(view(questions={"open": ["Q1"]}), issued(command, 6)), [], command)
        for command in ("design", "test", "review", "fix"):
            self.assertEqual(propose(view(), issued(command, 7)), [], command)

    def test_stop_clear_proposes_what_the_stop_interrupted(self):
        interrupted = view(interrupted={"command": "implement", "args": {"unit": "A"}})
        self.assertEqual(propose(interrupted, issued("stop clear", 0)), [entry("implement", unit="A")])
        self.assertEqual(propose(view(), issued("stop clear", 0)), [])

    def test_accept(self):
        self.assertEqual(propose(view(), issued("accept", 0)), [])

    def test_a_projects_task_ends_with_task_accept(self):
        gate = entry("task accept", gate=True)
        self.assertEqual(propose(view(project_task=True), issued("review", 0)), [gate])
        done = view(project_task=True, code_review={"final_pass": "done"})
        self.assertEqual(propose(done, issued("test", 0)), [entry("review"), gate])
        self.assertEqual(propose(done, issued("review", 3)), [gate])
        self.assertEqual(propose(done, issued("task accept", 0)), [])

    def test_failure_budget_and_crash_propose_nothing(self):
        for command in ("design", "implement", "test", "review", "fix"):
            self.assertEqual(propose(view(), issued(command, 1)), [])
            self.assertEqual(propose(view(), issued(command, None)), [])
        self.assertEqual(propose(view(code_review={"final_pass": "done"}), issued("design review", 3)), [])
        self.assertEqual(propose(view(), issued("test", 3)), [])

    def test_any_exit_10(self):
        for command in ("implement", "test", "design", "jobs cancel"):
            self.assertEqual(propose(view(), issued(command, 10)), [entry("stop clear", gate=True)])

    def test_a_detached_foreground_proposes_nothing(self):
        self.assertEqual(propose(view(), {"command": "review", "args": {}, "exit": None, "job": "j1"}), [])

    def test_a_refusal_proposes_the_refused_command(self):
        """Exit 2 has no row: a refused stage worker proposes its command again."""
        self.assertEqual(propose(view(), issued("implement", 2, unit="A")), [entry("implement", unit="A")])

    def test_every_gate_entry_names_a_gate_command(self):
        """Every entry marked ``gate`` is a gate-class command."""
        views = [
            view(),
            view(questions={"open": ["Q1"]}),
            view(design_review={"final_pass": "done"}),
            view(code_review={"final_pass": "done"}),
            view(code_review={"accepted": ["F1"], "final_pass": "pending"}, triage_unconfirmed=True),
        ]
        for command in interventions.CLASSES:
            for code in (0, 1, 2, 3, 5, 6, 7, 10, None):
                for found_view in views:
                    for item in propose(found_view, issued(command, code)):
                        self.assertIn(item["command"], interventions.CLASSES)
                        if item.get("gate"):
                            self.assertEqual(interventions.command_class(item["command"]), interventions.GATE)


class TestMatches(unittest.TestCase):
    def test_an_id_subset_matches(self):
        allowed = [entry("triage", ids=["F1", "F2"])]
        self.assertTrue(matches(allowed, interventions.Invocation("triage", {"ids": ["F2"]})))
        self.assertTrue(matches(allowed, interventions.Invocation("triage", {"ids": ["F1", "F2"]})))

    def test_an_id_outside_does_not(self):
        allowed = [entry("triage", ids=["F1", "F2"])]
        self.assertFalse(matches(allowed, interventions.Invocation("triage", {"ids": ["F3"]})))

    def test_an_implement_unit_mismatch_does_not(self):
        self.assertFalse(
            matches([entry("implement", unit="A")], interventions.Invocation("implement", {"unit": "B"}))
        )
        self.assertFalse(
            matches([entry("implement", **{"continue": True})], interventions.Invocation("implement", {}))
        )
        self.assertTrue(matches([entry("implement")], interventions.Invocation("implement", {})))

    def test_an_entry_that_names_no_list_allows_any(self):
        self.assertTrue(matches([entry("triage")], interventions.Invocation("triage", {"ids": ["F9"]})))

    def test_a_scalar_key_the_entry_lacks_does_not(self):
        self.assertFalse(matches([entry("implement")], interventions.Invocation("implement", {"unit": "A"})))

    def test_other_names_do_not(self):
        self.assertFalse(matches([entry("review")], interventions.Invocation("test", {})))
        self.assertFalse(matches([], interventions.Invocation("test", {})))

    def test_note_and_detach_are_ignored(self):
        found = interventions.invocation(
            "design review",
            {"note": "hello", "detach": True},
            ["design", "review", "--detach", "--note", "hello"],
        )
        self.assertEqual(dict(found.args), {})
        self.assertTrue(found.detached)
        self.assertTrue(matches([entry("design review")], found))
        approve = interventions.invocation("questions answer", {"ids": ["Q1"], "note": "x"}, ["--note", "x"])
        self.assertEqual(dict(approve.args), {"ids": ["Q1"]})
        self.assertTrue(matches([entry("questions answer", gate=True, ids=["Q1", "Q2"])], approve))

    def test_design_detach_is_detected_as_detached(self):
        found = interventions.invocation("design", {"design_detach": True}, ["design", "--detach"])
        self.assertTrue(found.detached)
        self.assertFalse(interventions.invocation("design", {"design_detach": False}, ["design"]).detached)

    def test_the_exit_constants_are_the_cli_s(self):
        from orchestra import stage_gate

        self.assertEqual(next_steps.EXIT_REFUSED, stage_gate.EXIT_REFUSED)
        self.assertEqual(next_steps.EXIT_SCOPE_STOP, stage_gate.EXIT_SCOPE_STOP)


if __name__ == "__main__":
    unittest.main()
