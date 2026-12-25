"""What a cast becomes: the rules that add seats, the estimate, and the cuts that fit the ceiling (T6).

Pure over the cast's dict and what it is handed: no file, no git, no run.
``cast_points`` decides when, reads what the rules match, and re-pins the
result. Every function that changes a cast changes the one it is given, so
the caller hands in a copy: the cast a stage loaded is never changed under it.

The order at a point: the cuts of the stages still to run are undone
(:func:`restore`), the rules add and promote (:func:`compose`), and the cast
is priced and cut afresh (:func:`fit`). A cut takes what costs least to
lose first and stops once the cast fits. What no cut removes: a required
seat, a seat the host added, the fix check. What no cut downgrades: the
architect, the review's correctness seat, the fix check, a seat the host added.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Collection, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import cast as cast_mod
from . import cost_estimate, pipeline, presets, review_plan
from . import optimization as opt_mod
from . import units as units_mod

#: The share of ``budget.issue_usd`` a proposed cast may take; the rest is for later rounds and fallbacks.
LIMIT_SHARE = 0.7

HIGH_RISK = cast_mod.HIGH_RISK_RULE
SECURITY = cast_mod.SECURITY_RULE
ARCHITECTURE = cast_mod.ARCHITECTURE_RULE
SMALL_PLAN = "small-plan"
RISKY_UNIT = "risky-unit"

#: Where rules are asked: the request and decisions, the plan, and a diff's paths.
PRE = "pre"
POST = "post"
DIFF = "diff"

SECURITY_SEAT = "security"
HOST = cast_mod.HOST_SOURCE

#: The most code files a small plan names.
SMALL_PLAN_FILES = opt_mod.DESIGN_LARGE_PLAN_FILES - 1

#: The reviewing stages, in the order a tie between two cuts is settled.
REVIEWING: Tuple[str, ...] = ("design_review", "review")

#: The stages cut for redundancy, first to last (cut steps 1 and 2).
REDUNDANCY_CUTS: Tuple[Tuple[int, str], ...] = ((1, "implement"), (2, "design"))

#: The optional perspectives, first cut first (step 3).
OPTIONAL_CUTS: Tuple[str, ...] = (
    "performance",
    "refactoring",
    "docs",
    "architecture",
    "data",
    "tests",
    "security",
)

#: The reviewer seats that may take the light model, first cut first (step 4).
LIGHT_REVIEWERS: Tuple[Tuple[str, str], ...] = (
    ("design_review", "correctness"),
    ("review", "callers"),
    ("design_review", SECURITY_SEAT),
    ("review", SECURITY_SEAT),
)

#: The writers that may take it after them, on a small plan only.
LIGHT_WRITERS: Tuple[str, ...] = ("implement", "fix")

_PATH_SHAPED = re.compile(r"/|\.[A-Za-z0-9_]+$")

Medians = Mapping[cost_estimate.Key, float]


# --------------------------------------------------------------------------- rules


class Add(NamedTuple):
    """A seat a rule asks for."""

    stage: str
    perspective: str
    rule: str
    required: bool


class Rules(NamedTuple):
    """What :func:`rules_at` found."""

    adds: Tuple[Add, ...]
    #: Each rule that matched and on what: ``{"id", "match"}``, a risky unit with its ``unit``.
    matched: Tuple[Dict[str, Any], ...]


def text_paths(text: str) -> List[str]:
    """The path-shaped words of prose (a ``/`` or an extension): "author" is not one."""
    return list(dict.fromkeys(review_plan.path_words(text)))


def plan_paths(plan_text: str) -> List[str]:
    """Every path-shaped token under Files to Modify, a fenced file tree there and what follows a glob
    included, and each list entry's name (``Dockerfile`` has no ``/`` and no extension).

    A path the plan only mentions elsewhere is not one: it must not force a seat.
    """
    shaped = [
        item.token
        for item in review_plan.plan_tokens(plan_text).tokens
        if (item.in_files or item.fenced_in_files) and _PATH_SHAPED.search(item.token)
    ]
    return list(dict.fromkeys([*shaped, *review_plan.files_entries(plan_text)]))


def high_risk_matches(paths: Sequence[str], patterns: Dict[str, Any]) -> List[str]:
    """The ``paths`` a high-risk pattern matches, once each."""
    return [path for path, _ in opt_mod.token_matches(paths, opt_mod.risk_patterns(patterns))]


def units_of(plan_text: str) -> List[units_mod.Unit]:
    """The plan's units; [] when it has none, or a block that cannot be read (``implement`` refuses it)."""
    try:
        return units_mod.parse(plan_text)
    except units_mod.UnitsError:
        return []


