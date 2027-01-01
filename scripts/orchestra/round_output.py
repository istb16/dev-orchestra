"""What a design round and a code round share once their reviewers returned: report, notes and output."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import review
from . import workspace as ws
from .console import emit_json, err, out
from .stage_context import Context

EXIT_OK = 0
EXIT_FAILED = 1


def consolidate(
    workspace: ws.Workspace,
    reviewers: Sequence[Dict[str, Any]],
    runs: Sequence[review.ReviewerRun],
    iteration: int,
    lineage: str,
    completed_round: Optional[str],
    unreviewed_round: Optional[str] = None,
    blocking: Sequence[str] = (),
) -> Tuple[Dict[str, Any], List[str]]:
    """The round's report from the seats that ran, saved under its lock; and who left no report for it.

    Every seat that runs runs every round on a fresh snapshot, so the round's
    own runs are the whole reviewer table: there is nothing of an earlier one
    to keep. A seat left out reads no report, so an old one is not rebuilt in;
    nor is that of a seat whose run wrote none, whatever snapshot it names:
    two rounds whose diffs show the same differ in a withheld file.
    """
    wrote = {str(run.reviewer.get("id")) for run in runs if run.report_path}
    ids = [str(r.get("id")) for r in reviewers]
    findings, stale = review.read_reports(
        workspace, [each for each in ids if each in wrote], review.current_snapshot_stamp(workspace)
    )
    stale += [e for e in ids if e not in wrote and ws.read_text(workspace.reviewer_report_path(e))]
    run_dicts = [run.to_dict() for run in runs]

    def rebuilt(_previous: Dict[str, Any]) -> Dict[str, Any]:
        return review.build_consolidation(
            workspace, run_dicts, findings, iteration, lineage, completed_round, unreviewed_round, blocking
        )

    return review.update_consolidation(workspace, rebuilt) or {}, stale


def say_notes(
    runs: Sequence[review.ReviewerRun],
    skipped: Sequence[Dict[str, Any]],
    stale: Sequence[str],
    reviewed: str,
    repeated: str = "",
) -> None:
    """The adapters' warnings, who sat out, who left no report for the ``reviewed``, then ``repeated``."""
    for run in runs:
        for warning in run.warnings:
            err("warning: reviewer %s: %s" % (run.reviewer.get("id"), warning))
    for entry in skipped:
        err("note: %s sat this round out (%s): %s" % (entry["id"], entry["skipped"], entry["reason"]))
    for reviewer_id in stale:
        err("note: %s has no report for this %s; its earlier report was ignored" % (reviewer_id, reviewed))
    if repeated:
        err("note: %s" % repeated)


def _reviewer_line(run: review.ReviewerRun) -> str:
    mark = "ok" if run.status == "ok" else ("PARTIAL" if run.status == "partial" else "FAILED")
    return "%-7s %-24s %-8s %-18s %s" % (
        mark,
        run.reviewer.get("id"),
        run.reviewer.get("provider"),
        run.model_display or "?",
        run.error or "%d finding(s)" % run.findings,
    )


def print_round(
    ctx: Context,
    scope: ws.Workspace,
    runs: Sequence[review.ReviewerRun],
    data: Dict[str, Any],
    iteration: int,
    cap: int,
    triage: str,
    skipped: Sequence[Dict[str, Any]] = (),
) -> int:
    """Print the round ``data`` reports, and the ``triage`` command that follows it.

    ``scope`` is the workspace the report is in. Exit 1 when no seat came
    back with a whole review, else 0.
    """
    ok, failed, partial = review.summarise_runs(runs)
    ids = [f.get("id") for f in data.get("findings") or [] if isinstance(f, dict)]
    if ctx.as_json:
        emit_json(
            {
                "ok": ok,
                "failed": failed,
                "partial": partial,
                "iteration": iteration,
                "max_iterations": cap,
                "reviewers": [run.to_dict() for run in runs],
                "skipped": list(skipped),
                "findings": ids,
                "counts": data.get("counts"),
                "workflow": ctx.workspace.workflow,
            }
        )
    else:
        for run in runs:
            out(_reviewer_line(run))
        out("")
        line = "%d successful, %d failed" % (ok, failed)
        if partial:
            line += ", %d partial (change handed over as a file)" % partial
        out(line)
        out("round %d of %d; findings: %s" % (iteration, cap, ", ".join(str(i) for i in ids) or "none"))
        out("Consolidated: %s" % scope.relative(scope.consolidated_md_path))
        if ids:
            out("next: %s <ID> --status accepted|rejected|duplicate|needs-investigation [--note T]" % triage)
    return EXIT_FAILED if ok == 0 and (failed or partial) else EXIT_OK
