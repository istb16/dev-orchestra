"""What a cast becomes: the rules that add seats, the estimate, and the cuts that fit the ceiling.

Pure over the cast's dict and what it is handed: no file, no git, no run.
``cast_points`` decides when, reads what the rules match, and re-pins the
result. Every function that changes a cast changes the one it is given, so
the caller hands in a copy: the cast a stage loaded is never changed under it.

The order at a point: the cuts of the stages still to run are undone
(:func:`restore`), and so is every raise (:func:`undo_raises`), the rules add
and promote (:func:`compose`), the casting
judge adds (:func:`add_judged`), what the host chose is made again
(:func:`apply_host`), a stage left with no seat gets an old one back
(:func:`refill`), a dangerous change raises its judging seats to opus
(:func:`raise_seats`), and the cast is priced and cut afresh (:func:`fit`). A
cut takes what costs least to lose first and stops once the cast fits. What
no cut removes: a required seat, a seat the host added, the last seat of a
stage, the fix check. What no cut downgrades: the
architect, the review's correctness seat, the fix check, a seat the host added
or chose the model of, a required seat of :data:`RAISED_SEATS` on a dangerous
change.
"""

from __future__ import annotations

import copy
import hashlib
import json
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

#: Where rules are asked: the request and decisions, the plan, and a diff's paths.
PRE = "pre"
POST = "post"
DIFF = "diff"

#: The points the casting judge is asked at (``cast_judge``), once each.
JUDGED: Tuple[str, ...] = (PRE, POST)

SECURITY_SEAT = "security"
HOST = cast_mod.HOST_SOURCE

#: The most code files a small plan names.
SMALL_PLAN_FILES = opt_mod.DESIGN_LARGE_PLAN_FILES - 1

#: The reviewing stages, in the order a tie between two cuts is settled.
REVIEWING: Tuple[str, ...] = ("design_review", "review")

#: The optional perspectives, first cut first (step 1).
OPTIONAL_CUTS: Tuple[str, ...] = (
    "performance",
    "refactoring",
    "docs",
    "architecture",
    "data",
    "tests",
    "security",
)

#: The reviewer seats that may take the light model, first cut first (step 2).
LIGHT_REVIEWERS: Tuple[Tuple[str, str], ...] = (
    ("design_review", "correctness"),
    ("review", "callers"),
    ("design_review", SECURITY_SEAT),
    ("review", SECURITY_SEAT),
)

#: The writers that may take it after them, on a small plan only.
LIGHT_WRITERS: Tuple[str, ...] = ("implement", "fix")

#: The judging seats a dangerous change (:func:`danger`) runs on :data:`RAISED_FAMILY`, their Claude
#: fallbacks included.
RAISED_SEATS: Tuple[Tuple[str, str], ...] = (
    ("design_review", "correctness"),
    ("design_review", "architecture"),
    ("design_review", SECURITY_SEAT),
    ("review", SECURITY_SEAT),
)
RAISED_FAMILY = "opus"

#: The Claude families below it, which are the ones raised.
RAISED_FROM: Tuple[str, ...] = ("sonnet", "haiku")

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
    #: Each rule that matched and on what: ``{"id", "match"}``.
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


def planned_paths(plan_text: str) -> List[str]:
    """:func:`plan_paths`, and each unit's ``files``: all the plan lets the implementer change.

    What the high-risk patterns are asked of. The rules that add an optional seat read the section alone.
    """
    units = [entry for unit in units_of(plan_text) for entry in unit.files]
    return list(dict.fromkeys([*plan_paths(plan_text), *units]))


def high_risk_matches(paths: Sequence[str], patterns: Dict[str, Any]) -> List[str]:
    """The ``paths`` a high-risk pattern matches, once each."""
    return [path for path, _ in opt_mod.token_matches(paths, opt_mod.risk_patterns(patterns))]


def units_of(plan_text: str) -> List[units_mod.Unit]:
    """The plan's units; [] when it has none, or a block that cannot be read (``implement`` refuses it)."""
    try:
        return units_mod.parse(plan_text)
    except units_mod.UnitsError:
        return []


