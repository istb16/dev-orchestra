"""``cast set``: the host changes a running task's cast, one thing at a time and with a reason (T6 plan, 8).

``cast.json`` is pinned, so editing it by hand is refused by every stage.
This is the way instead: add or remove a reviewer, choose a seat's model on
the provider it has, set the task's ceiling, or go on with a cast whose
required seats do not fit it. What the host chose is kept in the cast's
``host[]`` and made again at each later point (``casting.apply_host``).

Refused with nothing written: a launched role's environment, a reason
``interventions.check_reason`` does not take, a stage that has run, and
anything running in the workflow. The change is recorded before the cast is
replaced -- one ``cast-log.jsonl`` line, and an intervention for a required
seat taken out -- so a crash in between leaves a record of a change that did
not happen, never a change nobody recorded.

``next.json`` stays as it is, but for one change. A seat added to a design
review that ``review.design.enabled: false`` would skip asks for that review
(``casting.ask_round``): where the approval or ``implement`` was proposed,
``design review`` is now. Once code was written that seat is refused: the plan
is no longer revised. ``design review`` itself still runs, with the seats it has.
"""

from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Optional

from . import cast as cast_mod
from . import cast_points, casting, home_state, host, interventions, records, stage_context, stage_gate
from . import jobs as jobs_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .config_common import is_usd
from .console import emit_json, err, out
from .providers import ModelResolutionError, UnknownProviderError, get_provider
from .stage_context import Context, store_of

EXIT_OK = 0
EXIT_REFUSED = stage_gate.EXIT_REFUSED

CEILING = "ceiling"
PROCEED = "proceed"

#: What changing or recording the cast may raise: said, exit 2.
ERRORS = (*cast_points.ERRORS, records.RecordsError)


class Refused(Exception):
    """Why the change is not made; exit 2."""


class Change(NamedTuple):
    """The command's arguments."""

    stage: Optional[str] = None
    add: Optional[str] = None
    remove: Optional[str] = None
    force_required: bool = False
    perspective: Optional[str] = None
    model: Optional[str] = None
    ceiling: Optional[float] = None
    proceed: bool = False
    reason: Optional[str] = None


def _action(change: Change) -> str:
    """The one action asked for; :class:`Refused` for none, two, or an option that is not its own."""
    asked = {
        casting.ADD: change.add is not None,
        casting.REMOVE: change.remove is not None,
        casting.MODEL: change.model is not None,
        CEILING: change.ceiling is not None,
        PROCEED: change.proceed,
    }
    actions = [name for name, given in asked.items() if given]
    if len(actions) != 1:
        raise Refused("give one of --add, --remove, --model, --ceiling and --proceed")
    action = actions[0]
    on_seat = action not in (CEILING, PROCEED)
    if on_seat and not change.stage:
        raise Refused("--%s needs --stage" % action)
    if change.stage and not on_seat:
        raise Refused("--%s is for the whole cast: it takes no --stage" % action)
    if change.perspective is not None and action != casting.MODEL:
        raise Refused("--perspective goes with --model")
    if change.force_required and action != casting.REMOVE:
        raise Refused("--force-required goes with --remove")
    if action == CEILING and not is_usd(change.ceiling):
        raise Refused("--ceiling takes an amount in USD above 0")
    return action


def _asks_review(cast: Dict[str, Any], stage: Optional[str], action: str) -> bool:
    """Whether the change asks for a design review the recorded setting would skip."""
    added = action == casting.ADD and stage == casting.DESIGN_REVIEW
    return added and casting.recorded_skip(cast) is not None


def _busy(ctx: Context, stage: Optional[str], asks_review: bool = False) -> str:
    """Why the cast may not change now: something of this workflow runs, ``stage`` has run, or code was
    written under a plan the change ``asks_review`` of; else ""."""
    workspace = ctx.workspace
    jobs = jobs_mod.list_jobs(workspace)
    running = [str(job.get("id")) for job in jobs if jobs_mod.may_still_run(job)]
    if running:
        return "a job of this workflow is running (%s): wait for it, then run this again" % ", ".join(running)
    live = [
        "%s (pid %s)" % (marker.get("stage"), marker.get("pid"))
        for marker in home_state.live_markers(store_of(ctx))
        # A marker that cannot be read names no workflow: it may be this one's.
        if marker.get("workflow") in (workspace.workflow, "")
    ]
    if live:
        return "a stage of this workflow is running (%s): wait for it, then run this again" % ", ".join(live)
    state = workspace.read_state()
    if stage and stage in cast_points.stages_run(state):
        return "%s has run: its seats stay as they are" % stage
    if asks_review and stage_gate.implement_recorded(state):
        return (
            "implement is recorded for this workflow: another seat for the design review of its plan comes "
            "too late (`design review` still runs, with the seats it has)"
        )
    return ""


