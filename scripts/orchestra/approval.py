"""The user's approval of the plan, and whether the current plan still has it.

``implement`` refuses a plan nobody approved. SKILL.md tells the orchestrator
to ask before implementing, but prose can be skipped; this is the part that
cannot. An approval is always required; ``gates.level`` alone says who may
give it. A delegated entry (``by: delegated``) says so in its own fields and
has no ``note``, so an approver's text is never quoted as the human's words;
it holds only while the level is C (``level-changed`` below).

A record is attribution, not proof. It keeps the human's note verbatim, the
host session it was given in, and ``gate_basis``: what the CLI could check
(that a note was given, and that no role run was live when it was). A host
that runs the command without the human's words defeats it; that residual
risk is stated in the skill and in T2's plan (section 4c).
The approval is recorded by ``design approve`` only, under its own key in
``state.json`` -- ``state record`` can write any event, so an event alone would
be an approval anyone could fake by accident.

An approval is of one plan as it was reviewed: the sha256 of the plan text and
the design review round it was given over -- the last one with a report, whose
findings the user was shown. A revised plan, or a design review started
afterwards, needs approving again. Under ``gates.level: A`` it is of the cast
shown with the plan too, and a cast changed afterwards needs it again.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Callable, Dict, List, Mapping, Optional

from . import questions as questions_mod
from . import workspace as ws

#: The state key the approval is kept under, and the stage of its run-log event.
STAGE = "design_approval"

#: ``run implementer`` refused: the plan is not approved. Not 3: that one means
#: a budget is spent and the orchestrator is told to report and stop, where
#: this one means ask the user.
EXIT_APPROVAL_REQUIRED = 5

#: States in which ``run implementer`` is refused.
REFUSED = ("pending", "stale", "implemented-unapproved")

#: Who a human gate's record says confirmed it.
CONFIRMED_BY = "human"

#: What the CLI checked before a human gate was recorded (T2 plan, 4c).
GATE_BASIS = "attribution; live-run marker"

#: Who approved a plan, in an entry's ``by`` (T8). An entry without one is the human's.
BY_HUMAN = "human"
BY_DELEGATED = "delegated"

#: The ``confirmed_by`` and ``gate_basis`` of a delegated entry.
DELEGATED_CONFIRMED_BY = "approver"
DELEGATED_GATE_BASIS = "rules and approver"

#: The ``gates.level`` a delegated approval holds under.
DELEGATING_LEVEL = "C"

#: The ``gates.level`` at which the human's yes to the plan covers the cast shown with it.
CAST_LEVEL = "A"

#: The entry's digest of that cast (``stage_gate.cast_shown``), recorded under :data:`CAST_LEVEL` only.
CAST_SHOWN = "cast_shown"

#: Why an approval is stale when the cast in force is not the one it was given with.
CAST_CHANGED = "cast-changed"

#: The entry's record of the setting that skipped the design review: ``key``, ``from``, ``file``.
REVIEW_SKIPPED = "design_review_skipped"

#: Why such an approval is stale once the plan needs that review after all.
REVIEW_OWED = "review-owed"


def review_skipped(state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The setting the approval in ``state`` says skipped the design review; None when it names none."""
    entry = state.get(STAGE)
    found = entry.get(REVIEW_SKIPPED) if isinstance(entry, dict) else None
    return found if isinstance(found, dict) else None


def delegated(entry: Any) -> bool:
    """Whether an approval entry was given by the approver, not by the human."""
    return isinstance(entry, dict) and entry.get("by") == BY_DELEGATED


def ever_delegated(entry: Any) -> bool:
    """Whether ``entry``, or one it replaced, was delegated."""
    while isinstance(entry, dict):
        if delegated(entry):
            return True
        entry = entry.get("replaces")
    return False


#: Where ``state.json`` keeps what ``design delegate`` came to, by plan sha: ``at``, ``launched``
#: (whether an approver was started on it), ``conditions``, ``answer`` and ``approver``. Not pinned:
#: deleting it buys another run, which ``budgets.approver`` bounds.
ATTEMPTS = "delegation"

