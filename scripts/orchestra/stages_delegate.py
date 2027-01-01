"""``design delegate``: approve the plan in the human's place, at ``gates.level: C`` only.

The rules of the bar decide (``delegation``), and one run of the approver
(``approver``) can still leave it to the human. This and ``design approve``
(``stages_design``) are the only callers of ``approval.record`` (a static
test checks it).
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import approval as approval_mod
from . import approver, delegation, home_state, host, pipeline, stage_gate, stage_runner, worktrees
from . import cast as cast_mod
from . import config as config_mod
from . import questions as questions_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .stage_context import Context, cast_and_gate, mirror_approval
from .stage_context import store_of as _store
from .stage_detach import detach_stage
from .stages_design import finding_line, plan_checks

EXIT_OK = 0


class _NotAsJudged(Exception):
    """What the bar was computed on changed before the approval could be written; ``rows`` say what."""

    def __init__(self, rows: List[delegation.Condition]) -> None:
        super().__init__("; ".join("%s: %s" % (row.name, row.why) for row in rows))
        self.rows = rows


def _note_delegation(ctx: Context, plan_sha256: str, **fields: Any) -> bool:
    """Write ``fields`` into this plan's entry of ``state["delegation"]``; False when a launch was
    already recorded there and ``fields`` record another: the approver runs once on a plan."""
    workspace = ctx.workspace
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        attempt = approval_mod.attempt_of(state, plan_sha256)
        if fields.get("launched") and attempt.get("launched"):
            return False
        kept = state.get(approval_mod.ATTEMPTS)
        state[approval_mod.ATTEMPTS] = {
            **(kept if isinstance(kept, dict) else {}),
            plan_sha256: {"at": ws.utcnow(), "launched": False, **attempt, **fields},
        }
        workspace.write_state(state)
    return True


class _Judged(NamedTuple):
    """What the bar and the approver judge: the digests, and the texts of that very read."""

    #: By the name a change is reported under.
    digests: Dict[str, Any]
    request: str
    decisions: str
    plan: str
    #: The consolidated design report.
    report: Dict[str, Any]

    def texts(self) -> Tuple[str, str, str, str]:
        """What ``approver.ask`` is given."""
        findings = [f for f in self.report.get("findings") or [] if isinstance(f, dict)]
        return self.request, self.decisions, self.plan, "\n".join(_triaged_line(f) for f in findings)


def _judged_on(ctx: Context) -> _Judged:
    """Everything the bar and the approver judge, read once; ``ValueError`` when some of it cannot be."""
    workspace, state = ctx.workspace, ctx.workspace.read_state()
    plan, plan_sha256 = approval_mod.read_plan(workspace)
    if not plan:
        raise ValueError("there is no plan")
    request, report = delegation.request_text(workspace), delegation.design_report(workspace)
    decisions = questions_mod.decisions_text(state)
    written = ws.write_tree_or_error(workspace.root, worktrees.excludes(workspace, []))
    if not written.tree:
        raise ValueError("the working tree cannot be recorded: %s" % written.error)
    digests = {
        "the plan": plan_sha256,
        "the request": home_state.digest_of(request),
        "the decisions": home_state.digest_of(decisions),
        "the findings": home_state.digest_of(report),
        "the working tree": written.tree,
        "the cast": cast_mod.sha_of(cast_mod.load(workspace, _store(ctx))),
        "the approval": home_state.digest_of(state.get(approval_mod.STAGE)),
        "gates.level": ctx.loaded.gate_level(),
    }
    return _Judged(digests, request, decisions, plan, report)


def _still_as_judged(ctx: Context, before: Mapping[str, Any], held: Mapping[str, Any]) -> None:
    """:class:`_NotAsJudged` unless everything is as it was before the approver ran, and the rules
    still pass. Asked under the state lock, with the configuration read again.

    ``held`` is the state ``approval.record`` read and is about to write
    back. The lock is best effort and the rules take a while, so the file is
    read once more at the end, and what was written to it meanwhile is kept.
    """
    try:
        now = ctx._replace(loaded=config_mod.load(ctx.root, validate_result=False))
        after = _judged_on(now).digests
        moved = [name for name, value in before.items() if after.get(name) != value]
        if stage_gate.implement_recorded(now.workspace.read_state()):
            moved.append("the implementation")
        cast = cast_mod.load(now.workspace, _store(now))
    except (
        config_mod.ConfigError,
        cast_mod.CastError,
        home_state.HomeStateError,
        OSError,
        ValueError,
    ) as exc:
        raise _NotAsJudged([delegation.Condition("inputs", False, "cannot be read again: %s" % exc)]) from exc
    if moved:
        why = "changed while the approver ran: %s" % ", ".join(moved)
        raise _NotAsJudged([delegation.Condition("inputs", False, why)])
    failed = [row for row in delegation.bar(now, cast) if not row.ok]
    if failed:
        raise _NotAsJudged(failed)
    if now.workspace.read_state() != held:
        why = "state.json changed while the approval was being recorded"
        raise _NotAsJudged([delegation.Condition("inputs", False, why)])


def _triaged_line(finding: Dict[str, Any]) -> str:
    return "%s Status: %s." % (finding_line(finding), finding.get("triage") or "needs-triage")


def _delegate_result(
    ctx: Context,
    plan_sha256: str,
    rows: Sequence[delegation.Condition],
    seat: Mapping[str, Any],
    run: Optional[stage_runner.JudgeRun] = None,
) -> int:
    """Print how ``design delegate`` ended: 0 with every row of ``rows`` passed, else 5 for the human."""
    failed = [row for row in rows if not row.ok]
    answer = run.answer if run is not None else None
    if ctx.as_json:
        emit_json(
            {
                "workflow": ctx.workspace.workflow,
                "plan_sha256": plan_sha256,
                "delegated": not failed,
                "conditions": [row._asdict() for row in rows],
                "answer": answer._asdict() if answer is not None else None,
                "approver": _approver_of(seat, run) if run is not None else None,
                "usage": dict(run.usage) if run is not None else {},
            }
        )
    if failed:
        err("the human must approve this design:")
        for row in failed:
            err("- %s: %s" % (row.name, plain(row.why)))
        return approval_mod.EXIT_APPROVAL_REQUIRED
    if not ctx.as_json and answer is not None:
        plan = ctx.workspace.relative(ctx.workspace.plan_path)
        out("the approver approved %s (sha256 %s)" % (plan, plan_sha256[:12]))
        out(plain(approval_mod.answer_line(answer._asdict())))
        if seat.get("same_as_architect"):
            err("note: the approver ran on the same model as the architect")
    return EXIT_OK


def _delegated_already(ctx: Context, entry: Mapping[str, Any]) -> int:
    """``design delegate`` over the delegated approval ``entry``, which is in force: exit 0."""
    digest = str(entry.get("sha256"))
    if ctx.as_json:
        emit_json(
            {
                "workflow": ctx.workspace.workflow,
                "plan_sha256": digest,
                "delegated": True,
                "conditions": entry.get("conditions"),
                "answer": entry.get("answer"),
                "approver": entry.get("approver"),
                "usage": {},
            }
        )
        return EXIT_OK
    plan = ctx.workspace.relative(ctx.workspace.plan_path)
    out("the approver already approved %s (sha256 %s)" % (plan, digest[:12]))
    out(plain(approval_mod.answer_line(entry.get("answer"))))
    return EXIT_OK


def _approver_of(seat: Mapping[str, Any], run: stage_runner.JudgeRun) -> Dict[str, Any]:
    model = seat.get("model")
    return {
        "provider": seat.get("provider"),
        "model": run.model or (dict(model) if isinstance(model, dict) else None),
        "session_id": run.session_id or None,
        "same_as_architect": seat.get("same_as_architect") is True,
    }


def design_delegate(ctx: Context, detach: bool = False) -> int:
    """``design delegate``: approve the plan in the human's place, or say why the human must.

    Exit 0 when it is approved. Exit 5 whenever the human is to approve: a
    condition of the bar failed, the approver failed, was cut short or left
    it to the human, one already ran on this plan, what it judged changed
    meanwhile, or code was already written under the plan. Never exit 1: the
    way on from every one of them is ``design approve``.

    The rules come first (``delegation.bar``); when one fails nothing is
    launched and nothing charged. The attempt is written before the launch,
    so a run that was killed is not made again. Over a delegated approval
    already in force it says so and exits 0: no run, no new record. The digests and the rules are
    computed again under the state lock, in ``approval.record``'s
    ``still_so``: what raises there leaves neither a pin nor a record.
    """
    cast = cast_and_gate(ctx, "design_delegate")
    if isinstance(cast, int):
        return cast
    if detach:
        return detach_stage(ctx, "design delegate", {})
    workspace, loaded, store = ctx.workspace, ctx.loaded, _store(ctx)
    _, digest = approval_mod.read_plan(workspace)
    state = workspace.read_state()
    seat = cast_mod.approver_seat(cast)

    def to_human(
        rows: Sequence[delegation.Condition], run: Optional[stage_runner.JudgeRun] = None, **fields: Any
    ) -> int:
        noted = [row._asdict() for row in rows]
        _note_delegation(ctx, digest, conditions=noted, **fields)
        # A plan that moved meanwhile: the human is asked about the one there is now.
        now = approval_mod.read_plan(workspace)[1]
        if now and now != digest:
            if not approval_mod.attempt_of(workspace.read_state(), now).get("launched"):
                _note_delegation(ctx, now, conditions=noted)
        return _delegate_result(ctx, digest, rows, seat, run)

    if stage_gate.implement_recorded(state):
        why = "code was already written under this workflow's plan: only a human approves it from here"
        return to_human([delegation.Condition("implement", False, why)])

    entry = state.get(approval_mod.STAGE)
    if isinstance(entry, dict) and approval_mod.delegated(entry):
        asking, level = questions_mod.asking(loaded), loaded.gate_level()
        if approval_mod.current(workspace, True, asking, state, level=level)["state"] == "approved":
            return _delegated_already(ctx, entry)

    def ran_before() -> int:
        # The first answer stands as it was recorded.
        failed = approval_mod.failed_conditions(workspace.read_state(), digest)
        rows = [delegation.Condition(row["name"], False, row["why"]) for row in failed]
        again = delegation.Condition(delegation.APPROVER, False, "an approver already ran on this plan")
        return _delegate_result(ctx, digest, rows or [again], seat)

    if approval_mod.attempt_of(state, digest).get("launched"):
        return ran_before()
    skip = stage_gate.approval_skip(workspace, state, cast, digest)
    if skip is not None:  # the row lets one through only while no review is owed
        return to_human(delegation.bar(ctx, cast))
    try:
        judged: Optional[_Judged] = _judged_on(ctx)
        unread = ""
    except (cast_mod.CastError, home_state.HomeStateError, OSError, ValueError) as exc:
        judged, unread = None, str(exc)
    if judged is not None:
        digest = judged.digests["the plan"]  # what is asked, and recorded, is all of that one read
    rows = delegation.bar(ctx, cast)
    if judged is None:
        rows.append(delegation.Condition("inputs", False, "cannot be read: %s" % unread))
    elif not seat.get("provider"):
        why = "no approver: %s" % (seat.get("refused") or "the cast was written before there was one")
        rows.append(delegation.Condition(delegation.APPROVER, False, why))
    if judged is None or not all(row.ok for row in rows):
        return to_human(rows)
    digests, report = judged.digests, judged.report
    if not _note_delegation(ctx, digest, launched=True, conditions=[row._asdict() for row in rows]):
        return ran_before()
    run = approver.ask(ctx, cast, judged.texts(), digest)
    rows.append(delegation.approver_condition(run))
    answered = run.answer._asdict() if run.answer is not None else None
    who = _approver_of(seat, run)
    if not rows[-1].ok:
        return to_human(rows, run, answer=answered, approver=who)

    def still_so(held: Dict[str, Any]) -> None:
        _still_as_judged(ctx, digests, held)

    pin, pin_holds = home_state.gate_pin(store, workspace.workflow, approval_mod.STAGE)

    open_findings = [str(f.get("id")) for f in approval_mod.open_findings(report)]
    approved, marks = plan_checks(ctx, judged.plan)
    conditions = [row._asdict() for row in rows]
    try:
        approval_mod.record(
            workspace,
            digest,
            open_findings,
            True if open_findings else None,
            stage_gate.approval_round(workspace, report).round_id,
            questions_mod.asking(loaded),
            note=None,
            session=host.session_id(),
            pin=pin,
            extra={
                "approved_set": approved.to_dict(),
                "overrides_instruction": [mark.to_dict() for mark in marks],
            },
            delegation={"answer": answered, "conditions": conditions, "approver": who},
            pin_holds=pin_holds,
            still_so=still_so,
        )
    except _NotAsJudged as exc:
        passed = [row for row in rows if row.name not in {moved.name for moved in exc.rows}]
        return to_human([*passed, *exc.rows], run, answer=answered, approver=who)
    except (questions_mod.QuestionsOpen, home_state.HomeStateError, ValueError) as exc:
        why = "the approval could not be recorded: %s" % exc
        return to_human(
            [*rows, delegation.Condition("record", False, why)], run, answer=answered, approver=who
        )
    has_decisions = os.path.isfile(workspace.decisions_path)
    mirror_approval(
        ctx,
        "design_approve",
        None,
        by=approval_mod.BY_DELEGATED,
        confirmed_by=approval_mod.DELEGATED_CONFIRMED_BY,
        gate_basis=approval_mod.DELEGATED_GATE_BASIS,
        plan_sha256=digest,
        decisions_sha256=home_state.file_sha256(workspace.decisions_path) if has_decisions else None,
        approver=who,
        approver_answer=answered,
        conditions=conditions,
    )
    _note_delegation(ctx, digest, conditions=conditions, answer=answered, approver=who)
    return _delegate_result(ctx, digest, rows, seat, run)


_HANDLERS: Dict[str, Callable[[Context, bool], int]] = {"design_delegate": design_delegate}

#: This module's ``pipeline.DETACHED`` rows (``stage_worker.detachable`` merges them).
DETACHABLE: Dict[str, "tuple[str, Callable[[Context, bool], int]]"] = {
    command: (str(row.gate), _HANDLERS[str(row.gate)])
    for command, row in pipeline.DETACHED.items()
    if row.gate in _HANDLERS
}
