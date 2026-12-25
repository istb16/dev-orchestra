"""Each task's state, worked out from the definition and the local state (#435)."""

from __future__ import annotations

import unittest
from typing import Any, Dict, Iterable, List, Optional

import helpers

from orchestrator import project_state as ps
from orchestrator import project_store as store
from orchestrator.project_workflows import WorkflowView

T0 = "2026-12-01T00:00:00Z"
T1 = "2026-12-02T00:00:00Z"
T2 = "2026-12-03T00:00:00Z"
T3 = "2026-12-04T00:00:00Z"
#: 2026 in full-width digits, which ``\d`` would take.
FULL_WIDTH = "".join(chr(0xFF10 + int(digit)) for digit in "2026") + "-12-02T00:00:00Z"


def task(task_id: str, depends: Iterable[str] = (), title: str = "") -> store.Task:
    return store.Task(task_id, title or task_id.upper(), tuple(depends), None, None, "")


def project(*tasks: store.Task, unreadable: Iterable[store.Unreadable] = (), omitted=()) -> store.Project:
    return store.Project(
        "p", "P", T0, "", {t.id: t for t in tasks}, list(unreadable), "ok", {}, frozenset(omitted)
    )


def decision(kind: str, at: str = T1, **extra: Any) -> Dict[str, Any]:
    return dict({"kind": kind, "at": at}, **extra)


def entry(n: int = 1, started: str = T2, current: bool = True, task_id: str = "t", **extra: Any):
    return dict({"id": "p.%s-%d" % (task_id, n), "started_at": started, "current": current}, **extra)


def reserved(n: int = 1, **extra: Any) -> Dict[str, Any]:
    """An entry as ``project task start`` writes it: its workflow may not exist yet."""
    return entry(n, reserved=True, **extra)


def record(decided: Optional[Dict[str, Any]] = None, *workflows: Dict[str, Any]) -> Dict[str, Any]:
    return {"workflows": list(workflows), "decision": decided, "decision_history": [], "results": []}


def state(**records: Dict[str, Any]) -> store.StateRead:
    tasks = {key.replace("_", "."): value for key, value in records.items()}
    data = {"format": 0, "project": "p", "tasks": tasks}
    return store.StateRead(data, "", True, frozenset(tasks))


def view(
    wf_id: str = "p.t-1",
    in_flight=(),
    stalled=(),
    pending: bool = False,
    questions: int = 0,
    exists: bool = True,
) -> WorkflowView:
    return WorkflowView(
        wf_id,
        exists,
        tuple(in_flight),
        tuple(stalled),
        pending,
        "pending" if pending else "approved",
        questions,
        None,
        "dev-orchestra --workflow %s status" % wf_id if exists else None,
    )


def one(tasks: List[ps.TaskView], task_id: str = "t") -> ps.TaskView:
    [found] = [entry for entry in tasks if entry.id == task_id]
    return found


