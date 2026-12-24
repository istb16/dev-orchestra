"""Freezing the change under review: the diff, its exclusions, and the round's context."""

from __future__ import annotations

import hashlib
import os
import uuid
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from . import approval as approval_mod
from . import context as context_mod
from . import questions as questions_mod
from . import review_scope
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
) -> Dict[str, Any]:
    """Freeze the change under review into ``.ai/reviews/review-target.diff``.

    ``exclude`` withholds the *body* of a generated or vendored file's diff
    while still recording that it changed; pass ``()`` to take everything.

    ``incremental`` lets a second round diff against the previous round's
    snapshot instead of against ``HEAD``, so re-review sees the fix rather than
    the whole change again. It only applies when the previous snapshot was
    actually reviewed and something has changed since; a plain re-snapshot is
    always the full diff.

    ``surrounding`` is ``review.context.surrounding``. With ``enclosing`` the
    symbol around every hunk is extracted from the tree written before the
    diff and frozen beside it in ``review-surrounding.json``.

    ``watched`` is ``instructions.watched_paths``. Those of them that differ
    from the base are recorded as ``instruction_changes``, so the round that
    changes the instructions is high-risk; with none given nothing is recorded.

    ``recheck`` marks a whole-change round that ``review.whole_change_recheck``
    asked for after a clean fix-only round. See ``review_loop``. It takes the
    whole change while still recording its tree, so a round after it can
    narrow to its fix as ``incremental`` allows.

    ``tested`` is ``review.start_before_tests``: the working tree is written
    whatever ``incremental`` says and kept as ``tested_tree``, the tree the
    round's tests have to pass on (``review_tests``); a tree git cannot write
    raises :class:`ReviewError`. ``tree`` keeps its own meaning, the tree a
    later round may narrow from.

    ``scope`` asks for the callers scope (``review_scope``), frozen in
    ``review-scope.json``: the working tree is written for it whatever else
    says. A scope that cannot be computed is recorded as failed and fails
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

    head, frozen_tree, tree, previous_tree, previous_head, revisions, strategy = _revisions(
        workspace, root, base, incremental, context_on, recheck, tested, scope is not None
    )

    tracked, withheld, suppressed, diff, strategy = _tracked_diff(
        workspace, root, revisions, strategy, head, patterns, include_untracked, previous_tree, previous_head
    )

    untracked_diff, untracked, untracked_withheld = _untracked_diff(
        workspace, root, patterns, include_untracked, previous_tree
    )
    diff += untracked_diff
    withheld.extend(untracked_withheld)

    ws.write_text(workspace.snapshot_path, diff)
    full_diff_path = ""
    if previous_tree:
        full_diff_path = _write_full_diff(workspace, root, base, patterns, include_untracked)
    meta = _snapshot_meta(
        diff,
        strategy,
        base,
        head,
        # Resolved now, as the diff was: the name may point elsewhere by the
        # time a later round asks whether it is the same base.
        commit_of(root, base) if base else head,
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
        meta["instruction_changes"] = _instruction_changes(root, str(meta.get("base_commit") or ""), watched)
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
    """The diff between two commits of the files ``entries`` name, less the withheld ones."""
    shown = [entry for entry in entries if not (entry.get("pattern") or entry.get("reason"))]
    parts: List[str] = []
    for text in (False, True):
        # Both names of a rename, in one call: git pairs them only when it sees both.
        groups = [entry_names(entry) for entry in shown if bool(entry.get("text")) is text]
        for batch in path_batches(groups):
            code, diff, err = _diff(root, [base, head], batch, text)
            if code != 0:
                raise ReviewError("git diff failed: %s" % (err.strip() or code))
            parts.append(diff)
    return "".join(parts)


def entry_names(entry: Mapping[str, Any]) -> List[str]:
    """The path of a listed entry, and the one it was renamed from."""
    return [str(name) for name in (entry.get("path"), entry.get("previous")) if name]


def path_batches(groups: Iterable[Sequence[str]]) -> List[List[str]]:
    """Groups of paths as literal pathspecs, in batches one command line takes; no group is split."""
    batches: List[List[str]] = []
    used = 0
    for names in groups:
        if not names:
            continue
        size = sum(len(name) + len(":(literal) ") for name in names)
        if not batches or used + size > _PATHS_BUDGET:
            batches.append([])
            used = 0
        batches[-1].extend(":(literal)%s" % name for name in names)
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


def _instruction_changes(root: str, base_commit: str, watched: Sequence[str]) -> List[str]:
    """The ``watched`` paths that differ from ``base_commit``, untracked ones included.

    Against the base rather than the round's narrowed diff: a later round must
    stay high-risk while the change still carries the edit. Literal pathspecs,
    as a path may hold a glob character. Any git error gives none.
    """
    if not base_commit:
        return []
    paths = list(watched)
    code, out, _ = ws.git_bytes(
        ["--literal-pathspecs", "diff", "--name-only", "-z", base_commit, "--", *paths], root
    )
    if code != 0:
        return []
    changed = [_decode_name(raw) for raw in out.split(b"\0") if raw]
    code, out, _ = ws.git_bytes(
        ["--literal-pathspecs", "ls-files", "-z", "--others", "--exclude-standard", "--", *paths], root
    )
    if code != 0:
        return []
    untracked = [_decode_name(raw) for raw in out.split(b"\0") if raw]
    return changed + [name for name in untracked if name not in changed]


def _units_meta(workspace: ws.Workspace) -> Dict[str, Dict[str, List[str]]]:
    """Each work unit's resolved and out-of-plan files, for ``render_round_context`` to name.

    From ``units.json`` only when it was written for the plan as it is now;
    a unit with neither is left out, so a change made without units has none.
    """
    digest = approval_mod.read_plan(workspace)[1]
    found: Dict[str, Dict[str, List[str]]] = {}
    for name, entry in units_mod.records(units_mod.load_state(workspace), digest).items():
        kept = {
            key: [str(path) for path in entry.get(key) or []] for key in ("resolved_files", "outside_files")
        }
        kept = {key: paths for key, paths in kept.items() if paths}
        if kept:
            found[name] = kept
    return found


class _Revisions(NamedTuple):
    """What a snapshot is taken between, and the trees written to decide it."""

    head: str
    #: The tree the surrounding context is read from, "" when none was written.
    frozen_tree: str
    #: The tree this round records for the next one to narrow from.
    tree: str
    #: The tree of the reviewed round this one narrows to, "" for the whole change.
    previous_tree: str
    #: The commit that reviewed round saw: "" when it had none, None when not recorded.
    previous_head: Optional[str]
    revisions: List[str]
    strategy: str


def _revisions(
    workspace: ws.Workspace,
    root: str,
    base: Optional[str],
    incremental: bool,
    context_on: bool,
    recheck: bool = False,
    tested: bool = False,
    scope_on: bool = False,
) -> _Revisions:
    """Whether this round diffs against the last reviewed tree or against ``base``.

    ``recheck`` takes the whole change without giving up the tree: the round
    after it may still narrow to its fix.
    """
    head = _head(root)
    # Writing the tree means hashing every untracked-but-not-ignored file into
    # the object database, which on a repository with a large directory nobody
    # remembered to ignore is neither cheap nor invisible. Only
    # ``incremental: False`` says this round will not use one.
    #
    # ``--base`` used to switch this off too, and that was a mistake that cost
    # real money. The base decides what the *first* round covers; whether a
    # *later* round may narrow to the fix is a separate question. Reviewing a
    # branch against master -- which is what --base is for, and the ordinary
    # way to use this tool -- therefore re-sent the whole branch every round.
    # Measured on one real three-round review: the diff grew 1,867 -> 2,472 ->
    # 3,228 lines while the findings fell 11 -> 6 -> 5, and the cost per
    # finding went from $0.20 to $1.00.
    wanted = bool(incremental)
    # Written before the diff whenever context is on, incremental or not: only
    # then does "the working tree still matches this tree" imply "and the diff
    # taken after it". ``meta["tree"]`` keeps its meaning either way -- it is
    # what the next round may narrow from, and ``incremental: False`` says none.
    needed = wanted or context_on or tested or scope_on
    written = _write_tree(root) if needed else ws.WrittenTree("", "")
    frozen_tree = written.tree
    if tested and not frozen_tree:
        # Without it no test result can be matched to the round, and a round
        # that cannot be held back must not be taken. Nor may the diff an
        # earlier snapshot left: ``review run`` reviews the one on disk, and
        # would review that one in this round's place (#443). Without it,
        # ``review run`` takes the snapshot itself and stops here too. The
        # metadata stays, and with it the tree a later round narrows from.
        reason = written.error or "no reason given"
        _remove_stale_diff(workspace, reason)
        raise ReviewError(
            "git could not record the working tree as a tree object (%s), and review.start_before_tests "
            "needs it to match the tests to this round. Fix what git reports, or turn the option off."
            % reason
        )
    tree = frozen_tree if wanted else ""
    previous_tree = ""
    previous_head: Optional[str] = None
    if wanted and not recheck:
        # One read of the previous round's metadata gives both the tree and its head.
        previous_meta = workspace.read_snapshot_meta()
        previous_tree = _reviewed_tree(workspace, base, previous_meta)
        previous_head = _recorded_head(previous_meta)
    if previous_tree and tree and previous_tree != tree:
        revisions = [previous_tree, tree]
        strategy = "git diff <previous round> <now>"
    else:
        revisions = [base or "HEAD"]
        strategy = "git diff %s" % revisions[0]
        previous_tree = ""
        previous_head = None
    return _Revisions(head, frozen_tree, tree, previous_tree, previous_head, revisions, strategy)


class _TrackedDiff(NamedTuple):
    """The tracked side of a snapshot: git's listing, what is kept out of the diff, and the diff."""

    tracked: List[Dict[str, Any]]
    withheld: List[Dict[str, Any]]
    suppressed: List[str]
    diff: str
    strategy: str


