"""The design half of the 2.0 pipeline: ``start``, the questions, the plan and its review.

1.x left the order of these stages to the orchestrator's reading of the skill:
it wrote the architect's prompt itself, chose ``--output .ai/plan.md``, ran
``review run --design`` when it judged a round was due, and approved when it
thought the user had said yes. Each step was a command anyone could run at any
time with any arguments. 2.0 makes each stage one command whose seat comes
from ``cast.json`` (``cast.load``), whose order is ``stage_gate.check``'s,
and whose prompt the CLI builds from what the workflow recorded:

- ``start`` resolves the cast once, freezes the global ``tests.commands``
  and the writing roles' instructions (``instructions.write_frozen``, T4),
  records their digests in the 2.0 home, keeps the request, and links the
  workflow to its task (``task.json``, T3);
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
  attributed and checked against live runs (T2 plan, 4c);
- ``design delegate`` approves in the human's place, at ``gates.level: C``
  only: the rules of the bar decide (``delegation``), and one run of the
  approver (``approver``) can still leave it to the human. These two are the
  only callers of ``approval.record`` (a static test checks it).

Every handler takes a :class:`Context` and returns the exit code. A handler
that launches a role holds the live-run marker while it runs
(``stage_runner``). ``--detach`` hands the same handler to a stage worker
(``stage_worker``) with the arguments it was given.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import (
    WORKER_COMMAND,
    approver,
    cast_judge,
    cast_points,
    casting,
    delegation,
    diffcheck,
    fix_check,
    home_state,
    host,
    instructions,
    interventions,
    peers,
    pipeline,
    project_start,
    protected,
    records,
    review,
    stage_gate,
    stage_runner,
    stop_kinds,
    units_merge,
    worktrees,
)
from . import acceptance as acceptance_mod
from . import approval as approval_mod
from . import cast as cast_mod
from . import config as config_mod
from . import fallback as fallback_mod
from . import jobs as jobs_mod
from . import ledger as ledger_mod
from . import optimization as opt_mod
from . import questions as questions_mod
from . import tasks as tasks_mod
from . import units as units_mod
from . import workflow as workflow_mod
from . import workspace as ws
from .config_policy import project_ignored, setting_warnings
from .config_trust import GLOBAL_ONLY_BLOCKS, GLOBAL_ONLY_KEYS, PARENT_BLOCKS
from .console import emit_json, err, out, plain
from .providers import MODE_PLAN, MODE_REVIEW
from .review_fanout import fenced
from .stage_context import Context, cast_and_checked, cast_and_gate, mirror_approval, redaction_refused
from .stage_context import refuse as _refuse
from .stage_context import store_of as _store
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

#: The output rules an ``unparsed`` retry repeats after ``fallback.FORMAT_REMINDER`` (T4).
QUESTIONER_RULE = QUESTIONER_TEMPLATE.split("## Your answer\n\n", 1)[1]
ARCHITECT_RULE = ARCHITECT_TEMPLATE.split("## The plan\n\n", 1)[1]


def plan_unreadable(result: Any) -> bool:
    """An architect reply no one can take for a plan: empty, or with no Markdown heading."""
    text = str(getattr(result, "stdout", "") or "")
    return not text.strip() or not any(line.startswith("#") for line in text.splitlines())


def questions_unreadable(result: Any) -> bool:
    """A questioner reply ``questions.parse`` finds a problem in."""
    return bool(questions_mod.parse(str(getattr(result, "stdout", "") or ""), "architect")[1])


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

#: The same for a plan whose design review ``review.design.enabled: false`` skipped: it has no findings.
UNREVIEWED_TEMPLATE = """
## The plan under revision

This plan had no design review. Give the whole revised plan, not a list of edits.

{plan}
"""


def _book(ctx: Context) -> ledger_mod.Ledger:
    return ledger_mod.Ledger(ctx.workspace, ledger_mod.budget_settings(ctx.loaded.data))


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


def task_kind(workspace: ws.Workspace, task: str) -> str:
    """``post-acceptance`` when another workflow of ``task`` here is accepted; ``initial`` otherwise."""
    for member in tasks_mod.members(workspace.root, workspace.container):
        if member.workflow != workspace.workflow and member.task == task and tasks_mod.is_accepted(member):
            return workflow_mod.TASK_POST_ACCEPTANCE
    return workflow_mod.TASK_INITIAL


def _request_text(request_arg: Optional[str], project: Optional[project_start.TaskStart]) -> Optional[str]:
    """The request to keep, built around the file for a Project's task; None when the file cannot be read."""
    given = None if request_arg is None else _read_input(request_arg, "request file")
    if given is None and request_arg is not None:
        return None
    return (given or "") if project is None else project_start.build_request(project, given)


def start(
    ctx: Context,
    request_arg: Optional[str],
    task_arg: Optional[str] = None,
    project: Optional[project_start.TaskStart] = None,
) -> int:
    """``start --request FILE|- [--task ID]``: resolve and write the cast, freeze the tests, keep the request.

    ``project`` is the Project's task ``project_start.prepare`` found; its
    claim is released when this fails, or raises.

    ``task.json`` links the workflow to its task (T3 plan, section 6): the
    ``--task`` given, or the workflow's own ``workflow:<id>``, with the
    commit HEAD names as ``base_sha`` -- where ``report metrics`` starts
    looking for the commit that carried the accepted change.
    """
    code: Optional[int] = None
    try:
        code = _start(ctx, request_arg, task_arg, project)
        return code
    finally:
        if project is not None and code != EXIT_OK:
            project_start.release(project)


