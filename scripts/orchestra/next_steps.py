"""What the CLI proposes after each command, and whether a command follows a proposal.

Why its own module. ``next.json`` says which commands the pipeline expects
next (``allowed[]``), and ``interventions.conclude`` counts a mutating
command that matches none of them as an ``off-path-command``. The proposal
and the matching are pure functions of what they are given -- the
``proposal_view`` and the command that just ran -- so the table can be
tested row by row with no workflow on disk, and so ``status`` (which shows
``next``) and ``conclude`` (which writes it) can never disagree.

``view`` is what ``proposal_view.proposal_view`` built, read for these keys
(a missing one reads as empty):

* ``questions.open``: the ids of the open questions, and ``.round_owed``: whether the first plan waits
  for a round of the architect's questions (``questions.round_owed``);
* ``design_review.final_pass``, ``.unsettled``, ``.accepted`` (the accepted
  design findings still open), and ``.skip`` (``state``, ``reason``):
  ``stage_gate.design_review_skip``. While no review is owed the ``design
  approve`` entry carries the reason (``skipped``);
* ``design_review.no_round`` and ``code_review.no_round``: whether another round would be refused for
  certain (``stage_gate.design_round_closed``, ``code_round_capped``). Absent when not;
* ``design_review.round_stands``: whether the plan can be approved over its last design round
  (``stage_gate.round_stands``);
* ``units_left``: after ``questions *``, the units of a started plan that are not merged;
* ``approval.state``: whether the plan is approved as it is;
* ``code_review.final_pass``, ``.unsettled``, ``.accepted``;
* ``delegation.offer``: whether ``design delegate`` may still approve the plan
  (``stage_gate.delegation_open``), and ``.failed``: after its exit 5, the
  ``{name, why}`` of each condition that sent the plan to the human, which
  the ``design approve`` entry carries;
* ``whole_change_owed``: ``stage_gate.whole_change_owed``;
* ``written``: whether the plan's code is in the working tree already
  (``stage_gate.written``), for the proposal after ``design approve`` and ``questions *``;
* ``fix_due``: whether, with that code written, the triaged round still has a
  ``fix`` to take (``stage_gate.fix_due``). Absent when not, and under any
  ``gates.level`` but ``A``;
* ``triage_due``: with that code written, the ids of the current code round's findings still to
  triage (``stage_gate.triage_due``). Absent as ``fix_due`` is;
* ``interrupted``: the ``{command, args}`` a scope stop interrupted, for the
  proposal after ``stop clear`` (the ``issued_by`` of the ``next.json`` that
  carried exit 10);
* ``fix_stop_cleared``: whether that ``stop clear`` lifted a fix stop. The fix
  is applied already, so the step is ``test``, not the ``fix`` again;
* ``fix_check_owed``: whether a fix still owes its check then (one a scope
  stop left part applied): ``test`` as well, which makes it;
* ``triage_unconfirmed``: whether ``gates.level: A`` wants the human's yes to the
  triage before the ``fix`` (``stage_gate.triage_unconfirmed``); after a ``fix``
  that exited 5, whether that is why. Absent under any other level;
* ``review_owed``: after an ``implement`` that exited 5, whether the plan needs a design review it
  never had (``stage_gate.approval_skip``), which comes before the human's approval;
* ``plan_fixed``: whether code was written: ``design`` refuses then, so what stands in its place is a
  design review, the human's approval, or the steps of the code. Absent when not;
* ``round_done``: whether ``review`` would be refused because the tree had its round
  (``stage_gate.round_done``): the steps after that round stand in its place. Absent when not;
* ``range``: on a range or sweep workflow, alone: what is left to do there;
* ``project_task``: whether the workflow is the own one of a Project's task
  (``project_store.own_task``), which ``task accept`` ends instead of ``accept``.

``issued_by`` is ``next.json``'s: ``{command, args, exit, job, ...}``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence

#: The exits the table reads.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_CAP = 3
EXIT_NOT_APPROVED = 5
EXIT_QUESTIONS = 6
EXIT_CONFLICTS = 7
EXIT_SCOPE_STOP = 10

#: The states of ``design_review.skip`` (``stage_gate.design_review_skip``, which takes them from here:
#: this module imports none of the package).
SKIPPED = "skipped"
PENDING = "pending"
OWED = "owed"

#: The ``questions *`` commands, as one row.
QUESTIONS = ("questions ask", "questions record", "questions answer")

#: The argument that says which sweep ``release fix-check`` and ``defer`` act on. Shown in a proposal
#: and never compared: the command is held against the ``next.json`` of the workflow it selected.
SINCE = "since"


class InvocationLike(Protocol):
    """What :func:`matches` reads of an invocation (``interventions.Invocation``)."""

    @property
    def command(self) -> str: ...

    @property
    def args(self) -> Mapping[str, Any]: ...


def entry(command: str, gate: bool = False, **args: Any) -> Dict[str, Any]:
    """One ``allowed[]`` entry: ``{command, args?}``, ``gate: true`` for a human gate."""
    found: Dict[str, Any] = {"command": command}
    if args:
        found["args"] = dict(args)
    if gate:
        found["gate"] = True
    return found


def _section(view: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    found = view.get(name)
    return found if isinstance(found, Mapping) else {}


def _ids(section: Mapping[str, Any], key: str) -> List[str]:
    found = section.get(key)
    return [str(item) for item in found] if isinstance(found, (list, tuple)) else []


def propose(view: Mapping[str, Any], issued_by: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """``allowed[]`` after ``issued_by`` ran, with no ``review`` in it that the gate would refuse."""
    found = _proposed(view, issued_by)
    if view.get("round_done") and any(item["command"] == "review" for item in found):
        return _after_success(view, "review")
    return found


def _proposed(view: Mapping[str, Any], issued_by: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The table of :func:`propose`.

    A crash or a detached foreground (``exit`` null) proposes nothing; so do
    exit 1, but for a red ``test`` a repair is open for
    (``stage_gate.repair_refused``), and a budget's exit 3. A refusal (exit 2) proposes the refused
    command again, as it was given: it ran nothing, and it is the step the
    pipeline was on. The plan's table has no row for exit 2; only a stage
    worker refused in ``_checked`` writes ``next.json`` at it, and a ``design
    approve`` refused because the design review is owed
    (``interventions.note_step_moved``), whose next step is that review. An
    ``implement`` its gate refused for the same reason, with exit 5, writes
    it the same way.
    """
    command = str(issued_by.get("command") or "")
    code = issued_by.get("exit")
    if code is None or isinstance(code, bool) or not isinstance(code, int):
        return []
    if code == EXIT_SCOPE_STOP:
        return [entry("stop clear", gate=True)]
    if code == EXIT_NOT_APPROVED:
        if command == "fix" and view.get("triage_unconfirmed"):
            return [_fix(view)]
        if view.get("review_owed"):
            return [entry("design review")]
        gate = _human_approval(view)
        failed = _section(view, "delegation").get("failed")
        if isinstance(failed, list) and failed:
            # Beside the arguments, not among them: ``matches`` compares those.
            gate["failed"] = [dict(row) for row in failed if isinstance(row, Mapping)]
        return [gate]
    if code == EXIT_FAILED:
        # Of the failures only a red test has a next step: the implementer, with the log.
        return [entry("implement", repair=True)] if command == "test" and view.get("repair") else []
    if code == EXIT_REFUSED:
        if command == "design approve" and _skip(view).get("state") == OWED:
            return [entry("design review")]
        args = issued_by.get("args")
        return [entry(command, **(dict(args) if isinstance(args, Mapping) else {}))] if command else []
    if code == EXIT_QUESTIONS and command in QUESTIONS:
        questions = _section(view, "questions")
        return [entry("questions answer", gate=True, ids=_ids(questions, "open")), entry("questions record")]
    if code == EXIT_CONFLICTS and command == "implement":
        return [entry("implement", **{"continue": True})]
    if code == EXIT_CAP:
        if command != "review":
            return []  # a budget's exit 3
        final = _section(view, "code_review").get("final_pass")
        if final == "retest":
            return [entry("test")]
        if final == "pending":
            return [_fix(view)]
        if final == "done":
            return [_accept(view)]
        return []
    if code != EXIT_OK:
        return []
    return _after_success(view, command)


