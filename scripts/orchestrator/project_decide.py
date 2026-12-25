"""What the human-decision commands decide before they write (experimental, #437).

``project task confirm``, ``accept``, ``reject``, ``send-back``, ``hold``
and ``resume`` each record one decision: they rewrite ``tasks.<id>.decision``
and append the same entry to ``decision_history``. The state the task moves
to is ``project_state._stored_state`` of that decision; nothing here changes
how a state is worked out.

Nothing here writes a file. The reads are the workflow's ``state.json``
(``read_acceptance``, through ``project_store.read_contained``) and the git
calls of the accept checks, which make tree objects as ``workflow accept``
does and touch no index, HEAD or ref.

These commands keep records; they do not authorize. ``by`` is a label the
environment decides, and ``workflow accept`` is open to whoever runs it.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from . import acceptance, review_tests
from . import project_run as run
from . import project_state as state_mod
from . import project_store as store
from . import project_workflows as workflows_mod
from . import workflow as workflow_mod
from . import workspace as ws

#: Each command, and the decision kind it records.
COMMANDS = {
    "confirm": "confirmed",
    "accept": "accepted",
    "reject": "rejected",
    "send-back": "sent-back",
    "hold": "held",
    "resume": "resumed",
}
if sorted(COMMANDS.values()) != sorted(state_mod.DECISION_KINDS):  # pragma: no cover
    raise RuntimeError("project_decide.COMMANDS does not cover project_state.DECISION_KINDS")

#: The stored states each command takes a task from.
FROM = {
    "confirm": ("draft",),
    "accept": ("awaiting-acceptance",),
    "reject": ("draft", "ready", "awaiting-acceptance", "on-hold"),
    "send-back": ("awaiting-acceptance",),
    "hold": ("ready", "running", "awaiting-acceptance"),
    "resume": ("on-hold", "rejected"),
}
#: The stored state each command leaves the task in.
TO = {
    "confirm": "ready",
    "accept": "done",
    "reject": "rejected",
    "send-back": "running",
    "hold": "on-hold",
    "resume": "ready",
}
#: What each command's entry records besides the decision: the task file's hash, or the reported tree.
RECORDS = {command: ("tree" if command in ("accept", "send-back") else "task_hash") for command in COMMANDS}
#: The commands whose ``--note`` (the reason) is required.
NOTE_REQUIRED = frozenset(["reject", "send-back", "hold"])
#: The longest note, counted before credentials are redacted.
NOTE_MAX = 2000
#: What ``by`` may be.
BY = ("human", "model")


# --------------------------------------------------------------------------- transitions


def allowed_from(state: str) -> List[str]:
    """The commands that take a task in stored ``state``, in table order."""
    return [command for command in COMMANDS if state in FROM[command]]


def transition_verdict(command: str, task: state_mod.TaskView, record: Mapping[str, Any]) -> run.Verdict:
    """Whether ``command`` may move ``task`` (its stored ``record``) from its stored state."""
    state = task.state
    if state in FROM[command]:
        return run.go()
    if command == "reject" and state == "running":
        current, _ = state_mod.current_entry(record)
        if state_mod.fresh_send_back(task.decision, current):
            return run.stop(
                2,
                "task %s is sent back and no workflow is started since: start it (project task start %s) "
                'or hold it (project task hold %s --note "...") first, then reject it'
                % (task.id, task.id, task.id),
            )
        return run.stop(
            2,
            "task %s is running: report it (project task report %s) or hold it (project task hold %s "
            '--note "...") first, then reject it' % (task.id, task.id, task.id),
        )
    allowed = allowed_from(state)
    return run.stop(
        2,
        "task %s is %s, and %s takes a task that is %s; from %s: %s"
        % (
            task.id,
            state,
            command,
            " or ".join(FROM[command]),
            state,
            ", ".join(allowed) if allowed else "no decision moves it",
        ),
    )


def to_state_problem(
    command: str, decision: Dict[str, Any], current: Optional[Dict[str, Any]], task_id: str
) -> str:
    """Why ``decision`` would not leave the task in ``TO[command]``, or "".

    Only a workflow linked in the same second as the decision does that.
    """
    if command == "send-back" and current is not None and not current["started_at"] < decision["at"]:
        return (
            "workflow %s of task %s was started in this same second as the send-back; "
            "run the command again in a second" % (state_mod.plain(current.get("id")), task_id)
        )
    if state_mod._stored_state(decision, current) == TO[command]:
        return ""
    return "a workflow was linked to task %s in this same second; run the command again in a second" % task_id


def clock_verdict(
    decision: Optional[Mapping[str, Any]], current: Optional[Mapping[str, Any]], now: str
) -> Optional[run.Verdict]:
    """A refusal when ``now`` is before the decision, the current link or its report; None to go on.

    Equal times are allowed.
    """
    if decision is not None and now < decision["at"]:
        return run.stop(
            2,
            "the decision is recorded at %s, later than now; check the clock and try again after %s"
            % (decision["at"], decision["at"]),
        )
    started = current.get("started_at") if current is not None else None
    if state_mod.is_stamp(started) and now < str(started):
        return run.stop(
            2,
            "workflow %s is linked at %s, later than now; check the clock and try again after %s"
            % (state_mod.plain(current.get("id") if current is not None else None), started, started),
        )
    reported = current.get("reported_at") if current is not None else None
    if state_mod.is_stamp(reported) and now < str(reported):
        return run.stop(
            2,
            "workflow %s is reported at %s, later than now; check the clock and try again after %s"
            % (state_mod.plain(current.get("id") if current is not None else None), reported, reported),
        )
    return None


# --------------------------------------------------------------------------- notes and who


def note_problem(note: Any, required: bool) -> str:
    """Why ``note`` cannot be recorded, or "": one line, no control character, at most 2000 characters."""
    if note is None or (isinstance(note, str) and note.strip() == ""):
        return 'a note is required: give the reason with --note "..."' if required else ""
    if not isinstance(note, str):
        return "the note is not text"
    if "\n" in note or "\r" in note:
        return "the note must be one line"
    if state_mod.CONTROL.search(note):
        return "the note holds a control character"
    if len(note) > NOTE_MAX:
        return "the note is longer than %d characters" % NOTE_MAX
    return ""


def stored_note(note: Optional[str]) -> Optional[str]:
    """The note as it is stored: redacted; None for none.

    ``ws.redact`` only shortens: every secret it takes is at least 12
    characters and becomes the 10 of ``[redacted]``.
    """
    if note is None or note.strip() == "":
        return None
    return ws.redact(note)


def decided_by(environ: Optional[Mapping[str, str]] = None) -> str:
    """``model`` when a host session variable is set, otherwise ``human``: a label, not a proof."""
    env = os.environ if environ is None else environ
    for name in workflow_mod.SESSION_ENV:
        if (env.get(name) or "").strip():
            return "model"
    return "human"


def send_back_view(decision: Mapping[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """A send-back as ``project task start`` shows it: ``{note, at, by}``, and notes on what was left out."""
    notes: List[str] = []
    raw = decision.get("note")
    note: Optional[str] = None
    if raw is not None:
        problem = note_problem(raw, required=False)
        if problem:
            notes.append("the send-back note is not shown: %s" % problem)
        else:
            note = stored_note(raw)
    by = decision.get("by")
    return {"note": note, "at": decision.get("at"), "by": by if by in BY else None}, notes


# --------------------------------------------------------------------------- the history entry


def history_entry(
    command: str, at: str, by: str, note: Optional[str], recorded: Optional[str], workflow: Optional[str]
) -> Dict[str, Any]:
    """The entry ``command`` writes as ``decision`` and appends to ``decision_history``."""
    return {
        "kind": COMMANDS[command],
        "at": at,
        "by": by,
        "note": stored_note(note),
        RECORDS[command]: recorded,
        "workflow": workflow,
    }


def history_problem(entry: Any) -> str:
    """Why ``entry`` is not a history entry to write, or ""."""
    if not isinstance(entry, dict):
        return "the entry is not a mapping"
    kind = entry.get("kind")
    if kind not in state_mod.DECISION_KINDS:
        return "kind %s is not one of %s" % (store.shown(kind), ", ".join(state_mod.DECISION_KINDS))
    if not state_mod.is_stamp(entry.get("at")):
        return "at %s is not a time YYYY-MM-DDTHH:MM:SSZ" % store.shown(entry.get("at"))
    if entry.get("by") not in BY:
        return "by %s is not human or model" % store.shown(entry.get("by"))
    note = entry.get("note")
    if note is not None and note_problem(note, required=False):
        return "note: %s" % note_problem(note, required=False)
    if ("task_hash" in entry) == ("tree" in entry):
        return "the entry must hold exactly one of task_hash and tree"
    if "task_hash" in entry and not state_mod.is_task_hash(entry["task_hash"]):
        return "task_hash %s is not a sha256" % store.shown(entry["task_hash"])
    if "tree" in entry:
        tree = entry["tree"]
        if tree is None:
            if kind != "sent-back":
                return "tree may be null only for a send-back"
        elif store.commit_id_problem(tree):
            return "tree: %s" % store.commit_id_problem(tree)
    workflow = entry.get("workflow")
    if workflow is not None and store.workflow_ref_problem(workflow):
        return store.workflow_ref_problem(workflow)
    return ""


# --------------------------------------------------------------------------- accept


def last_report(record: Mapping[str, Any], wf_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The last ``results[]`` entry of workflow ``wf_id``, or None; earlier workflows' are passed over."""
    results = record.get("results")
    found = None
    for result in results if isinstance(results, list) else []:
        if isinstance(result, dict) and wf_id is not None and result.get("workflow") == wf_id:
            found = result
    return found


