"""The roles 2.0 launches, and what each one may do.

1.x knew only three modes, and a seat's capabilities were whatever its mode
implied. 2.0 names every seat a role -- the architect, each reviewer, each
judge, the implementer and the fixer -- and the push guard, the clearance
check and the stage runner all need one answer to "what may this role do":
whether it writes, where, what it may run, and that it never pushes, merges or
reaches the network. That answer lives here, in one frozen table, so that no
caller can loosen a role for one run.

A leaf: it imports nothing from the package, so ``providers.base``,
``push_guard`` and ``verified`` can all import it without a cycle. The mode
names live here for the same reason; ``providers.base`` imports and
re-exports them.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Dict, FrozenSet, Mapping, Tuple

# Execution modes shared by every adapter.
MODE_PLAN = "plan"  # investigate / design, must not modify files
MODE_IMPLEMENT = "implement"  # allowed to modify the working tree
MODE_REVIEW = "review"  # read-only, produces a review report

READ_ONLY_MODES: Tuple[str, ...] = (MODE_PLAN, MODE_REVIEW)

#: What ``Capabilities.writes`` may say.
WRITES_NONE = "none"
WRITES_WORKTREE = "worktree"
WRITES_THROWAWAY = "throwaway_worktree"

#: What ``Role.sandbox`` may say: held to reading, or writing with no network.
SANDBOX_READ_ONLY = "read_only"
SANDBOX_WRITE_NO_NETWORK = "write_no_network"

#: The role that drives the stages; never launched as a provider run.
CONDUCTOR = "conductor"


class RoleError(ValueError):
    """A role name that is unknown, or names a role that is never launched."""


@dataclass(frozen=True)
class Capabilities:
    """What a role may read, write and run. ``network``, ``push`` and
    ``merge`` are False for every role; the table is checked for it."""

    #: Any of "repo", "request", "decisions", "history", "snapshot", "scope",
    #: "plan", "prompt_only", "unit_worktree", "throwaway_worktree".
    reads: FrozenSet[str]
    #: :data:`WRITES_NONE`, :data:`WRITES_WORKTREE` or :data:`WRITES_THROWAWAY`.
    writes: str
    #: Empty, ``{"tests", "lint", "build"}`` or ``{"related_tests", "lint"}``.
    runs: FrozenSet[str]
    #: "stdout", "stdout_json" or "tree".
    output: str
    #: True when a run must never continue an earlier session.
    fresh_session: bool
    network: bool = False
    push: bool = False
    merge: bool = False


@dataclass(frozen=True)
class Role:
    """One row of :data:`ROLES`."""

    name: str
    capabilities: Capabilities
    #: False only for the conductor.
    launched: bool
    #: One of the modes above; "" for a role that is never launched.
    mode: str
    #: :data:`SANDBOX_READ_ONLY` or :data:`SANDBOX_WRITE_NO_NETWORK`; "" when not launched.
    sandbox: str
    #: True when the caller wraps the run in ``push_guard.RefState``.
    ref_check: bool

    @property
    def writes(self) -> bool:
        """Whether a run of this role may change files."""
        return self.capabilities.writes != WRITES_NONE


_REVIEW_READS = frozenset({"repo", "request", "decisions", "snapshot", "scope"})


def _reader(name: str, mode: str, reads: FrozenSet[str], output: str, fresh: bool) -> Role:
    return Role(
        name=name,
        capabilities=Capabilities(
            reads=reads, writes=WRITES_NONE, runs=frozenset(), output=output, fresh_session=fresh
        ),
        launched=True,
        mode=mode,
        sandbox=SANDBOX_READ_ONLY,
        ref_check=False,
    )


def _table() -> Dict[str, Role]:
    rows = [
        _reader(name, MODE_PLAN, frozenset({"repo", "request", "decisions", "history"}), "stdout", False)
        for name in ("architect", "questioner")
    ]
    rows += [
        _reader(name, MODE_REVIEW, _REVIEW_READS, "stdout", False)
        for name in ("design_reviewer", "code_reviewer", "sweep_reviewer", "fix_checker")
    ]
    rows += [
        _reader(name, MODE_REVIEW, frozenset({"prompt_only"}), "stdout_json", True)
        for name in ("judge_cast", "judge_risk", "judge_units", "comparator", "approver")
    ]
    rows.append(
        Role(
            name="implementer",
            capabilities=Capabilities(
                reads=frozenset({"repo", "request", "plan", "unit_worktree"}),
                writes=WRITES_WORKTREE,
                runs=frozenset({"tests", "lint", "build"}),
                output="tree",
                fresh_session=False,
            ),
            launched=True,
            mode=MODE_IMPLEMENT,
            sandbox=SANDBOX_WRITE_NO_NETWORK,
            ref_check=True,
        )
    )
    rows.append(
        Role(
            name="fixer",
            capabilities=Capabilities(
                reads=frozenset({"repo", "request", "plan", "throwaway_worktree"}),
                writes=WRITES_THROWAWAY,
                runs=frozenset({"related_tests", "lint"}),
                output="tree",
                fresh_session=False,
            ),
            launched=True,
            mode=MODE_IMPLEMENT,
            sandbox=SANDBOX_WRITE_NO_NETWORK,
            ref_check=True,
        )
    )
    # Drives the stages through the CLI; nothing launches it.
    rows.append(
        Role(
            name=CONDUCTOR,
            capabilities=Capabilities(
                reads=frozenset(), writes=WRITES_NONE, runs=frozenset(), output="stdout", fresh_session=False
            ),
            launched=False,
            mode="",
            sandbox="",
            ref_check=False,
        )
    )
    return {row.name: row for row in rows}


#: Every role, by name. Read-only: a caller cannot add a role or swap one.
ROLES: Mapping[str, Role] = MappingProxyType(_table())

#: The roles a provider run may be launched as, in table order.
LAUNCHED: Tuple[str, ...] = tuple(name for name, row in ROLES.items() if row.launched)


def role(name: str) -> Role:
    """The launched role ``name``; :class:`RoleError` for any other name."""
    found = ROLES.get(name) if isinstance(name, str) else None
    if found is None:
        raise RoleError("unknown role %r (known: %s)" % (name, ", ".join(LAUNCHED)))
    if not found.launched:
        raise RoleError("role %r is never launched as a provider run" % name)
    return found