def _review_is_next(ctx: Context, cast: Dict[str, Any]) -> bool:
    """Whether ``next.json`` proposes the approval or ``implement``, and the design review now comes first."""
    workspace = ctx.workspace
    found = ws.read_json(workspace.next_path, None)
    allowed = found.get("allowed") if isinstance(found, dict) else None
    offered = {entry.get("command") for entry in allowed or [] if isinstance(entry, dict)}
    if not offered & {"design approve", "implement"}:
        return False
    skip = stage_gate.approval_skip(workspace, workspace.read_state(), cast)
    return skip is not None and skip.state == stage_gate.OWED


def _names(cast: Dict[str, Any], stage: str) -> List[str]:
    return [str(seat.get("name")) for seat in cast_mod.seats(cast, stage)]


def _seat_entry(cast: Dict[str, Any], change: Change, action: str) -> Dict[str, Any]:
    """The ``host[]`` entry of a change to one seat; :class:`Refused` when the cast does not take it."""
    stage = str(change.stage)
    if stage not in cast_mod.stages_of(cast):
        raise Refused("unknown stage %r: use one of %s" % (stage, ", ".join(cast_mod.stages_of(cast))))
    if action == casting.MODEL:
        return _model_entry(cast, stage, change)
    name = str(change.add if action == casting.ADD else change.remove)
    entry: Dict[str, Any] = {"action": action, "stage": stage, "perspective": name, "at": ws.utcnow()}
    castable = cast_mod.CASTABLE.get(stage, ())
    if name not in castable:
        takes = "it takes %s" % ", ".join(castable) if castable else "it has one seat, not perspectives"
        raise Refused("%s takes no perspective %r: %s" % (stage, name, takes))
    seat = casting.seat_of(cast, stage, name)
    if action == casting.ADD:
        if seat is not None:
            raise Refused("%s %s is already in the cast" % (stage, name))
        was_cut = any(
            (cut.get("action"), cut.get("stage"), cut.get("perspective")) == ("remove", stage, name)
            for cut in cast.get("cuts") or []
        )
        found = cast_mod.bench_seat(cast, stage, name)
        if not was_cut and not found.get("provider"):
            why = found.get("refused") or "the bench has no seat for it"
            raise Refused("%s %s cannot be added: %s" % (stage, name, why))
        return entry
    if seat is None:
        raise Refused("%s %s is not in the cast" % (stage, name))
    if len(cast_mod.seats(cast, stage)) == 1:
        raise Refused("%s is the last seat of %s: the stage cannot run without one" % (name, stage))
    required = casting.is_required(seat)
    if required and not change.force_required:
        raise Refused("%s %s is required: --force-required removes it, and is recorded" % (stage, name))
    return dict(entry, forced=required)


def _model_entry(cast: Dict[str, Any], stage: str, change: Change) -> Dict[str, Any]:
    seat = casting.seat_of(cast, stage, change.perspective)
    if seat is None:
        if change.perspective is None:
            raise Refused("name the seat with --perspective: %s" % ", ".join(_names(cast, stage)))
        raise Refused("%s %s is not in the cast" % (stage, change.perspective))
    family = str(change.model).strip()
    if not family:
        raise Refused("--model names no family")
    try:
        get_provider(str(seat["provider"])).resolve_model({"family": family})
    except (ModelResolutionError, UnknownProviderError) as exc:
        raise Refused(str(exc)) from None
    return {
        "action": casting.MODEL,
        "stage": stage,
        "perspective": change.perspective,
        "provider": seat["provider"],
        "family": family,
        "at": ws.utcnow(),
    }


def _changed(ctx: Context, cast: Dict[str, Any], change: Change, action: str, reason: str) -> Dict[str, Any]:
    """The cast after the change, not stored yet."""
    if action == CEILING:
        usd = float(change.ceiling or 0.0)
        return cast_points.host_change(
            ctx, cast, "", lambda changed: casting.set_ceiling(changed, usd, casting.HOST)
        )
    if action == PROCEED:
        changed = cast_points.host_change(ctx, cast, "", lambda _changed: None)
        if changed.get("status") != "infeasible":
            raise Refused("the cast fits its ceiling: there is nothing to go on in spite of")
        # Set on the cast as priced now: the word covers the cost the host is shown.
        casting.acknowledge(changed, reason, ws.utcnow())
        return changed
    entry = _seat_entry(cast, change, action)

    def choose(changed: Dict[str, Any]) -> None:
        casting.choose(changed, entry)
        if _asks_review(changed, entry["stage"], action):
            casting.ask_round(changed)

    return cast_points.host_change(ctx, cast, entry["stage"], choose)


