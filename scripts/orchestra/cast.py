"""``cast.json``: the seats every stage of a workflow runs, read from the configuration once, at ``start``.

Read at every command, a configuration edited mid-workflow -- or a project file
arriving with a branch -- would change who reviews what between two rounds of
one workflow. So it is read once: ``start`` resolves the default cast from it
here, writes it with its digest in the 2.0 home (``home_state``), and every
stage reads its seats from it through :func:`load` and nowhere else. A test
fails if any other module reads the seat configuration.

A task's cast changes after ``start`` only through :func:`replace`, which
re-pins it: the casting points (``cast_points``) add seats from its
``bench`` -- a seat for every perspective not seated, resolved at ``start``
too (:func:`_bench`) -- and cut what the ceiling does not allow. A cast with
no ``bench`` (a range's or a sweep's) is never changed. :func:`load` refuses
a seat whose source is not one the kind may hold (:func:`accepted_sources`).

Resolution:

- questions, design, implement, fix: the role's configured seat;
- design review ``correctness``: the first available ``general`` design
  reviewer, then any, whose provider differs from the design seat's; with
  none, the code panel's seat chosen the same way, borrowed (design 2.2
  asks for another vendor, and a fitted design panel may be one vendor's:
  ``standard``'s is Claude's);
  ``architecture``: an ``architecture`` seat, else the first untaken
  ``general`` one, else the correctness seat's provider and model;
- review ``correctness``: the same against the implement seat; ``callers``:
  a ``callers`` seat, and ``tests``: a ``test`` seat, each else the first
  untaken ``general`` one, else the correctness seat's (so one named-role entry fills every perspective, each
  as its own run), ``tests`` run only when the change is not docs-only;
- fix check: the first available ``fix_checker`` seat, else the review
  correctness seat (``pipeline.UNREFUSED_STAGES``).

A seat is available when its CLI is installed with no detection error, and a
reviewer only when its read-only enforcement is held. ``authenticated ==
"missing"`` is a warning, not a refusal; ``start``'s :class:`PreflightProbe`
makes a provider whose credential is refused unavailable; a seat that
then moves to a vendor :func:`fallback_allow` does not name refuses the
cast, as a failed run may not be handed there either. When no seat of
another vendor is available the correctness seat records ``diversity:
lost`` with ``only <vendor> is available``, and ``start`` warns. Panel
trimming (``optimization``) and seats chosen by rule or judge are left out on
purpose; ``bench.judge`` holds the seat the casting judge itself runs on
(:func:`_judge_seat`). A cast's ``kind`` says which stages and review
perspectives it has (``pipeline.KIND_STAGES``).

Each seat's ``fallback[]`` lists where a failed run of it may be handed
(``fallback.py``): per vendor of :func:`fallback_allow` other than its own,
the first available seat of the same role, else of the same mode.
"""

from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import approval, config_v2, home_state, pipeline, presets
from . import roles as roles_mod
from . import workspace as ws
from .config import LoadedConfig
from .providers import HELD_ENFORCEMENT, get_provider
from .providers.base import (
    AUTH_ERROR,
    AUTH_MISSING,
    AUTH_REJECTED,
    FAILURE_AUTH,
    FAILURE_CRASH,
    FAILURE_MISSING,
    AuthProbe,
    Detection,
)
from .review_common import PERSPECTIVES as CATALOG

SCHEMA = 1
FILE = "cast.json"
#: Where ``start`` freezes the global ``tests.commands``, beside the run's other inputs.
TEST_COMMANDS_FILE = "test-commands.json"

#: The ids of the rules that seat a perspective (``casting``).
HIGH_RISK_RULE = "high-risk-path"
SECURITY_RULE = "security-path"
ARCHITECTURE_RULE = "architecture-path"
SEATING_RULES: Tuple[str, ...] = (HIGH_RISK_RULE, SECURITY_RULE, ARCHITECTURE_RULE)


def rule_source(rule: str) -> str:
    """A rule as a seat's ``source`` and a recorded reason name it."""
    return "rule:%s" % rule


#: The seating rules, as a seat's ``source`` names them.
RULE_SOURCES: Tuple[str, ...] = tuple(rule_source(rule) for rule in SEATING_RULES)
#: The ``source`` of a seat the host added.
HOST_SOURCE = "host"

#: The seat sources :func:`load` runs in a ``task`` cast; any other kind's holds the default seats alone.
TASK_SOURCES: Tuple[str, ...] = ("default", *RULE_SOURCES, "judge:pre", "judge:post", HOST_SOURCE)
ACCEPTED_SOURCES: Tuple[str, ...] = ("default",)


def accepted_sources(kind: str) -> Tuple[str, ...]:
    """The seat sources a cast of ``kind`` may hold."""
    return TASK_SOURCES if kind == pipeline.TASK else ACCEPTED_SOURCES


#: Each stage of a **task** and the role that sits in it, in pipeline order (``pipeline.TABLE``).
#: Whoever holds a cast asks :func:`stages_of` or :func:`role_of` instead: another kind has others.
STAGES: Mapping[str, str] = pipeline.CAST_ROLES

#: The perspectives of each reviewing stage of a **task**, in run order (:func:`perspectives_of`).
PERSPECTIVES: Mapping[str, Tuple[str, ...]] = pipeline.KIND_STAGES[pipeline.TASK].perspectives

#: The stage whose seat a reviewing stage's correctness seat must differ from.
DIFFERS_FROM: Mapping[str, str] = MappingProxyType({"design_review": "design", "review": "implement"})

#: The prompt guidance (``review_common`` role key) each perspective is given.
PERSPECTIVE_GUIDANCE: Mapping[str, str] = MappingProxyType(
    {name: row.guidance for name, row in CATALOG.items()}
)

#: The reviewer ``role`` a perspective prefers before falling back to ``general``.
_PREFERRED: Mapping[str, str] = MappingProxyType(
    {name: row.prefers for name, row in CATALOG.items() if row.prefers}
)

#: What each reviewing stage of a **task** may seat (design 2.2); the bench holds what is not seated.
CASTABLE: Mapping[str, Tuple[str, ...]] = MappingProxyType(
    {
        "design_review": (
            "correctness",
            "architecture",
            "security",
            "tests",
            "data",
            "performance",
            "docs",
        ),
        # The run order of a task's seats, the default ones first.
        "review": (
            "correctness",
            "callers",
            "tests",
            "architecture",
            "security",
            "docs",
            "data",
            "performance",
            "refactoring",
        ),
    }
)

#: The default perspectives of a **task** no cut removes.
REQUIRED_PERSPECTIVES: Tuple[str, ...] = ("correctness", "callers")

#: Why a cast from another home is refused.
ANOTHER_HOME = (
    "this workflow was started under another 2.0 home; run every stage under one home "
    "(native Windows and WSL are two homes)"
)


#: Why a cast is not written or replaced: its lock was held past the wait.
CAST_LOCKED = "the cast is being changed by another command; nothing was written: run this again"

#: How long a write waits for the cast lock: per holder, and in all.
LOCK_TIMEOUT = 5.0
LOCK_MAX_WAIT = 60.0


class CastError(Exception):
    """A cast that cannot be resolved, written or loaded; the CLI exits 2 with its text."""


