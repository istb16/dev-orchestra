"""``cast.json``: the seats every stage of a workflow runs, decided once at ``start``.

1.x read its reviewers and roles from the configuration at every command, so
a configuration edited mid-workflow -- or a project file arriving with a
branch -- changed who reviewed what between two rounds of one workflow. 2.0
decides the cast once: ``start`` resolves it from the configuration here,
writes it with its digest in the 2.0 home (``home_state``), and every stage
reads its seats from it through :func:`load` and nowhere else. A test
(T2-N8) fails if any other module reads the seat configuration.

The shape is a subset of design 3.1 with every 3.1 key present, empty or
null, so the later tasks fill keys without a migration. T2 writes only the
default cast: every seat is ``source: default``, and :func:`load` refuses any
other source (``ACCEPTED_SOURCES``), so a cast edited to name a ``judge:pre``
or ``host`` seat runs nothing.

Resolution (T2 plan, "cast.json: shape and resolution"):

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
- fix check (T5): the first available ``fix_checker`` seat, else the review
  correctness seat. A cast written before the stage existed has none and
  still loads (``pipeline.OPTIONAL_STAGES``, ``fix_check.seat_of``).

A seat is available when its CLI is installed with no detection error, and a
reviewer only when its read-only enforcement is held. ``authenticated ==
"missing"`` is a warning, not a refusal; ``start``'s :class:`PreflightProbe`
(T4) makes a provider whose credential is refused unavailable; a seat that
then moves to a vendor :func:`fallback_allow` does not name refuses the
cast, as a failed run may not be handed there either. When no seat of
another vendor is available the correctness seat records ``diversity:
lost`` with ``only <vendor> is available``, and ``start`` warns. Panel
trimming (``optimization``) and seats chosen by rule or judge are left out on
purpose. A cast's ``kind`` (absent: ``task``) says which stages and review
perspectives it has (``pipeline.KIND_STAGES``).

Each seat's ``fallback[]`` (T4) lists where a failed run of it may be handed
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

from . import config_v2, home_state, pipeline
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

SCHEMA = 1
FILE = "cast.json"
#: Where ``start`` freezes the global ``tests.commands``, beside the run's other inputs.
TEST_COMMANDS_FILE = "test-commands.json"

#: The seat sources :func:`load` runs; T2 writes nothing else.
ACCEPTED_SOURCES: Tuple[str, ...] = ("default",)

#: Each stage of a **task** and the role that sits in it, in pipeline order (``pipeline.TABLE``).
#: Whoever holds a cast asks :func:`stages_of` or :func:`role_of` instead: another kind has others.
STAGES: Mapping[str, str] = pipeline.CAST_ROLES

#: The perspectives of each reviewing stage of a **task**, in run order (:func:`perspectives_of`).
PERSPECTIVES: Mapping[str, Tuple[str, ...]] = pipeline.KIND_STAGES[pipeline.TASK].perspectives

#: The stage whose seat a reviewing stage's correctness seat must differ from.
DIFFERS_FROM: Mapping[str, str] = MappingProxyType({"design_review": "design", "review": "implement"})

#: The prompt guidance (``review_common`` role key) each perspective is given.
PERSPECTIVE_GUIDANCE: Mapping[str, str] = MappingProxyType(
    {
        "correctness": "general",
        "architecture": "architecture",
        "callers": "callers",
        "tests": "test",
        "security": "security",
        "docs": "docs",
        "cross-change": "cross-change",
    }
)

#: The reviewer ``role`` a perspective prefers before falling back to ``general``.
_PREFERRED: Mapping[str, str] = MappingProxyType(
    {
        "architecture": "architecture",
        "callers": "callers",
        "tests": "test",
        "security": "security",
        "docs": "docs",
    }
)

#: Why a cast from another home is refused.
ANOTHER_HOME = (
    "this workflow was started under another 2.0 home; run every stage under one home "
    "(native Windows and WSL are two homes)"
)


class CastError(Exception):
    """A cast that cannot be resolved, written or loaded; the CLI exits 2 with its text."""


# --------------------------------------------------------------------------- availability


class Probe:
    """Asks each provider once whether it is installed and holds reading.

    Built on ``get_provider``; a test replaces :meth:`detect` and
    :meth:`enforcement`. A provider that cannot be loaded is not installed.
    ``warnings`` is what ``start`` prints before resolving: none here.
    """

    def __init__(self) -> None:
        self._detected: Dict[str, Detection] = {}
        self._enforced: Dict[str, str] = {}
        self.warnings: List[str] = []

    def detect(self, provider: str) -> Detection:
        if provider not in self._detected:
            try:
                self._detected[provider] = get_provider(provider).detect()
            except Exception as exc:
                self._detected[provider] = Detection(False, error=str(exc))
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
    :data:`PREFLIGHT_TIMEOUT` (T4 plan, 2.5). A provider whose credential is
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
    return {"role": role, "redundancy": {"n": 1, "reason": None, "pick": None}, "perspectives": perspectives}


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


#: The kinds every perspective of which sits on two vendors: a release sweep (design 4.3).
TWO_VENDOR_KINDS = ("sweep", "sweep-cross")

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

    A kind of :data:`TWO_VENDOR_KINDS` seats each perspective twice, on the
    first two vendors with an available seat, and one vendor is a problem.
    """
    probe = probe or Probe()
    view = config_v2.seats(loaded)
    table = pipeline.KIND_STAGES[kind]
    used = {role for stage, role in table.stages.items() if stage not in pipeline.OPTIONAL_STAGES}
    problems = [p for p in view.problems if p.split(" (", 1)[0] in used]
    warnings: List[str] = []
    skipped: List[str] = []
    why: Dict[SeatKey, str] = {}
    stages: Dict[str, Any] = {}
    chosen: Dict[str, config_v2.Seat] = {}
    asked: Dict[str, config_v2.Seat] = {}
    #: (stage, seat name, the seat asked for, the seat that sits).
    pairs: List[Tuple[str, str, config_v2.Seat, config_v2.Seat]] = []
    for stage, role in table.stages.items():
        if stage in table.perspectives or stage in pipeline.OPTIONAL_STAGES:
            continue
        configured = view.of(role)
        picker = _Picker(configured, probe, skipped, why)
        if not picker.seats:
            problems.append("%s: no available %s seat" % (stage, role))
            continue
        seat = picker.take(0)
        chosen[stage] = seat
        asked[stage] = configured[0]
        pairs.append((stage, role, configured[0], seat))
        stages[stage] = _stage(role, [_seat_entry(seat, None)])
    #: The review stage's correctness seat: the one that sits, and the one asked for.
    correctness: Optional[Tuple[config_v2.Seat, config_v2.Seat]] = None
    for stage, names in table.perspectives.items():
        role = table.stages[stage]
        lends = BORROWS_FROM.get(stage)
        writer = DIFFERS_FROM[stage] if DIFFERS_FROM[stage] in table.stages else None
        against = chosen.get(writer) if writer else None
        if kind in TWO_VENDOR_KINDS:
            seated = _on_two_vendors(names, _Picker(view.of(role), probe, skipped, why).seats)
            asked_for = _on_two_vendors(names, view.of(role))
            if seated is None or asked_for is None:
                problems.append(NEEDS_TWO_VENDORS)
                continue
            stages[stage] = _reviewing_stage(stage, role, seated, None, warnings)
            for (name, seat), (_, want) in zip(seated.seats, asked_for.seats, strict=True):
                pairs.append((stage, name, want, seat))
            correctness = (seated.seats[0][1], asked_for.seats[0][1])
            continue
        found = _choose_reviewers(
            names,
            _Picker(view.of(role), probe, skipped, why),
            against.provider if against is not None else None,
            # Its own skips are the lending stage's to report.
            _Picker(view.of(lends), probe, [], why) if lends else None,
        )
        if found is None:
            problems.append("%s: no available %s seat" % (stage, role))
            continue
        stages[stage] = _reviewing_stage(stage, role, found, writer, warnings)
        wanted_against = asked.get(writer) if writer else None
        wanted = _choose_reviewers(
            names,
            _Picker(view.of(role), None, []),
            wanted_against.provider if wanted_against is not None else None,
            _Picker(view.of(lends), None, []) if lends else None,
        )
        if wanted is not None:
            for (name, seat), (_, want) in zip(found.seats, wanted.seats, strict=True):
                pairs.append((stage, name, want, seat))
            if stage == "review":
                correctness = (found.seats[0][1], wanted.seats[0][1])
    if "fix_check" in table.stages and correctness is not None:
        role = table.stages["fix_check"]
        allowed = [seat for seat in view.of(role) if not view.is_refused(seat)]
        warnings.extend(
            "fix_check: %s; the review correctness seat checks the fixes" % problem
            for problem in view.problems
            if not allowed and problem.split(" (", 1)[0] == role
        )
        picker = _Picker(allowed, probe, skipped, why)
        checker = picker.take(0) if picker.seats else correctness[0]
        pairs.append(("fix_check", role, allowed[0] if allowed else correctness[1], checker))
        entry = _seat_entry(checker, None)
        if not picker.seats:
            entry["borrowed_from"] = "review"
        stages["fix_check"] = _stage(role, [entry])
    allow = fallback_allow(loaded, kind)
    #: Every vendor the configured cast itself sends code to.
    configured_vendors = {want.provider for _, _, want, _ in pairs}
    replaced: List[Dict[str, Any]] = []
    for stage, name, want, seat in pairs:
        entry = _replacement(stage, name, want, seat, why, probe)
        if entry is None:
            continue
        replaced.append(entry)
        if seat.provider not in allow and seat.provider not in configured_vendors:
            problems.append(
                "%s %s: %s is unavailable (%s); the seat would move to %s, "
                "which providers.fallback_allow does not allow"
                % (stage, name, want.provider, entry["error"], seat.provider)
            )
    for stage in table.stages:
        for entry in (stages.get(stage) or {}).get("perspectives") or []:
            detection = probe.detect(str(entry["provider"]))
            if detection.authenticated == "missing":
                warnings.append(
                    "%s: %s reports no credentials (%s); a run may fail to authenticate"
                    % (stage, entry["provider"], detection.auth_detail or "authentication missing")
                )
    if problems:
        problems.extend(skipped)
    for stage in stages:
        for entry in stages[stage]["perspectives"]:
            entry["fallback"] = _fallbacks(view, probe, table.stages[stage], str(entry["provider"]), allow)
    cast = {
        "schema": SCHEMA,
        "kind": kind,
        "workflow": workflow,
        "written_at": None,
        "written_by": "start",
        "tier": "standard",
        "status": "ok",
        "judge_points": {"pre": None, "post": None},
        "ceiling": None,
        "est_total": None,
        "cuts": [],
        "stages": {stage: stages[stage] for stage in table.stages if stage in stages},
    }
    return Resolution(cast, warnings, problems, tuple(replaced))