def units_unreadable(plan_text: str) -> bool:
    """Whether the plan has a ``## Units`` block whose files cannot be told."""
    try:
        units_mod.parse(plan_text)
    except units_mod.UnitsError:
        return True
    return False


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
    risky = high_risk_matches(planned_paths(text) if point == POST else paths, patterns)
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
    code, named = ((), paths) if files.doubt else (files.code, files.shaped)
    needed, why = opt_mod.architecture_needed(code, named, patterns)
    if needed:
        matched.append({"id": ARCHITECTURE, "match": why})
        adds.append(Add("review", "architecture", ARCHITECTURE, False))
    if not files.doubt and len(files.code) <= SMALL_PLAN_FILES and not risky:
        matched.append({"id": SMALL_PLAN, "match": "%d code file(s)" % len(files.code)})
    return Rules(tuple(adds), tuple(matched))


def point_of(cast: Mapping[str, Any], point: str) -> Dict[str, Any]:
    """What the cast records of ``pre``, ``post`` or ``diff``; {} before it was applied."""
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


def danger(cast: Mapping[str, Any], stage: str) -> Optional[str]:
    """Why the change is dangerous to ``stage``, as text; None when it is not.

    It is when :data:`HIGH_RISK` matched, or the casting judge answered
    ``risk: high``, at :data:`PRE` or :data:`POST`. A match on a real diff
    (:data:`DIFF`) counts for the code review alone. A judge that failed or
    was not asked says nothing.
    """
    for point in (*JUDGED, DIFF) if stage == "review" else JUDGED:
        for entry in rule_matches(cast, point, HIGH_RISK):
            return "%s (%s): %s" % (HIGH_RISK, point, entry.get("match"))
        if point_of(cast, point).get("risk") == "high":
            return "judge (%s): risk high" % point
    return None


#: The stage ``review.design.enabled: false`` can skip, and the cast's key that records the setting.
DESIGN_REVIEW = "design_review"
DESIGN_SKIP = "design_skip"

#: The key of a :data:`DESIGN_SKIP` that ``design --from`` made.
SMALL_CHANGE = "small_change"

#: What :data:`POST` records of a plan that names no file: whether the change is dangerous cannot be told.
NO_FILES = "no_files"

#: The same of one whose ``## Units`` block cannot be read: a unit may name a dangerous file.
UNITS_UNREADABLE = "units_unreadable"

#: The ``status`` of a point whose rules alone were applied, to a plan ``design`` did not write.
STALE = "stale"


def digest(*parts: str) -> str:
    """The digest of what a point was applied to (its ``inputs_sha256``)."""
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def pre_inputs(request: str, decisions: str) -> str:
    """The ``inputs_sha256`` of :data:`PRE`."""
    return digest(request, decisions)


def post_inputs(request: str, decisions: str, plan_sha256: str) -> str:
    """The ``inputs_sha256`` of :data:`POST`."""
    return digest(request, decisions, plan_sha256)


def untold(cast: Mapping[str, Any]) -> Optional[str]:
    """Why :data:`POST` could not tell whether the plan is dangerous; None when it could."""
    post = point_of(cast, POST)
    if post.get(NO_FILES):
        return "the plan names no file, so whether it is dangerous cannot be told"
    if post.get(UNITS_UNREADABLE):
        return "the plan's units cannot be read, so whether it is dangerous cannot be told"
    return None


