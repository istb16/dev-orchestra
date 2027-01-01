"""The code review half of the 2.0 pipeline: ``review``, its ``triage``, and ``accept``.

Their order is ``stage_gate``'s:

- ``review`` is refused unless the last test passed on the current tree
  (``review_tests.tested_status``), the previous round is fully triaged, and
  the round is within its cap and the runtime budget -- all ``stage_gate``'s,
  which hands this module the round it counted (``stage_gate.CodeRound``). The
  snapshot is then always taken afresh with ``tested=True``, so ``tested_tree``
  -- the tree ``acceptance`` compares the accepted tree with -- is kept
  whatever ``review.incremental_rounds`` says; a change over
  ``review.context.max_chars`` is refused with 3 once it is measured. The
  cast's review seats run through the fan-out (each launched as
  ``code_reviewer`` with its preamble) and the round is consolidated. The panel
  is exactly the cast's seats: no gate, no trim, no ``when``; the one seat left
  out is the ``tests`` perspective on a change that is documentation only, and
  the round's event records it.
- ``triage`` records the conductor's decision on a code finding, through the
  report's lock (``review.set_triage``): ``accepted`` needs a note, a
  pre-existing ``P`` note is no finding, and there is no ``deferred``.
- ``triage --confirm --note`` records the human's yes to that triage, which
  ``gates.level: A`` wants before each ``fix``: a human gate, pinned as the
  acceptance is.
- ``accept --note`` records the human's acceptance of the working tree
  (``acceptance.record``, with ``confirmed_by: human``, the note verbatim and
  the host session), its digest pinned in the 2.0 home under the state lock
  before ``state.json`` is written. It is a human gate, and is refused unless
  the code final pass and the trees allow it (``stage_gate.AcceptView``). A
  cast that lost review diversity is said on stderr.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from . import acceptance as acceptance_mod
from . import approval as approval_mod
from . import cast as cast_mod
from . import (
    cast_points,
    casting,
    delegated_history,
    diffcheck,
    fix_check,
    handoffs,
    home_state,
    host,
    instructions,
    peers,
    project_store,
    review,
    review_base,
    review_scope,
    stage_gate,
    stage_runner,
)
from . import config as config_mod
from . import context as context_mod
from . import fallback as fallback_mod
from . import ledger as ledger_mod
from . import optimization as opt_mod
from . import units as units_mod
from . import workspace as ws
from .console import emit_json, err, out, plain
from .providers import MODE_REVIEW
from .review_decisions import render_code_decisions
from .review_snapshot import CROSS_CHANGE
from .stage_context import (
    Context,
    cast_and_checked,
    cast_and_gate,
    mirror_approval,
    recast_refused,
    redaction_refused,
)
from .stage_context import store_of as _store
from .stage_detach import detach_stage, detachable

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = stage_gate.EXIT_REFUSED

#: The perspective a documentation-only change does not need (``optimization``'s ``test`` rule).
TESTS_PERSPECTIVE = "tests"

#: The note ``review`` prints when ``review.whole_change_recheck`` took the whole change.
RECHECK_NOTE = "note: snapshot scope: whole change (review.whole_change_recheck)"


def docs_only_reason(meta: Dict[str, Any]) -> str:
    """Why the ``tests`` seat sits this snapshot out, or "" when it runs.

    Only for a change every touched path of which is documentation
    (``optimization.is_doc``), read off the snapshot's ``changed_paths`` --
    the reviewed files, and the names renames came from and withheld files.
    A snapshot whose ``changed_paths`` names anything ``files`` does not (a
    rename, a withheld file) keeps the seat: what moved or was hidden may be
    code, and the seat is cheap beside a missed test.
    """
    files = [str(p) for p in meta.get("files") or []]
    changed = [str(p) for p in meta.get("changed_paths") or []]
    if not files or set(changed) != set(files):
        return ""
    needed, reason = opt_mod.rule_answer("test", "code", opt_mod.code_evidence(changed, files), {})
    return "" if needed else reason


def panel(cast: Dict[str, Any], meta: Dict[str, Any]) -> "tuple[List[Dict[str, Any]], List[Dict[str, Any]]]":
    """The round's reviewers -- every review seat of the cast -- and the ones left out, each with why."""
    reviewers = stage_runner.reviewers_for(cast, "review")
    reason = docs_only_reason(meta)
    running: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    seats = cast_mod.seats(cast, "review")
    for reviewer, seat in zip(reviewers, seats, strict=True):
        if reason and seat.get("name") == TESTS_PERSPECTIVE:
            skipped.append({"id": reviewer.get("id"), "skipped": "docs-only", "reason": reason})
            continue
        running.append(reviewer)
    return running, skipped