class CastMoved(CastError):
    """:func:`replace` found another cast than the one the caller loaded; nothing was written."""


# --------------------------------------------------------------------------- availability


def no_detection(found: Any) -> str:
    """Why a provider whose adapter's ``detect`` returned ``found``, not a ``Detection``, is not installed."""
    return "its adapter returned no detection (%s)" % type(found).__name__


class Probe:
    """Asks each provider once whether it is installed and holds reading.

    Built on ``get_provider``; a test replaces :meth:`detect` and
    :meth:`enforcement`. A provider that cannot be loaded is not installed,
    nor is one whose ``detect`` raises or returns no ``Detection``.
    ``warnings`` is what ``start`` prints before resolving: none here.
    """

    def __init__(self) -> None:
        self._detected: Dict[str, Detection] = {}
        self._enforced: Dict[str, str] = {}
        self.warnings: List[str] = []

    def detect(self, provider: str) -> Detection:
        if provider not in self._detected:
            try:
                found = get_provider(provider).detect()
            except Exception as exc:
                found = Detection(False, error=str(exc))
            if not isinstance(found, Detection):
                # A user adapter's mistake: its CLI counts as not installed, as when detect raises.
                found = Detection(False, error=no_detection(found))
            self._detected[provider] = found
        return self._detected[provider]

    def enforcement(self, provider: str) -> str:
        if provider not in self._enforced:
            try:
                report = get_provider(provider).read_only_enforcement()
                self._enforced[provider] = str((report or {}).get("status") or "")
            except Exception as exc:
                self._enforced[provider] = "error: %s" % exc
        return self._enforced[provider]

    def failure_class(self, provider: str) -> str:
        """The failure class a seat of ``provider`` was skipped for (``fallbacks.jsonl``)."""
        if not self.detect(provider).installed:
            return FAILURE_MISSING
        return FAILURE_CRASH


#: How a provider preflight found refused reads in its detection error; display only.
PREFLIGHT_PREFIX = "preflight: "
#: How long each preflight probe may take.
PREFLIGHT_TIMEOUT = 60


class PreflightProbe(Probe):
    """A :class:`Probe` that also asks each installed provider whether its credential is accepted.

    ``auth_probe()`` runs once per provider in ``providers`` that is
    installed with no detection error, all in parallel, each within
    :data:`PREFLIGHT_TIMEOUT`. A provider whose credential is
    ``missing`` or ``rejected`` is then detected unavailable with the reason
    ``preflight: <status>``, so ``resolve`` skips its seats as it skips an
    uninstalled one; ``error`` keeps the provider, with a warning.
    """

    def __init__(self, providers: Sequence[str], timeout: int = PREFLIGHT_TIMEOUT) -> None:
        super().__init__()
        names: List[str] = []
        for name in providers:
            found = super().detect(name)
            if name not in names and found.installed and not found.error:
                names.append(name)
        self.probed: Dict[str, AuthProbe] = {}
        if names:
            with ThreadPoolExecutor(max_workers=min(len(names), 8)) as pool:
                self.probed = dict(
                    zip(names, pool.map(lambda name: _auth_probe(name, timeout), names), strict=True)
                )
        for name in names:
            found = self.probed[name]
            if found.status == AUTH_ERROR:
                self.warnings.append(
                    "preflight: %s could not be checked (%s); it is kept"
                    % (name, found.detail or "no detail")
                )

    def refused(self, provider: str) -> bool:
        """Whether the preflight found ``provider``'s credential missing or rejected."""
        probed = self.probed.get(provider)
        return probed is not None and probed.status in (AUTH_MISSING, AUTH_REJECTED)

    def failure_class(self, provider: str) -> str:
        if self.refused(provider):
            return FAILURE_AUTH
        return super().failure_class(provider)

    def detect(self, provider: str) -> Detection:
        found = super().detect(provider)
        probed = self.probed.get(provider)
        if probed is None or not self.refused(provider):
            return found
        return Detection(
            True,
            path=found.path,
            version=found.version,
            error="%s%s" % (PREFLIGHT_PREFIX, probed.status),
            authenticated=found.authenticated,
            auth_detail=found.auth_detail,
        )


def _auth_probe(name: str, timeout: int) -> AuthProbe:
    try:
        return get_provider(name).auth_probe(timeout)
    except Exception as exc:  # one provider that cannot be probed leaves the others to be
        return AuthProbe(AUTH_ERROR, "%s: %s" % (type(exc).__name__, exc))


def unavailable_reason(seat: config_v2.Seat, probe: Probe) -> str:
    """Why ``seat`` cannot sit now; "" when it can."""
    detection = probe.detect(seat.provider)
    if not detection.installed:
        return "%s is not installed%s" % (seat.provider, ": %s" % detection.error if detection.error else "")
    if detection.error:
        return "%s: %s" % (seat.provider, detection.error)
    if not roles_mod.role(seat.role).writes:
        status = probe.enforcement(seat.provider)
        if status not in HELD_ENFORCEMENT:
            return "%s does not hold a reading run read-only (enforcement: %s)" % (
                seat.provider,
                status or "unknown",
            )
    return ""


# --------------------------------------------------------------------------- resolution


class Resolution(NamedTuple):
    """What :func:`resolve` decided: the cast, what ``start`` warns about, and what refuses it."""

    cast: Dict[str, Any]
    warnings: List[str]
    #: Any entry makes ``start`` exit 2.
    problems: List[str]
    #: Each seat whose configured provider was unavailable and that sits on another vendor:
    #: ``stage``, ``seat``, ``from``, ``to``, ``failure_class`` and ``error``, as a
    #: ``fallbacks.jsonl`` line of phase ``preflight`` records them.
    replaced: Tuple[Dict[str, Any], ...] = ()
    #: Each seat skipped as unavailable, as text: ``problems`` repeats them after a refusal.
    skipped: Tuple[str, ...] = ()


def _seat_entry(seat: config_v2.Seat, name: Optional[str]) -> Dict[str, Any]:
    return {
        "name": name,
        "provider": seat.provider,
        "model": dict(seat.model) if seat.model else None,
        "count": 1,
        "required": False,
        "source": "default",
        "fallback": [],
        "est_cost": None,
        "from": seat.source,
        "options": dict(seat.options),
    }


def _stage(role: str, perspectives: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"role": role, "perspectives": perspectives}


#: A seat's identity in the configuration: its role and where it was written.
SeatKey = Tuple[str, str]


class _Picker:
    """The available seats of one role, and which of them are taken.

    With no ``probe`` every seat is available: the seats as the configuration
    asks for them. Each seat skipped is added to ``skipped`` as text and to
    ``why`` (when given) under its :data:`SeatKey`.
    """

    def __init__(
        self,
        seats: Sequence[config_v2.Seat],
        probe: Optional[Probe],
        skipped: List[str],
        why: Optional[Dict[SeatKey, str]] = None,
    ) -> None:
        self.seats: List[config_v2.Seat] = []
        for seat in seats:
            reason = unavailable_reason(seat, probe) if probe is not None else ""
            if reason:
                skipped.append("%s (%s) skipped: %s" % (seat.role, seat.source, reason))
                if why is not None:
                    why[(seat.role, seat.source)] = reason
            else:
                self.seats.append(seat)
        self.taken: List[int] = []

    def first(self, accept: Callable[[config_v2.Seat], bool], untaken: bool = False) -> Optional[int]:
        for index, seat in enumerate(self.seats):
            if untaken and index in self.taken:
                continue
            if accept(seat):
                return index
        return None

    def take(self, index: int) -> config_v2.Seat:
        self.taken.append(index)
        return self.seats[index]


