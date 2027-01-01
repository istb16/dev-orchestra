"""The shape of a reviewer panel, and the edits a command makes to one.

``config`` re-exports the names other modules read through it.
"""

from __future__ import annotations

import re
from typing import Any, Dict, NamedTuple, Optional


class PanelKeys(NamedTuple):
    """Where one reviewer panel is written in a file."""

    #: The dotted key of the panel's list.
    reviewers: str
    #: The dotted key of the reviewers added to whatever panel is inherited.
    extras: str


#: The code review panel, and the design review's own.
CODE_PANEL = PanelKeys("reviewers", "reviewers_extra")
DESIGN_PANEL = PanelKeys("review.design.reviewers", "review.design.reviewers_extra")


class ReviewerOrigin(NamedTuple):
    """Where one reviewer of the effective panel was written."""

    #: ``default`` (the fit, or the built-in panel), ``global`` or ``project``.
    layer: str
    #: ``reviewers`` or ``reviewers_extra``, or the design panel's
    #: ``review.design.reviewers`` or ``review.design.reviewers_extra``.
    key: str
    #: The index in that file's list. Not ``index``, which ``tuple`` owns.
    position: int

    @property
    def extra(self) -> bool:
        """Whether this reviewer is one of a file's extras, of either panel."""
        return self.key in (CODE_PANEL.extras, DESIGN_PANEL.extras)

    @property
    def design(self) -> bool:
        """Whether this reviewer was written under ``review.design``."""
        return self.key in DESIGN_PANEL

    def label(self) -> str:
        """``fit``, ``global``, ``project``, ``global extra`` or ``project extra``.

        A design panel's own entries read ``global design``, ``project design
        extra`` and so on; a seat it copied from the code panel keeps that
        seat's label.
        """
        if self.design:
            if self.extra:
                return "%s design extra" % self.layer
            return "%s design" % ("fit" if self.layer == "default" else self.layer)
        if self.extra:
            return "%s extra" % self.layer
        return "fit" if self.layer == "default" else self.layer


def make_reviewer(
    reviewer_id: str,
    provider: str,
    family: Optional[str],
    role: str = "general",
    version: str = "latest",
    model_id: Optional[str] = None,
    effort: Optional[str] = None,
) -> Dict[str, Any]:
    reviewer: Dict[str, Any] = {"id": reviewer_id, "provider": provider}
    model: Dict[str, Any] = {}
    if family:
        model["family"] = family
    model["version"] = version
    if model_id:
        model["id"] = model_id
    if effort:
        model["effort"] = effort
    reviewer["model"] = model
    reviewer["role"] = role
    return reviewer


def suggest_reviewer_id(data: Dict[str, Any], provider: str, role: str) -> str:
    """Build a unique, readable reviewer id such as ``codex-security-2``."""
    base = "%s-%s" % (provider, re.sub(r"[^a-z0-9]+", "-", role.lower()).strip("-") or "general")
    existing = {r.get("id") for r in (data.get("reviewers") or []) if isinstance(r, dict)}
    if base not in existing:
        return base
    counter = 2
    while "%s-%d" % (base, counter) in existing:
        counter += 1
    return "%s-%d" % (base, counter)
