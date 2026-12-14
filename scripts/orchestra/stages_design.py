"""The design half of the 2.0 pipeline: ``start``, the questions, the plan and its review.

1.x left the order of these stages to the orchestrator's reading of the skill:
it wrote the architect's prompt itself, chose ``--output .ai/plan.md``, ran
``review run --design`` when it judged a round was due, and approved when it
thought the user had said yes. Each step was a command anyone could run at any
time with any arguments. 2.0 makes each stage one command whose seat comes
from ``cast.json`` (``cast.load``), whose order is ``stage_gate.check``'s,
and whose prompt the CLI builds from what the workflow recorded:

- ``start`` resolves the cast once, freezes the global ``tests.commands``,
  records both digests in the 2.0 home, and keeps the request;
- ``questions ask`` runs the questioner seat on the request and records the
  blocks it prints (``questions record`` and ``questions answer`` are the
  conductor's and the human's side, ported from 1.x ``cli_questions``);
- ``design`` runs the architect seat on the request, the decisions, the
  recent history and -- for a revision -- the reviewed plan with its triaged
  findings, and saves what the architect prints as ``plan.md``. The
  architect is never asked to write a file: its preamble says it may not;
- ``design review`` fans the plan out over the cast's design-review seats,
  as 1.x ``review run --design`` did, without the panel planning (no
  ``when``, no trimming: exactly the cast's seats);
- ``triage --design`` records the conductor's decision on each finding;
- ``design approve`` records the human's yes with their words verbatim,
  attributed and checked against live runs (T2 plan, 4c). It is the only
  caller of ``approval.record`` (a static test checks it).

Every handler takes a :class:`Context` and returns the exit code. A handler
that launches a role holds the live-run marker while it runs
(``stage_runner``). ``--detach`` hands the same handler to a stage worker
(``stage_worker``) with the arguments it was given.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from . import approval as approval_mod
from . import cast as cast_mod
from . import config as config_mod
from . import home_state, host, instructions, review, stage_gate, stage_runner
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import optimization as opt_mod
from . import questions as questions_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .console import emit_json, err, out
from .providers import MODE_PLAN, MODE_REVIEW
from .review_fanout import fenced
from .worker import COMMAND as WORKER_COMMAND
from .worker import STAGE_FLAG

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED

#: Where a questioner reply that could not be read is kept, for the conductor
#: to fix the format of and record with ``questions record --by architect``.
QUESTIONS_REPLY_FILE = "questions-reply.md"

#: How many commits of history the architect is handed.
HISTORY_COMMITS = 20

#: The body of the questioner's prompt, after its preamble.
QUESTIONER_TEMPLATE = """\
You are the questioner for a software change. Before a plan is made, find the points where \
the request leaves open a decision only its owner can make: a choice that changes what gets \
built, and that neither the request nor the code already settles.

## The request

{request}

## Decisions already made

{decisions}

## Your answer

Ask only what matters, at most five questions. Give each as one block, exactly in this form:

## Question
- Topic: <a few words>
- Question: <one question the owner can answer>
- Why it matters: <what in the plan depends on the answer>
- Option A: <one answer>
- Option B: <another answer>
- Recommended: <the letter> -- <why>

Options run A, B, C and so on, two to five of them, with no gap. When nothing needs asking, \
answer exactly:

No questions.
"""

#: The body of the architect's prompt, after its preamble.
ARCHITECT_TEMPLATE = """\
You are the architect for a software change. Read the repository as you need to, then give \
the implementation plan for the request below.

## The request

{request}

## Decisions already made

These are the owner's answers; take them as settled.

{decisions}

## Recent history

{history}
{revision}
## The plan

Give the whole plan in Markdown, with these sections:

- ## Goal: what the change is for, in a few sentences.
- ## Proposed Change: what to change, and how.
- ## Files to Modify: each file, and what changes in it.
- ## Tests: the tests to add or change, and what each one checks.
- ## Risks: what could go wrong, and how the plan guards against it.

Keep to the existing conventions, make the smallest change that does the job, and leave \
unrelated code alone. Where the request is vague, or the code contradicts it, say so in the \
plan instead of papering over it.
"""

#: Added to the architect's prompt when a design round reviewed the plan on disk.
REVISION_TEMPLATE = """
## The plan under revision

A design review was made over this plan. Give the whole revised plan, not a list of edits.

{plan}

## Findings to address

{accepted}

## Findings set aside