#: The panel a reviewing stage borrows its correctness seat from when its own has no other vendor.
BORROWS_FROM: Mapping[str, str] = MappingProxyType({"design_review": "code_reviewer"})


class _Reviewers(NamedTuple):
    """The seats one reviewing stage takes."""

    #: ``(perspective, seat)``, one per perspective of the stage, in run order.
    seats: List[Tuple[str, config_v2.Seat]]
    #: True when the correctness seat shares the vendor it should differ from.
    lost: bool


def _choose_reviewers(
    names: Sequence[str], picker: _Picker, other: Optional[str], lender: Optional[_Picker] = None
) -> Optional[_Reviewers]:
    """The seats of the perspectives ``names``, whose first (correctness) seat should not be on ``other``;
    None with none."""
    if not picker.seats:
        return None

    def general(seat: config_v2.Seat) -> bool:
        return seat.perspective == config_v2.GENERAL_PERSPECTIVE

    def differs(seat: config_v2.Seat) -> bool:
        return other is None or seat.provider != other

    found = picker.first(lambda s: general(s) and differs(s))
    if found is None:
        found = picker.first(differs)
    borrowed: Optional[config_v2.Seat] = None
    if found is None and lender is not None and other is not None:
        lent = lender.first(lambda s: general(s) and differs(s))
        if lent is None:
            lent = lender.first(differs)
        if lent is not None:
            borrowed = lender.take(lent)
    lost = False
    if borrowed is not None:
        correctness_seat = borrowed
    elif found is None:
        lost = True
        found = picker.first(general)
        if found is None:
            found = 0
        correctness_seat = picker.take(found)
    else:
        correctness_seat = picker.take(found)
    chosen: List[Tuple[str, config_v2.Seat]] = [(names[0], correctness_seat)]
    for name in names[1:]:
        preferred = _PREFERRED[name]
        index = picker.first(lambda s, p=preferred: s.perspective == p, untaken=True)
        if index is None:
            index = picker.first(general, untaken=True)
        chosen.append((name, picker.take(index) if index is not None else correctness_seat))
    return _Reviewers(chosen, lost)


NEEDS_TWO_VENDORS = "release sweep needs two vendors (design 4.3); coverage is not deferrable"


def _on_two_vendors(names: Sequence[str], seats: Sequence[config_v2.Seat]) -> Optional[_Reviewers]:
    """Each perspective of ``names`` on each of the first two vendors of ``seats``; None with fewer than two.

    On one vendor, the seat of that perspective is taken before the general
    one, and either before any other.
    """
    vendors = list(dict.fromkeys(seat.provider for seat in seats))[:2]
    if len(vendors) < 2:
        return None
    chosen: List[Tuple[str, config_v2.Seat]] = []
    for name in names:
        wanted = (_PREFERRED.get(name, config_v2.GENERAL_PERSPECTIVE), config_v2.GENERAL_PERSPECTIVE)
        for vendor in vendors:
            own = [seat for seat in seats if seat.provider == vendor]
            ranked = [seat for perspective in wanted for seat in own if seat.perspective == perspective]
            chosen.append((name, (ranked or own)[0]))
    return _Reviewers(chosen, False)


def _reviewing_stage(
    stage: str, role: str, chosen: _Reviewers, against: Optional[str], warnings: List[str]
) -> Dict[str, Any]:
    """The cast entry of reviewing ``stage`` for the seats :func:`_choose_reviewers` chose.

    ``against`` is the stage whose vendor the correctness seat should differ
    from; None for a kind that writes nothing, whose seats record no ``vendor``.
    """
    entries: List[Dict[str, Any]] = []
    for name, seat in chosen.seats:
        entry = _seat_entry(seat, name)
        # A kind that writes nothing is never recast: its seats need no mark.
        entry["required"] = against is not None and name in REQUIRED_PERSPECTIVES
        if name == "correctness" and against is not None:
            vendor: Dict[str, Any] = {
                "differs_from": against,
                "diversity": "lost" if chosen.lost else "kept",
            }
            if chosen.lost:
                vendor["note"] = "only %s is available" % seat.provider
                warnings.append(
                    "%s: review diversity lost -- %s (the correctness seat shares the %s seat's vendor)"
                    % (stage, vendor["note"], against)
                )
            entry["vendor"] = vendor
        if name == "tests":
            entry["when"] = "code-changes"
        entries.append(entry)
    return _stage(role, entries)


def _replacement(
    stage: str, name: str, asked: config_v2.Seat, sat: config_v2.Seat, why: Dict[SeatKey, str], probe: Probe
) -> Optional[Dict[str, Any]]:
    """The ``replaced`` entry for a seat the configuration asked ``asked`` for and ``sat`` took;
    None when ``asked`` was available or ``sat`` is on its vendor."""
    reason = why.get((asked.role, asked.source))
    if not reason or asked.provider == sat.provider:
        return None
    return {
        "stage": stage,
        "seat": name,
        "from": {"provider": asked.provider, "model": dict(asked.model) if asked.model else None},
        "to": {"provider": sat.provider, "model": dict(sat.model) if sat.model else None},
        "failure_class": probe.failure_class(asked.provider),
        "error": reason,
    }