def _tracked_diff(
    workspace: ws.Workspace,
    root: str,
    revisions: List[str],
    strategy: str,
    head: str,
    patterns: List[str],
    include_untracked: bool,
    previous_tree: str,
    previous_head: Optional[str] = None,
) -> _TrackedDiff:
    """Diff the tracked change between ``revisions``, less what is withheld or not under review.

    On a git that refuses the exclusions the whole diff is taken instead, and
    nothing is reported withheld or suppressed: both lists are emptied.
    """
    # Which files changed, before asking for the diff itself: the exclusion is
    # decided from this cheap listing, so the expensive call is made once and
    # already filtered.
    tracked, listed_code, listed_err = _numstat(root, revisions, patterns)
    # A nested repository or worktree nothing ignores is in both trees as a
    # gitlink, where round 1's untracked pass never listed it: it is no part
    # of the change, not even a path the risk check reads (#414). The previous
    # head is the commit that round saw, and a submodule deleted since then is
    # kept. So is a gitlink with a change below it: its exclusion would hide
    # those files too (#454).
    nested: "set[str]" = set()
    if previous_tree:
        nested = _untracked_gitlinks(root, revisions, previous_head)
        nested = {link for link in nested if not _changed_below(link, tracked)}
    if nested:
        tracked = [entry for entry in tracked if entry.get("path") not in nested]
    if previous_tree and include_untracked:
        _mark_unread_untracked(tracked, root, revisions)
    withheld = [entry for entry in tracked if entry.get("pattern") or entry.get("reason")]
    # A tree-to-tree diff skips the untracked pass (``_untracked_diff``), which is where the
    # rules about what is not part of the change at all normally get applied.
    # They have to be applied here instead, or they hold in round 1 and lapse
    # in round 2.
    suppressed = _not_under_review(tracked, workspace, root, include_untracked) if previous_tree else []
    if suppressed:
        withheld = [entry for entry in withheld if entry["path"] not in suppressed]

    if listed_code == 0:
        # Diffed apart, as text (``range_diff``): set between two trees only.
        misread = [
            entry
            for entry in tracked
            if entry.get("text") and entry not in withheld and entry["path"] not in suppressed
        ]
        exclusions = _pathspecs([*withheld, *misread]) + [
            ":(exclude,literal)%s" % path for path in [*suppressed, *sorted(nested)]
        ]
        code, diff, err = _diff(root, revisions, exclusions)
        if code != 0 and exclusions:
            # Old git, or pathspec magic it does not accept. Taking the whole
            # diff costs tokens; dropping the change silently costs a review.
            code, diff, err = _diff(root, revisions, [])
            strategy += " (exclusions unsupported by this git)"
            withheld = []
            suppressed = []
            misread = []
        if code == 0 and misread:
            diff += range_diff(root, revisions[0], revisions[1], misread)
    elif revisions == ["HEAD"] and not head:
        # A repository with no commits yet: everything is untracked. Only this
        # one case is benign -- any other failure is a revision git could not
        # resolve, and reporting that as "nothing to review" sends someone
        # hunting through their own change for something that was never there.
        code, diff, err, strategy = 0, "", "", "untracked-only (no HEAD commit)"
    else:
        raise ReviewError("git diff failed: %s" % (listed_err.strip() or listed_code))
    if code != 0:
        raise ReviewError("git diff failed: %s" % (err.strip() or code))
    return _TrackedDiff(tracked, withheld, suppressed, diff, strategy)