def recorded_skip(cast: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """What ``start`` recorded of ``review.design.enabled: false``; None when the setting was on."""
    found = cast.get(DESIGN_SKIP)
    return found if isinstance(found, dict) else None


def small_change(cast: Mapping[str, Any]) -> bool:
    """Whether the plan was given with ``design --from``: a small change, with no architect's run."""
    return (recorded_skip(cast) or {}).get(SMALL_CHANGE) is True


def begin_small_change(cast: Dict[str, Any]) -> None:
    """Record ``design --from``; a skip already recorded is kept for :func:`end_small_change`, and a review
    someone asked for stays asked for."""
    if small_change(cast):
        return
    before = recorded_skip(cast)
    cast[DESIGN_SKIP] = {
        "key": "design --from",
        SMALL_CHANGE: True,
        "before": before,
        "asked": bool((before or {}).get("asked")),
    }


def end_small_change(cast: Dict[str, Any]) -> None:
    """The architect writes the plan after all: what ``start`` recorded is in force again."""
    skip = recorded_skip(cast)
    if skip is None or not small_change(cast):
        return
    before = skip.get("before")
    if isinstance(before, dict):
        cast[DESIGN_SKIP] = dict(before, asked=True) if skip.get("asked") else before
    else:
        cast.pop(DESIGN_SKIP)


def skip_setting(skip: Mapping[str, Any]) -> str:
    """The setting of a recorded skip and the file, or the preset, it comes from."""
    if skip.get(SMALL_CHANGE) is True:
        return "design --from (a small change)"
    return "%s: false (%s)" % (skip.get("key"), skip.get("file") or skip.get("from"))


def skip_of(cast: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The recorded skip while the estimate leaves the design review out; None when it counts.

    For :func:`price`, :func:`cut` and what shows them only, which know
    nothing but the cast. Whether the review is owed is
    ``stage_gate.design_review_skip``'s to say: a request or answers changed
    since they were judged are not in the cast, so the estimate follows them
    only when ``design`` judges them or ``design review`` starts.
    """
    skip = recorded_skip(cast)
    if skip is None or skip.get("asked") or danger(cast, DESIGN_REVIEW) is not None:
        return None
    return None if untold(cast) is not None else skip


def round_asked(cast: Optional[Mapping[str, Any]]) -> bool:
    """Whether someone asked for the design review a recorded setting would skip (:func:`ask_round`)."""
    skip = recorded_skip(cast) if cast is not None else None
    return skip is not None and bool(skip.get("asked"))


def ask_round(cast: Dict[str, Any]) -> None:
    """Record that someone asked for the design review: a recorded skip is over for this workflow."""
    skip = recorded_skip(cast)
    if skip is not None:
        cast[DESIGN_SKIP] = dict(skip, asked=True)


def small_plan(cast: Mapping[str, Any]) -> bool:
    """Whether the writers may take the light model: the plan is small, and ``post`` found no risk in it."""
    post = point_of(cast, POST)
    return (
        bool(rule_matches(cast, POST, SMALL_PLAN))
        and post.get("risk") != "high"
        and not post.get("risky_units")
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


def _sources(seat: Mapping[str, Any]) -> List[str]:
    """Every source that asks for ``seat``; ``sources`` is written only for more than one."""
    return [str(source) for source in seat.get("sources") or [seat.get("source")]]


def _set_sources(seat: Dict[str, Any], sources: List[str]) -> None:
    """Record ``sources``, not empty, on ``seat``; its ``source`` stays while it is one of them."""
    if seat.get("source") not in sources:
        seat["source"] = sources[0]
    if len(sources) > 1:
        seat["sources"] = sources
    else:
        seat.pop("sources", None)


def add_seat(cast: Dict[str, Any], stage: str, perspective: str, source: str, required: bool) -> bool:
    """Seat ``perspective`` in ``stage``; False when nothing on the bench can sit there.

    One already seated is kept, ``source`` recorded beside its own, and made
    required when ``required`` whatever its sources. One that was cut is put back, its cut dropped, when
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
    if source not in _sources(seat):
        _set_sources(seat, [*_sources(seat), source])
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


def judge_source(point: str) -> str:
    """The ``source`` of a seat the casting judge asked for at ``point``."""
    return "judge:%s" % point


def add_judged(
    cast: Dict[str, Any], point: str, asked: Sequence[Mapping[str, str]], ran: Collection[str]
) -> Tuple[List[str], List[str]]:
    """Seat what the judge ``asked`` for (``{"stage", "name"}``), as optional seats of stages still to run.

    Which were added, and which were not and why; one already seated is neither,
    and records that the judge asked for it too.
    """
    added: List[str] = []
    ignored: List[str] = []
    for wish in asked:
        stage, name = wish["stage"], wish["name"]
        label = "%s:%s" % (stage, name)
        if stage in ran:
            ignored.append("%s (the stage has run)" % label)
        else:
            before = seat_of(cast, stage, name)
            if not add_seat(cast, stage, name, judge_source(point), False):
                ignored.append("%s (the bench has no seat for it)" % label)
            elif before is None and seat_of(cast, stage, name) is not None:
                added.append(label)
    return added, ignored


# --------------------------------------------------------------------------- the host's choices

ADD = "add"
REMOVE = "remove"
MODEL = "model"


def is_required(seat: Mapping[str, Any]) -> bool:
    """Whether only ``--force-required`` takes the reviewer ``seat`` out."""
    return bool(seat.get("required")) or seat.get("name") in cast_mod.REQUIRED_PERSPECTIVES


def choose(cast: Dict[str, Any], entry: Dict[str, Any]) -> None:
    """Record a host's choice in ``host[]``, in place of its earlier one about the same seat.

    ``entry`` is ``{"action", "stage", "perspective"}`` with ``forced``
    (a removal), or ``provider`` and ``family`` (a model).
    """

    def about(other: Mapping[str, Any]) -> Tuple[Any, ...]:
        return (other.get("stage"), other.get("perspective"), other.get("action") == MODEL)

    others = [other for other in cast.get("host") or [] if isinstance(other, dict)]
    cast["host"] = [*(other for other in others if about(other) != about(entry)), entry]


def host_model(cast: Mapping[str, Any], stage: str, seat: Mapping[str, Any]) -> Optional[str]:
    """The family the host chose for ``seat``; None when it chose none on its provider."""
    for entry in cast.get("host") or []:
        if not isinstance(entry, dict) or entry.get("action") != MODEL:
            continue
        if (entry.get("stage"), entry.get("perspective"), entry.get("provider")) == (
            stage,
            seat.get("name"),
            seat.get("provider"),
        ):
            return str(entry.get("family"))
    return None


def apply_host(cast: Dict[str, Any], ran: Collection[str]) -> None:
    """Make the host's choices again in the stages still to run, after the rules and the judge.

    A seat it added is its own: no cut takes it. One it removed stays out,
    unless a rule requires the seat and the removal was not forced. A seat
    taken out goes to the bench, so the host can add it back. The high-risk
    matches are those ``judge_points`` records: record a point before this.
    """
    chosen = [entry for entry in cast.get("host") or [] if isinstance(entry, dict)]
    risky = any(rule_matches(cast, point, HIGH_RISK) for point in JUDGED)
    # The models last: a seat added back takes the one chosen for it before it was removed.
    for entry in sorted(chosen, key=lambda entry: entry.get("action") == MODEL):
        if entry.get("stage") in ran:
            continue
        stage, name = str(entry.get("stage")), entry.get("perspective")
        if entry.get("action") == ADD:
            # On a high-risk change the security seat is as required as the rule's own.
            add_seat(cast, stage, str(name), HOST, name == SECURITY_SEAT and risky)
        seat = seat_of(cast, stage, name)
        if seat is None:
            continue
        if entry.get("action") == ADD:
            seat["source"] = HOST
        elif entry.get("action") == MODEL:
            if host_model(cast, stage, seat) is not None:
                # The host chose a family: the seat's effort stays, as its provider does.
                effort = (seat.get("model") or {}).get("effort")
                seat["model"] = {"family": entry.get("family"), **({"effort": effort} if effort else {})}
        elif entry.get("forced") or not seat.get("required"):
            seats = _seats(cast, stage)
            seats[:] = [other for other in seats if other is not seat]
            if not cast_mod.bench_seat(cast, stage, str(name)).get("provider"):
                parked = dict(seat, required=False, source="default")
                parked.pop("sources", None)
                cast["bench"].setdefault(stage, {})[name] = parked


def drop_rule_seats(
    cast: Dict[str, Any], ran: Collection[str], point: str = POST
) -> Dict[str, Dict[str, Any]]:
    """Take back what an earlier answer at ``point`` asked of the stages still to run.

    At :data:`POST` that is what an earlier plan's rules, or the judge on it,
    asked for; what was asked for on the request stays. At :data:`PRE` it is
    what the judge asked for on an earlier request or decisions. A seat another
    source asks for, or a required one, stays; any other goes. Returns the
    first seat taken from each stage, for :func:`refill`.
    """
    if point == PRE:
        optional: Tuple[str, ...] = (judge_source(PRE),)
    else:
        optional = (cast_mod.rule_source(SECURITY), cast_mod.rule_source(ARCHITECTURE), judge_source(POST))
    dropped: Dict[str, Dict[str, Any]] = {}
    for stage in REVIEWING:
        if stage in ran:
            continue
        seats = _seats(cast, stage)
        kept: List[Dict[str, Any]] = []
        for seat in seats:
            left = [source for source in _sources(seat) if source not in optional]
            if left:
                _set_sources(seat, left)
            if left or seat.get("required"):
                kept.append(seat)
            else:
                dropped.setdefault(stage, seat)
        seats[:] = kept
    return dropped


def refill(cast: Dict[str, Any], dropped: Mapping[str, Dict[str, Any]]) -> None:
    """Put a ``dropped`` seat back in a stage nothing else seats now: no stage is left with no seat."""
    for stage, seat in dropped.items():
        seats = _seats(cast, stage)
        if not seats:
            seats.append(seat)


# --------------------------------------------------------------------------- the raise


def _fallbacks(seat: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The seat's own ``fallback[]`` entries, which the functions here change."""
    return [entry for entry in seat.get("fallback") or [] if isinstance(entry, dict)]


def _undo_raise(seat: Dict[str, Any]) -> None:
    """Put back the model of ``seat``, and of each of its fallbacks, that a raise replaced."""
    for item in (seat, *_fallbacks(seat)):
        raised = item.pop("raised", None)
        if isinstance(raised, dict):
            item["model"] = raised.get("from")


def undo_raises(cast: Dict[str, Any]) -> None:
    """Put back every model a raise replaced, in every stage."""
    for stage in cast.get("stages") or {}:
        for seat in _seats(cast, stage):
            _undo_raise(seat)


def raise_seats(cast: Dict[str, Any]) -> None:
    """Put the :data:`RAISED_SEATS` of a dangerous change on opus, each keeping its effort.

    Only a Claude seat on a family of :data:`RAISED_FROM` is raised, and each
    such entry of a listed seat's ``fallback[]``, whatever the seat's own
    provider. What was replaced and why is recorded in ``raised``. A model the
    host chose stays: it is for the seat's own provider, so the fallbacks are
    raised all the same. A seat a cut had put on the light model leaves
    ``cuts``, and is raised from the model it had before.
    """
    for stage, name in RAISED_SEATS:
        why = danger(cast, stage)
        seat = seat_of(cast, stage, name)
        if why is None or seat is None:
            continue
        cuts = cast.get("cuts") or []
        for entry in cuts:
            if (entry.get("action"), entry.get("stage"), entry.get("perspective")) == ("light", stage, name):
                _undo_light(seat, entry["before"])
                cast["cuts"] = [other for other in cuts if other is not entry]
                break
        _undo_raise(seat)
        chosen = host_model(cast, stage, seat) is not None
        for item in _fallbacks(seat) if chosen else (seat, *_fallbacks(seat)):
            model = item.get("model")
            if item.get("provider") != cost_estimate.CLAUDE or not isinstance(model, dict):
                continue
            if cost_estimate.family_of(cost_estimate.CLAUDE, model) not in RAISED_FROM:
                continue
            effort = model.get("effort")
            item["model"] = {"family": RAISED_FAMILY, **({"effort": effort} if effort else {})}
            item["raised"] = {"from": model, "why": why}


# --------------------------------------------------------------------------- the estimate


def _runs(stage: str, units: int) -> int:
    """How many runs of the stage's seat one pass makes."""
    return max(units, 1) if stage == "implement" else 1


def price(cast: Dict[str, Any], units: int, known: Medians) -> float:
    """Set each seat's ``est_cost`` and ``est_basis`` (one run) and the cast's ``est_total``.

    The total holds the casting judge's run at each point too, when the cast
    has a judge, and the approver's one run, when the workflow started at the
    level that has one. A design review the settings skip (:func:`skip_of`) keeps
    its seats, priced, and is left out of the total.
    """
    total = 0.0
    skipped = skip_of(cast) is not None
    judge = cast_mod.judge_seat(cast)
    if judge.get("provider"):
        usd, basis = cost_estimate.estimate(
            pipeline.JUDGE_EVENT, None, judge["provider"], judge.get("model"), known
        )
        judge["est_cost"], judge["est_basis"] = usd, basis
        total += usd * len(JUDGED)
    approver = cast_mod.approver_seat(cast)
    if approver.get("provider") and approver.get("counted") is True:
        usd, basis = cost_estimate.estimate(
            pipeline.APPROVER_EVENT, None, approver["provider"], approver.get("model"), known
        )
        approver["est_cost"], approver["est_basis"] = usd, basis
        total += usd
    for stage in cast.get("stages") or {}:
        for seat in _seats(cast, stage):
            usd, basis = cost_estimate.estimate(
                pipeline.CAST_EVENTS[stage], seat.get("name"), seat.get("provider"), seat.get("model"), known
            )
            seat["est_cost"], seat["est_basis"] = usd, basis
            if not (skipped and stage == DESIGN_REVIEW):
                total += usd * _runs(stage, units)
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


def _undo_light(seat: Dict[str, Any], before: Mapping[str, Any]) -> None:
    """Put back the model ``seat`` had ``before`` a cut to the light one, with the record of its raise.

    What a rule or the host made of the seat since stays.
    """
    seat["model"] = copy.deepcopy(before.get("model"))
    if "raised" in before:
        seat["raised"] = copy.deepcopy(before["raised"])


def restore(cast: Dict[str, Any], ran: Collection[str]) -> None:
    """Undo the cuts of every stage still to run; those of a stage that ran stay."""
    kept: List[Dict[str, Any]] = []
    for entry in cast.get("cuts") or []:
        stage, before = str(entry.get("stage")), entry.get("before")
        if stage in ran or not isinstance(before, dict):
            kept.append(entry)
            continue
        if entry.get("action") == "remove":
            if seat_of(cast, stage, before.get("name")) is None:
                _insert(cast, stage, copy.deepcopy(before))
        else:
            seat = seat_of(cast, stage, before.get("name"))
            if seat is not None:
                _undo_light(seat, before)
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

    A stage in ``ran`` is not cut, nor is a skipped design review (:func:`skip_of`).
    ``only`` takes every cut allowed in that
    one stage instead, whatever the total: the task has spent its ceiling.
    """
    skipped = skip_of(cast) is not None

    def open_(stage: str) -> bool:
        return stage not in ran and only in (None, stage) and not (skipped and stage == DESIGN_REVIEW)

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
        if host_model(cast, stage, seat) is not None:
            return
        if (stage, name) in RAISED_SEATS and is_required(seat) and danger(cast, stage) is not None:
            return
        light = light_seat(stage, seat, known)
        if light is not None:
            before = copy.deepcopy(seat)
            seat.update(light)
            seat.pop("raised", None)  # ``before`` keeps it: the seat is not on opus now
            record(2, "light", stage, name, before)

    for name in OPTIONAL_CUTS:
        for stage in REVIEWING:
            seat = seat_of(cast, stage, name)
            if seat is None or seat.get("required") or seat.get("source") == HOST:
                continue
            seats = _seats(cast, stage)
            # The last seat stays whatever it is: the host may have removed the required ones.
            if open_(stage) and not fits() and len(seats) > 1:
                seats[:] = [other for other in seats if other is not seat]
                record(1, "remove", stage, name, copy.deepcopy(seat))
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

    The host's word to go on with an infeasible cast (``infeasible_ack``) was
    about the cost it was shown: it lapses when that rises, or when the cast fits.
    """
    limit = float(cast["ceiling"]["limit_usd"])
    floor = copy.deepcopy(cast)
    cut(floor, limit, units, known, ran)
    over = float(floor["est_total"]) > limit
    cast["status"] = "infeasible" if over else "ok"
    cast["mandatory_est"] = floor["est_total"] if over else None
    ack = cast.get("infeasible_ack")
    if isinstance(ack, dict) and (
        not over or float(floor["est_total"]) > float(ack.get("mandatory_est") or 0.0)
    ):
        cast["infeasible_ack"] = None


def set_ceiling(cast: Dict[str, Any], usd: float, source: str) -> None:
    """Give ``cast`` the ceiling ``usd``; an overspend it covers is over."""
    cast["ceiling"] = {"issue_usd": usd, "limit_usd": limit_of(usd), "source": source}
    over = cast.get("over_ceiling")
    if isinstance(over, dict) and float(over.get("spent_usd") or 0.0) <= usd:
        cast["over_ceiling"] = None


def acknowledge(cast: Dict[str, Any], reason: str, at: str) -> None:
    """Record the host's word to go on with the priced, infeasible ``cast`` (:func:`verdict` lapses it)."""
    cast["infeasible_ack"] = {"at": at, "mandatory_est": cast["mandatory_est"], "reason": reason}


def awaits_host(cast: Mapping[str, Any]) -> bool:
    """Whether the cast is infeasible and the host has not said to go on (``gates.level: A`` stops on it)."""
    return (
        cast_mod.has_bench(cast)
        and cast.get("status") == "infeasible"
        and not isinstance(cast.get("infeasible_ack"), dict)
    )


# --------------------------------------------------------------------------- display


def cost_section(cast: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The estimate, what it leaves out, the raises, the cuts and the gaps as ``--json`` carries them;
    None for a cast with no bench."""
    if not cast_mod.has_bench(cast) or not isinstance(cast.get("ceiling"), dict):
        return None
    kept = ("step", "action", "stage", "perspective", "saved_usd")
    skip = skip_of(cast)
    return {
        "status": cast.get("status"),
        "ceiling": dict(cast["ceiling"]),
        "est_total": cast.get("est_total"),
        "skipped": dict(skip, stage=DESIGN_REVIEW) if skip is not None else None,
        "mandatory_est": cast.get("mandatory_est"),
        "over_ceiling": cast.get("over_ceiling"),
        "raised": _raised(cast),
        "cuts": [{key: entry.get(key) for key in kept} for entry in cast.get("cuts") or []],
        "gaps": [dict(gap) for gap in cast.get("gaps") or [] if isinstance(gap, dict)],
        "infeasible_ack": cast.get("infeasible_ack"),
        "judge": {point: _judged(cast, point) for point in JUDGED},
        "host": [dict(entry) for entry in cast.get("host") or [] if isinstance(entry, dict)],
    }


def _raised(cast: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Each seat, and each fallback of one (``fallback``: whether it is one), on opus for a danger."""
    return [
        {
            "stage": stage,
            "perspective": name,
            "fallback": item is not seat,
            "from": item["raised"].get("from"),
            "why": item["raised"].get("why"),
        }
        for stage, name in RAISED_SEATS
        for seat in [seat_of(cast, stage, name)]
        if seat is not None
        for item in (seat, *_fallbacks(seat))
        if isinstance(item.get("raised"), dict)
    ]


def _judged(cast: Mapping[str, Any], point: str) -> Optional[Dict[str, Any]]:
    """What the casting judge came to at ``point``; None while it has not been asked there."""
    found = point_of(cast, point)
    if found.get("risk") is None and not found.get("error"):
        return None
    kept = ("status", "risk", "error", "added", "ignored", "risky_units")
    return {key: found[key] for key in kept if key in found}


def _judge_lines(judged: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    for point, found in judged.items():
        if found is None:
            continue
        if found.get("error"):
            lines.append("judge (%s): no answer (%s); the rules' cast is used" % (point, found["error"]))
            continue
        units = ", ".join(found.get("risky_units") or [])
        marked = "; risky units: %s" % units if units else ""
        lines.append("judge (%s): risk %s%s" % (point, found["risk"], marked))
    return lines


def _host_lines(host: Sequence[Mapping[str, Any]]) -> List[str]:
    lines: List[str] = []
    for entry in host:
        seat = ("%s %s" % (entry.get("stage"), entry.get("perspective") or "")).strip()
        if entry.get("action") == MODEL:
            lines.append("host: %s on %s" % (seat, entry.get("family")))
        elif entry.get("action") == REMOVE:
            lines.append("host: %s removed%s" % (seat, " (it is required)" if entry.get("forced") else ""))
        else:
            lines.append("host: %s added" % seat)
    return lines


#: Where a ceiling came from, as the estimate names it; any other source is the default's.
_CEILING_FROM: Mapping[str, str] = {"global": "budget.issue_usd", HOST: "set by the host"}


def usd_text(value: Any) -> str:
    return "$%.2f" % float(value or 0.0)


def cost_lines(found: Optional[Mapping[str, Any]]) -> List[str]:
    """:func:`cost_section`'s estimate against the limit, what it leaves out, what the judge and the host
    said, each raise, each cut, and an infeasible or overspent cast."""
    if found is None:
        return []
    ceiling = found["ceiling"]
    line = "estimate: %s of the %s limit (%d%% of %s, %s)" % (
        usd_text(found["est_total"]),
        usd_text(ceiling.get("limit_usd")),
        round(LIMIT_SHARE * 100),
        usd_text(ceiling.get("issue_usd")),
        _CEILING_FROM.get(str(ceiling.get("source")), "the default budget.issue_usd"),
    )
    lines = [line]
    skip = found["skipped"]
    if skip is not None:
        lines.append("not in the estimate: %s, %s" % (skip["stage"], skip_setting(skip)))
    lines += [*_judge_lines(found["judge"]), *_host_lines(found["host"])]
    for entry in found["raised"]:
        what = "the Claude fallback of " if entry["fallback"] else ""
        lines.append(
            "raised: %s%s %s to %s, %s"
            % (what, entry["stage"], entry["perspective"], RAISED_FAMILY, entry["why"])
        )
    for entry in found["cuts"]:
        seat = "%s %s" % (entry["stage"], entry["perspective"] or "")
        if entry["action"] == "remove":
            what = "%s left out" % seat.strip()
        else:
            what = "%s on the light model" % seat.strip()
        lines.append("cut: %s (saves %s)" % (what, usd_text(entry["saved_usd"])))
    if found["status"] == "infeasible":
        lines.append(
            "INFEASIBLE: the seats that may not be cut are estimated at %s, over the limit; they all stay"
            % usd_text(found["mandatory_est"])
        )
        ack = found["infeasible_ack"]
        if isinstance(ack, dict):
            lines.append("host: go on at %s: %s" % (usd_text(ack.get("mandatory_est")), ack.get("reason")))
    over = found["over_ceiling"]
    if isinstance(over, dict):
        lines.append(
            "OVER THE CEILING: the task had spent %s of %s at %s (%d run(s) with no price, estimated); "
            "each later stage takes every cut allowed"
            % (
                usd_text(over.get("spent_usd")),
                usd_text(over.get("issue_usd")),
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


def seated_lines(cast: Dict[str, Any]) -> List[str]:
    """One line per stage of the cast: its seats, in run order; a skipped review (:func:`skip_of`) says so."""
    lines = {
        stage: "%-13s %s" % (stage, ", ".join(map(cast_mod.seat_label, cast_mod.seats(cast, stage))))
        for stage in cast_mod.stages_of(cast)
    }
    if skip_of(cast) is not None:
        lines[DESIGN_REVIEW] += " (only if the review turns out to be required)"
    return list(lines.values())


def shown_lines(cast: Dict[str, Any]) -> List[str]:
    """The whole cast as the human is asked about it: every stage's seats, the estimate and the gaps."""
    found = cost_section(cast)
    return [*seated_lines(cast), *cost_lines(found), *gap_lines(found)]