def _consolidate(
    workspace: ws.Workspace,
    runs: Sequence[review.ReviewerRun],
    reviewers: Sequence[Dict[str, Any]],
    iteration: int,
    lineage: str,
    round_id: Optional[str],
    blocking: Sequence[str],
) -> "tuple[Dict[str, Any], List[str]]":
    """The round's report from the seats that ran, saved under its lock.

    Every seat that runs runs every round on a fresh snapshot, so the round's
    own runs are the whole reviewer table: there is nothing of an earlier one
    to keep. A seat left out reads no report, so an old one is not rebuilt in.
    """
    ids = [str(r.get("id")) for r in reviewers]
    findings, stale = review.read_reports(workspace, ids, review.current_snapshot_stamp(workspace))
    run_dicts = [run.to_dict() for run in runs]

    def rebuilt(_previous: Dict[str, Any]) -> Dict[str, Any]:
        return review.build_consolidation(
            workspace, run_dicts, findings, iteration, lineage, completed_round=round_id, blocking=blocking
        )

    return review.update_consolidation(workspace, rebuilt) or {}, stale


def _reviewer_line(run: review.ReviewerRun) -> str:
    mark = "ok" if run.status == "ok" else ("PARTIAL" if run.status == "partial" else "FAILED")
    return "%-7s %-24s %-8s %-18s %s" % (
        mark,
        run.reviewer.get("id"),
        run.reviewer.get("provider"),
        run.model_display or "?",
        run.error or "%d finding(s)" % run.findings,
    )


class RoundInfo(NamedTuple):
    """Which round :func:`run_round` runs."""

    iteration: int
    lineage: str


class RoundResult(NamedTuple):
    """What came of a round: ``refused`` is the exit code of one that did not run, else None."""

    refused: Optional[int]
    runs: Sequence[review.ReviewerRun]
    data: Dict[str, Any]
    skipped: Sequence[Dict[str, Any]]


class _Handed(NamedTuple):
    """The frozen files a prompt may name, where its reviewers can read them."""

    snapshot: str
    scope: str


#: The directory of :func:`_hand_over`, or this with the first ``-N`` the commit has not taken.
HANDED_DIR = "dev-orchestra-review"


def _hand_over(workspace: ws.Workspace, root: str) -> _Handed:
    """Copy the frozen snapshot and callers scope into ``root``, the worktree of a commit.

    A reviewer run there may read nothing outside it. They go in a directory
    made here: ``mkdir`` takes no name the commit has, a link's included, so
    nothing is written through one.
    """
    number = 1
    while True:
        directory = os.path.join(root, HANDED_DIR if number == 1 else "%s-%d" % (HANDED_DIR, number))
        try:
            os.mkdir(directory)
            break
        except FileExistsError:
            number += 1
    copies: List[str] = []
    for source in (workspace.snapshot_path, workspace.scope_path):
        target = os.path.join(directory, os.path.basename(source))
        copies.append(target)
        if os.path.isfile(source):  # a cross-change round has no scope
            with open(source, "rb") as handle, open(target, "xb") as copy:
                copy.write(handle.read())
    return _Handed(*copies)