def fallback_allow(loaded: LoadedConfig, kind: str = pipeline.TASK) -> List[str]:
    """The vendors a failed run may be handed to: ``providers.fallback_allow``, global config only.

    Unset, it is every vendor the configuration seats in a role a cast of ``kind``
    seats (design 8.1), in the order they are first named: a role no stage
    runs (a judge, the orchestrator's) hands no code anywhere, so the vendor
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
    """A seat's ``fallback[]`` (T4 plan, 2.2): per allowed vendor other than its own, in allow order,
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

    ``CastError`` when the workflow already has a cast. If the home refuses
    the record, both files are removed again, so no cast is left without its
    digest. Returns the digests recorded (file name -> sha256).
    """
    path = cast_path(workspace)
    commands_path = test_commands_path(workspace)
    workspace.ensure()
    with ws.file_lock(path):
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


def _verified_json(workspace: ws.Workspace, store: home_state.Store, name: str, path: str) -> Any:
    """The JSON of ``path``, parsed from the very bytes checked against ``start``'s digest.

    Read once: hashing one read and parsing another would let a process that
    can write the repository swap the file between the two. ``CastError``
    when this home has no digest for it (:data:`ANOTHER_HOME`), or when the
    bytes are not the ones recorded. None when they are, but do not parse.
    """
    recorded = home_state.workflow_digests(store, workspace.workflow)
    if recorded is None or name not in recorded:
        raise CastError(ANOTHER_HOME)
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except OSError:
        data = None
    if data is None or hashlib.sha256(data).hexdigest() != recorded[name]:
        raise CastError(
            "%s was changed after start: its digest differs from the one in the 2.0 home"
            % workspace.relative(path)
        )
    try:
        return json.loads(data.decode("utf-8-sig"))
    except ValueError:
        return None


def _perspectives(cast: Dict[str, Any], stage: str) -> List[Dict[str, Any]]:
    stages = cast.get("stages")
    entry = stages.get(stage) if isinstance(stages, dict) else None
    found = entry.get("perspectives") if isinstance(entry, dict) else None
    return [seat for seat in found if isinstance(seat, dict)] if isinstance(found, list) else []


def kind_of(cast: Mapping[str, Any]) -> str:
    """The cast's kind; ``task`` for one that names none (written before kinds existed)."""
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
    """The reviewing stages of the cast's kind and the perspectives of each, in run order."""
    return _table_of(cast).perspectives