def rules_at(point: str, patterns: Dict[str, Any], *, text: str = "", paths: Sequence[str] = ()) -> Rules:
    """What the rules answer at ``point``.

    ``text`` is the request and decisions at :data:`PRE` and the plan at
    :data:`POST`; ``paths`` the changed paths at :data:`DIFF`, where only
    :data:`HIGH_RISK` is asked and only for the code review. ``patterns``
    is ``LoadedConfig.casting_patterns``'s.
    """
    adds: List[Add] = []
    matched: List[Dict[str, Any]] = []
    if point == PRE:
        paths = text_paths(text)
    elif point == POST:
        paths = plan_paths(text)
    risky = high_risk_matches(paths, patterns)
    if risky:
        matched.append({"id": HIGH_RISK, "match": risky[0]})
        stages = REVIEWING if point != DIFF else ("review",)
        adds.extend(Add(stage, SECURITY_SEAT, HIGH_RISK, True) for stage in stages)
    if point != POST:
        return Rules(tuple(adds), tuple(matched))
    broad = opt_mod.token_matches(paths, opt_mod.security_patterns(patterns))
    if broad:
        matched.append({"id": SECURITY, "match": broad[0][0]})
        adds.append(Add("review", SECURITY_SEAT, SECURITY, False))
    scan = review_plan.plan_tokens(text)
    files = opt_mod.plan_files(scan)
    # A doubtful section names what it could be read to name; doubt is no reason to leave the seat out.
    evidence = opt_mod.Evidence(paths, files.code, files.shaped)
    if files.doubt:
        evidence = opt_mod.Evidence(paths, (), paths)
    needed, why = opt_mod.rule_answer("architecture", "design", evidence, patterns)
    if needed:
        matched.append({"id": ARCHITECTURE, "match": why})
        adds.append(Add("review", "architecture", ARCHITECTURE, False))
    if not files.doubt and len(files.code) <= SMALL_PLAN_FILES and not risky:
        matched.append({"id": SMALL_PLAN, "match": "%d code file(s)" % len(files.code)})
    for unit in units_of(text):
        hits = high_risk_matches(unit.files, patterns)
        if hits:
            matched.append({"id": RISKY_UNIT, "match": hits[0], "unit": unit.name})
    return Rules(tuple(adds), tuple(matched))


def point_of(cast: Mapping[str, Any], point: str) -> Dict[str, Any]:
    """What the cast records of ``pre`` or ``post``; {} before it was applied."""
    points = cast.get("judge_points")
    found = points.get(point) if isinstance(points, dict) else None
    return found if isinstance(found, dict) else {}


def rule_matches(cast: Mapping[str, Any], point: str, rule: str) -> List[Dict[str, Any]]:
    """The entries of ``rule`` recorded at ``point``."""
    return [
        entry
        for entry in point_of(cast, point).get("rules") or []
        if isinstance(entry, dict) and entry.get("id") == rule
    ]


def small_plan(cast: Mapping[str, Any]) -> bool:
    """Whether the writers may take the light model: the plan is small, and ``post`` found no risk in it."""
    post = point_of(cast, POST)
    return (
        bool(rule_matches(cast, POST, SMALL_PLAN))
        and post.get("risk") != "high"
        and not post.get("risky_units")
    )


def wanted(cast: Dict[str, Any], ran: Collection[str]) -> None:
    """Record which stages ask for a second run (``redundancy.wanted``, T9); ``n`` stays what it is.

    Design asks when ``pre`` was judged high or matched a high-risk path.
    Implement asks for the units both the ``post`` judge and
    :data:`RISKY_UNIT` marked. A stage that ran keeps what it had.
    """
    design = _redundancy(cast, "design")
    if design is not None and "design" not in ran:
        reasons = []
        if point_of(cast, PRE).get("risk") == "high":
            reasons.append("pre judge: high")
        if rule_matches(cast, PRE, HIGH_RISK):
            reasons.append(cast_mod.rule_source(HIGH_RISK))
        design.update(wanted=2 if reasons else 1, reason=", ".join(reasons) or None)
    implement = _redundancy(cast, "implement")
    if implement is not None and "implement" not in ran:
        judged = point_of(cast, POST).get("risky_units") or []
        ruled = {entry.get("unit") for entry in rule_matches(cast, POST, RISKY_UNIT)}
        units = [name for name in judged if name in ruled]
        implement.update(
            wanted=2 if units else 1,
            reason="post judge and %s" % cast_mod.rule_source(RISKY_UNIT) if units else None,
            units=units,
        )


# --------------------------------------------------------------------------- seats