def read_acceptance(paths: store.Paths, wf_id: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """``(entry, problem)``: workflow ``wf_id``'s ``workflow accept`` record, read-only.

    No ``state.json``, or one without a valid record, is ``(None, "")``; one
    that cannot be read or is not a mapping is ``(None, why)``.
    """
    try:
        raw = store.read_contained(
            paths.workspace, [ws.WORKFLOWS, wf_id, "state.json"], run.WORKFLOW_STATE_CAP
        )
    except store.ProjectError as exc:
        return None, "the state.json of workflow %s cannot be read (%s)" % (wf_id, exc)
    if raw is None:
        return None, ""
    data, problem = store.json_of(raw)
    if problem:
        return None, "the state.json of workflow %s %s" % (wf_id, problem)
    return acceptance.entry_of(data), ""


def _send_back_step(task_id: str, project_id: str) -> str:
    return 'project task send-back %s --project %s --note "..."' % (task_id, project_id)


def tree_mismatch_message(root: str, paths: store.Paths, reported: str, working: str) -> str:
    """What differs between the reported tree and the working tree, with the definition files apart."""
    found = review_tests.tree_diff_paths(root, reported, working)
    if found is None:
        return "the working tree differs from the tree reported (git could not list the files)"
    folders = [
        folder
        for folder in (run._inside(root, paths.workspace), run._inside(root, paths.projects_dir))
        if folder
    ]
    others = run._outside_folders(found, folders)
    definitions = [path for path in found if path not in others]
    parts = []
    if others:
        parts.append(
            "the working tree differs from the tree reported in: %s"
            % ", ".join(acceptance.capped(run.shown_paths(others)))
        )
    if definitions:
        parts.append(
            "Project definition files edited after the report: %s"
            % ", ".join(acceptance.capped(run.shown_paths(definitions)))
        )
    if not parts:
        parts.append("the working tree differs from the tree reported")
    return "; ".join(parts)


def _submodule_refusal(task_id: str, dirty: Optional[List[str]]) -> Optional[run.Verdict]:
    if dirty is None:
        return run.stop(2, "not accepting task %s: git could not check the submodules" % task_id)
    if dirty:
        return run.stop(
            2,
            "not accepting task %s: uncommitted changes inside submodule(s): %s; commit them first"
            % (task_id, ", ".join(acceptance.capped(run.shown_paths(dirty)))),
        )
    return None


def accept_verdict(
    paths: store.Paths,
    root: str,
    listed: Iterable[str],
    task: state_mod.TaskView,
    record: Mapping[str, Any],
    project_id: str,
) -> Tuple[run.Verdict, Optional[str], Optional[str], List[str]]:
    """Whether ``task`` may be accepted: ``(verdict, the reported tree, the workflow, notes)``.

    Exit 8 when the workflow has no ``workflow accept`` record; 2 for a
    report without a valid tree, a workflow not there to read, dirty
    submodules, a working tree git cannot write, and a record or working
    tree that is not the reported tree.
    """
    notes: List[str] = []
    current, _ = state_mod.current_entry(record)
    wf_id = str(current["id"]) if current is not None else None
    if wf_id is None:
        return run.stop(2, "task %s has no current workflow to accept" % task.id), None, None, notes
    report = last_report(record, wf_id)
    tree = report.get("tree") if report is not None else None
    if not isinstance(tree, str) or store.commit_id_problem(tree):
        return (
            run.stop(
                2,
                "the report of workflow %s holds no valid tree, so what was reported is not known: "
                "send the task back (%s), then start and report it again"
                % (wf_id, _send_back_step(task.id, project_id)),
            ),
            None,
            wf_id,
            notes,
        )
    if wf_id not in set(listed):
        return (
            run.stop(2, "workflow %s is not in the workspace, so its acceptance cannot be read" % wf_id),
            tree,
            wf_id,
            notes,
        )
    if workflows_mod.linked_folder(paths, wf_id):
        return run.stop(2, "workflow %s is reached through a link" % wf_id), tree, wf_id, notes
    entry, problem = read_acceptance(paths, wf_id)
    if problem:
        return run.stop(2, state_mod.plain(problem)), tree, wf_id, notes
    if entry is None:
        return (
            run.stop(
                acceptance.EXIT_NOT_ACCEPTED,
                "workflow %s has no acceptance recorded: after the human's answer run "
                'dev-orchestra --workflow %s workflow accept --note "...", '
                "then project task accept %s --project %s" % (wf_id, wf_id, task.id, project_id),
            ),
            tree,
            wf_id,
            notes,
        )
    if entry["tree"] != tree:
        return (
            run.stop(
                2,
                "the acceptance of workflow %s is of tree %s, not of the tree reported (%s): "
                "with the reported tree checked out, accept again with "
                'dev-orchestra --workflow %s workflow accept --note "...", or send the task back (%s)'
                % (wf_id, entry["tree"], tree, wf_id, _send_back_step(task.id, project_id)),
            ),
            tree,
            wf_id,
            notes,
        )
    refused = _submodule_refusal(task.id, acceptance.dirty_submodules(root))
    if refused is not None:
        return refused, tree, wf_id, notes
    working = acceptance.working_tree(root)
    if not working:
        return run.stop(2, "git could not read the working tree"), tree, wf_id, notes
    if working != tree:
        return (
            run.stop(
                2,
                "not accepting task %s: %s. Put only those files back as they were reported "
                "(git restore --source=%s --worktree -- <path>, in the repository root; "
                "delete one added since), "
                "or send the task back (%s), then start and report it again"
                % (
                    task.id,
                    tree_mismatch_message(root, paths, tree, working),
                    tree,
                    _send_back_step(task.id, project_id),
                ),
            ),
            tree,
            wf_id,
            notes,
        )
    if not entry.get("note"):
        notes.append("the acceptance of workflow %s has no note: the human's words are not recorded" % wf_id)
    return run.go(wf_id), tree, wf_id, notes


def _tree_in_lock(root: str) -> str:
    """The working tree as ``recheck_accept`` reads it, under the state lock."""
    return acceptance.working_tree(root)


def recheck_accept(root: str, paths: store.Paths, wf_id: str, reported_tree: str) -> str:
    """Why the accept checks no longer hold under the lock (``changed while accepting: ...``), or "".

    The acceptance record, the submodules and the working tree are read again.
    """
    entry, problem = read_acceptance(paths, wf_id)
    if problem or entry is None or entry["tree"] != reported_tree:
        return (
            "changed while accepting: the acceptance of workflow %s is gone or no longer of the tree "
            "reported; run the command again" % wf_id
        )
    dirty = acceptance.dirty_submodules(root)
    if dirty is None:
        return "changed while accepting: git could not check the submodules; run the command again"
    if dirty:
        return (
            "changed while accepting: uncommitted changes inside submodule(s): %s; commit them first"
            % ", ".join(acceptance.capped(run.shown_paths(dirty)))
        )
    if _tree_in_lock(root) != reported_tree:
        return (
            "changed while accepting: the working tree is no longer the tree reported; run the command again"
        )
    return ""


# --------------------------------------------------------------------------- dependents


def dependents(views: Iterable[state_mod.TaskView], task_id: str) -> List[Dict[str, Any]]:
    """The tasks that depend on ``task_id``, by id: ``{task, shown, startable}``.

    ``startable`` agrees with ``project show``'s ``next``.
    """
    return [
        {"task": view.id, "shown": view.shown, "startable": view.next_command is not None}
        for view in sorted(views, key=lambda view: view.id)
        if task_id in view.depends_on
    ]