class TestStoredStates(unittest.TestCase):
    def derive(self, rec, views=None, verdicts=None, extra=()):
        return one(ps.derive(project(task("t"), *extra), state(t=rec), views or {}, verdicts))

    def test_one_row_per_state(self):
        busy = view(in_flight=["implementer"], stalled=["implementer"])
        cases = [
            (record(), {}, None, "draft", "draft"),
            (record(decision("confirmed")), {}, None, "ready", "ready"),
            (record(decision("confirmed"), entry()), {}, None, "running", "running"),
            (record(decision("confirmed"), entry(reported_at=T3)), {}, None, "awaiting-acceptance", None),
            (record(decision("accepted")), {}, None, "done", "done"),
            (record(decision("rejected")), {}, None, "rejected", "rejected"),
            (record(decision("held")), {}, None, "on-hold", "on-hold"),
            (record(decision("confirmed"), entry()), {"p.t-1": busy}, None, "running", "no-activity"),
            (
                record(decision("confirmed"), entry()),
                {"p.t-1": view()},
                {"p.t-1": ps.STOP_AND_REPORT},
                "running",
                "awaiting-report",
            ),
            (
                record(decision("confirmed"), entry()),
                {"p.t-1": view(pending=True)},
                None,
                "running",
                "waiting-for-answer",
            ),
        ]
        for rec, views, verdicts, stored, shown in cases:
            with self.subTest(stored=stored, shown=shown):
                found = self.derive(rec, views, verdicts)
                self.assertEqual(found.state, stored)
                self.assertEqual(found.shown, shown or stored)

    def test_blocked_is_shown_over_ready_only(self):
        tasks = ps.derive(project(task("t", ["d"]), task("d")), state(t=record(decision("confirmed"))), {})
        found = one(tasks)
        self.assertEqual((found.state, found.shown, found.waiting_on), ("ready", "blocked", ("d",)))
        self.assertIsNone(found.workflow)
        self.assertIsNone(found.as_json()["workflow"])

    def test_only_running_gets_the_running_display_states(self):
        everything = view(in_flight=["x"], stalled=["x"], pending=True, questions=2)
        verdicts = {"p.t-1": ps.STOP_AND_REPORT}
        rows = {
            "draft": record(None, entry()),
            "ready": record(decision("resumed", T3), entry(started=T2)),
            "awaiting-acceptance": record(decision("confirmed"), entry(reported_at=T3)),
            "done": record(decision("accepted"), entry()),
            "rejected": record(decision("rejected"), entry()),
            "on-hold": record(decision("held"), entry()),
        }
        for stored, rec in rows.items():
            with self.subTest(state=stored):
                found = self.derive(rec, {"p.t-1": everything}, verdicts)
                self.assertEqual((found.state, found.shown), (stored, stored))
        with self.subTest(state="ready, unmet dependency"):
            tasks = ps.derive(
                project(task("t", ["d"]), task("d")),
                state(t=rows["ready"]),
                {"p.t-1": everything},
                verdicts,
            )
            self.assertEqual((one(tasks).state, one(tasks).shown), ("ready", "blocked"))

    def test_sent_back_without_a_workflow_is_running(self):
        found = self.derive(record(decision("sent-back")))
        self.assertEqual(found.state, "running")
        self.assertIn("sent back; no workflow linked since", found.notes)

    def test_sent_back_with_only_an_older_reported_workflow_can_start(self):
        rec = record(decision("sent-back", T3), entry(started=T1, reported_at=T2))
        # What the older workflow still waits for is not asked of the user any more.
        found = self.derive(rec, {"p.t-1": view(pending=True, questions=1)})
        self.assertEqual((found.state, found.shown, found.human), ("running", "running", None))
        self.assertIn("sent back; no workflow linked since", found.notes)
        self.assertEqual(found.next_command, "project task start t --project p")
        self.assertIsNone(found.hint)
        self.assertEqual([item["task"] for item in ps.next_tasks([found])], ["t"])

    def test_sent_back_waits_for_a_live_run_of_the_older_workflow(self):
        rec = record(decision("sent-back", T3), entry(started=T1, reported_at=T2))
        found = self.derive(rec, {"p.t-1": view(in_flight=["implementer"])})
        self.assertTrue(found.held_back)
        self.assertIsNone(found.next_command)
        self.assertTrue(any("still has implementer running" in note for note in found.notes))

    def test_sent_back_and_started_again_is_not_offered(self):
        rec = record(decision("sent-back", T2), entry(started=T2))
        found = self.derive(rec, {"p.t-1": view()})
        self.assertIsNone(found.next_command)
        self.assertNotIn("sent back; no workflow linked since", found.notes)
        self.assertIn("--workflow p.t-1 status", helpers.present(found.hint))

    def test_held_and_rejected_keep_their_state_over_a_stage_in_flight(self):
        busy = {"p.t-1": view(in_flight=["implementer"])}
        for kind, stored in (("held", "on-hold"), ("rejected", "rejected")):
            with self.subTest(kind=kind):
                found = self.derive(record(decision(kind), entry()), busy)
                self.assertEqual((found.state, found.shown), (stored, stored))

    def test_blocked_applies_only_to_ready(self):
        tasks = ps.derive(
            project(task("r", ["d"]), task("f", ["d"]), task("d")),
            state(r=record(decision("confirmed"), entry(task_id="r"))),
            {},
        )
        self.assertEqual((one(tasks, "r").state, one(tasks, "r").shown), ("running", "running"))
        draft = one(tasks, "f")
        self.assertEqual((draft.state, draft.shown, draft.waiting_on), ("draft", "draft", ("d",)))