def _accept(view: Mapping[str, Any]) -> Dict[str, Any]:
    """The gate that ends the workflow: ``task accept`` on the own workflow of a Project's task."""
    return entry("task accept" if view.get("project_task") else "accept", gate=True)


def _fix(view: Mapping[str, Any]) -> Dict[str, Any]:
    """The fix, or the human's yes to the triage it carries out when that is still wanted."""
    return entry("triage --confirm", gate=True) if view.get("triage_unconfirmed") else entry("fix")


def _skip(view: Mapping[str, Any]) -> Mapping[str, Any]:
    """``design_review.skip``: whether the plan needs its design review (``stage_gate.DesignSkip``)."""
    return _section(_section(view, "design_review"), "skip")


def _human_approval(view: Mapping[str, Any]) -> Dict[str, Any]:
    """The human's gate on the plan, with why no design review came before it when none is owed."""
    gate = entry("design approve", gate=True)
    skip = _skip(view)
    if skip.get("state") in (SKIPPED, PENDING):
        # Beside the arguments, as ``failed`` is.
        gate["skipped"] = "design review: %s" % skip.get("reason")
    return gate


def _approval(view: Mapping[str, Any]) -> Dict[str, Any]:
    """What approves the plan: ``design delegate`` while an approver may still be asked, else the human."""
    if _section(view, "delegation").get("offer"):
        return entry("design delegate")
    return _human_approval(view)


