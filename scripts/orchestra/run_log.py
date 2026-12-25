"""What a workflow's run log says each seat's run was: its stage, seat, price and result (T6).

Apart from ``metrics``, which reads the same runs per task and which no
stage may load: the casting points (``cast_points``) price a cast from them
at every stage.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from . import pipeline
from . import workspace as ws
from .review_common import PERSPECTIVES
from .tasks import Member

#: The run-log stages a run of a seat ends with; the reviewing ones hold a round.
RUN_STAGES: Tuple[str, ...] = tuple(pipeline.CAST_EVENTS.values())
REVIEW_STAGES = (pipeline.CAST_EVENTS["design_review"], pipeline.CAST_EVENTS["review"])


def _cost(usage: Any) -> Optional[float]:
    found = usage.get("cost_usd") if isinstance(usage, dict) else None
    return float(found) if ws.is_number(found) else None


def runs_of(member: Member) -> List[Dict[str, Any]]:
    """Each run of a seat the workflow's run log ended.

    ``{workflow, stage, at, cost_usd, provider, model, perspective, status}``:
    ``model`` is the display string the run recorded, ``perspective`` None
    outside a reviewing stage. A reviewing stage's event holds a round: each
    reviewer that was ``invoked`` is a run. Any other run-end event is one run
    when a CLI was invoked.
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