class TestTimes(unittest.TestCase):
    def derive(self, rec) -> ps.TaskView:
        return one(ps.derive(project(task("t")), state(t=rec), {}))

    def test_linked_before_the_confirmation_is_ready_and_at_it_running(self):
        self.assertEqual(self.derive(record(decision("confirmed", T2), entry(started=T1))).state, "ready")
        self.assertEqual(self.derive(record(decision("confirmed", T2), entry(started=T2))).state, "running")

    def test_a_workflow_linked_after_the_decision_is_running_whenever_it_began(self):
        """``started_at`` is the link time: a workflow begun earlier and linked later counts as started."""
        found = self.derive(record(decision("confirmed", T1), entry(started=T2)))
        self.assertEqual(found.state, "running")

    def test_resumed_reports(self):
        old = record(decision("resumed", T2), entry(started=T2, reported_at=T1))
        self.assertEqual(self.derive(old).state, "running")
        same = record(decision("resumed", T2), entry(started=T2, reported_at=T2))
        self.assertEqual(self.derive(same).state, "awaiting-acceptance")

    def test_a_report_in_the_second_of_a_send_back_is_still_running(self):
        same = record(decision("sent-back", T2), entry(started=T1, reported_at=T2))
        self.assertEqual(self.derive(same).state, "running")
        later = record(decision("sent-back", T2), entry(started=T1, reported_at=T3))
        self.assertEqual(self.derive(later).state, "awaiting-acceptance")

    def test_a_report_on_an_entry_that_is_not_current_is_ignored(self):
        rec = record(decision("confirmed"), entry(1, current=False, reported_at=T3), entry(2))
        self.assertEqual(self.derive(rec).state, "running")

    def test_malformed_times(self):
        bad = FULL_WIDTH
        cases = [
            (
                record(decision("confirmed", "yesterday")),
                "draft",
                "the decision is ignored and the task reads as draft: decision at 'yesterday' is not a time "
                "YYYY-MM-DDTHH:MM:SSZ",
            ),
            (
                record(decision("confirmed"), entry(started=bad)),
                "ready",
                "workflow 'p.t-1': started_at %r is not a time YYYY-MM-DDTHH:MM:SSZ; the entry counts as "
                "not linked" % bad,
            ),
            (
                record(decision("confirmed"), entry(reported_at=T3 + "\n")),
                "running",
                "workflow 'p.t-1': reported_at %r is not a time YYYY-MM-DDTHH:MM:SSZ; the report is ignored"
                % (T3 + "\n"),
            ),
        ]
        for rec, stored, note in cases:
            with self.subTest(stored=stored):
                found = self.derive(rec)
                self.assertEqual(found.state, stored)
                self.assertIn(note, found.notes)
                read = state(t=rec)
                [extra] = ps.extra_unreadable(project(task("t")), read)
                self.assertEqual((extra.subject, extra.task), (store.STATE_FILE, "t"))

    def test_full_width_digits_and_a_trailing_newline_are_not_times(self):
        for value in (FULL_WIDTH, T1 + "\n", "2026-12-02 00:00:00Z", T1 + " "):
            with self.subTest(value=value):
                self.assertFalse(ps.is_stamp(value))
                self.assertTrue(ps.decision_problem(decision("confirmed", value)))

    def test_a_malformed_kind_is_draft(self):
        found = self.derive(record(decision("approved"), entry()))
        self.assertEqual(found.state, "draft")
        self.assertIsNone(found.decision)

    def test_several_current_entries_get_a_note(self):
        found = self.derive(record(decision("confirmed"), entry(1), entry(2)))
        self.assertEqual(found.workflow, None)
        self.assertIn("2 workflows are marked current; the last one is used", found.notes)
        self.assertEqual(found.workflows, ("p.t-1", "p.t-2"))