#: The condition the approver's own answer is (``delegation.bar`` computes the others).
APPROVER_CONDITION = "approver"


def attempt_of(state: Mapping[str, Any], plan_sha256: str) -> Dict[str, Any]:
    """What ``state`` keeps of ``design delegate`` on the plan; {} when it never ran."""
    kept = state.get(ATTEMPTS)
    found = kept.get(plan_sha256) if isinstance(kept, dict) else None
    return found if isinstance(found, dict) else {}


def failed_conditions(state: Mapping[str, Any], plan_sha256: str) -> List[Dict[str, str]]:
    """``{"name", "why"}`` for each condition that sent the plan to the human; [] when none did.

    An approver that was started and left no answer is one: its run was killed.
    """
    attempt = attempt_of(state, plan_sha256)
    listed = attempt.get("conditions")
    failed = [
        {"name": str(row.get("name")), "why": str(row.get("why") or "")}
        for row in (listed if isinstance(listed, list) else [])
        if isinstance(row, dict) and row.get("ok") is not True
    ]
    if not failed and attempt.get("launched") and not attempt.get("answer"):
        why = "an approver already ran on this plan and left no answer"
        return [{"name": APPROVER_CONDITION, "why": why}]
    return failed


def failed_text(rows: Any) -> str:
    """Failed conditions on one line: ``name: why``, ``;`` between them; "" for none."""
    listed = rows if isinstance(rows, list) else []
    return "; ".join("%s: %s" % (row.get("name"), row.get("why")) for row in listed if isinstance(row, dict))


def answer_line(answer: Any) -> str:
    """The approver's reason and scores on one line, for the human."""
    found = answer if isinstance(answer, Mapping) else {}
    scores = found.get("scores")
    shown = ", ".join("%s %s" % pair for pair in scores.items()) if isinstance(scores, Mapping) else ""
    return "reason: %s (scores: %s)" % (found.get("reason") or "not recorded", shown or "not recorded")


def note_problem(note: Any) -> str:
    """Why ``note`` cannot be a human gate's note; "" when it can.

    Required, and one line: the human's own words, quoted as given, and not a
    paragraph a host composed around them.
    """
    if not isinstance(note, str) or not note.strip():
        return "a note in the human's own words is required (--note)"
    if "\n" in note or "\r" in note:
        return "the note must be one line"
    return ""


def plan_digest(plan_text: str) -> str:
    """sha256 of the plan alone. Not the request: approval is of the words
    the implementer will follow, and a rewritten request over an unchanged
    plan is not a new plan to approve."""
    return hashlib.sha256(plan_text.encode("utf-8")).hexdigest()


def read_plan(workspace: ws.Workspace) -> "tuple[str, str]":
    """(plan_text, digest); ("", "") when there is no plan or it is blank."""
    plan_text = ws.read_text(workspace.plan_path)
    if not plan_text.strip():
        return "", ""
    return plan_text, plan_digest(plan_text)


def design_round(workspace: ws.Workspace) -> Optional[str]:
    """The id of the latest design review round, or None.

    Written by ``review run --design`` alone, new every time, so re-running
    the same plan is a new round and neither ``review consolidate --design``
    nor a triage is one. None covers both "no design review ever ran" and a
    round written before rounds had ids: an approval over either records None,
    and the first round that does carry an id makes it stale -- the safe side
    of not knowing whether the review came after the approval.
    """
    meta = workspace.design_review().read_snapshot_meta()
    round_id = meta.get("round_id") if isinstance(meta, dict) else None
    return str(round_id) if round_id else None


