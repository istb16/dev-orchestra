"""How a Project's task ends: ``task accept`` and ``task reject``, and ``task update`` beside them (T7).

``task accept`` is ``accept`` of the task's own workflow with a second record:
``stages_review.accept`` makes every check of the gate and writes the
workflow's acceptance, then calls back to write the Project's decision from
the same note. In that order, so a task is never accepted without its
workflow; a failure between the two is exit 2, and running ``task accept``
again completes it. All of it is under the Project's lock, so while another
command holds that, nothing is written.

The decision keeps what later tasks need: the accepted tree, the commit the
task first started from, and a summary that reaches their request. All of it is
under the decision's digest. ``prs[]`` and ``left[]`` are advisory, and a hand
can edit them: an item of another shape is kept and otherwise passed over.
"""

from __future__ import annotations

import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from . import (
    home_state,
    project_cost,
    project_file,
    project_merged,
    project_store,
    project_view,
    stage_gate,
    stages_review,
)
from . import workflow as workflow_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .project_file import task_name
from .project_store import ProjectError
from .stage_context import Context, redaction_refused, refuse, store_of

EXIT_OK = 0
EXIT_REFUSED = stage_gate.EXIT_REFUSED

_LEFT_ID = re.compile(r"L([1-9][0-9]*)")
#: What no URL and no leftover text holds: controls and lone surrogates.
_UNUSABLE = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _refused(message: Any) -> int:
    return refuse(stage_gate.Refusal(EXIT_REFUSED, str(message)))


# --------------------------------------------------------------------------- the arguments


def _url_problem(url: str) -> str:
    """Why ``url`` is no pull request's; "" when it may be. Nothing asks its host."""
    try:
        parts = urlsplit(url)
        scheme, host, netloc = parts.scheme, parts.hostname, parts.netloc
    except ValueError:
        scheme, host, netloc = "", None, ""
    if scheme not in ("http", "https") or not host or _UNUSABLE.search(url) or re.search(r"\s", url):
        return "--pr takes an http or https URL (got %s)" % plain(repr(ws.redact(url)))
    if "@" in netloc:
        return "--pr takes a URL without a user name or password in it"
    return ""


def _checked(prs: Sequence[str], left: Sequence[str]) -> Optional[int]:
    """The refusal of ``--pr`` and ``--left``, said; None when they may be recorded."""
    for url in prs:
        problem = _url_problem(url)
        if problem:
            return _refused(problem)
    for text in left:
        if not text.strip() or _UNUSABLE.search(text):
            return _refused("--left takes one line of text that says what is left")
    for text in (*prs, *left):
        refused = redaction_refused(text)
        if refused is not None:
            return refused
    return None


def _checked_note(store: home_state.Store, note: Any, asking: Optional[ws.Workspace] = None) -> Optional[int]:
    """The refusal every human gate makes of its note, its environment and the live runs, said.

    With ``asking``, the runs of other tasks are passed over; ``accept`` asks once more, and names them.
    """
    refusal = stage_gate.human_gate_refusal(store, note, asking=asking)
    if refusal:
        return refuse(refusal)
    refused = redaction_refused(note)
    if refused is None and any("\ud800" <= char <= "\udfff" for char in note):
        return _refused("--note is not valid UTF-8 on the command line")
    return refused


def _summary(file: str) -> str:
    if file == "-":
        text = sys.stdin.buffer.read().decode("utf-8")
    else:
        with open(file, "rb") as handle:
            text = handle.read().decode("utf-8")
    return project_file.normalised(text).rstrip("\n") if text.strip() else ""


# --------------------------------------------------------------------------- the advisory lists


def _listed(entry: Dict[str, Any], name: str) -> List[Any]:
    """Everything in the list ``name``, whatever its shape; a value in place of the list is its one item."""
    found = entry.get(name)
    if isinstance(found, list):
        return list(found)
    return [] if found is None else [found]


def _add_prs(entry: Dict[str, Any], urls: Sequence[str]) -> None:
    known = _listed(entry, "prs")
    entry["prs"] = [*known, *(url for url in dict.fromkeys(urls) if url not in known)]