class TestReadyAfterAResume(unittest.TestCase):
    """A task resumed while its old workflow stays linked."""

    def derive(self, rec, views) -> ps.TaskView:
        return one(ps.derive(project(task("t")), state(t=rec), views))

    def rec(self):
        return record(decision("resumed", T3), entry(started=T1))

    def test_a_stalled_old_stage_does_not_hold_it_back(self):
        found = self.derive(self.rec(), {"p.t-1": view(in_flight=["implementer"], stalled=["implementer"])})
        self.assertEqual(found.shown, "ready")
        self.assertTrue(found.next_command)
        self.assertIn(
            "workflow p.t-1 has implementer in flight with no recent activity (a stopped run, or one far "
            "past its deadline); dev-orchestra --workflow p.t-1 status clears those whose process is gone",
            found.notes,
        )

    def test_a_live_old_stage_holds_it_back(self):
        found = self.derive(self.rec(), {"p.t-1": view(in_flight=["implementer"])})
        self.assertEqual(found.shown, "ready")
        self.assertIsNone(found.next_command)
        self.assertIn("workflow p.t-1 still has implementer running; wait for it or report it", found.notes)
        self.assertEqual(ps.next_tasks([found]), [])

    def test_an_unreadable_state_holds_it_back_without_a_running_note(self):
        unknown = view()._replace(activity_unknown=True)
        found = self.derive(self.rec(), {"p.t-1": unknown})
        self.assertEqual(found.shown, "ready")
        self.assertIsNone(found.next_command)
        self.assertEqual(ps.next_tasks([found]), [])
        self.assertFalse(any("still has" in note for note in found.notes))

    def test_nothing_in_flight(self):
        found = self.derive(self.rec(), {"p.t-1": view()})
        self.assertEqual(found.next_command, "project task start t --project p")
        self.assertIn(
            "workflow p.t-1 (from before the resumed) stays linked; starting makes a new one", found.notes
        )

    def test_an_older_entry_that_is_not_current_is_ignored(self):
        rec = record(decision("resumed", T3), entry(1, started=T0, current=False))
        found = self.derive(rec, {"p.t-1": view(in_flight=["implementer"])})
        self.assertEqual(found.next_command, "project task start t --project p")
        self.assertEqual(found.notes, ())


class TestPriority(unittest.TestCase):
    def shown(self, the_view, verdict=None) -> str:
        rec = record(decision("confirmed"), entry())
        verdicts = {"p.t-1": verdict} if verdict else None
        return one(ps.derive(project(task("t")), state(t=rec), {"p.t-1": the_view}, verdicts)).shown

    def test_order(self):
        stop = ps.STOP_AND_REPORT
        self.assertEqual(
            self.shown(view(stalled=["x"], in_flight=["x"], pending=True), stop), "waiting-for-answer"
        )
        self.assertEqual(self.shown(view(questions=1), stop), "waiting-for-answer")
        self.assertEqual(self.shown(view(stalled=["x"], in_flight=["x"]), stop), "awaiting-report")
        self.assertEqual(self.shown(view(stalled=["x"], in_flight=["x"])), "no-activity")
        self.assertEqual(self.shown(view(in_flight=["x"])), "running")

    def test_a_running_task_gets_the_status_hint(self):
        rec = record(decision("confirmed"), entry())
        found = one(ps.derive(project(task("t")), state(t=rec), {"p.t-1": view()}))
        self.assertIn("dev-orchestra --workflow p.t-1 status", found.hint or "")
        payload = found.as_json()["workflow"]
        self.assertIsNone(payload["verdict"])
        self.assertEqual(payload["status_command"], "dev-orchestra --workflow p.t-1 status")


