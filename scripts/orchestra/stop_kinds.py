"""The kinds a scope stop records (T4 plan, 1.2 and 1.5): a leaf with no imports.

``changeset`` (which finds the change-set kinds) and ``home_state`` (which
records a stop) both import these, so neither imports the other for them.
"""

from __future__ import annotations

from typing import Tuple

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
