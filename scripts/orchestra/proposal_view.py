"""The view ``next_steps.propose`` reads after a command, built from the workflow before ``conclude``.

It is ``status.report`` with what only the proposal needs, which ``status
--json`` does not show, or a part of it where the row the command's exit
selects reads no more. ``next_steps`` names each key and what it stands for.
It reads and never writes.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import approval as approval_mod
from . import cast as cast_mod
from . import casting, fix_check, next_steps, pipeline, project_store, stage_gate, stop_kinds, sweep_file
from . import questions as questions_mod
from . import status as status_mod
from . import workspace as ws
from .stage_context import Context

#: The exits whose proposal reads the workflow's state (``next_steps.propose``).
_VIEW_EXITS = (0, 3, approval_mod.EXIT_APPROVAL_REQUIRED, 6)


def proposal_view(ctx: Context, command: str, code: Optional[int]) -> Dict[str, Any]:
    """The view after ``command`` exited ``code``; empty where the row reads no state.

    After ``stop clear`` it asks git nothing, unless what the stop
    interrupted is a ``review`` the tree may have had already.
    """
    done = _round_done(ctx, command, code)
    if command == "stop clear" and not done:
        return {
            "interrupted": interrupted(ctx.workspace),
            "fix_stop_cleared": _fix_stop_cleared(ctx.workspace.read_state()),
            "fix_check_owed": fix_check.pending(ctx.workspace) is not None,
        }
    refused = command == "design approve" and code in (
        stage_gate.EXIT_REFUSED,
        approval_mod.EXIT_APPROVAL_REQUIRED,
    )
    if refused or command == "cast set":
        return _skip_view(ctx)
    if command == "test" and code == next_steps.EXIT_FAILED:
        return {"repair": not stage_gate.repair_refused(ctx.workspace, ctx.workspace.read_state())}
    if code not in _VIEW_EXITS and not done:
        return {}
    ranged = _range_view(ctx.workspace)
    if ranged is not None:
        return {"range": ranged}
    if code == approval_mod.EXIT_APPROVAL_REQUIRED:
        return _approval_required_view(ctx, command)
    return _full_view(ctx, command, done)


def _approval_required_view(ctx: Context, command: str) -> Dict[str, Any]:
    """After exit 5, why the human is asked: the triage ``fix`` wants confirmed, the review the plan of
    ``implement`` owes first, or the conditions that failed in ``design delegate``."""
    workspace, state = ctx.workspace, ctx.workspace.read_state()
    if command == "fix":
        cast = status_mod.cast_section(ctx)[0]
        unconfirmed = stage_gate.confirmation_refused(workspace, ctx.loaded, state, cast)
        return {"triage_unconfirmed": True} if unconfirmed else {}
    if command == "implement":
        cast = status_mod.cast_section(ctx)[0]
        skip = stage_gate.approval_skip(workspace, state, cast) if cast is not None else None
        return {"review_owed": True} if skip is not None and skip.state == stage_gate.OWED else {}
    if command == "design delegate":
        failed = approval_mod.failed_conditions(state, approval_mod.read_plan(workspace)[1])
        return {"delegation": {"offer": False, "failed": failed}, **_skip_view(ctx)}
    return {}


def _full_view(ctx: Context, command: str, done: bool) -> Dict[str, Any]:
    """:func:`status.report` with the keys only the proposal reads. ``done``: :func:`_round_done`."""
    workspace, loaded, state = ctx.workspace, ctx.loaded, ctx.workspace.read_state()
    view = status_mod.report(ctx)
    design = stage_gate.design_view(workspace, state, level=loaded.gate_level())
    # Only of a round over the current plan: those a revision still owes.
    accepted = stage_gate.accepted_findings(design.data) if design.of_current_plan else []
    view["design_review"]["accepted"] = [str(f.get("id")) for f in accepted]
    needed = (view["design_review"]["skip"] or {}).get("state", stage_gate.OWED)
    cast = status_mod.cast_section(ctx)[0]
    small = cast is not None and casting.small_change(cast)
    view["delegation"] = {"offer": stage_gate.delegation_open(loaded, state, design.digest, needed, small)}
    view["questions"]["round_owed"] = questions_mod.round_owed(loaded, workspace)
    if stage_gate.implement_recorded(state):  # ``design`` refuses to revise a plan code was written under
        view["plan_fixed"] = True
    asked = command in next_steps.QUESTIONS
    if (command == "design" or asked) and ctx.store is not None:
        if stage_gate.design_round_closed(workspace, loaded, state, ctx.store, design):
            view["design_review"]["no_round"] = True
        view["design_review"]["round_stands"] = stage_gate.round_stands(workspace, design)
    if asked:
        view["units_left"] = stage_gate.units_left(workspace)
    if command == "test" and stage_gate.code_round_capped(workspace, loaded):
        view["code_review"]["no_round"] = True
    view["whole_change_owed"] = (
        command in ("review", "triage")
        and bool(stage_gate.code_report(workspace).get("snapshot"))
        and stage_gate.whole_change_owed(workspace, loaded)
    )
    # An approval given again goes back to the step the written code was on.
    view["written"] = (command == "design approve" or asked) and stage_gate.written(workspace, state)
    if view["written"]:
        if stage_gate.fix_due(workspace, loaded, state):
            view["fix_due"] = True
        due = stage_gate.triage_due(workspace, loaded, state)
        if due:
            view["triage_due"] = due
    if stage_gate.triage_unconfirmed(workspace, loaded, state):
        view["triage_unconfirmed"] = True
    view["interrupted"] = interrupted(workspace)
    view["project_task"] = project_store.own_task(workspace, ctx.store) is not None
    if done:
        view["round_done"] = True
    return view


def interrupted(workspace: ws.Workspace) -> Optional[Dict[str, Any]]:
    """The command a scope stop interrupted, ``{command, args}``: what ``stop clear`` proposes again.

    Read from ``next.json`` while it still carries the stop's exit 10 (the
    stopped command's, or its stage worker's); None when it does not.
    """
    found = ws.read_json(workspace.next_path, None)
    issued = found.get("issued_by") if isinstance(found, dict) else None
    if not isinstance(issued, dict) or issued.get("exit") != stage_gate.EXIT_SCOPE_STOP:
        return None
    args = issued.get("args")
    return {"command": issued.get("command"), "args": dict(args) if isinstance(args, dict) else {}}


def _fix_stop_cleared(state: Dict[str, Any]) -> bool:
    """Whether the last ``stop clear`` lifted a fix stop, whatever its record held."""
    for event in reversed(state.get("events") or []):
        if isinstance(event, dict) and event.get("stage") == "stop_clear":
            return stop_kinds.read_fix_stop(event) is not None
    return False


def _range_view(workspace: ws.Workspace) -> Optional[Dict[str, Any]]:
    """What is left to do on a range or sweep workflow; None on a task's.

    ``unsettled`` are finding ids, ``fixable`` and ``deferrable`` the keys
    ``release fix-check`` and ``release defer`` take, for the critical and
    high findings of a sweep they can reach, and ``since`` the tag they need
    for it (``sweep_file.addressed``). A cast that seats no fix checker, the
    cross-change round's, has nothing fixable.
    """
    cast = ws.read_json(cast_mod.cast_path(workspace), {})
    if not isinstance(cast, dict) or cast_mod.kind_of(cast) == pipeline.TASK:
        return None
    data = stage_gate.code_report(workspace)
    reached = sweep_file.addressed(workspace.container, workspace.workflow)

    def keys(*triages: str) -> List[str]:
        if reached is None:
            return []
        return [
            sweep_file.finding_key(reached[0], f.get("id"))
            for f in data.get("findings") or []
            if isinstance(f, dict) and f.get("triage") in triages and f.get("severity") in sweep_file.BLOCKING
        ]

    return {
        "unsettled": stage_gate.unsettled(data),
        "fixable": keys("accepted") if fix_check.STAGE in cast_mod.stages_of(cast) else [],
        "deferrable": keys(*sweep_file.DEFERRABLE),
        next_steps.SINCE: reached[1] if reached else "",
    }


def _skip_view(ctx: Context) -> Dict[str, Any]:
    """``design_review.skip`` alone, for an exit whose row reads nothing else; {} where no
    ``review.design.enabled: false`` is recorded."""
    cast = status_mod.cast_section(ctx)[0]
    if cast is None or casting.recorded_skip(cast) is None:
        return {}
    skip = stage_gate.design_review_skip(ctx.workspace, ctx.workspace.read_state(), cast)
    return {"design_review": {"skip": skip._asdict()}}


def _round_done(ctx: Context, command: str, code: Optional[int]) -> bool:
    """Whether the step after ``command`` may be a ``review`` that ``stage_gate.round_done`` refuses."""
    if command == "stop clear":
        stopped = interrupted(ctx.workspace)
        asks = stopped is not None and stopped.get("command") == "review"
    else:
        asks = (command, code) in (("test", 0), ("review", stage_gate.EXIT_REFUSED))
    cast = status_mod.cast_section(ctx)[0] if asks else None
    return cast is not None and bool(stage_gate.round_done(ctx.workspace, ctx.loaded, cast))