def _start(
    ctx: Context,
    request_arg: Optional[str],
    task_arg: Optional[str],
    project: Optional[project_start.TaskStart],
) -> int:
    """:func:`start`, but for the release of a claim."""
    workspace, loaded, store = ctx.workspace, ctx.loaded, _store(ctx)
    try:
        if task_arg is None:
            task = workflow_mod.own_task(workspace.workflow)
        else:
            task = workflow_mod.parse_task(task_arg)
    except workflow_mod.WorkflowError as exc:
        err(str(exc))
        return EXIT_REFUSED
    text = _request_text(request_arg, project)
    if text is None:
        return EXIT_REFUSED
    refusal = stage_gate.start_refusal(workspace, loaded, store, text)
    if refusal:
        return _refuse(refusal)
    # Preflight (T4 plan, 2.5): a provider whose credential is refused is
    # unavailable before any seat is chosen, so diversity is the final seats'.
    probe = cast_mod.preflight_probe(loaded) if cast_mod.preflight_enabled(loaded) else cast_mod.Probe()
    for line in probe.warnings:
        err("warning: %s" % line)
    resolution = cast_mod.resolve(loaded, workspace.workflow, probe)
    refusal = stage_gate.start_refusal(workspace, loaded, store, text, resolution)
    if refusal:
        return _refuse(refusal)
    commands = loaded.tests_settings().commands
    cast = cast_points.propose(ctx, resolution.cast)
    try:
        if project is not None:
            project_start.claim(project)
        digests = cast_mod.write(workspace, cast, commands, store)
        # The writing roles' instructions, read once now (T4 plan, 1.7); the
        # tree is kept for audit only.
        start_tree = ws.write_tree_or_error(workspace.root, worktrees.excludes(workspace, [])).tree
        frozen_sha, notes = instructions.write_frozen(workspace, loaded, start_tree)
        home_state.record_instructions(store, workspace.workflow, frozen_sha)
    except (cast_mod.CastError, home_state.HomeStateError, project_start.ProjectError) as exc:
        err(str(exc))
        return EXIT_REFUSED
    for line in notes:
        err(line)
    ws.write_text(stage_gate.request_path(workspace), text)
    # A Project's task may have been accepted in another worktree, whose workflows are not here.
    kind = project.kind if project is not None else task_kind(workspace, task)
    link = workflow_mod.write_task(workspace.dir, task, kind, acceptance_mod.head_commit(workspace.root))
    workspace.record_event(
        "start",
        "ok",
        {"digests": digests, "warnings": list(resolution.warnings), "task": task},
    )
    replaced = fallback_mod.record_preflight(workspace, cast, resolution.replaced)
    for warning in resolution.warnings:
        err("warning: %s" % warning)
    for entry in project_ignored(loaded):
        if entry.key in GLOBAL_ONLY_KEYS + GLOBAL_ONLY_BLOCKS + PARENT_BLOCKS:
            err("warning: %s" % entry.line)
    settings = setting_warnings(loaded)
    for line in settings:
        err("warning: %s" % plain(line))
    refusals = cast_mod.bench_refusals(cast, loaded.gate_level())
    for line in refusals:
        err("note: %s" % line)
    allowlist = cast_mod.allowlist_line(loaded)
    skip = stage_gate.design_review_skip(workspace, workspace.read_state(), cast)
    if ctx.as_json:
        emit_json(
            {
                "workflow": workspace.workflow,
                "cast": workspace.relative(cast_mod.cast_path(workspace)),
                "digests": digests,
                "warnings": [*resolution.warnings, *settings],
                "seats": {stage: cast_mod.seats(cast, stage) for stage in cast_mod.stages_of(cast)},
                "task": link,
                "fallback_allow": cast_mod.fallback_allow(loaded),
                "replaced": replaced,
                "casting": casting.cost_section(cast),
                "design_review": {"skip": skip._asdict()},
                "bench_refused": refusals,
                **(project.payload() if project is not None else {}),
            }
        )
        return EXIT_OK
    out("started workflow %s" % workspace.workflow)
    if project is not None and project.follow_up:
        out("  a follow-up: give every later command of it `--workflow %s`" % workspace.workflow)
    out("  task: %s (%s)" % (task, link["kind"]))
    out("  cast: %s" % workspace.relative(cast_mod.cast_path(workspace)))
    for stage in cast_mod.stages_of(cast):
        labels = ", ".join(cast_mod.seat_label(seat) for seat in cast_mod.seats(cast, stage))
        out("  %-13s %s" % (stage, labels))
    for entry in replaced:
        out(
            "  preflight: %s %s on %s, not %s (%s)"
            % (
                entry["stage"],
                entry["seat"],
                entry["to"]["provider"],
                entry["from"]["provider"],
                entry["error"],
            )
        )
    for line in casting.cost_lines(casting.cost_section(cast)):
        out("  %s" % line)
    if skip.line:
        out("  %s" % plain(skip.line))
    out("  tests: %d frozen command(s)" % len(commands))
    out("  %s" % allowlist)
    out("next: questions ask")
    return EXIT_OK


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
    detail = {"provider": seat.get("provider")}
    token = stage_runner.begin(workspace, loaded, "questions", detail, timeout, cast=cast)
    ran = stage_runner.run_seat_falling_back(
        workspace,
        _store(ctx),
        "questions",
        seat,
        prompt,
        timeout,
        idle,
        cast=cast,
        allow=cast_mod.fallback_allow(loaded),
        unreadable=questions_unreadable,
        rule=QUESTIONER_RULE,
        job=ctx.job_id,
    )
    result = ran.result
    reply = result.stdout or ""
    parsed: List[Dict[str, Any]] = []
    problems: List[str] = []
    if result.ok:
        parsed, problems = questions_mod.parse(reply, "architect")
    stage_runner.finish(
        workspace,
        loaded,
        "questions",
        ran.seat,
        result,
        {"answered": bool(reply.strip()), "readable": result.ok and not problems, **ran.chain.fields()},
        token=token,
        earlier=ran.earlier,
        cast=cast,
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
    """``questions answer ID… (--option K | --text T | --delegate --text T)``: the human's answer, as given.

    The gate first, as every stage: a stopped workflow exits 10 whatever
    its arguments, then the arguments are checked. With ``--delegate`` the
    words are the human's leave to decide, not an answer: they go to the
    ``approvals.jsonl`` line alone.
    """
    cast = cast_and_gate(ctx, "questions_answer")
    if isinstance(cast, int):
        return cast
    kind = "delegated" if delegate else ("option" if option is not None else "text")
    given = [option is not None, text is not None and not delegate, bool(delegate)]
    if given.count(True) != 1:
        err("give exactly one of --option, --text or --delegate")
        return EXIT_REFUSED
    if delegate and text is None:
        err("--delegate needs --text: record the words the human left it to the architect with")
        return EXIT_REFUSED
    if len(ids) > 1 and not delegate:
        err("several ids take --delegate only: answer the others one at a time")
        return EXIT_REFUSED
    if text is not None and not text.strip():
        err("--text is empty: record the human's own words")
        return EXIT_REFUSED
    if delegate and text is not None and ("\n" in text or "\r" in text):
        err("--text must be one line: join the human's words with spaces")
        return EXIT_REFUSED
    refused = redaction_refused(text)
    if refused is not None:
        return refused
    workspace = ctx.workspace
    words = text if kind == "text" else None
    try:
        answered = questions_mod.answer(
            workspace, list(ids), kind, text=words or "", option=option or "", revise=revise
        )
    except questions_mod.QuestionError as exc:
        err(str(exc))
        return EXIT_REFUSED
    mirrored: Dict[str, Any] = {"ids": [str(i) for i in ids], "kind": kind, "revise": bool(revise)}
    if kind == "option":  # what the key stood for, apart from the human's word, which is the key
        mirrored["option_text"] = str(answered[0]["answer"]["text"])
    mirror_approval(ctx, "questions_answer", option if kind == "option" else text, answer=mirrored)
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


def architect_prompt(ctx: Context, cast: Mapping[str, Any]) -> str:
    """The architect's prompt body: the request, the decisions, the history, and a revision's inputs.

    A revision is a plan on disk with a design round over it: the plan goes
    in whole with the findings the conductor accepted, and those it set
    aside, so the architect answers the round instead of starting over. Under
    a recorded ``review.design.enabled: false`` no round is needed for one:
    the plan goes in alone.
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
    elif plan_text and casting.recorded_skip(cast) is not None:
        revision = UNREVIEWED_TEMPLATE.format(plan=fenced(plan_text, "markdown"))
    body = ARCHITECT_TEMPLATE.format(
        request=request or "Not recorded.",
        decisions=decisions or "None recorded.",
        history=_history(ctx.root),
        revision=revision,
    )
    return _instruction_block(ctx) + body


def instruction_texts(ctx: Context) -> Dict[str, str]:
    """Each writing role's instruction text, as ``start`` froze it (as it is now for an older workflow)."""
    recorded = home_state.instructions_digest(_store(ctx), ctx.workspace.workflow)
    return instructions.writing_texts(ctx.workspace, ctx.loaded, recorded)


def plan_checks(ctx: Context, plan_text: str) -> "tuple[diffcheck.ApprovedSet, List[instructions.Marker]]":
    """The plan's approved set (``diffcheck``, against the files as they are now) and its override markers."""
    found = diffcheck.approved_set(plan_text, units_mod.known_files(ctx.workspace.root))
    return found, instructions.markers(plan_text, instruction_texts(ctx))


def check_lines(found: diffcheck.ApprovedSet, marks: Sequence[instructions.Marker]) -> List[str]:
    """What ``design`` and ``design approve`` print about the set and the markers."""
    lines = ["warning: the plan's files: %s" % problem for problem in found.problems]
    return lines + instructions.marker_lines(marks)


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
    try:
        cast = cast_points.apply_point(ctx, cast, casting.PRE)
    except cast_judge.Interrupted as exc:
        err(str(exc))
        return EXIT_FAILED
    except cast_points.ERRORS as exc:
        err(str(exc))
        return EXIT_REFUSED
    spent = _spend(ctx, "architect")
    if spent is not None:
        return spent
    workspace, loaded = ctx.workspace, ctx.loaded
    seat = cast_mod.seats(cast, "design")[0]
    timeout, idle = _deadlines(ctx, MODE_PLAN)
    prompt = architect_prompt(ctx, cast)
    detail = {"provider": seat.get("provider")}
    token = stage_runner.begin(workspace, loaded, "design", detail, timeout, cast=cast)
    ran = stage_runner.run_seat_falling_back(
        workspace,
        _store(ctx),
        "design",
        seat,
        prompt,
        timeout,
        idle,
        cast=cast,
        allow=cast_mod.fallback_allow(loaded),
        unreadable=plan_unreadable,
        rule=ARCHITECT_RULE,
        job=ctx.job_id,
        history=True,
    )
    result = ran.result
    plan = result.stdout or ""
    answered = bool(result.ok and not plan_unreadable(result))
    if answered:
        ws.write_text(workspace.plan_path, plan)
    stage_runner.finish(
        workspace,
        loaded,
        "design",
        ran.seat,
        result,
        {
            "answered": answered,
            "wrote_plan": answered,
            "output": workspace.relative(workspace.plan_path),
            **ran.chain.fields(),
        },
        token=token,
        earlier=ran.earlier,
        cast=cast,
    )
    if not result.ok:
        err("the architect failed: %s" % ((result.stderr or "").strip() or "exit %s" % result.exit_code))
        return EXIT_FAILED
    if not answered:
        what = "printed nothing" if not plan.strip() else "printed no plan (no Markdown heading)"
        err("the architect %s; %s was left as it was" % (what, workspace.relative(workspace.plan_path)))
        return EXIT_FAILED
    try:
        cast = cast_points.apply_point(ctx, cast, casting.POST)
    except cast_judge.Interrupted as exc:
        err(str(exc))
        return EXIT_FAILED
    except cast_points.ERRORS as exc:
        # The plan is written and paid for: ``design approve`` applies the point it finds missing.
        err("warning: the cast was not changed to fit the plan: %s" % exc)
    plan_text, digest = approval_mod.read_plan(workspace)
    state = workspace.read_state()
    view = stage_gate.design_view(workspace, state, level=loaded.gate_level())
    final = stage_gate.design_final_pass(workspace, loaded, state, view)
    approved, marks = plan_checks(ctx, plan_text)
    skip = stage_gate.design_review_skip(workspace, state, cast, digest)
    if ctx.as_json:
        emit_json(
            {
                "plan": workspace.relative(workspace.plan_path),
                "sha256": digest,
                "final_pass": final.get("state"),
                "design_review": {"skip": skip._asdict()},
                "workflow": workspace.workflow,
                "approved_set": approved.to_dict(),
                "overrides_instruction": [mark.to_dict() for mark in marks],
            }
        )
    else:
        out("plan written: %s (sha256 %s)" % (workspace.relative(workspace.plan_path), digest[:12]))
    for line in check_lines(approved, marks):
        err(line)
    if final.get("state") == "done":
        err(
            "note: this is the one revision after the last permitted design round; it is not "
            "re-reviewed. Show it to the human and ask for approval."
        )
    elif not ctx.as_json:
        if skip.line:
            out(plain(skip.line))
        if skip.state == stage_gate.OWED:
            out("next: design review")
        else:
            out("next: show the human the plan, then design approve")
    return EXIT_OK


def _consolidate(
    scope: ws.Workspace,
    reviewers: Sequence[Dict[str, Any]],
    runs: Sequence[review.ReviewerRun],
    iteration: int,
    round_id: Optional[str],
    reviewed: bool,
) -> Tuple[Dict[str, Any], List[str]]:
    """The round's report, from the seats' reports, saved under its lock (1.x ``_consolidate_round``).

    Every seat of the cast runs every round (no ``--only``, no panel
    planning), so the round's own runs are the whole reviewer table: 1.x's
    merge with the previous table has nothing to keep. A round no seat
    reviewed publishes its id as ``unreviewed_round``, never as a completed
    one: approving over it would look clean. The lineage recorded is "",
    the one ``stage_gate.design_round`` counts the iteration with: the
    report lives in the workflow's own directory, so a branch switch does not
    start the count again.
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
            "",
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
    failed or was partial (the round may then run again on the same plan, in
    the same iteration); 3 at the round cap, over ``max_chars`` or with the
    runtime budget spent -- all ``stage_gate``'s, before the plan is frozen,
    so a refused round leaves the previous round's plan and triage as they
    were. The iteration recorded is the one the gate counted
    (``stage_gate.design_round``).
    """
    checked = cast_and_checked(ctx, "design_review")
    if isinstance(checked, int):
        return checked
    cast, planned = checked
    if detach:
        return detach_stage(ctx, "design review", {})
    # The round the gate counted and held to the cap and max_chars, not a
    # second read: the plan may have changed since, and that one was not checked.
    if not isinstance(planned, stage_gate.DesignRound):  # evaluate's design_review row returns one
        err("the gate returned no design round to run")
        return EXIT_REFUSED
    workspace, loaded = ctx.workspace, ctx.loaded
    scope = workspace.design_review().ensure()
    plan_text, request_text, digest = planned.plan_text, planned.request_text, planned.digest
    request_path, decisions, iteration = planned.request_path, planned.decisions, planned.iteration
    try:
        cast = cast_points.ask_design_review(ctx, cast)
        cast = cast_points.check_spend(ctx, cast, "design_review")
    except cast_points.ERRORS as exc:
        err(str(exc))
        return EXIT_REFUSED
    book = _book(ctx)
    book.clear_stalls()
    cap = loaded.design_max_iterations()
    context = loaded.context_settings()
    inline = context.get("inline_chars")
    inline_chars = inline if isinstance(inline, int) and not isinstance(inline, bool) else None
    budget_chars = len(plan_text) + len(request_text) + len(decisions)
    meta = review.write_design_snapshot(scope, scope.plan_path, request_path, plan_text, digest, decisions)
    reviewers = stage_runner.reviewers_for(cast, "design_review")
    settings = loaded.review_settings()
    max_findings = opt_mod.findings_cap(loaded.optimization_settings(), settings)
    timeout = config_mod.review_timeout(loaded).seconds
    blocks, notes = instructions.for_panel(loaded, reviewers, design=True)
    for line in notes:
        err(line)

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
        cast=cast,
    )
    fallbacks = fallback_mod.ReviewerFallbacks(
        workspace,
        cast,
        "design_review",
        cast_mod.fallback_allow(loaded),
        review.render_limits(max_findings),
        ctx.job_id,
    )
    options = review.FanoutOptions(
        parallel=bool(settings.get("parallel", True)),
        timeout=timeout,
        idle_timeout=config_mod.idle_timeout(loaded, MODE_REVIEW).seconds,
        max_findings=max_findings,
        prompt_for=prompt_for,
        budget_chars=budget_chars,
        inline_chars=inline_chars,
        on_failure=fallbacks,
    )
    try:
        runs = stage_runner.run_reviewers(scope, _store(ctx), "design_review", reviewers, options, cast=cast)
    except review.ReviewError as exc:
        book.end(token, "failed", {"error": str(exc), "iteration": iteration, "reviewers": []})
        err(str(exc))
        return EXIT_REFUSED
    reviewed = any(run.status in ("ok", "partial") for run in runs)
    round_id = meta.get("round_id")
    data, stale = _consolidate(scope, reviewers, runs, iteration, round_id, reviewed)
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
            # The plan's high-risk matches this round saw (``cast_points``' design gap).
            "high_risk": cast_points.high_risk(ctx, cast, casting.planned_paths(plan_text)),
            **fallbacks.fields(),
        },
        token=token,
        cast=cast,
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


