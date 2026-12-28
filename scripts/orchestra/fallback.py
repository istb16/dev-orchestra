"""What a failed run of a seat does next: retry it, remind it, or hand it to another vendor (T4 plan, 2.4).

A run's failure has a class (``providers.base.FAILURE_CLASSES``:
``Provider.classify_failure`` gives every one but ``unparsed``, which only the
reader of a reply can tell). The policy, with **at most one retry per seat**:

========================  ==============================  ===========================================
class                     reading role                    writing role
========================  ==============================  ===========================================
auth, missing, quota      switch at once                  switch only when the tree is clean, else
                                                          fail ``blocked-dirty``
timeout, stall, crash     retry once; a second failure    fail
                          of any class switches
unparsed                  retry once with                 fail
                          :data:`FORMAT_REMINDER`; a
                          second failure switches
========================  ==============================  ===========================================

A switch takes the seat's next ``fallback[]`` entry (``cast.resolve``) whose
vendor ``cast.fallback_allow`` still allows; a fallback run carries no
options. When there is none left the stage fails as it did before T4, with
``fallbacks_exhausted: true`` on its event and no ``fallbacks.jsonl`` line,
since no switch was made. A switch made is one line (:func:`record`): the
class of the **last** failure on the seat it left, and how many runs were
made on that seat. No ``budgets.*`` attempt is spent on a fallback.

A writing run is clean (``stage_runner.Guarded.clean``) when its guarded run
ended with no stop, the tree after it is the base tree, and no ignored file
was added, removed or changed; anything that cannot be told is not clean.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple, Union

from . import cast as cast_mod
from . import records
from . import workspace as ws
from .pipeline import RUNS_PER_SEAT
from .providers import get_provider
from .providers.base import (
    FAILURE_AUTH,
    FAILURE_CRASH,
    FAILURE_MISSING,
    FAILURE_QUOTA,
    FAILURE_STALL,
    FAILURE_TIMEOUT,
    FAILURE_UNPARSED,
    Provider,
    RunResult,
)

#: What :meth:`Chain.ran` answers.
DONE = "done"
RETRY = "retry"
REMIND = "remind"
SWITCH = "switch"
FAIL = "fail"
BLOCKED_DIRTY = "blocked-dirty"

#: The classes a seat is left for at once: running it again would fail the same way.
SWITCH_AT_ONCE = (FAILURE_AUTH, FAILURE_MISSING, FAILURE_QUOTA)
#: The classes a reading seat is run once more for.
RETRIED = (FAILURE_TIMEOUT, FAILURE_STALL, FAILURE_CRASH)

#: What an ``unparsed`` retry's prompt ends with, before the role's output rule.
FORMAT_REMINDER = "Your previous reply could not be read. Answer again using exactly the format below."

#: ``diversity`` of a ``fallbacks.jsonl`` line.
DIVERSITY_KEPT = "kept"
DIVERSITY_LOST = "lost"

#: The stage whose seats review the writing of each stage, and the writing stage itself.
_REVIEWED_BY: Mapping[str, str] = {
    "questions": "",
    "design": "design_review",
    "design_review": "design_review",
    "implement": "review",
    "fix": "review",
    "review": "review",
    "fix_check": "",
}


def reminder(rule: str) -> str:
    """:data:`FORMAT_REMINDER` and the role's output ``rule``.

    What an ``unparsed`` retry's prompt ends with.
    """
    return "%s\n\n%s" % (FORMAT_REMINDER, rule.strip("\n"))


def with_reminder(prompt: str, rule: str) -> str:
    """``prompt`` with :func:`reminder` after it, a blank line between."""
    return "%s\n\n%s" % (prompt.rstrip("\n"), reminder(rule))


def decide(writes: bool, classes: Sequence[str], clean: bool = False) -> str:
    """The next step after the failures ``classes`` on one seat (oldest first), by the policy table.

    ``clean`` is a writing run's ``tree_clean``; a reading role ignores it. A
    reading seat makes at most ``RUNS_PER_SEAT`` runs (``pipeline``, where the
    job deadlines read it too).
    """
    last = classes[-1]
    if writes:
        if last in SWITCH_AT_ONCE:
            return SWITCH if clean else BLOCKED_DIRTY
        return FAIL
    if last in SWITCH_AT_ONCE or len(classes) >= RUNS_PER_SEAT:
        return SWITCH
    return REMIND if last == FAILURE_UNPARSED else RETRY


def classify(
    provider: Union[str, Provider],
    result: RunResult,
    unreadable: Optional[Callable[[RunResult], bool]] = None,
) -> str:
    """A run's failure class, the one reading every seat's runs (reading and writing alike).

    "" for an ok run, or ``unparsed`` when ``unreadable`` refuses its reply;
    else ``Provider.classify_failure``. ``provider`` is the adapter, or its
    name: one that cannot be loaded is not there (``missing``, as a run
    refused for an unknown provider is). An adapter that loads but raises
    while classifying leaves the run a ``crash``: the CLI was there, and the
    failure is not one another vendor is known to answer.
    """
    if result.ok:
        return FAILURE_UNPARSED if unreadable is not None and unreadable(result) else ""
    if isinstance(provider, str):
        try:
            provider = get_provider(provider)
        except Exception:  # an adapter that cannot be loaded is not there
            return FAILURE_MISSING
    try:
        return provider.classify_failure(result)
    except Exception:  # an adapter that cannot classify leaves the run a crash
        return FAILURE_CRASH


def candidates(seat: Mapping[str, Any], allow: Sequence[str]) -> List[Dict[str, Any]]:
    """The seat's ``fallback[]`` entries whose vendor ``allow`` names, in order."""
    found = seat.get("fallback")
    entries = [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []
    return [dict(entry) for entry in entries if entry.get("provider") in allow]


def replacement(seat: Mapping[str, Any], entry: Mapping[str, Any]) -> Dict[str, Any]:
    """``seat`` sat by ``entry``'s provider and model, with no options; every other key (a reviewer's
    ``id``) is kept."""
    model = entry.get("model")
    return dict(
        seat,
        provider=entry.get("provider"),
        model=dict(model) if isinstance(model, dict) else None,
        options={},
    )


def side(seat: Mapping[str, Any]) -> Dict[str, Any]:
    """A seat as a ``fallbacks.jsonl`` line's ``from`` or ``to``: its provider and model."""
    return {"provider": seat.get("provider"), "model": seat.get("model")}


class Switch(NamedTuple):
    """One hand-over from a seat to its next fallback."""

    from_seat: Dict[str, Any]
    to_seat: Dict[str, Any]
    #: The class of the last failure on ``from_seat``.
    failure_class: str
    #: How many runs were made on ``from_seat``.
    attempts: int
    error: str


class Chain:
    """One seat's runs and the fallbacks after it, one :meth:`ran` per run.

    ``seat`` is the cast seat (or a reviewer dict carrying ``fallback``),
    ``allow`` the vendors a run may be handed to, ``writes`` whether its role
    writes. :attr:`seat` is the seat the next run is to be made on.
    """

    def __init__(self, seat: Mapping[str, Any], allow: Sequence[str], writes: bool = False) -> None:
        self.seats: List[Dict[str, Any]] = [dict(seat)]
        self.seats.extend(replacement(seat, entry) for entry in candidates(seat, allow))
        self.index = 0
        self.writes = writes
        #: The failure classes on the current seat, oldest first.
        self.classes: List[str] = []
        #: Every run, in order: ``{provider, model, class}`` (``ok`` for one that did not fail).
        self.attempts: List[Dict[str, Any]] = []
        self.switches: List[Switch] = []
        #: A switch was due, and no allowed fallback was left.
        self.exhausted = False
        #: A writing seat failed as a switch would answer, on a tree that was not clean.
        self.blocked = False

    @property
    def seat(self) -> Dict[str, Any]:
        return self.seats[self.index]

    @property
    def switched(self) -> bool:
        return self.index > 0

    def ran(
        self,
        failure_class: str,
        error: str = "",
        clean: bool = False,
        ran_on: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """Note a run on :attr:`seat` that failed as ``failure_class`` ("" when it did not); the next step.

        :data:`DONE`; :data:`RETRY` or :data:`REMIND` (the same seat again,
        the second with :func:`reminder`); :data:`SWITCH` (:attr:`seat` is
        the next fallback now, and :attr:`switches` ends with the hand-over);
        :data:`FAIL`, with :attr:`exhausted` set when a switch was due; or
        :data:`BLOCKED_DIRTY`. ``ran_on`` is the run's ``RunResult.ran``, kept with the attempt.
        """
        current = self.seat
        self.attempts.append(
            {
                "provider": current.get("provider"),
                "model": current.get("model"),
                "class": failure_class or "ok",
            }
        )
        if ran_on is not None:
            self.attempts[-1]["ran"] = dict(ran_on)
        if not failure_class:
            return DONE
        self.classes.append(failure_class)
        action = decide(self.writes, self.classes, clean)
        if action == BLOCKED_DIRTY:
            self.blocked = True
            return action
        if action != SWITCH:
            return action
        if self.index + 1 >= len(self.seats):
            self.exhausted = True
            return FAIL
        self.switches.append(
            Switch(current, self.seats[self.index + 1], failure_class, len(self.classes), error)
        )
        self.index += 1
        self.classes = []
        return SWITCH

    def refuse_switch(self) -> None:
        """Take the last switch back: the seat it led to cannot run here. The chain ends exhausted."""
        switch = self.switches.pop()
        self.index -= 1
        self.classes = [switch.failure_class] * switch.attempts
        self.exhausted = True

    def fields(self) -> Dict[str, Any]:
        """What the stage's event adds.

        ``fallbacks_exhausted``, ``blocked``, and the runs when there were several.
        """
        found: Dict[str, Any] = {}
        if self.exhausted:
            found["fallbacks_exhausted"] = True
        if self.blocked:
            found["fallback"] = BLOCKED_DIRTY
        if len(self.attempts) > 1:
            found["attempts"] = [dict(attempt) for attempt in self.attempts]
        return found


def seat_name(cast: Mapping[str, Any], stage: str, seat: Mapping[str, Any]) -> str:
    """The ``seat`` of a ``fallbacks.jsonl`` line: the perspective's name, else the stage's role."""
    name = seat.get("perspective") or seat.get("name")
    return str(name) if name else str(cast_mod.stages_of(cast).get(stage, stage))


def _last_writer(workspace: ws.Workspace, writer: str) -> Optional[str]:
    """The provider the last switch of ``writer``'s stage handed its seat to, if any."""
    found: Optional[str] = None
    for line in ws.read_jsonl(workspace.fallbacks_path):
        to = line.get("to")
        if line.get("stage") == writer and isinstance(to, dict):
            found = str(to.get("provider") or "") or found
    return found


def diversity(
    workspace: ws.Workspace,
    cast: Dict[str, Any],
    stage: str,
    seat: str,
    provider: str,
    switched: Optional[Mapping[str, str]] = None,
) -> str:
    """``lost`` when, with ``seat`` of ``stage`` now on ``provider``, every seat reviewing the writing
    runs on the writing seat's vendor; ``kept`` otherwise (and for a stage nobody reviews,
    or a cast that only reviews and so has no writing seat).

    ``switched`` names the other seats of the round already handed over, and the vendor each runs on now.
    """
    moved = dict(switched or {})
    reviewing = _REVIEWED_BY.get(stage, "")
    if not reviewing:
        return DIVERSITY_KEPT
    writer = cast_mod.DIFFERS_FROM[reviewing]
    if writer not in cast_mod.stages_of(cast):
        return DIVERSITY_KEPT
    writers = cast_mod.seats(cast, writer)
    if stage == writer or (writer == "implement" and stage == "fix"):
        vendor = provider
    else:
        vendor = _last_writer(workspace, writer) or (str(writers[0].get("provider")) if writers else "")
    providers = []
    for entry in cast_mod.seats(cast, reviewing):
        name = str(entry.get("name") or "")
        if stage == reviewing and name == seat:
            providers.append(provider)
        elif stage == reviewing and name in moved:
            providers.append(moved[name])
        else:
            providers.append(str(entry.get("provider")))
    return DIVERSITY_LOST if providers and all(p == vendor for p in providers) else DIVERSITY_KEPT


def record(
    workspace: ws.Workspace,
    cast: Dict[str, Any],
    stage: str,
    switch: Switch,
    *,
    sent: Mapping[str, Any],
    job: Optional[str] = None,
    phase: str = "run",
    switched: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Write ``switch`` as one ``fallbacks.jsonl`` line (``records.fallback``), its diversity worked out
    (``switched``: :func:`diversity`'s)."""
    name = seat_name(cast, stage, switch.from_seat)
    to_provider = str(switch.to_seat.get("provider") or "")
    return records.fallback(
        workspace,
        stage=stage,
        seat=name,
        from_=side(switch.from_seat),
        to=side(switch.to_seat),
        failure_class=switch.failure_class,
        error=switch.error,
        sent=dict(sent),
        diversity=diversity(workspace, cast, stage, name, to_provider, switched),
        job=job or None,
        phase=phase,
        attempts=switch.attempts,
    )


def record_preflight(
    workspace: ws.Workspace, cast: Dict[str, Any], replaced: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """One ``fallbacks.jsonl`` line (phase ``preflight``, 0 attempts) per seat ``start`` gave another
    provider than the configured one, which was unavailable (``Resolution.replaced``); the entries."""
    found = list(replaced)
    for entry in found:
        left = dict(entry["from"], name=entry["seat"])
        record(
            workspace,
            cast,
            entry["stage"],
            Switch(left, dict(entry["to"]), entry["failure_class"], 0, entry["error"]),
            sent=sent("", scope=False, history=False),
            phase="preflight",
        )
    return found


class ReviewerFallbacks:
    """``review_fanout.FanoutOptions.on_failure`` for a reviewing stage: one :class:`Chain` per reviewer.

    Called with a reviewer dict (carrying the seat's ``fallback``), it gives
    the step the fan-out asks after each failed run: the same reviewer again,
    with :func:`reminder` of ``rule`` after an ``unparsed`` run, or its next
    fallback -- the reviewer ``id`` kept, so the report lands where the
    round reads it -- or None to stop. Each switch is written to
    ``fallbacks.jsonl`` before the run it leads to; :attr:`exhausted` names
    the reviewers left with no allowed fallback.
    """

    def __init__(
        self,
        workspace: ws.Workspace,
        cast: Dict[str, Any],
        stage: str,
        allow: Sequence[str],
        rule: str,
        job: str = "",
    ) -> None:
        self.workspace = workspace
        self.cast = cast
        self.stage = stage
        self.allow = list(allow)
        self.rule = rule
        self.job = job
        self.exhausted: List[str] = []
        #: The seats of the round handed over so far, and the vendor each runs on now.
        self.switched: Dict[str, str] = {}
        self._lock = threading.Lock()

    def __call__(self, reviewer: Dict[str, Any]) -> Callable[[Any], Optional[Tuple[Dict[str, Any], str]]]:
        chain = Chain(reviewer, self.allow)

        def step(run: Any) -> Optional[Tuple[Dict[str, Any], str]]:
            action = chain.ran(str(run.failure_class or ""), str(run.error or ""), ran_on=run.ran_on)
            if action == SWITCH:
                name = seat_name(self.cast, self.stage, reviewer)
                with self._lock:
                    self.switched.pop(name, None)
                    record(
                        self.workspace,
                        self.cast,
                        self.stage,
                        chain.switches[-1],
                        sent={
                            "snapshot_sha": run.snapshot or None,
                            "scope": True,
                            "history": False,
                            "bytes": int(run.change_chars or 0),
                        },
                        job=self.job,
                        switched=self.switched,
                    )
                    self.switched[name] = str(chain.seat.get("provider") or "")
                return chain.seat, ""
            if action == RETRY:
                return chain.seat, ""
            if action == REMIND:
                return chain.seat, reminder(self.rule)
            if chain.exhausted:
                with self._lock:
                    self.exhausted.append(str(reviewer.get("id") or ""))
            return None

        return step

    def fields(self) -> Dict[str, Any]:
        """What the round's event adds: ``fallbacks_exhausted`` when a reviewer ran out of fallbacks."""
        return {"fallbacks_exhausted": True, "exhausted": sorted(self.exhausted)} if self.exhausted else {}


def sent(prompt: str, *, snapshot: str = "", scope: bool = False, history: bool = False) -> Dict[str, Any]:
    """A line's ``sent``: what the new vendor was handed -- the snapshot, the tree, the history, the bytes."""
    return {
        "snapshot_sha": snapshot or None,
        "scope": bool(scope),
        "history": bool(history),
        "bytes": len(prompt.encode("utf-8", errors="replace")),
    }


def error_of(stderr: str, stdout: str = "", exit_code: Any = None) -> str:
    """The last line a failed run printed, as the line's ``error``."""
    lines = (stderr or stdout or "").strip().splitlines()
    return lines[-1] if lines else ("exit code %s" % exit_code if exit_code is not None else "")
