"""Freezing the change under review: the diff, its exclusions, and the round's context."""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from typing import Any, Collection, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import approval as approval_mod
from . import context as context_mod
from . import review_scope, units_run
from . import units as units_mod
from . import workspace as ws
from .config import PROJECT_CONFIG_NAMES
from .console import plain
from .review_common import DEFAULT_EXCLUDE, accepted_findings, withholds

# --------------------------------------------------------------------------- snapshot

#: An untracked file larger than this is not read: it is named in ``withheld``
#: with a reason instead of being diffed.
MAX_UNTRACKED_BYTES = 512_000


class ScopeRequest(NamedTuple):
    """``review.scope`` as a snapshot takes it."""

    max_chars: int
    #: The ``review.exclude`` never searched: the global one (``LoadedConfig.trusted_review_exclude``).
    #: Every other pattern the diff is taken with is the project's own, and searched all the same.
    trusted: Sequence[str]
    #: ``review.scope.exclude``, not searched either.
    exclude: Sequence[str] = ()


def create_snapshot(
    workspace: ws.Workspace,
    base: Optional[str] = None,
    include_untracked: bool = True,
    exclude: Optional[Sequence[str]] = None,
    incremental: bool = True,
    surrounding: str = "none",
    watched: Sequence[str] = (),
    recheck: bool = False,
    tested: bool = False,
    scope: Optional[ScopeRequest] = None,
    start: Optional[str] = None,
    covers: str = "",
) -> Dict[str, Any]:
    """Freeze the change under review into ``.ai/reviews/review-target.diff``.

    The working tree is written as a git tree first, and every diff is between
    two trees: no later edit, and no attribute of the repository, has a say in
    what the reviewers are shown. New files git does not track are in it.

    ``start`` is the commit the whole change is taken from when no ``base`` is
    asked for (``review_base``), "" for one with no commit before it; None is
    ``HEAD``. It is no ``base``: a later round narrows to its fix whatever it
    is now. ``covers`` says in words what it makes the change cover.

    ``exclude`` withholds the *body* of a generated or vendored file's diff
    while still recording that it changed; pass ``()`` to take everything.

    ``incremental`` lets a second round diff against the previous round's
    snapshot instead of the whole change, so re-review sees the fix rather than
    the whole change again. It only applies when the previous snapshot was
    actually reviewed and something has changed since; a plain re-snapshot is
    always the full diff.

    ``surrounding`` is ``review.context.surrounding``. With ``enclosing`` the
    symbol around every hunk is extracted from that tree and frozen beside the
    diff in ``review-surrounding.json``.

    ``watched`` is ``instructions.watched_paths``. Those of them that differ
    from the base are recorded as ``instruction_changes``, so the round that
    changes the instructions is high-risk; with none given nothing is recorded.

    ``recheck`` marks a whole-change round that ``review.whole_change_recheck``
    asked for after a clean fix-only round. See ``review_loop``. It takes the
    whole change while still recording its tree, so a round after it can
    narrow to its fix as ``incremental`` allows.

    ``tested`` ties the round to its tests: the tree is kept as
    ``tested_tree``, the one the round's tests have to pass on
    (``review_tests``). ``tree`` keeps its own meaning, the tree a later round
    may narrow from.

    ``scope`` asks for the callers scope (``review_scope``), frozen in
    ``review-scope.json``. A scope that cannot be computed is recorded as failed and fails
    nothing else.
    """
    workspace.ensure()
    root = workspace.root
    if not ws.is_git_repo(root):
        raise ReviewError(
            "%s is not a git repository; review snapshots need git. "
            "Initialise a repo or review a specific set of files manually." % root
        )
    patterns = list(DEFAULT_EXCLUDE if exclude is None else exclude)
    context_on = context_mod.surrounding_mode(surrounding) == "enclosing"

    sides = _sides(workspace, root, base, incremental, recheck, start)
    change = _change(workspace, root, sides.previous or sides.whole, patterns, include_untracked)
    if sides.previous and not change.diff.strip() and not change.withheld:
        # Nothing a reviewer may see differs from the last round: the whole change is what is left to show.
        sides = sides._replace(previous=None)
        change = _change(workspace, root, sides.whole, patterns, include_untracked)
    head, frozen_tree, tree = sides.head, sides.frozen_tree, sides.tree
    previous_tree = sides.previous.old if sides.previous else ""
    tracked, withheld, suppressed, diff = change.tracked, change.withheld, change.suppressed, change.diff
    untracked = [] if previous_tree else change.untracked

    ws.write_text(workspace.snapshot_path, diff)
    full_diff_path = ""
    if previous_tree:
        full = _change(workspace, root, sides.whole, patterns, include_untracked).diff
        if full.strip():
            # Read only by a reviewer that needs it, so it costs a prompt one line.
            ws.write_text(workspace.full_snapshot_path, full)
            full_diff_path = workspace.relative(workspace.full_snapshot_path)
    meta = _snapshot_meta(
        diff,
        (sides.previous or sides.whole).strategy,
        base,
        head,
        # Resolved now, as the diff was: the name may point elsewhere by the
        # time a later round asks whether it is the same base.
        sides.whole.seen or "",
        tree,
        previous_tree,
        full_diff_path,
        tracked,
        withheld,
        suppressed,
        untracked,
        patterns,
        recheck,
    )
    if covers:
        meta["covers"] = covers
    if context_on:
        # The names as they are on disk, as the diff names them: ``meta``
        # records them escaped.
        reviewed = _reviewed_files(tracked, withheld, suppressed, untracked)
        _freeze_surrounding(workspace, root, frozen_tree, diff, reviewed, previous_tree, meta)
    elif os.path.isfile(workspace.surrounding_path):
        # A snapshot taken with the setting off has no context, and an older
        # file left beside it would describe a diff that is no longer there.
        try:
            ws.remove_file(workspace.surrounding_path)
        except OSError:
            pass
    if scope is not None:
        reviewed = _reviewed_files(tracked, withheld, suppressed, untracked)
        _freeze_scope(workspace, root, frozen_tree, diff, reviewed, previous_tree, meta, scope)
    units = _units_meta(workspace)
    if units:
        meta["units"] = units
    if tested:
        meta["tested_tree"] = frozen_tree
    if watched:
        meta["instruction_changes"] = _instruction_changes(root, sides.whole.old, frozen_tree, watched)
    ws.write_json(workspace.snapshot_meta_path, meta)
    return meta


#: The most characters of paths one ``git diff`` of a range is given: a command line has a limit.
_PATHS_BUDGET = 16_000


def range_entries(root: str, base: str, head: str, patterns: Sequence[str]) -> List[Dict[str, Any]]:
    """Every file commit ``head`` changed since commit ``base``, as git lists it.

    One ``patterns`` withholds carries ``pattern``, a renamed one
    ``previous``, and one only an attribute makes binary ``text``. Read from
    objects alone; the working tree's files are not looked at.
    """
    entries, code, err = _numstat(root, [base, head], patterns)
    if code != 0:
        raise ReviewError("git diff failed: %s" % (err.strip() or code))
    return entries