{set_aside}
"""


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


def _store(ctx: Context) -> home_state.Store:
    if ctx.store is None:  # open_context(need_store=True) never leaves it so
        raise ContextError("the 2.0 home cannot be opened")
    return ctx.store


def _refuse(refusal: stage_gate.Refusal) -> int:
    for line in refusal.message.splitlines() or [""]:
        err(line)
    return refusal.exit


def _book(ctx: Context) -> ledger_mod.Ledger:
    return ledger_mod.Ledger(ctx.workspace, ledger_mod.budget_settings(ctx.loaded.data))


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
    store = _store(ctx)
    stopped = stage_gate.scope_stop_refusal(ctx.workspace, store)
    if stopped:
        return _refuse(stopped)
    try:
        cast = cast_mod.load(ctx.workspace, store)
    except cast_mod.CastError as exc:
        err(str(exc))
        return EXIT_REFUSED
    refusal = stage_gate.check(gate, ctx.workspace, cast, ctx.loaded, store, args or {}, env)
    if refusal:
        return _refuse(refusal)
    return cast


# --------------------------------------------------------------------------- start


def _read_input(path: str, what: str) -> Optional[str]:
    """The text of ``path`` (``-`` is stdin); None, with the reason on stderr, when there is none."""
    if path == "-":
        return sys.stdin.read()
    resolved = os.path.abspath(path)
    if not os.path.isfile(resolved):
        err("%s does not exist: %s" % (what, resolved))
        return None
    try:
        with open(resolved, "r", encoding="utf-8-sig", errors="replace") as handle:
            return handle.read()
    except OSError as exc:
        err("%s cannot be read: %s (%s)" % (what, resolved, exc))
        return None


def start(ctx: Context, request_arg: str) -> int:
    """``start --request FILE|-``: resolve and write the cast, freeze the tests, keep the request."""
    workspace, loaded, store = ctx.workspace, ctx.loaded, _store(ctx)
    text = _read_input(request_arg, "request file")
    if text is None:
        return EXIT_REFUSED
    refusal = stage_gate.start_refusal(workspace, loaded, store, text)
    if refusal:
        return _refuse(refusal)
    resolution = cast_mod.resolve(loaded, workspace.workflow)
    refusal = stage_gate.start_refusal(workspace, loaded, store, text, resolution)
    if refusal:
        return _refuse(refusal)
    commands = loaded.tests_settings().commands
    try:
        digests = cast_mod.write(workspace, resolution.cast, commands, store)
    except (cast_mod.CastError, home_state.HomeStateError) as exc:
        err(str(exc))
        return EXIT_REFUSED
    ws.write_text(stage_gate.request_path(workspace), text)
    workspace.record_event(
        "start",
        "ok",
        {"digests": digests, "warnings": list(resolution.warnings)},
    )
    for warning in resolution.warnings:
        err("warning: %s" % warning)
    cast = resolution.cast
    if ctx.as_json:
        emit_json(
            {
                "workflow": workspace.workflow,
                "cast": workspace.relative(cast_mod.cast_path(workspace)),
                "digests": digests,
                "warnings": list(resolution.warnings),
                "seats": {stage: cast_mod.seats(cast, stage) for stage in cast_mod.STAGES},
            }
        )
        return EXIT_OK
    out("started workflow %s" % workspace.workflow)
    out("  cast: %s" % workspace.relative(cast_mod.cast_path(workspace)))
    for stage in cast_mod.STAGES:
        out("  %-13s %s" % (stage, ", ".join(seat_label(seat) for seat in cast_mod.seats(cast, stage))))
    out("  tests: %d frozen command(s)" % len(commands))
    out("next: questions ask")
    return EXIT_OK


def seat_label(seat: Dict[str, Any]) -> str:
    """One seat as ``start`` and ``status`` print it: provider/model family, and its name when it has one."""
    model = seat.get("model") if isinstance(seat.get("model"), dict) else {}
    family = (model or {}).get("family") or (model or {}).get("id") or "default"
    name = " (%s)" % seat["name"] if seat.get("name") else ""
    return "%s/%s%s" % (seat.get("provider"), family, name)


# --------------------------------------------------------------------------- questions


def _deadlines(ctx: Context, mode: str) -> "tuple[int, int]":
    """The total and the no-output deadline of a planning run (the architect's, as 1.x read them)."""
    return (
        config_mod.run_timeout(ctx.loaded, "architect").seconds,
        config_mod.idle_timeout(ctx.loaded, mode).seconds,
    )


def _instruction_block(ctx: Context) -> str:
    """The project instructions a planning run's prompt carries, with a note per unreadable source."""
    resolved = instructions.resolve(ctx.loaded, "architect")
    for line in instructions.problem_notes([resolved], "running"):
        err(line)
    return instructions.run_block(resolved)


def questioner_prompt(ctx: Context) -> str:
    """The questioner's prompt body: the request, and the decisions recorded so far."""
    state = ctx.workspace.read_state()
    request = ws.read_text(stage_gate.request_path(ctx.workspace)).strip()
    decisions = questions_mod.decisions_text(state).strip()
    body = QUESTIONER_TEMPLATE.format(
        request=request or "Not recorded.", decisions=decisions or "None recorded yet."
    )
    return _instruction_block(ctx) + body


def _spend(ctx: Context, stage: str) -> Optional[int]:
    """Consume one attempt of ``stage``'s budget; exit 3 when it is spent."""
    try:
        _book(ctx).consume(stage)
    except ledger_mod.BudgetExhausted as exc:
        err("budget spent: %s" % exc)
        err("Report what is still open to the human instead of retrying. Exit 3.")
        return ledger_mod.EXIT_BUDGET_EXHAUSTED
    return None


def _cap_line(rounds: int, limit: Any) -> str:
    """A question round refused under the state lock, worded as ``stage_gate``'s check before it."""
    return (
        "round cap reached (%d of %s, design.max_question_rounds): present the open points together "
        "and ask the human how to proceed" % (rounds, limit)
    )


def _show_questions(ids: Sequence[str], workspace: ws.Workspace) -> None:
    data = questions_mod.read(workspace.read_state())
    for question in data["questions"]:
        if question.get("id") not in ids:
            continue
        out("")
        out("%s %s" % (question.get("id"), question.get("topic")))
        out("  %s" % question.get("question"))
        for option in question.get("options") or []:
            out("  %s: %s" % (option.get("key"), option.get("text")))
        recommended = question.get("recommended")
        if isinstance(recommended, dict):
            out("  recommended: %s" % recommended.get("key"))


def questions_ask(ctx: Context, detach: bool = False) -> int:
    """``questions ask``: run the questioner seat and record the questions it asks.

    Exit 6 when it asked something (ask the human), 0 when it had nothing to
    ask, 1 when the run failed or its reply could not be read (the reply is
    kept for the conductor), 3 when ``budgets.architect_questions`` is spent.
    """
    cast = cast_and_gate(ctx, "questions_ask")
    if isinstance(cast, int):
        return cast
    if detach:
        return detach_stage(ctx, "questions ask", {})
    spent = _spend(ctx, questions_mod.RUN_STAGE)
    if spent is not None:
        return spent
    workspace, loaded = ctx.workspace, ctx.loaded
    seat = cast_mod.seats(cast, "questions")[0]
    timeout, idle = _deadlines(ctx, MODE_PLAN)
    prompt = questioner_prompt(ctx)
    token = stage_runner.begin(workspace, loaded, "questions", {"provider": seat.get("provider")}, timeout)
    result = stage_runner.run_seat(workspace, _store(ctx), "questions", seat, prompt, timeout, idle)
    reply = result.stdout or ""
    parsed: List[Dict[str, Any]] = []
    problems: List[str] = []
    if result.ok:
        parsed, problems = questions_mod.parse(reply, "architect")
    stage_runner.finish(
        workspace,
        loaded,
        "questions",
        seat,
        result,
        {"answered": bool(reply.strip()), "readable": result.ok and not problems},
        token=token,
    )
    if not result.ok:
        err("the questioner failed: %s" % ((result.stderr or "").strip() or "exit %s" % result.exit_code))
        return EXIT_FAILED
    if problems:
        kept = os.path.join(workspace.execution_dir, QUESTIONS_REPLY_FILE)
        ws.write_text(kept, reply)
        err("the questioner's reply could not be read; nothing was recorded:")
        for problem in problems:
            err("  - %s" % problem)
        err(
            "Its reply is kept in %s: fix the format, keep the content, and record it with "
            "`questions record --by architect --file %s`."
            % (workspace.relative(kept), workspace.relative(kept))
        )
        return EXIT_FAILED
    info = questions_mod.current_for(loaded, workspace)
    try:
        recorded = questions_mod.record(workspace, parsed, "architect", max_rounds=info["max_rounds"])
    except questions_mod.RoundCapReached as exc:
        err(_cap_line(exc.rounds, info["max_rounds"]))
        return EXIT_REFUSED
    if ctx.as_json:
        emit_json({"round": recorded["round"], "ids": recorded["ids"], "workflow": workspace.workflow})
    elif recorded["ids"]:
        out("architect round %d asked %s" % (recorded["round"], ", ".join(recorded["ids"])))
        _show_questions(recorded["ids"], workspace)
    else:
        out("architect round %d: no questions" % recorded["round"])
    if recorded["ids"]:
        err("Ask the human; record their words with `questions answer`. Never answer for them. Exit 6.")
        return questions_mod.EXIT_QUESTIONS_PENDING
    return EXIT_OK


def questions_record(ctx: Context, file_arg: str, by: str = "orchestrator") -> int:
    """``questions record --file F|-``: record question blocks, all or none."""
    cast = cast_and_gate(ctx, "questions_record")
    if isinstance(cast, int):
        return cast
    workspace = ctx.workspace
    text = _read_input(file_arg, "question file")
    if text is None:
        return EXIT_REFUSED
    parsed, problems = questions_mod.parse(text, by)
    if problems:
        err("nothing recorded: %s" % file_arg)
        for problem in problems:
            err("  - %s" % problem)
        err("Fix the format and keep the content, or ask again.")
        return EXIT_REFUSED
    if by == "orchestrator" and not parsed:
        out("no questions to record")
        return EXIT_OK
    info = questions_mod.current_for(ctx.loaded, workspace)
    try:
        result = questions_mod.record(workspace, parsed, by, max_rounds=info["max_rounds"])
    except questions_mod.RoundCapReached as exc:
        err(_cap_line(exc.rounds, info["max_rounds"]))
        return EXIT_REFUSED
    decisions = workspace.relative(workspace.decisions_path)
    if result["ids"]:
        out("recorded %s (asked by the %s) in %s" % (", ".join(result["ids"]), by, decisions))
    else:
        out("recorded architect round %d with no questions in %s" % (result["round"], decisions))
    still_open = questions_mod.open_ids(questions_mod.read(workspace.read_state()))
    return questions_mod.EXIT_QUESTIONS_PENDING if still_open else EXIT_OK


def questions_answer(
    ctx: Context,
    ids: Sequence[str],
    option: Optional[str] = None,
    text: Optional[str] = None,
    delegate: bool = False,
    revise: bool = False,
) -> int:
    """``questions answer ID… (--option K | --text T | --delegate)``: the human's answer, as given."""
    given = [option is not None, text is not None, bool(delegate)]
    if given.count(True) != 1:
        err("give exactly one of --option, --text or --delegate")
        return EXIT_REFUSED
    if len(ids) > 1 and not delegate:
        err("several ids take --delegate only: answer the others one at a time")
        return EXIT_REFUSED
    if text is not None and not text.strip():
        err("--text is empty: record the human's own words")
        return EXIT_REFUSED
    cast = cast_and_gate(ctx, "questions_answer")
    if isinstance(cast, int):
        return cast
    workspace = ctx.workspace
    kind = "option" if option is not None else ("text" if text is not None else "delegated")
    try:
        answered = questions_mod.answer(
            workspace, list(ids), kind, text=text or "", option=option or "", revise=revise
        )
    except questions_mod.QuestionError as exc:
        err(str(exc))
        return EXIT_REFUSED
    for question in answered:
        out("%s: %s" % (question["id"], question["answer"]["text"]))
    still_open = questions_mod.open_ids(questions_mod.read(workspace.read_state()))
    if still_open:
        out("still open: %s" % ", ".join(still_open))
        return questions_mod.EXIT_QUESTIONS_PENDING
    return EXIT_OK


def questions_show(ctx: Context, open_only: bool = False) -> int:
    """``questions show``: the recorded questions and answers, as text or one JSON object."""
    workspace = ctx.workspace
    info = questions_mod.current_for(ctx.loaded, workspace)
    data = questions_mod.read(workspace.read_state())
    found = data["questions"]
    if open_only:
        found = [q for q in found if not isinstance(q.get("answer"), dict)]
    if ctx.as_json:
        emit_json(
            {
                "mode": info["mode"],
                "state": info["state"],
                "pending": info["pending"],
                "questions": found,
                "rounds": data["rounds"],
                "decisions_file": info["decisions_file"],
                "workflow": workspace.workflow,
            }
        )
        return EXIT_OK
    out(
        "Design questions: %s (design.ask_questions: %s), %d architect round(s) of %s"
        % (
            info["state"],
            config_mod.ask_questions_mode_shown(info["mode"]),
            info["architect_rounds"],
            info["max_rounds"],
        )
    )
    if not found:
        out("  no open questions" if open_only else "  none recorded")
        return EXIT_OK
    for question in found:
        given = question.get("answer")
        status = "answered" if isinstance(given, dict) else "open"
        out("")
        out(
            "%s [%s] %s (asked by the %s)"
            % (question.get("id"), status, question.get("topic"), question.get("by"))
        )
        out("  %s" % question.get("question"))
        for option in question.get("options") or []:
            out("  %s: %s" % (option.get("key"), option.get("text")))
        recommended = question.get("recommended")
        if isinstance(recommended, dict):
            out("  recommended: %s" % recommended.get("key"))
        if isinstance(given, dict):
            out("  answer: %s" % given.get("text"))
    return EXIT_OK


# --------------------------------------------------------------------------- design


def _design_data(workspace: ws.Workspace) -> Dict[str, Any]:
    data = ws.read_json(workspace.design_review().consolidated_json_path, {}) or {}
    return data if isinstance(data, dict) else {}


def _history(root: str) -> str:
    code, text, _ = ws.git(["log", "--oneline", "--no-decorate", "-n", str(HISTORY_COMMITS)], root)
    lines = text.strip()
    return lines if code == 0 and lines else "No commits yet."


def _finding_line(finding: Dict[str, Any]) -> str:
    parts = ["- %s (%s" % (finding.get("id"), finding.get("severity") or "?")]
    if finding.get("file"):
        parts.append(", %s" % finding.get("file"))
    parts.append("): %s" % (finding.get("problem") or finding.get("title") or "(no problem stated)"))
    if finding.get("recommended_fix"):
        parts.append(" Recommended: %s" % " ".join(str(finding["recommended_fix"]).split()))
    if finding.get("triage_note"):
        parts.append(" Conductor's note: %s" % finding["triage_note"])
    return "".join(parts)


def architect_prompt(ctx: Context) -> str:
    """The architect's prompt body: the request, the decisions, the history, and a revision's inputs.

    A revision is a plan on disk with a design round over it: the plan goes
    in whole with the findings the conductor accepted, and those it set
    aside, so the architect answers the round instead of starting over.
    """
    workspace = ctx.workspace
    state = workspace.read_state()
    request = ws.read_text(stage_gate.request_path(workspace)).strip()
    decisions = questions_mod.decisions_text(state).strip()
    revision = ""
    plan_text, _ = approval_mod.read_plan(workspace)
    data = _design_data(workspace)
    if plan_text and data.get("snapshot"):
        findings = [f for f in data.get("findings") or [] if isinstance(f, dict)]
        accepted = [_finding_line(f) for f in findings if f.get("triage") == "accepted"]
        set_aside = [_finding_line(f) for f in findings if f.get("triage") in ("rejected", "duplicate")]
        revision = REVISION_TEMPLATE.format(
            plan=fenced(plan_text, "markdown"),
            accepted="\n".join(accepted) or "None.",
            set_aside="\n".join(set_aside) or "None.",
        )
    body = ARCHITECT_TEMPLATE.format(
        request=request or "Not recorded.",
        decisions=decisions or "None recorded.",
        history=_history(ctx.root),
        revision=revision,
    )
    return _instruction_block(ctx) + body


def design(ctx: Context, detach: bool = False) -> int:
    """``design``: run the architect seat and save what it prints as ``plan.md``.

    The plan is the run's stdout as it came, byte for byte; an empty reply
    leaves the plan as it was. Exit 1 when the run failed or printed nothing,
    3 when ``budgets.architect`` is spent.
    """
    cast = cast_and_gate(ctx, "design")
    if isinstance(cast, int):
        return cast
    if detach:
        return detach_stage(ctx, "design", {})
    spent = _spend(ctx, "architect")
    if spent is not None:
        return spent
    workspace, loaded = ctx.workspace, ctx.loaded
    seat = cast_mod.seats(cast, "design")[0]
    timeout, idle = _deadlines(ctx, MODE_PLAN)
    prompt = architect_prompt(ctx)
    token = stage_runner.begin(workspace, loaded, "design", {"provider": seat.get("provider")}, timeout)
    result = stage_runner.run_seat(workspace, _store(ctx), "design", seat, prompt, timeout, idle)
    plan = result.stdout or ""
    answered = bool(result.ok and plan.strip())
    if answered:
        ws.write_text(workspace.plan_path, plan)
    stage_runner.finish(
        workspace,
        loaded,
        "design",
        seat,
        result,
        {"answered": answered, "wrote_plan": answered, "output": workspace.relative(workspace.plan_path)},
        token=token,
    )
    if not result.ok:
        err("the architect failed: %s" % ((result.stderr or "").strip() or "exit %s" % result.exit_code))
        return EXIT_FAILED
    if not answered:
        err("the architect printed nothing; %s was left as it was" % workspace.relative(workspace.plan_path))
        return EXIT_FAILED
    _, digest = approval_mod.read_plan(workspace)
    state = workspace.read_state()
    final = stage_gate.design_final_pass(workspace, loaded, state, stage_gate.design_view(workspace, state))
    if ctx.as_json:
        emit_json(
            {
                "plan": workspace.relative(workspace.plan_path),
                "sha256": digest,
                "final_pass": final.get("state"),
                "workflow": workspace.workflow,
            }
        )
    else:
        out("plan written: %s (sha256 %s)" % (workspace.relative(workspace.plan_path), digest[:12]))
    if final.get("state") == "done":
        err(
            "note: this is the one revision after the last permitted design round; it is not "
            "re-reviewed. Show it to the human and ask for approval."
        )
    elif not ctx.as_json:
        out("next: design review")
    return EXIT_OK


def _consolidate(
    scope: ws.Workspace,
    reviewers: Sequence[Dict[str, Any]],
    runs: Sequence[review.ReviewerRun],
    iteration: int,
    lineage: str,
    round_id: Optional[str],
    reviewed: bool,
) -> Tuple[Dict[str, Any], List[str]]:
    """The round's report, from the seats' reports, saved under its lock (1.x ``_consolidate_round``).

    Every seat of the cast runs every round (no ``--only``, no panel
    planning), so the round's own runs are the whole reviewer table: 1.x's
    merge with the previous table has nothing to keep. A round no seat
    reviewed publishes its id as ``unreviewed_round``, never as a completed
    one: approving over it would look clean.
    """
    ids = [str(r.get("id")) for r in reviewers]
    findings, stale = review.read_reports(scope, ids, review.current_snapshot_stamp(scope))
    run_dicts = [run.to_dict() for run in runs]

    def rebuilt(_previous: Dict[str, Any]) -> Dict[str, Any]:
        return review.build_consolidation(
            scope,
            run_dicts,
            findings,
            iteration,
            lineage,
            completed_round=round_id if reviewed else None,
            unreviewed_round=None if reviewed else round_id,
        )

    data = review.update_consolidation(scope, rebuilt) or {}
    return data, stale


def _reviewer_line(run: review.ReviewerRun) -> str:
    mark = "ok" if run.status == "ok" else ("PARTIAL" if run.status == "partial" else "FAILED")
    return "%-7s %-24s %-8s %-18s %s" % (
        mark,
        run.reviewer.get("id"),
        run.reviewer.get("provider"),
        run.model_display or "?",
        run.error or "%d finding(s)" % run.findings,
    )


def design_review(ctx: Context, detach: bool = False) -> int:
    """``design review``: one design round over the plan, run by the cast's design-review seats.

    Exit 0 when at least one seat came back with a review; 1 when every seat
    failed or was partial; 3 at the round cap, over ``max_chars`` or with the
    runtime budget spent (``stage_gate`` and here, before the plan is frozen,
    so a refused round leaves the previous round's plan and triage as they were).
    """
    cast = cast_and_gate(ctx, "design_review")
    if isinstance(cast, int):
        return cast
    if detach:
        return detach_stage(ctx, "design review", {})
    workspace, loaded = ctx.workspace, ctx.loaded
    scope = workspace.design_review().ensure()
    request_path = stage_gate.request_path(workspace)
    if not os.path.isfile(request_path):
        request_path = ""
    decisions = questions_mod.decisions_text(workspace.read_state())
    try:
        plan_text, request_text, digest = review.design_digest(
            scope, scope.plan_path, request_path, decisions
        )
    except review.ReviewError as exc:
        err(str(exc))
        return EXIT_REFUSED
    book = _book(ctx)
    book.clear_stalls()
    lineage = review.review_lineage(scope, book.workflow_id())
    iteration = review.next_iteration(scope, lineage, digest)
    cap = loaded.design_max_iterations()
    if iteration > cap:
        err(
            "design review round cap reached: round %d of %d (review.design.max_iterations). The round "
            "that reached the limit still gets its revision; only the re-review is refused."
            % (iteration, cap)
        )
        return ledger_mod.EXIT_BUDGET_EXHAUSTED
    spent = book.runtime_refusal()
    if spent:
        err("refusing to run the design review: %s" % spent)
        return ledger_mod.EXIT_BUDGET_EXHAUSTED
    context = loaded.context_settings()
    inline = context.get("inline_chars")
    inline_chars = inline if isinstance(inline, int) and not isinstance(inline, bool) else None
    budget_chars = len(plan_text) + len(request_text) + len(decisions)
    meta = review.write_design_snapshot(scope, scope.plan_path, request_path, plan_text, digest, decisions)
    reviewers = stage_runner.reviewers_for(cast, "design_review")
    settings = loaded.review_settings()
    max_findings = opt_mod.findings_cap(loaded.optimization_settings(), settings)
    timeout = config_mod.review_timeout(loaded).seconds
    blocks = {
        str(r.get("id")): instructions.review_block(instructions.for_seat(loaded, r, design=True))
        for r in reviewers
    }

    def prompt_for(reviewer: Dict[str, Any]) -> review.BuiltPrompt:
        return review.build_design_review_prompt(
            reviewer,
            scope,
            plan_text,
            request_text,
            "",
            max_findings,
            inline_chars,
            decisions,
            instructions=blocks.get(str(reviewer.get("id")), ""),
        )

    token = stage_runner.begin(
        scope,
        loaded,
        "design_review",
        {"iteration": iteration, "reviewers": [str(r.get("id")) for r in reviewers]},
        timeout,
    )
    options = review.FanoutOptions(
        parallel=bool(settings.get("parallel", True)),
        timeout=timeout,
        idle_timeout=config_mod.idle_timeout(loaded, MODE_REVIEW).seconds,
        max_findings=max_findings,
        prompt_for=prompt_for,
        budget_chars=budget_chars,
        inline_chars=inline_chars,
    )
    try:
        runs = stage_runner.run_reviewers(scope, _store(ctx), "design_review", reviewers, options)
    except review.ReviewError as exc:
        book.end(token, "failed", {"error": str(exc), "iteration": iteration, "reviewers": []})
        err(str(exc))
        return EXIT_REFUSED
    reviewed = any(run.status in ("ok", "partial") for run in runs)
    round_id = meta.get("round_id")
    data, stale = _consolidate(scope, reviewers, runs, iteration, lineage, round_id, reviewed)
    repeats = book.register_signature("design_review", review.findings_signature(data))
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    stage_runner.finish_reviews(
        scope,
        loaded,
        "design_review",
        runs,
        {
            "iteration": iteration,
            "round_id": round_id or "",
            "findings": (counts or {}).get("findings_total"),
            "identical_rounds": repeats,
        },
        token=token,
    )
    for run in runs:
        for warning in run.warnings:
            err("warning: reviewer %s: %s" % (run.reviewer.get("id"), warning))
    for reviewer_id in stale:
        err("note: %s has no report for this plan; its earlier report was ignored" % reviewer_id)
    if repeats > 1:
        err(
            "note: design round %d produced the same findings as the previous round -- the last revision "
            "changed nothing the reviewers can see." % iteration
        )
    ok, failed, partial = review.summarise_runs(runs)
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict)]
    if ctx.as_json:
        emit_json(
            {
                "ok": ok,
                "failed": failed,
                "partial": partial,
                "iteration": iteration,
                "max_iterations": cap,
                "reviewers": [run.to_dict() for run in runs],
                "findings": [f.get("id") for f in findings],
                "counts": counts,
            }
        )
    else:
        for run in runs:
            out(_reviewer_line(run))
        out("")
        line = "%d successful, %d failed" % (ok, failed)
        if partial:
            line += ", %d partial (change handed over as a file)" % partial
        out(line)
        out(
            "round %d of %d; findings: %s"
            % (iteration, cap, ", ".join(str(f.get("id")) for f in findings) or "none")
        )
        out("Consolidated: %s" % scope.relative(scope.consolidated_md_path))
        if findings:
            out("next: triage --design <ID> --status accepted|rejected|duplicate|needs-investigation")
    if ok == 0 and (failed or partial):
        return EXIT_FAILED
    return EXIT_OK


