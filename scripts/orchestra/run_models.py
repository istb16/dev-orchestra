"""What the runs of each stage cost and took on each model version and effort (``report metrics``, #506).

A seat's configured model is an alias (``opus``), which the CLI resolves to
whatever is newest: two runs a week apart can be two models under one name.
Runs are grouped here by what their CLI reported (``RunResult.ran``), so a
new version can be compared with the one before it. ``cost_estimate`` keeps
pricing by family: split by version, few prices would have enough runs.
"""

from __future__ import annotations

import statistics
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from . import workspace as ws

UNKNOWN = "?"


def _median(values: Iterable[Any], digits: int) -> Optional[float]:
    found = [float(value) for value in values if ws.is_number(value) and value >= 0]
    return round(statistics.median(found), digits) if found else None


def build(runs: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """``{"rows": [...], "unknown_runs": n}`` over ``run_log.runs_of``'s dicts, failed runs left out.

    A row is ``{stage, provider, model, effort, runs, priced_runs,
    median_usd, median_seconds}``. A run whose CLI named no model is only
    counted, in ``unknown_runs``: every run recorded before ``ran`` was is one.
    """
    groups: Dict[Tuple[str, str, str, str], List[Mapping[str, Any]]] = {}
    unknown = 0
    for run in runs:
        if run.get("status") == "failed":
            continue
        ran = run.get("ran") or {}
        if not ran.get("model"):
            unknown += 1
            continue
        # A run that changed model on the way measures neither of them.
        names = ran.get("models")
        model = "+".join(map(str, names)) if isinstance(names, list) and names else str(ran["model"])
        effort = str(ran.get("effort") or UNKNOWN)
        key = (str(run.get("stage")), str(run.get("provider") or UNKNOWN), model, effort)
        groups.setdefault(key, []).append(run)
    rows = [
        {
            "stage": stage,
            "provider": provider,
            "model": model,
            "effort": effort,
            "runs": len(found),
            "priced_runs": sum(1 for run in found if ws.is_number(run.get("cost_usd"))),
            "median_usd": _median((run.get("cost_usd") for run in found), 4),
            "median_seconds": _median((run.get("duration_seconds") for run in found), 1),
        }
        for (stage, provider, model, effort), found in sorted(groups.items())
    ]
    return {"rows": rows, "unknown_runs": unknown}


def table(found: Mapping[str, Any]) -> List[str]:
    """The lines ``report metrics`` prints; none while no run named its model."""
    rows = found["rows"]
    if not rows:
        return []
    lines = ["Runs by model and effort (medians)"]
    for row in rows:
        usd, seconds = row["median_usd"], row["median_seconds"]
        lines.append(
            "  %-14s %-32s %-8s %s, %s, %s"
            % (
                row["stage"],
                row["model"],
                row["effort"],
                ws.plural(row["runs"], "run"),
                "no price" if usd is None else "$%.2f" % usd,
                "no time" if seconds is None else "%.0fs" % seconds,
            )
        )
    if found["unknown_runs"]:
        lines.append("  %s did not say which model" % ws.plural(found["unknown_runs"], "run"))
    return lines