def _callers_scope(
    ctx: Context, meta: Dict[str, Any], left: Optional[int], delivery: str, handed: Optional[_Handed] = None
) -> Tuple[str, Dict[str, Any]]:
    """The callers scope block of the round, cut to ``left`` chars (None: no limit), and its record.

    The snapshot's ``review-scope.json`` is only read: what this round cut
    of it goes to the round's event (``review_scope.summary``). Handed over
    as a file, the scope is what the file holds, whatever is ``left``.
    A cross-change round has none: its inventory already names the contracts.
    ``handed`` is where the reviewers find it when they run in a worktree.
    """
    if meta.get("kind") == CROSS_CHANGE:
        return "", {}
    frozen = ws.read_json(ctx.workspace.scope_path, {})
    path = handed.scope if handed is not None else os.path.abspath(ctx.workspace.scope_path)
    if delivery == "file":
        given = review_scope.usable(frozen, meta)
        return review_scope.render(given, path), review_scope.summary(given)
    max_chars = int(ctx.loaded.scope_settings()["max_chars"])
    budget = max_chars if left is None else min(max_chars, left)
    adopted = review_scope.adopt(frozen, meta, budget, path, max_chars)
    text = review_scope.render(adopted)
    if handed is not None and "review-scope.json" in text and path not in text:
        # The block refers to the file by its name in the workflow, which is not in the worktree.
        text += "\nreview-scope.json is here, frozen for this review: %s" % path
    return text, review_scope.summary(adopted)


def _kept_snapshot(workspace: ws.Workspace) -> Callable[[], None]:
    """What puts the snapshot's files back as they are now: the next round narrows from the last one
    reviewed (``review_snapshot``), which an unreviewed one would hide."""
    kept: Dict[str, Optional[str]] = {}
    for path in (
        workspace.snapshot_path,
        workspace.full_snapshot_path,
        workspace.surrounding_path,
        workspace.scope_path,
        workspace.snapshot_meta_path,
    ):
        try:
            with open(path, "rb") as handle:
                kept[path] = handle.read().decode("utf-8")
        except FileNotFoundError:
            kept[path] = None

    def restore() -> None:
        for path, text in kept.items():
            try:
                if text is None:
                    ws.remove_file(path)
                else:
                    ws.write_text(path, text)
            except OSError as exc:
                err("warning: %s was not put back: %s" % (workspace.relative(path), exc))

    return restore


def review_round(ctx: Context, detach: bool = False) -> int:
    """``review [--detach]``: one code round over the tested tree, by the cast's review seats.

    Exit 0 when at least one seat came back with a review; 1 when every seat
    failed or was partial; 2 refused; 3 at the round cap, with the runtime
    budget spent (both ``stage_gate``'s) or over ``max_chars`` (measured on
    the snapshot, so after it is taken); 5 under ``gates.level: A`` when the
    cast, or what this command changed in it, is not the one approved.
    """
    checked = cast_and_checked(ctx, "review")
    if isinstance(checked, int):
        return checked
    cast, planned = checked
    if detach:
        return detach_stage(ctx, "review", {})
    if not isinstance(planned, stage_gate.CodeRound):  # evaluate's review row returns one
        err("the gate returned no code round to run")
        return EXIT_REFUSED
    workspace, loaded = ctx.workspace, ctx.loaded
    settings = loaded.review_settings()
    context_settings = dict(loaded.context_settings())
    scope_settings = loaded.scope_settings()
    ledger_mod.book_of(ctx.workspace, ctx.loaded).clear_stalls()
    restore: Optional[Callable[[], None]] = None
    if loaded.gate_level() == approval_mod.CAST_LEVEL:
        # Asked before the snapshot too: a refusal must not leave one that no round reviewed.
        try:
            cast = cast_points.check_spend(ctx, cast, "review")
        except cast_points.ERRORS as exc:
            err(str(exc))
            return EXIT_REFUSED
        refused = recast_refused(ctx, cast, "refusing to review")
        if refused is not None:
            return refused
        restore = _kept_snapshot(workspace)
    try:
        base = review_base.of_workflow(_store(ctx), workspace)
        meta = review.create_snapshot(
            workspace,
            None,
            exclude=settings.get("exclude"),
            incremental=planned.incremental,
            surrounding=context_mod.surrounding_mode(context_settings.get("surrounding")),
            watched=instructions.watched_paths(loaded),
            recheck=planned.recheck,
            tested=True,
            scope=review.ScopeRequest(
                int(scope_settings["max_chars"]),
                loaded.trusted_review_exclude(),
                scope_settings["exclude"] or (),
            ),
            start=base.commit,
            covers=base.covers,
        )
    except review.ReviewError as exc:
        err(str(exc))
        return EXIT_REFUSED
    if planned.recheck:
        err(RECHECK_NOTE)
    if base.covers:
        err("note: %s" % base.covers)
    hidden = review.nothing_shown_note(meta)
    if hidden:
        err("warning: %s" % hidden)
    try:
        cast = cast_points.check_spend(ctx, cast, "review")
        risky = cast_points.high_risk(ctx, cast, [str(path) for path in meta.get("changed_paths") or []])
        cast = cast_points.add_required(ctx, cast, risky)
    except cast_points.ERRORS as exc:
        err(str(exc))
        return EXIT_REFUSED
    refused = recast_refused(ctx, cast, "refusing to review")
    if refused is not None:
        # The seat the change needs is known only from the snapshot, so the one before it goes back.
        if restore:
            restore()
        return refused
    result = run_round(ctx, cast, meta, RoundInfo(planned.iteration, planned.lineage), high_risk=risky)
    if result.refused is not None:
        return result.refused
    return _print_round(ctx, result.runs, result.data, planned.iteration, planned.cap, result.skipped)


