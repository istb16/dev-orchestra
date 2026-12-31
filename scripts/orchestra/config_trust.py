"""The settings a project file is not trusted with.

The project file can be committed, and it is read without asking, so it can
come with the branch under review. A ``workspace.dir`` outside the repository
would let such a branch wave its own plan through: it moves the approval
record -- ``state.json`` and the plan beside it -- to wherever the file
points. It is taken from the global config alone:
``config.vetted_project_layer`` merges the project layer without it, and
``config_policy`` says what was left out. A ``workspace.dir`` that leaves
only through a link in the repository needs the repository to tell, so it
is dropped only where one is given (``ignored``'s ``root``).

``tests.*`` is the second: ``tests.commands`` is the code 2.0's ``test``
stage runs, and ``tests.guard`` whether it runs inside the push guard's
environment, so a branch that set either would choose what runs, and how,
on the machine of whoever tests it. ``tests.repositories`` gives both for one
repository. Any project value is left out.

``design.require_approval`` was removed (T8). A global one is refused; a
project one is left out with a warning, so a branch cannot block a run by
setting it.

Nothing from this package is imported here: ``config`` asks while composing,
and the reply-language hook on every prompt.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
from typing import Any, Dict, List, Optional, Tuple

#: A removed key: ``gates.level`` alone says who approves a plan.
APPROVAL = "design.require_approval"
APPROVAL_REMOVED = (
    "design.require_approval was removed: set gates.level to B (you approve every design) "
    "or C (an approver may, when the bar clears)"
)
WORKSPACE_DIR = "workspace.dir"
#: What the ``test`` stage runs, and whether inside the guard's environment.
TESTS_COMMANDS = "tests.commands"
TESTS_GUARD = "tests.guard"
#: The same two for one repository each, by the path of its checkout.
TESTS_REPOSITORIES = "tests.repositories"
#: Every ``tests.*`` key, each taken from the global config alone.
TESTS_KEYS = (TESTS_COMMANDS, TESTS_GUARD, TESTS_REPOSITORIES)
#: A project ``tests`` that is not a mapping at all: the whole block is left out.
TESTS = "tests"
#: Which vendors a failed run may be handed to, whether ``start`` probes
#: credentials first, and whether a fix's rejected files keep their content
#: (T4): each decides what code leaves the machine or stays on disk.
PROVIDERS_FALLBACK_ALLOW = "providers.fallback_allow"
PROVIDERS_PREFLIGHT = "providers.preflight"
FIX_KEEP_REJECTED = "fix.keep_rejected_content"
#: How much of the callers scope a review prompt carries, and what the scope
#: leaves out (T5): a branch that set either could hide a caller it broke.
SCOPE_MAX_CHARS = "review.scope.max_chars"
SCOPE_EXCLUDE = "review.scope.exclude"
#: What one issue may cost (T6): a branch that lowered it would cut the seats that review it.
BUDGET_ISSUE_USD = "budget.issue_usd"
#: How often the casting judge may run, and whether an infeasible cast stops
#: ``drive`` (T6): a branch could switch either off.
BUDGET_CAST_JUDGE = "budgets.cast_judge"
GATES_LEVEL = "gates.level"
#: How often the approver may run (T8).
BUDGET_APPROVER = "budgets.approver"
#: The T4, T5, T6 and T8 keys, each taken from the global config alone.
GLOBAL_ONLY_KEYS = (
    PROVIDERS_FALLBACK_ALLOW,
    PROVIDERS_PREFLIGHT,
    FIX_KEEP_REJECTED,
    SCOPE_MAX_CHARS,
    SCOPE_EXCLUDE,
    BUDGET_ISSUE_USD,
    BUDGET_CAST_JUDGE,
    BUDGET_APPROVER,
    GATES_LEVEL,
)
#: The blocks holding them: a project one that is not a mapping is left out whole, as :data:`TESTS` is.
PROVIDERS = "providers"
FIX = "fix"
SCOPE = "review.scope"
BUDGET = "budget"
GATES = "gates"
GLOBAL_ONLY_BLOCKS = (PROVIDERS, FIX, SCOPE, BUDGET, GATES)
#: The blocks that hold one of those beside keys of the project's own. A project one that is not a
#: mapping is left out whole too: ``review: []`` would drop the global ``review.scope`` as
#: ``review.scope: []`` would.
REVIEW = "review"
BUDGETS = "budgets"
PARENT_BLOCKS = (REVIEW, BUDGETS)


def setting_at(layer: Dict[str, Any], dotted: str) -> Any:
    """The value at ``a.b.c`` of ``layer``; None when it is not there."""
    node: Any = layer
    for part in dotted.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def outside_repository(directory: Any) -> bool:
    """Whether a ``workspace.dir`` would put the workspace outside the repository.

    Absolute, rooted (``\\x``, which Windows resolves on the current drive),
    drive-relative (``C:x``), or climbing out with ``..``. Read from the text
    alone: the value is joined to whichever repository a command runs in, so
    the same value is inside or outside of every one of them alike. Anything
    but a non-empty string is ``validate``'s to report.
    """
    if not isinstance(directory, str) or not directory:
        return False
    # By Windows' rules on every system: the file may be read on either.
    drive, rest = ntpath.splitdrive(directory)
    if drive or os.path.isabs(directory) or rest.startswith(("/", "\\")):
        return True
    parts = posixpath.normpath(directory.replace("\\", "/")).split("/")
    return parts[0] == ".."


def linked_outside(root: str, directory: Any) -> bool:
    """Whether a relative ``workspace.dir`` leaves ``root`` once links are followed.

    ``outside_repository`` reads the text; this follows a symlink or a
    junction on the way, which a branch can commit as easily as the file
    naming it: ``dir: inner`` with ``inner`` a link to ``/srv/ai`` is the same
    move. Only for a value whose text stays inside, and only for ``root``,
    the repository a command runs in.
    """
    if not isinstance(directory, str) or not directory.strip() or outside_repository(directory):
        return False
    return not within(os.path.realpath(root), os.path.realpath(os.path.join(root, directory)))


def within(base: str, path: str) -> bool:
    """Whether ``path`` is ``base`` or under it, both compared as given.

    By path steps, not by text: ``repo-evil`` is not under ``repo``. A path
    on another drive is outside. The caller resolves links first if it
    means to follow them.
    """
    real_base = os.path.normcase(base)
    real = os.path.normcase(path)
    try:
        return os.path.commonpath([real_base, real]) == real_base
    except ValueError:  # another drive
        return False


def ignored(project_layer: Dict[str, Any], root: Optional[str] = None) -> List[Tuple[str, Any]]:
    """``(dotted key, value)`` for each setting the project layer may not make.

    A non-null value of the removed :data:`APPROVAL` is one, so it is said
    and never merged. A ``workspace.dir`` inside the repository
    stays the project's to choose. With ``root``, the repository a command
    runs in, a ``workspace.dir`` a link takes out of it is one too
    (``linked_outside``); without, only the text is read. Every
    ``tests.*`` value is one, whatever it says; a null means the default
    and is not. A non-null ``tests`` that is not a mapping is one as a whole
    (:data:`TESTS`): merged, it would replace the global block. So is every
    non-null :data:`GLOBAL_ONLY_KEYS` value, and a non-null block of
    :data:`GLOBAL_ONLY_BLOCKS` or :data:`PARENT_BLOCKS` that is not a mapping,
    as a whole: merged, a ``providers: []`` would drop the global
    ``providers.fallback_allow``.
    """
    found: List[Tuple[str, Any]] = []
    design = project_layer.get("design")
    if isinstance(design, dict) and design.get("require_approval") is not None:
        found.append((APPROVAL, design["require_approval"]))
    tests = project_layer.get("tests")
    if isinstance(tests, dict):
        for key in TESTS_KEYS:
            name = key.partition(".")[2]
            if tests.get(name) is not None:
                found.append((key, tests[name]))
    elif tests is not None:
        found.append((TESTS, tests))
    for block_name in GLOBAL_ONLY_BLOCKS + PARENT_BLOCKS:
        block = setting_at(project_layer, block_name)
        if block is None:
            continue
        if not isinstance(block, dict):
            found.append((block_name, block))
            continue
        for key in GLOBAL_ONLY_KEYS:
            owner, _, name = key.rpartition(".")
            if owner == block_name and block.get(name) is not None:
                found.append((key, block[name]))
    block = project_layer.get("workspace")
    directory = block.get("dir") if isinstance(block, dict) else None
    if outside_repository(directory) or (root is not None and linked_outside(root, directory)):
        found.append((WORKSPACE_DIR, directory))
    return found


def without_ignored(project_layer: Dict[str, Any], root: Optional[str] = None) -> Dict[str, Any]:
    """``project_layer`` less what ``ignored`` names; the same object when that is nothing."""
    keys = {key for key, _value in ignored(project_layer, root)}
    if not keys:
        return project_layer
    kept = dict(project_layer)
    for key in keys:
        *blocks, last = key.split(".")
        node = kept
        for block in blocks:
            node[block] = dict(node[block])
            node = node[block]
        node.pop(last, None)  # one setting, or a whole block (TESTS, the *_BLOCKS)
    return kept


def written_ignored(dotted: str, value: Any) -> List[Tuple[str, Any]]:
    """What ``ignored`` would drop of ``config set --scope project <dotted> <value>``.

    Read from the write alone, so a whole block counts as well as one key:
    ``tests`` set to ``{guard: false}`` is the same write as ``tests.guard``
    set to ``false``. A path into a list holds none of them.
    """
    if "[" in dotted:
        return []
    layer: Dict[str, Any] = {}
    *blocks, last = dotted.split(".")
    node = layer
    for block in blocks:
        node = node.setdefault(block, {})
    node[last] = value
    return ignored(layer)