def _done(item: Dict[str, Any]) -> bool:
    """Whether leftover work is marked done, as ``project_view.left_items`` shows it."""
    return isinstance(item.get("done_at"), str) and bool(item["done_at"])


def _add_left(entry: Dict[str, Any], texts: Sequence[str]) -> None:
    """Add each text not open already, numbered on from the highest: a repeated command adds none twice."""
    left = _listed(entry, "left")
    known = [item for item in left if isinstance(item, dict)]
    matches = [_LEFT_ID.fullmatch(str(item.get("id"))) for item in known]
    number = max((int(match[1]) for match in matches if match), default=0)
    still_open = [item.get("text") for item in known if not _done(item)]
    for text in dict.fromkeys(text.strip() for text in texts):
        if text not in still_open:
            number += 1
            left.append({"id": "L%d" % number, "text": text, "at": ws.utcnow(), "done_at": None})
    entry["left"] = left


# --------------------------------------------------------------------------- task accept


def _own_run(
    project: project_store.Project, store: home_state.Store, task_id: str, workflow: str
) -> Dict[str, Any]:
    """``workflow``'s entry in ``runs[]``; :class:`ProjectError` when the task cannot be accepted by it."""
    name = task_name(project.id, task_id)
    state = project_store.derive_state(project, task_id, store)
    running = (project_store.RUNNING, project_store.AWAITING, project_store.ACCEPTED)
    if state.state not in running:
        raise ProjectError("%s is %s, so there is nothing to accept" % (name, state.state))
    runs = project_store.items(project.record, task_id, "runs")
    own = [run for run in runs if run.get("kind") != workflow_mod.TASK_POST_ACCEPTANCE]
    if not own or own[-1].get("workflow") != workflow:
        latest = plain(str(own[-1].get("workflow"))) if own else "none"
        raise ProjectError("workflow %s is not the one %s runs in now (%s)" % (workflow, name, latest))
    return own[-1]


def _is_ancestor(root: str, older: Any, newer: Any) -> bool:
    """Whether commit ``older`` is in ``newer``'s history; False when git cannot resolve one of them."""
    if not ws.is_tree_id(older) or not ws.is_tree_id(newer):
        return False
    code, _, _ = ws.git(["merge-base", "--is-ancestor", older, newer], root)
    return code == 0


def _base_of(project: project_store.Project, task_id: str, own: Any) -> Any:
    """The commit the accepted change is counted from: ``own``, or an older one an earlier run started from.

    A task started again starts from a ``HEAD`` that may hold what its
    earlier runs committed, which is part of the change too. One known to have
    committed nothing (``project_store.note_commits``) is passed over: what
    lies between the two starts is other work then. ``runs[]`` can
    be edited by hand, so a run's base is only taken when it is in the
    history of the one held so far: an edit then makes the change larger than
    this workflow's own, never smaller.
    """
    base = own
    for run in project_store.items(project.record, task_id, "runs"):
        started = run.get("base_sha")
        if run.get("kind") == workflow_mod.TASK_POST_ACCEPTANCE or started == base:
            continue
        if run.get("committed") is False:
            continue
        if _is_ancestor(project.place.root, started, base):
            base = started
    return base


def _unregister(store: home_state.Store, project_id: str, task_id: str, workflow: Any) -> None:
    """Remove the registry entry of the task's ``workflow``, which ended; the caller holds the Project's lock.

    Whatever entry the task has when no run of it is on record (``workflow``
    None). A failure is only said, as the decision is written by now: an
    entry left behind holds no slot (``project_store.ended``).
    """
    try:
        for entry in home_state.worktrees(store):
            ended = workflow is None or entry["workflow"] == workflow
            if ended and (entry["project"], entry["task"]) == (project_id, task_id):
                home_state.remove_worktree(store, entry["root"])
    except (home_state.HomeStateError, OSError) as exc:
        err(
            "warning: %s has ended, but its worktree is still registered for it (%s): the next `start` "
            "there clears that" % (task_name(project_id, task_id), plain(str(exc)))
        )