class _Seating:
    """The seats :func:`resolve` has given out so far, and what it has to say about them.

    The ``seat_*`` methods run in the order they are written: the reviewers
    differ from a seat that already sits, and the fix check may take one of
    theirs. ``problems`` and ``warnings`` are shown in the order they are added.
    """

    def __init__(self, view: config_v2.SeatView, kind: str, probe: Probe) -> None:
        self.view = view
        self.kind = kind
        self.probe = probe
        self.table = pipeline.KIND_STAGES[kind]
        used = {role for stage, role in self.table.stages.items() if stage not in pipeline.UNREFUSED_STAGES}
        self.problems = view.problems(used)
        self.warnings: List[str] = []
        self.skipped: List[str] = []
        self.why: Dict[SeatKey, str] = {}
        self.stages: Dict[str, Any] = {}
        #: By stage with one seat: the seat that sits, and the one asked for.
        self.chosen: Dict[str, config_v2.Seat] = {}
        self.asked: Dict[str, config_v2.Seat] = {}
        #: (stage, seat name, the seat asked for, the seat that sits).
        self.pairs: List[Tuple[str, str, config_v2.Seat, config_v2.Seat]] = []
        #: The review stage's correctness seat: the one that sits, and the one asked for.
        self.correctness: Optional[Tuple[config_v2.Seat, config_v2.Seat]] = None

    def _picker(self, role: str) -> _Picker:
        return _Picker(self.view.of(role), self.probe, self.skipped, self.why)

    def seat_single(self) -> None:
        """The stages of one seat."""
        for stage, role in self.table.stages.items():
            if stage in self.table.perspectives or stage in pipeline.UNREFUSED_STAGES:
                continue
            configured = self.view.of(role)
            picker = self._picker(role)
            if not picker.seats:
                self.problems.append("%s: no available %s seat" % (stage, role))
                continue
            seat = picker.take(0)
            self.chosen[stage] = seat
            self.asked[stage] = configured[0]
            self.pairs.append((stage, role, configured[0], seat))
            self.stages[stage] = _stage(role, [_seat_entry(seat, None)])

    def seat_reviewers(self) -> None:
        """The reviewing stages."""
        for stage, names in self.table.perspectives.items():
            if self.kind in pipeline.TWO_VENDOR_KINDS:
                self._seat_on_two_vendors(stage, names)
            else:
                self._seat_reviewing(stage, names)

    def _seat_on_two_vendors(self, stage: str, names: Sequence[str]) -> None:
        role = self.table.stages[stage]
        seated = _on_two_vendors(names, self._picker(role).seats)
        wanted = _on_two_vendors(names, self.view.of(role))
        if seated is None or wanted is None:
            self.problems.append(NEEDS_TWO_VENDORS)
            return
        self.stages[stage] = _reviewing_stage(stage, role, seated, None, self.warnings)
        self._pair(stage, seated, wanted)
        self.correctness = (seated.seats[0][1], wanted.seats[0][1])

    def _seat_reviewing(self, stage: str, names: Sequence[str]) -> None:
        role = self.table.stages[stage]
        lends = BORROWS_FROM.get(stage)
        writer = DIFFERS_FROM[stage] if DIFFERS_FROM[stage] in self.table.stages else None
        against = self.chosen.get(writer) if writer else None
        found = _choose_reviewers(
            names,
            self._picker(role),
            against.provider if against is not None else None,
            # Its own skips are the lending stage's to report.
            _Picker(self.view.of(lends), self.probe, [], self.why) if lends else None,
        )
        if found is None:
            self.problems.append("%s: no available %s seat" % (stage, role))
            return
        self.stages[stage] = _reviewing_stage(stage, role, found, writer, self.warnings)
        wanted_against = self.asked.get(writer) if writer else None
        wanted = _choose_reviewers(
            names,
            _Picker(self.view.of(role), None, []),
            wanted_against.provider if wanted_against is not None else None,
            _Picker(self.view.of(lends), None, []) if lends else None,
        )
        if wanted is not None:
            self._pair(stage, found, wanted)
            if stage == "review":
                self.correctness = (found.seats[0][1], wanted.seats[0][1])

    def _pair(self, stage: str, seated: _Reviewers, wanted: _Reviewers) -> None:
        for (name, seat), (_, want) in zip(seated.seats, wanted.seats, strict=True):
            self.pairs.append((stage, name, want, seat))

    def seat_fix_check(self) -> None:
        """The fix check, on the review correctness seat when no ``fix_checker`` seat can take it."""
        if "fix_check" not in self.table.stages or self.correctness is None:
            return
        role = self.table.stages["fix_check"]
        allowed = [seat for seat in self.view.of(role) if not self.view.is_refused(seat)]
        if not allowed:
            self.warnings.extend(
                "fix_check: %s; the review correctness seat checks the fixes" % problem
                for problem in self.view.problems((role,))
            )
        picker = _Picker(allowed, self.probe, self.skipped, self.why)
        correctness, correctness_asked = self.correctness
        checker = picker.take(0) if picker.seats else correctness
        self.pairs.append(("fix_check", role, allowed[0] if allowed else correctness_asked, checker))
        entry = _seat_entry(checker, None)
        if not picker.seats:
            entry["borrowed_from"] = "review"
        self.stages["fix_check"] = _stage(role, [entry])

    def configured_vendors(self) -> Set[str]:
        """Every vendor the configured cast itself sends code to."""
        return {want.provider for _, _, want, _ in self.pairs}

    def replacements(self, allow: Sequence[str]) -> List[Dict[str, Any]]:
        """``Resolution.replaced``; a move to a vendor nothing allows is a problem."""
        configured = self.configured_vendors()
        replaced: List[Dict[str, Any]] = []
        for stage, name, want, seat in self.pairs:
            entry = _replacement(stage, name, want, seat, self.why, self.probe)
            if entry is None:
                continue
            replaced.append(entry)
            if seat.provider not in allow and seat.provider not in configured:
                self.problems.append(
                    "%s %s: %s is unavailable (%s); the seat would move to %s, "
                    "which providers.fallback_allow does not allow"
                    % (stage, name, want.provider, entry["error"], seat.provider)
                )
        return replaced

    def warn_of_missing_credentials(self) -> None:
        for stage in self.table.stages:
            for entry in (self.stages.get(stage) or {}).get("perspectives") or []:
                detection = self.probe.detect(str(entry["provider"]))
                if detection.authenticated == "missing":
                    self.warnings.append(
                        "%s: %s reports no credentials (%s); a run may fail to authenticate"
                        % (stage, entry["provider"], detection.auth_detail or "authentication missing")
                    )


def resolve(
    loaded: LoadedConfig, workflow: str, probe: Optional[Probe] = None, kind: str = pipeline.TASK
) -> Resolution:
    """The default cast of a ``kind`` workflow from ``loaded``, or why there is none.

    Every seat problem ``config_v2.seats`` reports for a role the cast uses
    is a problem; so is a stage with no available seat. Starts no CLI beyond
    what ``Provider.detect`` and ``read_only_enforcement`` read.

    ``replaced`` pairs each seat with the one the configuration asks for --
    the same choice with every seat available -- by stage and perspective. A
    seat moved to another vendor, whatever made its own unavailable
    (``auth``, ``missing``, ``crash``), is a problem when ``fallback_allow``
    does not name that vendor and no seat of the configured cast is already
    on it: the allowlist is what decides where code goes when a provider
    fails, and a vendor the configured cast seats already receives the code.

    The fix check is no reason to refuse: with no ``fix_checker`` seat that is
    available and allowed by the configuration, the review correctness seat
    takes it.

    A kind of ``pipeline.TWO_VENDOR_KINDS`` seats each perspective twice, on the
    first two vendors with an available seat, and one vendor is a problem.
    """
    probe = probe or Probe()
    view = config_v2.seats(loaded)
    allow = fallback_allow(loaded, kind)
    seating = _Seating(view, kind, probe)
    seating.seat_single()
    seating.seat_reviewers()
    seating.seat_fix_check()
    replaced = seating.replacements(allow)
    seating.warn_of_missing_credentials()
    table, stages = seating.table, seating.stages
    problems, warnings = seating.problems, seating.warnings
    if problems:
        problems.extend(seating.skipped)
    for stage in stages:
        for entry in stages[stage]["perspectives"]:
            entry["fallback"] = _fallbacks(view, probe, table.stages[stage], str(entry["provider"]), allow)
    cast: Dict[str, Any] = {
        "schema": SCHEMA,
        "kind": kind,
        "workflow": workflow,
        "written_at": None,
        "written_by": "start",
        "status": "ok",
        "judge_points": {"pre": None, "post": None},
        "ceiling": None,
        "est_total": None,
        "cuts": [],
        "stages": {stage: stages[stage] for stage in table.stages if stage in stages},
    }
    if kind == pipeline.TASK:
        cast.update(mandatory_est=None, infeasible_ack=None, over_ceiling=None, gaps=[], host=[])
        seated_vendors = {seat.provider for _, _, _, seat in seating.pairs}
        architect = seating.chosen.get("design")
        judge = _judge_seat(loaded, view, probe, architect, seated_vendors, warnings)
        approver = _approver_seat(loaded, view, probe, architect, seated_vendors, warnings)
        bench: Dict[str, Any] = {"judge": judge, "approver": approver}
        vendors = seating.configured_vendors()
        for stage in table.perspectives:
            if stage in stages:
                bench[stage] = _bench(view, probe, seating.why, stage, stages[stage], allow, vendors)
        cast["bench"] = bench
    return Resolution(cast, warnings, problems, tuple(replaced), tuple(seating.skipped))