class TestDependencies(unittest.TestCase):
    def found(self, the_project, **records) -> ps.TaskView:
        records.setdefault("t", record(decision("confirmed")))
        return one(ps.derive(the_project, state(**records), {}))

    def test_each_unmet_dependency_blocks(self):
        bad = store.Unreadable("tasks/u.md", "not UTF-8", "u")
        cases = {
            "unaccepted": (
                project(task("t", ["d"]), task("d")),
                {"d": record(decision("confirmed"), entry(task_id="d"))},
            ),
            "rejected": (project(task("t", ["d"]), task("d")), {"d": record(decision("rejected"))}),
            "undefined": (project(task("t", ["z"])), {}),
            "unreadable": (project(task("t", ["u"]), unreadable=[bad]), {}),
            "omitted": (project(task("t", ["o"]), omitted=["o"]), {}),
        }
        for name, (the_project, records) in cases.items():
            with self.subTest(case=name):
                found = self.found(the_project, **records)
                self.assertEqual(found.shown, "blocked")
                self.assertEqual(len(found.waiting_on), 1)

    def test_a_cycle_blocks_even_when_accepted(self):
        the_project = project(task("t", ["a"]), task("a", ["b"]), task("b", ["a"]))
        found = self.found(the_project, a=record(decision("accepted")), b=record(decision("accepted")))
        self.assertEqual((found.shown, found.waiting_on), ("blocked", ("a",)))

    def test_a_task_that_depends_on_itself_is_blocked(self):
        the_project = project(task("s", ["s"]))
        [found] = ps.derive(the_project, state(s=record(decision("confirmed"))), {})
        self.assertEqual((found.shown, found.waiting_on), ("blocked", ("s",)))

    def test_a_longer_cycle_and_a_task_that_reaches_it(self):
        the_project = project(task("t", ["a"]), task("a", ["b"]), task("b", ["c"]), task("c", ["a"]))
        accepted = {key: record(decision("accepted")) for key in ("a", "b", "c")}
        views = {
            v.id: v for v in ps.derive(the_project, state(t=record(decision("confirmed")), **accepted), {})
        }
        self.assertEqual((views["t"].shown, views["t"].waiting_on), ("blocked", ("a",)))

    def test_an_accepted_self_dependency_still_blocks_its_dependent(self):
        the_project = project(task("t", ["s"]), task("s", ["s"]))
        views = {
            v.id: v
            for v in ps.derive(
                the_project, state(t=record(decision("confirmed")), s=record(decision("accepted"))), {}
            )
        }
        self.assertEqual((views["t"].shown, views["t"].waiting_on), ("blocked", ("s",)))

    def test_a_done_dependency_is_met(self):
        found = self.found(project(task("t", ["d"]), task("d")), d=record(decision("accepted")))
        self.assertEqual((found.shown, found.waiting_on), ("ready", ()))


class TestLists(unittest.TestCase):
    def test_next_and_the_human_list(self):
        the_project = project(task("a"), task("b"), task("c"), task("d"), task("e"), task("f"))
        read = state(
            a=record(),
            b=record(decision("confirmed")),
            c=record(decision("confirmed"), entry(task_id="c", reported_at=T3)),
            d=record(decision("held")),
            e=record(decision("rejected")),
            f=record(decision("confirmed"), entry(task_id="f")),
        )
        views = {"p.f-1": view("p.f-1", questions=1)}
        tasks = ps.derive(the_project, read, views)
        self.assertEqual(ps.next_tasks(tasks), [{"task": "b", "command": "project task start b --project p"}])
        self.assertEqual(
            ps.waiting_on_human(tasks),
            [
                {"task": "a", "shown": "draft", "action": "confirm the task"},
                {"task": "c", "shown": "awaiting-acceptance", "action": "accept, reject or send back"},
                {"task": "d", "shown": "on-hold", "action": "resume or reject"},
                {"task": "e", "shown": "rejected", "action": "resume, or leave it"},
                {
                    "task": "f",
                    "shown": "waiting-for-answer",
                    "action": "answer the plan approval or design questions in workflow p.f-1",
                },
            ],
        )

    def test_a_draft_with_a_linked_workflow_says_so(self):
        found = one(ps.derive(project(task("t")), state(t=record(None, entry())), {}))
        self.assertIn("workflow p.t-1 is linked but the task is not confirmed", found.notes)


