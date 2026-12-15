"""The code half's stages that run what a role wrote (``test``), and ``stop clear``, the way out of a stop.

``test`` runs the commands ``start`` froze (``execution/test-commands.json``,
checked against its digest in the 2.0 home) one after another in the
repository, through ``execution``, inside ``stage_runner.guarded(kind="test")``:
the refs, the workflow directory, the protected paths and the change set are
taken before and checked after, and any change there is a scope stop (exit
10). Its event is ``test``, or ``re-test`` when the latest writing run was
the fixer's, with ``review_tests.tree_detail`` -- the tree tested, which
``review`` and ``accept`` compare the current tree against -- and each
command's outcome. The test events are pinned in the home under the state
lock before the event is written, as the approval is.

**``test`` runs role-written code unsandboxed.** The child's environment is
``push_guard.guard_env``'s -- no ``GIT_*``, no ``*_ASKPASS``, no ``*_TOKEN``,
no ``SSH_AUTH_SOCK``, git's protocols refused -- unless the global
``tests.guard: false`` is set, which the event records as ``guarded:
false``. That is all: the code can still read ``~/.ssh``, the ``gh`` keyring
and other credential files, and can push or merge with them; it can also
remove the live marker and call a gate command, or leave a process behind
that acts after the run (T2 plan, 4c items 2 and 3). The guarded run catches
what it does to the repository while it runs, not what it does elsewhere.

``stop clear --note "<human's words>"`` lifts a recorded scope stop: the
home's record and ``state["scope_stop"]`` both. It is a human gate --
refused without a one-line note, from a launched role's environment, or while
a role run is live -- and it is the one command a stop does not refuse.

``implement`` and ``fix`` come here with the rest of the code half.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, List

from . import cast as cast_mod
from . import execution, home_state, host, pipeline, push_guard, review_tests, stage_gate, stage_runner
from . import workspace as ws
from .console import emit_json, err, out
from .stage_context import Context, cast_and_gate
from .stage_context import refuse as _refuse
from .stage_context import store_of as _store
from .stages_design import detach_stage

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED
EXIT_SCOPE_STOP = stage_gate.EXIT_SCOPE_STOP

#: Where the output of the last ``test`` is kept, beside the frozen commands.
TEST_LOG = "test.log"

#: How long one test command may run.
TEST_TIMEOUT = 3600.0

#: The ``test`` row: its live marker's stage and its detached job's.
_TEST = pipeline.by_command("test")

#: The event of a stop clear.
STOP_CLEAR_EVENT = "stop_clear"


def test_log_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.execution_dir, TEST_LOG)


def _stop_lines(stop: Dict[str, Any]) -> List[str]:
    detail = stop.get("detail")
    shown = detail if isinstance(detail, list) else [detail]
    later = stop.get("later") if isinstance(stop.get("later"), list) else []
    kind = stop.get("kind")
    if later:
        latest = later[-1]
        kind, shown = latest.get("kind"), latest.get("detail")
        shown = shown if isinstance(shown, list) else [shown]
    lines = ["scope stop (%s): touch nothing and report this to the human" % kind]
    lines += ["  %s" % item for item in shown if item]
    lines.append('only `stop clear --note "<the human\'s words>"` lifts it')
    return lines


def _command_entry(command: List[str], outcome: execution.ExecOutcome) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"command": list(command), "status": "ok" if outcome.ok else "failed"}
    entry.update(outcome.to_dict())
    return entry


def _log_text(commands: List[List[str]], outcomes: List[execution.ExecOutcome]) -> str:
    parts: List[str] = []
    for command, outcome in zip(commands, outcomes, strict=False):
        parts.append("$ %s\n" % " ".join(command))
        parts.append(outcome.stdout)
        if outcome.stderr:
            parts.append(outcome.stderr)
        parts.append("[exit %s]\n\n" % outcome.exit_code)
    return "".join(parts)


def test(ctx: Context, detach: bool = False) -> int:
    """``test [--detach]``: run the frozen test commands, guarded; exit 0, 1 (a command failed) or 10.

    Refused (2) when no implement or fix is recorded. Each command runs in
    the repository's top with the guard environment (see the module
    docstring); the first one that fails ends the run, as a failed suite
    needs nothing after it to be reported. The event is recorded only after
    the guarded run's checks pass: before then the CLI writes nothing to the
    workflow directory, the test log included.
    """
    cast = cast_and_gate(ctx, "test", {})
    if isinstance(cast, int):
        return cast
    if detach:
        return detach_stage(ctx, "test", {})
    workspace, store = ctx.workspace, _store(ctx)
    try:
        commands = cast_mod.load_test_commands(workspace, store)
    except cast_mod.CastError as exc:
        err(str(exc))
        return EXIT_REFUSED
    guard = ctx.loaded.tests_settings().guard
    env = push_guard.guard_env(os.environ) if guard else dict(os.environ)
    writer = stage_gate.last_writer(workspace.read_state()) or {}
    event_stage = review_tests.TEST_STAGES[1 if writer.get("stage") == "review_fixer" else 0]
    log = test_log_path(workspace)

    def run_all() -> List[execution.ExecOutcome]:
        outcomes: List[execution.ExecOutcome] = []
        for command in commands:
            outcome = execution.execute(command, workspace.root, timeout=TEST_TIMEOUT, env=env)
            outcomes.append(outcome)
            if not outcome.ok:
                break
        return outcomes

    try:
        found = stage_runner.guarded(
            workspace, store, "test", workspace.root, run_all, stage=_TEST.job, skip=[log]
        )
    except stage_runner.GuardError as exc:
        err("not running the tests: %s" % exc)
        return EXIT_REFUSED
    if found.stop is not None:
        for line in _stop_lines(found.stop):
            err(line)
        return EXIT_SCOPE_STOP
    outcomes: List[execution.ExecOutcome] = list(found.value)
    ok = len(outcomes) == len(commands) and all(outcome.ok for outcome in outcomes)
    status = "ok" if ok else "failed"
    os.makedirs(workspace.execution_dir, exist_ok=True)
    with open(log, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(_log_text(commands, outcomes))
    detail: Dict[str, Any] = dict(review_tests.tree_detail(workspace.root))
    detail.update(
        {
            "guarded": bool(guard),
            "commands": [_command_entry(c, o) for c, o in zip(commands, outcomes, strict=False)],
            "log": workspace.relative(log),
            "after": writer.get("stage"),
        }
    )
    try:
        event = _record_test(workspace, store, event_stage, status, detail)
    except home_state.HomeStateError as exc:
        err("the test ran, but its event could not be pinned in the 2.0 home: %s" % exc)
        return EXIT_REFUSED
    if ctx.as_json:
        emit_json(dict(event, workflow=workspace.workflow))
    else:
        for entry in detail["commands"]:
            out("%s: %s (exit %s)" % (" ".join(entry["command"]), entry["status"], entry["exit_code"]))
        if not guard:
            out("note: tests.guard is false -- the commands ran with the full environment")
        out("%s %s; log: %s" % (event_stage, status, detail["log"]))
    return EXIT_OK if ok else EXIT_FAILED


def _record_test(
    workspace: ws.Workspace, store: home_state.Store, stage: str, status: str, detail: Dict[str, Any]
) -> Dict[str, Any]:
    """Append the test event, pinning every test event in the home first, under the state lock.

    Pinned before ``state.json`` is written, as the approval is: a write cut
    short leaves a pin no record matches, which the later stages refuse and
    the next ``test`` repairs (``stage_gate.REWRITES``) -- never a record no
    pin vouches for.
    """
    event = ws.new_event(stage, status, detail)
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        ws.append_event(state, event)
        try:
            name = stage_gate.TEST_EVENTS
            home_state.record_gate(store, workspace.workflow, name, stage_gate.gate_value(state, name))
        except OSError as exc:
            raise home_state.HomeStateError(str(exc)) from exc
        workspace.write_state(state)
    return event


def stop_clear(ctx: Context, note: Any, env: Any = None) -> int:
    """``stop clear --note "<human's words>"``: lift the recorded scope stop, on the human's say-so.

    Refused (2) when no stop is recorded, and by the human-gate checks. Both
    records go -- the home's and ``state["scope_stop"]`` -- and an event
    keeps what was cleared, the note verbatim, and the host session. No git
    is run: what the stop was about is the human's to look at.
    """
    workspace, store = ctx.workspace, _store(ctx)
    refusal = stage_gate.check("stop_clear", workspace, None, ctx.loaded, store, {"note": note}, env)
    if refusal:
        return _refuse(refusal)
    cleared = home_state.read_stop(store)
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        recorded = state.pop("scope_stop", None)
        event = ws.new_event(
            STOP_CLEAR_EVENT,
            "ok",
            {
                "cleared": cleared if cleared is not None else recorded,
                "note": note,
                "confirmed_by": "human",
                "session_id": host.session_id(),
            },
        )
        ws.append_event(state, event)
        workspace.write_state(state)
    home_state.clear_stop(store)
    if ctx.as_json:
        emit_json(dict(event, workflow=workspace.workflow))
    else:
        out("scope stop cleared for workflow %s" % workspace.workflow)
    return EXIT_OK


# --------------------------------------------------------------------------- detaching

#: The handler of each ``stage_gate`` row of this module that ``--detach`` can run.
_HANDLERS: Dict[str, Callable[[Context, bool], int]] = {"test": test}

#: This module's ``pipeline.DETACHED`` rows (``stage_worker.detachable`` merges them).
DETACHABLE: Dict[str, "tuple[str, Callable[[Context, bool], int]]"] = {
    command: (str(row.gate), _HANDLERS[str(row.gate)])
    for command, row in pipeline.DETACHED.items()
    if row.gate in _HANDLERS
}