def triage_design(ctx: Context, ids: Sequence[str], status: str, note: Optional[str]) -> int:
    """``triage --design ID… --status S [--note T]``: the conductor's decision on design findings."""
    args = {"ids": list(ids), "status": status, "note": note}
    cast = cast_and_gate(ctx, "triage_design", args)
    if isinstance(cast, int):
        return cast
    scope = ctx.workspace.design_review()

    def change(data: Dict[str, Any]) -> Dict[str, Any]:
        for finding_id in ids:
            review.set_triage(data, finding_id, status, note or "")
        return data

    try:
        review.update_consolidation(scope, change)
    except review.ReviewError as exc:
        err(str(exc))
        return EXIT_REFUSED
    out("%s: %s%s" % (", ".join(ids), status, " (%s)" % note if note else ""))
    return EXIT_OK


def design_approve(ctx: Context, note: Any, env: Optional[Mapping[str, str]] = None) -> int:
    """``design approve --note "<human's words>"``: record the human's yes to the plan as it is.

    Every refusal is ``stage_gate``'s (the human-gate checks first). The
    record keeps the note verbatim, the host session, ``gate_basis``, and
    ``last_revision_reviewed``: False when the plan is the one revision after
    the last permitted round, which no panel saw. Its digest is pinned in the
    2.0 home, so an edit to it in ``state.json`` refuses the later stages.
    """
    cast = cast_and_gate(ctx, "design_approve", {"note": note}, env)
    if isinstance(cast, int):
        return cast
    workspace, loaded, store = ctx.workspace, ctx.loaded, _store(ctx)
    plan_text, digest = approval_mod.read_plan(workspace)
    data = _design_data(workspace)
    latest = approval_mod.design_round(workspace)
    round_id = approval_mod.reported_round(data)
    unreviewed = latest is not None and latest != round_id and latest == approval_mod.unreviewed_round(data)
    if unreviewed:
        round_id = latest
    elif latest != round_id:
        err(
            "not recording an approval: the latest design round has no report yet -- it is still "
            "running or did not finish. Wait for it, present its findings, and ask again."
        )
        return EXIT_REFUSED
    open_findings = [str(f.get("id")) for f in approval_mod.open_findings(data)]
    of_plan = approval_mod.findings_of_current_plan(workspace, plan_text)
    reviewed_this = of_plan is True
    of_current_plan = of_plan if open_findings else None
    try:
        entry = approval_mod.record(
            workspace,
            digest,
            open_findings,
            of_current_plan,
            round_id,
            questions_mod.asking(loaded),
            note=note,
            session=host.session_id(),
            last_revision_reviewed=reviewed_this,
        )
    except questions_mod.QuestionsOpen as exc:
        for line in questions_mod.approval_refusal_lines(exc.ids):
            err(line)
        return questions_mod.EXIT_QUESTIONS_PENDING
    except ValueError as exc:
        err(str(exc))
        return EXIT_REFUSED
    home_state.record_gate(store, workspace.workflow, approval_mod.STAGE, entry)
    plan_relative = workspace.relative(workspace.plan_path)
    if ctx.as_json:
        emit_json(dict(entry, workflow=workspace.workflow))
    else:
        out("approved %s (sha256 %s) for workflow %s" % (plan_relative, digest[:12], workspace.workflow))
    for line in approval_notes(reviewed_this, unreviewed, open_findings, of_current_plan):
        err(line)
    return EXIT_OK