def _bench(
    view: config_v2.SeatView,
    probe: Probe,
    why: Dict[SeatKey, str],
    stage: str,
    seated: Dict[str, Any],
    allow: Sequence[str],
    configured_vendors: Set[str],
) -> Dict[str, Any]:
    """A seat for every perspective of :data:`CASTABLE` that ``stage`` does not seat, by perspective.

    The only seats a later point may add: nothing is probed after
    ``start``. Chosen as ``_choose_reviewers`` chooses one, but from the whole
    panel -- the matching role, a general seat, the correctness seat -- and held
    to the allowlist as the cast's own seats are. One that would move to a
    vendor not allowed is ``{"refused": why}``, which refuses no ``start``.
    """
    role = str(seated["role"])
    correctness = seated["perspectives"][0]

    def pick(name: str, given: Optional[Probe]) -> Optional[config_v2.Seat]:
        picker = _Picker(view.of(role), given, [])
        for wanted in (_PREFERRED.get(name), config_v2.GENERAL_PERSPECTIVE):
            index = picker.first(lambda seat, p=wanted: seat.perspective == p) if wanted else None
            if index is not None:
                return picker.take(index)
        return None

    bench: Dict[str, Any] = {}
    names = {seat["name"] for seat in seated["perspectives"]}
    for name in CASTABLE[stage]:
        if name in names:
            continue
        seat, asked = pick(name, probe), pick(name, None)
        provider = seat.provider if seat is not None else str(correctness["provider"])
        moved = asked is not None and asked.provider != provider
        if asked is not None and moved and provider not in allow and provider not in configured_vendors:
            bench[name] = {
                "refused": "%s is unavailable (%s); the seat would move to %s, which "
                "providers.fallback_allow does not allow"
                % (asked.provider, why.get((asked.role, asked.source)) or "no seat", provider)
            }
            continue
        if seat is not None:
            entry = _seat_entry(seat, name)
        else:
            kept = ("provider", "model", "from", "options")
            entry = dict(_seat_entry(view.of(role)[0], name), **{key: correctness[key] for key in kept})
        entry["fallback"] = _fallbacks(view, probe, role, provider, allow)
        bench[name] = entry
    return bench


#: The role the casting judge is launched as, and where a configuration seats it.
JUDGE_ROLE = "judge_cast"
JUDGE_SOURCE = "roles.%s" % JUDGE_ROLE


def _judge_seat(
    loaded: LoadedConfig,
    view: config_v2.SeatView,
    probe: Probe,
    architect: Optional[config_v2.Seat],
    vendors: Set[str],
    warnings: List[str],
) -> Dict[str, Any]:
    """The seat of the casting judge (``cast_judge``), or ``{"refused": why}``, which refuses no ``start``.

    ``roles.judge_cast``, else the architect's seat on its provider's light
    model: a configuration that never named a judge must not send the plan to
    another vendor. Nor may a project file, which is read without asking: its
    seat on a vendor outside ``vendors``, the ones the cast already uses, is
    ignored, and the global file's own ``roles.judge_cast`` stays in force.
    """
    seat = next((s for s in view.of(JUDGE_ROLE) if s.source == JUDGE_SOURCE), None)
    if seat is not None and seat.layer == "project" and seat.provider not in vendors:
        warnings.append(
            "%s names %s in the project file, a vendor the cast does not use: ignored"
            % (JUDGE_SOURCE, seat.provider or "no provider")
        )
        seat = None
        own = loaded.without_project()
        if own is not None:
            alone = config_v2.seats(own)
            seat = next((s for s in alone.of(JUDGE_ROLE) if s.source == JUDGE_SOURCE), None)
            if seat is not None:
                view = alone  # its refusals are the ones about this seat
    if seat is None:
        if architect is None:
            return {"refused": "there is no architect seat to run it on"}
        family = presets.light_family(architect.provider)
        seat = architect._replace(model={"family": family}) if family else architect
    if view.is_refused(seat):
        return {"refused": view.reason(seat)}
    why = unavailable_reason(seat._replace(role=JUDGE_ROLE), probe)
    return {"refused": why} if why else _seat_entry(seat, None)


def judge_seat(cast: Mapping[str, Any]) -> Dict[str, Any]:
    """The bench's judge: a seat, ``{"refused": why}``, or ``{}`` for a cast with no bench."""
    bench = cast.get("bench")
    found = bench.get("judge") if isinstance(bench, dict) else None
    return found if isinstance(found, dict) else {}


#: The role the approver of a delegated approval is launched as, and where a configuration seats it.
APPROVER_ROLE = "approver"
APPROVER_SOURCE = "roles.%s" % APPROVER_ROLE


def _approver_seat(
    loaded: LoadedConfig,
    view: config_v2.SeatView,
    probe: Probe,
    architect: Optional[config_v2.Seat],
    vendors: Set[str],
    warnings: List[str],
) -> Dict[str, Any]:
    """The seat of the approver (``approver``), or ``{"refused": why}``, which refuses no ``start``.

    The global configuration's ``roles.approver``; else its first seat on a
    model other than the architect's, a design reviewer's before any other,
    on a vendor of ``vendors``, the ones the cast already uses; else its
    architect's own seat, when that is on such a vendor too. Any of them is
    marked ``same_as_architect`` when it is on the cast's ``architect``'s
    model. The fix checker's seat is never taken: its model is a light one. A
    project file has no say: it comes with the branch whose plan is approved.
    """
    if any(s.source == APPROVER_SOURCE and s.layer == "project" for s in view.of(APPROVER_ROLE)):
        warnings.append("%s in the project file is ignored: set it in the global config" % APPROVER_SOURCE)
    own = loaded.without_project()
    if own is None:
        return {"refused": "the global configuration cannot be read without the project's"}
    alone = config_v2.seats(own)

    def runs_on(seat: config_v2.Seat) -> Tuple[str, Dict[str, Any]]:
        # Without the effort: the same model at another one is still the same model.
        return seat.provider, {key: value for key, value in (seat.model or {}).items() if key != "effort"}

    def is_architects(seat: config_v2.Seat) -> bool:
        return architect is not None and runs_on(seat) == runs_on(architect)

    def entry(seat: config_v2.Seat) -> Dict[str, Any]:
        # ``counted``: whether the estimate holds its run, which only this level makes.
        counted = loaded.gate_level() == approval.DELEGATING_LEVEL
        return dict(_seat_entry(seat, None), same_as_architect=is_architects(seat), counted=counted)

    def seated(seat: config_v2.Seat) -> Dict[str, Any]:
        if alone.is_refused(seat):
            return {"refused": alone.reason(seat)}
        why = unavailable_reason(seat._replace(role=APPROVER_ROLE), probe)
        return {"refused": why} if why else entry(seat)

    named = next((s for s in alone.of(APPROVER_ROLE) if s.source == APPROVER_SOURCE), None)
    if named is not None:
        return seated(named)
    reviewers = alone.of("design_reviewer")
    for seat in [*reviewers, *(s for s in alone.seats if s not in reviewers)]:
        if seat.role == "fix_checker" or seat.provider not in vendors:
            continue
        if is_architects(seat) or alone.is_refused(seat):
            continue
        if not unavailable_reason(seat._replace(role=APPROVER_ROLE), probe):
            return entry(seat)
    own_architect = next(iter(alone.of("architect")), None)
    if own_architect is None:
        return {"refused": "the global configuration has no architect seat to run it on"}
    if own_architect.provider not in vendors:
        return {
            "refused": "the global configuration's architect is on %s, a vendor the cast does not use"
            % (own_architect.provider or "no provider")
        }
    return seated(own_architect)