def range_diff(root: str, base: str, head: str, entries: Sequence[Dict[str, Any]]) -> str:
    """The diff between two commits or trees of the files ``entries`` name, less the withheld ones."""
    shown = [entry for entry in entries if not (entry.get("pattern") or entry.get("reason"))]
    parts: List[str] = []
    # A submodule or a file that is a directory now: its name alone must not bring what is below it.
    folders = {parent for entry in entries for name in entry_names(entry) for parent in _parents(name)}
    for text in (False, True):
        # Both names of a rename, in one call: git pairs them only when it sees both.
        groups = [entry_names(entry) for entry in shown if bool(entry.get("text")) is text]
        for batch in path_batches(groups, folders):
            code, diff, err = _diff(root, [base, head], batch, text)
            if code != 0:
                raise ReviewError("git diff failed: %s" % (err.strip() or code))
            parts.append(diff)
    return "".join(parts)


def entry_names(entry: Mapping[str, Any]) -> List[str]:
    """The path of a listed entry, and the one it was renamed from."""
    return [str(name) for name in (entry.get("path"), entry.get("previous")) if name]


def _parents(name: str) -> Iterable[str]:
    """Every directory ``name`` lies in, as the repository names it."""
    while "/" in name:
        name = name.rsplit("/", 1)[0]
        yield name


def _exact_pathspec(name: str) -> str:
    """A pathspec of ``name`` alone: a literal one matches everything below that name too.

    git takes a pattern with a wildcard in it for a whole path, so the first plain character
    is written as a set of one. A name with none keeps the literal form.
    """
    escaped = "".join("[%s]" % char if char in "*?[" else char.replace("\\", "\\" * 2) for char in name)
    if "[" not in escaped:
        escaped = re.sub(r"[A-Za-z0-9_]", lambda found: "[%s]" % found.group(), escaped, count=1)
    return ":(glob)%s" % escaped if "[" in escaped else ":(literal)%s" % name


def path_batches(groups: Iterable[Sequence[str]], folders: Collection[str] = ()) -> List[List[str]]:
    """Groups of paths as literal pathspecs, in batches one command line takes; no group is split.

    A path that is one of ``folders`` too is taken without what lies below it.
    """
    batches: List[List[str]] = []
    used = 0
    for names in groups:
        if not names:
            continue
        size = sum(len(name) + len(":(literal) ") for name in names)
        if not batches or used + size > _PATHS_BUDGET:
            batches.append([])
            used = 0
        batches[-1].extend(
            _exact_pathspec(name) if name in folders else ":(literal)%s" % name for name in names
        )
        used += size
    return batches


def tree_of(root: str, commit: str) -> str:
    """The id of the tree of ``commit``, a full commit id; "" when git cannot read it."""
    code, out, _ = ws.git(["rev-parse", "--verify", "--end-of-options", "%s^{tree}" % commit], root)
    tree = out.strip()
    return tree if code == 0 and ws.is_tree_id(tree) else ""


def create_range_snapshot(
    workspace: ws.Workspace,
    root: str,
    base: str,
    head: str,
    paths: Optional[Sequence[str]] = None,
    exclude: Optional[Sequence[str]] = None,
    surrounding: str = "none",
    scope: Optional[ScopeRequest] = None,
) -> Dict[str, Any]:
    """Freeze what commit ``head`` changed since commit ``base``, in ``paths`` (None: every file).

    ``base`` and ``head`` are full commit ids. The diff, the surrounding
    symbols and the callers scope are all read from objects, so neither the
    user's working tree nor a checkout of ``head`` has a say in them.
    """
    workspace.ensure()
    patterns = list(DEFAULT_EXCLUDE if exclude is None else exclude)
    head_tree = tree_of(root, head)
    if not head_tree:
        raise ReviewError("git could not read the tree of %s" % head)
    wanted = None if paths is None else set(paths)
    tracked = [
        entry
        for entry in range_entries(root, base, head, patterns)
        if wanted is None or str(entry.get("path")) in wanted
    ]
    withheld = [entry for entry in tracked if entry.get("pattern") or entry.get("reason")]
    diff = range_diff(root, base, head, tracked)
    ws.write_text(workspace.snapshot_path, diff)
    strategy = "range %s..%s" % (base[:12], head[:12])
    # No ``tree``: a range has one round, and nothing narrows from it.
    meta = _snapshot_meta(diff, strategy, base, head, base, "", "", "", tracked, withheld, (), [], patterns)
    reviewed = _reviewed_files(tracked, withheld, (), ())
    # ``base`` is passed as the tree diffed from: both sides are objects.
    if context_mod.surrounding_mode(surrounding) == "enclosing":
        _freeze_surrounding(workspace, root, head_tree, diff, reviewed, base, meta)
    if scope is not None:
        _freeze_scope(workspace, root, head_tree, diff, reviewed, base, meta, scope)
    ws.write_json(workspace.snapshot_meta_path, meta)
    return meta


#: What ``kind`` a cross-change snapshot's meta carries; ``build_review_prompt`` reads it.
CROSS_CHANGE = "cross-change"


def create_cross_snapshot(
    workspace: ws.Workspace,
    base: str,
    head: str,
    text: str,
    chunks: Sequence[str],
    cut: Mapping[str, Sequence[str]],
) -> Dict[str, Any]:
    """Freeze a sweep's pull request list and contract inventory, ``text``, for its cross-change round.

    It stands where a diff would, as ``reviews/snapshot.md``; the meta file
    is the usual one, with ``kind`` saying what it is. ``cut`` names what
    ``text`` left out, by sort (``release.inventory``).
    """
    workspace.ensure()
    body = ws.redact(text)
    ws.write_text(workspace.snapshot_path, body)
    ws.write_text(os.path.join(workspace.reviews_dir, "snapshot.md"), body)
    meta = _snapshot_meta("", "cross-change", base, head, base, "", "", "", (), (), (), [], [])
    meta.update(
        {
            "kind": CROSS_CHANGE,
            "chunks": list(chunks),
            "cut": {sort: list(names) for sort, names in cut.items()},
            "bytes": len(body.encode("utf-8")),
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "empty": not body.strip(),
        }
    )
    ws.write_json(workspace.snapshot_meta_path, meta)
    return meta


def _instruction_changes(root: str, old: str, new: str, watched: Sequence[str]) -> List[str]:
    """The ``watched`` paths that differ between ``old`` and the tree ``new``.

    Against the base rather than the round's narrowed diff: a later round must
    stay high-risk while the change still carries the edit. Literal pathspecs,
    as a path may hold a glob character. Any git error gives none.
    """
    args = ["--literal-pathspecs", "diff", "--name-only", "--no-renames", "-z", old, new, "--", *watched]
    code, out, _ = ws.git_bytes(args, root)
    return [_decode_name(raw) for raw in out.split(b"\0") if raw] if code == 0 else []


