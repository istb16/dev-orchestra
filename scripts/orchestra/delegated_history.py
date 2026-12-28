"""Every delegated approval of a task, for ``accept``, ``task accept`` and ``status`` (T8 plan, 10).

The human accepts what the approver let through, so they are shown all of it:
each delegated approval of every workflow of the task, those replaced since
included, with the approver's reason and scores, the conditions and what the
re-check of the code found.

Two sources, merged by the digest of the approval: the entry of
``state.json``, with those it keeps under ``replaces`` and its
``design_recheck``, and the lines of ``approvals.jsonl``. The entry is pinned
in the 2.0 home, so it wins; what only one of the two holds, or a pin that
does not hold, is said beside it (``problems``) rather than left out.

Reads, never writes.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from . import approval as approval_mod
from . import home_state, stop_kinds, tasks
from . import workflow as workflow_mod
from . import workspace as ws
from .console import plain

NO_LINE = "approvals.jsonl has no line of it"
NO_ENTRY = "state.json no longer holds it; shown as approvals.jsonl has it"


def _shown(
    member: tasks.Member, at: Any, plan: Any, approver: Any, answer: Any, conditions: Any
) -> Dict[str, Any]:
    return {
        "workflow": member.workflow,
        "at": at,
        "plan_sha256": plan,
        "approver": approver if isinstance(approver, dict) else None,
        "answer": answer if isinstance(answer, dict) else None,
        "conditions": conditions if isinstance(conditions, list) else [],
        "replaced": False,
        "recheck": None,
        "problems": [],
    }


def of_member(member: tasks.Member, store: Optional[home_state.Store]) -> List[Dict[str, Any]]:
    """The delegated approvals of one workflow, oldest first."""
    state = member.state
    lines: Dict[str, Dict[str, Any]] = {}
    unpinned: List[Dict[str, Any]] = []
    rechecks: Dict[str, Any] = {}
    for line in ws.read_jsonl(member.workspace.approvals_path):
        if line.get("gate") == stop_kinds.RECHECK and isinstance(line.get("recheck"), dict):
            rechecks[str(line["recheck"].get("approval"))] = line["recheck"]
        elif line.get("gate") == "design_approve" and line.get("by") == approval_mod.BY_DELEGATED:
            if isinstance(line.get("pin"), str):
                lines[line["pin"]] = line
            else:
                unpinned.append(line)
    recorded = state.get(stop_kinds.RECHECK)
    if isinstance(recorded, dict):
        rechecks[str(recorded.get("approval"))] = recorded

    found: List[Dict[str, Any]] = []
    current = state.get(approval_mod.STAGE)
    entry, seen = current, set()
    while isinstance(entry, dict):
        if approval_mod.delegated(entry):
            digest = home_state.digest_of(entry)
            seen.add(digest)
            row = _shown(
                member,
                entry.get("approved_at"),
                entry.get("sha256"),
                entry.get("approver"),
                entry.get("answer"),
                entry.get("conditions"),
            )
            row["replaced"] = entry is not current
            row["recheck"] = rechecks.get(digest)
            if digest not in lines:
                row["problems"].append(NO_LINE)
            if entry is current and store is not None:
                problem = home_state.gate_problem(store, member.workflow, approval_mod.STAGE, entry)
                if problem:
                    row["problems"].append(problem)
            found.append(row)
        entry = entry.get("replaces")
    left = [(digest, line) for digest, line in lines.items() if digest not in seen]
    for digest, line in [*left, *((None, line) for line in unpinned)]:
        row = _shown(
            member,
            line.get("ts"),
            line.get("plan_sha256"),
            line.get("approver"),
            line.get("approver_answer"),
            line.get("conditions"),
        )
        row["replaced"] = True
        row["recheck"] = rechecks.get(digest) if digest is not None else None
        row["problems"].append(NO_ENTRY)
        found.append(row)
    return sorted(found, key=lambda row: str(row["at"] or ""))


def of_task(workspace: ws.Workspace, store: Optional[home_state.Store]) -> List[Dict[str, Any]]:
    """The delegated approvals of every workflow of ``workspace``'s task, oldest first."""
    task, _link, _problem = workflow_mod.read_task(workspace.dir, workspace.workflow)
    group = tasks.by_task(tasks.members(workspace.root, workspace.container)).get(task, [])
    found = [row for member in group for row in of_member(member, store)]
    return sorted(found, key=lambda row: str(row["at"] or ""))


def _recheck_text(recheck: Any) -> str:
    if not isinstance(recheck, dict):
        return "the code was not checked again: nothing was written under it"
    text = "the re-check of the code: %s" % (recheck.get("status") or "unknown")
    matched = recheck.get("matched")
    paths = [
        "%s (%s)" % (item.get("path"), item.get("why"))
        for item in (matched if isinstance(matched, list) else [])
        if isinstance(item, dict)
    ]
    return text + (" -- %s" % ", ".join(paths) if paths else "")


def lines_of(rows: Sequence[Dict[str, Any]]) -> List[str]:
    """``rows`` as text; nothing for none. The approver's words go through ``console.plain``."""
    lines: List[str] = []
    for row in rows:
        who = row["approver"] or {}
        model = who.get("model")
        lines.append(
            "approved by the approver, not by a human%s: plan %s of workflow %s at %s, by %s%s%s"
            % (
                " (replaced since)" if row["replaced"] else "",
                str(row["plan_sha256"] or "?")[:12],
                row["workflow"],
                row["at"] or "an unrecorded time",
                who.get("provider") or "an unrecorded approver",
                " %s" % (model,) if model else "",
                ", the same model as the architect" if who.get("same_as_architect") else "",
            )
        )
        lines.append("  %s" % approval_mod.answer_line(row["answer"]))
        shown = [
            "%s %s" % (item.get("name"), "ok" if item.get("ok") is True else "FAILED: %s" % item.get("why"))
            for item in row["conditions"]
            if isinstance(item, dict)
        ]
        lines.append("  conditions: %s" % (", ".join(shown) or "not recorded"))
        lines.append("  %s" % _recheck_text(row["recheck"]))
        lines.extend("  warning: %s" % problem for problem in row["problems"])
    return [plain(line) for line in lines]