def lost_design_reviewers(own: LoadedConfig, loaded: LoadedConfig) -> List[str]:
    """Where ``own``, the global configuration alone, seats each design reviewer ``loaded`` no longer has.

    One moved to another provider, model, options or perspective is lost too;
    one ``loaded`` only adds is not looked at. For ``delegation.bar``.
    """

    def key(seat: config_v2.Seat) -> Tuple[Any, ...]:
        return (seat.provider, seat.model or {}, seat.options, seat.perspective)

    left = [key(seat) for seat in config_v2.seats(loaded).of("design_reviewer")]
    lost: List[str] = []
    for seat in config_v2.seats(own).of("design_reviewer"):
        if key(seat) in left:
            left.remove(key(seat))
        else:
            lost.append(seat.source)
    return lost


def approver_seat(cast: Mapping[str, Any]) -> Dict[str, Any]:
    """The bench's approver: a seat, ``{"refused": why}``, or ``{}`` for a cast with no bench."""
    bench = cast.get("bench")
    found = bench.get(APPROVER_ROLE) if isinstance(bench, dict) else None
    return found if isinstance(found, dict) else {}


def has_bench(cast: Mapping[str, Any]) -> bool:
    """Whether casting may change ``cast``: a task's, with a bench. Any other finishes as it is."""
    return kind_of(cast) == pipeline.TASK and isinstance(cast.get("bench"), dict)


def bench_seat(cast: Mapping[str, Any], stage: str, name: str) -> Dict[str, Any]:
    """The bench's entry for perspective ``name`` of ``stage``: a seat, ``{"refused": why}``, or ``{}``."""
    bench = cast.get("bench")
    found = bench.get(stage) if isinstance(bench, dict) else None
    entry = found.get(name) if isinstance(found, dict) else None
    return entry if isinstance(entry, dict) else {}


def bench_refusals(cast: Mapping[str, Any], level: str) -> List[str]:
    """One line per perspective the bench could not seat, and for a judge or an approver it could not,
    for ``start``. The approver's only at the ``gates.level`` that delegates: no other runs one."""
    judge, approver = judge_seat(cast).get("refused"), approver_seat(cast).get("refused")
    lines = ["the casting judge does not run: %s" % judge] if judge else []
    if approver and level == approval.DELEGATING_LEVEL:
        lines.append("the approver does not run, so every design is yours to approve: %s" % approver)
    return lines + [
        "%s %s cannot be added: %s" % (stage, name, entry["refused"])
        for stage in CASTABLE
        for name in CASTABLE[stage]
        for entry in [bench_seat(cast, stage, name)]
        if entry.get("refused")
    ]


def fallback_allow(loaded: LoadedConfig, kind: str = pipeline.TASK) -> List[str]:
    """The vendors a failed run may be handed to: ``providers.fallback_allow``, global config only.

    Unset, it is every vendor the configuration seats in a role a cast of ``kind``
    seats (design 8.1), in the order they are first named: a role no stage
    runs (a judge's, the approver's) hands no code anywhere, so the vendor
    its built-in default names is not one. A project file's value never
    reaches ``loaded.data`` (``config_trust.GLOBAL_ONLY_KEYS``).
    """
    block = loaded.data.get("providers")
    given = block.get("fallback_allow") if isinstance(block, dict) else None
    if isinstance(given, list):
        names = [str(name) for name in given if isinstance(name, str) and name]
    else:
        roles = _cast_roles(kind)
        seated = config_v2.seats(loaded).seats
        names = [seat.provider for seat in seated if seat.provider and seat.role in roles]
    return list(dict.fromkeys(names))


def _cast_roles(kind: str) -> Set[str]:
    """Every role a stage of a ``kind`` cast may seat, a borrowed panel's included."""
    stages = pipeline.KIND_STAGES[kind].stages
    return set(stages.values()) | {role for stage, role in BORROWS_FROM.items() if stage in stages}


def preflight_enabled(loaded: LoadedConfig) -> bool:
    """``providers.preflight`` (global config only): whether ``start`` probes credentials first."""
    block = loaded.data.get("providers")
    return not (isinstance(block, dict) and block.get("preflight") is False)


def preflight_probe(
    loaded: LoadedConfig, timeout: int = PREFLIGHT_TIMEOUT, kind: str = pipeline.TASK
) -> PreflightProbe:
    """A :class:`PreflightProbe` of every provider a stage of a ``kind`` cast could seat."""
    view = config_v2.seats(loaded)
    roles = _cast_roles(kind)
    return PreflightProbe([seat.provider for seat in view.seats if seat.role in roles], timeout)


def allowlist_line(loaded: LoadedConfig) -> str:
    """What ``start`` prints about where code may go on a failure (:func:`allowlist_text`)."""
    return allowlist_text(fallback_allow(loaded))


def allowlist_text(allow: Sequence[str]) -> str:
    """What ``start`` and ``status`` print about where code may go on a failure."""
    if not allow:
        return "code may be sent to: no provider on failure (providers.fallback_allow is empty)"
    return "code may be sent to: %s on failure" % ", ".join(allow)


def _fallbacks(
    view: config_v2.SeatView, probe: Probe, role: str, provider: str, allow: Sequence[str]
) -> List[Dict[str, Any]]:
    """A seat's ``fallback[]``: per allowed vendor other than its own, in allow order,
    the first available seat of the same role on it, else the first of the same mode.

    A writing role's candidate also passes ``writing_seat_problems`` with no
    options (a fallback run carries none); a reading role's is held to reading
    (``unavailable_reason``). A seat the configuration refuses is never one.
    """
    row = roles_mod.role(role)
    found: List[Dict[str, Any]] = []
    for vendor in allow:
        if vendor == provider:
            continue
        pick: Optional[config_v2.Seat] = None
        for same_role in (True, False):
            for seat in view.seats:
                if seat.provider != vendor or (seat.role == role) != same_role:
                    continue
                if not same_role and roles_mod.role(seat.role).mode != row.mode:
                    continue
                if view.is_refused(seat):
                    continue
                if unavailable_reason(seat._replace(role=role), probe):
                    continue
                if row.writes and config_v2.writing_seat_problems(role, vendor, {}):
                    continue
                pick = seat
                break
            if pick is not None:
                break
        if pick is not None:
            found.append(
                {"provider": vendor, "model": dict(pick.model) if pick.model else None, "from": pick.source}
            )
    return found


