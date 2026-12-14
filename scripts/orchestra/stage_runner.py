"""Running one stage's seats from the cast, and recording what came back.

Every 2.0 stage that launches a role goes through here, so each run is built
the same way whichever command asked for it: the seat comes from
``cast.json`` (never the configuration), the prompt opens with the role's
preamble (``prompts``), the run is launched as its ``roles.ROLES`` row
(``provider.run(role=)``), and the process holds its live-run marker
(``home_state.holding_live``) for as long as a role runs, so no human gate
can be recorded meanwhile (T2 plan, 4c).

This is the reading half (T2 PR 1): the questioner, the architect and the
reviewers. A writing role is refused here; its guarded run -- the ref check,
the workflow-dir digest, the protected-path baseline, and the scope stop
that exits :data:`EXIT_SCOPE_STOP` -- comes with PR 2.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import cast as cast_mod
from . import home_state, prompts, review_fanout
from . import ledger as ledger_mod
from . import roles as roles_mod
from . import workspace as ws
from .config import LoadedConfig
from .providers import RunResult, get_provider

#: A scope stop: the run changed what it may not (PR 2 records and exits with it).
EXIT_SCOPE_STOP = 10

#: The 1.x event stage each cast stage records, so ``round_state`` and the
#: ported modules read 2.0's run log as they read 1.x's.
EVENT_STAGES: Mapping[str, str] = MappingProxyType(
    {
        "questions": "architect_questions",
        "design": "architect",
        "design_review": "design_review",
        "implement": "implementer",
        "review": "review",
        "fix": "review_fixer",
    }
)


class StageRunError(RuntimeError):
    """A stage this module cannot run: a writing role, or a stage without seats."""


def _reading_role(stage: str) -> roles_mod.Role:
    role = cast_mod.STAGES.get(stage)
    if role is None:
        raise StageRunError("unknown stage %r" % stage)
    row = roles_mod.role(role)
    if row.writes:
        raise StageRunError("%s is a writing role: it runs only through the guarded runner" % role)
    return row


def run_seat(
    workspace: ws.Workspace,
    store: home_state.Store,
    stage: str,
    seat: Dict[str, Any],
    prompt: str,
    timeout: int = 1800,
    idle_timeout: Optional[float] = None,
) -> RunResult:
    """Run one reading seat of ``stage`` (``questions`` or ``design``) on ``prompt``.

    The prompt sent is the role's preamble, a blank line, then ``prompt``.
    The live marker is held around the run.
    """
    row = _reading_role(stage)
    provider = get_provider(str(seat.get("provider")))
    text = prompts.with_preamble(row.name, prompt)
    with home_state.holding_live(store, stage, workspace.workflow):
        return provider.run(
            text,
            row.mode,
            workspace.root,
            seat.get("model"),
            timeout=timeout,
            options=seat.get("options") or None,
            idle_timeout=idle_timeout,
            role=row.name,
        )


def reviewers_for(cast: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    """The reviewer dicts of a reviewing stage, one per cast seat, in run order."""
    _reading_role(stage)
    if stage not in cast_mod.PERSPECTIVES:
        raise StageRunError("%s is not a reviewing stage" % stage)
    found = [cast_mod.reviewer_of(stage, seat) for seat in cast_mod.seats(cast, stage)]
    if not found:
        raise StageRunError("the cast has no seat for %s" % stage)
    return found


def run_reviewers(
    workspace: ws.Workspace,
    store: home_state.Store,
    stage: str,
    reviewers: Sequence[Dict[str, Any]],
    options: Optional[review_fanout.FanoutOptions] = None,
) -> List[review_fanout.ReviewerRun]:
    """Run the reviewing stage's seats through ``review_fanout.run_reviews``.

    Each prompt opens with its seat role's preamble (``preamble_for``) and
    each run is launched as that role (``seat_role``); the live marker is
    held around the whole fan-out. ``workspace`` is the review's own scope
    (``design_review()`` for the design stage).
    """
    _reading_role(stage)
    options = (options or review_fanout.FanoutOptions())._replace(
        preamble_for=lambda reviewer: prompts.preamble(str(reviewer.get("seat_role")))
    )
    with home_state.holding_live(store, stage, workspace.workflow):
        return review_fanout.run_reviews(list(reviewers), workspace, options)


def _book(workspace: ws.Workspace, loaded: LoadedConfig) -> ledger_mod.Ledger:
    return ledger_mod.Ledger(workspace, ledger_mod.budget_settings(loaded.data))


def _charge(
    workspace: ws.Workspace, loaded: LoadedConfig, event_stage: str, usage: Dict[str, Any], label: str
) -> None:
    _book(workspace, loaded).record_usage(event_stage, usage, label)


def begin(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    stage: str,
    detail: Optional[Dict[str, Any]] = None,
    deadline: Optional[float] = None,
) -> str:
    """Open the ledger's in-flight entry for a reading stage's run; the token :func:`finish` closes.

    Written before the run, as 1.x wrote it, so a run that outlives its
    process is seen as a stall, and so its measured time is charged to the
    runtime budget when it ends.
    """
    _reading_role(stage)
    return _book(workspace, loaded).begin(EVENT_STAGES[stage], detail, deadline=deadline)


def _record(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    event_stage: str,
    status: str,
    fields: Dict[str, Any],
    token: Optional[str],
    charged: float,
    suspended: float,
) -> Dict[str, Any]:
    """The event, through the ledger's ``end`` when a :func:`begin` token is given, else appended."""
    if token is None:
        return workspace.record_event(event_stage, status, fields)
    _book(workspace, loaded).end(token, status, fields, charged_seconds=charged, suspended_seconds=suspended)
    events = workspace.read_state().get("events") or []
    return events[-1] if events and isinstance(events[-1], dict) else {}


