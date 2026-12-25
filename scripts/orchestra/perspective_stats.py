"""How often each perspective's findings were kept, for the casting judge and ``report metrics`` (T6 plan, 9).

The counts are the reviewer scorecard's (``scorecard.reviewer_scorecard``)
over the design and the code reviews together. ``design`` rebuilds
``<container>/perspective-stats.json`` before each run of the judge; nothing
reads the file back, and no perspective is dropped for a low rate. Who may be
counted is the caller's to choose: the stages count the workflows the
estimates are read from (``cast_points``), only those the 2.0 home has a
record of.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import run_log
from . import scorecard as scorecard_mod
from . import workspace as ws
from .cost_estimate import family_of
from .tasks import Member

FILE = "perspective-stats.json"
SCHEMA = 1


def path_of(container: str) -> str:
    return os.path.join(container, FILE)


def _rate(accepted: int, rejected: int) -> Optional[float]:
    """The share kept of what was decided; None when nothing was."""
    decided = accepted + rejected
    return round(accepted / decided, 2) if decided else None


def _by_family(item: Dict[str, Any]) -> Dict[str, Any]:
    """A scorecard input whose runs name ``<provider> <family>`` as their model: an alias and a full id
    are one."""
    for event in item["events"]:
        for run in event.get("reviewers") or []:
            if isinstance(run, dict):
                provider = str(run.get("provider") or "?")
                family = family_of(provider, run.get("model")) or str(run.get("model") or "?")
                run["model"] = "%s %s" % (provider, family)
    return item


def _add(counts: Dict[str, Any], score: Mapping[str, Any]) -> None:
    for key in ("accepted", "rejected"):
        counts[key] = counts.get(key, 0) + int(score[key])


def _finished(counts: Dict[str, Any]) -> Dict[str, Any]:
    return dict(counts, rate=_rate(counts["accepted"], counts["rejected"]))


def build(members: Sequence[Member]) -> Dict[str, Any]:
    """The accepted and rejected findings of each perspective over ``members``, and per model.

    A finding with another triage (a duplicate, an open one) is in neither count.
    """
    inputs = [_by_family(item) for item in run_log.scorecard_inputs(members)]
    scored = scorecard_mod.reviewer_scorecard(inputs)
    totals: Dict[str, Dict[str, Any]] = {}
    models: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for stage in ("design", "code"):
        for name, score in scored[stage]["reviewers"].items():
            _add(totals.setdefault(name, {}), score)
            for slot in score["models"].values():
                for model, own in slot["per_model"].items():
                    _add(models.setdefault(name, {}).setdefault(model, {}), own)
    return {
        "schema": SCHEMA,
        "built_at": ws.utcnow(),
        "workflows": len(members),
        "perspectives": {
            name: dict(
                _finished(totals[name]),
                per_model={model: _finished(own) for model, own in sorted(models.get(name, {}).items())},
            )
            for name in sorted(totals)
        },
    }


def save(workspace: ws.Workspace, found: Mapping[str, Any]) -> None:
    """Keep what :func:`build` found as ``<container>/perspective-stats.json``."""
    ws.write_json(path_of(workspace.container), found)


def table(found: Mapping[str, Any]) -> List[str]:
    """One line per perspective with a decided finding, and per model under it."""
    lines: List[str] = []
    for name, score in found["perspectives"].items():
        if score["rate"] is None:
            continue
        lines.append(_line(name, score))
        lines.extend(
            "  " + _line(model, own) for model, own in score["per_model"].items() if own["rate"] is not None
        )
    return lines or ["no finding has been accepted or rejected yet"]


def _line(name: str, score: Mapping[str, Any]) -> str:
    return "%s: %d accepted, %d rejected (%.0f%% kept)" % (
        name,
        score["accepted"],
        score["rejected"],
        100 * score["rate"],
    )