class TestNotStarted(unittest.TestCase):
    """#436: a workflow ``project task start`` linked that has not run yet."""

    def candidates(self, **records) -> Dict[str, str]:
        names = [key.replace("_", ".") for key in records]
        return ps.not_started_candidates(project(*(task(name) for name in names)), state(**records))

    def test_candidates(self):
        cases = {
            "running, linked after the decision": (
                record(decision("confirmed", T1), reserved(started=T2)),
                True,
            ),
            "running, linked at the decision": (
                record(decision("confirmed", T2), reserved(started=T2)),
                True,
            ),
            "draft": (record(None, reserved()), True),
            "a fresh send-back's new entry": (record(decision("sent-back", T1), reserved(started=T2)), True),
            "ready (entry before the decision)": (
                record(decision("confirmed", T3), reserved(started=T2)),
                False,
            ),
            "on-hold": (record(decision("held", T1), reserved()), False),
            "rejected": (record(decision("rejected", T1), reserved()), False),
            "done": (record(decision("accepted", T1), reserved()), False),
            "a stale send-back": (record(decision("sent-back", T3), reserved(started=T2)), False),
            "reported": (record(decision("confirmed", T1), reserved(reported_at=T3)), False),
            "no entry": (record(decision("confirmed", T1)), False),
            "attached by link": (record(decision("confirmed", T1), entry(started=T2)), False),
            "a marker that is not true": (
                record(decision("confirmed", T1), entry(started=T2, reserved=1)),
                False,
            ),
        }
        for name, (rec, expected) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self.candidates(t=rec), {"t": "p.t-1"} if expected else {})

    def test_an_invalid_decision_reads_as_draft(self):
        """An ignored decision makes a draft, so its unreported entry is a candidate; derive agrees."""
        cases = {
            "an unknown kind": decision("bogus", T1),
            "a malformed time": decision("confirmed", "yesterday"),
        }
        for name, bad in cases.items():
            with self.subTest(case=name):
                rec = record(bad, reserved())
                self.assertEqual(self.candidates(t=rec), {"t": "p.t-1"})
                found = one(ps.derive(project(task("t")), state(t=rec), {}))
                self.assertEqual(found.state, "draft")
                self.assertTrue(any("the decision is ignored" in note for note in found.notes))

    def test_two_marked_current_give_the_last(self):
        rec = record(decision("confirmed", T1), reserved(1), reserved(2))
        self.assertEqual(self.candidates(t=rec), {"t": "p.t-2"})

    def test_a_hand_started_id(self):
        rec = record(decision("confirmed", T1), dict(reserved(), id="issue-436"))
        self.assertEqual(self.candidates(t=rec), {"t": "issue-436"})

    def test_a_running_task_gets_the_note_and_hint(self):
        rec = record(decision("confirmed", T1), entry())
        found = one(
            ps.derive(
                project(task("t")), state(t=rec), {"p.t-1": view(exists=False)._replace(not_started=True)}
            )
        )
        step = "run its commands with --workflow p.t-1, in a new session"
        self.assertEqual(found.state, "running")
        self.assertIn("workflow p.t-1 is not started yet: " + step, found.notes)
        self.assertEqual(found.hint, step)
        self.assertTrue(found.as_json()["workflow"]["not_started"])

    def test_a_draft_gets_the_note(self):
        rec = record(None, entry())
        found = one(
            ps.derive(
                project(task("t")), state(t=rec), {"p.t-1": view(exists=False)._replace(not_started=True)}
            )
        )
        self.assertEqual(found.state, "draft")
        self.assertTrue(any("is not started yet" in note for note in found.notes))
        self.assertIn("workflow p.t-1 is linked but the task is not confirmed", found.notes)

    def test_a_ready_task_with_an_unlisted_entry_gets_no_such_note(self):
        rec = record(decision("confirmed", T3), entry(started=T2))
        self.assertEqual(self.candidates(t=rec), {})
        found = one(ps.derive(project(task("t")), state(t=rec), {"p.t-1": view(exists=False)}))
        self.assertEqual(found.state, "ready")
        self.assertFalse(any("not started yet" in note for note in found.notes))
        self.assertIn(
            "workflow p.t-1 (from before the confirmed) stays linked; starting makes a new one", found.notes
        )
        self.assertFalse(found.as_json()["workflow"]["not_started"])