def diversity_notes(cast: Dict[str, Any], workspace: Optional[ws.Workspace] = None) -> List[str]:
    """One line per correctness seat that lost review diversity, for ``status`` and ``accept``.

    With ``workspace``, also one per ``fallbacks.jsonl`` line whose switch
    left every review seat on the writing seat's vendor (``diversity: lost``).
    """
    notes = []
    for stage in perspectives_of(cast):
        for entry in _perspectives(cast, stage):
            vendor = entry.get("vendor")
            if isinstance(vendor, dict) and vendor.get("diversity") == "lost":
                notes.append("%s %s: diversity lost (%s)" % (stage, entry.get("name"), vendor.get("note")))
    if workspace is not None:
        for line in ws.read_jsonl(workspace.fallbacks_path):
            if line.get("diversity") != "lost":
                continue
            to = line.get("to") if isinstance(line.get("to"), dict) else {}
            notes.append(
                "%s %s: diversity lost after a fallback to %s (%s)"
                % (
                    line.get("stage"),
                    line.get("seat"),
                    (to or {}).get("provider"),
                    line.get("phase") or "run",
                )
            )
    return notes


# --------------------------------------------------------------------------- the file


def cast_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.dir, FILE)


def test_commands_path(workspace: ws.Workspace) -> str:
    return os.path.join(workspace.execution_dir, TEST_COMMANDS_FILE)


def write(
    workspace: ws.Workspace,
    cast: Dict[str, Any],
    test_commands: Sequence[Sequence[str]],
    store: home_state.Store,
) -> Dict[str, str]:
    """Write ``cast.json`` and the frozen test commands once, and record both digests in the home.

    ``CastError`` when the workflow already has a cast, or the cast lock is
    not acquired (nothing is written then). If the home refuses the record,
    both files are removed again, so no cast is left without its digest.
    Returns the digests recorded (file name -> sha256).
    """
    path = cast_path(workspace)
    commands_path = test_commands_path(workspace)
    workspace.ensure()
    with _cast_lock(workspace, store) as lock:
        if not lock.acquired:
            raise CastError(CAST_LOCKED)
        if os.path.lexists(path):
            raise CastError("the workflow already has %s" % workspace.relative(path))
        written = dict(cast, written_at=ws.utcnow())
        ws.write_json(path, written)
        ws.write_json(commands_path, {"schema": SCHEMA, "commands": [list(c) for c in test_commands]})
        digests = {
            FILE: home_state.file_sha256(path) or "",
            TEST_COMMANDS_FILE: home_state.file_sha256(commands_path) or "",
        }
        try:
            home_state.record_workflow(store, workspace.workflow, digests)
        except home_state.HomeStateError:
            for leftover in (path, commands_path):
                try:
                    ws.remove_file(leftover)
                except OSError:
                    pass
            raise
    return digests


def sha_of(cast: Mapping[str, Any]) -> str:
    """The sha256 of the file ``ws.write_json`` writes for ``cast``: which cast a stage loaded."""
    return hashlib.sha256(ws.json_text(cast).encode("utf-8")).hexdigest()


def _cast_lock(workspace: ws.Workspace, store: home_state.Store) -> ws.owned_lock:
    return ws.owned_lock(store.cast_lock_path(workspace.workflow), LOCK_TIMEOUT, LOCK_MAX_WAIT)


def check_lock(workspace: ws.Workspace, store: home_state.Store) -> None:
    """``CastError`` when the cast lock cannot be had: asked before a paid run whose answer
    :func:`replace` could not store."""
    with _cast_lock(workspace, store) as lock:
        if not lock.acquired:
            raise CastError(CAST_LOCKED)


def _changed_after_start(workspace: ws.Workspace, path: str) -> str:
    return "%s was changed after start: its digest differs from the one in the 2.0 home" % (
        workspace.relative(path)
    )


def replace(
    workspace: ws.Workspace,
    store: home_state.Store,
    cast: Dict[str, Any],
    expected_sha: str,
    before: Optional[Callable[[str], None]] = None,
) -> str:
    """Replace ``cast.json`` with ``cast`` and re-pin it in the home; the new sha.

    The one way a cast changes after ``start``. Under the cast lock:
    the file must still be ``expected_sha`` (:class:`CastMoved`); a replace
    that was cut short is finished; ``before(new_sha)`` may refuse by
    raising; the new sha is recorded as pending, the file replaced through
    ``ws.write_json`` (so the journal has it), and the pending sha promoted.
    ``load`` accepts the recorded and the pending sha, and the recorded one
    is always the file's once the first check has passed, so a crash at any
    point leaves a cast that loads.

    The lock order is cast, then records: nothing takes the cast lock while
    it holds the records lock. ``CastError`` with nothing written when the
    lock is not acquired, or when ``load`` would refuse ``cast``'s shape.
    """
    path = cast_path(workspace)
    workflow = workspace.workflow
    with _cast_lock(workspace, store) as lock:
        if not lock.acquired:
            raise CastError(CAST_LOCKED)
        current = home_state.file_sha256(path)
        if current is None or current != expected_sha:
            raise CastMoved("the cast was changed while this command ran: run it again")
        accepted = home_state.cast_digests(store, workflow, FILE)
        if accepted is None:
            raise CastError(ANOTHER_HOME)
        if current not in accepted:
            raise CastError(_changed_after_start(workspace, path))
        if current != accepted[0]:
            home_state.promote_cast(store, workflow, FILE, current)
        problems = shape_problems(cast)
        if problems:
            raise CastError("; ".join(problems))
        new_sha = sha_of(cast)
        if before is not None:
            before(new_sha)
        if new_sha == current:
            return current
        home_state.begin_cast_change(store, workflow, new_sha)
        ws.write_json(path, cast)
        home_state.promote_cast(store, workflow, FILE, new_sha)
    return new_sha


def _accepted_digests(workspace: ws.Workspace, store: home_state.Store, name: str) -> Tuple[str, ...]:
    if name == FILE:
        accepted = home_state.cast_digests(store, workspace.workflow, name)
        if accepted is None:
            raise CastError(ANOTHER_HOME)
        return accepted
    recorded = home_state.workflow_digests(store, workspace.workflow)
    if recorded is None or name not in recorded:
        raise CastError(ANOTHER_HOME)
    return (recorded[name],)


def _verified_json(workspace: ws.Workspace, store: home_state.Store, name: str, path: str) -> Any:
    """The JSON of ``path``, parsed from the very bytes checked against the home's digest.

    Read once: hashing one read and parsing another would let a process that
    can write the repository swap the file between the two. The cast may
    also be the pending one of a :func:`replace`; one that finished between
    the read of the digests and the file's is no mismatch, so both are read
    once more before refusing. ``CastError`` when this home has no digest
    for it (:data:`ANOTHER_HOME`), or when the bytes are not the ones
    recorded. None when they are, but do not parse.
    """
    for _attempt in range(2 if name == FILE else 1):
        accepted = _accepted_digests(workspace, store, name)
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            continue
        if hashlib.sha256(data).hexdigest() in accepted:
            try:
                return json.loads(data.decode("utf-8-sig"))
            except ValueError:
                return None
    raise CastError(_changed_after_start(workspace, path))