def _untracked_diff(
    workspace: ws.Workspace,
    root: str,
    patterns: List[str],
    include_untracked: bool,
    previous_tree: str,
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    """The untracked files' diff, the names it covers, and the ones withheld, in git's order.

    The orchestrator's own files are skipped, and so is a directory git lists
    on its own (a nested repository or a worktree), which is not content to
    review. A file too large to read, or one that cannot be read or diffed, is
    withheld with a ``reason`` rather than dropped: a change nobody is told
    about is the worst kind to lose. That is decided before any pattern, as an
    incremental round decides it, and a file a pattern matches is then
    withheld before it is diffed.
    """
    diff = ""
    untracked: List[str] = []
    withheld: List[Dict[str, Any]] = []
    # An incremental diff is tree-to-tree, and both trees already contain the
    # untracked files: adding them again would duplicate every hunk.
    if include_untracked and not previous_tree:
        # Names as they are on disk; ``_snapshot_meta`` records them shown.
        for name in _list_untracked(root) or []:
            if is_orchestrator_artifact(name, workspace):
                continue
            path = os.path.join(root, name)
            reason = _unread_reason(path)
            if reason:
                withheld.append(_unread_entry(name, reason))
                continue
            pattern = withholds(name, patterns)
            if pattern:
                withheld.append(_withheld_entry(name, pattern, added=_count_lines(path)))
                continue
            dcode, dout, _ = ws.git(["diff", "--no-color", "--no-index", "--", os.devnull, name], root)
            # --no-index exits 1 when files differ, which is the normal case.
            if dcode in (0, 1) and dout.strip():
                diff += dout
                untracked.append(name)
            else:
                withheld.append(_unread_entry(name, "git could not diff it"))
    return diff, untracked, withheld


def _list_untracked(root: str) -> Optional[List[str]]:
    """Untracked, not ignored files in git's order, as named on disk, or None when git failed.

    ``-z`` because without it ``core.quotePath`` -- on by default -- hands back
    a non-ASCII or otherwise unusual name C-quoted (``"\\346\\227\\245.py"``),
    which names no file on disk. Read as bytes and decoded the way the file
    system does, so a carriage return or a byte that is not UTF-8 survives.
    Nothing is stripped: a name may begin or end with a space.

    A directory git lists on its own, with a trailing ``/``, is a nested
    repository or a worktree inside this one. It is left out: it was never
    content a reviewer could be shown.
    """
    code, out, _ = ws.git_bytes(["ls-files", "-z", "--others", "--exclude-standard"], root)
    if code != 0:
        return None
    return [_decode_name(raw) for raw in out.split(b"\0") if raw and not raw.endswith(b"/")]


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


def _unread_reason(path: str) -> str:
    """Why an untracked file is not read into the snapshot, or "" when it can be."""
    try:
        if not os.path.isfile(path):
            return "not a regular file"
        size = os.path.getsize(path)
    except OSError:
        return "unreadable"
    if size > MAX_UNTRACKED_BYTES:
        return "over %s bytes, not read" % ws.fmt_int(MAX_UNTRACKED_BYTES)
    return ""


def _unread_entry(path: str, reason: str) -> Dict[str, Any]:
    """A withheld file no pattern matched: named, with why, and its size not counted."""
    entry = _withheld_entry(path, "", added=None, deleted=None)
    entry["reason"] = reason
    return entry


def _write_full_diff(
    workspace: ws.Workspace,
    root: str,
    base: Optional[str],
    patterns: List[str],
    include_untracked: bool,
) -> str:
    """Freeze the whole change beside an incremental round's fix; its path, or "" when none was written.

    Its own diff, with no fallback: when git refuses the exclusions, nothing
    is written rather than a file with the withheld bodies in it.
    """
    # Leave the whole change somewhere the reviewer can look. This costs a
    # git call and no tokens: it is read only if a reviewer needs it.
    #
    # The exclusions are recomputed against *this* range: the incremental
    # round's withheld list only covers what the fix touched, and reusing
    # it would write the very lockfile round 1 withheld into the file the
    # prompt invites a reviewer to open.
    full_tracked, full_code, _ = _numstat(root, [base or "HEAD"], patterns)
    if full_code == 0:
        full_withheld = [entry for entry in full_tracked if entry.get("pattern")]
        full_suppressed = _not_under_review(full_tracked, workspace, root, include_untracked)
        fcode, full, _ = _diff(
            root,
            [base or "HEAD"],
            _pathspecs(full_withheld) + [":(exclude,literal)%s" % p for p in full_suppressed],
        )
        if fcode == 0 and full.strip():
            ws.write_text(workspace.full_snapshot_path, full)
            return workspace.relative(workspace.full_snapshot_path)
    return ""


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
    # it would be handed a diff with no trace of what summoned it. Suppression
    # happens only on an incremental round; on a first round the two lists
    # are the same.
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
    frozen = context_mod.extract(root, frozen_tree, diff, reviewed, working_tree_diff=not previous_tree)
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


def _tree_env(root: str, revisions: Sequence[str]) -> Optional[Dict[str, str]]:
    """The environment of a diff of ``revisions``: without the repository's attributes between two trees."""
    return ws.no_attributes(root) if len(revisions) == 2 else None


def _diff(
    root: str, revisions: Sequence[str], pathspecs: Sequence[str], text: bool = False
) -> "tuple[int, str, str]":
    """One or two revisions, diffed the same way either time.

    One revision compares it to the working tree; two compare them to each
    other, which is how an incremental round diffs against the tree the
    previous round reviewed. ``text`` shows every file as text.
    """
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
        env=_tree_env(root, revisions),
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
            "could not be removed either (%s): remove it before the next review run."
            % (reason, workspace.relative(workspace.snapshot_path), exc)
        ) from None


