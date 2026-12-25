"""How a Project's task ends (``task accept``, ``update``, ``reject``), and whether it is merged (T7).

``task accept`` is ``accept`` of the task's own workflow with a second record:
``stages_review.accept`` makes every check of the gate and writes the
workflow's acceptance, then calls back to write the Project's decision from
the same note. In that order, so a task is never accepted without its
workflow; a failure between the two is exit 2, and running ``task accept``
again completes it.

The decision keeps what later tasks need: the accepted tree, the commit the
task started from, and a summary that reaches their request. All of it is
under the decision's digest. ``prs[]`` and ``left[]`` are advisory.

*Merged* is derived each time (:func:`merged`) from the latest accept
decision, in the main checkout: it does not need the worktree. A finding is
kept in the 2.0 home (``metrics.write_cache``) and nowhere in the Project.
"""

from __future__ import annotations

import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from . import acceptance as acceptance_mod
from . import (
    containment,
    home_state,
    metrics,
    project_cost,
    project_file,
    project_store,
    stage_gate,
    stages_review,
    tasks,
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


# --------------------------------------------------------------------------- merged


def merged(
    project: project_store.Project,
    store: home_state.Store,
    task_id: str,
    main: Optional[Tuple[Optional[str], Optional[str]]] = None,
) -> Optional[Dict[str, Any]]:
    """Whether the change last accepted for ``task_id`` was brought onto main; None while it is not accepted.

    ``metrics``' finding (``merged, reason, sha, at, source, tree``), kept in
    the home's cache. The exact content is looked for first, then a merge of
    the change that would do nothing (``containment.carried_by``). An older
    acceptance never counts. ``main`` is ``metrics.resolve_main``'s answer
    when the caller has it already.
    """
    decision = project_store.last_accept(project, task_id)
    if decision is None:
        return None
    root, name = project.place.root, task_name(project.id, task_id)
    ref, commit = main if main is not None else metrics.resolve_main(root, None)
    try:
        workflow = workflow_mod.normalise(str(decision.get("workflow") or ""))
    except workflow_mod.WorkflowError:
        workflow = name  # it only says which folder's records are no part of the change
    workspace = ws.Workspace(root, project.place.container, workflow)
    base, tree, at = decision.get("base_sha"), decision.get("tree"), decision.get("at")
    state = {acceptance_mod.STAGE: {"tree": tree, "accepted_at": at}}
    link = {"task": name, "kind": workflow_mod.TASK_INITIAL, "base_sha": base, "linked_at": at}
    member = tasks.Member(workflow, workspace, state, name, link, "")
    found = metrics.merged_of(root, store, name, [member], ref, commit, True)
    if found["merged"] or commit is None or not isinstance(base, str) or not isinstance(tree, str):
        return found
    if not ws.is_tree_id(base) or not ws.is_tree_id(tree):
        return found
    base_tree = acceptance_mod.resolve_tree(root, base)
    touched = acceptance_mod.diff_paths(root, base_tree, tree) if base_tree else None
    if not touched:
        return found
    paths = acceptance_mod.outside_workspace(workspace, touched)
    carrier, cut = containment.carried_by(root, base, tree, commit, paths)
    if carrier is None:
        return dict(found, reason=metrics.NOT_FOUND_WITHIN % cut, capped=True) if cut else found
    when, source = metrics.merged_at(root, carrier, ref, commit, base)
    found = {"merged": True, "reason": "", "sha": carrier, "at": when, "source": source, "tree": tree}
    metrics.write_cache(store, name, found, ref)
    return found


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


def _checked_note(store: home_state.Store, note: Any) -> Optional[int]:
    """The refusal every human gate makes of its note, its environment and the live runs, said."""
    refusal = stage_gate.human_gate_refusal(store, note)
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


def _add_prs(entry: Dict[str, Any], urls: Sequence[str]) -> None:
    known = entry.get("prs")
    entry["prs"] = list(dict.fromkeys([*(known if isinstance(known, list) else []), *urls]))


def _add_left(entry: Dict[str, Any], left: List[Dict[str, Any]], texts: Sequence[str]) -> None:
    """Add each text not open already, numbered on from the highest: a repeated command adds none twice."""
    matches = [_LEFT_ID.fullmatch(str(item.get("id"))) for item in left]
    number = max((int(match[1]) for match in matches if match), default=0)
    still_open = {item.get("text") for item in left if not item.get("done_at")}
    for text in dict.fromkeys(text.strip() for text in texts):
        if text not in still_open:
            number += 1
            left.append({"id": "L%d" % number, "text": text, "at": ws.utcnow(), "done_at": None})
    entry["left"] = left


def _entry(project: project_store.Project, task_id: str) -> Dict[str, Any]:
    """``task_id``'s part of the record, to be changed in place."""
    found = project_store.entry(project.record, task_id) or project_store.new_entry()
    project.record["tasks"][task_id] = found
    return found


def _shown_left(project: project_store.Project, task_id: str) -> List[Dict[str, Any]]:
    fields = ("id", "text", "at", "done_at")
    return [
        {field: plain(item[field]) if isinstance(item.get(field), str) else None for field in fields}
        for item in project_store.items(project.record, task_id, "left")
    ]


def _left_lines(left: Sequence[Dict[str, Any]]) -> List[str]:
    return ["left over %s%s: %s" % (i["id"], " (done)" if i["done_at"] else "", i["text"]) for i in left]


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


def _unregister(store: home_state.Store, project_id: str, task_id: str) -> None:
    for entry in home_state.worktrees(store):
        if (entry["project"], entry["task"]) == (project_id, task_id):
            home_state.remove_worktree(store, entry["root"])


def accept(
    ctx: Context, note: Any, summary_file: Optional[str], prs: Sequence[str], left: Sequence[str]
) -> int:
    """``task accept``: the workflow and its task accepted together, on one note of the human's."""
    store, workspace = store_of(ctx), ctx.workspace
    refused = _checked_note(store, note)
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
    try:
        place = project_store.locate(ctx.root)
        project = project_store.load(place, store, project_id)
        _own_run(project, store, task_id, workspace.workflow)
        before = merged(project, store, task_id)
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)
    if before is not None and before["merged"]:
        return _refused(
            "%s is accepted and merged already: what is still to do is a follow-up, started with "
            "`start --task %s --request FILE`" % (name, name)
        )

    def record(acceptance: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """The Project's half, once the workflow's acceptance is recorded."""

        def change(project: project_store.Project) -> project_store.Project:
            run = _own_run(project, store, task_id, workspace.workflow)
            _task, link, _problem = workflow_mod.read_task(workspace.dir, workspace.workflow)
            project_store.add_decision(
                project,
                store,
                task_id,
                project_store.ACCEPT,
                str(note),
                workflow=workspace.workflow,
                tree=acceptance["tree"],
                base_sha=link.get("base_sha") or run.get("base_sha"),
                root=ctx.root,
                summary=summary or None,
            )
            run["snapshot"] = project_store.snapshot(workspace)
            entry = _entry(project, task_id)
            _add_prs(entry, prs)
            _add_left(entry, project_store.items(project.record, task_id, "left"), left)
            return project

        project = project_store.update(place, store, project_id, change)
        _unregister(store, project_id, task_id)
        return _accepted(project, store, task_id, bool(summary))

    return stages_review.accept(ctx, note, task=record)


def _accepted(
    project: project_store.Project, store: home_state.Store, task_id: str, summarised: bool
) -> Tuple[Dict[str, Any], List[str]]:
    """What ``task accept`` adds to the output of ``accept``, as JSON and as text."""
    name = task_name(project.id, task_id)
    on_main = merged(project, store, task_id)
    done = on_main is not None and on_main["merged"]
    cost = project_cost.figures(project, task_id, on_main)
    payload = {
        "project": project.id,
        "task_id": name,
        "state": metrics.MERGED if done else project_store.ACCEPTED,
        "cost": cost,
        "left": _shown_left(project, task_id),
    }
    lines = ["%s: %s" % (name, "accepted, and on main already" if done else "accepted")]
    budget = project_cost.budget_for(project, task_id)
    lines += [project_cost.describe(cost, budget), *_left_lines(payload["left"])]
    for line in (*project.warnings, *project_cost.warnings(name, cost, budget)):
        err("warning: %s" % plain(line))
    if not summarised:
        err("note: no summary was given (--summary-file): tasks that depend on %s will be told so" % name)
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
        items = project_store.items(project.record, task_id, "left")
        known = {item.get("id"): item for item in items}
        unknown = [each for each in done if each not in known]
        if unknown:
            raise ProjectError("no such leftover work: %s" % plain(", ".join(unknown)))
        for each in done:
            known[each]["done_at"] = known[each].get("done_at") or ws.utcnow()
        entry = _entry(project, task_id)
        _add_prs(entry, prs)
        _add_left(entry, items, left)
        return project

    try:
        project_id, task_id = _named(ctx, store, name)
        project = project_store.update(project_store.locate(ctx.root), store, project_id, change)
    except (ProjectError, home_state.HomeStateError) as exc:
        return _refused(exc)
    urls = project_store.entry(project.record, task_id)["prs"]
    payload = {
        "project": project.id,
        "task_id": task_name(project.id, task_id),
        "prs": [plain(url) for url in urls if isinstance(url, str)],
        "left": _shown_left(project, task_id),
        "warnings": [plain(line) for line in project.warnings],
    }
    if ctx.as_json:
        emit_json(payload)
        return EXIT_OK
    out("%s updated" % payload["task_id"])
    for line in (*("pull request: %s" % url for url in payload["prs"]), *_left_lines(payload["left"])):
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

    def change(project: project_store.Project) -> project_store.Project:
        state = project_store.derive_state(project, task_id, store).state
        if state in (project_store.ACCEPTED, project_store.REJECTED):
            raise ProjectError("%s is %s already" % (task_name(project.id, task_id), state))
        runs = project_store.items(project.record, task_id, "runs")
        workflow = runs[-1].get("workflow") if runs else None
        # The run it ends: one started within the same second is another (``project_store._open_run``).
        kind = project_store.REJECT
        project_store.add_decision(project, store, task_id, kind, str(note), workflow=workflow)
        return project

    try:
        project_id, task_id = _named(ctx, store, name)
        project = project_store.update(project_store.locate(ctx.root), store, project_id, change)
        _unregister(store, project_id, task_id)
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