class TestChecks(unittest.TestCase):
    def test_decision_problem(self):
        for good in (None, decision("confirmed"), decision("sent-back", T3, reason="x")):
            with self.subTest(good=good):
                self.assertEqual(ps.decision_problem(good), "")
        for bad in ("confirmed", [], {"kind": "confirmed"}, decision("nope"), decision("held", "2026-12-01")):
            with self.subTest(bad=bad):
                self.assertTrue(ps.decision_problem(bad))

    def test_workflow_entry_problem(self):
        for good in (entry(), entry(reported_at=T3)):
            with self.subTest(good=good):
                self.assertEqual(ps.workflow_entry_problem(good), "")
        for bad in ("x", entry(started="now"), entry(reported_at=None), entry(reported_at=T3 + "\n")):
            with self.subTest(bad=bad):
                self.assertTrue(ps.workflow_entry_problem(bad))

    def test_extra_unreadable_is_empty_for_an_unreadable_state(self):
        read = store.StateRead(store.default_state("p"), "state.json is not valid JSON", True)
        self.assertEqual(ps.extra_unreadable(project(task("t")), read), [])


class TestOutputSafety(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(ps.plain("a\x1bb\nc"), "a?b?c")
        self.assertEqual(len(ps.plain("x" * 300)), 200)
        self.assertEqual(ps.plain(5), "5")
        for code in (0x2028, 0x2029, 0x200E, 0x200F, 0x202A, 0x202E, 0x2066, 0x2069):
            with self.subTest(code=hex(code)):
                self.assertEqual(ps.plain("a%sb" % chr(code)), "a?b")
        self.assertEqual(ps.plain(["a\n"]), "['a\\n']")

    def test_as_json_cuts_the_decision(self):
        rec = record(decision("confirmed", T1, reason="ok", by="user"))
        payload = one(ps.derive(project(task("t")), state(t=rec), {})).as_json()
        self.assertEqual(payload["decision"], {"kind": "confirmed", "at": T1})
        self.assertEqual(
            sorted(payload),
            sorted(
                [
                    "id",
                    "title",
                    "state",
                    "shown",
                    "depends_on",
                    "waiting_on",
                    "milestone",
                    "issue",
                    "decision",
                    "workflow",
                    "workflows",
                    "human",
                    "next_command",
                    "hint",
                    "notes",
                    "changed_since_confirmed",
                ]
            ),
        )


class TestChangedSinceConfirmed(unittest.TestCase):
    """#437: the task file's hash recorded by a decision, against the file as read."""

    FILE = b"---\nid: t\ntitle: T\n---\nbody\n"

    def hashed(self, kind: str, data: bytes = FILE, at: str = T1) -> Dict[str, Any]:
        return {"kind": kind, "at": at, "by": "human", "note": None, "task_hash": ps.task_file_hash(data)}

    def found(self, rec: Dict[str, Any], raw: Optional[bytes] = FILE) -> Optional[bool]:
        the_project = project(task("t"))
        if raw is not None:
            the_project.raw["tasks/t.md"] = raw
        view_ = one(ps.derive(the_project, state(t=rec), {}))
        self.assertEqual(view_.as_json()["changed_since_confirmed"], view_.changed_since_confirmed)
        return view_.changed_since_confirmed

    def with_history(self, decided: Optional[Dict[str, Any]], *history: Any) -> Dict[str, Any]:
        rec = record(decided)
        rec["decision_history"] = list(history)
        return rec

    def test_line_ends_hash_alike(self):
        lf = ps.task_file_hash(b"a\nb\n")
        self.assertEqual(ps.task_file_hash(b"a\r\nb\r\n"), lf)
        self.assertEqual(ps.task_file_hash(b"a\rb\r"), lf)
        self.assertNotEqual(ps.task_file_hash(b"a\nc\n"), lf)
        self.assertTrue(ps.is_task_hash(lf))

    def test_after_a_confirmation(self):
        confirmed = self.hashed("confirmed")
        rec = self.with_history(confirmed, confirmed)
        self.assertIs(self.found(rec), False)
        self.assertIs(self.found(rec, self.FILE.replace(b"\n", b"\r\n")), False)
        self.assertIs(self.found(rec, self.FILE + b"more\n"), True)

    def test_a_resume_rehashes(self):
        edited = self.FILE + b"more\n"
        confirmed = self.hashed("confirmed")
        held = self.hashed("held", at=T2)
        resumed = self.hashed("resumed", edited, at=T3)
        rec = self.with_history(resumed, confirmed, held, resumed)
        self.assertIs(self.found(rec, edited), False)
        self.assertIs(self.found(rec, self.FILE), True)

    def test_only_a_confirmation_resume_or_hold_sets_the_hash(self):
        """confirm, edit, then reject (or send back, or accept): the edit is still unconfirmed."""
        edited = self.FILE + b"more\n"
        confirmed = self.hashed("confirmed")
        for kind in ("rejected", "sent-back", "accepted"):
            with self.subTest(kind=kind):
                later = self.hashed(kind, edited, at=T2)
                rec = self.with_history(later, confirmed, later)
                self.assertIs(self.found(rec, edited), True)
                self.assertIs(self.found(rec, self.FILE), False)

    def test_a_resume_of_a_draft_that_was_rejected(self):
        rejected = self.hashed("rejected", at=T2)
        resumed = self.hashed("resumed", at=T3)
        rec = self.with_history(resumed, rejected, resumed)
        self.assertIs(self.found(rec), False)
        self.assertIs(self.found(rec, self.FILE + b"more\n"), True)

    def test_nothing_to_compare(self):
        confirmed = self.hashed("confirmed")
        cases = {
            "a draft": (record(), self.FILE),
            "rejected from draft": (
                self.with_history(self.hashed("rejected"), self.hashed("rejected")),
                self.FILE,
            ),
            "entries that are not mappings": (
                self.with_history(decision("confirmed"), "x", 5, None),
                self.FILE,
            ),
            "no bytes read": (self.with_history(confirmed, confirmed), None),
            "an old decision with no by or hash": (
                self.with_history(decision("confirmed"), decision("confirmed")),
                self.FILE,
            ),
            "a draft with a hashed history": (self.with_history(None, confirmed), self.FILE + b"x"),
        }
        for name, (rec, raw) in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(self.found(rec, raw))

    def test_a_malformed_hash_is_passed_over(self):
        confirmed = self.hashed("confirmed")
        bad = dict(self.hashed("held", at=T2), task_hash="Z" * 64)
        rec = self.with_history(bad, confirmed, bad)
        self.assertIs(self.found(rec), False)
        only_bad = dict(confirmed, task_hash="abc")
        self.assertIsNone(self.found(self.with_history(only_bad, only_bad)))

    def test_the_stored_states_are_unchanged(self):
        confirmed = self.hashed("confirmed")
        for decided, stored in (
            (confirmed, "ready"),
            (self.hashed("held"), "on-hold"),
            (self.hashed("rejected"), "rejected"),
            (dict(self.hashed("accepted"), tree="b" * 40), "done"),
        ):
            with self.subTest(stored=stored):
                rec = self.with_history(decided, confirmed, decided)
                self.assertEqual(one(ps.derive(project(task("t")), state(t=rec), {})).state, stored)


if __name__ == "__main__":
    unittest.main()
