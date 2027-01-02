"""The code half's writing stages (``implement``, ``fix``), ``test``, and ``stop clear``, out of a stop.

``implement`` runs the implementer seat on the approved plan, inside
``stage_runner.guarded``. A plan without ``## Units`` is one run, in place.
A plan with them is run in waves (``units.schedule``), each wave a *batch*:
the ``implement`` process -- the coordinator -- claims every unit of the wave
(``units_run.claim``: the first unit of a chain runs in place, the others in
worktrees), takes each one's protected-path baseline, and only then starts
one ``__worker --stage unit`` job per unit (:func:`unit_job`), so nothing it
writes lands in the workflow directory while a unit runs. Each worker runs
``guarded(kind="unit")`` and writes its outcome to the 2.0 home; after its
run it makes no git call but its own ref compare, under the batch's lock and
only while no other unit has flagged a stop. When every unit has ended with
no flag, the coordinator checks each one under the batch lock (its protected
paths, its result tree against the deny-list: ``stage_runner.check_units``);
only when all pass does it call ``units_run.finish`` -- here and nowhere
else -- and merge the results in schedule order (``units_merge``). A conflict
writes a brief and exits 7; ``implement --continue`` goes on once no marker
is left. Any unit's stop ends the whole ``implement`` with exit 10: the other
jobs are signalled, no worktree is removed, nothing is merged and no git call
follows. ``--unit NAME`` runs one unit again.

``fix`` runs the fixer seat on the accepted findings in a worktree of its own
(``fix-r<N>``), in this order -- the platform checks before anything is made,
the worktree, ``launch_problems`` against it (refused: the worktree goes) --
then the guarded run, and brings the change back into the main tree with
``units_merge``. A conflict exits 7 and keeps the worktree, which is removed
only after a clean apply. The fixer is given the fix brief
(``handoffs.fix_brief``, written to ``handoffs/fix.md``), and only what its
allowed set covers is applied: a modify or add outside it is recorded in
``execution/fix/r<N>/scope-exceeded.json`` and left out.

Every writing run's prompt is ``prompts.writing_prompt``'s, with the
instructions ``start`` froze; a report without ``## Conflicts`` as its last
heading is given one reminder run, then failed. ``implement``'s change set
is checked against the approval's set (``diffcheck``): a change outside it
is the scope stop ``outside-plan``. Under a delegated approval, what
``implement`` and ``fix`` changed is then held against the never-delegable
paths (``delegation``, :class:`design_recheck.Recheck`); a match exits 5 for the human.

An in-place ``implement`` run, or a fixer run, that failed for want of a
credential, a CLI or quota is handed to the seat's next allowed fallback
(``fallback.py``) only when it left its tree as it found it
(``Guarded.clean``); otherwise it fails with ``fallback: blocked-dirty``. A
fixer's fallback gets a fresh ``fix-r<N>`` worktree. A unit is never handed
over.

The writing stages' events and ledger charges are written only after their
guarded checks passed: before then the CLI writes nothing to the workflow
directory.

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
``tests.guard: false`` is set, which the event records as ``guarded: false``.
That is all: the code can still read ``~/.ssh``, the ``gh`` keyring and other
credential files, and can push or merge with them; it can also remove the live
marker and call a gate command, or leave a process behind that acts after the
run. The guarded run catches what it does to the repository while it runs, not
what it does elsewhere. ``drive`` stops before ``test`` (exit 14) only when the
change since the last test touches a listed test-infrastructure file
(``protected.is_test_infra``): code reached by any other route -- ``tests/*.py``,
``sitecustomize.py``, helper scripts -- runs with no human look first.

What a fix applied is then looked at by the ``fix_check`` seat
(``fix_check.py``), whatever is left of the review rounds: a check that needs
the human, or could not be made, is the workflow's ``fix_stop`` and exit 10.
After conflicts, or when it was cut short, it is owed until the next ``test``.

``stop clear --note "<human's words>"`` lifts a recorded stop: the home's
record, ``state["scope_stop"]`` and ``state["fix_stop"]``. It is a human gate --
refused without a one-line note, from a launched role's environment, or while
a role run is live -- and it is the one command a stop does not refuse.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections import Counter
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import approval as approval_mod
from . import (
    atomic_file,
    cast_points,
    changeset,
    design_recheck,
    diffcheck,
    execution,
    fix_check,
    fix_states,
    handoffs,
    home_state,
    host,
    instructions,
    peers,
    pipeline,
    prompts,
    push_guard,
    review_tests,
    role_probe,
    stage_gate,
    stage_runner,
    stop_kinds,
    units_merge,
    units_run,
    worktrees,
)
from . import cast as cast_mod
from . import config as config_mod
from . import fallback as fallback_mod
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import protected as protected_mod
from . import units as units_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .providers import (
    MODE_IMPLEMENT,
    ModelResolutionError,
    Provider,
    RunResult,
    UnknownProviderError,
    get_provider,
)
from .providers.base import platform_refusal, runnable_commands, runnable_texts, static_writing_problems
from .stage_context import (
    Context,
    budget_spent,
    cast_and_gate,
    mirror_approval,
    observe_records,
    recast_refused,
    redaction_refused,
    refused_by_gate,
)
from .stage_context import refuse as _refuse
from .stage_context import store_of as _store
from .stage_detach import detach_stage, detachable, stage_run_record, worker_call

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED
EXIT_CONFLICTS = units_mod.EXIT_CONFLICTS
EXIT_SCOPE_STOP = stage_gate.EXIT_SCOPE_STOP

#: What the implementer's prompt says after its preamble (``prompts.writing_prompt``).
IMPLEMENTER_INTRO = (
    "You are the implementer for a software change. Carry out the approved plan below in this "
    "working tree: change the code, add the tests the plan names, and keep to the existing "
    "conventions. Leave unrelated code alone."
)

#: The implementer's ``## When you finish``, before the ``## Conflicts`` rule.
IMPLEMENTER_FINISH = (
    "Print a short report: what you changed, file by file; the checks you ran and their results; "
    "and anything in the plan you could not do, with the reason."
)

#: What the implementer's prompt says instead after a test that failed.
REPAIR_INTRO = (
    "You are the implementer for a software change. The approved plan below is already carried out in "
    "this working tree, and the project's tests, linters or type checks then failed: the end of their "
    "output is under ## The failed test run. Find the cause and repair it with the smallest change the "
    "plan allows. Never delete, skip or weaken a test to make it pass. When the cause is not this "
    "change -- the environment, a tool that is missing, a test that fails without it -- change nothing "
    "and say so."
)

#: How much of the failed test's log a repair is given, from its end.
_LOG_TAIL = 12000

#: What the fixer's prompt says after its preamble.
FIXER_INTRO = (
    "You are the fixer for a software change. A code review found problems, and the conductor "
    "accepted each one. The fix brief under ## Human decisions gives the conductor's triage "
    "decision for each, the files you may change and what you must not change; the reviewers' "
    "descriptions are in the review findings section below. Fix exactly these in this working "
    "tree, and nothing else."
)

#: The fixer's ``## When you finish``, before the ``## Conflicts`` rule.
FIXER_FINISH = "Print a short report: each finding's id, what you changed for it, and the checks you ran."


#: Why a reminder run is failed when it changed the tree (``_launcher``).
REMINDER_CHANGED_TREE = "the reminder run changed the working tree; it may only print the report again"

#: The event field holding a writing run's ``## Conflicts`` when it names any (``accept`` shows it).
REPORT_CONFLICTS = handoffs.REPORT_CONFLICTS

#: Why a writing run that answered is still failed: no ``## Conflicts`` even after the reminder.
CONFLICTS_MISSING = (
    "the report has no `## Conflicts` section as its last `## ` heading, even after one reminder"
)

#: The ``run.timeout_seconds`` key of each writing role.
_TIMEOUT_ROLE = {"implementer": "implementer", "fixer": "review_fixer"}

#: How much longer than a unit's own deadlines the coordinator waits for its batch.
BATCH_WAIT_SLACK = 600.0

#: How many runs a writing launch makes at most: the run and its one reminder (:func:`_launcher`).
LAUNCH_RUNS = 2

_IMPLEMENT = pipeline.by_command("implement")
_UNIT = pipeline.by_command("unit")
_FIX = pipeline.by_command("fix")

#: Where the output of the last ``test`` is kept, beside the frozen commands.
TEST_LOG = "test.log"

#: Said, logged and recorded when the commands left the working tree other
#: than they found it: the run is ``failed``, whatever the commands exited with.
TREE_CHANGED_NOTE = (
    "the tests changed the working tree: the run is recorded as failed, "
    "since the tree they left is not the one they tested"
)

#: The ``test`` row: its live marker's stage and its detached job's.
_TEST = pipeline.by_command("test")

#: The event of a stop clear.
STOP_CLEAR_EVENT = "stop_clear"


def test_log_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.execution_dir, TEST_LOG)


#: What another session's work looks like to the guard: a worktree the Claude app makes, and a branch.
#: Each below the run's directory or the repository's top, and after a unit's name when it is a batch's.
_APP_WORKTREE = re.compile(r"((?:[a-z0-9][a-z0-9_-]*: )?(?:cwd|root):\.claude/worktrees/[^/]+)/")
_APP_WORKTREE_DIR = re.compile(r"(?:[a-z0-9][a-z0-9_-]*: )?(?:cwd|root):\.claude(?:/worktrees)?")
_BRANCH = re.compile(r"(?:ref |reflog common:logs/)refs/heads/")
ANOTHER_SESSION = (
    "another session that starts, commits or changes its worktree in this repository during a run causes "
    "this too; so can the run itself: find out which before asking the human to lift it"
)


def _shown_detail(items: Sequence[Any]) -> List[str]:
    """A stop's detail as printed: the paths below one ``.claude/worktrees`` directory are one line with
    their count (the record keeps them all), and a stop of nothing but such paths and branches says
    that another session may be the cause. Makes no git call, so it cannot say which it was."""
    texts = [str(item) for item in items if item]
    worktrees = [_APP_WORKTREE.match(text) for text in texts]
    counts = Counter(found.group(1) for found in worktrees if found)
    lines: List[str] = []
    for text, found in zip(texts, worktrees, strict=True):
        line = text
        if found:
            line = "%s: %d path(s) changed" % (found.group(1), counts[found.group(1)])
        if "  %s" % line not in lines:
            lines.append("  %s" % line)
    if texts and all(
        found or _APP_WORKTREE_DIR.fullmatch(text) or _BRANCH.match(text)
        for text, found in zip(texts, worktrees, strict=True)
    ):
        lines.append(ANOTHER_SESSION)
    return lines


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
    lines += _shown_detail(shown)
    lines.append('only `stop clear --note "<the human\'s words>"` lifts it')
    return lines


def _command_entry(command: List[str], outcome: execution.ExecOutcome) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"command": list(command), "status": "ok" if outcome.ok else "failed"}
    entry.update(outcome.to_dict())
    return entry


def _say_outcome(entry: Mapping[str, Any]) -> str:
    return "%s: %s (exit %s)" % (" ".join(entry["command"]), entry["status"], entry["exit_code"])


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
    needs nothing after it to be reported. A fix whose check is still owed is
    checked first; one that needs the human is 10, with no command run. The
    event is recorded only after the guarded run's checks pass: before then
    the CLI writes nothing to the workflow directory, the test log included.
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
    # A fix that left conflicts, or whose check was cut short, is checked here, before any command runs.
    waiting = fix_check.pending_inputs(workspace, stage_gate.code_report(workspace))
    if waiting is not None:
        checked = _say_check(fix_check.run(ctx, cast, waiting), quiet=ctx.as_json)
        if checked != EXIT_OK:
            return checked
    guard = ctx.loaded.tests_settings().guard
    env = push_guard.guard_env(os.environ) if guard else dict(os.environ)
    writer = stage_gate.last_writer(workspace.read_state()) or {}
    event_stage = pipeline.TEST_STAGES[1 if writer.get("stage") == pipeline.FIX_EVENT else 0]
    log = test_log_path(workspace)

    def run_all() -> List[execution.ExecOutcome]:
        outcomes: List[execution.ExecOutcome] = []
        for command in commands:
            outcome = execution.execute(command, workspace.root, timeout=pipeline.TEST_TIMEOUT, env=env)
            outcomes.append(outcome)
            if not outcome.ok:
                break
        return outcomes

    # The tree the commands are given, taken before they run: a command that
    # rewrites source (a formatter, a test's cleanup) must not have the tree
    # it left recorded as the one that was tested.
    tested = review_tests.tree_detail(workspace.root)
    try:
        found = stage_runner.guarded(
            workspace,
            store,
            "test",
            workspace.root,
            run_all,
            stage=_TEST.job,
            skip=[log],
            job=ctx.job_id,
            loaded=ctx.loaded,
        )
    except stage_runner.GuardError as exc:
        err("not running the tests: %s" % exc)
        return EXIT_REFUSED
    if found.stop is not None:
        for line in _stop_lines(found.stop):
            err(line)
        # Said, not recorded: nothing vouches for a run that was stopped.
        ended = list(found.value or [])
        if ended:
            err("how the commands ended, not recorded (run `test` again once the stop is lifted):")
        for command, outcome in zip(commands, ended, strict=False):
            err("  %s" % _say_outcome(_command_entry(command, outcome)))
        return EXIT_SCOPE_STOP
    outcomes: List[execution.ExecOutcome] = list(found.value)
    ok = len(outcomes) == len(commands) and all(outcome.ok for outcome in outcomes)
    left = review_tests.tree_detail(workspace.root)
    rewrote = left.get("tree") != tested.get("tree")
    if rewrote:
        ok = False
    status = "ok" if ok else "failed"
    os.makedirs(workspace.execution_dir, exist_ok=True)
    with open(log, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(_log_text(commands, outcomes))
        if rewrote:
            handle.write("%s\n" % TREE_CHANGED_NOTE)
    detail: Dict[str, Any] = dict(tested)
    if rewrote:
        detail["tree_after"] = left.get("tree") or None
        detail["note"] = TREE_CHANGED_NOTE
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
            out(_say_outcome(entry))
        if not guard:
            out("note: tests.guard is false -- the commands ran with the full environment")
        out("%s %s; log: %s" % (event_stage, status, detail["log"]))
    if rewrote:
        err(TREE_CHANGED_NOTE)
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
        pin, _ = home_state.gate_pin(store, workspace.workflow, stage_gate.TEST_EVENTS)
        pin(stage_gate.gate_value(state, stage_gate.TEST_EVENTS))
        workspace.write_state(state)
    return event


def stop_clear(ctx: Context, note: Any) -> int:
    """``stop clear --note "<human's words>"``: lift the recorded stop, on the human's say-so.

    Refused (2) when no stop is recorded, and by the human-gate checks. Every
    record goes -- the home's, ``state["scope_stop"]`` and the workflow's own
    ``state["fix_stop"]`` -- and an event keeps what was cleared (a fix stop
    under ``fix_stop``), the note verbatim, and the host session. No git is
    run: what the stop was about is the human's to look at.
    """
    workspace, store = ctx.workspace, _store(ctx)
    busy = observe_records(ctx)
    if busy is not None:
        return busy
    refusal = stage_gate.check("stop_clear", workspace, None, ctx.loaded, store, {"note": note})
    if refusal:
        return refused_by_gate(ctx, _refuse(refusal))
    refused = redaction_refused(note)
    if refused is not None:
        return refused
    cleared = home_state.read_stop(store)
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        recorded = state.pop("scope_stop", None)
        pinned = stop_kinds.FIX_STOP in home_state.gate_digests(store, workspace.workflow)
        fix_stop = state.pop(stop_kinds.FIX_STOP, None)
        if fix_stop is None and pinned:  # its key was removed by hand: the pin still held the workflow
            fix_stop = {"kind": stop_kinds.UNKNOWN, "removed_by_hand": True}
        scope = cleared if cleared is not None else recorded
        detail: Dict[str, Any] = {
            "cleared": scope if scope is not None else fix_stop,
            "note": note,
            "confirmed_by": "human",
            "session_id": host.session_id(),
        }
        if fix_stop is not None:
            detail[stop_kinds.FIX_STOP] = fix_stop
        event = ws.new_event(STOP_CLEAR_EVENT, "ok", detail)
        ws.append_event(state, event)
        workspace.write_state(state)
        # After the record is gone: cut short here, the pin alone still holds, and is cleared again.
        home_state.clear_gate(store, workspace.workflow, stop_kinds.FIX_STOP)
    home_state.clear_stop(store)
    mirror_approval(ctx, "stop_clear", note, stop=event["cleared"])
    if ctx.as_json:
        emit_json(dict(event, workflow=workspace.workflow))
    else:
        if scope is not None:
            out("scope stop cleared for workflow %s" % workspace.workflow)
        held = stop_kinds.read_fix_stop(event)
        if held is not None:
            out("fix check stop (%s) cleared for workflow %s" % (held.kind, workspace.workflow))
    return EXIT_OK


# --------------------------------------------------------------------------- the writing runs


class _Spending:
    """The attempts of ``stage`` one command consumes (a unit is a piece of its plan's pass), given
    back when what they were for never launched."""

    def __init__(self, ctx: Context, stage: str) -> None:
        self.book = ledger_mod.book_of(ctx.workspace, ctx.loaded)
        self.stage = stage
        #: What each spend changed in the ledger: all :meth:`give_back` undoes.
        self.receipts: List[Tuple[str, Dict[str, Any]]] = []

    def spend(self, piece: str = "", key: str = "") -> Optional[int]:
        """Consume one attempt; 3 when the budget is spent, else None."""
        try:
            receipt = self.book.take(self.stage, piece=piece, key=key)
        except ledger_mod.BudgetExhausted as exc:
            return budget_spent(exc)
        self.receipts.append((piece, receipt))
        return None

    def give_back(self, pieces: Optional[Sequence[str]] = None) -> None:
        """Undo every spend, or those of ``pieces`` alone.

        While others keep theirs, the attempt that opened their pass stays spent.
        """
        back = [receipt for piece, receipt in self.receipts if pieces is None or piece in pieces]
        self.receipts = [each for each in self.receipts if pieces is not None and each[0] not in pieces]
        if self.receipts:
            back = [dict(r, attempt=r["attempt"] and not r["opened"]) for r in back]
        self.book.refund(self.stage, back)


def _seat(cast: Dict[str, Any], stage: str) -> "tuple[Dict[str, Any], Provider]":
    seat = cast_mod.seats(cast, stage)[0]
    return seat, get_provider(str(seat.get("provider")))


def _options(seat: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return seat.get("options") or None


def platform_problems(provider: Provider, role: str, seat: Dict[str, Any]) -> List[str]:
    """The platform and the seat's static writing checks, before anything is made."""
    refusal = platform_refusal(provider, role)
    if refusal:
        return [refusal]
    return static_writing_problems(provider, role, _options(seat))


def _refuse_lines(lines: Sequence[str], code: int = EXIT_REFUSED) -> int:
    for line in lines:
        err(line)
    return code


def _frozen_block(ctx: Context, role: str) -> str:
    """The instructions as of task start (``instructions.frozen``), with a note per unreadable source.

    ``instructions.InstructionsError`` when the frozen file is not the one
    ``start`` recorded; the caller refuses (exit 2) before anything runs.
    """
    recorded = home_state.instructions_digest(_store(ctx), ctx.workspace.workflow)
    resolved, warning = instructions.frozen(ctx.workspace, ctx.loaded, role, recorded)
    if warning:
        err(warning)
    for line in instructions.problem_notes([resolved], "running"):
        err(line)
    return instructions.writing_block(resolved)


def _decisions_text(ctx: Context, extra: str = "") -> str:
    """``## Human decisions``: the design answers, the approval note, then ``extra`` (the fix brief)."""
    workspace = ctx.workspace
    parts: List[str] = []
    answers = ws.read_text(workspace.decisions_path).strip()
    if answers:
        parts.append(answers)
    approved = workspace.read_state().get(approval_mod.STAGE)
    note = approved.get("note") if isinstance(approved, dict) else None
    if isinstance(note, str) and note.strip() and not approval_mod.delegated(approved):
        parts.append("The human's note when approving the plan:\n\n%s" % note.strip())
    if extra.strip():
        parts.append(extra.strip("\n"))
    return "\n\n".join(parts)


def _request_text(ctx: Context) -> str:
    return ws.read_text(stage_gate.request_path(ctx.workspace))


def _failed_log(ctx: Context) -> str:
    """The end of the last test's log, where a runner says what failed."""
    return ws.read_text(test_log_path(ctx.workspace))[-_LOG_TAIL:].strip()


def implementer_prompt(ctx: Context, plan_text: str, header: str = "", failed_log: str = "") -> str:
    """The implementer's whole prompt, in design 8.4's order (``prompts.writing_prompt``). With
    ``failed_log`` it is a repair: the plan is carried out, and its tests fail."""
    return prompts.writing_prompt(
        "implementer",
        REPAIR_INTRO if failed_log else IMPLEMENTER_INTRO,
        _decisions_text(ctx),
        _frozen_block(ctx, _TIMEOUT_ROLE["implementer"]),
        plan_text,
        _request_text(ctx),
        IMPLEMENTER_FINISH,
        header,
        failed_log=failed_log,
    )


def fixer_prompt(ctx: Context, brief: handoffs.Brief) -> str:
    """The fixer's whole prompt, in 8.4's order.

    Only the brief's human part (``brief.decisions``: each triage note,
    ``--scope`` and ``--not``) goes under ``## Human decisions``; the
    reviewers' fields (``brief.reviewed``, each fenced) go in the
    lower-precedence findings section after the request.
    """
    plan_text, _ = approval_mod.read_plan(ctx.workspace)
    return prompts.writing_prompt(
        "fixer",
        FIXER_INTRO,
        _decisions_text(ctx, brief.decisions),
        _frozen_block(ctx, _TIMEOUT_ROLE["fixer"]),
        plan_text,
        _request_text(ctx),
        FIXER_FINISH,
        findings=brief.reviewed,
    )


def _launcher(
    ctx: Context,
    seat: Dict[str, Any],
    provider: Provider,
    role: str,
    prompt: str,
    cwd: str,
    links: Sequence[str] = (),
) -> Callable[[], List[RunResult]]:
    """The run :func:`stage_runner.guarded` makes: the seat on the whole ``prompt``, with its deadlines.

    A run that answered with no ``## Conflicts`` as its report's last
    heading is given one reminder, inside the same guarded window: a fresh
    run (a writing mode is never resumed) on ``prompts.reminder_prompt``,
    which carries the first run's whole prompt beside its report. The
    reminder may only reprint the report: when the tree it leaves differs
    from the one before it, it is failed (:data:`REMINDER_CHANGED_TREE`).
    Both trees are taken as the guard takes its own (``stage_runner.run_tree``
    with the run's ``links``), so the two agree on what the tree is.
    Returns the runs, one or two.
    """
    timeout = config_mod.run_timeout(ctx.loaded, _TIMEOUT_ROLE[role]).seconds
    idle = config_mod.idle_timeout(ctx.loaded, MODE_IMPLEMENT).seconds
    commands: List[List[str]] = []
    if provider.holds_to_commands(role):
        with contextlib.suppress(cast_mod.CastError):  # ``test`` refuses them too, and says why
            commands = cast_mod.load_test_commands(ctx.workspace, _store(ctx))
        with runnable_commands(commands):
            prompt = "%s\n%s\n" % (prompt, prompts.command_list(runnable_texts()))

    def run(text: str) -> RunResult:
        try:
            with runnable_commands(commands):
                return provider.run(
                    text,
                    MODE_IMPLEMENT,
                    cwd,
                    seat.get("model"),
                    timeout=timeout,
                    options=_options(seat),
                    idle_timeout=idle,
                    role=role,
                )
        except (ModelResolutionError, UnknownProviderError) as exc:
            return stage_runner.missing_run(str(exc))

    def launch() -> List[RunResult]:
        first = run(prompt)
        if not first.ok or prompts.conflicts_section(first.stdout) is not None:
            return [first]
        before = stage_runner.run_tree(ctx.workspace, cwd, links).tree
        second = run(prompts.reminder_prompt(role, prompt, first.stdout))
        after = stage_runner.run_tree(ctx.workspace, cwd, links).tree
        if second.ok and (not before or before != after):
            # The reminder only rewrites the report: a run that changed the tree, or
            # a tree that could not be read to tell, is failed.
            second.ok = False
            second.stderr = "%s%s" % (second.stderr + "\n" if second.stderr else "", REMINDER_CHANGED_TREE)
        return [first, second]

    return launch


class _Ran(NamedTuple):
    """A writing launch's runs, read: the last run, the summary to charge, its ``## Conflicts``."""

    result: RunResult
    summary: Dict[str, Any]
    #: The section's body, or None.
    conflicts: Optional[str]
    #: The run answered, but its report has no section even after the reminder: it is failed.
    missing: bool
    reminded: bool

    @property
    def ok(self) -> bool:
        return self.result.ok and not self.missing

    def fields(self) -> Dict[str, Any]:
        """The event's fields: ``report_conflicts`` when the section names any, ``conflicts_reminded``.

        Not ``conflicts``: a fix event already names its merge conflicts so.
        """
        found: Dict[str, Any] = {}
        if self.conflicts is not None and self.conflicts.strip().rstrip(".").casefold() != "none":
            found[REPORT_CONFLICTS] = self.conflicts
        if self.reminded:
            found["conflicts_reminded"] = True
        if self.missing:
            found["conflicts_missing"] = True
        return found


def _ran(seat: Dict[str, Any], value: Any) -> _Ran:
    runs = [r for r in (value if isinstance(value, (list, tuple)) else [value]) if isinstance(r, RunResult)]
    each = [stage_runner.run_summary(seat, r) for r in runs] or [stage_runner.run_summary(seat, None)]
    summary = dict(each[-1])
    if len(each) > 1:
        summary["duration_seconds"] = round(sum(float(s["duration_seconds"]) for s in each), 2)
        summary["suspended_seconds"] = sum(float(s["suspended_seconds"]) for s in each)
        summary["invoked"] = any(bool(s["invoked"]) for s in each)
        summary["usage"] = _usage_sum([s["usage"] for s in each])
    last = runs[-1] if runs else RunResult(False, 1, "", "no run", [], 0.0, invoked=False)
    section = prompts.conflicts_section(last.stdout) if last.ok else None
    missing = last.ok and section is None
    if missing:
        summary["error"] = CONFLICTS_MISSING
    return _Ran(last, summary, section, missing, len(runs) > 1)


def _usage_sum(usages: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """The usage of several runs: each number summed over every run that reported it, over the union of
    their keys (a later run that reported none keeps the earlier runs' measures); a field that is not a
    number is the last run's that has it."""
    total: Dict[str, Any] = {}
    for usage in usages:
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            before = total.get(key)
            if ws.is_number(value, finite=False) and ws.is_number(before, finite=False):
                total[key] = before + value
            elif value is not None or key not in total:
                total[key] = value
    return total


def _say_stop(stop: Dict[str, Any]) -> int:
    for line in _stop_lines(stop):
        err(line)
    return EXIT_SCOPE_STOP


def _state_lost(workspace: ws.Workspace) -> bool:
    """Whether ``state.json`` is there and holds no state, said: to charge a run would write over it."""
    lost = os.path.lexists(workspace.state_path) and not isinstance(
        ws.read_json(workspace.state_path, None), dict
    )
    if lost:
        err("what the stopped run cost is not recorded: %s cannot be read" % workspace.state_path)
    return lost


def _charge_stopped(
    ctx: Context, cast: Mapping[str, Any], event_stage: str, writing: _Writing, fields: Dict[str, Any]
) -> None:
    """Record a run a scope stop ended as a failed one, so that what it cost is not lost; makes no git call.

    The run may have left ``state.json`` unreadable, which the home's record
    of the stop outlasts: then the file is left as it is and the cost is said
    to be lost.
    """
    stop = writing.found.stop or {}
    if _state_lost(ctx.workspace):
        return
    try:
        summary = _summary_with_earlier(ctx, event_stage, writing)
        summary["error"] = "scope stop (%s)" % stop.get("kind")
        stage_runner.charge_writing(
            ctx.workspace,
            ctx.loaded,
            event_stage,
            summary,
            "failed",
            {**fields, "answered": False, "stopped": stop.get("kind"), **writing.chain.fields()},
            cast=cast,
        )
    except (OSError, ValueError) as exc:
        err("what the stopped run cost could not be recorded: %s" % exc)


def _partly_applied(ctx: Context, job: str, exc: units_merge.NotPutBack) -> int:
    """Record the stop of a merge that failed part way and could not be put back; its exit."""
    return _say_stop(
        stage_runner.record_scope_stop(
            ctx.workspace, _store(ctx), home_state.PARTIAL_APPLY, [str(exc)], stage=job
        )
    )


def _run_text(summary: Dict[str, Any]) -> str:
    return str(summary.get("error") or "exit status not ok")


# --------------------------------------------------------------------------- writing fallback


class _Writing(NamedTuple):
    """A writing seat's guarded runs under the fallback policy (``fallback.py``): the last one, read."""

    found: stage_runner.Guarded
    ran: _Ran
    #: The seat the last run was made on: the cast's, or a fallback of it.
    seat: Dict[str, Any]
    chain: fallback_mod.Chain
    #: The summaries of the runs handed over from, oldest first: charged, but not the event's run.
    earlier: Tuple[Dict[str, Any], ...] = ()


def _run_writing(
    ctx: Context,
    cast: Dict[str, Any],
    stage: str,
    role: str,
    seat: Dict[str, Any],
    provider: Provider,
    prompt: str,
    guard: Callable[[Dict[str, Any], Provider], stage_runner.Guarded],
    prepare: Callable[[Dict[str, Any], Provider], List[str]],
) -> _Writing:
    """Run ``guard(seat, provider)`` (one guarded writing run), handing it over as ``fallback.py`` says.

    A failure of class ``auth``, ``missing`` or ``quota`` on a run that left
    its tree clean (``Guarded.clean``) switches to the seat's next allowed
    fallback: ``prepare(seat, provider)`` readies it (a fresh worktree for the
    fixer) and says what refuses it, which ends the chain exhausted; else the
    switch is written to ``fallbacks.jsonl`` and the run made again. Any other
    failure is the run's. ``GuardError`` is the caller's while nothing was
    launched; after that it ends the chain exhausted, on the run before it.
    No budget attempt is spent on a fallback.
    """
    chain = fallback_mod.Chain(seat, cast_mod.fallback_allow(ctx.loaded), writes=True)
    earlier: List[_Writing] = []
    while True:
        current = chain.seat
        try:
            found = guard(current, provider)
        except stage_runner.GuardError as exc:
            if not any(each.ran.summary["invoked"] for each in earlier):
                raise
            chain.refuse_switch()
            err("the %s's fallback to %s cannot run: %s" % (role, current.get("provider"), exc))
            return earlier[-1]
        ran = _ran(current, found.value)
        writing = _Writing(found, ran, current, chain, tuple(each.ran.summary for each in earlier))
        if found.stop is not None:
            return writing
        result = ran.result
        # ``fallback.classify``, as a reading seat's; a report with no ``## Conflicts`` is the
        # run's own failure, not its provider's, so an answered run is "" here.
        found_class = fallback_mod.classify(provider, ran.result)
        error = fallback_mod.error_of(result.stderr, result.stdout, result.exit_code)
        action = chain.ran(found_class, error, found.clean, ran_on=result.ran)
        if action == fallback_mod.BLOCKED_DIRTY:
            err(
                "the %s failed (%s) after changing the tree; it is not handed to another provider "
                "(fallback: %s)" % (role, found_class, fallback_mod.BLOCKED_DIRTY)
            )
        if action != fallback_mod.SWITCH:
            return writing
        following = chain.seat
        try:
            following_provider = get_provider(str(following.get("provider")))
            problems = platform_problems(following_provider, role, following) or prepare(
                following, following_provider
            )
        except Exception as exc:  # a fallback that cannot be loaded is not there
            following_provider, problems = provider, [str(exc)]
        if problems:
            chain.refuse_switch()
            for problem in problems:
                err("the %s's fallback to %s cannot run: %s" % (role, following.get("provider"), problem))
            return writing
        fallback_mod.record(
            ctx.workspace,
            cast,
            stage,
            chain.switches[-1],
            sent=fallback_mod.sent(prompt, scope=True),
            job=ctx.job_id,
        )
        err(
            "the %s on %s failed (%s); handing it to %s"
            % (role, current.get("provider"), found_class, following.get("provider"))
        )
        earlier.append(writing)
        provider = following_provider


def _summary_with_earlier(ctx: Context, event_stage: str, writing: _Writing) -> Dict[str, Any]:
    """The last run's summary with the time of the runs handed over from; their usage is charged here,
    each under its own provider."""
    summary = dict(writing.ran.summary)
    book = ledger_mod.book_of(ctx.workspace, ctx.loaded)
    for before in writing.earlier:
        usage = before.get("usage")
        if before.get("invoked") and isinstance(usage, dict):
            book.record_usage(event_stage, dict(usage), str(before.get("provider") or ""))
        summary["duration_seconds"] = round(
            float(summary.get("duration_seconds") or 0.0) + float(before.get("duration_seconds") or 0.0), 2
        )
        summary["suspended_seconds"] = float(summary.get("suspended_seconds") or 0.0) + float(
            before.get("suspended_seconds") or 0.0
        )
    return summary


# --------------------------------------------------------------------------- implement


def implement(
    ctx: Context,
    detach: bool = False,
    unit: Optional[str] = None,
    resume: bool = False,
    keep: Sequence[str] = (),
    repair: bool = False,
) -> int:
    """``implement [--unit NAME] [--continue [--keep PATH]] [--detach]``: run the implementer on the plan.

    ``keep`` names the conflicts without markers whose working version stays.
    ``repair`` (``--repair``) runs it once more on the log of the ``test`` that failed
    (``stage_gate.repair_refused``).

    Exit 0; 1 when a run failed; 2 refused; 3 a budget spent; 5 the plan not
    approved, or the re-check of a delegated approval not passed; 7 merge
    conflicts; 10 a scope stop. See the module docstring.
    """
    args: Dict[str, Any] = {
        "unit": unit or None,
        "continue": bool(resume),
        "keep": list(keep),
        "repair": bool(repair),
    }
    cast = cast_and_gate(ctx, "implement", args)
    if isinstance(cast, int):
        return cast
    seat, provider = _seat(cast, "implement")
    problems = platform_problems(provider, "implementer", seat)
    if problems:
        return _refuse_lines(["refusing to implement: %s" % p for p in problems])
    if detach:
        return detach_stage(ctx, "implement", args)
    try:
        cast = cast_points.check_spend(ctx, cast, "implement")
    except cast_points.ERRORS as exc:
        return _refuse_lines([str(exc)])
    workspace = ctx.workspace
    refused = recast_refused(ctx, cast, "refusing to implement")
    if refused is not None:
        return refused
    seat, provider = _seat(cast, "implement")  # the check may have changed its model
    plan_text, plan_sha = approval_mod.read_plan(workspace)
    settings = ctx.loaded.implementation_settings()
    known = units_mod.known_files(workspace.root)
    try:
        checked = units_mod.check(plan_text, settings, known)
    except units_mod.UnitsError as exc:
        return _refuse_lines(["%s: %s" % (workspace.relative(workspace.plan_path), exc)])
    approved = _approved_paths(ctx, plan_text, known)
    if approved is None:
        return EXIT_REFUSED
    if not checked.units or repair:  # the units are merged: what the tests found is of the whole
        return _implement_in_place(ctx, cast, seat, provider, plan_text, approved, repair)
    if checked.problems:
        return _refuse_lines(["the plan's units cannot be run:", *["  - %s" % p for p in checked.problems]])
    problem = peers.main_run_problem(_store(ctx), workspace)
    if problem:  # each unit's guard asks it too, but only once the batch is claimed
        return _refuse_lines(["refusing to implement: %s" % problem])
    for warning in checked.warnings:
        err("warning: %s" % warning)
    run = _UnitsRun(ctx, cast, seat, provider, plan_text, plan_sha, checked.units, approved)
    with home_state.holding_live(
        _store(ctx), _IMPLEMENT.job, workspace.workflow, workspace.root, workspace.container
    ):
        return run.run(unit or None, bool(resume))


def _approved_paths(
    ctx: Context, plan_text: str, known: Optional[Sequence[str]]
) -> Optional[changeset.PathSet]:
    """The approval's set (``diffcheck``), or None after saying why ``implement`` refuses (exit 2).

    Read from the approval entry, which ``design approve`` pinned; an approval
    recorded without one (with approval not required) is resolved from the plan
    now, with a warning.
    """
    entry = ctx.workspace.read_state().get(approval_mod.STAGE)
    found = diffcheck.from_dict(entry.get("approved_set") if isinstance(entry, dict) else None)
    if found is None:
        found = diffcheck.approved_set(plan_text, known)
        err("warning: no approved set is recorded with the approval; it is resolved from the plan now")
    if found.no_tokens():
        err("refusing to implement: %s" % diffcheck.NO_TOKENS)
        err("list the files under ## Files to Modify, then revise and approve the plan again")
        return None
    if found.paths.empty():
        # Every token was refused: the run could only end in an ``outside-plan`` stop.
        err("refusing to implement: the plan's approved set is empty; every listed file was refused:")
        for problem in found.problems:
            err("  - %s" % problem)
        err("fix the paths under ## Files to Modify, then revise and approve the plan again")
        return None
    return found.paths


def _implement_in_place(
    ctx: Context,
    cast: Dict[str, Any],
    seat: Dict[str, Any],
    provider: Provider,
    plan_text: str,
    approved: changeset.PathSet,
    repair: bool = False,
) -> int:
    """One implementer run in the user's tree, guarded, handed to a fallback as ``fallback.py`` says;
    its event once the checks passed. ``repair``: on the log of the test that failed."""
    workspace, store = ctx.workspace, _store(ctx)
    problems = role_probe.launch_problems(provider, "implementer", workspace.root, _options(seat))
    if problems:
        return _refuse_lines(["refusing to implement: %s" % p for p in problems])
    try:
        prompt = implementer_prompt(ctx, plan_text, failed_log=_failed_log(ctx) if repair else "")
    except instructions.InstructionsError as exc:
        return _refuse_lines(["refusing to implement: %s" % exc])
    carried_out = stage_gate.written_for(approval_mod.plan_digest(plan_text), workspace.read_state())
    spending = _Spending(ctx, "implementer")
    spent = spending.spend()
    if spent is not None:
        return spent

    def guard(current: Dict[str, Any], runner: Provider) -> stage_runner.Guarded:
        return stage_runner.guarded(
            workspace,
            store,
            "implement",
            workspace.root,
            _launcher(ctx, current, runner, "implementer", prompt, workspace.root),
            stage=_IMPLEMENT.job,
            provider=runner,
            role="implementer",
            options=_options(current),
            job=ctx.job_id,
            loaded=ctx.loaded,
            approved=approved,
        )

    def prepare(current: Dict[str, Any], runner: Provider) -> List[str]:
        return role_probe.launch_problems(runner, "implementer", workspace.root, _options(current))

    recheck = design_recheck.Recheck(ctx)
    if not recheck.begin():
        spending.give_back()
        return EXIT_REFUSED
    try:
        writing = _run_writing(ctx, cast, "implement", "implementer", seat, provider, prompt, guard, prepare)
    except stage_runner.GuardError as exc:
        spending.give_back()
        recheck.restore()
        return _refuse_lines(["not running the implementer: %s" % exc])
    found = writing.found
    if found.stop is not None:
        _charge_stopped(
            ctx,
            cast,
            "implementer",
            writing,
            {"role": "implementer", "in_place": True, **({"repair": True} if repair else {})},
        )
        return _say_stop(found.stop)
    ran = writing.ran
    summary = _summary_with_earlier(ctx, "implementer", writing)
    event = stage_runner.charge_writing(
        workspace,
        ctx.loaded,
        "implementer",
        summary,
        "ok" if ran.ok else "failed",
        {
            "role": "implementer",
            "answered": bool(ran.ok),
            "in_place": True,
            **({"repair": True} if repair else {}),
            **carried_out,
            "base_tree": found.base_tree,
            "result_tree": found.result_tree or None,
            "changed": list(found.changed),
            **ran.fields(),
            **writing.chain.fields(),
        },
        cast=cast,
    )
    held = recheck.settle([(found.changed, found.base_tree, found.result_tree)])
    if ctx.as_json:
        emit_json(dict(event, workflow=workspace.workflow))
    else:
        out("implementer %s: %d file(s) changed" % (event["status"], len(found.changed)))
        for path in found.changed:
            out("  %s" % path)
    if not ran.ok:
        err("the implementer failed: %s" % _run_text(summary))
        if ran.missing or writing.chain.blocked:
            err("the working tree is left as the implementer left it")
    if held:
        return design_recheck.say(held)
    if not ran.ok:
        return EXIT_FAILED
    if not ctx.as_json:
        out("next: test")
    return EXIT_OK


#: A checked unit's changed paths and result tree, as ``stage_runner.check_units`` gives them.
_Result = Tuple[Tuple[str, ...], str]


class _UnitsRun:
    """One ``implement`` over a plan's units: its waves, each a batch of unit workers."""

    def __init__(
        self,
        ctx: Context,
        cast: Dict[str, Any],
        seat: Dict[str, Any],
        provider: Provider,
        plan_text: str,
        plan_sha: str,
        found: Sequence[units_mod.Unit],
        approved: Optional[changeset.PathSet] = None,
    ) -> None:
        self.ctx = ctx
        #: The cast ``implement`` loaded, which every unit's worker must find.
        self.cast = cast
        #: The approval's set, every unit's change set is checked against.
        self.approved = approved
        #: Set by :meth:`_finish_units` when a unit's report had no ``## Conflicts``: no unit of it is merged.
        self.held = False
        self.workspace = ctx.workspace
        self.store = _store(ctx)
        self.seat = seat
        self.provider = provider
        self.plan_text = plan_text
        self.plan_sha = plan_sha
        #: What each unit's event says it carried out (``stage_gate.written`` reads it).
        self.carried_out = stage_gate.written_for(plan_sha, ctx.workspace.read_state())
        self.found = list(found)
        self.by_name = {u.name: u for u in found}
        self.settings = ctx.loaded.implementation_settings()
        self.events: List[Dict[str, Any]] = []
        #: The batch's attempts, spent by :meth:`claim`.
        self.spending = _Spending(ctx, "implementer")
        #: The units no worker was started for.
        self.unstarted: Set[str] = set()

    def entries(self) -> Dict[str, Dict[str, Any]]:
        return units_mod.records(units_mod.load_state(self.workspace), self.plan_sha)

    def run(self, only: Optional[str], resume: bool) -> int:
        units_run.reconcile(self.workspace)
        if resume:
            self.resolved()
        else:
            conflicted = stage_gate.conflicted_units(self.workspace, self.plan_sha)
            if conflicted:
                return _refuse_lines(
                    [
                        "%s has merge conflicts to resolve (%s); then run: implement --continue"
                        % (name, self.brief(name))
                        for name in sorted(conflicted)
                    ],
                    EXIT_CONFLICTS,
                )
        decisions = self.carried_out["decisions_sha256"]
        again = units_run.forget_other_answers(self.workspace, self.plan_sha, decisions)
        if again:
            err("the answers changed since %s ran: run again under the new ones" % ", ".join(again))
        for wave in units_mod.schedule(self.found, self.settings.max_parallel):
            if only is not None and only not in wave:
                continue
            entries = self.entries()
            names = (
                [only]
                if only is not None
                else [
                    n
                    for n in wave
                    if units_mod.status_of(entries, n) not in (units_mod.MERGED, units_mod.SUCCEEDED)
                ]
            )
            code = self.batch(names) if names else EXIT_OK
            if code == approval_mod.EXIT_APPROVAL_REQUIRED:
                err("no unit of this batch is merged: `implement` merges the finished ones once approved")
                return self.report(code)
            if code not in (EXIT_OK, EXIT_FAILED):
                return code
            if self.held:
                err("no unit of this batch is merged: a unit's report had no ## Conflicts section")
                err("their worktrees are kept; run it again with: implement --unit <name>")
                return self.report(EXIT_FAILED)
            merged = self.merge([only] if only is not None else wave)
            if merged != EXIT_OK:
                return merged
            entries = self.entries()
            failed = [n for n in wave if units_mod.status_of(entries, n) == units_mod.FAILED]
            if code == EXIT_FAILED or failed:
                err(
                    "the implement stage failed: %s failed; the units that depend on it cannot start"
                    % (", ".join(failed) or "a unit")
                )
                err("run it again with: implement --unit <name>")
                return self.report(EXIT_FAILED)
            if only is not None:
                break
        return self.report(EXIT_OK)

    def report(self, code: int) -> int:
        entries = self.entries()
        rows = {u.name: units_mod.status_of(entries, u.name) for u in self.found}
        if self.ctx.as_json:
            emit_json({"workflow": self.workspace.workflow, "units": rows, "events": self.events})
        else:
            for name, status in rows.items():
                out("unit %s: %s" % (name, status))
            if code == EXIT_OK and all(s == units_mod.MERGED for s in rows.values()):
                out("next: test")
        return code

    def brief(self, name: str) -> str:
        return self.workspace.relative(units_merge.brief_path(self.workspace, name))

    def resolved(self) -> None:
        """``--continue``: the conflicted units whose markers are gone (``stage_gate`` checked) are merged."""
        for name, record in sorted(stage_gate.conflicted_units(self.workspace, self.plan_sha).items()):
            conflicts = [str(p) for p in (record.get("conflicts") or []) if isinstance(p, str)]
            units_mod.update(
                self.workspace,
                name,
                {"status": units_mod.MERGED, "merged_at": ws.utcnow(), "resolved_files": conflicts},
            )
            self.workspace.record_event("units", "resolved", {"unit": name, "resolved_files": conflicts})

    # -- one batch ---------------------------------------------------------

    def claim(self, names: Sequence[str]) -> "tuple[Optional[int], List[units_run.Claimed]]":
        """Claim, check and spend every unit of the batch before any starts; the refusal, or the claims.

        The attempts are spent first, since a claim removes the worktree an
        earlier run left; a refused batch gives them back.
        """
        workspace, loaded = self.workspace, self.ctx.loaded
        key = units_mod.pass_key(workspace)
        copies = worktrees.copies_for(workspace.root, self.provider.worktree_files, loaded.project_path)
        claims: List[units_run.Claimed] = []
        self.spending = _Spending(self.ctx, "implementer")
        # Before a claim removes what an earlier run left.
        problems = role_probe.launch_problems(
            self.provider, "implementer", workspace.root, _options(self.seat)
        )
        if problems:
            err("refusing to run unit(s) %s: %s" % (", ".join(names), "; ".join(problems)))
            return EXIT_REFUSED, []

        def refused(code: int) -> "tuple[Optional[int], List[units_run.Claimed]]":
            self.abandon(claims)
            return code, []

        for name in names:
            spent = self.spending.spend(piece=name, key=key)
            if spent is not None:
                return refused(spent)
        for name in names:
            try:
                claimed = units_run.claim(
                    workspace,
                    self.found,
                    self.by_name[name],
                    self.plan_sha,
                    self.settings.max_parallel,
                    copies,
                    checked_copies=self.settings.worktree_files,
                    decisions=self.carried_out["decisions_sha256"],
                )
            except units_run.Refused as exc:
                err("unit %s: %s" % (name, exc))
                return refused(EXIT_REFUSED)
            claims.append(claimed)
            if claimed.checks_skipped:
                err(
                    "note: %s: the environment could not be linked into its worktree; its checks run after "
                    "the merge" % name
                )
            for skipped in claimed.copies_skipped:
                err(
                    "note: %s: %s not copied into its worktree (%s)"
                    % (name, skipped.get("path"), skipped.get("reason"))
                )
        # Against each unit's own directory; a refusal removes every worktree just made.
        for claimed in claims:
            problems = role_probe.launch_problems(
                self.provider, "implementer", claimed.cwd, _options(self.seat)
            )
            if problems:
                err("refusing to run unit %s: %s" % (claimed.name, "; ".join(problems)))
                return refused(EXIT_REFUSED)
        return None, claims

    def abandon(self, claims: Sequence[units_run.Claimed]) -> None:
        """Give back what the batch spent, and release every unit it claimed."""
        self.spending.give_back()
        for claimed in claims:
            units_run.release(self.workspace, claimed.name, claimed.previous)

    def batch(self, names: Sequence[str]) -> int:
        """Run ``names`` as one batch of unit workers, check it, finish it; 0, 1, 2, 3, 5 or 10.

        5 when a delegated approval's re-check does not pass: every unit is
        finished and charged, and none is merged.
        """
        workspace, store = self.workspace, self.store
        code, claims = self.claim(names)
        if code is not None:
            return code
        refs = push_guard.RefState.capture(workspace.root)
        beside = peers.eligible(store, workspace.root, refs)
        hooks = stage_runner.repository_hooks(workspace.root, refs)
        # Built once for the batch, with the configuration in force: each unit's
        # baseline and the coordinator's check after the batch read this object.
        paths = protected_mod.ProtectedSet.build(workspace, self.ctx.loaded, hooks)
        places = self._places(claims, hooks, paths)
        if places is None:
            self.abandon(claims)
            return EXIT_REFUSED
        recheck = design_recheck.Recheck(self.ctx, paths)
        if not recheck.begin():
            self.abandon(claims)
            return EXIT_REFUSED
        batch = jobs_mod.new_job_id("batch")
        # Each unit's job id is made, and recorded in the home, before its job's files
        # exist: what every unit's guard leaves out of its workflow digest.
        job_ids = {c.name: jobs_mod.new_job_id(_UNIT.job) for c in claims}
        home_state.record_batch(
            store,
            batch,
            workspace.workflow,
            [c.name for c in claims],
            list(job_ids.values()),
            coordinator_job=self.ctx.job_id or "",
        )
        units_run.name_jobs(workspace, job_ids)
        mark = stage_runner.batch_mark(workspace, store, batch)
        ended = self._wait(batch, self.start(batch, claims, job_ids))
        silent = not all(self._outcomes(batch, claims).values())
        touched = stage_runner.batch_hit(workspace, store, batch, mark) if silent else None
        # Once, before the batch's outcome: what follows on a failing exit stays the last event.
        moved = self.report_moves(batch, claims)
        stop = self.stopped(batch, claims)
        results: Dict[str, _Result] = {}
        late = [str(job.get("id")) for job in ended if job.get("waited_out")]
        if stop is None and (late or not all(self._outcomes(batch, claims).values())):
            stage_runner.cancel_batch(workspace, store, batch)
            # A worker that left no outcome -- cancelled, killed or crashed -- checked nothing.
            # The workflow directory and the records first, then the refs and git's files, then the trees.
            if touched is not None:
                stop = stage_runner.record_scope_stop(workspace, store, touched[0], touched[1], batch)
            else:
                stop = stage_runner.check_refs(workspace, store, batch, refs, beside)
        if stop is None:
            stop, results = stage_runner.check_units(workspace, store, batch, places, hooks, self.approved)
        if stop is not None:
            self._charge_stopped(batch, claims)
            self.ended_after_moves(moved, batch, "stopped")
            return _say_stop(stop)
        outcomes = self._outcomes(batch, claims)
        if late:
            if not any(claimed.in_place for claimed in claims):
                recheck.restore()  # nothing of a worktree reaches the user's tree unmerged
            self._ended_late(batch, claims, late, outcomes, results)
            self.ended_after_moves(moved, batch, "units did not end in time")
            return EXIT_FAILED
        self._finish_units(batch, claims, outcomes, results)
        refused = [
            n for n, each in outcomes.items() if n in self.unstarted or each.get("status") == "refused"
        ]
        self.spending.give_back(refused)
        # Only now: approved again, the finished units are merged with no second run or charge.
        if len(refused) == len(outcomes):
            recheck.restore()
        else:
            held = recheck.settle([(results[p.name][0], p.base_tree, results[p.name][1]) for p in places])
            if held:
                return design_recheck.say(held)
        return EXIT_OK if all(outcome.get("status") == "ok" for outcome in outcomes.values()) else EXIT_FAILED

    def _outcomes(self, batch: str, claims: Sequence[units_run.Claimed]) -> Dict[str, Dict[str, Any]]:
        """What each claimed unit's worker wrote to the home; empty for one that ended before it could."""
        return {c.name: home_state.read_unit_outcome(self.store, batch, c.name) or {} for c in claims}

    def _places(
        self, claims: Sequence[units_run.Claimed], hooks: Tuple[str, ...], paths: protected_mod.ProtectedSet
    ) -> Optional[List[stage_runner.UnitPlace]]:
        """Each claimed unit's place and its baseline; None, said, when a base tree was not recorded."""
        records = self.entries()
        places: List[stage_runner.UnitPlace] = []
        for claimed in claims:
            record = records.get(claimed.name) or {}
            if not record.get("base_tree"):
                err("unit %s: its base tree could not be recorded" % claimed.name)
                return None
            places.append(
                stage_runner.unit_place(
                    self.workspace,
                    claimed.name,
                    claimed.cwd,
                    str(record["base_tree"]),
                    worktrees.links_of(record),
                    hooks,
                    paths,
                    str(record.get("check_tree") or ""),
                    record.get(units_run.SEEN),
                )
            )
        return places

    def _wait(self, batch: str, started: Mapping[str, str]) -> List[Dict[str, Any]]:
        """The ``started`` jobs' records once each has ended, the batch has stopped or the time is up."""
        if not started:
            return []
        one = (
            config_mod.run_timeout(self.ctx.loaded, "implementer").seconds
            + config_mod.idle_timeout(self.ctx.loaded, MODE_IMPLEMENT).seconds
        )
        return jobs_mod.wait_many(
            self.workspace,
            list(started.values()),
            timeout=one * LAUNCH_RUNS + BATCH_WAIT_SLACK,
            until=lambda _job: home_state.batch_stopped(self.store, batch) is not None,
        )

    def _ended_late(
        self,
        batch: str,
        claims: Sequence[units_run.Claimed],
        late: Sequence[str],
        outcomes: Mapping[str, Dict[str, Any]],
        results: Mapping[str, _Result],
    ) -> None:
        """Say that the ``late`` jobs were cancelled, and charge the units that ended before that."""
        err(
            "units did not end in time (jobs %s): they were cancelled, and nothing was merged"
            % ", ".join(late)
        )
        for claimed in claims:
            # A unit that ended before the cancel is run again all the same; what it cost is not lost.
            outcome = outcomes[claimed.name]
            if outcome and claimed.name in results:
                outcome = {"error": "its batch did not end in time", **outcome, "status": "cancelled"}
                self.charge(claimed, batch, outcome, units_mod.CANCELLED, *results[claimed.name])

    def _charge_stopped(self, batch: str, claims: Sequence[units_run.Claimed]) -> None:
        """Charge the units of a stopped batch that say what they cost, as failed runs; makes no git call."""
        if _state_lost(self.workspace):
            return
        outcomes = self._outcomes(batch, claims)
        for claimed in claims:
            outcome = outcomes[claimed.name]
            if not isinstance(outcome.get("run"), dict):
                continue
            stopped = {"error": "its batch ended in a scope stop", **outcome, "status": "stopped"}
            try:
                self.charge(claimed, batch, stopped, units_mod.CANCELLED, (), "")
            except (OSError, ValueError) as exc:
                err("what unit %s cost could not be recorded: %s" % (claimed.name, exc))

    def _finish_units(
        self,
        batch: str,
        claims: Sequence[units_run.Claimed],
        outcomes: Mapping[str, Dict[str, Any]],
        results: Mapping[str, _Result],
    ) -> None:
        """Record how each checked unit ended, then charge it, one after another; sets ``held``."""
        self.held = any(outcome.get("conflicts_missing") for outcome in outcomes.values())
        for claimed in claims:
            outcome = outcomes[claimed.name]
            changed, result_tree = results[claimed.name]
            if outcome.get("conflicts_missing"):
                # Failed, and its worktree kept with the edits it made: nothing of it is merged.
                status = units_mod.FAILED
                units_mod.update(
                    self.workspace,
                    claimed.name,
                    {
                        "status": status,
                        "error": CONFLICTS_MISSING,
                        "result_tree": result_tree,
                        "finished_at": ws.utcnow(),
                    },
                )
            else:
                ok = outcome.get("status") == "ok"
                status = units_run.finish(self.workspace, claimed.name, ok, result_tree)
            self.charge(claimed, batch, outcome, status, changed, result_tree)

    def report_moves(self, batch: str, claims: Sequence[units_run.Claimed]) -> bool:
        """Say and keep what other tasks moved while the units that finished ran (``peers.report``)."""
        outcomes = self._outcomes(batch, claims)
        moves = [move for each in outcomes.values() for move in each.get(peers.PEER_REFS) or []]
        peers.report(self.workspace, moves)
        return bool(moves)

    def ended_after_moves(self, moved: bool, batch: str, reason: str) -> None:
        """A failed batch's own event after ``peer_refs``, so the workflow is not listed as ending in it."""
        if not moved:
            return
        with contextlib.suppress(OSError):
            self.workspace.record_event("units", "failed", {"batch": batch, "reason": reason})

    def start(
        self, batch: str, claims: Sequence[units_run.Claimed], job_ids: Mapping[str, str]
    ) -> Dict[str, str]:
        """One ``--stage unit`` job per claim; unit name -> job id; ``unstarted`` the rest."""
        started: Dict[str, str] = {}
        for claimed in claims:
            args = {"unit": claimed.name, "batch": batch}
            stage_run = stage_run_record(self.ctx, _UNIT.command, args, self.cast)
            record = {"stage_run": dict(stage_run, batch=batch)}
            argv, prompt = worker_call(_UNIT.command, args)
            try:
                job = jobs_mod.start(
                    self.workspace,
                    _UNIT.job,
                    argv,
                    prompt=prompt,
                    unit=claimed.name,
                    worktree=None if claimed.in_place else claimed.cwd,
                    cwd=claimed.cwd,
                    record=record,
                    job_id=job_ids[claimed.name],
                )
            except ValueError as exc:
                err("unit %s: its worker could not be started: %s" % (claimed.name, exc))
                self.unstarted.add(claimed.name)
                continue
            if job.get("id"):
                started[claimed.name] = str(job["id"])
            if job.get("status") == "failed" and not job.get("pid"):  # with one, it ran and ended already
                self.unstarted.add(claimed.name)
                err("unit %s: its worker could not be started: %s" % (claimed.name, job.get("error")))
        return started

    def stopped(self, batch: str, claims: Sequence[units_run.Claimed]) -> Optional[Dict[str, Any]]:
        """The stop the batch ended in, read without git: its flag, the recorded stop, or a unit's outcome.

        A unit sets the flag before it records the stop, and is among the jobs
        cancelled here: so the stop is recorded here first, or the unit could
        be ended with the stop in neither the home nor ``state.json``.
        """
        flag = home_state.batch_stopped(self.store, batch)
        if flag is not None:
            try:
                stage_runner.record_scope_stop(
                    self.workspace, self.store, str(flag.get("kind")), flag.get("detail"), stage=_UNIT.job
                )
            except (OSError, ValueError) as exc:
                err("the stop of batch %s could not be recorded: %s" % (batch, exc))
        recorded = home_state.read_stop(self.store) or self.workspace.read_state().get("scope_stop")
        ends = [outcome.get("status") for outcome in self._outcomes(batch, claims).values()]
        if flag is None and recorded is None and "stopped" not in ends:
            return None
        stage_runner.cancel_batch(self.workspace, self.store, batch)
        found = recorded if isinstance(recorded, dict) else flag
        return (
            found if isinstance(found, dict) else {"kind": "unknown", "detail": "a unit of the batch stopped"}
        )

    def charge(
        self,
        claimed: units_run.Claimed,
        batch: str,
        outcome: Dict[str, Any],
        status: str,
        changed: Sequence[str],
        result_tree: str,
    ) -> None:
        """A unit's ``implementer`` event and charge, from the outcome its worker wrote to the home."""
        summary = outcome.get("run") if isinstance(outcome.get("run"), dict) else {}
        summary = dict(summary or {"provider": self.seat.get("provider"), "invoked": False})
        ok = outcome.get("status") == "ok"
        if not ok and outcome.get("error") and not summary.get("error"):
            summary["error"] = outcome.get("error")
        report = outcome.get("report")
        report_fields: Dict[str, Any] = report if isinstance(report, dict) else {}
        event = stage_runner.charge_writing(
            self.workspace,
            self.ctx.loaded,
            "implementer",
            summary,
            "ok" if ok else "failed",
            {
                "role": "implementer",
                "answered": ok,
                "unit": claimed.name,
                "batch": batch,
                "in_place": claimed.in_place,
                **self.carried_out,
                "unit_status": status,
                "checks_skipped": bool(claimed.checks_skipped or self.settings.unit_tests == "after_merge"),
                "result_tree": result_tree or None,
                "changed": list(changed),
                **report_fields,
            },
            cast=self.cast,
        )
        self.events.append(event)
        if not ok:
            err("unit %s failed: %s" % (claimed.name, _run_text(summary)))

    # -- merging -----------------------------------------------------------

    def touched_by(self, name: str, paths: Sequence[str]) -> Dict[str, List[str]]:
        """Each earlier-merged unit that changed one of ``paths``, and those."""
        touched: Dict[str, List[str]] = {}
        entries = self.entries()
        for unit in self.found:
            entry = entries.get(unit.name) or {}
            base, result = entry.get("base_tree"), entry.get("result_tree")
            if unit.name == name or entry.get("status") != units_mod.MERGED or not base or not result:
                continue
            excludes = worktrees.excludes(self.workspace, worktrees.links_of(entry))
            try:
                changed = units_merge.changed_paths(self.workspace.root, str(base), str(result), excludes)
            except units_merge.MergeError:
                continue
            shared = [path for path in paths if path in changed]
            if shared:
                touched[unit.name] = shared
        return touched

    def merge(self, names: Sequence[str]) -> int:
        """Merge every finished, unmerged unit of ``names`` into the working tree, in order; 0, 1, 7 or 10."""
        workspace = self.workspace
        for name in names:
            record = self.entries().get(name) or {}
            if record.get("status") != units_mod.SUCCEEDED:
                continue
            base, result = record.get("base_tree"), record.get("result_tree")
            excludes = worktrees.excludes(workspace, worktrees.links_of(record))
            try:
                results = units_merge.plan_merge(workspace.root, name, str(base), str(result), excludes)
                units_merge.apply(workspace, name, results)
            except units_merge.NotPutBack as exc:
                return _partly_applied(self.ctx, _IMPLEMENT.job, exc)
            except (units_merge.MergeError, atomic_file.Raced, OSError) as exc:
                err("could not merge %s: %s" % (name, exc))
                return EXIT_FAILED
            outside = units_merge.outside_files(self.by_name[name].files, [entry.path for entry in results])
            conflicts = [entry for entry in results if entry.action == units_merge.CONFLICT]
            if conflicts:
                paths = [entry.path for entry in conflicts]
                units_merge.write_brief(
                    workspace, name, conflicts, self.plan_text, self.touched_by(name, paths)
                )
                units_mod.update(
                    workspace,
                    name,
                    {
                        "status": units_mod.CONFLICTED,
                        "conflicts": paths,
                        "conflict_files": units_merge.conflict_files(workspace.root, conflicts),
                        "outside_files": outside,
                    },
                )
                workspace.record_event("units", "conflicted", {"unit": name, "conflicts": paths})
                err("%s conflicts in %d file(s): %s" % (name, len(paths), ", ".join(paths)))
                err("resolve them with the brief %s, then run: implement --continue" % self.brief(name))
                self.report(EXIT_CONFLICTS)
                return EXIT_CONFLICTS
            units_mod.update(
                workspace,
                name,
                {
                    "status": units_mod.MERGED,
                    "merged_at": ws.utcnow(),
                    "conflicts": [],
                    "outside_files": outside,
                },
            )
            workspace.record_event("units", "merged", {"unit": name, "files": len(results)})
            for path in outside:
                err("note: %s changed %s, outside its files" % (name, path))
        return EXIT_OK


def unit_job(ctx: Context, detach: bool = False, unit: str = "", batch: str = "") -> int:
    """``__worker --stage unit``: one unit of ``implement``'s batch, guarded; its outcome in the home.

    Run only by a stage worker the coordinator started (``detach`` is never
    true). Reads the claim the coordinator recorded, runs the implementer on
    the unit's header and the plan in the unit's directory, and writes how it
    ended -- ok, failed, refused or stopped, with the run's cost -- to
    ``home_state.write_unit_outcome``: never to the workflow directory, which
    every other unit of the batch is checking. Exit 0, 1, 2 or 10.
    """
    args = {"unit": unit, "batch": batch}
    cast = cast_and_gate(ctx, "unit", args)
    if isinstance(cast, int):
        return cast
    workspace, store = ctx.workspace, _store(ctx)

    def ended(outcome: Dict[str, Any], code: int) -> int:
        home_state.write_unit_outcome(store, batch, unit, dict(outcome, unit=unit, batch=batch))
        return code

    plan_text, plan_sha = approval_mod.read_plan(workspace)
    try:
        spec = next((u for u in units_mod.parse(plan_text) if u.name == unit), None)
    except units_mod.UnitsError as exc:
        spec, problem = None, str(exc)
    else:
        problem = "the plan has no unit %s" % unit
    record = units_mod.records(units_mod.load_state(workspace), plan_sha).get(unit) or {}
    if spec is None or record.get("status") != units_mod.RUNNING:
        message = problem if spec is None else "unit %s is not claimed for this batch" % unit
        err(message)
        return ended({"status": "refused", "error": message}, EXIT_REFUSED)
    in_place = bool(record.get("in_place"))
    cwd = workspace.root if in_place else str(record.get("worktree") or "")
    links = worktrees.links_of(record)
    seat, provider = _seat(cast, "implement")
    settings = ctx.loaded.implementation_settings()
    header = units_mod.header(spec, plan_text, bool(record.get("checks_skipped")), settings.unit_tests)
    try:
        prompt = implementer_prompt(ctx, plan_text, header)
    except instructions.InstructionsError as exc:
        err("not running unit %s: %s" % (unit, exc))
        return ended({"status": "refused", "error": str(exc)}, EXIT_REFUSED)
    launch = _launcher(ctx, seat, provider, "implementer", prompt, cwd, links)
    try:
        found = stage_runner.guarded(
            workspace,
            store,
            "unit",
            cwd,
            launch,
            stage=_UNIT.job,
            batch=batch,
            links=links,
            provider=provider,
            role="implementer",
            options=_options(seat),
            job=ctx.job_id,
            loaded=ctx.loaded,
        )
    except stage_runner.GuardError as exc:
        err("not running unit %s: %s" % (unit, exc))
        return ended({"status": "refused", "error": str(exc)}, EXIT_REFUSED)
    stop = found.stop if found.stop is not None else found.elsewhere
    if stop is not None:
        _say_stop(stop)
        # What the run cost goes with it: the coordinator charges it.
        summary = dict(_ran(seat, found.value).summary, error="scope stop (%s)" % stop.get("kind"))
        return ended(
            {"status": "stopped", "stop": {"kind": stop.get("kind")}, "run": summary}, EXIT_SCOPE_STOP
        )
    ran = _ran(seat, found.value)
    status = "ok" if ran.ok else "failed"
    out("unit %s: %s" % (unit, status))
    if ran.missing:
        err("unit %s failed: %s" % (unit, CONFLICTS_MISSING))
    outcome: Dict[str, Any] = {"status": status, "base_tree": found.base_tree, "run": ran.summary}
    report = ran.fields()
    if report:
        outcome["report"] = report
    if ran.missing:
        outcome["conflicts_missing"] = True
    if found.peer_refs:
        outcome[peers.PEER_REFS] = list(found.peer_refs)
    return ended(outcome, EXIT_OK if ran.ok else EXIT_FAILED)


# --------------------------------------------------------------------------- fix


class _FixWorktree:
    """The worktree the fixer runs in: a switch to a fallback replaces it with a fresh one."""

    def __init__(self, workspace: ws.Workspace, name: str) -> None:
        """Make the first; ``worktrees.WorktreeError`` or ``OSError`` when it cannot be made."""
        self.workspace = workspace
        self.name = name
        self.make()

    def make(self) -> None:
        #: What :meth:`remove` is given; None once it is gone.
        self.made: Optional[Dict[str, Any]] = worktrees.create(self.workspace, self.name)
        self.path = str(self.made["worktree"])
        self.links = worktrees.links_of(self.made)

    def remove(self) -> None:
        if self.made is not None:
            worktrees.remove(self.workspace.root, self.made, self.name)
            self.made = None


def fix(ctx: Context, detach: bool = False) -> int:
    """``fix [--detach]``: run the fixer on the accepted findings in ``fix-r<N>``, then bring the change back.

    Exit 0; 1 when the run or the apply failed; 2 refused; 3 the fixer's
    budget spent; 5 the re-check of a delegated approval not passed (the fix
    stays applied, its check owed), or under ``gates.level: A`` the cast or
    the triage not confirmed by the human (nothing was run); 7 the change
    conflicts with the main tree (the worktree is kept, the brief written);
    10 a scope stop (the worktree is kept), or a fix check that needs the
    human (the fix stays applied).
    """
    cast = cast_and_gate(ctx, "fix")
    if isinstance(cast, int):
        return cast
    seat, provider = _seat(cast, "fix")
    problems = platform_problems(provider, "fixer", seat)
    if problems:
        return _refuse_lines(["refusing to fix: %s" % p for p in problems])
    if detach:
        return detach_stage(ctx, "fix", {})
    try:
        cast = cast_points.check_spend(ctx, cast, "fix")
    except cast_points.ERRORS as exc:
        return _refuse_lines([str(exc)])
    refused = recast_refused(ctx, cast, "refusing to fix")
    if refused is not None:
        return refused
    seat, provider = _seat(cast, "fix")  # the check may have changed its model
    workspace, store = ctx.workspace, _store(ctx)
    data = stage_gate.code_report(workspace)
    # The brief is built from this read, so this read is what the human's yes must be to.
    refusal = stage_gate.unconfirmed_refusal(ctx.loaded, workspace.read_state(), data)
    if refusal:
        return _refuse(refusal)
    iteration = int(data.get("iteration") or 0) or 1
    name = "fix-r%d" % iteration
    brief = handoffs.fix_brief(workspace, data, units_mod.known_files(workspace.root))
    if brief.problems:
        return _refuse_lines(["refusing to fix: %s" % p for p in brief.problems])
    try:
        prompt = fixer_prompt(ctx, brief)
    except instructions.InstructionsError as exc:
        return _refuse_lines(["refusing to fix: %s" % exc])
    handoffs.write_brief(workspace, brief)
    try:
        worktree = _FixWorktree(workspace, name)
    except (worktrees.WorktreeError, OSError) as exc:
        return _refuse_lines(["no worktree could be made for the fix: %s" % exc])
    problems = role_probe.launch_problems(provider, "fixer", worktree.path, _options(seat))
    if problems:
        worktree.remove()
        return _refuse_lines(["refusing to fix: %s" % p for p in problems])
    spending = _Spending(ctx, "review_fixer")
    spent = spending.spend()
    if spent is not None:
        worktree.remove()
        return spent

    def guard(current: Dict[str, Any], runner: Provider) -> stage_runner.Guarded:
        return stage_runner.guarded(
            workspace,
            store,
            "fix",
            worktree.path,
            _launcher(ctx, current, runner, "fixer", prompt, worktree.path, worktree.links),
            stage=_FIX.job,
            links=worktree.links,
            provider=runner,
            role="fixer",
            options=_options(current),
            job=ctx.job_id,
            loaded=ctx.loaded,
            allowed=brief.allowed,
        )

    def prepare(current: Dict[str, Any], runner: Provider) -> List[str]:
        found_problems = role_probe.launch_problems(runner, "fixer", worktree.path, _options(current))
        if found_problems:
            return found_problems
        # The failed run left its worktree clean: it goes, and the fallback gets a fresh one.
        worktree.remove()
        try:
            worktree.make()
        except (worktrees.WorktreeError, OSError) as exc:
            return ["no worktree could be made for the fallback: %s" % exc]
        return []

    try:
        writing = _run_writing(ctx, cast, "fix", "fixer", seat, provider, prompt, guard, prepare)
    except stage_runner.GuardError as exc:
        spending.give_back()
        worktree.remove()
        return _refuse_lines(["not running the fixer: %s" % exc])
    tree = worktree.path
    found = writing.found
    if found.stop is not None:
        _charge_stopped(
            ctx, cast, "review_fixer", writing, {"role": "fixer", "iteration": iteration, "worktree": name}
        )
        err("the fixer's worktree is kept as it is: %s" % tree)
        return _say_stop(found.stop)
    ran = writing.ran
    summary = _summary_with_earlier(ctx, "review_fixer", writing)
    rejected = [change.path for change in found.rejected]
    applied = [path for path in found.changed if path not in rejected]
    fields: Dict[str, Any] = {
        "role": "fixer",
        "iteration": iteration,
        "findings": list(brief.findings),
        "worktree": name,
        "base_tree": found.base_tree,
        "result_tree": found.result_tree or None,
        "changed": applied,
        "answered": bool(ran.ok and applied),
        "fix_brief": workspace.relative(handoffs.fix_brief_path(workspace)),
        **ran.fields(),
        **writing.chain.fields(),
    }

    def charge(status: str) -> Dict[str, Any]:
        return stage_runner.charge_writing(
            workspace, ctx.loaded, "review_fixer", summary, status, fields, cast=cast
        )

    if not ran.ok:
        # A report with no Conflicts, or a run that failed after changing its worktree, keeps it.
        kept = ran.missing or writing.chain.blocked
        if kept:
            fields["worktree_kept"] = tree
        else:
            worktree.remove()
        charge("failed")
        err("the fixer failed: %s" % _run_text(summary))
        if kept:
            err("nothing was applied; the fixer's worktree is kept: %s" % tree)
        return EXIT_FAILED
    if found.rejected:
        fields["scope_exceeded"] = _record_rejected(ctx, tree, iteration, brief, found, rejected)
    exceeded = os.path.join(handoffs.fix_dir(workspace, iteration), handoffs.SCOPE_EXCEEDED)
    checking = fix_check.Inputs(
        iteration,
        handoffs.accepted_findings(data),
        applied,
        found.base_tree,
        exceeded if found.rejected else "",
    )
    recheck = design_recheck.Recheck(ctx)
    if not recheck.begin():
        fields.update(answered=False, worktree_kept=tree)
        charge("failed")
        err("nothing was applied; the fixer's worktree is kept: %s" % tree)
        return EXIT_FAILED
    applying = [(applied, found.base_tree, found.result_tree)]
    # Owed from here until a check settles it, whatever ends this process first.
    fix_check.owe(workspace, checking)
    try:
        code, conflicts = _apply_fix(ctx, name, found, worktree.links, rejected)
    except units_merge.NotPutBack as exc:
        fields.update(answered=False, worktree_kept=tree)
        charge("failed")
        unapproved = recheck.settle(applying)
        if unapproved:
            design_recheck.say(unapproved)
        fix_check.note(ctx, checking, fix_check.PARTIAL_APPLY)
        err("the fixer's worktree is kept as it is: %s" % tree)
        return _partly_applied(ctx, _FIX.job, exc)
    if code == EXIT_FAILED:
        # Every file written was put back (``units_merge.apply``): there is nothing to check.
        recheck.restore()
        fix_check.clear_owed(workspace)
        fields.update(answered=False, worktree_kept=tree)
        charge("failed")
        err("the fixer's worktree is kept: %s" % tree)
        return EXIT_FAILED
    if conflicts:
        fields.update(
            conflicts=conflicts,
            worktree_kept=tree,
            brief=workspace.relative(units_merge.brief_path(workspace, name)),
        )
    else:
        worktree.remove()
    fields[fix_states.CHECK_OWED] = True
    event = charge("ok")
    unapproved = recheck.settle(applying)
    # The check before any output: what is printed below only depends on how it is asked for.
    if unapproved:
        checked = None  # it stays owed: ``test`` makes it once the human approved
    elif conflicts:
        checked = fix_check.note(ctx, checking, fix_check.CONFLICTS)
    else:
        checked = fix_check.run(ctx, cast, checking)
    _say_fix(ctx, event, fields, conflicts)
    if checked is None:
        return design_recheck.say(unapproved)
    if conflicts:
        return EXIT_CONFLICTS
    code = _say_check(checked, quiet=ctx.as_json)
    if code == EXIT_OK and not ctx.as_json:
        out("next: test")
    return code


def _record_rejected(
    ctx: Context,
    tree: str,
    iteration: int,
    brief: handoffs.Brief,
    found: stage_runner.Guarded,
    rejected: Sequence[str],
) -> Dict[str, Any]:
    """Keep and say what the fixer changed outside the allowed set; the event's ``scope_exceeded``."""
    record = handoffs.record_rejected(
        ctx.workspace,
        tree,
        iteration,
        brief,
        found.rejected,
        found.base_tree,
        found.result_tree,
        keep=_keep_rejected_content(ctx),
    )
    kept = ctx.workspace.relative(record)
    err(
        "the fixer changed %d file(s) outside the allowed set, not applied: %s (see %s)"
        % (len(rejected), ", ".join(plain(path) for path in rejected), kept)
    )
    return {"file": kept, "paths": list(rejected)}


def _say_fix(
    ctx: Context, event: Dict[str, Any], fields: Mapping[str, Any], conflicts: Sequence[str]
) -> None:
    """Print the applied fix, from the ``fields`` charged for it, and how to go on after ``conflicts``."""
    if ctx.as_json:
        workflow = ctx.workspace.workflow
        emit_json(dict(event, workflow=workflow, fix_check=fix_check.view(ctx.workspace)))
    else:
        named = ", ".join(fields["findings"]) or "no finding"
        out("fixer ok: %d file(s) changed (%s)" % (len(fields["changed"]), named))
        for path in fields["changed"]:
            out("  %s" % path)
    if conflicts:
        err(
            "the fix conflicts with the working tree in %d file(s): %s"
            % (len(conflicts), ", ".join(conflicts))
        )
        err("resolve them with the brief %s, then run: test" % fields["brief"])
        err("the fixer's worktree is kept until you delete it: %s" % fields["worktree_kept"])
        err("the fix check waits for them: that test runs it first")


def _say_check(record: fix_check.Record, quiet: bool = False) -> int:
    """Say what came of a fix check (nothing on stdout when ``quiet``); 0, or 10 when it needs the human."""
    if record.stop is None:
        if not quiet:
            for line in fix_check.lines_of(record):
                out(line)
        return EXIT_OK
    for line in fix_check.lines_of(record):
        err(line)
    return EXIT_SCOPE_STOP


def _keep_rejected_content(ctx: Context) -> bool:
    """The global ``fix.keep_rejected_content``: a project config cannot turn it on."""
    section = ctx.loaded.global_layer.get("fix")
    return isinstance(section, dict) and section.get("keep_rejected_content") is True


def _apply_fix(
    ctx: Context, name: str, found: stage_runner.Guarded, links: Sequence[str], rejected: Sequence[str] = ()
) -> "tuple[int, List[str]]":
    """Bring the fixer's change from its worktree into the main tree; the exit, and the conflicting paths.

    Only the allowed part: the ``rejected`` paths are left out as literal
    paths (a name holding ``*``, ``?`` or ``[`` excludes only itself).
    ``units_merge.NotPutBack`` is raised for the caller to stop on
    (``partial-apply``): a rollback that could not restore every file.
    """
    workspace = ctx.workspace
    excludes = worktrees.excludes(workspace, list(links))
    try:
        results = units_merge.plan_merge(
            workspace.root,
            name,
            found.base_tree,
            found.result_tree,
            excludes,
            literal_excludes=list(rejected),
        )
        units_merge.apply(workspace, name, results)
    except units_merge.NotPutBack:
        raise
    except (units_merge.MergeError, atomic_file.Raced, OSError) as exc:
        err("could not apply the fix to the working tree: %s" % exc)
        return EXIT_FAILED, []
    conflicts = [entry for entry in results if entry.action == units_merge.CONFLICT]
    if conflicts:
        plan_text, _ = approval_mod.read_plan(workspace)
        units_merge.write_brief(workspace, name, conflicts, plan_text, {})
    return EXIT_OK, [entry.path for entry in conflicts]


# --------------------------------------------------------------------------- detaching


def _implement_job(ctx: Context, detach: bool = False, **args: Any) -> int:
    """``implement`` as a stage worker runs it: ``continue`` is the job's key, and no Python name."""
    return implement(
        ctx,
        detach,
        unit=args.get("unit") or None,
        resume=bool(args.get("continue")),
        keep=args.get("keep") or (),
        repair=bool(args.get("repair")),
    )


#: The handler of each ``stage_gate`` row of this module that ``--detach`` can run.
DETACHABLE = detachable(
    {
        "implement": _implement_job,
        "unit": unit_job,
        "test": test,
        "fix": fix,
    }
)
