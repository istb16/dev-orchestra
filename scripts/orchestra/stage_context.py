"""What every 2.0 command runs in, and the one way a stage asks whether it may run.

The stage modules (``stages_design``, and PR 2's code stages), ``status``,
``stage_worker`` and ``commands`` all open a :class:`Context` and, for a
stage, call :func:`cast_and_gate`. They live here rather than in one of the
stage modules, so a read-only command does not load a stage's prompts,
review fan-out and ledger to get them, and no stage module becomes the base
the others import.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, NamedTuple, Optional, Tuple, Union

from . import cast as cast_mod
from . import config as config_mod
from . import config_paths, home_state, stage_gate
from . import workflow as workflow_mod
from . import workspace as ws
from .console import err


class ContextError(Exception):
    """The command has no workflow to run in: a configuration, a home or a workflow id refused."""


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
        if create:
            workflow = workflow_mod.ensure(where, requested)
        else:
            workflow, _origin = workflow_mod.resolve(where, requested)
    except (config_mod.ConfigError, workflow_mod.WorkflowError) as exc:
        raise ContextError(str(exc)) from None
    workspace = ws.Workspace(root, where, workflow)
    store: Optional[home_state.Store] = None
    try:
        store = home_state.open_store(root)
    except home_state.HomeStateError as exc:
        if need_store:
            raise ContextError(str(exc)) from None
    return Context(root, loaded, workspace, store, as_json)


def stop_before_git(start: str, requested: str = "") -> Optional[stage_gate.Refusal]:
    """The scope-stop refusal of the workflow a command run from ``start`` is in, found without git.

    :func:`open_context` asks git for the repository's top; after a scope
    stop no git call may be made at all (T2 plan, 4a), so the commands a
    stop refuses ask this first. The home is found from the filesystem
    (``home_state.open_store``), and so is the top (the nearest ``.git``,
    as ``config_paths.repository_root`` finds it), from which the workflow's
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
            workflow, _origin = workflow_mod.resolve(where, requested)
            recorded = ws.Workspace(top, where, workflow).read_state().get("scope_stop")
        except (config_mod.ConfigError, workflow_mod.WorkflowError, OSError):
            recorded = None
    return stage_gate.stop_refusal(recorded, stop)


def store_of(ctx: Context) -> home_state.Store:
    """The context's store; a stage command's context always has one."""
    if ctx.store is None:  # open_context(need_store=True) never leaves it so
        raise ContextError("the 2.0 home cannot be opened")
    return ctx.store


def refuse(refusal: stage_gate.Refusal) -> int:
    """Say ``refusal`` on stderr, a line at a time; its exit code."""
    for line in refusal.message.splitlines() or [""]:
        err(line)
    return refusal.exit


def cast_and_gate(
    ctx: Context,
    gate: str,
    args: Optional[Dict[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Union[int, Dict[str, Any]]:
    """The cast, once the scope stop, the cast's own checks and ``stage_gate.check`` let ``gate`` run.

    The exit code of the first refusal otherwise, said on stderr. The scope
    stop is asked before the cast is read, so it is the refusal a stopped
    workflow gives whatever else is wrong with it. ``env`` is the
    environment a human gate is judged in (this process's by default).
    """
    found = cast_and_checked(ctx, gate, args, env)
    return found if isinstance(found, int) else found[0]


def cast_and_checked(
    ctx: Context,
    gate: str,
    args: Optional[Dict[str, Any]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Union[int, Tuple[Dict[str, Any], Any]]:
    """:func:`cast_and_gate`, with what the row checked (``stage_gate.evaluate``) beside the cast.

    For ``design_review`` that is the ``stage_gate.DesignRound`` held to the
    row's limits, which the handler runs as it is rather than reading again.
    """
    store = store_of(ctx)
    stopped = stage_gate.scope_stop_refusal(ctx.workspace, store)
    if stopped:
        return refuse(stopped)
    try:
        cast = cast_mod.load(ctx.workspace, store)
    except cast_mod.CastError as exc:
        err(str(exc))
        return stage_gate.EXIT_REFUSED
    found = stage_gate.evaluate(gate, ctx.workspace, cast, ctx.loaded, store, args or {}, env)
    if isinstance(found, stage_gate.Refusal):
        return refuse(found)
    return cast, found