def _shown(cast: Dict[str, Any], change: Change, action: str) -> List[str]:
    """What the log's ``before`` and ``after`` hold: the stage's seats, the seat's model, or the amount."""
    if action == CEILING:
        return ["$%.2f" % float(cast["ceiling"]["issue_usd"])]
    if action == PROCEED:
        return [str(cast.get("status"))]
    if action == casting.MODEL:
        seat = casting.seat_of(cast, str(change.stage), change.perspective)
        return [cast_mod.seat_label(seat)] if seat is not None else []
    return _names(cast, str(change.stage))


def cast_set(ctx: Context, change: Change) -> int:
    """Make ``change``, record it, and re-pin the cast."""
    marks = host.role_marks()
    if marks:
        err("the cast cannot be changed from a launched role's environment (%s)" % ", ".join(marks))
        return EXIT_REFUSED
    try:
        action = _action(change)
        reason = interventions.check_reason(change.reason)
    except (Refused, interventions.InterventionError) as exc:
        err(str(exc))
        return EXIT_REFUSED
    cast = stage_context.cast_and_gate(ctx, "cast_set")
    if isinstance(cast, int):
        return cast
    try:
        if not cast_mod.has_bench(cast):
            raise Refused(
                "this workflow has no bench to change its cast from: it finishes on the cast it has"
            )
        asks_review = _asks_review(cast, change.stage, action)
        busy = _busy(ctx, change.stage, asks_review)
        if busy:
            raise Refused(busy)
        changed = _changed(ctx, cast, change, action, reason)
        if changed == cast:
            raise Refused("the cast is that already: nothing was changed")
        forced = _replace(ctx, cast, changed, change, action, reason)
    except (Refused, *ERRORS) as exc:
        err(str(exc))
        return stage_context.refused_by_gate(ctx, EXIT_REFUSED)
    if asks_review and _review_is_next(ctx, changed):
        interventions.note_step_moved(ctx)
    _report(ctx, changed, change, action, forced)
    return EXIT_OK


def _replace(
    ctx: Context, cast: Dict[str, Any], changed: Dict[str, Any], change: Change, action: str, reason: str
) -> bool:
    """Record the change and replace ``cast`` with ``changed``; whether it took a required seat out."""
    seat = casting.seat_of(cast, str(change.stage), change.remove) if action == casting.REMOVE else None
    forced = seat is not None and casting.is_required(seat)
    old_sha = cast_mod.sha_of(cast)
    before, after = _shown(cast, change, action), _shown(changed, change, action)

    def record(new_sha: str) -> None:
        # Asked again under the cast lock: a stage may have started since.
        busy = _busy(ctx, change.stage, _asks_review(cast, change.stage, action))
        if busy:
            raise Refused(busy)
        line = {
            "ts": ws.utcnow(),
            "by": "host",
            "session_id": workflow_mod.session_id() or None,
            "action": action,
            "stage": change.stage,
            "perspective": change.add or change.remove or change.perspective,
            "reason": reason,
            "forced": forced,
            "before": before,
            "after": after,
            "cast_sha256": {"before": old_sha, "after": new_sha},
        }
        records.append(ctx.workspace, ws.CAST_LOG_FILE, line)
        if forced:
            interventions.cast_override(ctx, str(change.stage), [change.remove], after, reason, True, True)

    cast_mod.replace(ctx.workspace, store_of(ctx), changed, old_sha, record)
    return forced


def _report(ctx: Context, cast: Dict[str, Any], change: Change, action: str, forced: bool) -> None:
    section = casting.cost_section(cast)
    if ctx.as_json:
        emit_json(
            {
                "workflow": ctx.workspace.workflow,
                "action": action,
                "stage": change.stage,
                "forced": forced,
                "cast": {
                    stage: [cast_mod.seat_label(seat) for seat in cast_mod.seats(cast, stage)]
                    for stage in cast_mod.stages_of(cast)
                },
                "casting": section,
            }
        )
        return
    if change.stage:
        seats = ", ".join(cast_mod.seat_label(seat) for seat in cast_mod.seats(cast, change.stage))
        out("%s: %s" % (change.stage, seats))
    for line in [*casting.cost_lines(section), *casting.gap_lines(section)]:
        out(line)