def _units_meta(workspace: ws.Workspace) -> Dict[str, Dict[str, List[str]]]:
    """Each work unit's resolved and out-of-plan files, for ``render_round_context`` to name.

    From ``units.json`` only when it was written for the plan as it is now;
    a unit with neither is left out, so a change made without units has none.
    """
    digest = approval_mod.read_plan(workspace)[1]
    found: Dict[str, Dict[str, List[str]]] = {}
    for name, entry in units_mod.records(units_mod.load_state(workspace), digest).items():
        kept = units_run.review_files(entry)
        if kept:
            found[name] = kept
    return found


class _Range(NamedTuple):
    """One diff of a snapshot: from the commit or tree ``old`` to the tree ``new``."""

    old: str
    new: str
    #: The commit whose files count as tracked beside those of ``HEAD`` and the index: the one
    #: ``old`` is, or was taken over. "" for none yet, None when it was not recorded.
    seen: Optional[str]
    strategy: str


class _Sides(NamedTuple):
    """What a snapshot is taken between."""

    head: str
    #: The working tree as it was written.
    frozen_tree: str
    #: The tree this round records for the next one to narrow from, "" for none.
    tree: str
    whole: _Range
    #: From the reviewed round this one narrows to, None for the whole change.
    previous: Optional[_Range]


def _sides(
    workspace: ws.Workspace,
    root: str,
    base: Optional[str],
    incremental: bool,
    recheck: bool,
    start: Optional[str],
) -> _Sides:
    """The whole change, and the fix alone when this round may narrow to it.

    ``recheck`` takes the whole change without giving up the tree: the round
    after it may still narrow to its fix.
    """
    head = _head(root)
    written = _write_tree(root)
    frozen_tree = written.tree
    if not frozen_tree:
        # Without it no test result can be matched to the round, and a round
        # that cannot be held back must not be taken. Nor may the diff an
        # earlier snapshot left stay on disk, where it could be reviewed in
        # this round's place (#443). The metadata stays, and with it the tree a
        # later round narrows from.
        reason = written.error or "no reason given"
        _remove_stale_diff(workspace, reason)
        raise ReviewError(
            "git could not record the working tree as a tree object (%s), and the review needs it to "
            "match the tests to this round. Fix what git reports and review again." % reason
        )
    if base:
        # Resolved now: the name may point elsewhere by the time a later round
        # asks whether it is the same base.
        commit = commit_of(root, base)
        if not commit:
            raise ReviewError("git diff failed: %s names no commit" % base)
    else:
        commit = head if start is None else start
    old = commit or ws.empty_tree(root)
    if not old:
        raise ReviewError("git could not name the empty tree, which a change with no commit before it is")
    whole = _Range(old, frozen_tree, commit, "git diff %s <now>" % (base or commit[:12] or "<nothing>"))
    previous: Optional[_Range] = None
    if incremental and not recheck:
        # One read of the previous round's metadata gives both the tree and its head.
        recorded = workspace.read_snapshot_meta()
        reviewed = _reviewed_tree(workspace, base, recorded)
        if reviewed and reviewed != frozen_tree:
            strategy = "git diff <previous round> <now>"
            previous = _Range(reviewed, frozen_tree, _recorded_head(recorded), strategy)
    return _Sides(head, frozen_tree, frozen_tree if incremental else "", whole, previous)


class _Change(NamedTuple):
    """One diff of a snapshot: git's listing, what is kept out of the diff, and the diff."""

    tracked: List[Dict[str, Any]]
    withheld: List[Dict[str, Any]]
    #: New files the caller asked to leave out.
    suppressed: List[str]
    #: The files shown that git does not track yet.
    untracked: List[str]
    diff: str


def _change(
    workspace: ws.Workspace,
    root: str,
    between: _Range,
    patterns: List[str],
    include_untracked: bool,
) -> _Change:
    """What changed ``between`` two trees, less what is withheld or not under review.

    The tree of the working tree holds the files git does not track yet, so
    they are listed and diffed as any other. What keeps one out is decided
    here: too large to read, a nested repository, or the orchestrator's own
    (:func:`_not_under_review`).
    """
    revisions = [between.old, between.new]
    # Which files changed, before asking for the diff itself: the exclusion is
    # decided from this cheap listing, so the expensive call is made once and
    # already filtered.
    tracked, code, error = _numstat(root, revisions, patterns)
    if code != 0:
        raise ReviewError("git diff failed: %s" % (error.strip() or code))
    if not tracked:
        return _Change([], [], [], [], "")
    here = _listed_paths(root, ["ls-files", "-z"])
    here |= _listed_paths(root, ["ls-tree", "-r", "-z", "--name-only", "HEAD"])
    before = _commit_paths(root, between.seen)
    known = here | (before or set())
    # A nested repository or worktree nothing ignores is in the tree as a
    # gitlink: it is no part of the change, not even a path the risk check
    # reads (#414). A submodule deleted since ``between.seen`` is kept. So is a
    # gitlink with a change below it: its exclusion would hide those files too
    # (#454).
    nested = _gitlinks(root, revisions) - known if before is not None else set()
    nested = {link for link in nested if not _changed_below(link, tracked)}
    tracked = [
        entry
        for entry in tracked
        if entry["path"] not in nested and not _not_under_review(entry["path"], workspace, known)
    ]
    if include_untracked:
        _mark_unread_untracked(tracked, root, revisions, known)
    suppressed = [] if include_untracked else [e["path"] for e in tracked if e["path"] not in known]
    hidden = set(suppressed)
    under_review = [entry for entry in tracked if entry["path"] not in hidden]
    withheld = [entry for entry in under_review if entry.get("pattern") or entry.get("reason")]
    untracked = [
        str(entry["path"])
        for entry in under_review
        if entry["path"] not in known and not (entry.get("pattern") or entry.get("reason"))
    ]
    diff = range_diff(root, between.old, between.new, under_review)
    return _Change(tracked, withheld, suppressed, untracked, diff)


def _commit_paths(root: str, commit: Optional[str]) -> "Optional[set[str]]":
    """Every path of ``commit``; none for "", and None for one not recorded or that git cannot list."""
    if commit == "":
        return set()
    if not ws.is_tree_id(commit):
        return None
    code, out, _ = ws.git_bytes(["ls-tree", "-r", "-z", "--name-only", str(commit)], root)
    return {_decode_name(raw) for raw in out.split(b"\0") if raw} if code == 0 else None