def _stage(cast: Mapping[str, Any], stage: str) -> Dict[str, Any]:
    stages = cast.get("stages")
    found = stages.get(stage) if isinstance(stages, dict) else None
    return found if isinstance(found, dict) else {}


def _seats(cast: Mapping[str, Any], stage: str) -> List[Dict[str, Any]]:
    """The stage's own list of seats, which the functions here change; [] for a stage not cast."""
    found = _stage(cast, stage).get("perspectives")
    return found if isinstance(found, list) else []


def _redundancy(cast: Mapping[str, Any], stage: str) -> Optional[Dict[str, Any]]:
    found = _stage(cast, stage).get("redundancy")
    return found if isinstance(found, dict) else None


def seat_of(cast: Mapping[str, Any], stage: str, perspective: Optional[str]) -> Optional[Dict[str, Any]]:
    """The seat of ``perspective`` in ``stage`` (None: the seat of a stage that has one unnamed)."""
    return next((seat for seat in _seats(cast, stage) if seat.get("name") == perspective), None)


def _insert(cast: Dict[str, Any], stage: str, seat: Dict[str, Any]) -> None:
    """Add ``seat`` where its perspective comes in the run order."""
    order = cast_mod.CASTABLE[stage]
    seats = _seats(cast, stage)
    place = order.index(seat["name"]) if seat["name"] in order else len(order)
    for index, other in enumerate(seats):
        if other.get("name") in order and order.index(other["name"]) > place:
            seats.insert(index, seat)
            return
    seats.append(seat)


def host_removed(cast: Mapping[str, Any], stage: str, perspective: str) -> bool:
    """Whether the host removed the seat with force: no rule undoes that."""
    return any(
        isinstance(entry, dict)
        and entry.get("action") == "remove"
        and entry.get("forced")
        and (entry.get("stage"), entry.get("perspective")) == (stage, perspective)
        for entry in cast.get("host") or []
    )


def add_seat(cast: Dict[str, Any], stage: str, perspective: str, source: str, required: bool) -> bool:
    """Seat ``perspective`` in ``stage``; False when nothing on the bench can sit there.

    One already seated is kept, and made required when ``required`` whatever
    its source. One that was cut is put back, its cut dropped, when
    ``required`` -- an optional one stays cut.
    """
    if host_removed(cast, stage, perspective):
        return True
    seat = seat_of(cast, stage, perspective)
    if seat is None:
        cuts = cast.get("cuts") or []
        cut = next(
            (
                entry
                for entry in cuts
                if entry.get("action") == "remove"
                and (entry.get("stage"), entry.get("perspective")) == (stage, perspective)
            ),
            None,
        )
        if cut is not None and not required:
            return True
        if cut is not None:
            seat = copy.deepcopy(cut["before"])
            cast["cuts"] = [entry for entry in cuts if entry is not cut]
        else:
            found = cast_mod.bench_seat(cast, stage, perspective)
            if not found.get("provider"):
                return False
            seat = dict(copy.deepcopy(found), source=source)
        _insert(cast, stage, seat)
    if required:
        seat["required"] = True
    return True


def compose(cast: Dict[str, Any], rules: Rules, ran: Collection[str]) -> List[str]:
    """Apply the seats ``rules`` ask for; which were added, as ``stage:perspective``.

    A stage that ran takes only a required seat, for its next round. A
    required seat the bench cannot give is left to the gaps.
    """
    added: List[str] = []
    for add in rules.adds:
        if add.stage in ran and not add.required:
            continue
        before = seat_of(cast, add.stage, add.perspective)
        add_seat(cast, add.stage, add.perspective, cast_mod.rule_source(add.rule), add.required)
        if before is None and seat_of(cast, add.stage, add.perspective) is not None:
            added.append("%s:%s" % (add.stage, add.perspective))
    return added


def drop_rule_seats(cast: Dict[str, Any], ran: Collection[str]) -> None:
    """Take out the optional seats an earlier plan's rules added, from the stages still to run."""
    optional = (cast_mod.rule_source(SECURITY), cast_mod.rule_source(ARCHITECTURE))
    for stage in REVIEWING:
        if stage not in ran:
            seats = _seats(cast, stage)
            seats[:] = [s for s in seats if s.get("required") or s.get("source") not in optional]


# --------------------------------------------------------------------------- the estimate


def _runs(cast: Mapping[str, Any], stage: str, units: int) -> int:
    """How many runs of the stage's seat one pass makes."""
    redundancy = _redundancy(cast, stage)
    count = int((redundancy or {}).get("n") or 1)
    return count * (max(units, 1) if stage == "implement" else 1)