def run_round(
    ctx: Context,
    cast: Dict[str, Any],
    meta: Dict[str, Any],
    round_info: RoundInfo,
    root: Optional[str] = None,
    oversized: bool = False,
    high_risk: Optional[Sequence[str]] = None,
) -> RoundResult:
    """Run every review seat of ``cast`` over the snapshot ``meta`` describes, and consolidate.

    Everything between the snapshot and the round's output: the size limit,
    the panel, the prompts' shared blocks, the fan-out, the report and the
    round's event. ``root`` is where the reviewers run, the inert worktree of a
    range, which is given a copy of what the prompts name; None is the workspace's.
    ``oversized``: the change cannot be made smaller (one file of a range), so
    over ``max_chars`` it is handed over as a file, a partial review, and not refused.
    ``high_risk``: a task's changed paths that match a high-risk pattern, kept in
    the event for ``accept`` (``cast_points.review_gaps``); None for a range's.
    """
    workspace, loaded = ctx.workspace, ctx.loaded
    settings = loaded.review_settings()
    context_settings = dict(loaded.context_settings())
    book = ledger_mod.book_of(ctx.workspace, ctx.loaded)
    max_chars = int(context_settings.get("max_chars") or 0)
    inline_chars = int(context_settings.get("inline_chars") or 0)
    change_chars = review.snapshot_chars(workspace)
    large = oversized and review.over_context(change_chars, max_chars)
    if large:
        inline_chars = min(inline_chars, max_chars) if inline_chars > 0 else max_chars
    delivery = review.delivery_of(change_chars, inline_chars)
    adoption = context_mod.adopt(
        workspace,
        meta,
        context_settings.get("surrounding"),
        context_settings.get("surrounding_chars"),
        change_chars,
        max_chars,
        inline_chars,
        delivery,
    )
    budget_chars = change_chars + adoption.context_chars
    if review.over_context(budget_chars, max_chars) and not large:
        for line in review.over_budget_note(budget_chars, max_chars):
            err(line)
        return RoundResult(ledger_mod.EXIT_BUDGET_EXHAUSTED, (), {}, ())
    left = max(max_chars - budget_chars, 0) if max_chars > 0 else None
    handed: Optional[_Handed] = None
    if root is not None:
        try:
            handed = _hand_over(workspace, root)
        except OSError as exc:
            err("the frozen change could not be copied for the reviewers: %s" % exc)
            return RoundResult(EXIT_REFUSED, (), {}, ())
    scope, callers_scope = _callers_scope(ctx, meta, left, delivery, handed)
    reviewers, skipped = panel(cast, meta)
    iteration, lineage = round_info
    max_findings = opt_mod.findings_cap(settings)
    timeout = config_mod.review_timeout(loaded).seconds
    blocks, notes = instructions.for_panel(loaded, reviewers, design=False)
    for line in notes:
        err(line)

    def instructions_for(reviewer: Dict[str, Any]) -> str:
        return blocks.get(str(reviewer.get("id")), "")

    token = stage_runner.begin(
        workspace,
        loaded,
        "review",
        {"iteration": iteration, "reviewers": [str(r.get("id")) for r in reviewers]},
        timeout,
        cast=cast,
    )
    # A withheld file is in the change, so it seats its reviewer, but no reviewer got its diff.
    withheld = {
        str(entry[key])
        for entry in meta.get("withheld") or []
        for key in ("path", "previous")
        if entry.get(key)
    }
    fallbacks = fallback_mod.ReviewerFallbacks(
        workspace,
        cast,
        "review",
        cast_mod.fallback_allow(loaded, cast_mod.kind_of(cast)),
        review.render_limits(max_findings),
        ctx.job_id,
    )
    options = review.FanoutOptions(
        parallel=bool(settings.get("parallel", True)),
        timeout=timeout,
        idle_timeout=config_mod.idle_timeout(loaded, MODE_REVIEW).seconds,
        max_findings=max_findings,
        budget_chars=budget_chars,
        inline_chars=inline_chars,
        surrounding=adoption,
        instructions_for=instructions_for,
        # Once per round: every seat is handed the same premises.
        decisions=render_code_decisions(workspace, lineage, meta),
        on_failure=fallbacks,
        scope=scope,
        root=root,
        snapshot_file=handed.snapshot if handed is not None else "",
    )
    try:
        runs = stage_runner.run_reviewers(workspace, _store(ctx), "review", reviewers, options, cast=cast)
    except review.ReviewError as exc:
        book.end(token, "failed", {"error": str(exc), "iteration": iteration, "reviewers": []})
        err(str(exc))
        return RoundResult(EXIT_REFUSED, (), {}, ())
    round_id = meta.get("round_id")
    data, stale = _consolidate(
        workspace, runs, reviewers, iteration, lineage, round_id, loaded.blocking_severities()
    )
    signature = review.findings_signature(data)
    # With review.whole_change_recheck on, a clean whole-change round after a
    # clean fix-only one is the loop closing, not a fix that changed nothing.
    closing = loaded.whole_change_recheck() and signature == review.NO_FINDINGS_SIGNATURE
    repeats = book.register_signature("review", signature, repeatable=not closing)
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    stage_runner.finish_reviews(
        workspace,
        loaded,
        "review",
        runs,
        {
            "iteration": iteration,
            "round_id": round_id or "",
            "findings": (counts or {}).get("findings_total"),
            "identical_rounds": repeats,
            "skipped": skipped,
            "tested_tree": meta.get("tested_tree"),
            "scope": meta.get("scope"),
            "seats": stage_gate.review_seats(cast),
            "callers_scope": callers_scope,
            **(
                {}
                if high_risk is None
                else {
                    "high_risk": list(high_risk),
                    "high_risk_withheld": [path for path in high_risk if path in withheld],
                }
            ),
            **fallbacks.fields(),
        },
        token=token,
        cast=cast,
    )
    for run in runs:
        for warning in run.warnings:
            err("warning: reviewer %s: %s" % (run.reviewer.get("id"), warning))
    for entry in skipped:
        err("note: %s sat this round out (%s): %s" % (entry["id"], entry["skipped"], entry["reason"]))
    for reviewer_id in stale:
        err("note: %s has no report for this snapshot; its earlier report was ignored" % reviewer_id)
    if repeats > 1:
        err(
            "note: round %d produced the same findings as the previous round -- the last fix changed "
            "nothing that the reviewers can see." % iteration
        )
    return RoundResult(None, runs, data, skipped)