def _decode_name(raw: bytes) -> str:
    """One path from git's ``-z`` output, decoded the way the file system does."""
    try:
        return os.fsdecode(raw)
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _shown_name(name: str) -> str:
    """``name`` as it can be recorded, printed and put into a prompt (``console.plain``)."""
    return plain(name)


#: The public name, for the acceptance record and its output.
shown_name = _shown_name


def _shown_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """A withheld entry with its names as ``_shown_name`` records them."""
    shown = dict(entry, path=_shown_name(str(entry.get("path") or "")))
    if entry.get("previous"):
        shown["previous"] = _shown_name(str(entry["previous"]))
    return shown


def _snapshot_meta(
    diff: str,
    strategy: str,
    base: Optional[str],
    head: str,
    base_commit: str,
    tree: str,
    previous_tree: str,
    full_diff_path: str,
    tracked: Sequence[Dict[str, Any]],
    withheld: Sequence[Dict[str, Any]],
    suppressed: Sequence[str],
    untracked: List[str],
    patterns: List[str],
    recheck: bool = False,
) -> Dict[str, Any]:
    """What the snapshot froze, from which revisions, and every path it touches.

    Paths arrive as they are on disk and are recorded as ``_shown_name``
    shows them.
    """
    added_lines, deleted_lines = _diff_line_counts(diff)
    reviewed = _reviewed_files(tracked, withheld, suppressed, untracked)
    # Two different lists, for two different questions.
    #
    # ``files`` is what a reviewer is being shown, and is what the size
    # threshold is measured against. ``changed_paths`` is everything git says
    # this change touches -- withheld files, and the name a rename came from,
    # neither of which appears in the diff. Risk is judged from the second:
    # a withheld ``.env`` is still a secret, and a file renamed away from
    # ``auth.py`` was still an auth file a moment ago.
    changed_paths = _touched_paths(reviewed, tracked, withheld, untracked, skip=set())
    # A third list, for who joins the panel: a path-scoped reviewer is matched
    # against the change as a reviewer sees it, the reviewed and withheld
    # files and rename sources, but not what is suppressed. A suppressed file
    # is in neither the diff nor the withheld notice, so a reviewer added for
    # it would be handed a diff with no trace of what summoned it.
    condition_paths = _touched_paths(reviewed, tracked, withheld, untracked, skip=set(suppressed))
    return {
        "generated_at": ws.utcnow(),
        # New with every freeze, as for a design round: the sha repeats when
        # the same tree is frozen again, and the archived report of each round
        # is filed under this so the second does not overwrite the first.
        "round_id": uuid.uuid4().hex,
        "strategy": strategy,
        "base": base,
        "head": head,
        #: The commit the diff was taken against: what ``base`` named then,
        #: or ``head`` without one. See ``same_base``.
        "base_commit": base_commit,
        #: The working tree as a git tree object, so the next round can diff
        #: against exactly what this round reviewed.
        "tree": tree,
        "incremental_from": previous_tree,
        #: Whether this round reviews the fix only or the whole change, and
        #: whether review.whole_change_recheck asked for the whole change.
        "scope": "fix" if previous_tree else "whole",
        "recheck": recheck,
        "full_diff": full_diff_path,
        "files": [_shown_name(path) for path in reviewed],
        "changed_paths": [_shown_name(path) for path in changed_paths],
        "condition_paths": [_shown_name(path) for path in condition_paths],
        "untracked_included": [_shown_name(path) for path in untracked],
        "withheld": sorted(
            (_shown_entry(entry) for entry in withheld), key=lambda entry: str(entry.get("path"))
        ),
        "exclude_patterns": patterns,
        "bytes": len(diff.encode("utf-8")),
        "lines_added": added_lines,
        "lines_deleted": deleted_lines,
        "sha256": hashlib.sha256(diff.encode("utf-8")).hexdigest(),
        "empty": not diff.strip(),
    }


def _freeze_surrounding(
    workspace: ws.Workspace,
    root: str,
    frozen_tree: str,
    diff: str,
    reviewed: List[str],
    previous_tree: str,
    meta: Dict[str, Any],
) -> None:
    """Freeze the symbol around every hunk of ``reviewed``, read from ``frozen_tree``.

    ``reviewed`` names the files as they are on disk, as the diff does; the
    names are written as ``_shown_name`` shows them. Written to
    ``review-surrounding.json``, and summarised into ``meta``.
    """
    frozen = context_mod.extract(root, frozen_tree, diff, reviewed)
    for entry in [*frozen["candidates"], *frozen["skipped"]]:
        entry["path"] = _shown_name(str(entry["path"]))
    frozen["sha256"] = meta["sha256"]
    frozen["generated_at"] = ws.utcnow()
    ws.write_json(workspace.surrounding_path, frozen)
    meta["surrounding"] = {
        "mode": "enclosing",
        "path": workspace.relative(workspace.surrounding_path),
        "tree": frozen_tree,
        "candidates": len(frozen["candidates"]),
        "chars": sum(int(c["chars"]) for c in frozen["candidates"]),
        "skipped": len(frozen["skipped"]),
    }


def _freeze_scope(
    workspace: ws.Workspace,
    root: str,
    frozen_tree: str,
    diff: str,
    reviewed: List[str],
    previous_tree: str,
    meta: Dict[str, Any],
    scope: ScopeRequest,
) -> None:
    """Freeze what uses the changed contracts, or why it could not be told, in ``review-scope.json``.

    The before side is the one the diff was taken from: the previous round's
    tree, else the base commit. What only the project's ``review.exclude``
    withholds from the diff is searched all the same, and named.
    """
    path = os.path.abspath(workspace.scope_path)
    try:
        found = review_scope.compute(
            root,
            previous_tree or str(meta.get("base_commit") or ""),
            frozen_tree,
            diff,
            reviewed,
            [*scope.trusted, *scope.exclude],
            workspace.relative(workspace.dir).split("/", 1)[0],
            [pattern for pattern in meta["exclude_patterns"] if pattern not in scope.trusted],
            [str(entry["path"]) for entry in meta["withheld"]],
        )
        frozen = review_scope.adopt(found, meta, scope.max_chars, path, scope.max_chars)
    except Exception as exc:  # a round without its callers scope says so; it is still a round
        frozen = review_scope.failure(meta["sha256"], "%s: %s" % (type(exc).__name__, exc))
    ws.write_json(workspace.scope_path, frozen)


def _diff(
    root: str, revisions: Sequence[str], pathspecs: Sequence[str], text: bool = False
) -> "tuple[int, str, str]":
    """Two commits or trees, diffed without the repository's attributes; ``text`` shows every file as text."""
    return ws.git(
        [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "-M",
            "--diff-algorithm=histogram",
            *(["--text"] if text else []),
            *revisions,
            "--",
            *pathspecs,
        ],
        root,
        env=ws.no_attributes(root),
    )


