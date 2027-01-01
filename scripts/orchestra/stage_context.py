"""What every 2.0 command runs in, and the one way a stage asks whether it may run.

The stage modules (``stages_design``, ``stages_build``, ``stages_review``), ``status``,
``stage_worker`` and ``commands`` all open a :class:`Context` and, for a
stage, call :func:`cast_and_gate`. They live here rather than in one of the
stage modules, so a read-only command does not load a stage's prompts,
review fan-out and ledger to get them, and no stage module becomes the base
the others import.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Mapping, NamedTuple, Optional, Tuple, Union

from . import approval as approval_mod
from . import cast as cast_mod
from . import config as config_mod
from . import config_paths, home_state, interventions, records, stage_gate
from . import ledger as ledger_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .console import err, plain


class ContextError(Exception):
    """The command has no workflow to run in: a configuration, a home or a workflow id refused.

    ``check`` names which: ``config``, ``home``, ``workflow`` or ``repository``
    (``doctor`` reports the failure under it).
    """

    def __init__(self, message: str, check: str = "config") -> None:
        super().__init__(message)
        self.check = check


class Context(NamedTuple):
    """What every handler reads: the repository, its configuration, the workflow and the home."""

    root: str
    loaded: config_mod.LoadedConfig
    workspace: ws.Workspace
    #: None only for a read-only command run where the home cannot be opened.
    store: Optional[home_state.Store]
    as_json: bool = False
    #: The id of the detached job this process runs as a stage worker; "" in the foreground.
    job_id: str = ""


def _requested(root: str, requested: str) -> str:
    """``requested``, or the workflow of the Project task the worktree at ``root`` runs.

    The 2.0 home's registry decides, whatever the session, unless
    ``--workflow`` or the environment names a workflow. "" when neither does
    and the worktree runs no task: ``workflow.resolve`` goes on from there.
    """
    if requested or (os.environ.get(workflow_mod.WORKFLOW_ENV) or "").strip():
        return requested
    try:
        entry = home_state.worktree(home_state.open_store(root), root)
    except home_state.HomeStateError:
        return ""  # the caller opens the store too, and says so where it needs one
    return entry["workflow"] if entry is not None else ""


def open_context(
    start: str,
    requested: str = "",
    as_json: bool = False,
    create: bool = False,
    container: Optional[str] = None,
    need_store: bool = True,
) -> Context:
    """The context of a command run from ``start``; :class:`ContextError` when there is none.

    ``create`` records the workflow as the one this checkout is on
    (``workflow.ensure``), which only ``start`` does; every other command
    resolves it without writing. ``container`` is a stage worker's, taken
    from its job record. ``need_store`` False lets a read-only command go on
    when the home cannot be opened.
    """
    try:
        loaded = config_mod.load(start, validate_result=False)
        root = loaded.root
        where = container or loaded.workspace_dir(root)
        requested = _requested(root, requested)
        if create:
            workflow = workflow_mod.ensure(where, requested)
        else:
            workflow, _origin = workflow_mod.resolve(where, requested)
    except config_mod.ConfigError as exc:
        raise ContextError(str(exc), "config") from None
    except workflow_mod.WorkflowError as exc:
        raise ContextError(str(exc), "workflow") from None
    workspace = ws.Workspace(root, where, workflow)
    store: Optional[home_state.Store] = None
    try:
        store = home_state.open_store(root)
    except home_state.HomeStateError as exc:
        if need_store:
            raise ContextError(str(exc), "home") from None
    return Context(root, loaded, workspace, store, as_json)


def open_context_without_git(
    start: str, requested: str = "", as_json: bool = False, need_store: bool = True
) -> Context:
    """:func:`open_context` for a command a scope stop does not refuse, found with no git call.

    After a stop no git call may be made, yet ``status``, ``jobs``,
    ``intervene`` and ``stop clear`` still run and read or write the records.
    The repository's top is the nearest ``.git`` entry
    (``config_paths.repository_root``) and the workflow is resolved there, as
    :func:`stop_before_git` does; the configuration is told that top, so
    nothing later asks git for it. ``records`` makes no git call.
    """
    top = config_paths.repository_root(start)
    if top is None:
        raise ContextError("no repository here: no .git entry above %s" % start, "repository")
    try:
        loaded = config_mod.load(start, validate_result=False)
        loaded._root = top  # the top found on the filesystem, so `root` asks git nothing
        where = loaded.workspace_dir(top)
        workflow, _origin = workflow_mod.resolve(where, _requested(top, requested))
    except config_mod.ConfigError as exc:
        raise ContextError(str(exc), "config") from None
    except workflow_mod.WorkflowError as exc:
        raise ContextError(str(exc), "workflow") from None
    store: Optional[home_state.Store] = None
    try:
        store = home_state.open_store(top)
    except home_state.HomeStateError as exc:
        if need_store:
            raise ContextError(str(exc), "home") from None
    return Context(top, loaded, ws.Workspace(top, where, workflow), store, as_json)


def stop_before_git(start: str, requested: str = "") -> Optional[stage_gate.Refusal]:
    """The scope-stop refusal of the workflow a command run from ``start`` is in, found without git.

    :func:`open_context` asks git for the repository's top; after a scope stop
    no git call may be made at all, so the commands a stop refuses ask this
    first. The home is found from the filesystem (``home_state.open_store``),
    and so is the top (the nearest ``.git``, as
    ``config_paths.repository_root`` finds it), from which the workflow's
    ``state.json`` is read. None when there is no stop -- or no home or
    workflow to read one from, which :func:`open_context` then reports.
    """
    try:
        store = home_state.open_store(start)
    except home_state.HomeStateError:
        return None
    stop = home_state.read_stop(store)
    recorded = None
    top = config_paths.repository_root(start)
    if top is not None:
        try:
            loaded = config_mod.load(start, validate_result=False)
            where = loaded.workspace_dir(top)
            workflow, _origin = workflow_mod.resolve(where, _requested(top, requested))
            recorded = ws.Workspace(top, where, workflow).read_state().get("scope_stop")
        except (config_mod.ConfigError, workflow_mod.WorkflowError, OSError):
            recorded = None
    return stage_gate.stop_refusal(recorded, stop)


def store_of(ctx: Context) -> home_state.Store:
    """The context's store; a stage command's context always has one."""
    if ctx.store is None:  # open_context(need_store=True) never leaves it so
        raise ContextError("the 2.0 home cannot be opened", "home")
    return ctx.store


def budget_spent(exc: ledger_mod.BudgetExhausted) -> int:
    """Say that an attempt was refused for its budget; exit 3."""
    err("budget spent: %s" % exc)
    err("Report what is still open to the human instead of retrying. Exit 3.")
    return ledger_mod.EXIT_BUDGET_EXHAUSTED


def refuse(refusal: stage_gate.Refusal) -> int:
    """Say ``refusal`` on stderr, a line at a time, then its warnings; its exit code."""
    for line in refusal.message.splitlines() or [""]:
        err(line)
    for line in refusal.warnings:
        err("warning: %s" % plain(line))
    return refusal.exit


def refuse_with(message: Any) -> int:
    """:func:`refuse` with ``message`` alone: exit 2."""
    return refuse(stage_gate.Refusal(stage_gate.EXIT_REFUSED, str(message)))


def recast_refused(ctx: Context, cast: Mapping[str, Any], what: str) -> Optional[int]:
    """Exit 5, said, when what the command itself changed in ``cast`` ended the approval; None otherwise.

    ``implement``, ``review`` and ``fix`` ask it after their last change to
    the cast and before anything runs. The CLI's own cuts leave the approval
    as it is, but they may drop the human's word to go on over the limit
    (``stage_gate.cast_refusal``, under ``gates.level: A`` only).
    """
    refusal = stage_gate.cast_refusal(ctx.loaded, ctx.workspace.read_state(), cast, what)
    return refuse(refusal) if refusal else None


def cast_and_gate(
    ctx: Context,
    gate: str,
    args: Optional[Dict[str, Any]] = None,
) -> Union[int, Dict[str, Any]]:
    """The cast, once the scope stop, the cast's own checks and ``stage_gate.check`` let ``gate`` run.

    The exit code of the first refusal otherwise, said on stderr. The scope
    stop is asked before the cast is read, so it is the refusal a stopped
    workflow gives whatever else is wrong with it.
    """
    found = cast_and_checked(ctx, gate, args)
    return found if isinstance(found, int) else found[0]


def observe_records(ctx: Context) -> Optional[int]:
    """``interventions.observe`` the command ``commands.dispatch`` named; exit 2 when the records refuse.

    Verifies the records and commits what the verify found, then classifies the
    command. Called by :func:`cast_and_checked` before the cast is loaded, and
    at its entry by a handler that never reaches it (``stop clear``, ``jobs
    cancel``). A records lock held past its wait, or a workflow with no usable
    git directory for the head, refuses the command before anything runs. A
    handler run outside ``dispatch`` observes nothing.
    """
    try:
        interventions.observe_pending(ctx)
    except records.RecordsError as exc:
        err(str(exc))
        return stage_gate.EXIT_REFUSED
    return None


def redaction_refused(text: Optional[str]) -> Optional[int]:
    """Exit 2, said, when the human's ``text`` cannot be stored as it is; None otherwise.

    For ``--note`` on every human gate and ``questions answer --text``: the
    words are kept verbatim (``approvals.jsonl``, ``state.json``), so one that
    ``ws.redact`` would mask, or that no file can hold, is refused rather
    than stored.
    """
    if isinstance(text, str) and not approval_mod.encodable(text):
        return refuse_with("the text is not valid UTF-8 on the command line")
    refusal = records.redaction_refusal(text if isinstance(text, str) else None)
    if not refusal:
        return None
    err(refusal)
    return stage_gate.EXIT_REFUSED


def note_refused(store: home_state.Store, note: Any, asking: Optional[ws.Workspace] = None) -> Optional[int]:
    """The refusal a human gate with no row in ``stage_gate`` makes of its note, its environment and the
    live runs, said; None when it may go on. ``asking`` is ``stage_gate.human_gate_refusal``'s."""
    refusal = stage_gate.human_gate_refusal(store, note, asking=asking)
    return refuse(refusal) if refusal else redaction_refused(note)