def _print_round(
    ctx: Context,
    runs: Sequence[review.ReviewerRun],
    data: Dict[str, Any],
    iteration: int,
    cap: int,
    skipped: Sequence[Dict[str, Any]],
) -> int:
    ok, failed, partial = review.summarise_runs(runs)
    findings = [f for f in data.get("findings") or [] if isinstance(f, dict)]
    workspace = ctx.workspace
    if ctx.as_json:
        emit_json(
            {
                "ok": ok,
                "failed": failed,
                "partial": partial,
                "iteration": iteration,
                "max_iterations": cap,
                "reviewers": [run.to_dict() for run in runs],
                "skipped": list(skipped),
                "findings": [f.get("id") for f in findings],
                "counts": data.get("counts"),
                "workflow": workspace.workflow,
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
        out("Consolidated: %s" % workspace.relative(workspace.consolidated_md_path))
        if findings:
            out("next: triage <ID> --status accepted|rejected|duplicate|needs-investigation [--note T]")
    if ok == 0 and (failed or partial):
        return EXIT_FAILED
    return EXIT_OK


def triage(
    ctx: Context,
    ids: Sequence[str],
    status: str,
    note: Optional[str],
    scope: Sequence[str] = (),
    not_: Sequence[str] = (),
) -> int:
    """``triage ID… --status S [--note T | --note-file F] [--scope P]… [--not T]…``: code findings.

    The note is kept as given, a lossless string with its sha256; ``scope``
    (normalised) is what the fix may change for these findings, ``not_``
    what it must not -- both for ``accepted`` only (``stage_gate``). A note
    or a ``--not`` text ``ws.redact`` would change, or a pattern that is not
    repository-relative, is refused (2); a broad pattern is a warning. Only
    an ``accepted`` decision records the fix's fields (``set_triage``).
    """
    args = {"ids": list(ids), "status": status, "note": note, "scope": list(scope), "not": list(not_)}
    cast = cast_and_gate(ctx, "triage", args)
    if isinstance(cast, int):
        return cast
    # The ``--not`` texts are human words kept verbatim, and sent to the fixer,
    # as the note is: refused alike when ``ws.redact`` would mask any of them.
    for text in (note, *not_):
        refused = redaction_refused(text)
        if refused is not None:
            return refused
    bad = [pattern for pattern in scope if not units_mod.safe_path(pattern)]
    if bad:
        err("--scope must be a repository-relative path, dir/ or glob: %s" % ", ".join(bad))
        return EXIT_REFUSED
    patterns = [units_mod.normalise(pattern) for pattern in scope]
    if patterns:
        known = units_mod.known_files(ctx.workspace.root)
        for pattern in patterns:
            problem = diffcheck.broad_problem(pattern, known)
            if problem:
                err("warning: --scope %s" % problem)

    # Only an accepted finding carries the fix's fields (its note's sha256, scope
    # and do-not list, possibly empty); any other decision drops them.
    fix_scope: Optional[List[str]] = patterns if status == "accepted" else None
    fix_not: Optional[List[str]] = list(not_) if status == "accepted" else None

    def change(data: Dict[str, Any]) -> Dict[str, Any]:
        for finding_id in ids:
            review.set_triage(data, finding_id, status, note or "", fix_scope, fix_not)
        return data

    try:
        review.update_consolidation(ctx.workspace, change)
    except review.ReviewError as exc:
        err(str(exc))
        return EXIT_REFUSED
    if ctx.as_json:
        emit_json({"workflow": ctx.workspace.workflow, "ids": list(ids), "status": status, "note": note})
    else:
        out("%s: %s%s" % (", ".join(ids), status, " (%s)" % note if note else ""))
    return EXIT_OK


def triage_confirm(ctx: Context, note: Any) -> int:
    """``triage --confirm --note "<human's words>"``: record the human's yes to the triage before a fix.

    A human gate of ``gates.level: A``, every refusal of it ``stage_gate``'s.
    The record is of this round and its accepted findings, with what the fix
    is told of each (``stage_gate.confirmed_triage``), so a triage changed
    afterwards needs another. Its digest is pinned in the 2.0 home under the
    state lock, before ``state.json`` is written, as ``design approve`` pins
    the approval: a write cut short is repaired by running this again.
    """
    checked = cast_and_checked(ctx, "triage_confirm", {"note": note})
    if isinstance(checked, int):
        return checked
    refused = redaction_refused(note)
    if refused is not None:
        return refused
    workspace, store = ctx.workspace, _store(ctx)
    confirmed = stage_gate.confirmed_triage(stage_gate.code_report(workspace))
    said = {**confirmed, "confirmed_by": approval_mod.CONFIRMED_BY, "note": note}
    entry = {
        **said,
        "confirmed_at": ws.utcnow(),
        "session_id": host.session_id(),
        "gate_basis": approval_mod.GATE_BASIS,
    }
    try:
        with ws.file_lock(workspace.state_path):
            state = workspace.read_state()
            home_state.record_gate(store, workspace.workflow, stage_gate.TRIAGE_CONFIRMATION, entry)
            state[stage_gate.TRIAGE_CONFIRMATION] = entry
            ws.append_event(state, ws.new_event(stage_gate.TRIAGE_CONFIRMATION, "confirmed", said))
            workspace.write_state(state)
    except OSError as exc:
        err("not recording the confirmation: it could not be written and pinned in the 2.0 home (%s)" % exc)
        return EXIT_REFUSED
    mirror_approval(ctx, "triage_confirm", note)
    if ctx.as_json:
        emit_json(dict(entry, workflow=workspace.workflow))
    else:
        out("confirmed the triage of %s for workflow %s" % (", ".join(entry["findings"]), workspace.workflow))
        out("next: fix")
    return EXIT_OK


#: Records the acceptance (the entry of ``state.json``) for a Project's task too; what it adds to the
#: output, as JSON keys and as lines.
TaskRecord = Callable[[Dict[str, Any]], Tuple[Dict[str, Any], List[str]]]


def accept(ctx: Context, note: Any, task: Optional[TaskRecord] = None) -> int:
    """``accept --note "<human's words>"``: record the human's acceptance of the working tree.

    ``task`` is ``task accept``'s second record (``project_accept``), made
    once this one is there. Without it, the own workflow of a Project's task
    is refused: its task would stay unaccepted.

    Every refusal is ``stage_gate``'s (the human-gate checks first), and so
    are the tree and the two relations recorded (``stage_gate.AcceptView``).
    The record's digest is pinned in the 2.0 home by ``acceptance.record``'s
    ``pin``, under the state lock and before ``state.json`` is written, as
    ``design approve`` pins the approval.
    """
    own = project_store.own_task(ctx.workspace, ctx.store) if task is None else None
    if own is not None:
        err("workflow %s is the task %s.%s of a Project: use `task accept`" % (ctx.workspace.workflow, *own))
        return EXIT_REFUSED
    checked = cast_and_checked(ctx, "accept", {"note": note})
    if isinstance(checked, int):
        return checked
    cast, view = checked
    if not isinstance(view, stage_gate.AcceptView):  # evaluate's accept row returns one
        err("the gate returned nothing to accept")
        return EXIT_REFUSED
    peers.note_passed_over(_store(ctx), ctx.workspace)  # once for ``task accept`` too
    refused = redaction_refused(note)
    if refused is not None:
        return refused
    workspace, store = ctx.workspace, _store(ctx)
    cast, unstored = cast_points.review_gaps(ctx, cast, view.reviewed)
    if unstored:
        err("warning: the review gaps could not be stored, so status will not show them: %s" % unstored)

    pin, _ = home_state.gate_pin(store, workspace.workflow, acceptance_mod.STAGE)

    try:
        entry, previous = acceptance_mod.record(
            workspace,
            view.tree,
            ws.head_commit(workspace.root),
            note,
            view.reviewed,
            view.tested,
            confirmed_by="human",
            session=host.session_id(),
            pin=pin,
        )
    except acceptance_mod.AcceptanceError as exc:
        err(str(exc))
        return EXIT_REFUSED
    except home_state.HomeStateError as exc:
        err("not recording an acceptance: its digest could not be pinned in the 2.0 home (%s)" % exc)
        return EXIT_REFUSED
    mirror_approval(ctx, "accept", note, tree=view.tree)
    extra: Dict[str, Any] = {}
    lines: List[str] = []
    if task is not None:
        try:
            extra, lines = task(entry)
        except (project_store.ProjectError, home_state.HomeStateError, OSError) as exc:
            err("the workflow's acceptance is recorded, but not the task's: %s" % exc)
            err("run `task accept` again with the same words: it completes the record")
            return EXIT_REFUSED
    skip = stage_gate.design_review_skip(workspace, workspace.read_state(), cast)
    _print_acceptance(ctx, cast, view, entry, previous, skip, extra, lines)
    _accept_notes(ctx, cast, view, skip)
    return EXIT_OK


def _print_acceptance(
    ctx: Context,
    cast: Dict[str, Any],
    view: stage_gate.AcceptView,
    entry: Dict[str, Any],
    previous: Optional[Dict[str, Any]],
    skip: stage_gate.DesignSkip,
    extra: Dict[str, Any],
    lines: Sequence[str],
) -> None:
    """What ``accept`` recorded; ``extra`` and ``lines`` are what a ``task`` record adds to it."""
    workspace = ctx.workspace
    # What was replaced, then the two relations.
    replaced = (
        {"tree": previous.get("tree"), "accepted_at": previous.get("accepted_at")} if previous else None
    )
    delegated = delegated_history.of_task(workspace, _store(ctx))
    if ctx.as_json:
        emit_json(
            dict(
                entry,
                workflow=workspace.workflow,
                replaced=replaced,
                delegated_approvals=delegated,
                casting=casting.cost_section(cast),
                design_review={"skip": skip._asdict()},
                **extra,
            )
        )
    else:
        out("accepted tree %s for workflow %s" % (view.tree[:12], workspace.workflow))
        if replaced:
            out(
                "replaces the acceptance of tree %s at %s"
                % (str(replaced["tree"] or "")[:12], replaced["accepted_at"] or "an unrecorded time")
            )
        out(
            "Reviewed: %s"
            % acceptance_mod.relation_text(
                view.reviewed, acceptance_mod.REVIEWED_SUBJECT, acceptance_mod.REVIEWED_UNKNOWN
            )
        )
        out(
            "Tested: %s"
            % acceptance_mod.relation_text(
                view.tested, acceptance_mod.TESTED_SUBJECT, acceptance_mod.TESTED_UNKNOWN
            )
        )
        for line in delegated_history.lines_of(delegated):
            out(line)
        for line in casting.cost_lines(casting.cost_section(cast)):
            out(line)
        for line in lines:
            out(line)


def _accept_notes(
    ctx: Context, cast: Dict[str, Any], view: stage_gate.AcceptView, skip: stage_gate.DesignSkip
) -> None:
    """What the report must say of an acceptance: what was not reviewed, not shown or not checked."""
    workspace = ctx.workspace
    for line in casting.gap_lines(casting.cost_section(cast)):
        err("warning: %s" % plain(line))
    # The approval's own record too: an answer revised after the code was written makes the review owed.
    # A round may have been run since, and then the plan was reviewed.
    state = workspace.read_state()
    setting = approval_mod.review_skipped(state)
    unreviewed = not stage_gate.design_reviewed(state)
    if unreviewed and (skip.state == stage_gate.SKIPPED or setting is not None):
        why = skip.line if skip.state == stage_gate.SKIPPED else stage_gate.skipped(setting or {}).line
        err("note: %s; no panel reviewed the plan -- say so in the report" % plain(why))
        for match in casting.rule_matches(cast, casting.DIFF, casting.HIGH_RISK):
            path = plain(str(match.get("match")))
            err("warning: the change turned out dangerous (%s), and its design had no review" % path)
    meta = workspace.read_snapshot_meta()  # the reviewed one: the gate compared it with the report
    if meta.get("covers"):
        err("note: %s" % meta["covers"])
    hidden = review.nothing_shown_note(meta)
    if hidden:
        err("warning: %s -- say so in the report" % hidden)
    if view.final_pass == "done":
        err("note: the last fix was re-tested, not re-reviewed -- say so in the report")
    for line in cast_mod.diversity_notes(cast, workspace):
        err("warning: %s" % line)
    for line in handoffs.event_notes(workspace.read_state()):
        err("note: %s" % line)
    if fix_check.tree_matches(workspace) is False:
        err("note: %s" % fix_check.ANOTHER_TREE)


# --------------------------------------------------------------------------- detaching

#: The handler of each ``stage_gate`` row of this module that ``--detach`` can run.
DETACHABLE = detachable({"review": review_round})
