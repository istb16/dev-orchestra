"""Every run a configuration would make: each role and each reviewer.

``config`` re-exports the names other modules read through it.
"""

from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Optional, Sequence

from . import roles as roles_mod
from .config_common import ROLES_KEY, role_key
from .config_keys import get_path
from .config_reviewers import DESIGN_PANEL, ReviewerOrigin


class SeatRun(NamedTuple):
    """One run a role or a reviewer would make."""

    #: ``role`` or ``reviewer``: what every consumer dispatches on.
    kind: str
    #: ``roles.architect`` or ``reviewers[0]``.
    label: str
    #: ``role architect`` or ``reviewer <id>``.
    display: str
    #: Set for a reviewer only.
    reviewer_id: str
    #: The role's spec, or the reviewer.
    spec: Dict[str, Any]
    #: For a role: its ``roles.ROLES`` name.
    role: str = ""
    #: A reviewer's place in the panel, non-mappings counted.
    position: int = -1
    #: ``code`` or ``design``: the reviewer panel a reviewer seat is in.
    panel: str = "code"


def role_seats(data: Dict[str, Any], writes: bool) -> List[SeatRun]:
    """One seat per mapping entry of ``roles:`` that names a launched role that writes, or that only reads.

    Broken entries and unknown names are skipped: ``validate`` reports those.
    """
    block = data.get(ROLES_KEY)
    seats: List[SeatRun] = []
    for name, spec in block.items() if isinstance(block, dict) else ():
        row = roles_mod.ROLES.get(name) if isinstance(name, str) else None
        if row is None or not row.launched or bool(row.writes) != writes or not isinstance(spec, dict):
            continue
        seats.append(SeatRun("role", role_key(name), "role %s" % name, "", spec, role=name))
    return seats


def reviewer_seats(
    data: Dict[str, Any], design_origins: Optional[Sequence[ReviewerOrigin]] = None
) -> List[SeatRun]:
    """Each mapping reviewer, at its place in the panel: a non-mapping before it still counts.

    The code panel, then the design panel when a file sets one. A design seat
    copied from the code panel that runs as the code seat of its id does --
    the same provider and options -- is that seat's run and is not listed
    twice; it is refused and warned about as that seat. A seat a file wrote
    under ``review.design`` is always listed, so it meets its own layer's
    rules whatever code seat it resembles. ``design_origins`` says which is
    which; without them (data never composed by ``load``) a design seat that
    runs as its code seat is taken for a copy.
    """
    seats: List[SeatRun] = []
    reviewers = data.get("reviewers")
    code: Dict[str, Dict[str, Any]] = {}
    for index, reviewer in enumerate(reviewers if isinstance(reviewers, list) else []):
        if not isinstance(reviewer, dict):
            continue
        reviewer_id = str(reviewer.get("id") or "")
        code.setdefault(reviewer_id, reviewer)
        display = "reviewer %s" % (reviewer_id or index + 1)
        label = "reviewers[%d]" % index
        seats.append(SeatRun("reviewer", label, display, reviewer_id, reviewer, position=index))
    design = get_path(data, DESIGN_PANEL.reviewers)
    for index, reviewer in enumerate(design if isinstance(design, list) else []):
        if not isinstance(reviewer, dict):
            continue
        reviewer_id = str(reviewer.get("id") or "")
        if design_origins is None:
            copied = True
        else:
            origin = design_origins[index] if index < len(design_origins) else None
            copied = origin is not None and not origin.design
        if copied and same_run(reviewer, code.get(reviewer_id)):
            continue
        display = "design reviewer %s" % (reviewer_id or index + 1)
        label = "%s[%d]" % (DESIGN_PANEL.reviewers, index)
        seat = SeatRun("reviewer", label, display, reviewer_id, reviewer, position=index, panel="design")
        seats.append(seat)
    return seats


def same_run(reviewer: Any, other: Any) -> bool:
    """Whether two reviewer entries run on the same provider with the same options."""
    if not isinstance(reviewer, dict) or not isinstance(other, dict):
        return False
    same_provider = reviewer.get("provider") == other.get("provider")
    return same_provider and reviewer.get("options") == other.get("options")


def read_only_seats(
    data: Dict[str, Any], design_origins: Optional[Sequence[ReviewerOrigin]] = None
) -> List[SeatRun]:
    """Each reading role under ``roles:``, then every reviewer (``reviewer_seats``)."""
    return role_seats(data, writes=False) + reviewer_seats(data, design_origins)
