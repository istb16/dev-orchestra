"""Where the change of a workflow starts: the commit ``start`` recorded, as the code review takes it.

``HEAD`` says nothing about what a task changed once the task commits. The
commit ``HEAD`` was at when the workflow started does, and it is pinned in the
2.0 home, out of reach of the roles whose work is under review.

The base errs on the side of too much: after a merge, a pull or a rebase it
takes in commits of others too, and :attr:`ReviewBase.covers` says so. What
the task committed is never left out.
"""

from __future__ import annotations

from typing import NamedTuple, Optional

from . import acceptance as acceptance_mod
from . import home_state
from . import workspace as ws
from .review_snapshot import ReviewError

NOT_RECORDED = (
    "this workflow started before the commit it starts from was recorded: only what is not committed "
    "is under review"
)


class ReviewBase(NamedTuple):
    """The commit a workflow's change is taken from."""

    #: A full commit id; "" when the workflow started before the first commit.
    commit: str
    #: What the change covers, in words; "" when it is what is not committed, as a reader expects.
    covers: str


def record(store: home_state.Store, workspace: ws.Workspace) -> None:
    """Pin the commit ``HEAD`` names now, for ``start``."""
    home_state.record_review_base(store, workspace.workflow, acceptance_mod.head_commit(workspace.root) or "")


def of_workflow(store: Optional[home_state.Store], workspace: ws.Workspace) -> ReviewBase:
    """What the whole change of ``workspace``'s workflow is taken from now.

    The merge base of the recorded commit and ``HEAD``, so a branch rebased
    since is not shown its old commits undone. :class:`ReviewError` when the
    recorded commit is gone: nothing can then tell what the task changed.
    """
    root = workspace.root
    head = acceptance_mod.head_commit(root) or ""
    recorded = home_state.review_base(store, workspace.workflow) if store is not None else None
    if recorded is None:
        return ReviewBase(head, NOT_RECORDED)
    if recorded == head:
        return ReviewBase(head, "")
    if not recorded:
        return ReviewBase("", "the change is everything in the repository: it had no commit at `start`")
    code, _, _ = ws.git(["cat-file", "-e", "%s^{commit}" % recorded], root)
    if code != 0:
        raise ReviewError(
            "the commit this workflow started from (%s) is not in this repository any more, so what the "
            "task changed cannot be told: fetch it from where it still is, then run this "
            "again" % recorded
        )
    code, out, _ = ws.git(["merge-base", recorded, head], root) if head else (1, "", "")
    base = out.strip()
    if code != 0 or not ws.is_tree_id(base):
        return ReviewBase(
            recorded,
            "the change is everything that differs from commit %s, where the workflow started: HEAD "
            "shares no history with it" % recorded[:12],
        )
    code, out, _ = ws.git(["rev-list", "--count", "%s..%s" % (base, head)], root)
    count = out.strip() if code == 0 else ""
    commits = ws.plural(int(count), "commit") if count.isdigit() else "the commits"
    since = "commit %s, where the workflow started" % recorded[:12]
    if base != recorded:
        since = "commit %s, the last one HEAD shares with where the workflow started (%s)" % (
            base[:12],
            recorded[:12],
        )
    return ReviewBase(
        base,
        "the change is everything since %s: %s and what is not committed. What a merge, a pull or a "
        "rebase brought in from elsewhere is part of it" % (since, commits),
    )