def snapshot_tree(workspace: ws.Workspace) -> str:
    """The tree of the last review snapshot, or "" when it kept none.

    ``tree`` is "" only after ``review snapshot --full`` or with
    ``review.incremental_rounds`` off; ``tested_tree`` covers
    ``review.start_before_tests`` then.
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

    Without this, the config the setup wizard just wrote and the artifacts in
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


def withheld_lines(withheld: Sequence[Dict[str, Any]]) -> str:
    """How many changed lines were withheld, or ``"?"`` where git said ``-``."""
    total = 0
    exact = True
    for entry in withheld:
        for key in ("added", "deleted"):
            value = entry.get(key)
            if ws.is_int(value):
                total += value
            elif value is None:
                exact = False  # a binary file, which git does not count
    return ws.fmt_int(total) + ("" if exact else "+")


def partition_withheld(
    withheld: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``withheld`` split into ``(excluded, unread)``, each in its own order.

    An entry with a ``reason`` was not read -- too large, not a regular file,
    unreadable, or not diffable -- and only a person can review it. One
    without was matched by a pattern, and ``--no-exclude`` brings it back.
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
    for entry in withheld:
        added, deleted = entry.get("added"), entry.get("deleted")
        if entry.get("reason"):
            size = str(entry["reason"])
        elif added is None and deleted is None:
            size = "binary"
        else:
            size = "+%s -%s" % (added if added is not None else "?", deleted if deleted is not None else "?")
        lines.append("- %s (%s)" % (entry.get("path"), size))
    lines.append("Read one only if this change turns on its contents.")
    return "\n".join(lines)


def _numstat(
    root: str, revisions: Sequence[str], patterns: Sequence[str]
) -> "tuple[List[Dict[str, Any]], int, str]":
    """Every changed file with its line counts, plus git's own exit and error.

    The exit code is handed back rather than reduced to a boolean because the
    caller has to tell "there is no HEAD yet", which is an ordinary state, from
    "that revision does not exist", which is a mistake worth reporting.
    """
    env = _tree_env(root, revisions)
    code, raw, err = ws.git_bytes(["diff", "--numstat", "-z", "-M", *revisions, "--"], root, env=env)
    if code != 0:
        return [], code, err
    # Bytes, and each name decoded on its own, as ``_list_untracked`` does:
    # text mode would turn a carriage return in a name into a newline, and the
    # exclusion made from it would then name no file.
    out = "\0".join(_decode_name(field) for field in raw.split(b"\0"))
    entries: List[Dict[str, Any]] = []
    for added, deleted, path, previous in _parse_numstat(out):
        entry = _withheld_entry(path, withholds(path, patterns), added, deleted)
        if previous and previous != path:
            # Kept for the risk check, which has to see the name a file was
            # renamed *from*: the diff only carries where it landed.
            entry["previous"] = previous
        entries.append(entry)
    if len(revisions) == 2:
        _mark_misread(root, revisions, entries, env)
    return entries, 0, ""


#: How much of a blob git looks at for a NUL to call it binary.
_BINARY_PROBE = 8000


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
    for entry in listed:
        if names.isdisjoint(entry_names(entry)):
            continue
        path = str(entry["path"])
        sides = ((revisions[0], str(entry.get("previous") or path)), (revisions[1], path))
        if not any(_holds_nul(root, tree, name) for tree, name in sides):
            entry["text"] = True


def _holds_nul(root: str, tree: str, path: str) -> bool:
    """Whether git would take ``path`` in ``tree`` for binary by its content; False when it is not there."""
    code, out, _ = ws.git_bytes(["cat-file", "blob", "%s:%s" % (tree, path)], root)
    return code == 0 and b"\0" in out[:_BINARY_PROBE]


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


def _untracked_paths(root: str) -> "set[str]":
    return set(_list_untracked(root) or [])


def _mark_unread_untracked(tracked: Sequence[Dict[str, Any]], root: str, revisions: Sequence[str]) -> None:
    """Withhold, unread, an untracked file too large for the first round to read.

    Both trees of an incremental round are written with ``git add -A``, so an
    untracked file over the size limit is in them, and without this its whole
    body would reach the diff in round 2 when round 1 withheld it -- as an
    addition, or, once it is shrunk or deleted, as a deletion of every line.

    Untracked means in neither ``HEAD`` nor the index, which is what round 1's
    untracked pass covers; the file may be gone from the working tree by now.
    The blob is measured on both sides, and either one over the limit
    withholds it. The size is decided before any pattern, as in round 1.
    """
    known = _listed_paths(root, ["ls-files", "-z"])
    candidates = [
        entry
        for entry in tracked
        if any(name and name not in known for name in (entry.get("path"), entry.get("previous")))
    ]
    if not candidates:
        return
    known |= _listed_paths(root, ["ls-tree", "-r", "-z", "--name-only", "HEAD"])
    measured = sorted(
        {str(name) for entry in candidates for name in (entry.get("path"), entry.get("previous")) if name}
    )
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


def _not_under_review(
    tracked: Sequence[Dict[str, Any]],
    workspace: ws.Workspace,
    root: str,
    include_untracked: bool,
) -> List[str]:
    """Changed paths that are not part of the change under review at all.

    Distinct from ``withheld``: a withheld file *is* part of the change and is
    reported to the reviewer by name. These are not, and are simply absent --
    the orchestrator's own configuration and workspace, and, when the caller
    asked for tracked changes only, everything git does not track.

    The other diff path applies both rules while walking untracked files. A
    tree-to-tree diff never walks them, so without this the rules would hold
    for a first round and lapse for a re-review.
    """
    untracked: "set[str]" = set()
    if not include_untracked:
        untracked = _untracked_paths(root)
    suppressed: List[str] = []
    for entry in tracked:
        path = str(entry.get("path") or "")
        if not path:
            continue
        if is_orchestrator_artifact(path, workspace) or path in untracked:
            suppressed.append(path)
    return suppressed


#: The mode git gives a gitlink: a submodule, or any nested repository or
#: worktree ``git add -A`` met in the working tree.
_GITLINK_MODE = "160000"


def _untracked_gitlinks(root: str, revisions: Sequence[str], previous_head: Optional[str]) -> "set[str]":
    """Gitlinks the diff between ``revisions`` changes that the user does not track.

    A gitlink in ``HEAD``, in the index or in ``previous_head`` (the commit
    the previous round recorded) is a submodule the user tracks, or tracked
    until this round deleted it, and stays part of the change. One in none of
    them is a nested repository or worktree that ``ws.write_tree`` picked up
    because nothing ignores it -- what round 1's untracked pass leaves out
    (``_list_untracked``). A type change between a gitlink and a file is not
    one: the file side is content to review.

    When ``previous_head`` is ``None`` (not recorded) or names no commit git
    can still list, nothing is left out: a ``Subproject commit`` line is
    noise, a lost deletion is not. An empty one is a round 1 with no commit
    yet, which tracked nothing.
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
    if not links:
        return links
    if previous_head is None or (previous_head and not ws.is_tree_id(previous_head)):
        return set()
    known = _listed_paths(root, ["ls-files", "-z"])
    known |= _listed_paths(root, ["ls-tree", "-r", "-z", "--name-only", "HEAD"])
    if previous_head:
        code, out, _ = ws.git_bytes(["ls-tree", "-r", "-z", "--name-only", previous_head], root)
        if code != 0:
            return set()
        known |= {_decode_name(raw) for raw in out.split(b"\0") if raw}
    return links - known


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
        parts = field.split("\t")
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


