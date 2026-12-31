"""The 2.0 view of a configuration: who sits in each launched role.

2.0 names every seat a role (``roles.ROLES``); a configuration names them in
``roles:`` (``roles.<role>: {provider, model}``, T1 plan section 9). Until a
file does, each role is seated from the 1.x block that did its job:

=========================================================  =======================
role                                                       seated from
=========================================================  =======================
``architect``, ``questioner``                              ``architect``
``implementer``                                            ``implementer``
``fixer``                                                  ``review_fixer``
``judge_risk``                                             ``risk_judge``
``judge_units`` (strict)                                   ``units_judge``
``judge_cast``, ``approver``, ``fix_checker``              ``orchestrator``
``code_reviewer``, ``sweep_reviewer``                      the code panel (``reviewers``)
``design_reviewer``                                        the design panel
=========================================================  =======================

A role ``roles:`` names is taken from there, whole, and the 1.x block is not
read for it -- unless the project file names the role by its 1.x block: a
global ``roles:`` entry is then left out when the files are merged
(``config.compose``), so the project's spelling wins either way. The 1.x
policy applies to every seat, from either source: a reading seat whose
provider came with the project file and cannot be held to reading is
refused, and ``judge_units`` refuses such a provider from any file; a
writing seat whose local-only options or raw arguments came with the
project file is refused (``config_policy.project_write_refusals``, which
looks at the 1.x blocks: a ``roles:`` entry has no options). A writing seat
(the implementer, the fixer) is also held to the adapter's writing-role
allowlist when it is built, by the check the run makes
(``providers.base.static_writing_problems``): an adapter with no
``push_guard_sandbox`` is refused, and so is an option the allowlist does
not take (codex ``sandbox: danger-full-access``, a raw argument). Nothing
here starts a CLI.

Importing this module loads the provider registry, as ``config_policy`` does.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Set, Tuple

from . import roles as roles_mod
from .config import ROLES_KEY, STRICT_READ_ONLY_BLOCKS, STRICT_V2_ROLES, LoadedConfig
from .config_policy import (
    STRICT_SEAT_SUFFIX,
    project_raw_arg_refusals,
    project_write_refusals,
    reviewer_raw_arg_refusals,
)
from .providers import get_provider, unenforced_warning, warned_enforcement
from .providers.base import static_writing_problems

#: The 1.x block each role is seated from when ``roles:`` does not name it.
DERIVED_FROM: Mapping[str, str] = MappingProxyType(
    {
        "architect": "architect",
        "questioner": "architect",
        "implementer": "implementer",
        "fixer": "review_fixer",
        "judge_risk": "risk_judge",
        "judge_units": "units_judge",
        "judge_cast": "orchestrator",
        "approver": "orchestrator",
        "fix_checker": "orchestrator",
    }
)

#: The 1.x panel each reviewer role is seated from: ``code`` or ``design``.
REVIEWER_PANELS: Mapping[str, str] = MappingProxyType(
    {"code_reviewer": "code", "sweep_reviewer": "code", "design_reviewer": "design"}
)

#: The perspective of a reviewer entry that names no ``role``.
GENERAL_PERSPECTIVE = "general"


class Seat(NamedTuple):
    """One run a launched role would make."""

    role: str
    provider: str
    #: The 1.x model spec shape, or None to let the CLI pick.
    model: Optional[Dict[str, Any]]
    #: The 1.x block's options; ``roles:`` entries have none.
    options: Dict[str, Any]
    #: Where it was written: ``roles.code_reviewer``, ``architect``, ``reviewers[0]``.
    source: str
    #: The file the provider came from: ``project``, ``global`` or ``default``.
    layer: str
    #: True for a seat that refuses a provider only warned about.
    strict: bool
    #: Set for a seat taken from a reviewer panel.
    reviewer_id: str = ""
    #: A reviewer seat's perspective: the panel entry's ``role`` (``general``
    #: when it names none), or ``general`` for a ``roles.<reviewer role>``
    #: entry; "" for every other role. ``cast`` matches perspectives on it.
    perspective: str = ""


class SeatView(NamedTuple):
    """Every seat, and why any of them is refused."""

    seats: Tuple[Seat, ...]
    #: ``<role> (<source>): <why>``, one per refusal.
    problems: Tuple[str, ...]
    #: ``(role, source)`` of every seat refused: what code tests membership on, not ``problems``' text.
    refused: FrozenSet[Tuple[str, str]] = frozenset()

    def is_refused(self, seat: Seat) -> bool:
        """Whether the configuration refuses ``seat`` (one ``problems`` entry or more names it)."""
        return (seat.role, seat.source) in self.refused

    def of(self, role: str) -> List[Seat]:
        """The seats of ``role``, in order; several for a reviewer role."""
        return [seat for seat in self.seats if seat.role == role]


def _spec_seat(role: str, spec: Dict[str, Any], source: str, layer: str) -> Seat:
    options = spec.get("options")
    model = spec.get("model")
    return Seat(
        role=role,
        provider=str(spec.get("provider") or ""),
        model=dict(model) if isinstance(model, dict) else None,
        options=dict(options) if isinstance(options, dict) else {},
        source=source,
        layer=layer,
        strict=source in STRICT_READ_ONLY_BLOCKS,
    )


def _reviewer_seats(loaded: LoadedConfig, role: str, panel: str) -> List[Seat]:
    if panel == "design":
        reviewers = loaded.design_reviewers()
        origin_of = loaded.design_reviewer_origin
    else:
        reviewers = loaded.reviewers()
        origin_of = loaded.reviewer_origin
    seats: List[Seat] = []
    for index, reviewer in enumerate(reviewers):
        if not isinstance(reviewer, dict):
            continue
        origin = origin_of(index)
        seat = _spec_seat(role, reviewer, "%s[%d]" % (origin.key, origin.position), origin.layer)
        seats.append(
            seat._replace(
                reviewer_id=str(reviewer.get("id") or ""),
                perspective=str(reviewer.get("role") or GENERAL_PERSPECTIVE),
            )
        )
    return seats


def _derived(loaded: LoadedConfig, role: str) -> List[Seat]:
    """``role``'s seats when ``roles:`` does not name it."""
    panel = REVIEWER_PANELS.get(role)
    if panel is not None:
        return _reviewer_seats(loaded, role, panel)
    block = DERIVED_FROM.get(role)
    spec = loaded.data.get(block) if block else None
    if not isinstance(spec, dict):
        return []
    seat = _spec_seat(role, spec, block or "", loaded.layer_of([block, "provider"]))
    # The 1.x units judge was strict; so is its 2.0 role, from either source.
    return [seat._replace(strict=seat.strict or role in STRICT_V2_ROLES)]