def approval_notes(
    reviewed_this: bool, unreviewed: bool, open_findings: List[str], of_current_plan: Optional[bool]
) -> List[str]:
    """What ``design approve`` prints on stderr after recording, in this order (1.x ``_approval_notes``)."""
    notes: List[str] = []
    if not reviewed_this and not unreviewed:
        notes.append(
            "note: this revision came after the last permitted design round and no panel reviewed it "
            "(recorded with last_revision_reviewed: false) -- say so in the report"
        )
    if unreviewed:
        notes.append(
            "note: the latest design round ended with no reviewer's review, so this plan has no design "
            "findings at all; the approval goes ahead without one -- say so in the report"
        )
    if open_findings and of_current_plan is False:
        notes.append(
            "note: %d design finding(s) open from a review of an earlier revision of this plan: %s -- the "
            "revision may already address them; say so in the report"
            % (len(open_findings), ", ".join(open_findings))
        )
    elif open_findings:
        notes.append(
            "note: %d design finding(s) still open: %s -- approving over them is the human's call; name "
            "them in the report" % (len(open_findings), ", ".join(open_findings))
        )
    return notes


# --------------------------------------------------------------------------- detaching


#: The stages ``--detach`` hands to a stage worker: name -> (``stage_gate`` row, handler).
DETACHABLE: Dict[str, "tuple[str, Callable[[Context, bool], int]]"] = {
    "questions ask": ("questions_ask", questions_ask),
    "design": ("design", design),
    "design review": ("design_review", design_review),
}


