"""What a workflow's run log says each seat's run was: its stage, seat, price and result (T6).

Apart from ``metrics``, which reads the same runs per task and which no
stage may load: the casting points (``cast_points``) price a cast from them
at every stage, and the casting judge is told what each perspective's
findings came to (:func:`scorecard_inputs`).
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import pipeline, review_consolidation
from . import workspace as ws
from .review_common import PERSPECTIVES
from .tasks import Member

#: The run-log stages a run ends with: each cast seat's, the casting judge's and the approver's. The
#: reviewing ones hold a round.
RUN_STAGES: Tuple[str, ...] = (
    *pipeline.CAST_EVENTS.values(),
    pipeline.JUDGE_EVENT,
    pipeline.APPROVER_EVENT,
)
REVIEW_STAGES = (pipeline.CAST_EVENTS["design_review"], pipeline.CAST_EVENTS["review"])


def _cost(usage: Any) -> Optional[float]:
    found = usage.get("cost_usd") if isinstance(usage, dict) else None
    return float(found) if ws.is_number(found) else None


def runs_of(member: Member) -> List[Dict[str, Any]]:
    """Each run of a seat the workflow's run log ended.

    ``{workflow, stage, at, cost_usd, duration_seconds, provider, model, ran, perspective, status}``:
    ``model`` is the display string the run recorded, ``ran`` the
    model and effort its CLI reported (None when it did not), ``perspective`` None
    outside a reviewing stage. A reviewing stage's event holds a round: each
    reviewer that was ``invoked`` is a run. Any other run-end event is one run
    when a CLI was invoked. ``duration_seconds`` is None for a run made again
    (``attempts``): what was recorded is every attempt's time, not this one's.
    """
    found: List[Dict[str, Any]] = []
    for event in member.state.get("events") or []:
        if not isinstance(event, dict) or event.get("stage") not in RUN_STAGES:
            continue
        stage, at = str(event["stage"]), event.get("at")
        if stage in REVIEW_STAGES:
            runs = [run for run in event.get("reviewers") or [] if _invoked(run)]
        else:
            runs = [event] if event.get("invoked") else []
        for run in runs:
            found.append(
                {
                    "workflow": member.workflow,
                    "stage": stage,
                    "at": at,
                    "cost_usd": _cost(run.get("usage")),
                    "provider": run.get("provider"),
                    "model": run.get("model"),
                    "ran": run.get("ran") if isinstance(run.get("ran"), dict) else None,
                    "duration_seconds": None if run.get("attempts") else run.get("duration_seconds"),
                    "perspective": perspective_of(run.get("id")) if stage in REVIEW_STAGES else None,
                    "status": run.get("status"),
                }
            )
    return found


def _invoked(run: Any) -> bool:
    return isinstance(run, dict) and bool(run.get("invoked"))


def _every_perspective() -> List[str]:
    return sorted(PERSPECTIVES, key=len, reverse=True)


def perspective_of(reviewer_id: Any) -> str:
    """``<provider>-<perspective>`` read as its perspective; any other id as it is."""
    text = str(reviewer_id or "?")
    for name in _every_perspective():
        if text.endswith("-" + name):
            return name
    return text


# --------------------------------------------------------------------------- the scorecard's inputs


def rekeyed(item: Dict[str, Any]) -> Dict[str, Any]:
    """A scorecard input with every reviewer id re-keyed by :func:`perspective_of`: a copy."""
    item = copy.deepcopy(item)
    for event in item.get("events") or []:
        if not isinstance(event, dict):
            continue
        for run in event.get("reviewers") or []:
            if isinstance(run, dict) and "id" in run:
                run["id"] = perspective_of(run["id"])
        plan = event.get("optimization")
        if isinstance(plan, dict):
            for record in plan.get("conditional") or []:
                if isinstance(record, dict) and record.get("id"):
                    record["id"] = perspective_of(record["id"])
    for report in item.get("rounds") or []:
        if not isinstance(report, dict):
            continue
        for finding in report.get("findings") or []:
            if isinstance(finding, dict) and isinstance(finding.get("reported_by"), list):
                names: List[str] = []
                for name in finding["reported_by"]:
                    key = perspective_of(name)
                    if key not in names:
                        names.append(key)
                finding["reported_by"] = names
    return item


def _finished(event: Dict[str, Any]) -> Dict[str, Any]:
    """A review round's event as the scorecard reads it: a round whose seats all ran is finished.

    2.0 records a round where every seat failed as ``failed``
    (``stage_runner.finish_reviews``); 1.x recorded it ``ok``, and the
    scorecard counts such a round as one no reviewer reviewed -- paid for,
    with nothing to read. Its seats' entries say it ran.
    """
    if event.get("status") == "failed" and any(isinstance(run, dict) for run in event.get("reviewers") or []):
        return dict(event, status="ok")
    return event


def scorecard_inputs(group: Sequence[Member]) -> List[Dict[str, Any]]:
    """One input per workflow and stage, as 1.x's ``cli_state._scorecard_inputs`` built them, re-keyed."""
    inputs: List[Dict[str, Any]] = []
    for member in group:
        events = [_finished(event) for event in member.state.get("events") or [] if isinstance(event, dict)]
        for stage, scope, event_stage in (
            ("code", member.workspace, pipeline.CAST_EVENTS["review"]),
            ("design", member.workspace.design_review(), pipeline.CAST_EVENTS["design_review"]),
        ):
            item = {
                "workflow": member.workflow,
                "stage": stage,
                "events": [event for event in events if event.get("stage") == event_stage],
                "rounds": review_consolidation.recorded_rounds(scope),
            }
            inputs.append(rekeyed(item))
    return inputs