def price(cast: Dict[str, Any], units: int, known: Medians) -> float:
    """Set each seat's ``est_cost`` and ``est_basis`` (one run) and the cast's ``est_total``."""
    total = 0.0
    for stage in cast.get("stages") or {}:
        for seat in _seats(cast, stage):
            usd, basis = cost_estimate.estimate(
                pipeline.CAST_EVENTS[stage], seat.get("name"), seat.get("provider"), seat.get("model"), known
            )
            seat["est_cost"], seat["est_basis"] = usd, basis
            total += usd * _runs(cast, stage, units)
    cast["est_total"] = cost_estimate.cents(total)
    return cast["est_total"]


# --------------------------------------------------------------------------- cuts


def limit_of(issue_usd: float) -> float:
    return cost_estimate.cents(issue_usd * LIMIT_SHARE)


def light_seat(stage: str, seat: Mapping[str, Any], known: Medians) -> Optional[Dict[str, Any]]:
    """``seat`` on its provider's light model, priced; None when there is none, or it saves nothing."""
    provider = str(seat.get("provider") or "")
    family = presets.light_family(provider)
    # haiku is already below the light model. Its factor alone does not say so where the table
    # has a measured sonnet price under it (fix).
    if family is None or cost_estimate.family_of(provider, seat.get("model")) in (family, "haiku"):
        return None
    light = dict(copy.deepcopy(dict(seat)), model={"family": family})
    usd, basis = cost_estimate.estimate(
        pipeline.CAST_EVENTS[stage], seat.get("name"), provider, light["model"], known
    )
    if usd >= float(seat.get("est_cost") or 0.0):
        return None
    light.update(est_cost=usd, est_basis=basis)
    return light


def restore(cast: Dict[str, Any], ran: Collection[str]) -> None:
    """Undo the cuts of every stage still to run; those of a stage that ran stay."""
    kept: List[Dict[str, Any]] = []
    for entry in cast.get("cuts") or []:
        stage, before = str(entry.get("stage")), entry.get("before")
        if stage in ran or not isinstance(before, dict):
            kept.append(entry)
            continue
        redundancy = _redundancy(cast, stage)
        if entry.get("step") in (1, 2):
            if redundancy is not None:
                redundancy["n"] = before.get("n", 1)
        elif entry.get("action") == "remove":
            if seat_of(cast, stage, before.get("name")) is None:
                _insert(cast, stage, copy.deepcopy(before))
        else:
            seat = seat_of(cast, stage, before.get("name"))
            if seat is not None:
                # What a rule or the host made of the seat since stays; only its model comes back.
                seat["model"] = copy.deepcopy(before.get("model"))
    cast["cuts"] = kept


def cut(
    cast: Dict[str, Any],
    limit: float,
    units: int,
    known: Medians,
    ran: Collection[str],
    only: Optional[str] = None,
) -> None:
    """Cut the priced ``cast`` one step at a time until ``est_total`` is within ``limit``.

    A stage in ``ran`` is not cut. ``only`` takes every cut allowed in that
    one stage instead, whatever the total: the task has spent its ceiling.
    """

    def open_(stage: str) -> bool:
        return stage not in ran and only in (None, stage)

    def fits() -> bool:
        return only is None and float(cast["est_total"]) <= limit

    def record(step: int, action: str, stage: str, name: Optional[str], before: Dict[str, Any]) -> None:
        was = float(cast["est_total"])
        now = price(cast, units, known)
        entry = {
            "step": step,
            "action": action,
            "stage": stage,
            "perspective": name,
            "saved_usd": cost_estimate.cents(was - now),
            "before": before,
        }
        cast["cuts"] = [*(cast.get("cuts") or []), entry]

    def lighten(stage: str, name: Optional[str]) -> None:
        seat = seat_of(cast, stage, name)
        if seat is None or seat.get("source") == HOST or not open_(stage) or fits():
            return
        light = light_seat(stage, seat, known)
        if light is not None:
            before = copy.deepcopy(seat)
            seat.update(light)
            record(4, "light", stage, name, before)

    for step, stage in REDUNDANCY_CUTS:
        redundancy = _redundancy(cast, stage)
        if redundancy is not None and int(redundancy.get("n") or 1) > 1 and open_(stage) and not fits():
            before = {"n": redundancy["n"]}
            redundancy["n"] = 1
            record(step, "remove", stage, None, before)
    for name in OPTIONAL_CUTS:
        for stage in REVIEWING:
            seat = seat_of(cast, stage, name)
            if seat is None or seat.get("required") or seat.get("source") == HOST:
                continue
            if open_(stage) and not fits():
                seats = _seats(cast, stage)
                seats[:] = [other for other in seats if other is not seat]
                record(3, "remove", stage, name, copy.deepcopy(seat))
    for stage, name in LIGHT_REVIEWERS:
        lighten(stage, name)
    if small_plan(cast):
        for stage in LIGHT_WRITERS:
            lighten(stage, None)