def role_of(cast: Mapping[str, Any], stage: str) -> str:
    """The role that sits in ``stage`` of the cast; :class:`CastError` for a stage its kind has not."""
    role = stages_of(cast).get(stage)
    if role is None:
        raise CastError("unknown stage %r" % stage)
    return role


def shape_problems(cast: Any) -> List[str]:
    """What is wrong with a cast read from disk, before anything runs from it.

    Every stage of its kind must be there but ``pipeline.OPTIONAL_STAGES``. A
    cast of any kind but ``task`` only reviews: a stage of it whose role runs
    in another mode refuses it, whatever the stage is called.
    """
    if not isinstance(cast, dict):
        return ["cast.json is not a JSON object"]
    if cast.get("schema") != SCHEMA:
        return ["cast.json has schema %r; this version reads schema %d" % (cast.get("schema"), SCHEMA)]
    stages = cast.get("stages")
    if not isinstance(stages, dict):
        return ["cast.json has no stages"]
    kind = kind_of(cast)
    if kind not in pipeline.KIND_STAGES:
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
        if stage in pipeline.OPTIONAL_STAGES and stage not in stages:
            continue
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
            if seat.get("source") not in ACCEPTED_SOURCES:
                problems.append(
                    "cast.json: a %s seat has source %r; T2 runs only %s seats"
                    % (stage, seat.get("source"), ", ".join(ACCEPTED_SOURCES))
                )
            if not isinstance(seat.get("provider"), str) or not seat.get("provider"):
                problems.append("cast.json: a %s seat names no provider" % stage)
    return problems


def load(workspace: ws.Workspace, store: home_state.Store) -> Dict[str, Any]:
    """The workflow's cast, after every check; ``CastError`` naming the first that fails.

    Refused: no cast; no digest in this home (:data:`ANOTHER_HOME`); a digest
    that differs; a wrong schema; an unknown kind; a missing stage; a stage role that is not
    the launched ``ROLES`` row of that stage's mode; a seat whose source is
    not in :data:`ACCEPTED_SOURCES`.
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
    """One seat as ``start`` and ``status`` print it: provider/model family, and its name when it has one."""
    model = seat.get("model") if isinstance(seat.get("model"), dict) else {}
    family = (model or {}).get("family") or (model or {}).get("id") or "default"
    name = " (%s)" % seat["name"] if seat.get("name") else ""
    return "%s/%s%s" % (seat.get("provider"), family, name)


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