def _named(loaded: LoadedConfig, role: str) -> Optional[Seat]:
    """``role``'s seat from ``roles:``, or None when it names none."""
    block = loaded.data.get(ROLES_KEY)
    spec = block.get(role) if isinstance(block, dict) else None
    if not isinstance(spec, dict):
        return None
    label = "%s.%s" % (ROLES_KEY, role)
    # An entry is only ``{provider, model}`` (``ROLES_ENTRY_KEYS``): anything
    # else is validate's to refuse, not a seat's to carry.
    entry = {key: value for key, value in spec.items() if key != "options"}
    seat = _spec_seat(role, entry, label, loaded.layer_of([ROLES_KEY, role, "provider"]))
    perspective = GENERAL_PERSPECTIVE if role in REVIEWER_PANELS else ""
    return seat._replace(strict=seat.strict or role in STRICT_V2_ROLES, perspective=perspective)


def writing_seat_problems(
    role: str, provider_name: str, options: Optional[Dict[str, Any]] = None
) -> List[str]:
    """Why ``provider_name`` may not take the writing ``role`` with
    ``options``: an adapter without ``push_guard_sandbox``, or what its
    writing-role allowlist refuses, by the same check the run makes
    (``providers.base.static_writing_problems``). Reads no ``--help``: that
    is the run's."""
    try:
        provider = get_provider(provider_name)
    except Exception as exc:
        return ["provider %r cannot be loaded: %s" % (provider_name, exc)]
    try:
        return static_writing_problems(provider, role, dict(options or {}))
    except Exception as exc:  # a broken adapter must not hide the rest of the report
        return ["the writing-role allowlist could not be checked: %s" % exc]


def _reading_problems(seat: Seat, refused: Dict[str, str], by_id: Dict[str, str]) -> List[str]:
    found = by_id.get(seat.reviewer_id) if seat.reviewer_id else refused.get(seat.source)
    if found:
        return [found]
    if seat.strict:
        enforcement = warned_enforcement(seat.provider)
        if enforcement is not None:
            return [unenforced_warning(seat.provider, enforcement) + STRICT_SEAT_SUFFIX]
    return []


def seats(loaded: LoadedConfig) -> SeatView:
    """Every launched role's seats, in ``roles.LAUNCHED`` order, and the
    refusals of any of them; a role with no seat is left out (a judge whose
    1.x block is not set)."""
    found: List[Seat] = []
    problems: List[str] = []
    refused_seats: Set[Tuple[str, str]] = set()
    refused = project_raw_arg_refusals(loaded)
    write_refused = project_write_refusals(loaded)
    by_panel = {panel: reviewer_raw_arg_refusals(loaded, panel) for panel in ("code", "design")}
    for role in roles_mod.LAUNCHED:
        named = _named(loaded, role)
        role_seats = [named] if named is not None else _derived(loaded, role)
        row = roles_mod.role(role)
        for seat in role_seats:
            found.append(seat)
            if row.writes:
                why = writing_seat_problems(role, seat.provider, seat.options)
                if seat.source in write_refused:
                    why.append(write_refused[seat.source])
            else:
                by_id = by_panel.get(REVIEWER_PANELS.get(role, ""), {})
                why = _reading_problems(seat, refused, by_id)
            problems.extend("%s (%s): %s" % (role, seat.source, message) for message in why)
            if why:
                refused_seats.add((role, seat.source))
    return SeatView(tuple(found), tuple(problems), frozenset(refused_seats))