def _after_range(found: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The steps left on a range or sweep workflow: triage, then a sweep's fix checks and deferrals."""
    unsettled = _ids(found, "unsettled")
    if unsettled:
        return [entry("triage", ids=unsettled)]
    steps: List[Dict[str, Any]] = []
    # The tag of a sweep that is not the latest: the commands take the latest one's findings without it.
    since = {SINCE: found[SINCE]} if found.get(SINCE) else {}
    if _ids(found, "fixable"):
        steps.append(entry("release fix-check", ids=_ids(found, "fixable"), **since))
    if _ids(found, "deferrable"):
        steps.append(entry("release defer", gate=True, ids=_ids(found, "deferrable"), **since))
    return steps


def _after_late_answer(view: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The steps after an answer given once code is written: no plan follows from it."""
    design = _section(view, "design_review")
    if _section(view, "approval").get("state") == "approved":
        return _after_success(view, "design approve")
    if _skip(view).get("state") in (SKIPPED, PENDING):
        return [_human_approval(view)]
    if not design.get("no_round"):
        return [entry("design review")]
    if design.get("round_stands") or design.get("final_pass") == "done":
        return [_human_approval(view)]
    # Neither a review nor an approval is left: code that is whole goes on as it is, a part of it nowhere.
    return [] if view.get("units_left") else [entry("test")]


def _after_success(view: Mapping[str, Any], command: str) -> List[Dict[str, Any]]:
    if isinstance(view.get("range"), Mapping):
        return _after_range(_section(view, "range"))
    design = _section(view, "design_review")
    code = _section(view, "code_review")
    if command == "start":
        first = [entry("questions ask"), entry("questions record")]
        return first if _section(view, "questions").get("round_owed") else [*first, entry("design")]
    if command in QUESTIONS:
        if view.get("plan_fixed"):
            return _after_late_answer(view)
        return [entry("questions ask" if _section(view, "questions").get("round_owed") else "design")]
    if command == "design":
        if _skip(view).get("state") in (SKIPPED, PENDING):
            review = [] if design.get("no_round") else [entry("design review")]
            return [_approval(view), *review, entry("design")]
        if design.get("no_round"):
            done = design.get("final_pass") == "done"
            approve = [_approval(view)] if done or design.get("round_stands") else []
            return approve if done else [*approve, entry("design")]
        found = [entry("design review")]
        if design.get("final_pass") == "done":
            found.append(_approval(view))
        return found
    if command in ("design review", "triage --design"):
        unsettled = _ids(design, "unsettled")
        if unsettled:
            return [entry("triage --design", ids=unsettled)]
        if view.get("plan_fixed"):  # accepted findings included: approving over them is the human's call
            return [_human_approval(view)]
        if _ids(design, "accepted"):
            return [entry("design")]
        return [_approval(view), entry("design")]
    if command == "cast set":  # asked only where it moved the step: it asked for the review
        return [entry("design review")] if _skip(view).get("state") == OWED else []
    if command == "design delegate":
        return [entry("implement")]
    if command == "design approve":
        # Approved again over code already written: ``implement`` would run the writer a second time.
        if not view.get("written"):
            return [entry("implement")]
        # A triage or a fix still to take goes first: after ``test`` comes another round, which
        # would skip the fix, and refuses the findings not triaged.
        due = _ids(view, "triage_due")
        if due:
            return [entry("triage", ids=due)]
        return [_fix(view) if view.get("fix_due") else entry("test")]
    if command == "triage --confirm":
        return [entry("fix")]
    if command in ("implement", "fix"):
        return [entry("test")]
    if command == "test":
        unsettled = _ids(code, "unsettled")
        if unsettled:  # the next round waits for them
            return [entry("triage", ids=unsettled)]
        if code.get("final_pass") != "done":
            return [entry("review")]
        return [_accept(view)] if code.get("no_round") else [entry("review"), _accept(view)]
    if command in ("review", "triage"):
        unsettled = _ids(code, "unsettled")
        if unsettled:
            return [entry("triage", ids=unsettled)]
        if _ids(code, "accepted"):
            return [_fix(view)]
        if view.get("whole_change_owed"):
            return [entry("review")]
        return [_accept(view)]
    if command == "stop clear":
        if view.get("fix_stop_cleared") or view.get("fix_check_owed"):
            return [entry("test")]
        interrupted = view.get("interrupted")
        if isinstance(interrupted, Mapping) and interrupted.get("command"):
            args = interrupted.get("args")
            return [entry(str(interrupted["command"]), **(dict(args) if isinstance(args, Mapping) else {}))]
        return []
    return []


def _unset(value: Any) -> bool:
    return value is None or value is False or value == "" or value == [] or value == ()


def _same_scalar(given: Any, allowed: Any) -> bool:
    if _unset(given) and _unset(allowed):
        return True
    return given == allowed


def entry_matches(allowed: Mapping[str, Any], invocation: InvocationLike) -> bool:
    """Whether ``invocation`` is the ``allowed`` entry: the name equal; each key argument, a list
    one a subset of the entry's and a scalar one equal. ``invocation.args`` holds only key arguments,
    so ``--note``, ``--detach`` and the like play no part. Nor does the sweep a finding is named with
    (``NAME:c01/F1``): a newer sweep changes how it is reached, as it does ``--since``."""
    if str(allowed.get("command") or "") != invocation.command:
        return False
    found = allowed.get("args")
    wanted: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
    given = invocation.args or {}
    for key in (set(given) | set(wanted)) - {SINCE}:
        value, limit = given.get(key), wanted.get(key)
        if isinstance(value, (list, tuple)) or isinstance(limit, (list, tuple)):
            items = list(value) if isinstance(value, (list, tuple)) else ([] if _unset(value) else [value])
            bound = list(limit) if isinstance(limit, (list, tuple)) else ([] if _unset(limit) else [limit])
            if key not in wanted:
                continue  # an entry that names no list allows any
            if not {str(v).rpartition(":")[2] for v in items} <= {str(v).rpartition(":")[2] for v in bound}:
                return False
        elif not _same_scalar(value, limit):
            return False
    return True


def matches(allowed: Optional[Sequence[Mapping[str, Any]]], invocation: InvocationLike) -> bool:
    """Whether ``invocation`` matches any entry of ``allowed``."""
    return any(isinstance(item, Mapping) and entry_matches(item, invocation) for item in allowed or [])