def accept(
    ctx: Context, note: Any, summary_file: Optional[str], prs: Sequence[str], left: Sequence[str]
) -> int:
    """``task accept``: the workflow and its task accepted together, on one note of the human's."""
    store, workspace = store_of(ctx), ctx.workspace
    refused = _checked_note(store, note, workspace)
    if refused is None:
        refused = _checked(prs, left)
    if refused is not None:
        return refused
    found = project_store.own_task(workspace, store)
    if found is None:
        return _refused(
            "workflow %s is not a Project task's own (a follow-up is none either): end it with `accept`"
            % workspace.workflow
        )
    summary = ""
    if summary_file is not None:
        try:
            summary = _summary(summary_file)
        except (OSError, UnicodeDecodeError) as exc:
            return _refused("--summary-file cannot be read: %s" % exc)
        if not summary:
            return _refused("--summary-file is empty")
        refused = redaction_refused(summary)
        if refused is not None:
            return refused
    project_id, task_id = found
    name = task_name(project_id, task_id)

    def record(acceptance: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """The Project's half, once the workflow's acceptance is recorded."""
        notes: List[str] = []

        def change(project: project_store.Project) -> project_store.Project:
            run = _own_run(project, store, task_id, workspace.workflow)
            _task, link, _problem = workflow_mod.read_task(workspace.dir, workspace.workflow)
            earlier = (project_store.last_accept(project, task_id) or {}).get("summary")
            kept = earlier if not summary and isinstance(earlier, str) else ""
            project_store.add_decision(
                project,
                store,
                task_id,
                project_store.ACCEPT,
                str(note),
                workflow=workspace.workflow,
                tree=acceptance["tree"],
                base_sha=_base_of(project, task_id, link.get("base_sha") or run.get("base_sha")),
                root=ctx.root,
                summary=summary or kept or None,
            )
            if kept:
                notes.append(
                    "no summary was given (--summary-file): %s keeps the one of its earlier acceptance, "
                    "which may not say what changed since" % name
                )
            elif not summary:
                notes.append(
                    "no summary was given (--summary-file): tasks that depend on %s will be told so" % name
                )
            run["snapshot"] = project_store.snapshot(workspace)
            entry = project_store.ensure_entry(project, task_id)
            _add_prs(entry, prs)
            _add_left(entry, left)
            return project

        project = project_store.update_held(place, store, project_id, change)
        _unregister(store, project_id, task_id, workspace.workflow)
        return _accepted(project, store, task_id, notes)

    try:
        place = project_store.locate(ctx.root)
        # From the checks to the last write: a busy lock refuses before the workflow's half is written.
        with project_store.locked(place, project_id):
            project = project_store.load(place, store, project_id)
            _own_run(project, store, task_id, workspace.workflow)
            before = project_merged.merged(project, store, task_id)
            if before is not None and before["merged"]:
                raise ProjectError(
                    "%s is accepted and merged already: what is still to do is a follow-up, started with "
                    "`start --task %s --request FILE`" % (name, name)
                )
            return stages_review.accept(ctx, note, task=record)
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)


def _accepted(
    project: project_store.Project, store: home_state.Store, task_id: str, notes: Sequence[str]
) -> Tuple[Dict[str, Any], List[str]]:
    """What ``task accept`` adds to the output of ``accept``, as JSON and as text."""
    name = task_name(project.id, task_id)
    on_main = project_merged.merged(project, store, task_id)
    recorded = project_store.derive_state(project, task_id, store)
    state, _reason, merged = project_merged.shown(recorded, on_main)
    cost = project_cost.figures(project, task_id, on_main)
    left = project_view.left_items(project, task_id)
    payload = {"project": project.id, "task_id": name, "state": state, "cost": cost, "left": left}
    lines = ["%s: %s" % (name, "accepted, and on main already" if merged else "accepted")]
    budget = project_cost.budget_for(project, task_id)
    lines += [project_cost.describe(cost, budget), *project_view.left_lines(left)]
    for line in (*project.warnings, *project_cost.warnings(name, cost, budget)):
        err("warning: %s" % plain(line))
    for line in notes:
        err("note: %s" % line)
    return payload, lines


# --------------------------------------------------------------------------- task update, task reject


