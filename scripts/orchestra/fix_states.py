"""What a fix check's event may say, and whether a fix still owes one (T5): a leaf with no package imports.

``fix_check`` (which makes the check) and ``stage_gate`` (which refuses
``accept`` and another ``fix`` without it) both read these, so neither
restates the other's words.

A check is owed from before the fix's first file is written: ``fix`` puts the
check's inputs in ``state.json`` under :data:`OWED` (``fix_check.owe``), and
they go only when nothing of the fix was left applied, or a check settled it
(``fix_check.clear_owed``). The fix's own event owes it as well
(:data:`CHECK_OWED`), for what reads the run log.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple

#: The event stage of the check, and of the fix it is of.
STAGE = "fix_check"
FIX_STAGE = "review_fixer"

#: The ``check`` values of a ``fix_check`` event (its record's ``status``).
OK = "ok"
FAILED = "failed"
BUDGET_SPENT = "budget-spent"
CONFLICTS = "conflicts"
PARTIAL_APPLY = "partial-apply"

#: Those that settle what a fix owes: the check ran, or could not.
CHECK_SETTLED: Tuple[str, ...] = (OK, FAILED, BUDGET_SPENT)

#: The field of an ``ok`` fix event that owes a check. An event of an older
#: workflow has none, and owes one only while its conflicts were noted.
CHECK_OWED = "check_owed"

#: The ``state.json`` key of the check a fix owes, holding its inputs under the
#: names the fix's event has them.
OWED = "fix_check_owed"


def _owed_event(state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The last applied fix's event, when no ``fix_check`` event after it settles what it owes."""
    waiting = False
    events = state.get("events")
    for event in reversed(events if isinstance(events, list) else []):
        if not isinstance(event, dict):
            continue
        if event.get("stage") == STAGE:
            if event.get("check") in CHECK_SETTLED:
                return None
            waiting = waiting or event.get("check") == CONFLICTS
        elif event.get("stage") == FIX_STAGE and event.get("status") == "ok":
            return event if waiting or event.get(CHECK_OWED) is True else None
    return None


def owed_check(state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The fix whose check has not been made, as its event names it, or None.

    The event when it is there; else :data:`OWED`, which a fix cut short
    before its event left. Any value there but null owes a check, one that is
    no mapping with no inputs.
    """
    event = _owed_event(state)
    if event is not None:
        return event
    found = state.get(OWED)
    if found is None:
        return None
    return dict(found) if isinstance(found, Mapping) else {}