def _write_tree(root: str) -> ws.WrittenTree:
    """Record the working tree as a git tree object, or say why git cannot (``ws.write_tree_or_error``)."""
    return ws.write_tree_or_error(root)


def _remove_stale_diff(workspace: ws.Workspace, reason: str) -> None:
    """Remove the diff an earlier snapshot left, so no round reviews it in place of this one.

    ``reason`` is why git could not write the tree, kept in the error when the
    removal fails too.
    """
    try:
        ws.remove_file(workspace.snapshot_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ReviewError(
            "git could not record the working tree as a tree object (%s), and the earlier snapshot at %s "
            "could not be removed either (%s): remove it before the next review."
            % (reason, workspace.relative(workspace.snapshot_path), exc)
        ) from None


def snapshot_tree(workspace: ws.Workspace) -> str:
    """The tree of the last review snapshot, or "" when it kept none.

    ``tree`` is "" only with ``review.incremental_rounds`` off; ``tested_tree`` covers a round tied
    to its tests then.
    """
    meta = workspace.read_snapshot_meta()
    if not isinstance(meta, dict):
        return ""
    return str(meta.get("tree") or meta.get("tested_tree") or "")


def _recorded_head(meta: Dict[str, Any]) -> Optional[str]:
    """The commit a round saw, "" when it had none, None when none is recorded or it is no string."""
    recorded = meta.get("head")
    return recorded if isinstance(recorded, str) else None


def _reviewed_tree(
    workspace: ws.Workspace, base: Optional[str] = None, meta: Optional[Dict[str, Any]] = None
) -> str:
    """The tree of the previous round, if narrowing to it is safe.

    Three conditions, and all of them are about the reviewer rather than the
    cost.

    The previous snapshot has to have been reviewed. Diffing against one
    nobody reviewed would answer a question no round asked, and would turn an
    ordinary re-snapshot -- taken because a reviewer failed, say -- into an
    empty diff.

    And that review has to have produced something the fix was answering.
    Scope is only narrowed together with the premise that explains it, so a
    round following a clean review, or one whose findings were all rejected,
    takes the whole change: there is no fix to check, and a fragment with
    nothing to judge it against is the failure this feature exists to avoid.

    And the change has to still be the same change. A round asking for a
    different base is redefining what is under review, and narrowing to a fix
    for the previous definition would answer the old question quietly. Same
    base (see :func:`same_base`), including no base at all, means the same
    change.
    """
    recorded = workspace.read_snapshot_meta() if meta is None else meta
    tree = str(recorded.get("tree") or "")
    if not ws.is_tree_id(tree):
        return ""  # none kept, or not a full hex id: never passed to git as a revision
    if not same_base(workspace.root, recorded, base):
        return ""
    consolidated = ws.read_json(workspace.consolidated_json_path, {}) or {}
    reviewed = str((consolidated.get("snapshot") or {}).get("sha256") or "")
    if not reviewed or reviewed != str(recorded.get("sha256") or ""):
        return ""
    return tree if accepted_findings(consolidated) else ""


def is_orchestrator_artifact(name: str, workspace: ws.Workspace) -> bool:
    """The skill's own files are not part of the change under review.

    Without this, a config file just written and the artifacts in
    ``.ai/`` show up as untracked "changes" in every snapshot.
    """
    if in_workspace(name, workspace):
        return True
    return os.path.basename(name.replace("\\", "/")) in PROJECT_CONFIG_NAMES


def in_workspace(name: str, workspace: ws.Workspace) -> bool:
    """Whether the repository-relative ``name`` is this workflow's folder or under it.

    ``name`` comes from git and is kept as is: a backslash is a filename
    character on POSIX. Only the native path used to build the prefix is
    normalised.
    """
    normalised = name
    while normalised.startswith("./"):
        normalised = normalised[2:]
    workspace_prefix = workspace.relative(workspace.dir).rstrip("/") + "/"
    return normalised == workspace_prefix.rstrip("/") or normalised.startswith(workspace_prefix)


def _withheld_entry(path: str, pattern: str, added: Optional[int], deleted: Optional[int] = 0):
    return {"path": path, "pattern": pattern, "added": added, "deleted": deleted}


def partition_withheld(
    withheld: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``withheld`` split into ``(excluded, unread)``, each in its own order.

    An entry with a ``reason`` was not read -- too large, not a regular file,
    unreadable, or not diffable -- and only a person can review it. One
    without was matched by a pattern (``review.exclude``).
    """
    excluded = [entry for entry in withheld if not entry.get("reason")]
    unread = [entry for entry in withheld if entry.get("reason")]
    return excluded, unread


def render_withheld(withheld: Sequence[Dict[str, Any]]) -> str:
    """The note that tells a reviewer what it is not being shown.

    Terse on purpose: this rides along on every reviewer prompt in every round,
    so it is a list of names and sizes, not an explanation.
    """
    if not withheld:
        return ""
    _, unread = partition_withheld(withheld)
    if unread:
        lines = ["Changed, diff withheld (generated, vendored, or not read):"]
    else:
        lines = ["Changed, diff withheld (generated or vendored):"]
    lines += ["- %s (%s)" % (entry.get("path"), _withheld_size(entry)) for entry in withheld]
    lines.append("Read one only if this change turns on its contents.")
    return "\n".join(lines)


def _withheld_size(entry: Mapping[str, Any]) -> str:
    """A withheld file's line counts, or why it has none."""
    added, deleted = entry.get("added"), entry.get("deleted")
    if entry.get("reason"):
        return str(entry["reason"])
    if added is None and deleted is None:
        return "binary"
    return "+%s -%s" % (added if added is not None else "?", deleted if deleted is not None else "?")


def nothing_shown(meta: Mapping[str, Any]) -> bool:
    """Whether the round of the snapshot ``meta`` had changes, and the contents of every one were withheld."""
    return bool(meta.get("empty") and meta.get("withheld"))


#: The withheld files :func:`nothing_shown_note` names; ``status`` and the report name the rest.
_NOTE_FILES = 10


def nothing_shown_note(meta: Mapping[str, Any]) -> str:
    """What a human has to know of a round that showed no reviewer any contents; "" for any other."""
    if not nothing_shown(meta):
        return ""
    entries = list(meta["withheld"])
    named = ["%s (%s)" % (entry.get("path"), _withheld_size(entry)) for entry in entries[:_NOTE_FILES]]
    if len(entries) > _NOTE_FILES:
        named.append("and %d more" % (len(entries) - _NOTE_FILES))
    return (
        "the contents of every file of the round were withheld (review.exclude, or not read): the "
        "reviewers were given names and line counts only, for %s" % ", ".join(named)
    )


def _numstat(
    root: str, revisions: Sequence[str], patterns: Sequence[str]
) -> "tuple[List[Dict[str, Any]], int, str]":
    """Every changed file with its line counts, plus git's own exit and error.

    ``revisions`` are two commits or trees.
    """
    env = ws.no_attributes(root)
    code, raw, err = ws.git_bytes(["diff", "--numstat", "-z", "-M", *revisions, "--"], root, env=env)
    if code != 0:
        return [], code, err
    # Bytes, and each name decoded on its own: text mode would turn a carriage
    # return in a name into a newline, and the pathspec made from it would then
    # name no file.
    out = "\0".join(_decode_name(field) for field in raw.split(b"\0"))
    entries: List[Dict[str, Any]] = []
    for added, deleted, path, previous in _parse_numstat(out):
        entry = _withheld_entry(path, withholds(path, patterns), added, deleted)
        if previous and previous != path:
            # Kept for the risk check, which has to see the name a file was
            # renamed *from*: the diff only carries where it landed.
            entry["previous"] = previous
        entries.append(entry)
    _mark_misread(root, revisions, entries, env)
    return entries, 0, ""


def _mark_misread(
    root: str, revisions: Sequence[str], entries: Sequence[Dict[str, Any]], env: Optional[Dict[str, str]]
) -> None:
    """Mark ``text`` on each entry an attribute made binary though neither side holds a NUL.

    git before 2.41 reads the repository's attributes whatever ``env`` says,
    and every git the user's own. A file no attribute names is binary by its
    content, and is not read here.
    """
    listed = [e for e in entries if e["added"] is None and e["deleted"] is None and not e["pattern"]]
    if not listed:
        return
    names = {name for entry in listed for name in entry_names(entry)}
    asked = b"".join(os.fsencode(name) + b"\0" for name in sorted(names))
    code, out, _ = ws.git_bytes(["check-attr", "-z", "--stdin", "diff"], root, env=env, input=asked)
    if code == 0:
        # Three fields each: the path, the attribute's name and its value.
        fields = out.split(b"\0")
        pairs = zip(fields[::3], fields[2::3], strict=False)
        names = {_decode_name(path) for path, value in pairs if value != b"unspecified"}
    marked: List[Tuple[Dict[str, Any], List[Tuple[str, str]]]] = []
    for entry in listed:
        if names.isdisjoint(entry_names(entry)):
            continue
        path = str(entry["path"])
        marked.append((entry, [(revisions[0], str(entry.get("previous") or path)), (revisions[1], path)]))
    # Only what each side holds: a new file has no old content, and one listed but unread stays binary.
    held = {tree: _blob_sizes(root, tree, sorted(names)) for tree in revisions} if marked else {}
    blobs = ws.read_blobs(root, ["%s:%s" % (t, n) for _, sides in marked for t, n in sides if n in held[t]])
    for entry, sides in marked:
        contents = [blobs.get("%s:%s" % (tree, name)) for tree, name in sides if name in held[tree]]
        if not any(content is None or ws.nul_in(content) for content in contents):
            entry["text"] = True


def _head(root: str) -> str:
    code, out, _ = ws.git(["rev-parse", "HEAD"], root)
    return out.strip() if code == 0 else ""


def commit_of(root: str, name: str) -> str:
    """The commit ``name`` resolves to now, or "" when git cannot resolve it."""
    code, out, _ = ws.git(["rev-parse", "--verify", "--quiet", "%s^{commit}" % name], root)
    return out.strip() if code == 0 else ""


def same_base(root: str, meta: Dict[str, Any], wanted: Optional[str]) -> bool:
    """Whether the snapshot ``meta`` describes was taken against the base
    ``wanted`` names, so a round asking for ``wanted`` reviews the same change.

    Asking for no base asks for none in particular: it is the same base as a
    snapshot taken without one, whatever HEAD has moved to since -- committing
    the fix is the ordinary way a change goes on. A base that is asked for is
    compared by the commit it names now against the commit the snapshot was
    taken against (``base_commit``, or ``head`` for one taken without a base),
    not by the name: ``HEAD`` after a commit, or ``main`` after a pull, is
    another base under the same name, and a sha is the same base as a name
    for it. A snapshot recorded before ``base_commit`` was kept is compared
    by name, with no base read as ``HEAD``. Otherwise a name git cannot
    resolve is never the same base.
    """
    taken = meta.get("base") or None
    if not wanted:
        return taken is None
    recorded = str((meta.get("base_commit") if taken else meta.get("head")) or "")
    if not recorded:
        return (taken or "HEAD") == wanted
    return commit_of(root, wanted) == recorded


def _mark_unread_untracked(
    tracked: Sequence[Dict[str, Any]], root: str, revisions: Sequence[str], known: "set[str]"
) -> None:
    """Withhold, unread, a file git does not track that is too large to read.

    The trees are written with ``git add -A``, so such a file is in them, and
    without this its whole body would reach the diff -- as an addition, or,
    once it is shrunk or deleted, as a deletion of every line.

    ``known`` are the tracked paths; the file may be gone from the working
    tree by now. The blob is measured on both sides, and either one over the
    limit withholds it. The size is decided before any pattern.
    """
    candidates = [entry for entry in tracked if any(name not in known for name in entry_names(entry))]
    if not candidates:
        return
    measured = sorted({name for entry in candidates for name in entry_names(entry)})
    old_sizes = _blob_sizes(root, revisions[0], measured)
    new_sizes = _blob_sizes(root, revisions[-1], measured)
    reason = "over %s bytes, not read" % ws.fmt_int(MAX_UNTRACKED_BYTES)
    for entry in candidates:
        path = str(entry.get("path") or "")
        previous = str(entry.get("previous") or path)
        sizes: List[int] = []
        if path not in known:
            sizes += [new_sizes.get(path, 0), old_sizes.get(path, 0)]
        if previous not in known:
            sizes.append(old_sizes.get(previous, 0))
        if any(size > MAX_UNTRACKED_BYTES for size in sizes):
            entry.update(pattern="", reason=reason, added=None, deleted=None)


def _listed_paths(root: str, args: Sequence[str]) -> "set[str]":
    """The NUL-separated paths a git listing prints, as named on disk, or none when it fails."""
    code, out, _ = ws.git_bytes(list(args), root)
    if code != 0:
        return set()
    return {_decode_name(raw) for raw in out.split(b"\0") if raw}


#: How many characters of paths one ``git ls-tree`` command line carries.
#: Windows refuses a command line past 32,767 characters, so a round with
#: hundreds of new files is measured a batch at a time.
_LS_TREE_BUDGET = 16_000


def _blob_sizes(root: str, tree: str, paths: Sequence[str]) -> Dict[str, int]:
    """The blobs of ``tree`` at ``paths`` with their sizes in bytes.

    Only ``paths`` are asked for: with ``-l`` git looks up the size of every
    blob it lists, and a whole tree is every blob in the repository. They go
    a batch at a time, each under :data:`_LS_TREE_BUDGET`. ``ls-tree``
    matches its paths literally; the ``./`` keeps a name that starts with
    ``:`` from being read as pathspec magic. When a batch cannot be listed,
    the whole tree is, once; when that fails too, it is an error, never "no
    sizes", which would let every file through whole.
    """
    sizes: Dict[str, int] = {}
    batch: List[str] = []
    used = 0
    for path in paths:
        arg = "./" + path
        if batch and used + len(arg) + 3 > _LS_TREE_BUDGET:
            if not _list_blob_sizes(root, tree, batch, sizes):
                return _whole_tree_sizes(root, tree, paths)
            batch, used = [], 0
        batch.append(arg)
        used += len(arg) + 3  # a space, and quotes should it need them
    if batch and not _list_blob_sizes(root, tree, batch, sizes):
        return _whole_tree_sizes(root, tree, paths)
    return sizes


def _list_blob_sizes(root: str, tree: str, pathspecs: Sequence[str], sizes: Dict[str, int]) -> bool:
    """Add what ``git ls-tree -l`` lists of ``tree`` to ``sizes``; False when it fails."""
    code, out, _ = ws.git_bytes(["ls-tree", "-r", "-l", "-z", tree, "--", *pathspecs], root)
    if code != 0:
        return False
    for record in out.split(b"\0"):
        meta, tab, path = record.partition(b"\t")
        fields = meta.split()
        if tab and len(fields) == 4 and fields[1] == b"blob" and fields[3].isdigit():
            sizes[_decode_name(path)] = int(fields[3])
    return True


def _whole_tree_sizes(root: str, tree: str, paths: Sequence[str]) -> Dict[str, int]:
    """:func:`_blob_sizes` from a listing of all of ``tree``, kept to ``paths``."""
    sizes: Dict[str, int] = {}
    if not _list_blob_sizes(root, tree, [], sizes):
        raise ReviewError("git ls-tree failed: cannot measure the untracked files in %s" % tree)
    wanted = set(paths)
    return {path: size for path, size in sizes.items() if path in wanted}


def _not_under_review(path: str, workspace: ws.Workspace, known: "set[str]") -> bool:
    """Whether ``path`` is no part of the change at all: the orchestrator's own workspace, or a
    configuration of its own that git does not track.

    Distinct from ``withheld``: a withheld file *is* part of the change and is
    reported to the reviewer by name.
    """
    return in_workspace(path, workspace) or (path not in known and is_orchestrator_artifact(path, workspace))


#: The mode git gives a gitlink: a submodule, or any nested repository or
#: worktree ``git add -A`` met in the working tree.
_GITLINK_MODE = "160000"


def _gitlinks(root: str, revisions: Sequence[str]) -> "set[str]":
    """The gitlinks the diff between ``revisions`` changes: a submodule, a nested repository or a worktree.

    One that ``HEAD``, the index or the commit before the change holds is a
    submodule the user tracks, or tracked until this change deleted it, and
    stays part of the change; any other is a repository that ``ws.write_tree``
    picked up because nothing ignores it (:func:`_change`). A type change
    between a gitlink and a file is not one: the file side is content to review.
    """
    code, raw, _ = ws.git_bytes(["diff", "--raw", "-z", "--no-renames", *revisions, "--"], root)
    if code != 0:
        return set()
    links: "set[str]" = set()
    fields = raw.split(b"\0")
    # Each record is a ``:old new sha sha status`` header and then its path.
    for header, name in zip(fields[::2], fields[1::2], strict=False):
        modes = header.decode("ascii", "replace").lstrip(":").split()[:2]
        if _GITLINK_MODE in modes and all(mode in (_GITLINK_MODE, "000000") for mode in modes) and name:
            links.add(_decode_name(name))
    return links


def _changed_below(link: str, tracked: Sequence[Dict[str, Any]]) -> bool:
    """Whether a changed entry, or the name a rename came from, lies below the gitlink ``link``."""
    names = (entry.get(key) for entry in tracked for key in ("path", "previous"))
    return any(str(name).startswith(link + "/") for name in names if name)


def _parse_numstat(out: str) -> "List[tuple[Optional[int], Optional[int], str, str]]":
    """Parse ``git diff --numstat -z``.

    NUL-separated because a rename is reported as an empty path followed by the
    old and new names as their own records, and the readable form spells the
    same thing as ``src/{old => new}.txt`` -- which would have to be unpicked,
    and unpicked wrongly for any path containing a brace. Binary files carry
    ``-`` instead of a count, which is not zero and is not reported as zero.
    """
    fields = out.split("\0")
    records: "List[tuple[Optional[int], Optional[int], str, str]]" = []
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        parts = field.split("\t", 2)
        if len(parts) < 3:
            continue
        added, deleted, path = parts[0], parts[1], parts[2]
        previous = ""
        if not path:
            # A rename or copy: the next two records are the old and new names.
            old = fields[index] if index < len(fields) else ""
            new = fields[index + 1] if index + 1 < len(fields) else ""
            index += 2
            path = new or old
            previous = old if new else ""
        if not path:
            continue
        records.append((_maybe_int(added), _maybe_int(deleted), path, previous))
    return records


def _maybe_int(value: str) -> Optional[int]:
    try:
        return int(value)
    except ValueError:
        return None  # "-", which git uses for a binary file


def _diff_line_counts(diff: str) -> "tuple[int, int]":
    """Added and deleted lines in a unified diff.

    Counted from the diff rather than from ``--numstat`` so the number
    describes exactly what a reviewer will see: a withheld lockfile changed
    twelve thousand lines and contributes none of them, which is the point of
    withholding it.

    Counted by tracking hunk boundaries rather than by recognising headers,
    because a header cannot be told from content by its first characters. A
    content line carries its own ``+``/``-`` prefix and nothing between that
    and the text, so a deleted ``---`` -- Markdown front matter, a YAML
    document separator, an underline -- arrives as ``----``, and an added
    ``++count`` as ``+++count``. Matching on those undercounts the change,
    which is the one direction that matters: the count feeds the size
    threshold that decides whether a change is small enough for one reviewer.
    """
    added = deleted = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("@@"):
            # Only a real hunk header can start here: every line inside a hunk
            # carries a +, - or space first.
            in_hunk = True
            continue
        if line.startswith("diff --"):
            in_hunk = False
            continue
        if not in_hunk:
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            deleted += 1
    return added, deleted


def _reviewed_files(
    tracked: Sequence[Dict[str, Any]],
    withheld: Sequence[Dict[str, Any]],
    suppressed: Sequence[str],
    untracked: Sequence[str],
) -> List[str]:
    """The files a reviewer is being shown, from git's list rather than ours.

    This was read out of the diff text, by looking for ``+++ b/`` headers.
    Git does not print those for every kind of change: a binary file gets
    "Binary files a/x and b/x differ" and a mode-only change gets nothing but
    ``old mode`` / ``new mode``, so both were missing from the list entirely
    -- which meant a change to three images and one source file counted as
    one file, and could be handed a reduced review panel for being small.

    ``git diff --numstat`` reports all of them, so the list comes from there
    now, less the two kinds of file a reviewer will not see: what was withheld
    as generated, and what is not part of the change at all. Untracked files
    are added back because they are diffed separately, by name, and git's
    listing of tracked changes cannot know about them.
    """
    hidden = {str(entry.get("path")) for entry in withheld}
    hidden.update(str(path) for path in suppressed)
    files: List[str] = []
    for entry in tracked:
        path = str(entry.get("path") or "")
        if path and path not in hidden and path not in files:
            files.append(path)
    for path in untracked:
        if path and path not in files:
            files.append(path)
    return files


def _touched_paths(
    reviewed: Sequence[str],
    tracked: Sequence[Dict[str, Any]],
    withheld: Sequence[Dict[str, Any]],
    untracked: Sequence[str],
    skip: Set[str],
) -> List[str]:
    """``reviewed`` plus every other path the change touches, less ``skip``.

    Rename sources and withheld files are added after the reviewed ones. A
    tracked entry whose path is in ``skip`` contributes neither its path nor
    the name it was renamed from. ``changed_paths`` and ``condition_paths``
    are both built here, so the two cannot drift apart.
    """
    paths = list(reviewed)
    for entry in tracked:
        if str(entry.get("path") or "") in skip:
            continue
        for name in (entry.get("path"), entry.get("previous")):
            if name and name not in paths:
                paths.append(str(name))
    for entry in withheld:
        name = entry.get("path")
        if name and name not in paths:
            paths.append(str(name))
    for name in untracked:
        if name not in paths:
            paths.append(name)
    return paths


class ReviewError(RuntimeError):
    """Raised for review-flow problems that should stop the current stage."""


def design_digest(
    workspace: ws.Workspace,
    plan_path: str,
    request_path: str = "",
    decisions_text: str = "",
) -> "tuple[str, str, str]":
    """The plan, the request it answers, and the sha that identifies the round.

    ``decisions_text`` is ``questions.decisions_text``: hashed in only when
    there are decisions, so a re-decision over an unchanged plan is a new
    round and a workflow with no questions keeps the sha it always had.

    Reading and hashing are split from writing so a caller can derive the round
    -- and refuse it -- before anything on disk is replaced. A refused round has
    to leave the previous round's frozen plan and its sha exactly as they were:
    the reports already on disk are stamped with that sha, and swapping the plan
    out from under them makes every one of them stale, which discards the triage
    the refusal just told the caller to report.
    """
    plan_text = ws.read_text(plan_path)
    if not plan_text.strip():
        raise ReviewError(
            "no plan to review at %s -- run the architect first" % workspace.relative(plan_path)
        )
    request_text = ws.read_text(request_path) if request_path else ""
    hashed = "%s\n\0%s" % (plan_text, request_text)
    if decisions_text:
        hashed += "\n\0" + decisions_text
    digest = hashlib.sha256(hashed.encode("utf-8")).hexdigest()
    return plan_text, request_text, digest


def write_design_snapshot(
    workspace: ws.Workspace,
    plan_path: str,
    request_path: str,
    plan_text: str,
    digest: str,
    decisions_text: str = "",
    declared_high_risk: bool = False,
) -> Dict[str, Any]:
    """Freeze the plan under review into the scoped ``review-target.md``.

    The plan is an artifact rather than a change, so there is no diff to take
    and git is not involved at all -- a design review works in a directory
    that was never a repository. What replaces the diff's sha is ``digest``,
    a hash of the plan *and* the request it answers: a plan rewritten to
    address findings is a new round, and so is the same plan against a
    different request.

    ``previous_sha`` records what the last round reviewed, and only when this
    round is reviewing something else. The re-review prompt is built from it,
    and a re-run of the identical plan must not claim to be a revision.

    ``round_id`` is new with every call, which is what the sha and the
    timestamp are not: the sha repeats when the same plan is reviewed again,
    and two rounds can start within one second. An approval of the plan is
    given over one round (``approval.design_round``), and only a later call
    here -- never a re-consolidation or a triage -- moves it on. The id is
    written here, before any reviewer runs, and copied into the consolidated
    report once every reviewer of the round has returned (see
    ``build_consolidation``); ``design approve`` only binds to a round
    whose report carries it.

    ``declared_high_risk`` is kept once any round of the workflow was given it:
    a later round without it does not make the plan less risky. Written before any reviewer runs, by
    this command alone, so a round still running cannot hide it.
    """
    workspace.ensure()
    previous = workspace.read_snapshot_meta()
    carried = isinstance(previous, dict) and previous.get("declared_high_risk") is True
    declared = declared_high_risk or carried
    ws.write_text(workspace.snapshot_path, plan_text)
    consolidated = ws.read_json(workspace.consolidated_json_path, {}) or {}
    reviewed = str((consolidated.get("snapshot") or {}).get("sha256") or "")
    meta = {
        "generated_at": ws.utcnow(),
        "round_id": uuid.uuid4().hex,
        "strategy": "plan",
        "plan": workspace.relative(plan_path),
        "request": workspace.relative(request_path) if request_path else "",
        # The same key a code snapshot uses, so everything downstream that
        # reports "what was reviewed" needs no second shape to understand.
        "files": [workspace.relative(plan_path)],
        "bytes": len(plan_text.encode("utf-8")),
        "sha256": digest,
        "previous_sha": reviewed if reviewed and reviewed != digest else "",
        # A plan has no base, and the round counter keys on it.
        "base": None,
        "empty": False,
    }
    if declared:
        meta["declared_high_risk"] = True
    if decisions_text:
        # Only with decisions, so a round without questions is recorded as
        # before. Frozen, as the plan is: decisions.md is rewritten on every
        # answer, and the round's sha names these premises, not those.
        ws.write_text(workspace.snapshot_decisions_path, decisions_text)
        meta["decisions"] = workspace.relative(workspace.snapshot_decisions_path)
    elif os.path.exists(workspace.snapshot_decisions_path):
        ws.remove_file(workspace.snapshot_decisions_path)
    ws.write_json(workspace.snapshot_meta_path, meta)
    return meta


def current_snapshot_stamp(workspace: ws.Workspace) -> str:
    """The stamp reports are compared against -- same form as the header."""
    return snapshot_stamp(workspace.read_snapshot_meta())


def snapshot_stamp(meta: Dict[str, Any]) -> str:
    """A snapshot's stamp, in the one form everything that records one uses.

    Report headers, ``current_snapshot_stamp`` and the reviewer entries all go
    through here, so "this was written against that snapshot" is one comparison
    and not three spellings of it.
    """
    return str(meta.get("sha256", ""))[:12] or "unknown"