def _perspectives(cast: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    stages = cast.get("stages")
    entry = stages.get(stage) if isinstance(stages, dict) else None
    found = entry.get("perspectives") if isinstance(entry, dict) else None
    return [seat for seat in found if isinstance(seat, dict)] if isinstance(found, list) else []


def kind_of(cast: Mapping[str, Any]) -> str:
    """The cast's kind; ``task`` for the ``{}`` a workflow without one reads as:
    :func:`load` refuses a cast that names none."""
    kind = cast.get("kind")
    return pipeline.TASK if kind is None else str(kind)


def _table_of(cast: Mapping[str, Any]) -> pipeline.KindStages:
    table = pipeline.KIND_STAGES.get(kind_of(cast))
    if table is None:
        raise CastError("unknown kind %r" % kind_of(cast))
    return table


def stages_of(cast: Mapping[str, Any]) -> Mapping[str, str]:
    """The stages of the cast's kind and the role that sits in each, in pipeline order."""
    return _table_of(cast).stages


def perspectives_of(cast: Mapping[str, Any]) -> Mapping[str, Tuple[str, ...]]:
    """The reviewing stages of the cast's kind and the default perspectives of each, in run order."""
    return _table_of(cast).perspectives


def role_of(cast: Mapping[str, Any], stage: str) -> str:
    """The role that sits in ``stage`` of the cast; :class:`CastError` for a stage its kind has not."""
    role = stages_of(cast).get(stage)
    if role is None:
        raise CastError("unknown stage %r" % stage)
    return role


def shape_problems(cast: Any) -> List[str]:
    """What is wrong with a cast read from disk, before anything runs from it.

    Every stage of its kind must be there. A cast of any kind but ``task``
    only reviews: a stage of it whose role runs in another mode refuses it,
    whatever the stage is called.
    """
    if not isinstance(cast, dict):
        return ["cast.json is not a JSON object"]
    if cast.get("schema") != SCHEMA:
        return ["cast.json has schema %r; this version reads schema %d" % (cast.get("schema"), SCHEMA)]
    stages = cast.get("stages")
    if not isinstance(stages, dict):
        return ["cast.json has no stages"]
    kind = cast.get("kind")
    if not isinstance(kind, str) or kind not in pipeline.KIND_STAGES:
        return ["cast.json has the unknown kind %r" % kind]
    problems: List[str] = []
    if kind != pipeline.TASK:
        for stage, entry in stages.items():
            named = entry.get("role") if isinstance(entry, dict) else None
            row = roles_mod.ROLES.get(named) if isinstance(named, str) else None
            if row is None or row.mode != roles_mod.MODE_REVIEW:
                problems.append(
                    "cast.json: a %s cast only reviews; stage %s names %r, which is no reviewing role"
                    % (kind, stage, named)
                )
    for stage, role in pipeline.KIND_STAGES[kind].stages.items():
        entry = stages.get(stage)
        if not isinstance(entry, dict):
            problems.append("cast.json: stage %s is missing" % stage)
            continue
        named = entry.get("role")
        row = roles_mod.ROLES.get(named) if isinstance(named, str) else None
        if row is None or not row.launched:
            problems.append("cast.json: stage %s names %r, which is not a launched role" % (stage, named))
        elif named != role or row.mode != roles_mod.ROLES[role].mode:
            problems.append(
                "cast.json: stage %s names %s (mode %s); it takes %s (mode %s)"
                % (stage, named, row.mode, role, roles_mod.ROLES[role].mode)
            )
        seats = _perspectives(cast, stage)
        if not seats:
            problems.append("cast.json: stage %s has no seat" % stage)
        for seat in seats:
            if seat.get("source") not in accepted_sources(kind):
                problems.append(
                    "cast.json: a %s seat has source %r; a %s cast runs only %s seats"
                    % (stage, seat.get("source"), kind, ", ".join(accepted_sources(kind)))
                )
            if not isinstance(seat.get("provider"), str) or not seat.get("provider"):
                problems.append("cast.json: a %s seat names no provider" % stage)
    return problems


def load(workspace: ws.Workspace, store: home_state.Store) -> Dict[str, Any]:
    """The workflow's cast, after every check; ``CastError`` naming the first that fails.

    Refused: no cast; no digest in this home (:data:`ANOTHER_HOME`); a digest
    that differs; a wrong schema; an unknown kind; a missing stage; a stage role that is not
    the launched ``ROLES`` row of that stage's mode; a seat whose source is
    not in :func:`accepted_sources`.
    """
    path = cast_path(workspace)
    if not os.path.lexists(path):
        raise CastError("no cast for workflow %s: run start first" % workspace.workflow)
    data = _verified_json(workspace, store, FILE, path)
    problems = shape_problems(data)
    if problems:
        raise CastError("; ".join(problems))
    return data


def load_test_commands(workspace: ws.Workspace, store: home_state.Store) -> List[List[str]]:
    """The commands ``start`` froze, after their digest is checked; ``CastError`` otherwise."""
    path = test_commands_path(workspace)
    data = _verified_json(workspace, store, TEST_COMMANDS_FILE, path)
    commands = data.get("commands") if isinstance(data, dict) else None
    if not isinstance(commands, list) or not all(
        isinstance(c, list) and c and all(isinstance(w, str) and w for w in c) for c in commands
    ):
        raise CastError("%s holds no usable commands" % workspace.relative(path))
    return [list(c) for c in commands]


def seats(cast: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    """The seats of ``stage`` in run order, from a cast :func:`load` returned."""
    role_of(cast, stage)  # refuses a stage the cast's kind has not
    return _perspectives(cast, stage)


def seat_label(seat: Dict[str, Any]) -> str:
    """One seat as ``start`` and ``status`` print it: provider/model family, then its effort and its name
    when it has them."""
    model = seat.get("model") if isinstance(seat.get("model"), dict) else {}
    family = (model or {}).get("family") or (model or {}).get("id") or "default"
    effort = " %s" % (model or {})["effort"] if (model or {}).get("effort") else ""
    name = " (%s)" % seat["name"] if seat.get("name") else ""
    return "%s/%s%s%s" % (seat.get("provider"), family, effort, name)


def reviewer_of(stage: str, seat: Dict[str, Any], kind: str = pipeline.TASK) -> Dict[str, Any]:
    """The reviewer dict ``review_fanout.run_reviews`` takes for one seat of a reviewing stage.

    ``id`` is ``<provider>-<perspective>``; ``role`` is the perspective's
    prompt guidance; ``seat_role`` the stage's ``ROLES`` row in a cast of
    ``kind``, which the run is launched as; ``fallback`` the seat's ``fallback[]`` (``fallback.py``).
    """
    name = str(seat.get("name") or "")
    return {
        "id": "%s-%s" % (seat.get("provider"), name),
        "provider": seat.get("provider"),
        "model": seat.get("model"),
        "options": seat.get("options") or {},
        "role": PERSPECTIVE_GUIDANCE.get(name, "general"),
        "seat_role": pipeline.KIND_STAGES[kind].stages[stage],
        "perspective": name,
        "fallback": [dict(entry) for entry in seat.get("fallback") or [] if isinstance(entry, dict)],
    }