def stage_run_record(ctx: Context, stage: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """The ``stage_run`` a detached stage's job carries (T2 plan, 4b)."""
    digests = home_state.workflow_digests(_store(ctx), ctx.workspace.workflow) or {}
    _, plan_sha = approval_mod.read_plan(ctx.workspace)
    return {
        "stage": stage,
        "args": dict(args),
        "cast_sha256": digests.get(cast_mod.FILE),
        "plan_sha256": plan_sha or None,
        "round": None,
        "batch": None,
    }


def detach_stage(ctx: Context, stage: str, args: Dict[str, Any]) -> int:
    """Start ``stage`` in a stage worker, once the foreground has let it run; print the job.

    The worker checks everything again before it claims the job: its argv
    against the job record, the cast's digest, ``stage_gate.check``, and that
    the plan is still the one this command saw.
    """
    record = {"stage_run": stage_run_record(ctx, stage, args)}
    argv = [
        WORKER_COMMAND,
        STAGE_FLAG,
        stage,
        "--prompt-file",
        jobs_mod.PROMPT_FILE,
        "--job-file",
        jobs_mod.JOB_FILE,
    ]
    prompt = json.dumps({"stage": stage, "args": dict(args)}, sort_keys=True)
    try:
        job = jobs_mod.start(ctx.workspace, stage.replace(" ", "-"), argv, prompt=prompt, record=record)
    except ValueError as exc:
        err(str(exc))
        return EXIT_REFUSED
    if job.get("status") == "failed":
        err("the stage worker could not be started: %s" % job.get("error"))
        return EXIT_FAILED
    if ctx.as_json:
        emit_json(job)
    else:
        out("started %s as job %s" % (stage, job.get("id")))
        out("next: jobs wait %s" % job.get("id"))
    return EXIT_OK