def _pathspecs(withheld: Sequence[Dict[str, Any]]) -> List[str]:
    """Exclusions as pathspecs, by literal path rather than by our pattern.

    The pattern already did its matching here, so git is handed the exact names
    to leave out. ``literal`` keeps a path containing glob characters from
    being read as a glob by git in turn.

    A renamed file is left out under both names: git pairs a rename after the
    pathspec has filtered the change, so leaving out only where it landed
    would show the name it came from deleted, every line of it.
    """
    return [
        ":(exclude,literal)%s" % name
        for entry in withheld
        for name in (entry["path"], entry.get("previous"))
        if name
    ]


def _count_lines(path: str) -> Optional[int]:
    try:
        with open(path, "rb") as handle:
            return handle.read().count(b"\n")
    except OSError:
        return None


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

    ``declared_high_risk`` is ``--high-risk``, kept once any round of the
    workflow was given it: a later round run without the flag does not make
    the plan less risky (``approval_auto``). Written before any reviewer
    runs, by this command alone, so neither a round still running nor a
    ``state record`` can hide it.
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
        # ``--base`` means nothing here, and the round counter keys on it.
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


def create_design_snapshot(
    workspace: ws.Workspace,
    plan_path: str,
    request_path: str = "",
) -> Dict[str, Any]:
    """Hash the plan and freeze it in one step, for a caller with no gate."""
    decisions = questions_mod.decisions_text(workspace.read_state())
    plan_text, _, digest = design_digest(workspace, plan_path, request_path, decisions)
    return write_design_snapshot(workspace, plan_path, request_path, plan_text, digest, decisions)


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
