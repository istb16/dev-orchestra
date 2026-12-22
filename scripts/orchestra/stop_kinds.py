"""The kinds a scope stop records (T4 plan, 1.2 and 1.5): a leaf with no imports.

``changeset`` (which finds the change-set kinds) and ``home_state`` (which
records a stop) both import these, so neither imports the other for them.
"""

from __future__ import annotations

from typing import Any, Mapping, NamedTuple, Optional, Tuple

#: The kinds ``changeset.classify`` finds in a change set, in the order it looks for them.
CHANGESET_KINDS: Tuple[str, ...] = (
    "unreadable",
    "git-dir",
    "outside-repo",
    "protected",
    "symlink",
    "rename",
    "delete",
    "mode",
    "outside-plan",
)

#: The stop ``stages_build.fix`` records when a rollback could not restore every
#: file (T4 plan, 1.5); never a change-set kind.
PARTIAL_APPLY = "partial-apply"

#: The kinds a scope stop records: T2's three found before the change set
#: (section 4a), then the change set's own, then the fix's apply-back stop.
STOP_KINDS: Tuple[str, ...] = ("ref", "workflow", "survivor", *CHANGESET_KINDS, PARTIAL_APPLY)

#: The stop of a fix nobody could check: every run failed, or its budget is spent.
UNREVIEWED_FIX = "unreviewed-fix"

#: The stop of a fix whose check found something for the human.
FIX_CHECK = "fix-check"

#: The kinds of a fix stop (T5, ``fix_check``). They hold one workflow, not the
#: repository: written to its ``state["fix_stop"]``, never to ``scope_stop`` or
#: the home, and refused only by that workflow's own stages.
WORKFLOW_STOP_KINDS: Tuple[str, ...] = (UNREVIEWED_FIX, FIX_CHECK)

#: The ``state.json`` key of a fix stop, and the name the home pins it under.
FIX_STOP = "fix_stop"

#: The field of a fix stop the home could not pin: false, and there only then.
PINNED = "pinned"

#: The kind of a fix stop whose record cannot be read: it still holds.
UNKNOWN = "unknown"

#: What every command says of a fix stop: its kind, and what the human is shown.
FIX_STOP_NOTE = "the fix check needs the human (%s): show them %s; only `stop clear --note` lifts it"


class FixStop(NamedTuple):
    """A recorded fix stop, as every command reads it (:func:`read_fix_stop`)."""

    #: One of :data:`WORKFLOW_STOP_KINDS`, or :data:`UNKNOWN`.
    kind: str
    #: The report to show the human, or words for one the record does not name.
    report: str

    @property
    def note(self) -> str:
        return FIX_STOP_NOTE % (self.kind, self.report)


def read_fix_stop(state: Mapping[str, Any]) -> Optional[FixStop]:
    """The fix stop ``state`` (or a ``stop clear`` event) holds under :data:`FIX_STOP`, or None.

    Any value but null is a stop: one that is no mapping, or names no known
    kind, is :data:`UNKNOWN`, never no stop at all.
    """
    found = state.get(FIX_STOP)
    if found is None:
        return None
    data: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
    kind, report = data.get("kind"), data.get("report")
    known = isinstance(kind, str) and kind in WORKFLOW_STOP_KINDS
    return FixStop(
        str(kind) if known else UNKNOWN, report if isinstance(report, str) and report else "its report"
    )
