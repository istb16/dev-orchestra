"""The re-check of a delegated approval: what was really changed, held against the never-delegable paths.

A writing run under a delegated approval is checked by :class:`Recheck`, as
``stages_build`` runs it. Its record is ``state["design_recheck"]``, pinned in
the 2.0 home: pending from before the run until it is settled, and while it
holds, ``stage_gate`` refuses the later stages. ``design approve`` settles
one that was left open (:func:`over_approval`).
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import approval as approval_mod
from . import (
    delegation,
    home_state,
    interventions,
    protected,
    records,
    stage_gate,
    stage_runner,
    stop_kinds,
    units_merge,
    worktrees,
)
from . import units as units_mod
from . import workspace as ws
from .console import err, plain
from .stage_context import Context
from .stage_context import refuse as _refuse
from .stage_context import store_of as _store


def record_of(
    approval: Optional[str],
    status: str,
    matched: Sequence[Tuple[str, str]] = (),
    trees: Sequence[Sequence[str]] = (),
    unchecked: str = "",
    head: Optional[str] = None,
) -> Dict[str, Any]:
    """A ``design_recheck`` record: the digest of the delegated ``approval`` it checks, and what it found.

    ``matched`` are ``delegation.match``'s pairs, ``trees`` the (base, result)
    git trees of each run checked, ``unchecked`` why what was changed could
    not all be read, ``head`` the commit ``HEAD`` was at when the record was
    set pending (None when git could not say).
    """
    return {
        "approval": approval,
        "status": status,
        "matched": [{"path": path, "why": why} for path, why in matched],
        "trees": [list(pair) for pair in trees],
        "unchecked": unchecked or None,
        "head": head,
        "at": ws.utcnow(),
    }


def write(ctx: Context, value: Optional[Dict[str, Any]], settled: bool = False) -> None:
    """Write ``state["design_recheck"]`` (None removes it), pinned first under the state lock.

    A write cut short is a pin that does not match, which every stage but
    ``design approve`` refuses. ``settled`` appends the record's
    ``approvals.jsonl`` line as well. ``HomeStateError`` when the home cannot
    be written: the record is then as it was.
    """
    workspace, store = ctx.workspace, _store(ctx)
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        try:
            if value is None:
                home_state.clear_gate(store, workspace.workflow, stop_kinds.RECHECK)
            else:
                home_state.record_gate(store, workspace.workflow, stop_kinds.RECHECK, value)
        except OSError as exc:
            raise home_state.HomeStateError(str(exc)) from exc
        if value is None:
            state.pop(stop_kinds.RECHECK, None)
        else:
            state[stop_kinds.RECHECK] = value
        workspace.write_state(state)
    if settled and value is not None:
        try:
            interventions.record_recheck(ctx, value)
        except records.RecordsError as exc:
            err("warning: the re-check's line of approvals.jsonl was not written: %s" % exc)


class Recheck:
    """The re-check of a delegated approval on what one writing run really changed.

    :meth:`begin` before the run may touch the tree, then :meth:`restore`
    when nothing ran, or :meth:`settle` on what it changed. Whatever ends the
    process in between leaves the record pending, which holds the later
    stages (``stage_gate.recheck_refusal``). Under a human's approval every
    method does nothing.

    What changed is read from git trees, so a file git ignores (an ignored
    ``.env``, say) is not checked: it is in no diff and no commit, and
    matching ignored files would stop nearly every run on its build output.
    """

    def __init__(self, ctx: Context, paths: Optional[protected.ProtectedSet] = None) -> None:
        state = ctx.workspace.read_state()
        approved = state.get(approval_mod.STAGE)
        self.ctx = ctx
        self.needed = approval_mod.delegated(approved)
        self.approval = home_state.digest_of(approved) if self.needed else None
        self.before = state.get(stop_kinds.RECHECK)
        #: The protected paths as they were before the run; built by :meth:`begin` when not given.
        self.paths = paths

    def begin(self) -> bool:
        """Set the record pending; False, said, when it could not be: nothing may be written then."""
        if not self.needed:
            return True
        root = self.ctx.workspace.root
        if self.paths is None:
            hooks = stage_runner.repository_hooks(root)
            self.paths = protected.ProtectedSet.build(self.ctx.workspace, self.ctx.loaded, hooks)
        # What the run commits is read from here if it never comes back to be checked.
        code, found, _ = ws.git(["rev-parse", "--verify", "-q", "HEAD"], root)
        head = found.strip() if code == 0 else None
        try:
            write(self.ctx, record_of(self.approval, stop_kinds.RECHECK_PENDING, head=head))
        except home_state.HomeStateError as exc:
            err("the re-check of the delegated approval could not be pinned in the 2.0 home: %s" % exc)
            return False
        return True

    def restore(self) -> None:
        """Put the record back to what it was: no writer changed anything."""
        if not self.needed:
            return
        try:
            write(self.ctx, self.before)
        except home_state.HomeStateError as exc:
            err("warning: the re-check of the delegated approval stays pending: %s" % exc)

    def settle(self, runs: Sequence[Tuple[Sequence[str], str, str]]) -> str:
        """Settle on ``runs``, each (changed paths, base tree, result tree); what to show the human, or ""."""
        if not self.needed or self.paths is None:
            return ""
        patterns = delegation.patterns(self.ctx.loaded)
        found = [
            (delegation.match(changed, patterns, self.paths), base, tree) for changed, base, tree in runs
        ]
        matched = list(dict.fromkeys(pair for pairs, _, _ in found for pair in pairs))
        status = stop_kinds.recheck_status(matched)
        trees = [(base, tree) for pairs, base, tree in found if base and tree and (pairs or not matched)]
        value = record_of(self.approval, status, matched, trees)
        try:
            write(self.ctx, value, settled=True)
        except home_state.HomeStateError as exc:
            err("the re-check of the delegated approval could not be recorded and stays pending: %s" % exc)
            value = dict(value, status=stop_kinds.RECHECK_PENDING)
        shown = stop_kinds.read_recheck({stop_kinds.RECHECK: value})
        return stage_gate.recheck_text(self.ctx.workspace, shown) if shown and shown.holds else ""


def say(text: str) -> int:
    """Show the human what the re-check found; exit 5."""
    return _refuse(stage_gate.Refusal(approval_mod.EXIT_APPROVAL_REQUIRED, text))


def over_approval(ctx: Context) -> Optional[Dict[str, Any]]:
    """The re-check ``design approve`` writes again, read off the working tree now; None for none to write.

    For one still pending, and for one whose record is not the one the home
    pinned. A settled one stays as it is. What the run committed is read from
    the commit the pinned record holds; without one, the check is not whole.
    What a unit not merged yet changed is not in the working tree: it is read
    off the unit's trees (:func:`unmerged_changes`).
    """
    workspace, store = ctx.workspace, _store(ctx)
    state = workspace.read_state()
    recorded = state.get(stop_kinds.RECHECK)
    found = stop_kinds.read_recheck(state)
    trusted = not home_state.gate_problem(store, workspace.workflow, stop_kinds.RECHECK, recorded)
    if trusted and (found is None or found.status != stop_kinds.RECHECK_PENDING):
        return None
    approved = state.get(approval_mod.STAGE)
    if trusted and isinstance(recorded, dict):
        approval = recorded.get("approval")
    else:
        approval = home_state.digest_of(approved) if approval_mod.delegated(approved) else None
    changed = delegation.changed_since_head(workspace)
    # A record the home did not pin could name any commit, so its own is not used.
    head = recorded.get("head") if trusted and isinstance(recorded, dict) else None
    committed = delegation.changed_since_head(workspace, str(head)) if ws.is_tree_id(head) else None
    unmerged, trees, unread = unmerged_changes(workspace)
    problems = [] if changed is not None else ["git could not list the working tree's changes"]
    if committed is None:
        problems.append("what was committed since the run started could not be read")
    if unread:
        problems.append("the edits of %s are not merged and could not all be read" % ", ".join(unread))
    unchecked = "; ".join(problems)
    protected_set = protected.ProtectedSet.build(
        workspace, ctx.loaded, stage_runner.repository_hooks(workspace.root)
    )
    paths = [*(changed or []), *(committed or []), *unmerged]
    matched = delegation.match(paths, delegation.patterns(ctx.loaded), protected_set)
    status = stop_kinds.recheck_status(matched, unchecked)
    return record_of(approval, status, matched, trees, unchecked, head=head)


def unmerged_changes(workspace: ws.Workspace) -> Tuple[List[str], List[Tuple[str, str]], List[str]]:
    """What the plan's units not merged yet changed: the paths, the trees read, and the units not read.

    A finished unit's worktree is gone, and its edits are only in its result
    tree, which ``implement`` merges later. A unit whose trees are missing or
    unreadable, or whose worktree is still there, is not read; one that ran in
    place with no result tree is, as its edits are in the working tree. One
    that failed or was cancelled, with no result tree and no worktree, left
    nothing to read.
    """
    paths: List[str] = []
    trees: List[Tuple[str, str]] = []
    unread: List[str] = []
    entries = units_mod.records(units_mod.load_state(workspace), approval_mod.read_plan(workspace)[1])
    for name, unit in sorted(entries.items()):
        # Pending, its trees are of a run under other answers (``units_run.forget_other_answers``).
        if unit.get("status") in (units_mod.MERGED, units_mod.PENDING):
            continue
        base, result = unit.get("base_tree"), unit.get("result_tree")
        if unit.get("in_place") and not result:
            continue
        kept = os.path.isdir(str(unit.get("worktree") or ""))
        if not result and not kept and unit.get("status") in (units_mod.FAILED, units_mod.CANCELLED):
            continue
        read = False
        if ws.is_tree_id(base) and ws.is_tree_id(result):
            excludes = worktrees.excludes(workspace, [str(link) for link in (unit.get("links") or [])])
            try:
                paths += units_merge.changed_paths(workspace.root, str(base), str(result), excludes)
                trees.append((str(base), str(result)))
                read = True
            except units_merge.MergeError:
                pass
        if not read or kept:
            unread.append(name)
    return paths, trees, unread


def lines_of(value: Mapping[str, Any]) -> List[str]:
    """What ``design approve`` says it found over a re-check that was not settled."""
    lines: List[str] = []
    if value["matched"]:
        lines.append("note: the delegated run left changes to files only a human may approve:")
        lines += ["  %s" % plain("%s (%s)" % (item["path"], item["why"])) for item in value["matched"]]
    if value["unchecked"]:
        lines.append(
            "note: what the delegated run changed could not be checked: %s" % plain(value["unchecked"])
        )
    return lines or ["note: the working tree has no change to a file only a human may approve"]