def mirror_approval(ctx: Context, gate: str, text: Optional[str], **fields: Any) -> None:
    """Append ``gate``'s ``approvals.jsonl`` line, after the gate's own record in ``state.json``.

    ``state.json`` stays the source the gates are judged by: a mirror that
    cannot be written is said on stderr and leaves the gate recorded.
    """
    try:
        interventions.record_approval(ctx, gate, text, **fields)
    except records.RecordsError as exc:
        err("warning: the %s line of approvals.jsonl was not written: %s" % (gate, exc))


def cast_and_checked(
    ctx: Context,
    gate: str,
    args: Optional[Dict[str, Any]] = None,
) -> Union[int, Tuple[Dict[str, Any], Any]]:
    """:func:`cast_and_gate`, with what the row checked (``stage_gate.evaluate``) beside the cast.

    For ``design_review`` that is the ``stage_gate.DesignRound`` held to the
    row's limits, which the handler runs as it is rather than reading again.
    """
    store = store_of(ctx)
    stopped = stage_gate.scope_stop_refusal(ctx.workspace, store)
    if stopped:
        return refuse(stopped)
    # The records are verified before the cast is read or the row checked, so
    # an edit made by hand is recorded even when the row then refuses.
    busy = observe_records(ctx)
    if busy is not None:
        return busy
    try:
        cast = cast_mod.load(ctx.workspace, store)
    except cast_mod.CastError as exc:
        err(str(exc))
        return refused_by_gate(ctx, stage_gate.EXIT_REFUSED)
    found = stage_gate.evaluate(gate, ctx.workspace, cast, ctx.loaded, store, args or {})
    if isinstance(found, stage_gate.Refusal):
        if found.moved:  # the observation stays: ``conclude`` writes the step that comes first now
            interventions.note_step_moved(ctx)
            return refuse(found)
        return refused_by_gate(ctx, refuse(found))
    return cast, found


def refused_by_gate(ctx: Context, code: int) -> int:
    """``code``, once the command's observation is let go: a refusal of the gate writes no record.

    Whatever its exit (2, 3, 5, 6, 10), a command the cast or the gate refused
    ran nothing, so neither its kinds nor a new ``next.json`` are written; what
    ``observe``'s verify found is kept. The one refusal that does not come here
    is a ``Refusal`` marked ``moved``.
    """
    try:
        interventions.discard(ctx)
    except records.RecordsError as exc:
        err("warning: %s" % exc)
    return code