def recheck_value(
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


def write_recheck(ctx: Context, value: Optional[Dict[str, Any]], settled: bool = False) -> None:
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


def _recheck_over_approval(ctx: Context) -> Optional[Dict[str, Any]]:
    """The re-check ``design approve`` writes again, read off the working tree now; None for none to write.

    For one still pending, and for one whose record is not the one the home
    pinned. A settled one stays as it is. What the run committed is read from
    the commit the pinned record holds; without one, the check is not whole.
    What a unit not merged yet changed is not in the working tree: it is read
    off the unit's trees (:func:`_unmerged_changes`).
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
    unmerged, trees, unread = _unmerged_changes(workspace)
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
    return recheck_value(approval, status, matched, trees, unchecked, head=head)


def _unmerged_changes(workspace: ws.Workspace) -> Tuple[List[str], List[Tuple[str, str]], List[str]]:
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


def _recheck_lines(value: Mapping[str, Any]) -> List[str]:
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


def _cast_meaning(cast: Dict[str, Any]) -> Dict[str, Any]:
    """What a yes to ``cast`` is a yes to. Left out: prices, spending, and the design review's gap for a
    round that will not come, which the approval itself writes."""
    unreviewed = (cast_points.NO_ROUND_LEFT, cast_points.APPROVED_UNREVIEWED)
    return {
        "shown": stage_gate.cast_shown(cast),
        "skipped": casting.skip_of(cast),
        "stages": {
            stage: [
                [seat.get(key) for key in ("name", "provider", "model", "options")]
                for seat in cast_mod.seats(cast, stage)
            ]
            for stage in cast_mod.stages_of(cast)
        },
        "status": cast.get("status"),
        "mandatory_est": cast.get("mandatory_est"),
        "cuts": [
            [cut.get(key) for key in ("action", "stage", "perspective")] for cut in cast.get("cuts") or []
        ],
        "gaps": [
            gap
            for gap in cast.get("gaps") or []
            if not (gap.get("stage") == "design_review" and gap.get("why") in unreviewed)
        ],
    }


def _another_cast(before: Dict[str, Any], after: Dict[str, Any]) -> bool:
    """Whether ``after`` is not the cast a yes to ``before`` covers."""
    return _cast_meaning(before) != _cast_meaning(after)


def _new_cast_text(cast: Dict[str, Any]) -> str:
    """What ``design approve`` says instead of recording a yes given over another cast."""
    lines = [
        "not recording an approval: the cast was fitted to this plan only now, and it is not the one the "
        "human was shown. Show them the plan and this cast, and run `design approve` again with their "
        "answer:"
    ]
    return "\n".join([*lines, *("  %s" % plain(line) for line in casting.shown_lines(cast))])


def design_approve(ctx: Context, note: Any, env: Optional[Mapping[str, str]] = None) -> int:
    """``design approve --note "<human's words>"``: record the human's yes to the plan as it is.

    Every refusal of the order is ``stage_gate``'s (the human-gate checks
    first), and so is the round the record names (``stage_gate
    .approval_round``). The record keeps the note verbatim, the host session,
    ``gate_basis``, ``last_revision_reviewed``: False when the plan is the
    one revision after the last permitted round, or the latest round ended
    with no reviewer's review -- no panel saw it either way -- and
    ``unreviewed_round``: the id of that round in the second case (None
    otherwise), as the report names it, so the pinned record says which.

    Its digest is pinned in the 2.0 home by ``approval.record``, under the
    state lock and before ``state.json`` is written, so an edit to it refuses
    the later stages. A write cut short leaves either the pin alone (the
    record was never written: the later stages refuse, and this command run
    again writes both) or, with a pin that could not be written, nothing at
    all (exit 2, nothing recorded).

    Over a delegated approval's re-check that was never settled, what the
    working tree holds now is checked, printed and recorded; the approval
    goes ahead whatever it finds, since the human decides.

    Under ``gates.level: A`` the yes covers the cast too: it is printed, and
    the record keeps its digest (``stage_gate.cast_shown``). When fitting the
    cast to a plan ``design`` did not write changes what the human was shown,
    nothing is recorded: the new cast is printed, exit 5, and the next
    ``design approve``, with nothing left to change, records their yes to it.

    With ``review.design.enabled: false`` recorded and no design round, only a
    plan whose review is skipped (``stage_gate.design_review_skip``, asked of
    the plan as judged again) is approved, and the record says so in
    ``design_review_skipped``. Where the review is owed the exit is 2 and
    ``next.json`` is written all the same: the next step is ``design review``.
    """
    cast = cast_and_gate(ctx, "design_approve", {"note": note}, env)
    if isinstance(cast, int):
        return cast
    peers.note_passed_over(_store(ctx), ctx.workspace)
    refused = redaction_refused(note)
    if refused is not None:
        return refused
    workspace, loaded, store = ctx.workspace, ctx.loaded, _store(ctx)
    with_cast = loaded.gate_level() == approval_mod.CAST_LEVEL
    asked_about = cast
    try:
        cast = cast_points.approve_point(ctx, cast)
    except cast_points.ERRORS as exc:
        err(str(exc))
        return EXIT_REFUSED
    plan_text, digest = approval_mod.read_plan(workspace)
    skip = stage_gate.approval_skip(workspace, workspace.read_state(), cast, digest)
    if skip is not None and skip.state != stage_gate.SKIPPED:
        return _review_first(ctx, skip)
    if with_cast and _another_cast(asked_about, cast):
        return _refuse(stage_gate.Refusal(approval_mod.EXIT_APPROVAL_REQUIRED, _new_cast_text(cast)))
    setting = casting.recorded_skip(cast) if skip is not None else None

    def still_so(held: Dict[str, Any]) -> None:
        if skip is not None and stage_gate.approval_skip(workspace, held, cast, digest) != skip:
            raise ValueError("not recording an approval: the answers or the design review changed meanwhile")

    data = _design_data(workspace)
    bound = stage_gate.approval_round(workspace, data)
    round_id, unreviewed = bound.round_id, bound.unreviewed
    open_findings = [str(f.get("id")) for f in approval_mod.open_findings(data)]

    def pin(entry: Dict[str, Any]) -> None:
        try:
            home_state.record_gate(store, workspace.workflow, approval_mod.STAGE, entry)
        except OSError as exc:
            raise home_state.HomeStateError(str(exc)) from exc

    def pin_holds(entry: Any) -> bool:
        return not home_state.gate_problem(store, workspace.workflow, approval_mod.STAGE, entry)

    recheck = _recheck_over_approval(ctx)
    of_plan = approval_mod.findings_of_current_plan(workspace, plan_text)
    reviewed_this = of_plan is True
    of_current_plan = of_plan if open_findings else None
    # Resolved once, now, against the files as they are: the run it checks never widens it (T4, 1.6).
    approved, marks = plan_checks(ctx, plan_text)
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
            # A round with no reviewer's review reviewed nothing, even of this plan.
            last_revision_reviewed=reviewed_this and not unreviewed,
            unreviewed_round=round_id if unreviewed else None,
            pin=pin,
            extra={
                "approved_set": approved.to_dict(),
                "overrides_instruction": [mark.to_dict() for mark in marks],
                **({approval_mod.CAST_SHOWN: stage_gate.cast_shown(cast)} if with_cast else {}),
                **({approval_mod.REVIEW_SKIPPED: setting} if setting is not None else {}),
            },
            pin_holds=pin_holds,
            still_so=still_so,
        )
    except questions_mod.QuestionsOpen as exc:
        for line in questions_mod.approval_refusal_lines(exc.ids):
            err(line)
        return questions_mod.EXIT_QUESTIONS_PENDING
    except ValueError as exc:
        err(str(exc))
        return EXIT_REFUSED
    except home_state.HomeStateError as exc:
        err("not recording an approval: its digest could not be pinned in the 2.0 home (%s)" % exc)
        return EXIT_REFUSED
    has_decisions = os.path.isfile(workspace.decisions_path)
    mirror_approval(
        ctx,
        "design_approve",
        note,
        plan_sha256=digest or None,
        decisions_sha256=home_state.file_sha256(workspace.decisions_path) if has_decisions else None,
        recheck=recheck,
        # Why the approver did not approve this plan, when it was asked to.
        fallback_reason=approval_mod.failed_text(
            approval_mod.failed_conditions(workspace.read_state(), digest)
        )
        or None,
    )
    if recheck is not None:
        for line in _recheck_lines(recheck):
            err(line)
        try:
            write_recheck(ctx, recheck, settled=True)
        except home_state.HomeStateError as exc:
            err("the approval is recorded, but its re-check could not be pinned in the 2.0 home (%s)" % exc)
            err("run `design approve` again")
            return EXIT_FAILED
    plan_relative = workspace.relative(workspace.plan_path)
    if ctx.as_json:
        emit_json(dict(entry, workflow=workspace.workflow, casting=casting.cost_section(cast)))
    else:
        out("approved %s (sha256 %s) for workflow %s" % (plan_relative, digest[:12], workspace.workflow))
        if with_cast:
            out("approved with it, the cast:")
            for line in casting.shown_lines(cast):
                out("  %s" % plain(line))
    skipped = plain(skip.line) if skip is not None else ""
    for line in approval_notes(reviewed_this, unreviewed, open_findings, of_current_plan, skipped):
        err(line)
    for line in check_lines(approved, marks):
        err(line)
    for line in casting.gap_lines(casting.cost_section(cast)):
        err("note: %s" % plain(line))
    return EXIT_OK


def _review_first(ctx: Context, skip: stage_gate.DesignSkip) -> int:
    """``design approve`` on a plan with no design round whose review is not skipped: exit 2."""
    if skip.state == stage_gate.OWED:
        # The step moved on: ``next`` and ``drive`` must not come back to this approval.
        interventions.note_step_moved(ctx)
        err(
            "not recording an approval: the design review is %s. Run `design review`, present its findings, "
            "and ask again." % plain(skip.reason)
        )
    else:
        err(
            "not recording an approval: the request was never judged, so whether the plan needs a design "
            "review cannot be told. Run `design`, or `design review`, and ask again."
        )
    return EXIT_REFUSED


def approval_notes(
    reviewed_this: bool,
    unreviewed: bool,
    open_findings: List[str],
    of_current_plan: Optional[bool],
    skipped: str = "",
) -> List[str]:
    """What ``design approve`` prints on stderr after recording, in this order (1.x ``_approval_notes``).

    ``skipped`` is the line of a design review the settings skipped, "" when there was none to skip."""
    notes: List[str] = []
    if skipped:
        notes.append(
            "note: %s; no panel reviewed this plan (recorded with last_revision_reviewed: false) -- say so "
            "in the report" % skipped
        )
    elif not reviewed_this and not unreviewed:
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


# --------------------------------------------------------------------------- delegating


class _NotAsJudged(Exception):
    """What the bar was computed on changed before the approval could be written; ``rows`` say what."""

    def __init__(self, rows: List[delegation.Condition]) -> None:
        super().__init__("; ".join("%s: %s" % (row.name, row.why) for row in rows))
        self.rows = rows


def _note_delegation(ctx: Context, plan_sha256: str, **fields: Any) -> bool:
    """Write ``fields`` into this plan's entry of ``state["delegation"]``; False when a launch was
    already recorded there and ``fields`` record another: the approver runs once on a plan."""
    workspace = ctx.workspace
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        attempt = approval_mod.attempt_of(state, plan_sha256)
        if fields.get("launched") and attempt.get("launched"):
            return False
        kept = state.get(approval_mod.ATTEMPTS)
        state[approval_mod.ATTEMPTS] = {
            **(kept if isinstance(kept, dict) else {}),
            plan_sha256: {"at": ws.utcnow(), "launched": False, **attempt, **fields},
        }
        workspace.write_state(state)
    return True


class _Judged(NamedTuple):
    """What the bar and the approver judge: the digests, and the texts of that very read."""

    #: By the name a change is reported under.
    digests: Dict[str, Any]
    request: str
    decisions: str
    plan: str
    #: The consolidated design report.
    report: Dict[str, Any]

    def texts(self) -> Tuple[str, str, str, str]:
        """What ``approver.ask`` is given."""
        findings = [f for f in self.report.get("findings") or [] if isinstance(f, dict)]
        return self.request, self.decisions, self.plan, "\n".join(_triaged_line(f) for f in findings)


def _judged_on(ctx: Context) -> _Judged:
    """Everything the bar and the approver judge, read once; ``ValueError`` when some of it cannot be."""
    workspace, state = ctx.workspace, ctx.workspace.read_state()
    plan, plan_sha256 = approval_mod.read_plan(workspace)
    if not plan:
        raise ValueError("there is no plan")
    request, report = delegation.request_text(workspace), delegation.design_report(workspace)
    decisions = questions_mod.decisions_text(state)
    written = ws.write_tree_or_error(workspace.root, worktrees.excludes(workspace, []))
    if not written.tree:
        raise ValueError("the working tree cannot be recorded: %s" % written.error)
    digests = {
        "the plan": plan_sha256,
        "the request": home_state.digest_of(request),
        "the decisions": home_state.digest_of(decisions),
        "the findings": home_state.digest_of(report),
        "the working tree": written.tree,
        "the cast": cast_mod.sha_of(cast_mod.load(workspace, _store(ctx))),
        "the approval": home_state.digest_of(state.get(approval_mod.STAGE)),
        "gates.level": ctx.loaded.gate_level(),
    }
    return _Judged(digests, request, decisions, plan, report)


def _still_as_judged(ctx: Context, before: Mapping[str, Any], held: Mapping[str, Any]) -> None:
    """:class:`_NotAsJudged` unless everything is as it was before the approver ran, and the rules
    still pass. Asked under the state lock, with the configuration read again.

    ``held`` is the state ``approval.record`` read and is about to write
    back. The lock is best effort and the rules take a while, so the file is
    read once more at the end, and what was written to it meanwhile is kept.
    """
    try:
        now = ctx._replace(loaded=config_mod.load(ctx.root, validate_result=False))
        after = _judged_on(now).digests
        moved = [name for name, value in before.items() if after.get(name) != value]
        if stage_gate.implement_recorded(now.workspace.read_state()):
            moved.append("the implementation")
        cast = cast_mod.load(now.workspace, _store(now))
    except (
        config_mod.ConfigError,
        cast_mod.CastError,
        home_state.HomeStateError,
        OSError,
        ValueError,
    ) as exc:
        raise _NotAsJudged([delegation.Condition("inputs", False, "cannot be read again: %s" % exc)]) from exc
    if moved:
        why = "changed while the approver ran: %s" % ", ".join(moved)
        raise _NotAsJudged([delegation.Condition("inputs", False, why)])
    failed = [row for row in delegation.bar(now, cast) if not row.ok]
    if failed:
        raise _NotAsJudged(failed)
    if now.workspace.read_state() != held:
        why = "state.json changed while the approval was being recorded"
        raise _NotAsJudged([delegation.Condition("inputs", False, why)])


def _triaged_line(finding: Dict[str, Any]) -> str:
    return "%s Status: %s." % (_finding_line(finding), finding.get("triage") or "needs-triage")


def _delegate_result(
    ctx: Context,
    plan_sha256: str,
    rows: Sequence[delegation.Condition],
    seat: Mapping[str, Any],
    run: Optional[stage_runner.JudgeRun] = None,
) -> int:
    """Print how ``design delegate`` ended: 0 with every row of ``rows`` passed, else 5 for the human."""
    failed = [row for row in rows if not row.ok]
    answer = run.answer if run is not None else None
    if ctx.as_json:
        emit_json(
            {
                "workflow": ctx.workspace.workflow,
                "plan_sha256": plan_sha256,
                "delegated": not failed,
                "conditions": [row._asdict() for row in rows],
                "answer": answer._asdict() if answer is not None else None,
                "approver": _approver_of(seat, run) if run is not None else None,
                "usage": dict(run.usage) if run is not None else {},
            }
        )
    if failed:
        err("the human must approve this design:")
        for row in failed:
            err("- %s: %s" % (row.name, plain(row.why)))
        return approval_mod.EXIT_APPROVAL_REQUIRED
    if not ctx.as_json and answer is not None:
        plan = ctx.workspace.relative(ctx.workspace.plan_path)
        out("the approver approved %s (sha256 %s)" % (plan, plan_sha256[:12]))
        out(plain(approval_mod.answer_line(answer._asdict())))
        if seat.get("same_as_architect"):
            err("note: the approver ran on the same model as the architect")
    return EXIT_OK


def _delegated_already(ctx: Context, entry: Mapping[str, Any]) -> int:
    """``design delegate`` over the delegated approval ``entry``, which is in force: exit 0."""
    digest = str(entry.get("sha256"))
    if ctx.as_json:
        emit_json(
            {
                "workflow": ctx.workspace.workflow,
                "plan_sha256": digest,
                "delegated": True,
                "conditions": entry.get("conditions"),
                "answer": entry.get("answer"),
                "approver": entry.get("approver"),
                "usage": {},
            }
        )
        return EXIT_OK
    plan = ctx.workspace.relative(ctx.workspace.plan_path)
    out("the approver already approved %s (sha256 %s)" % (plan, digest[:12]))
    out(plain(approval_mod.answer_line(entry.get("answer"))))
    return EXIT_OK


def _approver_of(seat: Mapping[str, Any], run: stage_runner.JudgeRun) -> Dict[str, Any]:
    model = seat.get("model")
    return {
        "provider": seat.get("provider"),
        "model": run.model or (dict(model) if isinstance(model, dict) else None),
        "session_id": run.session_id or None,
        "same_as_architect": seat.get("same_as_architect") is True,
    }


def design_delegate(ctx: Context, detach: bool = False) -> int:
    """``design delegate``: approve the plan in the human's place, or say why the human must (T8 plan, 3).

    Exit 0 when it is approved. Exit 5 whenever the human is to approve: a
    condition of the bar failed, the approver failed, was cut short or left
    it to the human, one already ran on this plan, what it judged changed
    meanwhile, or code was already written under the plan. Never exit 1: the
    way on from every one of them is ``design approve``.

    The rules come first (``delegation.bar``); when one fails nothing is
    launched and nothing charged. The attempt is written before the launch,
    so a run that was killed is not made again. Over a delegated approval
    already in force it says so and exits 0: no run, no new record. The digests and the rules are
    computed again under the state lock, in ``approval.record``'s
    ``still_so``: what raises there leaves neither a pin nor a record.
    """
    cast = cast_and_gate(ctx, "design_delegate")
    if isinstance(cast, int):
        return cast
    if detach:
        return detach_stage(ctx, "design delegate", {})
    workspace, loaded, store = ctx.workspace, ctx.loaded, _store(ctx)
    _, digest = approval_mod.read_plan(workspace)
    state = workspace.read_state()
    seat = cast_mod.approver_seat(cast)

    def to_human(
        rows: Sequence[delegation.Condition], run: Optional[stage_runner.JudgeRun] = None, **fields: Any
    ) -> int:
        noted = [row._asdict() for row in rows]
        _note_delegation(ctx, digest, conditions=noted, **fields)
        # A plan that moved meanwhile: the human is asked about the one there is now.
        now = approval_mod.read_plan(workspace)[1]
        if now and now != digest:
            if not approval_mod.attempt_of(workspace.read_state(), now).get("launched"):
                _note_delegation(ctx, now, conditions=noted)
        return _delegate_result(ctx, digest, rows, seat, run)

    if stage_gate.implement_recorded(state):
        why = "code was already written under this workflow's plan: only a human approves it from here"
        return to_human([delegation.Condition("implement", False, why)])

    entry = state.get(approval_mod.STAGE)
    if isinstance(entry, dict) and approval_mod.delegated(entry):
        asking, level = questions_mod.asking(loaded), loaded.gate_level()
        if approval_mod.current(workspace, True, asking, state, level=level)["state"] == "approved":
            return _delegated_already(ctx, entry)

    def ran_before() -> int:
        # The first answer stands as it was recorded.
        failed = approval_mod.failed_conditions(workspace.read_state(), digest)
        rows = [delegation.Condition(row["name"], False, row["why"]) for row in failed]
        again = delegation.Condition(delegation.APPROVER, False, "an approver already ran on this plan")
        return _delegate_result(ctx, digest, rows or [again], seat)

    if approval_mod.attempt_of(state, digest).get("launched"):
        return ran_before()
    skip = stage_gate.approval_skip(workspace, state, cast, digest)
    if skip is not None:  # the row lets one through only while no review is owed
        return to_human(delegation.bar(ctx, cast))
    try:
        judged: Optional[_Judged] = _judged_on(ctx)
        unread = ""
    except (cast_mod.CastError, home_state.HomeStateError, OSError, ValueError) as exc:
        judged, unread = None, str(exc)
    if judged is not None:
        digest = judged.digests["the plan"]  # what is asked, and recorded, is all of that one read
    rows = delegation.bar(ctx, cast)
    if judged is None:
        rows.append(delegation.Condition("inputs", False, "cannot be read: %s" % unread))
    elif not seat.get("provider"):
        why = "no approver: %s" % (seat.get("refused") or "the cast was written before there was one")
        rows.append(delegation.Condition(delegation.APPROVER, False, why))
    if judged is None or not all(row.ok for row in rows):
        return to_human(rows)
    digests, report = judged.digests, judged.report
    if not _note_delegation(ctx, digest, launched=True, conditions=[row._asdict() for row in rows]):
        return ran_before()
    run = approver.ask(ctx, cast, judged.texts(), digest)
    rows.append(delegation.approver_condition(run))
    answered = run.answer._asdict() if run.answer is not None else None
    who = _approver_of(seat, run)
    if not rows[-1].ok:
        return to_human(rows, run, answer=answered, approver=who)

    def still_so(held: Dict[str, Any]) -> None:
        _still_as_judged(ctx, digests, held)

    def pin(entry: Dict[str, Any]) -> None:
        try:
            home_state.record_gate(store, workspace.workflow, approval_mod.STAGE, entry)
        except OSError as exc:
            raise home_state.HomeStateError(str(exc)) from exc

    def pin_holds(entry: Any) -> bool:
        return not home_state.gate_problem(store, workspace.workflow, approval_mod.STAGE, entry)

    open_findings = [str(f.get("id")) for f in approval_mod.open_findings(report)]
    approved, marks = plan_checks(ctx, judged.plan)
    conditions = [row._asdict() for row in rows]
    try:
        approval_mod.record(
            workspace,
            digest,
            open_findings,
            True if open_findings else None,
            stage_gate.approval_round(workspace, report).round_id,
            questions_mod.asking(loaded),
            note=None,
            session=host.session_id(),
            pin=pin,
            extra={
                "approved_set": approved.to_dict(),
                "overrides_instruction": [mark.to_dict() for mark in marks],
            },
            delegation={"answer": answered, "conditions": conditions, "approver": who},
            pin_holds=pin_holds,
            still_so=still_so,
        )
    except _NotAsJudged as exc:
        passed = [row for row in rows if row.name not in {moved.name for moved in exc.rows}]
        return to_human([*passed, *exc.rows], run, answer=answered, approver=who)
    except (questions_mod.QuestionsOpen, home_state.HomeStateError, ValueError) as exc:
        why = "the approval could not be recorded: %s" % exc
        return to_human(
            [*rows, delegation.Condition("record", False, why)], run, answer=answered, approver=who
        )
    has_decisions = os.path.isfile(workspace.decisions_path)
    mirror_approval(
        ctx,
        "design_approve",
        None,
        by=approval_mod.BY_DELEGATED,
        confirmed_by=approval_mod.DELEGATED_CONFIRMED_BY,
        gate_basis=approval_mod.DELEGATED_GATE_BASIS,
        plan_sha256=digest,
        decisions_sha256=home_state.file_sha256(workspace.decisions_path) if has_decisions else None,
        approver=who,
        approver_answer=answered,
        conditions=conditions,
    )
    _note_delegation(ctx, digest, conditions=conditions, answer=answered, approver=who)
    return _delegate_result(ctx, digest, rows, seat, run)


# --------------------------------------------------------------------------- detaching


#: The handler of each ``stage_gate`` row that ``--detach`` can run.
_HANDLERS: Dict[str, Callable[[Context, bool], int]] = {
    "questions_ask": questions_ask,
    "design": design,
    "design_review": design_review,
    "design_delegate": design_delegate,
}

#: The stages of this module ``--detach`` hands to a stage worker: command
#: name -> (``stage_gate`` row, handler). Only the ``pipeline.DETACHED`` rows
#: this module handles; each stage module registers its own, and
#: ``stage_worker.detachable`` merges them -- and raises when a detached row
#: is left with no handler, which ``detach_stage`` reports before any job.
DETACHABLE: Dict[str, "tuple[str, Callable[[Context, bool], int]]"] = {
    command: (str(row.gate), _HANDLERS[str(row.gate)])
    for command, row in pipeline.DETACHED.items()
    if row.gate in _HANDLERS
}


def stage_run_record(
    ctx: Context, stage: str, args: Dict[str, Any], cast: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """The ``stage_run`` a detached stage's job carries (T2 plan, 4b).

    ``cast`` is the one the command loaded; read now when it is not given.
    One that no longer loads is recorded as None, which the worker refuses.
    """
    if cast is None:
        try:
            cast = cast_mod.load(ctx.workspace, _store(ctx))
        except cast_mod.CastError:
            pass
    _, plan_sha = approval_mod.read_plan(ctx.workspace)
    return {
        "stage": stage,
        "args": dict(args),
        "cast_sha256": cast_mod.sha_of(cast) if cast is not None else None,
        "plan_sha256": plan_sha or None,
        "round": None,
        "batch": None,
    }


def _waves(ctx: Context, args: Dict[str, Any]) -> int:
    """How many unit batches ``implement`` runs one after another: 1 in place or for one ``--unit``."""
    if args.get("unit"):
        return 1
    plan_text, _ = approval_mod.read_plan(ctx.workspace)
    settings = ctx.loaded.implementation_settings()
    checked = units_mod.check(plan_text, settings, units_mod.known_files(ctx.workspace.root))
    if not checked.units:
        return 1
    return max(len(units_mod.schedule(checked.units, settings.max_parallel)), 1)


def job_seconds(ctx: Context, stage: str, args: Dict[str, Any]) -> Optional[float]:
    """The deadline a detached ``stage`` job records as ``jobs.DEADLINE_KEY`` (``jobs.job_deadline``).

    Every run the stage may make one after another: per seat, its fallback
    chain (the seat and each allowed ``fallback[]`` entry) times
    ``pipeline.RUNS_PER_SEAT`` times one run's deadline
    (``pipeline.run_seconds``); times the reviewer
    seats of a review that is not parallel (``review.parallel: false``; the
    code review's counts the security seat it may still add), or
    the unit batches of an ``implement``; plus ``jobs.DEADLINE_SLACK_SECONDS``.
    ``test`` is every frozen command's deadline, and ``design delegate`` the
    approver's one run. ``design`` adds the casting
    judge's two runs (``cast_judge.seconds``), and ``fix`` the fix check it
    ends with (``fix_check.chain_seconds``), and so does a ``test`` that has a
    pending one to run first. None when it cannot be told: the job then takes
    ``jobs.job_deadline``'s bound from its stage.
    """
    slack = jobs_mod.DEADLINE_SLACK_SECONDS
    try:
        if stage == "test":
            from .stages_build import TEST_TIMEOUT  # lazy: stages_build imports this module

            commands = cast_mod.load_test_commands(ctx.workspace, _store(ctx))
            checking = 0.0
            if fix_check.pending(ctx.workspace) is not None:
                checking = fix_check.chain_seconds(ctx.loaded, cast_mod.load(ctx.workspace, _store(ctx)))
            return float(TEST_TIMEOUT) * max(len(commands), 1) + checking + slack
        row = pipeline.by_command(stage)
        if row.gate == "design_delegate":
            return float(approver.APPROVER_SECONDS) + slack
        if row.cast is None:
            return None
        cast = cast_mod.load(ctx.workspace, _store(ctx))
        allow = cast_mod.fallback_allow(ctx.loaded, cast_mod.kind_of(cast))
        seats = cast_mod.seats(cast, row.cast)
        if stage == "review" and casting.seat_of(cast, stage, casting.SECURITY_SEAT) is None:
            # The round may add it once it has read the real diff (``cast_points.add_required``).
            bench = cast_mod.bench_seat(cast, stage, casting.SECURITY_SEAT)
            seats = [*seats, bench] if bench.get("provider") else seats
        chains = [1 + len(fallback_mod.candidates(seat, allow)) for seat in seats] or [1]
        reviewing = row.cast in cast_mod.perspectives_of(cast)
        if reviewing and not ctx.loaded.review_settings().get("parallel", True):
            runs = sum(chains)
        else:
            runs = max(chains)
        if stage == "implement":
            runs *= _waves(ctx, args)
        one = pipeline.run_seconds(ctx.loaded, stage)
        if one is None:
            return None
        checking = fix_check.chain_seconds(ctx.loaded, cast) if stage == "fix" else 0.0
        if stage == "design":
            checking = cast_judge.seconds(cast)
        return one * pipeline.RUNS_PER_SEAT * runs + checking + slack
    except Exception:  # the bound is advice: a job without one takes jobs.job_deadline's
        return None


def detach_stage(ctx: Context, stage: str, args: Dict[str, Any]) -> int:
    """Start ``stage`` in a stage worker, once the foreground has let it run; print the job.

    The worker checks everything again before it claims the job: its argv
    against the job record, the cast's digest, ``stage_gate.check``, and that
    the plan is still the one this command saw. A stage the worker's
    registry does not hold (``stage_worker.detachable``) is refused here,
    before any job is started, not left to fail in the worker.
    """
    from . import stage_worker  # lazy: stage_worker imports this module

    try:
        registered = stage_worker.detachable()
    except RuntimeError as exc:
        err("not detaching %s: %s" % (stage, exc))
        return EXIT_REFUSED
    if stage not in registered:
        err("not detaching %s: it is not a stage a stage worker runs" % stage)
        return EXIT_REFUSED
    record: Dict[str, Any] = {"stage_run": stage_run_record(ctx, stage, args)}
    bound = job_seconds(ctx, stage, args)
    if bound is not None:
        record[jobs_mod.DEADLINE_KEY] = bound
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
    # The job id is made first, so the foreground's ``next.json`` can name it
    # once the job has started -- and only then (T3 plan, section 1).
    interventions.note_detached(ctx, "")
    try:
        job_stage = pipeline.by_command(stage).job
        job_id = jobs_mod.new_job_id(job_stage)
        job = jobs_mod.start(
            ctx.workspace,
            job_stage,
            argv,
            prompt=prompt,
            record=record,
            job_id=job_id,
        )
    except ValueError as exc:
        err(str(exc))
        return EXIT_REFUSED
    if job.get("status") == "failed":
        err("the stage worker could not be started: %s" % job.get("error"))
        return EXIT_FAILED
    interventions.note_detached(ctx, job_id)
    if ctx.as_json:
        emit_json(job)
    else:
        out("started %s as job %s" % (stage, job.get("id")))
        out("next: jobs wait %s" % job.get("id"))
    return EXIT_OK