def finish(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    stage: str,
    seat: Dict[str, Any],
    result: RunResult,
    detail: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a reading seat's run: its cost in the ledger, then its event in the run log.

    The event is the 1.x stage's (:data:`EVENT_STAGES`), ``ok`` or
    ``failed``, with the provider, the model, the duration and whether a CLI
    started; ``detail`` adds the handler's own fields. With the ``token`` of
    :func:`begin` the in-flight entry is closed and the run's measured time,
    less its sleep, charged to the runtime budget. Returns the event.
    """
    _reading_role(stage)
    event_stage = EVENT_STAGES[stage]
    usage = result.usage.to_dict() if result.usage is not None else {}
    _charge(workspace, loaded, event_stage, usage, str(seat.get("provider") or ""))
    fields: Dict[str, Any] = {
        "provider": seat.get("provider"),
        "model": result.resolved.display if result.resolved else "",
        "role": cast_mod.STAGES[stage],
        "duration_seconds": round(result.duration, 2),
        "invoked": result.invoked,
        "usage": usage,
    }
    if not result.ok:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        fields["error"] = lines[-1] if lines else "exit code %s" % result.exit_code
    fields.update(detail or {})
    suspended = float(result.suspended or 0.0)
    return _record(
        workspace,
        loaded,
        event_stage,
        "ok" if result.ok else "failed",
        fields,
        token,
        max(float(result.duration) - suspended, 0.0),
        suspended,
    )


def finish_reviews(
    workspace: ws.Workspace,
    loaded: LoadedConfig,
    stage: str,
    runs: Sequence[review_fanout.ReviewerRun],
    detail: Optional[Dict[str, Any]] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a reviewing stage's round: each run's cost, then one event with every entry.

    ``ok`` when at least one seat came back ``ok``; ``failed`` when every
    seat failed or was partial (the stage then exits 1). The entries carry
    ``invoked``, which ``round_state.reviewed_something`` reads. With the
    ``token`` of :func:`begin` the round is charged the sum of its runs'
    time, less their sleep -- the panel is what was delegated, not the wall
    clock of a parallel batch.
    """
    _reading_role(stage)
    event_stage = EVENT_STAGES[stage]
    entries = [run.to_dict() for run in runs]
    for run, entry in zip(runs, entries, strict=True):
        if run.invoked:
            _charge(workspace, loaded, event_stage, entry["usage"], str(entry.get("provider") or ""))
    status = "ok" if any(run.status == "ok" for run in runs) else "failed"
    fields: Dict[str, Any] = {"reviewers": entries}
    fields.update(detail or {})
    suspended = sum(run.suspended for run in runs)
    charged = sum(run.duration - run.suspended for run in runs)
    return _record(workspace, loaded, event_stage, status, fields, token, charged, suspended)