def reported_round(design_data: Dict[str, Any]) -> Optional[str]:
    """The design round a consolidated report describes, or None.

    ``design_round`` moves on as soon as ``review run --design`` starts, before
    any reviewer has answered; this one only once the round has a report. An
    approval is bound to this one, read from the same report as the findings
    it names, so it can never be given over a round whose findings nobody has
    seen yet.
    """
    snapshot = design_data.get("snapshot") if isinstance(design_data, dict) else None
    round_id = snapshot.get("round_id") if isinstance(snapshot, dict) else None
    return str(round_id) if round_id else None


def unreviewed_round(design_data: Dict[str, Any]) -> Optional[str]:
    """The design round that ran to the end with no reviewer's review, or None.

    Unlike a round still running, there is nothing to wait for: ``design
    approve`` goes ahead over it and says the plan went unreviewed -- the
    round's report has no findings, and none from before it are carried.
    """
    snapshot = design_data.get("snapshot") if isinstance(design_data, dict) else None
    round_id = snapshot.get("unreviewed_round") if isinstance(snapshot, dict) else None
    return str(round_id) if round_id else None


def open_findings(design_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every design finding not rejected or merged as a duplicate, whatever its severity.

    Not ``review.unresolved_blocking``: that one decides what blocks and so
    leaves out what is below ``re_review_severities``, where approving is the
    user's decision over every finding still open, not only the severe ones.
    """
    findings = design_data.get("findings") if isinstance(design_data, dict) else None
    return [
        f
        for f in (findings or [])
        if isinstance(f, dict) and f.get("triage") not in ("rejected", "duplicate")
    ]


def findings_of_current_plan(
    workspace: ws.Workspace, plan_text: str, state: Optional[Dict[str, Any]] = None
) -> Optional[bool]:
    """Whether the latest design round reviewed this plan text, or None if none did.

    Compared with the frozen plan in ``review-target.md`` rather than through
    ``design_digest``: that one hashes the request as it is on disk now, so a
    rewritten request would make findings about this very plan look old. The
    decisions are compared with their frozen copy the same way: a round that
    reviewed this plan under answers since revised reviewed an earlier one.
    ``state`` is ``state.json`` as the caller read it (``None``: read it here).
    """
    review = workspace.design_review()
    # Read, not os.path.isfile: that can miss the snapshot mid-rename (#358).
    snapshot = ws.read_text(review.snapshot_path, None)
    if snapshot is None:
        return None
    if snapshot != plan_text:
        return False
    decisions = questions_mod.decisions_text(workspace.read_state() if state is None else state)
    return ws.read_text(review.snapshot_decisions_path) == decisions


def implemented_since_plan(workspace: ws.Workspace, events: List[Dict[str, Any]]) -> bool:
    """Whether the last successful implementer run is newer than the plan file.

    Measured against the plan's mtime rather than the last architect event: a
    plan the orchestrator revised by hand leaves no event behind. Event times
    are whole seconds, so a run in the same second as the plan's last write
    counts as older -- the side that asks. A failed run never counts.
    """
    finished = [e for e in events if e.get("stage") == "implementer" and e.get("status") == "ok"]
    if not finished:
        return False
    at = ws.epoch_of(finished[-1].get("at"))
    try:
        written = os.path.getmtime(workspace.plan_path)
    except OSError:
        return False
    return at is not None and at > written


def current(
    workspace: ws.Workspace,
    required: bool,
    asking: bool = True,
    state: Optional[Dict[str, Any]] = None,
    *,
    level: str,
    cast_shown: Optional[str] = None,
    review_owed: bool = False,
) -> Dict[str, Any]:
    """The approval state `status` prints and `run implementer` gates on.

    ``matches_current_plan`` and ``reviewed_since_approval`` are worked out
    whether or not approval is required, so turning the setting off does not
    hide what the record says about the plan. ``asking`` is
    ``questions.asking``: with ``design.ask_questions`` off the recorded
    answers are not enforced, so a revised one does not stale the approval.
    ``state`` is ``state.json`` as the caller read it (``None``: read it
    here). ``level`` is the ``gates.level`` in force, which every caller has
    to say: a delegated approval holds under :data:`DELEGATING_LEVEL` only,
    and is stale (``level-changed``) under any other. A human's holds at every level.
    ``cast_shown`` is the digest of the cast in force, given under
    :data:`CAST_LEVEL` only: an approval that recorded another one, or none,
    is stale (``cast-changed``). ``review_owed`` is whether the approval was
    given because the review was skipped and the plan needs it after all
    (``stage_gate.review_first``): it is then stale (``review-owed``), whatever
    else changed, since no other approval can be given before that review.
    """
    _, digest = read_plan(workspace)
    if state is None:
        state = workspace.read_state()
    approved = state.get(STAGE)
    if not isinstance(approved, dict):
        approved = None
    events = [e for e in (state.get("events") or []) if isinstance(e, dict)]
    round_id = design_round(workspace)

    matches = None
    reviewed_since = None
    decisions_changed = False
    if approved is not None:
        reviewed_since = approved.get("design_round") != round_id
        if digest:
            matches = approved.get("sha256") == digest
        # Only an entry that recorded the answers can find them changed: one
        # from before the design questions has no key and never goes stale by it.
        if asking and "decisions_sha256" in approved:
            decisions_changed = approved.get("decisions_sha256") != questions_mod.decisions_digest(state)

    stale_reason = None
    if not required:
        name = "not-required"
    elif not digest:
        name = "no-plan"
    elif approved is None:
        # Informational only: the gate refuses this state like `pending`. It
        # keeps a workflow finished before the gate existed from being told to
        # ask at every later stage.
        name = "implemented-unapproved" if implemented_since_plan(workspace, events) else "pending"
    elif review_owed:
        name, stale_reason = "stale", REVIEW_OWED
    elif not matches:
        name, stale_reason = "stale", "plan-changed"
    elif reviewed_since:
        name, stale_reason = "stale", "reviewed-since"
    elif decisions_changed:
        name, stale_reason = "stale", "decisions-changed"
    elif delegated(approved) and level != DELEGATING_LEVEL:
        name, stale_reason = "stale", "level-changed"
    elif cast_shown is not None and approved.get(CAST_SHOWN) != cast_shown:
        name, stale_reason = "stale", CAST_CHANGED
    else:
        name = "approved"

    return {
        "required": bool(required),
        "state": name,
        "pending": name in ("pending", "stale"),
        "stale_reason": stale_reason,
        "plan_sha256": digest or None,
        "approved_sha256": (approved or {}).get("sha256"),
        "approved_at": (approved or {}).get("approved_at"),
        "matches_current_plan": matches,
        "reviewed_since_approval": reviewed_since,
    }


def record(
    workspace: ws.Workspace,
    digest: str,
    open_findings: List[str],
    of_current_plan: Optional[bool],
    round_id: Optional[str],
    asking: bool,
    *,
    note: Optional[str],
    session: str = "",
    last_revision_reviewed: bool = True,
    unreviewed_round: Optional[str] = None,
    pin: Optional[Callable[[Dict[str, Any]], Any]] = None,
    extra: Optional[Dict[str, Any]] = None,
    delegation: Optional[Mapping[str, Any]] = None,
    pin_holds: Optional[Callable[[Any], bool]] = None,
    still_so: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Write state["design_approval"] and append the run-log event under one lock.

    ``extra`` are keys added to both the entry and the event, as they are
    (``design approve``'s ``approved_set`` and ``overrides_instruction``, T4,
    and under level A its :data:`CAST_SHOWN`, T8).

    ``pin`` is given the finished entry under that lock, before
    ``state.json`` is written (``design approve`` pins its digest in the 2.0
    home with it). The order is the point: if ``pin`` raises, nothing is
    written; if the process dies after it, the home holds a pin with no
    record, which the later stages refuse and a second ``design approve``
    repairs -- never a record no pin vouches for.

    The 6.0 fields: ``confirmed_by`` (:data:`CONFIRMED_BY`), ``note``
    verbatim, ``session_id`` (the host session, "" outside one),
    ``gate_basis`` (:data:`GATE_BASIS`), ``last_revision_reviewed``:
    False for the one revision after the last permitted design round, or a
    plan whose latest round ended with no reviewer's review -- no panel saw
    either -- and ``unreviewed_round``: for the second, the id of that round
    (what the report's ``snapshot["unreviewed_round"]`` and
    :func:`unreviewed_round` hold), None otherwise. A note
    :func:`note_problem` refuses raises ``ValueError`` before anything is
    read or written.

    The entry keeps ``decisions_sha256``, ``questions.decisions_digest`` as
    the answers are, or None when no question was asked: an answer revised
    afterwards makes the approval stale even over an unchanged plan. With
    ``asking`` (``questions.asking``), an open question raises
    ``questions.QuestionsOpen`` and nothing is written. Both are read under
    the lock the entry is written under, so a question recorded meanwhile can
    neither slip past the check nor into the digest of an approval.

    ``delegation`` makes the entry the approver's instead of the human's: its
    ``answer`` (the whole parsed one), ``conditions`` and ``approver`` are kept
    beside ``by``, ``confirmed_by`` and ``gate_basis``, which the event says
    too. Such an entry has no ``note`` key, and a ``note`` that is
    not None raises ``ValueError``: no words in it may be read as the human's.

    ``pin_holds`` is asked, under the lock, whether the entry about to be
    replaced is the one its handler pinned. When it is, and it or one it
    replaced was delegated, the new entry keeps it under ``replaces``.

    ``still_so`` is given the state read under the lock, as the last step
    before ``pin``: what it raises leaves neither a pin nor a record.
    """
    if delegation is None:
        problem = note_problem(note)
        attribution: Dict[str, Any] = {
            "confirmed_by": CONFIRMED_BY,
            "note": note,
            "gate_basis": GATE_BASIS,
        }
        said: Dict[str, Any] = {"confirmed_by": CONFIRMED_BY, "note": note}
    else:
        problem = "a delegated approval has no note of the human's" if note is not None else ""
        said = {
            "by": BY_DELEGATED,
            "confirmed_by": DELEGATED_CONFIRMED_BY,
            "gate_basis": DELEGATED_GATE_BASIS,
        }
        attribution = {**said, **{key: delegation.get(key) for key in ("answer", "conditions", "approver")}}
    if problem:
        raise ValueError(problem)
    entry = {
        "sha256": digest,
        "plan": workspace.relative(workspace.plan_path),
        "approved_at": ws.utcnow(),
        "open_findings": list(open_findings),
        "open_findings_of_current_plan": of_current_plan,
        "design_round": round_id,
        **attribution,
        "session_id": session,
        "last_revision_reviewed": bool(last_revision_reviewed),
        "unreviewed_round": str(unreviewed_round) if unreviewed_round else None,
    }
    event = ws.new_event(
        STAGE,
        "approved",
        {
            "sha256": digest,
            "open_findings": list(open_findings),
            "design_round": round_id,
            **said,
            "last_revision_reviewed": bool(last_revision_reviewed),
            "unreviewed_round": entry["unreviewed_round"],
            **(extra or {}),
        },
    )
    entry.update(extra or {})
    with ws.file_lock(workspace.state_path):
        state = workspace.read_state()
        still_open = questions_mod.open_ids(questions_mod.read(state))
        if asking and still_open:
            raise questions_mod.QuestionsOpen(still_open)
        entry["decisions_sha256"] = questions_mod.decisions_digest(state)
        replaced = state.get(STAGE)
        if ever_delegated(replaced) and pin_holds is not None and pin_holds(replaced):
            entry["replaces"] = replaced
        if still_so is not None:
            still_so(state)
        if pin is not None:
            pin(entry)
        state[STAGE] = entry
        ws.append_event(state, event)
        workspace.write_state(state)
    return entry