def _named(ctx: Context, store: home_state.Store, name: Optional[str]) -> Tuple[str, str]:
    """The Project and the task ``name`` says, or those of the task this worktree runs."""
    if name:
        try:
            return project_file.split_task_name(name)
        except project_file.ProjectFileError as exc:
            raise ProjectError(str(exc)) from None
    entry = home_state.worktree(store, ctx.root)
    if entry is None:
        raise ProjectError("this worktree runs no Project's task: name it, <project>.<task>")
    return entry["project"], entry["task"]


def update(
    ctx: Context, name: Optional[str], prs: Sequence[str], left: Sequence[str], done: Sequence[str]
) -> int:
    """``task update [ID]``: add pull requests and leftover work, or mark leftover work done."""
    if not (prs or left or done):
        return _refused("nothing to change: give --pr, --left or --done")
    refused = _checked(prs, left)
    if refused is not None:
        return refused
    store = store_of(ctx)

    def change(project: project_store.Project) -> project_store.Project:
        project_store.derive_state(project, task_id, store)  # refuses a task the Project does not have
        entry = project_store.ensure_entry(project, task_id)
        entry["left"] = _listed(entry, "left")
        items = project_store.items(project.record, task_id, "left")
        known = {item["id"]: item for item in items if isinstance(item.get("id"), str)}
        unknown = [each for each in done if each not in known]
        if unknown:
            raise ProjectError("no such leftover work: %s" % plain(", ".join(unknown)))
        for each in done:
            if not _done(known[each]):
                known[each]["done_at"] = ws.utcnow()
        _add_prs(entry, prs)
        _add_left(entry, left)
        return project

    try:
        project_id, task_id = _named(ctx, store, name)
        project = project_store.update(project_store.locate(ctx.root), store, project_id, change)
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)
    urls = project_store.entry(project.record, task_id)["prs"]
    left_over = project_view.left_items(project, task_id)
    payload = {
        "project": project.id,
        "task_id": task_name(project.id, task_id),
        "prs": [plain(url) for url in urls if isinstance(url, str)],
        "left": left_over,
        "warnings": [plain(line) for line in project.warnings],
    }
    if ctx.as_json:
        emit_json(payload)
        return EXIT_OK
    out("%s updated" % payload["task_id"])
    for line in (*("pull request: %s" % url for url in payload["prs"]), *project_view.left_lines(left_over)):
        out("  " + line)
    for line in payload["warnings"]:
        out("warning: %s" % line)
    return EXIT_OK


def reject(ctx: Context, name: Optional[str], note: Any) -> int:
    """``task reject [ID] --note W``: end a task not accepted, on the human's word; its slot is free."""
    store = store_of(ctx)
    refused = _checked_note(store, note)
    if refused is not None:
        return refused

    def change(project: project_store.Project) -> Tuple[project_store.Project, Any]:
        state = project_store.derive_state(project, task_id, store).state
        if state in (project_store.ACCEPTED, project_store.REJECTED):
            raise ProjectError("%s is %s already" % (task_name(project.id, task_id), state))
        runs = project_store.items(project.record, task_id, "runs")
        workflow = runs[-1].get("workflow") if runs else None
        if runs:
            project_store.note_commits(project.place, runs[-1])  # its worktree may be gone by the next start
        # The run it ends: one started within the same second is another (``project_store._open_run``).
        kind = project_store.REJECT
        project_store.add_decision(project, store, task_id, kind, str(note), workflow=workflow)
        return project, workflow

    try:
        project_id, task_id = _named(ctx, store, name)
        place = project_store.locate(ctx.root)
        # Held until the entry is gone too: the task may be confirmed and started again right after.
        with project_store.locked(place, project_id):
            project, workflow = project_store.update_held(place, store, project_id, change)
            _unregister(store, project_id, task_id, workflow)
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)
    payload = {
        "project": project.id,
        "task_id": task_name(project.id, task_id),
        "state": project_store.REJECTED,
        "warnings": [plain(line) for line in project.warnings],
    }
    if ctx.as_json:
        emit_json(payload)
        return EXIT_OK
    out(
        "%s is rejected: it starts again only once the human confirms it (`task confirm`)"
        % payload["task_id"]
    )
    for line in payload["warnings"]:
        out("warning: %s" % line)
    return EXIT_OK