def fit(
    cast: Dict[str, Any],
    units: int,
    known: Medians,
    ran: Collection[str] = (),
    only: Optional[str] = None,
) -> None:
    """Price ``cast``, cut it to its limit, and record whether it fits (:func:`verdict`).

    ``only`` is :func:`cut`'s: that stage alone is cut, and the verdict is
    still on what every allowed cut would leave.
    """
    price(cast, units, known)
    cut(cast, float(cast["ceiling"]["limit_usd"]), units, known, ran, only)
    verdict(cast, units, known, ran)


def verdict(cast: Dict[str, Any], units: int, known: Medians, ran: Collection[str] = ()) -> None:
    """Record whether the priced ``cast`` fits its limit: ``status``, ``mandatory_est``.

    A cast over the limit after every cut is ``infeasible``: it keeps every
    mandatory seat, and ``mandatory_est`` is what they cost. The cuts are
    tried on a copy: ``cast`` loses no seat here.
    """
    limit = float(cast["ceiling"]["limit_usd"])
    floor = copy.deepcopy(cast)
    cut(floor, limit, units, known, ran)
    over = float(floor["est_total"]) > limit
    cast["status"] = "infeasible" if over else "ok"
    cast["mandatory_est"] = floor["est_total"] if over else None


# --------------------------------------------------------------------------- display


def cost_section(cast: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The estimate, the cuts and the gaps as ``--json`` carries them; None for a cast with no bench."""
    if not cast_mod.has_bench(cast) or not isinstance(cast.get("ceiling"), dict):
        return None
    kept = ("step", "action", "stage", "perspective", "saved_usd")
    return {
        "status": cast.get("status"),
        "ceiling": dict(cast["ceiling"]),
        "est_total": cast.get("est_total"),
        "mandatory_est": cast.get("mandatory_est"),
        "over_ceiling": cast.get("over_ceiling"),
        "cuts": [{key: entry.get(key) for key in kept} for entry in cast.get("cuts") or []],
        "gaps": [dict(gap) for gap in cast.get("gaps") or [] if isinstance(gap, dict)],
    }


def _usd(value: Any) -> str:
    return "$%.2f" % float(value or 0.0)


def cost_lines(found: Optional[Mapping[str, Any]]) -> List[str]:
    """:func:`cost_section`'s estimate against the limit, each cut, and an infeasible or overspent cast."""
    if found is None:
        return []
    ceiling = found["ceiling"]
    line = "estimate: %s of the %s limit (%d%% of %s, %s)" % (
        _usd(found["est_total"]),
        _usd(ceiling.get("limit_usd")),
        round(LIMIT_SHARE * 100),
        _usd(ceiling.get("issue_usd")),
        "budget.issue_usd" if ceiling.get("source") == "global" else "the default budget.issue_usd",
    )
    lines = [line]
    for entry in found["cuts"]:
        seat = "%s %s" % (entry["stage"], entry["perspective"] or "")
        if entry["step"] in (1, 2):
            what = "%s: one run instead of several" % entry["stage"]
        elif entry["action"] == "remove":
            what = "%s left out" % seat.strip()
        else:
            what = "%s on the light model" % seat.strip()
        lines.append("cut: %s (saves %s)" % (what, _usd(entry["saved_usd"])))
    if found["status"] == "infeasible":
        lines.append(
            "INFEASIBLE: the seats that may not be cut are estimated at %s, over the limit; they all stay"
            % _usd(found["mandatory_est"])
        )
    over = found["over_ceiling"]
    if isinstance(over, dict):
        lines.append(
            "OVER THE CEILING: the task had spent %s of %s at %s (%d run(s) with no price, estimated); "
            "each later stage takes every cut allowed"
            % (
                _usd(over.get("spent_usd")),
                _usd(over.get("issue_usd")),
                over.get("stage"),
                int(over.get("spent_estimated_runs") or 0),
            )
        )
    return lines


def gap_lines(found: Optional[Mapping[str, Any]]) -> List[str]:
    """One line per gap of :func:`cost_section`: a required review that did not or cannot happen."""
    return [
        "review gap: %s %s (%s%s): %s"
        % (
            gap.get("stage"),
            gap.get("perspective"),
            gap.get("rule"),
            ", %s" % gap["match"] if gap.get("match") else "",
            gap.get("why"),
        )
        for gap in (found or {}).get("gaps") or []
    ]
