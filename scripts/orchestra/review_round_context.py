"""What a re-review is told beside the change: the findings it was meant to address."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import workspace as ws
from .review_common import accepted_findings
from .review_plan import NONE_ADDED_RE, added_in_revision


def render_round_context(workspace: ws.Workspace, meta: Dict[str, Any]) -> str:
    """What a re-review needs to know that the fix diff alone does not say.

    A reviewer is stateless and sees no other reviewer's output, so handing it
    only the fix would be handing it a change with no premise: "is this
    correct" is unanswerable without knowing what it was correcting. The
    premise is cheap to supply -- the findings were already structured during
    triage, and cost a line each against the thousands a second full diff
    costs.

    What is deliberately left out is who reported what. The findings arrive as
    the brief the fixer worked from, which is a fact about the change, rather
    than as another reviewer's opinion still in play.

    A change built from work units also names, on every round, the files an
    agent resolved merge conflicts in and the files a unit changed outside
    the ones its plan listed (``meta["units"]``): neither is visible in a diff.
    """
    units = render_units(meta)
    if not meta.get("incremental_from"):
        covers = str(meta.get("covers") or "")
        return "\n\n".join(part for part in ("Base: %s." % covers if covers else "", units) if part)
    lines = [
        "Re-review. The diff above is the fix only, not the whole change.",
        # The Category line's "this change" would otherwise read as the fix
        # diff, and the original change's own bug would look pre-existing.
        'For "Category: pre-existing", "this change" means the whole change, not this fix: '
        "a problem the change brought in is never pre-existing, fixed or not.",
    ]
    if meta.get("full_diff"):
        lines.append("Whole change frozen at %s -- read it if you need the context." % meta["full_diff"])
    accepted = carried_findings(workspace, meta)
    if accepted:
        lines.append("")
        lines.append("The fix was meant to address:")
        for finding in accepted:
            lines.append(
                "- [%s] %s:%s -- %s"
                % (
                    finding.get("severity", "?"),
                    finding.get("file", "?"),
                    finding.get("line", "n/a"),
                    finding.get("problem", ""),
                )
            )
        lines.append("")
        lines.append(
            "For each: fixed or not. Plus any new problem the fix introduced. "
            "Do not assume a listed item was real."
        )
    if units:
        lines += ["", units]
    return "\n".join(lines)


def render_units(meta: Dict[str, Any]) -> str:
    """The work units block: files resolved after a merge conflict, and files outside a unit's plan."""
    units = meta.get("units")
    if not isinstance(units, dict) or not units:
        return ""
    resolved: List[str] = []
    outside: List[str] = []
    for name in sorted(units):
        entry = units[name] if isinstance(units[name], dict) else {}
        resolved += [_unit_file(path, name) for path in entry.get("resolved_files") or []]
        outside += [_unit_file(path, name) for path in entry.get("outside_files") or []]
    lines = ["This change was implemented as separate work units and merged into one tree."]
    if resolved:
        lines += ["", "An agent resolved merge conflicts between units in:", *resolved]
    if outside:
        lines += ["", "A unit changed these files, which its part of the plan did not list:", *outside]
    lines += ["", "Check these files with extra care: a bad resolution or an unplanned edit hides well."]
    return "\n".join(lines)


def one_line(text: str) -> str:
    """``text`` with each character that is not printable written as its escape, as ``repr`` does."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def _unit_file(path: Any, name: str) -> str:
    """One line of the units block, the file's name on it escaped.

    A unit chose the name, and a line break in it would put the rest of the
    name into the reviewer's instructions.
    """
    return "- %s (unit %s)" % (one_line(str(path)), one_line(name))


def carried_findings(workspace: ws.Workspace, meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The accepted findings a round still has open; empty when it has none.

    The accepted findings of the live consolidated report, on a snapshot with
    ``incremental_from`` set -- the set ``render_round_context`` hands every
    reviewer -- or on a rerun of the snapshot that report was built for,
    where nothing has changed that could have fixed them. A conditional
    reviewer whose id is in one of these findings' ``reported_by`` joins the
    round to re-check its own finding, so a rerun that would otherwise leave
    it out cannot drop the finding from the report unfixed.
    """
    consolidated = ws.read_json(workspace.consolidated_json_path, {}) or {}
    if not meta.get("incremental_from"):
        sha = str(meta.get("sha256") or "")
        if not sha or str((consolidated.get("snapshot") or {}).get("sha256") or "") != sha:
            return []
    return accepted_findings(consolidated)


def render_design_round_context(
    workspace: ws.Workspace, meta: Dict[str, Any], plan_text: Optional[str] = None
) -> str:
    """What a re-reviewed plan needs to say that the plan itself does not.

    The design version of ``render_round_context``, and the same reasoning:
    the reviewer is stateless, so a revision handed over as a fresh plan
    invites the same objections again. Who reported what is left out here too
    -- the accepted findings arrive as the brief the revision worked from, not
    as another reviewer's opinion still in play.

    Most new findings on a recorded re-review came from what the revision
    added to answer the last round, so the reviewer is pointed at the plan's
    ``## Added in this revision`` list -- or asked to look for an unlisted
    addition when the list is empty or missing. That pointer goes out on every
    recorded re-review, including one the owner asked for with no accepted
    findings behind it; only the findings block needs them. ``plan_text`` is
    the frozen plan the round reviews; it is read from the snapshot when not
    given.
    """
    if not meta.get("previous_sha"):
        return ""
    consolidated = ws.read_json(workspace.consolidated_json_path, {}) or {}
    accepted = accepted_findings(consolidated)
    lines: List[str] = []
    if accepted:
        lines.append("This plan is a revision. It was meant to address:")
        for finding in accepted:
            lines.append(
                "- [%s] %s -- %s"
                % (finding.get("severity", "?"), finding.get("file", "?"), finding.get("problem", ""))
            )
        lines += [
            "",
            "For each: addressed or not, plus any new problem the revision introduced. "
            "Do not assume a listed item was real.",
            "",
        ]
    if plan_text is None:
        plan_text = ws.read_text(workspace.snapshot_path, "")
    added = added_in_revision(plan_text)
    if added and not NONE_ADDED_RE.match(added):
        lines.append(
            "New problems on a re-review mostly come from what a revision adds. Examine each item "
            'under "Added in this revision" first -- its failure paths, what it does on older or '
            "malformed input, how it interacts with existing behaviour and with the other items -- "
            "then check that nothing else changed without being listed."
        )
    else:
        lines.append("Check whether the revision added a mechanism without saying so.")
    return "\n".join(lines)
